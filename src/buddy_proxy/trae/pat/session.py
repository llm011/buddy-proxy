"""PAT-only explicit session affinity; never rotates new sessions or persists IDs."""
from __future__ import annotations

import hashlib
import threading
import time
from collections import OrderedDict
from typing import Sequence

from buddy_proxy.core.load_balance import current_session_key

from .config import PatProfile

SESSION_TTL_S = 6 * 3600.0
MAX_SESSIONS = 4096
_lock = threading.Lock()
_bindings: OrderedDict[tuple[str, str, str], tuple[str, float]] = OrderedDict()


def _prune(now: float) -> None:
    for key, (_, touched) in list(_bindings.items()):
        if now - touched >= SESSION_TTL_S:
            del _bindings[key]
    while len(_bindings) > MAX_SESSIONS:
        _bindings.popitem(last=False)


class SessionBinding:
    def __init__(self, profiles: Sequence[PatProfile], model: str) -> None:
        sid = current_session_key()
        self.key = ("traepat", model, hashlib.sha256(sid.encode()).hexdigest()) if sid else None
        self.preferred: str | None = None
        if self.key is None:
            return
        now = time.monotonic()
        with _lock:
            _prune(now)
            existing = _bindings.get(self.key)
            # Claim before pacing, not after the response: concurrent first turns must
            # share the same primary even when one consumes its last window slot.
            # An unavailable old binding stays intact until a backup really succeeds.
            self.preferred = existing[0] if existing else profiles[0].cache_key
            _bindings[self.key] = (self.preferred, now)
            _bindings.move_to_end(self.key)
            _prune(now)

    def success(self, profile: PatProfile) -> None:
        if self.key is None:
            return
        now = time.monotonic()
        with _lock:
            current = _bindings.get(self.key)
            # A slower old-primary request must not undo another turn's successful
            # failover. Only the binding observed at selection may be replaced.
            if current is not None and current[0] != self.preferred:
                return
            _bindings[self.key] = (profile.cache_key, now)
            _bindings.move_to_end(self.key)
            _prune(now)


def _reset_for_tests() -> None:
    with _lock:
        _bindings.clear()
