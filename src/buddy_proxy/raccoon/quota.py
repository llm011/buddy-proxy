"""积分面板与签到（raccoon）。

从 ``provider.py`` 拆出。这里的函数都是原来的 ``RaccoonProvider`` 方法，签名
多了一个 ``state``（就是 provider 实例）——**测试按 ``provider._xxx`` 的旧路径
patch/调用，provider 上保留同名薄封装转发过来**，别把封装删了。

## 两条口径（拆文件时最容易丢的上下文）

- **积分是积分不是 token**：每笔请求按模型倍率扣分。上游 balance 只给剩余量，
  「已用」是推出来的（未过期发放 − 剩余），见 :func:`_items_from_balance`。
- **签到以流水为准**：上游没有 claim 接口，每日积分挂在「当天第一次页面启动」
  上；回 200 不代表到账，只有 bills 里有今天的 ``daily_grant`` 才算签上。

跨模块的 patch 点（``_ensure_account_token`` / ``build_headers`` /
``core_net`` / ``_TIMEOUT``）一律经 :func:`_provider_mod` 现取，不 import 快照。
"""

from __future__ import annotations

import concurrent.futures
import logging
import threading
import time
from typing import Any

from ..core.account_store import quota_epoch_from
from . import devices
from .bills import _daily_grant_dates, _epoch_from_iso, _today_daily_grant_points
from .credentials import AuthError, ensure_account_token, list_accounts
from .login import endpoint
from .upstream import (
    BALANCE_PATH,
    BILLS_PATH,
    SETTING_INFO_PATH,
    build_headers,
    daily_claim_prepare,
    daily_claim_submit,
    has_daily_grant_today,
    next_daily_reset_epoch,
    page_boot_requests,
    parse_balance,
    parse_bills,
    parse_setting_balance,
)

log = logging.getLogger(__name__)


def _provider_mod():
    """延迟取 provider 模块：测试按旧路径 monkeypatch 的名字要现取。"""
    from . import provider as _m
    return _m


#: 额度并发查询线程数。
_QUOTA_WORKERS = 4
#: 整轮额度查询 deadline（防单账号挂死拖住整页）。
_QUOTA_ROUND_DEADLINE_S = 12.0

_quota_pool: "concurrent.futures.ThreadPoolExecutor | None" = None
_quota_pool_lock = threading.Lock()

#: 未登录时的静态说明条（返回 None 会让面板整块隐藏，导入入口就没了）。
_QUOTA_LOGIN_NOTE = (
    "未导入账号。点下方「导入」粘贴 xhx_token（或手机号+密码，可自动续期）"
)


def _quota_executor() -> "concurrent.futures.ThreadPoolExecutor":
    global _quota_pool
    with _quota_pool_lock:
        if _quota_pool is None:
            _quota_pool = concurrent.futures.ThreadPoolExecutor(
                max_workers=_QUOTA_WORKERS, thread_name_prefix="raccoon-quota")
        return _quota_pool


def _static_notice(label: str, remaining: str) -> dict[str, Any]:
    """静态说明条（不画进度条）：未登录兜底 / 查询失败降级。"""
    return {
        "label": label,
        "used": None,
        "total": None,
        "remaining": remaining,
        "percent": None,
        "reset_ts": None,
        "expire_ts": None,
        "unit": None,
    }


def quota(state) -> dict[str, Any] | None:
    """积分余额（可画真进度条）。

    小浣熊的额度是**积分**不是 token：每笔请求按模型倍率扣分，每日池
    300 分（7 天有效，上限 2100）。面板按「已用 / 上限」展示每日池，
    因为它是唯一会作废的余额。

    多账号并发查；个别账号失败插 ``query_failed`` 说明条，不拖垮整页。
    **未导入也要返回说明条**——返回 None 会让面板整块隐藏，导入入口就没了。
    """
    accounts = list_accounts()
    if not accounts:
        return {
            "items": [_static_notice("小浣熊", _QUOTA_LOGIN_NOTE)],
            "level": None,
        }
    multi = len(accounts) > 1

    if multi:
        pool = _quota_executor()
        futures = [pool.submit(state._quota_one, a, i + 1, multi=True)
                   for i, a in enumerate(accounts)]
        deadline = time.monotonic() + _QUOTA_ROUND_DEADLINE_S
        items: list[dict[str, Any]] = []
        failures = 0
        for fut in futures:
            try:
                its, ok = fut.result(
                    timeout=max(deadline - time.monotonic(), 0.05))
            except Exception as exc:  # noqa: BLE001 - 超时/异常都算失败
                log.warning("raccoon quota 账号采集失败: %s: %s",
                            type(exc).__name__, exc)
                its, ok = [], False
            if ok:
                items.extend(its)
            else:
                failures += 1
        if failures:
            items.insert(0, {
                "label": f"小浣熊 · {failures}/{len(accounts)} 个账号查询失败",
                "used": None, "total": None,
                "remaining": "查询失败（可能是网络或会话过期）",
                "percent": None, "reset_ts": None, "expire_ts": None,
                "query_failed": True,
            })
        return {"items": items, "level": None}

    its, ok = state._quota_one(accounts[0], 1, multi=False)
    if not ok:
        return {"items": [_static_notice(
            "小浣熊", "额度查询失败（可能是网络或会话过期，稍后自动重试）")],
            "level": None}
    return {"items": its, "level": None}


