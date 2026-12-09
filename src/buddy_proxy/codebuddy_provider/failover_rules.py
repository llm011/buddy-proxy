"""错误分类与通道级冷却判定（CodeBuddy）。

从 ``provider.py`` 拆出：这一组只读 ``HTTPException`` / 上游错误体并回答
「换号有没有用」「这条通道是不是整条被挡」，外加几张冷却状态。不碰网络。

为什么这些常量和函数必须放在一起：``_CHANNEL_BLOCK_CODES`` 与
``_mark_channel_block`` / ``_target_blocked`` / ``_channel_block_remaining``
是一张表的两头，分开就没人记得「用 ``*`` 作模型键」的约定。
"""

from __future__ import annotations

import json
import re
from typing import Any

from fastapi import HTTPException

from buddy_proxy.core import cooldown as cooldown_mod
from buddy_proxy.core.state import diagnostic


def _is_account_error(e: HTTPException) -> bool:
    """该 HTTPException 是否「换下一个账号可能好转」。

    401 = 凭据失效（换号有意义）；429 = 额度/限流（如 code 14018 单账号额度
    耗尽，换号有意义）。502/504 是通道级（所有账号同网关，换号无意义）；
    其余业务 4xx（模型名不合法等）换号也无意义。

    ⚠ 429 里还有一种是**单模型**限流（code 6004「您也可以切换其他模型继续使用」）：
    换号确实有意义（别的号可能没被限），但**不能冷却账号**——见
    :func:`_is_model_scoped_429`。
    """
    return e.status_code in (401, 429)


#: 「只是这个模型限流，账号本身没问题」的上游错误码。
#:
#: 2026-11-08 实测：``code 6004`` 的提示原文是「您的使用量已超出频率限制，
#: 将在 <时间> 重置，**您也可以切换其他模型继续使用**」——同账号的 deepseek /
#: glm / kimi-k3 实测都照常 200，只有被限的那个模型不行。
#:
#: 对比 ``code 14018``（「额度已用尽，请购买加量包」）是**账号级**的，那种才该
#: 冷却整个账号。
#:
#: 不做这个区分的后果（真实踩过）：一次 kimi-k3.1-pro 限流，把 6 个账号全部
#: 冷却 5 分钟——期间这些账号连 deepseek 都用不了，看起来像「所有账号都坏了」。
_MODEL_SCOPED_429_CODES = frozenset({6004})


#: 「这个账号的套餐不允许用这个模型」的上游错误码。
#:
#: 2026-11-24 实测：``glm-5.4`` 上线后，7 个 CN 账号里 6 个回
#:
#:     400 {"code":11158,"msg":"model [glm-5.4] is not allowed for user type
#:          [personal_free_user]"}
#:
#: 只有付费账号返回 200。这是**账号 × 模型**的授权分层，不是请求写错了：
#: 同一个请求换个账号就能过，所以必须换号，否则一个能用的账号排在后面也永远
#: 轮不到它——用户看到的是「模型明明在目录里却一直 400」。
#:
#: 为什么**不**冷却账号：这个码只否定「该账号 + 该模型」这一格，账号本身
#: 完全健康（同账号的 glm-5.3 / deepseek 照常 200）。按账号冷却会重演 6004
#: 那次事故（6 个号全冷 5 分钟，连别的模型都用不了）。所以走
#: :func:`failover.mark_model_cooldown` 的复合键，只跳过这一格。
#:
#: 与 11128 的区别：11128 是「这条通道不接受这个客户端」（换号无用、整通道
#: 该歇），11158 是「这个账号没有这个模型的权限」（换号正是解法）。
_MODEL_NOT_ALLOWED_CODES = frozenset({11158})


def _is_model_not_allowed(e: HTTPException) -> bool:
    """这个 400 是不是「该账号的套餐不允许该模型」（换号可能好转）。"""
    if e.status_code != 400:
        return False
    return _upstream_error_code(str(e.detail)) in _MODEL_NOT_ALLOWED_CODES


def _is_model_scoped_429(e: HTTPException) -> bool:
    """这个 429 是不是「只有该模型被限流」（能换号、但不该冷却账号）。"""
    if e.status_code != 429:
        return False
    code = _upstream_error_code(str(e.detail))
    return code in _MODEL_SCOPED_429_CODES


