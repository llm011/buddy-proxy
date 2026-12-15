"""raccoon 按 token 量的闸门：单号短窗（1 分钟 / 5 分钟）+ 全池小时窗口 + 日累计
+ 级联刹车 + 解封慢启动。

## 为什么需要它（2026-12-03 实测）

现有的 :class:`~buddy_proxy.raccoon.rate_limit.AccountRateWindow` 只数**请求个数**
（12/min · 28/5min）。那天两台机器 9 个号在同一天全部吃到 200109（非官方客户端
封禁，4h→24h 递进），而被封前没有任何一个号碰到 28/5min 的线——本机两个号峰值
都是 24/5min。把 ``logs/metrics.jsonl`` 按账号摊开看，被封前的形态是：

* **短窗 token 量**：本机两个号被封前 1 分钟各打了 1.16M / 1.23M prompt token，
  5 分钟 3.3M / 3.6M；远端 16:00 那轮每个号封前 10 分钟 2M–7.8M。
* **日累计**：远端被封的号当天累计 5M–15.4M prompt；本机两个号 14 分钟就各打了
  6.3M / 7.8M。
* **缓存按全价计**：每条请求 12–17 万 token，``cached_tokens`` 占 99%，真正新算
  的只有几百到两千。如果上游按 uncached 算根本不该触发——所以预算必须按**完整
  prompt_tokens** 记，不能扣缓存。

还有一个限流器救不了的形态：远端 …ecf24a 闲置 16 小时后，16:53 **第一条**请求
就吃了 200109。这不是量的问题，是账号还在上游的观察期里。所以 200109 解封后
不能立刻全速——再犯号进入 ``SLOW_START_S``（4h）的观察期，期间阈值降到
``SLOW_START_SCALE``（1/4）。这是 2026-12-03 那次实战后调强的：之前 10 分钟
减半根本不够，得覆盖一整个下午。

## 阈值从哪来

全部是从封号点**反推**的，偏保守：

* ``DEFAULT_TPM`` / ``DEFAULT_TPM_5MIN``：2026-12-03 初版取 1M / 4M；2026-12-15
  9 个号连续 200109 的形态里旧闸门全程未触发（封号前单号 1 分钟峰值 45.5–54 万、
  5 分钟 131–149 万），于是收紧到 400K / 1M。同日实测 400K / 1M 对正常用量误伤太重
  （12-15 单号拦截 7–8%，叠加 12M 全池后 61%），用户反馈「用不了多久就没了」，
  依 `logs/metrics.jsonl` 请求级模拟重新放到 1.5M / 5M：近七天仅 12-12 高峰
  拦到 10%，其余日子 0。
* ``DEFAULT_POOL_1H``：2026-12-15 新增全池滚动 1 小时窗口，默认 40M。当天 01 时
  全池 3793 万、02 时 873 万，峰值 01:42 单分钟 381 万；历史命中簇前 60 分钟全池
  常见 16–52M。单号闸门管不住「多号一起高频轮转」的池级形态。12M 初版在正常日
  拦 40%+，按同一模拟放宽到 40M（取历史危险区下沿之上、只在极端峰值触发）。
  级联刹车时同样减半（与短窗一致）。
* ``DEFAULT_DAILY``：**2026-12-12 起默认 40M**，作为单号一天的硬顶（0 = 不限）。
  历史：12-06 从 12M 调到 10M，12-07 放宽到 20M，12-12 上午按用户要求临时去掉
  日上限，同日复核 ``logs/metrics.jsonl`` 后重新开成 40M —— 40M 取自实测最高
  单号日量（11-27 …2c85 的 44.7M prompt）往下留余量，同时远高于 12-10 之后稳定
  跑在 21–22M 的常态，不会误伤。日窗口**不参与**级联/慢启动降档：一个号被封就
  把全池日额度砍半，会把整个池子的恢复时间推到明天，而 200109 没有证据是日总量
  触发的。短窗（TPM / 5 分钟）仍是 200109 的主力防护。
* 级联刹车 ``CASCADE_S``：远端 16:00 那轮明显是级联——第一个号 50 条才倒，后面
  几个 24–31 条就倒。池子里有一个被盯上，其它的会更快被牵连，所以任一号吃
  200109 就把其它号的阈值砍半一段时间，而不是只冷却那一个。全池 1h 窗口同样
  吃级联减半，但不吃单号慢启动（慢启动只压那一个号）。

## 与 CooldownTracker 的关系

预算到顶**不写** CooldownTracker：那是「上游明确拒绝」的状态，会落盘、会探路。
预算是本地预防性闸门，到顶就换号，所有号都到顶才 429。但面板要能分清「为什么
停」，所以 :meth:`stop_reason` 给出结构化原因，由 ``failover.accounts_status``
透出。
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any

#: 单账号 1 分钟 prompt token 上限。2026-12-15 按当天 9 个号连续 200109 的数据
#: 下调到 40 万，但实测对正常流量误伤太重（12-15 单号 7–8%、叠加全池 61% 拦截），
#: 用户要求加大后放宽到 1.5M：近七天请求级模拟只有 12-12 高峰（单号峰值 1.5M）
#: 才会踩到。
DEFAULT_TPM = 1_500_000

#: 单账号 5 分钟 prompt token 上限。封号前单号 5 分钟峰值 131–149 万（旧 4M 闸门
#: 远高于此），收紧到 1M 后误伤正常日，按模拟放宽到 5M（只拦 12-12 那类 4.3M 高峰）。
DEFAULT_TPM_5MIN = 5_000_000

#: 单账号当日（滚动 24h）prompt token 上限。**0 = 不限制**。
#: 2026-12-12 定为 40M 硬顶：实测单号最高一天跑过 44.7M（11-27 …2c85），而
#: 12-10 之后短窗闸门生效后稳定在 21–22M，40M 既留出余量又不会误伤常态。
#: 面板会显示「今日 x/40.0M · 剩余 N 小时」，打满后该号停到窗口滑出。
#: 日窗口**不参与**级联/慢启动降档（见 ``_within``），否则池里一个号被封就把
#: 全池日额度砍半。需要放开设 ``RACCOON_DAILY_TOKENS=0``。
DEFAULT_DAILY = 40_000_000

#: 全池（所有账号合计）滚动 1 小时 prompt token 上限。**0 = 不限制**。
#: 2026-12-15 9 个号依次 200109 的当天：01 时全池 3793 万、02 时 873 万，峰值
#: 01:42 单分钟 381 万；历史命中簇前 60 分钟全池常见 16–52M。单号闸门管不住
#: 「多号一起高频轮转」这个上游看到的池级形态，所以补一个全池小时窗口。初版
#: 12M 在正常日拦下 40%+ 请求，按同一请求级模拟放宽到 40M（只在 12-12 那类
#: 全池小时 40M+ 的高峰触发）。级联刹车时同样减半（与短窗一致）。
#: 需要放开设 ``RACCOON_POOL_1H_TOKENS=0``。
DEFAULT_POOL_1H = 40_000_000

#: 级联刹车持续时长：任一账号吃 200109 后，其它账号阈值减半这么久。
#: 2026-12-03 那次实战：四个号横跨 33 分钟陆续被封，30min 的级联根本覆盖不到
#: 后面几个。改到 90min——足够覆盖一整轮封号波的扩散窗口。
CASCADE_S = 90 * 60.0

#: 再犯号观察期：200109 冷却结束后，前这么久阈值降到 1/4（不是减半）。
#: 为什么不是 10 分钟减半：观察期是上游的一整轮会话评估，不是「缓冲一下就好」。
#: 2026-12-03 实测远端 …ecf24a 闲置 16h 后第一条就被封——说明上游的「既往
#: 违规权重」衰减得很慢。再犯号至少覆盖一整个下午（4h）才合理，且力度要更大
#: （1/4 而不是 1/2），否则等于白降。
SLOW_START_S = 4 * 3600.0

#: 再犯号阈值系数。1/4 对应「降到之前的 25%」——明显低于正常号的 1/2 级联力度，
#: 让再犯号在观察期内只能承担零散请求。
SLOW_START_SCALE = 0.25

#: 三个窗口的秒数（写死：阈值是按这三个口径标定的）。
_WIN_1MIN_S = 60.0
_WIN_5MIN_S = 300.0
_WIN_1H_S = 3600.0
_WIN_DAY_S = 24 * 3600.0


def _env_int(name: str, default: int) -> int:
    import os
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


class TokenBudget:
    """按账号的 token 预算（滑动窗口；只记账不排队，到顶由调用方换号）。"""

    def __init__(self, *, tpm: int | None = None, tpm_5min: int | None = None,
                 daily: int | None = None, pool_1h: int | None = None) -> None:
        self._tpm = DEFAULT_TPM if tpm is None else max(0, int(tpm))
        self._tpm_5min = DEFAULT_TPM_5MIN if tpm_5min is None else max(0, int(tpm_5min))
        self._daily = DEFAULT_DAILY if daily is None else max(0, int(daily))
        self._pool_1h = DEFAULT_POOL_1H if pool_1h is None else max(0, int(pool_1h))
        # account_id -> deque[(ts, prompt_tokens)]
        self._events: dict[str, deque[tuple[float, int]]] = {}
        # 全池滚动 1 小时事件（不按账号分桶）：上游看到的是整个池子的调用形态。
        self._pool_events: deque[tuple[float, int]] = deque()
        self._lock = threading.Lock()
        # 级联刹车：到期时刻（monotonic）。0 = 没在刹车中。
        self._cascade_until = 0.0
        # 慢启动：account_id -> 减半截止时刻（monotonic）。
        self._slow_until: dict[str, float] = {}
        # 被封过、还没解封的账号（解封时才定慢启动截止时刻）。
        self._slow_pending: set[str] = set()
        self._slow_lock = threading.Lock()

    @classmethod
    def from_env(cls) -> "TokenBudget":
        return cls(
            tpm=_env_int("RACCOON_TPM", DEFAULT_TPM),
            tpm_5min=_env_int("RACCOON_TPM_5MIN", DEFAULT_TPM_5MIN),
            daily=_env_int("RACCOON_DAILY_TOKENS", DEFAULT_DAILY),
            pool_1h=_env_int("RACCOON_POOL_1H_TOKENS", DEFAULT_POOL_1H),
        )

    # ---- 配置 ---------------------------------------------------------

    @property
    def tpm(self) -> int:
        return self._tpm

    @property
    def tpm_5min(self) -> int:
        return self._tpm_5min

    @property
    def daily(self) -> int:
        return self._daily

    @property
    def pool_1h(self) -> int:
        return self._pool_1h

    # ---- 级联 / 慢启动 -------------------------------------------------

    def trigger_cascade(self, *, now: float | None = None) -> None:
        """任一账号吃到 200109：全池阈值减半 ``CASCADE_S``。

        为什么是全池：2026-12-03 远端 16:00 那轮，第一个号 50 条才倒，后面几个
        24–31 条就倒——池子里有一个被盯上，其它的会更快被牵连。只冷却那一个号
        等于让剩下的号以全速继续给上游发「同一批账号在高频调用」的信号。
        """
        now = time.monotonic() if now is None else now
        with self._lock:
            self._cascade_until = max(self._cascade_until, now + CASCADE_S)

    def note_client_blocked(self, account_id: str, *, now: float | None = None) -> None:
        """账号吃 200109：记下它的解封慢启动起点，并触发全池级联刹车。

        慢启动的截止时刻在**解封时**才定（见 :meth:`note_unblocked`），这里只
        登记「这个号被封过」。分开两步是因为 200109 的冷却是 4h→24h 递进的，
        这里拿不到确切时长。
        """
        with self._slow_lock:
            self._slow_pending.add(account_id)
        self.trigger_cascade(now=now)

    def note_unblocked(self, account_id: str, *, now: float | None = None) -> None:
        """账号的 200109 冷却结束：接下来 ``SLOW_START_S`` 阈值降到 ``SLOW_START_SCALE``。

        远端 …ecf24a 闲置 16 小时后第一条请求就吃了 200109——解封不等于上游
        放下戒心，再犯号要进入长观察期（4h）+ 强降档（1/4）。
        """
        now = time.monotonic() if now is None else now
        with self._slow_lock:
            if account_id in self._slow_pending:
                self._slow_pending.discard(account_id)
                self._slow_until[account_id] = now + SLOW_START_S

    def _cascade_scale(self, now: float) -> float:
        """全池窗口的阈值系数：只有级联刹车减半，慢启动只针对单号。"""
        return 0.5 if self._cascade_until > now else 1.0

    def _scale(self, account_id: str, now: float) -> float:
        """该账号此刻的阈值系数。1.0 = 全速；0.5 = 级联减半；0.25 = 再犯号观察期。

        调用方须持有 ``_lock``。级联和再犯号不叠加——取更狠的那个（再犯号）。
        """
        scale = 1.0
        if self._cascade_until > now:
            scale = 0.5
        slow = self._slow_until.get(account_id)
        if slow is not None and slow > now:
            scale = min(scale, SLOW_START_SCALE)
        return scale

    # ---- 查询 ---------------------------------------------------------

    def _sums(self, dq: "deque[tuple[float, int]]", now: float) -> tuple[int, int, int]:
        """修剪出窗记录，返回 ``(1 分钟内, 5 分钟内, 24h 内)`` 的 prompt token 和。

        调用方须持有 ``self._lock``。先按最长的窗口剪，再在剩下的里数短窗。
        """
        cutoff_day = now - _WIN_DAY_S
        while dq and dq[0][0] <= cutoff_day:
            dq.popleft()
        s_day = sum(tok for _, tok in dq)
        cutoff5 = now - _WIN_5MIN_S
        s5 = sum(tok for t, tok in dq if t > cutoff5)
        cutoff1 = now - _WIN_1MIN_S
        s1 = sum(tok for t, tok in dq if t > cutoff1)
        return s1, s5, s_day

    def _pool_sum(self, now: float) -> int:
        """修剪并返回全池滚动 1 小时的 prompt token 和。调用方须持有 ``_lock``。"""
        cutoff = now - _WIN_1H_S
        while self._pool_events and self._pool_events[0][0] <= cutoff:
            self._pool_events.popleft()
        return sum(tok for _, tok in self._pool_events)

    def has_capacity(self, account_id: str, *, now: float | None = None) -> bool:
        """该账号此刻所有窗口（含全池 1h）是否都还有余量（不记账，供选号用）。"""
        if (self._tpm <= 0 and self._tpm_5min <= 0 and self._daily <= 0
                and self._pool_1h <= 0):
            return True
        now = time.monotonic() if now is None else now
        with self._lock:
            dq = self._events.get(account_id)
            s1, s5, sd = self._sums(dq, now) if dq else (0, 0, 0)
            p1 = self._pool_sum(now)
            scale = self._scale(account_id, now)
            pool_scale = self._cascade_scale(now)
        if not self._within(s1, s5, sd, scale):
            return False
        if self._pool_1h > 0 and p1 >= self._pool_1h * pool_scale:
            return False
        return True

    def _within(self, s1: int, s5: int, sd: int, scale: float) -> bool:
        if self._tpm > 0 and s1 >= self._tpm * scale:
            return False
        if self._tpm_5min > 0 and s5 >= self._tpm_5min * scale:
            return False
        # 级联/再犯降档只收短短窗口。24h 预算是长期消耗护栏，不因「别的号
        # 被封」减半：那会把整个池子的恢复时间推到明天，且没有证据表明
        # 200109 由日总量触发。日累计仍保留，不是完全放开。
        if self._daily > 0 and sd >= self._daily:
            return False
        return True

    def record(self, account_id: str, prompt_tokens: int, *,
               now: float | None = None) -> None:
        """登记一次已结算的请求（按**完整** prompt_tokens，不扣缓存）。"""
        if prompt_tokens <= 0:
            return
        if (self._tpm <= 0 and self._tpm_5min <= 0 and self._daily <= 0
                and self._pool_1h <= 0):
            return
        now = time.monotonic() if now is None else now
        with self._lock:
            dq = self._events.setdefault(account_id, deque())
            self._sums(dq, now)
            dq.append((now, int(prompt_tokens)))
            self._pool_sum(now)
            self._pool_events.append((now, int(prompt_tokens)))

    def recovery_in(self, account_id: str, *, now: float | None = None) -> float:
        """距离该账号重新有余量还要多少秒（0 = 现在就有）。

        三个窗口取最大。日窗口到顶要等最老一条出 24h 窗——可能很久，面板据此
        显示「剩余 N 小时」。
        """
        now = time.monotonic() if now is None else now
        with self._lock:
            dq = self._events.get(account_id)
            s1, s5, sd = self._sums(dq, now) if dq else (0, 0, 0)
            p1 = self._pool_sum(now)
            scale = self._scale(account_id, now)
            pool_scale = self._cascade_scale(now)
            wait = 0.0
            if self._tpm > 0 and s1 >= self._tpm * scale:
                cutoff1 = now - _WIN_1MIN_S
                # 要等到窗口内的和降到阈值以下：逐条把最老的出窗，看够不够
                acc = s1
                for t, tok in dq:
                    if t <= cutoff1:
                        continue
                    acc -= tok
                    if acc < self._tpm * scale:
                        wait = max(wait, t + _WIN_1MIN_S - now)
                        break
            if self._tpm_5min > 0 and s5 >= self._tpm_5min * scale:
                cutoff5 = now - _WIN_5MIN_S
                acc = s5
                for t, tok in dq:
                    if t <= cutoff5:
                        continue
                    acc -= tok
                    if acc < self._tpm_5min * scale:
                        wait = max(wait, t + _WIN_5MIN_S - now)
                        break
            if self._daily > 0 and sd >= self._daily:
                acc = sd
                for t, tok in dq or ():
                    acc -= tok
                    if acc < self._daily:
                        wait = max(wait, t + _WIN_DAY_S - now)
                        break
            if self._pool_1h > 0 and p1 >= self._pool_1h * pool_scale:
                cutoff1h = now - _WIN_1H_S
                acc = p1
                for t, tok in self._pool_events:
                    if t <= cutoff1h:
                        continue
                    acc -= tok
                    if acc < self._pool_1h * pool_scale:
                        wait = max(wait, t + _WIN_1H_S - now)
                        break
        return max(0.0, wait)

    def stop_reason(self, account_id: str, *, now: float | None = None) -> dict[str, Any] | None:
        """该账号若因预算到顶而不可用，返回结构化原因；否则 ``None``。

        面板据此分情况展示：``tpm`` / ``tpm_5min`` / ``pool_1h`` / ``daily``
        四档（优先级 daily > pool_1h > tpm_5min > tpm），再叠加
        ``cascade`` / ``slow_start`` 说明「为什么阈值比平时低」。

        **命中 ``daily`` 时不报降档**：日窗口不参与级联/慢启动（见 :meth:`_within`），
        命中它时把 ``cascade`` / ``slow_start`` 置 False——否则面板会显示
        「今日 40.0M/40.0M（池内有号被封，阈值减半）」，而日额度根本没减半，
        这个说明是假的。``scale`` 仍如实给出（短窗阈值确实被降档了），
        由调用方按 ``kind`` 决定要不要拿它解释。
        """
        now = time.monotonic() if now is None else now
        with self._lock:
            dq = self._events.get(account_id)
            s1, s5, sd = self._sums(dq, now) if dq else (0, 0, 0)
            p1 = self._pool_sum(now)
            scale = self._scale(account_id, now)
            pool_scale = self._cascade_scale(now)
            cascade = self._cascade_until > now
            slow = self._slow_until.get(account_id, 0.0) > now
        hit = None
        if self._daily > 0 and sd >= self._daily:
            hit = "daily"
        elif self._pool_1h > 0 and p1 >= self._pool_1h * pool_scale:
            hit = "pool_1h"
        elif self._tpm_5min > 0 and s5 >= self._tpm_5min * scale:
            hit = "tpm_5min"
        elif self._tpm > 0 and s1 >= self._tpm * scale:
            hit = "tpm"
        if hit is None:
            return None
        return {
            "kind": hit,
            "used": {"tpm": s1, "tpm_5min": s5, "daily": sd, "pool_1h": p1},
            "limit": {
                "tpm": int(self._tpm * scale),
                "tpm_5min": int(self._tpm_5min * scale),
                "daily": int(self._daily),
                "pool_1h": int(self._pool_1h * pool_scale),
            },
            "scale": scale,
            # 日窗口不参与降档，命中 daily 时不得报「阈值减半」，否则面板说明是假的。
            "cascade": cascade and hit != "daily",
            # 全池窗口只吃级联降档，不吃单号慢启动。
            "slow_start": slow and hit not in ("daily", "pool_1h"),
            "seconds_left": round(self.recovery_in(account_id, now=now), 1),
        }

    def snapshot(self) -> dict[str, Any]:
        """诊断用：全池状态（不含秘密）。"""
        now = time.monotonic()
        with self._lock:
            return {
                "tpm": self._tpm, "tpm_5min": self._tpm_5min, "daily": self._daily,
                "pool_1h": self._pool_1h,
                "pool_1h_sum": self._pool_sum(now),
                "pool_scale": self._cascade_scale(now),
                "cascade_left_s": round(max(0.0, self._cascade_until - now), 1),
                "accounts": {
                    aid: {"sums": self._sums(dq, now),
                          "scale": self._scale(aid, now)}
                    for aid, dq in self._events.items()
                },
            }

    def clear(self, account_id: str | None = None) -> None:
        """清掉记账（删账号 / 测试隔离用；``None`` 清全部）。"""
        with self._lock:
            if account_id is None:
                self._events.clear()
                self._pool_events.clear()
                self._cascade_until = 0.0
            else:
                self._events.pop(account_id, None)
        with self._slow_lock:
            if account_id is None:
                self._slow_until.clear()
                self._slow_pending.clear()
            else:
                self._slow_until.pop(account_id, None)
                self._slow_pending.discard(account_id)


#: 进程级单例（与 provider 同生命周期）。
_budget = TokenBudget.from_env()
def budget() -> TokenBudget:
    """取进程级 token 预算（测试可 monkeypatch 本函数或直接换 ``_budget``）。"""
    return _budget
