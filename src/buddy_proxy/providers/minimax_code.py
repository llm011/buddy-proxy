"""MiniMax Code provider —— ``minimax-code`` 渠道。

与 :mod:`buddy_proxy.providers.minimax`（官方 API key 直连 ``api.minimax.cn``）
是**两条不同的链路**，不要混：

- ``minimax``：MiniMax 开放平台签发的 API secret key，按 key 走开放平台计费。
- ``minimax-code``：走**官方 OAuth 设备码登录**（与官方 ``mmx-cli`` 同一个公开
  客户端、同一套 scope ``openid profile coding_plan``），token 打到授权服务器下发的
  ``resource_url`` 上。实测与 MiniMax Code 桌面端**是同一份订阅额度**
  （``/v1/coding_plan/remains`` 报的百分比一致）。

**请求形状对齐官方 ``mmx-cli``（2026-12-13 从 npm 包 ``mmx-cli@1.0.31``
``dist/sdk.mjs`` 读出来的事实）**：

- CLI **所有**聊天请求都打 ``POST {base}/anthropic/v1/messages``；
- 认证头是 **``x-api-key``**（OAuth token 也走这个头），不发 ``Authorization``；
- ``User-Agent: mmx-cli/<version>``，除此之外没有任何自定义 ``x-*`` 头。

早先的实现是「三个协议各发各家路径 + ``Bearer``」，能跑通，但 MiniMax 后台把
它记在**开放平台（订阅 API Key）**那本账上。用户要的是 Code 套餐的计费口径
（含低谷半价），所以形状先对齐：``openai`` / ``responses`` 在本地用仓库现成的
转换器折到 anthropic 形状再发，回来再转回客户端协议；``anthropic`` 协议本身
原生直通。

**额度查询仍然用 ``Bearer``**：``/v1/coding_plan/remains`` 实测只认
``Authorization``，带 ``x-api-key`` 会 401。聊天与额度两条路的认证头分开写，
别为了「统一」把额度面板改坏。

**合规边界**（刻意守住，用户明确要求）：不读桌面端登录凭据、不冒充桌面端
客户端（``User-Agent: MiniMaxAgent`` 之类）、不碰积分付费开关。UA 用
``mmx-cli/<version>`` 是**声明自己用的是哪个官方客户端**——我们用的就是它的
公开 OAuth 客户端。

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
    parse_remains,
    upstream_error_response,
)

log = logging.getLogger(__name__)

#: 额度端点。OAuth 与 API key 走的是同一个端点，只是认证头不同。
_QUOTA_PATH = "/v1/coding_plan/remains"

#: 官方 CLI 唯一的聊天上游路径（见模块 docstring）。
_CHAT_PATH = "/anthropic/v1/messages"

#: 官方 ``mmx-cli`` 的 UA。版本号只是**声明**，不参与服务端校验；写死是为了
#: 日志里一眼看出走的是 CLI 那条链路。改版本只改这一行。
CLI_UA = "mmx-cli/1.0.31"

#: anthropic 端点的 ``max_tokens`` 必填。客户端没给时补这个值——缺了会被上游
#: 400 整个请求打回，比「输出可能被截断」更糟。
#:
#: **取一个保守值而不是模型上限**：按上限补（M4 是 262144）会被上游按
#: 「预留输出额度」在 5 小时窗里先占掉一大块，正常对话反倒先撞限流。8192
#: 覆盖绝大多数单次回复，真被截断客户端会看到 ``stop_reason=max_tokens``
#: 并带着更高的 ``max_tokens`` 重试——两条路都比「一个请求吃掉半窗」好。
_DEFAULT_MAX_TOKENS = 8192


# ---------------------------------------------------------------------------
# 请求头
# ---------------------------------------------------------------------------

def auth_headers(token: str, *, stream: bool = True) -> dict[str, str]:
    """上游聊天请求头，对齐官方 CLI：``x-api-key`` + ``User-Agent``。

    **不发** ``Authorization``：CLI 就不发，两套头同时上反而给上游多一个
    「不像官方客户端」的信号。
    """
    headers = {
        "x-api-key": token,
        "User-Agent": CLI_UA,
        "Content-Type": "application/json",
        "anthropic-version": "2023-06-01",
    }
    if stream:
        headers["Accept"] = "text/event-stream"
    return headers


def quota_headers(token: str) -> dict[str, str]:
    """额度查询专用头：只认 ``Authorization: Bearer``（2026-12-13 实测）。

    与聊天端点相反。两处分开写是因为踩过：统一成 ``x-api-key`` 后额度面板
    立刻 401，而转发路径一切正常，看起来像「额度服务挂了」。
    """
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


# ---------------------------------------------------------------------------
# 客户端协议 → anthropic 请求体
# ---------------------------------------------------------------------------

def chat_to_messages(body: dict[str, Any]) -> dict[str, Any]:
    """OpenAI chat 请求体 → Anthropic Messages 请求体。

    只搬稳定字段：system/developer 消息并进 ``system``、user/assistant 正文
    展开成 content blocks、工具定义翻成 ``{name, description, input_schema}``。
    ``reasoning_effort`` 这类 chat 原生扩展**不搬**：anthropic 端点没有对应
    语义，硬塞过去只会被 400，客户端看到的错误离真因更远。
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

    # max_tokens / temperature / top_p / stop 两边同名，直接搬。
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

    放在这里而不是别的模块：它只服务于本通道（本通道把所有协议都换成 anthropic
    再发），没有别家 provider 需要，所以不往 ``protocols/`` 里加公共件。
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


