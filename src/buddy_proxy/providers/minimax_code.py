"""MiniMax Code provider —— ``minimax-code`` 渠道。

与 :mod:`buddy_proxy.providers.minimax`（官方 API key 直连 ``api.minimax.cn``）
是**两条不同的链路**，不要混：

- ``minimax``：MiniMax 开放平台签发的 API secret key，按 key 走开放平台计费。
- ``minimax-code``：走**官方 OAuth 设备码登录**（与官方 ``mmx-cli`` 同一个公开
  客户端、同一套 scope ``openid profile coding_plan``），token 打到授权服务器下发的
  ``resource_url`` 上。实测与 MiniMax Code 桌面端**是同一份订阅额度**
  （``/v1/coding_plan/remains`` 报的百分比一致）。

**合规边界**（刻意守住，用户明确要求）：本通道不读桌面端登录凭据、不伪装
``User-Agent: MiniMaxAgent`` 之类的客户端请求头、不碰积分付费开关。它就是官方
CLI 自己的登录方式，换来的 token 只用于官方自己的端点。

三个协议上游原生支持，全部直通（2026-12-13 实测）：

- openai    → ``POST {base}/v1/chat/completions``
- responses → ``POST {base}/v1/responses``
- anthropic → ``POST {base}/anthropic/v1/messages``

**认证头只有 ``Authorization: Bearer`` 能用**（实测）：OAuth token 不是 API
secret key，打 openai / responses 端点时带 ``x-api-key`` 会被回 401
``Please carry the API secret key in the 'Authorization' field``。额度端点同理。
这一点与 ``minimax`` 通道不同（那边是 key，两种头都收）。

模型目录复用 ``minimax`` 通道的实测表 :data:`minimax.DEFAULT_MODELS`：同一批
官方 id、同一套能力元数据，不另起一份免得两边漂移。
"""

from __future__ import annotations

import logging
from typing import Any, Sequence

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from ..core import net as core_net
from ..core.errors import describe_exception
from . import minimax_checkin
from . import minimax_code_oauth as oauth
from .base import BaseProvider
from .minimax import (
    DEFAULT_MODELS,
    MODEL_ALIASES,
    _PROTOCOL_PATHS,
    _SSE_HEADERS,
    _TIMEOUT,
    _pass_through_stream,
    parse_remains,
    upstream_error_response,
)

log = logging.getLogger(__name__)

#: 额度端点。OAuth 与 API key 走的是同一个端点，只是认证头不同。
_QUOTA_PATH = "/v1/coding_plan/remains"


def auth_headers(token: str, *, stream: bool = False,
                 protocol: str = "openai") -> dict[str, str]:
    """OAuth token 的认证头。

    **只用 Bearer**：OAuth token 不是 API secret key，带 ``x-api-key`` 打
    openai / responses 端点会被回 401（2026-12-13 实测）；anthropic 端点两种都
    收，但统一用 Bearer 免得在反代上踩坑。
    """
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
    }
    if protocol == "anthropic":
        headers["anthropic-version"] = "2023-06-01"
    return headers


