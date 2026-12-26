"""额度耗尽的账号自动调到顺位末尾（用户 2026-11-08 要求）。

## 需求

某个 codebuddy 账号额度用完后，在账号顺位里把它自动挪到最后——这样 failover
不会再优先打一个注定失败的号。

## 范围

**同一个 provider 内部**的账号之间调序（codebuddy 的 index.json priority），
不跨通道。`reorder_accounts(ids, region)` 只动本区账号，不影响 qoder / trae。

## 判定

某账号**所有包的剩余合计** <= ``_EXHAUSTED_REMAINING``（0.05）即算耗尽。
阈值与界面展示精度对齐：界面保留一位小数，剩 0.04 会渲染成「剩 0」，
若判空只认 ``<= 0``，用户会看到「剩 0」的账号还排在第一位。

## 必须守住的边界

- **查询失败的账号不动**：拿不到额度 ≠ 额度为 0。把网络抖动变成路由变化是
  最糟的失败模式。
- 其余账号保持相对顺序；多个耗尽账号按原顺序追加到末尾。
- 顺序没变就不写盘（额度查询是高频动作，无谓写盘会一直刷新 mtime）。
- 写盘失败只记日志，不影响额度返回。
"""

from __future__ import annotations

import pytest

from buddy_proxy.codebuddy_provider import credentials as creds
from buddy_proxy.codebuddy_provider import failover
from buddy_proxy.codebuddy_provider.provider import (
    _EXHAUSTED_REMAINING,
    CodeBuddyProvider,
)


def _cred(account_id: str, priority: int) -> dict:
    return {
        "account_id": account_id,
        "token": f"at-{account_id}",
        "refresh_token": f"rt-{account_id}",
        "expires_at_ms": 4_102_444_800_000,
        "uid": f"uid-{account_id}",
        "nickname": account_id,
        "enterprise_id": "ent-1",
        "domain": "https://copilot.tencent.com",
        "machine_id": f"mach-{account_id}",
        "source": "state",
        "priority": priority,
        "region": "cn",
    }


@pytest.fixture
def three_accounts(monkeypatch):
    """三个账号，顺位 a(0) / b(1) / c(2)。"""
    for i, aid in enumerate(("a", "b", "c")):
        creds.save_account_cred(_cred(aid, i))
    monkeypatch.setattr(failover, "_cooldowns", {})
    return ["a", "b", "c"]


def _order():
    return [a.id for a in creds.list_accounts() if a.region == "cn"]


def _fake_quota(monkeypatch, remaining: dict[str, float | None]):
    """让 _quota_one_account 按 id 返回额度；None = 查询失败（抛异常）。"""

    def fake(self, acct):
        value = remaining.get(acct.id)
        if value is None:
            raise RuntimeError("query failed")
        return ([{"label": "资源包", "used": 1.0, "total": 100.0,
                  "remaining": value, "percent": 1,
                  "reset_ts": None, "expire_ts": None, "unit": "credit"}], "pro")

    monkeypatch.setattr(CodeBuddyProvider, "_quota_one_account", fake)


def test_exhausted_account_moves_to_end(three_accounts, monkeypatch):
    """a 额度耗尽 → 排到最后，其余相对顺序不变。"""
    _fake_quota(monkeypatch, {"a": 0.0, "b": 500.0, "c": 300.0})
    CodeBuddyProvider().quota()
    assert _order() == ["b", "c", "a"]


def test_multiple_exhausted_keep_relative_order(three_accounts, monkeypatch):
    """a、c 都耗尽 → 按原顺序追加到末尾（a 在 c 前）。"""
    _fake_quota(monkeypatch, {"a": 0.0, "b": 500.0, "c": 0.0})
    CodeBuddyProvider().quota()
    assert _order() == ["b", "a", "c"]


def test_tiny_remaining_counts_as_exhausted(three_accounts, monkeypatch):
    """剩 0.04 会被界面显示成「剩 0」，必须同判为空。"""
    assert _EXHAUSTED_REMAINING >= 0.05
    _fake_quota(monkeypatch, {"a": 0.04, "b": 500.0, "c": 300.0})
    CodeBuddyProvider().quota()
    assert _order() == ["b", "c", "a"]


def test_failed_query_never_demotes(three_accounts, monkeypatch):
    """拿不到额度 ≠ 没有额度：查询失败的账号位置不变。"""
    _fake_quota(monkeypatch, {"a": None, "b": 500.0, "c": 300.0})
    CodeBuddyProvider().quota()
    assert _order() == ["a", "b", "c"], "a 查询失败不该被贬到末尾"


def test_no_change_means_no_write(three_accounts, monkeypatch):
    """顺序没变就不该重写 index.json（额度查询是高频动作）。"""
    _fake_quota(monkeypatch, {"a": 500.0, "b": 400.0, "c": 300.0})
    calls = []
    monkeypatch.setattr(creds, "reorder_accounts",
                        lambda *a, **k: calls.append((a, k)))
    CodeBuddyProvider().quota()
    assert calls == [], "顺序未变时不该写盘"


