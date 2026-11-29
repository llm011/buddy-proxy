"""通用转发包装器的会话成功提交（完全离线，复用 UI 测试的隔离 state）。"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse, Response, StreamingResponse

from buddy_proxy.codebuddy_provider import observability as obs
from buddy_proxy.core import load_balance as lb
from buddy_proxy.core.metrics import ACCOUNT_META
from test_ui_admin import _make_state


PROVIDER = "fakeprov"
MODEL = "fake-model"
ACCOUNTS = [SimpleNamespace(id="a1"), SimpleNamespace(id="a2")]
CHUNK = b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'


@pytest.fixture(autouse=True)
def _session_isolation(monkeypatch):
    success_hook = Mock(wraps=lb.record_session_success)
    monkeypatch.setattr(obs, "record_session_success", success_hook)
    lb.clear_sessions()
    account_token = ACCOUNT_META.set(None)
    session_token = lb.set_session_key("")
    yield
    lb.reset_session_key(session_token)
    ACCOUNT_META.reset(account_token)
    lb.clear_sessions()


@pytest.fixture(params=[False, True], ids=["metrics-none", "metrics-on"])
def state(request, tmp_path):
    state = _make_state({}, tmp_path)
    state.session_rotation = {PROVIDER}
    if not request.param:
        state.metrics = None
    return state


def _select(state, account="a2"):
    holder = ACCOUNT_META.get()
    assert isinstance(holder, dict), "session selection must work without metrics"
    lb.reorder(state, PROVIDER, ACCOUNTS, model=MODEL)
    holder["account"] = account
    return holder


def _assert_no_success_promotion():
    obs.record_session_success.assert_not_called()
    # core 为并发首轮保留 provisional 首选，失败不得将其提升为 final a2。
    assert all(account == "a1" for account, _ in lb.session_router()._bindings.values())


def _preferred(state, sid="s1"):
    token = lb.set_session_key(sid)
    try:
        return lb.reorder(state, PROVIDER, ACCOUNTS, model=MODEL)[0].id
    finally:
        lb.reset_session_key(token)


async def _wrap(state, forward, *, stream=False):
    return await obs._instrument(
        state, forward(), provider_id=PROVIDER, model_id=MODEL,
        protocol="openai", stream=stream,
    )


def test_nonstream_success_binds_final_failover_account(state):
    async def forward():
        _select(state)
        return JSONResponse({"choices": [{"message": {"content": "ok"}}]})

    lb.set_session_key("s1")
    response = asyncio.run(_wrap(state, forward))
    assert response.status_code == 200
    assert _preferred(state) == "a2"
    obs.record_session_success.assert_called_once()


@pytest.mark.parametrize("rotation,sid", [(False, "s1"), (True, "")])
def test_disabled_or_no_sid_does_not_bind(state, rotation, sid):
    state.session_rotation = {PROVIDER} if rotation else set()

    async def forward():
        _select(state)
        return JSONResponse({"ok": True})

    lb.set_session_key(sid)
    asyncio.run(_wrap(state, forward))
    _assert_no_success_promotion()


@pytest.mark.parametrize("response", [
    JSONResponse({"error": {"message": "failed"}}, status_code=503),
    JSONResponse({"error": {"message": "failed"}}),
    JSONResponse({"error": {}}),
    JSONResponse({"type": "error", "message": "failed"}),
    JSONResponse({}),
    JSONResponse(None),
    JSONResponse([]),
    Response(b"", status_code=204),
    Response(b"not json", status_code=200),
    JSONResponse({"ok": True}, status_code=302),
])
def test_failed_or_empty_nonstream_response_does_not_bind(state, response):
    async def forward():
        _select(state)
        return response

    lb.set_session_key("s1")
    assert asyncio.run(_wrap(state, forward)) is response
    _assert_no_success_promotion()


@pytest.mark.parametrize("exc", [
    HTTPException(503, "failed"), RuntimeError("failed"), asyncio.CancelledError(),
])
def test_failed_or_cancelled_forward_does_not_bind(state, exc):
    async def forward():
        _select(state)
        raise exc

    lb.set_session_key("s1")
    with pytest.raises(type(exc)):
        asyncio.run(_wrap(state, forward))
    _assert_no_success_promotion()


def test_stream_success_uses_captured_holder_after_session_reset(state):
    holders = []

    async def forward():
        holder = _select(state, account="a1")
        holders.append(holder)

        async def chunks():
            # routes 已归还 SESSION_KEY；provider 可以稍后才确认最终账号。
            assert lb.current_session_key() == ""
            holder["account"] = "a2"
            yield CHUNK
            yield b"data: [DONE]\n\n"

        return StreamingResponse(chunks(), media_type="text/event-stream")

    async def run():
        token = lb.set_session_key("s1")
        response = await _wrap(state, forward, stream=True)
        lb.reset_session_key(token)
        ACCOUNT_META.set({"account": "unrelated"})
        _assert_no_success_promotion()
        result = [chunk async for chunk in response.body_iterator]
        return result

    assert asyncio.run(run()) == [CHUNK, b"data: [DONE]\n\n"]
    assert holders[0]["account"] == "a2"
    assert _preferred(state) == "a2"


@pytest.mark.parametrize("chunks,status", [
    ([b'data: {"error":{"message":"failed"}}\n\n'], 200),
    ([b'event: error\ndata: {"type":"error","message":"failed"}\n\n'], 200),
    ([b'data: {"err', b'or":{"message":"failed"}}\n\n'], 200),
    ([CHUNK], 503),
    ([], 200),
    ([CHUNK], 200),
    ([b": heartbeat\n\n"], 200),
    ([b"data: [DONE]\n\n"], 200),
    ([b": heartbeat\n\n", b"data: [DONE]\n\n"], 200),
    ([b'data: {"choices":[{"finish_reason":"stop"}]}\n\n'], 200),
    ([b'data: {"type":"response.failed"}\n\n', b"data: [DONE]\n\n"], 200),
    ([b'data: {"type":"response.incomplete"}\n\n', b"data: [DONE]\n\n"], 200),
])
def test_failed_or_empty_stream_does_not_bind(state, chunks, status):
    async def forward():
        _select(state)

        async def inner():
            for chunk in chunks:
                yield chunk

        return StreamingResponse(inner(), status_code=status)

    async def run():
        response = await _wrap(state, forward, stream=True)
        return [chunk async for chunk in response.body_iterator]

    lb.set_session_key("s1")
    assert asyncio.run(run()) == chunks
    _assert_no_success_promotion()


@pytest.mark.parametrize("exc", [RuntimeError("failed"), asyncio.CancelledError()])
def test_stream_exception_or_cancellation_does_not_bind(state, exc):
    async def forward():
        _select(state)

        async def inner():
            yield CHUNK
            raise exc

        return StreamingResponse(inner())

    async def run():
        response = await _wrap(state, forward, stream=True)
        return [chunk async for chunk in response.body_iterator]

    lb.set_session_key("s1")
    with pytest.raises(type(exc)):
        asyncio.run(run())
    _assert_no_success_promotion()


def test_partial_stream_close_does_not_bind(state):
    async def forward():
        _select(state)

        async def inner():
            yield CHUNK
            yield b"data: [DONE]\n\n"

        return StreamingResponse(inner())

    async def run():
        response = await _wrap(state, forward, stream=True)
        assert await anext(response.body_iterator) == CHUNK
        await response.body_iterator.aclose()

    lb.set_session_key("s1")
    asyncio.run(run())
    _assert_no_success_promotion()


@pytest.mark.parametrize("output", [
    CHUNK,
    b'data: {"choices":[{"delta":{"reasoning_content":"think"}}]}\n\n',
    b'data: {"choices":[{"delta":{"tool_calls":[{"id":"call-1"}]}}]}\n\n',
    b'data: {"type":"content_block_delta","delta":{"type":"thinking_delta","thinking":"think"}}\n\n',
    b'data: {"type":"content_block_start","content_block":{"type":"tool_use","id":"tool-1"}}\n\n',
    b'data: {"type":"response.function_call_arguments.delta","delta":"{}"}\n\n',
])
@pytest.mark.parametrize("terminal", [
    b"data: [DONE]\n\n",
    b'data: {"choices":[{"finish_reason":"stop"}]}\n\n',
    b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
    b'data: {"type":"response.completed"}\n\n',
])
def test_stream_protocol_terminals_bind(state, terminal, output):
    async def forward():
        _select(state)

        async def inner():
            yield output
            # 终止标记跨网络 chunk 边界仍然有效。
            yield terminal[:8]
            yield terminal[8:]

        return StreamingResponse(inner())

    async def run():
        response = await _wrap(state, forward, stream=True)
        return [chunk async for chunk in response.body_iterator]

    lb.set_session_key("s1")
    assert asyncio.run(run()) == [output, terminal[:8], terminal[8:]]
    obs.record_session_success.assert_called_once()
    assert _preferred(state) == "a2"


@pytest.mark.parametrize("failure", ["flag", "disabled"])
def test_explicit_provider_failure_or_inflight_disabled_does_not_bind(state, failure):
    async def forward():
        holder = _select(state)

        async def inner():
            if failure == "flag":
                holder["_session_success"] = False
            else:
                state.session_rotation.clear()
            yield CHUNK
            yield b"data: [DONE]\n\n"

        return StreamingResponse(inner())

    async def run():
        response = await _wrap(state, forward, stream=True)
        return [chunk async for chunk in response.body_iterator]

    lb.set_session_key("s1")
    asyncio.run(run())
    _assert_no_success_promotion()


def test_success_commits_selection_model_not_observer_alias(state):
    async def forward():
        holder = ACCOUNT_META.get()
        lb.reorder(state, PROVIDER, ACCOUNTS, model="upstream-model")
        holder["account"] = "a2"
        return JSONResponse({"ok": True})

    lb.set_session_key("s1")
    asyncio.run(_wrap(state, forward))
    assert lb.reorder(state, PROVIDER, ACCOUNTS, model="upstream-model")[0].id == "a2"
    assert all(key[1] == "upstream-model" for key in lb.session_router()._bindings)


def test_metrics_none_does_not_run_usage_or_credit_side_effects(tmp_path, monkeypatch):
    state = _make_state({}, tmp_path)
    state.metrics = None
    state.session_rotation = {PROVIDER}

    def unexpected(*args, **kwargs):
        pytest.fail("metrics-none must not collect usage, estimate credit, or store baselines")

    monkeypatch.setattr(obs, "normalize_usage", unexpected)
    monkeypatch.setattr(obs, "_credit_or_estimate", unexpected)
    monkeypatch.setattr(obs, "_remember_baseline", unexpected)
    monkeypatch.setattr(obs, "SSEUsageExtractor", unexpected)

    async def nonstream():
        _select(state)
        return JSONResponse({"ok": True, "usage": {"prompt_tokens": 10}})

    async def stream():
        _select(state)

        async def inner():
            yield CHUNK
            yield b"data: [DONE]\n\n"

        return StreamingResponse(inner())

    async def run():
        await _wrap(state, nonstream)
        response = await _wrap(state, stream, stream=True)
        assert [chunk async for chunk in response.body_iterator] == [CHUNK, b"data: [DONE]\n\n"]

    lb.set_session_key("s1")
    asyncio.run(run())
    assert _preferred(state) == "a2"
