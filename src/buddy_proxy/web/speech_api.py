"""MiniMax 语音端点（``/v1/audio/speech`` 与 ``/v1/audio/transcriptions``）。

**固定指向 MiniMax 官方 API，不做多通道路由。** 与 :mod:`buddy_proxy.web.tools_api`
同一套理由：这两个端点是 MiniMax 独有的语音接口，本仓库的其它通道（CodeBuddy /
Trae / Qoder / Kimi …）没有对应的语音能力，「按模型名路由到别家」在物理上不存在。
写死官方，也就没有「模型名一样、行为不一样」的误配。

凭据与 :mod:`buddy_proxy.providers.minimax` **共用**：同一个
``MINIMAX_API_KEY`` / 同一个 key 文件（``~/.buddy-proxy/minimax_api_key``）、同一个
基址（``MINIMAX_BASE_URL``）。**不要求** ``--minimax`` 通道开着——只认 key，与
tools_api 的语义一致（用户配了 key 就该能用语音，而不是先学会开通道）。

上游契约（官方文档 api-reference/speech/t2a 与 speech-to-text）：

- TTS：``POST {base}/v1/t2a_v2`` JSON →
  ``{"data": {"audio": "<hex>"}, "extra_info": {"audio_length": ms, ...},
  "base_resp": {"status_code": 0, "status_msg": "success"}}``。
  音频是 **hex 编码** 的二进制，这里 decode 成真音频字节再回给客户端。
- ASR：``POST {base}/v1/speech_to_text`` multipart（model/file/response_format/
  stream），``language`` 放**请求头**（BCP-47 标签）。返回 ``json`` /
  ``verbose_json`` 是 JSON 体，``srt`` / ``text/plain``，``vtt`` / ``text/vtt``；
  ``stream=true`` 是 SSE（``data: {"index":0,"delta":"...","finish":false}``）。

本地对客户端的契约尽量贴 OpenAI 的 ``/v1/audio/*`` 形状：

- ``POST /v1/audio/speech``：``{"model","input","voice","response_format","speed",
  可选 voice_setting/audio_setting/emotion/...}`` → **直接返回二进制音频**（比
  OpenAI 的原始音频响应更直接；``Content-Type`` 按格式，附加
  ``X-Buddy-Audio-Format``）。这比「回 JSON 包 base64」好用得多——客户端/浏览器
  拿到就能播。带了 ``response_format: "base64_json"``（非 OpenAI 标准，仅本网关
  扩展）时回 ``{"audio": base64, "format", "duration_ms"}``，给需要 JSON 的调用方。
- ``POST /v1/audio/transcriptions``：multipart ``file`` + ``model`` +
  ``response_format``（json/verbose_json/srt/vtt）+ ``language`` + ``stream``，
  ``json`` 时回 ``{"text","duration"}``（跟 OpenAI 的 ``{"text"}`` 近似，多给的
  ``duration`` 是有用的元数据）；其它格式原始字节透传。

错误：上游 ``base_resp.status_code != 0``（TTS 的非 HTTP 级错误，常见如 1004 key
无效 / 1008 余额不足 / 2013 文本超长）转成 ``400/401/402`` 的清晰 JSON——由官方
状态码映射，未知错误落 502。ASR 上游本身就是 OpenAI 兼容错误形状，原样透传。
"""

from __future__ import annotations

import base64
import logging
from typing import Any

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from buddy_proxy.codebuddy_provider import log_client_request
from buddy_proxy.core.state import app, diagnostic
from buddy_proxy.providers.minimax import (
    auth_headers,
    resolve_api_key,
    resolve_base_url,
)
from buddy_proxy.web.routes import client_meta, parse_request_body

log = logging.getLogger(__name__)

#: 文本上限（官方：`< 10000` 字符）。
MAX_TEXT_CHARS = 10000

#: ASR 音频大小上限（官方 50MB）与时长上限（官方 500 秒）。
MAX_AUDIO_BYTES = 50 * 1024 * 1024
MAX_AUDIO_SECONDS = 500

#: 默认音色 / 模型 / 格式。
DEFAULT_TTS_MODEL = "speech-2.8-hd"
DEFAULT_VOICE = "male-qn-qingse"
DEFAULT_TTS_FORMAT = "mp3"
DEFAULT_ASR_MODEL = "asr-1.0"

