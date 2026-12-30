"""管理 UI：状态查询接口（总览/统计/日志/打卡与额度）。

打卡后台循环的生命周期也挂在这里（uvicorn 启停钩子，原 ``web/ui.py`` 拆分）。
"""

from __future__ import annotations

import asyncio
import bisect
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import time
from typing import Any

from fastapi import HTTPException, Query, Request

from buddy_proxy import account_labels
from buddy_proxy.core import process_stats, usage_watch
from buddy_proxy.core import account_names as core_account_names
from buddy_proxy.core import settings as settings_mod
from buddy_proxy.core.state import app, get_state, _get_state_or_none
from buddy_proxy.web.model_list import load_models_from_local_config
from buddy_proxy.benefits import BenefitsManager
from buddy_proxy.codebuddy_provider.health import account_health as codebuddy_account_health

from .common import _ensure_local


# 上游 token 刷新和额度查询也使用 asyncio 默认线程池；其中等待账号锁的任务可能把
# 线程全部占住。管理页的本地日志查询必须有独立执行器，否则页面只剩骨架、连内存
# 饼图也一起无响应。线程数保持小而固定，避免筛选/翻页时无限创建磁盘读取任务。
_UI_QUERY_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="buddy-ui-query")
_UI_QUERY_TIMEOUT_S = 20.0
_ACCOUNT_NAME_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="buddy-ui-names")
_ACCOUNT_NAME_WAIT_S = 0.25
_account_name_snapshot: dict[str, str] = {}
_account_name_inflight = None


async def _run_ui_query(fn, *args, **kwargs):
    """在线程池里执行管理页本地 IO，超时时返回明确错误而非永久转圈。"""
    loop = asyncio.get_running_loop()
    call = partial(fn, *args, **kwargs)
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(_UI_QUERY_EXECUTOR, call), timeout=_UI_QUERY_TIMEOUT_S)
    # Python 3.10 的 asyncio.TimeoutError 还不是内置 TimeoutError 的别名。
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail={
            "error": {"message": "查询超时，请稍后重试", "type": "timeout"},
        }) from None


@app.get("/ui/api/usage-watch")
async def ui_usage_watch(request: Request, hours: int = Query(24, ge=1, le=720)):
    _ensure_local(request)
    metrics = getattr(get_state(), "metrics", None)
    if metrics is None:
        return usage_watch.aggregate(())
    return await _run_ui_query(metrics.usage_watch, hours)


@app.get("/ui/api/overview")
async def ui_overview(request: Request):
    _ensure_local(request)
    state = get_state()
    cb_health = ({"authenticated": True, "token_valid": True}
                 if state.mock_dir is not None else codebuddy_account_health("cn"))
    providers_health = {pid: p.health() for pid, p in getattr(state, "providers", {}).items()}

    default_model = getattr(state, "default_model", None)
    provider = model = None
    if default_model and "/" in default_model:
        provider, model = default_model.split("/", 1)
    elif default_model:
        model = default_model

    return {
        "uptime_seconds": int(time.time() - state.started_at),
        "authenticated": cb_health["authenticated"],
        "providers": providers_health,
        "default_provider": getattr(state, "default_provider", "codebuddy"),
        "default_model": {"provider": provider, "model": model, "raw": default_model},
        "runtime": getattr(state, "runtime_info", {}),
        # 设置文件健康度：损坏时前端顶部弹红色条幅。load_settings 会静默吞掉
        # 语法错误（容错需要），若不显式告知，用户只会看到「设置项全没了」。
        "settings": settings_mod.settings_health(),
        # 本机 Buddy Proxy 服务进程自身的 CPU/常驻内存；采集失败时结构里
        # available=False，前端显示「不可用」而不是假零，也不影响本接口其余字段。
        # 只有当前 Python 服务进程，不含 WorkBuddy 桌面应用（见 core/process_stats）。
        "process": process_stats.snapshot(),
    }


@app.get("/ui/api/process")
async def ui_process_stats(request: Request):
    """本机 Buddy Proxy 进程资源的轻量快照（总览页可见时低频轮询）。

    单独端点而不是复用 /ui/api/overview：后者会同步跑全部通道 health()
    （最坏各 3s 超时），资源卡 5s 轮询不该反复触发那串探测。
    """
    _ensure_local(request)
    return process_stats.snapshot()


