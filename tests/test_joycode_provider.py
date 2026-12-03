from __future__ import annotations

import asyncio
import functools
import json
from typing import Any
from unittest import mock

import httpx
import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from buddy_proxy.core.metrics_protocol import normalize_usage
from buddy_proxy.joycode import client, discovery
from buddy_proxy.joycode.provider import JoyCodeProvider


def _async_test(fn):
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))
    return wrapped


def _response_payload(*, output: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "id": "resp_1", "object": "response", "status": "completed", "model": "GLM-5.3-agent",
        "output": output if output is not None else [{
            "type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": "pong"}],
        }],
        "usage": {"input_tokens": 12, "output_tokens": 7, "total_tokens": 19,
                  "input_tokens_details": {"cached_tokens": 3}},
    }


def _sse(*events: tuple[str, dict[str, Any]]) -> bytes:
    return "".join(
        f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        for name, payload in events
    ).encode()


def _success_sse() -> bytes:
    return _sse(
        ("response.created", {"type": "response.created", "response": {"id": "resp_1"}}),
        ("response.output_text.delta", {"type": "response.output_text.delta", "delta": "pong",
                                        "item_id": "msg_1", "output_index": 0, "content_index": 0}),
        ("response.completed", {"type": "response.completed", "response": _response_payload()}),
    )


def _provider(monkeypatch, response_bytes: bytes, seen: dict[str, Any] | None = None,
              status: int = 200) -> JoyCodeProvider:
    provider = JoyCodeProvider()
    monkeypatch.setattr(discovery, "discover", lambda: discovery.JoyCodeEndpoint(1, 52281, "sidecar-secret"))

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen["url"] = str(request.url)
            seen["body"] = json.loads(request.content)
            seen["headers"] = request.headers
        return httpx.Response(status, content=response_bytes,
                              headers={"content-type": "text/event-stream"}, request=request)

    provider._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return provider


async def _stream_body(response: StreamingResponse) -> str:
    chunks = []
    async for chunk in response.body_iterator:
        chunks.append(chunk.encode() if isinstance(chunk, str) else chunk)
    return b"".join(chunks).decode()


@_async_test
async def test_native_responses_multiturn_reaches_joycode_upstream(monkeypatch):
    from buddy_proxy.protocols.responses_adapter import responses_request_to_chat

    seen = {}
    provider = _provider(monkeypatch, _success_sse(), seen)
    chat = responses_request_to_chat({
        "model": "joycode/GLM-5.3-agent",
        "instructions": "harness",
        "input": [
            {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": "first"}]},
            {"type": "message", "role": "assistant",
             "content": [{"type": "output_text", "text": "previous answer"}]},
            {"type": "message", "role": "user",
             "content": [{"type": "output_text", "text": "not user input"},
                         {"type": "input_text", "text": "continue"}]},
        ],
    })
    await provider.forward(chat, "responses")
    items = seen["body"]["input"]
    assert items[0]["content"] == "first"
    assert items[1]["role"] == "assistant"
    assert items[1]["content"] == "previous answer"
    assert items[2]["role"] == "user"
    assert items[2]["content"] == "continue"
    assert "not user input" not in json.dumps(seen["body"])


@_async_test
async def test_multiturn_system_tools_and_results_reach_upstream(monkeypatch):
    seen = {}
    provider = _provider(monkeypatch, _success_sse(), seen)
    response = await provider.forward({
        "model": "joycode/GLM-5.3-agent",
        "instructions": "client harness",
        "messages": [
            {"role": "system", "content": "my system only"},
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "answer", "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "lookup", "arguments": "{\"q\":1}"},
            }]},
            {"role": "tool", "tool_call_id": "call_1", "content": "tool result"},
            {"role": "user", "content": "continue"},
        ],
        "tools": [{"type": "function", "function": {
            "name": "lookup", "description": "find", "parameters": {"type": "object"},
        }}],
        "_internal": "drop me",
    }, "openai")
    body = seen["body"]
    assert body["model"] == "GLM-5.3-agent"
    assert body["store"] is False
    assert body["stream"] is True
    assert seen["headers"]["authorization"] == "Bearer sidecar-secret"
    assert seen["headers"]["originator"] == "codex_cli_rs"
    assert seen["headers"]["openai-beta"] == "responses=experimental"
    assert body["instructions"] == "client harness\n\nmy system only"
    assert "You are JoyCode" not in json.dumps(body)
    assert "_internal" not in body
    assert [item["type"] for item in body["input"]] == [
        "message", "message", "function_call", "function_call_output", "message",
    ]
    assert body["input"][-1]["content"] == "continue"
    assert body["tools"][0]["name"] == "lookup"
    assert isinstance(response, JSONResponse)


