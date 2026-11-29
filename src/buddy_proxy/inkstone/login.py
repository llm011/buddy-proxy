"""端砚官方 SSO 浏览器登录：验证码交给用户，回调 code 换成模型网关 JWT。"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import httpx

from buddy_proxy.core.cdp import _WS

from .credentials import AuthError, _STORE, _decode_jwt_claims

SSO_ORIGIN = "https://sso.openxlab.org.cn"
SSO_CLIENT_ID = "dagw07mkg1bazlxzoy31"
SSO_REDIRECT = "https://discovery.intern-ai.org.cn/?scenario=desktop"
AUTH_BASE_URL = "https://discovery.intern-ai.org.cn/api/user-center/v1"


def build_sso_login_url() -> str:
    query = urllib.parse.urlencode({
        "redirect": SSO_REDIRECT,
        "clientId": SSO_CLIENT_ID,
        "source": "discovery",
        "lang": "zh-CN",
    })
    return f"{SSO_ORIGIN}/login?{query}"


def read_callback_code(url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(url)
        expected = urllib.parse.urlsplit(SSO_REDIRECT)
    except ValueError:
        return ""
    if (parsed.scheme, parsed.netloc, parsed.path) != (
        expected.scheme, expected.netloc, expected.path
    ) or parsed.fragment:
        return ""
    codes = urllib.parse.parse_qs(parsed.query).get("code", [])
    if len(codes) != 1:
        return ""
    code = codes[0]
    return code if code.startswith("uaa::code::") and len(code) <= 2048 else ""


def _auth_data(response: httpx.Response) -> dict[str, Any]:
    if response.status_code != 200:
        raise AuthError(f"端砚登录服务返回 HTTP {response.status_code}")
    try:
        payload = response.json()
    except json.JSONDecodeError as exc:
        raise AuthError("端砚登录服务返回了非法 JSON") from exc
    if not isinstance(payload, dict):
        raise AuthError("端砚登录服务响应格式异常")
    code = payload.get("code")
    if isinstance(code, (int, float)) and code not in (0, 200):
        message = str(payload.get("message") or payload.get("msg") or "").strip()
        raise AuthError(f"端砚登录失败（{code}）{': ' + message if message else ''}")
    data = payload.get("data", payload)
    if not isinstance(data, dict):
        raise AuthError("端砚登录服务缺少数据字段")
    return data


def exchange_code(code: str) -> dict[str, Any]:
    """用一次性 code 换 JWT，再取账号信息并写入多账号库。"""
    try:
        with httpx.Client(timeout=15) as client:
            auth = _auth_data(client.post(f"{AUTH_BASE_URL}/users/auth", json={"code": code}))
            token = str(auth.get("token") or "").strip()
            if not token:
                raise AuthError("端砚登录服务没有返回 token")
            claims = _decode_jwt_claims(token)
            if not claims.get("exp"):
                raise AuthError("端砚 token 缺少有效期")
            user = _auth_data(client.post(
                f"{AUTH_BASE_URL}/users/getUserInfo",
                json={"jwt": token},
                headers={"Authorization": f"Bearer {token}"},
            ))
    except httpx.HTTPError as exc:
        raise AuthError(f"无法连接端砚登录服务：{exc}") from exc

    sso_uid = str(user.get("ssoUid") or user.get("sso_uid") or claims.get("jti") or "").strip()
    username = str(
        user.get("nickname") or user.get("username") or user.get("ssoUsername") or ""
    ).strip()
    if not sso_uid or not username:
        raise AuthError("端砚账号信息不完整，未保存登录态")
    expires_at_ms = int(claims["exp"]) * 1000
    data = {
        "version": 1,
        "account_id": sso_uid,
        "credential": {
            "token": token,
            "environment": "production",
            "expiresAtMs": expires_at_ms,
            "user": {
                "ssoUid": sso_uid,
                "username": str(user.get("username") or username),
                "nickname": str(user.get("nickname") or username),
            },
        },
    }
    entry = _STORE.upsert(data, derive_id=lambda cred: str(cred["account_id"]))
    return {"id": sso_uid, "label": username, "priority": entry.get("priority", 0)}


def _chrome_binary() -> str:
    override = os.getenv("INKSTONE_CHROME_BIN", "").strip()
    candidates = [override] if override else []
    if sys.platform == "darwin":
        candidates += [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            str(Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ]
    else:
        candidates += [shutil.which(name) or "" for name in
                       ("google-chrome", "chromium", "chromium-browser", "microsoft-edge")]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    raise AuthError("没有找到本机 Chrome/Chromium；不会自动下载浏览器。可设置 INKSTONE_CHROME_BIN")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _targets(port: int, timeout: float = 2) -> list[dict[str, Any]]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"http://127.0.0.1:{port}/json/list", timeout=timeout) as response:
        data = json.load(response)
    return data if isinstance(data, list) else []


def _login_target(port: int) -> dict[str, Any] | None:
    for target in _targets(port):
        if target.get("type") == "page" and "sso.openxlab.org.cn" in str(target.get("url", "")):
            return target
    return None


def _evaluate(target: dict[str, Any], expression: str) -> Any:
    ws_url = str(target.get("webSocketDebuggerUrl") or "")
    parsed = urllib.parse.urlsplit(ws_url)
    if parsed.hostname != "127.0.0.1" or not parsed.port:
        raise AuthError("Chrome 调试地址异常")
    ws = _WS(parsed.hostname, parsed.port, parsed.path)
    try:
        result = ws.cmd("Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
        })
        return (result.get("result") or {}).get("result", {}).get("value")
    finally:
        ws.close()


def fill_and_submit(target: dict[str, Any], account: str, password: str) -> None:
    """只在用户显式提供账号密码时自动填表；验证码仍由官方页面处理。"""
    expression = f"""
