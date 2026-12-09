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

import pathlib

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
    """1000201/1000202 要说「需要人过验证码、在面板里点验证并领取」。

    说成「稍后自动重试」就是骗人：验证码不会自己消失。
    """
    for code in (1000201, 1000202):
        text = quota._INTERPRET_CLAIM[code]["text"]
        assert "验证码" in text and "验证并领取" in text, (
            f"业务码 {code} 的文案要指向面板里的「验证并领取」，"
            "而不是等自动重试")


def test_already_claimed_code_is_not_reported_as_failure():
    """1000204（今日已领）不该显示成失败——用户看到会以为丢了一天。"""
    assert "已领" in quota._INTERPRET_CLAIM[1000204]["text"]


def test_run_daily_claim_reports_captcha_blocked(monkeypatch):
    """端到端：prepare 成功、submit 回验证码无效 → 文案指向面板入口。"""
    monkeypatch.setattr(quota, "_do_daily_claim", lambda *a, **k: {
        "stage": "submit", "code": 1000201,
        "response": {"code": 1000201, "message": "captcha_invalid"},
        "claim_token": "ct",
    })
    note = quota._run_daily_claim(object(), "tok", "dev")
    assert "验证码" in note and "验证并领取" in note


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


# ---------------------------------------------------------------------------
# 面板内嵌验证码：prepare 暂存 → 前端过验证码 → submit
# ---------------------------------------------------------------------------
class _FakeResp:
    def __init__(self, body):
        self.content = b"x"
        self._body = body

    def json(self):
        return self._body


def _patch_http(monkeypatch, handler):
    """把对上游的 POST 换成 handler(url, body) → 响应体；GET 也走它。"""
    prov = dict()
    from buddy_proxy.raccoon import provider as real_prov

    class _Client:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, headers=None, json=None, **kw):
            return _FakeResp(handler(url, json or {}))

        def get(self, url, headers=None, params=None, **kw):
            return _FakeResp(handler(url, params or {}))

    class _Core:
        client = staticmethod(lambda **kw: _Client())

    prov["core_net"] = _Core
    monkeypatch.setattr(real_prov, "core_net", _Core)
    return prov


def _base_patches(monkeypatch, account_id="pu-01a20304-ef4f-7c26-a090-00ed0abc1cfd"):
    from buddy_proxy.raccoon import quota as q

    monkeypatch.setattr(q, "ensure_account_token", lambda aid: ("tok", {}))
    monkeypatch.setattr(q.devices, "client_id_for", lambda aid: "dev-123")
    monkeypatch.setattr(q, "endpoint", lambda: "https://example.com")
    monkeypatch.setattr(q.time, "sleep", lambda _s: None)
    q._pending_claims.clear()
    q._captcha_until.clear()
    return q


def test_start_daily_claim_stores_token_server_side(monkeypatch):
    """prepare 成功后 claim_token 只存服务端，不下发给前端。"""
    q = _base_patches(monkeypatch)
    _patch_http(monkeypatch, lambda url, body: {
        "code": 0, "data": {"claim_token": "CT-1", "points": 300,
                            "business_date": "2026-12-09"}})
    res = q.start_daily_claim("pu-01a20304-ef4f-7c26-a090-00ed0abc1cfd")
    assert res["ok"] is True and res["points"] == 300
    assert "token" not in res and "claim_token" not in str(res), (
        "claim_token 是领取凭据，不该出现在面板响应里")
    assert q._pending_claims["pu-01a20304-ef4f-7c26-a090-00ed0abc1cfd"][0] == "CT-1"


def test_start_daily_claim_failure_is_actionable(monkeypatch):
    """prepare 拿不到凭证（登录态失效）时，提示重新登录该账号。"""
    q = _base_patches(monkeypatch)
    _patch_http(monkeypatch, lambda url, body: {"code": 200001, "data": {}})
    res = q.start_daily_claim("pu-01a20304-ef4f-7c26-a090-00ed0abc1cfd")
    assert res["ok"] is False and "登录" in res["error"]


def test_submit_without_prepare_asks_to_restart(monkeypatch):
    """没 prepare 就提交（面板重开 / 凭证过期）要提示重新点「验证并领取」。"""
    q = _base_patches(monkeypatch)
    res = q.submit_daily_claim("pu-01a20304-ef4f-7c26-a090-00ed0abc1cfd", "cap")
    assert res["checked_in"] is False and "验证并领取" in res["error"]


