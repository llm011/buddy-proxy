"""千问办公（QwenWorkCN）provider：MaaS 直连，双协议原生透传。

## 上游能力（全部实测）

| 能力 | 状态 | 说明 |
|---|---|---|
| OpenAI ``/v1/chat/completions`` | ✅ | 非流式 + 流式 |
| Anthropic ``/v1/messages`` | ✅ | **原生支持**，连 ``thinking`` 块都给 |
| 工具调用 | ✅ | OpenAI ``tool_calls`` / Anthropic ``tool_use`` |
| ``usage`` | ✅ | 含 ``prompt_tokens_details.cached_tokens`` |
| 模型目录 | ⚠️ | MaaS 无 ``/v1/models``（404）；App 网关有 ``/api/desktop/chat-modes``（需 JWT） |

因为是**原生双协议**，本 provider 不做任何协议转换——拿到请求体直接转发，
把响应原样回给客户端。这比 kiro 那条通道简单得多（那边要自己拼
``conversationState``、解析二进制 EventStream）。

## 模型目录从哪来

1. **本地静态表**（:data:`FALLBACK_MODELS`）——保证开箱可用，按网关
   ``/api/desktop/chat-modes`` 与客户端面板核对（含 ``price_factor`` /
   ``is_vl`` / 1M 上下文）
2. App 的本地目录缓存 ``~/.qwenworkcn/.models/*/catalog-*``——``UU1D`` 开头
   的自定义封装，不解它

UI 上显示 ``Qwen3.8-Max``，但 API 只认全小写 ``qwen3.8-max``（踩过：大小写
不对回 ``invalid_request``，且不提示"模型不存在"）。对外 id 统一小写，
同时接受大小写混写的别名。

## 鉴权

见 :mod:`.credentials` —— OAuth JWT → mint token → 自刷新，全程不碰 Keychain。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from typing import Any, AsyncIterator, Sequence

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from buddy_proxy.core.send_trace import note_send
from . import credentials as creds
from ..core.errors import describe_exception
from ..providers.base import BaseProvider

log = logging.getLogger(__name__)

#: 已知模型（静态目录表）。
#:
#: 2026-11-17 更新：客户端新版已直接在选择器给出精确倍率（并可在网关
#: ``/api/desktop/chat-modes`` 交叉核对 ``price_factor`` / ``is_vl`` /
#: ``max_input_tokens``），取代早先「以 qwen3.8-max=1.0 手工标定」的估算表。
#:
#: 11 个模型均已实测通过 ``/v1/chat/completions``（带 ``images=True`` 的均已
#: 实测图片输入 200）；``DeepSeek-V4.1-Flash`` 在 ``chat-modes`` 里的 key 为
#: ``deepseek-flash``，对外仍统一用全站一致的 ``deepseek-v4.1-flash``（实测
#: 原样可直通且读图正常）；``Qwen3.8-Max`` 在 ``chat-modes`` key 为
#: ``qwen3.8-max-preview``，对外保留 ``qwen3.8-max``（两条实测均可用）。
#: ``ling-3.1-flash`` 的 ``0.1`` 为客户端当前「限时 1 折」活动价。
FALLBACK_MODELS: tuple[dict[str, Any], ...] = (
    # ---- Qwen 系 ----
    {"id": "qwen4-max", "name": "Qwen4-Max", "credits": 1.6, "images": True, "context_window": 1_000_000},
    {"id": "qwen3.8-max", "name": "Qwen3.8-Max", "credits": 1.8, "images": True, "context_window": 1_000_000},
    {"id": "qwen3.8-flash", "name": "Qwen3.8-Flash", "credits": 0.1, "images": True, "context_window": 1_000_000},
    # ---- 百灵（Ling）系 ----
    {"id": "ling-3.1-flash", "name": "Ling-3.1-Flash", "credits": 0.1, "images": False, "context_window": 1_000_000},
    # ---- DeepSeek 系 ----
    {"id": "deepseek-v4.1-flash", "name": "DeepSeek-V4.1-Flash", "credits": 0.1, "images": True, "context_window": 1_000_000},
    {"id": "deepseek-v4-pro", "name": "DeepSeek-V4-Pro", "credits": 0.2, "images": False, "context_window": 1_000_000},
    # ---- GLM 系（智谱）----
    {"id": "glm-5.3", "name": "GLM-5.3", "credits": 1.2, "images": False, "context_window": 1_000_000},
    {"id": "glm-5.3-flash", "name": "GLM-5.3-Flash", "credits": 0.2, "images": False, "context_window": 1_000_000},
    # 2026-11-24 新增：倍率与上下文直接读网关 ``/api/desktop/chat-modes``
    # ——``price_factor: 1.2`` / ``max_input_tokens: 1000000``
    # （``context_config`` 只给 1M 一档且是默认档）。倍率与 GLM-5.3 恰好相同，
    # 但它多了 ``badges: [{kind: promotion, labels: {zh: 首发上线}}]``：
    # 那只是新上线角标，``promotion`` 里**没有** ``beforePromotionPriceFactor``，
    # 说明 1.2 是原价、不是折扣价。别自己编一个「立减」出来。
    #
    # **``images`` 必须是 True，尽管目录里写着 ``is_vl: false``——那个字段是错的。**
    # 实测 128px 纯色图：红/绿/黄/蓝四种颜色全答对（prompt 里没有任何颜色暗示），
    # 说明它真在读图，不是蒙的。对照组同门 GLM-5.3 传同样四张图全部
    # 400 ``invalid_request``——所以这不是「GLM 系都能读图」，是 5.4 这个型号
    # 独有而目录没跟上。不声明 True 的代价：pi-ai 会按 input:[text] 把图片
    # 剥掉，用户发图直接丢内容还不报错。
    {"id": "glm-5.4", "name": "GLM-5.4", "credits": 1.2, "images": True, "context_window": 1_000_000},
    # ---- Kimi 系（月之暗面）----
    {"id": "kimi-k3.1-pro", "name": "Kimi-K3.1-Pro", "credits": 2.4, "images": True, "context_window": 1_000_000},
    # ---- MiniMax 系 ----
    {"id": "minimax-m3.1-flash", "name": "MiniMax-M3.1-Flash", "credits": 0.2, "images": True, "context_window": 1_000_000},
    # ---- StepFun（阶跃星辰）系 ----
    {"id": "step-5-preview", "name": "Step-5-Preview", "credits": 0.7, "images": True, "context_window": 1_000_000},
)

def _env_float(name: str, default: float) -> float:
    """读环境变量里的正数；缺省/非法/非正数一律回落到 ``default``。"""
    try:
        value = float(os.environ.get(name) or default)
    except ValueError:
        return default
    return value if value > 0 else default


#: 上游读超时（秒）。``httpx.Timeout(read=...)`` 是**两次读之间**的最大间隔，
#: 不是总时长上限——本通道是**原生流式**（``stream=True`` 透传），所以大
#: context 请求从发出到上游吐出**首个**字节完全可能超过 300 秒，而这里原先写死
#: 300 秒 → ``ReadTimeout`` 被当成传输层失败直接冒给客户端，形态与渠道拦截的
#: 400 相似但根因不同（codebuddy 2026-11-07 实测踩过同一个坑，见
#: ``codebuddy_provider/pipeline.py`` 的 ``UPSTREAM_READ_TIMEOUT_S``）。
#:
#: 放大到 1800s 后「卡死不动」由下面的 ``_IDLE_TIMEOUT_S`` 兜住：只有挂着连接、
#: 一个字节都不来的情况才判死，TCP 还活着但彻底没动静这一层由读超时兜底。
#: 两者同时存在，所以读超时调大不会让死连接拖满 30 分钟。
#:
#: 环境变量 ``QWENPC_UPSTREAM_READ_TIMEOUT`` 可覆盖（秒，>0），用于按需调回。
#: **import 时求值一次**：改了环境变量要重启网关才生效（与其它 ``BUDDY_*`` 一致）。
UPSTREAM_READ_TIMEOUT_S = _env_float("QWENPC_UPSTREAM_READ_TIMEOUT", 1800.0)
#: 空闲超时（秒）：两次读之间超过它就判死连接。比读超时短得多，是「卡死不动」
#: 的真正防线；正常生成时上游每几百毫秒就有新 token，不会误伤。
_IDLE_TIMEOUT_S = _env_float("QWENPC_UPSTREAM_IDLE_TIMEOUT", 300.0)

_TIMEOUT = httpx.Timeout(connect=20.0, read=UPSTREAM_READ_TIMEOUT_S, write=60.0,
                         pool=15.0)

#: 非流式请求的读超时（秒）。**故意保持 300s 不跟着放大**：非流式走
#: ``await resp.aread()``，不经过 ``_passthrough`` 的空闲超时，此时 read 超时
#: 就是「整条响应」的上限——放大它等于让上游挂死时白等半小时。
_NONSTREAM_READ_TIMEOUT_S = 300.0

_SSE_HEADERS = {"Cache-Control": "no-cache", "Connection": "close"}

#: 协议 → 上游路径。两条都是**原生**支持，所以直接透传、不做转换。
_PROTOCOL_PATHS = {
    "openai": "/v1/chat/completions",
    "anthropic": "/v1/messages",
}

#: 额度查询的进程内缓存（秒）。
_QUOTA_TTL_S = 3.0

#: 额度快照缓存：``(ts, remaining)``。
_quota_cache: tuple[float, float | None] = (0.0, None)

#: 调用后**轮询等待稳定**的最长时间（秒）与间隔。
#:
#: 上游在调用结束后约 1 秒内会返回一个「比真实值低 20」的临时值（实测三轮
#: 完全一致）::
#:
#:     调用前        394.8859
#:     +0.0s        374.8858   ← 低 20（结算中）
#:     +0.4s        374.8858   ← 还在低
#:     +0.8s        394.8494   ← 稳定
#:
#: 所以这里不是「睡固定时间再查一次」，而是**轮询到连续两次读数一致**为止
#: ——固定 sleep 在网络慢时可能还没结算完，快时又白等。
#: 采样次数。结算通常在 1.7s 内完成（实测 20 秒连续观察），但**偶尔会拖到
#: 5 秒以上**（并发/网络慢时）。0.7s × 8 次 ≈ 5.6s，覆盖最坏情况的绝大多数；
#: 再长就是在拿用户等待时间换一个参考数字，不值。
_QUOTA_POLL_SAMPLES = 8

_QUOTA_POLL_TIMEOUT_S = 10.0
_QUOTA_POLL_GAP_S = 0.7

#: 调用前采样的次数与间隔（取最大值，避开偶发抖动）。
_QUOTA_PRE_SAMPLES = 3
_QUOTA_SAMPLE_GAP_S = 0.35

#: 单次消耗的**兜底上界**（无 token 数据时用）。
#:
#: 真实消耗**不是固定量级**——它随请求规模线性增长（实测同一模型）：
#:
#: ======= ========== ========
#: 输入 token   扣费     每千 token
#: ======= ========== ========
#: 2 088     0.118    0.057
#: 10 088    1.353    0.134
#: 40 089   15.929    0.397
#: ======= ========== ========
#:
#: 所以**不能用一个固定阈值判断「是否异常」**——旧版写死 5.0，直接导致
#: 4 万 token 的请求（真实扣 15.9）被当成抖动丢掉，日志里只剩 None。
#: 现在按本次请求的 token 数动态算上界（见 :func:`_max_sane_credit`）。
#:
#: 这个值是**兜底**：拿不到 token 数时才用它，所以取 1.0 而不是 5.0
#: ——实测真实单次消耗在 0.0x 量级（glm-5.3 连发 6 次：0.0172~0.0188），
#: 上界放宽等于放行错数。有 token 数时由 ``_max_sane_credit`` 按规模放大。
#:
#: ⚠ 2026-11-24 修：这里曾经有**两个** ``_MAX_SANE_CREDIT``（5.0 在前、1.0
#: 在后），#235 想降值时只加了一行新的、没删旧的。后定义覆盖前定义，行为恰好
#: 正确，但读代码的人会以为生效的是 5.0。合并成一处。
_MAX_SANE_CREDIT = 1.0

#: 每千 token 的扣费上界（实测最贵 0.397/千，留 3 倍余量）。
_CREDIT_PER_1K_TOKENS_CAP = 1.2

#: 抖动的**已知幅度**（实测见过 20 和 5 两档）。
#:
#: 上游结算窗口内会先返回一个「真实值 - N」的中间值，N 不是固定的::
#:
#:     轮1: 365.3232 → 370.3055   （-5）
#:     轮2: 370.3055 → 370.2884   （无抖动，正常消耗）
#:     轮3: 365.2890 → 370.2713   （-5）
#:
#: 更早还观测到过 -20 的档位。所以**不能只按某个固定幅度过滤**——这里只用来
#: 做「事后修正」的候选，真正的主判据是下方 ``_quota_after`` 的「取最高值」。
#:
#: ⚠ 档位最小值取 2.0：真实单次消耗在 0.0x 量级，绝不会到 2；而把 1.0 这类
#: 小档位也列进来，会让「正常消耗 0.0171」被误判成抖动。
_JITTER_DROPS = (20.0, 5.0, 2.0)


async def _quota_once() -> float | None:
    try:
        return await asyncio.to_thread(creds.remaining_quota)
    except Exception as exc:  # noqa: BLE001 - 查额度失败不影响转发
        log.debug("qwenpc 额度查询失败: %s", type(exc).__name__)
        return None


async def _quota_before() -> float | None:
    """调用**之前**取额度基线。

    注意：基线本身也可能落在抖动值上（实测 ``369.86`` vs 真实 ``389.88``，
    差整整 20）。所以不能简单取「几次采样的最大值」——如果整组都采到了抖动
    值，最大值也是错的。

    做法：采一组，若**组内出现两个相差 20 的值**，说明这一组混着抖动值，
    取大的那个（真实值只会比抖动值大）；若整组一致，也照用——但记下这个值，
    调用后如果发现差值是负数，说明基线取错了，由 ``_spent_credit`` 兜住。
    """
    values: list[float] = []
    for i in range(_QUOTA_PRE_SAMPLES):
        v = await _quota_once()
        if v is not None:
            values.append(v)
        if i < _QUOTA_PRE_SAMPLES - 1:
            await asyncio.sleep(_QUOTA_SAMPLE_GAP_S)
    if not values:
        return None
    return max(values)


def _is_jitter(value: float | None, baseline: float | None) -> bool:
    """该读数是否「比基线低一个已知抖动幅度」。

    只用于**日志/兜底判断**；主判据是 ``_quota_after`` 的取最高值策略
    （见那里的说明）——因为抖动的幅度不固定，靠特征匹配总有漏网的。
    """
    if value is None or baseline is None:
        return False
    drop = baseline - value
    return any(abs(drop - d) < 1.0 for d in _JITTER_DROPS)


async def _quota_after(baseline: float | None) -> float | None:
    """调用**之后**取真实水位。

    实测的确定性规律（20 秒连续观察）：::

        before      370.0116
        +0.1s       365.0122   ← 抖动（-5）
        +1.7s       369.9945   ← 真实值，之后一直不动
        ...
        +19.4s      369.9945

    **结算在 1.7 秒内完成**，之后读数完全稳定。抖动只会「先低后高」，所以
    **这一段采样里的最大值就是真实水位**——不必等固定时长，也不必按固定
    幅度去猜（实测见过 -20 和 -5 两档）。

    早先版本「连续两次一致就收」会踩到两个坑：抖动值自己连续一致（提前收，
    拿到偏低值）；以及结算还没开始时读数一直等于基线（差值为 0，积分丢失）。
    取最大值同时解决这两件事。
    """
    end = time.monotonic() + _QUOTA_POLL_TIMEOUT_S
    samples: list[float] = []
    while time.monotonic() < end:
        cur = await _quota_once()
        if cur is not None:
            samples.append(cur)
            # 采样窗口覆盖过结算点（> _SETTLE_CONFIRM_S）且已有稳定读数就收
            if len(samples) >= _QUOTA_POLL_SAMPLES:
                break
        await asyncio.sleep(_QUOTA_POLL_GAP_S)
    if not samples:
        return None
    top = max(samples)
    if baseline is not None and abs(top - baseline) < 1e-9:
        # 整段都等于基线：结算尚未落地，当次不记（宁缺毋错）
        return None
    return top


def _max_sane_credit(tokens: int | None) -> float:
    """按本次请求规模算「合理消耗」上界。

    有 token 数就按 :data:`_CREDIT_PER_1K_TOKENS_CAP` 算（+1 的固定余量给
    小请求），否则退回 :data:`_MAX_SANE_CREDIT`。
    """
    if isinstance(tokens, int) and tokens > 0:
        return max(_MAX_SANE_CREDIT, tokens / 1000.0 * _CREDIT_PER_1K_TOKENS_CAP + 1.0)
    return _MAX_SANE_CREDIT


def _spent_credit(before: float | None, after: float | None,
                  *, tokens: int | None = None) -> float | None:
    """由前后额度算本次消耗；不可信时返回 None。

    ``after`` 已由 :func:`_quota_after` 过滤掉抖动值。这里还要处理
    **基线本身踩到抖动值**的情况（实测会发生）：那时差值是 ``-20 + 真实消耗``，
    用固定的抖动幅度把它修正回来。
    """
    if before is None or after is None:
        return None
    spent = before - after
    # 基线踩了抖动值（偏小一个已知幅度）→ 差值约为负的那个幅度，加回来
    if spent < 0:
        for drop in _JITTER_DROPS:
            if abs(spent + drop) < 1.0:
                spent = spent + drop
                break
    if spent <= 0 or spent > _max_sane_credit(tokens):
        log.debug("qwenpc 额度差 %.4f 不可信（before=%s after=%s），跳过",
                  spent, before, after)
        return None
    return round(spent, 6)


def provider_models() -> list[dict[str, Any]]:
    """对外模型列表（OpenAI /v1/models 元素形状）。"""
    out = []
    for item in FALLBACK_MODELS:
        model = {
            "id": item["id"],
            "object": "model",
            "created": 0,
            "owned_by": "qwenpc",
            "name": item.get("name") or item["id"],
        }
        if "images" in item:
            model["images"] = item["images"]
        if "credits" in item:
            model["credits"] = item["credits"]
        if "context_window" in item:
            model["context_window"] = item["context_window"]
        out.append(model)
    return out


#: ``chat-modes`` 里 key 与对外 id 不一致的映射（实测）。
#:
#: 上游目录用的是「内部 key」，而客户端选择器和我们的历史配置用的是对外名。
#: 不映射的话刷新一次会把 ``qwen3.8-max`` 变没、多出一个 ``qwen3.8-max-preview``，
#: 所有指着前者的 ``model_order`` 配置集体失效。
_CATALOG_ID_OVERRIDES: dict[str, str] = {
    "qwen3.8-max-preview": "qwen3.8-max",
    "deepseek-flash": "deepseek-v4.1-flash",
}


def models_from_catalog(catalog: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把 ``chat-modes`` 的 ``catalog`` 转成 :data:`FALLBACK_MODELS` 同形的表。

    几个必须处理的坑（都是实测踩出来的）：

    * ``key`` 不等于对外 id —— 见 :data:`_CATALOG_ID_OVERRIDES`；
    * 展示名要用 ``i18n.display_name.zh``，``key`` 是 ``flash``/``pro`` 这种内部
      名，直接显示用户看不懂；
    * ``enable: false`` 的条目上游已停用，不能进目录（否则选择器里选了就报错）；
    * ``price_factor`` 为 0 是**真实免费**（会员限免），不是「没填」——不能
      当缺省值丢掉；
    * ``is_vl`` 不可信：``glm-5.4`` 目录写着 ``false`` 但实测能读图。已知修正见
      :data:`_IMAGES_OVERRIDES`。
    """
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in catalog:
        if not isinstance(item, dict):
            continue
        # 停用条目不能进目录——用户选中后请求直接 400，且不会说「模型已停用」。
        #
        # 判定要同时覆盖三种假值：实测 2026-11-29 的 14 条**全是布尔 true**，
        # 但这字段哪天变成 ``0`` 或字符串 ``"false"`` 时，``is False`` 判不出来，
        # 停用模型会静默混进列表。反过来**不能**写 ``not enable``：上游不给这个
        # 字段时 ``not None`` 为真，会把整个目录清空，比放行一个停用模型严重得多。
        enable = item.get("enable")
        if enable is False or enable == 0 or enable == "false":
            continue
        raw_key = str(item.get("key") or "").strip()
        if not raw_key:
            continue
        mid = _CATALOG_ID_OVERRIDES.get(raw_key, raw_key).lower()
        if mid in seen:
            continue
        seen.add(mid)
        i18n = item.get("i18n") if isinstance(item.get("i18n"), dict) else {}
        names = i18n.get("display_name") if isinstance(i18n.get("display_name"), dict) else {}
        name = str(names.get("zh") or names.get("en") or mid)
        pf = item.get("price_factor")
        entry: dict[str, Any] = {"id": mid, "name": name}
        if isinstance(pf, (int, float)) and not isinstance(pf, bool):
            entry["credits"] = float(pf)
        if "is_vl" in item:
            entry["images"] = _IMAGES_OVERRIDES.get(mid, bool(item.get("is_vl")))
        max_in = item.get("max_input_tokens")
        if isinstance(max_in, int) and max_in > 0:
            entry["context_window"] = max_in
        out.append(entry)
    return out


