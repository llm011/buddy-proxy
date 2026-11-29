"""CodeArts 账号级短期冷却；签到错误不进入这里。"""

from __future__ import annotations

import time
from typing import Any

from ..core.account_failover import CooldownTracker, diagnose_available
from .credentials import list_accounts, load_account_cred, token_expiry_epoch

_tracker = CooldownTracker()


def available_accounts():
    accounts = list_accounts()
    out = [a for a in accounts if _tracker.left(a.id)[0] <= 0]
    diagnose_available("codearts", _tracker, accounts, out)
    return out


def mark_cooldown(account_id: str, *, quota: bool = False, retry_after: str | None = None,
                  reason: str = "") -> float:
    return _tracker.mark(account_id, kind="quota" if quota else "account",
                         retry_after=retry_after, reason=reason)


def clear_cooldown(account_id: str) -> None:
    _tracker.clear(account_id)


def cooldown_report() -> str:
    return _tracker.report([a.id for a in list_accounts()])


def accounts_status() -> dict[str, Any]:
    items = []
    for index, account in enumerate(list_accounts(), 1):
        cred = load_account_cred(account.id) or {}
        expiry = token_expiry_epoch(cred)
        left, kind = _tracker.left(account.id)
        items.append({
            "id": account.id,
            "name": account.alias or account.name or account.id,
            "label": account.alias or account.name or account.id,
            "alias": account.alias,
            "index": index,
            "user_id": cred.get("user_id") or "",
            "auto_renew": bool(cred.get("refresh_token") and cred.get("dpop_private_key")),
            "expires_at": expiry or None,
            "hours_left": max(round((expiry - time.time()) / 3600, 1), 0) if expiry else None,
            "cooling": ([{"kind": kind, "minutes_left": round(left / 60, 1)}] if left else []),
        })
    return {"enabled": bool(items), "accounts": items}
