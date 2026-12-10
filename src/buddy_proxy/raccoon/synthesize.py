"""把上游**非流式**响应拆成 SSE 帧（OpenAI / Anthropic 两条出口）。

从 ``provider.py`` 拆出：这两个合成器只读完整 JSON、往客户端吐帧，收尾时
顺手结算积分（会回调 provider 的 ``_balance_now`` / ``_settle_credit``，但不
持有 provider 状态）。provider.py 只管发请求和换号，出口形状放这里单测更直观。

为什么请求一律非流式：见 ``upstream.py`` 的说明——v2 恢复计费后先保留这条
稳定出口，不把「端点修复」与「原生 SSE 切换」耦合在一起。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING, Any, AsyncIterator

from ..core.metrics import ACCOUNT_META
from . import rate_limit

if TYPE_CHECKING:  # 只为类型标注；运行时 provider 会反过来 import 本模块
    from .provider import RaccoonProvider

log = logging.getLogger(__name__)


async def _settle_within(provider: Any, access_token: str,
                         balance_before: float | None,
                         deadline: float | None) -> None:
    """收尾结算积分：读余额，超出剩余预算就跳过。

    ``deadline`` 是 ``forward`` 里 ``time.monotonic() + 60s`` 的绝对时刻
    （不是剩余秒数），在**整次请求**上恒定——见 :func:`stream_deadline` 为什么
    合成流收尾要换一个。

    超时**只跳过结算**、不抛：内容已经发给客户端了，记账失败不该变成流错误；
    ``after=None`` 时 ``_settle_credit`` 会记「—」，不编数字。
    """
    if deadline is None:
        left = _STREAM_SETTLE_BUDGET_S
    else:
        left = deadline - time.monotonic()
    if left <= 0:
        log.info("raccoon 积分结算跳过：请求总时限已用尽")
        return
    try:
        fut = asyncio.ensure_future(
            asyncio.to_thread(provider._balance_now, access_token))
        try:
            after = await asyncio.wait_for(asyncio.shield(fut), timeout=left)
        except asyncio.TimeoutError:
            fut.cancel()
            log.info("raccoon 积分结算跳过：余额查询超出请求总时限")
            return
        provider._settle_credit(ACCOUNT_META.get(), balance_before, after)
    except Exception as exc:  # noqa: BLE001
        # 结算失败不影响已经发出去的内容，但**必须留痕**：静默 pass 会
        # 让「积分对不上」变成无从查起的问题（写这条测试时就踩过：
        # time 没导入导致 NameError 被吞，表现成「结算瞬间完成」）。
        log.warning("raccoon 积分结算失败（合成流）: %s: %s",
                    type(exc).__name__, exc)


def stream_deadline(deadline: float | None) -> float | None:
    """合成流自己的收尾预算：从**现在**（第一帧吐出的时刻）重新起算。

    不能直接复用 ``forward`` 的那个绝对时刻：``forward`` 返回
    ``StreamingResponse`` 之后才轮到客户端消费，慢客户端读到最后一帧时，
    「发送前 + 60s」早就过去了，于是余额查询被整个跳掉、面板积分列一直是
    「—」。合成本身完全是本地动作，本该给「流本身」一份预算。

    先做完接收，再查余额——上游的所有延迟都已经发生在 ``forward`` 里，
    这里要限的只是收尾那次同步 HTTP。所以重新起算**不会**把上游的慢
    重新算进来，60s 上限仍然成立。
    """
    if deadline is None:
        return None
    return time.monotonic() + _STREAM_SETTLE_BUDGET_S


#: 合成流收尾（读余额 + 结算）的预算。与 provider 的 ``_SIDE_CALL_BUDGET_S``
#: 同值：余额查询本来就是「最好有」的旁路动作。这里**不** import provider
#: 常量——provider 反过来 import 本模块，运行时循环依赖会炸。
_STREAM_SETTLE_BUDGET_S = 10.0


def _iter_usable_tool_calls(
    tool_calls: list[Any], finish_reason: str
) -> list[dict[str, Any]]:
    """挑出可以发给客户端的 tool_call，并把 ``index`` 重编号成 0、1、…

    **两条合成路径都必须走这里**，否则修了一条另一条照样漏。

    1. 截断丢弃：被 ``max_tokens`` 截断时上游会把**半截 JSON** 当参数返回
       （实测 sn-kimi-k3-1-pro：``max_tokens=40/50/55`` 都返回 ``'{"path":"src'``
       或 ``'{'``）。原样发给客户端，客户端解析失败后看到的就是
       ``invalid_tool_arguments: must have required property 'pattern'``
       ——像是代理把参数弄丢了，其实根本没传完。丢掉后只剩
       ``finish_reason=length``，客户端按「输出被截断」正常重试。

    2. index 重编号：上游实测**会**自己编号（两个调用返回 0/1），这不是在修
       上游的 bug；但 index 是流式协议里的**聚合键**，客户端按它把增量拼进
       同一个 tool_call，用枚举序号能保证「发出的 index」与「帧顺序」严格
       对应，参数不会落到错误的工具上。
    """
    usable: list[dict[str, Any]] = []
    truncated = finish_reason == "length"
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        if truncated and not _tool_arguments_complete(tc):
            continue  # 半截参数，整条丢弃
        usable.append({**tc, "index": len(usable)})
    return usable


def _tool_arguments_complete(tc: dict[str, Any]) -> bool:
    """这条 tool_call 的参数是否**完整**（可以安全发给客户端）。

    三种「看起来可疑、其实完整」的情况不能误杀：

    1. ``arguments`` 是 **dict**：少数兼容实现不按 OpenAI 规范给字符串。
       ``json.loads(dict)`` 抛 TypeError，按「解析失败 = 半截」处理会把一条
       本来合法的调用丢掉。
    2. ``arguments`` 是**空字符串**：零参工具（``NoArg`` 这类）上游常给
       ``""`` 而不是 ``"{}"``，语义是「没有参数」而非「参数没传完」。
       实测截断到 0 字符时上游压根不返回 tool_call，所以空串只可能是零参。
    3. ``arguments`` 缺失或 None：同上，等价于 ``{}``。
    """
    raw = ((tc.get("function") or {}).get("arguments"))
    if raw is None or isinstance(raw, dict):
        return True
    if not isinstance(raw, str):
        return False
    if not raw.strip():
        return True  # 零参工具："" / "   "
    try:
        json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return False
    return True


def _sanitize_payload_tool_calls(payload: Any) -> Any:
    """**非流式**返回前清洗 tool_calls：截断的半截参数一律删掉。

    非流式路径（``forward`` 里 ``return JSONResponse(content=payload)``）直接
    把上游 JSON 原样回给客户端，**根本不经过** ``_synthesize_*`` 那两条合成
    路径。所以只在合成路径里加过滤是不够的——实测复现：``max_tokens=40/50/55``
    时非流式仍然返回 ``arguments: '{'``，客户端照旧报
    ``invalid_tool_arguments: must have required property 'pattern'``。

    两条路径的判定必须一致，都走 :func:`_iter_usable_tool_calls`；区别只是
    这里改的是完整 payload（``choices[i].message.tool_calls``），不是流式帧。
    """
    if not isinstance(payload, dict):
        return payload
    choices = payload.get("choices")
    if not isinstance(choices, list):
        return payload
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message")
        if not isinstance(message, dict):
            continue
        tool_calls = message.get("tool_calls")
        if not isinstance(tool_calls, list):
            continue
        finish_reason = choice.get("finish_reason") or ""
        usable = _iter_usable_tool_calls(tool_calls, finish_reason)
        if len(usable) == len(tool_calls):
            continue  # 没有需要丢的，保持上游原样
        if usable:
            message["tool_calls"] = usable
        else:
            # 全被丢了：删掉字段而不是留空数组——空数组会让部分客户端
            # 认为「有工具调用但内容为空」，删掉才等价于「这轮没有工具调用」。
            message.pop("tool_calls", None)
    return payload


async def _synthesize_openai_stream(
    payload: dict[str, Any],
    model: str,
    *,
    lease: rate_limit.Lease | None = None,
    provider: "RaccoonProvider | None" = None,
    access_token: str = "",
    balance_before: float | None = None,
    deadline: float | None = None,
) -> AsyncIterator[str]:
    """把非流式 OpenAI 响应拆成 SSE 帧。

    帧序列（与 v2 上游的真实流式行为对齐）：
    1. ``role`` 帧（``delta: {"role": "assistant"}``）
    2. ``reasoning_content`` 帧（如果有，放在 content 之前）
    3. ``content`` 帧（完整文本，一帧发完——非流式拿到的就是完整文本）
    4. ``tool_calls`` 帧（如果有，每个 tool_call 一帧）
    5. ``finish_reason`` 帧（``delta: {}, finish_reason: "stop"``）
    6. ``usage`` 帧（``choices: []`` + ``usage``，OpenAI 兼容口径）
    7. ``[DONE]``

    收尾时结算积分 + 释放 lease（与 _ReplayStream.aclose 同一条路径）。
    """
    try:
        choices = payload.get("choices") or []
        choice = choices[0] if choices else {}
        message = choice.get("message") or {}
        finish_reason = choice.get("finish_reason") or "stop"
        chunk_id = payload.get("id") or ""
        created = payload.get("created") or 0
        model_name = payload.get("model") or model
        usage = payload.get("usage")

        def _chunk(delta: dict[str, Any], fr: str | None = None) -> str:
            c: dict[str, Any] = {
                "id": chunk_id, "object": "chat.completion.chunk",
                "created": created, "model": model_name,
                "choices": [{"index": 0, "delta": delta, "finish_reason": fr}],
            }
            return f"data: {json.dumps(c, ensure_ascii=False)}\n\n"

        # 1. role 帧
        yield _chunk({"role": "assistant"})

        # 2. reasoning_content（如果有）
        reasoning = message.get("reasoning_content")
        if reasoning:
            yield _chunk({"reasoning_content": reasoning})

        # 3. content
        content = message.get("content")
        if content:
            yield _chunk({"content": content})

        # 4. tool_calls（截断丢弃 + index 重编号都在 _iter_usable_tool_calls 里）
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            for tc in _iter_usable_tool_calls(tool_calls, finish_reason):
                yield _chunk({"tool_calls": [tc]})

        # 5. finish_reason
        yield _chunk({}, fr=finish_reason)

        # 6. usage（OpenAI 兼容：choices 为空 + usage 字段）
        if usage:
            usage_chunk = {
                "id": chunk_id, "object": "chat.completion.chunk",
                "created": created, "model": model_name,
                "choices": [], "usage": usage,
            }
            yield f"data: {json.dumps(usage_chunk, ensure_ascii=False)}\n\n"

        # 7. [DONE]
        yield "data: [DONE]\n\n"

        # 结算积分 + 写 usage 到 meta
        if usage:
            meta = ACCOUNT_META.get()
            if isinstance(meta, dict):
                meta["usage"] = usage
        if provider and access_token:
            await _settle_within(provider, access_token, balance_before,
                                 stream_deadline(deadline))
    finally:
        if lease is not None:
            lease.release()


async def _synthesize_anthropic_stream(
    payload: dict[str, Any],
    model: str,
    *,
    lease: rate_limit.Lease | None = None,
    provider: "RaccoonProvider | None" = None,
    access_token: str = "",
    balance_before: float | None = None,
    deadline: float | None = None,
) -> AsyncIterator[str]:
    """把非流式 OpenAI 响应转成 Anthropic Messages 事件流。

    复用 ``AnthropicStreamConverter``：把非流式响应拆成 OpenAI chunk 喂给它，
    它负责转成 Anthropic 事件。与 ``_to_anthropic_openai_stream`` 同一条路径，
    只是输入来源不同（那里是上游 SSE 流，这里是本地合成的 chunk）。
    """
    from ..protocols.anthropic_adapter import AnthropicStreamConverter

    converter = AnthropicStreamConverter(model)

    def _emit(name: str, data: dict[str, Any]) -> str:
        return (f"event: {name}\ndata: "
                f"{json.dumps(data, ensure_ascii=False)}\n\n")

    try:
        choices = payload.get("choices") or []
        choice = choices[0] if choices else {}
        message = choice.get("message") or {}
        finish_reason = choice.get("finish_reason") or "stop"
        chunk_id = payload.get("id") or ""
        created = payload.get("created") or 0
        model_name = payload.get("model") or model
        usage = payload.get("usage")

        def _chunk(delta: dict[str, Any], fr: str | None = None) -> dict[str, Any]:
            return {
                "id": chunk_id, "object": "chat.completion.chunk",
                "created": created, "model": model_name,
                "choices": [{"index": 0, "delta": delta, "finish_reason": fr}],
            }

        # 逐帧喂给转换器
        chunks = [
            _chunk({"role": "assistant"}),
        ]
        reasoning = message.get("reasoning_content")
        if reasoning:
            chunks.append(_chunk({"reasoning_content": reasoning}))
        content = message.get("content")
        if content:
            chunks.append(_chunk({"content": content}))
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            # 与 _synthesize_openai_stream 共用同一份判定：截断丢弃 + index 重编号。
            for tc in _iter_usable_tool_calls(tool_calls, finish_reason):
                chunks.append(_chunk({"tool_calls": [tc]}))
        chunks.append(_chunk({}, fr=finish_reason))
        # usage 必须单独成帧喂进去：``AnthropicStreamConverter.feed_chunk`` 是从
        # ``chunk["usage"]`` 里取的（见 anthropic_adapter.py:535），不喂的话
        # message_delta 里的 input_tokens/output_tokens 恒为 0——面板和 metrics
        # 都会显示「没有 token」。这一帧按 OpenAI 口径是 choices=[] + usage。
        if isinstance(usage, dict):
            chunks.append({
                "id": chunk_id, "object": "chat.completion.chunk",
                "created": created, "model": model_name,
                "choices": [], "usage": usage,
            })

        for chunk in chunks:
            for name, data in converter.feed_chunk(chunk):
                yield _emit(name, data)
        for name, data in converter.finish():
            yield _emit(name, data)

        # 结算积分 + 写 usage 到 meta
        if usage:
            meta = ACCOUNT_META.get()
            if isinstance(meta, dict):
                meta["usage"] = usage
        if provider and access_token:
            await _settle_within(provider, access_token, balance_before,
                                 stream_deadline(deadline))
    except asyncio.CancelledError:
        # 客户端断连必须原样往上抛。下面的 ``except Exception`` 吞不到它
        # （CancelledError 是 BaseException），但写上是为了让「这里也考虑过
        # 断连」这件事可见，而不是靠读者记得 Python 的类层级。
        raise
    except Exception as exc:  # noqa: BLE001
        log.warning("raccoon anthropic synthesize aborted: %s: %s",
                    type(exc).__name__, exc)
        for name, data in converter.close_open_blocks():
            yield _emit(name, data)
        yield _emit("error", {"type": "error",
                              "error": {"type": "api_error", "message": str(exc)}})
    finally:
        if lease is not None:
            lease.release()
