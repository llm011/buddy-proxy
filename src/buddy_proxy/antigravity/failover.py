"""antigravity 多账号 failover：稳定主备 + 内存冷却。

核心冷却状态机收敛到 :class:`buddy_proxy.core.account_failover.CooldownTracker`
（kimi/qoder/trae 共用）。antigravity 特有 ``blacklist`` 档（Google 风控拉黑
403「Verify your account」，6h）通过 ``extra_kinds`` 注入；本模块保留自己的
:func:`accounts_status`（字段口径）与拉黑指纹 :func:`is_blacklist_signal`。

选号策略与 trae PAT 同思路：永远从优先级最高的可用账号开始（登录顺序即
优先级），坏账号靠冷却被临时摘出候选——看起来像轮询，实质是主备降级。

冷却状态**只放内存**：只有 60s / 5min / 6h 级，进程重启清零的代价只是每账号
重探一次（本来也要探），换来零状态文件管理。全账号都冷却时
:func:`available_accounts` 为空，转发直接 429——通道级快速失败。

拉黑识别（2026-10-03）：403 文案「Verify your account to continue.」是
Google 风控把账号挡在 antigravity 外（能登录、凭据有效，但上游一律拒）。
这不上额度冷却的 60s 档——那只会每分钟白打一次上游；直接 6h 冷却 +
``blacklist`` 类别，面板副标题标注「疑似拉黑」引导删除（管理页可删账号）。
"""

from __future__ import annotations

import email.utils
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any

from ..core.account_failover import (
    CooldownTracker,
    _atomic_write_json,
    diagnose_available,
)
from .credentials import (
    AccountRef,
    _expiry_dt,
    ag_state_dir,
    list_accounts,
    load_account_cred,
)

log = logging.getLogger(__name__)

#: 模块级冷却状态机（含 antigravity 特有的 blacklist 档）。
_tracker = CooldownTracker(extra_kinds={"blacklist": 6 * 3600.0})

#: 活引用 tracker 内部 dict（同 ``_tracker._cooldowns``）：测试直接
#: ``failover._cooldowns.clear()`` / 赋值造过期条目，薄壳化后保留入口。
_cooldowns = _tracker._cooldowns

#: 兼容导出（原模块常量，外部可能引用）。
_ACCOUNT_COOLDOWN_S = 60.0
_QUOTA_COOLDOWN_S = 300.0
_BLACKLIST_COOLDOWN_S = 6 * 3600.0
_CIRCUIT_BREAKER_S = 6 * 3600.0
_RETRY_AFTER_MIN_S = 1.0
_RETRY_AFTER_MAX_S = 7 * 86400.0

#: 上游 403 高危终态 reason（来自 ``error.details[].reason``）。
_TERMINAL_403_REASONS = frozenset({
    "TOS_VIOLATION",
    "VALIDATION_REQUIRED",
    "ACCOUNT_SUSPENDED",
    "ACCOUNT_DISABLED",
    "SERVICE_DISABLED",
})

#: 上游 403 文案的拉黑/停用指纹（不区分大小写匹配）。
_BLACKLIST_MSG = "verify your account"
_TERMINAL_403_MSG_RULES: tuple[tuple[str, str], ...] = (
    ("verify your account", "VALIDATION_REQUIRED"),
    ("violation of terms", "TOS_VIOLATION"),
    ("terms of service violation", "TOS_VIOLATION"),
    ("tos violation", "TOS_VIOLATION"),
    ("account has been suspended", "ACCOUNT_SUSPENDED"),
    ("account suspended", "ACCOUNT_SUSPENDED"),
    ("account has been disabled", "ACCOUNT_DISABLED"),
    ("service has been disabled", "SERVICE_DISABLED"),
)

#: 上游 429 明确配额耗尽的 ``error.details[].reason``。
_QUOTA_429_REASONS = frozenset({
    "QUOTA_EXHAUSTED",
    "RATE_LIMIT_EXCEEDED",
    "USER_RATE_LIMIT_EXCEEDED",
    "MODEL_CAPACITY_EXHAUSTED",
})

