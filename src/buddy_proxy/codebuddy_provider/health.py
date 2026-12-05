"""CodeBuddy 登录态：默认通道与海外版共用的纯本地账号健康摘要。

多账号改造后，转发读取的是多账号 store，而不是进程启动时加载的旧
``state.client.session``。三个 UI/探活入口必须读同一份 store，否则会出现
「额度页账号正常、模型页却未登录」这种自相矛盾的状态。
"""

from __future__ import annotations

import time
from typing import Any

from . import credentials as creds


def account_health(region: str = "cn") -> dict[str, Any]:
    """当前区的本地登录态；不触网、不返回 token / refresh_token。

    ``authenticated`` 只表示有可读取的凭据；access token 过期但 refresh token
    还在时仍算已登录（转发会在 ``ensure_account_token`` 里自动刷新）。
    """
    accounts = [a for a in creds.list_accounts() if a.region == region]
    total = len(accounts)
    unexpired = 0
    refreshable = 0
    usable = 0
    for account in accounts:
        cred = creds.load_account_cred(account.id) or {}
        expires = int(cred.get("expires_at_ms") or 0)
        token_ok = bool(cred.get("token")) and (
            not expires or expires > int(time.time() * 1000)
        )
        can_refresh = bool(cred.get("refresh_token"))
        unexpired += int(token_ok)
        refreshable += int(can_refresh)
        usable += int(token_ok or can_refresh)
    return {
        "authenticated": total > 0,
        "token_valid": usable > 0,
        "accounts_total": total,
        "accounts_usable": usable,
        "accounts_token_valid": unexpired,
        "accounts_refreshable": refreshable,
    }
