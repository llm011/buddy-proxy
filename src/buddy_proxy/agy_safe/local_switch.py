"""将 agy-safe 隔离账号切换为本机 Orca / ``agy`` CLI 当前全局账号。

已核实的本机存储格式（macOS）：
- 全局 Keychain 槽位（``service="gemini"``, ``account="antigravity-unified"``）：
  ``go-keyring-base64:<standard base64(raw_json_bytes)>``，解码后为无尾换行 JSON 对象。
- 全局文件槽位（``~/.gemini/antigravity-cli/antigravity-oauth-token-unified``，0600）：
  原始 JSON 对象（无 ``go-keyring-base64:`` 前缀，无尾换行）。
- profile 文件槽位（``<state_dir>/agy-safe/profiles/<id>/.gemini/antigravity-cli/antigravity-oauth-token-unified``，0600）：
  原始 JSON 对象，与全局文件格式完全一致。

安全约定：
- 写入 Keychain 一律通过 ``security -i`` 从 stdin 传入命令，绝不把明文 token 放入进程 ``argv``；
- 绝不在日志、异常消息或 API 返回中输出 token 或其哈希原文；
- 首次切换前若全局 Keychain / 文件存在，做一次本地 ``0600`` 备份且永不覆盖既有备份。
"""

from __future__ import annotations

import base64
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
from typing import Any

from . import profiles

KEYCHAIN_SERVICE = "gemini"
KEYCHAIN_ACCOUNT = "antigravity-unified"
GO_KEYRING_B64_PREFIX = "go-keyring-base64:"
TOKEN_REL_PATH = pathlib.Path(".gemini") / "antigravity-cli" / "antigravity-oauth-token-unified"

# security -i 从 stdin 读单行命令有固定行缓冲上限（macOS 常见 4096 字节），
# 超限时显式报错，避免静默截断写入损坏的 Keychain 条目。
_MAX_KEYCHAIN_VALUE_LEN = 3800
_SAFE_KEYCHAIN_VALUE_RE = re.compile(r"^[A-Za-z0-9+/=:\-_]+$")


class LocalSwitchError(RuntimeError):
    def __init__(self, message: str, *, status_code: int = 400, kind: str = "switch_error") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.kind = kind


def global_token_path() -> pathlib.Path:
    return pathlib.Path.home() / TOKEN_REL_PATH


def profile_token_path(account_id: str) -> pathlib.Path:
    return profiles.profile_dir(account_id) / TOKEN_REL_PATH


def backup_dir() -> pathlib.Path:
    return profiles.base_dir() / "global-backup"


def local_active_meta_path() -> pathlib.Path:
    return profiles.base_dir() / "local_active.json"


