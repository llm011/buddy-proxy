"""MiniMax Code provider —— ``minimax-code`` 渠道。

与 :mod:`buddy_proxy.providers.minimax`（官方 API key 直连 ``api.minimax.cn``）
是**两条不同的链路**，不要混：

- ``minimax``：MiniMax 开放平台签发的 API secret key，按开放平台**官价**计费，
  不享受闲时折扣。
- ``minimax-code``：用官方公开客户端 ``mcode-public`` 走**设备码授权**，拿到的
  token 与 MiniMax Code 客户端登录的是同一种会话（scope ``agent.default``、
  audience ``agent-backend``），打**托管网关**
  ``https://agent.minimax.cn/mavis/api/v1/llm/v1/messages``。这是 MiniMax Code
  产品自己的计费链路：按订阅制 Token Plan 计数，闲时（北京时间 23:00–09:00）
  走官方闲时规则，M4 等高价值模型走付费积分。

**请求形状**（2026-12-14 实测 + 从桌面端 ``app.asar`` 读出的实现）：

- 认证：``Authorization: Bearer <mcode token>``。**不发** ``x-api-key`` 占位符
  ``sk-xxx``——那是桌面端托管模式拿来标记「token 在别处」的占位值，服务端已实测
  **不校验**它；本网关不带占位符，请求里只有真实 token，不伪装成别的客户端。
- 托管网关**只有** anthropic Messages 这一个路由。``openai`` / ``responses``
  在本地由 :mod:`buddy_proxy.protocols.anthropic_adapter` 双向转换；``anthropic``
  协议原生直通（SSE 与 JSON 都原样回给客户端）。
- 模型名用**裸名**（``MiniMax-M4``），不要 ``anthropic/`` 前缀（上游 400
  ``unknown model``）。

**额度不查上游**：托管网关没有对外的额度端点（``/v1/llm/v1/usage`` 实测
503 ``direct_route_not_configured``），用量只在官网 / 客户端里看。所以
``quota()`` 返回 ``None``，管理页不画额度条，而不是编一个数。

**合规边界**（刻意守住）：不读 MiniMax Code 客户端的登录凭据文件、不冒充桌面端
（不发 ``User-Agent: MiniMaxAgent``、不发 ``X-Mavis-*``）、不碰积分付费开关。
用的是官方公开 OAuth 客户端的设备码授权，用户自己在浏览器里授权。

模型目录复用 ``minimax`` 通道的实测表 :data:`minimax.DEFAULT_MODELS`：同一批
官方 id、同一套能力元数据，不另起一份免得两边漂移。
"""

from __future__ import annotations

import json
import logging
from typing import Any, AsyncIterator, Sequence

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from buddy_proxy.core.send_trace import note_send
from ..core import net as core_net
from ..core.errors import describe_exception
from ..protocols.anthropic_adapter import AnthropicStreamConverter
from ..protocols.responses_adapter import ResponsesStreamConverter
from . import minimax_checkin
from . import minimax_code_oauth as oauth
from .base import BaseProvider
from .minimax import (
    DEFAULT_MODELS,
    MODEL_ALIASES,
    _SSE_HEADERS,
    _TIMEOUT,
    upstream_error_response,
)

log = logging.getLogger(__name__)

#: 托管网关的聊天上游路径（相对 :func:`oauth.api_base`）。
_CHAT_PATH = "/messages"

#: 托管网关里 DeepSeek-Flash 的对外 id（全站统一叫法，见 ``__init__`` 的注释）。
_DEEPSEEK_PUBLIC_ID = "deepseek-v4.1-flash"

#: 它的能力声明。**沿用自己的通道的既有条目**，不是新编的：托管网关是同一套
#: 模型路由，M4 那几条的能力值在本通道已实测过；这里只放「目录要报出去」的字段，
#: 刻意不写 ``context_window``——窗口没实测，写偏了 ``context_guard`` 会整条丢
#: 中间历史（同 ``minimax.DEFAULT_MODELS`` 表头的规矩）。
_DEEPSEEK_FLASH_SPEC: dict[str, Any] = {
    "name": "DeepSeek-V4.1-Flash",
    "description": "DeepSeek-V4.1-Flash (thinking, vision) — 能力沿用同源条目，待实测",
    "images": True,
    "input_modalities": ["text", "image"],
    "max_output": 393216,
    "tool_call": True,
    "reasoning": True,
}