@app.get("/ui/api/stats")
async def ui_stats(request: Request):
    _ensure_local(request)
    state = get_state()
    metrics = getattr(state, "metrics", None)
    if metrics is None:
        return {"models": [], "daily": [], "model_daily": [], "recent": [], "summary": {}, "credits_map": {}}
    snap = metrics.snapshot(days=30)
    _inject_dumate_credits(snap)
    # 积分图按账号展开要显示名（不是裸 id）。与 /ui/api/logs 用同一套解析，
    # 否则同一个账号在日志表和积分图里会显示成两个东西。空表时前端回退到 id。
    try:
        snap["credits_accounts"] = await _account_names_for_ui()
    except Exception:  # noqa: BLE001 - 名字只是展示增强，不能打挂统计接口
        snap["credits_accounts"] = {}

    def _credits_tag(v: Any) -> Any:
        """倍率统一成展示字符串：数字（如 qoder 的 price_factor 0.2）补「x」前缀，
        目录里本就是 "x1.83 credits" 这类字符串的原样保留。"""
        if isinstance(v, (int, float)):
            return f"x{v:g}"
        return v

    # 模型积分倍率，按「通道/模型」为键——同一模型跨通道倍率不同
    # （如 glm-5.3 在 codebuddy 是 x0.79、trae 是 x0.40）。CodeBuddy 走
    # models_config，其余通道取各自 models() 声明的 credits。
    snap["credits_map"] = {}
    for m in load_models_from_local_config():
        # `is not None` 而非真值判断：0.0 是合法倍率（免费模型），真值判断会吞掉
        if m.get("credits") is not None:
            snap["credits_map"][f"codebuddy/{m['id']}"] = m.get("credits")
    for p in getattr(state, "providers", {}).values():
        prefix = f"{p.id}/"
        for m in p.models():
            if m.get("credits") is not None:
                mid = str(m.get("id") or "")
                # models() 的 id 可能已带「provider/」前缀（如 qoder 的
                # to_openai_model），剥掉再拼键——否则键变成 qoder/qoder/x，
                # 前端按「provider/裸名」查永远落空，倍率从来不显示
                if mid.startswith(prefix):
                    mid = mid[len(prefix):]
                snap["credits_map"].setdefault(
                    settings_mod.model_key(p.id, mid), _credits_tag(m.get("credits")))
    return snap


@app.get("/ui/api/model-mix")
async def ui_model_mix(request: Request, start: str = "", end: str = "",
                       providers: str = "", models: str = "", limit: int = 12):
    """请求日志页头部的「各模型使用占比」饼图数据。

    只聚合**请求次数**（不读 token/耗时），数据源是 MetricsCollector 的内存
    计数表，不扫磁盘——见 ``MetricsCollector.model_distribution``。没落盘的
    部署（log_path=None）也能用，因为它同样在 ``record()`` 时累加。

    providers/models：逗号分隔白名单（与 /ui/api/logs 同语义，组内 OR），
    让饼图和下面的日志表跟着同一套通道/模型筛选收缩。
    """
    _ensure_local(request)
    state = get_state()
    metrics = getattr(state, "metrics", None)
    provs = [p for p in providers.split(",") if p] or None
    mds = [m for m in models.split(",") if m] or None
    if metrics is None:
        return {"start": start, "end": end, "total": 0, "errors": 0,
                "models": [], "other": None, "models_total": 0, "partial": False}
    return await _run_ui_query(
        metrics.model_distribution, start or None, end or None, limit, provs, mds)