def _quota_one(state, acct: Any, index: int, *, multi: bool
               ) -> tuple[list[dict[str, Any]], bool]:
    """单账号积分查询：成功返回 (items, True)，失败 ([], False)。"""
    prefix = f"小浣熊 #{index} · " if multi else ""
    try:
        token, _cred = ensure_account_token(acct.id)
    except AuthError as exc:
        log.warning("raccoon quota 账号 %s 取 token 失败: %s", acct.id, exc)
        return [], False
    data = state._fetch_json(BALANCE_PATH, token)
    parsed = parse_balance(data) if data else {}
    if not parsed:
        # 余额接口 403 时从 setting_info 兜底（读不到每日池，只给总积分）
        data = state._fetch_json(SETTING_INFO_PATH, token)
        parsed = parse_setting_balance(data) if data else {}
    if not parsed:
        return [], False
    # 资源包明细：只有 bills 接口能看出「有几个包、各多少、何时到期」。
    # balance 只给汇总剩余量，单靠它只能画一个总数，用户会问「我的包呢」。
    bills = parse_bills(state._fetch_json(BILLS_PATH, token, params={
        "paging.limit": 50, "type": "income"}))
    return _items_from_balance(parsed, prefix, bills), True

def _items_from_balance(parsed: dict[str, Any], prefix: str,
                        bills: list[dict[str, Any]] | None = None,
                        ) -> list[dict[str, Any]]:
    """积分数据 → 面板条目。

    ## 「已用」怎么来的（不是编的）

    上游 ``/points/v1/balance`` **只给各池剩余量**，没有 used/total 字段。
    但「已用」是可以**推出来的**：

        已用 = Σ(未过期发放流水) − 当前可用积分

    两个数都是上游真实给的：流水来自 ``/points/v2/bills?type=income``
    （每笔发放的金额与到期时间），可用积分来自 balance。差额就是消耗。

    实测佐证（用户账号）：两笔发放 300 + 3000 = 3300，balance 也是 3300
    → 已用 = 0，与该用户「我都没用过一点积分」的自述一致。

    ## 为什么不像上次那样编上限

    上次我按「每天 300 × 7 天」推了个 2100 当上限，于是「剩 300」被算成
    「已用 1800」——那是**规则推算**，没有数据支撑。这次的分子分母都来自
    上游实际记录，且差额能被用户自己的账单验证。

    拿不到流水时**不画进度条**（只显示剩余量）：没有分母就不该有百分比。
    """
    items: list[dict[str, Any]] = []
    credits = parsed.get("credits")
    available = float(credits) if isinstance(credits, (int, float)) else None

    # 未过期发放合计 = 进度条的分母（上游真实记录之和）
    granted_total: float | None = None
    if bills:
        granted_total = 0.0
        now = time.time()
        for bill in bills:
            points = bill.get("points") or 0
            expire = bill.get("expire_at") or ""
            if expire and _epoch_from_iso(expire) and _epoch_from_iso(expire) < now:
                continue  # 已过期的包不计入分母
            granted_total += float(points)

    # 总额度条目：带进度条（已用 = 发放合计 − 剩余）
    if available is not None and granted_total and granted_total > 0:
        used = max(0.0, granted_total - available)
        items.append({
            "label": f"{prefix}积分总额",
            "used": round(used, 1),
            "total": round(granted_total, 1),
            "remaining": round(available, 1),
            "percent": round(used / granted_total * 100, 2),
            "reset_ts": None,
            "expire_ts": None,
            "unit": "credits",
            # 刻意**不设** head_only：head_only 的条目会被 quotaItemsHtml
            # 跳过、只由 quotaHeadSum 渲染成标题行的「剩 X / Y」文字，
            # **不带进度条**。用户明确要进度条，所以让它作为普通明细行，
            # 由现成的 quotaItemHtml 画出 qbar。
            "note": ("已用 = 未过期发放合计 − 当前可用积分（两者都来自上游流水）；"
                     "每笔请求按模型倍率扣分，倍率 0 = 限免"),
        })

    # 资源包明细：每笔发放一个包，独立到期（不给进度条——单包没有可信上限）
    #
    # 已过期的包不渲染：它们已作废、不再计入可用余额（balance 已扣掉），
    # 显示出来用户会以为还有额度可用（2026-11-25 用户实报「看着过期的发放
    # 积分，不知道是不是能用」）。与上面算 granted_total 时的过期过滤同口径。
    #
    # 单包没有「剩余量」字段：上游 /points/v2/bills 给的是这笔**发放了多少**
    # （points），不是「还剩多少」。之前把发放量塞进 remaining，界面显示
    # 「剩 300 · 已用未知」——既不是真剩余，又因拿不到单包已用而恒显示
    # 「已用未知」，双重误导。现在 remaining=None，发放量写进 note，前端
    # 通用组件走「无数字」分支，只显示 label + 到期日 + note。
    #
    # ``expire_ts`` 必须是 **epoch 秒**：前端 ``fmtExpireMmdd`` 按
    # ``new Date(ts * 1000)`` 算，传 ISO 字符串会渲染成
    # 「NaN-NaN-NaN 到期」（2026-11-23 用户实报）。
    if bills:
        now = time.time()
        for bill in bills:
            expire_iso = bill.get("expire_at") or ""
            expire_epoch = _epoch_from_iso(expire_iso)
            if expire_epoch and expire_epoch < now:
                continue  # 已过期作废，不展示
            points = round(float(bill.get("points") or 0), 1)
            items.append({
                "label": f"{prefix}{bill.get('event') or '积分发放'}",
                "used": None,
                "total": None,
                "remaining": None,
                "percent": None,
                "reset_ts": None,
                "expire_ts": expire_epoch or None,
                "unit": "credits",
                # 发放量是上游给的真实数，写进 note 让用户知道「这份包有多大」；
                # 但不冒充剩余量——单包已用无法从上游拿到（expense 流水不带包归属）。
                "note": (f"发放 {points} 分，"
                         + ("无到期时间" if not expire_epoch
                            else "到期后这部分积分作废")),
            })

    # 分池剩余量（上游真实字段，不做减法）
    for key, label in (("daily_points", "每日积分剩余"),
                       ("reward_points", "奖励积分剩余"),
                       ("topup_points", "充值积分剩余"),
                       ("monthly_points", "月度积分剩余")):
        val = parsed.get(key)
        if isinstance(val, (int, float)) and float(val) > 0:
            items.append({
                "label": f"{prefix}{label}",
                "used": None, "total": None,
                "remaining": round(float(val), 1),
                "percent": None, "reset_ts": None, "expire_ts": None,
                "unit": "credits",
            })

    # 兜底：既没流水也没分池时，至少把可用积分显示出来
    if not items and available is not None:
        items.append({
            "label": f"{prefix}可用积分",
            "used": None, "total": None,
            "remaining": round(available, 1),
            "percent": None, "reset_ts": None, "expire_ts": None,
            "unit": "credits",
            "note": "上游未返回发放流水，无法推算已用量",
        })
    if not items:
        items.append(_static_notice(f"{prefix}小浣熊", "上游未返回可用积分"))
    return items

