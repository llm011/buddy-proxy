"""Trae CN v5/generate 原生通道（v5_chat.py）离线单测。

2026-12-27 实测：llm_utils_chat 系统性 403 U002 后，CN 原生通道改走
``POST /api/agent/v5/generate``（明文 JSON + SSE）。本文件锁死链路关键形状：

- CN 设备号派生（15 位 device / 64 hex machine，用原始 32-hex 会 4011）；
- v5 请求头（Trae/3.4.38、20261216 版本码、X-Harness: "true" 等）；
- 请求体（turn / input / run_context.agent，model_name 用展示名）；
- 工具 capabilities（mcp_tools）与 tool 名还原（mcp_codex_ 前缀）；
- SSE 事件翻译（reasoning_delta / output_text_delta / tool_call_delta /
  token_usage / request_completion / error → 内部 output/token_usage/done/error）；
- solo_agent_lite → solo_agent_remote 的自愈翻转；
- send_v5_chat 非流式拼回内部 SSE 文本。
"""
from __future__ import annotations

import json
import time

import pytest

from buddy_proxy.trae import v5_chat


# ---------------------------------------------------------------------------
# 设备号派生
# ---------------------------------------------------------------------------
def test_cn_chat_device_shape_and_stability():
    uid = "2767937599176883"
    dev, mid = v5_chat.cn_chat_device(uid, "53c00047363f72d6c882806e3ff17d53",
                                      "f37d7807ff6fa83287c319878c7d1a18")
    assert len(dev) == 15 and dev.isdigit()
    assert len(mid) == 64 and all(c in "0123456789abcdef" for c in mid)
    # 同账号同设备永远同一套（确定性）
    assert (dev, mid) == v5_chat.cn_chat_device(
        uid, "53c00047363f72d6c882806e3ff17d53", "f37d7807ff6fa83287c319878c7d1a18")
    # 实测 Ethan1 派生值（v5 能通的那套）
    assert dev == "450538375820069"


def test_cn_chat_device_passes_through_already_shaped_values():
    dev, mid = v5_chat.cn_chat_device(
        "u", "123456789012345", "A" * 64)
    assert dev == "123456789012345"
    assert mid == "a" * 64


def test_cn_chat_device_empty_inputs_still_valid():
    dev, mid = v5_chat.cn_chat_device("u")
    assert len(dev) == 15 and dev.isdigit()
    assert len(mid) == 64


# ---------------------------------------------------------------------------
# 请求头
# ---------------------------------------------------------------------------
def test_v5_headers_key_fields():
    work = {"access_token": "tok", "uid": "2767937599176883",
            "device_id": "53c00047363f72d6c882806e3ff17d53",
            "machine_id": "f37d7807ff6fa83287c319878c7d1a18"}
    h = v5_chat.v5_headers(work)
    assert h["User-Agent"] == "Trae/3.4.38"
    assert h["X-App-Version"] == "3.4.38"
    assert h["X-Ide-Version"] == "3.4.38"
    assert h["X-App-Version-Code"] == "20261216"
    assert h["X-Ide-Version-Code"] == "20261216"
    assert h["X-Ide-Version-Type"] == "stable"
    assert h["X-Harness"] == "true"
    assert h["Authorization"] == "Cloud-IDE-JWT tok"
    assert h["X-Cloudide-Token"] == "tok"
    assert h["X-Ide-Token"] == "tok"
    assert h["X-Uid"] == "2767937599176883"
    assert h["X-App-Id"] == v5_chat.V5_APP_ID
    assert len(h["X-Trae-Request-ID"]) == 36
    assert h["X-Device-Id"].isdigit() and len(h["X-Device-Id"]) == 15
    assert len(h["X-Machine-Id"]) == 64