def test_submit_success_clears_pending_and_checks_bills(monkeypatch):
    """验证码通过 → 提交成功 → 用流水确认到账 → 凭证被消费掉。"""
    q = _base_patches(monkeypatch)
    from datetime import datetime, timedelta, timezone

    tz = timezone(timedelta(hours=8))
    grant_today = datetime.now(tz).replace(hour=0, minute=0, second=5).isoformat()

    def handler(url, body):
        if "daily-claim" in url and url.endswith("prepare"):
            return {"code": 0, "data": {"claim_token": "CT-1", "points": 300}}
        if "daily-claim" in url:
            return {"code": 0, "data": {"status": "claimed", "granted_points": 300,
                                        "available_points": 900}}
        return {"data": {"items": [
            {"biz_type": "daily_grant", "points": 300, "grant_at": grant_today}]}}

    _patch_http(monkeypatch, handler)
    aid = "pu-01a20304-ef4f-7c26-a090-00ed0abc1cfd"
    q.start_daily_claim(aid)
    res = q.submit_daily_claim(aid, "captcha-ok")
    assert res["checked_in"] is True
    assert res["credits"] == 300.0
    assert aid not in q._pending_claims, "成功后凭证要消费掉，避免重放"


def test_submit_captcha_invalid_keeps_pending_for_retry(monkeypatch):
    """验证码没过不算失败到底：凭证要保留，用户可以直接再拖一次。"""
    q = _base_patches(monkeypatch)
    aid = "pu-01a20304-ef4f-7c26-a090-00ed0abc1cfd"

    def handler(url, body):
        if url.endswith("prepare"):
            return {"code": 0, "data": {"claim_token": "CT-1", "points": 300}}
        return {"code": 1000201, "message": "captcha_invalid"}

    _patch_http(monkeypatch, handler)
    q.start_daily_claim(aid)
    res = q.submit_daily_claim(aid, "bad")
    assert res["checked_in"] is False and "验证码" in res["error"]
    assert aid in q._pending_claims, "验证码没过时凭证要留着，用户可重试"


def test_submit_after_success_is_not_replayed(monkeypatch):
    """已经领到了再提交（前端重复点击）不能重放凭证。"""
    q = _base_patches(monkeypatch)
    aid = "pu-01a20304-ef4f-7c26-a090-00ed0abc1cfd"

    def handler(url, body):
        if url.endswith("prepare"):
            return {"code": 0, "data": {"claim_token": "CT-1", "points": 300}}
        if "daily-claim" in url:
            return {"code": 0, "data": {"status": "claimed"}}
        return {"data": {"items": []}}

    _patch_http(monkeypatch, handler)
    q.start_daily_claim(aid)
    q.submit_daily_claim(aid, "ok")
    again = q.submit_daily_claim(aid, "ok")
    assert again["checked_in"] is False and "验证并领取" in again["error"]



def test_manual_captcha_provider_skips_real_claim(monkeypatch, tmp_path):
    """automatic/manual「打卡」点小浣熊时，不再真打上游领取。

    验证码必然卡住；每轮打一轮 prepare+submit 只会给上游送「反复撞验证码」
    的频率信号。正确行为是把用户引到面板里的「验证并领取」。
    """
    import asyncio
    from types import SimpleNamespace

    from buddy_proxy.benefits import BenefitsManager

    calls = {"n": 0}

    class FakeProv:
        id = "raccoon"
        name = "商汤小浣熊 (SenseTime Raccoon)"
        supports_checkin = True
        manual_captcha_hint = "点「验证并领取」"

        def checkin_status(self):
            return {"checked_in": False, "claimable": True, "accounts": [
                {"index": 1, "id": "pu-01a20304", "checked_in": False,
                 "claimable": True}]}

        def checkin_claim(self):
            calls["n"] += 1
            return {"checked_in": False}

    mgr = BenefitsManager(tmp_path / "checkin.jsonl", SimpleNamespace())
    mgr.checkin_providers = lambda: {"raccoon": FakeProv()}  # 类型: ignore
    res = asyncio.run(mgr.claim_now("raccoon"))
    assert res["ok"] is False and res.get("manual_captcha") is True
    assert "验证并领取" in res["message"]
    assert calls["n"] == 0, "自动打卡不该再真打上游领取（会被验证码挡住）"


def test_auto_tick_path_also_skips_captcha_channel(monkeypatch, tmp_path):
    """自动巡检（_tick → _claim_and_record）同样不能再撞验证码。

    只堵 claim_now 的话，自动巡检照样每轮给每个号打一轮 prepare+submit。
    拦截必须落在 _claim_and_record——它是自动与手动的公用路径。
    """
    import asyncio
    from types import SimpleNamespace

    from buddy_proxy import benefits as B

    calls = {"n": 0}

    class FakeProv:
        id = "raccoon"
        name = "商汤小浣熊"
        supports_checkin = True
        manual_captcha_hint = "点「验证并领取」"

        def checkin_status(self):
            return {"checked_in": False, "claimable": True}

        def checkin_claim(self):
            calls["n"] += 1
            return {"checked_in": False}

    mgr = B.BenefitsManager(tmp_path / "checkin.jsonl", SimpleNamespace())
    res = asyncio.run(mgr._claim_and_record("raccoon", FakeProv()))
    assert res.get("manual_captcha") is True
    assert calls["n"] == 0, "自动路径也不能真打上游领取"
    # 不记历史、不计失败次数：这是「需要人工」不是「签到失败」
    assert "raccoon" not in mgr._claim_fail_streak, (
        "「需要人工」不该计成失败，否则告警横幅天天喊")


