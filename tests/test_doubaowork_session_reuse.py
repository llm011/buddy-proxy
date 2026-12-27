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


def test_last_turn_start_picks_only_latest_user_turn():
    msgs = [
        {"role": "user", "content": "旧问题"},
        {"role": "assistant", "content": "旧回复"},
        {"role": "user", "content": "新问题"},
    ]
    p = protocol.build_user_prompt(msgs, has_conversation=True)
    assert "新问题" in p and "旧问题" not in p and "旧回复" not in p


def test_first_turn_history_is_bounded(monkeypatch):
    long_hist = "x" * 600_000
    msgs = [
        {"role": "user", "content": long_hist},
        {"role": "assistant", "content": long_hist},
        {"role": "user", "content": "最新提问"},
    ]
    p = protocol.build_user_prompt(msgs, has_conversation=False)
    # 首轮历史有总预算封顶（PROMPT_TOTAL_CHARS 18 万，上游硬上限约 26 万），
    # 不会把 60 万字符塞爆上游；同时比旧的 2.4 万兜底宽得多，能装下真实历史。
    assert len(p) <= protocol.PROMPT_TOTAL_CHARS + 200
    assert len(p) < 200_000


def test_provider_reuses_conversation_for_second_turn(monkeypatch, tmp_path):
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
            cid = "conv-fixed-1"
            self.conversation_id = cid
            text = "ok"
            yield SimpleNamespace(name="CHUNK_DELTA", deltas=[("text", text)])

        def chat_collect(self, **kw):
            calls.append(kw)
            return {"text": "ok", "reasoning": "", "conversation_id": "conv-fixed-1"}

    import buddy_proxy.doubaowork.provider as pm
    monkeypatch.setattr(pm, "make_client", lambda acc, **kw: _FakeClient())

    p = DoubaoWorkProvider()
    body1 = {"model": "auto", "messages": [{"role": "user", "content": "第一轮提问"}], "stream": False}
    asyncio.run(p.forward(body1, "openai"))
    assert calls[0].get("conversation_id", "") == ""

    body2 = {"model": "auto", "messages": [
        {"role": "user", "content": "第一轮提问"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "第二轮提问"},
    ], "stream": False}
    asyncio.run(p.forward(body2, "openai"))
    assert calls[1]["conversation_id"] == "conv-fixed-1"  # 复用了上游会话
    assert "第一轮提问" not in calls[1]["text"] and "第二轮提问" in calls[1]["text"]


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


# ---------------------------------------------------------------------------
# 多轮上下文丢失修复（2026-12-28）
# ---------------------------------------------------------------------------


def _assistant_call(name: str, args: dict, cid: str) -> dict:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": cid,
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
        }],
    }


def test_first_turn_prompt_keeps_assistant_tool_calls_history():
    """带 tool_calls 的 assistant 历史不能被滤空（content 为 None 也要渲染动作）。"""
    msgs = [
        {"role": "user", "content": "第一问"},
        _assistant_call("Bash", {"command": "ls -la /tmp"}, "call_1"),
        {"role": "tool", "tool_call_id": "call_1", "content": "total 0"},
        {"role": "assistant", "content": "目录是空的"},
        {"role": "user", "content": "现在呢"},
    ]
    p = protocol.build_user_prompt(msgs, has_conversation=False)
    assert "调用工具 Bash" in p and "ls -la /tmp" in p
    assert "[tool:Bash]" in p and "total 0" in p
    assert "第一问" in p


def test_first_turn_prompt_keeps_anthropic_tool_blocks():
    """直接传 Anthropic 原生 tool_use/tool_result 块时不能丢。"""
    msgs = [
        {"role": "user", "content": [
            {"type": "text", "text": "帮我看看文件"},
            {"type": "tool_result", "tool_use_id": "tu_1", "content": "hello file"},
        ]},
        {"role": "assistant", "content": [
            {"type": "text", "text": "我先查一下"},
            {"type": "tool_use", "id": "tu_2", "name": "Read", "input": {"path": "/etc/hosts"}},
        ]},
        {"role": "user", "content": "继续"},
    ]
    p = protocol.build_user_prompt(msgs, has_conversation=False)
    assert "tool_result" in p and "hello file" in p
    assert "Read" in p and "/etc/hosts" in p


def test_first_turn_big_system_and_long_input_keeps_history_budget():
    """3 万字 system + 5 万字当前输入时，历史仍有 10 万字符级额度，总长不超安全上限。"""
    system_text = "S" * 30_000
    current_input = "U" * 50_000
    history = []
    for i in range(60):
        history.append({"role": "user", "content": f"第{i}轮提问 " + "q" * 1_500})
        history.append({"role": "assistant", "content": f"第{i}轮回复 " + "a" * 1_500})
    msgs = [
        {"role": "system", "content": system_text},
        *history,
        {"role": "user", "content": current_input},
    ]
    p = protocol.build_user_prompt(msgs, has_conversation=False)
    assert len(p) <= protocol.PROMPT_TOTAL_CHARS + 500
    assert len(p) < 260_000  # 上游硬上限约 26 万
    # 历史实际发货量：至少 10 万字符（旧实现会掉到 2000 兜底）
    hist_marker = "（以下为会话历史，仅供上下文参考）"
    assert hist_marker in p
    hist_part = p.split(hist_marker, 1)[1].split("\n\n用户：", 1)[0]
    assert len(hist_part) >= 100_000


