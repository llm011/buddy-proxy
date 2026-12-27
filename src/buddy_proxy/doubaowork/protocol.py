"""豆包工作 ``/chat/completion`` 协议层：请求体构造 + SSE 解析 + 工具调用约定。

纯函数、无 IO，便于单测。请求体字段对齐官方豆包 CLI 2.41.1 与
``yyydsz/doubao2api``（实测：``/chat/completion`` 不需要 ``a_bogus``/``msToken``
签名，携带登录 Cookie 即可，见 docs）。

关键约定：
- ``model_item_key`` 必须在 ``option.model_config``、``option.aggregate_params``、
  ``option.conversation_init_ext`` 三处一致（否则服务端会忽略/报错）；
- ``agent_mode`` 固定 ``"2"``（Chat 模式）：``agent_mode="1"``（Work 模式）会让
  服务端云沙箱跑原生工具，看不到本机文件，且不会按我们的文本工具约定输出；
- 多轮：上游无原生 messages 数组，把历史压成一段文本（与 doubao2api 首轮
  flatten 一致）；``conversation_id`` 只用于同一账号内的连续会话，多账号之间不串；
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


def _flatten_history(messages: list[dict[str, Any]], *, include_system: bool = True) -> str:
    """把 OpenAI messages 压成一段文本（首轮/无会话时携带全部历史）。"""
    lines: list[str] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        if role == "system" and not include_system:
            continue
        content = extract_text(msg.get("content"))
        if not content.strip():
            continue
        if role == "system":
            lines.append(f"[system]: {content}")
        elif role == "assistant":
            lines.append(f"[assistant]: {content}")
        elif role == "tool":
            name = msg.get("name") or ""
            lines.append(f"[tool:{name}]: {content}" if name else f"[tool]: {content}")
        else:
            lines.append(f"[user]: {content}")
    return "\n".join(lines)


def _last_user_text(messages: list[dict[str, Any]]) -> str:
    for msg in reversed(messages):
        if isinstance(msg, dict) and msg.get("role") == "user":
            return extract_text(msg.get("content"))
    return ""


#: 豆包上游单次请求的**总文本字符数**硬上限实测约 262,144（与模型 token 窗口无关，
#: 见 2026-12-27 对照实验：260k 字符 6.85s 通过，280k 字符 0.31s 秒拒 613020001）。
#: 本地留 ~22k 余量给角色标签、提示词模板与协议开销，超过即判定「豆包装不下」。
MAX_INPUT_CHARS = 240_000

#: 工具描述长度分档（字符）：逐级收紧，直到总 prompt 塞进 MAX_INPUT_CHARS。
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


def build_user_prompt(
    messages: list[dict[str, Any]],
    *,
    tools: Any = None,
    tool_choice: Any = None,
    has_conversation: bool = False,
) -> str:
    """把 messages + tools 组装成发给豆包的单段文本。"""
    body = _last_user_text(messages)
    if not body.strip():
        # 没有 user 消息（如只有 system）→ 用最后一条非空消息兜底
        for msg in reversed(messages):
            text = extract_text(msg.get("content")) if isinstance(msg, dict) else ""
            if text.strip():
                body = text
                break
    # 逐级收紧工具描述预算，尽量把总 prompt 压进豆包上游单条 26.2 万字符硬上限。
    chosen = ""
    for desc_max in _DESC_BUDGETS:
        parts: list[str] = []
        tools_prompt = _format_tools_for_prompt(tools, tool_choice, desc_max=desc_max)
        if tools_prompt:
            parts.append(tools_prompt)
        # 历史：会话已有 conversation_id 时不再重复压历史（上游自带上下文），
        # 只在首轮/无会话时 flatten，避免双份上下文。
        if not has_conversation and len(messages) > 1:
            hist = _flatten_history(messages[:-1])
            if hist.strip():
                parts.append(hist)
        parts.append(body)
        candidate = "\n\n".join(p for p in parts if p)
        chosen = candidate
        if len(candidate) <= MAX_INPUT_CHARS:
            break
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


def build_payload(req: CompletionRequest) -> dict[str, Any]:
    """构造 ``/chat/completion`` 请求体。

    ``model_item_key`` 三处一致：``option.model_config``、``option.aggregate_params``、
    ``option.conversation_init_ext``。``agent_mode`` 固定 Chat 模式（``"2"``）。
    """
    now_ms = req.now_ms if req.now_ms is not None else int(time.time() * 1000)
    now_sec = req.now_sec if req.now_sec is not None else now_ms // 1000
    need_create = not req.conversation_id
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
        "message_storage_type": 0,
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
            "conversation_id": req.conversation_id,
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
                if meta.get("conversation_id"):
                    self.conversation_id = str(meta["conversation_id"])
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
                # brief 是完整答案的兜底（当增量没拿到文本时）
                brief = (data.get("msg_finish_attr") or {}).get("brief")
                if (
                    isinstance(brief, str) and brief and not self.text
                    and not self.saw_chunk_delta
                ):
                    self._emit_text(brief)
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


def extract_tool_calls(text: str) -> tuple[str, list[ParsedToolCall]]:
    """从模型输出里抽出 ``<tool_call>{...}</tool_call>``。

    返回 ``(remaining_text, tool_calls)``：``remaining_text`` 是去掉工具块后的
    可见文本；工具块解析失败的保留原文（不静默丢弃）。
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

    for m in _TOOL_CALL_RE.finditer(text):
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
            if not isinstance(obj, dict):
                continue
            if "name" not in obj and "function" not in obj:
                continue
            call = _try_parse(obj)
            if call is not None:
                calls.append(call)
                consumed.append((m.start(), m.end()))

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
