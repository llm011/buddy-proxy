"""管理 UI：trae 通道管理接口。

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

from buddy_proxy.core.state import app, get_state

from .helpers import _invalidate_quota_cache, _local_str_to_epoch, _query_int, _ensure_local

log = logging.getLogger(__name__)

@app.get("/ui/api/trae/accounts")
async def ui_trae_accounts(request: Request):
    """trae work 各账号本地凭证/冷却状态（纯本地不触网，不含秘密）。"""
    _ensure_local(request)
    try:
        from ....trae import failover
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "trae 通道不可用"}})
    return await asyncio.to_thread(failover.accounts_status)


@app.post("/ui/api/trae/accounts/order")
async def ui_trae_accounts_order(request: Request):
    """调整 trae work 账号的 failover 顺位（管理页上移/下移按钮）。

    提交完整账号 id 顺序列表，重写 index.json 的 priority；返回重排后的账号
    状态（与 GET 同构）。重排后作废该通道额度缓存（``_invalidate_quota_cache``），
    下一轮刷新按新顺位重查。
    """
    _invalidate_quota_cache("trae")
    _ensure_local(request)
    try:
        from ....trae import credentials as creds
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "trae 通道不可用"}})
    body = await request.json()
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "缺少 ids（账号 id 的完整顺序列表）"}})
    try:
        await asyncio.to_thread(creds.reorder_accounts, ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}})
    from ....trae import failover
    return await asyncio.to_thread(failover.accounts_status)


@app.post("/ui/api/trae/accounts/delete")
async def ui_trae_accounts_delete(request: Request):
    """删除一个 trae work 账号（索引条目 + cred 文件 + 冷却标记）。

    不再使用或凭据作废的账号从轮换里摘掉——留着每轮 failover 白打一次上游。
    返回删除后的账号状态（与 GET 同构，前端直接重渲染）。
    """
    _invalidate_quota_cache("trae")
    _ensure_local(request)
    try:
        from ....trae import credentials as creds
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "trae 通道不可用"}})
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
    from ....trae import failover
    await asyncio.to_thread(failover.clear_cooldown, aid)
    return await asyncio.to_thread(failover.accounts_status)


@app.post("/ui/api/trae/accounts/rename")
async def ui_trae_accounts_rename(request: Request):
    """改一个 trae work 账号的本地别名（管理页 ✎）。

    只改 index.json 的 ``alias`` 字段（显示名），原始凭据与顺位不动；
    空串 = 清除别名、回退默认显示名。返回改后的账号状态（与 GET 同构）。
    """
    _invalidate_quota_cache("trae")
    _ensure_local(request)
    try:
        from ....trae import credentials as creds
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "trae 通道不可用"}})
    body = await request.json()
    aid, alias = body.get("id"), body.get("alias")
    if not isinstance(aid, str) or not aid.strip() or not isinstance(alias, str):
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "缺少 id 或 alias（要改的账号 id 与新别名）"}})
    if len(alias.strip()) > 64:
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "别名过长（≤64 字符）"}})
    try:
        await asyncio.to_thread(creds.rename_account, aid.strip(), alias)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail={"error": {"message": str(exc)}})
    from ....trae import failover
    return await asyncio.to_thread(failover.accounts_status)


@app.get("/ui/api/trae/usage-logs")
async def ui_trae_usage_logs(request: Request):
    """拉取 trae 官方会话级消耗明细（官网 dashboard#usage 背后的接口）。

    仅用于**展示**，不回写 metrics——上游粒度是会话级（一个会话含多次请求），
    与我们日志的请求级对不上，1:1 认领会重复记账。账号面板点「官方明细」按钮
    时调用，弹窗外部分页。

    查询参数：``id``（账号 id，必填）、``page``（默认 1）、``page_size``（默认
    30，上限 50）。窗口固定最近 30 天（接口上限）。

    上游不可达 / token 失效 / 参数被拒时返回 ``{"error": "..."}``（HTTP 200，
    不抛 5xx）——让弹窗渲染友好空态，而不是把整个面板拖挂。
    """
    _ensure_local(request)
    aid = request.query_params.get("id", "").strip()
    if not aid:
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "缺少 id（账号 id）"}})
    page = _query_int(request, "page", 1)
    page_size = _query_int(request, "page_size", 30, maximum=50)

    try:
        from ....trae import credentials as creds
        from ....trae import benefits_api
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "trae 通道不可用"}})

    def _fetch() -> dict[str, Any]:
        token, cred = creds.ensure_account_token(aid)
        region = (cred.get("region") or "").strip() or "cn"
        out = benefits_api.fetch_usage_logs(
            token=token, account_id=aid, region=region,
            page_size=page_size, page_num=page)
        # 与 raccoon / codebuddy 路由对齐：统一叫 currency（credits | dollar），
        # 前端一套格式化逻辑通吃三路
        out["currency"] = out.pop("billing", "credits")
        return out

    try:
        return await asyncio.to_thread(_fetch)
    except Exception as exc:
        # 凭据不存在 / token 刷新失败 / 上游拒绝（9004）/ 网络——都归到 error 字段，
        # 前端弹窗显示原话，不让单账号失败拖垮面板。
        return {"error": str(exc)[:400], "rows": [], "total": 0, "page": page,
                "page_size": page_size}



