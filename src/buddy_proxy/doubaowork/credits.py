"""豆包工作积分：逐账号剩余积分 + 对话扣减追踪。

背景（Item 49 审计）：
- ``provider.quota()`` 只返回**一个**池级 ``total_remaining_amount``，
  看不出「哪个账号还剩多少积分」；
- 对话响应里 ``usage`` 恒为 0，看不出单次对话扣了多少积分。

本模块只读、不改 ``provider.py`` / ``metrics.py``：

1. **逐账号余额**：对每个账号单独 POST
   ``/alice/commerce/sale/subscription/overview/``（``product_line=membership``）。
   实测 2026-12-27：不同账号返回各自的 ``quota_balance_overview`` —— uid
   ``…254206`` 有 ``total_remaining_amount = 2,826``，uid ``…145003``（订阅版）
   该字段为 null（权益走月度百分比），所以**积分是账号自有的，不是共享池**。
2. **积分历史**：每次查到余额就追加一行
   ``~/.buddy-proxy/doubaowork/credit_history.jsonl``（0600，只存 uid / 时间戳 /
   余额数字 / 来源，不含 cookie），保留最近 :data:`HISTORY_LIMIT` 条。
3. **扣减归因**：增量尾部 ``logs/metrics.jsonl``（记 byte offset，不全量重读），
   取 ``provider == "doubaowork"`` 且 ``status == 200`` 的请求，把相邻两次余额
   差值与这段时间内的调用次数/模型对应起来，给出「最近一次变化」「估算单次对话
   平均消耗」——直接回答「积分怎么扣的」。

任何网络/解析失败都安静降级，不抛给 UI。
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from ..core.paths import state_dir

log = logging.getLogger(__name__)

_SUBDIR = "doubaowork"
HISTORY_NAME = "credit_history.jsonl"
STATE_NAME = "credit_metrics_state.json"

#: 保留最近多少条余额记录（约几十 KB，不会无限长）。
HISTORY_LIMIT = 5000
#: 首次（无 offset）回扫 metrics 的最大字节数：只读尾部约 300 行，避免全量读 11MB。
TAIL_SCAN_BYTES = 64 * 1024
#: metrics.jsonl 里每条 doubaowork 记录保留的字段（account 常为空，照留）。
_REQ_FIELDS = ("ts", "model", "account", "status", "log_id")

_OVERVIEW_PARAMS = {
    "version_code": "20800", "language": "zh", "device_platform": "web",
    "doubao_device_platform": "web", "aid": "497858", "real_aid": "497858",
    "pkg_type": "release_version", "region": "CN", "sys_region": "CN",
    "samantha_web": "1", "web_platform": "browser",
    "use-olympus-account": "1",
}


# ---------------------------------------------------------------------------
# 路径 / 权限
# ---------------------------------------------------------------------------


def _dir() -> pathlib.Path:
    path = state_dir() / _SUBDIR
    try:
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def history_path() -> pathlib.Path:
    """积分历史文件（``~/.buddy-proxy/doubaowork/credit_history.jsonl``）。"""
    return _dir() / HISTORY_NAME


def _state_path() -> pathlib.Path:
    return _dir() / STATE_NAME


def _metrics_path() -> pathlib.Path:
    """``logs/metrics.jsonl``：与 ``--log-file`` 同级目录（见 __main__）。

    服务常以 ``<repo>/logs/buddy-proxy.jsonl`` 启动（``buddy`` 脚本默认），
    所以 metrics 落在 ``<repo>/logs/metrics.jsonl``；也兼容 ``~/.buddy-proxy/logs``
    （state_dir 为默认值时）。优先环境变量，其次找**已存在**的那个，都没有
    则给 state_dir 下的路径（由调用方安静返回空）。
    """
    env = os.environ.get("BUDDY_PROXY_METRICS_FILE")
    if env:
        return pathlib.Path(env).expanduser()
    state_logs = state_dir() / "logs" / "metrics.jsonl"
    package_root = pathlib.Path(__file__).resolve().parents[3]
    candidates = [
        state_logs,
        pathlib.Path.cwd() / "logs" / "metrics.jsonl",
        package_root / "logs" / "metrics.jsonl",
    ]
    for path in candidates:
        if path.exists():
            return path
    return state_logs


# ---------------------------------------------------------------------------
# 数值解析
# ---------------------------------------------------------------------------


def _num(value: Any) -> float | None:
    """``"2,826"`` / ``200`` → float；空/不可解析 → None。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).replace(",", "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# 上游 overview → 解析
# ---------------------------------------------------------------------------


def parse_overview(inner: dict[str, Any]) -> dict[str, Any]:
    """上游 ``data`` → 余额/会员/窗口信息（纯函数，方便单测）。

    - ``remaining``：``quota_balance_overview.total_remaining_amount``，
      没有时退到 ``quota_remaining_amount``（summary 接口也有），再没有则
      用 ``incentive_quota_entitlements`` 的 total-used 求和（2026-12-27
      实测 2850-24=2826 与 overview 一致）。
    - ``overview``：``quota_balance_overview`` 原样（含 top_items 明细）。
    - ``subscription``：当前订阅 display + 结束时间（会员/套餐信息）。
    - ``window``：``incentive_quota_section.window_limit_groups`` 首个窗口。
    """
    if not isinstance(inner, dict):
        return {}
    qbo = inner.get("quota_balance_overview")
    qbo = qbo if isinstance(qbo, dict) else None
    remaining = _num((qbo or {}).get("total_remaining_amount"))
    if remaining is None:
        remaining = _num(inner.get("quota_remaining_amount"))
    if remaining is None:
        remaining = _entitlement_remaining(inner.get("incentive_quota_entitlements"))

    sub = inner.get("current_subscription")
    subscription = None
    if isinstance(sub, dict):
        display = sub.get("display") if isinstance(sub.get("display"), dict) else {}
        subscription = {
            "product_name": str(display.get("product_name") or ""),
            "short_name": str(display.get("short_name") or ""),
            "sku_key": str(sub.get("sku_key") or ""),
            "status": sub.get("status"),
            "end_time": sub.get("end_time") or None,
            "active": bool((inner.get("member_info") or {}).get("hasActiveSubscription"))
            if isinstance(inner.get("member_info"), dict) else None,
        }

    window = None
    inc = inner.get("incentive_quota_section")
    if isinstance(inc, dict):
        groups = inc.get("window_limit_groups")
        if isinstance(groups, list) and groups:
            first = groups[0] if isinstance(groups[0], dict) else {}
            limits = first.get("window_limits")
            lim = limits[0] if isinstance(limits, list) and limits and isinstance(limits[0], dict) else {}
            window = {
                "feature_group": str(first.get("feature_group_name") or first.get("feature_group") or ""),
                "total_amount": _num(lim.get("total_amount")),
                "used_amount": _num(lim.get("used_amount")),
                "used_percent": lim.get("used_percent"),
                "end_time": lim.get("end_time") or None,
            }

    out: dict[str, Any] = {}
    if remaining is not None:
        out["remaining"] = remaining
    if qbo is not None:
        out["overview"] = qbo
    if subscription is not None:
        out["subscription"] = subscription
    if window is not None:
        out["window"] = window
    return out


def _entitlement_remaining(entitlements: Any) -> float | None:
    """活动赠送额度逐项 total-used 求和（overview 没给 total_remaining 时的兜底）。"""
    if not isinstance(entitlements, list) or not entitlements:
        return None
    total = 0.0
    used = 0.0
    seen = False
    for ent in entitlements:
        if not isinstance(ent, dict):
            continue
        t = _num(ent.get("total_amount"))
        u = _num(ent.get("used_amount"))
        if t is None:
            continue
        seen = True
        total += t
        used += u or 0.0
    if not seen:
        return None
    return total - used


# ---------------------------------------------------------------------------
# 纯 HTTP：逐账号查 overview
# ---------------------------------------------------------------------------


def fetch_overview(acc: Any, timeout: float = 20.0) -> dict[str, Any] | None:
    """用该账号自己的 cookie 调 overview，返回解析后的 dict；失败 None。

    不打印 cookie；只读。
    """
    from .client import make_client

    client = make_client(acc, timeout=timeout)
    url = f"{client.base_url}/alice/commerce/sale/subscription/overview/?" + urllib.parse.urlencode(_OVERVIEW_PARAMS)
    req = urllib.request.Request(
        url,
        data=json.dumps({"product_line": "membership"}).encode("utf-8"),
        headers=client.headers(accept="application/json, text/plain, */*"),
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
    except (urllib.error.URLError, ValueError, OSError) as exc:
        log.info("doubaowork credits overview failed uid=%s: %s", acc.uid[-6:], type(exc).__name__)
        return None
    if not isinstance(data, dict):
        return None
    code = str(data.get("code") or "")
    if code and code != "0":
        return None
    inner = data.get("data")
    if not isinstance(inner, dict):
        return None
    return parse_overview(inner)


# ---------------------------------------------------------------------------
# 积分历史（jsonl 追加 + 上限裁剪 + 读取）
# ---------------------------------------------------------------------------


def record_credit(uid: str, remaining: float, *, source: str = "overview", ts: float | None = None) -> dict[str, Any]:
    """追加一条余额记录（0600）；超过 :data:`HISTORY_LIMIT` 时裁剪。"""
    entry = {
        "uid": uid,
        "ts": float(ts if ts is not None else time.time()),
        "remaining": float(remaining),
        "source": source,
    }
    path = history_path()
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        os.chmod(path, 0o600)
    except OSError:
        return entry
    _trim_history(path)
    return entry


def _trim_history(path: pathlib.Path) -> None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    if len(lines) <= HISTORY_LIMIT:
        return
    keep = lines[-HISTORY_LIMIT:]
    try:
        tmp = path.with_suffix(".jsonl.tmp")
        tmp.write_text("\n".join(keep) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        pass


def read_history(limit: int | None = None) -> list[dict[str, Any]]:
    """读积分历史（按时间升序）。坏行跳过。"""
    path = history_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("uid") and item.get("remaining") is not None:
            out.append(item)
    return out[-limit:] if limit else out


# ---------------------------------------------------------------------------
# metrics 增量 tail（byte offset 持久化）
# ---------------------------------------------------------------------------


def _load_metrics_state() -> dict[str, Any]:
    try:
        raw = json.loads(_state_path().read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return raw
    except (OSError, ValueError):
        pass
    return {}


def _save_metrics_state(state: dict[str, Any]) -> None:
    try:
        path = _state_path()
        path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.chmod(path, 0o600)
    except OSError:
        pass


def _parse_req_line(line: str) -> dict[str, Any] | None:
    line = line.strip()
    if not line:
        return None
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    if not isinstance(obj, dict) or obj.get("provider") != "doubaowork":
        return None
    if obj.get("status") != 200:
        return None
    return {k: obj.get(k) for k in _REQ_FIELDS}


def read_metrics_requests(metrics_path: pathlib.Path | None = None) -> list[dict[str, Any]]:
    """增量读 metrics.jsonl 尾部 → 新增的 doubaowork 200 请求列表（升序）。

    第一次（无 offset）只回扫末尾 :data:`TAIL_SCAN_BYTES`；之后从上次
    offset 继续。文件变短（轮转/归档）时重新按尾部处理。offset 存在
    ``credit_metrics_state.json``，避免每次全量读 11MB。
    """
    path = metrics_path or _metrics_path()
    state = _load_metrics_state()
    offset = int(state.get("offset") or 0)
    try:
        size = path.stat().st_size
    except OSError:
        return []

    reqs: list[dict[str, Any]] = []
    if offset == 0:
        # 首次：只回扫最近 TAIL_SCAN_BYTES（不读 11MB 全量），走完直接到 EOF。
        start = max(0, size - TAIL_SCAN_BYTES)
        try:
            with open(path, "rb") as fh:
                fh.seek(start)
                chunk = fh.read()
        except OSError:
            return []
        # 起点落在半行上：丢掉第一段残行（只有 start 不是文件头时才会这样）。
        if start > 0:
            first_nl = chunk.find(b"\n")
            chunk = chunk[first_nl + 1:] if first_nl >= 0 else b""
        text = chunk.decode("utf-8", "replace")
        _save_metrics_state({"offset": size})
    else:
        start = offset if offset <= size else 0
        try:
            with open(path, "rb") as fh:
                fh.seek(start)
                chunk = fh.read()
        except OSError:
            return []
        if start == size:
            return []
        # 增量：只消费完整行，末尾不足一行的留给下次。
        end = chunk.rfind(b"\n")
        if end < 0:
            return []
        text = chunk[: end + 1].decode("utf-8", "replace")
        _save_metrics_state({"offset": start + end + 1})

    reqs: list[dict[str, Any]] = []
    for line in text.splitlines():
        req = _parse_req_line(line)
        if req is not None:
            reqs.append(req)
    return reqs


# ---------------------------------------------------------------------------
# 扣减归因：余额差值 ↔ 这段时间内的调用
# ---------------------------------------------------------------------------


def compute_deltas(history: list[dict[str, Any]], reqs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """相邻余额 diff + 这段之间的调用次数/模型（按 uid 分组）。

    - 返回每段：``{uid, from_ts, to_ts, from, to, delta, calls, models}``；
    - 只统计 ``to_ts - 7200 <= ts <= to_ts + 60`` 的请求，避免把无关窗口算进来；
    - ``delta`` 负 = 扣减，正 = 赠送/签到到账。
    """
    by_uid: dict[str, list[dict[str, Any]]] = {}
    for entry in history:
        uid = str(entry.get("uid") or "")
        if uid:
            by_uid.setdefault(uid, []).append(entry)

    out: list[dict[str, Any]] = []
    for uid, entries in by_uid.items():
        entries.sort(key=lambda e: float(e.get("ts") or 0))
        for prev, cur in zip(entries, entries[1:]):
            fts, tts = float(prev["ts"]), float(cur["ts"])
            window = [r for r in reqs if fts - 60 <= float(r.get("ts") or 0) <= tts + 60]
            models: dict[str, int] = {}
            for r in window:
                m = str(r.get("model") or "?")
                models[m] = models.get(m, 0) + 1
            out.append({
                "uid": uid,
                "from_ts": fts, "to_ts": tts,
                "from": float(prev["remaining"]), "to": float(cur["remaining"]),
                "delta": float(cur["remaining"]) - float(prev["remaining"]),
                "calls": len(window),
                "models": models,
            })
    out.sort(key=lambda d: d["to_ts"], reverse=True)
    return out


def summarize(history: list[dict[str, Any]], reqs: list[dict[str, Any]]) -> dict[str, Any]:
    """聚合给 UI 的统计：每 uid 最新余额 / 最近变动 / 估算单次消耗。"""
    by_uid: dict[str, list[dict[str, Any]]] = {}
    for entry in history:
        uid = str(entry.get("uid") or "")
        if uid:
            by_uid.setdefault(uid, []).append(entry)
    deltas = compute_deltas(history, reqs)

    per_uid: dict[str, Any] = {}
    for uid, entries in by_uid.items():
        entries.sort(key=lambda e: float(e.get("ts") or 0))
        latest = entries[-1]
        mine = [d for d in deltas if d["uid"] == uid]
        drop = [d for d in mine if d["delta"] < 0]
        drop_sum = sum(-d["delta"] for d in drop)
        drop_calls = sum(d["calls"] for d in drop if d["calls"] > 0)
        per_uid[uid] = {
            "remaining": float(latest["remaining"]),
            "updated_at": float(latest["ts"]),
            "last_delta": mine[0]["delta"] if mine else None,
            "last_delta_at": mine[0]["to_ts"] if mine else None,
            "recent_deltas": [
                {"ts": d["to_ts"], "delta": d["delta"], "calls": d["calls"]}
                for d in mine[:10]
            ],
            "consumed_since_track": drop_sum,
            "avg_per_call": round(drop_sum / drop_calls, 1) if drop_calls else None,
        }

    recent_requests = sorted(reqs, key=lambda r: float(r.get("ts") or 0), reverse=True)[:20]
    return {
        "accounts": per_uid,
        "deltas": deltas[:50],
        "recent_requests": recent_requests,
        "request_count": len(reqs),
        # 「估算单次消耗」不是上游逐次回执：并发/失败/刷新间隔不一致时会有偏差。
        "estimate_note": "估算口径：余额差值 ÷ 区间内 status==200 的 doubaowork 调用次数；非上游逐次账单",
    }


# ---------------------------------------------------------------------------
# 总入口：刷新（逐账号查 overview + 写历史）& 读取缓存
# ---------------------------------------------------------------------------


def refresh(accounts: list[Any] | None = None) -> dict[str, Any]:
    """逐账号拉 overview，写历史；返回每账号最新余额 + 解析出的会员/窗口信息。"""
    from . import credentials

    accts = accounts if accounts is not None else credentials.list_accounts()
    now = time.time()
    result: dict[str, Any] = {}
    for acc in accts:
        entry: dict[str, Any] = {
            "status": "ok",
            "remaining": None,
            "updated_at": now,
            "subscription": None,
            "window": None,
            "overview": None,
        }
        if acc.disabled:
            entry["status"] = "login_required" if acc.disabled_reason == "login_required" else (acc.disabled_reason or "disabled")
            result[acc.uid] = entry
            continue
        parsed = fetch_overview(acc)
        if parsed is None:
            entry["status"] = "login_required"
            result[acc.uid] = entry
            continue
        entry.update(parsed)
        if parsed.get("remaining") is not None:
            record_credit(acc.uid, parsed["remaining"], source="overview", ts=now)
        result[acc.uid] = entry
    return {"fetched_at": now, "accounts": result}


def snapshot(*, refresh_upstream: bool = False) -> dict[str, Any]:
    """给 UI 的完整快照：账号池元数据 + 逐账号余额/变动 + 扣减统计。

    ``refresh_upstream=False`` 时不打上游：用历史里最后一条余额；
    永远增量读一次 metrics，保证「最近扣减」是最新的。
    """
    from . import credentials

    history = read_history()
    latest_by_uid: dict[str, dict[str, Any]] = {}
    for entry in history:
        uid = str(entry.get("uid") or "")
        if not uid:
            continue
        cur = latest_by_uid.get(uid)
        if cur is None or float(entry.get("ts") or 0) >= float(cur.get("ts") or 0):
            latest_by_uid[uid] = entry

    live: dict[str, Any] = {}
    if refresh_upstream:
        live = refresh().get("accounts") or {}

    reqs = read_metrics_requests()
    stats = summarize(history, reqs)

    accounts: list[dict[str, Any]] = []
    for i, acc in enumerate(credentials.list_accounts()):
        uid = acc.uid
        hist = stats["accounts"].get(uid) or {}
        live_entry = live.get(uid) or {}
        last = latest_by_uid.get(uid) or {}
        remaining = live_entry.get("remaining")
        if remaining is None:
            remaining = hist.get("remaining", last.get("remaining"))
        updated_at = live_entry.get("updated_at") or hist.get("updated_at") or last.get("ts")
        if live_entry.get("status"):
            status = live_entry["status"]
        elif acc.disabled:
            status = "login_required" if acc.disabled_reason == "login_required" else (acc.disabled_reason or "disabled")
        elif remaining is not None:
            status = "ok"
        else:
            status = "unknown"
        accounts.append({
            "uid": uid,
            "id": acc.uid,
            "alias": acc.alias or "",
            "nickname": acc.nickname or "",
            "name": acc.display_name,
            "index": i + 1,
            "disabled": acc.disabled,
            "reason": acc.disabled_reason or "",
            "status": status,
            "remaining": remaining,
            "updated_at": updated_at,
            "last_delta": hist.get("last_delta"),
            "last_delta_at": hist.get("last_delta_at"),
            "recent_deltas": hist.get("recent_deltas") or [],
            "consumed_since_track": hist.get("consumed_since_track", 0),
            "avg_per_call": hist.get("avg_per_call"),
            "subscription": live_entry.get("subscription"),
            "window": live_entry.get("window"),
        })

    total = sum(a["remaining"] for a in accounts if a.get("remaining") is not None) or None
    return {
        "accounts": accounts,
        "total_remaining": total,
        "deltas": stats["deltas"],
        "recent_requests": stats["recent_requests"],
        "request_count": stats["request_count"],
        "history_count": len(history),
        "estimate_note": stats.get("estimate_note") or "",
        "refreshed": bool(refresh_upstream),
        "fetched_at": time.time(),
    }
