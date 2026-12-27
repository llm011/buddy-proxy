"""豆包工作 ``/chat/completion`` 协议层：请求体构造 + SSE 解析 + 工具调用约定。

纯函数、无 IO，便于单测。请求体字段对齐官方豆包 CLI 2.41.1 与
``yyydsz/doubao2api``（实测：``/chat/completion`` 不需要 ``a_bogus``/``msToken``
签名，携带登录 Cookie 即可，见 docs）。

关键约定：
- ``model_item_key`` 必须在 ``option.model_config``、``option.aggregate_params``、
  ``option.conversation_init_ext`` 三处一致（否则服务端会忽略/报错）；
- ``agent_mode`` 固定 ``"2"``（Chat 模式）：``agent_mode="1"``（Work 模式）会让
  服务端云沙箱跑原生工具，看不到本机文件，且不会按我们的文本工具约定输出；
- **纯模型接口、永不创建上游会话**（用户铁律：不要在豆包 App 里多出会话）：
  ``option.message_storage_type = 1``（``TOOL_MESSAGE``，上游不落会话、不在
  App 侧边栏建对话）+ ``need_create_conversation = False`` + ``client_meta.conversation_id``
  恒为空串。上游 ``SSE_ACK`` 回的 ``conversation_id`` 是 ``"0"``（没有会话）。
  因此每轮都是「首轮」：把完整历史压平成一段文本（见 :func:`build_user_prompt`）；
- 工具：上游不接收 OpenAI ``tools`` 数组，这里用文本约定
  ``<tool_call>`` JSON 块（参照 ``trae/text_toolcall`` 思路）；
- 正文增量优先 ``CHUNK_DELTA`` 的 ``{"text": "..."}``，否则退回 ``STREAM_CHUNK``
  里 ``block_type=10000`` 的 ``text_block.text``；思考块是 ``block_type=10040`` 的
  ``thinking_block``（``streaming_title``/``finish_title``）；会话 id 从 ``SSE_ACK``
  的 ``ack_client_meta.conversation_id`` 取；收尾看 ``SSE_REPLY_END``。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable

#: 与官方 CLI 一致的 ``/chat/completion`` query 参数（实测 2026-12-27 可用）。
CLI_AID = "1072024"
CLI_PC_VERSION = "2.41.1"
CLI_RUNTIME_VERSION = "3.50.3"
CLI_CHROMIUM_VERSION = "147.0.7727.149"
CLI_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36 DoubaoCli/2.41.1"
)
DEFAULT_BOT_ID = "7338286299411103781"

#: 实测：``agent_mode="2"``（Chat 模式）不触发云沙箱，文本/工具约定都能走通。
AGENT_MODE_CHAT = "2"
AGENT_MODE_WORK = "1"

#: 豆包工具调用文本约定标签（参考 trae/text_toolcall 的写法，模型对 XML 标签
#: 更听话；也兼容 ```json 代码块里的 {"name":...,"arguments":...}）。
TOOL_CALL_SYSTEM_PROMPT = (
    "你可以调用工具。需要调用工具时，**只输出**一个 <tool_call> 标签，内部是 JSON："
    '{"name":"<工具名>","arguments":{...}}。可以连续输出多个 <tool_call> 标签。'
    "不需要调用工具时直接回答，不要输出 <tool_call>。"
)
_TOOL_CALL_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S)
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


def build_query_params(
    device_id: str,
    *,
    tz_name: str = "Asia/Shanghai",
    os_name: str = "mac",
    os_version: str = "",
    os_arch: str = "arm64",
) -> dict[str, str]:
    """``/chat/completion`` 的 URL query（对齐官方 CLI 请求指纹）。"""
    aid = CLI_AID
    params = {
        "version_code": "20800",
        "language": "zh",
        "device_platform": "web",
        "os": os_name,
        "doubao_device_platform": "desktop",
        "aid": aid,
        "real_aid": aid,
        "pkg_type": "inhouse_version",
        "device_id": device_id or "",
        "pc_version": CLI_PC_VERSION,
        "doubao_pc_version": CLI_PC_VERSION,
        "region": "CN",
        "sys_region": "CN",
        "samantha_web": "1",
        "web_platform": "desktop",
        "use-olympus-account": "1",
        "runtime": "web",
        "runtime_version": CLI_RUNTIME_VERSION,
        "client_platform": "pc_client",
        "chromium_version": CLI_CHROMIUM_VERSION,
        "tz_name": tz_name,
    }
    if os_version:
        params["os_version"] = os_version
    if os_arch:
        params["os_arch"] = os_arch
    if device_id:
        params["fp"] = f"verify_{device_id}"
    return params


def build_brief_list_query(device_id: str, **kw: Any) -> dict[str, str]:
    """``brief_list``（模型目录）的 query：同 CLI 公共参数，不含 ``tz_name``。"""
    params = build_query_params(device_id, **kw)
    params.pop("tz_name", None)
    return params


def extract_text(content: Any) -> str:
    """OpenAI ``content``（str 或 ``[{type,text}]`` 数组）→ 纯文本。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for p in content:
            if isinstance(p, dict) and isinstance(p.get("text"), str):
                parts.append(p["text"])
            elif isinstance(p, str):
                parts.append(p)
        return "".join(parts)
    return ""


#: 历史里渲染工具调用参数的单条上限（字符）：长命令留足够辨识度，又不拖爆预算。
_TOOL_ARGS_MAX_CHARS = 1_000


def _format_tool_calls(tool_calls: Any) -> str:
    """OpenAI ``tool_calls`` / Anthropic ``tool_use`` 块 → 紧凑可读文本。

    无会话模式下每轮都是「首轮」，assistant 的 ``content`` 往往是 ``None``（Claude
    Code 调工具的轮次只有 ``tool_calls``）——只取 content 会把整轮 assistant 动作
    丢掉，模型只看到用户说话、不知道自己干过什么（多轮「失忆」的根因之一）。这里
    把调用渲染成明确的**历史动作**标注，不用 ``<tool_call>`` 标签（避免模型误以为
    「现在就要调工具」而立刻重复调用）。
    """
    if not isinstance(tool_calls, list):
        return ""
    out: list[str] = []
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else tc
        name = str(fn.get("name") or tc.get("name") or "").strip()
        if not name:
            continue
        args = fn.get("arguments", tc.get("input", tc.get("arguments", "")))
        if isinstance(args, str):
            arg_text = args.strip()
        elif args is None:
            arg_text = ""
        else:
            try:
                arg_text = json.dumps(args, ensure_ascii=False, separators=(",", ":"))
            except (TypeError, ValueError):
                arg_text = str(args)
        if len(arg_text) > _TOOL_ARGS_MAX_CHARS:
            arg_text = arg_text[:_TOOL_ARGS_MAX_CHARS] + "…"
        out.append(f"[assistant 调用工具 {name}] {arg_text}".rstrip())
    return "\n".join(out)


