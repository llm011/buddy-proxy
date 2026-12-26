"""豆包每日签到 —— 纯 HTTP 通道（不依赖 CDP 页面上下文）。

2026-12-27 实测（豆包工作 2.42.17）：

- 旧领取接口 ``POST /alice/ug/campaign/landing/checkin`` 已经废掉：主 App 原生
  「立即签到」按钮自己发的就是它，返回 ``code=710010702 系统错误``，页面同时
  弹「签到失败，请稍后重试」。所以 CDP 点按钮那条路不再可靠，只能当兜底。
- 新的领取接口是 ``POST /alice/ug/campaign/item/reward/claim/``，body 用
  ``campaign_item_code``（写成 ``campaign_code`` 会报 ``710010202``）：
  ``{"task_id": "", "campaign_group_code": "pc_incentive_task_mvp_v3",
  "campaign_item_code": "daily_signin"}``。
- 状态查询 ``POST /alice/ug/campaign/v3/detail/`` 纯 HTTP 直接可通，不需要
  浏览器里的 ``msToken`` / ``a_bogus``。之前「纯 Python 调 detail 报 710010702」
  来自缩得太干净的 query：真页面的 query 带 ``doubao_device_platform=web`` +
  ``web_platform=work_desktop`` + ``aid=497858``；豆包桌面端那套
  ``aid=1044603`` 也能拿到 ``code: 0``，本模块用后者。

领取响应的 ``biz_error`` 语义（前端 9653 chunk 的成功码表是 ``0/4/6``）：
``code=2``「当前暂不符合领取条件」、``code=3``「领取结果确认中，请稍后重试」，
没有 ``biz_error`` 或 code 在成功码表里才算成功。**领取成功不看响应本身**：
必须复查 ``detail`` 的 ``checked_in_today`` 翻成 ``true`` 才算到账。

多账号：同一浏览器 profile 的 ``multi_sids`` cookie 是
``uid:sessionid|uid:sessionid|...``（URL 编码）。把 ``sessionid`` /
``sessionid_ss`` / ``sid_tt`` 换成目标账号的值、其余设备级 cookie（``ttwid``
/ ``odin_tt`` / ``passport_csrf_token`` …）沿用，即可逐个号查询与领取。
"""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from ..core.checkin import SOURCE_INFERRED, next_daily_reset
from .checkin import _is_business_ok, _parse_status

log = logging.getLogger(__name__)

ORIGIN = "https://www.doubao.com"
DETAIL_PATH = "/alice/ug/campaign/v3/detail/"
CLAIM_PATH = "/alice/ug/campaign/item/reward/claim/"
CAMPAIGN_GROUP = "pc_incentive_task_mvp_v3"
ITEM_CODE = "daily_signin"

#: 豆包桌面端（豆包工作）的 query 参数；页面自己那套 ``aid=497858`` 与这套
#: 都能让 detail 返回 ``code: 0``。
_QUERY = (
    "?version_code=20800&language=zh&device_platform=web"
    "&doubao_device_platform=desktop&aid=1044603&real_aid=1044603"
    "&pkg_type=release_version&pc_version=2.40.19&region=CN&sys_region=CN"
    "&samantha_web=1&web_platform=desktop&use-olympus-account=1&runtime=web"
)

#: UA 尾巴带豆包工作客户端版本，服务端会从 UA 取客户端标识。
_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36 "
    "SamanthaDoubaoWork/2.42.17"
)

#: 账号级 cookie：换账号时只替换这几个，其它共享设备 cookie 原样沿用。
_SESSION_COOKIE_KEYS = ("sessionid", "sessionid_ss", "sid_tt")

#: ``biz_error.code`` 里前端认定为成功的码（见 9653 chunk）。
_SUCCESS_BIZ_CODES = ("0", "4", "6")

#: 逐账号结果原因码。
OUTCOME_CLAIMED = "claimed"
OUTCOME_ALREADY = "already"
OUTCOME_NOT_ELIGIBLE = "not_eligible"
OUTCOME_PENDING = "pending"
OUTCOME_INACTIVE = "inactive"
OUTCOME_ERROR = "error"

