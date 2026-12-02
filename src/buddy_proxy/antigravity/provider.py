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
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable, Sequence

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from ..providers.base import BaseProvider
from ..core.account_store import quota_epoch_from
from ..core import load_balance as lb_mod
from ..core import net as core_net
from ..core.metrics import ACCOUNT_META

from ..gemini.convert import gemini_response_to_chat
from . import empty_health, failover
from .convert import apply_effort_suffix, chat_to_antigravity_request
from .rate_limit import AccountLease, AccountRateLimiter, _env_int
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

#: 通道 id，同时是 ``settings.json`` 里 ``provider_proxy`` 的键。抽成常量是因为
#: 多处出站客户端共用同一个 id，写字符串字面量迟早有一处拼错，而拼错的后果是
#: 「代理配置静默不生效」——排查时完全看不出来。
_PROVIDER_ID = "antigravity"

ENDPOINTS = (
    "https://daily-cloudcode-pa.googleapis.com",
    "https://cloudcode-pa.googleapis.com",
)
#: 流式：read 是「相邻两次读」的上限——首事件前（闸门在等）与流中卡死都按它断。
#: 实测（2026-10-03，266 条 gemini-3.8-flash）：首事件 p50 4.8s / p90 13s /
#: p99 57s（额度风暴窗口上游排队的怪胎，dur=240s 只吐 7 个 chunk），90s
#: 放过正常慢、掐掉排队怪胎换号重试。旧值 600s：一次挂死白等 10 分钟。
_TIMEOUT_STREAM = httpx.Timeout(connect=15.0, read=90.0, write=60.0, pool=15.0)
#: 非流式：一次 read 拿到全部响应 = 总时长上限。实测成功请求最长 16s，
#: 120s 已 7 倍余量；客户端（claude code 的小工具调用）挂死时 504 换号
#: 而不是干等 600s。
_TIMEOUT_NONSTREAM = httpx.Timeout(connect=15.0, read=120.0, write=60.0, pool=15.0)
#: 兼容旧名（health/一次性 client 等处仍引用）。
_TIMEOUT = _TIMEOUT_NONSTREAM
#: 单次请求积分估算的旁路探测（fetchAvailableModels）总超时。它在响应收尾处
#: 跑，排在 metrics 落库之前但不挡客户端（流已吐完/JSON 已在内存），给 8s
#: 足够一次 GET 级别的小请求；超时就当「读不到水位」，记 —。
_CREDIT_PROBE_TIMEOUT_S = 8.0

#: 积分探测的采样间隔：**每 N 条成功请求才探一次**（默认 5）。
#:
#: 为什么必须采样（2026-12-01 用户实报「加完周额度接口后 antigravity 不能用了」）：
#: 原来的实现是**每条**成功请求都在收尾处再打一次 ``fetchAvailableModels``，于是
#: 上游看到的调用量是真实用量的**两倍**，而且这个「聊一句、马上查一次额度」的
#: 固定节奏本身就是一个 bot 特征（真人的额度查询不会跟每条消息贴身绑定）。用户
#: 明确要求保留积分可见性、只降低探测频率，所以这里采样而不是关掉。
#:
#: 采样后水位落差覆盖的是**这 N 条**请求，不是当前这一条。归给谁有两种做法，
#: 这里选了「全记在触发探测的那一条」而不是按条均摊：积分图是按 ``credit_sum``
#: 累加日总量的（见 ``web/static/chart_credits.js``），分摊时其余 N-1 条都是
#: None，日总量只有真实值的 1/N，会系统性少报；记在一条上总量仍然准确，代价
#: 仅是单条粒度变粗。完整理由见 :meth:`AntigravityProvider._settle_frame`。
#:
#: 设成 1 = 回到「每条都探」的旧行为（排查时可以临时这么调，改完要重启）。
#:
#: 解析用 ``rate_limit._env_int`` 而不是裸 ``int()``：后者在模块级遇到
#: ``ANTIGRAVITY_CREDIT_PROBE_EVERY=abc`` 会直接 ValueError，**整个 provider
#: import 失败**——一个拼错的环境变量把通道彻底打死，而用户的意图多半只是
#: 「调一下频率」。那个解析器失败时回落到默认值，同模块的限流参数一直这么用。
_CREDIT_PROBE_EVERY = _env_int("ANTIGRAVITY_CREDIT_PROBE_EVERY", 5)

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


_QUOTA_NOTE = ("两组模型各自共享 5 小时 + 每周两个额度池（Gemini 组 / Claude+GPT 组），"
               "按 token 成本比例消耗。上游只在用量逼近池上限时才下调读数——"
               "显示 100% 代表两组池都接近满额，不是「没有额度」")

#: 是否允许本通道调用 Google 内部额度 RPC（``fetchAvailableModels`` /
#: ``retrieveUserQuotaSummary``）。**默认关**。
#:
#: 2026-12-02 Google 对 T3 Code 明确表态：第三方调用 ``cloudcode-pa`` 上这两个
#: 内部 RPC 会被标记账号（对方随后删除了相关调用）。而本通道此前：
#:
#: * **每条请求收尾**都打一次 ``fetchAvailableModels`` 估积分（``_credit_probe``）；
#: * 面板每次刷新对每个账号各打一次上面两个 RPC（``quota()``）。
#:
#: 前者频率与请求数同阶——真被判定成刷接口，赔的是整条通道。少一个「积分」列
#: 和额度面板，比把号打废划算，所以默认关。确认无风险后再用环境变量打开。
_QUOTA_RPC_ENABLED = os.environ.get("ANTIGRAVITY_QUOTA_RPC", "").strip() == "1"

#: 额度查询停用时的面板说明（前端按纯文案条渲染，不画进度条、不显示 0%）。
_QUOTA_DISABLED_NOTE = (
    "额度查询已停用：这两个接口是 Google 内部 RPC，第三方调用会被判定为非官方"
    "客户端（2026-12-02 起默认不查）。临时恢复：设 ANTIGRAVITY_QUOTA_RPC=1 后重启。")

#: 多账号额度并发查询：整轮 deadline + 常驻线程池。
#: 常驻（不是每轮新建）的理由见 trae/pat/quota.py：每轮新建 + shutdown(wait=False)
#: 会让慢轮线程留在后台累积；常驻池上限封顶，慢轮占名额、后续轮次自然排队。
_QUOTA_ROUND_DEADLINE_S = 8.0
_QUOTA_WORKERS = 4
_quota_pool: "concurrent.futures.ThreadPoolExecutor | None" = None
_quota_pool_lock = threading.Lock()


def _quota_executor() -> "concurrent.futures.ThreadPoolExecutor":
    global _quota_pool
    with _quota_pool_lock:
        if _quota_pool is None:
            _quota_pool = concurrent.futures.ThreadPoolExecutor(
                max_workers=_QUOTA_WORKERS, thread_name_prefix="ag-quota")
        return _quota_pool


