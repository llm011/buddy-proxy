"""管理 UI：traepat 通道管理接口。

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

@app.get("/ui/api/traepat/model-status")
async def ui_traepat_model_status_cached(request: Request):
    """读取 traepat 模型负载缓存（纯本地，不触网）；无缓存返回空壳供页面默认展示。"""
    _ensure_local(request)
    try:
        from ....trae.pat import fetch_pat_model_status
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "traepat 通道不可用"}})
    return await asyncio.to_thread(fetch_pat_model_status, False, True)


@app.post("/ui/api/traepat/model-status")
async def ui_traepat_model_status(request: Request):
    """手动触发 traepat 模型负载查询（10 分钟内重复触发走缓存，避免频打上游）。"""
    _ensure_local(request)
    try:
        from ....trae.pat import fetch_pat_model_status
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "traepat 通道不可用"}})
    return await asyncio.to_thread(fetch_pat_model_status)


@app.get("/ui/api/traepat/accounts")
async def ui_traepat_accounts(request: Request):
    """traepat 各账号本地凭证/冷却状态 + 后台自愈循环最近一轮结果（纯本地，不触网）。"""
    _ensure_local(request)
    try:
        from ....trae.pat import accounts_status
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "traepat 通道不可用"}})
    return await asyncio.to_thread(accounts_status)


@app.post("/ui/api/traepat/accounts/order")
async def ui_traepat_accounts_order(request: Request):
    """调整 traepat 账号的 failover 顺位（管理页 ▲▼/置顶）。

    提交完整账号 id 顺序列表，重写 .env 里 TRAE_PAT_BEARER_PROFILES 的 priority；
    返回重排后的账号状态（与 GET 同构）。
    """
    _invalidate_quota_cache("traepat")
    _ensure_local(request)
    try:
        from ....trae.pat.config import reorder_profiles, _PatConfigError
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "traepat 通道不可用"}})
    body = await request.json()
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "缺少 ids（账号 id 的完整顺序列表）"}})
    try:
        accounts = await asyncio.to_thread(reorder_profiles, ids)
    except _PatConfigError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}})
    return {"accounts": accounts, "enabled": True}


@app.post("/ui/api/traepat/accounts/rename")
async def ui_traepat_accounts_rename(request: Request):
    """改一个 traepat 账号的别名（管理页 ✎）。

    只改 profiles 的 ``alias`` 字段（显示名），凭据与顺位不动；
    空串 = 恢复默认显示名。返回改后的账号状态（与 GET 同构）。
    """
    _invalidate_quota_cache("traepat")
    _ensure_local(request)
    try:
        from ....trae.pat.config import rename_profile, _PatConfigError
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "traepat 通道不可用"}})
    body = await request.json()
    aid, alias = body.get("id"), body.get("alias")
    if not isinstance(aid, str) or not aid.strip() or not isinstance(alias, str):
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "缺少 id 或 alias"}})
    if len(alias.strip()) > 64:
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "别名过长（≤64 字符）"}})
    try:
        accounts = await asyncio.to_thread(rename_profile, aid.strip(), alias)
    except _PatConfigError as exc:
        raise HTTPException(status_code=404, detail={"error": {"message": str(exc)}})
    return {"accounts": accounts, "enabled": True}


@app.post("/ui/api/traepat/accounts/internal")
async def ui_traepat_accounts_internal(request: Request):
    """切换账号的内部通道开关（网关地址由本地环境配置）。

    内部账号走私有额度池，不扣 standard 日额度，但需连办公网/VPN；关闭后回外网。
    """
    _ensure_local(request)
    try:
        from ....trae.pat.config import set_profile_internal, _PatConfigError
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "traepat 通道不可用"}})
    body = await request.json()
    aid, internal = body.get("id"), body.get("internal")
    if not isinstance(aid, str) or not aid.strip() or not isinstance(internal, bool):
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "缺少 id 或 internal（布尔值）"}})
    try:
        accounts = await asyncio.to_thread(set_profile_internal, aid.strip(), internal)
    except _PatConfigError as exc:
        raise HTTPException(status_code=404, detail={"error": {"message": str(exc)}})
    return {"accounts": accounts, "enabled": True}


@app.post("/ui/api/traepat/accounts/delete")
async def ui_traepat_accounts_delete(request: Request):
    """删除一个 traepat 账号（从 profiles 摘掉 + 清状态缓存）。

    不再使用或凭据作废的账号从轮换里摘掉。返回删除后的账号状态（与 GET 同构）。
    """
    _invalidate_quota_cache("traepat")
    _ensure_local(request)
    try:
        from ....trae.pat.config import delete_profile, _PatConfigError
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "traepat 通道不可用"}})
    body = await request.json()
    aid = body.get("id")
    if not isinstance(aid, str) or not aid.strip():
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "缺少 id（要删除的账号 id）"}})
    try:
        accounts = await asyncio.to_thread(delete_profile, aid.strip())
    except _PatConfigError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}})
    if accounts is None:
        raise HTTPException(status_code=404,
                            detail={"error": {"message": f"账号不存在: {aid}"}})
    return {"accounts": accounts, "enabled": True}



@app.post("/ui/api/traepat/refresh-tokens")
async def ui_traepat_refresh_tokens(request: Request):
    """立即补签 traepat 缺失/临期 Token；健康账号不强刷。"""
    _ensure_local(request)
    try:
        from ....trae.pat import refresh_missing_tokens
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "traepat 通道不可用"}})
    return await asyncio.to_thread(refresh_missing_tokens)


@app.post("/ui/api/traepat/import-ide")
async def ui_traepat_import_ide(request: Request):
    """从本机 Trae IDE 登录态一次性导入 Cloud-IDE-JWT 到 traepat。"""
    _ensure_local(request)
    try:
        from ....trae.pat import import_from_ide, refresh_missing_tokens
        from ....trae.pat.config import _PatConfigError
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "traepat 通道不可用"}})
    try:
        res = await asyncio.to_thread(import_from_ide)
    except _PatConfigError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}})
    except Exception as exc:
        log.exception("traepat import-ide failed")
        raise HTTPException(
            status_code=500,
            detail={"error": {"message": f"从 Trae IDE 导入失败：{type(exc).__name__}: {exc}"[:300]}},
        ) from None
    try:
        await asyncio.to_thread(refresh_missing_tokens)
    except Exception:
        # 导入和 .env 写入已经成功；补签失败不应让前端误以为导入失败。
        log.exception("traepat post-import token refresh failed")
        res["refresh_warning"] = "账号已导入，但首次补签失败；可稍后在面板重试"
    return res

