"""MiniMax Code 签到的接口化测试 —— 全离线，``_request`` 换成假函数。

锁定的契约（2026-12-14 从桌面端 ``app.asar`` 读出并实测）：

1. **签到走接口，不操作界面**：旧实现用 ``osascript`` 点 macOS 辅助功能；
   现在与模型请求共用同一个 ``mmoat_`` Bearer token 调
   ``/minimax-cloud/api/v1/signin/*``。这里不依赖 osascript / 辅助功能权限。
2. **``claim_result`` 1/2 都是成功**：2 表示「今日已领」，是上游给的幂等回执，
   不能当失败（用户重复点按钮很常见）。
3. **``timezone_id`` 用 IANA 名**：传秒数偏移上游回 400
   ``1406010011 invalid timezone_id``。
4. **``credit/details`` 是平铺的**：业务字段直接挂顶层、没有 ``data`` 包一层；
   免费积分是 ``credit_type=2``，只汇总还有剩余的。
5. **没登录时不凭空报「已签到」**：``status()`` 返回 None、``claim()`` 抛可操作
   的错误，不让管理页显示一个假状态。
"""

import subprocess
from pathlib import Path

import pytest

from buddy_proxy.providers import minimax_checkin as checkin
from buddy_proxy.providers import minimax_code_oauth as oauth
from buddy_proxy.providers import minimax_plan as plan


