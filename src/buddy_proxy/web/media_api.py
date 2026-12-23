"""MiniMax 图片 / 视频端点（``/v1/images/*``、``/v1/video_generations*``）。

**固定指向 MiniMax 官方 API，不做多通道路由。** 与 :mod:`buddy_proxy.web.speech_api`
同一套理由：本仓库其它通道的图片能力走各自 chat 协议（codex / antigravity / loomy /
runninghub，图片/视频放在 chat.completion 的 ``images[]`` 或 markdown 里），没有
统一的 ``/v1/images/generations``；而 MiniMax H3 的图片/视频模型**不在** chat 模型
目录里（``providers/minimax.py`` 只收文本模型），客户端无法通过 ``/v1/models`` 发现
它们，更没有一个能按标准图片接口调用的入口。管理页「🖼️ 图片生成 / 🎬 视频生成」两个
tab 汇总全通道媒体模型：别的通道走 ``/v1/chat/completions``，唯有 MiniMax H3 走这里
新增的官方媒体端点。

凭据与 :mod:`buddy_proxy.providers.minimax` **共用**：同一个 ``MINIMAX_API_KEY`` /
同一个 key 文件（``~/.buddy-proxy/minimax_api_key``）、同一个基址
（``MINIMAX_BASE_URL``）。**不要求** ``--minimax`` 通道开着——只认 key。

上游契约（官方文档 api-reference/image/generation 与 video/generation）：

- 文生图 ``POST {base}/v1/images/generations``：``{"model","prompt","size" 或
  "aspect_ratio"+"area","n","response_format","stream","disable_prompt_enhanced"}``
  → ``{"data":[{"url","size","revised_prompt"}],"output_format","usage"}``。**单张失败**
  仍在 ``data`` 项里带 ``error``，整体仍 200；全部失败才 4xx/5xx（内容安全 422 /
  余额 402 / 其它 500）。``stream:true`` 时 SSE 逐张推事件，仅支持 url。
- 图片编辑 ``POST {base}/v1/images/edits``：同上，多 ``images:[{"image_url"}...]``
  （1~16 张，公网 URL / ``mm_file://`` / data URI）。
- 视频创建 ``POST {base}/v2/video_generation``：``{"model","content":[...],"
  duration","resolution","ratio","generate_audio"}`` → ``{"task_id"}``（顶层）。
  纯文本（t2va）时 ``ratio`` 必填且不能 ``adaptive``；带图片/视频/音频输入时
  ratio 恒为 adaptive（可省略）。H3 支持 768P/2K，Highspeed/Lite/Max 480P/768P
  （Max 5–15s，其余 4–15s）。
- 视频查询 ``GET {base}/v2/query/video_generation/{task_id}`` → ``{"task":
  {"status":"queued|running|succeeded|failed|cancelled","content":{"url"},
  "error":...}}``。**异步任务**：创建只回 task_id，成片 URL 要轮询拿，故本网关
  透传查询端点让客户端/管理页自己轮询（7 天查询窗口）。
- 取消/删除 ``DELETE {base}/v2/video_generation/{task_id}``：queued → cancelled
  （无扣费）；succeeded/failed → deleted；running/cancelled 报错。

错误：上游统一 ``{"error":{"type","code","message","param","request_id"}}``（或
TTS 风格 ``base_resp.status_code``），按官方错误码映射成清晰 HTTP 状态（1004/2049
鉴权→401、1008/2053 余额→402、1002/1045/2062 限流→429、1026/1027 涉敏→422、
2013/2014 参数→400、2022 模型/2061/2068 套餐→400/403、2064/2066→503/504），
未知错误落 502。**图片生成非幂等**（重试会重复计费），网关不自动重试。
"""

from __future__ import annotations

import logging
from typing import Any

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from buddy_proxy.codebuddy_provider import log_client_request
from buddy_proxy.core.state import app, diagnostic
from buddy_proxy.providers.minimax import (
    auth_headers,
    resolve_api_key,
    resolve_base_url,
)
from buddy_proxy.web.routes import client_meta, parse_request_body

log = logging.getLogger(__name__)

#: 默认模型（官方当前仅这两个图片模型 / 四个视频模型）。
DEFAULT_IMAGE_MODEL = "MiniMax-H3-Image"
DEFAULT_VIDEO_MODEL = "MiniMax-H3"
IMAGE_MODELS = ("MiniMax-H3-Image", "MiniMax-H3-Image-Highspeed")
VIDEO_MODELS = (
    "MiniMax-H3",
    "MiniMax-H3-Highspeed",
    "MiniMax-H3-Lite",
    "MiniMax-H3-Max",
)

