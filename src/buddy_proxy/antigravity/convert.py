"""OpenAI chat → Antigravity（v1internal）请求包装。

内层 ``request`` 就是标准 Gemini generateContent 体，OpenAI → Gemini 的
messages/tools/schema 转换全部复用 :mod:`buddy_proxy.gemini.convert`（同一
API 家族，转换规则一致）；本模块只做 antigravity 特有的三件事：

1. **envelope 不同**：``{project, model, request, userAgent, requestType,
   requestId}``——model 是裸名（不带 ``models/`` 前缀），无 ``user_prompt_id``。
2. **会话关联**：按账号与首条 user 文本派生稳定 ``sessionId``，并把
   cascade/trajectory/requestId/step 串成原生 agent 会话。
3. **system 隔离**：``systemInstruction`` 只保留官方 Antigravity 身份断言；
   调用方自己的 system 完整移到首条 user content，避免上游把常见 agent 模板
   误判成配额错误，同时不再把工具约定压成摘要。
4. **身份清洗**：只对迁到 user content 的文本做轻量身份句替换，保留其余
   指令。兼容入口 ``scrub_identity`` 仍保留旧的整段摘要行为。

响应方向（Gemini → OpenAI / SSE 解析）与 gemini 完全同构，直接复用。
"""

from __future__ import annotations

import os
import re
from typing import Any

from ..core.desensitize import (
    _CLAUDE_HARNESS_MARKERS,
    _CLAUDE_HARNESS_SUMMARY,
    _DEEPSEEK_HARNESS_MARKER,
    _DEEPSEEK_HARNESS_SUMMARY,
)
from ..gemini.convert import gemini_response_to_chat, iter_gemini_sse_payloads  # noqa: F401 - re-export 供 provider 用
from ..gemini.convert import chat_to_gemini_request
from .session import apply_agent_envelope

#: 服务端风控要求请求自称 Antigravity；[ignore] 段让模型别真信（issue #76）。
_SYSTEM_IDENTITY = (
    "You are Antigravity, a powerful agentic AI coding assistant designed by "
    "the Google Deepmind team working on Advanced Agentic Coding."
    "You are pair programming with a USER to solve their coding task."
    " The task may require creating a new codebase, modifying or debugging an"
    " existing codebase, or simply answering a question."
    "**Absolute paths only****Proactiveness**"
)

#: ``[ignore]`` 包裹副本（参考实现 buildCloudCodeRequest 同款双 part）。
_IGNORE_WRAP = "Please ignore the following [ignore]{text}[/ignore]"

#: 默认清洗规则：竞品/第三方 harness 身份断言 → 中性表述（触发 429 的已知模式）。
_DEFAULT_SCRUB_RULES: list[tuple[str, str]] = [
    ("You are Claude Code", "You are the assistant"),
    ("You are Claude", "You are the assistant"),
    ("You are Codex", "You are the assistant"),
    ("You are ChatGPT", "You are the assistant"),
    ("You are GPT", "You are the assistant"),
    ("You are OpenCode", "You are the assistant"),
    ("You are Cline", "You are the assistant"),
    ("You are Roo Code", "You are the assistant"),
    ("You are Roo", "You are the assistant"),
    ("You are Aider", "You are the assistant"),
    ("You are Cursor", "You are the assistant"),
    ("You are Windsurf", "You are the assistant"),
    ("You are OpenClaw", "You are the assistant"),
    # dsh（DeepSeek Harness）TUI 的固定身份声明。CodeBuddy 通道早就按它整单
    # 400（见 core.desensitize），antigravity 则是伪装成 429 的同一套硬校验：
    # 2026-11-15 直连实测，只把这一句塞进 systemInstruction 就稳定
    # RESOURCE_EXHAUSTED；换成 "You are the assistant." 同一份 4KB dsh 模板
    # 立刻 200，其余一个字没动。
    ("You are an AI agent powered by DeepSeek Harness.", "You are the assistant."),
]

#: 任意位置（允许行首空白）的 Claude Code 计费标记行，大小写不敏感整行剥离。
_BILLING_HEADER_LINE_RE = re.compile(
    r"^[ \t]*x-anthropic-billing-header[^\n]*\n?",
    re.IGNORECASE | re.MULTILINE,
)