def test_already_demoted_is_idempotent(three_accounts, monkeypatch):
    """已经排好序时重复查询不再动它。"""
    _fake_quota(monkeypatch, {"a": 0.0, "b": 500.0, "c": 300.0})
    CodeBuddyProvider().quota()
    assert _order() == ["b", "c", "a"]

    calls = []
    monkeypatch.setattr(creds, "reorder_accounts",
                        lambda *a, **k: calls.append((a, k)))
    CodeBuddyProvider().quota()
    assert calls == [], "已是目标顺序，第二次不该再写"


def test_write_failure_does_not_break_quota(three_accounts, monkeypatch):
    """调序失败只记日志，额度结果照常返回。"""
    _fake_quota(monkeypatch, {"a": 0.0, "b": 500.0, "c": 300.0})

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(creds, "reorder_accounts", boom)
    out = CodeBuddyProvider().quota()
    assert out is not None and out["items"], "额度照常返回"
    assert _order() == ["a", "b", "c"], "写盘失败时顺序不变"


def test_single_account_no_reorder(monkeypatch):
    """单账号没有「调到最后」的概念，不该报错也不该写盘。"""
    creds.save_account_cred(_cred("only", 0))
    _fake_quota(monkeypatch, {"only": 0.0})
    calls = []
    monkeypatch.setattr(creds, "reorder_accounts",
                        lambda *a, **k: calls.append((a, k)))
    CodeBuddyProvider().quota()
    assert calls == []


def test_reorder_only_touches_codebuddy_accounts(three_accounts, monkeypatch):
    """调序范围是本 provider 的账号，不碰其它通道的账号库。"""
    _fake_quota(monkeypatch, {"a": 0.0, "b": 500.0, "c": 300.0})
    CodeBuddyProvider().quota()
    # codebuddy 的 index.json 里仍然只有这三个账号
    assert sorted(_order()) == ["a", "b", "c"]


def test_manual_reorder_sticks_across_quota_refresh(three_accounts, monkeypatch):
    """用户手动把已耗尽账号调到前面后，额度刷新不得再把它打回末尾。

    2026-12-19 实报：点 ▲ 把耗尽号上移「没反应」——重排接口会重查额度，旧逻辑
    每次都把耗尽号贬到末尾，响应回来位置纹丝不动，每次刷新还重来一遍。
    """
    _fake_quota(monkeypatch, {"a": 0.0, "b": 500.0, "c": 300.0})
    prov = CodeBuddyProvider()
    prov.quota()  # 首次观测：a 耗尽 → 自动调到末尾，并记录「已耗尽」
    assert _order() == ["b", "c", "a"]
    creds.reorder_accounts(["a", "b", "c"], "cn")  # 用户手动把 a 调回 #1
    prov.quota()
    assert _order() == ["a", "b", "c"], "已记过耗尽的号不能每次刷新都被贬回末尾"
    # 耗尽记录落盘：网关重启后也不该再把它打回去
    CodeBuddyProvider().quota()
    assert _order() == ["a", "b", "c"], "重启后仍应尊重用户手动顺位"


def test_failed_query_keeps_exhausted_record(three_accounts, monkeypatch):
    """查不到额度不等于恢复：别把之前的耗尽记录清掉，下次查到又当新耗尽贬一次。"""
    _fake_quota(monkeypatch, {"a": 0.0, "b": 500.0, "c": 300.0})
    prov = CodeBuddyProvider()
    prov.quota()
    creds.reorder_accounts(["a", "b", "c"], "cn")
    _fake_quota(monkeypatch, {"a": None, "b": 500.0, "c": 300.0})
    prov.quota()
    assert _order() == ["a", "b", "c"]
    _fake_quota(monkeypatch, {"a": 0.0, "b": 500.0, "c": 300.0})
    prov.quota()
    assert _order() == ["a", "b", "c"], "查询失败不该把耗尽记录清掉"


def test_recovered_then_exhausted_demotes_again(three_accounts, monkeypatch):
    """额度恢复后再耗尽属于新事件，应重新自动调到末尾。"""
    prov = CodeBuddyProvider()
    _fake_quota(monkeypatch, {"a": 0.0, "b": 500.0, "c": 300.0})
    prov.quota()
    assert _order() == ["b", "c", "a"]
    creds.reorder_accounts(["a", "b", "c"], "cn")
    _fake_quota(monkeypatch, {"a": 500.0, "b": 500.0, "c": 300.0})
    prov.quota()  # 恢复 → 清掉耗尽记录
    assert _order() == ["a", "b", "c"]
    _fake_quota(monkeypatch, {"a": 0.0, "b": 500.0, "c": 300.0})
    prov.quota()
    assert _order() == ["b", "c", "a"]


