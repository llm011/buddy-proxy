"""管理 UI：raccoon 通道管理接口。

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


def _raccoon_probe_state(account_id: str) -> str:
    """用**一个极小请求**探该账号上游真实状态；返回 ``ok`` 或错误摘要。

    刻意用 ``max_tokens=1`` + 最短 prompt：只为看状态码，尽量少花额度。
    任何异常都当成「不确定」返回，调用方据此拒绝清冷却（宁可白等，也不
    因为探测失败就把一个仍在封着的号放出来重打）。
    """
    try:
        from ....raccoon.credentials import ensure_account_token
        from ....raccoon.login import endpoint
        from ....raccoon.upstream import CHAT_PATH, build_headers
        from ....core import net as core_net
        from ....raccoon import devices

        token, _cred = ensure_account_token(account_id)
        headers = build_headers(token, devices.client_id_for(account_id))
        headers["Accept"] = "application/json"
        payload = {
            "model": "sn-deepseek-v4-1-flash-1017",
            "stream": False,
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "hi"}],
        }
        with core_net.client(timeout=30) as c:
            resp = c.post(f"{endpoint()}{CHAT_PATH}", headers=headers, json=payload)
        if resp.status_code == 200:
            return "ok"
        text = resp.text[:200]
        for code in ("200109", "200108"):
            if code in text:
                return code
        return f"HTTP {resp.status_code}"
    except Exception as exc:  # noqa: BLE001 - 探不到就不清
        return f"探测失败: {str(exc)[:80]}"


@app.get("/ui/api/raccoon/usage-logs")
async def ui_raccoon_usage_logs(request: Request):
    """拉取小浣熊官方积分消耗流水（``/api/web/points/v2/bills?type=expense``）。

    与 trae 一样**只展示不回写**：expense 流水是**会话/任务级**（biz_id 是会话
    级聚合 id），不是我们日志的请求级，1:1 认领会重复。流水本身也不带模型名与
    用户 prompt（只有 event_name / client_type），所以预览列显示事件名。

    上游用 **cursor 分页**（``has_more`` / ``next_cursor``，无 total），前端按
    前后翻页（不跳页）。查询参数：``id``（必填）、``page_size``（默认 30，上限
    100）、``cursor``（下一页游标，缺省=首页）。
    """
    _ensure_local(request)
    aid = request.query_params.get("id", "").strip()
    if not aid:
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "缺少 id（账号 id）"}})
    page_size = _query_int(request, "page_size", 30, maximum=100)
    cursor = request.query_params.get("cursor", "") or None

    try:
        from ....raccoon import credentials as creds
        from ....raccoon import devices as rdevices
        from ....raccoon import login as rlogin
        from ....raccoon.upstream import BILLS_PATH, build_headers, parse_usage_logs
        from buddy_proxy.core import net as core_net
    except Exception:
        raise HTTPException(status_code=503, detail={"error": {"message": "raccoon 通道不可用"}})

    def _fetch() -> dict[str, Any]:
        token, _cred = creds.ensure_account_token(aid)
        # 设备身份只有 devices 一个来源：cred 里的 device_id 是历史混合字段，
        # 可能是 58 字符的上游记录 id，发出去会让这次只读查询被当成陌生设备。
        device_id = rdevices.client_id_for(aid)
        params: dict[str, Any] = {"paging.limit": page_size, "type": "expense"}
        if cursor:
            params["cursor"] = cursor
        headers = build_headers(token, device_id)
        headers["Accept"] = "application/json"
        with core_net.client(timeout=20) as c:
            resp = c.get(f"{rlogin.endpoint()}{BILLS_PATH}", headers=headers, params=params)
        if resp.status_code >= 400:
            raise RuntimeError(f"raccoon bills HTTP {resp.status_code}")
        rows, has_more, next_cursor = parse_usage_logs(resp.json())
        return {"rows": rows, "currency": "credits",
                "page_size": page_size, "has_more": has_more,
                "next_cursor": next_cursor, "cursor": cursor}

    try:
        return await asyncio.to_thread(_fetch)
    except Exception as exc:
        return {"error": str(exc)[:400], "rows": [], "page_size": page_size,
                "has_more": False}



@app.get("/ui/api/raccoon/accounts")
async def ui_raccoon_accounts(request: Request):
    """raccoon 各账号本地凭据/冷却状态（纯本地，不触网，不含秘密）。

    每条带 ``auto_renew``：有手机号+密码 = True，表示 token 过期会自动重新
    登录；False 则到期后需要用户重新导入。面板据此显示不同提示。
    """
    _ensure_local(request)
    try:
        from ....raccoon import failover
    except Exception:
        raise HTTPException(status_code=503,
                            detail={"error": {"message": "raccoon 通道不可用"}})
    status = await asyncio.to_thread(failover.accounts_status)
    # 桌面客户端登录态是否可用（只读探测，供「从桌面端导入」按钮显隐）
    try:
        from ....raccoon.login import desktop_auth_path

        status["desktop_available"] = desktop_auth_path() is not None
    except Exception:  # noqa: BLE001 - 探测失败不影响面板
        status["desktop_available"] = False
    return status


@app.post("/ui/api/raccoon/accounts/import")
async def ui_raccoon_accounts_import(request: Request):
    """导入一个 raccoon 账号。支持三种输入：

    * ``{"session": "<xhx_token 或整段 cookie>"}`` —— 粘会话；
    * ``{"phone": "...", "password": "..."}`` —— 手机号+密码（可自动续期）；
    * ``{"from_desktop": true}`` —— 读本机桌面客户端登录态（只读）。

    ``password`` 加密落盘、不回显、不导出（见 ``raccoon.login``）。
    """
    _ensure_local(request)
    try:
        from ....raccoon import login as raccoon_login
        from ....raccoon.credentials import AuthError
    except Exception:
        raise HTTPException(status_code=503,
                            detail={"error": {"message": "raccoon 通道不可用"}})
    body = await request.json()
    from_desktop = bool(body.get("from_desktop"))
    session = str(body.get("session") or "").strip()
    phone = str(body.get("phone") or "").strip()
    password = str(body.get("password") or "")

    try:
        if from_desktop:
            data = await asyncio.to_thread(raccoon_login.read_desktop_auth)
            if not data:
                raise HTTPException(status_code=400, detail={"error": {
                    "message": "没找到本机小浣熊桌面客户端的登录态"
                               "（请先在客户端登录，或改用粘 token / 手机号密码）"}})
            token = raccoon_login._parse_session_blob(json.dumps(data, ensure_ascii=False))
            if not token:
                raise HTTPException(status_code=400, detail={"error": {
                    "message": "桌面端登录态里没有可用的会话 token"}})
            ref = await asyncio.to_thread(raccoon_login.import_session, token)
        elif phone and password:
            result = await asyncio.to_thread(
                raccoon_login.login_with_password, phone, password)
            token = result["access_token"]
            info = await asyncio.to_thread(raccoon_login.fetch_user_info, token)
            nick = str(info.get("nickname") or info.get("screen_name") or "").strip()
            ref = await asyncio.to_thread(
                raccoon_login.import_session, token,
                phone=phone, password=password, nickname=nick or phone)
        elif session:
            ref = await asyncio.to_thread(raccoon_login.import_session, session)
        else:
            raise HTTPException(status_code=400, detail={"error": {
                "message": "请提供 session（xhx_token）、phone+password，"
                           "或 from_desktop=true"}})
    except AuthError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}})

    from ....raccoon import failover

    status = await asyncio.to_thread(failover.accounts_status)
    status["imported"] = {"id": ref.id, "name": ref.name or ref.id}
    return status


@app.post("/ui/api/raccoon/accounts/clear-cooldown")
async def ui_raccoon_accounts_clear_cooldown(request: Request):
    """手动解除账号冷却（管理页「解除冷却」按钮）。

    ``{"id": "<账号 id>"}`` 解除单个；``{"id": "*"}`` 解除全部可解除的。

    ## 为什么要 ``verify`` 参数，默认先探一次上游

    本地冷却只是**我们自己的记账**，它和上游是否真的解封是两件事：

    * 冷却剩余 3h，但上游其实早就解了 → 白等（这是用户抱怨的场景）
    * 冷却已过期，但上游仍封着 → 清了立刻重试，而**重试本身会被算作新的
      「异常调用」**，等于自己把封禁续上（2026-11-30 实测：连续几次 bind 就把
      账号打成 200109）

    所以默认 ``verify=true``：先发一个**极小**的 chat 请求（``max_tokens=1``）
    探真实状态，200 才清。探到 429/200108/200109 就不清，并把上游原文回给前端
    ——用户能看到「不是本地记错了，是真的还在封」。

    传 ``verify=false`` 才无条件清（排障用）。
    """
    _ensure_local(request)
    try:
        from ....raccoon import credentials as creds
        from ....raccoon import failover
    except Exception:
        raise HTTPException(status_code=503,
                            detail={"error": {"message": "raccoon 通道不可用"}})

    body = await request.json() if await request.body() else {}
    target = str((body or {}).get("id") or "").strip()
    verify = bool((body or {}).get("verify", True))
    if not target:
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "缺少 id"}})

    accounts = await asyncio.to_thread(creds.list_accounts)
    if target == "*":
        ids = [a.id for a in accounts if failover.cooldown_left(a.id)[0] > 0]
    else:
        if target not in {a.id for a in accounts}:
            raise HTTPException(status_code=404,
                                detail={"error": {"message": f"账号不存在: {target}"}})
        ids = [target]

    cleared: list[str] = []
    still_blocked: list[dict[str, str]] = []
    for aid in ids:
        if verify:
            state = await asyncio.to_thread(_raccoon_probe_state, aid)
            if state != "ok":
                still_blocked.append({"id": aid, "state": state})
                continue
        await asyncio.to_thread(failover.clear_cooldown, aid)
        cleared.append(aid)

    status = await asyncio.to_thread(failover.accounts_status)
    status["cleared"] = cleared
    status["still_blocked"] = still_blocked
    return status


def _raccoon_probe_state(account_id: str) -> str:
    """用**一个极小请求**探该账号上游真实状态；返回 ``ok`` 或错误摘要。

    刻意用 ``max_tokens=1`` + 最短 prompt：只为看状态码，尽量少花额度。
    任何异常都当成「不确定」返回，调用方据此拒绝清冷却（宁可白等，也不
    因为探测失败就把一个仍在封着的号放出来重打）。
    """
    try:
        from ....raccoon.credentials import ensure_account_token
        from ....raccoon.login import endpoint
        from ....raccoon.upstream import CHAT_PATH, build_headers
        from ....core import net as core_net
        from ....raccoon import devices

        token, _cred = ensure_account_token(account_id)
        headers = build_headers(token, devices.client_id_for(account_id))
        headers["Accept"] = "application/json"
        payload = {
            "model": "sn-deepseek-v4-1-flash-1017",
            "stream": False,
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "hi"}],
        }
        with core_net.client(timeout=30) as c:
            resp = c.post(f"{endpoint()}{CHAT_PATH}", headers=headers, json=payload)
        if resp.status_code == 200:
            return "ok"
        text = resp.text[:200]
        for code in ("200109", "200108"):
            if code in text:
                return code
        return f"HTTP {resp.status_code}"
    except Exception as exc:  # noqa: BLE001 - 探不到就不清
        return f"探测失败: {str(exc)[:80]}"


@app.post("/ui/api/raccoon/accounts/order")
async def ui_raccoon_accounts_order(request: Request):
    """调整 raccoon 账号的 failover 顺位（管理页上移/下移按钮）。"""
    _invalidate_quota_cache("raccoon")
    _ensure_local(request)
    try:
        from ....raccoon import credentials as creds
    except Exception:
        raise HTTPException(status_code=503,
                            detail={"error": {"message": "raccoon 通道不可用"}})
    body = await request.json()
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise HTTPException(status_code=400, detail={
            "error": {"message": "缺少 ids（账号 id 的完整顺序列表）"}})
    try:
        await asyncio.to_thread(creds.reorder_accounts, ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}})
    from ....raccoon import failover

    return await asyncio.to_thread(failover.accounts_status)


@app.post("/ui/api/raccoon/accounts/delete")
async def ui_raccoon_accounts_delete(request: Request):
    """删除一个 raccoon 账号（索引条目 + cred 文件 + 冷却标记）。"""
    _invalidate_quota_cache("raccoon")
    _ensure_local(request)
    try:
        from ....raccoon import credentials as creds
    except Exception:
        raise HTTPException(status_code=503,
                            detail={"error": {"message": "raccoon 通道不可用"}})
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
    from ....raccoon import failover

    await asyncio.to_thread(failover.clear_cooldown, aid)
    return await asyncio.to_thread(failover.accounts_status)


@app.post("/ui/api/raccoon/accounts/rename")
async def ui_raccoon_accounts_rename(request: Request):
    """改一个 raccoon 账号的本地别名（管理页 ✎）。"""
    _invalidate_quota_cache("raccoon")
    _ensure_local(request)
    try:
        from ....raccoon import credentials as creds
    except Exception:
        raise HTTPException(status_code=503,
                            detail={"error": {"message": "raccoon 通道不可用"}})
    body = await request.json()
    aid = str(body.get("id") or "").strip()
    alias = str(body.get("alias") or "").strip()
    if not aid:
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "缺少 id"}})
    try:
        await asyncio.to_thread(creds.rename_account, aid, alias)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}})
    from ....raccoon import failover

    return await asyncio.to_thread(failover.accounts_status)


@app.post("/ui/api/raccoon/accounts/change-password")
async def ui_raccoon_accounts_change_password(request: Request):
    """改一个 raccoon 账号的上游密码（管理页「改密码」按钮）。

    ``{"id": "<账号id>", "new_password": "<可选；留空则自动生成随机密码>"}``。
    成功后在响应里带 ``new_password`` **明文一次**（前端弹窗展示），
    网关不落明文文件——之后只有「再改一次」能拿到新密码。

    改密→重登→落盘是原子的（见 ``raccoon.login.change_password``）。
    """
    _ensure_local(request)
    try:
        from ....raccoon import login as raccoon_login
        from ....raccoon.credentials import AuthError
    except Exception:
        raise HTTPException(status_code=503,
                            detail={"error": {"message": "raccoon 通道不可用"}})
    body = await request.json()
    aid = str(body.get("id") or "").strip()
    new_password = str(body.get("new_password") or "")
    if not aid:
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 id"}})
    try:
        result = await asyncio.to_thread(
            raccoon_login.change_password, aid, new_password)
    except AuthError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}})
    from ....raccoon import failover

    status = await asyncio.to_thread(failover.accounts_status)
    # 新密码只经这一次响应交给前端展示，不写日志、不落明文文件。
    status["password_changed"] = {"id": aid, "new_password": result["password"]}
    return status


@app.post("/ui/api/raccoon/accounts/relogin")
async def ui_raccoon_accounts_relogin(request: Request):
    """用落盘的手机号+密码强制重新登录一个账号（手动续期按钮）。

    正常路径不需要它——token 过期时转发会自动重登。这个入口给「想立刻
    刷新」或「自动重登失败后手动再试一次」用。
    """
    _ensure_local(request)
    try:
        from ....raccoon import login as raccoon_login
        from ....raccoon.credentials import AuthError
    except Exception:
        raise HTTPException(status_code=503,
                            detail={"error": {"message": "raccoon 通道不可用"}})
    body = await request.json()
    aid = str(body.get("id") or "").strip()
    if not aid:
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 id"}})
    try:
        await asyncio.to_thread(raccoon_login.relogin_account, aid)
    except AuthError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}})
    from ....raccoon import failover

    await asyncio.to_thread(failover.clear_cooldown, aid)
    return await asyncio.to_thread(failover.accounts_status)



