"""管理 UI：antigravity 通道管理接口。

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

from .helpers import (
    _invalidate_quota_cache, _local_str_to_epoch, _query_int, _ensure_local,
    _provider_quota_after_write,
)

log = logging.getLogger(__name__)

@app.get("/ui/api/antigravity/accounts")
async def ui_antigravity_accounts(request: Request):
    """antigravity 各账号本地凭证/冷却状态（纯本地，不触网，不含秘密）。"""
    _invalidate_quota_cache("antigravity")
    _ensure_local(request)
    try:
        from ....antigravity import failover
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "antigravity 通道不可用"}})
    return await asyncio.to_thread(failover.accounts_status)


@app.post("/ui/api/antigravity/accounts/order")
async def ui_antigravity_accounts_order(request: Request):
    """调整 antigravity 账号的 failover 顺位（管理页上移/下移按钮）。

    提交完整的账号 id 顺序列表，重写 index.json 的 priority；返回重排后的
    账号状态（与 GET 同构，前端直接重渲染），并**重查一次**额度快照塞进
    ``quota``。卡片的顺序和「AG #N」都来自额度快照，只作废不重查的话前端
    重绘出来还是旧顺序——「点了 ▲▼ 只有 toast 变了」（2026-12-14 实报）。
    """
    _invalidate_quota_cache("antigravity")
    _ensure_local(request)
    try:
        from ....antigravity import credentials as creds
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "antigravity 通道不可用"}})
    body = await request.json()
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "缺少 ids（账号 id 的完整顺序列表）"}})
    try:
        await asyncio.to_thread(creds.reorder_accounts, ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}})
    from ....antigravity import failover
    status = await asyncio.to_thread(failover.accounts_status)
    quota = await _provider_quota_after_write("antigravity", refresh=True)
    if quota:
        status["quota"] = quota
    return status


@app.post("/ui/api/antigravity/accounts/delete")
async def ui_antigravity_accounts_delete(request: Request):
    """删除一个 antigravity 账号（索引条目 + cred 文件 + 冷却标记）。

    给「能登录但被 Google 拉黑（403 Verify your account，面板副标题显示
    疑似拉黑）」或不再使用的账号准备——留在轮换里只会每轮 failover 白打
    一次。返回删除后的账号状态（与 GET 同构，前端直接重渲染）。
    """
    _invalidate_quota_cache("antigravity")
    _ensure_local(request)
    try:
        from ....antigravity import credentials as creds
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "antigravity 通道不可用"}})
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
    from ....antigravity import failover
    await asyncio.to_thread(failover.clear_cooldown, aid)
    return await asyncio.to_thread(failover.accounts_status)


@app.post("/ui/api/antigravity/accounts/rename")
async def ui_antigravity_accounts_rename(request: Request):
    """改一个 antigravity 账号的本地别名（管理页 ✎）。

    只改 index.json 的 ``alias`` 字段（显示名），原始凭据与顺位不动；
    空串 = 清除别名、回退默认显示名。返回改后的账号状态（与 GET 同构）。
    """
    _invalidate_quota_cache("antigravity")
    _ensure_local(request)
    try:
        from ....antigravity import credentials as creds
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "antigravity 通道不可用"}})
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
    from ....antigravity import failover
    return await asyncio.to_thread(failover.accounts_status)



