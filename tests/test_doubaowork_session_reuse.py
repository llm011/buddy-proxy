"""豆包工作多轮会话复用 + STREAM_MSG_NOTIFY 首段解析回归测试。"""

import asyncio
import json
from types import SimpleNamespace
from unittest import mock

import pytest
from fastapi import HTTPException

from buddy_proxy.doubaowork import protocol
from buddy_proxy.doubaowork.provider import DoubaoWorkProvider
from buddy_proxy.doubaowork import credentials


def _sse(lines):
    return "\n".join(lines) + "\n\n"


def test_sse_parser_reads_stream_msg_notify_first_segment():
    import json as _json
    parser = protocol.SseParser()

    def frame(event, data):
        return f"event: {event}\ndata: {_json.dumps(data)}\n\n"

    frames = (
        frame("STREAM_MSG_NOTIFY", {"content": {"content_block": [{"block_type": 10000, "content": {"text_block": {"text": "<tool"}}}]}})
        + frame("STREAM_CHUNK", {"patch_op": [{"patch_object": 1, "patch_type": 1, "patch_value": {"content_block": [{"block_type": 10000, "content": {"text_block": {"text": "_call"}}}]}}]})
        + frame("CHUNK_DELTA", {"text": ">"})
        + frame("CHUNK_DELTA", {"text": '{"name":"Bash"}'})
        + frame("CHUNK_DELTA", {"text": "</tool_call>"})
        + frame("SSE_REPLY_END", {"end_type": 3})
    )
    for chunk in parser.feed(frames):
        pass
    assert parser.content == '<tool_call>{"name":"Bash"}</tool_call>'
    vis, calls = protocol.extract_tool_calls(parser.content)
    assert len(calls) == 1 and calls[0].name == "Bash"


def test_extract_tool_calls_accepts_bare_brief_json():
    vis, calls = protocol.extract_tool_calls('{"name":"Bash","arguments":{"command":"pwd"}}')
    assert len(calls) == 1 and calls[0].name == "Bash"
    assert json.loads(calls[0].arguments)["command"] == "pwd"
    assert vis == ""


def test_history_budget_caps_huge_history_under_total_prompt_budget():
    """无会话：每轮压平全部历史，但总 prompt 必须被总预算封顶（≤18 万）。"""
    long_hist = "x" * 600_000
    msgs = [
        {"role": "user", "content": long_hist},
        {"role": "assistant", "content": long_hist},
        {"role": "user", "content": "最新提问"},
    ]
    p = protocol.build_user_prompt(msgs)
    assert len(p) <= protocol.PROMPT_TOTAL_CHARS + 1000
    assert p.endswith("最新提问")


def test_provider_sends_full_prompt_every_turn_without_conversation(monkeypatch, tmp_path):
    """无会话模式：多轮每次都是完整 prompt、不带 conversation_id、不存任何 conv 缓存。"""
    monkeypatch.setattr(credentials, "list_accounts", lambda: [
        SimpleNamespace(uid="u1", disabled=False, expired=False, cooldown_until=0)
    ])
    monkeypatch.setattr(credentials, "load_account", lambda uid: SimpleNamespace(uid=uid, disabled=False, expired=False, cooldown_until=0))
    monkeypatch.setattr(credentials, "mark_ok", lambda uid: None)

    calls = []

    class _FakeClient:
        conversation_id = ""
        _parser = SimpleNamespace()

        def __init__(self, *a, **kw):
            pass

        def build_request(self, **kw):
            calls.append(kw)
            return kw

        def open_completion(self, payload):
            return payload

        def iter_events(self, resp):
            self.conversation_id = "0"
            yield SimpleNamespace(name="CHUNK_DELTA", deltas=[("text", "ok")])

        def chat_collect(self, **kw):
            calls.append(kw)
            return {"text": "ok", "reasoning": "", "conversation_id": "0"}

    import buddy_proxy.doubaowork.provider as pm
    monkeypatch.setattr(pm, "make_client", lambda acc, **kw: _FakeClient())

    p = DoubaoWorkProvider()
    body1 = {"model": "auto", "messages": [{"role": "user", "content": "第一轮提问"}], "stream": False}
    r1 = asyncio.run(p.forward(body1, "openai"))
    assert "conversation_id" not in calls[0]
    assert not hasattr(p, "_session_convs") and not hasattr(p, "_conversation_owner")

    body2 = {"model": "auto", "messages": [
        {"role": "user", "content": "第一轮提问"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "第二轮提问"},
    ], "stream": False}
    asyncio.run(p.forward(body2, "openai"))
    assert "conversation_id" not in calls[1]
    # 完整历史每次都压平进同一份 prompt（此前会话复用的增量模式已彻底废弃）
    assert "第一轮提问" in calls[1]["text"] and "第二轮提问" in calls[1]["text"]
    # 响应不回传上游 conversation_id
    assert "conversation_id" not in json.loads(r1.body)


def test_stream_leading_whitespace_json_tool_call_not_leaked_as_text(monkeypatch):
    """带前导空格/换行的纯 JSON 工具调用：流式输出只有 tool_calls，不泄成 text。"""
    import json as _json
    from fastapi.responses import StreamingResponse

    monkeypatch.setattr(credentials, "list_accounts", lambda: [
        SimpleNamespace(uid="u1", disabled=False, expired=False, cooldown_until=0)
    ])
    monkeypatch.setattr(credentials, "load_account", lambda uid: SimpleNamespace(uid=uid, disabled=False, expired=False, cooldown_until=0))
    monkeypatch.setattr(credentials, "mark_ok", lambda uid: None)

    # 模拟流式上游逐 delta 吐：先空格换行再 {"name":...}
    full_json = _json.dumps({"name": "Bash", "arguments": {"command": "ls"}})
    parts = ["\n  "] + [full_json[i:i + 3] for i in range(0, len(full_json), 3)]

    class _FakeClient:
        def __init__(self, *a, **kw):
            self.conversation_id = "conv-x"
            self._parser = None

        def build_request(self, **kw):
            return kw

        def open_completion(self, payload):
            return payload

        def iter_events(self, resp):
            for p in parts:
                yield SimpleNamespace(name="CHUNK_DELTA", deltas=[("text", p)])

    import buddy_proxy.doubaowork.provider as pm
    monkeypatch.setattr(pm, "make_client", lambda acc, **kw: _FakeClient())

    p = DoubaoWorkProvider()
    body = {"model": "auto", "stream": True, "messages": [{"role": "user", "content": "查目录"}],
            "tools": [{"type": "function", "function": {"name": "Bash", "parameters": {"type": "object"}}}]}

    async def run():
        resp = await p.forward(body, "openai")
        raw = b""
        async for c in resp.body_iterator:
            raw += c if isinstance(c, bytes) else c.encode()
        return raw.decode()

    out = asyncio.run(run())
    assert '"tool_calls"' in out
    assert '"finish_reason": "tool_calls"' in out
    # 不允许把 JSON 工具调用片段当正文吐出去
    assert '"content": "name"' not in out and '"content": "{"' not in out
