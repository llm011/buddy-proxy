"""MiniMax 官方 API provider —— ``minimax`` 渠道。

上游是 MiniMax 开放平台（``https://api.minimax.cn``）。与 zcode/glm 这类「把某个
CLI 的登录态或第三方套餐接进来」的通道不同，本通道是**官方直连**：凭据就是平台
签发的 API key，模型目录与额度都能从官方端点查到。

三个协议**上游原生支持**，所以全部直通、零转换（2026-12-13 实测）：

- openai    → ``POST {base}/v1/chat/completions``
- responses → ``POST {base}/v1/responses``
- anthropic → ``POST {base}/anthropic/v1/messages``（注意 anthropic 挂在
  ``/anthropic`` 前缀下，不是 ``/v1/messages``；该端点**同时认** ``Bearer``
  与 ``x-api-key``，实测两种都 200）

直通的好处是客户端拿到的是上游原生的 SSE 事件序列/JSON 形状，不需要本地转换器
来回折——ark 那种「responses 优先、自动降级 chat、再翻译回 anthropic」的复杂度
在这里完全不需要。

凭据（两处，env 优先）：

1. 环境变量 ``MINIMAX_API_KEY``
2. 本项目 key 文件 ``~/.buddy-proxy/minimax_api_key``（首行裸 key 或
   ``name=value``，0600）

基址可用 ``MINIMAX_BASE_URL`` 整体覆盖（走自建反代/网关时用）。

**模型名不与本地静态表抢名分**：官方 id 是 ``MiniMax-M4`` 这种**带大写**的显示
名，而 CodeBuddy 静态表里的同一模型写作小写 ``minimax-m4``（``_is_codebuddy_model``
只按原样比对、不小写化，所以两者本来就不撞车）。本通道仍声明
``route_priority = 50``（低于 CodeBuddy 的 100）作为保险——万一哪天有人把静态表
的 id 改成官方写法，裸名也仍归原本声明它的那家，不会因为加个 ``--minimax`` 就把
既有流量静默改道到**计费的官方 API**。要显式走官方就写 ``minimax/MiniMax-M4``，
与 ark/deepseek 通道同一套约定。

额度口径与 Credits 体系不同：官方 Coding Plan 按**滚动窗口**限流（5 小时窗 +
周窗），且 ``/v1/coding_plan/remains`` 只报**剩余百分比**——``*_count`` 系列字段
恒为 0，没有绝对分母。所以 :meth:`MiniMaxProvider.quota` 只能按百分比渲染，
``estimate_credit`` 对本通道返回 None（请求日志的 Credit 列显示 ``—``）。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, AsyncIterator, Sequence

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from buddy_proxy.core.send_trace import note_send
from ..core import net as core_net
from ..core.errors import describe_exception
from ..core.paths import state_file
from .base import BaseProvider
from .zcode import _load_secret_file_impl

log = logging.getLogger(__name__)

#: 官方基址。``MINIMAX_BASE_URL`` 可整体覆盖（自建反代/网关）。
DEFAULT_BASE_URL = "https://api.minimax.cn"

#: 兜底模型表（``GET {base}/v1/models`` 拉不到时用它）。
#:
#: **只放 2026-12-13 实测真能调通的 id**：上游 ``/v1/models`` 目录里仍列着
#: ``MiniMax-M2`` / ``MiniMax-M2.1`` / 各自 highspeed 变体，但它们打 chat 端点是
#: **404 ``The model "…" is no longer available. (2069)``**。目录里留着它们，用户
#: 选中一个必然失败——所以兜底表按实测可用来定，不照抄上游目录。
#:
#: 能力字段**必须**写全（不能只留 id）：``refresh_models()`` 只在用户点「↻ 重新
#: 拉取」或 ``context_guard`` 按需触发时才跑，而 ``/v1/models`` 的图片能力判断
#: 直接读 ``images`` / ``input_modalities``。漏写会让首次刷新前把能读图的
#: ``MiniMax-M4`` 报成纯文本，客户端据此把用户发的图片整张剥掉。
#:
#: ``images`` 按**实测**给，不是按家族猜：512px 纯红图让每个模型答颜色名，只有
#: ``MiniMax-M4`` 与 ``MiniMax-M3.1-Flash`` 答对「红色」；``MiniMax-M3`` 与全部
#: M2.x 系列的回复是「no image attached」——它们**收不到**图。给它们声明
#: ``images: true`` 会让客户端把图发过去、然后收到一句答非所问。
#:
#: ``max_output`` 取自实测的硬上限（超了上游直接 400 ``does not support max
#: tokens > N``）：M4 是 262144、M3/M3.1-Flash 是 524288、M2.x 是 196608。
#: **刻意不填 ``context_window``**：输入窗口没做边界实测（CodeBuddy 静态表里
#: ``minimax-m4`` 写 1M 是那条链路自己的实测，不代表官方端点），编一个数会让
#: ``context_guard`` 拿它去截断用户消息——留空时守卫按契约跳过截断、原样放行。
DEFAULT_MODELS: dict[str, dict[str, Any]] = {
    "MiniMax-M4": {
        "name": "MiniMax-M4",
        "description": "MiniMax-M4 (thinking, vision, tool call)",
        "images": True,
        "input_modalities": ["text", "image"],
        "max_output": 262144,
        "tool_call": True,
        "reasoning": True,
    },
    "MiniMax-M3.1-Flash": {
        "name": "MiniMax-M3.1-Flash",
        "description": "MiniMax-M3.1-Flash (thinking, vision, tool call)",
        "images": True,
        "input_modalities": ["text", "image"],
        "max_output": 524288,
        "tool_call": True,
        "reasoning": True,
    },
    "MiniMax-M3": {
        "name": "MiniMax-M3",
        "description": "MiniMax-M3 (tool call)",
        "images": False,
        "input_modalities": ["text"],
        "max_output": 524288,
        "tool_call": True,
        "reasoning": False,
    },
    "MiniMax-M2.7": {
        "name": "MiniMax-M2.7",
        "description": "MiniMax-M2.7 (tool call)",
        "images": False,
        "input_modalities": ["text"],
        "max_output": 196608,
        "tool_call": True,
        "reasoning": False,
    },
    "MiniMax-M2.7-highspeed": {
        "name": "MiniMax-M2.7-highspeed",
        "description": "MiniMax-M2.7-highspeed (tool call)",
        "images": False,
        "input_modalities": ["text"],
        "max_output": 196608,
        "tool_call": True,
        "reasoning": False,
    },
    "MiniMax-M2.5": {
        "name": "MiniMax-M2.5",
        "description": "MiniMax-M2.5 (tool call)",
        "images": False,
        "input_modalities": ["text"],
        "max_output": 196608,
        "tool_call": True,
        "reasoning": False,
    },
    "MiniMax-M2.5-highspeed": {
        "name": "MiniMax-M2.5-highspeed",
        "description": "MiniMax-M2.5-highspeed (tool call)",
        "images": False,
        "input_modalities": ["text"],
        "max_output": 196608,
        "tool_call": True,
        "reasoning": False,
    },
    # 2026-12-15 上游 ``/v1/models`` 新增的第三方模型（``created`` 1796021995），
    # 与 ``minimax-*`` 家族无关，是 minimax 转售的 DeepSeek。
    #
    # **id 用的是上游原样大小写** ``DeepSeek-Flash``：官方托管网关照它匹配，
    # 归一成小写反而 404。
    #
    # **能力字段不是实测的**（与上面几条不同，别被同一张表误导）：上游目录只报
    # id/created/owned_by，一个能力字段都不给；本 key 的 Token Plan 在 2026-12-15
    # 已耗尽（打任何模型都 429 code 2056），所以读图 / ``max_tokens`` 硬上限 /
    # thinking 透传都**没验过**。下面这些值取自同源模型在别处的记录，用途只是
    # 「在实测之前别让客户端按模型名瞎猜」：
    #   * 窗口 1048576 / max_output 393216 / reasoning 与 vision 取自
    #     ``providers/deepseek.py`` 里 DeepSeek 官方 ``deepseek-flash``
    #     （即 V4.1-Flash）的条目；
    #   * ``qoder/catalog.py`` 的 ``dfmodel`` 显示名同样是 ``DeepSeek-Flash``，
    #     标 is_reasoning + is_vl，佐证这两项能力存在。
    # 额度恢复后应补一次边界实测（图 + max_tokens 上限），再把这些注释放宽成实测。
    #
    # **刻意不填 ``context_window``**（与本表其余条目同一规矩，见上面的表头注释）：
    # 窗口没实测过。这条尤其不能填——``truncate_body_for_window`` 超预算时是**整条
    # 丢中间历史**，填一个偏小的数会让这条通道悄悄吃掉用户的上下文。留空时
    # ``window_budget`` 返 0、守卫原样放行，交给上游判。
    "DeepSeek-Flash": {
        "name": "DeepSeek-Flash",
        "description": "DeepSeek-Flash (thinking, vision) — 能力沿用同源条目，待实测",
        "images": True,
        "input_modalities": ["text", "image"],
        "max_output": 393216,
        "tool_call": True,
        "reasoning": True,
    },
}

#: 客户端可能照别家目录写的名字 → 官方当前真名。
#:
#: CodeBuddy 静态表 / trae 目录里的同一模型写作小写连字符 ``minimax-m4``，用户照着
#: 那边敲 ``minimax/minimax-m4`` 是很自然的误写；官方对它是 400 而不是自动归一，
#: 所以这里替上游兜一层。**只归一大小写与分隔符**：官方 id 的词法就是
#: ``MiniMax-M4`` / ``MiniMax-M3.1-Flash``，按 ``lower()`` 查表即可覆盖两边的写法。
MODEL_ALIASES: dict[str, str] = {
    "minimax-m4": "MiniMax-M4",
    "minimax-m3.1-flash": "MiniMax-M3.1-Flash",
    "minimax-m3": "MiniMax-M3",
    "minimax-m2.7": "MiniMax-M2.7",
    "minimax-m2.7-highspeed": "MiniMax-M2.7-highspeed",
    "minimax-m2.5": "MiniMax-M2.5",
    "minimax-m2.5-highspeed": "MiniMax-M2.5-highspeed",
    # 别家目录（CodeBuddy / qoder 的 ``dfmodel`` / DeepSeek 官方）都写作小写连字符，
    # 而上游这条件要的是 ``DeepSeek-Flash`` 原样大小写，替上游兜一层。
    "deepseek-flash": "DeepSeek-Flash",
    "deepseek-v4.1-flash": "DeepSeek-Flash",
    "deepseek-v4-flash": "DeepSeek-Flash",
}

#: 流式读超时对齐 ark/codex/deepseek：thinking 模型首 token 之前会有静默段。
_TIMEOUT = httpx.Timeout(connect=20.0, read=300.0, write=60.0, pool=15.0)

_SSE_HEADERS = {"Cache-Control": "no-cache", "Connection": "close"}

#: 三个协议各自的上游路径（anthropic 的 /anthropic 前缀由官方文档给定）。
_PROTOCOL_PATHS = {
    "openai": "/v1/chat/completions",
    "responses": "/v1/responses",
    "anthropic": "/anthropic/v1/messages",
}

#: 额度端点（官方 Coding Plan 的剩余量查询）。
_QUOTA_PATH = "/v1/coding_plan/remains"


def secret_file_path() -> Path:
    """本渠道自己的 key 文件：``~/.buddy-proxy/minimax_api_key``。"""
    return state_file("minimax_api_key")


def resolve_api_key() -> str:
    """解析 API key：环境变量 ``MINIMAX_API_KEY`` > ``minimax_api_key`` 文件。"""
    key = os.environ.get("MINIMAX_API_KEY", "").strip()
    if key:
        return key
    return _load_secret_file_impl(secret_file_path())


def resolve_base_url() -> str:
    """基址：``MINIMAX_BASE_URL`` 优先，缺省官方域名（去掉尾部斜杠）。"""
    return (os.environ.get("MINIMAX_BASE_URL", "") or DEFAULT_BASE_URL).strip().rstrip("/")


def auth_headers(api_key: str, *, stream: bool = False,
                protocol: str = "openai") -> dict[str, str]:
    """认证头；``Accept`` 按流式/非流式分开（部分网关据它决定是否 SSE）。

    anthropic 协议额外带 ``anthropic-version``——官方该端点实测不强制要（不带也
    200），但 Claude Code 这类客户端的行为契约里有它，带上更稳。认证统一用
    ``Bearer``：官方 anthropic 端点两种头都收，混用两种反而容易在反代上踩坑。
    """
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
    }
    if protocol == "anthropic":
        headers["anthropic-version"] = "2023-06-01"
    return headers


def upstream_error_response(resp: httpx.Response) -> JSONResponse:
    """把上游错误转成客户端错误响应（透传状态码与错误体）。

    官方错误体本身就是 OpenAI 兼容形状（``error.message`` / ``error.type``，
    400/401/404 都是），原样回给客户端即可——客户端能按自己熟悉的那套解析出真因。
    """
    try:
        payload = resp.json()
    except Exception:
        payload = {"error": {"message": resp.text[:500], "type": "upstream_error"}}
    return JSONResponse(status_code=resp.status_code, content=payload)


async def _pass_through_stream(
    client: httpx.AsyncClient,
    response: httpx.Response,
) -> AsyncIterator[bytes]:
    """把上游 SSE/字节流原样泵给客户端；结束后确保连接释放。"""
    try:
        async for chunk in response.aiter_bytes():
            if chunk:
                yield chunk
    finally:
        await response.aclose()


class MiniMaxProvider(BaseProvider):
    id = "minimax"
    name = "MiniMax 官方 API"

    #: 低于 CodeBuddy 的 100：裸名撞车时让位给已声明该名字的通道（见模块 docstring）。
    route_priority = 50

    def __init__(self, base_url: str | None = None, api_key: str | None = None):
        self._api_key = api_key if api_key is not None else resolve_api_key()
        self._base = (base_url or resolve_base_url()).rstrip("/")
        self._client: httpx.AsyncClient | None = None
        # 目录从静态兜底表起步；refresh_models() 拉到官方目录后就地替换。
        # 兜底条目带完整能力字段（见 DEFAULT_MODELS 注释）：只在首次刷新前生效，
        # 但那段时间 /v1/models 已经要报对图片能力了。
        self._models: list[dict[str, Any]] = [
            {
                "id": mid,
                "object": "model",
                "created": 0,
                "owned_by": self.id,
                **spec,
            }
            for mid, spec in DEFAULT_MODELS.items()
        ]

    # ---- BaseProvider 接口 ----

    def models(self) -> Sequence[dict[str, Any]]:
        return list(self._models)

    def resolve_model(self, model: str) -> str:
        """别名归一（停用/时段键与转发口径共用，见 forward 的说明）。"""
        return MODEL_ALIASES.get(model, model)

    def accepts_model(self, model: str, aliases: bool = True) -> bool:
        """认 ``MiniMax-M4`` 与 ``minimax/MiniMax-M4`` 两种写法。

        ``models()`` 回的是裸 id（与 zcode/kimi 同口径，不带 ``provider/``
        前缀），所以基类那套「id 自带前缀」的匹配在这里落空——不覆写的话
        ``minimax/<名>`` 只能靠 forward_chat 的前缀分支兜住，而 ``_resolve_auto``
        的 model_order 归属解析会认不出它。ark/deepseek 出于同一原因也覆写了
        本方法。

        ``aliases=False`` 时**只**做 id 精确匹配：别名轮是兜底，绝不能抢走别的
        通道按 id 就能认领的模型（见 ``BaseProvider.accepts_model`` 的约定）。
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
        if not self._api_key:
            self._api_key = resolve_api_key()
        if not self._api_key:
            raise HTTPException(
                status_code=401,
                detail={
                    "error": {
                        "message": (
                            "minimax 未配置认证：请设置 MINIMAX_API_KEY 或写 "
                            "~/.buddy-proxy/minimax_api_key（MiniMax 开放平台 → "
                            "接口密钥，platform.minimax.cn/console/keys）"
                        ),
                        "type": "authentication_error",
                    }
                },
            )

    async def forward(
        self,
        body: dict[str, Any],
        protocol: str,
        original: dict[str, Any] | None = None,
    ) -> StreamingResponse | JSONResponse:
        """按客户端协议直通官方端点；三个协议上游都原生支持，不做本地转换。

        ``original``（routes 层传来的、协议转换前的请求体）是 anthropic /
        responses 的权威形状——routes 传进来的 ``body`` 一律是**已转成 chat**
        的形态，拿它去打 ``/v1/responses`` 或 ``/anthropic/v1/messages`` 上游
        会直接 400。openai 协议则反过来：``body`` 才是要发的那份。
        """
        self.ensure_auth()
        stream = bool(body.get("stream", False))
        # 路由层剥过 "minimax/" 前缀、也可能把别名归一过；上游只见真名。
        upstream_model = MODEL_ALIASES.get(str(body.get("model") or ""), str(body.get("model") or ""))

        if protocol == "openai":
            upstream_body = {k: v for k, v in body.items() if not k.startswith("_")}
        else:
            source = original if isinstance(original, dict) and original else body
            upstream_body = {k: v for k, v in source.items() if not k.startswith("_")}
        upstream_body["model"] = upstream_model

        # 非流式也保留 stream 字段的原值：上游据此决定回 JSON 还是 SSE，路由层
        # 已把它归一成 bool（客户端没写时按 provider 约定处理）。
        upstream_body["stream"] = stream

        url = f"{self._base}{_PROTOCOL_PATHS.get(protocol, _PROTOCOL_PATHS['openai'])}"
        client = await self._get_client()
        try:
            request = client.build_request(
                "POST", url, json=upstream_body,
                headers=auth_headers(self._api_key, stream=stream, protocol=protocol),
            )
            note_send()
            resp = await client.send(request, stream=True)
        except httpx.TimeoutException as exc:
            log.warning("minimax upstream timeout: %s", describe_exception(exc))
            raise HTTPException(status_code=504, detail={
                "error": {"message": "minimax upstream timeout", "type": "timeout"}}
            ) from exc
        except httpx.HTTPError as exc:
            # describe_exception 而非裸 %s：httpcore 会把底层异常映射成自身
            # str() 为空的 httpx 对象，裸打只剩一行空话（zcode 踩过）。
            log.warning("minimax upstream error: %s", describe_exception(exc))
            raise HTTPException(status_code=502, detail={
                "error": {"message": "minimax upstream error", "type": "bad_gateway"}}
            ) from exc

        if resp.status_code >= 400:
            # 错误体先读完再关：aclose() 会丢弃未读 body，之后拿不到上游真实
            # 错误（401 key 无效 / 404 模型下线都会变成空错误体）——zcode 踩过。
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
        # send(stream=True) 之后 body 是**未读**的：直接 resp.json() 会抛
        # ResponseNotRead（httpx 的流式响应必须显式读完才能取内容）。非流式
        # 在上游本来就回一个普通 JSON，一次 aread() 即可，不是「聚合流」。
        await resp.aread()
        try:
            payload = resp.json()
        except Exception as exc:
            raise HTTPException(status_code=502, detail={
                "error": {"message": "minimax upstream returned non-JSON",
                          "type": "bad_gateway"}}
            ) from exc
        finally:
            await resp.aclose()
        return JSONResponse(content=payload)

    # ---- 内部 ----

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            # 走 core_net：本机有全局代理时默认仍直连（api.minimax.cn 国内直连
            # 最快），需要代理时在 settings.json 的 provider_proxy 里按通道配。
            self._client = core_net.provider_async_client(self.id, timeout=_TIMEOUT)
        return self._client

    def health(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "configured": bool(self._api_key),
            "base_url": self._base,
            "models": [str(m.get("id")) for m in self._models],
        }

    async def refresh_models(self, force: bool = False) -> list[dict[str, Any]]:
        """从官方 ``GET {base}/v1/models`` 强拉模型目录。

        ``force`` 只为统一刷新接口保留：本通道没有 TTL 缓存，每次调用都请求上游。

        **目录 = 本地实测表 ∩ 上游目录**：上游只用来**剔除**（它不再列的 id 立刻
        下架），不能用来**新增**——官方 ``/v1/models`` 里仍列着 ``MiniMax-M2`` /
        ``MiniMax-M2.1`` 这些**已下线**的条目（实测打 chat 是 404 ``no longer
        available``），照搬上游会把必然失败的名字重新塞回目录。上游新上架、本地
        表还没实测过的 id 同样不进目录（见 :func:`_normalize_entry`）。

        能力元数据（``images`` / ``tool_call`` / ``max_output`` …）上游**不报**，
        一律从本地实测表 :data:`DEFAULT_MODELS` 补。拉取失败或交集为空时抛错、
        保留旧目录，由管理页转成可读 502，不会把目录清空成空表。
        """
        del force
        self.ensure_auth()
        client = await self._get_client()
        try:
            resp = await client.get(f"{self._base}/v1/models",
                                    headers=auth_headers(self._api_key))
        except httpx.HTTPError as exc:
            raise RuntimeError(f"minimax 模型目录请求失败: {describe_exception(exc)}") from exc
        if resp.status_code >= 400:
            await resp.aread()
            raise RuntimeError(f"minimax 模型目录 HTTP {resp.status_code}: {resp.text[:200]}")
        payload = resp.json()
        entries = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(entries, list) or not entries:
            raise RuntimeError("minimax 模型目录响应为空")
        models = [m for m in (_normalize_entry(e) for e in entries) if m]
        # 白名单挡掉的 id 不该静默消失：上游上新模型时目录里看不到，得靠这条日志
        # 才知道「不是上游没有，是本地还没实测」。
        dropped = [mid for mid in
                   (str(e.get("id") or "").strip() for e in entries if isinstance(e, dict))
                   if mid and mid not in DEFAULT_MODELS]
        if dropped:
            log.warning("minimax 上游目录有 %d 个本地未实测的模型，未进目录（要补实测后加进 "
                        "DEFAULT_MODELS；临时可用 minimax/<id> 直连）: %s",
                        len(dropped), ", ".join(dropped))
        if not models:
            raise RuntimeError("minimax 模型目录里没有本地已实测的模型（上游可能整体改版）")
        self._models = models
        return list(models)

    # ---- 额度查询（/ui 管理页消费；同步 httpx，调用方经 asyncio.to_thread 包装） ----

    def quota(self) -> dict[str, Any] | None:
        """查询 Coding Plan 剩余量（``GET {base}/v1/coding_plan/remains``）。

        官方按**滚动窗口**限流：5 小时窗 + 周窗，各报一个「剩余百分比」和一个
        重置时刻。``current_*_total_count`` / ``current_*_usage_count`` 恒为 0
        （2026-12-13 实测），**没有绝对分母**——所以每个窗口一条 ``unit:
        "percent"`` 的条目，``used`` / ``total`` 刻意留 None：前端按
        ``percentOnly`` 分支只渲染「剩 N% · 已用 N%」，凭空造一个总量会让
        「已用 X%」看着像上游真报了数。

        ``*_end_time`` 是**周期重置**时刻，故填 ``reset_ts``、**不填
        ``expire_ts``**：填了会让到期横幅把「每 5 小时重置」误报成「权益快到期」
        （见 ``BaseProvider.quota`` 的 reset_ts / expire_ts 说明）。

        ``sum_items`` 不置位：5 小时窗与周窗是**同一份额度的两把尺子**，相加会把
        同一份额度算两遍。
        """
        key = self._api_key or resolve_api_key()
        if not key:
            raise RuntimeError("minimax 未配置 API key，无法查询额度")
        payload = fetch_remains(self._base, key)
        return parse_remains(payload)


