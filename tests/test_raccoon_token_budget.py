"""raccoon token 预算闸门：单号短窗 + 全池 1h 窗口 + 日累计 + 级联刹车 + 解封慢启动。

## 为什么要有这组测试（2026-12-03 实测）

那天两台机器 9 个号全部吃到 200109，而被封前**没有任何一个号碰到 28/5min 的
请求数窗口**（本机两个号峰值都是 24/5min）。被封前的形态是 token 量：1 分钟
1.16M–1.76M prompt、5 分钟 2.0M–4.7M、当天累计 5M–15.4M。所以闸门必须按
**完整 prompt_tokens** 记账（缓存命中按全价——99% 是缓存，按 uncached 算根本
不该触发）。

## 这组测试锁什么

* **三个窗口的边界**：各自到顶就拦，常量改了这里必须跟着改。
* **按完整 prompt 记账**：``record`` 收的是完整 prompt_tokens，不扣缓存。
* **级联刹车**：任一号 200109 → 全池阈值减半 90 分钟，**其它号**也受影响。
* **再犯号观察期**：200109 解封后前 4 小时阈值降到 1/4（不是减半）；200108 不需要。
* **stop_reason 分情况**：面板据此显示「哪个窗口、用了多少、为什么减半」。
* **recovery_in**：三个窗口取最大，日窗口到顶要等最老一条出 24h。
"""

from __future__ import annotations

import pytest

from buddy_proxy.raccoon import token_budget
from buddy_proxy.raccoon.token_budget import (
    CASCADE_S,
    DEFAULT_DAILY,
    DEFAULT_POOL_1H,
    DEFAULT_TPM,
    DEFAULT_TPM_5MIN,
    SLOW_START_S,
    SLOW_START_SCALE,
    TokenBudget,
)


# ---------------------------------------------------------------------------
# 边界：三个窗口各自到顶就拦
# ---------------------------------------------------------------------------

def test_tpm_window_boundary():
    """1 分钟窗口：DEFAULT_TPM 放行，再多一个 token 就拦。

    2026-12-15 从 1M 收紧到 400K：当天 9 个号连续 200109，封号前单号 1 分钟
    峰值 45.5–54 万，旧 1M 闸门全程没触发。
    """
    assert DEFAULT_TPM == 400_000
    b = TokenBudget(tpm=DEFAULT_TPM, tpm_5min=0, daily=0, pool_1h=0)
    now = 1000.0
    b.record("a", DEFAULT_TPM - 1, now=now)
    assert b.has_capacity("a", now=now) is True
    b.record("a", 1, now=now)
    assert b.has_capacity("a", now=now) is False, "400K/min 到顶必须拦"


def test_tpm_5min_window_boundary():
    """5 分钟窗口：DEFAULT_TPM_5MIN 放行，再多就拦（即使 1 分钟窗口还空）。

    2026-12-15 从 4M 收紧到 1M：封号前单号 5 分钟峰值 131–149 万，旧 4M 远高于
    危险线。
    """
    assert DEFAULT_TPM_5MIN == 1_000_000
    b = TokenBudget(tpm=0, tpm_5min=DEFAULT_TPM_5MIN, daily=0, pool_1h=0)
    now = 2000.0
    b.record("a", DEFAULT_TPM_5MIN - 1, now=now)
    assert b.has_capacity("a", now=now + 250) is True
    b.record("a", 1, now=now + 250)
    assert b.has_capacity("a", now=now + 250) is False, "1M/5min 到顶必须拦"


def test_daily_defaults_to_40m_hard_cap():
    """2026-12-12 用户要求加 40M 日硬顶：默认预算带日窗口。

    取值依据：实测单号最高一天 44.7M prompt（11-27 …2c85），而 12-10 之后短窗
    闸门生效、稳定在 21–22M。40M 既留余量又不会误伤常态。设
    ``RACCOON_DAILY_TOKENS=0`` 可显式关掉日窗口。
    """
    assert DEFAULT_DAILY == 40_000_000
    assert TokenBudget().daily == 40_000_000
    b = TokenBudget(tpm=0, tpm_5min=0, pool_1h=0)  # 日窗口沿用默认 40M
    now = 3000.0
    b.record("a", 39_999_999, now=now)
    assert b.has_capacity("a", now=now) is True
    assert b.stop_reason("a", now=now) is None
    b.record("a", 1, now=now)
    assert b.has_capacity("a", now=now) is False, "40M/天到顶必须拦"
    assert b.stop_reason("a", now=now)["kind"] == "daily"


