"""JoyCode 本地 Responses API 的三协议 Provider。"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Sequence

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from buddy_proxy.core.send_trace import note_send
from ..codex.projection import (
    ResponsesToChatStream,
    aiter_sse_events,
    chat_to_responses_request,
    is_error_event,
    responses_to_chat_completion,
)
from ..codex.sse import iter_sse_lines
from ..core.errors import describe_exception
from ..providers.base import BaseProvider
from . import client as account_client
from . import discovery

log = logging.getLogger(__name__)

_TIMEOUT = httpx.Timeout(connect=10.0, read=300.0, write=60.0, pool=10.0)
_SSE_HEADERS = {"Cache-Control": "no-cache", "Connection": "close"}
_FALLBACK_MODELS = (
    ("GLM-5.3-agent", "GLM-5.3", False),
    ("Kimi-K3.1-agent", "Kimi-K3.1-Pro-Highspeed", True),
    ("DeepSeek-V4.1-Flash-1017-agent", "DeepSeek-V4.1-Flash-1017", True),
    ("Qwen-3.8-Max-agent", "Qwen 3.8-Max", True),
    ("MiniMax-M3-agent", "MiniMax-M3", False),
)


def _request_headers(endpoint: discovery.JoyCodeEndpoint) -> dict[str, str]:
    # 缺 sidecar 的 experimental_bearer_token 时，远端会用 AI_GRAY_ACCESS_DENIED
    # 拒绝请求；这与账号是否有模型灰度权限无关。
    return {
        "Accept": "text/event-stream",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {endpoint.bearer_token}",
        "OpenAI-Beta": "responses=experimental",
        "originator": "codex_cli_rs",
        "User-Agent": "codex_cli_rs/0.0.0",
    }


def _model_entry(model_id: str, name: str, reasoning: bool, *, image: bool = False,
                 context_window: int = 200000) -> dict[str, Any]:
    return {
        "id": f"joycode/{model_id}",
        "object": "model",
        "created": 0,
        "owned_by": "joycode",
        "name": name,
        "description": f"{name}（JoyCode 本地代理）",
        "reasoning": reasoning,
        "tool_call": True,
        "max_input": context_window,
        "max_output": 32768,
        "input_modalities": ["text", "image"] if image else ["text"],
    }


class JoyCodeProvider(BaseProvider):
    id = "joycode"
    name = "JoyCode (本地代理)"
    supports_checkin = True

    def __init__(self) -> None:
        self._models = [_model_entry(*spec) for spec in _FALLBACK_MODELS]
        self._client: httpx.AsyncClient | None = None
        self._catalog_error = ""

    def models(self) -> Sequence[dict[str, Any]]:
        return [dict(model) for model in self._models]

    def accepts_model(self, model: str, aliases: bool = True) -> bool:
        del aliases
        wanted = model.strip().removeprefix("joycode/")
        return any(str(item["id"]).removeprefix("joycode/") == wanted for item in self._models)

    def ensure_auth(self) -> None:
        try:
            account_client.load_auth()
        except account_client.JoyCodeAuthError as exc:
            raise HTTPException(status_code=401, detail={"error": {
                "message": str(exc), "type": "authentication_error",
            }}) from exc
        if discovery.discover() is None:
            state = discovery.describe_state()
            raise HTTPException(status_code=503, detail={"error": {
                "message": state["hint"], "type": "upstream_unavailable",
            }})

    async def refresh_models(self, force: bool = False) -> list[dict[str, Any]]:
        del force
        endpoint = self._endpoint()
        try:
            client = await self._get_client()
            response = await client.get(endpoint.models_url, timeout=10.0)
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            self._catalog_error = describe_exception(exc)
            raise RuntimeError(f"JoyCode 模型目录拉取失败: {self._catalog_error}") from exc
        entries = []
        for item in payload.get("models") or payload.get("data") or []:
            if not isinstance(item, dict) or not item.get("supported_in_api", True):
                continue
            model_id = str(item.get("slug") or item.get("id") or "")
            if not model_id or item.get("visibility", "list") != "list":
                continue
            modalities = item.get("input_modalities") or ["text"]
            entries.append(_model_entry(
                model_id,
                str(item.get("display_name") or model_id),
                bool(item.get("supported_reasoning_levels")),
                image="image" in modalities,
                context_window=int(item.get("context_window") or 200000),
            ))
        if not entries:
            raise RuntimeError("JoyCode 模型目录为空，保留旧目录")
        entries.sort(key=lambda item: str(item["id"]))
        self._models = entries
        self._catalog_error = ""
        return self.models()

    async def forward(self, body: dict[str, Any], protocol: str,
                      original: dict[str, Any] | None = None) -> StreamingResponse | JSONResponse:
        endpoint = self._endpoint()
        public_model = str(body.get("model") or "")
        model = public_model.removeprefix("joycode/")
        stream = bool(body.get("stream", False))
        # 本地适配器要求官方 Codex 的流式 Responses 形态；stream=false 会空流。
        upstream_body = chat_to_responses_request(body, model=model, stream=True)
        upstream_body["store"] = False
        try:
            http_client = await self._get_client()
            request = http_client.build_request(
                "POST", endpoint.responses_url, json=upstream_body,
                headers=_request_headers(endpoint),
            )
            note_send()
            response = await http_client.send(request, stream=True)
        except httpx.TimeoutException as exc:
            raise HTTPException(status_code=504, detail={"error": {
                "message": "JoyCode 本地上游超时", "type": "timeout",
            }}) from exc
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail={"error": {
                "message": f"JoyCode 本地上游错误: {describe_exception(exc)}", "type": "bad_gateway",
            }}) from exc
        if response.status_code >= 400:
            await response.aread()
            try:
                return _http_error(response)
            finally:
                await response.aclose()
        gate = await _gate_first_event(response)
        if gate.error:
            await response.aclose()
            return JSONResponse(status_code=gate.status_code, content={"error": {
                "message": gate.error, "type": "permission_error" if gate.status_code == 403 else "upstream_error",
                "code": gate.error_code,
            }})
        if gate.eof:
            await response.aclose()
            raise HTTPException(status_code=502, detail={"error": {
                "message": "JoyCode 上游在首个语义事件前断流", "type": "bad_gateway",
            }})
        replay = _ReplayStream(response, gate.buffered, gate.lines)
        if stream:
            if protocol == "responses":
                output = _pass_through(replay)
            elif protocol == "anthropic":
                output = _to_anthropic_stream(replay, model)
            else:
                output = _to_chat_stream(replay, model)
            return StreamingResponse(output, media_type="text/event-stream", headers=_SSE_HEADERS)
        try:
            payload = await asyncio.wait_for(_collect_response(replay), timeout=600.0)
        except asyncio.TimeoutError as exc:
            raise HTTPException(status_code=504, detail={"error": {
                "message": "JoyCode 非流式聚合超时", "type": "timeout",
            }}) from exc
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail={"error": {
                "message": f"JoyCode 响应流中断: {describe_exception(exc)}", "type": "bad_gateway",
            }}) from exc
        finally:
            await response.aclose()
        if payload is None:
            raise HTTPException(status_code=502, detail={"error": {
                "message": "JoyCode 上游没有返回最终 response 对象", "type": "bad_gateway",
            }})
        if payload.get("status") == "failed":
            error = payload.get("error") or {}
            return _band_error(error)
        if protocol == "responses":
            return JSONResponse(content=payload)
        chat = responses_to_chat_completion(payload, model=model)
        if protocol == "anthropic":
            from ..protocols.anthropic_adapter import chat_completion_to_anthropic_message
            chat = chat_completion_to_anthropic_message(chat, original)
        return JSONResponse(content=chat)

    def health(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.name, **discovery.describe_state(),
            "models": len(self._models), "catalog_error": self._catalog_error,
        }

    def quota(self) -> dict[str, Any]:
        return account_client.quota()

    def checkin_status(self) -> dict[str, Any]:
        return account_client.checkin_status()

    def checkin_claim(self) -> dict[str, Any]:
        return account_client.checkin_claim()

    def _endpoint(self) -> discovery.JoyCodeEndpoint:
        endpoint = discovery.discover()
        if endpoint is None:
            raise HTTPException(status_code=503, detail={"error": {
                "message": discovery.describe_state()["hint"], "type": "upstream_unavailable",
            }})
        return endpoint

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=_TIMEOUT)
        return self._client


@dataclass
class _Gate:
    buffered: list[str] = field(default_factory=list)
    lines: AsyncIterator[str] | None = None
    error: str = ""
    error_code: str = ""
    status_code: int = 502
    eof: bool = False


async def _gate_first_event(response: httpx.Response) -> _Gate:
    buffered: list[str] = []
    event_name = ""
    lines = iter_sse_lines(response)
    try:
        async for line in lines:
            buffered.append(line)
            stripped = line.strip()
            if not stripped:
                event_name = ""
                continue
            if stripped.startswith("event:"):
                event_name = stripped[6:].strip()
                continue
            if not stripped.startswith("data:"):
                continue
            data = stripped[5:].strip()
            if not data:
                continue
            if data == "[DONE]":
                return _Gate(buffered=buffered, lines=lines, eof=True)
            try:
                payload = json.loads(data)
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                continue
            name = event_name or str(payload.get("type") or "")
            _, message = is_error_event(name, payload)
            if message:
                error = payload.get("response", {}).get("error") or payload.get("error") or payload
                if not isinstance(error, dict):
                    error = {}
                code = str(error.get("code") or payload.get("code") or "")
                status = 403 if any(token in code.upper() for token in ("ACCESS_DENIED", "FORBIDDEN", "PERMISSION")) else 502
                return _Gate(lines=lines, error=message, error_code=code, status_code=status)
            return _Gate(buffered=buffered, lines=lines)
    except httpx.TimeoutException:
        return _Gate(lines=lines, error="JoyCode 首事件读取超时", status_code=504)
    except (httpx.HTTPError, RuntimeError):
        return _Gate(lines=lines, eof=True)
    return _Gate(lines=lines, eof=True)


class _ReplayStream:
    def __init__(self, response: httpx.Response, buffered: list[str],
                 lines: AsyncIterator[str]) -> None:
        self.response = response
        self.buffered = buffered
        self.lines = lines

    async def aiter_lines(self) -> AsyncIterator[str]:
        for line in self.buffered:
            yield line
        async for line in self.lines:
            yield line

    async def aclose(self) -> None:
        await self.response.aclose()


async def _pass_through(replay: _ReplayStream) -> AsyncIterator[bytes]:
    try:
        async for line in replay.aiter_lines():
            yield f"{line}\n".encode()
    finally:
        await replay.aclose()


async def _to_chat_stream(replay: _ReplayStream, model: str) -> AsyncIterator[bytes]:
    converter = ResponsesToChatStream(model)
    try:
        async for name, payload in aiter_sse_events(replay.aiter_lines()):
            for chunk in converter.feed(name, payload):
                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode()
        for chunk in converter.finish():
            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode()
    finally:
        yield b"data: [DONE]\n\n"
        await replay.aclose()


async def _to_anthropic_stream(replay: _ReplayStream, model: str) -> AsyncIterator[str]:
    from ..protocols.anthropic_adapter import AnthropicStreamConverter
    anthropic = AnthropicStreamConverter(model)
    responses = ResponsesToChatStream(model)

    def emit(name: str, payload: dict[str, Any]) -> str:
        return f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

    try:
        async for name, payload in aiter_sse_events(replay.aiter_lines()):
            for chunk in responses.feed(name, payload):
                for event_name, event_payload in anthropic.feed_chunk(chunk):
                    yield emit(event_name, event_payload)
        for chunk in responses.finish():
            for event_name, event_payload in anthropic.feed_chunk(chunk):
                yield emit(event_name, event_payload)
        for event_name, event_payload in anthropic.finish():
            yield emit(event_name, event_payload)
    finally:
        await replay.aclose()


async def _collect_response(replay: _ReplayStream) -> dict[str, Any] | None:
    final = None
    async for name, payload in aiter_sse_events(replay.aiter_lines()):
        if name in ("response.completed", "response.incomplete", "response.failed"):
            response = payload.get("response")
            if isinstance(response, dict):
                final = response
    return final


def _band_error(error: dict[str, Any]) -> JSONResponse:
    code = str(error.get("code") or "")
    status = 403 if any(token in code.upper() for token in ("ACCESS_DENIED", "FORBIDDEN", "PERMISSION")) else 502
    return JSONResponse(status_code=status, content={"error": {
        "message": str(error.get("message") or "JoyCode 请求失败"),
        "type": "permission_error" if status == 403 else "upstream_error", "code": code,
    }})


def _http_error(response: httpx.Response) -> JSONResponse:
    try:
        payload = response.json()
    except ValueError:
        payload = {"error": {"message": response.text[:500], "type": "upstream_error"}}
    return JSONResponse(status_code=response.status_code, content=payload)
