"""JoyCode 本机登录态、签名管理接口与登录奖励。"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

import httpx

from .discovery import app_version, joycode_home

log = logging.getLogger(__name__)

_SIGNING_KEY = "0691a3f0b37b4a85aeb63ad0fc7db3ed"
_QUOTA_PATH = "/api/saas/point/v1/getNewIdePoint"
_GRANT_PATH = "/api/saas/points/v1/grant"
_USER_PATH = "/api/saas/user/v2/userInfo"
_TIMEOUT = httpx.Timeout(connect=10.0, read=20.0, write=10.0, pool=10.0)


class JoyCodeAuthError(RuntimeError):
    pass


@dataclass(frozen=True)
class AuthContext:
    pt_key: str
    login_type: str
    tenant: str
    base_url: str
    color_base_url: str
    account_id: str
    display_name: str

    def headers(self) -> dict[str, str]:
        return {
            "ptKey": self.pt_key,
            "loginType": self.login_type,
            "tenant": self.tenant,
            "content-type": "application/json",
        }


def load_auth() -> AuthContext:
    try:
        data = json.loads((joycode_home() / "auth.json").read_text("utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        raise JoyCodeAuthError("未找到 JoyCode 登录态，请在 JoyCode 桌面端重新登录") from exc
    tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
    pt_key = str(tokens.get("refresh_token") or data.get("refresh_token") or "")
    base_url = str(data.get("base_url") or "").rstrip("/")
    if not pt_key or not base_url:
        raise JoyCodeAuthError("JoyCode 登录态不完整，请在 JoyCode 桌面端重新登录")
    return AuthContext(
        pt_key=pt_key,
        login_type=str(data.get("login_type") or data.get("loginType") or "PIN_JD_CLOUD"),
        tenant=str(data.get("tenant") or ""),
        base_url=base_url,
        color_base_url=str(data.get("color_base_url") or "").rstrip("/"),
        account_id=str(data.get("userId") or tokens.get("account_id") or "joycode"),
        display_name=str(data.get("realName") or data.get("userName") or "JoyCode"),
    )


def _request(auth: AuthContext, path: str, function_id: str) -> str:
    if not auth.color_base_url:
        return f"{auth.base_url}{path}"
    params: dict[str, str] = {
        "appid": "joycode_ide",
        "functionId": function_id,
        "t": str(int(time.time() * 1000)),
    }
    message = "&".join(params[key] for key in sorted(params) if params[key])
    params["sign"] = hmac.new(
        _SIGNING_KEY.encode(), message.encode(), hashlib.sha256,
    ).hexdigest()
    return f"{auth.color_base_url}/api?{urlencode(params)}"


def _post(path: str, function_id: str, *, extra_headers: dict[str, str] | None = None,
          auth: AuthContext | None = None) -> dict[str, Any]:
    auth = auth or load_auth()
    try:
        with httpx.Client(timeout=_TIMEOUT) as client:
            response = client.post(
                _request(auth, path, function_id), json={},
                headers={**auth.headers(), **(extra_headers or {})},
            )
    except httpx.HTTPError as exc:
        raise RuntimeError(f"JoyCode 管理接口网络错误: {type(exc).__name__}") from exc
    if response.status_code in (401, 403):
        raise JoyCodeAuthError("JoyCode 登录态已失效，请在 JoyCode 桌面端重新登录")
    if response.status_code != 200:
        raise RuntimeError(f"JoyCode 管理接口 HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError("JoyCode 管理接口返回非 JSON") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("JoyCode 管理接口返回结构异常")
    code = payload.get("code")
    if code not in (None, 0, "0", 200, "200") and not payload.get("success"):
        message = str(payload.get("message") or payload.get("msg") or "上游业务错误")
        raise RuntimeError(f"JoyCode 管理接口：{message}")
    return payload


def _result(payload: dict[str, Any]) -> dict[str, Any]:
    result = payload.get("result") or payload.get("data") or payload
    return result if isinstance(result, dict) else {}


def fetch_user_info() -> dict[str, Any]:
    auth = load_auth()
    try:
        with httpx.Client(timeout=_TIMEOUT) as client:
            response = client.get(f"{auth.base_url}{_USER_PATH}", headers=auth.headers())
    except httpx.HTTPError as exc:
        raise RuntimeError(f"JoyCode 用户信息查询网络错误: {type(exc).__name__}") from exc
    if response.status_code in (401, 403):
        raise JoyCodeAuthError("JoyCode 登录态已失效，请在 JoyCode 桌面端重新登录")
    if response.status_code != 200:
        raise RuntimeError(f"JoyCode 用户信息查询 HTTP {response.status_code}")
    payload = response.json()
    return _result(payload)


def _number(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _expire_ts(text: Any) -> int | None:
    if not isinstance(text, str):
        return None
    for fmt in ("有效期至 %Y年%m月%d日", "%Y年%m月%d日", "%Y-%m-%d"):
        try:
            return int(datetime.strptime(text.strip(), fmt).timestamp())
        except ValueError:
            continue
    return None


def quota() -> dict[str, Any]:
    payload = _post(_QUOTA_PATH, "get_newpoint_ide")
    result = _result(payload)
    items = []
    for entry in result.get("usageItems") or []:
        if not isinstance(entry, dict):
            continue
        total = _number(entry.get("total"))
        used = _number(entry.get("used"))
        remaining = _number(entry.get("remain")) if entry.get("remain") is not None else max(total - used, 0)
        badge = str(entry.get("badge") or "").strip()
        items.append({
            "label": str(entry.get("title") or "套餐积分"),
            "used": used,
            "total": total,
            "remaining": remaining,
            "percent": round(used / total * 100, 2) if total else 0.0,
            "reset_ts": None,
            "expire_ts": _expire_ts(entry.get("expireText")),
            "unit": "points",
        })
    if not items:
        raise RuntimeError("JoyCode 额度响应没有 usageItems")
    return {"items": items, "level": str(result.get("title") or badge or "JoyCode")}


def checkin_status() -> dict[str, Any]:
    try:
        load_auth()
    except JoyCodeAuthError as exc:
        return {"checked_in": False, "claimable": False, "query_failed": True,
                "message": str(exc)}
    return {
        "checked_in": False,
        "claimable": True,
        "record_only": True,
        "message": "每日登录奖励由代理定时触发；官方不提供上游签到状态，完成状态以本地领取记录为准",
    }


def checkin_claim() -> dict[str, Any]:
    # 官方桌面端登录同步时调用该接口；重复调用由上游幂等处理。
    _post(_GRANT_PATH, "points_grant", extra_headers={
        "X-JoyCode-Caller": "IDE",
        "X-JoyCode-IDE-Version": app_version(),
    })
    return {
        "checked_in": True,
        "claimable": False,
        "record_only": True,
        "message": "已触发每日登录奖励；官方不提供到账状态，积分变化请看额度面板",
    }
