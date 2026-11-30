"""豆包订阅额度解析与 provider 展示契约。"""
from __future__ import annotations

from buddy_proxy.doubao import quota as doubao_quota
from buddy_proxy.doubao.provider import DoubaoProvider


def _payload() -> dict:
    return {
        "code": 0,
        "data": {
            "current_subscription": {
                "display": {"short_name": "加强套餐"},
                "end_time": 1797656281566,
            },
            # blance 是上游原字段名，不是测试里的笔误。
            "quota_blance_usage": [
                {"category": 1, "title": "套餐", "used_percent": 2},
            ],
            "window_limit_section": {
                "window_limit_groups": [{
                    "feature_group": "monthly_quota",
                    "window_limits": [{
                        "end_time": 1797656281566, "used_percent": 2,
                    }],
                }],
            },
        },
    }


def test_parse_monthly_percentage_and_reset() -> None:
    result = doubao_quota.parse_quota(_payload())

    assert result is not None
    assert result["level"] == "加强套餐"
    assert result["items"] == [{
        "label": "加强套餐月度额度",
        "used": 2,
        "total": 100,
        "remaining": 98,
        "percent": 2,
        "unit": "percent",
        "note": "上游仅提供月度已用百分比，未提供绝对积分数量",
        "reset_ts": 1797656281.566,
        "reset_note": "月度额度回满",
    }]


def test_parse_keeps_zero_usage_instead_of_treating_it_as_missing() -> None:
    payload = _payload()
    payload["data"]["quota_blance_usage"][0]["used_percent"] = 0

    result = doubao_quota.parse_quota(payload)

    assert result is not None
    assert result["items"][0]["used"] == 0
    assert result["items"][0]["remaining"] == 100


def test_parse_rejects_unknown_usage() -> None:
    payload = _payload()
    payload["data"]["quota_blance_usage"] = [{"title": "套餐"}]

    assert doubao_quota.parse_quota(payload) is None


def test_provider_quota_is_passive_and_returns_items(monkeypatch) -> None:
    expected = doubao_quota.parse_quota(_payload())
    calls: list[bool] = []

    def fake_fetch(client, timeout=20.0):
        return expected

    monkeypatch.setattr(doubao_quota, "fetch_quota", fake_fetch)
    provider = DoubaoProvider.__new__(DoubaoProvider)

    def fake_run(fn, *, allow_launch=True):
        calls.append(allow_launch)
        return fn(object())

    provider._run_checkin = fake_run

    assert provider.quota() == expected
    assert calls == [False]


def test_provider_quota_failure_is_visible_not_unsupported() -> None:
    provider = DoubaoProvider.__new__(DoubaoProvider)
    provider._run_checkin = lambda fn, *, allow_launch=True: None
    provider._checkin_launch_skipped = True
    provider._login_state = None

    result = provider.quota()

    item = result["items"][0]
    assert item["query_failed"] is True
    assert "打开 App" in item["remaining"]
