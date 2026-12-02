"""单账号 Comate license 发现与安全保存。

License 只出现在内存、0600 凭据文件和官方请求头/请求体里；账号清单、日志和
健康状态只用 SHA-256 前缀。发现顺序固定为环境变量、已保存账号、官方 CLI 登录
文件、运行中的 zulu serve，后两者首次命中后迁移到 buddy-proxy 的账号库。
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from buddy_proxy.core.account_store import AccountStore
from buddy_proxy.core.paths import state_dir

MISSING_CREDENTIAL_HINT = (
    "未找到 Comate license：请打开并登录 Comate，或运行 zulu login，"
    "或设置 COMATE_LICENSE。"
)


@dataclass(frozen=True)
class ComateCredential:
    license: str
    display_name: str = ""
    source: str = "state"
    account_id: str = ""


@dataclass(frozen=True)
class ComateAccountRef:
    id: str
    display_name: str
    source: str
    priority: int
    added_at: int
    alias: str = ""


def comate_state_dir() -> Path:
    override = os.environ.get("BUDDY_COMATE_STATE_DIR", "").strip()
    return Path(override).expanduser() if override else state_dir() / "comate"


_STORE = AccountStore(label="comate", state_dir_fn=comate_state_dir, max_accounts=1)


def account_id_for(license_value: str) -> str:
    return hashlib.sha256(license_value.encode("utf-8")).hexdigest()[:16]


def _credential(data: dict[str, Any]) -> ComateCredential | None:
    value = str(data.get("license") or "").strip()
    if not value:
        return None
    return ComateCredential(
        license=value,
        display_name=str(data.get("display_name") or "").strip(),
        source=str(data.get("source") or "state"),
        account_id=str(data.get("account_id") or account_id_for(value)),
    )


def _saved() -> ComateCredential | None:
    entries = _STORE.list_entries(required_field="license")
    if not entries:
        return None
    return _credential(_STORE.load_cred(str(entries[0]["id"]), required_field="license") or {})


def _entry_fields(cred: dict[str, Any], _previous: dict[str, Any] | None) -> dict[str, Any]:
    # 索引绝不能复制 license，即便 account_store 的条目结构允许扩展字段。
    return {
        "display_name": str(cred.get("display_name") or ""),
        "source": str(cred.get("source") or "state"),
    }


def save_license(license: str, display_name: str = "") -> ComateAccountRef:
    """给管理页使用的保存入口；返回的引用不含秘密。"""
    value = str(license or "").strip()
    if not value:
        raise ValueError("Comate license 不能为空")
    cred = {
        "license": value,
        "display_name": str(display_name or "").strip(),
        "source": "ui",
        "account_id": account_id_for(value),
    }
    # 单账号通道的「导入」同时承担换号；AccountStore 的 max_accounts=1 是为了
    # 不积累多个 License，不应把新 License 的合法替换也拒掉。
    for existing in _STORE.list_entries(required_field="license"):
        if str(existing.get("id") or "") != cred["account_id"]:
            _STORE.delete(str(existing["id"]))
    entry = _STORE.upsert(
        cred,
        required_field="license",
        derive_id=lambda c: account_id_for(str(c["license"])),
        entry_fields=_entry_fields,
    )
    return _ref(entry)


def _ref(entry: dict[str, Any]) -> ComateAccountRef:
    return ComateAccountRef(
        id=str(entry.get("id") or ""),
        display_name=str(entry.get("display_name") or ""),
        source=str(entry.get("source") or "state"),
        priority=int(entry.get("priority") or 0),
        added_at=int(entry.get("added_at") or 0),
        alias=str(entry.get("alias") or ""),
    )


def list_accounts() -> list[ComateAccountRef]:
    return [_ref(e) for e in _STORE.list_entries(required_field="license")]


def delete_license(account_id: str) -> bool:
    """删除本机保存值；不打印、不返回被删除的秘密。"""
    return _STORE.delete(str(account_id or "").strip())


def _cli_login() -> ComateCredential | None:
    path = Path.home() / ".comate" / "cli-login.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    # 不同官方 CLI 版本曾使用 license / licenseKey / key；只接受字符串。
    value = next((data.get(k) for k in ("license", "licenseKey", "key")
                  if isinstance(data.get(k), str) and data[k].strip()), "")
    if not value:
        return None
    return ComateCredential(
        license=value.strip(),
        display_name=str(data.get("displayName") or data.get("display_name") or ""),
        source="cli",
        account_id=account_id_for(value.strip()),
    )


def _zulu_pid(path: Path) -> int | None:
    """真机 zulu-serve.pid 是 JSON（{"pid": 51962, ...}），旧版是纯 PID。"""
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        pid = int(raw)
    except ValueError:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return None
        value = data.get("pid") if isinstance(data, dict) else None
        try:
            pid = int(value)
        except (TypeError, ValueError):
            return None
    return pid if pid > 0 else None


def _zulu_process() -> ComateCredential | None:
    """从正在运行的官方 zulu serve 参数取 license，不启动进程、不打印参数。"""
    pid = _zulu_pid(Path.home() / ".comate" / "zulu-serve.pid")
    if pid is None:
        return None
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            check=False, capture_output=True, text=True, timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        argv = shlex.split(proc.stdout.strip())
    except ValueError:
        return None
    if not argv or "serve" not in argv:
        return None
    serve_at = argv.index("serve")
    # Comate Helper (Plugin) 通过 `.../Comate Helper ... <path>/zulu serve` 拉起；
    # zulu 不一定在 argv[0:2]，只认前两个会让真实 IDE 登录态永远发现失败。
    if not any(Path(part).name in ("zulu", "zulu.exe") for part in argv[:serve_at]):
        return None
    value = ""
    for i, arg in enumerate(argv):
        if arg == "--license" and i + 1 < len(argv):
            value = argv[i + 1].strip()
            break
        if arg.startswith("--license="):
            value = arg.split("=", 1)[1].strip()
            break
    if not value:
        return None
    return ComateCredential(license=value, source="zulu", account_id=account_id_for(value))


def _persist_discovered(cred: ComateCredential) -> None:
    data = {
        "license": cred.license,
        "display_name": cred.display_name,
        # 保留真实来源，便于健康状态区分自动发现与 UI 手工录入。
        "source": cred.source,
        "account_id": cred.account_id,
    }
    _STORE.upsert(
        data,
        required_field="license",
        derive_id=lambda c: account_id_for(str(c["license"])),
        entry_fields=_entry_fields,
    )


def discover() -> ComateCredential | None:
    env = os.environ.get("COMATE_LICENSE", "").strip()
    if env:
        return ComateCredential(
            license=env, source="env", account_id=account_id_for(env),
        )
    saved = _saved()
    if saved:
        return saved
    found = _cli_login() or _zulu_process()
    if found:
        try:
            _persist_discovered(found)
        except OSError:
            # 只读 HOME 不应阻断本次请求；下次启动仍可再次发现。
            pass
        return found
    return None


def describe_state() -> dict[str, Any]:
    cred = discover()
    return {
        "ready": cred is not None,
        "account_id": cred.account_id if cred else "",
        "display_name": cred.display_name if cred else "",
        "source": cred.source if cred else "",
        "hint": "" if cred else MISSING_CREDENTIAL_HINT,
    }


def is_private_file(path: Path) -> bool:
    """测试/诊断用权限检查，不读取文件内容。"""
    try:
        return stat.S_IMODE(path.stat().st_mode) == 0o600
    except OSError:
        return False