def _quota_failure_notice(failed: int, total: int) -> dict[str, Any]:
    """部分账号额度查询失败时的说明条（UI 警告色展示；benefits 认 query_failed 走短缓存）。"""
    return {
        "label": "Antigravity 额度查询失败",
        "used": None,
        "total": None,
        "remaining": f"{failed}/{total} 个账号查询失败（网络或凭据问题；其余账号数据照常展示）",
        "percent": None,
        "reset_ts": None,
        "query_failed": True,
    }


def _exact_pools(
    fracs: list[tuple[float, float, str]]
) -> list[list[tuple[float, float, str]]]:
    """组内按 resetTime **精确**拆额度池：主池 + 其余每个不同 resetTime 一池。

    2026-11-15 两账号复测：同一池内所有变体的 ``resetTime`` **一模一样**
    （差 0 秒），不同池（gemini 的 5 小时池 vs ``gemini-4-argon`` 周池）差
    整整一周。旧实现按「与主池相差 > 1 天」的容差聚类，会把上游对同池的
    分钟级抖动并回主池——代价是「差几分钟的新池」也被并掉。既然同池严格
    相等，就直接按 resetTime 分组，不再需要容差。

    主池 = 组内出现次数最多的 resetTime（平票取更早的），其余按 resetTime
    升序排在后面。缺失 resetTime（0）的变体并回主池：它不代表另一池，只说明
    上游没给，单拎出来会碎成一行「无重置时间」的假池。
    """
    counts: dict[float, int] = {}
    for _frac, reset, _name in fracs:
        if reset:
            counts[reset] = counts.get(reset, 0) + 1
    if not counts:
        return [list(fracs)] if fracs else []
    main_reset = min(counts, key=lambda r: (-counts[r], r))
    main: list[tuple[float, float, str]] = []
    others: dict[float, list[tuple[float, float, str]]] = {}
    for item in fracs:
        reset = item[1]
        if not reset or reset == main_reset:
            main.append(item)
        else:
            others.setdefault(reset, []).append(item)
    pools = [main] if main else []
    pools.extend(others[r] for r in sorted(others))
    return pools


def _quota_pool_suffix(
    group: str, fracs: list[tuple[float, float, str]], *, multi_pool: bool
) -> str:
    """池标签后缀：同组多池时才加，让用户一眼分清同组的两个池。

    ``multi_pool`` 为假（该组只有一个池）时返回空串，标签维持「Gemini 组」/
    「Claude/GPT 组」原样，避免既有 UI/文案/断言无谓变动。多池时按池内是否含
    ``gemini-4-argon`` 命名——它是曾经单列成池的 Gemini 4 变体，名字好认；其余
    池统称「其余 Gemini 模型」，不硬编码会随上游变化的周期措辞。

    **这里不再写「5 小时池」**：2026-11-25 实测 Claude/GPT 组是周额度（见
    :func:`_quota_window_kind`），早先后缀里的「Claude/GPT 5 小时池」是错的。
    周期由每条额度条目自己的 ``window`` / ``reset_note`` 说，标签只管区分是哪个池。
    """
    if not multi_pool:
        return ""
    bases = {_strip_effort_suffix(name) for _, _, name in fracs}
    if any("gemini-4-argon" in b for b in bases):
        return "（Gemini 4 Argon）"
    if group == "gemini":
        return "（其余 Gemini 模型）"
    # Claude/GPT 组拆成多池时（opus 与 sonnet/gpt-oss 的 resetTime 不同），
    # 用池里的**模型名**区分。不能回成「（Claude/GPT）」——那与标签前缀重复，
    # 两个池都会叫「Claude/GPT 组（Claude/GPT）」而撞车，最后落到时间戳兜底，
    # 变成「Claude/GPT 组（Claude/GPT）（11-26 03:30 重置）」，又长又没信息。
    names = sorted(bases)
    shown = "、".join(names[:3]) + ("…" if len(names) > 3 else "")
    return f"（{shown}）"


#: 判为周额度的最小跨度。实测 5h 窗口最远 5h、周窗口最远 7 天，取 24h 落在中间。
_WEEKLY_WINDOW_MIN_GAP_S = 24 * 3600.0

#: 5 小时窗口「最远可能还有多久刷新」的上限。窗口本身是 5h，但上游 resetTime
#: 与本地时钟有秒级偏差、且采集与判定之间有延迟，留 1h 余量。
#: 落在 (_ROLLING_5H_MAX_GAP_S, _WEEKLY_WINDOW_MIN_GAP_S) 之间的跨度**两个已知
#: 窗口都解释不了**，不能硬套任何一个——见 :func:`_quota_window_kind` 的
#: 「中间地带」。这个区间 2026-11-25 的实测数据里**没有出现过**（5h 窗最大
#: 约 5h，周窗 27h+），是自审 PR #335 时 reviewer 指出的盲区。
_ROLLING_5H_MAX_GAP_S = 6 * 3600.0


def _summary_quota_items(summary: dict[str, Any], prefix: str) -> list[dict[str, Any]]:
    """把 retrieveUserQuotaSummary 的 groups/buckets 转成面板条目。"""
    groups = summary.get("groups")
    if not isinstance(groups, list):
        return []
    items: list[dict[str, Any]] = []
    for grp in groups:
        if not isinstance(grp, dict):
            continue
        display_name = str(grp.get("displayName") or "")
        buckets = grp.get("buckets")
        if not isinstance(buckets, list):
            continue
        group_label = "Claude/GPT 组" if "Claude" in display_name or "GPT" in display_name else (display_name or "配额组")
        desc = str(grp.get("description") or "").strip()
        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            frac_raw = bucket.get("remainingFraction")
            if frac_raw is None:
                continue
            try:
                frac = max(0.0, min(1.0, float(frac_raw)))
            except (TypeError, ValueError):
                continue
            win_raw = str(bucket.get("window") or "").lower()
            if win_raw == "weekly":
                win_kind = "weekly"
                win_suffix = "周额度"
                reset_note = "每周额度窗口"
            elif win_raw == "5h":
                win_kind = "rolling_5h"
                win_suffix = "5h 额度"
                reset_note = "5 小时滚动窗口"
            else:
                win_kind = "unknown"
                win_suffix = str(bucket.get("displayName") or win_raw or "额度")
                reset_note = ""
            used_frac = max(0.0, min(1.0, 1.0 - frac))
            pct = round(used_frac * 100, 2)
            reset_ts = _iso_to_epoch(bucket.get("resetTime")) or None
            if win_kind == "weekly":
                # 周额度上游只给比例、不给绝对总量，用 percent 口径只展示百分比，
                # 避免和 5h 池一样显示「千分比总/剩余」造成误解。
                item_numbers: dict[str, Any] = {
                    "used": None,
                    "total": 100,
                    "remaining": None,
                    "unit": "percent",
                    "percent": pct,
                }
            else:
                used_pm = round(used_frac * 1000, 1)
                rem_pm = round(1000 - used_pm, 1)
                item_numbers = {
                    "used": used_pm,
                    "total": 1000,
                    "remaining": rem_pm,
                    "unit": "permille",
                    "percent": pct,
                }
            items.append({
                "label": f"{prefix}{group_label} · {win_suffix}",
                **item_numbers,
                "expire_ts": None,
                "reset_ts": reset_ts,
                "reset_note": reset_note,
                "window": win_kind,
                "note": desc or f"{group_label} {win_suffix}",
            })
    return items


