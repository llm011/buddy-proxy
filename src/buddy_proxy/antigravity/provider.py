"""Antigravity provider —— cloudcode-pa 免费通道转发。

上游是 Gemini 原生协议的 antigravity 包装（``/v1internal:streamGenerateContent
?alt=sse``，envelope 见 convert.py），请求/响应双向转换的骨架与 gemini 通道
同款；差异：

- 多账号 failover：按登录顺序主备降级（见 failover.py），429/403/凭据失效
  冷却当前账号换下一个；首个语义事件到达后绝不重放（防重复计费）。
- 端点 fallback：daily-cloudcode-pa 优先、cloudcode-pa 兜底，请求级网络错误
  /5xx/404 才换端点（4xx 业务错误换端点没意义）。
- reasoning_effort 自动映射成 gemini 3 系模型名的 effort 后缀。
- quota：上游有 ``fetchAvailableModels``（带各模型剩余比例与重置时间），
  可画真进度条；拿不到时退化为静态说明（与 gemini 同策略）。

认证：OAuth（buddy login antigravity，支持多账号），access_token 过期自动刷新。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable, Sequence

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from buddy_proxy.core.send_trace import note_send
from ..providers.base import BaseProvider
from ..core.account_store import quota_epoch_from
from ..core import load_balance as lb_mod
from ..core import net as core_net
from ..core.metrics import ACCOUNT_META
from ..core.model_defaults import Effort, effort_levels

from ..gemini.convert import gemini_response_to_chat
from . import empty_health, failover
from .convert import apply_effort_suffix, chat_to_antigravity_request
from .quota_items import quota_items_from
# 运行时被 quota_flow 引用（测试 patch 的就是这个模块属性）。
import httpx  # noqa: F401
from .credentials import ensure_account_token  # noqa: F401

from . import quota_flow
# 常量与线程池搬到了 quota_flow / 调用方共用；这里普通导入 re-export，
# 测试与其它模块按旧路径（provider._TIMEOUT …）取用。
from .quota_flow import (  # noqa: F401
    _CREDIT_PROBE_EVERY,
    _CREDIT_PROBE_TIMEOUT_S,
    _PROVIDER_ID,
    _QUOTA_NOTE,
    _QUOTA_ROUND_DEADLINE_S,
    _TIMEOUT,
    _TIMEOUT_NONSTREAM,
    _TIMEOUT_STREAM,
    ENDPOINTS,
    _quota_executor,
    _quota_failure_notice,
)
from .quota_pools import (  # noqa: F401  普通导入：测试按旧路径 import
    _ROLLING_5H_MAX_GAP_S,
    _WEEKLY_WINDOW_MIN_GAP_S,
    _exact_pools,
    _iso_to_epoch,
    _quota_pool_suffix,
    _quota_window_kind,
)
from .rate_limit import AccountLease, AccountRateLimiter, _env_int
from .stream_support import (  # noqa: F401  普通导入：测试按旧路径 import
    _Gate,
    _ReplayStream,
    _drain_and_close,
    _error_detail,
    _error_detail_with_extras,
    _error_info_from_response,
)
from .credentials import (
    AuthError,
    ensure_account_token,
    has_cred,
    list_accounts,
    load_account_cred,
)
from .model_catalog import (
    DEFAULT_MODELS,
    MODELS,
    _EFFORTS,
    _MODELS_JSON,
    _MODEL_BY_ID,
    BLOCKED_PREFIXES,
    _load_models as _load_catalog_models,
    _default_effort,
    _group_for_model,
    _merge_efforts,
    _resolve_local_for_base,
    _is_blocked_base,
    _is_public_upstream_model,
    _split_effort_suffix,
    _strip_effort_suffix,
)
from .fingerprint import auth_headers as _auth_headers  # 供 _gate_with_empty_retry 模块级使用

log = logging.getLogger(__name__)
# 这几个名字要在本模块命名空间里“活着”，测试是按旧路径 patch 的：
#   - _CREDIT_PROBE_EVERY：测试 monkeypatch 本模块属性，quota_flow 运行时再读；
#   - httpx / ensure_account_token：测试 patch 本模块属性来拦截网络。
_CREDIT_PROBE_EVERY = quota_flow._CREDIT_PROBE_EVERY  # 默认 0 = 探测停用（2026-12-07 封号事件）



#: failover 循环的**尝试期**总预算（从进循环到每次尝试开始前检查）：超时
#: 换号后最坏 90s/账号，预算防 3 个账号串成 4 分半。只挡「还没开始试」的
#: 尝试——已提交的流想跑多久跑多久（流中卡死由 read 超时管）。
_ATTEMPT_DEADLINE_S = 180.0
#: 流式首事件闸门的缓冲行上限（防异常上游无界攒内存，见 _gate_first_event）。
_GATE_BUFFER_MAX_LINES = 256
#: 上游偶发「空内容 200 流」（finishReason=MAX_TOKENS 或 n/a）：此时一个字节
#: 都没吐给客户端，同账号重发一次是安全且最有效的兜底。实测 11-21 20:11 /
#: 20:33 两次中断都是 68 万 token 热会话里偶发 n/a 空流，紧接着换 copilot
#: 吃 402 → 双通道冷却 5 分钟，整段对话被打断。重发只针对「干净空流」，
#: 读超时(timed_out)不重发（换号更快），避免把挂死账号再拖一遍 90s。
_EMPTY_RETRY_MAX = 1
#: 对齐 Hub 的 HTTP/1.1 长连接；不让 httpx 协商出另一套 ALPN/TLS 形态。
_HTTP_CLIENT_OPTIONS = {"http1": True, "http2": False}

def _load_models() -> list[dict[str, Any]]:
    """兼容旧导入路径；实际目录逻辑已拆到 ``model_catalog``。"""
    return _load_catalog_models(_MODELS_JSON)




def _run_sync(factory):
    """协程工厂 → 独立事件循环执行（/ui 线程安全，见 mimo/provider._run_sync）。"""
    def _runner():
        return asyncio.run(factory())

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return _runner()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(_runner).result(timeout=30)


def _upstream_error_response(resp: httpx.Response) -> JSONResponse:
    try:
        payload = resp.json()
    except Exception:
        payload = {"error": {"message": resp.text[:500], "type": "upstream_error"}}
    return JSONResponse(status_code=resp.status_code, content=payload)


class _UpstreamUnavailable(RuntimeError):
    """两个 endpoint 都没给出 HTTP 响应（超时/网络错）。

    过去这里直接抛 HTTPException(504/502)，会**打断整个账号 failover 循环**
    ——客户端按 read 超时干等后收一只写死状态的错误，哪怕后面还有两个健康
    账号。改为抛本异常由 forward 循环捕获：短冷却当前账号、换下一个重试。
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class AntigravityProvider(BaseProvider):
    #: /v1/models 里模型前缀即 ``antigravity/gemini-4-hydrogen``。
    id = "antigravity"
    name = "Antigravity (Gemini/Claude/GPT free tier)"

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        #: 积分探测专用的长连接 client（见 _fetch_watermark）。
        self._probe_client: httpx.AsyncClient | None = None
        #: 采样探测的按账号计数器：攒够 ``_CREDIT_PROBE_EVERY`` 条才真查一次。
        #: 见 :meth:`_should_probe`——每条都探会让上游看到两倍调用量。
        self._probe_since: dict[str, int] = {}
        #: 空流重发专用 client（见 _fresh_client）。与 _client 分开是刻意的：
        #: 空流最可疑的成因是复用了已被对端关掉的 keep-alive 连接，重发必须
        #: 换一条全新连接才能排除它。测试可注入 MockTransport 覆盖。
        self._retry_client: httpx.AsyncClient | None = None
        # 模块级 MODELS 只是冷启动种子。运行时目录归实例持有，刷新一个 provider
        # 不能污染其它实例（测试、多 app 同进程也不会串目录）。
        self._models: list[dict[str, Any]] = [dict(m) for m in MODELS]
        self._model_by_id: dict[str, dict[str, Any]] = {
            str(m["id"]): m for m in self._models
        }
        #: 按账号并发 + 双滑窗频控保护（超限自动排队，见 rate_limit.py）。
        self._rate_limiter = AccountRateLimiter()
        # 积分估算只需要一个「上次读数」：存在 core.credit_estimate._QUOTA_MARKS
        # （按 账号|池键），每次收尾现算池键，不缓存——少一份会和面板口径漂移的副本。

    # ---- BaseProvider 接口 ----

    def effort_defaults(self, model: str) -> Effort:
        row = self._model_by_id.get(model, {})
        levels = effort_levels(row.get("efforts"))
        return Effort(levels, row.get("default_effort"), protocols=("openai", "anthropic"))

    def models(self) -> Sequence[dict[str, Any]]:
        # context_window 必须暴露：聚合层 /v1/models 的窗口声明取 failover 链
        # 里各通道的窗口，context_guard 转发前按它预检截断。此前只回 id/描述，
        # 窗口恒为 None → 守卫完全跳过 → 超窗时上游直接 400 原样透传，客户端
        # 表现为「用着用着到一定上下文突然不能用」（2026-11-25 实测定位）。
        # models.json 用 context（输入窗口）/ max_output，统一成对外口径。
        out: list[dict[str, Any]] = []
        for m in self._models:
            entry: dict[str, Any] = {
                "id": m["id"],
                "object": "model",
                "created": 0,
                "owned_by": self.id,
                "description": str(m.get("description") or m["id"]),
            }
            # 生图模型标记（models.json 里 gemini-3.1-flash-image 标 type=image）：
            # 漏传会让 /v1/models 与媒体汇总页把它当普通对话模型——客户端不知
            # 道它返回图片，管理页也发现不了。
            if m.get("type"):
                entry["type"] = m["type"]
            ctx = m.get("context")
            if isinstance(ctx, int) and ctx > 0:
                entry["context_window"] = ctx
                entry["max_input"] = ctx
            mo = m.get("max_output")
            if isinstance(mo, int) and mo > 0:
                entry["max_output"] = mo
            out.append(entry)
        return out

    async def refresh_models(self, force: bool = False) -> list[dict[str, Any]]:
        """逐全量账号拉取上游目录，成功结果取并集并原子替换实例目录。

        ``force`` 为通用刷新接口保留；本 provider 没有 TTL 缓存，每次均强拉。
        单账号失败不阻断其余账号，但部分成功时只增不删，保留失败账号可能独有的
        上一版条目；只有全账号成功才允许确认下架。若整轮没有有效成功结果（包括
        成功响应均为空），则抛错且保留旧目录。静态表中已验证条目的路由规则与
        metadata 优先保留，新发现条目才按上游 effort 后缀推导配置。
        """
        del force
        # 冷却只影响聊天选号，不影响目录发现；否则冷却账号独有模型会被静默下架。
        accounts = list_accounts()
        if not accounts:
            raise RuntimeError("Antigravity 没有可用于刷新模型目录的账号")

        # remote base -> 按账号/响应顺序去重后的 (完整上游名, effort)
        discovered: dict[str, list[tuple[str, str | None]]] = {}
        succeeded = 0
        errors: list[str] = []
        for acct in accounts:
            try:
                data = await self._fetch_available_models(acct.id)
                upstream = data.get("models") if isinstance(data, dict) else None
                if not isinstance(upstream, dict):
                    raise ValueError("响应缺少 models dict")
            except Exception as exc:  # noqa: BLE001 - 单账号失败不阻断目录并集
                errors.append(f"{acct.id}: {exc}")
                log.warning("antigravity 模型目录刷新跳过账号 %s: %s", acct.id, exc)
                continue
            succeeded += 1
            for raw_name in upstream:
                name = str(raw_name or "").strip()
                if not _is_public_upstream_model(name):
                    continue
                base, effort = _split_effort_suffix(name)
                # 旧代/内部基名（gemini-2.5/3-flash/3.1-flash/3.5 等，见 models.json
                # 的 blocked_prefixes）：fetchAvailableModels 仍回传，不拦就会被
                # 「重新拉取」灌回 /v1/models。curated 的 verified 模型不在前缀表里。
                if _is_blocked_base(base):
                    continue
                variants = discovered.setdefault(base, [])
                if all(existing != name for existing, _ in variants):
                    variants.append((name, effort))

        if not succeeded:
            detail = "; ".join(errors) or "无账号成功"
            raise RuntimeError(f"Antigravity 模型目录刷新全部失败：{detail}")
        if not discovered:
            raise RuntimeError("Antigravity 模型目录刷新成功响应均无公开模型")

        # curated 的 verified 模型永不下架：fetchAvailableModels **不会**回传
        # claude / gpt-oss 这类条目（只给单变体，收进来会把多档并成一个
        # effort 档；实测只吐旧代 flash 变体 + gemini），全账号成功时若按上游
        # 目录下架，就会把人工校验过的好模型连同旧模型一起洗掉。故无论成功与否，
        # 先把 models.json 里 verified=true 的条目按其 upstream base 注入
        # discovered，保证它们始终留在目录里。
        for local in MODELS:
            if not local.get("verified"):
                continue
            upstream_name = str(local.get("upstream") or local.get("id") or "").strip()
            if not upstream_name:
                continue
            discovered.setdefault(_strip_effort_suffix(upstream_name), [(upstream_name, None)])

        if succeeded < len(accounts):
            # 部分账号失败时无法证明旧 id 已从所有账号下架；本轮只允许新增/更新。
            for local in self._models:
                model_id = str(local.get("id") or "").strip()
                upstream_name = str(local.get("upstream") or model_id).strip()
                if model_id and upstream_name:
                    base = _strip_effort_suffix(upstream_name)
                    discovered.setdefault(base, [(upstream_name, None)])

        # 已验证本地条目按对外 id 和 upstream base 双索引；例如静态
        # gemini-3.8-flash -> gemini-3.8-flash-tiered 也能命中并保留固定路由。
        local_by_base: dict[str, dict[str, Any]] = {}
        # MODELS 永远在前：某个静态已验证条目若一轮未出现、下一轮重新出现，仍须
        # 恢复 models.json 中的人工 metadata/路由规则，而不是退化成动态推导条目。
        for local in (*MODELS, *self._models):
            model_id = str(local.get("id") or "").strip()
            upstream_name = str(local.get("upstream") or model_id).strip()
            if model_id:
                local_by_base.setdefault(model_id, local)
            if upstream_name:
                local_by_base.setdefault(_strip_effort_suffix(upstream_name), local)

        merged: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        # 对外 id 只在首次出现时确定；后续并入同一本地条目的远端变体不重复追加。
        id_to_entry: dict[str, dict[str, Any]] = {}
        for base, variants in discovered.items():
            efforts = [effort for _, effort in variants if effort is not None]
            # 一个 base 的同档位可能来自多个账号；保持首次发现顺序并去重。
            efforts = list(dict.fromkeys(efforts))
            local = _resolve_local_for_base(local_by_base, base)
            if local is not None:
                # 本地条目（含 models.json curated）永远以自己声明的 id / upstream
                # 对外：上游回传的变体名只是路由细节。早期版本在这里只做精确匹配，
                # 上游一旦回传带 effort 后缀的家族变体（如 gemini-4-hydrogen-xhigh、
                # claude-opus-5-5-medium）就会另起一条同前缀动态 id，对外 id 漂移，
                # 客户端按旧 id 配置的请求直接 400 未知模型。
                entry = id_to_entry.get(str(local["id"]))
                if entry is None:
                    entry = dict(local)
                    id_to_entry[str(entry["id"])] = entry
                # 档位取并集：本地实测的档位优先排序，上游新见档位追加；已有
                # default_effort 不动，保证默认路由行为不变。前提：默认档至少
                # 有一档上游仍在供（verified 条目实测通过）；若某天默认档被上游
                # 下线，需人工改 models.json，而不是靠刷新自动切换默认路由。
                if entry.get("efforts") or efforts:
                    entry["efforts"] = _merge_efforts(
                        list(entry.get("efforts") or ()), efforts
                    )
                    entry.setdefault(
                        "default_effort", _default_effort(entry["efforts"])
                    )
            else:
                if base in id_to_entry:
                    # 防御：不同 base 归一到同一动态 id（理论不可达），留痕便于排查。
                    log.warning("antigravity 模型目录 base %s 归一冲突，已跳过", base)
                    continue
                entry = {
                    "id": base,
                    "upstream": base,
                    "group": _group_for_model(base),
                    "description": base,
                }
                if efforts:
                    entry["efforts"] = efforts
                    entry["default_effort"] = _default_effort(efforts)
                id_to_entry[base] = entry
            model_id = str(entry["id"])
            if model_id not in seen_ids:
                seen_ids.add(model_id)
                merged.append(entry)

        if not merged:  # 防未来过滤规则变化把有效响应意外清空
            raise RuntimeError("Antigravity 模型目录刷新后无可用模型")
        self._models = merged
        self._model_by_id = {str(m["id"]): m for m in merged}
        return list(self.models())

    def ensure_auth(self) -> None:
        if not has_cred():
            raise HTTPException(
                status_code=401,
                detail={
                    "error": {
                        "message": "antigravity 未登录：请先运行 `buddy login antigravity`",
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
        self.ensure_auth()
        stream = bool(body.get("stream", False))
        model = str(body.get("model") or self._models[0]["id"]).removeprefix(f"{self.id}/")
        # 模型表条目驱动：upstream 真名 + effort 后缀（上游只认列表变体名，
        # gemini 3 系裸名会被 429 RESOURCE_EXHAUSTED 伪装拒绝）。刷新后的新模型
        # 与 models() 共用实例索引，发现后即可路由。
        entry = self._model_by_id.get(model)
        if entry is None:
            raise HTTPException(
                status_code=400,
                detail={"error": {
                    "message": f"antigravity 未知模型: {model}",
                    "type": "invalid_request_error",
                }},
            )
        upstream_model = apply_effort_suffix(entry, body.get("reasoning_effort"))

        # 通道级保护性熔断检查：任意账号命中 TOS_VIOLATION / VALIDATION_REQUIRED
        # 等高危风控信号后立即暂停整个 Antigravity 通道，避免继续换号连坐。
        circuit = failover.circuit_status()
        if circuit is not None:
            left_s = int(max(1.0, float(circuit.get("seconds_left") or 0.0)))
            appeal = str(circuit.get("appeal_url") or "")
            who = str(circuit.get("account_id") or "")
            why = str(circuit.get("reason") or "RISK_CONTROL")
            parts = [f"antigravity 通道已保护性暂停（原因: {why}"]
            if who:
                parts.append(f"触发账号: {who}")
            parts.append(f"剩余约 {left_s}s")
            msg = "，".join(parts) + "）"
            if appeal:
                msg += f"；申诉/验证链接: {appeal}"
            msg += "。已停用账号不会因解除熔断而自动恢复。"
            raise HTTPException(
                status_code=503,
                detail={"error": {
                    "message": msg,
                    "type": "circuit_breaker_open",
                }},
            )

        # failover 循环：按登录顺位尝试可用账号（429/凭据失效 → 冷却换号）
        # 带上模型：429 只冷却 (账号, 模型) 这一格，别的模型仍能用这批账号。
        accounts = failover.available_accounts(model=upstream_model)
        accounts = empty_health.available_accounts(accounts, upstream_model)
        # 先做频控错峰，再应用用户选号策略：后续排序不能把粘性首选挤走。
        # 粘性账号暂忙时由 acquire 有界等待，不把本地排队误当账号失败。
        accounts = self._rate_limiter.pick_account_order(accounts)
        accounts = lb_mod.reorder(_lb_state(), 'antigravity', accounts,
                                  model=upstream_model)
        if not accounts:
            # 模型级冷却不出现在 cooldown_report 里（后者只查纯账号 id），
            # 不补一句就会得到「冷却中：」后面一片空白的报错。
            reason = (failover.cooldown_report()
                      or failover.model_cooldown_report(upstream_model)
                      or empty_health.cooldown_report(upstream_model)
                      or "无可用账号")
            raise HTTPException(
                status_code=429,
                detail={"error": {
                    "message": (f"antigravity {upstream_model} 无可用账号：{reason}"
                                "；额度冷却到点自动恢复，疑似拉黑的账号请在管理页删除"),
                    "type": "rate_limit_error",
                }},
            )

        from .fingerprint import auth_headers

        meta = ACCOUNT_META.get()  # metrics 账号归属（_instrument 放入的 dict）
        client = await self._get_client()
        method = "streamGenerateContent" if stream else "generateContent"
        started = time.monotonic()
        tried = 0
        last_status = 0
        last_detail = ""

        for acct in accounts:
            # 尝试期预算：前面账号的超时/失败把时间烧完后不再开新尝试，
            # 直接带已有错误收场（防 N 个账号 × 90s 串成 分钟级等待）。
            # 首个账号不受预算挡（预算是给「换号重试」踩刹车的）。
            if tried and time.monotonic() - started > _ATTEMPT_DEADLINE_S:
                last_status = last_status or 504
                last_detail = last_detail or "尝试预算用尽（上游持续无响应）"
                break
            tried += 1
            # token 刷新是同步 urllib；丢线程池避免卡事件循环。
            # token 与 cred 同源返回：project_id 从同一份 cred 取，多账号不串号。
            try:
                access_token, cred = await asyncio.to_thread(ensure_account_token, acct.id)
            except AuthError as exc:
                if getattr(exc, "permanent", False):
                    failover.mark_disabled(
                        acct.id,
                        reason="AUTH_REVOKED",
                        message=f"{exc}（请重新执行 buddy login antigravity）",
                    )
                    last_status, last_detail = 401, f"{exc}（请重新登录）"
                else:
                    failover.mark_cooldown(acct.id, reason=f"凭据不可用: {exc}")
                continue
            project_id = str(cred.get("project_id") or "")
            if not project_id:
                failover.mark_cooldown(acct.id, reason="缺 project_id（onboarding 未完成）")
                continue
            if meta is not None:
                meta["account"] = acct.id

            # 账号并发/滑窗频控保护：超过安全频率时排队等待，而不是直接打爆上游吃 429。
            # 等待上限至少要受限于多账号尝试期剩余预算，避免前面排队把整个请求的超时预算耗尽。
            acquire_timeout: float | None = None
            if tried > 1:
                acquire_timeout = max(0.0, _ATTEMPT_DEADLINE_S - (time.monotonic() - started))
            lease = await self._rate_limiter.acquire(acct.id, timeout_s=acquire_timeout)
            if lease is None:
                last_status, last_detail = 429, f"账号 {acct.id} 频控排队超时"
                continue

            upstream_body = chat_to_antigravity_request(
                body, project_id=project_id, model=upstream_model, account_id=acct.id
            )
            try:
                resp = await self._send_with_fallback(
                    client, method, upstream_body,
                    auth_headers(access_token, upstream_model, stream), stream,
                )
            except _UpstreamUnavailable as exc:
                lease.release()
                # 两个 endpoint 都没给出 HTTP 响应（超时/网络错）：过去直接 504
                # 打断整个 failover 循环（客户端干等满 read 超时）——现在换号重试。
                # 短冷却防「挂死账号每轮都被首选」；机器级断网时全账号一起进
                # 60s 冷却 = 通道级快速失败，到点自动重探。
                last_status, last_detail = 504, exc.message
                failover.mark_cooldown(acct.id, reason=exc.message)
                continue
            except BaseException:
                lease.release()
                raise

            # 401：token 被上游拒（比如文件被手工改过）——强刷一次重试同账号；
            # 仍拒说明凭据层面失效，冷却换号
            if resp.status_code == 401:
                await _drain_and_close(resp, stream)
                try:
                    access_token, _ = await asyncio.to_thread(
                        ensure_account_token, acct.id, force_refresh=True)
                except AuthError as exc:
                    lease.release()
                    if getattr(exc, "permanent", False):
                        failover.mark_disabled(
                            acct.id,
                            reason="AUTH_REVOKED",
                            message=f"{exc}（请重新执行 buddy login antigravity）",
                        )
                        last_status, last_detail = 401, f"{exc}（请重新登录）"
                    else:
                        failover.mark_cooldown(acct.id, reason=f"强刷失败: {exc}")
                    continue
                except BaseException:
                    lease.release()
                    raise
                try:
                    resp = await self._send_with_fallback(
                        client, method, upstream_body,
                        auth_headers(access_token, upstream_model, stream), stream,
                    )
                except _UpstreamUnavailable as exc:
                    lease.release()
                    last_status, last_detail = 504, exc.message
                    failover.mark_cooldown(acct.id, reason=exc.message)
                    continue
                except BaseException:
                    lease.release()
                    raise
                if resp.status_code == 401:
                    lease.release()
                    last_status, last_detail = 401, await _error_detail(resp, stream)
                    await _drain_and_close(resp, stream)
                    failover.mark_cooldown(acct.id, reason="401 强刷后仍被拒")
                    continue

            # 429 与 403 不是同一类问题：
            # - 403（含「Verify your account」拉黑）是账号级：按账号冷却，6h/60s；
            # - 429 里混着「quota 真耗尽」与「模型名已下架的伪装 RESOURCE_EXHAUSTED」。
            #   2026-11-14 实测后者：gemini-3.6-flash 两个账号连着 429，按账号冷却
            #   5min 后整条通道 available=0，连正常的 gemini-3.8-flash 都被连坐拒绝。
            #   因此 429 一律按 (账号, 模型) 复合键冷却：坏模型只挡自己，真额度
            #   耗尽时同一模型的其它账号也照常换号，语义不受影响。
            if resp.status_code in (403, 429):
                lease.release()
                last_status = resp.status_code
                last_detail, diag, details = await _error_info_from_response(resp, stream)
                retry_after = resp.headers.get("Retry-After")
                reason = (f"HTTP {resp.status_code}"
                          f"{(': ' + last_detail) if last_detail else ''}")
                if diag:
                    reason += f" [{diag}]"
                await _drain_and_close(resp, stream)
                if resp.status_code == 403:
                    cls = failover.classify_403(last_detail, details)
                    await self._reset_client()
                    if cls is not None:
                        failover.mark_disabled(
                            acct.id,
                            reason=cls["reason"],
                            message=last_detail or reason,
                            appeal_url=cls["appeal_url"],
                        )
                        failover.trip_circuit(
                            reason=cls["reason"],
                            account_id=acct.id,
                            appeal_url=cls["appeal_url"],
                        )
                        msg = (
                            f"antigravity 账号 {acct.id} 触发高危风控"
                            f"（{cls['reason']}），已持久化停用并暂停通道"
                        )
                        if last_detail:
                            msg += f"：{last_detail}"
                        if cls["appeal_url"]:
                            msg += f"；申诉/验证链接: {cls['appeal_url']}"
                        raise HTTPException(
                            status_code=403,
                            detail={"error": {
                                "message": msg,
                                "type": "account_risk_control",
                            }},
                        )
                    failover.mark_cooldown(
                        acct.id,
                        retry_after=retry_after,
                        reason=reason,
                    )
                    raise HTTPException(
                        status_code=403,
                        detail={"error": {
                            "message": (
                                f"antigravity 账号 {acct.id} 返回 403（已保守中止，不换号横扫）："
                                f"{last_detail or 'PERMISSION_DENIED'}"
                            ),
                            "type": "permission_error",
                        }},
                    )

                is_quota = failover.is_quota_429(last_detail, details, retry_after)
                if not is_quota:
                    # 裸 429：无 Retry-After、无明确配额 error.details、无重置倒计时。
                    # 立即中止当前请求，禁止零延迟把同一 bad payload 扫遍全池。
                    reason += " [裸429: 无Retry-After/无details]"
                    failover.mark_model_cooldown(
                        acct.id, upstream_model, reason=reason,
                    )
                    await self._reset_client()
                    raise HTTPException(
                        status_code=429,
                        detail={"error": {
                            "message": (
                                f"antigravity 账号 {acct.id} {upstream_model} 收到裸 429"
                                "（无 Retry-After 且无明确配额 details），已中止本次请求以避免横扫账号池"
                                + (f"：{last_detail}" if last_detail else "")
                            ),
                            "type": "rate_limit_error",
                        }},
                    )
                failover.mark_model_cooldown(
                    acct.id, upstream_model,
                    retry_after=retry_after or failover.parse_reset_delay_after(last_detail),
                    reason=reason,
                )
                continue

            if resp.status_code >= 500:
                # 5xx 两个 endpoint fallback 都失败后继续换下一个账号，避免单账号抖动直接炸整条请求。
                lease.release()
                last_status = resp.status_code
                last_detail = await _error_detail(resp, stream)
                failover.mark_cooldown(
                    acct.id,
                    reason=f"HTTP {resp.status_code}{(': ' + last_detail) if last_detail else ''}",
                )
                await _drain_and_close(resp, stream)
                continue

            if resp.status_code >= 400:
                # 其余业务 4xx（模型名不合法等）：换号没意义，原样透传
                lease.release()
                if stream:
                    await resp.aread()
                try:
                    return _upstream_error_response(resp)
                finally:
                    await resp.aclose()

            # 200：过首事件闸门——首个上游事件若是 429/403 error，还没向客户端
            # 吐过任何字节，可以安全冷却换号；见到语义事件后绝不重放（防重复计费）
            #
            # 「干净空内容」（EOF / 只有 thinking、finishReason=n/a 或 MAX_TOKENS）
            # 时同账号再发一次：上游偶发空流（20:11、20:33 两次中断）不是账号
            # 问题，换号反而撞上兜底通道 402 → 双通道冷却 5 分钟。重发前客户端
            # 0 字节，绝对安全、无重复计费。
            try:
                resp, gate = await self._gate_with_empty_retry(
                    client, method, upstream_body, access_token,
                    upstream_model, stream, resp, acct,
                )
            except BaseException:
                lease.release()
                await _drain_and_close(resp, stream)
                raise
            if gate.account_error:
                lease.release()
                last_status, last_detail = gate.code, gate.message
                reason = f"带内 error {gate.code}: {gate.message}"
                await _drain_and_close(gate.resp, stream, gate.lines)
                if gate.code == 403:
                    cls = failover.classify_403(gate.message, gate.details)
                    await self._reset_client()
                    if cls is not None:
                        failover.mark_disabled(
                            acct.id,
                            reason=cls["reason"],
                            message=gate.message or reason,
                            appeal_url=cls["appeal_url"],
                        )
                        failover.trip_circuit(
                            reason=cls["reason"],
                            account_id=acct.id,
                            appeal_url=cls["appeal_url"],
                        )
                        msg = (
                            f"antigravity 账号 {acct.id} 触发高危风控"
                            f"（{cls['reason']}），已持久化停用并暂停通道"
                        )
                        if gate.message:
                            msg += f"：{gate.message}"
                        if cls["appeal_url"]:
                            msg += f"；申诉/验证链接: {cls['appeal_url']}"
                        raise HTTPException(
                            status_code=403,
                            detail={"error": {
                                "message": msg,
                                "type": "account_risk_control",
                            }},
                        )
                    failover.mark_cooldown(acct.id, reason=reason)
                    raise HTTPException(
                        status_code=403,
                        detail={"error": {
                            "message": (
                                f"antigravity 账号 {acct.id} 返回带内 403（已保守中止，不换号横扫）："
                                f"{gate.message or 'PERMISSION_DENIED'}"
                            ),
                            "type": "permission_error",
                        }},
                    )
                if gate.code == 429:
                    retry_after = gate.retry_after or None
                    if not failover.is_quota_429(gate.message, gate.details, retry_after):
                        reason += " [裸429: 无Retry-After/无details]"
                        failover.mark_model_cooldown(
                            acct.id, upstream_model, reason=reason,
                        )
                        await self._reset_client()
                        raise HTTPException(
                            status_code=429,
                            detail={"error": {
                                "message": (
                                    f"antigravity 账号 {acct.id} {upstream_model} 收到带内裸 429"
                                    "（无 Retry-After 且无明确配额 details），已中止本次请求以避免横扫账号池"
                                    + (f"：{gate.message}" if gate.message else "")
                                ),
                                "type": "rate_limit_error",
                            }},
                        )
                    failover.mark_model_cooldown(
                        acct.id, upstream_model,
                        retry_after=retry_after or failover.parse_reset_delay_after(gate.message),
                        reason=reason,
                    )
                elif gate.code >= 500:
                    failover.mark_cooldown(acct.id, reason=reason)
                else:
                    failover.mark_cooldown(acct.id, reason=reason)
                continue
            if gate.eof:
                lease.release()
                # 语义事件之前断流/空流（已重发过仍空）：没向客户端吐过字节，
                # 换下一个账号。读超时走账号短冷却；干净空流计入独立连续健康状态。
                if gate.timed_out:
                    last_status, last_detail = 504, "首事件前读超时"
                    failover.mark_cooldown(acct.id, reason="首事件前读超时")
                elif gate.evidence.get("block_reason"):
                    # 内容拦截：上游明确说这次请求**不产出**（promptFeedback.
                    # blockReason）。确定性拒绝，重发/换号都无用，也不该冷却
                    # 账号——直接把原因交给客户端，比再白跑两轮 90s 好得多。
                    # 必须立刻收场（return 而非 continue）：换号只会拿到同样的
                    # 拦截，还白烧掉另一个账号的配额。
                    await _drain_and_close(gate.resp, stream, gate.lines)
                    log.warning(
                        "antigravity_content_blocked: model=%s account=%s reason=%s",
                        upstream_model, acct.id, gate.evidence["block_reason"],
                    )
                    raise HTTPException(
                        status_code=400,
                        detail={"error": {
                            "message": (f"antigravity {upstream_model} 请求被上游内容策略"
                                        f"拦截（blockReason={gate.evidence['block_reason']}），"
                                        "这不是账号或通道故障，换号重试也不会成功。"),
                            "type": "content_filter",
                        }},
                    )
                elif gate.empty or not gate.evidence.get("exc"):
                    consecutive = empty_health.record_empty(acct.id, upstream_model)
                    last_status = 502
                    last_detail = (f"空内容（finishReason={gate.message or 'n/a'}，"
                                   f"已重发 {_EMPTY_RETRY_MAX} 次，"
                                   f"连续 {consecutive} 次）")
                await _drain_and_close(gate.resp, stream, gate.lines)
                if gate.evidence:
                    # 空流的**结构性证据**：没有它，finishReason=n/a 这一个标签
                    # 下混着「对端关连接 / 非 SSE 错误体 / 无 data 行的空流 /
                    # 纯 thinking 收尾」四种成因，只能靠猜（2026-11-21 事故）。
                    # 用 log.warning 而非 diagnostic：后者要求全局 state 已初始化，
                    # 纯 provider 单测里会直接抛 503，把「记录证据」变成新的失败点。
                    log.warning(
                        "antigravity_empty_stream: model=%s account=%s "
                        "finish_reason=%s timed_out=%s host=%s session_id=%s "
                        "request_id=%s evidence=%s",
                        upstream_model, acct.id, gate.message or "n/a",
                        gate.timed_out, gate.resp.request.url.host,
                        upstream_body["request"].get("sessionId", ""),
                        upstream_body.get("requestId", ""), gate.evidence,
                    )
                continue

            empty_health.record_success(acct.id, upstream_model)

            # 积分估算的归属帧：observability._instrument 在请求开始时放进
            # ACCOUNT_META 的那个 dict（没有埋点时是 None，结算照样推进）。
            frame = ACCOUNT_META.get()
            if isinstance(frame, dict):
                # 结算队列按账号隔离：换号时不把账串到另一条通道上。
                frame["account"] = acct.id

            if stream:
                from ..gemini.provider import _to_anthropic_stream, _to_openai_stream

                # 流结束后旁路查水位、算落差，把本次请求的估算写进本帧的
                # ag_credit（见 _credit_probe / _ReplayStream.on_close）。
                async def _estimate(
                    p: int | None, c: int | None,
                ) -> float | None:
                    return await self._settle_frame(
                        acct.id, upstream_model, frame, p, c)

                replay = _ReplayStream(gate.resp, gate.buffered, gate.lines,
                                       on_close=_estimate, lease=lease)
                if protocol == "anthropic":
                    return StreamingResponse(
                        _to_anthropic_stream(replay, upstream_model),
                        media_type="text/event-stream",
                        headers={"Cache-Control": "no-cache", "Connection": "close"},
                    )
                return StreamingResponse(
                    _to_openai_stream(replay, upstream_model),
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "Connection": "close"},
                )

            try:
                payload = gate.payload
                if payload is None:
                    await gate.resp.aclose()
                    raise HTTPException(
                        status_code=502,
                        detail={"error": {"message": "antigravity upstream returned non-JSON",
                                          "type": "bad_gateway"}},
                    )
                await gate.resp.aclose()
                chat = gemini_response_to_chat(payload, model=upstream_model)
                # 单次消耗估算（水位落差）：写进本请求的帧 ag_credit，observability
                # 落库时读帧（与流式同一条路径，只是触发点不同）。
                # usage 在 envelope 的 response 里（顶层只有 response/traceId/metadata），
                # 读顶层会恒为 0——token 数只用来分摊区间落差，读 0 会让分摊失准。
                resp_obj = payload.get("response") if isinstance(payload, dict) else None
                usage = (resp_obj.get("usageMetadata")
                         if isinstance(resp_obj, dict) else None) or {}
                await self._settle_frame(
                    acct.id, upstream_model, frame,
                    usage.get("promptTokenCount"), usage.get("candidatesTokenCount"),
                )
                if protocol == "anthropic":
                    from ..protocols.anthropic_adapter import chat_completion_to_anthropic_message

                    chat = chat_completion_to_anthropic_message(chat, original)
                return JSONResponse(content=chat)
            finally:
                lease.release()

        # 全部账号失败：报错里逐账号说明当前状态（谁在额度冷却还剩几分钟、
        # 谁疑似被拉黑）——不然用户看到「两个账号明明能用」却报 403，没法自查。
        # 429 走模型级冷却，不在 cooldown_report 里，补一段模型维度的画像。
        report = failover.cooldown_report()
        model_report = (failover.model_cooldown_report(upstream_model)
                        if last_status == 429 else "")
        states = "；".join(part for part in (
            report, model_report, empty_health.cooldown_report(upstream_model)
        ) if part)
        tail = f"最后错误 HTTP {last_status or 'n/a'}{(': ' + last_detail) if last_detail else ''}"
        if last_status == 502 and last_detail.startswith("空内容"):
            # 所有账号都只给了空内容：不说「全部不可用」，直接点明上游空成功，
            # 客户端（dsh 等）据此重试比拿到「成功但没有内容」好得多。
            #
            # ``type`` 刻意用独立的 ``upstream_empty_content``（不是 ``bad_gateway``）：
            # 换档层靠它区分「上游没产出真负载」与「通道/账号真故障」。前者不该打
            # 5 分钟冷却（账号是好的，8 秒前刚成功过），只走短退避
            # （见 core.cooldown.mark_empty_content）。改这里时同步
            # codebuddy_provider.forward._EMPTY_CONTENT_TYPES。
            raise HTTPException(
                status_code=502,
                detail={"error": {
                    "message": f"antigravity {upstream_model} stream returned no content（{last_detail}）",
                    "type": "upstream_empty_content",
                }},
            )
        raise HTTPException(
            status_code=last_status if last_status in (401, 403, 429, 504) else 502,
            detail={"error": {
                "message": (f"antigravity {upstream_model} 所有账号均不可用"
                            f"（{states}；{tail}）" if states
                            else f"antigravity {upstream_model} 所有账号均不可用（{tail}）"),
                "type": ("timeout" if last_status == 504
                         else "rate_limit_error" if last_status in (403, 429)
                         else "bad_gateway"),
            }},
        )

    async def _gate_with_empty_retry(
        self,
        client: httpx.AsyncClient,
        method: str,
        upstream_body: dict[str, Any],
        access_token: str,
        upstream_model: str,
        stream: bool,
        resp: httpx.Response,
        acct: Any,
    ) -> "tuple[httpx.Response, _Gate]":
        """过首事件闸门；干净空内容（未吐字节）时同账号重发一次。

        上游偶发「200 但流里没有语义事件」——finishReason=n/a（断流）或
        MAX_TOKENS（预算吃光），实测同一个 68 万 token 热会话里前面几条都
        成功、某一条突然空。这种时候换号反而会撞上兜底通道的 402 并让两个
        候选一起冷却 5 分钟，整段对话被打断（20:11、20:33 两次中断）。

        只重发「语义事件之前的干净断流」：``gate.timed_out``（首事件前读超时，
        挂死账号）、``gate.account_error``（429/403 带内错误）、已 committed
        （见过真负载）一律不重发，交给主流程原逻辑。重发前客户端 0 字节，
        上游那次 0 token 产出，绝对安全、无重复计费。

        重发本身若拿到非 200 / 网络错，折算成一个 ``account_error`` 形态的
        gate（带状态码）交回主流程，由既有分支冷却换号——不引入新分支。
        """
        gate = await self._gate_first_event(resp, stream)
        retried = 0
        # 任何「语义事件之前的干净断流」都重发：既包括 empty=True（只有 thinking
        # / 空 parts），也包括 empty=False 的纯 EOF——20:11/20:33 那两次
        # finishReason=n/a 就是连 candidates 都没见到就断流，empty 为 False，
        # 只判 empty 会漏掉它们。唯独 timed_out（首事件前读超时，90s 挂死）
        # 不重发：那多半是账号真卡住，换号比再等 90s 快。
        #
        # 内容拦截（promptFeedback.blockReason）也不重发：上游是**明确拒绝**，
        # 再来一次只会同样被拒，白烧一次上游配额。
        while (gate.eof and not gate.timed_out and not gate.account_error
               and not gate.evidence.get("block_reason")
               and retried < _EMPTY_RETRY_MAX):
            retried += 1
            await _drain_and_close(gate.resp, stream, gate.lines)
            log.warning(
                "antigravity %s 账号 %s 首事件空内容（finishReason=%s，证据=%s），"
                "同账号重发 %d/%d",
                upstream_model, acct.id, gate.message or "n/a",
                gate.evidence or "{}", retried, _EMPTY_RETRY_MAX,
            )
            try:
                resp = await self._send_with_fallback(
                    await self._fresh_client(), method, upstream_body,
                    _auth_headers(access_token, upstream_model, stream), stream,
                )
            except _UpstreamUnavailable as exc:
                # 折算成 504 带内错误 → 主流程 mark_cooldown + 换号
                return resp, _Gate(resp=resp, account_error=True, code=504,
                                   message=exc.message)
            if resp.status_code != 200:
                # 非 200：折算成带内错误交主流程分类（429/403/5xx/4xx）
                detail, _diag, details = await _error_info_from_response(resp, stream)
                retry_after = str(resp.headers.get("Retry-After") or "")
                await resp.aclose()
                return resp, _Gate(resp=resp, account_error=True,
                                   code=resp.status_code, message=detail,
                                   details=details, retry_after=retry_after)
            gate = await self._gate_first_event(resp, stream)
        return resp, gate

    async def _fresh_client(self) -> httpx.AsyncClient:
        """空流重发专用：**不共用连接池**的一次性 client。

        为什么不能用 ``self._client``：空流最可疑的成因是复用了一条已被对端
        关掉、但连接池还以为活着的 keep-alive 连接（``RemoteProtocolError:
        Server disconnected`` 一类）。这种坏连接会立刻 EOF，表现正是「0 字节、
        0 token、连 candidates 都没见到」——2026-11-21 21:46 那次重发仍空就是
        这个形状。用全新连接重发，能把「坏连接」这个成因直接排除掉；若换成
        新连接就好了，问题当场消失；若仍空，说明是上游真的没产出，证据也会
        落在日志里（见 _gate_first_event 的 evidence）。

        ``max_keepalive_connections=0``：这条连接用完即弃，不把可疑连接留在
        池里影响后续请求。实例级缓存是为了让测试能注入 MockTransport。
        """
        if self._retry_client is None or self._retry_client.is_closed:
            self._retry_client = core_net.provider_async_client(
                _PROVIDER_ID,
                timeout=_TIMEOUT,
                limits=httpx.Limits(max_keepalive_connections=0),
                **_HTTP_CLIENT_OPTIONS,
            )
        return self._retry_client

    async def _gate_first_event(self, resp: httpx.Response, stream: bool) -> "_Gate":
        """压住第一个上游事件再决定透传还是换号。

        非流式：全量解析 JSON，``error.code ∈ {429,403}`` 视为账号级错误
        （此时一个字节都没出网，换号绝对安全）。流式：缓冲原始 SSE 行直到
        第一条能定性的事件——见**真负载**（text / functionCall / inlineData）
        即语义已至（committed，缓冲行随透传补放，客户端无损）；error 节点按
        code 分类；只有 usageMetadata 或纯 thinking（``thought: true``）则继续
        等；真负载出现前断流/EOF 按 eof 处理（换号）。

        纯 thinking 不算 commit：上游偶发「只想不答」的流——输出 0 token、
        finish=STOP、parts 里只有 thought 或干脆为空。这种流以前一见
        ``candidates`` 就透传，客户端拿到的是「成功但没有内容」，dsh 归类
        EMPTY_RESPONSE 重试 5 次后中止整轮。上游都没产出真负载时网关还一个
        字节没出网，换号重试是安全且正确的。
        """
        if not stream:
            try:
                payload = resp.json()
            except Exception:
                return _Gate(resp=resp, committed=True, payload=None)
            err = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(err, dict):
                code = int(err.get("code") or 0)
                if code in (429, 403) or code >= 500:
                    raw_details = err.get("details")
                    details = (
                        [d for d in raw_details if isinstance(d, dict)]
                        if isinstance(raw_details, list) else []
                    )
                    return _Gate(resp=resp, account_error=True, code=code,
                                 message=str(err.get("message") or ""),
                                 details=details)
            if not isinstance(payload, dict) or _has_real_payload(payload):
                return _Gate(resp=resp, committed=True,
                             payload=payload if isinstance(payload, dict) else None)
            # 有 candidates 但只有 thinking/空 parts：假成功（空内容），换号
            return _Gate(resp=resp, eof=True, empty=True,
                         message=_gate_finish_reason(_gate_candidates(payload)),
                         evidence=_usage_evidence(payload))

        buffered: list[str] = []
        saw_candidates = False  # 见过 candidates 但没有真负载（纯 thinking/空 parts）
        # 结构性证据：只在空流时写进 _Gate.evidence 供日志定性。**不记正文**，
        # 只记形状（多少 data 行、有没有 usageMetadata/promptFeedback/blockReason、
        # 是否根本不是 SSE）。
        ev: dict[str, Any] = {
            "data_lines": 0, "usage_seen": False,
            "prompt_tokens": None, "candidates_tokens": None, "total_tokens": None,
            "block_reason": "", "non_sse": False, "exc": "",
        }
        # httpx 响应流一次性消费：迭代器只创建这一次，所有 return 都把它
        # 带上（透传时 _ReplayStream 续跑、换号时 _drain_and_close 排空）。
        lines = resp.aiter_lines()
        try:
            async for line in lines:
                buffered.append(line)
                if len(buffered) > _GATE_BUFFER_MAX_LINES:
                    # 上游一直发非语义事件（心跳/注释刷屏）：按已到达透传放行，
                    # 别让每个请求无界攒内存；定性交给转换器
                    return _Gate(resp=resp, committed=True, buffered=buffered, lines=lines)
                stripped = line.strip()
                if not stripped.startswith("data:"):
                    # 200 但 body 是 JSON 错误体（不是 SSE）：上游偶发这么回，
                    # 以前当「找不到 data 行」走完循环 → 误判成干净 EOF。
                    if stripped.startswith("{") or stripped.startswith("["):
                        ev["non_sse"] = True
                    continue
                data = stripped[5:].strip()
                if not data or data == "[DONE]":
                    continue
                ev["data_lines"] += 1
                try:
                    payload = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if not isinstance(payload, dict):
                    continue
                inner = payload.get("response") if isinstance(payload.get("response"), dict) else payload
                if not isinstance(inner, dict):
                    continue
                if isinstance(inner.get("usageMetadata"), dict):
                    ev.update(_usage_evidence(payload))
                # 内容拦截：上游给 promptFeedback.blockReason（或候选上的
                # finishReason=SAFETY/RECITATION）时**根本没打算产出**。这是
                # 确定性拒绝，重发和换号都无用，必须原样告诉客户端。
                pf = inner.get("promptFeedback")
                if isinstance(pf, dict) and pf.get("blockReason"):
                    ev["block_reason"] = str(pf.get("blockReason"))
                err = inner.get("error")
                if isinstance(err, dict):
                    code = int(err.get("code") or 0)
                    if code in (429, 403) or code >= 500:
                        raw_details = err.get("details")
                        details = (
                            [d for d in raw_details if isinstance(d, dict)]
                            if isinstance(raw_details, list) else []
                        )
                        return _Gate(resp=resp, account_error=True, code=code,
                                     message=str(err.get("message") or ""),
                                     details=details, lines=lines)
                    # 其它带内错误（400 等）：换号没意义，缓冲行随透传交给转换器
                    return _Gate(resp=resp, committed=True, buffered=buffered, lines=lines)
                if _has_real_payload(payload):
                    return _Gate(resp=resp, committed=True, buffered=buffered, lines=lines)
                if _gate_candidates(payload):
                    saw_candidates = True
                finish_reason = _gate_finish_reason(_gate_candidates(payload))
                if finish_reason:
                    # 已收尾的 chunk 仍只有 thinking/空 parts：只想了没答，
                    # 换号重试（客户端还没收到任何字节）
                    return _Gate(resp=resp, eof=True, empty=True,
                                 message=finish_reason, lines=lines, evidence=ev)
                # 仅 usageMetadata / 纯 thinking：继续等下一条
        except httpx.TimeoutException as exc:
            # 首事件前读超时（上游排队/挂死）：与 EOF 同为「没出字节可换号」，
            # 但带 timed_out 标记让调用方短冷却——挂死账号别每轮都被首选。
            ev["exc"] = f"{type(exc).__name__}: {exc}"[:160]
            return _Gate(resp=resp, eof=True, timed_out=True, lines=lines, evidence=ev)
        except httpx.HTTPError as exc:
            # **关键证据**：传输层异常过去被整个吞掉，于是「连接被对端关闭」
            # 与「上游优雅 EOF」在日志里长得一模一样，根因无从判断。
            ev["exc"] = f"{type(exc).__name__}: {exc}"[:160]
            return _Gate(resp=resp, eof=True, empty=saw_candidates, lines=lines, evidence=ev)
        # 真负载前 EOF：假成功，换号；没有 finishReason 就断流的纯 thinking
        # 同样算空内容（saw_candidates），全部账号都这样时报 502
        return _Gate(resp=resp, eof=True, empty=saw_candidates, lines=lines, evidence=ev)

    # ---- 内部 ----

    async def _send_with_fallback(
        self,
        client: httpx.AsyncClient,
        method: str,
        body: dict[str, Any],
        headers: dict[str, str],
        stream: bool,
    ) -> httpx.Response:
        """请求级 fallback：daily 失败（网络/超时/5xx/404）换 prod；业务 4xx 不换。

        超时按请求形态分级（``_TIMEOUT_STREAM``/``_TIMEOUT_NONSTREAM``），
        全部 endpoint 都拿不到 HTTP 响应时抛 :class:`_UpstreamUnavailable`
        让账号循环换号——不在这里直接对客户端收场。
        """
        last: httpx.Response | None = None
        timeout = _TIMEOUT_STREAM if stream else _TIMEOUT_NONSTREAM
        for i, base in enumerate(ENDPOINTS):
            url = f"{base}/v1internal:{method}"
            if stream:
                url += "?alt=sse"
            req = client.build_request("POST", url, json=body, headers=headers,
                                       timeout=timeout)
            try:
                if method in ("generateContent", "streamGenerateContent"):
                    note_send()
                resp = await client.send(req, stream=stream)
            except httpx.TimeoutException as exc:
                log.warning("antigravity upstream timeout (%s): %s", base, exc)
                if i + 1 < len(ENDPOINTS):
                    continue
                raise _UpstreamUnavailable(f"upstream timeout（{base.rsplit('//', 1)[-1].split('.')[0]}）") from exc
            except httpx.HTTPError as exc:
                log.warning("antigravity upstream error (%s): %s", base, exc)
                if i + 1 < len(ENDPOINTS):
                    continue
                raise _UpstreamUnavailable(f"upstream error: {exc}") from exc
            # 5xx/404：端点侧问题，试下一个；其余（401/429/4xx）直接返回
            if resp.status_code in (404, 500, 502, 503, 504) and i + 1 < len(ENDPOINTS):
                if stream:
                    await resp.aread()
                await resp.aclose()
                last = resp
                continue
            return resp
        return last  # pragma: no cover - ENDPOINTS 非空，上面必然 return/raise

    async def _reset_client(self) -> None:
        """在收到 403 / 裸 429 等风控异常后关闭并丢弃复用连接池。

        正常成功请求继续复用 ``self._client``，不往正常请求头加
        ``Connection: close``；仅在避险时重建，避免继续复用可能被标记的连接。
        """
        client = self._client
        self._client = None
        if client is not None and not client.is_closed:
            try:
                await client.aclose()
            except Exception as exc:  # noqa: BLE001 - 关连接失败不影响报错返回
                log.debug("antigravity 关闭旧 httpx client 失败（忽略）: %s", exc)

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = core_net.provider_async_client(
                _PROVIDER_ID, timeout=_TIMEOUT, **_HTTP_CLIENT_OPTIONS
            )
        return self._client

    def health(self) -> dict[str, Any]:
        """健康概览（纯本地不触网）：顶层字段保持主账号（#1）语义兼容旧前端，
        多账号概览放 ``accounts``（不含 token 等秘密）。"""
        accounts = list_accounts()
        cred = (load_account_cred(accounts[0].id) if accounts else None) or {}
        return {
            "id": self.id,
            "name": self.name,
            "configured": bool(accounts),
            "email": str(cred.get("email") or ""),
            "project_id": str(cred.get("project_id") or ""),
            "tier": str(cred.get("tier") or ""),
            "models": [str(m["id"]) for m in self._models],
            "accounts": [
                {
                    "id": a.id,
                    "email": a.email or a.id,
                    "project_id": str((load_account_cred(a.id) or {}).get("project_id") or ""),
                }
                for a in accounts
            ],
        }

    def quota(self) -> dict[str, Any] | None:
        return quota_flow.build_quota(self)

    def _quota_account_ids(self) -> dict[str, str]:
        """额度标签序号（``#N``，字符串）→ 账号 id，供负载均衡把权重落到人头上。

        必须与 :meth:`quota` 里 ``enumerate(accounts, 1)`` 的那份列表**完全同源**
        （同一个函数、同一个过滤），否则 ``#2`` 会被记到另一个账号的权重上：
        轮转就会去偏向一个其实没额度的号，比没有权重更糟。
        """
        try:
            accounts = list_accounts()
        except Exception:  # noqa: BLE001 - 拿不到就不给权重，不影响额度展示
            return {}
        return {str(i): str(getattr(a, "id", "") or "")
                for i, a in enumerate(accounts or (), start=1) if getattr(a, "id", "")}

    def quota_epoch(self) -> str:
        """quota 缓存代：账号列表一变（登录新号/删号/换顺位）旧快照就该作废。

        benefits 层的 quota 缓存键只有 provider id（TTL 300s）——加了新账号
        后，旧的单账号快照还会在缓存里顶满 5 分钟，前端看到的还是「一份额度」，
        看起来就像多账号被合并了（2026-10-03 实测）。键里带上账号指纹后，
        账号列表一变键就变，旧缓存自然失效（读的是本地 index，纯内存级开销）。
        """
        return quota_epoch_from(list_accounts)

    def _quota_one(
        self, acct: Any, index: int, *, multi: bool
    ) -> tuple[list[dict[str, Any]], bool]:
        """单账号额度查询：成功返回 (items, True)，失败 ([], False)。"""
        try:
            data = _run_sync(lambda: self._fetch_available_models(acct.id))
        except Exception as exc:  # noqa: BLE001 - quota 展示失败不影响主链路
            log.warning("antigravity quota 账号 %s（#%s）查询失败: %s: %s",
                        getattr(acct, "id", "?"), index, type(exc).__name__, exc)
            return [], False
        if not (isinstance(data, dict) and isinstance(data.get("models"), dict)):
            return [], False
        prefix = f"AG #{index} · " if multi else ""
        items = self._quota_items_from(data, prefix)
        return items, bool(data["models"])

    # -- 消耗估算（池水位落差）--------------------------------------------
    #
    # 上游没有积分字段、也没有公开抵扣公式，唯一可观测的计费信号是
    # ``quotaInfo.remainingFraction``（池级水位，4 位精度），见
    # ``core.credit_estimate`` 模块文档。流程：
    #
    # **采样**探测：每 ``_CREDIT_PROBE_EVERY`` 条请求才在收尾时用**固定长连接**
    # 查一次 fetchAvailableModels（``_fetch_watermark``，必须固定连接的原因见
    # 那里的实测），取该模型所属池的水位，与上次读数相减结算（``core.credit_estimate
    # .record_quota_mark``）：
    #
    #   固定连接上水位逐条单调下降，落差就是区间内的消耗；没跌（首次观测 /
    #   刚换过连接）或读不到都记 None（面板显示 —），不拿 0 冒充「免费」。
    #
    # 为什么要采样：每条都探等于把上游调用量翻倍，且「聊一句查一次额度」的固定
    # 节奏本身就是 bot 特征（2026-12-01 用户实报「加完周额度接口后不能用了」，
    # 根因排查见该常量处的注释）。采样后落差记在触发探测的那一条上，日总量仍准。

    def _pool_key(self, data: dict[str, Any], upstream_model: str) -> str:
        return quota_flow.pool_key(self, data, upstream_model)

    async def _settle_frame(self, frame: dict[str, Any] | None, *args, **kwargs):
        return await quota_flow.settle_frame(self, frame, *args, **kwargs)

    def _should_probe(self, account_id: str) -> bool:
        return quota_flow.should_probe(self, account_id)

    async def _credit_probe(self, *args, **kwargs):
        return await quota_flow.credit_probe(self, *args, **kwargs)

    def _quota_items_from(self, data: dict[str, Any], prefix: str) -> list[dict[str, Any]]:
        return quota_items_from(data, prefix, local_models=lambda _u: self._models)

    async def _fetch_available_models(self, account_id: str) -> dict[str, Any]:
        return await quota_flow.fetch_available_models(self, account_id)

    async def _fetch_watermark(self, account_id: str) -> dict[str, Any]:
        return await quota_flow.fetch_watermark(self, account_id)

def _usage_evidence(payload: Any) -> dict[str, Any]:
    inner = payload.get("response") if isinstance(payload, dict) and isinstance(
        payload.get("response"), dict
    ) else payload
    usage = inner.get("usageMetadata") if isinstance(inner, dict) else None
    usage = usage if isinstance(usage, dict) else {}
    return {
        "usage_seen": bool(usage),
        "prompt_tokens": usage.get("promptTokenCount"),
        "candidates_tokens": usage.get("candidatesTokenCount"),
        "total_tokens": usage.get("totalTokenCount"),
    }


def _gate_candidates(payload: Any) -> list[dict[str, Any]]:
    """取 v1internal envelope（或裸响应）里的 candidates，形状不对就当空。"""
    if not isinstance(payload, dict):
        return []
    inner = payload.get("response") if isinstance(payload.get("response"), dict) else payload
    cands = inner.get("candidates") if isinstance(inner, dict) else None
    return [c for c in (cands or []) if isinstance(c, dict)] if isinstance(cands, list) else []


def _has_real_payload(payload: Any) -> bool:
    """candidates 里是否已有真负载：text / functionCall / inlineData。

    纯 thinking（``thought: true``）不算——它是过程不是回答；只有它没有
    回答的流对客户端就是空响应（见 _gate_first_event 的说明）。
    """
    for cand in _gate_candidates(payload):
        parts = (cand.get("content") or {}).get("parts") if isinstance(cand.get("content"), dict) else None
        for part in parts or []:
            if not isinstance(part, dict):
                continue
            if "functionCall" in part or "inlineData" in part or "inline_data" in part:
                return True
            if part.get("text") and part.get("thought") is not True:
                return True
    return False


def _gate_finish_reason(cands: list[dict[str, Any]]) -> str:
    for cand in cands:
        reason = str(cand.get("finishReason") or "")
        if reason:
            return reason
    return ""


# ---------------------------------------------------------------------------
# 冒烟自测：python -m buddy_proxy.antigravity.provider
# ---------------------------------------------------------------------------

if __name__ == "__main__":  # pragma: no cover
    p = AntigravityProvider()
    print("health:", json.dumps(p.health(), ensure_ascii=False))
    if not has_cred():
        print("未登录：先跑 buddy login antigravity")
        raise SystemExit(1)
    resp = asyncio.run(p.forward(
        {
            "model": "gemini-3.8-flash",
            "messages": [{"role": "user", "content": "只回复两个字：pong"}],
            "stream": False,
            "max_tokens": 32,
        },
        "openai",
    ))
    print("status:", resp.status_code)
    print(str(resp.body)[:400])

def _lb_state():
    """当前运行态（负载均衡开关读它）。未初始化时返回 None。

    走 ``core.state`` 的模块级属性而不是导入期绑定的函数：测试普遍
    monkeypatch ``state.proxy_state``，绑定早了会拿到旧对象。
    """
    from ..core import state as _state
    return getattr(_state, "proxy_state", None)


# 回填给 quota_flow：测试/旧代码按 ``quota_flow._run_sync`` 路径 patch 时有个落点。
quota_flow._run_sync = _run_sync
