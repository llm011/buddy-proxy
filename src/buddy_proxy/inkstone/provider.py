"""书生·端砚（inkstone）通道：把端砚的私有推理协议适配成 OpenAI chat。

## 为什么这个通道比 Loomy 复杂

Loomy 上游就是 OpenAI 兼容网关，请求体直通、SSE 直通。端砚**没有** OpenAI 兼容
端点（``/v1/chat/completions`` 实测全是 405/404），它的协议是端砚自己的两段式：

::

    POST {base}/chat/new                       建会话 -> data.id
    POST {base}/chat/{id}/local-turns          注册 turn（每次推理一个）
    POST {base}/local-agent/messages           发推理（**只支持 SSE**）

所以本模块要做完整的**双向转换**：

- 请求：OpenAI chat body → 端砚 ``messages`` / ``system`` / ``tools``
- 响应：端砚 SSE 事件 → OpenAI ``chat.completion.chunk``

转成 OpenAI 形状之后，``anthropic`` / ``responses`` 协议复用项目现有的转换器
（``AnthropicStreamConverter`` 等），不用为每种协议各写一套。

## 端砚协议实测细节（2026-11-29，0.2.13）

推理请求体是**严格 schema**，少一个字段就 422，且错误信息只报**第一个**缺的
字段——所以下面这份字段表是逐轮试出来的，不是抄文档：

::

    {"protocol_version":"2.0",       # 必填，字面量 "2.0"
     "chat_id":2754185,              # 必填，/chat/new 返回的 id
     "turn_id":"<uuid4>",            # 必填，**小写规范 UUID**
     "request_id":"<uuid4>",         # 必填
     "inference_kind":"turn",        # 必填，turn | detached
     "model":"书生-S2.1-Flash",      # 必填，目录里的 id 或 canonical_id
     "thinking":{"enabled":false},   # 必填，**对象**（不是 bool）
     "system":["你是一个助手"],       # 必填，**字符串数组**（不是 content 块）
     "tools":[],                     # 必填，空数组也要给
     "tool_choice":{"type":"auto"},  # 必填，**对象**
     "metadata":{"locale":"zh",      # 必填；只能 zh 或 en（不是 zh-CN！）
                 "client_version":"0.2.13"},  # 必填
     "messages":[{"role":"user",
                  "content":[{"type":"text","text":"hi"}]}]}

几个反直觉的点，都是实测撞出来的：

1. ``thinking`` 是对象 ``{"enabled":bool}``，给 ``false`` 报
   ``thinking must be an object``；给 ``{"type":"disabled"}`` 报缺 ``enabled``。
2. ``system`` 是**字符串数组**。给 content 块数组（``[{"type":"text",...}]``）
   报 ``invalid JSON request``——注意这个错和「字段缺失」不同，是**形状错了**，
   排查时容易被误导成「我的 JSON 拼坏了」。
3. ``metadata.locale`` 只能是 ``zh`` / ``en``。给 ``zh-CN`` 报
   ``must be zh or en``。
4. ``tool_choice`` 是对象 ``{"type":"auto"}``，不是字符串 ``"auto"``。
5. ``messages[].content`` 必须是**块数组**，字符串不行。
6. ``tool_result`` 块的 ``content`` 是**字符串**（不是块数组），且
   ``is_error`` 必填——给块数组会回 ``invalid JSON request``。

## 只支持流式

``Accept`` 必须是 ``text/event-stream``，给 ``application/json`` 回 406
``Accept header must be exactly text/event-stream``。所以**非流式请求也在内部
走流式**，把帧聚合成一个完整 chat.completion 再返回——这是本模块
:func:`aggregate_stream` 存在的原因。

## SSE 事件（实测）

::

    {"type":"message_start","response_id":"resp_...","model":"..."}
    {"type":"thinking_delta","text":"..."}          # 思考链，可能没有
    {"type":"content_delta","text":"..."}           # 正文
    {"type":"tool_use_start","id":"call_...","name":"get_weather"}
    {"type":"tool_input_delta","id":"call_...","partial_json":"{\"city\":"}
    {"type":"tool_use_end","id":"call_..."}
    {"type":"usage","usage":{"input_tokens":161,"output_tokens":50}}
    {"type":"message_end","stop_reason":"end_turn"|"tool_use"}

``stop_reason`` 只有 ``end_turn`` / ``tool_use`` / ``max_tokens`` 等，映射到
OpenAI 的 ``finish_reason`` 见 :func:`_map_finish_reason`。

## 会话复用

``chat_id`` 可以复用（实测同一 chat 连发 3 个 turn 都正常），但**每次推理都要
新注册一个 turn**。这里按「一个 chat 最多复用 N 次」做池化，避免每个请求都
``/chat/new`` 一次把用户会话列表刷满——端砚的会话列表是用户可见的。

## 额度

额度不在 ``/api/orbit/v1`` 下，而在 ``/api/tokenplan/v1``：按 orbit 前缀拼会
404（nginx 层就没这路由）。结构见 ``quota.py``。
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any, AsyncIterator, Sequence

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from buddy_proxy.core.send_trace import note_send
from ..core import load_balance as lb_mod
from ..core.account_store import quota_epoch_from
from ..core.errors import describe_exception
from ..core.metrics import ACCOUNT_META
from ..providers.base import BaseProvider
from ..protocols.anthropic_adapter import (
    AnthropicStreamConverter,
    chat_completion_to_anthropic_message,
)
from . import catalog as catalog_mod
from . import credentials as creds
from .convert import (  # noqa: F401  普通导入：测试按旧路径 import
    _FINISH_REASONS,
    _adapt_tool_schema,
    _convert_messages,
    _convert_system,
    _convert_tool_choice,
    _convert_tools,
    _map_finish_reason,
    _new_uuid,
    _strip_prefix,
    _text_of,
    aggregate_stream,
    build_inference_body,
    sse_data_lines,
    translate_event,
)
from . import quota as quota_mod
from .catalog import CatalogCache, InkstoneModel
from .credentials import AuthError, InkstoneSession

log = logging.getLogger(__name__)


def _lb_state():
    from ..core import state
    return getattr(state, "proxy_state", None)


#: 上游超时（秒）。推理是流式的，首帧可能慢（思考模型尤其），给足。
_TIMEOUT = httpx.Timeout(connect=15.0, read=300.0, write=60.0, pool=15.0)

#: 管理端点（建会话 / 注册 turn）的超时。
_ADMIN_TIMEOUT = httpx.Timeout(30.0)

#: 单个 chat 最多复用几次。端砚会话列表用户可见，别刷太满。
_MAX_TURNS_PER_CHAT = 4

#: 每个 chat 复用计数（chat_id -> 已用次数）。
_MAX_CHATS_CACHED = 64


class InkstoneProvider(BaseProvider):
    """书生·端砚通道。"""

    id = "inkstone"
    name = "书生·端砚 (Intern AI)"

    #: 端砚**没有每日点击签到**：免费额度是**月度平台发放**（每月自动到账）。
    #: 但「这个月的免费包到了没」仍然是用户关心的，所以按签到的形状上报——
    #: 一个月的周期用一次打卡语义表达，比什么都不显示有用。
    supports_checkin = True

    def __init__(self) -> None:
        self._catalog = CatalogCache()
        self._session: InkstoneSession | None = None
        #: buddy 已导入账号的按顺位清单；主账号是列表第一项。
        self._accounts: list[creds.AccountSession] = []
        self._base_url = ""
        self._billing_url = ""
        self._last_catalog_error = ""
        # chat_id 由账号持有，不能跨账号复用。
        self._chat_uses: dict[tuple[str, int], int] = {}
        self._account_cooldowns: dict[str, float] = {}

    # ------------------------------------------------------------------
    # 认证 / 目录
    # ------------------------------------------------------------------

    def ensure_auth(self) -> None:
        """校验登录态并预热模型目录；失败抛 401（带可操作提示）。"""
        # 先枚举全部账号（多账号额度卡要用），一个有登录态的都没有才报 401
        accounts = creds.load_sessions()
        if not accounts:
            # 枚举为空时再用单账号加载**抛一次**：这样错误信息是具体的
            # （「未找到登录态」/「已过期」/「解密失败」），而不是笼统的「不可用」
            try:
                creds.load_session()
            except AuthError as exc:
                raise HTTPException(status_code=401, detail=str(exc)) from exc
            raise HTTPException(status_code=401, detail="端砚没有可用登录态")
        session = accounts[0].session
        self._accounts = accounts

        self._session = session
        self._base_url = creds.resolve_base_url()
        self._billing_url = creds.resolve_billing_base_url()

        try:
            models = self._fetch_catalog()
            self._catalog.store(models)
            self._last_catalog_error = ""
        except AuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - 启动期目录失败不该阻断
            self._last_catalog_error = describe_exception(exc)
            log.warning("端砚模型目录预热失败（不影响启动）：%s", self._last_catalog_error)

    def reload_accounts(self) -> None:
        """账号导入、删除或换序后刷新内存清单，保留模型目录缓存。"""
        self._accounts = creds.load_sessions()
        self._session = self._accounts[0].session if self._accounts else None
        self._chat_uses.clear()
        self._account_cooldowns.clear()

    def _quota_account_ids(self) -> dict[str, str]:
        return {str(a.index + 1): a.id for a in self._accounts}

    def quota_epoch(self) -> str:
        return quota_epoch_from(creds.load_sessions)

    def _require_session(self) -> InkstoneSession:
        """取主账号登录态；缓存为空时重读（用户可能刚在客户端里重登）。"""
        if self._session is None:
            accounts = self._accounts or creds.load_sessions()
            if not accounts:
                try:
                    creds.load_session()
                except AuthError as exc:
                    raise HTTPException(status_code=401, detail=str(exc)) from exc
                raise HTTPException(status_code=401, detail="端砚没有可用登录态，请从客户端导入")
            self._accounts = accounts
            self._session = accounts[0].session
        if not self._base_url:
            self._base_url = creds.resolve_base_url()
        if not self._billing_url:
            self._billing_url = creds.resolve_billing_base_url()
        return self._session

    def _refresh_session(self) -> InkstoneSession:
        """丢掉缓存的登录态重读一次（401 后重试用）。"""
        self._session = None
        self._catalog.invalidate()
        self._chat_uses.clear()
        return self._require_session()

    def _headers(self, session: InkstoneSession | None = None, *,
                 accept: str = "application/json") -> dict[str, str]:
        """鉴权头必须属于本次选中的账号，不能默默回退到主账号。"""
        session = session or self._require_session()
        headers = {
            "Accept": accept,
            "Authorization": f"Bearer {session.token}",
        }
        if session.sso_uid:
            headers["id"] = session.sso_uid
        if accept == "application/json":
            headers["Content-Type"] = "application/json"
        return headers

    def _fetch_catalog(self) -> list[InkstoneModel]:
        url = f"{self._base_url.rstrip('/')}/local-agent/models"
        with httpx.Client(timeout=_ADMIN_TIMEOUT) as client:
            resp = client.get(
                url,
                params={"supports_output_resource_limits": "true"},
                headers=self._headers(),
            )
        _raise_for_envelope(resp, "/local-agent/models")
        models = catalog_mod.parse_catalog(resp.json())
        if not models:
            raise RuntimeError("端砚 /local-agent/models 未返回任何模型")
        return models

    def _ensure_catalog(self) -> list[InkstoneModel]:
        """按需刷新目录。失败时**回落到旧缓存**（有的话）。"""
        if self._catalog.is_fresh():
            return self._catalog.models
        try:
            models = self._fetch_catalog()
            self._catalog.store(models)
            self._last_catalog_error = ""
            return models
        except AuthError:
            raise
        except Exception as exc:  # noqa: BLE001 - 刷新失败用旧缓存
            self._last_catalog_error = describe_exception(exc)
            log.warning("端砚模型目录刷新失败，沿用缓存：%s", self._last_catalog_error)
            cached = self._catalog.models
            if cached:
                return cached
            raise

    def models(self) -> Sequence[dict[str, Any]]:
        """``/v1/models`` 的元素列表。

        目录拉不到时返回**空列表**而不是抛错：这是纯读接口，让它在网关抖动时
        整体 500 会把所有通道的模型列表一起拖垮。
        """
        try:
            models = self._ensure_catalog()
        except Exception as exc:  # noqa: BLE001
            log.warning("端砚模型列表不可用：%s", describe_exception(exc))
            return []
        return [m.to_openai_model(self.id) for m in models]

    def accepts_model(self, model: str, aliases: bool = True) -> bool:
        """只认目录内的 id（含 ``inkstone/`` 前缀、canonical_id、显示名）。

        ``canonical_id`` 当别名：``sage-s2.1-flash`` 与 ``书生-S2.1-Flash`` 是
        同一个模型的两个名字，用户两种写法都该能用。
        """
        want = (model or "").strip()
        if not want:
            return False
        bare = _strip_prefix(want, self.id)

        try:
            catalog = self._ensure_catalog()
        except Exception:  # noqa: BLE001 - 目录不可用时退化成前缀判断
            return False

        for m in catalog:
            if bare == m.id:
                return True
            if aliases and bare in (m.canonical_id, m.display_name):
                return True
        return False

    def health(self) -> dict[str, Any]:
        session = self._session
        return {
            "id": self.id,
            "name": self.name,
            "base_url": self._base_url or creds.resolve_base_url(),
            "account": session.display if session else "",
            "accounts": [
                {"id": acct.account_key, "index": acct.index + 1,
                 "name": acct.session.display}
                for acct in self._accounts
            ],
            "models": len(self._catalog.models),
            "catalog_error": self._last_catalog_error,
        }

    def has_model_capacity(self, model: str) -> bool:
        if not self._accounts:
            return True
        return bool(self._available_accounts())

    # ------------------------------------------------------------------
    # 额度
    # ------------------------------------------------------------------

    def quota(self) -> dict[str, Any] | None:
        """套餐额度 → 管理页额度卡（**多账号**）。

        端砚的额度是 **Token Plan**（5 小时窗 + 7 天窗双窗口），不是积分余额。

        ### 多账号怎么表达

        标签固定为 ``Inkstone #N · 账号名 · TokenPlan 积分``，专属面板按编号
        分组；单账号也保留编号，保证账号操作与负载均衡权重有稳定坐标。

        ### 单个账号失败不能拖垮整张卡

        某个账号 token 过期/网络失败时，只跳过它并在 ``note`` 里说明；其余账号
        照常显示。全失败才返回 ``None``（前端显示「查询失败」）。
        """
        self._require_session()
        accounts = self._accounts or [None]

        items: list[dict[str, Any]] = []
        failed: list[tuple[int, str]] = []
        for acct in accounts:
            session = acct.session if acct is not None else self._session
            if session is None:
                continue
            name = session.display or "账号"
            try:
                balance = quota_mod.fetch_balance(
                    self._billing_url, session.token, session.sso_uid
                )
            except Exception as exc:  # noqa: BLE001 - 逐账号隔离
                log.warning(
                    "端砚额度查询失败（%s）：%s", name, describe_exception(exc)
                )
                failed.append((acct.index if acct is not None else 0, name))
                continue
            quota = quota_mod.to_quota_items(balance)
            for item in quota.get("items") or []:
                item = dict(item)
                index = acct.index if acct is not None else 0
                item["label"] = f"Inkstone #{index + 1} · {name} · {item['label']}"
                items.append(item)

        if not items and not failed:
            return None

        for index, name in failed:
            items.append(
                {
                    "label": f"Inkstone #{index + 1} · {name} · 额度查询",
                    "remaining": "额度查询失败（token 可能已过期，请到端砚客户端确认登录态）",
                    "query_failed": True,
                    "unit": "credit",
                }
            )
        return {"items": items, "level": None}

    def checkin_status(self) -> dict[str, Any] | None:
        """月度免费额度发放状态 → 签到卡。

        ### 为什么这里叫「签到」但其实是月度发放

        端砚没有每日点击领取（见 ``quota.FreeGrant``）。用户能看到的最接近
        「签到」的东西是**每月免费包的到账**：``pkg_free_monthly_base``，
        实测每月 1 号自动进 10000 积分。

        用 ``done_today`` 表达「本月已到账」，前端就落进「已签到」，再把具体
        月份和积分写进 ``message``——比显示「无活动」清楚得多。

        注意用 **GET** ``/users/free-grant-status`` 查，不是 POST
        ``/users/free-grant``：后者是真正的领取动作，每 30 秒轮询一次状态时
        不该触发它。
        """
        try:
            session = self._require_session()
            grant = quota_mod.fetch_free_grant_status(
                self._billing_url, session.token, session.sso_uid
            )
        except AuthError:
            raise
        except Exception as exc:  # noqa: BLE001 - 查询失败不该影响其它通道
            log.warning("端砚免费额度状态查询失败：%s", describe_exception(exc))
            return None

        claimable = (not grant.has_received) and grant.next_action not in ("none", "")
        if grant.has_received:
            when = grant.received_at or "本月"
            message = f"本月免费额度已发放（{when} · {grant.package_id or '月度包'}），下月自动到账"
        elif claimable:
            message = "本月免费额度可领取"
        else:
            message = "本月免费额度尚未发放（每月自动到账，无需手动操作）"

        return {
            "checked_in": grant.has_received,
            "done_today": grant.has_received,
            "claimable": claimable,
            # 月度发放没有「今天还没攒够」这种中间态
            "progress_only": False,
            "inactive": False,
            "streak_days": 0,
            "message": message,
            "package_id": grant.package_id,
            "received_at": grant.received_at,
            "period": "monthly",
        }

    def checkin_claim(self) -> dict[str, Any] | None:
        """领取本月免费额度（上游对已领过的重复调用是幂等的，不会重复发放）。"""
        try:
            session = self._require_session()
            grant = quota_mod.claim_free_grant(
                self._billing_url, session.token, session.sso_uid
            )
        except AuthError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("端砚免费额度领取失败：%s", describe_exception(exc))
            return None

        if not grant.has_received:
            return {"ok": False, "message": "领取未成功，请稍后重试或到端砚客户端查看"}
        # 领完顺手让额度卡重查（缓存里还是旧余额就白显示了）
        return {
            "ok": True,
            "message": f"本月免费额度已到账（{grant.received_at or '刚刚'}）",
        }

    # ------------------------------------------------------------------
    # 转发
    # ------------------------------------------------------------------

    async def forward(
        self,
        body: dict[str, Any],
        protocol: str,
        original: dict[str, Any] | None = None,
    ) -> StreamingResponse | JSONResponse:
        """转发 chat 请求（端砚私有协议 ↔ OpenAI）。

        端砚**只支持流式**，所以：

        - ``stream=True``：边转边发，SSE 直通
        - ``stream=False``：内部走流式、聚合后返回一个完整 ``chat.completion``
        """
        self._require_session()
        model = _strip_prefix(str(body.get("model") or ""), self.id)
        if not model:
            raise HTTPException(status_code=400, detail="缺少 model 字段")
        model = self._resolve_model_name(model)
        accounts = lb_mod.reorder(
            _lb_state(), self.id, self._available_accounts(), model=model)
        if not accounts:
            raise HTTPException(status_code=429, detail="端砚所有账号暂时不可用，请稍后重试")

        last_exc: HTTPException | None = None
        for acct in accounts:
            try:
                response = await self._forward_with_account(
                    acct, body, protocol, model)
            except HTTPException as exc:
                if exc.status_code not in {401, 402, 403, 408, 409, 429, 500, 502, 503, 504}:
                    raise
                last_exc = exc
                ttl = 300.0 if exc.status_code in {401, 402, 403} else 60.0
                self._account_cooldowns[acct.account_key] = time.monotonic() + ttl
                log.warning("端砚账号 %s 请求失败（HTTP %s），尝试下一账号：%s",
                            acct.session.display, exc.status_code, exc.detail)
                continue
            self._account_cooldowns.pop(acct.account_key, None)
            meta = ACCOUNT_META.get()
            meta["account"] = acct.account_key
            meta["account_name"] = acct.session.display
            return response
        raise last_exc or HTTPException(status_code=502, detail="端砚没有可用账号")

    def _available_accounts(self) -> list[creds.AccountSession]:
        now = time.monotonic()
        for key, until in list(self._account_cooldowns.items()):
            if until <= now:
                self._account_cooldowns.pop(key, None)
        return [a for a in self._accounts
                if self._account_cooldowns.get(a.account_key, 0.0) <= now]

    async def _forward_with_account(
        self, acct: creds.AccountSession, body: dict[str, Any],
        protocol: str, model: str,
    ) -> StreamingResponse | JSONResponse:
        session = acct.session
        thinking = _wants_thinking(body)
        stream = bool(body.get("stream"))
        chat_id = await self._acquire_chat(acct)
        turn_id = _new_uuid()
        await self._register_turn(session, chat_id, turn_id, model, thinking, body)
        upstream_body = build_inference_body(
            body, model=model, chat_id=chat_id, turn_id=turn_id, thinking=thinking)
        if stream:
            return await self._forward_stream(upstream_body, model, protocol, session)
        return await self._forward_aggregated(
            upstream_body, model, protocol, session, original=body)

    def _resolve_model_name(self, model: str) -> str:
        """把 canonical_id / 显示名归一成目录里的 ``id``。

        找不到就原样返回，让上游自己报错——比在这里拦下来给一个「不知道」的
        错误更有用。
        """
        try:
            for m in self._ensure_catalog():
                if model in (m.id, m.canonical_id, m.display_name):
                    return m.id
        except Exception:  # noqa: BLE001
            return model
        return model

    async def _acquire_chat(self, acct: creds.AccountSession) -> int:
        """取当前账号可复用的 chat_id，绝不跨账号共享会话。"""
        for key, used in list(self._chat_uses.items()):
            account_id, chat_id = key
            if account_id == acct.account_key and used < _MAX_TURNS_PER_CHAT:
                self._chat_uses[key] = used + 1
                return chat_id
        chat_id = await self._create_chat(acct.session)
        # 简单上限：超过就清掉最旧的（dict 保序）
        while len(self._chat_uses) >= _MAX_CHATS_CACHED:
            self._chat_uses.pop(next(iter(self._chat_uses)))
        self._chat_uses[(acct.account_key, chat_id)] = 1
        return chat_id

    async def _create_chat(self, session: InkstoneSession) -> int:
        """``POST /chat/new`` 建会话。"""
        url = f"{self._base_url.rstrip('/')}/chat/new"
        payload = {"scenario": 2, "type": 0, "provider": 0, "agent": "local_agent"}
        async with httpx.AsyncClient(timeout=_ADMIN_TIMEOUT) as client:
            resp = await client.post(url, json=payload, headers=self._headers(session))
        _raise_for_envelope(resp, "/chat/new")
        data = (resp.json() or {}).get("data")
        if not isinstance(data, dict):
            raise HTTPException(status_code=502, detail="端砚 /chat/new 响应缺少 data")
        try:
            chat_id = int(data.get("id"))
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=502, detail="端砚 /chat/new 返回了无效的会话 id"
            ) from exc
        if chat_id <= 0:
            raise HTTPException(status_code=502, detail="端砚 /chat/new 返回了无效的会话 id")
        return chat_id

    async def _register_turn(
        self,
        session: InkstoneSession,
        chat_id: int,
        turn_id: str,
        model: str,
        thinking: bool,
        body: dict[str, Any],
    ) -> None:
        """``POST /chat/{id}/local-turns`` 注册 turn。

        每次推理都要注册一个——不注册直接打 ``/local-agent/messages`` 会回
        ``404002 turn not found``。
        """
        url = f"{self._base_url.rstrip('/')}/chat/{chat_id}/local-turns"
        # user_prompt 是必填的「这一轮用户说了什么」，取最后一条 user 消息
        prompt = _last_user_text(body.get("messages"))
        payload = {
            "protocol_version": creds.PROTOCOL_VERSION,
            "turn_id": turn_id,
            "execution_mode": "instant",
            "model": model,
            "thinking_enabled": bool(thinking),
            "user_prompt": prompt or " ",
        }
        async with httpx.AsyncClient(timeout=_ADMIN_TIMEOUT) as client:
            resp = await client.post(url, json=payload, headers=self._headers(session))
        _raise_for_envelope(resp, "/chat/{id}/local-turns")

    async def _forward_stream(
        self,
        upstream_body: dict[str, Any],
        model: str,
        protocol: str,
        session: InkstoneSession,
    ) -> StreamingResponse:
        """流式：端砚 SSE → OpenAI chunk SSE（或 Anthropic 事件流）。"""
        response = await self._open_inference(upstream_body, session)

        if protocol == "anthropic":
            converter = AnthropicStreamConverter(model)

            async def anthropic_events() -> AsyncIterator[str]:
                state: dict[str, Any] = {"model": model, "created": int(time.time())}
                try:
                    async for event in _iter_events(response):
                        for chunk in translate_event(event, state):
                            for name, payload in converter.feed_chunk(chunk):
                                yield f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    for name, payload in converter.finish():
                        yield f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                finally:
                    await _close(response)

            return StreamingResponse(
                anthropic_events(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        async def openai_events() -> AsyncIterator[str]:
            state: dict[str, Any] = {"model": model, "created": int(time.time())}
            try:
                async for event in _iter_events(response):
                    for chunk in translate_event(event, state):
                        yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                    if state.get("finished"):
                        break
                yield "data: [DONE]\n\n"
            finally:
                await _close(response)

        return StreamingResponse(
            openai_events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def _forward_aggregated(
        self,
        upstream_body: dict[str, Any],
        model: str,
        protocol: str,
        session: InkstoneSession,
        original: dict[str, Any] | None = None,
    ) -> JSONResponse:
        """非流式：内部走流式、聚合后返回完整响应。

        端砚给 ``Accept: application/json`` 会回 406，所以没有真正的非流式路径。
        """
        response = await self._open_inference(upstream_body, session)
        state: dict[str, Any] = {"model": model, "created": int(time.time())}
        chunks: list[dict[str, Any]] = []
        try:
            async for event in _iter_events(response):
                chunks.extend(translate_event(event, state))
                if state.get("finished"):
                    break
        finally:
            await _close(response)

        payload = aggregate_stream(chunks, model)
        if protocol == "anthropic":
            # ``original`` 只用来回填响应的 ``model`` 字段：给**客户端原始请求**
            # 才回得出它自己写的名字（可能是 ``inkstone/书生-S2.1-Flash``），
            # 给端砚请求体就只能回剥掉前缀的内部名。
            return JSONResponse(
                chat_completion_to_anthropic_message(payload, original or upstream_body)
            )
        return JSONResponse(payload)

    async def _open_inference(
        self, upstream_body: dict[str, Any], session: InkstoneSession
    ) -> httpx.Response:
        """发推理请求（流式），返回未消费的 response。

        ``Accept`` 必须是 ``text/event-stream``（给 json 回 406），见模块说明。
        """
        url = f"{self._base_url.rstrip('/')}/local-agent/messages"
        headers = self._headers(session, accept="text/event-stream")
        headers["Content-Type"] = "application/json"

        client = httpx.AsyncClient(timeout=_TIMEOUT)
        try:
            request = client.build_request("POST", url, headers=headers, json=upstream_body)
            note_send()
            response = await client.send(request, stream=True)
        except httpx.HTTPError as exc:
            await client.aclose()
            raise HTTPException(
                status_code=502, detail=f"端砚上游连接失败：{describe_exception(exc)}"
            ) from exc

        # 401 由外层换到下一个账号；不能在这里重读主账号并重放其它账号的会话。
        if response.status_code >= 400:
            detail = await _read_error(response)
            await _close(response)
            await client.aclose()
            raise HTTPException(status_code=response.status_code, detail=detail)

        # 把 client 挂在 response 上，流结束后由 _close 一起关
        response._inkstone_client = client  # type: ignore[attr-defined]
        return response


# ----------------------------------------------------------------------
# 辅助函数
# ----------------------------------------------------------------------


def _wants_thinking(body: dict[str, Any]) -> bool:
    """请求是否要开思考链。

    客户端可能用 ``reasoning_effort`` / ``thinking`` / ``enable_thinking`` 表达，
    端砚只有一个布尔开关。任一显式开启就开。
    """
    effort = body.get("reasoning_effort")
    if isinstance(effort, str) and effort.strip() and effort.strip() != "none":
        return True
    thinking = body.get("thinking")
    if isinstance(thinking, dict):
        return bool(thinking.get("enabled"))
    if isinstance(thinking, bool):
        return thinking
    if body.get("enable_thinking") is True:
        return True
    return False


def _last_user_text(messages: Any) -> str:
    """最后一条 user 消息的纯文本（``local-turns`` 的 ``user_prompt``）。"""
    if not isinstance(messages, list):
        return ""
    for msg in reversed(messages):
        if isinstance(msg, dict) and str(msg.get("role") or "") == "user":
            return _text_of(msg.get("content")).strip()
    return ""


async def _iter_events(response: httpx.Response) -> AsyncIterator[dict[str, Any]]:
    """把端砚 SSE 流拆成一个个事件 dict。

    上游是 ``data: {json}`` 一行一帧，没有 event 名。用 ``aiter_lines`` 逐行读
    ——``aiter_bytes`` 自己切帧会在多字节中文被拆开时炸掉。
    """
    async for line in response.aiter_lines():
        line = line.strip()
        if not line or not line.startswith("data:"):
            continue
        payload = line[len("data:"):].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            event = json.loads(payload)
        except (ValueError, json.JSONDecodeError):
            continue
        if isinstance(event, dict):
            yield event


async def _read_error(response: httpx.Response) -> str:
    """读上游错误正文，拼成给人看的 detail。"""
    try:
        raw = await response.aread()
    except Exception:  # noqa: BLE001
        return f"端砚上游返回 {response.status_code}"
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return f"端砚上游返回 {response.status_code}"
    try:
        payload = json.loads(text)
    except (ValueError, json.JSONDecodeError):
        return text[:500]
    if isinstance(payload, dict):
        msg = payload.get("msg") or payload.get("message")
        code = payload.get("code")
        if msg:
            return f"端砚上游错误 {code}：{msg}" if code is not None else str(msg)
    return text[:500]


async def _close(response: httpx.Response) -> None:
    """关掉流式响应和它背后的 client。"""
    client = getattr(response, "_inkstone_client", None)
    try:
        await response.aclose()
    except Exception:  # noqa: BLE001
        pass
    if client is not None:
        try:
            await client.aclose()
        except Exception:  # noqa: BLE001
            pass


def _raise_for_envelope(resp: httpx.Response, action: str) -> None:
    """校验网关 envelope（``code != 0`` 也算失败，HTTP 200 也可能是错）。"""
    if resp.status_code == 401:
        raise HTTPException(
            status_code=401,
            detail="端砚登录态失效。请运行 buddy login inkstone 或点账号卡「登录」，再重启 buddy。",
        )
    if resp.status_code >= 400:
        raise HTTPException(
            status_code=resp.status_code,
            detail=f"端砚 {action} 返回 {resp.status_code}：{resp.text[:300]}",
        )
    try:
        payload = resp.json()
    except (ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"端砚 {action} 响应不是 JSON：{exc}") from exc
    if isinstance(payload, dict):
        code = payload.get("code")
        if code not in (None, creds.OK_CODE, "0"):
            msg = payload.get("msg") or payload.get("message") or ""
            raise HTTPException(
                status_code=502,
                detail=f"端砚 {action} 失败（code={code}）：{msg}",
            )
