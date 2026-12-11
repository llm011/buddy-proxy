"""PAT 原生转发：响应识别（错误码/假成功）与稳定主备流式/非流式发送。

failover 语义：首个语义事件提交后绝不重放（防重复计费）；白名单额度码
短冷却换号；通道级 4031 全账号拦截时快速失败；上游「假成功」（done 但
零语义）换号重试且不标冷却。
"""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextvars import ContextVar
from typing import Any, Iterator

import httpx
from fastapi import HTTPException

# 接缝约定：函数体内对「测试可注入接缝」（monkeypatch 打在本包命名空间上的
# 名字，见包 __init__ 兼容约定）及包内共享状态经 _ns 调用期解析。
import buddy_proxy.trae.pat as _ns

from buddy_proxy.trae.config import BASE_URL_CN, TRAE_NONSTREAM_MAX_S, TRAE_SEMANTIC_TIMEOUT
from buddy_proxy.trae.native_tools import (
    _NonStreamTimeout,
    _content_blocks,
    _native_tools_payload,
    _read_all_bounded,
)
from buddy_proxy.core.metrics import ACCOUNT_META
from buddy_proxy.trae.sse import _parse_sse, _SSEDecoder
from buddy_proxy.trae.telemetry import finish_attempt, mark_final_success, response_outcome, start_attempt

from .config import (
    _CHAT_TIMEOUT_S,
    PatCredentials,
    PatProfile,
    _ACCOUNT_MODEL_SSE_CODES,
    _CONNECT_RETRY_DELAYS_S,
    _CONNECT_RETRY_ERRNOS,
    _FAILOVER_SSE_CODES,
    _PLUS_GATEWAY,
    _RATE_LIMIT_SSE_CODES,
    internal_chat_base,
)
from .cooldown import (
    _filter_model_available,
    _mark_account_cooldown,
    _mark_channel_exhausted,
    _mark_cooldown,
    _mark_model_skip,
    _mark_quota_exhausted,
    _ordered_available_profiles,
    _quota_class,
    _raise_channel_exhausted,
)
from .credentials import _pat_headers
from .keeper import start_token_keeper
from .models import pat_gateway_is_plus
from .pacing import _max_wait_s, mark_rate_limited, try_reserve, wait_for_slot
from buddy_proxy.core.load_balance import current_session_key, session_router
from . import net

log = logging.getLogger(__name__)

def _json_error_code(text: str) -> int | None:
    """裸 JSON 错误体的 code；仅用于识别是否属于可切号闭集。"""
    try:
        data = json.loads(text)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    try:
        return int(data.get("code"))
    except (TypeError, ValueError):
        return None


# 首个语义事件前撞到即换号的业务码：额度码 + 频控码 + 账号×模型级码（1005/4026）。
# 后者换号但**不整号冷却**——由下方分支单独走 _mark_model_skip。
_SWITCH_SSE_CODES = _FAILOVER_SSE_CODES | _RATE_LIMIT_SSE_CODES | _ACCOUNT_MODEL_SSE_CODES


def _sse_failover_code(raw: str) -> int | None:
    """识别额度耗尽/频控业务码；返回 None 表示不切换。"""
    stripped = raw.lstrip()
    if stripped.startswith("{"):
        code = _json_error_code(stripped)
        return code if code is not None and code in _SWITCH_SSE_CODES else None
    try:
        for event, data in _parse_sse(raw):
            if event != "error" or not isinstance(data, dict):
                continue
            code = data.get("code")
            try:
                numeric = int(code)
            except (TypeError, ValueError):
                continue
            if numeric in _SWITCH_SSE_CODES:
                return numeric
    except Exception:
        pass
    return None


def _sse_has_semantic_content(raw: str) -> bool:
    """非流式整段 SSE 是否含任何语义内容（text/tool_calls/reasoning）。

    用于「假成功」检测：上游正常返回 done（甚至带 token_usage）但全文
    零语义——2026-09-09 实测 gpt-5.6-sol 间歇性出现，此时换号重试一次
    往往能拿到正常响应。含显式 error 事件的响应不属于假成功（旧逻辑
    已按错误码处理），不在此重试。
    """
    stripped = raw.lstrip()
    if stripped.startswith("{"):
        # 裸 JSON：只有携带语义字段才算有内容（错误 JSON 已在别处拦截）。
        try:
            data = json.loads(stripped)
        except Exception:
            return False
        if not isinstance(data, dict):
            return False
        # 上游裸 JSON 可能走 OpenAI choices 形态，也可能直接返回 Trae 原生
        # 字段（response/reasoning_content/tool_calls，或嵌在 data 下）；两种
        # 都算语义内容，避免把有效原生响应误判为空而多余换号重试。
        native_nodes = [data]
        if isinstance(data.get("data"), dict):
            native_nodes.append(data["data"])
        for node in native_nodes:
            if node.get("response") or node.get("reasoning_content") or node.get("tool_calls"):
                return True
        choices = data.get("choices") or []
        for choice in choices:
            message = (choice or {}).get("message") or {}
            if (message.get("content") or message.get("reasoning_content")
                    or message.get("tool_calls")):
                return True
        return False
    try:
        for event, data in _parse_sse(raw):
            if event == "error":
                return True  # 显式错误走原有错误处理，不是假成功
            if _semantic_event(event, data):
                return True
    except Exception:
        pass
    return False


