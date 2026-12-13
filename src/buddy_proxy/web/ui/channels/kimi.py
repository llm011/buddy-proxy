"""管理 UI：kimi 通道管理接口。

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

@app.get("/ui/api/kimi/accounts")
async def ui_kimi_accounts(request: Request):
    """kimi 各账号本地凭证/冷却状态（纯本地，不触网，不含秘密）。"""
    _invalidate_quota_cache("kimi")
    _ensure_local(request)
    try:
        from ....kimi import failover
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "kimi 通道不可用"}})
    return await asyncio.to_thread(failover.accounts_status)


@app.post("/ui/api/kimi/accounts/order")
async def ui_kimi_accounts_order(request: Request):
    """调整 kimi 账号的 failover 顺位（管理页上移/下移按钮）。

    与 antigravity 同款：提交完整账号 id 顺序列表，重写 index.json 的
    priority；返回重排后的账号状态（与 GET 同构）。重排后作废该通道额度缓存
    （``_invalidate_quota_cache``），并**重查一次**额度快照塞进 ``quota``——
    卡片的顺序和「Kimi #N」都来自额度快照，不带上它前端重绘出来还是旧顺序。
    """
    _invalidate_quota_cache("kimi")
    _ensure_local(request)
    try:
        from ....kimi import credentials as creds
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "kimi 通道不可用"}})
    body = await request.json()
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "缺少 ids（账号 id 的完整顺序列表）"}})
    try:
        await asyncio.to_thread(creds.reorder_accounts, ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}})
    from ....kimi import failover
    status = await asyncio.to_thread(failover.accounts_status)
    quota = await _provider_quota_after_write("kimi", refresh=True)
    if quota:
        status["quota"] = quota
    return status


@app.post("/ui/api/kimi/accounts/delete")
async def ui_kimi_accounts_delete(request: Request):
    """删除一个 kimi 账号（索引条目 + cred 文件 + 冷却标记）。

    refresh_token 作废/不再使用的账号从轮换里摘掉——留着每轮 failover 白打
    一次上游。返回删除后的账号状态（与 GET 同构，前端直接重渲染）。
    """
    _invalidate_quota_cache("kimi")
    _ensure_local(request)
    try:
        from ....kimi import credentials as creds
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "kimi 通道不可用"}})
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
    from ....kimi import failover
    await asyncio.to_thread(failover.clear_cooldown, aid)
    return await asyncio.to_thread(failover.accounts_status)


@app.post("/ui/api/kimi/accounts/rename")
async def ui_kimi_accounts_rename(request: Request):
    """改一个 kimi 账号的本地别名（管理页 ✎）。

    只改 index.json 的 ``alias`` 字段（显示名），原始凭据与顺位不动；
    空串 = 清除别名、回退默认显示名。返回改后的账号状态（与 GET 同构）。
    """
    _invalidate_quota_cache("kimi")
    _ensure_local(request)
    try:
        from ....kimi import credentials as creds
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "kimi 通道不可用"}})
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
    from ....kimi import failover
    return await asyncio.to_thread(failover.accounts_status)


@app.post("/ui/api/kimi/accounts/import")
async def ui_kimi_accounts_import(request: Request):
    """导入 kimi cli 导出的 token JSON（面板「导入账号」入口，CLI 共用）。

    body ``{"payload": <str|dict>}``：粘贴的 JSON 文本或已解析对象。同
    refresh_token 更新原账号（顺位不变），新的追加为备用号。补充信息
    （/v1/me）失败不白费导入。返回导入后的账号状态（与 GET 同构）。
    """
    _ensure_local(request)
    try:
        from ....kimi import failover, login
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "kimi 通道不可用"}})
    body = await request.json()
    payload = body.get("payload")
    if payload is None:
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "缺少 payload（kimi cli 导出的 token JSON）"}})
    try:
        await asyncio.to_thread(login.import_cred_payload, payload)
    except login.LoginError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}})
    return await asyncio.to_thread(failover.accounts_status)



