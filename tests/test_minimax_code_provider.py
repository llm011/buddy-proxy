"""MiniMax Code 通道单测 —— 全离线，不访问上游。

锁定的契约（2026-12-14 从桌面端 ``app.asar`` 读出并实测）：

1. **请求形状对齐桌面端托管网关**：``POST {api_base}/messages``，认证只有
   ``Authorization: Bearer <mmoat_…>``。托管网关没有 OpenAI / Responses 路由，
   这两边在本地由 :mod:`anthropic_adapter` / ``ResponsesStreamConverter`` 转换；
   anthropic 协议原生直通（SSE 字节原样、非流式从同一套翻译器聚合）。
2. **合规边界**：不冒充桌面端——**不发** ``x-api-key: sk-xxx`` 占位符
   （桌面端托管模式的标记值，服务端不校验）、不发 ``User-Agent: MiniMaxAgent``、
   不发 ``X-Mavis-*``。旧测试
   ``test_forward_never_sends_x_api_key_or_spoofed_client_headers`` 的意图
   原样保留在 :func:`test_forward_sends_only_bearer_and_no_client_spoofing`。
3. **模型名用裸名**：别名（``minimax-m4``）发上游前归一成 ``MiniMax-M4``，
   ``anthropic/`` 前缀会被上游 400 ``unknown model``。
4. **token 自动刷新**：access token 快过期时用 refresh_token 换，5xx/网络错误
   退避重试，4xx 直接让用户重新登录；刷新在锁内做，refresh_token 轮换不会被
   并发请求撞坏。
5. **旧 CLI 凭据挪开**：``oat-`` 那套 token 已被上游拒绝，登录前把它归档成
   ``.legacy-cli.json``，不再当有效登录。
6. **额度**：托管网关没有额度端点，但官网控制台 ``remains_percent`` 可查
   M-plan 的 5 小时 / 周窗口（百分比），``credit/details`` 给免费积分
   （``credit_type=2``）；两块独立容错，都拿不到才 ``None``。
"""
from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from buddy_proxy.providers import minimax_code_oauth as oauth
from buddy_proxy.providers.minimax_code import (
    MiniMaxCodeProvider,
    auth_headers,
    collect_anthropic_message,
    iter_chat_chunks_anthropic,
)


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _isolate_state(tmp_path, monkeypatch):
    """隔离状态目录与凭据，绝不读真实用户的 token。"""
    monkeypatch.setenv("BUDDY_PROXY_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("MINIMAX_CODE_BASE_URL", raising=False)


def _creds(**over) -> dict:
    base = {
        "flavor": "mcode",
        "access_token": "tok-abc",
        "refresh_token": "ref-abc",
        "expires_at": time.time() + 3600,
        "scope": "agent.default",
        "client_id": oauth.CLIENT_ID,
        "api_base": oauth.DEFAULT_API_BASE,
    }
    base.update(over)
    return base


def _provider(handler, *, creds: dict | None = None) -> MiniMaxCodeProvider:
    """构造 provider：落一份凭据，并把 httpx client 换成 MockTransport。"""
    oauth.save_credentials(creds if creds is not None else _creds())
    p = MiniMaxCodeProvider()
    p._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return p


#: 上游 anthropic SSE（形状与托管网关实测一致）。非流式出口也从这条流里聚合，
#: 所以录的必须是流——发一个 chat JSON 回去会直接暴露「没走 anthropic」。
_ANTHROPIC_SSE = b"\n".join([
    b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_x","type":"message","role":"assistant","model":"MiniMax-M4","content":[],"stop_reason":null,"usage":{"input_tokens":5,"output_tokens":0}}}',
    b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}',
    b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}',
    b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}',
    b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"input_tokens":5,"output_tokens":2}}',
    b'event: message_stop\ndata: {"type":"message_stop"}',
    b"",
]) + b"\n"


def _recording_provider(**kw):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["host"] = request.url.host
        seen["body"] = json.loads(request.content)
        seen["headers"] = {k.lower(): v for k, v in request.headers.items()}
        return httpx.Response(200, content=_ANTHROPIC_SSE,
                              headers={"content-type": "text/event-stream"})

    return _provider(handler, **kw), seen


async def _drain(resp) -> str:
    """读空流式响应并拼成文本。

    ``StreamingResponse`` 对 str 生成器会逐段 encode 成 bytes，所以两种都要收。
    **只消费 ``body_iterator``，不经过 ASGI**（编码由后者负责，跟映射形状无关）。
    """
    parts = []
    async for chunk in resp.body_iterator:
        parts.append(chunk.decode() if isinstance(chunk, bytes) else chunk)
    return "".join(parts)


# ---------------------------------------------------------------------------
# 认证头 / 合规边界
# ---------------------------------------------------------------------------

def test_auth_headers_only_bearer():
    """托管网关只认 ``Authorization: Bearer``；别加桌面端那套占位头。"""
    h = auth_headers("tok-abc")
    assert h["Authorization"] == "Bearer tok-abc"
    assert "x-api-key" not in {k.lower() for k in h}
    assert not any(k.lower().startswith("x-mavis") for k in h)
    assert h["anthropic-version"] == "2023-06-01"
    assert h["Accept"] == "text/event-stream"


def test_auth_headers_non_stream_has_no_accept_sse():
    h = auth_headers("tok-abc", stream=False)
    assert "Accept" not in h and h["Authorization"] == "Bearer tok-abc"


