"""额度缓存放宽到 15 分钟，但「↻ 刷新」必须绕过它真打上游。

2026-12-01 用户实报「加完周额度接口后 antigravity 不能用了」，排查发现额度查询
会按账号逐条打上游（antigravity 每号还要额外打 retrieveUserQuotaSummary），而
30 秒一次的自动刷新对「今天还剩多少」这种小时级变化的数字毫无意义。处理方式：

1. 额度用独立的长 TTL（``QUOTA_TTL_S``），签到等仍用 ``SNAPSHOT_TTL_S``；
2. **手动刷新不受 TTL 约束**——``invalidate_quota`` 删键后 ``_cached`` 走「冷缓存
   同步查」分支，直接真打上游。

第 2 条是这次放宽的前提：没有它，长 TTL 会让用户点「↻」也看不到新数据。
下面的测试逐个钉住这两件事，任何一条退化都会红。
"""

from __future__ import annotations

import asyncio
import time


def test_quota_ttl_is_much_longer_than_snapshot():
    """额度 TTL 必须明显长于通用快照 TTL（否则这次改动等于没做）。"""
    from buddy_proxy import benefits

    assert benefits.QUOTA_TTL_S > benefits.SNAPSHOT_TTL_S
    # 下限也要锁：调到 6 分钟这种「聊胜于无」的值同样挡不住上游调用量。取 ≥15 分钟。
    assert benefits.QUOTA_TTL_S >= 900


def test_ttl_for_routes_quota_and_checkin_separately():
    """按缓存键前缀分流：``quota:`` 用长 TTL，``checkin:`` 保持原 TTL。"""
    from buddy_proxy import benefits

    assert benefits._ttl_for("quota:antigravity") == benefits.QUOTA_TTL_S
    # 带缓存代的通道（antigravity/inkstone 的 quota_epoch）键名有后缀，同样要走长 TTL
    assert benefits._ttl_for("quota:antigravity:1a2b3c") == benefits.QUOTA_TTL_S
    assert benefits._ttl_for("checkin:trae") == benefits.SNAPSHOT_TTL_S
    # 未知前缀一律按短的来：新加的缓存项默认不该被「额度专属放宽」意外延长
    assert benefits._ttl_for("something:else") == benefits.SNAPSHOT_TTL_S


def test_fresh_quota_cache_skips_upstream_within_long_ttl():
    """10 分钟前的额度缓存仍在有效期内 → 不再打上游（这正是省下来的调用）。"""
    from buddy_proxy.benefits import BenefitsManager

    calls: list[str] = []

    async def quota():
        calls.append("hit")
        return {"items": []}

    m = BenefitsManager.__new__(BenefitsManager)
    m._cache = {"quota:antigravity": (time.time() - 600, {"items": [{"label": "旧"}]})}
    m._refreshing = {}

    out = asyncio.run(m._cached("quota:antigravity", quota))
    assert out["items"][0]["label"] == "旧"
    assert calls == [], "15 分钟 TTL 内不该再打上游"


def test_manual_refresh_bypasses_long_quota_ttl():
    """点「↻」= invalidate_quota 删键 + 重查 → 必须真打上游拿到新值。

    这是长 TTL 的**前提条件**：用户显式要新数据时不能被缓存挡住。
    """
    from buddy_proxy.benefits import BenefitsManager

    calls: list[str] = []

    async def quota():
        calls.append("hit")
        return {"items": [{"label": "新"}]}

    m = BenefitsManager.__new__(BenefitsManager)
    # 刚查过 5 秒（远在 15 分钟 TTL 内）——自动路径会命中缓存
    m._cache = {"quota:antigravity:epoch1": (time.time() - 5, {"items": [{"label": "旧"}]})}
    m._refreshing = {}

    assert m.invalidate_quota("antigravity") == 1
    out = asyncio.run(m._cached("quota:antigravity:epoch1", quota))
    assert out["items"][0]["label"] == "新"
    assert calls == ["hit"], "删键后必须真打上游"


def test_checkin_cache_still_expires_at_short_ttl():
    """签到不能被额度的长 TTL 带跑：过了 SNAPSHOT_TTL_S 就该后台重查。"""
    from buddy_proxy.benefits import BenefitsManager

    kicked: list[str] = []

    async def checkin():
        return {"checked_in": True}

    m = BenefitsManager.__new__(BenefitsManager)
    m._cache = {"checkin:trae": (time.time() - 400, {"checked_in": False})}
    m._refreshing = {}

    def _fake_kick(key, fn, *args):
        kicked.append(key)

    m._kick_refresh = _fake_kick  # type: ignore[method-assign]

    out = asyncio.run(m._cached("checkin:trae", checkin))
    # stale-while-revalidate：先回旧值，同时触发后台刷新
    assert out == {"checked_in": False}
    assert kicked == ["checkin:trae"]