#: 各视频模型的参数约束（官方文档「模型规格」）。
_VIDEO_SPECS: dict[str, dict[str, Any]] = {
    "MiniMax-H3": {"resolutions": ("768P", "2K"), "duration": (4, 15)},
    "MiniMax-H3-Highspeed": {"resolutions": ("480P", "768P"), "duration": (4, 15)},
    "MiniMax-H3-Lite": {"resolutions": ("480P", "768P"), "duration": (4, 15)},
    "MiniMax-H3-Max": {"resolutions": ("480P", "768P"), "duration": (5, 15)},
}

#: 图片上限（官方：prompt ≤ 32000 字符；n 1~10；参考图 1~16）。
MAX_IMAGE_PROMPT_CHARS = 32000
MAX_IMAGE_N = 10
MAX_IMAGE_EDIT_REFS = 16

#: 视频上限（官方：prompt ≤ 7000 字符；时长整数秒）。
MAX_VIDEO_PROMPT_CHARS = 7000

#: 输出面积范围（官方：655,360 ~ 20,000,000 像素，宽高比 1:3 ~ 3:1）。
MIN_IMAGE_PIXELS = 655_360
MAX_IMAGE_PIXELS = 20_000_000

#: ``response_format`` 白名单（省略 = url）。
_IMAGE_RESPONSE_FORMATS = frozenset({"url", "b64_json"})
_AREA_LEVELS = frozenset({"1K", "2K", "4K"})

#: 上游错误码 → HTTP 状态码（见模块说明）。没列到的按 502 处理。
_MEDIA_ERR_STATUS = {
    1002: 429,
    1004: 401,
    2049: 401,
    1008: 402,
    2053: 402,
    1026: 422,
    1027: 422,
    1040: 422,
    1045: 429,
    2013: 400,
    2014: 400,
    2022: 400,
    2061: 403,
    2062: 429,
    2064: 503,
    2066: 504,
    2067: 402,
    2068: 403,
}

#: 图片生成服务端最长等 600s，客户端超时不能更短（文档明确要求）。
_TIMEOUT = httpx.Timeout(connect=20.0, read=600.0, write=60.0, pool=15.0)


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=_TIMEOUT)


def _require_key() -> str:
    """取 key；没配就 401，提示里给足「改哪里」（与 speech_api 同口径）。"""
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


def _code_int(code: Any) -> int | None:
    try:
        return int(str(code).strip())
    except (TypeError, ValueError):
        return None


def _upstream_error(
    resp: httpx.Response,
    payload: Any,
) -> JSONResponse:
    """上游错误体 → 本网关错误响应（状态码按官方错误码映射）。

    上游 4xx/5xx 既可能直接带 ``{"error": {...}}``，也可能是 200 里
    ``base_resp.status_code != 0`` 的带内错误。两种情况都归一。
    """
    err: dict[str, Any] = {}
    code: Any = None
    if isinstance(payload, dict):
        raw_err = payload.get("error")
        if isinstance(raw_err, dict):
            err = dict(raw_err)
            code = raw_err.get("code")
        elif isinstance(raw_err, str):
            err = {"message": raw_err}
        base = payload.get("base_resp")
        if isinstance(base, dict) and base.get("status_code") not in (None, 0, "0"):
            code = base.get("status_code")
            if not err.get("message"):
                err["message"] = base.get("status_msg") or "upstream error"
    code_int = _code_int(code)
    status = _MEDIA_ERR_STATUS.get(code_int, 0) if code_int is not None else 0
    if not status:
        if 400 <= resp.status_code < 500:
            # 上游 4xx 但错误码没收录（如 404 模型/任务不存在）：原状态透传
            status = resp.status_code
        else:
            status = 502
    if not err:
        text = ""
        try:
            text = resp.text[:500]
        except Exception:  # noqa: BLE001 - 流式响应读不了文本
            text = ""
        err = {"message": text or f"minimax media upstream error (HTTP {resp.status_code})"}
    err.setdefault("type", "upstream_error" if status >= 500 else "invalid_request_error")
    if code_int is not None:
        err.setdefault("code", code_int)
    return JSONResponse(status_code=status, content={"error": err})


