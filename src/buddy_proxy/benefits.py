"""打卡 / 额度：打卡历史落盘 + 自动打卡后台任务（/ui 管理页消费）。

能力约定见 ``providers.BaseProvider``：provider 以 ``supports_checkin = True``
声明支持打卡，``checkin_status()/checkin_claim()/quota()`` 返回 None 表示
不支持对应能力。所有上游调用都是同步的，经 ``asyncio.to_thread`` 执行。

打卡历史逐行落盘 ``logs/checkin.jsonl``（手动 / 自动都走同一条路），管理页
的「打卡日历」由此渲染，自动打卡任务以此判断当天是否已完成。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import time
from datetime import datetime, timedelta
from typing import Any, Callable

from buddy_proxy.core import settings as settings_mod

log = logging.getLogger(__name__)

#: 同一通道连续打卡失败多少次后升级为 ERROR 日志。
#:
#: 3 次 ≈ 启动首轮 + 两轮重试（RETRY_THROTTLE_S 级），足够排除偶发网络抖动；
#: 又能保证「参数/凭据真的坏了」在**当天内**就被看见，而不是拖三周。
CLAIM_FAIL_ALERT_STREAK = 3

# 自动打卡巡检周期；失败重试间隔
CHECK_INTERVAL_S = 600
RETRY_THROTTLE_S = 1800
#: 打卡失败后的**指数退避**上限（秒）。
#:
#: 为什么需要这个（2026-11-16 的真实教训）：豆包的 ``landing/checkin`` 从
#: 11-04 起恒回 ``710010702``，而自动打卡每 30 分钟重试一次 —— 13 天累计
#: **318 次失败**（平均 24.5 次/天）。这种频率有三个坏处：
#:
#: 1. 一旦上游是按账号/设备做风控，高频失败请求本身就是加重因素，可能让
#:    「临时失效」变成「长期封禁」；
#: 2. ``checkin.jsonl`` 被失败记录刷满，真正有信息量的那几行被埋掉；
#: 3. 面板上每半小时跳一次「打卡失败」，而用户真正需要知道的是「这条通道
#:    从哪天起就一直失败、别再指望它」。
#:
#: 退避从 :data:`RETRY_THROTTLE_S` 起翻倍，到本值封顶（4 小时）。恢复成功
#: 立即清零，所以偶发网络抖动不会被这个机制惩罚太久。
CLAIM_RETRY_BACKOFF_MAX_S = 4 * 3600
#: 连续失败达到这个次数后，自动打卡**当天不再重试**该通道。
#:
#: 318 次里只有 2 次是真成功，剩下全是同一个接口恒错 —— 这种同步失败是
#: 配置/上游层面的问题，几分钟内不会自愈。继续打只会产生噪音和风控风险，
#: 所以直接退到「明天再看」，把上限定在 3 次（启动首轮 + 两次重试），
#: 与 :data:`CLAIM_FAIL_ALERT_STREAK` 对齐。
CLAIM_GIVE_UP_STREAK = 3
# 状态/额度缓存 TTL：管理页 30s 自动刷新，不能每次都打上游
SNAPSHOT_TTL_S = 300
# 额度（quota）专用 TTL，比 SNAPSHOT_TTL_S 长得多。
#
# 为什么额度单独放宽（2026-12-01）：额度查询是**唯一**会按账号逐条打上游的
# 成本项——多账号通道（antigravity / inkstone / codebuddy…）每个账号要发 1~2
# 个请求，且 antigravity 的 ``_quota_one`` 除了 ``fetchAvailableModels`` 还要
# 打一次 ``retrieveUserQuotaSummary``。而额度的语义是「今天还剩多少」：5h/7d
# 窗口按小时级变化，30 秒的刷新频率对它毫无意义，纯粹是拿上游调用量换一个
# 不会变的小数第二位。放宽到 15 分钟后，同一个页面反复开关/切标签页几乎全走
# 缓存，只有手动点「↻」才真打上游（那条路径显式绕过缓存，见 invalidate_quota）。
#
# 不适用于：签到状态（``checkin:`` 键仍用 SNAPSHOT_TTL_S —— 它有自己的「翻转
# 时刻」判定，且每日只有一次真实变化，但用户会盯着它看当天有没有打上）。
#
# **上限是 load_balance.MAX_QUOTA_AGE_S（900s），不要再往上调。** 这两个数
# 现在相等，是巧合而不是设计：预热循环每 600s 一轮，它在「缓存仍新鲜」时复用
# 旧值、不 update() 权重表，所以权重读数的年龄上限 ≈ 额度 TTL。一旦把 TTL
# 调到 900s 以上（比如为了更省调用改成 1800s），权重读数会在每轮之间越过
# MAX_QUOTA_AGE_S，`weight_of` 整片回落成 MIN_WEIGHT——按剩余积分均衡消耗的
# 效果就静默消失了，界面上完全看不出来。要改这里，同时把 MAX_QUOTA_AGE_S
# 一起放大（读数的绝对新鲜度上限随之放宽才自洽）。
QUOTA_TTL_S = 900
# 失败结果缓存 TTL：短得多，让网络抖动几秒恢复后下一轮就能自愈
FAILURE_TTL_S = 30
# 负载均衡的额度预热周期。取 10 分钟：额度是「积分」量纲、按请求消耗，
# 几分钟的偏差只会让权重略有倾斜，不影响均衡效果。
#
# 注意与 QUOTA_TTL_S（15 分钟）的关系：**预热周期现在比额度 TTL 短**，所以每轮
# 预热基本都会撞上「缓存仍新鲜」而直接复用，只有跨过 15 分钟才会真查一次。这是
# 刻意的——首轮预热在启动 60s 后跑，那一刻额度刚被管理页查过（若用户开着页面）
# 或本来就是冷缓存；之后每 10 分钟一次的复用不会白打上游。想更省钱就把这里调到
# > QUOTA_TTL_S，代价是「不开页面时权重最多落后 15 分钟」。
LOAD_BALANCE_WARM_INTERVAL_S = 600
# 启动后首次预热的延迟：等凭据/网络就绪，也避开「刚启动就打开管理页」那一轮。
LOAD_BALANCE_WARM_DELAY_S = 60
# 单次上游查询的硬超时：provider 实现各有各的 HTTP 超时，但「实现漏配/卡在
# 网络风暴」的病态挂起不该把整个管理页拖住（实测 mimo 单键挂过 930s）。
# 超时按失败处理走 FAILURE_TTL_S 短缓存，30s 后下一轮自然重试。
# 单通道查询超时：首屏 fast=1 已改为全异步后台拉取，不再阻塞首屏响应，
# 保留 35s 足够让账号较多的通道（如 codebuddy 10+ 账号）完整查完而不误报超时。
QUERY_TIMEOUT_S = 35.0
# 这里曾有一份 ``SLOW_PROVIDERS``（默认只有 antigravity）供 fast_only 判定。
# #311 把它换成了「任何未命中缓存的通道都异步预热」，常量随即失去消费方，
# 只在文件里留了一版没人读的名单——现在删掉。
#
# 为什么别再把它加回来：#311 的 commit 说清了按名单跳过会漏人——当时
# codebuddy 单查要 12s 却不在名单里，fast=1 照样被它拖住。「有没有缓存」
# 是自适应的判据，名单靠人肉维护且必然滞后于上游变慢。
DEFAULT_CHECKIN_TIME = "09:30"
# 「翻转点已过 → 提前作废快照」只在这个宽限窗口内生效。正常轮换最多让缓存
# 早退这么多；超出说明上游给的 next_ts 已经不可信，退回按 TTL 过期。
FLIP_GRACE_S = 3600
# 到期告警：权益剩下的日子少于此值就上横幅；积分类还要剩得比它多才值得提醒
# （用户 2026-10-03 要求「大于 300 积分再提醒」——每天签到送的 200 分小包
# 一到 7 天内就刷屏，真正值钱的会员包反而被淹）。判定见 :func:`_expiring`。
EXPIRY_WARN_DAYS = 7
EXPIRY_WARN_MIN_CREDITS = 300
# 余量耗尽的条目（credit/points）一律不报到期：过期也带不走任何额度，报
# 「剩 0 · 2 天后到期」纯属噪音（2026-11-06 用户反馈 CodeBuddy 三个剩 0 的包
# 因为快到期被顶成临期告警：「太傻瓜了」）。
#
# 阈值不是 0 而是 **0.05**（判 ``remaining < 0.05`` 为空）：界面 ``fmtNum`` 是
# ``Math.round(x * 10) / 10``，不足 0.05 一律显示成「剩 0」。只认 ``<= 0`` 的话，
# ``remaining = 0.001`` 这类尾差（CodeBuddy 的 ``remain = round(total - used, 2)``
# 会给出）后端判定非空照报，用户看到的却仍是「剩 0」，等于没修。判空口径必须
# 对齐展示精度——凡是在界面上读作「剩 0」的，就不该出现在告警里。负数（超支）
# 落在阈值之下，同属带不走东西。
EXPIRY_EMPTY_REMAINING = 0.05
# 余额告急：通道积分类总额度剩得比它少（或剩余占比比它低）就上横幅（用户
# 2026-10-03 要求「不足 300 credits（或不足 8%）」）。与到期告警互补——
# 权益还早但量快烧干的通道，只等到期告警就要在烧干那天才被发现。判定见
# :func:`_quota_low`。
QUOTA_LOW_MIN_CREDITS = 300
QUOTA_LOW_MIN_PERCENT = 8
# 资源包「紧急到期」窗口：进入这个窗口的条目不再受「积分类余量 > 300」的
# 过滤（2026-11-04 用户要求「某个通道里的某个账号中的某个资源包，离到期
# 剩下 4 天也要告警」）。签到送的 200 分小包平时被 300 门槛挡掉是对的，
# 但还剩 4 天就作废时，它值不值得提醒已经不该再由余量决定——过期就彻底
# 没了。外层的 7 天窗口仍由 :data:`EXPIRY_WARN_DAYS` 控制。
EXPIRY_URGENT_DAYS = 4


def _state_flipped(data: Any, now: float) -> bool:
    """缓存里的快照是否「描述的状态已经翻篇」。

    ``checkin_status`` 会给 ``next_ts``——按 ``providers/base.py`` 的契约，它
    正是这个状态**翻转**的时刻（已签到 = 下一轮开始，未签到 = 本轮截止）。
    一旦它成为过去，这份快照描述的就不再是现状：界面刚把倒计时数到「即将
    刷新」，紧接着那次轮询却仍拿到翻篇前的旧状态，于是显示「已签到」+ 按钮
    禁用，要等满 TTL（5 分钟）才自愈。而 qoder 的窗口错过即失效，这 5 分钟
    足够错过一整轮——倒计时承诺的「即将刷新」也就成了空话。

    所以把 ``next_ts`` 本身当作这份缓存的到期时刻：它比任何固定 TTL 都准，
    且天然只在轮换点触发一次重查，不会带来额外轮询。

    ``next_ts`` 缺失或不是数字（额度结果、失败结构、上游给了怪值）时一律
    判否——拿不准就照旧走 TTL，别因为一个坏字段把缓存整个废掉。

    **额度结果看 ``reset_ts``**（2026-12-02 补）：额度条目没有 ``next_ts``，
    但它们带 ``reset_ts``——按 ``providers/base.py`` 的契约是「周期性回满」的
    时刻（5 小时 / 7 天窗口）。到点之后上游的剩余量必然变了（回满），再拿旧
    快照渲染就是在说谎。原来额度 TTL 只有 5 分钟，这个窗口很窄；本 PR 把额度
    TTL 放宽到 15 分钟之后，若不在这里认 ``reset_ts``，「5 小时窗口刚回满」
    的最坏情况会让界面多显示 10 分钟的「已用光」——正是长 TTL 会放大的那类
    陈旧问题，所以一并处理。

    判据与 ``next_ts`` 同构：取 items 里**任意一条**的 ``reset_ts`` 已过
    （且在宽限窗口内）就算翻篇——一个通道的多个窗口通常同一批刷新，只要有一
    个过了点，整份快照就不再可信。

    只认「刚过点」的 ``next_ts``：正常路径下越过翻转点后重查一次，上游就会
    给下一个（未来的）时刻，缓存自然恢复。若重查回来的**仍是**很久以前的值
    （活动已停但上游没更新字段之类），那说明这个字段已经不可信，再拿它当
    到期条件就会让缓存永久失效、每次轮询都打上游。故超过 ``FLIP_GRACE_S``
    就退回 TTL——反正 TTL 到了还会再查一次，不会漏掉恢复。
    """
    if not isinstance(data, dict):
        return False
    nxt = data.get("next_ts")
    if isinstance(nxt, bool) or not isinstance(nxt, (int, float)):
        nxt = None
    if nxt is not None and nxt <= now and now - nxt <= FLIP_GRACE_S:
        return True
    items = data.get("items")
    if not isinstance(items, list):
        return False
    for item in items:
        if not isinstance(item, dict):
            continue
        reset = item.get("reset_ts")
        if isinstance(reset, bool) or not isinstance(reset, (int, float)):
            continue
        if reset <= now and now - reset <= FLIP_GRACE_S:
            return True
    return False


def _as_num(v: Any) -> float | None:
    """宽松取数：数字照收，数字字符串也收（上游偶发给 ``"500"``）。

    布尔**不收**——``True`` 是 1、``False`` 是 0，混进额度判断会变成
    「剩 1 分」这种假数据。前端 ``quotaHeadSum`` 有两道一模一样的剔除，
    来由相同（见那里的注释）。
    """
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        try:
            return float(s)
        except ValueError:
            return None
    return None


#: 多账号通道把账号编进 label 前缀：``CodeBuddy #2 · 资源包`` /
#: ``Trae #1 · 会员 Pro 连续包月``。横幅要按「通道 → 账号 → 资源包」两级
#: 展开，所以把这一段拆成结构化字段，别让前端各写一套正则。
_ACCOUNT_LABEL_RE = re.compile(r"^(?P<prefix>.*?)\s*(?P<account>#\d+)\s*·\s*(?P<label>.+)$")


def _split_account_label(label: Any) -> tuple[str, str]:
    """``label`` → ``(account, item_label)``；没有账号前缀时 account 为空串。

    只认行首的 ``#N ·``（账号前缀），不碰名称中间的 ``#``。返回的
    ``item_label`` 已去掉通道名与账号前缀（``CodeBuddy #2 · 资源包`` →
    ``资源包``），方便前端在「账号 #2」旁边只显示包名。
    """
    text = str(label or "").strip()
    if not text:
        return "", str(label or "")
    m = _ACCOUNT_LABEL_RE.match(text)
    if not m:
        return "", str(label or "")
    return m.group("account"), m.group("label").strip()


#: 前端 ``_expiryAmountOf`` 只认这两种量纲（它们才有「能白带走多少额度」的
#: 概念）。后端判断「是不是空壳」用同一份口径，两边别各写一套慢慢走偏。
_EXPIRY_AMOUNT_UNITS = ("credit", "points")


def _remaining_state(item: dict[str, Any]) -> str:
    """条目余量三态：``"empty"`` / ``"some"`` / ``"unknown"``。

    「空不空」只有按量计费的条目才判得出来：credit（积分）和 points（DuMate
    这类积分制）都有「还剩多少」的语义，0 就是真的一分不剩；负数是超支，同样
    带不走东西。其余量纲（day/count/permille）的 ``remaining`` 是「还剩几天」
    这类尺度，0 不代表空壳（千分制剩 0 反而是余额告急那边的事），按
    ``"unknown"`` 放行，维持原来的只看天数的行为。

    余量字段缺失、取不出数、或取到 ``nan`` 都归 ``"unknown"``——「不知道」不
    等于「是 0」。``nan`` 要单独拦：拿它跟阈值比大小恒为假，不拦会滑进
    ``"some"`` 被当成「确定还有额度」报出去。
    """
    if item.get("unit") not in _EXPIRY_AMOUNT_UNITS:
        return "unknown"
    remaining = _as_num(item.get("remaining"))
    if remaining is None or remaining != remaining:  # x != x 即 nan
        return "unknown"
    return "empty" if remaining < EXPIRY_EMPTY_REMAINING else "some"


def _expiring(provider_entries: list[dict[str, Any]], now: float | None = None) -> list[dict[str, Any]]:
    """挑出「快到期」的权益条目，供管理页顶部横幅展示（2026-10-03）。

    到期告警是**权益**的到期（``expire_ts``：套餐、加油包、签到积分、资源包
    这些领了就有保质期的东西），不是周期重置（``reset_ts``：5 小时窗口、
    weekly 池这类到点回满的）。两种时刻在前端是两个字段、两套文案，这里只认
    前者——把重充当到期会天天误报「你的额度快没了」（其实只是快刷新了）。

    两条过滤，缺一不可：

    1. **天数**：``days_left < EXPIRY_WARN_DAYS``（含已过期——最该提醒的正是
       这个）。
    2. **量**：``unit == "credit"`` 的条目还要 ``remaining >
       EXPIRY_WARN_MIN_CREDITS``。用户 2026-10-03 要求「大于 300 积分再提醒」：
       否则每天签到的 200 分小包一到 7 天内就刷一排横幅，真正值钱的（会员包、
       4000 分加油包）反而被淹没。非积分类（天数 / 次数 / 千分制）量纲不同、
       无法与 300 比较，只看天数——它们的 ``remaining`` 是「还剩几天」这类量，
       本来就该按天预警。

    **4 天内例外**（2026-11-04 用户要求）：``days_left <= EXPIRY_URGENT_DAYS``
    的条目跳过第 2 条量过滤，哪怕只象征性剩一点也报。用户明确说「某个通道
    里的某个账号中的某个资源包，离到期剩下 4 天也要告警出来」——这时它值不
    值得提醒已经不该由余量决定：4 天后这份额度就彻底作废了。``urgent`` 字段
    随条目下发，前端据此打「4 天内」标签。

    **但余量为 0 的不算**（2026-11-06 用户反馈）：已经烧干的包过期也带不走
    任何东西，报「剩 0 · 2 天后到期」是纯噪音，还占掉真正该看的那一行（用户
    原话：「剩余 0 的资源包，没必要因为日期快结束就告警吧，太傻瓜了吧」）。
    所以 4 天例外只豁免「量小」，不豁免「量空」——``_remaining_state`` 判定
    为 ``"empty"`` 的，无论哪天到期都不报。拿不到 ``remaining`` 的积分类条目
    平时跳过（无法判断是不是空壳），但受 4 天例外保护：那是「不知道剩多少」，
    不是「确定是 0」，漏报的代价更大，前端只是不显示余量。

    ``unit`` 缺失或为 ``None`` 时**不做量过滤**（宽松放行）：宁可多提醒一个，
    也别因为新通道忘了填 ``unit`` 而漏掉真到期。这是有意的取舍。

    每条还带 ``account`` / ``item_label``：多账号通道的 label 形如
    ``CodeBuddy #2 · 资源包``，拆开后前端才能把「通道 → 账号 → 资源包」
    两级列表渲染出来（``label`` 保留原文，兼容已有调用方）。

    纯函数（``now`` 可注入），便于测试；不触网、不改状态。
    """
    now = time.time() if now is None else now
    out: list[dict[str, Any]] = []
    for entry in provider_entries:
        if not isinstance(entry, dict):
            continue
        quota = entry.get("quota") or {}
        if not isinstance(quota, dict) or not quota.get("supported"):
            continue
        for it in quota.get("items") or []:
            if not isinstance(it, dict):
                continue
            expire_ts = _as_num(it.get("expire_ts"))
            if expire_ts is None or expire_ts <= 0:
                continue
            days_left = (expire_ts - now) / 86400.0
            if days_left >= EXPIRY_WARN_DAYS:
                continue
            # 已过期的也算「4 天内」（跳过 300 门槛），但它已经有「已过期」
            # 文案，不再挂「4 天内」标签，免得多余且读着别扭。
            within_urgent = days_left <= EXPIRY_URGENT_DAYS
            urgent = 0 <= days_left <= EXPIRY_URGENT_DAYS
            state = _remaining_state(it)
            # 剩 0 的包不管还剩几天都不报：过期也带不走任何额度，只会把真正
            # 要用的告警挤下去（2026-11-06 用户反馈）。
            if state == "empty":
                continue
            if it.get("unit") == "credit":
                raw_remaining = it.get("remaining")
                remaining = _as_num(raw_remaining)
                if remaining is None:
                    # 字段**缺失**（None）才算「拿不到余量」：平时不报（判不出
                    # 值不值得提醒），但 4 天内到期时照报——这时值不值得提醒
                    # 已经不由余量决定，漏报的代价更大；前端只是不显示余量。
                    # 显式给了但取不出数的（布尔/乱码）仍一律跳过，别把 `True`
                    # 当成「剩 1 分」报出去。
                    if not within_urgent or raw_remaining is not None:
                        continue
                elif not within_urgent and remaining <= EXPIRY_WARN_MIN_CREDITS:
                    continue
            raw_label = it.get("label")
            account, item_label = _split_account_label(raw_label)
            out.append({
                "provider": entry.get("id"),
                "provider_name": entry.get("name") or entry.get("id"),
                "label": raw_label,
                # 「通道 → 账号 → 资源包」两级展开用的结构化字段；没有账号
                # 前缀的通道 account 为空串，item_label 与 label 相同。
                "account": account,
                "item_label": item_label,
                "expire_ts": int(expire_ts),
                "days_left": round(days_left, 1),
                "remaining": it.get("remaining"),
                "unit": it.get("unit"),
                # 4 天内：前端给红色/「4 天内」标签，与普通临期区分开
                "urgent": urgent,
            })
    out.sort(key=lambda e: e["expire_ts"])
    return out


def _quota_low(provider_entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """挑出「余额告急」的通道，供管理页顶部横幅展示（2026-10-03）。

    与 :func:`_expiring` 互补：那边管「权益什么时候到期」，这边管「还剩多少」
    ——用户要求「某个 provider 剩余不足 300 credits（或不足 8%）就上横幅」。

    **两套阈值按量纲分流**（用户同日澄清：8% 是说给不按 Credits 计费的渠道
    的——它们没有「credits」概念，只能按占比；Credits 渠道只看绝对值）：

    1. **credit 通道只看绝对值**：合计剩余 ``< QUOTA_LOW_MIN_CREDITS`` 才报。
       大包剩 950 绝对值还多，占比再低也不该报——早先把「或 8%」对 credit
       通道同时生效，CodeBuddy 剩 950/13200（7.2%）被报了警，用户指正。
    2. **非 credit 通道只看占比**：day（剩几天）/ count（次数）/ permille
       （千分制）跟 300 比大小毫无意义，改用剩余占比 ``<
       QUOTA_LOW_MIN_PERCENT``。

    加总口径与面板标题行（``quotaHeadSum``）一致——用户在面板上看到的
    「剩 X / Y」就是这里判定的输入：``sum_items`` 置真的通道把各条相加
    （Qoder 的并存额度），没置的只取第一条有数的——Trae 的明细包是「总额度」
    的拆解，相加会把同一份额度算两遍。恰好卡线（=300 / =8%）不算「不足」。

    ``remaining``/``total`` 拿不到数的条目跳过；通道内一条有数的都没有就不报
    ——无法判断的余额不告警。纯函数，不触网、不改状态。
    """
    out: list[dict[str, Any]] = []
    for entry in provider_entries:
        if not isinstance(entry, dict):
            continue
        quota = entry.get("quota") or {}
        if not isinstance(quota, dict) or not quota.get("supported"):
            continue
        rows: list[tuple[float, float, Any, Any]] = []
        for it in quota.get("items") or []:
            if not isinstance(it, dict):
                continue
            remaining = _as_num(it.get("remaining"))
            total = _as_num(it.get("total"))
            if remaining is None or total is None:
                continue  # 口径与 quotaHeadSum 的 usable 一致：两个数都得有
            rows.append((remaining, total, it.get("unit"), it.get("label")))
        if not rows:
            continue
        if quota.get("sum_items"):
            rem_sum = sum(r for r, _, _, _ in rows)
            tot_sum = sum(t for _, t, _, _ in rows)
            unit, label = rows[0][2], None   # 多条相加后 label 不再对应单一条目
        else:
            # 未声明可合计：第一条就是语义上的「总额度」，后面的不掺和
            rem_sum, tot_sum, unit, label = rows[0]
            # label 形如「Trae #1 · 总额度」，横幅上 provider_name 已经摆了
            # 「Trae」，再原样拼就是「Trae · 余额告急 · Trae #1 · …」两遍——
            # 剥掉通道名前缀，只留「#1 · 总额度」（多账号归属正是横幅要补的
            # 信息，用户 2026-10-06 反馈看不出告的是哪个号）。
            name = str(entry.get("name") or entry.get("id") or "")
            if label and name and label.startswith(name):
                label = label[len(name):].lstrip(" ·")
        percent_left = round(rem_sum / tot_sum * 100, 1) if tot_sum > 0 else None
        if unit == "credit":
            if rem_sum >= QUOTA_LOW_MIN_CREDITS:
                continue
        else:
            if percent_left is None or percent_left >= QUOTA_LOW_MIN_PERCENT:
                continue
        out.append({
            "provider": entry.get("id"),
            "provider_name": entry.get("name") or entry.get("id"),
            "label": label,
            "unit": unit,
            "remaining": round(rem_sum, 1),
            "percent_left": percent_left,
        })
    # 剩得最少的排最前；拿不到占比的（total 全缺）排最后
    out.sort(key=lambda e: (e["percent_left"] is None,
                            e["percent_left"] or 0.0,
                            e["remaining"]))
    return out


def _is_failure(data: Any) -> bool:
    """判断 provider 返回/兜错的结果是否算「查询失败」，决定用不用短 TTL。

    认三种形态：兜错字典（含 ``error``）、provider 直接在结果上标了失败
    （``query_failed``/``unreachable``）、以及 items 里**混进了**失败说明条
    （``trae.pat.quota._failure_notice`` 会把说明条插在首位，后面跟着各账号
    缓存数据——这种「部分失败」同样要短缓存，好让网络恢复后尽快自愈）。
    """
    if not isinstance(data, dict):
        return False
    if data.get("error") or data.get("query_failed") or data.get("unreachable"):
        return True
    items = data.get("items")
    if isinstance(items, list):
        return any(isinstance(i, dict) and i.get("query_failed") for i in items)
    return False


def _ttl_for(key: str) -> float:
    """成功结果的缓存 TTL：额度用长 TTL，其余（签到等）用 ``SNAPSHOT_TTL_S``。

    额度键形如 ``quota:<pid>`` 或 ``quota:<pid>:<epoch>``（带缓存代的通道），
    签到键是 ``checkin:<pid>``。按前缀判而不是给 ``_cache`` 存元信息：缓存条目
    的形状 ``(ts, data)`` 被测试和多处代码直接读写，加字段的改动面远大于收益。

    额度能单独放宽的理由见 :data:`QUOTA_TTL_S`；关键前提是**手动刷新不走这里**
    ——管理页的「↻」会先 ``invalidate_quota`` 删键再查，删掉之后 ``_cached``
    走的是「冷缓存同步查」分支，直接真打上游。所以 TTL 放宽只影响自动刷新，
    不影响用户显式要新数据的那次点击。
    """
    return QUOTA_TTL_S if key.startswith("quota:") else SNAPSHOT_TTL_S


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def claimable_now(status: Any) -> bool:
    """上游此刻是否**有可领的签到**。

    用来盖过「今天已打过」的本地记录：历史按**日历日**去重，而轮换单位不一定
    是日历日。qoder 的活动窗口实测是「10:00 → 次日 09:59」，于是窗口内凌晨的
    巡检会把上一轮的 ``checked_in`` 补记成今天已打，等 10:00 新活动开出、上游
    报 ``claimable`` 时，光看本地记录就会整天跳过领取，界面也显示「已签到」+
    按钮禁用。（实测 ``logs/checkin.jsonl`` 里 qoder 至今两条记录的 message
    都是「今日已领取」，即都由「上游已签到 → 补记」写入、**代理自己没领过**，
    所以是「会漏」而非「已漏」——但界面确实已经在说「已签到」。）

    ``checked_in`` 与 ``claimable`` 同时为真时**以 checked_in 为准**：三家真实
    provider 都保证互斥（qoder 的 ``checked_in`` 就是 ``claimed and not
    claimable``），同时为真只能是上游自相矛盾或桩数据写错，此时宁可按「已打」
    处理——重复 claim 虽幂等，但每轮都会多打一次上游。

    仅有代理触发记录、无上游可领状态的通道以本地日历日历史为准。
    """
    if not isinstance(status, dict):
        return False
    if status.get("error") or status.get("record_only"):
        return False  # 查询失败或无上游实况：不要据此推翻本地记录
    return bool(status.get("claimable")) and not status.get("checked_in")


async def _call(fn: Callable, *args):
    """调用 provider 的打卡/额度方法，同步异步都支持。

    provider 多为同步实现（urllib/httpx 同步），经 ``asyncio.to_thread`` 跑，
    避免阻塞事件循环；但 Qoder 这类通道只有异步 HTTP 客户端，``to_thread``
    拿到的是**协程对象**而不是结果（既不 await 就丢弃，返回值也不对），
    故按函数类型分派。
    """
    if inspect.iscoroutinefunction(fn):
        return await fn(*args)
    return await asyncio.to_thread(fn, *args)


def read_checkin_settings() -> dict[str, Any]:
    saved = settings_mod.load_settings()
    raw_time = str(saved.get("checkin_time") or DEFAULT_CHECKIN_TIME)
    return {
        "auto_checkin": bool(saved.get("auto_checkin", True)),
        "checkin_time": raw_time if re.fullmatch(r"\d{1,2}:\d{2}", raw_time) else DEFAULT_CHECKIN_TIME,
    }


class CheckinHistory:
    """append-only 打卡历史（JSONL）。"""

    def __init__(self, path):
        self.path = path

    def append(self, provider: str, ok: bool, message: str = "",
               credits: Any = None, date: str | None = None) -> None:
        rec = {
            "ts": round(time.time(), 3),
            "date": date or _today(),
            "provider": provider,
            "ok": bool(ok),
            "message": (message or "")[:200],
            "credits": credits,
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass  # 历史落盘失败不影响打卡本身

    def entries(self) -> list[dict[str, Any]]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except Exception:
            return []
        out = []
        for line in lines:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
        return out

    def ok_dates_by_provider(self) -> dict[str, set[str]]:
        """provider -> 打卡成功的日期集合（含上游返回"已签到"的记录）。"""
        dates: dict[str, set[str]] = {}
        for rec in self.entries():
            if rec.get("ok"):
                dates.setdefault(rec.get("provider", ""), set()).add(rec.get("date", ""))
        return dates

    def calendar(self, days: int = 35) -> list[dict[str, Any]]:
        """最近 N 天的打卡日历，旧日期在前。

        每天一项：``{"date", "providers": [id...], "credits": {id: 积分}}``，
        credits 是当天实际领取的签到积分（上游签到历史合并进来的日子没有
        本地领取记录，只有 provider 名）。
        """
        by_date: dict[str, dict[str, Any]] = {}
        for rec in self.entries():
            if not (rec.get("ok") and rec.get("date")):
                continue
            info = by_date.setdefault(rec["date"], {"providers": [], "credits": {}})
            pid = rec.get("provider", "")
            if pid not in info["providers"]:
                info["providers"].append(pid)
            # 同日同通道有多条记录（自动轮询的 replay 每次都会落一行）：保留
            # 最大非零值——replay 拿不到金额（None/0），后到的 0 不能把当天
            # 真实领到的数糊成 +0。
            credit = rec.get("credits")
            if credit:
                prev = info["credits"].get(pid)
                info["credits"][pid] = max(prev or 0, credit)
        today = datetime.now().date()
        out = []
        for offset in range(days - 1, -1, -1):
            date = (today - timedelta(days=offset)).isoformat()
            info = by_date.get(date, {"providers": [], "credits": {}})
            out.append({
                "date": date,
                "providers": sorted(info["providers"]),
                "credits": info["credits"],
            })
        return out


def _signed_credit_sum(checkin: dict[str, Any]) -> float | None:
    """已签账号的确定签到积分；拿不到确定值时返回 None，不编造 0。

    多账号按已签账号逐项求和，查询失败/未签/无活动不参与。单账号沿用
    已签状态的 daily_credit；没有账号明细时 done_today 也可确认已签。
    """
    if checkin.get("error") or checkin.get("query_failed"):
        return None
    accounts = checkin.get("accounts")
    if isinstance(accounts, list) and accounts:
        total = 0.0
        found = False
        for acct in accounts:
            if not isinstance(acct, dict):
                continue
            if not acct.get("checked_in") or acct.get("claimable") or acct.get("error"):
                continue
            credit = _as_num(acct.get("daily_credit"))
            if credit is not None and credit > 0:
                total += credit
                found = True
        return total if found else None
    confirmed = checkin.get("checked_in") or (
        checkin.get("done_today") and not checkin.get("claimable"))
    if not confirmed:
        return None
    credit = _as_num(checkin.get("daily_credit"))
    return credit if credit is not None and credit > 0 else None


def _feed_load_balance(provider_id: str, provider: Any, quota: Any) -> None:
    """把一轮额度结果喂给负载均衡的权重表（「账号 id → 剩余」）。

    放在 benefits 这一层而不是各 provider 的 ``quota()`` 里，是刻意的：
    额度条目已经由各通道统一成同一形状（label 带 ``#N`` 分组 + ``remaining``），
    在这里归并一次就能覆盖**所有**多账号通道，不必在 antigravity/kimi/qoder/
    trae/codex/kiro 各写一遍（写六遍就一定会有一两处忘掉，然后那个通道的
    权重永远是空的、静默退化成均匀轮转）。

    序号 → 账号 id 的映射**向 provider 要**（``_quota_account_ids``）：额度
    标签里的 ``#N`` 与账号快照的 ``index`` 同源，但各通道的账号列表函数签名
    不一致（有的带 region、有的不带），在这层自己拼会拼错——拼错就会把权重
    记到**别的账号**头上，轮转偏向错误方向，比没有权重更糟。

    失败一律吞掉：额度展示是主功能，权重只是它的副产品。
    """
    try:
        from buddy_proxy.core import load_balance as lb_mod

        totals = lb_mod.remaining_by_account((quota or {}).get("items"))
        if not totals:
            return
        by_index = getattr(provider, "_quota_account_ids", None)
        if not callable(by_index):
            return
        mapping = by_index()
        if not mapping:
            return
        mapped: dict[str, Any] = {}
        for key, remaining in totals.items():
            acct_id = mapping.get(key)
            if acct_id:
                mapped[acct_id] = remaining
        if mapped:
            lb_mod.weights_from_items(provider_id, mapped)
    except Exception:  # noqa: BLE001 - 权重是副产品，绝不能影响额度展示
        pass


class BenefitsManager:
    """打卡状态聚合 + 自动打卡后台循环。挂在 ``ProxyState.benefits`` 上。"""

    def __init__(self, history_path, state: Any):
        self.history = CheckinHistory(history_path)
        self._state = state
        self._task: asyncio.Task | None = None
        #: 负载均衡的额度预热循环（只有开着开关时才真的查上游）。
        self._lb_task: asyncio.Task | None = None
        self._last_attempt: dict[str, float] = {}
        #: 各通道的**连续**打卡失败次数（成功即清零）。用于 :meth:
        #: 判断是否该升级告警——避免像 2026-11 那样静默失败三周没人发现。
        self._claim_fail_streak: dict[str, int] = {}
        #: 各通道下一次允许尝试的时刻（单调递增的 ``time.time()``）。
        #: 失败按 :data:`CLAIM_RETRY_BACKOFF_MAX_S` 指数退避，避免对一个恒错的
        #: 接口每 30 分钟重复打 13 天（318 次）——见那两个常量的注释。
        self._claim_next_try: dict[str, float] = {}
        self._startup_seen: set[str] = set()
        self._cache: dict[str, tuple[float, Any]] = {}
        # 后台刷新在飞任务（stale-while-revalidate 用）：同键去重
        self._refreshing: dict[str, asyncio.Task] = {}

    # ------------------------------------------------------------------
    # provider 能力
    # ------------------------------------------------------------------

    def _providers(self) -> dict[str, Any]:
        """默认 codebuddy 通道 + 已启用 provider（UI 面板按此顺序渲染，
        codebuddy 恒排首位，其余按注册序）。"""
        try:
            from buddy_proxy.codebuddy_provider import _default_codebuddy
            providers = {"codebuddy": _default_codebuddy}
        except Exception:
            providers = {}
        providers.update(getattr(self._state, "providers", {}) or {})
        return providers

    def provider_ids(self) -> set[str]:
        """返回当前已注册通道 id，供管理接口校验定向操作的目标。"""
        return set(self._providers())

    def checkin_providers(self) -> dict[str, Any]:
        return {
            pid: p for pid, p in self._providers().items()
            if getattr(p, "supports_checkin", False)
        }

    # ------------------------------------------------------------------
    # 快照（GET /ui/api/benefits）
    # ------------------------------------------------------------------

    async def snapshot(self, disabled_providers: set[str] | None = None,
                       *, fast_only: bool = False) -> dict[str, Any]:
        checkin_cfg = read_checkin_settings()
        done = self.history.ok_dates_by_provider()
        today = _today()
        disabled = disabled_providers or set()

        # 通道间并发查：串行时整页耗时 = 各通道之和（实测 15-27s，qoder 一家
        # 的 8s deadline 就占去小半），而各通道互相独立、缓存键也各自独立，
        # gather 并发后整页 = 最慢一家（gather 保序，UI 顺序不变）。同通道的
        # checkin/quota 仍串行——同一家上游，别并发打。
        provider_entries = list(await asyncio.gather(
            *(self._provider_entry(pid, p, disabled, done, today, fast_only=fast_only)
              for pid, p in self._providers().items())
        ))
        # credits 保留「本机实际领取记录」。今天另外按上游已签状态补一份
        # status_credits：别的机器/客户端签到时本机没有 claim 金额，不该把
        # 已签账号的确定积分显示成「—」。只有状态可确认的账号参与求和。
        day_map: dict[str, dict[str, Any]] = {}
        day_order: list[str] = []
        for d in self.history.calendar(35):
            day_map[d["date"]] = {
                "providers": set(d["providers"]),
                "credits": dict(d.get("credits") or {}),
                "status_credits": {},
            }
            day_order.append(d["date"])
        for entry in provider_entries:
            pid = entry["id"]
            for ds in entry["checkin"].get("checkin_dates") or []:
                if ds in day_map and pid not in day_map[ds]["providers"]:
                    day_map[ds]["providers"].add(pid)
        for entry in provider_entries:
            pid = entry["id"]
            c = entry.get("checkin") or {}
            signed = _signed_credit_sum(c)
            if signed is not None:
                day_map[today]["status_credits"][pid] = signed
        calendar_out = [
            {"date": d,
             "providers": sorted(day_map[d]["providers"]),
             "credits": day_map[d]["credits"],
             "status_credits": day_map[d]["status_credits"]}
            for d in day_order
        ]

        return {
            "providers": provider_entries,
            "calendar": calendar_out,
            "auto_checkin": checkin_cfg["auto_checkin"],
            "checkin_time": checkin_cfg["checkin_time"],
            "checkin_enabled_providers": sorted(
                pid for pid in self.checkin_providers() if pid not in disabled),
            # 到期告警明细（见 _expiring）。放后端算而不是前端：阈值与「积分类
            # 才做量过滤」的规则集中一处，pytest 直接覆盖；前端只渲染不判规则，
            # 免得两边各写一份慢慢走偏。空列表＝无告警，前端据此隐藏横幅。
            #
            # 窗口天数一起下发：横幅汇总文案要写「将在 N 天内到期」，前端若
            # 自己存一份常量，改后端忘改前端就会出现「写着 7 天、实际 3 天」
            # 的文案（比不写更让人困惑）。下发之后只有一处定义。
            "expiry_warn_days": EXPIRY_WARN_DAYS,
            # 「4 天内」的紧急窗口也由后端下发：前端标签文案要写「4 天内」，
            # 前端自己存一份常量就会和后端阈值慢慢走偏（与 warn_days 同理）。
            "expiry_urgent_days": EXPIRY_URGENT_DAYS,
            # 告警过滤掉停用通道：整通道都不用了，它的权益到期/余额告急再上
            # 横幅就是骚扰（数据仍带在 providers 条目上，前端隐藏展示）
            "expiring": _expiring([e for e in provider_entries if not e["disabled"]]),
            # 余额告急明细（见 _quota_low）。与 expiring 同一套思路：规则集中
            # 后端、pytest 直接覆盖，前端只渲染不判规则。
            "low_quota": _quota_low([e for e in provider_entries if not e["disabled"]]),
        }

    async def _provider_entry(self, pid: str, p: Any, disabled: set[str],
                              done: dict[str, set[str]], today: str,
                              *, fast_only: bool = False) -> dict[str, Any]:
        """单通道的快照条目（snapshot 的并发单元）。"""
        supports_checkin = bool(getattr(p, "supports_checkin", False))
        entry: dict[str, Any] = {
            "id": pid,
            "name": getattr(p, "name", pid),
            # 整通道停用标记：前端据此隐藏卡片，这里不查询上游，保留账号配置。
            "disabled": pid in disabled,
            "checkin": {"supported": supports_checkin},
            "quota": {"supported": False},
        }
        # 设置页关闭的通道不做任何额度/签到上游查询，不只是把卡片藏起来。
        if pid in disabled:
            entry["checkin"]["inactive"] = True
            return entry
        if supports_checkin:
            ckey = f"checkin:{pid}"
            # 「冷缓存」要连「过期的失败缓存」一起算，理由见 _stale_failure。
            if fast_only and self._stale_failure(ckey):
                self._kick_refresh(ckey, p.checkin_status)
                entry["loading"] = True
            else:
                status = await self._cached(ckey, p.checkin_status, fast_only=fast_only)
                done_today = not claimable_now(status) and (
                    today in done.get(pid, set())
                    or bool(status and status.get("checked_in"))
                )
                # 状态里**不能被顶层覆盖**的键：
                # - ``supported``：上面的 ``{"supported": supports_checkin}`` 是前端
                #   ``p.checkin.supported`` 唯一的判据，被 provider 状态盖掉就整行
                #   打卡卡不渲染（qoder 状态里恰好也有个 supported）；
                # - ``checkin_dates``：这是**日历合并用的中间字段**（BenefitsManager
                #   自己消费后写进 calendar），provider 给的完整签到日期列表可达几十
                #   个日期，每个通道都塞进响应白占带宽；``sign_in_days`` 才是下发给
                #   界面的那份（多账号面板的签到列要用到，比如打卡日历里点某一天）。
                entry["checkin"].update({
                    "done_today": done_today,
                    **{k: v for k, v in (status or {}).items()
                       if k not in ("supported", "checkin_dates")},
                })
                # 声明支持打卡却查不出状态（返回裸 None / 非 dict）：必须标成
                # 「查询失败」而不是让它退化成「未签到」。缺了这个标记，前端只在
                # ``c.error``/``query_failed`` 下才显示「状态未知」，否则会画成
                # 「未签到」+ 可点的「立即打卡」——看起来像今天还没打，实际是
                # 拿不到状态（dumate 在无本机登录态时就是这条路径）。
                if not isinstance(status, dict):
                    entry["checkin"]["query_failed"] = True
                    entry["checkin"].setdefault(
                        "message", "签到状态查询失败（未登录/网络异常）")
        # 缓存键可带 provider 的「缓存代」：账号列表会变的通道（antigravity）
        # 声明 quota_epoch()，账号一变键就变，旧快照不再顶满 TTL
        qkey = self._quota_key(pid, p)
        # 同上：过期的失败缓存也算冷缓存，否则 fast=1 会被同步重查拖到超时。
        if fast_only and self._stale_failure(qkey):
            self._kick_refresh(qkey, p.quota)
            entry["loading"] = True
            return entry
        quota = await self._cached(qkey, p.quota, fast_only=fast_only)
        if quota is not None:
            entry["quota"] = {"supported": True, **quota}
            _feed_load_balance(pid, p, quota)
        return entry

    async def provider_entry(self, provider_id: str,
                             disabled_providers: set[str] | None = None) -> dict[str, Any] | None:
        """单通道快照条目（供前端对 loading 通道拆分子请求按需拉取）。"""
        p = self._providers().get(provider_id)
        if p is None:
            return None
        qkey = self._quota_key(provider_id, p)
        # checkin 与 quota 两条后台刷新都要等：fast=1 把两者都 kick 到后台了，
        # 而下面的 _provider_entry 走的是 fast_only=False。少等任何一个，那个
        # 键就会落回 _cached 的同步重查——延迟没消失，只是从首屏挪到了子请求，
        # 而且上游被打两次（后台一次 + 同步一次）。
        # （2026-11-24 review 实测：只等 qkey 时，checkin 睡 2s 的假通道让
        # provider_entry 走了 2.24s、checkin_status 被调 2 次。）
        inflight_keys = [qkey]
        if bool(getattr(p, "supports_checkin", False)):
            inflight_keys.append(f"checkin:{provider_id}")
        for key in inflight_keys:
            inflight = self._refreshing.get(key)
            if inflight is not None:
                try:
                    await inflight
                except Exception:
                    pass
        done = self.history.ok_dates_by_provider()
        return await self._provider_entry(
            provider_id, p, disabled_providers or set(), done, _today(), fast_only=False,
        )

    @staticmethod
    def _quota_key(pid: str, provider: Any) -> str:
        """额度缓存键:管理页(``_provider_entry``)与负载均衡预热**必须共用**这一个。

        声明了 ``quota_epoch()`` 的通道键带「缓存代」后缀(账号一变键就变)。
        预热若自己拼一个不带后缀的键,缓存里就躺着两份,开着管理页时每轮预热
        都会多打一次计费接口。
        """
        epoch_fn = getattr(provider, "quota_epoch", None)
        return f"quota:{pid}" + (f":{epoch_fn()}" if callable(epoch_fn) else "")

    def _stale_failure(self, key: str) -> bool:
        """该键是否是「已过期的失败缓存」——``fast=1`` 必须把它当冷缓存处理。

        为什么单列一个判定：``fast_only`` 原来只看 ``key not in self._cache``，
        而失败结果**是**在缓存里的（只是 TTL 只有 30s）。于是 ``fast=1`` 遇到
        过期失败会绕过异步分支、落到 ``_cached`` 里的同步重查，整页被拖到
        ``QUERY_TIMEOUT_S``（2026-11-24 实测 ``?fast=1`` 稳定 35.0s，正好等于
        超时值；codebuddy / codebuddyintl 两家 ``loading: True`` 却还是等满）。
        """
        cached = self._cache.get(key)
        if not cached:
            return True
        ts, data = cached
        return _is_failure(data) and time.time() - ts >= FAILURE_TTL_S

    async def _cached(self, key: str, fn: Callable, *args, fast_only: bool = False):
        """TTL 缓存的 to_thread 调用；上游抛错时返回错误结构而不是 500。

        失败结果只短缓存（``FAILURE_TTL_S``）：额度/打卡这类查询失败往往是网络
        抖动（切 WiFi、VPN 重连），若按正常的 5 分钟缓存，用户会盯着一条不准确
        的「网关不可达 / 查询失败」警告好几分钟——哪怕几秒后网就恢复了。成功
        结果的 TTL 按键区分：额度用 ``QUOTA_TTL_S``，其余用 ``SNAPSHOT_TTL_S``
        （见 :func:`_ttl_for`）。

        还有一条比 TTL 更早的失效条件：快照自己说的「翻转时刻」已过
        （见 :func:`_state_flipped`），此时状态必然已经变了，再拿它渲染就是
        在说谎。

        TTL 过期时走 stale-while-revalidate：**先回旧值**、后台再查。管理页
        不是常开的——每次隔几分钟再打开都正好赶上 TTL 失效，过去要等整串
        上游查完才见页面（串行时代实测 15-27s）；改后打开即得旧值，数据至多
        落后一轮刷新，卡片上的「↻/强刷」仍走 invalidate_* 删键直查，语义不变。
        只有真·冷缓存（键不存在）才同步等——所以首开仍受最慢通道约束
        （通道间已并发，见 snapshot）。

        普通快照中，**已翻转**（``_state_flipped``，next_ts/reset_ts 已过）与
        **失败结果过期**不走 SWR：前者同步拿新状态兑现倒计时承诺，后者同步
        重查兑现「短 TTL、30s 后自愈」（测试钉着这两条）。只有 ``fast_only``
        首屏例外：已翻转的成功缓存先回旧值、同键后台刷新，不能让一次慢查询
        拖住整页。失败/冷缓存由调用方标 loading 并预热，不走同步查询。

        ⚠️ 说清楚「自愈」的真实含义：这里是**固定 30s 后再撞一次**，没有
        退避。上游持续不可达时（2026-11-24 本机代理故障就是这样），用户停在
        页面上每触发一次快照，就是一发等到 ``QUERY_TIMEOUT_S`` 的同步重查。
        ``fast=1`` 已经不走这条路（见 :meth:`_stale_failure`），但普通快照
        ——签到页、各面板刷新后的收尾、``↻`` 强刷——仍然会。上游恢复后第一次
        重查就成功，这是它「自愈」的部分；上游没恢复时它不会自己收敛，这是
        它没有退避的部分。想要指数退避得在这里加连续失败计数，未做。
        """
        now = time.time()
        cached = self._cache.get(key)
        if cached:
            ttl = FAILURE_TTL_S if _is_failure(cached[1]) else _ttl_for(key)
            flipped = _state_flipped(cached[1], now)
            if not flipped and now - cached[0] < ttl:
                return cached[1]
            if flipped and fast_only:
                # 首屏不能为倒计时翻转等上游：先展示旧快照，同键后台刷新。
                # 普通轮询/强刷仍走下面的同步路径，兑现到点后拿新状态的契约。
                self._kick_refresh(key, fn, *args)
                return cached[1]
            if flipped or _is_failure(cached[1]):
                return await self._query(key, fn, *args)
            # 普通 TTL 过期（成功旧值）：先回旧值，后台刷新（同键去重）
            self._kick_refresh(key, fn, *args)
            return cached[1]
        return await self._query(key, fn, *args)

    def _kick_refresh(self, key: str, fn: Callable, *args) -> None:
        """过期键的后台刷新：同一时刻同键最多一个在飞，重复触发直接复用。"""
        if key in self._refreshing:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # 理论上到不了（_cached 只在协程里被调）
            return
        task = loop.create_task(self._query(key, fn, *args))
        self._refreshing[key] = task
        task.add_done_callback(lambda _t, k=key: self._refreshing.pop(k, None))

    async def _query(self, key: str, fn: Callable, *args):
        """真查一次并写缓存；超时/异常都兜成错误结构（短缓存），绝不抛。

        ``wait_for`` 是给「provider 自己的超时失灵」兜底的：实测出现过单键
        挂 930s（网络风暴窗口期），没有外层硬限时的话整个管理页都会被它拖住。
        超时后底层线程可能还在跑（to_thread 取消不了线程），结果丢弃即可；
        失败按 ``FAILURE_TTL_S`` 短缓存，30s 后下一轮自然重试。
        """
        try:
            data = await asyncio.wait_for(_call(fn, *args), timeout=QUERY_TIMEOUT_S)
        except asyncio.TimeoutError:
            data = {"error": f"查询超时（>{QUERY_TIMEOUT_S:.0f}s）"}
        except Exception as exc:
            data = {"error": str(exc)[:300]}
        self._cache[key] = (time.time(), data)
        return data

    def invalidate_quota(self, provider_id: str) -> int:
        """作废某通道的额度缓存（管理页卡片「刷新」按钮的后端）。

        键带 ``quota_epoch`` 的通道（antigravity：账号列表指纹）键名不固定，
        所以按前缀删而不是精确删。返回删掉的条数（0 = 本来就没有缓存，下一轮
        查询照样真打上游，语义不变）。只动 quota，不动 checkin 状态——签到
        状态有自己的翻转判定（``_state_flipped``），不需要手动作废。
        """
        prefix = f"quota:{provider_id}"
        stale = [k for k in self._cache if k == prefix or k.startswith(prefix + ":")]
        for k in stale:
            del self._cache[k]
        return len(stale)

    def invalidate_checkin(self, provider_id: str) -> None:
        """作废某通道的签到状态缓存（管理页「强刷」按钮的后端）。

        与 :meth:`invalidate_quota` 分开：额度刷新不该连带打上游查签到
        （多账号通道是逐号真查），只有签到卡上的强刷明确要这个副作用。
        """
        self._cache.pop(f"checkin:{provider_id}", None)

    # ------------------------------------------------------------------
    # 手动 / 自动打卡
    # ------------------------------------------------------------------

    async def claim_now(self, provider_id: str) -> dict[str, Any]:
        """手动「立即打卡」入口：先查状态，已签到就直接返回，不打领取。

        为什么在这里做而不是各家 provider：自动路径（:meth:`_tick`）本来就有
        这道门（先被动查状态、已签就 continue），但手动点击直达
        ``checkin_claim``，行为全看各家自觉——豆包因此在已签到当天照样走
        CDP 启动链路把桌面 App 抢到前台（#429 修的是 provider 一侧），而
        trae/dumate/inkstone/raccoon 对已签到照样发幂等的领取请求。统一在
        入口收口后，「已签到的点击是无害的」对所有通道都成立，provider
        侧自己的预检（豆包/codebuddy/qoder/loomy 有）变成纵深防御而非
        唯一防线。

        判据与 :meth:`_tick` / ``claimable_now`` 同口径：``checked_in`` 为真
        且 ``claimable`` 不为真 ⟹ 终态。查询失败（``query_failed`` /
        ``error``）**不挡**点击——拿不到实况就照旧放行领取，宁可多打一次
        幂等请求，也别让用户点按钮没反应。
        """
        provider = self.checkin_providers().get(provider_id)
        if provider is None:
            return {"ok": False, "error": f"provider {provider_id} 不支持打卡"}
        # 走 _cached：与面板/自动巡检共享同一份（TTL 300s），管理页开着时
        # 点按钮大概率直接命中缓存，不会多打上游状态查询。
        status = await self._cached(f"checkin:{provider_id}", provider.checkin_status)
        if isinstance(status, dict):
            checked = bool(status.get("checked_in"))
            claimable = bool(status.get("claimable"))
            failed = bool(status.get("query_failed") or status.get("error"))
            if checked and not claimable and not failed:
                return {"ok": True, "already": True,
                        "message": status.get("message") or "今日已签到"}
        return await self._claim_and_record(provider_id, provider)

    async def _claim_and_record(self, provider_id: str, provider: Any) -> dict[str, Any]:
        # 领完就作废状态缓存：_tick 现在也走这份缓存，不清掉的话界面要等满
        # TTL（300s）才会从「立即打卡」翻成「已签到」。手动与自动共用这条路径。
        self._cache.pop(f"checkin:{provider_id}", None)
        result = await self._claim_and_record_inner(provider_id, provider)
        self._track_claim_failure(provider_id, result)
        return result

    def _track_claim_failure(self, provider_id: str, result: dict[str, Any]) -> None:
        """连续打卡失败到一定次数就**喊出来**，别再静默三周。

        为什么需要这个（2026-11-13 的真实教训）：豆包签到因为一个渠道参数
        （``aid``）写错，连续三周每天失败。但失败只落在 ``checkin.jsonl`` 里，
        界面上"今天没签"和"今天不需要签"长得一模一样，用户只能靠自己发现
        ——于是他来找我修了三次，每次我都只看到"当下能跑通"。

        现在一旦同一通道连续失败达到 :data:`CLAIM_FAIL_ALERT_STREAK` 次，
        就写一条 ERROR 级日志（含最后一次的上游原文），并把失败次数挂在
        ``self._claim_fail_streak`` 上供管理页读取展示。
        """
        streak = self._claim_fail_streak
        if result.get("ok"):
            if streak.get(provider_id):
                log.info("打卡连续失败已恢复：%s（此前 %d 次）",
                         provider_id, streak[provider_id])
            streak.pop(provider_id, None)
            self._claim_next_try.pop(provider_id, None)
            return
        streak[provider_id] = streak.get(provider_id, 0) + 1
        n = streak[provider_id]
        # 指数退避：第 1 次失败后等 RETRY_THROTTLE_S，之后翻倍，封顶
        # CLAIM_RETRY_BACKOFF_MAX_S。达到 CLAIM_GIVE_UP_STREAK 就退到「明天
        # 再说」——同一个接口连续 3 次同步失败不会在几分钟内自愈，继续打只会
        # 刷噪音并加重可能的账号风控（见 CLAIM_RETRY_BACKOFF_MAX_S 的注释）。
        backoff = min(RETRY_THROTTLE_S * (2 ** (n - 1)),
                      CLAIM_RETRY_BACKOFF_MAX_S)
        if n >= CLAIM_GIVE_UP_STREAK:
            # 「明天再说」是**下限**，不是替代：深夜跑时「到明天 00:05」只有
            # 几百秒，比上一档的指数退避还短，方向就反了——23:58 失败一次反而
            # 比 18:00 失败一次更早重试（359s vs 3600s）。取 max 既保留
            # 「别在几分钟内反复打」的语义，又保证退避单调不回头。
            delay = max(backoff, self._seconds_until_tomorrow())
        else:
            delay = backoff
        self._claim_next_try[provider_id] = time.time() + delay
        if n >= CLAIM_FAIL_ALERT_STREAK:
            # 只在刚达到阈值时打一次 ERROR，之后每 6 倍阈值再提醒一次，
            # 免得每天刷屏把日志淹掉
            if n == CLAIM_FAIL_ALERT_STREAK or n % (CLAIM_FAIL_ALERT_STREAK * 6) == 0:
                log.error(
                    "打卡连续失败 %d 次（%s）：%s —— 请检查凭据/渠道参数是否过期"
                    "（下次自动重试在 %d 分钟后）",
                    n, provider_id, str(result.get("message") or "")[:200],
                    int(delay // 60))

    @staticmethod
    def _seconds_until_tomorrow() -> float:
        """到明天 00:05 的秒数（留 5 分钟余量避开零点边界）。"""
        now = datetime.now()
        tomorrow = (now + timedelta(days=1)).replace(
            hour=0, minute=5, second=0, microsecond=0)
        return max(60.0, (tomorrow - now).total_seconds())

    async def _claim_and_record_inner(self, provider_id: str, provider: Any) -> dict[str, Any]:
        try:
            status = await _call(provider.checkin_claim)
        except Exception as exc:
            message = str(exc)[:300]
            # 上游返回"已签到"类提示视为成功（幂等补记录）
            already = ("已签" in message) or ("already" in message.lower())
            self.history.append(provider_id, ok=already, message=message)
            return {"ok": already, "already": already, "message": message}
        # provider 按约定可以返回 None（豆包的启动链路失败时如此）。这里必须
        # 兜住：2026-11-30 实测它一路传到 ``status.get`` 变成 AttributeError，
        # /ui/api/checkin 回 500「internal error」，历史一行都没落——用户点了
        # 按钮只看到内部错误，连「为什么失败」都无从说起。
        if not isinstance(status, dict):
            message = "打卡未执行（通道启动失败或连接不可用）"
            self.history.append(provider_id, ok=False, message=message)
            return {"ok": False, "message": message}
        # 金额取值链：实领（extra_credits）→ 上游回告（credits）→ 每日额
        # （daily_credit，dumate 是均值口径）。replay（重复轮询已领过）拿不到
        # 金额时保持 None——别把「未知」记成 0，日历会被 +0 糊掉真实值。
        credits = status.get("extra_credits")
        if credits is None:
            credits = status.get("credits")
        if credits is None:
            credits = status.get("daily_credit")
        self.history.append(provider_id, ok=True,
                            message=status.get("message", ""),
                            credits=credits)
        return {"ok": True, **(status or {})}

    # ------------------------------------------------------------------
    # 后台自动打卡循环
    # ------------------------------------------------------------------

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._run())
        if self._lb_task is None or self._lb_task.done():
            self._lb_task = asyncio.get_running_loop().create_task(
                self._load_balance_warm_loop())

    async def stop(self) -> None:
        # 负载均衡预热循环先收：它只是给权重表送数，停掉不影响数据一致性
        if self._lb_task is not None:
            self._lb_task.cancel()
            try:
                await self._lb_task
            except asyncio.CancelledError:
                pass
            self._lb_task = None
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None
        # 后台刷新任务一并收掉，不留悬挂引用
        for t in self._refreshing.values():
            t.cancel()
        self._refreshing.clear()

    async def _warm_load_balance_once(self) -> None:
        """预热一轮:给每个开着开关的通道刷新额度读数并喂权重表。"""
        enabled = set(getattr(self._state, "load_balance", None) or ())
        enabled -= set(getattr(self._state, "disabled_providers", set()) or ())
        if not enabled:
            return
        providers = self._providers()
        for pid in sorted(enabled):
            p = providers.get(pid)
            if p is None:
                continue
            key = self._quota_key(pid, p)
            cached = self._cache.get(key)
            fresh = (cached is not None and not _is_failure(cached[1])
                     and time.time() - cached[0] < _ttl_for(key))
            quota = cached[1] if fresh else await self._query(key, p.quota)
            # 面板打开时才由 _provider_entry 喂权重;这条后台路径必须自己喂一次,
            # 否则「不开页面就永远没有权重」。
            _feed_load_balance(pid, p, quota)

    async def _load_balance_warm_loop(self) -> None:
        """负载均衡的额度预热：定期刷新各通道额度，喂权重表。

        为什么需要它：加权轮转的权重来自「账号 → 剩余积分」读数，而读数目前
        只在管理页打开额度页（``GET /ui/api/benefits``）时才被刷新。用户不开
        页面（最常见的情形——代理只当后台服务用）时，权重会一直停在未知，
        等于退化成均匀轮转，「按剩余积分均衡消耗」就名存实亡。

        只在**至少一个通道开着开关**时才真的查：关着开关的通道多打一次计费
        接口纯属浪费，而这是每 10 分钟一次的后台流量。

        失败一律吞掉：预热是优化，不该在日志里制造噪声，也不该拖垮任何东西。
        缓存键与管理页同源(:meth:`_quota_key`);缓存仍新鲜(面板刚查过)就直接
        用,过期则**同步重查**,不走 ``_cached`` 的 stale-while-revalidate——那条
        路径先回旧值,而预热间隔(10 分钟)比 TTL(5 分钟)长,每轮喂进权重表的
        就都是上一轮的数,还被标成「刚读到」。
        """
        # 首轮稍等一会儿再跑：启动瞬间各通道的凭据/网络都还没热，且用户刚
        # 启动就打开管理页的路径已经会自己查一轮，没必要抢先撞上游。
        await asyncio.sleep(LOAD_BALANCE_WARM_DELAY_S)
        while True:
            try:
                await self._warm_load_balance_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass  # 预热失败不影响任何功能
            await asyncio.sleep(LOAD_BALANCE_WARM_INTERVAL_S)

    async def _run(self) -> None:
        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass  # 自动打卡异常不影响代理转发
            await asyncio.sleep(CHECK_INTERVAL_S)

    async def _tick(self) -> None:
        cfg = read_checkin_settings()
        if not cfg["auto_checkin"]:
            return
        hh, mm = (int(x) for x in cfg["checkin_time"].split(":"))
        now = datetime.now()
        due_today = (now.hour, now.minute) >= (hh, mm)
        done = self.history.ok_dates_by_provider()
        disabled = set(getattr(self._state, "disabled_providers", set()) or ())
        for pid, provider in self.checkin_providers().items():
            if pid in disabled:
                continue
            first_run = pid not in self._startup_seen
            self._startup_seen.add(pid)
            # 启动后首轮视为补签窗口（不管是否到点）；之后只在到达设定时刻后打
            if not due_today and not first_run:
                continue
            if time.time() - self._last_attempt.get(pid, 0.0) < RETRY_THROTTLE_S:
                continue
            # 失败退避（见 CLAIM_RETRY_BACKOFF_MAX_S）：连续失败时不再每 30 分钟
            # 重打一个恒错的接口。手动「立即打卡」不走这里，不受退避限制。
            if time.time() < self._claim_next_try.get(pid, 0.0):
                continue
            # 先查状态再决定是否领：避免对「已签到/当天无活动」的上游反复打 claim。
            # 走 _cached（与 snapshot 同一份，TTL 300s），管理页开着时这里几乎
            # 总是命中缓存，不会因本次调整而多打上游。
            status = await self._cached(f"checkin:{pid}", provider.checkin_status)
            if not isinstance(status, dict):
                continue
            # 查询失败（``_cached`` 把异常兜成 ``{"error": ...}``，不会抛出）时
            # 必须停在这里：拿不到实况就既不知道「打没打过」也不知道「有没有
            # 活动」，继续往下会对着一个查不通的通道反复 claim，把失败记录
            # 写进 checkin.jsonl 污染日历。失败结果只短缓存 30s，网络恢复后
            # 下一轮自然重试。
            # ``query_failed`` 是 provider 自己标的失败（如 dumate 无本机登录态
            # 时返回的失败结构，不经 ``_cached`` 兜错），与 ``error`` 同一语义。
            if status.get("error") or status.get("query_failed"):
                continue
            # 「今天已打过」要以上游实况为准（见 :func:`claimable_now`）：
            # 本地历史按日历日去重，而 qoder 这类通道按「10:00 窗口」轮换，
            # 光看本地记录会整天跳过领取。与 snapshot 共用同一个判据，避免
            # 两处口径漂移（一处认 claimable、另一处不认，就会界面说没打、
            # 后台也不领，或反过来）。
            if not claimable_now(status) and _today() in done.get(pid, set()):
                continue
            self._last_attempt[pid] = time.time()
            if status.get("checked_in"):
                # 上游已签到（如网页/客户端手动签过）→ 补记历史，当天不再重试
                self.history.append(pid, ok=True,
                                    message=status.get("message") or "已签到（上游记录）")
                continue
            if status.get("claimable") is False:
                continue  # 当天无签到活动（如 CodeBuddy 档期未开），保持轻量轮询
            await self._claim_and_record(pid, provider)