def _quota_window_kind(reset_epoch: float, *, now: float | None = None
                       ) -> tuple[str, str]:
    """按 resetTime 距今的跨度判断这个池是「周额度」还是「5 小时滚动窗口」。

    返回 ``(window, reset_note)``：前者是机器口径（``weekly`` / ``rolling_5h`` /
    ``unknown``），后者是给人看的一句说明。

    ## 为什么看跨度而不是看组名

    上游没有「这是周池」的字段，周期信息只在 ``resetTime`` 里。2026-11-25
    实测（3 个账号 + 历史日志逐分钟对账）：

    * Gemini 组：``resetTime`` = 最近一次触达 + 5h，滚动窗口；
    * Claude/GPT 组：``resetTime`` = **本窗口首次触达 + 7 天**。
      slayadmos 当前周首条 Claude 调用 11-19 03:30:03 → resetTime 11-26 03:30；
      ethanspiring 04:01:03 → 11-26 04:00。两个账号都精确吻合。

    不能按组名写死「Claude 就是周额度」：**没在本周用过 Claude 的账号是满额的**，
    这时上游给的 resetTime 跟 Gemini 一样落在几小时后（实测 lingyibin：
    Claude 100%、resetTime 05:13）。那种情况它确实还没进周窗口，标「5 小时」
    才对。所以只认跨度。

    ## 中间地带：两个窗口都解释不了时，不硬套

    跨度在 6h~24h 之间时，既超过 5 小时窗口的上限、又够不到周窗口，说明上游
    出现了我们没见过的周期（加新档位、时钟漂移、或数据异常）。这时返回
    ``unknown`` 并只陈述事实（「约 N 小时后刷新」）。

    为什么不归到 rolling_5h：文案会是「5 小时滚动窗口，约 20 小时后刷新」——
    一句话自相矛盾，而「文案与事实不符」正是本次要修的问题本身。
    为什么不归到 weekly：没依据说它是 7 天窗口，可能 8 小时后就回满，让用户
    白白省着用。认不出就说认不出，比编一个强。

    ``reset_epoch`` 为 0（上游没给 resetTime）→ ``unknown``，不编周期。
    """
    if not reset_epoch or reset_epoch <= 0:
        return "unknown", "上游未给出重置时间，无法判断额度周期"
    now = time.time() if now is None else now
    gap = reset_epoch - now
    if gap >= _WEEKLY_WINDOW_MIN_GAP_S:
        days = gap / 86400.0
        when = (f"{days:.1f} 天" if days < 3 else f"{days:.0f} 天")
        return ("weekly",
                f"周额度：本窗口自首次使用起 7 天，约 {when}后回满"
                "（不是 5 小时滚动窗口，等几小时不会回来）")
    if gap > _ROLLING_5H_MAX_GAP_S:
        # 两个已知窗口都解释不了：只陈述事实，不下结论
        return ("unknown",
                f"约 {gap / 3600.0:.0f} 小时后刷新（既不像 5 小时窗口、也够不到"
                "周窗口，周期未知——可能是上游新增了档位）")
    if gap > 0:
        return ("rolling_5h",
                f"5 小时滚动窗口，约 {gap / 3600.0:.0f} 小时后刷新（从最近一次使用起算）")
    return ("rolling_5h", "5 小时滚动窗口，即将刷新")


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


