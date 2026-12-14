"""qoder 转发主链路 + 多账号 failover 测试（离线，httpx.MockTransport）。

模式照 test_kimi_failover.py：
- 假上游按 ``Cosy-User``（uid）路由 canned 响应，uid 由打桩的
  ``ensure_account_token`` 生成（``uid-<account_id>``），顺带断言账号归属；
- qoder 上游是 COSY 信封：成功帧 ``data:{"headers":…,"body":"<内层 json>"}``，
  带内错误帧 ``data:{"code":"112","message":"…"}``；
- 闸门类场景（流式）必须在**单个 event loop** 里跑完 forward + 消费：
  ``_ReplayStream`` 续跑的行迭代器跨 asyncio.run 边界会炸。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from fastapi import HTTPException

from buddy_proxy.core.metrics import ACCOUNT_META
from buddy_proxy.qoder import failover
from buddy_proxy.qoder import provider as qoder_provider
from buddy_proxy.qoder.credentials import save_account_cred
from buddy_proxy.qoder.provider import QoderProvider


# ---------------------------------------------------------------------------
# 基建
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _fresh_cooldowns():
    """每个用例都从干净的冷却/轮询状态开始。

    ⚠ 必须同时清 ``_rotation_index`` 与 ``_weights``：2026-11-12 引入轮询后，
    这两个是**模块级累积状态**，不清会让上一个用例的账号数/索引影响下一个，
    表现是「单独跑过、一起跑挂」（踩过：3 个用例互相污染）。
    """
    failover._cooldowns.clear()
    failover._rotation_index.clear()
    failover._weights.clear()
    yield
    failover._cooldowns.clear()
    failover._rotation_index.clear()
    failover._weights.clear()


def _write_account(acct_id: str, *, region: str = "cn") -> None:
    save_account_cred({
        "account_id": acct_id,
        "token": f"dt-{acct_id}",
        "uid": f"uid-{acct_id}",
        "machine_id": f"m-{acct_id}",
        "refresh_token": f"rt-{acct_id}",
        "expires_at_ms": 9999999999000,
        "name": "",
        "email": f"{acct_id}@qoder.example.com",
        "region": region,
        "plan": "",
        "source": "state",
    })


class _ChunkedBody(httpx.AsyncByteStream):
    """真实一次性流：分块交付，闸门消费过就不许再开。"""

    def __init__(self, chunks: list[bytes]):
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk


class _Upstream:
    """按 ``Cosy-User``（uid）路由 canned 响应；记录每次命中的 uid（= 账号归属）。"""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.routes: dict[str, Any] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        uid = request.headers.get("Cosy-User", "").strip()
        self.calls.append(uid)
        route = self.routes.get(uid)
        if route is None:
            return httpx.Response(500, json={"error": {"message": f"no route {uid}"}})
        return route(request)


def _patch_token(monkeypatch) -> list[tuple[str, bool]]:
    """打桩 ensure_account_token（provider 命名空间）：token 与 cred 同源返回。

    返回调用记录 ``[(account_id, force_refresh)]``。
    """
    calls: list[tuple[str, bool]] = []

    def fake(account_id, *, force_refresh=False):
        calls.append((account_id, force_refresh))
        return (f"dt-{account_id}", {
            "account_id": account_id,
            "token": f"dt-{account_id}",
            "uid": f"uid-{account_id}",
            "machine_id": f"m-{account_id}",
            "refresh_token": f"rt-{account_id}",
            "expires_at_ms": 9999999999000,
            "email": f"{account_id}@qoder.example.com",
            "region": "cn",
            "plan": "",
            "source": "state",
        })

    monkeypatch.setattr("buddy_proxy.qoder.provider.ensure_account_token", fake)
    return calls


def _cosy_frame(inner: dict) -> bytes:
    """COSY 信封成功帧（内层是 OpenAI chunk）。"""
    envelope = {"headers": {}, "body": json.dumps(inner)}
    return f"data: {json.dumps(envelope)}\n\n".encode()


def _cosy_error(code: str, message: str) -> bytes:
    """COSY 带内错误帧（HTTP 200，body 里是 code/message）。"""
    envelope = {"code": code, "message": message}
    return f"data: {json.dumps(envelope)}\n\n".encode()


def _cosy_nested_error(code: str, message: str) -> bytes:
    """qoderintl 实测形态：112 不在信封顶层，而在 body 的内层 JSON。"""
    envelope = {"headers": {}, "body": json.dumps({"code": code, "message": message})}
    return f"data: {json.dumps(envelope)}\n\n".encode()


def _text_stream(text: str) -> httpx.Response:
    """成功流：一个带 content 的 chunk + finish/usage + [DONE]。"""
    chunks = [
        _cosy_frame({"choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}),
        _cosy_frame({"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}),
        _cosy_frame({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                     "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}}),
        b"data: [DONE]\n\n",
    ]
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          stream=_ChunkedBody(chunks))


def _run(monkeypatch, upstream_routes: dict[str, Any], body: dict,
         protocol: str = "openai"):
    """起 provider + MockTransport，跑 forward。"""
    up = _Upstream()
    up.routes.update(upstream_routes)
    token_calls = _patch_token(monkeypatch)

    prov = QoderProvider()
    meta: dict[str, Any] = {}
    holder = ACCOUNT_META.set(meta)
    try:
        async def _go():
            # forward 内部每次尝试都新建 AsyncClient——换成 MockTransport 需要
            # 包一层 transport 工厂；这里改用 patch httpx.AsyncClient。
            return await prov.forward(body, protocol)
        # patch：让 forward 里的 httpx.AsyncClient 走 MockTransport
        real_client = httpx.AsyncClient

        def client_factory(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(up)
            kwargs.pop("timeout", None)  # MockTransport 不吃 timeout 组合
            return real_client(*args, **kwargs)

        monkeypatch.setattr("buddy_proxy.qoder.provider.httpx.AsyncClient", client_factory)
        resp = asyncio.run(_go())
        return resp, up.calls, token_calls, meta
    finally:
        ACCOUNT_META.reset(holder)


def _run_stream(monkeypatch, upstream_routes: dict[str, Any], body: dict,
                protocol: str = "openai") -> tuple[bytes, list[str], list, dict]:
    """流式：单 loop 跑完 forward + 消费（见模块 docstring）。"""
    up = _Upstream()
    up.routes.update(upstream_routes)
    token_calls = _patch_token(monkeypatch)

    prov = QoderProvider()
    meta: dict[str, Any] = {}
    holder = ACCOUNT_META.set(meta)

    async def _go():
        resp = await prov.forward(body, protocol)
        chunks = []
        async for piece in resp.body_iterator:
            chunks.append(piece if isinstance(piece, bytes) else piece.encode())
        return b"".join(chunks)

    real_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(up)
        kwargs.pop("timeout", None)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("buddy_proxy.qoder.provider.httpx.AsyncClient", client_factory)
    try:
        body_bytes = asyncio.run(_go())
    finally:
        ACCOUNT_META.reset(holder)
    return body_bytes, up.calls, token_calls, meta


# ---------------------------------------------------------------------------
# failover 编排
# ---------------------------------------------------------------------------

def test_single_account_success_nonstream(monkeypatch):
    _write_account("acct-a")
    routes = {"uid-acct-a": lambda req: _text_stream("pong")}
    resp, calls, _, meta = _run(
        monkeypatch, routes,
        {"model": "qwen3.8-flash", "messages": [{"role": "user", "content": "hi"}],
         "stream": False})
    assert resp.status_code == 200
    payload = json.loads(resp.body)
    assert payload["choices"][0]["message"]["content"] == "pong"
    assert calls == ["uid-acct-a"]
    assert meta.get("account") == "acct-a", "ACCOUNT_META 打标实际服务账号"


def test_failover_on_inband_112_error(monkeypatch):
    """带内 112（权益门/额度尽）：冷却换号，第二个账号出字。"""
    _write_account("acct-a")
    _write_account("acct-b")
    routes = {
        "uid-acct-a": lambda req: httpx.Response(
            200, headers={"content-type": "text/event-stream"},
            stream=_ChunkedBody([_cosy_error("112", '{"pricingUrl":"https://qoder.com.cn/pricing"}')])),
        "uid-acct-b": lambda req: _text_stream("from-b"),
    }
    body_bytes, calls, _, meta = _run_stream(
        monkeypatch, routes,
        {"model": "qwen3.8-flash", "messages": [{"role": "user", "content": "hi"}],
         "stream": True})
    assert b"from-b" in body_bytes
    assert calls == ["uid-acct-a", "uid-acct-b"], "112 带内错误触发换号"
    assert meta.get("account") == "acct-b"
    # 账号 a 被冷却
    left, kind = failover.cooldown_left("acct-a")
    assert left > 0 and kind == "quota"


def test_failover_on_nested_body_112_error(monkeypatch):
    """body 内层 112 也必须换号，不能把零额度账号的权益门当普通内容透传。"""
    monkeypatch.setenv("QODER_REGION", "global")
    _write_account("acct-a", region="global")
    _write_account("acct-b", region="global")
    routes = {
        "uid-acct-a": lambda req: httpx.Response(
            200, headers={"content-type": "text/event-stream"},
            stream=_ChunkedBody([_cosy_nested_error(
                "112", '{"pricingUrl":"https://qoder.com/pricing?client=qoder"}')])),
        "uid-acct-b": lambda req: _text_stream("from-global-b"),
    }
    body_bytes, calls, _, meta = _run_stream(
        monkeypatch, routes,
        {"model": "qwen3.8-flash", "messages": [{"role": "user", "content": "hi"}],
         "stream": True})
    assert b"from-global-b" in body_bytes
    assert calls == ["uid-acct-a", "uid-acct-b"]
    assert meta.get("account") == "acct-b"
    left, kind = failover.cooldown_left("acct-a")
    assert left > 0 and kind == "quota"


def test_failover_on_http_429(monkeypatch):
    """HTTP 429：冷却换号。"""
    _write_account("acct-a")
    _write_account("acct-b")
    routes = {
        "uid-acct-a": lambda req: httpx.Response(429, text="rate limited"),
        "uid-acct-b": lambda req: _text_stream("ok"),
    }
    body_bytes, calls, _, _ = _run_stream(
        monkeypatch, routes,
        {"model": "qwen3.8-flash", "messages": [{"role": "user", "content": "hi"}],
         "stream": True})
    assert b"ok" in body_bytes
    assert calls == ["uid-acct-a", "uid-acct-b"]
    left, kind = failover.cooldown_left("acct-a")
    assert left > 0 and kind == "quota"
    # 回归：失败账号不能被误调用 mark_success，只有实际成功出字的 acct-b 才加权
    assert failover._weights[("cn", "acct-a")] < 0
    assert failover._weights[("cn", "acct-b")] > 0


def test_forward_respects_priority_over_uuid_and_does_not_rotate(monkeypatch):
    """未开负载均衡时，即使 #3 账号 UUID 更小，也必须先用 #1、不会轮转到 #3。"""
    monkeypatch.setenv("QODER_REGION", "global")
    # priority 0 的 UUID 字母序故意大于 priority 1/2
    _write_account("4e22-acct-1", region="global")
    _write_account("01a1-acct-2", region="global")
    _write_account("01a0-acct-3-zero", region="global")
    up = _Upstream()
    up.routes.update({
        "uid-4e22-acct-1": lambda req: _text_stream("ok-1"),
        "uid-01a1-acct-2": lambda req: _text_stream("ok-2"),
        "uid-01a0-acct-3-zero": lambda req: httpx.Response(
            200, headers={"content-type": "text/event-stream"},
            stream=_ChunkedBody([_cosy_nested_error(
                "112", '{"pricingUrl":"https://qoder.com/pricing"}')])),
    })
    _patch_token(monkeypatch)
    real_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(up)
        kwargs.pop("timeout", None)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("buddy_proxy.qoder.provider.httpx.AsyncClient", client_factory)
    prov = QoderProvider()

    for _ in range(4):
        meta: dict[str, Any] = {}
        holder = ACCOUNT_META.set(meta)
        try:
            async def _go():
                resp = await prov.forward(
                    {"model": "qwen3.8-flash",
                     "messages": [{"role": "user", "content": "hi"}],
                     "stream": True},
                    "openai",
                )
                chunks = []
                async for piece in resp.body_iterator:
                    chunks.append(piece if isinstance(piece, bytes) else piece.encode())
                return b"".join(chunks)

            body_bytes = asyncio.run(_go())
        finally:
            ACCOUNT_META.reset(holder)
        assert b"ok-1" in body_bytes
        assert meta.get("account") == "4e22-acct-1"

    assert up.calls == ["uid-4e22-acct-1"] * 4


