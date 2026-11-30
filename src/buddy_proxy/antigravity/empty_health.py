"""按账号、模型记录连续空流；与额度和账号黑名单状态隔离。"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any

_EMPTY_THRESHOLD = 2
_EMPTY_COOLDOWN_S = 120.0
_lock = threading.Lock()
_states: dict[tuple[str, str], _State] = {}


@dataclass
class _State:
    consecutive: int = 0
    until: float = 0.0


def available_accounts(accounts: list[Any], model: str) -> list[Any]:
    now = time.monotonic()
    with _lock:
        return [
            acct for acct in accounts
            if _states.get((acct.id, model), _State()).until <= now
        ]


def record_empty(account_id: str, model: str) -> int:
    key = (account_id, model)
    with _lock:
        state = _states.setdefault(key, _State())
        state.consecutive += 1
        if state.consecutive >= _EMPTY_THRESHOLD:
            state.until = time.monotonic() + _EMPTY_COOLDOWN_S
        return state.consecutive


def record_success(account_id: str, model: str) -> None:
    with _lock:
        _states.pop((account_id, model), None)


def cooldown_report(model: str) -> str:
    now = time.monotonic()
    with _lock:
        parts = [
            f"{account_id} 的 {model} 连续空流降权剩 {max(1, round((state.until - now) / 60))}min"
            for (account_id, state_model), state in _states.items()
            if state_model == model and state.until > now
        ]
    return "；".join(parts)