def test_load_balance_warm_respects_quota_ttl():
    """预热循环的新鲜度判定要与 ``_ttl_for`` 同口径。

    写死 ``SNAPSHOT_TTL_S`` 的话，预热会把「额度 TTL 内仍然有效」的缓存当成过期、
    每 10 分钟真查一次——省调用量的目的就落空了。
    """
    import inspect

    from buddy_proxy.benefits import BenefitsManager

    src = inspect.getsource(BenefitsManager._warm_load_balance_once)
    assert "_ttl_for(key)" in src
    assert "SNAPSHOT_TTL_S" not in src


def test_quota_ttl_stays_within_load_balance_freshness():
    """额度 TTL 不得超过负载均衡的读数新鲜度上限。

    这两个常量现在都是 900s，相等是巧合而非设计：预热循环在「缓存仍新鲜」时
    复用旧值、不刷新权重表，所以权重读数年龄上限 ≈ 额度 TTL。TTL 一旦超过
    ``MAX_QUOTA_AGE_S``，每轮之间的权重读数就会被判未知，整片回落成
    ``MIN_WEIGHT``——按剩余积分均衡消耗静默失效，界面上看不出来。

    这条断言是给「以后想把 TTL 调大省调用」的人留的护栏：真要调，必须同时
    放大 ``MAX_QUOTA_AGE_S``，不能只改一边。
    """
    from buddy_proxy.benefits import QUOTA_TTL_S
    from buddy_proxy.core.load_balance import MAX_QUOTA_AGE_S

    assert QUOTA_TTL_S <= MAX_QUOTA_AGE_S, (
        f"QUOTA_TTL_S({QUOTA_TTL_S}) 超过 MAX_QUOTA_AGE_S({MAX_QUOTA_AGE_S})，"
        "负载均衡权重会周期性整片退化成 MIN_WEIGHT"
    )


def test_quota_snapshot_invalidated_when_window_resets():
    """窗口回满（``reset_ts`` 已过）时旧额度快照要立刻作废，不等长 TTL。

    这是长 TTL 最容易放大的陈旧问题：5 小时窗口刚回满，缓存里还是「已用光」的
    旧数，15 分钟 TTL 会让界面多显示最多 10 分钟的错数据。``_state_flipped``
    原来只认签到状态的 ``next_ts``，额度条目的 ``reset_ts`` 没人管。
    """
    import time

    from buddy_proxy.benefits import _state_flipped

    now = time.time()
    # 刚回满 2 分钟 → 必须判为翻篇（随后会同步重查拿新值）
    assert _state_flipped({"items": [{"label": "5h", "reset_ts": now - 120}]}, now) is True
    # 还没到点 → 不能误作废
    assert _state_flipped({"items": [{"reset_ts": now + 1800}]}, now) is False
    # 回满时刻是很久以前（上游没更新字段）→ 退回 TTL，否则缓存永久失效
    assert _state_flipped({"items": [{"reset_ts": now - 7200}]}, now) is False
    # 没有 reset_ts / 怪值 → 照旧走 TTL
    assert _state_flipped({"items": [{"remaining": 1}]}, now) is False
    assert _state_flipped({"items": [{"reset_ts": "abc"}]}, now) is False
    assert _state_flipped({"items": []}, now) is False


def test_checkin_next_ts_flip_still_works():
    """加了额度分支之后，签到原来的 ``next_ts`` 判据不能丢。"""
    import time

    from buddy_proxy.benefits import _state_flipped

    now = time.time()
    assert _state_flipped({"next_ts": now - 60}, now) is True
    assert _state_flipped({"next_ts": now + 600}, now) is False


def test_quota_failure_backoff_doubles_and_caps():
    """额度查询失败必须指数退避，不能固定 30s 连打（2026-12-07 封号教训）。

    CLIProxyAPI 社区（antigravity-claude-proxy #435）记录了「固定节奏撞 403 →
    24~48h 内 TOS 封号」的完整链路。这里锁：quota 键连续失败退避翻倍、封顶 1h，
    签到键不参与退避（它有「翻转时刻」硬承诺），成功清零、手动刷新也清零。
    """
    from buddy_proxy.benefits import (FAILURE_BACKOFF_MAX_S, FAILURE_TTL_S,
                                      BenefitsManager)

    mgr = BenefitsManager.__new__(BenefitsManager)  # 只测纯函数，不触发 __init__
    mgr._fail_counts = {}

    key = "quota:antigravity"
    assert mgr._failure_backoff(key) == FAILURE_TTL_S           # 未失败
    mgr._fail_counts[key] = 1
    assert mgr._failure_backoff(key) == FAILURE_TTL_S           # 第 1 次失败：30s
    mgr._fail_counts[key] = 2
    assert mgr._failure_backoff(key) == FAILURE_TTL_S * 2       # 第 2 次：60s
    mgr._fail_counts[key] = 5
    assert mgr._failure_backoff(key) == FAILURE_TTL_S * 16      # 第 5 次：480s
    mgr._fail_counts[key] = 99
    assert mgr._failure_backoff(key) == FAILURE_BACKOFF_MAX_S   # 封顶 1h
    # 签到键不走退避
    mgr._fail_counts["checkin:trae"] = 99
    assert mgr._failure_backoff("checkin:trae") == FAILURE_TTL_S
    # 手动刷新清 quota 计数（不动其它通道的）
    mgr._cache = {"quota:antigravity": (0, {"error": "x"})}
    mgr._fail_counts[key] = 99
    mgr.invalidate_quota("antigravity")
    assert "quota:antigravity" not in mgr._fail_counts
    assert mgr._fail_counts.get("checkin:trae") == 99  # 别的通道不受影响


