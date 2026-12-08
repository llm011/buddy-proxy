"""Trae：token 被上游判失效时的自愈，以及「永久失效」的区分。

2026-12-08 用户实报：签到里 ``ethan`` 号显示「刷新失败: HTTP Error 400」。
查下来是两个不同的故障叠在一起，原实现都没处理：

1. **token 没过期但上游已判失效**（``ethan``）。``expires_at`` 还早，所以
   ``ensure_account_token`` 直接返回旧 token；上游 401。原代码把这个异常记一句
   就 ``break``，白丢一天签到积分。现在上游说 token 不行就强制刷新重试一次。

2. **refresh_token 永久失效**（``401998-1``）。上游明确回
   ``refresh token is not matched to the client``（Code 10101）——这个 token
   当初不是用现在这套 ClientID 换来的。重试多少次都一样，只能重新登录。
   把它标成 ``AuthError.permanent``，调用方才好区分「稍后再试」和「必须重登」。
"""
from __future__ import annotations

import pytest

from buddy_proxy.trae import credentials as C


# ---------------------------------------------------------------------------
# 永久失效的识别
# ---------------------------------------------------------------------------
def test_auth_error_defaults_to_retryable():
    """没标 permanent 的一律当可重试——默认方向要偏保守（多试一次无害）。"""
    assert C.AuthError("网络抖动").permanent is False


def test_permanent_marker_recognised_from_real_upstream_body():
    """真实上游文案（Code 10101）必须被判成永久失效。

    这条文案是从 401998-1 那个号抓到的原文，改它等于把「必须重登」降级成
    「反复重试」，用户会一直看到失败却不知道要去登录。
    """
    real = RuntimeError(
        '{"ResponseMetadata":{"Error":{"Code":"10101","Data":'
        '{"__Message.error":"refresh token is not matched to the client"}}}}')
    assert C._is_permanent_refresh_failure(real) is True


@pytest.mark.parametrize("text", [
    "invalid_grant",
    "Invalid refresh token provided",
])
def test_other_permanent_markers(text):
    """OAuth 标准错误码也要认——不同区域的失败文案不一样。"""
    assert C._is_permanent_refresh_failure(RuntimeError(text)) is True


def test_transient_failure_is_not_permanent():
    """网络超时之类的不能让用户白跑一趟去重新登录。"""
    assert C._is_permanent_refresh_failure(
        RuntimeError("HTTP Error 400: Bad Request")) is False
    assert C._is_permanent_refresh_failure(
        TimeoutError("timed out")) is False


def test_refresh_account_cred_marks_permanent(monkeypatch, tmp_path):
    """refresh_account_cred 要把上游的「永久」判定透出来，不能被包成普通异常。"""
    cred = {"account_id": "a1", "refresh_token": "rt", "region": "cn"}
    monkeypatch.setattr(C, "load_account_cred", lambda _aid: dict(cred))

    def boom(_rt, region=None):
        raise RuntimeError("refresh token is not matched to the client")

    monkeypatch.setattr("buddy_proxy.auth.trae_work_login.exchange_token", boom)
    with pytest.raises(C.AuthError) as excinfo:
        C.refresh_account_cred(cred)
    assert excinfo.value.permanent is True
    assert "refresh token is not matched" in str(excinfo.value)


# ---------------------------------------------------------------------------
# token 被上游拒绝 → 强制刷新重试
# ---------------------------------------------------------------------------
def test_token_rejected_detects_ug_401():
    """``_post_ug`` 抛的是 ``Trae UG {path} [{code}]: ...``，按方括号片段识别。"""
    assert C.is_token_rejected(RuntimeError("Trae UG /x [401]: unauthorized"))
    assert C.is_token_rejected(RuntimeError("Trae UG /x [403]: forbidden"))
    # 正文里的数字不能被误认成状态码
    assert not C.is_token_rejected(RuntimeError("Trae UG /x [500]: boom"))
    assert not C.is_token_rejected(RuntimeError("参与用户太多，请稍后再试"))


def test_call_with_token_retry_refreshes_once_on_rejection():
    """第一次被拒 → 强制刷新 → 第二次成功。刷新只发生一次。"""
    calls = []

    def getter(aid, force_refresh=False):
        calls.append(force_refresh)
        return ("tok-new" if force_refresh else "tok-old"), {}

    def fn(token, account_id, **kw):
        if token == "tok-old":
            raise RuntimeError("Trae UG /claim [401]: unauthorized")
        return {"code": 0, "message": "ok"}

    out = C.call_with_token_retry("a1", fn, token_getter=getter)
    assert out == {"code": 0, "message": "ok"}
    assert calls == [False, True], "必须正好刷新一次，且第二次是强制刷新"