def _parse_size(value: Any) -> tuple[int, int] | None:
    """``宽x高`` → (宽, 高)；格式非法返回 None。"""
    if not isinstance(value, str):
        return None
    parts = value.strip().lower().split("x")
    if len(parts) != 2:
        return None
    try:
        w, h = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if w <= 0 or h <= 0:
        return None
    return w, h


def _check_image_dimensions(body: dict[str, Any]) -> None:
    """输出尺寸二选一：``size`` 传宽x高时不能再带 ``aspect_ratio``/``area``。

    提前拦下来能省一次计费往返（上游这种情况直接 400）。
    """
    size = body.get("size")
    if size is None:
        return
    if not isinstance(size, str) or not size.strip():
        raise _error(400, "size 必须是 auto 或 宽x高（如 2720x1536）")
    size_s = size.strip().lower()
    if size_s == "auto":
        # size=auto 等价于不传，按 aspect_ratio + area 生成
        return
    dims = _parse_size(size_s)
    if dims is None:
        raise _error(400, "size 必须是 auto 或 宽x高（如 2720x1536）")
    if body.get("aspect_ratio") not in (None, "", "auto"):
        raise _error(400, "size 传宽x高时不能再传 aspect_ratio（二者二选一）")
    if body.get("area") not in (None, ""):
        raise _error(400, "size 传宽x高时不能再传 area（二者二选一）")
    w, h = dims
    pixels = w * h
    if not (MIN_IMAGE_PIXELS <= pixels <= MAX_IMAGE_PIXELS):
        raise _error(
            400,
            f"size 面积需在 {MIN_IMAGE_PIXELS} ~ {MAX_IMAGE_PIXELS} 像素之间（当前 {pixels}）",
        )
    ratio = w / h
    if ratio < 1 / 3 or ratio > 3:
        raise _error(400, "size 宽高比需在 1:3 ~ 3:1 之间")


def _check_aspect_area(body: dict[str, Any]) -> None:
    aspect = body.get("aspect_ratio")
    if aspect not in (None, "", "auto"):
        if not isinstance(aspect, str) or ":" not in aspect:
            raise _error(400, "aspect_ratio 必须是 auto 或 X:Y（如 16:9）")
        a, _, b = aspect.partition(":")
        try:
            aw, ah = int(a), int(b)
        except ValueError:
            raise _error(400, "aspect_ratio 必须是 auto 或 X:Y（如 16:9）") from None
        if aw <= 0 or ah <= 0:
            raise _error(400, "aspect_ratio 的 X、Y 必须为正整数")
        ratio = aw / ah
        if ratio < 1 / 3 or ratio > 3:
            raise _error(400, "aspect_ratio 需在 1:3 ~ 3:1 之间")
    area = body.get("area")
    if area not in (None, "") and str(area).upper() not in _AREA_LEVELS:
        raise _error(400, "area 只能是 1K / 2K / 4K")