def test_401_force_refresh_then_failover(monkeypatch):
    """401 先强刷同账号重试，仍 401 冷却换号。"""
    _write_account("acct-a")
    _write_account("acct-b")
    routes = {
        "uid-acct-a": lambda req: httpx.Response(401, text="unauthorized"),
        "uid-acct-b": lambda req: _text_stream("ok"),
    }
    _, calls, token_calls, _ = _run_stream(
        monkeypatch, routes,
        {"model": "qwen3.8-flash", "messages": [{"role": "user", "content": "hi"}],
         "stream": True})
    # acct-a 被试两次（含 force_refresh=True 的强刷重试）
    a_calls = [c for c in token_calls if c[0] == "acct-a"]
    assert len(a_calls) == 2 and a_calls[1][1] is True, "401 强刷重试同账号"


def test_all_accounts_cooldown_fast_fail(monkeypatch):
    """全部冷却：429 快速失败，不触网。"""
    _write_account("acct-a")
    _write_account("acct-b")
    failover.mark_cooldown("acct-a", quota=True, reason="测试")
    failover.mark_cooldown("acct-b", quota=True, reason="测试")
    with pytest.raises(HTTPException) as exc_info:
        _run(monkeypatch, {}, {"model": "qwen3.8-flash",
                               "messages": [{"role": "user", "content": "hi"}],
              "stream": False})
    assert exc_info.value.status_code == 429
    assert "冷却" in str(exc_info.value.detail)