def _anthropic_block_lines(blocks: list[Any]) -> list[str]:
    """Anthropic 原生 content blocks → 按原顺序的可读行。

    直接传 Anthropic messages（``type=tool_use`` / ``type=tool_result``）时，
    ``extract_text`` 只认得 ``text`` 块，会把工具块整段丢掉；这里按原始顺序补回来
    （text 块保持原文，tool_use/tool_result 渲染成摘要行）。
    """
    lines: list[str] = []
    text_buf: list[str] = []

    def _flush_text() -> None:
        text = "".join(text_buf).strip()
        text_buf.clear()
        if text:
            lines.append(text)

    for b in blocks:
        if not isinstance(b, dict):
            if isinstance(b, str):
                text_buf.append(b)
            continue
        btype = str(b.get("type") or "")
        if btype == "tool_use":
            _flush_text()
            name = str(b.get("name") or "").strip()
            inp = b.get("input")
            try:
                arg = json.dumps(inp, ensure_ascii=False, separators=(",", ":")) if inp is not None else "{}"
            except (TypeError, ValueError):
                arg = str(inp)
            if len(arg) > _TOOL_ARGS_MAX_CHARS:
                arg = arg[:_TOOL_ARGS_MAX_CHARS] + "…"
            lines.append(f"[assistant 调用工具 {name}] {arg}")
        elif btype == "tool_result":
            _flush_text()
            body = b.get("content", "")
            body_text = extract_text(body) if not isinstance(body, str) else body
            tid = str(b.get("tool_use_id") or "")
            lines.append(f"[tool_result{f' id={tid}' if tid else ''}] {body_text.strip()}")
        elif isinstance(b.get("text"), str):
            text_buf.append(b["text"])
    _flush_text()
    return lines


def _message_body(msg: dict[str, Any]) -> str:
    """一条消息的完整可读正文（content + tool_calls / Anthropic 工具块）。"""
    content = msg.get("content")
    chunks: list[str] = []
    if isinstance(content, list):
        chunks.extend(_anthropic_block_lines(content))
    else:
        text = extract_text(content).strip()
        if text:
            chunks.append(text)
    calls = _format_tool_calls(msg.get("tool_calls"))
    if calls:
        chunks.append(calls)
    return "\n".join(c for c in chunks if c)


def _tool_name_index(messages: list[dict[str, Any]]) -> dict[str, str]:
    """``tool_call_id`` → 工具名（从前面 assistant 的 ``tool_calls`` 查）。

    Anthropic 协议转换后的 ``role="tool"`` 消息只有 ``tool_call_id``、没有 ``name``；
    工具返回头里带上工具名，模型才认得出这是哪个工具的返回。
    """
    index: dict[str, str] = {}
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else tc
            name = str(fn.get("name") or tc.get("name") or "").strip()
            tid = str(tc.get("id") or "").strip()
            if name and tid:
                index[tid] = name
    return index


def _flatten_history(messages: list[dict[str, Any]], *, include_system: bool = True) -> str:
    """把 OpenAI messages 压成一段文本（无会话时携带全部历史）。

    与 :func:`_message_body` 同口径：assistant 的 ``tool_calls``（以及 Anthropic
    原生 ``tool_use``/``tool_result`` 块）都要渲染出来，不能只取 content。
    """
    names = _tool_name_index(messages)
    lines: list[str] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        if role == "system" and not include_system:
            continue
        body = _message_body(msg)
        if not body.strip():
            continue
        if role == "system":
            lines.append(f"[system]: {body}")
        elif role == "assistant":
            lines.append(f"[assistant]: {body}")
        elif role == "tool":
            name = _resolve_tool_name(msg, names)
            lines.append(f"[工具返回 name={name}]: {body}" if name else f"[工具返回]: {body}")
        else:
            lines.append(f"[user]: {body}")
    return "\n".join(lines)


def _last_user_text(messages: list[dict[str, Any]]) -> str:
    for msg in reversed(messages):
        if isinstance(msg, dict) and msg.get("role") == "user":
            return _message_body(msg)
    return ""


#: 豆包上游对单次 ``/chat/completion`` 请求体的文本长度存在约 26 万字符的硬限制
#: （issue #10 实测；模型切到 1M 档也不能突破——那是**单次请求体**的上限，与
#: 模型 token 窗口无关）。``build_user_prompt`` 把总 prompt 压到 ``PROMPT_TOTAL_CHARS``
#: 以内；仅作为工具描述分级收紧的参考目标，**不**在本地按它拒绝请求。
MAX_INPUT_CHARS = 240_000

#: 无会话模式下的**总** prompt 预算（字符）：上游硬上限约 26 万，留足安全余量取 18 万。
#: system prompt / 工具定义 / 当前输入各自有独立额度，剩余全部留给历史
#: （从最新往最旧装，优先保留最近的对话）。
PROMPT_TOTAL_CHARS = 180_000

#: system prompt 的独立额度：头 2.5 万 + 尾 1 万，超长时保留头尾（中间省略标注），
#: 避免 3~4 万字的 Claude Code system 把历史预算吃光。
SYSTEM_KEEP_HEAD = 25_000
SYSTEM_KEEP_TAIL = 10_000

#: 当前最后一轮（user/tool 输入）的单条上限：超过时保留头尾（省略中段）。
CURRENT_KEEP_HEAD = 50_000
CURRENT_KEEP_TAIL = 10_000

#: 历史部分的最小保底预算（即使 system/当前输入很长也要给最近的对话留这么多）。
FIRST_TURN_HIST_CHARS = 24_000  # 旧名保留兼容；实际历史预算见 build_user_prompt

#: 工具描述长度分档（字符）：逐级收紧，直到总 prompt 塞进 PROMPT_TOTAL_CHARS。
_DESC_BUDGETS = (600, 200, 60)