def test_single_account_status_carries_accounts_for_claim_entry(monkeypatch):
    """单账号也要下发 ``accounts``，否则前端挂不上「验证并领取」。

    以前单账号刻意不给明细（徽标即状态），但验证码入口需要账号 id 才能
    定位；少了它，单账号用户永远点不到手动领取。
    """
    from types import SimpleNamespace

    from buddy_proxy.raccoon import quota

    acct = SimpleNamespace(id="pu-01a20304-ef4f-7c26-a090-00ed0abc1cfd",
                           alias="17027413178-1", name="")
    monkeypatch.setattr(quota, "list_accounts", lambda: [acct])

    # 走真实分支：checkin_status 单账号时直接返回 _checkin_for_account 的结果，
    # 所以 accounts 必须由 _checkin_for_account 自己带上。
    monkeypatch.setattr(quota, "ensure_account_token", lambda aid: ("tok", {}))
    monkeypatch.setattr(quota, "has_daily_grant_today", lambda bills: False)
    monkeypatch.setattr(quota, "_daily_grant_dates", lambda bills: [])

    class State:
        _bills = staticmethod(lambda token: [])
        # checkin_status 单账号时调 state._checkin_for_account（RaccoonProvider
        # 上的转发方法）。这里指向模块里的真实现，走真实分支。
        def _checkin_for_account(self, acct, *, index):
            return quota._checkin_for_account(self, acct, index=index)

    st = quota.checkin_status(State())
    assert isinstance(st.get("accounts"), list) and len(st["accounts"]) == 1
    assert st["accounts"][0]["id"] == acct.id
    assert st["accounts"][0]["claimable"] is True


# ---------------------------------------------------------------------------
# 领取成功后界面必须自己变「已签到」，不用手刷页面
# ---------------------------------------------------------------------------
class _FakeBenefitsManager:
    """只记 invalidate_checkin 的调用；签到查询仍走真实的 raccoon 分支。"""

    def __init__(self):
        self.invalidated: list[str] = []

    def invalidate_checkin(self, provider_id: str) -> None:
        self.invalidated.append(provider_id)

    def invalidate_quota(self, provider_id: str) -> int:  # pragma: no cover
        return 0

    def provider_ids(self):  # pragma: no cover
        return ["raccoon"]


def _stub_raccoon_state(monkeypatch, *, submit_result):
    from buddy_proxy.web.ui import queries

    manager = _FakeBenefitsManager()
    state = type("S", (), {})()
    state.benefits = manager
    monkeypatch.setattr(queries, "get_state", lambda: state)
    monkeypatch.setattr(quota, "start_daily_claim", lambda aid: {"ok": True, "points": 300})
    monkeypatch.setattr(quota, "submit_daily_claim",
                        lambda aid, captcha: dict(submit_result))
    return manager


def test_claim_submit_invalidates_checkin_cache(monkeypatch):
    """领取成功后作废签到缓存——否则前端重拉快照拿回旧值，要手刷才见成功。

    2026-12-10 实报：验证码过了、流水已到账，卡片仍显示「可领 / 尚未到账」。
    根因是 /ui/api/benefits 有 5 分钟缓存，而领取走的是另一条接口，没人清它。
    """
    from fastapi.testclient import TestClient

    from buddy_proxy.web.ui import channels, queries

    manager = _stub_raccoon_state(
        monkeypatch, submit_result={"checked_in": True, "credits": 300.0})
    r = TestClient(channels.app).post("/ui/api/checkin/raccoon/claim/submit",
                                      json={"account_id": "pu-01a2", "captcha_param": "ok"})
    assert r.status_code == 200, r.text
    assert r.json()["checked_in"] is True
    assert "raccoon" in manager.invalidated, (
        "领取成功后必须作废签到缓存，否则界面停在旧的「未到账」")


def test_claim_start_invalidates_checkin_cache(monkeypatch):
    """点「验证并领取」当下也清一次：跨零点后标签页还开着时缓存是昨天的。"""
    from fastapi.testclient import TestClient

    from buddy_proxy.web.ui import channels, queries  # noqa: F401

    manager = _stub_raccoon_state(monkeypatch, submit_result={"checked_in": True})
    r = TestClient(channels.app).post("/ui/api/checkin/raccoon/claim/start",
                                      json={"account_id": "pu-01a2"})
    assert r.status_code == 200, r.text
    assert "raccoon" in manager.invalidated