@app.get("/ui/api/logs")
async def ui_logs(request: Request, start: str = "", end: str = "",
                  page: int = 1, page_size: int = 20,
                  provider: str = "", model: str = "", client: str = "",
                  account: str = "", only_error: bool = False):
    """请求日志分页查询：按日期范围直接读 metrics.jsonl + 30 天归档（服务端分页）。

    provider/model/client/account：逗号分隔白名单（UI 快速筛选，组内 OR、组间 AND），空 = 不筛。
    only_error：只返回失败行（UI 的「只看异常」开关）。判据同统计口径
    （``status >= 400 或 error 非空``），不是单看状态码——网关会把上游异常
    折成 200+error。
    """
    _ensure_local(request)
    state = get_state()
    metrics = getattr(state, "metrics", None)
    if metrics is None:
        return {"rows": [], "total": 0, "page": 1, "page_size": page_size,
                "pages": 1, "clients": [], "accounts": [], "from_disk": False}
    provs = [p.strip() for p in provider.split(",") if p.strip()] or None
    mds = [m.strip() for m in model.split(",") if m.strip()] or None
    cls = [c.strip() for c in client.split(",") if c.strip()] or None
    accts = [a.strip() for a in account.split(",") if a.strip()] or None
    result = await _run_ui_query(
        metrics.query_logs, start or None, end or None, page, page_size,
        provs, mds, cls, accts, only_error)
    name_map = await _account_names_for_ui()
    await _attach_account_names(result.get("rows") or [], name_map)
    await _attach_dumate_credits(result.get("rows") or [])
    await _attach_comate_credits(result.get("rows") or [])
    raw_accts = result.get("accounts") or []
    if raw_accts:
        result["accounts"] = [
            {"id": aid, "name": name_map.get(aid, aid)} for aid in raw_accts
        ]
    return result


@app.get("/ui/api/trace-series")
async def ui_trace_series(request: Request, start: str = "", end: str = "",
                          provider: str = "", model: str = "", client: str = ""):
    """「发送追踪详情」弹窗的 TTFT / 总耗时趋势数据。

    provider/model/client 与 /ui/api/logs 同语义：逗号分隔白名单、组内 OR、
    组间 AND。弹窗默认把当前行的「通道 + 模型 + 客户端」三项都带上，用户点掉
    某个 Tag 后就少传那一项，其余条件不变。
    """
    _ensure_local(request)
    state = get_state()
    metrics = getattr(state, "metrics", None)
    if metrics is None:
        return {"points": [], "total": 0, "drawn": 0, "downsampled": False,
                "ttft_count": 0, "duration_count": 0}
    provs = [p.strip() for p in provider.split(",") if p.strip()] or None
    mds = [m.strip() for m in model.split(",") if m.strip()] or None
    cls = [c.strip() for c in client.split(",") if c.strip()] or None
    return await _run_ui_query(
        metrics.trace_series, start or None, end or None, provs, mds, cls)


# ---------------------------------------------------------------------------
# 请求日志「通道」列的账号名解析
# ---------------------------------------------------------------------------

#: 通道名（``raccoon``）或带模块的路径（``inkstone.credentials``）。
#:
#: 大多数通道的 ``accounts_status`` 在 ``<channel>.failover``，只有书生是
#: ``inkstone.credentials``——所以**不能**一律补 ``.failover`` 后缀（那会让书生
#: 这个模块名根本不存在，静默解析失败）。转发时只给不带点的名字补后缀。
#:
#: 测试会 monkeypatch 这个名字注入假通道，所以它必须是**真的被读**的。
_ACCOUNT_NAME_SOURCES = tuple(
    name.split(".", 1)[0] for name in core_account_names.source_modules()
)


def _source_module(name: str) -> str:
    """通道名 → 模块路径。

    默认 ``raccoon`` → ``raccoon.failover``；但**不能无条件补后缀**：书生的
    ``accounts_status`` 在 ``inkstone.credentials``（书生的账号就是凭据本身，
    没有 failover 层），补成 ``inkstone.failover`` 会指向不存在的模块，表现为
    静默解析失败、页面继续显示裸 id。所以先查默认来源里的完整路径。
    """
    if "." in name:
        return name
    for known in core_account_names.source_modules():
        if known == f"{name}.failover" or known.split(".", 1)[0] == name:
            return known
    return f"{name}.failover"


def _account_name_map() -> dict[str, str]:
    """账号 id → 当前显示名。

    解析逻辑在 :mod:`buddy_proxy.account_labels`（CLI 的 ``buddy logs`` 调同一个
    入口，否则同一个账号会在页面和终端里显示成两个东西）。这层包装保留
    ``_ACCOUNT_NAME_SOURCES`` 这个名字，测试按它注入假通道。
    """
    return account_labels.account_name_map(
        tuple(_source_module(name) for name in _ACCOUNT_NAME_SOURCES)
    )


def _refresh_account_name_snapshot() -> None:
    """单线程刷新展示名；失败时保留上一份可用快照。"""
    try:
        names = _account_name_map()
    except Exception:
        return
    _account_name_snapshot.clear()
    _account_name_snapshot.update(names)