def test_forward_sends_only_bearer_and_no_client_spoofing():
    """原 ``test_forward_never_sends_x_api_key_or_spoofed_client_headers`` 的意图：

    请求里不能出现 ``x-api-key: sk-xxx`` 占位符、``User-Agent: MiniMaxAgent``、
    ``X-Mavis-*``——那是在冒充桌面端。只带真实 token 的 Bearer。
    """
    p, seen = _recording_provider()
    asyncio.run(p.forward(
        {"model": "MiniMax-M4", "messages": [{"role": "user", "content": "hi"}],
         "stream": False}, "openai"))
    headers = seen["headers"]
    assert headers["authorization"] == "Bearer tok-abc"
    assert "x-api-key" not in headers, "不再发 sk-xxx 占位符"
    assert not any(k.startswith("x-mavis") for k in headers)
    assert "minimaxagent" not in headers.get("user-agent", "").lower()
    assert "mavis" not in headers.get("user-agent", "").lower()


# ---------------------------------------------------------------------------
# 基址
# ---------------------------------------------------------------------------

def test_base_url_defaults_to_hosted_gateway():
    assert oauth.api_base(_creds()) == oauth.DEFAULT_API_BASE
    assert oauth.DEFAULT_API_BASE == "https://agent.minimax.cn/mavis/api/v1/llm/v1"


def test_base_url_falls_back_when_missing():
    assert oauth.api_base(_creds(api_base="")) == oauth.DEFAULT_API_BASE


def test_base_url_env_override_wins(monkeypatch):
    monkeypatch.setenv("MINIMAX_CODE_BASE_URL", "https://relay.test/v1/")
    assert oauth.api_base(_creds()) == "https://relay.test/v1"


def test_forward_targets_hosted_gateway():
    p, seen = _recording_provider()
    asyncio.run(p.forward(
        {"model": "MiniMax-M4", "messages": [], "stream": False}, "openai"))
    assert seen["host"] == "agent.minimax.cn"
    assert seen["path"] == "/mavis/api/v1/llm/v1/messages"


# ---------------------------------------------------------------------------
# 转发
# ---------------------------------------------------------------------------

def test_openai_forward_converts_to_anthropic():
    p, seen = _recording_provider()
    resp = asyncio.run(p.forward(
        {"model": "minimax-m4", "messages": [{"role": "system", "content": "be brief"},
                                             {"role": "user", "content": "hi"}],
         "stream": False}, "openai"))
    assert resp.status_code == 200
    assert seen["path"] == "/mavis/api/v1/llm/v1/messages"
    # 别名在发上游前必须归一：上游不认 minimax-m4
    assert seen["body"]["model"] == "MiniMax-M4"
    assert seen["body"]["system"] == "be brief", "system 必须并进 anthropic 顶层字段"
    assert seen["body"]["messages"] == [{"role": "user",
                                         "content": [{"type": "text", "text": "hi"}]}]
    assert seen["body"]["stream"] is True, "上游永远要 SSE，非流式本地聚合"
    assert seen["body"]["max_tokens"], "anthropic 端点 max_tokens 必填，没给要补"


def test_model_is_sent_bare_without_prefix():
    """``anthropic/`` 前缀会被托管网关 400 ``unknown model``。"""
    p, seen = _recording_provider()
    asyncio.run(p.forward(
        {"model": "MiniMax-M4", "messages": [], "stream": False}, "openai"))
    assert "/" not in seen["body"]["model"]


def test_responses_forward_converts_input_to_messages():
    """responses 必须发 original 换算后的 anthropic 形状，不是 responses 原样。"""
    p, seen = _recording_provider()
    original = {"model": "MiniMax-M4", "input": "hi", "max_output_tokens": 16,
                "stream": False}
    asyncio.run(p.forward({"model": "MiniMax-M4", "messages": [], "stream": False},
                          "responses", original=original))
    assert "input" not in seen["body"]
    assert seen["body"]["messages"] == [{"role": "user",
                                         "content": [{"type": "text", "text": "hi"}]}]
    assert seen["body"]["max_tokens"] == 16


