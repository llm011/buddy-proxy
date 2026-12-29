"""首事件闸门的数据结构、流适配与错误体解析（antigravity）。

从 ``provider.py`` 拆出：这一组只做「把上游响应读明白 / 把缓冲行接回原流 /
从错误体里挑日志字段」，不持有 provider 状态，也不发请求。

为什么 ``_Gate`` / ``_ReplayStream`` 不放进公共模块：各通道（codex/kimi/qoder/
raccoon/joycode）都各有一份形状微调过的同名类，合并不划算。这里只是把它们
从 1900 行的 provider 里挪到能一眼看完的地方。
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable

import httpx

from .rate_limit import AccountLease

log = logging.getLogger(__name__)


@dataclass
class _Gate:
    """首事件闸门的判定结果。

    ``lines`` 是闸门持有的**在途行迭代器**（流式判定时创建的那个
    ``resp.aiter_lines()``）。httpx 响应流是一次性消费的：闸门读过之后
    再调 ``resp.aiter_lines()`` 会抛 StreamConsumed，剩余流全丢——所以
    后续「透传剩余流」（_ReplayStream）与「换号前排空」（_drain_and_close）
    都必须续跑这同一个迭代器，不能重新打开。
    """
    resp: httpx.Response
    committed: bool = False  # 已见语义事件：缓冲行必须透传，绝不重放
    buffered: list[str] = field(default_factory=list)  # 闸门期间缓冲的原始 SSE 行
    lines: AsyncIterator[str] | None = None  # 在途行迭代器（流式时非 None）
    payload: dict[str, Any] | None = None  # 非流式：解析好的 JSON
    account_error: bool = False  # 429/403 账号级错误：冷却换号
    code: int = 0
    message: str = ""
    details: list[dict[str, Any]] = field(default_factory=list)  # 结构化 error.details
    retry_after: str = ""  # 重发拿到 HTTP 429 时的 Retry-After 头
    eof: bool = False  # 语义事件前断流/EOF：假成功，换号
    timed_out: bool = False  # eof 的细分：读超时（区别于干净 EOF，调用方要短冷却）
    # 上游只给了 thinking/空内容（message=finishReason）。流式时是 eof 的细分；
    # 非流式没有 EOF 概念，复用同一字段表示「响应存在但无真负载」。
    empty: bool = False
    #: 空流/断流的**结构性证据**，只记形状不记正文（见 ``_empty_evidence``）。
    #: 没有它时 ``finishReason=n/a`` 这一个标签下混着至少四种完全不同的成因，
    #: 定位根因只能靠猜——2026-11-21 那次「重发一次仍空」就是因为看不出
    #: 到底是复用坏连接、非 SSE 错误体、还是 promptFeedback 拦截。
    evidence: dict[str, Any] = field(default_factory=dict)


class _ReplayStream:
    """闸门缓冲行 → 真实流的适配器（先补放缓冲，再接原流）。

    gemini 转换器只用 ``aiter_lines()``/``aclose()``，实现这两个就够了，
    转换器零改动。``lines`` 为闸门的在途迭代器（见 _Gate）：续跑它而不是
    重开 ``resp.aiter_lines()``，否则缓冲行往后的整条流会被 httpx 判为
    二次消费（#67 预存 bug：claude 流式因此完全空流）。
    """

    def __init__(self, resp: httpx.Response, buffered: list[str],
                 lines: AsyncIterator[str] | None = None,
                 on_close: Callable[[int | None, int | None],
                                    Awaitable[float | None]] | None = None,
                 lease: AccountLease | None = None) -> None:
        self._resp = resp
        self._buffered = list(buffered)
        self._lines = lines
        self._on_close = on_close
        self._lease = lease
        self._prompt: int | None = None
        self._completion: int | None = None
        self._probed = False

    def _note_usage(self, line: str) -> None:
        """从上游 SSE 行里挑 token 数（供结算估算判断「这条流真出了内容」）。

        上游每帧都可能带 ``usageMetadata``（累计值），取最后见到的为准；
        解析失败直接忽略——估算旁路不该因为半行 JSON 报错。
        """
        if "usageMetadata" not in line or not line.startswith("data:"):
            return
        try:
            obj = json.loads(line[len("data:"):].strip())
        except Exception:  # noqa: BLE001
            return
        meta = (obj.get("usageMetadata") if isinstance(obj, dict) else None) or {}
        if not isinstance(meta, dict):
            return
        p, c = meta.get("promptTokenCount"), meta.get("candidatesTokenCount")
        if isinstance(p, int) and not isinstance(p, bool):
            self._prompt = p
        if isinstance(c, int) and not isinstance(c, bool):
            self._completion = c

    async def aiter_lines(self) -> AsyncIterator[str]:
        for line in self._buffered:
            self._note_usage(line)
            yield line
        # 闸门流式路径必然带 lines（在途迭代器，续跑它而不是重开 resp）。
        # 没带时原响应可能已被消费过，重开不安全，只能到此为止——缓冲行已经
        # 全部放完，剩余部分不由本适配器兜底。
        if self._lines is not None:
            async for line in self._lines:
                self._note_usage(line)
                yield line

    async def aclose(self) -> None:
        try:
            if self._on_close is not None and not self._probed:
                self._probed = True
                try:
                    await self._on_close(self._prompt, self._completion)
                except Exception as exc:  # noqa: BLE001 - 旁路，绝不影响收尾
                    log.debug("antigravity 流式积分估算失败（忽略）: %s: %s",
                              type(exc).__name__, exc)
            await self._resp.aclose()
        finally:
            if self._lease is not None:
                self._lease.release()


async def _drain_and_close(resp: httpx.Response, stream: bool,
                           lines: AsyncIterator[str] | None = None) -> None:
    """读完丢弃响应体并关闭（换号前必须回收连接，别挂着半开流）。

    ``lines`` 给出时（闸门已消费过响应）续跑迭代器排空；否则才 ``aread()``
    ——对已消费的响应调 aread 会抛 StreamConsumed（异常在 finally 里 aclose
    之前炸出，换号路径被它带崩）。
    """
    try:
        if stream:
            try:
                if lines is not None:
                    async for _ in lines:
                        pass
                elif not resp.is_stream_consumed:
                    await resp.aread()
            except (httpx.HTTPError, httpx.StreamError):
                pass  # 反正是丢弃：排空途中断网不该把换号路径带崩
    finally:
        await resp.aclose()


async def _error_detail(resp: httpx.Response, stream: bool) -> str:
    """从错误响应体抽 ``error.message``（只用于日志/客户端报错文案）。"""
    try:
        if stream:
            await resp.aread()
        payload = resp.json()
    except Exception:  # noqa: BLE001 - 文案而已，拿不到就空着
        return ""
    err = payload.get("error") if isinstance(payload, dict) else None
    return str(err.get("message") or "") if isinstance(err, dict) else ""


#: 429/403 的 ``error.details`` 里值得留的字段。上游把真正原因放这儿
#: （quotaMetric 是哪一档配额、reason 是 RATE_LIMIT/QUOTA_EXHAUSTED…），
#: 而 ``error.message`` 永远是同一句 "Resource has been exhausted"。
_ERROR_DETAIL_KEYS = ("reason", "domain", "quotaMetric", "quotaId", "quotaValue")


async def _error_info_from_response(
    resp: httpx.Response, stream: bool,
) -> tuple[str, str, list[dict[str, Any]]]:
    """返回 ``(error.message, diag摘要, 原始error.details列表)``。

    保留原 ``_error_detail_with_extras`` 二元组接口兼容旧调用与测试；
    本函数额外把 ``details`` 原列表透出给 403/429 分类器做结构化判定
    （``TOS_VIOLATION`` / ``VALIDATION_REQUIRED`` / ``appeal_url`` / 配额字段）。
    """
    try:
        if stream:
            await resp.aread()
        payload = resp.json()
    except Exception:  # noqa: BLE001 - 诊断而已，拿不到就空着
        return "", "", []
    err = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(err, dict):
        return "", "", []
    message = str(err.get("message") or "")
    raw_details = err.get("details")
    details = (
        [item for item in raw_details if isinstance(item, dict)]
        if isinstance(raw_details, list) else []
    )
    if not details:
        return message, "", []
    parts: list[str] = []
    for item in details[:5]:
        picked: dict[str, Any] = {
            "@type": str(item.get("@type") or "")[-60:],
        }
        for key in _ERROR_DETAIL_KEYS:
            if key in item:
                picked[key] = item[key]
        parts.append(json.dumps(picked, ensure_ascii=False))
    joined = "; ".join(parts)
    if not joined:
        return message, "", details
    digest = hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]
    # 截断要看得出来是截断：切在 JSON 中间会留下半截 `{"@type"…`，既难读也
    # 容易被当成上游原始格式去对账。sha256 仍按**完整**串算，方便与上游对账。
    shown = joined if len(joined) <= 400 else joined[:400] + "…"
    return message, f"{shown} (sha256={digest})", details


async def _error_detail_with_extras(
    resp: httpx.Response, stream: bool,
) -> tuple[str, str]:
    """取 ``error.message`` 与 ``error.details`` 的紧凑摘要（429 诊断用）。

    **为什么需要它**：2026-12-02 antigravity 全线 429（三个号同时、连 1 条消息
    的请求也挂）时，日志里只有 "Resource has been exhausted (e.g. check
    quota)."，分不清是额度真耗尽、模型下架，还是地区/资格限制——排查只能靠猜。
    上游其实在 ``error.details`` 里给了结构化原因。

    **为什么只留摘要**：日志纪律不允许整段落 body。这里每个 detail 只取
    ``@type`` 与几个已知字段，整体截断 400 字符再附 sha256 前缀，既能对账
    又不会把上游原文（可能含内部字段）整段写进日志。
    """
    message, diag, _details = await _error_info_from_response(resp, stream)
    return message, diag
