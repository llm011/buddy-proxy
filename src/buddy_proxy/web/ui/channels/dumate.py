"""管理 UI：dumate 通道管理接口。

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

from .. import channels as _channels

log = logging.getLogger(__name__)

@app.get("/ui/api/dumate/status")
async def ui_dumate_status(request: Request):
    """DuMate（百度搭子）本地代理状态（供管理页通道面板展示）。

    进程发现纯本地（pgrep/ps）秒回；bceConsole 登录态 + 签到累计走
    :func:`_dumate_account_info_cached`（30s 缓存，防 700ms 级 bce RTT
    拖住面板首渲）。
    """
    _ensure_local(request)
    from ....dumate import discovery

    info = await asyncio.to_thread(discovery.describe_state)
    ep = await asyncio.to_thread(discovery.discover)
    if ep is not None:
        info["base_url"] = ep.base_url
        info["chat_path"] = discovery.PROXY_CHAT_PATH
    info["login_command"] = "buddy login dumate"
    info.update(await asyncio.to_thread(_channels._dumate_account_info_cached))
    return info


# 账号信息短 TTL 缓存：bceConsole RTT 实测 ~700ms（解密 cookie + 一次公网 GET），
# 状态接口又是面板首渲的同步依赖——每 30s 才允许一次真请求，其余命中缓存。
# 登录/签到变更由签到调度器（它走 BenefitsManager 自己的重试）兜住，不依赖这里的时效。
_ACCOUNT_INFO_TTL = 30.0
_account_info_cache: dict[str, Any] = {"ts": 0.0, "info": {}}


def _dumate_account_info_cached() -> dict[str, Any]:
    now = time.monotonic()
    if now - _account_info_cache["ts"] < _ACCOUNT_INFO_TTL:
        return _account_info_cache["info"]
    info = _dumate_account_info()
    _account_info_cache.update(ts=now, info=info)
    return info


def _dumate_account_info() -> dict[str, Any]:
    """bceConsole 登录态 + 签到累计（只读查询，不领取）。

    让面板显示「已登录 · 累计签到 N 分」而非只有布尔态。解密失败（未登录/
    App 未装）时 bceconsole_authenticated=False，签到字段缺省。账号 id 用稳定的
    bceUserId（auth.json 里），作为 dumate 单账号的固定标识。
    """
    from ....dumate import cookies as dumate_cookies

    info: dict[str, Any] = {"bceconsole_authenticated": False}
    auth = dumate_cookies.resolve_bceconsole_auth()
    if auth is None:
        return info
    info["bceconsole_authenticated"] = True

    base = os.path.expanduser(
        "~/Library/Application Support/qianfan-desktop-app"
    )
    try:
        auth_json = json.loads(
            (pathlib.Path(base) / "auth.json").read_text("utf-8")
        )
        info["account_id"] = (
            auth_json.get("accountProfiles") or [{}]
        )[0].get("bceUserId") or ""
        info["display_name"] = (
            auth_json.get("accountProfiles") or [{}]
        )[0].get("displayName") or ""
    except Exception:  # noqa: BLE001 - 账号元信息缺失不影响登录态/签到展示
        pass

    from ....dumate import checkin as dumate_checkin

    # 面板状态接口是高频只读：签到累计只是其中一字段，网络慢/断时给短超时
    # 快速失败（返回 None 字段缺省），别让 700ms+ 的 bce 查询拖住整页首渲
    status = dumate_checkin.fetch_checkin_status(timeout=3.0)
    if status:
        info["checkin_total_points"] = status.get("total_points", 0)
        info["checkin_total_times"] = status.get("total_times", 0)
        # 账号卡的签到列数据源（benefits_accounts.js 的 acctLoad → cfg.subExtra
        # 要读这几个字段）。**直接复用上面这次查询的结果**，不再打第二次上游：
        # 这里是高频只读接口，多一次 bce 往返就是几十到几百毫秒的白等。
        info["checkin_status"] = {
            "checked_in": bool(status.get("checked_in")),
            "claimable": bool(status.get("claimable")),
            "streak_days": status.get("streak_days") or 0,
            "daily_credit": status.get("daily_credit") or 0,
        }

    # 今日消耗（真实流水合计，不是估算）：records/usage 区间查「今天 0 点 → 现在」。
    # 同样短超时快速失败，拿不到就缺省（前端不显示这一位）。limit=1：合计走
    # consumedPoints/totalCount 字段，不需要明细列表。
    import datetime as _dt

    now_dt = _dt.datetime.now()
    now = int(now_dt.timestamp())
    day_start = int(now_dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    usage = dumate_checkin.fetch_usage_records(
        start_ts=day_start, end_ts=now, page=1, limit=1, timeout=3.0,
    )
    if usage is not None:
        info["today_consumed"] = usage.get("consumed_points", 0.0)
        info["today_calls"] = usage.get("total_count", 0)
    return info


@app.get("/ui/api/dumate/accounts")
async def ui_dumate_accounts(request: Request):
    """dumate 账号列表（多账号卡片数据源，纯本地只读）。

    dumate 是单账号（复用本机 App 登录态），这里返回恰好一个账号条目，走
    benefits_accounts.js 的通用卡片渲染（标题=displayName、副标题=累计签到）。

    **不看本地进程在不在**：账号身份与签到累计全来自 ``auth.json`` + bceConsole
    登录态，和 ``dumate-main-server`` 跑没跑无关。早先这里 ``discover() is None``
    就返回空列表，于是桌面端一关，卡片标题就退化成「本机账号」、签到/今日消耗
    也整块消失（用户 2026-11-02 报障）。
    """
    _ensure_local(request)
    info = await asyncio.to_thread(_channels._dumate_account_info_cached)
    if not info.get("bceconsole_authenticated"):
        return {"enabled": True, "accounts": []}
    return {
        "enabled": True,
        "accounts": [{
            "index": 1,
            "id": info.get("account_id") or "dumate",
            "display_name": info.get("display_name") or "百度搭子",
            "checkin_total_points": info.get("checkin_total_points"),
            "checkin_total_times": info.get("checkin_total_times"),
            # 签到列：勾/未勾 + 连续天数。上游查询失败（未登录/网络）时整个
            # dict 缺省——前端据此显示「状态未知」而不是画成「未签到」。
            "checkin_status": info.get("checkin_status"),
            "today_consumed": info.get("today_consumed"),
            "today_calls": info.get("today_calls"),
        }],
    }


@app.get("/ui/api/dumate/usage-records")
async def ui_dumate_usage_records(
    request: Request, days: int = 7, page: int = 1, limit: int = 20
):
    """DuMate 积分消耗流水（bceConsole records/usage 同源，真实逐笔扣减）。

    暂无 UI 消费方，先以管理接口形式备用（curl 即可查），参数：
    days（默认 7）、page、limit（≤100）。返回 ``{total_count, consumed_points, records[]}``。
    """
    _ensure_local(request)
    from ....dumate import checkin as dumate_checkin

    limit = max(1, min(int(limit or 20), 100))
    page = max(1, int(page or 1))
    days = max(1, min(int(days or 7), 90))

    def _fetch():
        end = int(time.time())
        start = end - days * 86400
        return dumate_checkin.fetch_usage_records(
            start_ts=start, end_ts=end, page=page, limit=limit, timeout=15.0,
        )

    try:
        result = await asyncio.to_thread(_fetch)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=502, detail={"error": {"message": str(exc)[:300]}}
        )
    if result is None:
        raise HTTPException(
            status_code=503,
            detail={"error": {"message": "dumate 未登录或消耗流水查询失败"}},
        )
    return result


@app.post("/ui/api/dumate/accounts/delete")
async def ui_dumate_accounts_delete(request: Request):
    """dumate 无多账号 failover，删除是 no-op（返回当前账号列表，前端据此刷新）。"""
    _invalidate_quota_cache("dumate")
    _ensure_local(request)
    return await ui_dumate_accounts(request)


@app.post("/ui/api/dumate/accounts/order")
async def ui_dumate_accounts_order(request: Request):
    """dumate 单账号，重排无意义（no-op，返回当前账号列表）。"""
    _invalidate_quota_cache("dumate")
    _ensure_local(request)
    return await ui_dumate_accounts(request)



