"""官方逐笔消耗流水的通道适配与 1:1 认领。

对账要回答的问题是「这一条日志行，官方到底扣了几个积分」。各通道能拿到
的流水形态完全不同，所以适配层只做一件事：把各通道的流水归一成

    {"ts": epoch秒, "credit": 正数积分, "id": 官方单笔唯一 id, "model": 模型名}

而真正的匹配规则（时间最近 + 唯一性 + 歧义判定）在 :func:`claim` 里统一
实现——**规则只能有一份**。之前 DuMate 那套逻辑是内联在接口里的，再加两个
通道就会变成三份各写各的，最容易出事的地方（歧义怎么判）会悄悄分叉。

## 各通道为什么能/不能对账

- **raccoon**：`/points/v2/bills?type=expense` 是真实逐笔扣减，每笔带唯一
  `bill_id` 和 `created_at`（秒级）。实测与日志的行时间差 1~3 秒。`biz_id`
  虽然长得像会话 id，但**重复率实测为 0**，不能据此当成会话聚合。
- **trae**：`query_user_usage_group_by_session` 名字是「按会话分组」，但实测
  一次请求就是一个 session（50 行 = 50 个不同 session_id），且与日志逐条对
  得上（7/7 命中，最大偏差 0.5 秒）。所以按请求级用。
- **DuMate**：`records/usage` 是真实逐笔扣减，秒级时间戳。

## 为什么流水的 time 不能更精确

三家都只给到秒。同一秒里两笔又都对得上同一行时，时间上就是无法区分的，
由 :func:`claim` 按积分大小猜（用户 2026-12-06 确认的口径），并把「猜的」
如实标进结果——不能让用户以为那也是精确匹配。
"""
from __future__ import annotations

from typing import Any, Callable

#: 日志行与官方流水的时间容差（秒）。三家都只到秒，但要覆盖「客户端记的收尾
#: 时间 vs 服务端记账时间」的偏差；实测中位差 1~3 秒，5 秒足够且不至于跨条误认。
TOLERANCE_S = 5.0

#: 认领来源标识（写进日志行的 credit_source，前端据此给不同的解释文案）。
SOURCE_LABEL = {
    "raccoon": "raccoon_expense_bills_reconciled",
    "trae": "trae_usage_logs_reconciled",
    "dumate": "dumate_usage_records_reconciled",
}

#: 能走严格逐笔对账的通道。其余通道要么本来就准（CodeBuddy），要么没有
#: 可用的逐笔流水（inkstone 只有聚合量、loomy 不提供）。
ACCOUNTABLE_PROVIDERS = frozenset(SOURCE_LABEL)


def _is_error(row: dict[str, Any]) -> bool:
    return int(row.get("status") or 0) >= 400 or bool(row.get("error"))