class MiniMaxCodeProvider(BaseProvider):
    id = "minimax-code"
    name = "MiniMax Code（官方 OAuth）"

    #: 低于 CodeBuddy 的 100、也低于 ``minimax`` 的 50：裸名撞车时让位给已声明
    #: 该名字的通道。要显式走本通道写 ``minimax-code/MiniMax-M4``。
    route_priority = 40

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._models: list[dict[str, Any]] = [
            {"id": mid, "object": "model", "created": 0, "owned_by": self.id, **spec}
            for mid, spec in DEFAULT_MODELS.items()
        ]

    # ---- BaseProvider 接口 ----

    def models(self) -> Sequence[dict[str, Any]]:
        return list(self._models)

    def accepts_model(self, model: str, aliases: bool = True) -> bool:
        """认 ``MiniMax-M4`` 与 ``minimax-code/MiniMax-M4`` 两种写法。

        ``aliases=False`` 时只做 id 精确匹配：别名轮是兜底，不能抢走别的通道
        按 id 就能认领的模型（见 ``BaseProvider.accepts_model`` 的约定）。
        """
        want = (model or "").strip()
        if not want:
            return False
        bare = want.removeprefix(f"{self.id}/")
        if any(str(m.get("id") or "") == bare for m in self._models):
            return True
        if not aliases:
            return False
        return bare.lower() in MODEL_ALIASES

    def ensure_auth(self) -> None:
        """确保已登录（**不**在这里刷新 token：转发路径上会按需刷新）。

        只做「有没有凭据」的判断，好让启动期的告警与转发期的 401 文案都指向
        ``buddy login minimax-code``。
        """
        if not oauth.is_logged_in():
            raise HTTPException(status_code=401, detail={
                "error": {
                    "message": "minimax-code 未登录：运行 buddy login minimax-code "
                               "（官方设备码授权，浏览器里点一下即可）",
                    "type": "authentication_error",
                }
            })

    async def forward(
        self,
        body: dict[str, Any],
        protocol: str,
        original: dict[str, Any] | None = None,
    ) -> StreamingResponse | JSONResponse:
        """按客户端协议直通上游；三个协议上游都原生支持，不做本地转换。

        ``original`` 是 anthropic / responses 的权威形状——routes 传进来的
        ``body`` 一律是已转成 chat 的形态，拿它去打 ``/v1/responses`` 或
        ``/anthropic/v1/messages`` 会直接 400。openai 协议反过来：``body`` 才是
        要发的那份。
        """
        self.ensure_auth()
        try:
            token = oauth.access_token()
        except oauth.MiniMaxCodeAuthError as exc:
            raise HTTPException(status_code=401, detail={
                "error": {"message": str(exc), "type": "authentication_error"}}) from exc

        stream = bool(body.get("stream", False))
        upstream_model = MODEL_ALIASES.get(str(body.get("model") or ""), str(body.get("model") or ""))

        if protocol == "openai":
            upstream_body = {k: v for k, v in body.items() if not k.startswith("_")}
        else:
            source = original if isinstance(original, dict) and original else body
            upstream_body = {k: v for k, v in source.items() if not k.startswith("_")}
        upstream_body["model"] = upstream_model
        upstream_body["stream"] = stream

        url = f"{oauth.api_base()}{_PROTOCOL_PATHS.get(protocol, _PROTOCOL_PATHS['openai'])}"
        client = await self._get_client()
        try:
            request = client.build_request(
                "POST", url, json=upstream_body,
                headers=auth_headers(token, stream=stream, protocol=protocol),
            )
            resp = await client.send(request, stream=True)
        except httpx.TimeoutException as exc:
            log.warning("minimax-code upstream timeout: %s", describe_exception(exc))
            raise HTTPException(status_code=504, detail={
                "error": {"message": "minimax-code upstream timeout", "type": "timeout"}}) from exc
        except httpx.HTTPError as exc:
            log.warning("minimax-code upstream error: %s", describe_exception(exc))
            raise HTTPException(status_code=502, detail={
                "error": {"message": "minimax-code upstream error", "type": "bad_gateway"}}) from exc

        if resp.status_code >= 400:
            # 错误体先读完再关：aclose() 会丢弃未读 body，之后拿不到上游真实错误。
            await resp.aread()
            try:
                return upstream_error_response(resp)
            finally:
                await resp.aclose()

        if stream:
            return StreamingResponse(
                _pass_through_stream(client, resp),
                media_type="text/event-stream",
                headers=_SSE_HEADERS,
            )
        # send(stream=True) 之后 body 未读：非流式上游回一个普通 JSON，显式读完。
        await resp.aread()
        try:
            payload = resp.json()
        except Exception as exc:
            raise HTTPException(status_code=502, detail={
                "error": {"message": "minimax-code upstream returned non-JSON",
                          "type": "bad_gateway"}}) from exc
        finally:
            await resp.aclose()
        return JSONResponse(content=payload)

    # ---- 内部 ----

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = core_net.provider_async_client(self.id, timeout=_TIMEOUT)
        return self._client

    def health(self) -> dict[str, Any]:
        creds = oauth.load_credentials()
        return {
            "id": self.id,
            "name": self.name,
            "configured": creds is not None,
            "base_url": oauth.api_base(creds),
            "plan": str((creds or {}).get("notification_message") or ""),
            "models": [str(m.get("id")) for m in self._models],
        }

    # ---- 额度查询（/ui 管理页消费；同步，调用方经 asyncio.to_thread 包装） ----

    @property
    def supports_checkin(self) -> bool:
        return minimax_checkin.enabled()

    def checkin_status(self) -> dict[str, Any] | None:
        return minimax_checkin.status() if self.supports_checkin else None

    def checkin_claim(self) -> dict[str, Any]:
        return minimax_checkin.claim()

    def quota(self) -> dict[str, Any] | None:
        """查询 Coding Plan 剩余量。

        响应与 ``minimax`` 通道完全同构（实测），直接复用
        :func:`buddy_proxy.providers.minimax.parse_remains`：5 小时窗 + 周窗两条
        ``unit: "percent"`` 条目，``reset_ts`` 是周期重置、不填 ``expire_ts``。
        """
        try:
            token = oauth.access_token()
        except oauth.MiniMaxCodeAuthError as exc:
            raise RuntimeError(str(exc)) from exc
        payload = fetch_remains(oauth.api_base(), token)
        return parse_remains(payload)


def fetch_remains(base: str, token: str) -> dict[str, Any]:
    """同步拉额度（``GET {base}/v1/coding_plan/remains``）。

    独立函数是为了可被测试用 transport 替换——``quota()`` 是 BenefitsManager
    经 ``asyncio.to_thread`` 调用的同步方法，签名里塞不进 mock client。
    """
    with core_net.provider_client("minimax-code", timeout=15.0) as client:
        resp = client.get(f"{base}{_QUOTA_PATH}", headers=auth_headers(token))
    if resp.status_code != 200:
        hint = "401 表示 token 失效，请重新登录：buddy login minimax-code" \
            if resp.status_code == 401 else ""
        raise RuntimeError(
            f"coding_plan/remains HTTP {resp.status_code}: {resp.text[:200]} {hint}".strip())
    payload = resp.json()
    if not isinstance(payload, dict):
        raise RuntimeError("coding_plan/remains 响应不是 JSON 对象")
    return payload
