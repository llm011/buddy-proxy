"""各通道的官方逐笔消耗流水拉取（对账用）。

每个通道只负责「把窗口内的流水取全」，返回统一结构（见
:mod:`buddy_proxy.core.credit_claim` 的模块说明）。**取不全就报错，不返回
半份**——半份结果会让「本该对上的行」继续显示估算，而界面上看不出是漏拉
还是真没对上，是最难排查的那种错。
"""
from __future__ import annotations

from datetime import datetime
import time
from typing import Any, Callable

#: 拉取进度回调：``(已处理天数, 总天数)``。长窗口要几十次上游往返，
#: 没有进度用户会以为卡死。
ProgressFn = Callable[[int, int], None]


def _noop_progress(done: int, total: int) -> None:  # pragma: no cover - 占位
    pass


def _day_start(value: str) -> int:
    return int(datetime.strptime(value, "%Y-%m-%d").timestamp())


def _window_seconds(start: str, end: str) -> tuple[int, int]:
    return _day_start(start), _day_start(end) + 86400


# ---------------------------------------------------------------------------
# raccoon
# ---------------------------------------------------------------------------
def fetch_raccoon(account: str, start: str, end: str,
                  progress: ProgressFn = _noop_progress) -> list[dict[str, Any]]:
    """拉 raccoon 某账号在窗口内的 expense 流水（游标分页，翻到没有为止）。

    上游用 cursor 分页、**不返回总数**（``has_more`` / ``next_cursor``），所以
    「翻完」的唯一判据是 ``has_more`` 为假。单页上限实测 100（要 200 会被截到
    100），所以按 100 取。
    """
    from buddy_proxy.core import net as core_net
    from buddy_proxy.raccoon import credentials as creds
    from buddy_proxy.raccoon import devices as rdevices
    from buddy_proxy.raccoon import login as rlogin
    from buddy_proxy.raccoon.upstream import BILLS_PATH, build_headers, parse_usage_logs

    lo, hi = _window_seconds(start, end)
    token, _cred = creds.ensure_account_token(account)
    headers = build_headers(token, rdevices.client_id_for(account))
    headers["Accept"] = "application/json"
    out: list[dict[str, Any]] = []
    cursor: str | None = None
    pages = 0
    with core_net.client(timeout=30) as client:
        while True:
            params: dict[str, Any] = {"paging.limit": 100, "type": "expense"}
            if cursor:
                params["cursor"] = cursor
            resp = client.get(f"{rlogin.endpoint()}{BILLS_PATH}",
                              headers=headers, params=params)
            if resp.status_code >= 400:
                raise RuntimeError(f"raccoon 流水分页 HTTP {resp.status_code}")
            rows, has_more, next_cursor = parse_usage_logs(resp.json())
            for row in rows:
                ts = row.get("ts")
                if not isinstance(ts, (int, float)) or not (lo <= ts <= hi):
                    continue
                credit = row.get("credits")
                if not isinstance(credit, (int, float)) or not credit:
                    continue
                out.append({"ts": float(ts), "credit": abs(float(credit)),
                            "id": str(row.get("bill_id") or ""),
                            "model": "", "event": str(row.get("event") or "")})
            pages += 1
            progress(pages, pages + (1 if has_more else 0))
            # 窗口是按时间倒序给的：翻到比窗口起点更早就可以停，省掉无谓翻页。
            # 本页没有任何一行落在窗口内（包括 ts 全部解析失败 → None）就停。
            # 不能写 ``(r.get("ts") or 0) < lo``：ts 缺失时得到 0，反而不停，
            # 一路翻到 200 页上限。
            if rows and not any(isinstance(r.get("ts"), (int, float))
                                and r["ts"] >= lo for r in rows):
                break
            if not has_more or not next_cursor or pages >= 200:
                break
            cursor = next_cursor
    return out


