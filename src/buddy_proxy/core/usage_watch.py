"""本地用量观察：只读指标，不参与请求调度或限流。"""

from collections import defaultdict, deque
from collections.abc import Iterable
import re


_LABEL = re.compile(r"[a-zA-Z0-9_.:-]{1,80}")
_ACCOUNT_LABEL = re.compile(r"[A-Za-z0-9_.:@+\-]{1,80}")


def _label(value) -> str:
    return value if isinstance(value, str) and _LABEL.fullmatch(value) else ""


def _account_label(value) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    return text if _ACCOUNT_LABEL.fullmatch(text) else ""


def _ts_ms(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not (0 < value < 2_000_000_000_000):
        return None
    return int(value)


def _safe_attempts(trace: dict) -> list[dict]:
    attempts = trace.get("attempts")
    if not isinstance(attempts, list):
        return []
    result = []
    for item in attempts[:32]:
        if not isinstance(item, dict):
            continue
        safe = {
            "ts_ms": _ts_ms(item.get("ts_ms")),
            "account": _account_label(item.get("account")),
            "reason": _label(item.get("reason")),
        }
        if any(value not in (None, "") for value in safe.values()):
            result.append(safe)
    return result


def safe_trace(trace: dict) -> dict:
    """只接受上游已脱敏的标识和短标签，不序列化任意对象或自由文本。"""
    count = trace.get("send_count")
    reasons = trace.get("send_reasons")
    return {
        "request_id": _label(trace.get("request_id")),
        "session_hash": _label(trace.get("session_hash")),
        "source": _label(trace.get("source")),
        "send_count": count if type(count) is int and count >= 0 else None,
        "send_reasons": [r for r in reasons[:32] if _label(r)] if isinstance(reasons, list) else [],
        "attempts": _safe_attempts(trace),
        "interrupted": trace.get("interrupted") is True,
    }


def _summary(session_hash: str = "", client: str = "") -> dict:
    return dict(session_hash=session_hash, client=client, requests=0, dispatches=0,
                sends=0, unknown_sends=0, prompt_tokens=0, cached_tokens=0,
                uncached_tokens=0, completion_tokens=0)


class _Window:
    """滑动窗口，只在从阈值下方跨过阈值时告警。"""

    def __init__(self):
        self.events = deque()
        self.total = 0

    def crosses(self, ts, amount, seconds, threshold):
        while self.events and self.events[0][0] <= ts - seconds:
            self.total -= self.events.popleft()[1]
        self.events.append((ts, amount))
        self.total += amount
        return self.total - amount < threshold <= self.total


def aggregate(rows: Iterable[dict]) -> dict:
    """按时间升序消费。换档保留每次调度的用量，仅逻辑请求数去重。"""
    sessions = {}
    totals = _summary()
    alerts = deque(maxlen=100)
    requests = {}
    windows = defaultdict(_Window)

    def alert(ts, scope, message):
        alerts.append(dict(ts=ts, scope=scope, message=message))

    for row in rows:
        if row.get("local_rejection"):
            continue
        ts = row["ts"]
        provider = row.get("provider") or "未知渠道"
        trace = row.get("usage_trace") or {}
        sid = trace.get("session_hash") or ""
        rid = trace.get("request_id")
        sends = trace.get("send_count")
        prompt = max(0, int(row.get("prompt_tokens") or 0))
        cached = min(prompt, max(0, int(row.get("cached_tokens") or 0)))
        completion = max(0, int(row.get("completion_tokens") or 0))
        if sid not in sessions:
            sessions[sid] = _summary(sid, row.get("client") or "")
        session = sessions[sid]
        if row.get("client") and row["client"] != session["client"]:
            session["client"] = "多个客户端" if session["client"] else row["client"]

        # 无 request_id 的旧记录各自算一次；未知发送不猜测为 1。
        first = not rid or rid not in requests
        prev_sends = requests.get(rid, 0)
        known = prev_sends + (sends or 0)
        if rid:
            requests[rid] = known
        for target in (session, totals):
            target["requests"] += first
            target["dispatches"] += 1
            target["sends"] += sends or 0
            target["unknown_sends"] += sends is None
            target["prompt_tokens"] += prompt
            target["cached_tokens"] += cached
            target["uncached_tokens"] += prompt - cached
            target["completion_tokens"] += completion

        if prompt >= 200_000:
            alert(ts, "request", f"{provider} 单次输入 {prompt:,} tokens")
        if prev_sends < 4 <= known:
            alert(ts, "request", f"{provider} 单请求额外发送 {known - 1} 次")
        if sid:
            total = session["prompt_tokens"]
            if total - prompt < 5_000_000 <= total:
                alert(ts, "session", f"会话 {sid} 累计输入 {total:,} tokens")
            if first and windows["session", sid].crosses(ts, 1, 60, 20):
                alert(ts, "session", f"会话 {sid} 1 分钟内请求达到 20 次")
        if prompt:
            for seconds, limit, label in ((60, 3_000_000, "分钟"), (3600, 30_000_000, "小时")):
                window = windows[seconds, provider]
                if window.crosses(ts, prompt, seconds, limit):
                    alert(ts, "provider", f"渠道 {provider} 1 {label}内输入 {window.total:,} tokens")

    ranked = sorted(sessions.values(), key=lambda s: s["prompt_tokens"], reverse=True)
    return dict(sessions=ranked[:100], totals=totals, alerts=list(reversed(alerts)))
