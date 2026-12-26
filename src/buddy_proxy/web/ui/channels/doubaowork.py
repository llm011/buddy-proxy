"""管理 UI：豆包工作（doubaowork）纯 HTTP 渠道的账号接口。

与其它通道一致：``GET /ui/api/doubaowork/accounts`` 返回本地账号池状态（不含
cookie），``POST /ui/api/doubaowork/accounts/import-local`` 一键从本机豆包桌面端
导入（可选从运行中的 CDP 补全设备 cookie），``POST /ui/api/doubaowork/accounts/import``
手工导入 Cookie 串，``POST /ui/api/doubaowork/accounts/delete`` 删除账号。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from fastapi import HTTPException, Request

from buddy_proxy.core.state import app

from .helpers import _ensure_local, _invalidate_quota_cache

from .. import channels as _channels


def _mask(uid: str) -> str:
    return uid[-6:] if len(uid) > 6 else uid


def _accounts_payload() -> dict[str, Any]:
    """账号池的 UI 视图：脱敏 + 剩余有效期 + 冷却/失效状态（绝不回 cookie）。"""
    from buddy_proxy.doubaowork import credentials

    now = time.time()
    items: list[dict[str, Any]] = []
    for i, acc in enumerate(credentials.list_accounts()):
        status = "ok"
        reason = acc.disabled_reason or ""
        if acc.disabled:
            status = "disabled"
        elif acc.expired:
            status = "expired"
            reason = "expired"
        elif acc.cooldown_until and acc.cooldown_until > now:
            status = "cooling"
            reason = acc.disabled_reason or "rate_limited"
        items.append({
            "id": acc.uid,
            "uid": acc.uid,
            "name": acc.nickname or f"豆包工作 #{_mask(acc.uid)}",
            "index": i + 1,
            "status": status,
            "reason": reason,
            "disabled": acc.disabled,
            "expires_at": acc.expires_at or None,
            "days_left": acc.days_left,
            "cooling_until": acc.cooldown_until or None,
            "source": acc.source,
            "has_device_cookie": bool(acc.extra),
        })
    usable = sum(1 for it in items if it["status"] == "ok")
    return {"enabled": bool(items), "accounts": items, "usable": usable}


@app.get("/ui/api/doubaowork/accounts")
async def ui_doubaowork_accounts(request: Request):
    """豆包工作（纯 HTTP）账号池状态（纯本地读取，不含 cookie）。"""
    _ensure_local(request)
    return await asyncio.to_thread(_accounts_payload)


@app.post("/ui/api/doubaowork/accounts/import-local")
async def ui_doubaowork_import_local(request: Request):
    """一键从本机豆包桌面端导入全部已登录账号（x-tt-multi-sids）。"""
    _ensure_local(request)
    from buddy_proxy.doubaowork import credentials

    body = await request.json() if await _has_body(request) else {}
    use_cdp = bool(body.get("cdp", True))
    cdp = await asyncio.to_thread(credentials._cdp_export_cookies) if use_cdp else []
    result = await asyncio.to_thread(credentials.import_from_local_state, cdp_cookies=cdp or None)
    _invalidate_quota_cache("doubaowork")
    return {**result, "accounts": _accounts_payload()}


@app.post("/ui/api/doubaowork/accounts/import")
async def ui_doubaowork_import(request: Request):
    """手工导入一条 Cookie 串（``sessionid=...; ttwid=...``）。"""
    _ensure_local(request)
    from buddy_proxy.doubaowork import credentials

    body = await request.json()
    cookie = str(body.get("cookie") or "").strip()
    uid = str(body.get("uid") or "").strip()
    if not cookie:
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 cookie"}})
    result = await asyncio.to_thread(credentials.import_from_cookie_header, cookie, uid=uid)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail={"error": {"message": result.get("error") or "导入失败"}})
    _invalidate_quota_cache("doubaowork")
    return {**result, "accounts": _accounts_payload()}


@app.post("/ui/api/doubaowork/accounts/delete")
async def ui_doubaowork_accounts_delete(request: Request):
    """删除账号池里的一个账号（uid）。"""
    _ensure_local(request)
    from buddy_proxy.doubaowork import credentials

    body = await request.json()
    uid = str(body.get("id") or body.get("uid") or "").strip()
    if not uid:
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 id"}})
    removed = await asyncio.to_thread(credentials.delete_account, uid)
    if not removed:
        raise HTTPException(status_code=404, detail={"error": {"message": f"账号不存在: {uid[-6:]}"}})
    _invalidate_quota_cache("doubaowork")
    return {"ok": True, "id": uid, "accounts": _accounts_payload()}


async def _has_body(request: Request) -> bool:
    try:
        raw = await request.body()
    except Exception:  # noqa: BLE001
        return False
    return bool(raw and raw.strip())