def _fetch_json(state, path: str, access_token: str,
                params: dict[str, Any] | None = None) -> dict[str, Any]:
    """同步 GET 上游 JSON（额度查询走线程池，不占事件循环）。

    ``params`` 给查询串（如流水接口的 ``paging.limit`` / ``type``）。
    """
    headers = build_headers(access_token)
    headers["Accept"] = "application/json"
    try:
        with _provider_mod().core_net.client(timeout=_provider_mod()._TIMEOUT) as c:
            resp = c.get(f"{endpoint()}{path}", headers=headers, params=params)
    except _provider_mod().httpx.HTTPError as exc:
        log.warning("raccoon %s 请求失败: %s", path, exc)
        return {}
    if resp.status_code >= 400:
        log.debug("raccoon %s 返回 HTTP %s", path, resp.status_code)
        return {}
    try:
        payload = resp.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}

# ---- 积分结算（读真实余额差）---------------------------------------
#
# 小浣熊**不提供**「本次请求扣了多少分」的字段。账单流水
# （/points/v2/bills）里虽然有 ``points=-2`` 这类消费记录，但**不带模型名
# 也不带请求 id**，无法归属到具体某条请求。
#
# 所以只有一条可靠口径：**请求前后各读一次余额，差值就是本条消耗**
# （与 antigravity 的「池水位落差」同一个思路）。
#
# 曾经试过「1 × 模型倍率」——那是错的：实测同模型短请求扣 2 分、
# 长请求扣 10~14 分，说明它是**按 token 量计费**的，倍率只是单价系数
# （2026-11-23 用受控实验证伪）。

def _balance_now(state, access_token: str) -> float | None:
    """读一次当前可用积分（结算用；失败返回 None）。"""
    data = state._fetch_json(BALANCE_PATH, access_token)
    parsed = parse_balance(data) if data else {}
    val = parsed.get("credits")
    return float(val) if isinstance(val, (int, float)) else None

def _settle_credit(frame: dict[str, Any] | None,
                   before: float | None, after: float | None) -> None:
    """把「请求前后余额差」写进请求帧（observability 落库时读 ``ag_credit``）。

    口径说明：

    * 差值 ``<= 0``（余额没动/反而涨了）→ **不写**。面板记 —，不拿 0
      冒充「免费」——免费模型与「读不到」在面板上必须可区分。
    * 并发请求会让差值互相污染（两条同时在飞时，各自都可能看到对方扣的
      分）。所以只有「本条在飞期间余额单调下降」这个前提成立时才可信；
      我们的每账号并发闸门默认 2，偏差有界，且比编一个数字诚实。

    异常一律吞掉：结算只是旁路，不能把已成功的请求变成失败。
    """
    if not isinstance(frame, dict):
        return
    if before is None or after is None:
        return
    delta = round(before - after, 2)
    if delta <= 0:
        return
    frame["ag_credit"] = delta
    # **不标 ``ag_credit_exact``。** 上游没有任何接口返回「本条请求扣了几分」，
    # 这个数是两次余额读数相减推出来的（并发时还会互相污染，见上）。
    # 按约定「不是接口返回的，日志里的积分一律带 ≈」，面板据此显示「≈N」，
    # 不冒充上游实扣。（2026-11-24 用户定的规矩；此前这里写死 True，
    # 让 raccoon 的余额差与 kiro/qoder 的接口实扣在面板上长得一模一样。）