def _atomic_write_bytes(path: pathlib.Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = ""
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp_name = tmp.name
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    finally:
        if tmp_name:
            try:
                pathlib.Path(tmp_name).unlink(missing_ok=True)
            except OSError:
                pass


def _parse_token_dict(raw_bytes: bytes) -> dict[str, Any] | None:
    try:
        obj = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def is_valid_token_bytes(raw_bytes: bytes) -> bool:
    """校验凭据文件内容是否为有效 JSON token 对象（不检查具体明文）。"""
    obj = _parse_token_dict(raw_bytes)
    if obj is None:
        return False
    tok = obj.get("token")
    if isinstance(tok, dict) and (tok.get("access_token") or tok.get("refresh_token")):
        return True
    email = str(obj.get("id_token_email") or obj.get("email") or "").strip()
    return bool(email)


def extract_token_email(raw_bytes: bytes) -> str:
    """仅提取规范化后的邮箱用于身份比对，不返回任何 token 字段。"""
    obj = _parse_token_dict(raw_bytes)
    if obj is None:
        return ""
    return str(obj.get("id_token_email") or obj.get("email") or "").strip().lower()


def decode_keychain_value(raw_text: str) -> bytes | None:
    """将 Keychain 中的 ``go-keyring-base64:...`` 或裸 JSON 字符串解码为字节。"""
    text = str(raw_text or "").strip()
    if not text:
        return None
    if text.startswith(GO_KEYRING_B64_PREFIX):
        b64_part = text[len(GO_KEYRING_B64_PREFIX):].strip()
        try:
            decoded = base64.b64decode(b64_part, validate=True)
        except Exception:  # noqa: BLE001
            return None
        return decoded if _parse_token_dict(decoded) is not None else None
    raw = text.encode("utf-8")
    return raw if _parse_token_dict(raw) is not None else None


def encode_keychain_value(raw_json_bytes: bytes) -> str:
    """将 profile 的原始 JSON 字节编码为 Keychain 使用的 ``go-keyring-base64:`` 格式。"""
    clean = raw_json_bytes.strip()
    if not is_valid_token_bytes(clean):
        raise LocalSwitchError("profile 凭据文件格式无效或缺少必要字段", status_code=400, kind="invalid_token")
    encoded = GO_KEYRING_B64_PREFIX + base64.b64encode(clean).decode("ascii")
    if len(encoded) > _MAX_KEYCHAIN_VALUE_LEN:
        raise LocalSwitchError("凭据内容超过 Keychain 安全写入上限", status_code=400, kind="token_too_large")
    if not _SAFE_KEYCHAIN_VALUE_RE.match(encoded):
        raise LocalSwitchError("编码后的凭据包含非预期字符", status_code=400, kind="invalid_encoding")
    return encoded


def _read_keychain_raw() -> str | None:
    if sys.platform != "darwin":
        return None
    try:
        proc = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", KEYCHAIN_ACCOUNT, "-w"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    val = (proc.stdout or "").strip()
    return val or None


def _write_keychain_value(encoded_value: str) -> None:
    if sys.platform != "darwin":
        raise LocalSwitchError(
            "当前系统不是 macOS，不支持切换本机 Keychain 账号",
            status_code=400,
            kind="unsupported_platform",
        )
    if len(encoded_value) > _MAX_KEYCHAIN_VALUE_LEN or not _SAFE_KEYCHAIN_VALUE_RE.match(encoded_value):
        raise LocalSwitchError("待写入的 Keychain 值未通过安全校验", status_code=400, kind="invalid_encoding")
    # 走 security -i 的 stdin，严禁把凭据放进 argv（防止 ps 泄露）。
    cmd_line = (
        f"add-generic-password -U -s {KEYCHAIN_SERVICE} "
        f"-a {KEYCHAIN_ACCOUNT} -w {encoded_value}\n"
    )
    try:
        proc = subprocess.run(
            ["security", "-i"],
            input=cmd_line,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except FileNotFoundError as exc:
        raise LocalSwitchError("未找到 macOS security 命令", status_code=500, kind="missing_security") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise LocalSwitchError("调用 macOS security 命令失败", status_code=500, kind="keychain_write_failed") from exc
    if proc.returncode != 0 or (proc.stderr or "").strip():
        # 绝不把 security stderr 原文拼进异常或日志，防止意外回显输入内容。
        raise LocalSwitchError(
            f"写入 macOS Keychain 失败（退出码 {proc.returncode}）",
            status_code=500,
            kind="keychain_write_failed",
        )


def _backup_global_once() -> None:
    """首次切换前做一次本机全局凭据备份（0600），绝不覆盖既有备份。"""
    bdir = backup_dir()
    kc_backup = bdir / "keychain.txt"
    if not kc_backup.exists():
        kc_raw = _read_keychain_raw()
        if kc_raw:
            _atomic_write_bytes(kc_backup, kc_raw.encode("utf-8"), mode=0o600)
    file_backup = bdir / "antigravity-oauth-token-unified"
    gpath = global_token_path()
    if not file_backup.exists() and gpath.is_file():
        try:
            raw = gpath.read_bytes()
        except OSError:
            raw = b""
        if raw:
            _atomic_write_bytes(file_backup, raw, mode=0o600)


def profile_token_info(account_id: str) -> tuple[bool, str]:
    """返回 ``(has_valid_token, normalized_email)``，绝不暴露 token 内容。"""
    try:
        tpath = profile_token_path(account_id)
    except ValueError:
        return False, ""
    if not tpath.is_file():
        return False, ""
    try:
        raw = tpath.read_bytes()
    except OSError:
        return False, ""
    if not is_valid_token_bytes(raw):
        return False, ""
    return True, extract_token_email(raw)


def get_local_active_identity() -> dict[str, Any]:
    """只读探测本机当前 Orca / ``agy`` 登录身份（仅返回邮箱与来源，不含 token / 哈希）。"""
    supported = sys.platform == "darwin"
    if supported:
        kc_raw = _read_keychain_raw()
        if kc_raw:
            decoded = decode_keychain_value(kc_raw)
            if decoded:
                email = extract_token_email(decoded)
                if email:
                    return {"supported": True, "email": email, "source": "keychain"}
    gpath = global_token_path()
    if gpath.is_file():
        try:
            raw = gpath.read_bytes()
        except OSError:
            raw = b""
        if raw:
            email = extract_token_email(raw)
            if email:
                return {"supported": supported, "email": email, "source": "file"}
    return {"supported": supported, "email": "", "source": ""}


def annotate_accounts_local_status(payload: dict[str, Any]) -> dict[str, Any]:
    """为 ``accounts_status()`` 返回值补充 ``has_token`` / ``is_local_active``。"""
    identity = get_local_active_identity()
    active_email = identity["email"]
    accounts = payload.get("accounts")
    if isinstance(accounts, list):
        for row in accounts:
            if not isinstance(row, dict):
                continue
            aid = str(row.get("id") or "")
            has_tok, tok_email = profile_token_info(aid)
            row["has_token"] = has_tok
            prof_email = str(row.get("email") or "").strip().lower()
            match_email = tok_email or prof_email
            row["is_local_active"] = bool(active_email and match_email and active_email == match_email)
    payload["local_switch_supported"] = bool(identity["supported"])
    return payload


def _save_local_active_meta(profile_id: str, email: str) -> None:
    meta = {
        "profile_id": profile_id,
        "email": email,
        "switched_at": time.time(),
    }
    _atomic_write_bytes(
        local_active_meta_path(),
        (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        mode=0o600,
    )


def switch_local_account(account_id: str) -> dict[str, Any]:
    """将指定 ``agy-safe`` profile 切换为本机 Orca / ``agy`` 当前全局账号。"""
    aid = str(account_id or "").strip()
    if not aid:
        raise LocalSwitchError("缺少账号 id", status_code=400, kind="invalid_request")
    if sys.platform != "darwin":
        raise LocalSwitchError(
            "当前系统不是 macOS，不支持切换本机 Keychain 账号",
            status_code=400,
            kind="unsupported_platform",
        )
    prof = profiles.get_account(aid)
    if prof is None:
        raise LocalSwitchError(f"账号不存在: {aid}", status_code=404, kind="not_found")
    tpath = profile_token_path(prof.id)
    if not tpath.is_file():
        raise LocalSwitchError(
            "该账号尚未登录或缺少本地凭据文件，请先完成登录",
            status_code=400,
            kind="login_required",
        )
    try:
        raw_bytes = tpath.read_bytes()
    except OSError as exc:
        raise LocalSwitchError("读取 profile 凭据文件失败", status_code=500, kind="read_failed") from exc
    if not is_valid_token_bytes(raw_bytes):
        raise LocalSwitchError(
            "该账号的本地凭据文件无效，请重新登录",
            status_code=400,
            kind="login_required",
        )
    clean_json = raw_bytes.strip()
    encoded = encode_keychain_value(clean_json)
    email = extract_token_email(clean_json) or prof.email

    _backup_global_once()
    _write_keychain_value(encoded)
    _atomic_write_bytes(global_token_path(), clean_json, mode=0o600)
    _save_local_active_meta(prof.id, email)
    return {
        "ok": True,
        "id": prof.id,
        "email": email,
        "alias": prof.alias,
        "name": prof.display_name,
    }
