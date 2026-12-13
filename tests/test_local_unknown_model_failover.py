"""「本代理发现这条通道不认识这个模型」也必须换下一个候选。

起因（2026-12-09 用户报障）：选 ``minimax-m4`` 老是路由到
``raccoon/sn-minimax-m4`` 并报 ``400 raccoon 未知模型: sn-minimax-m4``。上游目录
里其实有这个模型，但 raccoon 的冷启动种子漏了它（已单独修种子止血）。真正的隐患
在换档逻辑：``RaccoonProvider._resolve_model`` 在**发请求前**抛的 400 被当成确定性
错误直接上抛，``model_order`` 里后面健康的 ``qoder/``、``trae/`` 一次都没被尝试。

这里锁三件事：
1. 本代理自抛的未知模型 400 → 换档；
2. 上游透传的 ``invalid_request_error``（请求体不合法等）→ 照旧上抛，不能被掩盖；
3. 同一通道里「认识的模型」不该被误判（message 与目录不一致时的兜底）。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse

from buddy_proxy.codebuddy_provider import forward as forward_mod
from buddy_proxy.codebuddy_provider.failover_rules import _exc_is_local_unknown_model


# ---------------------------------------------------------------------------
# 分类层：_exc_is_local_unknown_model 的边界
# ---------------------------------------------------------------------------

class _FakeProvider:
    """只实现 ``accepts_model``——与真实 provider 的判据同形（精确 id 匹配）。"""

    def __init__(self, known, provider_id="trae"):
        self.id = provider_id
        self._known = set(known)

    def accepts_model(self, model, aliases=True):
        return (model or "").strip() in self._known


class _RealRaccoon:
    """真 provider：用真实的 ``_resolve_model`` 判定认识哪些模型。"""

    id = "raccoon"

    def __init__(self, known):
        self._model_by_id = {k: {"id": k} for k in known}

    def accepts_model(self, model, aliases=True):
        want = (model or "").strip().removeprefix("raccoon/")
        return want in self._model_by_id


def _unknown_model_exc(message: str) -> HTTPException:
    return HTTPException(status_code=400, detail={"error": {
        "message": message, "type": "invalid_request_error"}})


def test_real_raccoon_unknown_model_is_failoverable():
    """现场原样：raccoon 种子缺 sn-minimax-m4 时抛的那条 400 要被认成「换档」。"""
    provider = _RealRaccoon({"sn-glm-5-3", "sn-qwen4-max"})
    exc = _unknown_model_exc(
        "raccoon 未知模型: sn-minimax-m4。已知模型：sn-glm-5-3、sn-qwen4-max"
        "（上游对未知模型会静默回落默认模型，故在此拦截）")
    assert exc.__cause__ is None
    assert _exc_is_local_unknown_model(exc, provider, "sn-minimax-m4") is True


def test_known_model_is_not_misclassified():
    """message 说未知、但目录其实认识 → 不换档（避免掩盖真的目录/message 漂移）。"""
    provider = _RealRaccoon({"sn-minimax-m4"})
    exc = _unknown_model_exc("raccoon 未知模型: sn-minimax-m4。")
    assert _exc_is_local_unknown_model(exc, provider, "sn-minimax-m4") is False


@pytest.mark.parametrize("message", [
    "antigravity 未知模型: gemini-x",
    "aistudio 未知模型: gemini-x；可用: a, b",
    "CodeArts 未知模型 gemini-x，请从 /v1/models 选择真实 model_id",
    "codex 未知模型: gemini-x",
    "kimi 未知模型: gemini-x",
    "copilot 未知模型: gemini-x；可用: a",
    "ark 未知模型: gemini-x；已配置: a",
])
def test_other_channels_unknown_model_phrases_are_recognised(message):
    """每个通道自己写的句式都要认得出——新增通道时补 marker，别只认 raccoon。"""
    provider = _FakeProvider({"other"})
    exc = _unknown_model_exc(message)
    assert _exc_is_local_unknown_model(exc, provider, "gemini-x") is True


def test_upstream_passthrough_400_is_not_failoverable():
    """上游透传的 invalid_request_error（无 cause 也合规形状）**不能**被换档。"""
    provider = _FakeProvider({"x"})
    exc = _unknown_model_exc(
        "Upstream API error (HTTP 400): invalid temperature")
    assert _exc_is_local_unknown_model(exc, provider, "x") is False


def test_exc_with_cause_is_not_failoverable():
    """带 __cause__ 的异常来自上游失败，不在本判定范围内。"""
    provider = _FakeProvider({"other"})
    exc = _unknown_model_exc("raccoon 未知模型: gemini-x。")
    try:
        try:
            raise ValueError("inner")
        except ValueError as e:
            raise exc from e
    except HTTPException as wrapped:
        exc = wrapped
    assert exc.__cause__ is not None
    assert _exc_is_local_unknown_model(exc, provider, "gemini-x") is False


def test_string_detail_is_not_failoverable():
    provider = _FakeProvider({"other"})
    exc = HTTPException(status_code=400, detail="raccoon 未知模型: gemini-x。")
    assert _exc_is_local_unknown_model(exc, provider, "gemini-x") is False


def test_malformed_shapes_do_not_crash():
    """detail / provider 形状异常时返回 False，不能抛（否则错误处理本身变 500）。"""
    exc = _unknown_model_exc("raccoon 未知模型: gemini-x。")
    for provider in (None, object()):
        assert _exc_is_local_unknown_model(exc, provider, "gemini-x") is False
    for detail in (None, [], "x", {"error": "not-a-dict"}, {"no_error": 1}):
        assert _exc_is_local_unknown_model(
            HTTPException(status_code=400, detail=detail), _FakeProvider(set()), "x"
        ) is False


# ---------------------------------------------------------------------------
# 换档层：_forward_with_order 在 dispatch 抛未知模型 400 时继续下一档
# ---------------------------------------------------------------------------

def _state_with(*providers):
    return SimpleNamespace(
        providers={p.id: p for p in providers},
        disabled_providers=set(), model_schedules={})


def _patch_cooldown(monkeypatch):
    monkeypatch.setattr(forward_mod.cooldown_mod, "is_marked", lambda *a: False)
    monkeypatch.setattr(forward_mod.cooldown_mod, "mark_failed",
                        lambda *a, **k: None)
    monkeypatch.setattr(forward_mod.cooldown_mod, "note_success", lambda *a, **k: None)
    monkeypatch.setattr(forward_mod, "_target_blocked", lambda *a: False)
    monkeypatch.setattr(forward_mod, "diagnostic", lambda *a, **k: None)


def test_order_fails_over_on_local_unknown_model(monkeypatch):
    """复现现场：raccoon 不认识 → 换到 trae → 成功。"""
    _patch_cooldown(monkeypatch)
    raccoon = _RealRaccoon({"sn-glm-5-3"})  # 缺 sn-minimax-m4
    trae = _FakeProvider({"sn-minimax-m4"})
    calls = []

    async def dispatch(state, provider_id, model, body, protocol, original,
                       *, strict_window=False, declared_window=None):
        calls.append(provider_id)
        if provider_id == "raccoon":
            # 模拟真实 provider 在发请求前做校验：不认识直接抛本代理 400
            raise _unknown_model_exc(f"raccoon 未知模型: {model}。已知模型：sn-glm-5-3")
        return JSONResponse({"ok": True, "via": provider_id})

    monkeypatch.setattr(forward_mod, "_dispatch_once", dispatch)
    state = _state_with(raccoon, trae)

    resp = asyncio.run(forward_mod._forward_with_order(
        state, "minimax-m4",
        ["raccoon/sn-minimax-m4", "trae/minimax-m4"],
        {"model": "minimax-m4"}, "openai", None))
    assert calls == ["raccoon", "trae"]
    assert resp.status_code == 200


def test_order_does_not_silently_swallow_upstream_bad_request(monkeypatch):
    """上游真的报参数错（不是本代理未知模型）→ 必须上抛，不能被掩盖成换档成功。"""
    _patch_cooldown(monkeypatch)
    raccoon = _RealRaccoon({"sn-minimax-m4"})
    trae = _FakeProvider({"sn-minimax-m4"})
    calls = []

    async def dispatch(state, provider_id, model, body, protocol, original,
                       *, strict_window=False, declared_window=None):
        calls.append(provider_id)
        raise _unknown_model_exc("Upstream API error (HTTP 400): invalid body")

    monkeypatch.setattr(forward_mod, "_dispatch_once", dispatch)
    state = _state_with(raccoon, trae)

    with pytest.raises(HTTPException) as ei:
        asyncio.run(forward_mod._forward_with_order(
            state, "minimax-m4",
            ["raccoon/sn-minimax-m4", "trae/minimax-m4"],
            {"model": "minimax-m4"}, "openai", None))
    assert ei.value.status_code == 400
    assert calls == ["raccoon"]  # 没换档，直接上抛
