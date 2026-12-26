"""Shared native rejection pacing and account/model error policy."""

from __future__ import annotations

import re
from typing import Any
from fastapi import HTTPException

# Bound once in the original function default, not dynamically read per call.
_MODEL_OVERFLOW_TTL_S = 60.0

# ── 上游路由被封（`403 {"code":4011,"message":"access_rejected [U002]"}`，2026-12-27） ──
#
# 这个码与「账号被限流 / token 失效」不同：**它是路由级**——2026-12-27 实测
# 本机 3 个 CN 账号（token 未过期、`user_current_entitlement_list` 全部 200）对
# `/api/agent/v3/llm_utils_chat` 任意 function / 任意模型 / 任意头部组合（官方
# 3.4.44 客户端真实 header、换设备指纹、换 20260212→20260906→20261224 版本码）
# 全部返回它。账号侧换号毫无意义，把 3 个号挨个打一遍只会白付 3 次 403 并把
# 账号全标冷却（用户 00:08 看到的「3 个号全 403 直透客户端」就是这个形态）。
#
# 处置：**不轮转、不冷却账号**，直接记一条 (region, model) 级短标记（TTL 内后续
# 请求直接以「通道不可用」失败，让 model_order 换到 codebuddy 等其它渠道），
# 错误 type 用外层换档白名单认得的 ``model_not_available_in_channel``。
#
# 识别放宽到「任何 403 响应体里出现独立的 `u002` 词元」：上游文案措辞随时会变
# （`access_rejected [U002]` / `U002` 后缀 / 带说明文字），只锚死一整个短语太脆。
# 仍然只在 status==403 的前提下判（`_is_route_blocked`），不会误伤其它码。
_ROUTE_BLOCKED_RE = re.compile(r"(?<![0-9a-z])u002(?![0-9a-z])")
# TTL 选 120s：到期会放一次探测（首个请求会打一次上游再被 U002 拒 → 重新标记），
# 每个窗口每个模型只多付一次 403 往返；换来的是上游一解封，最多 2 分钟内自动恢复。
# 设太长（如 10 分钟）会把恢复拖久，设太短又会频繁白撞。
_ROUTE_BLOCKED_TTL_S = 120.0


def _is_route_blocked(e: HTTPException) -> bool:
    """该 403 是否上游路由被封（`access_rejected [U002]`）。"""
    if e.status_code != 403:
        return False
    detail = e.detail
    text = (detail if isinstance(detail, str)
            else str(detail) if detail is not None else "").lower()
    return bool(_ROUTE_BLOCKED_RE.search(text))


def _route_blocked_key(region_key: str, model: str) -> str:
    return f"{str(region_key or '').strip().lower()}:{str(model or '').strip().lower()}"


def _mark_route_blocked(region_key: str, model: str, *, ttl: float = _ROUTE_BLOCKED_TTL_S) -> None:
    from . import provider as hooks
    key = _route_blocked_key(region_key, model)
    if not key.endswith(":") and model:
        with hooks._route_blocked_lock:
            hooks._route_blocked_mark[key] = hooks.time.monotonic() + ttl


def _route_blocked_recently(region_key: str, model: str) -> bool:
    from . import provider as hooks
    key = _route_blocked_key(region_key, model)
    if not model:
        return False
    with hooks._route_blocked_lock:
        until = hooks._route_blocked_mark.get(key)
        if until is None:
            return False
        if hooks.time.monotonic() >= until:
            hooks._route_blocked_mark.pop(key, None)
            return False
        return True

def _note_reject(model: str) -> None:
    from . import provider as hooks
    hooks._last_reject_at[model] = hooks.time.monotonic()

def _pace_after_reject(model: str) -> None:
    """该模型最近 4001 后不满安静窗则等到窗外再发（读线程/to_thread 内睡）。"""
    from . import provider as hooks
    t = hooks._last_reject_at.get(model)
    if t is None:
        return
    wait = hooks._REJECT_QUIET_S - (hooks.time.monotonic() - t)
    if wait > 0:
        hooks.time.sleep(wait)

def _note_native_ok(model: str) -> None:
    """native 请求成功＝门开着：清掉节流时间戳，后续请求不必陪等安静窗。"""
    from . import provider as hooks
    hooks._last_reject_at.pop(model, None)

def _stream_rejected_recently(model: str) -> bool:
    """该模型的流式尝试近期被 4001 拒过（TTL 内）。单调钟，免疫墙钟跳变。"""
    from . import provider as hooks
    until = hooks._stream_reject_until.get(model)
    return until is not None and hooks.time.monotonic() < until

