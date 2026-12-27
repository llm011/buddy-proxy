"""Trae CN v5 ``/api/agent/v5/generate`` 原生通道。

2026-12-27 实测（Ethan1 会员 Lite）：``llm_utils_chat``（v3）已对网关链路系统性
返回 403 ``access_rejected [U002]``（甚至 masticate 加密 + 全套头也一样），
官方客户端已改走新通道 —— 这里实现的是 **v5/generate 明文 JSON + SSE**。

链路要点（全部实测验证，缺一不可）：

- ``POST {chat_base}/api/agent/v5/generate``，body 是**明文 JSON**（不加密）。
- **设备号必须是 CN 聊天口径**：``X-Device-Id`` 为 15 位纯数字、``X-Machine-Id``
  为 64 位 hex —— 用账号原本那套 32-hex ``device_id`` / ``machine_id`` 直接发，
  上游会在 model 调用阶段回 ``4011 exceeded the rate limit``（实测，与账号无关）。
  派生算法见 :func:`cn_chat_device`（与官方客户端插件同款）。
- 版本头：``X-Ide-Version`` / ``X-App-Version`` = 3.4.38，``X-Ide-Version-Code`` /
  ``X-App-Version-Code`` = 20261216，``X-Harness: "true"``，``X-Trae-Request-ID``。
- 请求体：``{history_id_list: [], turn: {session_id, conversation_id,
  user_message_id, agent_run_id}, input: {user_message: {messages: [{type:text,
  text_content}]}}, run_context: {agent: {agent_type, config_name, model_name}}}``。
  ``model_name`` 用展示名（如 ``Kimi-K3.2-Flash``；不加也能路由，但官方客户端发
  的就是展示名）；``config_name`` 用对外模型 id（小写）。
- 工具走 ``run_context.capabilities``（``mcp_tools``）：OpenAI tools 转成带前缀
  （``mcp_<server>_<name>``）的 mcp tool 定义；模型回 ``tool_call_delta`` 事件，
  工具名要剥回原名。
- SSE 事件：``reasoning_delta`` / ``output_text_delta`` / ``tool_call_delta`` /
  ``token_usage`` / ``request_completion`` / ``error``。对上层（``native_tools``
  既有事件形状）翻译为 ``output`` / ``token_usage`` / ``done`` / ``error``。

本模块只做「上游 SSE -> 内部事件形状」的翻译；流式/非流式/重试/账号 failover
仍由 ``native_tools`` + provider 既有链路负责。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import urllib.error
import urllib.request
import uuid
from typing import Any, Iterator

from fastapi import HTTPException

from .config import (
    TRAE_SEMANTIC_TIMEOUT,
    _WORK_CHAT_MAX_ATTEMPTS,
    map_model_for,
    resolve_trae_region,
)
from .credentials import _auth, _load_work_cred
from .telemetry import finish_attempt, mark_final_success, start_attempt

log = logging.getLogger(__name__)

# ───────────────────────── 常量（对齐 Trae CN 3.4.38 客户端） ─────────────────────────
V5_APP_ID = "6eefa01c-1036-4c7e-9ca5-d891f63bfcd8"
V5_IDE_VERSION = "3.4.38"
V5_VERSION_CODE = "20261216"
V5_UA = f"Trae/{V5_IDE_VERSION}"
V5_GENERATE_PATH = "/api/agent/v5/generate"

#: run_context.agent.mode_type（Max 档 = 2；0=Manual / 1=Auto / 2=Max，枚举见
#: Trae 客户端 bundle 的 ``VY`` 枚举）。2026-12-27 实测：目录里 kimi-k3.2-flash
#: 的 ``context_window_tokens.max``（1M）与 ``max_mode=true`` 只有在
#: ``mode_type=2`` 下才真正走 max 档（官方客户端发的是 2）。
V5_MODE_TYPE_MAX = 2

#: 需要走 ``agent_type=solo_agent_remote`` 的模型（其余走 ``solo_agent_lite``）。
#: 来源：trae2api-hub trae_v5.py 的 ``_V5_REMOTE_AGENT_MODELS`` + 实测补充
#: （``deepseek-v4.1-flash-1214`` / ``doubao-seed-2.2-turbo`` 走 lite 直接
#: HTTP 500 ``{"code":5900000,"message":"V5 request failed"}``，换 remote 即通）。
_V5_REMOTE_AGENT_MODELS: set[str] = {
    "Kuka-T", "Doubao-Seed-Code", "qwen3.8-flash",
    "deepseek-v4.1-flash-1214", "doubao-seed-2.2-turbo",
}
#: 运行期学到的 model -> agent_type（上游拒绝 lite 时翻 remote 并记住）。
_V5_AGENT_TYPE_CACHE: dict[str, str] = {}

#: MCP 工具名前缀（``mcp_<server>_<name>``）。
_V5_MCP_SERVER = "codex"
_V5_MCP_PREFIX = f"mcp_{_V5_MCP_SERVER}_"

_SAFE_TOOL_NAME_RE = re.compile(r"[^A-Za-z0-9_]+")

#: 会话历史里的截断上限（与 trae_v5.py 的真实值同档）。
_TRANSCRIPT_MAX_CHARS = 120_000
_TRANSCRIPT_TOOL_CAP = 16_000


# ───────────────────────── CN 设备号派生 ─────────────────────────


def cn_chat_device(uid: str, device_id: str = "", machine_id: str = "") -> tuple[str, str]:
    """CN 聊天口径的设备身份：15 位纯数字 device + 64 位 hex machine。

    官方客户端（Trae CN 3.4.x）在 CN 聊天链路上发的是这套形状 —— 用账号原本
    的 32-hex ``device_id`` / ``machine_id`` 直接发，v5 generate 会在 model 调用
    阶段回 4011 ``exceeded the rate limit``（实测）。已是目标形状时原样返回，
    否则用 SHA-256 确定性派生（同账号同设备永远同一套，重启不变）。

    派生里拌了 ``uid``：uid 是账号的稳定标识（换设备/重启都不变），所以正常
    场景设备号也是稳定的；只有账号本身的 uid 变了才会换一套（那本来也就是
    另一个账号）。
    """
    raw_dev = str(device_id or "").strip()
    uid_s = str(uid or "").strip()
    if not re.fullmatch(r"\d{15}", raw_dev):
        digest = hashlib.sha256(
            ("trae-cn-device\0%s\0%s" % (raw_dev, uid_s)).encode("utf-8")
        ).hexdigest()
        number = int(digest[:30], 16)
        raw_dev = str(100000000000000 + number % 900000000000000)
    raw_mid = str(machine_id or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", raw_mid):
        raw_mid = hashlib.sha256(
            ("trae-cn-machine\0%s\0%s" % (raw_mid, uid_s)).encode("utf-8")
        ).hexdigest()
    else:
        raw_mid = raw_mid.lower()
    return raw_dev, raw_mid


# ───────────────────────── 请求头 ─────────────────────────


def v5_headers(work: dict[str, Any]) -> dict[str, str]:
    """v5/generate 请求头（对齐 Trae/3.4.38 客户端）。"""
    token = str(work.get("access_token") or "")
    uid = str(work.get("uid") or "")
    dev, mid = cn_chat_device(uid, str(work.get("device_id") or ""),
                              str(work.get("machine_id") or ""))
    headers = {
        "Accept": "text/event-stream",
        "Content-Type": "application/json",
        "User-Agent": V5_UA,
        "Authorization": "Cloud-IDE-JWT " + token,
        "X-Cloudide-Token": token,
        "X-Ide-Token": token,
        "X-Uid": uid,
        "X-Machine-Id": mid,
        "X-Device-Id": dev,
        "X-App-Id": V5_APP_ID,
        "X-App-Version": V5_IDE_VERSION,
        "X-Ide-Version": V5_IDE_VERSION,
        "X-Ide-Version-Code": V5_VERSION_CODE,
        "X-App-Version-Code": V5_VERSION_CODE,
        "X-Ide-Version-Type": "stable",
        "X-Device-Type": "mac",
        "X-OS-Version": "macOS 27.2.1",
        "Request-Traffic-Type": "prod",
        "X-Trae-Request-ID": str(uuid.uuid4()),
        "X-Harness": "true",
    }
    return headers


# ───────────────────────── 请求体 ─────────────────────────


def _text_of(content: Any) -> str:
    """OpenAI content（字符串 / block 数组）→ 纯文本。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                t = item.get("text")
                if isinstance(t, str) and t:
                    parts.append(t)
                elif str(item.get("type") or "").lower() in ("image_url", "image", "input_image"):
                    parts.append("[image attached]")
        return "\n".join(parts)
    if content is None:
        return ""
    return str(content)


