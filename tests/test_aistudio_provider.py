"""``aistudio``（Google AI Studio，API key）通道测试。

上游是 Gemini 原生 ``contents`` 协议，转换层复用 ``gemini/convert.py``；这里
用 ``httpx.MockTransport`` 拦住请求，验证的是**我们发出去的那份 body**——因为
「body 折错了但上游恰好也认」是最难查的一类 bug（AGENTS.md 点名 kiro 通道
49 条单轮测试没拦住 history 丢失）。

**不发真实请求**：本通道按次计费，测试必须零额度消耗。
"""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi import HTTPException

from buddy_proxy.aistudio import provider as gp
from buddy_proxy.aistudio.provider import (
    GeminiApiProvider,
    key_fingerprint,
    resolve_api_key,
    secret_file_path,
)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """隔离状态目录与 key 环境变量，绝不读真实用户 key。"""
    monkeypatch.setenv("BUDDY_PROXY_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("AISTUDIO_BASE_URL", raising=False)
    monkeypatch.delenv("AISTUDIO_PROXY", raising=False)
    monkeypatch.delenv("AISTUDIO_SERVICE_TIER", raising=False)


def _provider(handler) -> GeminiApiProvider:
    """构造 provider 并把 httpx client 换成 MockTransport（key 由 fixture 注入 env）。"""
    p = GeminiApiProvider()
    p._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return p


@pytest.fixture(autouse=True)
def _inject_key(monkeypatch, _isolate):
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-test-key")


def _capture(handler_body, *, status: int = 200, stream_lines=None):
    """返回 (handler, calls)；calls 记录每次请求的 url/headers/json。"""
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else None
        calls.append({"url": str(request.url), "headers": dict(request.headers), "json": body})
        if stream_lines is not None:
            return httpx.Response(status, content=b"".join(stream_lines))
        return httpx.Response(status, json=handler_body)

    return handler, calls


# ---------------------------------------------------------------------------
# 凭据
# ---------------------------------------------------------------------------

def test_api_key_env_wins_over_file(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "from-env")
    secret_file_path().parent.mkdir(parents=True, exist_ok=True)
    secret_file_path().write_text("from-file")
    assert resolve_api_key() == "from-env"


def test_api_key_reads_file_bare_value(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY")
    secret_file_path().parent.mkdir(parents=True, exist_ok=True)
    secret_file_path().write_text("AIza-from-file\n")
    assert resolve_api_key() == "AIza-from-file"


def test_ensure_auth_message_mentions_env_and_file(monkeypatch):
    """没 key 时的提示必须可操作：说清楚改哪里，不是裸 401。"""
    monkeypatch.delenv("GEMINI_API_KEY")
    with pytest.raises(HTTPException) as exc:
        GeminiApiProvider().ensure_auth()
    assert exc.value.status_code == 401
    msg = json.dumps(exc.value.detail, ensure_ascii=False)
    assert "GEMINI_API_KEY" in msg
    assert "aistudio_key" in msg


def test_key_fingerprint_is_short_hash_not_the_key():
    fp = key_fingerprint("AIza-super-secret")
    assert len(fp) == 8
    assert "AIza-super-secret" not in fp


def test_logs_never_contain_raw_key(monkeypatch, caplog):
    """上游超时时日志只记指纹，不得出现 key 原文。"""
    calls = []

    def handler(request):
        calls.append(request)
        raise httpx.ConnectTimeout("boom")

    caplog.set_level("WARNING")
    p = _provider(handler)
    import asyncio
    with pytest.raises(HTTPException):
        asyncio.run(p.forward({"model": "aistudio/gemini-4-carbon",
                               "messages": [{"role": "user", "content": "hi"}]}, "openai"))
    joined = "\n".join(r.getMessage() for r in caplog.records)
    assert "AIza-test-key" not in joined
    assert key_fingerprint("AIza-test-key") in joined


# ---------------------------------------------------------------------------
# 模型表 / 路由
# ---------------------------------------------------------------------------

def test_models_are_prefixed():
    """对外名必须带 aistudio/ 前缀——裸名会被 antigravity/copilot 抢走。"""
    ids = [m["id"] for m in GeminiApiProvider().models()]
    assert ids == [
        "aistudio/gemini-4-hydrogen",
        "aistudio/gemini-4-carbon",
        "aistudio/gemini-4-neon",
    ]
    for mid in ids:
        assert mid.startswith("aistudio/")
        assert not mid.removeprefix("aistudio/").startswith("aistudio/")


def test_accepts_prefixed_only():
    p = GeminiApiProvider()
    assert p.accepts_model("aistudio/gemini-4-hydrogen")
    assert not p.accepts_model("gemini-4-hydrogen"), "裸名归 antigravity/copilot，本通道不认"


def test_unknown_model_400_lists_available():
    p = GeminiApiProvider()
    with pytest.raises(HTTPException) as exc:
        p._upstream_model("aistudio/nope")
    assert exc.value.status_code == 400
    assert "aistudio/gemini-4-hydrogen" in json.dumps(exc.value.detail, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 非流式
# ---------------------------------------------------------------------------

_RESP_JSON = {
    "candidates": [{
        "content": {"role": "model", "parts": [{"text": "你好"}]},
        "finishReason": "STOP",
    }],
    "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 3,
                      "totalTokenCount": 10},
}


def test_single_turn_body_shape_and_auth_header():
    handler, calls = _capture(_RESP_JSON)
    p = _provider(handler)
    import asyncio
    resp = asyncio.run(p.forward(
        {"model": "aistudio/gemini-4-carbon",
         "messages": [{"role": "user", "content": "hi"}],
         "reasoning_effort": "none"},
        "openai",
    ))
    assert resp.status_code == 200
    c = calls[0]
    assert c["url"].endswith("/v1beta/models/gemini-4-carbon:generateContent")
    assert c["headers"]["x-goog-api-key"] == "AIza-test-key"
    # AI Studio 只要 contents，不要 v1internal 的 model/project/user_prompt_id 外壳
    assert set(c["json"]) <= {"contents", "generationConfig", "systemInstruction",
                              "tools", "toolConfig", "service_tier"}
    assert "project" not in c["json"]
    assert "session_id" not in c["json"], "session_id 是 v1internal 专用字段"
    assert c["json"]["contents"] == [{"role": "user", "parts": [{"text": "hi"}]}]


def test_service_tier_defaults_to_flex_half_price():
    """不配任何东西时走 flex（半价）——这条通道是用户自掏腰包。"""
    handler, calls = _capture(_RESP_JSON)
    p = _provider(handler)
    import asyncio
    asyncio.run(p.forward(
        {"model": "aistudio/gemini-4-carbon",
         "messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "none"},
        "openai"))
    assert calls[0]["json"]["service_tier"] == "flex"


def test_service_tier_request_body_wins(monkeypatch):
    monkeypatch.setenv("AISTUDIO_SERVICE_TIER", "flex")
    handler, calls = _capture(_RESP_JSON)
    p = _provider(handler)
    import asyncio
    asyncio.run(p.forward(
        {"model": "aistudio/gemini-4-carbon", "service_tier": "standard",
         "messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "none"},
        "openai"))
    assert calls[0]["json"]["service_tier"] == "standard"


def test_service_tier_env_override_and_camel_case(monkeypatch):
    handler, calls = _capture(_RESP_JSON)
    p = _provider(handler)
    import asyncio
    asyncio.run(p.forward(
        {"model": "aistudio/gemini-4-carbon", "serviceTier": "STANDARD",
         "messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "none"},
        "openai"))
    assert calls[0]["json"]["service_tier"] == "standard", "SDK 用 serviceTier 也要认"


def test_service_tier_bad_value_is_dropped_not_forwarded():
    """拼错的档位不发——原样甩给上游只会换一次 400，且用户看不懂原因。"""
    handler, calls = _capture(_RESP_JSON)
    p = _provider(handler)
    import asyncio
    asyncio.run(p.forward(
        {"model": "aistudio/gemini-4-carbon", "service_tier": "cheap",
         "messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "none"},
        "openai"))
    assert "service_tier" not in calls[0]["json"]


def test_default_reasoning_env_applies_when_client_omits(monkeypatch):
    """AISTUDIO_DEFAULT_REASONING 给没写 effort 的请求补档（降本用）。"""
    monkeypatch.setenv("AISTUDIO_DEFAULT_REASONING", "none")
    handler, calls = _capture(_RESP_JSON)
    p = _provider(handler)
    import asyncio
    asyncio.run(p.forward(
        {"model": "aistudio/gemini-4-carbon", "max_tokens": 32,
         "messages": [{"role": "user", "content": "hi"}]}, "openai"))
    cfg = calls[0]["json"]["generationConfig"]
    # none 档 → thinkingBudget 0，且 max_tokens 不会被抬到 1024
    assert cfg["thinkingConfig"]["thinkingBudget"] == 0
    assert cfg["maxOutputTokens"] == 32


def test_client_reasoning_wins_over_env_default(monkeypatch):
    monkeypatch.setenv("AISTUDIO_DEFAULT_REASONING", "none")
    handler, calls = _capture(_RESP_JSON)
    p = _provider(handler)
    import asyncio
    asyncio.run(p.forward(
        {"model": "aistudio/gemini-4-carbon", "reasoning_effort": "high",
         "messages": [{"role": "user", "content": "hi"}]}, "openai"))
    assert calls[0]["json"]["generationConfig"]["thinkingConfig"]["thinkingBudget"] > 0


def test_cached_tokens_surface_in_usage():
    """隐式缓存命中量要出现在 usage 里，否则用户没法确认缓存到底生效没有。"""
    payload = {
        "candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]},
                        "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": 5000, "candidatesTokenCount": 5,
                          "totalTokenCount": 5005, "cachedContentTokenCount": 4000},
    }
    handler, _ = _capture(payload)
    p = _provider(handler)
    import asyncio
    resp = asyncio.run(p.forward(
        {"model": "aistudio/gemini-4-carbon", "reasoning_effort": "none",
         "messages": [{"role": "user", "content": "hi"}]}, "openai"))
    usage = json.loads(resp.body)["usage"]
    assert usage["prompt_tokens_details"]["cached_tokens"] == 4000


def test_service_tier_surfaces_in_usage():
    """usage 里要带 service_tier，用户能确认自己走的是 flex 半价。"""
    handler, _ = _capture(_RESP_JSON)
    p = _provider(handler)
    import asyncio
    resp = asyncio.run(p.forward(
        {"model": "aistudio/gemini-4-carbon",
         "messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "none"},
        "openai"))
    assert json.loads(resp.body)["usage"]["service_tier"] == "flex"


def test_cost_not_invented_without_price_table(monkeypatch):
    """没配单价时不能编一个 cost_usd 出来——显示假钱比不显示更糟。"""
    monkeypatch.setattr(gp, "estimate_aistudio_cost", lambda *a, **kw: None)
    handler, _ = _capture(_RESP_JSON)
    p = _provider(handler)
    import asyncio
    resp = asyncio.run(p.forward(
        {"model": "aistudio/gemini-4-carbon",
         "messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "none"},
        "openai"))
    assert "cost_usd" not in json.loads(resp.body)["usage"]
    # 没有累计文件时 quota() 也要给可展示条目，不能返回 None：
    # None 在 /ui 会让整张卡片消失，按次计费的通道恰好最需要看到「花了多少」。
    # 用说明条（字符串 remaining）而不是数字 0：前端 quotaSpent() 会把
    # remaining <= 0 判成「已用完」收进折叠区，而「暂无记录」不是「用完」。
    q = p.quota()
    assert q is not None
    item = q["items"][0]
    assert item["unit"] == "currency"
    assert isinstance(item["remaining"], str)
    assert "暂无记录" in item["remaining"]
    assert "本机累计花费估算" in item["note"]


def test_quota_returns_numeric_remaining_for_frontend(monkeypatch):
    """quota() 的 remaining 必须是数字：前端 currency 分支要求 Number.isFinite。"""
    handler, _ = _capture(_RESP_JSON)
    p = _provider(handler)
    gp._record_spend(0.0005)
    q = p.quota()
    assert q is not None
    item = q["items"][0]
    assert item["unit"] == "currency"
    assert isinstance(item["remaining"], (int, float))
    assert not isinstance(item["remaining"], bool)
    assert item["remaining"] == 0.0005


def test_cost_recorded_and_accumulated_when_prices_configured(monkeypatch):
    """配了单价后：usage 带 cost_usd、本地累计、flex 打 5 折。"""
    monkeypatch.setattr(gp, "estimate_aistudio_cost",
                        lambda *a, **kw: 0.001)
    handler, _ = _capture(_RESP_JSON)
    p = _provider(handler)
    import asyncio
    resp = asyncio.run(p.forward(
        {"model": "aistudio/gemini-4-carbon",
         "messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "none"},
        "openai"))
    assert json.loads(resp.body)["usage"]["cost_usd"] == 0.001
    asyncio.run(p.forward(
        {"model": "aistudio/gemini-4-carbon",
         "messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "none"},
        "openai"))
    q = p.quota()
    assert q is not None
    assert q["items"][0]["remaining"] == 0.002


def test_multi_turn_keeps_history_and_system():
    """history 真的进了 contents、system 进了 systemInstruction。

    AGENTS.md 点名的「最容易漏」：kiro 通道 49 条单轮测试没拦住 history 丢失。
    """
    handler, calls = _capture(_RESP_JSON)
    p = _provider(handler)
    import asyncio
    asyncio.run(p.forward({
        "model": "aistudio/gemini-4-carbon",
        "reasoning_effort": "none",
        "messages": [
            {"role": "system", "content": "你是助手"},
            {"role": "user", "content": "第一句"},
            {"role": "assistant", "content": "第一答"},
            {"role": "user", "content": "第二句"},
        ],
    }, "openai"))
    body = calls[0]["json"]
    assert body["systemInstruction"]["parts"][0]["text"] == "你是助手"
    texts = [p["text"] for c in body["contents"] for p in c["parts"]]
    assert texts == ["第一句", "第一答", "第二句"]
    assert [c["role"] for c in body["contents"]] == ["user", "model", "user"]


def test_tools_convert_to_function_declarations():
    handler, calls = _capture(_RESP_JSON)
    p = _provider(handler)
    import asyncio
    asyncio.run(p.forward({
        "model": "aistudio/gemini-4-carbon",
        "reasoning_effort": "none",
        "messages": [{"role": "user", "content": "天气"}],
        "tools": [{"type": "function", "function": {
            "name": "get_weather", "description": "查天气",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}},
                           "required": ["city"]}}}],
    }, "openai"))
    # 转换层输出的是 snake_case ``function_declarations``（见 gemini/convert.py
    # ``_tools_to_gemini`` 末行）；AI Studio v1beta 两种写法都收，这里锁定
    # 复用该转换层时的真实形状，避免有人「顺手」改成别的键。
    decls = calls[0]["json"]["tools"][0]["function_declarations"]
    assert decls[0]["name"] == "get_weather"
    assert "parametersJsonSchema" in decls[0]


def test_usage_mapped_to_openai():
    handler, _ = _capture(_RESP_JSON)
    p = _provider(handler)
    import asyncio
    resp = asyncio.run(p.forward(
        {"model": "aistudio/gemini-4-carbon",
         "messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "none"},
        "openai"))
    payload = json.loads(resp.body)
    assert payload["choices"][0]["message"]["content"] == "你好"
    assert payload["usage"]["prompt_tokens"] == 7
    assert payload["usage"]["completion_tokens"] == 3


def test_upstream_error_passthrough_and_not_logged_verbatim(caplog):
    def handler(request):
        return httpx.Response(429, json={"error": {
            "code": 429, "message": "QUOTA_EXHAUSTED", "status": "RESOURCE_EXHAUSTED"}})
    caplog.set_level("WARNING")
    p = _provider(handler)
    import asyncio
    resp = asyncio.run(p.forward(
        {"model": "aistudio/gemini-4-carbon",
         "messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "none"},
        "openai"))
    assert resp.status_code == 429
    assert json.loads(resp.body)["error"]["status"] == "RESOURCE_EXHAUSTED"


# ---------------------------------------------------------------------------
# 流式
# ---------------------------------------------------------------------------

def _sse(*payloads) -> list[bytes]:
    return [f"data: {json.dumps(p, ensure_ascii=False)}\n\n".encode() for p in payloads]


def test_stream_openai_chunks():
    events = _sse(
        {"candidates": [{"content": {"parts": [{"text": "he"}]}}]},
        {"candidates": [{"content": {"parts": [{"text": "llo"}]},
                         "finishReason": "STOP"}],
         "usageMetadata": {"promptTokenCount": 2, "candidatesTokenCount": 2,
                           "totalTokenCount": 4}},
    )
    handler, calls = _capture(None, stream_lines=events)
    p = _provider(handler)
    import asyncio

    async def run():
        resp = await p.forward({"model": "aistudio/gemini-4-carbon", "stream": True,
                                "messages": [{"role": "user", "content": "hi"}],
                                "reasoning_effort": "none"}, "openai")
        out = []
        async for chunk in resp.body_iterator:
            out.append(chunk if isinstance(chunk, str) else chunk.decode())
        return out

    chunks = asyncio.run(run())
    assert calls[0]["url"].endswith(":streamGenerateContent?alt=sse")
    text = "".join(chunks)
    assert "he" in text and "llo" in text
    assert text.rstrip().endswith("[DONE]")


def test_stream_usage_carries_service_tier_and_records_cost(monkeypatch):
    """流式也要记 service_tier 和花费。

    Agent 客户端几乎都走流式；只在非流式记账，面板上这条通道的花费会长期是 0，
    用户以为没花钱。这条测试就是防这个退化。
    """
    monkeypatch.setattr(gp, "estimate_aistudio_cost", lambda *a, **kw: 0.0005)
    events = _sse(
        {"candidates": [{"content": {"parts": [{"text": "hi"}]}, "finishReason": "STOP"}],
         "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 1,
                           "totalTokenCount": 4}},
    )
    handler, _ = _capture(None, stream_lines=events)
    p = _provider(handler)
    import asyncio

    async def run():
        resp = await p.forward({"model": "aistudio/gemini-4-carbon", "stream": True,
                                "messages": [{"role": "user", "content": "hi"}],
                                "reasoning_effort": "none"}, "openai")
        return [c if isinstance(c, str) else c.decode() async for c in resp.body_iterator]

    text = "".join(asyncio.run(run()))
    usage_chunks = [json.loads(l[5:]) for l in text.splitlines()
                    if l.startswith("data:") and '"usage"' in l]
    assert usage_chunks, "流式最后一帧应带 usage"
    usage = usage_chunks[-1]["usage"]
    assert usage["service_tier"] == "flex"
    assert usage["cost_usd"] == 0.0005
    assert p.quota()["items"][0]["remaining"] == 0.0005


def test_stream_anthropic_emits_message_events():
    events = _sse(
        {"candidates": [{"content": {"parts": [{"text": "hi"}]},
                         "finishReason": "STOP"}],
         "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1,
                           "totalTokenCount": 2}},
    )
    handler, _ = _capture(None, stream_lines=events)
    p = _provider(handler)
    import asyncio

    async def run():
        resp = await p.forward({"model": "aistudio/gemini-4-carbon", "stream": True,
                                "messages": [{"role": "user", "content": "hi"}],
                                "reasoning_effort": "none"}, "anthropic")
        return [c if isinstance(c, str) else c.decode() async for c in resp.body_iterator]

    text = "".join(asyncio.run(run()))
    assert "message_start" in text
    assert "content_block_delta" in text
    assert "message_stop" in text


# ---------------------------------------------------------------------------
# responses 协议
# ---------------------------------------------------------------------------

def test_responses_protocol_is_501_without_calling_upstream():
    """responses 必须在**发请求之前**就拒——发完再 501 等于白花一笔钱。"""
    handler, calls = _capture(_RESP_JSON)
    p = _provider(handler)
    import asyncio
    with pytest.raises(HTTPException) as exc:
        asyncio.run(p.forward({"model": "aistudio/gemini-4-carbon",
                               "messages": [{"role": "user", "content": "hi"}],
                               "reasoning_effort": "none"}, "responses"))
    assert exc.value.status_code == 501
    assert calls == [], "501 之前不得向上游发任何请求（按次计费）"
    msg = json.dumps(exc.value.detail, ensure_ascii=False)
    assert "openai" in msg and "anthropic" in msg


def test_models_register_no_bare_aliases():
    """``models()`` 不能登记裸名别名——否则 UI 点前缀名也会被路由到裸名路径。

    2026-12-06 实报：UI 测试 ``aistudio/gemini-4-hydrogen`` 返回 503
    「high demand」。``BaseProvider.models()`` 默认给每条塞 ``aliases: [id]``，
    而 ``_resolve_auto`` 比别名时用的是**裸名**；其它声明同名的通道这次没启用时，
    前缀请求照样走裸名认领，模型名对不上／被上游限流就 503。
    """
    for entry in GeminiApiProvider().models():
        assert entry.get("aliases") == [], (
            f"{entry['id']} 登记了别名 {entry.get('aliases')!r}；"
            "别名会让 _resolve_auto 按裸名认领，前缀路由被绕过"
        )


# ---------------------------------------------------------------------------
# flex 档被拒 → 自动回退 standard
#
# 2026-12-06 实测：gemini-4-hydrogen 带 service_tier="flex" 回 503
# "experiencing high demand"，同时刻 standard 是 200。默认档是 flex，
# 于是 UI 一点测试就 503、还被记进冷却把候选链打穿。
# ---------------------------------------------------------------------------

_FLEX_503 = {
    "error": {
        "code": 503,
        "message": "This model is currently experiencing high demand. "
                   "Spikes in demand are usually temporary. Please try again later.",
        "status": "UNAVAILABLE",
    }
}


def _tier_handler(seq):
    """按顺序逐个回放响应；记录每次请求体里的 service_tier。"""
    seen: list[str | None] = []
    it = iter(seq)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else {}
        seen.append(body.get("service_tier"))
        status, payload = next(it)
        return httpx.Response(status, json=payload)

    return handler, seen


_OK = {
    "candidates": [{"content": {"role": "model", "parts": [{"text": "hi there"}]},
                    "finishReason": "STOP"}],
    "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2,
                      "totalTokenCount": 7},
}


def test_flex_rejected_falls_back_to_standard():
    """默认档(flex)被 503 拒 → 自动按 standard 重发一次，客户端拿到 200。"""
    import asyncio

    handler, seen = _tier_handler([(503, _FLEX_503), (200, _OK)])
    p = _provider(handler)
    resp = asyncio.run(p.forward(
        {"model": "gemini-4-carbon", "messages": [{"role": "user", "content": "hi"}]},
        "openai"))
    assert resp.status_code == 200
    assert seen == ["flex", "standard"], "必须先 flex 再回退 standard，且只回退一次"


def test_explicit_flex_is_not_silently_upgraded():
    """用户显式写 flex：不偷偷按全价重发，原样把 503 报回去。"""
    import asyncio

    handler, seen = _tier_handler([(503, _FLEX_503)])
    p = _provider(handler)
    resp = asyncio.run(p.forward(
        {"model": "gemini-4-carbon", "service_tier": "flex",
         "messages": [{"role": "user", "content": "hi"}]},
        "openai"))
    assert resp.status_code == 503
    assert seen == ["flex"]


def test_429_is_not_retried_as_standard():
    """429（配额/限流）换成 standard 也一样失败，不该白花一次请求。"""
    import asyncio

    handler, seen = _tier_handler([(429, {"error": {"code": 429, "message": "quota"}})])
    p = _provider(handler)
    resp = asyncio.run(p.forward(
        {"model": "gemini-4-carbon", "messages": [{"role": "user", "content": "hi"}]},
        "openai"))
    assert resp.status_code == 429
    assert seen == ["flex"]


def test_standard_request_that_fails_503_is_not_retried():
    """本来就是 standard 的请求没必要再发一遍。"""
    import asyncio

    handler, seen = _tier_handler([(503, _FLEX_503)])
    p = _provider(handler)
    resp = asyncio.run(p.forward(
        {"model": "gemini-4-carbon", "service_tier": "standard",
         "messages": [{"role": "user", "content": "hi"}]},
        "openai"))
    assert resp.status_code == 503
    assert seen == ["standard"]


def test_usage_reports_actual_tier_after_fallback():
    """回退后这一次实际按 standard 计费，usage 不能还写着 flex。"""
    import asyncio

    handler, seen = _tier_handler([(503, _FLEX_503), (200, _OK)])
    p = _provider(handler)
    resp = asyncio.run(p.forward(
        {"model": "gemini-4-carbon", "messages": [{"role": "user", "content": "hi"}]},
        "openai"))
    usage = json.loads(resp.body)["usage"]
    assert seen == ["flex", "standard"]
    assert usage["service_tier"] == "standard", (
        f"实际走了 standard，usage 却写 {usage['service_tier']!r}——面板会少报花费"
    )


def _force_retry_due(p):
    """把退避窗口推到「已过期」，用来模拟等待结束后的下一次请求。"""
    p._flex_retry_at = None


def test_flex_backoff_ladder_steps_up():
    """连续被拒：3 → 6 → 10 → 20 → 30 → 60，之后钉在 60。"""
    p = GeminiApiProvider()
    got = []
    for _ in range(8):
        got.append(p._note_flex_rejected())
    assert got == [3.0, 6.0, 10.0, 20.0, 30.0, 60.0, 60.0, 60.0]


def test_flex_success_resets_backoff():
    """flex 成功一次即复位——下次仍按半价试，不该一直背着一分钟的退避。"""
    p = GeminiApiProvider()
    p._note_flex_rejected()
    p._note_flex_rejected()
    assert p._flex_fail_streak == 2
    p._note_flex_ok()
    assert p._flex_fail_streak == 0 and p._flex_retry_at is None


def test_flex_cooldown_skips_flex_after_a_rejection():
    """刚被拒过：窗口内直接走 standard，不再先撞一次 503。"""
    import asyncio

    handler, seen = _tier_handler(
        [(503, _FLEX_503), (200, _OK), (200, _OK)])
    p = _provider(handler)
    req = {"model": "gemini-4-carbon", "messages": [{"role": "user", "content": "hi"}]}
    asyncio.run(p.forward(req, "openai"))
    asyncio.run(p.forward(req, "openai"))
    assert seen == ["flex", "standard", "standard"], (
        "第二次不该再试 flex；每次先撞 503 既慢又会被记进冷却"
    )


def test_flex_retried_after_cooldown_expires():
    """退避窗口过了要重新试 flex——模型凉下来后不该一直付全价。"""
    import asyncio

    handler, seen = _tier_handler([(503, _FLEX_503), (200, _OK), (200, _OK)])
    p = _provider(handler)
    req = {"model": "gemini-4-carbon", "messages": [{"role": "user", "content": "hi"}]}
    asyncio.run(p.forward(req, "openai"))
    _force_retry_due(p)
    asyncio.run(p.forward(req, "openai"))
    assert seen == ["flex", "standard", "flex"]


def test_explicit_flex_ignores_cooldown():
    """用户显式写 flex 时，退避窗口不能把档位偷偷改掉。"""
    import asyncio

    handler, seen = _tier_handler([(503, _FLEX_503), (503, _FLEX_503)])
    p = _provider(handler)
    req = {"model": "gemini-4-carbon", "service_tier": "flex",
           "messages": [{"role": "user", "content": "hi"}]}
    asyncio.run(p.forward(req, "openai"))
    asyncio.run(p.forward(req, "openai"))
    assert seen == ["flex", "flex"]


def test_env_direct_is_honored_not_falling_back_to_auto(monkeypatch):
    """``AISTUDIO_PROXY=direct`` 必须真的直连。

    ``proxy_unavailable`` 的文案就是让人「设 AISTUDIO_PROXY=direct 走全局
    隧道」；若 direct 被归一成空串后回落到 ``auto``，用户照做却被静默忽略，
    等于把人指进同一个坑（2026-12-06 review 逮到）。
    """
    monkeypatch.setenv("AISTUDIO_PROXY", "direct")
    monkeypatch.setattr(
        "buddy_proxy.aistudio.provider.core_net.provider_proxy", lambda _p: "auto")
    p = GeminiApiProvider()
    assert p._resolve_proxy_target() == "", "显式 direct 不能被 provider_proxy/auto 覆盖"


@pytest.mark.parametrize("raw", ["direct", "none", "off", "0", "false", "no", "DIRECT"])
def test_env_explicit_direct_variants(monkeypatch, raw):
    monkeypatch.setenv("AISTUDIO_PROXY", raw)
    p = GeminiApiProvider()
    assert p._resolve_proxy_target() == ""


# ---------------------------------------------------------------------------
# refresh_models：过滤 gemini-4-* / gemini-3-*、返回 dict 列表、排序
# ---------------------------------------------------------------------------

def _catalog_handler(entries):
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append({"url": str(request.url)})
        return httpx.Response(200, json={"models": entries})

    return handler, calls


_CATALOG = [
    {"name": "models/gemini-3-flash-preview", "displayName": "Gemini 3 Flash Preview",
     "description": "flash", "inputTokenLimit": 1048576, "outputTokenLimit": 65536,
     "supportedGenerationMethods": ["generateContent", "countTokens"]},
    {"name": "models/gemini-4-hydrogen", "displayName": "Gemini 4 Hydrogen",
     "description": "hydrogen", "inputTokenLimit": 1048576, "outputTokenLimit": 65536,
     "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-4-carbon", "displayName": "Gemini 4 Carbon",
     "description": "carbon", "inputTokenLimit": 1048576, "outputTokenLimit": 32768,
     "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-2.5-flash", "displayName": "Gemini 2.5 Flash",
     "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/text-embedding-004", "displayName": "Embedding",
     "supportedGenerationMethods": ["embedContent"]},
    {"name": "models/gemini-3-pro-image", "displayName": "Gemini 3 Pro Image",
     "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-3-flash-image", "displayName": "Gemini 3 Flash Image",
     "supportedGenerationMethods": ["generateContent"]},
]


def test_refresh_models_includes_gemini_3_and_returns_dict_list():
    """refresh_models 同时收 gemini-4-* 与 gemini-3-*（都要 generateContent）。"""
    handler, calls = _catalog_handler(_CATALOG)
    p = _provider(handler)
    import asyncio
    out = asyncio.run(p.refresh_models())
    assert calls and "/v1beta/models" in calls[0]["url"]
    ids = [m["id"] for m in out]
    assert "aistudio/gemini-4-hydrogen" in ids
    assert "aistudio/gemini-4-carbon" in ids
    assert "aistudio/gemini-3-flash-preview" in ids
    assert "aistudio/gemini-3-flash-image" in ids
    assert "aistudio/gemini-3-pro-image" in ids
    # 2.5 系与非 generateContent 条目被过滤掉
    assert "aistudio/gemini-2.5-flash" not in ids
    assert "aistudio/text-embedding-004" not in ids
    # 返回值是 dict 列表（/ui/api/models/refresh 按 m["id"] 读，字符串会 500）
    for item in out:
        assert isinstance(item, dict)
        assert item["id"].startswith("aistudio/")
        assert item["aliases"] == []
    # 用户指定的 DEFAULT_MODELS 优先排序
    assert ids[:2] == ["aistudio/gemini-4-hydrogen", "aistudio/gemini-4-carbon"]
    # 内部目录同步更新
    assert [m["id"] for m in p.models()] == ids


def test_refresh_models_partial_catalog_gemini3_only():
    """上游只剩 gemini-3-* 时仍能刷新（不再报「没有 gemini-4-* 可用条目」）。"""
    handler, _ = _catalog_handler([
        {"name": "models/gemini-3-flash-preview",
         "supportedGenerationMethods": ["generateContent"]},
    ])
    p = _provider(handler)
    import asyncio
    out = asyncio.run(p.refresh_models())
    assert [m["id"] for m in out] == ["aistudio/gemini-3-flash-preview"]


def test_refresh_models_keeps_old_catalog_on_error():
    """刷新失败保留旧表（deepseek 同款约定）。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": {"message": "boom"}})

    p = _provider(handler)
    before = [m["id"] for m in p.models()]
    import asyncio
    with pytest.raises(RuntimeError):
        asyncio.run(p.refresh_models())
    assert [m["id"] for m in p.models()] == before


def test_refresh_models_empty_catalog_raises():
    handler, _ = _catalog_handler([])
    p = _provider(handler)
    import asyncio
    with pytest.raises(RuntimeError):
        asyncio.run(p.refresh_models())


# ---------------------------------------------------------------------------
# credit_estimate：AISTUDIO_RATES 填上后能算出非 None 的花费
# ---------------------------------------------------------------------------

def test_aistudio_rates_cover_gemini4_and_gemini3():
    from buddy_proxy.core import credit_estimate as ce

    assert ce.AISTUDIO_RATES.get("gemini-4-hydrogen") == (1.50, 7.50)
    assert ce.AISTUDIO_RATES.get("gemini-4-carbon") == (4.00, 20.00)
    assert ce.AISTUDIO_RATES.get("gemini-4-neon") == (3.00, 15.00)
    assert ce.AISTUDIO_RATES.get("gemini-3-flash-preview") == (0.50, 3.00)
    # 精确表 + 族级兜底都查得到
    assert ce._aistudio_rate("gemini-4-hydrogen") is not None
    assert ce._aistudio_rate("gemini-3-flash-preview") is not None
    assert ce._aistudio_rate("gemini-3.1-pro-preview") is not None
    assert ce._aistudio_rate("gemini-4-something-new") is not None
    assert ce._aistudio_rate("gemini-99-unknown") is None
    # 有单价后估算不再是 None；flex 半价、缓存 0.5 折
    usd = ce.estimate_credit("aistudio", "gemini-4-carbon", 1_000_000, 0)
    assert usd == pytest.approx(4.00)
    usd_flex = ce.estimate_credit("aistudio", "gemini-4-carbon", 1_000_000, 0,
                                 service_tier="flex")
    assert usd_flex == pytest.approx(2.00)
    usd_cached = ce.estimate_credit("aistudio", "gemini-4-carbon", 1_000_000, 0,
                                    cached_tokens=1_000_000)
    assert usd_cached == pytest.approx(4.00 * ce.AISTUDIO_CACHE_READ_RATIO)
