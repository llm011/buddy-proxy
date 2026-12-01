"""管理页日志查询不能被上游刷新或账号文件锁拖成永久加载。"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import threading
import time
from types import SimpleNamespace

from fastapi import HTTPException
import pytest
from starlette.requests import Request

from buddy_proxy.core import state as st
from buddy_proxy.web.ui import queries


def _request() -> Request:
    return Request({
        "type": "http", "method": "GET", "path": "/ui/api/logs",
        "headers": [], "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8787), "scheme": "http",
    })


class _Metrics:
    def query_logs(self, *_args):
        return {"rows": [], "total": 0, "accounts": []}

    def model_distribution(self, *_args):
        return {"total": 0, "models": []}


def test_log_queries_do_not_share_upstream_default_executor(monkeypatch):
    """默认池全部被 token 刷新占住时，本地日志和饼图仍须能执行。"""
    monkeypatch.setenv("BUDDY_PROXY_ADMIN_OPEN", "1")
    monkeypatch.setattr(st, "proxy_state", SimpleNamespace(metrics=_Metrics()))

    async def no_names():
        return {}

    monkeypatch.setattr(queries, "_account_names_for_ui", no_names)

    async def scenario():
        loop = asyncio.get_running_loop()
        original = loop.run_in_executor

        def reject_default_pool(executor, func, *args):
            assert executor is not None, "管理页查询又排进了上游共用的默认线程池"
            return original(executor, func, *args)

        monkeypatch.setattr(loop, "run_in_executor", reject_default_pool)
        logs = await queries.ui_logs(_request())
        mix = await queries.ui_model_mix(_request())
        assert logs["total"] == 0
        assert mix["total"] == 0

    asyncio.run(scenario())


def test_log_query_timeout_returns_504_instead_of_pending(monkeypatch):
    """本地锁真的失效时也应给出可操作错误，不能让浏览器请求永久 pending。"""
    monkeypatch.setenv("BUDDY_PROXY_ADMIN_OPEN", "1")
    monkeypatch.setattr(queries, "_UI_QUERY_TIMEOUT_S", 0.01)

    class StuckMetrics(_Metrics):
        def query_logs(self, *_args):
            time.sleep(0.1)
            return super().query_logs()

    monkeypatch.setattr(st, "proxy_state", SimpleNamespace(metrics=StuckMetrics()))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(queries.ui_logs(_request()))
    assert exc.value.status_code == 504
    assert "超时" in str(exc.value.detail)


def test_blocked_account_name_lookup_does_not_block_log_rows(monkeypatch):
    """账号索引锁卡住时先显示稳定 id，且所有轮询共享唯一后台解析任务。"""
    started = threading.Event()
    release = threading.Event()
    calls = []

    def stuck_names():
        calls.append(1)
        started.set()
        assert release.wait(2)
        return {"a1": "工作号"}

    executor = ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(queries, "_account_name_map", stuck_names)
    monkeypatch.setattr(queries, "_ACCOUNT_NAME_EXECUTOR", executor)
    monkeypatch.setattr(queries, "_ACCOUNT_NAME_WAIT_S", 0.01)
    monkeypatch.setattr(queries, "_account_name_snapshot", {})
    monkeypatch.setattr(queries, "_account_name_inflight", None)

    async def scenario():
        first = await asyncio.wait_for(queries._account_names_for_ui(), timeout=0.2)
        second = await asyncio.wait_for(queries._account_names_for_ui(), timeout=0.2)
        assert first == second == {}
        assert started.is_set()
        assert calls == [1], "账号名卡住后，5 秒轮询不能继续堆积等待线程"
        release.set()
        for _ in range(100):
            if queries._account_name_snapshot == {"a1": "工作号"}:
                break
            await asyncio.sleep(0.005)
        assert await queries._account_names_for_ui() == {"a1": "工作号"}

    try:
        asyncio.run(scenario())
    finally:
        release.set()
        executor.shutdown(wait=True)
