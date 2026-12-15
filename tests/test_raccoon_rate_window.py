"""raccoon 滑动窗口频率闸门：到顶换号、全顶直拒、不打上游。

## 为什么是这两个阈值（2026-11-24/25 实测，见 rate_limit.py 顶部注释）

5 分钟窗口 **32 次不触发 / 33 次触发** 200108；单分钟 18 次单独不触发。
所以主阈值在 5 分钟窗口（默认 28，留 ~15% 余量），单分钟 12 只是防突发。

## 这组测试锁什么

* **阈值边界**：28 放行、29 拦；12 放行、13 拦——改常量必须同步这里。
* **滑动**：老记录出窗后余量回来，不是「到了 N 点清零」的固定窗口。
* **全顶直拒**：所有号都到顶时 ``forward()`` 返回 429，且**一次上游都没发**
  （``client.send`` 零调用）——这是用户明确要的「都到极限就别再试了」。
* **到顶前换号**：号1 到顶、号2 有余量 → 请求打号2，号1 零上游调用。
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from buddy_proxy.raccoon import rate_limit
from buddy_proxy.raccoon.rate_limit import (
    DEFAULT_RATE_PER_5MIN,
    DEFAULT_RATE_PER_MIN,
    AccountRateWindow,
)


# ---------------------------------------------------------------------------
# 单元：AccountRateWindow
# ---------------------------------------------------------------------------

def test_5min_window_boundary():
    """5 分钟窗口：28 放行，第 29 个拦。常量改了这里必须跟着改。"""
    assert DEFAULT_RATE_PER_5MIN == 28
    w = AccountRateWindow(per_minute=0, per_5min=28)  # 关 1 分钟，单测 5 分钟
    now = 1000.0
    for _ in range(28):
        assert w.has_capacity("a", now=now)
        w.record("a", now=now)
    assert w.has_capacity("a", now=now) is False, "第 29 个必须拦（实测 33 触发风控）"
    # counts() 是诊断口径，报真实计数、不随开关变：28 条都在 1 分钟内
    assert w.counts("a", now=now) == (28, 28)


def test_1min_window_boundary():
    """1 分钟窗口：12 放行，第 13 个拦（即使 5 分钟窗口还很空）。"""
    assert DEFAULT_RATE_PER_MIN == 12
    w = AccountRateWindow(per_minute=12, per_5min=0)
    now = 1000.0
    for _ in range(12):
        assert w.has_capacity("a", now=now)
        w.record("a", now=now)
    assert w.has_capacity("a", now=now) is False
    assert w.counts("a", now=now) == (12, 12)


def test_window_slides_not_fixed_bucket():
    """是滑动窗口不是固定桶：老记录出窗后余量回来，不需要等整点。

    固定桶会在 N 分钟边界处「瞬间清零」，允许边界前后各打满一次 = 实际翻倍；
    滑动窗口任意时刻回看都 ≤ 上限。
    """
    w = AccountRateWindow(per_minute=0, per_5min=3)
    t0 = 2000.0
    for i in range(3):
        w.record("a", now=t0 + i)
    # 三个都在窗内 → 满
    assert w.has_capacity("a", now=t0 + 10) is False
    # 第一条（t0）在 t0+300 出窗（含边界：<=cutoff 即出）
    assert w.has_capacity("a", now=t0 + 300) is True
    assert w.counts("a", now=t0 + 300) == (0, 2)
    # 第二条 t0+1 还在
    assert w.has_capacity("a", now=t0 + 300.5) is True
    assert w.counts("a", now=t0 + 300.5) == (0, 2)


def test_per_account_isolation():
    """窗口按账号隔离：号1 打满不影响号2。"""
    w = AccountRateWindow(per_minute=0, per_5min=2)
    now = 3000.0
    w.record("a1", now=now)
    w.record("a1", now=now)
    assert w.has_capacity("a1", now=now) is False
    assert w.has_capacity("a2", now=now) is True


def test_zero_disables_each_window():
    """0 = 关闭该窗口（与并发闸门口径一致）。两个都 0 等于不限。"""
    w = AccountRateWindow(per_minute=0, per_5min=0)
    now = 4000.0
    for _ in range(100):
        assert w.has_capacity("a", now=now)
        w.record("a", now=now)
    assert w.has_capacity("a", now=now) is True
    # record 在全关时连记都不记（省内存）
    assert w.counts("a", now=now) == (0, 0)


def test_recovery_in_waits_for_oldest_to_expire():
    """恢复时间 = 最老一条出窗的时刻，两个窗口取最大。"""
    w = AccountRateWindow(per_minute=0, per_5min=2)
    t0 = 5000.0
    w.record("a", now=t0)
    w.record("a", now=t0 + 30)
    # 满了；t0 在 t0+300 出窗
    left = w.recovery_in("a", now=t0 + 100)
    assert left == pytest.approx(200.0)
    # 还有余量时为 0
    assert w.recovery_in("b", now=t0 + 100) == 0.0


def test_recovery_in_1min_window_dominates_when_5min_has_room():
    """5 分钟没满、1 分钟满了 → 等 1 分钟内最老那条出 1 分钟窗。"""
    w = AccountRateWindow(per_minute=2, per_5min=100)
    t0 = 6000.0
    w.record("a", now=t0)
    w.record("a", now=t0 + 10)
    # 1 分钟满（2 条），5 分钟远未满
    assert w.has_capacity("a", now=t0 + 20) is False
    left = w.recovery_in("a", now=t0 + 20)
    assert left == pytest.approx(40.0)   # t0 在 t0+60 出 1 分钟窗


def test_clear_and_monotonic_now():
    """clear 能清；不传 now 时用 monotonic（不抛错且计数自洽）。"""
    w = AccountRateWindow(per_minute=5, per_5min=5)
    w.record("a")
    assert w.has_capacity("a") is True
    w.clear("a")
    assert w.counts("a") == (0, 0)
    w.record("b")
    w.clear()
    assert w.counts("b") == (0, 0)


# ---------------------------------------------------------------------------
# 集成：forward() 的选号行为
# ---------------------------------------------------------------------------

def _acct(aid: str):
    return SimpleNamespace(id=aid, alias=None, name=aid)


def _patch_forward_env(monkeypatch, provider, accts, *, window, client):
    """把 forward() 依赖的外部全部换成假的：不发任何网络。"""
    from buddy_proxy.raccoon import failover, provider as prov_mod

    monkeypatch.setattr(failover, "_last_used", {})
    monkeypatch.setattr(failover, "available_accounts", lambda model="": list(accts))
    monkeypatch.setattr(failover, "mark_cooldown", lambda *a, **k: 0.0)
    monkeypatch.setattr(failover, "mark_model_cooldown", lambda *a, **k: 0.0)
    monkeypatch.setattr(failover, "mark_relogin_needed", lambda *a, **k: 0.0)
    monkeypatch.setattr(failover, "cooldown_report", lambda: "")
    monkeypatch.setattr(failover, "model_cooldown_report", lambda m: "")
    monkeypatch.setattr(prov_mod, "ensure_account_token",
                        lambda aid, **k: (f"tok-{aid}", {}))
    monkeypatch.setattr(prov_mod, "_ensure_device_bound", lambda *a, **k: None)
    monkeypatch.setattr(rate_limit, "window", lambda: window)
    monkeypatch.setattr(rate_limit, "limiter",
                        lambda: rate_limit.AccountConcurrencyLimiter(max_concurrent=0))
    provider.ensure_auth = lambda: None  # type: ignore[method-assign]
    provider._get_client = _async_return(client)  # type: ignore[method-assign]
    provider._balance_now = lambda tok: 1.0  # type: ignore[method-assign]


def _async_return(value):
    async def _f(*a, **k):
        return value
    return _f


class _SpyClient:
    """记录 send 调用；按 token 返回一个能过首事件闸门的 200 SSE。"""

    def __init__(self):
        self.sent_tokens: list[str] = []

    def build_request(self, method, url, *, json=None, headers=None, timeout=None):
        return {"headers": headers or {}}

    async def send(self, req, *, stream=False):
        tok = (req.get("headers") or {}).get("xhx_token") or \
              str((req.get("headers") or {}).get("Authorization", ""))
        self.sent_tokens.append(tok)
        raise RuntimeError("stop-here")  # 到 send 就够了，不往下走闸门


def _drain_noop(*a, **k):
    pass


def test_forward_all_accounts_at_window_limit_returns_429_without_upstream(monkeypatch):
    """所有号都到顶 → 429「频率上限」，且**零上游调用**。

    这是用户明确要的行为：「如果所有号都到极限，都不要再试了，直接返回异常」。
    断言 send 零调用是关键——哪怕返回了 429，只要打过一次上游就算失败
    （那一次就是给风控窗口续命的信号）。
    """
    from buddy_proxy.raccoon.provider import RaccoonProvider

    w = AccountRateWindow(per_minute=0, per_5min=2)
    now = time.monotonic()
    for aid in ("a1", "a2"):
        w.record(aid, now=now)
        w.record(aid, now=now)

    provider = RaccoonProvider()
    spy = _SpyClient()
    _patch_forward_env(monkeypatch, provider, [_acct("a1"), _acct("a2")],
                       window=w, client=spy)
    monkeypatch.setattr("buddy_proxy.raccoon.provider._drain", _drain_noop)

    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        asyncio.run(provider.forward(
            {"model": "sn-glm-5-3", "stream": True, "messages": []}, "openai"))
    assert ei.value.status_code == 429
    msg = ei.value.detail["error"]["message"]
    assert "频率上限" in msg
    assert "未打上游" in msg
    assert spy.sent_tokens == [], "全部到顶时不该碰上游"
    # 恢复时间字段给调用方换通道用
    assert ei.value.detail["error"]["retry_after_s"] > 0


def test_forward_skips_account_at_limit_and_uses_next(monkeypatch):
    """号1 到顶、号2 有余量 → 打号2；号1 一次上游都不碰。

    「在达到阈值前切号」的核心：到顶的号不是打上去看 429 再退，而是选号时
    就跳过。
    """
    from buddy_proxy.raccoon.provider import RaccoonProvider

    w = AccountRateWindow(per_minute=0, per_5min=2)
    now = time.monotonic()
    w.record("a1", now=now)
    w.record("a1", now=now)

    provider = RaccoonProvider()
    spy = _SpyClient()
    _patch_forward_env(monkeypatch, provider, [_acct("a1"), _acct("a2")],
                       window=w, client=spy)

    try:
        asyncio.run(provider.forward(
            {"model": "sn-glm-5-3", "stream": True, "messages": []}, "openai"))
    except Exception:  # noqa: BLE001 - spy 故意在 send 抛错，只看谁被 send
        pass

    assert spy.sent_tokens and all("a2" in t for t in spy.sent_tokens), \
        f"只该打号2，实际 send 的 token：{spy.sent_tokens}"
    # 号2 的窗口被记了 1 条（真正发出去才记），号1 仍是预填的 2 条
    assert w.counts("a2")[1] == 1
    assert w.counts("a1")[1] == 2


def test_forward_records_only_when_actually_sent(monkeypatch):
    """窗口只记真正 send 的请求：选了号却在 send 前 continue 的不算。

    否则 token 刷新失败这种「没发出去」的也会吃掉窗口额度，白白提前换号。
    """
    from buddy_proxy.raccoon import provider as prov_mod
    from buddy_proxy.raccoon.provider import RaccoonProvider

    w = AccountRateWindow(per_minute=0, per_5min=5)
    provider = RaccoonProvider()
    spy = _SpyClient()
    _patch_forward_env(monkeypatch, provider, [_acct("a1")], window=w, client=spy)
    # token 刷新失败 → 走 AuthError 分支 continue，没到 send
    def _boom(aid, **k):
        raise prov_mod.AuthError("refresh failed")
    monkeypatch.setattr(prov_mod, "ensure_account_token", _boom)

    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        asyncio.run(provider.forward(
            {"model": "sn-glm-5-3", "stream": True, "messages": []}, "openai"))
    assert spy.sent_tokens == []
    assert w.counts("a1") == (0, 0), "没发出去不该占窗口额度"


def test_forward_rechecks_window_after_acquire_queue(monkeypatch):
    """acquire 排队期间窗口被填满 → 拿到 lease 后复查、放掉 lease 换号。

    失败场景：一瞬间 N 个并发全在窗口还空时通过开头检查，然后都卡在
    acquire 排队；不复查的话它们挨个走到 record+send，实际打出去 N > 上限。
    这里让 acquire 的副作用把最后一个空位占掉，模拟「排队期间别的请求填满了」。
    """
    from buddy_proxy.raccoon.provider import RaccoonProvider

    w = AccountRateWindow(per_minute=0, per_5min=3)
    now = time.monotonic()
    w.record("a1", now=now)
    w.record("a1", now=now)          # 2/3：开头快路径放行（还剩 1 个空位）

    class _FillingLimiter:
        """acquire a1 时把窗口最后一个空位占掉——模拟排队期间别的请求先 record。
        a2 不动，让它正常走完 record+send。"""
        max_concurrent = 2

        async def acquire(self, aid, **k):
            if aid == "a1":
                w.record(aid)
            return SimpleNamespace(release=lambda: None)

    provider = RaccoonProvider()
    spy = _SpyClient()
    _patch_forward_env(monkeypatch, provider, [_acct("a1"), _acct("a2")],
                       window=w, client=spy)
    monkeypatch.setattr(rate_limit, "limiter", lambda: _FillingLimiter())

    try:
        asyncio.run(provider.forward(
            {"model": "sn-glm-5-3", "stream": True, "messages": []}, "openai"))
    except Exception:  # noqa: BLE001 - spy 在 send 故意抛错，只看谁被 send
        pass

    # a1 开头通过、acquire 后复查失败 → 没打 a1，换到 a2
    assert spy.sent_tokens and all("a2" in t for t in spy.sent_tokens), \
        f"复查失败该换号，实际 send：{spy.sent_tokens}"
    # a1 的窗口是预填 2 + limiter 占的 1 = 3，没有第 4 条（没 record 就没 send）
    assert w.counts("a1")[1] == 3
    # a2 只被真正的 record 记了 1 条
    assert w.counts("a2")[1] == 1


def test_forward_all_rechecks_fail_still_reports_rate_limit(monkeypatch):
    """两个号都是 acquire 后复查失败 → 仍报「频率上限」而不是「最后错误 n/a」。

    tried 此时已经是 2（复查前就加过），不能用 tried == 0 判全跳过。
    """
    from buddy_proxy.raccoon.provider import RaccoonProvider

    w = AccountRateWindow(per_minute=0, per_5min=1)   # 空窗开头放行，acquire 占满即复查失败

    class _FillingLimiter:
        max_concurrent = 2

        async def acquire(self, aid, **k):
            w.record(aid)               # 占掉唯一空位
            return SimpleNamespace(release=lambda: None)

    provider = RaccoonProvider()
    spy = _SpyClient()
    _patch_forward_env(monkeypatch, provider, [_acct("a1"), _acct("a2")],
                       window=w, client=spy)
    monkeypatch.setattr(rate_limit, "limiter", lambda: _FillingLimiter())

    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        asyncio.run(provider.forward(
            {"model": "sn-glm-5-3", "stream": True, "messages": []}, "openai"))
    assert ei.value.status_code == 429
    assert "频率上限" in ei.value.detail["error"]["message"]
    assert spy.sent_tokens == []


# ---------------------------------------------------------------------------
# 集成：账号风控（200108）必须终止整轮换号
# ---------------------------------------------------------------------------

_RISK_BODY = (
    '{"error":{"code":200108,"message":"系统检测到当前账号存在异常调用，'
    '模型调用功能已暂时受限。请稍后重试；如仍未恢复，或你认为是误判，'
    '请点击左下角头像，选择「问题反馈」提交说明。","type":"rate_limit_error"}}'
)


class _RiskControlClient:
    """每次 send 都回 429 + ``200108``，并记录打了哪个账号。"""

    def __init__(self):
        self.sent_tokens: list[str] = []

    def build_request(self, method, url, *, json=None, headers=None, timeout=None):
        return {"headers": headers or {}}

    async def send(self, req, *, stream=False):
        tok = str((req.get("headers") or {}).get("Authorization", ""))
        self.sent_tokens.append(tok)
        import httpx

        return httpx.Response(
            429,
            content=_RISK_BODY.encode(),
            headers={"content-type": "application/json"},
            request=httpx.Request("POST", "https://xiaohuanxiong.com/api/web/llm/v2/chat/completions"),
        )


def test_risk_control_stops_failover_instead_of_trying_next_account(monkeypatch):
    """``200108`` 账号风控 → 立刻终止，**不再打下一个号**。

    2026-11-28 实测：一个客户端请求在 02:07:28/29 同一秒把两个号撞成风控；
    之后每 30 分钟冷却一到点，探路请求又把几个号重新锁住，5 个号连续几小时
    全挂。风控是账号级判定，换号只是把健康账号也赌进去。

    断言 ``len(sent_tokens) == 1`` 是关键——返回 429 还不够，只要还换了号
    就算失败。
    """
    from fastapi import HTTPException

    from buddy_proxy.raccoon import failover
    from buddy_proxy.raccoon.provider import RaccoonProvider

    cooled: list[str] = []
    risk_flags: list[bool] = []
    monkeypatch.setattr(failover, "mark_cooldown",
                        lambda aid, **k: cooled.append(aid) or 0.0)

    provider = RaccoonProvider()
    spy = _RiskControlClient()
    w = AccountRateWindow(per_minute=0, per_5min=100)
    _patch_forward_env(monkeypatch, provider, [_acct("a1"), _acct("a2"), _acct("a3")],
                       window=w, client=spy)
    # _patch_forward_env 会把 mark_cooldown 换成 no-op，这里再盖回来
    def _capture_risk(aid, **kwargs):
        cooled.append(aid)
        risk_flags.append(bool(kwargs.get("risk_control")))
        return 0.0
    monkeypatch.setattr(failover, "mark_cooldown", _capture_risk)

    with pytest.raises(HTTPException) as ei:
        asyncio.run(provider.forward(
            {"model": "sn-glm-5-3", "stream": True, "messages": []}, "openai"))

    assert ei.value.status_code == 429
    # 允许换**一个**号再确认一次（见 provider._MAX_RISK_STOPS_PER_REQUEST）：
    # 冻结是逐账号的，实测同一秒有号回 200109 而同轮其它号回 200。原来「撞到
    # 第一个就整轮放弃」会让 4 个健康号也被当成不可用。但上限只到 1 次——
    # 每多试一个号就多一次「异常调用」形态的上游调用。
    assert len(spy.sent_tokens) == 2, (
        f"账号风控后应最多换 1 个号确认，实际打了 {len(spy.sent_tokens)} 个："
        f"{spy.sent_tokens}")
    assert "200108" in ei.value.detail["error"]["message"]
    # 被风控的号要进冷却，且是整号级（不是模型级）
    assert cooled == ["a1", "a2"], f"两个撞墙的号都该进冷却，实际 {cooled}"
    assert risk_flags == [True, True], "200108 必须落成独立风控类别，面板才能正确展示"
    assert ei.value.detail["error"]["retry_after_s"] == int(
        failover._RISK_CONTROL_COOLDOWN_S)


def test_model_rate_limit_still_fails_over(monkeypatch):
    """对照：模型级 429（``user_model_rate_limited``）仍要换号。

    与 200108 的分工——模型限流只挡一个模型，别的号/别的模型还能用，
    终止整轮反而是错的。这条锁住「别把风控的硬停泛化到所有 429」。
    """
    from fastapi import HTTPException

    from buddy_proxy.raccoon.provider import RaccoonProvider

    class _ModelLimitClient(_RiskControlClient):
        async def send(self, req, *, stream=False):
            tok = str((req.get("headers") or {}).get("Authorization", ""))
            self.sent_tokens.append(tok)
            import httpx

            # 模型级限流用**上游真实的**「账号×模型」频率窗口语义。
            # 这里原来写的是 200109 —— 但 2026-11-30 实测确认 200109 是
            # 「非官方客户端访问，整号限制数小时」，属于账号级封禁，不是模型级
            # 限流。用它冒充模型级会把一条账号级封禁测成「应当换号成功」，
            # 测试通过反而掩盖了 200109 没被识别的问题。
            body = ('{"error":{"code":429,"message":'
                    '"user_model_rate_limited","type":"rate_limit_error"}}')
            return httpx.Response(
                429, content=body.encode(),
                headers={"content-type": "application/json"},
                request=httpx.Request("POST", "https://x/y"))

    provider = RaccoonProvider()
    spy = _ModelLimitClient()
    w = AccountRateWindow(per_minute=0, per_5min=100)
    _patch_forward_env(monkeypatch, provider, [_acct("a1"), _acct("a2")],
                       window=w, client=spy)

    with pytest.raises(HTTPException) as ei:
        asyncio.run(provider.forward(
            {"model": "sn-glm-5-3", "stream": True, "messages": []}, "openai"))

    assert ei.value.status_code == 429
    assert len(spy.sent_tokens) == 2, (
        f"模型级限流应当换号继续，实际只打了 {spy.sent_tokens}")


# ---------------------------------------------------------------------------
# 200109 / device_id 污染（2026-11-30 实测回归）
# ---------------------------------------------------------------------------


def test_200109_is_account_level_not_model_level():
    """``200109`` 必须被认成账号级封禁。

    它的文案是「检测到异常调用或**非官方客户端访问**，账号已临时限制使用，
    限制将在**几小时后**自动解除，期间不支持提前恢复」，而原来的判定只匹配
    「存在异常调用」——差两个字就落到兜底 ``mark_cooldown`` = **60 秒**。
    上游说几小时，我们每分钟重打一次，每次都算新的异常调用。
    """
    from buddy_proxy.raccoon import failover

    msg = ("检测到异常调用或非官方客户端访问，账号已临时限制使用，"
           "限制将在几小时后自动解除，期间不支持提前恢复 [200109]")
    assert failover.is_account_risk_control(429, "200109", msg) is True
    assert failover.is_client_blocked(429, "200109", msg) is True
    # 只有文案、没有结构化 code 时也要认
    assert failover.is_account_risk_control(429, "", msg) is True
    # 200108 不能被误当成 200109
    msg108 = "系统检测到当前账号存在异常调用，模型调用功能已暂时受限。"
    assert failover.is_account_risk_control(429, "200108", msg108) is True
    assert failover.is_client_blocked(429, "200108", msg108) is False
    # 普通模型级限流不该被吃进来
    assert failover.is_account_risk_control(429, "", "user_model_rate_limited") is False


def test_client_blocked_uses_its_own_ladder(monkeypatch):
    """200109 走 4h 起步的档位，不能套 200108 的 12h，也不能是 60s。

    上游只说「几小时」，没有具体值。取 4h（「几小时」的下沿）比 200108 的
    12h 短，因为后者的实测中位数就有 6.5h；而 60s 兜底等于半小时内撞 60 次。
    """
    from buddy_proxy.raccoon import failover

    monkeypatch.setattr(failover, "_risk_last_hit", {})
    monkeypatch.setattr(failover, "_risk_streak", {})
    got = failover._client_blocked_seconds("acct-x")
    assert got == failover._CLIENT_BLOCKED_ESCALATION_S[0] == 14400.0
    assert got < failover._RISK_CONTROL_COOLDOWN_S, "200109 起步应比 200108 短"
    assert got > 3600.0, "「几小时」不能被退化成 1 小时内"


def test_device_id_derivation_ignores_stored_value():
    """``device_id`` 派生只能依赖 account_id。

    历史 bug：把已写回的 ``device_id`` 再当哈希输入，于是每绑一次值就变一次，
    最后变成 58 字符的拼接怪（``dev<32hex>`` + sha256 结果），上游一律回
    ``400 param device_session_mismatch invalid``，设备永远绑不上、账号长期
    ``trusted=false``——这正是 200108/200109 抓的形态。
    """
    from buddy_proxy.raccoon.provider import _derive_device_id

    first = _derive_device_id("pu-01a1fc0d-b0dc")
    assert first == _derive_device_id("pu-01a1fc0d-b0dc"), "必须稳定"
    assert len(first) <= 64, "上游 device_id 列宽 64"
    assert first != _derive_device_id("pu-01a20449-f6e0"), "不同账号必须不同"


def test_probe_pending_survives_restart(monkeypatch):
    """重启后仍记得「这个号被封过、还没成功过」，不会直接当健康号全速打。

    ``_risk_streak`` 只在内存，冷却标记却落盘。重启后若只看 streak，就会把
    一个刚解封的号当成全速健康账号——2026-11-26 01:50 实测过这个循环
    （5 个号全在冷却、重启后 +3 秒全部重打上游、又全被判封禁）。
    """
    from buddy_proxy.raccoon import failover

    monkeypatch.setattr(failover, "_probe_pending", set())
    monkeypatch.setattr(failover, "_risk_last_hit", {})
    monkeypatch.setattr(failover, "_risk_streak", {})

    # 模拟「盘上有冷却、内存已清零」的重启状态
    monkeypatch.setattr(
        failover, "_tracker",
        type("T", (), {"snapshot": lambda self: {"acct-a": (3600.0, "risk_control"),
                                                 "acct-b": (3600.0, "account")}})())
    failover._restore_probe_pending()
    assert "acct-a" in failover._probe_pending, "风控类冷却应恢复为待探路"
    assert "acct-b" not in failover._probe_pending, "普通账号冷却不需要探路"

    # 成功一次后摘掉标记
    failover.note_risk_recovered("acct-a")
    assert "acct-a" not in failover._probe_pending


def _probe_env(monkeypatch, ids, *, kinds=None, inflight=None, pending=None):
    """隔离探路相关的模块全局与外部依赖。"""
    from buddy_proxy.raccoon import failover, token_budget

    accts = [_acct(i) for i in ids]
    monkeypatch.setattr(failover, "list_accounts", lambda: accts)
    monkeypatch.setattr(failover, "cooldown_left", lambda aid: (0, ""))
    monkeypatch.setattr(failover, "_probe_pending", set(pending or ()))
    monkeypatch.setattr(failover, "_probe_kind", dict(kinds or {}))
    monkeypatch.setattr(failover, "_client_probe_next_at", 0.0)
    monkeypatch.setattr(failover, "_risk_last_hit", {})
    monkeypatch.setattr(failover, "_risk_streak", {})
    counts = dict(inflight or {})
    monkeypatch.setattr(
        rate_limit, "limiter",
        lambda: SimpleNamespace(inflight=lambda aid: counts.get(aid, 0)),
    )
    monkeypatch.setattr(
        token_budget, "budget",
        lambda: SimpleNamespace(note_client_blocked=lambda aid: None),
    )
    return failover


def test_client_probe_spacing_after_recovery(monkeypatch):
    """200109 号探路成功后，下一个 200109 待探号要错开 15 分钟。"""
    f = _probe_env(monkeypatch, ["a1", "a2"],
                   kinds={"a1": "client_blocked", "a2": "client_blocked"},
                   pending={"a1", "a2"})
    now = time.time()
    f.note_risk_recovered("a1")
    assert "a1" not in f._probe_pending
    assert f.probe_target(now=now + 60) is None, "刚成功一个，别立刻探下一个"
    assert f.probe_target(now=now + f.CLIENT_PROBE_SPACING_S + 1) == "a2"


def test_new_200109_fuses_client_probes(monkeypatch):
    """新的 200109（含探路再次被拒）让全池 200109 探路暂停 1 小时。"""
    f = _probe_env(monkeypatch, ["a1", "a2", "b1"],
                   kinds={"a1": "client_blocked", "a2": "client_blocked"},
                   pending={"a1", "a2"})
    monkeypatch.setattr(f, "_tracker", SimpleNamespace(mark=lambda *a, **k: 1.0))
    monkeypatch.setattr(f, "_client_blocked_seconds", lambda aid: 14400.0)
    now = time.time()
    f.mark_cooldown("b1", client_blocked=True)
    assert f.probe_target(now=now + 60) is None, "熔断期内不该探路"
    assert f.probe_target(now=now + f.CLIENT_PROBE_FUSE_S + 1) == "a1"


def test_risk_control_probe_not_delayed_by_client_fuse(monkeypatch):
    """200108（risk_control）探路不受 200109 错峰/熔断影响。"""
    f = _probe_env(monkeypatch, ["a1", "r1"],
                   kinds={"a1": "client_blocked", "r1": "risk_control"},
                   pending={"a1", "r1"})
    now = time.time()
    monkeypatch.setattr(f, "_client_probe_next_at", now + 3600)
    assert f.probe_target(now=now + 1) == "r1"


def test_probe_pending_survives_expiry_via_state_file(monkeypatch):
    """冷却已过期但未证明恢复的 200109 号，重启后靠 probe_pending.json 恢复。"""
    from buddy_proxy.raccoon import failover

    _probe_env(monkeypatch, ["a1", "a2"])
    # 模拟旧进程：待探路标记已落盘，但冷却已到期（tracker 快照为空）
    monkeypatch.setattr(failover, "_probe_pending", {"a1"})
    monkeypatch.setattr(failover, "_probe_kind", {"a1": "client_blocked"})
    monkeypatch.setattr(failover, "_client_probe_next_at", time.time() + 900)
    failover._persist_probe_state()
    assert failover._probe_state_path().exists()

    # 模拟重启：内存清零 + 冷却快照已空
    monkeypatch.setattr(failover, "_probe_pending", set())
    monkeypatch.setattr(failover, "_probe_kind", {})
    monkeypatch.setattr(failover, "_client_probe_next_at", 0.0)
    monkeypatch.setattr(
        failover, "_tracker",
        SimpleNamespace(snapshot=lambda: {}, left=lambda aid: (0.0, "")),
    )
    failover._restore_probe_pending()
    assert "a1" in failover._probe_pending, "过期未证明恢复的 200109 号不能丢"
    assert failover._probe_kind.get("a1") == "client_blocked"
    assert failover._client_probe_next_at > time.time() + 800, "错峰时间也要恢复"
    assert failover.probe_target() is None
    failover.note_risk_recovered("a1")
    assert "a1" not in failover._probe_pending


def test_probe_target_checks_all_pending_inflight(monkeypatch):
    """任意待探号在途时都不放新探路，不是只检查遍历到的第一个。"""
    f = _probe_env(monkeypatch, ["a1", "a2"],
                   kinds={"a1": "risk_control", "a2": "risk_control"},
                   pending={"a1", "a2"}, inflight={"a1": 0, "a2": 1})
    assert f.probe_target() is None
    monkeypatch.setattr(
        rate_limit, "limiter",
        lambda: SimpleNamespace(inflight=lambda aid: 0),
    )
    assert f.probe_target() == "a1"


@pytest.mark.parametrize("status", [200, 429])
def test_client_block_stops_before_second_account(monkeypatch, status):
    import httpx
    from fastapi import HTTPException
    from buddy_proxy.raccoon import failover
    from buddy_proxy.raccoon.provider import RaccoonProvider

    class Blocked(_RiskControlClient):
        async def send(self, req, *, stream=False):
            self.sent_tokens.append(req["headers"]["Authorization"])
            return httpx.Response(status, json={"error": {"code": 200109,
                "message": "检测到异常调用或非官方客户端访问"}},
                request=httpx.Request("POST", "https://example.invalid/"))

    provider, spy = RaccoonProvider(), Blocked()
    _patch_forward_env(monkeypatch, provider, [_acct("a1"), _acct("a2")],
                       window=AccountRateWindow(), client=spy)
    monkeypatch.setattr(failover, "cooldown_left", lambda aid: (0, ""))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(provider.forward({"model": "sn-glm-5-3", "messages": []}, "openai"))
    assert exc.value.status_code == 429
    assert len(spy.sent_tokens) == 1


def test_account_block_stops_queued_and_stale_requests(monkeypatch):
    from fastapi import HTTPException
    from buddy_proxy.raccoon import failover
    from buddy_proxy.raccoon.provider import RaccoonProvider

    active = {"a2": (900, "client_blocked")}
    monkeypatch.setattr(failover, "cooldown_left", lambda aid: active.get(aid, (0, "")))
    released = []

    class Limiter:
        max_concurrent = 2

        async def acquire(self, aid, **kwargs):
            active[aid] = (300, "client_blocked")
            return SimpleNamespace(release=lambda: released.append(aid))

    provider, spy = RaccoonProvider(), _RiskControlClient()
    _patch_forward_env(monkeypatch, provider, [_acct("a1")],
                       window=AccountRateWindow(), client=spy)
    monkeypatch.setattr(rate_limit, "limiter", Limiter)
    for _ in range(2):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(provider.forward({"model": "sn-glm-5-3", "messages": []}, "openai"))
        assert exc.value.detail["error"]["retry_after_s"] == 300
    assert released == ["a1"]
    assert not spy.sent_tokens


def test_block_is_scoped_to_account(monkeypatch):
    from buddy_proxy.raccoon import failover
    monkeypatch.setattr(failover, "list_accounts", lambda: [_acct("a1"), _acct("a2")])
    monkeypatch.setattr(failover._tracker, "snapshot", lambda: {"a2": (900, "client_blocked")})
    monkeypatch.setattr(failover, "cooldown_left", lambda aid:
                        (900, "client_blocked") if aid == "a2" else (0, ""))
    monkeypatch.setattr(failover, "load_account_cred", lambda aid: {})
    assert [a.id for a in failover.available_accounts()] == ["a1"]
    assert [a["available"] for a in failover.accounts_status()["accounts"]] == [True, False]