def test_load_balance_warm_ignores_session_rotation_only_providers():
    """仅开 session_rotation、未开 load_balance 时，后台预热绝不能主动打 quota()。"""
    from types import SimpleNamespace

    from buddy_proxy.benefits import BenefitsManager

    calls: list[str] = []

    class _FakeAG:
        def quota(self):
            calls.append("hit")
            return {"items": []}

    mgr = BenefitsManager.__new__(BenefitsManager)
    mgr._state = SimpleNamespace(
        load_balance=set(),
        session_rotation={"antigravity"},
        disabled_providers=set(),
        providers={"antigravity": _FakeAG()},
    )
    mgr._cache = {}
    mgr._fail_counts = {}
    mgr._refreshing = {}
    mgr._providers = lambda: {"antigravity": _FakeAG()}  # type: ignore[method-assign]

    asyncio.run(mgr._warm_load_balance_once())
    assert calls == [], "session_rotation 不依赖额度权重，后台预热不该主动查上游"


def test_load_balance_warm_respects_failure_backoff():
    """load_balance 后台预热遇到失败缓存必须遵守指数退避，不能每 10 分钟绕过退避重打。"""
    from types import SimpleNamespace

    from buddy_proxy.benefits import BenefitsManager

    calls: list[str] = []

    class _FakeAG:
        def quota(self):
            calls.append("hit")
            return {"items": [{"label": "Antigravity 额度查询失败", "query_failed": True}]}

    provider = _FakeAG()
    mgr = BenefitsManager.__new__(BenefitsManager)
    mgr._state = SimpleNamespace(
        load_balance={"antigravity"},
        session_rotation=set(),
        disabled_providers=set(),
        providers={"antigravity": provider},
    )
    mgr._refreshing = {}
    mgr._providers = lambda: {"antigravity": provider}  # type: ignore[method-assign]

    key = "quota:antigravity"
    # 连续失败多次后退避封顶到 3600s；600s 前的失败缓存仍在退避期内，预热必须跳过。
    mgr._fail_counts = {key: 8}
    mgr._cache = {
        key: (time.time() - 600, {"items": [{"label": "fail", "query_failed": True}]}),
    }

    asyncio.run(mgr._warm_load_balance_once())
    assert calls == [], "失败退避期内预热循环不得绕过 _failure_backoff 重打上游"

    # 超过退避上限（3600s）后允许恢复一次重试
    mgr._cache[key] = (time.time() - 3700, {"items": [{"label": "fail", "query_failed": True}]})
    asyncio.run(mgr._warm_load_balance_once())
    assert calls == ["hit"]


def test_load_balance_warm_waits_for_inflight_refresh_without_duplicate_query():
    """同键已有面板 fast=1 后台刷新在飞时，预热循环先 await 复用结果，不并发重打上游。"""
    from types import SimpleNamespace

    from buddy_proxy.benefits import BenefitsManager

    calls: list[str] = []

    class _FakeAG:
        def quota(self):
            calls.append("hit")
            return {"items": [{"label": "AG #1 · Gemini", "remaining": 900}]}

    provider = _FakeAG()
    mgr = BenefitsManager.__new__(BenefitsManager)
    mgr._state = SimpleNamespace(
        load_balance={"antigravity"},
        session_rotation=set(),
        disabled_providers=set(),
        providers={"antigravity": provider},
    )
    mgr._cache = {}
    mgr._fail_counts = {}
    mgr._refreshing = {}
    mgr._providers = lambda: {"antigravity": provider}  # type: ignore[method-assign]

    async def _run():
        key = "quota:antigravity"
        # 模拟面板 fast=1 已经 kick 了一个在飞刷新任务
        mgr._kick_refresh(key, provider.quota)
        await mgr._warm_load_balance_once()

    asyncio.run(_run())
    assert calls == ["hit"], "在飞刷新期间预热循环不得发起第二次并发上游查询"
