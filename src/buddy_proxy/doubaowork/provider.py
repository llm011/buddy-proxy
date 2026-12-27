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

#: 推理强度：OpenAI reasoning_effort 文本 → 豆包 1..7 档（none..max）。
_EFFORT_MAP = {
    "none": 1, "minimal": 2, "low": 3, "medium": 4, "high": 5,
    "xhigh": 6, "max": 7,
}


#: 账号无关错误：换号也不会好转，直接如实返回。
_NON_ACCOUNT_KINDS = frozenset({"risk_control", "permission_denied", "invalid_model"})


def _effort_to_int(value: Any, default: int = 4) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int) and 1 <= value <= 7:
        return value
    if isinstance(value, str):
        key = value.strip().lower()
        if key in _EFFORT_MAP:
            return _EFFORT_MAP[key]
        if key.isdigit() and 1 <= int(key) <= 7:
            return int(key)
    return default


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
                "tool_call": True,
                "reasoning": True,
            })
        return out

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
        model_plain = spec.get("name") or requested_model
        model_id = str(requested_model)
        prefix = f"{self.id}/"
        if model_id.startswith(prefix):
            model_id = model_id[len(prefix):]

        messages = body.get("messages") or []
        if not isinstance(messages, list) or not messages:
            raise HTTPException(status_code=400, detail="no messages")
        conversation_id = str(body.get("conversation_id") or "")
        tools = body.get("tools")
        tool_choice = body.get("tool_choice")
        effort = _effort_to_int(body.get("reasoning_effort"), default=4)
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
            gen = self._stream(
                prompt=prompt,
                model_name=model_id,
                spec=spec,
                conversation_id=conversation_id,
                effort=effort,
                include_usage=include_usage,
            )
            if protocol_name == "anthropic":
                gen = _to_anthropic_stream(gen, model_id)
            return StreamingResponse(
                gen,
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "Connection": "close"},
            )

        result = await asyncio.to_thread(
            self._collect, prompt, spec, conversation_id, effort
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

    def checkin_claim(self, *, allow_launch: bool = True) -> dict[str, Any] | None:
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
        """拉 ``brief_list`` 真实菜单并更新目录（落盘由 core.model_snapshot 负责）。"""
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
        """用账号池逐个试 ``brief_list``，解析菜单项。"""
        errors: list[str] = []
        for acc in self._ordered_accounts():
            client = make_client(acc, timeout=30.0, workspace=self._workspace)
            try:
                data = client.fetch_brief_list()
            except DoubaoWorkError as exc:
                errors.append(f"{acc.uid[-4:]}:{exc.kind}")
                if exc.kind == "login_required":
                    credentials.mark_disabled(acc.uid, "login_required")
                continue
            items = parse_brief_list_menu(data)
            if items:
                credentials.mark_ok(acc.uid)
                return items
        if errors:
            raise DoubaoWorkError("brief_list 全部账号失败: " + "; ".join(errors), kind="http")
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
    ) -> dict[str, Any]:
        """多账号 failover 的非流式收齐。

        重试策略：login_required → 标记失效并换号；rate_limited → 账号冷却并换号；
        timeout/network → 换号（同一账号每请求只试一次）。全过程不串 conversation_id。
        """
        errors: list[str] = []
        tried: set[str] = set()
        use_conv = conversation_id
        # 每个账号最多试一次（tried 防重复）；_pick_sync_account 本身已过滤
        # 失效/冷却账号——这里再加一层上限，防止账号池异常时死循环。
        for _ in range(max(1, len(credentials.list_accounts()) + 1)):
            acc = self._pick_sync_account(exclude=tried)
            if acc is None:
                break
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
                )
            except DoubaoWorkError as exc:
                errors.append(f"{acc.uid[-4:]}:{exc.kind}")
                self._handle_error(acc, exc)
                use_conv = ""  # 换号后不复用上一位账号的会话
                if exc.kind in _NON_ACCOUNT_KINDS:
                    break
                continue
            credentials.mark_ok(acc.uid)
            self._last_ok_at = time.time()
            self._last_error = ""
            if result.get("conversation_id"):
                self._conversation_owner[result["conversation_id"]] = acc.uid
            return result
        raise self._pool_error(errors)

    def _handle_error(self, acc: credentials.Account, exc: DoubaoWorkError) -> None:
        self._last_error = f"{acc.uid[-4:]}:{exc.kind}: {exc}"
        if exc.kind == "login_required":
            credentials.mark_disabled(acc.uid, "login_required")
            log.warning("doubaowork: 账号 %s 登录失效，已标记失效", acc.uid[-4:])
        elif exc.kind == "rate_limited":
            credentials.mark_cooldown(acc.uid, 60.0, "rate_limited")
        else:
            st = self._pool.state(acc.uid)
            st.failures += 1
            st.last_error = str(exc)
            st.cooldown_until = time.time() + min(60.0, 5.0 * st.failures)

    def _pool_error(self, errors: list[str]) -> HTTPException:
        summary = credentials.pool_summary()
        if not summary.get("accounts"):
            return HTTPException(
                status_code=401,
                detail="doubaowork 未配置账号：请从本机豆包桌面端导入 Cookie"
                       "（python -m buddy_proxy.doubaowork.credentials --import-local-state）",
            )
        all_login = errors and all(":login_required" in e for e in errors)
        detail = "doubaowork 账号池无可用账号：" + ("; ".join(errors) if errors else "全部失效/冷却中")
        if all_login:
            detail = "doubaowork 所有账号登录态失效，请重新从豆包桌面端导入 Cookie：" + "; ".join(errors)
        return HTTPException(status_code=401 if all_login or not errors else 502, detail=detail)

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
        request_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"

        def _chunk(delta: dict[str, Any], finish_reason: str | None = None) -> dict[str, Any]:
            return {
                "id": request_id,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model_name,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
            }

        queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def _put(kind: str, payload: str) -> None:
            loop.call_soon_threadsafe(queue.put_nowait, (kind, payload))

        result_holder: dict[str, Any] = {}

        def _worker() -> None:
            errors: list[str] = []
            tried: set[str] = set()
            use_conv = conversation_id
            # 同 _collect：每个账号最多试一次，外加循环上限防呆
            for _ in range(max(1, len(credentials.list_accounts()) + 1)):
                acc = self._pick_sync_account(exclude=tried)
                if acc is None:
                    break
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
                    )
                    resp = client.open_completion(payload)
                    # 工具调用被 <tool_call> 标签切开在多个 delta 里：还没开始
                    # 向客户端吐正文前，先缓冲看这段文本会不会变成工具块，避免把
                    # "<tool_call>" 前缀泄给客户端。一旦开始吐正文就逐 delta 直通。
                    streaming_started = False
                    in_tool_block = False
                    for ev in client.iter_events(resp):
                        deltas.extend(getattr(ev, "deltas", []) or [])
                        if in_tool_block:
                            continue
                        if not streaming_started:
                            # 还没向客户端吐过正文：先看累积文本是否进入工具块
                            acc_text = "".join(t for _, t in deltas)
                            if "<tool_call>" in acc_text:
                                in_tool_block = True
                                continue
                            if not acc_text:
                                continue
                            streaming_started = True
                            # 逐 delta 发出（首段也逐条，不让多个 delta 攒成一大块）
                            for kind, delta in getattr(ev, "deltas", []) or []:
                                if kind == "reasoning":
                                    emitted_any = True
                                    _put("sse", f"data: {json.dumps(_chunk({'reasoning_content': delta}), ensure_ascii=False)}\n\n")
                                elif delta:
                                    emitted_any = True
                                    _put("sse", f"data: {json.dumps(_chunk({'role': 'assistant', 'content': delta}), ensure_ascii=False)}\n\n")
                            continue
                        # 已开始吐正文：逐 delta 直通（跳过工具块标签）
                        for kind, delta in getattr(ev, "deltas", []) or []:
                            if kind == "reasoning":
                                emitted_any = True
                                _put("sse", f"data: {json.dumps(_chunk({'reasoning_content': delta}), ensure_ascii=False)}\n\n")
                                continue
                            if "<tool_call>" in delta:
                                in_tool_block = True
                                break
                            if delta:
                                emitted_any = True
                                _put("sse", f"data: {json.dumps(_chunk({'role': 'assistant', 'content': delta}), ensure_ascii=False)}\n\n")
                    full_text = "".join(t for _, t in deltas)
                    visible, calls = protocol.extract_tool_calls(full_text)
                    result_holder["conversation_id"] = getattr(client, "conversation_id", "")
                    result_holder["tool_calls"] = calls
                    result_holder["text"] = visible
                    credentials.mark_ok(acc.uid)
                    self._last_ok_at = time.time()
                    self._last_error = ""
                    if result_holder.get("conversation_id"):
                        self._conversation_owner[result_holder["conversation_id"]] = acc.uid
                    result_holder["finish"] = "ok"
                    _put("done", "")
                    return
                except DoubaoWorkError as exc:
                    errors.append(f"{acc.uid[-4:]}:{exc.kind}")
                    self._handle_error(acc, exc)
                    use_conv = ""
                    if emitted_any or exc.kind in _NON_ACCOUNT_KINDS:
                        # 已向客户端吐过内容（不能拼接另一账号），或账号本身很好、
                        # 是模型/请求级错误（换号也没用）：如实收尾不重试。
                        result_holder["finish"] = "error"
                        result_holder["error"] = str(exc)
                        _put("done", "")
                        return
                    continue
                except Exception as exc:  # noqa: BLE001
                    log.error("doubaowork stream error: %s", exc)
                    result_holder["finish"] = "error"
                    result_holder["error"] = f"{type(exc).__name__}: {exc}"
                    _put("done", "")
                    return
            result_holder["finish"] = "error"
            result_holder["error"] = "; ".join(errors) or "no usable account"
            _put("done", "")

        fut = asyncio.ensure_future(asyncio.to_thread(_worker))
        try:
            while True:
                kind, payload = await queue.get()
                if kind == "done":
                    break
                yield payload
            await fut
        except asyncio.CancelledError:
            fut.cancel()
            raise

        if result_holder.get("finish") == "error":
            err = result_holder.get("error") or "unknown error"
            yield f"data: {json.dumps(_chunk({'content': f'[Error: {err}]'}), ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"
            return

        tool_calls = result_holder.get("tool_calls") or []
        finish_reason = "tool_calls" if tool_calls else "stop"
        final_delta: dict[str, Any] = {}
        if result_holder.get("conversation_id"):
            final_delta["conversation_id"] = result_holder["conversation_id"]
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
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
            yield f"data: {json.dumps(usage_chunk, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"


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
                if isinstance(chunk, dict):
                    for name, payload in converter.feed_chunk(chunk):
                        yield _emit(name, payload)
        for name, payload in converter.finish():
            yield _emit(name, payload)
    except Exception as exc:  # noqa: BLE001
        log.warning("doubaowork anthropic stream aborted: %s: %s", type(exc).__name__, exc)
        yield _emit("error", {"type": "error", "error": {"type": "api_error", "message": f"{type(exc).__name__}: {exc}"}})
        return
    yield "data: [DONE]\n\n"
