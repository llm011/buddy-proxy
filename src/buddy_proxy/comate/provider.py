"""Comate（文心快码）单账号 SaaS 直连 provider。"""

from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any, AsyncIterator, Sequence

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from ..protocols.anthropic_adapter import (
    chat_completion_to_anthropic_message,
    sse_to_anthropic_stream,
)
from ..protocols.responses_adapter import ResponsesStreamConverter
from ..providers.base import BaseProvider
from . import credentials
from .client import (
    BASE_URL,
    ComateClient,
    ComateError,
    iter_sse,
    raise_for_event,
    user_headers,
)
from .models import resolve_thinking, to_public_model, upstream_id
from .sessions import (
    Continuation,
    SessionEntry,
    SessionStore,
    build_delta,
    chain_hashes,
    extend_hash,
    find_continuation,
    reply_message,
    session_scope,
)
from .translate import (
    NativeCollector,
    XmlToolCallSplitter,
    add_usage,
    build_query,
    build_system_reminder,
    map_native_call,
    normalize_tools,
    normalize_usage,
    system_text,
)

log = logging.getLogger(__name__)
_TIMEOUT = httpx.Timeout(connect=15.0, read=600.0, write=120.0, pool=15.0)
_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def _http_error(exc: ComateError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail={"error": {
        "message": str(exc),
        "type": "authentication_error" if exc.kind == "auth" else
                "rate_limit_error" if exc.kind == "quota" else "api_error",
        "code": exc.code,
    }})