def _binding_success(raw: str) -> bool:
    # Telemetry's legacy outcome only recognizes 4001; other error events must
    # retain passthrough behavior without promoting a failed backup to sticky.
    if raw.lstrip().startswith("{"):
        return _sse_has_semantic_content(raw)
    events = list(_parse_sse(raw))
    return (any(event == "done" for event, _ in events)
            and not any(event == "error" for event, _ in events)
            and any(_semantic_event(event, data) for event, data in events))


# ───────────────────────── 聊天转发 ─────────────────────────

def _build_pat_body(native_msgs: list[dict[str, Any]], model: str, config: str,
                    stream: bool, tools: list[dict[str, Any]] | None,
                    model_id: str = "") -> dict[str, Any]:
    session_id = str(uuid.uuid4())
    # 个别模型只在特定 function 下开放（gpt-6-astra 仅 solo_agent），目录里
    # 可按模型覆盖；其余走全局默认。
    function = _ns.PAT_MODEL_FUNCTIONS.get(model_id) or os.environ.get(
        "WB_TRAE_NATIVE_FUNCTION", "chat_v3")
    body: dict[str, Any] = {
        "messages": native_msgs,
        "model": model,
        "config_name": config,
        "function": function,
        "stream": stream,
        "request_id": session_id,
        "session_id": session_id,
    }
    tools_payload = _native_tools_payload(tools)
    if tools_payload:
        body["tools"] = tools_payload
    return body


def _chat_base(model: str, profile: PatProfile | None = None) -> str:
    if pat_gateway_is_plus(model):
        base = os.environ.get(_PLUS_GATEWAY, "").strip().rstrip("/")
        if not base:
            raise HTTPException(status_code=503, detail="PAT 模型服务未配置")
        return base
    # 内部员工号走私有内部通道：通常有独立额度池，但需要办公网/VPN。
    # 网关地址只来自本地环境配置；不可达时该账号按普通网络失败处理，其余
    # 外网账号照常。
    if profile is not None and profile.internal:
        base = internal_chat_base()
        if not base:
            raise HTTPException(
                status_code=503,
                detail="内部 PAT 通道未配置 TRAE_PAT_INTERNAL_GATEWAY",
            )
        return base
    # PAT（服务账号）只有 CN 一套，不参与 cn/global 分区：bearer 是国内版
    # WorkBuddy 签发的，拿到海外网关必 401。海外走 traeintl 通道（个人账号）。
    return str(BASE_URL_CN).rstrip("/")


def _is_retryable_connect_error(exc: BaseException) -> bool:
    """仅识别请求尚未建立连接时可安全重放的错误。

    不包含 TimeoutError/socket.timeout/ConnectionResetError：这些可能发生在请求已经
    发出或上游已开始生成之后，重放会带来重复计费或重复副作用。
    """
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, socket.gaierror):
        return True
    return isinstance(reason, OSError) and reason.errno in _CONNECT_RETRY_ERRNOS


# ``_post_chat`` 是 PAT 的长期 monkeypatch 接缝，四个位置参数不能扩展。外层在
# 调用期把本次请求的安全关联信息放进 ContextVar，使 helper 的每一次实际建连都能
# 单独落 attempt；直接调用/旧测试仍保持原有行为。
_POST_TELEMETRY: ContextVar[dict[str, Any] | None] = ContextVar("pat_post_telemetry", default=None)


def _post_chat(url: str, payload: bytes, credentials: PatCredentials, stream: bool) -> str:
    """非流式/兼容发送；流式入口使用 ``stream_pat_native`` 增量读取。"""
    headers = _pat_headers(credentials, "text/event-stream" if stream else "application/json")
    delays = (0.0, *_CONNECT_RETRY_DELAYS_S)
    telemetry = _POST_TELEMETRY.get()
    for attempt, delay in enumerate(delays, start=1):
        if delay:
            time.sleep(delay)
        attempt_meta = telemetry.pop("first_attempt", None) if telemetry is not None else None
        if attempt_meta is None and telemetry is not None:
            attempt_meta = start_attempt(**telemetry["start"])
        request = urllib.request.Request(url, data=payload, method="POST", headers=headers)
        try:
            with net.open_direct(request, timeout=_CHAT_TIMEOUT_S) as response:
                raw = _read_all_bounded(response)
                finish_attempt(attempt_meta, outcome=response_outcome(raw))
                if telemetry is not None:
                    telemetry["last_attempt"] = attempt_meta
                return raw
        except urllib.error.HTTPError as exc:
            finish_attempt(attempt_meta, outcome=f"http_{exc.code}")
            raise
        except Exception as exc:
            finish_attempt(attempt_meta, outcome="network_error")
            if attempt >= len(delays) or not _is_retryable_connect_error(exc):
                raise
            log.warning(
                "PAT chat 建连失败（%s），%.1fs 后重试 %d/%d",
                type(exc.reason if isinstance(exc, urllib.error.URLError) else exc).__name__,
                delays[attempt], attempt, len(_CONNECT_RETRY_DELAYS_S),
            )
    raise AssertionError("unreachable")