# ---------------------------------------------------------------------------
# 请求体
# ---------------------------------------------------------------------------
def test_build_v5_body_fresh_shape():
    msgs = [{"role": "system", "content": "be nice"},
            {"role": "user", "content": [{"type": "text", "text": "1+1"}]}]
    body, f2o = v5_chat.build_v5_body(msgs, "kimi-k3.2-flash", None)
    assert f2o == {}
    assert body["history_id_list"] == []
    turn = body["turn"]
    assert len(turn["session_id"]) == 24
    assert turn["session_id"] == turn["conversation_id"]
    assert turn["user_message_id"] and turn["agent_run_id"]
    agent = body["run_context"]["agent"]
    assert agent["agent_type"] == "solo_agent_lite"
    assert agent["config_name"] == "kimi-k3.2-flash"
    assert agent["model_name"] == "Kimi-K3.2-Flash"
    text = body["input"]["user_message"]["messages"][0]["text_content"]
    assert text == "1+1"
    rules = body["run_context"]["base_render_context"]["raw_rules"]
    assert rules[0]["file_path"] == "SYSTEM_INSTRUCTIONS.md"
    assert rules[0]["content"] == "be nice"


def test_build_v5_body_multi_turn_inlines_transcript():
    msgs = [
        {"role": "user", "content": [{"type": "text", "text": "北京天气?"}]},
        {"role": "assistant", "content": [{"type": "text", "text": ""}],
         "tool_calls": [{"id": "c1", "type": "function",
                         "function": {"name": "get_weather",
                                      "arguments": '{"city":"北京"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "get_weather",
         "content": '{"temp":20}'},
        {"role": "user", "content": [{"type": "text", "text": "谢谢"}]},
    ]
    body, _ = v5_chat.build_v5_body(msgs, "kimi-k3.2-flash", None)
    text = body["input"]["user_message"]["messages"][0]["text_content"]
    assert "## Conversation Transcript" in text
    assert "get_weather" in text and "北京" in text
    assert "谢谢" in text


def test_build_v5_body_remote_models():
    for m in ("kimi-k3.2-flash", "glm-5.4"):
        b, _ = v5_chat.build_v5_body([{"role": "user", "content": "hi"}], m)
        assert b["run_context"]["agent"]["agent_type"] == "solo_agent_lite"
    for m in ("doubao-seed-2.2-turbo", "deepseek-v4.1-flash-1214"):
        b, _ = v5_chat.build_v5_body([{"role": "user", "content": "hi"}], m)
        assert b["run_context"]["agent"]["agent_type"] == "solo_agent_remote"


# ---------------------------------------------------------------------------
# Max 模式：run_context.agent.mode_type=2（仅 max_mode 生效时）
# ---------------------------------------------------------------------------
def test_build_v5_body_injects_mode_type_only_when_requested():
    """mode_type 必须**只在** max_mode=True 时注入；不传时字段不出现。

    2026-12-27：v5 目录里 kimi-k3.2-flash 的 max 窗口（1M）与 max_mode=true 只有
    mode_type=2 才走 max 档；非 Max 请求官方客户端也不带该字段（传 0 是 Manual）。
    """
    msgs = [{"role": "user", "content": "hi"}]
    on, _ = v5_chat.build_v5_body(msgs, "kimi-k3.2-flash", None,
                                  mode_type=v5_chat.V5_MODE_TYPE_MAX)
    assert on["run_context"]["agent"]["mode_type"] == 2
    off, _ = v5_chat.build_v5_body(msgs, "kimi-k3.2-flash", None)
    assert "mode_type" not in off["run_context"]["agent"]
    # 显式传 None 等同不传（不写字段）
    none, _ = v5_chat.build_v5_body(msgs, "kimi-k3.2-flash", None, mode_type=None)
    assert "mode_type" not in none["run_context"]["agent"]


def _ok_v5_response():
    """一条最小合法的 v5 SSE 响应（read1 形态，流式消费）。"""

    class _Resp:
        def __init__(self):
            self._chunks = [
                b'event: output_text_delta\ndata: {"delta": "2"}\n\n'
                b'event: token_usage\ndata: {"prompt_tokens": 1, '
                b'"completion_tokens": 1, "total_tokens": 2}\n\n'
                b'event: request_completion\ndata: {"status": "completed", '
                b'"finish_reason": "stop"}\n\n',
            ]

        def read1(self, n):
            return self._chunks.pop(0) if self._chunks else b""

        def close(self):
            pass

    return _Resp()


def _http_error(req, code, body=b'{"code":400,"message":"param invalid"}'):
    import urllib.error

    err = urllib.error.HTTPError(req.full_url, code, "err", {}, None)
    err.read = lambda: body
    return err


def test_stream_v5_events_max_mode_injects_mode_type(monkeypatch):
    """max_mode=True → 请求体 run_context.agent.mode_type=2；False → 无该字段。"""
    v5_chat._V5_AGENT_TYPE_CACHE.clear()
    sent: list[dict] = []

    def fake_urlopen(req, timeout=None):
        sent.append(json.loads(req.data.decode("utf-8")))
        return _ok_v5_response()

    monkeypatch.setattr(v5_chat.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(v5_chat, "_resolve_account",
                        lambda: ({"access_token": "t", "uid": "u"}, "cn"))

    list(v5_chat.stream_v5_events([{"role": "user", "content": "1+1"}],
                                  "kimi-k3.2-flash", max_mode=True))
    assert sent[-1]["run_context"]["agent"]["mode_type"] == 2

    sent.clear()
    list(v5_chat.stream_v5_events([{"role": "user", "content": "1+1"}],
                                  "kimi-k3.2-flash", max_mode=False))
    assert "mode_type" not in sent[-1]["run_context"]["agent"]


def test_stream_v5_events_400_drops_mode_type_and_retries(monkeypatch):
    """400 参数拒绝（带 mode_type 的那次）→ 去掉 mode_type 重试一次并成功。

    上游若不认 mode_type 字段：第一次带 mode_type → 400；第二次不带 → 200。
    重试只做一次，不能死循环。
    """
    v5_chat._V5_AGENT_TYPE_CACHE.clear()
    sent: list[dict] = []

    def fake_urlopen(req, timeout=None):
        body = json.loads(req.data.decode("utf-8"))
        sent.append(body)
        if body["run_context"]["agent"].get("mode_type") is not None:
            raise _http_error(req, 400)
        return _ok_v5_response()

    monkeypatch.setattr(v5_chat.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(v5_chat, "_resolve_account",
                        lambda: ({"access_token": "t", "uid": "u"}, "cn"))

    events = list(v5_chat.stream_v5_events(
        [{"role": "user", "content": "1+1"}], "kimi-k3.2-flash", max_mode=True))
    ev_names = [e for e, _ in events]
    assert "output" in ev_names and "done" in ev_names
    assert len(sent) == 2, "应只多打一次（去 mode_type 后成功）"
    assert sent[0]["run_context"]["agent"].get("mode_type") == 2
    assert "mode_type" not in sent[1]["run_context"]["agent"]
    # 去 mode_type 的那次不能偷换成 remote（agent_type 仍 lite）
    assert sent[1]["run_context"]["agent"]["agent_type"] == "solo_agent_lite"


def test_stream_v5_events_400_mode_type_and_lite_flip_compose(monkeypatch):
    """组合场景：mode_type 400 → 去 mode_type 仍 400 → 翻 remote 才成功。

    两个 400 触发点必须解耦：第一次去 mode_type，第二次翻 remote，各一次。
    """
    v5_chat._V5_AGENT_TYPE_CACHE.clear()
    sent: list[dict] = []

    def fake_urlopen(req, timeout=None):
        body = json.loads(req.data.decode("utf-8"))
        sent.append(body)
        agent = body["run_context"]["agent"]
        if agent.get("mode_type") is not None:
            raise _http_error(req, 400)
        if agent["agent_type"] == "solo_agent_lite":
            raise _http_error(req, 400)
        return _ok_v5_response()

    monkeypatch.setattr(v5_chat.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(v5_chat, "_resolve_account",
                        lambda: ({"access_token": "t", "uid": "u"}, "cn"))

    events = list(v5_chat.stream_v5_events(
        [{"role": "user", "content": "1+1"}], "fake-combo-model", max_mode=True))
    ev_names = [e for e, _ in events]
    assert "output" in ev_names and "done" in ev_names
    assert len(sent) == 3
    # 1) lite + mode_type → 2) lite 无 mode_type → 3) remote 无 mode_type
    assert sent[0]["run_context"]["agent"]["agent_type"] == "solo_agent_lite"
    assert sent[0]["run_context"]["agent"].get("mode_type") == 2
    assert sent[1]["run_context"]["agent"]["agent_type"] == "solo_agent_lite"
    assert "mode_type" not in sent[1]["run_context"]["agent"]
    assert sent[2]["run_context"]["agent"]["agent_type"] == "solo_agent_remote"
    assert "mode_type" not in sent[2]["run_context"]["agent"]
    assert v5_chat._V5_AGENT_TYPE_CACHE.get("fake-combo-model") == "solo_agent_remote"


def test_stream_v5_events_mode_type_retry_only_once(monkeypatch):
    """去 mode_type 后仍 400：只多打一次、不死循环（最终按 502 抛出）。"""
    v5_chat._V5_AGENT_TYPE_CACHE.clear()
    sent: list[dict] = []

    def fake_urlopen(req, timeout=None):
        sent.append(json.loads(req.data.decode("utf-8")))
        raise _http_error(req, 400)

    monkeypatch.setattr(v5_chat.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(v5_chat, "_resolve_account",
                        lambda: ({"access_token": "t", "uid": "u"}, "cn"))

    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        list(v5_chat.stream_v5_events(
            [{"role": "user", "content": "hi"}], "kimi-k3.2-flash", max_mode=True))
    assert ei.value.status_code == 502
    assert len(sent) == 3  # 1 初始 + 去 mode_type 1 次 + flip remote 1 次
    assert sum(1 for b in sent
               if b["run_context"]["agent"].get("mode_type") is not None) == 1


# ---------------------------------------------------------------------------
# 工具 capabilities
# ---------------------------------------------------------------------------
def test_build_mcp_capabilities_and_restore():
    tools = [{
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "weather",
            "parameters": {"type": "object",
                           "properties": {"city": {"type": "string"}},
                           "required": ["city"]},
        },
    }]
    caps, f2o = v5_chat.build_mcp_capabilities(tools)
    assert caps["available_tool_list"] == ["mcp_codex_get_weather"]
    assert caps["mcp_tool_names"] == {"codex": ["get_weather"]}
    tool_def = caps["mcp_tools"][0]["tools"][0]
    assert tool_def["full_label"] == "mcp_codex_get_weather"
    assert json.loads(tool_def["input_schema"])["required"] == ["city"]
    assert f2o["mcp_codex_get_weather"] == "get_weather"
    assert v5_chat.restore_tool_name("mcp_codex_get_weather", f2o) == "get_weather"
    # 未知前缀也剥
    assert v5_chat.restore_tool_name("mcp_codex_unknown", f2o) == "unknown"


def test_build_mcp_capabilities_empty():
    assert v5_chat.build_mcp_capabilities(None) == (None, {})
    assert v5_chat.build_mcp_capabilities([]) == (None, {})


def test_build_v5_body_with_tools_includes_capabilities():
    tools = [{"type": "function", "function": {"name": "t1", "parameters": {}}}]
    body, f2o = v5_chat.build_v5_body(
        [{"role": "user", "content": "hi"}], "kimi-k3.2-flash", tools)
    caps = body["run_context"]["capabilities"]
    assert caps["available_tool_list"] == ["mcp_codex_t1"]
    assert f2o["mcp_codex_t1"] == "t1"
    assert f2o["t1"] == "t1"


# ---------------------------------------------------------------------------
# SSE 事件翻译
# ---------------------------------------------------------------------------
def _acc():
    return v5_chat._ToolCallAccum({"mcp_codex_get_weather": "get_weather"})


def test_translate_reasoning_and_text_deltas():
    acc = _acc()
    assert v5_chat.translate_v5_event("reasoning_delta", {"delta": "hm"}, acc) == [
        ("output", {"reasoning_content": "hm"})]
    assert v5_chat.translate_v5_event("output_text_delta", {"delta": "2"}, acc) == [
        ("output", {"response": "2"})]
    assert v5_chat.translate_v5_event("reasoning_delta", {"delta": ""}, acc) == []


def test_translate_tool_call_delta_and_name_restore():
    acc = _acc()
    evs = v5_chat.translate_v5_event("tool_call_delta", {
        "index": 0, "tool_call_id": "call_1", "tool_name": "mcp_codex_get_weather",
        "arguments_delta": '{"city":'
    }, acc)
    assert evs[0][0] == "output"
    tc = evs[0][1]["tool_calls"][0]
    assert tc["function_call"]["name"] == "get_weather"
    assert tc["function_call"]["arguments"] == '{"city":'
    evs = v5_chat.translate_v5_event("tool_call_delta", {
        "index": 0, "arguments_delta": '"北京"}',
    }, acc)
    tc = evs[0][1]["tool_calls"][0]
    assert tc["function_call"]["arguments"] == '"北京"}'
    # 最终聚合
    finals = acc.final()
    assert finals[0]["function_call"]["name"] == "get_weather"
    assert finals[0]["function_call"]["arguments"] == '{"city":"北京"}'


def test_translate_token_usage_and_completion_and_error():
    acc = _acc()
    evs = v5_chat.translate_v5_event("token_usage", {
        "prompt_tokens": 1684, "completion_tokens": 83, "total_tokens": 1767,
        "reasoning_tokens": 62,
    }, acc)
    assert evs[0][0] == "token_usage"
    assert evs[0][1]["prompt_tokens"] == 1684
    assert evs[0][1]["total_tokens"] == 1767
    assert evs[0][1]["reasoning_tokens"] == 62
    evs = v5_chat.translate_v5_event("request_completion",
                                     {"status": "completed", "finish_reason": "stop"}, acc)
    assert evs == [("done", {"finish_reason": "stop"})]
    evs = v5_chat.translate_v5_event("request_completion",
                                     {"status": "completed", "finish_reason": "tool_calls"}, acc)
    assert evs == [("done", {"finish_reason": "tool_calls"})]
    evs = v5_chat.translate_v5_event("error", {"code": 4011, "message": "rate limit"}, acc)
    assert evs == [("error", {"code": 4011, "message": "rate limit"})]


def test_translate_ignores_unknown_and_nonterminal_events():
    acc = _acc()
    for ev in ("context_config", "tool_schema_snapshot", "history", "metadata",
               "timing_cost", "context_usage", "tool_call_done", "reasoning_done"):
        assert v5_chat.translate_v5_event(ev, {"x": 1}, acc) == []


# ---------------------------------------------------------------------------
# SSE 行解析
# ---------------------------------------------------------------------------
def test_iter_v5_sse_parses_multiple_events():
    raw = (
        "event: reasoning_delta\ndata: {\"delta\": \"a\"}\n\n"
        "event: output_text_delta\ndata: {\"delta\": \"b\"}\n\n"
        "event: request_completion\ndata: {\"status\": \"completed\", \"finish_reason\": \"stop\"}\n\n"
    )
    evs = list(v5_chat.iter_v5_sse(raw.splitlines(keepends=True)))
    assert evs[0] == ("reasoning_delta", {"delta": "a"})
    assert evs[1] == ("output_text_delta", {"delta": "b"})
    assert evs[2][0] == "request_completion"
    assert len(evs) == 3


def test_iter_v5_sse_accepts_read1_response_object():
    class R:
        def __init__(self, chunks):
            self._chunks = list(chunks)

        def read1(self, n):
            return self._chunks.pop(0) if self._chunks else b""

    r = R([b'event: output_text_delta\ndata: {"delta": "hi"}\n\n'])
    evs = list(v5_chat.iter_v5_sse(r))
    assert evs == [("output_text_delta", {"delta": "hi"})]


# ---------------------------------------------------------------------------
# endpoint / 账号解析
# ---------------------------------------------------------------------------
def test_v5_request_url_and_method():
    work = {"access_token": "t", "uid": "u"}
    body, _ = v5_chat.build_v5_body([{"role": "user", "content": "hi"}], "kimi-k3.2-flash")
    req = v5_chat._v5_request(body, work, "cn", stream=True)
    assert req.full_url == "https://trae-api-cn.mchost.guru/api/agent/v5/generate"
    assert req.get_method() == "POST"
    assert req.get_header("Accept") == "text/event-stream"


# ---------------------------------------------------------------------------
# agent_type 自愈翻转（lite → remote 并记住）
# ---------------------------------------------------------------------------
def test_agent_type_flip_on_500_and_remember(monkeypatch):
    """lite 下 500 → 翻 remote 重试成功并记住（deepseek-v4.1-flash-1214 实测）。"""
    v5_chat._V5_AGENT_TYPE_CACHE.clear()
    model = "fake-model-for-flip-test"
    calls = []

    class _Resp:
        def __init__(self):
            self._chunks = [
                b'event: output_text_delta\ndata: {"delta": "2"}\n\n'
                b'event: token_usage\ndata: {"prompt_tokens": 1, '
                b'"completion_tokens": 1, "total_tokens": 2}\n\n'
                b'event: request_completion\ndata: {"status": "completed", '
                b'"finish_reason": "stop"}\n\n',
            ]

        def read1(self, n):
            return self._chunks.pop(0) if self._chunks else b""

        def close(self):
            pass

    import urllib.error

    def fake_urlopen(req, timeout=None):
        calls.append(req)
        if len(calls) == 1:
            raise urllib.error.HTTPError(
                req.full_url, 500, "Internal Server Error", {}, None)
        return _Resp()

    monkeypatch.setattr(v5_chat.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(v5_chat, "_resolve_account",
                        lambda: ({"access_token": "t", "uid": "u"}, "cn"))
    events = list(v5_chat.stream_v5_events(
        [{"role": "user", "content": "1+1"}], model))
    ev_names = [e for e, _ in events]
    assert "output" in ev_names and "done" in ev_names
    assert len(calls) == 2
    assert v5_chat._V5_AGENT_TYPE_CACHE.get(model) == "solo_agent_remote"


def test_agent_type_flip_not_repeated(monkeypatch):
    """翻转只做一次：两次都 500 就直接报 502，不打第三次脑子。"""
    v5_chat._V5_AGENT_TYPE_CACHE.clear()
    model = "fake-model-flip-fail"
    calls = []

    import urllib.error

    def fake_urlopen(req, timeout=None):
        calls.append(req)
        try:
            raise urllib.error.HTTPError(req.full_url, 500, "ise", {}, None)
        except urllib.error.HTTPError as e:
            e.read = lambda: b'{"code":5900000,"message":"V5 request failed"}'
            raise

    monkeypatch.setattr(v5_chat.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(v5_chat, "_resolve_account",
                        lambda: ({"access_token": "t", "uid": "u"}, "cn"))
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        list(v5_chat.stream_v5_events([{"role": "user", "content": "hi"}], model))
    assert ei.value.status_code == 502
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# send_v5_chat 非流式：拼回内部 SSE 文本
# ---------------------------------------------------------------------------
def test_send_v5_chat_emits_internal_sse(monkeypatch):
    def fake_stream(native_msgs, model, tools=None, stop=None, *, max_mode=False):
        yield ("output", {"reasoning_content": "hm"})
        yield ("output", {"response": "2"})
        yield ("token_usage", {"prompt_tokens": 10, "completion_tokens": 1,
                               "total_tokens": 11})
        yield ("done", {"finish_reason": "stop"})

    monkeypatch.setattr(v5_chat, "stream_v5_events", fake_stream)
    raw = v5_chat.send_v5_chat([{"role": "user", "content": "1+1"}], "kimi-k3.2-flash")
    assert "event: output" in raw
    assert '"response": "2"' in raw
    assert "event: token_usage" in raw
    assert "event: done" in raw
    # 能被 native_tools 的 _parse_sse 解析
    from buddy_proxy.trae import sse
    parsed = list(sse._parse_sse(raw))
    ev_names = [e for e, _ in parsed]
    assert ev_names.count("output") == 2
    assert "done" in ev_names
