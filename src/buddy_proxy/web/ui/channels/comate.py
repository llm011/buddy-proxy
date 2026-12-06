"""管理 UI：comate 通道管理接口。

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


def _comate_status() -> dict[str, Any]:
    from ....comate import billing, credentials

    from ....comate import failover

    # describe_state 只返回 hash、来源与显示名；这个接口永远不下发 License。
    # billing.cookie_status 同理，只回「有没有」网页登录态。
    return {**credentials.describe_state(), "accounts": failover.accounts_status(),
            "web_cookie": billing.cookie_status(),
            "web_cookie_hint": billing.MISSING_COOKIE_HINT, "ok": True}


@app.post("/ui/api/comate/web-cookie")
async def ui_comate_web_cookie(request: Request):
    """保存 comate.baidu.com 的网页登录 Cookie，用于官方余额/消耗明细。

    为什么单独一条而不是塞进 License：这两件事鉴权体系不同——License 走
    ``login-name`` 头打 Agent 接口，余额与逐笔流水走百度网页登录态（实测用
    License 打会回 UNAUTHORIZED）。混在一个字段里会让用户以为存了 License
    就能看明细。接口只回状态，不回显 Cookie。
    """
    _ensure_local(request)
    from ....comate import billing

    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001 - 非法 JSON 统一成客户端错误
        raise HTTPException(status_code=400, detail={"error": {"message": "请求必须是 JSON"}}) from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail={"error": {"message": "请求必须是 JSON 对象"}})
    cookie = body.get("cookie")
    if cookie is not None and not isinstance(cookie, str):
        raise HTTPException(status_code=400, detail={"error": {"message": "cookie 必须是字符串"}})
    try:
        present = await asyncio.to_thread(billing.save_web_cookie, cookie or "")
    except OSError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}}) from exc
    provider = getattr(_channels.get_state(), "providers", {}).get("comate")
    if provider is not None:
        # 余额查询跟着 Cookie 变，旧快照立刻作废。
        provider.clear_quota_cache()
    manager = getattr(_channels.get_state(), "benefits", None)
    if manager is not None:
        manager.invalidate_quota("comate")
    return {**await asyncio.to_thread(_comate_status), "present": present}


@app.get("/ui/api/comate/account")
async def ui_comate_account(request: Request):
    """Comate 单账号状态：纯本地读取，不触网、不返回 License。"""
    _ensure_local(request)
    return await asyncio.to_thread(_comate_status)


@app.post("/ui/api/comate/account")
async def ui_comate_account_import(request: Request):
    """导入从官方客户端合法取得的 License；本接口本身不冒充 OAuth 登录。"""
    _ensure_local(request)
    from ....comate import credentials

    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001 - 非法 JSON 统一成客户端错误
        raise HTTPException(status_code=400, detail={"error": {"message": "请求必须是 JSON"}}) from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail={"error": {"message": "请求必须是 JSON 对象"}})
    try:
        ref = await asyncio.to_thread(
            credentials.save_license, body.get("license"), body.get("display_name", ""))
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}}) from exc
    provider = getattr(_channels.get_state(), "providers", {}).get("comate")
    if provider is not None:
        # 新账号加入不应打断旧账号的会话；旧目录继续保留并作为可用模型。
        provider.clear_account(ref.id)
    return {**await asyncio.to_thread(_comate_status),
            "account_id": ref.id, "display_name": ref.display_name,
            "account": {"id": ref.id, "name": ref.display_name}}


@app.delete("/ui/api/comate/account")
async def ui_comate_account_delete(request: Request):
    _ensure_local(request)
    from ....comate import credentials

    body = await request.json()
    account_id = body.get("id") if isinstance(body, dict) else None
    if not isinstance(account_id, str) or not account_id.strip():
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少账号 id"}})
    if not await asyncio.to_thread(credentials.delete_license, account_id.strip()):
        raise HTTPException(status_code=404, detail={"error": {"message": "账号不存在"}})
    provider = getattr(_channels.get_state(), "providers", {}).get("comate")
    if provider is not None:
        provider.clear_account(account_id.strip())
    return await asyncio.to_thread(_comate_status)


@app.post("/ui/api/comate/accounts/order")
async def ui_comate_accounts_order(request: Request):
    _invalidate_quota_cache("comate")
    _ensure_local(request)
    from ....comate import credentials

    body = await request.json()
    ids = body.get("ids") if isinstance(body, dict) else None
    if not isinstance(ids, list) or not all(isinstance(v, str) for v in ids):
        raise HTTPException(status_code=400, detail={"error": {"message": "ids 必须是账号 id 列表"}})
    try:
        await asyncio.to_thread(credentials.reorder_accounts, ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}}) from exc
    return await asyncio.to_thread(_comate_status)


@app.post("/ui/api/comate/accounts/rename")
async def ui_comate_accounts_rename(request: Request):
    _invalidate_quota_cache("comate")
    _ensure_local(request)
    from ....comate import credentials

    body = await request.json()
    if not isinstance(body, dict) or not isinstance(body.get("id"), str):
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少账号 id"}})
    try:
        await asyncio.to_thread(credentials.rename_account, body["id"], str(body.get("alias") or ""))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}}) from exc
    return await asyncio.to_thread(_comate_status)


def _inkstone_reload_accounts() -> dict[str, Any]:
    from ....inkstone import credentials as creds
    provider = getattr(_channels.get_state(), "providers", {}).get("inkstone")
    if provider is not None:
        provider.reload_accounts()
    return creds.accounts_status()