#: 持久化状态文件版本（读不懂就忽略，不按旧形状乱恢复）。
_PERSIST_VERSION = 1
_state_lock = threading.Lock()

#: 上游 429 文本里的重置倒计时（如 "Resets in 4h29m15s." / "reset after 12m30s"）。
_RESET_DELAY_RE = re.compile(
    r"(?:resets?|reset)\s+(?:in|after)\s+"
    r"((?:\d+\s*d)?\s*(?:\d+\s*h)?\s*(?:\d+\s*m)?\s*(?:\d+\s*s)?)",
    re.IGNORECASE,
)
_UNIT_PART_RE = re.compile(r"(\d+)\s*([dhms])", re.IGNORECASE)
_UNIT_SECONDS = {"d": 86400.0, "h": 3600.0, "m": 60.0, "s": 1.0}


def parse_reset_delay_after(message: str) -> str | None:
    """从上游 429 错误文案里提取重置秒数（供没有 Retry-After 头时作冷却时长）。

    线上 2026-11-19 ``claude-sonnet-5-5-high`` 实测返回
    ``Individual quota reached... Resets in 4h29m15s.`` 且不带 Retry-After 头；
    只按默认 5min 冷却会导致每 5 分钟白撞一次已耗尽账号。
    """
    m = _RESET_DELAY_RE.search(message or "")
    if not m:
        return None
    total = 0.0
    for num_s, unit in _UNIT_PART_RE.findall(m.group(1)):
        total += int(num_s) * _UNIT_SECONDS[unit.lower()]
    if total <= 0:
        return None
    capped = min(max(total, _RETRY_AFTER_MIN_S), _RETRY_AFTER_MAX_S)
    return str(int(round(capped)))

#: 「账号 + 模型」复合冷却键的分隔符（同 codebuddy 的先例；账号 id 不含 \x00）。
_MODEL_KEY_SEP = "\x00"


def _model_key(account_id: str, model: str) -> str:
    return f"{account_id}{_MODEL_KEY_SEP}{model}"


def _disabled_path() -> Path:
    return ag_state_dir() / "disabled_accounts.json"


def _circuit_path() -> Path:
    return ag_state_dir() / "circuit_breaker.json"


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _load_disabled_unlocked() -> dict[str, dict[str, Any]]:
    data = _read_json(_disabled_path())
    if data.get("version") != _PERSIST_VERSION:
        return {}
    raw = data.get("accounts")
    if not isinstance(raw, dict):
        return {}
    return {
        str(k): dict(v)
        for k, v in raw.items()
        if isinstance(k, str) and isinstance(v, dict)
    }


def _save_disabled_unlocked(entries: dict[str, dict[str, Any]]) -> None:
    path = _disabled_path()
    if not entries and not path.exists():
        return
    try:
        _atomic_write_json(path, {"version": _PERSIST_VERSION, "accounts": entries})
    except Exception as exc:  # noqa: BLE001 - 落盘失败不能阻塞停用流程
        log.warning("antigravity 停用名单落盘失败 %s: %s", path, exc)


def mark_disabled(
    account_id: str,
    *,
    reason: str,
    message: str = "",
    appeal_url: str = "",
) -> dict[str, Any]:
    """持久化终态停用账号（进程重启后仍保持停用，不会 6h 后自动复活）。"""
    entry: dict[str, Any] = {
        "reason": str(reason or "DISABLED"),
        "message": str(message or "")[:500],
        "appeal_url": str(appeal_url or "").strip(),
        "disabled_at": round(time.time(), 3),
    }
    with _state_lock:
        entries = _load_disabled_unlocked()
        entries[account_id] = entry
        _save_disabled_unlocked(entries)
    log.error(
        "antigravity_account_disabled: account=%s reason=%s appeal_url=%s",
        account_id, entry["reason"], entry["appeal_url"] or "-",
    )
    return entry


