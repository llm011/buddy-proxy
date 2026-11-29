"""CodeArts 多账号凭据：桌面 Safe Storage 导入、0600 存储及 STS 续期。"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from buddy_proxy.core.account_store import AccountStore, is_valid_account_id
from buddy_proxy.core.paths import state_dir

_REQUIRED_FIELD = "security_token"
_SAFE_STORAGE_SERVICE = "CodeArts Agent Safe Storage"
_SESSION_KEY = 'secret://{"extensionId":"huaweicloud.authentication","key":"HuaweiCloudSession"}'


class AuthError(RuntimeError):
    pass


@dataclass(frozen=True)
class AccountRef:
    id: str
    name: str
    priority: int
    added_at: int
    alias: str = ""


def codearts_state_dir() -> pathlib.Path:
    override = os.getenv("CODEARTS_STATE_DIR", "").strip()
    return pathlib.Path(override).expanduser() if override else state_dir() / "codearts"


_STORE = AccountStore(label="codearts", state_dir_fn=codearts_state_dir)


def derive_account_id(cred: dict[str, Any]) -> str:
    existing = str(cred.get("account_id") or "")
    if is_valid_account_id(existing):
        return existing
    uid = str(cred.get("user_id") or cred.get("domain_id") or "").strip()
    if uid:
        slug = re.sub(r"[^A-Za-z0-9._@-]", "-", uid)[:64]
        if is_valid_account_id(slug):
            return slug
    seed = str(cred.get("refresh_token") or cred.get("security_token") or "")
    return "codearts-" + hashlib.sha256(seed.encode()).hexdigest()[:12]


def _entry_fields(cred: dict[str, Any], previous: dict[str, Any] | None) -> dict[str, Any]:
    prev = previous or {}
    return {
        "name": str(cred.get("user_name") or prev.get("name") or cred.get("user_id") or ""),
        "user_id": str(cred.get("user_id") or prev.get("user_id") or ""),
    }


def _ref(entry: dict[str, Any]) -> AccountRef:
    return AccountRef(id=str(entry["id"]), name=str(entry.get("name") or ""),
                      priority=int(entry.get("priority") or 0),
                      added_at=int(entry.get("added_at") or 0), alias=str(entry.get("alias") or ""))


def list_accounts() -> list[AccountRef]:
    return [_ref(e) for e in _STORE.list_entries(required_field=_REQUIRED_FIELD)]


def load_account_cred(account_id: str) -> dict[str, Any] | None:
    return _STORE.load_cred(account_id, required_field=_REQUIRED_FIELD)


def save_account_cred(cred: dict[str, Any]) -> AccountRef:
    with _STORE.guard():
        return _ref(_STORE.upsert_locked(
            dict(cred), required_field=_REQUIRED_FIELD, derive_id=derive_account_id,
            identity_fields=("user_id", "domain_id", "refresh_token"),
            entry_fields=_entry_fields, error=AuthError,
        ))


def delete_account(account_id: str) -> bool:
    return _STORE.delete(account_id)


def reorder_accounts(ids: list[str]) -> list[AccountRef]:
    _STORE.reorder(ids)
    return list_accounts()


def rename_account(account_id: str, alias: str) -> list[AccountRef]:
    _STORE.rename(account_id, alias)
    return list_accounts()


def has_cred() -> bool:
    return bool(list_accounts())


def desktop_db_path() -> pathlib.Path:
    return pathlib.Path.home() / "Library/Application Support/CodeArts Agent/User/globalStorage/state.vscdb"


def _safe_storage_password() -> str:
    if os.uname().sysname != "Darwin":
        raise AuthError("当前只支持 macOS 的 CodeArts 桌面登录态导入；请使用浏览器 OAuth 登录")
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-w", "-s", _SAFE_STORAGE_SERVICE],
            check=True, capture_output=True, text=True, timeout=120,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise AuthError("无法读取 CodeArts Safe Storage 密钥，请在系统钥匙串弹窗中允许后重试") from exc
    password = result.stdout.rstrip("\r\n")
    if not password:
        raise AuthError("CodeArts Safe Storage 密钥为空")
    return password


def read_desktop_session() -> dict[str, Any]:
    path = desktop_db_path()
    if not path.exists():
        raise AuthError("未找到 CodeArts Agent 登录态，请先在桌面端登录")
    try:
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
            row = db.execute("SELECT value FROM ItemTable WHERE key=?", (_SESSION_KEY,)).fetchone()
    except sqlite3.Error as exc:
        raise AuthError(f"读取 CodeArts 登录数据库失败：{exc}") from exc
    if not row:
        raise AuthError("CodeArts Agent 尚未登录，请在桌面端登录后重试")
    encoded = json.loads(row[0])
    encrypted = bytes(encoded["data"]) if isinstance(encoded, dict) else bytes.fromhex(encoded)
    if not encrypted.startswith(b"v10"):
        raise AuthError("CodeArts 登录态不是预期的 Safe Storage v10 格式")
    key = hashlib.pbkdf2_hmac("sha1", _safe_storage_password().encode(), b"saltysalt", 1003, 16)
    decryptor = Cipher(algorithms.AES(key), modes.CBC(b" " * 16)).decryptor()
    padded = decryptor.update(encrypted[3:]) + decryptor.finalize()
    if not padded or not 0 < padded[-1] <= 16:
        raise AuthError("CodeArts 登录态解密失败")
    try:
        session = json.loads(padded[:-padded[-1]])
    except (ValueError, UnicodeDecodeError) as exc:
        raise AuthError("CodeArts 登录态解密结果不是 JSON") from exc
    if not isinstance(session, dict):
        raise AuthError("CodeArts 登录态格式错误")
    return session


def cred_from_desktop(session: dict[str, Any]) -> dict[str, Any]:
    account = session.get("account") if isinstance(session.get("account"), dict) else {}
    context = session.get("loginContext") if isinstance(session.get("loginContext"), dict) else {}
    pkce = context.get("pkcePair") if isinstance(context.get("pkcePair"), dict) else {}
    dpop = context.get("dpopKeyPair") if isinstance(context.get("dpopKeyPair"), dict) else {}
    return {
        "user_id": str(account.get("id") or session.get("id") or ""),
        "user_name": str(account.get("label") or ""),
        "domain_id": str(session.get("domainId") or ""),
        "access_key": str(session.get("accessKey") or ""),
        "secret_key": str(session.get("secretKey") or ""),
        "security_token": str(session.get("securitytoken") or ""),
        "expires_at": str(session.get("expires_at") or ""),
        "refresh_token": str(session.get("refresh_token") or ""),
        "code_verifier": str(pkce.get("codeVerifier") or ""),
        "dpop_private_key": dpop.get("privateKeyJwk") or {},
        "client_id": str(session.get("client_id") or "codearts-agent"),
        "source": "desktop",
        "imported_at": int(time.time()),
    }


def import_desktop_account() -> AccountRef:
    return save_account_cred(cred_from_desktop(read_desktop_session()))


def import_session_payload(payload: dict[str, Any]) -> AccountRef:
    """接收 OAuth 归一化凭据，或本机 CodeArts 原始 session。"""
    if "accessKey" in payload or "securitytoken" in payload:
        payload = cred_from_desktop(payload)
    return save_account_cred(payload)


def token_expiry_epoch(cred: dict[str, Any]) -> float:
    raw = cred.get("expires_at") or cred.get("expiration")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw) / 1000 if raw > 10**11 else float(raw)
    try:
        return dt.datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return 0.0


def ensure_account_cred(account_id: str, *, force_refresh: bool = False) -> dict[str, Any]:
    from .login import refresh_account

    cred = load_account_cred(account_id)
    if cred is None:
        raise AuthError(f"CodeArts 账号 {account_id} 的凭据不存在或已损坏，请重新导入")
    expiry = token_expiry_epoch(cred)
    just_refreshed = time.time() - float(cred.get("imported_at") or 0) < 300
    # 实测 STS 续期响应偶发返回已过期的 expiration，但凭据本身可用；避免每次请求都轮转 refresh_token。
    if not force_refresh and (not expiry or expiry - time.time() > 600 or just_refreshed):
        return cred
    if not cred.get("refresh_token"):
        raise AuthError(f"CodeArts 账号 {account_id} 的 STS 已过期，请从客户端重新导入或浏览器登录")
    with _refresh_lock(account_id):
        cred = load_account_cred(account_id) or cred
        expiry = token_expiry_epoch(cred)
        just_refreshed = time.time() - float(cred.get("imported_at") or 0) < 300
        if force_refresh or (expiry and expiry - time.time() <= 600 and not just_refreshed):
            return refresh_account(cred)
        return cred


_refresh_locks: dict[str, threading.Lock] = {}
_refresh_guard = threading.Lock()


def _refresh_lock(account_id: str) -> threading.Lock:
    with _refresh_guard:
        return _refresh_locks.setdefault(account_id, threading.Lock())
