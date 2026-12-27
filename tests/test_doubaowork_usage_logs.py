"""豆包工作官方额度消耗明细接口 + 本地预检不写单条 400 指标 + 删号不阻塞。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest import mock

from buddy_proxy.codebuddy_provider import forward as fwd
from buddy_proxy.doubaowork import usage_logs as ul


def _fake_client_resp(payload):
    class _R:
        def read(self):
            import json
            return json.dumps(payload).encode("utf-8")
    return _R()


def test_fetch_usage_logs_parses_entries_and_cursor(monkeypatch):
    payload = {
        "code": 0,
        "data": {
            "has_more": True,
            "next_cursor": "cur-123",
            "entries": [
                {
                    "usage": {
                        "display_name": "你好世界",
                        "model_display_name": "Kimi K3.2 Flash",
                        "occurred_at_ms": 1798377630657,
                        "quota_source": {"display_name": "个人订阅", "display_text": "0.01%"},
                    },
                }
            ],
        },
    }
    fake = mock.Mock()
    fake._open.return_value = _fake_client_resp(payload)
    monkeypatch.setattr(ul, "make_client", lambda acc, timeout=20: fake)
    out = ul.fetch_usage_logs(SimpleNamespace(uid="1"), cursor="cur-122", page_size=30)
    body = fake._open.call_args[0][1]
    assert body["cursor"] == "cur-122" and body["page_size"] == 30
    assert out["has_more"] is True and out["next_cursor"] == "cur-123"
    r = out["rows"][0]
    assert r["model"] == "Kimi K3.2 Flash"
    assert r["cost_text"] == "0.01%"
    assert r["preview"] == "你好世界"


def test_instrument_skips_metrics_record_for_local_context_skip():
    import buddy_proxy.codebuddy_provider.observability as obs
    from fastapi import HTTPException

    metrics = mock.Mock()
    exc = HTTPException(status_code=400, detail={"error": {"type": "context_length_exceeded", "message": "local"}})
    exc.local_context_skip = True

    async def _coro():
        raise exc

    state = SimpleNamespace(metrics=metrics)
    try:
        asyncio.run(obs._instrument(state, _coro(), provider_id="doubaowork",
                                    model_id="kimi-k3.2-flash", protocol="openai",
                                    stream=False, context_trace=[{"provider": "doubaowork"}]))
    except HTTPException as got:
        assert got is exc
    metrics.record.assert_not_called()


def test_order_trace_marks_local_precheck_reason():
    from fastapi import HTTPException
    from buddy_proxy.codebuddy_provider import forward as fwd

    calls = []

    async def fake_dispatch(state, pid, model, body, proto, orig, **kw):
        calls.append(pid)
        if pid == "doubaowork":
            exc = HTTPException(status_code=400, detail={"error": {
                "type": "context_length_exceeded", "message": "local limit"}})
            exc.local_context_skip = True
            raise exc
        from fastapi.responses import JSONResponse
        return JSONResponse({"ok": True})

    p_dw = SimpleNamespace(models=lambda: [], ensure_auth=lambda: None)
    p_dw.forward = lambda *a, **k: None
    p_cb = SimpleNamespace(models=lambda: [], ensure_auth=lambda: None)
    p_cb.forward = lambda *a, **k: None

    async def run():
        with mock.patch.object(fwd, "_dispatch_once", side_effect=fake_dispatch), \
             mock.patch.object(fwd, "diagnostic", return_value=None), \
             mock.patch.object(fwd.cooldown_mod, "is_marked", return_value=False), \
             mock.patch.object(fwd.cooldown_mod, "note_success", return_value=None), \
             mock.patch.object(fwd, "_target_gated_out", return_value=False), \
             mock.patch.object(fwd, "_target_blocked", return_value=False):
            return await fwd._forward_with_order(
                SimpleNamespace(providers={"doubaowork": p_dw, "codebuddy": p_cb}),
                "m", ["doubaowork/m", "codebuddy/m"], {"messages": [{"role": "user", "content": "hi"}]}, "openai", None)

    resp = asyncio.run(run())
    assert resp.status_code == 200
    assert calls == ["doubaowork", "codebuddy"]