def test_daily_disabled_by_env(monkeypatch):
    """显式设 ``RACCOON_DAILY_TOKENS=0`` 时日窗口关闭，一天打多少都不因日累计停号。

    走真实的 ``from_env()`` 路径：环境变量只在构造时读一次，改完要重启进程。
    """
    monkeypatch.setenv("RACCOON_DAILY_TOKENS", "0")
    # 短窗也要关掉：from_env 同时读 TPM / 5min，单关日窗口时 10M 一条就会撞短窗
    monkeypatch.setenv("RACCOON_TPM", "0")
    monkeypatch.setenv("RACCOON_TPM_5MIN", "0")
    monkeypatch.setenv("RACCOON_POOL_1H_TOKENS", "0")
    b = TokenBudget.from_env()
    assert b.daily == 0
    now = 3000.0
    for _ in range(10):
        b.record("a", 10_000_000, now=now)
        assert b.has_capacity("a", now=now) is True
        assert b.stop_reason("a", now=now) is None


def test_daily_env_override_takes_effect(monkeypatch):
    """``RACCOON_DAILY_TOKENS`` 能把默认 40M 覆盖成别的值。"""
    monkeypatch.setenv("RACCOON_DAILY_TOKENS", "5000")
    assert TokenBudget.from_env().daily == 5000
    monkeypatch.delenv("RACCOON_DAILY_TOKENS")
    assert TokenBudget.from_env().daily == DEFAULT_DAILY == 40_000_000


def test_daily_hit_does_not_report_downscale():
    """命中日窗口时不得报「级联/慢启动减半」——日窗口不参与降档。

    回归：面板 ``_raccoon_budget_text`` 只看 ``cascade`` 就拼「（池内有号被封，
    阈值减半）」，日窗口重开后会出现「今日 40.0M/40.0M（阈值减半）」这种假说明。
    """
    b = TokenBudget(tpm=1_000_000, tpm_5min=4_000_000, daily=40_000_000,
                    pool_1h=0)
    now = 5000.0
    b.note_client_blocked("bad", now=now)  # 触发级联
    b.record("other", 40_000_000, now=now)
    r = b.stop_reason("other", now=now)
    assert r["kind"] == "daily"
    assert r["limit"]["daily"] == 40_000_000, "日额度必须是原值"
    assert r["cascade"] is False, "命中 daily 时不得报级联"
    assert r["slow_start"] is False, "命中 daily 时不得报慢启动"
    # 短窗仍如实降档，scale 保留给调用方按 kind 取用
    assert r["scale"] == 0.5
    assert r["limit"]["tpm"] == 500_000


def test_daily_window_boundary():
    """日窗口：显式开启时，到顶就拦。"""
    b = TokenBudget(tpm=0, tpm_5min=0, daily=20_000_000, pool_1h=0)
    now = 3000.0
    b.record("a", 20_000_000 - 1, now=now)
    assert b.has_capacity("a", now=now) is True
    b.record("a", 1, now=now)
    assert b.has_capacity("a", now=now) is False, "20M/天到顶必须拦"


def test_daily_window_is_not_halved_by_cascade():
    """级联/慢启动只收短短窗口，日额度保持原值。

    2026-12-06 用户实报：面板显示「今日 6.3M/6.0M（池内有号被封，阈值减半）」，
    池里一个号被封就把全池日额度砍半，等于把整个池子的恢复时间推到明天。日
    额度是长期消耗护栏，不该跟着短窗降档。
    """
    b = TokenBudget(tpm=0, tpm_5min=0, daily=1000)
    now = 5000.0
    b.note_client_blocked("bad", now=now)
    b.record("other", 600, now=now)
    assert b.has_capacity("other", now=now) is True, "级联期间日额度不得减半"
    assert b.stop_reason("other", now=now) is None
    b.record("other", 400, now=now)
    r = b.stop_reason("other", now=now)
    assert r["kind"] == "daily"
    assert r["limit"]["daily"] == 1000, "面板显示的日额度必须是原值"
    assert r["scale"] == 0.5, "短窗仍然受级联影响"


def test_pool_1h_default_and_boundary():
    """全池 1 小时窗口：默认 12M，所有账号共用同一个桶。"""
    assert DEFAULT_POOL_1H == 12_000_000
    assert TokenBudget().pool_1h == 12_000_000
    b = TokenBudget(tpm=0, tpm_5min=0, daily=0, pool_1h=DEFAULT_POOL_1H)
    now = 6000.0
    b.record("a", 6_000_000, now=now)
    b.record("b", 5_999_999, now=now)
    assert b.has_capacity("a", now=now) is True
    assert b.has_capacity("c", now=now) is True
    b.record("c", 1, now=now)
    for aid in ("a", "b", "c"):
        assert b.has_capacity(aid, now=now) is False, "全池 12M/1h 到顶所有号都拦"
    r = b.stop_reason("a", now=now)
    assert r["kind"] == "pool_1h"
    assert r["used"]["pool_1h"] == 12_000_000
    assert r["limit"]["pool_1h"] == 12_000_000
    assert r["cascade"] is False and r["slow_start"] is False
    assert r["seconds_left"] == pytest.approx(3600.0)