#: 目录里 ``is_vl`` 写错、但实测能读图的模型。
#:
#: ``glm-5.4``：目录 ``is_vl: false``，实测 128px 纯色图红/绿/黄/蓝四种全答对
#: （prompt 里没有任何颜色暗示）；同门 ``glm-5.3`` 传同样四张图全部 400
#: ``invalid_request``——所以这不是「GLM 系都能读图」，是 5.4 独有而目录没跟上。
#: 漏标的代价：pi-ai 会按 ``input:[text]`` 把图片剥掉，用户发图直接丢内容还不报错。
_IMAGES_OVERRIDES: dict[str, bool] = {
    "glm-5.4": True,
}


def resolve_model(model: str) -> str:
    """客户端给的模型名 → 上游名。

    上游**只认全小写**（``qwen3.8-max``）。UI 显示的是 ``Qwen3.8-Max``，用户很
    可能直接抄过来——所以这里统一 ``lower()``，而不是报错。带 ``qwenpc/``
    前缀也剥掉。
    """
    want = (model or "").strip()
    if "/" in want:
        prefix, _, rest = want.partition("/")
        if prefix == "qwenpc" and rest:
            want = rest
    return want.lower()


class QwenpcProvider(BaseProvider):
    """千问办公（QwenWorkCN）桌面上游的 MaaS 通道。"""

    id = "qwenpc"
    name = "QwenWork (千问办公)"

    #: 与其它聚合/网关型通道同档：裸名撞车时让位给原生通道。
    route_priority = 50

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        #: 从上游拉到的目录；``None`` = 还没拉过，用静态表 ``FALLBACK_MODELS``。
        #: 只在 ``refresh_models`` 里赋值，重启后回到静态表——静态表是保底，
        #: 不能因为某次刷新失败就永久丢掉。
        self._models: list[dict[str, Any]] | None = None

    # -- 目录 ---------------------------------------------------------------

    def models(self) -> Sequence[dict[str, Any]]:
        return self._models if self._models is not None else provider_models()

    async def refresh_models(self, force: bool = False) -> list[dict[str, Any]]:
        """从官方 ``/api/desktop/chat-modes`` 强拉模型目录。

        ``force`` 只为统一刷新接口保留：本通道没有 TTL 缓存，每次调用都请求上游。

        拉取失败**抛错并保留旧目录**（``self._models`` 不动），由管理页转成可读
        502。这条很重要：目录是 ``model_order`` 的路由依据，清空等于所有请求
        同时失去候选。
        """
        del force
        try:
            catalog = await asyncio.to_thread(creds.chat_modes)
        except creds.CredentialError as exc:
            raise RuntimeError(str(exc)) from exc
        models = models_from_catalog(catalog)
        if not models:
            raise RuntimeError("模型目录里没有可用条目（catalog 全被 disable 或解析失败）")
        self._models = models
        return list(models)

    #: 不在 ``/v1/models`` 展示、但实测上游仍接且老配置/``chat-modes`` 可能用到的名。
    _HIDDEN_MODELS = frozenset({
        "qwen3.8-max-preview",      # chat-modes 原始 key（对外展示 qwen3.8-max）
        "deepseek-v4-flash",        # 旧版（已被 deepseek-v4.1-flash 取代）
        "kimi-k3.1-pro-highspeed",  # 已从面板/目录移出，但上游仍可用
    })

    def accepts_model(self, model: str, aliases: bool = True) -> bool:
        want = (model or "").strip()
        if not want:
            return False
        bare = want.removeprefix(f"{self.id}/").lower()
        if any(str(m["id"]) == bare for m in self.models()):
            return True
        return bool(aliases and bare in self._HIDDEN_MODELS)

    # -- 认证 ---------------------------------------------------------------

    def ensure_auth(self) -> None:
        """不主动连 App——只检查有没有缓存/凭证来源。

        真正的取 token 放在 ``forward`` 里按需做：``ensure_auth`` 在启动阶段
        被调用，那时去抓 JWT 会**在启动时拉起千问 App**，这个副作用太重。
        """
        return None

    def health(self) -> dict[str, Any]:
        cached = creds._load_cache()  # noqa: SLF001 - 同包内直接用
        expires = cached.get("expires_at")
        return {
            "id": self.id,
            "name": self.name,
            # 用 ``self.models()`` 而不是 ``provider_models()``：刷新过目录后
            # health 还报静态表，前端拿它做「已选模型是否仍存在」的判断时会
            # 认为刚拉到的 flash/pro 不存在。
            "models": [str(m["id"]) for m in self.models()],
            "cached_token": bool(cached.get("token")),
            "token_expires_in_s": (
                int(float(expires) - time.time())
                if isinstance(expires, (int, float)) else None),
        }

    # -- 额度（管理页「额度」卡） -------------------------------------------

    def quota(self) -> dict[str, Any] | None:
        """查额度卡数据，返回 ``{"items": [...], "level": ...}``。

        上游的个人版**没有配额分母**：``account-context`` 的 ``quota`` 只给
        ``remaining``，``total``/``used`` 都是 ``null``。所以这里只报剩余量，
        不编一个假分母（``percent`` 留 ``None``，界面不会画进度条）。
        """
        try:
            ctx = creds.account_context()
        except Exception as exc:  # noqa: BLE001 - 查额度失败不阻塞整页
            log.warning("qwenpc 额度查询失败: %s", type(exc).__name__)
            return None
        quota = ctx.get("quota")
        if not isinstance(quota, dict):
            return None
        remaining = quota.get("remaining")
        if not isinstance(remaining, (int, float)) or isinstance(remaining, bool):
            return None
        plan = ctx.get("plan") if isinstance(ctx.get("plan"), dict) else {}
        user = ctx.get("user") if isinstance(ctx.get("user"), dict) else {}
        label = str(user.get("name") or user.get("username") or "qwenpc")
        # ⚠ **不要**写 ``"used": None, "total": None``。
        #
        # 前端 ``quotaRemaining()`` 有一道判定：``used``/``total`` 这两个键
        # **存在但不是数字**时直接返回 null —— 于是整条被当成「查不到额度」，
        # 卡片顶部挂「无剩余额度」红标、且画不出进度条（用户 2026-11-11 报障：
        # 「剩 386 却说无剩余额度」）。
        #
        # 正确做法是**干脆不写这两个键**：语义是「上游没有这个概念」，而不是
        # 「有这个字段但值是空」。只留 ``remaining`` 就能被正常识别。
        item: dict[str, Any] = {
            "label": f"{label} · Credits",
            "remaining": round(float(remaining), 2),
            "unit": "credit",
        }
        return {
            "items": [item],
            "level": str(plan.get("name") or "") or None,
        }

    # -- 转发 ---------------------------------------------------------------

    async def forward(
        self,
        body: dict[str, Any],
        protocol: str,
        original: dict[str, Any] | None = None,
    ) -> StreamingResponse | JSONResponse:
        path = _PROTOCOL_PATHS.get(protocol)
        if path is None:
            raise HTTPException(status_code=501, detail={"error": {
                "message": (
                    f"qwenpc 不支持 {protocol} 协议。"
                    "请改用 openai（/v1/chat/completions）或 "
                    "anthropic（/v1/messages）"),
                "type": "unsupported_protocol"}})

        stream = bool(body.get("stream", False))

        # anthropic 必须用 original：routes 层已把 anthropic 转成 chat 形态，
        # 拿转过的 body 去打 /v1/messages 上游会 400（与 yuntoken 同一个坑）。
        if protocol == "anthropic":
            source = original if isinstance(original, dict) and original else body
        else:
            source = body
        upstream_body = {k: v for k, v in source.items() if not k.startswith("_")}
        # model 一律以 body 为准：original 里是客户端原话（可能带 qwenpc/ 前缀
        # 或大小写混写），上游只认小写裸名。
        upstream_body["model"] = resolve_model(str(body.get("model") or ""))
        upstream_body["stream"] = stream

        try:
            token = creds.auth_token()
        except creds.CredentialError as exc:
            raise HTTPException(status_code=401, detail={"error": {
                "message": str(exc), "type": "authentication_error"}}) from exc

        base = creds.api_base()
        url = f"{base.rstrip('/')}{path}"
        client = await self._get_client()
        try:
            request = client.build_request(
                "POST", url, json=upstream_body,
                headers={"Authorization": f"Bearer {token}",
                         "Content-Type": "application/json",
                         "Accept": ("text/event-stream" if stream
                                    else "application/json")})
            # 非流式要**单独**收紧读超时：它走 ``send(stream=True)`` +
            # ``await resp.aread()``，**不经过** ``_passthrough`` 的空闲超时，
            # 此时 read 超时就是「整条响应」的上限。跟着流式一起放大到 1800s
            # 会让非流式上游挂死时白等半小时（正是本 PR 避免的那个问题）。
            if not stream:
                request.extensions["timeout"] = {
                    "connect": _TIMEOUT.connect, "read": _NONSTREAM_READ_TIMEOUT_S,
                    "write": _TIMEOUT.write, "pool": _TIMEOUT.pool,
                }
            # ⚠ 基线必须在**发请求之前**取：请求一发出去上游就开始结算，
            # 之后再读已经是扣费后的值，差值会算成 0（非流式因此恒为 None，
            # 踩过）。注意它要放在 build_request 之前、紧邻 send。
            before = await _quota_before()
            note_send()
            resp = await client.send(request, stream=True)
        except httpx.TimeoutException as exc:
            log.warning("qwenpc upstream timeout: %s", describe_exception(exc))
            raise HTTPException(status_code=504, detail={"error": {
                "message": "qwenpc upstream timeout", "type": "timeout"}}) from exc
        except httpx.HTTPError as exc:
            log.warning("qwenpc upstream error: %s", describe_exception(exc))
            raise HTTPException(status_code=502, detail={"error": {
                "message": "qwenpc upstream error",
                "type": "bad_gateway"}}) from exc

        if resp.status_code >= 400:
            # 错误体先读完再关：aclose() 会丢弃未读 body
            await resp.aread()
            try:
                payload = resp.json()
            except Exception:  # noqa: BLE001
                payload = {"error": {"message": f"HTTP {resp.status_code}"}}
            finally:
                await resp.aclose()
            # token 失效（401）：清缓存，下次请求会重新 mint。
            if resp.status_code == 401:
                log.warning("qwenpc token 被拒，清除缓存以便下次重新 mint")
                creds.clear_cache()
            raise HTTPException(status_code=resp.status_code, detail=payload)

        if stream:
            return StreamingResponse(
                self._passthrough(client, resp, before=before),
                media_type="text/event-stream", headers=_SSE_HEADERS)

        await resp.aread()
        try:
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail={"error": {
                "message": "qwenpc upstream returned non-JSON",
                "type": "bad_gateway"}}) from exc
        finally:
            await resp.aclose()
        # 非流式：响应体已完整，直接查额度差并塞进 usage。
        #
        # 为什么放 usage 而不是顶层：metrics 的非流式路径读 payload["usage"] 再走
        # normalize_usage，顶层字段它看不到（kiro 那边踩过同样的坑）。
        await self._fill_credit(payload, before)
        return JSONResponse(content=payload)

    async def _fill_credit(self, payload: dict[str, Any],
                           before: float | None) -> None:
        """查一次额度、算差值、写进 ``payload["usage"]["credit"]``。

        实测精度（``qwen3.8-max``，113 token）：扣 0.0434。上游**不提供**单次
        计费字段，只能靠前后额度差反推——比按倍率估算准得多。
        """
        if before is None:
            return
        after = await _quota_after(before)
        # 用本次请求的 token 数算「合理消耗」上界：扣费随输入规模线性增长，
        # 固定阈值会把大请求误判成抖动（旧版写死 5.0，4 万 token 的请求被
        # 直接丢掉，日志里只剩 None）。
        _u = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
        _n = (_u.get("prompt_tokens") or 0) + (_u.get("completion_tokens") or 0)
        spent = _spent_credit(before, after, tokens=_n or None)
        if spent is None:
            return
        usage = payload.get("usage")
        if not isinstance(usage, dict):
            usage = {}
            payload["usage"] = usage
        usage["credit"] = round(spent, 6)
        # 标明这是本地推算（余额前后相减），上游没给单次扣费字段。
        # observability 读到它就把这行记成 credit_estimated=True → 面板带 ≈。
        # 不标的话，它会被当成接口实扣、与 kiro/qoder 的真实字段长得一样。
        usage["credit_derived"] = True

    async def _passthrough(self, client: httpx.AsyncClient,
                           resp: httpx.Response, *,
                           before: float | None = None) -> AsyncIterator[bytes]:
        """流式原样透传 + 收尾补一个带 credit 的 usage 帧。

        上游的 SSE 已经在末尾给了 usage（含 cached_tokens），但**没有单次计费**。
        这里在流结束时查一次额度差，再补发一帧 ``choices: []`` 的 usage chunk
        ——``SSEUsageExtractor`` 只认带 ``usage`` 的行，最后一帧会覆盖前面的，
        所以客户端与 metrics 都能读到完整数字。

        为什么必须在**这里**（而不是异步后台任务）：metrics 的
        ``_metrics_stream`` 是在本生成器**结束之后**才写日志的。异步任务查回来时
        日志已经落库，插不回去了——所以查询必须发生在 yield 完最后一帧之前。
        查询本身只有 ~100ms，且只在流末尾发生一次。
        """
        usage_seen = False
        total_tokens: int | None = None
        # 读超时放宽到 1800s 之后，「上游挂着一个字节都不发」必须由空闲超时兜住，
        # 否则死连接会拖满半小时才报错（见 ``_IDLE_TIMEOUT_S`` 的说明）。
        # 用 ``anext`` + ``wait_for`` 而不是给 ``aiter_bytes`` 套超时：后者一旦
        # 超时会连同底层响应一起作废，没法只丢弃这一次等待。
        it = resp.aiter_bytes().__aiter__()
        try:
            while True:
                try:
                    chunk = await asyncio.wait_for(it.__anext__(), timeout=_IDLE_TIMEOUT_S)
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    log.warning("qwenpc upstream idle %.0fs 无新数据，判定死连接",
                                _IDLE_TIMEOUT_S)
                    raise
                if not chunk:
                    continue
                if b'"usage"' in chunk:
                    usage_seen = True
                    m = _USAGE_TOKENS_RE.search(chunk)
                    if m:
                        try:
                            total_tokens = int(m.group(1))
                        except ValueError:
                            pass
                yield chunk
        finally:
            await resp.aclose()
        # 流结束：查额度差，补一帧 usage
        if before is not None and usage_seen:
            after = await _quota_after(before)
            spent = _spent_credit(before, after, tokens=total_tokens)
            if spent is not None:
                yield _credit_chunk(spent)

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=_TIMEOUT)
        return self._client