#: 上游 400 里「换账号/换请求都没用，整条通道都被挡」的风控码（响应体里的
#: ``code``）。目前只有 ``11128 Illegal API invocation from an unapproved channel``
#: （2026-11-02 起 system prompt 签名校验、2026-11-07 起 dsh 的**任意**会话都会
#: 中招，见文档）。命中它的请求即便内容被 ``core/desensitize`` 改到 200，也不是
#: 账号或参数问题，而是「这个客户端现在不被这条通道接受」。
#:
#: ⚠ 2026-11-08：这一层是**兜底**，第一道防线是
#: :func:`_neutralize_leading_system`。当天实测发现上游把签名扫描面从「第一条
#: system 的首段」扩大到了「所有 system / assistant 消息的每个 text 块首段」，
#: 旧实现完全漏扫 → 11128 一路打到这里 → 通道被判死、冷却 5→60 分钟。修好
#: 扫描面后，正常请求不该再落到这个码上；它仍然保留，因为未识别的新客户端
#: 签名还会从这里透出来。
_CHANNEL_BLOCK_CODES = frozenset({11128})

#: 标记命中 ``_CHANNEL_BLOCK_CODES`` 的通道时使用的模型键。冷却按
#: ``(provider, model)`` 记，而渠道拦截与具体模型无关——用固定键占位，
#: :func:`_target_blocked` 只查这一个键，命中即整条通道跳过。
_CHANNEL_BLOCK_MODEL = "*"

#: :func:`_upstream_error_code` 向内解 JSON 的最大层数。
_ERROR_CODE_UNESCAPE_DEPTH = 4

#: 错误体里可能「包着更具体错误」的字段名（均按小写匹配）。这些字段要先递归，
#: 同层的 ``code`` 才有资格被读——错误帧外壳的 ``code`` 常是 HTTP 状态码。
_ERROR_CODE_WRAPPER_KEYS = (
    "error", "detail", "details", "cause", "data", "message", "msg",
)


def _json_loads_tolerant(text: str) -> Any:
    """尽量把（可能被截断的）JSON 文本解成对象；解不动返回 ``None``。

    上游错误体要判断「是不是渠道风控」，而日志这条线索上的错误体常被截断
    （``stream_upstream`` 只留前 500 字节），``json.loads`` 直接抛
    ``JSONDecodeError``。渠道封禁的 code 在错误体**靠前**位置，丢掉尾巴仍能解出
    ``{"code":11128,...}`` 就够了，所以这里做**括号配平**再解一次，解不动才放弃。
    只用于错误体这种小文本，不做通用 JSON 修复。
    """
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    text = text.strip()
    # 截断点落在字符串值的中间时，这一段的首引号是某个字段值的**开引号**
    # （不是字符串字面量），扫描会把它当成字符串起点、把后面的结构全吞掉。
    # 直接按「对象从首键名开始」重建：补开头的 ``{"``，剩下的交给扫描补尾部。
    if text[:1] in "\"'":
        # 补出来的对象**必须带可用的键**才采信：否则「本身是字符串字面量片段」
        # 的输入也会被硬包装成一个 dict，让调用方误以为解析成功。
        inner = _json_loads_tolerant('{"' + text)
        if isinstance(inner, dict) and any(
                str(k).lower() in _ERROR_CODE_WRAPPER_KEYS or str(k).lower() == "code"
                for k in inner):
            return inner
    quote: str | None = None
    escape = False
    stack: list[str] = []
    # 顶层已闭合时最近一个 ``}`` 的位置——**不立即返回**，继续扫完拿到真实的
    # 「未闭合栈」（截断文本里可能夹着成对的、无关的 ``{}``）。
    top_closed_at: int | None = None
    for idx, ch in enumerate(text):
        if quote:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = None
            continue
        if ch in "\"'":
            quote = ch
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]" and stack:
            stack.pop()
            if not stack and ch == "}":
                top_closed_at = idx
    # 1) 先补闭合符：截断掉的尾部大多是自由文本（``Msg: …``），补完通常就能解；
    #    截断点落在字符串里时先补上结束引号，再补括号（截断处是 \" 之类的
    #    半个转义时，该引号本身是转义出来的，不能当结束引号，所以都试一遍）。
    close_options = [""]
    if quote:
        close_options.append(quote)
    if stack:
        closers = "".join(reversed(stack))
        close_options = [opt + closers for opt in close_options]
    else:
        close_options = [opt for opt in close_options if opt]
    for suffix in close_options:
        try:
            payload = json.loads(text + suffix)
            if isinstance(payload, dict):
                return payload
        except json.JSONDecodeError:
            continue
    # 2) 再按顶层闭合位置截到花括号：截断点落在字符串里（补闭合符救不回来）。
    if top_closed_at is not None:
        closed = text[: top_closed_at + 1]
        try:
            payload = json.loads(closed)
            if isinstance(payload, dict):
                return payload
        except json.JSONDecodeError:
            pass
    return None


