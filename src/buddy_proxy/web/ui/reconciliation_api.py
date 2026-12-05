"""日志页「对账」接口：按 provider+账号选择范围，后台逐笔认领官方流水。"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import os
import re
import threading
import time
import uuid
from typing import Any

from fastapi import HTTPException, Request

from buddy_proxy.core import reconciliation
from buddy_proxy.core.state import app, get_state

from .common import _ensure_local

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="buddy-reconcile")
#: DuMate 消耗流水只精确到秒，页面认领用 5s（实测中位差 1.2s）；对账要把
#: 「刚好超一点」的行也纳入候选，再靠双向唯一性挡掉误认——容差本身放宽容
#: 不会制造错认，只会让本来能对上的行多一个候选。
_DUMATE_TOLERANCE_S = 5.0
_JOB_LOCK = threading.Lock()
_RUNNING: set[str] = set()


def _range(start: str, end: str) -> tuple[str, str]:
    for value in (start, end):
        if not _DATE_RE.fullmatch(value):
            raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
        try:
            datetime.strptime(value, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(400, "日期无效") from None
    if start > end:
        raise HTTPException(400, "开始日期不能晚于结束日期")
    return start, end


def _metrics():
    metrics = getattr(get_state(), "metrics", None)
    if metrics is None or metrics.log_path is None:
        raise HTTPException(400, "当前未启用日志落盘，无法对账")
    return metrics


def _read_job(path) -> dict[str, Any]:
    from buddy_proxy.core.account_store import read_json_dict

    job = read_json_dict(path)
    # 进程重启意味着旧线程已消失；不能把 running 永远留在页面上。
    if job.get("status") == "running" and job.get("pid") != os.getpid():
        job.update(status="failed", error="服务已重启，请重新开始对账",
                   finished_at=time.time())
    return job


def _write_job(path, job: dict[str, Any]) -> None:
    from buddy_proxy.core.account_store import atomic_write_json

    atomic_write_json(path, job)


def _update(path, job: dict[str, Any], **fields: Any) -> None:
    with _JOB_LOCK:
        job.update(fields)
        _write_job(path, job)


def _day_start(value: str) -> int:
    return int(datetime.strptime(value, "%Y-%m-%d").timestamp())


def _dumate_account() -> dict[str, str]:
    from buddy_proxy.dumate.discovery import _login_identity  # noqa: PLC2701 - 面板同一身份口径

    identity = _login_identity()
    return {"id": str(identity.get("user_id") or ""),
            "name": str(identity.get("display_name") or "")}


def _dumate_records(start: str, end: str, progress=None) -> list[dict[str, Any]]:
    """按自然日拉全量；宽窗口被上游截断时不能拿半份结果来认领。"""
    import httpx

    from buddy_proxy.dumate.checkin import fetch_usage_records
    from buddy_proxy.dumate.cookies import resolve_bceconsole_auth

    auth = resolve_bceconsole_auth()
    if auth is None:
        raise RuntimeError("DuMate 未登录，无法查询官方消耗明细")
    first = _day_start(start)
    last = _day_start(end) + 86400
    out: list[dict[str, Any]] = []
    with httpx.Client(timeout=httpx.Timeout(10.0)) as client:
        for day in range(first, last, 86400):
            page = 1
            while True:
                data = fetch_usage_records(start_ts=day, end_ts=day + 86400,
                                           page=page, limit=2000, timeout=10.0,
                                           client=client, auth=auth)
                if data is None:
                    raise RuntimeError("DuMate 官方消耗明细查询失败，请稍后重试")
                out.extend(data["records"])
                # 必须按「这一页返回条数」判断是否翻完，不能用 page*2000 去比
                # totalCount：上限是上游允许的最大 limit，不是本页真实条数，
                # 页面小了会提前 break、静默漏账（漏掉的流水只会让本该对上的
                # 行继续显示估算，看不出是漏拉）。
                if len(data["records"]) < 2000:
                    break
                page += 1
            if progress:
                progress()
    return out


def _claim_unique(rows: list[dict[str, Any]], records: list[dict[str, Any]],
                  tolerance: float) -> tuple[list[tuple[dict[str, Any], float, float, str]],
                                            list[dict[str, Any]]]:
    """双向唯一最近邻 1:1；不沿用页面「先到先得」的临时认领方式。

    同秒有多笔时按 token 仍可能不能区分（DuMate 根本没有 request id）。只有
    「该行唯一最近、且该官方流水也只认这一行」才写准确值，其余保留估算。
    """
    pending = [r for r in rows if not r.get("reconciled")
               and isinstance(r.get("ts"), (int, float))
               and not _is_error(r)]
    official = [r for r in records
                if isinstance(r.get("ts"), (int, float))
                and isinstance(r.get("points"), (int, float)) and r.get("points")]
    candidates: list[tuple[float, int, int]] = []
    for ri, row in enumerate(pending):
        for oi, record in enumerate(official):
            distance = abs(float(row["ts"]) - float(record["ts"]))
            if distance <= tolerance:
                candidates.append((distance, ri, oi))
    best_row: dict[int, tuple[float, int]] = {}
    best_official: dict[int, tuple[float, int]] = {}
    for distance, ri, oi in candidates:
        if ri not in best_row or distance < best_row[ri][0] - 1e-9:
            best_row[ri] = (distance, oi)
        if oi not in best_official or distance < best_official[oi][0] - 1e-9:
            best_official[oi] = (distance, ri)
    matches = []
    used_rows = set()
    used_official = set()
    for ri, (distance, oi) in best_row.items():
        reverse = best_official.get(oi)
        if reverse is None or reverse[1] != ri:
            continue
        # 等距并列时没有客观依据挑其中一个，必须留给用户看原因。
        row_ties = [x for x in candidates if x[1] == ri
                    and abs(x[0] - distance) <= 1e-9]
        official_ties = [x for x in candidates if x[2] == oi
                         and abs(x[0] - distance) <= 1e-9]
        if len(row_ties) > 1 or len(official_ties) > 1:
            continue
        record = official[oi]
        matches.append((pending[ri], abs(float(record["points"])),
                        float(record["ts"]), "dumate_usage_records_reconciled"))
        used_rows.add(ri)
        used_official.add(oi)
    unmatched = []
    for ri, row in enumerate(pending):
        if ri in used_rows:
            continue
        near = [(abs(float(row["ts"]) - float(r["ts"])), oi)
                for oi, r in enumerate(official)
                if abs(float(row["ts"]) - float(r["ts"])) <= tolerance]
        if not near:
            reason = f"±{_DUMATE_TOLERANCE_S:.0f} 秒内没有可对应的官方单笔消耗"
        elif any(oi in used_official for _, oi in near):
            reason = "官方流水已匹配其它请求，无法唯一对应"
        else:
            reason = "多笔记录时间接近，无法唯一对应"
        unmatched.append({**_row_summary(row), "reason": reason})
    return matches, unmatched


def _is_error(row: dict[str, Any]) -> bool:
    return int(row.get("status") or 0) >= 400 or bool(row.get("error"))


def _row_summary(row: dict[str, Any]) -> dict[str, Any]:
    return {"log_id": row.get("log_id"), "ts": row.get("ts"),
            "provider": row.get("provider"), "account": row.get("account"),
            "model": row.get("model"), "credit": row.get("credit"),
            "credit_estimated": bool(row.get("credit_estimated"))}


def _run_job(log_path, job: dict[str, Any], start: str, end: str,
             groups: list[dict[str, str]]) -> None:
    path = reconciliation.job_path(log_path)
    matched = 0
    unmatched: list[dict[str, Any]] = []
    by_source: dict[str, int] = {}
    completed = 0
    try:
        metrics = _metrics()
        rows = metrics._logs_in_range(start, end)
        for group in groups:
            provider, account = group["provider"], group["account"]
            selected = [r for r in rows if r.get("provider") == provider
                        and (r.get("account") or "") == account]
            if provider != "dumate":
                raise RuntimeError(f"{provider} 暂不支持严格逐笔对账")
            if account != _dumate_account()["id"]:
                raise RuntimeError("官方账单对应当前 DuMate 登录账号，不能对账其它账号")
            records = _dumate_records(start, end, lambda: None)
            matches, rest = _claim_unique(selected, records, _DUMATE_TOLERANCE_S)
            reconciliation.save_matches(log_path, matches)
            matched += len(matches)
            unmatched.extend(rest)
            for _row, _credit, _ts, source in matches:
                by_source[source] = by_source.get(source, 0) + 1
            completed += 1
            # 每完成一组就落盘：弹窗关闭/刷新后重新打开能接着显示同一进度。
            _update(path, job, completed_groups=completed,
                    progress=round(completed / len(groups) * 100, 1),
                    matched=matched, unmatched=unmatched, by_source=by_source)
        _update(path, job, status="done", progress=100.0,
                finished_at=time.time())
    except Exception as exc:  # 后台失败必须落到任务状态，不能让进度条永远转。
        _update(path, job, status="failed", error=str(exc)[:300],
                finished_at=time.time(), matched=matched, unmatched=unmatched)
    finally:
        _RUNNING.discard(str(job["job_id"]))


@app.get("/ui/api/reconciliation/groups")
async def ui_reconciliation_groups(request: Request, start: str = "", end: str = ""):
    _ensure_local(request)
    start, end = _range(start, end)
    metrics = _metrics()
    rows = await asyncio.to_thread(metrics._logs_in_range, start, end)
    current = _dumate_account()
    buckets: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if row.get("provider") != "dumate":
            continue
        buckets.setdefault(str(row.get("account") or ""), []).append(row)
    groups = []
    for account, selected in buckets.items():
        eligible = bool(account) and account == current["id"]
        groups.append({
            "provider": "dumate", "account": account,
            # 日志里记的是稳定 id；账号改名后这里给当前显示名，对不上时原样回 id。
            "account_name": current["name"] if eligible else account,
            "count": len(selected),
            "reconciled": sum(bool(r.get("reconciled")) for r in selected),
            "eligible": eligible,
            "reason": "" if eligible else (
                "DuMate 当前未登录" if not current["id"] else
                "官方账单属于当前登录账号，不能对账这个账号"),
        })
    job = _read_job(reconciliation.job_path(metrics.log_path))
    same_range = job.get("start") == start and job.get("end") == end
    return {"start": start, "end": end, "groups": groups,
            "latest_job": job if same_range else None}


@app.post("/ui/api/reconciliation/start", status_code=202)
async def ui_reconciliation_start(request: Request):
    _ensure_local(request)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "请求体应为 JSON") from None
    start, end = _range(str(body.get("start") or ""), str(body.get("end") or ""))
    selected = body.get("groups")
    if not isinstance(selected, list) or not selected:
        raise HTTPException(400, "请至少勾选一个通道 + 账号")
    groups = []
    for item in selected:
        if not isinstance(item, dict):
            raise HTTPException(400, "对账分组格式错误")
        provider, account = str(item.get("provider") or ""), str(item.get("account") or "")
        if provider != "dumate":
            raise HTTPException(400, f"{provider or '该通道'} 暂不支持严格逐笔对账")
        if not account or account != _dumate_account()["id"]:
            raise HTTPException(400, "只能对账当前 DuMate 登录账号")
        if {"provider": provider, "account": account} not in groups:
            groups.append({"provider": provider, "account": account})
    metrics = _metrics()
    job_path = reconciliation.job_path(metrics.log_path)
    current = _read_job(job_path)
    if current.get("status") == "running":
        return current
    job = {"job_id": uuid.uuid4().hex, "pid": os.getpid(),
           "status": "running", "progress": 0.0, "start": start, "end": end,
           "total_groups": len(groups), "completed_groups": 0,
           "matched": 0, "unmatched": [], "started_at": time.time(),
           "finished_at": None, "error": ""}
    _write_job(job_path, job)
    _RUNNING.add(job["job_id"])
    _EXECUTOR.submit(_run_job, metrics.log_path, job, start, end, groups)
    return job


@app.get("/ui/api/reconciliation/jobs/{job_id}")
async def ui_reconciliation_job(request: Request, job_id: str):
    _ensure_local(request)
    if not re.fullmatch(r"[0-9a-f]{32}", job_id):
        raise HTTPException(400, "任务 id 无效")
    metrics = _metrics()
    job = _read_job(reconciliation.job_path(metrics.log_path))
    if job.get("job_id") != job_id:
        raise HTTPException(404, "对账任务不存在")
    return job
