"""trae work failover 薄壳单测（CooldownTracker 公共模块的 trae 封装）。

覆盖：mark_cooldown / clear_cooldown / cooldown_left / available_accounts /
cooldown_report / accounts_status 字段口径（uid/nickname）。conftest 已隔离
TRAE_WORK_STATE_DIR / TRAE_WORK_CRED_PATH。
"""
from __future__ import annotations

import time

import pytest

from buddy_proxy.trae import failover
from buddy_proxy.trae.credentials import save_account_cred


def _cred(uid: str, nickname: str = "T") -> dict:
    return {
        "uid": uid, "nickname": nickname,
        "access_token": f"at-{uid}", "refresh_token": f"rt-{uid}",
        "expires_at": int(time.time()) + 3600,
        "machine_id": "m", "device_id": "d", "api_host": "h",
        "enterprise_id": "",
    }


@pytest.fixture(autouse=True)
def _clear_cooldowns():
    failover._cooldowns.clear()
    yield
    failover._cooldowns.clear()


def test_mark_and_left_account_kind():
    failover.mark_cooldown("a1")
    left, kind = failover.cooldown_left("a1")
    assert kind == "account"
    assert 0 < left <= failover._ACCOUNT_COOLDOWN_S


def test_mark_quota_kind():
    failover.mark_cooldown("a1", quota=True)
    _left, kind = failover.cooldown_left("a1")
    assert kind == "quota"


def test_retry_after_override():
    got = failover.mark_cooldown("a1", quota=True, retry_after="120")
    assert got == 120.0


def test_clear_cooldown():
    failover.mark_cooldown("a1")
    assert failover.cooldown_left("a1")[0] > 0
    failover.clear_cooldown("a1")
    assert failover.cooldown_left("a1") == (0.0, "")


def test_available_accounts_excludes_cooling():
    r1 = save_account_cred(_cred("u1", "Alice"))
    r2 = save_account_cred(_cred("u2", "Bob"))
    failover.mark_cooldown(r1.id)
    avail = failover.available_accounts()
    assert [a.id for a in avail] == [r2.id]


def test_available_accounts_all():
    r1 = save_account_cred(_cred("u1", "Alice"))
    r2 = save_account_cred(_cred("u2", "Bob"))
    avail = failover.available_accounts()
    assert [a.id for a in avail] == [r1.id, r2.id]


def test_cooldown_report_lists_only_cooling():
    save_account_cred(_cred("u1", "Alice"))
    save_account_cred(_cred("u2", "Bob"))
    failover.mark_cooldown("u1", quota=True)
    got = failover.cooldown_report()
    assert "u1" in got and "额度" in got
    assert "u2" not in got


def test_accounts_status_fields():
    save_account_cred(_cred("u1", "Alice"))
    st = failover.accounts_status()
    assert st["enabled"] is True
    accts = st["accounts"]
    assert len(accts) == 1
    a = accts[0]
    assert a["id"] == "u1"
    assert a["uid"] == "u1"
    assert a["nickname"] == "Alice"
    assert a["index"] == 1
    assert a["token"] == "ok"
    assert a["cooling"] == []
    assert a["hours_left"] is not None


def test_accounts_status_reflects_cooling():
    save_account_cred(_cred("u1", "Alice"))
    failover.mark_cooldown("u1", quota=True)
    a = failover.accounts_status()["accounts"][0]
    assert len(a["cooling"]) == 1
    assert a["cooling"][0]["kind"] == "quota"


def test_accounts_status_empty():
    st = failover.accounts_status()
    assert st["enabled"] is False
    assert st["accounts"] == []


def test_cooldowns_is_live_reference():
    # 薄壳：_cooldowns 是 tracker 内部 dict 的活引用，测试/外部可直接清
    assert failover._cooldowns is failover._tracker._cooldowns
    failover.mark_cooldown("a1")
    assert "a1" in failover._cooldowns
    failover._cooldowns.clear()
    assert failover.cooldown_left("a1") == (0.0, "")


