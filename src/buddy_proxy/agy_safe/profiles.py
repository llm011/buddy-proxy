"""agy-safe 多账号 profile 存储（纯本地元数据，绝不接触 OAuth token / Keychain）。

目录布局：
- ``<state_dir>/agy-safe/index.json``：账号索引（0600、flock + 原子写）
- ``<state_dir>/agy-safe/profiles/<id>/``：独立 ``HOME`` 目录（官方 ``agy`` 自己
  在里面管理文件态登录凭据）
- ``<state_dir>/agy-safe/profiles/<id>/workspace/``：该 profile 的空工作目录
  （执行 ``agy -p`` 时的默认 ``cwd``，不暴露用户项目目录）
- ``<state_dir>/agy-safe/models_cache.json``：从 ``agy models`` 缓存的模型目录
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import pathlib
import re
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any

from buddy_proxy.core import paths

_ID_RE = re.compile(r"^[a-zA-Z0-9._-]+$")
_LOCK = threading.Lock()


@dataclass
class AgySafeProfile:
    id: str
    alias: str = ""
    email: str = ""
    tier: str = ""
    tier_id: str = ""
    tier_manual: bool = False
    priority: int = 0
    created_at: float = 0.0
    last_login_ok: bool | None = None
    last_status_at: float | None = None
    last_error: str = ""

    @property
    def display_name(self) -> str:
        return self.alias or self.email or self.id

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "alias": self.alias,
            "email": self.email,
            "tier": self.tier,
            "tier_id": self.tier_id,
            "tier_manual": bool(self.tier_manual),
            "priority": int(self.priority),
            "created_at": self.created_at,
            "last_login_ok": self.last_login_ok,
            "last_status_at": self.last_status_at,
            "last_error": self.last_error,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AgySafeProfile":
        aid = str(raw.get("id") or "").strip()
        return cls(
            id=aid,
            alias=str(raw.get("alias") or "").strip(),
            email=str(raw.get("email") or "").strip(),
            tier=str(raw.get("tier") or "").strip(),
            tier_id=str(raw.get("tier_id") or "").strip(),
            tier_manual=bool(raw.get("tier_manual")),
            priority=int(raw.get("priority") or 0),
            created_at=float(raw.get("created_at") or 0.0),
            last_login_ok=(
                bool(raw["last_login_ok"])
                if raw.get("last_login_ok") is not None
                else None
            ),
            last_status_at=(
                float(raw["last_status_at"])
                if raw.get("last_status_at") is not None
                else None
            ),
            last_error=str(raw.get("last_error") or "").strip(),
        )


def normalize_tier_label(tier: str = "", tier_id: str = "") -> str:
    """把官方套餐名或 tier id 规范化为账号旁胶囊的短标签（未设置时返回空串）。"""
    raw_name = str(tier or "").strip()
    raw_id = str(tier_id or "").strip()
    probe = f"{raw_id} {raw_name}".lower()
    if not probe.strip():
        return ""
    if "ultra" in probe:
        return "Ultra"
    if "pro" in probe:
        return "Pro"
    if "plus" in probe:
        return "Plus"
    if "free" in probe:
        return "Free"
    return raw_name or raw_id


def base_dir() -> pathlib.Path:
    override = os.environ.get("AGY_SAFE_HOME", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    return paths.state_dir() / "agy-safe"


def index_path() -> pathlib.Path:
    return base_dir() / "index.json"


def profiles_root() -> pathlib.Path:
    return base_dir() / "profiles"


def models_cache_path() -> pathlib.Path:
    return base_dir() / "models_cache.json"


def _validate_id(account_id: str) -> str:
    aid = str(account_id or "").strip()
    if not aid or not _ID_RE.match(aid) or ".." in aid:
        raise ValueError(f"非法 profile id: {account_id!r}")
    return aid


def profile_dir(account_id: str) -> pathlib.Path:
    aid = _validate_id(account_id)
    return profiles_root() / aid


def workspace_dir(account_id: str) -> pathlib.Path:
    return profile_dir(account_id) / "workspace"


def ensure_profile_dirs(account_id: str) -> tuple[pathlib.Path, pathlib.Path]:
    pdir = profile_dir(account_id)
    wdir = workspace_dir(account_id)
    pdir.mkdir(parents=True, exist_ok=True)
    wdir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(pdir, 0o700)
    except OSError:
        pass
    return pdir, wdir


@contextlib.contextmanager
def _file_lock():
    root = base_dir()
    root.mkdir(parents=True, exist_ok=True)
    lock_file = root / ".lock"
    with _LOCK:
        fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def _atomic_write_json(path: pathlib.Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = ""
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            json.dump(data, tmp, ensure_ascii=False, indent=2)
            tmp.write("\n")
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp_name = tmp.name
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    finally:
        if tmp_name:
            try:
                pathlib.Path(tmp_name).unlink(missing_ok=True)
            except OSError:
                pass


def _load_index_unlocked() -> list[dict[str, Any]]:
    path = index_path()
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 损坏文件视为空列表，不阻断启动
        return []
    items = raw.get("accounts") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    return [x for x in items if isinstance(x, dict) and x.get("id")]


def _save_index_unlocked(items: list[dict[str, Any]]) -> None:
    _atomic_write_json(index_path(), {
        "version": 1,
        "updated_at": time.time(),
        "accounts": items,
    })


def list_accounts() -> list[AgySafeProfile]:
    with _file_lock():
        items = _load_index_unlocked()
    profiles = [AgySafeProfile.from_dict(x) for x in items]
    profiles.sort(key=lambda p: (p.priority, p.created_at, p.id))
    return profiles


def get_account(account_id: str) -> AgySafeProfile | None:
    aid = str(account_id or "").strip()
    if not aid:
        return None
    for p in list_accounts():
        if p.id == aid:
            return p
    return None


def create_account(*, alias: str = "", account_id: str | None = None) -> AgySafeProfile:
    aid = _validate_id(account_id) if account_id else f"p-{uuid.uuid4().hex[:8]}"
    alias_clean = str(alias or "").strip()[:64]
    with _file_lock():
        items = _load_index_unlocked()
        if any(str(x.get("id")) == aid for x in items):
            raise ValueError(f"profile 已存在: {aid}")
        max_prio = max((int(x.get("priority") or 0) for x in items), default=-1)
        prof = AgySafeProfile(
            id=aid,
            alias=alias_clean,
            priority=max_prio + 1,
            created_at=time.time(),
            last_login_ok=None,
        )
        ensure_profile_dirs(aid)
        items.append(prof.to_dict())
        _save_index_unlocked(items)
        return prof


def update_account(account_id: str, **fields: Any) -> AgySafeProfile | None:
    aid = _validate_id(account_id)
    allowed = {"alias", "email", "tier", "tier_id", "tier_manual", "last_login_ok", "last_status_at", "last_error"}
    with _file_lock():
        items = _load_index_unlocked()
        updated: dict[str, Any] | None = None
        for row in items:
            if str(row.get("id")) != aid:
                continue
            for k, v in fields.items():
                if k in allowed:
                    row[k] = v
            updated = row
            break
        if updated is None:
            return None
        _save_index_unlocked(items)
        return AgySafeProfile.from_dict(updated)


def update_tier(
    account_id: str,
    tier: str,
    *,
    tier_id: str = "",
    manual: bool = False,
) -> AgySafeProfile:
    """更新账号套餐信息。

    - ``manual=True``：用户手动保存。非空时置 ``tier_manual=True`` 防止后续自动刷新覆盖；
      留空时清除 ``tier`` / ``tier_id`` 并重置 ``tier_manual=False``，恢复自动识别。
    - ``manual=False``：自动识别回写。若该账号已被用户手动覆盖，则跳过不覆写。
    """
    aid = _validate_id(account_id)
    clean_tier = str(tier or "").strip()
    clean_id = str(tier_id or "").strip()
    if len(clean_tier) > 64:
        raise ValueError("套餐名称过长（≤64 字符）")
    if len(clean_id) > 64:
        raise ValueError("套餐 ID 过长（≤64 字符）")
    with _file_lock():
        items = _load_index_unlocked()
        updated: dict[str, Any] | None = None
        for row in items:
            if str(row.get("id")) != aid:
                continue
            if not manual and bool(row.get("tier_manual")):
                return AgySafeProfile.from_dict(row)
            if manual:
                row["tier"] = clean_tier
                row["tier_id"] = ""
                row["tier_manual"] = bool(clean_tier)
            else:
                if clean_tier or clean_id:
                    row["tier"] = clean_tier or clean_id
                    row["tier_id"] = clean_id
                    row["tier_manual"] = False
            updated = row
            break
        if updated is None:
            raise ValueError(f"账号不存在: {aid}")
        _save_index_unlocked(items)
        return AgySafeProfile.from_dict(updated)


def rename_account(account_id: str, alias: str) -> AgySafeProfile:
    aid = _validate_id(account_id)
    clean = str(alias or "").strip()
    if len(clean) > 64:
        raise ValueError("别名过长（≤64 字符）")
    updated = update_account(aid, alias=clean)
    if updated is None:
        raise ValueError(f"账号不存在: {aid}")
    return updated


def reorder_accounts(ids: list[str]) -> list[AgySafeProfile]:
    cleaned = [str(i).strip() for i in ids if str(i).strip()]
    with _file_lock():
        items = _load_index_unlocked()
        by_id = {str(x.get("id")): x for x in items}
        existing = set(by_id.keys())
        if set(cleaned) != existing or len(cleaned) != len(existing):
            raise ValueError("ids 必须是现有全部账号 id 的完整列表（不可重复或遗漏）")
        for prio, aid in enumerate(cleaned):
            by_id[aid]["priority"] = prio
        ordered = [by_id[aid] for aid in cleaned]
        _save_index_unlocked(ordered)
        return [AgySafeProfile.from_dict(x) for x in ordered]


def delete_account(account_id: str) -> bool:
    aid = _validate_id(account_id)
    with _file_lock():
        items = _load_index_unlocked()
        remaining = [x for x in items if str(x.get("id")) != aid]
        if len(remaining) == len(items):
            return False
        for prio, row in enumerate(sorted(remaining, key=lambda r: (int(r.get("priority") or 0), float(r.get("created_at") or 0.0)))):
            row["priority"] = prio
        _save_index_unlocked(remaining)
    pdir = profile_dir(aid)
    if pdir.exists():
        shutil.rmtree(pdir, ignore_errors=True)
    return True


def load_models_cache() -> list[dict[str, Any]]:
    path = models_cache_path()
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        models = raw.get("models") if isinstance(raw, dict) else raw
        if isinstance(models, list):
            return [m for m in models if isinstance(m, dict) and m.get("id")]
    except Exception:  # noqa: BLE001
        pass
    return []


def save_models_cache(models: list[dict[str, Any]]) -> None:
    _atomic_write_json(models_cache_path(), {
        "updated_at": time.time(),
        "models": models,
    })


def accounts_status() -> dict[str, Any]:
    """纯本地账号快照（供管理页、ACCOUNT_META / account_names 与账号管理弹窗复用）。"""
    profiles = list_accounts()
    out: list[dict[str, Any]] = []
    usable = 0
    for idx, p in enumerate(profiles, 1):
        # last_login_ok is True: 已验证登录；None: 新建待登录；False: 未登录/失效
        status = "ok" if p.last_login_ok is True else ("pending" if p.last_login_ok is None else "login_required")
        if p.last_login_ok is True:
            usable += 1
        out.append({
            "id": p.id,
            "alias": p.alias,
            "email": p.email,
            "name": p.display_name,
            "label": p.display_name,
            "tier": p.tier,
            "tier_id": p.tier_id,
            "tier_label": normalize_tier_label(p.tier, p.tier_id),
            "tier_manual": bool(p.tier_manual),
            "index": idx,
            "priority": p.priority,
            "token": "ok" if p.last_login_ok is True else "missing",
            "cred_invalid": p.last_login_ok is False,
            "status": status,
            "last_login_ok": p.last_login_ok,
            "last_status_at": p.last_status_at,
            "last_error": p.last_error,
            "created_at": p.created_at,
            "cooling": [],
        })
    return {
        "enabled": True,
        "accounts": out,
        "usable": usable,
        "total": len(out),
    }
