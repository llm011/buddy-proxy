"""请求体转换与事件翻译（端砚 / Inkstone）。

从 ``provider.py`` 拆出：OpenAI 形态请求 → 端砚 inference 体，以及上游
事件 → OpenAI chunk delta 的翻译。全是纯函数，不碰网络、不读凭据。
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

from . import credentials as creds

#: 上游 ``stop_reason`` → OpenAI ``finish_reason``。
_FINISH_REASONS = {
    "end_turn": "stop",
    "stop": "stop",
    "tool_use": "tool_calls",
    "max_tokens": "length",
    "max_output_tokens": "length",
    "content_filter": "content_filter",
}


def _map_finish_reason(reason: str) -> str:
    """端砚 ``stop_reason`` → OpenAI ``finish_reason``（未知按 stop）。"""
    return _FINISH_REASONS.get((reason or "").strip(), "stop")


def _new_uuid() -> str:
    return str(uuid.uuid4())


def _strip_prefix(model: str, provider_id: str) -> str:
    """剥掉 ``inkstone/`` 前缀。"""
    want = (model or "").strip()
    prefix = f"{provider_id}/"
    return want[len(prefix):] if want.startswith(prefix) else want


# ----------------------------------------------------------------------
# OpenAI → 端砚 请求体
# ----------------------------------------------------------------------


def _text_of(content: Any) -> str:
    """从 OpenAI 的 content（字符串或块数组）里抽纯文本。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") in ("text", "input_text") and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "".join(parts)
    return ""


def _convert_messages(messages: Any) -> list[dict[str, Any]]:
    """OpenAI ``messages`` → 端砚 ``messages``。

    端砚的 ``system`` 是**独立字段**（字符串数组），所以 system 消息要摘出去，
    不能留在 messages 里。``tool`` 角色转成 ``tool_result`` 块，``assistant`` 的
    ``tool_calls`` 转成 ``tool_use`` 块。
    """
    out: list[dict[str, Any]] = []
    if not isinstance(messages, list):
        return out

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").strip()
        if role == "system":
            # system 由 _convert_system 单独处理
            continue

        if role == "tool":
            # OpenAI: {"role":"tool","tool_call_id":...,"content":"..."}
            out.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": str(msg.get("tool_call_id") or ""),
                            "is_error": False,
                            # 端砚要字符串，给块数组会 invalid JSON request
                            "content": _text_of(msg.get("content")),
                        }
                    ],
                }
            )
            continue

        if role == "assistant":
            blocks: list[dict[str, Any]] = []
            text = _text_of(msg.get("content"))
            if text:
                blocks.append({"type": "text", "text": text})
            for call in msg.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                raw_args = fn.get("arguments")
                try:
                    parsed = json.loads(raw_args) if isinstance(raw_args, str) and raw_args else {}
                except (ValueError, json.JSONDecodeError):
                    parsed = {}
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": str(call.get("id") or ""),
                        "name": str(fn.get("name") or ""),
                        "input": parsed if isinstance(parsed, dict) else {},
                    }
                )
            if not blocks:
                blocks.append({"type": "text", "text": ""})
            out.append({"role": "assistant", "content": blocks})
            continue

        # user（及未知角色按 user 处理）
        content = msg.get("content")
        if isinstance(content, list):
            blocks = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") in ("text", "input_text"):
                    blocks.append({"type": "text", "text": str(block.get("text") or "")})
                # 图片：端砚的 content 块**不支持** image（实测各种字段名都
                # 422），且目录里所有模型 supports_attachments=false，所以这里
                # 直接丢掉图片块，只留文本——比整条请求 422 好。
            if not blocks:
                blocks.append({"type": "text", "text": ""})
            out.append({"role": "user", "content": blocks})
        else:
            out.append(
                {"role": "user", "content": [{"type": "text", "text": _text_of(content)}]}
            )
    return out


def _convert_system(messages: Any) -> list[str]:
    """把 OpenAI 的 system 消息抽成端砚要的**字符串数组**。"""
    out: list[str] = []
    if not isinstance(messages, list):
        return out
    for msg in messages:
        if not isinstance(msg, dict) or str(msg.get("role") or "") != "system":
            continue
        text = _text_of(msg.get("content"))
        if text:
            out.append(text)
    return out


