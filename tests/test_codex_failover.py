"""codex 转发主链路 + 多账号 failover 测试（离线，httpx.MockTransport）。

模式照 test_kimi_failover.py：

- 假上游按 ``Authorization: Bearer <token>`` 路由 canned 响应，token 由打桩的
  ``ensure_account_token`` 生成（``tok-<account_id>``），顺带断言账号归属；
- 上游是 **Responses** 协议（SSE 事件 ``response.output_text.delta`` 等），
  不是 chat completions；
- 流式响应用 ``_ChunkedBody`` 真实一次性流；
- 闸门类场景（流式）必须在**单个 event loop** 里跑完 forward + 消费，
  否则 ``_ReplayStream`` 续跑的行迭代器会炸。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from fastapi import HTTPException

from buddy_proxy.codex import failover
from buddy_proxy.codex.credentials import save_account_cred
from buddy_proxy.codex.provider import CodexProvider
from buddy_proxy.core.metrics import ACCOUNT_META


@pytest.fixture(autouse=True)
def _fresh_cooldowns():
    failover._cooldowns.clear()
    yield
    failover._cooldowns.clear()


def _write_account(acct_id: str, *, email: str = "", plan: str = "plus") -> None:
    save_account_cred({
        "account_id": acct_id,
        "type": "codex",
        "access_token": f"stale-{acct_id}",
        "refresh_token": f"rt-{acct_id}",
        "expired": "2099-01-01T00:00:00Z",
        "chatgpt_account_id": f"acc-{acct_id}",
        "email": email or f"{acct_id}@example.com",
        "plan_type": plan,
    })


class _ChunkedBody(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]):
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk


class _RaisingStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        raise httpx.TimeoutException("read timed out")
        yield b""  # pragma: no cover


class _Upstream:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.requests: list[httpx.Request] = []
        self.routes: dict[str, Any] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        token = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        self.calls.append(token)
        self.requests.append(request)
        route = self.routes.get(token)
        if route is None:
            return httpx.Response(500, json={"error": {"message": f"no route {token}"}})
        return route(request)


def _patch_token(monkeypatch) -> list[tuple[str, bool]]:
    calls: list[tuple[str, bool]] = []

    def fake(account_id, *, force_refresh=False):
        calls.append((account_id, force_refresh))
        return (f"tok-{account_id}", {
            "chatgpt_account_id": f"acc-{account_id}",
        })

    monkeypatch.setattr("buddy_proxy.codex.provider.ensure_account_token", fake)
    return calls


def _sse_events(*events: tuple[str, dict]) -> bytes:
    out = []
    for name, payload in events:
        out.append(f"event: {name}\ndata: {json.dumps(payload)}\n\n")
    return "".join(out).encode()


def _ok_stream(text: str = "pong") -> httpx.Response:
    body = _sse_events(
        ("response.created", {"type": "response.created", "response": {"id": "r1"}}),
        ("response.output_item.added", {"item": {"type": "message", "id": "m1"}}),
        ("response.output_text.delta", {"delta": text}),
        ("response.completed", {"response": {"id": "r1", "usage": {
            "input_tokens": 3, "output_tokens": 2, "total_tokens": 5}}}),
    )
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          stream=_ChunkedBody([body]))


def _final_response(text: str, *, id: str = "resp_1") -> dict:
    return {
        "id": id, "object": "response", "status": "completed",
        "output": [{"type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": text}]}],
        "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
    }


def _ok_json(text: str = "pong") -> httpx.Response:
    """**SSE** 终态：上游 /responses 只接受 stream=true（实测硬约束），
    非流式请求也是先收完整条流再聚合，所以假上游要发 SSE 而不是 JSON。"""
    body = _sse_events((
        "response.completed",
        {"type": "response.completed", "response": _final_response(text, id="r1")},
    ))
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          stream=_ChunkedBody([body]))


def _error(status: int, retry_after: str | None = None):
    headers = {"Retry-After": retry_after} if retry_after else None
    return lambda req: httpx.Response(
        status, json={"error": {"message": f"HTTP {status}"}}, headers=headers)


@pytest.fixture
def two_accounts():
    _write_account("acct-a", email="a@x.y")   # priority 0（主号）
    _write_account("acct-b", email="b@x.y")   # priority 1（备号）
    upstream = _Upstream()
    prov = CodexProvider()
    from buddy_proxy.codex import provider as codex_provider
    prov._client = httpx.AsyncClient(
        transport=httpx.MockTransport(upstream),
        timeout=codex_provider._TIMEOUT_NONSTREAM)
    # 通道级网络故障窗口是模块级状态，会跨测试残留；每个用例从「上游健康」起步。
    codex_provider._NET_DOWN_UNTIL = 0.0
    return prov, upstream


def _body(**over) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": "codex/gpt-5.6-terra",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": False,
    }
    body.update(over)
    return body


def _run(prov, body, protocol: str = "openai"):
    return asyncio.run(prov.forward(body, protocol))


async def _consume(resp) -> str:
    """把 StreamingResponse 的 body 读干净（流式断言用）。"""
    out = []
    async for raw in resp.body_iterator:
        out.append(raw.decode() if isinstance(raw, bytes) else raw)
    return "".join(out)


def _run_stream_text(prov, body, protocol: str = "openai") -> str:
    """跑一次流式请求并把整条流读成文本（forward + 消费同一 event loop）。"""

    async def _go():
        resp = await prov.forward(body, protocol)
        return await _consume(resp)

    return asyncio.run(_go())


# ---------------------------------------------------------------------------
# 基础
# ---------------------------------------------------------------------------

def test_models_catalog():
    prov = CodexProvider()
    ids = [m["id"] for m in prov.models()]
    # 目录会被「↻ 重新拉取」改写（上游按代际增删），这里只钉「首个可见
    # 模型是默认模型」与相关别名，不把具体 slug 写死。
    assert ids[0] in {"gpt-6.1-sol", "gpt-6-sol"}, "目录首条 = 默认模型"
    assert prov.accepts_model(ids[0])
    assert prov.accepts_model(f"codex/{ids[0]}")
    assert "gpt-6.1-sol" in ids and "gpt-6-astra" in ids
    assert not prov.accepts_model("kimi-for-coding")
    assert prov.resolve_model("codex/gpt-5.6-terra") == "gpt-5.6-terra"
    assert prov.resolve_model("nope") is None


def test_ensure_auth_without_accounts():
    prov = CodexProvider()
    with pytest.raises(HTTPException) as exc:
        prov.ensure_auth()
    assert exc.value.status_code == 401


def test_unknown_model_rejected(monkeypatch, two_accounts):
    prov, upstream = two_accounts
    _patch_token(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        _run(prov, _body(model="codex/nonexistent"))
    assert exc.value.status_code == 400
    assert upstream.calls == []


def test_upstream_request_shape(monkeypatch, two_accounts):
    """上游请求必须打到 /responses，带伪装头与 Chatgpt-Account-Id。"""
    prov, upstream = two_accounts
    _patch_token(monkeypatch)
    upstream.routes["tok-acct-a"] = lambda req: _ok_json("pong")
    resp = _run(prov, _body())
    assert resp.status_code == 200

    req = upstream.requests[0]
    assert str(req.url) == "https://chatgpt.com/backend-api/codex/responses"
    assert req.headers["Chatgpt-Account-Id"] == "acc-acct-a"
    assert req.headers["Originator"] == "codex-tui"
    assert "codex-tui" in req.headers["User-Agent"]
    sent = json.loads(req.content)
    assert sent["model"] == "gpt-5.6-terra"
    assert sent["input"][0]["role"] == "user"
    assert "instructions" in sent


def test_nonstream_openai_protocol(monkeypatch, two_accounts):
    prov, upstream = two_accounts
    _patch_token(monkeypatch)
    upstream.routes["tok-acct-a"] = lambda req: _ok_json("pong")
    resp = _run(prov, _body(), "openai")
    payload = json.loads(resp.body)
    assert payload["object"] == "chat.completion"
    assert payload["choices"][0]["message"]["content"] == "pong"
    assert payload["usage"]["total_tokens"] == 5


def test_nonstream_responses_protocol_passthrough(monkeypatch, two_accounts):
    """responses 客户端拿到的是上游 response 对象，不经 chat 投影。"""
    prov, upstream = two_accounts
    _patch_token(monkeypatch)
    upstream.routes["tok-acct-a"] = lambda req: _ok_json("pong")
    resp = _run(prov, _body(), "responses")
    payload = json.loads(resp.body)
    assert payload["object"] == "response"
    assert payload["output"][0]["type"] == "message"


def test_nonstream_anthropic_protocol(monkeypatch, two_accounts):
    prov, upstream = two_accounts
    _patch_token(monkeypatch)
    upstream.routes["tok-acct-a"] = lambda req: _ok_json("pong")
    resp = _run(prov, _body(), "anthropic")
    payload = json.loads(resp.body)
    assert payload["type"] == "message"
    assert payload["content"][0]["text"] == "pong"


def test_stream_openai_protocol(monkeypatch, two_accounts):
    prov, upstream = two_accounts
    _patch_token(monkeypatch)
    upstream.routes["tok-acct-a"] = lambda req: _ok_stream("pong")

    async def _go():
        resp = await prov.forward(_body(stream=True), "openai")
        chunks = []
        async for raw in resp.body_iterator:
            text = raw.decode() if isinstance(raw, bytes) else raw
            for line in text.splitlines():
                if line.startswith("data: ") and line[6:] != "[DONE]":
                    chunks.append(json.loads(line[6:]))
        return chunks

    chunks = asyncio.run(_go())
    text = "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks)
    assert text == "pong"


def test_stream_responses_protocol_passthrough(monkeypatch, two_accounts):
    prov, upstream = two_accounts
    _patch_token(monkeypatch)
    upstream.routes["tok-acct-a"] = lambda req: _ok_stream("pong")

    async def _go():
        resp = await prov.forward(_body(stream=True), "responses")
        out = []
        async for raw in resp.body_iterator:
            out.append(raw.decode() if isinstance(raw, bytes) else raw)
        return "".join(out)

    text = asyncio.run(_go())
    assert "response.output_text.delta" in text
    assert "pong" in text


def test_stream_anthropic_protocol(monkeypatch, two_accounts):
    prov, upstream = two_accounts
    _patch_token(monkeypatch)
    upstream.routes["tok-acct-a"] = lambda req: _ok_stream("pong")

    async def _go():
        resp = await prov.forward(_body(stream=True), "anthropic")
        out = []
        async for raw in resp.body_iterator:
            out.append(raw.decode() if isinstance(raw, bytes) else raw)
        return "".join(out)

    text = asyncio.run(_go())
    assert "message_start" in text
    assert "content_block_delta" in text
    assert "pong" in text


# ---------------------------------------------------------------------------
# failover
# ---------------------------------------------------------------------------

def test_429_fails_over_and_cools_down(monkeypatch, two_accounts):
    prov, upstream = two_accounts
    _patch_token(monkeypatch)
    upstream.routes["tok-acct-a"] = _error(429, retry_after="120")
    upstream.routes["tok-acct-b"] = lambda req: _ok_json("from-b")
    resp = _run(prov, _body())
    assert json.loads(resp.body)["choices"][0]["message"]["content"] == "from-b"
    assert upstream.calls == ["tok-acct-a", "tok-acct-b"]
    left, kind = failover.cooldown_left("acct-a")
    assert left > 0
    assert kind == "quota"


def test_403_fails_over(monkeypatch, two_accounts):
    prov, upstream = two_accounts
    _patch_token(monkeypatch)
    upstream.routes["tok-acct-a"] = _error(403)
    upstream.routes["tok-acct-b"] = lambda req: _ok_json("from-b")
    resp = _run(prov, _body())
    assert json.loads(resp.body)["choices"][0]["message"]["content"] == "from-b"
    assert failover.cooldown_left("acct-a")[0] > 0


def test_401_forces_refresh_then_fails_over(monkeypatch, two_accounts):
    prov, upstream = two_accounts
    token_calls = _patch_token(monkeypatch)
    upstream.routes["tok-acct-a"] = _error(401)   # 强刷后仍是同一个 tok → 仍 401
    upstream.routes["tok-acct-b"] = lambda req: _ok_json("from-b")
    resp = _run(prov, _body())
    assert json.loads(resp.body)["choices"][0]["message"]["content"] == "from-b"
    # acct-a 试两次（原始 + 强刷），然后换 acct-b
    assert token_calls == [("acct-a", False), ("acct-a", True), ("acct-b", False)]
    assert failover.cooldown_left("acct-a")[0] > 0


def test_business_4xx_passthrough_without_failover(monkeypatch, two_accounts):
    """400（模型参数不合法）换号没意义，原样透传。"""
    prov, upstream = two_accounts
    _patch_token(monkeypatch)
    upstream.routes["tok-acct-a"] = _error(400)
    resp = _run(prov, _body())
    assert resp.status_code == 400
    assert upstream.calls == ["tok-acct-a"]


def test_all_accounts_cooling_returns_429(monkeypatch, two_accounts):
    prov, upstream = two_accounts
    _patch_token(monkeypatch)
    failover.mark_cooldown("acct-a", quota=True)
    failover.mark_cooldown("acct-b", quota=True)
    with pytest.raises(HTTPException) as exc:
        _run(prov, _body())
    assert exc.value.status_code == 429
    assert upstream.calls == []


def test_all_accounts_fail_returns_502(monkeypatch, two_accounts):
    prov, upstream = two_accounts
    _patch_token(monkeypatch)
    upstream.routes["tok-acct-a"] = _error(500)
    upstream.routes["tok-acct-b"] = _error(500)
    resp = _run(prov, _body())
    # 5xx 不换号（透传），只有 acct-a 被打过
    assert resp.status_code == 500
    assert upstream.calls == ["tok-acct-a"]


def test_account_meta_marked(monkeypatch, two_accounts):
    prov, upstream = two_accounts
    _patch_token(monkeypatch)
    upstream.routes["tok-acct-a"] = lambda req: _ok_json()
    seen: dict[str, Any] = {}

    async def _go():
        meta = {"x": 1}
        token = ACCOUNT_META.set(meta)
        try:
            await prov.forward(_body(), "openai")
        finally:
            ACCOUNT_META.reset(token)
        seen.update(meta)

    asyncio.run(_go())
    assert seen["account"] == "acct-a"


def test_network_error_fails_over(monkeypatch, two_accounts):
    prov, upstream = two_accounts
    _patch_token(monkeypatch)

    def _boom(req):
        raise httpx.ConnectError("connection refused")

    upstream.routes["tok-acct-a"] = _boom
    upstream.routes["tok-acct-b"] = lambda req: _ok_json("from-b")
    resp = _run(prov, _body())
    assert json.loads(resp.body)["choices"][0]["message"]["content"] == "from-b"
    # 网络层失败是**通道级**故障，与账号健康无关：不冷却账号（冷却只会让单账号
    # 通道在一次偶发断连后整整下线 1 分钟，还把「上游不可达」报成 429 限流）。
    assert failover.cooldown_left("acct-a")[0] == 0.0


def test_network_error_keeps_single_account_usable(monkeypatch, two_accounts):
    """回归：偶发断连不能把账号摘掉——否则下一个请求直接 429「所有账号均在冷却中」。

    同时钉住错误文案带**异常类名**：不少网络异常 ``str(exc)`` 是空串（线上真出现过
    一串 ``upstream error: ``），只看消息等于什么都没记。
    """
    prov, upstream = two_accounts
    _patch_token(monkeypatch)
    state = {"boom": True}

    def _maybe_boom(req):
        if state["boom"]:
            raise httpx.ConnectError("")   # 空消息：文案里只剩类名可看
        return _ok_json("ok")

    upstream.routes["tok-acct-a"] = _maybe_boom
    upstream.routes["tok-acct-b"] = _maybe_boom

    with pytest.raises(HTTPException) as exc:
        _run(prov, _body())
    assert exc.value.status_code == 502
    assert "ConnectError" in json.dumps(exc.value.detail, ensure_ascii=False)
    assert failover.cooldown_left("acct-a")[0] == 0.0
    assert failover.cooldown_left("acct-b")[0] == 0.0

    # 网络恢复后同一个请求立刻可用（账号没被冷却）
    state["boom"] = False
    from buddy_proxy.codex import provider as codex_provider
    codex_provider._NET_DOWN_UNTIL = 0.0   # 通道级快速失败窗口到点后自动恢复
    resp = _run(prov, _body())
    assert json.loads(resp.body)["choices"][0]["message"]["content"] == "ok"


def test_all_accounts_network_down_fails_fast(monkeypatch, two_accounts):
    """全账号网络失败 = 通道级故障：记一个短窗口，后续请求快速失败不再撞超时。

    不设窗口的话，出站代理整个断掉时每个请求都要把 N 个账号的超时叠一遍，
    最长拖到 ``_ATTEMPT_DEADLINE_S``（600s）。
    """
    prov, upstream = two_accounts
    _patch_token(monkeypatch)

    def _boom(req):
        raise httpx.ConnectError("")

    upstream.routes["tok-acct-a"] = _boom
    upstream.routes["tok-acct-b"] = _boom

    with pytest.raises(HTTPException) as exc:
        _run(prov, _body())
    assert exc.value.status_code == 502
    assert upstream.calls == ["tok-acct-a", "tok-acct-b"]   # 两个号都真试过

    # 窗口内：直接 502，一个上游请求都不发（账号照样没被冷却）
    upstream.calls.clear()
    with pytest.raises(HTTPException) as exc2:
        _run(prov, _body())
    assert exc2.value.status_code == 502
    assert "网络不可达" in json.dumps(exc2.value.detail, ensure_ascii=False)
    assert upstream.calls == []
    assert failover.cooldown_left("acct-a")[0] == 0.0
    assert failover.cooldown_left("acct-b")[0] == 0.0


def test_partial_network_failure_does_not_fail_fast(monkeypatch, two_accounts):
    """只有某个号连不上时不设窗口——否则会把正常账号一起误伤成「通道不可用」。"""
    prov, upstream = two_accounts
    _patch_token(monkeypatch)

    def _boom(req):
        raise httpx.ConnectError("")

    upstream.routes["tok-acct-a"] = _boom
    upstream.routes["tok-acct-b"] = lambda req: _ok_json("from-b")

    resp = _run(prov, _body())
    assert json.loads(resp.body)["choices"][0]["message"]["content"] == "from-b"

    from buddy_proxy.codex import provider as codex_provider
    assert codex_provider._NET_DOWN_UNTIL == 0.0


# ---------------------------------------------------------------------------
# 首事件闸门
# ---------------------------------------------------------------------------

def test_inband_429_before_semantic_event_fails_over(monkeypatch, two_accounts):
    """HTTP 200 但首个事件是 rate_limit error：闸门必须识别并换号。"""
    prov, upstream = two_accounts
    _patch_token(monkeypatch)
    err_body = _sse_events(("error", {
        "type": "error", "code": "rate_limit_exceeded", "message": "slow down"}))
    upstream.routes["tok-acct-a"] = lambda req: httpx.Response(
        200, headers={"content-type": "text/event-stream"},
        stream=_ChunkedBody([err_body]))
    upstream.routes["tok-acct-b"] = lambda req: _ok_stream("from-b")

    text = _run_stream_text(prov, _body(stream=True))
    assert "from-b" in text
    assert upstream.calls == ["tok-acct-a", "tok-acct-b"]
    assert failover.cooldown_left("acct-a")[0] > 0


def test_empty_stream_before_semantic_event_fails_over(monkeypatch, two_accounts):
    """200 空流（假成功）必须换号，不能返回空内容。"""
    prov, upstream = two_accounts
    _patch_token(monkeypatch)
    upstream.routes["tok-acct-a"] = lambda req: httpx.Response(
        200, headers={"content-type": "text/event-stream"},
        stream=_ChunkedBody([b"data: [DONE]\n\n"]))
    upstream.routes["tok-acct-b"] = lambda req: _ok_stream("from-b")
    text = _run_stream_text(prov, _body(stream=True))
    assert "from-b" in text
    assert upstream.calls == ["tok-acct-a", "tok-acct-b"]


def test_first_event_timeout_fails_over(monkeypatch, two_accounts):
    prov, upstream = two_accounts
    _patch_token(monkeypatch)
    upstream.routes["tok-acct-a"] = lambda req: httpx.Response(
        200, headers={"content-type": "text/event-stream"},
        stream=_RaisingStream())
    upstream.routes["tok-acct-b"] = lambda req: _ok_stream("from-b")
    text = _run_stream_text(prov, _body(stream=True))
    assert "from-b" in text


def test_stream_gate_does_not_lose_buffered_lines(monkeypatch, two_accounts):
    """闸门按行消费过流，缓冲行必须随透传补放，不能丢首段内容。"""
    prov, upstream = two_accounts
    _patch_token(monkeypatch)
    upstream.routes["tok-acct-a"] = lambda req: _ok_stream("hello")

    async def _go():
        resp = await prov.forward(_body(stream=True), "openai")
        out = []
        async for raw in resp.body_iterator:
            out.append(raw.decode() if isinstance(raw, bytes) else raw)
        return "".join(out)

    text = asyncio.run(_go())
    assert "hello" in text


# ---------------------------------------------------------------------------
# 额度 / 健康
# ---------------------------------------------------------------------------

def test_quota_not_logged_in():
    prov = CodexProvider()
    q = prov.quota()
    assert q is not None
    assert q["items"][0]["display"].startswith("未登录")


_USAGE_PAYLOAD = {
    "plan_type": "team",
    "rate_limit": {
        "allowed": True, "limit_reached": False,
        "primary_window": {"used_percent": 0, "limit_window_seconds": 18000,
                           "reset_after_seconds": 18000, "reset_at": 1792477637},
        "secondary_window": {"used_percent": 17, "limit_window_seconds": 604800,
                             "reset_after_seconds": 481343, "reset_at": 1792940980},
    },
    "credits": {"has_credits": False, "unlimited": False, "balance": None},
}


def _patch_usage(monkeypatch, payload: Any = None, *, status: int = 200) -> list[httpx.Request]:
    """打桩 httpx.get：provider.quota() 查 /wham/usage 用同步 httpx。"""
    calls: list[httpx.Request] = []

    def fake_get(url, headers=None, timeout=None, **kw):
        req = httpx.Request("GET", url, headers=headers or {})
        calls.append(req)
        body = _USAGE_PAYLOAD if payload is None else payload
        return httpx.Response(status, json=body if isinstance(body, dict) else {"x": body},
                              request=req)

    monkeypatch.setattr("buddy_proxy.codex.provider.httpx.get", fake_get)
    return calls


def test_quota_lists_accounts(monkeypatch, two_accounts):
    prov, _ = two_accounts
    _patch_usage(monkeypatch)
    q = prov.quota()
    labels = [i["label"] for i in q["items"]]
    assert any("a@x.y" in label for label in labels)
    assert any("b@x.y" in label for label in labels)
    assert q["level"] == "team"


def test_quota_uses_usage_endpoint(monkeypatch, two_accounts):
    """真实百分比来自 /wham/usage（Codex CLI 同款端点），带账号 token 与
    ChatGPT-Account-Id——两个头缺一个都可能落到别的工作区。"""
    prov, _ = two_accounts
    _patch_token(monkeypatch)
    calls = _patch_usage(monkeypatch)
    prov.quota()
    assert len(calls) == 2
    first = calls[0]
    assert first.url.path == "/backend-api/wham/usage"
    assert first.headers["Authorization"].startswith("Bearer tok-")
    assert first.headers["Chatgpt-Account-Id"].startswith("acc-acct-")


def test_quota_items_are_progress_bars(monkeypatch, two_accounts):
    """条目必须是进度条形态：percent=**已用**百分比、remaining=剩余百分比，
    total/used 留 None（上游只给百分比，别编总量）。"""
    prov, _ = two_accounts
    _patch_usage(monkeypatch)
    pct = [it for it in prov.quota()["items"] if it.get("unit") == "percent"]
    assert len(pct) == 4  # 2 账号 × (5h + 周)
    weekly = [it for it in pct if "周窗口" in it["label"]]
    assert len(weekly) == 2
    for it in weekly:
        assert it["percent"] == 17.0
        assert it["remaining"] == 83.0
        assert it["total"] is None and it["used"] is None
        assert it["reset_ts"] == 1792940980
        assert "team" in it["note"]


def test_quota_window_identity_by_length(monkeypatch, two_accounts):
    """窗口身份按长度认，不按 primary/secondary：上游挪过槽位。"""
    prov, _ = two_accounts
    _patch_usage(monkeypatch, {
        "plan_type": "plus",
        "rate_limit": {
            "primary_window": {"used_percent": 40, "limit_window_seconds": 604800},
            "secondary_window": {"used_percent": 5, "limit_window_seconds": 18000},
        },
    })
    weekly = [it for it in prov.quota()["items"] if "周窗口" in it["label"]]
    assert len(weekly) == 2
    assert all(it["percent"] == 40 for it in weekly)


def test_quota_legacy_shape(monkeypatch, two_accounts):
    """旧形状（rate_limits.primary + window_minutes）也认——CLIProxyAPI 同源。"""
    prov, _ = two_accounts
    _patch_usage(monkeypatch, {
        "plan_type": "pro",
        "rate_limits": {"primary": {"used_percent": 12.5, "window_minutes": 300,
                                    "reset_at": 1730000000}},
    })
    items = prov.quota()["items"]
    assert len(items) == 2
    assert all(it["percent"] == 12.5 and "5 小时" in it["label"] for it in items)


def test_quota_failure_is_notice_and_isolated(monkeypatch, two_accounts):
    """单账号查询失败 → 该账号一条说明条（不冒充 0%），其它账号照常。"""
    prov, _ = two_accounts
    _patch_token(monkeypatch)
    calls: list[str] = []

    def fake_get(url, headers=None, timeout=None, **kw):
        account = (headers or {}).get("Chatgpt-Account-Id", "")
        calls.append(account)
        req = httpx.Request("GET", url, headers=headers or {})
        if account.endswith("acct-a"):
            return httpx.Response(401, json={"error": "nope"}, request=req)
        return httpx.Response(200, json=_USAGE_PAYLOAD, request=req)

    monkeypatch.setattr("buddy_proxy.codex.provider.httpx.get", fake_get)
    items = prov.quota()["items"]
    assert len(calls) == 2
    failed = [it for it in items if it.get("unreachable")]
    assert len(failed) == 1
    assert "a@x.y" in failed[0]["label"]
    assert failed[0].get("percent") is None
    assert "HTTP 401" in failed[0]["display"]
    assert any(it.get("percent") == 17.0 for it in items)


_RESET_PAYLOAD = {**_USAGE_PAYLOAD,
                  "rate_limit_reset_credits": {"available_count": 3,
                                               "applicable_available_count": 0}}


def _resets(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [it for it in items if it.get("unit") == "reset_credit"]


def test_quota_reset_credits_bound_to_each_account(monkeypatch, two_accounts):
    """``rate_limit_reset_credits`` → 每个账号一条独立标记行。

    关键是不伪装成额度：percent/remaining/total 全空、没有 note/reset_ts/
    expire_ts，否则会被额度合计、进度条、低余额/到期告警和「已用完」折叠捡走。
    归属靠 ``who``（账号标题），必须和该账号百分条目的前缀逐字一致。
    """
    prov, _ = two_accounts
    _patch_usage(monkeypatch, _RESET_PAYLOAD)
    items = prov.quota()["items"]
    resets = _resets(items)
    assert len(resets) == 2
    pct = [it for it in items if it.get("unit") == "percent"]
    assert len(pct) == 4, "券行不能被当成窗口，百分条目仍是 2 账号 × 2 窗口"
    prefixes = {it["label"].rsplit(" · ", 1)[0] for it in pct}
    assert {it["who"] for it in resets} == prefixes
    for it in resets:
        assert it["reset_credits"] == {"available": 3, "applicable": 0}
        assert it["reset_credit"] is True
        assert it["percent"] is None and it["remaining"] is None
        assert it["used"] is None and it["total"] is None
        assert "note" not in it and "reset_ts" not in it and "expire_ts" not in it


@pytest.mark.parametrize("shape", ["camel", "nested"])
def test_quota_reset_credits_camel_and_nested(monkeypatch, two_accounts, shape):
    """camelCase 与嵌在 rate_limit 下都要认；字符串数字是无损整数就收。"""
    from buddy_proxy.codex.upstream import parse_usage
    payload = {"plan_type": "plus",
               "rate_limit": {"primary_window": {"used_percent": 5,
                                                 "limit_window_seconds": 18000}}}
    if shape == "camel":
        payload["rateLimitResetCredits"] = {"availableCount": "2",
                                            "applicableAvailableCount": 1}
    else:
        payload["rate_limit"]["rate_limit_reset_credits"] = {
            "available_count": 2, "applicable_available_count": 1}
    resets = _resets(parse_usage(payload)["items"])
    assert len(resets) == 1
    assert resets[0]["reset_credits"] == {"available": 2, "applicable": 1}


@pytest.mark.parametrize("bad", [True, -1, 1.5, "1.5", float("nan"),
                                 float("inf"), 10 ** 9, "abc"])
def test_quota_reset_credits_invalid_available_hidden(bad):
    """脏的张数不显示，也不钳到上限（钳制会凭空造数字）。"""
    from buddy_proxy.codex.upstream import parse_usage
    payload = {"rate_limit": {}, "rate_limit_reset_credits": {"available_count": bad}}
    assert _resets(parse_usage(payload)["items"]) == []


@pytest.mark.parametrize("bad", [True, -1, 1.5, "1.5", float("nan"), float("inf"), "abc"])
def test_quota_reset_credits_invalid_applicable_omitted(bad):
    """applicable 非法时仍显示总张数，只是不显示「当前可用」。"""
    from buddy_proxy.codex.upstream import parse_usage
    payload = {"rate_limit": {},
               "rate_limit_reset_credits": {"available_count": 3,
                                            "applicable_available_count": bad}}
    resets = _resets(parse_usage(payload)["items"])
    assert resets and resets[0]["reset_credits"] == {"available": 3}


def test_quota_reset_credits_single_account_has_no_prefix(monkeypatch):
    _write_account("acct-a", email="a@x.y")
    _patch_token(monkeypatch)
    prov = CodexProvider()
    _patch_usage(monkeypatch, _RESET_PAYLOAD)
    resets = _resets(prov.quota()["items"])
    assert len(resets) == 1
    assert resets[0]["who"] == "a@x.y" and "Codex #" not in resets[0]["who"]


def test_quota_reset_credits_without_windows(monkeypatch, two_accounts):
    """只有券没有窗口：券行照出，同时保留「上游未返回可用额度窗口」说明条。"""
    prov, _ = two_accounts
    _patch_usage(monkeypatch, {"rate_limit": {},
                               "rate_limit_reset_credits": {"available_count": 1}})
    items = prov.quota()["items"]
    assert len(_resets(items)) == 2
    assert any("上游未返回可用额度窗口" in str(it.get("display")) for it in items)


def test_quota_reset_credits_skipped_when_account_fails(monkeypatch, two_accounts):
    """查询失败的账号不出券行——没拿到数据就不编 0 张。"""
    prov, _ = two_accounts
    _patch_token(monkeypatch)

    def fake_get(url, headers=None, timeout=None, **kw):
        req = httpx.Request("GET", url, headers=headers or {})
        if (headers or {}).get("Chatgpt-Account-Id", "").endswith("acct-a"):
            return httpx.Response(401, json={"error": "nope"}, request=req)
        return httpx.Response(200, json=_RESET_PAYLOAD, request=req)

    monkeypatch.setattr("buddy_proxy.codex.provider.httpx.get", fake_get)
    resets = _resets(prov.quota()["items"])
    assert len(resets) == 1 and resets[0]["who"].endswith("b@x.y")


def test_quota_epoch_changes_with_accounts(two_accounts):
    prov, _ = two_accounts
    before = prov.quota_epoch()
    _write_account("acct-c", email="c@x.y")
    assert prov.quota_epoch() != before


def test_health_shape(two_accounts):
    prov, _ = two_accounts
    h = prov.health()
    assert h["id"] == "codex"
    assert h["accounts"] == 2
    assert h["plan_type"] == "plus"


def test_quota_credits_survive_without_windows(monkeypatch, two_accounts):
    """只有附加额度、没有进度条窗口：余额行不能被「未返回窗口」那句一起吞掉。"""
    prov, _ = two_accounts
    _patch_usage(monkeypatch, {"rate_limit": {}, "rate_limit_reset_credits":
                               {"available_count": 1},
                               "credits": {"has_credits": True, "unlimited": False,
                                           "balance": 12.5}})
    credits = [it for it in prov.quota()["items"] if it.get("unit") == "credit"]
    assert len(credits) == 2, credits
    assert all(it.get("remaining") == 12.5 for it in credits)
    assert {it["label"] for it in credits} == {
        "Codex #1 · a@x.y · 附加额度", "Codex #2 · b@x.y · 附加额度"}