def test_call_with_token_retry_passes_non_token_errors_through():
    """限流之类的错误不该被这里吞掉或重试——那会让上游更烦。"""
    calls = []

    def getter(aid, force_refresh=False):
        calls.append(force_refresh)
        return "tok", {}

    def fn(token, account_id, **kw):
        raise RuntimeError("当前参与用户太多，请稍后再试")

    with pytest.raises(RuntimeError, match="参与用户太多"):
        C.call_with_token_retry("a1", fn, token_getter=getter)
    assert calls == [False], "非 token 错误不能触发刷新"


def test_token_rejected_recognises_upstream_refresh_429():
    """强刷换 token 时上游也会 429——这条也归「token 的锅」，退避后要再试。

    ``exchange_token`` 走的是同一套 ``_post_ug`` 异常形状，只认 401/403 的话
    429 会掉到「直接 break」，而外层退避后再打**依旧用旧 token**。
    """
    assert C.is_token_rejected(RuntimeError("Trae UG /exchange [429]: too many"))


def test_call_with_token_retry_lets_refresh_throttle_escape():
    """刷新被频控时把 429 抛给调用方，而不是用旧 token 硬打第二发。

    硬打在限流窗口里必然再吃 401，等于把上游打得更勤。
    """
    calls = []

    def getter(aid, force_refresh=False):
        calls.append(force_refresh)
        if force_refresh:
            raise RuntimeError("Trae UG /exchange [429]: too many")
        return "tok-old", {}

    def fn(token, account_id, **kw):
        raise RuntimeError("Trae UG /claim [401]: unauthorized")

    with pytest.raises(RuntimeError, match=r"\[429\]"):
        C.call_with_token_retry("a1", fn, token_getter=getter)
    assert calls == [False, True], "刷新失败后不能再拿旧 token 打第二发"


def test_call_with_token_retry_stops_when_refresh_permanently_fails():
    """refresh_token 报废时不再拿它打第二发——那个号每轮白刷一次上游。

    ``permanent`` 的消费点就在这里：不认它的话，``401998-1`` 那种号
    每次签到都要多一次注定失败的 claim 往返。
    """
    calls = []

    def getter(aid, force_refresh=False):
        calls.append(force_refresh)
        if force_refresh:
            raise C.AuthError("刷新失败: refresh token is not matched to the client",
                              permanent=True)
        return "tok-old", {}

    claims = []

    def fn(token, account_id, **kw):
        claims.append(token)
        raise RuntimeError("Trae UG /claim [401]: unauthorized")

    with pytest.raises(C.AuthError) as excinfo:
        C.call_with_token_retry("a1", fn, token_getter=getter)
    assert excinfo.value.permanent is True
    assert calls == [False, True], "刷新恰好尝试一次"
    assert claims == ["tok-old"], "永久失效后不能再拿 token 打第二发"


def test_call_with_token_retry_does_not_loop():
    """刷新后仍被拒就抛出去，不能再刷第三次（避免打爆上游）。"""
    calls = []

    def getter(aid, force_refresh=False):
        calls.append(force_refresh)
        return "tok", {}

    def fn(token, account_id, **kw):
        raise RuntimeError("Trae UG /claim [401]: unauthorized")

    with pytest.raises(RuntimeError, match=r"\[401\]"):
        C.call_with_token_retry("a1", fn, token_getter=getter)
    assert calls == [False, True]


# ---------------------------------------------------------------------------
# 签到主循环真的接上了自愈（端到端，不只看函数本身）
# ---------------------------------------------------------------------------
def test_checkin_claim_recovers_from_rejected_token(monkeypatch):
    """签到遇到「token 没到期但上游拒了」要强刷重试，而不是直接记失败。

    这正是 2026-12-08 ``ethan`` 号的形态：status/claim 都 401，原实现
    记一句「刷新失败: HTTP Error 400」就放弃，白白丢掉当天 100 积分。
    """
    from types import SimpleNamespace

    from buddy_proxy.trae import provider as trae_prov

    accts = [SimpleNamespace(id="a1", alias="A1", nickname="", uid="u1")]
    monkeypatch.setattr(trae_prov.TraeProvider, "_checkin_accounts", lambda self: accts)
    monkeypatch.setattr(trae_prov.failover, "display_index", lambda: {"a1": 1})
    monkeypatch.setattr(trae_prov.time, "sleep", lambda _s: None)

    state = {"refreshed": False}
    tokens_seen = []

    def fake_ensure(aid, force_refresh=False):
        if force_refresh:
            state["refreshed"] = True
        return ("tok-new" if state["refreshed"] else "tok-stale"), {}

    def fake_claim(**kw):
        tokens_seen.append(kw.get("token"))
        if kw.get("token") == "tok-stale":
            raise RuntimeError("Trae UG /claim [401]: unauthorized")
        return {"code": 0, "message": "ok", "extra_credits": 100}

    monkeypatch.setattr(trae_prov, "ensure_account_token", fake_ensure)
    monkeypatch.setattr(trae_prov, "claim_checkin_credits", fake_claim)
    monkeypatch.setattr(trae_prov, "fetch_checkin_status",
                        lambda **kw: {"credits": 100, "checked_in": False})

    res = trae_prov.TraeProvider().checkin_claim()
    assert res is not None
    assert res["checked_in"] is True, "强刷后应该签到成功，而不是记失败"
    assert res["extra_credits"] == 100.0
    # 第一次用旧 token 被拒，第二次用刷新后的
    assert tokens_seen == ["tok-stale", "tok-new"]