def _adapt_tool_schema(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _adapt_tool_schema(item)
            for key, item in value.items()
            # 端砚的适配器拒绝 required: []；省略它与 JSON Schema 的“无必填项”等价。
            if key != "required" or item != []
        }
    if isinstance(value, list):
        return [_adapt_tool_schema(item) for item in value]
    return value


def _convert_tools(tools: Any) -> list[dict[str, Any]]:
    """OpenAI ``tools`` → 端砚 ``tools``。

    OpenAI: ``{"type":"function","function":{"name","description","parameters"}}``
    端砚:   ``{"name","description","input_schema"}``
    """
    out: list[dict[str, Any]] = []
    if not isinstance(tools, list):
        return out
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        schema = fn.get("parameters")
        out.append(
            {
                "name": name,
                "description": str(fn.get("description") or ""),
                "input_schema": _adapt_tool_schema(schema) if isinstance(schema, dict) else {"type": "object", "properties": {}},
            }
        )
    return out


def _convert_tool_choice(choice: Any) -> dict[str, Any]:
    """OpenAI ``tool_choice`` → 端砚 ``{"type": ...}``。"""
    if isinstance(choice, dict):
        # 已经是对象形状（``{"type":"function","function":{"name":...}}``）
        kind = str(choice.get("type") or "").strip()
        if kind == "function":
            fn = choice.get("function") if isinstance(choice.get("function"), dict) else {}
            return {"type": "tool", "name": str(fn.get("name") or "")}
        if kind in ("auto", "any", "none", "required"):
            return {"type": "auto" if kind == "required" else kind}
    if isinstance(choice, str) and choice.strip():
        kind = choice.strip()
        return {"type": "auto" if kind == "required" else kind}
    return {"type": "auto"}


def build_inference_body(
    body: dict[str, Any],
    *,
    model: str,
    chat_id: int,
    turn_id: str,
    thinking: bool = False,
    client_version: str = "",
) -> dict[str, Any]:
    """OpenAI chat body → 端砚 ``/local-agent/messages`` 请求体。

    字段顺序不影响上游，但**少一个就 422**，见模块说明的字段表。
    """
    messages = body.get("messages")
    system = _convert_system(messages)
    # 也支持顶层 ``system``（Anthropic 协议转过来时会落在这里）
    extra_system = body.get("system")
    if isinstance(extra_system, str) and extra_system.strip():
        system.append(extra_system.strip())
    elif isinstance(extra_system, list):
        text = _text_of(extra_system)
        if text:
            system.append(text)

    return {
        "protocol_version": creds.PROTOCOL_VERSION,
        "chat_id": chat_id,
        "turn_id": turn_id,
        "request_id": _new_uuid(),
        "inference_kind": "turn",
        "model": model,
        "thinking": {"enabled": bool(thinking)},
        "system": system,
        "tools": _convert_tools(body.get("tools")),
        "tool_choice": _convert_tool_choice(body.get("tool_choice")),
        "metadata": {
            # 只能 zh / en——给 zh-CN 会被拒
            "locale": "zh",
            "client_version": client_version or creds.client_version(),
        },
        "messages": _convert_messages(messages),
    }


# ----------------------------------------------------------------------
# 端砚 SSE → OpenAI chunk
# ----------------------------------------------------------------------