def test_pool_1h_slides_not_fixed_bucket():
    b = TokenBudget(tpm=0, tpm_5min=0, daily=0, pool_1h=1000)
    t0 = 7000.0
    b.record("a", 1000, now=t0)
    assert b.has_capacity("b", now=t0 + 1) is False
    assert b.has_capacity("b", now=t0 + 3600) is True


def test_pool_1h_halved_by_cascade_not_slow_start():
    """全池窗口跟短窗一样吃级联减半，但不吃单号慢启动 1/4。"""
    b = TokenBudget(tpm=0, tpm_5min=0, daily=0, pool_1h=1000)
    now = 8000.0
    b.note_client_blocked("bad", now=now)
    b.record("other", 500, now=now)
    assert b.has_capacity("other", now=now) is False, "级联期间全池窗口也要减半"
    r = b.stop_reason("other", now=now)
    assert r["kind"] == "pool_1h"
    assert r["limit"]["pool_1h"] == 500
    assert r["cascade"] is True and r["slow_start"] is False

    # 慢启动只压单号，不压全池窗口：单号观察期 1/4 时全池仍是原额度。
    b2 = TokenBudget(tpm=0, tpm_5min=0, daily=0, pool_1h=1000)
    b2.note_client_blocked("a", now=now)
    b2._cascade_until = 0.0
    b2.note_unblocked("a", now=now)
    b2.record("a", 600, now=now + 1)
    assert b2.has_capacity("a", now=now + 2) is True, "全池窗口不该被慢启动降到 250"
    assert b2.stop_reason("a", now=now + 2) is None


def test_pool_1h_env_override(monkeypatch):
    monkeypatch.setenv("RACCOON_POOL_1H_TOKENS", "12345")
    assert TokenBudget.from_env().pool_1h == 12345
    monkeypatch.delenv("RACCOON_POOL_1H_TOKENS")
    assert TokenBudget.from_env().pool_1h == DEFAULT_POOL_1H


def test_pool_1h_prefers_daily_over_pool_and_pool_over_short():
    b = TokenBudget(tpm=100, tpm_5min=1000, daily=0, pool_1h=500)
    now = 9000.0
    b.record("a", 600, now=now)
    r = b.stop_reason("a", now=now)
    assert r["kind"] == "pool_1h", "全池窗口恢复更慢，优先于短窗报告"

    b2 = TokenBudget(tpm=100, tpm_5min=1000, daily=500, pool_1h=500)
    b2.record("a", 600, now=now)
    assert b2.stop_reason("a", now=now)["kind"] == "daily", "日窗口仍然最优先"


def test_clear_single_account_keeps_pool_usage():
    b = TokenBudget(tpm=0, tpm_5min=0, daily=0, pool_1h=1000)
    now = 10_000.0
    b.record("a", 600, now=now)
    b.record("b", 400, now=now)
    b.clear("a")
    assert b.has_capacity("b", now=now) is False, "删一个号不能清掉全池已用量"
    b.clear()
    assert b.has_capacity("b", now=now) is True


def test_record_uses_full_prompt_not_uncached():
    """按完整 prompt_tokens 记账：``record`` 没有「扣缓存」的参数。

    这是设计约束而不是实现细节——2026-12-03 被封的号 99% 是缓存命中，
    按 uncached 算根本不该触发。哪天有人想加 ``cached_tokens`` 参数「优化」
    预算，这条测试会提醒他先去重跑标定。
    """
    import inspect
    sig = inspect.signature(TokenBudget.record)
    params = list(sig.parameters)
    assert "cached_tokens" not in params, "预算必须按完整 prompt 记账，不能扣缓存"
    assert params[:3] == ["self", "account_id", "prompt_tokens"]


def test_zero_disables_all_windows():
    """0 = 关闭（与 AccountRateWindow 口径一致）。"""
    b = TokenBudget(tpm=0, tpm_5min=0, daily=0, pool_1h=0)
    now = 4000.0
    for _ in range(100):
        assert b.has_capacity("a", now=now)
        b.record("a", 10_000_000, now=now)
    assert b.has_capacity("a", now=now) is True


