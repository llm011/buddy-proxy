"""到期 / 余额告急的判定规则（benefits 面板与 CLI 共用）。

从 ``benefits.py`` 拆出：这一组是**纯判定**——给定各通道的额度快照，回答
「哪些资源包要到期了」「哪个通道余额告急」。不碰网络、不读状态缓存。

阈值全部集中在本模块顶部。前端 `benefits.js` 里判空阈值 0.05 与
``EXPIRY_EMPTY_REMAINING`` 是同一个数，改这里要同步那边。
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta
from typing import Any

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
