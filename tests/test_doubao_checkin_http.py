"""豆包纯 HTTP 签到（checkin_http）单测：不打网、不起 App。"""
from __future__ import annotations

import json
import threading
import urllib.parse

import pytest

from buddy_proxy.doubao import checkin_http as http_checkin
from buddy_proxy.doubao.checkin_http import (
    DoubaoAccount,
    classify_claim,
    accounts_from_cookies,
    cookie_header_for,
    parse_detail,
)


def _detail_payload(*, checked=False, claimable=True, amount=200, days=0):
    return {"code": 0, "data": {
        "campaign_code": "pc_incentive_task_mvp_v3",
        "tasks": [
            {"campaign_code": "daily_signin", "campaign_group_code": "pc_incentive_task_mvp_v3",
             "task_kind": "daily_signin", "task_status": 3 if checked else 1,
             "reward_mode": 2,
             "daily_checkin": {
                 "checked_in_today": checked, "continuous_days": days, "total_days": 31,
                 "last_checkin_date": "2026-12-23",
                 "reward": {"reward_amount": amount, "reward_type": "quota_grant"},
             }},
            {"campaign_code": "select_work_fields", "task_kind": "chat_activity",
             "task_status": 1},
        ],
    }}


def _claim_ok():
    return {"code": 0, "data": {"task_status": 3}}


def _claim_biz(code, msg):
    return {"code": 0, "data": {"biz_error": {"code": code, "message": msg,
                                              "toast_status": "warning"},
                                "task_status": 0}}


def _cookies(**extra):
    base = {
        "sessionid": "sid-current", "sessionid_ss": "sid-current", "sid_tt": "sid-current",
        "ttwid": "ttwid-value", "odin_tt": "odin-value", "passport_csrf_token": "csrf-1",
        "multi_sids": urllib.parse.quote("111:sid-a|222:sid-current|333:sid-c"),
    }
    base.update(extra)
    return base


def _session_of(header):
    """从 Cookie 头里取 ``sessionid``（区分 ``sessionid=`` 与 ``multi_sids`` 里的同形子串）。"""
    for part in (header or "").split(";"):
        key, _, value = part.strip().partition("=")
        if key == "sessionid":
            return value
    return ""


# ---- 参数 / 解析 ---------------------------------------------------------

def test_accounts_from_cookies_splits_multi_sids_and_marks_current():
    accounts = accounts_from_cookies(_cookies())
    assert [a.uid for a in accounts] == ["222", "111", "333"]
    assert accounts[0].current is True
    assert [a.sessionid for a in accounts] == ["sid-current", "sid-a", "sid-c"]
    assert [a.index for a in accounts] == [1, 2, 3]


def test_accounts_from_cookies_single_session_without_multi_sids():
    accounts = accounts_from_cookies({"sessionid": "only-sid"})
    assert len(accounts) == 1
    assert accounts[0].sessionid == "only-sid" and accounts[0].current is True
    assert accounts_from_cookies({}) == []
    assert accounts_from_cookies({"sessionid": ""}) == []


def test_accounts_from_cookies_garbage_multi_sids_is_ignored():
    accounts = accounts_from_cookies({"sessionid": "s", "multi_sids": "not:a:valid|"})
    assert [a.sessionid for a in accounts] == ["s"] or accounts[0].sessionid == "s"
    assert all(a.sessionid for a in accounts)


def test_cookie_header_switches_session_but_keeps_device_cookies():
    accounts = accounts_from_cookies(_cookies())
    target = next(a for a in accounts if a.uid == "111")
    header = cookie_header_for(target, _cookies())
    assert _session_of(header) == "sid-a"
    assert "sid_tt=sid-a" in header and "sessionid_ss=sid-a" in header
    assert "ttwid=ttwid-value" in header
    assert "csrf-1" in header
    assert "multi_sids=" in header
    # 账号级 cookie 被替换成目标号的，不再携带当前激活号的 sessionid/sid_tt。
    assert "; sessionid=sid-current" not in header
    assert "sid_tt=sid-current" not in header


