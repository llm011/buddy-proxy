"""请求体转换（OpenAI chat → Kiro CodeWhisperer generateAssistantResponse）。

从 ``provider.py`` 拆出：这组纯函数只做消息折叠、工具配对修复、模型名解析，
不碰网络、不读账号。拆开后单独测转换边界更方便。
"""

from __future__ import annotations

import json
import uuid
from typing import Any


def _messages_to_conversation(body: dict[str, Any],
                              id_map: dict[str, str] | None = None
                              ) -> tuple[str, str, list[dict[str, Any]]]:
    """把 chat 的 messages 压成 Kiro 的 conversationState。

    Kiro 的形状是「历史 + 当前消息」，没有独立的 system 字段——system 内容
    拼到**当前用户消息**前面（这是社区实现的通行做法，实测可用）。

    返回 ``(content, model_id, history)``。

    ⚠ **``history`` 必须真的发给上游**，否则模型完全失忆。踩过的坑：
    这个函数一开始只返回 ``(content, model_id)``，把算好的 ``turns`` 直接丢掉，
    于是每次请求都只有最后一条 user 消息——表现是「在 dsh 里聊了两句，第三句
    就忘记前面说过什么」，而换别的通道（如 deepseek）正常，极易误判成上游问题。

    ``history`` 的元素是 Kiro 的形状（实测可用，问它「我叫什么」能正确答出）::

        {"userInputMessage": {"content": ..., "modelId": ..., "origin": "AI_EDITOR"}}
        {"assistantResponseMessage": {"content": ...}}

    只取最后一条 user 作为 currentMessage，其余按序进 history。连续同角色
    的消息合并：Kiro 对角色交替没有严格校验，但合并能少掉「assistant 空串」
    这类上游会挑刺的形态。
    """
    messages = body.get("messages") or []
    system_parts: list[str] = []
    turns: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "")
        content = msg.get("content")
        if isinstance(content, list):
            # 分块数组：拼 text 块；tool_result 块单独收（Anthropic 风格客户端
            # 会把工具结果放在 user 消息的 content 数组里）
            texts: list[str] = []
            tool_results: list[dict[str, Any]] = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text":
                    texts.append(str(block.get("text") or ""))
                elif block.get("type") == "tool_result":
                    tool_results.append(block)
            content = "".join(texts)
            if tool_results:
                text = str(content or "")
                if turns and turns[-1]["role"] == "user":
                    turns[-1].setdefault("tool_results", []).extend(tool_results)
                    if text.strip():
                        turns[-1]["content"] += "\n\n" + text
                else:
                    turns.append({"role": "user", "content": text,
                                  "tool_results": tool_results})
                continue
        text = str(content or "")
        if role in ("system", "developer"):
            if text.strip():
                system_parts.append(text)
            continue
        if role == "tool":
            # OpenAI 风格：工具结果在独立的 tool 角色消息里，靠 tool_call_id 关联
            tool_result = {
                "tool_use_id": str(msg.get("tool_call_id") or ""),
                "text": text,
            }
            if turns and turns[-1]["role"] == "user":
                turns[-1].setdefault("tool_results", []).append(tool_result)
            else:
                turns.append({"role": "user", "content": "",
                              "tool_results": [tool_result]})
            continue
        if role == "assistant":
            # assistant 可能带 tool_calls（OpenAI 用法）
            calls = msg.get("tool_calls")
            tool_uses: list[dict[str, Any]] = []
            if isinstance(calls, list):
                for call in calls:
                    if not isinstance(call, dict):
                        continue
                    fn = call.get("function") or {}
                    raw_args = fn.get("arguments")
                    if isinstance(raw_args, str):
                        try:
                            parsed_args = json.loads(raw_args)
                        except ValueError:
                            parsed_args = {}
                    elif isinstance(raw_args, dict):
                        parsed_args = raw_args
                    else:
                        parsed_args = {}
                    tool_uses.append({
                        "toolUseId": str(call.get("id") or ""),
                        "name": str(fn.get("name") or ""),
                        "input": parsed_args if isinstance(parsed_args, dict) else {},
                    })
            if turns and turns[-1]["role"] == "assistant":
                turns[-1]["content"] += ("\n\n" + text) if text.strip() else ""
                if tool_uses:
                    turns[-1].setdefault("tool_uses", []).extend(tool_uses)
            else:
                turns.append({"role": "assistant", "content": text,
                              **({"tool_uses": tool_uses} if tool_uses else {})})
            continue
        if role not in ("user", "assistant"):
            continue
        # ⚠ 带 tool_results 的 turn **不能**被后续 user 消息合并：
        # 它必须独立成一个 user 轮次，紧跟在 assistant 的 toolUses 之后，
        # 否则最后一条会被 pop 成 currentMessage，tool_result 随之丢失，
        # 上游报 TOOL_USE_RESULT_MISMATCH（踩过一次）。
        can_merge = (turns and turns[-1]["role"] == role and role == "user"
                     and not turns[-1].get("tool_results"))
        if can_merge:
            turns[-1]["content"] += "\n\n" + text
        else:
            turns.append({"role": role, "content": text})
    model_id = str(body.get("model") or "").strip()
    current = turns.pop() if turns else {"role": "user", "content": "hi"}
    content = str(current.get("content") or "")
    if system_parts:
        prefix = "\n\n".join(system_parts)
        content = f"{prefix}\n\n{content}" if content else prefix
    # 转成 Kiro 的 history 形状。
    #
    # 空内容的历史条目一般跳过，但**带工具结果的不能跳**——那是模型上一轮
    # 行动的产出，丢了它模型就不知道工具跑过。
    tool_specs = _tools_to_kiro(body.get("tools"))
    history: list[dict[str, Any]] = []
    for turn in turns:
        text = str(turn.get("content") or "")
        if turn.get("role") == "assistant":
            uses = turn.get("tool_uses") or []
            if not text.strip() and not uses:
                continue
            entry: dict[str, Any] = {"content": text}
            if uses:
                entry["toolUses"] = uses
            history.append({"assistantResponseMessage": entry})
        else:
            results = turn.get("tool_results") or []
            if not text.strip() and not results:
                continue
            msg: dict[str, Any] = {
                "content": text, "modelId": model_id, "origin": "AI_EDITOR"}
            if results:
                msg["userInputMessageContext"] = {"toolResults": [
                    _tool_result_to_kiro(r) for r in results]}
            history.append({"userInputMessage": msg})
    # history 里的 modelId 也要换成上游名。
    # _messages_to_conversation 拿到的 model 是客户端原话（可能带 ``kiro/``
    # 前缀），而 history 条目是在 _chat_to_kiro 解析之前构造的——不在这里统一
    # 覆盖，历史条目会漏前缀给上游（踩过一次）。
    upstream_model = _resolve_upstream_model(model_id, id_map or {})
    for entry in history:
        user_msg = entry.get("userInputMessage")
        if user_msg is not None and "modelId" in user_msg:
            user_msg["modelId"] = upstream_model
    # ⚠ **配对修复**：上游对 toolUse/toolResult 的要求是硬约束——
    # ``toolUses`` 后面必须紧跟一条含对应 ``toolResults`` 的 user 消息，
    # **一个都不能缺**，否则整条请求 400::
    #
    #     messages.710: `tool_use` ids were found without `tool_result` blocks
    #     immediately after: toolu_bdrk_01YFVaiNmbRBq7kv5yZde3r8
    #
    # 客户端历史里出现下列情况时会破坏配对，任何一种都会让整轮对话中断：
    #
    # 1. **工具调用后对话就结束了**（用户看到工具跑完就没再发消息）——
    #    那条 assistant 成了 history 最后一条，后面没有 user。
    # 2. **工具结果排在后续 user 消息后面**（客户端把 result 和 next user
    #    的顺序写反了，或者中间插了一条 user）。
    # 3. **客户端直接跳过工具结果**（用户点了「跳过」/执行失败没回填）。
    #
    # 修法：逐条检查每个 ``toolUses``，把缺失的 result 补成「未执行」占位。
    # 用占位而不是删掉 toolUses——删掉会让模型以为它没调用过工具，
    # 下一轮可能重复调用同一个工具；占位则如实告诉它「这次没跑」。
    history = _fix_tool_pairing(history)

    # 把工具定义铺到**每一条** user 历史里。上游要求：用了 toolUse/toolResult
    # 内容块时，那一段上下文必须自己声明 tools，否则 TOOL_CONFIG_MISSING。
    if tool_specs:
        for entry in history:
            user_msg = entry.get("userInputMessage")
            if user_msg is None:
                continue
            ctx = user_msg.setdefault("userInputMessageContext", {})
            ctx.setdefault("tools", tool_specs)
    return content, model_id, history