def test_no_account_in_region_gives_400_not_401(monkeypatch):
    """主区域无可用账号（账号都在其它区域）：400 提示跨区不自动切换。

    **不能用 401/authentication_error**：那是「凭据失效」的语义，客户端
    （Kimi）会直接弹 ``provider.auth_error`` 让人重新登录，而真正该做的是
    「把账号导入对应区域子通道」。这是配置问题，不是鉴权问题，且属于确定性
    错误——换号重试都不会成功，所以用 400。
    """
    _write_account("gl-a", region="global")
    with pytest.raises(HTTPException) as exc_info:
        _run(monkeypatch, {}, {"model": "qwen3.8-flash",
                               "messages": [{"role": "user", "content": "hi"}],
              "stream": False})
    exc = exc_info.value
    assert exc.status_code == 400, "区域不匹配是配置问题，不该伪装成鉴权失败"
    assert "跨区" in str(exc.detail)
    assert "authentication_error" not in str(exc.detail), (
        "authentication_error 会触发客户端重新登录流程，掩盖真因")


# ---------------------------------------------------------------------------
# 10605 排队（RESOURCE_LIMIT）：同账号等过上游给的秒数后重放，不冷却不换号
# ---------------------------------------------------------------------------

#: 线上实报的三层嵌套错误串（外层信封 body 内的 code/message，尾随 ``| code=403``）。
_10605_REAL = (
    '{"code":"10605","message":"{\\"isQueued\\":true,\\"modelKey\\":\\"dfmodel\\",'
    '\\"queueCount\\":0,\\"queueType\\":\\"p3\\",\\"retryAfterSeconds\\":30,'
    '\\"serviceAvailable\\":false,\\"subCode\\":\\"RESOURCE_LIMIT\\",\\"waitTime\\":30}",'
    '"subCode":"RESOURCE_LIMIT"} | code=403'
)