def test_tail_tool_messages_all_kept_when_user_follows_in_delta_mode():
    """tail 里 tool 消息 + 后续 user 同时存在时，所有 tool 都不丢，且工具名正确关联。"""
    msgs = [
        {"role": "user", "content": "旧问题"},
        _assistant_call("Bash", {"command": "cat a.txt"}, "call_a"),
        _assistant_call("Read", {"path": "b.txt"}, "call_b"),
        {"role": "tool", "tool_call_id": "call_a", "content": "AAA"},
        {"role": "tool", "tool_call_id": "call_b", "content": "BBB"},
        {"role": "user", "content": "请根据上面输出继续"},
    ]
    p = protocol.build_user_prompt(msgs, has_conversation=True)
    assert "AAA" in p and "BBB" in p
    assert "name=Bash" in p and "name=Read" in p
    assert "旧问题" not in p
    # 两条 tool 都在，且 user 追问也在
    assert "请根据上面输出继续" in p


def test_tail_pure_users_still_deduped_in_delta_mode():
    msgs = [
        {"role": "user", "content": "旧问题"},
        {"role": "assistant", "content": "旧回复"},
        {"role": "user", "content": "新问题"},
    ]
    p = protocol.build_user_prompt(msgs, has_conversation=True)
    assert "新问题" in p and "旧问题" not in p


def test_session_fingerprint_never_uses_raw_metadata_user_id():
    """metadata.user_id 是用户级稳定值：不能当会话 key（不同会话会串话）。"""
    from buddy_proxy.doubaowork.provider import _session_fingerprint

    msgs_a = [{"role": "user", "content": "任务 A"}]
    msgs_b = [{"role": "user", "content": "任务 B"}]
    body = {"metadata": {"user_id": "user_abc_account_11111111-2222"}}
    fa = _session_fingerprint(msgs_a, body, model="doubaowork")
    fb = _session_fingerprint(msgs_b, body, model="doubaowork")
    assert fa and fb and fa != fb  # 同 user_id 不同首条 user → 不同会话


def test_session_fingerprint_extracts_session_segment_from_claude_user_id():
    from buddy_proxy.doubaowork.provider import _session_fingerprint

    uid = "user_abc123_account_1111-2222_session_9999-aaaa"
    body = {"metadata": {"user_id": uid}}
    f = _session_fingerprint([{"role": "user", "content": "hi"}], body, model="doubaowork")
    assert "9999-aaaa" in f and "user_abc123" not in f


def test_session_fingerprint_binds_model_dimension():
    from buddy_proxy.doubaowork.provider import _session_fingerprint

    msgs = [{"role": "user", "content": "hi"}]
    body = {"metadata": {"user_id": "user_x_account_y_session_s1"}}
    f1 = _session_fingerprint(msgs, body, model="doubaowork")
    f2 = _session_fingerprint(msgs, body, model="deepseek-v4-flash")
    assert f1 != f2


def test_session_fingerprint_normalizes_system_reminder():
    """首条 user 带 <system-reminder> 动态块时，指纹不因其变化而改变。"""
    from buddy_proxy.doubaowork.provider import _session_fingerprint

    body = {}
    a = [{"role": "user", "content": "<system-reminder>env: 1</system-reminder> 真正的任务"}]
    b = [{"role": "user", "content": "<system-reminder>env: 2</system-reminder> 真正的任务"}]
    assert _session_fingerprint(a, body, model="m") == _session_fingerprint(b, body, model="m")


def test_session_reuse_decision_distinguishes_retry_and_compact():
    from buddy_proxy.doubaowork.provider import _session_reuse_decision, _last_message_hash

    msgs = [{"role": "user", "content": "a"}, {"role": "user", "content": "b"}]
    tail = _last_message_hash(msgs)
    st = {"count": 2, "tail": tail}
    # 同一条请求重试 → retry（复用会话，不新建）
    assert _session_reuse_decision(st, msgs, 2) == "retry"
    # 正常推进 → reuse
    assert _session_reuse_decision(st, msgs + [{"role": "assistant", "content": "x"}], 3) == "reuse"
    # compact 后消息数变少 → new
    assert _session_reuse_decision(st, [{"role": "user", "content": "压缩摘要"}], 1) == "new"
    # 同消息数但末条变了（分叉）→ new
    assert _session_reuse_decision(
        st, [{"role": "user", "content": "a"}, {"role": "user", "content": "另一个"}], 2) == "new"


def test_session_fingerprint_same_user_id_different_first_user_not_shared():
    """线上 session_hash 连续相同的根因：metadata.user_id 是用户级稳定值，不能当会话 key。"""
    from buddy_proxy.doubaowork.provider import _session_fingerprint

    body = {"metadata": {"user_id": "user_h_account_a"}}  # 无 session 段
    a = [{"role": "user", "content": "重构 A 模块"}]
    b = [{"role": "user", "content": "排查 B 线上问题"}]
    assert _session_fingerprint(a, body, "doubaowork") != _session_fingerprint(b, body, "doubaowork")


def test_session_reuse_decision_caps_retry_reuse():
    from buddy_proxy.doubaowork.provider import _session_reuse_decision, _last_message_hash

    msgs = [{"role": "user", "content": "a"}]
    st = {"count": 1, "tail": _last_message_hash(msgs), "retries": 2}
    assert _session_reuse_decision(st, msgs, 1) == "new"  # 连续重试超限 → 新建（首轮压平）


def test_first_user_fingerprint_strips_nested_multiline_reminder():
    from buddy_proxy.doubaowork.provider import _first_user_fingerprint

    a = [{"role": "user", "content": (
        "<system-reminder>\n外层\n<system-reminder>内层</system-reminder>\n</system-reminder>"
        "\n\n真正的任务 ABC"
    )}]
    b = [{"role": "user", "content": "真正的任务 ABC"}]
    assert _first_user_fingerprint(a) == _first_user_fingerprint(b)
