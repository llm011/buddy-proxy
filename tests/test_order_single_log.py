"""model_order 换档日志：成功请求只落 1 条主日志，失败候选只进 context_trace。"""

import asyncio
from types import SimpleNamespace
from unittest import mock

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from buddy_proxy.codebuddy_provider import forward as fwd


def test_failover_success_records_only_one_success_metric():
    records = []

    class _Metrics:
        def record(self, **kw):
            records.append(kw)

    p1 = SimpleNamespace(models=lambda: [], ensure_auth=lambda: None)
    p1.forward = mock.Mock()
    p2 = SimpleNamespace(models=lambda: [], ensure_auth=lambda: None)
    p2.forward = mock.Mock()

    async def realish_dispatch(state, pid, model, body, proto, orig, **kw):
        from buddy_proxy.codebuddy_provider.observability import _record_failures_var
        rf = _record_failures_var.get()
        # 走真实 _instrument 验证它尊重 record_failures=False
        from buddy_proxy.codebuddy_provider.observability import _instrument

        async def boom():
            raise HTTPException(status_code=400, detail={"error": {
                "type": "context_length_exceeded", "message": "输入超过上游字符上限"}})

        async def ok():
            return JSONResponse({"ok": True, "model": model})

        coro = boom() if pid == "doubaowork" else ok()
        resp = await _instrument(state, coro, provider_id=pid, model_id=model,
                                 protocol="openai", stream=False,
                                 context_trace=kw.get("context_trace"))
        return resp

    state = SimpleNamespace(providers={"doubaowork": p1, "codebuddy": p2}, metrics=_Metrics())

    async def run():
        with mock.patch.object(fwd, "_dispatch_once", side_effect=realish_dispatch), \
             mock.patch.object(fwd.cooldown_mod, "is_marked", return_value=False), \
             mock.patch.object(fwd.cooldown_mod, "note_success", return_value=None), \
             mock.patch.object(fwd, "_target_gated_out", return_value=False), \
             mock.patch.object(fwd, "_target_blocked", return_value=False), \
             mock.patch.object(fwd, "diagnostic", return_value=None):
            return await fwd._forward_with_order(
                state, "kimi", ["doubaowork/kimi", "codebuddy/kimi"],
                {"messages": [{"role": "user", "content": "hi"}]}, "openai", None)

    resp = asyncio.run(run())
    assert resp.status_code == 200
    assert len(records) == 1 and records[0]["status"] == 200 and records[0]["provider"] == "codebuddy"


def test_all_candidates_fail_records_one_terminal_metric_with_trace():
    records = []

    class _Metrics:
        def record(self, **kw):
            records.append(kw)

    async def fake_dispatch(state, pid, model, body, proto, orig, **kw):
        from buddy_proxy.codebuddy_provider.observability import _record_failures_var
        assert _record_failures_var.get() is False
        if pid == "doubaowork":
            raise HTTPException(status_code=400, detail={"error": {
                "type": "context_length_exceeded", "message": "context length exceeded"}})
        raise HTTPException(status_code=503, detail="upstream busy")

    p = SimpleNamespace(models=lambda: [], ensure_auth=lambda: None)
    state = SimpleNamespace(providers={"doubaowork": p, "codebuddy": p}, metrics=_Metrics())

    async def run():
        with mock.patch.object(fwd, "_dispatch_once", side_effect=fake_dispatch), \
             mock.patch.object(fwd.cooldown_mod, "is_marked", return_value=False), \
             mock.patch.object(fwd.cooldown_mod, "note_success", return_value=None), \
             mock.patch.object(fwd.cooldown_mod, "mark_failed", return_value=None), \
             mock.patch.object(fwd, "_target_gated_out", return_value=False), \
             mock.patch.object(fwd, "_target_blocked", return_value=False), \
             mock.patch.object(fwd, "diagnostic", return_value=None):
            await fwd._forward_with_order(
                state, "kimi", ["doubaowork/kimi", "codebuddy/kimi"],
                {"messages": [{"role": "user", "content": "hi"}]}, "openai", None)

    try:
        asyncio.run(run())
    except HTTPException as exc:
        assert exc.status_code == 503
    assert len(records) == 1  # 只落 1 条最终失败，不是 2 条
    reasons = [(r.get("provider"), r.get("reason")) for r in records[0]["context_trace"]]
    assert ("doubaowork", "upstream_context_overflow") in reasons
    assert ("codebuddy", "http_503") in reasons