def disabled_info(account_id: str) -> dict[str, Any] | None:
    """读取账号的持久化停用记录；未停用（或 AUTH_REVOKED 后已重登）返回 None。"""
    with _state_lock:
        entries = _load_disabled_unlocked()
        entry = entries.get(account_id)
    if not entry:
        return None
    if entry.get("reason") == "AUTH_REVOKED":
        cred = load_account_cred(account_id) or {}
        saved_at = float(cred.get("saved_at") or 0.0)
        if saved_at > float(entry.get("disabled_at") or 0.0):
            # 用户重新执行了 buddy login antigravity 更新凭据，自动解除。
            enable_account(account_id)
            return None
    return dict(entry)


def is_disabled(account_id: str) -> bool:
    return disabled_info(account_id) is not None


def enable_account(account_id: str) -> bool:
    """手动解除账号的持久化停用标记（删号或人工恢复后调用）。"""
    with _state_lock:
        entries = _load_disabled_unlocked()
        if account_id not in entries:
            return False
        entries.pop(account_id, None)
        _save_disabled_unlocked(entries)
    return True


def trip_circuit(
    *,
    reason: str,
    account_id: str = "",
    appeal_url: str = "",
    ttl_s: float = _CIRCUIT_BREAKER_S,
) -> dict[str, Any]:
    """触发 Antigravity 通道级保护性熔断，避免单号风控导致整池连坐。"""
    now = time.time()
    state = {
        "open": True,
        "reason": str(reason or "RISK_CONTROL"),
        "account_id": str(account_id or ""),
        "appeal_url": str(appeal_url or "").strip(),
        "tripped_at": round(now, 3),
        "until": round(now + max(1.0, float(ttl_s)), 3),
    }
    with _state_lock:
        try:
            _atomic_write_json(_circuit_path(), {"version": _PERSIST_VERSION, **state})
        except Exception as exc:  # noqa: BLE001
            log.warning("antigravity 熔断状态落盘失败: %s", exc)
    log.error(
        "antigravity_circuit_opened: account=%s reason=%s ttl_s=%d appeal_url=%s",
        state["account_id"] or "-", state["reason"], int(ttl_s),
        state["appeal_url"] or "-",
    )
    return state


def circuit_status() -> dict[str, Any] | None:
    """返回当前生效的池级熔断状态；未熔断或已过期返回 None。"""
    with _state_lock:
        data = _read_json(_circuit_path())
    if data.get("version") != _PERSIST_VERSION or not data.get("open"):
        return None
    until = float(data.get("until") or 0.0)
    left = until - time.time()
    if left <= 0:
        return None
    return {
        "open": True,
        "reason": str(data.get("reason") or ""),
        "account_id": str(data.get("account_id") or ""),
        "appeal_url": str(data.get("appeal_url") or ""),
        "tripped_at": float(data.get("tripped_at") or 0.0),
        "until": until,
        "seconds_left": left,
    }


def is_circuit_open() -> bool:
    return circuit_status() is not None


def reset_circuit() -> None:
    """手动解除通道级熔断；绝不会复活已持久化停用的账号。"""
    path = _circuit_path()
    with _state_lock:
        if path.exists():
            try:
                _atomic_write_json(path, {"version": _PERSIST_VERSION, "open": False})
            except Exception as exc:  # noqa: BLE001
                log.warning("antigravity 熔断重置落盘失败: %s", exc)
    log.info("antigravity_circuit_reset: 已解除池级保护暂停（已停用账号保持停用）")


def _extract_appeal_url(details: list[dict[str, Any]] | None) -> str:
    for item in details or ():
        if not isinstance(item, dict):
            continue
        meta = item.get("metadata")
        if not isinstance(meta, dict):
            continue
        for key in ("appeal_url", "validation_url", "url"):
            val = str(meta.get(key) or "").strip()
            if val.startswith(("https://", "http://")):
                return val
    return ""