def test_queue_wait_seconds_parses_real_payload():
    """三层嵌套 + 尾随 ``| code=403`` 的 10605 串必须挖出 retryAfterSeconds。"""
    assert qoder_provider._queue_wait_seconds(_10605_REAL) == 30.0
    # 非 10605 一律 None（不能把其它 403 也当排队）
    assert qoder_provider._queue_wait_seconds('{"code":"112"}') is None
    # 认出 10605 但挖不到秒数：退回封顶值（等一会儿总比立刻失败好）
    assert qoder_provider._queue_wait_seconds(
        '{"code":"10605","message":"busy"}') == qoder_provider._QUEUE_WAIT_MAX_S
    # 上游给离谱大数时封顶
    big = '{"code":"10605","message":"{\\"retryAfterSeconds\\":99999}"}'
    assert qoder_provider._queue_wait_seconds(big) == qoder_provider._QUEUE_WAIT_MAX_S


def test_classify_frame_routes_10605_to_queue_wait():
    frame = json.dumps({"code": "10605", "message": "queued",
                        "subCode": "RESOURCE_LIMIT"})
    assert qoder_provider._classify_frame(frame).startswith("queue_wait:")


def _queue_then_ok(monkeypatch, waits: list[float]) -> None:
    """把 asyncio.sleep 换成记录秒数（真 sleep 30s 测试挂死）。"""
    async def fake_sleep(secs):
        waits.append(float(secs))

    monkeypatch.setattr(qoder_provider.asyncio, "sleep", fake_sleep)