def _tool_name_of(tc: dict[str, Any]) -> str:
    fn = tc.get("function") if isinstance(tc.get("function"), dict) else (
        tc.get("function_call") if isinstance(tc.get("function_call"), dict) else tc)
    return str(fn.get("name") or tc.get("name") or "tool")


def _tool_args_of(tc: dict[str, Any]) -> str:
    fn = tc.get("function") if isinstance(tc.get("function"), dict) else (
        tc.get("function_call") if isinstance(tc.get("function_call"), dict) else tc)
    args = fn.get("arguments")
    if args is None:
        args = tc.get("arguments", "")
    if not isinstance(args, str):
        try:
            args = json.dumps(args, ensure_ascii=False)
        except (TypeError, ValueError):
            args = str(args)
    return args


def _split_system_and_turns(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """单独拿出 system/developer 文本（走 raw_rules），其余按原顺序留下。"""
    sys_parts: list[str] = []
    turns: list[dict[str, Any]] = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "").strip().lower()
        if role in ("system", "developer"):
            txt = _text_of(m.get("content")).strip()
            if txt:
                sys_parts.append(txt)
        else:
            turns.append(m)
    return "\n\n".join(sys_parts), turns


def _format_turn(turn: dict[str, Any]) -> str:
    """把一条 OpenAI 风格消息转成转录文本（不含本次最新 user 消息）。"""
    role = str(turn.get("role") or "user").strip().lower()
    if role == "assistant":
        parts: list[str] = []
        txt = _text_of(turn.get("content")).strip()
        if txt:
            parts.append("Assistant: " + txt[:_TRANSCRIPT_TOOL_CAP])
        for tc in (turn.get("tool_calls") or []):
            if not isinstance(tc, dict):
                continue
            name = _tool_name_of(tc)
            args = _tool_args_of(tc)
            if len(args) > 6000:
                args = args[:6000] + "\n...(arguments abbreviated)..."
            parts.append("Assistant [tool_call %s(%s)]: %s" % (name, tc.get("id") or "", args))
        return "\n".join(parts)
    if role in ("tool", "function"):
        txt = _text_of(turn.get("content")).strip()
        if len(txt) > _TRANSCRIPT_TOOL_CAP:
            txt = txt[:_TRANSCRIPT_TOOL_CAP] + "\n...(tool output truncated)..."
        return "Tool(%s): %s" % (turn.get("tool_call_id") or "", txt)
    txt = _text_of(turn.get("content")).strip()
    if len(txt) > _TRANSCRIPT_TOOL_CAP:
        txt = txt[:_TRANSCRIPT_TOOL_CAP] + "\n...(user text truncated)..."
    return "User: " + txt


