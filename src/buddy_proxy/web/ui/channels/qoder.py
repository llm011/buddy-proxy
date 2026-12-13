"""管理 UI：qoder 通道管理接口。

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
    _invalidate_quota_cache, _local_str_to_epoch, _query_int, _ensure_local,
    _provider_quota_after_write,
)

from .. import channels as _channels

log = logging.getLogger(__name__)

@app.get("/ui/api/qoder/auth")
async def ui_qoder_auth(request: Request):
    """Qoder 登录/鉴权状态 + 账号信息（供管理页鉴权面板展示）。

    纯本地读取，不触网：返回区域、首个账号的 token 过期时间与来源，前端据此
    提示「未登录 / 即将过期 / 正常」，并可给出重新登录的命令。多账号明细走
    ``/ui/api/qoder/accounts``。
    """
    _ensure_local(request)
    state = _channels.get_state()
    provider = getattr(state, "providers", {}).get("qoder")
    if provider is None:
        return {"enabled": False, "authenticated": False}

    try:
        from ....qoder.credentials import (
            cred_to_credential,
            list_accounts,
            load_account_cred,
            qoder_state_dir,
        )
        from ....qoder.config import REGIONS

        region = provider.region()
        info: dict[str, Any] = {
            "enabled": True,
            "region": region.key,
            "region_label": region.label,
            "regions": sorted(REGIONS),
            "endpoint": region.infer_base,
            "state_dir": str(qoder_state_dir()),
            "login_command": "buddy login qoder",
        }
    except Exception as exc:  # noqa: BLE001 - 状态面板不该因读取失败而 500
        return {"enabled": True, "authenticated": False, "error": str(exc)[:200]}

    accounts = list_accounts()
    first = (load_account_cred(accounts[0].id) if accounts else None) or {}
    first_cred = cred_to_credential(first)
    now_ms = int(time.time() * 1000)
    expires_at = first_cred.expires_at_ms
    info.update({
        "authenticated": bool(accounts),
        "uid": first_cred.uid,
        "name": first_cred.name,
        "email": first_cred.email,
        "plan": first_cred.plan,
        "source": first_cred.source,
        "expires_at_ms": expires_at or None,
        "expires_in_days": (
            round((expires_at - now_ms) / 86400000, 1) if expires_at else None
        ),
        "expired": bool(expires_at and expires_at <= now_ms),
        "has_refresh_token": bool(first_cred.refresh_token),
        "account_count": len(accounts),
    })
    return info


@app.get("/ui/api/qoder/accounts")
async def ui_qoder_accounts(request: Request):
    """qoder 各账号本地凭证/冷却状态（纯本地不触网，不含秘密）。"""
    _invalidate_quota_cache("qoder")
    _ensure_local(request)
    try:
        from ....qoder import failover
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "qoder 通道不可用"}})
    return await asyncio.to_thread(failover.accounts_status)


@app.post("/ui/api/qoder/accounts/order")
async def ui_qoder_accounts_order(request: Request):
    """调整 qoder 账号的 failover 顺位（管理页上移/下移按钮）。

    提交完整账号 id 顺序列表，重写 index.json 的 priority；返回重排后的账号
    状态（与 GET 同构）。重排后作废该通道额度缓存（``_invalidate_quota_cache``），
    并**重查一次**额度快照塞进 ``quota``——卡片的顺序和「Qoder #N」都来自
    额度快照，不带上它前端重绘出来还是旧顺序。
    """
    _invalidate_quota_cache("qoder")
    _ensure_local(request)
    try:
        from ....qoder import credentials as creds
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "qoder 通道不可用"}})
    body = await request.json()
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "缺少 ids（账号 id 的完整顺序列表）"}})
    try:
        await asyncio.to_thread(creds.reorder_accounts, ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}})
    from ....qoder import failover
    status = await asyncio.to_thread(failover.accounts_status)
    quota = await _provider_quota_after_write("qoder", refresh=True)
    if quota:
        status["quota"] = quota
    return status


@app.post("/ui/api/qoder/accounts/rename")
async def ui_qoder_accounts_rename(request: Request):
    """改一个 qoder 账号的本地别名（管理页 ✎）。

    只改 index.json 的 ``alias`` 字段（显示名），原始凭据与顺位不动；
    空串 = 清除别名、回退默认显示名。返回改后的账号状态（与 GET 同构）。
    """
    _invalidate_quota_cache("qoder")
    _ensure_local(request)
    try:
        from ....qoder import credentials as creds
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "qoder 通道不可用"}})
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
    from ....qoder import failover
    return await asyncio.to_thread(failover.accounts_status)


@app.post("/ui/api/qoder/accounts/delete")
async def ui_qoder_accounts_delete(request: Request):
    """删除一个 qoder 账号（索引条目 + cred 文件 + 冷却标记）。

    不再使用或凭据作废的账号从轮换里摘掉——留着每轮 failover 白打一次上游。
    返回删除后的账号状态（与 GET 同构，前端直接重渲染）。
    """
    _invalidate_quota_cache("qoder")
    _ensure_local(request)
    try:
        from ....qoder import credentials as creds
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "qoder 通道不可用"}})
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
    from ....qoder import failover
    await asyncio.to_thread(failover.clear_cooldown, aid)
    return await asyncio.to_thread(failover.accounts_status)


@app.post("/ui/api/qoder/models/refresh")
async def ui_qoder_models_refresh(request: Request):
    """从上游刷新 Qoder 模型目录（管理页「刷新模型」按钮）。"""
    _ensure_local(request)
    state = _channels.get_state()
    provider = getattr(state, "providers", {}).get("qoder")
    if provider is None:
        raise HTTPException(status_code=503, detail={"error": {"message": "qoder 通道未启用"}})
    models = await provider.refresh_models(force=True)
    return {"ok": True, "count": len(models), "models": models}


