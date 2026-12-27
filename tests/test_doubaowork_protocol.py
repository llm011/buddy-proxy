"""豆包工作纯 HTTP 渠道：协议层（请求体 / SSE 解析 / 工具调用）单测。"""

from __future__ import annotations

import json

from buddy_proxy.doubaowork import protocol


def _req(**kw):
    base = dict(text="只回复一个字：好", model_item_key="person-deepseek-v4-1-flash-261017")
    base.update(kw)
    return protocol.CompletionRequest(**base)


def test_model_item_key_consistent_in_three_places():
    payload = protocol.build_payload(_req(model_item_key="5", item_id="5"))
    opt = payload["option"]
    key = "5"
    assert opt["model_config"]["model_item_key"] == key
    assert opt["aggregate_params"]["model_item_key"] == key
    assert opt["conversation_init_ext"]["model_item_key"] == key
    # 老请求体里 conversation_init_ext 是对象（不是 JSON 字符串），要保持一致
    assert isinstance(opt["conversation_init_ext"], dict)


def test_agent_mode_is_chat_not_work():
    """agent_mode 固定 2（Chat）：Work 模式会走云沙箱原生工具，不吃文本约定。"""
    payload = protocol.build_payload(_req())
    assert payload["option"]["agent_mode"] == 2
    assert payload["ext"]["agent_mode"] == protocol.AGENT_MODE_CHAT


def test_payload_has_message_block_and_bot_id():
    payload = protocol.build_payload(_req(text="hello"))
    msg = payload["messages"][0]
    assert msg["content_block"][0]["block_type"] == 10000
    assert msg["content_block"][0]["content"]["text_block"]["text"] == "hello"
    assert payload["client_meta"]["bot_id"] == protocol.DEFAULT_BOT_ID
    # 无会话模式：不创建上游会话
    assert payload["option"]["need_create_conversation"] is False
    assert payload["option"]["message_storage_type"] == protocol.MESSAGE_STORAGE_TYPE_EPHEMERAL
    assert payload["client_meta"]["conversation_id"] == ""


def test_never_sends_conversation_id_upstream():
    """任何情况下都不向上游传非空 conversation_id（纯模型接口，不落会话）。"""
    payload = protocol.build_payload(_req(conversation_id="38462334779429122"))
    assert payload["client_meta"]["conversation_id"] == ""
    assert payload["option"]["need_create_conversation"] is False
    assert payload["option"]["message_storage_type"] == 1
    # local_conversation_id 必传（为空会报 710020202）
    assert payload["client_meta"]["local_conversation_id"].startswith("cli-")


def test_build_user_prompt_flattens_history_on_first_turn():
    messages = [
        {"role": "system", "content": "你是助手"},
        {"role": "user", "content": "第一句"},
        {"role": "assistant", "content": "第一句回复"},
        {"role": "user", "content": "第二句"},
    ]
    p = protocol.build_user_prompt(messages)
    assert "第一句" in p and "第一句回复" in p and p.endswith("第二句")
    assert "[system]" in p


def test_build_user_prompt_is_stateless_even_with_has_conversation():
    """has_conversation 已废弃：每轮都是首轮，历史会被压平带上。"""
    messages = [
        {"role": "user", "content": "旧问题"},
        {"role": "assistant", "content": "旧回复"},
        {"role": "user", "content": "新问题"},
    ]
    p = protocol.build_user_prompt(messages, has_conversation=True)
    assert "旧问题" in p and "旧回复" in p and "新问题" in p


def test_build_user_prompt_injects_tools_schema_and_choice():
    tools = [{
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "查天气",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
        },
    }]
    p = protocol.build_user_prompt(
        [{"role": "user", "content": "北京天气"}],
        tools=tools,
        tool_choice={"type": "function", "function": {"name": "get_weather"}},
    )
    assert "get_weather" in p
    assert "必须调用工具：get_weather" in p
    assert "<tool_call>" in p


def test_extract_text_handles_str_and_parts():
    assert protocol.extract_text("abc") == "abc"
    assert protocol.extract_text([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]) == "ab"
    assert protocol.extract_text(None) == ""


# ---------------------------------------------------------------------------
# SSE 解析
# ---------------------------------------------------------------------------


