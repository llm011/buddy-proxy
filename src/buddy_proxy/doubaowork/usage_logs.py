"""豆包工作官方「额度消耗明细」查询（纯 HTTP）。

对接豆包会员中心「额度消耗明细」页背后的官方接口
``POST /alice/commerce/usage/timeline/``：

- 按 cursor 分页（``has_more`` + ``next_cursor``），支持 ``page_size``；
- 每条返回发生时间（毫秒）、模型展示名、对话/事件摘要、额度来源与消耗文本。
  消耗文本的口径按来源区分：订阅月额度池（``quota_source_code`` 如
  ``doubao_personal_vip_quota``）给的是占月额度的百分比（如 ``0.01%``、
  ``25.04%``）；活动赠送等积分池（如 ``doubao_activity_reward_quota``）给的是
  扣减的积分数值（纯数字字符串如 ``0.83``）。按 ``display_text`` 是否带 ``%``
  判定，``quota_source_code`` 仅作辅助参考；
- 只读展示，不回写本地请求指标（上游是会话级条目，避免与本地统计重复记账）。
"""

from __future__ import annotations

import datetime as _dt
import math
from typing import Any

from .client import make_client

TIMELINE_PATH = "/alice/commerce/usage/timeline/"


def _parse_cost(cost_text: str) -> tuple[str, float | None]:
    """按上游消耗文本的形态判定口径，返回 ``(cost_kind, credits)``。

    - 含 ``%`` 的是占订阅月额度的百分比（``percent``），不解析成 ``credits``，
      避免把 ``25.04%`` 误当成 25.04 积分；
    - 其余按积分数值（``credits``）解析成 float，解析失败时 ``credits=None``
      （仍保留原文本给前端兜底展示）。
    """
    if "%" in cost_text:
        return "percent", None
    try:
        val = float(cost_text)
    except (TypeError, ValueError):
        return "unknown", None
    if not math.isfinite(val):
        return "unknown", None
    return "credits", val


def fetch_usage_logs(acc: Any, *, cursor: str = "", page_size: int = 30,
                     timeout: float = 20.0) -> dict[str, Any]:
    """拉取单个账号的官方额度消耗明细（cursor 分页）。"""
    client = make_client(acc, timeout=timeout)
    body: dict[str, Any] = {
        "page_size": max(1, min(int(page_size or 30), 100)),
        "is_v2": True,
        "only_deducted": True,
    }
    if cursor:
        body["cursor"] = cursor
    payload = client._fetch_json(TIMELINE_PATH, body, for_chat=False, label="usage/timeline")
    data = payload.get("data") or {}
    rows: list[dict[str, Any]] = []
    for item in data.get("entries") or []:
        if not isinstance(item, dict):
            continue
        u = item.get("usage") or {}
        qs = u.get("quota_source") or {}
        ms = u.get("occurred_at_ms")
        ts = int(ms) / 1000.0 if isinstance(ms, (int, float)) and ms else None
        time_raw = ""
        if ts:
            time_raw = _dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
        cost_text = str(qs.get("display_text") or "").strip()
        # 上游按来源区分口径：订阅月额度池返回百分比（如 25.04%），
        # 积分池返回扣减的积分数值（如 0.83，不带 %）。逐行判定 cost_kind，
        # 混合分页时也能逐行正确展示；顶层 currency 只表示本页是否单一口径。
        cost_kind, credits = _parse_cost(cost_text)
        # 行级 currency 与 cost_kind 同值，兼容前端/旧调用按 r.currency 读口径
        # （如 percent_text / credits），避免混合分页时被顶层 currency 覆盖。
        rows.append({
            "ts": ts,
            "time_raw": time_raw,
            "model": str(u.get("model_display_name") or "—"),
            "credits": credits,
            "cost_kind": cost_kind,
            "cost_text": cost_text or "—",
            "mode": str(qs.get("display_name") or ""),
            "preview": str(u.get("display_name") or "").strip(),
            "currency": cost_kind,
        })
    # 顶层 currency：全页同一种口径时返回 "credits" / "percent"；
    # 混有两者返回 "mixed"（前端按行级 cost_kind / currency 判断）。
    kinds = {r["cost_kind"] for r in rows} - {"unknown"}
    if not kinds:
        currency = "credits"
    elif len(kinds) == 1:
        currency = next(iter(kinds))
    else:
        currency = "mixed"
    return {
        "rows": rows,
        "page_size": max(1, min(int(page_size or 30), 100)),
        "has_more": bool(data.get("has_more")),
        "next_cursor": str(data.get("next_cursor") or ""),
        "currency": currency,
    }
