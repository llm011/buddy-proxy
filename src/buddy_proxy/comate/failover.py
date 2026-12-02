"""Comate 多账号稳定主备与短冷却。"""

from __future__ import annotations

import logging

from ..core.account_failover import CooldownTracker, diagnose_available
from . import credentials

log = logging.getLogger(__name__)
_tracker = CooldownTracker()


def available_accounts() -> list[credentials.ComateCredential]:
    accounts = credentials.candidates()
    out = [a for a in accounts if cooldown_left(a.account_id)[0] <= 0]
    diagnose_available("comate", _tracker, [a.account_id for a in accounts],
                       [a.account_id for a in out], log=log)
    return out


def mark_cooldown(account_id: str, *, quota: bool = False) -> None:
    _tracker.mark(account_id, kind="quota" if quota else "account", log=log)


def clear_cooldown(account_id: str) -> None:
    _tracker.clear(account_id)


def cooldown_left(account_id: str) -> tuple[float, str]:
    return _tracker.left(account_id)


def accounts_status() -> list[dict[str, object]]:
    accounts = credentials.describe_state()["accounts"]
    for account in accounts:
        left, kind = cooldown_left(account["id"])
        account.update({"cooling": left > 0, "kind": kind if left else "",
                        "minutes_left": round(left / 60, 1) if left else 0})
    return accounts
