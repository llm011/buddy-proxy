"""豆包工作官方「额度消耗明细」查询（纯 HTTP）。

对接豆包会员中心「额度消耗明细」页背后的官方接口
``POST /alice/commerce/usage/timeline/``：

- 按 cursor 分页（``has_more`` + ``next_cursor``），支持 ``page_size``；
- 每条返回发生时间（毫秒）、模型展示名、对话/事件摘要、额度来源与消耗
  文本（如 ``0.01%``、``28.29%``、``<0.01%``，订阅额度按百分比口径给出）；
- 只读展示，不回写本地请求指标（上游是会话级条目，避免与本地统计重复记账）。
"""

from __future__ import annotations

import datetime as _dt
from typing import Any

from .client import make_client

TIMELINE_PATH = "/alice/commerce/usage/timeline/"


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
    resp = client._open(TIMELINE_PATH, body, for_chat=False, accept="application/json")
    import json

    payload = json.loads(resp.read().decode("utf-8", "replace"))
    code = payload.get("code", 0)
    if code not in (0, None):
        raise RuntimeError(payload.get("msg") or payload.get("message") or f"上游错误 {code}")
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
        # 上游给的是「占个人订阅月额度的百分比」（如 28.29% / <0.01%），
        # 用 currency="percent_text" 让前端原样展示文本（如 28.29%），不硬凑成积分。
        rows.append({
            "ts": ts,
            "time_raw": time_raw,
            "model": str(u.get("model_display_name") or "—"),
            "credits": cost_text.replace("%", "").lstrip("<") or None,
            "cost_text": cost_text or "—",
            "mode": str(qs.get("display_name") or ""),
            "preview": str(u.get("display_name") or "").strip(),
            "currency": "percent_text",
        })
    return {
        "rows": rows,
        "page_size": max(1, min(int(page_size or 30), 100)),
        "has_more": bool(data.get("has_more")),
        "next_cursor": str(data.get("next_cursor") or ""),
        "currency": "percent_text",
    }
