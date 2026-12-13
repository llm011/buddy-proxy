"""MiniMax Code「每日签到」——走**托管网关的签到接口**，不操作桌面客户端界面。

旧实现（2026-12 之前）用 ``osascript`` 通过 macOS 辅助功能去点
``com.minimax.agent.cn`` 窗口里的「签到得 N」按钮。那套做法要求客户端开着、
中文界面、侧栏展开、宿主有辅助功能权限，任何一环不对就签到失败，而且签名
只能在界面回执里读。

现在改成和桌面端 ``app.asar`` 里同一组接口（2026-12-14 实测）：

- ``GET  {domain}/minimax-cloud/api/v1/signin/status?timezone_id=<IANA>``
  → ``{data: {scene, days: [{day_no, points, status, is_today, bonus_points}]}}``
  ``status`` 枚举：1 未到、2 今日可签、3 已签（4 冻结）。``is_today && status==2``
  就是「今天能签」。
- ``POST {domain}/minimax-cloud/api/v1/signin/claim?timezone_id=<IANA>``
  → ``{data: {day_no, points, expire_at_ms, claim_id, claim_result, panel}}``
  ``claim_result``：1 本次领到（首次），2 今日已领（幂等，不重复发）。其余值
  视为失败。
- ``GET  {domain}/minimax-cloud/api/v1/credit/details?timezone_id=<IANA>``
  → 积分明细；签到奖励是 ``credit_type == 2``（免费积分，30 天有效、仅限
  MiniMax Code）那一类，可用来向用户报「当前有多少免费积分」。

认证与模型请求**同一个 Bearer token**（``mcode-public`` 设备码拿到的
``mmoat_`` 会话），见 :mod:`minimax_code_oauth`。``timezone_id`` 必须是 IANA
时区名（``Asia/Shanghai``）；传 ``28800`` 这类 UTC 偏移会被上游 400
``1406010011 invalid timezone_id``。

**是否启用**看有没有 OAuth 登录凭据，不再看本机哨兵文件 + 辅助功能权限。

为什么不去 ``benefits`` 层加「已签到」的落盘：``claim_result == 2`` 本身就是
上游给的幂等回执，拿到它就等于确认「今天已签」，不必再靠本地日期标记——日期
标记在时区、跨设备、清状态时都会和上游对不上。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import minimax_code_oauth as oauth

log = logging.getLogger(__name__)

#: 签到 / 积分接口的域（与模型托管网关同域，但走的是 ``/minimax-cloud`` 前缀）。
_SIGNIN_DOMAIN = "https://agent.minimax.cn"
_SIGNIN_STATUS = "/minimax-cloud/api/v1/signin/status"
_SIGNIN_CLAIM = "/minimax-cloud/api/v1/signin/claim"
_CREDIT_DETAILS = "/minimax-cloud/api/v1/credit/details"

#: 签到按**哪个时区**判「今天」。签到日边界由客户端本地时区决定，桌面端传的也
#: 是本机 IANA 时区；宿主在北京时间就用 ``Asia/Shanghai``（可用环境变量覆盖）。
_DEFAULT_TIMEZONE = "Asia/Shanghai"

#: ``days[].status`` 枚举（来自桌面端 ``app.asar`` 的类型定义）。
_STATUS_CLAIMED = 3
_STATUS_CLAIMABLE = 2

#: ``signin/claim`` 的 ``claim_result``：1 本次领到，2 今日已领（幂等成功）。
_CLAIM_OK = frozenset({1, 2})

#: 免费积分（签到奖励）的 ``credit_type``。
_CREDIT_TYPE_FREE = 2

_LOCK = threading.Lock()

_TIMEOUT_S = 20.0


def timezone_id() -> str:
    value = os.environ.get("MINIMAX_CODE_SIGNIN_TIMEZONE", "").strip()
    return value or _DEFAULT_TIMEZONE


# ---------------------------------------------------------------------------
# 底层调用
# ---------------------------------------------------------------------------

class _SigninError(RuntimeError):
    """签到接口返回非 0 ``base_resp`` / HTTP 错误 / 连接失败。"""


def _request(path: str, *, method: str = "GET",
             flat: bool = False) -> dict[str, Any]:
    """带 Bearer token 调签到接口，返回 payload。

    多数接口回 ``{data: {...}, base_resp: {...}}``；``credit/details`` 例外，
    业务字段（``details`` / ``total_count``）直接挂在顶层、没有 ``data`` 包一层
    （2026-12-14 实测），这种形状用 ``flat=True`` 原样返回整份 payload。
    """
    token = oauth.access_token()
    params = {"timezone_id": timezone_id()}
    url = f"{_SIGNIN_DOMAIN}{path}?{urllib.parse.urlencode(params)}"
    body = b"" if method == "POST" else None
    req = urllib.request.Request(url, data=body, method=method, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as resp:
            payload = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raw = exc.read()[:500].decode(errors="replace")
        raise _SigninError(f"{path} HTTP {exc.code}: {raw}") from exc
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise _SigninError(f"{path} 请求失败: {exc}") from exc
    if not isinstance(payload, dict):
        raise _SigninError(f"{path} 响应不是 JSON 对象")
    base = payload.get("base_resp")
    if isinstance(base, dict):
        code = base.get("status_code")
        if isinstance(code, (int, float)) and code != 0:
            raise _SigninError(
                f"{path} 上游 {int(code)}: {base.get('status_msg') or ''}")
    if flat:
        return payload
    data = payload.get("data")
    if not isinstance(data, dict):
        raise _SigninError(f"{path} 响应缺少 data")
    return data


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------

def _today_day(panel: dict[str, Any]) -> dict[str, Any] | None:
    days = panel.get("days")
    if not isinstance(days, list):
        return None
    for day in days:
        if isinstance(day, dict) and day.get("is_today"):
            return day
    return None


def _streak(panel: dict[str, Any]) -> int:
    """到今天为止连续签到天数——与桌面端 ``o()`` 的口径一致。"""
    days = panel.get("days")
    if not isinstance(days, list):
        return 0
    ordered = sorted((d for d in days if isinstance(d, dict)),
                     key=lambda d: d.get("day_no") or 0)
    index = next((i for i, d in enumerate(ordered) if d.get("is_today")), -1)
    if index < 0:
        return 0
    status = ordered[index].get("status")
    cursor = index if status == _STATUS_CLAIMED else index - 1 if status == _STATUS_CLAIMABLE else -1
    count = 0
    while cursor >= 0 and ordered[cursor].get("status") == _STATUS_CLAIMED:
        count += 1
        cursor -= 1
    return count


def _status_from_panel(panel: dict[str, Any]) -> dict[str, Any]:
    today = _today_day(panel) or {}
    done = today.get("status") == _STATUS_CLAIMED
    claimable = today.get("status") == _STATUS_CLAIMABLE
    points = today.get("points")
    streak = _streak(panel)
    if done:
        message = f"今日已签到（第 {today.get('day_no')} 天，连续 {streak} 天）"
    elif claimable:
        hint = f"，连续 {streak} 天" if streak else ""
        message = f"今日可签到{hint}：+{points} 积分"
    else:
        message = "今日暂不可签到"
    return {
        "checked_in": done,
        "claimable": claimable,
        "message": message,
        "streak": streak,
        "day_no": today.get("day_no"),
        "daily_points": points,
        "next_ts": None,
    }


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------

def enabled() -> bool:
    """有 MiniMax Code 的 OAuth 登录凭据才支持签到（接口跟着 token 走）。"""
    return oauth.is_logged_in()


def status() -> dict[str, Any] | None:
    """今日签到状态；未登录返回 None（与 benefits 的「不支持」口径一致）。"""
    if not enabled():
        return None
    try:
        panel = _request(_SIGNIN_STATUS)
    except (oauth.MiniMaxCodeAuthError, _SigninError) as exc:
        log.warning("minimax-code 签到状态查询失败：%s", exc)
        return {"checked_in": False, "claimable": False,
                "query_failed": True, "message": f"签到状态查询失败：{exc}"}
    return _status_from_panel(panel)


def claim() -> dict[str, Any]:
    """领取今日签到；已签过（``claim_result == 2``）视为幂等成功。"""
    if not enabled():
        raise RuntimeError("minimax-code 未登录：运行 buddy login minimax-code")
    with _LOCK:
        try:
            data = _request(_SIGNIN_CLAIM, method="POST")
        except (oauth.MiniMaxCodeAuthError, _SigninError) as exc:
            raise RuntimeError(f"签到失败：{exc}") from exc
    result = data.get("claim_result")
    if result not in _CLAIM_OK:
        raise RuntimeError(f"签到失败：上游返回 claim_result={result}")
    points = data.get("points")
    day_no = data.get("day_no")
    already = result == 2
    if already:
        message = f"今日已签到（第 {day_no} 天，{points} 积分已到账）"
    else:
        message = f"签到成功 +{points} 积分（第 {day_no} 天）"
    panel = data.get("panel")
    streak = _streak(panel) if isinstance(panel, dict) else 0
    return {
        "ok": True,
        "already": already,
        "checked_in": True,
        "claimable": False,
        "credits": points,
        "daily_credit": points,
        "streak": streak,
        "day_no": day_no,
        "message": message,
    }


def free_credits() -> dict[str, Any] | None:
    """汇总免费积分（签到奖励）台账；未登录或查询失败返回 None。

    只做**只读**的加分项，供额度 / 健康视图展示，不影响签到本身。
    """
    if not enabled():
        return None
    try:
        data = _request(_CREDIT_DETAILS, flat=True)
    except (oauth.MiniMaxCodeAuthError, _SigninError) as exc:
        log.debug("minimax-code 积分明细查询失败：%s", exc)
        return None
    details = data.get("details")
    if not isinstance(details, list):
        return None
    total = 0.0
    remaining = 0.0
    grants = 0
    for row in details:
        if not isinstance(row, dict) or row.get("credit_type") != _CREDIT_TYPE_FREE:
            continue
        try:
            granted = float(row.get("granted_amount") or 0)
            left = float(row.get("remaining_amount") or 0)
        except (TypeError, ValueError):
            continue
        # 「合计 / 笔数」报历史发放（含已用完的笔），「剩余」只累计还有余额的：
        # 签到记录用完一笔就从笔数里消失，会让「X 笔合计」越签越少、看不懂。
        total += granted
        grants += 1
        if left > 0:
            remaining += left
    if not grants:
        return None
    return {"remaining": round(remaining, 2), "granted": round(total, 2),
            "grants": grants}
