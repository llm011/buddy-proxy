import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from buddy_proxy.codebuddy_provider.observability import _instrument
from buddy_proxy.core import context_guard
from buddy_proxy.raccoon.synthesize import _synthesize_anthropic_stream, _synthesize_openai_stream


@pytest.fixture
def calls(monkeypatch):
    calls = Mock()
    monkeypatch.setattr(context_guard, "observe", calls.observe)
    monkeypatch.setattr(context_guard, "reset_calibration", calls.reset)
    return calls


async def dispatch(calls, response, provider="raccoon", protocol="openai", close=False):
    async def forward():
        if isinstance(response, Exception):
            raise response
        return response

    trace = [{"provider": "skipped"}, {"provider": provider, "model": "m", "protocol": protocol}]
    calls.trace = trace
    stream = isinstance(response, StreamingResponse)
    result = await _instrument(SimpleNamespace(metrics=calls.metrics), forward(), provider_id=provider,
                               model_id="m", protocol=protocol, stream=stream, context_trace=trace)
    if stream:
        calls.observe.assert_not_called()
        async for _ in result.body_iterator:
            if close:
                await result.body_iterator.aclose()
                break
    calls.metrics.record.assert_called_once()
    assert calls.metrics.record.call_args.kwargs["context_trace"] is trace


@pytest.mark.parametrize("protocol,convert", [("openai", _synthesize_openai_stream),
                                              ("anthropic", _synthesize_anthropic_stream)])
def test_raccoon_real_usage_through_synthesized_stream(calls, protocol, convert):
    body = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 123, "prompt_tokens_details": {"cached_tokens": 100},
                      "completion_tokens": 1}}
    asyncio.run(dispatch(calls, StreamingResponse(convert(body, "m")), protocol=protocol))
    calls.observe.assert_called_once_with(calls.trace[-1], 123)
    calls.reset.assert_not_called()


def test_nonstream_cache_inclusive(calls):
    usage = {"input_tokens": 4, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 7}
    asyncio.run(dispatch(calls, JSONResponse({"usage": usage}), "codebuddy", "anthropic"))
    calls.observe.assert_called_once_with(calls.trace[-1], 111)


@pytest.mark.parametrize("provider,body", [
    ("kiro", {"usage": {"prompt_tokens": 80}}),
    ("raccoon", {"usage": {"prompt_tokens": 80, "estimated": True}}),
    ("raccoon", {"usage": {"prompt_tokens": True}}),
    ("raccoon", {"usage": {"prompt_tokens": "bad"}}),
    ("raccoon", {"usage": {"prompt_tokens": 80}, "stop_reason": "max_tokens"}),
    ("raccoon", {"usage": {"prompt_tokens": 80}, "error": {"message": "failed"}}),
    ("raccoon", {"usage": {"completion_tokens": 10}}),
])
def test_untrusted(calls, provider, body):
    asyncio.run(dispatch(calls, JSONResponse(body), provider))
    calls.observe.assert_not_called()
    calls.reset.assert_not_called()


@pytest.mark.parametrize("ending,close,expected", [
    ('data: [DONE]\n\n', False, 1), ('', False, 0), ('data: [DONE]\n\n', True, 0),
    ('data: {"choices":[{"finish_reason":"length"}]}\n\ndata: [DONE]\n\n', False, 0),
    ('data: {"error":{"message":"failed"}}\n\ndata: [DONE]\n\n', False, 0),
])
def test_stream_only_on_completion(calls, ending, close, expected):
    chunks = (['data: {"usage":{"prompt_tokens":77}}\n\ndata: [DONE]\n\n'] if close else
              ['data: {"us', 'age":{"prompt_tokens":77}}\n\n', ending])
    asyncio.run(dispatch(calls, StreamingResponse(iter(chunks)), close=close))
    assert calls.observe.call_count == expected
    assert calls.metrics.record.call_args.kwargs["prompt_tokens"] == 77


@pytest.mark.parametrize("mode", ["http", "json", "stream"])
def test_overflow_resets_only_target(calls, mode):
    error = {"error": {"code": "context_length_exceeded", "message": "bad request"}}
    if mode == "http":
        with pytest.raises(HTTPException):
            asyncio.run(dispatch(calls, HTTPException(400, error)))
    elif mode == "json":
        asyncio.run(dispatch(calls, JSONResponse(error, status_code=400)))
    else:
        asyncio.run(dispatch(calls, StreamingResponse(iter([b"data: " + JSONResponse(error).body + b"\n\n"]))))
    calls.reset.assert_called_once_with(calls.trace[-1])
    calls.observe.assert_not_called()
    assert calls.metrics.record.call_args.kwargs["context_trace"] is calls.trace