def test_checkin_claim_reports_permanent_failure_once(monkeypatch):
    """永久失效的号只报一次失败，不在同一个号上反复强刷。"""
    from types import SimpleNamespace

    from buddy_proxy.trae import provider as trae_prov

    accts = [SimpleNamespace(id="dead", alias="死了", nickname="", uid="u")]
    monkeypatch.setattr(trae_prov.TraeProvider, "_checkin_accounts", lambda self: accts)
    monkeypatch.setattr(trae_prov.failover, "display_index", lambda: {"dead": 1})
    monkeypatch.setattr(trae_prov.time, "sleep", lambda _s: None)

    refresh_count = {"n": 0}

    def fake_ensure(aid, force_refresh=False):
        if force_refresh:
            refresh_count["n"] += 1
        return "tok", {}

    def fake_claim(**kw):
        raise RuntimeError("Trae UG /claim [401]: unauthorized")

    monkeypatch.setattr(trae_prov, "ensure_account_token", fake_ensure)
    monkeypatch.setattr(trae_prov, "claim_checkin_credits", fake_claim)
    monkeypatch.setattr(trae_prov, "fetch_checkin_status",
                        lambda **kw: {"credits": 100, "checked_in": False})

    # 单账号分支把失败**抛出去**（与多账号分支返回明细不同，见 checkin_claim
    # 的两条路径）。重刷后仍被拒，就该原样失败。
    with pytest.raises(RuntimeError, match=r"\[401\]"):
        trae_prov.TraeProvider().checkin_claim()
    # 前置 status 一次 + 主循环一次 → 最多两次强制刷新，不能无限叠加
    assert refresh_count["n"] <= 2


def test_checkin_claim_retries_after_refresh_throttled(monkeypatch):
    """强刷换 token 被 429 时，退避后再来一轮（那时先换到新 token）。

    2026-12-08 ``ethan`` 号的实际路径之一：旧 token 401 → 强刷 429 →
    原实现直接 ``break``，退避这个机制根本没机会发挥作用。
    """
    from types import SimpleNamespace

    from buddy_proxy.trae import provider as trae_prov

    accts = [SimpleNamespace(id="a1", alias="A1", nickname="", uid="u1"),
             SimpleNamespace(id="a2", alias="A2", nickname="", uid="u2")]
    monkeypatch.setattr(trae_prov.TraeProvider, "_checkin_accounts", lambda self: accts)
    monkeypatch.setattr(trae_prov.failover, "display_index",
                        lambda: {"a1": 1, "a2": 2})
    monkeypatch.setattr(trae_prov.time, "sleep", lambda _s: None)

    state = {"throttled": False}

    def fake_ensure(aid, force_refresh=False):
        if not force_refresh:
            return "tok-stale", {}
        if not state["throttled"]:
            state["throttled"] = True
            raise RuntimeError("Trae UG /exchange [429]: too many")
        return "tok-new", {}

    def fake_claim(**kw):
        if kw.get("token") == "tok-stale":
            raise RuntimeError("Trae UG /claim [401]: unauthorized")
        return {"code": 0, "message": "ok", "extra_credits": 100}

    monkeypatch.setattr(trae_prov, "ensure_account_token", fake_ensure)
    monkeypatch.setattr(trae_prov, "claim_checkin_credits", fake_claim)
    monkeypatch.setattr(trae_prov, "fetch_checkin_status",
                        lambda **kw: {"credits": 100, "checked_in": False})

    res = trae_prov.TraeProvider().checkin_claim()
    assert res is not None
    by_id = {d["id"]: d for d in res["accounts"]}
    assert by_id["a1"]["ok"] is True, "429 退了避还不重试的话这个号必然失败"
    assert by_id["a1"]["credits"] == 100.0