def test_classify_claim_success_codes():
    assert classify_claim(_claim_ok())[0] == "claimed"
    for code in (0, 4, 6, "0", "4", "6"):
        assert classify_claim({"code": 0, "data": {"biz_error": {"code": code}}})[0] == "claimed"


def test_classify_claim_distinguishes_not_eligible_and_pending():
    assert classify_claim(_claim_biz(2, "当前暂不符合领取条件")) == (
        "not_eligible", "当前暂不符合领取条件")
    assert classify_claim(_claim_biz(3, "领取结果确认中，请稍后重试")) == (
        "pending", "领取结果确认中，请稍后重试")
    assert classify_claim(_claim_biz(9, "未知错误"))[0] == "error"


def test_classify_claim_outer_code_failure():
    assert classify_claim({"code": 710010202, "msg": "系统错误"})[0] == "error"
    assert classify_claim({"code": 710012001})[0] == "error"
    assert classify_claim(None)[0] == "error"
    assert classify_claim({"code": 0, "data": {}}) == ("claimed", "")


def test_parse_detail_uses_campaign_parser():
    parsed = parse_detail(_detail_payload(checked=False, claimable=True))
    assert parsed["checked_in"] is False and parsed["claimable"] is True
    parsed = parse_detail(_detail_payload(checked=True))
    assert parsed["checked_in"] is True and parsed["claimable"] is False
    assert parse_detail({"code": 710010702}) is None


# ---- HTTP 层（打桩 urllib） ---------------------------------------------

class FakeResponse:
    def __init__(self, body, status=200):
        self._body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.status = status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _patch_urlopen(monkeypatch, table):
    """table: list of (path_substr, response_obj_or_callable)."""
    calls = []

    def fake_urlopen(req, timeout=20):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        calls.append(url)
        for needle, resp in table:
            if needle in url:
                if callable(resp):
                    return resp(req)
                if isinstance(resp, Exception):
                    raise resp
                return FakeResponse(resp)
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(http_checkin.urllib.request, "urlopen", fake_urlopen)
    return calls


def test_fetch_detail_posts_campaign_group_with_cookie(monkeypatch):
    calls = _patch_urlopen(monkeypatch, [
        ("/alice/ug/campaign/v3/detail/", _detail_payload(checked=False, claimable=True))])
    acct = DoubaoAccount(uid="222", sessionid="sid-current", index=1)
    detail, res = http_checkin.fetch_detail(acct, _cookies())
    assert res.status == 200 and detail is not None
    assert detail["claimable"] is True and detail["daily_credit"] == 200
    assert calls[0].startswith("https://www.doubao.com/alice/ug/campaign/v3/detail/?")
    assert "aid=1044603" in calls[0] and "doubao_device_platform=desktop" in calls[0]


def test_fetch_detail_login_expired_is_explained():
    acct = DoubaoAccount(uid="1", sessionid="s", index=1)
    # 构造一个 business error 响应
    res = http_checkin.HttpResult(status=200, data={"code": 710012001})
    assert http_checkin._detail_error(res) == "登录态失效（请重新登录豆包）"
    assert "campaign not found" in http_checkin._detail_error(
        http_checkin.HttpResult(status=200, data={"code": 2}))
    assert http_checkin._detail_error(http_checkin.HttpResult(status=500)) == "http 500"