# ---- 签到（每日 300 分）-------------------------------------------
#
# 小浣熊**没有传统签到接口**：每日 300 分是上游在「当天第一次页面启动」时
# 补发的（2026-11-19 实测，只登录不打页面不给）。所以这里的签到动作 =
# 把浏览器打开 /work/home 的那串请求走一遍，再**以流水为准**核对到账。
#
# 判定绝不看 HTTP 200：上游对重复操作也回 200 但余额不动（假成功）。
# 只有 bills 里出现今天的 daily_grant 才算签上。

supports_checkin = True

def _bills(state, access_token: str, *, limit: int = 50) -> list[dict[str, Any]]:
    """拉发放流水（只取 income，消费流水会把发放挤出窗口）。"""
    payload = state._fetch_json(BILLS_PATH, access_token,
                               params={"paging.limit": limit, "type": "income"})
    return parse_bills(payload)

def _first_account_token(state) -> tuple[str, str] | None:
    """取第一个可用账号的 (id, token)；没有账号返回 None。"""
    accounts = list_accounts()
    for acct in accounts:
        try:
            token, _cred = ensure_account_token(acct.id)
            return acct.id, token
        except AuthError as exc:
            log.debug("raccoon 签到跳过账号 %s: %s", acct.id, exc)
            continue
    return None

def _checkin_for_account(state, acct: Any, *,
                         index: int) -> tuple[dict[str, Any] | None, str]:
    """单账号签到状态。返回 ``(status, error)``；失败时 status 为 None。

    判据是**流水**而不是接口返回码：上游对重复操作也回 200 但余额不动。
    """
    try:
        token, _cred = ensure_account_token(acct.id)
    except AuthError as exc:
        return None, str(exc)[:120]
    try:
        bills = state._bills(token)
    except Exception as exc:  # noqa: BLE001 — 单账号失败不该让整页 500
        log.warning("raccoon 签到状态查询失败（%s）: %s", acct.id, exc)
        return None, str(exc)[:120]
    done = has_daily_grant_today(bills)
    credits = _today_daily_grant_points(bills) if done else None
    return {
        "checked_in": done,
        "claimable": not done,
        "credits": credits,
        # 日历合并用（与 codebuddy/dumate 同字段名、同 YYYY-MM-DD 口径）：
        # 上游没有签到历史接口，靠流水里的 daily_grant 反推。
        "checkin_dates": _daily_grant_dates(bills),
        # 每天 00:00 +08:00 发新的一笔；上游没给这个字段，是规则推断
        "next_ts": next_daily_reset_epoch(),
        "next_ts_source": "inferred",
        # 「尚未到账」不再是「点一下就好」：2026-12-09 起上游要验证码，
        # 自动点也领不到，状态文案得如实说，别让用户以为点按钮能解决。
        "message": (f"今日 +{credits:g} 分已到账" if done and credits
                    else "今日每日积分已到账" if done
                    else "今日每日积分尚未到账（需过验证码，点下方「验证并领取」）"),
        # 单账号也给一份 accounts：**只为让前端能挂上「验证并领取」入口**。
        # 以前单账号刻意不带头像明细（徽标即状态），但验证码入口需要账号 id
        # 才能 locating——没有它，单账号用户根本点不到手动领取。
        "accounts": [{
            "index": 1,
            "id": acct.id,
            "name": acct.alias or acct.name or acct.id,
            "checked_in": done,
            "claimable": not done,
            "daily_credit": credits,
            "message": (f"今日 +{credits:g} 分已到账" if done and credits
                        else "今日每日积分已到账" if done
                        else "需过验证码，点下方「验证并领取」"),
        }],
    }, ""

