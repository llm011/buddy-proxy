"""日志「对账」：覆盖层稳定性、严格 1:1 匹配、接口契约（完全离线）。"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from buddy_proxy import __main__ as m
from buddy_proxy.core import reconciliation
from buddy_proxy.core import state as st
from buddy_proxy.core.metrics import MetricsCollector
from buddy_proxy.web.ui import reconciliation_api

_STATIC = (
    __import__("pathlib").Path(__file__).resolve().parents[1]
    / "src/buddy_proxy/web/static"
)


# ---------------------------------------------------------------------------
# 覆盖层：稳定标识 + 合并 + 损坏数据不误报
# ---------------------------------------------------------------------------
def _legacy(ts: float, **extra) -> dict:
    row = {"ts": ts, "provider": "dumate", "model": "kimi-k3", "status": 200,
           "duration_ms": 100, "prompt_tokens": 10, "completion_tokens": 5,
           "error": "", "credit": 8.0, "credit_estimated": True}
    row.update(extra)
    return row


def test_identify_is_stable_across_calls():
    """同一行重复识别必须给出同一个 key，否则对完账再读就对不上。"""
    rows = [_legacy(1000.0), _legacy(1000.0)]
    reconciliation.identify(rows)
    first = [r["log_id"] for r in rows]
    reconciliation.identify(rows)
    assert [r["log_id"] for r in rows] == first
    # 内容相同但条数不同：序号区分开，不会互相覆盖
    assert first[0] != first[1]


def test_fingerprint_survives_overlay_fields(tmp_path):
    """已对账的行再参与识别时不能生成新指纹（否则第二轮永远认不回自己）。"""
    log_path = tmp_path / "metrics.jsonl"
    row = _legacy(2000.0)
    reconciliation.save_matches(log_path, [(row, 9.5, 2000.0, "dumate_records")])
    assert reconciliation.apply([row], log_path) is None  # 就地合并，返回 None
    assert row["credit"] == 9.5 and row["credit_estimated"] is False
    assert row["reconciled"] is True

    # 模拟重启：同一行原文（只有对账字段）重新读入
    reloaded = {**row}
    reconciliation.apply([reloaded], log_path)
    assert reloaded["credit"] == 9.5, "覆盖值必须仍能命中"


def test_apply_ignores_corrupt_entries(tmp_path):
    log_path = tmp_path / "metrics.jsonl"
    row = _legacy(3000.0)
    reconciliation.identify([row])
    reconciliation.overlay_path(log_path).write_text(json.dumps({"rows": {
        row["log_id"]: {"credit": 99.0},                      # 缺 official_ts
        row["log_id"] + "x": {"credit": "bad", "official_ts": 1},
    }}), encoding="utf-8")
    reconciliation.apply([row], log_path)
    # 半写/坏数据不得把估算值默默升级成「准确」
    assert row["credit"] == 8.0 and row["credit_estimated"] is True
    assert "reconciled" not in row


def test_query_logs_merges_overlay_before_totals(tmp_path):
    """合计与行必须看到同一个值：覆盖要在分页/合计之前生效。"""
    log_path = tmp_path / "metrics.jsonl"
    now = time.time() - 60
    log_path.write_text("\n".join(json.dumps(_legacy(now + i))
                                  for i in range(3)) + "\n", encoding="utf-8")
    metrics = MetricsCollector(log_path)
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    rows = metrics._logs_in_range(today, today)
    reconciliation.save_matches(log_path, [(rows[0], 2.5, now, "dumate_records")])

    fresh = MetricsCollector(log_path)
    out = fresh.query_logs(start=today, end=today)
    assert out["total"] == 3
    reconciled = [r for r in out["rows"] if r.get("reconciled")]
    assert len(reconciled) == 1
    assert out["credit_total"]["actual"] == pytest.approx(2.5)
    assert out["credit_total"]["estimated"] == pytest.approx(16.0)


# ---------------------------------------------------------------------------
# 严格 1:1 认领
# ---------------------------------------------------------------------------
def _row(ts: float) -> dict:
    return {"log_id": f"r{ts}", "ts": ts, "provider": "dumate", "status": 200,
            "model": "kimi-k3", "credit": 1.0, "credit_estimated": True}


def test_unique_nearest_pair_is_matched():
    matches, unmatched = reconciliation_api._claim_unique(
        [_row(1000.0)], [{"ts": 1001.0, "points": -9.0}], 5.0)
    assert [(r["ts"], credit) for r, credit, _ts, _src in matches] == [(1000.0, 9.0)]
    assert unmatched == []


def test_tied_official_record_is_not_claimed():
    """两笔等距官方流水：挑谁都是编，必须都留估算并给出原因。"""
    matches, unmatched = reconciliation_api._claim_unique(
        [_row(1000.0)], [{"ts": 999.0, "points": -3.0},
                         {"ts": 1001.0, "points": -4.0}], 5.0)
    assert matches == []
    assert len(unmatched) == 1 and "无法唯一对应" in unmatched[0]["reason"]


def test_no_record_in_tolerance_keeps_estimate():
    matches, unmatched = reconciliation_api._claim_unique(
        [_row(1000.0)], [{"ts": 1200.0, "points": -3.0}], 5.0)
    assert matches == []
    assert "没有可对应的官方单笔消耗" in unmatched[0]["reason"]


def test_failed_rows_are_never_reconciled():
    """失败请求不会产生官方扣减；给它认领一笔会凭空多记消费。"""
    failed = {**_row(1000.0), "status": 500}
    matches, unmatched = reconciliation_api._claim_unique(
        [failed], [{"ts": 1000.0, "points": -9.0}], 5.0)
    assert matches == [] and unmatched == []


# ---------------------------------------------------------------------------
# 接口契约
# ---------------------------------------------------------------------------
@pytest.fixture()
def api_client(tmp_path, monkeypatch):
    monkeypatch.setenv("BUDDY_PROXY_ADMIN_OPEN", "1")
    monkeypatch.setenv("BUDDY_PROXY_SETTINGS", str(tmp_path / "settings.json"))
    # 用「刚刚」而不是固定 5000.0：日志保留窗口按当前时间裁剪，1970 年的行
    # 会被 _logs_in_range 直接丢掉。
    now = time.time() - 60
    log_path = tmp_path / "metrics.jsonl"
    log_path.write_text("\n".join(json.dumps(_legacy(now + i))
                                  for i in range(4)) + "\n", encoding="utf-8")
    state = SimpleNamespace(metrics=MetricsCollector(log_path), providers={})
    monkeypatch.setattr(st, "proxy_state", state)
    monkeypatch.setattr(reconciliation_api, "_dumate_account",
                        lambda: {"id": "bce-user-1", "name": "小明"})
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    return SimpleNamespace(client=TestClient(m.app), log_path=log_path, today=today)


def test_groups_only_lists_channel_level_eligible(api_client):
    # 旧行没有 account → 不能指望官方账单对应到它
    res = api_client.client.get(
        f"/ui/api/reconciliation/groups?start={api_client.today}&end={api_client.today}")
    assert res.status_code == 200
    groups = res.json()["groups"]
    assert [g["provider"] for g in groups] == ["dumate"]
    assert groups[0]["eligible"] is False
    assert "官方账单" in groups[0]["reason"] or "未登录" in groups[0]["reason"]


def test_start_rejects_non_accountable_channels(api_client):
    res = api_client.client.post("/ui/api/reconciliation/start", json={
        "start": api_client.today, "end": api_client.today,
        "groups": [{"provider": "raccoon", "account": "acc"}]})
    assert res.status_code == 400
    assert "严格逐笔" in res.json()["detail"]


def test_start_rejects_other_account(api_client):
    res = api_client.client.post("/ui/api/reconciliation/start", json={
        "start": api_client.today, "end": api_client.today,
        "groups": [{"provider": "dumate", "account": "someone-else"}]})
    assert res.status_code == 400


def test_start_requires_groups(api_client):
    res = api_client.client.post("/ui/api/reconciliation/start", json={
        "start": api_client.today, "end": api_client.today, "groups": []})
    assert res.status_code == 400


def test_bad_dates_rejected(api_client):
    res = api_client.client.get("/ui/api/reconciliation/groups?start=2026-13-01&end=2026-13-02")
    assert res.status_code == 400


def test_stale_running_job_after_restart_is_failed(api_client, monkeypatch):
    path = reconciliation.job_path(api_client.log_path)
    path.write_text(json.dumps({"job_id": "a" * 32, "pid": -1, "status": "running",
                                "progress": 10.0, "start": api_client.today,
                                "end": api_client.today}), encoding="utf-8")
    res = api_client.client.get("/ui/api/reconciliation/groups"
                                f"?start={api_client.today}&end={api_client.today}")
    latest = res.json()["latest_job"]
    assert latest["status"] == "failed"
    assert "重启" in latest["error"]


# ---------------------------------------------------------------------------
# 前端契约
# ---------------------------------------------------------------------------
def test_reconcile_button_lives_next_to_refresh():
    """用户看不到按钮就是功能没做完：位置必须钉在刷新按钮同一行右侧。"""
    html = (_STATIC / "index.html").read_text("utf-8")
    refresh = html.index('id="global-refresh"')
    reconcile = html.index('id="log-reconcile"')
    assert reconcile > refresh
    assert 'onclick="openReconcile()"' in html
    assert '<script src="/ui/log_reconcile.js"></script>' in html


def test_reconcile_js_reports_reasons_instead_of_guessing():
    js = (_STATIC / "log_reconcile.js").read_text("utf-8")
    # 原因与数字都来自后端；前端不得自己算积分或猜匹配结果
    assert "r.reason" in js
    assert "/ui/api/reconciliation/jobs/" in js
    # 完成后必须重取日志，否则看到的仍是缓存下的旧估算值。
    #
    # 具体走 loadAll(true)：它内部先 invalidateRecent() 再取数、最后统一
    # render()。若在这里直接调 invalidateRecent() + renderRecent()，会先发
    # 一个 seq 更小的 loadData，回来时已被取代、render 被跳过——表停在旧数据，
    # 用户以为「对完没变」。
    assert js.count("loadAll(true)") >= 2, "完成与关闭弹窗两条路径都要重取"