def _sse(event: str, data: dict, eid: int = 1) -> str:
    return f"id: {eid}\nevent: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def test_sse_text_from_chunk_delta_wins_over_stream_chunk():
    parser = protocol.SseParser()
    parser.feed(_sse("CHUNK_DELTA", {"text": "你"}))
    parser.feed(_sse("CHUNK_DELTA", {"text": "好"}))
    # 已有 CHUNK_DELTA 后 STREAM_CHUNK 的 10000 不再重复计入
    parser.feed(_sse("STREAM_CHUNK", {
        "patch_op": [{"patch_value": {"content_block": [
            {"block_type": 10000, "block_id": "b1", "content": {"text_block": {"text": "你好"}}}
        ]}}]
    }))
    assert parser.content == "你好"
    assert parser.saw_chunk_delta is True


def test_sse_text_falls_back_to_stream_chunk_text_block():
    parser = protocol.SseParser()
    parser.feed(_sse("STREAM_CHUNK", {
        "patch_op": [{"patch_value": {"content_block": [
            {"block_type": 10000, "block_id": "b1", "content": {"text_block": {"text": "答"}}}
        ]}}]
    }))
    assert parser.content == "答"


def test_sse_thinking_block_dedup_and_events_deltas():
    parser = protocol.SseParser()
    ev1 = parser.feed(_sse("STREAM_CHUNK", {
        "patch_op": [{"patch_value": {"content_block": [
            {"block_type": 10040, "block_id": "t1",
             "content": {"thinking_block": {"streaming_title": "思考中"}}}
        ]}}]
    }))
    ev2 = parser.feed(_sse("STREAM_CHUNK", {
        "patch_op": [{"patch_value": {"content_block": [
            {"block_type": 10040, "block_id": "t1",
             "content": {"thinking_block": {"finish_title": "思考中"}}}
        ]}}]
    }))
    assert parser.reasoning_content == "思考中"
    assert ev1 and ev1[0].deltas == [("reasoning", "思考中")]
    # 同一个 block_id 第二次不再产生 reasoning 增量（事件本身照常产出）
    assert [d for e in ev2 for d in e.deltas] == []


def test_sse_ack_sets_conversation_id():
    parser = protocol.SseParser()
    parser.feed(_sse("SSE_ACK", {"ack_client_meta": {
        "conversation_id": "38462334779429122", "section_id": "38462334779429378"
    }}))
    assert parser.conversation_id == "38462334779429122"


def test_sse_reply_end_marks_finished_on_end_type_3_and_2():
    parser = protocol.SseParser()
    parser.feed(_sse("SSE_REPLY_END", {"end_type": 1, "msg_finish_attr": {"brief": "好"}}))
    assert parser.finished is False
    assert parser.end_type == 1
    parser.feed(_sse("SSE_REPLY_END", {"end_type": 2, "answer_finish_attr": {}}))
    assert parser.finished is True
    parser.feed(_sse("SSE_REPLY_END", {"end_type": 3}))
    assert parser.end_type == 3


def test_sse_brief_fallback_when_no_deltas():
    parser = protocol.SseParser()
    parser.feed(_sse("CHUNK_DELTA", {"text": ""}))
    parser.feed(_sse("SSE_REPLY_END", {"end_type": 1, "msg_finish_attr": {"brief": "好"}}))
    assert parser.content == "好"


def test_sse_stream_error_classified():
    parser = protocol.SseParser()
    parser.feed(_sse("STREAM_ERROR", {"error_code": 710012001, "error_msg": "登录已过期"}))
    assert parser.error_code == "710012001"
    assert "登录已过期" in parser.error


def test_sse_gateway_error_classified():
    parser = protocol.SseParser()
    parser.feed(_sse("gateway-error", {"code": 500, "message": "bad gateway"}))
    assert parser.error_code == "500"
    assert "bad gateway" in parser.error


def test_sse_chunk_delta_deltas_attached_to_event():
    parser = protocol.SseParser()
    evs = parser.feed(_sse("CHUNK_DELTA", {"text": "好"}))
    assert evs[0].deltas == [("text", "好")]


def test_sse_heartbeat_ignored():
    parser = protocol.SseParser()
    parser.feed(_sse("SSE_HEARTBEAT", {}))
    assert parser.content == ""
    assert parser.error == ""


def test_sse_feed_splits_partial_lines():
    parser = protocol.SseParser()
    text = _sse("CHUNK_DELTA", {"text": "好"})
    for ch in (text[:7], text[7:20], text[20:]):
        parser.feed(ch)
    assert parser.content == "好"


# ---------------------------------------------------------------------------
# 工具调用
# ---------------------------------------------------------------------------