def _user_text_for_turns(turns: list[dict[str, Any]]) -> str:
    """本轮要发给模型的 user 文本。

    单轮（纯 user）：直接用它。多轮（含 assistant/tool 历史）：把前文转写成
    一个「对话转录」块放进 user 消息（v5/generate 每次是新上下文，历史只能这样
    带过去 —— 与 trae2api-hub trae_v5.py 的 fresh 路径同款）。
    """
    if not turns:
        return ""
    last = turns[-1]
    last_role = str(last.get("role") or "").strip().lower()
    if len(turns) == 1 and last_role == "user":
        return _text_of(last.get("content")) or "hi"
    parts: list[str] = []
    for t in turns[:-1]:
        s = _format_turn(t)
        if s:
            parts.append(s)
    transcript = "\n\n".join(parts)
    if len(transcript) > _TRANSCRIPT_MAX_CHARS:
        transcript = transcript[-_TRANSCRIPT_MAX_CHARS:]
    if last_role == "user":
        tail = "User (latest): " + (_text_of(last.get("content")) or "")
        if transcript:
            return ("## Conversation Transcript\n\n" + transcript + "\n\n" + tail +
                    "\n\nRespond to the latest user message above.")
        return tail.replace("User (latest): ", "", 1)
    # 末尾是 tool 结果：让模型基于转录里的工具输出继续
    last_s = _format_turn(last)
    if last_s:
        transcript = (transcript + "\n\n" + last_s) if transcript else last_s
    return ("## Conversation Transcript\n\n" + transcript +
            "\n\nContinue directly from the latest tool outputs above.")