def _compact_schema(schema: Any, desc_max: int, depth: int = 0) -> Any:
    """递归精简 JSON Schema：只保留类型/结构/必填/枚举与短描述，去掉深层嵌套的冗余说明。

    保留全部工具名、参数名、类型、required、enum，模型仍能正确发起工具调用；
    只砍长散文描述与空白（实测 Claude Code 32 万字符 tools 可压到约 1.6 万字符）。
    """
    if depth > 6:
        return None
    if isinstance(schema, dict):
        out: dict[str, Any] = {}
        for key in ("type", "required", "enum", "properties", "items",
                    "anyOf", "oneOf", "allOf", "additionalProperties"):
            val = schema.get(key)
            if val is None:
                continue
            if key == "additionalProperties":
                cp = _compact_schema(val, desc_max, depth + 1)
                if cp is not None:
                    out[key] = cp
                elif isinstance(val, bool):
                    out[key] = val
            elif key in ("anyOf", "oneOf", "allOf") and isinstance(val, list):
                out[key] = [c for c in (_compact_schema(x, desc_max, depth + 1) for x in val) if c is not None]
            elif key == "properties" and isinstance(val, dict):
                props: dict[str, Any] = {}
                for pk, pv in val.items():
                    cp = _compact_schema(pv, desc_max, depth + 1)
                    if cp is not None:
                        props[pk] = cp
                out["properties"] = props
            elif key == "items":
                cp = _compact_schema(val, desc_max, depth + 1)
                if cp is not None:
                    out["items"] = cp
            else:
                out[key] = val
        desc = schema.get("description")
        if isinstance(desc, str) and desc.strip() and desc_max > 0:
            # 带 enum 的字段描述常解释枚举取值含义，多给一倍字符预算避免截断枚举说明
            limit = max(desc_max, 160) if schema.get("enum") else desc_max
            out["description"] = desc.strip()[:limit]
        return out
    return None


def _format_tools_for_prompt(tools: Any, tool_choice: Any, desc_max: int = 200) -> str:
    """把 OpenAI ``tools`` 数组压成紧凑提示词（保留全部参数结构，压缩散文描述）。"""
    if not isinstance(tools, list) or not tools:
        return ""
    compact: list[dict[str, Any]] = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        name = fn.get("name") or t.get("name")
        if not name:
            continue
        params = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {}
        compact.append({
            "name": str(name),
            "desc": str(fn.get("description") or "")[:desc_max],
            "params": _compact_schema(params, desc_max),
        })
    if not compact:
        return ""
    hint = ""
    if isinstance(tool_choice, dict):
        fn = tool_choice.get("function") or {}
        if fn.get("name"):
            hint = f"（本次必须调用工具：{fn['name']}）"
    elif tool_choice == "required":
        hint = "（本次必须调用至少一个工具）"
    payload = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
    return TOOL_CALL_SYSTEM_PROMPT + hint + "\n可用工具：\n" + payload


#: 每轮末尾附带的外部工具约束：防止模型去调豆包自己的云端/本地沙箱工具。
TOOL_REMINDER = (
    "\n\n[重要执行约束] 严禁调用豆包自带的 bash/终端/文件/云沙箱/skill 工具"
    "（那是豆包隔离容器，不是用户的机器）。如需执行命令或操作文件，必须且只能输出 "
    '<tool_call>{"name":"工具名","arguments":{...}}</tool_call>'
    " 调用外部工具；无需工具时直接输出纯文本答案。"
)


def _tail_start_raw(messages: list[dict[str, Any]]) -> int:
    """末尾连续 ``user``/``tool`` 消息的起始下标（未做 user 去重）。"""
    idx = len(messages)
    for i in range(len(messages) - 1, -1, -1):
        role = str(messages[i].get("role") or "").strip().lower()
        if role in ("user", "tool"):
            idx = i
        else:
            break
    return idx


def last_turn_start(messages: list[dict[str, Any]]) -> int:
    """本轮新增 tail 的起始下标（本轮的用户提问 + 工具返回）。

    - 末尾连续 ``user``/``tool`` 里有多条 ``user``（纯文本多 user 或无 assistant
      分隔的旧历史，或 Claude Code 的 tool_result + 插话 user）时：**工具返回
      （``role="tool"``）一条都不能丢**——它们是模型刚调工具的输出；只跳过
      「在第一条 tool 之前」的那些旧 user。
    - 纯 user 连发（无 tool）→ 只保留最后一条 user（避免「旧问题\\n\\n新问题」重复发）。
    """
    raw = _tail_start_raw(messages)
    tail = messages[raw:]
    if not tail:
        return raw
    roles = [str(m.get("role") or "").strip().lower() for m in tail]
    if "tool" not in roles:
        # 纯 user 连发：只留最后一条
        last_user = max((j for j, r in enumerate(roles) if r == "user"), default=-1)
        if last_user > 0:
            return raw + last_user
        return raw
    # 有 tool：从第一条 tool 往前，跳过在它之前的多余 user（只保留最后一条 user 前缀）
    first_tool = roles.index("tool")
    before = roles[:first_tool]
    if before.count("user") > 1:
        last_user_before = max(j for j, r in enumerate(before) if r == "user")
        return raw + last_user_before
    return raw


def _resolve_tool_name(msg: dict[str, Any], names: dict[str, str]) -> str:
    """tool 消息的工具名：原 ``name`` 字段优先，缺失时用 ``tool_call_id`` 查回。"""
    name = str(msg.get("name") or "").strip()
    if name:
        return name
    tid = str(msg.get("tool_call_id") or "").strip()
    if tid:
        return names.get(tid, "")
    return ""


def format_delta_messages(msgs: list[dict[str, Any]], *, names: dict[str, str] | None = None) -> str:
    """把本轮新增的 user/tool 消息格式化为一段文本。

    ``names`` 是 ``tool_call_id → 工具名`` 索引（见 :func:`_tool_name_index`）：
    Anthropic 转换后的 tool 消息只有 id 没有 name，用它补上工具名，模型才认得出
    这是哪个工具的返回。tool 返回是模型刚发起调用的结果，**一条都不丢**。
    """
    names = names or {}
    parts: list[str] = []
    for m in msgs:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user").strip().lower()
        text = _message_body(m).strip()
        calls = _format_tool_calls(m.get("tool_calls"))
        if calls and calls not in text:
            parts.append(calls)
        if role == "tool":
            name = _resolve_tool_name(m, names)
            hdr = f"[工具返回{f' name={name}' if name else ''}]"
            tid = m.get("tool_call_id")
            if tid and not name:
                hdr = f"[工具返回 id={tid}]"
            if text:
                parts.append(hdr + "\n" + text)
        elif text:
            parts.append(text)
    return "\n\n".join(parts)


def _cap_system(block: str) -> str:
    """system prompt 独立额度：超长时保留头 2.5 万 + 尾 1 万字。"""
    limit = SYSTEM_KEEP_HEAD + SYSTEM_KEEP_TAIL
    if len(block) <= limit:
        return block
    head = block[:SYSTEM_KEEP_HEAD]
    tail = block[-SYSTEM_KEEP_TAIL:]
    omitted = len(block) - len(head) - len(tail)
    return f"{head}\n…（system prompt 中间 {omitted} 字符已省略）…\n{tail}"


def _head_tail(text: str, head: int, tail: int) -> str:
    """单条超长文本保留头尾、中段标省略（不拦腰截断 JSON）。"""
    if len(text) <= head + tail:
        return text
    omitted = len(text) - head - tail
    return f"{text[:head]}\n…（中段省略 {omitted} 字符）…\n{text[-tail:]}"


