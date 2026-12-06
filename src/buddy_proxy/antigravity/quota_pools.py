"""Antigravity 额度池的纯函数计算（不碰网络、不依赖 provider 实例）。

从 ``provider.py`` 拆出：这几个函数只做「把上游读数整理成额度池 / 说明条」
的字符串和数值运算，单独放一处比混在 2000 行的 provider 里好读，也方便
用真实读数对着调。

放在这里而不是 quota.py：quota.py 要 import 本模块的 provider 状态，反过来
import 会成环。
"""
from __future__ import annotations

from datetime import datetime
import time
from typing import Any

from .model_catalog import _strip_effort_suffix


def _iso_to_epoch(value: Any) -> float:
    """上游 ISO 时间（``2026-10-02T20:28:46Z``）→ epoch 秒；解析失败返回 0。

    留在本模块而不是 provider：额度池拆分全靠 resetTime 分池，跟这几个
    纯函数是一组的。
    """
    raw = str(value or "").strip()
    if not raw:
        return 0.0
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0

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


