"""Comate 官方积分通道：网页 Cookie 鉴权、余额/流水解析、日志认领与面板不谎报。

这些断言钉的都是「实现退化就立刻红」的点：

- ``UNAUTHORIZED`` 必须当查不到，不能变成「余额 0」；
- 没有 Cookie 时余额返回 ``None`` 而不是空 dict（调用方据此显示不可查询）；
- 日志认领只在唯一最近且够近时发生，并列候选择不写；
- 面板传空条目时不得被判成「无剩余额度」。
"""

from __future__ import annotations

import json
import pathlib
import time
from types import SimpleNamespace
from unittest import mock

import httpx
from fastapi.testclient import TestClient

from buddy_proxy.comate import billing, credentials
from buddy_proxy.comate.provider import ComateProvider
from buddy_proxy.web.ui import channels
from buddy_proxy.web.ui import queries

_STATIC = pathlib.Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"


def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("BUDDY_COMATE_STATE_DIR", str(tmp_path / "comate"))
    monkeypatch.setenv("BUDDY_PROXY_ADMIN_OPEN", "1")
    monkeypatch.delenv("COMATE_LICENSE", raising=False)
    monkeypatch.delenv("COMATE_WEB_COOKIE", raising=False)
    monkeypatch.setattr(credentials.Path, "home", classmethod(lambda cls: tmp_path))
    billing.reset_cache()
    return tmp_path / "comate"


def _response(payload, status_code=200):
    request = httpx.Request("GET", "https://comate.baidu.com/x")
    return httpx.Response(status_code, json=payload, request=request)


# --- 余额 ------------------------------------------------------------------

def test_balance_without_cookie_is_none_not_zero(monkeypatch, tmp_path):
    """没有网页登录态必须是「未知」；返回 {} 会让面板算出 0，看起来像用光了。"""
    _isolate(monkeypatch, tmp_path)
    assert billing.fetch_balance() is None


def test_unauthorized_payload_is_not_treated_as_zero_balance(monkeypatch, tmp_path):
    """上游未登录时仍回 HTTP 200，只看状态码会把 UNAUTHORIZED 当成余额 0。"""
    _isolate(monkeypatch, tmp_path)
    billing.save_web_cookie("BAIDUID=secret")
    with mock.patch.object(billing.httpx, "Client") as ctor:
        ctor.return_value.__enter__.return_value.get.return_value = _response(
            {"status": "UNAUTHORIZED", "message": "没有授权!", "data": None})
        assert billing.fetch_balance() is None
        args, _kwargs = ctor.return_value.__enter__.return_value.get.call_args
        assert args[0] == "/api/user/agent/balance"
    # 被拒后要退避，避免每 30s 面板刷新都打一次公网。
    assert billing._fail_until.get(billing.BALANCE_PATH, 0) > time.monotonic()


