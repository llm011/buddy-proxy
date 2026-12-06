"""管理 UI：codearts 通道管理接口。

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

from .helpers import _invalidate_quota_cache, _local_str_to_epoch, _query_int, _ensure_local

from .. import channels as _channels

log = logging.getLogger(__name__)


def _codearts_accounts() -> dict[str, Any]:
    from ....codearts import failover
    return failover.accounts_status()


@app.get("/ui/api/codearts/accounts")
async def ui_codearts_accounts(request: Request):
    _ensure_local(request)
    return await asyncio.to_thread(_codearts_accounts)


@app.post("/ui/api/codearts/accounts/import")
async def ui_codearts_accounts_import(request: Request):
    _ensure_local(request)
    from ....codearts import credentials as creds
    try:
        ref = await asyncio.to_thread(creds.import_desktop_account)
    except creds.AuthError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}}) from exc
    return {**_codearts_accounts(), "ok": True, "account": {"id": ref.id, "name": ref.name}}


@app.post("/ui/api/codearts/accounts/login")
async def ui_codearts_accounts_login(request: Request):
    _ensure_local(request)
    from ....codearts import credentials as creds
    from ....codearts.login import login_with_browser
    try:
        ref = await asyncio.to_thread(login_with_browser)
    except creds.AuthError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}}) from exc
    return {**_codearts_accounts(), "ok": True, "account": {"id": ref.id, "name": ref.name}}


@app.post("/ui/api/codearts/accounts/order")
async def ui_codearts_accounts_order(request: Request):
    _invalidate_quota_cache("codearts")
    _ensure_local(request)
    from ....codearts import credentials as creds
    body = await request.json()
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少完整账号 ids"}})
    try:
        await asyncio.to_thread(creds.reorder_accounts, ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}}) from exc
    return {**_codearts_accounts(), "ok": True}


@app.post("/ui/api/codearts/accounts/rename")
async def ui_codearts_accounts_rename(request: Request):
    _invalidate_quota_cache("codearts")
    _ensure_local(request)
    from ....codearts import credentials as creds
    body = await request.json()
    aid, alias = body.get("id"), body.get("alias")
    if not isinstance(aid, str) or not aid.strip() or not isinstance(alias, str):
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 id 或 alias"}})
    if len(alias.strip()) > 64:
        raise HTTPException(status_code=400, detail={"error": {"message": "别名过长（≤64 字符）"}})
    try:
        await asyncio.to_thread(creds.rename_account, aid.strip(), alias)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail={"error": {"message": str(exc)}}) from exc
    return {**_codearts_accounts(), "ok": True}


@app.post("/ui/api/codearts/accounts/delete")
async def ui_codearts_accounts_delete(request: Request):
    _invalidate_quota_cache("codearts")
    _ensure_local(request)
    from ....codearts import credentials as creds
    from ....codearts import failover
    body = await request.json()
    aid = body.get("id")
    if not isinstance(aid, str) or not aid.strip():
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少账号 id"}})
    if not await asyncio.to_thread(creds.delete_account, aid.strip()):
        raise HTTPException(status_code=404, detail={"error": {"message": "账号不存在"}})
    failover.clear_cooldown(aid.strip())
    provider = getattr(_channels.get_state(), "providers", {}).get("codearts")
    if provider is not None:
        provider._catalogs.pop(aid.strip(), None)
        client = provider._clients.pop(aid.strip(), None)
        if client is not None:
            await client.aclose()
    return {**_codearts_accounts(), "ok": True}


def _comate_status() -> dict[str, Any]:
    from ....comate import billing, credentials

    from ....comate import failover

    # describe_state 只返回 hash、来源与显示名；这个接口永远不下发 License。
    # billing.cookie_status 同理，只回「有没有」网页登录态。
    return {**credentials.describe_state(), "accounts": failover.accounts_status(),
            "web_cookie": billing.cookie_status(),
            "web_cookie_hint": billing.MISSING_COOKIE_HINT, "ok": True}