def claim(
    rows: list[dict[str, Any]],
    records: list[dict[str, Any]],
    *,
    provider: str,
    tolerance: float = TOLERANCE_S,
    expected: Callable[[dict[str, Any], dict[str, Any]], float | None] | None = None,
) -> tuple[list[tuple[dict[str, Any], float, float, str, bool]], list[dict[str, Any]]]:
    """把官方流水认领给日志行，返回 ``(匹配, 未匹配)``。

    匹配项是 ``(row, credit, official_ts, source, guessed)``；未匹配项是日志行
    摘要 + ``reason``，直接展示给用户。

    规则：

    1. 失败请求不参与——它不产生官方扣减，认领一笔就是凭空多记消费。
    2. 候选 = 时间差在 ``tolerance`` 内的 (行, 流水) 对。
    3. 双向唯一（**该行在窗口内只有一个候选**、且该流水也只认这一行）→ 直接
       采用，标 ``guessed=False``。
    4. 不唯一时（窗口内有两笔以上可选）→ 用期望积分挑最接近的那笔，并标
       ``guessed=True``。算不出期望值就留原因给用户。

       **判据是「窗口内还有没有第二个候选」，不是「距离是否并列」**。踩过：
       原来只把「与最近那笔等距（1e-6 内）」当歧义，于是「流水 A 差 0.2 秒、
       流水 B 差 3 秒」被判成唯一匹配——两笔都在 ±5 秒窗口内、积分可能差
       两个数量级（期望 1 积分认到 100 积分那笔），却被标成「双向唯一」。
       时间上不并列 ≠ 没有歧义：只要窗口内不止一笔，就没有理由认定最近那
       笔就是它。
    5. 一行一笔、一笔一行，认领过的不会再被别的行拿去。
    """
    pending = [r for r in rows
               if not r.get("reconciled")
               and isinstance(r.get("ts"), (int, float))
               and not _is_error(r)]
    official = [x for x in records
                if isinstance(x.get("ts"), (int, float))
                and isinstance(x.get("credit"), (int, float))
                and not isinstance(x.get("credit"), bool)
                and x["credit"]]
    candidates: list[tuple[float, int, int]] = []
    for ri, row in enumerate(pending):
        for oi, record in enumerate(official):
            if abs(float(row["ts"]) - float(record["ts"])) <= tolerance:
                candidates.append((abs(float(row["ts"]) - float(record["ts"])), ri, oi))

    def nearest(index: int, by_row: bool) -> float:
        return min((c[0] for c in candidates if (c[1] if by_row else c[2]) == index),
                   default=float("inf"))

    matches: list[tuple[dict[str, Any], float, float, str, bool]] = []
    used_rows: set[int] = set()
    used_official: set[int] = set()
    source = SOURCE_LABEL.get(provider, f"{provider}_reconciled")

    # 歧义必须逐行判：只看「时间最近的这一对」，判不出某行是否同时挨着多笔
    # （另一笔可能只比最近那笔远 0.01 秒，同样是解释得通的候选）。所以每行先
    # 收全候选，再决定这是唯一解还是需要按积分猜。
    for ri in range(len(pending)):
        if ri in used_rows:
            continue
        row = pending[ri]
        options = [(d, oi) for d, cri, oi in candidates
                   if cri == ri and oi not in used_official]
        if not options:
            continue
        options.sort()
        # 该流水更想跟别的行走（别的行离它更近）→ 这行拿不走它。
        usable = [oi for d, oi in options
                  if nearest(oi, False) >= d - 1e-9]
        if not usable:
            continue
        # 只有「窗口内别无候选」才算精确匹配。剩下多少笔可选就是多少种解释，
        # 哪怕时间上分得出远近（见 docstring 第 4 条的踩坑记录）。
        if len(usable) == 1:
            oi = usable[0]
            matches.append((row, abs(float(official[oi]["credit"])),
                            float(official[oi]["ts"]), source, False))
            used_rows.add(ri)
            used_official.add(oi)
            continue
        # 歧义：按期望积分挑最接近的一笔，并如实标成猜的。
        picked = _pick_by_credit(row, official, usable)
        if picked is None:
            continue
        matches.append((row, abs(float(official[picked]["credit"])),
                        float(official[picked]["ts"]), source, True))
        used_rows.add(ri)
        used_official.add(picked)

    unmatched: list[dict[str, Any]] = []
    for ri, row in enumerate(pending):
        if ri in used_rows:
            continue
        near = [(c[2], c[0]) for c in candidates if c[1] == ri]
        if not near:
            reason = f"±{tolerance:.0f} 秒内没有可对应的官方单笔消耗"
        elif any(oi in used_official for oi, _ in near):
            reason = "官方流水已匹配其它请求，无法唯一对应"
        else:
            reason = "多笔记录时间接近，无法唯一对应"
        unmatched.append({**_summary(row), "reason": reason})
    return matches, unmatched


def _pick_by_credit(
    row: dict[str, Any],
    official: list[dict[str, Any]],
    options: list[int],
) -> int | None:
    """歧义时用「token 估算值」挑最接近的那笔。

    只有该行**真的能算出期望积分**、且候选里确实有唯一最接近的一笔时才认
    领；算不出（上游没报 token、模型不在价目表）就不猜——用户宁愿看到
    「无法唯一对应」，也不想看到一个拍脑袋的数。

    期望值直接取日志行自己带的 ``credit``（各通道观测层已按单价×token 算好，
    并标了 ``credit_estimated``）。流水的积分口径与它同源（都按官方单价），
    所以两者可比。
    """
    expected = row.get("credit")
    if not isinstance(expected, (int, float)) or isinstance(expected, bool) or expected <= 0:
        return None
    ranked = sorted((abs(abs(float(official[oi]["credit"])) - float(expected)), oi)
                    for oi in options)
    if not ranked:
        return None
    # 并列最近 = 按积分也分不出来，别硬猜（留给用户看原因）。
    if len(ranked) > 1 and ranked[0][0] >= ranked[1][0] - 1e-9:
        return None
    return ranked[0][1]


def _summary(row: dict[str, Any]) -> dict[str, Any]:
    return {"log_id": row.get("log_id"), "ts": row.get("ts"),
            "provider": row.get("provider"), "account": row.get("account"),
            "model": row.get("model"), "credit": row.get("credit"),
            "credit_estimated": bool(row.get("credit_estimated"))}