def test_anthropic_forward_passes_body_through():
    p, seen = _recording_provider()
    original = {"model": "MiniMax-M4", "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}], "stream": False}
    asyncio.run(p.forward({"model": "MiniMax-M4", "messages": [], "stream": False},
                          "anthropic", original=original))
    assert seen["body"]["max_tokens"] == 16
    assert seen["body"]["messages"] == original["messages"]
    assert seen["headers"]["anthropic-version"] == "2023-06-01"


def test_chat_tool_definitions_are_converted_to_input_schema():
    p, seen = _recording_provider()
    asyncio.run(p.forward({
        "model": "MiniMax-M4", "stream": False,
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [{"type": "function", "function": {
            "name": "read_file", "description": "read",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}],
    }, "openai"))
    tool = seen["body"]["tools"][0]
    assert tool["name"] == "read_file"
    assert tool["input_schema"]["properties"]["path"]["type"] == "string"
    assert "function" not in tool


def test_tool_role_becomes_tool_result_block():
    """``role: tool`` 必须变成 user 里的 ``tool_result``，不能当普通 user 文本。

    退化后模型看不到工具结果，多轮工具循环直接自说自话——而且 anthropic 要求
    ``tool_use_id`` 与前面的 ``tool_use`` 配对，不配对上游会 400。
    """
    p, seen = _recording_provider()
    asyncio.run(p.forward({
        "model": "MiniMax-M4", "stream": False,
        "messages": [
            {"role": "user", "content": "read a.txt"},
            {"role": "assistant", "content": "",
             "tool_calls": [{"id": "call_1", "type": "function",
                             "function": {"name": "read_file",
                                          "arguments": '{"path": "a.txt"}'}}]},
            {"role": "tool", "tool_call_id": "call_1", "content": "hello"},
        ],
    }, "openai"))
    msgs = seen["body"]["messages"]
    assert msgs[1]["content"][0] == {
        "type": "tool_use", "id": "call_1", "name": "read_file",
        "input": {"path": "a.txt"},
    }, "assistant 的 tool_calls 必须变成 tool_use block，否则 tool_result 找不到配对"
    assert msgs[2] == {"role": "user", "content": [{
        "type": "tool_result", "tool_use_id": "call_1", "content": "hello",
    }]}


def test_missing_max_tokens_uses_conservative_default():
    """客户端没给 max_tokens 时补保守值，不能按模型上限补（会先占满窗口）。"""
    from buddy_proxy.providers.minimax_code import _DEFAULT_MAX_TOKENS

    assert _DEFAULT_MAX_TOKENS <= 16384, "兜底值太大：上游可能按它预留输出额度"
    p, seen = _recording_provider()
    asyncio.run(p.forward(
        {"model": "MiniMax-M4", "messages": [{"role": "user", "content": "hi"}],
         "stream": False}, "openai"))
    assert seen["body"]["max_tokens"] == _DEFAULT_MAX_TOKENS


def test_internal_fields_are_not_forwarded():
    p, seen = _recording_provider()
    asyncio.run(p.forward(
        {"model": "MiniMax-M4", "messages": [], "stream": False,
         "_buddy_internal": "x"}, "openai"))
    assert "_buddy_internal" not in seen["body"]


def test_nonstream_openai_response_is_aggregated_from_anthropic_stream():
    """非流式：上游流式回来，本地聚合 + 转回 chat.completion。"""
    p, _ = _recording_provider()
    resp = asyncio.run(p.forward(
        {"model": "MiniMax-M4", "messages": [{"role": "user", "content": "hi"}],
         "stream": False}, "openai"))
    body = json.loads(resp.body)
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["content"] == "hi"
    assert body["usage"]["completion_tokens"] == 2


def test_nonstream_anthropic_response_is_assembled_from_stream():
    p, _ = _recording_provider()
    original = {"model": "MiniMax-M4", "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}], "stream": False}
    resp = asyncio.run(p.forward(
        {"model": "MiniMax-M4", "messages": [], "stream": False},
        "anthropic", original=original))
    body = json.loads(resp.body)
    assert body["type"] == "message"
    assert body["content"] == [{"type": "text", "text": "hi"}]
    assert body["stop_reason"] == "end_turn", "finish() 产出的 stop_reason 不能丢"
    assert body["role"] == "assistant"


def test_nonstream_responses_response_is_assembled():
    p, _ = _recording_provider()
    original = {"model": "MiniMax-M4", "input": "hi", "stream": False}
    resp = asyncio.run(p.forward(
        {"model": "MiniMax-M4", "messages": [], "stream": False},
        "responses", original=original))
    body = json.loads(resp.body)
    assert body["status"] == "completed"
    text = "".join(item.get("content", [{}])[0].get("text", "")
                   for item in body.get("output") or [])
    assert "hi" in text


def test_streaming_openai_produces_chat_sse():
    """流式：上游 anthropic 事件 → chat chunk SSE，不能把 anthropic 事件直接给客户端。"""
    p, _ = _recording_provider()

    async def run():
        resp = await p.forward(
            {"model": "MiniMax-M4", "messages": [{"role": "user", "content": "hi"}],
             "stream": True}, "openai")
        return resp, await _drain(resp)

    resp, body = asyncio.run(run())
    assert resp.media_type == "text/event-stream"
    assert '"object": "chat.completion.chunk"' in body
    assert '"type": "message_start"' not in body, "anthropic 事件不能漏给 openai 客户端"
    assert body.rstrip().endswith("[DONE]")


def test_anthropic_events_translate_to_chat_chunks():
    """翻译器直接锁形状：text_delta→content、thinking_delta→reasoning_content、
    tool_use→tool_calls，且 message_delta 的 stop_reason 映射到 finish_reason。

    回归背景：把 chat chunk 喂进 ``AnthropicStreamConverter`` 会原样吐回
    ``event: message_start``——openai 客户端拿到 anthropic 阶段事件全是废帧。
    这条直接锁「openai 协议出口必须是 chat chunk」。
    """
    sse = b"\n".join([
        b'event: message_start\ndata: {"type":"message_start","message":{"id":"m1","type":"message","role":"assistant","model":"MiniMax-M4","usage":{"input_tokens":9,"output_tokens":0}}}',
        b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}',
        b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"let me think"}}',
        b'event: content_block_start\ndata: {"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"tu1","name":"read_file"}}',
        b'event: content_block_delta\ndata: {"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\\"path\\":"}}',
        b'event: content_block_delta\ndata: {"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"\\"a.txt\\"}"}}',
        b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"input_tokens":9,"output_tokens":4}}',
        b"",
    ]) + b"\n"

    class _R:
        async def aiter_lines(self):
            for line in sse.decode().splitlines(keepends=True):
                yield line

    async def run():
        return [c async for c in iter_chat_chunks_anthropic(_R())]

    chunks = asyncio.run(run())
    # 工具参数在 chunk 里是**分片**（input_json_delta 逐段来），拼起来才算完整。
    tool_deltas = [d for c in chunks for d in
                   ((c.get("choices") or [{}])[0].get("delta") or {}).get("tool_calls") or []]
    assert tool_deltas, chunks
    assert tool_deltas[0]["function"]["name"] == "read_file"
    args = "".join(str(d.get("function", {}).get("arguments") or "") for d in tool_deltas)
    assert args == '{"path":"a.txt"}', f"工具参数分片拼错了: {args!r}"
    assert any("let me think" in str(c) for c in chunks), "thinking_delta 没翻成 reasoning_content"
    assert any((c.get("choices") or [{}])[0].get("finish_reason") == "tool_calls"
               for c in chunks), chunks
    assert chunks[0]["id"] == "m1"
    assert chunks[0]["usage"]["prompt_tokens"] == 9


