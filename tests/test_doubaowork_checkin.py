"""豆包工作（doubaowork）纯 HTTP 签到单测：不打网、不起 App。"""
from __future__ import annotations

import json
import urllib.error

import pytest

from buddy_proxy.doubaowork import checkin as dw_checkin
from buddy_proxy.doubaowork import credentials


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("BUDDY_PROXY_STATE_DIR", str(tmp_path))
    yield


def _seed(uid: str, sid: str, *, nickname: str = "", **kw) -> credentials.Account:
    acc = credentials.Account(
        uid=uid, sessionid=sid, sessionid_ss=sid,
        device_id="1234567890123456", expires_at=1e12,
        imported_at=len(credentials.list_accounts()) + 1.0,
        nickname=nickname, **kw,
    )
    credentials.save_account(acc)
    return acc


def _detail_payload(*, checked=False, claimable=True, amount=200, days=0):
    return {"code": 0, "data": {
        "campaign_code": "pc_incentive_task_mvp_v3",
        "tasks": [
            {"campaign_code": "daily_signin",
             "campaign_group_code": "pc_incentive_task_mvp_v3",
             "task_kind": "daily_signin", "task_status": 3 if checked else 1,
             "reward_mode": 2,
             "daily_checkin": {
                 "checked_in_today": checked, "continuous_days": days,
                 "total_days": 31, "last_checkin_date": "2026-12-28",
                 "reward": {"reward_amount": amount, "reward_type": "quota_grant"},
             }},
        ],
    }}


def _not_claimable_payload():
    """未签但 task_status 不在 1/2/4：可解析、但今日不可领（不该触发领取）。"""
    p = _detail_payload(checked=False, claimable=False)
    p["data"]["tasks"][0]["task_status"] = 5
    return p


def _claim_ok():
    return {"code": 0, "data": {"task_status": 3}}


def _claim_biz(code, msg):
    return {"code": 0, "data": {"biz_error": {"code": code, "message": msg,
                                              "toast_status": "warning"},
                                "task_status": 0}}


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


def _patch_post(monkeypatch, table):
    """``table``：``[(path_substr, response_or_callable_or_exception)]``。

    返回 ``calls``：每次请求的 ``(path, body_dict, cookie_header)``。
    """
    calls = []

    def fake_post(path, body, cookie_header, timeout=20.0):
        calls.append({"path": path, "body": body, "cookie": cookie_header,
                      "timeout": timeout})
        for needle, resp in table:
            if needle in path:
                if callable(resp):
                    resp = resp(calls[-1])
                if isinstance(resp, Exception):
                    raise resp
                return dw_checkin.upstream.HttpResult(
                    status=200, data=resp)
        raise AssertionError(f"unexpected path {path}")

    monkeypatch.setattr(dw_checkin.upstream, "_post", fake_post)
    return calls


# ---- 全部已签 ------------------------------------------------------------


def test_all_accounts_checked_in(monkeypatch):
    _seed("uid-1", "sid-1", nickname="甲")
    _seed("uid-2", "sid-2", nickname="乙")
    calls = _patch_post(monkeypatch, [
        ("/alice/ug/campaign/v3/detail/", _detail_payload(checked=True, claimable=False)),
    ])
    status = dw_checkin.fetch_status()
    assert status is not None
    assert status["checked_in"] is True
    assert status["claimable"] is False
    assert [a["name"] for a in status["accounts"]] == ["甲", "乙"]
    assert all(a["checked_in"] and a["claimable"] is False for a in status["accounts"])
    assert all(a["ok"] is True for a in status["accounts"])
    # 纯查询：只打 detail，不走领取接口。
    assert all("/detail/" in c["path"] for c in calls)
    # 账号 cookie 来自各自 acc.cookie_header()
    assert any("sessionid=sid-1" in c["cookie"] for c in calls)
    assert any("sessionid=sid-2" in c["cookie"] for c in calls)


def test_single_account_reports_claimable_without_claiming(monkeypatch):
    _seed("uid-1", "sid-1")
    calls = _patch_post(monkeypatch, [
        ("/alice/ug/campaign/v3/detail/", _detail_payload(checked=False, claimable=True)),
    ])
    status = dw_checkin.fetch_status()
    assert status["claimable"] is True and status["checked_in"] is False
    assert status["accounts"][0]["claimable"] is True
    assert status["accounts"][0]["daily_credit"] == 200
    assert all("/detail/" in c["path"] for c in calls)


# ---- 部分未签：领取成功并复查确认 ----------------------------------------