def classify_403(
    message: str,
    details: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """识别上游 403 是否命中高危终态风控/停用信号。

    命中返回 ``{"reason", "appeal_url", "kind": "blacklist", "terminal": True}``；
    普通 403（如 PERMISSION_DENIED）返回 ``None``。
    """
    appeal_url = _extract_appeal_url(details)
    for item in details or ():
        if not isinstance(item, dict):
            continue
        reason = str(item.get("reason") or "").strip().upper()
        if reason in _TERMINAL_403_REASONS:
            return {
                "reason": reason,
                "appeal_url": appeal_url,
                "kind": "blacklist",
                "terminal": True,
            }
    low = (message or "").lower()
    for needle, reason in _TERMINAL_403_MSG_RULES:
        if needle in low:
            return {
                "reason": reason,
                "appeal_url": appeal_url,
                "kind": "blacklist",
                "terminal": True,
            }
    return None


def is_blacklist_signal(
    code: int,
    message: str,
    details: list[dict[str, Any]] | None = None,
) -> bool:
    """403 + 终态风控/停用信号 = Google 风控拉黑/停用该账号。"""
    return code == 403 and classify_403(message, details) is not None


def _has_valid_retry_after(retry_after: str | None) -> bool:
    raw = str(retry_after or "").strip()
    if not raw:
        return False
    try:
        return float(raw) > 0
    except ValueError:
        try:
            parsed = email.utils.parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            return False
        return parsed is not None


def is_quota_429(
    message: str,
    details: list[dict[str, Any]] | None = None,
    retry_after: str | None = None,
) -> bool:
    """判断 429 是否为明确配额/限流耗尽（而非潜在风控软拒的裸 429）。"""
    if _has_valid_retry_after(retry_after):
        return True
    for item in details or ():
        if not isinstance(item, dict):
            continue
        if item.get("quotaMetric") or item.get("quotaId") or item.get("quotaValue"):
            return True
        reason = str(item.get("reason") or "").strip().upper()
        if reason in _QUOTA_429_REASONS:
            return True
    if parse_reset_delay_after(message):
        return True
    return False


def mark_cooldown(account_id: str, *, retry_after: str | None = None,
                  quota: bool = False, blacklist: bool = False,
                  reason: str = "") -> float:
    """把账号冷却一段时间。``retry_after``（Retry-After 头）优先于默认时长。

    返回实际冷却秒数。三档：``blacklist``（Google 风控拉黑，6h）>
    ``quota``（429 额度，默认 5min）> 其余账号级问题（403/401，60s）。
    Retry-After 只覆盖后两档——拉黑是风控决定，头部给不出恢复时间。
    """
    kind = "blacklist" if blacklist else ("quota" if quota else "account")
    # Retry-After 只覆盖非拉黑档（拉黑是风控决定，头部给不出恢复时间）。
    return _tracker.mark(account_id, retry_after=None if blacklist else retry_after,
                         kind=kind, reason=reason, log=log)


def mark_model_cooldown(account_id: str, model: str, *,
                        retry_after: str | None = None,
                        reason: str = "") -> float:
    """只冷却「该账号的这个模型」，账号本身仍可用于其它模型。

    2026-11-14 实测：``gemini-3.6-flash`` 已不在上游目录，请求会收到伪装的
    ``429 RESOURCE_EXHAUSTED``（quota 读数其实仍满额）。旧逻辑按账号级冷却
    5min，两个账号依次被标记后 ``available_accounts()`` 变空，连正常的
    ``gemini-3.8-flash`` 也 429——一个坏模型毒死整个通道。429 因此按
    (账号, 模型) 复合键冷却；403/拉黑/凭据问题仍是账号级（见 mark_cooldown）。
    """
    return _tracker.mark(_model_key(account_id, model), retry_after=retry_after,
                         kind="quota", reason=reason, log=log)


def model_cooldown_left(account_id: str, model: str) -> tuple[float, str]:
    """该账号的这个模型还剩多少冷却秒数（0, "" 表示没受限）。"""
    return _tracker.left(_model_key(account_id, model))


def clear_cooldown(account_id: str) -> None:
    """清掉该账号的冷却标记（删除账号后调用，防内存残留）。

    同时清掉以它开头的模型级键与持久化停用记录，否则删号后旧状态会残留。
    """
    _tracker.clear(account_id)
    prefix = f"{account_id}{_MODEL_KEY_SEP}"
    with _tracker._lock:  # noqa: SLF001 - 同模块内的状态清理
        for key in [k for k in _tracker._cooldowns if k.startswith(prefix)]:
            _tracker._cooldowns.pop(key, None)
    enable_account(account_id)
    from . import empty_health  # 延迟导入，避免模块初始化互相依赖

    empty_health.clear_account(account_id)


def cooldown_left(account_id: str) -> tuple[float, str]:
    """剩余冷却秒数与类别（0, "" 表示没在冷却）。"""
    return _tracker.left(account_id)


def available_accounts(model: str | None = None) -> list[AccountRef]:
    """当前可用的账号（按 failover 顺位）：剔除已停用与账号级冷却中的。

    ``model`` 给定时额外剔除「该模型正被 429 冷却」的账号。账号级冷却与
    模型级冷却是两套键，互不干扰：额度真耗尽的账号仍整体下线；模型名失效
    只影响这一个模型，其它模型照常可用。
    """
    accts = list_accounts()
    out = [a for a in accts
           if not is_disabled(a.id)
           and cooldown_left(a.id)[0] <= 0
           and (model is None or model_cooldown_left(a.id, model)[0] <= 0)]
    # 有账号被跳过时留一行诊断（见 core.account_failover.diagnose_available）：
    # 「本该用顺位第一、实际跳到了第三个号」这类现象，过去在日志里完全不可见。
    diagnose_available('antigravity', _tracker, accts, out, log=log)
    return out


def cooldown_report() -> str:
    """全部账号停用与冷却状态的一句话画像（通道耗尽报错用），如：

    「u@x.com 已停用(TOS_VIOLATION)、v@y.com 额度冷却剩 2.1min」
    """
    ids = [a.id for a in list_accounts()]
    parts: list[str] = []
    active_ids: list[str] = []
    for aid in ids:
        dinfo = disabled_info(aid)
        if dinfo:
            parts.append(f"{aid} 已停用({dinfo.get('reason') or 'DISABLED'})")
        else:
            active_ids.append(aid)
    cooling = _tracker.report(active_ids, labels={"blacklist": "疑似拉黑"})
    if cooling:
        parts.append(cooling)
    return "、".join(parts)


def model_cooldown_report(model: str) -> str:
    """某个模型在哪些账号上被 429 冷却（模型级键不进 cooldown_report）。

    ``CooldownTracker.report`` 只按纯账号 id 查，模型级复合键永远查不到——
    若所有账号都因同一个模型冷却，旧报错会写成「所有账号均在冷却中：」后面
    一片空白。这里补出「谁、因为哪个模型、还剩多久」。
    """
    parts = []
    for acct in list_accounts():
        left, _kind = model_cooldown_left(acct.id, model)
        if left > 0:
            parts.append(f"{acct.id} 的 {model} 额度冷却剩 {_tracker.fmt_left(left)}")
    return "、".join(parts)


def accounts_status() -> dict[str, Any]:
    """UI 账号状态面板数据（纯本地，不触网、不含秘密）。"""
    accounts = list_accounts()
    items: list[dict[str, Any]] = []
    for i, a in enumerate(accounts):
        cred = load_account_cred(a.id) or {}
        exp = _expiry_dt(cred)
        hours_left = round((exp.timestamp() - time.time()) / 3600, 1) if exp else None
        left, kind = cooldown_left(a.id)
        dinfo = disabled_info(a.id)
        item: dict[str, Any] = {
            "id": a.id,
            "email": a.alias or a.email or a.id,
            "alias": a.alias,
            "index": i + 1,
            "project_id": cred.get("project_id") or "",
            "token": "ok" if cred.get("refresh_token") else "missing",
            "hours_left": max(hours_left, 0.0) if hours_left is not None else None,
            "cooling": ([{"kind": kind, "minutes_left": round(left / 60, 1)}] if left > 0 else []),
        }
        if dinfo:
            item["disabled"] = True
            item["disabled_reason"] = dinfo.get("reason") or ""
            if dinfo.get("appeal_url"):
                item["appeal_url"] = dinfo["appeal_url"]
        items.append(item)
    return {"enabled": bool(items), "accounts": items}