def _iso_to_epoch(value: Any) -> float:
    """上游 ISO 时间（``2026-10-02T20:28:46Z``）→ epoch 秒；解析失败返回 0。"""
    raw = str(value or "").strip()
    if not raw:
        return 0.0
    try:
        from datetime import datetime

        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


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
        if not _QUOTA_RPC_ENABLED:
            # 目录发现也是 fetchAvailableModels：开关关着就不能偷偷绕过去打。
            # 抛错而不是返回旧目录——模型页「重新拉取」要让用户看到为什么没动，
            # 静态 models.json 目录原样保留，聊天转发不受影响。
            raise RuntimeError(
                "Antigravity 模型目录刷新已停用（会调用 Google 内部 fetchAvailableModels）；"
                "设 ANTIGRAVITY_QUOTA_RPC=1 并重启可恢复")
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

        # failover 循环：按登录顺位尝试可用账号（429/403/凭据失效 → 冷却换号）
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
                last_detail, diag = await _error_detail_with_extras(resp, stream)
                retry_after = resp.headers.get("Retry-After")
                reason = (f"HTTP {resp.status_code}"
                          f"{(': ' + last_detail) if last_detail else ''}")
                if diag:
                    reason += f" [{diag}]"
                elif resp.status_code == 429 and not retry_after:
                    # 裸 429：既没有 Retry-After、也没有 error.details。标准配额
                    # 窗口的 429 通常带 "Resets in …"，裸 429 更像上游的风控/
                    # 地区资格拒绝（2026-12-02 实测：额度读数满额、三个号同时
                    # 429、连一条消息的请求也挂）。标出来，下次不用从"额度满却
                    # 429"开始猜。
                    reason += " [裸429: 无Retry-After/无details]"
                if resp.status_code == 429:
                    failover.mark_model_cooldown(
                        acct.id, upstream_model,
                        retry_after=retry_after or failover.parse_reset_delay_after(last_detail),
                        reason=reason,
                    )
                else:
                    failover.mark_cooldown(
                        acct.id,
                        retry_after=retry_after,
                        blacklist=failover.is_blacklist_signal(
                            resp.status_code, last_detail),
                        reason=reason,
                    )
                await _drain_and_close(resp, stream)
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
                if gate.code == 429:
                    failover.mark_model_cooldown(
                        acct.id, upstream_model,
                        retry_after=failover.parse_reset_delay_after(gate.message),
                        reason=reason,
                    )
                elif gate.code >= 500:
                    failover.mark_cooldown(acct.id, reason=reason)
                else:
                    failover.mark_cooldown(
                        acct.id,
                        blacklist=failover.is_blacklist_signal(
                            gate.code, gate.message),
                        reason=reason,
                    )
                await _drain_and_close(gate.resp, stream, gate.lines)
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
                detail = await _error_detail(resp, stream)
                await resp.aclose()
                return resp, _Gate(resp=resp, account_error=True,
                                   code=resp.status_code, message=detail)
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
                    return _Gate(resp=resp, account_error=True, code=code,
                                 message=str(err.get("message") or ""))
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
                        return _Gate(resp=resp, account_error=True, code=code,
                                     message=str(err.get("message") or ""), lines=lines)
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
        """免费额度：fetchAvailableModels 带各模型剩余比例（可画真进度条）。

        同一组（gemini / claude-gpt）内模型共享 weekly + 5h 双池；上游把
        ``quotaInfo.remainingFraction``（0~1，两池取当前的合成水位）记在
        每个模型变体上（gemini 系按 effort 后缀分条）。这里按 upstream 名
        前缀归模型、按组聚合，组内取最小值代表该组水位。展示约定与前端
        ``quotaItemHtml`` 对齐：``percent`` 是**已用**百分比（进度条语义）、
        ``remaining/total`` 用千分制（0.9987 → 998.7/1000，小数看着直观）。

        多账号：并发查（常驻线程池 min(4,n) + 整轮 deadline 兜底），每账号
        两条（Gemini 组 / Claude+GPT 组），label 带 ``AG #N · `` 前缀供前端
        分组；个别账号失败不拖垮整页，插 ``query_failed`` 说明条（benefits
        层认这个标记走短缓存，网络恢复后尽快自愈）。拿不到退化为静态说明，
        不画假进度条。
        """
        accounts = list_accounts()
        if not accounts:
            return None
        if not _QUOTA_RPC_ENABLED:
            # 直接返回说明条：不打 ``fetchAvailableModels`` / ``retrieveUserQuotaSummary``。
            cred = load_account_cred(accounts[0].id) or {}
            return {
                "items": [{
                    "label": _QUOTA_DISABLED_NOTE,
                    "used": None,
                    "total": None,
                    "remaining": None,
                    "percent": None,
                    "reset_ts": None,
                    "expire_ts": None,
                    "unit": None,
                }],
                "level": str(cred.get("tier_name") or cred.get("tier") or "free-tier"),
            }
        multi = len(accounts) > 1

        if multi:
            pool = _quota_executor()
            futures = [pool.submit(self._quota_one, a, i + 1, multi=True)
                       for i, a in enumerate(accounts)]
            deadline = time.monotonic() + _QUOTA_ROUND_DEADLINE_S
            items: list[dict[str, Any]] = []
            failures = 0
            for fut in futures:  # 按 failover 顺位收集，UI 顺序稳定
                try:
                    its, ok = fut.result(timeout=max(deadline - time.monotonic(), 0.05))
                except Exception as exc:  # noqa: BLE001 - 超时/异常账号都算失败
                    # 不能静默：2026-10-03 重启后「2/2 个账号查询失败」30s 自愈，
                    # 日志里却一片空白（except 吞了），用户问起无从查起。
                    log.warning("antigravity quota 账号采集失败: %s: %s",
                                type(exc).__name__, exc)
                    its, ok = [], False
                if ok:
                    items.extend(its)
                else:
                    failures += 1
            if failures:
                items.insert(0, _quota_failure_notice(failures, len(accounts)))
        else:
            its, ok = self._quota_one(accounts[0], 1, multi=False)
            items = its if (ok and its) else [{
                "label": _QUOTA_NOTE,
                "used": None,
                "total": None,
                "remaining": None,
                "percent": None,
                "reset_ts": None,
                "expire_ts": None,
                "unit": None,
            }]
        cred = (load_account_cred(accounts[0].id) if accounts else None) or {}
        return {
            "items": items,
            "level": str(cred.get("tier_name") or cred.get("tier") or "free-tier"),
        }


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
        try:
            summary = _run_sync(lambda: self._fetch_quota_summary_safe(acct.id))
        except Exception:  # noqa: BLE001 - 摘要接口失败时回退 fetchAvailableModels
            summary = {}
        prefix = f"AG #{index} · " if multi else ""
        items = self._quota_items_from(data, prefix)
        summary_items = _summary_quota_items(summary if isinstance(summary, dict) else {}, prefix)
        if summary_items:
            has_claude = any("Claude/GPT" in str(it.get("label") or "") for it in summary_items)
            has_gemini = any("Gemini" in str(it.get("label") or "") for it in summary_items)
            items = [
                it for it in items
                if not (has_claude and "Claude/GPT" in str(it.get("label") or ""))
                and not (has_gemini and "Gemini" in str(it.get("label") or ""))
            ]
            items = summary_items + items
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
        """上游模型名 → 它所在的额度池键（同一 resetTime 聚类的池共用）。

        键形如 ``gemini|1731200000``（组 | 该池 resetTime 秒）。与面板
        ``_quota_items_from`` 用同一套 ``_exact_pools`` 拆分，保证「面板上那一条」
        和「估算用的那一池」是同口径。读不到该模型的水位时返回空串。
        """
        rows: dict[str, dict[str, tuple[float, float]]] = {}  # 组 → {模型名: (frac, reset)}
        for m in self._models:
            base = str(m.get("upstream") or m["id"])
            group = str(m.get("group") or "gemini")
            for key, q in (data.get("models") or {}).items():
                if not (key == base or key.startswith(f"{base}-")):
                    continue
                if not isinstance(q, dict):
                    continue
                info = q.get("quotaInfo") or {}
                frac = info.get("remainingFraction")
                if not isinstance(frac, (int, float)):
                    continue
                rows.setdefault(group, {})[key] = (float(frac), _iso_to_epoch(info.get("resetTime")))
        for group, by_name in rows.items():
            # 调用方通常传上游真名（带 effort 后缀），但也容忍裸基名：同一基名的
            # 各变体必在同一池里，取任一变体即可。
            key = upstream_model
            if key not in by_name:
                key = next((n for n in by_name if n.startswith(f"{upstream_model}-")), "")
            if not key:
                continue
            reset = by_name[key][1]
            if not reset:
                return f"{group}|{upstream_model}"  # 无 resetTime：退化成单模型键
            fracs = [(f, r, n) for n, (f, r) in by_name.items()]
            for pool in _exact_pools(fracs):
                if key in {n for _, _, n in pool}:
                    return f"{group}|{int(reset)}"
        return ""

    async def _settle_frame(
        self, account_id: str, upstream_model: str,
        frame: dict[str, Any] | None,
        prompt_tokens: int | None, completion_tokens: int | None,
    ) -> float | None:
        """响应收尾的积分结算入口（流式/非流式共用）。

        **采样**探一条：每 ``_CREDIT_PROBE_EVERY`` 条成功请求才查一次池水位
        （固定连接），把「上次探测至今」的水位落差换成积分写进本帧的
        ``ag_credit``，再由 observability 落库。没轮到的请求返回 None（面板记 —）。

        为什么落差记在**最后一条**上、而不是按条数均摊：积分图按 ``credit_sum``
        累加每天的总量（见 ``web/static/chart_credits.js``）。若把落差除以 N，
        剩下 N-1 条都是 None，日总量就只有真实值的 1/N，图表会系统性少报——
        比单条数字偶尔偏大严重得多。记在触发探测的那一条上，日/月合计仍然准确，
        代价只有「单条粒度变粗」：每 N 条里第 N 条是区间均值级的数，其余是 —。

        首次观测 / 连接刚重建 / 水位没动时返回 None（面板记 —），不拿 0 冒充
        「免费」。
        """
        if not self._should_probe(account_id):
            return None
        total = int(prompt_tokens or 0) + int(completion_tokens or 0)
        credit, _ = await self._credit_probe(
            account_id, upstream_model, tokens=total)
        if credit is not None and isinstance(frame, dict):
            frame["ag_credit"] = credit
        return credit

    def _should_probe(self, account_id: str) -> bool:
        """本次收尾是否该真查水位（按账号计数的采样闸门）。

        计数放实例而不是模块级：provider 与主事件循环同生命周期，和
        ``_probe_client`` 同一套前提（测试里也要能一个实例一份状态）。
        读+写之间没有 await，协程切换不会插进来，不需要额外加锁。

        ``_CREDIT_PROBE_EVERY=1`` 时恒真——排查「积分怎么不动了」时可以临时
        调回逐条探测，不用改代码。
        """
        every = max(1, _CREDIT_PROBE_EVERY)
        if every == 1:
            return True
        seen = self._probe_since.get(account_id, 0) + 1
        if seen >= every:
            self._probe_since[account_id] = 0
            return True
        self._probe_since[account_id] = seen
        return False

    async def _credit_probe(
        self, account_id: str, upstream_model: str,
        tokens: int = 0,
    ) -> tuple[float | None, float | None]:
        """查一次池水位，把「上次探测至今」的消耗结出来（由采样闸门调用）。

        返回 ``(credit, observed_ts)``：

        * ``credit``：估算积分；首次观测 / 读不到 / 水位没动（含刚换过连接）/
          水位回落 / 落差小到 round(2) 归零 都为 None（面板显示 —，
          不拿 0 冒充「免费」）。
        * ``observed_ts``：本次观测时刻（epoch 秒），仅供诊断。

        ``tokens`` 是触发本次探测那条请求的总 token（prompt + completion），
        不参与换算。

        注意这里的落差是**上次探测至今若干条请求**的合计（默认 5 条），不是
        单独这一条的——按条均摊会让日总量少报，理由见 :meth:`_settle_frame`。

        任何异常都吞掉：估算只是旁路，不能把已经成功的请求变成失败。
        """
        from ..core.credit_estimate import record_quota_mark

        if not _QUOTA_RPC_ENABLED:
            # 内部 RPC 默认关：估算依赖 fetchAvailableModels，宁可这一列显示「—」。
            return None, None

        try:
            data = await asyncio.wait_for(
                self._fetch_watermark(account_id),
                timeout=_CREDIT_PROBE_TIMEOUT_S,
            )
            pool = self._pool_key(data, upstream_model) if data else ""
            if not pool:
                return None, None
            after = None
            q = (data.get("models") or {}).get(upstream_model)
            if isinstance(q, dict):
                frac = (q.get("quotaInfo") or {}).get("remainingFraction")
                if isinstance(frac, (int, float)) and not isinstance(frac, bool):
                    after = float(frac)
            return record_quota_mark(account_id, pool, after, tokens=tokens)
        except Exception as exc:  # noqa: BLE001 - 旁路，绝不影响主链路
            log.debug("antigravity 积分估算失败（忽略）: %s: %s", type(exc).__name__, exc)
            return None, None

    def _quota_items_from(self, data: dict[str, Any], prefix: str) -> list[dict[str, Any]]:
        """fetchAvailableModels 响应 → 按**额度池**聚合的额度条目（prefix 拼在 label 前）。

        上游对同一池内每个模型变体回**同一个** ``remainingFraction`` + ``resetTime``
        （满额时恒为 1，且只在逼近池上限时才下调），没有分池字段、也没有任何接口
        能查到每周池的剩余（``retrieveUserQuota`` 返回同一份数据，
        ``fetchUserStatus``/``fetchCredits``/``getUserQuota`` 均 404）。

        **池的判据是 ``resetTime``**（按秒级字面值精确相等拆池）：

        * 2026-11-15 实测：gemini-4-argon 三档的 ``resetTime`` 落在下周一，
          与其余 Gemini（5 小时窗口）差整整一周，是独立的一池；
        * **2026-11-25 复测：argon 与其余 Gemini 的 ``resetTime`` 已完全相同**
          （都是同一个 5 小时刷新点），上游把它并回了主池。所以这里不能写死
          「argon 是独立池」——它只是**可能**独立，判据始终是 resetTime 是否相等。

        早先只按 ``group``（gemini / claude-gpt）聚合，把 argon 并进「Gemini 组」，
        组内取 min 后 argon 的独立水位被 hydrogen 掩盖——界面上的「Gemini 组」其实
        是两池混成一个数。这里在组内再按 ``resetTime`` **精确相等**拆池
        （``_exact_pools``，与积分估算同一把尺子），每池一条：

        * 组内**频次最高**的 resetTime 是主池（其余 Gemini / Claude+GPT 都是它）；
        * **其余每个不同的 resetTime 各成一池**（argon 实测比主池晚整整一周，同池
          内各变体的 resetTime 秒级字面值完全相等）；
        * resetTime 缺失的并回主池——上游可以对个别变体省略 resetTime，不能让
          界面碎成一堆单模型条目。

        不设「差多少分钟才算另一池」的容差阈值：旧版 ``_QUOTA_SEPARATE_POOL_MIN_GAP_S``
        会把只差几分钟的独立池并进主池，而实测差异要么是 0、要么是整周。

        * 池内取**最紧水位**（min）作为该池读数，并把「谁最紧」记进 note；
        * ``reset_ts`` 取池内任一**带 resetTime** 的模型的值（它只是该池下一次
          滚动刷新点，不代表每周池重置）；
        * ``used`` 由 ``1 - frac`` 反推成千分制，与 ``remaining/total`` 同量纲：
          上游只给剩余，这是唯一诚实的「已用」口径。
        """
        upstream = data["models"]
        # group -> [(frac, reset_epoch, upstream_model_name)]
        by_group: dict[str, list[tuple[float, float, str]]] = {}
        for m in self._models:
            base = str(m.get("upstream") or m["id"])
            for key, q in upstream.items():
                if key != base and not key.startswith(f"{base}-"):
                    continue  # 变体名（-low/-medium/-high/-tiered）也算这个模型的
                if not isinstance(q, dict):
                    continue
                info = q.get("quotaInfo") or {}
                frac = info.get("remainingFraction")
                if not isinstance(frac, (int, float)):
                    continue
                reset = _iso_to_epoch(info.get("resetTime"))
                by_group.setdefault(str(m.get("group") or "gemini"), []).append(
                    (float(frac), reset, key))
        # (group, 池序) -> fracs；池序 0 是主池，其余按 reset 升序。
        # resetTime 不同的才是独立池（2026-11-15 实测 gemini-4-argon 是单列的
        # 周池），用与积分估算同一把尺子 _exact_pools 拆，不靠聚类容差合并。
        ordered: list[tuple[str, list[tuple[float, float, str]]]] = []
        for group in sorted(by_group):
            ordered.extend((group, pool) for pool in _exact_pools(by_group[group]))
        # 每个 group 下有几个池：>1 时需要标签带池的区分后缀，否则沿用旧标签。
        pools_per_group: dict[str, int] = {}
        for group, _fracs in ordered:
            pools_per_group[group] = pools_per_group.get(group, 0) + 1
        items: list[dict[str, Any]] = []
        seen_labels: set[str] = set()
        for group, fracs in ordered:
            pool_suffix = _quota_pool_suffix(group, fracs, multi_pool=pools_per_group[group] > 1)
            label = ("Gemini 组" if group == "gemini" else "Claude/GPT 组") + pool_suffix
            # 兜底：多池但两个池都落到同一个通用后缀（上游换了模型名 / 冒出新的独立池
            # 模型，认不出是哪个池），标签会撞车，面板上两行分不清。撞车时改用该池的
            # 下次重置时刻做区分，保证 label 唯一。
            if label in seen_labels:
                pool_reset = next((t for _, t, _ in fracs if t > 0), 0)
                stamp = (time.strftime("%m-%d %H:%M", time.localtime(pool_reset))
                         if pool_reset else "无重置时间")
                label = f"{label}（{stamp} 重置）"
            seen_labels.add(label)
            worst_frac, worst_reset, worst_model = min(fracs, key=lambda t: t[0])
            # worst_frac 钳到 [0,1]：上游理论上只发 0~1，但发过 >1（观察到的余量）
            # 会让 remaining>total、used 为负、percent 负值，前端渲染成「剩 1,500 /
            # 1,000 · 已用 -50%」。钳一下，让越界值退化成满额/用尽两端。
            frac = min(max(worst_frac, 0.0), 1.0)
            # 组内模型清单（upstream 变体名去 effort 后缀去重），供面板展示「这组管着谁」
            names = sorted({_strip_effort_suffix(n) for _, _, n in fracs})
            # 满额判定与展示口径**同源**：拿 round 后的 remaining 判，别拿原始 frac——
            # 否则 0.99995 会一边显示「剩 1000 / 1000 · 已用 0%」一边说「组内最紧的是 X」，
            # 同一行自相矛盾。比的是「看起来满没满」，所以按看起来的数判。
            remaining = round(frac * 1000, 1)
            full = remaining >= 1000
            tightness = ("满额（组内各模型均为 100%）" if full
                         else f"组内最紧的是 {worst_model}")
            # resetTime 取**该组任意一个带 resetTime 的模型**的值，再退一步取组内
            # 最紧模型的 resetTime，都没有才 None。
            reset = next((t for _, t, _ in fracs if t > 0), 0) or worst_reset
            # 这个池是「5 小时滚动」还是「周额度」——**看 resetTime 距今的跨度**，
            # 不按 group 名写死。
            #
            # 2026-11-25 实测（3 个账号 + 历史日志逐分钟对账）：上游没有单独的
            # 周池字段，周额度藏在 resetTime 的跨度里——
            #   * Gemini 组：resetTime = 最近一次触达 + 5h（滚动窗口）；
            #   * Claude/GPT 组：resetTime = **本窗口首次触达 + 7 天**。
            #     证据：slayadmos 当前周首条 Claude 调用 11-19 03:30:03，上游
            #     resetTime 是 11-26 03:30；ethanspiring 04:01:03 → 11-26 04:00。
            #     两个账号都精确吻合。此后 6 天没用，水位停在 1.9% 不动。
            # 所以此前把所有池都标成「下一个 5 小时窗口刷新点」是错的：Claude
            # 那条其实是「周额度还剩 1.9%，周四 03:30 才回满」，用户看着
            # 「5 小时后重置」以为等等就回来了。
            #
            # 用跨度而不是 group 名判断，是因为没用过 Claude 的账号（满额）
            # resetTime 跟 Gemini 一样落在几小时后——那种情况标成 5 小时是对的
            # （它确实还没进周窗口）。阈值取 24h：5h 窗口最远 5h，周窗口最远 7 天，
            # 中间没有灰区。
            window_kind, window_note = _quota_window_kind(reset)
            items.append({
                # 解释性文字不塞 label（曾把整句塞进来，面板窄卡里 label 挤得日期
                # 换行、右侧「已用 0%」也断行——用户截图骂丑）。挪 note 字段给前端
                # 渲染成说明行 / title。
                "label": f"{prefix}{label}",
                "note": (f"本池包含：{'、'.join(names)}。按 token 成本比例消耗；"
                         f"上游只在逼近池上限时才下调读数，此处取池内最紧水位，{tightness}"),
                "models_in_group": names,
                "used": round((1 - frac) * 1000, 1),
                "total": 1000,
                "remaining": remaining,
                "percent": round((1 - frac) * 100, 2),  # 前端 percent=已用
                # weekly/5h 是周期重置，不是权益到期：不给 expire_ts，
                # 否则「5 小时后重置」会被到期横幅误报成「5 小时后到期」
                "reset_ts": reset or None,
                # 说明「这个时间点到底是什么」，前端拼进 reset 文案的 title
                "reset_note": window_note,
                # 给前端/排序用的机器口径：``weekly`` / ``rolling_5h`` / ``unknown``
                "window": window_kind,
                "expire_ts": None,
                "unit": "permille",
            })
        return items

    async def _fetch_quota_summary_safe(self, account_id: str) -> dict[str, Any]:
        """POST /v1internal:retrieveUserQuotaSummary（独立 5h/weekly 摘要，失败静默回退）。"""
        from .fingerprint import auth_headers

        if not _QUOTA_RPC_ENABLED:
            return {}

        try:
            token, _cred = await asyncio.to_thread(ensure_account_token, account_id)
            async with core_net.provider_async_client(_PROVIDER_ID, timeout=_TIMEOUT) as client:
                resp = await self._send_with_fallback(
                    client, "retrieveUserQuotaSummary", {}, auth_headers(token), stream=False
                )
                try:
                    if resp.status_code >= 400:
                        _warn_quota_summary_failure(account_id, resp.status_code)
                        return {}
                    data = resp.json()
                    return data if isinstance(data, dict) else {}
                finally:
                    await resp.aclose()
        except Exception as exc:  # noqa: BLE001 - 摘要接口失败时回退 fetchAvailableModels
            # 网络层失败（超时/连接重置）也要可见：接口被上游「掐掉」未必是
            # 4xx，异常路径静默的话，面板照常回退、日志却什么都没有。
            _warn_quota_summary_failure(account_id, None, exc=exc)
            return {}

    async def _fetch_available_models(self, account_id: str) -> dict[str, Any]:
        """POST /v1internal:fetchAvailableModels（带各模型配额剩余）。

        用一次性 client：本方法经 ``_run_sync`` 在临时事件循环里跑（/ui 线程），
        复用缓存的 ``self._client`` 会把连接池绑到这个短命 loop 上——loop 关闭
        后主循环的转发请求复用它就 ``RuntimeError: Event loop is closed``
        （未捕获 → internal error）。quota 是低频管理操作，新建开销可忽略。

        只给**面板**用。积分探测必须走 :meth:`_fetch_watermark`：本方法每次新建
        连接，而水位读数按连接缓存（见那里的实测），新建连接读到的快照会跳。
        """
        from .fingerprint import auth_headers

        token, _cred = await asyncio.to_thread(ensure_account_token, account_id)
        async with core_net.provider_async_client(_PROVIDER_ID, timeout=_TIMEOUT) as client:
            resp = await self._send_with_fallback(
                client, "fetchAvailableModels", {}, auth_headers(token), stream=False
            )
            try:
                if resp.status_code >= 400:
                    return {}
                return resp.json()
            finally:
                await resp.aclose()

    async def _fetch_watermark(self, account_id: str) -> dict[str, Any]:
        """积分探测专用：**固定一条长连接**读 fetchAvailableModels。

        为什么不能复用 :meth:`_fetch_available_models`（每次新建 client）——
        2026-11-16 实测（同一账号、同一模型，打 daily 端点）：

        * 每次新建连接读：``0.7551521 / 0.7562798 / 0.7592398`` 三者间**随机
          跳动**，甚至会「回升」，8 次采样里三个值都出现过；
        * 复用同一条连接连读 8 次：**恒为 0.7551521**，纹丝不动；
        * 在这条固定连接上发 4 条请求，每条收尾再读：``0.7562798 → 0.75617707
          → 0.7560655 → 0.7559592 → 0.7558411``，逐条**单调下降**，且每条落差
          与该条请求的体量对得上（260~310 token → 约 0.0001）。

        结论：水位是**按连接/接入节点缓存**的，换连接就换了一份快照。探测器若不
        固定连接，读到的相邻两点来自不同快照，差值毫无意义（这正是早先「网关路径
        水位在窄带里跳、同样代码直连却单调下降」的全部原因）。固定连接后，相邻两
        次读数之间的落差就是这两次之间真实发生的消耗。

        连接绑在本实例上（不是模块级）：provider 与主事件循环同生命周期，探测都在
        主循环里跑，不存在 ``Event loop is closed`` 那类跨 loop 复用。连接断了
        （``is_closed``）就换一条新的——新连接会重新铺基线，下一次读数不结算。
        """
        from .fingerprint import auth_headers

        if not _QUOTA_RPC_ENABLED:
            return {}

        token, _cred = await asyncio.to_thread(ensure_account_token, account_id)
        client = self._probe_client
        if client is None or client.is_closed:
            client = core_net.provider_async_client(_PROVIDER_ID, timeout=_TIMEOUT)
            self._probe_client = client
        resp = await self._send_with_fallback(
            client, "fetchAvailableModels", {}, auth_headers(token), stream=False
        )
        try:
            if resp.status_code >= 400:
                return {}
            return resp.json()
        finally:
            await resp.aclose()


