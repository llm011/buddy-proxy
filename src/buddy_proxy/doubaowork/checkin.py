"""豆包工作（``doubaowork``）纯 HTTP 每日签到。

豆包工作渠道本身不依赖 CDP，所以签到也走**纯 HTTP**：对账号池里的每个号
用它的 ``cookie_header()`` 直接打上游活动接口，逐个查询、逐个领取。

上游接口与解析口径复用 ``buddy_proxy.doubao.checkin_http``（只读 import、不改
那份文件，避免影响 CDP 通道）：

- 状态查询：``POST /alice/ug/campaign/v3/detail/``（``parse_detail`` 解析
  ``daily_signin`` 的 ``checked_in_today``）；
- 领取：``POST /alice/ug/campaign/item/reward/claim/``（``classify_claim``
  区分成功 / 暂不符合 / 确认中）；
- ``710012001`` = 登录态失效。

与前者的差别只有两点：账号来自 ``doubaowork.credentials`` 的账号池（不是
从一份浏览器 cookie 里拆 ``multi_sids``），且每个账号的 cookie 头直接用
``Account.cookie_header()`` 拼好传给底层 ``_post``。

失败语义（「谁坏了」与「没得领」分开）：
- 登录失效（HTTP 401 / 业务码 710012001）→ 账号级原因「登录态失效」，
  标记 ``credentials.mark_disabled(uid, "login_required")``（与对话 failover
  同一个标记，该号在对话池也会被跳过），**不影响其它账号**；
- 未参加活动（detail 回 ``code=2``）→ 该号标 ``inactive``，不算查询失败；
- 其它错误（网络/超时/无法解析）→ 该号标查询失败并带原因。
"""
from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from ..core.checkin import SOURCE_INFERRED, next_daily_reset
from ..doubao import checkin_http as upstream
from . import credentials

log = logging.getLogger(__name__)

#: 单次 HTTP 请求超时（秒）。
TIMEOUT = 20.0
#: 多账号并发查询的线程数上限。
MAX_WORKERS = 4
#: 领取后复查 detail 的轮询窗口（秒）：领取接口返回后 ``checked_in_today``
#: 有时要一两秒才翻转，纯 HTTP 没有页面上下文，只能短轮询。
POLL_SECONDS = 4.0

#: 登录失效的业务码（与 ``doubao.checkin_http`` 同源）。
LOGIN_REQUIRED_CODE = 710012001

#: 逐账号 outcome（沿用 checkin_http 的取值，上层按结果码判断）。
OUTCOME_CLAIMED = upstream.OUTCOME_CLAIMED
OUTCOME_ALREADY = upstream.OUTCOME_ALREADY
OUTCOME_NOT_ELIGIBLE = upstream.OUTCOME_NOT_ELIGIBLE
OUTCOME_PENDING = upstream.OUTCOME_PENDING
OUTCOME_INACTIVE = upstream.OUTCOME_INACTIVE
OUTCOME_LOGIN_REQUIRED = "login_required"
OUTCOME_CLAIMABLE = "claimable"
OUTCOME_ERROR = upstream.OUTCOME_ERROR


@dataclass
class AccountCheckin:
    """一次账号级签到查询/领取的结果（聚合前的中间形状）。"""

    account: credentials.Account
    index: int
    uid: str
    name: str
    checked_in: bool = False
    claimable: bool = False
    claimed: bool = False
    outcome: str = OUTCOME_ERROR
    message: str = ""
    daily_credit: float | None = None

    @property
    def ok(self) -> bool:
        return self.outcome in (OUTCOME_ALREADY, OUTCOME_CLAIMED)

    @property
    def login_required(self) -> bool:
        return self.outcome == OUTCOME_LOGIN_REQUIRED


# ---------------------------------------------------------------------------
# 单账号：查询 / 领取
# ---------------------------------------------------------------------------


def _is_login_required_payload(data: Any) -> bool:
    """业务码 710012001 = 登录态失效。"""
    if not isinstance(data, dict):
        return False
    try:
        return int(data.get("code")) == LOGIN_REQUIRED_CODE
    except (TypeError, ValueError):
        return False


