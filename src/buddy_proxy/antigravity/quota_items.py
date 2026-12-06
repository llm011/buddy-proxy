"""fetchAvailableModels 响应 → 面板额度条目（按额度池聚合）。

从 ``provider.py`` 拆出：这段只读上游读数、算池水位、拼条目文案，不碰网络。
池级拆分逻辑在 ``quota_pools``；本模块负责「把 dict 变成 items」。

``local_models`` 是调用方传入的当前目录（provider 的 ``self._models``），
不在这里反查 provider 实例——这里要用到 effort 后缀归一，目录变了结果就该变。
"""

from __future__ import annotations

import time
from typing import Any, Callable, Iterable

from .model_catalog import _strip_effort_suffix
from .quota_pools import (
    _exact_pools,
    _iso_to_epoch,
    _quota_pool_suffix,
    _quota_window_kind,
)


def quota_items_from(
    data: dict[str, Any], prefix: str, *,
    local_models: Callable[[dict[str, Any]], Iterable[dict[str, Any]]],
) -> list[dict[str, Any]]:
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
    for m in local_models(upstream):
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