# ---------------------------------------------------------------------------
# failover 支撑：token 错误转 HTTP / 闸门类型 / 流适配
# ---------------------------------------------------------------------------

def _primary_token() -> str:
    """主账号 token（quota/health 这类管理面用，不走 failover）。"""
    accounts = list_accounts()
    if not accounts:
        raise HTTPException(
            status_code=401,
            detail={"error": {"message": "antigravity 未登录", "type": "authentication_error"}},
        )
    try:
        return ensure_account_token(accounts[0].id)[0]
    except AuthError as exc:
        raise HTTPException(
            status_code=401,
            detail={"error": {"message": str(exc), "type": "authentication_error"}},
        ) from exc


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


@dataclass
class _Gate:
    """首事件闸门的判定结果。

    ``lines`` 是闸门持有的**在途行迭代器**（流式判定时创建的那个
    ``resp.aiter_lines()``）。httpx 响应流是一次性消费的：闸门读过之后
    再调 ``resp.aiter_lines()`` 会抛 StreamConsumed，剩余流全丢——所以
    后续「透传剩余流」（_ReplayStream）与「换号前排空」（_drain_and_close）
    都必须续跑这同一个迭代器，不能重新打开。
    """
    resp: httpx.Response
    committed: bool = False  # 已见语义事件：缓冲行必须透传，绝不重放
    buffered: list[str] = field(default_factory=list)  # 闸门期间缓冲的原始 SSE 行
    lines: AsyncIterator[str] | None = None  # 在途行迭代器（流式时非 None）
    payload: dict[str, Any] | None = None  # 非流式：解析好的 JSON
    account_error: bool = False  # 429/403 账号级错误：冷却换号
    code: int = 0
    message: str = ""
    eof: bool = False  # 语义事件前断流/EOF：假成功，换号
    timed_out: bool = False  # eof 的细分：读超时（区别于干净 EOF，调用方要短冷却）
    # 上游只给了 thinking/空内容（message=finishReason）。流式时是 eof 的细分；
    # 非流式没有 EOF 概念，复用同一字段表示「响应存在但无真负载」。
    empty: bool = False
    #: 空流/断流的**结构性证据**，只记形状不记正文（见 ``_empty_evidence``）。
    #: 没有它时 ``finishReason=n/a`` 这一个标签下混着至少四种完全不同的成因，
    #: 定位根因只能靠猜——2026-11-21 那次「重发一次仍空」就是因为看不出
    #: 到底是复用坏连接、非 SSE 错误体、还是 promptFeedback 拦截。
    evidence: dict[str, Any] = field(default_factory=dict)


