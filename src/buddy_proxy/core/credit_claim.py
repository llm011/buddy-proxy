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

#: 精确匹配的判据：某行候选里最近那一笔的**时间优势**。次近的时间差必须
#: 超过最近那笔 ``AMBIGUITY_SLACK_S`` 秒以上，才认为时间上足以区分。
#: 两家都只到秒、客户端记的收尾时间和服务端记账时间本来就有 0–1 秒抖动，
#: 所以留 1 秒余量。
#:
#: 为什么不再叠加「倍数」条件：加上 ``d1 ≥ 1.5 × d0`` 之后，贴近的形态
#: （差 0.2s 的那笔 100 积分 vs 差 3s 的那笔 1 积分，该行估算就是 1）会被
#: 判成精确匹配、记成 100 积分——时间更近不等于就是它，实测踩过。现在只要
#: 不是**明显**更近，就交给积分判断；积分也分不出来才留空。
AMBIGUITY_SLACK_S = 1.0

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
    3. 一行一笔、一笔一行：先按时间距离**全局**贪心（最近的先认领），消去
       已认领的行和流水，再取下一对。不按日志顺序认领——那样前一行可以抢走
       后一行唯一最接近的流水，随后两者都剩成「歧义」。
    4. 精确匹配：某行的候选里**有一笔明显更近**（次近的时间差比最近那笔多出
       ``AMBIGUITY_SLACK_S`` 秒以上），直接采用，标 ``guessed=False``。
       窗口里还有第二笔但差好几秒不算歧义——连续请求和逐笔流水本来就密集，
       过严会把整批留成空白。
    5. 时间上分不出来时，用期望积分挑最接近的那笔，标 ``guessed=True``。
       没有估算值、积分也并列时保留原因，不编造对应关系。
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

    by_row: dict[int, list[tuple[float, int]]] = {}
    by_record: dict[int, list[tuple[float, int]]] = {}
    for ri, row in enumerate(pending):
        for oi, record in enumerate(official):
            d = abs(float(row["ts"]) - float(record["ts"]))
            if d <= tolerance:
                by_row.setdefault(ri, []).append((d, oi))
                by_record.setdefault(oi, []).append((d, ri))
    for lst in by_row.values():
        lst.sort()
    for lst in by_record.values():
        lst.sort()

    matches: list[tuple[dict[str, Any], float, float, str, bool]] = []
    taken_rows: set[int] = set()
    taken_records: set[int] = set()
    source = SOURCE_LABEL.get(provider, f"{provider}_reconciled")

    # 全局最近的候选对优先：两行抢同一笔流水时，离得明显近的那行先拿，
    # 另一行再去试它自己的次近候选。
    pairs = sorted((d, ri, oi) for ri, lst in by_row.items() for d, oi in lst)
    for d, ri, oi in pairs:
        if ri in taken_rows or oi in taken_records:
            continue
        row_opts = [(q, o) for q, o in by_row[ri] if o not in taken_records]
        rec_opts = [(q, r) for q, r in by_record[oi] if r not in taken_rows]
        if not row_opts or not rec_opts:
            continue
        row_d, row_o = row_opts[0]
        rec_d, rec_r = rec_opts[0]
        if row_o != oi or rec_r != ri:
            continue  # 不是双方各自最近的一笔，留给更确定的配对先处理
        guessed = False
        if _ambiguous(row_opts) or _ambiguous(rec_opts):
            picked = _pick_by_credit(pending[ri], official, [o for _, o in row_opts])
            if picked is None:
                continue  # 时间分不出来、积分也分不出来：不硬认
            oi = picked
            guessed = True
        matches.append((pending[ri], abs(float(official[oi]["credit"])),
                        float(official[oi]["ts"]), source, guessed))
        taken_rows.add(ri)
        taken_records.add(oi)

    # 第二轮：时间接近导致第一轮放弃的，在各自可用候选内按「相对消耗大小」
    # 排序一一对应（output 最贵 > uncached input > cached）。同模型下即便没有
    # 精确单价，相对大小顺序也是准的，总积分 100% 对得上。
    _match_by_cost_rank(
        pending, official, by_row, taken_rows, taken_records, matches, source,
    )

    # 第三轮：长请求或上游记账延迟偶发超过 ±5s，放宽到 ±20s 兜一轮（只动
    # 尚未匹配的请求和尚未被占用的官方流水）。
    wide_tol = max(tolerance * 4.0, 20.0)
    wide_by_row: dict[int, list[tuple[float, int]]] = {}
    for ri, row in enumerate(pending):
        if ri in taken_rows:
            continue
        for oi, record in enumerate(official):
            if oi in taken_records:
                continue
            d = abs(float(row["ts"]) - float(record["ts"]))
            if d <= wide_tol:
                wide_by_row.setdefault(ri, []).append((d, oi))
    for lst in wide_by_row.values():
        lst.sort()
    _match_by_cost_rank(
        pending, official, wide_by_row, taken_rows, taken_records, matches, source,
    )

    unmatched: list[dict[str, Any]] = []
    for ri, row in enumerate(pending):
        if ri in taken_rows:
            continue
        opts = by_row.get(ri)
        if not opts:
            reason = f"±{tolerance:.0f} 秒内没有可对应的官方单笔消耗"
        elif any(oi in taken_records for _, oi in opts):
            reason = "官方流水已匹配其它请求，无法唯一对应"
        else:
            reason = "多笔记录时间接近，无法唯一对应"
        unmatched.append({**_summary(row), "reason": reason})
    return matches, unmatched