def test_claim_reward_body_uses_campaign_item_code(monkeypatch):
    seen = {}

    def fake_urlopen(req, timeout=20):
        seen["url"] = req.full_url
        seen["body"] = json.loads(req.data.decode())
        seen["headers"] = {k.lower(): v for k, v in req.header_items()}
        return FakeResponse(_claim_ok())

    monkeypatch.setattr(http_checkin.urllib.request, "urlopen", fake_urlopen)
    acct = DoubaoAccount(uid="222", sessionid="sid-current", index=1)
    outcome, msg, res = http_checkin.claim_reward(acct, _cookies())
    assert outcome == "claimed" and msg == ""
    assert seen["body"] == {
        "task_id": "", "campaign_group_code": "pc_incentive_task_mvp_v3",
        "campaign_item_code": "daily_signin",
    }
    assert "campaign_code" not in seen["body"]
    assert seen["headers"]["x-tt-passport-csrf-token"] == "csrf-1"
    assert seen["headers"]["origin"] == "https://www.doubao.com"
    assert seen["headers"]["referer"] == "https://www.doubao.com/chat/"
    assert "SamanthaDoubaoWork/" in seen["headers"]["user-agent"]
    assert "sessionid=sid-current" in seen["headers"]["cookie"]


def test_checkin_account_already_signed_skips_claim(monkeypatch):
    calls = _patch_urlopen(monkeypatch, [
        ("/alice/ug/campaign/v3/detail/", _detail_payload(checked=True)),
    ])
    acct = DoubaoAccount(uid="222", sessionid="sid-current", index=1)
    out = http_checkin.checkin_account(acct, _cookies())
    assert out["checked_in"] is True and out["claimed"] is False
    assert out["outcome"] == "already"
    assert len(calls) == 1, "已签到时不应调用领取接口"


def test_checkin_account_claim_then_recheck_confirms(monkeypatch):
    state = {"checked": False}

    def detail(_req):
        return FakeResponse(_detail_payload(checked=state["checked"]))

    def claim(_req):
        state["checked"] = True
        return FakeResponse(_claim_ok())

    _patch_urlopen(monkeypatch, [
        ("/item/reward/claim/", claim),
        ("/alice/ug/campaign/v3/detail/", detail),
    ])
    acct = DoubaoAccount(uid="222", sessionid="sid-current", index=1)
    out = http_checkin.checkin_account(acct, _cookies())
    assert out["checked_in"] is True and out["claimed"] is True
    assert out["outcome"] == "claimed"
    assert out["message"] == "签到成功"


def test_checkin_account_claim_success_without_recheck_is_not_trusted(monkeypatch):
    """领取回成功码但 detail 复查没翻 true：不算成功。"""
    _patch_urlopen(monkeypatch, [
        ("/item/reward/claim/", _claim_ok()),
        ("/alice/ug/campaign/v3/detail/", _detail_payload(checked=False)),
    ])
    acct = DoubaoAccount(uid="222", sessionid="sid-current", index=1)
    out = http_checkin.checkin_account(acct, _cookies(), poll_seconds=0)
    assert out["checked_in"] is False and out["claimed"] is False
    assert out["outcome"] == "claimed"  # 保留响应原因，但未确认到账
    assert "未确认" in out["message"]


def test_checkin_account_pending_claim_is_not_success(monkeypatch):
    _patch_urlopen(monkeypatch, [
        ("/item/reward/claim/", _claim_biz(3, "领取结果确认中，请稍后重试")),
        ("/alice/ug/campaign/v3/detail/", _detail_payload(checked=False)),
    ])
    acct = DoubaoAccount(uid="222", sessionid="sid-current", index=1)
    out = http_checkin.checkin_account(acct, _cookies(), poll_seconds=0)
    assert out["checked_in"] is False and out["outcome"] == "pending"
    assert "确认中" in out["message"]


def test_checkin_account_not_eligible(monkeypatch):
    _patch_urlopen(monkeypatch, [
        ("/item/reward/claim/", _claim_biz(2, "当前暂不符合领取条件")),
        ("/alice/ug/campaign/v3/detail/", _detail_payload(checked=False)),
    ])
    acct = DoubaoAccount(uid="222", sessionid="sid-current", index=1)
    out = http_checkin.checkin_account(acct, _cookies(), poll_seconds=0)
    assert out["outcome"] == "not_eligible" and out["checked_in"] is False


