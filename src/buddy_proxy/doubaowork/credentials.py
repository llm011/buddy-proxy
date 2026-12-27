"""豆包工作纯 HTTP 渠道的凭据（Cookie 账号池）。

设计目标：
- **不依赖 CDP/浏览器在线**：账号 Cookie 从本机豆包桌面端一次性导入后落盘，
  后续聊天请求都是纯 Python HTTP；
- **多账号池**：``~/.buddy-proxy/doubaowork/accounts/<uid>.json`` 每账号一份，
  支持 failover（失效 / 限流切下一个）；
- **有效期**：``sessionid`` 实测 60 天、``ttwid`` 1 年，导入时记录 ``expires_at``，
  卡片/健康信息里给出剩余天数；
- **安全**：cookie 只落盘 0600，不回显到日志/健康接口（只显示 uid 尾号或昵称）。

数据来源（导入顺序，可用 ``import_from_local_state`` / ``import_from_cookie_header``）：

1. 本机 ``~/Library/Application Support/DoubaoWork/Local State`` 的
   ``x-tt-multi-sids``（``uid:sid|uid2:sid2`` URL 编码）→ 拿到每个账号的
   ``sessionid`` + 设备信息（device_id 等）；
2. 若 CDP（``127.0.0.1:9223``）在线，用 ``Network.getAllCookies`` 一次性导出
   完整 Cookie（含 ``ttwid``/``odin_tt``/``passport_csrf_token``），按 ``sessionid``
   匹配回填到对应账号（只是导入时的可选补全，运行时不依赖）；
3. 手工粘贴 Cookie 串（``import_from_cookie_header``）兜底。
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

from ..core.paths import state_dir

log = logging.getLogger(__name__)

#: 账号文件目录（``~/.buddy-proxy/doubaowork/accounts/``）。
_SUBDIR = "doubaowork"
_ACCOUNTS_SUBDIR = "accounts"

#: sessionid 实测有效期（秒）：60 天（2026-12 实测 expires 差值为 ~60 天）。
SESSION_TTL_S = 60 * 24 * 3600

_LOCAL_STATE_CANDIDATES = (
    pathlib.Path.home() / "Library/Application Support/DoubaoWork/Local State",
    pathlib.Path.home() / "Library/Application Support/Doubao/Local State",
)

#: 导入时从 CDP Cookie 里保留的「设备/风控」类 cookie（按名字）。
_DEVICE_COOKIE_NAMES = (
    "ttwid", "odin_tt", "passport_csrf_token", "passport_csrf_token_default",
    "s_v_web_id", "__tea__ug__uid", "sid_guard", "uid_tt", "uid_tt_ss",
    "sid_tt", "is_staff_user", "gd_random", "samantha_web_web_id", "msToken",
)


def accounts_dir() -> pathlib.Path:
    """账号池目录：``<state_dir>/doubaowork/accounts``。"""
    path = state_dir() / _SUBDIR / _ACCOUNTS_SUBDIR
    try:
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _account_file(uid: str) -> pathlib.Path:
    safe = re.sub(r"[^0-9A-Za-z_.-]", "_", uid) or "unknown"
    return accounts_dir() / f"{safe}.json"


# ---------------------------------------------------------------------------
# 账号模型
# ---------------------------------------------------------------------------


@dataclass
class Account:
    """一个豆包账号的 Cookie 凭据（落盘在 ``accounts/<uid>.json``）。"""

    uid: str
    sessionid: str
    sessionid_ss: str = ""
    device_id: str = ""
    #: 上游 passport 接口拉到的官方昵称（只由自动拉取/刷新写入，用户不改它）。
    nickname: str = ""
    #: 用户自定义备注名（管理页 ✎ 改名）；显示优先级 alias > nickname > 尾号。
    #: passport 拉昵称只写 nickname，绝不清空 alias。
    alias: str = ""
    #: 持久化顺位键（越大越靠前）；0 = 没排过，退回 ``imported_at`` 升序。
    order: float = 0.0
    expires_at: float = 0.0
    imported_at: float = 0.0
    source: str = ""
    #: 额外 cookie（设备/风控类，按名字存）：ttwid / odin_tt / passport_csrf_token...
    extra: dict[str, str] = field(default_factory=dict)
    #: 运行态标记：``invalid``（登录失效）/ ``rate_limited``（限流冷却）
    disabled: bool = False
    disabled_reason: str = ""
    disabled_at: float = 0.0
    cooldown_until: float = 0.0

    @property
    def display_name(self) -> str:
        """管理页/日志统一展示名：alias > nickname > 豆包工作 #尾号。"""
        return self.alias or self.nickname or f"豆包工作 #{self.uid[-6:] if len(self.uid) > 6 else self.uid}"

    @property
    def expired(self) -> bool:
        return bool(self.expires_at) and self.expires_at < time.time()

    @property
    def days_left(self) -> float | None:
        if not self.expires_at:
            return None
        return round((self.expires_at - time.time()) / 86400, 1)

    def cookie_header(self) -> str:
        """组装 ``Cookie`` 请求头（sessionid 打头 + 设备类 cookie）。"""
        pairs: dict[str, str] = {}
        if self.sessionid:
            pairs["sessionid"] = self.sessionid
            pairs["sessionid_ss"] = self.sessionid_ss or self.sessionid
        for k, v in (self.extra or {}).items():
            if v:
                pairs[k] = v
        return "; ".join(f"{k}={v}" for k, v in pairs.items())

    def to_dict(self) -> dict[str, Any]:
        return {
            "uid": self.uid,
            "sessionid": self.sessionid,
            "sessionid_ss": self.sessionid_ss or self.sessionid,
            "device_id": self.device_id,
            "nickname": self.nickname,
            "alias": self.alias,
            "order": self.order,
            "expires_at": self.expires_at,
            "imported_at": self.imported_at,
            "source": self.source,
            "extra": dict(self.extra),
            "disabled": self.disabled,
            "disabled_reason": self.disabled_reason,
            "disabled_at": self.disabled_at,
            "cooldown_until": self.cooldown_until,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Account | None":
        if not isinstance(raw, dict):
            return None
        uid = str(raw.get("uid") or "").strip()
        sid = str(raw.get("sessionid") or "").strip()
        if not uid or not sid:
            return None
        extra = raw.get("extra") if isinstance(raw.get("extra"), dict) else {}
        return cls(
            uid=uid,
            sessionid=sid,
            sessionid_ss=str(raw.get("sessionid_ss") or sid),
            device_id=str(raw.get("device_id") or ""),
            nickname=str(raw.get("nickname") or ""),
            alias=str(raw.get("alias") or ""),
            order=_float(raw.get("order")),
            expires_at=_float(raw.get("expires_at")),
            imported_at=_float(raw.get("imported_at")),
            source=str(raw.get("source") or ""),
            extra={str(k): str(v) for k, v in extra.items() if isinstance(v, str)},
            disabled=bool(raw.get("disabled")),
            disabled_reason=str(raw.get("disabled_reason") or ""),
            disabled_at=_float(raw.get("disabled_at")),
            cooldown_until=_float(raw.get("cooldown_until")),
        )

    def public_view(self) -> dict[str, Any]:
        """给健康/卡片用的脱敏视图（绝不带 cookie 值）。"""
        return {
            "uid_tail": self.uid[-6:] if len(self.uid) > 6 else self.uid,
            "nickname": self.nickname or "",
            "alias": self.alias or "",
            "disabled": self.disabled,
            "disabled_reason": self.disabled_reason,
            "expired": self.expired,
            "expires_at": self.expires_at or None,
            "days_left": self.days_left,
        }


def _float(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


# ---------------------------------------------------------------------------
# 账号池读写
# ---------------------------------------------------------------------------


def list_accounts() -> list[Account]:
    """读取账号池（按 ``order`` 降序，其次 ``imported_at`` 升序，稳定的主账号在前）。"""
    directory = accounts_dir()
    accounts: list[Account] = []
    for path in sorted(directory.glob("*.json")):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        acc = Account.from_dict(raw)
        if acc is not None:
            accounts.append(acc)
    accounts.sort(key=lambda a: (-(a.order or 0), a.imported_at or 0, a.uid))
    return accounts


def save_account(acc: Account) -> None:
    path = _account_file(acc.uid)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(acc.to_dict(), ensure_ascii=False, indent=1), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def load_account(uid: str) -> Account | None:
    path = _account_file(uid)
    if not path.exists():
        return None
    try:
        return Account.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None


def delete_account(uid: str) -> bool:
    path = _account_file(uid)
    if path.exists():
        path.unlink()
        return True
    return False


def _reload(uid: str) -> Account | None:
    """重读最新落盘内容再改，避免覆盖并发写入的字段（如刚刚拉到的 nickname/alias）。"""
    return load_account(uid)


def mark_disabled(uid: str, reason: str = "login_required") -> None:
    acc = _reload(uid)
    if acc is None:
        return
    acc.disabled = True
    acc.disabled_reason = reason
    acc.disabled_at = time.time()
    save_account(acc)


def mark_cooldown(uid: str, seconds: float, reason: str = "rate_limited") -> None:
    acc = _reload(uid)
    if acc is None:
        return
    acc.cooldown_until = time.time() + max(1.0, float(seconds))
    acc.disabled_reason = reason
    save_account(acc)


def mark_ok(uid: str) -> None:
    acc = _reload(uid)
    if acc is None:
        return
    changed = False
    if acc.disabled:
        acc.disabled = False
        acc.disabled_reason = ""
        acc.disabled_at = 0.0
        changed = True
    if acc.cooldown_until:
        acc.cooldown_until = 0.0
        changed = True
    if changed:
        save_account(acc)
    # 账号恢复可用但还没昵称：后台补拉一次（1 小时内至多一次，不阻塞热路径）。
    maybe_fill_nickname_bg(acc)


def reorder_accounts(ids: list[str]) -> list[Account]:
    """重写账号顺位（``ids`` = 完整顺序列表，第 1 个最优先）。

    持久化到每个账号的 ``order``（越大越靠前），不依赖 ``imported_at``——
    重命名/刷新昵称只改 alias/nickname，不会打乱顺位。缺号/多号/重复都报
    ``ValueError``（与其它通道的 ``reorder_accounts`` 契约一致）。
    """
    accounts = list_accounts()
    known = [a.uid for a in accounts]
    want = [str(i) for i in ids or []]
    if not want or len(want) != len(set(want)):
        raise ValueError("ids 必须是不重复的账号 id 列表")
    if set(want) != set(known):
        raise ValueError("ids 必须恰好包含账号池里的全部账号（不多不少）")
    total = len(want)
    for rank, uid in enumerate(want):
        acc = _reload(uid)
        if acc is None:
            continue
        acc.order = float(total - rank)
        save_account(acc)
    return list_accounts()


def rename_account(uid: str, alias: str) -> Account:
    """设置用户自定义备注名（只改显示用 ``alias``；空串 = 恢复默认显示名）。"""
    acc = _reload(uid)
    if acc is None:
        raise ValueError(f"账号不存在: {uid}")
    cleaned = (alias or "").strip()
    if len(cleaned) > 64:
        raise ValueError("别名过长（≤64 字符）")
    acc.alias = cleaned
    save_account(acc)
    return acc


def set_nickname(uid: str, nickname: str) -> Account | None:
    """写入 passport 拉到的官方昵称；空串不覆盖已有昵称，且永不动 ``alias``。"""
    cleaned = (nickname or "").strip()
    acc = _reload(uid)
    if acc is None:
        return None
    if not cleaned or cleaned == acc.nickname:
        return acc
    acc.nickname = cleaned
    save_account(acc)
    return acc


# ---------------------------------------------------------------------------
# 昵称拉取（passport 账号信息，纯 HTTP）
# ---------------------------------------------------------------------------

PASSPORT_ACCOUNT_INFO_PATH = "/passport/account/info/"
#: 昵称拉取超时（秒）。
NICKNAME_TIMEOUT_S = 10.0
#: 上一次昵称拉取尝试时间（uid → epoch 秒），仅进程内节流，不落盘。
_NICKNAME_ATTEMPTED: dict[str, float] = {}
#: 同一账号两次自动拉取的间隔（秒）：热路径（mark_ok）上补昵称时避免频繁打上游。
NICKNAME_RETRY_S = 3600.0


def parse_passport_nickname(data: Any) -> str:
    """passport ``/passport/account/info/`` 响应 → 昵称（优先 nickname，再 screen_name）。

    业务码非 0 / 没有 ``data`` 字典 / 没有昵称都返回空串，不抛异常。
    """
    if not isinstance(data, dict):
        return ""
    code = data.get("code")
    if code not in (None, 0, "0"):
        return ""
    inner = data.get("data")
    if not isinstance(inner, dict):
        return ""
    for key in ("nickname", "screen_name"):
        value = inner.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def fetch_account_nickname(acc: Account, timeout: float = NICKNAME_TIMEOUT_S) -> str:
    """用该账号自己的 Cookie 调 ``/passport/account/info/`` 拉昵称。

    纯 HTTP（不碰 CDP / 浏览器）。任何网络/解析失败返回空串，不抛异常；
    不打印 cookie。
    """
    import urllib.error
    import urllib.request

    from .client import make_client

    client = make_client(acc, timeout=timeout)
    url = (
        f"{client.base_url}{PASSPORT_ACCOUNT_INFO_PATH}?"
        + client._query(for_chat=False)
    )
    req = urllib.request.Request(
        url,
        data=b"{}",
        headers=client.headers(accept="application/json"),
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
    except (urllib.error.URLError, ValueError, OSError) as exc:
        log.info("doubaowork nickname fetch failed uid=%s: %s", acc.uid[-6:], type(exc).__name__)
        return ""
    return parse_passport_nickname(data)


def refresh_nickname(acc: Account, *, timeout: float = NICKNAME_TIMEOUT_S) -> tuple[Account | None, str]:
    """拉一次昵称并写回（best-effort）；返回 ``(最新账号, 状态)``。

    状态：``ok``（拿到昵称并写入/已是该值）、``failed``（网络错误/业务错误码/
    上游没给昵称）。失败不覆盖旧昵称，也不动用户别名。
    """
    _NICKNAME_ATTEMPTED[acc.uid] = time.time()
    nickname = fetch_account_nickname(acc, timeout=timeout)
    if not nickname:
        return load_account(acc.uid), "failed"
    updated = set_nickname(acc.uid, nickname)
    if updated is None:
        return None, "failed"
    return updated, "ok"


def refresh_all_nicknames(*, include_disabled: bool = False, timeout: float = NICKNAME_TIMEOUT_S) -> dict[str, Any]:
    """并发拉取账号池里所有账号的昵称（默认跳过已失效/已过期）。

    返回 ``{updated: [uid...], failed: [{id, reason}...], accounts: pool_summary()}``；
    单个账号失败不影响其他账号，也不覆盖已有昵称/用户别名。
    """
    from concurrent.futures import ThreadPoolExecutor

    accounts = list_accounts()
    targets = [
        a for a in accounts
        if include_disabled or (not a.disabled and not a.expired)
    ]
    updated: list[str] = []
    failed: list[dict[str, str]] = []
    if targets:
        def _one(acc: Account) -> tuple[str, str]:
            _acc, status = refresh_nickname(acc, timeout=timeout)
            return acc.uid, status

        with ThreadPoolExecutor(max_workers=min(8, len(targets))) as pool:
            for uid, status in pool.map(_one, targets):
                if status == "ok":
                    updated.append(uid)
                else:
                    failed.append({"id": uid, "reason": status})
    return {
        "ok": True,
        "updated": updated,
        "failed": failed,
        "accounts": pool_summary(),
    }


def maybe_fill_nickname_bg(acc: Account) -> bool:
    """账号没有昵称且距上次尝试超过 :data:`NICKNAME_RETRY_S` 时，后台补拉一次。

    供 ``mark_ok`` 这类热路径用：非阻塞、进程退出即丢；返回是否真的开了线程。
    失败保持原状（不改 nickname）。
    """
    uid = acc.uid if isinstance(acc, Account) else str(acc or "")
    if not uid:
        return False
    existing = load_account(uid)
    if existing is None or existing.nickname:
        return False
    now = time.time()
    last = _NICKNAME_ATTEMPTED.get(uid, 0.0)
    if now - last < NICKNAME_RETRY_S:
        return False
    _NICKNAME_ATTEMPTED[uid] = now
    if existing.disabled or existing.expired:
        return False

    def _run() -> None:
        try:
            refresh_nickname(existing)
        except Exception:  # noqa: BLE001
            log.debug("doubaowork background nickname fill failed", exc_info=True)

    import threading

    threading.Thread(target=_run, name=f"dbw-nick-{uid[-4:]}", daemon=True).start()
    return True


def _fill_nicknames_best_effort(
    accounts: list[Account],
    *,
    timeout: float = NICKNAME_TIMEOUT_S,
    only_missing: bool = False,
) -> int:
    """导入后 best-effort 并发补昵称（返回拿到昵称的账号数）。

    单个账号失败/超时直接放弃，不影响导入结果；不覆盖已有 nickname，不动 alias。
    ``only_missing=True`` 时只拉 ``nickname`` 为空的账号（导入路径用：
    已有昵称的旧账号不重复打接口）。
    """
    from concurrent.futures import ThreadPoolExecutor

    targets = [a for a in accounts if a is not None and not a.disabled and not a.expired]
    if only_missing:
        targets = [a for a in targets if not a.nickname]
    if not targets:
        return 0

    def _one(acc: Account) -> bool:
        try:
            _acc, status = refresh_nickname(acc, timeout=timeout)
            return status == "ok"
        except Exception:  # noqa: BLE001
            return False

    filled = 0
    with ThreadPoolExecutor(max_workers=min(8, len(targets))) as pool:
        for ok in pool.map(_one, targets):
            if ok:
                filled += 1
    return filled


def accounts_status() -> dict[str, Any]:
    """给 ``core/account_names``（日志显示名）用的账号状态契约。

    与其它通道的 ``accounts_status()`` 同形：``{enabled, accounts: [{id, alias,
    nickname, name, index, ...}]}``，纯本地读，不触网、不含 cookie。
    """
    items: list[dict[str, Any]] = []
    for i, acc in enumerate(list_accounts(), 1):
        items.append({
            "id": acc.uid,
            "index": i,
            "alias": acc.alias or "",
            "nickname": acc.nickname or "",
            "name": acc.display_name,
            "disabled": acc.disabled,
            "disabled_reason": acc.disabled_reason,
        })
    return {"enabled": bool(items), "accounts": items}


def is_manually_disabled(uid: str) -> bool:
    """该账号是否被管理页「临时下线」（全局 ``settings.disabled_accounts``）。

    键口径 ``doubaowork:<uid>``（与 ``core.load_balance.is_account_disabled`` 一致）。
    读运行态 ``proxy_state``；未初始化/测试直连时返回 False（行为与历史一致）。
    """
    if not uid:
        return False
    try:
        from ..core import state as _state

        st = getattr(_state, "proxy_state", None)
        disabled = getattr(st, "disabled_accounts", None) if st is not None else None
    except Exception:  # noqa: BLE001
        return False
    if not disabled:
        return False
    return f"doubaowork:{uid}" in disabled


def usable_accounts(now: float | None = None) -> list[Account]:
    """当前可用的账号（未失效、未过期、不在冷却期）。"""
    now = time.time() if now is None else now
    out: list[Account] = []
    for acc in list_accounts():
        if acc.disabled or acc.expired:
            continue
        if acc.cooldown_until and acc.cooldown_until > now:
            continue
        out.append(acc)
    return out


def pick_account(exclude: set[str] | None = None, now: float | None = None) -> Account | None:
    """挑一个可用账号（按导入顺序；跳过 ``exclude`` 里的 uid）。"""
    exclude = exclude or set()
    for acc in usable_accounts(now):
        if acc.uid not in exclude:
            return acc
    return None


# ---------------------------------------------------------------------------
# 导入
# ---------------------------------------------------------------------------


def _derive_device_id(seed: str) -> str:
    """从 uid/sid 稳定派生 16 位数字 device_id（同账号每次导入结果一致）。"""
    import hashlib

    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    digits = "".join(ch for ch in digest if ch.isdigit())
    if len(digits) < 16:
        digits = (digits + "0123456789012345")[:16]
    return digits[:16]


def parse_multi_sids(raw_value: str) -> list[tuple[str, str]]:
    """解析 ``x-tt-multi-sids`` → ``[(uid, sessionid)]``（保持出现顺序去重）。"""
    decoded = raw_value or ""
    try:
        decoded = urllib.parse.unquote(decoded)
    except Exception:  # noqa: BLE001
        pass
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for part in decoded.split("|"):
        part = part.strip()
        if not part or ":" not in part:
            continue
        uid, sid = part.split(":", 1)
        uid, sid = uid.strip(), sid.strip()
        if not uid or not sid or uid in seen:
            continue
        seen.add(uid)
        out.append((uid, sid))
    return out


def discover_local_state() -> dict[str, Any]:
    """读本机豆包桌面端 Local State → ``{multi_sids, device_id, web_id, ...}``。"""
    result: dict[str, Any] = {"multi_sids": [], "device_id": "", "web_id": "", "state": None}

    def _harvest(text: str) -> tuple[list[tuple[str, str]], dict[str, Any]]:
        """从一段 Local State 文本里挖 ``x-tt-multi-sids`` 与 device 信息。

        两种形态都要认：
        - 旧/开源形态：``{"x-tt-multi-sids":"uid:sid|..."}``（本地存储 JSON 字符串）；
        - 2026-12 实测 App 形态：``x-tt-multi-sids\\":\\"uid%3Asid|...``（整段
          Local State 里嵌着转义引号的扁平串），以及 ``saman.local_storage_app_for_web``。
        """
        found: list[tuple[str, str]] = []
        # 三种转义层级都试：raw JSON 里的 ``"x-tt-multi-sids": "..."``、
        # 单层转义 ``\"x-tt-multi-sids\": \"...\"``、以及整段 Local State 被
        # json.dumps 后的多层转义（实测 ``x-tt-multi-sids\\":\\"...``）。
        for pat in (
            r'"x-tt-multi-sids"\s*:\s*"([^"]+)"',
            r'\\?"x-tt-multi-sids\\?"\s*:\s*\\?"([^"\\]+)',
            r'x-tt-multi-sids[^"]*"\s*:\s*\*"([^"\\]+)',
        ):
            m = re.search(pat, text)
            if m:
                found = parse_multi_sids(m.group(1))
                if found:
                    break
        if not found:
            # 兜底：从扁平文本里直接找 ``uid%3Asid`` 形态的片段
            for token in re.findall(r"x-tt-multi-sids[^A-Za-z0-9%]*([0-9A-Za-z%|:._-]+)", text):
                found = parse_multi_sids(token)
                if found:
                    break
        dev: dict[str, Any] = {}
        try:
            state = json.loads(text)
        except ValueError:
            state = None
        if isinstance(state, dict):
            aha = state.get("aha") if isinstance(state.get("aha"), dict) else {}
            device = aha.get("device") if isinstance(aha.get("device"), dict) else {}
            if device.get("device_id"):
                dev = {"device_id": str(device["device_id"]),
                       "install_id": str(device.get("install_id") or "")}
        return found, dev

    for path in _LOCAL_STATE_CANDIDATES:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        multi, dev = _harvest(text)
        for uid, sid in multi:
            if all(uid != u for u, _ in result["multi_sids"]):
                result["multi_sids"].append((uid, sid))
        if dev and not result["device_id"]:
            result["device_id"] = dev["device_id"]
            result["install_id"] = dev.get("install_id", "")
            result["state"] = str(path)
        if not result["device_id"]:
            result["state"] = result["state"] or str(path)
    return result


def _sessionid_ss_from_cookies(cdp_cookies: list[dict[str, Any]]) -> str:
    """CDP 导出里任意一个 ``sessionid_ss``（同设备多账号默认同值）。"""
    for c in cdp_cookies or []:
        if isinstance(c, dict) and c.get("name") == "sessionid_ss" and isinstance(c.get("value"), str) and c["value"]:
            return c["value"]
    return ""


def _shared_device_cookies(cdp_cookies: list[dict[str, Any]]) -> dict[str, str]:
    """CDP 导出的设备/风控类 cookie（按名字共享给所有账号）。"""
    out: dict[str, str] = {}
    for c in cdp_cookies or []:
        if not isinstance(c, dict):
            continue
        name = c.get("name")
        value = c.get("value")
        if name in _DEVICE_COOKIE_NAMES and isinstance(value, str) and value:
            out[str(name)] = value
    return out


def _match_cdp_cookies(
    cdp_cookies: list[dict[str, Any]], multi_sids: list[tuple[str, str]]
) -> dict[str, dict[str, Any]]:
    """把 CDP 导出的 Cookie 按账号匹配（按 sessionid 值精确匹配 uid）。"""
    sid_to_uid = {sid: uid for uid, sid in multi_sids}
    matched: dict[str, dict[str, Any]] = {}
    for c in cdp_cookies or []:
        if not isinstance(c, dict):
            continue
        name = c.get("name")
        value = c.get("value")
        if name == "sessionid" and value in sid_to_uid:
            uid = sid_to_uid[value]
            bucket = matched.setdefault(uid, {"sessionid": value, "cookies": {}, "expires": {}})
            bucket["cookies"][name] = value
            if c.get("expires"):
                bucket["expires"][name] = float(c["expires"])
    for c in cdp_cookies or []:
        if not isinstance(c, dict):
            continue
        name = c.get("name")
        if name not in _DEVICE_COOKIE_NAMES:
            continue
        value = c.get("value")
        if not value:
            continue
        # 设备 cookie 共享给所有账号（都在 .doubao.com / .bytedance.com 下）
        for uid, bucket in matched.items():
            bucket["cookies"][name] = value
            if c.get("expires"):
                bucket["expires"].setdefault(name, float(c["expires"]))
    return matched


def import_from_local_state(
    *,
    cdp_cookies: list[dict[str, Any]] | None = None,
    source: str = "local-state",
    overwrite: bool = False,
) -> dict[str, Any]:
    """从本机豆包桌面端 Local State 批量导入所有账号。

    ``cdp_cookies`` 可选：若调用方拿到了 CDP 导出的完整 Cookie（含设备类 cookie），
    就按 sessionid 匹配回填设备 cookie（``ttwid`` 等）；不传也能导入（只有
    sessionid/sessionid_ss）。
    """
    discovered = discover_local_state()
    multi = discovered.get("multi_sids") or []
    if not multi:
        return {"imported": 0, "updated": 0, "accounts": [], "error": "未在豆包桌面端找到已登录账号"}
    matched = _match_cdp_cookies(cdp_cookies, multi) if cdp_cookies else {}
    shared_session_ss = _sessionid_ss_from_cookies(cdp_cookies or [])
    now = time.time()
    imported = 0
    updated = 0
    skipped = 0
    uids: list[str] = []
    # 设备类 cookie（ttwid/odin_tt/...）在多账号之间共享（都在 .doubao.com 下）；
    # 仅当 CDP 导出里带了它们时才补全到所有账号。
    device_shared = _shared_device_cookies(cdp_cookies or [])
    for uid, sid in multi:
        existing = load_account(uid)
        bucket = matched.get(uid) or {}
        cookies = dict(bucket.get("cookies") or {})
        expires = dict(bucket.get("expires") or {})
        if "sessionid_ss" not in cookies and shared_session_ss:
            # CDP 只给了一份 sessionid_ss（当前激活账号在同设备上的）；多账号
            # 实测 sessionid_ss 与 sessionid 同值，缺省时按同值配对。
            cookies["sessionid_ss"] = shared_session_ss
        extra = {k: v for k, v in cookies.items() if k not in ("sessionid", "sessionid_ss")}
        extra.update(device_shared)
        expires_at = float(expires.get("sessionid") or 0) or (now + SESSION_TTL_S)
        if existing is not None:
            # 已有账号：保留 disabled/cooldown 标记，只更新 cookie/有效期
            existing.sessionid = sid
            existing.sessionid_ss = cookies.get("sessionid_ss") or sid
            if extra:
                existing.extra.update(extra)
            if expires_at:
                existing.expires_at = expires_at
            existing.device_id = existing.device_id or _derive_device_id(uid)
            save_account(existing)
            updated += 1
        else:
            acc = Account(
                uid=uid,
                sessionid=sid,
                sessionid_ss=cookies.get("sessionid_ss") or sid,
                device_id=_derive_device_id(uid),
                expires_at=expires_at,
                imported_at=now,
                source=source,
                extra=extra,
            )
            save_account(acc)
            imported += 1
        uids.append(uid)
    # 导入/更新完成后 best-effort 并发补拉昵称（失败/超时不影响导入结果）。
    saved = [a for a in (load_account(u) for u in uids) if a is not None]
    filled = _fill_nicknames_best_effort(saved, only_missing=True)
    return {
        "imported": imported,
        "updated": updated,
        "skipped": skipped,
        "accounts": [uid[-6:] for uid in uids],
        "device_state": discovered.get("state") or "",
        "nicknames": filled,
    }


_COOKIE_PAIR_RE = re.compile(r"\s*([^=;\s]+)=([^;]*)")


def parse_cookie_header(header: str) -> dict[str, str]:
    """解析 ``a=b; c=d`` Cookie 串 → dict。"""
    out: dict[str, str] = {}
    for m in _COOKIE_PAIR_RE.finditer(header or ""):
        out[m.group(1).strip()] = m.group(2).strip()
    return out


def derive_uid_from_cookie(cookies: dict[str, str]) -> str:
    """从 Cookie 串里推断 uid（优先 ``uid_tt``/``__tea__ug__uid``，否则用 sid 派生）。"""
    for name in ("uid_tt", "uid_tt_ss"):
        if cookies.get(name):
            return cookies[name]
    if cookies.get("__tea__ug__uid"):
        return cookies["__tea__ug__uid"]
    sid = cookies.get("sessionid") or ""
    if sid:
        return "sid-" + sid[:12]
    return ""


def import_from_cookie_header(header: str, *, uid: str = "", source: str = "manual") -> dict[str, Any]:
    """手工导入一条 Cookie 串（``sessionid=...; ttwid=...``）为一个账号。"""
    cookies = parse_cookie_header(header)
    sid = cookies.get("sessionid") or cookies.get("sessionid_ss") or ""
    if not sid:
        return {"ok": False, "error": "Cookie 串里没有 sessionid"}
    resolved_uid = uid.strip() or derive_uid_from_cookie(cookies)
    if not resolved_uid:
        return {"ok": False, "error": "无法确定账号 uid（请显式传 uid）"}
    now = time.time()
    existing = load_account(resolved_uid)
    extra = {k: v for k, v in cookies.items() if k not in ("sessionid", "sessionid_ss")}
    updated_flag = False
    if existing is not None:
        existing.sessionid = sid
        existing.sessionid_ss = cookies.get("sessionid_ss") or sid
        existing.extra.update(extra)
        existing.expires_at = now + SESSION_TTL_S
        existing.disabled = False
        existing.disabled_reason = ""
        existing.cooldown_until = 0.0
        save_account(existing)
        updated_flag = True
        saved_acc = existing
    else:
        acc = Account(
            uid=resolved_uid,
            sessionid=sid,
            sessionid_ss=cookies.get("sessionid_ss") or sid,
            device_id=_derive_device_id(resolved_uid),
            expires_at=now + SESSION_TTL_S,
            imported_at=now,
            source=source,
            extra=extra,
        )
        save_account(acc)
        saved_acc = acc
    # best-effort 补昵称（网络失败/超时 10s 内放弃，不影响导入成功返回）。
    try:
        _fill_nicknames_best_effort([saved_acc], only_missing=True)
    except Exception:  # noqa: BLE001
        pass
    latest = load_account(resolved_uid) or saved_acc
    return {
        "ok": True,
        "uid": resolved_uid,
        "updated": updated_flag,
        "nickname": latest.nickname or "",
    }


def pool_summary() -> dict[str, Any]:
    """账号池摘要（健康卡片用，不含 cookie）。"""
    accounts = list_accounts()
    usable = usable_accounts()
    soon = [a for a in usable if a.days_left is not None and a.days_left < 7]
    return {
        "accounts": len(accounts),
        "usable": len(usable),
        "expiring_soon": len(soon),
        "items": [a.public_view() for a in accounts],
    }

# ---------------------------------------------------------------------------
# 命令行（首次导入 / 刷新凭据）
# ---------------------------------------------------------------------------


def _cdp_export_cookies(port: int = 9223, timeout: float = 8.0) -> list[dict[str, Any]]:
    """从运行中的豆包桌面端 CDP 一次性导出完整 Cookie（仅导入时可选使用）。

    这是唯一读 CDP 的地方；聊天推理请求全程纯 HTTP，不依赖 CDP 在线。
    失败返回 ``[]``（不影响会话-only 导入）。
    """
    import base64
    import os as _os
    import socket
    import struct
    import urllib.request

    try:
        targets = json.load(urllib.request.urlopen(
            f"http://127.0.0.1:{port}/json/list", timeout=3
        ))
    except Exception:  # noqa: BLE001
        return []
    page = next(
        (t for t in targets if "doubaowork-chat/chat" in (t.get("url") or "")
         or "doubao.com" in (t.get("url") or "")),
        None,
    )
    if not page or not page.get("webSocketDebuggerUrl"):
        return []
    ws_url = page["webSocketDebuggerUrl"]
    path = ws_url.split(f":{port}", 1)[1]
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        key = base64.b64encode(_os.urandom(16)).decode()
        sock.sendall(
            (f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
             f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode()
        )
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                return []
            buf += chunk

        def _send(text: str) -> None:
            data = text.encode()
            header = bytearray([0x81])
            mask = _os.urandom(4)
            if len(data) < 126:
                header.append(0x80 | len(data))
            elif len(data) < 65536:
                header.append(0x80 | 126)
                header += struct.pack(">H", len(data))
            else:
                header.append(0x80 | 127)
                header += struct.pack(">Q", len(data))
            header += mask
            sock.sendall(bytes(header) + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

        def _recv_exact(n: int) -> bytes:
            out = b""
            while len(out) < n:
                chunk = sock.recv(n - len(out))
                if not chunk:
                    raise EOFError
                out += chunk
            return out

        def _recv_text() -> str:
            while True:
                head = _recv_exact(2)
                opcode = head[0] & 0x0F
                length = head[1] & 0x7F
                if length == 126:
                    length = struct.unpack(">H", _recv_exact(2))[0]
                elif length == 127:
                    length = struct.unpack(">Q", _recv_exact(8))[0]
                payload = _recv_exact(length)
                if opcode == 0x8:
                    raise EOFError
                if opcode == 0x9:
                    continue
                if opcode in (0x1, 0x2):
                    return payload.decode("utf-8", "replace")

        _send(json.dumps({"id": 1, "method": "Network.getAllCookies"}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            msg = json.loads(_recv_text())
            if msg.get("id") == 1:
                cookies = (msg.get("result") or {}).get("cookies")
                return cookies if isinstance(cookies, list) else []
    except Exception:  # noqa: BLE001
        return []
    finally:
        try:
            sock.close()  # type: ignore[possibly-undefined]
        except Exception:  # noqa: BLE001
            pass
    return []


def main(argv: list[str] | None = None) -> int:
    """命令行：``--import-local-state`` / ``--import-cookie`` / ``--status``。"""
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m buddy_proxy.doubaowork.credentials",
        description="豆包工作（doubaowork）纯 HTTP 渠道凭据管理",
    )
    parser.add_argument("--import-local-state", action="store_true",
                        help="从本机豆包桌面端 Local State 批量导入所有已登录账号")
    parser.add_argument("--import-cookie", metavar="COOKIE",
                        help="手工导入一条 Cookie 串（如 'sessionid=...; ttwid=...'）")
    parser.add_argument("--uid", default="", help="配合 --import-cookie 指定账号 uid")
    parser.add_argument("--no-cdp", action="store_true",
                        help="导入时不尝试从 CDP 补全设备 cookie")
    parser.add_argument("--status", action="store_true", help="查看账号池状态")
    args = parser.parse_args(argv)

    if args.import_local_state:
        cdp = [] if args.no_cdp else _cdp_export_cookies()
        result = import_from_local_state(cdp_cookies=cdp or None)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("imported", 0) + result.get("updated", 0) else 1
    if args.import_cookie:
        result = import_from_cookie_header(args.import_cookie, uid=args.uid)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1
    summary = pool_summary()
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