def test_claim_submit_still_errors_when_not_landed(monkeypatch):
    """没在流水里看到这笔 → ``checked_in`` 必须是 False（前端据此不报成功）。"""
    from fastapi.testclient import TestClient

    from buddy_proxy.web.ui import channels

    _stub_raccoon_state(monkeypatch,
                        submit_result={"checked_in": False, "message": "领取已提交"})
    r = TestClient(channels.app).post("/ui/api/checkin/raccoon/claim/submit",
                                      json={"account_id": "pu-01a2", "captcha_param": "ok"})
    assert r.status_code == 200
    assert r.json()["checked_in"] is False


# ---------------------------------------------------------------------------
# 前端：领取成功后的状态必须活过签到页重绘
# ---------------------------------------------------------------------------
_STATIC = pathlib.Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"
_CLAIM_JS = _STATIC / "benefits_raccoon_claim.js"
_BENEFITS_JS = _STATIC / "benefits.js"
#: 阿里云验证码 SDK（上游前端用的同一份，见 benefits_raccoon_claim.js）
RACCOON_CAPTCHA_SDK_URL = "https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js"


def test_claim_entry_lives_in_the_account_card():
    """「验证并领取」入口在这个号的账号卡里，不是网格下面另起一块。

    2026-12-10 第二版：第一版把领取按钮放到卡片网格下面的独立区域，账号行里
    的提示写着「点下方「验证并领取」」，而按钮在整页最底下——用户实报
    「按钮呢，被你改没了」。入口必须跟账号行长在一起，哪个号点了哪个号下面
    出验证码。
    """
    claim = _CLAIM_JS.read_text(encoding="utf-8")
    benefits = _BENEFITS_JS.read_text(encoding="utf-8")
    html = (_STATIC / "index.html").read_text(encoding="utf-8")
    # 网格下面不再有独立领取区
    assert "rc-claim-host" not in html
    # 账号行渲染里调用入口函数，且入口带挂载点（验证码搬进这里）
    details = benefits.split("function checkinAccountDetails(c)", 1)[1]
    details = details.split("\nfunction ", 1)[0]
    assert "entryFn(a.id, a)" in details
    assert "typeof raccoonClaimEntryHtml === 'function'" in details
    # 验证码区也画在卡片里：不画的话已领过的号再点「验证并领取」没有入口行，
    # 追加时 mount 会留在卡片里变成一个永不搬走的空壳（实测出现两份账号行）
    assert "boxesFn(a.id)" in details
    assert 'data-claim-mount="${esc(a.id)}">${box}</div>' in details
    assert "data-account=" in details, "账号行要带账号 id，重绘时按它找回位置"
    entry = claim.split("function raccoonClaimEntryHtml(accountId, a)", 1)[1]
    entry = entry.split("\nfunction ", 1)[0]
    assert 'data-raccoon-claim="' in entry
    assert 'data-claim-mount="' in entry
    # 点按钮时先把验证码区挂进这个号的挂载点，再发 prepare
    start = claim.split("async function raccoonClaimStart(accountId)", 1)[1]
    body = start.split("\nfunction ", 1)[0]
    mount_pos = body.index("data-claim-mount=")
    api_pos = body.index("await api('/ui/api/checkin/raccoon/claim/start'")
    assert mount_pos < api_pos, "先挂进卡片再 prepare，用户才能看到点的是哪个号"
    assert "mount.insertAdjacentHTML('beforeend', raccoonClaimBoxHtml(accountId))" in body


def test_claimed_entries_show_no_button_and_use_the_primary_component():
    """签完到的号不再展示「验证并领取」按钮；按钮走全局 .primary 组件。

    2026-12-10 实报：「签完到的不用再展示按钮」「按钮的样式也太原始了吧」。
    已到账的卡上本来就是「已签到」，旁边再挂一个点了没用的按钮会让人怀疑
    点错；而自己写一套 ghost 小按钮，和卡里其它按钮（刷新用 .ghost、
    领取用 .primary）是两套皮肤。
    """
    claim = _CLAIM_JS.read_text(encoding="utf-8")
    entry = claim.split("function raccoonClaimEntryHtml(accountId, a)", 1)[1]
    entry = entry.split("\nfunction ", 1)[0]
    # 按钮只出现在「还需要领」的分支里，且是 .primary
    assert "if (!raccoonNeedsClaim(a))" in entry
    assert entry.index("raccoonNeedsClaim(a)") < entry.index('class="primary rc-claim-btn"')
    assert 'class="ghost rc-claim-btn"' not in entry, "别再自造一套 ghost 按钮"
    # 已到账分支里没有按钮，只有挂载点（+ 可选的「已领」文字）：
    # 截到 if 块闭合：按钮在后面的「还要领」分支里
    claimed_branch = entry.split("if (!raccoonNeedsClaim(a)) {", 1)[1]
    claimed_branch = claimed_branch.split("\n  }\n", 1)[0] + "\n  }\n"
    assert "<button" not in claimed_branch, "已到账的号不能挂按钮"
    assert "return mount" in claimed_branch, \
        "已到账的号也要留挂载点：重绘时验证码区/状态行要能搬回去"
    needs = claim.split("function raccoonNeedsClaim(a)", 1)[1].split("\nfunction ", 1)[0]
    assert "a.checked_in" in needs and "a.claimable" in needs
    assert "claimed_accounts" not in needs, "到没到账只认 checked_in，不靠名字比对"
    css = (_STATIC / "style.css").read_text(encoding="utf-8")
    btn_rule = css.split(".rc-claim-btn {", 1)[1].split("}", 1)[0]
    assert "background" not in btn_rule and "color" not in btn_rule, \
        ".rc-claim-btn 只收尺寸，配色交给全局 .primary"



