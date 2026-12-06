"""额度查询与积分估算的编排（antigravity）。

从 ``provider.py`` 拆出：这里都是原本挂在 ``AntigravityProvider`` 上的**编排**
方法（多账号并发、摘要接口回退、采样探测结算）。它们要拿 provider 的网络
客户端与探测状态，所以不放进 ``quota_items`` 那种纯函数模块，改成显式接收
``state``（即 provider 实例）；provider 上保留同名薄方法转发，调用点与测试
不用改。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import os
import threading
import time
from typing import Any

import httpx

from ..core import net as core_net
from . import quota_pools
from .credentials import ensure_account_token, list_accounts, load_account_cred  # noqa: F401
from .quota_items import quota_items_from
from .quota_pools import _exact_pools, _iso_to_epoch, _summary_quota_items

# 与 provider 模块共享、测试按旧路径 patch 的名字。运行时一律经
# ``_provider_mod()`` 现取，这里的绑定只是让 ``quota_flow._run_sync`` 这类
# 旧访问不至于 AttributeError。
_run_sync = None  # 由 provider 在导入后回填（见文件末尾）
from .rate_limit import _env_int

log = logging.getLogger(__name__)


def _provider_mod():
    """延迟取 provider 模块。

    测试普遍按 ``provider._xxx`` 旧路径 patch（``ensure_account_token`` /
    ``core_net`` / ``_CREDIT_PROBE_EVERY``），本模块直接 import 会攥着补丁前
    的旧对象，patch 静默失效。所有对「外部可 patch 名字」的访问都经过这里。
    """
    from . import provider as _mod
    return _mod


def _rpc_enabled() -> bool:
    """读 ``provider`` 模块上的开关（测试 monkeypatch 的是那个属性，不是本模块）。"""
    return bool(getattr(_provider_mod(), "_QUOTA_RPC_ENABLED", _QUOTA_RPC_ENABLED))


def _default_warn(account_id: str, status: int | None, *, exc: BaseException | None = None) -> None:
    """未注入回调时的最小实现（provider 会传入带节流的版本）。"""
    log.warning("antigravity 账号 %s retrieveUserQuotaSummary 失败 %s",
                account_id, f"HTTP {status}" if status is not None else type(exc).__name__)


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

#: 是否允许本通道调用**新增 / 高频**的 Google 内部 RPC。**默认关**。
#:
#: 只管两件事：
#:
#: * ``retrieveUserQuotaSummary``：2026-12-01 才加的 5h/周摘要接口，面板每次刷新
#:   对每个账号多打一次；
#: * ``_credit_probe`` / ``_fetch_watermark``：每条（或每 N 条）请求收尾打一次
#:   ``fetchAvailableModels`` 估积分，频率与请求数同阶。
#:
#: 2026-12-02 Google 对 T3 Code 表态：第三方调用 ``cloudcode-pa`` 的内部 RPC 会被
#: 标记账号。是否与本通道的 429 有因果尚未证实，所以这两处先停掉观察。
#:
#: **不管** ``fetchAvailableModels`` 本身：它从 #66（10-02）起就是额度面板与模型
#: 目录发现的数据源，官方 agy 客户端启动时也会调一次（agy 日志可见）。#451 曾把它
#: 一并停掉，结果额度面板整页没有账号卡、目录无法手动刷新——停多了。面板走
#: benefits 层 15 分钟缓存，每账号约每 15 分钟一次，量级与官方客户端相当。
_QUOTA_RPC_ENABLED = os.environ.get("ANTIGRAVITY_QUOTA_RPC", "").strip() == "1"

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

_QUOTA_NOTE = ("两组模型各自共享 5 小时 + 每周两个额度池（Gemini 组 / Claude+GPT 组），"
               "按 token 成本比例消耗。上游只在用量逼近池上限时才下调读数——"
               "显示 100% 代表两组池都接近满额，不是「没有额度」")


def build_quota(state: Any) -> dict[str, Any] | None:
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
    multi = len(accounts) > 1

    if multi:
        pool = _quota_executor()
        futures = [pool.submit(state._quota_one, a, i + 1, multi=True)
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
        its, ok = state._quota_one(accounts[0], 1, multi=False)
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


def pool_key(state, data: dict[str, Any], upstream_model: str) -> str:
    """上游模型名 → 它所在的额度池键（同一 resetTime 聚类的池共用）。

    键形如 ``gemini|1731200000``（组 | 该池 resetTime 秒）。与面板
    ``_quota_items_from`` 用同一套 ``_exact_pools`` 拆分，保证「面板上那一条」
    和「估算用的那一池」是同口径。读不到该模型的水位时返回空串。
    """
    rows: dict[str, dict[str, tuple[float, float]]] = {}  # 组 → {模型名: (frac, reset)}
    for m in state._models:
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

async def settle_frame(
    state, account_id: str, upstream_model: str,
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
    if not state._should_probe(account_id):
        return None
    total = int(prompt_tokens or 0) + int(completion_tokens or 0)
    credit, _ = await state._credit_probe(
        account_id, upstream_model, tokens=total)
    if credit is not None and isinstance(frame, dict):
        frame["ag_credit"] = credit
    return credit

def should_probe(state, account_id: str) -> bool:
    """本次收尾是否该真查水位（按账号计数的采样闸门）。

    计数放实例而不是模块级：provider 与主事件循环同生命周期，和
    ``_probe_client`` 同一套前提（测试里也要能一个实例一份状态）。
    读+写之间没有 await，协程切换不会插进来，不需要额外加锁。

    ``_CREDIT_PROBE_EVERY=1`` 时恒真——排查「积分怎么不动了」时可以临时
    调回逐条探测，不用改代码。
    """
    # 采样间隔每次现取 ``provider`` 模块上的同名常量，**不要**读本模块那份：
    # 测试普遍 `monkeypatch.setattr(provider_mod, "_CREDIT_PROBE_EVERY", 1)`，
    # 拆模块后这里攥着导入期旧值，patch 静默失效（踩过一次）。
    every = max(1, int(getattr(_provider_mod(), "_CREDIT_PROBE_EVERY", _CREDIT_PROBE_EVERY)))
    if every == 1:
        return True
    seen = state._probe_since.get(account_id, 0) + 1
    if seen >= every:
        state._probe_since[account_id] = 0
        return True
    state._probe_since[account_id] = seen
    return False

async def credit_probe(
    state, account_id: str, upstream_model: str,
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

    if not _rpc_enabled():
        return None, None

    try:
        data = await asyncio.wait_for(
            state._fetch_watermark(account_id),
            timeout=_CREDIT_PROBE_TIMEOUT_S,
        )
        pool = state._pool_key(data, upstream_model) if data else ""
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


async def fetch_quota_summary_safe(state, account_id: str, *,
                                   warn: Any = None) -> dict[str, Any]:
    """POST /v1internal:retrieveUserQuotaSummary（独立 5h/weekly 摘要，失败静默回退）。"""
    from .fingerprint import auth_headers

    if not _rpc_enabled():
        return {}

    try:
        token, _cred = await asyncio.to_thread(_provider_mod().ensure_account_token, account_id)
        async with _provider_mod().core_net.provider_async_client(_PROVIDER_ID, timeout=_TIMEOUT) as client:
            resp = await state._send_with_fallback(
                client, "retrieveUserQuotaSummary", {}, auth_headers(token), stream=False
            )
            try:
                if resp.status_code >= 400:
                    (warn or _default_warn)(account_id, resp.status_code)
                    return {}
                data = resp.json()
                return data if isinstance(data, dict) else {}
            finally:
                await resp.aclose()
    except Exception as exc:  # noqa: BLE001 - 摘要接口失败时回退 fetchAvailableModels
        # 网络层失败（超时/连接重置）也要可见：接口被上游「掐掉」未必是
        # 4xx，异常路径静默的话，面板照常回退、日志却什么都没有。
        (warn or _default_warn)(account_id, None, exc=exc)
        return {}

async def fetch_available_models(state, account_id: str) -> dict[str, Any]:
    """POST /v1internal:fetchAvailableModels（带各模型配额剩余）。

    用一次性 client：本方法经 ``_run_sync`` 在临时事件循环里跑（/ui 线程），
    复用缓存的 ``state._client`` 会把连接池绑到这个短命 loop 上——loop 关闭
    后主循环的转发请求复用它就 ``RuntimeError: Event loop is closed``
    （未捕获 → internal error）。quota 是低频管理操作，新建开销可忽略。

    只给**面板**用。积分探测必须走 :meth:`_fetch_watermark`：本方法每次新建
    连接，而水位读数按连接缓存（见那里的实测），新建连接读到的快照会跳。
    """
    from .fingerprint import auth_headers

    token, _cred = await asyncio.to_thread(_provider_mod().ensure_account_token, account_id)
    async with _provider_mod().core_net.provider_async_client(_PROVIDER_ID, timeout=_TIMEOUT) as client:
        resp = await state._send_with_fallback(
            client, "fetchAvailableModels", {}, auth_headers(token), stream=False
        )
        try:
            if resp.status_code >= 400:
                return {}
            return resp.json()
        finally:
            await resp.aclose()

async def fetch_watermark(state, account_id: str) -> dict[str, Any]:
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

    if not _rpc_enabled():
        return {}

    token, _cred = await asyncio.to_thread(_provider_mod().ensure_account_token, account_id)
    client = state._probe_client
    if client is None or client.is_closed:
        client = _provider_mod().core_net.provider_async_client(_PROVIDER_ID, timeout=_TIMEOUT)
        state._probe_client = client
    resp = await state._send_with_fallback(
        client, "fetchAvailableModels", {}, auth_headers(token), stream=False
    )
    try:
        if resp.status_code >= 400:
            return {}
        return resp.json()
    finally:
        await resp.aclose()


def _sync(factory):
    """走 provider 模块上的 ``_run_sync``（测试会 patch 它）。"""
    return _provider_mod()._run_sync(factory)