def _is_inactive_payload(data: Any) -> bool:
    """detail 回 ``code=2`` = 该号未参加活动（不是查询失败）。"""
    if not isinstance(data, dict):
        return False
    try:
        return int(data.get("code")) == 2
    except (TypeError, ValueError):
        return False


def _describe_failure(status: int, data: Any, error: str = "") -> str:
    """把一次 detail/claim 的失败翻成人看得懂的原因。"""
    if status != 200:
        return error or f"http {status}"
    if _is_login_required_payload(data):
        return "登录态失效（请重新导入该账号的 Cookie）"
    if _is_inactive_payload(data):
        return "该账号未参加此活动（campaign not found）"
    if isinstance(data, dict):
        code = data.get("code")
        msg = str(data.get("msg") or data.get("message") or "").strip()
        return f"code {code} {msg}".strip() or "上游返回错误"
    return "detail 响应无法解析"


def _detail(acc: credentials.Account, *, timeout: float) -> tuple[dict[str, Any] | None,
                                                                  int, Any, str]:
    """调一次 detail 查询，返回 ``(parsed_detail, http_status, payload, error)``。"""
    res = upstream._post(
        upstream.DETAIL_PATH, upstream._detail_body(), acc.cookie_header(), timeout)
    parsed = upstream.parse_detail(res.data) if res.status == 200 else None
    return parsed, res.status, res.data, res.error


def _login_required_result(item: AccountCheckin) -> AccountCheckin:
    item.outcome = OUTCOME_LOGIN_REQUIRED
    item.checked_in = False
    item.claimable = False
    item.message = "登录态失效（请重新导入该账号的 Cookie）"
    return item


def _mark_account_state(acc: credentials.Account, outcome: str) -> None:
    """把账号级结果回写账号池（登录失效禁用 / 正常恢复）。"""
    if outcome == OUTCOME_LOGIN_REQUIRED:
        credentials.mark_disabled(acc.uid, "login_required")
        log.info("doubaowork checkin: 账号 %s 登录失效，已标记失效", acc.uid[-4:])
    elif outcome in (OUTCOME_CLAIMED, OUTCOME_ALREADY):
        credentials.mark_ok(acc.uid)