def _cap_current(block: str) -> str:
    """当前最后一轮（user/tool 输入）优先保证，但单条超过 6 万字时保留头尾。"""
    return _head_tail(block, CURRENT_KEEP_HEAD, CURRENT_KEEP_TAIL)


def build_user_prompt(
    messages: list[dict[str, Any]],
    *,
    tools: Any = None,
    tool_choice: Any = None,
    has_conversation: bool = False,
) -> str:
    """组装发给豆包的文本（**无会话模式：每轮都压平完整历史**）。

    上游永不创建会话（``message_storage_type=1``），所以每次请求都是「首轮」：
    - system prompt 有独立额度（头 2.5 万 + 尾 1 万，超长保留头尾）；
    - 当前最后一轮 user/tool 输入优先保证（单条超 6 万字保留头尾）；
    - 剩余预算（总 ``PROMPT_TOTAL_CHARS`` = 18 万，上游硬上限约 26 万）从最新
      往最旧装历史——assistant 的 ``tool_calls`` / Anthropic 工具块都渲染出来，
      单条超长工具结果保留头尾（中间标省略），不拦腰截断 JSON。

    ``has_conversation=True`` 的增量模式已废弃（上游不再有会话），此参数仅为
    兼容旧调用方保留，行为与 ``False`` 相同。
    """
    del has_conversation  # 已废弃：无会话模式下每轮都是首轮
    names = _tool_name_index(messages)
    start = last_turn_start(messages)
    tail = messages[start:]
    last_user = format_delta_messages(tail, names=names).strip() or _last_user_text(messages).strip()
    if not last_user.strip():
        last_user = "请继续。"
    last_user = _cap_current(last_user)
    system_texts = [
        _message_body(m).strip() for m in messages
        if str(m.get("role") or "").lower() in ("system", "developer")
        and _message_body(m).strip()
    ]
    system_raw = "\n\n".join(f"[system]: {t}" for t in system_texts)
    system_block = _cap_system(system_raw)

    # 历史（不含本轮 tail，也不含 system）按预算从后往前装
    history_pool: list[str] = []
    for m in messages[:start]:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "").lower()
        if role in ("system", "developer"):
            continue
        body = _message_body(m)
        if not body.strip():
            continue
        if role == "assistant":
            label = "assistant"
        elif role == "tool":
            tname = _resolve_tool_name(m, names)
            history_pool.append(f"[工具返回 name={tname}]: {body}" if tname else f"[工具返回]: {body}")
            continue
        else:
            label = "user"
        history_pool.append(f"[{label}]: {body}")

    def _history_budget(tools_prompt_len: int) -> int:
        """历史预算 = 总预算 - system(独立额度) - 当前输入 - 工具定义 - 固定开销。"""
        reserved = len(system_block) + len(last_user) + tools_prompt_len + 600
        return max(4_000, PROMPT_TOTAL_CHARS - reserved)

    def _harvest(budget: int) -> list[str]:
        """从最新往最旧装历史；单条超长保留头尾（带省略标记），装不下就停。"""
        lines: list[str] = []
        used = 0
        for line in reversed(history_pool):
            remaining = budget - used
            if len(line) <= remaining:
                lines.append(line)
                used += len(line)
                continue
            if remaining <= 600:
                break
            # 这条太长：保留头尾（给后面留位置），中间标省略
            head = max(200, int(remaining * 0.7) - 80)
            tail = max(100, remaining - head - 80)
            trimmed = _head_tail(line, head, tail)
            lines.append(trimmed)
            used += len(trimmed)
            break
        lines.reverse()
        return lines

    _HISTORY_HDR = "（以下为会话历史，仅供上下文参考）\n"
    chosen = ""
    for desc_max in _DESC_BUDGETS:
        tools_prompt = _format_tools_for_prompt(tools, tool_choice, desc_max=desc_max)
        history_lines = _harvest(_history_budget(len(tools_prompt)))
        parts: list[str] = []
        if tools_prompt:
            parts.append(tools_prompt)
        if system_block:
            parts.append(system_block)
        if history_lines:
            parts.append(_HISTORY_HDR + "\n".join(history_lines))
        parts.append("用户：" + last_user if tools_prompt else last_user)
        if tools_prompt or tools:
            parts.append(TOOL_REMINDER)
        candidate = "\n\n".join(p for p in parts if p)
        chosen = candidate
        if len(candidate) <= PROMPT_TOTAL_CHARS + 500:
            break
    # 总长硬校验：system（独立额度）+ 当前输入 + 工具定义 叠加时，_history_budget 已经把
    # 总预算扣到 18 万；这里再做最后一道兜底，绝不让总长顶到上游 26 万硬上限。
    hard_cap = int(PROMPT_TOTAL_CHARS * 1.2)
    if len(chosen) > hard_cap:
        over = len(chosen) - PROMPT_TOTAL_CHARS
        # 优先砍历史段（"（以下为会话历史…" 到 "用户：" 之前）
        hdr = _HISTORY_HDR
        i = chosen.find(hdr)
        if i >= 0:
            tail_marker = "\n\n用户：" if "\n\n用户：" in chosen else "\n\n"
            j = chosen.rfind(tail_marker)
            if j > i:
                keep_head = chosen[:i + len(hdr) + max(0, 2000)]
                keep_tail = chosen[max(j, i + len(hdr)):]
                cut = len(keep_head) + len(keep_tail)
                if cut < len(chosen):
                    chosen = (keep_head + "\n…（历史中段已省略）…" + keep_tail)[:hard_cap]
        if len(chosen) > hard_cap:
            chosen = chosen[:hard_cap]
    return chosen


@dataclass
class CompletionRequest:
    """一次 ``/chat/completion`` 请求的输入（供 ``build_payload`` 使用）。"""

    text: str
    model_item_key: str
    item_id: str = "10001"
    mode_id: str = "3"
    reasoning_effort: int = 4
    agent_mode: str = AGENT_MODE_CHAT
    conversation_id: str = ""
    bot_id: str = DEFAULT_BOT_ID
    device_id: str = ""
    workspace: str = "/tmp"
    model_extra_params: dict[str, Any] = field(default_factory=dict)
    #: 切上下文档位（如 ``"1m"``）：与网页版一致只写 ``model_config.memory_profile_key``，
    #: ``model_extra_params`` 保持服务端默认不动。
    memory_profile_key: str = ""
    now_ms: int | None = None
    now_sec: int | None = None


#: ``option.message_storage_type`` 枚举：``1 = TOOL_MESSAGE``——上游**不落会话**、
#: 不在豆包 App 侧边栏建对话（纯模型接口）。``0 = DEFAULT`` 是正常会话，会进会话列表。
MESSAGE_STORAGE_TYPE_EPHEMERAL = 1