async def _account_names_for_ui() -> dict[str, str]:
    """返回最近一次账号名快照，同时在后台刷新，永不跟随账号文件锁无限等待。

    各通道 ``accounts_status()`` 会读取带 flock 的账号索引。首次没有快照时只短暂
    等待，以便正常情况首屏仍有别名；若索引被其它进程卡住，本轮先显示稳定账号 id，
    后续 5 秒轮询会自动补名。单线程 single-flight 防止每次翻页都新增一个卡死线程。
    """
    global _account_name_inflight
    if _account_name_inflight is not None and _account_name_inflight.done():
        # Future 可能在 submit() 返回前就执行完，不能让工作线程反向清这个引用：
        # 否则「清 None → submit 赋值」的竞态会把已完成 Future 永久留在原位。
        _account_name_inflight.result()  # 已隔离的解析异常直接忽略，下轮重试
        _account_name_inflight = None
    if _account_name_inflight is None:
        _account_name_inflight = _ACCOUNT_NAME_EXECUTOR.submit(_refresh_account_name_snapshot)
    if not _account_name_snapshot:
        try:
            await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(
                _account_name_inflight)), timeout=_ACCOUNT_NAME_WAIT_S)
        except Exception:
            # 名字只是展示增强，不能因此丢弃已经查到的日志。
            pass
    return dict(_account_name_snapshot)


async def _attach_account_names(
    rows: list[dict[str, Any]], nmap: dict[str, str] | None = None
) -> None:
    """给日志行补 ``account_name``（当前显示名）；解析不到就不加该字段。"""
    names = await _account_names_for_ui() if nmap is None else nmap
    for r in rows:
        name = names.get(str(r.get("account") or ""))
        if name:
            r["account_name"] = name


def _reset_account_name_cache() -> None:
    """清掉解析表缓存（测试用，也供改名后立即刷新）。"""
    global _account_name_inflight
    account_labels.reset_cache()
    _account_name_snapshot.clear()
    if _account_name_inflight is not None and _account_name_inflight.done():
        _account_name_inflight = None


def _claim_dumate_credits(
    dumate_rows: list[dict[str, Any]],
    records: list[tuple[float, float]],
) -> None:
    """把 dumate 的真实逐笔消耗认领给日志行（就地写 ``credit``）。

    dumate 的 chat 响应 usage 里**没有**单次积分（实测确认），但账号的
    ``records/usage`` 有真实逐笔扣减（秒级时间戳）。两者按时间戳最近邻 1:1
    认领，容差内才写——认错一笔就是给别人安了个数字，宁可留空。命中率实测
    ~87%（中位差 1.2s）。

    ``records`` 里的 ``points`` 是带符号值（消耗为负），取绝对值。只在容差内
    认领；超容差不写。
    """
    if not records:
        return
    rts = [t for t, _ in records]
    taken = [False] * len(records)
    tol = 5.0
    for r in sorted(dumate_rows, key=lambda r: r.get("ts") or 0):
        if r.get("credit") is not None:
            continue
        ts = r.get("ts")
        if ts is None:
            continue
        i = bisect.bisect_left(rts, ts)
        best_j = -1
        best_d = tol + 1
        for j in range(max(0, i - 6), min(len(records), i + 6)):
            if taken[j]:
                continue
            d = abs(rts[j] - ts)
            if d < best_d:
                best_d, best_j = d, j
        if 0 <= best_j and best_d <= tol:
            taken[best_j] = True
            r["credit"] = abs(records[best_j][1])   # 实扣：上游原始逐笔值
            r["credit_source"] = "dumate_usage_records"


