"""管理 UI：joycode 通道管理接口。

从 ``web/ui/channels.py`` 拆分而来。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import pathlib
import time
from typing import Any

from fastapi import HTTPException, Request

from buddy_proxy.core.state import app, get_state

from .helpers import _invalidate_quota_cache, _local_str_to_epoch, _query_int, _ensure_local

log = logging.getLogger(__name__)

@app.get("/ui/api/joycode/status")
async def ui_joycode_status(request: Request):
    _ensure_local(request)
    from ....joycode import client, discovery

    info = await asyncio.to_thread(discovery.describe_state)
    info["login_command"] = "buddy login joycode"
    try:
        await asyncio.to_thread(client.load_auth)
        info["authenticated"] = True
    except client.JoyCodeAuthError:
        info["authenticated"] = False
    return info


@app.get("/ui/api/joycode/accounts")
async def ui_joycode_accounts(request: Request):
    _ensure_local(request)
    from ....joycode import discovery

    identity = await asyncio.to_thread(discovery.identity)
    if not identity:
        return {"enabled": True, "accounts": []}
    return {"enabled": True, "accounts": [{
        "index": 1, "id": identity["account_id"],
        "display_name": identity["display_name"],
    }]}


@app.post("/ui/api/joycode/accounts/delete")
async def ui_joycode_accounts_delete(request: Request):
    _invalidate_quota_cache("joycode")
    _ensure_local(request)
    return await ui_joycode_accounts(request)


@app.post("/ui/api/joycode/accounts/order")
async def ui_joycode_accounts_order(request: Request):
    _invalidate_quota_cache("joycode")
    _ensure_local(request)
    return await ui_joycode_accounts(request)



