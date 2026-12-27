"""豆包工作积分（逐账号余额 + 扣减追踪）单测。

覆盖：overview 解析、余额历史追加/裁剪/差值计算、metrics 增量 tail、
以及 ``/ui/api/doubaowork/credits`` 两个路由的返回形状。
"""

from __future__ import annotations

import json
import pathlib

import pytest
from fastapi.testclient import TestClient

from buddy_proxy.doubaowork import credits
from buddy_proxy.core.state import app
from buddy_proxy.web.ui import channels


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("BUDDY_PROXY_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(channels, "_ensure_local", lambda request: None)
    yield


_STATIC = pathlib.Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"


def _client():
    return TestClient(app)


# ---------------------------------------------------------------------------
# overview 解析
# ---------------------------------------------------------------------------


def test_parse_overview_reads_total_remaining_and_subscription():
    inner = {
        "quota_balance_overview": {
            "total_remaining_amount": "2,826",
            "top_items": [{"display_name": "活动赠送额度", "total_amount": "200"}],
        },
        "current_subscription": {
            "display": {"product_name": "豆包订阅", "short_name": "加强套餐"},
            "sku_key": "doubao_personal_plus", "status": 3, "end_time": 1800334681566,
        },
        "member_info": {"hasActiveSubscription": True},
        "incentive_quota_section": {
            "window_limit_groups": [{
                "feature_group_name": "活动赠送额度",
                "window_limits": [{"total_amount": "2,850", "used_amount": "24",
                                   "used_percent": 0, "end_time": 1798397400226}],
            }],
        },
    }
    out = credits.parse_overview(inner)
    assert out["remaining"] == 2826.0
    assert out["overview"]["top_items"][0]["display_name"] == "活动赠送额度"
    assert out["subscription"]["short_name"] == "加强套餐"
    assert out["subscription"]["active"] is True
    assert out["window"]["total_amount"] == 2850.0
    assert out["window"]["used_amount"] == 24.0


def test_parse_overview_falls_back_to_entitlements_sum_when_overview_null():
    # 实测：订阅版账号 quota_balance_overview 为 null，但 incentive 逐项可求和。
    inner = {
        "quota_balance_overview": None,
        "incentive_quota_entitlements": [
            {"total_amount": "200", "used_amount": "24"},
            {"total_amount": "200", "used_amount": "0"},
            {"total_amount": "400"},
        ],
    }
    out = credits.parse_overview(inner)
    assert out["remaining"] == 776.0
    assert "overview" not in out


def test_parse_overview_uses_summary_remaining_when_present():
    out = credits.parse_overview({"quota_remaining_amount": "2,826"})
    assert out["remaining"] == 2826.0


def test_parse_overview_unknown_account_has_no_remaining():
    out = credits.parse_overview({"current_subscription": {"display": {"product_name": "个人订阅"}}})
    assert "remaining" not in out


# ---------------------------------------------------------------------------
# 历史：追加 / 裁剪 / 差值归因
# ---------------------------------------------------------------------------


def test_record_credit_appends_and_sets_0600():
    credits.record_credit("uid-a", 2826, ts=100)
    credits.record_credit("uid-a", 2770, ts=200)
    path = credits.history_path()
    assert path.exists()
    assert (path.stat().st_mode & 0o777) == 0o600
    rows = credits.read_history()
    assert [r["remaining"] for r in rows] == [2826.0, 2770.0]
    assert "cookie" not in path.read_text(encoding="utf-8")


def test_history_is_trimmed_to_limit(monkeypatch):
    monkeypatch.setattr(credits, "HISTORY_LIMIT", 3)
    for i in range(6):
        credits.record_credit("uid-a", 100 + i, ts=i)
    rows = credits.read_history()
    assert len(rows) == 3
    assert [r["remaining"] for r in rows] == [103.0, 104.0, 105.0]


def test_compute_deltas_attributes_calls_between_balance_reads():
    history = [
        {"uid": "u1", "ts": 1000, "remaining": 2826},
        {"uid": "u1", "ts": 2000, "remaining": 2770},
    ]
    reqs = [
        {"ts": 1100, "model": "kimi-k3.1-pro"},
        {"ts": 1200, "model": "kimi-k3.1-pro"},
        {"ts": 1500, "model": "glm-5.4"},
        {"ts": 3000, "model": "glm-5.4"},  # 窗口之外，不算
    ]
    deltas = credits.compute_deltas(history, reqs)
    assert len(deltas) == 1
    d = deltas[0]
    assert d["uid"] == "u1"
    assert d["delta"] == -56.0
    assert d["calls"] == 3
    assert d["models"] == {"kimi-k3.1-pro": 2, "glm-5.4": 1}


def test_summarize_gives_avg_per_call_and_last_delta():
    history = [
        {"uid": "u1", "ts": 1000, "remaining": 2826},
        {"uid": "u1", "ts": 2000, "remaining": 2770},
        {"uid": "u1", "ts": 3000, "remaining": 2764},
    ]
    reqs = [{"ts": 1100, "model": "m"}, {"ts": 1200, "model": "m"}, {"ts": 2100, "model": "m"}]
    s = credits.summarize(history, reqs)
    acct = s["accounts"]["u1"]
    assert acct["remaining"] == 2764.0
    assert acct["last_delta"] == -6.0
    assert acct["consumed_since_track"] == 62.0
    assert acct["avg_per_call"] == round(62 / 3, 1)


def test_summarize_positive_delta_is_not_counted_as_consumption():
    history = [
        {"uid": "u1", "ts": 1000, "remaining": 100},
        {"uid": "u1", "ts": 2000, "remaining": 300},
    ]
    s = credits.summarize(history, [])
    assert s["accounts"]["u1"]["last_delta"] == 200.0
    assert s["accounts"]["u1"]["consumed_since_track"] == 0
    assert s["accounts"]["u1"]["avg_per_call"] is None


# ---------------------------------------------------------------------------
# metrics 增量 tail
# ---------------------------------------------------------------------------


def _metrics_line(ts, status=200, provider="doubaowork", model="kimi-k3.1-pro"):
    return json.dumps({"ts": ts, "provider": provider, "model": model, "status": status}) + "\n"


def test_read_metrics_requests_only_counts_doubaowork_200(tmp_path):
    path = tmp_path / "metrics.jsonl"
    path.write_text(
        _metrics_line(1) + _metrics_line(2, status=400) + _metrics_line(3, provider="kimi")
        + _metrics_line(4, model="glm-5.4"),
        encoding="utf-8",
    )
    reqs = credits.read_metrics_requests(path)
    assert [r["ts"] for r in reqs] == [1, 4]


def test_read_metrics_requests_is_incremental(tmp_path):
    path = tmp_path / "metrics.jsonl"
    path.write_text(_metrics_line(1), encoding="utf-8")
    first = credits.read_metrics_requests(path)
    assert [r["ts"] for r in first] == [1]
    # 没有新内容 → 不重复吐
    assert credits.read_metrics_requests(path) == []
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(_metrics_line(2))
    second = credits.read_metrics_requests(path)
    assert [r["ts"] for r in second] == [2]


def test_read_metrics_requests_handles_truncated_file(tmp_path):
    path = tmp_path / "metrics.jsonl"
    path.write_text(_metrics_line(1) + _metrics_line(2), encoding="utf-8")
    credits.read_metrics_requests(path)
    path.write_text(_metrics_line(9), encoding="utf-8")  # 轮转/归档后变短
    assert [r["ts"] for r in credits.read_metrics_requests(path)] == [9]


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------


def test_credits_route_shape(monkeypatch):
    from buddy_proxy.doubaowork import credentials

    credentials.save_account(credentials.Account(
        uid="2553529766254206", sessionid="sid", imported_at=1.0, expires_at=1e12,
    ))
    credits.record_credit("2553529766254206", 2826, ts=1000)
    credits.record_credit("2553529766254206", 2770, ts=2000)

    r = _client().get("/ui/api/doubaowork/credits")
    assert r.status_code == 200
    body = r.json()
    assert body["total_remaining"] == 2770.0
    acct = next(a for a in body["accounts"] if a["uid"] == "2553529766254206")
    assert acct["remaining"] == 2770.0
    assert acct["last_delta"] == -56.0
    assert "sid" not in json.dumps(body)


def test_credits_refresh_route_uses_upstream(monkeypatch):
    from buddy_proxy.doubaowork import credentials

    credentials.save_account(credentials.Account(
        uid="2553529766254206", sessionid="sid", imported_at=1.0, expires_at=1e12,
    ))
    monkeypatch.setattr(credits, "fetch_overview", lambda acc, timeout=20.0: {
        "remaining": 2826.0,
        "subscription": {"short_name": "免费体验", "product_name": "个人订阅"},
    })
    r = _client().post("/ui/api/doubaowork/credits/refresh", json={})
    assert r.status_code == 200
    body = r.json()
    assert body["refreshed"] is True
    acct = next(a for a in body["accounts"] if a["uid"] == "2553529766254206")
    assert acct["remaining"] == 2826.0
    assert acct["subscription"]["short_name"] == "免费体验"
    # 刷新同时落进历史
    assert credits.read_history()[-1]["remaining"] == 2826.0


def test_credits_refresh_marks_login_required_when_overview_fails(monkeypatch):
    from buddy_proxy.doubaowork import credentials

    credentials.save_account(credentials.Account(
        uid="1219773878246163", sessionid="sid", imported_at=1.0, expires_at=1e12,
    ))
    monkeypatch.setattr(credits, "fetch_overview", lambda acc, timeout=20.0: None)
    body = _client().post("/ui/api/doubaowork/credits/refresh", json={}).json()
    acct = next(a for a in body["accounts"] if a["uid"] == "1219773878246163")
    assert acct["status"] == "login_required"
    assert acct["remaining"] is None


def test_frontend_has_credit_panel_contract():
    js = (_STATIC / "benefits_doubaowork.js").read_text(encoding="utf-8")
    assert "/ui/api/doubaowork/credits" in js
    assert "/ui/api/doubaowork/credits/refresh" in js
    assert "刷新积分" in js
    # 积分不再画成独立的「积分余额与扣减」表格：信息并进账号卡片那一行，
    # 刷新入口并进面板标题栏的工具条。
    assert "积分余额与扣减" not in js
    assert "dbwCreditTable" not in js
    assert "dbwRefreshCredits" in js
    assert "onclick=\"dbwRefreshCredits(this)\"" in js
