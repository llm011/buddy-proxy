"""Trae 原生通道的 4011 处置（2026-12-27 改走 v5/generate 后）。

历史：`llm_utils_chat`（v3）在 2026-12-18 起对第三方网关系统性返回
`403 {"code":4011,"message":"access_rejected [U002]"}`（路由级封禁，换号无用），
当时做过一个「(region, model) 级 120s 短标记」把整通道短路。

2026-12-27 起 CN 原生通道改走 **v5/generate（明文 SSE）**，U002 不再出现；
v5 的普通错误（4011 `exceeded the rate limit` 等）照常按 ``_sse_error_status``
映射成 429 → 账号额度冷却 + 换号。**不再保留整通道短路**——一个偶发错误不该
把整个模型标死。

本文件现在锁的是「普通 403 / 4011 仍走账号级 failover」以及版本头常量。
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


def _forward(p: TraeProvider, model: str = "kimi-k3.2-flash", protocol: str = "openai"):
    return p.forward(
        {"model": model, "messages": [{"role": "user", "content": "hi"}]}, protocol)


@pytest.fixture(autouse=True)
def _clear_state():
    failover._cooldowns.clear()
    yield
    failover._cooldowns.clear()


# -- 旧 U002 短路已删除 -------------------------------------------------------


def test_route_block_short_circuit_removed():
    """整通道 120s 短标记已随 v5 迁移删除（属性不应再存在）。"""
    for name in ("_is_route_blocked", "_mark_route_blocked", "_route_blocked_recently"):
        assert not hasattr(prov, name), f"U002 旧短路 {name} 应已删除"


# -- 普通 403 仍走账号级换号（不被改动误伤） -----------------------------------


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


def test_4011_sse_frame_still_maps_to_quota_429_and_rotates():
    """v5 的真实 4011（exceeded rate limit）→ 429 额度冷却 + 换号。"""
    frame = ('data:{"error":{"code":4011,'
             '"message":"exceeded the rate limit","type":"api_error"}}')
    exc = prov._account_error_from_frame(frame)
    assert exc is not None
    assert exc.status_code == 429
    assert exc.trae_sse_code == 4011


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