@pytest.fixture(autouse=True)
def _isolate_state(tmp_path, monkeypatch):
    monkeypatch.setenv("BUDDY_PROXY_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("MINIMAX_CODE_SIGNIN_TIMEZONE", raising=False)


@pytest.fixture
def logged_in():
    oauth.save_credentials({
        "flavor": "mcode", "access_token": "tok", "refresh_token": "ref",
        "expires_at": 4e9,
    })


def _panel(*, today_status: int, today_points: int = 400,
           today_day: int = 2, days: list | None = None) -> dict:
    """``signin/status`` 的 ``data``：默认前两天已签、今天是第 2 天。"""
    if days is None:
        days = [
            {"day_no": i, "points": 400, "status": 3, "is_today": False}
            for i in range(1, today_day)
        ]
        days.append({"day_no": today_day, "points": today_points,
                     "status": today_status, "is_today": True})
    return {"scene": "default", "days": days}


def _fake_request(replies: dict):
    """按 path 分发假 ``_request``；记录每次调用，断言 url / 方法用。"""
    calls: list[dict] = []

    def fake(path, *, method="GET", flat=False):
        calls.append({"path": path, "method": method, "flat": flat})
        reply = replies[path]
        if isinstance(reply, Exception):
            raise reply
        return reply

    fake.calls = calls
    return fake


# ---------------------------------------------------------------------------
# enabled / 未登录
# ---------------------------------------------------------------------------

def test_enabled_follows_oauth_login(logged_in):
    assert checkin.enabled() is True


def test_not_logged_in_is_not_supported(monkeypatch):
    """没凭据时 status() 给 None（= 不支持），claim() 指向登录命令。"""
    assert checkin.enabled() is False
    assert checkin.status() is None
    assert checkin.free_credits() is None
    with pytest.raises(RuntimeError, match="buddy login minimax-code"):
        checkin.claim()


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------

def test_status_claimable_today(logged_in, monkeypatch):
    fake = _fake_request({
        checkin._SIGNIN_STATUS: _panel(today_status=2, today_points=400),
    })
    monkeypatch.setattr(checkin, "_request", fake)
    st = checkin.status()
    assert st["claimable"] is True and st["checked_in"] is False
    assert st["daily_points"] == 400
    assert st["streak"] == 1, "今天还没签，连续天数只算前面已签的那天"
    assert "可签到" in st["message"] and "+400" in st["message"]
    assert fake.calls == [{"path": checkin._SIGNIN_STATUS,
                           "method": "GET", "flat": False}]


def test_status_checked_in(logged_in, monkeypatch):
    monkeypatch.setattr(checkin, "_request",
                        _fake_request({checkin._SIGNIN_STATUS: _panel(today_status=3)}))
    st = checkin.status()
    assert st["checked_in"] is True and st["claimable"] is False
    assert st["streak"] == 2, "今天已签，连续天数要把它算进去"
    assert "今日已签到" in st["message"]


def test_status_not_yet_open_is_neither(logged_in, monkeypatch):
    """status=1（未到该天）不能报成「可签」——面板会显示按钮去点，点了失败。"""
    monkeypatch.setattr(checkin, "_request",
                        _fake_request({checkin._SIGNIN_STATUS: _panel(today_status=1)}))
    st = checkin.status()
    assert st["checked_in"] is False and st["claimable"] is False


def test_status_query_failure_is_explicit(logged_in, monkeypatch):
    """上游挂了要说「查询失败」，不能默默报成「未签到」诱导自动签到去撞墙。"""
    monkeypatch.setattr(checkin, "_request", _fake_request({
        checkin._SIGNIN_STATUS: checkin._SigninError("HTTP 502"),
    }))
    st = checkin.status()
    assert st["query_failed"] is True
    assert "失败" in st["message"]


# ---------------------------------------------------------------------------
# claim
# ---------------------------------------------------------------------------

def test_claim_first_time(logged_in, monkeypatch):
    fake = _fake_request({checkin._SIGNIN_CLAIM: {
        "day_no": 2, "points": 400, "expire_at_ms": 4e12,
        "claim_id": "c1", "claim_result": 1, "panel": _panel(today_status=3),
    }})
    monkeypatch.setattr(checkin, "_request", fake)
    out = checkin.claim()
    assert out["ok"] is True and out["already"] is False
    assert out["credits"] == 400 and out["daily_credit"] == 400
    assert out["streak"] == 2
    assert fake.calls[0]["method"] == "POST", "领取必须 POST"


def test_claim_already_claimed_is_idempotent_success(logged_in, monkeypatch):
    """``claim_result=2`` = 今日已领：是成功，文案用「已签到」，不是失败。"""
    monkeypatch.setattr(checkin, "_request", _fake_request({
        checkin._SIGNIN_CLAIM: {"day_no": 2, "points": 400, "claim_result": 2,
                                "panel": _panel(today_status=3)},
    }))
    out = checkin.claim()
    assert out["ok"] is True and out["already"] is True
    assert "今日已签到" in out["message"]


def test_claim_unknown_result_raises(logged_in, monkeypatch):
    monkeypatch.setattr(checkin, "_request", _fake_request({
        checkin._SIGNIN_CLAIM: {"day_no": 2, "claim_result": 9},
    }))
    with pytest.raises(RuntimeError, match="claim_result=9"):
        checkin.claim()


def test_claim_network_error_wraps_into_actionable_error(logged_in, monkeypatch):
    monkeypatch.setattr(checkin, "_request", _fake_request({
        checkin._SIGNIN_CLAIM: checkin._SigninError("timed out"),
    }))
    with pytest.raises(RuntimeError, match="签到失败"):
        checkin.claim()


# ---------------------------------------------------------------------------
# timezone / 请求形状
# ---------------------------------------------------------------------------

def test_timezone_defaults_to_iana_shanghai(monkeypatch):
    assert checkin.timezone_id() == "Asia/Shanghai"
    monkeypatch.setenv("MINIMAX_CODE_SIGNIN_TIMEZONE", "America/New_York")
    assert checkin.timezone_id() == "America/New_York"


def test_request_sends_bearer_and_iana_timezone(logged_in, monkeypatch):
    """真打 ``_request`` 的网络层：只换掉 urlopen，确认 URL/头形状。

    传秒数偏移（28800）上游会 400 ``1406010011 invalid timezone_id``，
    所以 URL 里必须是 IANA 名。
    """
    seen: dict = {}

    class _Resp:
        def __init__(self, payload):
            self._payload = payload

        def read(self):
            import json
            return json.dumps(self._payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=0):
        seen["url"] = req.full_url
        seen["headers"] = {k.lower(): v for k, v in req.header_items()}
        seen["method"] = req.get_method()
        return _Resp({"data": _panel(today_status=2), "base_resp": {"status_code": 0}})

    monkeypatch.setattr(checkin.urllib.request, "urlopen", fake_urlopen)
    checkin.status()
    assert seen["headers"]["authorization"] == "Bearer tok"
    assert "timezone_id=Asia%2FShanghai" in seen["url"]
    assert seen["url"].startswith(checkin._SIGNIN_DOMAIN + checkin._SIGNIN_STATUS)
    assert seen["method"] == "GET"


def test_request_raises_on_nonzero_base_resp(logged_in, monkeypatch):
    class _Resp:
        def read(self):
            return b'{"data": {}, "base_resp": {"status_code": 1004, "status_msg": "login fail"}}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(checkin.urllib.request, "urlopen",
                        lambda req, timeout=0: _Resp())
    with pytest.raises(checkin._SigninError, match="1004"):
        checkin._request(checkin._SIGNIN_STATUS)


