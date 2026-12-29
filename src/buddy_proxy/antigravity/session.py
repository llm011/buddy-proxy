"""把同一账号的同一段对话关联成 Antigravity 原生 agent 会话。"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

_MAX_SESSIONS = 4096
_lock = threading.Lock()
_sessions: OrderedDict[tuple[str, str], _Session] = OrderedDict()


@dataclass
class _Session:
    cascade: str
    trajectory: str
    last_millis: int = 0


def _part_summary(part: dict[str, Any]) -> Any:
    """把非文本 part 规整成不含后续历史、可跨轮稳定哈希的摘要。"""
    inline = part.get("inlineData") or part.get("inline_data")
    if isinstance(inline, dict):
        data = str(inline.get("data") or "")
        data_hash = hashlib.sha256(data.encode("utf-8", errors="ignore")).hexdigest()[:16]
        return ["inlineData", str(inline.get("mimeType") or inline.get("mime_type") or ""), data_hash]
    file_data = part.get("fileData") or part.get("file_data")
    if isinstance(file_data, dict):
        return [
            "fileData",
            str(file_data.get("mimeType") or file_data.get("mime_type") or ""),
            str(file_data.get("fileUri") or file_data.get("file_uri") or ""),
        ]
    fn_resp = part.get("functionResponse") or part.get("function_response")
    if isinstance(fn_resp, dict):
        return [
            "functionResponse",
            str(fn_resp.get("name") or ""),
            str(fn_resp.get("id") or ""),
        ]
    raw = json.dumps(part, ensure_ascii=False, sort_keys=True)
    return ["other", hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]]


def _session_id(account_id: str, contents: list[dict[str, Any]]) -> str:
    seed = ""
    for content in contents:
        if content.get("role") != "user":
            continue
        non_sys_parts = [
            part for part in (content.get("parts") or [])
            if isinstance(part, dict)
            and not (
                part.get("text")
                and str(part["text"]).startswith("<system-instructions>")
            )
        ]
        if not non_sys_parts:
            continue
        for part in non_sys_parts:
            if part.get("text"):
                seed = str(part["text"])
                break
        if not seed:
            # 首轮无文本（纯图片 / fileData / 纯工具结果）：只取这一条 user 消息
            # 的稳定摘要，绝不回退到全量 contents（否则每多一轮 ID 全跳变）。
            seed = json.dumps(
                {"role": "user", "parts": [_part_summary(p) for p in non_sys_parts]},
                ensure_ascii=False,
                sort_keys=True,
            )
        break
    seed = seed or "empty-user-turn"
    digest = hashlib.sha256(
        f"{seed}\0{account_id}\0buddy-proxy:antigravity:content-session".encode()
    ).digest()
    return str(int.from_bytes(digest[:8], "big") & 0x7FFFFFFFFFFFFFFF)


def _progress(contents: list[dict[str, Any]]) -> tuple[int, int]:
    turns = 0
    results = 0
    for content in contents:
        generated = False
        for part in content.get("parts") or []:
            if not isinstance(part, dict):
                continue
            if "functionResponse" in part or "function_response" in part:
                results += 1
            elif content.get("role") == "model":
                generated = True
        if generated:
            turns += 1
    return turns, results


def apply_agent_envelope(
    envelope: dict[str, Any], *, account_id: str, model: str
) -> None:
    request = envelope["request"]
    contents = request.get("contents") or []
    session_id = _session_id(account_id, contents)
    request["sessionId"] = session_id
    key = (account_id, session_id)
    with _lock:
        session = _sessions.get(key)
        if session is None:
            session = _Session(cascade=str(uuid.uuid4()), trajectory=str(uuid.uuid4()))
            _sessions[key] = session
        _sessions.move_to_end(key)
        if len(_sessions) > _MAX_SESSIONS:
            _sessions.popitem(last=False)
        stamp = max(time.time_ns() // 1_000_000, session.last_millis + 1)
        session.last_millis = stamp

    turns, results = _progress(contents)
    last_step = turns + results
    envelope["requestId"] = (
        f"agent/{session.cascade}/{stamp}/{session.trajectory}/{last_step + 1}"
    )
    request["labels"] = {
        "cascade_id": session.cascade,
        "root_cascade_id": session.cascade,
        "trajectory_id": session.trajectory,
        "request_id": f"{session.trajectory}-{turns}",
        "last_step_index": str(last_step),
        "used_claude": str("claude" in model.lower()).lower(),
        "used_claude_conservative": "false",
        "used_non_gemini_model": str("gemini" not in model.lower()).lower(),
    }