def checkin_status(state) -> dict[str, Any] | None:
    """今日签到状态：以**发放流水**为准，不看接口返回码。

    上游每日 300 分挂在「当天第一次页面启动」上，所以「今天有没有
    ``daily_grant``」就是唯一可信的签到判据。

    多账号**每个都查**（2026-11-23 用户实报：导入了两个号，签到卡只反映
    一个号）。聚合口径与 codebuddy 一致：任一可领→可领；全部已签→已签；
    个别账号失败只在明细里标、不阻塞整页。

    单账号**也带一个 accounts 元素**（2026-12-09 起）：前端要把「验证并领取」
    挂在账号卡上，需要账号 id；不带的话单账号用户点不到手动领取。
    """
    accounts = list_accounts()
    if not accounts:
        return {
            "checked_in": False,
            "claimable": False,
            "message": "未导入账号",
        }
    if len(accounts) == 1:
        st, err = state._checkin_for_account(accounts[0], index=1)
        if st is None:
            return {"checked_in": False, "claimable": False,
                    "message": err or "查询失败"}
        return st

    claimable_accts: list[str] = []
    signed_accts: list[str] = []
    failed = 0
    details: list[dict[str, Any]] = []
    total_credits = 0.0
    all_dates: set[str] = set()
    for pos, acct in enumerate(accounts, 1):
        name = acct.alias or acct.name or acct.id
        st, err = state._checkin_for_account(acct, index=pos)
        if st is None:
            failed += 1
            details.append({"index": pos, "id": acct.id, "name": name,
                            "error": err or "查询失败"})
            continue
        if st.get("claimable"):
            claimable_accts.append(f"#{pos}")
        elif st.get("checked_in"):
            signed_accts.append(f"#{pos}")
        if isinstance(st.get("credits"), (int, float)):
            total_credits += st["credits"]
        all_dates.update(st.get("checkin_dates") or [])
        details.append({
            "index": pos,
            "id": acct.id,
            "name": name,
            "checked_in": bool(st.get("checked_in")),
            "claimable": bool(st.get("claimable")),
            "daily_credit": st.get("credits"),
            "message": st.get("message"),
        })

    status: dict[str, Any] = {
        "checked_in": bool(signed_accts) and not claimable_accts,
        "claimable": bool(claimable_accts),
        "next_ts": next_daily_reset_epoch(),
        "next_ts_source": "inferred",
        # 多账号分支**要把账号明细塞进 accounts**：以前漏了这一行，下面
        # details 全程没人用，前端拿到的是一份空明细——签到卡「账号明细」
        # 展开是空的，日历「今日明细」里小浣熊也只显示一个通道名（用户
        # 2026-12-10 实报）。单账号分支早就有 accounts，两边口径要一致。
        "accounts": details,
        # 多账号取**并集**：日历画的是「这个通道这天有没有签」，任一账号
        # 签过就该显示（按账号分别画会需要改日历的数据结构，收益不大）。
        "checkin_dates": sorted(all_dates),
        "message": "",
    }
    if claimable_accts:
        status["message"] = f"账号 {'、'.join(claimable_accts)} 可领"
    elif signed_accts:
        status["message"] = f"账号 {'、'.join(signed_accts)} 已签"
    if failed:
        status["message"] = (status["message"] + " " if status["message"] else "") + \
            f"（{failed}/{len(accounts)} 个账号查询失败）"
    if total_credits:
        status["credits"] = total_credits
    return status

def checkin_claim(state) -> dict[str, Any] | None:
    """触发今日每日积分发放：走一遍「页面启动」序列，然后核对流水。

    这是本通道唯一的「领取」动作——上游没有 claim 接口，补发挂在页面启动
    事件上。执行后**重新读流水**判定是否真到账，返回的状态与
    :meth:`checkin_status` 同构。

    全部请求尽力而为：单步失败不影响其它步（是否到账以流水为准）。

    多账号**每个都签**（2026-11-23 用户实报：两个号只处理了一个）。逐号
    执行页面启动、各自核对流水；单号失败只记明细，不阻断其它号。
    """
    accounts = list_accounts()
    if not accounts:
        return {"checked_in": False, "claimable": False,
                "message": "未导入账号，无法签到"}
    if len(accounts) == 1:
        st = state._claim_for_account(accounts[0], index=1)
        return st

    details: list[dict[str, Any]] = []
    signed: list[str] = []
    failed = 0
    total_credits = 0.0
    all_dates: set[str] = set()
    for pos, acct in enumerate(accounts, 1):
        name = acct.alias or acct.name or acct.id
        st = state._claim_for_account(acct, index=pos)
        if st.get("error"):
            failed += 1
            details.append({"index": pos, "id": acct.id, "name": name,
                            "error": st["error"]})
            continue
        if st.get("checked_in"):
            signed.append(f"#{pos}")
        if isinstance(st.get("credits"), (int, float)):
            total_credits += st["credits"]
        all_dates.update(st.get("checkin_dates") or [])
        details.append({
            "index": pos,
            "id": acct.id,
            "name": name,
            "checked_in": bool(st.get("checked_in")),
            "claimable": bool(st.get("claimable")),
            "daily_credit": st.get("credits"),
            "message": st.get("message"),
        })

    # 「已签到」只认全部账号都从流水确认到账——与单账号分支同一口径（那里
    # 直接返回 ``checked_in: done``）。之前写成 ``bool(signed)``，9 个号里
    # 有 1 个领到了就报「已签到」，其余 8 个没到账的号被盖过去，自动巡检
    # 也随之不再提醒。
    status: dict[str, Any] = {
        "checked_in": bool(signed) and not failed,
        "claimable": not signed and not failed,
        "next_ts": next_daily_reset_epoch(),
        "next_ts_source": "inferred",
        "accounts": details,
        "checkin_dates": sorted(all_dates),
        "message": "",
    }
    if signed:
        status["message"] = f"账号 {'、'.join(signed)} 签到成功"
    if failed:
        status["message"] = (status["message"] + " " if status["message"] else "") + \
            f"（{failed}/{len(accounts)} 个账号签到失败）"
    if total_credits:
        status["credits"] = total_credits
    return status