# ---------------------------------------------------------------------------
# 免费积分（额度视图）
# ---------------------------------------------------------------------------

def test_free_credits_sums_only_type2_with_balance(logged_in, monkeypatch):
    """明细是平铺的（无 ``data``），只看 ``credit_type=2``。

    「合计 / 笔数」报历史发放（含已用完那笔），「剩余」只累计还有余额的：
    用完一笔就从笔数里消失会让「X 笔合计」越签越少。
    """
    fake = _fake_request({checkin._CREDIT_DETAILS: {
        "details": [
            {"credit_type": 2, "granted_amount": 400, "remaining_amount": 399.61},
            {"credit_type": 2, "granted_amount": 400, "remaining_amount": 400},
            {"credit_type": 1, "granted_amount": 9999, "remaining_amount": 9999},
            {"credit_type": 2, "granted_amount": 400, "remaining_amount": 0},
        ],
        "total_count": 4,
    }})
    monkeypatch.setattr(checkin, "_request", fake)
    out = checkin.free_credits()
    assert out == {"remaining": 799.61, "granted": 1200.0, "grants": 3}
    assert fake.calls[0]["flat"] is True, "credit/details 没有 data 包层"


def test_free_credits_none_when_empty_or_failed(logged_in, monkeypatch):
    monkeypatch.setattr(checkin, "_request",
                        _fake_request({checkin._CREDIT_DETAILS: {"details": []}}))
    assert checkin.free_credits() is None
    monkeypatch.setattr(checkin, "_request", _fake_request({
        checkin._CREDIT_DETAILS: checkin._SigninError("HTTP 503"),
    }))
    assert checkin.free_credits() is None, "拿不到就返回 None，不编数"


# ---------------------------------------------------------------------------
# provider 接线 / 前端闲时提示
# ---------------------------------------------------------------------------

def test_only_code_supports_api_checkin(logged_in, monkeypatch):
    from buddy_proxy.providers.minimax import MiniMaxProvider
    from buddy_proxy.providers.minimax_code import MiniMaxCodeProvider

    code = MiniMaxCodeProvider()
    monkeypatch.setattr(checkin, "enabled", lambda: False)
    assert not code.supports_checkin and code.checkin_status() is None
    monkeypatch.setattr(checkin, "enabled", lambda: True)
    assert code.supports_checkin and not getattr(MiniMaxProvider(), "supports_checkin", False)
    monkeypatch.setattr(checkin, "claim", lambda: {"checked_in": True})
    assert code.checkin_claim()["checked_in"]


def test_quota_item_comes_from_free_credits(logged_in, monkeypatch):
    monkeypatch.setattr(plan, "remains", lambda: None)
    monkeypatch.setattr(checkin, "free_credits",
                        lambda: {"remaining": 799.61, "granted": 800.0, "grants": 2})
    from buddy_proxy.providers.minimax_code import MiniMaxCodeProvider

    items = MiniMaxCodeProvider().quota()["items"]
    assert len(items) == 1
    it = items[0]
    assert it["unit"] == "credits" and it["total"] == 800.0
    assert it["remaining"] == 799.61 and it["used"] == 0.39
    assert "2 笔" in it["note"]
    assert "M4 只扣付费积分" in it["note"], "免费积分不能用于 M4，额度卡要说清楚"


def test_quota_is_none_without_free_credits(logged_in, monkeypatch):
    monkeypatch.setattr(plan, "remains", lambda: None)
    monkeypatch.setattr(checkin, "free_credits", lambda: None)
    from buddy_proxy.providers.minimax_code import MiniMaxCodeProvider

    assert MiniMaxCodeProvider().quota() is None