#: 允许的音频格式（跟官方 audio_setting.format 对齐）。
TTS_FORMATS = "mp3,pcm,flac,wav,pcmu_raw,pcmu_wav,opus"

#: 客户端要 JSON 包装（base64）时的开关值——OpenAI 没有这个值，本网关扩展。
_BASE64_FORMAT = "base64_json"

#: ``response_format`` → 上游 Content-Type 映射（ASR 字幕那个输出）。
_AUDIO_CONTENT_TYPES = {
    "mp3": "audio/mpeg",
    "pcm": "audio/pcm",
    "flac": "audio/flac",
    "wav": "audio/wav",
    "opus": "audio/ogg",
    "pcmu_raw": "audio/basic",
    "pcmu_wav": "audio/wav",
}

#: ASR ``response_format`` → 给客户端的 Content-Type。
_ASR_TEXT_TYPES = {
    "srt": "text/plain; charset=utf-8",
    "vtt": "text/vtt; charset=utf-8",
}

#: 上游 err code → HTTP 状态码。官方错误码：1002 限流 / 1004 鉴权 / 1008 余额 /
#: 2013 参数（如超长）/ 1026 敏感内容。没列到的按 502（上游错）处理。
_AUDIO_ERR_STATUS = {
    1002: 429,
    1004: 401,
    2049: 401,
    1008: 402,
    1026: 422,
    2013: 400,
    2014: 400,
}

_TIMEOUT = httpx.Timeout(connect=20.0, read=180.0, write=60.0, pool=15.0)


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=_TIMEOUT)


def _require_key() -> str:
    """取 key；没配就 401，提示里给足「改哪里」。"""
    key = resolve_api_key()
    if not key:
        raise HTTPException(
            status_code=401,
            detail={
                "error": {
                    "message": (
                        "minimax 未配置认证：请设置 MINIMAX_API_KEY 或写 "
                        "~/.buddy-proxy/minimax_api_key（MiniMax 开放平台 → "
                        "接口密钥，platform.minimax.cn/console/keys）"
                    ),
                    "type": "authentication_error",
                }
            },
        )
    return key


def _error(status: int, message: str, etype: str = "invalid_request_error") -> HTTPException:
    return HTTPException(status_code=status, detail={"error": {"message": message, "type": etype}})


def _check_tts_payload(body: dict[str, Any]) -> None:
    """TTS 请求的本地轻校验（能提前省一次计费往返的都拦下来）。"""
    text = body.get("input")
    if text is None:
        text = body.get("text")  # 兼容官方字段名
    if not isinstance(text, str) or not text.strip():
        raise _error(400, "input 不能为空")
    if len(text) >= MAX_TEXT_CHARS:
        raise _error(400, f"input 不能超过 {MAX_TEXT_CHARS - 1} 个字符（当前 {len(text)}）")
    fmt = str(body.get("response_format") or DEFAULT_TTS_FORMAT).lower()
    if fmt != _BASE64_FORMAT and fmt not in TTS_FORMATS.split(","):
        raise _error(400, f"response_format 只能是 {TTS_FORMATS} 或 {_BASE64_FORMAT}")
    speed = body.get("speed")
    if speed is not None:
        try:
            speed_f = float(speed)
        except (TypeError, ValueError):
            raise _error(400, "speed 必须是数字")
        if not (0.5 <= speed_f <= 2.0):
            raise _error(400, "speed 必须在 [0.5, 2.0] 之间")