def test_quota_fetches_accounts_concurrently(three_accounts, monkeypatch):
    """各账号额度查询必须并发：串行 11 个号要 7s+，刷新/调顺位全卡在等待。"""
    import threading

    barrier = threading.Barrier(3, timeout=5)

    def fake(self, acct):
        barrier.wait()  # 串行时第一个永远等不到另外两个 → 超时失败
        return ([{"label": "资源包", "used": 1.0, "total": 100.0,
                  "remaining": 50.0, "percent": 1,
                  "reset_ts": None, "expire_ts": None, "unit": "credit"}], "pro")

    monkeypatch.setattr(CodeBuddyProvider, "_quota_one_account", fake)
    out = CodeBuddyProvider().quota()
    assert out is not None
    assert len(out["items"]) == 3
    assert all(not it.get("query_failed") for it in out["items"])


def test_quota_failure_emits_per_account_item_and_marks_cred_invalid(three_accounts, monkeypatch):
    """回归（2026-12 实报）：3 个号里 #2 refresh_token 被吊销（401 invalid_grant /
    12153）→ 额度面板应看到「#2 凭据失效」，账号管理弹窗不能还全绿。
    quota() 要给逐账号 ``query_failed`` 说明条（带序号前缀、cred_invalid），
    并把该账号标成「凭据失效」（accounts_status → cred_invalid true）。

    多账号时**不再插「N/M 个账号取不到额度（#2）」汇总条**：逐账号条已经写明
    是哪个号、什么原因，再叠一条汇总条同一个失效账号就出现两次（用户 2026-12
    实报「显示重复」）。单账号才用汇总条兜底。"""
    failover._tracker.clear_all()

    def fake(self, acct):
        if acct.id == "b":
            raise RuntimeError(
                '刷新失败 HTTP 401: {"code":12153,"msg":"12153:refresh token failed:'
                'idsvc token: invalid_grant: refresh token revoked (http 401)"}')
        return ([{"label": "资源包", "used": 1.0, "total": 100.0,
                  "remaining": 50.0, "percent": 1,
                  "reset_ts": None, "expire_ts": None, "unit": "credit"}], "pro")

    monkeypatch.setattr(CodeBuddyProvider, "_quota_one_account", fake)
    out = CodeBuddyProvider().quota()
    assert out is not None
    items = out["items"]
    summary = [it for it in items if it.get("query_failed")
               and "个账号取不到额度" in str(it.get("remaining"))]
    detail = [it for it in items if it.get("query_failed")
              and "个账号取不到额度" not in str(it.get("remaining"))]
    assert len(summary) == 0, "多账号不再出汇总失败条（会和逐账号条重复）"
    assert len(detail) == 1
    assert detail[0]["label"] == "CodeBuddy #2 · 额度查询失败"
    assert detail[0]["cred_invalid"] is True
    assert "凭据失效" in detail[0]["remaining"]
    # 额度查询失败也标了凭据失效（不等下一次转发先撞）
    assert failover.cred_invalid_left("b") > 0
    st = failover.accounts_status()
    by_id = {a["id"]: a for a in st["accounts"]}
    assert by_id["b"]["cred_invalid"] is True
    assert by_id["a"]["cred_invalid"] is False
    failover._tracker.clear_all()


def test_quota_transient_failure_not_marked_cred_invalid(three_accounts, monkeypatch):
    """瞬态失败（网络抖 / 429）不是凭据的锅：不标 cred_invalid，只是 query_failed。"""
    failover._tracker.clear_all()

    def fake(self, acct):
        if acct.id == "b":
            raise RuntimeError("网络超时")
        return ([{"label": "资源包", "used": 1.0, "total": 100.0,
                  "remaining": 50.0, "percent": 1,
                  "reset_ts": None, "expire_ts": None, "unit": "credit"}], "pro")

    monkeypatch.setattr(CodeBuddyProvider, "_quota_one_account", fake)
    out = CodeBuddyProvider().quota()
    detail = [it for it in out["items"] if it.get("query_failed")
              and "个账号取不到额度" not in str(it.get("remaining"))]
    assert len(detail) == 1
    assert detail[0]["cred_invalid"] is False
    assert "凭据" not in detail[0]["remaining"]
    assert failover.cred_invalid_left("b") == 0.0
    failover._tracker.clear_all()


def test_quota_all_failed_multi_emits_per_account_items_without_summary(
        three_accounts, monkeypatch):
    """多账号**全部**失败：每个号各一条（#1、#2、#3），仍然不叠汇总条；
    序号取 display_index（与账号快照/删除卡一致）。"""
    failover._tracker.clear_all()

    def fake(self, acct):
        raise RuntimeError("网络超时")

    monkeypatch.setattr(CodeBuddyProvider, "_quota_one_account", fake)
    out = CodeBuddyProvider().quota()
    assert out is not None
    qf = [it for it in out["items"] if it.get("query_failed")]
    assert [it["label"] for it in qf] == [
        "CodeBuddy #1 · 额度查询失败",
        "CodeBuddy #2 · 额度查询失败",
        "CodeBuddy #3 · 额度查询失败",
    ]
    assert all("个账号取不到额度" not in str(it.get("remaining")) for it in qf)
    failover._tracker.clear_all()