def _build_image_body(body: dict[str, Any], *, edits: bool) -> dict[str, Any]:
    """校验并组装图片请求体（只留官方字段，避免把网关内部字段带给上游）。"""
    prompt = body.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise _error(400, "prompt 不能为空")
    if len(prompt) > MAX_IMAGE_PROMPT_CHARS:
        raise _error(400, f"prompt 不能超过 {MAX_IMAGE_PROMPT_CHARS} 个字符")

    model = str(body.get("model") or DEFAULT_IMAGE_MODEL).strip()
    if model not in IMAGE_MODELS:
        raise _error(400, f"不支持的图片模型：{model}（可选 {', '.join(IMAGE_MODELS)}）")

    n = body.get("n", 1)
    if isinstance(n, bool) or not isinstance(n, int):
        try:
            n = int(n)
        except (TypeError, ValueError):
            raise _error(400, "n 必须是 1 ~ 10 的整数") from None
    if not (1 <= n <= MAX_IMAGE_N):
        raise _error(400, f"n 必须在 1 ~ {MAX_IMAGE_N} 之间")

    response_format = str(body.get("response_format") or "url").lower()
    if response_format not in _IMAGE_RESPONSE_FORMATS:
        raise _error(400, "response_format 只能是 url 或 b64_json")
    stream = bool(body.get("stream", False))
    if stream and response_format != "url":
        raise _error(400, "stream=true 时只能使用 response_format=url")

    _check_image_dimensions(body)
    _check_aspect_area(body)

    upstream: dict[str, Any] = {
        "model": model,
        "prompt": prompt,
        "n": n,
        "response_format": response_format,
    }
    if stream:
        upstream["stream"] = True
    for key in ("size", "aspect_ratio", "area", "disable_prompt_enhanced"):
        val = body.get(key)
        if val is not None and val != "":
            upstream[key] = val
    if body.get("disable_prompt_enhanced") is True:
        # 关闭 prompt 增强时必须显式给尺寸或固定比例（官方约束），提前拦。
        has_size = isinstance(body.get("size"), str) and body["size"].strip().lower() not in ("", "auto")
        has_fixed_aspect = str(body.get("aspect_ratio") or "").strip().lower() not in ("", "auto")
        if not has_size and not has_fixed_aspect:
            raise _error(
                400,
                "disable_prompt_enhanced=true 时必须传 size 或固定的 aspect_ratio（不能是 auto）",
            )

    if edits:
        refs = body.get("images")
        if not isinstance(refs, list) or not refs:
            raise _error(400, "images 不能为空（1 ~ 16 张参考图）")
        if len(refs) > MAX_IMAGE_EDIT_REFS:
            raise _error(400, f"images 最多 {MAX_IMAGE_EDIT_REFS} 张（当前 {len(refs)}）")
        clean: list[dict[str, Any]] = []
        for idx, item in enumerate(refs):
            if isinstance(item, str):
                url = item.strip()
            elif isinstance(item, dict):
                raw = item.get("image_url")
                if isinstance(raw, dict):
                    raw = raw.get("url")
                url = str(raw or "").strip()
            else:
                url = ""
            if not url:
                raise _error(400, f"images[{idx}].image_url 不能为空")
            clean.append({"image_url": url})
        upstream["images"] = clean

    return upstream


def _check_video_body(body: dict[str, Any]) -> dict[str, Any]:
    """校验并组装视频创建请求体（官方 v2 多模态 content 协议）。"""
    model = str(body.get("model") or DEFAULT_VIDEO_MODEL).strip()
    spec = _VIDEO_SPECS.get(model)
    if spec is None:
        raise _error(400, f"不支持的视频模型：{model}（可选 {', '.join(VIDEO_MODELS)}）")

    content = body.get("content")
    if not isinstance(content, list) or not content:
        raise _error(400, "content 不能为空（需包含至少一个 text 项）")

    text_parts: list[str] = []
    has_media = False
    for idx, item in enumerate(content):
        if not isinstance(item, dict):
            raise _error(400, f"content[{idx}] 必须是对象")
        ctype = str(item.get("type") or "").strip()
        if ctype == "text":
            text = item.get("text")
            if not isinstance(text, str):
                raise _error(400, f"content[{idx}].text 必须是字符串")
            text_parts.append(text)
        elif ctype in ("image_url", "video_url", "audio_url"):
            field = item.get(ctype)
            url = field.get("url") if isinstance(field, dict) else field
            if not isinstance(url, str) or not url.strip():
                raise _error(400, f"content[{idx}].{ctype}.url 不能为空")
            has_media = True
        else:
            raise _error(400, f"content[{idx}].type 不支持：{ctype or '(空)'}")

    prompt = "\n".join(text_parts)
    if not prompt.strip():
        raise _error(400, "content 中至少需要一个非空 text 项作为 prompt")
    if len(prompt) > MAX_VIDEO_PROMPT_CHARS:
        raise _error(400, f"prompt 不能超过 {MAX_VIDEO_PROMPT_CHARS} 个字符（当前 {len(prompt)}）")

    duration = body.get("duration", 5)
    if isinstance(duration, bool):
        raise _error(400, "duration 必须是整数秒")
    try:
        duration_i = int(duration)
    except (TypeError, ValueError):
        raise _error(400, "duration 必须是整数秒") from None
    lo, hi = spec["duration"]
    if not (lo <= duration_i <= hi):
        raise _error(400, f"{model} 的 duration 必须在 {lo} ~ {hi} 秒之间")

    resolution = str(body.get("resolution") or "768P").strip().upper()
    if resolution not in spec["resolutions"]:
        raise _error(
            400,
            f"{model} 只支持分辨率 {', '.join(spec['resolutions'])}（当前 {resolution}）",
        )

    ratio = body.get("ratio")
    if not has_media:
        # 纯文本生成（t2va）：ratio 必填且不能 adaptive
        if not isinstance(ratio, str) or not ratio.strip():
            raise _error(400, "文生视频必须指定 ratio（例如 16:9；不能省略或传 adaptive）")
        if ratio.strip().lower() == "adaptive":
            raise _error(400, "文生视频的 ratio 不能是 adaptive（需指定固定比例）")
    # 带图/视频/音频输入时宽高比由素材决定：官方要求 ratio 恒为 adaptive，
    # 干脆不透传（传固定比例会被上游拒绝，显式 adaptive 也等价于省略）。

    upstream: dict[str, Any] = {
        "model": model,
        "content": content,
        "duration": duration_i,
        "resolution": resolution,
    }
    if not has_media and ratio:
        upstream["ratio"] = str(ratio).strip()
    if "generate_audio" in body:
        if not isinstance(body["generate_audio"], bool):
            raise _error(400, "generate_audio 必须是布尔值")
        upstream["generate_audio"] = body["generate_audio"]
    return upstream