def test_collect_anthropic_message_pairs_tool_use():
    """非流式 anthropic 出口的 tool_use ``input`` 要从分片里拼回来。"""
    sse = b"\n".join([
        b'event: message_start\ndata: {"type":"message_start","message":{"id":"m2","type":"message","role":"assistant","model":"MiniMax-M4","usage":{"input_tokens":3,"output_tokens":0}}}',
        b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"tu9","name":"ls"}}',
        b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\\"dir\\":\\".\\"}"}}',
        b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":2}}',
        b"",
    ]) + b"\n"

    class _R:
        async def aiter_lines(self):
            for line in sse.decode().splitlines(keepends=True):
                yield line

    msg = asyncio.run(collect_anthropic_message(_R(), model="MiniMax-M4"))
    block = msg["content"][0]
    assert block["type"] == "tool_use" and block["id"] == "tu9"
    assert block["input"] == {"dir": "."}
    assert "_partial" not in block
    assert msg["stop_reason"] == "tool_use"


def test_streaming_anthropic_passes_upstream_bytes_through():
    """anthropic 客户端与服务端同协议：上游字节原样给出去，不做二次转换。"""
    p, _ = _recording_provider()

    async def run():
        resp = await p.forward(
            {"model": "MiniMax-M4", "max_tokens": 16,
             "messages": [{"role": "user", "content": "hi"}], "stream": True},
            "anthropic", original={"model": "MiniMax-M4", "max_tokens": 16,
                                   "messages": [{"role": "user", "content": "hi"}],
                                   "stream": True})
        return resp, b"".join([c if isinstance(c, bytes) else c.encode()
                               async for c in resp.body_iterator])

    resp, body = asyncio.run(run())
    assert resp.media_type == "text/event-stream"
    assert body == _ANTHROPIC_SSE, "anthropic 客户端应与上游字节一致"


def test_upstream_error_is_passed_through():
    err = {"type": "error", "error": {"type": "authorized_error",
                                      "message": "unknown model: anthropic/MiniMax-M4"}}

    def handler(r):
        return httpx.Response(400, json=err)

    p = _provider(handler)
    resp = asyncio.run(p.forward(
        {"model": "MiniMax-M4", "messages": [], "stream": False}, "openai"))
    assert resp.status_code == 400
    assert "unknown model" in json.loads(resp.body)["error"]["message"]


_QUOTA_429 = {"type": "error", "error": {
    "type": "rate_limit_error",
    "message": "已达到 Token Plan 用量上限：请升级 Token Plan 套餐或购买积分补充用量。 (2056)",
}}


def test_token_plan_exhausted_429_is_explained():
    """2056 额度用尽：保留上游原文，另补「免费积分不能用于 M4」与换模型的建议。"""

    def handler(r):
        return httpx.Response(429, json=_QUOTA_429)

    p = _provider(handler)
    resp = asyncio.run(p.forward(
        {"model": "MiniMax-M4", "messages": [], "stream": False}, "openai"))
    assert resp.status_code == 429
    err = json.loads(resp.body)["error"]
    assert err["code"] == 2056
    assert "已达到 Token Plan 用量上限" in err["message"], "上游原文要保留"
    assert "免费积分只能用于 M4 以外" in err["message"]
    assert "MiniMax-M3" in err["message"]


def test_plain_429_rate_limit_is_passed_through():
    """其它 429（短时限流）不能冒充额度用尽，原样透传。"""
    err = {"type": "error", "error": {"type": "rate_limit_error",
                                      "message": "too many requests"}}

    def handler(r):
        return httpx.Response(429, json=err)

    p = _provider(handler)
    resp = asyncio.run(p.forward(
        {"model": "MiniMax-M4", "messages": [], "stream": False}, "openai"))
    assert resp.status_code == 429
    assert json.loads(resp.body) == err


def test_transport_error_becomes_502():
    def handler(r):
        raise httpx.ConnectError("boom")

    p = _provider(handler)
    with pytest.raises(Exception) as ei:
        asyncio.run(p.forward({"model": "MiniMax-M4", "messages": [], "stream": False},
                              "openai"))
    assert ei.value.status_code == 502


def test_timeout_becomes_504():
    def handler(r):
        raise httpx.ReadTimeout("slow")

    p = _provider(handler)
    with pytest.raises(Exception) as ei:
        asyncio.run(p.forward({"model": "MiniMax-M4", "messages": [], "stream": False},
                              "openai"))
    assert ei.value.status_code == 504


def test_missing_credentials_raises_actionable_401():
    """没登录时给可操作的提示，指向 buddy login minimax-code。"""
    p = MiniMaxCodeProvider()
    with pytest.raises(Exception) as ei:
        p.ensure_auth()
    assert ei.value.status_code == 401
    assert "buddy login minimax-code" in json.dumps(ei.value.detail)


def test_token_failure_during_forward_is_401(monkeypatch):
    """凭据在但取 token 失败（刷新被拒）：转发返回 401 指向重新登录，不是 500。"""
    def boom():
        raise oauth.MiniMaxCodeAuthError(
            "OAuth 会话已过期且无法刷新（HTTP 401），请重新登录：buddy login minimax-code")

    monkeypatch.setattr(oauth, "access_token", boom)
    p = _provider(lambda r: httpx.Response(200, content=_ANTHROPIC_SSE))
    with pytest.raises(Exception) as ei:
        asyncio.run(p.forward({"model": "MiniMax-M4", "messages": [], "stream": False},
                              "openai"))
    assert ei.value.status_code == 401
    assert "buddy login minimax-code" in json.dumps(ei.value.detail)


# ---------------------------------------------------------------------------
# 模型目录 / 路由归属
# ---------------------------------------------------------------------------

def test_models_carry_capability_metadata():
    """目录复用 minimax 通道的实测表，能力字段必须齐全。

    漏写 ``images`` 会让首次刷新前的 /v1/models 把能读图的 M4 报成纯文本，
    客户端据此把用户发的图片整张剥掉。
    """
    models = {m["id"]: m for m in MiniMaxCodeProvider().models()}
    assert models["MiniMax-M4"]["images"] is True
    assert models["MiniMax-M4"]["max_output"] == 262144
    assert models["MiniMax-M3"]["images"] is False


