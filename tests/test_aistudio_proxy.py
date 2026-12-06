"""``aistudio`` 注册壳与实际路由：前缀走 AI Studio，裸名绝不。

上一版踩的坑：``accepts_model`` 写的是「只认 ``aistudio/`` 前缀」，但基类
:meth:`BaseProvider.models` 还会给每个模型补一条**裸名别名**（见
``providers/base.py`` 里 ``"aliases": [m["id"]]``），而 ``_resolve_auto`` 的
精确轮会比对 ``model in m.get("aliases", [])``。于是裸名 ``gemini-4-hydrogen``
第一轮就被 ``aistudio`` 认走——**计费通道静默接管了裸名**。

这里不 mock 路由：直接建真实的 provider 集合调 ``forward_chat``，断言请求落
在哪个 provider 上、body 里的 model 是什么。改回旧形状时这几条会红。
"""

from __future__ import annotations

import asyncio

import time
from types import SimpleNamespace
from unittest import mock

import pytest
from fastapi.responses import JSONResponse

from buddy_proxy.aistudio_proxy import AIStudioProvider
from buddy_proxy.codebuddy_provider.forward import forward_chat
from buddy_proxy.core import state as st
from buddy_proxy.core.metrics import MetricsCollector
from buddy_proxy.providers.base import BaseProvider


class _Recorder(BaseProvider):
    """记录被谁接走、拿到了什么 model；不碰网络。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def accepts_model(self, model: str, aliases: bool = True) -> bool:
        return any(m["id"] == model for m in self.models())

    def ensure_auth(self) -> None:
        return None

    async def forward(self, body, protocol, original=None):
        self.calls.append({"model": body.get("model"), "protocol": protocol})
        return JSONResponse({"ok": True})

    def models(self):
        return []


class _AntigravityLike(_Recorder):
    """与 antigravity 一致：暴露裸名 ``gemini-4-*``。"""

    id = "antigravity"
    name = "Antigravity"

    def models(self):
        return [
            {"id": "gemini-4-hydrogen", "object": "model", "created": 0,
             "owned_by": self.id},
        ]


def _state(providers):
    return SimpleNamespace(
        client=mock.MagicMock(),
        providers=providers,
        default_provider="codebuddy",
        default_model=None,
        disabled_models=set(),
        disabled_providers=set(),
        model_schedules={},
        model_order={},
        enable_desensitize=False,
        enable_optimize_context=False,
        metrics=MetricsCollector(None),
        write_log=mock.MagicMock(),
        ensure_auth=mock.MagicMock(),
        logger=mock.MagicMock(),
        json_logger=mock.MagicMock(),
        runtime_info={},
        started_at=time.time(),
    )


@pytest.fixture()
def routed(monkeypatch, tmp_path):
    monkeypatch.setenv("BUDDY_PROXY_SETTINGS", str(tmp_path / "settings.json"))
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    ai = AIStudioProvider()
    anti = _AntigravityLike()
    state = _state({"aistudio": ai, "antigravity": anti})
    # forward.py 是 ``from ... import get_state``，必须打在它自己的模块上
    monkeypatch.setattr(st, "proxy_state", state)
    return ai, anti, state


async def _bare_name_goes_to_antigravity(routed):
    ai, anti, _ = routed
    resp = await forward_chat(
        {"model": "gemini-4-hydrogen", "messages": [{"role": "user", "content": "hi"}]},
        "openai",
    )
    assert resp.status_code == 200
    assert anti.calls == [{"model": "gemini-4-hydrogen", "protocol": "openai"}], (
        "裸名必须归 antigravity；被 aistudio 接走就是计费通道静默改道"
    )
    assert ai.calls == []


def test_bare_model_name_never_routes_to_aistudio(routed):
    ai, anti, _ = routed
    hit = mock.Mock(side_effect=AssertionError("裸名被 aistudio 接走了"))
    with mock.patch.object(type(ai), "forward", hit):
        resp = asyncio.run(forward_chat(
            {"model": "gemini-4-hydrogen",
             "messages": [{"role": "user", "content": "hi"}]},
            "openai",
        ))
    assert resp.status_code == 200
    assert anti.calls == [{"model": "gemini-4-hydrogen", "protocol": "openai"}], (
        "裸名必须归 antigravity；被 aistudio 接走就是计费通道静默改道"
    )
    assert not hit.called


def test_prefixed_model_routes_to_aistudio_and_strips_prefix(routed):
    ai, anti, _ = routed
    seen: list[str] = []

    async def fake_forward(self, body, protocol, original=None):
        seen.append(body["model"])
        return JSONResponse({"ok": True})

    with mock.patch.object(type(ai), "forward", fake_forward):
        asyncio.run(forward_chat(
            {"model": "aistudio/gemini-4-hydrogen",
             "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8},
            "openai",
        ))
    assert seen == ["gemini-4-hydrogen"], "前缀必须在派发前剥掉"
    assert anti.calls == []


def test_aistudio_models_do_not_advertise_bare_aliases():
    """``models()`` 里的条目不能带 ``aliases``，否则 _resolve_auto 又会认裸名。"""
    ai = AIStudioProvider()
    for entry in ai.models():
        assert entry["id"].startswith("aistudio/")
        assert not entry.get("aliases"), f"{entry['id']} 不应登记裸名别名"


def test_accepts_model_rejects_bare_and_unknown():
    ai = AIStudioProvider()
    assert ai.accepts_model("aistudio/gemini-4-carbon")
    assert not ai.accepts_model("gemini-4-carbon")
    # 前缀 + 空名字只是「格式对、模型不存在」：认领后由 forward 里的
    # _upstream_model 明确 400，不会静默掉进兜底通道。
    assert ai.accepts_model("aistudio/gemini-9-unknown")
    assert not ai.accepts_model("aistudio/")


def test_unknown_prefixed_model_is_400_not_silent_fallback(monkeypatch, tmp_path):
    """未知模型必须 400，不能掉进兜底通道被上游拒成别的东西。

    要显式给 key：``forward`` 先 ``ensure_auth``，没 key 会先抛 401，这条就
    测不到「未知模型 400」了（本机 shell 有 GEMINI_API_KEY 时能过，CI 没有）。
    """
    from fastapi import HTTPException

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("BUDDY_PROXY_SETTINGS", str(tmp_path / "settings.json"))
    ai = AIStudioProvider()
    with pytest.raises(HTTPException) as exc:
        asyncio.run(ai.forward({"model": "nope", "messages": []}, "openai"))
    assert exc.value.status_code == 400