async def _post_json(
    path: str,
    upstream_body: dict[str, Any],
    *,
    stream: bool = False,
) -> JSONResponse | StreamingResponse:
    """POST 到 MiniMax 媒体端点；错误统一映射。"""
    key = _require_key()
    url = f"{resolve_base_url()}{path}"
    headers = auth_headers(key, stream=stream)
    client = _client()
    if stream:
        # 流式：先拿到响应头再决定是透传 SSE 还是回 JSON 错误。不能用
        # ``async with client.stream``——那样返回 StreamingResponse 时上下文
        # 已经退出、响应已被关闭。这里手动持有上下文，在生成器结束时关闭。
        cm = client.stream("POST", url, json=upstream_body, headers=headers)
        try:
            resp = await cm.__aenter__()
        except httpx.TimeoutException as exc:
            await client.aclose()
            raise _error(504, "minimax media upstream timeout", "timeout") from exc
        except httpx.HTTPError as exc:
            await client.aclose()
            raise _error(502, "minimax media upstream error", "bad_gateway") from exc
        if resp.status_code >= 400:
            raw = await resp.aread()
            await cm.__aexit__(None, None, None)
            await client.aclose()
            try:
                payload_out = httpx.Response(resp.status_code, content=raw).json()
            except Exception:  # noqa: BLE001
                payload_out = {"error": {"message": raw.decode("utf-8", "replace")[:500]}}
            return _upstream_error(resp, payload_out)

        async def _relay():
            try:
                async for chunk in resp.aiter_raw():
                    yield chunk
            finally:
                try:
                    await cm.__aexit__(None, None, None)
                finally:
                    await client.aclose()

        return StreamingResponse(
            _relay(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    try:
        async with client as cli:
            resp = await cli.post(url, json=upstream_body, headers=headers)
    except httpx.TimeoutException as exc:
        log.warning("minimax media timeout: path=%s", path)
        raise _error(504, "minimax media upstream timeout", "timeout") from exc
    except httpx.HTTPError as exc:
        log.warning("minimax media upstream error: path=%s: %s", path, exc)
        raise _error(502, "minimax media upstream error", "bad_gateway") from exc

    try:
        payload_out = resp.json()
    except Exception:  # noqa: BLE001
        payload_out = None

    if resp.status_code >= 400:
        if payload_out is None:
            payload_out = {"error": {
                "message": f"minimax media: 上游返回非 JSON（HTTP {resp.status_code}）",
                "type": "bad_gateway",
            }}
        return _upstream_error(resp, payload_out)
    if payload_out is None:
        return JSONResponse(status_code=502, content={
            "error": {"message": "minimax media: 上游返回非 JSON", "type": "bad_gateway"}})
    if isinstance(payload_out, dict):
        # 带内错误（base_resp / error 顶层）在 200 里也要转成 HTTP 错误
        err = payload_out.get("error")
        base = payload_out.get("base_resp")
        if isinstance(err, dict) or (
            isinstance(base, dict) and base.get("status_code") not in (None, 0, "0")
        ):
            return _upstream_error(resp, payload_out)
    return JSONResponse(payload_out)


def _log_media_request(request: Request, path: str, body: dict[str, Any]) -> None:
    meta = client_meta(request)
    safe = {
        "model": body.get("model"),
        "stream": bool(body.get("stream", False)),
        "n": body.get("n"),
        "duration": body.get("duration"),
        "resolution": body.get("resolution"),
        "ratio": body.get("ratio"),
    }
    log_client_request("POST", path, safe, **meta)


@app.post("/v1/images/generations")
async def image_generations(request: Request):
    """文生图（固定 MiniMax H3-Image / H3-Image-Highspeed）。

    请求体沿用官方形状::

        {"model": "MiniMax-H3-Image",      # 可选，默认
         "prompt": "一只橘猫…",             # 必填，≤32000 字符
         "size": "2720x1536",               # 二选一：宽x高（面积 65.5 万~2000 万）
         "aspect_ratio": "16:9", "area": "2K",  # 二选一：比例 + 档位
         "n": 1, "response_format": "url",  # 1~10；url/b64_json
         "stream": false,                   # SSE 逐张推送（仅 url）
         "disable_prompt_enhanced": false}

    响应原样透传官方（``data[].url``；单张失败项带 ``error``）。``stream=true``
    时 SSE 原样转发（``partial_succeeded`` / ``partial_failed`` / ``completed``）。
    """
    body = await parse_request_body(request)
    if not isinstance(body, dict):
        raise _error(400, "请求体应为 JSON 对象", "invalid_request_body")
    upstream_body = _build_image_body(body, edits=False)
    _log_media_request(request, "/v1/images/generations", upstream_body)
    diagnostic("media_image_generate", model=upstream_body["model"],
               n=upstream_body["n"], stream=bool(upstream_body.get("stream")))
    return await _post_json(
        "/v1/images/generations", upstream_body,
        stream=bool(upstream_body.get("stream")),
    )


@app.post("/v1/images/edits")
async def image_edits(request: Request):
    """图片编辑（1~16 张参考图 + prompt；固定 MiniMax H3-Image）。

    请求体::

        {"model": "MiniMax-H3-Image",
         "prompt": "把图1里的猫换成图2里的柴犬",
         "images": [{"image_url": "https://…"}, {"image_url": "data:image/png;base64,…"}],
         "size": "auto", "n": 1, "response_format": "url"}

    参考图支持公网 URL / ``mm_file://{file_id}`` / ``data:image/...;base64,...``。
    注意官方约束：图片编辑**始终开启 prompt 增强**，不接受
    ``disable_prompt_enhanced``。
    """
    body = await parse_request_body(request)
    if not isinstance(body, dict):
        raise _error(400, "请求体应为 JSON 对象", "invalid_request_body")
    upstream_body = _build_image_body(body, edits=True)
    upstream_body.pop("disable_prompt_enhanced", None)
    _log_media_request(request, "/v1/images/edits", upstream_body)
    diagnostic("media_image_edit", model=upstream_body["model"],
               n=upstream_body["n"], refs=len(upstream_body["images"]),
               stream=bool(upstream_body.get("stream")))
    return await _post_json(
        "/v1/images/edits", upstream_body,
        stream=bool(upstream_body.get("stream")),
    )


@app.post("/v1/video_generations")
async def video_generations(request: Request):
    """创建视频生成任务（固定 MiniMax H3 系列，异步）。

    请求体（官方 v2 多模态 content 协议）::

        {"model": "MiniMax-H3",
         "content": [{"type": "text", "text": "镜头拍摄…"},
                     {"type": "image_url", "image_url": {"url": "https://…"},
                      "role": "first_frame"}],   # 可选；role=first_frame/last_frame/reference_image
         "duration": 5,           # H3/Highspeed/Lite 4~15；Max 5~15
         "resolution": "2K",      # H3: 768P/2K；其余: 480P/768P
         "ratio": "16:9",         # 纯文本必填且不能 adaptive；带图时恒 adaptive
         "generate_audio": true}

    响应：``{"task_id": "..."}``。这是**异步**接口——成片要再查
    ``GET /v1/video_generations/{task_id}`` 轮询（推荐间隔 10 秒）。
    """
    body = await parse_request_body(request)
    if not isinstance(body, dict):
        raise _error(400, "请求体应为 JSON 对象", "invalid_request_body")
    upstream_body = _check_video_body(body)
    _log_media_request(request, "/v1/video_generations", upstream_body)
    diagnostic("media_video_create", model=upstream_body["model"],
               duration=upstream_body["duration"],
               resolution=upstream_body["resolution"])
    return await _post_json("/v2/video_generation", upstream_body)


def _check_task_id(task_id: str) -> str:
    tid = (task_id or "").strip()
    if not tid or len(tid) > 128 or not all(c.isalnum() or c in "-_" for c in tid):
        raise _error(400, "task_id 不合法")
    return tid


@app.get("/v1/video_generations/{task_id}")
async def video_generation_query(task_id: str, request: Request):
    """查询视频任务状态（透传官方 ``v2/query/video_generation``）。

    响应：``{"task": {"status": "queued|running|succeeded|failed|cancelled",
    "content": {"url": "…"}, "error": …}}``；``succeeded`` 时从
    ``task.content.url`` 取成片地址。任务可查最近 7 天。
    """
    tid = _check_task_id(task_id)
    key = _require_key()
    url = f"{resolve_base_url()}/v2/query/video_generation/{tid}"
    meta = client_meta(request)
    log_client_request("GET", "/v1/video_generations/{task_id}", None, **meta)
    try:
        async with _client() as client:
            resp = await client.get(url, headers=auth_headers(key))
    except httpx.TimeoutException as exc:
        raise _error(504, "minimax media upstream timeout", "timeout") from exc
    except httpx.HTTPError as exc:
        raise _error(502, "minimax media upstream error", "bad_gateway") from exc
    try:
        payload_out = resp.json()
    except Exception:  # noqa: BLE001
        payload_out = None
    if resp.status_code >= 400:
        if payload_out is None:
            payload_out = {"error": {
                "message": f"minimax media: 上游返回非 JSON（HTTP {resp.status_code}）",
                "type": "bad_gateway",
            }}
        return _upstream_error(resp, payload_out)
    if payload_out is None:
        return JSONResponse(status_code=502, content={
            "error": {"message": "minimax media: 上游返回非 JSON", "type": "bad_gateway"}})
    if isinstance(payload_out, dict):
        err = payload_out.get("error")
        base = payload_out.get("base_resp")
        if isinstance(err, dict) or (
            isinstance(base, dict) and base.get("status_code") not in (None, 0, "0")
        ):
            return _upstream_error(resp, payload_out)
    return JSONResponse(payload_out)


@app.delete("/v1/video_generations/{task_id}")
async def video_generation_delete(task_id: str, request: Request):
    """取消排队中的任务，或删除成功/失败的任务记录（透传官方 DELETE）。

    官方行为按任务当前状态决定：``queued`` → cancelled（无扣费）；
    ``succeeded`` / ``failed`` → deleted；``running`` / ``cancelled`` 报错。
    """
    tid = _check_task_id(task_id)
    key = _require_key()
    url = f"{resolve_base_url()}/v2/video_generation/{tid}"
    meta = client_meta(request)
    log_client_request("DELETE", "/v1/video_generations/{task_id}", None, **meta)
    try:
        async with _client() as client:
            resp = await client.delete(url, headers=auth_headers(key))
    except httpx.TimeoutException as exc:
        raise _error(504, "minimax media upstream timeout", "timeout") from exc
    except httpx.HTTPError as exc:
        raise _error(502, "minimax media upstream error", "bad_gateway") from exc
    try:
        payload_out = resp.json()
    except Exception:  # noqa: BLE001
        payload_out = None
    if resp.status_code >= 400:
        if payload_out is None:
            payload_out = {"error": {
                "message": f"minimax media: 上游返回非 JSON（HTTP {resp.status_code}）",
                "type": "bad_gateway",
            }}
        return _upstream_error(resp, payload_out)
    if payload_out is None:
        # DELETE 成功可能回空体：统一回 {"ok": true}
        if 200 <= resp.status_code < 300:
            return JSONResponse({"ok": True})
        return JSONResponse(status_code=502, content={
            "error": {"message": "minimax media: 上游返回非 JSON", "type": "bad_gateway"}})
    if isinstance(payload_out, dict):
        err = payload_out.get("error")
        base = payload_out.get("base_resp")
        if isinstance(err, dict) or (
            isinstance(base, dict) and base.get("status_code") not in (None, 0, "0")
        ):
            return _upstream_error(resp, payload_out)
    return JSONResponse(payload_out)


def _media_status() -> dict[str, Any]:
    """给 /health 用的媒体端点状态（是否配了 key、指向哪个 base、默认模型）。"""
    return {
        "configured": bool(resolve_api_key()),
        "base_url": resolve_base_url(),
        "image_model": DEFAULT_IMAGE_MODEL,
        "video_model": DEFAULT_VIDEO_MODEL,
        "image_models": list(IMAGE_MODELS),
        "video_models": list(VIDEO_MODELS),
    }
