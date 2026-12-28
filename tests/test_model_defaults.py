"""Offline tests assert wire payloads, not only the normalized chat body."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from buddy_proxy import __main__ as main
from buddy_proxy.codebuddy_provider import forward
from buddy_proxy.core import cooldown, settings, state
from buddy_proxy.doubaowork import catalog
from buddy_proxy.doubaowork.provider import DoubaoWorkProvider
from buddy_proxy.providers.deepseek import DeepSeekProvider


@pytest.fixture
def app_state(monkeypatch, tmp_path):
    monkeypatch.setenv("BUDDY_PROXY_SETTINGS", str(tmp_path / "settings.json"))
    st = state.ProxyState(None, tmp_path, None)
    monkeypatch.setattr(state, "proxy_state", st)
    catalog.reset()
    yield st, TestClient(main.app)
    catalog.reset()


@pytest.mark.parametrize("path,content,field,expected,override", [
    ("chat/completions", {"messages": [{"role": "user", "content": "hi"}]},
     "reasoning_effort", "low", {"thinking": {"type": "disabled"}}),
    ("responses", {"input": "hi", "reasoning": {"summary": "auto"}},
     "reasoning", {"effort": "low", "summary": "auto"}, {"reasoning": {"effort": "none"}}),
    ("messages", {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 42,
                  "output_config": {"format": {"type": "json_schema"}}},
     "output_config", {"effort": "low", "format": {"type": "json_schema"}}, {"thinking": False}),
])
def test_native_wire_defaults_and_explicit_overrides(app_state, path, content, field, expected, override):
    st, client = app_state
    seen = []

    def capture(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, content=b"data: [DONE]\n\n" if seen[-1]["stream"] else b'{"ok":true}')

    p = DeepSeekProvider(api_key="sk-test", base_url="https://upstream.invalid")
    p._client = httpx.AsyncClient(transport=httpx.MockTransport(capture))
    st.providers[p.id] = p
    body = {**content, "model": "deepseek/deepseek-v4.1-flash"}
    url = "/v1/" + path
    assert client.post(url, json=body).status_code == 200
    assert seen[-1].get(field) == content.get(field)

    st.model_defaults = {"deepseek/deepseek-flash": {"effort": "low"}}
    for stream in (False, True):
        assert client.post(url, json={**body, "stream": stream}).status_code == 200
        assert seen[-1][field] == expected
        assert seen[-1]["model"] == "deepseek-flash"
        assert seen[-1].get("max_tokens") == body.get("max_tokens")
        if field != "reasoning_effort":
            assert "reasoning_effort" not in seen[-1]
    assert client.post(url, json={**body, **override}).status_code == 200
    assert all(seen[-1][key] == value for key, value in override.items())
    assert seen[-1].get(field) == override.get(field, content.get(field))


def test_ui_validation_persistence_and_independent_reset(app_state):
    st, client = app_state
    channel = DoubaoWorkProvider()
    st.providers[channel.id] = channel
    ref = {"provider": channel.id, "model": "kimi-k3.2-flash"}
    url = "/ui/api/model-defaults"
    view = client.get(url, params=ref).json()
    assert view["effort"]["options"] == ["low", "high", "max"]
    assert view["window"]["inherited"] == 1_000_000
    assert view["window"]["options"] == [256_000, 300_000, 1_000_000]
    assert client.post(url, json={**ref, "effort": "medium"}).status_code == 400
    assert client.post(url, json={**ref, "window": 600_000}).status_code == 400
    assert client.post(url, json={**ref, "window": True}).status_code == 400
    assert client.post(url, json={**ref, "effort": "low", "window": 300_000}).status_code == 200
    st.model_defaults = settings.model_defaults(settings.load_settings())
    assert client.get(url, params=ref).json()["configured"] == {"effort": "low", "window": 300_000}
    assert client.post(url, json={**ref, "effort": None}).json()["configured"] == {"window": 300_000}
    assert client.post(url, json={**ref, "window": None}).json()["configured"] == {}
    assert settings.model_defaults(settings.load_settings()) == {}


@pytest.mark.parametrize("stream", [False, True])
def test_native_profile_and_explicit_controls(app_state, monkeypatch, stream):
    from types import SimpleNamespace
    from buddy_proxy.doubaowork import provider as dw

    st, client = app_state
    p = DoubaoWorkProvider()
    monkeypatch.setattr(p, "ensure_auth", lambda: None)
    st.providers[p.id] = p
    account = SimpleNamespace(uid="test", device_id="dummy")
    monkeypatch.setattr(p, "_pick_sync_account", lambda **kw: account)
    monkeypatch.setattr(dw.credentials, "list_accounts", lambda: [account])
    monkeypatch.setattr(dw.credentials, "mark_ok", lambda _uid: None)
    sent = []

    class Upstream(dw.DoubaoWorkClient):
        def __init__(self, acct, **kw):
            self.account, self.bot_id, self.workspace = acct, "bot", "/tmp"

        def open_completion(self, payload):
            sent.append(payload["option"]["model_config"])

        def iter_events(self, _response):
            yield SimpleNamespace(deltas=[("text", "ok")])

        def chat_collect(self, **kw):
            self.open_completion(self.build_request(**kw))
            return {"text": "ok"}

    monkeypatch.setattr(dw, "make_client", Upstream)
    st.model_defaults = {"doubaowork/kimi-k3.2-flash": {"effort": "low", "window": 300_000}}
    body = {"model": "doubaowork/kimi-k3.2-flash", "stream": stream,
            "messages": [{"role": "user", "content": "hi"}]}
    assert client.post("/v1/chat/completions", json=body).status_code == 200
    assert sent[-1]["memory_profile_key"] == "300k"
    assert sent[-1]["reasoning_effort"] == 3
    assert sent[-1]["model_extra_params"]["total_window_size"] == "300000"
    assert client.post("/v1/messages", json={**body, "max_tokens": 53,
        "memory_profile_key": "1m", "output_config": {"effort": "max"}}).status_code == 200
    assert sent[-1]["memory_profile_key"] == "1m"
    assert sent[-1]["reasoning_effort"] == 7


def test_candidate_defaults_do_not_leak_into_fallback(app_state, monkeypatch):
    st, client = app_state
    seen = []

    def capture(req):
        seen.append(json.loads(req.content))
        return httpx.Response(503, json={"error": {"message": "unavailable"}})

    p = DeepSeekProvider(api_key="sk-test", base_url="https://upstream.invalid")
    p._client = httpx.AsyncClient(transport=httpx.MockTransport(capture))
    st.providers[p.id] = p
    monkeypatch.setattr(cooldown, "is_marked", lambda *a: False)
    monkeypatch.setattr(cooldown, "mark_failed", lambda *a, **kw: None)
    monkeypatch.setattr(cooldown, "note_success", lambda *a: None)
    from fastapi.responses import JSONResponse

    async def backup(body, protocol_name, original):
        seen.append(original)
        return JSONResponse({"ok": True})

    monkeypatch.setattr(forward._default_codebuddy, "forward", backup)
    st.model_order = {"space-bunny": ["deepseek/deepseek-flash", "codebuddy/space-bunny"]}
    st.model_defaults = {"deepseek/deepseek-flash": {"effort": "low"}}
    response = client.post("/v1/responses", json={"model": "space-bunny", "input": "hi"})
    assert response.status_code == 200
    assert seen[0]["reasoning"]["effort"] == "low"
    assert "reasoning" not in seen[1]


def test_codebuddy_wire_defaults_and_local_budget(app_state, monkeypatch):
    from buddy_proxy.codebuddy_provider import pipeline, provider as cb

    st, client = app_state
    st.model_defaults = {"codebuddy/space-bunny": {"window": 300_000, "effort": "max"}}
    from types import SimpleNamespace
    monkeypatch.setattr(cb.failover, "available_accounts", lambda *a, **kw: [SimpleNamespace(id="test")])
    monkeypatch.setattr(cb.creds, "ensure_account_token", lambda _id: ("dummy", {}))
    monkeypatch.setattr(cb.creds, "auth_headers_from_cred", lambda _cred: {})
    monkeypatch.setattr(cb.creds, "endpoint", lambda _region: "https://upstream.invalid")
    seen = []

    def capture(request):
        seen.append(json.loads(request.content))
        chunk = {"id": "test", "model": "space-bunny", "created": 1,
                 "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]}
        return httpx.Response(200, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

    monkeypatch.setattr(pipeline.core_net, "async_client", lambda **_kw:
                        httpx.AsyncClient(transport=httpx.MockTransport(capture)))
    model = "codebuddy/space-bunny"
    messages = [{"role": "user", "content": "hi"}]
    body = {"model": model, "max_tokens": 42, "messages": messages}
    for path, content in (("chat/completions", body), ("messages", body),
                          ("responses", {"model": model, "input": "hi", "max_output_tokens": 42})):
        for stream in (False, True):
            assert client.post(f"/v1/{path}", json={**content, "stream": stream}).status_code == 200
            assert seen[-1]["max_tokens"] == 42 and seen[-1]["reasoning_effort"] == "max"
            assert "context_window" not in seen[-1]
    assert client.post("/v1/messages", json={**body, "thinking": {"type": "disabled"}}).status_code == 200
    assert seen[-1]["reasoning_effort"] == "none"
    prior_sends = len(seen)
    response = client.post("/v1/chat/completions", json={**body,
        "messages": [*messages, {"role": "user", "content": "x" * 800_000}]})
    assert response.status_code == 400 and len(seen) == prior_sends
    assert response.json()["detail"]["error"]["type"] == "context_length_exceeded"


@pytest.mark.parametrize("explicit", [None, "none", 0, False])
def test_chat_explicit_effort_presence_blocks_default(explicit):
    from buddy_proxy.core.model_defaults import Effort, inject_effort

    body = {"reasoning_effort": explicit}
    assert inject_effort(body, None, "openai", "high", Effort(("high",))) == (body, None)


def test_catalog_change_disables_stale_default(app_state):
    st, client = app_state
    p = DeepSeekProvider(api_key="sk-test", base_url="https://upstream.invalid")
    p._models = [{"id": "deepseek-flash", "reasoning_levels": ["high"]}]
    seen = []

    def capture(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    p._client = httpx.AsyncClient(transport=httpx.MockTransport(capture))
    st.providers[p.id] = p
    st.model_defaults = {"deepseek/deepseek-flash": {"effort": "low"}}
    assert client.post("/v1/chat/completions", json={
        "model": "deepseek/deepseek-flash", "messages": [{"role": "user", "content": "hi"}],
    }).status_code == 200
    assert "reasoning_effort" not in seen[0]