@_async_test
@pytest.mark.parametrize("protocol", ["openai", "responses", "anthropic"])
async def test_nonstream_three_protocols_and_usage(monkeypatch, protocol):
    provider = _provider(monkeypatch, _success_sse())
    original = {"model": "joycode/GLM-5.3-agent", "messages": [], "max_tokens": 100}
    response = await provider.forward({
        "model": "joycode/GLM-5.3-agent", "messages": [{"role": "user", "content": "hi"}],
        "stream": False,
    }, protocol, original=original)
    assert response.status_code == 200
    payload = json.loads(response.body)
    if protocol == "responses":
        assert payload["usage"]["input_tokens"] == 12
        usage = payload["usage"]
    elif protocol == "anthropic":
        assert payload["type"] == "message"
        assert payload["usage"] == {
            "input_tokens": 9, "output_tokens": 7, "cache_read_input_tokens": 3,
        }
        usage = payload["usage"]
    else:
        assert payload["choices"][0]["message"]["content"] == "pong"
        usage = payload["usage"]
    normalized = normalize_usage(usage)
    assert normalized["prompt_tokens"] == 12
    assert normalized["completion_tokens"] == 7
    assert normalized["credit"] is None


@_async_test
@pytest.mark.parametrize("protocol,needle", [
    ("openai", '"content":"pong"'),
    ("responses", "response.completed"),
    ("anthropic", "event: message_start"),
])
async def test_stream_three_protocols(monkeypatch, protocol, needle):
    provider = _provider(monkeypatch, _success_sse())
    response = await provider.forward({
        "model": "joycode/GLM-5.3-agent", "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    }, protocol)
    assert isinstance(response, StreamingResponse)
    text = await _stream_body(response)
    assert needle in text if needle.startswith("event:") else needle in text.replace(" ", "")
    compact = text.replace(" ", "")
    usage_needle = '"output_tokens":7' if protocol != "openai" else '"completion_tokens":7'
    assert usage_needle in compact


@_async_test
async def test_tool_call_nonstream_survives_projection(monkeypatch):
    response_payload = _response_payload(output=[{
        "type": "function_call", "call_id": "call_1", "name": "lookup", "arguments": "{}",
    }])
    provider = _provider(monkeypatch, _sse(
        ("response.created", {"type": "response.created"}),
        ("response.completed", {"type": "response.completed", "response": response_payload}),
    ))
    response = await provider.forward({"model": "GLM-5.3-agent", "messages": []}, "openai")
    payload = json.loads(response.body)
    assert payload["choices"][0]["finish_reason"] == "tool_calls"
    assert payload["choices"][0]["message"]["tool_calls"][0]["id"] == "call_1"


@_async_test
async def test_http_200_gray_failure_becomes_403_before_stream(monkeypatch):
    payload = {"type": "response.failed", "response": {
        "status": "failed", "error": {"code": "AI_GRAY_ACCESS_DENIED", "message": "访问受限"},
    }}
    provider = _provider(monkeypatch, _sse(("response.failed", payload)))
    response = await provider.forward({"model": "GLM-5.3-agent", "messages": [], "stream": True}, "openai")
    assert isinstance(response, JSONResponse)
    assert response.status_code == 403
    body = json.loads(response.body)
    assert body["error"]["code"] == "AI_GRAY_ACCESS_DENIED"
    assert "访问受限" in body["error"]["message"]


@_async_test
async def test_missing_sidecar_is_actionable(monkeypatch):
    provider = JoyCodeProvider()
    monkeypatch.setattr(discovery, "discover", lambda: None)
    monkeypatch.setattr(discovery, "describe_state", lambda: {"hint": "请打开 JoyCode"})
    with pytest.raises(HTTPException) as caught:
        await provider.forward({"model": "GLM-5.3-agent", "messages": []}, "openai")
    assert caught.value.status_code == 503
    assert "请打开 JoyCode" in caught.value.detail["error"]["message"]


@_async_test
async def test_catalog_refresh_ignores_base_instructions(monkeypatch):
    provider = JoyCodeProvider()
    monkeypatch.setattr(discovery, "discover", lambda: discovery.JoyCodeEndpoint(1, 52281))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"models": [{
            "slug": "new-model", "display_name": "New", "supported_in_api": True,
            "visibility": "list", "context_window": 12345,
            "input_modalities": ["text", "image"],
            "supported_reasoning_levels": [{"effort": "high"}],
            "base_instructions": "do not inject",
        }]})

    provider._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    models = await provider.refresh_models()
    assert models == [{
        "id": "joycode/new-model", "object": "model", "created": 0, "owned_by": "joycode",
        "name": "New", "description": "New（JoyCode 本地代理）", "reasoning": True,
        "tool_call": True, "max_input": 12345, "max_output": 32768,
        "input_modalities": ["text", "image"],
    }]
    assert "base_instructions" not in json.dumps(models)