def test_owned_by_is_this_channel():
    assert all(m["owned_by"] == "minimax-code" for m in MiniMaxCodeProvider().models())


def test_route_priority_lower_than_minimax_and_codebuddy():
    """裸名撞车时让位：不能把既有流量静默改道到本通道。"""
    from buddy_proxy.providers.minimax import MiniMaxProvider
    assert MiniMaxCodeProvider.route_priority < MiniMaxProvider.route_priority < 100


def test_accepts_model_exact_and_prefixed():
    p = MiniMaxCodeProvider()
    assert p.accepts_model("MiniMax-M4")
    assert p.accepts_model("minimax-code/MiniMax-M4")
    assert not p.accepts_model("minimax/MiniMax-M4")
    assert not p.accepts_model("gpt-4o")


def test_alias_never_wins_in_exact_round():
    """别名轮是兜底：aliases=False 时只认 id，别抢别的通道的模型。"""
    p = MiniMaxCodeProvider()
    assert p.accepts_model("minimax-m4", aliases=True)
    assert not p.accepts_model("minimax-m4", aliases=False)


# ---------------------------------------------------------------------------
# 凭据落盘 / 刷新 / 旧凭据归档
# ---------------------------------------------------------------------------

def test_credentials_file_is_private():
    oauth.save_credentials(_creds())
    mode = oauth.credential_file().stat().st_mode & 0o777
    assert mode == 0o600, "凭据文件必须 0600"


@pytest.mark.parametrize("raw", [
    "{not json",
    json.dumps({"access_token": ""}),
    json.dumps({"flavor": "mcode", "access_token": "x"}),          # 缺 refresh_token
    json.dumps({"flavor": "cli", "access_token": "x",
                "refresh_token": "y"}),                             # 旧 CLI 形状
])
def test_load_credentials_rejects_bad_shapes(raw):
    oauth.credential_file().write_text(raw)
    assert oauth.load_credentials() is None


def test_archive_legacy_credentials_moves_old_cli_file():
    """旧 ``oat-`` token 已在 M1 失效：登录前挪开，别让 is_logged_in 误判。"""
    oauth.credential_file().write_text(json.dumps(
        {"access_token": "oat-xxx", "refresh_token": "r"}))   # 没有 flavor=mcode
    target = oauth.archive_legacy_credentials()
    assert target is not None and target.exists()
    assert not oauth.credential_file().exists()
    assert oauth.is_logged_in() is False


def test_archive_legacy_credentials_keeps_mcode_file():
    oauth.save_credentials(_creds())
    assert oauth.archive_legacy_credentials() is None
    assert oauth.load_credentials()["access_token"] == "tok-abc"


def test_access_token_returns_current_token_when_fresh():
    oauth.save_credentials(_creds())
    assert oauth.access_token() == "tok-abc"


def test_access_token_refreshes_when_expiring(monkeypatch):
    """快过期时用 refresh_token 换新，并落盘；刷新请求要带 scope + audience。"""
    oauth.save_credentials(_creds(expires_at=time.time() + 10))
    calls: list[dict] = []

    def fake_post(url, fields, *, timeout=20.0):
        calls.append({"url": url, "fields": fields})
        return {"access_token": "mmoat-new", "refresh_token": "mmort-new",
                "token_type": "Bearer", "expires_in": 43200, "scope": "agent.default"}

    monkeypatch.setattr(oauth, "_post_form", fake_post)
    assert oauth.access_token() == "mmoat-new"
    fields = calls[0]["fields"]
    assert fields["grant_type"] == "refresh_token"
    assert fields["refresh_token"] == "ref-abc"
    assert fields["client_id"] == oauth.CLIENT_ID
    assert fields["scope"] == "agent.default"
    assert fields["audience"] == "agent-backend"
    assert oauth.load_credentials()["access_token"] == "mmoat-new"


def test_refresh_keeps_old_refresh_token_when_upstream_omits_it(monkeypatch):
    """上游不回新 refresh_token 时保留旧的，否则下一次刷新就没凭据了。"""
    oauth.save_credentials(_creds(expires_at=time.time() + 10))
    monkeypatch.setattr(oauth, "_post_form", lambda *a, **k: {
        "access_token": "mmoat-new", "expires_in": 43200})
    oauth.access_token()
    assert oauth.load_credentials()["refresh_token"] == "ref-abc"


def test_refresh_without_refresh_token_points_to_login(monkeypatch):
    oauth.save_credentials(_creds(expires_at=time.time() + 10, refresh_token=""))
    with pytest.raises(oauth.MiniMaxCodeAuthError) as ei:
        oauth.access_token()
    assert "buddy login minimax-code" in str(ei.value)


def test_refresh_retries_on_server_error_then_succeeds(monkeypatch):
    """授权服务器 5xx / 抽风时退避重试，别一次抖动就把用户踢去重新登录。"""
    oauth.save_credentials(_creds(expires_at=time.time() + 10))
    calls: list[int] = []
    monkeypatch.setattr(oauth.time, "sleep", lambda _s: None)

    def fake_post(url, fields, *, timeout=20.0):
        calls.append(1)
        if len(calls) == 1:
            raise oauth.MiniMaxCodeHTTPError("boom HTTP 502", 502)
        return {"access_token": "mmoat-new", "refresh_token": "mmort-new",
                "expires_in": 43200}

    monkeypatch.setattr(oauth, "_post_form", fake_post)
    assert oauth.access_token() == "mmoat-new"
    assert len(calls) == 2, "第一次 5xx 之后应该重试"


