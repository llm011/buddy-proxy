"""MiniMax Code 的 M-plan（Token Plan）用量查询——只读，走官网同款接口。

M-plan 的用量在官网 / 客户端「使用情况」里看，桌面端 ``app.asar`` 里用的接口是
``GET {console}/backend/account/token_plan/remains_percent``（2026-12-14 实测）：

- ``model_remains`` 列表里选 ``model_name == "general"`` 那一行（没有就挑第一条
  非 video 的行；只有 video 行时说明不是文本额度，返回 ``None``）。
- 5 小时窗口：``current_interval_used_percent`` / ``current_interval_total_percent``
  （字符串百分比，如 ``"21%"`` / ``"100%"``）、``end_time``（毫秒重置时刻）、
  ``current_interval_status``；周窗口字段同形（``current_weekly_*`` /
  ``weekly_end_time`` / ``current_weekly_status``）。
- 旧形状可能只给 ``current_interval_remaining_percent`` 数字；两种都认。
- ``*_status == 3`` 表示该窗口**不限量**。
- ``*_count`` 系列在这条链路上恒为 ``-1``，没有绝对分母——所以对外只报
  ``unit: "percent"`` 的剩余百分比（与 :mod:`minimax` 的 ``remains`` 口径一致），
  ``used/total/remaining`` 留 ``None``，不拿百分比反推假积分。

凭据与签到 / 模型请求共用同一份 OAuth token（``Authorization: Bearer mmoat_…``）。
国内区控制台是 ``https://www.minimaxi.com``，海外区是
``https://platform.minimax.io``（按登录凭据里的 ``account_base`` 区分）。
查询失败一律返回 ``None``：这是额度卡上的附加信息，不能因为官网接口抖动把
免费积分也一起打没。
"""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.request
from typing import Any

from . import minimax_code_oauth as oauth

log = logging.getLogger(__name__)

_PLAN_PATH = "/backend/account/token_plan/remains_percent"

#: 国内 / 海外控制台域名（与桌面端 ``app.asar`` 里 ``d5`` 的取值一致）。
_CN_CONSOLE = "https://www.minimaxi.com"
_INTL_CONSOLE = "https://platform.minimax.io"

#: 额度查询在 BenefitsManager 里的总预算只有 35s，而 ``quota()`` 还要再调一次
#: 免费积分接口（20s）；这里压到 10s，两边都挂时总和也不会超总预算。
_TIMEOUT_S = 10.0

_VIDEO_MODEL_RE = re.compile(r"video", re.IGNORECASE)


class _PlanError(RuntimeError):
    """M-plan 用量接口返回非 0 ``base_resp`` / HTTP 错误 / 连接失败。"""


def console_base(creds: dict[str, Any] | None = None) -> str:
    """控制台域名：按登录区的 ``account_base`` 选国内 / 海外。"""
    creds = creds if creds is not None else oauth.load_credentials()
    account = str((creds or {}).get("account_base") or "").strip().lower()
    if "minimax.io" in account:
        return _INTL_CONSOLE
    return _CN_CONSOLE


def _request(path: str) -> dict[str, Any]:
    token = oauth.access_token()
    url = f"{console_base()}{path}"
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as resp:
            payload = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raw = exc.read()[:500].decode(errors="replace")
        raise _PlanError(f"{path} HTTP {exc.code}: {raw}") from exc
    except (urllib.error.URLError, TimeoutError, ValueError,
            OSError) as exc:
        raise _PlanError(f"{path} 请求失败: {exc}") from exc
    if not isinstance(payload, dict):
        raise _PlanError(f"{path} 响应不是 JSON 对象")
    base = payload.get("base_resp")
    if isinstance(base, dict):
        code = base.get("status_code")
        if isinstance(code, (int, float)) and not isinstance(code, bool) and code != 0:
            raise _PlanError(
                f"{path} 上游 {int(code)}: {base.get('status_msg') or ''}")
    return payload


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------

