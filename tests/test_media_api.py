"""``/v1/images/*`` 与 ``/v1/video_generations*`` 单测 —— 全离线。

锁定的契约：

1. **固定指向 MiniMax 官方**，凭据与 ``providers/minimax.py`` 共用
   （``MINIMAX_API_KEY`` / ``MINIMAX_BASE_URL``），不依赖 ``--minimax`` 通道开关。
2. **图片**：``prompt`` 必填 ≤32000；``n`` 1~10；``size`` 与
   ``aspect_ratio``/``area`` 互斥、面积/比例边界提前拦（省一次计费往返）；
   ``stream=true`` 仅允许 ``response_format=url``；上游 200 里的单张错误原样
   透传；错误码映射（422/402/429/401）与上游 4xx 透传；SSE 原样转发。
3. **图片编辑**：``images`` 1~16 张、允许多种写法；不把 ``disable_prompt_enhanced``
   带给上游（官方始终开启 prompt 增强）。
4. **视频**：v2 多模态 content 校验（必须有 text；纯文本 ratio 必填且不能
   adaptive；带图时不透传 ratio）；按模型校验 duration/resolution（H3 支持
   2K，其余 480P/768P；Max 5~15s）；创建→查询→删除路径与响应透传。
5. **测试不真调 MiniMax 媒体 API**（会产生费用），全部走 fake httpx。

运行：
    .venv/bin/python -m pytest tests/test_media_api.py -v
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest import mock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from buddy_proxy import __main__ as m
from buddy_proxy.core import state as st
from buddy_proxy.web import media_api


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("BUDDY_PROXY_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("MINIMAX_API_KEY", "test-minimax-key")
    monkeypatch.setenv("MINIMAX_BASE_URL", "https://api.minimax.test")


@pytest.fixture()
def client(monkeypatch):
    fake_state = SimpleNamespace(
        write_log=mock.MagicMock(), logger=mock.MagicMock(), json_logger=mock.MagicMock(),
        metrics=None, providers={}, runtime_info={}, client=mock.MagicMock(),
        mock_dir=None, started_at=0.0, enable_desensitize=False,
        enable_optimize_context=False, verbose_llm=False,
        ensure_auth=mock.MagicMock(), disabled_providers=set(),
    )
    monkeypatch.setattr(st, "proxy_state", fake_state)
    return TestClient(m.app)


_FAKE = {"calls": [], "response": None}


class _FakeAsyncClient:
    """最小 httpx.AsyncClient 替身：记录请求并按预定工厂回放响应。"""

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aclose(self):
        return None

    async def _call(self, method, url, *, json=None, headers=None, **kw):
        _FAKE["calls"].append({"method": method, "url": url, "json": json,
                               "headers": headers})
        return _FAKE["response"]()

    async def post(self, url, *, json=None, data=None, files=None, headers=None, **kw):
        return await self._call("POST", url, json=json, headers=headers)

    async def get(self, url, *, headers=None, **kw):
        return await self._call("GET", url, headers=headers)

    async def delete(self, url, *, headers=None, **kw):
        return await self._call("DELETE", url, headers=headers)

    def stream(self, method, url, *, json=None, headers=None, **kw):
        _FAKE["calls"].append({"method": method, "url": url, "json": json,
                               "headers": headers})

        class _Ctx:
            async def __aenter__(self_inner):
                return _FAKE["response"]()

            async def __aexit__(self_inner, *exc):
                return False

        return _Ctx()


def _install(monkeypatch, response_factory):
    _FAKE["calls"] = []
    _FAKE["response"] = response_factory
    monkeypatch.setattr(media_api.httpx, "AsyncClient", _FakeAsyncClient)


def _image_ok(n=1):
    return httpx.Response(200, json={
        "data": [{"url": f"https://cdn.example.com/out-{i}.jpg", "size": "2720x1536",
                  "revised_prompt": "an enhanced prompt"} for i in range(n)],
        "output_format": "jpeg",
        "usage": {"generated_images": n},
        "request_id": "req-1",
    })


def _video_task(status="succeeded", **extra):
    task = {"id": "task-1", "model": "MiniMax-H3", "status": status}
    task.update(extra)
    return {"task": task}


# ---------------------------------------------------------------------------
# 图片：文生图
# ---------------------------------------------------------------------------

def test_image_generations_posts_to_official_minimax(client, monkeypatch):
    _install(monkeypatch, _image_ok)
    r = client.post("/v1/images/generations", json={
        "prompt": "一只橘猫", "size": "2720x1536", "n": 2,
    })
    assert r.status_code == 200, r.text
    call = _FAKE["calls"][0]
    assert call["method"] == "POST"
    assert call["url"] == "https://api.minimax.test/v1/images/generations"
    assert call["headers"]["Authorization"] == "Bearer test-minimax-key"
    body = call["json"]
    assert body["model"] == "MiniMax-H3-Image"
    assert body["prompt"] == "一只橘猫"
    assert body["size"] == "2720x1536"
    assert body["n"] == 2
    assert body["response_format"] == "url"
    # 只传官方字段，不把未指定参数瞎带
    assert "aspect_ratio" not in body and "area" not in body
    resp = r.json()
    assert resp["data"][0]["url"] == "https://cdn.example.com/out-0.jpg"
    assert resp["output_format"] == "jpeg"


def test_image_generations_aspect_and_area_pass_through(client, monkeypatch):
    _install(monkeypatch, _image_ok)
    r = client.post("/v1/images/generations", json={
        "model": "MiniMax-H3-Image-Highspeed", "prompt": "x",
        "aspect_ratio": "16:9", "area": "2K",
    })
    assert r.status_code == 200
    body = _FAKE["calls"][0]["json"]
    assert body["model"] == "MiniMax-H3-Image-Highspeed"
    assert body["aspect_ratio"] == "16:9"
    assert body["area"] == "2K"
    assert "size" not in body


def test_image_generations_rejects_bad_inputs_without_calling_upstream(client, monkeypatch):
    _install(monkeypatch, _image_ok)
    bad = [
        {},                                                    # prompt 缺失
        {"prompt": "   "},                                     # 空白 prompt
        {"prompt": "x" * (media_api.MAX_IMAGE_PROMPT_CHARS + 1)},
        {"prompt": "x", "n": 0},
        {"prompt": "x", "n": 11},
        {"prompt": "x", "n": "abc"},
        {"prompt": "x", "model": "image-01"},                  # 非 H3 图片模型
        {"prompt": "x", "size": "1024"},                       # 格式非法
        {"prompt": "x", "size": "100x100"},                    # 面积过小
        {"prompt": "x", "size": "100000x100000"},              # 面积过大
        {"prompt": "x", "size": "3000x500"},                   # 比例超 3:1
        {"prompt": "x", "size": "2720x1536", "aspect_ratio": "16:9"},  # 二选一
        {"prompt": "x", "size": "2720x1536", "area": "2K"},    # 二选一
        {"prompt": "x", "aspect_ratio": "abc"},
        {"prompt": "x", "aspect_ratio": "4:1"},                # 比例超界
        {"prompt": "x", "area": "8K"},
        {"prompt": "x", "response_format": "b64"},             # 非法格式
        {"prompt": "x", "stream": True, "response_format": "b64_json"},
        {"prompt": "x", "disable_prompt_enhanced": True},      # 缺固定尺寸/比例
        {"prompt": "x", "disable_prompt_enhanced": True, "aspect_ratio": "auto"},
    ]
    for payload in bad:
        r = client.post("/v1/images/generations", json=payload)
        assert r.status_code == 400, f"{payload!r} 应 400，实际 {r.status_code}: {r.text}"
    assert _FAKE["calls"] == [], "校验失败不应打上游（会白花钱）"


def test_image_generations_disable_prompt_enhanced_with_fixed_size_ok(client, monkeypatch):
    _install(monkeypatch, _image_ok)
    r = client.post("/v1/images/generations", json={
        "prompt": "x", "size": "2048x2048", "disable_prompt_enhanced": True,
    })
    assert r.status_code == 200
    assert _FAKE["calls"][0]["json"]["disable_prompt_enhanced"] is True


def test_image_generations_size_auto_is_not_forwarded_as_dimension(client, monkeypatch):
    _install(monkeypatch, _image_ok)
    r = client.post("/v1/images/generations", json={
        "prompt": "x", "size": "auto", "aspect_ratio": "1:1", "area": "2K",
    })
    assert r.status_code == 200
    body = _FAKE["calls"][0]["json"]
    assert body["aspect_ratio"] == "1:1" and body["area"] == "2K"


def test_image_generations_passes_partial_errors_through(client, monkeypatch):
    """单张失败仍在 data 里带 error，整体 200——不能把这种响应当失败吞掉。"""
    _install(monkeypatch, lambda: httpx.Response(200, json={
        "data": [
            {"url": "https://cdn.example.com/out-0.jpg", "size": "2720x1536"},
            {"error": {"code": "1027", "message": "output image failed content safety check"}},
        ],
        "output_format": "jpeg",
        "usage": {"generated_images": 1},
    }))
    r = client.post("/v1/images/generations", json={"prompt": "x", "n": 2})
    assert r.status_code == 200
    items = r.json()["data"]
    assert items[0]["url"]
    assert items[1]["error"]["code"] == "1027"


@pytest.mark.parametrize(("upstream_status", "payload", "want"), [
    (200, {"base_resp": {"status_code": 1004, "status_msg": "invalid key"}}, 401),
    (200, {"base_resp": {"status_code": 1008, "status_msg": "balance"}}, 402),
    (200, {"base_resp": {"status_code": 1002, "status_msg": "rate limit"}}, 429),
    (429, {"error": {"type": "rate_limit_error", "code": 1002, "message": "too fast"}}, 429),
    (402, {"error": {"type": "insufficient_balance", "code": 1008, "message": "no money"}}, 402),
    (422, {"error": {"type": "content_safety", "code": 1027, "message": "unsafe"}}, 422),
    (400, {"error": {"type": "invalid_request_error", "code": 2013, "message": "bad"}}, 400),
    (401, {"error": {"type": "authentication_error", "code": 2049, "message": "bad key"}}, 401),
    (500, {"error": {"type": "server_error", "code": 1000, "message": "oops"}}, 502),
    (404, {"error": {"type": "not_found", "message": "no such model"}}, 404),
])
def test_image_generations_maps_upstream_errors(client, monkeypatch, upstream_status, payload, want):
    _install(monkeypatch, lambda: httpx.Response(upstream_status, json=payload))
    r = client.post("/v1/images/generations", json={"prompt": "x"})
    assert r.status_code == want, r.text
    err = r.json()["error"]
    assert isinstance(err.get("message"), str) and err["message"]


def test_image_generations_stream_relays_sse(client, monkeypatch):
    events = [
        b'event: image_generation.partial_succeeded\n'
        b'data: {"type":"image_generation.partial_succeeded","image_index":0,'
        b'"url":"https://cdn.example.com/a.jpg"}\n\n',
        b'event: image_generation.completed\n'
        b'data: {"type":"image_generation.completed","usage":{"generated_images":1}}\n\n',
    ]

    class _StreamResp:
        status_code = 200

        def __init__(self):
            self.closed = False

        async def aiter_raw(self):
            for e in events:
                yield e

        async def aclose(self):
            self.closed = True

    class _Cli(_FakeAsyncClient):
        def stream(self, method, url, *, json=None, headers=None, **kw):
            _FAKE["calls"].append({"method": method, "url": url, "json": json,
                                   "headers": headers})

            class _Ctx:
                async def __aenter__(self_inner):
                    return _StreamResp()

                async def __aexit__(self_inner, *exc):
                    return False

            return _Ctx()

    _FAKE["calls"] = []
    monkeypatch.setattr(media_api.httpx, "AsyncClient", _Cli)
    r = client.post("/v1/images/generations", json={"prompt": "x", "n": 1, "stream": True})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert b"partial_succeeded" in r.content
    assert b"completed" in r.content
    call = _FAKE["calls"][0]
    assert call["json"]["stream"] is True
    assert call["headers"]["Accept"] == "text/event-stream"


def test_image_generations_stream_error_returns_json(client, monkeypatch):
    """流式请求在出流前就失败时回普通 JSON 错误，不能伪装成 SSE 200。"""

    class _Resp:
        status_code = 402

        async def aread(self):
            return json.dumps({"error": {"code": 1008, "message": "no balance"}}).encode()

    class _Cli(_FakeAsyncClient):
        def stream(self, method, url, *, json=None, headers=None, **kw):
            _FAKE["calls"].append({"method": method, "url": url, "json": json,
                                   "headers": headers})

            class _Ctx:
                async def __aenter__(self_inner):
                    return _Resp()

                async def __aexit__(self_inner, *exc):
                    return False

            return _Ctx()

    monkeypatch.setattr(media_api.httpx, "AsyncClient", _Cli)
    r = client.post("/v1/images/generations", json={"prompt": "x", "stream": True})
    assert r.status_code == 402
    assert r.json()["error"]["message"] == "no balance"


def test_image_generations_missing_key_returns_401(client, monkeypatch):
    monkeypatch.setattr(media_api, "resolve_api_key", lambda: "")
    _install(monkeypatch, _image_ok)
    r = client.post("/v1/images/generations", json={"prompt": "x"})
    assert r.status_code == 401
    err = r.json()["detail"]["error"]
    assert err["type"] == "authentication_error"
    assert "MINIMAX_API_KEY" in err["message"]
    assert _FAKE["calls"] == []


def test_image_generations_timeout_maps_504(client, monkeypatch):
    def _timeout():
        raise httpx.ReadTimeout("slow")

    _install(monkeypatch, _timeout)
    r = client.post("/v1/images/generations", json={"prompt": "x"})
    assert r.status_code == 504


# ---------------------------------------------------------------------------
# 图片编辑
# ---------------------------------------------------------------------------

def test_image_edits_posts_images_and_drops_disable_prompt_enhanced(client, monkeypatch):
    _install(monkeypatch, _image_ok)
    r = client.post("/v1/images/edits", json={
        "prompt": "把图1里的猫换成图2里的柴犬",
        "images": [
            {"image_url": "https://example.com/cat.jpg"},
            {"image_url": "data:image/png;base64,AAAA"},
            "mm_file://file-123",
        ],
        "disable_prompt_enhanced": True,
        "size": "auto", "aspect_ratio": "1:1",
    })
    assert r.status_code == 200, r.text
    call = _FAKE["calls"][0]
    assert call["url"] == "https://api.minimax.test/v1/images/edits"
    body = call["json"]
    assert body["model"] == "MiniMax-H3-Image"
    assert [i["image_url"] for i in body["images"]] == [
        "https://example.com/cat.jpg", "data:image/png;base64,AAAA", "mm_file://file-123",
    ]
    assert "disable_prompt_enhanced" not in body, "图片编辑始终开启 prompt 增强，不接受该字段"


def test_image_edits_requires_1_to_16_images(client, monkeypatch):
    _install(monkeypatch, _image_ok)
    for payload in (
        {"prompt": "x"},
        {"prompt": "x", "images": []},
        {"prompt": "x", "images": [{"image_url": ""}]},
        {"prompt": "x", "images": "https://a/b.png"},
        {"prompt": "x", "images": [{"image_url": f"https://a/{i}.png"}
                                   for i in range(17)]},
    ):
        r = client.post("/v1/images/edits", json=payload)
        assert r.status_code == 400, f"{payload!r}: {r.status_code} {r.text}"
    assert _FAKE["calls"] == []


# ---------------------------------------------------------------------------
# 视频
# ---------------------------------------------------------------------------

def test_video_create_text_to_video(client, monkeypatch):
    _install(monkeypatch, lambda: httpx.Response(200, json={"task_id": "task-1"}))
    r = client.post("/v1/video_generations", json={
        "model": "MiniMax-H3",
        "content": [{"type": "text", "text": "镜头拍摄一个女性坐在咖啡馆里"}],
        "duration": 5, "resolution": "2K", "ratio": "16:9", "generate_audio": False,
    })
    assert r.status_code == 200, r.text
    assert r.json() == {"task_id": "task-1"}
    call = _FAKE["calls"][0]
    assert call["url"] == "https://api.minimax.test/v2/video_generation"
    assert call["headers"]["Authorization"] == "Bearer test-minimax-key"
    body = call["json"]
    assert body["model"] == "MiniMax-H3"
    assert body["content"][0]["text"].startswith("镜头")
    assert body["duration"] == 5
    assert body["resolution"] == "2K"
    assert body["ratio"] == "16:9"
    assert body["generate_audio"] is False


def test_video_create_i2v_drops_ratio(client, monkeypatch):
    _install(monkeypatch, lambda: httpx.Response(200, json={"task_id": "task-2"}))
    r = client.post("/v1/video_generations", json={
        "model": "MiniMax-H3",
        "content": [
            {"type": "text", "text": "跳舞"},
            {"type": "image_url", "image_url": {"url": "https://x/first.png"},
             "role": "first_frame"},
        ],
        "duration": 5, "resolution": "2K", "ratio": "16:9",
    })
    assert r.status_code == 200, r.text
    body = _FAKE["calls"][0]["json"]
    assert "ratio" not in body, "带图输入宽高比由素材决定，不能传固定 ratio"


@pytest.mark.parametrize(("model", "duration", "resolution"), [
    ("MiniMax-H3-Highspeed", 4, "480P"),
    ("MiniMax-H3-Lite", 15, "768P"),
    ("MiniMax-H3-Max", 5, "480P"),
    ("MiniMax-H3-Max", 15, "768P"),
])
def test_video_create_model_specs_ok(client, monkeypatch, model, duration, resolution):
    _install(monkeypatch, lambda: httpx.Response(200, json={"task_id": "t"}))
    r = client.post("/v1/video_generations", json={
        "model": model, "content": [{"type": "text", "text": "x"}],
        "duration": duration, "resolution": resolution, "ratio": "16:9",
    })
    assert r.status_code == 200, r.text
    body = _FAKE["calls"][0]["json"]
    assert body["model"] == model
    assert body["duration"] == duration
    assert body["resolution"] == resolution


@pytest.mark.parametrize("payload", [
    {},                                                       # 缺 content
    {"content": []},
    {"content": [{"type": "text", "text": "   "}]},           # 无有效 text
    {"content": [{"type": "text", "text": "x"}]},             # 缺 ratio
    {"content": [{"type": "text", "text": "x"}], "ratio": "adaptive"},  # t2va 不能 adaptive
    {"model": "MiniMax-H3-Max", "content": [{"type": "text", "text": "x"}],
     "ratio": "16:9", "duration": 4},                         # Max 最短 5s
    {"model": "MiniMax-H3-Lite", "content": [{"type": "text", "text": "x"}],
     "ratio": "16:09", "duration": 3},                        # 时长 < 4
    {"model": "MiniMax-H3-Highspeed", "content": [{"type": "text", "text": "x"}],
     "ratio": "16:9", "duration": 5, "resolution": "2K"},     # Highspeed 不支持 2K
    {"model": "MiniMax-H3", "content": [{"type": "text", "text": "x"}],
     "ratio": "16:9", "duration": 5, "resolution": "480P"},   # H3 不支持 480P
    {"model": "MiniMax-H3", "content": [{"type": "text", "text": "x"}],
     "ratio": "16:9", "duration": 5, "resolution": "4K"},
    {"model": "MiniMax-H3", "content": [{"type": "text", "text": "x"}],
     "ratio": "16:9", "duration": "five"},
    {"model": "MiniMax-H3", "content": [{"type": "text", "text": "x"}],
     "ratio": "16:9", "duration": 5, "generate_audio": "yes"},
    {"model": "MiniMax-Hailuo-02", "content": [{"type": "text", "text": "x"}],
     "ratio": "16:9"},                                        # 非 H3 系列
    {"model": "MiniMax-H3", "content": [{"type": "audio_url"}],
     "ratio": "16:9"},                                        # 缺 url
    {"model": "MiniMax-H3", "content": [{"type": "unknown", "text": "x"}],
     "ratio": "16:9"},
    {"model": "MiniMax-H3", "content": [{"type": "text", "text": "x" * 7001}],
     "ratio": "16:9"},
])
def test_video_create_rejects_bad_inputs(client, monkeypatch, payload):
    _install(monkeypatch, lambda: httpx.Response(200, json={"task_id": "t"}))
    r = client.post("/v1/video_generations", json=payload)
    assert r.status_code == 400, f"{payload!r} 应 400，实际 {r.status_code}: {r.text}"
    assert _FAKE["calls"] == [], "校验失败不应打上游"


def test_video_create_query_delete_paths(client, monkeypatch):
    _install(monkeypatch, lambda: httpx.Response(200, json=_video_task()))
    r = client.get("/v1/video_generations/task-1")
    assert r.status_code == 200, r.text
    assert r.json()["task"]["status"] == "succeeded"
    call = _FAKE["calls"][0]
    assert call["method"] == "GET"
    assert call["url"] == "https://api.minimax.test/v2/query/video_generation/task-1"
    assert call["headers"]["Authorization"] == "Bearer test-minimax-key"

    _install(monkeypatch, lambda: httpx.Response(200, json={"action": "deleted"}))
    r = client.delete("/v1/video_generations/task-1")
    assert r.status_code == 200, r.text
    assert r.json() == {"action": "deleted"}
    call = _FAKE["calls"][0]
    assert call["method"] == "DELETE"
    assert call["url"] == "https://api.minimax.test/v2/video_generation/task-1"


def test_video_delete_empty_body_returns_ok(client, monkeypatch):
    _install(monkeypatch, lambda: httpx.Response(204))
    r = client.delete("/v1/video_generations/task-1")
    assert r.status_code == 200
    assert r.json() == {"ok": True}


def test_video_query_rejects_bad_task_id(client, monkeypatch):
    _install(monkeypatch, lambda: httpx.Response(200, json=_video_task()))
    for bad in ("..", "a b", "x" * 200, "bad$id"):
        r = client.get(f"/v1/video_generations/{bad}")
        assert r.status_code in (400, 404), f"{bad!r}: {r.status_code}"
        r = client.delete(f"/v1/video_generations/{bad}")
        assert r.status_code in (400, 404), f"{bad!r}: {r.status_code}"
    assert _FAKE["calls"] == []


def test_video_query_maps_upstream_errors(client, monkeypatch):
    _install(monkeypatch, lambda: httpx.Response(
        404, json={"error": {"code": 2022, "message": "task not found"}}))
    r = client.get("/v1/video_generations/task-1")
    assert r.status_code == 400
    assert r.json()["error"]["message"] == "task not found"


def test_video_create_missing_key_returns_401(client, monkeypatch):
    monkeypatch.setattr(media_api, "resolve_api_key", lambda: "")
    _install(monkeypatch, lambda: httpx.Response(200, json={"task_id": "t"}))
    r = client.post("/v1/video_generations", json={
        "content": [{"type": "text", "text": "x"}], "ratio": "16:9",
    })
    assert r.status_code == 401
    assert _FAKE["calls"] == []


def test_video_create_upstream_timeout_504(client, monkeypatch):
    def _timeout():
        raise httpx.ConnectTimeout("slow")

    _install(monkeypatch, _timeout)
    r = client.post("/v1/video_generations", json={
        "content": [{"type": "text", "text": "x"}], "ratio": "16:9",
    })
    assert r.status_code == 504


# ---------------------------------------------------------------------------
# health / 路由注册
# ---------------------------------------------------------------------------

def test_media_routes_registered_on_main_app():
    paths = {getattr(route, "path", "") for route in m.app.routes}
    assert "/v1/images/generations" in paths
    assert "/v1/images/edits" in paths
    assert "/v1/video_generations" in paths
    assert "/v1/video_generations/{task_id}" in paths


def test_health_exposes_media_status(client):
    body = client.get("/health").json()
    media = body["media"]
    assert media["configured"] is True
    assert media["base_url"] == "https://api.minimax.test"
    assert media["image_model"] == "MiniMax-H3-Image"
    assert media["video_model"] == "MiniMax-H3"
    assert "MiniMax-H3-Image-Highspeed" in media["image_models"]
    assert "MiniMax-H3-Max" in media["video_models"]


def test_media_status_reports_unconfigured(monkeypatch):
    monkeypatch.setattr(media_api, "resolve_api_key", lambda: "")
    status = media_api._media_status()
    assert status["configured"] is False
