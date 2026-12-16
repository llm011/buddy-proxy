"""Comate（文心快码）多账号 SaaS 直连 provider。"""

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
from . import billing, credentials, failover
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


def _account_status(credential: credentials.ComateCredential, index: int,
                    state: str, note: str) -> dict[str, Any]:
    """一个账号的**可用性**条目（与额度是两件事，见 :meth:`ComateProvider.quota`）。

    ``state`` 只描述「这个号现在能不能用」：``ok`` 上游认这份 License、``rejected``
    上游明确拒绝、``unknown`` 网络或响应异常导致没法判断。转发撞过 401/429 的账号
    另外在 failover 里挂着冷却，冷却是内存态、会自己到期，所以这里**不**把它并进
    state——面板按 ``/ui/api/comate/account`` 的 ``cooling`` 画冷却徽标，两边各管
    一段，不会因为额度快照缓存 5 分钟就把「已恢复可用」显示成「还在冷却」。

    ``note`` 只在有话要说时给（例如「上游不提供日用量」），前端直接显示。
    不带 percent/remaining：说明条不参与负载均衡权重与余额告警。
    """
    entry: dict[str, Any] = {
        "index": index,
        "account_id": credential.account_id,
        "state": state,
    }
    if note:
        entry["note"] = note
    return entry


