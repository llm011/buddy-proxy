"""管理 UI：agy-safe 通道（官方未修改 ``agy`` CLI 多 profile 隔离）接口。"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import HTTPException, Request

from buddy_proxy.core.state import app

from .helpers import _ensure_local, _invalidate_after_write, _invalidate_quota_cache, _provider_quota_after_write


def _status_payload() -> dict[str, Any]:
    from buddy_proxy.agy_safe import cli, local_switch, profiles

    payload = profiles.accounts_status()
    payload["agy_bin"] = cli.resolve_agy_bin() or ""
    payload["has_binary"] = bool(payload["agy_bin"])
    local_switch.annotate_accounts_local_status(payload)
    return payload


@app.get("/ui/api/agy-safe/accounts")
async def ui_agy_safe_accounts(request: Request):
    """agy-safe 全部 profile 状态（纯本地，不含任何 token / Keychain 信息）。"""
    _ensure_local(request)
    return await asyncio.to_thread(_status_payload)


@app.post("/ui/api/agy-safe/accounts/create")
async def ui_agy_safe_accounts_create(request: Request):
    """新建一个空隔离 profile 目录。"""
    _invalidate_after_write("agy-safe")
    _ensure_local(request)
    from buddy_proxy.agy_safe import profiles

    body = await request.json() if await request.body() else {}
    alias = str((body or {}).get("alias") or "").strip()
    try:
        prof = await asyncio.to_thread(profiles.create_account, alias=alias)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}}) from exc
    return {"ok": True, "account": prof.to_dict(), **_status_payload()}


@app.post("/ui/api/agy-safe/accounts/login/start")
async def ui_agy_safe_login_start(request: Request):
    """启动隔离的 ``agy --no-server login --no-browser`` 并返回授权 URL。"""
    _ensure_local(request)
    from buddy_proxy.agy_safe import cli

    body = await request.json() if await request.body() else {}
    account_id = str((body or {}).get("id") or "").strip() or None
    alias = str((body or {}).get("alias") or "").strip()
    try:
        result = await asyncio.to_thread(cli.login_manager().start, account_id, alias=alias)
    except cli.AgyCliError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"error": {"message": str(exc), "type": exc.kind}}) from exc
    return result


@app.post("/ui/api/agy-safe/accounts/login/submit")
async def ui_agy_safe_login_submit(request: Request):
    """向挂起的 ``agy login --no-browser`` 子进程回填授权码或完整回调 URL。"""
    _ensure_local(request)
    from buddy_proxy.agy_safe import cli

    body = await request.json() if await request.body() else {}
    session_id = str((body or {}).get("session_id") or "").strip()
    code = str((body or {}).get("code") or "").strip()
    try:
        result = await asyncio.to_thread(cli.login_manager().submit_code, session_id, code)
    except cli.AgyCliError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"error": {"message": str(exc), "type": exc.kind}}) from exc
    _invalidate_quota_cache("agy-safe")
    return {**result, "accounts": (await asyncio.to_thread(_status_payload))["accounts"]}


@app.post("/ui/api/agy-safe/accounts/login/cancel")
async def ui_agy_safe_login_cancel(request: Request):
    """取消并清理挂起的登录子进程。"""
    _ensure_local(request)
    from buddy_proxy.agy_safe import cli

    body = await request.json() if await request.body() else {}
    session_id = str((body or {}).get("session_id") or "").strip()
    cancelled = await asyncio.to_thread(cli.login_manager().cancel, session_id)
    return {"ok": True, "cancelled": cancelled}


@app.post("/ui/api/agy-safe/accounts/status")
async def ui_agy_safe_accounts_status(request: Request):
    """对指定或全部 profile 执行 ``agy --no-server login --status``。"""
    _ensure_local(request)
    from buddy_proxy.agy_safe import cli, profiles

    body = await request.json() if await request.body() else {}
    target_id = str((body or {}).get("id") or "").strip() or None
    targets = [profiles.get_account(target_id)] if target_id else [
        p for p in profiles.list_accounts() if p.last_login_ok is not None
    ]
    targets = [t for t in targets if t is not None]
    results = []
    for prof in targets:
        try:
            r = await asyncio.to_thread(cli.check_login_status, prof.id)
            results.append({"id": prof.id, **r})
        except cli.AgyCliError as exc:
            results.append({"id": prof.id, "ok": False, "signed_in": False, "message": str(exc)[:200]})
    _invalidate_quota_cache("agy-safe")
    return {"ok": True, "results": results, **(await asyncio.to_thread(_status_payload))}


@app.post("/ui/api/agy-safe/accounts/order")
async def ui_agy_safe_accounts_order(request: Request):
    """调整 agy-safe 账号顺位。"""
    _invalidate_after_write("agy-safe")
    _ensure_local(request)
    from buddy_proxy.agy_safe import profiles

    body = await request.json()
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise HTTPException(status_code=400, detail={"error": {"message": "ids 必须是账号 id 的字符串数组"}})
    try:
        await asyncio.to_thread(profiles.reorder_accounts, ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}}) from exc
    status = await asyncio.to_thread(_status_payload)
    quota = await _provider_quota_after_write("agy-safe", refresh=True)
    if quota:
        status["quota"] = quota
    return status


@app.post("/ui/api/agy-safe/accounts/rename")
async def ui_agy_safe_accounts_rename(request: Request):
    """重命名或编辑 agy-safe profile 的本地别名 / 套餐信息。"""
    _invalidate_after_write("agy-safe")
    _ensure_local(request)
    from buddy_proxy.agy_safe import profiles

    body = await request.json()
    aid = body.get("id")
    if not isinstance(aid, str) or not aid.strip():
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 id"}})
    has_alias = "alias" in body
    has_tier = "tier" in body
    if not has_alias and not has_tier:
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 alias 或 tier"}})
    alias_val: str | None = None
    tier_val: str | None = None
    if has_alias:
        alias = body.get("alias")
        if not isinstance(alias, str):
            raise HTTPException(status_code=400, detail={"error": {"message": "alias 必须是字符串"}})
        alias_val = alias.strip()
        if len(alias_val) > 64:
            raise HTTPException(status_code=400, detail={"error": {"message": "别名过长（≤64 字符）"}})
    if has_tier:
        tier = body.get("tier")
        if tier is not None and not isinstance(tier, str):
            raise HTTPException(status_code=400, detail={"error": {"message": "tier 必须是字符串"}})
        tier_val = (tier or "").strip()
        if len(tier_val) > 64:
            raise HTTPException(status_code=400, detail={"error": {"message": "套餐名称过长（≤64 字符）"}})
    try:
        if alias_val is not None:
            await asyncio.to_thread(profiles.rename_account, aid.strip(), alias_val)
        if tier_val is not None:
            await asyncio.to_thread(profiles.update_tier, aid.strip(), tier_val, manual=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}}) from exc
    return await asyncio.to_thread(_status_payload)


@app.post("/ui/api/agy-safe/accounts/tier")
async def ui_agy_safe_accounts_tier(request: Request):
    """手动设置或清空 agy-safe profile 的套餐信息（清空恢复自动识别）。"""
    _invalidate_after_write("agy-safe")
    _ensure_local(request)
    from buddy_proxy.agy_safe import profiles

    body = await request.json()
    aid = body.get("id")
    tier = body.get("tier")
    if not isinstance(aid, str) or not aid.strip() or (tier is not None and not isinstance(tier, str)):
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 id 或 tier 类型无效"}})
    try:
        await asyncio.to_thread(profiles.update_tier, aid.strip(), tier or "", manual=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}}) from exc
    return await asyncio.to_thread(_status_payload)


@app.post("/ui/api/agy-safe/accounts/delete")
async def ui_agy_safe_accounts_delete(request: Request):
    """删除一个 agy-safe profile（索引条目 + 隔离目录）。"""
    _invalidate_after_write("agy-safe")
    _ensure_local(request)
    from buddy_proxy.agy_safe import profiles

    body = await request.json()
    aid = str((body or {}).get("id") or "").strip()
    if not aid:
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 id"}})
    removed = await asyncio.to_thread(profiles.delete_account, aid)
    if not removed:
        raise HTTPException(status_code=404, detail={"error": {"message": f"账号不存在: {aid}"}})
    return await asyncio.to_thread(_status_payload)


@app.post("/ui/api/agy-safe/accounts/switch-local")
async def ui_agy_safe_accounts_switch_local(request: Request):
    """将指定已登录 agy-safe profile 设为本机 Orca / agy 当前全局账号。"""
    _ensure_local(request)
    from buddy_proxy.agy_safe import local_switch

    body = await request.json() if await request.body() else {}
    aid = (body or {}).get("id")
    if not isinstance(aid, str) or not aid.strip():
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 id"}})
    try:
        result = await asyncio.to_thread(local_switch.switch_local_account, aid.strip())
    except local_switch.LocalSwitchError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"error": {"message": str(exc), "type": exc.kind}},
        ) from exc
    return {**result, **(await asyncio.to_thread(_status_payload))}


@app.post("/ui/api/agy-safe/models/refresh")
async def ui_agy_safe_models_refresh(request: Request):
    """从已登录 profile 调用 ``agy --no-server models`` 刷新模型缓存。"""
    _ensure_local(request)
    from buddy_proxy.agy_safe import cli
    from buddy_proxy.agy_safe.provider import AgySafeProvider
    from .. import channels as _channels

    body = await request.json() if await request.body() else {}
    account_id = str((body or {}).get("id") or "").strip() or None
    try:
        state = _channels.get_state()
        prov = (getattr(state, "providers", None) or {}).get("agy-safe") or AgySafeProvider()
    except Exception:  # noqa: BLE001
        prov = AgySafeProvider()
    try:
        models = await asyncio.to_thread(prov.refresh_models, account_id)
    except cli.AgyCliError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"error": {"message": str(exc), "type": exc.kind}}) from exc
    return {"ok": True, "count": len(models), "models": models}
