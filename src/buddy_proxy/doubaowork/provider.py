"""豆包工作（DoubaoWork）多模型 **纯 HTTP 直连** provider。

渠道 id ``doubaowork``，展示名「豆包工作」。与老的 ``doubao`` 渠道（CDP 驱动
豆包工作 App 内置 Chromium，展示名「豆包工作CDP」）并存、互不影响：

- 本渠道全程用 stdlib HTTP 直连 ``https://www.doubao.com/chat/completion``，
  **不依赖浏览器进程 / CDP 在线**；
- 支持 ``model_item_key`` 多模型（DeepSeek / Kimi / GLM / 豆包，见 ``catalog``）；
- 多账号池（``credentials``）+ 失效/限流自动 failover；
- 工具调用：上游不接收 OpenAI ``tools`` 数组，用文本约定
  ``<tool_call>{...}</tool_call>``（见 ``protocol.TOOL_CALL_SYSTEM_PROMPT``），
  解析为 OpenAI ``tool_calls``（``finish_reason="tool_calls"``）。

限制（如实说明）：上游 ``/chat/completion`` 是 Agent SSE 通道，没有原生
function calling / 原生 messages 历史；多轮按文本压平，工具靠约定解析。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Any, AsyncIterator, Sequence

from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from ..providers.base import BaseProvider
from ..core import test_account
from ..core.metrics import ACCOUNT_META
from ..core.model_defaults import EFFORT_LEVELS, Effort, explicit_window
from . import catalog, checkin, credentials, protocol
from .client import (
    DoubaoWorkClient,
    DoubaoWorkError,
    PoolState,
    candidates,
    make_client,
)

log = logging.getLogger(__name__)

#: 渠道展示名（owner 定名：新的叫「豆包工作」，老的叫「豆包工作CDP」）。
DISPLAY_NAME = "豆包工作"
#: 渠道说明（管理页/PR 展示）。
CHANNEL_DESC = "多模型纯 HTTP 直连，支持 Kimi / DeepSeek / GLM / 豆包"

#: 推理强度：OpenAI reasoning_effort 文本 → 豆包 1..8 档（none..max；8 是豆包 2.1
#: Lite 的「自动」档）。各模型合法档位见菜单 ``reasoning_effort_config``。
# Menu profile keys, not inferred from context size or from max_tokens.
_MODEL_WINDOWS = {"256k": 256_000, "300k": 300_000, "1m": 1_000_000}

_EFFORT_MAP = {
    "none": 1, "minimal": 2, "low": 3, "medium": 4, "high": 5,
    "xhigh": 6, "max": 7, "auto": 8,
}


#: 账号无关错误：换号也不会好转，直接如实返回。
_NON_ACCOUNT_KINDS = frozenset({"risk_control", "permission_denied", "invalid_model",
                               "context_overflow"})


def _effort_to_int(value: Any, default: int = 4) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int) and 1 <= value <= 8:
        return value
    if isinstance(value, str):
        key = value.strip().lower()
        if key in _EFFORT_MAP:
            return _EFFORT_MAP[key]
        if key.isdigit() and 1 <= int(key) <= 8:
            return int(key)
    return default


def _effort_for_model(spec: dict[str, Any], requested: Any) -> int:
    """选出本次请求的 ``reasoning_effort``：必须是该模型菜单里的合法档位。

    菜单 ``reasoning_effort_config.option_list`` 决定合法档位（例：Kimi K3.2 Flash
    只有 3/5/7，没有 4）；客户端没传或传了不在档位里的值 → 用菜单
    ``default_level``（例：5）；都没有 → 4（旧默认，兼容静态兜底）。
    """
    effort_cfg = spec.get("effort") if isinstance(spec.get("effort"), dict) else {}
    options = [int(o) for o in (effort_cfg.get("options") or []) if str(o).isdigit()]
    fallback = effort_cfg.get("default")
    fallback = int(fallback) if str(fallback or "").isdigit() else 4
    effort = _effort_to_int(requested, default=fallback)
    if options and effort not in options:
        effort = fallback if fallback in options else options[0]
    return effort


#: 上游「流内服务端错误」码：``STREAM_ERROR {error_code: 613020001, error_msg: "stream error"}``。
#: 实测（2026-12-27）触发条件：单轮 prompt 超过模型的上下文窗口（如 Kimi K3.2 Flash 的
#: 300k token ≈ 26 万汉字 / 32 万英文字符），上游不返回 400，而是在 SSE 流里吐一个
#: error 事件（HTTP 200 + ``STREAM_ERROR``）。失败账号 5003/4206 报的就是这个码。
#: 命中后应按 502 返回（让网关换档层/客户端识别），不再当成 assistant 文本
#: ``[Error: 4206:http]`` 喂给客户端。
STREAM_OVERFLOW_CODES = frozenset({"613020001"})


def _account_tag(acc: Any) -> str:
    """错误摘要里的账号标识：优先昵称，其次脱敏尾四位（``****5003``）。"""
    nick = str(getattr(acc, "nickname", "") or "").strip()
    uid = str(getattr(acc, "uid", "") or "")
    tail = uid[-4:] if uid else ""
    if nick:
        return f"{nick}(****{tail})" if tail else nick
    return f"****{tail}" if tail else "unknown"


def _pool_err_from_err(exc: "DoubaoWorkError") -> dict[str, str]:
    return {"kind": exc.kind or "context_overflow", "text": _error_summary(exc)}


def _pool_err(acc: Any, exc: "DoubaoWorkError") -> dict[str, str]:
    """失败账号的错误记录（kind + 脱敏账号标识 + 可读摘要，供 :meth:`_pool_error` 判 401/502）。"""
    return {
        "kind": exc.kind,
        "text": f"{_account_tag(acc)} {_error_summary(exc)}".strip(),
    }


def _error_summary(exc: "DoubaoWorkError") -> str:
    """可读错误摘要：带上游 code/中文 error_msg，不拼 ``4206:http`` 这类像端口的串。"""
    code = str(getattr(exc, "code", "") or "").strip()
    text = str(exc)
    if code and code not in text:
        return f"[{code}] {text}"
    return text


def _empty_rest() -> AsyncIterator[Any]:
    async def _gen() -> AsyncIterator[Any]:
        return
        yield None  # pragma: no cover - 让它是 async generator

    return _gen()


def _estimate_tokens(text: str) -> int:
    """字符估算 token 的统一入口（实现见 :func:`protocol.estimate_tokens`）。"""
    return protocol.estimate_tokens(text)


def _usage_from_parser(parser: Any, *, prompt_text: str = "") -> dict[str, int]:
    """从 SSE 事件里抠 usage；上游不给时按字符估算（绝不返回全 0）。

    - 上游真给了非 0 ``usage``（``prompt_tokens``/``completion_tokens``）→ 优先用；
    - 否则 ``prompt_tokens`` 按实际发送的 prompt 文本估算、``completion_tokens``
      按正文 + reasoning + tool arguments 文本估算（dz 同口径 rune 数 / 1.7）。
    """
    upstream: dict[str, int] = {}
    for ev in getattr(parser, "events", None) or []:
        data = getattr(ev, "data", None)
        if isinstance(data, dict) and isinstance(data.get("usage"), dict):
            u = data["usage"]
            for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
                v = u.get(k)
                if isinstance(v, int) and not isinstance(v, bool) and v > 0:
                    upstream[k] = v
    if upstream.get("prompt_tokens") and upstream.get("completion_tokens"):
        upstream.setdefault("total_tokens", upstream["prompt_tokens"] + upstream["completion_tokens"])
        return upstream
    content = ""
    reasoning = ""
    if parser is not None:
        try:
            content = getattr(parser, "content", "") or ""
        except Exception:  # noqa: BLE001 - 解析器异常不该打挂指标
            content = ""
        try:
            reasoning = getattr(parser, "reasoning_content", "") or ""
        except Exception:  # noqa: BLE001
            reasoning = ""
    prompt_tokens = upstream.get("prompt_tokens") or _estimate_tokens(prompt_text)
    completion_tokens = upstream.get("completion_tokens") or _estimate_tokens(content + reasoning)
    return {
        "prompt_tokens": max(0, int(prompt_tokens)),
        "completion_tokens": max(0, int(completion_tokens)),
        "total_tokens": max(0, int(prompt_tokens) + int(completion_tokens)),
    }


class DoubaoWorkProvider(BaseProvider):
    id = "doubaowork"
    name = DISPLAY_NAME
    description = CHANNEL_DESC
    #: 纯 HTTP 签到（不依赖 CDP，见 ``doubaowork.checkin``）。
    supports_checkin = True

    def __init__(self, *, timeout: float = 120.0, workspace: str = "/tmp"):
        self._timeout = timeout
        self._workspace = workspace
        self._pool = PoolState()
        self._last_error: str = ""
        self._last_ok_at: float = 0.0
        #: 模型目录刷新状态（``refresh_models``）。
        self._last_refresh_at: float = 0.0
        self._last_refresh_error: str = ""
        # 无会话模式：**不保留任何跨请求的上游会话状态**（没有 conversation_id 缓存、
        # 没有会话 → 账号绑定）。每轮都是「首轮」，完整历史压平进单次 prompt。
        #: 本次进程里最后一次成功响应用的模型/参数（测试与排障用）。
        self._last_used_model: dict[str, Any] = {}

    # ------------------------------------------------------------------
    # BaseProvider 接口
    # ------------------------------------------------------------------

    def defaults_model_id(self, model: str) -> str:
        return catalog.canonical_id(super().defaults_model_id(model))

    def effort_defaults(self, model: str) -> Effort:
        cfg = (catalog.get(model) or {}).get("effort") or {}
        levels = tuple(level for level in EFFORT_LEVELS
                       if _EFFORT_MAP[level] in (cfg.get("options") or ()))
        inherited = next((k for k, v in _EFFORT_MAP.items() if v == cfg.get("default")), None)
        return Effort(levels, inherited, protocols=("openai", "anthropic"))

    def window_defaults(self, model: str) -> tuple[tuple[int, ...], int | None]:
        spec = catalog.get(model) or {}
        return tuple(sorted(_MODEL_WINDOWS[k] for k in (spec.get("context_options") or ())
                            if k in _MODEL_WINDOWS)), spec.get("context")

    def request_window(self, model, body, original, configured):
        windows, _ = self.window_defaults(model)
        source = original or body
        raw = source.get("memory_profile_key", body.get("memory_profile_key"))
        if isinstance(raw, str) and _MODEL_WINDOWS.get(raw) in windows:
            return {**body, "memory_profile_key": raw}, _MODEL_WINDOWS[raw]
        if (explicit_window(body, original) or configured not in windows):
            return body, None
        profile = next(k for k, v in _MODEL_WINDOWS.items() if v == configured)
        return {**body, "memory_profile_key": profile}, configured

    def models(self) -> Sequence[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for m in catalog.models():
            out.append({
                "id": m["id"],
                "object": "model",
                "owned_by": self.id,
                "created": 0,
                "name": m.get("name") or m["id"],
                "description": m.get("description") or "",
                "context": m.get("context"),
                "max_output": m.get("max_output"),
                "ratio": m.get("ratio") or "",
                "tags": list(m.get("tags") or []),
                "tool_call": bool(m.get("tool_call", True)),
                "reasoning": True,
                # 模型页「credits」tag 位复用倍率文案（与 trae/raccoon 同口径）
                "credits": m.get("ratio") or None,
                "context_window": m.get("context"),
            })
        return out

    def snapshot_models(self) -> list[dict[str, Any]]:
        """可持久化的刷新快照：当前目录的裸条目（含 item_key/item_id/ratio/extra/effort/tags）。

        落到 ``~/.buddy-proxy/refreshed_models.json`` 的 ``providers.doubaowork``；
        重启后 :meth:`restore_snapshot` 灌回，目录不再退回 23 项静态表以外的旧 14 项。
        """
        return catalog.snapshot()

    def restore_snapshot(self, models: list[dict[str, Any]]) -> bool:
        """启动时把上次落盘的刷新目录灌回 catalog（形状不对返回 False，保留静态表）。"""
        ok = catalog.restore(list(models or []))
        if ok:
            log.info("doubaowork: 已从落盘快照恢复 %d 个模型", len(catalog.model_ids()))
        return ok

    def ensure_auth(self) -> None:
        """启动时软检查：账号池里有没有可用账号（失败只告警，首个请求再报 401）。"""
        usable = credentials.usable_accounts()
        if not usable:
            log.warning(
                "doubaowork: 没有可用账号，需要从豆包桌面端导入 Cookie"
                "（python -m buddy_proxy.doubaowork.credentials --import-local-state）"
            )

    def resolve_model(self, model: str) -> dict[str, Any] | None:
        """客户端 ``model``（可能带 ``doubaowork/`` 前缀）→ 目录项。"""
        name = (model or "").strip()
        prefix = f"{self.id}/"
        if name.startswith(prefix):
            name = name[len(prefix):]
        return catalog.get(name)

    def accepts_model(self, model: str, aliases: bool = True) -> bool:
        want = (model or "").strip()
        if not want:
            return False
        prefix = f"{self.id}/"
        bare = want[len(prefix):] if want.startswith(prefix) else want
        if catalog.get(bare, allow_alias=False) is not None:
            return True
        if aliases:
            return catalog.ALIASES.get(bare) is not None
        return False

    # ------------------------------------------------------------------
    # forward
    # ------------------------------------------------------------------

    async def forward(
        self,
        body: dict[str, Any],
        protocol_name: str,
        original: dict[str, Any] | None = None,
    ) -> StreamingResponse | JSONResponse:
        """转发一次对话。

        **无会话模式**：不使用、不缓存、不回传任何上游 ``conversation_id``。每轮都
        把 ``messages`` 完整压平进 ``build_user_prompt``；换号重试直接重发同一份
        prompt（没有会话绑定，天然不会串号）。
        """
        requested_model = body.get("model", catalog.DEFAULT_MODEL)
        spec = self.resolve_model(requested_model)
        if spec is None:
            raise HTTPException(status_code=400, detail=f"unknown doubaowork model '{requested_model}'")
        profile = body.get("memory_profile_key")
        if isinstance(profile, str) and profile in _MODEL_WINDOWS and profile in (spec.get("context_options") or ()):
            spec = {**spec, "memory_profile_key": profile}
        model_id = str(requested_model)
        prefix = f"{self.id}/"
        if model_id.startswith(prefix):
            model_id = model_id[len(prefix):]

        messages = body.get("messages") or []
        if not isinstance(messages, list) or not messages:
            raise HTTPException(status_code=400, detail="no messages")
        tools = body.get("tools")
        tool_choice = body.get("tool_choice")
        effort = _effort_for_model(spec, body.get("reasoning_effort"))
        prompt = protocol.build_user_prompt(messages, tools=tools, tool_choice=tool_choice)
        if not prompt.strip():
            raise HTTPException(status_code=400, detail="no text content")
        if body.get("stream"):
            # anthropic 协议没有 stream_options，但 message_delta 需要 usage →
            # 强制向 _stream_open 要 usage chunk（_to_anthropic_stream 会消费掉它）。
            include_usage = bool((body.get("stream_options") or {}).get("include_usage")) \
                or protocol_name == "anthropic"
            # 首包闸门：先拿到第一段内容（或全部账号失败）才建 StreamingResponse；
            # 首包前失败直接抛 HTTPException（502/401），让网关换档层 / 客户端
            # 看到真实非 200 状态码，而不是 HTTP 200 + 一段 [Error: ...] 文本。
            reply = await self._open_stream(
                prompt=prompt, spec=spec, effort=effort,
            )
            if reply.get("error") is not None:
                raise reply["error"]
            gen = self._stream_open(
                reply, model_name=model_id, include_usage=include_usage,
            )
            if protocol_name == "anthropic":
                gen = _to_anthropic_stream(gen, model_id)
            return StreamingResponse(
                gen,
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "Connection": "close"},
            )

        result = await asyncio.to_thread(self._collect, prompt, spec, effort)
        payload = self._build_nonstream_response(result, model_id, spec)
        if protocol_name == "anthropic":
            from ..protocols.anthropic_adapter import chat_completion_to_anthropic_message

            payload = chat_completion_to_anthropic_message(payload, original)
        return JSONResponse(content=payload)

    # ------------------------------------------------------------------
    # 健康 / 账号池
    # ------------------------------------------------------------------

    def health(self) -> dict[str, Any]:
        summary = credentials.pool_summary()
        configured = bool(summary.get("accounts"))
        usable = summary.get("usable") or 0
        first = (summary.get("items") or [None])[0] if summary.get("items") else None
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "configured": configured,
            "ready": usable > 0,
            "models": len(catalog.model_ids()),
            "accounts": {
                "total": summary.get("accounts") or 0,
                "usable": usable,
                "expiring_soon": summary.get("expiring_soon") or 0,
                "items": summary.get("items") or [],
            },
            "account": first,
            "last_error": self._last_error or None,
            "last_ok_at": self._last_ok_at or None,
            "mode": "http",
            "default_model": catalog.DEFAULT_MODEL,
            "model_ids": list(catalog.model_ids()),
            "last_refresh_at": self._last_refresh_at or None,
            "last_refresh_error": self._last_refresh_error or None,
        }

    def quota(self) -> dict[str, Any] | None:
        """订阅额度：纯 HTTP 调豆包订阅接口（不依赖 CDP）。

        返回通用百分比额度卡（``items[].{label, used, total, remaining, percent}``）：

        - 订阅月度用量：``POST /alice/commerce/sale/subscription/quota/summary/``
          （上游只给已用百分比，不给绝对积分）；
        - 剩余积分：``POST /alice/commerce/sale/subscription/overview/``
          的 ``data.quota_balance_overview``（部分账号才有）。

        拿不到（账号未登录/接口变了）返回 ``None``，不硬编。
        """
        from ..doubao.quota import parse_quota

        try:
            # 遍历可用账号：各账号额度可能不同（部分账号有积分概览，部分只有
            # 月度已用百分比），挑第一个能解析出条目的。
            for acc in self._ordered_accounts()[:5]:
                items: list[dict[str, Any]] = []
                summary = self._fetch_subscription_summary(acc)
                if summary is not None:
                    parsed = parse_quota(summary)
                    if parsed:
                        items.extend(parsed.get("items") or [])
                overview = self._fetch_credit_overview(acc)
                if overview:
                    items.extend(overview)
                if items:
                    return {"items": items, "level": None, "provider": self.id}
            return None
        except Exception as exc:  # noqa: BLE001 - 面板查询不能打挂网关
            log.info("doubaowork quota failed: %s", type(exc).__name__)
            return None

    # ------------------------------------------------------------------
    # 签到（纯 HTTP，不依赖 CDP，见 ``doubaowork.checkin``）
    # ------------------------------------------------------------------

    def checkin_status(self) -> dict[str, Any] | None:
        """所有账号的签到状态（逐个纯 HTTP 查询，含失效号的原因）。"""
        try:
            status = checkin.fetch_status()
        except Exception as exc:  # noqa: BLE001 - 面板查询不能打挂网关
            log.info("doubaowork checkin_status failed: %s", type(exc).__name__)
            return {
                "checked_in": False, "claimable": False,
                "query_failed": True,
                "message": "豆包工作签到状态查询失败（网络异常）",
            }
        return status

    def checkin_claim(self) -> dict[str, Any] | None:
        """遍历账号池签到：已签跳过，未签领一次后复查 detail 确认。"""
        try:
            return checkin.claim()
        except Exception as exc:  # noqa: BLE001 - 领取失败如实报原因，别 500
            log.info("doubaowork checkin_claim failed: %s", type(exc).__name__)
            return {
                "checked_in": False, "claimable": False,
                "message": f"豆包工作签到失败：{type(exc).__name__}",
            }

    def _fetch_credit_overview(self, acc: credentials.Account) -> list[dict[str, Any]]:
        """订阅概览 → 剩余积分项（百分比 + 原始剩余数字）。

        实测（2026-12-27，账号 1219773878246163）：``quota_balance_overview`` 里
        部分账号有 ``total_remaining_amount``（如 ``2,650``）和 ``top_items``
        明细；部分账号该字段为 null（只有月度已用百分比）。
        """
        import urllib.error
        import urllib.parse
        import urllib.request

        client = make_client(acc, timeout=20.0)
        params = {
            "version_code": "20800", "language": "zh", "device_platform": "web",
            "doubao_device_platform": "web", "aid": "497858", "real_aid": "497858",
            "pkg_type": "release_version", "region": "CN", "sys_region": "CN",
            "samantha_web": "1", "web_platform": "browser",
            "use-olympus-account": "1",
        }
        url = f"{client.base_url}/alice/commerce/sale/subscription/overview/?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(
            url, data=json.dumps({"product_line": "membership"}).encode("utf-8"),
            headers=client.headers(accept="application/json, text/plain, */*"), method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read())
        except (urllib.error.URLError, ValueError, OSError):
            return []
        inner = data.get("data") if isinstance(data, dict) else None
        if not isinstance(inner, dict):
            return []
        qbo = inner.get("quota_balance_overview")
        out: list[dict[str, Any]] = []
        if isinstance(qbo, dict):
            total = str(qbo.get("total_remaining_amount") or "").replace(",", "").strip()
            if total:
                try:
                    remaining_value = float(total)
                except ValueError:
                    remaining_value = None
                if remaining_value is not None:
                    # 概览只给了「总剩余」一个数（没有总量），按 credits 口径展示，
                    # 不伪造百分比。
                    out.append({
                        "label": "剩余积分",
                        "used": None,
                        "total": None,
                        "remaining": remaining_value,
                        "percent": None,
                        "unit": "credits",
                        "note": "豆包订阅概览 quota_balance_overview.total_remaining_amount",
                    })
        return out

    def _fetch_subscription_summary(self, acc: credentials.Account) -> dict[str, Any] | None:
        """纯 HTTP GET ``/alice/commerce/sale/subscription/quota/summary/``。"""
        import urllib.error
        import urllib.parse
        import urllib.request

        client = make_client(acc, timeout=20.0)
        query = urllib.parse.urlencode(
            {k: v for k, v in protocol.build_brief_list_query(acc.device_id).items() if v}
        )
        url = f"{client.base_url}/alice/commerce/sale/subscription/quota/summary/?{query}"
        req = urllib.request.Request(url, headers=client.headers(accept="application/json"), method="POST")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            log.info("doubaowork quota http %s", exc.code)
            return None
        except Exception as exc:  # noqa: BLE001
            log.info("doubaowork quota error: %s", type(exc).__name__)
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        code = str(data.get("code") or "")
        if code and code != "0":
            return None
        return data

    # ------------------------------------------------------------------
    # 模型目录刷新
    # ------------------------------------------------------------------

    async def refresh_models(self, force: bool = False) -> list[dict[str, Any]]:
        """拉 ``mode_model/menu`` 完整菜单并更新目录（落盘由 models_api 统一负责）。"""
        try:
            items = await asyncio.to_thread(self._fetch_menu_items)
        except DoubaoWorkError as exc:
            self._last_refresh_error = str(exc)
            log.warning("doubaowork refresh_models failed: %s", exc)
            return list(self.models())
        count = catalog.apply_menu(items)
        self._last_refresh_at = time.time()
        self._last_refresh_error = ""
        log.info("doubaowork refresh_models: menu=%d -> catalog=%d", count, len(catalog.model_ids()))
        return list(self.models())

    def _fetch_menu_items(self) -> list[dict[str, Any]]:
        """用账号池逐个试 ``mode_model/menu``，拿**带倍率**的完整菜单。

        只有 ``aid=1044603`` 的请求才返回完整 23 项带 ``multiplier``；老账号（如
        145003）即使 aid 对了也只返回 11~12 项无倍率精简菜单——优先挑返回带
        ``multiplier`` 的账号的菜单，先拿到的精简菜单留作兜底（都不带倍率时才用）。
        """
        errors: list[str] = []
        fallback: list[dict[str, Any]] = []
        for acc in self._ordered_accounts():
            client = make_client(acc, timeout=30.0, workspace=self._workspace)
            try:
                data = client.fetch_model_menu()
            except DoubaoWorkError as exc:
                errors.append(f"{acc.uid[-4:]}:{exc.kind}")
                if exc.kind == "login_required":
                    credentials.mark_disabled(acc.uid, "login_required")
                continue
            items = parse_model_menu(data)
            if not items:
                continue
            credentials.mark_ok(acc.uid)
            if any(it.get("ratio") for it in items):
                return items
            if not fallback:
                fallback = items
        if fallback:
            return fallback
        if errors:
            raise DoubaoWorkError("mode_model/menu 全部账号失败: " + "; ".join(errors), kind="http")
        raise DoubaoWorkError("没有可用账号", kind="login_required")

    # ------------------------------------------------------------------
    # 账号选择
    # ------------------------------------------------------------------

    def _ordered_accounts(self, exclude: set[str] | None = None) -> list[credentials.Account]:
        # 模型测试弹窗指定账号时只留这个号（未指定 = 原列表，见 core.test_account）。
        return test_account.filter_candidates(candidates(self._pool, exclude))

    def _pick_sync_account(self, exclude: set[str] | None = None) -> credentials.Account | None:
        pool = self._ordered_accounts(exclude)
        return pool[0] if pool else None

    @staticmethod
    def _note_acct_meta(acc: credentials.Account, fallback_meta: Any = None) -> None:
        """把实际选中的账号写进请求级 metrics holder（``ACCOUNT_META``）。

        与 codebuddy / trae 同口径：``_instrument`` 在本请求上下文里放一个可变
        dict，metrics 落库时从同一对象读回 ``account``。流式路径的写入发生在
        ``asyncio.to_thread`` worker 里——ContextVar 赋值不跨线程（线程里
        ``ACCOUNT_META.get()`` 拿到的是 None），所以调用方先在主协程里
        ``ACCOUNT_META.get()`` 拿到 holder，再经 ``fallback_meta`` 传进来；同一
        dict 对象的变更全局可见（见 ``core.metrics_protocol.ACCOUNT_META`` 注释）。
        直接 forward 的调用方可能没有 holder，判空跳过即可。
        """
        meta = ACCOUNT_META.get()
        if not isinstance(meta, dict):
            meta = fallback_meta
        if isinstance(meta, dict):
            meta["account"] = str(acc.uid or "")


    # ------------------------------------------------------------------
    # 非流式
    # ------------------------------------------------------------------

    def _collect(
        self,
        prompt: str,
        spec: dict[str, Any],
        effort: int,
    ) -> dict[str, Any]:
        """多账号 failover 的非流式收齐（无会话：每号都重发同一整份 prompt）。

        重试策略：login_required → 标记失效并换号；rate_limited → 账号冷却并换号；
        timeout/network → 换号（同一账号每请求只试一次）。没有任何会话绑定，
        换号天然不串上下文。
        """
        errors: list[dict[str, str]] = []
        tried: set[str] = set()
        # 每个账号最多试一次（tried 防重复）；_pick_sync_account 本身已过滤
        # 失效/冷却账号——这里再加一层上限，防止账号池异常时死循环。
        for _ in range(max(1, len(credentials.list_accounts()) + 1)):
            acc = self._pick_sync_account(exclude=tried)
            if acc is None:
                break
            tried.add(acc.uid)
            test_account.note_account(acc.uid)
            self._note_acct_meta(acc)
            client = make_client(acc, timeout=self._timeout, workspace=self._workspace)
            try:
                result = client.chat_collect(
                    text=prompt,
                    model_item_key=spec["item_key"],
                    item_id=str(spec.get("item_id") or "10001"),
                    mode_id=str(spec.get("mode_id") or "3"),
                    reasoning_effort=effort,
                    model_extra_params=spec.get("extra"),
                    memory_profile_key=str(spec.get("memory_profile_key") or ""),
                )
            except DoubaoWorkError as exc:
                is_ovf = exc.kind == "context_overflow" or exc.code in STREAM_OVERFLOW_CODES
                if is_ovf:
                    exc.kind = "context_overflow"
                errors.append(_pool_err(acc, exc))
                self._handle_error(acc, exc)
                if exc.kind in _NON_ACCOUNT_KINDS:
                    # 请求级错误（含输入超上游字符上限）换号无意义，立刻止损上报
                    break
                continue
            credentials.mark_ok(acc.uid)
            self._last_ok_at = time.time()
            self._last_error = ""
            self._last_used_model = {
                "id": spec.get("id"), "item_key": spec["item_key"],
                "item_id": str(spec.get("item_id") or "10001"),
                "effort": effort, "account": acc.uid[-4:],
            }
            # 无会话模式：绝不回传/保存上游 conversation_id；usage 用字符估算兜底
            result["conversation_id"] = ""
            if not isinstance(result.get("usage"), dict) or not any(
                result["usage"].get(k) for k in ("prompt_tokens", "completion_tokens")
            ):
                result["usage"] = _usage_from_parser(None, prompt_text=prompt)
                # 非流式也要把 completion 估算补上（chat_collect 已收齐正文）
                comp = _estimate_tokens(str(result.get("text") or "") + str(result.get("reasoning") or ""))
                result["usage"]["completion_tokens"] = comp
                result["usage"]["total_tokens"] = result["usage"]["prompt_tokens"] + comp
            return result
        raise self._pool_error(errors)

    def _handle_error(self, acc: credentials.Account, exc: DoubaoWorkError) -> None:
        detail = _error_summary(exc)
        self._last_error = f"{_account_tag(acc)} · {exc.kind}: {detail}"
        if exc.kind == "login_required":
            credentials.mark_disabled(acc.uid, "login_required")
            log.warning("doubaowork: 账号 %s 登录失效，已标记失效", _account_tag(acc))
        elif exc.kind == "rate_limited":
            credentials.mark_cooldown(acc.uid, 60.0, "rate_limited")
        elif exc.kind == "context_overflow" or exc.code in STREAM_OVERFLOW_CODES:
            # 输入超上游单条字符上限是**本次请求**的问题，不是账号坏了：
            # 不递增 failures、不打账号冷却，否则大请求之后正常小请求也进不来。
            return
        else:
            st = self._pool.state(acc.uid)
            st.failures += 1
            st.last_error = detail
            st.cooldown_until = time.time() + min(60.0, 5.0 * st.failures)

    def _pool_error(self, errors: list[Any]) -> HTTPException:
        """所有账号都失败 → HTTP 错误（502/401），**不再**在流里伪装成正常文本。

        - 没配账号 / 全部登录失效 → 401；
        - 其它（上游 5xx、流内服务端错误、超窗 ``613020001`` 等）→ 502，
          ``detail`` 带每个账号的可读错误摘要（脱敏账号尾号 + 上游 code），让网关
          换档层（``_retryable_failure`` 只认真实非 2xx 响应）和 Claude Code 都能识别。

        ``errors`` 可以是 ``DoubaoWorkError``（自动加脱敏账号标识）或已经拼好的
        摘要字符串（``"****5003 豆包工作流内错误 613020001: ..."``）。
        """
        spots: list[str] = []
        kinds: list[str] = []
        for e in errors or []:
            if isinstance(e, DoubaoWorkError):
                kinds.append(e.kind)
                spots.append(_error_summary(e))
            elif isinstance(e, dict):
                kinds.append(str(e.get("kind") or "http"))
                spots.append(str(e.get("text") or ""))
            elif e:
                kinds.append("http")
                spots.append(str(e))
        summary = credentials.pool_summary()
        if not summary.get("accounts"):
            return HTTPException(
                status_code=401,
                detail="doubaowork 未配置账号：请从本机豆包桌面端导入 Cookie"
                       "（python -m buddy_proxy.doubaowork.credentials --import-local-state）",
            )
        joined = "; ".join(spots)
        all_login = bool(kinds) and all(k == "login_required" for k in kinds)
        all_overflow = bool(errors) and all(k == "context_overflow" for k in kinds)
        if all_login:
            detail = "doubaowork 所有账号登录态失效，请重新从豆包桌面端导入 Cookie：" + joined
        elif all_overflow:
            detail = (
                "doubaowork 输入文本超过豆包上游单次请求的字符上限"
                f"（上游硬上限约 26 万字符；本地目标 {protocol.PROMPT_TOTAL_CHARS:,} 字符，"
                "与模型窗口无关，1M 窗口模型也会被这条单次请求上限挡住），"
                "上游拒绝处理：" + joined
            )
            return HTTPException(
                status_code=400,
                detail={"error": {"message": detail, "type": "context_length_exceeded"}},
            )
        elif spots:
            detail = "doubaowork 上游调用失败：" + joined
        else:
            detail = "doubaowork 账号池无可用账号：全部失效/冷却中"
        return HTTPException(status_code=401 if all_login or not spots else 502, detail=detail)

    def _build_nonstream_response(
        self, result: dict[str, Any], model: str, spec: dict[str, Any]
    ) -> dict[str, Any]:
        text = result.get("text") or ""
        reasoning = result.get("reasoning") or ""
        visible, tool_calls = protocol.extract_tool_calls(text)
        message: dict[str, Any] = {"role": "assistant", "content": visible or None}
        finish_reason = "stop"
        if tool_calls:
            message["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.name, "arguments": c.arguments},
                }
                for c in tool_calls
            ]
            finish_reason = "tool_calls"
            message["content"] = visible or None
        elif visible is None:
            message["content"] = ""
        if reasoning:
            message["reasoning_content"] = reasoning
        resp: dict[str, Any] = {
            "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [{
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
            }],
            "usage": {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
            },
        }
        # 无会话模式：不回传任何上游 conversation_id
        usage = result.get("usage")
        if isinstance(usage, dict) and any(usage.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens")):
            resp["usage"] = usage
        elif isinstance(usage, dict):
            # 兜底：上游没给 usage 也没估算到（空回复）→ 至少不要用 0 覆盖已估算的值
            resp["usage"] = usage
        return resp

    # ------------------------------------------------------------------
    # 流式
    # ------------------------------------------------------------------

    async def _stream(
        self,
        *,
        prompt: str,
        model_name: str,
        spec: dict[str, Any],
        effort: int,
        include_usage: bool,
    ) -> AsyncIterator[str]:
        """兼容入口：开流 + 转发 SSE（供直接调用 ``_stream(...)`` 的旧代码/测试）。"""
        reply = await self._open_stream(prompt=prompt, spec=spec, effort=effort)
        if reply.get("error") is not None:
            raise reply["error"]
        async for chunk in self._stream_open(reply, model_name=model_name, include_usage=include_usage):
            yield chunk

    async def _stream_open(
        self,
        reply: dict[str, Any],
        *,
        model_name: str,
        include_usage: bool,
    ) -> AsyncIterator[str]:
        """把 :meth:`_open_stream` 已拿到首段的 reply 转成 OpenAI SSE 文本。

        首包后（已向客户端吐过内容）上游再报错 → 发一个 OpenAI 风格的
        ``{"error": {...}}`` chunk 收尾（带错误码与脱敏摘要），不再伪装成 assistant
        文本。
        """
        request_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"

        def _chunk(delta: dict[str, Any], finish_reason: str | None = None) -> dict[str, Any]:
            return {
                "id": request_id,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model_name,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
            }

        for delta in reply.get("first_deltas") or []:
            yield f"data: {json.dumps(_chunk(delta), ensure_ascii=False)}\n\n"
        error: HTTPException | None = None
        try:
            async for item in reply["rest"]:
                if item == "done":
                    break
                if isinstance(item, HTTPException):
                    error = item
                    continue
                if isinstance(item, DoubaoWorkError):
                    # worker 在首包后失败：带 kind 判断，登录失效→401，其余（含 613020001）→502
                    status = 401 if item.kind == "login_required" else 502
                    error = HTTPException(status_code=status, detail=_error_summary(item))
                    continue
                if isinstance(item, BaseException):
                    error = HTTPException(status_code=502, detail=f"doubaowork 流式失败：{item}")
                    continue
                yield f"data: {json.dumps(_chunk(item), ensure_ascii=False)}\n\n"
        finally:
            closer = reply.get("close")
            if callable(closer):
                closer()
        if error is not None:
            # 已向客户端吐过内容之后才失败：发 OpenAI 风格 error chunk 收尾（不伪装正常文本）。
            yield f"data: {json.dumps({'error': {'message': str(error.detail), 'type': 'upstream_error', 'code': getattr(error, 'status_code', 502)}}, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"
            return

        holder = reply.get("_result_holder") or {}
        tool_calls = holder.get("tool_calls") or reply.get("tool_calls") or []
        finish_reason = "tool_calls" if tool_calls else "stop"
        final_delta: dict[str, Any] = {}
        # 无会话模式：不回传任何上游 conversation_id
        if tool_calls:
            final_delta["tool_calls"] = [
                {
                    "index": i,
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.name, "arguments": c.arguments},
                }
                for i, c in enumerate(tool_calls)
            ]
        yield f"data: {json.dumps(_chunk(final_delta, finish_reason), ensure_ascii=False)}\n\n"
        if include_usage:
            usage = reply.get("usage") or {}
            if not any(usage.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens")):
                usage = holder.get("usage") or usage
            usage_chunk = {
                "id": request_id,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model_name,
                "choices": [],
                "usage": usage or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
            yield f"data: {json.dumps(usage_chunk, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"

    async def _open_stream(
        self,
        *,
        prompt: str,
        spec: dict[str, Any],
        effort: int,
    ) -> dict[str, Any]:
        """多账号 failover 的流式开流：拿到**首段可见内容**（或全部账号失败）才返回。

        无会话模式：不使用/不保存 conversation_id；换号后重发同一份 ``prompt``。

        返回 dict：
        - 失败：``{"error": HTTPException}``（首包前，还没向客户端吐任何内容）；
        - 成功：``{"first_deltas": [...], "rest": async iterator, "tool_calls": [...],
          "usage": {...}}``（``conversation_id`` 恒为 ``""``）。

        ``rest`` 迭代时产出 OpenAI ``delta`` dict；中途失败产出 ``HTTPException`` 后结束。
        """
        queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        loop = asyncio.get_running_loop()
        # ContextVar 不跨线程传播：在进入 to_thread 之前的主协程上下文里取到
        # _instrument 预置的 holder dict，把**同一个对象**交给 worker 线程写
        # ``account``（worker 里 ACCOUNT_META.get() 是 None）；流结束后
        # _instrument 从同一对象读回并落 metrics.jsonl。
        # 换号重试时每次都覆盖写同一 dict → 落库的是最后一个尝试的账号 uid；
        # 首包前全部失败/未选到账号则保持空串（不写错号）。
        account_meta = ACCOUNT_META.get()

        def _put(kind: str, payload: Any) -> None:
            loop.call_soon_threadsafe(queue.put_nowait, (kind, payload))

        result_holder: dict[str, Any] = {}

        def _worker() -> None:
            errors: list[DoubaoWorkError] = []
            tried: set[str] = set()
            # 同 _collect：每个账号最多试一次，外加循环上限防呆
            for _ in range(max(1, len(credentials.list_accounts()) + 1)):
                acc = self._pick_sync_account(exclude=tried)
                if acc is None:
                    break
                tried.add(acc.uid)
                test_account.note_account(acc.uid)
                self._note_acct_meta(acc, fallback_meta=account_meta)
                client = make_client(acc, timeout=self._timeout, workspace=self._workspace)
                emitted_any = False
                deltas: list[tuple[str, str]] = []
                try:
                    payload = client.build_request(
                        text=prompt,
                        model_item_key=spec["item_key"],
                        item_id=str(spec.get("item_id") or "10001"),
                        mode_id=str(spec.get("mode_id") or "3"),
                        reasoning_effort=effort,
                        model_extra_params=spec.get("extra"),
                        memory_profile_key=str(spec.get("memory_profile_key") or ""),
                    )
                    resp = client.open_completion(payload)
                    # 工具调用被 <tool_call> 标签切开在多个 delta 里（或官方 brief 把标签
                    # 剥成裸 JSON）：由 StreamTextSplitter 做「前缀缓冲 / 证伪即 flush」，
                    # 只有累计完整匹配工具标记才进工具块（审计 P0-2：短 "<" 分片不再吞正文）。
                    splitter = protocol.StreamTextSplitter()

                    def _emit_text(text: str) -> None:
                        nonlocal emitted_any
                        if not text:
                            return
                        emitted_any = True
                        _put("sse", {"role": "assistant", "content": text})

                    for ev in client.iter_events(resp):
                        deltas.extend(getattr(ev, "deltas", []) or [])
                        # reasoning 思考块可以直接实时透传，不影响工具标签判断
                        for kind, delta in getattr(ev, "deltas", []) or []:
                            if kind == "reasoning" and delta:
                                emitted_any = True
                                _put("sse", {"reasoning_content": delta})
                        for kind, delta in getattr(ev, "deltas", []) or []:
                            if kind != "text" or not delta:
                                continue
                            for piece in splitter.feed(delta):
                                _emit_text(piece)

                    # 流结束后清理残余缓冲：未确认成工具的 pending 一律当正文吐出，绝不丢
                    for piece in splitter.finish():
                        _emit_text(piece)
                    full_text = "".join(t for _, t in deltas)
                    try:
                        visible, calls = protocol.extract_tool_calls(full_text)
                    except Exception:  # noqa: BLE001 - 解析失败退化成纯文本
                        visible, calls = full_text, []
                    if calls and not splitter.in_tool_block and visible.strip():
                        # 直通模式已把含工具块分片的内容（连同标签）外发过：把原文补发不现实，
                        # 这里只记录工具调用；客户端拿到 tool_calls 后不会再依赖这段文本。
                        log.info("doubaowork: 流式直通后仍解析到 %d 个工具调用", len(calls))
                    result_holder["tool_calls"] = calls
                    result_holder["text"] = visible
                    parser = getattr(client, "_parser", None)
                    result_holder["usage"] = _usage_from_parser(parser, prompt_text=prompt)
                    if not result_holder["usage"]["completion_tokens"]:
                        # 解析器没挂上（或上游走了纯 delta 流）时才用累积的 deltas 估
                        out_text = "".join(
                            t for kind, t in deltas if kind in ("text", "reasoning")
                        )
                        result_holder["usage"]["completion_tokens"] = _estimate_tokens(out_text)
                    if calls:
                        result_holder["usage"]["completion_tokens"] += sum(
                            _estimate_tokens(c.arguments) for c in calls
                        )
                        result_holder["usage"]["total_tokens"] = (
                            result_holder["usage"]["prompt_tokens"]
                            + result_holder["usage"]["completion_tokens"]
                        )
                    credentials.mark_ok(acc.uid)
                    self._last_ok_at = time.time()
                    self._last_error = ""
                    self._last_used_model = {
                        "id": spec.get("id"), "item_key": spec["item_key"],
                        "item_id": str(spec.get("item_id") or "10001"),
                        "effort": effort, "account": acc.uid[-4:],
                    }
                    result_holder["finish"] = "ok"
                    _put("done", None)
                    return
                except DoubaoWorkError as exc:
                    is_ovf = exc.kind == "context_overflow" or exc.code in STREAM_OVERFLOW_CODES
                    if is_ovf:
                        exc.kind = "context_overflow"
                    errors.append(_pool_err(acc, exc))
                    self._handle_error(acc, exc)
                    if emitted_any or exc.kind in _NON_ACCOUNT_KINDS:
                        # 已向客户端吐过内容（不能拼接另一账号），或账号本身很好、
                        # 是模型/请求级错误（换号也没用）：如实收尾不重试。
                        result_holder["finish"] = "error"
                        result_holder["error"] = (
                            self._pool_error(errors) if exc.kind == "context_overflow" else exc
                        )
                        _put("done", None)
                        return
                    continue
                except Exception as exc:  # noqa: BLE001
                    log.error("doubaowork stream error: %s", exc)
                    result_holder["finish"] = "error"
                    result_holder["error"] = DoubaoWorkError(f"{type(exc).__name__}: {exc}", kind="http")
                    _put("done", None)
                    return
            result_holder["finish"] = "error"
            result_holder["error"] = self._pool_error(errors)
            _put("done", None)

        fut = asyncio.ensure_future(asyncio.to_thread(_worker))

        async def _events() -> AsyncIterator[Any]:
            while True:
                kind, payload = await queue.get()
                if kind == "done":
                    return
                yield payload

        events = _events()
        first_delta: dict[str, Any] | None = None
        try:
            while True:
                try:
                    item = await events.__anext__()
                except StopAsyncIteration:
                    break
                first_delta = item
                break
            if first_delta is None:
                # 没拿到任何内容 → 必须等到 worker 结束才知道是成功(空回复)还是失败
                await fut
                if result_holder.get("finish") == "error":
                    err = result_holder.get("error")
                    if isinstance(err, HTTPException):
                        return {"error": err}
                    if isinstance(err, DoubaoWorkError):
                        if err.kind == "context_overflow" or err.code in STREAM_OVERFLOW_CODES:
                            return {"error": self._pool_error([_pool_err_from_err(err)])}
                        status = 401 if err.kind == "login_required" else 502
                        return {"error": HTTPException(status_code=status, detail=_error_summary(err))}
                    return {"error": self._pool_error([])}
                return {
                    "first_deltas": [],
                    "rest": _empty_rest(),
                    "_result_holder": result_holder,
                    "tool_calls": result_holder.get("tool_calls") or [],
                    "conversation_id": "",
                    "usage": result_holder.get("usage") or {},
                    "text": result_holder.get("text") or "",
                }
        except BaseException:
            fut.cancel()
            raise

        # 已经从队列取到首段内容：现在可以确定成功；把首段之后剩下的 delta 和
        # worker 的结果做成 rest 迭代器。
        async def _rest() -> AsyncIterator[Any]:
            nonlocal fut
            try:
                async for item in events:
                    yield item
                await fut
            finally:
                if not fut.done():
                    fut.cancel()
            # worker 先 put 完所有 sse 再 put done（且写完 result_holder 后才 put done），
            # 所以这里 result_holder["tool_calls"] 等字段一定已就绪。
            if result_holder.get("finish") == "error":
                err = result_holder.get("error")
                if isinstance(err, HTTPException):
                    yield err
                else:
                    yield DoubaoWorkError(str(err or "unknown error"), kind="http")
                return

        def _close() -> None:
            if not fut.done():
                fut.cancel()

        return {
            "first_deltas": [first_delta],
            "rest": _rest(),
            "close": _close,
            "_result_holder": result_holder,
            "tool_calls": result_holder.get("tool_calls") or [],
            "conversation_id": "",
            "usage": result_holder.get("usage") or {},
            "text": result_holder.get("text") or "",
        }


# ---------------------------------------------------------------------------
# 工具：模型菜单解析（mode_model/menu）
# ---------------------------------------------------------------------------


def parse_model_menu(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """``POST /alice/slot/mode_model/menu`` 响应 → 菜单项列表（含倍率/窗口/档位）。

    菜单在 ``data.menu_conf_v2.model_list.item_list``（没有 v2 时退回
    ``data.menu_conf.model_list.item_list``）。每项提取：

    - ``model_item_key`` / ``item_id`` / ``name`` / ``model_description``
    - ``multiplier.text`` → ``ratio``（真实倍率，如 ``0.08x``）
    - ``tag_list[].text`` → ``tag_list``（新上线/限时优惠/即将下线）
    - ``context_length_config``：``default_key`` + 档位列表（256k/300k/1m）
    - ``model_extra_params``（``total_window_size`` / ``memory_profile``）
    - ``reasoning_effort_config``：``default_level`` + 合法档位列表
    - ``default_mode``（对话时作 ``mode_id``）
    - ``agent_mode``（菜单 ``mode_list`` 的 mode 层级：Chat ``2`` / Work ``1``；
      模型条目自己没带时从所在 mode 继承）
    """
    root = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(root, dict):
        return []
    menu = root.get("menu_conf_v2") if isinstance(root.get("menu_conf_v2"), dict) else None
    if not isinstance(menu, dict):
        menu = root.get("menu_conf") if isinstance(root.get("menu_conf"), dict) else {}
    item_list = (menu.get("model_list") or {}).get("item_list") or []
    #: mode_id → agent_mode（``mode_list.item_list[].{mode_id, agent_mode}``，
    #: 对照官方 CLI ``mode_list=[{mode_id:"1",agent_mode:2},{mode_id:"3",agent_mode:1}]``）。
    mode_agent: dict[str, str] = {}
    for mode in ((menu.get("mode_list") or {}).get("item_list") or []):
        if not isinstance(mode, dict):
            continue
        mid = str(mode.get("mode_id") or "").strip()
        am = mode.get("agent_mode")
        if mid and am is not None and str(am).strip() != "":
            mode_agent[mid] = str(am).strip()
    if not item_list:
        # 某些响应把模型放在 mode_list[].model_list 里；取第一个非空 model_list
        for mode in ((menu.get("mode_list") or {}).get("item_list") or []):
            if isinstance(mode, dict):
                cand = (mode.get("model_list") or {}).get("item_list") or []
                if cand:
                    item_list = cand
                    break
    items: list[dict[str, Any]] = []
    for raw in item_list:
        if not isinstance(raw, dict):
            continue
        key = raw.get("model_item_key")
        if not key:
            continue
        name = str(raw.get("name") or "").strip()
        ratio = str(((raw.get("multiplier") or {}) if isinstance(raw.get("multiplier"), dict) else {}).get("text") or "").strip()
        tags = [
            str(t.get("text") or "").strip()
            for t in (raw.get("tag_list") or [])
            if isinstance(t, dict) and t.get("text")
        ]
        clc = raw.get("context_length_config") if isinstance(raw.get("context_length_config"), dict) else None
        context_opts: list[str] = []
        context_default = ""
        if clc:
            context_default = str(clc.get("default_key") or "").strip()
            context_opts = [
                str(o.get("key") or "").strip()
                for o in (clc.get("option_list") or [])
                if isinstance(o, dict) and o.get("key")
            ]
        eff = raw.get("reasoning_effort_config") if isinstance(raw.get("reasoning_effort_config"), dict) else None
        effort_cfg: dict[str, Any] | None = None
        if eff:
            effort_cfg = {
                "default_level": eff.get("default_level"),
                "option_list": [
                    o.get("level") for o in (eff.get("option_list") or [])
                    if isinstance(o, dict) and o.get("level") is not None
                ],
            }
        default_mode = str(raw.get("default_mode") or "").strip()
        agent_mode = raw.get("agent_mode")
        if agent_mode is None or str(agent_mode).strip() == "":
            agent_mode = mode_agent.get(default_mode)
        items.append({
            "model_item_key": str(key),
            "item_id": str(raw.get("item_id") or ""),
            "name": name,
            "model_description": str(raw.get("model_description") or "").strip(),
            "ratio": ratio,
            "tag_list": tags,
            "model_extra_params": raw.get("model_extra_params"),
            "context_length_config": {"default_key": context_default, "option_list": context_opts} if clc else None,
            "reasoning_effort_config": effort_cfg,
            "default_mode": default_mode,
            "agent_mode": str(agent_mode).strip() if agent_mode is not None else "",
        })
    return items


# ---------------------------------------------------------------------------
# 工具：brief_list 菜单解析
# ---------------------------------------------------------------------------


def parse_brief_list_menu(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """``brief_list`` 响应 → 菜单项列表（``action_type==11`` 的 ``menu_conf_v2``）。"""
    root = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(root, dict):
        return []
    entries = root.get("entry_list") or root.get("data", {}).get("entry_list") or []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if int(entry.get("action_type") or 0) != 11:
            continue
        conf = entry.get("active_switch_conf") or {}
        if not isinstance(conf, dict):
            continue
        menu = conf.get("menu_conf_v2") if conf.get("use_menu_conf_v2") else None
        if not isinstance(menu, dict):
            menu = conf.get("menu_conf") or {}
        item_list = (menu.get("model_list") or {}).get("item_list") or []
        items: list[dict[str, Any]] = []
        for raw in item_list:
            if not isinstance(raw, dict):
                continue
            key = raw.get("model_item_key")
            if not key:
                continue
            items.append({
                "model_item_key": str(key),
                "item_id": str(raw.get("item_id") or ""),
                "name": str(raw.get("name") or ""),
                "model_extra_params": raw.get("model_extra_params"),
                "reasoning_effort_config": raw.get("reasoning_effort_config"),
                "subscribe_config": raw.get("subscribe_config"),
            })
        if items:
            return items
    return []


# ---------------------------------------------------------------------------
# 流式解析桥（把 SSE 事件转成 delta 列表）
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Anthropic 流转换（复用 doubao 同款 converter）
# ---------------------------------------------------------------------------


async def _to_anthropic_stream(gen: AsyncIterator[str], model: str) -> AsyncIterator[str]:
    from ..protocols.anthropic_adapter import AnthropicStreamConverter

    converter = AnthropicStreamConverter(model)

    def _emit(event_name: str, payload: dict[str, Any]) -> str:
        return f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

    def _error_event(message: str, code: Any = None) -> str:
        err: dict[str, Any] = {"type": "api_error", "message": message}
        if code is not None:
            err["code"] = code
        return _emit("error", {"type": "error", "error": err})

    try:
        async for sse in gen:
            for line in sse.splitlines():
                line = line.strip()
                if not line or line.startswith(":") or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if not isinstance(chunk, dict):
                    continue
                if isinstance(chunk.get("error"), dict):
                    # OpenAI 风格 error chunk（首包后上游才失败）：转成 Anthropic error 事件
                    err = chunk["error"]
                    yield _error_event(str(err.get("message") or "doubaowork stream error"), err.get("code"))
                    return
                for name, payload in converter.feed_chunk(chunk):
                    yield _emit(name, payload)
        for name, payload in converter.finish():
            yield _emit(name, payload)
    except HTTPException as exc:
        # 首包前所有账号都失败：原样抛给上层（StreamingResponse 还没开始写字节）
        raise
    except Exception as exc:  # noqa: BLE001
        log.warning("doubaowork anthropic stream aborted: %s: %s", type(exc).__name__, exc)
        yield _error_event(f"{type(exc).__name__}: {exc}")
        return
    yield "data: [DONE]\n\n"