def _daily_cost_state(payload: Any) -> tuple[str, str]:
    """daily_cost 的 **HTTP 200** 响应体 → (可用性, 给用户看的原因)。

    上游把「没授权」也塞在 200 的信封里（billing 模块记录过 ``{"status":
    "UNAUTHORIZED", "data": null}``），只看状态码会把被拒的 License 报成 ``ok``，
    面板于是给一个用不了的号挂绿标。口径与 ``client._unwrap`` 保持一致：字符串
    ``status`` 非 ``OK``、数值 ``code`` 非 2xx、``success`` 为 false 都算拒绝。

    响应体根本不是 JSON 对象时**不能**说 ``ok``——我们什么都没确认，返回
    ``unknown``，让面板如实显示「状态未知」。
    """
    if not isinstance(payload, dict):
        return "unknown", "上游返回了非预期响应"
    status = payload.get("status")
    if isinstance(status, str) and status.strip() and status.strip().upper() != "OK":
        label = status.strip()
        # 只有「没授权」是用户能动手修的（去重登 / 换号）；其余非 OK 状态
        # （限流、服务忙）过一会儿自己会好，标成「不可用」会让人以为号坏了
        # 去删号重登。区分开：UNAUTHORIZED / FORBIDDEN 才算 rejected。
        if label.upper() in ("UNAUTHORIZED", "FORBIDDEN"):
            return "rejected", f"上游拒绝（{label}）"
        return "unknown", f"上游异常（{label}）"
    code = payload.get("code")
    if (isinstance(code, (int, float)) and not isinstance(code, bool)
            and not 200 <= code < 300):
        return ("rejected", f"上游拒绝（code {code:g}）") if code in (401, 403) \
            else ("unknown", f"上游异常（code {code:g}）")
    if payload.get("success") is False:
        return "unknown", "上游异常（success=false）"
    return "ok", ""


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

    def __init__(self, source: AsyncIterator[dict[str, Any]], conversation_id: str, task_id: str,
                 account_id: str = ""):
        self.source = source
        self.conversation_id = conversation_id
        self.task_id = task_id
        self.account_id = account_id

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
        # 目录授权和 thinking 配置都属于账号；只在选号成功后操作当前账号的快照。
        self._catalogs: dict[str, tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], float]] = {}
        # 兼容诊断/旧测试的“主账号快照”，绝不在请求间作为当前账号传递。
        self._catalog: dict[str, dict[str, Any]] = {}
        self._catalog_raw: dict[str, dict[str, Any]] = {}
        self._catalog_loaded_at = 0.0
        self._catalog_ttl = 300.0
        self._deleted_accounts: set[str] = set()
        self.sessions = SessionStore()
        self._session_scopes: dict[str, set[str]] = {}

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(base_url=BASE_URL, timeout=_TIMEOUT)
        return self._client

    def models(self) -> Sequence[dict[str, Any]]:
        # BaseProvider.models 是同步接口，这里绝不联网；forward 前才异步刷新。
        # 展示时合并所有账号快照，thinking 参数仍从当前选中账号的 raw 目录读取。
        merged = {key: value for _models, _raw, _at in self._catalogs.values() for key, value in _models.items()}
        if not merged:
            merged = self._catalog
        return [dict(value) for value in merged.values()]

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
                "models": len(self.models()),
                "models_cached": len(self.models()),
                "account_status": failover.accounts_status()}

    def _select_catalog(self, account_id: str) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], float]:
        return self._catalogs.get(account_id, ({}, {}, 0.0))

    def quota_epoch(self) -> str:
        return ",".join(f"{a.id}:{a.priority}" for a in credentials.list_accounts())

    def clear_quota_cache(self) -> None:
        """网页 Cookie 变更后作废 billing 缓存（余额/流水都跟着它变）。"""
        billing.reset_cache()

    def clear_account(self, account_id: str = "") -> None:
        if account_id:
            self._deleted_accounts.add(account_id)
            self._catalogs.pop(account_id, None)
            for scope in self._session_scopes.pop(account_id, set()):
                self.sessions.clear(scope)
        else:
            self._catalogs.clear()
            self._session_scopes.clear()
        self._catalog, self._catalog_raw, self._catalog_loaded_at = {}, {}, 0.0
        if not account_id:
            self._deleted_accounts.clear()
        if account_id:
            failover.clear_cooldown(account_id)

    async def refresh_models(self, client: ComateClient | None = None, *, force: bool = False) -> list[dict[str, Any]]:
        if client is None:
            credential = credentials.discover()
            if credential is None:
                raise _http_error(ComateError(credentials.MISSING_CREDENTIAL_HINT, status=401, kind="auth"))
            client = ComateClient(credential.license, await self._get_client())
        account_id = client.account_id
        catalog, raw_by_id, loaded_at = self._select_catalog(account_id)
        if not force and catalog and time.monotonic() - loaded_at < self._catalog_ttl:
            return list(catalog.values())
        try:
            raw = await client.list_models()
        except ComateError:
            if catalog:
                return list(catalog.values())
            raise
        catalog, raw_by_id = {}, {}
        for item in raw:
            public = to_public_model(item)
            model_id = item.get("modelId") or item.get("id")
            if public and isinstance(model_id, str):
                catalog[public["id"]] = public
                raw_by_id[model_id] = item
        # 删除账号时在途 refresh 的 late write 不能把已删除目录重新放回缓存。
        if account_id not in self._deleted_accounts:
            self._catalogs[account_id] = (catalog, raw_by_id, time.monotonic())
            self._catalog, self._catalog_raw, self._catalog_loaded_at = self._catalogs[account_id]
        return list(catalog.values())

    async def forward(self, body: dict[str, Any], protocol: str,
                      original: dict[str, Any] | None = None) -> StreamingResponse | JSONResponse:
        if protocol not in ("openai", "anthropic", "responses"):
            raise HTTPException(status_code=501, detail={"error": {
                "message": f"Comate 不支持协议 {protocol}", "type": "not_supported_error"}})
        candidates = failover.available_accounts()
        if not candidates:
            self.ensure_auth()
            raise HTTPException(status_code=429, detail={"error": {
                "message": "Comate 所有账号都在认证/额度冷却中，请稍后重试。", "type": "rate_limit_error"}})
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
        events = None
        last_error: ComateError | None = None
        chat: dict[str, Any] | None = None
        entry = None
        # /v1/responses 公共层先转成 stream:true chat；出口以原始请求为准。
        stream = bool(original.get("stream")) if protocol == "responses" and isinstance(original, dict) else bool(body.get("stream"))
        response_id = f"chatcmpl-comate-{uuid.uuid4().hex}"
        created = int(time.time())
        buffered: list[dict[str, Any]] = []
        first_event: dict[str, Any] | None = None
        stream_started = False
        for credential in candidates:
            self._deleted_accounts.discard(credential.account_id)
            client = ComateClient(credential.license, http)
            try:
                await self.refresh_models(client)
                events, continuation, hashes, convo, tools = await self._prepare_turn(
                    client, body, credential.license, model_key, credential.account_id,
                )
                if stream:
                    # usage 只是元数据；首真实输出前 auth/quota 错误可安全换下一账号。
                    # 已经产出 text/tool_call 后绝不重放，避免重复输出和重复计费。
                    buffered, first_event = [], None
                    while True:
                        event = await events.__anext__()
                        if event.get("type") == "usage":
                            buffered.append(event)
                            continue
                        first_event = event
                        break
                else:
                    chat, entry = await self._collect_chat(
                        events, response_id, created, model, continuation, hashes, convo, credential.account_id,
                    )
                stream_started = first_event is not None
                if not stream or stream_started:
                    break
            except StopAsyncIteration:
                # 无事件的空流可安全换下一账号；非流式由 _collect_chat 正常收空。
                if not stream:
                    break
                events = None
            except ComateError as exc:
                last_error = exc
                if exc.kind not in ("auth", "quota"):
                    raise _http_error(exc) from exc
                failover.mark_cooldown(credential.account_id, quota=exc.kind == "quota")
                continue
        if events is None or (stream and not stream_started) or (not stream and chat is None):
            raise _http_error(last_error or ComateError("Comate 请求失败。"))
        if not stream:
            if protocol == "anthropic":
                return JSONResponse(chat_completion_to_anthropic_message(chat, original))
            if protocol == "responses":
                return JSONResponse(_chat_completion_to_response(chat))
            return JSONResponse(chat)

        async def primed() -> AsyncIterator[dict[str, Any]]:
            for event in buffered:
                yield event
            if first_event is not None:
                yield first_event
            async for event in events:
                yield event

        primed_events = _TurnEvents(primed(), events.conversation_id, events.task_id, events.account_id)
        source = self._openai_stream(primed_events, response_id, created, model, body,
                                     continuation, hashes, convo, events.account_id)
        if protocol == "anthropic":
            wrapped = _OpenAIStreamResponse(source)
            return StreamingResponse(sse_to_anthropic_stream(wrapped, model),
                                     media_type="text/event-stream", headers=_SSE_HEADERS)
        if protocol == "responses":
            return StreamingResponse(self._responses_stream(source, model),
                                     media_type="text/event-stream", headers=_SSE_HEADERS)
        return StreamingResponse(source, media_type="text/event-stream", headers=_SSE_HEADERS)

    async def _prepare_turn(self, client: ComateClient, body: dict[str, Any], license_value: str,
                            model_key: str, account_id: str) -> tuple[AsyncIterator[dict[str, Any]], Continuation | None,
                                                   list[str], list[dict[str, Any]], list[dict[str, Any]]]:
        messages = [m for m in body.get("messages") or [] if isinstance(m, dict)]
        convo = [m for m in messages if m.get("role") not in ("system", "developer")]
        tools = [] if body.get("tool_choice") == "none" else normalize_tools(body.get("tools"))
        scope = session_scope(license_value, system_text(messages), tools, model_key)
        self._session_scopes.setdefault(account_id, set()).add(scope)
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
        raw_catalog = self._catalogs.get(account_id, ({}, {}, 0.0))[1]
        thinking = resolve_thinking(raw_catalog.get(model_key), body)
        events = _TurnEvents(self._run_rounds(client, conversation_id, task_id, first, model_key, tools, thinking),
                             conversation_id, task_id, account_id)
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
            # 在首事件闸门内自动重建会话，避免旧服务端任务过期时换号卡死。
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
                            hashes: list[str], convo: list[dict[str, Any]],
                            account_id: str = "") -> tuple[dict[str, Any], SessionEntry]:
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
        if account_id not in self._deleted_accounts:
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
                             convo: list[dict[str, Any]], account_id: str = "") -> AsyncIterator[str]:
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
            if account_id not in self._deleted_accounts:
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
        candidates = credentials.candidates()
        if not candidates:
            return {"query_failed": True, "message": credentials.MISSING_CREDENTIAL_HINT}
        items = []
        messages = []
        accounts: list[dict[str, Any]] = []
        # 每个账号一条「可用性」条目：上游 daily_cost 认不认这份 License，是独立于
        # 额度的一件事。2026-12-13 用户报障：面板上只有一句「未返回日用量数据」，
        # 既没有进度条也没有状态，他无从判断这个号还能不能用。根因是 SaaS 账号的
        # daily_cost 常回 ``data:null``（License 有效、只是没有日用量口径），而我们
        # 把「查不到用量」和「账号不可用」混成了一句话。
        #
        # 所以状态分三档，**绝不把「查不到」画成 0%**（那是这个通道被投诉过的原始
        # bug，见 billing 模块顶部）：
        # - ``ok``：上游认这份 License（HTTP 200、信封正常），账号可用；额度未知时
        #   文案明说「上游不提供日用量」，而不是暗示用完了。
        # - ``rejected``：上游明确拒绝（HTTP 4xx/5xx 或 200 的错误信封），此刻不可用。
        # - ``unknown``：网络或响应异常，**没法判断**。不能并进 ``rejected``，否则
        #   一次网络抖动就把好号标成不可用，用户会去删号重登。
        # 冷却不在这里：它是 failover 的内存态，面板从 ``/ui/api/comate/account``
        # 实时读，两边各管一段。条目不带 percent/remaining，不参与负载均衡权重与
        # 余额告警（见 ``load_balance.remaining_by_account`` 与
        # ``benefits_alerts._quota_low``：两者都要求 remaining/total 是数字）。
        balance_items = []
        balance = billing.fetch_balance()
        if isinstance(balance, dict):
            names = {"seatPoints": "席位积分", "addonPoints": "加油包",
                     "giftPoints": "赠送积分", "standalonePackPoints": "独立购买包"}
            for key, pools in (balance.get("pools") or {}).items():
                balance_items.append({
                    "label": f"{names.get(key, key)}（网页账号）",
                    "account_id": "",
                    "used": pools.get("usedPoints"), "total": pools.get("totalPoints"),
                    "remaining": pools.get("availablePoints"), "percent": None,
                    "unit": "credit",
                })
        for index, credential in enumerate(candidates, 1):
            label = f"Comate #{index} · 今日消耗" if len(candidates) > 1 else "今日消耗"
            try:
                # params 让 httpx 正确编码 license；日志只记状态码，不记录 URL query。
                with httpx.Client(base_url=BASE_URL, timeout=15.0) as http:
                    response = http.get("/api/openapi/v3/agent/daily_cost",
                                        params={"username": credential.license},
                                        headers=user_headers(credential.license))
                if response.status_code >= 400:
                    # 上游明确拒绝：这份 License 现在不可用（401/403 失效、429 限流）。
                    # 「查不到用量」与「账号不可用」是两回事，这里必须分开。
                    note = f"上游拒绝（HTTP {response.status_code}）"
                    messages.append(f"Comate #{index} 日用量 HTTP {response.status_code}")
                    accounts.append(_account_status(credential, index, "rejected", note))
                    continue
                payload = response.json()
            except (httpx.HTTPError, ValueError, OSError):
                # 连响应都没拿到（断网、超时、body 不是 JSON）：这不是「不可用」，
                # 是「不知道」，面板要照实显示状态未知。
                messages.append(f"Comate #{index} 日用量查询失败")
                accounts.append(_account_status(
                    credential, index, "unknown", "查询失败（网络或响应异常）"))
                continue
            state, note = _daily_cost_state(payload)
            if state != "ok":
                messages.append(f"Comate #{index} 日用量 {note}")
                accounts.append(_account_status(credential, index, state, note))
                continue
            data = payload.get("data")
            if not isinstance(data, dict):
                # 200 + data:null：上游**认**这份 License，只是这个账号没有日用量
                # 口径（SaaS 账号的常态）。账号可用，不能画成 0% 或「不可用」。
                messages.append(f"Comate #{index} 未返回日用量数据")
                accounts.append(_account_status(credential, index, "ok", "上游不提供日用量"))
                continue
            accounts.append(_account_status(credential, index, "ok", ""))
            value = next((data[k] for k in ("cost", "dailyCost", "totalCost", "used", "usedPoints")
                          if isinstance(data.get(k), (int, float)) and not isinstance(data.get(k), bool)), None)
            if value is not None:
                items.append({"label": label, "account_id": credential.account_id, "used": value, "total": None,
                              "remaining": None, "percent": None, "unit": "credit"})
        items = balance_items + items
        if balance_items:
            # 说清这份余额的归属：它来自网页登录的那个百度账号，不是上面各
            # License 的额度。混在一起不说，用户会以为所有账号都是这个数。
            messages.insert(0, "余额来自 comate.baidu.com 网页登录账号")
        out: dict[str, Any] = {"items": items, "level": "Comate", "accounts": accounts}
        if any(a["state"] != "ok" for a in accounts):
            # 任一账号探针失败就按「查询失败」走短缓存（benefits._is_failure），网络
            # 或限流恢复后几十秒内自愈，而不是让「不可用 / 状态未知」挂满整个 TTL。
            # 全 ok 时**不带**这个键：data:null 是 SaaS 账号的常态，不是失败，没必要
            # 每 30 秒把上游再打一遍。
            out["query_failed"] = True
        if messages:
            out["message"] = "；".join(messages)
        return out
