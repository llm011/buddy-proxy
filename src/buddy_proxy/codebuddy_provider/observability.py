"""可观测性：指标埋点、客户端来源标签与请求/响应日志。

- ``_instrument`` / ``_metrics_stream``：provider.forward 的统一指标埋点
  （/ui 图表数据源；metrics 未初始化时仍观察会话成功，不收集用量）
- ``CLIENT_TAG`` / ``resolve_client_tag``：客户端来源识别（routes 层设置）
- ``body_summary`` / ``log_client_request`` / ``log_upstream_request`` /
  ``log_upstream_response``：verbose 分级的请求/响应日志

不依赖本包其它子模块（依赖方向：observability <- pipeline <- provider <- forward）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import pathlib
import re
from contextvars import ContextVar
from time import monotonic
from typing import Any, Optional

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from buddy_proxy.core import context_guard
from buddy_proxy.core.send_trace import SendTrace, session_hash
from buddy_proxy.core.credit_estimate import estimate_credit, remember_prompt
from buddy_proxy.core.load_balance import record_session_success, session_rotation_enabled
from buddy_proxy.core.metrics import ACCOUNT_META, SSEErrorExtractor, SSEUsageExtractor, normalize_usage
from buddy_proxy.core.state import (
    diagnostic,
    get_state,
    is_policy_blocked,
)

log = logging.getLogger(__name__)

def _elapsed_ms(started: float) -> int:
    # 入参是 monotonic() 起点（见 _instrument）。单调时钟不受 NTP/系统时间
    # 回拨影响，否则请求跨越校时会算出负耗时；TTFT 与总耗时共用同一时钟。
    return round((monotonic() - started) * 1000)


def _metric_kwargs(meta: dict[str, Any] | None, context_trace: list[dict] | None) -> dict[str, Any]:
    """提取 Trae 的安全关联摘要；没有 holder 的其它 provider 保持空字段。"""
    meta = meta or {}
    kwargs = {key: meta.get(key, "" if key != "trae_attempts" else []) for key in (
        "trae_client_request_id", "trae_request_id", "trae_session_id",
        "trae_final_transport", "trae_attempts")}
    if context_trace:
        kwargs["context_trace"] = context_trace
    return kwargs


def _exc_text(detail: Any) -> str:
    """HTTPException.detail → 短文本（dict 形式的结构化错误取 message）。"""
    if isinstance(detail, dict):
        err = detail.get("error")
        if isinstance(err, dict):
            detail = err.get("message") or detail
    return str(detail)[:300]


def _credit_or_estimate(provider_id: str, model_id: str, norm: dict[str, Any],
                        account: str = "") -> tuple[Optional[float], bool]:
    """上游 usage 带实扣积分就用实扣；否则按 token 估算
    （trae 按实测单价表算，zcode 按 GLM Coding Plan 官方抵扣系数精算）。

    ``account`` 参与 Trae 的缓存命中估算：上游不上报缓存数时，用「同账号同模型
    上一条 prompt」作会话基线算增量（见 ``credit_estimate._LAST_PROMPT``）。
    没有账号信息时退回全价，不猜。

    antigravity 走不到这里，也不走 usage：它读不到 token 口径的积分公式，只在
    响应收尾时用固定连接查一次池水位、与上一次读数的落差结算**本条**请求，把值
    写进请求帧的 ``ag_credit``（见 ``antigravity.provider._settle_frame`` 与
    :func:`_frame_credit`）。

    返回 (credit, credit_estimated)；估算失败/无 token 数据时为 (None, False)。
    """
    if norm.get("credit") is not None:
        # ``credit_derived``：usage 里的 credit 是 provider 本地推算的（如 qwenpc
        # 的余额前后相减），不是上游接口返回的单次扣费 → 带 ≈，不冒充实扣。
        return norm["credit"], bool(norm.get("credit_derived") is True)
    est = estimate_credit(provider_id, model_id,
                          norm.get("prompt_tokens"), norm.get("completion_tokens"),
                          norm.get("cached_tokens"), account=account)
    return (est, True) if est is not None else (None, False)


def _frame_credit(meta: dict[str, Any] | None) -> Optional[float]:
    """读请求帧上 antigravity 结算好的积分（provider 写、hash 标记是否估算）。

    没有该键 = 这条请求没结算出数字（其它通道 / 首次铺基线 / 读不到水位），
    返回 None，面板记 —（不拿 0 冒充「免费」）。
    """
    if not isinstance(meta, dict):
        return None
    val = meta.get("ag_credit")
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    return float(val)


def _remember_baseline(provider_id: str, model_id: str, norm: dict[str, Any],
                       account: str) -> None:
    """把本次 prompt 记作该 (账号, 模型) 的会话基线，供下一条算缓存增量。

    只在 Trae 生效（其余通道不需要，白占记忆表）；没有账号或 token 就不记。
    放在 ``_credit_or_estimate`` **之后**调用：估算必须先读到「上一条」，再覆盖。
    """
    if provider_id != "trae" or not account:
        return
    prompt = int(norm.get("prompt_tokens") or 0)
    if prompt <= 0:
        return
    remember_prompt(account, model_id, prompt)


# 客户端来源标签（由 routes 层在每个请求开始时设置，_instrument 落 metrics 时读取）。
# 用 ContextVar 而非函数参数穿透：避免改动所有 provider.forward 签名。
CLIENT_TAG: ContextVar[str] = ContextVar("client_tag", default="")


def _client_names_path() -> pathlib.Path:
    configured = os.environ.get("BUDDY_CLIENT_NAMES_FILE", "")
    if configured:
        return pathlib.Path(configured)
    from buddy_proxy.core.paths import state_file
    return state_file("buddy_client_names.json", legacy="buddy_client_names.json")


_CLIENT_NAMES_FILE = _client_names_path()
_client_names_cache: tuple[float, dict[str, dict[str, str]]] | None = None


def _client_names() -> dict[str, dict[str, str]]:
    """客户端名称映射表（本地文件，热加载，无文件/解析失败时空表）。

    格式见 .token.md：``{"by_key": {"<key>": "名称"}, "by_ua": {"<ua片段>": "名称"}}``。
    """
    global _client_names_cache
    try:
        p = pathlib.Path(_CLIENT_NAMES_FILE)
        if not p.exists():
            return {"by_key": {}, "by_ua": {}}
        mtime = p.stat().st_mtime
        if _client_names_cache and _client_names_cache[0] == mtime:
            return _client_names_cache[1]
        raw = json.loads(p.read_text("utf-8"))
        mapping = {
            "by_key": {str(k): str(v) for k, v in (raw.get("by_key") or {}).items()},
            "by_ua": {str(k).lower(): str(v) for k, v in (raw.get("by_ua") or {}).items()},
        }
        _client_names_cache = (mtime, mapping)
        return mapping
    except Exception as e:
        log.warning("客户端名称映射表加载失败: %s", e)
        return {"by_key": {}, "by_ua": {}}


def resolve_client_tag(user_agent: str, client_name: str, api_key: str = "") -> str:
    """合成用于展示/落库的客户端短标签，优先级：

    1. 客户端自声明 ``X-Client-Name``（最可靠）
    2. 本地映射表按 API key 精确匹配（``~/.buddy-proxy/buddy_client_names.json``）
    3. 本地映射表按 UA 片段匹配
    4. UA 推断兜底：claude-cli → claude-code，其余取可辨识片段
    """
    if client_name:
        return re.sub(r"[^\w./@-]", "", client_name)[:40]
    names = _client_names()
    if api_key and api_key in names["by_key"]:
        return names["by_key"][api_key][:40]
    ua = (user_agent or "").strip()
    ua_lower = ua.lower()
    for frag, name in names["by_ua"].items():
        if frag and frag in ua_lower:
            return name[:40]
    if ua.startswith("claude-cli"):
        return "claude-code"
    for prefix in ("python-httpx", "OpenAI/Python", "OpenAI/JS", "node-fetch", "undici", "curl"):
        if ua.startswith(prefix):
            return prefix.lower().replace("/", "-")
    return ua.split(" ")[0][:40]


import contextvars as _contextvars

#: 顺序路由（model_order）尝试候选期间置为 False：未提交即失败的中间尝试不单独写指标，
#: 只把失败原因留在 context_trace；成功候选正常写 200，全失败由换档层写 1 条终端失败。
_record_failures_var: "_contextvars.ContextVar[bool]" = _contextvars.ContextVar(
    "record_failures_in_metrics", default=True)


async def _instrument(
    state: Any,
    coro,
    *,
    provider_id: str,
    model_id: str,
    protocol: str,
    stream: bool,
    context_trace: list[dict] | None = None,
):
    """统一指标埋点：包装 provider.forward 的结果/异常写入 MetricsCollector。

    - 非流式：响应返回时立即记一条（顺带从 JSON body 提取 usage token 数）；
    - 流式：包装 body_iterator，流结束（或中途断开）时补记，附 chunk 数。
    metrics 未初始化时只观察成功完成，不收集用量或更新积分估算基线。
    """
    metrics = getattr(state, "metrics", None)
    client = CLIENT_TAG.get()
    # 请求级账号 holder：traepat 在 SSE 读线程/to_thread worker 里选定账号后
    # 写入（见 metrics.ACCOUNT_META 注释），流式落库发生在流结束，经此 dict 传回。
    # 不做 reset：流式 body 在本函数返回后才迭代，_stream 届时才复制上下文派生
    # 读线程；请求任务结束后上下文随之丢弃，不会泄漏到其它请求。
    account_meta: dict[str, Any] = {}
    ACCOUNT_META.set(account_meta)
    # 一次派发从调用 provider.forward 前开始：包含该 provider 内的等待，
    # 不含外层路由排队、窗口预检或前序候选的时间。
    started = monotonic()
    trace = SendTrace(provider_id)

    def on_success() -> None:
        # 选择票据携带真正的 provider 模型分区；流收尾时 routes 已还原 SESSION_KEY。
        if (session_rotation_enabled(state, provider_id)
                and account_meta.get("_session_selection") is not None
                and account_meta.get("_session_success") is not False):
            record_session_success(account_meta, provider_id)

    try:
        with trace.activate():
            resp = await coro
    except asyncio.CancelledError:
        if metrics is not None:
            metrics.record(provider=provider_id, model=model_id, protocol=protocol,
                           status=499, duration_ms=_elapsed_ms(started), stream=stream,
                           client=client, account=account_meta.get("account", ""),
                           usage_trace=trace.snapshot(interrupted=True),
                           **_metric_kwargs(account_meta, context_trace))
        raise
    except HTTPException as exc:
        if not _record_failures_var.get():
            raise
        if getattr(exc, "local_context_skip", False):
            # model_order 本地容量预检跳过：不是真实上游调用，不单独写一条该通道的
            # 4xx 指标污染请求日志，只由外层换档层记进 context_trace 随主请求落盘。
            raise
        if context_trace and _overflow(exc.detail):
            context_guard.reset_calibration(context_trace[-1])
        if metrics is not None:
            metrics.record(provider=provider_id, model=model_id, protocol=protocol,
                           status=exc.status_code, duration_ms=_elapsed_ms(started),
                           error=_exc_text(exc.detail), client=client,
                           usage_trace=trace.snapshot(), account=account_meta.get("account", ""),
                           **_metric_kwargs(account_meta, context_trace))
        raise
    except Exception as exc:
        if context_trace and _overflow(str(exc)):
            context_guard.reset_calibration(context_trace[-1])
        if metrics is not None:
            metrics.record(provider=provider_id, model=model_id, protocol=protocol,
                           status=500, duration_ms=_elapsed_ms(started), error=str(exc),
                           client=client, account=account_meta.get("account", ""),
                           usage_trace=trace.snapshot(),
                           **_metric_kwargs(account_meta, context_trace))
        raise

    if isinstance(resp, StreamingResponse):
        resp.body_iterator = _metrics_stream(
            resp.body_iterator, metrics, trace=trace,
            provider_id=provider_id, model_id=model_id, protocol=protocol,
            started=started, client=client, account_meta=account_meta,
            response_status=resp.status_code, on_success=on_success, context_trace=context_trace,
        )
        return resp

    usage: dict[str, Any] = {}
    error = ""
    payload = None
    try:
        payload = json.loads(resp.body)
        usage = payload.get("usage") or {}
        if resp.status_code >= 400:
            error = str((payload.get("error") or {}).get("message") or f"HTTP {resp.status_code}")
    except Exception:
        pass
    success = (200 <= resp.status_code < 300 and isinstance(payload, dict) and payload
               and not payload.get("error") and payload.get("type") != "error")
    if success and "error" not in payload:
        on_success()
    if metrics is None:
        return resp
    if not _record_failures_var.get() and not (200 <= resp.status_code < 300):
        # 顺序链中未提交即失败（如上游 400 超窗 JSON）将换下一档：
        # 不单独落失败指标，原因由换档层写入 context_trace 随主请求记录。
        return resp
    try:
        norm = normalize_usage(usage)
    except (ValueError, TypeError, AttributeError, OverflowError):
        norm = normalize_usage({})
    if context_trace and isinstance(payload, dict):
        if not success and _overflow(payload):
            context_guard.reset_calibration(context_trace[-1])
        elif success and _comparable(payload):
            _observe(context_trace[-1], provider_id, norm)
    credit, credit_estimated = _credit_or_estimate(
        provider_id, model_id, norm, account=account_meta.get("account", ""))
    settled = _frame_credit(account_meta)
    if settled is not None:
        # provider 结算优先于 token 估算（它才是上游真账单口径）。
        # ``exact`` 表示「这是上游明文规则算出来的精确值」（如小浣熊的
        # 1×倍率），不是估算——面板据此不再标「估算」。
        credit = settled
        credit_estimated = not bool(
            isinstance(account_meta, dict) and account_meta.get("ag_credit_exact"))
    _remember_baseline(provider_id, model_id, norm, account_meta.get("account", ""))
    metrics.record(
        provider=provider_id, model=model_id, protocol=protocol,
        status=resp.status_code, duration_ms=_elapsed_ms(started),
        prompt_tokens=norm["prompt_tokens"],
        completion_tokens=norm["completion_tokens"],
        cached_tokens=norm["cached_tokens"],
        credit=credit,
        credit_estimated=credit_estimated,
        error=error,
        client=client,
        account=account_meta.get("account", ""),
        usage_trace=trace.snapshot(),
        **_metric_kwargs(account_meta, context_trace),
    )
    return resp


def _overflow(detail: Any) -> bool:
    """只匹配错误对象，不能因正文提到超窗而重置。"""
    if isinstance(detail, dict):
        if detail.get("error"):
            return _overflow(detail["error"])
        return any(_overflow(detail.get(k)) for k in ("code", "type", "message", "detail"))
    return bool(re.search(r"context_(?:length|window)_exceeded|maximum context length|"
                          r"prompt is too long|context window exceeded|上下文超限|^4026$",
                          str(detail), re.I))


def _comparable(payload: dict) -> bool:
    """流中任一帧的截断或估算标记都使整次样本失效，积分估算与 token 无关。"""
    for obj in (payload, payload.get("message"), payload.get("response"), payload.get("delta")):
        if not isinstance(obj, dict):
            continue
        if (obj.get("error") or obj.get("status") in ("incomplete", "failed", "cancelled")
                or obj.get("stop_reason") in ("max_tokens", "model_context_window_exceeded")
                or obj.get("truncated") or obj.get("usage_estimated")):
            return False
        usage = obj.get("usage")
        if usage is None:
            continue
        if not isinstance(usage, dict) or any(usage.get(k) for k in (
                "estimated", "derived", "usage_estimated", "tokens_estimated",
                "prompt_tokens_estimated", "input_tokens_estimated", "usage_derived")):
            return False
        for key in ("prompt_tokens", "input_tokens", "cache_read_input_tokens",
                    "cache_creation_input_tokens", "cached_tokens", "prompt_cache_hit_tokens"):
            if key in usage and (type(usage[key]) is not int or usage[key] < 0):
                return False
        if ("prompt_tokens" in usage and ("input_tokens" in usage or usage.get("cache_creation_input_tokens"))
                or usage.get("source") in ("estimated", "derived", "approximate")):
            return False
        details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
        if not isinstance(details, dict):
            return False
        cached = details.get("cached_tokens", 0)
        if type(cached) is not int or cached < 0:
            return False
    choices = payload.get("choices")
    return not isinstance(choices, list) or all(
        isinstance(c, dict) and c.get("finish_reason") in (None, "stop", "tool_calls", "function_call")
        for c in choices)


def _observe(check: dict, provider: str, norm: dict) -> None:
    # 仅接纳确认透传上游 token 的渠道；如 Kiro 会把推算值写入标准 usage。
    actual = norm.get("prompt_tokens", 0)
    if (provider in ("raccoon", "codebuddy", "trae") and not check.get("truncated")
            and check.get("provider", provider) == provider and 0 < actual < 2**63
            and 0 <= norm.get("cached_tokens", 0) <= actual):
        context_guard.observe(check, actual)


class _StreamCompletion:
    def __init__(self, *, calibrate: bool = False) -> None:
        self.buffer = b""
        self.completed = False
        self.failed = False
        self.has_output = False
        #: 首次出现**用户可见正文**增量的标志。与 ``has_output`` 分开：后者把
        #: thinking / 工具调用也算作「有输出」（用于会话成功判定），但 TTFT 必须
        #: 只计模型正文——思考、工具状态、usage/元数据帧都不能冒充首 token。
        self.has_visible_text = False
        self.comparable = calibrate
        self.overflow = False

    @staticmethod
    def _visible_text_delta(payload: dict[str, Any]) -> bool:
        """这一帧是否带非空的用户可见模型正文增量。

        只认三种协议的正文 delta：OpenAI chat ``choices[].delta.content``、
        Anthropic ``content_block_delta`` 的 ``text_delta``、Responses 的
        ``response.output_text.delta``。思考（reasoning/thinking）、工具调用、
        纯 usage/状态帧一律不算。
        """
        kind = payload.get("type")
        if kind == "response.output_text.delta":
            delta = payload.get("delta")
            return isinstance(delta, str) and bool(delta.strip())
        if kind == "content_block_delta":
            delta = payload.get("delta")
            if isinstance(delta, dict) and delta.get("type") == "text_delta":
                text = delta.get("text")
                return isinstance(text, str) and bool(text.strip())
            return False
        choices = payload.get("choices")
        if isinstance(choices, list):
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                # 流式 delta；个别 provider 首帧直接给完整 message，也按正文算。
                for key in ("delta", "message"):
                    out = choice.get(key)
                    if not isinstance(out, dict):
                        continue
                    content = out.get("content")
                    if isinstance(content, str) and content.strip():
                        return True
                    # content 也可能是 parts 数组（{"type":"text","text":...}）
                    if isinstance(content, list):
                        for part in content:
                            if (isinstance(part, dict)
                                    and part.get("type") in (None, "text", "output_text")
                                    and isinstance(part.get("text"), str)
                                    and part["text"].strip()):
                                return True
        return False

    def feed(self, chunk: bytes | str) -> None:
        self.buffer += chunk.encode("utf-8") if isinstance(chunk, str) else chunk
        lines = self.buffer.split(b"\n")
        # 只保留有界残行；已解析内容只留下布尔状态，不保留响应正文。
        self.buffer = lines.pop()[-1024 * 1024:]
        for line in lines:
            line = line.strip()
            if line.startswith(b"event:"):
                event = line[6:].strip()
                if event in (b"message_stop", b"response.completed"):
                    self.completed = True
                elif event in (b"error", b"response.failed", b"response.incomplete"):
                    self.failed = True
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                self.completed = True
                continue
            try:
                payload = json.loads(data)
            except (ValueError, TypeError):
                continue
            if not isinstance(payload, dict):
                continue
            if self.comparable:
                self.comparable = _comparable(payload)
            kind = payload.get("type")
            if payload.get("error") or kind in ("error", "response.failed", "response.incomplete"):
                self.overflow |= _overflow(payload.get("response") or payload)
            if "error" in payload or kind in ("error", "response.failed", "response.incomplete"):
                self.failed = True
            if kind in ("message_stop", "response.completed"):
                self.completed = True
            if not self.failed and not self.has_visible_text and self._visible_text_delta(payload):
                self.has_visible_text = True
            delta = payload.get("delta")
            if isinstance(delta, dict) and any(delta.get(key) for key in (
                    "text", "thinking", "partial_json")):
                self.has_output = True
            if kind in ("response.output_text.delta", "response.reasoning_text.delta",
                        "response.reasoning_summary_text.delta",
                        "response.function_call_arguments.delta") and delta:
                self.has_output = True
            block = payload.get("content_block") or payload.get("item")
            if isinstance(block, dict) and block.get("type") in (
                    "tool_use", "function_call", "image_generation_call"):
                self.has_output = True
            choices = payload.get("choices")
            if isinstance(choices, list):
                for choice in choices:
                    if not isinstance(choice, dict):
                        continue
                    output = choice.get("delta") or choice.get("message") or {}
                    if isinstance(output, dict) and any(output.get(key) for key in (
                            "content", "reasoning_content", "reasoning", "tool_calls",
                            "function_call", "images")):
                        self.has_output = True
            if isinstance(choices, list) and any(
                    isinstance(choice, dict) and choice.get("finish_reason") is not None
                    for choice in choices):
                self.completed = True


async def _metrics_stream(inner, metrics, *, provider_id: str, model_id: str,
                          protocol: str, started: float, client: str = "",
                          account_meta: dict[str, Any] | None = None,
                          response_status: int = 200, on_success=None, trace: SendTrace | None = None,
                          context_trace: list[dict] | None = None):
    """流式响应的计数包装：透传所有 chunk，结束时补记（含 TTFT 与流式 usage）。

    带内错误（provider 用正常 SSE 事件报错、生成器正常结束）也记成失败——
    否则就是假绿灯：客户端一个字节没收到，指标却是 200。
    """
    chunk_count = 0
    error = ""
    first_text_ts: float | None = None
    extractor = SSEUsageExtractor() if metrics is not None else None
    err_extractor = SSEErrorExtractor()
    completion = _StreamCompletion(calibrate=bool(context_trace))
    completed = False
    cancelled = False
    try:
        # 只在上游迭代期间恢复本次调度；跨 yield 持有 ContextVar token 会在异任务关闭时失效。
        iterator = aiter(inner)
        while True:
            try:
                if trace is None:
                    chunk = await anext(iterator)
                else:
                    with trace.activate():
                        chunk = await anext(iterator)
            except StopAsyncIteration:
                break
            chunk_count += 1
            if extractor is not None:
                extractor.feed(chunk)
            err_extractor.feed(chunk)
            completion.feed(chunk)
            # 只在首个**用户可见正文**帧打点：思考/工具/错误/usage 帧先到时，
            # TTFT 仍为 null（旧记录也保持 null，不回填假零）。用单调时钟，避免
            # 系统时间回拨把 TTFT 算成负数。
            if first_text_ts is None and completion.has_visible_text:
                first_text_ts = monotonic()
            yield chunk
        # 只在实际耗尽迭代器后提交；finally 也会在取消/GeneratorExit 时运行。
        completed = True
    except (asyncio.CancelledError, GeneratorExit):
        # 客户端中途停止不是成功；已送出的首正文仍保留实测 TTFT。
        cancelled = True
        raise
    except Exception as exc:
        error = f"stream error: {exc}"
        raise
    finally:
        duration_ms = _elapsed_ms(started) if metrics is not None else None
        if not error and err_extractor.message:
            error = f"in-band error: {err_extractor.message}"
        elif not error and completion.failed:
            # Responses 的终态失败不一定带 error 字段。
            error = "in-band stream failure"
        if (completed and completion.completed and completion.has_output and not completion.failed
                and chunk_count and not error and 200 <= response_status < 300
                and on_success is not None):
            on_success()
        # 不在 finally 中 return：那会吞掉流的异常/取消，改变转发语义。
        if metrics is not None:
            if context_trace:
                if completion.overflow or (error and _overflow(error)):
                    context_guard.reset_calibration(context_trace[-1])
                elif (completed and completion.completed and completion.comparable
                      and not completion.failed and not error and 200 <= response_status < 300):
                    # Raccoon 合成流的协议转换会丢扩展标记，再核对原始上游 usage。
                    raw = (account_meta or {}).get("usage") if provider_id == "raccoon" else None
                    if raw is None or _comparable({"usage": raw}):
                        _observe(context_trace[-1], provider_id, extractor.usage)
            _record_stream_metrics(
                metrics, extractor.usage, provider_id=provider_id, model_id=model_id,
                protocol=protocol, duration_ms=duration_ms,
                status=499 if cancelled else (500 if error else response_status),
                client=client, account_meta=account_meta, chunk_count=chunk_count,
                ttft_ms=(round((first_text_ts - started) * 1000)
                         if first_text_ts is not None else None),
                error=error, context_trace=context_trace,
                usage_trace=trace.snapshot(interrupted=not completed or not completion.completed)
                if trace is not None else None,
            )


def _record_stream_metrics(metrics, u, *, provider_id, model_id, protocol, status,
                           duration_ms, ttft_ms, client, account_meta, chunk_count, error,
                           context_trace=None, usage_trace=None):
    credit, credit_estimated = _credit_or_estimate(
        provider_id, model_id, u, account=(account_meta or {}).get("account", ""))
    settled = _frame_credit(account_meta)
    if settled is not None:
        credit = settled
        credit_estimated = not bool(
            isinstance(account_meta, dict)
            and account_meta.get("ag_credit_exact"))
    _remember_baseline(provider_id, model_id, u, (account_meta or {}).get("account", ""))
    metrics.record(provider=provider_id, model=model_id, protocol=protocol,
                   status=status, duration_ms=duration_ms, stream=True, chunk_count=chunk_count,
                   ttft_ms=ttft_ms, error=error, usage_trace=usage_trace,
                   prompt_tokens=u.get("prompt_tokens", 0),
                   completion_tokens=u.get("completion_tokens", 0),
                   cached_tokens=u.get("cached_tokens", 0),
                   credit=credit,
                   credit_estimated=credit_estimated,
                   client=client,
                   account=(account_meta or {}).get("account", ""),
                   **_metric_kwargs(account_meta, context_trace))


# ============================================================================
# 日志辅助函数（body_summary 等，供 routes 与转发逻辑共用）
# ============================================================================

def body_summary(body: dict[str, Any]) -> dict[str, Any]:
    messages = body.get("messages") or []
    message_summary = []
    for item in messages:
        if not isinstance(item, dict):
            continue
        content = item.get("content", "")
        if isinstance(content, str):
            content_length = len(content)
            content_type = "text"
        elif isinstance(content, list):
            content_length = sum(
                len(str(part.get("text", ""))) for part in content if isinstance(part, dict)
            )
            content_type = "parts"
        else:
            content_length = 0
            content_type = type(content).__name__
        message_summary.append({
            "role": item.get("role"),
            "content_type": content_type,
            "content_length": content_length,
        })
    return {
        "model": body.get("model"),
        "stream": bool(body.get("stream")),
        "message_count": len(messages),
        "messages": message_summary,
        "tool_count": len(body.get("tools") or []),
    }


def log_client_request(method: str, path: str, body: dict[str, Any] | None, **client_info) -> None:
    """记录客户端请求的安全摘要，不持久化请求原文。

    ``verbose_llm`` 保持兼容，但只表示输出更多运行诊断，不能突破日志
    红线：token、UID、body 和工具参数均不写入日志。
    """
    state = get_state()
    if client_info.get("session_id"):
        client_info["session_id"] = session_hash(client_info["session_id"])
    if body:
        summary = body_summary(body)
        state.write_log("client_request_summary", method=method, path=path,
                        **client_info, **summary)
    else:
        state.write_log("client_request_summary", method=method, path=path, **client_info)


def log_upstream_request(protocol: str, body: dict[str, Any]) -> None:
    """记录上游请求安全摘要，不持久化请求原文。"""
    state = get_state()
    messages = body.get("messages", [])
    total_chars = sum(
        len(str(m.get("content", "")))
        for m in messages
        if isinstance(m, dict)
    )
    summary = {
        "model": body.get("model"),
        "message_count": len(messages),
        "tool_count": len(body.get("tools", [])),
        "stream": bool(body.get("stream")),
        "total_chars": total_chars,
    }
    state.write_log("upstream_request_summary", protocol=protocol, **summary)
    diagnostic("upstream_request_summary", protocol=protocol, **summary)


def log_upstream_response(protocol: str, text: str, **stats) -> None:
    """记录上游响应的长度、短哈希和状态，不记录正文。"""
    state = get_state()
    common = {
        "protocol": protocol,
        "content_length": len(text),
        "content_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()[:16],
        "safety_message_detected": is_policy_blocked(text),
        **stats,
    }
    diagnostic("response", **common)
    state.write_log("stream_completed" if stats.get("stream") else "response", **common)
