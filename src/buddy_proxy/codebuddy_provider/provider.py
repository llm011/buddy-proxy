"""CodeBuddy 默认上游 provider：认证、签到/额度/流水查询与转发分派。

复杂转发逻辑（SSE 解析、DSML、协议转换）在 ``pipeline``；本模块的
``CodeBuddyProvider.forward`` 做「多账号 failover + 认证 + 构造上游请求 +
分派流式/非流式」。

**多账号**（照 qoder/trae 同款，动机 2026-10-06：单账号额度耗尽 429 code 14018
即整通道挂）：``credentials`` 存每账号凭据、``failover`` 管冷却；forward 按
failover 顺位逐账号尝试，账号级错误（401/429）冷却当前号换下一个。流式场景
靠**首事件闸门**（见 ``_forward_once``）：``stream_upstream`` 撞非 200 会把
错误帧当首个 yield 吐出来再 return——下游视角是 200 的 SSE 假成功，必须在
吐给客户端之前把错误帧还原成 HTTPException 才能安全换号。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from buddy_proxy.providers.base import BaseProvider
from buddy_proxy.core import cooldown as cooldown_mod
from buddy_proxy.core import load_balance as lb_mod
from buddy_proxy.core.account_store import quota_epoch_from
from buddy_proxy.core.checkin import (
    SOURCE_INFERRED,
    SOURCE_UPSTREAM,
    daily_reset_within_season,
    next_daily_reset,
    parse_upstream_datetime,
)
from buddy_proxy.core.metrics import ACCOUNT_META
from buddy_proxy.core.state import diagnostic

from . import credentials as creds
from . import failover
from .observability import body_summary
from .pipeline import desensitize_body

log = logging.getLogger(__name__)

#: 多账号签到领取的账号间强制间隔（照 trae 同款）：上游活动接口对短窗口连打
#: 有频控（trae 实测零间隔必中「参与用户太多」），多账号逐个领时从第 2 个
#: 账号起先歇一拍，节奏像「人在操作」。
_CHECKIN_THROTTLE_S = 4.0

#: 「额度算耗尽」的阈值。与 ``benefits.EXPIRY_EMPTY_REMAINING`` 同口径：
#: 界面显示精度是「保留一位小数」，剩 0.04 会渲染成「剩 0」——判空必须对齐
#: 展示精度，否则用户看到「剩 0」的账号还排在第一位。
#: 这里刻意不 import benefits 的常量：provider 层不该依赖 UI 聚合层。
_EXHAUSTED_REMAINING = 0.05


def get_state():
    """经包命名空间转发 ``state.get_state``。

    本模块各方法体内的 ``get_state()`` 全局查找都经由这里：测试以
    ``monkeypatch.setattr(codebuddy_provider, "get_state", ...)`` 打补丁时
    （见 test_workbuddy_usage_records），方法体取到的是补丁对象而非导入期
    绑定的原函数。未打补丁时经包 ``__getattr__`` 解析到 observability 里
    的原函数，行为与直接导入一致。
    """
    import buddy_proxy.codebuddy_provider as _pkg

    return _pkg.get_state()


def _normalize_tool_choice(tool_choice: Any) -> Any:
    """把各种 object 形式 tool_choice 一律转成上游接受的 string 形式。

    上游 CodeBuddy 后端（Go）的 Request.tool_choice 字段是 string 类型，任何
    object 形式都会触发 400：``cannot unmarshal object into Go struct field
    Request.tool_choice of type string``（上游错误码 11101 Unmarshal chat
    params failed）。实测该错误在 #35 之后仍在复现，因为当时只覆盖了
    ``{"type":"function",...}`` 一种形态，而 Anthropic 协议的
    ``{"type":"any"|"auto"|"none"}`` 会原样漏到上游（Anthropic 侧允许把
    tool_choice 写成这两种形式，Claude Code 会发 ``{"type":"any"}``）。

    归一规则（语义等价映射）：
      - ``{"type":"function","function":{"name":"X"}}`` → "X"（强制调用 X）
      - ``{"type":"function"}``（缺 name）              → "required"
      - ``{"type":"any"}``   / "any"                    → "required"（必须调工具）
      - ``{"type":"auto"}``  / "auto"                   → "auto"
      - ``{"type":"none"}``  / "none"                   → "none"
      - ``{"type":"tool","name":"X"}``（Anthropic 原生）→ "X"
      - 其余 dict（无法识别）                           → "auto"（兜底，绝不放 object 过去）
    """
    if not isinstance(tool_choice, dict):
        # 字符串形式原样透传；"any" 是 Anthropic 叫法，上游只认 "required"
        return "required" if tool_choice == "any" else tool_choice

    name = (tool_choice.get("function") or {}).get("name")
    if isinstance(name, str) and name:
        return name
    # Anthropic 原生 {"type":"tool","name":"X"}
    if tool_choice.get("type") == "tool":
        tool_name = tool_choice.get("name")
        if isinstance(tool_name, str) and tool_name:
            return tool_name

    kind = tool_choice.get("type")
    # {"type":"function"} 缺 name：沿用历史行为退化为 required（强制调用工具）
    if kind in ("function", "any", "required"):
        return "required"
    if kind in ("auto", "none"):
        return kind
    if kind is None:
        # 无 type 但有 name（非标准写法）：当作指定函数
        if isinstance(tool_choice.get("name"), str) and tool_choice.get("name"):
            return tool_choice["name"]
        return "auto"
    # 未知形态兜底：宁可退化成 auto，也不能把 object 发给上游（必然 400）
    return "auto"


def _ensure_leading_system(messages: Any) -> Any:
    """海外版风控要求 ``messages`` 第一条必须是 system role，否则整单被
    ``11128 first message is not system prompt`` 拦截（2026-10-15 实测，
    CN 版 copilot.tencent.com 不校验，仅 www.codebuddy.ai 新加）。

    首条已是 system 时原样返回；否则在最前插一个空 system 块——实测
    ``content:""`` 即可过闸，不给模型注入任何 persona，行为最贴近「用户没发
    system」。只在 :meth:`CodeBuddyIntlProvider`（region=global）的转发链上调用，
    CN 请求不碰（别给没发 system 的 CN 请求凭空加块）。
    """
    if not isinstance(messages, list):
        return messages
    first = messages[0] if messages else None
    if isinstance(first, dict) and first.get("role") == "system":
        return messages
    return [{"role": "system", "content": ""}, *messages]


#: system prompt 首段的「官方客户端识别签名」。命中即被上游判为「非法渠道调用」。
#:
#: 上游（copilot.tencent.com，2026-11-02 实测）会在**校验通过、开始计费之前**
#: 扫一遍 system prompt 首段：若命中某个 Agent 客户端写死的开场白，整单拒
#: ``400 / {"code":11128,"msg":"Illegal API invocation from an unapproved channel"}``，
#: 且 ``retry_policy.retry:false``。客户端只能看到一句
#: ``Upstream API error (HTTP 400)``，真因完全不可见。
#:
#: 这显然是一份竞品客户端名单（把「别的 Agent 借我的额度跑」挡在门外）。
#: 命中的两个是实测确认的：
#:
#: - ``DeepSeek Harness``（dsh）——``@deepseek-ai/dsh-system-prompt`` 的
#:   ``harness:identity`` 段，永远排在 system prompt 第一段；
#: - ``Claude Code``——Anthropic CLI 的首句 persona。
#:
#: 匹配**区分大小写**，按原样逐字比对。只有这两条是实测确认会拒的形态；
#: 未测过的变体（如全大写 ``DEEPSEEK HARNESS``）不猜着往里加，避免误改用户
#: prompt，见 ``test_codebuddy_system_signature.py`` 里 ``test_near_misses_untouched``。
#:
#: ⚠ Claude 那条**刻意不带句末标点**。Claude Code 2.1.278 的二进制里有两种
#: 首段 persona，只差结尾一个字符：
#:
#:   ``You are Claude Code, Anthropic's official CLI for Claude.``
#:   ``You are Claude Code, Anthropic's official CLI for Claude, running
#:   within the Claude Agent SDK.``
#:
#: 2026-11-23 对真实上游逐条实测（cn 账号 / deepseek-v4.1-flash / 流式）：
#: 带句号的那条签名 ``startswith`` 匹配不到逗号变体，后者照样
#: ``400 {"code":11128}``——正是「只覆盖了当时实测到的那一种形态」的第三次。
#: 去掉句号后两条都能前缀命中；掩码时把紧跟的一个标点一并吃掉（见
#: ``_SYSTEM_PROMPT_MASK_TAIL_PUNCT``），所以标准形态仍精确等于掩码。
#:
#: 同一批实测还确认：``You are a Claude agent, built on Anthropic's Claude
#: Agent SDK.``（Agent SDK 的**独立** persona）上游返回 **200**，不该加进来
#: ——按本文件「未实测确认的不加」的约定，加了只会平白篡改用户 prompt。
_SYSTEM_PROMPT_SIGNATURES = (
    "You are an AI agent powered by DeepSeek Harness.",
    "You are Claude Code, Anthropic's official CLI for Claude",
)

#: 命中处的替换文本。不带任何 Agent 品牌字样，也不会被第二个签名匹配到。
_SYSTEM_PROMPT_MASK = "[redacted: client identity]"

#: 签名被掩码后，紧跟其后的一个句末标点一并吃掉。
#:
#: 因为 Claude 那条签名不带句号（见 ``_SYSTEM_PROMPT_SIGNATURES``），
#: ``...for Claude.`` 会剩一个孤零零的句号（``[redacted: client identity].``）。
#: 掩码不该带着原客户端的标点尾巴；吃掉后标准形态精确等于 ``_SYSTEM_PROMPT_MASK``。
_SYSTEM_PROMPT_MASK_TAIL_PUNCT = ".,;:。，"

#: 首段锚点：只有前导**空格**不算数，其余任何字符（含换行、制表符）都会让签名
#: 失效。见下方实测矩阵（2026-11-02，逐条对照 CN 账号）：
#:
#: 实测矩阵（2026-11-02，逐条对照 CN 账号）：
#:
#: ================================================ ==== =====
#: system prompt 开头                                 结果 说明
#: ================================================ ==== =====
#: ``Harness.``                                       400  首段即签名
#: ``"  " + Harness.``                                400  空格不影响
#: ``"\\t" / "\\n" / "\\n\\n" / "\\r\\n" + Harness.``   200  换行/制表符即豁免
#: ``"abc.\\n\\n" + Harness.``                         200
#: ``"# Role\\n" + Harness.``                          200
#: ``Harness.\\n\\nYou are a coding agent.``            400  签名本身在首位就行
#: ``Harness.`` 出现在 user 消息里                       200  只查 system
#: ================================================ ==== =====
#:
#: 所以「首段」= ``content`` 去掉**前导空格**后紧接签名的部分；只要先冒出任何
#: 别的字符（含换行、制表符），签名就不生效。这层豁免很脆（换行/制表符都算），
#: 真实客户端的 system prompt 都是首段直出签名，所以「命中才改」比「一律加前缀
#: 绕开」更保守：不篡改用户 prompt 的结构。
_FIRST_SEGMENT_LEAD = re.compile(r" *")


def _neutralize_system_signature(content: str) -> str:
    """把首段里命中的客户端签名抹成中性占位；未命中原样返回。

    刻意**不做全局替换**：只有能触发 11128 的那个位置需要动，签名若出现在后面
    （换行之后）上游根本不看，改了反而平白篡改用户的 prompt。
    """
    if not content:
        return content
    if not any(sig in content for sig in _SYSTEM_PROMPT_SIGNATURES):
        return content
    stripped_at = _FIRST_SEGMENT_LEAD.match(content).end()
    head = content[stripped_at:]
    for sig in _SYSTEM_PROMPT_SIGNATURES:
        if head.startswith(sig):
            log.info("codebuddy 上游渠道校验会拦这个 system prompt 签名，已中性化：%r",
                     sig[:40])
            rest = head[len(sig):]
            # Claude 那条签名不带句号（见 ``_SYSTEM_PROMPT_SIGNATURES``），标准
            # 形态 ``...for Claude.`` 会剩一个孤零零的句号。掩码不该继承原客户端
            # 的标点尾巴，所以紧跟的一个句末标点一并吃掉。
            if rest[:1] in _SYSTEM_PROMPT_MASK_TAIL_PUNCT:
                rest = rest[1:]
            return content[:stripped_at] + _SYSTEM_PROMPT_MASK + rest
    return content


# ============================================================================
# 11128 渠道校验：踩坑档案（改这里之前请先读完）
# ============================================================================
#
# 【现象】codebuddy 通道请求全部 400，日志里：
#     channel_blocked: {"provider": "codebuddy", "status": 400, "upstream_code": 11128}
#     目标 codebuddy/* 换档失败，冷却 5 分钟（首次）→ 冷却 60 分钟（已升级）
#   之后所有走 codebuddy 的请求都被跳过。**从用户视角就是「这个账号的模型全废了」**，
#   但账号 token、额度、模型权限全都正常——别去查账号。
#
# 【上游真身】
#     {"code":11128,"msg":"Illegal API invocation from an unapproved channel",
#      "displayTips":{"zh":"这次调用没通过渠道校验，可能不是官方客户端发出的。"}}
#
# 【误判史（两次都栽在「只覆盖了当时实测到的那一种形态」）】
#
#   1. 2026-11-02：只查**第一条 system 的 首段**。当时实测「后面的 system 块
#      放行」，于是代码只处理 messages[0]，且 content 必须是 str。
#   2. 2026-11-08：复测发现扫描面早就扩大了，旧实现**完全漏扫**（日志里
#      「已中性化」一次都没出现过）。现在的规则是：**所有 system / assistant /
#      developer 消息，每个 text 块的首段**都要扫；user / tool 不扫。
#      同一天还发现第二个独立原因：**上游根本不认 `developer` 角色**——哪怕
#      content 是干净的 "hi" 也 400。dsh 0.2.2 起把 system prompt 发成
#      developer，于是任意会话都失败。
#
# 【教训】
#   - 「某形态放行」不等于「所有形态放行」。新增客户端/新角色名时，**必须重跑
#     下面的实测矩阵**，不要凭旧结论推理。
#   - 两个修法互相依赖：`developer → system` 的降级必须排在签名中和**之前**，
#     否则降级后的那条 system 不会被扫到，照样 400。
#   - 排查手段：临时在 400 分支打印每条消息的 role + content 首段（只打前几十
#     字符，别落用户正文），一眼就能看出是「哪个角色」还是「哪段内容」。
#     这次就是靠它看到首条 role 是 developer、而 system 列表为空。
#
# 【实测矩阵（2026-11-08，CN 账号逐条对过真实上游）】
#   role=developer + 干净内容        → 400   ← 角色本身被拒
#   role=developer + 签名            → 400
#   role=system    + 干净内容        → 200
#   role=system    + 签名(首段)      → 400
#   role=system    + 签名(段中)      → 200   ← 只认首段
#   role=system    + 分块数组第2块签名 → 400  ← 每个 text 块都扫
#   role=assistant + 签名            → 400
#   role=user      + 签名            → 200   ← 不扫
#   role=tool      + 签名            → 200   ← 不扫
#
# 相关测试：tests/test_codebuddy_system_signature.py
# ============================================================================

#: 上游会扫签名的角色。**user / tool 不在内**（实测放行；扫它们只会平白篡改
#: 用户输入与工具结果）。
#:
#: ⚠ ``developer`` 同时出现在这里和 :data:`_ROLE_ALIASES`：它会先被降级成
#: system（角色本身就不被接受），降级后仍要参与签名扫描。
_NEUTRALIZED_ROLES = frozenset({"system", "assistant", "developer"})

#: 上游只认 OpenAI 的经典角色，``developer`` 会被判成非法渠道调用（11128）。
#: 语义上 developer 与 system 等价（OpenAI 文档：developer 是 system 的新名字），
#: 直接降级不改变模型行为。
_ROLE_ALIASES = {"developer": "system"}


def _demote_developer_role(body: dict[str, Any]) -> dict[str, Any]:
    """把 ``developer`` 角色降级成 ``system``（上游不认 developer）。

    实测（2026-11-08）：``[{"role":"developer","content":"hi"}]`` 也返回
    400/11128——与 content 无关，是**角色本身**被拒。同样的内容换成
    ``role: "system"`` 就是 200。

    dsh 0.2.2 起把 system prompt 发成 developer，所以它的**任意会话**在
    codebuddy 上都会失败。用户看到的是「这个账号的模型全废了」，实际账号没问题。

    调用顺序：必须在 :func:`_neutralize_leading_system` **之前**——降级成
    system 之后，那条消息才会被签名扫描覆盖到。

    只在确有 developer 消息时才浅拷贝；没有则返回原对象（调用方靠 ``is``
    判断是否改动）。
    """
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return body
    changed = False
    out = []
    for message in messages:
        if isinstance(message, dict) and message.get("role") in _ROLE_ALIASES:
            changed = True
            out.append({**message, "role": _ROLE_ALIASES[message["role"]]})
        else:
            out.append(message)
    if not changed:
        return body
    return {**body, "messages": out}


def _neutralize_text_blocks(content: Any) -> Any:
    """对一个 message 的 ``content`` 做签名中和，返回新值或原值（未命中）。

    支持两种上游真实形态：
    - 字符串：整体按「首段」规则判；
    - 分块数组（``[{"type":"text","text":...}]``）：**逐块**按同样规则判——
      实测 ``[{"text":"clean intro"},{"text":<签名>}]`` 也会 400，所以不能
      只看第一块；非 text 块（图片等）原样保留。
    """
    if isinstance(content, str):
        return _neutralize_system_signature(content)
    if not isinstance(content, list):
        return content
    changed = False
    blocks = []
    for block in content:
        if isinstance(block, dict) and isinstance(block.get("text"), str):
            patched = _neutralize_system_signature(block["text"])
            if patched is not block["text"]:
                changed = True
                blocks.append({**block, "text": patched})
                continue
        blocks.append(block)
    return blocks if changed else content


def _neutralize_leading_system(body: dict[str, Any]) -> dict[str, Any]:
    """中和 ``body["messages"]`` 里所有会被上游扫描的客户端签名。

    扫描范围（2026-11-08 实测，见 :data:`_NEUTRALIZED_ROLES`）：
    - **所有** system 消息，不只是第一条；
    - assistant 消息；
    - 消息 content 是分块数组时，**每个** text 块都算。

    不碰 user / tool 消息：上游实测不扫这两个角色，改了只会平白篡改用户输入
    或工具结果。

    没有命中时返回**原对象**（调用方靠 ``is`` 判断是否改动，见测试
    ``test_original_body_not_mutated``）；命中才浅拷贝一层，不改入参。
    """
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return body
    patched_messages: list[Any] = []
    changed = False
    for message in messages:
        if (isinstance(message, dict)
                and message.get("role") in _NEUTRALIZED_ROLES):
            content = message.get("content")
            patched = _neutralize_text_blocks(content)
            if patched is not content:
                changed = True
                patched_messages.append({**message, "content": patched})
                continue
        patched_messages.append(message)
    if not changed:
        return body
    return {**body, "messages": patched_messages}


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


class CodeBuddyProvider(BaseProvider):
    """默认的 CodeBuddy 上游，实现 BaseProvider 接口。

    与豆包（DoubaoProvider）对称统一。CodeBuddy 的复杂转发逻辑
    （SSE 解析、DSML、工具调用、协议转换）仍由本模块的
    ``stream_upstream`` / ``collect_upstream`` / ``convert_nonstream``
    承担，本类只做「认证 + 构造上游请求 + 分派流式/非流式」。
    """

    id = "codebuddy"
    name = "CodeBuddy"
    # WorkBuddy/CodeBuddy IDE 提供每日签到（billing/meter，2026-09 从 IDE asar 反查）
    supports_checkin = True

    def __init__(self, region: str = "cn") -> None:
        # 账号归属区（cn/global）。CN 通道默认 cn；海外版（codebuddyintl）
        # 子类钉 global——两通道共用同一账号 store，但 failover/签到/额度
        # 各自只看自己区的账号，绝不互捞。
        self._region = region
        super().__init__()

    def models(self) -> list[dict[str, Any]]:
        # CodeBuddy 的模型列表由 /v1/models 统一从本地配置加载，
        # 此处返回空（不参与 provider 路由的模型合并，避免重复）。
        return []

    def health(self) -> dict[str, Any]:
        from .health import account_health

        return {"id": self.id, "name": self.name, **account_health(self._region)}

    def ensure_auth(self) -> None:
        state = get_state()
        state.ensure_auth()

    # ---- 打卡 / 额度（/ui 管理页消费，均经 asyncio.to_thread 调用） ----
    # 端点来自 WorkBuddy IDE asar 反查（2026-09）：Desktop 走 /v2 前缀的 IDE 网关。
    # ⚠️ 签到状态必须用 checkin-activity-status（活动版）——不带 /v2 的
    # checkin-status 是另一个（web/cookie）变体，Bearer 调用只会返回全空数据。
    # 签到活动有档期（如「开学季」9/1-9/15），active=false 表示当前档期未开。

    #: 额度/签到分组标签的通道名（``CodeBuddy #N · ``）。
    _quota_tag = "CodeBuddy"

    def _accounts_for_benefits(self) -> list[Any]:
        """签到/额度遍历的账号列表：**本区全量**，不剔除冷却中的。

        冷却挡的是模型转发（quota/限流退避），签到的 billing 面与它无关；
        按冷却过滤会把在冷却的账号整条从签到卡里藏掉（2026-10-07 用户实报：
        双号只显示一个、「每日」只算一半）。全量枚举后位次天然与账号快照
        一致，display_index 的对位问题也随之消失。
        海外版（region=global）只取本区账号，与 CN 互不混用（#131）。
        """
        return [a for a in creds.list_accounts() if a.region == self._region]

    def _checkin_status_from_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """把上游 checkin-activity-status envelope 收拢成统一签到状态。"""
        if payload.get("code") not in (0, None):
            raise RuntimeError(payload.get("msg") or f"code={payload.get('code')}")
        data = payload.get("data") or {}
        active = bool(data.get("active"))
        checked_in = bool(data.get("today_checked_in"))
        status: dict[str, Any] = {
            "checked_in": checked_in,
            "claimable": active and not checked_in,
            "inactive": not active,
            "streak_days": data.get("streak_days") or 0,
            "daily_credit": data.get("today_credit") or data.get("daily_credit") or 0,
            "checkin_dates": data.get("checkin_dates") or [],
            "activity_name": data.get("activity_name") or "",
            "message": payload.get("msg", ""),
        }
        # 上游只给**整个档期**（``start_time``/``end_time``，实测
        # ``2026-09-30 00:00:00`` ~ ``2026-10-15 23:59:59``），没有每日轮换
        # 字段。轮换时刻按 logs/checkin.jsonl 反推的本地零点算，并受档期约束
        # （档期最后一天之后就没有「下次」了）。因为是推断而非上游契约，
        # source 标 inferred，界面会注明。
        if active:
            next_ts = daily_reset_within_season(data.get("end_time"))
            if next_ts is not None:
                status["next_ts"] = next_ts
                status["next_ts_source"] = SOURCE_INFERRED
        else:
            # 档期未开：「下次」就是开打时刻，这个是上游给的、不用推断。
            # 档期已过时 start_time 在过去，自然算不出来（不显示，见 base 契约）。
            opens = parse_upstream_datetime(data.get("start_time"))
            if opens is not None and opens > time.time():
                status["next_ts"] = opens
                status["next_ts_source"] = SOURCE_UPSTREAM
        return status

    def _checkin_status_for_account(
            self, acct: Any, *, index: int, multi: bool) -> tuple[dict[str, Any] | None, str]:
        """单账号签到状态查询。返回 ``(status, error)``：查询失败时 status 为
        None、error 带截断后的原因（进 per-account 明细的 title，光「查询失败」
        说不清是 token 过期还是网络问题）。"""
        try:
            payload = creds.api_post_as(acct.id, "/v2/billing/meter/checkin-activity-status")
            st = self._checkin_status_from_payload(payload)
        except Exception as e:  # noqa: BLE001 — 单账号失败不该让整页 500
            log.warning("codebuddy 签到状态查询失败（%s）: %s", acct.id, e)
            return None, str(e)[:120]
        if multi:
            st["message"] = f"{self._quota_tag} #{index} · {st.get('message') or ''}".strip()
        return st, ""

    def checkin_status(self) -> dict[str, Any] | None:
        """查今日签到状态。多账号**都查**，聚合：任一账号可领→可领；
        全部已签→已签；个别账号失败只在日志记、不阻塞整页（与 trae/qoder 一致）。"""
        accounts = self._accounts_for_benefits()
        if not accounts:
            return {"checked_in": False, "claimable": False, "inactive": False,
                    "message": "暂无已登录账号；先在账号面板登录"}
        if len(accounts) == 1:
            # 单账号直通：不带 accounts 明细（徽标本身就是它的状态，逐账号
            # 展开纯属噪音；与 trae 单账号分支对称）
            st, err = self._checkin_status_for_account(accounts[0], index=1, multi=False)
            if st is None:
                return {"checked_in": False, "claimable": False,
                        "message": err or "查询失败"}
            return st

        # 多账号：逐账号查询（串行即可——管理页轮询频率低，没必要开线程池），
        # 聚合任一可领 / 全部已签；per-account 明细放 ``accounts``（管理页签到卡
        # 逐账号渲染「#N 已签 / 可领 / 查询失败」）。
        claimable_accts: list[str] = []
        signed_accts: list[str] = []
        failed_accts: list[str] = []
        acct_details: list[dict[str, Any]] = []
        enabled_any = False
        total_daily = 0.0  # 「每日 +X」chip 用：多账号显示总和（前端带「（N账号）」）
        # 展示序号一律取 failover.display_index(self._region)（与 /ui 账号
        # 快照同源；区内编号）。accounts 已是本区全量列表、与区内快照位次
        # 一致，但序号仍从同一来源取——别处的子集过滤（历史教训）不能再把
        # 位次对歪。
        didx = failover.display_index(self._region)
        for pos, acct in enumerate(accounts, 1):
            i = didx.get(acct.id, pos)
            # 显示名 alias 优先（管理页 ✎ 改的名）；id 一并下发——明细行的
            # ✎ 改名按钮要拿它定位账号。
            name = acct.alias or acct.nickname or acct.uid or acct.id
            st, err = self._checkin_status_for_account(acct, index=i, multi=True)
            if st is None:
                failed_accts.append(f"#{i}")
                acct_details.append({"index": i, "id": acct.id, "name": name,
                                     "error": err or "查询失败"})
                continue
            if not st.get("inactive"):
                enabled_any = True
            if isinstance(st.get("daily_credit"), (int, float)):
                total_daily += st["daily_credit"]
            if st.get("claimable"):
                claimable_accts.append(f"#{i}")
            elif st.get("checked_in"):
                signed_accts.append(f"#{i}")
            acct_details.append({
                "index": i,
                "id": acct.id,
                "name": name,
                "checked_in": bool(st.get("checked_in")),
                "claimable": bool(st.get("claimable")),
                "inactive": bool(st.get("inactive")),
                "daily_credit": st.get("daily_credit"),
            })
        status: dict[str, Any] = {
            "checked_in": bool(signed_accts) and not claimable_accts,
            "claimable": bool(claimable_accts),
            "inactive": not enabled_any and not claimable_accts and not signed_accts,
            "message": "",
            "accounts": acct_details,
        }
        if claimable_accts:
            status["message"] = f"账号 {'、'.join(claimable_accts)} 可领"
        elif signed_accts:
            status["message"] = f"账号 {'、'.join(signed_accts)} 已签"
        if failed_accts:
            status["message"] = (status["message"] + " " if status["message"] else "") + \
                f"（{len(failed_accts)}/{len(accounts)} 个账号查询失败）"
        if total_daily:
            status["daily_credit"] = total_daily
        if enabled_any:
            status["next_ts"] = next_daily_reset()
            status["next_ts_source"] = SOURCE_INFERRED
        return status

    def checkin_claim(self) -> dict[str, Any] | None:
        """领取今日签到积分。多账号**每个都领**，但先问一句谁真的可领。

        2026-11-07 用户实报：4 个号里只有 1 个没打，点一下等了一分钟。原因是
        这里对着**全部**账号无脑 claim：已签的号各吃一次 400（「今天已签到」），
        而多账号之间又有 ``_CHECKIN_THROTTLE_S`` 的串行间隔——4 个号就是 3 次
        4 秒的等待，加上逐个上游往返，点一次要一分钟。可领与否本来就在
        ``checkin_status`` 里查得到（管理页正显示着），没必要拿 claim 去试错。

        所以先逐号查状态、**只对可领的号**发 claim；已签/无活动的号直接跳过，
        不占一次上游请求、也不占一个节流间隔。节流间隔只在真正要 claim 的账号
        之间生效（连续两个「该打的号」之间才需要像人一样歇一拍）。

        单个账号失败（网络/token）不阻塞其它账号，各自容错；汇总
        ``extra_credits`` 为各账号实领之和。本方法经 benefits 层
        ``asyncio.to_thread`` 跑，sleep 不阻塞事件循环。
        """
        accounts = self._accounts_for_benefits()
        if not accounts:
            # 枚举不剔除冷却，空列表=真没有账号，别把用户往冷却排查上带
            raise RuntimeError("暂无已登录账号；先在账号面板登录再打卡")

        didx = failover.display_index(self._region)
        # 先探明「谁可领」。查不到状态的号按「可领」处理（宁可多打一次也不
        # 漏签）：状态查询失败通常是网络抖动，直接跳过会让用户以为签过了。
        #
        # 并发探测：这是**只读**查询，各账号互不相干，串行等于把 4 个往返叠成
        # 4 倍延迟；串行节流的理由（上游对短窗口连打有频控）针对的是 claim
        # 这种会改状态的写操作，不该拖累读。线程池上限按账号数取，别开大。
        claimable: list[Any] = []
        # 记下每号的状态快照：已签的号后面要用它的 daily_credit 兜底金额
        # （本次没 claim 就拿不到实领数），省掉再查一遍上游。
        status_of: dict[str, dict[str, Any]] = {}
        if len(accounts) == 1:
            st = None
            try:
                st, _err = self._checkin_status_for_account(
                    accounts[0], index=didx.get(accounts[0].id, 1), multi=False)
            except Exception:  # noqa: BLE001 — 查询失败按可领处理
                st = None
            if st:
                status_of[accounts[0].id] = st
            if st is None or st.get("claimable") or not (
                    st.get("checked_in") or st.get("inactive")):
                claimable.append(accounts[0])
        else:
            with ThreadPoolExecutor(max_workers=min(len(accounts), 8)) as pool:
                futs = {pool.submit(self._checkin_status_for_account, acct,
                                    index=didx.get(acct.id, 1), multi=False): acct
                        for acct in accounts}
                for fut in futs:
                    acct = futs[fut]
                    try:
                        st, _err = fut.result()
                    except Exception:  # noqa: BLE001 — 查询失败按可领处理
                        st = None
                    if st:
                        status_of[acct.id] = st
                    if st is None or st.get("claimable") or not (
                            st.get("checked_in") or st.get("inactive")):
                        claimable.append(acct)
            # 保持账号原顺序，明细与节流节奏才可预期
            order = {a.id: n for n, a in enumerate(accounts)}
            claimable.sort(key=lambda a: order.get(a.id, 0))

        if len(accounts) == 1:
            # 单账号直通：不带 accounts 明细（与 checkin_status 的单账号分支对称）
            acct = accounts[0]
            payload = creds.api_post_as(acct.id, "/v2/billing/meter/daily-checkin")
            if payload.get("code") not in (0, None):
                raise RuntimeError(payload.get("msg") or f"code={payload.get('code')}")
            data = payload.get("data") or {}
            return {
                "checked_in": True,
                "extra_credits": data.get("credit") or data.get("today_credit") or data.get("daily_credit"),
                "streak_days": data.get("streak_days") or 0,
                "message": payload.get("msg", ""),
            }

        total_credits: float = 0.0
        any_claimed = False
        messages: list[str] = []
        acct_details: list[dict[str, Any]] = []
        skipped = [a for a in accounts if a not in claimable]
        # 被跳过的号也进明细：前端逐号渲染，不能让它们凭空消失
        for acct in skipped:
            i = didx.get(acct.id, 1)
            name = acct.alias or acct.nickname or acct.uid or acct.id
            acct_details.append({"index": i, "id": acct.id, "name": name,
                                 "ok": True, "skipped": True,
                                 "message": "今日已签到"})
        # 只有真正要 claim 的账号之间才需要节流
        for pos, acct in enumerate(claimable, 1):
            i = didx.get(acct.id, 1)
            name = acct.alias or acct.nickname or acct.uid or acct.id
            tag = f"#{i}"
            # 串行节流：从第 2 个**可领**账号起先等一段再打（上游活动接口对
            # 短窗口连打有频控）。异常路径同样等：哪怕上一个账号失败，下一个
            # 也照常歇一拍，节奏一致才像「人在操作」。
            if pos > 1:
                time.sleep(_CHECKIN_THROTTLE_S)
            try:
                payload = creds.api_post_as(acct.id, "/v2/billing/meter/daily-checkin")
            except Exception as e:  # noqa: BLE001 — 单账号失败不阻塞其它账号
                log.warning("codebuddy 签到领取失败（%s）: %s", acct.id, e)
                messages.append(f"{tag} 失败：{str(e)[:60]}")
                acct_details.append({"index": i, "id": acct.id, "name": name,
                                     "ok": False, "message": str(e)[:60]})
                continue
            if payload.get("code") not in (0, None):
                msg = str(payload.get("msg") or f"code={payload.get('code')}")[:60]
                messages.append(f"{tag} 失败：{msg}")
                acct_details.append({"index": i, "id": acct.id, "name": name,
                                     "ok": False, "message": msg})
                continue
            data = payload.get("data") or {}
            granted = (data.get("credit") or data.get("today_credit")
                       or data.get("daily_credit") or 0)
            try:
                total_credits += float(granted)
            except (TypeError, ValueError):
                pass
            any_claimed = True
            messages.append(f"{tag} 已领 {granted or ''}".strip())
            acct_details.append({"index": i, "id": acct.id, "name": name,
                                 "ok": True, "credits": granted,
                                 "message": str(payload.get("msg") or "")[:60]})
        # 明细按展示序号排回去，与 checkin_status 的口径一致
        acct_details.sort(key=lambda d: d["index"])
        if not claimable:
            messages.append("今日均已签到")
        # 已签的号（本次没 claim）拿不到「实领数」，但它们在签到状态里带着
        # ``daily_credit``——签到日领的就是这个数，用它补上，比留空准确：
        # 留空会让日历/明细显示「—」，看着像当天没签到（2026-11-08 用户实报：
        # codebuddy 明明签了，日历却是空的）。
        #
        # 必须**逐号**补，不能「total 为 0 才补」：混合场景下（partial claim，
        # 比如 3 个号里 1 个刚可领、2 个已签）已领的部分让 total > 0，按 total
        # 判断就会整批跳过，最后只记到那 1 个号的量、少算已签的那些。
        for acct in skipped:
            st = status_of.get(acct.id) or {}
            per = st.get("daily_credit") or st.get("today_credit")
            if not per:
                continue
            try:
                total_credits += float(per)
            except (TypeError, ValueError):
                pass
        return {
            "checked_in": any_claimed or not claimable,
            # 已签的号也计入（见上）；真的一个数都拿不到才是 None
            "extra_credits": total_credits or None,
            "message": "；".join(messages) or "没有可领取的账号",
            "accounts": acct_details,
        }

    def quota(self) -> dict[str, Any] | None:
        """查询积分资源包汇总（get-user-resource-summary）：每个包给周期额度，
        单位 credits；多账号逐个查，各账号条目带 ``CodeBuddy #N · `` 前缀供前端
        分组；个别账号失败插 ``query_failed`` 说明条（benefits 层认这个标记走
        短缓存）。

        ⚠️ 资源汇总走无前缀路径（/v2 下反而 404），与签到接口的前缀规则相反。

        查询过程中顺带做一件事：**把额度耗尽的账号自动调到顺位末尾**（用户
        2026-11-08 要求）。判定见 :meth:`_exhausted_accounts`。
        """
        accounts = self._accounts_for_benefits()
        if not accounts:
            log.warning("codebuddy 额度查询失败: 无本区账号")
            return None
        multi = len(accounts) > 1
        # 展示序号取 failover.display_index(self._region)（与 /ui 账号快照
        # 同源，理由同 checkin_status：额度块按序号对上账号后 ✕ 删除/▲▼ 顺位
        # 拿到的才是同一个账号，删号是不可逆的）。
        didx = failover.display_index(self._region)
        items: list[dict[str, Any]] = []
        failed: list[str] = []
        # 账号 id -> 该账号所有包的剩余总量（只收查询成功的）
        remaining_by_id: dict[str, float] = {}
        level = None
        for pos, acct in enumerate(accounts, 1):
            i = didx.get(acct.id, pos)
            try:
                packs, lv = self._quota_one_account(acct)
            except Exception as e:  # noqa: BLE001 — 单账号失败不阻塞整页
                log.warning("codebuddy 额度查询失败（%s）: %s", acct.id, e)
                failed.append(f"#{i}")
                continue
            if level is None:
                level = lv
            remaining_by_id[acct.id] = sum(
                float(p.get("remaining") or 0) for p in packs)
            prefix = f"{self._quota_tag} #{i} · " if multi else ""
            items.extend({"label": f"{prefix}{p['label']}", **{k: v for k, v in p.items() if k != "label"}}
                         for p in packs)
        # 额度耗尽 → 自动排到顺位末尾。放在聚合之后、返回之前：此时一轮查询
        # 已经完整，不会出现「查到一半就动顺位」导致序号错位。
        self._demote_exhausted_accounts(accounts, remaining_by_id)
        # 顺带把剩余量喂给负载均衡的权重表：额度页/后台预热每查一轮就刷新一次
        # 分布，转发路径直接读，不必自己再打计费接口。
        lb_mod.weights_from_items(self.id, remaining_by_id)
        if failed:
            items.insert(0, {
                "label": f"{self._quota_tag} 额度查询失败",
                "used": None, "total": None,
                "remaining": f"{len(failed)}/{len(accounts)} 个账号取不到额度"
                             f"（{'、'.join(failed)}）",
                "percent": None, "reset_ts": None,
                "query_failed": True,
            })
        return {"items": items, "sum_items": True, "level": level}

    def _demote_exhausted_accounts(self, accounts: list[Any],
                                   remaining_by_id: dict[str, float]) -> None:
        """把额度耗尽的账号挪到顺位末尾（写回 index.json 的 priority）。

        判定：**所有包剩余合计 <= 0**（``_EXHAUSTED_REMAINING`` 同口径的
        0.05 阈值——界面 ``fmtNum`` 会把它显示成「剩 0」，判空口径必须对齐
        展示精度，否则用户看到「剩 0」却还排在第一位）。

        - 只调**本次查询成功**的账号：查不到的账号 `remaining_by_id` 里没有
          条目，绝不因为「没查到」就把它贬到最后（那会把网络抖动变成路由变化）。
        - 保持其余账号的相对顺序不变，多个耗尽账号按原顺序追加到末尾。
        - 只在**顺序真的会变**时才写盘，避免每次额度查询都重写 index.json
          （额度查询是高频动作，无谓写盘会让 index.json 的 mtime 一直跳）。
        - 写盘失败只记日志、不影响额度返回：调顺位是附带优化，不该让整页失败。
        """
        if len(accounts) < 2:
            return
        exhausted: list[str] = []
        alive: list[str] = []
        for acct in accounts:
            if acct.id not in remaining_by_id:
                alive.append(acct.id)   # 查询失败：不动它
            elif remaining_by_id[acct.id] <= _EXHAUSTED_REMAINING:
                exhausted.append(acct.id)
            else:
                alive.append(acct.id)
        if not exhausted:
            return
        # 已经是「活的在前、死的在后」就不用动
        current = [a.id for a in accounts]
        desired = alive + exhausted
        if current == desired:
            return
        try:
            creds.reorder_accounts(desired, self._region)
        except Exception as exc:  # noqa: BLE001 - 调序失败不影响额度展示
            log.warning("codebuddy 额度耗尽自动调序失败: %s", type(exc).__name__)
            return
        log.info("codebuddy 额度耗尽，已自动调到顺位末尾: %s",
                 "、".join(exhausted))


    def _quota_one_account(self, acct: Any) -> tuple[list[dict[str, Any]], str | None]:
        """单账号额度查询：``(packs, level)``。"""
        payload = creds.api_post_as(acct.id, "/billing/meter/get-user-resource-summary")
        if payload.get("code") not in (0, None):
            raise RuntimeError(payload.get("msg") or f"code={payload.get('code')}")
        data = payload.get("data") or {}
        sub_code = data.get("SubscriptionPackageCode") or ""
        expiry = self._package_expiry_map(acct)

        def to_float(v) -> float | None:
            try:
                return round(float(v), 2) if v not in (None, "") else None
            except (TypeError, ValueError):
                return None

        packs = []
        for p in data.get("Packages") or []:
            used, total, remain = (to_float(p.get("CycleUsedCapacity")),
                                   to_float(p.get("CycleTotalCapacity")),
                                   to_float(p.get("CycleRemainCapacity")))
            if total is None:
                continue
            if used is None:
                used = 0.0
            if remain is None:
                remain = round(total - used, 2)
            # 明细这里**必须遍历全部包**：这个 break 早先写在循环里（原先还
            # 兼着做合计累加），于是一旦包多于 4 个，明细就在断点处结束，且
            # 标题行合计只加了前 4 个——显示的剩余比账号实际少一截，用户从
            # 界面上看不出还有包没算进来。现在合计交给前端（``sum_items``），
            # 但明细照样不能截断：后端砍掉的条目前端无从得知，几个包会被
            # 永久藏起来。
            #
            # 明细这里**不再截断**（原先 ``if len(packs) < 4``）：后端砍掉的
            # 条目前端无从得知，几个包被永久藏起来。展示条数交给前端折叠
            # （``benefits.js`` 的 quotaItemsHtml：只铺没花完的 + 超限收起），
            # 那里有展开入口、用户想看能看全；后端只要如实给数据。
            packs.append({
                "label": "订阅套餐" if p.get("PackageCode") == sub_code else "资源包",
                "used": used, "total": total, "remaining": remain,
                "percent": round(used / total * 100) if total else 0,
                # 上游 ``Packages[]`` 只有周期容量字段（CycleUsed/Total/
                # Remain/CapacityUnit），没有任何日期字段（2026-10-03 实测）。
                # 有效期（expire_ts）改从 ``get-user-resource`` 逐包聚合而来
                # （见 :meth:`_package_expiry_map`）；聚合接口失败时拿不到就
                # 恒 None，条目照出——有效期是补充信息，不能把它变成整卡
                # 失败的理由。重置时间依然无从谈起（周期按发放时刻滚动，
                # 各包互不相同，单一 reset_ts 表达不了）。
                "reset_ts": None,
                "expire_ts": expiry.get(p.get("PackageCode") or ""),
                "unit": "credit",
            })
        # 不再造一条「积分余额合计」明细：它是标题行的信息（前端 quotaHeadSum
        # 已能用 ``sum_items`` 把各包加总出来），多铺一行明细反而与其它通道
        # 不一致（用户 2026-10-03：「其它的都没有」）。声明 sum_items 让前端
        # 自己合计，明细就只剩真正的各资源包。
        return packs, ("pro" if data.get("IsPaidUser") else "free")

    #: ``get-user-resource`` 单页最大条数（裂变包一日一实例，41+ 条是常态，
    #: 两页拿全即可；超出按 TotalCount 继续翻）。
    _RESOURCE_PAGE_SIZE = 100
    #: 资源实例翻页的硬上限：超过按截断处理（有效期取已见实例的），不无限翻。
    _RESOURCE_MAX_ITEMS = 1000

    def _package_expiry_map(self, acct: Any) -> dict[str, int]:
        """逐包的资源包有效期（epoch 秒），键是 PackageCode；拿不到返回空表。

        汇总接口（get-user-resource-summary）没有日期字段，有效期要从
        ``/billing/meter/get-user-resource``（资源实例列表，WorkBuddy web
        「我的资源」同源，2026-10-23 实测 200）聚合：

        - 每条实例是一个订单周期（裂变包一天一条），带 ``CycleEndTime``
          （本周期作废时刻）与 ``Status``（0=生效中，3=已耗尽/已结束）。
        - 上游 summary 的 CycleTotal/Remain = **全部实例**（含已耗尽）的
          周期容量之和（实测对账一致），所以明细里那份额度是「账号当前的
          总盘子」。用户要的有效期是「现在还能用的这份额度到哪天作废」，
          口径取**生效中（Status=0）实例里最晚的 CycleEndTime**——它对
          订阅包等于月结周期结束、对裂变包等于最近一次发放的窗口结束。
          没有生效实例时退全实例最晚值（包还在盘子里，只是当前周期用完，
          界面照样该有个日期）。
        - ``ExpiredTime``（发放后固定过期）与这里无关：已耗尽实例的它
          全在过去，不解释当前余量还能用多久，不采用。
        - 任何失败（404/风控/形状变了）都吞成空表：summary 主数据照常
          出条目，只是没有「N 天后到期」。这是**第二数据源**，不能让它
          有把整卡额度打挂的能力。
        """
        try:
            expiry: dict[str, int] = {}
            all_ends: dict[str, list[int]] = {}
            offset = 0
            while offset < self._RESOURCE_MAX_ITEMS:
                payload = creds.api_post_as(
                    acct.id, "/billing/meter/get-user-resource",
                    {"Offset": offset, "Limit": self._RESOURCE_PAGE_SIZE})
                if payload.get("code") not in (0, None):
                    log.warning("codebuddy 资源实例查询失败（%s）: %s",
                                acct.id, payload.get("msg") or payload.get("code"))
                    return {}
                # api_post_as 拿的是未解包 envelope，实测形状恒为
                # {data: {Response: {Data: {TotalCount, Accounts}}}}；形状变了
                # 拿不到 rows/total 就自然落「空 rows → 下一轮 break」，或被
                # 外层 except 吞成空表——有效期不显示，额度数字照常。
                d = (((payload.get("data") or {}).get("Response") or {})
                     .get("Data") or {})
                rows = d.get("Accounts") or []
                total = d.get("TotalCount") or 0
                for it in rows:
                    if not isinstance(it, dict):
                        continue
                    code = it.get("PackageCode") or ""
                    if not code:
                        continue
                    end = parse_upstream_datetime(it.get("CycleEndTime"))
                    if end is None:
                        continue
                    if it.get("Status") == 0:
                        cur = expiry.get(code)
                        if cur is None or end > cur:
                            expiry[code] = end
                    all_ends.setdefault(code, []).append(end)
                offset += len(rows)
                if not rows:
                    if offset < total:
                        # 页提前空了但 TotalCount 声称还有:Limit 被上游忽略
                        # 或计数虚高。不空转——照常收手,留条日志可观察。
                        log.warning("codebuddy 资源实例翻页提前终止（%s）: "
                                    "offset=%d < TotalCount=%d",
                                    acct.id, offset, total)
                    break
                if offset >= total:
                    break
            # 没有生效实例的包退全实例最晚周期（见上）；全空的丢弃。
            for code, ends in all_ends.items():
                if code not in expiry and ends:
                    expiry[code] = max(ends)
            return expiry
        except Exception as e:  # noqa: BLE001 — 第二数据源失败不阻塞额度卡
            log.warning("codebuddy 资源包有效期查询失败（%s）: %s", acct.id, e)
            return {}


    def _quota_account_ids(self) -> dict[str, str]:
        """额度标签序号（``#N``，字符串）→ 账号 id，供负载均衡把权重落到人头上。

        编号口径取 ``failover.display_index``（额度标签的 ``#N`` 就是它产生的），
        不是 ``enumerate`` 的位次——codebuddy 的额度查询用 display_index 对齐
        面板快照，两者可能不同源（删号会留下 priority 空洞）。
        """
        try:
            didx = failover.display_index(self._region)
        except Exception:  # noqa: BLE001
            return {}
        return {str(v): str(k) for k, v in (didx or {}).items()}

    def quota_epoch(self) -> str:
        """quota 缓存代：账号列表一变（登录新号/删号/换顺位）旧快照就该作废。"""
        return quota_epoch_from(creds.list_accounts)

    # ---- 计费流水（WorkBuddy web「使用记录」同源接口，2026-09-06 实测） ----

    def usage_records(
        self,
        start: str = "",
        end: str = "",
        page_num: int = 1,
        page_size: int = 20,
        account_id: str = "",
    ) -> dict[str, Any]:
        """按请求粒度的积分消耗流水（/billing/meter/get-user-request-usage）。

        端点来自 WorkBuddy web（/profile/plans-usage 页 XHR 反查）。与签到/
        资源汇总同族：走 IDE 插件 Bearer 认证即可，**无需网页 cookie**；
        copilot.tencent.com 与 www.workbuddy.cn 同路径均实测 200。

        记录字段对应网页「使用记录」列：credit=实扣积分、model、client、
        requestTime、input（prompt 原文/截断）、requestId（crb-…）。
        start/end 格式 "YYYY-MM-DD HH:MM:SS"，缺省为最近 7 天。

        多账号：``account_id`` 给出时查指定账号；缺省查 failover 首账号
        （暂无 UI 消费方，管理接口 curl 即可查，暂不做跨账号聚合）。

        用途预留：管理页消费流水视图；或按 requestTime/model 把流水 credit
        回填 metrics，对上游 usage 缺失实扣的请求做对账。
        """
        if not account_id:
            accounts = creds.list_accounts()
            if not accounts:
                raise RuntimeError("codebuddy 没有任何账号（先 `buddy login codebuddy`）")
            account_id = accounts[0].id
        if not end:
            end = time.strftime("%Y-%m-%d %H:%M:%S")
        if not start:
            start = time.strftime("%Y-%m-%d %H:%M:%S",
                                  time.localtime(time.time() - 7 * 86400))
        body = {
            "startTime": start,
            "endTime": end,
            "pageNum": max(1, int(page_num)),
            "pageSize": min(100, max(1, int(page_size))),
        }
        payload = creds.api_post_as(account_id, "/billing/meter/get-user-request-usage", body)
        if payload.get("code") not in (0, None):
            raise RuntimeError(payload.get("msg") or f"code={payload.get('code')}")
        data = payload.get("data") or {}
        records = []
        for r in data.get("data") or []:
            if not isinstance(r, dict):
                continue
            records.append({
                "request_id": r.get("requestId"),
                "credit": r.get("credit"),
                "model": r.get("model"),
                "client": r.get("client"),
                "request_time": r.get("requestTime"),
                "input": (r.get("inputTrunc") or r.get("input") or "")[:200],
            })
        return {"total": data.get("total") or len(records), "records": records}

    async def forward(
        self,
        body: dict[str, Any],
        protocol: str,
        original: dict[str, Any] | None = None,
    ) -> StreamingResponse | JSONResponse:
        diagnostic("upstream_request", protocol=protocol, **body_summary(body))

        stream = bool(body.get("stream"))
        upstream_body = dict(body)

        # 归一化 tool_choice：object 形式 → 函数名字符串（上游只接受 string）
        if "tool_choice" in upstream_body:
            upstream_body["tool_choice"] = _normalize_tool_choice(upstream_body["tool_choice"])

        # 海外版风控：messages 第一条必须是 system，否则 11128 整单被拦
        # （2026-10-15 实测，仅 www.codebuddy.ai）。CN 不碰。
        if self._region == "global" and "messages" in upstream_body:
            upstream_body["messages"] = _ensure_leading_system(upstream_body["messages"])

        # ⚠ 以下两步的顺序**不能调换**（踩过一次）：
        #   1) 先把 developer 降级成 system —— 上游不认 developer，连干净内容
        #      都 400/11128（dsh 0.2.2 起的默认角色）；
        #   2) 再扫签名 —— 降级后的那条 system 才在扫描范围内。
        # 反过来写的话，降级前它是 developer（不在扫描名单里）、降级后又没人扫，
        # 签名照样漏过去。详见文件上方「11128 渠道校验：踩坑档案」。
        upstream_body = _demote_developer_role(upstream_body)
        upstream_body = _neutralize_leading_system(upstream_body)

        # 应用脱敏处理（脱敏开关是全局 state 的，与账号无关，循环外做一次）
        state = get_state()
        if state.enable_desensitize:
            upstream_body = desensitize_body(upstream_body, compact_harness=True)

        # 始终以流式方式请求上游（聚合或转发）
        upstream_body["stream"] = True
        upstream_body.setdefault("stream_options", {"include_usage": True})

        # ---- 多账号 failover：按顺位试可用账号，账号级错误冷却换号 ----
        # 带上 model：单模型限流（code 6004）的账号不该再被选中，但账号本身
        # 仍可用于其它模型（见 failover.mark_model_cooldown）。
        accounts = failover.available_accounts(
            self._region, model=str(upstream_body.get("model") or "") or None)
        # 负载均衡（额度页开关，用户 2026-11-10 需求）：开启后不再固定从顺位
        # 第一开始，而是在**已通过过滤的**这批账号里按剩余积分加权抽一次排列。
        # 过滤（冷却/区/单模型限流）与关掉时完全一致——本步只改顺序。
        accounts = lb_mod.reorder(
            get_state(), self.id, accounts,
            model=str(upstream_body.get("model") or "") or None)
        if not accounts:
            hint = "" if self._region == "cn" else "（海外版）"
            model = str(upstream_body.get("model") or "")
            # 空候选有两种成因，**两种都要报出来**——只报一种会让用户照着错的
            # 方向干等：
            #
            #   a) 账号级冷却（额度耗尽 / 凭据失效）：等一会儿或充值就好，
            #      ``cooldown_report()`` 有内容；
            #   b) 该模型在这个账号上没有权限（400/11158）：打的是
            #      ``(账号, 模型)`` 复合键，``cooldown_report()`` **查不到**
            #      （它只查账号级键），所以这一条必须单独查、单独说。
            #
            # 为什么两种要同时报：混合场景下（付费号额度耗尽 + 免费号无权限）
            # 两边都非空，只报冷却会让用户以为「充钱/等待」能解决，可权限那部分
            # 永远好不了。2026-11-24 glm-5.4 上线后这是常态：免费号第一次请求
            # 就被打成复合冷却，付费号又常常额度见底。
            account_report = failover.cooldown_report()
            denied = ([a.id for a in failover.list_accounts()
                       if failover.model_cooldown_left(a.id, model)[0] > 0]
                      if model else [])
            if denied:
                parts = [f"{len(denied)} 个账号被上游判为「套餐不支持该模型」"
                         "（code 11158，需付费账号）"]
                if account_report:
                    parts.append(f"另有账号在冷却：{account_report}")
                raise HTTPException(
                    status_code=429,
                    detail={"error": {
                        "message": (f"codebuddy{hint} 没有账号能调用模型 {model}："
                                    + "；".join(parts)
                                    + "。权限问题等待不会恢复——请换模型，"
                                      "或给该通道加一个付费账号。"),
                        "type": "model_not_allowed"}})
            raise HTTPException(
                status_code=429,
                detail={"error": {
                    "message": (f"codebuddy{hint} 所有账号均在冷却中：{account_report}"
                                "；额度冷却到点自动恢复"),
                    "type": "rate_limit_error"}})
        last_exc: BaseException | None = None
        try:
            for i, acct in enumerate(accounts):
                try:
                    return await self._forward_once(
                        upstream_body, protocol, original, acct.id, stream)
                except HTTPException as e:
                    last_exc = e
                    # 账号级错误（401 凭据失效 / 429 额度）且还有下一个账号：
                    # 冷却换号；其余错误（502 通道级/业务 4xx）换号无意义，直接透传。
                    #
                    # 429 要再细分一层：``6004`` 是**单模型**限流（提示原文
                    # 「您也可以切换其他模型继续使用」），同账号换模型照常能用。
                    # 对它只冷却 (账号, 模型) 这一格、**不冷却账号**，但照样换号
                    # ——别的账号可能没被限。以前一律按账号级处理，导致一次 kimi
                    # 限流把 6 个账号全冷却 5 分钟，连 deepseek 都用不了。
                    if _is_account_error(e) and i < len(accounts) - 1:
                        if _is_model_scoped_429(e):
                            failover.mark_model_cooldown(
                                acct.id, str(upstream_body.get("model") or ""),
                                reason=f"HTTP 429 单模型限流: {str(e.detail)[:100]}")
                        else:
                            failover.mark_cooldown(
                                acct.id, quota=e.status_code == 429,
                                reason=f"HTTP {e.status_code}: {str(e.detail)[:120]}")
                        continue
                    # 400 + 11158「该账号套餐不支持该模型」：不是账号坏了，是这一格
                    # 没授权。换号（别的号可能是付费账号）并只冷却 (账号, 模型)，
                    # 否则一个能用的付费号排在后面永远轮不到，用户看到的就是
                    # 「模型在目录里却一直 400」。
                    if _is_model_not_allowed(e) and i < len(accounts) - 1:
                        failover.mark_model_cooldown(
                            acct.id, str(upstream_body.get("model") or ""),
                            reason=f"HTTP 400 账号套餐不支持该模型: {str(e.detail)[:100]}")
                        continue
                    raise
        except HTTPException as e:
            # 渠道级风控拦截（400 + 11128）：换账号没用，但**整条通道**该歇一会。
            # 流式路径的异常在 ``_forward_once`` 的首事件闸门里抛出、绕过了上面
            # 内层循环的 ``except HTTPException``，**到不了这里**——所以它由
            # ``_forward_once`` → ``_note_channel_block`` 自己记一笔（两处都标记
            # 是幂等的）。
            if _exc_is_channel_block(e):
                _note_channel_block(self.id, e)
            # 走到这是「最后一个账号也失败」或「非账号级错误透传」。anthropic 协议
            # 的错误体用标准形状（Claude Code 等 SDK 靠它渲染错误）；openai 协议
            # 维持「抛 HTTPException → 外层 exception handler 转 JSON」不变。
            if protocol == "anthropic":
                return JSONResponse(
                    status_code=e.status_code,
                    content={
                        "type": "error",
                        "error": {"type": "api_error", "message": str(e.detail)},
                    },
                )
            raise
        # 全部账号失败（循环正常跑完不该到这，兜底）
        raise last_exc or HTTPException(status_code=429, detail=failover.cooldown_report())

    async def _forward_once(
        self,
        upstream_body: dict[str, Any],
        protocol: str,
        original: dict[str, Any] | None,
        account_id: str,
        stream: bool,
    ) -> StreamingResponse | JSONResponse:
        """单账号实际转发（forward 的 failover 循环体）。"""
        # token 与 cred 同源拿取（headers 需要 uid/enterprise_id/machine_id 等
        # 账号级身份）；刷新是同步 httpx，放线程池避免阻塞事件循环。
        try:
            token, cred = await asyncio.to_thread(creds.ensure_account_token, account_id)
        except creds.AuthError as exc:
            raise HTTPException(
                status_code=401,
                detail={"error": {"message": f"codebuddy 账号 {account_id} 凭据不可用: {exc}",
                                  "type": "authentication_error"}}) from exc
        # metrics 账号归属（observability._instrument 预置的 holder dict；
        # 直接 forward 的调用方可能没有，判空跳过）
        meta = ACCOUNT_META.get()
        if isinstance(meta, dict):
            meta["account"] = account_id

        headers = {
            "User-Agent": "Mozilla/5.0 (compatible; Genie-IDE/1.0)",
            **creds.auth_headers_from_cred({**cred, "token": token}),
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        url = creds.endpoint(str(cred.get("region") or "cn")) + "/v2/chat/completions"

        # 🔍 调试：输出实际发送的IDE识别headers
        state = get_state()
        if state.logger:
            ide_headers = {k: v for k, v in headers.items()
                           if k.startswith("X-IDE-") or k == "X-Product-Version" or k == "X-Machine-Id"}
            diagnostic("upstream_ide_headers", account=account_id, **ide_headers)

        if stream:
            # 流式：直接转发。经包命名空间延迟解析而非模块顶层导入：测试以
            # monkeypatch.setattr(codebuddy_provider, "stream_upstream", ...) 打
            # 补丁时（见 test_endpoints_smoke），这里必须取到补丁后的对象。
            from buddy_proxy.codebuddy_provider import stream_upstream

            raw_gen = stream_upstream(url, headers, upstream_body, protocol, original)
            # 首事件闸门：预驱动到第一个 yield 再决定放行还是换号。
            # stream_upstream 撞非 200 时**首个 yield 就是错误帧**（吐完即
            # return）——此刻 StreamingResponse 还没建、客户端一个字节都没收到，
            # 把错误帧还原成 HTTPException 抛回 failover 循环可安全换号（防假
            # 成功：若直接放行，下游收到的是 200 SSE + error 事件，且换号机会
            # 就此丢失）。见到正常首块即 committed：缓冲重放 + 续跑，绝不重试。
            try:
                first = await raw_gen.__anext__()
            except StopAsyncIteration:
                first = None
            if first is not None:
                err_exc = _error_frame_to_exception(first, protocol)
                if err_exc is not None:
                    await raw_gen.aclose()
                    # 这里抛出的异常绕过 failover 内层循环的 except，直接到
                    # ``forward`` 的外层；渠道封禁必须在此标记，否则整条通道
                    # 不会进冷却、model_order 每次都白撞第一档（2026-11-07）。
                    if _exc_is_channel_block(err_exc):
                        _note_channel_block(self.id, err_exc)
                    raise err_exc

            async def _replay():
                if first is not None:
                    yield first
                async for chunk in raw_gen:
                    yield chunk

            return StreamingResponse(
                _replay(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "Connection": "close"},
            )
        else:
            # 非流式：聚合后返回（延迟解析理由同上）。collect_upstream 撞非 200
            # 在返回前 raise HTTPException(status_code=…)，failover 循环接得住，
            # 这里**必须让它 raise**、不能吞成 JSONResponse——否则撞错的账号
            # 不会被冷却、也不会换下一个账号。
            from buddy_proxy.codebuddy_provider import collect_upstream, convert_nonstream

            collected = await collect_upstream(url, headers, upstream_body, protocol)
            return JSONResponse(content=convert_nonstream(collected, protocol, original))


# 默认 CodeBuddy provider 单例（供 forward_chat 默认路径调用）。
# 定义在 CodeBuddyProvider 类之后，实例化安全。
_default_codebuddy = CodeBuddyProvider()
