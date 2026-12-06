"""管理 UI：runninghub 通道管理接口。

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


def _rh_email_account():
    """挑一个能用的邮箱账号：跳过被标「耗尽」或积分已知为 0 的，其余按 store 顺序。

    2026-11-27 实验定下来的：活动积分是**门槛**（预估 estimatedPoint ≤ 余额才放行），
    过渡币才是实际付的。所以选号看积分有没有，不按积分多少重排——顺序是用户排的，
    只跳过明确不能用的，不动相对次序。被 414/605/821 拒过的号已被挪到最后。
    """
    from ....runninghub import store as rh_store

    accounts = [a for a in rh_store.get_active_accounts() if a.get("email") and a.get("password")]
    if not accounts:
        # 全军覆没时区分「没导入过」和「导入了但全被封」——后者说清原因，
        # 否则用户会以为要重新导入（其实导入了也没用）
        banned = [a for a in rh_store.list_accounts() if a.get("banned")]
        if banned:
            raise HTTPException(status_code=403, detail={"error": {
                "message": f"所有 {len(banned)} 个邮箱账号都已被平台封禁，无法站内运行；请申诉解封或换号"
            }})
        raise HTTPException(status_code=400, detail={"error": {"message": "请先导入一个 RunningHub 邮箱账号（需要账号密码才能走站内运行）"}})

    def _pts(a: dict) -> float:
        try:
            return float((a.get("account_info") or {}).get("activityPoints") or 0)
        except (TypeError, ValueError):
            return 0.0

    def _depleted(a: dict) -> bool:
        return bool((a.get("account_info") or {}).get("depletedAt"))

    usable = [a for a in accounts if not _depleted(a) and _pts(a) > 0]
    if usable:
        return usable[0]  # store 里的顺序（用户排过 / 耗尽的已被挪到最后）
    # 全都耗尽 / 都没积分：退回第一个，让上游原文（414）告诉用户，而不是我们 400
    return accounts[0]









@app.get("/ui/api/runninghub/accounts")
async def ui_runninghub_accounts(request: Request):
    _ensure_local(request)
    from ....runninghub import store as rh_store

    return {"accounts": rh_store.list_accounts(include_secret=False)}


@app.post("/ui/api/runninghub/accounts/import")
async def ui_runninghub_accounts_import(request: Request):
    """导入账号：**邮箱 + 密码**（走站内，能花过渡币）；api_key 可选（纯 OpenAPI 备用）。

    导入即登录一次，拿到的登录态和站内余额一起落盘；登录失败直接把上游原文
    抛出去（密码错 / 要验证码），不写入半条记录。
    """
    _ensure_local(request)
    from ....runninghub import store as rh_store
    from ....runninghub import websession
    from ....runninghub.runner import WebAccountSession, refresh_balance

    body = await request.json()
    email = str(body.get("email") or "").strip()
    password = str(body.get("password") or "")
    api_key = str(body.get("api_key") or "").strip() or None
    label = str(body.get("label") or "").strip() or None
    if not email and not api_key:
        raise HTTPException(status_code=400, detail={"error": {"message": "email/password 或 api_key 至少要有一个"}})
    if email and not password:
        raise HTTPException(status_code=400, detail={"error": {"message": "邮箱账号必须填密码"}})

    if not email:
        # 纯 OpenAPI 账号（旧模式）：只验 key 能不能查余额
        from ....runninghub import client as rh_client
        try:
            info = await rh_client.fetch_account_status(api_key)
        except rh_client.RunningHubError as exc:
            raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}})
        acc = rh_store.upsert_account(api_key=api_key, label=label, account_info=info)
        return {"accounts": rh_store.list_accounts(include_secret=False)}

    try:
        session = await websession.login(email, password)
    except websession.WebSessionError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": f"登录失败：{exc}"}})

    if not label:
        label = email.split("@")[0]
    acc = rh_store.upsert_account(email=email, password=password, api_key=api_key, label=label)
    rh_store.update_session(acc["account_id"], session.to_dict())
    # 站内余额（过渡币/积分/钱包）——拉失败不阻塞导入
    try:
        balance = await refresh_balance(
            WebAccountSession(rh_store.get_account(acc["account_id"]), persist=rh_store.update_session),
            include_welfare=True,
        )
        rh_store.update_account_info(acc["account_id"], balance)
    except websession.WebSessionError:
        pass
    # 刚导入的号今天多半还没领（新号 activityPoint=0 会 414）：让 manager 立刻给它领一次，
    # 不等循环的 10 分钟。领不到（登录冷却 / 上游）不阻塞导入。
    try:
        from ....runninghub import dailygift
        await dailygift.get_manager().tick()
    except Exception:  # noqa: BLE001
        pass
    return {"accounts": rh_store.list_accounts(include_secret=False)}


@app.post("/ui/api/runninghub/accounts/refresh")
async def ui_runninghub_accounts_refresh(request: Request):
    """刷新额度：邮箱账号拉站内余额（顺带续登录态）；纯 key 账号走 accountStatus。"""
    _ensure_local(request)
    from ....runninghub import client as rh_client
    from ....runninghub import store as rh_store
    from ....runninghub import websession
    from ....runninghub.runner import WebAccountSession, refresh_balance

    body = await request.json() if (await request.body()) else {}
    target_id = str(body.get("account_id") or "").strip()

    async def _refresh_one(acc: dict) -> None:
        aid = acc.get("account_id")
        try:
            if acc.get("email") and acc.get("password"):
                # 账号卡刷新才拉免费次数（welfare/summary）；submit 前不拉，省一个往返
                balance = await refresh_balance(
                    WebAccountSession(acc, persist=rh_store.update_session), include_welfare=True
                )
                # 普通余额更新保留耗尽字段；只有对应资源按错误码恢复后才清标记。
                # 自动领取后的 dailygift 刷新也走同一入口，不能只修这条手动路径。
                rh_store.update_account_info(aid, balance, recover_depleted=True)
            elif acc.get("api_key"):
                info = await rh_client.fetch_account_status(acc["api_key"])
                rh_store.update_account_info(aid, info)
        except rh_client.AccountBannedError as exc:
            # OpenAPI 侧回 USER_BANNED：落 banned 标记，下次 get_active_accounts 就不含它
            rh_store.mark_banned(aid, str(exc))
        except (rh_client.RunningHubError, websession.WebSessionError):
            # 站内登录被封时 WebAccountSession.ensure 已顺手 mark_banned，这里不用重复
            pass

    targets = [a for a in rh_store.get_active_accounts() if not target_id or a.get("account_id") == target_id]
    # 并行：5 个号串行刷要 5 × 5 个往返，gather 一下快 5 倍；update_account_info 是原子写 + flock
    await asyncio.gather(*(_refresh_one(a) for a in targets))
    # 刷完顺手让 manager 巡一轮：今天还没领的号会在这一步领掉（状态由 manager 记，
    # 这样徽标和实际一致；refresh_balance 本身不再 claim）
    from ....runninghub import dailygift
    try:
        await dailygift.get_manager().tick()
    except Exception:  # noqa: BLE001 — 领取失败不影响「刷新余额」本身
        pass
    return {"accounts": rh_store.list_accounts(include_secret=False)}


@app.get("/ui/api/runninghub/daily-gift")
async def ui_runninghub_daily_gift_status(request: Request):
    """自动领积分的状态：循环在不在跑、每个号站点今天领没领、下次重试时间。"""
    _ensure_local(request)
    from ....runninghub import dailygift

    return {"gift": dailygift.get_manager().status()}


@app.post("/ui/api/runninghub/daily-gift/claim")
async def ui_runninghub_daily_gift_claim(request: Request):
    """手动「立即领取」：不走退避、已领过也照问一次上游；不传 account_id 就是全部。"""
    _ensure_local(request)
    from ....runninghub import dailygift
    from ....runninghub import store as rh_store

    body = await request.json() if (await request.body()) else {}
    aid = str(body.get("account_id") or "").strip() or None
    try:
        out = await dailygift.get_manager().claim_now(aid)
    except Exception as exc:  # noqa: BLE001 — 把上游原文带回前端，别 500
        raise HTTPException(status_code=502, detail={"error": {"message": str(exc)[:300]}})
    return {
        "claimed": out["claimed"],
        "already": out["already"],
        "failed": out["failed"],
        "gift": dailygift.get_manager().status(),
        "accounts": rh_store.list_accounts(include_secret=False),
    }


async def _rh_start_daily_gift_loop() -> None:
    """自动领积分循环随应用启停（uvicorn 生命周期）。启动失败只记日志，不阻断代理。"""
    try:
        from ....runninghub import dailygift
        dailygift.get_manager().start()
    except Exception as exc:  # noqa: BLE001
        log.warning("runninghub 每日积分自动领取循环启动失败: %s", exc)


async def _rh_stop_daily_gift_loop() -> None:
    try:
        from ....runninghub import dailygift
        await dailygift.get_manager().stop()
    except Exception:  # noqa: BLE001
        pass


app.router.on_startup.append(_rh_start_daily_gift_loop)
app.router.on_shutdown.append(_rh_stop_daily_gift_loop)


@app.post("/ui/api/runninghub/accounts/relogin")
async def ui_runninghub_accounts_relogin(request: Request):
    """强制重新登录（用户在网页改了密码 / 登录态坏了）。"""
    _ensure_local(request)
    from ....runninghub import store as rh_store
    from ....runninghub import websession
    from ....runninghub.runner import WebAccountSession

    body = await request.json()
    aid = str(body.get("account_id") or "").strip()
    acc = rh_store.get_account(aid)
    if not acc or not (acc.get("email") and acc.get("password")):
        raise HTTPException(status_code=404, detail={"error": {"message": "账号不存在或不是邮箱账号"}})
    try:
        session = await websession.login(acc["email"], acc["password"])
        rh_store.update_session(aid, session.to_dict())
    except websession.WebSessionError as exc:
        if exc.kind == "ban":
            # 重登还是封禁文案：确认标记（多半已在 ensure 路径标过），把原文带回
            rh_store.mark_banned(aid, str(exc))
            raise HTTPException(status_code=403, detail={"error": {"message": f"账号仍被封禁：{exc}"}})
        raise HTTPException(status_code=400, detail={"error": {"message": f"登录失败：{exc}"}})
    # 登录成功 = 封禁已解除（申诉通过 / 误伤），清掉标记恢复 active
    rh_store.clear_ban(aid)
    return {"accounts": rh_store.list_accounts(include_secret=False)}


@app.post("/ui/api/runninghub/accounts/order")
async def ui_runninghub_accounts_order(request: Request):
    _invalidate_quota_cache("runninghub")
    _ensure_local(request)
    from ....runninghub import store as rh_store

    body = await request.json()
    order = body.get("order")
    if not isinstance(order, list):
        raise HTTPException(status_code=400, detail={"error": {"message": "order 必须是数组"}})
    return {"accounts": rh_store.reorder_accounts([str(x) for x in order])}


@app.post("/ui/api/runninghub/accounts/rename")
async def ui_runninghub_accounts_rename(request: Request):
    _invalidate_quota_cache("runninghub")
    _ensure_local(request)
    from ....runninghub import store as rh_store

    body = await request.json()
    aid = str(body.get("account_id") or "").strip()
    label = str(body.get("label") or "").strip()
    if not aid or not label:
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 account_id 或 label"}})
    if not rh_store.rename_account(aid, label):
        raise HTTPException(status_code=404, detail={"error": {"message": "账号不存在"}})
    return {"accounts": rh_store.list_accounts(include_secret=False)}


@app.post("/ui/api/runninghub/accounts/delete")
async def ui_runninghub_accounts_delete(request: Request):
    _invalidate_quota_cache("runninghub")
    _ensure_local(request)
    from ....runninghub import store as rh_store

    body = await request.json()
    aid = str(body.get("account_id") or "").strip()
    if not aid:
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 account_id"}})
    if not rh_store.delete_account(aid):
        raise HTTPException(status_code=404, detail={"error": {"message": "账号不存在"}})
    return {"accounts": rh_store.list_accounts(include_secret=False)}


@app.get("/ui/api/runninghub/workflows")
async def ui_runninghub_workflows(request: Request):
    _ensure_local(request)
    from ....runninghub import store as rh_store

    return {"workflows": rh_store.list_workflows()}


@app.post("/ui/api/runninghub/workflows/import")
async def ui_runninghub_workflows_import(request: Request):
    """导入 AI 应用：优先用登录态拿 ``/api/webapp/detail``（inputNodes 带 fieldType）。

    这个接口**不需要登录**就能拿 schema，所以没有账号也能导入；但闭源节点判断
    （``closedSource``）要靠价格预估，那一步需要登录态——有账号就顺手做，没有就
    标「未知」，等运行时再学。
    """
    _ensure_local(request)
    from ....runninghub import store as rh_store
    from ....runninghub import websession
    from ....runninghub.runner import WebAccountSession, closed_source_nodes

    body = await request.json()
    webapp_id = str(body.get("webapp_id") or "").strip()
    custom_name = str(body.get("name") or "").strip()
    if not webapp_id:
        raise HTTPException(status_code=400, detail={"error": {"message": "webapp_id 不能为空"}})

    # schema：公开接口，不带 token 也行
    try:
        data = await websession._post("/api/webapp/detail", {"webappId": webapp_id})
    except websession.WebSessionError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": f"获取应用失败：{exc}"}})
    inner = data.get("data") if isinstance(data.get("data"), dict) else {}
    if not inner:
        raise HTTPException(status_code=404, detail={"error": {"message": f"应用不存在: {webapp_id}"}})
    info: dict = {
        "webappId": webapp_id,
        "name": inner.get("name") or f"ai-app-{webapp_id}",
        "description": inner.get("description") or "",
        "nodeInfoList": list(inner.get("inputNodes") or []),
        "instanceType": inner.get("instanceType"),
        "avgRunningSeconds": inner.get("avgRunningSeconds"),
        "runningSuccessRate": inner.get("runningSuccessRate"),
        "runMode": "web",
        "billingType": "过渡币（站内）",
    }
    if custom_name:
        info["name"] = custom_name

    # 有账号就顺手预估一次（免费）：能看出闭源节点和参考价
    accounts = [a for a in rh_store.get_active_accounts() if a.get("email") and a.get("password")]
    if accounts:
        try:
            acc = WebAccountSession(accounts[0], persist=rh_store.update_session)
            inputs = websession.normalize_inputs(info["nodeInfoList"])
            est, _ = await acc.call(lambda t: websession.price_estimate(webapp_id, inputs, t))
            info["estimate"] = {
                "totalPrice": est.get("totalPrice"), "currency": est.get("currency"),
                "priceText": est.get("priceText"), "estimatedPoint": est.get("estimatedPoint"),
                "estimatedTransitionCoin": est.get("estimatedTransitionCoin"),
                "nodes": [n.get("classType") for n in (est.get("nodes") or []) if isinstance(n, dict)],
            }
            closed = closed_source_nodes(est)
            # 预估 nodes 为空 → ["?"]：实测闭源应用就是这样，但开源应用偶尔也为空，
            # 所以只在「明确列出闭源节点」时才标死，"?" 留给运行时学。
            if any(c != "?" for c in closed):
                info["closedSource"] = True
                info["billingType"] = "钱包余额（闭源）"
        except websession.WebSessionError:
            pass

    if body.get("preview"):
        return {"workflow": info}
    old = next((w for w in rh_store.list_workflows() if str(w.get("webappId")) == webapp_id), None)
    if old:
        for k in ("verifiedCost", "verifiedNote", "outputType", "closedSource", "verifiedAt"):
            if old.get(k) is not None and k not in info:
                info[k] = old[k]
    rh_store.upsert_workflow(info)
    return {"workflows": rh_store.list_workflows()}


@app.post("/ui/api/runninghub/workflows/delete")
async def ui_runninghub_workflows_delete(request: Request):
    _ensure_local(request)
    from ....runninghub import store as rh_store

    body = await request.json()
    webapp_id = str(body.get("webapp_id") or "").strip()
    if not webapp_id:
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 webapp_id"}})
    if not rh_store.delete_workflow(webapp_id):
        raise HTTPException(status_code=404, detail={"error": {"message": "工作流不存在"}})
    return {"workflows": rh_store.list_workflows()}


@app.post("/ui/api/runninghub/workflows/rename")
async def ui_runninghub_workflows_rename(request: Request):
    _ensure_local(request)
    from ....runninghub import store as rh_store

    body = await request.json()
    webapp_id = str(body.get("webapp_id") or "").strip()
    name = str(body.get("name") or "").strip()
    billing_type = body.get("billing_type")
    if not webapp_id or not name:
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 webapp_id 或 name"}})
    if not rh_store.rename_workflow(
        webapp_id,
        name,
        str(billing_type).strip() if billing_type is not None else None,
    ):
        raise HTTPException(status_code=404, detail={"error": {"message": "工作流不存在"}})
    return {"workflows": rh_store.list_workflows()}


@app.post("/ui/api/runninghub/workflows/run")
async def ui_runninghub_workflows_run(request: Request):
    """站内运行一个 AI 应用：登录态 → 预估 → ``/task/webapp/create`` → 轮询 → 取结果。

    走的是**网页端同一条路**，花的是站内过渡币 / 积分。OpenAPI 那条路（要 api_key +
    钱包余额）实测对这个账号是 605/821，所以不再作为主路径；``runMode="api"`` 时
    才走 ``provider`` 那套，留给以后有钱包余额的号。
    """
    _ensure_local(request)
    from ....runninghub import runner as rh_runner
    from ....runninghub import store as rh_store
    from ....runninghub import websession

    body = await request.json()
    webapp_id = str(body.get("webapp_id") or "").strip()
    node_info_list = body.get("nodeInfoList")
    estimate_only = bool(body.get("estimate_only"))
    if not webapp_id:
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 webapp_id"}})
    if not isinstance(node_info_list, list):
        raise HTTPException(status_code=400, detail={"error": {"message": "nodeInfoList 必须是数组"}})

    account = _rh_email_account()
    acc = rh_runner.WebAccountSession(account, persist=rh_store.update_session)
    aid = account.get("account_id", "")
    wf = next((w for w in rh_store.list_workflows() if str(w.get("webappId")) == webapp_id), None)

    # 顺手刷余额（登录态在 ensure 里续过已经写回）
    try:
        balance = await rh_runner.refresh_balance(acc)
        rh_store.update_account_info(aid, balance)
    except websession.WebSessionError:
        balance = {}

    try:
        res = await rh_runner.run_workflow(acc, webapp_id, node_info_list, estimate_only=estimate_only)
    except websession.WebSessionError as exc:
        # 任务失败：把 taskResultDesc 里的 exception_message 挖出来（之前只显示 FAILED）
        msg = str(exc)
        status_code = 400 if exc.kind == "login" else 502
        if exc.kind == "ban":
            # 账号被封：403 + 说人话（和 tasks/submit 一致），别落成 502「上游错误」
            status_code = 403
            msg = ("账号已被 RunningHub 平台封禁，登录/重登都无法恢复；请申诉解封或换号。"
                   f"上游原文：{msg}")
        closed = False
        if "605" in msg or "NOT_ENOUGH_BALANCE" in msg or "balance is insufficient" in msg.lower():
            closed = True
            msg = ("该应用含闭源模型节点（Seedance/Kling/MAGI 等），站内也只扣钱包余额，过渡币跑不了；"
                   f"上游原文：{msg}")
            status_code = 402
        if wf and closed and not wf.get("closedSource"):
            updated = dict(wf)
            updated["closedSource"] = True
            updated["billingType"] = "钱包余额（闭源）"
            updated["billingLearnedError"] = msg[:160]
            rh_store.upsert_workflow(updated)
        raise HTTPException(
            status_code=status_code,
            detail={"error": {"message": msg}, "workflows": rh_store.list_workflows()},
        )

    # 成功：记下实扣（如果有余额前后差）+ 清掉旧的拒绝上下文
    if not estimate_only and wf:
        updated = dict(wf)
        updated.pop("billingLearnedFrom", None)
        updated.pop("billingLearnedError", None)
        updated["closedSource"] = False
        updated["lastRun"] = {"taskId": res.task_id, "at": int(asyncio.get_running_loop().time())}
        rh_store.upsert_workflow(updated)

    out = {
        "taskId": res.task_id,
        "status": res.status,
        "outputs": res.outputs,
        "estimate": {
            "totalPrice": res.estimate.get("totalPrice"),
            "currency": res.estimate.get("currency"),
            "priceText": res.estimate.get("priceText"),
            "estimatedPoint": res.estimate.get("estimatedPoint"),
            "nodes": [n.get("classType") for n in (res.estimate.get("nodes") or []) if isinstance(n, dict)],
        },
        "closedSourceNodes": rh_runner.closed_source_nodes(res.estimate),
        "balance": balance,
        "workflows": rh_store.list_workflows(),
    }
    return out

def _rh_email_account():
    """挑一个能用的邮箱账号：跳过被标「耗尽」或积分已知为 0 的，其余按 store 顺序。

    2026-11-27 实验定下来的：活动积分是**门槛**（预估 estimatedPoint ≤ 余额才放行），
    过渡币才是实际付的。所以选号看积分有没有，不按积分多少重排——顺序是用户排的，
    只跳过明确不能用的，不动相对次序。被 414/605/821 拒过的号已被挪到最后。
    """
    from ....runninghub import store as rh_store

    accounts = [a for a in rh_store.get_active_accounts() if a.get("email") and a.get("password")]
    if not accounts:
        # 全军覆没时区分「没导入过」和「导入了但全被封」——后者说清原因，
        # 否则用户会以为要重新导入（其实导入了也没用）
        banned = [a for a in rh_store.list_accounts() if a.get("banned")]
        if banned:
            raise HTTPException(status_code=403, detail={"error": {
                "message": f"所有 {len(banned)} 个邮箱账号都已被平台封禁，无法站内运行；请申诉解封或换号"
            }})
        raise HTTPException(status_code=400, detail={"error": {"message": "请先导入一个 RunningHub 邮箱账号（需要账号密码才能走站内运行）"}})

    def _pts(a: dict) -> float:
        try:
            return float((a.get("account_info") or {}).get("activityPoints") or 0)
        except (TypeError, ValueError):
            return 0.0

    def _depleted(a: dict) -> bool:
        return bool((a.get("account_info") or {}).get("depletedAt"))

    usable = [a for a in accounts if not _depleted(a) and _pts(a) > 0]
    if usable:
        return usable[0]  # store 里的顺序（用户排过 / 耗尽的已被挪到最后）
    # 全都耗尽 / 都没积分：退回第一个，让上游原文（414）告诉用户，而不是我们 400
    return accounts[0]





def _new_local_task_id() -> str:
    import time as _t
    import uuid as _u
    return f"local-{int(_t.time() * 1000)}-{_u.uuid4().hex[:6]}"


# 启动时把上一进程留下的 SUBMITTING / RUNNING 标成 INTERRUPTED，别让 UI 永远转圈。
# 放在 import 时跑而不是 on_event("startup")：后者 FastAPI 已标 deprecated（-W error 直接炸），
# 而 reap 只是同步文件 I/O，本模块每个进程只 import 一次，此刻 _running 必然为空，语义正好。
# 注意：测试套件 import 这个模块时跑的是**真实**的 tasks 路径（fixture 的 env 还没生效）——
# 只会把上一进程留下的进行中记录标成 INTERRUPTED，不会误伤（此时没有在跑的）。
try:
    from ....runninghub import runner as _rh_runner_for_reap
    _rh_runner_for_reap.reap_orphans()
except Exception:  # noqa: BLE001 — 辅助功能不能炸掉整个 UI 模块
    pass


@app.post("/ui/api/runninghub/tasks/submit")
async def ui_runninghub_tasks_submit(request: Request):
    """提交一个站内任务到队列，**立即返回**本地 taskId；后台执行器负责推进状态。

    以前 ``workflows/run`` 是同步阻塞到出图（70s 视频 250s+），弹窗只能干等。现在
    UI 提交后直接去队列页看进度，关掉页面任务也照跑（进程内）。
    """
    _ensure_local(request)
    from ....runninghub import runner as rh_runner
    from ....runninghub import store as rh_store
    from ....runninghub import websession

    body = await request.json()
    webapp_id = str(body.get("webapp_id") or "").strip()
    node_info_list = body.get("nodeInfoList")
    if not webapp_id:
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 webapp_id"}})
    if not isinstance(node_info_list, list):
        raise HTTPException(status_code=400, detail={"error": {"message": "nodeInfoList 必须是数组"}})
    account = _rh_email_account()
    wf = next((w for w in rh_store.list_workflows() if str(w.get("webappId")) == webapp_id), None)

    # 先刷一次余额，拿「提交前」的过渡币数，完成后相减就是实扣
    balance_before: float | None = None
    try:
        acc = rh_runner.WebAccountSession(account, persist=rh_store.update_session)
        bal = await rh_runner.refresh_balance(acc)
        rh_store.update_account_info(account["account_id"], bal)
        balance_before = bal.get("transitionCoins")
    except websession.WebSessionError as exc:
        if exc.kind == "ban":
            # 账号被平台封禁：说人话，别让用户对着「登录态不可用」猜
            raise HTTPException(status_code=403, detail={"error": {
                "message": ("账号已被 RunningHub 平台封禁（user agreement violation），登录/重登都无法恢复；"
                            f"需要申诉解封或换号。上游原文：{exc}")
            }})
        raise HTTPException(status_code=400, detail={"error": {"message": f"登录态不可用：{exc}"}})

    task_id = _new_local_task_id()
    # 必须是 unix 秒，不是 loop.time()——后者是进程启动起的单调时钟（4 万多的数），
    # UI 的 fmtWhen 拿它 new Date(ts*1000) 会显示成 1970 年
    now = time.time()
    rh_store.upsert_task({
        "taskId": task_id,
        "status": "SUBMITTING",
        "webappId": webapp_id,
        "webappName": (wf or {}).get("name") or webapp_id,
        "accountId": account["account_id"],
        "inputs": rh_runner.websession.normalize_inputs(node_info_list),
        "created_at": now,
        "upstreamTaskId": None,
    })
    # 后台跑；进程重启会丢——模块 import 时 reap_orphans() 把这类标成 INTERRUPTED
    asyncio.create_task(rh_runner.execute_task(
        account, task_id, persist_session=rh_store.update_session, balance_before=balance_before,
    ))
    return {"task": rh_store.get_task(task_id), "balance": bal}


@app.get("/ui/api/runninghub/tasks")
async def ui_runninghub_tasks(request: Request):
    """任务列表（新的在前）。``?archived=1`` 查看归档，默认只返回当前队列。"""
    _ensure_local(request)
    from ....runninghub import store as rh_store

    try:
        limit = int(request.query_params.get("limit") or 100)
    except ValueError:
        limit = 100
    archived = request.query_params.get("archived") == "1"
    return {"tasks": rh_store.list_tasks(limit=limit, archived=archived)}


@app.get("/ui/api/runninghub/tasks/{task_id}")
async def ui_runninghub_task_detail(request: Request, task_id: str):
    _ensure_local(request)
    from ....runninghub import store as rh_store

    t = rh_store.get_task(task_id)
    if not t:
        raise HTTPException(status_code=404, detail={"error": {"message": "任务不存在"}})
    return {"task": t}


@app.post("/ui/api/runninghub/tasks/cancel")
async def ui_runninghub_tasks_cancel(request: Request):
    """取消等待。RH 没给网页端取消接口，所以只是「不再等它」，已扣的币不会退。"""
    _ensure_local(request)
    from ....runninghub import runner as rh_runner
    from ....runninghub import store as rh_store

    body = await request.json()
    tid = str(body.get("task_id") or "").strip()
    t = rh_store.get_task(tid) if tid else None
    if not t:
        raise HTTPException(status_code=404, detail={"error": {"message": "任务不存在"}})
    if t.get("status") in ("SUCCESS", "FAILED", "TIMEOUT", "CANCELLED"):
        return {"task": t}
    rh_runner.request_cancel(tid)
    # 执行器下一轮轮询会看到标记并写 CANCELLED；这里先把意图落下来，UI 立刻能反馈
    rh_store.update_task(tid, cancelRequested=True)
    return {"task": rh_store.get_task(tid)}


@app.post("/ui/api/runninghub/tasks/archive")
async def ui_runninghub_tasks_archive(request: Request):
    """归档或恢复已结束的任务；进行中的任务不能从队列中隐藏。"""
    _ensure_local(request)
    from ....runninghub import store as rh_store

    body = await request.json()
    tid = str(body.get("task_id") or "").strip()
    t = rh_store.get_task(tid) if tid else None
    if not t:
        raise HTTPException(status_code=404, detail={"error": {"message": "任务不存在"}})
    archived = bool(body.get("archived", True))
    if archived and t.get("status") in ("SUBMITTING", "RUNNING", "QUEUED"):
        raise HTTPException(status_code=400, detail={"error": {"message": "进行中的任务不能归档"}})
    task = rh_store.update_task(tid, archived=archived, archived_at=time.time() if archived else None)
    return {"task": task}


@app.post("/ui/api/runninghub/tasks/delete")
async def ui_runninghub_tasks_delete(request: Request):
    _ensure_local(request)
    from ....runninghub import store as rh_store

    body = await request.json()
    tid = str(body.get("task_id") or "").strip()
    if not rh_store.delete_task(tid):
        raise HTTPException(status_code=404, detail={"error": {"message": "任务不存在"}})
    return {"tasks": rh_store.list_tasks()}


@app.post("/ui/api/runninghub/upload")
async def ui_runninghub_upload(request: Request):
    """上传本地图片/音频/视频，返回站内 LoadImage 节点能用的 fileName。

    走官方 ``/openapi/v2/media/upload/binary``——它**只要 api_key**（不要登录态），
    且实测同一个 key 在 .ai 域名能传、在 .cn 回「API Key不存在」。站内自己的
    ``/upload/image`` 要 ComfyUI 的 ``Rh-Comfy-Auth``（编辑器 iframe 里才发），拿不到。
    api_key 来源：账号记录里的，没有就用登录态 ``getUserInfo.apiKey`` 顺出来的。
    """
    _ensure_local(request)
    from ....runninghub import client as rh_client
    from ....runninghub import store as rh_store
    from ....runninghub import websession
    from ....runninghub.runner import WebAccountSession

    accounts = rh_store.get_active_accounts()
    if not accounts:
        raise HTTPException(status_code=400, detail={"error": {"message": "请先导入至少一个 RunningHub 账号"}})

    form = await request.form()
    upload = form.get("file")
    if upload is None or not hasattr(upload, "read"):
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少上传文件 file"}})
    file_type = str(form.get("file_type") or "image").strip().lower()
    content = await upload.read()
    if not content:
        raise HTTPException(status_code=400, detail={"error": {"message": "上传文件为空"}})
    if len(content) > 30 * 1024 * 1024:
        raise HTTPException(status_code=400, detail={"error": {"message": "文件大小不能超过 30MB"}})

    acc = accounts[0]
    api_key = str(acc.get("api_key") or "")
    if not api_key and acc.get("email") and acc.get("password"):
        # 没存 key：用登录态拿站内展示的 normalApiKey，顺手写回账号记录
        try:
            # /uc/apiKey/get 的 normalApiKey 是脱敏串（af1e****96e1）不能用来请求；
            # getUserInfo.apiKey 才是完整的。只在真要上传时才取，不往 account_info 里放。
            info, _ = await WebAccountSession(acc, persist=rh_store.update_session).call(
                lambda t: websession.get_user_info(t)
            )
            api_key = str(info.get("apiKey") or "")
            if api_key:
                rh_store.upsert_account(email=acc["email"], api_key=api_key)
        except websession.WebSessionError as exc:
            raise HTTPException(status_code=400, detail={"error": {"message": f"拿不到 api_key：{exc}"}})
    if not api_key:
        raise HTTPException(status_code=400, detail={"error": {"message": "账号没有 api_key，无法上传；请在导入时填 api_key"}})

    try:
        file_name = await rh_client.upload_file(
            api_key,
            getattr(upload, "filename", "upload.bin") or "upload.bin",
            content,
            content_type=getattr(upload, "content_type", "application/octet-stream") or "application/octet-stream",
            file_type=file_type,
        )
        return {"fileName": file_name}
    except rh_client.RunningHubError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"error": {"message": str(exc)}})

