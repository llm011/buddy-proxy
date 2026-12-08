"""小浣熊每日领取：2026-12-09 起上游改成「验证码 + 两步提交」。

用户实报「小浣熊打卡好像还是失败呀」。查下来不是偶发失败，是上游**换了
签到机制**：

* 旧实现把每日 300 分挂在「页面启动」上（2026-11-19 实测有效）；
* 2026-12-09 起页面启动**不再发分**，改为独立的
  ``POST /api/web/points/v2/daily-claim/prepare``（拿 claim_token）→
  ``POST /api/web/points/v2/daily-claim``（带阿里云验证码 ``captcha_param``）。
  网页前端弹的是阿里云滑块，**必须人过**。

所以本 PR 的验收标准不是「签到能自动成功」——验证码在，自动就是过不去；
而是**如实告诉用户为什么**，并且以流水为准不虚报成功。下面几条锁这个契约。
"""
from __future__ import annotations

from buddy_proxy.raccoon import quota, upstream


def test_daily_claim_paths_pinned_to_upstream_contract():
    """路径是从 web bundle 里挖出来的（minified 的 ``/v2/daily-claim``）。

    上游改路径时签到会静默失效（只剩「没到账」），这条让它当场红。
    """
    assert upstream.DAILY_CLAIM_PREPARE_PATH == "/api/web/points/v2/daily-claim/prepare"
    assert upstream.DAILY_CLAIM_SUBMIT_PATH == "/api/web/points/v2/daily-claim"


def test_submit_never_sends_empty_form():
    """``captcha_param`` 给空串时上游回 100000（表单整体被判空），
    根本到不了验证码校验那一步。必须给非空占位串才能拿到 1000201。
    """
    method, url, headers, body = upstream.daily_claim_submit(
        "tok", "dev", "https://example.com", "claim-token-x", "")
    assert method == "POST"
    assert url.endswith(upstream.DAILY_CLAIM_SUBMIT_PATH)
    assert body["claim_token"] == "claim-token-x"
    assert body["captcha_param"], "空 captcha_param 会被上游当空 body 拒绝"
    assert headers["Authorization"] == "Bearer tok"


def test_submit_carries_the_real_captcha_param_through():
    """真拿到验证码时原样带上——别被占位逻辑吞掉。"""
    _m, _u, _h, body = upstream.daily_claim_submit(
        "tok", "dev", "https://example.com", "ct", "ALIYUN-TOKEN")
    assert body["captcha_param"] == "ALIYUN-TOKEN"


def test_captcha_invalid_maps_to_actionable_message():
    """1000201/1000202 要说「需要人过验证码、去网页手动领」。

    说成「稍后自动重试」就是骗人：验证码不会自己消失。
    """
    for code in (1000201, 1000202):
        text = quota._INTERPRET_CLAIM[code]["text"]
        assert "验证码" in text and "手动" in text, (
            f"业务码 {code} 的文案要让用户知道去网页手动领，而不是等自动重试")


def test_already_claimed_code_is_not_reported_as_failure():
    """1000204（今日已领）不该显示成失败——用户看到会以为丢了一天。"""
    assert "已领" in quota._INTERPRET_CLAIM[1000204]["text"]


def test_run_daily_claim_reports_captcha_blocked(monkeypatch):
    """端到端：prepare 成功、submit 回验证码无效 → 文案是「去手动领」。"""
    monkeypatch.setattr(quota, "_do_daily_claim", lambda *a, **k: {
        "stage": "submit", "code": 1000201,
        "response": {"code": 1000201, "message": "captcha_invalid"},
        "claim_token": "ct",
    })
    note = quota._run_daily_claim(object(), "tok", "dev")
    assert "验证码" in note and "手动" in note


