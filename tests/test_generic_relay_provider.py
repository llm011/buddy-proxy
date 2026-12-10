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
