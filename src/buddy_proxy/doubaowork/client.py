"""豆包工作 **纯 HTTP 直连** 客户端（stdlib ``urllib``，不依赖 CDP/浏览器）。

能力：
- ``brief_list``：拉豆包工作当前模型菜单（``model_item_key`` 等）；
- ``chat_stream``：POST ``/chat/completion`` 并按 SSE 增量吐出文本/思考事件；
- 错误分类：``login_required``（401 / ``x-tt-flow-login: 0`` / 登录失效错误码）、
  ``rate_limited``（429 / 容量错误码）、``risk_control``（验证码/风控）；
- 多账号轮换：``client_for_pool`` 在失效/限流时切下一个可用账号（不串会话）。

实测（2026-12-27）：携带登录 Cookie 直接 POST 即可，**不需要 a_bogus / msToken
签名**；服务端 SSE 首字节可能较慢（几十秒），读超时要给足。
"""

from __future__ import annotations

import json
import logging
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Iterator

from . import credentials as cred_mod
from .protocol import (
    CLI_USER_AGENT,
    DEFAULT_BOT_ID,
    CompletionRequest,
    SseParser,
    build_brief_list_query,
    build_payload,
    build_query_params,
    estimate_tokens as protocol_estimate_tokens,
)
from ..doubaowork import credentials as _creds  # noqa: F401  (re-export for tests)

log = logging.getLogger(__name__)

BASE_URL = "https://www.doubao.com"
COMPLETION_PATH = "/chat/completion"
BRIEF_LIST_PATH = "/alice/slot/action_bar_v3/brief_list"
#: 完整模型菜单（豆包工作桌面端模型选择器实际调用的接口）。
MODE_MODEL_MENU_PATH = "/alice/slot/mode_model/menu"
#: 桌面端菜单的 ``aid``：官方 CLI 默认的 ``1072024`` 只返回 11~12 项精简菜单且
#: **没有** ``multiplier``（倍率）；``1044603`` 才返回完整 23 项带倍率菜单。
MODE_MODEL_MENU_AID = "1044603"

#: 登录失效错误码（十进制，官方 CLI 同款集合）。
LOGIN_REQUIRED_CODES = {
    "710012001", "710012006", "710012020", "712012001", "710022013", "710022022",
}
#: 容量/限流错误码。
RATE_LIMIT_CODES = {"710022004", "710012007"}
_RISK_PATTERN = ("验证码", "风控", "verify", "captcha", "too many", "shark_admin")
_RATE_PATTERN = ("访问频繁", "请求频繁", "操作频繁", "过于频繁", "稍后重试", "rate limit", "too many")


def usage_estimate(prompt_text: str, parser: Any) -> dict[str, int]:
    """本地估算 token 用量（上游 SSE 不返回 usage）：字符 rune 数 / 1.7。

    统一走 :func:`protocol.estimate_tokens`，与 provider 层同一口径（避免两边公式漂移）。
    """
    content = getattr(parser, "content", "") or ""
    reasoning = getattr(parser, "reasoning_content", "") or ""
    prompt_tokens = protocol_estimate_tokens(prompt_text)
    completion_tokens = protocol_estimate_tokens(content + reasoning)
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }


class DoubaoWorkError(Exception):
    """豆包工作纯 HTTP 错误（``kind``：login_required / rate_limited / http / stream / unknown）。"""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "unknown",
        status: int = 0,
        code: str = "",
        retryable: bool = False,
        retry_after: float = 0.0,
    ):
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.code = code
        self.retryable = retryable
        self.retry_after = retry_after


def _classify_error(status: int, code: str, message: str) -> tuple[str, bool]:
    """→ (kind, retryable)。"""
    text = f"{code} {message}".lower()
    if status == 401 or code in LOGIN_REQUIRED_CODES:
        return "login_required", False
    if any(p in text for p in ("登录过期", "登录失效", "未登录", "请重新登录", "login invalid", "login expired", "not login")):
        return "login_required", False
    if status == 429 or code in RATE_LIMIT_CODES:
        return "rate_limited", True
    if any(p in text for p in _RISK_PATTERN):
        return "risk_control", False
    if any(p in text for p in _RATE_PATTERN):
        return "rate_limited", True
    if status == 403:
        return "permission_denied", False
    if status >= 500:
        return "http", True
    return "http", status in (408, 425)


def _is_login_expired_headers(headers: Any) -> bool:
    """官方客户端判据：``x-tt-flow-login`` / ``x-tt-agw-login`` 为 ``"0"``。"""
    try:
        for name in ("x-tt-flow-login", "x-tt-agw-login"):
            value = headers.get(name)
            if value is not None and str(value).strip() == "0":
                return True
    except Exception:  # noqa: BLE001
        pass
    return False