def test_refresh_retries_on_network_error_then_succeeds(monkeypatch):
    """网络错误 / 超时同样重试。"""
    oauth.save_credentials(_creds(expires_at=time.time() + 10))
    calls: list[int] = []
    monkeypatch.setattr(oauth.time, "sleep", lambda _s: None)

    def fake_post(url, fields, *, timeout=20.0):
        calls.append(1)
        if len(calls) == 1:
            raise oauth.MiniMaxCodeAuthError("请求失败: timed out")
        return {"access_token": "mmoat-new", "refresh_token": "mmort-new",
                "expires_in": 43200}

    monkeypatch.setattr(oauth, "_post_form", fake_post)
    assert oauth.access_token() == "mmoat-new"
    assert len(calls) == 2


def test_refresh_does_not_retry_on_client_error(monkeypatch):
    """4xx 是凭据真的坏了，重试没意义，直接让用户重新登录。"""
    oauth.save_credentials(_creds(expires_at=time.time() + 10))
    calls: list[int] = []
    monkeypatch.setattr(oauth.time, "sleep", lambda _s: None)

    def fake_post(url, fields, *, timeout=20.0):
        calls.append(1)
        raise oauth.MiniMaxCodeHTTPError("nope HTTP 401", 401)

    monkeypatch.setattr(oauth, "_post_form", fake_post)
    with pytest.raises(oauth.MiniMaxCodeAuthError) as ei:
        oauth.access_token()
    assert len(calls) == 1, "4xx 不该重试"
    assert "buddy login minimax-code" in str(ei.value)


def test_refresh_gives_up_after_attempts(monkeypatch):
    """一直 5xx 就重试满次数后抛，文案要带重新登录的提示。"""
    oauth.save_credentials(_creds(expires_at=time.time() + 10))
    calls: list[int] = []
    monkeypatch.setattr(oauth.time, "sleep", lambda _s: None)

    def fake_post(url, fields, *, timeout=20.0):
        calls.append(1)
        raise oauth.MiniMaxCodeHTTPError("boom HTTP 503", 503)

    monkeypatch.setattr(oauth, "_post_form", fake_post)
    with pytest.raises(oauth.MiniMaxCodeAuthError) as ei:
        oauth.access_token()
    assert len(calls) == oauth._REFRESH_ATTEMPTS
    assert "buddy login minimax-code" in str(ei.value)


def test_access_token_without_credentials_points_to_login():
    with pytest.raises(oauth.MiniMaxCodeAuthError) as ei:
        oauth.access_token()
    assert "buddy login minimax-code" in str(ei.value)


# ---------------------------------------------------------------------------
# 设备码登录
# ---------------------------------------------------------------------------

def test_start_device_login_matches_desktop_client(monkeypatch):
    seen: dict = {}

    def fake_post(url, fields, *, timeout=20.0):
        seen.update({"url": url, "fields": fields})
        return {
            "user_code": "ABCD-EFGH",
            "verification_uri": "https://account.minimax.cn/device",
            "verification_uri_complete": "https://account.minimax.cn/device?user_code=ABCD-EFGH",
            "device_code": "dc-1",
            "expires_in": 300,
            "interval": 5,
        }

    monkeypatch.setattr(oauth, "_post_form", fake_post)
    session = oauth.start_device_login()
    assert session["user_code"] == "ABCD-EFGH"
    assert session["device_code"] == "dc-1", "轮询必须用 device_code，不是 user_code"
    assert session["verification_uri"].startswith("https://account.minimax.cn/")
    assert seen["url"] == f"{oauth.ACCOUNT_BASE}/oauth2/device/code"
    fields = seen["fields"]
    assert fields["client_id"] == "mcode-public"
    assert fields["scope"] == "agent.default"
    assert fields["audience"] == "agent-backend"
    assert fields["code_challenge_method"] == "S256"
    assert fields["code_challenge"], "PKCE challenge 不能为空"


def test_start_device_login_rejects_incomplete_response(monkeypatch):
    monkeypatch.setattr(oauth, "_post_form", lambda *a, **k: {"foo": "bar"})
    with pytest.raises(oauth.MiniMaxCodeAuthError) as ei:
        oauth.start_device_login()
    assert "user_code" in str(ei.value)


def test_poll_device_login_stores_token(monkeypatch):
    monkeypatch.setattr(oauth, "_post_form", lambda *a, **k: {
        "access_token": "mmoat-x", "refresh_token": "mmort-x",
        "token_type": "Bearer", "expires_in": 43200, "scope": "agent.default"})
    creds = oauth.poll_device_login({"user_code": "AAA", "device_code": "dc",
                                     "verifier": "v",
                                     "deadline": time.time() + 60, "interval": 0.01,
                                     "account_base": oauth.ACCOUNT_BASE})
    assert creds["access_token"] == "mmoat-x"
    assert creds["flavor"] == "mcode"
    assert oauth.load_credentials()["refresh_token"] == "mmort-x"
    assert oauth.api_base(creds) == oauth.DEFAULT_API_BASE


def test_poll_device_login_waits_through_pending(monkeypatch):
    """授权未完成时上游回 HTTP 400 + ``authorization_pending``，要继续等。"""
    replies = iter([
        oauth.MiniMaxCodeHTTPError("pending", 400, "authorization_pending"),
        oauth.MiniMaxCodeHTTPError("pending", 400, "authorization_pending"),
        {"access_token": "mmoat-x", "refresh_token": "mmort-x", "expires_in": 43200},
    ])
    monkeypatch.setattr(oauth.time, "sleep", lambda _s: None)

    def fake_post(*a, **k):
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(oauth, "_post_form", fake_post)
    creds = oauth.poll_device_login({"user_code": "AAA", "device_code": "dc",
                                     "verifier": "v",
                                     "deadline": time.time() + 60, "interval": 0.01,
                                     "account_base": oauth.ACCOUNT_BASE})
    assert creds["access_token"] == "mmoat-x"