def test_discovery_skips_other_codex_sidecars(monkeypatch):
    other = '/Codex.app/sidecar/codex-app-server --port 41001'
    joycode = (
        '/JoyCode.app/sidecar/codex-app-server -c model_providers={'
        'base_url="http://127.0.0.1:52281/api/saas/openai/v1",'
        'experimental_bearer_token="joycode-secret"}'
    )
    monkeypatch.setattr(discovery, "_find_sidecars", lambda: [(100, other), (123, joycode)])
    assert discovery.discover() == discovery.JoyCodeEndpoint(123, 52281, "joycode-secret")


def test_discovery_rejects_non_joycode_base_url(monkeypatch):
    command = (
        '/Codex.app/sidecar/codex-app-server -c model_providers={'
        'base_url="http://127.0.0.1:41001/v1"}'
    )
    monkeypatch.setattr(discovery, "_find_sidecars", lambda: [(100, command)])
    assert discovery.discover() is None


def test_discovery_supports_070_base_url(monkeypatch):
    command = '/JoyCode.app/sidecar/codex-app-server -c model_providers={base_url="http://127.0.0.1:52281/api/saas/openai/v1"}'
    monkeypatch.setattr(discovery, "_find_sidecars", lambda: [(123, command)])
    assert discovery.discover() == discovery.JoyCodeEndpoint(123, 52281)


def test_discovery_extracts_sidecar_bearer_without_exposing_it(monkeypatch):
    command = (
        '/JoyCode.app/sidecar/codex-app-server -c model_providers={'
        'base_url="http://127.0.0.1:52281/api/saas/openai/v1",'
        'experimental_bearer_token="sidecar-secret"}'
    )
    monkeypatch.setattr(discovery, "_find_sidecars", lambda: [(123, command)])
    endpoint = discovery.discover()
    assert endpoint.bearer_token == "sidecar-secret"
    assert "sidecar-secret" not in repr(endpoint)


def test_missing_auth_says_relogin(monkeypatch, tmp_path):
    monkeypatch.setenv("JOYCODE_HOME", str(tmp_path))
    with pytest.raises(client.JoyCodeAuthError, match="桌面端重新登录"):
        client.load_auth()