#: anthropic 端点的 ``max_tokens`` 必填。客户端没给时补这个值——缺了会被上游
#: 400 整个请求打回，比「输出可能被截断」更糟。
#:
#: **取一个保守值而不是模型上限**：按上限补（M3 是 524288）会被上游按
#: 「预留输出额度」在 Token Plan 窗口里先占掉一大块，正常对话反倒先撞限流。
#: 8192 覆盖绝大多数单次回复，真被截断客户端会看到 ``stop_reason=max_tokens``
#: 并带着更高的 ``max_tokens`` 重试——两条路都比「一个请求吃掉半窗」好。
_DEFAULT_MAX_TOKENS = 8192


# ---------------------------------------------------------------------------
# 请求头
# ---------------------------------------------------------------------------

def auth_headers(token: str, *, stream: bool = True) -> dict[str, str]:
    """上游聊天请求头：只带真实 token 的 ``Authorization``。

    托管网关实测只认 ``Authorization: Bearer``；桌面端另外塞的 ``x-api-key:
    sk-xxx`` 占位符与服务端不校验的 ``X-Mavis-*`` 头本通道**都不发**——见模块
    docstring 的合规边界。
    """
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "anthropic-version": "2023-06-01",
    }
    if stream:
        headers["Accept"] = "text/event-stream"
    return headers


# ---------------------------------------------------------------------------
# 客户端协议 → anthropic 请求体
# ---------------------------------------------------------------------------

