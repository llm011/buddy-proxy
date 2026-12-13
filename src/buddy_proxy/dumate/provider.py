"""百度搭子（DuMate）provider。

直连本机 DuMate.app 内置的本地 OpenAI 兼容代理（见 ``dumate/discovery.py``），
把请求原样透传给上游 ``dumate-svc.baidu.com`` 网关，无需云端 token。

协议与路由（与 zcode/doubao provider 的多协议约定一致）：
- openai（/v1/chat/completions）→ 透传本地代理，SSE/JSON 原样回传；
- responses（/v1/responses）→ 经通用链路（responses_adapter 转成 chat 后
  落到 openai 路径）；
- anthropic（/v1/messages）→ 网关只认 OpenAI chat 形状，路由层已把 anthropic
  请求体转成 chat 传进来；这里把 OpenAI 响应包一层转回 anthropic（流式经
  ``_to_anthropic_stream`` / 非流式经 ``chat_completion_to_anthropic_message``，
  kimi/mimo 同款），Claude Code 等 /v1/messages 客户端可直接使用。

模型：上游至今没有任何可用的模型目录接口（``/v1/model/list-all`` 在个人版没注册，
``/config/providers`` 只有静态两条），模型名只能逐个实测（见下方 ``_MODELS``
的注释）。同一底座的别名合并成实名一个条目，用响应头
``x-dumate-gw-realmodel`` 核对真实路由目标。

额度：桌面端「积分」面板同口径走 bceConsole
``GET /api/dumate/points/quota_overview``（数字余额 + 积分包明细）；本地代理的
``/api/dumate/points/remaining`` 只回布尔、作为未登录兜底。
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, AsyncIterator, Sequence

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from buddy_proxy.core.send_trace import note_send
from ..providers.base import BaseProvider
from ..core.errors import describe_exception
from . import discovery

log = logging.getLogger(__name__)

_TIMEOUT = httpx.Timeout(connect=10.0, read=600.0, write=60.0, pool=10.0)

# 上游实测可用的模型名（2026-11-01 对 DuMate 1.0.88 逐个试确认，非照抄 App 配置）。
# id 一律小写，与全站 models_config.json 命名一致，便于 forward_chat 的
# 「自动匹配 provider.models()」命中本通道，不至于让请求漏到 codebuddy 兜底。
# - kimi-k3 / qwen3.8-max / deepseek-v4-pro：直连具体模型。
#
# 同一底座的别名只保留实名一个条目（用户 2026-11-01：背后自己去对应就行）。
# 判据是响应头 ``x-dumate-gw-realmodel``——它给出网关实际路由到的模型。
# 2026-11-01 实测下面五个名字全是同一个底座：
#   dm-auto-model/text.L0、model-text、model-mm、model-gui-use、deepseek-v4.1-flash
#     → deepseek-v4.1-flash-low-latency
# 所以它们不各占一条，只留 ``deepseek-v4.1-flash``；``text.L0`` 的「智能路由」
# 只是 App 侧说法，网关记账与路由目标都一样，没必要当独立模型发布。
# 其余：``glm-5`` → glm-5.2（已按用户要求不收）。
#
# 2026-11-11 复测：``deepseek-v4.1-flash`` **已下线**（网关回
# ``model ... does not exist. api not registered``），已从表里移除。
# 同时按 codebuddy 的 25 个模型名全量重扫，**没有新增可用模型**
# （glm-* / hy* / kimi-k2.* / mimo-* / minimax-* / space-bunny / step-* /
# qwen3.8-flash 全部 404），所以现在只剩三条。
#
# 同日复测已失效/未开通：deepseek-v4.1、deepseek-v4-flash、glm-4.9/5.1/5.2/5.3、
# kimi-k2.5/2.7、qwen3.5-235b-a22b、qwen3-max 均 404 invalid_model；ernie-* 全系 404。
# 不要试图用 ``/v1/model/list-all`` 拉目录：那是 main-server 的 /v1 全局面，
# 本机个人版根本没注册（本机任意 /v1 路径都 404 page not found），云端
# ``/gateway/apis/v1/models`` 要的是百炼式 API Key（relay 在进程内注入，拿不到）。
# opencode 的 ``/config/providers`` 只有 static 两条，拿它刷新会把表缩到 2 条。
# 上游至今没有可用的模型目录接口，新模型只能实测。
# 2026-11-17 复测（DuMate 1.0.92.512，对全部已配 model_order 国产模型及主流名逐个探测）：
# - **新增可用 ``qwen4-max``**：实测 ``x-dumate-gw-realmodel: qwen4-max``，支持
#   ``reasoning_content`` 与 ``tool_calls``；100k input 实测约 2.61 积分（与
#   ``deepseek-v4-pro`` 的 ~2.60 积分/100k 同档，远低于 ``qwen3.8-max`` ~63.3
#   与 ``kimi-k3`` ~124.2 积分/100k）。
# - **上下文与输出上限（2026-11-19 实测，不是 App 自带 opencode.json 的 192k/128k）**：
#   ``192000/128000`` 只是 App 里默认 glm-5 条目的标注，与本通道模型无关。
#   实测输入：qwen4-max 成功发过 ~60 万 token（计 15.6 积分）；deepseek-v4-pro 同样
#   63 万 token 成功。超限由上游直接 400、不计费，报错里带出确切上限：
#     qwen4-max / qwen3.8-max  ``Range of input length should be [1, 983616]``
#     deepseek-v4-pro          ``input token limit is 1000000``
#     kimi-k3                  ``exceeded model token limit: 1048576``（原文未说明是否含输出）
#   输出（max_tokens）实测：qwen4-max ≥1,000,000 不拒；deepseek-v4-pro 上限 393,216
#   （``range is [1, 393216]``）；qwen3.8-max 上限 131,072（``[1, 131072]``）；
#   kimi-k3 ≥1,000,000 不拒。这两个只测到 100 万都没被拒、**不是真实上限**，
#   表里 max_output 用 262144 作展示值（偏保守，不代表网关只允许这么多）。
#   **没有额外的「放开上下文」参数**：上限由网关按模型
#   固定，请求里不存在能抬高它的字段，超出只能分段或换模型。
#   ⚠ 上限是网关当时的行为，不是承诺值；真遇到 400 以报错里的数字为准。
# - 其余候选（glm-5.3* / kimi-k3.1-pro / mimo-v2.6* / minimax-m3.1* /
#   step-5-preview / qwen3.8-flash / doubao-seed-* / ernie-*）仍全 404。
# - ``deepseek-v4.1-flash`` 直连名仍 404，仅内部别名 ``model-text`` / ``glm-5`` /
#   ``dm-auto-model/text.L0`` 等实际路由到 ``deepseek-v4.1-flash-low-latency-1017``。
_MODELS: dict[str, dict[str, Any]] = {
    # 同档模型只保留最新款（用户 2026-10-05：有新模型旧模型就不配上）。
    # 展示名（description）在管理页「名称」列整列显示，长句会折行；别名等
    # 细节留在本模块注释里，这里只给一行短文案。
    "kimi-k3": {
        "name": "Kimi K3",
        "desc": "Moonshot Kimi K3（DuMate 直连）",
        "reasoning": True,
        "tool_call": True,
        "max_input": 1048576,
        "max_output": 262144,
    },
    "qwen4-max": {
        "name": "Qwen4-Max",
        "desc": "通义千问 4 Max（DuMate 直连）",
        "reasoning": True,
        "tool_call": True,
        "max_input": 983616,
        "max_output": 262144,
    },
    "qwen3.8-max": {
        "name": "Qwen3.8-Max",
        "desc": "通义千问 3.8 Max（DuMate 直连）",
        "reasoning": True,
        "tool_call": True,
        "max_input": 983616,
        "max_output": 131072,
    },
    "deepseek-v4-pro": {
        "name": "DeepSeek V4 Pro",
        "desc": "DeepSeek V4 Pro 重推理档（DuMate 直连）",
        "reasoning": True,
        "tool_call": True,
        "max_input": 1000000,
        "max_output": 393216,
    },
}


class DumateProvider(BaseProvider):
    id = "dumate"
    name = "百度搭子 (DuMate 本地代理)"
    supports_checkin = True  # 每日签到（bceConsole 通道，自动打卡循环消费）

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        # 上次成功发现/探测的端点（health 展示用，不做强缓存——key 每次
        # App 重启都轮换，缓存了反而会拿旧 key 打新进程）。
        self._last_ep: discovery.DumateEndpoint | None = None

    # ------------------------------------------------------------------
    # BaseProvider 接口
    # ------------------------------------------------------------------

    def models(self) -> Sequence[dict[str, Any]]:
        return [
            {
                "id": mid,
                "object": "model",
                "created": 0,
                "owned_by": self.id,
                "name": spec["name"],
                "description": spec["desc"],
                "reasoning": spec["reasoning"],
                "tool_call": spec.get("tool_call", False),
                # 逐模型实测上限（见 _MODELS 上方注释）；不再用 App 自带
                # opencode.json 的 192k/128k——那是 glm-5 条目的默认标注。
                "max_input": spec["max_input"],
                "max_output": spec["max_output"],
            }
            for mid, spec in _MODELS.items()
        ]

    def ensure_auth(self) -> None:
        """确保 DuMate 本地代理可用；失败抛 401/503 带可操作提示。

        与 doubao 一样，这里做**软检查**（只发现、不发请求），真正的连通性由
        ``forward`` 发首个字节前的探测确认，避免在同步 ensure_auth 里阻塞。
        """
        ep = discovery.discover()
        if ep is None:
            # 发现不到不代表不可用：只要本机装了 App 且已登录，``forward`` 会
            # 自己拉起独立实例（用户 2026-11-01：不该必须开着桌面端）。此刻
            # **不能**在同步 ensure_auth 里阻塞 spawn，所以放行，把真正的拉起
            # 与失败提示留给 async 的 forward。只有「确实无从拉起」（未装 /
            # 未登录）才在这里 401。判据统一走 ``discovery.can_auto_start``
            # ——面板 hint 与这里各写一份条件的话，迟早会一个说「会自动拉起」、
            # 另一个却 401。
            if discovery.can_auto_start():
                return
            state = discovery.describe_state()
            raise HTTPException(
                status_code=401,
                detail={
                    "error": {
                        "message": (
                            "dumate 通道不可用：" + (state.get("hint") or "未找到运行中的 DuMate 本地代理")
                        ),
                        "type": "authentication_error",
                        "hint": state.get("hint", ""),
                        "installed": state.get("installed", False),
                    }
                },
            )
        self._last_ep = ep

    async def forward(
        self,
        body: dict[str, Any],
        protocol: str,
        original: dict[str, Any] | None = None,
    ) -> StreamingResponse | JSONResponse:
        if protocol == "anthropic":
            # DuMate 网关只认 OpenAI chat 形状，但路由层已把 anthropic 请求
            # 转成 chat body 传进来——这里按 kimi/mimo 同款把 OpenAI 响应
            # 包一层转回 anthropic（流式 / 非流式都支持），Claude Code 等
            # /v1/messages 客户端即可直接使用。
            pass

        ep = discovery.discover()
        if ep is None:
            # App 没在跑 → 兜底自己拉起一个独立的 dumate-main-server（用户
            # 2026-11-01：不该为了跑代理而必须开着桌面端）。spawn 会阻塞约
            # 1s（等 /health），但这里已是 async 上下文、且转发本就是长任务，
            # 放这儿安全（ensure_auth 是同步调用、不能阻塞，故留在这儿）。
            from . import standalone

            if discovery.can_auto_start():
                spawned = await asyncio.to_thread(standalone.ensure_running)
                if spawned and not spawned.get("ok"):
                    self._last_ep = None
                    raise HTTPException(
                        status_code=503,
                        detail={"error": {
                            "message": "dumate 独立代理拉起失败：" + spawned.get("reason", ""),
                            "type": "upstream_unavailable",
                        }},
                    )
                # spawned 为 None 表示「发现到已有实例可复用」（可能是并发请求
                # 先我们一步拉起的）——无论哪种都重新 discover 一次拿到端点。
                ep = discovery.discover()
        if ep is None:
            # 仍发现不到（本机未装 App / 未登录 / 拉起失败）：清残留端点给提示
            self._last_ep = None
            state = discovery.describe_state()
            raise HTTPException(
                status_code=503,
                detail={
                    "error": {
                        "message": "dumate 本地代理不可达：" + (state.get("hint") or "DuMate 未运行"),
                        "type": "upstream_unavailable",
                    }
                },
            )
        self._last_ep = ep

        stream = bool(body.get("stream", False))
        # 剥掉下划线开头字段（内部保留键），模型名原样透传上游（可用实名见
        # _MODELS；网关会自行把别名解析成真实模型）
        upstream_body = {k: v for k, v in body.items() if not k.startswith("_")}
        headers = {
            **ep.headers(),
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if stream else "application/json",
        }

        client = await self._get_client()
        try:
            # 流式必须 send(stream=True) 而不是 post()：``await client.post`` 会
            # 把整个响应体读完才返回（httpx 默认 read 模式），导致首字节被推迟到
            # 上游生成结束——实测 kimi-k3 首 token 从 3s 拖成 11s、整条流只有 1 个
            # chunk（客户端看到「憋很久再一次性倒出」）。非流式仍走 read 模式，
            # 后面直接 resp.json() 不受影响。
            if stream:
                request = client.build_request(
                    "POST", ep.chat_url(), json=upstream_body, headers=headers)
                note_send()
                resp = await client.send(request, stream=True)
            else:
                note_send()
                resp = await client.post(ep.chat_url(), json=upstream_body, headers=headers)
        except httpx.TimeoutException as exc:
            log.warning("dumate upstream timeout: %s", describe_exception(exc))
            raise HTTPException(status_code=504, detail={
                "error": {"message": "dumate upstream timeout", "type": "timeout"}
            }) from exc
        except httpx.HTTPError as exc:
            log.warning("dumate upstream error: %s", describe_exception(exc))
            raise HTTPException(status_code=502, detail={
                "error": {"message": "dumate upstream error", "type": "bad_gateway"}
            }) from exc

        if resp.status_code >= 400:
            if stream:
                # 先把错误体读完再关流：aclose() 会丢弃未读 body，之后拿不到上游
                # 真实错误（复用 zcode 同套防坑；dumate 上游是同一类 Go 网关）。
                await resp.aread()
            try:
                return _upstream_error_response(resp)
            finally:
                await resp.aclose()

        if stream:
            if protocol == "anthropic":
                return StreamingResponse(
                    _to_anthropic_stream(resp, str(body.get("model") or "")),
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "Connection": "close"},
                )
            return StreamingResponse(
                _pass_through_stream(resp),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "Connection": "close"},
            )
        try:
            payload = resp.json()
        except Exception as exc:
            raise HTTPException(status_code=502, detail={
                "error": {"message": "dumate upstream returned non-JSON", "type": "bad_gateway"}
            }) from exc
        if protocol == "anthropic":
            from ..protocols.anthropic_adapter import chat_completion_to_anthropic_message

            payload = chat_completion_to_anthropic_message(payload, original)
        return JSONResponse(content=payload)

    def health(self) -> dict[str, Any]:
        state = discovery.describe_state()
        out: dict[str, Any] = {"id": self.id, "name": self.name, **state}
        if self._last_ep is not None and state.get("ready"):
            out["base_url"] = self._last_ep.base_url
        return out

    # ------------------------------------------------------------------
    # 额度：/ui 管理页消费（同步 httpx，调用方经 asyncio.to_thread 包装）
    # ------------------------------------------------------------------

    def quota(self) -> dict[str, Any] | None:
        """查 DuMate 积分余额（数字，照 antigravity 进度条语义）。

        桌面端「积分」面板同口径：``GET /api/dumate/points/quota_overview``
        （bceConsole cookie 通道，非本地代理；实测抓包 2026-10-05）。返回
        used/total/remaining（积分单位）+ percent（已用%）。未登录 / App 未装 /
        查询失败时退回本地代理的布尔 ``hasRemainingPoints`` 翻译成的百分制条目，
        至少别让面板空着；百分制 unit 标 ``"percent"``，数字条目标 ``"points"``。

        **两条链路都不依赖 ``dumate-main-server`` 在不在跑**（用户 2026-11-02
        报障）：额度主链路走 bceConsole cookie + 公网 HTTPS，与本地进程无关；
        兜底链路才需要本地进程，而它也能自己拉起（见下）。关了桌面端不该让
        额度区整块消失。
        """
        from . import checkin as dumate_checkin

        # 优先：bceConsole 数字余额（quota_overview）
        q = dumate_checkin.fetch_quota_overview(timeout=10.0)
        if q is not None:
            remaining = q["remaining_points"]
            total = q["total_points"]
            used = q["used_points"]
            # 「订阅积分」= quota_overview 的 totalPoints（subscription 付费主池 +
            # incremental 赠送包的**合计**）。它本身**就是下面各包的总和**，所以
            # 标 ``head_only``：只供标题行「剩 X / Y」的数字，不进明细列表、也
            # 不参与前端相加（Trae「总额度」同款处理）。
            #
            # 早先没标 head_only 又声明了 sum_items，前端把这条汇总行和它下面的
            # 每个包**一起相加**——标题行直接翻倍（用户 2026-11-01 报障：界面
            # 33,037 而线上只有 16,286，恰好差一倍）。
            items = [{
                "label": "订阅积分",
                "used": round(used, 2),
                "total": round(total, 2),
                "remaining": round(remaining, 2),
                "percent": round(used / total * 100, 2) if total > 0 else 0.0,
                "reset_ts": None,
                "expire_ts": None,
                "unit": "points",
                "head_only": True,
            }]
            # 展开各池明细：subscription 付费主池（plan_pro 等，按 packageType 命名）
            # + incremental 赠送包（login_bonus 等，按 source 命名）。都有过期时间。
            for p in q.get("packages") or []:
                exp = p.get("expire_ts")
                ptype = p.get("package_type") or ""
                src = p.get("source") or "grant"
                # 付费主池标「订阅套餐（plan_pro）」，赠送包标「积分包（login_bonus）」
                label = (f"订阅套餐（{ptype}）" if ptype == "plan_pro"
                         else f"积分包（{src}）" if src == "login_bonus"
                         else f"积分池（{ptype or src}）")
                items.append({
                    "label": label,
                    "used": round(p["used_points"], 2),
                    "total": round(p["total_points"], 2),
                    "remaining": round(max(p["total_points"] - p["used_points"], 0.0), 2),
                    "percent": (round(p["used_points"] / p["total_points"] * 100, 2)
                                if p["total_points"] > 0 else 0.0),
                    "reset_ts": None,
                    "expire_ts": exp,
                    "unit": "points",
                })
            # **不给 sum_items**（与 Trae 同款）：汇总行已是各包合计，前端标题行
            # 走非 sum_items 分支「取第一条有数的」正好取到它，不加下面各包。
            # 早先同时给了 sum_items，前端（和 benefits.py 的低额度横幅）sum_items
            # 分支把汇总行 + 每个包一起相加，标题行直接翻倍（用户 2026-11-01 报障：
            # 界面 33,037 而线上只有 16,286，差一倍）。
            return {"items": items, "level": "百度搭子"}

        # 兜底：本地代理布尔态 → 百分制（保持原有「至少显示有/无」的行为）
        ep = discovery.discover()
        if ep is None:
            # 首次打开面板时桌面端没开、独立实例也还没被转发拉起——这里顺手拉
            # 一个（约 1s，本函数本就在 thread 里跑）。不拉的话面板会把「进程
            # 没起来」说成额度查询失败，而用户点开额度卡根本不会触发转发（用户
            # 2026-11-02 报障：没开 App 时额度区只有一句「App 未运行」）。
            if discovery.can_auto_start():
                from . import standalone

                try:
                    standalone.ensure_running()
                except Exception:  # noqa: BLE001 - 拉起失败按不可达处理，别掩盖成别的错
                    log.debug("dumate quota ensure_running failed", exc_info=True)
                ep = discovery.discover()
        if ep is None:
            raise RuntimeError("dumate 本地代理不可达（独立实例拉不起来）")
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.get(ep.points_url(), headers=ep.headers())
        except httpx.HTTPError as exc:
            raise RuntimeError(f"dumate 额度查询失败: {describe_exception(exc)}") from exc
        if resp.status_code != 200:
            raise RuntimeError(f"dumate 额度查询 HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise RuntimeError("dumate 额度返回非 JSON") from exc

        has = bool(data.get("hasRemainingPoints"))
        return {
            "items": [
                {
                    "label": "可用额度",
                    "used": 0 if has else 100,
                    "total": 100,
                    "remaining": 100 if has else 0,
                    "percent": 0.0 if has else 100.0,
                    # 布尔态额度：没有「周期性重置」概念，也不做到期告警
                    "reset_ts": None,
                    "expire_ts": None,
                    "unit": "percent",
                }
            ],
            "level": "百度搭子",
        }

    # ------------------------------------------------------------------
    # 签到（/ui 自动打卡循环消费；同步 httpx，调用方经 asyncio.to_thread 包装）
    # ------------------------------------------------------------------

    def checkin_status(self) -> dict[str, Any] | None:
        """今日签到状态。

        查询走 bceConsole cookie（``dumate/checkin.fetch_checkin_status``）——
        这条链路**依赖本机 DuMate 的登录态**（``~/Library/Application Support/
        qianfan-desktop-app`` 里的 ``.cookie-key`` + ``auth.json``）。所以查不到
        有两种截然不同的原因，必须分开说：

        - **本机未登录 / App 没装**：上一条签到是**另一台机器**打的，本机这份
          cookie 根本不存在。上游 ``hasIssued`` 是「这个登录态今天领没领」的
          口径，别的机器领过不影响本机 cookie——若这里直接回 ``None``，面板会
          把它渲染成「未签到」+ 可点的「立即打卡」，看起来像今天还没打
          （用户实测报障：另一台已自动签到，本机却显示未打卡）。
        - **网络 / 上游失败**：同理不能谎报「未签到」。

        两种情况都返回带 ``query_failed`` 的失败结构（与 codebuddy/trae 一致，
        见 ``benefits._is_failure``）：面板显示「状态未知」而不是「未签到」，
        ``benefits`` 也会用短 TTL 缓存、网络恢复后自愈。**不返回裸 ``None``**
        ——裸 ``None`` 在 ``snapshot`` 里等于「没有状态」，会静默退化成
        「未签到」的可点状态，正是这次报障的成因。
        """
        from . import checkin as dumate_checkin

        status = dumate_checkin.fetch_checkin_status()
        if isinstance(status, dict):
            return status
        # 区分「本机根本没有登录态」与「有登录态但查询失败」——前者给用户
        # 可操作提示（去装/登录另一台机？本机装 App），后者是临时网络问题。
        if dumate_checkin.resolve_bceconsole_auth() is None:
            msg = "本机无 DuMate 登录态（未安装/未登录），签到状态未知——若在别的机器打过卡，本机不会同步"
        else:
            msg = "DuMate 签到状态查询失败（网络或上游异常）"
        return {
            "checked_in": False,
            "claimable": False,
            "inactive": False,
            "query_failed": True,
            "message": msg,
        }

    def checkin_claim(self) -> dict[str, Any] | None:
        from . import checkin as dumate_checkin

        return dumate_checkin.claim_checkin()

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=_TIMEOUT)
        return self._client


async def _pass_through_stream(resp: httpx.Response) -> AsyncIterator[bytes]:
    """把上游 SSE/字节流原样泵给客户端；结束后确保连接释放。"""
    try:
        async for chunk in resp.aiter_bytes():
            if chunk:
                yield chunk
    finally:
        await resp.aclose()


async def _to_anthropic_stream(resp: httpx.Response, model: str) -> AsyncIterator[str]:
    """上游 OpenAI SSE → Anthropic 事件流（``/v1/messages`` 客户端要的形状）。

    实现已上移到 ``protocols.anthropic_adapter.sse_to_anthropic_stream``——
    ark 等同形态通道与这里共用同一份事件机，不许各写一套。保留本名是因为
    它仍是被 provider 内部调用与测试引用的接缝名。
    """
    from ..protocols.anthropic_adapter import sse_to_anthropic_stream

    async for event in sse_to_anthropic_stream(resp, model):
        yield event


def _upstream_error_response(resp: httpx.Response) -> JSONResponse:
    """把上游错误转成客户端错误响应（透传状态码与错误体）。"""
    try:
        payload = resp.json()
    except Exception:
        payload = {"error": {"message": resp.text[:500], "type": "upstream_error"}}
    return JSONResponse(status_code=resp.status_code, content=payload)