# ---------------------------------------------------------------------------
# M-plan（Token Plan）用量
# ---------------------------------------------------------------------------

def _plan_payload(**row) -> dict:
    base = {
        "model_name": "general",
        "end_time": 1797780372000,
        "weekly_end_time": 1798301179000,
        "current_interval_used_percent": "21%",
        "current_interval_total_percent": "100%",
        "current_interval_status": 1,
        "current_weekly_used_percent": "0%",
        "current_weekly_total_percent": "100%",
        "current_weekly_status": 3,
    }
    base.update(row)
    return {"model_remains": [base], "base_resp": {"status_code": 0}}


def test_plan_parse_two_percent_windows(logged_in):
    out = plan.parse_remains(_plan_payload())
    items = out["items"]
    assert [it["label"] for it in items] == ["M-plan 5 小时窗口", "M-plan 周窗口（不限量）"]
    five, week = items
    # percent 是**已用**：上游给 "21%"，卡片上剩 79%、已用 21%。
    assert five["unit"] == "percent" and five["percent"] == 21.0
    assert five["used"] is None and five["total"] is None and five["remaining"] is None
    assert five["reset_ts"] == 1797780372
    assert five["expire_ts"] is None, "窗口周期重置不是权益到期"
    assert week["percent"] == 0.0 and week["reset_ts"] == 1798301179


def test_plan_parse_unlimited_window_without_percent_fields(logged_in):
    """status=3（不限量）时上游可能整段不给百分比字段，不能因此把窗口丢掉。"""
    payload = {"model_remains": [{
        "model_name": "general",
        "current_interval_status": 3,
        "current_weekly_status": 3,
    }]}
    items = plan.parse_remains(payload)["items"]
    assert [it["percent"] for it in items] == [0.0, 0.0]
    assert all("不限量" in it["label"] for it in items)


def test_plan_parse_falls_back_to_remaining_percent_shape(logged_in):
    """旧形状只给 remaining_percent 数字：同样翻成已用，不能因为换字段就丢窗口。"""
    payload = {"model_remains": [{
        "model_name": "general",
        "current_interval_remaining_percent": 100,
        "current_weekly_remaining_percent": 78,
        "end_time": 1797780372076,
        "weekly_end_time": 1798301179043,
    }], "base_resp": {"status_code": 0}}
    items = plan.parse_remains(payload)["items"]
    assert [it["percent"] for it in items] == [0.0, 22.0]


def test_plan_parse_legacy_shape_normalizes_by_total_percent(logged_in):
    """旧形状带倍率包（total=200）时也按比例归一，不能直接 100-remaining。"""
    payload = {"model_remains": [{
        "model_name": "general",
        "current_interval_remaining_percent": 150,
        "current_interval_total_percent": 200,
        "current_weekly_remaining_percent": 100,
        "current_weekly_total_percent": 200,
    }]}
    items = plan.parse_remains(payload)["items"]
    assert [it["percent"] for it in items] == [25.0, 50.0]


def test_plan_parse_skips_video_rows(logged_in):
    payload = {"model_remains": [
        {"model_name": "video-01", "current_interval_total_count": 5,
         "current_interval_used_percent": "50%", "current_interval_total_percent": "100%"},
        {"model_name": "general", "current_interval_used_percent": "10%",
         "current_interval_total_percent": "100%",
         "current_weekly_used_percent": "20%", "current_weekly_total_percent": "100%"},
    ]}
    items = plan.parse_remains(payload)["items"]
    assert [it["percent"] for it in items] == [10.0, 20.0], "general 优先，不拿视频行"


def test_plan_parse_returns_none_when_no_windows(logged_in):
    assert plan.parse_remains({"model_remains": []}) is None
    assert plan.parse_remains({"model_remains": [{"model_name": "general"}]}) is None


def test_plan_query_failure_returns_none(logged_in, monkeypatch):
    def boom(path):
        raise plan._PlanError("HTTP 502")
    monkeypatch.setattr(plan, "_request", boom)
    assert plan.remains() is None


