"""日志页「对账」接口：按 provider+账号选择范围，后台逐笔认领官方流水。

匹配规则在 :mod:`buddy_proxy.core.credit_claim`（各通道共用一份，别在接口里
再写一套——歧义怎么判是最容易出事也最容易分叉的地方），流水拉取在
:mod:`buddy_proxy.core.credit_sources`。本模块只负责 HTTP 契约与后台任务。
"""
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

from buddy_proxy.core import credit_claim, credit_sources, reconciliation
from buddy_proxy.core.state import app, get_state

from .common import _ensure_local

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="buddy-reconcile")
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


def _current_accounts(provider: str) -> set[str]:
    """该通道当前已登录的账号 id 集合。

    对账必须落到**具体账号**的官方流水上：拿 A 账号的账去对 B 账号的行，认错
    一笔就是把别人的钱记到这一行。所以先在本地账号表里确认这个账号确实存在。
    """
    try:
        if provider == "raccoon":
            from buddy_proxy.raccoon import credentials as creds

            return {str(a.id) for a in creds.list_accounts()}
        if provider == "trae":
            from buddy_proxy.trae import credentials as creds

            return {str(a.id) for a in creds.list_accounts()}
        if provider == "dumate":
            from buddy_proxy.dumate.discovery import _login_identity  # noqa: PLC2701

            identity = _login_identity()
            return {str(identity.get("user_id") or "")} - {""}
    except Exception:
        return set()
    return set()


def _account_name(provider: str, account: str) -> str:
    try:
        if provider in ("raccoon", "trae"):
            if provider == "raccoon":
                from buddy_proxy.raccoon import credentials as creds
            else:
                from buddy_proxy.trae import credentials as creds

            for ref in creds.list_accounts():
                if str(ref.id) == account:
                    return str(getattr(ref, "alias", "") or getattr(ref, "name", "") or account)
        if provider == "dumate":
            from buddy_proxy.dumate.discovery import _login_identity  # noqa: PLC2701

            if str(_login_identity().get("user_id") or "") == account:
                return str(_login_identity().get("display_name") or account)
    except Exception:
        pass
    return account


def _run_job(log_path, job: dict[str, Any], start: str, end: str,
             groups: list[dict[str, str]]) -> None:
    path = reconciliation.job_path(log_path)
    matched = 0
    guessed = 0
    unmatched: list[dict[str, Any]] = []
    by_source: dict[str, int] = {}
    completed = 0
    try:
        metrics = _metrics()
        for group in groups:
            provider, account = group["provider"], group["account"]
            fetch = credit_sources.FETCHERS.get(provider)
            if fetch is None:
                raise RuntimeError(f"{provider} 暂不支持严格逐笔对账")
            if account not in _current_accounts(provider):
                raise RuntimeError(f"{provider} 账号 {account} 当前不可用，无法对账")

            total_days = max(1, (credit_sources._window_seconds(start, end)[1]
                                 - credit_sources._window_seconds(start, end)[0]) // 86400)

            def _progress(done: int, total: int, _base: int = completed) -> None:
                # 流水拉取阶段也推进进度条：几十次上游往返期间条不动，用户会
                # 以为卡死。把「拉流水」算成该组的 0~60%，认领算 60~100%。
                span = 0.6 * min(1.0, done / max(1, total))
                _update(path, job, progress=round((_base + span) / len(groups) * 100, 1),
                        stage=f"{provider} 拉取官方明细")

            records = fetch(account, start, end, _progress)
            # 拉流水期间日志还在追加。若只在任务启动时读一次，最后几秒新写入
            # 的行会被整轮漏掉，日志页又恰好把它们排在最前面，看起来像「对完
            # 还是全空」。保存前重读这一组：覆盖任务期间新增的行；overlay 已
            # 合并的 reconciled 行由 claim 自动跳过，不会重复认领官方流水。
            _update(path, job, stage=f"{provider} 匹配并保存对账结果")
            rows = metrics._logs_in_range(start, end)
            selected = [r for r in rows if r.get("provider") == provider
                        and str(r.get("account") or "") == account]
            matches, rest = credit_claim.claim(selected, records, provider=provider)
            reconciliation.save_matches(log_path, matches)
            # 保存后立刻让内存聚合看到覆盖层。否则用户对完账回到总览，图的
            # 值还是重启前那次重建的结果——「对完了图里没反应」，很容易被
            # 当成对账失败而再对一遍。失败不影响对账本身（覆盖层已落盘）。
            try:
                metrics.reload_reconciliation()
            except Exception:  # noqa: BLE001 - 刷新是展示增强，不能打挂对账
                pass
            matched += len(matches)
            guessed += sum(1 for m in matches if m[4])
            unmatched.extend(rest)
            for _row, _credit, _ts, source, _guess in matches:
                by_source[source] = by_source.get(source, 0) + 1
            completed += 1
            # 每完成一组就落盘：弹窗关闭/刷新后重新打开能接着显示同一进度。
            _update(path, job, completed_groups=completed,
                    progress=round(completed / len(groups) * 100, 1),
                    matched=matched, guessed=guessed, unmatched=unmatched,
                    by_source=by_source, stage="")
        _update(path, job, status="done", progress=100.0,
                finished_at=time.time(), stage="结果已保存")
    except Exception as exc:  # 后台失败必须落到任务状态，不能让进度条永远转。
        _update(path, job, status="failed", error=str(exc)[:300],
                finished_at=time.time(), matched=matched, guessed=guessed,
                unmatched=unmatched, by_source=by_source)


@app.get("/ui/api/reconciliation/groups")
async def ui_reconciliation_groups(request: Request, start: str = "", end: str = ""):
    _ensure_local(request)
    start, end = _range(start, end)
    metrics = _metrics()
    rows = await asyncio.to_thread(metrics._logs_in_range, start, end)

    buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        provider = str(row.get("provider") or "")
        if provider not in credit_claim.ACCOUNTABLE_PROVIDERS:
            continue
        buckets.setdefault((provider, str(row.get("account") or "")), []).append(row)

    groups = []
    for (provider, account), selected in sorted(buckets.items()):
        available = account in _current_accounts(provider)
        # 错误行（429/502 等）不产生官方扣减，claim 里也不参与匹配。所以「待对账」
        # 的口径必须把它们排除——否则剩余 = 总数 - 已对账，错误行会永远挂在
        # 「剩余」里，用户反复点对账却一直是「0 条匹配 / 0 条未匹配」，界面
        # 和结果页自相矛盾（2026-12-06 实报：ethan2-0103 剩余 21 全是失败行）。
        errors = sum(1 for r in selected if int(r.get("status") or 0) >= 400
                     or r.get("error"))
        groups.append({
            "provider": provider, "account": account,
            "account_name": _account_name(provider, account) if available else account,
            "count": len(selected),
            "reconciled": sum(bool(r.get("reconciled")) for r in selected),
            "errors": errors,
            "eligible": available,
            "reason": "" if available else "该账号当前不可用（未登录 / 已删除 / Token 失效）",
        })
    job = _read_job(reconciliation.job_path(metrics.log_path))
    same_range = job.get("start") == start and job.get("end") == end
    return {"start": start, "end": end, "groups": groups,
            "accountable": sorted(credit_claim.ACCOUNTABLE_PROVIDERS),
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
    groups: list[dict[str, str]] = []
    for item in selected:
        if not isinstance(item, dict):
            raise HTTPException(400, "对账分组格式错误")
        provider = str(item.get("provider") or "")
        account = str(item.get("account") or "")
        if provider not in credit_claim.ACCOUNTABLE_PROVIDERS:
            raise HTTPException(400, f"{provider or '该通道'} 暂不支持严格逐笔对账")
        if not account or account not in _current_accounts(provider):
            raise HTTPException(400, "只能对账当前可用账号的官方流水")
        group = {"provider": provider, "account": account}
        if group not in groups:
            groups.append(group)
    metrics = _metrics()
    rows = await asyncio.to_thread(metrics._logs_in_range, start, end)
    # 过滤掉「已全部对账」的组：前端已禁选，这里兜底防止用户手动构造请求。
    # 重跑只会把同一批行再认一遍，没有意义。
    # 口径与 groups 接口一致：错误行不产生扣减、不参与匹配，不算待对账。
    # 否则「全失败」的组会绕过这道过滤，跑出一个「0 匹配 0 未匹配」的空结果。
    filtered: list[dict[str, str]] = []
    for group in groups:
        selected_rows = [r for r in rows
                         if str(r.get("provider") or "") == group["provider"]
                         and str(r.get("account") or "") == group["account"]]
        accountable = [r for r in selected_rows
                       if not (int(r.get("status") or 0) >= 400 or r.get("error"))]
        reconciled = sum(bool(r.get("reconciled")) for r in accountable)
        if not accountable or reconciled >= len(accountable):
            continue
        filtered.append(group)
    groups = filtered
    if not groups:
        raise HTTPException(400, "所选分组均已全部对账，无需重复对账")
    job_path = reconciliation.job_path(metrics.log_path)
    current = _read_job(job_path)
    if current.get("status") == "running":
        return current
    job = {"job_id": uuid.uuid4().hex, "pid": os.getpid(),
           "status": "running", "progress": 0.0, "start": start, "end": end,
           "total_groups": len(groups), "completed_groups": 0,
           "matched": 0, "guessed": 0, "unmatched": [], "by_source": {},
           "stage": "", "started_at": time.time(),
           "finished_at": None, "error": ""}
    _write_job(job_path, job)
    _RUNNING.add(job["job_id"])
    _EXECUTOR.submit(_run_job_guarded, metrics.log_path, job, start, end, groups,
                     job_path)
    return job


def _run_job_guarded(log_path, job: dict[str, Any], start: str, end: str,
                     groups: list[dict[str, str]], job_path) -> None:
    """在线程里跑任务，**任何**异常都落成任务状态而不是只进日志。

    ``_EXECUTOR.submit`` 的 Future 被丢掉时，线程里的异常没有任何地方接；
    任务文件就永远停在 ``running``，前端进度条转一圈、点「重跑」会拿到同一个
    卡死的 job。所以这里兜底一次，保证任何异常都落到任务状态里。
    """
    try:
        _run_job(log_path, job, start, end, groups)
    except Exception as exc:  # noqa: BLE001 — 兜底，绝不能让任务卡在 running
        _update(job_path, job, status="failed", progress=100.0,
                error=str(exc)[:300] or exc.__class__.__name__,
                finished_at=time.time())
    finally:
        _RUNNING.discard(job["job_id"])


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
