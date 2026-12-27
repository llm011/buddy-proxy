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

from .helpers import _ensure_local, _invalidate_quota_cache, _provider_quota_after_write

from .. import channels as _channels


def _accounts_payload() -> dict[str, Any]:
    """账号池的 UI 视图：脱敏 + 剩余有效期 + 冷却/失效状态（绝不回 cookie）。

    字段形状对齐其它多账号通道（``label`` = 显示名，``alias`` = 用户备注名，
    ``nickname`` = passport 官方昵称），供 ``benefits_accounts.js`` 标准模板
    组件（✎ 改名 / ✅ 别名显示 / 下线）直接复用。
    """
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
            "alias": acc.alias or "",
            "nickname": acc.nickname or "",
            "label": acc.display_name,
            "name": acc.display_name,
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
    """一键从本机豆包桌面端导入全部已登录账号（x-tt-multi-sids）。

    可选 ``{"cdp": true}`` 从运行中的豆包桌面端 CDP 一次性补全设备 cookie；
    纯 HTTP 渠道默认 **不碰 CDP**（``cdp`` 缺省即 false），需要时由调用方显式传 true。
    """
    _ensure_local(request)
    from buddy_proxy.doubaowork import credentials

    body = await request.json() if await _has_body(request) else {}
    use_cdp = bool(body.get("cdp", False)) if isinstance(body, dict) else False
    cdp = await asyncio.to_thread(credentials._cdp_export_cookies) if use_cdp else []
    result = await asyncio.to_thread(credentials.import_from_local_state, cdp_cookies=cdp or None)
    _invalidate_quota_cache("doubaowork")
    return {**result, "accounts": _accounts_payload()}


@app.post("/ui/api/doubaowork/accounts/order")
async def ui_doubaowork_accounts_order(request: Request):
    """调整 doubaowork 账号的 failover 顺位（完整 id 顺序列表，第 1 个最优先）。"""
    _invalidate_quota_cache("doubaowork")
    _ensure_local(request)
    from buddy_proxy.doubaowork import credentials

    body = await request.json()
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise HTTPException(status_code=400, detail={"error": {
            "message": "ids 必须是账号 id 的字符串数组"}})
    try:
        await asyncio.to_thread(credentials.reorder_accounts, ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}})
    return {**_accounts_payload(), "ok": True}


@app.post("/ui/api/doubaowork/accounts/rename")
async def ui_doubaowork_accounts_rename(request: Request):
    """改 doubaowork 账号的自定义显示名（``alias``；只改显示名，不动凭据）。

    空串 = 恢复默认显示名（昵称/尾号）。写入 ``alias`` 字段，passport 昵称
    只写 ``nickname``，不会互相覆盖。
    """
    _invalidate_quota_cache("doubaowork")
    _ensure_local(request)
    from buddy_proxy.doubaowork import credentials

    body = await request.json()
    aid, alias = body.get("id"), body.get("alias")
    if not isinstance(aid, str) or not aid.strip() or not isinstance(alias, str):
        raise HTTPException(status_code=400, detail={"error": {
            "message": "缺少 id 或 alias（要改的账号 id 与新别名）"}})
    if len(alias.strip()) > 64:
        raise HTTPException(status_code=400, detail={"error": {
            "message": "别名过长（≤64 字符）"}})
    try:
        await asyncio.to_thread(credentials.rename_account, aid.strip(), alias)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail={"error": {"message": str(exc)}})
    return {**_accounts_payload(), "ok": True}


@app.post("/ui/api/doubaowork/accounts/refresh-nicknames")
async def ui_doubaowork_accounts_refresh_nicknames(request: Request):
    """并发重拉所有可用（未失效/未过期）账号的 passport 昵称。

    失败逐个如实返回在 ``failed`` 里，不覆盖已有昵称，也不动用户别名。
    """
    _ensure_local(request)
    from buddy_proxy.doubaowork import credentials

    result = await asyncio.to_thread(credentials.refresh_all_nicknames)
    _invalidate_quota_cache("doubaowork")
    return {
        "ok": True,
        "updated": result.get("updated") or [],
        "failed": result.get("failed") or [],
        "accounts": _accounts_payload(),
    }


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
    _invalidate_quota_cache("doubaowork")
    _ensure_local(request)
    from buddy_proxy.doubaowork import credentials

    body = await request.json()
    uid = str(body.get("id") or body.get("uid") or "").strip()
    if not uid:
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 id"}})
    removed = await asyncio.to_thread(credentials.delete_account, uid)
    if not removed:
        raise HTTPException(status_code=404, detail={"error": {"message": f"账号不存在: {uid[-6:]}"}})
    # 删号本身是本地磁盘操作，毫秒级完成；不要在这里同步 await 上游 overview
    # 重拉（单号超时可达 20s），否则浏览器先超时、前端误报「删除失败」，随后
    # 额度快照迟到还会触发整页 refreshAll 刷出一串 /accounts 请求。
    # 只作废本地缓存，让下一轮常规轮询异步刷新额度即可。
    return {"ok": True, "id": uid, "accounts": _accounts_payload()}


async def _quota_after_write() -> dict[str, Any]:
    """写操作（delete）后顺带回查一次本通道额度快照（带 ``quota`` 体供前端重绘）。

    失败/未初始化返回空 dict（不挡写操作）。
    """
    try:
        entry = await _provider_quota_after_write("doubaowork", refresh=True)
    except Exception:  # noqa: BLE001
        return {}
    return entry or {}


async def _has_body(request: Request) -> bool:
    try:
        raw = await request.body()
    except Exception:  # noqa: BLE001
        return False
    return bool(raw and raw.strip())


@app.get("/ui/api/doubaowork/usage-logs")
async def ui_doubaowork_usage_logs(request: Request):
    """拉取豆包工作官方「额度消耗明细」（``/alice/commerce/usage/timeline/``，cursor 分页）。"""
    _ensure_local(request)
    from buddy_proxy.doubaowork import credentials, usage_logs

    aid = request.query_params.get("id", "").strip()
    if not aid:
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 id（账号 id）"}})
    acc = credentials.load_account(aid)
    if acc is None:
        raise HTTPException(status_code=404, detail={"error": {"message": "账号不存在"}})
    page_size = min(100, max(1, int(request.query_params.get("page_size") or 30)))
    cursor = request.query_params.get("cursor", "") or ""
    try:
        return await asyncio.to_thread(usage_logs.fetch_usage_logs, acc,
                                       cursor=cursor, page_size=page_size)
    except Exception as exc:
        raise HTTPException(status_code=502, detail={"error": {"message": f"查询豆包官方明细失败：{type(exc).__name__}: {str(exc)[:160]}"}})