@pytest.mark.parametrize("error", ["expired_token", "access_denied", "denied"])
def test_poll_device_login_raises_on_rejection(monkeypatch, error):
    monkeypatch.setattr(oauth, "_post_form", lambda *a, **k: (_ for _ in ()).throw(
        oauth.MiniMaxCodeHTTPError("no", 400, error)))
    with pytest.raises(oauth.MiniMaxCodeAuthError) as ei:
        oauth.poll_device_login({"user_code": "AAA", "device_code": "dc",
                                 "verifier": "v",
                                 "deadline": time.time() + 60, "interval": 0.01,
                                 "account_base": oauth.ACCOUNT_BASE})
    assert error in str(ei.value)


def test_poll_device_login_gives_up_after_deadline(monkeypatch):
    def fake_post(*a, **k):
        raise oauth.MiniMaxCodeHTTPError("pending", 400, "authorization_pending")

    monkeypatch.setattr(oauth, "_post_form", fake_post)
    with pytest.raises(oauth.MiniMaxCodeAuthError) as ei:
        oauth.poll_device_login({"user_code": "AAA", "device_code": "dc",
                                 "verifier": "v",
                                 "deadline": time.time() - 1, "interval": 0.01,
                                 "account_base": oauth.ACCOUNT_BASE})
    assert "过期" in str(ei.value)


# ---------------------------------------------------------------------------
# 额度（M-plan + 免费积分）
# ---------------------------------------------------------------------------

def test_quota_requires_login():
    """没登录时 quota() 返回 None（不是抛）：管理页照常渲染其它通道。"""
    assert MiniMaxCodeProvider().quota() is None


def test_quota_has_no_upstream_remains_probe():
    """托管网关没有额度端点：provider 模块不应再引用 CLI 的 coding_plan 探针。"""
    import buddy_proxy.providers.minimax_code as mod

    assert not hasattr(mod, "fetch_remains")


# ---------------------------------------------------------------------------
# 接线
# ---------------------------------------------------------------------------

def test_channel_is_registered_with_enable_hint():
    from buddy_proxy.core.settings import KNOWN_PROVIDER_IDS, PROVIDER_ENABLE_HINTS
    assert "minimax-code" in KNOWN_PROVIDER_IDS
    assert "minimax-code" in PROVIDER_ENABLE_HINTS
    assert "--minimax-code" in PROVIDER_ENABLE_HINTS["minimax-code"]


def test_login_dispatch_knows_the_channel():
    from buddy_proxy.auth.login import _DISPATCH, KNOWN_PROVIDERS
    assert "minimax-code" in _DISPATCH
    assert "minimax-code" in KNOWN_PROVIDERS


def test_generic_relay_cannot_take_the_builtin_id():
    from buddy_proxy.providers.generic_relay import _parse_relay
    with pytest.raises(Exception):
        _parse_relay({"id": "minimax-code", "name": "x", "base_url": "https://x.test/v1",
                      "api": "openai-chat", "auth": "bearer", "models": []})


def test_health_reports_gateway_and_scope():
    p = _provider(lambda r: httpx.Response(200, json={}))
    health = p.health()
    assert health["configured"] is True
    assert health["base_url"] == oauth.DEFAULT_API_BASE
    assert health["plan"] == "agent.default"


# ---------------------------------------------------------------------------
# DSML 文本工具调用兜底 / DeepSeek thinking 预算
# ---------------------------------------------------------------------------

_V41_DSML_CALL = (
    '<｜DSML｜ calls> '
    '<｜DSML｜ invoke name="recall_memory"> '
    '<｜DSML｜ parameter name="query" string="true">MiniMax 语音模型 ASR</｜DSML｜ parameter> '
    '<｜DSML｜ parameter name="intent" string="true">查 MiniMax 语音模型相关记忆</｜DSML｜ parameter> '
    '</｜DSML｜ invoke> </｜DSML｜ calls>'
)


def _dsml_sse(*, stop_reason: str = "end_turn", prefix: str = "") -> bytes:
    """上游 anthropic SSE：正文分片吐出 DSML 文本（模拟 DeepSeek 泄漏）。"""
    text = prefix + _V41_DSML_CALL
    mid = len(text) // 2
    parts = [p for p in (text[:mid], text[mid:]) if p]
    lines = [
        {"type": "message_start", "message": {
            "id": "msg_dsml", "type": "message", "role": "assistant",
            "model": "DeepSeek-Flash", "content": [], "stop_reason": None,
            "usage": {"input_tokens": 5, "output_tokens": 0}}},
        {"type": "content_block_start", "index": 0,
         "content_block": {"type": "text", "text": ""}},
    ]
    for part in parts:
        lines.append({"type": "content_block_delta", "index": 0,
                      "delta": {"type": "text_delta", "text": part}})
    lines.extend([
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": stop_reason},
         "usage": {"input_tokens": 5, "output_tokens": 20}},
        {"type": "message_stop"},
    ])
    out = []
    for item in lines:
        out.append(f"event: {item['type']}\ndata: {json.dumps(item, ensure_ascii=False)}\n\n")
    return "".join(out).encode("utf-8")


def _sse_json_frames(body: str) -> list[dict]:
    frames = []
    for block in body.split("\n\n"):
        data = [ln[5:].strip() for ln in block.splitlines() if ln.startswith("data:")]
        if not data:
            continue
        raw = "\n".join(data)
        if raw == "[DONE]":
            continue
        frames.append(json.loads(raw))
    return frames