def _as_number(value: Any) -> float | None:
    """宽松取数：数字照收、数字字符串（含 ``"21%"``）也收，布尔不收。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip().rstrip("%").strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None
    return None


def _select_row(payload: dict[str, Any]) -> dict[str, Any] | None:
    rows = payload.get("model_remains")
    if not isinstance(rows, list):
        return None
    dicts = [row for row in rows if isinstance(row, dict)]
    for row in dicts:
        if str(row.get("model_name") or "").strip().lower() == "general":
            return row
    for row in dicts:
        if not _VIDEO_MODEL_RE.search(str(row.get("model_name") or "")):
            return row
    return None


def _window_used_percent(row: dict[str, Any], prefix: str) -> tuple[float, bool] | None:
    """取一个窗口的**已用**百分比与不限量标记；字段都缺失时返回 ``None``。

    新形状给 ``used_percent`` / ``total_percent`` 字符串（剩余 = total - used），
    旧形状给 ``remaining_percent`` 数字；两种都按同一口径翻成「已用」——
    本仓库约定 ``percent`` 是已用占比（与 ``minimax.parse_remains`` 一致）。
    """
    unlimited = row.get(f"{prefix}_status") == 3
    if unlimited:
        # 不限量窗口上游可能整段不带百分比字段；先认状态，别把它当「字段缺失」丢掉。
        return 0.0, True
    remaining = _as_number(row.get(f"{prefix}_remaining_percent"))
    if remaining is not None:
        total = _as_number(row.get(f"{prefix}_total_percent"))
        total = total if total is not None and total > 0 else 100.0
        remaining = max(0.0, min(total, remaining))
        # 旧形状同样按 total_percent 归一化：带倍率包时 total 不一定是 100。
        return round((total - remaining) / total * 100.0, 1), unlimited
    used = _as_number(row.get(f"{prefix}_used_percent"))
    total = _as_number(row.get(f"{prefix}_total_percent"))
    if used is None and total is None:
        return None
    total = total if total is not None and total > 0 else 100.0
    used = max(0.0, min(total, used if used is not None else 0.0))
    # 前端 ``percent`` 是 0~100 的已用占比；上游 total_percent 正常为 100，
    # 若带倍率包 >100 也按比例折回 0~100，避免进度条越界。
    return round(used / total * 100.0, 1), unlimited


def _reset_ts(row: dict[str, Any], key: str) -> int | None:
    value = _as_number(row.get(key))
    if not value or value <= 0:
        return None
    # 毫秒与秒都认：2026-12-14 实测是毫秒。
    return int(value / 1000) if value > 1e11 else int(value)


def parse_remains(payload: dict[str, Any]) -> dict[str, Any] | None:
    """``remains_percent`` 响应 → 额度卡的两条百分比窗口；取不到返回 ``None``。"""
    row = _select_row(payload)
    if not row:
        return None
    items: list[dict[str, Any]] = []
    for prefix, label, reset_key in (
        ("current_interval", "M-plan 5 小时窗口", "end_time"),
        ("current_weekly", "M-plan 周窗口", "weekly_end_time"),
    ):
        parsed = _window_used_percent(row, prefix)
        if parsed is None:
            continue
        used, unlimited = parsed
        item: dict[str, Any] = {
            "label": label + ("（不限量）" if unlimited else ""),
            # 没有绝对分母，只给 percent；不造总量。
            "used": None,
            "total": None,
            "remaining": None,
            "percent": used,
            "unit": "percent",
            # 窗口周期重置，不是权益到期。
            "expire_ts": None,
            "reset_ts": _reset_ts(row, reset_key),
        }
        # 不限量时按「已用 0%」展示（剩余 100% 永远成立），标题里标明「不限量」。
        items.append(item)
    if not items:
        return None
    items[0]["note"] = "M-plan 用量分 5 小时窗口与周窗口滚动重置（官网同款口径）"
    return {"items": items}


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------

def remains() -> dict[str, Any] | None:
    """查询 M-plan 用量；未登录 / 查询失败返回 ``None``（不抛、不编数）。"""
    if not oauth.is_logged_in():
        return None
    try:
        payload = _request(_PLAN_PATH)
        return parse_remains(payload)
    except Exception as exc:  # noqa: BLE001 — 额度卡附加信息，任何失败都不能拖垮免费积分
        log.debug("minimax-code M-plan 用量查询失败：%s", exc)
        return None