def _stream_profile_events(
    url: str,
    payload: bytes,
    credentials: PatCredentials,
    stop: threading.Event,
) -> Iterator[tuple[str, dict[str, Any]]]:
    """打开单账号响应并逐个产生完整 SSE 事件，不缓冲整轮响应。"""
    # read 必须晚于 provider 外层语义超时：否则上游首字在 30~180s 才到时，
    # httpx 会先抛 ReadTimeout → 客户端误拿 502，外层来不及按
    # WB_TRAE_SEMANTIC_TIMEOUT 发心跳/504。保留 5s 保护窗，让外层先 set stop；
    # 不设 None 是为了 stop 后读线程最终仍能自行释放 socket。
    timeout = httpx.Timeout(
        connect=min(20.0, float(_CHAT_TIMEOUT_S)),
        read=float(TRAE_SEMANTIC_TIMEOUT) + 5.0,
        write=min(30.0, float(_CHAT_TIMEOUT_S)),
        pool=min(20.0, float(_CHAT_TIMEOUT_S)),
    )
    headers = _pat_headers(credentials, "text/event-stream")
    # 代理设置要和 urllib 那条路（net.open_direct）一致：配了 TRAE_PAT_PROXY 就
    # 经它，否则关掉 trust_env 直连。httpx 默认 trust_env=True 会读环境里的
    # HTTPS_PROXY——那正是 net.py 要避开的坑，这里不显式关掉就会两条路行为不一。
    pat_proxy = net.proxy_url()
    with httpx.Client(
        timeout=timeout,
        proxy=pat_proxy or None,
        trust_env=not pat_proxy and net._env_wants_proxy(),
    ) as client:
        with client.stream("POST", url, headers=headers, content=payload) as response:
            response.raise_for_status()
            decoder = _SSEDecoder()
            for chunk in response.iter_bytes():
                if stop.is_set():
                    return
                for event in decoder.feed(chunk):
                    yield event
            if not stop.is_set():
                yield from decoder.finish()


def _event_error_code(event: str, data: dict[str, Any]) -> int | None:
    if event != "error" or not isinstance(data, dict):
        return None
    try:
        return int(data.get("code"))
    except (TypeError, ValueError):
        return None


def _sse_error_extra(raw: str) -> Any:
    """从 SSE error 事件里提取 extra 字段（4031 携带 standard 池用量）。

    供被动额度采集用：standard 池无主动查询接口，4031 的 ``extra``
    （used/quota/next_flash）是唯一信号源，撞码时顺手接住存档。
    解析失败返回 None，绝不影响 failover 主流程。
    """
    stripped = raw.lstrip()
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except Exception:
            return None
        return data.get("extra") if isinstance(data, dict) else None
    try:
        for event, data in _parse_sse(raw):
            if event == "error" and isinstance(data, dict) and data.get("code") == 4031:
                return data.get("extra")
    except Exception:
        return None
    return None


def _semantic_event(event: str, data: dict[str, Any]) -> bool:
    return event == "output" and bool(
        data.get("reasoning_content") or data.get("response") or data.get("tool_calls")
    )


# 上游「假成功」防护：done 正常到达但全程零语义内容（无 text/tool_calls/
# reasoning）的响应换号重试。2026-09-09 实测 gpt-5.6-sol 间歇性出现该形态
# （upstream_done=true、chunk 很多但 response 全空），当时没有任何账号级
# 429/403——是上游服务端抖动，不是额度故障。因此：
# - 不标记账号冷却（避免误伤额度正常的账号）；
# - 最多换号重试 2 次（防空响应风暴放大上游故障）；
# - 重试同样受「未提交」约束——首个语义事件出现后绝不重放（防重复计费）。
_EMPTY_SUCCESS_RETRIES = 2