def _claim_comate_credits(
    comate_rows: list[dict[str, Any]],
    records: list[dict[str, Any]],
) -> None:
    """把 Comate 官方逐笔流水认领给日志行（就地写 ``credit``）。

    Comate 的 ``TOKEN_USAGE`` 事件只给 token、没有单次积分（CLI bundle 里
    ``accumulateTokenUsage`` 只累加 input/cached/output），真实扣减在网页接口
    ``/api/user/agent/usage`` 的 ``usedCount`` 上。两边按时间戳最近邻 1:1
    认领，容差内才写——官方流水只到秒，实测同一分钟内多条请求会并列，认错
    一笔就是把别人的钱记到这一行上，所以只在「唯一最近且够近」时认领。

    ``start_ts`` 为 None 的行（只有日期没有时分秒）不参与认领。
    """
    timed = [r for r in records if isinstance(r.get("ts"), (int, float))]
    if not timed:
        return
    timed.sort(key=lambda r: r["ts"])
    stamps = [r["ts"] for r in timed]
    taken = [False] * len(timed)
    # 官方流水按秒记账，±3s 足够覆盖「客户端记的收尾时间 vs 服务端记账时间」；
    # 再放宽就会开始跨条误认。
    tol = 3.0
    for row in sorted(comate_rows, key=lambda r: r.get("ts") or 0):
        if row.get("credit") is not None:
            continue
        ts = row.get("ts")
        if not isinstance(ts, (int, float)):
            continue
        i = bisect.bisect_left(stamps, ts)
        best_j, best_d = -1, tol + 1
        tie = False
        for j in range(max(0, i - 6), min(len(timed), i + 6)):
            if taken[j]:
                continue
            d = abs(stamps[j] - ts)
            if d < best_d - 1e-9:
                best_d, best_j, tie = d, j, False
            elif abs(d - best_d) <= 1e-9 and best_j >= 0:
                tie = True
        # 并列最近 = 分辨不出是哪一笔，宁可不写。
        if 0 <= best_j and best_d <= tol and not tie:
            taken[best_j] = True
            row["credit"] = timed[best_j]["used"]
            row["credit_source"] = "comate_usage_records"


async def _attach_comate_credits(rows: list[dict[str, Any]]) -> None:
    """给 Comate 日志行补真实积分——只问这一页时间跨度内的官方流水。

    未保存网页 Cookie / 上游拒绝时静默跳过，行照常显示「—」——把查不到画成
    0 会让用户以为这些请求不花钱。任何异常都不该拖垮日志页。
    """
    comate_rows = [r for r in rows if r.get("provider") == "comate"]
    if not comate_rows:
        return
    ts = [r.get("ts") for r in comate_rows if isinstance(r.get("ts"), (int, float))]
    if not ts:
        return
    try:
        from buddy_proxy.comate import billing

        records = await _run_ui_query(
            billing.usage_records_cached, float(min(ts)) - 10, float(max(ts)) + 10)
    except Exception:
        return
    if not records:
        return
    _claim_comate_credits(comate_rows, records)


async def _attach_dumate_credits(rows: list[dict[str, Any]]) -> None:
    """给 dumate 日志行补 ``credit``——读账号真实消耗流水（逐笔）按时间戳认领。

    只对当前页里的 dumate 行动手（通常几十条），上游只问**这一页时间跨度**的
    流水，不会为了翻一页把 30 天全拉一遍。上游不可达 / 未登录时静默跳过，
    行照常显示「—」，与其它不报单次消耗的通道一致。任何异常都不该拖垮日志页。
    """
    dumate_rows = [r for r in rows if r.get("provider") == "dumate"]
    if not dumate_rows:
        return
    ts = [r.get("ts") for r in dumate_rows if isinstance(r.get("ts"), (int, float))]
    if not ts:
        return
    try:
        from buddy_proxy.dumate import checkin

        records = await _run_ui_query(
            checkin.fetch_usage_records_cached, int(min(ts)) - 10, int(max(ts)) + 10)
    except Exception:
        return
    if not records:
        return
    _claim_dumate_credits(dumate_rows, records)


