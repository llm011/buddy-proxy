"""首事件闸门 / 重放流 / 内层流拆解（Qoder）。

从 ``provider.py`` 拆出：qoder 上游回的是 COSY **SSE 信封**，闸门按信封帧
定性（语义 / 账号级错误 / 10605 排队 / 心跳），这段状态机独立于「选号 + 发请求」，
单独放着才好对着真实帧调。

两种错误语义在这里分叉，改之前先看 ``_classify_frame``：
- 112/429/401 → 账号级，冷却换号；
- 10605 → 排队，原地等 ``retryAfterSeconds`` 后重放，**不冷却**。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

import httpx

from .convert import _unwrap
from .errors import _sse_error, _upstream_error

log = logging.getLogger(__name__)

#: 整轮流式上限（防止挂死连接长期占用）。定义留在 provider 会成环（provider
#: 反过来 import 本模块），所以落在这里，provider 从本模块取。
STREAM_TIMEOUT_S = 600.0

#: 首事件闸门缓冲行上限（防异常上游无界攒内存）。
_GATE_BUFFER_MAX_LINES = 256

#: 载荷自带 ``retryAfterSeconds``（实测 2s / 30s 两档）与 ``serviceAvailable``，
#: 同账号等过这段时间就能出流（实测 15s、60s 后复现可用）。所以按它给的时长
#: 原地等待后重放首事件闸门，**不冷却、不换号**——账号是好的，换号也躲不开
#: （实测两个 CN 号同时被挡）。
#: 单账号内的重放轮数上限（总时长另受下面的请求级预算约束）。
_QUEUE_WAIT_MAX_ROUNDS = 2
#: 排队等待的**请求级总预算**（跨账号、跨轮次累计，不随账号重置）。
#: 2026-12-15 实测：一个账号排两轮各 60s，耗尽后换号才成功，TTFT 122s。
#: 超过这个时长就放弃排队、对外报 429，交由 model_order 尽早换档。
#: 同时是单次等待的封顶（防上游给个离谱的大数把请求挂死）。
_QUEUE_WAIT_MAX_S = 60.0


@dataclass
class _Gate:
    """首事件闸门的判定结果（qoder 上游是 SSE 信封，闸门按**信封帧**消费）。"""
    resp: httpx.Response
    committed: bool = False
    buffered: list[str] = field(default_factory=list)  # 闸门期间缓冲的原始 SSE 行
    lines: Any = None  # 在途行迭代器（续跑/排空都用它，不重开 aiter_lines）
    account_error: bool = False
    code: int = 0
    message: str = ""
    eof: bool = False
    #: 10605 排队：上游要求的等待秒数（>0 表示这不是真错误，等一下重试即可）。
    queue_wait_s: float = 0.0


def _queue_wait_seconds(error: str) -> float | None:
    """从 10605 错误链里挖出上游要求的等待秒数；非 10605 返回 ``None``。

    上游把真正的载荷埋了三层（信封 ``body`` → ``{"code":"10605","message":...}``
    → 内层 JSON 才有 ``retryAfterSeconds``），而且 ``_unwrap`` 已把最外层拍平成
    一行文本，所以这里顺着 ``message`` 逐层 ``json.loads`` 往下钻。挖不到就退
    到 :data:`_QUEUE_WAIT_MAX_S`——既然认出了 10605，等一会儿总比立刻失败好。
    """
    if "10605" not in error:
        return None
    payload: Any = error
    for _ in range(4):  # 层数有限，防环
        if isinstance(payload, dict):
            secs = payload.get("retryAfterSeconds")
            if isinstance(secs, (int, float)):
                return min(float(secs), _QUEUE_WAIT_MAX_S)
            # 10605 内层给了 serviceAvailable=false 时上游确实在排空，
            # 但仍按 retryAfterSeconds 走；这里只做兜底取值。
            payload = payload.get("message")
            continue
        if not isinstance(payload, str):
            break
        text = payload.strip()
        start = text.find("{")
        if start < 0:
            break
        try:
            payload = json.loads(text[start:])
        except ValueError:
            # 错误串后面常挂 ``| code=403`` 之类的尾巴（``_describe_upstream_error``
            # 拼的），整体 json.loads 必失败——退到 raw_decode 只吃第一个对象。
            try:
                payload = json.JSONDecoder().raw_decode(text, start)[0]
            except ValueError:
                break
    return _QUEUE_WAIT_MAX_S


def _classify_frame(payload: str) -> str:
    """单个上游信封帧定性：``account_error`` / ``queue_wait`` / ``semantic`` / ``wait``。

    - 带内错误（:func:`_unwrap` 给出 error——含 envelope 顶层带 code 的权益门
      帧）→ 挖 ``code``：112/429/401 是账号级（权益门/额度/token 失效）冷却换号；
      **10605 是排队**，返回 ``queue_wait:<秒数>`` 交给闸门原地等待重放；
      其余请求级错误原样透传。
    - 内层 chunk 带 ``choices``/``usage`` → 语义已至（committed）。
    - 尾帧/心跳（无 body 无 code）→ 继续等。
    """
    inner, error, _done = _unwrap(payload)
    if error is not None:
        wait = _queue_wait_seconds(error)
        if wait is not None:
            return f"queue_wait:{wait}"
        code = 0
        try:
            frame = json.loads(payload)
            code = int((frame or {}).get("code") or 0)
            if not code and isinstance((frame or {}).get("body"), str):
                # 线上 qoderintl 的 112 也会藏在 COSY body 内层：_unwrap 已认出
                # 错误，但这里只看外层 code 就会漏判成 semantic，客户端收到 502
                # 而不是冷却换号（2026-11-21 slay 零额度账号实测）。
                chunk = json.loads(frame["body"])
                code = int((chunk or {}).get("code") or 0)
        except (ValueError, TypeError):
            pass
        if code in (112, 429, 401):
            return f"account_error:{code}:{error}"
        # 请求级错误：交给后续拆解当语义透传（转换器会发 error 事件收尾）
        return "semantic"
    if inner is not None:
        return "semantic"
    return "wait"


async def _gate_first_event(resp: httpx.Response, stream: bool) -> _Gate:
    """压住第一个上游事件再决定透传还是换号。

    流式：缓冲原始 SSE 行直到第一条能定性的信封帧——内层 chunk（语义已至）
    即 committed（缓冲行随透传补放）；带内错误帧按 code 分类；尾帧/心跳继续等；
    语义事件前断流/EOF 按 eof 处理（换号，防「200 空流假成功」）。非流式：COSY
    面恒为 SSE 信封，``stream=False`` 也走同一套行缓冲（由调用方聚合）。
    """
    buffered: list[str] = []
    lines = resp.aiter_lines()
    try:
        async for line in lines:
            buffered.append(line)
            if len(buffered) > _GATE_BUFFER_MAX_LINES:
                return _Gate(resp=resp, committed=True, buffered=buffered, lines=lines)
            stripped = line.strip()
            if not stripped.startswith("data:"):
                continue
            payload = stripped[5:].strip()
            if not payload:
                continue
            verdict = _classify_frame(payload)
            if verdict.startswith("queue_wait:"):
                _, _, secs = verdict.partition("queue_wait:")
                try:
                    wait = float(secs)
                except ValueError:
                    wait = _QUEUE_WAIT_MAX_S
                return _Gate(resp=resp, code=10605, queue_wait_s=wait, lines=lines)
            if verdict.startswith("account_error:"):
                _, _, rest = verdict.partition("account_error:")
                code_s, _, message = rest.partition(":")
                try:
                    code = int(code_s)
                except ValueError:
                    code = 0
                return _Gate(resp=resp, account_error=True, code=code,
                             message=message, lines=lines)
            if verdict == "semantic":
                return _Gate(resp=resp, committed=True, buffered=buffered, lines=lines)
            # 尾帧/心跳：继续等下一条
    except httpx.TimeoutException:
        return _Gate(resp=resp, eof=True, lines=lines)
    except httpx.HTTPError:
        return _Gate(resp=resp, eof=True, lines=lines)
    return _Gate(resp=resp, eof=True, lines=lines)


class _ReplayStream:
    """闸门缓冲行 → 真实流的适配器（先补放缓冲，再接原流）。

    下游只用 ``aiter_lines()``/``aclose()``。``lines`` 为闸门的在途迭代器：
    续跑它而不是重开 ``resp.aiter_lines()``，否则会被 httpx 判为二次消费
    （kimi #72 同坑：claude 流式因此完全空流）。
    """

    def __init__(self, resp: httpx.Response, buffered: list[str], lines: Any,
                 client: httpx.AsyncClient) -> None:
        self._resp = resp
        self._buffered = list(buffered)
        self._lines = lines
        self._client = client

    async def aiter_lines(self) -> AsyncIterator[str]:
        for line in self._buffered:
            yield line
        if self._lines is not None:
            async for line in self._lines:
                yield line
        else:  # pragma: no cover - 闸门路径必然带 lines
            async for line in self._resp.aiter_lines():
                yield line

    async def aclose(self) -> None:
        await self._resp.aclose()
        await self._client.aclose()


async def _drain_and_close(resp: httpx.Response, client: httpx.AsyncClient,
                           lines: Any = None) -> None:
    """读完丢弃响应体并关闭（换号前必须回收连接，别挂着半开流）。"""
    try:
        if lines is not None:
            try:
                async for _ in lines:
                    pass
            except (httpx.HTTPError, httpx.StreamError):
                pass
        elif not resp.is_stream_consumed:
            await resp.aread()
    finally:
        await resp.aclose()
        await client.aclose()


async def _stream_inner(replay: _ReplayStream, model: str) -> AsyncIterator[bytes]:
    """拆 COSY 信封，把内层 OpenAI chunk 原样下游（带内错误转 OpenAI error 帧）。"""
    started = time.time()
    try:
        async for line in replay.aiter_lines():
            if time.time() - started > STREAM_TIMEOUT_S:
                log.warning("qoder 流超时（%.0fs），中止", STREAM_TIMEOUT_S)
                break
            raw = line.strip()
            if not raw or raw.startswith("event:"):
                continue
            if not raw.startswith("data:"):
                continue
            payload = raw[5:].strip()
            inner, error, done = _unwrap(payload)
            if error is not None:
                log.warning("qoder 上游带内错误 (%s): %s", model, error)
                yield _sse_error(error)
                yield b"data: [DONE]\n\n"
                return
            if done:
                yield b"data: [DONE]\n\n"
                return
            if inner is not None:
                yield f"data: {inner}\n\n".encode()
    except httpx.HTTPError as exc:
        log.warning("qoder 流中断: %s", exc)
        yield _sse_error(f"上游流中断: {exc}")
        yield b"data: [DONE]\n\n"
    finally:
        await replay.aclose()


async def _collect_inner(resp: httpx.Response, client: httpx.AsyncClient,
                         lines: Any, buffered: list[str],
                         model: str) -> dict[str, Any] | None:
    """非流式：聚合内层 chunk 成一个 ``chat.completion``。"""
    created = int(time.time())
    content: list[str] = []
    reasoning: list[str] = []
    finish_reason: str | None = None
    usage: dict[str, Any] | None = None
    tool_calls: dict[int, dict[str, Any]] = {}
    error: str | None = None

    async def _lines() -> AsyncIterator[str]:
        for line in buffered:
            yield line
        if lines is not None:
            async for line in lines:
                yield line
        else:  # pragma: no cover
            async for line in resp.aiter_lines():
                yield line

    try:
        async for line in _lines():
            raw = line.strip()
            if not raw.startswith("data:"):
                continue
            inner, err, done = _unwrap(raw[5:].strip())
            if err is not None:
                error = err
                break
            if done:
                break
            if inner is None:
                continue
            try:
                chunk = json.loads(inner)
            except ValueError:
                continue
            choices = chunk.get("choices") or []
            if choices:
                choice = choices[0] or {}
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    content.append(str(delta["content"]))
                if delta.get("reasoning_content"):
                    reasoning.append(str(delta["reasoning_content"]))
                for call in delta.get("tool_calls") or []:
                    idx = int(call.get("index") or 0)
                    slot = tool_calls.setdefault(
                        idx, {"id": "", "type": "function",
                              "function": {"name": "", "arguments": ""}}
                    )
                    if call.get("id"):
                        slot["id"] = call["id"]
                    fn = call.get("function") or {}
                    if fn.get("name"):
                        slot["function"]["name"] = fn["name"]
                    if fn.get("arguments"):
                        slot["function"]["arguments"] += str(fn["arguments"])
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
            if chunk.get("usage"):
                usage = chunk["usage"]
    except httpx.HTTPError as exc:
        error = f"上游流中断: {exc}"
    finally:
        await resp.aclose()
        await client.aclose()

    if error is not None:
        raise _upstream_error(error)

    message: dict[str, Any] = {"role": "assistant", "content": "".join(content) or None}
    if tool_calls:
        message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)

    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason or "stop",
            }
        ],
        "usage": usage
        or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }
