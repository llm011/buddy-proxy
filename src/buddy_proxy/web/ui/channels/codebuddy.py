"""管理 UI：codebuddy 通道管理接口。

从 ``web/ui/channels.py`` 拆分而来。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import pathlib
import time
from typing import Any

from fastapi import HTTPException, Request

from buddy_proxy.core.state import app

from .helpers import (
    _ensure_local, _invalidate_after_write, _invalidate_quota_cache,
    _local_str_to_epoch, _provider_quota_after_write, _query_int,
)

from .. import channels as _channels

log = logging.getLogger(__name__)

@app.get("/ui/api/codebuddy/usage-logs")
async def ui_codebuddy_usage_logs(request: Request):
    """拉取 CodeBuddy 官方请求级消耗流水（``/billing/meter/get-user-request-usage``）。

    来源是 WorkBuddy web「使用记录」页同源接口，字段最齐：credit（实扣积分）、
    model、client、requestTime、input（用户首条消息截断）。**请求级**粒度，与
    我们日志行天然对得上，但这里仍只做展示（不回写 metrics，避免与转发时本地
    记的 usage 重复；如要对账另开）。

    CN 与海外版（codebuddyintl）共用本路由：``id`` 带 ``intl-`` 前缀时
    ``api_post_as`` 自动路由到海外 base。offset 分页（有 total），可跳页。
    窗口默认最近 30 天（接口约 31 天上限，按 30 切分留余量）。
    """
    _ensure_local(request)
    aid = request.query_params.get("id", "").strip()
    if not aid:
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "缺少 id（账号 id）"}})
    page = _query_int(request, "page", 1)
    page_size = _query_int(request, "page_size", 30, maximum=100)

    try:
        from ....codebuddy_provider import credentials as creds
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "codebuddy 通道不可用"}})

    def _fetch() -> dict[str, Any]:
        import time as _t
        end = _t.strftime("%Y-%m-%d %H:%M:%S")
        start = _t.strftime("%Y-%m-%d %H:%M:%S", _t.localtime(_t.time() - 30 * 86400))
        payload = creds.api_post_as(
            aid, "/billing/meter/get-user-request-usage",
            {"startTime": start, "endTime": end, "pageNum": page, "pageSize": page_size})
        code = payload.get("code")
        if code not in (0, None):
            raise RuntimeError(payload.get("msg") or f"code={code}")
        data = payload.get("data") or {}
        rows = []
        for r in data.get("data") or []:
            if not isinstance(r, dict):
                continue
            inp = str(r.get("inputTrunc") or r.get("input") or "").strip()
            time_raw = str(r.get("requestTime") or "")
            rows.append({
                "credits": r.get("credit"),
                "currency": "credits",
                "model": r.get("model") or "",
                "client": r.get("client") or "",
                "time_raw": time_raw,
                # requestTime 形如 "2026-11-25 01:05:00"，无时区、按本地时间记
                # （上游按账号所在时区出数），按本机时区转 epoch 给前端统一格式化
                "ts": _local_str_to_epoch(time_raw),
                "request_id": r.get("requestId") or "",
                "preview": inp if inp and inp != "-" else "",
            })
        return {"rows": rows, "total": int(data.get("total") or len(rows)),
                "page": page, "page_size": page_size, "currency": "credits"}

    try:
        return await asyncio.to_thread(_fetch)
    except Exception as exc:
        return {"error": str(exc)[:400], "rows": [], "total": 0, "page": page,
                "page_size": page_size}


@app.get("/ui/api/loomy/usage-logs")
async def ui_loomy_usage_logs(request: Request):
    """拉取 Loomy 官方积分消耗流水（``/api/v1/points/records``）。

    Loomy 是**单账号**通道（复用桌面端登录态），所以 ``id`` 可省略；给了也
    只用于校验。

    上游有两种口径，这里都给：

    - **逐笔流水**（默认，``view=ledger``）：``/api/v1/points/records``，每笔
      一次模型调用，字段有 ``modelName`` / ``pointsActual`` / ``balanceBefore``
      / ``balanceAfter`` / ``consumeSource`` / ``dailyCycleDate``。这是最细的
      粒度，生图与 chat 都在里面。
    - **分类汇总**（``view=purpose``）：``/api/v2/points/records`` +
      ``granularity=purpose``，按 ``purpose``（``chat.message`` /
      ``image.generate``）聚合出「这个功能花了多少」，附 ``ledger_count``。
      用户想知道「钱花在哪类调用上」时看这个比翻几百笔流水有用。

    offset 分页（有 total）。只展示、不回写 metrics——粒度与本地日志对不上
    （Loomy 一笔可能对应多个内部步骤），回写会重复记账。
    """
    _ensure_local(request)
    view = (request.query_params.get("view") or "ledger").strip().lower()
    page = _query_int(request, "page", 1)
    page_size = _query_int(request, "page_size", 30, maximum=100)

    try:
        from ....loomy import credentials as creds
        from ....loomy.points import PointsClient
    except Exception:
        raise HTTPException(status_code=503,
                            detail={"error": {"message": "loomy 通道不可用"}})

    def _fetch() -> dict[str, Any]:
        session = creds.load_session()
        origin = creds.resolve_origin(creds.resolve_base_url())
        client = PointsClient(origin, session.token, version=creds.client_version())
        if view == "purpose":
            rows, total = client.records_by_purpose(page=page, size=page_size)
        else:
            rows, total = client.records_with_total(page=page, size=page_size)
        return {
            "rows": rows,
            "total": total,
            "page": page,
            "page_size": page_size,
            "currency": "credits",
            "view": view,
        }

    try:
        return await asyncio.to_thread(_fetch)
    except Exception as exc:
        return {"error": str(exc)[:400], "rows": [], "total": 0, "page": page,
                "page_size": page_size, "view": view}


def _codearts_accounts() -> dict[str, Any]:
    from ....codearts import failover
    return failover.accounts_status()



@app.get("/ui/api/codebuddy/accounts")
async def ui_codebuddy_accounts(request: Request):
    """codebuddy（CN 区）各账号本地凭证/冷却状态（纯本地不触网，不含秘密）。

    只下发 region=cn 的账号，``index`` 按区内位次——海外版账号由
    ``/ui/api/codebuddyintl/accounts`` 单独下发，两张卡的序号各数各的。
    """
    _ensure_local(request)
    try:
        from ....codebuddy_provider import failover
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "codebuddy 通道不可用"}})
    return await asyncio.to_thread(failover.accounts_status, "cn")


@app.get("/ui/api/codebuddyintl/accounts")
async def ui_codebuddyintl_accounts(request: Request):
    """codebuddyintl（海外版）各账号本地凭证/冷却状态（纯本地不触网，不含秘密）。

    与 CN 卡共用账号 store，按 region=global 过滤；字段与 CN 卡同构，
    前端照 qoderintl 的先例渲染独立的海外版额度卡。
    """
    _ensure_local(request)
    try:
        from ....codebuddy_provider import failover
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "codebuddy 通道不可用"}})
    return await asyncio.to_thread(failover.accounts_status, "global")


@app.post("/ui/api/codebuddy/accounts/order")
async def ui_codebuddy_accounts_order(request: Request):
    """调整 codebuddy 账号的 failover 顺位（管理页上移/下移按钮）。

    提交完整账号 id 顺序列表，重写 index.json 的 priority；返回重排后的账号
    状态（与 GET 同构）。重排后作废该通道额度缓存（``_invalidate_quota_cache``），
    下一轮刷新按新顺位重查。
    """
    _ensure_local(request)
    _invalidate_after_write("codebuddy")
    try:
        from ....codebuddy_provider import credentials as creds
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "codebuddy 通道不可用"}})
    body = await request.json()
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "缺少 ids（账号 id 的完整顺序列表）"}})
    region = body.get("region")
    if region is not None and region not in ("cn", "global"):
        raise HTTPException(status_code=400,
                            detail={"error": {"message": f"非法 region: {region!r}"}})
    try:
        if region is None:
            await asyncio.to_thread(creds.reorder_accounts, ids)
        else:
            await asyncio.to_thread(creds.reorder_accounts, ids, region)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}})
    from ....codebuddy_provider import failover

    status = await asyncio.to_thread(failover.accounts_status, region or "cn")
    quota = await _provider_quota_after_write("codebuddy", refresh=True)
    if quota:
        status["quota"] = quota
    return status


@app.post("/ui/api/codebuddy/accounts/rename")
async def ui_codebuddy_accounts_rename(request: Request):
    """改一个 codebuddy 账号的本地别名（管理页 ✎）。

    只改 index.json 的 ``alias`` 字段（显示名），原始凭据与顺位不动；
    空串 = 清除别名、回退默认显示名。返回改后的账号状态（与 GET 同构）。
    """
    _invalidate_quota_cache("codebuddy")
    _ensure_local(request)
    try:
        from ....codebuddy_provider import credentials as creds
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "codebuddy 通道不可用"}})
    body = await request.json()
    aid, alias = body.get("id"), body.get("alias")
    if not isinstance(aid, str) or not aid.strip() or not isinstance(alias, str):
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "缺少 id 或 alias（要改的账号 id 与新别名）"}})
    if len(alias.strip()) > 64:
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "别名过长（≤64 字符）"}})
    try:
        accounts = await asyncio.to_thread(creds.rename_account, aid.strip(), alias)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail={"error": {"message": str(exc)}})
    # 回包按被改账号自己的 region 下发：海外卡 ✎ 与 CN 卡共用本端点，
    # 回 CN 区列表会让海外卡快照（只含 global 账号）对不上号。
    region = next((a.region for a in accounts if a.id == aid.strip()), "cn")
    from ....codebuddy_provider import failover
    return await asyncio.to_thread(failover.accounts_status, region)


@app.post("/ui/api/codebuddy/accounts/delete")
async def ui_codebuddy_accounts_delete(request: Request):
    """删除一个 codebuddy 账号（索引条目 + cred 文件 + 冷却标记）。

    不再使用或凭据作废的账号从轮换里摘掉——留着每轮 failover 白打一次上游。
    返回删除后的账号状态（与 GET 同构）。和 order 一样顺带返回**重查后的**
    该通道额度快照 ``quota``：删号后额度条目里还留着被删账号的块（label 带
    ``CodeBuddy #N``），前端不整页 refreshAll 的话就要靠这一份就地替换面板
    （否则被删账号的卡要等下一轮 30s 轮询才消失）。重查失败不带 quota，前端
    回退到只重绘账号快照 + 等轮询。
    """
    _invalidate_quota_cache("codebuddy")
    _ensure_local(request)
    try:
        from ....codebuddy_provider import credentials as creds
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "codebuddy 通道不可用"}})
    body = await request.json()
    aid = body.get("id")
    if not isinstance(aid, str) or not aid.strip():
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "缺少 id（要删除的账号 id）"}})
    aid = aid.strip()
    removed = await asyncio.to_thread(creds.delete_account, aid)
    if not removed:
        raise HTTPException(status_code=404,
                            detail={"error": {"message": f"账号不存在: {aid}"}})
    from ....codebuddy_provider import failover
    await asyncio.to_thread(failover.clear_cooldown, aid)
    status = await asyncio.to_thread(failover.accounts_status, "cn")
    quota = await _provider_quota_after_write("codebuddy", refresh=True)
    if quota:
        status["quota"] = quota
    return status


@app.post("/ui/api/codebuddy/accounts/import")
async def ui_codebuddy_accounts_import(request: Request):
    """批量导入 CodeBuddy 账号（IDE 导出的 session JSON，**重复即跳过**）。

    请求体 ``{"items": [{"name": "85244887261.json", "content": "<JSON 文本>"}, ...]}``
    ——前端一次选多个文件，各读成文本一起发上来。单个文件里可以是单个
    session 对象、session 数组，或多份 JSON 首尾相接（见
    ``codebuddy_provider.importer.parse_sessions``）。

    **不覆盖已有账号**（用户 2026-12-09 明确要求）：同区 uid 或
    refresh_token 撞上既有账号就跳过并计入 ``skipped``，不会顶掉正在用的
    token，也不改别名/顺位。

    回包 ``{"imported", "skipped", "failed", "accounts"}``：前三项只带
    非秘密字段（account_id / uid / nickname / region / 文件名），
    ``accounts`` 是导入后的 CN 区快照（与 GET 同构）。海外账号按 realm
    归到 global 区，回包里不混入 CN 快照。有新增时再带 ``quota``（作废
    缓存后重查的本通道额度快照，同 order/delete），前端就地重绘面板。
    """
    _ensure_local(request)
    try:
        from ....codebuddy_provider import importer
    except Exception:
        raise HTTPException(status_code=503,
                            detail={"error": {"message": "codebuddy 通道不可用"}})
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - body 不是 JSON
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "请求体不是 JSON"}})
    # body 只保证「不是坏 JSON」，不保证是对象：[] / "str" / 1 都会让下面的
    # body.get 抛 AttributeError 变成 500（PR #523 review）。
    if not isinstance(body, dict):
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "请求体必须是 JSON 对象"}})
    items = body.get("items")
    if not isinstance(items, list) or not items:
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "缺少 items（要导入的文件内容列表）"}})

    sessions: list[dict[str, Any]] = []
    labels: list[str] = []
    failed: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            failed.append({"label": "", "reason": "items 的每一项必须是对象"})
            continue
        # 名字只用来做显示名兜底（样例 JSON 的 nickname 是空串），顺手去掉
        # 扩展名与首尾空白；不让它参与任何身份判断。
        name = str(it.get("name") or "").strip()
        label = name.rsplit(".", 1)[0] if "." in name else name
        content = it.get("content")
        if not isinstance(content, str) or not content.strip():
            failed.append({"label": label, "reason": "文件内容为空"})
            continue
        # collect_rejects：文件里不合格的项（数组缺 accessToken、拼接尾部截断）
        # 也要记进 failed——静默丢掉会让用户以为导全了（PR #523 review）。
        try:
            parsed, rejects = importer.parse_sessions(content, collect_rejects=True)
        except importer.ImportError_ as exc:
            failed.append({"label": label, "reason": str(exc)[:200]})
            continue
        sessions.extend(parsed)
        labels.extend([label] * len(parsed))
        for rj in rejects:
            # 数组项自带「第 N 项」定位，拼接文件自带「第 N 份」；再挂上文件名
            # 用户才知道是哪个文件里的哪一条。
            failed.append({"label": f"{label} · {rj['label']}" if label else rj["label"],
                           "reason": rj["reason"]})

    if not sessions and failed:
        # 一份都没解析出来：把原因原样回给用户（「不是合法 JSON」比
        # 「导入 0 个」有用得多），别让前端只看到一个空结果。
        return {"imported": [], "skipped": [], "failed": failed, "accounts": []}

    result = await asyncio.to_thread(importer.import_sessions, sessions, labels=labels)
    result["failed"] = failed + list(result.get("failed") or [])
    from ....codebuddy_provider import failover
    result["accounts"] = await asyncio.to_thread(failover.accounts_status, "cn")
    # 有新增才作废+重查本通道额度：新账号的额度卡要立刻出现（原来靠前端整页
    # refreshAll 重拉 benefits，会把所有通道都重新 loading 一遍）。全跳过/全
    # 失败就别白打一轮上游了。
    if result.get("imported"):
        _invalidate_after_write("codebuddy")
        quota = await _provider_quota_after_write("codebuddy", refresh=True)
        if quota:
            result["quota"] = quota
    return result


@app.get("/ui/api/codebuddy/usage-records")
async def ui_codebuddy_usage_records(
    request: Request, days: int = 7, page: int = 1, page_size: int = 20
):
    """CodeBuddy 按请求积分消耗流水（WorkBuddy「使用记录」同源，实扣口径）。

    暂无 UI 消费方，先以管理接口形式备用（curl 即可查），参数：
    days（默认 7）、page、page_size（≤100）。
    """
    _ensure_local(request)
    state = _channels.get_state()
    provider = (getattr(state, "providers", {}) or {}).get("codebuddy")
    if provider is None:
        # 未显式启用 codebuddy 通道时回退默认实例（与 BenefitsManager 同口径）
        from buddy_proxy.codebuddy_provider import _default_codebuddy
        provider = _default_codebuddy

    def _fetch():
        end = time.strftime("%Y-%m-%d %H:%M:%S")
        start = time.strftime("%Y-%m-%d %H:%M:%S",
                              time.localtime(time.time() - days * 86400))
        return provider.usage_records(start, end, page_num=page, page_size=page_size)

    try:
        return await asyncio.to_thread(_fetch)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail={"error": {"message": str(exc)[:300]}})


# ---------------------------------------------------------------------------
# kiro：账号管理 + 导入 auth 文件 + 设备码登录
# ---------------------------------------------------------------------------


def _kiro_state_payload() -> dict[str, Any]:
    """kiro 账号快照（纯本地，不触网）。"""
    from ....kiro import credentials as kiro_creds

    accounts = kiro_creds.list_accounts()
    out = []
    for index, acct in enumerate(accounts, 1):
        cred = kiro_creds.load_account_cred(acct.id) or {}
        expires_at = cred.get("expires_at")
        out.append({
            "id": acct.id,
            "label": acct.label,
            "region": acct.region,
            "provider": acct.provider,
            "index": index,
            "has_refresh_token": bool(cred.get("refresh_token")),
            "expires_at": expires_at,
            "needs_refresh": kiro_creds.needs_refresh(cred) if cred else True,
        })
    return {"enabled": True, "accounts": out}