def _mark_stream_rejected(model: str) -> None:
    from . import provider as hooks
    hooks._stream_reject_until[model] = hooks.time.monotonic() + hooks._STREAM_REJECT_SKIP_S
    hooks._note_reject(model)

def _attach_sse_code(exc: HTTPException, code: Any) -> HTTPException:
    """把上游 SSE 原始码挂到异常上（forward 据 ``trae_sse_code`` 识别 1005 权益类）。"""
    from . import provider as hooks
    try:
        exc.trae_sse_code = int(code)  # type: ignore[attr-defined]
    except (TypeError, ValueError):
        pass
    return exc

def _sse_error_exception(data: dict[str, Any]) -> HTTPException:
    """上游 SSE 错误事件 → HTTPException（状态按 ``_sse_error_status``，保留原始码）。

    ``detail`` 用 **OpenAI 的错误形状** ``{"error": {"message", "type"}}``，不能
    用裸字符串。

    裸字符串经 FastAPI 序列化成 ``{"detail": "Trae plan 权益不足…"}``——既不是
    OpenAI 口径也不是 Anthropic 口径，客户端只能靠 HTTP 状态码猜。Kimi 就把
    403 归成 ``provider.auth_error``，弹出「请重新登录」，而真因是「这个模型
    该账号没权益」。包成标准形状后，客户端能读到 ``type``/``message``。
    """
    from . import provider as hooks
    code = (data or {}).get("code")
    status = hooks._sse_error_status(code)
    message = hooks._trae_error_text(data)
    # 路由封禁（`access_rejected [U002]`）走 SSE `event:error` 时同样转成
    # 403 + `model_not_available_in_channel`（同 `_account_error_from_frame`）：
    # 4011 默认归 429 会触发额度轮转 + 冷却，对路由级封禁是错的处置。
    if _ROUTE_BLOCKED_RE.search(str(message).lower()):
        return hooks.HTTPException(
            status_code=403,
            detail={"error": {"message": message,
                              "type": "model_not_available_in_channel"}})
    return hooks._attach_sse_code(
        hooks.HTTPException(
            status_code=status,
            detail={"error": {
                "message": message,
                # 4026 与 1005 都是 403，但语义完全不同：4026 是「这次请求的
                # 上下文太长」，客户端该压缩上下文重试；1005 是「这个账号没这个
                # 模型的权益」，压缩也没用。都报 permission_error 的话，客户端
                # 只会显示「没权限」，不会去压缩——用户看到的就是反复失败。
                "type": hooks._openai_error_type(status, code=code),
            }},
        ),
        code,
    )

def _is_entitlement_error(e: HTTPException) -> bool:
    """该异常是否为 1005 权益类（换号、但不整账号冷却）。"""
    from . import provider as hooks
    return getattr(e, "trae_sse_code", None) == hooks._ENTITLEMENT_SSE_CODE

def _is_context_overflow(e: HTTPException) -> bool:
    """该异常是否为 4026 上下文超限（换号、但不整账号冷却）。"""
    from . import provider as hooks
    return getattr(e, "trae_sse_code", None) == hooks._CONTEXT_OVERFLOW_SSE_CODE

def _mark_model_overflow(model: str, *, ttl: float = _MODEL_OVERFLOW_TTL_S) -> None:
    from . import provider as hooks
    key = str(model or "").strip().lower()
    if not key:
        return
    with hooks._model_overflow_lock:
        hooks._model_overflow_mark[key] = hooks.time.monotonic() + ttl

def _model_overflow_recently(model: str) -> bool:
    from . import provider as hooks
    key = str(model or "").strip().lower()
    if not key:
        return False
    with hooks._model_overflow_lock:
        until = hooks._model_overflow_mark.get(key)
        if until is None:
            return False
        if hooks.time.monotonic() >= until:
            hooks._model_overflow_mark.pop(key, None)
            return False
        return True

def _internal_model_key(region_key: str, requested: Any) -> str:
    """外部模型名 → 内部键（MODEL_MAP 解析后小写），供选号/Max 决策统一使用。

    ``requested`` 可能为 None：``forward`` 里是 ``body.get("model", "auto")``，``.get``
    的默认值只在**键缺失**时生效，客户端显式发 ``"model": null`` 就会拿到 None；
    而 ``map_model_for`` 对 None 原样透传，直接 ``.lower()`` 会 AttributeError。
    这里统一 ``str(x or "")`` 兜底，所有需要「内部模型键」的地方都走它，别各写一份。
    """
    from . import provider as hooks
    return hooks.map_model_for(region_key, str(requested or "")).lower()