@dataclass
class AccountState:
    """会话内账号状态（冷却等运行态，不落盘）。"""

    uid: str
    cooldown_until: float = 0.0
    failures: int = 0
    last_error: str = ""


@dataclass
class DoubaoWorkClient:
    """一次性请求客户端（一个账号）。

    ``timeout`` 是套接字读超时；``/chat/completion`` 首字节可能几十秒，默认 120s。
    """

    account: cred_mod.Account
    timeout: float = 120.0
    #: 最近一次流的解析器（``iter_events`` 结束时写入）。
    _parser: Any = None
    conversation_id: str = ""
    base_url: str = BASE_URL
    user_agent: str = CLI_USER_AGENT
    bot_id: str = DEFAULT_BOT_ID
    workspace: str = "/tmp"
    os_name: str = "mac"
    os_version: str = ""
    os_arch: str = "arm64"

    # ------------------------------------------------------------------
    # 请求头 / URL
    # ------------------------------------------------------------------

    def headers(self, *, accept: str = "text/event-stream") -> dict[str, str]:
        return {
            "content-type": "application/json",
            "accept": accept,
            "agw-js-conv": "str",
            "user-agent": self.user_agent,
            "cookie": self.account.cookie_header(),
        }

    def _query(self, *, for_chat: bool = True) -> str:
        params = (
            build_query_params(
                self.account.device_id,
                os_name=self.os_name,
                os_version=self.os_version,
                os_arch=self.os_arch,
            )
            if for_chat
            else build_brief_list_query(
                self.account.device_id,
                os_name=self.os_name,
                os_version=self.os_version,
                os_arch=self.os_arch,
            )
        )
        return urllib.parse.urlencode(params)

    def _open(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        for_chat: bool = True,
        accept: str = "text/event-stream",
        query: str | None = None,
    ) -> Any:
        query = self._query(for_chat=for_chat) if query is None else query
        url = f"{self.base_url}{path}?{query}"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=body, headers=self.headers(accept=accept), method="POST"
        )
        try:
            return urllib.request.urlopen(req, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read()[:500].decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                pass
            kind, retryable = _classify_error(exc.code, "", detail)
            if _is_login_expired_headers(exc.headers):
                kind, retryable = "login_required", False
            raise DoubaoWorkError(
                f"豆包工作接口 HTTP {exc.code}: {detail[:200]}",
                kind=kind, status=exc.code, retryable=retryable,
            ) from exc
        except (socket.timeout, TimeoutError) as exc:
            raise DoubaoWorkError(
                f"豆包工作接口超时（{round(self.timeout, 1)}s）", kind="timeout", retryable=True
            ) from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, (socket.timeout, TimeoutError)):
                raise DoubaoWorkError("豆包工作接口超时", kind="timeout", retryable=True) from exc
            raise DoubaoWorkError(
                f"豆包工作接口连接失败: {reason}", kind="network", retryable=True
            ) from exc

    # ------------------------------------------------------------------
    # 模型目录
    # ------------------------------------------------------------------

    def fetch_brief_list(self) -> dict[str, Any]:
        """拉模型菜单（``brief_list``）。失败抛 :class:`DoubaoWorkError`。"""
        return self._fetch_json(
            BRIEF_LIST_PATH,
            {"bot_id": self.bot_id, "language_code": "en"},
            for_chat=False,
            label="brief_list",
        )

    def fetch_model_menu(self) -> dict[str, Any]:
        """拉豆包工作**完整模型菜单**（``POST /alice/slot/mode_model/menu``）。

        与桌面端模型选择器同款请求：body ``{"page_scene":"web_conversation"}``，
        query 的 ``aid`` 用 :data:`MODE_MODEL_MENU_AID`（``1044603``）——只有它
        才返回完整 23 项带 ``multiplier``（倍率）/ ``tag_list`` / ``reasoning_effort_config``
        的菜单；用官方 CLI 默认的 ``aid=1072024`` 只返回 11~12 项精简菜单。
        纯 HTTP（带登录 Cookie）即可，不需要 ``a_bogus`` / ``msToken``。
        """
        params = build_brief_list_query(
            self.account.device_id,
            os_name=self.os_name,
            os_version=self.os_version,
            os_arch=self.os_arch,
        )
        params["aid"] = MODE_MODEL_MENU_AID
        return self._fetch_json(
            MODE_MODEL_MENU_PATH,
            {"page_scene": "web_conversation"},
            query=self._encode(params),
            label="mode_model/menu",
        )

    def _fetch_json(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        for_chat: bool = True,
        query: str | None = None,
        label: str = "",
    ) -> dict[str, Any]:
        """POST 一个 JSON 接口：登录态判定 + 业务码分类（``brief_list`` / 菜单共用）。"""
        resp = self._open(
            path, payload, for_chat=for_chat, accept="application/json, text/plain, */*", query=query,
        )
        try:
            raw = resp.read()
        finally:
            resp.close()
        if _is_login_expired_headers(getattr(resp, "headers", None)):
            raise DoubaoWorkError("豆包工作登录已失效（响应头）", kind="login_required")
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise DoubaoWorkError(f"{label or path} 返回非 JSON", kind="http") from exc
        code = str(data.get("code") or "")
        if code and code != "0":
            kind, retryable = _classify_error(200, code, str(data.get("msg") or ""))
            raise DoubaoWorkError(
                f"{label or path} 业务错误 {code}: {data.get('msg')}",
                kind=kind, code=code, retryable=retryable,
            )
        return data

    @staticmethod
    def _encode(params: dict[str, Any]) -> str:
        return urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})

    # ------------------------------------------------------------------
    # 对话
    # ------------------------------------------------------------------

    def build_request(
        self,
        *,
        text: str,
        model_item_key: str,
        item_id: str = "10001",
        mode_id: str = "3",
        reasoning_effort: int = 4,
        conversation_id: str = "",  # 已废弃：纯模型无会话模式，忽略（保留签名兼容）
        model_extra_params: dict[str, Any] | None = None,
        memory_profile_key: str = "",
    ) -> dict[str, Any]:
        del conversation_id  # 无会话模式：绝不向上游传非空 conversation_id
        req = CompletionRequest(
            text=text,
            model_item_key=model_item_key,
            item_id=item_id,
            mode_id=mode_id,
            reasoning_effort=reasoning_effort,
            conversation_id="",
            bot_id=self.bot_id,
            device_id=self.account.device_id,
            workspace=self.workspace,
            model_extra_params=dict(model_extra_params or {}),
            memory_profile_key=memory_profile_key,
        )
        return build_payload(req)

    def open_completion(self, payload: dict[str, Any]) -> Any:
        """打开 ``/chat/completion`` SSE 响应（返回 urlopen 响应对象）。"""
        resp = self._open(COMPLETION_PATH, payload, for_chat=True, accept="text/event-stream")
        if _is_login_expired_headers(getattr(resp, "headers", None)):
            resp.close()
            raise DoubaoWorkError("豆包工作登录已失效（x-tt-flow-login=0）", kind="login_required")
        return resp

    def iter_events(self, resp: Any) -> Iterator[Any]:
        """逐事件读取 SSE（yield :class:`SseEvent`；流内错误抛 :class:`DoubaoWorkError`）。

        解析状态挂在本实例的 ``self._parser`` 上：``conversation_id`` / ``content``
        在流读完后可直接取。
        """
        parser = SseParser()
        self._parser = parser
        self.conversation_id = ""
        # 非 SSE 响应（登录失效的 JSON 错误等）：Content-Type 不是 text/event-stream
        # 时读整段按 JSON 错误分类，避免静默得到空文本。
        content_type = ""
        try:
            content_type = str(resp.headers.get("content-type") or "").lower()
        except Exception:  # noqa: BLE001
            content_type = ""
        if content_type and "text/event-stream" not in content_type:
            try:
                raw = resp.read().decode("utf-8", "replace")
            except Exception as exc:  # noqa: BLE001
                raise DoubaoWorkError(f"豆包工作响应读取失败: {type(exc).__name__}", kind="network", retryable=True) from exc
            finally:
                try:
                    resp.close()
                except Exception:  # noqa: BLE001
                    pass
            self._raise_json_error(raw)
            return
        try:
            while True:
                try:
                    line = resp.readline()
                except (socket.timeout, TimeoutError) as exc:
                    raise DoubaoWorkError("豆包工作 SSE 读取超时", kind="timeout", retryable=True) from exc
                if not line:
                    break
                for ev in parser.feed(line.decode("utf-8", "replace")):
                    self._raise_for_stream_error(parser, ev)
                    yield ev
                    if parser.finished and parser.end_type >= 3:
                        # end_type=3（ReplyFinish）：整个回复已结束，上游有时会继续
                        # 保持长连发心跳，这里主动收尾不再等 EOF。
                        return
            for ev in parser.close():
                self._raise_for_stream_error(parser, ev)
                yield ev
        finally:
            # 无会话模式：上游 ack 回的 "0" 归一化为 ""
            cid = parser.conversation_id
            self.conversation_id = "" if cid in ("", "0") else cid
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _raise_json_error(raw: str) -> None:
        """非 SSE 响应体（通常是 ``{code, msg, error}``）→ 按错误分类抛出。"""
        raw = (raw or "").strip()
        if not raw:
            raise DoubaoWorkError("豆包工作返回了空响应", kind="http", retryable=True)
        try:
            data = json.loads(raw)
        except ValueError:
            raise DoubaoWorkError(f"豆包工作返回了非 SSE 内容: {raw[:120]}", kind="http") from None
        if isinstance(data, dict):
            code = str(data.get("code") or (data.get("error") or {}).get("code") or "")
            message = str(data.get("msg") or data.get("message") or (data.get("error") or {}).get("message") or "")
            kind, retryable = _classify_error(200, code, message)
            raise DoubaoWorkError(
                f"豆包工作接口错误 {code}: {message}" if code else f"豆包工作接口错误: {message}",
                kind=kind, code=code, retryable=retryable,
            )
        raise DoubaoWorkError("豆包工作返回了无法识别的响应", kind="http")

    def _raise_for_stream_error(self, parser: SseParser, ev: Any) -> None:
        if parser.error:
            kind, retryable = _classify_error(200, parser.error_code, parser.error)
            if parser.error_code in ("613020001",):
                # 实测（2026-12-27）：单条文本超过豆包上游约 262,144 字符硬上限时，
                # 上游 0.3s 秒回该码——与模型 token 窗口无关，换账号也不会成功。
                kind, retryable = "context_overflow", False
            raise DoubaoWorkError(
                f"豆包工作流内错误 {parser.error_code}: {parser.error}"
                + ("（输入超过上游单条消息字符上限）" if kind == "context_overflow" else ""),
                kind=kind, code=parser.error_code, retryable=retryable,
            )

    def chat_collect(
        self,
        *,
        text: str,
        model_item_key: str,
        item_id: str = "10001",
        mode_id: str = "3",
        reasoning_effort: int = 4,
        conversation_id: str = "",  # 已废弃：忽略（无会话模式）
        model_extra_params: dict[str, Any] | None = None,
        memory_profile_key: str = "",
    ) -> dict[str, Any]:
        """非流式：发一轮并收齐正文/思考（无会话：conversation_id 恒为 ""）。"""
        del conversation_id
        payload = self.build_request(
            text=text, model_item_key=model_item_key, item_id=item_id,
            mode_id=mode_id, reasoning_effort=reasoning_effort,
            model_extra_params=model_extra_params,
            memory_profile_key=memory_profile_key,
        )
        resp = self.open_completion(payload)
        for _ev in self.iter_events(resp):
            pass
        parser = self._parser
        return {
            "text": parser.content,
            "reasoning": parser.reasoning_content,
            # 无会话模式：上游 ack 回的 "0" 已被 parser 归一化成 ""，这里再兜一层
            "conversation_id": "" if parser.conversation_id in ("", "0") else parser.conversation_id,
            "end_type": parser.end_type,
            "usage": usage_estimate(text, parser),
        }