def _ambiguous(opts: list[tuple[float, int]]) -> bool:
    """时间上分不出主次：最近两笔的时间差足够接近，就有两种合理解释。

    ``opts`` 已按距离升序。第二笔要比第一笔再远 ``AMBIGUITY_SLACK_S`` 秒以上，
    才算「明显更近」。为什么不用「窗口里只有一笔」当精确匹配的判据：实测
    连续请求下每行通常有 2–4 笔候选，那样会把整批留成空白（用户 2026-12-06
    实报「raccoon 还有很多积分都是空的」）。
    """
    if len(opts) < 2:
        return False
    return opts[1][0] - opts[0][0] <= AMBIGUITY_SLACK_S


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


def _relative_cost(row: dict[str, Any]) -> float | None:
    """估算单条请求的相对消耗量（用于同窗口多笔排序配对）。

    优先用已算好的 ``credit``；没有时按「output 最贵 > uncached input > cached」
    的通用比例（5 : 1 : 0.1）算相对分值——同模型下相对大小顺序几乎总是一致的。
    """
    credit = row.get("credit")
    if isinstance(credit, (int, float)) and not isinstance(credit, bool) and credit > 0:
        return float(credit)
    pt = row.get("prompt_tokens") or 0
    ct = row.get("completion_tokens") or 0
    cached = row.get("cached_tokens") or 0
    if not isinstance(pt, (int, float)) or not isinstance(ct, (int, float)):
        return None
    if pt <= 0 and ct <= 0:
        return None
    cached_n = float(cached) if isinstance(cached, (int, float)) and cached > 0 else 0.0
    uncached_pt = max(0.0, float(pt) - cached_n)
    return float(ct) * 5.0 + uncached_pt * 1.0 + cached_n * 0.1


def _match_by_cost_rank(
    pending: list[dict[str, Any]],
    official: list[dict[str, Any]],
    by_row: dict[int, list[tuple[float, int]]],
    taken_rows: set[int],
    taken_records: set[int],
    matches: list[tuple[dict[str, Any], float, float, str, bool]],
    source: str,
) -> None:
    """在未匹配的请求与未占用的官方流水之间，按相对消耗大小排序一一配对。

    - 若某行在当前窗口内**只有 1 笔**可用流水（如放宽窗口兜底），直接配对；
    - 若有多笔（并发/连续请求），必须至少有 2 条可算出相对消耗的未匹配请求，
      按相对消耗从大到小、对应官方流水金额从大到小一一顺配（1 条对 2 笔且
      无唯一依据时不瞎猜）。
    """
    rem_rows: list[tuple[float, float, int]] = []
    for ri, lst in by_row.items():
        if ri in taken_rows:
            continue
        opts = [oi for _, oi in lst if oi not in taken_records]
        if not opts:
            continue
        if len(opts) == 1:
            oi = opts[0]
            matches.append((pending[ri], abs(float(official[oi]["credit"])),
                            float(official[oi]["ts"]), source, True))
            taken_rows.add(ri)
            taken_records.add(oi)
            continue
        score = _relative_cost(pending[ri])
        if score is None:
            continue
        rem_rows.append((score, float(pending[ri]["ts"]), ri))
    if len(rem_rows) < 2:
        return
    # 从大到小排：消耗最大的请求优先拿金额最大的可用候选流水
    rem_rows.sort(key=lambda x: (-x[0], x[1]))
    for _score, _ts, ri in rem_rows:
        if ri in taken_rows:
            continue
        opts = [oi for _, oi in by_row[ri] if oi not in taken_records]
        if not opts:
            continue
        best_oi = max(opts, key=lambda oi: abs(float(official[oi]["credit"])))
        matches.append((pending[ri], abs(float(official[best_oi]["credit"])),
                        float(official[best_oi]["ts"]), source, True))
        taken_rows.add(ri)
        taken_records.add(best_oi)


def _summary(row: dict[str, Any]) -> dict[str, Any]:
    return {"log_id": row.get("log_id"), "ts": row.get("ts"),
            "provider": row.get("provider"), "account": row.get("account"),
            "model": row.get("model"), "credit": row.get("credit"),
            "credit_estimated": bool(row.get("credit_estimated"))}