def test_extract_tool_calls_tag():
    text = "我来查一下。<tool_call>{\"name\": \"get_weather\", \"arguments\": {\"city\": \"北京\"}}</tool_call>"
    visible, calls = protocol.extract_tool_calls(text)
    assert visible == "我来查一下。"
    assert len(calls) == 1
    assert calls[0].name == "get_weather"
    assert json.loads(calls[0].arguments) == {"city": "北京"}


def test_extract_tool_calls_multiple_tags():
    text = (
        "<tool_call>{\"name\":\"a\",\"arguments\":{}}</tool_call>"
        "<tool_call>{\"name\":\"b\",\"arguments\":{\"x\":1}}</tool_call>"
    )
    visible, calls = protocol.extract_tool_calls(text)
    assert visible == ""
    assert [c.name for c in calls] == ["a", "b"]


def test_extract_tool_calls_fenced_json_fallback():
    text = "```json\n{\"name\": \"get_weather\", \"arguments\": {\"city\": \"上海\"}}\n```"
    _, calls = protocol.extract_tool_calls(text)
    assert len(calls) == 1 and calls[0].name == "get_weather"


def test_extract_tool_calls_no_call_returns_text():
    visible, calls = protocol.extract_tool_calls("普通回答")
    assert visible == "普通回答" and calls == []


def test_extract_tool_calls_invalid_json_keeps_text():
    text = "<tool_call>{not json}</tool_call>"
    visible, calls = protocol.extract_tool_calls(text)
    assert calls == []
    assert visible == text


def test_tool_call_argument_coercion():
    text = "<tool_call>{\"name\":\"f\",\"arguments\":\"{\\\"a\\\":1}\"}</tool_call>"
    _, calls = protocol.extract_tool_calls(text)
    assert calls[0].arguments == '{"a":1}'


def test_streaming_visible_text_hides_tool_call_prefix():
    assert protocol.streaming_toolcall_visible_text("正常回答") == "正常回答"
    assert protocol.streaming_toolcall_visible_text("前面<tool_call>{\"name\"") == "前面"


def test_build_query_params_contains_cli_fingerprint():
    q = protocol.build_query_params("123456")
    assert q["aid"] == protocol.CLI_AID
    assert q["device_platform"] == "web"
    assert q["doubao_device_platform"] == "desktop"
    assert q["pc_version"] == protocol.CLI_PC_VERSION
    assert q["fp"] == "verify_123456"
    assert q["tz_name"] == "Asia/Shanghai"
    bq = protocol.build_brief_list_query("123456")
    assert "tz_name" not in bq
    assert bq["fp"] == "verify_123456"


def test_compact_tools_fit_huge_claude_code_schema():
    """模拟 Claude Code 大体量工具定义（>32 万字符）→ 紧凑化后仍保留参数结构。"""
    props = {
        f"param_{j}": {"type": "string", "description": f"参数{j}详细说明 " * 80}
        for j in range(8)
    }
    tools = [{
        "type": "function",
        "function": {
            "name": f"Tool{i}",
            "description": "很长的工具描述文字 " * 80,
            "parameters": {"type": "object", "properties": props, "required": ["param_0"]},
        },
    } for i in range(55)]
    raw_chars = len(json.dumps(tools, ensure_ascii=False))
    prompt = protocol.build_user_prompt(
        [{"role": "user", "content": "只回复ok"}], tools=tools, has_conversation=False)
    assert raw_chars > 300_000
    assert len(prompt) < raw_chars * 0.4 and len(prompt) < protocol.MAX_INPUT_CHARS
    assert "Tool54" in prompt and "param_0" in prompt and "required" in prompt



def test_compact_tools_min_budget_keeps_required_and_enum():
    """最小 60 字符描述档位下：必填参数、嵌套参数与 enum 枚举定义一个都不少。"""
    tools = [{
        "type": "function",
        "function": {
            "name": "set_mode",
            "description": "设置运行模式。可选 mode: normal 日常 / turbo 加速 / eco 节能。" * 10,
            "parameters": {
                "type": "object",
                "required": ["mode", "value"],
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["normal", "turbo", "eco"],
                        "description": "normal=日常默认; turbo=高并发加速; eco=省电模式。" * 5,
                    },
                    "value": {"type": "integer"},
                    "nested": {
                        "type": "object",
                        "properties": {"deep": {"type": "string"}},
                        "required": ["deep"],
                    },
                },
            },
        },
    }]
    text = protocol._format_tools_for_prompt(tools, None, desc_max=60)
    assert "set_mode" in text and '"mode"' in text and '"value"' in text and '"deep"' in text
    assert "eco" in text and "turbo" in text and "高并发加速" in text