def test_checkin_account_detail_error_never_claims(monkeypatch):
    calls = _patch_urlopen(monkeypatch, [
        ("/alice/ug/campaign/v3/detail/", {"code": 710012001}),
    ])
    acct = DoubaoAccount(uid="222", sessionid="sid-current", index=1)
    out = http_checkin.checkin_account(acct, _cookies())
    assert out["outcome"] == "error" and out["checked_in"] is False
    assert len(calls) == 1


# ---- 多账号遍历 ---------------------------------------------------------

class FakeWs:
    def __init__(self, cookies):
        self.cookies = cookies

    def cmd(self, method, params, timeout=20):
        assert method == "Network.getAllCookies"
        return {"result": {"cookies": self.cookies}}


class FakeClient:
    def __init__(self, cookies):
        self._ws = FakeWs(cookies)
        self._ws_lock = threading.Lock()


def _cdp_cookies(**extra):
    ck = _cookies()
    items = []
    for name, value in ck.items():
        items.append({"domain": ".doubao.com", "name": name, "value": value})
    items.append({"domain": "example.com", "name": "other", "value": "x"})
    for name, value in extra.items():
        items.append({"domain": ".doubao.com", "name": name, "value": value})
    return items


def test_cookies_from_client_reads_doubao_domain_only():
    client = FakeClient(_cdp_cookies())
    cookies = http_checkin.cookies_from_client(client)
    assert cookies["sessionid"] == "sid-current"
    assert "other" not in cookies


def test_cookies_from_client_none_when_cdp_fails():
    class Broken:
        _ws = object()
        _ws_lock = None

        def cmd(self, *a, **k):
            raise AssertionError("boom")

    class Ws(threading.Thread):
        def cmd(self, *a, **k):
            raise RuntimeError("closed")

    broken = type("C", (), {"_ws": Ws(), "_ws_lock": None})()
    assert http_checkin.cookies_from_client(broken) is None
    assert http_checkin.cookies_from_client(object()) is None


def test_fetch_status_multi_account_aggregates(monkeypatch):
    """多账号：一个已签、其余可领 → 可领（不是已签）。"""
    def detail(req):
        if _session_of(req.get_header("Cookie")) == "sid-a":
            return FakeResponse(_detail_payload(checked=True))
        return FakeResponse(_detail_payload(checked=False, claimable=True))

    _patch_urlopen(monkeypatch, [("/alice/ug/campaign/v3/detail/", detail)])
    client = FakeClient(_cdp_cookies())
    status = http_checkin.fetch_status(client)
    assert status["claimable"] is True and status["checked_in"] is False
    assert len(status["accounts"]) == 3  # multi_sids 里 3 个号
    by_uid = {a["id"]: a for a in status["accounts"]}
    assert by_uid["111"]["checked_in"] is True
    assert by_uid["222"]["claimable"] is True
    assert by_uid["333"]["claimable"] is True


def test_fetch_status_all_error_returns_none_for_cdp_fallback(monkeypatch):
    _patch_urlopen(monkeypatch, [
        ("/alice/ug/campaign/v3/detail/", {"code": 710012001})])
    client = FakeClient(_cdp_cookies())
    assert http_checkin.fetch_status(client) is None


def test_claim_iterates_all_accounts_and_skips_signed(monkeypatch):
    claims = []

    def detail(req):
        if _session_of(req.get_header("Cookie")) == "sid-a":
            return FakeResponse(_detail_payload(checked=True))
        return FakeResponse(_detail_payload(checked=False, claimable=True))

    def claim(req):
        claims.append(_session_of(req.get_header("Cookie")))
        return FakeResponse(_claim_ok())

    _patch_urlopen(monkeypatch, [
        ("/item/reward/claim/", claim),
        ("/alice/ug/campaign/v3/detail/", detail),
    ])
    client = FakeClient(_cdp_cookies())
    # detail 复查一直 claimable（没翻 true）→ 不应确认成功，但仍每个可领号各领一次
    status = http_checkin.claim(client, poll_seconds=0)
    assert claims == ["sid-current", "sid-c"], "已签的号不能重复领"
    assert status["checked_in"] is False