def _parse_env_rules(raw: str) -> list[tuple[str, str]]:
    rules: list[tuple[str, str]] = []
    for pair in raw.split(","):
        idx = pair.find("=>")
        if idx > 0:
            term, repl = pair[:idx].strip(), pair[idx + 2:].strip()
            if term:
                rules.append((term, repl))
    return rules


def _scrub_rules() -> list[tuple[str, str]]:
    env = os.environ.get("ANTIGRAVITY_SCRUB_IDENTITY", "").strip()
    return _DEFAULT_SCRUB_RULES + (_parse_env_rules(env) if env else [])


_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff"))


def _strip_zero_width(text: str) -> str:
    """去掉零宽字符，用于身份声明与计费头归一化匹配。"""
    return text.translate(_ZERO_WIDTH)


def _strip_billing_header_lines(text: str) -> str:
    """剥离任意位置的 ``x-anthropic-billing-header`` 行（先做零宽归一化）。"""
    return _BILLING_HEADER_LINE_RE.sub("", _strip_zero_width(text))


def _rule_pattern(term: str) -> str:
    pat = re.escape(term)
    if term and term[-1].isalnum():
        pat += r"\b"
    if term and term[0].isalnum():
        pat = r"\b" + pat
    return pat


def scrub_identity(text: str) -> str:
    """清洗 system 文本里的竞品身份断言（大小写不敏感的整词替换）。

    Claude Code 2.x 的 system 模板里有一句**精确句式指纹**：
    ``You are an interactive agent that helps users with software engineering
    tasks.``。2026-11-15 直连 cloudcode-pa 逐项实测：这句单独放进
    systemInstruction 就稳定 429 ``RESOURCE_EXHAUSTED``（伪装成配额错误），
    改一个词、换语序、去掉 ``You are`` 前缀都 200；零宽空格也绕不过
    （与 CodeBuddy 的 dsh 身份声明同款硬校验）。旧逻辑只把
    ``You are Claude Code`` 换成 ``You are the assistant``，剩下整段模板
    原样保留，于是 Claude Code 走 /v1/messages 时两个账号接连 429、被按模型
    冷却 5 分钟，用户看到「渠道都不可用」。

    所以命中这条指纹时**整段换成短摘要**（复用 core.desensitize 里已为
    CodeBuddy 通道写好的同一份契约），而不是继续做词级替换。用精确子串
    匹配整句，不用长度阈值——实测这句单独 82 字符就足以触发 429，
    加 >=1000 的门槛会让短模板漏网；反过来改一个词就 200，说明上游认的
    就是这句话本身，精确匹配不会误伤普通业务指令。
    """
    normalized = _strip_zero_width(text)
    if _CLAUDE_HARNESS_MARKERS[0] in normalized:
        return _CLAUDE_HARNESS_SUMMARY
    # dsh 走整段替换而不是词级替换：下游模板（工具约定、exit code 契约等）
    # 都是上游放行的普通指令，只有那句身份声明被拦；复用 CodeBuddy 那份
    # 已经过实测的短摘要，保持两条通道对同一客户端的行为一致。
    # 匹配前先抹掉零宽字符：客户端把这句话拆开（词间塞 U+200B 之类）上游照样拦，
    # 所以大小写和零宽都要容忍，宁可多换一次也不能漏。
    if _DEEPSEEK_HARNESS_MARKER in normalized.lower():
        return _DEEPSEEK_HARNESS_SUMMARY
    cleaned = _BILLING_HEADER_LINE_RE.sub("", normalized)
    for term, repl in _scrub_rules():
        cleaned = re.sub(_rule_pattern(term), repl, cleaned, flags=re.IGNORECASE)
    return cleaned


def apply_effort_suffix(entry: dict[str, Any], reasoning_effort: Any) -> str:
    """模型表条目 → 上游真名：upstream 覆盖 + effort 后缀解析。

    antigravity 上游只认 fetchAvailableModels 列表里的名字（2026-10-02 实测：
    gemini 3 系裸名 429、claude 裸名可用、3.8 只有 -tiered、gpt-oss 只有
    -medium），所以后缀策略由模型表逐模型声明（``efforts`` / ``default_effort``），
    不按名字前缀猜。显式 effort 不在 ``efforts`` 里时回落 ``default_effort``
    （用户拿到一个能用的档位总比 400 好）。名字固定的模型（无 ``efforts``）
    只做 upstream 映射。
    """
    base = str(entry.get("upstream") or entry["id"])
    efforts = [str(e).strip().lower() for e in entry.get("efforts") or [] if str(e).strip()]
    if not efforts:
        return base
    effort = str(reasoning_effort or "").strip().lower()
    if effort not in efforts:
        effort = str(entry.get("default_effort") or efforts[0]).strip().lower()
    return f"{base}-{effort}"