def test_checkin_grid_no_longer_wipes_cards():
    """签到卡片网格按通道增量维护——整块 innerHTML 会把在途验证码销毁。

    签到页每 60s 重绘一次，卡片里现在挂着验证码 iframe。「正展开验证码的
    卡片跳过」这条是本用例的重点：只比数据指纹不够，数据在这期间照样会变。
    """
    benefits = _BENEFITS_JS.read_text(encoding="utf-8")
    claim = _CLAIM_JS.read_text(encoding="utf-8")
    body = benefits.split("function renderCheckin(opts)", 1)[1]
    body = body.split("\nfunction ", 1)[0]
    assert "raccoonSyncCheckinGrid(document.getElementById('checkin-rows'), rows)" in body
    assert "grid.innerHTML = rows.length" not in body, "网格不能再整块重建"
    sync = benefits.split("function raccoonSyncCheckinGrid(grid, rows)", 1)[1]
    sync = sync.split("\nfunction ", 1)[0]
    for needle in ("insertAdjacentHTML('beforeend'", "card.outerHTML = html",
                   "el.remove()"):
        assert needle in sync, f"增量维护缺少 {needle}"
    assert "hold.has(p.id)" in sync, "数据变了也要跳过正在领取的卡片"
    assert "raccoonExpandedCards" in sync
    # 换卡片前先把验证码区摘掉：outerHTML 是「删旧 + 插新」两步，没摘的话
    # 解析新卡片时旧验证码还挂在 mount 上会被复制一份（实测账号行出现两份）
    assert "card.querySelectorAll('[data-claim-mount] .rc-claim').forEach(el => el.remove())" in sync
    # 指纹不能带折叠状态：带了的话展开中的卡片永远被判「数据变了」
    sig = benefits.split("function _checkinCardSig(p)", 1)[1]
    sig = sig.split("\nfunction ", 1)[0]
    assert "CHECKIN_DETAIL_FOLD" not in sig
    expanded = claim.split("function raccoonExpandedCards()", 1)[1]
    expanded = expanded.split("\nfunction ", 1)[0]
    assert "out.add('raccoon')" in expanded
    # 每张通道卡要有稳定的 id，增量维护靠它认卡
    assert "id=\"checkin-card-${esc(p.id)}\"" in benefits
    # 按钮走文档级委托，重绘换节点后依然有效
    assert 'onclick="raccoonClaimStart(' not in claim


# ---------------------------------------------------------------------------
# 多账号同时验证：每账号一个 iframe（阿里云 SDK 是全局单例）
# ---------------------------------------------------------------------------
_FRAME_HTML = _STATIC / "benefits_raccoon_claim_frame.html"


def test_captcha_lives_in_per_account_iframe():
    """每个账号一个 iframe 装验证码——同页第二次 init 会清空第一个容器。

    2026-12-10 真机实测同一份 SDK bundle：同文档 init 两个容器，第一个的
    children 归 0、只有第二个出现「点击开始验证」；而两个 iframe 各自渲染、
    回调归属正确（点 A 只触发 A 的 captchaVerifyCallback）。用户实报的
    「只能一个个签」「点了签这个、另一个自动签了」就是前一种行为。
    """
    claim = _CLAIM_JS.read_text(encoding="utf-8")
    frame = _FRAME_HTML.read_text(encoding="utf-8")
    # 父页面只发指令，验证码在 iframe 里 init
    assert "function raccoonClaimBoxHtml(accountId)" in claim
    assert "<iframe class=\"rc-claim-frame\"" in claim
    assert "initAliyunCaptcha" not in claim, (
        "父页面不能再直接 init 验证码——那样第二个号会把第一个顶掉")
    # iframe 各自加载 SDK（隔离全局单例状态的唯一办法）
    assert RACCOON_CAPTCHA_SDK_URL in frame
    assert "initAliyunCaptcha({" in frame
    # 父 → 子指令、子 → 父事件，账号 id 必带（否则多账号时不知道是谁的回调）
    assert "type: 'rc-cmd'" in claim
    assert "account_id: accountId" in claim
    assert "parent.postMessage" in frame
    assert "type: 'rc-event'" in frame