def _build_tts_upstream(body: dict[str, Any]) -> dict[str, Any]:
    """组装上游 T2A 请求体。

    - ``input`` / ``text`` → 上游 ``text``；``voice`` → ``voice_setting.voice_id``
      （两个都兼容；显式传了 ``voice_setting.voice_id`` 就以它为准，否则用顶层
      ``voice``，都没有则用默认音色）。
    - ``voice_setting`` / ``audio_setting`` 可整段直传官方扩展字段（speed/vol/
      pitch/emotion/sample_rate/bitrate/channel...），同时顶层 OpenAI 风格字段
      会被并入对应的 setting，但**显式 setting 优先**——这样既能让 OpenAI SDK
      只传 ``voice`` / ``speed`` 就工作，也能让高级用户传官方完整参数。
    - ``emotion`` 是官方 ``voice_setting.emotion`` 的顶层快捷写法。
    - ``response_format=base64_json`` 是网关本地扩展，**不发给上游**（上游只认
      audio_setting.format，且没这个值）。
    """
    voice_setting = dict(body.get("voice_setting") or {})
    audio_setting = dict(body.get("audio_setting") or {})

    if body.get("voice"):
        voice_setting.setdefault("voice_id", str(body["voice"]))
    if body.get("speed") is not None:
        voice_setting.setdefault("speed", float(body["speed"]))
    if body.get("emotion"):
        voice_setting.setdefault("emotion", str(body["emotion"]))

    fmt = str(body.get("response_format") or DEFAULT_TTS_FORMAT).lower()
    if fmt == _BASE64_FORMAT:
        fmt = str(audio_setting.get("format") or DEFAULT_TTS_FORMAT)
    audio_setting.setdefault("format", fmt)
    audio_setting.setdefault("sample_rate", 32000)
    audio_setting.setdefault("bitrate", 128000)
    audio_setting.setdefault("channel", 1)

    voice_setting.setdefault("voice_id", DEFAULT_VOICE)

    upstream: dict[str, Any] = {
        "model": str(body.get("model") or DEFAULT_TTS_MODEL),
        "text": body.get("input") if body.get("input") is not None else body.get("text"),
        "stream": False,
        "voice_setting": voice_setting,
        "audio_setting": audio_setting,
    }
    # 这些是官方顶层扩展字段，出现就原样带过去（pronunciation_dict / 等）
    for key in ("pronunciation_dict", "timbre_weights", "language_boost",
                "text_normalization_mode", "voice_modify", "output_format",
                "aigc_watermark"):
        if body.get(key) is not None:
            upstream[key] = body[key]
    return upstream


def _tts_error_response(payload_out: dict[str, Any]) -> JSONResponse:
    """把 T2A 的 ``base_resp.status_code != 0`` 转成清晰的 HTTP 错误。"""
    base = payload_out.get("base_resp") or {}
    code = base.get("status_code")
    msg = base.get("status_msg") or "upstream error"
    status = _AUDIO_ERR_STATUS.get(code, 502)
    return JSONResponse(
        status_code=status,
        content={
            "error": {
                "message": f"minimax tts: {msg} (status_code={code})",
                "type": "upstream_error" if status >= 500 else "invalid_request_error",
                "code": code,
            }
        },
    )


