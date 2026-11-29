"""CodeArts OAuth PKCE + DPoP 登录与 refresh_token 轮转。"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import secrets
import threading
import time
import urllib.parse
import webbrowser
from typing import Any

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from .credentials import AccountRef, AuthError, save_account_cred, token_expiry_epoch

PORTAL = "https://codearts.huaweicloud.com/portal"
STS_URL = "https://sts.cn-north-4.myhuaweicloud.com/v1/oauth2/tokens"
CLIENT_ID = "codearts-agent"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _jwk_from_private(key: ec.EllipticCurvePrivateKey) -> dict[str, str]:
    numbers = key.private_numbers()
    public = numbers.public_numbers
    return {
        "kty": "EC", "crv": "P-256",
        "x": _b64(public.x.to_bytes(32, "big")),
        "y": _b64(public.y.to_bytes(32, "big")),
        "d": _b64(numbers.private_value.to_bytes(32, "big")),
    }


def new_dpop_jwk() -> dict[str, str]:
    return _jwk_from_private(ec.generate_private_key(ec.SECP256R1()))


def _public_jwk(jwk: dict[str, Any]) -> dict[str, str]:
    return {k: str(jwk.get(k) or "") for k in ("kty", "crv", "x", "y")}


def _private_from_jwk(jwk: dict[str, Any]) -> ec.EllipticCurvePrivateKey:
    try:
        d = int.from_bytes(base64.urlsafe_b64decode(str(jwk["d"]) + "=="), "big")
        key = ec.derive_private_key(d, ec.SECP256R1())
    except (KeyError, ValueError) as exc:
        raise AuthError("CodeArts DPoP 私钥无效，请重新登录") from exc
    if _public_jwk(_jwk_from_private(key)) != _public_jwk(jwk):
        raise AuthError("CodeArts DPoP 公私钥不匹配，请重新登录")
    return key


def dpop_proof(jwk: dict[str, Any], *, url: str = STS_URL, now: int | None = None) -> str:
    header = {"typ": "dpop+jwt", "alg": "ES256", "jwk": _public_jwk(jwk)}
    payload = {"htu": url, "htm": "POST", "iat": int(now or time.time()), "jti": secrets.token_hex(16)}
    signing = ".".join(_b64(json.dumps(v, separators=(",", ":")).encode()) for v in (header, payload))
    der = _private_from_jwk(jwk).sign(signing.encode(), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    return signing + "." + _b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


def new_pkce() -> tuple[str, str]:
    verifier = _b64(secrets.token_bytes(96))
    return verifier, _b64(hashlib.sha256(verifier.encode()).digest())


def _token_request(form: dict[str, str], jwk: dict[str, Any]) -> dict[str, Any]:
    try:
        response = httpx.post(
            STS_URL, data=form,
            headers={"Content-Type": "application/x-www-form-urlencoded", "DPoP": dpop_proof(jwk)},
            timeout=30,
        )
    except httpx.HTTPError as exc:
        raise AuthError(f"CodeArts 令牌服务连接失败：{type(exc).__name__}") from exc
    try:
        payload = response.json()
    except ValueError as exc:
        raise AuthError(f"CodeArts 令牌服务返回非 JSON（HTTP {response.status_code}）") from exc
    if response.status_code >= 400 or not isinstance(payload, dict):
        code = str(payload.get("error_code") or payload.get("error") or response.status_code)
        message = str(payload.get("error_msg") or "令牌交换失败")[:240]
        raise AuthError(f"CodeArts 登录/续期失败：{message}（{code}），请重新登录")
    return payload


def _credential_from_token(payload: dict[str, Any], *, verifier: str,
                           jwk: dict[str, Any], previous: dict[str, Any] | None = None) -> dict[str, Any]:
    previous = previous or {}
    credentials = payload.get("credentials") if isinstance(payload.get("credentials"), dict) else {}
    legacy = payload.get("credential") if isinstance(payload.get("credential"), dict) else {}
    return {
        "user_id": str(payload.get("user_id") or previous.get("user_id") or ""),
        "user_name": str(payload.get("user_name") or previous.get("user_name") or ""),
        "domain_id": str(payload.get("domain_id") or previous.get("domain_id") or ""),
        "access_key": str(credentials.get("access_key_id") or legacy.get("access") or ""),
        "secret_key": str(credentials.get("secret_access_key") or legacy.get("secret") or ""),
        "security_token": str(credentials.get("security_token") or legacy.get("securitytoken") or ""),
        "expires_at": str(credentials.get("expiration") or legacy.get("expires_at") or ""),
        "refresh_token": str(payload.get("refresh_token") or previous.get("refresh_token") or ""),
        "code_verifier": verifier or str(previous.get("code_verifier") or ""),
        "dpop_private_key": dict(jwk),
        "client_id": str(previous.get("client_id") or CLIENT_ID),
        "source": "oauth",
        "imported_at": int(time.time()),
    }


def exchange_code(code: str, verifier: str, redirect_uri: str, jwk: dict[str, Any]) -> dict[str, Any]:
    payload = _token_request({
        "client_id": CLIENT_ID, "code": code, "code_verifier": verifier,
        "grant_type": "authorization_code", "redirect_uri": redirect_uri,
    }, jwk)
    return _credential_from_token(payload, verifier=verifier, jwk=jwk)


def refresh_account(cred: dict[str, Any]) -> dict[str, Any]:
    jwk = cred.get("dpop_private_key")
    if not isinstance(jwk, dict) or not jwk.get("d"):
        raise AuthError("这份 CodeArts 凭据缺少 DPoP 私钥，无法自动续期；请从新版客户端重新导入")
    payload = _token_request({
        "client_id": str(cred.get("client_id") or CLIENT_ID),
        "code_verifier": str(cred.get("code_verifier") or ""),
        "grant_type": "refresh_token",
        "refresh_token": str(cred["refresh_token"]),
    }, jwk)
    fresh = _credential_from_token(
        payload, verifier=str(cred.get("code_verifier") or ""), jwk=jwk, previous=cred)
    # STS 响应偶尔不带 identity，不能因此把原账号合并信息抹掉。
    fresh["account_id"] = str(cred.get("account_id") or "")
    if not fresh["security_token"] or not fresh["access_key"]:
        raise AuthError("CodeArts 续期响应缺少 STS 凭据，请重新登录")
    save_account_cred(fresh)
    return fresh


def authorize_url(verifier_challenge: str, ticket: str, port: int) -> str:
    return PORTAL + "/authorize?" + urllib.parse.urlencode({
        "theme": "2", "locale": "zh-cn", "uri_scheme": CLIENT_ID,
        "client_id": CLIENT_ID, "port": str(port), "code_challenge": verifier_challenge,
        "code_challenge_method": "SHA-256", "ticket_id": ticket,
        "plugin-name": "snap_AIIDE", "plugin-version": "5.2.0",
    })


def login_with_browser(*, open_browser: bool = True, timeout_s: int = 600) -> AccountRef:
    verifier, challenge = new_pkce()
    jwk = new_dpop_jwk()
    ticket = secrets.token_hex(16)
    received: dict[str, str] = {}
    done = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            code = str((query.get("code") or [""])[0])
            if code:
                received["code"] = code
                self.send_response(200)
                self.end_headers()
                self.wfile.write("<meta charset=utf-8><h2>CodeArts 登录成功，可关闭此页</h2>".encode())
                done.set()
            else:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"Missing OAuth code")

        def log_message(self, *_args):
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = authorize_url(challenge, ticket, server.server_port)
    try:
        if open_browser:
            webbrowser.open(url)
        else:
            print(url)
        if not done.wait(timeout_s):
            raise AuthError("等待 CodeArts 浏览器授权超时，请重试")
        redirect_uri = f"http://127.0.0.1:{server.server_port}/oauth/callback"
        cred = exchange_code(received["code"], verifier, redirect_uri, jwk)
        return save_account_cred(cred)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def is_sts_expired(cred: dict[str, Any]) -> bool:
    expiry = token_expiry_epoch(cred)
    return bool(expiry and expiry <= time.time())
