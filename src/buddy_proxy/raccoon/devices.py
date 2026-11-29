"""raccoon 设备台账：把「客户端设备 id」与「上游设备记录 id」严格分开。

## 为什么需要这个模块（两个 id 被搞混过一次）

上游的 ``/api/web/auth/v1/devices_current_bind`` 有**两个不同**的 id：

``client_device_id``（请求体里，我们发的）
    我们自己编的设备标识，是**会话的一部分**。上游校验它与「这个 JWT 会话建立
    时用的那个值」一致，否则回::

        400 {"details": "param device_session_mismatch invalid"}

``data.device_id``（响应里，上游回的）
    上游给这台设备建的**记录** id，形如
    ``dev6610a8820a7607b793bc4d97675-9927-48a1-8768-96223a24d72a``（58 字符）。
    它是**只读的回执**，不能当 ``client_device_id`` 发回去。

历史 bug：``_remember_device_id`` 把上游回的 ``data.device_id`` 写进 cred 的
``device_id`` 字段，而 ``_device_id_for`` 又优先读这个字段去填
``client_device_id``。于是从第二次请求起，发的 client id 就变成了上游记录 id，
上游判定不匹配 → ``trusted=false / reason=device_session_mismatch``。

**这个错会自我掩盖**：绑定接口偶然成功一次（或上游换了会话）之后，
``_bound_ok`` 内存缓存把它标成"已绑定"，此后每个请求都带着错的 client id，
而内存里以为一切正常。表现就是「账号用一阵就被判异常调用」——200108/200109。

2026-11-30 实测确认：同一账号发 ``client_device_id`` 用派生值 → 200，
用上游记录 id（58 字符）→ 400 ``device_session_mismatch``。

## 派生值为什么是稳定的

``sha256("raccoon-device:" + account_id)[:32]``：只依赖 account_id，与任何已存
值无关（历史 bug 的第二种形态是拿已存值当哈希输入，导致每绑一次值就变一次）。

## 台账结构

``devices.json``::

    {"version": 1,
     "accounts": {
       "<account_id>": {
         "client_id": "9a56bb...32hex",      # 发出去的，稳定
         "record_id": "dev660e...",          # 上游回执，只做诊断
         "session_id": "web660e...",         # 上游回执，只做诊断
         "bound_at": 1795975353.0,
         "history": [{"client_id": "...", "record_id": "...", "at": 1795...}]
       }}}

``history`` 保留最近若干条成功绑定，用于「绑定失效时按历史顺序回退」——但
注意：**回退的只能是 client_id**（会话相关），不是 record_id。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .credentials import raccoon_state_dir

log = logging.getLogger(__name__)

_FILE = "devices.json"

#: 上游 ``device_id`` 列的宽度（超了回 500 varchar(64)）。
MAX_ID_LEN = 64

#: client_id 的规范长度（sha256 前 32 位 hex）。
CLIENT_ID_LEN = 32

#: 每个账号保留多少条绑定历史（够回退，又不至于无限长）。
_HISTORY_LIMIT = 8

_lock = threading.RLock()


def _path() -> Path:
    return raccoon_state_dir() / _FILE


def derive_client_id(account_id: str) -> str:
    """该账号的客户端设备 id。

    **只能依赖 account_id。** 传任何「已存值」进来都会导致每绑一次值变一次，
    最终上游判定会话不匹配——这是本模块存在的原因，别绕开它。
    """
    return hashlib.sha256(f"raccoon-device:{account_id}".encode()).hexdigest()[
        :CLIENT_ID_LEN]


def _load() -> dict[str, Any]:
    path = _path()
    try:
        raw = path.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return {"version": 1, "accounts": {}}
    try:
        data = json.loads(raw)
    except ValueError:
        log.warning("raccoon 设备台账解析失败（%s），当作空表", path)
        return {"version": 1, "accounts": {}}
    if not isinstance(data, dict):
        return {"version": 1, "accounts": {}}
    accounts = data.get("accounts")
    if not isinstance(accounts, dict):
        data["accounts"] = {}
    data.setdefault("version", 1)
    return data


def _save(data: dict[str, Any]) -> None:
    """原子写（先写临时文件再 rename），避免半写导致台账读不出来。"""
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".devices-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def client_id_for(account_id: str) -> str:
    """发给上游的 ``client_device_id``。

    优先级：台账里记录的 client_id（上次真绑成功过的那个）> 派生值。

    ⚠ **绝不读 cred 的 ``device_id`` 字段**。那是历史遗留的混合字段，
    里面可能存着上游 ``data.device_id`` 记录 id（58 字符）。
    2026-11-30 修复前它就是这么被污染的：读出来当 client id 发，上游一律回
    400 ``device_session_mismatch``，而本地还以为绑好了。
    """
    with _lock:
        entry = _load()["accounts"].get(account_id) or {}
    recorded = str(entry.get("client_id") or "").strip()
    if recorded and len(recorded) <= MAX_ID_LEN:
        return recorded
    return derive_client_id(account_id)


def record_bind(account_id: str, *, client_id: str,
                record_id: str = "", session_id: str = "") -> None:
    """记一次**成功**绑定。

    只记成功：失败的响应里 ``data.device_id`` 可能是上游临时分配的、也可能
    根本没绑上，写进台账会污染回退顺序。
    """
    client_id = str(client_id or "").strip()
    if not client_id or len(client_id) > MAX_ID_LEN:
        log.warning("raccoon 账号 %s 的 client_device_id 非法（len=%d），不记账",
                    account_id, len(client_id))
        return
    record_id = str(record_id or "").strip()[:MAX_ID_LEN]
    session_id = str(session_id or "").strip()[:MAX_ID_LEN]
    now = time.time()
    with _lock:
        data = _load()
        entry = data["accounts"].get(account_id)
        if not isinstance(entry, dict):
            entry = {}
        hist = entry.get("history")
        hist = hist if isinstance(hist, list) else []
        hist.append({"client_id": client_id, "record_id": record_id, "at": now})
        entry.update({
            "client_id": client_id,
            "record_id": record_id or entry.get("record_id", ""),
            "session_id": session_id or entry.get("session_id", ""),
            "bound_at": now,
            "history": hist[-_HISTORY_LIMIT:],
        })
        data["accounts"][account_id] = entry
        try:
            _save(data)
        except OSError as exc:  # noqa: BLE001 - 记账失败不该影响转发
            log.warning("raccoon 账号 %s 设备台账写盘失败: %s", account_id, exc)


def get(account_id: str) -> dict[str, Any]:
    """该账号的台账条目（无则空 dict）。"""
    with _lock:
        entry = _load()["accounts"].get(account_id)
    return dict(entry) if isinstance(entry, dict) else {}


def is_suspicious(info: dict[str, Any]) -> bool:
    """``user_info`` 的 ``trusted_device`` 是否表示「会话与设备不一致」。

    认三个信号，任一命中即视为需要重绑：

    * ``trusted`` 显式为 ``False``；
    * ``needs_bind`` 为 ``True``；
    * ``device_bind_state`` 是 ``suspicious``（上游对 mismatch 的用词）。

    ``reason`` 里有 ``device_session_mismatch`` 时也认——这是最直接的证据。
    """
    if not isinstance(info, dict):
        return False
    td = info.get("trusted_device")
    if isinstance(td, dict):
        if td.get("trusted") is False:
            return True
        if td.get("needs_bind") is True:
            return True
        if str(td.get("reason") or "").lower() == "device_session_mismatch":
            return True
        if str(td.get("device_bind_state") or "").lower() == "suspicious":
            return True
    if str(info.get("device_bind_state") or "").lower() == "suspicious":
        return True
    return False


def clear(account_id: str | None = None) -> None:
    """删除账号时清掉它的台账（``None`` 清全部，测试隔离用）。"""
    with _lock:
        data = _load()
        if account_id is None:
            data["accounts"] = {}
        else:
            data["accounts"].pop(account_id, None)
        try:
            _save(data)
        except OSError:
            pass


def candidate_client_ids(account_id: str) -> list[str]:
    """绑定失败时按优先级依次尝试的 client id 列表（去重）。

    顺序：

    1. 台账里**最近成功过**的 client_id（它最可能仍被上游认）；
    2. 台账历史里更早成功过的（会话可能还留着旧登记）；
    3. 派生值（永远存在的兜底）。

    为什么只回退 **client_id**、不回退 ``record_id``：前者是会话的一部分，
    上游可能仍认旧的；后者是上游记录 id，发回去一定不匹配（实测 400
    ``device_session_mismatch``）。
    """
    out: list[str] = []

    def _add(value: str) -> None:
        value = str(value or "").strip()
        if value and len(value) <= MAX_ID_LEN and value not in out:
            out.append(value)

    entry = get(account_id)
    _add(str(entry.get("client_id") or ""))
    hist = entry.get("history")
    if isinstance(hist, list):
        for row in reversed(hist):
            if isinstance(row, dict):
                _add(str(row.get("client_id") or ""))
    _add(derive_client_id(account_id))
    # 被上游拒过的排到最后——它们大概率还是会失败，别浪费写操作配额
    rejected = set(_rejected(account_id))
    if rejected:
        out = [c for c in out if c not in rejected] + [c for c in out if c in rejected]
    return out


def mark_client_id_rejected(account_id: str, client_id: str) -> None:
    """记下「这个 client_id 被上游拒了」，下一轮回退到别的候选。

    只记拒绝、不改台账的 ``client_id`` 主字段——主字段只由**成功**绑定更新，
    否则一次失败会把好不容易绑上的值也丢掉。
    """
    client_id = str(client_id or "").strip()
    if not client_id:
        return
    with _lock:
        data = _load()
        entry = data["accounts"].get(account_id)
        if not isinstance(entry, dict):
            entry = {}
        rejected = entry.get("rejected")
        rejected = rejected if isinstance(rejected, list) else []
        if client_id not in rejected:
            rejected.append(client_id)
        entry["rejected"] = rejected[-_HISTORY_LIMIT:]
        data["accounts"][account_id] = entry
        try:
            _save(data)
        except OSError:
            pass


def _rejected(account_id: str) -> list[str]:
    entry = get(account_id)
    rejected = entry.get("rejected")
    return [str(x) for x in rejected] if isinstance(rejected, list) else []