def checkin_account(acc: credentials.Account, index: int, *,
                    timeout: float = TIMEOUT) -> AccountCheckin:
    """查一个账号的签到状态（不发领取请求）。"""
    item = AccountCheckin(
        account=acc, index=index, uid=acc.uid,
        name=acc.nickname or f"#{index}",
    )
    try:
        detail, status, data, error = _detail(acc, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - 单号异常不能打挂整页
        item.outcome = OUTCOME_ERROR
        item.message = f"查询异常：{type(exc).__name__}"
        return item
    if detail is None:
        if _is_login_required_payload(data):
            return _login_required_result(item)
        if _is_inactive_payload(data):
            item.outcome = OUTCOME_INACTIVE
            item.message = "该账号未参加此活动"
            return item
        item.outcome = OUTCOME_ERROR
        item.message = _describe_failure(status, data, error)
        return item
    item.daily_credit = detail.get("daily_credit")
    if detail.get("checked_in"):
        item.checked_in = True
        item.outcome = OUTCOME_ALREADY
        item.message = "今日已签到"
        return item
    if detail.get("claimable"):
        item.claimable = True
        item.outcome = OUTCOME_CLAIMABLE
        item.message = "可领取"
        return item
    item.outcome = OUTCOME_NOT_ELIGIBLE
    item.message = "今日暂无可领签到"
    return item


def claim_account(acc: credentials.Account, index: int, *,
                  timeout: float = TIMEOUT, poll_seconds: float = POLL_SECONDS
                  ) -> AccountCheckin:
    """对一个账号「查状态 → 未签则领 → 复查 detail 确认」。"""
    item = checkin_account(acc, index, timeout=timeout)
    if item.outcome in (OUTCOME_ALREADY, OUTCOME_INACTIVE, OUTCOME_LOGIN_REQUIRED):
        return item
    if item.outcome == OUTCOME_ERROR:
        return item
    if not item.claimable:
        return item
    # 可领：调新领取接口。
    try:
        res = upstream._post(
            upstream.CLAIM_PATH, upstream._claim_body(), acc.cookie_header(), timeout)
    except Exception as exc:  # noqa: BLE001
        item.outcome = OUTCOME_ERROR
        item.message = f"领取异常：{type(exc).__name__}"
        return item
    if res.status != 200:
        if _is_login_required_payload(res.data):
            return _login_required_result(item)
        item.outcome = OUTCOME_ERROR
        item.message = res.error or f"http {res.status}"
        return item
    outcome, message = upstream.classify_claim(res.data)
    if outcome == OUTCOME_ERROR and _is_login_required_payload(res.data):
        return _login_required_result(item)
    item.outcome = outcome
    item.message = message
    if outcome not in (OUTCOME_CLAIMED, OUTCOME_PENDING):
        return item
    # 成功与否只认复查：detail 的 checked_in_today 翻 true 才算到账。
    claimed_by_us = outcome == OUTCOME_CLAIMED
    deadline = time.monotonic() + max(poll_seconds, 0.0)
    while True:
        fresh, status, data, error = _detail(acc, timeout=timeout)
        if fresh is not None and fresh.get("checked_in"):
            item.checked_in = True
            item.claimable = False
            item.claimed = claimed_by_us
            item.outcome = OUTCOME_CLAIMED if claimed_by_us else OUTCOME_ALREADY
            item.daily_credit = fresh.get("daily_credit") or item.daily_credit
            item.message = "签到成功" if claimed_by_us else "今日已签到"
            return item
        if fresh is None and _is_login_required_payload(data):
            return _login_required_result(item)
        if time.monotonic() >= deadline:
            break
        time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
    # 没确认到翻转：保留 outcome 供上层记原因，但不当成功。
    item.checked_in = False
    item.claimable = True
    item.message = message or "领取后复查未确认（稍后重试）"
    if outcome == OUTCOME_CLAIMED:
        item.outcome = OUTCOME_ERROR
    return item


# ---------------------------------------------------------------------------
# 多账号聚合
# ---------------------------------------------------------------------------


def _public_item(item: AccountCheckin) -> dict[str, Any]:
    """逐账号明细（benefits_checkin.js ``accounts[]`` 的形状）。

    前端约定（benefits.js ``checkinAccountState``）：
    - ``error`` / ``ok === false`` → 红「查询失败」，账号行展示 ``error``；
    - ``inactive`` → 「无活动」；
    - ``claimable && !checked_in`` → 黄「可领」；
    - 其余 → 绿「已签到」。
    """
    out: dict[str, Any] = {
        "index": item.index,
        "id": item.uid,
        "name": item.name,
        "checked_in": bool(item.checked_in),
        "claimable": bool(item.claimable) and not item.checked_in,
        "daily_credit": item.daily_credit,
        "message": item.message or None,
    }
    if item.outcome == OUTCOME_INACTIVE:
        out["inactive"] = True
    if item.outcome == OUTCOME_LOGIN_REQUIRED:
        out["error"] = item.message
        out["ok"] = False
        out["login_required"] = True
    elif item.outcome == OUTCOME_ERROR:
        out["error"] = item.message or "查询失败"
        out["ok"] = False
    elif item.outcome == OUTCOME_PENDING:
        out["ok"] = False
    else:
        # 已签 / 刚领到 / 可领 / 没得领都算正常回答（不是查询失败）。
        out["ok"] = True
    return out


def _aggregate(results: list[AccountCheckin]) -> dict[str, Any]:
    details: list[dict[str, Any]] = []
    claimable: list[str] = []
    signed: list[str] = []
    failed = 0
    total_credit = 0.0
    for r in results:
        if r.outcome in (OUTCOME_ERROR, OUTCOME_LOGIN_REQUIRED):
            failed += 1
        if r.checked_in:
            signed.append(f"#{r.index}")
            if isinstance(r.daily_credit, (int, float)):
                total_credit += r.daily_credit
        elif r.claimable:
            claimable.append(f"#{r.index}")
        details.append(_public_item(r))
    status: dict[str, Any] = {
        "checked_in": bool(signed) and not claimable,
        "claimable": bool(claimable),
        "accounts": details,
        "next_ts": next_daily_reset(),
        "next_ts_source": SOURCE_INFERRED,
        "message": "",
    }
    if claimable:
        status["message"] = f"账号 {'、'.join(claimable)} 可领"
    elif signed:
        status["message"] = f"账号 {'、'.join(signed)} 已签"
    if failed:
        status["message"] = (status["message"] + "；" if status["message"] else "") + \
            f"（{failed}/{len(results)} 个账号查询失败）"
    if total_credit:
        status["daily_credit"] = total_credit
    return status


def _run_parallel(fn: Any, accounts: list[credentials.Account]) -> list[AccountCheckin]:
    """多账号并发展开（单号只要 1 个请求，线程数封顶 4）。"""
    if not accounts:
        return []
    workers = min(len(accounts), MAX_WORKERS)
    if workers <= 1:
        return [fn(acc, 1) for acc in accounts]
    results: list[AccountCheckin | None] = [None] * len(accounts)
    with ThreadPoolExecutor(max_workers=workers,
                            thread_name_prefix="doubaowork-checkin") as pool:
        futures = [pool.submit(fn, acc, pos) for pos, acc in enumerate(accounts, 1)]
        for pos, fut in enumerate(futures):
            try:
                results[pos] = fut.result()
            except Exception as exc:  # noqa: BLE001 - 线程内异常兜成失败条目
                results[pos] = AccountCheckin(
                    account=accounts[pos], index=pos + 1, uid=accounts[pos].uid,
                    name=accounts[pos].nickname or f"#{pos + 1}",
                    outcome=OUTCOME_ERROR,
                    message=f"查询异常：{type(exc).__name__}",
                )
    return [r for r in results if r is not None]


def _all_accounts() -> list[credentials.Account]:
    return list(credentials.list_accounts())


def fetch_status(*, timeout: float = TIMEOUT) -> dict[str, Any] | None:
    """查所有账号（含失效号，如实展示原因）的签到状态。"""
    accounts = _all_accounts()
    if not accounts:
        return {
            "checked_in": False, "claimable": False, "accounts": [],
            "message": "未导入账号", "query_failed": True,
        }
    results = _run_parallel(
        lambda acc, idx: checkin_account(acc, idx, timeout=timeout), accounts)
    for r in results:
        _mark_account_state(r.account, r.outcome)
    return _aggregate(results)


def claim(*, timeout: float = TIMEOUT, poll_seconds: float = POLL_SECONDS
          ) -> dict[str, Any] | None:
    """遍历所有账号签到（已签跳过，未签领一次后复查确认）。"""
    accounts = _all_accounts()
    if not accounts:
        return {
            "checked_in": False, "claimable": False, "accounts": [],
            "message": "未导入账号", "query_failed": True,
        }
    results = _run_parallel(
        lambda acc, idx: claim_account(acc, idx, timeout=timeout,
                                       poll_seconds=poll_seconds), accounts)
    for r in results:
        _mark_account_state(r.account, r.outcome)
    status = _aggregate(results)
    claimed = [r for r in results if r.claimed]
    already = [r for r in results if r.outcome == OUTCOME_ALREADY and r.checked_in]
    if claimed:
        credits = [r.daily_credit for r in claimed
                   if isinstance(r.daily_credit, (int, float))]
        if credits:
            status["extra_credits"] = sum(credits)
        status["message"] = f"签到成功（{len(claimed)} 个账号）"
        return status
    if already and not status.get("claimable"):
        status["message"] = "今日已签到（上游记录）"
        return status
    # 没签成：某个号领取只回了「确认中」或失败，或仍有可领的号。
    status["message"] = "；".join(
        f"#{r.index} {r.message or r.outcome}" for r in results)[:300] or "豆包工作签到未确认"
    status["error"] = True
    return status