def translate_event(event: dict[str, Any], state: dict[str, Any]) -> list[dict[str, Any]]:
    """把一个端砚 SSE 事件转成 0..n 个 OpenAI ``chat.completion.chunk``。

    ``state`` 在多次调用间共享，用来记住 ``response_id`` / 工具调用序号 /
    是否已经发过 role 帧。
    """
    kind = str(event.get("type") or "")
    out: list[dict[str, Any]] = []

    def chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
        return {
            "id": state.get("id") or "chatcmpl-inkstone",
            "object": "chat.completion.chunk",
            "created": state.get("created") or int(time.time()),
            "model": state.get("model") or "",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }

    if kind == "message_start":
        state["id"] = str(event.get("response_id") or state.get("id") or "chatcmpl-inkstone")
        state["model"] = str(event.get("model") or state.get("model") or "")
        # 首个 chunk 带 role，OpenAI 客户端靠它建消息
        out.append(chunk({"role": "assistant"}))
        return out

    if kind == "thinking_delta":
        text = event.get("text")
        if isinstance(text, str) and text:
            # 思考链放 reasoning_content（DeepSeek/GLM 系客户端认这个字段）
            out.append(chunk({"reasoning_content": text}))
        return out

    if kind == "content_delta":
        text = event.get("text")
        if isinstance(text, str) and text:
            out.append(chunk({"content": text}))
        return out

    if kind == "tool_use_start":
        index = state.get("tool_index", 0)
        state["tool_index"] = index + 1
        state.setdefault("tools", {})[str(event.get("id") or "")] = index
        out.append(
            chunk(
                {
                    "tool_calls": [
                        {
                            "index": index,
                            "id": str(event.get("id") or ""),
                            "type": "function",
                            "function": {"name": str(event.get("name") or ""), "arguments": ""},
                        }
                    ]
                }
            )
        )
        return out

    if kind == "tool_input_delta":
        tool_id = str(event.get("id") or "")
        index = (state.get("tools") or {}).get(tool_id, 0)
        partial = event.get("partial_json")
        if isinstance(partial, str) and partial:
            out.append(
                chunk(
                    {
                        "tool_calls": [
                            {"index": index, "function": {"arguments": partial}}
                        ]
                    }
                )
            )
        return out

    if kind == "usage":
        usage = event.get("usage")
        if isinstance(usage, dict):
            state["usage"] = usage
        return out

    if kind == "message_end":
        finish = _map_finish_reason(str(event.get("stop_reason") or ""))
        final = chunk({}, finish)
        usage = state.get("usage")
        if isinstance(usage, dict):
            final["usage"] = {
                "prompt_tokens": int(usage.get("input_tokens") or 0),
                "completion_tokens": int(usage.get("output_tokens") or 0),
                "total_tokens": int(usage.get("input_tokens") or 0)
                + int(usage.get("output_tokens") or 0),
            }
        out.append(final)
        state["finished"] = True
        return out

    # 其它事件（workflow_* / error）暂不透传
    if kind == "error":
        message = str(event.get("message") or event.get("code") or "端砚上游返回错误")
        out.append(
            {
                "id": state.get("id") or "chatcmpl-inkstone",
                "object": "chat.completion.chunk",
                "created": state.get("created") or int(time.time()),
                "model": state.get("model") or "",
                "choices": [{"index": 0, "delta": {"content": f"\n[error] {message}"}, "finish_reason": "stop"}],
            }
        )
        state["finished"] = True
    return out


def sse_data_lines(raw: str) -> list[str]:
    """从 SSE 原始文本里抽出所有 ``data:`` 行（一帧一行 JSON）。"""
    out: list[str] = []
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            payload = line[len("data:"):].strip()
            if payload and payload != "[DONE]":
                out.append(payload)
    return out


def aggregate_stream(chunks: list[dict[str, Any]], model: str) -> dict[str, Any]:
    """把 OpenAI chunk 列表聚合成一个完整 ``chat.completion``。

    端砚只给流式，但客户端可能要非流式响应，所以要在内部聚合。
    """
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: dict[int, dict[str, Any]] = {}
    finish_reason = "stop"
    usage: dict[str, Any] = {}
    cid = "chatcmpl-inkstone"
    created = int(time.time())

    for chunk in chunks:
        cid = chunk.get("id") or cid
        created = chunk.get("created") or created
        if isinstance(chunk.get("usage"), dict):
            usage = chunk["usage"]
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            if isinstance(delta.get("content"), str):
                content_parts.append(delta["content"])
            if isinstance(delta.get("reasoning_content"), str):
                reasoning_parts.append(delta["reasoning_content"])
            for call in delta.get("tool_calls") or []:
                idx = int(call.get("index") or 0)
                slot = tool_calls.setdefault(
                    idx, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
                )
                if call.get("id"):
                    slot["id"] = call["id"]
                fn = call.get("function") or {}
                if fn.get("name"):
                    slot["function"]["name"] = fn["name"]
                if fn.get("arguments"):
                    slot["function"]["arguments"] += fn["arguments"]
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]

    message: dict[str, Any] = {"role": "assistant", "content": "".join(content_parts)}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tool_calls:
        message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]

    out: dict[str, Any] = {
        "id": cid,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
    }
    if usage:
        out["usage"] = usage
    return out


# ----------------------------------------------------------------------
# Provider
# ----------------------------------------------------------------------