def test_frame_config_before_sdk_script():
    """``AliyunCaptchaConfig`` 必须在 SDK 脚本**之前**就位，否则 prefix 读不到。

    SDK 加载时就读它（见 benefits_raccoon_claim.js 里的历史注释：隐式分支
    只 console.error、容器里一个子节点都没有，用户点了毫无反应）。
    """
    frame = _FRAME_HTML.read_text(encoding="utf-8")
    assert frame.index("window.AliyunCaptchaConfig") < frame.index(RACCOON_CAPTCHA_SDK_URL), (
        "AliyunCaptchaConfig 要写在 SDK <script> 之前")


def test_frame_script_not_referenced_by_index():
    """iframe 用的脚本不拆成 static/*.js。

    tests/test_ui_admin.py 要求 static 下每个 .js 都被 index.html 引用；iframe
    专用脚本不该出现在主页面里，所以内联在 frame html 里。
    """
    on_disk = {p.name for p in _STATIC.iterdir() if p.suffix == ".js"}
    assert not any("claim_frame" in n for n in on_disk), (
        "iframe 专用脚本要内联在 frame html 里，否则 test_ui_admin 会红")


def test_frame_events_only_from_own_iframe():
    """只认该账号自己那个 iframe 的 postMessage。

    页面上还有别的 iframe（各通道面板），任何窗口都能 postMessage 一个
    ``{type:'rc-event', account_id, event:'verified'}``——不校验来源的话，
    伪造一条就能替任意账号触发提交（captcha_param 是攻击者给的）。
    """
    claim = _CLAIM_JS.read_text(encoding="utf-8")
    handler = claim.split("function _rcOnFrameEvent(ev)", 1)[1].split("\nfunction ", 1)[0]
    assert "ev.source !== own.contentWindow" in handler, (
        "iframe 事件要校验 ev.source 是该账号自己的 iframe")
    assert "type !== 'rc-event'" in handler


def test_frame_init_is_driven_by_loaded_event_not_onload():
    """init 由 iframe 的 ``loaded`` 事件触发，不挂 onload。

    iframe 里要加载外部 SDK，onload 可能在 frame 自己的
    ``addEventListener('message')`` **之前**就触发——那时发的 init 会被丢掉，
    表现为「点了验证并领取，容器里什么都没有」。
    """
    claim = _CLAIM_JS.read_text(encoding="utf-8")
    assert "frame.onload" not in claim, "别用 onload 发 init，会早于 frame 的 listener"
    handler = claim.split("function _rcOnFrameEvent(ev)", 1)[1].split("\nfunction ", 1)[0]
    assert "d.event === 'loaded'" in handler
    assert "cmd: 'init'" in handler
    frame = _FRAME_HTML.read_text(encoding="utf-8")
    assert "send({event: 'loaded'})" in frame, "iframe 脚本执行完要主动要一次 init"


def test_idle_box_removed_when_account_no_longer_claimable():
    """空闲且无文案的框，在账号已不可领时必须收掉。

    否则号在别的机器上签掉了（或被删），面板上会永远留着一个点不动的
    「验证并领取」。有终态文案的框要留着（用户要看结果），在途的框不能动
    （会打断正在拖的验证码）——两种都要放过。
    """
    claim = _CLAIM_JS.read_text(encoding="utf-8")
    sync = claim.split("function raccoonSyncClaimBoxes()", 1)[1].split("\nfunction ", 1)[0]
    assert "!claimable.has(accountId) && !box.state" in sync, (
        "空闲且无终态文案的框，账号不可领时要删掉")
    # 在途与有文案的一律留着
    assert "const inFlight = box.phase === 'prepare' || box.phase === 'captcha'" in sync
    assert "!inFlight && (box.day !== today" in sync