def build_payload(req: CompletionRequest) -> dict[str, Any]:
    """构造 ``/chat/completion`` 请求体。

    ``model_item_key`` 三处一致：``option.model_config``、``option.aggregate_params``、
    ``option.conversation_init_ext``。``agent_mode`` 固定 Chat 模式（``"2"``）。

    纯模型无会话模式（用户铁律：不要在豆包 App 多出会话）：
    - ``option.message_storage_type = 1``（``TOOL_MESSAGE``，不落会话）；
    - ``option.need_create_conversation = False``；
    - ``client_meta.conversation_id`` 恒为空串——**任何情况下都不向上游传非空
      conversation_id**（``req.conversation_id`` 被忽略，只为签名兼容保留）。
      实测：``message_storage_type=1`` + ``need_create_conversation=False`` 时
      上游 ``SSE_ACK.conversation_id`` 回 ``"0"``（无会话），正文照常流式返回；
      但 ``local_conversation_id`` 带 ``cli-xxxx`` 仍必传（为空会报 ``710020202``）。
    """
    now_ms = req.now_ms if req.now_ms is not None else int(time.time() * 1000)
    now_sec = req.now_sec if req.now_sec is not None else now_ms // 1000
    need_create = False
    local_message_id = str(uuid.uuid4())
    block_id = str(uuid.uuid4())
    local_conversation_id = "cli-" + uuid.uuid4().hex[:16]
    workspace = req.workspace or "/tmp"
    item_key = req.model_item_key
    extra = dict(req.model_extra_params or {})
    effort = int(req.reasoning_effort)

    deep_think = item_key if item_key.isdigit() else (req.item_id or "10001")
    try:
        deep_think_num = int(deep_think)
    except (TypeError, ValueError):
        deep_think_num = 0

    task_param = {
        "runtime_type": 2,
        "workspace": workspace,
        "sandbox_auth_type": 0,
        "local_device_id": req.device_id or "",
        "local_app_id": CLI_AID,
    }
    general_task_param = {
        "action": 0,
        "thread_local_message_id": [local_message_id],
        "runtime_type": 2,
        "client_option": {
            "enable_sandbox": False,
            "sandbox_auth_type": 0,
            "os": "Mac",
            "shared_folder_path": [workspace],
            "workspace": workspace,
        },
        "agent_task_param": task_param,
        "agent_task_param_change": {
            "runtime_changed": False,
            "device_changed": False,
            "sandbox_auth_type_changed": False,
        },
        "need_modify_conversation": False,
        "task_input_json": json.dumps(
            {"schema_version": 1, "agents_md": {"state": 2, "files": []}},
            ensure_ascii=False,
        ),
    }
    gtp_json = json.dumps(general_task_param, ensure_ascii=False)

    conversation_init_ext: dict[str, Any] = {
        "agent_task_param": json.dumps(task_param, ensure_ascii=False),
        "model_item_key": item_key,
        "reasoning_effort": str(effort),
        "mode_id": req.mode_id,
    }

    model_config: dict[str, Any] = {
        "model_item_key": item_key,
        "model_extra_params": extra,
        "reasoning_effort": effort,
    }
    if req.memory_profile_key:
        model_config["memory_profile_key"] = str(req.memory_profile_key)

    option: dict[str, Any] = {
        "send_message_scene": "",
        "create_time_ms": now_ms,
        "collect_id": "",
        "is_audio": False,
        "answer_with_suggest": False,
        "tts_switch": False,
        "need_deep_think": deep_think_num,
        "agent_mode": int(req.agent_mode),
        "click_clear_context": False,
        "from_suggest": False,
        "is_regen": False,
        "is_replace": False,
        "is_from_click_option": False,
        "is_from_click_softlink": False,
        "disable_sse_cache": False,
        "select_text_action": "",
        "is_select_text": False,
        "resend_for_regen": False,
        "scene_type": 0,
        "unique_key": local_conversation_id,
        "start_seq": 0,
        "need_create_conversation": need_create,
        "conversation_init_ext": conversation_init_ext,
        "regen_query_id": [],
        "edit_query_id": [],
        "regen_instruction": "",
        "no_replace_for_regen": False,
        "message_from": 0,
        "shared_app_name": "",
        "shared_app_id": "",
        "sse_recv_event_options": {"support_chunk_delta": True},
        "support_lazy_fetch_stream": True,
        "general_task_param": general_task_param,
        "recovery_option": {
            "is_recovery": False,
            "req_create_time_sec": now_sec,
            "append_sse_event_scene": 0,
        },
        "message_storage_type": MESSAGE_STORAGE_TYPE_EPHEMERAL,
        "related_deleted_message_ids": {},
        "connector_info_list": [],
        "model_config": model_config,
        "aggregate_params": {
            "conversation_mode": "",
            "mode_id": req.mode_id,
            "model_item_key": item_key,
            "agent_mode": req.agent_mode,
            "reasoning_effort": str(effort),
            "provider_id": str(extra.get("provider_id") or ""),
        },
    }
    ext: dict[str, Any] = {
        "is_acp": "false",
        "use_deep_think": str(deep_think),
        "agent_mode": req.agent_mode,
        "general_task_param": gtp_json,
        "sub_conv_firstmet_type": "1",
    }

    return {
        "client_meta": {
            "local_conversation_id": local_conversation_id,
            # 无会话模式：恒空串（绝不把任何 conversation_id 传给上游）
            "conversation_id": "",
            "bot_id": req.bot_id,
            "last_section_id": "",
            "last_message_index": 0,
            "local_permissions": [],
        },
        "messages": [{
            "local_message_id": local_message_id,
            "content_block": [{
                "block_type": 10000,
                "block_id": block_id,
                "parent_id": "",
                "content": {"text_block": {"text": req.text}},
            }],
            "message_status": 0,
        }],
        "option": option,
        "user_context": [],
        "ext": ext,
    }


# ---------------------------------------------------------------------------
# SSE 解析
# ---------------------------------------------------------------------------


@dataclass
class SseEvent:
    """解析后的单个 SSE 事件（``name`` 为事件名，``data`` 为解析后的 JSON）。"""

    name: str
    raw: str
    data: Any
    #: 本事件产生的增量：``[("text"|"reasoning", delta)]``（看门狗/流式复用）。
    deltas: list[tuple[str, str]] = field(default_factory=list)