def _claim_for_account(state, acct: Any, *, index: int) -> dict[str, Any]:
    """单账号签到：跑一遍页面启动，再以流水核对是否真到账。

    返回结构同 :meth:`_checkin_for_account`；拿不到 token 时给 ``error``。
    """
    try:
        token, _cred = ensure_account_token(acct.id)
    except AuthError as exc:
        return {"checked_in": False, "claimable": False, "error": str(exc)[:120]}
    # 与聊天共用同一个设备身份：签到里含 devices_current_bind **写操作**，
    # 发错码（历史残留的 58 字符 record_id）等于每天用一台陌生设备重绑一次，
    # 是 200109 的直接来源之一。见 devices 模块头部的说明。
    device_id = devices.client_id_for(acct.id)
    if not device_id:
        return {"checked_in": False, "claimable": False,
                "error": "当前设备码已被上游拒绝，等待换码冷却结束后再签到"}
    # 页面启动仍是「真人客户端在线」的信号（设备绑定/心跳），顺手跑一次；
    # 但它**不再发分**（2026-12-09 起改为独立领取流程，见 _run_daily_claim）。
    state._run_page_boot(token, device_id)
    claim_note = _run_daily_claim(state, token, device_id, acct.id)
    # 给上游几秒入账时间：实测到账在提交后数秒内
    time.sleep(2.0)
    bills = state._bills(token)
    done = has_daily_grant_today(bills)
    # 今日实际到账金额：日历侧边栏要显示「签到加了多少」，取流水里
    # 今天那笔 daily_grant 的 points（不是硬编码 300——上游调整过面额）。
    credits = _today_daily_grant_points(bills) if done else None
    if done:
        log.info("raccoon 账号 %s 今日每日积分已到账（%s 分）", acct.id, credits)
    else:
        log.warning("raccoon 账号 %s 页面启动后仍未见到今日 daily_grant",
                    acct.id)
    return {
        "checked_in": done,
        "claimable": not done,
        "credits": credits,
        "checkin_dates": _daily_grant_dates(bills),
        "next_ts": next_daily_reset_epoch(),
        "next_ts_source": "inferred",
        # 没到账时把领取流程的真实结果说出来（验证码 / 已领 / 凭证过期 …），
        # 而不是笼统的「稍后再查」——用户看日志才能知道要手动去领。
        "message": (f"签到成功，今日 +{credits:g} 分已到账" if done and credits
                    else "签到成功，今日积分已到账" if done
                    else f"{claim_note}（流水里仍没有今天的发放）"),
    }

#: 每日领取流程因验证码而走不通时，给用户看的那句话。**只说事实**：
#: 不假装「稍后再试」能好，因为验证码是人力才能过的关。
_CAPTCHA_BLOCKED_MSG = (
    "每日积分需要过验证码：打开「小浣熊」面板点「验证并领取」即可手动领取"
)


def _do_daily_claim(state, access_token: str, device_id: str,
                    base: str) -> dict[str, Any]:
    """跑一遍每日领取两步流程（不做验证码），返回上游响应 dict。

    prepare → submit 的第二步**必然**要过验证码，这里不带 ``captcha_param``
    直接提交，目的就是拿上游的错误码：它稳定回「验证码无效」说明流程本身
    通、只卡在验证码；回别的（如 1000204 alreadyClaimed）说明今天已经领过。
    这样签到状态能准确区分「需要人工」和「已领」，而不是笼统的「没到账」。
    """
    prov = _provider_mod()
    headers = None
    with prov.core_net.client(timeout=prov._TIMEOUT) as c:
        prep = daily_claim_prepare(access_token, device_id, base)
        r = c.post(prep[1], headers=prep[2], json=prep[3])
        prep_body = r.json() if r.content else {}
        token = (prep_body.get("data") or {}).get("claim_token") if isinstance(
            prep_body.get("data"), dict) else None
        if not token:
            return {"stage": "prepare_failed", "response": prep_body}
        sub = daily_claim_submit(access_token, device_id, base, token, "")
        r2 = c.post(sub[1], headers=sub[2], json=sub[3])
        body = r2.json() if r2.content else {}
    code = body.get("code")
    return {"stage": "submit", "code": code, "response": body,
            "claim_token": token}


#: 「验证码没过」之后的重试间隔。验证码是人力关，短时间内重试只会：
#: ① 每轮自动巡检（失败后 5 分钟→翻倍退避）都给每个账号打一轮 prepare+submit
#:    全量请求，9 个号 × N 轮纯粹是给上游制造异常频率信号；
#: ② 上游对这种反复撞验证码的行为有风控（用户 2026-12-08 已有一个号
#:    因 `refresh token is not matched to the client` 报废的先例）。
#: 记一个账号级时间戳，TTL 内直接用上次的结论，不再碰上游。
#: 30 分钟：足够盖住自动巡检的密集重试，又不会让「用户刚过完验证码」之后
#: 的检测迟太多。
_CAPTCHA_COOLDOWN_S = 30 * 60.0
_captcha_until: dict[str, float] = {}
_captcha_lock = threading.Lock()


