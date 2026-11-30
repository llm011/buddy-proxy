"""豆包工作订阅额度：复用签到页的同源 CDP fetch。

2026-12-01 在 DoubaoWork 实测，月度用量来自
``POST /alice/commerce/sale/subscription/quota/summary/``，空 JSON body 即可。
上游只给已用百分比和重置时刻，不给绝对积分数量；这里保留百分比口径，
绝不把签到累计奖励或 ``remaining=100-used`` 当成真实积分余额展示。
"""

from __future__ import annotations

import logging
from typing import Any

from .checkin import CheckinPage, _is_business_ok

log = logging.getLogger(__name__)

_QUOTA_PATH = "/alice/commerce/sale/subscription/quota/summary/"


def _percent(value: Any) -> float | int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not 0 <= value <= 100:
        return None
    return value


def _epoch_ms(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    # 该接口的时间字段实测为毫秒；过小的值不是有效重置时刻，不按秒猜测。
    return value / 1000 if value > 10_000_000_000 else None


def _reset_ts(data: dict[str, Any]) -> float | None:
    section = data.get("window_limit_section")
    groups = section.get("window_limit_groups") if isinstance(section, dict) else None
    if isinstance(groups, list):
        for group in groups:
            if not isinstance(group, dict):
                continue
            limits = group.get("window_limits")
            if not isinstance(limits, list):
                continue
            for limit in limits:
                if isinstance(limit, dict):
                    ts = _epoch_ms(limit.get("end_time"))
                    if ts is not None:
                        return ts
    subscription = data.get("current_subscription")
    if isinstance(subscription, dict):
        return _epoch_ms(subscription.get("end_time"))
    return None


def parse_quota(payload: Any) -> dict[str, Any] | None:
    """summary 响应 → 通用百分比额度卡；无法识别时返回 ``None``。"""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    subscription = data.get("current_subscription")
    display = subscription.get("display") if isinstance(subscription, dict) else None
    plan = display.get("short_name") if isinstance(display, dict) else None
    if not isinstance(plan, str) or not plan.strip():
        plan = "豆包订阅"
    plan = plan.strip()

    # 上游字段确实拼成了 blance；同时接受未来修正拼写后的形态。
    usages = data.get("quota_blance_usage", data.get("quota_balance_usage"))
    if not isinstance(usages, list):
        return None
    reset_ts = _reset_ts(data)
    items: list[dict[str, Any]] = []
    for usage in usages:
        if not isinstance(usage, dict):
            continue
        used = _percent(usage.get("used_percent"))
        if used is None:
            continue
        title = usage.get("title")
        title = title.strip() if isinstance(title, str) and title.strip() else "月度额度"
        label = f"{plan}月度额度" if title == "套餐" else f"{plan} · {title}"
        item: dict[str, Any] = {
            "label": label,
            "used": used,
            "total": 100,
            "remaining": 100 - used,
            "percent": used,
            "unit": "percent",
            "note": "上游仅提供月度已用百分比，未提供绝对积分数量",
        }
        if reset_ts is not None:
            item["reset_ts"] = reset_ts
            item["reset_note"] = "月度额度回满"
        items.append(item)
    if not items:
        return None
    return {"items": items, "level": plan}


def fetch_quota(client: Any, timeout: float = 20.0) -> dict[str, Any] | None:
    """被动查询订阅额度；失败返回 ``None``，绝不影响聊天或签到。"""
    try:
        with CheckinPage(client) as page:
            status, data, body = page.request(_QUOTA_PATH, {}, timeout)
    except Exception as exc:  # noqa: BLE001 - 面板查询不能打挂网关
        log.warning("doubao quota: page failed: %s", type(exc).__name__)
        return None
    if not _is_business_ok(status, data):
        log.info("doubao quota: summary failed: http=%s body=%s", status, body[:300])
        return None
    parsed = parse_quota(data)
    if parsed is None:
        log.info("doubao quota: summary has no recognisable usage")
    return parsed
