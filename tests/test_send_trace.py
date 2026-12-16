"""模型发送边界、请求换档和流生命周期（离线）。"""
import asyncio
import hashlib
from types import SimpleNamespace
from unittest.mock import Mock, AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from buddy_proxy.codebuddy_provider import observability as obs, pipeline
from buddy_proxy.core import load_balance as lb
from buddy_proxy.core.send_trace import note_send, request_scope
from buddy_proxy.providers import minimax, minimax_code
from buddy_proxy.web import routes


@pytest.fixture
def state(monkeypatch):
    state = SimpleNamespace(metrics=Mock(), write_log=Mock(), enable_optimize_context=False)
    monkeypatch.setattr(obs, "get_state", lambda: state)
    monkeypatch.setattr(routes, "get_state", lambda: state)
    monkeypatch.setattr(routes, "diagnostic", Mock())
    monkeypatch.setattr(obs, "_remember_baseline", Mock())
    return state


def dispatch(state, coro, provider="minimax", stream=False):
    return obs._instrument(state, coro, provider_id=provider, model_id="test",
                           protocol="openai", stream=stream)


def traces(state):
    return [c.kwargs["usage_trace"] for c in state.metrics.record.call_args_list]


@pytest.mark.parametrize("route", [routes.chat_completions, routes.create_message, routes.create_response])
def test_route_groups_dispatches_not_sends(state, monkeypatch, route):
    async def failed():
        note_send("private-account")
        note_send("private-account")
        note_send("other")
        raise HTTPException(429, "busy")

    async def forward(*args, **kwargs):
        with pytest.raises(HTTPException):
            await dispatch(state, failed())
        return await dispatch(state, asyncio.sleep(0, result=JSONResponse({"ok": True})), "unknown")

    monkeypatch.setattr(routes, "forward_chat", forward)
    req = SimpleNamespace(headers={"x-session-id": "private-session", "authorization": "Bearer secret"},
                          client=None, body=AsyncMock(return_value=b'{"model":"x","input":"private-body","messages":[]}'))
    asyncio.run(route(req))
    asyncio.run(route(req))
    a, b, c, d = traces(state)
    assert a["request_id"] == b["request_id"] != c["request_id"] == d["request_id"]
    assert {
        key: a[key] for key in (
            "request_id", "source", "interrupted", "session_hash",
            "send_count", "send_reasons",
        )
    } == dict(request_id=a["request_id"], source="client", interrupted=False,
              session_hash=hashlib.sha256(b"private-session").hexdigest()[:16],
              send_count=3, send_reasons=["initial", "retry", "account_switch"])
    assert [item["reason"] for item in a["attempts"]] == [
        "initial", "retry", "account_switch"]
    assert [item["account"] for item in a["attempts"]] == [
        "private-account", "private-account", "other"]
    assert all(isinstance(item["ts_ms"], int) and item["ts_ms"] > 0
               for item in a["attempts"])
    assert b["send_count"] is None and b["send_reasons"] == []
    assert b["attempts"] == []
    assert "private-session" not in str(state.write_log.call_args_list)


@pytest.mark.parametrize("end", ["done", "eof", "close", "cancel"])
def test_late_stream_has_own_counter_and_source(state, end):
    async def chunks():
        note_send()
        yield b'data: {}\n\n'
        if end == "done":
            yield b'data: [DONE]\n\n'
        if end == "cancel":
            raise asyncio.CancelledError

    async def run():
        token = lb.set_session_key("s1")
        with request_scope("probe"):
            response = await dispatch(state, asyncio.sleep(0, result=StreamingResponse(chunks())), stream=True)
        lb.reset_session_key(token)
        await dispatch(state, asyncio.sleep(0, result=JSONResponse({"ok": True})))
        iterator = response.body_iterator
        await anext(iterator)
        if end == "close":
            await iterator.aclose()
        elif end == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await anext(iterator)
        else:
            _ = [part async for part in iterator]

    asyncio.run(run())
    bg, stream = traces(state)
    assert bg["source"] == "background" and bg["send_count"] == 0
    assert stream["source"] == "probe" and stream["session_hash"] and stream["send_count"] == 1
    assert stream["interrupted"] is (end != "done")