def test_per_account_isolation():
    """预算按账号隔离：号1 打满不影响号2。"""
    b = TokenBudget(tpm=100, tpm_5min=0, daily=0)
    now = 5000.0
    b.record("a1", 100, now=now)
    assert b.has_capacity("a1", now=now) is False
    assert b.has_capacity("a2", now=now) is True


def test_window_slides_not_fixed_bucket():
    """是滑动窗口：老记录出窗后余量回来。"""
    b = TokenBudget(tpm=100, tpm_5min=0, daily=0)
    t0 = 6000.0
    b.record("a", 100, now=t0)
    assert b.has_capacity("a", now=t0 + 30) is False
    # t0 在 t0+60 出窗（含边界：<=cutoff 即出）
    assert b.has_capacity("a", now=t0 + 60) is True


# ---------------------------------------------------------------------------
# 级联刹车
# ---------------------------------------------------------------------------

def test_cascade_halves_whole_pool():
    """任一号 200109 → 全池阈值减半 CASCADE_S：**其它号**也受影响。

    2026-12-03 远端 16:00 那轮：第一个号 50 条才倒，后面几个 24–31 条就倒。
    只冷却那一个号等于让剩下的号以全速继续给上游发「同一批账号在高频调用」
    的信号。
    """
    b = TokenBudget(tpm=1000, tpm_5min=0, daily=0)
    now = 7000.0
    b.note_client_blocked("bad", now=now)
    # 另一个号：平时 1000 才到顶，现在 500 就到顶
    b.record("other", 499, now=now)
    assert b.has_capacity("other", now=now) is True
    b.record("other", 1, now=now)
    assert b.has_capacity("other", now=now) is False, "级联期间其它号阈值必须减半"
    # 级联过期后恢复全速
    assert b.has_capacity("other", now=now + CASCADE_S + 1) is True


def test_cascade_expires():
    """级联刹车到点自动解除。"""
    b = TokenBudget(tpm=1000, tpm_5min=0, daily=0)
    now = 8000.0
    b.trigger_cascade(now=now)
    b.record("a", 600, now=now)
    assert b.has_capacity("a", now=now) is False
    assert b.has_capacity("a", now=now + CASCADE_S + 1) is True


def test_cascade_extends_on_new_block():
    """级联期间又有一个号被封：刹车顺延，不是从第一次算起。

    日窗口不参与降档（见 ``test_daily_window_is_not_halved_by_cascade``），
    所以直接看级联到期时刻，而不是借日窗口间接验证。
    """
    b = TokenBudget(tpm=0, tpm_5min=0, daily=0)
    now = 9000.0
    b.trigger_cascade(now=now)
    b.trigger_cascade(now=now + 100)
    # 从 now+100 起算，不是从 now
    assert abs(b._cascade_until - (now + 100 + CASCADE_S)) < 1e-9


# ---------------------------------------------------------------------------
# 解封慢启动
# ---------------------------------------------------------------------------

def test_slow_start_after_client_blocked_unblocked():
    """200109 解封后前 SLOW_START_S 阈值减半。

    远端 …ecf24a 闲置 16 小时后**第一条**请求就吃了 200109——解封不等于上游
    放下戒心，前几分钟得慢一点。
    """
    b = TokenBudget(tpm=1000, tpm_5min=0, daily=0)
    now = 10_000.0
    b.note_client_blocked("a", now=now)
    # 级联本身也会减半，先让级联过期，单独验证慢启动
    b.note_unblocked("a", now=now + CASCADE_S + 1)
    t = now + CASCADE_S + 2
    b.record("a", 500, now=t)
    assert b.has_capacity("a", now=t) is False, "慢启动期间阈值必须减半"
    assert b.has_capacity("a", now=t + SLOW_START_S + 1) is True


def test_slow_start_not_for_risk_control_accounts():
    """没被 200109 过的号（比如只吃过 200108）不进慢启动。

    ``note_unblocked`` 只对 ``note_client_blocked`` 登记过的号生效——
    ``available_accounts`` 对所有待探路的号都会调它，不能让 200108 的号也被
    误标成慢启动。
    """
    b = TokenBudget(tpm=1000, tpm_5min=0, daily=0)
    now = 11_000.0
    b.note_unblocked("rc-only", now=now)  # 没登记过
    b.record("rc-only", 999, now=now)
    assert b.has_capacity("rc-only", now=now) is True, "200108 的号不该被慢启动"