def _run_daily_claim(state, access_token: str, device_id: str,
                     account_id: str = "") -> str:
    """执行每日领取；返回给用户看的结果文案（状态以流水为准，这里只说明过程）。

    * 上游回「验证码无效」→ 需要人工过验证码（当前唯一稳定路径）；
    * 上游回其它非 0 → 原样带出，便于判断是「已领」还是真出错；
    * 拿不到 ``claim_token`` → 准备阶段就没过，说明登录态可能已失效。

    ``account_id`` 给了就在「验证码没过」后进入冷却：TTL 内直接回上次的结论，
    不再打上游（见 :data:`_CAPTCHA_COOLDOWN_S` 的注释）。
    """
    if account_id:
        with _captcha_lock:
            until = _captcha_until.get(account_id, 0.0)
        if until > time.time():
            return _CAPTCHA_BLOCKED_MSG
    base = endpoint()
    try:
        res = _do_daily_claim(state, access_token, device_id, base)
    except _provider_mod().httpx.HTTPError as exc:
        log.warning("raccoon 每日领取请求失败: %s", exc)
        return f"每日领取请求失败（{type(exc).__name__}）"
    if res["stage"] == "prepare_failed":
        log.warning("raccoon 每日领取 prepare 未返回 claim_token: %s",
                    str(res.get("response"))[:200])
        return "每日领取准备阶段失败（可能是登录态失效，请重新登录该账号）"
    code_int = _as_int(res.get("code"))
    if code_int in _INTERPRET_CLAIM:
        # 验证码没过：后续 TTL 内不再碰上游（人力关，重试无意义且有害）。
        if account_id and code_int in (1000201, 1000202):
            with _captcha_lock:
                _captcha_until[account_id] = time.time() + _CAPTCHA_COOLDOWN_S
        return _INTERPRET_CLAIM[code_int]["text"]
    message = str(res.get("response", {}).get("message") or "")
    return f"每日领取返回 {res.get('code')}：{message}"


#: 界面手动过验证码用的领取暂存：``account_id -> (claim_token, 创建时刻)``。
#: 只放内存：token 是一次性的，重启后重新 prepare 即可；不落盘也就不会泄露。
_pending_claims: dict[str, tuple[str, float]] = {}
_pending_lock = threading.Lock()

#: 暂存凭证的有效期。上游 claim_token 本身有过期时间，这里只是提前丢弃，
#: 避免用户开了页面很久之后点「领取」拿到「凭证已过期」。
_PENDING_CLAIM_TTL_S = 10 * 60.0


def start_daily_claim(account_id: str) -> dict[str, Any]:
    """为界面上的手动验证码领取做准备：调 prepare，把 ``claim_token`` 暂存。

    返回 ``{"ok": True, "token": ..., "points": ...}``；失败带 ``error``。
    token 不下发给前端——提交时由服务端按 account_id 取，前端只需要把
    验证码 SDK 回给它的 ``captcha_param`` 发回来。
    """
    try:
        token, _cred = ensure_account_token(account_id)
    except AuthError as exc:
        return {"ok": False, "error": str(exc)[:200]}
    device_id = devices.client_id_for(account_id)
    if not device_id:
        return {"ok": False,
                "error": "当前设备码已被上游拒绝，等待换码冷却结束后再签到"}
    base = endpoint()
    prov = _provider_mod()
    try:
        with prov.core_net.client(timeout=prov._TIMEOUT) as c:
            prep = daily_claim_prepare(token, device_id, base)
            r = c.post(prep[1], headers=prep[2], json=prep[3])
            body = r.json() if r.content else {}
    except prov.httpx.HTTPError as exc:
        log.warning("raccoon 领取准备请求失败（%s）: %s", account_id, exc)
        return {"ok": False, "error": f"请求失败（{type(exc).__name__}）"}
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    claim_token = data.get("claim_token")
    if not claim_token:
        log.warning("raccoon 领取准备未返回 claim_token（%s）: %s",
                    account_id, str(body)[:200])
        return {"ok": False,
                "error": "上游未返回领取凭证（登录态可能已失效，请重新登录该账号）"}
    with _pending_lock:
        _pending_claims[account_id] = (claim_token, time.time())
    return {"ok": True, "points": data.get("points"),
            "business_date": data.get("business_date")}