def test_claim_success_verified_by_second_detail(monkeypatch):
    _seed("uid-1", "sid-1", nickname="甲")
    _seed("uid-2", "sid-2", nickname="乙")
    detail_calls = {"n": 0}

    def detail_resp(call):
        # 1 号始终已签；2 号：首次查询可领，领取后复查变已签。
        if "sid-1" in call["cookie"]:
            return _detail_payload(checked=True, claimable=False)
        detail_calls["n"] += 1
        if detail_calls["n"] == 1:
            return _detail_payload(checked=False, claimable=True)
        return _detail_payload(checked=True, claimable=False)

    calls = _patch_post(monkeypatch, [
        ("/v3/detail/", detail_resp),
        ("/item/reward/claim/", _claim_ok()),
    ])
    status = dw_checkin.claim(poll_seconds=0)
    assert status is not None
    assert status.get("error") is not True
    assert status["message"] == "签到成功（1 个账号）"
    assert status["extra_credits"] == 200
    assert status["checked_in"] is True
    by_uid = {a["id"]: a for a in status["accounts"]}
    assert by_uid["uid-1"]["checked_in"] is True
    assert by_uid["uid-2"]["checked_in"] is True
    # 领取接口只被调了一次（只对未签的 2 号）
    claim_calls = [c for c in calls if "/item/reward/claim/" in c["path"]]
    assert len(claim_calls) == 1
    assert "sessionid=sid-2" in claim_calls[0]["cookie"]
    # 领取后至少复查了一次 detail
    assert len([c for c in calls if "/v3/detail/" in c["path"]]) >= 3


def test_claim_already_checked_in_skips_claim(monkeypatch):
    _seed("uid-1", "sid-1")
    calls = _patch_post(monkeypatch, [
        ("/v3/detail/", _detail_payload(checked=True, claimable=False)),
    ])
    status = dw_checkin.claim(poll_seconds=0)
    assert status["message"] == "今日已签到（上游记录）"
    assert [c for c in calls if "/claim/" in c["path"]] == []


def test_claim_not_eligible_does_not_call_claim(monkeypatch):
    _seed("uid-1", "sid-1")
    calls = _patch_post(monkeypatch, [
        ("/v3/detail/", _not_claimable_payload()),
    ])
    status = dw_checkin.claim(poll_seconds=0)
    assert status["error"] is True
    assert status["accounts"][0]["ok"] is True
    assert status["accounts"][0]["claimable"] is False
    assert [c for c in calls if "/claim/" in c["path"]] == []


def test_claim_unconfirmed_is_not_reported_as_success(monkeypatch):
    _seed("uid-1", "sid-1")
    _patch_post(monkeypatch, [
        ("/v3/detail/", _detail_payload(checked=False, claimable=True)),
        ("/item/reward/claim/", _claim_ok()),
    ])
    status = dw_checkin.claim(poll_seconds=0)
    # 复查 detail 永远没翻 true → 不当成功
    assert status["error"] is True
    assert status["accounts"][0]["checked_in"] is False
    assert status["accounts"][0]["ok"] is False


def test_claim_pending_biz_error_keeps_reason(monkeypatch):
    _seed("uid-1", "sid-1")
    _patch_post(monkeypatch, [
        ("/v3/detail/", _detail_payload(checked=False, claimable=True)),
        ("/item/reward/claim/", _claim_biz(3, "领取结果确认中，请稍后重试")),
    ])
    status = dw_checkin.claim(poll_seconds=0)
    assert status["error"] is True
    acct = status["accounts"][0]
    assert "确认中" in (acct.get("message") or "")
    assert acct["ok"] is False


# ---- 710012001 登录失效 ---------------------------------------------------


def test_login_required_marks_account_and_keeps_others_ok(monkeypatch):
    _seed("uid-1", "sid-1", nickname="甲")
    _seed("uid-2", "sid-2", nickname="乙")

    def detail_resp(call):
        if "sid-1" in call["cookie"]:
            return {"code": 710012001, "msg": "登录已失效"}
        return _detail_payload(checked=True, claimable=False)

    _patch_post(monkeypatch, [("/v3/detail/", detail_resp)])
    status = dw_checkin.fetch_status()
    by_uid = {a["id"]: a for a in status["accounts"]}
    assert by_uid["uid-1"]["ok"] is False
    assert by_uid["uid-1"]["login_required"] is True
    assert "登录态失效" in by_uid["uid-1"]["error"]
    assert by_uid["uid-2"]["checked_in"] is True and by_uid["uid-2"]["ok"] is True
    # 账号池里被标 login_required（对话 failover 共用这份标记）
    reloaded = credentials.load_account("uid-1")
    assert reloaded is not None
    assert reloaded.disabled is True
    assert reloaded.disabled_reason == "login_required"
    # 另一个号不受影响
    assert credentials.load_account("uid-2").disabled is False