def fetch_remains(base: str, api_key: str) -> dict[str, Any]:
    """同步拉官方额度（``GET {base}/v1/coding_plan/remains``）。

    拆成独立函数是为了让它可被测试用 transport 替换——``quota()`` 是
    BenefitsManager 经 ``asyncio.to_thread`` 调用的同步方法，签名里塞不进
    mock client，而 httpx 的 MockTransport 只在自建 Client 上生效。
    """
    with core_net.provider_client("minimax", timeout=15.0) as client:
        resp = client.get(f"{base}{_QUOTA_PATH}", headers=auth_headers(api_key))
    if resp.status_code != 200:
        hint = "401 表示 key 无效或已过期" if resp.status_code == 401 else ""
        raise RuntimeError(
            f"coding_plan/remains HTTP {resp.status_code}: {resp.text[:200]} {hint}".strip())
    payload = resp.json()
    if not isinstance(payload, dict):
        raise RuntimeError("coding_plan/remains 响应不是 JSON 对象")
    return payload


def parse_remains(payload: dict[str, Any]) -> dict[str, Any]:
    """官方额度响应 → 本仓库的 quota 结构（两条百分比窗口）。

    **业务码优先于 HTTP 状态码**：官方习惯回 200 + ``base_resp.status_code != 0``
    （key 无效就是 200/1004），只看 HTTP 会把「key 无效」渲染成「额度为 0」。
    """
    base_resp = payload.get("base_resp")
    if isinstance(base_resp, dict):
        code = base_resp.get("status_code")
        if isinstance(code, (int, float)) and not isinstance(code, bool) and code != 0:
            msg = str(base_resp.get("status_msg") or "")[:120]
            raise RuntimeError(f"coding_plan/remains 业务错误 {code:g}：{msg}")

    rows = payload.get("model_remains")
    if not isinstance(rows, list) or not rows:
        raise RuntimeError("coding_plan/remains 没有返回窗口数据（model_remains 为空）")

    items: list[dict[str, Any]] = []
    row_list = [row for row in rows if isinstance(row, dict)]
    # 上游按行分组（当前只回一行 ``model_name: "general"``，但将来可能按模型拆行）。
    # 多行时每行 × 每个窗口都展开，label 带行标识——只读第一行会把其余行静默
    # 丢掉，界面上不会有任何异样。行标识优先取上游的 ``model_name``，没有就用
    # 序号；**刻意不用 ``#N``**：那个形状是「账号序号」的约定（见
    # ``benefits._quota_account_count`` / ``load_balance.remaining_by_account``），
    # 用了会让单通道被误判成多账号、凭空多出负载均衡开关。
    multi_row = len(row_list) > 1
    for idx, row in enumerate(row_list, start=1):
        for label, pct_key, reset_key in (
            ("5 小时窗口", "current_interval_remaining_percent", "end_time"),
            ("周窗口", "current_weekly_remaining_percent", "weekly_end_time"),
        ):
            remaining_pct = _as_number(row.get(pct_key))
            if remaining_pct is None:
                # 一条窗口一个数都没取到（字段名写错、上游改版）：前端会把它渲染成
                # 「只有标题、数字位空白」的一行，看着像查询失败又看不出为什么。
                # 直接丢掉；全丢光说明上游改版了，整体报错比画一屏空行诚实。
                continue
            remaining_pct = max(0.0, min(100.0, remaining_pct))
            prefix = ""
            if multi_row:
                ident = str(row.get("model_name") or "").strip()
                prefix = f"{ident or f'第 {idx} 行'} · "
            item: dict[str, Any] = {
                "label": prefix + label,
                # 没有绝对分母：used/total/remaining 全留 None，只给 percent。
                # （remaining 也留 None：前端 percentOnly 分支会按 100-percent
                #  自己推，重复给两个口径容易在别处算出不一致的数。）
                "used": None,
                "total": None,
                "remaining": None,
                # 本仓库约定 percent 是**已用**占比（见 codex.upstream.parse_usage），
                # 上游给的是剩余占比，所以要翻过来。
                "percent": round(100.0 - remaining_pct, 1),
                "unit": "percent",
                # 窗口周期重置，**不填 expire_ts**（理由见 MiniMaxProvider.quota）。
                "expire_ts": None,
            }
            reset = _as_number(row.get(reset_key))
            if reset:
                # 毫秒时间戳与秒都要认：上游给的是毫秒（2026-12-13 实测）。
                item["reset_ts"] = int(reset / 1000) if reset > 1e11 else int(reset)
            items.append(item)
    if not items:
        raise RuntimeError("coding_plan/remains 响应里没有取到窗口字段（上游可能改版了）")
    return {"items": items}