# -- 凭据失效的长期标记（2026-12 实报：8 个失效号每轮请求都先撞一遍）----------


def test_mark_cred_invalid_excludes_account_until_ttl():
    r1 = save_account_cred(_cred("u1", "Alice"))
    r2 = save_account_cred(_cred("u2", "Bob"))
    left = failover.mark_cred_invalid(r1.id, reason="缺少 refresh_token")
    assert left == failover._CRED_INVALID_COOLDOWN_S
    assert failover.cred_invalid_left(r1.id) > 0
    assert [a.id for a in failover.available_accounts()] == [r2.id]
    # 分类是 cred（不是普通 account/quota 冷却）
    assert failover.cooldown_left(r1.id)[1] == "cred"


def test_cred_invalid_expires_back_to_candidates():
    """TTL 到期后要能重新探测，不是永久拉黑。"""
    r1 = save_account_cred(_cred("u1", "Alice"))
    failover.mark_cred_invalid(r1.id)
    # 把到期时刻拨到过去（_cooldowns 是 tracker 内部 dict 的活引用）
    until, kind = failover._cooldowns[r1.id]
    failover._cooldowns[r1.id] = (until - failover._CRED_INVALID_COOLDOWN_S - 10, kind)
    assert failover.cred_invalid_left(r1.id) == 0.0
    assert [a.id for a in failover.available_accounts()] == [r1.id]


def test_accounts_status_marks_cred_invalid():
    save_account_cred(_cred("u1", "Alice"))
    failover.mark_cred_invalid("u1")
    a = failover.accounts_status()["accounts"][0]
    assert a["cred_invalid"] is True
    assert a["cooling"][0]["kind"] == "cred"


def test_cred_invalid_persists_across_tracker_restart(tmp_path, monkeypatch):
    """重启后不把失效号重新拉进候选：cred 失效（6h）要落盘并跨实例恢复。"""
    import pathlib

    from buddy_proxy.core.account_failover import CooldownTracker

    monkeypatch.setenv("TRAE_WORK_STATE_DIR", str(tmp_path / "trae"))
    state = pathlib.Path(tmp_path / "trae" / "failover_state.json")
    t1 = CooldownTracker(extra_kinds={"cred": failover._CRED_INVALID_COOLDOWN_S},
                         persist_path=lambda: state, persist=True)
    t1.mark("u1", kind="cred")
    assert state.exists()
    t2 = CooldownTracker(extra_kinds={"cred": failover._CRED_INVALID_COOLDOWN_S},
                         persist_path=lambda: state, persist=True)
    left, kind = t2.left("u1")
    assert kind == "cred" and 0 < left <= failover._CRED_INVALID_COOLDOWN_S + 1


def test_saving_cred_clears_cred_invalid_mark():
    """重登同一账号（save_account_cred upsert）要解除失效标记，立刻回到候选。"""
    ref = save_account_cred(_cred("u1", "Alice"))
    failover.mark_cred_invalid(ref.id)
    assert failover.available_accounts() == []
    fresh = _cred("u1", "Alice")
    fresh["access_token"] = "at-new"
    save_account_cred(fresh)
    assert failover.cred_invalid_left(ref.id) == 0.0
    assert [a.id for a in failover.available_accounts()] == [ref.id]


def test_saving_cred_does_not_clear_quota_cooldown():
    """重登只清 cred 失效标记；quota（429 额度耗尽）冷却不受影响。"""
    ref = save_account_cred(_cred("u1", "Alice"))
    failover.mark_cred_invalid(ref.id)
    failover.mark_cooldown(ref.id, quota=True)
    assert failover.cooldown_left(ref.id)[1] == "quota"
    fresh = _cred("u1", "Alice")
    fresh["access_token"] = "at-new"
    save_account_cred(fresh)
    assert failover.cooldown_left(ref.id)[1] == "quota"
