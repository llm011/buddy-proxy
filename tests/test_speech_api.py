"""``/v1/audio/speech``（TTS）与 ``/v1/audio/transcriptions``（ASR）单测 —— 全离线。

锁定的契约：

1. **固定指向 MiniMax 官方**，凭据与 ``providers/minimax.py`` 共用
   （``MINIMAX_API_KEY`` / ``MINIMAX_BASE_URL``），不依赖 ``--minimax`` 通道开关。
2. **TTS**：请求体 ``input`` 必填且 <10000 字符；``voice``/``speed``/``emotion``
   被编进 ``voice_setting``，``response_format`` 编进 ``audio_setting.format``；
   上游 hex 音频被 decode 成真字节直接回给客户端（``Content-Type`` 按格式 +
   ``X-Buddy-Audio-Format`` 头）；``base_resp.status_code != 0`` 转成清晰 HTTP 错误。
3. **ASR**：multipart ``file`` 原样转成上游 multipart；``language`` 放**请求头**
   而不是表单；``json`` 回 ``{"text","duration"}``；``srt``/``vtt`` 文本透传；
   ``stream=true`` 走 SSE 转发。

运行：
    .venv/bin/python -m pytest tests/test_speech_api.py -v
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest import mock

import httpx
import pytest
from fastapi.testclient import TestClient

from buddy_proxy import __main__ as m
from buddy_proxy.core import state as st
from buddy_proxy.web import speech_api

FAKE_AUDIO = b"ID3-fake-mp3-bytes"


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

    async def post(self, url, *, json=None, data=None, files=None, headers=None, **kw):
        _FAKE["calls"].append({"url": url, "json": json, "data": data,
                               "files": files, "headers": headers})
        return _FAKE["response"]()


class _FakeStreamCtx:
    """用于 stream=True 分支：``client.stream(...)`` 返回异步上下文管理器。"""

    def __init__(self, chunks):
        self._chunks = chunks

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_raw(self):
        for c in self._chunks:
            yield c


def _install(monkeypatch, response_factory):
    _FAKE["calls"] = []
    _FAKE["response"] = response_factory
    monkeypatch.setattr(speech_api.httpx, "AsyncClient", _FakeAsyncClient)


def _tts_ok(audio: bytes = FAKE_AUDIO, **extra_info):
    return httpx.Response(200, json={
        "data": {"audio": audio.hex(), "status": 2},
        "extra_info": {"audio_length": 1234, "audio_format": "mp3", **extra_info},
        "base_resp": {"status_code": 0, "status_msg": "success"},
    })


# ---------------------------------------------------------------------------
# TTS
# ---------------------------------------------------------------------------

def test_tts_hits_official_url_with_bearer_key(client, monkeypatch):
    _install(monkeypatch, lambda: _tts_ok())
    r = client.post("/v1/audio/speech", json={"input": "你好世界"})
    assert r.status_code == 200
    call = _FAKE["calls"][0]
    assert call["url"] == "https://api.minimax.test/v1/t2a_v2"
    assert call["headers"]["Authorization"] == "Bearer test-minimax-key"
    body = call["json"]
    assert body["text"] == "你好世界"
    assert body["model"] == "speech-2.8-hd"
    assert body["stream"] is False
    assert body["voice_setting"]["voice_id"] == "male-qn-qingse"
    assert body["audio_setting"] == {"format": "mp3", "sample_rate": 32000,
                                     "bitrate": 128000, "channel": 1}


def test_tts_returns_raw_audio_bytes_with_content_type(client, monkeypatch):
    _install(monkeypatch, lambda: _tts_ok())
    r = client.post("/v1/audio/speech", json={"input": "hi"})
    assert r.status_code == 200
    assert r.content == FAKE_AUDIO
    assert r.headers["content-type"].startswith("audio/mpeg")
    assert r.headers["x-buddy-audio-format"] == "mp3"


def test_tts_maps_voice_speed_emotion_and_format(client, monkeypatch):
    _install(monkeypatch, lambda: _tts_ok())
    r = client.post("/v1/audio/speech", json={
        "input": "hello", "voice": "female-shaonv", "speed": 1.5,
        "emotion": "happy", "response_format": "wav", "model": "speech-2.8-turbo"})
    assert r.status_code == 200
    body = _FAKE["calls"][0]["json"]
    assert body["model"] == "speech-2.8-turbo"
    vs = body["voice_setting"]
    assert vs["voice_id"] == "female-shaonv"
    assert vs["speed"] == 1.5
    assert vs["emotion"] == "happy"
    assert body["audio_setting"]["format"] == "wav"
    assert r.headers["x-buddy-audio-format"] == "wav"


def test_tts_voice_setting_overrides_top_level(client, monkeypatch):
    """显式 voice_setting 优先：高级用户能传官方完整参数。"""
    _install(monkeypatch, lambda: _tts_ok())
    client.post("/v1/audio/speech", json={
        "input": "hi", "voice": "x", "speed": 1.0,
        "voice_setting": {"voice_id": "official_voice", "speed": 2.0}})
    vs = _FAKE["calls"][0]["json"]["voice_setting"]
    assert vs["voice_id"] == "official_voice"
    assert vs["speed"] == 2.0


def test_tts_base64_json_returns_audio_and_metadata(client, monkeypatch):
    import base64
    _install(monkeypatch, lambda: _tts_ok())
    r = client.post("/v1/audio/speech", json={"input": "hi",
                                               "response_format": "base64_json"})
    assert r.status_code == 200
    j = r.json()
    assert base64.b64decode(j["audio"]) == FAKE_AUDIO
    assert j["format"] == "mp3"
    assert j["duration_ms"] == 1234
    # base64_json 是本网关扩展，不能泄漏给上游
    assert _FAKE["calls"][0]["json"]["audio_setting"]["format"] == "mp3"


def test_tts_rejects_blank_input_without_calling_upstream(client, monkeypatch):
    _install(monkeypatch, lambda: pytest.fail("不该打到上游"))
    for bad in ({}, {"input": ""}, {"input": "   "}, {"input": 123}):
        r = client.post("/v1/audio/speech", json=bad)
        assert r.status_code == 400, bad
        assert "input" in r.json()["detail"]["error"]["message"]


def test_tts_rejects_overlong_input(client, monkeypatch):
    _install(monkeypatch, lambda: pytest.fail("不该打到上游"))
    r = client.post("/v1/audio/speech", json={"input": "x" * 10000})
    assert r.status_code == 400
    assert "10000" in r.json()["detail"]["error"]["message"]


def test_tts_rejects_bad_format_and_speed(client, monkeypatch):
    _install(monkeypatch, lambda: pytest.fail("不该打到上游"))
    assert client.post("/v1/audio/speech", json={
        "input": "hi", "response_format": "ogg"}).status_code == 400
    assert client.post("/v1/audio/speech", json={
        "input": "hi", "speed": 9}).status_code == 400


def test_tts_base_resp_error_becomes_clear_http_error(client, monkeypatch):
    """TTS 的 1004 key 无效 / 1008 余额不足是 base_resp 里报的，不是 HTTP 层。"""
    cases = [(1004, 401), (2049, 401), (1008, 402), (2013, 400), (9999, 502)]
    for code, expected in cases:
        _install(monkeypatch, lambda c=code: httpx.Response(200, json={
            "data": None, "base_resp": {"status_code": c, "status_msg": "boom"}}))
        r = client.post("/v1/audio/speech", json={"input": "hi"})
        assert r.status_code == expected, (code, r.status_code)
        err = r.json()["error"]
        assert f"status_code={code}" in err["message"]
        assert err["code"] == code


def test_tts_upstream_http_error_passthrough(client, monkeypatch):
    _install(monkeypatch, lambda: httpx.Response(
        429, json={"error": {"message": "rate limit", "type": "rate_limit_error"}}))
    r = client.post("/v1/audio/speech", json={"input": "hi"})
    assert r.status_code == 429
    assert r.json()["error"]["type"] == "rate_limit_error"


def test_tts_timeout_and_transport_error(client, monkeypatch):
    def boom():
        raise httpx.ConnectTimeout("slow")
    _install(monkeypatch, boom)
    assert client.post("/v1/audio/speech", json={"input": "hi"}).status_code == 504

    def nope():
        raise httpx.ConnectError("nope")
    _install(monkeypatch, nope)
    assert client.post("/v1/audio/speech", json={"input": "hi"}).status_code == 502


def test_tts_reports_missing_key_as_401(client, monkeypatch):
    monkeypatch.delenv("MINIMAX_API_KEY", raising=False)
    _install(monkeypatch, lambda: pytest.fail("没 key 不该打上游"))
    r = client.post("/v1/audio/speech", json={"input": "hi"})
    assert r.status_code == 401
    assert "MINIMAX_API_KEY" in r.json()["detail"]["error"]["message"]


# ---------------------------------------------------------------------------
# ASR
# ---------------------------------------------------------------------------

def _asr_multipart(**extra):
    data = {"model": "asr-1.0", "response_format": "json"}
    data.update(extra.pop("data", {}))
    files = {"file": ("a.mp3", b"fake-audio", "audio/mpeg")}
    return data, files, extra


def test_asr_posts_multipart_to_official_and_returns_text_duration(client, monkeypatch):
    _install(monkeypatch, lambda: httpx.Response(
        200, json={"text": "你好", "duration": 1.5, "trace_id": "t"}))
    data, files, _ = _asr_multipart()
    r = client.post("/v1/audio/transcriptions", data=data, files=files)
    assert r.status_code == 200
    assert r.json() == {"text": "你好", "duration": 1.5}
    call = _FAKE["calls"][0]
    assert call["url"] == "https://api.minimax.test/v1/speech_to_text"
    assert call["headers"]["Authorization"] == "Bearer test-minimax-key"
    assert call["data"]["model"] == "asr-1.0"
    assert call["data"]["stream"] == "false"
    # language 没传就不能多发给上游
    assert "language" not in call["headers"]


def test_asr_language_goes_to_header_not_form(client, monkeypatch):
    _install(monkeypatch, lambda: httpx.Response(200, json={"text": "hi", "duration": 1}))
    data, files, _ = _asr_multipart(data={"language": "en"})
    r = client.post("/v1/audio/transcriptions", data=data, files=files)
    assert r.status_code == 200
    call = _FAKE["calls"][0]
    assert call["headers"]["language"] == "en"
    assert "language" not in (call["data"] or {})


def test_asr_srt_and_vtt_passthrough_content_type(client, monkeypatch):
    _install(monkeypatch, lambda: httpx.Response(
        200, content=b"1\n00:00:00,100 --> 00:00:01,660\nhi\n",
        headers={"content-type": "text/plain"}))
    data, files, _ = _asr_multipart(data={"response_format": "srt"})
    r = client.post("/v1/audio/transcriptions", data=data, files=files)
    assert r.status_code == 200
    assert r.text.startswith("1\n")
    assert r.headers["content-type"].startswith("text/plain")
    assert _FAKE["calls"][0]["data"]["stream"] == "false"


def test_asr_verbose_json_passthrough(client, monkeypatch):
    payload = {"text": "hi", "duration": 2.0, "n_speakers": 1,
               "segments": [{"id": 0, "start": 0, "end": 2, "speaker": "S1", "text": "hi"}]}
    _install(monkeypatch, lambda: httpx.Response(200, json=payload))
    data, files, _ = _asr_multipart(data={"response_format": "verbose_json"})
    r = client.post("/v1/audio/transcriptions", data=data, files=files)
    assert r.status_code == 200
    assert r.json()["segments"][0]["speaker"] == "S1"


def test_asr_stream_relays_sse(client, monkeypatch):
    chunks = [b'data: {"index":0,"delta":"\xe4\xbd\xa0","finish":false}\n\n',
              b'data: {"index":1,"delta":"","finish":true,"duration":1.2}\n\n']
    _FAKE["calls"] = []

    def stream(*a, **kw):
        _FAKE["calls"].append({"url": a[0] if a else kw.get("url"), "kw": kw})
        return _FakeStreamCtx(chunks)

    monkeypatch.setattr(speech_api.httpx, "AsyncClient", _FakeAsyncClient)
    _FAKE["response"] = lambda: pytest.fail("stream 不该走普通 post")
    orig = _FakeAsyncClient.post
    _FakeAsyncClient.stream = stream

    data, files, _ = _asr_multipart(data={"stream": "true"})
    r = client.post("/v1/audio/transcriptions", data=data, files=files)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert b'"finish":true' in r.content
    req = _FAKE["calls"][0]
    assert req["kw"]["data"]["stream"] == "true"

    _FakeAsyncClient.stream = None
    _FakeAsyncClient.post = orig


def test_asr_rejects_stream_with_non_json_format(client, monkeypatch):
    _install(monkeypatch, lambda: pytest.fail("不该打到上游"))
    data, files, _ = _asr_multipart(data={"stream": "true", "response_format": "srt"})
    r = client.post("/v1/audio/transcriptions", data=data, files=files)
    assert r.status_code == 400


def test_asr_passes_through_upstream_error_status(client, monkeypatch):
    _install(monkeypatch, lambda: httpx.Response(422, json={
        "type": "error",
        "error": {"type": "unprocessable_entity_error", "message": "sensitive", "http_code": "422"}}))
    data, files, _ = _asr_multipart()
    r = client.post("/v1/audio/transcriptions", data=data, files=files)
    assert r.status_code == 422
    assert r.json()["error"]["type"] == "unprocessable_entity_error"


def test_asr_requires_multipart_and_file(client, monkeypatch):
    _install(monkeypatch, lambda: pytest.fail("不该打到上游"))
    r = client.post("/v1/audio/transcriptions", json={"model": "asr-1.0"})
    assert r.status_code == 400
    r = client.post("/v1/audio/transcriptions", data={"model": "asr-1.0"},
                    files={"other": ("x", b"", "text/plain")})
    assert r.status_code == 400


def test_asr_rejects_oversized_file(client, monkeypatch):
    _install(monkeypatch, lambda: pytest.fail("不该打到上游"))
    big = b"x" * (speech_api.MAX_AUDIO_BYTES + 1)
    r = client.post("/v1/audio/transcriptions", data={"model": "asr-1.0"},
                    files={"file": ("a.wav", big, "audio/wav")})
    assert r.status_code == 413


def test_asr_missing_key_is_401(client, monkeypatch):
    monkeypatch.delenv("MINIMAX_API_KEY", raising=False)
    _install(monkeypatch, lambda: pytest.fail("没 key 不该打上游"))
    data, files, _ = _asr_multipart()
    r = client.post("/v1/audio/transcriptions", data=data, files=files)
    assert r.status_code == 401


# ---------------------------------------------------------------------------
# 固定路由 / 健康检查
# ---------------------------------------------------------------------------

def test_base_url_override_follows_env(client, monkeypatch):
    monkeypatch.setenv("MINIMAX_BASE_URL", "https://proxy.internal/minimax")
    _install(monkeypatch, lambda: _tts_ok())
    client.post("/v1/audio/speech", json={"input": "hi"})
    assert _FAKE["calls"][0]["url"] == "https://proxy.internal/minimax/v1/t2a_v2"


def test_health_exposes_speech_status(client):
    body = client.get("/health").json()
    assert body["speech"]["configured"] is True
    assert body["speech"]["base_url"] == "https://api.minimax.test"
    assert body["speech"]["tts_model"] == "speech-2.8-hd"
    assert body["speech"]["asr_model"] == "asr-1.0"


def test_speech_routes_registered_at_module_level():
    import pathlib
    src = pathlib.Path(speech_api.__file__).read_text(encoding="utf-8")
    for line in src.splitlines():
        if line.startswith("@app.post("):
            assert "/v1/audio/" in line
    assert src.count("@app.post(") == 2


def test_speech_available_without_the_minimax_chat_provider(client, monkeypatch):
    """语音端点只认 key，不认 --minimax 开关（与 tools_api 语义一致）。"""
    _install(monkeypatch, lambda: _tts_ok())
    assert "minimax" not in (st.proxy_state.providers or {})
    r = client.post("/v1/audio/speech", json={"input": "hi"})
    assert r.status_code == 200