def _inject_dumate_credits(snap: dict[str, Any]) -> None:
    """把 dumate 的账号级每日消耗并进 ``model_daily``，让总览积分图能看到它。

    dumate 的 chat ``usage`` 不带单次积分（实测），逐条指标恒为 ``None``，所以
    ``credit_sum`` 一直是 0、被 ``chart_credits.js`` 整条过滤掉（2026-11-01
    用户报障）。这里把 ``dumate.billing`` 里按天查到的**账号级真实扣减**补成合成
    桶——一天一条，``model`` 留空（就是「这一天、这个渠道」的量，不是某个模型的）。

    **只补没有已有桶的日期**：真某天指标里带上了 dumate 的积分（上游哪天开始在
    usage 里回传），那张图上已经有这条，别叠加成双倍。补出来的桶 ``count=0``，
    对耗时 / Top10 / 型号占比（都按 count 排序或无 count 即不出）无影响。

    上游未登录 / 不可达时 ``get_day_totals`` 返回空，这里什么都不补——图里没
    dumate，与其它不报消耗的通道一致，不会错误地画成 0。
    """
    try:
        from buddy_proxy.dumate import billing
        totals = billing.get_day_totals()
    except Exception:  # noqa: BLE001 - 上游问题不该打挂 /ui/api/stats
        return
    if not totals:
        return
    md: list[dict[str, Any]] = snap.get("model_daily") or []
    # 已经在指标里带 dumate 积分的日期（credit_sum>0），跳过别重复
    have = {b["date"] for b in md
            if b.get("provider") == "dumate" and (b.get("credit_sum") or 0)}
    for d, pts in totals.items():
        if not pts or d in have:
            continue
        md.append({
            "date": d, "provider": "dumate", "model": "",
            "count": 0, "errors": 0, "duration_ms_sum": 0, "duration_ms_max": 0,
            "prompt_tokens": 0, "completion_tokens": 0,
            "credit_sum": float(pts), "credit_est_sum": 0.0, "last_ts": 0.0,
        })


@app.get("/ui/api/benefits")
async def ui_benefits(request: Request, fast: int = 0):
    """打卡状态 + 打卡日历 + 各通道额度（带 5 分钟缓存，避免频打上游）。

    通道间并发查询；缓存过期时先回旧值、后台刷新（stale-while-revalidate），
    管理页打开即渲染，不再等整串上游（首开冷缓存除外）。
    ``fast=1`` 时，**任何**没命中缓存的 checkin/quota 都不阻塞，先返回
    ``loading: true`` 并后台预热，由前端拆分子请求单独拉取。

    为什么是「任何」而不是一份慢通道名单：名单靠人肉维护，上游哪天变慢就漏。
    历史上吃过这个亏——codebuddy 单查 12s 却不在名单里，fast=1 照样被拖住
    （#311）。
    """
    _ensure_local(request)
    state = get_state()
    manager = getattr(state, "benefits", None)
    if manager is None:
        return {"providers": [], "calendar": [], "auto_checkin": False,
                "checkin_time": "09:30", "checkin_enabled_providers": []}
    return await manager.snapshot(
        getattr(state, "disabled_providers", set()) or set(),
        fast_only=bool(fast),
    )


@app.get("/ui/api/benefits/zcode/reset-status")
async def ui_zcode_reset_status(request: Request):
    """实时拉取 ZCode Coding Plan 可用重置券状态。"""
    _ensure_local(request)
    from ...providers.zcode_reset import fetch_reset_status

    return await fetch_reset_status()


@app.post("/ui/api/benefits/zcode/reset-use")
async def ui_zcode_reset_use(request: Request):
    """核销使用一张 ZCode 重置券，并作废 zcode 额度缓存以便前端立即刷新。"""
    _ensure_local(request)
    from ...providers.zcode_reset import fetch_reset_status, use_reset_ticket

    body = await request.json()
    reset_type = (body.get("reset_type") or "").strip().upper()
    idempotency_key = (body.get("idempotency_key") or "").strip() or None
    try:
        res = await use_reset_ticket(reset_type, idempotency_key=idempotency_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": {"message": str(exc)}})
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail={"error": {"message": str(exc)}})

    state = get_state()
    manager = getattr(state, "benefits", None)
    if manager is not None and hasattr(manager, "invalidate"):
        try:
            manager.invalidate("zcode", quota=True)
        except Exception:
            pass
    latest = await fetch_reset_status()
    return {**res, "reset_tickets": latest}


@app.get("/ui/api/benefits/provider/{provider_id}")
async def ui_benefits_provider(request: Request, provider_id: str):
    """单通道快照条目（配合 ``/ui/api/benefits?fast=1`` 渐进式加载）。"""
    _ensure_local(request)
    state = get_state()
    manager = getattr(state, "benefits", None)
    if manager is None:
        raise HTTPException(status_code=503, detail={"error": {"message": "额度功能未初始化"}})
    entry = await manager.provider_entry(
        provider_id, getattr(state, "disabled_providers", set()) or set(),
    )
    if entry is None:
        raise HTTPException(status_code=404, detail={"error": {"message": f"未知 provider: {provider_id}"}})
    return entry


