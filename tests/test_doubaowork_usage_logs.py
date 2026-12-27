"""豆包工作官方额度消耗明细接口 + 本地预检不写单条 400 指标 + 删号不阻塞。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest import mock

from buddy_proxy.codebuddy_provider import forward as fwd
from buddy_proxy.doubaowork import usage_logs as ul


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
    fake._fetch_json.return_value = payload
    monkeypatch.setattr(ul, "make_client", lambda acc, timeout=20: fake)
    out = ul.fetch_usage_logs(SimpleNamespace(uid="1"), cursor="cur-122", page_size=30)
    body = fake._fetch_json.call_args[0][1]
    assert body["cursor"] == "cur-122" and body["page_size"] == 30
    assert out["has_more"] is True and out["next_cursor"] == "cur-123"
    r = out["rows"][0]
    assert r["model"] == "Kimi K3.2 Flash"
    assert r["cost_text"] == "0.01%"
    assert r["preview"] == "你好世界"


def _mk_payload(entries):
    return {
        "code": 0,
        "data": {"has_more": False, "next_cursor": "", "entries": [
            {"usage": {
                "display_name": "对话摘要",
                "model_display_name": "Kimi K3.2 Flash",
                "occurred_at_ms": 1798377630657,
                "quota_source": qs,
            }} for qs in entries
        ]},
    }


def _fetch(monkeypatch, entries):
    fake = mock.Mock()
    fake._fetch_json.return_value = _mk_payload(entries)
    monkeypatch.setattr(ul, "make_client", lambda acc, timeout=20: fake)
    return ul.fetch_usage_logs(SimpleNamespace(uid="1"))


def test_usage_logs_credits_pool_returns_credits_kind(monkeypatch):
    """活动赠送积分池：display_text 是纯数字扣减积分，不能被当成百分比。"""
    out = _fetch(monkeypatch, [
        {"display_name": "活动赠送", "display_text": "0.83",
         "quota_source_code": "doubao_activity_reward_quota"},
    ])
    r = out["rows"][0]
    assert r["cost_kind"] == "credits"
    assert r["credits"] == 0.83
    assert r["cost_text"] == "0.83"
    assert r["mode"] == "活动赠送"
    assert r["currency"] == "credits"
    assert out["currency"] == "credits"


def test_usage_logs_percent_pool_returns_percent_kind(monkeypatch):
    """订阅月额度池：带 % 的保持百分比口径，credits 必须是 None。"""
    out = _fetch(monkeypatch, [
        {"display_name": "个人订阅", "display_text": "0.01%",
         "quota_source_code": "doubao_personal_vip_quota"},
        {"display_name": "豆包订阅", "display_text": "25.04%",
         "quota_source_code": "doubao_personal_vip_quota"},
        {"display_name": "个人订阅", "display_text": "<0.01%",
         "quota_source_code": "doubao_personal_vip_quota"},
    ])
    assert out["currency"] == "percent"
    for r in out["rows"]:
        assert r["cost_kind"] == "percent"
        assert r["credits"] is None
        assert r["currency"] == "percent"
    assert [r["cost_text"] for r in out["rows"]] == ["0.01%", "25.04%", "<0.01%"]


def test_usage_logs_mixed_page_marks_mixed_and_keeps_per_row_kind(monkeypatch):
    """混合分页：顶层 currency='mixed'，每行仍有自己的 cost_kind/currency。"""
    out = _fetch(monkeypatch, [
        {"display_name": "活动赠送", "display_text": "0.83",
         "quota_source_code": "doubao_activity_reward_quota"},
        {"display_name": "豆包订阅", "display_text": "25.04%",
         "quota_source_code": "doubao_personal_vip_quota"},
        {"display_name": "活动赠送", "display_text": "1.5",
         "quota_source_code": "doubao_activity_reward_quota"},
    ])
    assert out["currency"] == "mixed"
    kinds = [(r["cost_kind"], r["currency"], r["credits"]) for r in out["rows"]]
    assert kinds == [("credits", "credits", 0.83), ("percent", "percent", None),
                     ("credits", "credits", 1.5)]


def test_usage_logs_unparseable_text_is_unknown_not_percent(monkeypatch):
    out = _fetch(monkeypatch, [
        {"display_name": "活动赠送", "display_text": "", "quota_source_code": ""},
        {"display_name": "活动赠送", "display_text": "foo", "quota_source_code": ""},
    ])
    assert out["currency"] == "credits"
    for r in out["rows"]:
        assert r["cost_kind"] == "unknown" and r["credits"] is None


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
