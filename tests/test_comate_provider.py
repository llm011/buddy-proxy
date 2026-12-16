"""Comate provider 核心协议测试；所有 httpx 入口均为内存 mock。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest import mock

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from buddy_proxy.comate import credentials
from buddy_proxy.comate.client import ComateError, user_headers
from buddy_proxy.comate.models import resolve_thinking
from buddy_proxy.comate.provider import ComateProvider
from buddy_proxy.comate.translate import normalize_usage


def _event(kind: str, detail: dict[str, Any]) -> dict[str, Any]:
    return {"content": {"type": kind, "detail": detail}}


def _text(delta: str) -> dict[str, Any]:
    return _event("ANSWER", {"delta": delta})


def _usage(input_tokens: int = 10, cached: int = 2, output: int = 5) -> dict[str, Any]:
    return _event("TOKEN_USAGE", {"usage": {"inputTokens": input_tokens,
                  "cachedInputTokens": cached, "outputTokens": output}})


def _tool_call(call_id: str = "call_xml", name: str = "get_weather") -> str:
    return (f'<tool_call_call id="{call_id}" name="{name}">\n<arguments>\n'
            '{"city":"北京"}\n</arguments>\n</tool_call_call>')


class FakeResponse:
    def __init__(self, *, payload: Any = None, events: list[dict[str, Any]] | None = None,
                 status: int = 200, chunks: list[str] | None = None):
        self.status_code = status
        self._payload = payload
        self._events = events or []
        self.headers = {"content-type": "text/event-stream; charset=utf-8"} if events is not None else {
            "content-type": "application/json"}
        self.closed = False
        self._chunks = chunks

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload

    async def aread(self):
        return b""

    async def aclose(self):
        self.closed = True

    async def aiter_lines(self):
        if self._chunks is not None:
            # 模拟任意网络断帧：httpx 的 aiter_lines 会跨 chunk 拼行。
            pending = ""
            for chunk in self._chunks:
                pending += chunk
                while "\n" in pending:
                    line, pending = pending.split("\n", 1)
                    yield line
            if pending:
                yield pending
            return
        for event in self._events:
            line = "data: " + json.dumps(event, ensure_ascii=False)
            yield line
            yield ""


class FakeHttp:
    def __init__(self, event_batches: list[list[dict[str, Any]]] | None = None):
        # [] 表示确实没有任何 execute 响应，不能用 ``or`` 悄悄变成一条成功流。
        self.event_batches = list(event_batches) if event_batches is not None else [[_text("你好"), _usage()]]
        self.models = [{"modelId": "glm-5.3_abc#Hash", "displayName": "GLM",
                        "supportThinking": True, "maxContextWindow": 200,
                        "thinkingConfig": {"switchable": True},
                        "effortConfig": {"levels": [{"value": "low"}, {"value": "high"}],
                                         "defaultLevel": "high"},
                        "supportImage": True}]
        self.calls: list[dict[str, Any]] = []
        self.execute_bodies: list[dict[str, Any]] = []
        self.responses: list[FakeResponse] = []
        self.models_error: Exception | None = None
        self.fragmented = False

    async def get(self, path, **kwargs):
        self.calls.append({"method": "GET", "path": path, **kwargs})
        if self.models_error:
            raise self.models_error
        return FakeResponse(payload={"code": 200, "data": self.models})

    async def post(self, path, **kwargs):
        self.calls.append({"method": "POST", "path": path, **kwargs})
        if path.endswith("/conversation"):
            return FakeResponse(payload={"code": 200, "data": {"id": f"conv-{len(self.calls)}"}})
        if path.endswith("/task"):
            return FakeResponse(payload={"code": 200, "data": {"taskId": f"task-{len(self.calls)}"}})
        raise AssertionError(path)

    def build_request(self, method, path, **kwargs):
        self.calls.append({"method": method, "path": path, **kwargs})
        return httpx.Request(method, "https://comate.baidu.com" + path)

    async def send(self, request, stream=False):
        assert stream is True
        body = next(c["json"] for c in reversed(self.calls) if "json" in c)
        self.execute_bodies.append(body)
        events = self.event_batches.pop(0) if self.event_batches else []
        chunks = None
        if self.fragmented:
            raw = "\n\n".join("data: " + json.dumps(e, ensure_ascii=False) for e in events) + "\n\n"
            chunks = [raw[:5], raw[5:17], raw[17:39], raw[39:]]
        response = FakeResponse(events=events, chunks=chunks)
        self.responses.append(response)
        return response


def _body(messages=None, *, stream=False, tools=True) -> dict[str, Any]:
    out: dict[str, Any] = {
        "model": "comate/glm-5.3_abc#Hash", "messages": messages or [{"role": "user", "content": "hi"}],
        "stream": stream, "reasoning_effort": "high",
    }
    if tools:
        out["tools"] = [{"type": "function", "function": {
            "name": "get_weather", "description": "查天气",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}},
                           "required": ["city"]}}}]
    if stream:
        out["stream_options"] = {"include_usage": True}
    return out


@pytest.fixture(autouse=True)
def isolate_comate_state(monkeypatch, tmp_path):
    """CI 全仓执行时不能吸收其他测试保存的账号，也不能碰本机官方凭据。"""
    from buddy_proxy.comate import failover

    monkeypatch.setenv("BUDDY_COMATE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("COMATE_LICENSE", raising=False)
    monkeypatch.setattr(credentials, "_cli_login", lambda: None)
    monkeypatch.setattr(credentials, "_zulu_process", lambda: None)
    failover._tracker._cooldowns.clear()
    yield
    failover._tracker._cooldowns.clear()


def _provider(monkeypatch, fake: FakeHttp) -> ComateProvider:
    from buddy_proxy.comate import failover

    failover._tracker._cooldowns.clear()
    monkeypatch.setenv("COMATE_LICENSE", "test-license-secret")
    monkeypatch.setattr(failover, "available_accounts", lambda: [credentials.env_credential()])
    provider = ComateProvider()
    provider._client = fake
    return provider


def _json(response) -> dict[str, Any]:
    return json.loads(response.body)


async def _stream_text(response) -> str:
    chunks = []
    async for chunk in response.body_iterator:
        chunks.append(chunk.decode() if isinstance(chunk, bytes) else chunk)
    return "".join(chunks)


async def _run_stream(provider, body, protocol="openai", original=None) -> str:
    # 流必须在同一 event loop 创建并消费，和 ASGI 真实运行方式一致。
    response = await provider.forward(body, protocol, original)
    return await _stream_text(response)


def test_models_full_id_sync_and_thinking_only_from_config(monkeypatch):
    fake = FakeHttp()
    provider = _provider(monkeypatch, fake)
    assert provider.models() == []
    loaded = asyncio.run(provider.refresh_models())
    assert loaded[0]["id"] == "comate/glm-5.3_abc#Hash"
    assert loaded[0]["attachment"] is False  # 本版不上传图片，不谎报能力
    assert loaded[0]["max_input"] == 200_000
    assert loaded[0]["efforts"] == ["none", "low", "high"]
    assert provider.accepts_model("comate/glm-5.3_abc#Hash")
    assert not provider.accepts_model("glm-5.3_abc#Hash")
    assert not provider.accepts_model("comate/")
    info = provider._catalog_raw["glm-5.3_abc#Hash"]
    assert resolve_thinking(info, {"reasoning_effort": "none"}) == {
        "thinkingEnabled": False, "effort": "high"}
    assert resolve_thinking({"modelId": "other"}, {"reasoning_effort": "high"}) == {}


def test_fingerprint_first_history_and_usage(monkeypatch):
    fake = FakeHttp([[_text("done"), _usage(10, 2, 5)]])
    provider = _provider(monkeypatch, fake)
    messages = [{"role": "system", "content": "be brief"},
                {"role": "user", "content": "first"},
                {"role": "assistant", "content": "old answer"},
                {"role": "user", "content": "last"}]
    response = asyncio.run(provider.forward(_body(messages), "openai"))
    payload = _json(response)
    execute = fake.execute_bodies[0]
    assert execute["modelKey"] == "glm-5.3_abc#Hash"
    assert "first" in execute["query"] and "old answer" in execute["query"] and "last" in execute["query"]
    assert "get_weather" in execute["systemReminder"] and "tool_call_call" in execute["systemReminder"]
    assert execute["agentVersion"] == 12
    assert execute["thinkingEnabled"] is True and execute["effort"] == "high"
    task = next(c for c in fake.calls if c["path"].endswith("/task"))
    assert task["json"]["agentVersion"] == 12
    headers = user_headers("a/b c")
    assert headers["login-name"] == "a%2Fb%20c"
    assert headers["Uuap-login-name"] == headers["login-name"]
    assert headers["X-Source"] == "COMATE"
    assert headers["plugin-version"] == "zulucli-4.13.5"
    assert headers["x-skip-fcnap"] == "yes"
    assert all("X-Trace-Id" in c.get("headers", {}) for c in fake.calls)
    assert payload["usage"] == {"prompt_tokens": 12, "completion_tokens": 5,
                                "total_tokens": 17, "prompt_tokens_details": {"cached_tokens": 2}}


def test_missing_usage_is_unknown_not_zero(monkeypatch):
    fake = FakeHttp([[_text("no usage frame")]])
    provider = _provider(monkeypatch, fake)
    payload = _json(asyncio.run(provider.forward(_body(), "openai")))
    assert payload["usage"] == {}
    response = _json(asyncio.run(provider.forward(_body(), "responses")))
    assert response["usage"] is None
    assert normalize_usage(None) == {}


def test_continuation_sends_only_delta_and_take_on_use(monkeypatch):
    fake = FakeHttp([[_text("first answer"), _usage()], [_text("second"), _usage()]])
    provider = _provider(monkeypatch, fake)
    first = _body([{"role": "user", "content": "old"}])
    result = _json(asyncio.run(provider.forward(first, "openai")))
    second_messages = first["messages"] + [result["choices"][0]["message"],
                                           {"role": "user", "content": "new only"}]
    asyncio.run(provider.forward(_body(second_messages), "openai"))
    assert len(fake.execute_bodies) == 2
    second = fake.execute_bodies[1]
    assert second["query"] == "new only"
    assert "old" not in second["query"] and "first answer" not in second["query"]
    assert second["conversationId"] == fake.execute_bodies[0]["conversationId"]
    assert "isFirstQuery" not in second
    # 同一已回复前缀再重试不能复用刚消费的 entry，必须建新会话。
    fake.event_batches.append([_text("retry safe")])
    asyncio.run(provider.forward(_body(second_messages), "openai"))
    assert fake.execute_bodies[2]["conversationId"] != second["conversationId"]
    assert "old" in fake.execute_bodies[2]["query"]


def test_xml_stream_fragmentation_no_leak_and_protocol_stream(monkeypatch):
    fake = FakeHttp([[_text("前文"), _text(_tool_call()), _usage()]])
    fake.fragmented = True
    provider = _provider(monkeypatch, fake)
    text = asyncio.run(_run_stream(provider, _body(stream=True)))
    assert "chat.completion.chunk" in text and '"finish_reason": "tool_calls"' in text
    assert '"name": "get_weather"' in text and '"id": "call_xml"' in text
    assert "<tool_call_call" not in text and "<arguments>" not in text
    assert '"cached_tokens": 2' in text
    assert fake.responses[0].closed


def test_nonstream_native_mapping_then_native_tool_result(monkeypatch):
    native_events = [
        _event("FUNCTION_CALL_START", {"toolUse": [{"id": "n1", "name": "get_weather", "input": {}}]}),
        _event("FUNCTION_CALL_PARAMS_MERGE", {"toolUse": [{"id": "n1", "input": {"city": "北京"}}]}),
        _event("FUNCTION_CALL_END", {"toolUse": [{"id": "n1"}]}), _usage(),
    ]
    fake = FakeHttp([native_events, [_text("sunny")]])
    provider = _provider(monkeypatch, fake)
    first = _json(asyncio.run(provider.forward(_body(), "openai")))
    call = first["choices"][0]["message"]["tool_calls"][0]
    assert call["id"] == "n1" and call["function"]["name"] == "get_weather"
    messages = [{"role": "user", "content": "hi"}, first["choices"][0]["message"],
                {"role": "tool", "tool_call_id": "n1", "content": "25C"}]
    asyncio.run(provider.forward(_body(messages), "openai"))
    result = fake.execute_bodies[1]["toolUseResults"][0]
    assert result["id"] == "n1" and result["name"] == "get_weather"
    assert result["message"] == "25C" and result["success"] is True
    assert fake.execute_bodies[1]["query"] == ""


def test_mixed_xml_and_unknown_native_carries_unavailable_result(monkeypatch):
    unknown = _event("FUNCTION_CALL_START", {"toolUse": [{"id": "bad1", "name": "read_file",
                                                        "input": {"path": "/etc/passwd"}}]})
    fake = FakeHttp([[_text(_tool_call()), unknown], [_text("finished")]])
    provider = _provider(monkeypatch, fake)
    first = _json(asyncio.run(provider.forward(_body(), "openai")))
    assert first["choices"][0]["message"]["tool_calls"][0]["id"] == "call_xml"
    # 第一轮只暴露客户端工具，不在本机执行 read_file；不可达结果保存到会话。
    assert len(fake.execute_bodies) == 1
    messages = [{"role": "user", "content": "hi"}, first["choices"][0]["message"],
                {"role": "tool", "tool_call_id": "call_xml", "content": "sunny"}]
    asyncio.run(provider.forward(_body(messages), "openai"))
    second = fake.execute_bodies[1]
    assert second["toolUseResults"][0]["id"] == "bad1"
    assert second["toolUseResults"][0]["success"] is False
    assert "unavailable" in second["toolUseResults"][0]["message"]
    assert "sunny" in second["query"]


def test_anthropic_and_responses_nonstream_and_stream(monkeypatch):
    for protocol in ("anthropic", "responses"):
        fake = FakeHttp([[_text("pong"), _usage()]])
        provider = _provider(monkeypatch, fake)
        response = asyncio.run(provider.forward(_body(), protocol, {"model": _body()["model"]}))
        payload = _json(response)
        if protocol == "anthropic":
            assert payload["type"] == "message" and payload["content"][0]["text"] == "pong"
            assert payload["usage"]["input_tokens"] == 10
        else:
            assert payload["object"] == "response" and payload["output"][0]["content"][0]["text"] == "pong"
            assert payload["usage"]["input_tokens_details"]["cached_tokens"] == 2
        fake = FakeHttp([[_text("pong"), _usage()]])
        provider = _provider(monkeypatch, fake)
        text = asyncio.run(_run_stream(provider, _body(stream=True), protocol,
                                       {"model": _body()["model"], "stream": True}))
        assert ("message_start" in text and "message_stop" in text) if protocol == "anthropic" else (
            "response.created" in text and "response.completed" in text)


def test_gateway_prefix_stripping_routes_to_bare_upstream_model(monkeypatch, tmp_path):
    from buddy_proxy import __main__ as main_mod
    from buddy_proxy.core import state as state_mod

    fake = FakeHttp([[_text("route ok")]])
    provider = _provider(monkeypatch, fake)
    monkeypatch.setenv("BUDDY_PROXY_SETTINGS", str(tmp_path / "settings.json"))
    state = SimpleNamespace(
        providers={"comate": provider}, default_provider="codebuddy", default_model=None,
        disabled_models=set(), model_schedules={}, model_order={}, metrics=None,
        enable_desensitize=False, enable_optimize_context=False,
        write_log=mock.MagicMock(), logger=mock.MagicMock(), json_logger=mock.MagicMock(),
    )
    monkeypatch.setattr(state_mod, "proxy_state", state)
    client = TestClient(main_mod.app)
    r = client.post("/v1/chat/completions", json={
        "model": "comate/glm-5.3_abc#Hash",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert r.status_code == 200, r.text
    assert r.json()["choices"][0]["message"]["content"] == "route ok"
    assert fake.execute_bodies[0]["modelKey"] == "glm-5.3_abc#Hash"


def test_gateway_responses_original_nonstream_returns_json_response_object(monkeypatch, tmp_path):
    from buddy_proxy import __main__ as main_mod
    from buddy_proxy.core import state as state_mod

    fake = FakeHttp([[_text("pong"), _usage()]])
    provider = _provider(monkeypatch, fake)
    monkeypatch.setenv("BUDDY_PROXY_SETTINGS", str(tmp_path / "settings.json"))
    state = SimpleNamespace(
        providers={"comate": provider}, default_provider="codebuddy", default_model=None,
        disabled_models=set(), model_schedules={}, model_order={}, metrics=None,
        enable_desensitize=False, enable_optimize_context=False,
        write_log=mock.MagicMock(), logger=mock.MagicMock(), json_logger=mock.MagicMock(),
    )
    monkeypatch.setattr(state_mod, "proxy_state", state)
    client = TestClient(main_mod.app)
    r = client.post("/v1/responses", json={
        "model": "comate/glm-5.3_abc#Hash", "input": "hi", "stream": False,
    })
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/json")
    assert r.json()["object"] == "response"
    assert r.json()["output"][0]["content"][0]["text"] == "pong"


def test_responses_original_nonstream_returns_json_response_object(monkeypatch):
    fake = FakeHttp([[_text("pong"), _usage()]])
    provider = _provider(monkeypatch, fake)
    body = _body()
    body["stream"] = True  # 公共 responses_adapter 会这样转换；原始请求才是真相。
    response = asyncio.run(provider.forward(body, "responses", {"model": body["model"], "stream": False}))
    payload = _json(response)
    assert payload["object"] == "response" and payload["output"][0]["content"][0]["text"] == "pong"


def test_stream_usage_before_auth_error_is_still_http_error(monkeypatch):
    fake = FakeHttp([[_usage(), _event("EXCEPTION", {"code": 401})]])
    provider = _provider(monkeypatch, fake)
    with pytest.raises(HTTPException) as raised:
        asyncio.run(provider.forward(_body(stream=True), "openai"))
    assert raised.value.status_code == 401
    assert "登录" in raised.value.detail["error"]["message"]
    assert "test-license-secret" not in raised.value.detail["error"]["message"]


@pytest.mark.parametrize("stream", [False, True])
def test_precommit_auth_switches_to_second_saved_account(monkeypatch, tmp_path, stream):
    from buddy_proxy.comate import failover

    failover._tracker._cooldowns.clear()
    monkeypatch.delenv("COMATE_LICENSE", raising=False)
    monkeypatch.setattr(credentials, "_cli_login", lambda: None)
    monkeypatch.setattr(credentials, "_zulu_process", lambda: None)
    monkeypatch.setenv("BUDDY_COMATE_STATE_DIR", str(tmp_path / "state"))
    credentials.save_license("bad-account-license")
    credentials.save_license("good-account-license")
    calls = []

    class AccountClient:
        def __init__(self, license_value, http):
            self.license = license_value
            self.account_id = credentials.account_id_for(license_value)
            self.http = http

        async def list_models(self):
            return [{"modelId": "glm-5.3_abc#Hash", "displayName": "GLM"}]

        async def create_session(self):
            calls.append(self.license)
            return "conversation-good", "task-good"

        def build_execute_body(self, **kwargs):
            return kwargs

        async def start_execute(self, body):
            if "bad" in self.license:
                raise ComateError("bad license", status=401, kind="auth")
            return FakeResponse(events=[_text("second-account-ok")])

    fake = FakeHttp([[]])
    monkeypatch.setattr("buddy_proxy.comate.provider.ComateClient", AccountClient)
    provider = ComateProvider()
    provider._client = fake
    response = asyncio.run(provider.forward(_body(stream=stream), "openai"))
    if stream:
        assert "second-account-ok" in asyncio.run(_stream_text(response))
    else:
        assert _json(response)["choices"][0]["message"]["content"] == "second-account-ok"
    assert calls == ["bad-account-license", "good-account-license"]


def test_thinking_config_is_isolated_by_account(monkeypatch, tmp_path):
    from buddy_proxy.comate import failover

    failover._tracker._cooldowns.clear()
    monkeypatch.delenv("COMATE_LICENSE", raising=False)
    monkeypatch.setattr(credentials, "_cli_login", lambda: None)
    monkeypatch.setattr(credentials, "_zulu_process", lambda: None)
    monkeypatch.setenv("BUDDY_COMATE_STATE_DIR", str(tmp_path / "state"))
    for license_value in ("account-a", "account-b"):
        credentials.save_license(license_value)
    seen = []

    class AccountClient:
        def __init__(self, license_value, http):
            self.license = license_value
            self.account_id = credentials.account_id_for(license_value)

        async def list_models(self):
            # 同一 modelId 在不同账号上的 effort 配置不同，不能互相覆盖。
            levels = ["low"] if self.license == "account-a" else ["max"]
            return [{"modelId": "glm-5.3_abc#Hash", "supportThinking": True,
                     "thinkingConfig": {"switchable": True},
                     "effortConfig": {"levels": levels, "defaultLevel": levels[0]}}]

        async def create_session(self):
            return "conversation", "task"

        def build_execute_body(self, **kwargs):
            seen.append((self.license, kwargs["thinking"]))
            return kwargs

        async def start_execute(self, body):
            return FakeResponse(events=[_text("ok")])

    monkeypatch.setattr("buddy_proxy.comate.provider.ComateClient", AccountClient)
    provider = ComateProvider()
    provider._client = FakeHttp([])
    asyncio.run(provider.forward(_body(), "openai"))
    failover.mark_cooldown(credentials.account_id_for("account-a"))
    asyncio.run(provider.forward(_body(), "openai"))
    assert seen[0][1]["effort"] == "low" and seen[1][1]["effort"] == "max"
    assert len(provider.models()) == 1


def test_concurrent_account_catalog_and_thinking_do_not_cross(monkeypatch, tmp_path):
    from buddy_proxy.comate import failover

    failover._tracker._cooldowns.clear()
    monkeypatch.delenv("COMATE_LICENSE", raising=False)
    monkeypatch.setattr(credentials, "_cli_login", lambda: None)
    monkeypatch.setattr(credentials, "_zulu_process", lambda: None)
    monkeypatch.setenv("BUDDY_COMATE_STATE_DIR", str(tmp_path / "state"))
    for license_value in ("account-a", "account-b"):
        credentials.save_license(license_value)
    seen = []

    class ConcurrentClient:
        def __init__(self, license_value, http):
            self.license = license_value
            self.account_id = credentials.account_id_for(license_value)

        async def list_models(self):
            # 强制交错：A 在这里挂起时，B 完成 list/create，旧共享 current 指针会串号。
            if self.license == "account-a":
                await asyncio.sleep(0.03)
            level = "low" if self.license == "account-a" else "max"
            return [{"modelId": "glm-5.3_abc#Hash", "supportThinking": True,
                     "thinkingConfig": {"switchable": True},
                     "effortConfig": {"levels": [level], "defaultLevel": level}}]

        async def create_session(self):
            await asyncio.sleep(0)
            return "conversation", "task"

        def build_execute_body(self, **kwargs):
            seen.append((self.license, kwargs["thinking"]))
            return kwargs

        async def start_execute(self, body):
            return FakeResponse(events=[_text("ok")])

    monkeypatch.setattr("buddy_proxy.comate.provider.ComateClient", ConcurrentClient)
    provider = ComateProvider()
    provider._client = FakeHttp([])

    async def run():
        await provider.forward(_body(), "openai")
        failover.mark_cooldown(credentials.account_id_for("account-a"))
        await provider.forward(_body(), "openai")

    asyncio.run(run())
    assert dict(seen)["account-a"]["effort"] == "low"
    assert dict(seen)["account-b"]["effort"] == "max"
    assert len({key for values in provider._session_scopes.values() for key in values}) == 2


def test_concurrent_interleaved_prepare_uses_request_local_account(monkeypatch, tmp_path):
    from buddy_proxy.comate import failover

    failover._tracker._cooldowns.clear()
    monkeypatch.delenv("COMATE_LICENSE", raising=False)
    monkeypatch.setattr(credentials, "_cli_login", lambda: None)
    monkeypatch.setattr(credentials, "_zulu_process", lambda: None)
    monkeypatch.setenv("BUDDY_COMATE_STATE_DIR", str(tmp_path / "state"))
    credentials.save_license("account-a")
    credentials.save_license("account-b")
    seen = []

    class InterleavedClient:
        def __init__(self, license_value, http):
            self.license = license_value
            self.account_id = credentials.account_id_for(license_value)

        async def list_models(self):
            if self.license == "account-a":
                await asyncio.sleep(0.02)
            level = "low" if self.license == "account-a" else "max"
            return [{"modelId": "glm-5.3_abc#Hash", "supportThinking": True,
                     "thinkingConfig": {"switchable": True},
                     "effortConfig": {"levels": [level], "defaultLevel": level}}]

        async def create_session(self):
            await asyncio.sleep(0)
            return "conversation", "task"

        def build_execute_body(self, **kwargs):
            seen.append((self.license, kwargs["thinking"]))
            return kwargs

        async def start_execute(self, body):
            return FakeResponse(events=[_text("ok")])

    monkeypatch.setattr("buddy_proxy.comate.provider.ComateClient", InterleavedClient)
    provider = ComateProvider()
    provider._client = FakeHttp([])
    accounts = credentials.candidates()
    assert len(accounts) == 2
    calls = iter((accounts, accounts[1:]))
    monkeypatch.setattr(failover, "available_accounts", lambda: next(calls))

    async def run():
        await asyncio.gather(provider.forward(_body(), "openai"), provider.forward(_body(), "openai"))

    asyncio.run(run())
    assert dict(seen)["account-a"]["effort"] == "low"
    assert dict(seen)["account-b"]["effort"] == "max"


def test_deleted_inflight_account_cannot_repopulate_session_cache(monkeypatch):
    provider = _provider(monkeypatch, FakeHttp([]))
    account_id = credentials.account_id_for("test-license-secret")
    scope = "scope-a"
    provider._session_scopes[account_id] = {scope}
    provider.clear_account(account_id)

    async def stream():
        yield {"type": "text", "text": "late"}

    async def consume():
        async for _ in provider._openai_stream(stream(), "id", 1, "model", {}, None, [scope], [], account_id):
            pass

    asyncio.run(consume())
    assert not provider.sessions.has(scope)


def test_stream_first_event_auth_and_quota_are_http_errors_not_fake_200(monkeypatch):
    for kind, status in (("EXCEPTION", 401), ("QUOTA_EXCEED", 429)):
        detail = {"code": 401} if status == 401 else {}
        fake = FakeHttp([[_event(kind, detail)]])
        provider = _provider(monkeypatch, fake)
        with pytest.raises(HTTPException) as raised:
            asyncio.run(provider.forward(_body(stream=True), "openai"))
        assert raised.value.status_code == status
        message = raised.value.detail["error"]["message"]
        assert "登录" in message if status == 401 else "额度" in message
        assert "test-license-secret" not in message


def test_stream_error_after_output_is_actionable_and_closes(monkeypatch):
    fake = FakeHttp([[_text("partial"), _event("EXCEPTION", {"code": 429})]])
    provider = _provider(monkeypatch, fake)
    text = asyncio.run(_run_stream(provider, _body(stream=True)))
    assert "partial" in text and '"code": 429' in text and "稍后" in text
    assert fake.responses[0].closed


def test_truncated_xml_is_not_leaked_and_transport_cleanup(monkeypatch):
    fake = FakeHttp([[_text("safe"), _text('<tool_call_call id="x" name="get_weather"><arguments>{"city":')]])
    provider = _provider(monkeypatch, fake)
    payload = _json(asyncio.run(provider.forward(_body(), "openai")))
    content = payload["choices"][0]["message"]["content"]
    assert content == "safe" and "tool_call_call" not in content
    assert fake.responses[0].closed


def test_broken_frame_json_is_ignored_and_stream_closes(monkeypatch):
    # 单独构造带坏 JSON 的响应，验证解析器跳过坏帧而非泄漏或中止整流。
    async def run():
        from buddy_proxy.comate.client import iter_sse
        response = FakeResponse(events=[], chunks=[
            'data: {"content":', '\n\ndata: {"content":{"type":"ANSWER","detail":{"delta":"ok"}}}\n\n'])
        events = [event async for event in iter_sse(response)]
        return response, events

    response, events = asyncio.run(run())
    assert events[0]["content"]["detail"]["delta"] == "ok"
    assert response.closed


def test_refresh_failure_keeps_old_snapshot(monkeypatch):
    fake = FakeHttp()
    provider = _provider(monkeypatch, fake)
    asyncio.run(provider.refresh_models())
    fake.models_error = httpx.ConnectError("offline")
    loaded = asyncio.run(provider.refresh_models(force=True))
    assert loaded[0]["id"] == "comate/glm-5.3_abc#Hash"


def test_quota_null_data_is_honest_and_does_not_log_query(monkeypatch):
    """daily_cost 回 ``data:null``：上游认 License，只是没有日用量口径；
    不能把「查不到用量」画成 0% 或「查询失败」。"""
    monkeypatch.setenv("COMATE_LICENSE", "quota-secret")
    monkeypatch.setattr(credentials, "available_accounts", lambda: [])
    provider = ComateProvider()
    fake_response = mock.Mock(status_code=200)
    fake_response.json.return_value = {"code": 200, "data": None}
    fake_client = mock.MagicMock()
    fake_client.__enter__.return_value.get.return_value = fake_response
    with mock.patch("buddy_proxy.comate.provider.httpx.Client", return_value=fake_client) as ctor:
        result = provider.quota()
    # 新契约：不抛 query_failed，而是带 accounts 的正常返回；面板按 accounts
    # 逐个显示可用性，额度未知就明说未知。
    assert "query_failed" not in result
    assert "accounts" in result and len(result["accounts"]) == 1
    acc = result["accounts"][0]
    assert acc["state"] == "ok"
    assert acc["note"] == "上游不提供日用量"
    args, kwargs = fake_client.__enter__.return_value.get.call_args
    assert args[0] == "/api/openapi/v3/agent/daily_cost"
    assert kwargs["params"] == {"username": "quota-secret"}
    assert "quota-secret" not in repr(result)


def _daily_cost(*, status_code: int = 200, payload: Any = None, error: Exception | None = None):
    """把 quota() 里那次 daily_cost 换成内存里的响应（否则真实 httpx 会打公网）。"""
    fake_client = mock.MagicMock()
    get = fake_client.__enter__.return_value.get
    if error is not None:
        get.side_effect = error
    else:
        response = mock.Mock(status_code=status_code)
        response.json.return_value = payload
        get.return_value = response
    return mock.patch("buddy_proxy.comate.provider.httpx.Client", return_value=fake_client)


def _one_env_license(monkeypatch, value: str = "quota-secret") -> None:
    monkeypatch.setenv("COMATE_LICENSE", value)
    monkeypatch.setattr(credentials, "available_accounts", lambda: [])


def test_quota_upstream_rejection_marks_account_unusable(monkeypatch):
    """HTTP 4xx/5xx 是「上游明确拒绝」：账号此刻不可用，且要短缓存好让它自愈。"""
    _one_env_license(monkeypatch)
    with _daily_cost(status_code=401, payload={"status": "UNAUTHORIZED"}):
        result = ComateProvider().quota()
    acc = result["accounts"][0]
    assert acc["state"] == "rejected"
    assert "401" in acc["note"]
    assert result["query_failed"] is True
    assert result["items"] == []
    assert "quota-secret" not in repr(result)


def test_quota_network_failure_is_unknown_not_unusable(monkeypatch):
    """断网/超时只是「没法判断」。把它并进 rejected 会让一次抖动把好号标成不可用，
    用户就会去删号重登——所以必须单独一档。"""
    _one_env_license(monkeypatch)
    with _daily_cost(error=httpx.ConnectError("boom")):
        result = ComateProvider().quota()
    acc = result["accounts"][0]
    assert acc["state"] == "unknown"
    assert "查询失败" in acc["note"]
    assert result["query_failed"] is True


@pytest.mark.parametrize("payload", [
    {"status": "UNAUTHORIZED", "message": "没有授权!", "data": None},
    {"code": 401, "data": None},
])
def test_quota_200_error_envelope_is_rejected(monkeypatch, payload):
    """上游把「没授权」塞在 200 的信封里；只看状态码会给用不了的号挂绿标。"""
    _one_env_license(monkeypatch)
    with _daily_cost(payload=payload):
        result = ComateProvider().quota()
    assert result["accounts"][0]["state"] == "rejected"
    assert result["query_failed"] is True


@pytest.mark.parametrize("payload", [
    {"status": "RATE_LIMITED", "data": None},
    {"code": 500, "data": None},
    {"success": False, "data": None},
])
def test_quota_200_transient_envelope_is_unknown_not_unusable(monkeypatch, payload):
    """限流、服务忙这类非 OK 状态过一会儿自己会好；标成「不可用」会让用户
    以为号坏了去删号重登。只有 UNAUTHORIZED/FORBIDDEN 才是 rejected。"""
    _one_env_license(monkeypatch)
    with _daily_cost(payload=payload):
        result = ComateProvider().quota()
    assert result["accounts"][0]["state"] == "unknown"
    assert result["query_failed"] is True


@pytest.mark.parametrize("payload", [
    {"status": "OK", "message": "操作成功！", "data": None},
    {"status": "ok", "data": None},
    {"code": 200, "data": None},
    {"data": None},
])
def test_quota_normal_envelope_is_ok(monkeypatch, payload):
    """正常信封（实测就是 ``status:"OK"`` / ``code:200``）必须仍是 ok，
    否则面板会把所有 SaaS 账号都标成不可用。"""
    _one_env_license(monkeypatch)
    with _daily_cost(payload=payload):
        result = ComateProvider().quota()
    acc = result["accounts"][0]
    assert acc["state"] == "ok"
    assert acc["note"] == "上游不提供日用量"
    assert "query_failed" not in result


def test_quota_non_object_body_is_unknown(monkeypatch):
    """200 但响应体不是 JSON 对象：什么都没确认，不能说 ok。"""
    _one_env_license(monkeypatch)
    with _daily_cost(payload=[1, 2, 3]):
        result = ComateProvider().quota()
    assert result["accounts"][0]["state"] == "unknown"


def test_quota_one_rejected_account_does_not_hide_the_healthy_one(monkeypatch):
    """一个号被拒不能把另一个号的额度一起吞掉——面板要逐个账号显示。"""
    creds = [credentials.ComateCredential(license=f"lic-{n}", account_id=f"id{n}") for n in (1, 2)]
    monkeypatch.setattr(credentials, "candidates", lambda: creds)
    monkeypatch.setattr(credentials, "list_accounts", lambda: [])
    rejected = mock.Mock(status_code=429)
    rejected.json.return_value = {"status": "OK"}
    healthy = mock.Mock(status_code=200)
    healthy.json.return_value = {"status": "OK", "data": {"cost": 3.5}}
    fake_client = mock.MagicMock()
    fake_client.__enter__.return_value.get.side_effect = [rejected, healthy]
    with mock.patch("buddy_proxy.comate.provider.httpx.Client", return_value=fake_client):
        result = ComateProvider().quota()
    assert [a["state"] for a in result["accounts"]] == ["rejected", "ok"]
    assert [a["account_id"] for a in result["accounts"]] == ["id1", "id2"]
    assert [(i["account_id"], i["used"]) for i in result["items"]] == [("id2", 3.5)]
    # 只要有一个账号探针失败就短缓存：恢复后几十秒内自愈，而不是挂满整个 TTL。
    assert result["query_failed"] is True


def test_account_status_entries_carry_no_numbers(monkeypatch):
    """可用性条目绝不能带 percent/remaining/total：负载均衡权重与余额告警会把
    它们当成额度读（``remaining_by_account`` / ``_quota_low`` 只认数字）。"""
    _one_env_license(monkeypatch)
    with _daily_cost(payload={"status": "OK", "data": None}):
        result = ComateProvider().quota()
    acc = result["accounts"][0]
    assert set(acc) <= {"index", "account_id", "state", "note"}
    assert all(i.get("remaining") is None for i in result["items"])