@app.post("/ui/api/benefits/refresh")
async def ui_benefits_refresh(request: Request):
    """单通道刷新（管理页卡片「↻」/「强刷」按钮）：作废该通道缓存后重查快照。

    默认只作废 quota 缓存；body 带 ``checkin: true`` 时连签到状态缓存一起
    作废（签到卡「强刷」用——绕过 5 分钟快照真打上游）。只动目标通道，
    其余通道照走各自的缓存。返回整份新快照，前端渲染省一次 GET。
    """
    _ensure_local(request)
    state = get_state()
    manager = getattr(state, "benefits", None)
    if manager is None:
        raise HTTPException(status_code=503, detail={"error": {"message": "额度功能未初始化"}})
    body = await request.json()
    provider_id = (body.get("provider") or "").strip()
    if not provider_id:
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 provider"}})
    if provider_id not in manager.provider_ids():
        raise HTTPException(
            status_code=404,
            detail={"error": {"message": f"未知 provider: {provider_id}"}},
        )
    if body.get("checkin"):
        manager.invalidate_checkin(provider_id)
    manager.invalidate_quota(provider_id)
    # 与 ui_benefits 同款带上 disabled_providers：refresh 返回的快照也要有
    # disabled 标记和告警过滤，否则一刷停用通道的卡片就又冒出来了。
    return await manager.snapshot(getattr(state, "disabled_providers", set()) or set())


@app.post("/ui/api/checkin")
async def ui_checkin(request: Request):
    """立即打卡：向上游领取今日签到积分并记录历史。"""
    _ensure_local(request)
    state = get_state()
    manager = getattr(state, "benefits", None)
    if manager is None:
        raise HTTPException(status_code=503, detail={"error": {"message": "打卡功能未初始化"}})
    body = await request.json()
    provider_id = (body.get("provider") or "").strip()
    if not provider_id:
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 provider"}})
    return await manager.claim_now(provider_id)


@app.post("/ui/api/checkin/raccoon/claim/start")
async def ui_raccoon_claim_start(request: Request):
    """小浣熊「验证并领取」第一步：向上游 prepare，拿 claim_token 暂存服务端。

    为什么单独开接口：验证码 SDK 在浏览器里跑，``captcha_param`` 只能由前端
    拿到；但 ``claim_token`` 与账号的 access_token 不该下发到浏览器（前者一次
    性、后者是凭据）。所以拆成两步：这里只回「准备好了」和「今天能领多少」，
    前端过完验证码再把 ``captcha_param`` 发回来（见下一步）。
    """
    _ensure_local(request)
    body = await request.json()
    account_id = (body.get("account_id") or "").strip()
    if not account_id:
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "缺少 account_id"}})
    from buddy_proxy.raccoon import quota as raccoon_quota

    # 页面开着重领（验证码失败重试、或前一天没关的标签页跨零点）时，
    # 缓存里可能还存着「今天还没签」。不清掉，下面 submit 成功重新拉快照
    # 拿到的还是旧值，界面看着像没领到（2026-12-10 实报）。
    _invalidate_checkin_cache("raccoon")
    res = await asyncio.to_thread(raccoon_quota.start_daily_claim, account_id)
    if not res.get("ok"):
        raise HTTPException(status_code=400,
                            detail={"error": {"message": res.get("error")}})
    return {"ok": True, "points": res.get("points"),
            "business_date": res.get("business_date")}