def _mark_entitlement_skip(account_id: str, model: str,
                           ttl: float | None = None) -> None:
    """记「该账号对本模型不可用」，TTL 内选号时跳过它。

    ``ttl`` 缺省用权益类的 600s；4026 传更短的 TTL（上下文超限只说明这次
    请求太长，DSH 压缩后很快就会重试短请求，不该让账号白等 10 分钟）。
    """
    from . import provider as hooks
    key = (str(account_id), str(model or "").strip().lower())
    with hooks._entitlement_skip_lock:
        hooks._entitlement_skip[key] = hooks.time.time() + (ttl or hooks._ENTITLEMENT_SKIP_TTL_S)

def _entitlement_skipped(account_id: str, model: str) -> bool:
    """该账号是否因 1005 被记为本模型不可用（过期条目顺手清掉）。"""
    from . import provider as hooks
    key = (str(account_id), str(model or "").strip().lower())
    with hooks._entitlement_skip_lock:
        until = hooks._entitlement_skip.get(key)
        if until is None:
            return False
        if hooks.time.time() >= until:
            hooks._entitlement_skip.pop(key, None)
            return False
        return True

def _account_error_from_frame(stripped_frame: str) -> "HTTPException | None":
    """从单个 SSE 帧里识别账号级错误，还原成 HTTPException（None = 放行）。

    ``_stream`` 的 ``except HTTPException`` 会把账号级错误 yield 成
    ``error_chunk``（payload 是 ``{"error": {"message", "type", "code"}}``）
    再 ``return``——那是假成功。code 有两种形态：HTTP 形态（``_stream``
    抛出的 HTTPException 的 ``status_code``，401/429）与上游 SSE 码形态
    （``event:error`` 帧原样透传的 4008/4011 等，经 ``_sse_error_status``
    映射）。本函数在闸门里把这类帧还原成 HTTPException，让 forward 的
    failover 循环冷却换号；非账号级错误帧返回 None（放行，由下游/包装层
    按原样处理）。
    """
    from . import provider as hooks
    if not stripped_frame.startswith("data:"):
        return None
    payload = stripped_frame[5:].strip()
    try:
        data = hooks.json.loads(payload)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    err = data.get("error")
    if not isinstance(err, dict):
        return None
    try:
        code = int(err.get("code"))
    except (TypeError, ValueError):
        return None
    # detail 必须是 **OpenAI 口径的对象** ``{"error": {"message", "type"}}``。
    #
    # 原来给的是裸字符串，后果是**下游所有按 error.type 的判定全部失效**：
    # ``_exc_is_channel_unavailable`` 读 ``detail["error"]["type"]`` 拿到 None
    # → 1005「本通道账号都没这个模型权益」被当成确定性错误直接上抛，model_order
    # 里排在后面的候选一次都不试（2026-11-29 用户报障：trae 连续 8 次 403 全部
    # 返回给客户端）。流式请求走的正是这条闸门路径，所以只修
    # ``_sse_error_exception``（非流式）是修不到的。
    message = str(err.get("message") or "trae upstream error")
    # 上游也可能把路由封禁（`access_rejected [U002]`）放进 SSE `event:error`
    # 帧（HTTP 200）而不是 403 JSON 体里。这里先认它：还原成 403 +
    # `model_not_available_in_channel`，让 forward 的 `_is_route_blocked` 能接住
    # （不轮转、不冷却、记短标记、换档）。否则 4011 会被当成额度 429 去轮转 +
    # 冷却账号——正是 U002 要做掉的那个行为。
    if _ROUTE_BLOCKED_RE.search(message.lower()):
        return hooks.HTTPException(
            status_code=403,
            detail={"error": {
                "message": message,
                "type": "model_not_available_in_channel"}})
    # 两种 code 形态都认：HTTP 形态（``_stream`` 把自己的 HTTPException
    # yield 成 error chunk 时传的是 e.status_code）与上游 SSE 码形态
    # （``event:error`` 帧原样透传的 4008/4011 等）。后者此前不认——额度
    # 错误放行成假成功，闸门形同虚设（2026-10-06 双账号实测撞上）。
    def _detail(status: int) -> dict[str, Any]:
        return {"error": {"message": message,
                          "type": hooks._openai_error_type(status, code=code)}}

    if code in hooks._ACCOUNT_ERROR_CODES:
        return hooks.HTTPException(status_code=code, detail=_detail(code))
    status = hooks._sse_error_status(code)
    if status == 502:
        return None
    # 保留上游原始码：1005 权益类在 forward 里按「账号+模型」跳过，不整账号冷却。
    return hooks._attach_sse_code(
        hooks.HTTPException(status_code=status, detail=_detail(status)), code)

def _lb_state():
    """当前运行态（负载均衡开关读它）。未初始化时返回 None。"""
    from . import provider as hooks
    from ..core import state as _state
    return getattr(_state, "proxy_state", None)
