"""窗口处理：model_order 原样派发由上游判定超窗；显式前缀走本地预检报 400。

2026-12-27 起 ``model_order`` 不再按本地声明窗口 × 0.88 提前跳过候选——各通道声明
口径不一、部分通道不声明窗口（如 codebuddy），本地预算线会让顺序第一的候选
（如 doubaowork）被无故跳过。现在顺序链把完整未截断的请求发给候选，只有上游实际
拒绝超窗（且首包未出）才换下一档且不打冷却；所有派发候选都超窗才回 400
``context_length_exceeded``。显式 ``<provider>/`` 前缀仍保留本地严格预检。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest import mock

import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse

from buddy_proxy.codebuddy_provider import forward as fwd
from buddy_proxy.core import context_guard

_WINDOW = 1000
_BUDGET = context_guard.window_budget(_WINDOW)  # 880


def _state(**kw) -> SimpleNamespace:
    base = dict(providers={}, disabled_providers=set(), model_schedules={},
                disabled_models=set())
    base.update(kw)
    return SimpleNamespace(**base)


def _provider(pid: str, window: int | None | str = _WINDOW):
    """假 provider。``window="dict"`` 时 models() 返回 dict（各通道实现不一）。"""
    if window == "dict":
        models = {"sn-gpt-6.3-astra": {"id": "gpt-6.3-astra", "context_window": 5000}}
    elif window:
        models = [{"id": "gpt-6.3-astra", "context_window": window}]
    else:
        models = [{"id": "gpt-6.3-astra"}]
    p = SimpleNamespace(id=pid, models=lambda: models,
                        ensure_auth=lambda: None)
    # _dispatch_once 把 provider.forward(...) 当协程 await
    p.forward = mock.Mock(
        side_effect=lambda *a, **k: _ok(pid))
    return p


async def _ok(pid: str) -> JSONResponse:
    return JSONResponse({"ok": True, "via": pid})


async def _boom(exc: Exception) -> JSONResponse:
    raise exc


def _body(chars: int) -> dict:
    # estimate_body_tokens = json 字符数 ÷ 3；一条 user 消息里塞满字符
    return {"model": "gpt-6.3-astra",
            "messages": [{"role": "user", "content": "x" * chars}]}


def _est(chars: int) -> int:
    return context_guard.estimate_body_tokens(_body(chars))


def _chars_for(tokens: int) -> int:
    """反推能估到 ``tokens`` 的字符数（estimate 本身单调）。"""
    lo, hi = 0, tokens * 3 + 100
    while lo < hi:
        mid = (lo + hi) // 2
        if _est(mid) < tokens:
            lo = mid + 1
        else:
            hi = mid
    return lo


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(fwd, "diagnostic", lambda ev, **kw: events.append((ev, kw)))
    monkeypatch.setattr(fwd, "_reject_if_disabled", lambda *a, **k: None)
    context_guard.reset_cache()
    yield events
    context_guard.reset_cache()


# ---------------------------------------------------------------------------
# 预算口径：报错线和截断线必须一致
# ---------------------------------------------------------------------------

def test_budget_shared_with_truncation():
    assert context_guard.window_budget(_WINDOW) == int(_WINDOW * 0.88)
    assert context_guard.window_budget(272000) == 239360
    assert context_guard.window_budget(None) == 0
    assert context_guard.window_budget(0) == 0
    assert context_guard.window_budget(True) == 0  # bool 不是窗口


def test_overflow_passes_with_dict_models(monkeypatch, _quiet):
    """models() 返回 dict 时预检照常工作（不能因为不是 list 就当成「没窗口」）。"""
    monkeypatch.setattr(fwd, "diagnostic", lambda *a, **k: None)
    provider = _provider("raccoon", "dict")
    state = _state(providers={"raccoon": provider})
    with pytest.raises(HTTPException) as ei:
        _run_dispatch(state, provider,
                      _body(_chars_for(context_guard.window_budget(5000) + 1)),
                      strict=True)
    assert ei.value.status_code == 400


def test_overflow_is_silent_without_window():
    check = context_guard.preflight(context_guard.measure_body(_body(10**6)),
                                    "codex", "gpt-6.3-astra", "openai", None)
    assert fwd._declared_window_overflow(check) is None


# ---------------------------------------------------------------------------
# _dispatch_once：strict 报 400 且不截断；非 strict 维持截断
# ---------------------------------------------------------------------------

def _run_dispatch(state, provider, body, *, strict):
    return asyncio.run(fwd._dispatch_once(
        state, provider.id, "gpt-6.3-astra", body, "openai", None,
        strict_window=strict))


def test_strict_over_budget_raises_400_and_never_calls_upstream(_quiet):
    provider = _provider("codex")
    state = _state(providers={"codex": provider})
    body = _body(_chars_for(_BUDGET + 1))
    with pytest.raises(HTTPException) as ei:
        _run_dispatch(state, provider, body, strict=True)
    exc = ei.value
    assert isinstance(exc, fwd.ContextWindowExceeded)
    assert exc.status_code == 400
    assert exc.detail["error"]["type"] == "context_length_exceeded"
    assert str(_BUDGET) in exc.detail["error"]["message"]
    provider.forward.assert_not_called()  # 不截断、也不发上游
    assert [ev for ev, _ in _quiet if ev == "context_window_exceeded"]


def test_strict_at_budget_passes_through_untruncated(_quiet):
    provider = _provider("codex")
    state = _state(providers={"codex": provider})
    body = _body(_chars_for(_BUDGET) - 60)  # 略低于预算
    resp = _run_dispatch(state, provider, body, strict=True)
    assert resp.status_code == 200
    passed = provider.forward.call_args[0][0]
    assert len(passed["messages"]) == 1  # 原样放行，没动 messages
    assert not [ev for ev, _ in _quiet if ev == "context_truncated"]


def test_non_strict_still_truncates_silently(_quiet):
    """自动匹配 / 兜底路径：客户端未必知道真实窗口，维持静默截断（行为不变）。"""
    provider = _provider("codex")

    state = _state(providers={"codex": provider})
    body = _body(_chars_for(_BUDGET + 1))
    body["messages"] = [{"role": "system", "content": "s"},
                        {"role": "user", "content": "x" * 3}]
    body["messages"] += [{"role": "user", "content": "y" * _chars_for(_BUDGET + 1)}]
    resp = _run_dispatch(state, provider, body, strict=False)
    assert resp.status_code == 200
    passed = provider.forward.call_args[0][0]
    assert len(passed["messages"]) < len(body["messages"])
    assert [ev for ev, _ in _quiet if ev == "context_truncated"]


# ---------------------------------------------------------------------------
# _forward_with_order：超窗换下一档；全超窗报 400；别的失败盖过超窗
# ---------------------------------------------------------------------------

def _patch_order(monkeypatch):
    monkeypatch.setattr(fwd.cooldown_mod, "is_marked", lambda *a: False)
    monkeypatch.setattr(fwd.cooldown_mod, "mark_failed", lambda *a, **k: None)
    monkeypatch.setattr(fwd.cooldown_mod, "note_success", lambda *a, **k: None)
    monkeypatch.setattr(fwd, "_target_blocked", lambda *a: False)


def _run_order(state, targets, body):
    return asyncio.run(fwd._forward_with_order(
        state, "gpt-6.3-astra", targets, body, "openai", None))


def _real_dispatch(monkeypatch, windows: dict[str, int | None], calls: list,
                   fail: dict[str, Exception] | None = None):
    """真 _dispatch_once + 假 provider：记录**真正派发**的候选、其余按窗口决定成败。

    只建**声明了窗口**的 provider：``window=None`` 的候选故意不注册（自动匹配场景），
    但只要它出现在候选里，就得让 ``state.providers`` 有它——所以 ``None`` 也注册，
    由 ``_provider`` 给出不带窗口的 models()。
    """
    providers = {pid: _provider(pid, w) for pid, w in windows.items()}
    for pid, exc in (fail or {}).items():
        providers[pid].forward = mock.Mock(side_effect=lambda *a, _e=exc, **k: _boom(_e))

    orig = fwd._dispatch_once

    async def spy(state, provider_id, model, body, protocol, original,
                  *, strict_window=False, context_trace=None):
        calls.append((provider_id, strict_window))
        return await orig(state, provider_id, model, body, protocol, original,
                          strict_window=strict_window,
                          context_trace=context_trace)

    monkeypatch.setattr(fwd, "_dispatch_once", spy)
    return _state(providers=providers)


def _overflow_exc(provider_id: str) -> HTTPException:
    """模拟各通道真实风格的上游超窗报错。"""
    if provider_id == "trae":
        exc = HTTPException(status_code=403, detail={"error": {
            "message": "Trae 错误: 本模型近期所有账号均上下文超限（4026），请压缩上下文后重试",
            "type": "context_length_exceeded"}})
        exc.trae_sse_code = 4026
        return exc
    if provider_id == "doubaowork":
        return HTTPException(status_code=502, detail=(
            "doubaowork 上游调用失败：****5003 豆包工作流内错误 613020001: stream error"))
    return HTTPException(status_code=400, detail={"error": {
        "message": "This model's maximum context length is 256000 tokens.",
        "type": "invalid_request_error"}})


def test_order_dispatches_first_candidate_even_over_declared_budget(
        monkeypatch, _quiet):
    """声明窗口小的候选即使估算超 0.88 预算，本地也照常原样派发，不提前跳过。"""
    _patch_order(monkeypatch)
    calls: list = []
    state = _real_dispatch(monkeypatch, {"doubaowork": 1000, "zcode": 1_000_000}, calls)
    body = _body(_chars_for(_BUDGET + 1))
    resp = _run_order(state, ["doubaowork/gpt-6.3-astra", "zcode/gpt-6.3-astra"], body)
    assert resp.status_code == 200
    assert [c[0] for c in calls] == ["doubaowork"]
    assert state.providers["doubaowork"].forward.call_args[0][0] == body  # 完整未截断


def test_order_upstream_overflow_fails_over_to_next_candidate(monkeypatch, _quiet):
    _patch_order(monkeypatch)
    marked: list = []
    monkeypatch.setattr(fwd.cooldown_mod, "mark_failed", lambda *a, **k: marked.append(a))
    calls: list = []
    state = _real_dispatch(
        monkeypatch, {"doubaowork": 1_000_000, "trae": 1_000_000, "zcode": 1_000_000}, calls,
        fail={
            "doubaowork": _overflow_exc("doubaowork"),
            "trae": _overflow_exc("trae"),
        })
    body = _body(_chars_for(_BUDGET + 1))
    resp = _run_order(
        state,
        ["doubaowork/gpt-6.3-astra", "trae/gpt-6.3-astra", "zcode/gpt-6.3-astra"],
        body,
    )
    assert resp.status_code == 200
    # 前两个上游拒绝超窗，第三个成功；本地没有预判跳过任何一个
    assert [c[0] for c in calls] == ["doubaowork", "trae", "zcode"]
    assert marked == []  # 超窗不给候选打冷却
    reasons = [kw.get("reason") for ev, kw in _quiet if ev == "model_order_failover"]
    assert reasons.count("upstream_context_overflow") == 2


def test_order_all_overflow_reports_400_to_client(monkeypatch, _quiet):
    _patch_order(monkeypatch)
    marked: list = []
    monkeypatch.setattr(fwd.cooldown_mod, "mark_failed", lambda *a, **k: marked.append(a))
    calls: list = []
    state = _real_dispatch(
        monkeypatch, {"codex": 1000, "trae": 2000}, calls,
        fail={"codex": _overflow_exc("codex"), "trae": _overflow_exc("trae")})
    body = _body(_chars_for(context_guard.window_budget(2000) + 1))
    with pytest.raises(HTTPException) as ei:
        _run_order(state, ["codex/gpt-6.3-astra", "trae/gpt-6.3-astra"], body)
    assert ei.value.status_code == 400
    assert ei.value.detail["error"]["type"] == "context_length_exceeded"
    assert [c[0] for c in calls] == ["codex", "trae"]  # 两个候选都真正派发过
    assert marked == []


def test_order_overflow_plus_gated_reports_both(monkeypatch, _quiet):
    """上游超窗 + 另一个候选被管理页停用：400 里同时点名被停用的候选。"""
    _patch_order(monkeypatch)
    calls: list = []
    state = _real_dispatch(
        monkeypatch, {"codex": 1000}, calls, fail={"codex": _overflow_exc("codex")})
    monkeypatch.setattr(
        fwd, "_target_gated_out",
        lambda st, pid, m: pid == "trae")
    with pytest.raises(HTTPException) as ei:
        _run_order(state, ["codex/gpt-6.3-astra", "trae/gpt-6.3-astra"],
                   _body(_chars_for(_BUDGET + 1)))
    exc = ei.value
    assert exc.status_code == 400
    assert exc.detail["error"]["type"] == "context_length_exceeded"
    assert "trae/gpt-6.3-astra" in exc.detail["error"]["message"]
    assert [c[0] for c in calls] == ["codex"]


def test_order_overflow_plus_cooldown_reports_both(monkeypatch, _quiet):
    _patch_order(monkeypatch)
    monkeypatch.setattr(fwd.cooldown_mod, "is_marked", lambda p, m: p == "trae")
    calls: list = []
    state = _real_dispatch(
        monkeypatch, {"codex": 1000}, calls, fail={"codex": _overflow_exc("codex")})
    with pytest.raises(HTTPException) as ei:
        _run_order(state, ["codex/gpt-6.3-astra", "trae/gpt-6.3-astra"],
                   _body(_chars_for(_BUDGET + 1)))
    exc = ei.value
    assert exc.status_code == 400
    assert "trae/gpt-6.3-astra" in exc.detail["error"]["message"]
    assert [c[0] for c in calls] == ["codex"]


def test_order_skips_cooldown_candidate_then_dispatches_next(monkeypatch, _quiet):
    _patch_order(monkeypatch)
    monkeypatch.setattr(fwd.cooldown_mod, "is_marked",
                        lambda p, m: p == "codex")
    calls: list = []
    state = _real_dispatch(monkeypatch, {"codex": 1000, "trae": 10000}, calls)
    resp = _run_order(state, ["codex/gpt-6.3-astra", "trae/gpt-6.3-astra"],
                      _body(_chars_for(_BUDGET + 1)))
    assert resp.status_code == 200
    assert [c[0] for c in calls] == ["trae"]
    reasons = [kw.get("reason") for ev, kw in _quiet if ev == "model_order_skip"]
    assert "cooldown" in reasons


def test_order_non_overflow_failure_wins_over_overflow(monkeypatch, _quiet):
    """窄窗候选上游超窗 400、宽窗候选上游 500 → 最终报 500（盖过超窗）。"""
    _patch_order(monkeypatch)
    calls: list = []
    state = _real_dispatch(
        monkeypatch, {"codex": 1000, "trae": None}, calls,
        fail={"codex": _overflow_exc("codex"),
              "trae": HTTPException(status_code=500, detail="boom")})
    with pytest.raises(HTTPException) as ei:
        _run_order(state, ["codex/gpt-6.3-astra", "trae/gpt-6.3-astra"],
                   _body(_chars_for(_BUDGET + 1)))
    assert ei.value.status_code == 500
    assert [c[0] for c in calls] == ["codex", "trae"]


def test_order_never_silently_truncates_body(monkeypatch, _quiet):
    """model_order 下即便候选窗口很小，本地也绝不截断用户历史再发。"""
    _patch_order(monkeypatch)

    async def fake_truncate(p, pid, m, body):
        raise AssertionError("model_order 不应该调用窗口截断")

    monkeypatch.setattr(fwd, "_maybe_truncate_for_window", fake_truncate)
    calls: list = []
    state = _real_dispatch(monkeypatch, {"codex": 1000}, calls)
    body = _body(_chars_for(_BUDGET * 5))
    resp = _run_order(state, ["codex/gpt-6.3-astra"], body)
    assert resp.status_code == 200
    assert [c[0] for c in calls] == ["codex"]
    assert state.providers["codex"].forward.call_args[0][0] == body


def test_order_nonstream_json_overflow_response_fails_over(monkeypatch, _quiet):
    """候选返回非流式 JSON 错误响应（400 context_length_exceeded）也换档且不冷却。"""
    _patch_order(monkeypatch)
    marked: list = []
    monkeypatch.setattr(fwd.cooldown_mod, "mark_failed", lambda *a, **k: marked.append(a))
    providers = {"codex": _provider("codex"), "trae": _provider("trae")}
    providers["codex"].forward = mock.Mock(side_effect=lambda *a, **k: _json_overflow())
    state = _state(providers=providers)
    resp = _run_order(state, ["codex/gpt-6.3-astra", "trae/gpt-6.3-astra"], _body(3000))
    assert resp.status_code == 200
    assert marked == []


async def _json_overflow():
    return JSONResponse(
        status_code=400,
        content={"error": {"type": "context_length_exceeded", "message": "prompt is too long"}})


# ---------------------------------------------------------------------------
# forward_chat：显式前缀 strict；自动匹配 / 兜底不 strict
# ---------------------------------------------------------------------------

def _run_forward(state, body):
    with mock.patch.object(fwd, "get_state", lambda: state):
        return asyncio.run(fwd.forward_chat(body, "openai", None))


def _spy_dispatch(monkeypatch, calls: list):
    async def dispatch(state, provider_id, model, body, protocol, original,
                       *, strict_window=False):
        calls.append((provider_id, model, strict_window))
        return JSONResponse({"ok": True})

    monkeypatch.setattr(fwd, "_dispatch_once", dispatch)


def test_forward_chat_explicit_prefix_is_strict(monkeypatch):
    calls: list = []
    _spy_dispatch(monkeypatch, calls)
    state = _state(providers={"codex": _provider("codex")})
    _run_forward(state, {"model": "codex/gpt-6.3-astra", "messages": []})
    assert calls == [("codex", "gpt-6.3-astra", True)]


def test_forward_chat_codebuddy_prefix_is_strict(monkeypatch):
    calls: list = []
    _spy_dispatch(monkeypatch, calls)
    _run_forward(_state(), {"model": "codebuddy/gpt-6.3-astra", "messages": []})
    assert calls == [("codebuddy", "gpt-6.3-astra", True)]


def test_forward_chat_auto_match_and_default_are_not_strict(monkeypatch):
    calls: list = []
    monkeypatch.setattr(fwd, "_resolve_auto", lambda state, m: state.providers.get("codex"))
    _spy_dispatch(monkeypatch, calls)
    state = _state(providers={"codex": _provider("codex")})
    _run_forward(state, {"model": "gpt-6.3-astra", "messages": []})
    assert calls[-1][2] is False

    monkeypatch.setattr(fwd, "_resolve_auto", lambda state, m: None)
    _run_forward(_state(), {"model": "unknown-model", "messages": []})
    assert calls[-1] == ("codebuddy", "unknown-model", False)
