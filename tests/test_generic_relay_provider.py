"""Tests for config-driven generic downstream relays."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi import HTTPException

from buddy_proxy.providers import generic_relay as gr


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("BUDDY_PROXY_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("GENERIC_RELAY_RELAY_A_API_KEY", raising=False)
    monkeypatch.delenv("RELAY_A_TOKEN", raising=False)
    return tmp_path


def _write_config(state_dir, payload):
    path = state_dir / gr.CONFIG_NAME
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _provider(handler, config: gr.RelayConfig | None = None, key: str = "sk-test"):
    provider = gr.GenericRelayProvider(config or _relay_config(), api_key=key)
    provider._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return provider


def _relay_config(**overrides) -> gr.RelayConfig:
    payload = {
        "id": "relay-a",
        "name": "Test Relay",
        "base_url": "http://gw.test",
        "api": "openai-completions",
        "auth": "bearer",
        "models": [{"id": "test/model", "name": "Test Model", "contextWindow": 1000}],
    }
    payload.update(overrides)
    return gr._parse_relay(payload)


def test_missing_config_means_no_relays(isolated_state):
    assert gr.load_relay_configs() == []
    assert gr.build_generic_relay_providers() == []


def test_loads_multiple_relays_and_normalizes_aliases(isolated_state):
    key_file = isolated_state / "keys" / "a.key"
    key_file.parent.mkdir()
    key_file.write_text("file-key", encoding="utf-8")
    _write_config(isolated_state, {"relays": [
        {
            "id": "Relay-A",
            "baseUrl": "http://a.test/",
            "api": "anthropic-messages",
            "authHeader": True,
            "apiKeyEnv": "RELAY_A_TOKEN",
            "apiKeyFile": "keys/a.key",
            "models": [{"id": "vendor/model-a", "input": ["text", "image"]}],
        },
        {
            "id": "relay-b",
            "base_url": "http://b.test/v1",
            "api": "openai",
            "models": [{"id": "model-b"}],
        },
    ]})

    configs = gr.load_relay_configs()
    assert [c.id for c in configs] == ["relay-a", "relay-b"]
    assert configs[0].wire_api == gr._WIRE_ANTHROPIC
    assert configs[0].auth_mode == gr._AUTH_BEARER
    assert configs[0].api_key_env == "RELAY_A_TOKEN"
    assert configs[0].api_key_file == key_file
    assert configs[0].models[0]["images"] is True
    assert configs[1].base_url == "http://b.test/v1"


@pytest.mark.parametrize("payload", [
    {"id": "Bad ID", "base_url": "http://x.test", "models": [{"id": "m"}]},
    {"id": "ok", "base_url": "ftp://x.test", "models": [{"id": "m"}]},
    {"id": "ok", "base_url": "http://x.test", "api": "responses", "models": [{"id": "m"}]},
    {"id": "ok", "base_url": "http://x.test", "models": []},
    {"id": "ok", "base_url": "http://x.test", "models": [{"id": ""}]},
])
def test_invalid_relay_config_rejected(isolated_state, payload):
    _write_config(isolated_state, {"relays": [payload]})
    with pytest.raises(gr.GenericRelayConfigError):
        gr.load_relay_configs()


def test_duplicate_relay_ids_rejected(isolated_state):
    _write_config(isolated_state, {"relays": [
        {"id": "same", "base_url": "http://a.test", "models": [{"id": "m1"}]},
        {"id": "same", "base_url": "http://b.test", "models": [{"id": "m2"}]},
    ]})
    with pytest.raises(gr.GenericRelayConfigError, match="unique"):
        gr.load_relay_configs()


def test_build_providers_skips_invalid_config_without_raising(isolated_state, caplog):
    _write_config(isolated_state, {"relays": [
        {"id": "bad id", "base_url": "http://a.test", "models": [{"id": "m"}]},
    ]})
    assert gr.build_generic_relay_providers() == []
    assert "generic relay entry skipped" in caplog.text


def test_key_resolution_env_file_and_default(isolated_state, monkeypatch):
    cfg = _relay_config(api_key_env="RELAY_A_TOKEN")
    assert gr.GenericRelayProvider(cfg)._resolve_api_key() == ""
    monkeypatch.setenv("RELAY_A_TOKEN", "env-key")
    assert gr.GenericRelayProvider(cfg)._resolve_api_key() == "env-key"

    monkeypatch.delenv("RELAY_A_TOKEN")
    key_file = isolated_state / gr._KEY_DIR_NAME / "relay-a.key"
    key_file.parent.mkdir()
    key_file.write_text("default-file-key\n")
    assert gr.GenericRelayProvider(cfg)._resolve_api_key() == "default-file-key"


def test_ensure_auth_reports_missing_key(isolated_state):
    cfg = _relay_config()
    provider = gr.GenericRelayProvider(cfg)
    with pytest.raises(HTTPException) as exc:
        provider.ensure_auth()
    assert exc.value.status_code == 401
    assert "API key" in exc.value.detail["error"]["message"]


def test_accepts_model_with_slash_and_provider_prefix():
    provider = gr.GenericRelayProvider(_relay_config())
    assert provider.accepts_model("test/model")
    assert provider.accepts_model("relay-a/test/model")
    assert not provider.accepts_model("relay-a/other/model")
    assert not provider.accepts_model("other/model")


def test_openai_chat_forwards_converted_body_and_anthropic_response():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "id": "chatcmpl-1",
            "model": "upstream-model",
            "choices": [{"finish_reason": "stop", "message": {"content": "hi"}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        })

    provider = _provider(handler)
    response = asyncio.run(provider.forward(
        {"model": "test/model", "stream": False, "messages": [{"role": "user", "content": "hi"}]},
        "anthropic",
        {"model": "relay-a/test/model", "max_tokens": 16},
    ))
    assert seen["url"] == "http://gw.test/v1/chat/completions"
    assert seen["auth"] == "Bearer sk-test"
    assert seen["body"]["model"] == "test/model"
    assert seen["body"]["messages"][0]["content"] == "hi"
    payload = json.loads(response.body)
    assert payload["type"] == "message"
    assert payload["content"][0]["type"] == "text"
    assert payload["content"][0]["text"] == "hi"
    assert payload["stop_reason"] == "end_turn"
    assert payload["usage"]["output_tokens"] == 2


def test_openai_chat_stream_converts_to_anthropic_events():
    chunks = [
        b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n',
        b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
        b"data: [DONE]\n\n",
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"".join(chunks))

    provider = _provider(handler)

    async def run():
        response = await provider.forward(
            {"model": "m", "stream": True, "messages": []},
            "anthropic",
            {"model": "relay-a/m"},
        )
        body = b""
        async for chunk in response.body_iterator:
            body += chunk if isinstance(chunk, bytes) else chunk.encode()
        return body.decode()

    text = asyncio.run(run())
    assert "event: message_start" in text
    assert "event: content_block_delta" in text
    assert "hello" in text
    assert "event: message_stop" in text
    assert "choices" not in text


def test_openai_wire_rejects_responses_protocol():
    provider = _provider(lambda r: httpx.Response(200))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(provider.forward({"model": "m"}, "responses"))
    assert exc.value.status_code == 501


def test_reserved_builtin_provider_id_rejected():
    with pytest.raises(gr.GenericRelayConfigError, match="reserved"):
        gr._parse_relay({
            "id": "deepseek",
            "base_url": "http://gw.test",
            "models": [{"id": "m"}],
        })



def test_openai_chat_accepts_base_with_v1_suffix():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(200, json={})

    cfg = _relay_config(base_url="http://gw.test/v1")
    provider = _provider(handler, cfg)
    asyncio.run(provider.forward({"model": "m", "stream": False}, "openai"))
    assert seen["url"] == "http://gw.test/v1/chat/completions"


def test_anthropic_messages_uses_original_and_x_api_key():
    seen = {}
    cfg = _relay_config(api="anthropic-messages", auth="x-api-key")

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["x_api_key"] = request.headers.get("x-api-key")
        seen["anthropic_version"] = request.headers.get("anthropic-version")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"type": "message", "content": []})

    provider = _provider(handler, cfg)
    original = {"model": "relay-a/test/model", "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}]}
    asyncio.run(provider.forward({"model": "test/model", "stream": False}, "anthropic", original))
    assert seen["url"] == "http://gw.test/v1/messages"
    assert seen["x_api_key"] == "sk-test"
    assert seen["anthropic_version"] == gr._ANTHROPIC_VERSION
    assert seen["body"]["model"] == "test/model"
    assert seen["body"]["max_tokens"] == 16


def test_openai_chat_clamps_max_tokens_below_upstream_minimum():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
        })

    provider = _provider(handler)
    asyncio.run(provider.forward(
        {"model": "test/model", "stream": False, "max_tokens": 1,
         "messages": [{"role": "user", "content": "hi"}]},
        "anthropic",
        {"model": "relay-a/test/model", "max_tokens": 1},
    ))
    assert seen["body"]["max_tokens"] == gr._MIN_MAX_TOKENS == 16


def test_openai_chat_keeps_max_tokens_above_minimum():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={})

    provider = _provider(handler)
    asyncio.run(provider.forward(
        {"model": "m", "stream": False, "max_tokens": 17},
        "openai",
    ))
    assert seen["body"]["max_tokens"] == 17


def test_anthropic_messages_clamps_max_tokens_below_upstream_minimum():
    seen = {}
    cfg = _relay_config(api="anthropic-messages", auth="x-api-key")

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"type": "message", "content": []})

    provider = _provider(handler, cfg)
    original = {"model": "relay-a/test/model", "max_tokens": 1,
                "messages": [{"role": "user", "content": "hi"}]}
    asyncio.run(provider.forward({"model": "test/model", "stream": False}, "anthropic", original))
    assert seen["body"]["max_tokens"] == gr._MIN_MAX_TOKENS == 16


def test_anthropic_wire_rejects_non_anthropic_protocol():
    provider = _provider(lambda r: httpx.Response(200), _relay_config(api="anthropic-messages"))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(provider.forward({"model": "m"}, "openai"))
    assert exc.value.status_code == 501


def test_stream_passthrough():
    chunks = [b'data: {"a":1}\n\n', b"data: [DONE]\n\n"]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["accept"] == "text/event-stream"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"".join(chunks))

    provider = _provider(handler)

    async def run():
        response = await provider.forward({"model": "m", "stream": True}, "openai")
        body = b""
        async for chunk in response.body_iterator:
            body += chunk if isinstance(chunk, bytes) else chunk.encode()
        return body

    assert asyncio.run(run()) == b"".join(chunks)


def test_stream_passthrough_backfills_done_on_clean_eof():
    """上游干净 EOF 但漏发 [DONE]（内部 relay 的已知行为）→ 自动补一条。"""
    chunks = [b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n']

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"".join(chunks))

    provider = _provider(handler)

    async def run():
        response = await provider.forward({"model": "m", "stream": True}, "openai")
        body = b""
        async for chunk in response.body_iterator:
            body += chunk if isinstance(chunk, bytes) else chunk.encode()
        return body

    assert asyncio.run(run()) == b"".join(chunks) + b"data: [DONE]\n\n"


def test_stream_passthrough_backfills_done_when_tail_lacks_newline():
    chunks = [b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n', b'data: {"x":1}']
    tail = chunks[-1]

    def _check(body: bytes) -> None:
        assert body == b"".join(chunks) + b"\n\ndata: [DONE]\n\n"
        # SSE 帧边界：最后一个 JSON 帧与 [DONE] 之间必须有空行，
        # 否则 [DONE] 会粘进上一帧的 data 里（客户端解析不到）。
        assert b'{"x":1}\n\ndata: [DONE]\n\n' in body

    provider = _provider(
        lambda r: httpx.Response(200, headers={"content-type": "text/event-stream"},
                                 content=b"".join(chunks)),
    )

    async def run():
        response = await provider.forward({"model": "m", "stream": True}, "openai")
        body = b""
        async for chunk in response.body_iterator:
            body += chunk if isinstance(chunk, bytes) else chunk.encode()
        return body

    _check(asyncio.run(run()))


@pytest.mark.parametrize("tail,expected_sep", [
    (b'data: {"x":1}\n', b"\n"),
    (b'data: {"x":1}\r\n', b"\r\n"),
    (b'data: {"x":1}\n\n', b""),
    (b'data: {"x":1}\r\n\r\n', b""),
])
def test_stream_passthrough_backfill_respects_sse_frame_boundary(tail, expected_sep):
    """尾部不同换行形态都要补到「空行」帧边界再发 [DONE]。

    2026-12-15 踩过：上游最后一行缺换行时只补一个 \\n，[DONE] 会粘进上一帧
    data（SSE 事件以空行分隔），OpenAI SDK 的 SSEDecoder 解析不到 [DONE]。
    """
    chunks = [b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n', tail]
    provider = _provider(
        lambda r: httpx.Response(200, headers={"content-type": "text/event-stream"},
                                 content=b"".join(chunks)),
    )

    async def run():
        response = await provider.forward({"model": "m", "stream": True}, "openai")
        body = b""
        async for chunk in response.body_iterator:
            body += chunk if isinstance(chunk, bytes) else chunk.encode()
        return body

    assert asyncio.run(run()) == b"".join(chunks) + expected_sep + b"data: [DONE]\n\n"


def test_stream_passthrough_does_not_duplicate_existing_done():
    chunks = [b'data: {"a":1}\n\n', b"data: [DONE]\n\n"]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"".join(chunks))

    provider = _provider(handler)

    async def run():
        response = await provider.forward({"model": "m", "stream": True}, "openai")
        body = b""
        async for chunk in response.body_iterator:
            body += chunk if isinstance(chunk, bytes) else chunk.encode()
        return body

    assert asyncio.run(run()).count(b"data: [DONE]") == 1


def test_stream_passthrough_skips_done_backfill_for_non_sse_response():
    """上游 stream=true 却回 application/json（带内错误体）→ 不补 [DONE]，不污染 JSON。"""
    body = b'{"error":{"message":"upstream busy"}}'

    provider = _provider(
        lambda r: httpx.Response(200, headers={"content-type": "application/json"}, content=body),
    )

    async def run():
        response = await provider.forward({"model": "m", "stream": True}, "openai")
        got = b""
        async for chunk in response.body_iterator:
            got += chunk if isinstance(chunk, bytes) else chunk.encode()
        return got

    assert asyncio.run(run()) == body


def test_anthropic_native_stream_is_not_polluted_with_done():
    """Anthropic 原生透传（wire=anthropic-messages, 客户端 anthropic）不补 [DONE]。"""
    chunks = [
        b'event: message_start\ndata: {"type":"message_start"}\n\n',
        b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
    ]
    cfg = _relay_config(api="anthropic-messages")
    provider = _provider(
        lambda r: httpx.Response(200, headers={"content-type": "text/event-stream"},
                                 content=b"".join(chunks)),
        cfg,
    )

    async def run():
        response = await provider.forward({"model": "m", "stream": True}, "anthropic",
                                          {"model": "m", "messages": [], "stream": True})
        body = b""
        async for chunk in response.body_iterator:
            body += chunk if isinstance(chunk, bytes) else chunk.encode()
        return body

    body = asyncio.run(run())
    assert body == b"".join(chunks)
    assert b"[DONE]" not in body


def test_stream_passthrough_does_not_backfill_when_client_disconnects_early():
    """客户端提前断开（生成器被 aclose）不补 [DONE]——那会把真中断伪装成正常结束。"""
    chunks = [b'data: {"a":1}\n\n', b'data: {"b":2}\n\n']

    class TrackedStream(httpx.AsyncByteStream):
        def __init__(self):
            self.chunks = list(chunks)

        async def __aiter__(self):
            for chunk in self.chunks:
                yield chunk

    provider = _provider(
        lambda r: httpx.Response(200, headers={"content-type": "text/event-stream"},
                                 stream=TrackedStream()),
    )

    async def run():
        response = await provider.forward({"model": "m", "stream": True}, "openai")
        iterator = response.body_iterator
        first = await anext(iterator)
        await iterator.aclose()
        # aclose 后不能再吐出任何字节（补发的 [DONE] 会出现在下一次 anext）。
        try:
            await anext(iterator)
        except StopAsyncIteration:
            extra = b""
        else:
            extra = b"unexpected"
        return first, extra

    first, extra = asyncio.run(run())
    assert first == chunks[0]
    assert extra == b""


def test_upstream_error_body_passthrough():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "bad key"}})

    provider = _provider(handler)
    response = asyncio.run(provider.forward({"model": "m", "stream": False}, "openai"))
    assert response.status_code == 401
    assert json.loads(response.body)["error"]["message"] == "bad key"


def test_openai_error_is_normalized_for_anthropic_client():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": {"message": "rate limited"}})

    provider = _provider(handler)
    response = asyncio.run(provider.forward(
        {"model": "m", "stream": False},
        "anthropic",
        {"model": "relay-a/m"},
    ))
    assert response.status_code == 429
    payload = json.loads(response.body)
    assert payload["type"] == "error"
    assert payload["error"]["type"] == "rate_limit_error"
    assert payload["error"]["message"] == "rate limited"


def test_public_model_alias_maps_to_upstream_id():
    seen = {}
    cfg = _relay_config(models=[{
        "id": "fast",
        "upstream_id": "vendor/real-model",
        "name": "Fast",
    }])

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={})

    provider = _provider(handler, cfg)
    assert provider.accepts_model("relay-a/fast")
    asyncio.run(provider.forward({"model": "fast", "stream": False}, "openai"))
    assert seen["body"]["model"] == "vendor/real-model"


def test_static_models_are_returned_with_capabilities():
    cfg = _relay_config(models=[{
        "id": "vision/model",
        "contextWindow": 128000,
        "maxTokens": 32000,
        "input": ["text", "image"],
        "tool_call": True,
    }])
    provider = gr.GenericRelayProvider(cfg, api_key="k")
    model = provider.models()[0]
    assert model["context_window"] == 128000
    assert model["max_output"] == 32000
    assert model["images"] is True
    assert model["tool_call"] is True


def test_config_round_trip_preserves_advanced_fields(isolated_state):
    key_file = isolated_state / "custom" / "key.txt"
    key_file.parent.mkdir()
    key_file.write_text("k")
    cfg = gr._parse_relay({
        "id": "relay-a",
        "base_url": "http://gw.test",
        "api_key_env": "RELAY_A_TOKEN",
        "api_key_file": "custom/key.txt",
        "headers": {"X-Test": "yes"},
        "models": [{"id": "m"}],
    })
    data = gr.config_to_dict(cfg)
    assert data["api_key_env"] == "RELAY_A_TOKEN"
    assert data["api_key_file"] == "custom/key.txt"
    assert data["headers"] == {"X-Test": "yes"}

    restored = gr._parse_relay(data)
    assert restored.api_key_env == "RELAY_A_TOKEN"
    assert restored.api_key_file == key_file
    assert restored.headers == {"X-Test": "yes"}


# ── 额度声明（quota） ────────────────────────────────────────────────


_MINIMAX_PAYLOAD = {
    "model_remains": [{
        "start_time": 1797086817609,
        "end_time": 1797104817609,
        "current_interval_total_count": 0,
        "current_interval_usage_count": 0,
        "model_name": "general",
        "current_weekly_total_count": 0,
        "current_weekly_usage_count": 0,
        "weekly_end_time": 1797687861774,
        "current_interval_remaining_percent": 100,
        "current_weekly_remaining_percent": 96,
    }],
    "base_resp": {"status_code": 0, "status_msg": "success"},
}

_MINIMAX_QUOTA = {
    "path": "/coding_plan/remains",
    "items_path": "model_remains",
    "ok_path": "base_resp.status_code",
    "ok_value": 0,
    "error_path": "base_resp.status_msg",
    "windows": [
        {"label": "5 小时窗口", "remaining_percent": "current_interval_remaining_percent",
         "reset": "end_time"},
        {"label": "周窗口", "remaining_percent": "current_weekly_remaining_percent",
         "reset": "weekly_end_time"},
    ],
}


def test_quota_spec_parsed_and_round_tripped(isolated_state):
    cfg = gr._parse_relay({
        "id": "relay-a", "base_url": "http://gw.test",
        "models": [{"id": "m"}], "quota": _MINIMAX_QUOTA,
    })
    assert cfg.quota["path"] == "/coding_plan/remains"
    assert [w["label"] for w in cfg.quota["windows"]] == ["5 小时窗口", "周窗口"]
    # config_to_dict 必须写回：UI 保存一次就把额度声明抹掉了
    data = gr.config_to_dict(cfg)
    assert data["quota"] == cfg.quota
    assert gr._parse_relay(data).quota == cfg.quota


def _bad_quota(quota):
    return gr._parse_relay({"id": "relay-a", "base_url": "http://x",
                            "models": [{"id": "m"}], "quota": quota})


@pytest.mark.parametrize("quota, match", [
    ({"path": "coding_plan/remains", "windows": _MINIMAX_QUOTA["windows"]}, "path"),
    # 一条窗口只有标题、没有任何能量化的字段 → 渲染出来像查询失败
    ({"path": "/q", "windows": [{"label": "x"}]}, "remaining_percent"),
    ({"path": "/q", "windows": [{"label": "x", "typo": "y"}]}, "unknown keys"),
    ({"path": "/q", "ok_path": "a.b", "ok_value": "zero",
      "windows": [{"label": "x", "remaining_percent": "y"}]}, "ok_value"),
    ({"path": "/q", "windows": []}, "non-empty"),
])
def test_bad_quota_declaration_degrades_instead_of_failing(isolated_state, quota, match):
    """声明写错只降级成「不显示额度」，不能把整条渠道拖掉。

    实测过抛异常的代价：``GET /ui/api/generic-relays`` 直接 400，设置弹窗里
    整个渠道列表打不开；启动那边整条渠道被跳过。
    """
    cfg = _bad_quota(quota)
    assert cfg.quota is None
    assert cfg.quota_error and match in cfg.quota_error
    assert provider_quota_is_none(cfg)
    # 原声明要留着写回：界面上保存一次不能替用户把坏声明删掉
    assert gr.config_to_dict(cfg)["quota"] == quota


def provider_quota_is_none(cfg):
    return gr.GenericRelayProvider(cfg, api_key="k").quota() is None


def test_parse_quota_maps_percent_windows():
    out = gr.parse_quota(_MINIMAX_PAYLOAD, gr._parse_relay(
        {"id": "relay-a", "base_url": "http://x", "models": [{"id": "m"}],
         "quota": _MINIMAX_QUOTA}).quota)
    assert [it["label"] for it in out["items"]] == ["5 小时窗口", "周窗口"]
    first, second = out["items"]
    # percent 是**已用**占比，上游给的是剩余占比 → 要翻过来
    assert first["percent"] == 0.0 and first["remaining"] == 100.0
    assert second["percent"] == 4.0 and second["remaining"] == 96.0
    # 上游 *_count 恒为 0，不能当分母用：used/total 必须留 None
    assert first["used"] is None and first["total"] is None
    assert first["unit"] == "percent"
    # 毫秒时间戳 → 秒
    assert first["reset_ts"] == 1797104817
    assert second["reset_ts"] == 1797687861
    # 周期重置不是权益到期：填 expire_ts 会让横幅误报「快到期」
    assert first["expire_ts"] is None


def test_parse_quota_raises_on_business_error():
    payload = {"model_remains": [], "base_resp": {"status_code": 2049, "status_msg": "invalid api key"}}
    with pytest.raises(RuntimeError, match="2049"):
        gr.parse_quota(payload, gr._parse_relay(
            {"id": "relay-a", "base_url": "http://x", "models": [{"id": "m"}],
             "quota": _MINIMAX_QUOTA}).quota)


def test_quota_is_none_without_declaration(isolated_state):
    provider = gr.GenericRelayProvider(_relay_config(), api_key="sk-test")
    assert provider.quota() is None


def test_quota_fetches_declared_endpoint(isolated_state, monkeypatch):
    cfg = gr._parse_relay({
        "id": "relay-a", "base_url": "http://gw.test/v1", "models": [{"id": "m"}],
        "quota": _MINIMAX_QUOTA,
    })
    seen = {}

    def fake_get(self, url, headers=None, **kwargs):
        seen["url"] = str(url)
        seen["auth"] = (headers or {}).get("Authorization")
        return httpx.Response(200, json=_MINIMAX_PAYLOAD)

    monkeypatch.setattr(httpx.Client, "get", fake_get)
    provider = gr.GenericRelayProvider(cfg, api_key="sk-test")
    out = provider.quota()
    assert seen["url"] == "http://gw.test/v1/coding_plan/remains"
    assert seen["auth"] == "Bearer sk-test"
    assert out["items"][0]["remaining"] == 100.0


def test_parse_quota_drops_windows_with_no_numbers():
    spec = gr._parse_relay({
        "id": "relay-a", "base_url": "http://x", "models": [{"id": "m"}],
        "quota": {"path": "/q", "items_path": "model_remains", "windows": [
            {"label": "写错字段名", "remaining_percent": "nope"},
            {"label": "分母字段名写错", "used": "current_interval_usage_count",
             "total": "no_such_total_field"},
            {"label": "5 小时窗口", "remaining_percent": "current_interval_remaining_percent"},
        ]},
    }).quota
    out = gr.parse_quota(_MINIMAX_PAYLOAD, spec)
    # 只有标题、数字位空白的一行会被前端渲染成「看着像查询失败」，直接丢掉；
    # 「只有 used 没有 total」同理（没有分母前端既画不出水位也推不出剩余）
    assert [it["label"] for it in out["items"]] == ["5 小时窗口"]


def test_parse_quota_raises_when_no_window_matches():
    spec = gr._parse_relay({
        "id": "relay-a", "base_url": "http://x", "models": [{"id": "m"}],
        "quota": {"path": "/q", "windows": [{"label": "x", "remaining_percent": "nope"}]},
    }).quota
    with pytest.raises(RuntimeError, match="字段名"):
        gr.parse_quota(_MINIMAX_PAYLOAD, spec)




def test_parse_quota_expands_every_row(isolated_state):
    """上游按行分组时每行都要出条目：只读第一行会把其余行静默丢掉。"""
    spec = gr._parse_relay({
        "id": "relay-a", "base_url": "http://x", "models": [{"id": "m"}],
        "quota": {"path": "/q", "items_path": "model_remains", "windows": [
            {"label": "5 小时窗口", "remaining_percent": "pct",
             "row_label": "model_name"},
        ]},
    }).quota
    out = gr.parse_quota({"model_remains": [
        {"model_name": "general", "pct": 100},
        {"model_name": "vision", "pct": 5},
    ]}, spec)
    assert [(it["label"], it["remaining"]) for it in out["items"]] == [
        ("general · 5 小时窗口", 100.0),
        ("vision · 5 小时窗口", 5.0),
    ]


def test_parse_quota_row_prefix_never_looks_like_account_index(isolated_state):
    """行标识不能用 ``#N``：那是「账号序号」的约定，会被误判成多账号。"""
    spec = gr._parse_relay({
        "id": "relay-a", "base_url": "http://x", "models": [{"id": "m"}],
        "quota": {"path": "/q", "items_path": "rows",
                  "windows": [{"label": "w", "remaining_percent": "pct"}]},
    }).quota
    out = gr.parse_quota({"rows": [{"pct": 100}, {"pct": 50}]}, spec)
    for it in out["items"]:
        assert "#" not in it["label"]
    # load_balance 那边按 ``#N`` 前缀聚合账号，单账号通道不该分出第二个键
    from buddy_proxy.core import load_balance as lb_mod

    assert set(lb_mod.remaining_by_account(out["items"])) == {""}


def test_quota_client_honours_provider_proxy(isolated_state, monkeypatch):
    """额度查询的出站客户端要走 core_net，不吃环境代理。"""
    from buddy_proxy.core import net as core_net

    seen = {}

    def fake_kwargs(provider, **kwargs):
        seen["provider"] = provider
        return dict(kwargs, trust_env=False)

    monkeypatch.setattr(core_net, "provider_client_kwargs", fake_kwargs)
    monkeypatch.setattr(httpx.Client, "get",
                        lambda self, url, headers=None, **kw: httpx.Response(200, json=_MINIMAX_PAYLOAD))
    cfg = gr._parse_relay({"id": "relay-a", "base_url": "http://gw.test",
                           "models": [{"id": "m"}], "quota": _MINIMAX_QUOTA})
    gr.GenericRelayProvider(cfg, api_key="sk-test").quota()
    assert seen["provider"] == "relay-a"