def _upstream_error_code(text: str, *, _depth: int = 0) -> int | None:
    """从上游错误体里抠出业务错误码（``{"code":11128,...}``）。

    ``pipeline.stream_upstream`` 把上游 400 原文塞进错误帧的 ``details``（openai）
    / ``message``（anthropic），那是**已转义的 JSON 字符串**——外层序列化后引号
    变成 ``\\"``，直接在原文上搜 ``"code":`` 是搜不到的。所以按层解 JSON：解出来
    就继续往里找（字符串再解一次），直到找到 ``code`` 字段或解不动为止，最多
    ``_ERROR_CODE_UNESCAPE_DEPTH`` 层（防止恶意构造的深嵌套）。
    """
    text = (text or "").strip()
    if not text:
        return None
    payload: Any = None
    if text[:1] in "{[":
        payload = _json_loads_tolerant(text)
    if isinstance(payload, dict):
        # 键名统一小写后再查：错误体里最常见的是 ``error``（dict）与 ``message``，
        # 但 codebuddy 一类通道也可能写 ``Code`` / ``Msg``。不归一的话，
        # ``{"Code":11128}`` 会一路漏到底、被当成普通 400 直接上抛（2026-11-07
        # dsh 事故第一版修复就栽在这：线上 400 日志里只有 ``error`` 一条线索）。
        lowered = {str(k).lower(): v for k, v in payload.items()}
        # 先看有没有可**继续向内**的包裹字段（``error``/``details`` 等）：有就说明
        # 这一层只是外壳，里面的业务错误体比外壳的 code 更具体——错误帧外层的
        # ``code=400`` 是 HTTP 状态码，先读它就会把 ``details`` 里的 11128 遮掉。
        if _depth < _ERROR_CODE_UNESCAPE_DEPTH:
            for key in _ERROR_CODE_WRAPPER_KEYS:
                value = lowered.get(key)
                if isinstance(value, str):
                    # 内层本身可能又是「已转义 JSON + 尾部被截断」的字符串：
                    # 先按容错 JSON 解一层，解出对象再往里找；解不出（自由文本）
                    # 才交给字面正则兜底。
                    nested = _json_loads_tolerant(value)
                    if isinstance(nested, str):
                        nested = _json_loads_tolerant(nested)
                    if isinstance(nested, dict):
                        found = _upstream_error_code(json.dumps(nested),
                                                     _depth=_depth + 1)
                    else:
                        found = _upstream_error_code(value, _depth=_depth + 1)
                elif isinstance(value, (dict, list)):
                    found = _upstream_error_code(json.dumps(value), _depth=_depth + 1)
                else:
                    continue
                if found is not None:
                    return found
        code = lowered.get("code")
        if isinstance(code, int) and not isinstance(code, bool):
            return code
        if isinstance(code, str) and code.strip().isdigit():
            return int(code)
    if _depth == 0:
        # 兜底：没解成 JSON 的自由文本（部分通道直接透传上游原文）仍按字面找，
        # 大小写不敏感（``"Code"`` / ``"code"`` 都认）。
        m = re.search(r'"code"\s*:\s*(\d+)', text, re.IGNORECASE)
        if m:
            return int(m.group(1))
    return None