def test_slow_start_only_once_per_block():
    """慢启动只触发一次：解封后再次 note_unblocked 不会重新计时。

    ``available_accounts`` 每次选号都会对待探路的号调 ``note_unblocked``，
    如果每次都续期，慢启动就永远结束不了。日窗口不参与降档，所以直接看
    慢启动到期时刻。
    """
    b = TokenBudget(tpm=0, tpm_5min=0, daily=0)
    now = 12_000.0
    b.note_client_blocked("a", now=now)  # 同时触发级联
    b.note_unblocked("a", now=now)
    first_until = b._slow_until["a"]
    # 慢启动快结束时又调一次（不应该续期）
    b.note_unblocked("a", now=now + SLOW_START_S - 5)
    assert b._slow_until["a"] == first_until, "第二次 note_unblocked 不得续期"


# ---------------------------------------------------------------------------
# stop_reason：面板分情况展示的依据
# ---------------------------------------------------------------------------

def test_stop_reason_reports_tpm_window():
    b = TokenBudget(tpm=1000, tpm_5min=0, daily=0)
    now = 13_000.0
    b.record("a", 1000, now=now)
    r = b.stop_reason("a", now=now)
    assert r is not None
    assert r["kind"] == "tpm"
    assert r["used"]["tpm"] == 1000
    assert r["limit"]["tpm"] == 1000
    assert r["cascade"] is False and r["slow_start"] is False
    assert r["seconds_left"] > 0


def test_stop_reason_reports_daily_window():
    b = TokenBudget(tpm=0, tpm_5min=0, daily=1000)
    now = 14_000.0
    b.record("a", 1000, now=now)
    r = b.stop_reason("a", now=now)
    assert r["kind"] == "daily"
    assert r["used"]["daily"] == 1000


def test_stop_reason_none_when_capacity():
    b = TokenBudget(tpm=1000, tpm_5min=0, daily=0)
    now = 15_000.0
    assert b.stop_reason("a", now=now) is None
    b.record("a", 999, now=now)
    assert b.stop_reason("a", now=now) is None


def test_stop_reason_flags_cascade_and_slow_start():
    """减半原因要分开标：级联是全池的，慢启动是单号的。"""
    b = TokenBudget(tpm=1000, tpm_5min=0, daily=0)
    now = 16_000.0
    b.note_client_blocked("bad", now=now)
    b.record("other", 500, now=now)
    r = b.stop_reason("other", now=now)
    assert r["cascade"] is True and r["slow_start"] is False
    assert r["scale"] == 0.5

    # 慢启动：级联过期后单独验证
    b2 = TokenBudget(tpm=1000, tpm_5min=0, daily=0)
    b2.note_client_blocked("a", now=now)
    b2.note_unblocked("a", now=now + CASCADE_S + 1)
    t = now + CASCADE_S + 2
    b2.record("a", 500, now=t)
    r2 = b2.stop_reason("a", now=t)
    assert r2["slow_start"] is True and r2["cascade"] is False


def test_stop_reason_prefers_daily_over_short_windows():
    """多个窗口同时到顶时优先报日窗口：它恢复最慢，用户最需要知道。"""
    b = TokenBudget(tpm=100, tpm_5min=1000, daily=2000)
    now = 17_000.0
    b.record("a", 2000, now=now)
    r = b.stop_reason("a", now=now)
    assert r["kind"] == "daily"


# ---------------------------------------------------------------------------
# recovery_in
# ---------------------------------------------------------------------------

def test_recovery_in_waits_for_oldest_to_expire():
    """恢复时间 = 最老一条出窗的时刻，三个窗口取最大。"""
    b = TokenBudget(tpm=100, tpm_5min=0, daily=0)
    t0 = 18_000.0
    b.record("a", 100, now=t0)
    left = b.recovery_in("a", now=t0 + 30)
    assert left == pytest.approx(30.0)
    assert b.recovery_in("b", now=t0 + 30) == 0.0


def test_recovery_in_daily_window_waits_hours():
    """日窗口到顶：恢复时间以小时计，面板据此显示「剩余 N 小时」。"""
    b = TokenBudget(tpm=0, tpm_5min=0, daily=1000)
    t0 = 19_000.0
    b.record("a", 1000, now=t0)
    left = b.recovery_in("a", now=t0 + 60)
    assert left == pytest.approx(24 * 3600 - 60, rel=1e-3)


def test_clear_resets_single_account_and_all():
    b = TokenBudget(tpm=100, tpm_5min=0, daily=0)
    now = 20_000.0
    b.record("a", 100, now=now)
    b.record("b", 100, now=now)
    b.clear("a")
    assert b.has_capacity("a", now=now) is True
    assert b.has_capacity("b", now=now) is False
    b.clear()
    assert b.has_capacity("b", now=now) is True