class SseParser:
    """豆包 SSE 增量解析状态机（逐行喂文本，产出 :class:`SseEvent`）。

    与官方 CLI / doubao2api 对齐：

    - ``CHUNK_DELTA``：``{"text": "..."}`` 正文增量（优先）；
    - ``STREAM_CHUNK``：``patch_op[].patch_value.content_block[]``，
      ``block_type=10000`` 的 ``text_block.text``（去重见 ``saw_chunk_delta``），
      ``block_type=10040`` 的 ``thinking_block.streaming_title/finish_title``（思考）；
    - ``SSE_ACK``：``ack_client_meta.conversation_id``；
    - ``SSE_REPLY_END``：``end_type``（1=MsgFinish 2=AnswerFinish 3=ReplyFinish）；
    - ``STREAM_ERROR``：``{error_code, error_msg, is_retryable}``；
    - ``gateway-error``：网关错误。
    """

    def __init__(self) -> None:
        self._event = ""
        self._data_lines: list[str] = []
        self._buf = ""
        self.saw_chunk_delta = False
        self.conversation_id = ""
        self.section_id = ""
        self.text: list[str] = []
        self.reasoning: list[str] = []
        self.error: str = ""
        self.brief: str = ""
        self.error_code: str = ""
        self.finished = False
        self.end_type: int = 0
        self.events: list[SseEvent] = []
        self._seen_thinking_blocks: set[str] = set()
        self._text_len = 0
        self._reason_len = 0
        self._current_event: SseEvent | None = None

    # -- 低层：喂字节/行 ---------------------------------------------------

    def feed(self, chunk: str) -> list[SseEvent]:
        """喂一段文本，返回本次解析出的事件。"""
        self._buf += chunk
        out: list[SseEvent] = []
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            ev = self._handle_line(line)
            if ev is not None:
                out.append(ev)
        return out

    def close(self) -> list[SseEvent]:
        """流结束：冲刷缓冲。"""
        out: list[SseEvent] = []
        if self._buf:
            ev = self._handle_line(self._buf)
            self._buf = ""
            if ev is not None:
                out.append(ev)
        ev = self._dispatch()
        if ev is not None:
            out.append(ev)
        return out

    def _handle_line(self, raw: str) -> SseEvent | None:
        line = raw.rstrip("\r")
        if line == "":
            return self._dispatch()
        if line.startswith(":"):
            return None  # 注释帧
        if line.startswith("event:"):
            self._event = line[6:].strip()
            return None
        if line.startswith("data:"):
            self._data_lines.append(line[5:].strip())
            return None
        return None

    def _dispatch(self) -> SseEvent | None:
        if not self._event and not self._data_lines:
            return None
        name = self._event
        payload = "\n".join(self._data_lines)
        self._event = ""
        self._data_lines = []
        if not payload:
            return None
        try:
            data: Any = json.loads(payload)
        except (TypeError, ValueError):
            data = None
        ev = SseEvent(name=name, raw=payload, data=data)
        self.events.append(ev)
        self._current_event = ev
        try:
            self._apply(ev)
        finally:
            self._current_event = None
        return ev

    # -- 语义 ---------------------------------------------------------------

    def _apply(self, ev: SseEvent) -> None:
        name = ev.name
        data = ev.data
        if name == "STREAM_MSG_NOTIFY":
            # 正文首段通过该事件下发（如 "<tool"），随后 STREAM_CHUNK 给第二段（"_call"），
            # 再之后才是 CHUNK_DELTA 增量。漏掉这一帧会丢开头，工具标签变成 "_call>" 无法识别。
            if isinstance(data, dict):
                content = data.get("content") or {}
                blocks = content.get("content_block") if isinstance(content, dict) else None
                if isinstance(blocks, list) and not self.saw_chunk_delta and not self.text:
                    for block in blocks:
                        self._apply_block(block)
            return
        if name == "CHUNK_DELTA":
            if isinstance(data, dict) and isinstance(data.get("text"), str) and data["text"]:
                self.saw_chunk_delta = True
                self._emit_text(data["text"])
            return
        if name == "STREAM_CHUNK":
            if not isinstance(data, dict):
                return
            for op in data.get("patch_op") or []:
                if not isinstance(op, dict):
                    continue
                value = op.get("patch_value")
                blocks = value.get("content_block") if isinstance(value, dict) else None
                if not isinstance(blocks, list):
                    continue
                for block in blocks:
                    self._apply_block(block)
            return
        if name == "SSE_ACK":
            meta = (data or {}).get("ack_client_meta") if isinstance(data, dict) else None
            if isinstance(meta, dict):
                # 无会话模式（message_storage_type=1）：上游不建会话，ack 里 conversation_id
                # 是字符串 "0"，归一化成 ""——绝不把 "0" 当有效会话 id 交给上层。
                cid = meta.get("conversation_id")
                if cid is not None and str(cid).strip() not in ("", "0"):
                    self.conversation_id = str(cid).strip()
                if meta.get("section_id"):
                    self.section_id = str(meta["section_id"])
            return
        if name == "SSE_REPLY_END":
            if isinstance(data, dict):
                try:
                    self.end_type = int(data.get("end_type") or 0)
                except (TypeError, ValueError):
                    self.end_type = 0
                # end_type 3 = ReplyFinish（整个回复结束）；2 = AnswerFinish 也收尾
                if self.end_type >= 2:
                    self.finished = True
                # brief 是官方完整回复文本（end_type==1 时下发）。
                # 若增量拼接结果与 brief 不一致（如开头/中间漏段），以 brief 为准对齐。
                brief = (data.get("msg_finish_attr") or {}).get("brief")
                if isinstance(brief, str) and brief and not self.content.strip():
                    self.saw_chunk_delta = True
                    self._emit_text(brief)
                # 另存一份官方 brief 供工具调用解析兜底（豆包 brief 常把 <tool_call> 剥成纯 JSON）
                if isinstance(brief, str) and brief:
                    self.brief = brief
            return
        if name == "STREAM_ERROR":
            if isinstance(data, dict):
                self.error_code = str(data.get("error_code") or "")
                self.error = str(data.get("error_msg") or data.get("message") or "stream error")
                extra = data.get("extra")
                if isinstance(extra, dict) and extra.get("decision"):
                    self.error += f" ({extra['decision']})"
            else:
                self.error = ev.raw[:300]
            return
        if name == "gateway-error":
            if isinstance(data, dict):
                self.error_code = str(data.get("code") or "")
                self.error = str(data.get("message") or "gateway error")
            else:
                self.error = ev.raw[:300]
            return

    def _apply_block(self, block: Any) -> None:
        if not isinstance(block, dict):
            return
        try:
            block_type = int(block.get("block_type") or 0)
        except (TypeError, ValueError):
            return
        content = block.get("content") or {}
        if not isinstance(content, dict):
            return
        if block_type == 10000:
            text = (content.get("text_block") or {}).get("text")
            if (
                not self.saw_chunk_delta
                and isinstance(text, str) and text
            ):
                self._emit_text(text)
        elif block_type == 10040:
            thinking = content.get("thinking_block") or {}
            if isinstance(thinking, dict):
                title = thinking.get("streaming_title") or thinking.get("finish_title")
                bid = block.get("block_id") or ""
                # 同一个思考块在 stream/finish 两次 patch 里都会带 title，去重
                if isinstance(title, str) and title and bid not in self._seen_thinking_blocks:
                    self._seen_thinking_blocks.add(bid)
                    self._emit_reasoning(title)
        elif block_type == 10082:
            ask = content.get("interaction_ask_block") or {}
            questions = ask.get("questions") if isinstance(ask, dict) else None
            if isinstance(questions, list) and questions:
                titles = [
                    str(q.get("title")) for q in questions
                    if isinstance(q, dict) and q.get("title")
                ]
                if titles:
                    self._emit_text("\n".join(titles))
        # 其它 block_type（代码块/链接等）暂不映射为正文，避免重复/噪声

    def _emit_text(self, delta: str) -> None:
        self._text_len += len(delta)
        self.text.append(delta)
        self._emit_delta("text", delta)

    def _emit_reasoning(self, delta: str) -> None:
        self._reason_len += len(delta)
        self.reasoning.append(delta)
        self._emit_delta("reasoning", delta)

    def _emit_delta(self, kind: str, delta: str) -> None:
        if self._current_event is not None:
            self._current_event.deltas.append((kind, delta))

    @property
    def content(self) -> str:
        return "".join(self.text)

    @property
    def reasoning_content(self) -> str:
        return "".join(self.reasoning)