def _exc_is_channel_block(exc: HTTPException) -> bool:
    """该 HTTPException 是否「上游整条通道拒绝这类调用」（见 ``_CHANNEL_BLOCK_CODES``）。

    只看 400：上游风控以 400 + 业务码表达；401/403/429 有各自的账号级处理路径，
    不该被这里抢走。
    """
    if exc.status_code != 400:
        return False
    detail = exc.detail
    text = detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
    return _upstream_error_code(text) in _CHANNEL_BLOCK_CODES


#: 「该通道自身用不了」的 ``error.type``——与「请求本身有问题」区分开。
#:
#: 这类错误的共同点：**换一条通道就能成功**，所以必须让 model_order 继续试下一个
#: 候选，而不是把整个模型的请求判死。
#:
#: 典型触发：qoder 的账号都在别的区域（``invalid_request``）、
#: ``provider_disabled`` / ``model_disabled`` / ``model_scheduled``（管理页停用或
#: 不在可用时段）。这些都不是「参数错」，换个通道完全可能成功。
#:
#: 反例（**不能**放进来）：
#:
#: - ``invalid_request_body`` / 上游参数校验失败：请求本身不合法，换谁都不会成功。
#: - ``permission_error``：看着像「没权益」，但 **copilot 把上游真实的 403 也映射成
#:   这个 type**（见 ``copilot/provider.py::_error_type``）。放进来会让 copilot 的
#:   真实拒绝被当成「通道不可用」静默跳过，把账号级故障掩盖成换档成功。
#:   trae 1005 另走 ``_exc_is_channel_block`` 之外的分支处理，不靠这个白名单。
_CHANNEL_UNAVAILABLE_TYPES = frozenset({
    "invalid_request",       # 通道侧配置/区域问题（qoder 跨区等）
    "model_not_available_in_channel",  # 本通道账号都没该模型权益（trae 1005）
    "provider_disabled",     # 整通道被管理页停用
    "model_disabled",        # 该模型被停用
    "model_scheduled",       # 不在可用时段
    # 本地代理不可用（aistudio 的 auto 探测失败 / 代理进程掉了）。与
    # ``is_local_dns_failure`` 同一类：**机器级**状态，对所有走代理的通道同时
    # 生效，不是这个上游的毛病。放进白名单后 ``forward.py`` 换下一档且跳过
    # ``mark_failed``，否则 3 次连接被拒就升到 1 小时冷却——「代理晚起 10 秒，
    # 整条通道锁死一小时」。
    "proxy_unavailable",
})


def _exc_is_channel_unavailable(exc: HTTPException) -> bool:
    """该异常是否「这条通道自己用不了」——换下一个候选有意义。

    与 :func:`_exc_is_channel_block` 的区别：那个是**上游风控封禁**（要打冷却），
    这个是**本通道当前不可用**（不该冷却，换个通道就行）。
    """
    detail = exc.detail
    if not isinstance(detail, dict):
        return False
    err = detail.get("error")
    if not isinstance(err, dict):
        return False
    return str(err.get("type") or "") in _CHANNEL_UNAVAILABLE_TYPES


def _loopback_unknown_model_marker(message: str) -> str:
    """从「本代理自己抛的未知模型 400」里抠出那个模型名；不是这种错误返回空串。

    只在 ``model_order`` 换档时对**本代理生成的**错误用，**不是**通用分类——
    上游透传的 400 一律不认（否则真参数错会被换档掩盖）。所以这里只认
    :data:`_LOOPBACK_UNKNOWN_MODEL_MARKERS` 里那几个由各通道模型校验自己写的
    片段（**通道名 + 未知模型**），模型名取句式之后到首个分隔符。
    """
    for marker in _LOOPBACK_UNKNOWN_MODEL_MARKERS:
        start = message.find(marker)
        if start < 0:
            continue
        # 前缀必须位于边界：消息开头，或前一个字符是空白/分隔符——避免
        # ``myraccoon 未知模型`` 这种拼在别的词里的巧合（也挡住上游透传）。
        if start > 0 and message[start - 1] not in _UNKNOWN_MODEL_MARKER_BOUNDARY:
            continue
        rest = message[start + len(marker):].lstrip(" :：")
        # 模型名到首个分隔符为止（各通道后面接「。」「，」「；」「（」或中文说明）
        end = 0
        while end < len(rest) and rest[end] not in _UNKNOWN_MODEL_NAME_STOP_CHARS:
            end += 1
        return rest[:end].strip()
    return ""