def test_snapshot_has_no_secrets_and_reports_scale():
    """诊断视图：不含秘密，且能看出级联/慢启动的系数。

    ``snapshot()`` 用真实 monotonic（不给传 now 的口子，它只是诊断视图），
    所以这里不能像别的测试那样用假时间——级联要用真时间触发。
    """
    b = TokenBudget(tpm=1000, tpm_5min=0, daily=0)
    b.trigger_cascade()
    b.record("a", 100)
    snap = b.snapshot()
    assert snap["cascade_left_s"] > 0
    assert snap["accounts"]["a"]["scale"] == 0.5
    assert snap["accounts"]["a"]["sums"][0] == 100


def test_module_singleton_exists():
    """进程级单例可取（provider/failover 都通过它拿）。"""
    assert isinstance(token_budget.budget(), TokenBudget)


# ---------------------------------------------------------------------------
# 集成：forward() 选号跳过预算到顶的号；全到顶 429 文案分情况
# ---------------------------------------------------------------------------

def _acct(aid: str):
    from types import SimpleNamespace
    return SimpleNamespace(id=aid, alias=None, name=aid)


def _patch_forward_env(monkeypatch, provider, accts, *, budget, client):
    """把 forward() 依赖的外部全部换成假的：不发任何网络。"""
    from buddy_proxy.raccoon import failover, provider as prov_mod, rate_limit

    monkeypatch.setattr(failover, "available_accounts", lambda model="": list(accts))
    monkeypatch.setattr(failover, "mark_cooldown", lambda *a, **k: 0.0)
    monkeypatch.setattr(failover, "mark_model_cooldown", lambda *a, **k: 0.0)
    monkeypatch.setattr(failover, "mark_relogin_needed", lambda *a, **k: 0.0)
    monkeypatch.setattr(failover, "cooldown_report", lambda: "")
    monkeypatch.setattr(failover, "model_cooldown_report", lambda m: "")
    monkeypatch.setattr(prov_mod, "ensure_account_token",
                        lambda aid, **k: (f"tok-{aid}", {}))
    monkeypatch.setattr(prov_mod, "_ensure_device_bound", lambda *a, **k: None)
    monkeypatch.setattr(rate_limit, "window",
                        lambda: rate_limit.AccountRateWindow(per_minute=0, per_5min=0))
    monkeypatch.setattr(rate_limit, "limiter",
                        lambda: rate_limit.AccountConcurrencyLimiter(max_concurrent=0))
    monkeypatch.setattr(token_budget, "budget", lambda: budget)
    provider.ensure_auth = lambda: None  # type: ignore[method-assign]

    async def _client():
        return client
    provider._get_client = _client  # type: ignore[method-assign]
    provider._balance_now = lambda tok: 1.0  # type: ignore[method-assign]


class _SpyClient:
    """记录 send 调用；到 send 就抛错停住（不往下走闸门）。"""

    def __init__(self):
        self.sent_tokens: list[str] = []

    def build_request(self, method, url, *, json=None, headers=None, timeout=None):
        return {"headers": headers or {}}

    async def send(self, req, *, stream=False):
        tok = (req.get("headers") or {}).get("xhx_token") or \
              str((req.get("headers") or {}).get("Authorization", ""))
        self.sent_tokens.append(tok)
        raise RuntimeError("stop-here")


def test_forward_skips_account_at_token_budget(monkeypatch):
    """号1 token 预算到顶、号2 有余量 → 打号2；号1 一次上游都不碰。

    与请求数窗口并列的闸门：2026-12-03 被封的号没有一个碰到 28/5min，
    全是 token 量先到顶。选号时就得跳过，不能打上去看 429 再退。
    """
    import asyncio
    import time
    from buddy_proxy.raccoon.provider import RaccoonProvider

    b = TokenBudget(tpm=1000, tpm_5min=0, daily=0)
    # forward 内部用真实 monotonic，预填也要用真实时间（假时间会出窗）
    b.record("a1", 1000, now=time.monotonic())

    provider = RaccoonProvider()
    spy = _SpyClient()
    _patch_forward_env(monkeypatch, provider, [_acct("a1"), _acct("a2")],
                       budget=b, client=spy)
    try:
        asyncio.run(provider.forward(
            {"model": "sn-glm-5-3", "stream": True, "messages": []}, "openai"))
    except Exception:  # noqa: BLE001 - spy 故意在 send 抛错，只看谁被 send
        pass

    assert spy.sent_tokens and all("a2" in t for t in spy.sent_tokens), \
        f"只该打号2，实际 send 的 token：{spy.sent_tokens}"


