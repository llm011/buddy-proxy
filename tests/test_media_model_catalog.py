"""媒体模型在目录里的 ``type`` 标记 —— 全通道汇总页发现模型的唯一依据。

背景：管理页「🖼️ 图片生成 / 🎬 视频生成」两个 tab 要从 ``/ui/api/models``
汇总全网关的图片/视频模型。它们分布在不同通道：

- codex：``gpt-image-*``（``image_models.json``，``type=image``）
- antigravity：``gemini-3.1-flash-image``（``models.json``，本次补 ``type=image``）
- loomy：上游目录 ``type=image/video``（``to_openai_model`` 已带）
- runninghub：``_BUILTIN_MODELS``（本次补 ``type=image/video``）

而 ``/ui/api/models`` 的 ``_provider_models`` 之前只挑固定字段，把 ``type`` 与
``description`` 丢了，导致前端拿到的每条模型 ``type`` 都是 ``None``——媒体模型
既发现不了也分不清图/视频。这里锁死「每个上游模型带 type → 经过 models_api
仍然带 type」。
"""
from __future__ import annotations

import os
from types import SimpleNamespace
from unittest import mock

import pytest
from fastapi.testclient import TestClient

from buddy_proxy import __main__ as m
from buddy_proxy.antigravity.provider import AntigravityProvider
from buddy_proxy.core import state as st
from buddy_proxy.runninghub.provider import RunningHubProvider
from buddy_proxy.web.ui.models_api import _provider_models


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("BUDDY_PROXY_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("ANTIGRAVITY_OAUTH_JSON", str(tmp_path / "ag.json"))
    state = SimpleNamespace(
        providers={
            "runninghub": RunningHubProvider(),
            "antigravity": AntigravityProvider(),
        },
        write_log=mock.MagicMock(), logger=mock.MagicMock(),
        json_logger=mock.MagicMock(), metrics=None, runtime_info={},
        client=mock.MagicMock(), mock_dir=None, started_at=0.0,
        enable_desensitize=False, enable_optimize_context=False,
        verbose_llm=False, ensure_auth=mock.MagicMock(),
        disabled_providers=set(),
    )
    monkeypatch.setattr(st, "proxy_state", state)
    return TestClient(m.app)


def test_runninghub_builtin_models_carry_media_type():
    by_id = {x["id"]: x for x in RunningHubProvider().models()}
    assert by_id["runninghub/text-to-image"]["type"] == "image"
    assert by_id["runninghub/text-to-video"]["type"] == "video"
    assert by_id["runninghub/seedance-2.5"]["type"] == "video"


def test_antigravity_models_carry_image_type():
    by_id = {x["id"]: x for x in AntigravityProvider().models()}
    assert by_id["gemini-3.1-flash-image"]["type"] == "image"
    # 普通对话模型不带 type，前端才能按 ``type === 'image'`` 过滤而不误伤
    assert "type" not in by_id["gemini-3.8-flash"]


def test_provider_models_preserves_type_and_description():
    class _MediaProvider:
        id = "mediaprov"

        def models(self):
            return [
                {"id": "mediaprov/pic", "description": "画图模型", "type": "image"},
                {"id": "mediaprov/clip", "description": "视频模型", "type": "video"},
                {"id": "mediaprov/chat", "description": "对话模型"},
            ]

    rows = {r["id"]: r for r in _provider_models(_MediaProvider())}
    assert rows["mediaprov/pic"]["type"] == "image"
    assert rows["mediaprov/pic"]["description"] == "画图模型"
    assert rows["mediaprov/clip"]["type"] == "video"
    assert rows["mediaprov/chat"]["type"] is None
    assert rows["mediaprov/chat"]["description"] == "对话模型"


def test_provider_models_tolerates_string_and_garbage_entries():
    """_provider_models 与 /ui/api/models/refresh 同口径：str 当模型名，其它跳过。"""

    class _DirtyProvider:
        id = "dirtyprov"

        def models(self):
            return [
                {"id": "dirtyprov/plain", "description": "正常条目"},
                "dirtyprov/str-model",
                42,
                None,
            ]

    rows = _provider_models(_DirtyProvider())
    ids = [r["id"] for r in rows]
    assert "dirtyprov/str-model" in ids or "str-model" in ids, rows
    assert len(rows) == 2, rows


def test_ui_models_exposes_type_for_media_models(client):
    groups = {g["id"]: g for g in client.get("/ui/api/models").json()["groups"]}
    rh = {x["id"]: x for x in groups["runninghub"]["models"]}
    assert rh["runninghub/text-to-image"]["type"] == "image"
    assert rh["runninghub/text-to-video"]["type"] == "video"
    assert rh["runninghub/seedance-2.5"]["type"] == "video"
    # description 为空是预期：runninghub 内置模型没有 description，
    # 前端用 id 兜底显示名称；这里只锁 type 透传即可。
    assert rh["runninghub/text-to-image"].get("description") is None

    ag = {x["id"]: x for x in groups["antigravity"]["models"]}
    assert ag["gemini-3.1-flash-image"]["type"] == "image"
    assert ag["gemini-3.8-flash"]["type"] is None


def test_v1_models_exposes_image_and_video_type(client):
    rows = {x["id"]: x for x in client.get("/v1/models").json()["data"]}
    # /v1/models 按裸名聚合（去掉通道前缀），type 必须跟着聚合保留下来
    assert rows["text-to-image"]["type"] == "image"
    assert rows["text-to-video"]["type"] == "video"
    assert rows["seedance-2.5"]["type"] == "video"
    assert rows["gemini-3.1-flash-image"]["type"] == "image"
    # 普通对话模型不输出 type 字段（保持原有形状）
    assert "type" not in rows["gemini-3.8-flash"]
