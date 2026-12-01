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

## 「代际」：让换码真的可换，同时保持稳定

派生值只依赖 account_id，于是**一个账号永远只有一个机器码**——这是 2026-12-01
发现的第二个问题：台账里的 ``history`` 看着有七八条，去重后其实全是同一个值，
``candidate_client_ids`` 退化成单元素列表，「回退到上一个候选」等于什么也没做。

现在派生带一个 **generation**（代际）参数：

    sha256("raccoon-device:{account_id}")        # gen=0，与历史值完全一致
    sha256("raccoon-device:{account_id}:g1")     # gen=1
    ...

``gen=0`` 刻意与旧实现逐字节相同，所以升级**不会**导致所有账号重新绑定一次
（那本身就会被算作异常行为）。换码只在 :func:`rotate_generation` 里发生，并且
有冷却与上限——2026-11-30 实测：几分钟内连续几次 bind 就把账号打成 200109。
**换码不是「越多越好」的工具，是设备被上游拉黑后的最后手段。**

## 台账结构

``devices.json``::

    {"version": 1,
     "accounts": {
       "<account_id>": {
         "client_id": "9a56bb...32hex",      # 发出去的，稳定
         "gen": 0,                            # 代际（换码计数）
         "record_id": "dev660e...",          # 上游回执，只做诊断
         "session_id": "web660e...",         # 上游回执，只做诊断
         "bound_at": 1795975353.0,           # 最近一次成功绑定
         "rotated_at": 1795975353.0,          # 最近一次换码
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

#: 换码上限：最多换到第几代。上游对「同一账号反复出现新设备」本身就会警觉，
#: 无限换码等于把账号主动打成 200109（2026-11-30 实测：几分钟内几次 bind 就中招）。
MAX_GENERATION = 5

#: 两次换码之间的最小间隔（秒）。与 provider 的 ``_BIND_MIN_INTERVAL_S``
#: 同一个理由，但更严：换码是**新设备上线**，比重复绑定更显眼。
ROTATE_MIN_INTERVAL_S = 6 * 3600.0

_lock = threading.RLock()


def _path() -> Path:
    return raccoon_state_dir() / _FILE


def derive_client_id(account_id: str, generation: int = 0) -> str:
    """该账号第 ``generation`` 代的客户端设备 id。

    **只能依赖 account_id 与代际**，册子里存的任何值都不参与计算——传已存值
    进来会每绑一次变一次，最终上游判会话不匹配（本模块存在的理由）。

    ``generation=0`` 与历史实现逐字节一致（``sha256("raccoon-device:{id}")``），
    这样升级不会让所有账号被动换码、白吃一轮 200109。
    """
    seed = f"raccoon-device:{account_id}"
    if generation > 0:
        seed = f"{seed}:g{generation}"
    return hashlib.sha256(seed.encode()).hexdigest()[:CLIENT_ID_LEN]


def _entry(account_id: str) -> dict[str, Any]:
    with _lock:
        entry = _load()["accounts"].get(account_id)
    return dict(entry) if isinstance(entry, dict) else {}


def generation_for(account_id: str) -> int:
    """该账号当前代际（读不出来按 0 算——0 代就是历史值，最安全）。"""
    raw = _entry(account_id).get("gen")
    try:
        gen = int(raw)
    except (TypeError, ValueError):
        return 0
    return max(0, min(gen, MAX_GENERATION))


def rotate_generation(account_id: str, *, now: float | None = None) -> int | None:
    """把账号推进到下一代，返回新代际；不允许换码时返回 ``None``。

    什么时候才该换码：设备**被上游记住并一直在拒**（同一个 client_id 反复
    ``device_session_mismatch`` / 重绑也救不回来）。普通 200108/200109 不该换——
    那是调用行为的判罚，换码救不了，反而多一次「新设备上线」的异常信号。

    两道闸：

    * 代际上限 :data:`MAX_GENERATION`；
    * 冷却 :data:`ROTATE_MIN_INTERVAL_S`。
    """
    now = time.time() if now is None else now
    with _lock:
        data = _load()
        entry = data["accounts"].get(account_id)
        entry = dict(entry) if isinstance(entry, dict) else {}
        try:
            gen = int(entry.get("gen") or 0)
        except (TypeError, ValueError):
            gen = 0
        if gen >= MAX_GENERATION:
            log.warning("raccoon 账号 %s 已换到第 %d 代（上限），不再换码",
                        account_id, gen)
            return None
        rotated_at = entry.get("rotated_at")
        if isinstance(rotated_at, (int, float)) and now - rotated_at < ROTATE_MIN_INTERVAL_S:
            log.info("raccoon 账号 %s 距上次换码仅 %.0fs（下限 %.0fs），本轮不换",
                     account_id, now - rotated_at, ROTATE_MIN_INTERVAL_S)
            return None
        gen += 1
        entry["gen"] = gen
        entry["rotated_at"] = now
        data["accounts"][account_id] = entry
        try:
            _save(data)
        except OSError as exc:  # noqa: BLE001
            log.warning("raccoon 账号 %s 换码落盘失败: %s", account_id, exc)
            return None
    return gen


def reset_generation(account_id: str) -> None:
    """把代际与换码时间清掉（删账号 / 测试隔离用）。"""
    with _lock:
        data = _load()
        entry = data["accounts"].get(account_id)
        if not isinstance(entry, dict):
            return
        entry.pop("gen", None)
        entry.pop("rotated_at", None)
        entry.pop("last_bind_write_at", None)
        data["accounts"][account_id] = entry
        try:
            _save(data)
        except OSError:
            pass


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
    已确认被上游拒绝的绑定码不算——换码后它只能留在 history 供诊断，不能
    继续被聊天与签到发回去（否则 ``rotate_generation`` 换了台账却没人用）。

    ⚠ **绝不读 cred 的 ``device_id`` 字段**。那是历史遗留的混合字段，
    里面可能存着上游 ``data.device_id`` 记录 id（58 字符）。
    2026-11-30 修复前它就是这么被污染的：读出来当 client id 发，上游一律回
    400 ``device_session_mismatch``，而本地还以为绑好了。
    """
    with _lock:
        entry = _load()["accounts"].get(account_id) or {}
        rejected = entry.get("rejected")
        rejected = rejected if isinstance(rejected, list) else []
    recorded = str(entry.get("client_id") or "").strip()
    fallback = derive_client_id(account_id, generation_for(account_id))
    if (recorded and len(recorded) <= MAX_ID_LEN
            and recorded not in rejected):
        return recorded
    if fallback not in rejected:
        return fallback
    # 连当前代的派生码也被拒时，不能把它再发出去（0 代主码恰好就是派生码
    # 的常见场景）。留空让 provider 先走受冷却约束的换码流程；换码成功后
    # 新码自然成为非拒绝的当前代派生值。
    return ""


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


def last_bind_write_at(account_id: str) -> float:
    """最近一次**下发 bind 写请求**的时刻（跨进程持久化，0 表示没有记录）。

    为什么要落盘：写节流原来只在 ``provider._bind_last_write`` 内存里，进程
    重启即清零，重启后的第一条请求就会再发一次 bind。而 2026-11-30 实测：
    短时间内连续几次 bind 就把账号打成 200109（上游把「反复绑定」直接当
    非官方客户端行为）。重启是常态（``./buddy restart``），不落盘等于每次
    重启都主动送一次异常信号。
    """
    raw = _entry(account_id).get("last_bind_write_at")
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 0.0


def mark_bind_write(account_id: str, *, at: float | None = None) -> None:
    """记一次「已下发 bind 写请求」——**失败也要记**，上游已经看见了这次写。"""
    now = time.time() if at is None else at
    with _lock:
        data = _load()
        entry = data["accounts"].get(account_id)
        entry = dict(entry) if isinstance(entry, dict) else {}
        entry["last_bind_write_at"] = now
        data["accounts"][account_id] = entry
        try:
            _save(data)
        except OSError as exc:  # noqa: BLE001 - 记账失败不该影响转发
            log.warning("raccoon 账号 %s 绑定时间落盘失败: %s", account_id, exc)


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
    3. 当前代际的派生值（永远存在的兜底；尚未启用的未来代际不在此列）。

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
    # 兜底候选必须是**当前代际**的派生值：不换代时它就是历史值（行为不变），
    # 换代后它才是新机器码——否则「换码」只会把值换回被拉黑的旧码。
    _add(derive_client_id(account_id, generation_for(account_id)))
    # 不预先把未来代际全塞进候选：候选是「已经绑定成功或当前该用的码」，
    # 未来代际只能由 rotate_generation 显式、受冷却约束地启用。否则一次失败
    # 就会顺着候选悄悄试到下一代，写操作次数与设备更换都失控。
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


def is_device_mismatch_response(status_code: int, detail: str) -> bool:
    """绑定接口是否明确说「会话里的设备码不匹配」。

    不能把所有 ``>=400`` 都当设备拒绝：401 是会话过期，429 是调用频率/风控，
    它们都会让绑定失败，但换码解决不了，还会额外制造「新设备上线」信号。
    """
    return status_code == 400 and "device_session_mismatch" in (detail or "").lower()


def should_rotate(account_id: str) -> bool:
    """设备这条路走不下去了吗：当前 client_id 已被上游拒过，且还有下一代可换。

    判据刻意只认「**这个 client_id 被拒**」（``mark_client_id_rejected`` 记的），
    不认 200108/200109。后者是调用行为的判罚：换台设备用同样的方式调用，一样
    会被判——换码在这两种码上纯属增加「新设备上线」的异常信号。
    """
    entry = _entry(account_id)
    # 查台账里「上次成功绑定的主码」，不能用 client_id_for 的回退值：自定义
    # 主码被拒后它已经回落到派生值，拿回退值判断会永远看不到「主码被拒」。
    current = str(entry.get("client_id") or "").strip()
    if not current or current not in _rejected(account_id):
        return False
    if generation_for(account_id) >= MAX_GENERATION:
        return False
    rotated_at = _entry(account_id).get("rotated_at")
    if isinstance(rotated_at, (int, float)):
        return time.time() - rotated_at >= ROTATE_MIN_INTERVAL_S
    return True
