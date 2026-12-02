"""Comate 服务端会话与 OpenAI 全历史之间的 hash 链映射。"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from .translate import text_of


def _norm(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def canon_message(message: dict[str, Any]) -> str:
    role = message.get("role")
    if role == "assistant":
        calls = ",".join(f"{c.get('id')}:{(c.get('function') or {}).get('name', '')}"
                         for c in message.get("tool_calls") or [])
        return f"assistant|{_norm(text_of(message.get('content')))}|{calls}"
    if role == "tool":
        return f"tool|{message.get('tool_call_id', '')}|{_norm(text_of(message.get('content')))}"
    if role == "function":
        return f"function|{message.get('name', '')}|{_norm(text_of(message.get('content')))}"
    return f"{role}|{_norm(text_of(message.get('content')))}"


def session_scope(license_value: str, system: str, tools: Any, model: str) -> str:
    # license 仅以二次 hash 进入键，model/system/tools 改动都强制新会话。
    canonical_tools = json.dumps(tools or [], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return _sha("|".join((_sha(f"comate-license:{license_value}"), _sha(_norm(system)),
                          _sha(canonical_tools), _sha(model))))


def chain_hashes(scope: str, messages: list[dict[str, Any]]) -> list[str]:
    hashes = [scope]
    for message in messages:
        hashes.append(extend_hash(hashes[-1], message))
    return hashes


def extend_hash(previous: str, message: dict[str, Any]) -> str:
    return _sha(f"{previous}\n{canon_message(message)}")


def reply_message(text: str, calls: list[dict[str, Any]]) -> dict[str, Any]:
    return {"role": "assistant", "content": text, "tool_calls": [
        {"id": c["id"], "function": {"name": c["name"]}} for c in calls
    ]}


@dataclass
class SessionEntry:
    conversation_id: str
    task_id: str
    pending_native: dict[str, dict[str, Any]] = field(default_factory=dict)
    call_names: dict[str, str] = field(default_factory=dict)
    carry_results: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Continuation:
    entry: SessionEntry
    delta: list[dict[str, Any]]


class SessionStore:
    def __init__(self, ttl: float = 1800, max_entries: int = 200):
        self.ttl = ttl
        self.max_entries = max_entries
        self._items: OrderedDict[str, tuple[float, SessionEntry]] = OrderedDict()

    def _live(self, key: str) -> SessionEntry | None:
        item = self._items.get(key)
        if not item:
            return None
        if time.monotonic() - item[0] > self.ttl:
            self._items.pop(key, None)
            return None
        return item[1]

    def has(self, key: str) -> bool:
        return self._live(key) is not None

    def take(self, key: str) -> SessionEntry | None:
        if self._live(key) is None:
            return None
        # take-on-use：重试同一请求不会重复追加上游已收到的增量。
        return self._items.pop(key)[1]

    def set(self, key: str, entry: SessionEntry) -> None:
        self._items.pop(key, None)
        self._items[key] = (time.monotonic(), entry)
        while len(self._items) > self.max_entries:
            self._items.popitem(last=False)

    def clear(self, scope: str = "") -> None:
        # 当前 scope 对应的 chain hash 都以它开头；只清理目标账号的会话。
        if not scope:
            self._items.clear()
            return
        for key in [key for key in self._items if key.startswith(scope)]:
            self._items.pop(key, None)


def find_continuation(store: SessionStore, hashes: list[str], messages: list[dict[str, Any]]) -> Continuation | None:
    for index in range(len(messages) - 1, 0, -1):
        if messages[index - 1].get("role") != "assistant" or not store.has(hashes[index]):
            continue
        delta = messages[index:]
        if not delta or any(m.get("role") not in ("user", "tool", "function") for m in delta):
            return None
        entry = store.take(hashes[index])
        return Continuation(entry, delta) if entry else None
    return None


def build_delta(delta: list[dict[str, Any]], pending_native: dict[str, dict[str, Any]] | None = None,
                call_names: dict[str, str] | None = None,
                carry_results: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    pending_native = pending_native or {}
    call_names = call_names or {}
    results = list(carry_results or [])
    lines: list[str] = []
    users: list[str] = []
    for message in delta:
        role = message.get("role")
        call_id = str(message.get("tool_call_id") or "")
        text = text_of(message.get("content"))
        if role == "tool" and call_id in pending_native:
            pending = pending_native[call_id]
            results.append({"id": call_id, "name": pending["name"], "success": True,
                            "params": pending.get("params") or {}, "message": text})
        elif role in ("tool", "function"):
            name = str(message.get("name") or call_names.get(call_id) or "")
            lines.append(f'<tool_result id="{call_id}" name="{name}">\n{text}\n</tool_result>')
        elif role == "user":
            users.append(text)
    query = "\n".join(lines + users)
    if lines and not users:
        query += "\n\nContinue: use the tool results above to proceed with the task."
    return {"query": query, "toolUseResults": results,
            "isUserQuery": bool(query), "isFirstQuery": False}