def submit_daily_claim(account_id: str, captcha_param: str) -> dict[str, Any]:
    """用界面上拿到的验证码结果提交领取；成功后按流水核对是否真到账。

    返回结构与 :meth:`_claim_for_account` 类似（``checked_in`` / ``credits`` /
    ``message``）；凭证缺失或过期时 ``error`` 说明要重新点「验证并领取」。
    """
    if not captcha_param:
        return {"checked_in": False, "error": "验证码结果为空"}
    with _pending_lock:
        pending = _pending_claims.get(account_id)
    if not pending:
        return {"checked_in": False,
                "error": "领取凭证已失效（页面开太久或已提交过），请重新点「验证并领取」"}
    claim_token, created_at = pending
    if time.time() - created_at > _PENDING_CLAIM_TTL_S:
        with _pending_lock:
            _pending_claims.pop(account_id, None)
        return {"checked_in": False, "error": "领取凭证已过期，请重新点「验证并领取」"}
    try:
        token, _cred = ensure_account_token(account_id)
    except AuthError as exc:
        return {"checked_in": False, "error": str(exc)[:200]}
    device_id = devices.client_id_for(account_id)
    if not device_id:
        return {"checked_in": False, "error": "当前设备码已被上游拒绝"}
    base = endpoint()
    prov = _provider_mod()
    try:
        with prov.core_net.client(timeout=prov._TIMEOUT) as c:
            sub = daily_claim_submit(token, device_id, base, claim_token,
                                     captcha_param)
            r = c.post(sub[1], headers=sub[2], json=sub[3])
            body = r.json() if r.content else {}
    except prov.httpx.HTTPError as exc:
        log.warning("raccoon 领取提交请求失败（%s）: %s", account_id, exc)
        return {"checked_in": False, "error": f"请求失败（{type(exc).__name__}）"}
    code_int = _as_int(body.get("code"))
    # 成功或「今日已领」都算凭证用完了；验证码无效则保留凭证，用户可重试
    if code_int in (0, 1000204):
        with _pending_lock:
            _pending_claims.pop(account_id, None)
    if code_int not in (0, 1000204):
        text = _INTERPRET_CLAIM.get(code_int, {}).get("text")
        msg = text or f"领取返回 {body.get('code')}：{body.get('message') or ''}"
        return {"checked_in": False, "error": msg}
    # 给上游几秒入账时间，再以流水为准（200 不代表到账，见 has_daily_grant_today）
    time.sleep(2.0)
    try:
        bills = _bills_for(access_token=token)
    except Exception as exc:  # noqa: BLE001 — 查不到流水不等于没领到
        log.warning("raccoon 领取后查流水失败（%s）: %s", account_id, exc)
        return {"checked_in": False,
                "message": "领取已提交，但流水查询失败，稍后点「刷新」确认"}
    done = has_daily_grant_today(bills)
    credits = _today_daily_grant_points(bills) if done else None
    if done:
        log.info("raccoon 账号 %s 手动领取成功（%s 分）", account_id, credits)
    return {
        "checked_in": done,
        "credits": credits,
        "checkin_dates": _daily_grant_dates(bills),
        "message": (f"签到成功，今日 +{credits:g} 分已到账" if done and credits
                    else "领取已提交，流水稍后才能看到"
                    if not done else "签到成功，今日积分已到账"),
    }


def _bills_for(access_token: str) -> list[dict[str, Any]]:
    """拉发放流水（与 :func:`_bills` 同口径，但不需要 state 实例）。"""
    prov = _provider_mod()
    with prov.core_net.client(timeout=prov._TIMEOUT) as c:
        r = c.get(f"{endpoint()}{BILLS_PATH}",
                  headers=build_headers(access_token),
                  params={"paging.limit": 50, "type": "income"})
        body = r.json() if r.content else {}
    return parse_bills(body)


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


#: 每日领取的业务码 → 给用户的结果文案（码值取自前端 bundle 的映射表）。
#: 只翻译有意义的几个；其它码原样带出，别硬猜。
_INTERPRET_CLAIM: dict[int, dict[str, str]] = {
    0: {"text": "每日领取已提交"},
    1000201: {"text": _CAPTCHA_BLOCKED_MSG},
    1000202: {"text": _CAPTCHA_BLOCKED_MSG},
    1000203: {"text": "领取凭证已过期，下次签到会重新获取"},
    1000204: {"text": "今日每日积分已领取"},
    1000205: {"text": "上游正在处理上一条领取，稍后查流水"},
    1000206: {"text": "上游拒绝本次领取，稍后再试"},
    1000207: {"text": "领取凭证已过期，下次签到会重新获取"},
}


def _run_page_boot(state, access_token: str, device_id: str) -> None:
    """执行「页面启动」序列（尽力而为，逐步吞错）。"""
    base = endpoint()
    for method, url, headers, body in page_boot_requests(
            access_token, device_id, base):
        try:
            with _provider_mod().core_net.client(timeout=_provider_mod()._TIMEOUT) as c:
                if method == "GET":
                    c.get(url, headers=headers)
                else:
                    c.post(url, headers=headers, json=body or {})
        except _provider_mod().httpx.HTTPError as exc:
            log.debug("raccoon page_boot 步骤失败（忽略）%s %s: %s",
                      method, url.rsplit("/", 1)[-1], exc)

def quota_epoch(state) -> str:
    """quota 缓存代：账号列表一变旧快照就该作废。"""
    return quota_epoch_from(list_accounts)