def test_claim_multi_account_success_reports_credits(monkeypatch):
    state = {"sid-current": False, "sid-c": False}

    def detail(req):
        sid = _session_of(req.get_header("Cookie"))
        return FakeResponse(_detail_payload(
            checked=state.get(sid, True), claimable=not state.get(sid, True)))

    def claim(req):
        state[_session_of(req.get_header("Cookie"))] = True
        return FakeResponse(_claim_ok())

    _patch_urlopen(monkeypatch, [
        ("/item/reward/claim/", claim),
        ("/alice/ug/campaign/v3/detail/", detail),
    ])
    client = FakeClient(_cdp_cookies())
    status = http_checkin.claim(client, poll_seconds=0)
    assert status["checked_in"] is True
    assert "签到成功" in status["message"] and "2" in status["message"]
    assert status["extra_credits"] == 400


def test_claim_without_cookies_returns_none(monkeypatch):
    assert http_checkin.claim(None) is None
    assert http_checkin.fetch_status(None) is None


def test_doubao_account_label_falls_back_to_uid():
    assert DoubaoAccount(uid="123", sessionid="s").label == "123"
    assert DoubaoAccount(uid="", sessionid="s", index=2).label == "#2"
    assert DoubaoAccount(uid="1", sessionid="s", nickname="昵称").label == "昵称"


# ---- provider 集成：纯 HTTP 优先、CDP 兜底 -------------------------------

def _provider(monkeypatch):
    from buddy_proxy.doubao.provider import DoubaoProvider

    provider = DoubaoProvider()
    client = FakeClient(_cdp_cookies())
    client.is_ready = True
    provider._client = client

    async def _started(*, allow_launch=True):
        provider._started = True

    monkeypatch.setattr(provider, "_ensure_started", _started)
    return provider, client


def test_provider_checkin_status_uses_pure_http_first(monkeypatch):
    provider, client = _provider(monkeypatch)
    _patch_urlopen(monkeypatch, [
        ("/alice/ug/campaign/v3/detail/", _detail_payload(checked=True))])
    called = {"cdp": False}

    from buddy_proxy.doubao import checkin as doubao_checkin

    def boom(*a, **k):
        called["cdp"] = True
        raise AssertionError("纯 HTTP 可用时不应走 CDP")

    monkeypatch.setattr(doubao_checkin, "fetch_checkin_status", boom)
    status = provider.checkin_status()
    assert status["checked_in"] is True and not status.get("query_failed")
    assert called["cdp"] is False
    assert status["accounts"][0]["checked_in"] is True


def test_provider_checkin_status_falls_back_to_cdp_when_http_unavailable(monkeypatch):
    provider, client = _provider(monkeypatch)
    _patch_urlopen(monkeypatch, [
        ("/alice/ug/campaign/v3/detail/", {"code": 710012001})])
    sentinel = {"checked_in": True, "claimable": False, "message": "cdp"}

    from buddy_proxy.doubao import checkin as doubao_checkin

    monkeypatch.setattr(doubao_checkin, "fetch_checkin_status",
                        lambda *a, **k: (dict(sentinel), doubao_checkin._DETAIL_PATH))
    status = provider.checkin_status()
    assert status == sentinel


def test_provider_checkin_claim_prefers_pure_http(monkeypatch):
    provider, client = _provider(monkeypatch)
    state = {"sid-current": False, "sid-a": True, "sid-c": False}

    def detail(req):
        sid = _session_of(req.get_header("Cookie"))
        return FakeResponse(_detail_payload(
            checked=state.get(sid, True), claimable=not state.get(sid, True)))

    def claim(req):
        state[_session_of(req.get_header("Cookie"))] = True
        return FakeResponse(_claim_ok())

    _patch_urlopen(monkeypatch, [
        ("/item/reward/claim/", claim),
        ("/alice/ug/campaign/v3/detail/", detail),
    ])
    from buddy_proxy.doubao import checkin as doubao_checkin

    def boom(*a, **k):
        raise AssertionError("纯 HTTP 领取成功后不应再点 CDP 按钮")

    monkeypatch.setattr(doubao_checkin, "claim_checkin", boom)
    result = provider.checkin_claim()
    assert result["checked_in"] is True
    assert "签到成功" in result["message"]
    assert state["sid-current"] is True and state["sid-c"] is True


