"""管理 UI：豆包工作（doubaowork）逐账号积分与对话扣减追踪。

独立于现有 ``/ui/api/benefits`` 额度接口（``benefits.py`` 不动）：

- ``GET /ui/api/doubaowork/credits``：逐账号剩余积分（``total_remaining_amount``）
  + 会员/额度窗口信息 + 近几次积分变动与估算单次对话消耗；**只读本地缓存与
  增量 metrics，不打上游**（快）。
- ``POST /ui/api/doubaowork/credits/refresh``：逐账号纯 HTTP 调上游 overview
  刷新余额并写 ``credit_history.jsonl``，返回最新快照（慢，20s×账号数）。

实现全部在 ``buddy_proxy.doubaowork.credits``；这里只是薄路由。
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import Request

from buddy_proxy.core.state import app

from .helpers import _ensure_local


@app.get("/ui/api/doubaowork/credits")
async def ui_doubaowork_credits(request: Request):
    """豆包工作逐账号积分快照（本地缓存 + 增量 metrics，不打上游）。"""
    _ensure_local(request)
    from buddy_proxy.doubaowork import credits

    payload = await asyncio.to_thread(credits.snapshot, refresh_upstream=False)
    return payload


@app.post("/ui/api/doubaowork/credits/refresh")
async def ui_doubaowork_credits_refresh(request: Request):
    """强制逐账号刷新积分（纯 HTTP 调上游 overview）。"""
    _ensure_local(request)
    from buddy_proxy.doubaowork import credits

    payload: dict[str, Any] = await asyncio.to_thread(credits.snapshot, refresh_upstream=True)
    return payload