class _ReplayStream:
    """闸门缓冲行 → 真实流的适配器（先补放缓冲，再接原流）。

    gemini 转换器只用 ``aiter_lines()``/``aclose()``，实现这两个就够了，
    转换器零改动。``lines`` 为闸门的在途迭代器（见 _Gate）：续跑它而不是
    重开 ``resp.aiter_lines()``，否则缓冲行往后的整条流会被 httpx 判为
    二次消费（#67 预存 bug：claude 流式因此完全空流）。
    """

    def __init__(self, resp: httpx.Response, buffered: list[str],
                 lines: AsyncIterator[str] | None = None,
                 on_close: Callable[[int | None, int | None],
                                    Awaitable[float | None]] | None = None,
                 lease: AccountLease | None = None) -> None:
        self._resp = resp
        self._buffered = list(buffered)
        self._lines = lines
        self._on_close = on_close
        self._lease = lease
        self._prompt: int | None = None
        self._completion: int | None = None
        self._probed = False

    def _note_usage(self, line: str) -> None:
        """从上游 SSE 行里挑 token 数（供结算估算判断「这条流真出了内容」）。

        上游每帧都可能带 ``usageMetadata``（累计值），取最后见到的为准；
        解析失败直接忽略——估算旁路不该因为半行 JSON 报错。
        """
        if "usageMetadata" not in line or not line.startswith("data:"):
            return
        try:
            obj = json.loads(line[len("data:"):].strip())
        except Exception:  # noqa: BLE001
            return
        meta = (obj.get("usageMetadata") if isinstance(obj, dict) else None) or {}
        if not isinstance(meta, dict):
            return
        p, c = meta.get("promptTokenCount"), meta.get("candidatesTokenCount")
        if isinstance(p, int) and not isinstance(p, bool):
            self._prompt = p
        if isinstance(c, int) and not isinstance(c, bool):
            self._completion = c

    async def aiter_lines(self) -> AsyncIterator[str]:
        for line in self._buffered:
            self._note_usage(line)
            yield line
        # 闸门流式路径必然带 lines（在途迭代器，续跑它而不是重开 resp）。
        # 没带时原响应可能已被消费过，重开不安全，只能到此为止——缓冲行已经
        # 全部放完，剩余部分不由本适配器兜底。
        if self._lines is not None:
            async for line in self._lines:
                self._note_usage(line)
                yield line

    async def aclose(self) -> None:
        try:
            if self._on_close is not None and not self._probed:
                self._probed = True
                try:
                    await self._on_close(self._prompt, self._completion)
                except Exception as exc:  # noqa: BLE001 - 旁路，绝不影响收尾
                    log.debug("antigravity 流式积分估算失败（忽略）: %s: %s",
                              type(exc).__name__, exc)
            await self._resp.aclose()
        finally:
            if self._lease is not None:
                self._lease.release()