def test_provider_background_claim_proceeds_when_app_running(monkeypatch):
    """后台自动巡检（allow_launch=False）：被动查询已证明 App 在跑、可领时
    必须继续纯 HTTP 领取，而不是回一个 skipped（这正是「每日签到时灵时不灵」的
    旧洞）。全程不拉起 App。"""
    provider, client = _provider(monkeypatch)
    state = {"sid-current": False, "sid-a": True, "sid-c": True}

    def detail(req):
        sid = _session_of(req.get_header("Cookie"))
        return FakeResponse(_detail_payload(
            checked=state.get(sid, True), claimable=not state.get(sid, True)))

    def claim(req):
        state[_session_of(req.get_header("Cookie"))] = True
        return FakeResponse(_claim_ok())

    _patch_urlopen(monkeypatch, [
        ("/item/reward/claim/", claim),
        ("/alice/ug/campaign/v3/detail/", detail),
    ])
    launches = []

    async def _ensure_started(*, allow_launch=True):
        launches.append(allow_launch)
        provider._started = True

    monkeypatch.setattr(provider, "_ensure_started", _ensure_started)
    result = provider.checkin_claim(allow_launch=False)
    assert result.get("skipped") is not True
    assert result["checked_in"] is True
    assert launches and all(flag is False for flag in launches)


def test_provider_background_claim_skips_when_app_not_running(monkeypatch):
    provider, client = _provider(monkeypatch)
    client.is_ready = False

    async def _ensure_started(*, allow_launch=True):
        raise RuntimeError("no cdp")

    monkeypatch.setattr(provider, "_ensure_started", _ensure_started)
    result = provider.checkin_claim(allow_launch=False)
    assert result["skipped"] is True


def test_detail_campaign_not_found_is_inactive_not_failure(monkeypatch):
    """detail 回 code=2 campaign not found = 该号没参加活动，别算成查询失败。"""
    _patch_urlopen(monkeypatch, [
        ("/alice/ug/campaign/v3/detail/", {"code": 2, "message": "campaign not found"}),
    ])
    client = FakeClient(_cdp_cookies())
    status = http_checkin.fetch_status(client)
    assert status is not None
    assert all(a.get("inactive") is True for a in status["accounts"])
    assert all(a.get("ok") is not False for a in status["accounts"])
    assert "查询失败" not in status["message"]


def test_one_inactive_account_is_not_counted_as_failure(monkeypatch):
    def detail(req):
        if _session_of(req.get_header("Cookie")) == "sid-a":
            return FakeResponse({"code": 2, "message": "campaign not found"})
        return FakeResponse(_detail_payload(checked=True))

    _patch_urlopen(monkeypatch, [("/alice/ug/campaign/v3/detail/", detail)])
    client = FakeClient(_cdp_cookies())
    status = http_checkin.fetch_status(client)
    assert status["checked_in"] is True
    assert "查询失败" not in status["message"]
    by_uid = {a["id"]: a for a in status["accounts"]}
    assert by_uid["111"].get("inactive") is True
    assert by_uid["222"]["checked_in"] is True


def test_with_http_reason_appends_http_message():
    from buddy_proxy.doubao.provider import DoubaoProvider

    assert DoubaoProvider._with_http_reason("豆包签到领取失败（上游未确认）", "") == \
        "豆包签到领取失败（上游未确认）"
    assert "确认中" in DoubaoProvider._with_http_reason(
        "豆包签到领取失败（上游未确认）", "#1 领取结果确认中")
    assert DoubaoProvider._with_http_reason("已含 #1 领取结果确认中", "#1 领取结果确认中") == \
        "已含 #1 领取结果确认中"