# ---------------------------------------------------------------------------
# 工具调用解析（文本约定）
# ---------------------------------------------------------------------------


@dataclass
class ParsedToolCall:
    id: str
    name: str
    arguments: str  # JSON 字符串


def _coerce_args(raw: Any) -> str:
    if isinstance(raw, str):
        return raw
    if raw is None:
        return "{}"
    try:
        return json.dumps(raw, ensure_ascii=False)
    except (TypeError, ValueError):
        return "{}"


def estimate_tokens(text: str) -> int:
    """字符估算 token（参照 dz ``internal_server_handler.go`` 的 ``estimateTokens``：
    rune 数 / 1.7，向上取整）。上游 SSE 不返回 usage 时的统一口径。"""
    import math

    if not text:
        return 0
    return max(1, int(math.ceil(len(text) / 1.7)))


def _tool_name_set(tools: Any) -> set[str] | None:
    """OpenAI ``tools`` 数组 → 工具名白名单（无 tools 返回 None=不限制）。"""
    if not isinstance(tools, list) or not tools:
        return None
    names: set[str] = set()
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        name = fn.get("name") or t.get("name")
        if isinstance(name, str) and name.strip():
            names.add(name.strip())
    return names or None


def extract_tool_calls(
    text: str,
    *,
    allowed_tools: set[str] | None = None,
) -> tuple[str, list[ParsedToolCall]]:
    """从模型输出里抽出 ``<tool_call>{...}</tool_call>``。

    返回 ``(remaining_text, tool_calls)``：``remaining_text`` 是去掉工具块后的
    可见文本；工具块解析失败的保留原文（不静默丢弃）。

    ``allowed_tools``：请求带了 ``tools`` 清单时传工具名白名单，兜底解析（纯 JSON /
    代码块）只认白名单里的工具名——避免把用户要的普通 JSON 答案（``{"name":"config",
    "value":1}``）误吞成工具调用。``<tool_call>`` 标签块是模型显式约定，仍按标签认
    （不要求白名单）。

    裸 JSON 兜底（官方 brief 会把 ``<tool_call>`` 标签剥掉）必须同时满足：
    dict、含非空字符串 ``name``、**且含 ``arguments`` 键**。
    """
    if not text:
        return "", []
    calls: list[ParsedToolCall] = []
    consumed: list[tuple[int, int]] = []

    def _try_parse(obj: Any) -> ParsedToolCall | None:
        if not isinstance(obj, dict):
            return None
        fn = obj.get("function") if isinstance(obj.get("function"), dict) else obj
        name = fn.get("name") or obj.get("name")
        if not isinstance(name, str) or not name.strip():
            return None
        args = fn.get("arguments", obj.get("arguments", {}))
        return ParsedToolCall(
            id=f"call_{uuid.uuid4().hex[:24]}",
            name=name.strip(),
            arguments=_coerce_args(args),
        )

    def _try_parse_fallback(obj: Any) -> ParsedToolCall | None:
        """兜底（无标签）只认「明确是工具调用」的 JSON：必须有 arguments 键。"""
        if not isinstance(obj, dict):
            return None
        fn = obj.get("function") if isinstance(obj.get("function"), dict) else obj
        name = fn.get("name") or obj.get("name")
        if not isinstance(name, str) or not name.strip():
            return None
        if "arguments" not in obj and not isinstance(obj.get("function"), dict):
            return None
        if allowed_tools is not None and name.strip() not in allowed_tools:
            return None
        return _try_parse(obj)

    matches = list(_TOOL_CALL_RE.finditer(text))
    if not matches and "</tool_call>" in text:
        # 防御性兼容：若流中首段仍丢失导致变成 _call>{...}</tool_call>，也能识别出工具调用
        for m in re.finditer(r"(?:<tool_call>|_call>\s*)(\{.*?\})\s*</tool_call>", text, re.S):
            matches.append(m)
    for m in matches:
        try:
            obj = json.loads(m.group(1))
        except (TypeError, ValueError):
            continue
        call = _try_parse(obj)
        if call is not None:
            calls.append(call)
            consumed.append((m.start(), m.end()))

    if not calls:
        # 兜底：模型把工具调用包在 ```json 代码块里（而非 <tool_call> 标签）
        for m in _FENCED_JSON_RE.finditer(text):
            try:
                obj = json.loads(m.group(1))
            except (TypeError, ValueError):
                continue
            call = _try_parse_fallback(obj)
            if call is not None:
                calls.append(call)
                consumed.append((m.start(), m.end()))

    if not calls:
        # 兜底：豆包官方 brief / 纯 JSON 输出会把标签去掉，直接输出 {"name":..., "arguments":...}
        stripped = text.strip()
        candidates = [stripped]
        m_open = stripped.find('{"name"')
        if m_open > 0:
            candidates.append(stripped[m_open:])
        for cand in candidates:
            try:
                obj = json.loads(cand)
            except (TypeError, ValueError):
                continue
            call = _try_parse_fallback(obj)
            if call is not None:
                calls.append(call)
                consumed.append((text.index(cand), text.index(cand) + len(cand)))
                break

    if not consumed:
        return text, []

    consumed.sort()
    pieces: list[str] = []
    cursor = 0
    for start, end in consumed:
        if start > cursor:
            pieces.append(text[cursor:start])
        cursor = max(cursor, end)
    if cursor < len(text):
        pieces.append(text[cursor:])
    remaining = "".join(pieces).strip()
    return remaining, calls