def test_balance_parses_all_credit_pools(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    billing.save_web_cookie("BAIDUID=secret")
    payload = {"status": "OK", "data": {
        "seatPoints": {"totalPoints": 25000, "usedPoints": 1200.5, "availablePoints": 23799.5},
        "giftPoints": {"totalPoints": 5000, "usedPoints": 0, "availablePoints": 5000},
        "seatPointsNextUpdate": "2026-12-08",
    }}
    with mock.patch.object(billing.httpx, "Client") as ctor:
        ctor.return_value.__enter__.return_value.get.return_value = _response(payload)
        out = billing.fetch_balance()
    assert out["pools"]["seatPoints"]["availablePoints"] == 23799.5
    assert out["pools"]["giftPoints"]["totalPoints"] == 5000
    assert "addonPoints" not in out["pools"]
    assert out["next_update"] == "2026-12-08"


def test_balance_rejects_payload_without_any_pool(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    billing.save_web_cookie("BAIDUID=secret")
    with mock.patch.object(billing.httpx, "Client") as ctor:
        ctor.return_value.__enter__.return_value.get.return_value = _response(
            {"status": "OK", "data": {"seatPointsNextUpdate": "2026-12-08"}})
        assert billing.fetch_balance() is None


# --- 逐笔流水 --------------------------------------------------------------

def test_usage_rows_normalized_with_real_credit_field(monkeypatch, tmp_path):
    """``usedCount`` 才是真实扣减积分；字段换名时这里先红。"""
    _isolate(monkeypatch, tmp_path)
    billing.save_web_cookie("BAIDUID=secret")
    payload = {"status": "OK", "data": {"totalElements": 1, "content": [{
        "createTime": "2026-12-03 01:20:30", "type": "ZULU", "mode": "glm-5.4",
        "usedCount": 12.75, "promptTokens": 11649, "completionTokens": 7,
        "cacheReadTokens": 0, "cacheWriteTokens": 0,
    }]}}
    with mock.patch.object(billing.httpx, "Client") as ctor:
        ctor.return_value.__enter__.return_value.get.return_value = _response(payload)
        rows = billing.fetch_usage_records(0, 1, page_size=10)
    assert rows is not None and len(rows) == 1
    row = rows[0]
    assert row["used"] == 12.75
    assert row["model"] == "glm-5.4"
    assert row["prompt_tokens"] == 11649
    assert isinstance(row["ts"], float)


def test_usage_without_cookie_is_none_but_empty_window_is_a_list(monkeypatch, tmp_path):
    """查不到（None）与「这窗口没花钱」（[]）必须分开。"""
    _isolate(monkeypatch, tmp_path)
    assert billing.fetch_usage_records(0, 1) is None
    billing.save_web_cookie("BAIDUID=secret")
    with mock.patch.object(billing.httpx, "Client") as ctor:
        ctor.return_value.__enter__.return_value.get.return_value = _response(
            {"status": "OK", "data": {"totalElements": 0, "content": []}})
        assert billing.fetch_usage_records(0, 1) == []


def test_usage_row_without_used_count_is_skipped(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    billing.save_web_cookie("BAIDUID=secret")
    payload = {"status": "OK", "data": {"totalElements": 2, "content": [
        {"createTime": "2026-12-03 01:20:30", "mode": "a"},
        {"createTime": "2026-12-03 01:21:30", "mode": "b", "usedCount": 3},
    ]}}
    with mock.patch.object(billing.httpx, "Client") as ctor:
        ctor.return_value.__enter__.return_value.get.return_value = _response(payload)
        rows = billing.fetch_usage_records(0, 1)
    assert [r["model"] for r in rows] == ["b"]


# --- 日志认领 --------------------------------------------------------------

def _log_row(ts, **extra):
    return {"ts": ts, "provider": "comate", "credit": None, **extra}


def test_claim_credits_matches_nearest_record_within_tolerance():
    base = 1_790_000_000.0
    rows = [_log_row(base + 0.4)]
    records = [{"ts": base, "used": 8.5}]
    queries._claim_comate_credits(rows, records)
    assert rows[0]["credit"] == 8.5
    assert rows[0]["credit_source"] == "comate_usage_records"


def test_claim_credits_skips_when_too_far():
    base = 1_790_000_000.0
    rows = [_log_row(base + 30)]
    queries._claim_comate_credits(rows, [{"ts": base, "used": 8.5}])
    assert rows[0]["credit"] is None


def test_claim_credits_refuses_ties():
    """两条流水等距时分辨不出是哪一笔，宁可不写也不乱记。"""
    base = 1_790_000_000.0
    rows = [_log_row(base)]
    records = [{"ts": base - 2, "used": 1.0}, {"ts": base + 2, "used": 2.0}]
    queries._claim_comate_credits(rows, records)
    assert rows[0]["credit"] is None


def test_claim_credits_does_not_reuse_one_record_twice():
    base = 1_790_000_000.0
    rows = [_log_row(base), _log_row(base + 0.2)]
    queries._claim_comate_credits(rows, [{"ts": base, "used": 5.0}])
    assert rows[0]["credit"] == 5.0
    assert rows[1]["credit"] is None


def test_claim_credits_ignores_rows_without_second_precision_ts():
    rows = [_log_row(None)]
    queries._claim_comate_credits(rows, [{"ts": 1_790_000_000.0, "used": 5.0}])
    assert rows[0]["credit"] is None


# --- 额度接口 --------------------------------------------------------------

def test_quota_uses_web_balance_when_cookie_present(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("COMATE_LICENSE", "license-secret")
    monkeypatch.setattr(credentials, "available_accounts", lambda: [])
    monkeypatch.setattr(billing, "fetch_balance", lambda: {"pools": {
        "seatPoints": {"totalPoints": 25000.0, "usedPoints": 1000.0, "availablePoints": 24000.0}}})
    result = ComateProvider().quota()
    assert result["items"][0]["remaining"] == 24000.0
    assert result["items"][0]["total"] == 25000.0
    assert "license-secret" not in repr(result)


def test_quota_falls_back_to_daily_cost_and_stays_unknown_on_null(monkeypatch, tmp_path):
    """没有 Cookie、daily_cost 又回 data:null 时，仍然是「查不到」而不是 0。"""
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("COMATE_LICENSE", "license-secret")
    monkeypatch.setattr(credentials, "available_accounts", lambda: [])
    monkeypatch.setattr(billing, "fetch_balance", lambda: None)
    fake_response = mock.Mock(status_code=200)
    fake_response.json.return_value = {"status": "OK", "data": None}
    fake_client = mock.MagicMock()
    fake_client.__enter__.return_value.get.return_value = fake_response
    with mock.patch("buddy_proxy.comate.provider.httpx.Client", return_value=fake_client):
        result = ComateProvider().quota()
    assert result["query_failed"] is True
    assert "items" not in result


# --- 面板与接口 ------------------------------------------------------------

def test_panel_does_not_mark_comate_exhausted_when_quota_unknown():
    """空条目必须走「未知」分支：传 [] 会被判定全部耗尽并自动收起。"""
    source = (_STATIC / "benefits_comate.js").read_text(encoding="utf-8")
    assert "quotaProviderFold(items.length ? items : null, 'comate')" in source
    assert "quotaProviderFold(ready ? items : null, 'comate')" not in source
    # 注释里会解释这个历史 bug，只看真正会渲染出去的字符串字面量。
    code = "\n".join(line for line in source.splitlines()
                     if not line.lstrip().startswith("//"))
    assert "无剩余额度" not in code


def test_web_cookie_endpoint_saves_and_never_echoes_value(monkeypatch, tmp_path):
    isolated = _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(channels, "get_state", lambda: SimpleNamespace(providers={}))
    client = TestClient(channels.app)
    secret = "BAIDUID=abc; STOKEN=def"

    saved = client.post("/ui/api/comate/web-cookie", json={"cookie": secret})
    assert saved.status_code == 200, saved.text
    assert saved.json()["present"] is True
    assert secret not in saved.text
    stored = json.loads((isolated / "web_cookie.json").read_text(encoding="utf-8"))
    assert stored["cookie"] == secret
    assert (isolated / "web_cookie.json").stat().st_mode & 0o777 == 0o600

    cleared = client.post("/ui/api/comate/web-cookie", json={"cookie": ""})
    assert cleared.status_code == 200
    assert cleared.json()["present"] is False
    assert not (isolated / "web_cookie.json").exists()


def test_web_cookie_endpoint_rejects_non_string(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(channels, "get_state", lambda: SimpleNamespace(providers={}))
    client = TestClient(channels.app)
    bad = client.post("/ui/api/comate/web-cookie", json={"cookie": {"a": 1}})
    assert bad.status_code == 400


def test_comate_status_reports_cookie_presence_only(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(credentials, "available_accounts", lambda: [])
    monkeypatch.setattr(credentials, "describe_state", lambda: {"ready": False, "accounts": []})
    monkeypatch.setattr(channels, "get_state", lambda: SimpleNamespace(providers={}))
    monkeypatch.setattr("buddy_proxy.comate.failover.accounts_status", lambda: [])
    billing.save_web_cookie("BAIDUID=secret")
    client = TestClient(channels.app)
    body = client.get("/ui/api/comate/account").json()
    assert body["web_cookie"]["present"] is True
    assert "BAIDUID" not in json.dumps(body, ensure_ascii=False)