#: 缺失工具结果时的占位内容。措辞要**如实**：告诉模型这次没执行，
#: 而不是编一个「成功」让它以为拿到了数据。
MISSING_TOOL_RESULT_TEXT = "（该工具本次未执行或无返回结果）"


def _fix_tool_pairing(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """保证每个 ``toolUses`` 后面都有配对的 ``toolResults``。

    上游的约束是硬性的（``TOOL_USE_RESULT_MISMATCH`` 直接 400），而客户端
    历史不保证满足——用户可能工具跑完就不再说话、也可能点「跳过」。
    这里把缺失的结果补成占位，让请求能发出去。

    三种形态分别处理（见调用处的注释）：

    - 后面**没有** user 消息 → 补一条只含 toolResults 的 user
    - 后面**有** user 但缺部分 id → 把缺的塞进那条 user 的 toolResults
    - id 全缺 → 同上

    注意「后面有 user 但不是紧跟」的情况：这里只补紧邻的那一条，
    不去重排历史顺序——那会改变对话语义，风险更大。
    """
    out: list[dict[str, Any]] = []
    for idx, entry in enumerate(history):
        out.append(entry)
        assistant = entry.get("assistantResponseMessage")
        if not isinstance(assistant, dict):
            continue
        uses = assistant.get("toolUses") or []
        if not uses:
            continue
        want = {str(u.get("toolUseId") or "") for u in uses if u.get("toolUseId")}
        if not want:
            continue

        nxt = history[idx + 1] if idx + 1 < len(history) else None
        user_msg = nxt.get("userInputMessage") if isinstance(nxt, dict) else None
        if isinstance(user_msg, dict):
            ctx = user_msg.get("userInputMessageContext")
            if not isinstance(ctx, dict):
                ctx = {}
                user_msg["userInputMessageContext"] = ctx
            results = ctx.get("toolResults")
            if not isinstance(results, list):
                results = []
                ctx["toolResults"] = results
            have = {str(r.get("toolUseId") or "") for r in results}
            missing = want - have
            for tid in want:
                if tid not in missing:
                    continue
                results.append({
                    "toolUseId": tid,
                    "content": [{"text": MISSING_TOOL_RESULT_TEXT}],
                    # 用 error 而不是 success：它确实没有成功产出。
                    # 有的客户端会据 status 决定是否重试，如实标错更有用。
                    "status": "error",
                })
        else:
            # 后面没有 user：补一条只装 toolResults 的
            out.append({"userInputMessage": {
                "content": "",
                "userInputMessageContext": {"toolResults": [
                    {"toolUseId": tid,
                     "content": [{"text": MISSING_TOOL_RESULT_TEXT}],
                     "status": "error"}
                    for tid in want]},
            }})
    return out


def _tool_result_to_kiro(result: dict[str, Any]) -> dict[str, Any]:
    """工具结果 → Kiro 形状。

    两种输入都收：

    - OpenAI 风格（本函数内部统一后的）：``{"tool_use_id": ..., "text": ...}``
    - Anthropic 风格（客户端直接给的分块）：``{"type": "tool_result",
      "tool_use_id": ..., "content": ...}``
    """
    use_id = str(result.get("tool_use_id") or result.get("toolUseId") or "")
    text = result.get("text")
    if text is None:
        content = result.get("content")
        if isinstance(content, list):
            text = "".join(
                str(b.get("text") or "") for b in content if isinstance(b, dict))
        else:
            text = str(content or "")
    is_error = bool(result.get("is_error"))
    return {
        "toolUseId": use_id,
        "content": [{"text": str(text or "")}],
        "status": "error" if is_error else "success",
    }


def _tools_to_kiro(tools: Any) -> list[dict[str, Any]]:
    """OpenAI ``tools`` → Kiro 的 ``toolSpecification`` 列表。

    OpenAI 形状::

        {"type": "function", "function": {"name": ..., "description": ...,
                                          "parameters": {...JSON Schema...}}}

    Kiro 形状::

        {"toolSpecification": {"name": ..., "description": ...,
                               "inputSchema": {"json": {...}}}}

    注意 ``inputSchema`` 外面套了一层 ``json`` —— 这是 Bedrock 的 union 标签，
    直接放 JSON Schema 上去上游不认。

    **调用位置很关键**：实测 ``tools`` 必须放在**每一条** userInputMessage 的
    ``userInputMessageContext`` 里，不是 conversationState 顶层的 ``toolConfig``
    （那样会回 ``TOOL_CONFIG_MISSING``：Bedrock 说「用了 toolUse 却没说有哪些
    工具」）。见 :func:`_history_to_kiro` 与 :func:`_chat_to_kiro`。
    """
    out: list[dict[str, Any]] = []
    for item in tools or []:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if item.get("type") == "function" else item
        if not isinstance(fn, dict):
            continue
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        spec: dict[str, Any] = {"name": name}
        desc = str(fn.get("description") or "").strip()
        if desc:
            spec["description"] = desc
        params = fn.get("parameters")
        # 没有参数的工具也要给个空 object schema——缺 inputSchema 上游会拒
        spec["inputSchema"] = {"json": params if isinstance(params, dict) else {
            "type": "object", "properties": {}}}
        out.append({"toolSpecification": spec})
    return out


def _resolve_upstream_model(model: str, id_map: dict[str, str]) -> str:
    """客户端给的模型名 → 上游真名。

    认三种写法：对外 id（``claude-opus-5-5``）、上游原名（``claude-opus-5.5``）、
    以及带 ``kiro/`` 前缀的形式。都不命中就原样透传——上游会报错，比我们猜
    一个名字然后「模型不存在」更好查。
    """
    want = (model or "").strip()
    if "/" in want:
        prefix, _, rest = want.partition("/")
        if prefix == "kiro" and rest:
            want = rest
    return id_map.get(want, want)


def _chat_to_kiro(body: dict[str, Any],
                  id_map: dict[str, str] | None = None) -> dict[str, Any]:
    """chat 请求体 → Kiro ``generateAssistantResponse`` 请求体。

    ⚠ **不要带 ``editorState``**：实测带它回 ``400 REQUEST_BODY_INVALID``，
    去掉就 200。``profileArn`` 有就带、没有也能通（两种都验过）。
    """
    content, model_id, history = _messages_to_conversation(body, id_map)
    model_id = _resolve_upstream_model(model_id, id_map or {})
    user_message: dict[str, Any] = {
        "content": content,
        "modelId": model_id,
        "origin": "AI_EDITOR",
    }
    payload: dict[str, Any] = {
        "conversationState": {
            "chatTriggerType": "MANUAL",
            "conversationId": str(uuid.uuid4()),
            # 历史一定要带上（见 _messages_to_conversation 的 ⚠ 说明）
            **({"history": history} if history else {}),
            "currentMessage": {"userInputMessage": user_message},
        },
    }
    # 工具定义：必须挂在**每一条** userInputMessage 的 userInputMessageContext
    # 上（含 history 里的），不是 conversationState 顶层的 toolConfig——后者会
    # 回 TOOL_CONFIG_MISSING（实测）。所以这里把 spec 交给调用方去铺到每条上。
    tool_specs = _tools_to_kiro(body.get("tools"))
    if tool_specs:
        payload["conversationState"]["currentMessage"]["userInputMessage"][
            "userInputMessageContext"] = {
            **(payload["conversationState"]["currentMessage"]["userInputMessage"]
               .get("userInputMessageContext") or {}),
            "tools": tool_specs,
        }
    max_tokens = body.get("max_tokens") or body.get("max_completion_tokens")
    if isinstance(max_tokens, int) and max_tokens > 0:
        # ⚠ 必须 **merge** 进已有的 userInputMessageContext，不能整体赋值——
        # 上面刚把 tools 放进去了，直接 `= {"maxTokens": ...}` 会把工具定义
        # 抹掉（踩过一次：模型因此走了自己的 web search 而不是调用指定工具）。
        ctx = payload["conversationState"]["currentMessage"]["userInputMessage"].setdefault(
            "userInputMessageContext", {})
        ctx["maxTokens"] = max_tokens
    return payload