def chat_to_messages(body: dict[str, Any]) -> dict[str, Any]:
    """OpenAI chat 请求体 → Anthropic Messages 请求体。

    直接复用 :func:`anthropic_adapter.anthropic_request_to_chat` 的**逆过程**
    不现实（那个函数把 anthropic 折成 chat，反过来要做 tool_use / tool_result
    配对、图片源、system 合并），所以这里保留本通道原先手写的转换：

    - system/developer 消息并进 ``system``；
    - user/assistant 正文展开成 content blocks（text / image data URL）；
    - ``role: tool`` → user 消息里的 ``tool_result`` block（带 ``tool_call_id``），
      assistant 的 ``tool_calls`` → ``tool_use`` block，保证配对；
    - 工具定义翻成 ``{name, description, input_schema}``；
    - ``max_tokens`` / ``temperature`` / ``top_p`` / ``stop`` 同名直搬。
    """
    system_parts: list[str] = []
    messages: list[dict[str, Any]] = []
    for msg in body.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        content = msg.get("content")
        if role in ("system", "developer"):
            if isinstance(content, str) and content:
                system_parts.append(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text" and part.get("text"):
                        system_parts.append(str(part["text"]))
            continue
        if role == "tool":
            # OpenAI 的 ``role: tool`` 是「某个工具调用的结果」。anthropic 没有
            # 这个角色，对应形状是 **user 消息里的 tool_result block**——按普通
            # user 文本塞进去，模型看不到「这是调用结果」，多轮工具循环会退化成
            # 自说自话（Anthropic 侧还要求 tool_use_id 与前面的 tool_use 配对）。
            text = content if isinstance(content, str) else "".join(
                str(p.get("text") or "") for p in (content or [])
                if isinstance(p, dict) and p.get("type") == "text")
            messages.append({"role": "user", "content": [{
                "type": "tool_result",
                "tool_use_id": str(msg.get("tool_call_id") or ""),
                "content": text,
            }]})
            continue
        if not isinstance(content, list):
            # 空的 assistant content（工具调用那一轮就是这样）不能变成空 text
            # block：anthropic 不接受空 text，且它会排在 tool_use 前干扰配对。
            content = [{"type": "text", "text": str(content)}] if content else []
        blocks: list[dict[str, Any]] = []
        for part in content:
            if not isinstance(part, dict):
                continue
            kind = part.get("type")
            if kind == "text":
                blocks.append({"type": "text", "text": str(part.get("text") or "")})
            elif kind == "image_url":
                image = part.get("image_url")
                url = image.get("url") if isinstance(image, dict) else image
                if isinstance(url, str) and url.startswith("data:"):
                    # data:image/png;base64,xxx → anthropic base64 源。远程 http
                    # URL 在 anthropic 形状里要求上游自己去取，转过去多半 400；
                    # 截图类客户端发的都是 data URL，只搬这一种就够了。
                    head, _, data = url.partition(",")
                    mime = head[len("data:"):].split(";")[0] if head.startswith("data:") else ""
                    blocks.append({"type": "image", "source": {
                        "type": "base64",
                        "media_type": mime or "image/png",
                        "data": data,
                    }})
        if role == "assistant":
            # assistant 发起工具调用时，chat 是 ``tool_calls`` 字段；anthropic 是
            # assistant 消息里的 tool_use block。不搬过去，下一轮的 tool_result
            # 就找不到对应的 tool_use，上游会 400（tool_use 必须成对出现）。
            for call in msg.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") or {}
                raw_args = fn.get("arguments")
                if isinstance(raw_args, str):
                    try:
                        args = json.loads(raw_args) if raw_args.strip() else {}
                    except json.JSONDecodeError:
                        args = {}
                else:
                    args = raw_args if isinstance(raw_args, dict) else {}
                blocks.append({
                    "type": "tool_use",
                    "id": str(call.get("id") or ""),
                    "name": str(fn.get("name") or ""),
                    "input": args if isinstance(args, dict) else {},
                })
        messages.append({"role": role if role in ("user", "assistant") else "user",
                         "content": blocks})
    out: dict[str, Any] = {"messages": messages}
    if system_parts:
        out["system"] = "\n\n".join(system_parts)

    tools: list[dict[str, Any]] = []
    for tool in body.get("tools") or []:
        if not isinstance(tool, dict):
            continue
        # chat 形状是 {type: function, function: {...}}；有些客户端直接发
        # 带 name 的扁平形状，两种都收——扁平那份字段名已经对上了。
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = fn.get("name")
        if not isinstance(name, str) or not name:
            continue
        tools.append({
            "name": name,
            "description": str(fn.get("description") or ""),
            "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
        })
    if tools:
        out["tools"] = tools

    for key in ("max_tokens", "temperature", "top_p", "stop"):
        if key in body:
            out[key] = body[key]
    return out


def responses_to_messages(body: dict[str, Any]) -> dict[str, Any]:
    """Responses 请求体 → Anthropic Messages 请求体。

    两跳：先用 ``responses_request_to_chat`` 折成 chat（``instructions`` /
    ``input`` items / tools 形状都在那里处理过），再走 :func:`chat_to_messages`。
    不另写一份是因为 Codex 的 input item 种类还在变，集中在 chat 那一层改一次
    两边都跟上。
    """
    from ..protocols.responses_adapter import responses_request_to_chat

    return chat_to_messages(responses_request_to_chat(body))


# ---------------------------------------------------------------------------
# 上游 anthropic 响应 → 客户端协议
# ---------------------------------------------------------------------------

def _anthropic_usage_to_chat(usage: Any) -> dict[str, Any]:
    """anthropic usage → OpenAI 口径。

    ``cache_read_input_tokens`` 折回 ``prompt_tokens_details.cached_tokens``：
    chat 口径的 prompt 已含缓存，转换器据此反推 anthropic 的 input，不重复计。
    """
    if not isinstance(usage, dict) or not usage:
        return {}
    prompt = int(usage.get("input_tokens") or 0)
    cached = int(usage.get("cache_read_input_tokens") or 0)
    cache_write = int(usage.get("cache_creation_input_tokens") or 0)
    out: dict[str, Any] = {
        "prompt_tokens": prompt + cached + cache_write,
        "completion_tokens": int(usage.get("output_tokens") or 0),
    }
    out["total_tokens"] = out["prompt_tokens"] + out["completion_tokens"]
    if cached:
        out["prompt_tokens_details"] = {"cached_tokens": cached}
    return out


async def iter_chat_chunks_anthropic(resp: httpx.Response) -> AsyncIterator[dict[str, Any]]:
    """上游 anthropic SSE → **chat chunk**（不是 anthropic 事件）。

    anthropic 事件流不是「每行一个 chunk」：``content_block_delta`` 里的
    text_delta / thinking_delta / input_json_delta 分别对应 chat 的
    content / reasoning_content / tool_calls 分片。这里只翻这四类 +
    ``message_start`` / ``message_delta``，其余事件跳过——多翻反而容易把工具参数
    拼坏。tool_use 块用**按出现顺序分配**的 chat index：anthropic 的 block
    index 与 chat 的 tool index 是两套编号，直接复用会把并发工具调用串到一个槽。

    放在这里而不是别的模块：它只服务于本通道（本通道把 openai / responses
    都换成 anthropic 再发），没有别家 provider 需要，所以不往 ``protocols/``
    里加公共件。
    """
    tool_slots: dict[int, int] = {}
    async for line in resp.aiter_lines():
        raw = line.strip()
        if not raw or not raw.startswith("data:"):
            continue
        data = raw[len("data:"):].strip()
        if data == "[DONE]":
            return
        try:
            payload = json.loads(data)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        kind = str(payload.get("type") or "")
        if kind == "message_start":
            message = payload.get("message") or {}
            chunk: dict[str, Any] = {
                "id": str(message.get("id") or ""),
                "object": "chat.completion.chunk",
                "model": str(message.get("model") or ""),
                "choices": [{"index": 0, "delta": {"role": "assistant"}}],
            }
            usage = _anthropic_usage_to_chat(message.get("usage"))
            if usage:
                chunk["usage"] = usage
            yield chunk
        elif kind == "content_block_start":
            block = payload.get("content_block") or {}
            if block.get("type") == "tool_use":
                slot = len(tool_slots)
                tool_slots[int(payload.get("index", 0))] = slot
                yield {"choices": [{"index": 0, "delta": {"tool_calls": [{
                    "index": slot,
                    "id": str(block.get("id") or ""),
                    "type": "function",
                    "function": {"name": str(block.get("name") or ""), "arguments": ""},
                }]}}]}
        elif kind == "content_block_delta":
            delta = payload.get("delta") or {}
            index = int(payload.get("index", 0))
            dtype = delta.get("type")
            if dtype == "text_delta" and delta.get("text"):
                yield {"choices": [{"index": 0, "delta": {"content": delta["text"]}}]}
            elif dtype == "thinking_delta" and delta.get("thinking"):
                # 仓里各通道统一用 reasoning_content 表达思考，转换器都认它。
                yield {"choices": [{"index": 0,
                                    "delta": {"reasoning_content": delta["thinking"]}}]}
            elif dtype == "input_json_delta" and index in tool_slots:
                yield {"choices": [{"index": 0, "delta": {"tool_calls": [{
                    "index": tool_slots[index],
                    "function": {"arguments": str(delta.get("partial_json") or "")},
                }]}}]}
        elif kind == "message_delta":
            delta = payload.get("delta") or {}
            stop = {"end_turn": "stop", "stop_sequence": "stop",
                    "max_tokens": "length", "tool_use": "tool_calls"}.get(
                        str(delta.get("stop_reason") or ""), "stop")
            chunk = {"choices": [{"index": 0, "finish_reason": stop}]}
            usage = _anthropic_usage_to_chat(payload.get("usage"))
            if usage:
                chunk["usage"] = usage
            yield chunk


def _chat_chunk_sse(chunk: dict[str, Any]) -> str:
    """chat chunk → 客户端要的 SSE 帧（``openai`` 协议）。"""
    return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"


async def stream_client_protocol(
    resp: httpx.Response, protocol: str, model: str,
) -> AsyncIterator[str]:
    """上游 anthropic SSE → 客户端协议的 SSE。

    - ``openai``：翻译器已经从 chat chunk 直出 chat chunk（见
      :func:`iter_chat_chunks_anthropic`），原样写成 ``data: ...`` 帧即可；
    - ``responses``：翻译器产出的 chat chunk 再喂 :class:`ResponsesStreamConverter`，
      变成 Responses 事件流。

    **不要**把 chat chunk 喂给 ``AnthropicStreamConverter``——那个转换器是
    「chat chunk → anthropic 事件」，喂进去会原样吐回 anthropic 事件，
    ``openai`` 客户端拿到 ``event: message_start`` 这种它根本不认的帧。
    """
    def _emit(name: str, payload: dict[str, Any]) -> str:
        return f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

    try:
        if protocol == "responses":
            converter = ResponsesStreamConverter(model=model)
            async for chunk in iter_chat_chunks_anthropic(resp):
                for name, payload in converter.feed_chunk(chunk):
                    yield _emit(name, payload)
            for name, payload in converter.finish():
                yield _emit(name, payload)
        else:
            async for chunk in iter_chat_chunks_anthropic(resp):
                yield _chat_chunk_sse(chunk)
    except Exception as exc:  # noqa: BLE001 — 畸形流不该只给客户端半截
        log.warning("minimax-code %s stream aborted: %s: %s",
                    protocol, type(exc).__name__, exc)
        yield _emit("error", {"type": "error", "error": {
            "type": "api_error", "message": f"{type(exc).__name__}: {exc}"}})
        return
    yield "data: [DONE]\n\n"


async def collect_chat_completion(
    resp: httpx.Response, model: str,
) -> dict[str, Any]:
    """非流式出口（``openai`` 协议）：把上游 anthropic 流聚合成 ``chat.completion``。

    转换本身仍走流式那套翻译器，只把 chunk 收起来——两条路径共用一套映射，
    不会出现「流式对、非流式少字段」。
    """
    text: list[str] = []
    thinking: list[str] = []
    tools: dict[int, dict[str, Any]] = {}
    finish_reason: str | None = None
    usage: dict[str, Any] | None = None
    chunk_id = ""
    async for chunk in iter_chat_chunks_anthropic(resp):
        chunk_id = str(chunk.get("id") or chunk_id)
        if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
            usage = chunk["usage"]
        for choice in chunk.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            finish_reason = choice.get("finish_reason") or finish_reason
            delta = choice.get("delta") or {}
            if isinstance(delta.get("content"), str) and delta["content"]:
                text.append(delta["content"])
            if isinstance(delta.get("reasoning_content"), str) and delta["reasoning_content"]:
                thinking.append(delta["reasoning_content"])
            for call in delta.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                slot = tools.setdefault(int(call.get("index", 0)), {
                    "id": "", "type": "function",
                    "function": {"name": "", "arguments": ""},
                })
                if call.get("id"):
                    slot["id"] = str(call["id"])
                fn = call.get("function") or {}
                if fn.get("name"):
                    slot["function"]["name"] += str(fn["name"])
                if fn.get("arguments"):
                    slot["function"]["arguments"] += str(fn["arguments"])
    message: dict[str, Any] = {"role": "assistant", "content": "".join(text)}
    if thinking:
        message["reasoning_content"] = "".join(thinking)
    if tools:
        message["tool_calls"] = [tools[i] for i in sorted(tools)]
        finish_reason = finish_reason or "tool_calls"
    out: dict[str, Any] = {
        "id": chunk_id or f"chatcmpl-{chunk_id}",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [{"index": 0, "message": message,
                     "finish_reason": finish_reason or "stop"}],
    }
    if usage:
        out["usage"] = usage
    return out


async def collect_anthropic_message(
    resp: httpx.Response, *, model: str = "",
) -> dict[str, Any]:
    """非流式出口（anthropic 协议）：借流式转换器收成一个完整 ``message``。

    不单独写一份解析：同一份 ``AnthropicStreamConverter`` 的 ``feed_chunk``
    + ``finish`` 就是 anthropic 事件流，收起来即可——两条路径共用一套映射，
    不会出现「流式对、非流式少字段」。

    ``model`` 用**客户端认识的对外名**：``message_start`` 里的 model 取自转换器
    构造参数，不是上游真名时客户端会以为是另一个模型（与
    ``sse_to_anthropic_stream`` 的约定一致）。
    """
    converter = AnthropicStreamConverter(model)
    blocks: dict[int, dict[str, Any]] = {}
    message: dict[str, Any] = {}
    events: list[tuple[str, dict[str, Any]]] = []
    async for chunk in iter_chat_chunks_anthropic(resp):
        events.extend(converter.feed_chunk(chunk))
    # ``message_delta``（stop_reason + usage）只在 ``finish()`` 里产出，
    # 不在 ``feed_chunk`` 的返回里——漏掉 finish 会得到一个 stop_reason=None 的
    # 「完整」消息，客户端据此以为输出没结束。
    events.extend(converter.finish())
    for name, payload in events:
        if name == "message_start":
            message = {k: v for k, v in (payload.get("message") or {}).items()}
        elif name == "content_block_start":
            blocks[int(payload.get("index", 0))] = dict(payload.get("content_block") or {})
        elif name == "content_block_delta":
            block = blocks.setdefault(int(payload.get("index", 0)), {})
            delta = payload.get("delta") or {}
            if delta.get("type") == "text_delta":
                block.setdefault("type", "text")
                block["text"] = str(block.get("text") or "") + str(delta.get("text") or "")
            elif delta.get("type") == "thinking_delta":
                block.setdefault("type", "thinking")
                block["thinking"] = str(block.get("thinking") or "") + str(delta.get("thinking") or "")
            elif delta.get("type") == "input_json_delta":
                block["_partial"] = str(block.get("_partial") or "") + str(delta.get("partial_json") or "")
        elif name == "message_delta":
            message.update(payload.get("delta") or {})
            if isinstance(payload.get("usage"), dict):
                message.setdefault("usage", {}).update(payload["usage"])
    for index in sorted(blocks):
        block = blocks[index]
        partial = block.pop("_partial", None)
        if partial is not None:
            block["input"] = _parse_json_or_empty(partial)
    message["content"] = [blocks[i] for i in sorted(blocks)]
    message.setdefault("type", "message")
    message.setdefault("role", "assistant")
    return message


def _parse_json_or_empty(raw: str) -> dict[str, Any]:
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


async def collect_responses(resp: httpx.Response, model: str) -> dict[str, Any]:
    """非流式出口（``responses`` 协议）：把上游 anthropic 流收成 ``response``。"""
    converter = ResponsesStreamConverter(model=model)
    events: list[tuple[str, dict[str, Any]]] = []
    async for chunk in iter_chat_chunks_anthropic(resp):
        events.extend(converter.feed_chunk(chunk))
    events.extend(converter.finish())
    for name, payload in events:
        if name == "response.completed":
            return dict(payload.get("response") or {})
    return {"id": "", "object": "response", "status": "completed", "output": []}


# ---------------------------------------------------------------------------
# provider
# ---------------------------------------------------------------------------

class MiniMaxCodeProvider(BaseProvider):
    id = "minimax-code"
    name = "MiniMax Code（官方设备码 OAuth）"

    #: 低于 CodeBuddy 的 100、也低于 ``minimax`` 的 50：裸名撞车时让位给已声明
    #: 该名字的通道。要显式走本通道写 ``minimax-code/MiniMax-M4``。
    route_priority = 40

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._models: list[dict[str, Any]] = [
            {"id": mid, "object": "model", "created": 0, "owned_by": self.id, **spec}
            for mid, spec in DEFAULT_MODELS.items()
        ]
        # 对外只报统一名 ``deepseek-v4.1-flash``：全站（qoder / codebuddy / trae /
        # deepseek）对同一个模型都用这个 id，这里再冒出一个 ``DeepSeek-Flash``
        # 会让客户端把它当成两个模型。上游真要的是 ``DeepSeek-Flash``，靠
        # ``MODEL_ALIASES`` 在请求体里换回真名（见 _translate 里的 upstream_model）。
        self._models.append({
            "id": _DEEPSEEK_PUBLIC_ID,
            "object": "model",
            "created": 0,
            "owned_by": self.id,
            **_DEEPSEEK_FLASH_SPEC,
        })

    # ---- BaseProvider 接口 ----

    def models(self) -> Sequence[dict[str, Any]]:
        return list(self._models)

    def accepts_model(self, model: str, aliases: bool = True) -> bool:
        """认 ``MiniMax-M4`` 与 ``minimax-code/MiniMax-M4`` 两种写法。

        ``aliases=False`` 时只做 id 精确匹配：别名轮是兜底，不能抢走别的通道
        按 id 就能认领的模型（见 ``BaseProvider.accepts_model`` 的约定）。
        """
        want = (model or "").strip()
        if not want:
            return False
        bare = want.removeprefix(f"{self.id}/")
        if any(str(m.get("id") or "") == bare for m in self._models):
            return True
        if not aliases:
            return False
        return bare.lower() in MODEL_ALIASES

    def ensure_auth(self) -> None:
        """确保已登录（**不**在这里刷新 token：转发路径上会按需刷新）。

        只做「有没有凭据」的判断，好让启动期的告警与转发期的 401 文案都指向
        ``buddy login minimax-code``。
        """
        if not oauth.is_logged_in():
            raise HTTPException(status_code=401, detail={
                "error": {
                    "message": "minimax-code 未登录：运行 buddy login minimax-code "
                               "（官方设备码授权，浏览器里点一下即可）",
                    "type": "authentication_error",
                }
            })

    async def forward(
        self,
        body: dict[str, Any],
        protocol: str,
        original: dict[str, Any] | None = None,
    ) -> StreamingResponse | JSONResponse:
        """所有协议统一打托管网关 ``/messages``，本地换装（见模块 docstring）。

        ``original`` 是 anthropic / responses 的权威形状——routes 传进来的
        ``body`` 一律是已转成 chat 的形态，拿它直接发 anthropic 会少字段：
        responses 的 ``input`` 会被当 chat 的 ``messages`` 发过去，上游 400。
        """
        self.ensure_auth()
        try:
            token = oauth.access_token()
        except oauth.MiniMaxCodeAuthError as exc:
            raise HTTPException(status_code=401, detail={
                "error": {"message": str(exc), "type": "authentication_error"}}) from exc

        client_stream = bool(body.get("stream", False))
        if protocol == "anthropic":
            source = original if isinstance(original, dict) and original else body
            messages_body = {k: v for k, v in source.items() if not k.startswith("_")}
        elif protocol == "responses":
            source = original if isinstance(original, dict) and original else body
            messages_body = responses_to_messages(source)
        else:
            messages_body = chat_to_messages(body)

        client_model = str((original or {}).get("model") or body.get("model") or "")
        upstream_model = MODEL_ALIASES.get(client_model, client_model)
        if upstream_model:
            messages_body["model"] = upstream_model
        # 上游永远要 SSE：非流式也从流里聚合，两条路共用一套映射。
        messages_body["stream"] = True
        if not messages_body.get("max_tokens"):
            messages_body["max_tokens"] = _DEFAULT_MAX_TOKENS

        url = f"{oauth.api_base()}{_CHAT_PATH}"
        client = await self._get_client()
        try:
            request = client.build_request(
                "POST", url, json=messages_body, headers=auth_headers(token))
            note_send()
            resp = await client.send(request, stream=True)
        except httpx.TimeoutException as exc:
            log.warning("minimax-code upstream timeout: %s", describe_exception(exc))
            raise HTTPException(status_code=504, detail={
                "error": {"message": "minimax-code upstream timeout", "type": "timeout"}}) from exc
        except httpx.HTTPError as exc:
            log.warning("minimax-code upstream error: %s", describe_exception(exc))
            raise HTTPException(status_code=502, detail={
                "error": {"message": "minimax-code upstream error", "type": "bad_gateway"}}) from exc

        if resp.status_code >= 400:
            # 错误体先读完再关：aclose() 会丢弃未读 body，之后拿不到上游真实错误。
            await resp.aread()
            try:
                return _quota_exhausted_response(resp) or upstream_error_response(resp)
            finally:
                await resp.aclose()

        if protocol == "anthropic":
            if client_stream:
                # 原生 anthropic SSE 直通：上游事件序列就是客户端要的形状。
                return StreamingResponse(_pass_through(resp),
                                         media_type="text/event-stream",
                                         headers=_SSE_HEADERS)
            # 转换器已经给出 Messages 形状（``type: message`` / ``role`` / 配对好的
            # content blocks），客户端拿来即用。
            payload = await collect_anthropic_message(resp, model=client_model)
            return JSONResponse(content=payload)

        if client_stream:
            return StreamingResponse(
                stream_client_protocol(resp, protocol, client_model),
                media_type="text/event-stream", headers=_SSE_HEADERS)
        if protocol == "responses":
            return JSONResponse(content=await collect_responses(resp, client_model))
        chat = await collect_chat_completion(resp, client_model)
        return JSONResponse(content=chat)

    # ---- 内部 ----

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = core_net.provider_async_client(self.id, timeout=_TIMEOUT)
        return self._client

    def health(self) -> dict[str, Any]:
        creds = oauth.load_credentials()
        return {
            "id": self.id,
            "name": self.name,
            "configured": creds is not None,
            "base_url": oauth.api_base(creds),
            "plan": str((creds or {}).get("scope") or ""),
            "models": [str(m.get("id")) for m in self._models],
        }

    # ---- 签到（/ui 管理页消费） ----

    @property
    def supports_checkin(self) -> bool:
        """有 OAuth 登录就支持：签到接口与模型请求共用同一份 token。"""
        return minimax_checkin.enabled()

    def checkin_status(self) -> dict[str, Any] | None:
        return minimax_checkin.status()

    def checkin_claim(self) -> dict[str, Any]:
        return minimax_checkin.claim()

    def quota(self) -> dict[str, Any] | None:
        """托管网关**没有** Token Plan 额度端点；能给的只有免费积分台账。

        ``/mavis/api/v1/llm/v1/usage`` 实测 503 ``direct_route_not_configured``；
        真实的 Token Plan 用量只在官网 / 客户端里看。早先 CLI 链路能查的
        ``/v1/coding_plan/remains`` 是开放平台那本账（与 Token Plan 口径不同），
        套到这里会显示一张不属于本通道的额度卡。

        但 ``credit/details`` 能给**免费积分**（签到奖励，``credit_type=2``）
        的剩余量——这是本通道账下真实存在的一笔余额，比整块留空有用。拿不到
        就返回 ``None``（不编数）。
        """
        credits = minimax_checkin.free_credits()
        if not credits:
            return None
        granted = float(credits["granted"])
        remaining = float(credits["remaining"])
        used = max(0.0, granted - remaining)
        return {"items": [{
            "label": "免费积分（签到奖励）",
            "used": round(used, 2),
            "total": round(granted, 2),
            "remaining": round(remaining, 2),
            "percent": round(used / granted * 100, 2) if granted > 0 else 0.0,
            "reset_ts": None,
            "expire_ts": None,
            "unit": "credits",
            "note": (f"{credits['grants']} 笔未过期免费积分合计；30 天有效，"
                     "仅限 MiniMax Code 使用（图片/视频生成除外）；M4 只扣付费积分、"
                     "不吃免费积分；Token Plan 用量只在官网查"),
        }]}


#: 上游「Token Plan 用量上限」的业务码（2026-12 实测：``429`` +
#: ``rate_limit_error`` + message 末尾 ``(2056)``）。只认这个码，其它 429
#: （如短时速率限制）照旧透传，别把偶发限流说成额度用尽。
_QUOTA_EXHAUSTED_CODE = 2056


def _quota_exhausted_response(resp: httpx.Response) -> JSONResponse | None:
    """Token Plan 额度用尽时回一条能指导下一步的错误；其它情况返回 ``None``。

    上游原文（``已达到 Token Plan 用量上限：请升级 Token Plan 套餐或购买积分补充用量。
    (2056)``）没提**免费积分不可用于 M4**——用户看着福利页上「还有免费积分」、
    换 M4 却一直 429，很难自己想到是两条额度。这里在保留原文的前提下补一句
    说明，``code`` 字段把业务码留给客户端判断，不改变状态码含义。
    """
    if resp.status_code != 429:
        return None
    try:
        payload = resp.json()
    except Exception:
        return None
    err = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(err, dict):
        return None
    message = str(err.get("message") or "")
    if str(_QUOTA_EXHAUSTED_CODE) not in message:
        return None
    return JSONResponse(status_code=429, content={
        "type": "error",
        "error": {
            "type": "rate_limit_error",
            "message": (f"{message}（Token Plan 付费额度已用完：免费积分只能用于 M4 以外的模型，"
                        "M4 / 图片 / 视频生成只扣付费积分；换 MiniMax-M3 或 MiniMax-M3.1-Flash，"
                        "或去官网升级套餐 / 购买积分）"),
            "code": _QUOTA_EXHAUSTED_CODE,
        },
    })


async def _pass_through(resp: httpx.Response) -> AsyncIterator[bytes]:
    """anthropic 客户端直接收上游 SSE（``finally`` 关上游）。"""
    try:
        async for chunk in resp.aiter_bytes():
            if chunk:
                yield chunk
    finally:
        await resp.aclose()


__all__ = [
    "MiniMaxCodeProvider",
    "auth_headers",
    "chat_to_messages",
    "responses_to_messages",
    "iter_chat_chunks_anthropic",
    "stream_client_protocol",
    "collect_chat_completion",
    "collect_anthropic_message",
    "collect_responses",
]
