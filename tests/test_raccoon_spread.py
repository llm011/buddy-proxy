"""raccoon 公平轮转与重启后的限流历史恢复。"""
from __future__ import annotations

import time
from types import SimpleNamespace

from buddy_proxy.raccoon import failover, rate_limit, token_budget


def _accounts(n=9):
    return [SimpleNamespace(id=f"acc-{i}") for i in range(n)]


def test_spread_uses_least_recently_used_healthy_accounts(monkeypatch):
    """九个号逐个承担新请求；被封的号从候选剔除后不会被轮转捞回来。"""
    monkeypatch.setattr(failover, "_last_used", {})
    accounts = _accounts()
    chosen = []
    for account in accounts:
        ordered = failover.spread_accounts(accounts)
        chosen.append(ordered[0].id)
        failover.note_request_sent(ordered[0].id, now=1000 + len(chosen))
    assert chosen == [a.id for a in accounts], "首轮必须覆盖全部健康账号"
    assert failover.spread_accounts(accounts)[0].id == "acc-0", "第二轮回到最久未用"
    # acc-0 被封：下一轮选 acc-1，而不是机械 round-robin 再撞 acc-0。
    assert failover.spread_accounts(accounts[1:])[0].id == "acc-1"


def test_restore_usage_recovers_daily_budget_and_rotation(monkeypatch):
    """服务重启不能把 24h 预算清零；当天历史必须继续计入。

    日窗口默认已关闭（2026-12-12 用户要求不限制日总量），但记账/回灌路径
    保留：这里显式打开日上限，验证重启后回灌的历史仍能挡住已到顶的号。
    """
    rate = rate_limit.AccountRateWindow()
    budget = token_budget.TokenBudget(tpm=0, tpm_5min=0, daily=1_000_000)
    monkeypatch.setattr(rate_limit, "_window", rate)
    monkeypatch.setattr(token_budget, "_budget", budget)
    monkeypatch.setattr(failover, "_last_used", {})
    now = time.time()
    rows = [{"provider": "raccoon", "account": "acc-1", "ts": now - 3600,
             "status": 200, "error": "", "prompt_tokens": 1_000_000}]
    failover.restore_usage(rows)
    assert not budget.has_capacity("acc-1"), "重启前已用满日额度，重启后仍须挡住"
    assert failover.spread_accounts(_accounts(2))[0].id == "acc-0"


def test_restore_usage_ignores_failed_and_old_rows(monkeypatch):
    """失败请求不消耗 token；超过 24h 的记录也不能复活成当前预算。"""
    rate = rate_limit.AccountRateWindow()
    budget = token_budget.TokenBudget()
    monkeypatch.setattr(rate_limit, "_window", rate)
    monkeypatch.setattr(token_budget, "_budget", budget)
    now = time.time()
    rows = [
        {"provider": "raccoon", "account": "a", "ts": now - 100,
         "status": 500, "error": "x", "prompt_tokens": 999_999},
        {"provider": "raccoon", "account": "a", "ts": now - 86401,
         "status": 200, "error": "", "prompt_tokens": 999_999},
        {"provider": "codebuddy", "account": "a", "ts": now - 100,
         "status": 200, "error": "", "prompt_tokens": 999_999},
    ]
    failover.restore_usage(rows)
    assert rate.counts("a") == (0, 0)
    assert budget.has_capacity("a")