def _chat_completion_to_response(chat: dict[str, Any]) -> dict[str, Any]:
    """通用 responses_adapter 只有流式转换；非流式在此做完整标准映射。"""
    choice = (chat.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    output: list[dict[str, Any]] = []
    text = str(message.get("content") or "")
    if text or not message.get("tool_calls"):
        output.append({"id": f"msg_{uuid.uuid4().hex}", "type": "message", "role": "assistant",
                       "status": "completed", "content": [
                           {"type": "output_text", "text": text, "annotations": []}
                       ]})
    for call in message.get("tool_calls") or []:
        fn = call.get("function") or {}
        output.append({"id": str(call.get("id") or f"fc_{uuid.uuid4().hex}"),
                       "type": "function_call", "call_id": str(call.get("id") or ""),
                       "name": str(fn.get("name") or ""), "arguments": str(fn.get("arguments") or "{}"),
                       "status": "completed"})
    usage = chat.get("usage") or {}
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
    return {
        "id": f"resp_{uuid.uuid4().hex}", "object": "response", "status": "completed",
        "created_at": int(chat.get("created") or time.time()), "model": chat.get("model"),
        "output": output, "parallel_tool_calls": True,
        "usage": ({"input_tokens": usage.get("prompt_tokens", 0),
                   "output_tokens": usage.get("completion_tokens", 0),
                   "total_tokens": usage.get("total_tokens", 0),
                   "input_tokens_details": {"cached_tokens": cached},
                   "output_tokens_details": {"reasoning_tokens": 0}} if usage else None),
    }


class _TurnEvents:
    """带会话坐标的异步事件流；坐标仅含服务端 id，不含 license。"""

    def __init__(self, source: AsyncIterator[dict[str, Any]], conversation_id: str, task_id: str):
        self.source = source
        self.conversation_id = conversation_id
        self.task_id = task_id

    def __aiter__(self) -> "_TurnEvents":
        return self

    async def __anext__(self) -> dict[str, Any]:
        return await self.source.__anext__()

    async def aclose(self) -> None:
        close = getattr(self.source, "aclose", None)
        if close:
            await close()


class _OpenAIStreamResponse:
    """把内存中的 chat SSE 适配给通用 Anthropic 转换器。"""

    def __init__(self, source: AsyncIterator[str]):
        self.source = source

    async def aiter_lines(self) -> AsyncIterator[str]:
        async for frame in self.source:
            for line in frame.splitlines():
                yield line

    async def aclose(self) -> None:
        close = getattr(self.source, "aclose", None)
        if close:
            await close()


class ComateProvider(BaseProvider):
    id = "comate"
    name = "文心快码 (Comate)"

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._catalog: dict[str, dict[str, Any]] = {}
        self._catalog_raw: dict[str, dict[str, Any]] = {}
        self._catalog_loaded_at = 0.0
        self._catalog_ttl = 300.0
        self.sessions = SessionStore()

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(base_url=BASE_URL, timeout=_TIMEOUT)
        return self._client

    def models(self) -> Sequence[dict[str, Any]]:
        # BaseProvider.models 是同步接口，这里绝不联网；forward 前才异步刷新。
        return [dict(value) for value in self._catalog.values()]

    def accepts_model(self, model: str, aliases: bool = True) -> bool:
        # 显式不接受裸名，避免抢走其它 provider 的同名模型。
        return upstream_id(model) != ""

    def ensure_auth(self) -> None:
        if credentials.discover() is None:
            raise HTTPException(status_code=401, detail={"error": {
                "message": credentials.MISSING_CREDENTIAL_HINT,
                "type": "authentication_error",
                "hint": credentials.MISSING_CREDENTIAL_HINT,
            }})

    def health(self) -> dict[str, Any]:
        state = credentials.describe_state()
        return {"id": self.id, "name": self.name, **state,
                "account": state.get("account_id") or "",
                "models": len(self._catalog),
                "models_cached": len(self._catalog)}

    async def refresh_models(self, client: ComateClient | None = None, *, force: bool = False) -> list[dict[str, Any]]:
        if not force and self._catalog and time.monotonic() - self._catalog_loaded_at < self._catalog_ttl:
            return list(self.models())
        if client is None:
            credential = credentials.discover()
            if credential is None:
                raise _http_error(ComateError(credentials.MISSING_CREDENTIAL_HINT, status=401, kind="auth"))
            client = ComateClient(credential.license, await self._get_client())
        try:
            raw = await client.list_models()
        except ComateError:
            # 目录刷新失败保留旧快照；冷启动才诚实为空，不能用错误清空模型页。
            if self._catalog:
                return list(self.models())
            raise
        catalog: dict[str, dict[str, Any]] = {}
        raw_by_id: dict[str, dict[str, Any]] = {}
        for item in raw:
            public = to_public_model(item)
            model_id = item.get("modelId") or item.get("id")
            if public and isinstance(model_id, str):
                catalog[public["id"]] = public
                raw_by_id[model_id] = item
        self._catalog, self._catalog_raw = catalog, raw_by_id
        self._catalog_loaded_at = time.monotonic()
        return list(self.models())

    async def forward(self, body: dict[str, Any], protocol: str,
                      original: dict[str, Any] | None = None) -> StreamingResponse | JSONResponse:
        if protocol not in ("openai", "anthropic", "responses"):
            raise HTTPException(status_code=501, detail={"error": {
                "message": f"Comate 不支持协议 {protocol}", "type": "not_supported_error"}})
        credential = credentials.discover()
        if credential is None:
            self.ensure_auth()
            raise AssertionError("unreachable")
        model = str(body.get("model") or "").strip()
        # 网关会剥掉显式 ``comate/`` 前缀再派发（见 codebuddy_provider.forward），
        # 因此这里要接受两类形态；自动路由仍由 accepts_model() 坚持完整前缀，
        # 不会拿裸名抢走别人的模型。
        model_key = upstream_id(model) or model
        if not model_key:
            raise HTTPException(status_code=400, detail={"error": {
                "message": "Comate 模型为空，或必须使用完整 comate/<modelId> ID。",
                "type": "invalid_request_error"}})
        http = await self._get_client()
        client = ComateClient(credential.license, http)
        try:
            await self.refresh_models(client)
            events, continuation, hashes, convo, tools = await self._prepare_turn(
                client, body, credential.license, model_key,
            )
        except ComateError as exc:
            raise _http_error(exc) from exc
        # /v1/responses 公共层统一先把 body 转成 stream:true 的 chat（为了上游聚合），
        # 非流式答案必须看原始 Responses 请求的 stream；否则这里永远返回 SSE，
        # 非流式 response 对象分支形同虚设。
        stream = bool(original.get("stream")) if protocol == "responses" and isinstance(original, dict) else bool(body.get("stream"))
        response_id = f"chatcmpl-comate-{uuid.uuid4().hex}"
        created = int(time.time())
        if not stream:
            try:
                chat, entry = await self._collect_chat(
                    events, response_id, created, model, continuation, hashes, convo,
                )
            except ComateError as exc:
                raise _http_error(exc) from exc
            if protocol == "anthropic":
                return JSONResponse(chat_completion_to_anthropic_message(chat, original))
            if protocol == "responses":
                return JSONResponse(_chat_completion_to_response(chat))
            return JSONResponse(chat)
        # 先把上游事件生成器拉到首个真实输出：auth/quota/连接错误必须在此刻
        # 转成 HTTPException；若直接交 StreamingResponse，客户端会先收到 200 再看到
        # SSE 内错误，面板上像一次假成功。
        # usage 帧是元数据，不是提交给客户端的真实输出；若它排在 auth/quota 错误前，
        # 拿它当“首事件”会让后面错误被压进 HTTP 200 SSE（假成功）并失去换档机会。
        buffered: list[dict[str, Any]] = []
        first_event: dict[str, Any] | None = None
        try:
            while True:
                event = await events.__anext__()
                if event.get("type") == "usage":
                    buffered.append(event)
                    continue
                first_event = event
                break
        except StopAsyncIteration:
            pass
        except ComateError as exc:
            raise _http_error(exc) from exc

        async def primed() -> AsyncIterator[dict[str, Any]]:
            for event in buffered:
                yield event
            if first_event is not None:
                yield first_event
            async for event in events:
                yield event

        primed_events = _TurnEvents(primed(), events.conversation_id, events.task_id)
        source = self._openai_stream(primed_events, response_id, created, model, body,
                                     continuation, hashes, convo)
        if protocol == "anthropic":
            wrapped = _OpenAIStreamResponse(source)
            return StreamingResponse(sse_to_anthropic_stream(wrapped, model),
                                     media_type="text/event-stream", headers=_SSE_HEADERS)
        if protocol == "responses":
            return StreamingResponse(self._responses_stream(source, model),
                                     media_type="text/event-stream", headers=_SSE_HEADERS)
        return StreamingResponse(source, media_type="text/event-stream", headers=_SSE_HEADERS)

    async def _prepare_turn(self, client: ComateClient, body: dict[str, Any], license_value: str,
                            model_key: str) -> tuple[AsyncIterator[dict[str, Any]], Continuation | None,
                                                   list[str], list[dict[str, Any]], list[dict[str, Any]]]:
        messages = [m for m in body.get("messages") or [] if isinstance(m, dict)]
        convo = [m for m in messages if m.get("role") not in ("system", "developer")]
        tools = [] if body.get("tool_choice") == "none" else normalize_tools(body.get("tools"))
        scope = session_scope(license_value, system_text(messages), tools, model_key)
        hashes = chain_hashes(scope, convo)
        continuation = find_continuation(self.sessions, hashes, convo)
        if continuation:
            delta = build_delta(continuation.delta, continuation.entry.pending_native,
                                continuation.entry.call_names, continuation.entry.carry_results)
            first = {**delta, "systemReminder": "Use only the XML client tools declared at the start; IDE tools are unavailable."}
            conversation_id, task_id = continuation.entry.conversation_id, continuation.entry.task_id
        else:
            conversation_id, task_id = await client.create_session()
            first = {"query": build_query(messages), "toolUseResults": [],
                     "isUserQuery": True, "isFirstQuery": True,
                     "systemReminder": build_system_reminder(messages, tools, body.get("tool_choice"))}
        thinking = resolve_thinking(self._catalog_raw.get(model_key), body)
        events = _TurnEvents(self._run_rounds(client, conversation_id, task_id, first, model_key, tools, thinking),
                             conversation_id, task_id)
        return events, continuation, hashes, convo, tools

    async def _run_rounds(self, client: ComateClient, conversation_id: str, task_id: str,
                          first: dict[str, Any], model_key: str, tools: list[dict[str, Any]],
                          thinking: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        execution = first
        carry_results: list[dict[str, Any]] = []
        caller_call_count = 0
        for _round in range(3):
            body = client.build_execute_body(
                conversation_id=conversation_id, task_id=task_id, query=execution.get("query", ""),
                model_key=model_key, system_reminder=execution.get("systemReminder", ""),
                tool_use_results=execution.get("toolUseResults") or [],
                is_user_query=execution.get("isUserQuery", True),
                is_first_query=execution.get("isFirstQuery", False), thinking=thinking,
            )
            response = await client.start_execute(body)
            splitter = XmlToolCallSplitter(tools)
            native = NativeCollector()
            async for event in iter_sse(response):
                raise_for_event(event)
                content = event.get("content") or {}
                kind = content.get("type")
                detail = content.get("detail") or {}
                if not isinstance(detail, dict):
                    continue
                if kind == "TOKEN_USAGE":
                    usage = detail.get("usage")
                    if isinstance(usage, dict):
                        yield {"type": "usage", "usage": usage}
                    continue
                native.feed(event)
                reasoning = detail.get("reasoningDelta")
                if isinstance(reasoning, str) and reasoning:
                    yield {"type": "reasoning", "text": reasoning}
                delta = detail.get("delta")
                if isinstance(delta, str) and delta:
                    text, calls = splitter.feed(delta)
                    if text:
                        yield {"type": "text", "text": text}
                    for call in calls:
                        caller_call_count += 1
                        yield {"type": "tool_call", **call}
            text, calls = splitter.flush()
            if text:
                yield {"type": "text", "text": text}
            for call in calls:
                caller_call_count += 1
                yield {"type": "tool_call", **call}
            internal: list[dict[str, Any]] = []
            for call in native.result():
                mapped = map_native_call(call, tools)
                if mapped:
                    tool, args = mapped
                    caller_call_count += 1
                    yield {"type": "tool_call", "id": call["id"], "name": tool["name"],
                           "arguments": json.dumps(args or {}, ensure_ascii=False),
                           "native": {"name": call["name"], "params": call.get("params") or {}}}
                else:
                    # 绝不在本机执行未知 IDE 工具；让同一服务端任务收到不可用结果。
                    internal.append({"id": call["id"], "name": call["name"], "success": False,
                                     "params": call.get("params") or {},
                                     "message": f'Tool "{call["name"]}" is unavailable here. Use only the declared XML client tools or answer in text.'})
            if not internal:
                return
            if caller_call_count:
                # 客户端会先回自己的结果；内部结果随那一轮 carry，避免抢跑。
                yield {"type": "carry", "results": internal}
                return
            execution = {"query": "", "toolUseResults": internal,
                         "isUserQuery": False, "isFirstQuery": False, "systemReminder": ""}
        yield {"type": "text", "text": "\n[Comate stopped after repeated unavailable native tool calls.]"}

    @staticmethod
    def _session_entry(conversation_id: str, task_id: str, text: str,
                       calls: list[dict[str, Any]], carry: list[dict[str, Any]]) -> SessionEntry:
        pending = {c["id"]: c["native"] for c in calls if c.get("native")}
        return SessionEntry(conversation_id, task_id, pending_native=pending,
                            call_names={c["id"]: c["name"] for c in calls}, carry_results=list(carry))

    async def _collect_chat(self, events: AsyncIterator[dict[str, Any]], response_id: str,
                            created: int, model: str, continuation: Continuation | None,
                            hashes: list[str], convo: list[dict[str, Any]]) -> tuple[dict[str, Any], SessionEntry]:
        # conversation/task 由 _run_rounds 的执行体闭包持有；在 prepare 时记录到临时属性，
        # 只保存 id，不把 license 放进会话缓存。
        conversation_id, task_id = self._active_session_ids(events)
        text, reasoning = "", ""
        calls: list[dict[str, Any]] = []
        carry: list[dict[str, Any]] = []
        usage: dict[str, Any] | None = None
        async for event in events:
            if event["type"] == "text":
                text += event["text"]
            elif event["type"] == "reasoning":
                reasoning += event["text"]
            elif event["type"] == "tool_call":
                calls.append(event)
            elif event["type"] == "usage":
                usage = add_usage(usage, event["usage"])
            elif event["type"] == "carry":
                carry.extend(event["results"])
        entry = self._session_entry(conversation_id, task_id, text, calls, carry)
        self.sessions.set(extend_hash(hashes[len(convo)], reply_message(text, calls)), entry)
        message: dict[str, Any] = {"role": "assistant", "content": text or (None if calls else "")}
        if reasoning:
            message["reasoning_content"] = reasoning
        if calls:
            message["tool_calls"] = [{"id": c["id"], "type": "function", "function": {
                "name": c["name"], "arguments": c["arguments"]}} for c in calls]
        return {"id": response_id, "object": "chat.completion", "created": created, "model": model,
                "choices": [{"index": 0, "message": message,
                             "finish_reason": "tool_calls" if calls else "stop"}],
                "usage": normalize_usage(usage)}, entry

    @staticmethod
    def _active_session_ids(events: AsyncIterator[dict[str, Any]]) -> tuple[str, str]:
        return getattr(events, "conversation_id", ""), getattr(events, "task_id", "")

    async def _openai_stream(self, events: AsyncIterator[dict[str, Any]], response_id: str,
                             created: int, model: str, body: dict[str, Any],
                             continuation: Continuation | None, hashes: list[str],
                             convo: list[dict[str, Any]]) -> AsyncIterator[str]:
        def encode(payload: dict[str, Any]) -> str:
            return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

        def chunk(delta: dict[str, Any], finish: str | None = None) -> str:
            return encode({"id": response_id, "object": "chat.completion.chunk", "created": created,
                           "model": model, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})

        sent_role = False
        text = ""
        calls: list[dict[str, Any]] = []
        carry: list[dict[str, Any]] = []
        usage: dict[str, Any] | None = None
        conversation_id, task_id = self._active_session_ids(events)
        try:
            async for event in events:
                if not sent_role:
                    yield chunk({"role": "assistant", "content": ""})
                    sent_role = True
                if event["type"] == "text":
                    text += event["text"]
                    yield chunk({"content": event["text"]})
                elif event["type"] == "reasoning":
                    yield chunk({"reasoning_content": event["text"]})
                elif event["type"] == "tool_call":
                    calls.append(event)
                    yield chunk({"tool_calls": [{"index": len(calls) - 1, "id": event["id"],
                                                 "type": "function", "function": {
                                                     "name": event["name"], "arguments": event["arguments"]}}]})
                elif event["type"] == "usage":
                    usage = add_usage(usage, event["usage"])
                elif event["type"] == "carry":
                    carry.extend(event["results"])
            if not sent_role:
                yield chunk({"role": "assistant", "content": ""})
            yield chunk({}, "tool_calls" if calls else "stop")
            if (body.get("stream_options") or {}).get("include_usage"):
                yield encode({"id": response_id, "object": "chat.completion.chunk", "created": created,
                              "model": model, "choices": [], "usage": normalize_usage(usage)})
            entry = self._session_entry(conversation_id, task_id, text, calls, carry)
            self.sessions.set(extend_hash(hashes[len(convo)], reply_message(text, calls)), entry)
            yield "data: [DONE]\n\n"
        except ComateError as exc:
            yield encode({"error": {"message": str(exc), "code": exc.status,
                                    "type": "authentication_error" if exc.kind == "auth" else
                                            "rate_limit_error" if exc.kind == "quota" else "api_error"}})
            yield "data: [DONE]\n\n"
        except (httpx.HTTPError, OSError):
            log.warning("comate stream transport failed")
            yield encode({"error": {"message": "Comate 流式连接中断，请重试。", "code": 502,
                                    "type": "api_error"}})
            yield "data: [DONE]\n\n"
        finally:
            close = getattr(events, "aclose", None)
            if close:
                await close()

    async def _responses_stream(self, source: AsyncIterator[str], model: str) -> AsyncIterator[str]:
        converter = ResponsesStreamConverter(model)
        try:
            async for frame in source:
                for line in frame.splitlines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        continue
                    try:
                        payload = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if payload.get("error"):
                        error = payload["error"]
                        yield "event: response.failed\ndata: " + json.dumps({
                            "type": "response.failed", "response": {"status": "failed", "error": error}},
                            ensure_ascii=False) + "\n\n"
                        return
                    for name, event in converter.feed_chunk(payload):
                        yield f"event: {name}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
            for name, event in converter.finish():
                yield f"event: {name}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
        finally:
            close = getattr(source, "aclose", None)
            if close:
                await close()

    def quota(self) -> dict[str, Any] | None:
        credential = credentials.discover()
        if credential is None:
            return {"query_failed": True, "message": credentials.MISSING_CREDENTIAL_HINT}
        try:
            # params 让 httpx 正确编码 license；日志只记状态码，不记录 URL query。
            with httpx.Client(base_url=BASE_URL, timeout=15.0) as http:
                response = http.get("/api/openapi/v3/agent/daily_cost",
                                    params={"username": credential.license},
                                    headers=user_headers(credential.license))
            if response.status_code >= 400:
                return {"query_failed": True, "http_status": response.status_code,
                        "message": "Comate 日用量查询失败。"}
            payload = response.json()
            data = payload.get("data") if isinstance(payload, dict) else None
        except (httpx.HTTPError, ValueError, OSError):
            return {"query_failed": True, "message": "Comate 日用量查询失败，请稍后重试。"}
        if not isinstance(data, dict):
            return {"query_failed": True, "message": "Comate 未返回日用量数据（data=null）。"}
        value = next((data[k] for k in ("cost", "dailyCost", "totalCost", "used", "usedPoints")
                      if isinstance(data.get(k), (int, float)) and not isinstance(data.get(k), bool)), None)
        if value is None:
            return {"query_failed": True, "message": "Comate 日用量响应没有可识别的数值字段。"}
        return {"items": [{"label": "今日消耗", "used": value, "total": None,
                           "remaining": None, "percent": None, "unit": "credit"}], "level": "Comate"}
