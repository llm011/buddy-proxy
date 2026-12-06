"""请求日志的逐笔对账结果（与原始 JSONL 分离的持久化覆盖层）。

原始 metrics 是追加写的审计记录，不能为了修正展示值整段重写。这里只保存
「某一条日志 ↔ 某一笔官方消耗」的严格匹配结果，读取日志时再合并。

行标识必须**跨重启稳定**（对账发生在查询之后，下一轮才读得到覆盖层）：

- 新行带 ``log_id``（``record()`` 写入的 uuid4）；
- 旧行没有，用「内容指纹 + 同内容序号」现场派生。指纹**根植于本行内容**
  （ts 带微秒），不含文件路径/inode——跨天归档改名、同名归档合并后结果仍能
  对上；只剔除对账相关字段，否则对完账再读会重新派生出一个新 key。
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import re
import threading
from typing import Any

from .account_store import FileLock, atomic_write_json, read_json_dict

_LOCK = threading.Lock()
_LOG_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_OVERLAY_FIELDS = frozenset({
    "log_id", "credit", "credit_estimated", "credit_source",
    "reconciled", "reconciled_at", "reconcile_official_ts", "reconcile_guessed",
})


def overlay_path(log_path: pathlib.Path) -> pathlib.Path:
    return log_path.with_name(log_path.name + ".reconciliation.json")


def job_path(log_path: pathlib.Path) -> pathlib.Path:
    return log_path.with_name(log_path.name + ".reconciliation-job.json")


def _fingerprint(row: dict[str, Any]) -> str:
    raw = {k: v for k, v in row.items() if k not in _OVERLAY_FIELDS}
    text = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "legacy:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def identify(rows: list[dict[str, Any]]) -> None:
    """给旧行补稳定标识；已有 uuid 的新行原样不动。

    序号写进 key 而不是行内新字段：否则下一轮回读会生成另一个指纹，
    同一行永远对不上自己。
    """
    ordinals: dict[str, int] = {}
    for row in rows:
        log_id = row.get("log_id")
        if isinstance(log_id, str) and _LOG_ID_RE.fullmatch(log_id):
            continue
        fingerprint = _fingerprint(row)
        ordinal = ordinals.get(fingerprint, 0)
        ordinals[fingerprint] = ordinal + 1
        row["log_id"] = f"{fingerprint}:{ordinal}"


def load(log_path: pathlib.Path | None) -> dict[str, dict[str, Any]]:
    if log_path is None:
        return {}
    data = read_json_dict(overlay_path(log_path))
    rows = data.get("rows")
    if not isinstance(rows, dict):
        return {}
    return {k: v for k, v in rows.items() if isinstance(k, str) and isinstance(v, dict)}


def apply(rows: list[dict[str, Any]], log_path: pathlib.Path | None) -> None:
    """在日期过滤、合计与分页**之前**合并，保证列表和合计看到同一个值。"""
    if log_path is None:
        return
    identify(rows)
    saved = load(log_path)
    if not saved:
        return
    for row in rows:
        match = saved.get(str(row.get("log_id") or ""))
        if match is None:
            continue
        value = match.get("credit")
        official_ts = match.get("official_ts")
        # 缺官方流水时间的条目不算对账值：损坏/半写的覆盖层不得把估算值
        # 默默升级成「准确」。
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if isinstance(official_ts, bool) or not isinstance(official_ts, (int, float)):
            continue
        row.update({
            "credit": float(value), "credit_estimated": False,
            "credit_source": str(match.get("source") or "official_usage_record"),
            "reconciled": True, "reconciled_at": match.get("reconciled_at"),
            # 同秒多笔时按积分挑的那笔不是实测匹配，前端要能区分出来。
            "reconcile_guessed": bool(match.get("guessed")),
            "reconcile_official_ts": float(official_ts),
        })


def save_matches(log_path: pathlib.Path,
                 matches: list[tuple[dict[str, Any], float, float, str, bool]]) -> int:
    """原子保存本轮匹配；本轮没碰到的旧结果保留（不误删历史对账）。

    匹配项带 ``guessed`` 标记（同秒多笔时按积分挑的），必须一起落盘：界面上
    「精确匹配」和「猜的」是两种可信度，丢掉这个标记就等于把猜测当实测。
    """
    import time

    path = overlay_path(log_path)
    with _LOCK, FileLock(path.with_suffix(".lock")):
        rows = load(log_path)
        now = time.time()
        for row, credit, official_ts, source, guessed in matches:
            identify([row])
            rows[str(row["log_id"])] = {
                "credit": float(credit), "official_ts": float(official_ts),
                "source": source, "guessed": bool(guessed), "reconciled_at": now,
            }
        atomic_write_json(path, {"version": 1, "rows": rows})
    return len(matches)