#: 从流式 chunk 里抠 ``total_tokens``（用于算合理消耗上界）。
#:
#: **必须是 bytes 模式。** ``_passthrough`` 遍历的是 ``resp.aiter_bytes()``，
#: 每个 chunk 都是 ``bytes``；拿 ``str`` 模式去 ``search(bytes)`` 直接抛
#: ``TypeError: cannot use a string pattern on a bytes-like object``。
#:
#: 2026-11-12 的 fdf378f 加这一行时写成了 str 模式，于是 qwenpc **所有模型的
#: 流式请求**只要上游发 usage 帧就 500（实测 glm-5.4 流式 7/7 全挂、非流式
#: 15/15 正常），潜伏 12 天才被用户撞到。之所以没人发现：``_passthrough``
#: 当时一行测试都没有，而「发个请求看 200」的冒烟只验非流式。
#: :func:`tests.test_qwenpc_provider.test_passthrough_handles_bytes_chunks`
#: 直接喂真 bytes 复现这条路径，改成 str 模式当场红。
_USAGE_TOKENS_RE = re.compile(rb'"total_tokens"\s*:\s*(\d+)')


def _credit_chunk(credit: float) -> bytes:
    """补发的 usage 帧（OpenAI 流式规范：usage chunk 的 choices 为空）。

    ``credit_derived`` 同 :meth:`QwenpcProvider._fill_credit`：标记这是余额差
    推算值，面板据此带 ≈。
    """
    payload = {"object": "chat.completion.chunk", "choices": [],
               "usage": {"credit": credit, "credit_derived": True}}
    return ('data: ' + json.dumps(payload, ensure_ascii=False) + '\n\n').encode()
