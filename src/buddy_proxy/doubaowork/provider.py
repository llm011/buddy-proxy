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
import hashlib
import json
import logging
import re
import time
import uuid
from typing import Any, AsyncIterator, Sequence

from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from ..providers.base import BaseProvider
from ..core import test_account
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


def _extract_usage(parser: Any) -> dict[str, int]:
    """从 SSE 事件里尽力抠出 usage（上游多数模型不返回，缺省 0）。"""
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    for ev in getattr(parser, "events", None) or []:
        data = getattr(ev, "data", None)
        if isinstance(data, dict) and isinstance(data.get("usage"), dict):
            u = data["usage"]
            for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
                v = u.get(k)
                if isinstance(v, int) and not isinstance(v, bool):
                    usage[k] = v
    return usage



_METADATA_SESSION_RE = re.compile(r"(?:^|_)session_([A-Za-z0-9._:-]+)$")


def _metadata_session_id(meta: Any) -> str:
    """从 ``metadata`` 里取**会话级** id（绝不把 ``user_id`` 本身当会话 key）。

    - 明确传的 ``conversation_id`` / ``session_id`` 字段直接用；
    - Claude Code 把 ``metadata.user_id`` 塞成 ``user_<hash>_account_<uuid>_session_<uuid>``
      （或 JSON 字符串 ``{"session_id": ...}``）：只有里面的 session 段才是会话级，
      整串 user_id 是「用户/设备级」稳定值——不同窗口/任务共用一个 user_id，直接
      拿来当 key 会把两个会话的上下文串在一起（线上 ``session_hash`` 连续相同的根因）。
    """
    if not isinstance(meta, dict):
        return ""
    for key in ("conversation_id", "session_id"):
        v = meta.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()[:200]
    raw = meta.get("user_id")
    if not isinstance(raw, str) or not raw.strip():
        return ""
    text = raw.strip()
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            for key in ("session_id", "sessionId", "conversation_id"):
                v = parsed.get(key)
                if isinstance(v, str) and v.strip():
                    return v.strip()[:200]
        return ""
    m = _METADATA_SESSION_RE.search(text)
    if m:
        return m.group(1)[:200]
    return ""


#: Claude Code 注入的动态块标签名（环境信息/命令提示等，内容会随上下文变化）。
_DYNAMIC_TAGS = (
    "system-reminder", "local-command-caveat", "command-name", "command-message",
    "command-args", "system_reminder",
)
_DYNAMIC_TAG_RE = re.compile(
    r"<\s*(/?)\s*(" + "|".join(_DYNAMIC_TAGS) + r")\b[^>]*>", re.I,
)


def _strip_dynamic_blocks(raw: str) -> str:
    """剥掉 Claude Code 注入的动态块（支持嵌套/跨行/大小写差异）。

    逐标签做深度计数：遇到开标签深度 +1、闭标签 -1，深度 > 0 的区间内容整体丢弃；
    嵌套（外层里还有同名标签）也能整块剥掉，不会只剥一半。
    """
    out: list[str] = []
    depth = 0
    cursor = 0
    for m in _DYNAMIC_TAG_RE.finditer(raw):
        closing = bool(m.group(1))
        seg = raw[cursor:m.start()]
        if depth == 0:
            out.append(seg)
        cursor = m.end()
        if closing:
            depth = max(0, depth - 1)
        else:
            depth += 1
    tail = raw[cursor:]
    if depth == 0:
        out.append(tail)
    return "".join(out)


def _first_user_fingerprint(messages: list[dict[str, Any]]) -> str:
    """首条 user 文本的规范化指纹（去动态注入块前缀 + 取前 500 字符哈希）。

    Claude Code 的 ``messages[0]`` 常带 ``<system-reminder>`` / ``<local-command-caveat>``
    等注入块（环境信息、提醒偶尔变化），整段哈希会让同一会话每轮换指纹。这里剥掉
    这些标签块（多行/嵌套也剥，反复直到稳定），再取稳定前缀做哈希。
    """
    for m in messages:
        if not isinstance(m, dict) or str(m.get("role") or "").lower() != "user":
            continue
        raw = protocol.extract_text(m.get("content")).strip()
        if not raw:
            continue
        norm = _strip_dynamic_blocks(raw)
        norm = re.sub(r"\s+", " ", norm).strip()
        if not norm:
            continue
        return hashlib.sha256(norm[:500].encode("utf-8")).hexdigest()[:20]
    return ""


