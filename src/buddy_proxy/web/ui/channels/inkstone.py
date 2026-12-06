"""管理 UI：inkstone 通道管理接口。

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


def _inkstone_reload_accounts() -> dict[str, Any]:
    from ....inkstone import credentials as creds
    provider = getattr(_channels.get_state(), "providers", {}).get("inkstone")
    if provider is not None:
        provider.reload_accounts()
    return creds.accounts_status()


@app.get("/ui/api/inkstone/accounts")
async def ui_inkstone_accounts(request: Request):
    _ensure_local(request)
    from ....inkstone import credentials as creds
    return await asyncio.to_thread(creds.accounts_status)


@app.post("/ui/api/inkstone/accounts/import")
async def ui_inkstone_accounts_import(request: Request):
    _ensure_local(request)
    from ....inkstone import credentials as creds
    await asyncio.to_thread(creds.import_desktop_sessions)
    # 经 channels 取：测试 monkeypatch channels._inkstone_reload_accounts。
    return {**_channels._inkstone_reload_accounts(), "ok": True}


@app.post("/ui/api/inkstone/accounts/login")
async def ui_inkstone_accounts_login(request: Request):
    _ensure_local(request)
    from ....inkstone import credentials as creds
    from ....inkstone.login import login_with_browser
    try:
        account = await asyncio.to_thread(login_with_browser)
    except creds.AuthError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}}) from exc
    return {**_channels._inkstone_reload_accounts(), "ok": True, "account": account}


@app.post("/ui/api/inkstone/accounts/order")
async def ui_inkstone_accounts_order(request: Request):
    _invalidate_quota_cache("inkstone")
    _ensure_local(request)
    from ....inkstone import credentials as creds
    body = await request.json()
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少完整账号 ids"}})
    try:
        await asyncio.to_thread(creds.reorder_accounts, ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}}) from exc
    return {**_inkstone_reload_accounts(), "ok": True}


@app.post("/ui/api/inkstone/accounts/rename")
async def ui_inkstone_accounts_rename(request: Request):
    _invalidate_quota_cache("inkstone")
    _ensure_local(request)
    from ....inkstone import credentials as creds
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
    return {**_inkstone_reload_accounts(), "ok": True}


@app.post("/ui/api/inkstone/accounts/delete")
async def ui_inkstone_accounts_delete(request: Request):
    _invalidate_quota_cache("inkstone")
    _ensure_local(request)
    from ....inkstone import credentials as creds
    body = await request.json()
    aid = body.get("id")
    if not isinstance(aid, str) or not aid.strip():
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少账号 id"}})
    removed = await asyncio.to_thread(creds.delete_account, aid.strip())
    if not removed:
        raise HTTPException(status_code=404, detail={"error": {"message": "账号不存在"}})
    return {**_inkstone_reload_accounts(), "ok": True}


@app.get("/ui/api/inkstone/usage-logs")
async def ui_inkstone_usage_logs(request: Request):
    """拉取端砚官方积分流水（``/api/tokenplan/v1/credits/transactions``）。

    端砚按 SSO uid 保存多账号快照；``id`` 省略时兼容地读取首个账号。

    ### 这个接口是怎么找到的

    它的错误提示比「404」难缠：不带日期参数时回 **400
    ``field "start_date" is not set``**——不是 404，所以按路径猜一圈
    （``/credits/records`` / ``/credits/usage`` / ``/credits/history`` ...）全是
    404 时很容易误判成「端砚没有流水接口」。真正存在的只有这一个，且
    ``start_date`` / ``end_date`` **都必填**。

    ### 返回粒度

    每一笔带 ``occurred_at`` / ``income_expense_type``（``platform_grant`` 平台
    发放、``consume`` 消费）/ ``credit_delta``（**带符号的字符串**，消费为负）/
    ``model`` / ``request_count`` / ``remark``。所以「哪次调用花了几分」是拿得到
    的，不是只有窗口余额。

    ``request_count`` 很关键：一笔消费行可能是**多次请求的日汇总**（实测
    ``request_count=23`` 配 ``credit_delta=-0.023``），所以「一笔 = 一次调用」
    只在 ``request_count <= 1`` 时成立，前端不能把它当逐次流水来算单次单价。
    """
    _ensure_local(request)
    page = _query_int(request, "page", 1)
    page_size = _query_int(request, "page_size", 30, maximum=100)
    days = _query_int(request, "days", 30, maximum=365)
    kind = (request.query_params.get("kind") or "all").strip().lower()

    try:
        from ....inkstone import credentials as creds
        from ....inkstone import quota as quota_mod
    except Exception:
        raise HTTPException(status_code=503,
                            detail={"error": {"message": "inkstone 通道不可用"}})

    def _fetch() -> dict[str, Any]:
        account_id = (request.query_params.get("id") or "").strip()
        accounts = creds.load_sessions()
        if not accounts:
            raise creds.AuthError("端砚没有可用登录态，请先在桌面端登录并导入")
        account = next((a for a in accounts if a.id == account_id), None) if account_id else accounts[0]
        if account is None:
            raise ValueError("端砚账号不存在或已删除，请刷新账号列表")
        session = account.session
        ledger = quota_mod.fetch_transactions(
            creds.resolve_billing_base_url(),
            session.token,
            session.sso_uid,
            page=page,
            page_size=page_size,
            days=days,
            kind=kind,
        )
        return {
            "rows": ledger["rows"],
            "total": ledger["total"],
            "page": page,
            "page_size": page_size,
            "currency": "credits",
            "kind": ledger["kind"],
            "start_date": ledger["start_date"],
            "end_date": ledger["end_date"],
        }

    try:
        return await asyncio.to_thread(_fetch)
    except Exception as exc:
        return {"error": str(exc)[:400], "rows": [], "total": 0, "page": page,
                "page_size": page_size, "kind": kind}



