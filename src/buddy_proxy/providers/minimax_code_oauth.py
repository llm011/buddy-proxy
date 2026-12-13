"""MiniMax Code 渠道的 OAuth 凭据管理（桌面端同源的公开设备码流程）。

本模块**不读 MiniMax Code 桌面端的任何登录凭据**：它在 ``account.minimax.cn``
上用官方公开客户端 ``mcode-public`` 自己发起一次设备码授权，用户在浏览器里
点「授权」，拿到的 token 与桌面端登录得到的是**同一种**会话（scope
``agent.default``、audience ``agent-backend``），可以直接打托管网关
``https://agent.minimax.cn/mavis/api/v1/llm/v1/messages``。

流程（与桌面端 ``app.asar`` 里 ``HttpOAuthClient`` 的实现逐字对齐，2026-12-14
实测）：

1. ``POST {account}/oauth2/device/code``
   body：``client_id=mcode-public`` / ``scope=agent.default`` /
   ``audience=agent-backend`` / ``code_challenge``（PKCE S256）/
   ``code_challenge_method=S256``
   → ``{user_code, verification_uri, verification_uri_complete, device_code,
   expires_in, interval}``（``interval`` 是**秒**）
2. 用户在浏览器打开 ``verification_uri_complete`` 授权
3. 轮询 ``POST {account}/oauth2/token``
   body：``grant_type=urn:ietf:params:oauth:grant-type:device_code`` +
   ``device_code`` + ``client_id`` + ``code_verifier``
   → 未授权时 **HTTP 400** + ``{"error": "authorization_pending"}``；
   已授权时 HTTP 200 + ``{access_token: mmoat_…, refresh_token: mmort_…,
   token_type: Bearer, expires_in: 43200, scope: "agent.default"}``
4. access token 过期前用 ``grant_type=refresh_token`` 换新（同样带
   ``scope`` / ``audience``）

**轮询要点**：官方用的是 ``device_code`` 而不是 ``user_code``——带
``user_code`` 会 400 ``device_code and code_verifier are required``。授权完成前
返回的是 HTTP 400 + ``error=authorization_pending``（不是 200 + ``status``），
只有 ``slow_down`` 才该加间隔，其余错误直接放弃。

凭据落盘在 ``~/.buddy-proxy/minimax_code_oauth.json``（0600）。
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

#: 桌面端使用的**公开** OAuth 客户端标识（不是任何人的密钥）。
CLIENT_ID = "mcode-public"

#: ``scope`` / ``audience`` 与桌面端一致：桌面端就是这么申请的，托管网关按它
#: 判定请求属于哪个产品（Token Plan / 积分口径都在这一层）。
SCOPES = ("agent.default",)
AUDIENCE = "agent-backend"

#: 授权服务器（国内区）。海外区是 ``https://account.minimax.io``。
ACCOUNT_BASE = "https://account.minimax.cn"

#: 托管网关（模型请求基址，含 ``/v1/messages`` 之前的完整前缀）。
DEFAULT_API_BASE = "https://agent.minimax.cn/mavis/api/v1/llm/v1"

#: 旧 CLI 流程写的凭据文件。M1 起已废弃，只用来在登录时提醒「可以删了」。
LEGACY_CREDENTIAL_NAME = "minimax_code_oauth.legacy-cli.json"

_DEVICE_CODE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"

#: 提前多久刷新 access token。
_REFRESH_SKEW_S = 300

#: RFC 8628：``slow_down`` 时把轮询间隔加 5 秒。
_SLOW_DOWN_INCREMENT_S = 5.0

#: refresh 遇到 5xx / 网络错误时的尝试次数与退避基数（秒）。
_REFRESH_ATTEMPTS = 3
_REFRESH_BACKOFF_S = 0.5

_LOCK = threading.Lock()


class MiniMaxCodeAuthError(RuntimeError):
    """OAuth 相关失败（未登录 / 刷新失败 / 授权被拒）。"""


class MiniMaxCodeHTTPError(MiniMaxCodeAuthError):
    """授权服务器回了非 2xx。带 ``status`` 与 ``error``，好让调用方区分
    ``authorization_pending``（继续等）、4xx（凭据坏了）与 5xx（抽风）。"""

    def __init__(self, message: str, status: int, error: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.error = error


def credential_file() -> Path:
    return state_file("minimax_code_oauth.json")


def legacy_credential_file() -> Path:
    # 旧文件与 M1 同名，登录时顺手挪开，免得下次再被当成有效登录读进来。
    return state_file(LEGACY_CREDENTIAL_NAME)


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
    if raw.get("flavor") != "mcode":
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


def archive_legacy_credentials() -> Path | None:
    """把旧 CLI 流程（``oat-`` token）的凭据挪到旁路文件，不再当有效登录读。

    旧 token 2026-12 起已被上游拒绝（``1004 login fail``），留着只会让
    ``is_logged_in()`` 误判。返回挪过去的路径；没有旧文件时返回 None。
    """
    path = credential_file()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(raw, dict) and raw.get("flavor") == "mcode":
        return None
    target = legacy_credential_file()
    try:
        path.replace(target)
    except OSError:
        return None
    return target


def api_base(creds: dict[str, Any] | None = None) -> str:
    """模型请求基址：``MINIMAX_CODE_BASE_URL`` 环境变量优先，其次凭据里的
    ``api_base``（登录时写入），最后兜底托管网关。

    环境变量是给自建反代 / 压测留的口子，正常使用不要设。
    """
    env = os.environ.get("MINIMAX_CODE_BASE_URL", "").strip()
    if env:
        return env.rstrip("/")
    creds = creds if creds is not None else load_credentials()
    stored = str((creds or {}).get("api_base") or "").strip()
    if stored.startswith("http"):
        return stored.rstrip("/")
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
        raw = exc.read()[:500].decode(errors="replace")
        error = ""
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                error = str(parsed.get("error") or "")
        except ValueError:
            pass
        raise MiniMaxCodeHTTPError(f"{url} HTTP {exc.code}: {raw}", exc.code, error) from exc
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise MiniMaxCodeAuthError(f"{url} 请求失败: {exc}") from exc
    if not isinstance(payload, dict):
        raise MiniMaxCodeAuthError(f"{url} 响应不是 JSON 对象")
    return payload


def _pkce_pair() -> tuple[str, str]:
    # 与桌面端一致：32 字节随机 → base64url verifier；challenge 是它的 SHA-256。
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    return verifier, challenge


def start_device_login(*, account_base: str = ACCOUNT_BASE) -> dict[str, Any]:
    """发起设备码授权，返回 ``{user_code, verification_uri, verifier, deadline,
    interval, device_code, account_base}``。

    调用方负责把 ``verification_uri`` 和 ``user_code`` 展示给用户，然后调
    :func:`poll_device_login` 等待用户点完授权。**这里不打开浏览器**——网关是
    服务端进程，替用户开浏览器既越权也不可靠。
    """
    verifier, challenge = _pkce_pair()
    payload = _post_form(f"{account_base}/oauth2/device/code", {
        "client_id": CLIENT_ID,
        "scope": " ".join(SCOPES),
        "audience": AUDIENCE,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    user_code = str(payload.get("user_code") or "").strip()
    device_code = str(payload.get("device_code") or user_code).strip()
    uri = str(payload.get("verification_uri") or payload.get("verification_url") or "").strip()
    if not user_code or not uri or not device_code:
        raise MiniMaxCodeAuthError(f"设备码响应缺少 user_code/device_code/verification_uri: {payload}")
    expires_in = payload.get("expires_in")
    seconds = float(expires_in) if isinstance(expires_in, (int, float)) and expires_in > 0 else 300.0
    interval = payload.get("interval")
    interval_s = float(interval) if isinstance(interval, (int, float)) and interval > 0 else 5.0
    return {
        "user_code": user_code,
        "device_code": device_code,
        "verification_uri": uri,
        "verification_uri_complete": str(payload.get("verification_uri_complete") or uri),
        "verifier": verifier,
        "deadline": time.time() + seconds,
        "interval": max(1.0, interval_s),
        "account_base": account_base,
    }


def poll_device_login(session: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
    """轮询到用户完成授权为止，返回**已落盘**的凭据。

    ``timeout`` 省略时用 ``session["deadline"]``（设备码自身的过期时刻）。
    """
    deadline = session["deadline"] if timeout is None else min(
        session["deadline"], time.time() + timeout)
    url = f"{session['account_base']}/oauth2/token"
    interval = float(session.get("interval") or 3.0)
    while time.time() < deadline:
        try:
            payload = _post_form(url, {
                "grant_type": _DEVICE_CODE_GRANT,
                "device_code": session["device_code"],
                "client_id": CLIENT_ID,
                "code_verifier": session["verifier"],
            })
        except MiniMaxCodeHTTPError as exc:
            if exc.error == "authorization_pending":
                time.sleep(interval)
                continue
            if exc.error == "slow_down":
                interval += _SLOW_DOWN_INCREMENT_S
                time.sleep(interval)
                continue
            if exc.error in ("expired_token", "access_denied", "denied"):
                raise MiniMaxCodeAuthError(f"设备码授权失败：{exc.error}") from exc
            raise
        if payload.get("access_token"):
            return _store_token(payload, account_base=session["account_base"])
        raise MiniMaxCodeAuthError(f"设备码授权失败（响应里没有 access_token）：{payload}")
    raise MiniMaxCodeAuthError("设备码已过期，请重新登录：buddy login minimax-code")


def _expires_at(payload: dict[str, Any], default_s: float = 3600.0) -> float:
    expires_in = payload.get("expires_in") or payload.get("expired_in")
    if isinstance(expires_in, (int, float)) and expires_in > 1e11:
        return float(expires_in) / 1000.0   # 毫秒 epoch（账号侧旧格式）
    if isinstance(expires_in, (int, float)) and expires_in > 0:
        return time.time() + float(expires_in)
    return time.time() + default_s


def _store_token(payload: dict[str, Any], *, account_base: str = ACCOUNT_BASE) -> dict[str, Any]:
    creds: dict[str, Any] = {
        "flavor": "mcode",
        "access_token": str(payload["access_token"]),
        "refresh_token": str(payload.get("refresh_token") or ""),
        "expires_at": _expires_at(payload),
        "scope": str(payload.get("scope") or " ".join(SCOPES)),
        "client_id": CLIENT_ID,
        "account_base": account_base,
        "api_base": DEFAULT_API_BASE,
    }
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
        "scope": " ".join(SCOPES),
        "audience": AUDIENCE,
    }

    # 5xx / 网络错误是授权服务器抽风，退避重试；4xx 才是凭据真的坏了，直接让用户重新登录。
    # 官方桌面端对 refresh 也是这个策略（不可恢复错误直接要求重新登录）。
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
    if not payload.get("access_token"):
        raise MiniMaxCodeAuthError(
            f"OAuth 刷新失败：{payload}（重新登录：buddy login minimax-code）")
    merged = {**creds, **payload}
    # 刷新响应偶尔不带 refresh_token（轮换或复用）：沿用旧的，别把凭据弄成只能登录一次。
    merged["refresh_token"] = payload.get("refresh_token") or refresh_token
    return _store_token(merged, account_base=account)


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
        # 刷新本身也在锁内做：refresh_token 会轮换，两个线程同时拿旧
        # refresh_token 去换，后到的那个会被上游按「已用过的 token」拒掉，
        # 把本来有效的会话弄成必须重新登录。
        return str(_refresh(creds)["access_token"])


def is_logged_in() -> bool:
    return load_credentials() is not None
