"""Google AI Studio（Gemini API key）provider —— ``aistudio`` 渠道。

上游是 Gemini 官方生成接口：

- 非流式 ``POST /v1beta/models/{model}:generateContent``
- 流式   ``POST /v1beta/models/{model}:streamGenerateContent?alt=sse``
- 认证头 ``x-goog-api-key``（不是 Bearer）

请求/响应都是 Gemini 原生形状（``contents`` / ``candidates``），与仓库里的
``gemini-cli`` 通道同构，所以转换层直接复用 :mod:`buddy_proxy.gemini.convert`：
``chat_to_gemini_request`` 把 OpenAI chat 折成 ``contents`` + ``systemInstruction``
+ ``functionDeclarations``，``gemini_response_to_chat`` / ``_to_openai_stream`` /
``_to_anthropic_stream`` 把响应折回来。

**与 ``gemini-cli`` 的差别只有三处**：基址、认证头、模型目录。协议转换一行没改——
``convert`` 里 ``chat_to_gemini_request`` 返回值外面那层 ``{model, project,
user_prompt_id, request}`` 是 v1internal（cloudcode-pa）专用的包装，AI Studio 的
``generateContent`` 只要里面的 ``request``，所以这里取 ``["request"]`` 再发。

**模型对外名带 ``aistudio/`` 前缀**（见包 docstring）：裸名 ``gemini-4-hydrogen``
被 antigravity / copilot 占着，前缀路径才能保证请求真的打到这条计费通道上。

代理：本机直连 Google 超时，必须走 ``https_proxy``（Clash 7890/7897 之类）。
客户端用 ``trust_env=True`` 读环境变量，另支持 ``AISTUDIO_PROXY`` 显式覆盖。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Sequence

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from buddy_proxy.core.send_trace import note_send
from ..core import net as core_net
from ..core.credit_estimate import _estimate_aistudio as estimate_aistudio_cost
from ..core.errors import is_connect_failure as _is_connect_failure
from ..core.paths import state_file
from ..providers.base import BaseProvider
from ..providers.zcode import _load_secret_file_impl
from ..gemini.convert import chat_to_gemini_request, gemini_response_to_chat
from ..gemini.provider import _to_anthropic_stream, _to_openai_stream

log = logging.getLogger(__name__)

#: 官方基址；``AISTUDIO_BASE_URL`` 可整体覆盖（自建反代/网关时用）。
DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com"

#: 流式首 token 前 thinking 模型会有一段静默，read 给足。
_TIMEOUT = httpx.Timeout(connect=20.0, read=600.0, write=60.0, pool=15.0)

_SSE_HEADERS = {"Cache-Control": "no-cache", "Connection": "close"}

#: 兜底模型表。数值取自 2026-12-06 ``GET /v1beta/models`` 实测。
#:
#: 只放**本通道要暴露**的三个模型（用户指定 Hydrogen + Carbon + Neon）。
#: ``id`` 是上游真名（不带 ``aistudio/`` 前缀），对外名在 ``models()`` 里拼；
#: 内部转发一律用真名——前缀只是路由用的，上游不认识它。
DEFAULT_MODELS: dict[str, dict[str, Any]] = {
    "gemini-4-hydrogen": {
        "name": "Gemini 4 Hydrogen",
        "description": "Gemini 4 Hydrogen (thinking, 1M ctx)",
        "context_window": 1048576,
        "max_input": 1048576,
        "max_output": 65536,
        "tool_call": True,
        "reasoning": True,
        "thinking": True,
        "input_modalities": ["text"],
    },
    "gemini-4-carbon": {
        "name": "Gemini 4 Carbon",
        "description": "Gemini 4 Carbon (thinking, 1M ctx)",
        "context_window": 1048576,
        "max_input": 1048576,
        "max_output": 32768,
        "tool_call": True,
        "reasoning": True,
        "thinking": True,
        "input_modalities": ["text"],
    },
    "gemini-4-neon": {
        "name": "Gemini 4 Neon",
        "description": "Gemini 4 Neon (thinking, 1M ctx)",
        "context_window": 1048576,
        "max_input": 1048576,
        "max_output": 65536,
        "tool_call": True,
        "reasoning": True,
        "thinking": True,
        "input_modalities": ["text"],
    },
}


def secret_file_path() -> Path:
    """本渠道自己的 key 文件：``~/.buddy-proxy/aistudio_key``。"""
    return state_file("aistudio_key")


def resolve_api_key() -> str:
    """解析 API key：``GEMINI_API_KEY`` 环境变量 > ``aistudio_key`` 文件。

    与 deepseek/glm 同一约定。注意 ``GEMINI_API_KEY`` 这个名字和 gemini CLI 的
    环境变量重名——但那条通道用的是 OAuth 凭证文件，不读这个变量，互不干扰。
    """
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        return key
    return _load_secret_file_impl(secret_file_path())


def resolve_base_url() -> str:
    """基址：``AISTUDIO_BASE_URL`` 优先，缺省官方域名（去掉尾部斜杠）。"""
    return (os.environ.get("AISTUDIO_BASE_URL", "") or DEFAULT_BASE_URL).strip().rstrip("/")


def spend_file_path() -> Path:
    """本地累计花费文件：``~/.buddy-proxy/aistudio_spend.json``（0600）。"""
    return state_file("aistudio_spend.json")


def _load_spend_total() -> float | None:
    """读本地累计花费（USD）。没有记录时返回 None，让卡片显示说明而不是 $0。"""
    try:
        data = json.loads(spend_file_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    total = data.get("total_usd") if isinstance(data, dict) else None
    if isinstance(total, bool) or not isinstance(total, (int, float)):
        return None
    return float(total)


def _record_spend(usd: float) -> None:
    """累加一次花费到本地文件。

    原子写 + 0600（与 core/account_store 同约定）。并发下可能丢一两次累加——
    这是**展示用估算**，不值得为它上 flock；真实账单以控制台为准。
    """
    path = spend_file_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        current = _load_spend_total() or 0.0
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"total_usd": round(current + usd, 6),
                                   "updated_at": int(time.time())}), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(path)
    except OSError as exc:
        log.debug("aistudio 累计花费写入失败: %s", type(exc).__name__)


def key_fingerprint(api_key: str) -> str:
    """key 的 sha256 前 8 位，仅用于日志区分账号/排查，**绝不落原文**。"""
    if not api_key:
        return ""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:8]


#: 官方支持的两档服务级别。``flex`` 是半价档（高峰排队），``standard`` 是默认档。
_SERVICE_TIERS = frozenset({"standard", "flex"})

#: 本通道的默认档位。**默认 flex**：这条通道是用户自掏腰包按次计费，
#: 半价的意义远大于「高峰期多等几秒」。用户想走全速可以在请求体里写
#: ``service_tier: "standard"``，或设 ``AISTUDIO_SERVICE_TIER=standard``。
#:
#: **这只管服务档，不管缓存。** 官方降本有两条互不干扰的机制：
#:
#: 1. Service Tier（本常量）——**主动声明**，按整个请求打折（flex ≈ 5 折），
#:    代价是高峰期排队。对输入输出都打折。
#: 2. 隐式上下文缓存（implicit caching）——**上游自动判断**，命中缓存的输入
#:    部分按约 0.5 折计费，前提是前缀（system + 历史）命中官方的最小可缓存
#:    token 数且两轮之间前缀完全一致。对**输出不打折**，也不排队。
#:
#: 两者会叠加：flex 请求命中缓存时，缓存输入是在 flex 价上再打折。第 2 条
#: 不需要我们发任何参数，客户端只要「前缀稳定」就能吃到；我们这边唯一要做的
#: 是别把前缀打散（见 ``_PREFIX_HEADERS`` 注释）。
DEFAULT_SERVICE_TIER = "flex"

#: flex 连续被拒时的退避阶梯（秒）：3 → 6 → 10 → 20 → 30 → 60，之后一直按 60s。
#:
#: 为什么需要退避：flex 被拒是「模型现在在余量池里排不上」，连着发 flex 仍然 503。
#: 每次先撞一次要多付一个失败往返，那个 503 还会被 ``forward_chat`` 记进冷却、把
#: 候选链打穿。所以被拒后先冷却一小段，窗口内直接按 standard 发。
#:
#: 递增而不是定长：偶发一次就 3s 后回来试半价；真的持续排不上时逐步拉长，别每隔
#: 几秒就去敲一次注定失败的 flex，也别一下子把用户钉在全价上。任意一次 flex 成功
#: 即复位到第一档。
FLEX_BACKOFF_LADDER_S: tuple[float, ...] = (3.0, 6.0, 10.0, 20.0, 30.0, 60.0)


def _flex_backoff_scale() -> float:
    """``AISTUDIO_FLEX_COOLDOWN_SCALE`` 整体缩放退避阶梯（测试/临时调参用）。

    设 0 表示关闭退避记忆（每次都先试 flex）。
    """
    raw = os.environ.get("AISTUDIO_FLEX_COOLDOWN_SCALE", "").strip()
    if not raw:
        return 1.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 1.0


def _resolve_service_tier(body: dict[str, Any]) -> str | None:
    """解析服务级别：请求体 > 环境变量 > 默认 flex；不在白名单里就不发。

    ``serviceTier`` / ``service_tier`` 两种写法都认——不同 SDK 用的是不同名字，
    只认一种会让「用户明明写了却还是全价」变成查不出来的静默失败。
    """
    explicit = body.get("service_tier")
    if explicit is None:
        explicit = body.get("serviceTier")
    candidate = str(explicit).strip().lower() if explicit is not None else ""
    if not candidate:
        candidate = os.environ.get("AISTUDIO_SERVICE_TIER", "").strip().lower()
    if not candidate:
        candidate = DEFAULT_SERVICE_TIER
    return candidate if candidate in _SERVICE_TIERS else None


def _service_tier_explicit(body: dict[str, Any]) -> bool:
    """客户端或环境是否**点名**了档位（不是我们自己的默认 flex）。"""
    if body.get("service_tier") is not None or body.get("serviceTier") is not None:
        return True
    return bool(os.environ.get("AISTUDIO_SERVICE_TIER", "").strip())


def _flex_rejected(resp: httpx.Response, tier: str | None, *, explicit: bool) -> bool:
    """是否该把这次失败当成「flex 档被上游拒绝」并回退 standard。

    只认 503：实测 flex 拒绝就是这个形状（``status: UNAVAILABLE`` + 文案含
    ``high demand``）。429（配额/限流）与 504 不回退——那些换成 standard 也一样
    失败，白花一次请求。
    """
    if explicit or tier != "flex" or resp.status_code != 503:
        return False
    try:
        text = resp.text
    except Exception:  # noqa: BLE001 - stream=True 且未读时 text 会抛
        return True
    return "high demand" in text or "UNAVAILABLE" in text


def _apply_default_reasoning(body: dict[str, Any]) -> dict[str, Any]:
    """``AISTUDIO_DEFAULT_REASONING`` 给没写 ``reasoning_effort`` 的请求补一个档。

    为什么这是降本项：转换层对**没写 effort** 的请求默认给 low 档 thinking，
    而 thinking 的 token 按输出计费。设成 ``none`` 就是「不思考，直接答」——
    对标题生成、分类、简单问答这类任务便宜很多；复杂任务留着默认即可。

    默认**不设**（保持现状）：thinking 对代码任务是真的有用，为了省几分钱把
    推理关掉、结果变差，不划算。只有用户显式设了才生效。
    """
    if body.get("reasoning_effort"):
        return body
    default_effort = os.environ.get("AISTUDIO_DEFAULT_REASONING", "").strip().lower()
    if not default_effort:
        return body
    return {**body, "reasoning_effort": default_effort}


def auth_headers(api_key: str) -> dict[str, str]:
    """AI Studio 用 ``x-goog-api-key``，不是 ``Authorization: Bearer``。"""
    return {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }


async def _openai_chunks_to_anthropic(chunks, model: str):
    """openai chunk 流 → Anthropic 事件流（与 gemini-cli 同款，但接的是任意 chunk 流）。

    ``gemini.provider._to_anthropic_stream`` 直接吃 httpx 响应；这里要在中间插一层
    花费结算，所以改成吃已生成的 chunk 流，其余逻辑原样复刻。
    """
    from ..gemini.provider import _sse_event
    from ..protocols.anthropic_adapter import AnthropicStreamConverter

    converter = AnthropicStreamConverter(model)

    def _abort(msg: str) -> list[str]:
        out: list[str] = []
        try:
            out = [_sse_event(n, p) for n, p in converter.close_open_blocks()]
        except Exception:  # noqa: BLE001
            pass
        out.append(_sse_event("error", {"type": "error",
                                        "error": {"type": "api_error", "message": msg}}))
        return out

    try:
        async for line in chunks:
            line = line.strip()
            if not line.startswith("data:"):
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
            if chunk.get("error"):
                err = chunk["error"]
                msg = str(err.get("message", err)) if isinstance(err, dict) else str(err)
                for event in _abort(msg):
                    yield event
                return
            for name, payload in converter.feed_chunk(chunk):
                yield _sse_event(name, payload)
        for name, payload in converter.finish():
            yield _sse_event(name, payload)
    except Exception as exc:  # noqa: BLE001
        log.warning("aistudio anthropic stream aborted: %s: %s", type(exc).__name__, exc)
        for event in _abort(f"{type(exc).__name__}: {exc}"):
            yield event
        return
    yield "data: [DONE]\n\n"


def upstream_error_response(resp: httpx.Response) -> JSONResponse:
    """上游错误透传：状态码原样，错误体尽量按 JSON 回。

    Gemini 的错误体是 ``{"error": {"code", "message", "status"}}``；能解析就原样
    回（客户端能看到真实原因），解析不了才包一层文本。**不打印整段 body**——
    AGENTS.md 要求上游错误只落截断 + sha256（见 :func:`_record_upstream_error`）。
    """
    try:
        payload = resp.json()
    except Exception:
        payload = {"error": {"message": resp.text[:500], "type": "upstream_error"}}
    _record_upstream_error(resp)
    return JSONResponse(status_code=resp.status_code, content=payload)


def _record_upstream_error(resp: httpx.Response) -> None:
    """落一条可排查但不泄漏的上游错误记录（截断 + sha256）。"""
    try:
        body = resp.text or ""
    except Exception:
        body = ""
    log.warning(
        "aistudio upstream %s: body_sha256=%s len=%d",
        resp.status_code,
        hashlib.sha256(body.encode("utf-8", "replace")).hexdigest()[:16],
        len(body),
    )


class GeminiApiProvider(BaseProvider):
    id = "aistudio"
    name = "Google AI Studio (Gemini API key)"

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        #: 当前生效的代理目标（``auto`` / ``env`` / URL / ``""``），供 health 展示。
        self._proxy_mode: str = ""
        #: 最近一次请求实际使用的档位（flex 被拒回退 standard 时 != 请求档）。
        #: 并发请求下只是近似值——它只用于 usage 展示，不参与计费逻辑。
        self._last_tier_used: str | None = None
        #: flex 连续被拒次数（决定退避阶梯档位）；flex 成功一次即清零。
        self._flex_fail_streak = 0
        #: 下次允许再试 flex 的时间点（time.monotonic）。
        self._flex_retry_at: float | None = None
        self._models: list[dict[str, Any]] = [
            {"id": mid, **meta} for mid, meta in DEFAULT_MODELS.items()
        ]

    # ---- BaseProvider 接口 ----

    def models(self) -> Sequence[dict[str, Any]]:
        """对外模型名**一律带 ``aistudio/`` 前缀**。

        前缀不是装饰：``gemini-4-hydrogen`` 同时被 antigravity / copilot 声明，
        裸名会先被它们认领（antigravity 走免费额度）。带上前缀，``forward_chat``
        走显式前缀路径，请求才真的落到这条计费通道上。去掉前缀等于静默改道。

        **显式给 ``aliases: []``**：``BaseProvider.models()`` 默认会塞一条裸名
        别名 ``aliases: [m["id"]]``，而 ``_resolve_auto`` 的精确轮除了比 id，
        也会比 ``model in m["aliases"]``。于是裸名 ``gemini-4-hydrogen`` 在**别的
        通道没启用**时会被这里认走——UI 上点 ``aistudio/gemini-4-hydrogen`` 测试，
        请求却打到裸名路径、被上游判成「high demand」503。别名一登记，前缀就
        形同虚设；这里必须清空。
        """
        out: list[dict[str, Any]] = []
        for m in self._models:
            entry = {
                "id": f"{self.id}/{m['id']}",
                "object": "model",
                "created": 0,
                "owned_by": self.id,
                "name": m.get("name") or m["id"],
                "description": m.get("description") or m["id"],
                "aliases": [],
            }
            for field in ("context_window", "max_input", "max_output",
                          "tool_call", "reasoning", "thinking", "input_modalities"):
                if field in m:
                    entry[field] = m[field]
            out.append(entry)
        return out

    def accepts_model(self, model: str, aliases: bool = True) -> bool:
        """只认带 ``aistudio/`` 前缀的名字，裸名一律不认。

        裸名归 antigravity / copilot（免费额度），本通道去抢就是计费通道静默
        改道。这里显式覆盖基类（基类会同时接受裸名与带前缀名），并且
        ``models()`` 也不能登记裸名别名——别名一登记，``_resolve_auto`` 的
        精确轮就会把裸名认过来，前缀形同虚设（2026-12-06 UI 测试
        ``aistudio/gemini-4-hydrogen`` 报 503 那次）。
        """
        del aliases
        want = (model or "").strip()
        prefix = f"{self.id}/"
        return want.startswith(prefix) and bool(want[len(prefix):])

    def ensure_auth(self) -> None:
        if not resolve_api_key():
            raise HTTPException(
                status_code=401,
                detail={"error": {
                    "message": "aistudio 未配置：请设置环境变量 GEMINI_API_KEY，"
                               "或把 key 写到 ~/.buddy-proxy/aistudio_key（0600）",
                    "type": "authentication_error",
                }},
            )

    async def forward(
        self,
        body: dict[str, Any],
        protocol: str,
        original: dict[str, Any] | None = None,
    ) -> StreamingResponse | JSONResponse:
        self.ensure_auth()
        api_key = resolve_api_key()
        stream = bool(body.get("stream", False))
        upstream_model = self._upstream_model(body.get("model"))
        # responses 在**发请求之前**就拒：这条通道按次计费，等打完上游再 501
        # 等于每次白花一笔。放在这里而不是分支里，是为了 future 改分支时不会再
        # 把「白花的钱」带回来说走。
        if protocol == "responses":
            raise self._responses_unsupported(stream=stream)

        # 复用 gemini-cli 的转换层：它返回的是 v1internal 包装体，
        # ``request`` 才是 AI Studio ``generateContent`` 要的那一份。
        wrapped = chat_to_gemini_request(
            _apply_default_reasoning(body), project_id="", model=upstream_model, stream=stream
        )
        upstream_body = dict(wrapped["request"])
        # ``session_id`` 是 v1internal（cloudcode-pa）的会话标识，AI Studio 没有
        # 这个字段。不剥的话上游可能 400「Unknown name session_id」，也可能被静默
        # 忽略——前者暴露、后者是隐蔽的无效字段，一律不发。
        upstream_body.pop("session_id", None)
        # Gemini 的「服务等级」：``standard``（默认，最优先最贵）/ ``flex``（半价，
        # 高峰期排队）。转换层只挑白名单字段，不会把它带出来，所以在这里补。
        #
        # 优先级：请求体显式给的 > 环境变量 AISTUDIO_SERVICE_TIER 设的默认。
        # 客户端写 ``service_tier`` 还是 ``serviceTier`` 都认（不同 SDK 两种写法）。
        # 值不在白名单里就不发——把拼错的档位原样甩给上游只会换来一次 400。
        method = "streamGenerateContent" if stream else "generateContent"
        url = f"{self._base}/{self._api_version}/models/{upstream_model}:{method}"
        if stream:
            url += "?alt=sse"

        client = await self._get_client()
        # 档位与自动回退都在 _send_with_tier_fallback 里：flex 被上游以 503
        # 「high demand」拒绝时，未显式指定档位的请求自动改走 standard 重发一次。
        try:
            resp = await self._send_with_tier_fallback(
                client, url, upstream_body, api_key, stream=stream, body=body,
            )
        except httpx.TimeoutException as exc:
            log.warning("aistudio upstream timeout (key=%s): %s",
                        key_fingerprint(api_key), type(exc).__name__)
            raise HTTPException(status_code=504, detail={
                "error": {"message": "aistudio upstream timeout", "type": "timeout"}}
            ) from exc
        except httpx.HTTPError as exc:
            log.warning("aistudio upstream error (key=%s, proxy=%s): %s",
                        key_fingerprint(api_key), self._proxy_mode, type(exc).__name__)
            # 本地代理不可用是**机器级**故障：代理没起来/换了端口/加速器掉线。
            # type 单独标出来（``proxy_unavailable``），换档层看到它会跳过冷却
            # 标记（见 failover_rules._CHANNEL_UNAVAILABLE_TYPES），不会 3 次
            # 连接被拒就升到 1 小时。同时丢掉缓存客户端，下次请求重新探测——
            # 用户连上加速器后无需重启进程。
            #
            # 只认**建连类**失败：连上之后才出的读/写错误（流中途断开）归上游，
            # 不能冒充「代理不可用」。
            if self._proxy_mode and _is_connect_failure(exc):
                self._client = None
                raise HTTPException(status_code=502, detail={"error": {
                    "message": ("aistudio 本地代理不可用"
                                f"（当前代理模式={self._proxy_mode}）。"
                                "请确认饿饭/Clash 已连接；若使用 TUN 模式，"
                                "设 AISTUDIO_PROXY=direct 走全局隧道。"),
                    "type": "proxy_unavailable",
                }}) from exc
            raise HTTPException(status_code=502, detail={
                "error": {"message": "aistudio upstream error", "type": "bad_gateway"}}
            ) from exc

        if resp.status_code >= 400:
            # 先读完再关：aclose() 会丢掉未读 body，错误体就只剩空壳。
            if stream:
                await resp.aread()
            try:
                return upstream_error_response(resp)
            finally:
                await resp.aclose()

        if stream:
            # 出口复用 gemini-cli 的 SSE 转换器：它已经处理 thought / functionCall /
            # inlineData / usage，且把上游每个 payload 直接当 response 解（AI Studio
            # 的 SSE 正是这个形状，没有 v1internal 的 response 包层）。
            #
            # 花费结算**必须在流里做**：流式是 Agent 客户端的主路径，只在非流式
            # 记账的话，面板上这条通道的花费长期是 0，用户会以为「没花钱」。
            # 两条出口都以 openai chunk 为底座（anthropic 那条内部也是喂
            # ``_to_openai_stream``），所以在 chunk 层截 usage 一次就够。
            inner = self._cost_tracking_stream(
                _to_openai_stream(resp, upstream_model), upstream_model, body
            )
            if protocol == "anthropic":
                return StreamingResponse(
                    _openai_chunks_to_anthropic(inner, upstream_model),
                    media_type="text/event-stream",
                    headers=_SSE_HEADERS,
                )
            return StreamingResponse(
                inner,
                media_type="text/event-stream",
                headers=_SSE_HEADERS,
            )

        await resp.aread()
        try:
            payload = resp.json()
        except Exception as exc:
            await resp.aclose()
            raise HTTPException(status_code=502, detail={
                "error": {"message": "aistudio upstream returned non-JSON",
                          "type": "bad_gateway"}}
            ) from exc
        finally:
            await resp.aclose()

        chat = gemini_response_to_chat(payload, model=upstream_model)
        self._annotate_cost(chat, upstream_model, body)
        if protocol == "anthropic":
            from ..protocols.anthropic_adapter import chat_completion_to_anthropic_message

            chat = chat_completion_to_anthropic_message(chat, original)
            return JSONResponse(content=chat)
        return JSONResponse(content=chat)

    # ---- 内部 ----

    async def _cost_tracking_stream(self, chunks, model: str, body: dict[str, Any]):
        """包住 openai chunk 流：把 usage 补上 ``service_tier`` / ``cost_usd`` 并记账。

        ``_to_openai_stream`` 在最后一帧带上 usage；在这里改那一帧、再算花费，
        客户端看到的 usage 与非流式一致，本地累计也不会漏掉流式请求。

        **只改数据帧、不改控制流**：解析失败/没有 usage 就原样透传，绝不因为记账
        把一条已经成功的流变成错误流。
        """
        tier = getattr(self, "_last_tier_used", None) or _resolve_service_tier(body)
        async for line in chunks:
            if line.startswith("data:") and "[DONE]" not in line:
                try:
                    chunk = json.loads(line[5:].strip())
                except json.JSONDecodeError:
                    chunk = None
                usage = chunk.get("usage") if isinstance(chunk, dict) else None
                if isinstance(usage, dict):
                    if tier:
                        usage["service_tier"] = tier
                    usd = estimate_aistudio_cost(
                        model, usage.get("prompt_tokens"), usage.get("completion_tokens"),
                        (usage.get("prompt_tokens_details") or {}).get("cached_tokens"),
                        service_tier=tier or "",
                    )
                    if usd is not None:
                        usage["cost_usd"] = usd
                        _record_spend(usd)
                    line = f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
            yield line

    def _annotate_cost(self, chat: dict[str, Any], model: str,
                       body: dict[str, Any]) -> None:
        """把本次花费写进 ``usage.cost_usd``（算得出才写）。

        为什么由 provider 写而不是让 ``_instrument`` 算：``estimate_credit``
        在 observability 层拿不到请求体，不知道这次走的是 flex 还是 standard，
        半价就漏掉了。provider 这里是唯一知道 ``service_tier`` 的地方。

        同时写 ``usage.service_tier``：面板据此显示「flex 半价」，用户能直接
        确认自己省了钱，而不是只能从账单反推。
        """
        # 回退发生过时，这一次实际按 standard 计费——照实写，别让面板显示 flex。
        tier = getattr(self, "_last_tier_used", None) or _resolve_service_tier(body)
        usage = chat.get("usage")
        if not isinstance(usage, dict):
            return
        if tier:
            usage["service_tier"] = tier
        usd = estimate_aistudio_cost(
            model,
            usage.get("prompt_tokens"),
            usage.get("completion_tokens"),
            (usage.get("prompt_tokens_details") or {}).get("cached_tokens"),
            service_tier=tier or "",
        )
        if usd is not None:
            usage["cost_usd"] = usd
            _record_spend(usd)

    def _upstream_model(self, model: Any) -> str:
        """对外名 → 上游真名。

        **前缀路径进来时 ``model`` 已经是裸名了**：``forward_chat`` 在
        ``if prefix in providers`` 分支里会先 ``strip`` 掉 ``aistudio/`` 再派发。
        所以这里两种都收——带前缀（直接调用 / 测试）和不带（正常路由）。
        裸名命中 ``known`` 才放行，不猜。"""
        raw = str(model or "").strip()
        prefix = f"{self.id}/"
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
        known = {m["id"] for m in self._models}
        if raw in known:
            return raw
        raise HTTPException(status_code=400, detail={"error": {
            "message": f"aistudio 未知模型: {model}；可用: "
                       + ", ".join(f"{self.id}/{m}" for m in sorted(known)),
            "type": "invalid_request_error",
        }})

    async def _send_with_tier_fallback(
        self,
        client: httpx.AsyncClient,
        url: str,
        upstream_body: dict[str, Any],
        api_key: str,
        *,
        stream: bool,
        body: dict[str, Any],
    ) -> httpx.Response:
        """按 service_tier 发请求；flex 被拒 503 时回退 standard 再发一次。

        **为什么必须有这一步**（2026-12-06 实测）：

        - ``gemini-4-hydrogen`` 带 ``service_tier: "flex"`` 直接回
          ``503 UNAVAILABLE / This model is currently experiencing high demand``；
          同一时刻带 ``standard`` 是 200。
        - flex 是「余量池」档：模型标准池吃紧时上游不排队，而是**直接拒绝** flex
          请求。所以「半价默认」一旦模型热门就当机，而且长得像上游故障。
        - 这个 503 还会被 ``forward_chat`` 记进冷却，把整条候选链打穿，客户端看到
          的是「候选上游全部不可用」，完全指不到真因。

        回退规则：**只有客户端/环境没显式点名档位时**才回退（默认 flex 是「我们
        自己选的省钱姿势」，失败换贵档是合理解）；用户显式写 ``flex`` 的，说明他
        接受排队/等待，原样报 503，不偷偷按全价扣钱。

        回退只发生一次，且只在**还没向客户端发出任何字节**之前（401/503 都是
        JSON 错误体），流式同样适用。
        """
        tier = _resolve_service_tier(body)
        explicit = _service_tier_explicit(body)

        # flex 刚被拒过：窗口内直接按 standard 发，省掉一次注定 503 的往返——
        # 那个 503 还会被上层记进冷却。显式点名档位的用户不受影响。
        if not explicit and tier == "flex" and self._flex_in_cooldown():
            tier = "standard"
            log.debug("aistudio flex cooling down; using standard directly")

        async def _send(current_tier: str | None) -> httpx.Response:
            payload = dict(upstream_body)
            if current_tier:
                payload["service_tier"] = current_tier
            req = client.build_request(
                "POST", url, json=payload, headers=auth_headers(api_key))
            note_send()
            return await client.send(req, stream=stream)

        resp = await _send(tier)
        if not _flex_rejected(resp, tier, explicit=explicit):
            self._last_tier_used = tier
            if tier == "flex" and resp.status_code < 400:
                self._note_flex_ok()
            return resp
        if stream:
            await resp.aread()
        await resp.aclose()
        window = self._note_flex_rejected()
        log.info(
            "aistudio flex rejected (key=%s, streak=%d); retrying with standard, "
            "flex paused for %.0fs",
            key_fingerprint(api_key), self._flex_fail_streak, window,
        )
        self._last_tier_used = "standard"
        return await _send("standard")

    def _flex_in_cooldown(self) -> bool:
        """flex 是否还在退避窗口内（窗口内直接按 standard 发）。"""
        if self._flex_retry_at is None:
            return False
        return time.monotonic() < self._flex_retry_at

    def _note_flex_rejected(self) -> float:
        """记一次 flex 被拒，按阶梯推进冷却，返回本次冷却秒数。"""
        streak = self._flex_fail_streak
        base = FLEX_BACKOFF_LADDER_S[min(streak, len(FLEX_BACKOFF_LADDER_S) - 1)]
        window = base * _flex_backoff_scale()
        self._flex_fail_streak = streak + 1
        self._flex_retry_at = time.monotonic() + window
        return window

    def _note_flex_ok(self) -> None:
        """flex 成功：退避复位，下次立刻按半价走。"""
        self._flex_fail_streak = 0
        self._flex_retry_at = None

    def _responses_unsupported(self, *, stream: bool) -> HTTPException:
        """``/v1/responses`` 目前不支持：Gemini 上游没有 Responses 形状。

        折叠成 chat 再包回 Responses 需要额外实测（thought / functionCall 的
        事件语义），没做完之前明确 501，让客户端改走 openai 或 anthropic 入口，
        而不是返回一个语义不对的半成品。
        """
        return HTTPException(status_code=501, detail={"error": {
            "message": "aistudio 暂不支持 /v1/responses；请改用 "
                       "/v1/chat/completions（openai）或 /v1/messages（anthropic）",
            # 流式请求在这里还没往上游发任何东西，开不开 stream 都一样是 JSON 501；
            # 带上请求的 stream 值只是为了让客户端日志能对上它的原始请求。
            "requested_stream": bool(stream),
            "type": "not_implemented",
        }})

    @property
    def _base(self) -> str:
        return resolve_base_url()

    @property
    def _api_version(self) -> str:
        # 目前只有 v1beta 提供 gemini-4-*；留成属性便于以后切换。
        return "v1beta"

    def _resolve_proxy_target(self) -> str:
        """本通道该用哪种代理：``auto`` / ``env`` / URL / ``""``（直连）。

        优先级：``AISTUDIO_PROXY`` 环境变量 > ``settings.json`` 的
        ``provider_proxy.aistudio`` > 默认 ``auto``。

        默认 ``auto`` 是刻意的：加速器会换端口（7897→7890）、也可能跑 TUN
        模式（根本没有本地端口），写死一个地址必然在某个形态下失效。``auto``
        探测不到端口时退化为直连，TUN 模式正好走隧道。
        """
        raw = os.environ.get("AISTUDIO_PROXY", "").strip()
        if raw:
            normalized = core_net.normalize_proxy_url(raw)
            if normalized:
                return normalized
            # ``direct`` / ``none`` / ``off`` / ``0`` 都被归一成空串，但在**环境
            # 变量**里它是用户明确要求「直连」，不能当成「没配」再回落到 auto。
            # ``proxy_unavailable`` 的文案就让人设 `AISTUDIO_PROXY=direct` 走
            # TUN 隧道——照做却被静默忽略，等于把人指进同一个坑。
            if raw.lower() in ("direct", "none", "off", "0", "false", "no"):
                return ""
        configured = core_net.provider_proxy("aistudio")
        if configured:
            return configured
        return core_net._PROXY_AUTO

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._proxy_mode = self._resolve_proxy_target()
            self._client = httpx.AsyncClient(
                timeout=_TIMEOUT,
                **core_net.resolve_proxy_kwargs(self._proxy_mode),
            )
        return self._client

    def health(self) -> dict[str, Any]:
        key = resolve_api_key()
        return {
            "id": self.id,
            "name": self.name,
            "configured": bool(key),
            "key_fingerprint": key_fingerprint(key),
            "base_url": self._base,
            "proxy_mode": self._proxy_mode or self._resolve_proxy_target(),
            "service_tier": _resolve_service_tier({}) or "",
            # 仅用于 /ui/health 展示；隐式缓存无需开关，命中情况看 usage.cached_tokens
            "cheap_mode": {
                "service_tier": _resolve_service_tier({}) or "",
                "default_reasoning": os.environ.get("AISTUDIO_DEFAULT_REASONING", "").strip().lower(),
            },
            "models": [f"{self.id}/{m['id']}" for m in self._models],
        }

    def quota(self) -> dict[str, Any] | None:
        """报**本地累计花费**——AI Studio 没有公开的余额查询接口。

        为什么不是 None：``None`` 在 /ui 是「这个通道没有额度概念」，卡片会整个
        消失，用户就完全看不到这条通道花了多少钱。而按次计费的通道，用户最关心
        的恰恰是「花了多少」。

        这里只能给**估算**，不是账单：
        - 上游没有余额/流水 API（试过 countTokens 之外没有可查项）；
        - 累计值来自本进程写下的 ``cost_usd`` 之和，重启归零、也不含其它客户端
          直接用同一个 key 的花费。

        **形状**（与 DeepSeek 钱包条目同口径，前端 ``benefits_quota.js`` 的
        ``unit === 'currency'`` 分支）：
        - ``remaining`` 必须是**数字**（美元金额），不能是 ``$0.0000`` 这种字符串——
          前端 ``hasNums`` 只判非空、但 ``currencyOnly`` 还要求 ``Number.isFinite``，
          字符串会被当说明条而不是数字，整条变灰/消失；
        - **不给 total**：没有「总量分母」，填了会让界面显示编的「已用 N%」；
        - **不给 total 意味着 ``_quota_low`` 不会报余额告急**——恰好合适。
        - 没有记录时返回**说明条**（``remaining`` 是字符串）而不是 ``0``：前端
          ``quotaSpent`` 会把数字 ``remaining <= 0`` 判成「已用完」收进折叠区、
          标题行挂「无剩余额度」徽标——「还没记录」不是「用完了」。字符串
          ``remaining`` 走 ``noticeText`` 说明条分支，卡片正常展开、不消失。
        """
        total = _load_spend_total()
        if total is None:
            return {
                "items": [{
                    "label": "本机累计花费（估算）",
                    "unit": "currency",
                    "remaining": "暂无记录（AI Studio 无余额接口，按次计费；花费以控制台账单为准）",
                    "note": "AI Studio 无余额接口；本机累计花费估算从第一次请求后开始显示",
                }],
            }
        return {
            "items": [{
                "label": "本机累计花费（估算）",
                "unit": "currency",
                "remaining": round(total, 4),
                "note": "AI Studio 无余额接口；重启归零，不含其它客户端直连花费",
            }],
        }

    async def refresh_models(self, force: bool = False) -> list[dict[str, Any]]:
        """从 ``GET /v1beta/models`` 刷新目录，保留 ``gemini-4-*`` 与 ``gemini-3-*``
        且可生成文本的条目。

        过滤口径：``generateContent`` 必须支持；模型名匹配 ``gemini-4-`` 或
        ``gemini-3-`` 前缀（4 系与 3 系都在计费通道上，3 系里如 Gemini 3 Flash
        Preview 有免费档但同样按官方价目计费，估算不区分）。排序：``DEFAULT_MODELS``
        里用户指定的三个 Gemini 4 优先，其余保持上游顺序。

        刷新失败抛 ``RuntimeError`` 并保留旧表——管理页会把它转成可读错误，
        不会把目录清空成空表（deepseek 同款约定）。

        **返回 ``list[dict]``（与 ``models()`` 同形状、已带 ``aistudio/`` 前缀）**，
        不是模型 id 字符串列表：``/ui/api/models/refresh`` 的 ``after`` 集合按
        ``m["id"]`` 读，返回 ``list[str]`` 会 AttributeError 500。
        """
        del force
        self.ensure_auth()
        client = await self._get_client()
        try:
            resp = await client.get(
                f"{self._base}/{self._api_version}/models",
                params={"pageSize": 200},
                headers=auth_headers(resolve_api_key()),
            )
        except httpx.HTTPError as exc:
            raise RuntimeError(f"aistudio 模型目录请求失败: {type(exc).__name__}") from exc
        if resp.status_code >= 400:
            await resp.aread()
            raise RuntimeError(f"aistudio 模型目录 HTTP {resp.status_code}")
        payload = resp.json()
        entries = payload.get("models") if isinstance(payload, dict) else None
        if not isinstance(entries, list) or not entries:
            raise RuntimeError("aistudio 模型目录响应为空")

        found: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "")
            mid = name.removeprefix("models/")
            if not (mid.startswith("gemini-4-") or mid.startswith("gemini-3-")):
                continue
            methods = entry.get("supportedGenerationMethods") or []
            if "generateContent" not in methods:
                continue
            found.append({
                "id": mid,
                "name": entry.get("displayName") or mid,
                "description": entry.get("description") or mid,
                "context_window": entry.get("inputTokenLimit"),
                "max_input": entry.get("inputTokenLimit"),
                "max_output": entry.get("outputTokenLimit"),
                "tool_call": True,
                "reasoning": bool(entry.get("thinking")),
                "thinking": bool(entry.get("thinking")),
                "input_modalities": ["text"],
            })
        if not found:
            raise RuntimeError("aistudio 模型目录里没有 gemini-4-*/gemini-3-* 可用条目")
        # 用户指定的三个排前面，其余按上游顺序追加。
        priority = {mid: i for i, mid in enumerate(DEFAULT_MODELS)}
        found.sort(key=lambda m: priority.get(m["id"], len(priority)))
        self._models = found
        return list(self.models())
