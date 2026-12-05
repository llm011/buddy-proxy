"""CodeBuddy 登录态来自多账号 store，且按 CN / global 隔离。"""

from __future__ import annotations

import time

import pytest

from buddy_proxy.codebuddy_provider import credentials as creds
from buddy_proxy.codebuddy_provider.health import account_health
from buddy_proxy.codebuddy_provider.provider import CodeBuddyProvider
from buddy_proxy.codebuddy_provider.intl_provider import CodeBuddyIntlProvider


def _cred(**over):
    cred = {
        "token": "secret-access-value",
        "refresh_token": "secret-refresh-value",
        "expires_at_ms": int((time.time() + 3600) * 1000),
    }
    cred.update(over)
    return cred


def test_account_health_counts_multiple_accounts_without_exposing_secrets(monkeypatch):
    refs = [
        creds.AccountRef(id=f"u{i}", uid=f"u{i}", nickname=f"n{i}",
                         priority=i, added_at=1)
        for i in range(3)
    ]
    loaded = {
        "u0": _cred(),
        "u1": _cred(refresh_token="", expires_at_ms=0),
        "u2": _cred(expires_at_ms=int((time.time() - 3600) * 1000)),
    }
    monkeypatch.setattr(creds, "list_accounts", lambda: refs)
    monkeypatch.setattr(creds, "load_account_cred", loaded.get)
    got = account_health("cn")

    assert got == {
        "authenticated": True,
        "token_valid": True,
        "accounts_total": 3,
        "accounts_usable": 3,
        "accounts_token_valid": 2,
        "accounts_refreshable": 2,
    }
    assert "secret-access-value" not in repr(got)
    assert "secret-refresh-value" not in repr(got)


def test_provider_health_uses_its_own_region(monkeypatch):
    cn = creds.AccountRef(id="cn1", uid="cn1", nickname="cn",
                          priority=0, added_at=1, region="cn")
    intl = creds.AccountRef(id="intl1", uid="intl1", nickname="intl",
                            priority=1, added_at=1, region="global")
    monkeypatch.setattr(creds, "list_accounts", lambda: [cn, intl])
    monkeypatch.setattr(creds, "load_account_cred", lambda aid: _cred())

    assert CodeBuddyProvider().health()["accounts_total"] == 1
    assert CodeBuddyIntlProvider().health()["accounts_total"] == 1


def test_account_health_empty_store_is_logged_out():
    assert account_health("cn") == {
        "authenticated": False,
        "token_valid": False,
        "accounts_total": 0,
        "accounts_usable": 0,
        "accounts_token_valid": 0,
        "accounts_refreshable": 0,
    }


@pytest.mark.parametrize("ttl_ms, refresh_token, expected_access_valid, expected_usable", [
    (None, "secret-refresh-value", True, True),
    (3600_000, "secret-refresh-value", True, True),
    (-3600_000, "secret-refresh-value", False, True),
    (-3600_000, "", False, False),
])
def test_expired_access_token_with_refresh_token_remains_usable(
        monkeypatch, ttl_ms, refresh_token, expected_access_valid, expected_usable):
    # 时间必须在用例执行时算：pytest 参数在收集时求值，写死「60ms 后过期」
    # 会在三分多钟的全量套件里变成过期数据，把边界测试变成随机失败。
    cred = _cred(refresh_token=refresh_token)
    if ttl_ms is not None:
        cred["expires_at_ms"] = int(time.time() * 1000) + ttl_ms
    ref = creds.AccountRef(id="u1", uid="u1", nickname="n1",
                           priority=0, added_at=1)
    monkeypatch.setattr(creds, "list_accounts", lambda: [ref])
    monkeypatch.setattr(creds, "load_account_cred", lambda aid: cred)
    got = account_health("cn")
    # token_valid 表示「可继续使用」，过期但能刷新的账号仍为 True；
    # accounts_token_valid 才是此刻 access token 本身未过期。
    assert got["token_valid"] is expected_usable
    assert got["accounts_usable"] == expected_usable
    assert got["accounts_token_valid"] == int(expected_access_valid)
    assert got["accounts_refreshable"] == int(bool(refresh_token))