class _PacedProfiles:
    """按频控节流的账号迭代：每个账号至多产出一次，产出前已预留窗口名额。

    当前无账号有名额时有界等待（见 pacing.wait_for_slot）；等不到则停止
    迭代并置 ``starved``，由调用方报 429 交给 model_order 换备选通道。
    """

    def __init__(self, profiles, model: str, stop: threading.Event | None = None,
                 session_rotation: bool = False) -> None:
        self._pending = list(profiles)
        self._model = model
        self._stop = stop
        self.binding = session_router().select(
            "traepat", current_session_key() if session_rotation else "", self._pending,
            model=model, account_id=lambda profile: profile.cache_key)
        self._pending = self.binding.accounts
        self.starved = False

    def __iter__(self) -> Iterator[Any]:
        if self._stop is not None and self._stop.is_set():
            return
        deadline = (time.monotonic() + _max_wait_s()
                    if self.binding.key is not None else None)
        preferred = next((p for p in self._pending
                          if p.cache_key == self.binding.preferred), None)
        if preferred is not None:
            # A local full window is not an account failure. Preserve affinity by
            # waiting for this account alone; upstream cooldown returns immediately.
            while not try_reserve(preferred, self._model):
                if not wait_for_slot([preferred], self._model, self._stop, deadline=deadline):
                    self._pending.remove(preferred)
                    if not self._pending:
                        self.starved = True
                    if self._stop is not None and self._stop.is_set():
                        return
                    log.info("PAT %s sticky account window unavailable; trying backup", self._model)
                    break
                if time.monotonic() >= deadline:
                    self._pending.remove(preferred)
                    if not self._pending:
                        self.starved = True
                    break
            else:
                self._pending.remove(preferred)
                yield preferred
        while self._pending:
            if self._stop is not None and self._stop.is_set():
                return
            for profile in self._pending:
                if try_reserve(profile, self._model):
                    self._pending.remove(profile)
                    break
            else:
                if not wait_for_slot(self._pending, self._model, self._stop, deadline=deadline):
                    self.starved = True
                    return
                continue
            yield profile


def _rate_limited_detail(model: str) -> str:
    return (f"trae PAT 模型 {model} 所有账号均触发上游频率限制（请求队列已满），"
            "请稍后重试或改用其它通道")