@app.post("/v1/audio/speech")
async def audio_speech(request: Request):
    """OpenAI 兼容风格的 TTS 合成（固定 MiniMax 官方 T2A）。

    请求体（JSON）::

        {"model": "speech-2.8-hd",     # 可选，默认
         "input": "你好世界",          # 必填，< 10000 字符
         "voice": "male-qn-qingse",    # 可选，默认；与 voice_setting 二选一
         "response_format": "mp3",     # 可选，默认 mp3；或 base64_json 拿 JSON
         "speed": 1.0,                 # 可选 [0.5, 2.0]
         "emotion": "happy",           # 可选
         "voice_setting": {...},       # 可选，官方整段扩展
         "audio_setting": {...}}       # 可选，官方整段扩展

    响应：默认**二进制音频**（Content-Type 按格式，``X-Buddy-Audio-Format`` 标注），
    直接可播；``response_format=base64_json`` 时回
    ``{"audio": "<base64>", "format": "...", "duration_ms": ...}``。
    """
    body = await parse_request_body(request)
    if not isinstance(body, dict):
        raise _error(400, "请求体应为 JSON 对象", "invalid_request_body")
    _check_tts_payload(body)

    key = _require_key()
    upstream_body = _build_tts_upstream(body)
    url = f"{resolve_base_url()}/v1/t2a_v2"

    meta = client_meta(request)
    log_client_request("POST", "/v1/audio/speech", body, **meta)
    diagnostic("speech_tts", chars=len(str(upstream_body.get("text") or "")),
               voice=upstream_body["voice_setting"].get("voice_id"),
               fmt=upstream_body["audio_setting"].get("format"),
               model=upstream_body.get("model"))

    try:
        async with _client() as client:
            resp = await client.post(url, json=upstream_body, headers=auth_headers(key))
    except httpx.TimeoutException as exc:
        log.warning("minimax tts timeout: %s", exc)
        raise _error(504, "minimax tts upstream timeout", "timeout") from exc
    except httpx.HTTPError as exc:
        log.warning("minimax tts upstream error: %s", exc)
        raise _error(502, "minimax tts upstream error", "bad_gateway") from exc

    try:
        payload_out = resp.json()
    except Exception:
        payload_out = None

    if payload_out is None:
        # 上游回非 JSON（极少数反代/错误页）：原样转 502，避免把乱码当音频
        return JSONResponse(status_code=502, content={
            "error": {"message": f"minimax tts: 上游返回非 JSON（HTTP {resp.status_code}）",
                      "type": "bad_gateway"}})
    if resp.status_code >= 400:
        return JSONResponse(status_code=resp.status_code, content=payload_out)
    if (payload_out.get("base_resp") or {}).get("status_code", 0) != 0:
        return _tts_error_response(payload_out)

    data = payload_out.get("data") or {}
    audio_hex = data.get("audio")
    if not isinstance(audio_hex, str) or not audio_hex:
        return JSONResponse(status_code=502, content={
            "error": {"message": "minimax tts: 上游未返回音频数据", "type": "bad_gateway"}})
    try:
        audio_bytes = bytes.fromhex(audio_hex)
    except ValueError:
        return JSONResponse(status_code=502, content={
            "error": {"message": "minimax tts: 上游音频不是合法 hex", "type": "bad_gateway"}})

    fmt = str(upstream_body["audio_setting"].get("format") or DEFAULT_TTS_FORMAT)
    extra = payload_out.get("extra_info") or {}
    if str(body.get("response_format") or "").lower() == _BASE64_FORMAT:
        return JSONResponse({
            "audio": base64.b64encode(audio_bytes).decode("ascii"),
            "format": fmt,
            "duration_ms": extra.get("audio_length"),
        })
    return Response(
        content=audio_bytes,
        media_type=_AUDIO_CONTENT_TYPES.get(fmt, "application/octet-stream"),
        headers={"X-Buddy-Audio-Format": fmt},
    )


#: ASR 允许的 ``response_format`` 集合。
_ASR_FORMATS = frozenset({"json", "verbose_json", "srt", "vtt"})