#: 成功类 outcome（查询口径下「已签 / 刚领到」都算好结果）。
GOOD_OUTCOMES = (OUTCOME_ALREADY, OUTCOME_CLAIMED)
#: 不算「查询失败」的 outcome（无活动 / 暂不可领只是没得领，不是接口坏了）。
NON_FAILURE_OUTCOMES = (*GOOD_OUTCOMES, OUTCOME_NOT_ELIGIBLE, OUTCOME_INACTIVE)


@dataclass
class DoubaoAccount:
    """一个豆包账号的最小凭证：uid + sessionid（+ 展示名）。"""

    uid: str
    sessionid: str
    nickname: str = ""
    current: bool = False
    index: int = 0

    @property
    def label(self) -> str:
        return self.nickname or self.uid or f"#{self.index}"


@dataclass
class HttpResult:
    """一次纯 HTTP 调用的结果（http 状态码 + 解析后的 JSON / 原文）。"""

    status: int = 0
    data: Any = None
    text: str = ""
    error: str = ""


def _decode_multi_sids(raw: str) -> list[tuple[str, str]]:
    """解析 ``multi_sids`` cookie：URL 编码的 ``uid:sessionid|uid:sessionid``。"""
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        decoded = urllib.parse.unquote(raw)
    except Exception:  # noqa: BLE001 - 脏 cookie 当作没有
        decoded = raw
    pairs: list[tuple[str, str]] = []
    for chunk in decoded.split("|"):
        chunk = chunk.strip()
        if ":" not in chunk:
            continue
        uid, sid = chunk.split(":", 1)
        uid, sid = uid.strip(), sid.strip()
        if uid and sid and (uid, sid) not in pairs:
            pairs.append((uid, sid))
    return pairs


def accounts_from_cookies(cookies: dict[str, str]) -> list[DoubaoAccount]:
    """从一份 cookie 里拆出全部豆包账号（当前激活号标 ``current`` 排第一）。"""
    if not isinstance(cookies, dict) or not cookies:
        return []
    active = str(cookies.get("sessionid") or "").strip()
    accounts: list[DoubaoAccount] = []
    for uid, sid in _decode_multi_sids(str(cookies.get("multi_sids") or "")):
        accounts.append(DoubaoAccount(
            uid=uid, sessionid=sid, current=bool(active and sid == active)))
    if active and not any(a.sessionid == active for a in accounts):
        accounts.insert(0, DoubaoAccount(uid="", sessionid=active, current=True))
    accounts.sort(key=lambda a: (not a.current,))
    for pos, acct in enumerate(accounts, 1):
        acct.index = pos
    return accounts


def cookie_header_for(account: DoubaoAccount, base_cookies: dict[str, str]) -> str:
    """把共享设备 cookie 与目标账号的 sessionid 拼成 Cookie 头。"""
    merged = {k: v for k, v in (base_cookies or {}).items()
              if k not in _SESSION_COOKIE_KEYS and v}
    for key in _SESSION_COOKIE_KEYS:
        merged[key] = account.sessionid
    return "; ".join(f"{k}={v}" for k, v in merged.items())


def _csrf_from_cookie_header(cookie_header: str) -> str:
    for pair in cookie_header.split(";"):
        part = pair.strip()
        if part.startswith("passport_csrf_token="):
            return part.split("=", 1)[1].strip()
    return ""