def _sanitize_tool_name(name: str, used: set[str]) -> str:
    """工具名清洗（去非法字符），重名时追加序号。"""
    safe = _SAFE_TOOL_NAME_RE.sub("_", str(name or "")).strip("_") or "tool"
    if len(safe) > 60:
        safe = safe[:60]
    candidate = safe
    i = 2
    while candidate in used:
        candidate = f"{safe[:56]}_{i}"
        i += 1
    used.add(candidate)
    return candidate


def build_mcp_capabilities(
    tools: list[dict[str, Any]] | None,
) -> tuple[dict[str, Any] | None, dict[str, str]]:
    """OpenAI tools → v5 ``run_context.capabilities`` + 「带前缀名 → 原名」映射。"""
    if not tools:
        return None, {}
    used: set[str] = set()
    mcp_tool_defs: list[dict[str, Any]] = []
    tool_names: list[str] = []
    avail_list: list[str] = []
    full_to_orig: dict[str, str] = {}
    for item in tools:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else item
        orig = str(fn.get("name") or "").strip()
        if not orig:
            continue
        safe = _sanitize_tool_name(orig, used)
        full_label = _V5_MCP_PREFIX + safe
        full_to_orig[full_label] = orig
        full_to_orig.setdefault(safe, orig)
        desc = str(fn.get("description") or "").strip()
        params = fn.get("parameters")
        if not isinstance(params, dict):
            params = {"type": "object", "properties": {}}
        try:
            schema_str = json.dumps(params, ensure_ascii=False)
        except (TypeError, ValueError):
            schema_str = '{"type":"object","properties":{}}'
        mcp_tool_defs.append({
            "name": safe,
            "label": safe,
            "full_label": full_label,
            "description": desc,
            "input_schema": schema_str,
        })
        tool_names.append(safe)
        avail_list.append(full_label)
    if not mcp_tool_defs:
        return None, {}
    caps = {
        "available_tool_list": avail_list,
        "mcp_tool_names": {_V5_MCP_SERVER: tool_names},
        "mcp_tools": [{
            "server_name": _V5_MCP_SERVER,
            "server_label": _V5_MCP_SERVER,
            "defer_loading": False,
            "tools": mcp_tool_defs,
        }],
    }
    return caps, full_to_orig


def restore_tool_name(name: str, full_to_orig: dict[str, str]) -> str:
    """上游 ``mcp_codex_get_weather`` → 原 OpenAI 工具名 ``get_weather``。"""
    raw = str(name or "").strip()
    if not raw:
        return ""
    if raw in full_to_orig:
        return full_to_orig[raw]
    stripped = raw.removeprefix(_V5_MCP_PREFIX)
    if stripped in full_to_orig:
        return full_to_orig[stripped]
    return stripped if raw.startswith(_V5_MCP_PREFIX) else raw


def v5_agent_type(model_key: str) -> str:
    """该模型用哪个 agent_type（cache > 实测 remote 名单 > 默认 lite）。

    名单只是**先验**：未知模型先按 lite 试，lite 下 500 时 ``stream_v5_events``
    会翻 ``solo_agent_remote`` 重试并记进 ``_V5_AGENT_TYPE_CACHE``——新模型不必
    等名单更新也能自愈。
    """
    key = str(model_key or "").strip()
    cached = _V5_AGENT_TYPE_CACHE.get(key)
    if cached:
        return cached
    if key in _V5_REMOTE_AGENT_MODELS:
        return "solo_agent_remote"
    return "solo_agent_lite"


def _remember_agent_type(model_key: str, agent_type: str) -> None:
    if model_key in ("solo_agent_lite", "solo_agent_remote"):
        return
    if agent_type in ("solo_agent_lite", "solo_agent_remote"):
        _V5_AGENT_TYPE_CACHE[str(model_key or "").strip()] = agent_type


def _display_name_for(model_key: str) -> str:
    """v5 的 ``model_name`` 用展示名（拿不到就退回 model_key）。"""
    from . import config as cfg
    key = str(model_key or "").strip()
    table = getattr(cfg, "V5_MODEL_DISPLAY_NAMES", {}) or {}
    for k in (key, key.lower(), key.upper()):
        if k in table:
            return str(table[k])
    discovered = getattr(cfg, "DISCOVERED_DISPLAY_NAMES", {}) or {}
    for k in (key, key.lower()):
        if k in discovered and discovered[k]:
            return str(discovered[k])
    return key