def test_signed_management_url_and_quota(monkeypatch, tmp_path):
    (tmp_path / "auth.json").write_text(json.dumps({
        "tokens": {"refresh_token": "secret", "account_id": "u1"},
        "base_url": "https://base.example", "color_base_url": "https://color.example",
        "realName": "Tester", "login_type": "PIN_JD_CLOUD", "tenant": "tenant",
    }))
    monkeypatch.setenv("JOYCODE_HOME", str(tmp_path))
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["ptKey"] = request.headers.get("ptKey")
        return httpx.Response(200, json={"code": 0, "title": "我的用量", "usageItems": [{
            "title": "套餐积分", "used": "12.5", "total": "100", "remain": "87.5",
            "expireText": "有效期至 2026年12月16日",
        }]})

    with mock.patch("httpx.Client", return_value=httpx.Client(transport=httpx.MockTransport(handler))):
        result = client.quota()
    assert seen["ptKey"] == "secret"
    assert "functionId=get_newpoint_ide" in seen["url"]
    assert "sign=" in seen["url"]
    assert result["items"][0]["remaining"] == 87.5
    assert result["items"][0]["expire_ts"] is not None


def test_daily_login_grant_uses_official_headers_and_success_is_record_only(monkeypatch):
    seen = {}
    monkeypatch.setattr(client, "app_version", lambda: "0.7.0")

    def post(path, function_id, *, extra_headers=None, auth=None):
        seen.update(path=path, function_id=function_id, headers=extra_headers)
        return {"code": 0}

    monkeypatch.setattr(client, "_post", post)
    result = client.checkin_claim()
    assert seen == {
        "path": "/api/saas/points/v1/grant",
        "function_id": "points_grant",
        "headers": {"X-JoyCode-Caller": "IDE", "X-JoyCode-IDE-Version": "0.7.0"},
    }
    assert result["checked_in"] is True
    assert result["claimable"] is False
    assert result["record_only"] is True
    assert JoyCodeProvider().checkin_claim() == result


def test_daily_login_grant_status_requires_local_login(monkeypatch):
    monkeypatch.setattr(client, "load_auth", lambda: (_ for _ in ()).throw(
        client.JoyCodeAuthError("请在 JoyCode 桌面端重新登录")))
    status = client.checkin_status()
    assert status["query_failed"] is True
    assert status["claimable"] is False
    assert "重新登录" in status["message"]


def test_daily_login_grant_business_failure_is_not_success(monkeypatch):
    monkeypatch.setattr(client, "_post", lambda *args, **kwargs: (_ for _ in ()).throw(
        RuntimeError("JoyCode 管理接口：活动已结束")))
    with pytest.raises(RuntimeError, match="活动已结束"):
        client.checkin_claim()


@_async_test
async def test_daily_login_grant_runs_through_automatic_checkin(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from buddy_proxy.benefits import BenefitsManager

    provider = JoyCodeProvider()
    monkeypatch.setattr(provider, "checkin_status", lambda: {
        "checked_in": False, "claimable": True, "record_only": True,
    })
    calls = []
    monkeypatch.setattr(provider, "checkin_claim", lambda: calls.append("grant") or {
        "checked_in": True, "claimable": False, "record_only": True,
    })
    monkeypatch.setattr("buddy_proxy.benefits.read_checkin_settings", lambda: {
        "auto_checkin": True, "checkin_time": "00:00",
    })
    manager = BenefitsManager(tmp_path / "checkin.jsonl", SimpleNamespace(providers={"joycode": provider}))
    await manager._tick()
    await manager._tick()
    assert calls == ["grant"]
    assert manager.history.ok_dates_by_provider()["joycode"]
    entry = await manager.provider_entry("joycode")
    assert entry["checkin"]["done_today"] is True