def test_forward_all_at_token_budget_returns_429_with_reason(monkeypatch):
    """所有号 token 预算都到顶 → 429 说清「哪个窗口、多久恢复」，零上游调用。

    文案必须与请求数窗口的「频率上限」区分开：token 预算恢复要几分钟到几小时，
    调用方（model_order）按 retry_after 换通道，报错了会空等。
    """
    import asyncio
    import time
    from fastapi import HTTPException
    from buddy_proxy.raccoon.provider import RaccoonProvider

    b = TokenBudget(tpm=1000, tpm_5min=0, daily=0)
    for aid in ("a1", "a2"):
        b.record(aid, 1000, now=time.monotonic())

    provider = RaccoonProvider()
    spy = _SpyClient()
    _patch_forward_env(monkeypatch, provider, [_acct("a1"), _acct("a2")],
                       budget=b, client=spy)

    with pytest.raises(HTTPException) as ei:
        asyncio.run(provider.forward(
            {"model": "sn-glm-5-3", "stream": True, "messages": []}, "openai"))
    assert ei.value.status_code == 429
    err = ei.value.detail["error"]
    assert "token 预算" in err["message"]
    assert "tpm" in err["message"]
    assert "未打上游" in err["message"]
    assert err["retry_after_s"] > 0
    # 结构化原因：面板/调用方据此分情况
    assert err["budget"] and err["budget"][0]["kind"] == "tpm"
    assert spy.sent_tokens == [], "全部到顶时不该碰上游"


def test_forward_pool_1h_limit_returns_429_with_reason(monkeypatch):
    """全池 1h 窗口到顶 → 所有号一起 429，文案点出 pool_1h，零上游调用。"""
    import asyncio
    import time
    from fastapi import HTTPException
    from buddy_proxy.raccoon.provider import RaccoonProvider

    b = TokenBudget(tpm=0, tpm_5min=0, daily=0, pool_1h=1000)
    now = time.monotonic()
    b.record("a1", 1000, now=now)  # 全池桶由 a1 打满

    provider = RaccoonProvider()
    spy = _SpyClient()
    _patch_forward_env(monkeypatch, provider, [_acct("a1"), _acct("a2")],
                       budget=b, client=spy)

    with pytest.raises(HTTPException) as ei:
        asyncio.run(provider.forward(
            {"model": "sn-glm-5-3", "stream": True, "messages": []}, "openai"))
    assert ei.value.status_code == 429
    err = ei.value.detail["error"]
    assert "token 预算" in err["message"]
    assert "pool_1h" in err["message"]
    assert "未打上游" in err["message"]
    assert err["budget"][0]["kind"] == "pool_1h"
    assert err["retry_after_s"] > 0
    assert spy.sent_tokens == []


def test_record_prompt_tokens_reads_usage_from_payload():
    """记账只认 ``usage.prompt_tokens``；缺失/非正数不记（宁可少记不瞎估）。"""
    from buddy_proxy.raccoon.provider import _record_prompt_tokens

    b = TokenBudget(tpm=10_000, tpm_5min=0, daily=0)
    # record 内部用真实 monotonic，查询也要用真实时间（假时间会出窗）
    import time
    now = time.monotonic()
    assert _record_prompt_tokens(b, "a", {"usage": {"prompt_tokens": 150_000}}) == 150_000
    # 记账真的发生了：150K ≥ 10K，到顶
    assert b.has_capacity("a", now=now) is False

    # 缺失 / 非正数 / 类型错：不记
    b2 = TokenBudget(tpm=10_000, tpm_5min=0, daily=0)
    assert _record_prompt_tokens(b2, "a", None) == 0
    assert _record_prompt_tokens(b2, "a", {}) == 0
    assert _record_prompt_tokens(b2, "a", {"usage": {}}) == 0
    assert _record_prompt_tokens(b2, "a", {"usage": {"prompt_tokens": 0}}) == 0
    assert _record_prompt_tokens(b2, "a", {"usage": {"prompt_tokens": "abc"}}) == 0
    assert b2.has_capacity("a", now=now) is True