# ---------------------------------------------------------------------------
# 账号池轮换
# ---------------------------------------------------------------------------


@dataclass
class PoolState:
    """进程级账号运行态（冷却/失败计数）。"""

    states: dict[str, AccountState] = field(default_factory=dict)

    def state(self, uid: str) -> AccountState:
        if uid not in self.states:
            self.states[uid] = AccountState(uid=uid)
        return self.states[uid]


def candidates(pool: PoolState | None = None, exclude: set[str] | None = None) -> list[cred_mod.Account]:
    """可用账号候选（优先未冷却、未失效；含账号文件里的 disabled/cooldown）。

    同时尊重管理页「临时下线」（全局 ``settings.disabled_accounts``，键
    ``doubaowork:<uid>``）：下线的账号不参与转发选号。
    """
    exclude = exclude or set()
    now = time.time()
    out: list[cred_mod.Account] = []
    for acc in cred_mod.list_accounts():
        if acc.uid in exclude:
            continue
        if acc.disabled or acc.expired:
            continue
        if acc.cooldown_until and acc.cooldown_until > now:
            continue
        if pool is not None and pool.state(acc.uid).cooldown_until > now:
            continue
        if cred_mod.is_manually_disabled(acc.uid):
            continue
        out.append(acc)
    return out


def make_client(account: cred_mod.Account, **kwargs: Any) -> DoubaoWorkClient:
    return DoubaoWorkClient(account=account, **kwargs)
