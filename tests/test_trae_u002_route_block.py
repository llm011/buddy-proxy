"""Trae 上游路由被封 `403 {"code":4011,"message":"access_rejected [U002]"}` 的处置。

2026-12-27 实测：本机 3 个 CN 账号（token 未过期、权益接口 200）对
`/api/agent/v3/llm_utils_chat` **任意** function / 模型 / 头部组合都返回
`403 access_rejected [U002]` —— 这是**路由级**封禁，不是账号级错误。

此前它落进 `_is_account_error` 的账号级分支：3 个账号挨个打一遍、全标冷却，
最后把裸 403 抛给客户端（用户 00:08 实报 `trae native chat failed: 403 ... U002`）。
正确处置：**不轮转、不冷却账号**，记 (region, model) 级短标记，并以
`type="model_not_available_in_channel"`（外层换档白名单认得）失败，让 model_order
换到 codebuddy 等其它渠道。
"""

from __future__ import annotations

import asyncio
import time
from unittest import mock

import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse

from buddy_proxy.trae import failover
from buddy_proxy.trae import provider as prov
from buddy_proxy.trae.credentials import _CURRENT_WORK_ACCOUNT, save_account_cred
from buddy_proxy.trae.provider import TraeProvider


def _cred(uid: str) -> dict:
    return {
        "uid": uid, "nickname": uid.title(),
        "access_token": f"at-{uid}", "refresh_token": f"rt-{uid}",
        "expires_at": int(time.time()) + 3600,
        "machine_id": "m", "device_id": "d", "api_host": "h",
        "enterprise_id": "",
    }


def _seed(*uids: str):
    return [save_account_cred(_cred(u)) for u in uids]


def _ok() -> JSONResponse:
    return JSONResponse(content={"choices": [], "object": "chat.completion"})


def _u002_exc(stream: bool = False) -> HTTPException:
    """模拟 native_tools 抛出的 403 U002 形状（detail 是字符串）。"""
    prefix = "trae native stream failed" if stream else "trae native chat failed"
    return HTTPException(
        status_code=403,
        detail=f'{prefix}: 403 {{"code":4011,"message":"access_rejected [U002]"}}')


def _forward(p: TraeProvider, model: str = "kimi-k3.2-flash", protocol: str = "openai"):
    return p.forward(
        {"model": model, "messages": [{"role": "user", "content": "hi"}]}, protocol)


@pytest.fixture(autouse=True)
def _clear_state():
    failover._cooldowns.clear()
    with prov._route_blocked_lock:
        prov._route_blocked_mark.clear()
    yield
    failover._cooldowns.clear()
    with prov._route_blocked_lock:
        prov._route_blocked_mark.clear()


# -- 分类 ---------------------------------------------------------------------


def test_is_route_blocked_recognises_u002():
    assert prov._is_route_blocked(_u002_exc()) is True
    assert prov._is_route_blocked(_u002_exc(stream=True)) is True
    # 大小写不敏感（上游文案可能变化）
    assert prov._is_route_blocked(HTTPException(
        status_code=403, detail="ACCESS_REJECTED [U002]")) is True
    # 非 403 不算
    assert prov._is_route_blocked(HTTPException(
        status_code=401, detail="access_rejected [U002]")) is False
    # 普通 403 不误判
    assert prov._is_route_blocked(HTTPException(status_code=403, detail="forbidden")) is False
    assert prov._is_route_blocked(HTTPException(status_code=403, detail={"error": {"type": "x"}})) is False


def test_is_route_blocked_handles_dict_detail():
    """detail 是 OpenAI 形状 dict（闸门路径）时也要认出来。"""
    e = HTTPException(status_code=403, detail={
        "error": {"message": 'access_rejected [U002]', "type": "permission_error"}})
    assert prov._is_route_blocked(e) is True


def test_is_route_blocked_marker_is_relaxed():
    """措辞变化时仍能认（只要 403 体里有独立的 u002 词元）。"""
    assert prov._is_route_blocked(HTTPException(
        status_code=403, detail="U002")) is True
    assert prov._is_route_blocked(HTTPException(
        status_code=403, detail="access rejected due to u002 risk")) is True
    # 不能误伤「u002 只是长串一部分」的文本
    assert prov._is_route_blocked(HTTPException(
        status_code=403, detail="job id u0021 failed")) is False


def test_sse_frame_u002_becomes_channel_unavailable_not_quota():
    """`event:error` 帧里的 4011 U002 不能落成额度 429（会轮转+冷却账号）。"""
    frame = ('data:{"error":{"code":4011,'
             '"message":"access_rejected [U002]","type":"api_error"}}')
    exc = prov._account_error_from_frame(frame)
    assert exc is not None
    assert exc.status_code == 403
    assert exc.detail["error"]["type"] == "model_not_available_in_channel"
    assert prov._is_route_blocked(exc) is True


def test_sse_error_exception_u002_becomes_channel_unavailable():
    exc = prov._sse_error_exception(
        {"code": 4011, "message": "access_rejected [U002]"})
    assert exc.status_code == 403
    assert exc.detail["error"]["type"] == "model_not_available_in_channel"
    assert prov._is_route_blocked(exc) is True


# -- failover 行为：不轮转、不冷却账号 -----------------------------------------