def _post(path: str, body: dict[str, Any], cookie_header: str,
          timeout: float = 20.0) -> HttpResult:
    """POST 一个 JSON 请求到豆包站点（纯 urllib，不带 a_bogus/msToken）。"""
    url = ORIGIN + path + _QUERY
    payload = json.dumps(body, separators=(",", ":")).encode()
    headers = {
        "Content-Type": "application/json",
        "Cookie": cookie_header,
        "Origin": ORIGIN,
        "Referer": ORIGIN + "/chat/",
        "User-Agent": _USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    csrf = _csrf_from_cookie_header(cookie_header)
    if csrf:
        headers["X-Tt-Passport-Csrf-Token"] = csrf
    req = urllib.request.Request(url, data=payload, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200) or 200
            text = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return HttpResult(status=exc.code, error=f"http {exc.code}")
    except Exception as exc:  # noqa: BLE001 - 网络错误交给上层记失败原因
        return HttpResult(status=0, error=f"{type(exc).__name__}: {exc}"[:200])
    data: Any = None
    if text:
        try:
            data = json.loads(text)
        except ValueError:
            data = None
    return HttpResult(status=status, data=data, text=text)


def _detail_body() -> dict[str, Any]:
    return {"campaign_group_code": CAMPAIGN_GROUP}


def _claim_body() -> dict[str, Any]:
    # 字段名是 campaign_item_code；写成 campaign_code 上游会回 710010202。
    return {"task_id": "", "campaign_group_code": CAMPAIGN_GROUP,
            "campaign_item_code": ITEM_CODE}


def parse_detail(payload: Any) -> dict[str, Any] | None:
    """解析 ``v3/detail`` 的 ``daily_signin`` 状态（复用 CDP 的解析口径）。"""
    if not _is_business_ok(200, payload):
        return None
    return _parse_status(payload)


def classify_claim(payload: Any) -> tuple[str, str]:
    """把领取响应归到结果码；返回 ``(outcome, message)``。

    成功只认「没有 biz_error 或 code 在 0/4/6」。有 biz_error 但不在成功码
    里时看 code：2 = 暂不符合条件；3 = 领取确认中（稍后重试）；其它按失败记
    原因。
    """
    if not isinstance(payload, dict):
        return OUTCOME_ERROR, "响应不是 JSON"
    code = payload.get("code")
    if str(code) not in ("0", "200"):
        msg = str(payload.get("msg") or payload.get("message") or "").strip()
        return OUTCOME_ERROR, f"code {code} {msg}".strip()
    data = payload.get("data")
    if not isinstance(data, dict):
        return OUTCOME_ERROR, "响应缺少 data"
    biz = data.get("biz_error")
    if not isinstance(biz, dict) or biz.get("code") is None \
            or str(biz.get("code")) in _SUCCESS_BIZ_CODES:
        return OUTCOME_CLAIMED, ""
    message = str(biz.get("message") or "").strip()
    try:
        biz_code = int(biz.get("code"))
    except (TypeError, ValueError):
        biz_code = None
    if biz_code == 2:
        return OUTCOME_NOT_ELIGIBLE, message or "当前暂不符合领取条件"
    if biz_code == 3:
        return OUTCOME_PENDING, message or "领取结果确认中，请稍后重试"
    return OUTCOME_ERROR, message or f"biz_error code {biz.get('code')}"


def _is_inactive_detail(res: HttpResult) -> bool:
    """detail 回 ``code=2 campaign not found`` = 这个号没参加活动（不是查询失败）。"""
    return (res.status == 200 and isinstance(res.data, dict)
            and res.data.get("code") == 2)


def _detail_error(res: HttpResult) -> str:
    if res.status != 200:
        return res.error or f"http {res.status}"
    data = res.data
    if isinstance(data, dict):
        code = data.get("code")
        msg = str(data.get("msg") or data.get("message") or "").strip()
        if code == 710012001:
            return "登录态失效（请重新登录豆包）"
        if code == 2:
            return "该账号未参加此活动（campaign not found）"
        return f"code {code} {msg}".strip()
    return "detail 响应无法解析"


def fetch_detail(account: DoubaoAccount, base_cookies: dict[str, str],
                 timeout: float = 20.0) -> tuple[dict[str, Any] | None, HttpResult]:
    """查询一个账号的签到状态。"""
    res = _post(DETAIL_PATH, _detail_body(),
                cookie_header_for(account, base_cookies), timeout)
    parsed = parse_detail(res.data) if res.status == 200 else None
    return parsed, res


def claim_reward(account: DoubaoAccount, base_cookies: dict[str, str],
                 timeout: float = 20.0) -> tuple[str, str, HttpResult]:
    """调用新领取接口，返回 ``(outcome, message, http_result)``。"""
    res = _post(CLAIM_PATH, _claim_body(),
                cookie_header_for(account, base_cookies), timeout)
    if res.status != 200:
        return OUTCOME_ERROR, res.error or f"http {res.status}", res
    outcome, message = classify_claim(res.data)
    return outcome, message, res


def checkin_account(account: DoubaoAccount, base_cookies: dict[str, str],
                    timeout: float = 20.0, *, poll_seconds: float = 0.0) -> dict[str, Any]:
    """对一个账号做「查状态 → 未签则领 → 复查 detail 确认」。

    ``poll_seconds`` > 0 时在领取后轮询 detail 至多这么多秒，等
    ``checked_in_today`` 翻转（领取接口返回后状态有时滞后）。
    """
    out: dict[str, Any] = {
        "account": account, "index": account.index, "uid": account.uid,
        "name": account.label, "checked_in": False, "claimable": False,
        "claimed": False, "outcome": OUTCOME_ERROR, "message": "",
        "daily_credit": None,
    }
    detail, res = fetch_detail(account, base_cookies, timeout)
    if detail is None:
        out["message"] = _detail_error(res)
        if _is_inactive_detail(res):
            out["outcome"] = OUTCOME_INACTIVE
        return out
    out["daily_credit"] = detail.get("daily_credit")
    if detail.get("checked_in"):
        out.update(checked_in=True, outcome=OUTCOME_ALREADY, message="今日已签到（上游记录）")
        return out
    if not detail.get("claimable"):
        out.update(outcome=OUTCOME_NOT_ELIGIBLE, message="今日暂无可领签到")
        return out
    out["claimable"] = True
    outcome, message, _res = claim_reward(account, base_cookies, timeout)
    out["outcome"], out["message"] = outcome, message
    if outcome not in (OUTCOME_CLAIMED, OUTCOME_PENDING):
        return out
    # 成功与否只认复查：detail 的 checked_in_today 翻 true 才算到账。
    deadline = time.monotonic() + max(poll_seconds, 0.0)
    while True:
        fresh, _ = fetch_detail(account, base_cookies, timeout)
        if fresh is not None and fresh.get("checked_in") and not fresh.get("claimable"):
            claimed_by_us = outcome == OUTCOME_CLAIMED
            out.update(
                checked_in=True, claimable=False, claimed=claimed_by_us,
                outcome=OUTCOME_CLAIMED if claimed_by_us else OUTCOME_ALREADY,
                daily_credit=fresh.get("daily_credit") or out["daily_credit"],
                message="签到成功" if claimed_by_us else "今日已签到（上游记录）")
            return out
        if time.monotonic() >= deadline:
            break
        time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
    # 没确认到翻转：保留 outcome 供上层记原因，但不当成功。
    out["message"] = message or "领取后复查未确认（稍后重试）"
    return out


def _detail_outcome(detail: dict[str, Any] | None) -> tuple[bool, bool, str, str]:
    """把 detail 结果翻成 ``(checked_in, claimable, outcome, message)``。"""
    if detail is None:
        return False, False, OUTCOME_ERROR, ""
    if detail.get("checked_in"):
        return True, False, OUTCOME_ALREADY, "今日已签到（上游记录）"
    if detail.get("claimable"):
        return False, True, OUTCOME_CLAIMED, ""
    return False, False, OUTCOME_NOT_ELIGIBLE, "今日暂无可领签到"


def _aggregate(results: list[dict[str, Any]]) -> dict[str, Any]:
    """把逐账号结果聚合成签到卡片要的状态（对齐全站多账号口径）。"""
    details: list[dict[str, Any]] = []
    claimable: list[str] = []
    signed: list[str] = []
    failed = 0
    total_credit = 0.0
    for r in results:
        acct: DoubaoAccount = r["account"]
        if r["outcome"] == OUTCOME_ERROR:
            failed += 1
        if r["checked_in"]:
            signed.append(f"#{acct.index}")
            if isinstance(r.get("daily_credit"), (int, float)):
                total_credit += r["daily_credit"]
        elif r["claimable"]:
            claimable.append(f"#{acct.index}")
        item: dict[str, Any] = {
            "index": acct.index,
            "id": acct.uid,
            "name": acct.label,
            "checked_in": bool(r["checked_in"]),
            "claimable": bool(r["claimable"]) and not r["checked_in"],
            "daily_credit": r.get("daily_credit"),
            "message": r.get("message"),
        }
        if r["outcome"] == OUTCOME_INACTIVE:
            item["inactive"] = True
        if r["outcome"] not in NON_FAILURE_OUTCOMES:
            item["error"] = r.get("message") or "查询失败"
            item["ok"] = False
        details.append(item)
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
        status["message"] = (status["message"] + " " if status["message"] else "") + \
            f"（{failed} 个账号查询失败）"
    if total_credit:
        status["daily_credit"] = total_credit
    return status


def cookies_from_client(client: Any) -> dict[str, str] | None:
    """通过现有 CDP 连接读豆包 cookie（``Network.getAllCookies``）。

    拿不到（连接没建、命令失败、无豆包 cookie）返回 ``None``，调用方退回
    CDP 页面路径。
    """
    ws = getattr(client, "_ws", None)
    if ws is None:
        return None
    lock = getattr(client, "_ws_lock", None)
    try:
        if lock is not None:
            with lock:
                resp = ws.cmd("Network.getAllCookies", {})
        else:
            resp = ws.cmd("Network.getAllCookies", {})
    except Exception as exc:  # noqa: BLE001 - 读取失败只当没有，别冒到面板
        log.debug("doubao checkin_http: getAllCookies failed: %s", type(exc).__name__)
        return None
    cookies = ((resp or {}).get("result") or {}).get("cookies") or []
    out: dict[str, str] = {}
    for c in cookies:
        if not isinstance(c, dict) or "doubao" not in str(c.get("domain") or ""):
            continue
        name, value = c.get("name"), c.get("value")
        if isinstance(name, str) and name and isinstance(value, str) and value:
            out[name] = value
    return out or None


def fetch_status(client: Any, timeout: float = 20.0) -> dict[str, Any] | None:
    """纯 HTTP 查所有账号的签到状态；拿不到 cookie 或全不可解析返回 ``None``。"""
    cookies = cookies_from_client(client)
    if not cookies:
        return None
    accounts = accounts_from_cookies(cookies)
    if not accounts:
        return None
    results: list[dict[str, Any]] = []
    for acct in accounts:
        detail, res = fetch_detail(acct, cookies, timeout)
        checked, claimable, outcome, message = _detail_outcome(detail)
        if detail is None:
            message = _detail_error(res)
            if _is_inactive_detail(res):
                outcome = OUTCOME_INACTIVE
        results.append({
            "account": acct, "checked_in": checked, "claimable": claimable,
            "claimed": False, "outcome": outcome,
            "daily_credit": (detail or {}).get("daily_credit"),
            "message": message,
        })
    if all(r["outcome"] == OUTCOME_ERROR for r in results):
        return None
    return _aggregate(results)


def claim(client: Any, timeout: float = 20.0, *, poll_seconds: float = 8.0) -> dict[str, Any] | None:
    """纯 HTTP 遍历所有账号签到；拿不到 cookie 返回 ``None`` 让调用方退回 CDP。"""
    cookies = cookies_from_client(client)
    if not cookies:
        return None
    accounts = accounts_from_cookies(cookies)
    if not accounts:
        return None
    results = [checkin_account(acct, cookies, timeout, poll_seconds=poll_seconds)
               for acct in accounts]
    status = _aggregate(results)
    claimed: list[dict[str, Any]] = [r for r in results if r["claimed"]]
    already: list[dict[str, Any]] = [
        r for r in results if r["outcome"] == OUTCOME_ALREADY and r["checked_in"]]
    if claimed:
        # 至少有一个号由本次调用领到（detail 复查已签）。
        credits = [r["daily_credit"] for r in claimed
                   if isinstance(r.get("daily_credit"), (int, float))]
        if credits:
            status["extra_credits"] = sum(credits)
        status["message"] = f"签到成功（{len(claimed)} 个账号）"
        return status
    if already and not status.get("claimable"):
        status["message"] = "今日已签到（上游记录）"
        return status
    # 没签成：某个号领取只回了「确认中」或失败，或仍有可领的号。
    # 标成 error，交回上层按失败记录（下一轮先查状态再决定是否领取）。
    status["message"] = "；".join(
        f"#{r['account'].index} {r.get('message') or r['outcome']}"
        for r in results)[:300] or "豆包签到未确认"
    status["error"] = True
    return status