def test_openai_stream_dsml_text_becomes_tool_calls():
    sse = _dsml_sse(prefix="我来查一下记忆。")

    def handler(r):
        return httpx.Response(200, content=sse,
                              headers={"content-type": "text/event-stream"})

    p = _provider(handler)

    async def run():
        resp = await p.forward(
            {"model": "deepseek-v4.1-flash", "stream": True,
             "messages": [{"role": "user", "content": "查记忆"}]}, "openai")
        return await _drain(resp)

    frames = _sse_json_frames(asyncio.run(run()))
    content = "".join(
        str((c.get("delta") or {}).get("content") or "")
        for f in frames for c in (f.get("choices") or []))
    assert "我来查一下记忆。" in content
    for marker in ("DSML", "invoke", "parameter", "recall_memory"):
        assert marker not in content, f"DSML 标记泄漏: {content!r}"
    tool_deltas = [d for f in frames for c in (f.get("choices") or [])
                   for d in ((c.get("delta") or {}).get("tool_calls") or [])]
    assert tool_deltas, frames
    assert tool_deltas[0]["function"]["name"] == "recall_memory"
    args = json.loads(tool_deltas[0]["function"]["arguments"])
    assert args == {"query": "MiniMax 语音模型 ASR",
                    "intent": "查 MiniMax 语音模型相关记忆"}
    finishes = [c.get("finish_reason") for f in frames
                for c in (f.get("choices") or []) if c.get("finish_reason")]
    assert finishes[-1] == "tool_calls", finishes


def test_openai_nonstream_dsml_text_becomes_tool_calls():
    def handler(r):
        return httpx.Response(200, content=_dsml_sse(),
                              headers={"content-type": "text/event-stream"})

    p = _provider(handler)
    resp = asyncio.run(p.forward(
        {"model": "deepseek-v4.1-flash", "stream": False,
         "messages": [{"role": "user", "content": "查记忆"}]}, "openai"))
    body = json.loads(resp.body)
    msg = body["choices"][0]["message"]
    assert "DSML" not in (msg.get("content") or "")
    assert msg["tool_calls"][0]["function"]["name"] == "recall_memory"
    assert body["choices"][0]["finish_reason"] == "tool_calls"


def test_anthropic_stream_dsml_rewrites_to_tool_use():
    def handler(r):
        return httpx.Response(200, content=_dsml_sse(),
                              headers={"content-type": "text/event-stream"})

    p = _provider(handler)
    original = {"model": "deepseek-v4.1-flash", "max_tokens": 1024, "stream": True,
                "messages": [{"role": "user", "content": "查记忆"}]}

    async def run():
        resp = await p.forward(
            {"model": "deepseek-v4.1-flash", "stream": True,
             "messages": [{"role": "user", "content": "查记忆"}]},
            "anthropic", original=original)
        return await _drain(resp)

    events = [json.loads(ln[5:].strip()) for ln in asyncio.run(run()).splitlines()
              if ln.startswith("data:")]
    text = "".join(d.get("text", "") for e in events
                   if e.get("type") == "content_block_delta"
                   for d in [e.get("delta") or {}] if d.get("type") == "text_delta")
    assert "DSML" not in text and "recall_memory" not in text, text
    starts = [e for e in events if e.get("type") == "content_block_start"
              and (e.get("content_block") or {}).get("type") == "tool_use"]
    assert starts and starts[0]["content_block"]["name"] == "recall_memory"
    partials = "".join(str((e.get("delta") or {}).get("partial_json") or "")
                       for e in events if e.get("type") == "content_block_delta"
                       and (e.get("delta") or {}).get("type") == "input_json_delta")
    assert json.loads(partials)["query"] == "MiniMax 语音模型 ASR"
    msg_delta = [e for e in events if e.get("type") == "message_delta"]
    assert msg_delta[-1]["delta"]["stop_reason"] == "tool_use"


def test_anthropic_stream_dsml_length_keeps_max_tokens():
    def handler(r):
        return httpx.Response(200, content=_dsml_sse(stop_reason="max_tokens"),
                              headers={"content-type": "text/event-stream"})

    p = _provider(handler)
    original = {"model": "deepseek-v4.1-flash", "max_tokens": 1024, "stream": True,
                "messages": [{"role": "user", "content": "查记忆"}]}

    async def run():
        resp = await p.forward(
            {"model": "deepseek-v4.1-flash", "stream": True,
             "messages": [{"role": "user", "content": "查记忆"}]},
            "anthropic", original=original)
        return await _drain(resp)

    events = [json.loads(ln[5:].strip()) for ln in asyncio.run(run()).splitlines()
              if ln.startswith("data:")]
    msg_delta = [e for e in events if e.get("type") == "message_delta"]
    assert msg_delta[-1]["delta"]["stop_reason"] == "max_tokens"


def test_deepseek_missing_max_tokens_gets_higher_default():
    """DeepSeek thinking 会把 8192 预算吃满直接 length，兜底要单独抬高。"""
    from buddy_proxy.providers.minimax_code import (
        _DEFAULT_MAX_TOKENS,
        _DEEPSEEK_DEFAULT_MAX_TOKENS,
    )

    assert _DEEPSEEK_DEFAULT_MAX_TOKENS > _DEFAULT_MAX_TOKENS
    p, seen = _recording_provider()
    asyncio.run(p.forward(
        {"model": "deepseek-v4.1-flash", "stream": False,
         "messages": [{"role": "user", "content": "hi"}]}, "openai"))
    assert seen["body"]["max_tokens"] == _DEEPSEEK_DEFAULT_MAX_TOKENS


def test_responses_nonstream_dsml_text_becomes_function_call():
    def handler(r):
        return httpx.Response(200, content=_dsml_sse(),
                              headers={"content-type": "text/event-stream"})

    p = _provider(handler)
    original = {"model": "deepseek-v4.1-flash", "input": "查记忆", "stream": False}
    resp = asyncio.run(p.forward(
        {"model": "deepseek-v4.1-flash", "messages": [], "stream": False},
        "responses", original=original))
    body = json.loads(resp.body)
    assert body["status"] == "completed"
    calls = [item for item in body.get("output") or []
             if item.get("type") == "function_call"]
    assert calls and calls[0]["name"] == "recall_memory"
    assert json.loads(calls[0]["arguments"])["query"] == "MiniMax 语音模型 ASR"