def test_login_required_during_claim_marks_account(monkeypatch):
    _seed("uid-1", "sid-1")

    def detail_resp(call):
        if call["path"].endswith("/v3/detail/") and "claim" not in call["path"]:
            return _detail_payload(checked=False, claimable=True)
        return _detail_payload(checked=False, claimable=True)

    def claim_resp(call):
        return {"code": 710012001, "msg": "登录已失效"}

    _patch_post(monkeypatch, [
        ("/v3/detail/", detail_resp),
        ("/item/reward/claim/", claim_resp),
    ])
    status = dw_checkin.claim(poll_seconds=0)
    acct = status["accounts"][0]
    assert acct["login_required"] is True
    assert acct["ok"] is False
    assert "登录态失效" in acct["error"]
    assert credentials.load_account("uid-1").disabled is True


def test_mark_ok_restores_account_on_successful_checkin(monkeypatch):
    _seed("uid-1", "sid-1")
    credentials.mark_disabled("uid-1", "login_required")
    assert credentials.load_account("uid-1").disabled is True
    _patch_post(monkeypatch, [
        ("/v3/detail/", _detail_payload(checked=True, claimable=False)),
    ])
    dw_checkin.fetch_status()
    reloaded = credentials.load_account("uid-1")
    assert reloaded.disabled is False
    assert reloaded.disabled_reason == ""


# ---- 接口异常 ------------------------------------------------------------


def test_network_error_is_per_account_failure_not_exception(monkeypatch):
    _seed("uid-1", "sid-1")
    _patch_post(monkeypatch, [
        ("/v3/detail/", urllib.error.URLError("boom")),
    ])
    status = dw_checkin.fetch_status()
    assert isinstance(status, dict)
    acct = status["accounts"][0]
    assert acct["ok"] is False
    assert acct["error"]
    # 整卡不是「查询失败」顶掉：至少有一个号被如实标出来，且没抛异常
    assert status["accounts"]


def test_all_accounts_error_still_returns_dict(monkeypatch):
    _seed("uid-1", "sid-1")
    _seed("uid-2", "sid-2")
    _patch_post(monkeypatch, [
        ("/v3/detail/", ValueError("not json")),
    ])
    status = dw_checkin.fetch_status()
    assert isinstance(status, dict)
    assert len(status["accounts"]) == 2
    assert all(a["ok"] is False for a in status["accounts"])
    assert "查询失败" in status["message"]


def test_no_accounts_returns_query_failed_not_exception():
    status = dw_checkin.fetch_status()
    assert status["query_failed"] is True
    assert status["accounts"] == []


def test_http_500_is_reported_per_account(monkeypatch):
    _seed("uid-1", "sid-1")
    monkeypatch.setattr(
        dw_checkin.upstream, "_post",
        lambda path, body, cookie, timeout=20.0: dw_checkin.upstream.HttpResult(
            status=500, error="http 500"))
    status = dw_checkin.fetch_status()
    acct = status["accounts"][0]
    assert acct["ok"] is False
    assert "http 500" in acct["error"]


def test_inactive_campaign_is_not_counted_as_failure(monkeypatch):
    _seed("uid-1", "sid-1")
    _patch_post(monkeypatch, [
        ("/v3/detail/", {"code": 2, "msg": "campaign not found"}),
    ])
    status = dw_checkin.fetch_status()
    acct = status["accounts"][0]
    assert acct.get("inactive") is True
    assert acct["ok"] is True
    assert "查询失败" not in status["message"]


# ---- provider 接线 -------------------------------------------------------


def test_provider_supports_checkin_and_forwards(monkeypatch):
    from buddy_proxy.doubaowork.provider import DoubaoWorkProvider

    p = DoubaoWorkProvider()
    assert p.supports_checkin is True
    monkeypatch.setattr(dw_checkin, "fetch_status",
                        lambda *a, **kw: {"checked_in": True, "claimable": False,
                                          "accounts": []})
    monkeypatch.setattr(dw_checkin, "claim",
                        lambda *a, **kw: {"checked_in": True, "claimable": False,
                                          "accounts": [], "message": "ok"})
    assert p.checkin_status()["checked_in"] is True
    assert p.checkin_claim()["message"] == "ok"


def test_provider_checkin_status_never_raises(monkeypatch):
    from buddy_proxy.doubaowork.provider import DoubaoWorkProvider

    p = DoubaoWorkProvider()

    def boom(*a, **kw):
        raise RuntimeError("upstream exploded")

    monkeypatch.setattr(dw_checkin, "fetch_status", boom)
    status = p.checkin_status()
    assert status["query_failed"] is True
    monkeypatch.setattr(dw_checkin, "claim", boom)
    claim = p.checkin_claim()
    assert "失败" in claim["message"]