# ---------------------------------------------------------------------------
# trae
# ---------------------------------------------------------------------------
def fetch_trae(account: str, start: str, end: str,
               progress: ProgressFn = _noop_progress) -> list[dict[str, Any]]:
    """拉 trae 某账号在窗口内的消耗明细（按时间窗 + 页码翻页）。

    **必须传 start/end**：不传时上游按「最近 30 天」推，窗口一长就回
    ``code 9019 Something went wrong``（实测）。窗口按接口上限切片，
    每片各自翻页。
    """
    from buddy_proxy.trae import benefits_api
    from buddy_proxy.trae import credentials as creds

    lo, hi = _window_seconds(start, end)
    token, cred = creds.ensure_account_token(account)
    region = (cred.get("region") or "").strip() or "cn"
    # 上游窗口上限 30 天；超了它会自己收窄，表现为「前面的批次全部落空」，
    # 所以这里主动切片，而不是让上游悄悄截断。
    chunk = 29 * 86400
    out: list[dict[str, Any]] = []
    cursor = lo
    total_chunks = max(1, -(-(hi - lo) // chunk))
    done = 0
    while cursor < hi:
        chunk_end = min(cursor + chunk, hi)
        page = 1
        while True:
            data = benefits_api.fetch_usage_logs(
                token=token, account_id=account, region=region,
                start_ts=cursor, end_ts=chunk_end,
                page_size=50, page_num=page)
            rows = data.get("rows") or []
            for row in rows:
                ts = row.get("ts")
                credit = row.get("credits")
                if not isinstance(ts, (int, float)) or not (lo <= ts <= hi):
                    continue
                if not isinstance(credit, (int, float)) or not credit:
                    continue
                out.append({"ts": float(ts), "credit": abs(float(credit)),
                            "id": str(row.get("session_id") or ""),
                            "model": str(row.get("model") or "")})
            total = int(data.get("total") or 0)
            # 翻完的判据：本页不满，或已取满 total。**不能**只靠 total 为 0
            # 就判定没有——上游在窗口边界会给 total 但 rows 空。
            if len(rows) < 50 or page * 50 >= total:
                break
            page += 1
            if page > 400:  # 防御：上游 total 异常时别死循环
                raise RuntimeError("trae 明细翻页次数异常，已中止")
        done += 1
        progress(done, total_chunks)
        cursor = chunk_end
    return out


# ---------------------------------------------------------------------------
# dumate
# ---------------------------------------------------------------------------
def fetch_dumate(account: str, start: str, end: str,
                 progress: ProgressFn = _noop_progress) -> list[dict[str, Any]]:
    """拉 DuMate 在窗口内的逐笔扣减（按自然日，避开宽窗口被上游截断的问题）。"""
    import httpx

    from buddy_proxy.dumate.checkin import fetch_usage_records
    from buddy_proxy.dumate.cookies import resolve_bceconsole_auth

    auth = resolve_bceconsole_auth()
    if auth is None:
        raise RuntimeError("DuMate 未登录，无法查询官方消耗明细")
    lo, hi = _window_seconds(start, end)
    out: list[dict[str, Any]] = []
    days = max(1, (hi - lo) // 86400)
    done = 0
    with httpx.Client(timeout=httpx.Timeout(10.0)) as client:
        for day in range(lo, hi, 86400):
            page = 1
            while True:
                data = fetch_usage_records(start_ts=day, end_ts=day + 86400,
                                           page=page, limit=2000, timeout=10.0,
                                           client=client, auth=auth)
                if data is None:
                    raise RuntimeError("DuMate 官方消耗明细查询失败，请稍后重试")
                for row in data["records"]:
                    ts = row.get("ts")
                    credit = row.get("points")
                    if not isinstance(ts, (int, float)):
                        continue
                    if not isinstance(credit, (int, float)) or not credit:
                        continue
                    out.append({"ts": float(ts), "credit": abs(float(credit)),
                                "id": "", "model": ""})
                # 按本页条数判断翻完（limit 是上限，不是本页真实条数）。
                if len(data["records"]) < 2000:
                    break
                page += 1
            done += 1
            progress(done, days)
    return out


#: 通道 → 拉取函数。加新通道时**同时**在
#: ``core.credit_claim.ACCOUNTABLE_PROVIDERS`` 里登记，否则对账入口不会列出它。
FETCHERS = {
    "raccoon": fetch_raccoon,
    "trae": fetch_trae,
    "dumate": fetch_dumate,
}