@pytest.mark.parametrize("code", [False, True])
def test_minimax_transport_failure_counted_but_not_auth(state, monkeypatch, code):
    if code:
        provider = minimax_code.MiniMaxCodeProvider()
        monkeypatch.setattr(minimax_code.oauth, "access_token", lambda: "fake")
        monkeypatch.setattr(minimax_code.oauth, "api_base", lambda: "https://example.test")
    else:
        provider = minimax.MiniMaxProvider(api_key="fake", base_url="https://example.test")
    body = {"model": "MiniMax-M4", "messages": [{"role": "user", "content": "hello"}]}
    monkeypatch.setattr(provider, "ensure_auth", Mock(side_effect=[HTTPException(401), None]))
    handler = Mock(side_effect=httpx.ConnectError("offline"))
    provider._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    for status in (401, 502):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(dispatch(state, provider.forward(body, "openai"), provider.id))
        assert exc.value.status_code == status
    assert handler.call_count == 1
    assert [t["send_count"] for t in traces(state)] == [0, 1]


def test_codebuddy_collect_retries(state, monkeypatch):
    monkeypatch.setattr(pipeline, "get_state", lambda: state)
    handler = Mock(side_effect=lambda req: httpx.Response(429))
    monkeypatch.setattr(pipeline.core_net, "async_client", lambda **kw: httpx.AsyncClient(
        transport=httpx.MockTransport(handler)))

    async def forward():
        for account in ("a", "b"):
            obs.ACCOUNT_META.get()["account"] = account
            with pytest.raises(HTTPException):
                await pipeline.collect_upstream("https://example.test", {}, {}, "openai")
        return JSONResponse({"ok": True})

    asyncio.run(dispatch(state, forward(), "codebuddy"))
    assert handler.call_count == 2
    assert traces(state)[0]["send_reasons"] == ["initial", "account_switch"]


def test_raccoon_balance_and_device_checks_excluded(state, monkeypatch):
    from test_raccoon_channel import _setup_forward_env, _make_fake_client, _content_rejected_response
    from buddy_proxy.raccoon.provider import RaccoonProvider

    _setup_forward_env(monkeypatch)
    provider = RaccoonProvider()
    fake = _make_fake_client([_content_rejected_response()])
    monkeypatch.setattr(provider, "_get_client", AsyncMock(return_value=fake))
    monkeypatch.setattr(provider, "_balance_now", lambda tok: 100.0)
    body = {"model": "raccoon/sn-kimi-k3-1-pro", "messages": [{"role": "user", "content": "hi"}]}
    with pytest.raises(HTTPException) as exc:
        asyncio.run(dispatch(state, provider.forward(body, "openai"), "raccoon"))
    assert exc.value.status_code == 400
    assert len(fake.built) == traces(state)[0]["send_count"] == 1


def test_antigravity_shared_transport_excludes_quota_probe(state):
    from buddy_proxy.antigravity.provider import AntigravityProvider

    handler = Mock(side_effect=lambda req: httpx.Response(200, json={}))

    async def forward():
        provider = AntigravityProvider()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for method in ("fetchAvailableModels", "generateContent"):
                await provider._send_with_fallback(client, method, {}, {}, False)
        return JSONResponse({"ok": True})

    asyncio.run(dispatch(state, forward(), "antigravity"))
    assert handler.call_count == 2
    assert traces(state)[0]["send_count"] == 1


def test_ark_endpoint_probe_not_a_retry(state, monkeypatch, tmp_path):
    from test_ark_provider import _provider, _dispatching, _BASE_CFG, _RESPONSES_SSE

    monkeypatch.setenv("BUDDY_PROXY_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("ARK_UPSTREAM_PROTOCOL", raising=False)
    seen = []
    provider = _provider(monkeypatch, _dispatching(seen, responses=httpx.Response(200, text=_RESPONSES_SSE)),
                         config=_BASE_CFG)

    async def run():
        body = {"model": "ds-flash", "stream": True, "messages": []}
        resp = await dispatch(state, provider.forward(body, "openai"), "ark", stream=True)
        _ = [part async for part in resp.body_iterator]

    asyncio.run(run())
    assert len(seen) == 2
    assert traces(state)[0]["send_count"] == 1