@app.post("/ui/api/checkin/raccoon/claim/submit")
async def ui_raccoon_claim_submit(request: Request):
    """小浣熊「验证并领取」第二步：带前端拿到的 ``captcha_param`` 提交。

    成功后按流水核对是否到账；返回结构与管理页签到卡同源（``checked_in`` /
    ``credits``），前端直接用它更新该账号的明细行，不必整页重拉。
    """
    _ensure_local(request)
    body = await request.json()
    account_id = (body.get("account_id") or "").strip()
    captcha = (body.get("captcha_param") or "").strip()
    if not account_id:
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "缺少 account_id"}})
    if not captcha:
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "缺少验证码结果"}})
    from buddy_proxy.raccoon import quota as raccoon_quota

    res = await asyncio.to_thread(raccoon_quota.submit_daily_claim,
                                  account_id, captcha)
    if res.get("error"):
        raise HTTPException(status_code=400,
                            detail={"error": {"message": res["error"]}})
    # 到账了就把**是哪个号**记进签到历史：日历「今日明细」和签到卡的账号行
    # 靠它区分「本机领的」与「别处/自动巡检领的」。流水只告诉我们「这个号
    # 今天到账了」，说不出是谁领的——不记的话，日历里永远是别人领的样子。
    if res.get("checked_in"):
        manager = getattr(get_state(), "benefits", None)
        history = getattr(manager, "history", None)
        if history is not None:
            try:
                history.append("raccoon", ok=True,
                               message=res.get("message") or "手动领取成功",
                               credits=res.get("credits"),
                               accounts=[_raccoon_account_name(account_id)])
            except Exception:  # noqa: BLE001 — 记历史失败不该让领取结果变成错误
                pass
    # 领取以流水为准，但快照缓存里还可能是「未到账」。不清掉的话前端
    # 重拉 /ui/api/benefits 拿回旧值，必须手刷页面才看得到成功（实报）。
    _invalidate_checkin_cache("raccoon")
    return {"ok": True, **res}


def _raccoon_account_name(account_id: str) -> str:
    """账号 id → 用户在面板上看到的那个名字（备注名优先）。

    读本地账号库而不是让前端把名字发上来：名字只用于展示记录，多一个
    可写的入参只是给人伪造的机会。读不到就退回 id 尾部，至少能区分。
    """
    try:
        from buddy_proxy.raccoon import quota as raccoon_quota

        for acct in raccoon_quota.list_accounts() or []:
            if getattr(acct, "id", None) == account_id:
                return (getattr(acct, "alias", "") or getattr(acct, "name", "")
                        or account_id)
    except Exception:  # noqa: BLE001 — 名字查不到就用 id，不影响记账
        pass
    return account_id


def _invalidate_checkin_cache(provider_id: str) -> None:
    """作废签到快照缓存，让下一次 /ui/api/benefits 真查上游。

    与卡片「强刷」（``POST /ui/api/benefits/refresh`` + ``checkin: true``）
    同一条路径，只是手动领取成功后由服务端主动做掉——领取在服务端已经
    落地，不该再让用户手点一次刷新才看到结果。
    """
    manager = getattr(get_state(), "benefits", None)
    if manager is None or not hasattr(manager, "invalidate_checkin"):
        return
    try:
        manager.invalidate_checkin(provider_id)
    except Exception:  # noqa: BLE001 — 清缓存失败不该让领取结果变成错误
        pass


# 自动打卡后台循环随应用启停（uvicorn 生命周期）。
# 启动失败只记日志，不阻断代理本身。
async def _start_benefits_loop() -> None:
    try:
        state = _get_state_or_none()
        manager = getattr(state, "benefits", None) if state else None
        if isinstance(manager, BenefitsManager):
            manager.start()
    except Exception as exc:
        print(f"[Benefits] auto checkin loop failed to start: {exc}")


async def _stop_benefits_loop() -> None:
    try:
        state = _get_state_or_none()
        manager = getattr(state, "benefits", None) if state else None
        if isinstance(manager, BenefitsManager):
            await manager.stop()
    except Exception:
        pass


async def _start_agy_log_sync_loop() -> None:
    try:
        state = _get_state_or_none()
        if not state or getattr(state, "mock_dir", None) is not None:
            return
        metrics = getattr(state, "metrics", None)
        if metrics is None:
            return
        from buddy_proxy.agy_safe.log_sync import AgyLogSyncManager, AgyLogSyncer

        syncer = AgyLogSyncer(metrics)
        manager = AgyLogSyncManager(syncer)
        state.agy_log_sync = manager
        manager.start()
    except Exception as exc:  # noqa: BLE001 - 不阻断代理主流程
        print(f"[AgyLogSync] background loop failed to start: {exc}")


async def _stop_agy_log_sync_loop() -> None:
    try:
        state = _get_state_or_none()
        manager = getattr(state, "agy_log_sync", None) if state else None
        if manager is not None:
            await manager.stop()
    except Exception:  # noqa: BLE001
        pass


app.router.on_startup.append(_start_benefits_loop)
app.router.on_shutdown.append(_stop_benefits_loop)
app.router.on_startup.append(_start_agy_log_sync_loop)
app.router.on_shutdown.append(_stop_agy_log_sync_loop)