def test_u002_stops_rotation_and_marks_channel_unavailable():
    accounts = _seed("u1", "u2", "u3")
    p = TraeProvider()
    calls: list[str] = []

    async def fake_forward_once(body, protocol, original, requested_model,
                                prompt, messages, tools, native, stream, agent_mode, max_inject=False):
        calls.append(_CURRENT_WORK_ACCOUNT.get())
        raise _u002_exc()

    async def run():
        with mock.patch.object(TraeProvider, "_forward_once", side_effect=fake_forward_once):
            with pytest.raises(HTTPException) as ei:
                await _forward(p)
            return ei.value

    exc = asyncio.run(run())

    assert calls == [accounts[0].id], "U002 是路由级，不该再轮转其它账号（白付 403）"
    assert exc.status_code == 403
    assert exc.detail["error"]["type"] == "model_not_available_in_channel", \
        "必须用外层换档白名单认得的 type，model_order 才能换到别的渠道"
    for acct in accounts:
        assert failover.cooldown_left(acct.id)[0] == 0, "路由级问题不该冷却账号"


def test_u002_second_request_short_circuits_via_mark():
    """TTL 内后续请求直接「通道不可用」，不再打上游。"""
    _seed("u1", "u2")
    p = TraeProvider()
    calls = 0

    async def fake_forward_once(*a, **k):
        nonlocal calls
        calls += 1
        raise _u002_exc()

    async def run():
        with mock.patch.object(TraeProvider, "_forward_once", side_effect=fake_forward_once):
            with pytest.raises(HTTPException):
                await _forward(p)
            with pytest.raises(HTTPException) as ei:
                await _forward(p)
            return ei.value

    exc = asyncio.run(run())
    assert calls == 1, "第二次请求应被短标记短路，不再打上游"
    assert exc.detail["error"]["type"] == "model_not_available_in_channel"


def test_route_blocked_mark_is_region_and_model_scoped():
    prov._mark_route_blocked("cn", "kimi-k3.2-flash")
    assert prov._route_blocked_recently("cn", "kimi-k3.2-flash") is True
    assert prov._route_blocked_recently("cn", "glm-5.3") is False, "别的模型不受影响"
    assert prov._route_blocked_recently("global", "kimi-k3.2-flash") is False, "别的区域不受影响"
    assert prov._route_blocked_recently("cn", "") is False, "空模型名不命中（防误伤全部）"


def test_route_blocked_mark_expires(monkeypatch):
    prov._mark_route_blocked("cn", "glm-5.3", ttl=0.01)
    time.sleep(0.03)
    assert prov._route_blocked_recently("cn", "glm-5.3") is False


# -- 正常 403 仍走账号级换号（不被 U002 改动误伤） ----------------------------


def test_plain_403_still_rotates_and_cools_accounts():
    accounts = _seed("u1", "u2")
    p = TraeProvider()
    calls: list[str] = []

    async def fake_forward_once(body, protocol, original, requested_model,
                                prompt, messages, tools, native, stream, agent_mode, max_inject=False):
        calls.append(_CURRENT_WORK_ACCOUNT.get())
        if _CURRENT_WORK_ACCOUNT.get() == accounts[0].id:
            raise HTTPException(status_code=403, detail="forbidden")
        return _ok()

    async def run():
        with mock.patch.object(TraeProvider, "_forward_once", side_effect=fake_forward_once):
            return await _forward(p)

    resp = asyncio.run(run())
    assert resp.status_code == 200
    assert calls == [accounts[0].id, accounts[1].id]
    assert failover.cooldown_left(accounts[0].id)[0] > 0


# -- 版本头对齐官方 3.4.44 ----------------------------------------------------


def test_version_constants_match_official_344_client():
    from buddy_proxy.trae import config

    assert config._TRAE_APP_VERSION == "3.4.44"
    assert config._TRAE_IDE_VERSION_CODE == "20260212", \
        "官方 ai-completion 的 domain config / 本机日志真实发的 x-ide-version-code"
    assert config._TRAE_APP_VERSION_CODE == "20250325", "官方 product.json traeVersionCode"


def test_work_headers_carry_official_client_shape():
    from buddy_proxy.trae.credentials import _work_headers

    work = {"access_token": "tok", "uid": "42", "machine_id": "mid", "device_id": "did",
            "region": "cn"}
    h = _work_headers(work)
    assert h["User-Agent"] == "Trae/3.4.44"
    assert h["x-ide-version-code"] == "20260212"
    assert h["X-Ide-Version-Code"] == "20260212"
    assert h["x-plugin-channel"] == "icube-ai"
    assert h["x-user-region"] == "cn"
    assert h["X-Device-Type"] == "mac"
    assert "X-Os-Version" in h
    assert h["X-Device-Cpu"] == "Apple"
    assert h["X-App-Version-Code"] == "20250325"


def test_build_headers_carry_official_client_shape():
    from buddy_proxy.trae.credentials import _build_headers

    h = _build_headers("tok", "42", machine_id="m", device_id="d")
    assert h["User-Agent"] == "Trae/3.4.44"
    assert h["x-ide-version-code"] == "20260212"
    assert h["x-plugin-channel"] == "icube-ai"
    assert h["x-user-region"] == "cn"
    assert h["X-Device-Type"] == "mac"
    assert "X-Os-Version" in h