#: 各通道模型校验自己写的「未知模型」句式（**通道名 + 未知模型**，不带前导空白——
#: 消息常以通道名开头，带空白会 ``find`` 不到；前面是不是边界交给
#: :data:`_UNKNOWN_MODEL_MARKER_BOUNDARY` 判断）。
#: 名字紧跟其后：多数写 ``未知模型: x``，CodeArts 写 ``未知模型 x，``——两者都在
#: 抠名时统一 ``lstrip(" :：")`` 掉。新增通道时在这里补一条即可，**不要**改成
#: 「消息里含 未知模型 就算」——那会让上游透传的 400 也被换档。
#:
#: ⚠ **每个抛「未知模型」400 的通道都必须在这里同步一条**（文案与
#: ``<通道>/provider.py`` 里的 ``message`` 逐字对齐），否则该通道的换档会
#: 悄悄失效、退回「当确定性问题直接上抛」的旧行为——这正是 2026-12-09
#: raccoon 事故的形态。``tests/test_local_unknown_model_failover.py`` 的
#: ``test_other_channels_unknown_model_phrases_are_recognised`` 逐一锁住了现有
#: 通道的句式；新增通道时把它的那句也加进那个 parametrize。
_LOOPBACK_UNKNOWN_MODEL_MARKERS = (
    "raccoon 未知模型",
    "antigravity 未知模型",
    "aistudio 未知模型",
    "CodeArts 未知模型",
    "codex 未知模型",
    "kimi 未知模型",
    "copilot 未知模型",
    "ark 未知模型",
)

#: 模型名结束的分隔符（不含冒号：冒号只会出现在名字之前，抠名时已先去掉）。
_UNKNOWN_MODEL_NAME_STOP_CHARS = frozenset("。，；,;（( \t\r\n")

#: marker 命中处前一个字符的合法边界（消息以 marker 开头时没有前一个字符，也算）。
_UNKNOWN_MODEL_MARKER_BOUNDARY = frozenset(" \t\r\n；;，,。：:（(【[")


def _exc_is_local_unknown_model(
    exc: HTTPException, provider: Any | None, model: str,
) -> bool:
    """该 400 是否「本代理发现**这条通道**不认识 ``model``」——换下一个候选。

    动机（2026-12-09 事故）：``model_order["minimax-m4"]`` 第一条是
    ``raccoon/sn-minimax-m4``，而 raccoon 冷启动种子恰好缺这个模型时，
    ``RaccoonProvider._resolve_model`` 在**发请求前**抛 400「raccoon 未知模型」；
    这个 400 被当作确定性错误上抛，后面明明健康的 ``qoder/``、``trae/`` 一次都
    没被尝试。修种子只是止血，**换档不该依赖任何一条通道的目录永不失配**。

    与 ``_CHANNEL_UNAVAILABLE_TYPES`` 的区别：那个按 ``error.type`` 认，而各通道
    的「未知模型」都复用了 ``invalid_request_error``——这个 type 同时被「请求体
    不合法」使用（见 ``test_genuinely_deterministic_errors_still_raise``），
    **绝不能**加进白名单。所以这里走三步交叉验证：

    1. ``Exception.__cause__ is None``：只有本代理自己抛的才不挂上游异常作 cause
       （``_dispatch_once`` → ``provider.forward`` 上游失败会 ``raise ... from``）；
    2. 消息命中某个通道的未知模型句式，抠出模型名；
    3. 该模型名**确实不被** ``provider.accepts_model`` 认识——与自动路由同一判据，
       保证「认识的话就不该被判未知」（防止 message 与目录不一致时误换）。
    """
    if exc.status_code != 400 or exc.__cause__ is not None:
        return False
    detail = exc.detail
    err = detail.get("error") if isinstance(detail, dict) else None
    if not isinstance(err, dict):
        return False
    message = err.get("message")
    if not isinstance(message, str):
        return False
    missing = _loopback_unknown_model_marker(message)
    if not missing:
        return False
    accepts = getattr(provider, "accepts_model", None)
    if not callable(accepts):
        return False
    try:
        return accepts(missing) is False
    except Exception:  # noqa: BLE001 - 判定失败按「确定性问题」上抛，不掩盖真错
        return False


def _mark_channel_block(provider_id: str) -> None:
    """把整条通道标成「暂时被风控挡」。见 ``_CHANNEL_BLOCK_MODEL`` 的说明。

    刻意用 ``status=400``：``core.cooldown.mark_failed`` 只把 ``None``/``≥500``
    记进机器级突发窗口，400 走普通短冷却（5 分钟、3 次升 1 小时）——渠道风控是
    上游对**这个客户端**的判定，不是网络抖动，不该参与「多通道同时失败 = 机器级」
    的统计。改 ``mark_failed`` 时别顺手把 4xx 也算进突发。
    """
    cooldown_mod.mark_failed(provider_id, _CHANNEL_BLOCK_MODEL, status=400)


def _note_channel_block(provider_id: str, exc: HTTPException) -> None:
    """判定为渠道封禁时的统一落点：标冷却 + 记一条 ``channel_blocked`` 诊断。

    日志里带 ``upstream_code``：下次再怀疑「是不是又被风控挡了」，看这一行就能
    分清「命中封禁码」与「普通 400 被上抛」，不用再去反推错误体。抠不出码时不写
    这个字段（而不是写 ``None``），免得被读成「上游真的返回了一个 None 码」。
    """
    _mark_channel_block(provider_id)
    detail = exc.detail
    text = detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
    extra = {}
    code = _upstream_error_code(text)
    if code is not None:
        extra["upstream_code"] = code
    diagnostic("channel_blocked", provider=provider_id, status=exc.status_code, **extra)


def _target_blocked(provider_id: str, model: str) -> bool:
    """候选目标是否整条通道处于渠道封禁冷却中（:func:`_forward_with_order` 据此跳过）。"""
    return cooldown_mod.is_marked(provider_id, _CHANNEL_BLOCK_MODEL)


def _channel_block_remaining(provider_id: str) -> int:
    """该通道渠道封禁的剩余秒数（0 = 未被封）；供 UI 把封禁与普通冷却区分开。"""
    return cooldown_mod.remaining(provider_id, _CHANNEL_BLOCK_MODEL)


def _error_frame_to_exception(frame: bytes, protocol: str) -> HTTPException | None:
    """首个 yield 是否上游错误帧（``stream_upstream`` 非 200 时吐单个错误块
    再 return）；是则还原成带状态码的 HTTPException（failover 循环据此换号）。

    错误帧形状（pipeline.stream_upstream L203-226）：
    - anthropic: ``event: error\\ndata: {"type":"error","error":{"type":
      "api_error","message":"Upstream API error (HTTP 429): …"}}`` ——**没有**
      数字 code 字段，状态码只在 message 的 ``(HTTP nnn)`` 里，从那儿抠；
    - openai: ``data: {"error":{…,"code":429,…}}`` ——code 就是状态码。
    """
    try:
        text = bytes(frame).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 — 解不出来的不是我们的错误帧
        return None
    data_part = ""
    if "data:" in text:
        data_part = text.split("data:", 1)[1].strip()
    try:
        payload = json.loads(data_part) if data_part else None
    except json.JSONDecodeError:
        payload = None

    if protocol == "anthropic":
        if not text.startswith("event: error"):
            return None
        msg = ""
        if isinstance(payload, dict):
            err = payload.get("error") or {}
            if isinstance(err, dict):
                msg = str(err.get("message") or "")
        m = re.search(r"HTTP (\d{3})", msg or text)
        try:
            status = int(m.group(1)) if m else 502
        except ValueError:
            status = 502
        return HTTPException(
            status_code=status,
            detail={"error": {"message": msg or text[:200],
                              "type": "upstream_error"}})

    # openai / responses：错误块是 {"error": {...}} JSON
    if not isinstance(payload, dict):
        return None
    err = payload.get("error")
    if not isinstance(err, dict) or not err:
        return None
    code = err.get("code")
    try:
        status = int(code) if code is not None else 502
    except (TypeError, ValueError):
        status = 502
    return HTTPException(
        status_code=status,
        detail={"error": {"message": str(err.get("message") or "upstream error"),
                          "type": "upstream_error",
                          "details": str(err.get("details") or "")}})