def test_10605_waits_same_account_then_replays(monkeypatch):
    """10605 → 按 retryAfterSeconds 原地等 → 重发同一账号；不冷却、不换号。"""
    _write_account("acct-a")
    _write_account("acct-b")
    hits = {"a": 0}

    def route_a(req):
        hits["a"] += 1
        if hits["a"] == 1:
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"},
                stream=_ChunkedBody([_cosy_error(
                    "10605", '{"retryAfterSeconds":2,"subCode":"RESOURCE_LIMIT"}')]))
        return _text_stream("after-wait")

    routes = {"uid-acct-a": route_a,
              "uid-acct-b": lambda req: _text_stream("from-b")}
    waits: list[float] = []
    _queue_then_ok(monkeypatch, waits)
    body_bytes, calls, _, meta = _run_stream(
        monkeypatch, routes,
        {"model": "deepseek-v4.1-flash",
         "messages": [{"role": "user", "content": "hi"}], "stream": True})
    assert b"after-wait" in body_bytes
    assert calls == ["uid-acct-a", "uid-acct-a"], "排队必须同账号重放，不该换号"
    assert waits == [2.0], "等上游给的 retryAfterSeconds"
    assert failover.cooldown_left("acct-a")[0] <= 0, "排队不是账号故障，不冷却"
    assert meta.get("account") == "acct-a"


def test_10605_exhausted_fails_over_without_cooldown(monkeypatch):
    """轮数用尽但请求级预算还有剩：不冷却，换下一个账号。"""
    monkeypatch.setattr(qoder_provider, "_QUEUE_WAIT_MAX_ROUNDS", 1)
    _write_account("acct-a")
    _write_account("acct-b")

    def always_queued(req):
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"},
            stream=_ChunkedBody([_cosy_error(
                "10605", '{"retryAfterSeconds":1}')]))

    routes = {"uid-acct-a": always_queued,
              "uid-acct-b": lambda req: _text_stream("from-b")}
    waits: list[float] = []
    _queue_then_ok(monkeypatch, waits)
    body_bytes, calls, _, meta = _run_stream(
        monkeypatch, routes,
        {"model": "deepseek-v4.1-flash",
         "messages": [{"role": "user", "content": "hi"}], "stream": True})
    assert b"from-b" in body_bytes
    assert calls == ["uid-acct-a"] * 2 + ["uid-acct-b"]
    assert waits == [1.0]
    assert failover.cooldown_left("acct-a")[0] <= 0
    assert meta.get("account") == "acct-b"