def test_plan_query_survives_unexpected_read_error(logged_in, monkeypatch):
    """读响应体时的意外异常（如 IncompleteRead）也不能把 quota() 整块炸掉。"""
    import http.client

    class _BadResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            raise http.client.IncompleteRead(b"")

    monkeypatch.setattr(plan.urllib.request, "urlopen",
                        lambda *a, **k: _BadResp())
    assert plan.remains() is None


def test_quota_merges_plan_before_free_credits(logged_in, monkeypatch):
    monkeypatch.setattr(plan, "remains", lambda: plan.parse_remains(_plan_payload()))
    monkeypatch.setattr(checkin, "free_credits",
                        lambda: {"remaining": 799.61, "granted": 800.0, "grants": 2})
    from buddy_proxy.providers.minimax_code import MiniMaxCodeProvider

    items = MiniMaxCodeProvider().quota()["items"]
    assert [it["label"] for it in items] == [
        "M-plan 5 小时窗口", "M-plan 周窗口（不限量）", "免费积分（签到奖励）"]
    assert items[0]["unit"] == "percent" and items[2]["unit"] == "credits"


def test_quota_survives_one_source_failing(logged_in, monkeypatch):
    """M-plan 挂了免费积分照常显示；M-plan 好了免费积分挂了也能单独出卡。"""
    from buddy_proxy.providers.minimax_code import MiniMaxCodeProvider

    monkeypatch.setattr(plan, "remains", lambda: None)
    monkeypatch.setattr(checkin, "free_credits",
                        lambda: {"remaining": 1.0, "granted": 2.0, "grants": 1})
    assert len(MiniMaxCodeProvider().quota()["items"]) == 1

    monkeypatch.setattr(plan, "remains", lambda: plan.parse_remains(_plan_payload()))
    monkeypatch.setattr(checkin, "free_credits", lambda: None)
    items = MiniMaxCodeProvider().quota()["items"]
    assert [it["label"] for it in items] == ["M-plan 5 小时窗口", "M-plan 周窗口（不限量）"]


def test_plan_request_sends_bearer_and_uses_cn_console(logged_in, monkeypatch):
    seen: dict = {}

    class _Resp:
        def read(self):
            import json
            return json.dumps(_plan_payload()).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=0):
        seen["url"] = req.full_url
        seen["headers"] = {k.lower(): v for k, v in req.header_items()}
        return _Resp()

    monkeypatch.setattr(plan.urllib.request, "urlopen", fake_urlopen)
    out = plan.remains()
    assert out and len(out["items"]) == 2
    assert seen["url"] == "https://www.minimaxi.com/backend/account/token_plan/remains_percent"
    assert seen["headers"]["authorization"] == "Bearer tok"


def test_plan_console_base_follows_account_region():
    assert plan.console_base({"account_base": "https://account.minimax.cn"}) == "https://www.minimaxi.com"
    assert plan.console_base({"account_base": "https://account.minimax.io"}) == "https://platform.minimax.io"


def test_checkin_does_not_shell_out():
    """回归锁：签到模块的**代码**里不能再出现界面自动化（docstring 里的历史说明除外）。"""
    src = Path(checkin.__file__).read_text(encoding="utf-8")
    assert "subprocess" not in src, "签到不该再起子进程"
    # 去掉整个模块 docstring 再看代码正文（历史说明里会提到旧做法）。
    code = src.split('"""', 2)[2] if src.startswith('"""') else src
    assert "osascript" not in code and "AXPress" not in code


@pytest.mark.skipif(not __import__("shutil").which("node"), reason="requires Node")
def test_off_peak_hint_in_frontend():
    """前端闲时提示（北京时间 23:00–09:00）仍在：它和计费口径绑定，别被删。"""
    js = Path("src/buddy_proxy/web/static/benefits_quota.js").read_text()
    offer = js[js.index("function minimaxOffer"):js.index("function quotaItemsHtml")]
    subprocess.run(["node", "-e", offer + """
const assert = require('node:assert/strict');
for (const [time, expected] of [['14:59',false],['15:00',true],['00:59',true],['01:00',false]]) {
  assert.equal(minimaxOffer(Date.parse(`2026-12-13T${time}:00Z`)).includes('当前闲时'), expected);
}
"""], check=True)
