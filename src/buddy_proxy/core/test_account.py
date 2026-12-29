"""「模型测试」弹窗的指定账号与「实际用了哪个账号」上报。

管理页的 ``POST /ui/api/test`` 调 :func:`buddy_proxy.codebuddy_provider.forward.forward_chat`，
它本身不认识「这次只用某个账号」。本模块用 ContextVar 把这件事表达出来，
**不改**任何 provider 的源文件：

- :func:`pin_account`：由 ``ui_test`` 在发请求前套一层；之后 provider 在选号点
  调 :func:`filter_candidates` 把候选列表过滤成只剩指定的那个 id。
- :class:`AccountCapture`：进入时放一个可变 dict（与 ``core.metrics_protocol.ACCOUNT_META``
  同思路）；provider 的选号点调 :func:`note_account` 写入（一行调用），
  ``ui_test`` 调完用 :meth:`AccountCapture.account` 取「实际用到了谁」。

为什么不 monkeypatch ``_ordered_accounts`` / ``available_accounts``：那几处
形状各通道不同（实例方法 vs 模块函数）、还被线程池和 ContextVar 隔开，
补丁装了以后同进程其它请求也会看见。这里反过来——只在两处选号点各加
一行 :func:`filter_candidates` / :func:`note_account`（见 :data:`HOOK_POINTS`），
没接的通道指定账号时直接报 400，不装样子。

脱敏：账号 id 是本地 uid（不是 cookie/token），展示文本统一用「昵称 · 尾号」。
"""

from __future__ import annotations

import contextvars
from contextlib import contextmanager
from typing import Any, Iterable

#: 本次测试指定的账号 id；``None`` = 自动路由（保持原行为）。
_PINNED: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "test_pinned_account", default=None)

#: 本次测试实际用到的账号 holder（可变 dict，provider 选号后写入）。
_CAPTURE: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "test_account_capture", default=None)

#: 展示用尾号位数（与 doubaowork ``public_view`` 的 uid_tail 一致）。
TAIL_LEN = 6

#: 已经接上 :func:`filter_candidates` / :func:`note_account` 的通道。
#: 不在表里 = 不能指定账号（``/ui/api/test/accounts`` 对它们返回空列表）。
HOOK_POINTS = frozenset({
    "codebuddy", "codebuddyintl",   # codebuddy_provider.provider.forward
    "agy-safe",                      # agy_safe.provider._select_account
    "trae", "traeintl",              # trae.provider_forward
    "doubaowork",                    # doubaowork.provider._collect / _stream
})


def supports_account_pin(provider_id: str | None) -> bool:
    return str(provider_id or "") in HOOK_POINTS


def mask_account(account_id: str | None, *, name: str = "") -> str:
    """把一个账号标识收成展示文本：``昵称 · 尾号``（无昵称就是 ``尾号``）。

    只取尾 6 位，绝不整串回显。
    """
    aid = str(account_id or "").strip()
    if not aid:
        return ""
    tail = aid[-TAIL_LEN:] if len(aid) > TAIL_LEN else aid
    label = str(name or "").strip()
    return f"{label} · {tail}" if label else tail


def account_id_of(row: Any) -> str:
    """从候选账号对象/字典里取账号 id（各通道形状不同，鸭子类型）。"""
    if isinstance(row, dict):
        return str(row.get("id") or row.get("account_id") or row.get("uid") or "")
    for attr in ("id", "account_id", "uid"):
        value = getattr(row, attr, None)
        if value:
            return str(value)
    return ""


@contextmanager
def pin_account(account_id: str | None):
    """声明「本次测试只用这个账号」（只影响当前 context，并发互不干扰）。"""
    token = _PINNED.set(str(account_id or "").strip() or None)
    try:
        yield
    finally:
        _PINNED.reset(token)


def pinned_account() -> str | None:
    return _PINNED.get()


def filter_candidates(rows: Iterable[Any]) -> list[Any]:
    """provider 选号时调用：本 context 指定了账号就只留它，否则原样返回。

    返回空列表 = 指定的号不在候选里（冷却/失效/不是这个通道的号），调用方
    走已有的「没有可用账号」失败路径——**不会**悄悄回退到别的号。
    """
    items = list(rows)
    pinned = _PINNED.get()
    if not pinned:
        return items
    return [row for row in items if account_id_of(row) == pinned]


def note_account(account_id: str | None) -> None:
    """provider 选定账号后落一笔「实际用了这个号」（只影响当前 holder）。"""
    holder = _CAPTURE.get()
    if holder is None:
        return
    aid = str(account_id or "").strip()
    if aid:
        holder["account"] = aid


def captured_account() -> str:
    """当前 holder 里记下的实际账号（没有就是空串）。"""
    holder = _CAPTURE.get() or {}
    return str(holder.get("account") or "")


class AccountCapture:
    """收集「本次测试实际用了哪个账号」。

    没有 provider 写入时 :meth:`account` 返回空串——调用方据此标「自动」/未知，
    不猜、不编。
    """

    def __init__(self) -> None:
        self._meta: dict[str, Any] = {"account": ""}
        self._token: contextvars.Token[dict[str, Any] | None] | None = None

    def __enter__(self) -> AccountCapture:
        self._token = _CAPTURE.set(self._meta)
        return self

    def __exit__(self, *exc: object) -> None:
        if self._token is not None:
            _CAPTURE.reset(self._token)
            self._token = None

    def account(self) -> str:
        return captured_account()


@contextmanager
def account_scope() -> Any:
    """给 ``ui_test`` 用的简写上下文：进去建捕获器，出来拿结果对象。"""
    cap = AccountCapture()
    with cap:
        yield cap


def pick_display_rows(rows: Any) -> list[dict[str, Any]]:
    """把账号状态快照收成 ``/ui/api/test/accounts`` 的条目（脱敏、按顺位）。"""
    out: list[dict[str, Any]] = []
    if not isinstance(rows, list):
        return out
    for row in rows:
        if not isinstance(row, dict):
            continue
        aid = str(row.get("id") or row.get("account_id") or row.get("uid") or "")
        if not aid:
            continue
        name = (row.get("alias") or row.get("nickname") or row.get("name")
                or row.get("display_name") or row.get("label") or "")
        cooling = row.get("cooling")
        cooling_bad = (len(cooling) > 0) if isinstance(cooling, list) else bool(cooling)
        token = row.get("token")
        reason = ""
        if cooling_bad:
            reason = "冷却中"
        elif row.get("disabled"):
            reason = "已停用"
        elif row.get("disabled_reason"):
            reason = str(row.get("disabled_reason"))
        elif row.get("cred_invalid"):
            reason = "凭据失效"
        elif token == "missing":
            reason = "凭据缺失"
        elif row.get("expired"):
            reason = "已过期"
        out.append({
            "id": aid,
            "name": str(name or ""),
            "display": mask_account(aid, name=str(name or "")),
            "tail": aid[-TAIL_LEN:],
            "index": row.get("index"),
            "disabled": cooling_bad or bool(row.get("disabled"))
            or token == "missing" or bool(row.get("expired")),
            "reason": reason,
        })
    return out