(() => {{
  const account = document.querySelector('#normal_login_account');
  const password = document.querySelector('#normal_login_password');
  if (!account || !password) return false;
  const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
  for (const [element, value] of [[account, {json.dumps(account)}], [password, {json.dumps(password)}]]) {{
    set.call(element, value);
    element.dispatchEvent(new Event('input', {{bubbles: true}}));
    element.dispatchEvent(new Event('change', {{bubbles: true}}));
  }}
  const submit = [...document.querySelectorAll('button')]
    .find(button => button.innerText.trim() === '登录');
  if (!submit) return false;
  submit.click();
  return true;
}})()
"""
    if not _evaluate(target, expression):
        raise AuthError("端砚账号密码表单尚未出现，请刷新浏览器后重试")


def login_with_browser(account: str = "", password: str = "", *, timeout: int = 600) -> dict[str, Any]:
    """打开本机已有浏览器完成一次登录；不下载内核，不保存账号密码。"""
    binary = _chrome_binary()
    port = _free_port()
    with tempfile.TemporaryDirectory(prefix="buddy-inkstone-login-") as profile:
        try:
            process = subprocess.Popen(
                [binary, f"--remote-debugging-port={port}", f"--user-data-dir={profile}",
                 "--no-first-run", "--no-default-browser-check", build_sso_login_url()],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise AuthError(f"启动 Chrome 失败：{exc}") from exc
        try:
            deadline = time.monotonic() + 30
            target = None
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise AuthError("Chrome 已退出，登录未完成")
                try:
                    target = _login_target(port)
                    if target:
                        break
                except (OSError, ValueError, json.JSONDecodeError):
                    pass
                time.sleep(0.25)
            if not target:
                raise AuthError("等待端砚登录页超时")
            if account or password:
                # SPA 的输入框可能在首个 target 出现后才挂载；最多等 10 秒，失败
                # 不终止登录，用户仍可在可见浏览器里手动输入。
                fill_deadline = time.monotonic() + 10
                while True:
                    try:
                        fill_and_submit(target, account, password)
                        break
                    except AuthError:
                        if time.monotonic() >= fill_deadline:
                            break
                        time.sleep(0.25)

            captured_code = ""
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise AuthError("浏览器已关闭，登录未完成")
                try:
                    pages = _targets(port)
                except (OSError, ValueError, json.JSONDecodeError):
                    pages = []
                for page in pages:
                    if page.get("type") != "page":
                        continue
                    code = read_callback_code(str(page.get("url") or ""))
                    if code:
                        # 先关闭本轮浏览器，再做网络交换：网络失败时不能把用户
                        # 已完成的验证码和回调一起吞掉。
                        captured_code = code
                        deadline = time.monotonic()
                        break
                if captured_code:
                    break
                time.sleep(0.25)
            if not captured_code:
                raise AuthError("等待端砚登录超时；请重试并在浏览器中完成登录和验证码")
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

        last_error: AuthError | None = None
        for attempt in range(3):
            try:
                return exchange_code(captured_code)
            except AuthError as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep(1)
        raise AuthError(f"已取得登录回调，但换取端砚凭据失败：{last_error}") from last_error
