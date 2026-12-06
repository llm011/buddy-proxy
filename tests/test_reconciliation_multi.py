"""多通道对账：匹配规则、流水归一、接口契约（完全离线）。"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from buddy_proxy import __main__ as m
from buddy_proxy.core import credit_claim, credit_sources, reconciliation
from buddy_proxy.core import state as st
from buddy_proxy.core.metrics import MetricsCollector
from buddy_proxy.web.ui import reconciliation_api


def _row(ts: float, credit: float = 10.0, **extra) -> dict:
    row = {"log_id": f"row-{ts}", "ts": ts, "provider": "raccoon",
           "account": "acc-1", "model": "sn-kimi-k3-1-pro", "status": 200,
           "credit": credit, "credit_estimated": True}
    row.update(extra)
    return row


def _rec(ts: float, credit: float, rid: str = "") -> dict:
    return {"ts": ts, "credit": credit, "id": rid or f"b{ts}", "model": ""}


# ---------------------------------------------------------------------------
# 匹配规则
# ---------------------------------------------------------------------------
def test_one_to_one_within_tolerance():
    matches, unmatched = credit_claim.claim(
        [_row(1000.0)], [_rec(1002.5, 42.0)], provider="raccoon")
    assert len(matches) == 1
    row, credit, ts, source, guessed = matches[0]
    assert credit == 42.0 and guessed is False
    assert source == "raccoon_expense_bills_reconciled"
    assert unmatched == []


def test_beyond_tolerance_is_unmatched():
    matches, unmatched = credit_claim.claim(
        [_row(1000.0)], [_rec(1100.0, 42.0)], provider="raccoon")
    assert matches == []
    assert "没有可对应的官方单笔消耗" in unmatched[0]["reason"]


def test_failed_rows_never_claimed():
    """失败请求不产生官方扣减，认领一笔就是凭空多记。"""
    matches, unmatched = credit_claim.claim(
        [_row(1000.0, status=500)], [_rec(1000.0, 42.0)], provider="raccoon")
    assert matches == [] and unmatched == []


def test_two_rows_two_records_stay_one_to_one():
    """四笔都够近时也必须一行配一笔，不能两行抢同一笔。"""
    rows = [_row(1000.0, credit=10.0), _row(1010.0, credit=20.0)]
    recs = [_rec(1000.4, 11.0), _rec(1010.3, 19.0)]
    matches, _ = credit_claim.claim(rows, recs, provider="raccoon")
    assert len(matches) == 2
    assert {m[0]["ts"] for m in matches} == {1000.0, 1010.0}


def test_ambiguous_same_second_picks_closest_credit():
    """同秒两笔、时间上完全分不出来：按积分大小猜，并标出来是猜的。

    两笔都落在 1000.2（同一秒记账），时间距离对行来说完全相等——这正是
    「官方流水只到秒」的真实歧义形态。
    """
    rows = [_row(1000.0, credit=50.0)]
    recs = [_rec(1000.2, 12.0), _rec(1000.2, 48.0)]
    matches, unmatched = credit_claim.claim(rows, recs, provider="raccoon")
    assert len(matches) == 1
    _row_out, credit, _ts, _src, guessed = matches[0]
    assert credit == 48.0, "应挑与期望积分最接近的那笔"
    assert guessed is True, "猜出来的必须标 guess，不能冒充精确匹配"


def test_ambiguous_without_estimate_does_not_guess():
    """算不出期望积分时不猜——用户宁愿看到原因也不愿看到拍脑袋的数。"""
    rows = [_row(1000.0, credit=None)]
    recs = [_rec(999.8, 12.0), _rec(1000.2, 48.0)]
    matches, unmatched = credit_claim.claim(rows, recs, provider="raccoon")
    assert matches == []
    assert "无法唯一对应" in unmatched[0]["reason"]


def test_tied_credit_does_not_guess():
    """两笔流水离期望值一样近：按积分也分不出来，别硬猜。"""
    rows = [_row(1000.0, credit=30.0)]
    recs = [_rec(999.5, 25.0), _rec(1000.5, 35.0)]
    matches, unmatched = credit_claim.claim(rows, recs, provider="raccoon")
    assert matches == []
    assert unmatched


def test_clearly_farther_second_candidate_is_still_exact_match():
    """最近那笔明显更近（多出 1 秒以上）→ 精确匹配，不因为窗口里有第二笔就留空。

    2026-12-06 用户实报：raccoon 全选对账后最新几页积分大量空白。连续请求下
    每行带 2–4 笔 ±5s 候选是常态，用「窗口里只有一笔」当精确匹配判据会把整批
    留成空白。只有时间上**分不出主次**（差距 ≤ AMBIGUITY_SLACK_S）才降级。
    """
    rows = [_row(1000.0, credit=1.0)]
    recs = [_rec(1000.2, 100.0), _rec(1003.0, 1.0)]
    matches, _unmatched = credit_claim.claim(rows, recs, provider="trae")
    assert len(matches) == 1
    _row_out, credit, ts, _src, guessed = matches[0]
    assert ts == 1000.2, "时间上明显更近的那笔先认领"
    assert credit == 100.0
    assert guessed is False, "时间差距够大就是精确匹配"


def test_ambiguity_slack_boundary_is_pinned():
    """钉住 AMBIGUITY_SLACK_S：差 0.9s 仍按积分猜，差 1.1s 就是精确匹配。

    两家流水都只到秒，客户端和服务端记账抖 0–1 秒，所以这个常量是
    「时间上到底分不分得出来」的唯一口径，往上往下各钉一个点。
    """
    assert credit_claim.AMBIGUITY_SLACK_S == 1.0
    row = _row(1000.0, credit=1.0)
    # 次近只远 0.9 秒 → 分不出来，按积分挑（这里只有一笔明显贴近估算）
    tight = [_rec(1000.2, 100.0), _rec(1001.1, 1.0)]
    matches, _ = credit_claim.claim([row], tight, provider="trae")
    # 时间分不出主次 → 按积分挑（估算 1.0 与 1.1s 那笔差 0），并如实标 guessed
    assert len(matches) == 1 and matches[0][4] is True
    assert matches[0][1] == 1.0

    # 次近远 1.1 秒 → 时间上够分，精确匹配最近那笔
    loose = [_rec(1000.2, 100.0), _rec(1001.3, 1.0)]
    matches2, _ = credit_claim.claim([_row(1000.0, credit=1.0)], loose, provider="trae")
    assert len(matches2) == 1
    assert matches2[0][1] == 100.0 and matches2[0][4] is False


def test_single_candidate_stays_exact_even_if_far():
    """窗口内只有一笔时，哪怕差满 5 秒也仍是精确匹配——别把这条改回去。"""
    rows = [_row(1000.0, credit=1.0)]
    recs = [_rec(1005.0, 100.0)]
    matches, _ = credit_claim.claim(rows, recs, provider="trae")
    assert len(matches) == 1
    assert matches[0][4] is False


def test_guessed_match_is_persisted_as_guessed(tmp_path):
    log_path = tmp_path / "metrics.jsonl"
    row = _row(1000.0, credit=50.0)
    reconciliation.save_matches(log_path, [(row, 48.0, 1000.4, "s", True)])
    reconciliation.apply([row], log_path)
    assert row["credit"] == 48.0
    assert row["reconcile_guessed"] is True


# ---------------------------------------------------------------------------
# 流水拉取：翻页与窗口
# ---------------------------------------------------------------------------
def test_trae_chunks_window_and_pages(monkeypatch):
    calls = []

    def fake_fetch(**kwargs):
        calls.append(kwargs)
        return {"rows": [{"ts": kwargs["start_ts"] + 10, "credits": 5.0,
                          "session_id": "s1", "model": "kimi-k3.1-pro"}],
                "total": 1}

    monkeypatch.setattr("buddy_proxy.trae.benefits_api.fetch_usage_logs", fake_fetch)
    monkeypatch.setattr("buddy_proxy.trae.credentials.ensure_account_token",
                        lambda aid: ("tok", {"region": "cn"}))
    out = credit_sources.fetch_trae("acc", "2026-12-01", "2026-12-02")
    assert len(out) == 1
    # 必须显式带窗口：不传时上游按 30 天推、并会回 9019
    assert calls and calls[0]["start_ts"] and calls[0]["end_ts"]


def test_raccoon_stops_when_older_than_window(monkeypatch):
    """流水倒序给；翻到窗口起点之前就该停，别白翻几十页。"""
    pages = {"n": 0}

    class Resp:
        status_code = 200

        def json(self):
            pages["n"] += 1
            return {"data": {"items": [
                {"points": -3, "created_at": "2026-11-01T00:00:00+08:00",
                 "bill_id": "old", "event_name": "x"}],
                "has_more": True, "next_cursor": "c1"}}

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, *a, **k):
            return Resp()

    monkeypatch.setattr("buddy_proxy.core.net.client", lambda **k: Client())
    monkeypatch.setattr("buddy_proxy.raccoon.credentials.ensure_account_token",
                        lambda aid: ("tok", {}))
    monkeypatch.setattr("buddy_proxy.raccoon.devices.client_id_for", lambda aid: "dev")
    out = credit_sources.fetch_raccoon("acc", "2026-12-01", "2026-12-02")
    assert out == []
    assert pages["n"] == 1, "整页都在窗口外就该停"


def test_raccoon_stops_when_items_are_unparseable(monkeypatch):
    """解析不出 ts 的条目不能被当成「还在窗口内」——那会翻满 200 页。

    边界判断原先用 ``(r.get("ts") or 0) < lo``：ts 缺失时得到 0、恒小于 lo，
    反而不停；``created_at`` 格式不对时 ``_iso_to_epoch`` 回 None，一整页都
    是 None → 不看时间、一路翻到 200 页上限才停。
    """
    pages = {"n": 0}

    class Resp:
        status_code = 200

        def json(self):
            pages["n"] += 1
            # 第 1 页正常落在窗口内，第 2 页起全是解析不出时间的条目：
            # 只有这里守住，「更早 ≤ 200 页」才不会变成真的打 200 次上游。
            if pages["n"] == 1:
                return {"data": {"items": [
                    {"points": -3, "created_at": "2026-12-01T10:00:00+08:00",
                     "bill_id": "in", "event_name": "x"}],
                    "has_more": True, "next_cursor": "c1"}}
            return {"data": {"items": [
                {"points": -3, "created_at": "not-a-date",
                 "bill_id": "x", "event_name": "x"}],
                "has_more": True, "next_cursor": "c2"}}

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, *a, **k):
            return Resp()

    monkeypatch.setattr("buddy_proxy.core.net.client", lambda **k: Client())
    monkeypatch.setattr("buddy_proxy.raccoon.credentials.ensure_account_token",
                        lambda aid: ("tok", {}))
    monkeypatch.setattr("buddy_proxy.raccoon.devices.client_id_for", lambda aid: "dev")
    out = credit_sources.fetch_raccoon("acc", "2026-12-01", "2026-12-02")
    assert [r["id"] for r in out] == ["in"]
    # 第 2 页起整页 ts 缺失时视为「已翻到底」，停在 2 页，不能翻到 200 页上限。
    assert pages["n"] == 2, "整页 ts 缺失时必须停，不能一路翻到 200 页上限"


# ---------------------------------------------------------------------------
# 接口契约
# ---------------------------------------------------------------------------
@pytest.fixture()
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("BUDDY_PROXY_ADMIN_OPEN", "1")
    now = time.time() - 60
    log_path = tmp_path / "metrics.jsonl"
    rows = [{"ts": now + i, "provider": "raccoon", "model": "sn-kimi-k3-1-pro",
             "status": 200, "credit": 10.0, "credit_estimated": True,
             "account": "acc-1"} for i in range(3)]
    rows.append({"ts": now, "provider": "codebuddy", "model": "glm-5.3",
                 "status": 200, "account": "cb-1"})
    log_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    state = SimpleNamespace(metrics=MetricsCollector(log_path), providers={})
    monkeypatch.setattr(st, "proxy_state", state)
    monkeypatch.setattr(reconciliation_api, "_current_accounts",
                        lambda provider: {"acc-1"} if provider == "raccoon" else set())
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    return SimpleNamespace(client=TestClient(m.app), today=today, log_path=log_path)


def test_groups_list_accountable_channels_only(api):
    res = api.client.get(
        f"/ui/api/reconciliation/groups?start={api.today}&end={api.today}")
    assert res.status_code == 200
    body = res.json()
    assert [g["provider"] for g in body["groups"]] == ["raccoon"]
    assert body["groups"][0]["eligible"] is True
    # CodeBuddy 本来就准，不该出现在对账列表里
    assert "codebuddy" not in json.dumps(body["groups"])


def test_groups_marks_unavailable_account(api, monkeypatch):
    monkeypatch.setattr(reconciliation_api, "_current_accounts", lambda provider: set())
    res = api.client.get(
        f"/ui/api/reconciliation/groups?start={api.today}&end={api.today}")
    group = res.json()["groups"][0]
    assert group["eligible"] is False
    assert "不可用" in group["reason"]


def test_job_reloads_rows_after_fetch_and_saves_new_requests(api, monkeypatch):
    """拉流水期间追加的请求也必须进入本轮匹配，不能让最新几页一直空白。"""
    calls = {"fetch": 0}

    def fake_fetch(account, start, end, progress):
        calls["fetch"] += 1
        # 模拟上游往返期间新增一行。保存前重读必须读到它，且该行的
        # credit=None 也不影响唯一候选的精确认领。
        row = {"ts": time.time() - 30, "provider": "raccoon", "account": "acc-1",
               "model": "m", "status": 200, "credit": None,
               "log_id": "a" * 32}
        with api.log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
        return [{"ts": row["ts"], "credit": 7.0, "id": "bill-new"}]

    monkeypatch.setitem(credit_sources.FETCHERS, "raccoon", fake_fetch)
    job = {"job_id": "b" * 32, "pid": 0, "status": "running"}
    reconciliation_api._run_job(
        api.log_path, job, api.today, api.today,
        [{"provider": "raccoon", "account": "acc-1"}])
    assert job["status"] == "done"
    assert job["matched"] == 1
    from buddy_proxy.core import reconciliation as rec
    assert rec.load(api.log_path)["a" * 32]["credit"] == 7.0


def test_start_accepts_raccoon(api, monkeypatch):
    """启动接口只负责受理，后台线程不能再偷偷跑真实的网络拉取。

    CI 上曾偶发 ``failed``：后台线程真的去拉 raccoon 流水（没有测试桩），
    拉取失败后任务落成 failed，「受理态」断言就红了。这里给 FETCHERS 打桩，
    确认接口层面只返回 running，并把后台线程记下、断言它确实被排上。
    """
    started = []

    def fake_fetch(account, start, end, progress):
        started.append(account)
        return []

    monkeypatch.setitem(credit_sources.FETCHERS, "raccoon", fake_fetch)
    res = api.client.post("/ui/api/reconciliation/start", json={
        "start": api.today, "end": api.today,
        "groups": [{"provider": "raccoon", "account": "acc-1"}]})
    assert res.status_code == 202
    job = res.json()
    assert job["status"] == "running" and job["job_id"]
    assert started == ["acc-1"]


def test_background_job_failure_still_lands_in_job_state(api, monkeypatch):
    """后台线程抛异常时任务必须变成 failed，不能永远卡在 running。"""
    def boom(account, start, end, progress):
        raise RuntimeError("上游挂了")

    monkeypatch.setitem(credit_sources.FETCHERS, "raccoon", boom)
    job = {"job_id": "c" * 32, "pid": 0, "status": "running"}
    job_path = reconciliation.job_path(api.log_path)
    reconciliation_api._write_job(job_path, job)
    reconciliation_api._run_job_guarded(
        api.log_path, job, api.today, api.today,
        [{"provider": "raccoon", "account": "acc-1"}], job_path)
    assert reconciliation_api._read_job(job_path)["status"] == "failed"
    assert job["job_id"] not in reconciliation_api._RUNNING


def test_start_rejects_non_accountable_provider(api):
    res = api.client.post("/ui/api/reconciliation/start", json={
        "start": api.today, "end": api.today,
        "groups": [{"provider": "inkstone", "account": "x"}]})
    assert res.status_code == 400
    assert "暂不支持" in res.json()["detail"]


def test_start_rejects_unknown_account(api):
    res = api.client.post("/ui/api/reconciliation/start", json={
        "start": api.today, "end": api.today,
        "groups": [{"provider": "raccoon", "account": "someone-else"}]})
    assert res.status_code == 400


def test_accountable_providers_match_fetchers():
    """登记表与拉取函数必须一一对应，否则列表里会出现点了就崩的通道。"""
    assert credit_claim.ACCOUNTABLE_PROVIDERS == set(credit_sources.FETCHERS)


def test_start_rejects_fully_reconciled_group(api):
    """已经全部对账的组不能再提交——前端禁选，后端也要兜底。"""
    # 把 fixture 里那三行 raccoon 全部标成已对账；log_id 必须是真实 uuid
    #（32 位 hex），否则 identify() 会重新生成指纹，存不进去。
    import uuid
    from buddy_proxy.core import reconciliation
    rows = [{"ts": time.time() - 60 + i, "provider": "raccoon", "account": "acc-1",
             "model": "m", "status": 200, "credit": 1.0, "credit_estimated": True,
             "log_id": uuid.uuid4().hex} for i in range(3)]
    # 先写进日志文件，让 _logs_in_range 能读到
    api.log_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    reconciliation.save_matches(api.log_path,
                                [(r, 1.0, r["ts"], "s", False) for r in rows])
    res = api.client.post("/ui/api/reconciliation/start", json={
        "start": api.today, "end": api.today,
        "groups": [{"provider": "raccoon", "account": "acc-1"}]})
    assert res.status_code == 400
    assert "全部对账" in res.json()["detail"]


def test_groups_exclude_failed_rows_from_remaining(api):
    """错误行（status≥400 / 带 error）不产生官方扣减，不该算进「待对账」。

    2026-12-06 实报：ethan2-0103 有 21 条全是失败行，界面显示「剩余 21」，
    点对账却是「成功 0 / 未匹配 0」——用户以为数据错了，其实界面口径不一致。
    """
    now = time.time() - 120
    with api.log_path.open("a", encoding="utf-8") as f:
        for i in range(2):
            f.write(json.dumps({
                "ts": now + i, "provider": "raccoon", "account": "acc-1",
                "model": "sn-kimi-k3-1-pro", "status": 502,
                "error": "upstream error", "credit": None}) + "\n")
    res = api.client.get(
        f"/ui/api/reconciliation/groups?start={api.today}&end={api.today}")
    group = res.json()["groups"][0]
    assert group["count"] == 5, "count 仍是总条数"
    assert group["errors"] == 2, "错误行必须单独计数"
    assert group["reconciled"] == 0
    # 可对账 = 5 - 2 = 3，剩余 3
    assert group["count"] - group["errors"] - group["reconciled"] == 3


def test_start_skips_group_that_only_has_failed_rows(api):
    """整组全是失败行时，不该启动一个「0 匹配 0 未匹配」的空任务。"""
    now = time.time() - 120
    with api.log_path.open("w", encoding="utf-8") as f:
        for i in range(3):
            f.write(json.dumps({
                "ts": now + i, "provider": "raccoon", "account": "acc-1",
                "model": "m", "status": 502, "error": "upstream",
                "credit": None}) + "\n")
    res = api.client.post("/ui/api/reconciliation/start", json={
        "start": api.today, "end": api.today,
        "groups": [{"provider": "raccoon", "account": "acc-1"}]})
    assert res.status_code == 400
    assert "全部对账" in res.text or "无需重复对账" in res.text