def test_run_daily_claim_surfaces_unknown_code_verbatim(monkeypatch):
    """没见过的业务码原样带出，别硬猜成「成功」。"""
    monkeypatch.setattr(quota, "_do_daily_claim", lambda *a, **k: {
        "stage": "submit", "code": 12345,
        "response": {"code": 12345, "message": "weird"}, "claim_token": "ct",
    })
    note = quota._run_daily_claim(object(), "tok", "dev")
    assert "12345" in note


def test_prepare_failure_points_at_relogin(monkeypatch):
    """拿不到 claim_token（登录态失效的典型表现）要提示重新登录。"""
    monkeypatch.setattr(quota, "_do_daily_claim", lambda *a, **k: {
        "stage": "prepare_failed", "response": {"code": 200001}})
    note = quota._run_daily_claim(object(), "tok", "dev")
    assert "登录" in note


def test_claim_for_account_asks_upstream_before_judging():
    """``_claim_for_account`` 必须真的调用每日领取，并且仍以流水为准。

    这条挡住「只跑页面启动就当签到了」的老实现回潮：上游 2026-12-09 起
    页面启动不发分，少了领取调用就是天天「没到账」。
    """
    import inspect

    src = inspect.getsource(quota._claim_for_account)
    assert "_run_daily_claim" in src, "签到必须走新的每日领取流程"
    assert "has_daily_grant_today" in src, "到账与否仍以流水为准"
    # 页面启动不是签到手段，注释里必须说清楚（防止后人「恢复」它当主路径）
    assert "不再发分" in src or "不发分" in src


def test_checkin_status_message_does_not_promise_button_works():
    """状态文案不能再说「点签到触发页面启动」——这是过时的承诺。"""
    import inspect

    src = inspect.getsource(quota._checkin_for_account)
    assert "触发页面启动" not in src
    assert "验证码" in src


def test_captcha_failure_enters_cooldown_and_stops_hitting_upstream(monkeypatch):
    """验证码没过之后 TTL 内不再打上游。

    不设冷却的后果：自动巡检失败后 5 分钟翻倍重试，每个账号每轮都打一轮
    prepare+submit；9 个号连打，上游看到的是「反复撞验证码」的异常频率。
    """
    quota._captcha_until.clear()
    calls = {"n": 0}

    def fake_do(*a, **k):
        calls["n"] += 1
        return {"stage": "submit", "code": 1000201,
                "response": {"code": 1000201}, "claim_token": "ct"}

    monkeypatch.setattr(quota, "_do_daily_claim", fake_do)
    first = quota._run_daily_claim(object(), "tok", "dev", "acct-1")
    second = quota._run_daily_claim(object(), "tok", "dev", "acct-1")
    assert "验证码" in first and "验证码" in second
    assert calls["n"] == 1, "冷却期内不该再打上游"
    # 另一个账号不受影响（冷却按账号粒度）
    quota._run_daily_claim(object(), "tok", "dev", "acct-2")
    assert calls["n"] == 2


def test_non_captcha_codes_do_not_start_cooldown(monkeypatch):
    """「今日已领」等正常结论不该触发冷却——那会让明天的第一次检测被吞掉。"""
    quota._captcha_until.clear()
    monkeypatch.setattr(quota, "_do_daily_claim", lambda *a, **k: {
        "stage": "submit", "code": 1000204,
        "response": {"code": 1000204}, "claim_token": "ct"})
    quota._run_daily_claim(object(), "tok", "dev", "acct-3")
    assert "acct-3" not in quota._captcha_until


def test_partial_success_is_not_reported_as_checked_in():
    """多账号里只有一部分到账时，整体不能报「已签到」+ ``claimable=False``。

    否则自动巡检（claimable_now）会认为今天没得领，剩下的号整天不再尝试，
    界面上也显示已签。这是 2026-12-09 前九号同日行为的回归点。
    """
    import inspect

    src = inspect.getsource(quota.checkin_claim)
    assert '"claimable": not signed and not failed' in src, (
        "部分成功时 claimable 必须为真，否则自动巡检不再补领")