def test_nodes_requeried_after_await_and_stale_round_dropped():
    """await 之后重新取节点；上一轮 iframe 迟到的 verified 要按 round 丢弃。

    两条都是同一类 bug 的两个面：
    - ``raccoonClaimStart`` 在 ``await api(.../claim/start)`` 之前取 DOM 句柄，
      await 期间来一次重绘就把它们变成孤儿；往孤儿上设 ``src``，验证码画在
      看不见的地方，而 phase 停在 ``captcha``——用户永远等不到结果。
    - iframe 的 WindowProxy 跨导航不变：「收起再点开」后旧文档迟到的
      ``verified`` 能通过 ``ev.source`` 校验，只能靠 round 区分。
    """
    claim = _CLAIM_JS.read_text(encoding="utf-8")
    start = claim.split("async function raccoonClaimStart(accountId)", 1)[1]
    body = start.split("\nfunction ", 1)[0]
    await_pos = body.index("await api('/ui/api/checkin/raccoon/claim/start'")
    after = body[await_pos:]
    # await 之后才取 slot / frame / btn
    for name in ("rc-claim-slot-", "rc-claim-frame-"):
        assert name in after, f"{name} 要在 await 之后现查，不能复用 await 前的句柄"
    assert "raccoonClaimBtn(accountId)" in after
    # round：发起时递增、事件里比对、iframe 事件里带上
    assert "const RACCOON_CLAIM_ROUND = {n: 0};" in claim
    assert "round" in body.split("const url =", 1)[1].split(";", 1)[0], "iframe URL 要带 round"
    handler = claim.split("function _rcOnFrameEvent(ev)", 1)[1].split("\nfunction ", 1)[0]
    assert "Number(d.round) !== box.round" in handler
    frame = _FRAME_HTML.read_text(encoding="utf-8")
    assert "round: ROUND" in frame, "iframe 回事件要带上自己的 round"


def test_claim_submit_records_which_account_landed(monkeypatch):
    """到账后要记下**是哪个号**领的——日历「今日明细」靠它分账号显示。

    流水只说明「这个号今天到账了」，说明不了是谁领的：别的机器、桌面客户
    端、自动巡检都会让它到账。本机手动过滑块领到的那个号，只有本地记录
    知道；不记的话，用户在看板上永远看不出小浣熊还有哪几个号没到账
    （2026-12-10 实报）。
    """
    from fastapi.testclient import TestClient

    from buddy_proxy.web.ui import channels

    manager = _stub_raccoon_state(
        monkeypatch, submit_result={"checked_in": True, "credits": 300.0})
    calls = []
    manager.history = type("H", (), {
        "append": lambda self, *a, **kw: calls.append((a, kw))})()
    r = TestClient(channels.app).post(
        "/ui/api/checkin/raccoon/claim/submit",
        json={"account_id": "pu-01a2", "captcha_param": "ok"})
    assert r.status_code == 200
    assert len(calls) == 1, "到账就要记一条，不多不少"
    (args, kw) = calls[0]
    assert args[0] == "raccoon" and kw["ok"] is True
    assert kw["accounts"], "记录里要带账号名，否则日历分不出是谁领的"
    assert kw["credits"] == 300.0


def test_claim_submit_without_arrival_records_nothing(monkeypatch):
    """流水没看到就不记账：没到账的点击记成功会让日历虚报。"""
    from fastapi.testclient import TestClient

    from buddy_proxy.web.ui import channels

    manager = _stub_raccoon_state(
        monkeypatch, submit_result={"checked_in": False, "message": "领取已提交"})
    calls = []
    manager.history = type("H", (), {
        "append": lambda self, *a, **kw: calls.append((a, kw))})()
    TestClient(channels.app).post("/ui/api/checkin/raccoon/claim/submit",
                                  json={"account_id": "pu-01a2", "captcha_param": "ok"})
    assert calls == [], "没到账不该记成功"


def test_multi_account_checkin_status_carries_account_details(monkeypatch):
    """多账号分支必须把逐账号明细塞进 ``accounts``。

    以前 details 全程没人用，前端拿到的是空明细——签到卡账号行展开是空的，
    日历「今日明细」里小浣熊只剩一个通道名。单账号分支一直有 accounts，
    两边口径必须一致。
    """
    from types import SimpleNamespace

    from buddy_proxy.raccoon import quota

    accts = [SimpleNamespace(id=f"pu-01a2-{i}", alias=f"号{i}", name="") for i in range(3)]
    monkeypatch.setattr(quota, "list_accounts", lambda: accts)

    class State:
        def _bills(self, token):
            return []

        def _checkin_for_account(self, acct, *, index):
            return quota._checkin_for_account(self, acct, index=index)

    # 每个号都「今天到账」，靠流水判定；这里只锁「明细有没有被带出去」
    monkeypatch.setattr(quota, "ensure_account_token", lambda aid: ("tok", {}))
    monkeypatch.setattr(quota, "has_daily_grant_today", lambda bills: True)
    monkeypatch.setattr(quota, "_today_daily_grant_points", lambda bills: 300.0)
    monkeypatch.setattr(quota, "_daily_grant_dates", lambda bills: [])
    st = quota.checkin_status(State())
    accs = st.get("accounts")
    assert isinstance(accs, list) and len(accs) == 3
    assert [a["id"] for a in accs] == [a.id for a in accts]
    assert all(a["checked_in"] for a in accs)
    assert accs[0]["daily_credit"] == 300.0


