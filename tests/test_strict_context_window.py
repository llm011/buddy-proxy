"""strict 窗口：客户端按通道声明的窗口管理上下文时，超窗必须明确报 400。

背景（2026-12-13 实测日志）：codex ``gpt-6.3-astra`` 声明窗口 272000，guard 按
272000×0.88≈239360 静默截断历史——客户端撑到 ~23.8 万 token 时，对话被网关悄悄
砍掉几轮，客户端那边只看到回复莫名断掉，永远等不到一个「该 compact 了」的信号。

修法：命中 ``model_order`` / 显式 ``<provider>/`` 前缀（这两条路客户端看得到声明
窗口、会自己 compact）时不再截断，超预算直接回 400 ``context_length_exceeded``；
自动匹配 / 兜底维持原静默截断。报错线和截断线必须是同一个预算（窗口 × 0.88）。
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


def test_order_skips_overflow_and_tries_next_wider_candidate(
        monkeypatch, _quiet):
    _patch_order(monkeypatch)
    calls: list = []
    state = _real_dispatch(
        monkeypatch, {"codex": 1000, "trae": None, "codebuddy": 50000}, calls)
    body = _body(_chars_for(_BUDGET + 1))  # codex 预算 880，装不下
    resp = _run_order(state, ["codex/gpt-6.3-astra", "trae/gpt-6.3-astra"], body)
    assert resp.status_code == 200
    # codex 在换档层就被判超窗跳过，根本没进派发；trae 没声明窗口 → 原样放行
    assert [c[0] for c in calls] == ["trae"]
    reasons = [kw.get("reason") for ev, kw in _quiet if ev == "model_order_failover"]
    assert "context_window_exceeded" in reasons
    skip = next(kw for ev, kw in _quiet if ev == "model_order_failover")
    assert skip["window"] == 1000 and skip["input_budget"] == 880
    assert skip["estimated_tokens"] == skip["raw_tokens"] > 880
    assert skip["stage"] == "order"


def test_order_all_overflow_reports_400_to_client(monkeypatch, _quiet):
    _patch_order(monkeypatch)
    calls: list = []
    state = _real_dispatch(monkeypatch, {"codex": 1000, "trae": 2000}, calls)
    # 两条候选都超：codex 预算 880、trae 预算 1760
    body = _body(_chars_for(context_guard.window_budget(2000) + 1))
    with pytest.raises(HTTPException) as ei:
        _run_order(state, ["codex/gpt-6.3-astra", "trae/gpt-6.3-astra"], body)
    assert ei.value.status_code == 400
    assert isinstance(ei.value, fwd.ContextWindowExceeded)
    assert ei.value.detail["error"]["type"] == "context_length_exceeded"
    assert calls == []  # 都装不下，一次都没发上游


def test_order_overflow_plus_gated_reports_both(monkeypatch, _quiet):
    """超窗 + 另一个候选被管理页停用：400 里必须点名被停用的候选。

    只报超窗会让用户 compact 完还是 502；只报「全部停用」又会把真正要做的
    compact 藏起来。两边都要说。
    """
    _patch_order(monkeypatch)
    calls: list = []
    state = _real_dispatch(monkeypatch, {"codex": 1000}, calls)
    # 直接打桩到 ``_target_gated_out``：本用例只关心「跳过原因怎么汇总成最终报错」，
    # 不在这里重复测停用判定本身（_target_gated_out 有自己的覆盖）。
    monkeypatch.setattr(
        fwd, "_target_gated_out",
        lambda st, pid, m: pid == "trae")
    with pytest.raises(HTTPException) as ei:
        _run_order(state, ["codex/gpt-6.3-astra", "trae/gpt-6.3-astra"],
                   _body(_chars_for(_BUDGET + 1)))
    exc = ei.value
    assert isinstance(exc, fwd.ContextWindowExceeded)
    assert exc.status_code == 400
    assert exc.detail["error"]["type"] == "context_length_exceeded"
    assert str(_BUDGET) in exc.detail["error"]["message"]
    assert "trae/gpt-6.3-astra" in exc.detail["error"]["message"]
    assert calls == []


def test_order_overflow_plus_cooldown_reports_both(monkeypatch, _quiet):
    """超窗 + 另一个候选在冷却：400 里也点名冷却中的候选。"""
    _patch_order(monkeypatch)
    monkeypatch.setattr(fwd.cooldown_mod, "is_marked", lambda p, m: p == "trae")
    calls: list = []
    state = _real_dispatch(monkeypatch, {"codex": 1000}, calls)
    with pytest.raises(HTTPException) as ei:
        _run_order(state, ["codex/gpt-6.3-astra", "trae/gpt-6.3-astra"],
                   _body(_chars_for(_BUDGET + 1)))
    exc = ei.value
    assert isinstance(exc, fwd.ContextWindowExceeded)
    assert exc.status_code == 400
    assert "trae/gpt-6.3-astra" in exc.detail["error"]["message"]
    assert calls == []


def test_order_checks_overflow_after_cooldown_skip(monkeypatch, _quiet):
    """冷却中的候选先被跳过，不会被算成「超窗」；下面能装下的候选照常派发。"""
    _patch_order(monkeypatch)
    monkeypatch.setattr(fwd.cooldown_mod, "is_marked",
                        lambda p, m: p == "codex")
    calls: list = []
    state = _real_dispatch(monkeypatch, {"codex": 1000, "trae": 10000}, calls)
    body = _body(_chars_for(_BUDGET + 1))  # codex 880 装不下，trae 8800 装得下
    resp = _run_order(state, ["codex/gpt-6.3-astra", "trae/gpt-6.3-astra"], body)
    assert resp.status_code == 200
    assert [c[0] for c in calls] == ["trae"]
    reasons = [kw.get("reason") for ev, kw in _quiet if ev == "model_order_skip"]
    assert "cooldown" in reasons


def test_order_tight_window_clamped_by_upstream_500(monkeypatch, _quiet):
    """窄窗候选超窗被跳过、宽窗候选上游 500 → 最终报 500（不会被改成 400）。"""
    _patch_order(monkeypatch)
    calls: list = []
    state = _real_dispatch(
        monkeypatch, {"codex": 1000, "trae": None}, calls,
        fail={"trae": HTTPException(status_code=500, detail="boom")})
    body = _body(_chars_for(_BUDGET + 1))
    with pytest.raises(HTTPException) as ei:
        _run_order(state, ["codex/gpt-6.3-astra", "trae/gpt-6.3-astra"], body)
    assert ei.value.status_code == 500
    assert [c[0] for c in calls] == ["trae"]


def test_order_tight_window_skipped_even_if_upstream_would_truncate(
        monkeypatch, _quiet):
    """窄窗候选：换档层就判超窗跳过，绝不会被 guard 悄悄截断后发上去。

    「窗口」本身是确定的（渠道静态声明），换档层用 ``models()`` 同步判即可；
    ``_declared_window_overflow`` 与 ``truncate_body_for_window`` 共用同一个预算
    （``window_budget``），所以这里能直接断言「不截断、不派发」。
    """
    _patch_order(monkeypatch)

    async def fake_truncate(p, pid, m, body):
        return {**body, "messages": body["messages"][-1:]}

    monkeypatch.setattr(fwd, "_maybe_truncate_for_window", fake_truncate)
    calls: list = []
    state = _real_dispatch(monkeypatch, {"codex": 1000}, calls)
    with pytest.raises(HTTPException) as ei:
        _run_order(state, ["codex/gpt-6.3-astra"], _body(_chars_for(_BUDGET + 1)))
    assert isinstance(ei.value, fwd.ContextWindowExceeded)
    assert calls == []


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