def stream_pat_native(
    native_msgs: list[dict[str, Any]],
    model: str,
    tools: list[dict[str, Any]] | None = None,
    *,
    stop: threading.Event | None = None,
    meta: dict[str, Any] | None = None,
    session_rotation: bool = False,
) -> Iterator[tuple[str, dict[str, Any]]]:
    """稳定主备的 PAT 真流式入口；首个语义事件后永不重放或拼流。

    ``meta`` 为请求级账号 holder（metrics.ACCOUNT_META 的 dict）：每次开始
    使用某账号时写入 ``meta["account"]``，failover 后被覆盖为最终账号。
    """
    start_token_keeper()  # 幂等：请求路径兜底拉起自愈循环
    _ns._reload_pat_models()
    if model not in _ns.PAT_MODELS:
        raise HTTPException(status_code=400, detail=f"模型 {model} 不在 PAT 通道目录内")
    quota_class = _quota_class(model)
    _raise_channel_exhausted(quota_class)  # 通道级 4031 限制期：快速失败，不逐账号探测
    profiles = _filter_model_available(_ordered_available_profiles(quota_class), model)
    if not profiles:
        raise HTTPException(status_code=429, detail=f"PAT {quota_class} 账号均在额度冷却中")

    upstream_model, config = _ns.PAT_MODELS[model]
    body = _build_pat_body(native_msgs, upstream_model, config, True, tools, model_id=model)
    payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    # url 不能在循环外算死：内部账号走私有网关，其余走公共网关。
    stop = stop or threading.Event()
    last_status: int | None = None
    empty_retries = 0
    # 空响应假成功每次都换到**不同**账号（同账号不重放），故预算至少覆盖所有
    # 可用账号，否则 ≥3 账号时前几个账号偶发空响应就会把预算耗尽、健康的后续
    # 账号根本没机会被尝试。下限仍保留 _EMPTY_SUCCESS_RETRIES 防单账号场景过严。
    empty_budget = max(_EMPTY_SUCCESS_RETRIES, len(profiles))
    # 见 send_pat_native：仅当被尝试的账号全部撞 4031 才升级为通道级快速失败。
    attempted_accounts = 0
    accounts_4031 = 0

    rate_limited = False
    paced = _PacedProfiles(profiles, model, stop, session_rotation=session_rotation)

    have_credentials = False
    for profile in paced:
        try:
            credentials = _ns._get_profile_credentials(profile)
        except HTTPException:
            # 同非流式路径：单账号换不到凭据时跳过，不让它拖垮整个通道。
            continue
        have_credentials = True
        attempted_accounts += 1
        url = f"{_chat_base(model, profile)}/api/agent/v3/llm_utils_chat"
        if meta is not None:
            meta["account"] = profile.id
        telemetry_meta = meta if meta is ACCOUNT_META.get() else None
        refreshed = False
        rejected_token: str | None = None
        while True:
            attempt_meta = start_attempt(
                transport="pat-native", request_id=body["request_id"],
                session_id=body["session_id"], model=model,
                max_mode=bool(body.get("is_max_mode")), endpoint="llm_utils_chat",
                meta=telemetry_meta,
            )
            committed = False
            saw_terminal = False
            try:
                for event, data in _ns._stream_profile_events(url, payload, credentials, stop):
                    if stop.is_set():
                        finish_attempt(attempt_meta, outcome="cancelled")
                        return
                    code = _event_error_code(event, data)
                    if code is not None:
                        if not committed and code in (_RATE_LIMIT_SSE_CODES | _FAILOVER_SSE_CODES | _ACCOUNT_MODEL_SSE_CODES):
                            finish_attempt(attempt_meta, outcome="fallback")
                        else:
                            # 首个语义事件后的 error 不可重放，也绝不能伪装成成功。
                            finish_attempt(attempt_meta, outcome="upstream_error")
                        if not committed and code in _RATE_LIMIT_SSE_CODES:
                            mark_rate_limited(profile, model, code)
                            rate_limited = True
                            last_status = code
                            break
                        if not committed and code in _ACCOUNT_MODEL_SSE_CODES:
                            # 1005 权益 / 4026 上下文超限：账号×模型级，换号但不
                            # 整号冷却（免费号没 glm-5.4 不代表 glm-5.3 也不能用）。
                            _mark_model_skip(profile, model, code=code)
                            last_status = code
                            break
                        if not committed and code in _FAILOVER_SSE_CODES:
                            if code == 4031:
                                # 4031 = 该账号该池日额度耗尽。每账号日包独立，先给
                                # 当前账号短冷却并换号去试下一个额度未耗尽的账号；
                                # 只有本轮所有账号都撞 4031 才升级为通道级快速失败。
                                # 未提交任何语义事件，换号重放无重复计费风险。
                                # 内网号不消耗 standard/advanced 池，4031 不该记到
                                # 它头上（否则会把能走内网的号误标成池耗尽）。
                                if not profile.internal:
                                    _ns._record_standard_pool_4031(profile, data.get("extra"))
                                    _mark_quota_exhausted(profile, quota_class)
                                    accounts_4031 += 1
                                last_status = code
                                break
                            _mark_cooldown(profile, quota_class, code=code)
                            last_status = code
                            break
                        yield event, data
                        return
                    if _semantic_event(event, data):
                        committed = True
                    if event == "done":
                        if not committed:
                            # 上游假成功：done 已到但零语义内容。未向客户端
                            # 提交过任何事件，换号重放无副作用；不是额度
                            # 故障，不标冷却。达到重试上限后显式报 502。
                            empty_retries += 1
                            if empty_retries <= empty_budget:
                                log.warning(
                                    "PAT stream 空响应假成功（done 无内容），换号重试 "
                                    "%d/%d，账号序号=%d",
                                    empty_retries, empty_budget, profile.index)
                                break
                            raise HTTPException(
                                status_code=502,
                                detail="trae PAT stream returned no content "
                                       f"(after {empty_retries - 1} retries)")
                        saw_terminal = True
                        finish_attempt(attempt_meta, outcome="response")
                        mark_final_success(attempt_meta, telemetry_meta)
                        paced.binding.success(profile)
                        yield event, data
                        return
                    yield event, data
                else:
                    if stop.is_set():
                        finish_attempt(attempt_meta, outcome="cancelled")
                        return
                    if not committed:
                        finish_attempt(attempt_meta, outcome="fallback")
                        # 流自然耗尽也无语义内容：与 done 分支同处理。
                        empty_retries += 1
                        if empty_retries <= empty_budget:
                            log.warning(
                                "PAT stream 流耗尽零内容，换号重试 %d/%d，账号序号=%d",
                                empty_retries, empty_budget, profile.index)
                            break
                        raise HTTPException(
                            status_code=502, detail="trae PAT stream returned no content")
                    if not saw_terminal:
                        finish_attempt(attempt_meta, outcome="upstream_error")
                        raise HTTPException(
                            status_code=502, detail="trae PAT stream ended before completion")
                    return
                # 只有首个语义事件前的白名单错误才会走到这里并尝试下一账号。
                break
            except httpx.HTTPStatusError as exc:
                finish_attempt(attempt_meta, outcome=f"http_{exc.response.status_code}")
                status = exc.response.status_code
                last_status = status
                if status == 401 and not refreshed:
                    refreshed = True
                    rejected_token = credentials.token
                    try:
                        credentials = _ns._get_profile_credentials(
                            profile, force_refresh=True, rejected_token=rejected_token)
                    except HTTPException:
                        raise HTTPException(
                            status_code=502, detail="trae PAT credential refresh unavailable") from None
                    continue
                if status == 403:
                    # 同非流式：403 body 里可能是 1005（权益不足），账号×模型级，
                    # 不整号冷却。读 body 不影响后续流程（已经异常退出了）。
                    try:
                        body_text = exc.response.read().decode("utf-8", errors="replace")[:2000]
                        body_code = _json_error_code(body_text)
                    except Exception:
                        body_code = None
                    if body_code in _ACCOUNT_MODEL_SSE_CODES:
                        _mark_model_skip(profile, model, code=body_code)
                        break
                if status in (403, 429):
                    _mark_account_cooldown(profile, retry_after=exc.response.headers.get("Retry-After"))
                    break
                if status == 401 and credentials.token != rejected_token:
                    _mark_account_cooldown(profile)
                    break
                raise HTTPException(
                    status_code=502, detail=f"trae PAT chat failed: HTTP {status}") from None
            except HTTPException:
                finish_attempt(attempt_meta, outcome="upstream_error")
                raise
            except Exception as exc:
                finish_attempt(attempt_meta, outcome="network_error")
                log.warning("PAT stream 传输失败，账号序号=%d（%s）", profile.index, type(exc).__name__)
                raise HTTPException(status_code=502, detail="trae PAT chat transport failed") from None

    if stop.is_set():
        return
    if paced.starved:
        # 等不到频控名额：与撞限频码同口径报 429（不是凭据问题）
        rate_limited = True
    if not have_credentials and not rate_limited:
        raise HTTPException(status_code=502, detail="trae PAT credential unavailable")
    if empty_retries > 0:
        # 所有账号均返回空响应假成功：不是额度故障，报 502 而非 401，
        # 避免误导客户端去重新登录。
        raise HTTPException(
            status_code=502,
            detail="trae PAT stream returned no content (empty success on "
                   f"{empty_retries} account(s))")
    if last_status == 4031 and attempted_accounts > 0 and accounts_4031 == attempted_accounts:
        # 本轮被尝试的账号全部撞 4031：标记通道级短 TTL 并快速失败，见 send_pat_native。
        _mark_channel_exhausted(quota_class)
        _raise_channel_exhausted(quota_class)
    if rate_limited:
        raise HTTPException(status_code=429, detail=_rate_limited_detail(model))
    status = 429 if last_status in (403, 429) or last_status in _FAILOVER_SSE_CODES else 403 if last_status in _ACCOUNT_MODEL_SSE_CODES else 401
    raise HTTPException(status_code=status, detail="trae PAT 所有账号均不可用")


