"""商汤小浣熊（SenseTime Raccoon）通道：多账号转发 + 积分面板。

## 协议

上游是 OpenAI chat-completions 形态，聊天走 **v2** 端点
（``/api/web/llm/v2/chat/completions``）。不能回切 v1：2026-11-27 实测 v1
虽返回 200 与正常 usage，但余额不动、bills 不生成消费流水；同账号同请求换
v2 后立即扣分并出账。v2 曾经的 200108 风控由设备绑定与客户端头解决。

当前发给上游的请求仍**一律非流式**（``build_chat_body(..., stream=False)``），
客户端要流式时拿完整 JSON 在本地合成 SSE（``_synthesize_openai_stream`` /
``_synthesize_anthropic_stream``）。这是保留稳定出口的实现取舍，代价是首字
延迟等于整条上游响应时间；修计费不同时切换原生 SSE。

认证使用 ``xhx_token`` / Authorization / Cookie，并带绑定设备的客户端头。

## 多账号

按导入顺序主备降级（见 ``failover.py``）：会话失效 / 积分耗尽 / 模型限流
分别走账号级、额度级、模型级三档冷却。**模型级 429 只挡那一个模型**——
上游的 ``user_model_rate_limited`` 是「账号×模型」频率窗口（恢复中位数
25 分钟），把整号摘掉会让同账号其它模型白白不可用。

## 三个必须防的坑

1. **未知模型静默回落**：写错模型名，上游回 200 但换成默认模型。这里做
   两层拦截——请求前按目录校验（``_resolve_model``），回包首帧再比对
   ``model`` 回显（``_gate_first_event``）。只做一层仍会「问 A 答 B」。
2. **并发上限约 5**：第 6 个回 429 且停摆 25 分钟。用 ``rate_limit`` 的
   每账号闸门在本地卡住，不靠上游 429 反馈。
3. **额度是积分不是 token**：按模型倍率扣分（``0 = 限免``），面板要显示
   积分与倍率，不是 token 余额。

## 自动续期（「不用一个月登录一次」）

会话 JWT 约 30 天到期。有手机号+密码的账号在 ``ensure_account_token``
发现过期时自动重新登录（见 ``login.relogin_account``），无需人工介入；
没有密码的账号才需要重新导入，面板会标出来（``auto_renew: false``）。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, AsyncIterator, Sequence

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from buddy_proxy.core.send_trace import note_send
from ..providers.base import BaseProvider
from ..core import net as core_net
from ..core.account_store import quota_epoch_from
from ..core import load_balance as lb_mod
from ..core.metrics import ACCOUNT_META
from . import devices, failover, quota, rate_limit, token_budget
from .quota import (  # noqa: F401  普通导入：测试按旧路径 import/patch
    _QUOTA_LOGIN_NOTE,
    _QUOTA_ROUND_DEADLINE_S,
    _items_from_balance,
    _static_notice,
)
from .bills import (  # noqa: F401  普通导入：测试按旧路径 import/patch
    _BIND_MIN_INTERVAL_S,
    _BOUND_RECHECK_S,
    _daily_grant_dates,
    _derive_device_id,
    _device_id_for,
    _ensure_device_bound,
    _epoch_from_iso,
    _bind_last_write,
    _bind_retry_after,
    _bound_ok,
    _today_daily_grant_points,
)
from .synthesize import (  # noqa: F401  普通导入：测试与 forward 按旧路径用
    _iter_usable_tool_calls,
    _sanitize_payload_tool_calls,
    _synthesize_anthropic_stream,
    _synthesize_openai_stream,
    _tool_arguments_complete,
)
from .credentials import (
    AuthError,
    ensure_account_token,
    has_cred,
    has_relogin_cred,
    list_accounts,
    load_account_cred,
    save_account_cred,
)
from .login import endpoint, fetch_user_info, session_healthy
from .upstream import (
    BALANCE_PATH,
    BILLS_PATH,
    BIND_DEVICE_PATH,
    CATALOG_PATH,
    CHAT_PATH,
    SETTING_INFO_PATH,
    USER_INFO_PATH,
    bind_device_body,
    has_daily_grant_today,
    next_daily_reset_epoch,
    page_boot_requests,
    parse_bills,
    build_chat_body,
    build_headers,
    model_echo_matches,
    normalize_model_id,
    parse_balance,
    parse_catalog,
    parse_setting_balance,
)

log = logging.getLogger(__name__)

#: 当前上游统一走非流式，所以只有这一个超时。read=60s 是「单次尝试」的上限：
#: 客户端要流式时首字延迟也受它约束，因为内容得等上游整条返回才能开始本地
#: 合成。实际每次发送还会按**剩余总预算**再收一次，见 :func:`_attempt_timeout`。
_TIMEOUT_NONSTREAM = httpx.Timeout(connect=15.0, read=60.0, write=60.0, pool=15.0)
#: 兼容旧名。
_TIMEOUT = _TIMEOUT_NONSTREAM
#: **单次客户端请求**在 raccoon 通道内的总时限（秒），覆盖 token 刷新、余额
#: 快照、设备绑定、并发排队、上游发送全部阶段；到点就放弃、抛 504 让换档层
#: 换下一档。
#:
#: 2026-12-10 实测：225s 的请求是「4 个账号依次 60s 超时」堆出来的，用户明确
#: 说这种等待已经没有意义。原来的 `_ATTEMPT_DEADLINE_S = 240` 只挡「还没开始
#: 试」的尝试，挡不住已经在飞的请求；改成硬总时限后，最坏也只是 60s 后换档，
#: 不再出现 241–251s 的 504。
_REQUEST_DEADLINE_S = 60.0
#: 发送前旁路调用（token 刷新 / 余额快照 / 设备绑定 / 并发排队）的单段预算
#: （秒）。这些是「最好有、没有也能发」的准备动作，不能把 60s 全吃在余额
#: 查询上——给一个比总时限小得多的切片，超了就跳过继续发。
_SIDE_CALL_BUDGET_S = 10.0
#: 第一次「超时」之后最多再试几个账号。超时是按主机/线路来的，连续两个号
#: 都超时说明上游整体慢，再换号只是白等；4xx 这类**快失败**不受此限。
_MAX_EXTRA_TRIES_AFTER_TIMEOUT = 1

#: 模型表放 JSON（models.json，随包分发）：实测要增删模型改文件就行。
_MODELS_JSON = Path(__file__).with_name("models.json")

#: models.json 损坏时的内置兜底（保持通道可用）。实测最常用的两个：
#: 限免的 SenseNova Flash Lite 与一折的 GLM Flash。
_FALLBACK_MODELS = [
    {"id": "sn-sensenova-6-8-flash-lite", "upstream": "sn-sensenova-6-8-flash-lite",
     "multiplier": 0.0, "free": True,
     "description": "SenseNova-6.8-Flash-Lite（限免）"},
    {"id": "sn-glm-5-3-flash", "upstream": "sn-glm-5-3-flash",
     "multiplier": 0.2, "free": False, "description": "GLM-5-3-Flash"},
]


def _load_models() -> list[dict[str, Any]]:
    """读 models.json；损坏/缺失退回内置兜底。"""
    try:
        data = json.loads(_MODELS_JSON.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("raccoon models.json 读取失败，用内置兜底: %s", exc)
        return [dict(m) for m in _FALLBACK_MODELS]
    items = data.get("models") if isinstance(data, dict) else data
    if not isinstance(items, list) or not items:
        return [dict(m) for m in _FALLBACK_MODELS]
    out: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict) or not it.get("id"):
            continue
        entry = dict(it)
        entry.setdefault("upstream", str(it["id"]))
        entry.setdefault("multiplier", 1.0)
        entry.setdefault("free", float(entry["multiplier"]) == 0.0)
        out.append(entry)
    return out or [dict(m) for m in _FALLBACK_MODELS]


def _lb_state():
    """当前运行态（负载均衡开关读它）。未初始化时返回 None。"""
    from ..core import state as _state
    return getattr(_state, "proxy_state", None)


# ---------------------------------------------------------------------------
# 60s 硬总时限
# ---------------------------------------------------------------------------
#
# 见 ``_REQUEST_DEADLINE_S`` 的说明。这里不放 ``asyncio.timeout``：项目要跑在
# Python 3.10，``asyncio.timeout`` / ``asyncio.timeout_at`` 是 3.11 才有的。
# ``asyncio.wait_for`` 在 3.10 上可用，且超时会 cancel 被等的协程——所以
# **同步调用必须包在能 cancel 的壳里**（见 :func:`_call_with_deadline`）。


#: 「剩余预算已经用尽」。与 ``None``（不限时）区分开：``httpx.Timeout(None)``
#: 是「永不超时」，绝不能因为算不出剩余时间就把请求变成无期限。
_NO_TIMEOUT = object()


class _Deadline:
    """一次客户端请求在 raccoon 内允许花的总时间。

    只在 ``forward`` 里建一个，逐阶段往下传（旁路调用、排队、发送、流收尾
    都问它）。**不用 ``asyncio.timeout``**：3.10 没有。
    """

    __slots__ = ("deadline",)

    def __init__(self, seconds: float = _REQUEST_DEADLINE_S) -> None:
        self.deadline = time.monotonic() + seconds

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    def expired(self) -> bool:
        return self.remaining() <= 0

    def slice(self, cap: float) -> float:
        """本阶段可用的秒数：总预算剩多少就给多少，另受 ``cap`` 限制。"""
        return max(0.0, min(cap, self.remaining()))




class _DeadlineExceeded(Exception):
    """预算用完。**只在本通道内部流转**，到 ``forward`` 出口会映射成 504。"""


async def _call_with_deadline(fn, *args, deadline: _Deadline, **kwargs):
    """在线程池里跑同步 ``fn(*args, **kwargs)``，超过剩余预算就放弃。

    同步调用一旦开始就跑在 ``to_thread`` 的工作线程里；``wait_for`` 超时只能
    cancel 外层的 await，线程本身会跑完。这是**已知且可接受**的代价：这些旁路
    调用（token 刷新 / 余额快照 / 设备绑定）各自都带 httpx 超时（``_TIMEOUT``），
    最坏在不多的秒数后自然结束；我们等的只是「本请求的 60s 总时限」，不为了
    一个已经用不上的结果再阻塞客户端。

    用 ``shield`` 保护 future 再 cancel：``wait_for`` 超时会自己 cancel 掉被等的
    future，但那会让 ``run_in_executor`` 的 future 处于 cancelled 状态，个别
    Python 版本上等它结束的线程池 shutdown 会抱怨。``shield`` 后手动 cancel
    语义更明确，也**不会**连带取消工作线程。
    """
    if deadline.expired():
        raise _DeadlineExceeded("请求总时限已用尽")
    fut = asyncio.ensure_future(asyncio.to_thread(fn, *args, **kwargs))
    try:
        return await asyncio.wait_for(asyncio.shield(fut), timeout=deadline.remaining())
    except asyncio.TimeoutError:
        fut.cancel()
        raise _DeadlineExceeded(f"{getattr(fn, '__name__', 'call')} 超出请求总时限") from None


def _timeout_until(deadline: _Deadline, base: httpx.Timeout) -> httpx.Timeout:
    """把固定的 ``base`` 超时收进「本请求剩余预算」。

    剩余预算不足时 read/write 也跟着收——否则一个刚拿到 lease 的账号仍可能
    read 满 60s，总耗时突破 60s 上限。connect/pool 不动（它们本来就短，且
    收到 0 附近会直接变成「连不上」的假故障）。
    """
    left = deadline.remaining()
    if left <= 0:
        raise _DeadlineExceeded("请求总时限已用尽")
    return httpx.Timeout(
        connect=min(base.connect or 15.0, max(left, 1.0)),
        read=min(base.read or 60.0, left),
        write=min(base.write or 60.0, max(left, 1.0)),
        pool=min(base.pool or 15.0, max(left, 1.0)),
    )


def _accepts_kwarg(fn, name: str) -> bool:
    """``fn`` 接不接受名为 ``name`` 的关键字参数。

    不给参数硬塞关键字：``rate_limit.limiter().acquire`` 的排队上限叫
    ``timeout_s`` 且是关键字专用的，测试桩又常写成 ``def acquire(self, aid, **k)``。
    先看签名再决定传不传，是这里唯一稳妥的写法。
    """
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


async def _balance_within_deadline(provider, access_token: str,
                                   deadline: _Deadline) -> float | None:
    """收尾读余额（积分结算用），超出剩余预算就返回 ``None``。

    ``None`` 在 :func:`quota._settle_credit` 里等于「本次不结算」——面板记
    「—」而不是 0，与「读到了、但没扣分」区分得开。这是刻意的取舍：内容已经
    拿到了，不能因为一次记账查询超时把整条请求打成失败。
    """
    if deadline.expired():
        return None
    try:
        return await _call_with_deadline(
            provider._balance_now, access_token, deadline=deadline)
    except _DeadlineExceeded:
        log.info("raccoon 积分结算跳过：余额查询超出请求总时限")
        return None


#: 「队列太满：这一轮不排队了」。与 ``None``（排了队、排队超时）分开：
#: 前者说明**其它账号的请求正在占满闸门**，继续换号只会一个个排队；
#: 后者说明这个号自己的队列堵了，换号合理。
_QUEUE_SKIP = object()


async def _acquire_lease(account_id: str, deadline: _Deadline, *,
                         limit: float | None = None):
    """拿并发闸门的 lease；排队时间也算进本请求的 60s 预算。

    返回 ``None`` = 排队超时，``_QUEUE_SKIP`` = 剩余预算不够排队（调用方
    据此结束整轮：换号也只会再排一次），否则是 lease。
    """
    limiter = rate_limit.limiter()
    left = deadline.remaining()
    if left <= 0:
        return _QUEUE_SKIP
    if limit is not None:
        left = min(left, limit)
    acquire = limiter.acquire
    try:
        # ``timeout_s`` 是闸门自己的排队上限（默认 90s，被 60s 总时限盖住了）。
        # 只在它确实接这个**关键字**时才传：闸门的第二位置参数是别的语义，
        # 测试桩也常写成 ``def acquire(self, aid, **k)``。
        if _accepts_kwarg(acquire, "timeout_s"):
            return await asyncio.wait_for(acquire(account_id, timeout_s=left),
                                          timeout=left)
        return await asyncio.wait_for(acquire(account_id), timeout=left)
    except asyncio.TimeoutError:
        return None


class RaccoonProvider(BaseProvider):
    """商汤小浣熊通道（多账号 failover + 积分面板）。"""

    id = "raccoon"
    name = "商汤小浣熊 (SenseTime Raccoon)"

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        # 模块级表只是冷启动种子。运行时目录归实例持有，刷新一个 provider
        # 不能污染其它实例（测试、多 app 同进程也不会串目录）。
        self._models: list[dict[str, Any]] = _load_models()
        self._model_by_id: dict[str, dict[str, Any]] = {
            str(m["id"]): m for m in self._models
        }

    # ---- 基础契约 ----------------------------------------------------

    def models(self) -> list[dict[str, Any]]:
        return [dict(m) for m in self._models]

    def ensure_auth(self) -> None:
        """没有任何账号时给可操作提示（而不是裸异常）。"""
        if not has_cred():
            raise HTTPException(
                status_code=401,
                detail={"error": {
                    "message": ("raccoon 未导入账号：请在管理页导入 xhx_token，"
                                "或填手机号+密码（可自动续期）"),
                    "type": "authentication_error",
                }},
            )

    def health(self) -> dict[str, Any]:
        accounts = list_accounts()
        return {
            "id": self.id,
            "name": self.name,
            "configured": bool(accounts),
            "models": [str(m["id"]) for m in self._models],
            "catalog_error": getattr(self, "_catalog_error", ""),
            "accounts": [
                {
                    "id": a.id,
                    "name": a.alias or a.name or a.id,
                    "phone": str((load_account_cred(a.id) or {}).get("phone") or ""),
                }
                for a in accounts
            ],
        }

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = core_net.async_client(timeout=_TIMEOUT)
        return self._client

    # ---- 模型解析 ----------------------------------------------------

    def _resolve_model(self, model: str) -> dict[str, Any]:
        """客户端模型名 → 目录条目；未知模型直接 400。

        **绝不能静默回落到默认模型**：上游对未知模型名回 200 但换成默认模型，
        客户端以为拿到了 A 的答案、实际是 B 答的。这里在发请求前就拦掉。
        """
        name = str(model or "").removeprefix(f"{self.id}/").strip()
        entry = self._model_by_id.get(name)
        if entry is None:
            # 容忍不带 sn- 前缀的写法（客户端手打时常见）
            entry = self._model_by_id.get(normalize_model_id(name))
        if entry is None:
            known = "、".join(sorted(self._model_by_id)[:12])
            raise HTTPException(
                status_code=400,
                detail={"error": {
                    "message": (f"raccoon 未知模型: {name}。已知模型：{known}"
                                "（上游对未知模型会静默回落默认模型，故在此拦截）"),
                    "type": "invalid_request_error",
                }},
            )
        return entry

    # ---- 转发主链路 --------------------------------------------------

    def has_model_capacity(self, model: str) -> bool:
        # 未配置账号仍交给 ensure_auth 报登录提示，不能伪装成暂时冷却。
        if not failover.list_accounts():
            return True
        entry = self._resolve_model(model)
        upstream_model = str(entry.get("upstream") or entry["id"])
        return bool(failover.available_accounts(upstream_model))

    def cooldown_probe(self, model: str) -> bool | None:
        """raccoon 是 9 个账号的池子：换档层打**通道级**长冷却前先问这里。

        2026-12-10 实测：4 个账号依次 60s 超时后，整个 raccoon 目标被冷却 5
        分钟，之后 70 条请求直接被 ``model_order_skip reason=cooldown`` 挡掉
        ——而池子里还有 5 个健康号根本没试过。单个号的失败是**账号级**问题，
        有后备时不该升级成整条通道不可用。

        ``None``（不是 ``False``）表示「这不能当判据」：模型名不认识时
        ``_resolve_model`` 抛 400，那属于参数错误，让换档层按老路径处理。
        """
        if not failover.list_accounts():
            return None
        try:
            entry = self._resolve_model(model)
        except HTTPException:
            return None
        upstream_model = str(entry.get("upstream") or entry["id"])
        return bool(failover.available_accounts(upstream_model))

    async def forward(
        self,
        body: dict[str, Any],
        protocol: str,
        original: dict[str, Any] | None = None,
    ) -> StreamingResponse | JSONResponse:
        self.ensure_auth()
        stream = bool(body.get("stream", False))
        entry = self._resolve_model(str(body.get("model") or ""))
        upstream_model = str(entry.get("upstream") or entry["id"])

        accounts = failover.available_accounts(upstream_model)
        # 负载均衡（额度页开关）：只改「先试谁」，不改「谁能试」。
        accounts = lb_mod.reorder(_lb_state(), self.id, accounts,
                                  model=upstream_model)
        # raccoon 的风控按账号累计，通用「额度加权」或优先级主备会把同一批
        # 长会话持续压在少数号上。健康过滤后强制按最久未使用轮转；软封和
        # 待探路账号已被 available_accounts 排除，不会被轮转重新捞回来。
        accounts = failover.spread_accounts(accounts)
        if not accounts:
            report = failover.cooldown_report()
            model_report = failover.model_cooldown_report(upstream_model)
            states = "；".join(p for p in (report, model_report) if p)
            raise HTTPException(
                status_code=429,
                detail={"error": {
                    "message": (f"raccoon 所有账号均不可用"
                                + (f"（{states}）" if states else "")
                                + "；额度/限流冷却到点自动恢复"),
                    "type": "rate_limit_error",
                }},
            )

        meta = ACCOUNT_META.get()
        # 单账号模式下 ACCOUNT_META 是 None（只在多账号 traepat 埋点），但积分
        # 结算要往里写余额差——不能因此把 raccoon 的积分列打成空。
        if meta is None:
            meta = {}
            ACCOUNT_META.set(meta)
        client = await self._get_client()
        # 本请求的 60s 硬总时限（见 _REQUEST_DEADLINE_S）。下面每个阶段都在
        # 它里面排队/发送/收尾，任何一个阶段拖长都会压缩后面阶段，而不是叠加。
        deadline = _Deadline()
        tried = 0
        # 上游超时过的次数。见 _MAX_EXTRA_TRIES_AFTER_TIMEOUT：超时是按主机/
        # 线路来的，连续几个号都超时说明上游整体慢，再换号只是白等一个 60s。
        timed_out = 0
        last_status = 0
        last_detail = ""
        # 滑动窗口到顶被跳过的账号：若最终一个都没真发出去，要报「频率上限」
        # 而不是「所有账号均不可用（最后错误 n/a）」——后者会让人误以为上游挂了。
        rate_limited: list[str] = []
        rate_win = rate_limit.window()
        # token 预算到顶被跳过的账号：与 rate_limited 分开报，面板/错误文案
        # 要能分清「请求数到顶」和「token 量到顶」——后者恢复可能要几小时。
        budget_limited: list[str] = []
        budget = token_budget.budget()
        # 仅 200108 保留原有尝试上限，200109 立即停止本次请求。
        risk_stops = 0

        for acct in accounts:
            _check_account_block(acct.id)
            # 滑动窗口：到顶就不打上游、直接换号。放在 tried += 1 之前——
            # 没消耗任何上游时间，不该占尝试预算。
            if not rate_win.has_capacity(acct.id):
                rate_limited.append(acct.id)
                continue
            # token 预算：按完整 prompt_tokens 记账（不扣缓存），到顶换号。
            # 与上面的请求数窗口是两回事——2026-12-03 实测 9 个号全部 200109
            # 时没有一个碰到 28/5min 的线，是 token 量先到顶的。
            if not budget.has_capacity(acct.id):
                budget_limited.append(acct.id)
                continue
            # 总时限检查。**还没打过上游**的尝试允许继续：预算可能耗在 token
            # 刷新 / 余额快照 / 设备绑定这些本地准备动作上，这时上游一个字节都
            # 没发，下一个号完全可能立刻成功（而且它本身就是拿 60s 兜底——
            # 真慢的号由发送阶段的 read 超时挡）。已经打过上游的才 break，见
            # 下面「总时限用尽、但这一轮打的是上游」那条；超时过的号另由
            # _MAX_EXTRA_TRIES_AFTER_TIMEOUT 限。
            if timed_out > _MAX_EXTRA_TRIES_AFTER_TIMEOUT:
                last_status = last_status or 504
                last_detail = last_detail or "请求总时限（60s）用尽"
                break
            tried += 1

            # token 刷新/重新登录是同步 HTTP；丢线程池避免卡事件循环。
            # 单段预算 _SIDE_CALL_BUDGET_S：刷新一次 token 要打登录接口，
            # 不能因为它把 60s 全吃了——超时就换号（下一个号可能不用刷新）。
            try:
                access_token, cred = await _call_with_deadline(
                    ensure_account_token, acct.id, deadline=deadline)
            except _DeadlineExceeded:
                last_status, last_detail = 504, "token 刷新超出请求总时限"
                break
            except AuthError as exc:
                # 有密码却仍失败 = 登录被拒（密码错/要验证码），需要人工介入；
                # 没密码 = 会话过期，等用户重新导入。两者都长冷却。
                failover.mark_relogin_needed(acct.id, reason=str(exc))
                last_status, last_detail = 401, str(exc)
                continue
            except httpx.HTTPError as exc:
                # 登录接口本身挂了（不是凭据问题）：不要标 relogin_needed，
                # 那只会在面板上显示成「需要重新登录」，误导用户去重导 token。
                log.warning("raccoon token 刷新失败（账号 %s）: %s: %s",
                            acct.id, type(exc).__name__, exc)
                last_status, last_detail = 502, f"token 刷新失败: {exc}"
                continue
            if meta is not None:
                meta["account"] = acct.id

            # 请求前余额快照（结算用；读不到就是 None，不影响主链路）。
            # 放线程池里：这是同步 HTTP，不能卡事件循环。
            # 超时 → 当没读到（None = 本轮不结算积分），不因此换号：
            # 余额查询失败不该让能成功的请求失败。
            try:
                balance_before = await _call_with_deadline(
                    self._balance_now, access_token, deadline=deadline)
            except _DeadlineExceeded:
                balance_before = None

            # 确保设备已绑定（首次会打一次上游，之后走内存标记）。
            # 未绑定设备的会话调模型 = 200108 风控的触发形态，见 _ensure_device_bound。
            # 绑定失败是内部吞掉的（失败写 _bind_retry_after），这里只防它卡住。
            try:
                await _call_with_deadline(
                    _ensure_device_bound, acct.id, access_token, deadline=deadline)
            except _DeadlineExceeded:
                last_status, last_detail = 504, "设备绑定超出请求总时限"
                break
            if not _device_id_for(acct.id):
                # 当前设备码已被上游明确拒绝，不能明知故犯再发一次聊天。
                # 本轮先换其它账号；设备层会在绑定流程里按 6h 冷却推进代际。
                failover.mark_cooldown(acct.id, retry_after=devices.ROTATE_MIN_INTERVAL_S,
                                       reason="当前设备码已被上游拒绝，等待换码")
                last_status, last_detail = 403, "设备码已被上游拒绝，等待换码"
                continue

            # 并发闸门：上游上限约 5，超了会停摆 25 分钟，必须本地卡住。
            # 排队上限取 min(闸门默认 90s, 本请求剩余预算)——闸门的 90s 早被
            # 60s 总时限盖过去了。但**第一次**只给一小段（_SIDE_CALL_BUDGET_S）：
            # 闸门是**全局**门（上游就 5 个并发位），排队久 = 别的请求正占着
            # 它，不是这个号坏了，换号也只会再排一次。
            first_try = tried == 1
            lease = await _acquire_lease(
                acct.id, deadline,
                limit=_SIDE_CALL_BUDGET_S if first_try else None)
            if lease is _QUEUE_SKIP:
                last_status, last_detail = (
                    429, f"账号 {acct.id} 并发排队超出剩余预算")
                break
            if lease is None:
                last_status, last_detail = 429, f"账号 {acct.id} 并发排队超时"
                continue

            # 其它请求可能在本请求排队时触发了本账号限制。
            try:
                _check_account_block(acct.id)
            except HTTPException:
                lease.release()
                raise
            # 拿到 lease 后**再查一次**窗口：循环开头那次只是快路径（省掉余额/
            # 设备绑定两次上游调用），acquire 可能排队最长 90s，期间同一账号
            # 的其它请求早就把窗口填满了。不复查的话，一瞬间 30 个并发全在窗口
            # 还空时通过开头检查、再挨个排队走到 record，实际打出去 30 > 28。
            # 复查后超发最多被 max_concurrent（2）兜住，28+2=30 仍在实测阈值 33 以下。
            if not rate_win.has_capacity(acct.id):
                lease.release()
                rate_limited.append(acct.id)
                continue
            # 同上，acquire 排队期间别的请求可能已经把 token 预算填满。
            if not budget.has_capacity(acct.id):
                lease.release()
                budget_limited.append(acct.id)
                continue

            # v2 已恢复计费；继续沿用稳定的非流式上游 + 本地合成，客户端要
            # 流式时拿到完整 JSON 后再合成，不在本次修复里同时切换原生 SSE。
            # 见 CHAT_PATH 的注释和 _synthesize_openai_stream 的说明。
            upstream_body = build_chat_body(body, model=upstream_model, stream=False)
            # 必须带设备头：绑定成功后上游按设备认会话，聊天却不声明自己属于
            # 那台设备 = 未绑定设备在调模型，正是 200108 风控抓的形态。
            headers = build_headers(access_token, _device_id_for(acct.id))
            url = f"{endpoint()}{CHAT_PATH}"
            # 登记进滑动窗口：放在 send 之前、所有可能 continue 的检查之后，
            # 只统计真正发出去的请求（见 AccountRateWindow.record 的说明）。
            rate_win.record(acct.id)
            failover.note_request_sent(acct.id)
            # 发送前的超时还要再收一层：60s 总时限里已经花掉多少，read 就只剩
            # 多少。否则「前一段花了 40s + read 满 60s」= 100s，上限形同虚设。
            try:
                send_timeout = _timeout_until(deadline, _TIMEOUT_NONSTREAM)
            except _DeadlineExceeded:
                lease.release()
                last_status, last_detail = 504, "请求总时限（60s）用尽，未发出"
                break
            try:
                if deadline.expired():
                    # 预算已经耗在本地准备动作上（token 刷新 / 余额 / 设备绑定）。
                    # 这时**不发送**——但也不能 break：上游一个字节都没发，
                    # 池里其它号完全健康，换号正是解法（上面循环开头的注释）。
                    # 只有已经打过上游的尝试才会在总时限用尽时终止整轮。
                    lease.release()
                    last_status, last_detail = 504, "请求总时限（60s）用尽，未发出"
                    continue
                req = client.build_request(
                    "POST", url, json=upstream_body, headers=headers,
                    # 非流式上游的超时用 _TIMEOUT_NONSTREAM，收进剩余总预算。
                    timeout=send_timeout)
                # 永远 stream=False：上游就是非流式，不需要 httpx 的流式接收
                note_send(acct.id)
                resp = await client.send(req, stream=False)
                # 从这一刻起错误就是「上游原样透传」的了：再遇到总时限用尽
                # 说明上游确实慢，换号只会再等一次，才值得 break。
                sent_upstream = True
            except httpx.TimeoutException as exc:
                lease.release()
                last_status, last_detail = 504, f"upstream timeout: {exc}"
                failover.mark_cooldown(acct.id, reason="请求超时")
                # **不再换下一个号**：超时是按上游主机/线路来的，不是账号属性。
                # 2026-12-10 实测 4 个号依次 60s 超时堆出 225s 的请求，客户端
                # 那会儿早就该拿到失败了。第一声超时就够了，剩下的时间留给
                # 换档层（其它通道）。
                timed_out += 1
                break
            except httpx.HTTPError as exc:
                lease.release()
                last_status, last_detail = 502, f"upstream error: {exc}"
                failover.mark_cooldown(acct.id, reason="连接失败")
                continue
            except BaseException:
                lease.release()
                raise

            # 非 2xx：按错误语义分档
            if resp.status_code >= 400:
                lease.release()
                detail = await _error_detail(resp)
                last_status = resp.status_code
                last_detail = detail
                code = _extract_code(detail)
                if resp.status_code == 401 or _is_session_dead(resp.status_code, detail):
                    # 会话被判死：先试自动重登（有密码时），否则长冷却等用户
                    cred_now = load_account_cred(acct.id) or {}
                    if has_relogin_cred(cred_now):
                        try:
                            await _call_with_deadline(
                                ensure_account_token, acct.id, force_refresh=True,
                                deadline=deadline)
                            last_detail = f"{detail}（已尝试自动重新登录）"
                        except _DeadlineExceeded:
                            last_detail = f"{detail}（自动重登超出请求总时限）"
                        except AuthError as exc:
                            failover.mark_relogin_needed(acct.id, reason=str(exc))
                            last_detail = f"{detail}；自动重登失败: {exc}"
                    else:
                        failover.mark_relogin_needed(acct.id, reason="会话失效")
                    await _drain(resp)
                    continue
                if failover.is_account_risk_control(resp.status_code, code, detail):
                    # 账号级限制：整号长冷却，**不能**降级成模型级——否则
                    # 每个模型都去撞一次，持续给上游发「异常调用」信号。
                    blocked = _mark_account_limited(acct.id, code, detail)
                    await _drain(resp)
                    risk_stops += 1
                    if blocked or _should_stop_after_risk(risk_stops, tried, len(accounts)):
                        raise _risk_control_stop(
                            acct.id, client_blocked=blocked)
                    last_status, last_detail = 429, (
                        f"{'200109 整号封禁' if blocked else '200108 账号风控'}"
                        f": {detail}")
                    continue
                elif failover.is_credit_exhausted(resp.status_code, code, detail):
                    failover.mark_cooldown(acct.id, quota=True,
                                           reason=f"积分耗尽: {detail}")
                elif failover.is_model_rate_limited(resp.status_code, code, detail):
                    # 只挡这一个模型：同账号其它模型仍可用
                    failover.mark_model_cooldown(
                        acct.id, upstream_model,
                        retry_after=resp.headers.get("retry-after"),
                        reason=f"模型限流: {detail}")
                elif failover.is_content_rejected(resp.status_code, code, detail):
                    # 上游按内容安全拒了这段内容：换哪个账号都是同一个答案。
                    #
                    # 所以这里**既不打冷却也不换号**——直接把 400 抛给客户端。
                    # 落进下面的兜底冷却会出两个问题（2026-12-06 实测）：
                    #   1. 9 个账号被同一个 prompt 依次撞成「冷却 1 分钟」，
                    #      用户看到「所有账号都可用却不让我用」；
                    #   2. 最终折成 502 bad_gateway，错误语义从「内容被拒」
                    #      变成「通道故障」，排查方向直接跑偏。
                    await _drain(resp)
                    raise HTTPException(
                        status_code=400,
                        detail={"error": {
                            "message": ("raccoon 上游内容安全拦截（100041）："
                                        "这段请求内容被上游拒绝，换账号也不会通过；"
                                        "请修改内容后重试。原始错误：" + detail),
                            "type": "content_rejected",
                        }},
                    ) from None
                else:
                    failover.mark_cooldown(
                        acct.id, retry_after=resp.headers.get("retry-after"),
                        reason=f"账号 {acct.id} HTTP {resp.status_code}: {detail}")
                await _drain(resp)
                continue

            # 200：过首事件闸门（校验 model 回显 + 识别带内错误）
            # 流式请求也用非流式闸门——上游已经被强制为非流式了，响应是完整 JSON。
            try:
                gate = await self._gate_first_event(resp, upstream_model)
            except BaseException:
                lease.release()
                await _drain(resp)
                raise

            if gate.error_code:
                lease.release()
                last_status, last_detail = gate.error_code, gate.error_message
                code = _extract_code(gate.error_message)
                # 前三类判定的第一个参数是**HTTP 状态**，但带内错误的
                # ``gate.error_code`` 是上游塞进 200 里的业务码（可能是
                # 200108、1000007、500……）。拿业务码当状态传进去，会让
                # ``== 429`` / ``== 402`` 这类判断永远不成立——``is_content_rejected``
                # 和 ``is_model_rate_limited`` 就会变成死代码。带内错误的
                # 外层状态就是 200，按 200 传；真正要认的码走 ``code``。
                if failover.is_account_risk_control(200, code,
                                                    gate.error_message):
                    blocked = _mark_account_limited(
                        acct.id, code, gate.error_message)
                    await _drain(gate.resp)
                    risk_stops += 1
                    if blocked or _should_stop_after_risk(risk_stops, tried, len(accounts)):
                        raise _risk_control_stop(
                            acct.id, client_blocked=blocked)
                    last_status, last_detail = 429, (
                        f"{'200109 整号封禁' if blocked else '200108 账号风控'}"
                        f": {gate.error_message}")
                    continue
                elif failover.is_credit_exhausted(200, code,
                                                  gate.error_message):
                    failover.mark_cooldown(acct.id, quota=True,
                                           reason=f"积分耗尽: {gate.error_message}")
                elif failover.is_model_rate_limited(200, code,
                                                    gate.error_message):
                    failover.mark_model_cooldown(
                        acct.id, upstream_model,
                        reason=f"模型限流: {gate.error_message}")
                elif failover.is_content_rejected(200, code,
                                                  gate.error_message):
                    # 带内形式的内容拒绝（200 里塞了 error）：与上面非 2xx 的
                    # 那条同一个道理——不冷却、不换号、如实上抛。
                    #
                    # 这里**不调 _drain(gate.resp)**：闸门已经把整条响应读完了
                    # （它要解析 JSON），再 drain 是在已关闭的响应上重复读。
                    raise HTTPException(
                        status_code=400,
                        detail={"error": {
                            "message": ("raccoon 上游内容安全拦截（100041）："
                                        "这段请求内容被上游拒绝，换账号也不会通过；"
                                        "请修改内容后重试。原始错误：" + gate.error_message),
                            "type": "content_rejected",
                        }},
                    ) from None
                else:
                    # 落进兜底分档说明这条错误没人认领：带上账号与错误码，
                    # 否则「所有账号均不可用」时只能看到最后一句话，不知道是
                    # 哪个号、什么码（2026-12-06 排查 100041 时就卡在这里）。
                    failover.mark_cooldown(
                        acct.id,
                        reason=f"账号 {acct.id} HTTP {gate.error_code}: {gate.error_message}")
                await _drain(gate.resp)
                continue
            if gate.model_mismatch:
                # 上游静默回落了别的模型：这是硬错误，不能把别人的答案当自己的
                lease.release()
                last_status = 502
                last_detail = (f"上游回落模型（请求 {upstream_model}，"
                               f"回显 {gate.echoed_model}）")
                failover.mark_model_cooldown(acct.id, upstream_model,
                                             reason="模型回显不一致")
                await _drain(gate.resp)
                continue
            if gate.eof:
                lease.release()
                last_status = 502
                last_detail = "上游空流（首事件前断流）"
                await _drain(gate.resp)
                continue

            # 该账号这次真成功了：清掉「连续风控」计数，下次万一再中从最短档
            # （12h）重新起算。放在这里是因为它已经过了首事件闸门、错误分支全
            # 部走完——此时才敢说这是一次成功。
            failover.note_risk_recovered(acct.id)

            # token 预算记账：按**完整** prompt_tokens，不扣缓存命中。放在这里
            # 而不是响应收尾：合成流/非流式两条出口都要记，而 payload 此处已经
            # 完整在手；usage 缺失（上游没给）就不记——宁可少记也不能瞎估。
            _record_prompt_tokens(budget, acct.id, gate.payload)

            frame = ACCOUNT_META.get()
            if isinstance(frame, dict):
                frame["account"] = acct.id
                # 积分消耗在**响应收尾**结算（见 _settle_credit）：查一次真实
                # 余额，与请求前读数相减。这里只记下请求前的余额快照，
                # 不能凭倍率瞎算——见 _settle_credit 的说明。

            if stream:
                # 上游统一非流式，响应已经是完整 JSON。这里拆成 OpenAI SSE
                # 合成流，保持现有客户端出口不变；v2 只负责恢复真实计费。
                payload = gate.payload
                if payload is None:
                    await gate.resp.aclose()
                    lease.release()
                    raise HTTPException(
                        status_code=502,
                        detail={"error": {
                            "message": "raccoon upstream returned non-JSON",
                            "type": "bad_gateway"}},
                    )
                await gate.resp.aclose()
                # 合成流本身要在 60s 内吐完（内容已经在手，这里花的只是
                # 首字/末帧的本地开销 + 收尾那次余额查询），超了不再换号：
                # 已经选定的账号就是这一轮的答案，换号只会把延迟翻倍。
                if protocol == "anthropic":
                    return StreamingResponse(
                        _synthesize_anthropic_stream(
                            payload, upstream_model, lease=lease, provider=self,
                            access_token=access_token, balance_before=balance_before,
                            deadline=deadline.deadline),
                        media_type="text/event-stream",
                        headers={"Cache-Control": "no-cache", "Connection": "close"},
                    )
                return StreamingResponse(
                    _synthesize_openai_stream(
                        payload, upstream_model, lease=lease, provider=self,
                        access_token=access_token, balance_before=balance_before,
                        deadline=deadline.deadline),
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "Connection": "close"},
                )

            try:
                payload = gate.payload
                if payload is None:
                    await gate.resp.aclose()
                    raise HTTPException(
                        status_code=502,
                        detail={"error": {
                            "message": "raccoon upstream returned non-JSON",
                            "type": "bad_gateway"}},
                    )
                await gate.resp.aclose()
                # 截断的半截参数必须在**这里**清掉：非流式直接回上游 JSON，
                # 不经过 _synthesize_* 那两条合成路径（见 _sanitize_payload_tool_calls）。
                payload = _sanitize_payload_tool_calls(payload)
                if protocol == "anthropic":
                    from ..protocols.anthropic_adapter import (
                        chat_completion_to_anthropic_message,
                    )

                    payload = chat_completion_to_anthropic_message(payload, original)
                # 非流式在这里结算（流式在 _synthesize_*.finally 里）。
                # 结算读余额也要算进 60s：超时就**不结算**，直接返回内容——
                # 拿不到差值是小事，让已经成功的请求因为记账超时而失败才是大事
                # （_settle_credit 只在 after 是数字时才写，不会编出一个数）。
                after = await _balance_within_deadline(self, access_token, deadline)
                self._settle_credit(ACCOUNT_META.get(), balance_before, after)
                return JSONResponse(content=payload)
            finally:
                lease.release()

        # 到这里 last_status 仍是 0 = 没有任何请求拿到过上游响应、也没 AuthError/
        # 超时——只可能是全部账号都被窗口跳过（开头快路径或 acquire 后复查）。
        # 不能用 tried == 0 判：复查失败的账号 tried 已经加过了。
        if last_status == 0 and (rate_limited or budget_limited):
            # 全部账号都是「滑动窗口到顶」被跳过的：一个上游请求都没发。
            # 直接 429 并说清最快多久恢复——调用方（model_order）据此换通道。
            # token 预算到顶优先报：它的恢复时间（分钟到小时）远长于请求数
            # 窗口（秒到分钟），报错了会让调用方按错误的 retry_after 空等。
            if budget_limited:
                recover = min(budget.recovery_in(a) for a in budget_limited)
                reasons = [budget.stop_reason(a) for a in budget_limited]
                kinds = sorted({r["kind"] for r in reasons if r})
                raise HTTPException(
                    status_code=429,
                    detail={"error": {
                        "message": (
                            f"raccoon 所有账号均达 token 预算上限（"
                            f"{'/'.join(kinds)}，账号 {len(budget_limited)} 个），"
                            f"最快 {recover:.0f}s 后恢复；未打上游"),
                        "type": "rate_limit_error",
                        "retry_after_s": round(recover, 1),
                        "budget": [r for r in reasons if r],
                    }},
                )
            recover = min(rate_win.recovery_in(a) for a in rate_limited)
            n1, n5 = rate_win.counts(rate_limited[0])
            raise HTTPException(
                status_code=429,
                detail={"error": {
                    "message": (
                        f"raccoon 所有账号均达频率上限（滑动窗口 "
                        f"{n1}/{rate_win.per_minute}/min · "
                        f"{n5}/{rate_win.per_5min}/5min，账号 {len(rate_limited)} 个），"
                        f"最快 {recover:.0f}s 后恢复；未打上游"),
                    "type": "rate_limit_error",
                    "retry_after_s": round(recover, 1),
                }},
            )

        raise HTTPException(
            status_code=last_status if last_status in (401, 402, 429, 504) else 502,
            detail={"error": {
                "message": (f"raccoon 所有账号均不可用"
                            f"（最后错误 HTTP {last_status or 'n/a'}"
                            f"{(': ' + last_detail) if last_detail else ''}）"),
                "type": ("rate_limit_error" if last_status in (402, 429)
                         else "timeout" if last_status == 504
                         else "bad_gateway"),
            }},
        )

    # ---- 首事件闸门 --------------------------------------------------

    async def _gate_first_event(self, resp: httpx.Response,
                                upstream_model: str) -> "_Gate":
        """校验上游响应再决定采用还是换号。

        三件事：

        1. **识别带内错误**：上游偶发把错误塞进 200 的响应里（``{"error":...}``）。
        2. **校验 model 回显**：未知模型会静默回落默认模型，必须比对。
        3. **识别非 JSON**：拿不到 payload = 假成功，换号。

        只处理**非流式**响应。上游请求统一非流式，客户端要流式由
        ``_synthesize_openai_stream`` 在本地合成。以前这里还有一条读
        ``aiter_lines()`` 的 SSE 分支，改成
        全非流式之后不可达，已删除——留着会让后来者以为流式仍走上游。
        """
        try:
            payload = resp.json()
        except ValueError:
            return _Gate(resp=resp, committed=True, payload=None)
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict):
                # 带内错误的形状是 ``{"error": {"code": ..., "message": ...}}``。
                # 这里把 ``{"error": {...}}`` 重新序列化进 error_message，
                # 与非 2xx 分支的 ``_error_detail`` 保持**同一种形状**——下游
                # ``_extract_code`` 递归抠码、`is_*(200, code, message)` 的分类
                # 才能两条路径共用。原来只取了 message，业务码 200108 /
                # 1000007 在带内错误里全丢了，判定只剩文案兜底。
                return _Gate(resp=resp, error_code=int(err.get("code") or 502),
                             error_message=json.dumps({"error": err},
                                                      ensure_ascii=False))
            if not model_echo_matches(payload, upstream_model):
                return _Gate(resp=resp, model_mismatch=True,
                             echoed_model=str(payload.get("model") or ""))
        return _Gate(resp=resp, committed=True,
                     payload=payload if isinstance(payload, dict) else None)


    # ---- 模型目录刷新 --------------------------------------------------

    async def refresh_models(self, force: bool = False) -> int:
        """从上游拉模型目录并覆盖内存表；返回条目数。

        目录里带 ``billing_effective_multiplier``，是「哪些模型限免」的唯一
        权威来源——所以刷新不只是补模型名，也是重新对齐积分倍率。

        失败时保留现有表并记 ``catalog_error``（面板可显示），不抛给调用方：
        刷新目录是管理操作，不该因为一次网络抖动把整页打成 500。
        """
        self._catalog_error = ""
        accounts = list_accounts()
        if not accounts:
            self._catalog_error = "未导入账号"
            return len(self._models)
        last_error = ""
        for acct in accounts:
            try:
                token, _cred = await asyncio.to_thread(ensure_account_token, acct.id)
            except AuthError as exc:
                last_error = str(exc)
                continue
            payload = await asyncio.to_thread(self._fetch_json, CATALOG_PATH, token)
            models = parse_catalog(payload) if payload else []
            if not models:
                last_error = "上游目录为空"
                continue
            self._models = models
            self._model_by_id = {str(m["id"]): m for m in models}
            log.info("raccoon 模型目录已刷新：%d 个模型（账号 %s）",
                     len(models), acct.id)
            return len(models)
        self._catalog_error = last_error or "刷新失败"
        log.warning("raccoon 模型目录刷新失败：%s", self._catalog_error)
        return len(self._models)

    # ---- 额度 / 签到：实现在 quota.py，这里保留同名转发 ---------------
    #
    # 这些薄封装不是冗余：``forward`` 在**本模块**直接调 ``self._balance_now`` /
    # ``self._settle_credit``，测试也按 ``provider._xxx`` 旧路径 patch 与直调。
    # 转发时按属性现取（``quota.xxx`` 每条调用都重新查），所以 patch 到
    # provider 上的同名属性/函数仍然生效。

    supports_checkin = True

    def quota(self) -> dict[str, Any] | None:
        return quota.quota(self)

    def checkin_status(self) -> dict[str, Any] | None:
        return quota.checkin_status(self)

    #: 每日积分要过阿里云验证码，自动领取必然失败——管理页据此把用户引到
    #: 面板里的「验证并领取」（见 web/static/benefits_raccoon_claim.js）。
    manual_captcha_hint = (
        "每日积分需人机验证：点此账号下的「验证并领取」，拖一下滑块即可")

    def checkin_claim(self) -> dict[str, Any] | None:
        return quota.checkin_claim(self)

    def quota_epoch(self) -> str:
        return quota.quota_epoch(self)

    def _quota_one(self, acct: Any, index: int, *, multi: bool
                   ) -> tuple[list[dict[str, Any]], bool]:
        return quota._quota_one(self, acct, index, multi=multi)

    def _fetch_json(self, path: str, access_token: str,
                    params: dict[str, Any] | None = None) -> dict[str, Any]:
        return quota._fetch_json(self, path, access_token, params)

    def _balance_now(self, access_token: str) -> float | None:
        return quota._balance_now(self, access_token)

    def _settle_credit(self, frame: dict[str, Any] | None,
                       before: float | None, after: float | None) -> None:
        quota._settle_credit(frame, before, after)

    def _items_from_balance(self, parsed: dict[str, Any], prefix: str,
                            bills: list[dict[str, Any]] | None = None,
                            ) -> list[dict[str, Any]]:
        return quota._items_from_balance(parsed, prefix, bills)

    def _bills(self, access_token: str, *, limit: int = 50) -> list[dict[str, Any]]:
        return quota._bills(self, access_token, limit=limit)

    def _first_account_token(self) -> tuple[str, str] | None:
        return quota._first_account_token(self)

    def _checkin_for_account(self, acct: Any, *,
                             index: int) -> tuple[dict[str, Any] | None, str]:
        return quota._checkin_for_account(self, acct, index=index)

    def _claim_for_account(self, acct: Any, *, index: int) -> dict[str, Any]:
        return quota._claim_for_account(self, acct, index=index)

    def _run_page_boot(self, access_token: str, device_id: str) -> None:
        quota._run_page_boot(self, access_token, device_id)


# ---------------------------------------------------------------------------
# 闸门类型 / 流适配 / 工具函数
# ---------------------------------------------------------------------------

class _Gate:
    """首事件闸门的判定结果。

    ``lines`` 是闸门持有的**在途行迭代器**：httpx 响应流一次性消费，闸门读过
    之后再调 ``resp.aiter_lines()`` 会抛 StreamConsumed。后续「透传剩余流」
    （_ReplayStream）与「换号前排空」都必须续跑这同一个迭代器。
    """

    __slots__ = ("resp", "committed", "buffered", "lines", "payload",
                 "eof", "timed_out", "saw_any", "error_code", "error_message",
                 "model_mismatch", "echoed_model")

    def __init__(self, *, resp: httpx.Response, committed: bool = False,
                 buffered: list[str] | None = None,
                 lines: AsyncIterator[str] | None = None,
                 payload: dict[str, Any] | None = None,
                 eof: bool = False, timed_out: bool = False,
                 saw_any: bool = False, error_code: int = 0,
                 error_message: str = "", model_mismatch: bool = False,
                 echoed_model: str = "") -> None:
        self.resp = resp
        self.committed = committed
        self.buffered = buffered or []
        self.lines = lines
        self.payload = payload
        self.eof = eof
        self.timed_out = timed_out
        self.saw_any = saw_any
        self.error_code = error_code
        self.error_message = error_message
        self.model_mismatch = model_mismatch
        self.echoed_model = echoed_model


async def _drain(resp: httpx.Response, lines: AsyncIterator[str] | None = None) -> None:
    """排空并关闭上游响应（释放连接回池，避免半读连接卡住 pool）。"""
    try:
        if lines is not None:
            async for _ in lines:
                pass
        elif not resp.is_closed:
            await resp.aread()
    except Exception:  # noqa: BLE001 - 排空失败也要关
        pass
    finally:
        try:
            await resp.aclose()
        except Exception:  # noqa: BLE001
            pass


async def _error_detail(resp: httpx.Response) -> str:
    """读上游错误体（截断），读不到退回状态码。"""
    try:
        raw = await resp.aread()
        text = raw.decode("utf-8", errors="replace").strip()
    except Exception:  # noqa: BLE001
        return f"HTTP {resp.status_code}"
    if not text:
        return f"HTTP {resp.status_code}"
    return text[:300]


def _extract_code(detail: str) -> str:
    """从错误体里抠业务码（字符串形式，便于集合比较）。

    **必须钻进 ``error`` 字典**：上游两种错误体都出现过——
    ``{"code": 200108, ...}`` 与 ``{"error": {"code": 1000007, ...}}``。
    老版本只认顶层标量，遇到后者直接返回 ``""``，于是「零余额」被当成
    「没人认领的 400」进了 60s 兜底冷却（实测 39 次）。这里按
    ``code`` → ``error_code`` → ``error``（字典则先看它自己的 ``code``/
    ``error_code``，仍没有就再往下递归）的顺序找。
    """
    try:
        payload = json.loads(detail)
    except (ValueError, TypeError):
        return ""
    return _code_from_obj(payload, depth=0)


#: 递归上限。错误体最多 ``{"error": {"error": {...}}}`` 这种形状，3 层足够；
#: 加个上限只是防止有人塞个自引用结构（json 解析出来的对象不会成环，但上限
#: 让意图更明确）。
_CODE_MAX_DEPTH = 3


def _code_from_obj(payload: Any, *, depth: int) -> str:
    if depth > _CODE_MAX_DEPTH or not isinstance(payload, dict):
        return ""
    for key in ("code", "error_code"):
        val = payload.get(key)
        if isinstance(val, (str, int)) and not isinstance(val, bool):
            return str(val)
    return _code_from_obj(payload.get("error"), depth=depth + 1)


#: 单次客户端请求里，最多容忍几个账号被判定「账号级限制」。
#:
#: 取 1：第一个号撞上时换一个号试，第二次撞上就停手。
#:
#: 为什么不是 0（原行为）：实测 2026-11-30 12:22 同一秒内，账号 c1524815 回
#: ``200109``、而 c3575334 / d2c56996 回 200 正常——冻结状态是**逐账号**的，
#: 不是全局的。原行为一旦撞到一个被封的号就整轮放弃，即使还有 4 个健康号可用，
#: 用户看到的就是「动不动就整个通道不可用」。
#:
#: 为什么不是更大：每次「换号重试」都是一次新的上游调用，而 200108/200109 的
#: 判定依据里包含「异常调用」形态本身——在同一轮里连续撞好几个号，正好符合
#: 上游要抓的模式。1 次换号是「确认不是全局封禁」，再多就是赌博。
_MAX_RISK_STOPS_PER_REQUEST = 1


def _should_stop_after_risk(risk_stops: int, tried: int, total: int) -> bool:
    """撞到账号级限制后，这一轮是否该停手。"""
    if risk_stops > _MAX_RISK_STOPS_PER_REQUEST:
        return True
    # 已经把所有候选都试过了，停不停都一样。
    return tried >= total


def _mark_account_limited(account_id: str, code: str, detail: str) -> bool:
    """按上游码记「账号级限制」冷却，返回是否 ``200109``（整号封禁）。"""
    if failover.is_client_blocked(0, str(code), detail):
        failover.mark_cooldown(account_id, client_blocked=True,
                               reason=f"非官方客户端封禁(200109): {detail}")
        return True
    failover.mark_cooldown(account_id, risk_control=True,
                           reason=f"账号风控(200108): {detail}")
    return False


def _record_prompt_tokens(budget: token_budget.TokenBudget,
                          account_id: str, payload: dict[str, Any] | None) -> int:
    """把这次请求的 prompt_tokens 记进 token 预算，返回记了多少（0 = 没记）。

    只认 ``usage.prompt_tokens``：上游 v2 的 usage 是 OpenAI 口径。缺失或非
    正数就不记——预算宁可少记也不能瞎估，估高了会把健康号白白挡住。
    """
    if not isinstance(payload, dict):
        return 0
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return 0
    try:
        prompt = int(usage.get("prompt_tokens") or 0)
    except (TypeError, ValueError):
        return 0
    if prompt <= 0:
        return 0
    budget.record(account_id, prompt)
    return prompt


def _check_account_block(account_id: str) -> None:
    left, kind = failover.cooldown_left(account_id)
    if left > 0 and kind == "client_blocked":
        raise HTTPException(status_code=429, detail={"error": {
            "message": "raccoon 收到上游限制（200109），本地已暂停该账号，倒计时不代表上游解封",
            "type": "rate_limit_error", "retry_after_s": max(1, int(left)),
        }})


def _risk_control_stop(account_id: str, *, client_blocked: bool = False) -> HTTPException:
    """账号级风控（``200108``）时**终止整轮换号**，不再打下一个账号。

    为什么不能继续换号：``200108`` 是账号级判定（见
    ``failover.is_account_risk_control``），同一个请求换到别的账号打，等于
    再赌一次「这个号会不会也被判异常」——而这正是把健康账号一个个拖下水
    的路径。2026-11-28 02:07:28/29 实测：一个客户端请求在同一秒把两个号撞成
    风控；随后 30 分钟冷却一到点，探路请求又把几个号重新锁住，5 个号全挂、
    连续几小时无一可用。

    与其它 4xx 的分工：模型级限流（``user_model_rate_limited``）只挡一个
    模型、换个号确实可能成功，所以仍然 ``continue``；积分耗尽（402）是整号
    停摆但换号有效（别的号有钱），也仍然 ``continue``。只有账号风控是
    「继续试会扩大损失」，所以在这里硬停。
    """
    # 冷却时长按该账号的连续命中次数递进（12h → 24h），不是固定值——见
    # failover._RISK_CONTROL_ESCALATION_S 的实测注释。
    if client_blocked:
        _check_account_block(account_id)
    left, _kind = failover.cooldown_left(account_id)
    hours = max(1.0, round(left / 3600.0, 1))
    code = "200109" if client_blocked else "200108"
    cause = ("上游判定为非官方客户端访问（200109，整号封禁，不支持提前恢复）"
             if client_blocked else "上游账号风控（200108）")
    return HTTPException(
        status_code=429,
        detail={"error": {
            "message": (f"raccoon 账号 {account_id} 触发{cause}，"
                        "已停止继续换号：这类判定是账号级的，换号只会把其它账号"
                        f"也拖下水。该账号冷却约 {hours:g} 小时后自动恢复，"
                        "期间请改用其它通道"),
            "type": "rate_limit_error",
            "retry_after_s": int(left or failover._RISK_CONTROL_COOLDOWN_S),
        }},
    )


def _is_session_dead(status: int, detail: str) -> bool:
    """会话是否被判死（需要重新登录，而不是简单重试）。

    上游用几个业务码表达这件事：``device_bind_required``（200811）/
    ``needs_relogin`` / ``trusted=false``。401 已单独处理，这里认 403 + 业务码。
    """
    if status not in (401, 403):
        return False
    text = (detail or "").lower()
    return ("device_bind" in text or "needs_relogin" in text
            or "relogin" in text or "session" in text and "expired" in text)