def build_v5_body(
    native_msgs: list[dict[str, Any]],
    model_key: str,
    tools: list[dict[str, Any]] | None = None,
    *,
    agent_type: str | None = None,
    mode_type: int | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """组装 v5/generate 请求体；返回 ``(body, full_to_orig)``。

    ``native_msgs`` 是 buddy-proxy 的「原生消息」（role/content block 数组，
    assistant 带 tool_calls，tool 带 tool_call_id）。

    ``mode_type``：仅 Max 档（``max_mode=True`` 且 ``effective_window`` 判定
    注入）时传 ``V5_MODE_TYPE_MAX``，其余传 None——**不传 mode_type 字段**
    （官方客户端非 Max 请求里也没有这个字段；传 0 会被当成 Manual 显式档位）。
    """
    sys_prompt, turns = _split_system_and_turns(native_msgs)
    user_txt = _user_text_for_turns(turns)
    caps, full_to_orig = build_mcp_capabilities(tools)
    raw_rules: list[dict[str, Any]] = []
    if sys_prompt:
        raw_rules.append({
            "file_path": "SYSTEM_INSTRUCTIONS.md",
            "content": sys_prompt,
            "rule_type": "always_apply",
        })
    conv_id = uuid.uuid4().hex[:24]
    agent_cfg: dict[str, Any] = {
        "agent_type": agent_type or v5_agent_type(model_key),
        "config_name": model_key,
        "model_name": _display_name_for(model_key),
    }
    if mode_type is not None:
        # Max 模式：与 is_max_mode 同一决策点（effective_window），窗口声明与
        # 实际请求档位必须一致（见 max_mode.py 强耦合不变量）。
        agent_cfg["mode_type"] = int(mode_type)
    run_context: dict[str, Any] = {"agent": agent_cfg}
    if raw_rules:
        run_context["base_render_context"] = {"raw_rules": raw_rules}
    if caps is not None:
        run_context["capabilities"] = caps
    body = {
        "history_id_list": [],
        "turn": {
            "session_id": conv_id,
            "conversation_id": conv_id,
            "user_message_id": str(uuid.uuid4()),
            "agent_run_id": str(uuid.uuid4()),
        },
        "input": {
            "user_message": {
                "messages": [{"type": "text", "text_content": user_txt}],
            },
        },
        "run_context": run_context,
    }
    return body, full_to_orig


# ───────────────────────── 账号解析（Work 凭证优先，回退 IDE 凭证） ─────────────────────────


def _resolve_account() -> tuple[dict[str, Any], str]:
    """返回 ``(work_cred, region_key)``。

    Work 凭证优先（多账号 failover 上下文由 ``_load_work_cred`` 的 ContextVar
    决定），没有 work 账号配置时退回 legacy ``_auth()``（环境变量 / 本机 IDE
    登录态）——与 ``_send_native_chat`` 同口径。
    """
    work = _load_work_cred()
    region = resolve_trae_region(work.get("region") if work else None)
    if work and work.get("access_token"):
        return work, region.key
    token, uid = _auth()
    fallback = dict(work or {})
    fallback.update({"access_token": token, "uid": uid, "region": region.key})
    return fallback, region.key


# ───────────────────────── 上游事件翻译 → 内部事件形状 ─────────────────────────


class _ToolCallAccum:
    """v5 ``tool_call_delta`` → 内部 ``output.tool_calls`` 分片。"""

    def __init__(self, full_to_orig: dict[str, str]) -> None:
        self._map = full_to_orig
        self._calls: dict[int, dict[str, str]] = {}

    def feed(self, obj: dict[str, Any]) -> dict[str, Any]:
        try:
            idx = int(obj.get("index") or 0)
        except (TypeError, ValueError):
            idx = 0
        call = self._calls.setdefault(idx, {"id": "", "name": "", "arguments": ""})
        tid = str(obj.get("tool_call_id") or obj.get("id") or "").strip()
        if tid:
            call["id"] = tid
        raw_name = str(obj.get("tool_name") or "").strip()
        if raw_name:
            call["name"] = restore_tool_name(raw_name, self._map)
        frag = obj.get("arguments_delta")
        if frag is None:
            frag = obj.get("arguments")
        if isinstance(frag, dict):
            try:
                frag = json.dumps(frag, ensure_ascii=False)
            except (TypeError, ValueError):
                frag = ""
        if isinstance(frag, str) and frag:
            call["arguments"] += frag
        return {
            "index": idx,
            "id": call["id"] or f"call_{idx}",
            "type": "function",
            "function_call": {"name": call["name"], "arguments": fragment_str(frag)},
        }

    def final(self) -> list[dict[str, Any]]:
        return [
            {"index": i, "id": c["id"] or f"call_{i}", "type": "function",
             "function_call": {"name": c["name"], "arguments": c["arguments"]}}
            for i, c in sorted(self._calls.items())
        ]


def fragment_str(obj: Any) -> str:
    if obj is None:
        return ""
    if isinstance(obj, str):
        return obj
    try:
        return json.dumps(obj, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(obj)


def _token_usage_event(obj: dict[str, Any]) -> dict[str, Any]:
    """v5 token_usage → buddy-proxy 内部 normalize_token_usage 认的字段。"""
    prompt = obj.get("prompt_tokens") or 0
    completion = obj.get("completion_tokens") or 0
    total = obj.get("total_tokens") or (int(prompt or 0) + int(completion or 0))
    out: dict[str, Any] = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
    }
    cr = obj.get("cache_read_input_tokens")
    if cr:
        out["cache_read_input_tokens"] = cr
    rt = obj.get("reasoning_tokens")
    if rt:
        out["reasoning_tokens"] = rt
    return out


def translate_v5_event(
    event: str, obj: dict[str, Any], tool_acc: _ToolCallAccum,
) -> list[tuple[str, dict[str, Any]]]:
    """把一条 v5 SSE 事件翻译成内部事件（0..N 条 ``(event, data)``）。"""
    ev = (event or "").strip()
    if ev == "reasoning_delta":
        chunk = obj.get("delta")
        return [("output", {"reasoning_content": chunk})] if isinstance(chunk, str) and chunk else []
    if ev == "output_text_delta":
        chunk = obj.get("delta")
        return [("output", {"response": chunk})] if isinstance(chunk, str) and chunk else []
    if ev == "tool_call_delta":
        return [("output", {"tool_calls": [tool_acc.feed(obj)]})]
    if ev == "token_usage":
        return [("token_usage", _token_usage_event(obj))]
    if ev == "request_completion":
        status = str(obj.get("status") or "").strip().lower()
        if status and status not in ("completed", "success", "stop"):
            return [("error", {"code": obj.get("code") or 500,
                               "message": f"v5 request {status}"})]
        return [("done", {"finish_reason": obj.get("finish_reason") or "stop"})]
    if ev == "error":
        return [("error", {
            "code": obj.get("code") or 500,
            "message": obj.get("message") or obj.get("error") or "v5 upstream error",
        })]
    return []


def _iter_sse_lines(source: Any) -> Iterator[str]:
    """把「可迭代的行」或「有 read1/read 的响应对象」统一成逐行文本流。"""
    if hasattr(source, "read1") or hasattr(source, "read"):
        buf = b""
        reader = getattr(source, "read1", None) or getattr(source, "read", None)
        while True:
            chunk = reader(65536)
            if not chunk:
                break
            buf += chunk if isinstance(chunk, bytes) else chunk.encode("utf-8", "replace")
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                yield line.decode("utf-8", "replace")
        if buf:
            yield buf.decode("utf-8", "replace")
        return
    for raw in source:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        yield raw


def iter_v5_sse(lines: Any) -> Iterator[tuple[str, dict[str, Any]]]:
    """读一行一行文本（str/bytes 或响应对象），产出 ``(event, obj)`` 原始事件。"""
    event = ""
    data: list[str] = []
    for raw in _iter_sse_lines(lines):
        s = raw.rstrip("\r\n")
        if s.startswith("event:"):
            event = s[6:].strip()
        elif s.startswith("data:"):
            data.append(s[5:].strip())
        elif s == "":
            if event or data:
                payload = "\n".join(data)
                try:
                    obj = json.loads(payload) if payload else {}
                except ValueError:
                    obj = {}
                if not isinstance(obj, dict):
                    obj = {}
                yield event, obj
            event = ""
            data = []
    if event or data:
        payload = "\n".join(data)
        try:
            obj = json.loads(payload) if payload else {}
        except ValueError:
            obj = {}
        if not isinstance(obj, dict):
            obj = {}
        yield event, obj


# ───────────────────────── HTTP：流式 + 非流式 ─────────────────────────


def _v5_request(
    body: dict[str, Any], work: dict[str, Any], region_key: str, stream: bool,
) -> urllib.request.Request:
    region = resolve_trae_region(region_key)
    url = f"{region.chat_base}{V5_GENERATE_PATH}"
    headers = v5_headers(work)
    if not stream:
        headers["Accept"] = "application/json"
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    return urllib.request.Request(url, data=payload, headers=headers, method="POST")


def stream_v5_events(
    native_msgs: list[dict[str, Any]],
    model: str,
    tools: list[dict[str, Any]] | None = None,
    stop: Any = None,
    *,
    max_mode: bool = False,
) -> Iterator[tuple[str, dict[str, Any]]]:
    """v5 真流式事件源：产出与 ``native_tools._stream_native_chat_events`` 同形的事件。

    上游 v5 只支持流式（SSE），语义同 ``llm_utils_chat`` 原生通道：``output`` /
    ``token_usage`` / ``done`` / ``error``。错误 → 以 HTTPException 抛出
    （401/403/429 走 provider failover；其余 502）。
    """
    work, region_key = _resolve_account()
    if region_key != "cn":
        raise HTTPException(status_code=502, detail="v5/generate 仅支持 CN 区域")
    trae_model = map_model_for(region_key, model)
    agent_type = v5_agent_type(trae_model)
    # Max 模式与 max_mode.effective_window 同一决策点：max_mode=True 时注入
    # run_context.agent.mode_type=2（官方客户端 Max 档的枚举值），否则不传该字段。
    mode_type = V5_MODE_TYPE_MAX if max_mode else None
    body, full_to_orig = build_v5_body(native_msgs, trae_model, tools,
                                       agent_type=agent_type, mode_type=mode_type)
    request = _v5_request(body, work, region_key, stream=True)

    read_timeout = max(float(TRAE_SEMANTIC_TIMEOUT) + 5.0, 30.0)
    last_error: Exception | None = None
    flipped = False
    for attempt in range(1, _WORK_CHAT_MAX_ATTEMPTS + 1):
        attempt_meta = start_attempt(
            transport="native_v5", request_id=body["turn"]["user_message_id"],
            session_id=body["turn"]["session_id"], model=trae_model,
            max_mode=max_mode, endpoint="v5_generate")
        try:
            resp = urllib.request.urlopen(request, timeout=read_timeout)
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:2000]
            finish_attempt(attempt_meta, outcome=f"http_{e.code}")
            # 400 参数拒绝：两种独立触发，按顺序各试一次——**每个分支各只能
            # continue 一次**（`mode_type is not None` / `flipped` 两个 bool
            # 各自保证，不依赖 `_WORK_CHAT_MAX_ATTEMPTS` 调多大；组合最多
            # 1 初始 + 1 去 mode_type + 1 flip remote = 3 次，不会死循环）：
            #
            # 1) mode_type=2 被拒 → 去掉 mode_type（不只是 max 档，参数本身不认）。
            #    独立于下面 lite→remote 的翻转：一个管字段、一个管 agent_type。
            # 2) 500 V5 request failed / 400 参数拒绝：某些模型
            #    （deepseek-v4.1-flash-1214、doubao-seed-2.2-turbo）在
            #    solo_agent_lite 下必 500，翻 solo_agent_remote 即通；只在还没翻
            #    过、且当前是 lite 时翻一次并记住胜出者。
            if e.code == 400 and mode_type is not None:
                log.info("Trae v5 %s rejected mode_type=%s (HTTP 400), retry without it",
                         trae_model, mode_type)
                mode_type = None
                body, full_to_orig = build_v5_body(native_msgs, trae_model, tools,
                                                   agent_type=agent_type,
                                                   mode_type=mode_type)
                request = _v5_request(body, work, region_key, stream=True)
                continue
            can_flip = (
                not flipped and agent_type == "solo_agent_lite"
                and e.code in (400, 500)
            )
            if can_flip:
                flipped = True
                alt = "solo_agent_remote"
                log.info("Trae v5 %s on %s (HTTP %s), retry with %s",
                         trae_model, agent_type, e.code, alt)
                agent_type = alt
                body, full_to_orig = build_v5_body(native_msgs, trae_model, tools,
                                                   agent_type=alt,
                                                   mode_type=mode_type)
                request = _v5_request(body, work, region_key, stream=True)
                continue
            if e.code in (401, 403, 429):
                raise HTTPException(status_code=e.code,
                                    detail=f"trae v5 generate failed: {e.code} {detail}") from None
            raise HTTPException(status_code=502,
                                detail=f"trae v5 generate failed: {e.code} {detail}") from None
        except Exception as e:  # noqa: BLE001 — 连接级瞬态，可重试
            last_error = e
            finish_attempt(attempt_meta, outcome="network_error")
            if attempt < _WORK_CHAT_MAX_ATTEMPTS:
                log.warning("Trae v5 stream attempt %d/%d failed (%s: %s), retrying",
                            attempt, _WORK_CHAT_MAX_ATTEMPTS, type(e).__name__, e)
                continue
            raise HTTPException(
                status_code=502,
                detail=f"trae v5 stream failed after {_WORK_CHAT_MAX_ATTEMPTS} attempts: {last_error}") from None
        tool_acc = _ToolCallAccum(full_to_orig)
        saw_error = False
        seen_semantic = False
        try:
            for event, obj in iter_v5_sse(resp):
                if stop is not None and stop.is_set():
                    finish_attempt(attempt_meta, outcome="cancelled")
                    return
                for out_event, out_data in translate_v5_event(event, obj, tool_acc):
                    if out_event == "error":
                        saw_error = True
                    if out_event == "output" and (
                        out_data.get("reasoning_content") or out_data.get("response")
                        or out_data.get("tool_calls")
                    ):
                        seen_semantic = True
                    yield out_event, out_data
            finish_attempt(attempt_meta,
                           outcome="response" if not saw_error and seen_semantic else "upstream_error")
            if not saw_error and seen_semantic:
                mark_final_success(attempt_meta)
                _remember_agent_type(trae_model, agent_type)
            return
        except Exception:
            finish_attempt(attempt_meta, outcome="network_error")
            raise
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass


def send_v5_chat(
    native_msgs: list[dict[str, Any]],
    model: str,
    tools: list[dict[str, Any]] | None = None,
    *,
    max_mode: bool = False,
) -> str:
    """v5 非流式：把整条 SSE 读完，再拼回内部 SSE 文本（``_parse_sse`` 可吃）。

    返回的是 buddy-proxy 内部约定的 SSE 文本（``event: output`` / ``token_usage``
    / ``done`` / ``error``），而不是 v5 原生帧 —— 上层 ``_parse_sse``、聚合、
    错误分类都是照那套写的。
    """
    events = list(stream_v5_events(native_msgs, model, tools, max_mode=max_mode))
    parts: list[str] = []
    tool_slots: dict[int, dict[str, str]] = {}
    for event, data in events:
        if event == "output" and data.get("tool_calls"):
            # stream_v5_events 已把 tool_calls 翻译成增量（每条只带片段）；
            # 非流式要把同一 index 的片段拼回完整调用。
            for tc in data["tool_calls"]:
                try:
                    idx = int(tc.get("index") or 0)
                except (TypeError, ValueError):
                    idx = 0
                slot = tool_slots.setdefault(
                    idx, {"id": "", "name": "", "arguments": ""})
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fc = tc.get("function_call") or {}
                if fc.get("name"):
                    slot["name"] = fc["name"]
                if fc.get("arguments"):
                    slot["arguments"] += fc["arguments"]
            continue
        parts.append("event: " + event)
        parts.append("data: " + json.dumps(data, ensure_ascii=False))
        parts.append("")
    final_calls = [
        {"index": i, "id": s["id"] or f"call_{i}", "type": "function",
         "function_call": {"name": s["name"], "arguments": s["arguments"]}}
        for i, s in sorted(tool_slots.items())
    ]
    if final_calls:
        parts.append("event: output")
        parts.append("data: " + json.dumps({"tool_calls": final_calls}, ensure_ascii=False))
        parts.append("")
    return "\n".join(parts)