def send_pat_native(native_msgs: list[dict[str, Any]], model: str, stream: bool,
                    tools: list[dict[str, Any]] | None = None,
                    meta: dict[str, Any] | None = None, *,
                    session_rotation: bool = False) -> str:
    """稳定主备发送；同一序列化 payload/session 在所有账号和重放间保持不变。

    ``meta`` 语义同 :func:`stream_pat_native`：记录最终使用的账号 id。
    """
    start_token_keeper()  # 幂等：请求路径兜底拉起自愈循环
    _ns._reload_pat_models()
    if model not in _ns.PAT_MODELS:
        raise HTTPException(status_code=400, detail=f"模型 {model} 不在 PAT 通道目录内")
    upstream_model, config = _ns.PAT_MODELS[model]
    quota_class = _quota_class(model)
    _raise_channel_exhausted(quota_class)  # 通道级 4031 限制期：快速失败，不逐账号探测
    profiles = _filter_model_available(_ordered_available_profiles(quota_class), model)
    if not profiles:
        raise HTTPException(status_code=429, detail=f"PAT {quota_class} 账号均在额度冷却中")

    # 必须在账号循环外构造一次，保证 messages/tools/request_id/session_id 完全相同。
    body = _build_pat_body(native_msgs, upstream_model, config, stream, tools, model_id=model)
    payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    # url 按账号算（内部账号走私有网关），见 stream_pat_native。
    last_status: int | None = None
    empty_retries = 0
    # 见 stream_pat_native：空响应每次换不同账号，预算须覆盖所有可用账号，
    # 否则 ≥3 账号时前几个偶发空响应会耗尽预算、后续健康账号得不到尝试。
    empty_budget = max(_EMPTY_SUCCESS_RETRIES, len(profiles))
    # 每个被尝试的账号是否都因 4031 日额度耗尽退出——只有全部如此才升级为
    # 通道级快速失败（任一账号是别的失败原因就不算通道级耗尽）。
    attempted_accounts = 0
    accounts_4031 = 0

    rate_limited = False
    paced = _PacedProfiles(profiles, model, session_rotation=session_rotation)

    have_credentials = False
    for profile in paced:
        try:
            credentials = _ns._get_profile_credentials(profile)
        except HTTPException:
            # 换不到凭据（如该账号从未换到 token 且交换端点当前不可达）不是额度
            # 信号，不标记冷却；也不能让单个账号拖垮整个通道——后面账号可能仍有
            # 未过期缓存 token（交换端点离线时这是唯一可用凭据）。全部账号都
            # 拿不到凭据时才整体失败。
            continue
        have_credentials = True
        attempted_accounts += 1
        url = f"{_chat_base(model, profile)}/api/agent/v3/llm_utils_chat"
        if meta is not None:
            meta["account"] = profile.id
        telemetry_meta = meta if meta is ACCOUNT_META.get() else None
        refreshed = False
        rejected_token: str | None = None
        while True:
            post_telemetry = None
            if telemetry_meta is not None:
                post_telemetry = {"start": {
                    "transport": "pat-native", "request_id": body["request_id"],
                    "session_id": body["session_id"], "model": model,
                    "max_mode": bool(body.get("is_max_mode")), "endpoint": "llm_utils_chat",
                    "meta": telemetry_meta,
                }, "last_attempt": None}
                # `_post_chat` 是可 monkeypatch 的四参兼容接缝。预建首条让替身
                # 仍有一条物理 send；真实 helper 会消费它，再为内部重连新建条目。
                post_telemetry["first_attempt"] = start_attempt(**post_telemetry["start"])
            post_token = _POST_TELEMETRY.set(post_telemetry)
            attempt_meta = post_telemetry["first_attempt"] if post_telemetry is not None else None
            try:
                try:
                    raw = _ns._post_chat(url, payload, credentials, stream)
                finally:
                    _POST_TELEMETRY.reset(post_token)
                if post_telemetry is not None and post_telemetry["last_attempt"] is not None:
                    attempt_meta = post_telemetry["last_attempt"]
            except urllib.error.HTTPError as exc:
                finish_attempt(attempt_meta, outcome=f"http_{exc.code}")
                status = exc.code
                last_status = status
                # 消耗响应体但不记录、不回显，避免上游把秘密带进诊断。
                # 403 时先尝试从 body 解析业务码：1005（权益不足）是账号×模型级，
                # 不能走整账号冷却——否则免费号撞一次 glm-5.4 就被整号拉黑 60s，
                # 连 glm-5.3 也用不了。
                body_code: int | None = None
                if status == 403:
                    try:
                        body_text = exc.read().decode("utf-8", errors="replace")[:2000]
                        body_code = _json_error_code(body_text)
                    except Exception:
                        pass
                else:
                    try:
                        exc.read()
                    except Exception:
                        pass
                if status == 401 and not refreshed:
                    refreshed = True
                    rejected_token = credentials.token
                    try:
                        credentials = _ns._get_profile_credentials(
                            profile, force_refresh=True, rejected_token=rejected_token)
                    except HTTPException:
                        # 强刷交换失败不是账号故障；保持在当前账号并返回中性错误。
                        raise HTTPException(
                            status_code=502, detail="trae PAT credential refresh unavailable") from None
                    continue
                if status == 403 and body_code in _ACCOUNT_MODEL_SSE_CODES:
                    _mark_model_skip(profile, model, code=body_code)
                    break
                if status in (403, 429):
                    _mark_account_cooldown(
                        profile,
                        retry_after=exc.headers.get("Retry-After") if exc.headers else None,
                    )
                    break
                if status == 401:
                    # 只有确实取得不同的新 token 后仍被拒绝，才证明是账号级故障。
                    # 此时允许尝试下一账号，并记录短暂的账号级 cooldown。
                    if credentials.token != rejected_token:
                        _mark_account_cooldown(profile)
                        break
                    raise HTTPException(status_code=401, detail="trae PAT authentication failed") from None
                raise HTTPException(status_code=502,
                                    detail=f"trae PAT chat failed: HTTP {status}") from None
            except _NonStreamTimeout:
                finish_attempt(attempt_meta, outcome="timeout")
                # 总时长到点主动插断：与传输失败同路径（不重试不换号，防重复计费），
                # 但 504 + 明确文案，让客户端知道是上游卡死被代理掐掉。
                log.warning("PAT chat 非流式超时插断，账号序号=%d", profile.index)
                raise HTTPException(
                    status_code=504,
                    detail=f"trae PAT 上游非流式响应超过 {TRAE_NONSTREAM_MAX_S}s 未完成，已主动断开") from None
            except Exception as exc:
                finish_attempt(attempt_meta, outcome="network_error")
                log.warning("PAT chat 传输失败，账号序号=%d（%s）", profile.index, type(exc).__name__)
                raise HTTPException(status_code=502, detail="trae PAT chat transport failed") from None
            failover_code = _sse_failover_code(raw)
            if failover_code in _RATE_LIMIT_SSE_CODES:
                finish_attempt(attempt_meta, outcome="fallback")
                mark_rate_limited(profile, model, failover_code)
                rate_limited = True
                last_status = failover_code
                break
            if failover_code in _ACCOUNT_MODEL_SSE_CODES:
                # 1005 权益 / 4026 上下文超限：账号×模型级，换号但不整号冷却。
                finish_attempt(attempt_meta, outcome="fallback")
                _mark_model_skip(profile, model, code=failover_code)
                last_status = failover_code
                break
            if failover_code is not None:
                finish_attempt(attempt_meta, outcome="fallback")
                if failover_code == 4031:
                    # 4031 = 该账号该池日额度耗尽。每个账号的日包相互独立，故先给
                    # 当前账号打短冷却并换号，去试下一个额度未耗尽的账号；只有本轮
                    # 所有账号都撞 4031（可用账号清空）时才升级为通道级快速失败，
                    # 避免下一个请求再逐个探测全部账号。
                    # 内网号不消耗 standard/advanced 池，4031 不该记到它头上。
                    if not profile.internal:
                        _ns._record_standard_pool_4031(profile, _sse_error_extra(raw))
                        _mark_quota_exhausted(profile, quota_class)
                        accounts_4031 += 1
                    last_status = failover_code
                    break
                _mark_cooldown(profile, quota_class, code=failover_code)
                last_status = failover_code
                break
            # 非白名单错误也可能包在裸 JSON 里（解析层认不出 SSE 事件）；
            # 保持原样返回会变成“空响应”，改为带码号的脱敏错误。
            if raw.lstrip().startswith("{"):
                code = _json_error_code(raw.lstrip())
                if code is not None:
                    finish_attempt(attempt_meta, outcome="upstream_error")
                    raise HTTPException(status_code=502,
                                        detail=f"trae PAT chat failed: code {code}") from None
            # 上游「假成功」防护：请求成功返回但全文零语义内容（2026-09-09
            # 实测 gpt-5.6-sol 间歇性出现）。非流式响应尚未提交给客户端，
            # 换号重放无重复计费风险；不是额度故障，不标冷却。
            if not _sse_has_semantic_content(raw):
                finish_attempt(attempt_meta, outcome="fallback")
                empty_retries += 1
                if empty_retries <= empty_budget:
                    log.warning(
                        "PAT chat 空响应假成功（零语义内容），换号重试 %d/%d，账号序号=%d",
                        empty_retries, empty_budget, profile.index)
                    break
                # ≥3 个账号时重试次数可能在账号循环中途耗尽；必须在这里
                # 显式报 502，不能落回 return raw 把空 SSE 伪装成 200。
                raise HTTPException(
                    status_code=502,
                    detail="trae PAT chat returned no content (empty success on "
                           f"{empty_retries} account(s))")
            # 真正的 `_post_chat` 已在每次物理发送处分类；可注入替身不一定会
            # 这么做，幂等 finish 让这里同时兼容两种路径。
            outcome = response_outcome(raw)
            finish_attempt(attempt_meta, outcome=outcome)
            if outcome == "response":
                mark_final_success(attempt_meta, telemetry_meta)
                if _binding_success(raw):
                    paced.binding.success(profile)
            return raw

    if paced.starved:
        # 等不到频控名额：与撞限频码同口径报 429（不是凭据问题）
        rate_limited = True
    if not have_credentials and not rate_limited:
        raise HTTPException(status_code=502, detail="trae PAT credential unavailable")
    if empty_retries > 0:
        # 所有账号均返回空响应假成功：不是额度故障，报 502 而非 401，
        # 避免误导客户端去重新登录。
        raise HTTPException(
            status_code=502,
            detail="trae PAT chat returned no content (empty success on "
                   f"{empty_retries} account(s))")
    if last_status == 4031 and attempted_accounts > 0 and accounts_4031 == attempted_accounts:
        # 本轮被尝试的账号全部撞 4031（该池日额度均耗尽）：标记通道级短 TTL 并
        # 快速失败，让后续请求直接 429、不再逐个探测；日包 00:00 重置或 TTL 到期
        # 后自动恢复。任一账号是别的失败原因（401/传输错误）时不视为通道级耗尽。
        _mark_channel_exhausted(quota_class)
        _raise_channel_exhausted(quota_class)
    if rate_limited:
        raise HTTPException(status_code=429, detail=_rate_limited_detail(model))
    status = 429 if last_status in (403, 429) or last_status in _FAILOVER_SSE_CODES else 403 if last_status in _ACCOUNT_MODEL_SSE_CODES else 401
    raise HTTPException(status_code=status, detail="trae PAT 所有账号均不可用")


def send_pat_chat(messages: list[dict[str, Any]], model: str, stream: bool,
                  tools: list[dict[str, Any]] | None = None,
                  meta: dict[str, Any] | None = None) -> str:
    native_msgs = [{"role": message.get("role", "user"),
                    "content": _content_blocks(message.get("content"))}
                   for message in messages]
    return send_pat_native(native_msgs, model, stream, tools, meta=meta)