async def _drain_and_close(resp: httpx.Response, stream: bool,
                           lines: AsyncIterator[str] | None = None) -> None:
    """读完丢弃响应体并关闭（换号前必须回收连接，别挂着半开流）。

    ``lines`` 给出时（闸门已消费过响应）续跑迭代器排空；否则才 ``aread()``
    ——对已消费的响应调 aread 会抛 StreamConsumed（异常在 finally 里 aclose
    之前炸出，换号路径被它带崩）。
    """
    try:
        if stream:
            try:
                if lines is not None:
                    async for _ in lines:
                        pass
                elif not resp.is_stream_consumed:
                    await resp.aread()
            except (httpx.HTTPError, httpx.StreamError):
                pass  # 反正是丢弃：排空途中断网不该把换号路径带崩
    finally:
        await resp.aclose()


async def _error_detail(resp: httpx.Response, stream: bool) -> str:
    """从错误响应体抽 ``error.message``（只用于日志/客户端报错文案）。"""
    try:
        if stream:
            await resp.aread()
        payload = resp.json()
    except Exception:  # noqa: BLE001 - 文案而已，拿不到就空着
        return ""
    err = payload.get("error") if isinstance(payload, dict) else None
    return str(err.get("message") or "") if isinstance(err, dict) else ""


