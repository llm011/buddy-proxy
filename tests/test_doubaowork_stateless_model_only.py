"""豆包工作「纯模型接口、永不创建上游会话」模式回归测试。

覆盖：
- payload 无会话字段（message_storage_type=1 / need_create_conversation=False /
  client_meta.conversation_id==""）；
- 多轮每次发完整 prompt、不带 conversation_id、provider 不存任何跨请求 conv 缓存；
- 18 万字符总预算（system 独立额度 / 当前输入优先 / 历史从新到旧装，含 tool_calls）；
- 流式短 ``<`` 分片/JSON 前缀证伪即 flush（不吞正文）；
- 纯 JSON 兜底只认 ``arguments`` + 工具名白名单（``{"name":"config","value":1}`` 不吞）；
- Anthropic 流式 usage 非 0（``SSEUsageExtractor`` 能抽出来）。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from buddy_proxy.doubaowork import credentials, protocol
from buddy_proxy.doubaowork.provider import DoubaoWorkProvider


# ---------------------------------------------------------------------------
# 1. payload：无会话模式字段
# ---------------------------------------------------------------------------


def test_payload_is_ephemeral_model_only():
    payload = protocol.build_payload(protocol.CompletionRequest(
        text="hi", model_item_key="5", item_id="5",
    ))
    opt = payload["option"]
    assert opt["message_storage_type"] == 1
    assert opt["need_create_conversation"] is False
    assert payload["client_meta"]["conversation_id"] == ""
    assert payload["client_meta"]["local_conversation_id"].startswith("cli-")
    # model_item_key 三处一致 + sub_conv_firstmet_type 仍是首轮格式
    assert opt["model_config"]["model_item_key"] == "5"
    assert opt["aggregate_params"]["model_item_key"] == "5"
    assert opt["conversation_init_ext"]["model_item_key"] == "5"
    assert payload["ext"]["sub_conv_firstmet_type"] == "1"


def test_payload_never_accepts_nonempty_conversation_id():
    payload = protocol.build_payload(protocol.CompletionRequest(
        text="hi", model_item_key="5", conversation_id="38462334779429122",
    ))
    assert payload["client_meta"]["conversation_id"] == ""
    assert payload["option"]["need_create_conversation"] is False
    assert payload["option"]["message_storage_type"] == 1


def test_sse_ack_conversation_id_zero_is_normalized_to_empty():
    parser = protocol.SseParser()
    parser.feed('event: SSE_ACK\ndata: {"ack_client_meta":{"conversation_id":"0"}}\n\n')
    assert parser.conversation_id == ""
    parser2 = protocol.SseParser()
    parser2.feed('event: SSE_ACK\ndata: {"ack_client_meta":{"conversation_id":"123"}}\n\n')
    assert parser2.conversation_id == "123"


# ---------------------------------------------------------------------------
# 2. 压平历史：完整 + 预算
# ---------------------------------------------------------------------------


def test_build_user_prompt_keeps_assistant_tool_calls_and_tool_names():
    msgs = [
        {"role": "user", "content": "查目录"},
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "call_1", "type": "function",
            "function": {"name": "Bash", "arguments": '{"command":"ls -la"}'},
        }]},
        # Anthropic 转换后的 tool 消息只有 tool_call_id、没有 name
        {"role": "tool", "tool_call_id": "call_1", "content": "a.txt\nb.txt"},
        {"role": "assistant", "content": "有两个文件"},
        {"role": "user", "content": "打开 a.txt"},
    ]
    p = protocol.build_user_prompt(msgs)
    assert "[assistant 调用工具 Bash]" in p
    assert '{"command":"ls -la"}' in p
    assert "[工具返回 name=Bash]" in p
    assert "a.txt" in p
    assert p.endswith("打开 a.txt")


def test_build_user_prompt_renders_anthropic_tool_use_and_tool_result_blocks():
    msgs = [
        {"role": "user", "content": "查一下"},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "tu_1", "name": "Read", "input": {"path": "/tmp/x"}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "tu_1", "content": "文件内容"},
            {"type": "text", "text": "继续"},
        ]},
    ]
    p = protocol.build_user_prompt(msgs)
    assert "[assistant 调用工具 Read]" in p and "/tmp/x" in p
    assert "tool_result" in p and "文件内容" in p
    assert p.endswith("继续")


def test_system_prompt_has_independent_quota_head_and_tail():
    system = "HEAD" + "S" * 40_000 + "TAIL"
    msgs = [{"role": "system", "content": system},
            {"role": "user", "content": "旧问题"},
            {"role": "assistant", "content": "旧回复"},
            {"role": "user", "content": "现在的问题"}]
    p = protocol.build_user_prompt(msgs)
    assert len(p) <= protocol.PROMPT_TOTAL_CHARS + 1000
    assert p.startswith("[system]: HEAD")
    assert "TAIL" in p
    # 历史没有被 4 万字 system 挤空
    assert "旧问题" in p and "旧回复" in p
    assert p.endswith("现在的问题")


def test_180k_budget_keeps_recent_history_and_early_tool_calls():
    """3 万字 system + 长历史 → 总 ≤ 18 万，保留大量最近历史与早期 assistant tool_calls。"""
    msgs = [{"role": "system", "content": "S" * 30_000}]
    for i in range(120):
        msgs.append({"role": "user", "content": f"user-{i} " + "u" * 600})
        msgs.append({"role": "assistant", "content": None, "tool_calls": [{
            "id": f"t{i}", "type": "function",
            "function": {"name": "Bash", "arguments": json.dumps({"command": f"echo {i}"})},
        }]})
        msgs.append({"role": "tool", "tool_call_id": f"t{i}", "content": f"tool-out-{i} " + "r" * 800})
    msgs.append({"role": "user", "content": "最新提问"})

    p = protocol.build_user_prompt(msgs)
    assert len(p) <= protocol.PROMPT_TOTAL_CHARS + 1000
    assert p.endswith("最新提问")
    # 最近的历史在
    assert "user-119 " in p and "tool-out-119" in p
    # 早期（仍装得下的）tool_calls 渲染也在——不是只剩最后一条
    tool_call_lines = p.count("[assistant 调用工具 Bash]")
    assert tool_call_lines > 20
    assert "tool-out-60" in p or "tool-out-80" in p
    # 单条历史不会被拦腰截断成半截 JSON（tool_calls 的 arguments 完整）
    assert '"command": "echo 119"' in p


def test_current_turn_is_kept_whole_even_when_history_huge():
    msgs = [{"role": "user", "content": "旧" * 500_000},
            {"role": "assistant", "content": "旧回复"},
            {"role": "user", "content": "当前问题" * 100}]
    p = protocol.build_user_prompt(msgs)
    assert len(p) <= protocol.PROMPT_TOTAL_CHARS + 1000
    assert "当前问题" * 100 in p


def test_huge_current_turn_is_head_tailed_not_dropped():
    big = "前" * 100_000 + "后" * 20_000
    msgs = [{"role": "assistant", "content": "a"}, {"role": "user", "content": big}]
    p = protocol.build_user_prompt(msgs)
    assert p.endswith("后")
    # 超长当前输入保留头尾（中间标省略），不被整段丢弃
    assert "前" * 1000 in p
    assert "中段省略" in p
    assert len(p) <= protocol.PROMPT_TOTAL_CHARS + 1000


# ---------------------------------------------------------------------------
# 3. 流式：短 < 分片不吞正文（P0-2）
# ---------------------------------------------------------------------------


def _seed(monkeypatch):
    acc = SimpleNamespace(uid="u1", device_id="d1", disabled=False, expired=False,
                          cooldown_until=0, cookie_header=lambda: "c=1")
    monkeypatch.setattr(credentials, "list_accounts", lambda: [acc])
    monkeypatch.setattr(credentials, "load_account", lambda uid: acc)
    monkeypatch.setattr(credentials, "mark_ok", lambda uid: None)


def _run_provider_stream(monkeypatch, deltas, protocol_name="openai", body_extra=None):
    _seed(monkeypatch)

    class _FakeClient:
        def __init__(self, *a, **kw):
            self.conversation_id = "0"
            self._parser = None

        def build_request(self, **kw):
            return kw

        def open_completion(self, payload):
            return payload

        def iter_events(self, resp):
            for d in deltas:
                yield SimpleNamespace(name="CHUNK_DELTA", deltas=[("text", d)])

    import buddy_proxy.doubaowork.provider as pm
    monkeypatch.setattr(pm, "make_client", lambda acc, **kw: _FakeClient())
    p = DoubaoWorkProvider()
    body = {"model": "auto", "stream": True,
            "messages": [{"role": "user", "content": "hi"}]}
    body.update(body_extra or {})

    async def run():
        resp = await p.forward(body, protocol_name)
        chunks = []
        async for c in resp.body_iterator:
            chunks.append(c if isinstance(c, str) else c.decode())
        return "".join(chunks)

    return asyncio.run(run())


def _openai_texts(sse_text: str) -> str:
    out = []
    for line in sse_text.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            continue
        try:
            j = json.loads(payload)
        except ValueError:
            continue
        for ch in j.get("choices") or []:
            d = (ch.get("delta") or {}).get("content")
            if d:
                out.append(d)
    return "".join(out)


def test_stream_short_lt_delta_does_not_swallow_rest(monkeypatch):
    """短 "<" 分片被后续证伪后必须原样放行，后面的正文一字不差。"""
    sse = _run_provider_stream(monkeypatch, ["正常文字 ", "<", "b 或 5", " 结束"])
    assert _openai_texts(sse) == "正常文字 <b 或 5 结束"
    # 带闭合 > 的分片也一样
    sse2 = _run_provider_stream(monkeypatch, ["正常文字 ", "<", "b 或 5>", " 结束"])
    assert _openai_texts(sse2) == "正常文字 <b 或 5> 结束"


def test_stream_lt_prefix_then_prose_is_flushed(monkeypatch):
    sse = _run_provider_stream(monkeypatch, ["a <", "b"])
    assert _openai_texts(sse) == "a <b"


def test_stream_json_non_tool_answer_is_plain_text(monkeypatch):
    sse = _run_provider_stream(monkeypatch, ['{"name":', '"config","value":1}'])
    assert _openai_texts(sse) == '{"name":"config","value":1}'
    assert '"tool_calls"' not in sse


def test_stream_tool_call_tag_still_parsed(monkeypatch):
    sse = _run_provider_stream(
        monkeypatch,
        ["<", "tool_call>", '{"name":"Bash","arguments":{"command":"pwd"}}', "</tool_call>"],
        body_extra={"tools": [{"type": "function", "function": {"name": "Bash", "parameters": {}}}]},
    )
    assert '"tool_calls"' in sse and '"Bash"' in sse
    assert "<tool_call>" not in sse
    assert _openai_texts(sse) == ""


def test_stream_bare_json_tool_call_still_parsed(monkeypatch):
    sse = _run_provider_stream(
        monkeypatch,
        ['{"name":"Bash","arguments":{"command":"pwd"}}'],
        body_extra={"tools": [{"type": "function", "function": {"name": "Bash", "parameters": {}}}]},
    )
    assert '"tool_calls"' in sse and '"Bash"' in sse
    assert _openai_texts(sse) == ""


# ---------------------------------------------------------------------------
# 4. extract_tool_calls：纯 JSON 兜底收紧（P0-3）
# ---------------------------------------------------------------------------


def test_extract_tool_calls_does_not_swallow_plain_json_answer():
    text = '{"name":"config","value":1}'
    vis, calls = protocol.extract_tool_calls(text)
    assert calls == [] and vis == text


def test_extract_tool_calls_still_parses_bare_tool_json():
    _, calls = protocol.extract_tool_calls('{"name":"Bash","arguments":{"command":"pwd"}}')
    assert len(calls) == 1 and calls[0].name == "Bash"


def test_extract_tool_calls_respects_allowed_tools_whitelist():
    _, calls = protocol.extract_tool_calls(
        '{"name":"Bash","arguments":{"command":"pwd"}}', allowed_tools={"Read", "Grep"},
    )
    assert calls == []
    _, calls2 = protocol.extract_tool_calls(
        '{"name":"Bash","arguments":{"command":"pwd"}}', allowed_tools={"Bash"},
    )
    assert len(calls2) == 1


def test_extract_tool_calls_requires_arguments_key_for_bare_json():
    assert protocol.extract_tool_calls('{"name":"Bash"}')[1] == []
    assert len(protocol.extract_tool_calls('{"name":"Bash","arguments":{}}')[1]) == 1
    # <tool_call> 标签是显式约定，不要求 arguments
    assert len(protocol.extract_tool_calls('<tool_call>{"name":"Bash"}</tool_call>')[1]) == 1


# ---------------------------------------------------------------------------
# 5. usage：本地估算非 0 + Anthropic 流式可被 SSEUsageExtractor 抽出
# ---------------------------------------------------------------------------


def test_nonstream_usage_is_estimated_nonzero(monkeypatch):
    _seed(monkeypatch)

    class _FakeClient:
        def __init__(self, *a, **kw):
            self.conversation_id = "0"

        def chat_collect(self, **kw):
            return {"text": "你好" * 50, "reasoning": "", "conversation_id": "0", "end_type": 3}

    import buddy_proxy.doubaowork.provider as pm
    monkeypatch.setattr(pm, "make_client", lambda acc, **kw: _FakeClient())
    p = DoubaoWorkProvider()
    body = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
    resp = asyncio.run(p.forward(body, "openai"))
    data = json.loads(resp.body)
    assert data["usage"]["prompt_tokens"] > 0
    assert data["usage"]["completion_tokens"] > 0
    assert data["usage"]["total_tokens"] == data["usage"]["prompt_tokens"] + data["usage"]["completion_tokens"]


def test_openai_stream_usage_is_nonzero_when_requested(monkeypatch):
    sse = _run_provider_stream(
        monkeypatch, ["你好", "世界"], body_extra={"stream_options": {"include_usage": True}},
    )
    usage = None
    for line in sse.splitlines():
        if line.startswith("data:") and '"usage"' in line:
            usage = json.loads(line[5:])["usage"]
    assert usage and usage["prompt_tokens"] > 0 and usage["completion_tokens"] > 0


def test_anthropic_stream_usage_extractable_by_sse_usage_extractor(monkeypatch):
    from buddy_proxy.core.metrics_protocol import SSEUsageExtractor

    sse = _run_provider_stream(
        monkeypatch, ["你好", "世界"],
        protocol_name="anthropic",
    )
    ex = SSEUsageExtractor()
    ex.feed(sse)
    assert ex.usage.get("prompt_tokens", 0) > 0
    assert ex.usage.get("completion_tokens", 0) > 0
    # 不把多余 OpenAI chunk 泄给外部 Anthropic 客户端
    assert "chat.completion.chunk" not in sse
    assert "event: message_start" in sse and "event: message_stop" in sse


def test_anthropic_stream_tool_use_and_usage(monkeypatch):
    from buddy_proxy.core.metrics_protocol import SSEUsageExtractor

    sse = _run_provider_stream(
        monkeypatch,
        ["<tool_call>", '{"name":"Bash","arguments":{"command":"pwd"}}', "</tool_call>"],
        protocol_name="anthropic",
        body_extra={"tools": [{"type": "function", "function": {"name": "Bash", "parameters": {}}}]},
    )
    assert '"type": "tool_use"' in sse or '"type":"tool_use"' in sse
    assert "Bash" in sse
    assert "event: content_block_stop" in sse
    ex = SSEUsageExtractor()
    ex.feed(sse)
    assert ex.usage.get("prompt_tokens", 0) > 0
    assert ex.usage.get("completion_tokens", 0) > 0