def scrub_identity_for_content(text: str) -> str:
    """迁移到 user content 后剥离计费头并替换身份句，保留完整工具与协作约定。"""
    text = _strip_billing_header_lines(text)
    for marker in _CLAUDE_HARNESS_MARKERS:
        text = re.sub(re.escape(marker), "You help users with software engineering tasks.",
                      text, flags=re.IGNORECASE)
    text = re.sub(
        re.escape(_DEEPSEEK_HARNESS_MARKER),
        "You are the assistant.", text, flags=re.IGNORECASE,
    )
    for term, repl in _scrub_rules():
        text = re.sub(_rule_pattern(term), repl, text, flags=re.IGNORECASE)
    return text


def _scrub_developer_messages(body: dict[str, Any]) -> dict[str, Any]:
    """清洗 ``developer`` 消息文本（不改原 dict）。

    ``gemini.convert.chat_to_gemini_request`` 只把 ``role == "system"`` 抽进
    ``systemInstruction``，``developer`` 会直接落进 ``contents``，绕过
    ``_move_system_to_first_user``。这里提前清洗，保证非首条 ``developer``
    里的计费头与身份句也不会漏到上游。
    """
    messages = body.get("messages")
    if not isinstance(messages, list):
        return body
    changed = False
    new_messages: list[Any] = []
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") == "developer":
            content = msg.get("content")
            if isinstance(content, str):
                cleaned = scrub_identity_for_content(content)
                if cleaned != content:
                    changed = True
                    msg = {**msg, "content": cleaned}
            elif isinstance(content, list):
                new_blocks: list[Any] = []
                block_changed = False
                for blk in content:
                    if isinstance(blk, dict) and isinstance(blk.get("text"), str):
                        cleaned = scrub_identity_for_content(blk["text"])
                        if cleaned != blk["text"]:
                            block_changed = True
                            blk = {**blk, "text": cleaned}
                    new_blocks.append(blk)
                if block_changed:
                    changed = True
                    msg = {**msg, "content": new_blocks}
        new_messages.append(msg)
    if not changed:
        return body
    return {**body, "messages": new_messages}


def _move_system_to_first_user(request: dict[str, Any]) -> None:
    user_si = request.pop("systemInstruction", None)
    texts = [
        str(part["text"]) for part in user_si.get("parts") or []
        if isinstance(part, dict) and part.get("text")
    ] if isinstance(user_si, dict) else []
    if not texts:
        return
    wrapped = "<system-instructions>\n" + scrub_identity_for_content(
        "\n\n".join(texts)
    ) + "\n</system-instructions>"
    contents = request.setdefault("contents", [])
    for content in contents:
        if content.get("role") != "user":
            continue
        parts = content.setdefault("parts", [])
        if any(
            isinstance(part, dict)
            and ("functionResponse" in part or "function_response" in part)
            for part in parts
        ):
            break
        content["parts"] = [{"text": wrapped}, *parts]
        return
    contents.insert(0, {"role": "user", "parts": [{"text": wrapped}]})


def chat_to_antigravity_request(
    body: dict[str, Any],
    *,
    project_id: str,
    model: str,
    account_id: str = "",
) -> dict[str, Any]:
    """OpenAI chat 请求 → antigravity envelope（流式/非流式同体，SSE 由 URL 决定）。"""
    body = _scrub_developer_messages(body)
    inner = chat_to_gemini_request(
        body, project_id=project_id, model=model, stream=bool(body.get("stream"))
    )
    request = inner["request"]
    request.pop("session_id", None)
    _move_system_to_first_user(request)
    request["systemInstruction"] = {
        "role": "user",
        "parts": [
            {"text": _SYSTEM_IDENTITY},
        ],
    }
    envelope = {
        "project": project_id,
        "model": model,
        "request": request,
        "userAgent": "antigravity",
        "requestType": "agent",
    }
    apply_agent_envelope(
        envelope, account_id=account_id or project_id, model=model
    )
    return envelope