#: 429/403 的 ``error.details`` 里值得留的字段。上游把真正原因放这儿
#: （quotaMetric 是哪一档配额、reason 是 RATE_LIMIT/QUOTA_EXHAUSTED…），
#: 而 ``error.message`` 永远是同一句 "Resource has been exhausted"。
_ERROR_DETAIL_KEYS = ("reason", "domain", "quotaMetric", "quotaId", "quotaValue")


async def _error_detail_with_extras(
    resp: httpx.Response, stream: bool,
) -> tuple[str, str]:
    """取 ``error.message`` 与 ``error.details`` 的紧凑摘要（429 诊断用）。

    **为什么需要它**：2026-12-02 antigravity 全线 429（三个号同时、连 1 条消息
    的请求也挂）时，日志里只有 "Resource has been exhausted (e.g. check
    quota)."，分不清是额度真耗尽、模型下架，还是地区/资格限制——排查只能靠猜。
    上游其实在 ``error.details`` 里给了结构化原因。

    **为什么只留摘要**：日志纪律不允许整段落 body。这里每个 detail 只取
    ``@type`` 与几个已知字段，整体截断 400 字符再附 sha256 前缀，既能对账
    又不会把上游原文（可能含内部字段）整段写进日志。
    """
    try:
        if stream:
            await resp.aread()
        payload = resp.json()
    except Exception:  # noqa: BLE001 - 诊断而已，拿不到就空着
        return "", ""
    err = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(err, dict):
        return "", ""
    message = str(err.get("message") or "")
    details = err.get("details")
    if not isinstance(details, list) or not details:
        return message, ""
    parts: list[str] = []
    for item in details[:5]:
        if not isinstance(item, dict):
            continue
        picked: dict[str, Any] = {
            "@type": str(item.get("@type") or "")[-60:],
        }
        for key in _ERROR_DETAIL_KEYS:
            if key in item:
                picked[key] = item[key]
        parts.append(json.dumps(picked, ensure_ascii=False))
    joined = "; ".join(parts)
    if not joined:
        return message, ""
    digest = hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]
    # 截断要看得出来是截断：切在 JSON 中间会留下半截 `{"@type"…`，既难读也
    # 容易被当成上游原始格式去对账。sha256 仍按**完整**串算，方便与上游对账。
    shown = joined if len(joined) <= 400 else joined[:400] + "…"
    return message, f"{shown} (sha256={digest})"


#: retrieveUserQuotaSummary 失败的告警节流（账号 → 上次告警时刻）。
#:
#: 面板每 5 分钟刷一次、3 个号就是每小时 36 次调用，失败时不能每次都刷屏；
#: 但也不能像原来那样只打 debug——2026-12-02 排查「额度读数满额却全线 429」
#: 时，完全看不出这个接口到底有没有被上游拒（被拒时面板会静默回退，看起来
#: 一切正常）。社区还报过 Google 对第三方调用该内部接口会标记账号
#: （T3 Code 已删除相关调用），所以这条链路是否被拒必须可见。
_QUOTA_SUMMARY_WARN_INTERVAL_S = 3600.0
_quota_summary_warned: dict[str, float] = {}


def _warn_quota_summary_failure(
    account_id: str, status: int | None, *, exc: BaseException | None = None,
) -> None:
    now = time.time()
    last = _quota_summary_warned.get(account_id, 0.0)
    if now - last < _QUOTA_SUMMARY_WARN_INTERVAL_S:
        return
    _quota_summary_warned[account_id] = now
    detail = f"HTTP {status}" if status is not None else (
        f"{type(exc).__name__}: {exc}" if exc is not None else "未知原因")
    log.warning(
        "antigravity 账号 %s retrieveUserQuotaSummary 失败 %s（面板回退到 "
        "fetchAvailableModels；该账号每小时只告警一次）",
        account_id, detail,
    )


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