@app.post("/v1/audio/transcriptions")
async def audio_transcriptions(request: Request):
    """OpenAI 兼容风格的 ASR（固定 MiniMax 官方 speech_to_text）。

    ``multipart/form-data`` 字段：

    - ``file``（必填，≤50MB、≤500 秒；wav/mp3/aac/flac/opus/ogg/m4a）
    - ``model``（默认 ``asr-1.0``）
    - ``response_format``：``json``（默认）/ ``verbose_json`` / ``srt`` / ``vtt``
    - ``language``：可选 BCP-47（zh/yue/en/ja/ko/...），放上游 **language 请求头**
    - ``stream``：可选 bool（SSE 流式；只能配 ``response_format=json``）

    响应：``json`` → ``{"text": "...", "duration": 秒}``；``verbose_json`` 原样
    透传官方 JSON；``srt``/``vtt`` 原样文本；``stream=true`` 时 SSE 原样转发。
    """
    ctype = (request.headers.get("content-type") or "").lower()
    if "multipart/form-data" not in ctype:
        raise _error(400, "Content-Type 必须是 multipart/form-data（用 -F file=@音频 上传）")

    try:
        form = await request.form()
    except Exception as exc:  # noqa: BLE001 - 坏 multipart 不应 500
        raise _error(400, f"无法解析 multipart 表单: {exc}") from exc

    key = _require_key()

    upload = form.get("file")
    if upload is None:
        raise _error(400, "缺少 file（音频文件）")
    if hasattr(upload, "read"):
        audio_bytes = await upload.read()
        filename = getattr(upload, "filename", None) or "audio"
        content_type = getattr(upload, "content_type", None) or "application/octet-stream"
    else:  # 某些客户端把 file 当普通字段传
        audio_bytes = str(upload).encode()
        filename, content_type = "audio", "application/octet-stream"

    if not audio_bytes:
        raise _error(400, "file 不能为空")
    if len(audio_bytes) > MAX_AUDIO_BYTES:
        raise _error(413, f"音频不能超过 {MAX_AUDIO_BYTES // (1024 * 1024)}MB"
                          f"（当前 {len(audio_bytes) / (1024 * 1024):.1f}MB）")

    model = str(form.get("model") or DEFAULT_ASR_MODEL)
    response_format = str(form.get("response_format") or "json").lower()
    if response_format not in _ASR_FORMATS:
        raise _error(400, "response_format 只能是 json / verbose_json / srt / vtt")
    stream = str(form.get("stream") or "").strip().lower() in ("1", "true", "yes", "on")
    if stream and response_format != "json":
        raise _error(400, "stream=true 时 response_format 只能为 json")

    language = str(form.get("language") or "").strip()
    timestamp_level = str(form.get("timestamp_level") or "").strip()

    # 上游 multipart：字段顺序与官方 SDK 对齐（model, file, ...）
    files = {"file": (filename, audio_bytes, content_type)}
    data: dict[str, str] = {
        "model": model,
        "response_format": response_format,
        "stream": "true" if stream else "false",
    }
    if timestamp_level:
        data["timestamp_level"] = timestamp_level

    headers = auth_headers(key, stream=stream)
    # auth_headers 会带 Content-Type: application/json；multipart 必须让 httpx 自己设
    headers.pop("Content-Type", None)
    if language:
        headers["language"] = language

    meta = client_meta(request)
    log_client_request("POST", "/v1/audio/transcriptions",
                       {"model": model, "response_format": response_format,
                        "stream": stream, "language": language}, **meta)
    diagnostic("speech_asr", bytes=len(audio_bytes), model=model,
               fmt=response_format, stream=stream, language=language)

    url = f"{resolve_base_url()}/v1/speech_to_text"

    if stream:
        # SSE：上游是 text/event-stream，逐块转发（不缓冲整条流）
        async def _relay():
            async with _client() as client:
                async with client.stream("POST", url, data=data, files=files,
                                         headers=headers) as resp:
                    async for chunk in resp.aiter_raw():
                        yield chunk

        return StreamingResponse(
            _relay(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    try:
        async with _client() as client:
            resp = await client.post(url, data=data, files=files, headers=headers)
    except httpx.TimeoutException as exc:
        log.warning("minimax asr timeout: %s", exc)
        raise _error(504, "minimax asr upstream timeout", "timeout") from exc
    except httpx.HTTPError as exc:
        log.warning("minimax asr upstream error: %s", exc)
        raise _error(502, "minimax asr upstream error", "bad_gateway") from exc

    if resp.status_code >= 400:
        try:
            payload_err = resp.json()
        except Exception:
            payload_err = {"error": {"message": resp.text[:500], "type": "upstream_error"}}
        return JSONResponse(status_code=resp.status_code, content=payload_err)

    if response_format in _ASR_TEXT_TYPES:
        return Response(content=resp.content,
                        media_type=_ASR_TEXT_TYPES[response_format])

    try:
        payload_out = resp.json()
    except Exception:
        return JSONResponse(status_code=502, content={
            "error": {"message": "minimax asr: 上游返回非 JSON", "type": "bad_gateway"}})

    if response_format == "json":
        # 官方 json 回 {text, duration, trace_id}；给客户端保留 text/duration
        return JSONResponse({
            "text": payload_out.get("text", ""),
            "duration": payload_out.get("duration"),
        })
    # verbose_json：原样透传官方（text/duration/n_speakers/segments）
    return JSONResponse(payload_out)


def _speech_status() -> dict[str, Any]:
    """给 /health 用的语音端点状态（是否配了 key、指向哪个 base、默认模型）。"""
    return {
        "configured": bool(resolve_api_key()),
        "base_url": resolve_base_url(),
        "tts_model": DEFAULT_TTS_MODEL,
        "asr_model": DEFAULT_ASR_MODEL,
    }