def test_mark_cooldown_client_blocked_triggers_cascade(monkeypatch):
    """200109 → ``failover.mark_cooldown(client_blocked=True)`` 同时触发全池级联。

    钩子挂在 mark_cooldown 而不是 provider：那是 200109 的唯一入口（HTTP 4xx
    和首事件闸门两条路径都经过它）。
    """
    from buddy_proxy.raccoon import failover

    b = TokenBudget(tpm=1000, tpm_5min=0, daily=0)
    monkeypatch.setattr(token_budget, "budget", lambda: b)
    # 隔离真实 tracker
    monkeypatch.setattr(failover, "_tracker",
                        type("T", (), {"mark": lambda self, *a, **k: 0.0})())
    monkeypatch.setattr(failover, "_probe_pending", set())
    monkeypatch.setattr(failover, "_risk_streak", {})
    monkeypatch.setattr(failover, "_risk_last_hit", {})

    failover.mark_cooldown("bad", client_blocked=True, reason="test")
    snap = b.snapshot()
    assert snap["cascade_left_s"] > 0, "200109 必须触发全池级联刹车"
    # 被封的号登记了慢启动（解封时才生效）
    assert "bad" in b._slow_pending


def test_available_accounts_starts_slow_start_for_client_blocked(monkeypatch):
    """200109 冷却到点、第一次被当成可用 → 慢启动开始（阈值减半 10 分钟）。

    ``available_accounts`` 是唯一知道「解封时刻」的地方——冷却时长 4h→24h
    递进，mark 时拿不到。
    """
    from buddy_proxy.raccoon import failover

    b = TokenBudget(tpm=1000, tpm_5min=0, daily=0)
    monkeypatch.setattr(token_budget, "budget", lambda: b)
    monkeypatch.setattr(failover, "list_accounts", lambda: [_acct("a1")])
    monkeypatch.setattr(failover, "cooldown_left", lambda aid: (0.0, ""))
    monkeypatch.setattr(failover, "model_cooldown_left", lambda aid, m: (0.0, ""))
    monkeypatch.setattr(failover, "_probe_pending", {"a1"})
    monkeypatch.setattr(failover, "probe_target", lambda: "a1")
    monkeypatch.setattr(failover, "diagnose_available", lambda *a, **k: None)

    # 没登记过 200109：不该进慢启动
    failover.available_accounts("m")
    assert "a1" not in b._slow_until

    # 登记过 200109（mark_cooldown 时记的）：解封 → 慢启动
    b.note_client_blocked("a1")
    b._cascade_until = 0.0  # 清掉级联，单独验证慢启动
    failover.available_accounts("m")
    assert "a1" in b._slow_until
    b.record("a1", 600)
    assert b.has_capacity("a1") is False, "慢启动期间阈值必须减半"


# ---------------------------------------------------------------------------
# 2026-12-03 实战后调强：级联 90min + 再犯号 4h/1/4
# ---------------------------------------------------------------------------

def test_cascade_window_is_90min():
    """2026-12-03 四个号横跨 33 分钟陆续被封——30min 的级联根本覆盖不到后面的号。
    90min 给一整轮封号波留 buffer。改动 CASCADE_S 常量本身要在这里留痕。"""
    assert CASCADE_S >= 90 * 60.0, "级联窗口不能比 90min 短，否则跨号陆续封的场景会漏"


def test_recidivist_observation_is_4h_and_quarter():
    """再犯号观察期 4h + 阈值 1/4：10min 减半力度不够，要让再犯号只接零散请求。"""
    assert SLOW_START_S >= 4 * 3600.0, "再犯号观察期至少 4h"
    assert SLOW_START_SCALE <= 0.25, "再犯号阈值系数必须 ≤ 1/4"


def test_recidivist_scale_is_quarter_not_half():
    """级联减半是 0.5，再犯号观察期必须是更狠的 0.25。两种降档不叠加，取更狠的。"""
    b = TokenBudget(tpm=1000, tpm_5min=0, daily=0)
    now = 50_000.0
    b.note_client_blocked("a", now=now)
    # 让级联还在，同时启动慢启动——观察期应该压过级联，取 0.25
    b.note_unblocked("a", now=now)
    assert b._scale("a", now=now + 1) == 0.25
    # 同时刻没被封过的另一个号只是级联减半
    assert b._scale("other", now=now + 1) == 0.5


def test_recidivist_blocks_at_quarter_threshold():
    """再犯号在观察期内的拦截阈值是基础阈值的 1/4，不是 1/2。"""
    b = TokenBudget(tpm=1000, tpm_5min=0, daily=0)
    now = 60_000.0
    b.note_client_blocked("a", now=now)
    b._cascade_until = 0.0  # 清级联，单独看再犯号
    b.note_unblocked("a", now=now)
    # 写 300 token：基础阈值 1000；1/4 = 250。300 ≥ 250 → 拦
    b.record("a", 300, now=now + 1)
    assert b.has_capacity("a", now=now + 2) is False, "再犯号阈值 1/4=250，300 必须拦"
    # 出观察期后阈值恢复 1000，300 放行
    assert b.has_capacity("a", now=now + SLOW_START_S + 1) is True