def _as_number(value: Any) -> float | None:
    """宽松取数：数字照收、数字字符串也收，布尔不收。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _normalize_entry(entry: Any) -> dict[str, Any] | None:
    """官方 ``/v1/models`` 条目 → 本仓库的模型条目（能力元数据取自本地实测表）。

    上游目录**只报 id / created / owned_by**，没有任何能力字段——所以能力一律
    从 :data:`DEFAULT_MODELS` 补。

    **本地实测表同时是 id 的准入白名单**：上游列的条目里混着**已下线**的
    ``MiniMax-M2`` / ``MiniMax-M2.1`` 及其 highspeed 变体（实测打 chat 端点是
    404 ``no longer available``），而上游目录不报任何能力——本地表没实测过的
    id 既不知道收不收图，也不知道 ``max_tokens`` 硬上限，放进目录只会让用户
    选中一个必然 404 或答非所问的名字。所以**上游有、本地表没有的 id 一律
    不进目录**；要用上游新上架的模型直接写 ``minimax/<id>``，转发不看目录。
    """
    if not isinstance(entry, dict):
        return None
    model_id = str(entry.get("id") or "").strip()
    spec = DEFAULT_MODELS.get(model_id)
    if not spec:
        return None
    model: dict[str, Any] = {
        "id": model_id,
        "object": "model",
        "created": 0,
        "owned_by": "minimax",
        "name": str(entry.get("name") or spec.get("name") or model_id),
        "description": str(spec.get("description") or model_id),
    }
    # 能力字段只有本地实测表里有的才带上——缺字段比编默认值诚实。
    for key in ("images", "input_modalities", "max_output", "tool_call", "reasoning"):
        if key in spec:
            model[key] = spec[key]
    return model


# ---------------------------------------------------------------------------
# 冒烟自测：python -m buddy_proxy.providers.minimax
# ---------------------------------------------------------------------------

if __name__ == "__main__":  # pragma: no cover
    key = resolve_api_key()
    if not key:
        print("no api key found (env MINIMAX_API_KEY / ~/.buddy-proxy/minimax_api_key)")
        raise SystemExit(1)
    base = resolve_base_url()
    print(f"key: {key[:6]}***{key[-4:]}  base: {base}")
    with httpx.Client(timeout=60) as client:
        r = client.get(f"{base}/v1/models", headers=auth_headers(key))
        print(f"models: {r.status_code} {r.text[:300]}")
        q = client.get(f"{base}{_QUOTA_PATH}", headers=auth_headers(key))
        print(f"remains: {q.status_code} {q.text[:300]}")