def test_snapshot_publishes_today_claimed_accounts(monkeypatch):
    """今天本机领过的账号名要下发到 ``checkin.claimed_accounts``。

    前端用它把账号行标成「本机领取」，没有它的已到账账号标「到账（别处）」。
    """
    import asyncio
    import pathlib
    import tempfile
    from types import SimpleNamespace

    from buddy_proxy import benefits as B

    class FakeProv:
        id = "raccoon"
        name = "商汤小浣熊"
        supports_checkin = True

        def checkin_status(self):
            return {"checked_in": True, "claimable": False, "accounts": [
                {"index": 1, "id": "pu-01a2", "name": "甲", "checked_in": True},
            ]}

        def quota(self):  # pragma: no cover - 本用例不关心额度
            return None

    path = pathlib.Path(tempfile.mkdtemp()) / "checkin.jsonl"
    mgr = B.BenefitsManager(path, SimpleNamespace())
    mgr.checkin_providers = lambda: {"raccoon": FakeProv()}  # type: ignore[assignment]
    mgr.history.append("raccoon", ok=True, message="手动领取成功",
                       credits=300.0, accounts=["甲"])
    entry = asyncio.run(mgr._provider_entry(
        "raccoon", FakeProv(), set(), {}, B._today(),
        landed=mgr.history.claimed_accounts_today()))
    assert entry["checkin"]["claimed_accounts"] == ["甲"]
    # 别的日子的记录不影响今天
    mgr.history.append("raccoon", ok=True, message="昨天",
                       date="2000-01-01", accounts=["乙"])
    assert mgr.history.claimed_accounts_today() == {"raccoon": ["甲"]}


def test_today_calendar_lists_raccoon_when_only_some_accounts_landed():
    """今天只要查过上游状态，已签的通道就要出现在日历「今日」那一格。

    2026-12-10 实报：日历右下写着「已签积分 +1800」，下面列的 5 个通道里没有
    小浣熊——status_credits 算进去了，providers 没加进去。而小浣熊是 9 个号
    签了一半的常态，正好是最需要看到它的一天。
    """
    import asyncio
    import pathlib
    import tempfile
    from types import SimpleNamespace

    from buddy_proxy import benefits as B

    class FakeProv:
        id = "raccoon"
        name = "商汤小浣熊"
        supports_checkin = True

        def checkin_status(self):
            return {"checked_in": False, "claimable": True, "accounts": [
                {"index": 1, "id": "pu-1", "name": "甲", "checked_in": True,
                 "claimable": False, "daily_credit": 300.0},
                {"index": 2, "id": "pu-2", "name": "乙", "checked_in": False,
                 "claimable": True, "daily_credit": None},
            ]}

        def quota(self):  # pragma: no cover - 本用例不关心额度
            return None

    path = pathlib.Path(tempfile.mkdtemp()) / "checkin.jsonl"
    # snapshot 走 _providers()（默认 codebuddy + state.providers），不是
    # checkin_providers()——桩在后者上会让这条用例对着空快照断言。
    fake = FakeProv()
    mgr = B.BenefitsManager(path, SimpleNamespace(providers={"raccoon": fake}))
    snap = asyncio.run(mgr.snapshot())
    today = next(d for d in snap["calendar"] if d["date"] == B._today())
    assert "raccoon" in today["providers"], (
        "今天查过上游状态，已签的通道必须在今日明细里")
    assert today["status_credits"]["raccoon"] == 300.0
    # 日历每一行自己的金额也跟着走 status_credits：前端今天优先读它，
    # 只写进字典里、calendar 不带上，通道行永远是「—」而右下角有数。
    # 账号级明细同理——history.calendar 早就产出 "accounts"，但这里以前
    # 不往外带，子行从来没渲染过。
    assert "accounts" in today
    assert today["accounts"] == {}


def test_calendar_carries_account_names_from_manual_claims():
    """手动领取记下的账号名要一路带到日历，不然「按号显示已领」是空的。"""
    import pathlib
    import tempfile
    from types import SimpleNamespace

    from buddy_proxy import benefits as B

    path = pathlib.Path(tempfile.mkdtemp()) / "checkin.jsonl"
    mgr = B.BenefitsManager(path, SimpleNamespace(providers={}))
    mgr.history.append("raccoon", ok=True, message="手动领取成功",
                       credits=300.0, accounts=["乙", "甲"])
    mgr.history.append("raccoon", ok=True, message="手动领取成功",
                       credits=300.0, accounts=["乙"])
    today = next(d for d in mgr.history.calendar(35) if d["date"] == B._today())
    assert today["accounts"] == {"raccoon": ["乙", "甲"]}, "同名账号只出现一次"
