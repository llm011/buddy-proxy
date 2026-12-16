"""逻辑请求跨换档共享 ID，实际模型发送次数只属于当前一次调度。"""
from __future__ import annotations

import hashlib
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar

from .load_balance import current_session_key
from .metrics_protocol import ACCOUNT_META

_request: ContextVar[tuple[str, str] | None] = ContextVar("usage_request", default=None)
_active: ContextVar[SendTrace | None] = ContextVar("usage_dispatch", default=None)

# 只有全部模型路径都埋点的渠道才能断言「未发出」。动态中继等有发送时才知道次数。
_COVERED = frozenset({
    "minimax", "minimax-code", "raccoon", "codebuddy", "deepseek", "ark", "yuntoken",
    "zcode", "zcode-start", "glm", "kimi", "qoder", "gemini-cli", "aistudio", "mimo",
    "copilot", "joycode", "qwenpc", "dumate", "antigravity", "codearts", "comate",
})


def session_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()[:16] if key else ""


@contextmanager
def request_scope(source: str = "client"):
    token = _request.set((uuid.uuid4().hex, source))
    try:
        yield
    finally:
        _request.reset(token)


class SendTrace:
    def __init__(self, provider: str):
        self.request_id, self.source = _request.get() or (uuid.uuid4().hex, "background")
        self.session_hash = session_hash(current_session_key())
        self.count = 0 if provider in _COVERED else None
        self.reasons: list[str] = []
        self.attempts: list[dict] = []
        self.last_account = ""

    @contextmanager
    def activate(self):
        token = _active.set(self)
        try:
            yield
        finally:
            _active.reset(token)

    def snapshot(self, *, interrupted: bool = False) -> dict:
        return dict(request_id=self.request_id, session_hash=self.session_hash,
                    send_count=self.count, send_reasons=self.reasons.copy(),
                    attempts=[dict(item) for item in self.attempts],
                    source=self.source, interrupted=interrupted)


def note_send(account: str = "") -> None:
    """在模型请求构造完成后、交给传输层之前调用；不接收 URL、headers 或正文。"""
    trace = _active.get()
    if trace is None:
        return
    account = account or (ACCOUNT_META.get() or {}).get("account", "")
    reason = "initial"
    if trace.count:
        changed = account and trace.last_account and account != trace.last_account
        reason = "account_switch" if changed else "retry"
    trace.last_account = account
    trace.count = (trace.count or 0) + 1
    if len(trace.reasons) < 32:
        trace.reasons.append(reason)
    if len(trace.attempts) < 32:
        # 只保留排障需要的坐标；不记录 URL、请求体或响应。ts_ms 让前端能按秒展示，
        # 同秒多次发送仍保留顺序和账号/原因。
        trace.attempts.append({
            "ts_ms": int(time.time() * 1000),
            "account": account or "",
            "reason": reason,
        })
