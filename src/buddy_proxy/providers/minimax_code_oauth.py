"""MiniMax Code 渠道的 OAuth 凭据管理（官方 ``mmx-cli`` 同款设备码流程）。

本模块**不读 MiniMax Code 桌面端的任何登录凭据**，也不伪装桌面端请求头：它用
的是官方 npm 包 ``mmx-cli``（MIT，https://github.com/MiniMax-AI/cli）暴露的
**公开设备码 OAuth**——用户在浏览器里自己点授权，scope 只有
``openid profile coding_plan``。整条链路都是官方支持的集成方式。

流程（与 ``mmx-cli`` 1.0.31 的实现逐字一致，2026-12-13 实测）：

1. ``POST {account}/oauth2/device/code``
   body：``client_id`` / ``scope`` / ``code_challenge``（PKCE S256）/ ``state``
   → ``{user_code, verification_uri, expired_in, interval}``
2. 用户在浏览器打开 ``verification_uri`` 填 ``user_code`` 授权
3. 轮询 ``POST {account}/oauth2/token``
   body：``grant_type=urn:ietf:params:oauth:grant-type:device_code`` + ``user_code``
   + ``code_verifier`` → ``{status: pending|success, access_token, refresh_token,
   expired_in, resource_url}``
4. access token 过期前用 ``grant_type=refresh_token`` 换新

**``resource_url`` 是这套 OAuth 的关键**：它由授权服务器按账号所在区返回
（实测国内账号是 ``https://api.minimaxi.com``），模型请求必须打到它上面，
而不是写死的 ``api.minimax.cn``——见 :mod:`buddy_proxy.providers.minimax_code`。

凭据落盘在 ``~/.buddy-proxy/minimax_code_oauth.json``（0600），形状与
``mmx-cli`` 的 ``~/.mmx/config.json`` 里 ``oauth`` 字段一致，方便两边互认。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from ..core.paths import state_file

#: 官方 ``mmx-cli`` 的公开 client_id / client_name / scope（取自其 1.0.31 产物）。
#: 这是该 CLI 注册的**公开** OAuth 客户端标识，不是任何人的密钥。
CLIENT_ID = "659cf4c1-615c-45f6-a5f6-4bf15eb476e5"
CLIENT_NAME = "MiniMax CLI"
SCOPES = ("openid", "profile", "coding_plan")

#: 授权服务器（国内区）。海外区是 ``https://account.minimax.io``。
ACCOUNT_BASE = "https://account.minimaxi.com"

#: API 基址（``resource_url`` 拿不到时的兜底）。
DEFAULT_API_BASE = "https://api.minimaxi.com"

_DEVICE_CODE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"

#: 提前多久刷新 access token（``mmx-cli`` 用的是 5 分钟）。
_REFRESH_SKEW_S = 300

#: refresh 遇到 5xx / 网络错误时的尝试次数与退避基数（秒）。
_REFRESH_ATTEMPTS = 3
_REFRESH_BACKOFF_S = 0.5

_LOCK = threading.Lock()


class MiniMaxCodeAuthError(RuntimeError):
    """OAuth 相关失败（未登录 / 刷新失败 / 授权被拒）。"""


class MiniMaxCodeHTTPError(MiniMaxCodeAuthError):
    """授权服务器回了非 2xx。带 ``status``，好让调用方区分 4xx（凭据坏了）与 5xx（抽风）。"""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


def credential_file() -> Path:
    return state_file("minimax_code_oauth.json")


# ---------------------------------------------------------------------------
# 落盘 / 读取
# ---------------------------------------------------------------------------

def load_credentials() -> dict[str, Any] | None:
    """读已保存的 OAuth 凭据；没有或形状不对时返回 None（不抛）。"""
    path = credential_file()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    if not isinstance(raw.get("access_token"), str) or not raw["access_token"]:
        return None
    if not isinstance(raw.get("refresh_token"), str):
        return None
    return raw


def save_credentials(creds: dict[str, Any]) -> None:
    path = credential_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(creds, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def clear_credentials() -> None:
    try:
        credential_file().unlink()
    except OSError:
        pass


def api_base(creds: dict[str, Any] | None = None) -> str:
    """模型请求的基址：``MINIMAX_CODE_BASE_URL`` 环境变量优先，其次 ``resource_url``，最后兜底域名。

    ``resource_url`` 由授权服务器按账号所在区下发，**默认就该用它**——写死
    ``api.minimax.cn`` 会打到一个不认这个 token 的网关上（实测 1004 登录失败）。
    环境变量排在它前面是给自建反代 / 压测留的口子，正常使用不要设。
    """
    env = os.environ.get("MINIMAX_CODE_BASE_URL", "").strip()
    if env:
        return env.rstrip("/")
    creds = creds if creds is not None else load_credentials()
    resource = str((creds or {}).get("resource_url") or "").strip()
    if resource.startswith("http"):
        return resource.rstrip("/")
    return DEFAULT_API_BASE


# ---------------------------------------------------------------------------
# 设备码登录
# ---------------------------------------------------------------------------

def _post_form(url: str, fields: dict[str, str], *, timeout: float = 20.0) -> dict[str, Any]:
    body = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:300].decode(errors="replace")
        raise MiniMaxCodeHTTPError(f"{url} HTTP {exc.code}: {detail}", exc.code) from exc
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise MiniMaxCodeAuthError(f"{url} 请求失败: {exc}") from exc
    if not isinstance(payload, dict):
        raise MiniMaxCodeAuthError(f"{url} 响应不是 JSON 对象")
    return payload


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:128]
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    return verifier, challenge


def start_device_login(*, account_base: str = ACCOUNT_BASE) -> dict[str, Any]:
    """发起设备码授权，返回 ``{user_code, verification_uri, verifier, deadline, interval}``。

    调用方负责把 ``verification_uri`` 和 ``user_code`` 展示给用户，然后调
    :func:`poll_device_login` 等待用户点完授权。**这里不打开浏览器**——网关是
    服务端进程，替用户开浏览器既越权也不可靠。
    """
    verifier, challenge = _pkce_pair()
    payload = _post_form(f"{account_base}/oauth2/device/code", {
        "client_id": CLIENT_ID,
        "scope": " ".join(SCOPES),
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": secrets.token_hex(8),
    })
    base_resp = payload.get("base_resp")
    if isinstance(base_resp, dict) and base_resp.get("status_code") not in (None, 0):
        raise MiniMaxCodeAuthError(
            f"设备码申请失败 {base_resp.get('status_code')}: {base_resp.get('status_msg')}")
    user_code = str(payload.get("user_code") or "").strip()
    uri = str(payload.get("verification_uri") or "").strip()
    if not user_code or not uri:
        raise MiniMaxCodeAuthError(f"设备码响应缺少 user_code/verification_uri: {payload}")
    expired = payload.get("expired_in")
    deadline = (float(expired) / 1000.0) if isinstance(expired, (int, float)) and expired > 1e11 \
        else time.time() + 900.0
    interval = payload.get("interval")
    return {
        "user_code": user_code,
        "verification_uri": uri,
        "verifier": verifier,
        "deadline": deadline,
        "interval": max(1.0, (float(interval) / 1000.0) if isinstance(interval, (int, float))
                        and interval > 1000 else 3.0),
        "account_base": account_base,
    }


def poll_device_login(session: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
    """轮询到用户完成授权为止，返回**已落盘**的凭据。

    ``timeout`` 省略时用 ``session["deadline"]``（设备码自身的过期时刻）。
    """
    deadline = session["deadline"] if timeout is None else min(
        session["deadline"], time.time() + timeout)
    url = f"{session['account_base']}/oauth2/token"
    while time.time() < deadline:
        payload = _post_form(url, {
            "grant_type": _DEVICE_CODE_GRANT,
            "client_id": CLIENT_ID,
            "user_code": session["user_code"],
            "code_verifier": session["verifier"],
        })
        status = payload.get("status")
        if status == "pending":
            time.sleep(session["interval"])
            continue
        if status == "success" and payload.get("access_token"):
            return _store_token(payload)
        raise MiniMaxCodeAuthError(f"设备码授权失败: {status or payload}")
    raise MiniMaxCodeAuthError("设备码已过期，请在浏览器完成授权后重试")


def _store_token(payload: dict[str, Any]) -> dict[str, Any]:
    """把 token 响应归一成落盘形状（与 ``mmx-cli`` 的 config.json 一致）。"""
    expired = payload.get("expired_in")
    if isinstance(expired, (int, float)) and expired > 1e11:
        expires_at = float(expired) / 1000.0   # 毫秒 epoch
    elif isinstance(expired, (int, float)) and expired > 0:
        expires_at = time.time() + float(expired)
    else:
        expires_at = time.time() + 3600.0
    creds: dict[str, Any] = {
        "access_token": str(payload["access_token"]),
        "refresh_token": str(payload.get("refresh_token") or ""),
        "expires_at": expires_at,
        "client_id": CLIENT_ID,
        "account_base": ACCOUNT_BASE,
    }
    for key in ("resource_url", "notification_message"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            creds[key] = value
    save_credentials(creds)
    return creds


# ---------------------------------------------------------------------------
# 刷新
# ---------------------------------------------------------------------------

def _refresh(creds: dict[str, Any]) -> dict[str, Any]:
    refresh_token = str(creds.get("refresh_token") or "")
    if not refresh_token:
        raise MiniMaxCodeAuthError("凭据里没有 refresh_token，请重新登录：buddy login minimax-code")
    account = str(creds.get("account_base") or ACCOUNT_BASE).rstrip("/")
    url = f"{account}/oauth2/token"
    fields = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": CLIENT_ID,
    }

    # 5xx / 网络错误是授权服务器抽风，退避重试；4xx 才是凭据真的坏了，直接让用户重新登录。
    # 官方 mmx-cli 的 refresh 也是这个策略（4xx 抛 session expired，其余退避重试）。
    payload: dict[str, Any] | None = None
    last_error: Exception | None = None
    for attempt in range(_REFRESH_ATTEMPTS):
        try:
            payload = _post_form(url, fields)
            break
        except MiniMaxCodeHTTPError as exc:
            if 400 <= exc.status < 500:
                raise MiniMaxCodeAuthError(
                    f"OAuth 会话已过期且无法刷新（HTTP {exc.status}），"
                    "请重新登录：buddy login minimax-code") from exc
            last_error = exc
        except MiniMaxCodeAuthError as exc:   # 网络错误 / 超时 / 非 JSON
            last_error = exc
        if attempt + 1 < _REFRESH_ATTEMPTS:
            time.sleep(_REFRESH_BACKOFF_S * (attempt + 1))
    if payload is None:
        raise MiniMaxCodeAuthError(
            f"OAuth 刷新失败（重试 {_REFRESH_ATTEMPTS} 次）：{last_error}；"
            "稍后重试，或重新登录：buddy login minimax-code")
    if payload.get("status") != "success" or not payload.get("access_token"):
        raise MiniMaxCodeAuthError(
            f"OAuth 刷新失败: {payload.get('status') or payload}（重新登录：buddy login minimax-code）")
    merged = {**creds, **payload}
    merged["refresh_token"] = payload.get("refresh_token") or refresh_token
    merged["resource_url"] = payload.get("resource_url") or creds.get("resource_url") or ""
    return _store_token(merged)


def access_token() -> str:
    """取一个可用的 access token：没过期直接用，快过期就刷新。

    并发安全：多请求同时发现快过期时只有一个线程真正去刷新，其余等它的结果。
    """
    creds = load_credentials()
    if creds is None:
        raise MiniMaxCodeAuthError("minimax-code 未登录：运行 buddy login minimax-code")
    expires_at = creds.get("expires_at")
    if isinstance(expires_at, (int, float)) and time.time() < float(expires_at) - _REFRESH_SKEW_S:
        return str(creds["access_token"])
    with _LOCK:
        # 双重检查：等锁期间别人可能已经刷好了。
        creds = load_credentials() or creds
        expires_at = creds.get("expires_at")
        if isinstance(expires_at, (int, float)) and \
                time.time() < float(expires_at) - _REFRESH_SKEW_S:
            return str(creds["access_token"])
        return str(_refresh(creds)["access_token"])


def is_logged_in() -> bool:
    return load_credentials() is not None
