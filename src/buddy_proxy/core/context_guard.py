"""上下文窗口守卫：转发前按**目标通道的真实窗口**预检，超了就本地截断历史。

## 为什么需要

聚合模型对外（``/v1/models``）声明的 ``context_window`` 取的是 failover 链里
**最大**的那个通道（见 ``model_aggregate`` 对窗口不取最小值的设计——避免小通道
把大通道的长上下文能力压没）。但请求实际落到哪个通道是运行时决定的：zcode 的
``glm-5.4`` 是 1M，trae 的 ``glm-5.4`` 只有 116k。客户端（DSH 等）按声明的 1M
管理上下文、决定何时 compact，当 zcode 被 429 限流、failover 切到 trae 时，
几百 k 的上下文 >> 116k，上游直接报 ``4026 context length has exceeded``——
请求硬失败，compact 也救不回来。

2026-11-25 实测：17 次 4026 全是 ``glm-5.4`` 走 trae，失败时上游连 usage 都不回
（``prompt_tokens=0``）。trae 成功请求里最大才 4080 token。

## 做什么

在跨通道派发层（``codebuddy_provider.forward._dispatch_once``）派发**之前**：

1. 查这个 ``(provider, model)`` 的真实上下文窗口（``provider.models()`` 里的
   ``context_window`` / ``max_input``）；
2. 估算当前请求体的 token 量；
3. 若估算 > 窗口 × 安全系数（0.88），**截断消息历史**（保留 system + 最新一条，
   从最旧的中间消息整条丢），构造一个**新 body 副本**发出去——原 body 不动，
   下一个候选通道（更大窗口）仍能拿全量。

不引入新失败：拿不到窗口、估算失败、或 body 没有可截断的 messages，就**原样放
行**——最差也只是退回到今天的行为（上游可能 4026），不会因为 guard 本身把一个
本来能成的请求搞挂。

## 窗口数据的获取

各 provider 把窗口填进 ``models()`` 的时机不一：trae 只在 ``refresh_models()``
后才有（静态底表不带），而它没有启动 warmup，刚启动时 ``models()`` 是空的。
所以本模块**按需触发一次 refresh**（带超时、provider 级锁防并发重复），成功后
缓存进 ``_WINDOW_CACHE``，之后零开销。refresh 失败/无窗口的 ``(provider,model)``
进 ``_NO_WINDOW``，避免每个请求都重试 refresh。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from . import context_calibration
from .context_calibration import observe as observe, reset_calibration as reset_calibration

log = logging.getLogger(__name__)

#: 估算超过窗口的这个比例就截断。留 12% 给 system 提示、工具定义、以及估算误差
#: （无 tiktoken，按 json 字符粗估；宁多截一点，也不要让上游报 4026）。
_SAFETY_RATIO = 0.88

#: 估算用的「字符/token」换算：json 序列化后的字符数 ÷ 3。中文 UTF-8 多字节，
#: 英文 4 字符/token，÷3 对两者都偏保守（高估），符合「宁多勿少」。
_CHARS_PER_TOKEN = 3.0

#: 单段识别出的 base64 媒体负载（图片 / PDF 等 document / 未知 data URI）
#: 的保守固定 token 预算。高分辨率图片在主流视觉模型（Claude ~1600、OpenAI
#: high detail、Gemini）里通常远低于 2000 tokens；此前按 base64 字符 ÷ 3
#: 计算会把 4MB 图片错估成 1.3M+ tokens，直接打爆 input_limits 和窗口预算。
_MEDIA_TOKEN_BUDGET = 2000

#: 触发 base64 负载剥离的最小字符长度，避免把文档/示例里的短字符串
#: （如 ``data:image/png;base64,abc``）误当成大图计入 2000 tokens。
_MIN_BASE64_LEN = 256

#: 结构化媒体块（Anthropic source / Gemini inlineData）和嵌套容器的递归上限，
#: 防止异常深嵌套触发 RecursionError。
_MAX_SCAN_DEPTH = 64

#: 匹配嵌入在任意字符串里的 ``data:<mime>;base64,<payload>``。
#: 各段使用互不重叠的字符类并由 ``/`` ``;`` ``=`` ``,`` 明确分隔，避免回溯爆炸。
_DATA_URI_RE = re.compile(
    r"data:[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+"
    r"(?:;[A-Za-z0-9_.+-]+=[A-Za-z0-9_.+-]+)*;base64,([A-Za-z0-9+/=_-]+)"
)

#: 校验结构化媒体块里的 ``data`` 是否为合法 base64 字符集（允许 MIME 换行）。
#: 全串校验避免「前 256 字符是 base64、后面拼大段正文」绕过文本计数。
_B64_CHARS_RE = re.compile(r"[A-Za-z0-9+/=_\r\n-]+")

#: ``(provider_id, model_id_lower) -> window`` 正向缓存。
_WINDOW_CACHE: dict[tuple[str, str], int] = {}
#: 确认取不到窗口的键，避免每个请求反复触发 refresh。
_NO_WINDOW: set[tuple[str, str]] = set()
#: provider 级 refresh 进行中的标记，防并发重复打上游。
_refreshing: set[str] = set()
_refresh_lock = asyncio.Lock()
#: 单次 refresh 最长等待（秒）。trae/qoder 拉目录偶尔慢，超时就放行不拦请求。
_REFRESH_TIMEOUT_S = 8.0


_INPUT_FIELDS = ("messages", "tools", "system", "prompt", "input", "response_format", "tool_choice")
_ANTHROPIC_MEDIA_TYPES = frozenset({"image", "document"})
_GEMINI_INLINE_KEYS = frozenset({"inlineData", "inline_data"})


@dataclass
class _MediaStats:
    media_count: int = 0
    media_bytes: int = 0
    excluded_chars: int = 0


def _b64_decoded_bytes(payload_len: int, tail: str) -> int:
    end = tail.rstrip("\r\n")
    padding = 2 if end.endswith("==") else (1 if end.endswith("=") else 0)
    return max(0, (payload_len * 3) // 4 - padding)


def _record_b64_payload(data: str, stats: _MediaStats) -> None:
    if "\n" in data or "\r" in data:
        nl = data.count("\n")
        cr = data.count("\r")
        # JSON 序列化会把换行转义为 2 字符（\n -> \\n），扣除量须与 json.dumps 对齐。
        stats.excluded_chars += len(data) + nl + cr
        payload_len = len(data) - nl - cr
    else:
        stats.excluded_chars += len(data)
        payload_len = len(data)
    stats.media_count += 1
    stats.media_bytes += _b64_decoded_bytes(payload_len, data[-4:])


def _is_base64_payload(data: Any) -> bool:
    return (
        isinstance(data, str)
        and len(data) >= _MIN_BASE64_LEN
        and _B64_CHARS_RE.fullmatch(data) is not None
    )


def _scan_string(text: str, stats: _MediaStats) -> None:
    if len(text) < _MIN_BASE64_LEN or ";base64," not in text or "data:" not in text:
        return
    for match in _DATA_URI_RE.finditer(text):
        payload = match.group(1)
        if len(payload) >= _MIN_BASE64_LEN:
            _record_b64_payload(payload, stats)


def _scan_media(value: Any, stats: _MediaStats, active: set[int], depth: int = 0) -> None:
    if value is None or depth >= _MAX_SCAN_DEPTH:
        return
    if isinstance(value, str):
        _scan_string(value, stats)
        return
    if isinstance(value, dict):
        obj_id = id(value)
        if obj_id in active:
            return
        active.add(obj_id)
        try:
            skip_key: str | None = None
            raw_type = value.get("type")
            source = value.get("source")
            if (
                isinstance(raw_type, str)
                and raw_type.lower() in _ANTHROPIC_MEDIA_TYPES
                and isinstance(source, dict)
                and str(source.get("type") or "").lower() == "base64"
                and _is_base64_payload(source.get("data"))
            ):
                _record_b64_payload(source["data"], stats)
                # 跳过 source.data 避免二次扫描；其余字段仍照常遍历防漏计正文。
                skip_key = "source"
                source_id = id(source)
                if source_id not in active:
                    active.add(source_id)
                    try:
                        for sk, sv in source.items():
                            if sk != "data":
                                _scan_media(sv, stats, active, depth + 2)
                    finally:
                        active.discard(source_id)

            for key, item in value.items():
                if key == skip_key:
                    continue
                if key in _GEMINI_INLINE_KEYS and isinstance(item, dict):
                    mime = item.get("mimeType") if "mimeType" in item else item.get("mime_type")
                    if (mime is None or isinstance(mime, str)) and _is_base64_payload(item.get("data")):
                        _record_b64_payload(item["data"], stats)
                        inline_id = id(item)
                        if inline_id not in active:
                            active.add(inline_id)
                            try:
                                for ik, iv in item.items():
                                    if ik != "data":
                                        _scan_media(iv, stats, active, depth + 2)
                            finally:
                                active.discard(inline_id)
                        continue
                _scan_media(item, stats, active, depth + 1)
        finally:
            active.discard(obj_id)
        return
    if isinstance(value, (list, tuple)):
        obj_id = id(value)
        if obj_id in active:
            return
        active.add(obj_id)
        try:
            for item in value:
                _scan_media(item, stats, active, depth + 1)
        finally:
            active.discard(obj_id)


def measure_body(body: dict[str, Any]) -> dict[str, int]:
    """按 JSON 字符数估算文本，并对识别出的 base64 媒体负载按固定预算计 token。

    ``*_length`` 保留原始序列化字符数供排障对照；仅在存在媒体负载时附加
    ``media_count`` / ``media_bytes``，保持纯文本场景返回结构不变。候选间只共享
    数字，不保留正文。
    """
    messages = body.get("messages")
    result = {"message_count": len(messages) if isinstance(messages, list) else 0}
    stats = _MediaStats()
    total_chars = 0
    for key in _INPUT_FIELDS:
        val = body.get(key)
        length = 0
        if val is not None:
            _scan_media(val, stats, set())
            try:
                length = len(json.dumps(val, ensure_ascii=False, default=str))
            except (TypeError, ValueError):
                raw_str = str(val)
                length = len(raw_str)
        result[f"{key}_length"] = length
        total_chars += length
    text_chars = max(0, total_chars - stats.excluded_chars)
    text_tokens = int(text_chars / _CHARS_PER_TOKEN) + 1 if text_chars else 0
    result["raw_tokens"] = text_tokens + stats.media_count * _MEDIA_TOKEN_BUDGET
    if stats.media_count:
        result["media_count"] = stats.media_count
        result["media_bytes"] = stats.media_bytes
    return result


def preflight(measurement: dict[str, int], provider: str, model: str, protocol: str,
              window: int | None) -> dict[str, Any]:
    """严格预检快照；只接收渠道标识、实际模型名和协议名。"""
    fields = ("raw_tokens", "message_count", *(f"{key}_length" for key in _INPUT_FIELDS))
    check: dict[str, Any] = {}
    for key in fields:
        value = measurement.get(key)
        check[key] = value if type(value) is int and value >= 0 else 0
    for key in ("media_count", "media_bytes"):
        value = measurement.get(key)
        if type(value) is int and value > 0:
            check[key] = value
    for key, label in (("provider", provider), ("model", model), ("protocol", protocol)):
        check[key] = label if isinstance(label, str) and len(label) <= 512 else ""
    if type(window) is not int or window <= 0:
        window = None
    check.update(window=window, input_budget=window_budget(window))
    return context_calibration.snapshot(check)


def estimate_body_tokens(body: dict[str, Any]) -> int:
    """保守估算请求体的 token 量（高估优先）。

    只算会进模型上下文的部分：``messages`` / ``tools`` / ``system`` /
    ``prompt`` / ``input`` 等。序列化成 JSON 后按字符数 ÷ 3 估。没有精确
    tokenizer 的代价是误差，但用于「该不该截断」的二值决策足够——只要稳定
    高估，就不会漏截导致上游 4026。
    """
    return measure_body(body)["raw_tokens"]


def window_from_models(provider: Any, model_id: str) -> int | None:
    """从 ``provider.models()`` 同步取该模型的窗口；取不到返回 None。

    ``models()`` 可能返回 dict 或其它可迭代对象（各通道实现不一），不是 list 时
    按可迭代遍历；遍历本身抛错也只当「没有窗口」——预检不能在热路径上把正常
    请求弄挂。
    """
    if provider is None or not model_id:
        return None
    models_fn = getattr(provider, "models", None)
    if not callable(models_fn):
        return None
    try:
        models = models_fn() or []
        rows = models.values() if isinstance(models, dict) else models
    except Exception as exc:  # noqa: BLE001 - models() 不该抛，抛了当没窗口
        log.warning("context_guard: %s.models() 抛错: %s",
                    getattr(provider, "id", "?"), exc)
        return None
    target = model_id.lower()
    try:
        for m in rows:
            if not isinstance(m, dict):
                continue
            if str(m.get("id") or "").lower() != target:
                continue
            for key in ("context_window", "max_input", "maxAllowedSize"):
                val = m.get(key)
                if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                    return val
                if isinstance(val, str) and val.isdigit() and int(val) > 0:
                    return int(val)
    except Exception as exc:  # noqa: BLE001 - 同上：迭代到一半出错也当没窗口
        log.warning("context_guard: %s.models() 遍历出错: %s",
                    getattr(provider, "id", "?"), exc)
        return None
    return None


#: 旧名（早期只有同步读取这一层，名字带下划线）；外部调用方仍按旧名导入。
_window_from_models = window_from_models


async def get_window(provider: Any, model_id: str) -> int | None:
    """取 ``(provider, model)`` 的真实上下文窗口（token），带缓存与按需 refresh。

    返回 None 表示拿不到（该 provider 不声明窗口 / refresh 失败 / 模型不在目录）。
    调用方应在 None 时**跳过截断、原样放行**，不能因此拒掉请求。
    """
    if not model_id:
        return None
    pid = getattr(provider, "id", "?")
    key = (pid, model_id.lower())
    if key in _WINDOW_CACHE:
        return _WINDOW_CACHE[key]
    if key in _NO_WINDOW:
        return None

    # 1) 同步先取一次（已有目录快照的 provider 这一步就够了）
    win = window_from_models(provider, model_id)
    if win:
        _WINDOW_CACHE[key] = win
        return win

    # 2) 没有 → 按需触发 refresh（只对有该方法的 provider；带超时 + 并发锁）
    refresh = getattr(provider, "refresh_models", None)
    if callable(refresh) and pid not in _refreshing:
        async with _refresh_lock:
            if pid in _refreshing:
                pass  # 被并发请求触发了，等它完再取
            else:
                _refreshing.add(pid)
                try:
                    result = refresh()
                    if asyncio.iscoroutine(result):
                        await asyncio.wait_for(result, timeout=_REFRESH_TIMEOUT_S)
                except Exception as exc:  # noqa: BLE001 - 任何失败都不拦主链路
                    log.info("context_guard: %s.refresh_models 失败（跳过窗口守卫）: %s",
                             pid, exc)
                finally:
                    _refreshing.discard(pid)
        # 再取一次（refresh 可能填充了 _discovered / 模型目录）
        win = window_from_models(provider, model_id)
        if win:
            _WINDOW_CACHE[key] = win
            return win

    _NO_WINDOW.add(key)
    return None


def window_budget(window: int | None) -> int:
    """窗口对应的**可用输入预算**（窗口 × 安全系数，向下取整；非法窗口返回 0）。

    截断（``truncate_body_for_window``）和「超窗直接回 400」（strict 模式）必须
    用同一个口径：报错线比截断线还松的话，客户端照着报错线压完照样被悄悄截。
    """
    if not isinstance(window, int) or isinstance(window, bool) or window <= 0:
        return 0
    return int(window * _SAFETY_RATIO)


def truncate_body_for_window(
    body: dict[str, Any], window: int,
) -> tuple[dict[str, Any], int]:
    """若 ``body`` 估算超 ``window × SAFETY_RATIO``，截断消息历史返回新 body。

    返回 ``(new_body, dropped_count)``。未超或无可截断内容时返回 ``(body, 0)``
    （**原对象引用**，调用方据此判断是否真的截了）。

    截断策略（保守、只丢中间历史）：
    - 保留所有 ``role == "system"`` 消息（系统提示/工具教学，丢了模型就失能）；
    - 保留**最后一条**消息（最新用户输入或模型回复，是当前 turn 的核心）；
    - 从最旧的非 system、非末尾消息**整条**丢弃，直到估算 ≤ 预算或无可丢。
    只在该候选的 body 副本上改，原 body 不动——failover 下一个更大窗口的通道
    仍能拿到完整上下文。
    """
    if not isinstance(window, int) or window <= 0:
        return body, 0
    budget = window_budget(window)
    if budget <= 0:
        return body, 0
    if estimate_body_tokens(body) <= budget:
        return body, 0

    messages = body.get("messages")
    if not isinstance(messages, list) or len(messages) <= 1:
        return body, 0  # 只剩一条或不是列表，没法安全截

    # 标记「必须保留」：全部 system（丢了模型失能）+ 最后一条（当前 turn 核心）。
    keep = [str(m.get("role") or "").lower() == "system"
            if isinstance(m, dict) else False
            for m in messages]
    keep[-1] = True

    dropped = 0
    # 从最旧往新扫：每轮找第一个非 keep 的消息整条丢掉，重算，直到达标或无可丢。
    while estimate_body_tokens({**body, "messages": messages}) > budget:
        idx = next((i for i in range(len(messages) - 1) if not keep[i]), -1)
        if idx < 0:
            break  # 只剩 keep 的，不能再丢（宁可放行让上游判，也不丢 system/末尾）
        messages = messages[:idx] + messages[idx + 1:]
        keep = keep[:idx] + keep[idx + 1:]
        dropped += 1
        if len(messages) <= 1:
            break
    if dropped == 0:
        return body, 0
    return {**body, "messages": messages}, dropped


# ---------------------------------------------------------------------------
# 测试 / 运行时的缓存重置
# ---------------------------------------------------------------------------

def reset_cache() -> None:
    """清空窗口缓存（测试隔离用；运行时不应调用）。"""
    context_calibration.clear()
    _WINDOW_CACHE.clear()
    _NO_WINDOW.clear()
    _refreshing.clear()
