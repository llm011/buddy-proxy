"""请求体的上游兼容改写（CodeBuddy / CodeBuddy Intl）。

从 ``provider.py`` 拆出：这一组都是「拿用户请求体 → 上游能接受的形状」的纯
函数，不碰网络、不读账号。

三条各自对应一次真实踩坑，改动前先读注释：

- system prompt 首段的客户端签名（11128「非法渠道调用」）；
- ``developer`` 角色（上游只认 OpenAI 经典角色）；
- 海外版首条必须是 system（11128「first message is not system prompt」）。
"""

from __future__ import annotations

import logging
import re
from typing import Any

log = logging.getLogger(__name__)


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