#: 流式文本里的工具块起点标记：``<tool_call>`` 标签，或官方 brief 把标签剥成裸 JSON。
_TC_TAG = "<tool_call>"
_TC_TAG_CLOSER = "</tool_call>"


def _json_head_for_tool(compact: str) -> tuple[bool, bool]:
    """紧凑化（去空白/换行）后的开头是否为 ``{"name"`` 的工具 JSON 前缀。

    返回 ``(is_prefix, is_confirmed)``：
    - ``is_prefix``：还可能是 ``{"name"`` / ``{"arguments"`` 的开头，要继续缓冲；
    - ``is_confirmed``：已经出现 ``"name"`` 或 ``"arguments"``（进入工具块）；
    - 两者皆 False：已证伪（如 ``{"value":1}``、``{"ok": true}``），应立即 flush。
    """
    if not compact:
        return True, False
    head = compact[:24]
    if head.startswith('{"name"') or head.startswith('{"arguments"'):
        return False, True
    targets = ('{"name"', '{"arguments"')
    for t in targets:
        if t.startswith(head):
            return True, False
    return False, False


def is_tool_like_text(text: str) -> bool:
    """整段正文像工具块吗（``<tool_call>`` 或裸 JSON 工具调用）？

    用于流已经直通过正文后、末尾才出现工具块的情况：工具块本身不能当正文吐，
    由 :func:`extract_tool_calls` 解析成 tool_calls。
    """
    stripped = (text or "").strip()
    if not stripped:
        return False
    if _TC_TAG in stripped or "_call>" in stripped and _TC_TAG_CLOSER in stripped:
        return True
    if stripped.startswith("{"):
        compact = stripped.replace("\n", "").replace("\r", "").replace(" ", "").replace("\t", "")
        if not (compact.startswith('{"name"') or compact.startswith('{"arguments"')):
            return False
        try:
            obj = json.loads(stripped)
        except (TypeError, ValueError):
            return False
        return isinstance(obj, dict) and "arguments" in obj
    return False


class StreamTextSplitter:
    """流式正文的「工具块 / 普通文本」分流器。

    问题（审计 P0-2）：upstream 把 ``<tool_call>`` 拆成 ``"<"`` / ``"<t"`` 等短 delta
    时，旧逻辑「见到前缀就永久进 tool block」，后续正文全被吞。这里改成：

    - 只有**累计完整匹配** ``<tool_call>``（或 JSON 工具前缀 ``{"name"`` /
      ``{"arguments"``）才进工具块；
    - 缓冲期间**被后续字符证伪**（不再是前缀）→ 立刻把 pending 当普通正文 flush；
    - 流结束时 pending 仍不是完整工具标记 → 也作为普通正文输出，绝不丢弃；
    - 进入工具块后普通文本不再外发（工具调用在流尾统一解析成 tool_calls）。
    """

    def __init__(self) -> None:
        self._pending = ""
        self._in_tool = False
        self._first = True
        self._plain = False

    @property
    def in_tool_block(self) -> bool:
        return self._in_tool

    def feed(self, text: str) -> list[str]:
        """喂一个 text delta，返回应立即外发的普通文本片段（可能为空）。"""
        if not text or self._in_tool:
            return []
        if self._plain:
            # 直通模式（已确认不是工具块）：只有可能开启 <tool_call> 的尾巴需缓冲
            combined = self._pending + text
            self._pending = ""
            idx = combined.find(_TC_TAG)
            if idx >= 0:
                head = combined[:idx]
                self._in_tool = True
                return [head] if head else []
            keep = 0
            for k in range(min(len(combined), len(_TC_TAG) - 1), 0, -1):
                if _TC_TAG.startswith(combined[-k:]):
                    keep = k
                    break
            if keep:
                self._pending = combined[-keep:]
                head = combined[:-keep]
            else:
                head = combined
            return [head] if head else []
        # 首包阶段：判断是不是工具块起点
        self._pending += text
        stripped = self._pending.lstrip()
        if not stripped:
            return []  # 全是前导空白：留着，等下一个 delta
        if stripped.startswith(_TC_TAG):
            self._in_tool = True
            self._pending = ""
            return []
        if len(stripped) < len(_TC_TAG) and _TC_TAG.startswith(stripped):
            return []  # 仍是 <tool_call> 的前缀，等下一帧
        if stripped[0] == "{":
            compact = stripped.replace("\n", "").replace("\r", "").replace(" ", "").replace("\t", "")
            is_prefix, is_confirmed = _json_head_for_tool(compact)
            if is_confirmed:
                # 仅凭 {"name" 前缀还不能确认是工具调用（普通 JSON 答案也是 {"name":...）：
                # 等整段 JSON 或出现 "arguments" 键再定。
                # 已确认出现 "arguments" 键 → 立刻进工具块
                if ',"arguments"' in compact or '{"arguments"' in compact:
                    self._in_tool = True
                    self._pending = ""
                    return []
                return []  # 继续攒着，等下一帧判断
            if is_prefix:
                return []  # 仍是 {"name" 前缀，等下一帧
            # 看起来是 JSON 工具块的开头但尚未确认：若 pending 已能完整解析（说明只是
            # 一段普通 JSON 答案，如 {"name":"config","value":1}）且不像工具调用 → 证伪
            if stripped.endswith("}") and not is_tool_like_text(stripped):
                self._plain = True
                out = self._pending
                self._pending = ""
                return [out] if out else []
        # 证伪：不是工具块 → 放出 pending，进入直通模式
        self._plain = True
        self._first = False
        out = self._pending
        self._pending = ""
        return [out] if out else []

    def finish(self) -> list[str]:
        """流结束：把仍剩的 pending 作为普通文本吐出（除非已进工具块）。"""
        if self._in_tool:
            self._pending = ""
            return []
        rest = self._pending
        self._pending = ""
        return [rest] if rest else []


def streaming_toolcall_visible_text(text: str) -> str:
    """流式阶段：抑制 ``<tool_call>`` 块的可见输出（未闭合前缓冲）。"""
    idx = text.find("<tool_call>")
    if idx < 0:
        return text
    return text[:idx]


def iter_tool_calls_from_events(events: Iterable[SseEvent]) -> list[ParsedToolCall]:
    """（测试用）从已解析事件里抽工具调用。"""
    parser = SseParser()
    for ev in events:
        parser._apply(ev)
    _, calls = extract_tool_calls(parser.content)
    return calls