def test_10605_wait_budget_is_request_level(monkeypatch):
    """等满请求级总预算（60s）后立刻放弃：不再睡满下一轮，也不换号空等。"""
    _write_account("acct-a")
    _write_account("acct-b")

    def always_queued(req):
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"},
            stream=_ChunkedBody([_cosy_error(
                "10605", '{"retryAfterSeconds":30}')]))

    routes = {"uid-acct-a": always_queued, "uid-acct-b": always_queued}
    waits: list[float] = []
    _queue_then_ok(monkeypatch, waits)
    with pytest.raises(Exception) as exc_info:
        _run_stream(monkeypatch, routes,
                    {"model": "deepseek-v4.1-flash",
                     "messages": [{"role": "user", "content": "hi"}], "stream": True})
    exc = exc_info.value
    assert exc.status_code == 429, "排队超时必须是可重试的 429，model_order 才会换档"
    assert exc.detail["error"]["type"] == "rate_limit_error"
    # 30 + 30 = 60 打满；第三轮发现预算为 0，不睡
    assert sum(waits) == qoder_provider._QUEUE_WAIT_MAX_S
    assert all(w <= 30.0 for w in waits)
    assert failover.cooldown_left("acct-a")[0] <= 0, "排队不是账号故障，不冷却"


def test_10605_last_partial_wait_uses_remaining_budget(monkeypatch):
    """总预算用尽后不再睡第二轮：只睡预算内的时长，然后立刻报 429。"""
    monkeypatch.setattr(qoder_provider, "_QUEUE_WAIT_MAX_S", 30.0)
    _write_account("acct-a")

    def queued_huge(req):
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"},
            stream=_ChunkedBody([_cosy_error(
                "10605", '{"retryAfterSeconds":99999}')]))

    waits: list[float] = []
    _queue_then_ok(monkeypatch, waits)
    # 上游要 99999s 被封顶到总预算 30s：睡满一轮；第二轮预算为 0 → 不睡，直接 429
    with pytest.raises(Exception) as exc_info:
        _run_stream(monkeypatch, {"uid-acct-a": queued_huge},
                    {"model": "deepseek-v4.1-flash",
                     "messages": [{"role": "user", "content": "hi"}], "stream": True})
    assert exc_info.value.status_code == 429
    assert exc_info.value.detail["error"]["type"] == "rate_limit_error"
    assert waits == [30.0], "预算 30s 睡满一轮；第二轮预算为 0，不睡"
    assert failover.cooldown_left("acct-a")[0] <= 0


def test_cooldown_probe_reports_pool_state(monkeypatch):
    """排队 429 之后换档层会问「池里还有号吗」：有号就不该锁整条通道。"""
    prov = QoderProvider()
    assert prov.cooldown_probe("deepseek-v4.1-flash") is False, "没账号就是没后备"
    _write_account("acct-a")
    _write_account("acct-b")
    assert prov.cooldown_probe("deepseek-v4.1-flash") is True
    failover.mark_cooldown("acct-a", quota=True, reason="测试")
    failover.mark_cooldown("acct-b", quota=True, reason="测试")
    assert prov.cooldown_probe("deepseek-v4.1-flash") is False, "全冷却 = 没后备"


def test_cooldown_probe_does_not_gate_on_model_name(monkeypatch):
    """未登记的模型名不影响「池里还有没有号」：有号照样答 True。

    ``resolve_key`` 对未知名字原样返回（前向兼容），拿它当门槛只会让新模型
    的排队退化成整条通道冷却。
    """
    prov = QoderProvider()
    _write_account("acct-a")
    assert prov.cooldown_probe("brand-new-model-not-in-catalog") is True


def test_empty_stream_before_first_event_fails_over(monkeypatch):
    """首个语义事件前 EOF（假成功）：换号重试。"""
    _write_account("acct-a")
    _write_account("acct-b")
    routes = {
        # acct-a：200 但流里只有尾帧（无 body）→ eof
        "uid-acct-a": lambda req: httpx.Response(
            200, headers={"content-type": "text/event-stream"},
            stream=_ChunkedBody([b"event:finish\n\n"])),
        "uid-acct-b": lambda req: _text_stream("real"),
    }
    body_bytes, calls, _, _ = _run_stream(
        monkeypatch, routes,
        {"model": "qwen3.8-flash", "messages": [{"role": "user", "content": "hi"}],
         "stream": True})
    assert b"real" in body_bytes
    assert calls == ["uid-acct-a", "uid-acct-b"], "空流假成功触发换号"