async def collect_client_protocol(
    resp: httpx.Response, protocol: str, model: str, original: dict[str, Any] | None,
) -> dict[str, Any]:
    """非流式出口：把转换后的流收成一个完整对象。

    转换本身仍走流式那套（翻译器 + :class:`ResponsesStreamConverter`），只把
    事件收起来——两条路径共用一套映射，不会出现「流式对、非流式少字段」。

    ``openai`` 协议不需要转换器：翻译器已经产出 chat chunk，按 chunk 聚合成
    ``chat.completion`` 即可（与 ``minimax`` 通道的非流式出口同一套聚合语义）。
    """
    if protocol == "responses":
        converter = ResponsesStreamConverter(model=model)
        events: list[tuple[str, dict[str, Any]]] = []
        async for chunk in iter_chat_chunks_anthropic(resp):
            events.extend(converter.feed_chunk(chunk))
        events.extend(converter.finish())
        for name, payload in events:
            if name == "response.completed":
                return dict(payload.get("response") or {})
        return {"id": "", "object": "response", "status": "completed", "output": []}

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


# ---------------------------------------------------------------------------
# provider
# ---------------------------------------------------------------------------

class MiniMaxCodeProvider(BaseProvider):
    id = "minimax-code"
    name = "MiniMax Code（官方 OAuth）"

    #: 低于 CodeBuddy 的 100、也低于 ``minimax`` 的 50：裸名撞车时让位给已声明
    #: 该名字的通道。要显式走本通道写 ``minimax-code/MiniMax-M4``。
    route_priority = 40

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._models: list[dict[str, Any]] = [
            {"id": mid, "object": "model", "created": 0, "owned_by": self.id, **spec}
            for mid, spec in DEFAULT_MODELS.items()
        ]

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
        """所有协议统一打 ``/anthropic/v1/messages``，本地换装（见模块 docstring）。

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
                return upstream_error_response(resp)
            finally:
                await resp.aclose()

        if protocol == "anthropic":
            if client_stream:
                return StreamingResponse(_pass_through(resp),
                                         media_type="text/event-stream",
                                         headers=_SSE_HEADERS)
            return JSONResponse(content=await collect_anthropic_message(
                resp, model=client_model))

        if client_stream:
            return StreamingResponse(
                stream_client_protocol(resp, protocol, client_model),
                media_type="text/event-stream", headers=_SSE_HEADERS)
        return JSONResponse(content=await collect_client_protocol(
            resp, protocol, client_model, original))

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
            "plan": str((creds or {}).get("notification_message") or ""),
            "models": [str(m.get("id")) for m in self._models],
        }

    # ---- 额度查询（/ui 管理页消费；同步，调用方经 asyncio.to_thread 包装） ----

    @property
    def supports_checkin(self) -> bool:
        return minimax_checkin.enabled()

    def checkin_status(self) -> dict[str, Any] | None:
        return minimax_checkin.status() if self.supports_checkin else None

    def checkin_claim(self) -> dict[str, Any]:
        return minimax_checkin.claim()

    def quota(self) -> dict[str, Any] | None:
        """查询 Coding Plan 剩余量。

        响应与 ``minimax`` 通道完全同构（实测），直接复用
        :func:`buddy_proxy.providers.minimax.parse_remains`：5 小时窗 + 周窗两条
        ``unit: "percent"`` 条目，``reset_ts`` 是周期重置、不填 ``expire_ts``。
        """
        try:
            token = oauth.access_token()
        except oauth.MiniMaxCodeAuthError as exc:
            raise RuntimeError(str(exc)) from exc
        payload = fetch_remains(oauth.api_base(), token)
        return parse_remains(payload)


async def _pass_through(resp: httpx.Response) -> AsyncIterator[bytes]:
    """anthropic 客户端直接收上游 SSE（``finally`` 关上游）。"""
    try:
        async for chunk in resp.aiter_bytes():
            if chunk:
                yield chunk
    finally:
        await resp.aclose()


def fetch_remains(base: str, token: str) -> dict[str, Any]:
    """同步拉额度（``GET {base}/v1/coding_plan/remains``）。

    独立函数是为了可被测试用 transport 替换——``quota()`` 是 BenefitsManager
    经 ``asyncio.to_thread`` 调用的同步方法，签名里塞不进 mock client。
    """
    with core_net.provider_client("minimax-code", timeout=15.0) as client:
        resp = client.get(f"{base}{_QUOTA_PATH}", headers=quota_headers(token))
    if resp.status_code != 200:
        hint = "401 表示 token 失效，请重新登录：buddy login minimax-code" \
            if resp.status_code == 401 else ""
        raise RuntimeError(
            f"coding_plan/remains HTTP {resp.status_code}: {resp.text[:200]} {hint}".strip())
    payload = resp.json()
    if not isinstance(payload, dict):
        raise RuntimeError("coding_plan/remains 响应不是 JSON 对象")
    return payload