def _last_message_hash(messages: list[dict[str, Any]]) -> str:
    """会话末尾一条消息（通常是 user 提问或 tool 返回）的内容哈希。

    用来区分「同一条请求重试」（末条不变 → 复用会话、重发同一份增量）和
    「正常推进」（末条变了 → 发新的增量）。
    """
    if not messages:
        return ""
    last = messages[-1]
    if not isinstance(last, dict):
        return ""
    role = str(last.get("role") or "")
    body = ""
    if role == "assistant":
        body = _format_tool_calls_for_hash(last.get("tool_calls")) + str(last.get("content") or "")
    else:
        body = protocol.extract_text(last.get("content"))
    return hashlib.sha256(f"{role}:{body}".encode("utf-8")).hexdigest()[:20]


def _format_tool_calls_for_hash(tool_calls: Any) -> str:
    if not isinstance(tool_calls, list):
        return ""
    try:
        return json.dumps(tool_calls, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(tool_calls)


#: 同一条请求连续重试时最多复用几次同一会话；超过就改走新建会话（首轮压平带
#: 完整上下文），避免同一条增量被反复重发、在旧会话里重复叠加。
_MAX_RETRY_REUSE = 2


def _session_reuse_decision(st: dict[str, Any], messages: list[dict[str, Any]], msg_count: int) -> str:
    """判定本次请求能否复用上次的上游 ``conversation_id``。

    - ``reuse``：消息数变大（正常多轮推进/新增工具返回）→ 走增量续聊；
    - ``retry``：消息数不变且末条消息一致（同一条请求超时重试）→ 复用同一会话，
      重发同一份增量，不去新建空白会话浪费积分（连续重试超过 ``_MAX_RETRY_REUSE``
      次则改判 ``new``，防止重复叠加）；
    - ``new``：消息数变小（/compact 重写历史）或末条不一致（分叉）→ 新建会话，
      由首轮压平带上完整上下文（新预算下装得下摘要 + 近期轮次）。
    """
    prev_count = int(st.get("count") or 0)
    prev_tail = str(st.get("tail") or "")
    cur_tail = _last_message_hash(messages)
    if msg_count > prev_count:
        return "reuse"
    if msg_count == prev_count and (not prev_tail or prev_tail == cur_tail):
        if int(st.get("retries") or 0) >= _MAX_RETRY_REUSE:
            return "new"
        return "retry"
    return "new"


def _session_fingerprint(messages: list[dict[str, Any]], body: dict[str, Any], model: str = "") -> str:
    """会话指纹（上游 ``conversation_id`` 的归属键）。

    **模型维度必须参与**：同一会话切不同模型不能共用上游 conversation_id。
    层级：
    1. ``metadata`` 的会话级 id（``conversation_id`` / ``session_id`` / user_id 里的
       session 段）——必须存在；没有 session 段的 user_id 不算；
    2. 否则用「用户/设备级前缀（``metadata.user_id`` 原文或 ``body.user``）+ 首条
       真实 user 文本的规范化指纹」组合——同机不同会话靠首条 user 区分，避免串话。
    """
    model_part = f"{model}::" if model else ""
    meta = body.get("metadata")
    sid = _metadata_session_id(meta)
    if sid:
        return f"{model_part}m:{sid}"
    user_scope = ""
    if isinstance(meta, dict):
        uid = meta.get("user_id")
        if isinstance(uid, str) and uid.strip():
            user_scope = uid.strip()[:200]
    if not user_scope:
        explicit = body.get("user")
        if isinstance(explicit, str) and explicit.strip():
            user_scope = explicit.strip()[:200]
    first = _first_user_fingerprint(messages)
    if user_scope and first:
        return f"{model_part}u:{user_scope}#{first}"
    if first:
        return f"{model_part}h:{first}"
    return ""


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
        #: 会话 → 账号 uid 的绑定（多账号之间不串 conversation_id）。
        self._conversation_owner: dict[str, str] = {}
        # 会话指纹 -> {"conv": 上游 conversation_id, "uid": 创建它的账号 uid, "ts": 最后活跃时间}
        # Claude Code 不会传 conversation_id，但同一会话首条 user 文本稳定：据此复用上游会话，
        # 后续轮次只发增量（避免每次都把全量历史压进一条新会话触发单次字符墙）。
        self._session_convs: dict[str, dict[str, Any]] = {}
        #: 本次进程里最后一次成功响应用的模型/参数（测试与排障用）。
        self._last_used_model: dict[str, Any] = {}

    # ------------------------------------------------------------------
    # BaseProvider 接口
    # ------------------------------------------------------------------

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
        requested_model = body.get("model", catalog.DEFAULT_MODEL)
        spec = self.resolve_model(requested_model)
        if spec is None:
            raise HTTPException(status_code=400, detail=f"unknown doubaowork model '{requested_model}'")
        model_id = str(requested_model)
        prefix = f"{self.id}/"
        if model_id.startswith(prefix):
            model_id = model_id[len(prefix):]

        messages = body.get("messages") or []
        if not isinstance(messages, list) or not messages:
            raise HTTPException(status_code=400, detail="no messages")
        conversation_id = str(body.get("conversation_id") or "")
        session_key = _session_fingerprint(messages, body, model=model_id)
        session_tail = _last_message_hash(messages)
        prefer_uid = ""
        msg_count = len(messages)
        if not conversation_id and session_key:
            st = self._session_get(session_key)
            if st:
                decision = _session_reuse_decision(st, messages, msg_count)
                if decision in ("reuse", "retry"):
                    # reuse：正常多轮推进（msg_count 变大且前缀一致）→ 只发增量；
                    # retry：同一条请求重试（msg_count 与末条一致）→ 复用同一会话、同一份
                    #        增量重发，避免每次重试都新建空白会话浪费积分。
                    conversation_id = st["conv"]
                    prefer_uid = st["uid"]
                    if decision == "retry":
                        st["retries"] = int(st.get("retries") or 0) + 1
                    else:
                        st["retries"] = 0
        tools = body.get("tools")
        tool_choice = body.get("tool_choice")
        effort = _effort_for_model(spec, body.get("reasoning_effort"))
        prompt = protocol.build_user_prompt(
            messages,
            tools=tools,
            tool_choice=tool_choice,
            has_conversation=bool(conversation_id),
        )
        if not prompt.strip():
            raise HTTPException(status_code=400, detail="no text content")
        if body.get("stream"):
            include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
            # 首包闸门：先拿到第一段内容（或全部账号失败）才建 StreamingResponse；
            # 首包前失败直接抛 HTTPException（502/401），让网关换档层 / 客户端
            # 看到真实非 200 状态码，而不是 HTTP 200 + 一段 [Error: ...] 文本。
            reply = await self._open_stream(
                prompt=prompt, spec=spec, conversation_id=conversation_id, effort=effort,
                prefer_uid=prefer_uid, session_key=session_key, session_count=msg_count,
                session_tail=session_tail,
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

        result = await asyncio.to_thread(
            self._collect, prompt, spec, conversation_id, effort, prefer_uid, session_key, msg_count,
            session_tail,
        )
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


    def _session_get(self, key: str) -> dict[str, Any] | None:
        item = self._session_convs.get(key)
        if not item:
            return None
        if time.time() - float(item.get("ts") or 0) > 3600:
            self._session_convs.pop(key, None)
            return None
        return item

    def _session_put(self, key: str, conv_id: str, uid: str, count: int = 0, tail: str = "") -> None:
        if len(self._session_convs) > 5000:
            now = time.time()
            for k in [k for k, v in self._session_convs.items() if now - float(v.get("ts") or 0) > 3600]:
                self._session_convs.pop(k, None)
        prev = self._session_convs.get(key) or {}
        retries = 0
        if str(prev.get("conv") or "") == conv_id and str(prev.get("tail") or "") == tail:
            retries = int(prev.get("retries") or 0)  # 同一轮的重试计数保留
        self._session_convs[key] = {
            "conv": conv_id, "uid": uid, "ts": time.time(), "count": count, "tail": tail,
            "retries": retries,
        }

    def _pick_prefer_sync_account(self, prefer_uid: str, *, exclude: set[str] | None = None) -> Any:
        exclude = exclude or set()
        if prefer_uid and prefer_uid not in exclude:
            acc = credentials.load_account(prefer_uid)
            if acc is not None and not acc.disabled and not acc.expired:
                return acc
        return self._pick_sync_account(exclude=exclude)

    def _account_for(self, conversation_id: str) -> tuple[credentials.Account | None, bool]:
        """按会话尽量固定账号（返回 (账号, 是否需要新建会话)）。"""
        owner = self._conversation_owner.get(conversation_id) if conversation_id else None
        if owner:
            acc = credentials.load_account(owner)
            if acc is not None and not acc.disabled and not acc.expired:
                return acc, False
            # 绑定的账号失效了：只好换号，并强制丢弃旧 conversation_id
            return self._pick_sync_account(), True
        return self._pick_sync_account(), bool(conversation_id)

    # ------------------------------------------------------------------
    # 非流式
    # ------------------------------------------------------------------

    def _collect(
        self,
        prompt: str,
        spec: dict[str, Any],
        conversation_id: str,
        effort: int,
        prefer_uid: str = "",
        session_key: str = "",
        session_count: int = 0,
        session_tail: str = "",
    ) -> dict[str, Any]:
        """多账号 failover 的非流式收齐。

        重试策略：login_required → 标记失效并换号；rate_limited → 账号冷却并换号；
        timeout/network → 换号（同一账号每请求只试一次）。全过程不串 conversation_id。
        """
        errors: list[dict[str, str]] = []
        tried: set[str] = set()
        use_conv = conversation_id
        # 每个账号最多试一次（tried 防重复）；_pick_sync_account 本身已过滤
        # 失效/冷却账号——这里再加一层上限，防止账号池异常时死循环。
        for _ in range(max(1, len(credentials.list_accounts()) + 1)):
            acc = self._pick_prefer_sync_account(prefer_uid if use_conv else "", exclude=tried)
            if acc is None:
                break
            if use_conv and prefer_uid and acc.uid != prefer_uid:
                use_conv = ""
            tried.add(acc.uid)
            test_account.note_account(acc.uid)
            client = make_client(acc, timeout=self._timeout, workspace=self._workspace)
            try:
                result = client.chat_collect(
                    text=prompt,
                    model_item_key=spec["item_key"],
                    item_id=str(spec.get("item_id") or "10001"),
                    mode_id=str(spec.get("mode_id") or "3"),
                    reasoning_effort=effort,
                    conversation_id=use_conv,
                    model_extra_params=spec.get("extra"),
                    memory_profile_key=str(spec.get("memory_profile_key") or ""),
                )
            except DoubaoWorkError as exc:
                is_ovf = exc.kind == "context_overflow" or exc.code in STREAM_OVERFLOW_CODES
                if is_ovf:
                    exc.kind = "context_overflow"
                errors.append(_pool_err(acc, exc))
                self._handle_error(acc, exc)
                use_conv = ""  # 换号后不复用上一位账号的会话
                if exc.kind in _NON_ACCOUNT_KINDS:
                    # 请求级错误（含输入超上游字符上限）换号无意义，立刻止损上报
                    break
                continue
            credentials.mark_ok(acc.uid)
            self._last_ok_at = time.time()
            if session_key and result.get("conversation_id"):
                self._session_put(session_key, result["conversation_id"], acc.uid, session_count,
                                  session_tail)
            self._last_error = ""
            self._last_used_model = {
                "id": spec.get("id"), "item_key": spec["item_key"],
                "item_id": str(spec.get("item_id") or "10001"),
                "effort": effort, "account": acc.uid[-4:],
            }
            if result.get("conversation_id"):
                self._conversation_owner[result["conversation_id"]] = acc.uid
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
                "doubaowork 输入文本超过豆包上游单条消息字符上限（约 262,144 字符），"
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
        if result.get("conversation_id"):
            resp["conversation_id"] = result["conversation_id"]
        usage = result.get("usage")
        if isinstance(usage, dict) and any(usage.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens")):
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
        conversation_id: str,
        effort: int,
        include_usage: bool,
    ) -> AsyncIterator[str]:
        """兼容入口：开流 + 转发 SSE（供直接调用 ``_stream(...)`` 的旧代码/测试）。"""
        reply = await self._open_stream(
            prompt=prompt, spec=spec, conversation_id=conversation_id, effort=effort,
        )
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
        conv_id = holder.get("conversation_id") or reply.get("conversation_id")
        if conv_id:
            final_delta["conversation_id"] = conv_id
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
            usage_chunk = {
                "id": request_id,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model_name,
                "choices": [],
                "usage": reply.get("usage") or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
            yield f"data: {json.dumps(usage_chunk, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"

    async def _open_stream(
        self,
        *,
        prompt: str,
        spec: dict[str, Any],
        conversation_id: str,
        effort: int,
        prefer_uid: str = "",
        session_key: str = "",
        session_count: int = 0,
        session_tail: str = "",
    ) -> dict[str, Any]:
        """多账号 failover 的流式开流：拿到**首段可见内容**（或全部账号失败）才返回。

        返回 dict：
        - 失败：``{"error": HTTPException}``（首包前，还没向客户端吐任何内容）；
        - 成功：``{"first_deltas": [...], "rest": async iterator, "tool_calls": [...],
          "conversation_id": "...", "usage": {...}}``。

        ``rest`` 迭代时产出 OpenAI ``delta`` dict；中途失败产出 ``HTTPException`` 后结束。
        """
        queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def _put(kind: str, payload: Any) -> None:
            loop.call_soon_threadsafe(queue.put_nowait, (kind, payload))

        result_holder: dict[str, Any] = {}

        def _worker() -> None:
            errors: list[DoubaoWorkError] = []
            tried: set[str] = set()
            use_conv = conversation_id
            # 同 _collect：每个账号最多试一次，外加循环上限防呆
            for _ in range(max(1, len(credentials.list_accounts()) + 1)):
                acc = self._pick_prefer_sync_account(prefer_uid if use_conv else "", exclude=tried)
                if acc is None:
                    break
                if use_conv and prefer_uid and acc.uid != prefer_uid:
                    use_conv = ""
                tried.add(acc.uid)
                test_account.note_account(acc.uid)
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
                        conversation_id=use_conv,
                        model_extra_params=spec.get("extra"),
                    memory_profile_key=str(spec.get("memory_profile_key") or ""),
                    )
                    resp = client.open_completion(payload)
                    # 工具调用被 <tool_call> 标签切开在多个 delta 里：还没开始
                    # 向客户端吐正文前，先缓冲看这段文本会不会变成工具块，避免把
                    # "<tool_call>" 前缀泄给客户端。一旦开始吐正文就逐 delta 直通。
                    streaming_started = False
                    in_tool_block = False
                    text_buf = ""  # 未确认非工具调用前暂存的 text delta

                    def _flush_text_buf() -> None:
                        nonlocal text_buf, emitted_any
                        if text_buf:
                            emitted_any = True
                            _put("sse", {"role": "assistant", "content": text_buf})
                            text_buf = ""

                    for ev in client.iter_events(resp):
                        deltas.extend(getattr(ev, "deltas", []) or [])
                        # reasoning 思考块可以直接实时透传，不影响工具标签判断
                        for kind, delta in getattr(ev, "deltas", []) or []:
                            if kind == "reasoning" and delta:
                                emitted_any = True
                                _put("sse", {"reasoning_content": delta})
                        if in_tool_block:
                            continue
                        if not streaming_started:
                            for kind, delta in getattr(ev, "deltas", []) or []:
                                if kind == "text" and delta:
                                    text_buf += delta
                            acc_text = text_buf.lstrip()
                            if not acc_text:
                                continue
                            # 前缀仍可能是 <tool_call> 或 {"name":...}：继续攒（最多攒 128 字符）
                            # JSON 起始后允许换行/空白，只要仍处于 '{"name"' / '{"arguments"' 的前缀就继续缓冲
                            compact_head = acc_text[:32].replace("\n", "").replace(" ", "")
                            is_json_tool_prefix = (
                                compact_head.startswith("{")
                                and len(compact_head) <= 18
                                and (compact_head == "{"
                                     or '{"name"'.startswith(compact_head)
                                     or '{"arguments"'.startswith(compact_head))
                            )
                            is_prefix = (
                                (len(acc_text) < 11 and "<tool_call>".startswith(acc_text))
                                or is_json_tool_prefix
                            )
                            if "<tool_call>" in acc_text or ('"name"' in acc_text[:32] and acc_text.startswith("{")):
                                in_tool_block = True
                                text_buf = ""
                                continue
                            if is_prefix and len(acc_text) < 128:
                                continue
                            # 确认是普通正文，放出缓冲并进入直通模式
                            streaming_started = True
                            _flush_text_buf()
                            continue
                        # 已开始吐普通正文：若中途出现 <tool_call> 起始则停发后续内容，留到最后统一补 tool_calls
                        for kind, delta in getattr(ev, "deltas", []) or []:
                            if kind != "text" or not delta:
                                continue
                            if "<tool_call>" in delta or (len(delta) <= 11 and "<tool_call>".startswith(delta)):
                                in_tool_block = True
                                break
                            emitted_any = True
                            _put("sse", {"role": "assistant", "content": delta})

                    # 流结束后清理残余缓冲（非工具块时放出）
                    if text_buf and not in_tool_block:
                        _flush_text_buf()
                    full_text = "".join(t for _, t in deltas)
                    visible, calls = protocol.extract_tool_calls(full_text)
                    result_holder["conversation_id"] = getattr(client, "conversation_id", "")
                    result_holder["tool_calls"] = calls
                    result_holder["text"] = visible
                    result_holder["usage"] = _extract_usage(getattr(client, "_parser", None))
                    credentials.mark_ok(acc.uid)
                    self._last_ok_at = time.time()
                    self._last_error = ""
                    if result_holder.get("conversation_id"):
                        self._conversation_owner[result_holder["conversation_id"]] = acc.uid
                    if session_key and result_holder.get("conversation_id"):
                        self._session_put(session_key, result_holder["conversation_id"], acc.uid,
                                          session_count, session_tail)
                    result_holder["finish"] = "ok"
                    _put("done", None)
                    return
                except DoubaoWorkError as exc:
                    is_ovf = exc.kind == "context_overflow" or exc.code in STREAM_OVERFLOW_CODES
                    if is_ovf:
                        exc.kind = "context_overflow"
                    errors.append(_pool_err(acc, exc))
                    self._handle_error(acc, exc)
                    use_conv = ""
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
                    "conversation_id": result_holder.get("conversation_id") or "",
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
            "conversation_id": result_holder.get("conversation_id") or "",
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
    """
    root = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(root, dict):
        return []
    menu = root.get("menu_conf_v2") if isinstance(root.get("menu_conf_v2"), dict) else None
    if not isinstance(menu, dict):
        menu = root.get("menu_conf") if isinstance(root.get("menu_conf"), dict) else {}
    item_list = (menu.get("model_list") or {}).get("item_list") or []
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
            "default_mode": str(raw.get("default_mode") or "").strip(),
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
