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


def _session_id(account_id: str, contents: list[dict[str, Any]]) -> str:
    first_text = ""
    for content in contents:
        if content.get("role") != "user":
            continue
        for part in content.get("parts") or []:
            if not isinstance(part, dict) or not part.get("text"):
                continue
            text = str(part["text"])
            if text.startswith("<system-instructions>"):
                continue
            first_text = text
            break
        if first_text:
            break
    seed = first_text or json.dumps(contents, ensure_ascii=False, sort_keys=True)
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
