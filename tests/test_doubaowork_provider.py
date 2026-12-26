"""豆包工作纯 HTTP 渠道：provider（路由 / 命名 / 协议转换 / failover）单测。

不触网：所有外部调用都 monkeypatch 掉。
"""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import HTTPException

from buddy_proxy.doubaowork import catalog, credentials, protocol
from buddy_proxy.doubaowork import client as client_mod
from buddy_proxy.doubaowork.provider import DoubaoWorkProvider, parse_brief_list_menu


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("BUDDY_PROXY_STATE_DIR", str(tmp_path))
    catalog.reset()
    yield
    catalog.reset()


def _seed_account(uid="uid-1", sid="sid-1"):
    credentials.save_account(credentials.Account(
        uid=uid, sessionid=sid, sessionid_ss=sid,
        device_id="1234567890123456", expires_at=1e12, imported_at=1.0,
    ))
    return uid


def _fake_client(result=None, error=None, events=None):
    """造一个假 DoubaoWorkClient（记录调用参数）。"""
    calls = []

    class _Client:
        conversation_id = "38460000000000001"

        def __init__(self, account, **kw):
            self.account = account
            calls.append({"account": account.uid, "timeout": kw.get("timeout")})

        def build_request(self, **kw):
            calls.append({"build": kw})
            return {"built": True}

        def open_completion(self, payload):
            calls.append({"open": payload})
            if error is not None:
                raise error
            class _R:
                headers = {"content-type": "text/event-stream"}
                def close(self):
                    pass
            return _R()

        def iter_events(self, resp):
            for ev in events or []:
                yield ev

        def chat_collect(self, **kw):
            calls.append({"collect": kw})
            if error is not None:
                raise error
            return result or {"text": "好", "reasoning": "", "conversation_id": "3846", "end_type": 3}

    return _Client, calls


def test_provider_id_name_and_models():
    p = DoubaoWorkProvider()
    assert p.id == "doubaowork"
    assert p.name == "豆包工作"
    assert "纯 HTTP" in p.description
    models = p.models()
    assert any(m["id"] == "deepseek-v4-flash" for m in models)
    assert all(m["owned_by"] == "doubaowork" for m in models)


def test_accepts_model_with_and_without_prefix_and_aliases():
    p = DoubaoWorkProvider()
    assert p.accepts_model("doubaowork/deepseek-v4-flash") is True
    assert p.accepts_model("deepseek-v4-flash") is True
    assert p.accepts_model("deepseek") is True          # 别名
    assert p.accepts_model("no-such-model") is False
    assert p.accepts_model("doubaowork/no-such") is False
    # aliases=False 只认目录 id / 上游 key
    assert p.accepts_model("deepseek", aliases=False) is False
    assert p.accepts_model("person-kimi-k3-1-pro-261111", aliases=False) is True


def test_old_doubao_channel_keeps_id_and_renamed_display():
    from buddy_proxy.doubao.provider import DoubaoProvider

    assert DoubaoProvider.id == "doubao"
    assert DoubaoProvider.name == "豆包工作CDP"
    # 老模型表未改（兼容）
    from buddy_proxy.doubao.provider import _DOUBAO_CHAT_MODELS

    assert "doubao-auto" in _DOUBAO_CHAT_MODELS and "doubao-2.1-pro" in _DOUBAO_CHAT_MODELS


def test_forward_nonstream_plain_answer():
    _seed_account()
    p = DoubaoWorkProvider()
    fake, calls = _fake_client()
    p._pick_sync_account = lambda exclude=None: credentials.load_account("uid-1")
    import buddy_proxy.doubaowork.provider as pm
    pm.make_client = fake

    body = {"model": "doubaowork/auto", "messages": [{"role": "user", "content": "只回复一个字：好"}]}
    resp = asyncio.run(p.forward(body, "openai"))
    data = json.loads(resp.body)
    choice = data["choices"][0]
    assert choice["finish_reason"] == "stop"
    assert choice["message"]["content"] == "好"
    assert data["conversation_id"] == "3846"
    # model_item_key 走的是 auto → 9
    collect = next(c["collect"] for c in calls if "collect" in c)
    assert collect["model_item_key"] == "9"
    assert collect["conversation_id"] == ""


def test_forward_nonstream_tool_calls():
    _seed_account()
    p = DoubaoWorkProvider()
    fake, _calls = _fake_client(result={
        "text": '我来查。<tool_call>{"name":"get_weather","arguments":{"city":"北京"}}</tool_call>',
        "reasoning": "", "conversation_id": "3846", "end_type": 3,
    })
    p._pick_sync_account = lambda exclude=None: credentials.load_account("uid-1")
    import buddy_proxy.doubaowork.provider as pm
    pm.make_client = fake
    body = {
        "model": "deepseek-v4-flash",
        "messages": [{"role": "user", "content": "北京天气"}],
        "tools": [{"type": "function", "function": {"name": "get_weather", "parameters": {}}}],
    }
    resp = asyncio.run(p.forward(body, "openai"))
    data = json.loads(resp.body)
    choice = data["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    tc = choice["message"]["tool_calls"][0]
    assert tc["function"]["name"] == "get_weather"
    assert json.loads(tc["function"]["arguments"]) == {"city": "北京"}
    assert choice["message"]["content"] == "我来查。"


def test_forward_unknown_model_400():
    p = DoubaoWorkProvider()
    with pytest.raises(HTTPException) as ei:
        asyncio.run(p.forward({"model": "nope", "messages": [{"role": "user", "content": "x"}]}, "openai"))
    assert ei.value.status_code == 400


def test_forward_no_messages_400():
    p = DoubaoWorkProvider()
    with pytest.raises(HTTPException) as ei:
        asyncio.run(p.forward({"model": "auto", "messages": []}, "openai"))
    assert ei.value.status_code == 400


def test_forward_no_accounts_401():
    p = DoubaoWorkProvider()
    body = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
    with pytest.raises(HTTPException) as ei:
        asyncio.run(p.forward(body, "openai"))
    assert ei.value.status_code == 401
    assert "导入 Cookie" in str(ei.value.detail)


def test_collect_failover_on_login_required_then_success():
    _seed_account("uid-a", "sid-a")
    _seed_account("uid-b", "sid-b")
    p = DoubaoWorkProvider()
    state = {"first": True}

    class _Fake:
        conversation_id = ""

        def __init__(self, account, **kw):
            self.account = account

        def chat_collect(self, **kw):
            if self.account.uid == "uid-a":
                from buddy_proxy.doubaowork.client import DoubaoWorkError

                raise DoubaoWorkError("登录已过期", kind="login_required")
            return {"text": "好", "reasoning": "", "conversation_id": "conv-b", "end_type": 3}

    import buddy_proxy.doubaowork.provider as pm
    pm.make_client = _Fake
    spec = catalog.get("auto")
    result = p._collect("hi", spec, "", 4)
    assert result["text"] == "好"
    # 第一个账号被标记失效，后续不再选它
    a = credentials.load_account("uid-a")
    assert a.disabled is True and a.disabled_reason == "login_required"
    assert credentials.usable_accounts()[0].uid == "uid-b"
    # 会话归属记录到成功账号
    assert p._conversation_owner["conv-b"] == "uid-b"


def test_collect_all_accounts_fail_returns_401_when_all_login_required():
    _seed_account("uid-a", "sid-a")
    p = DoubaoWorkProvider()

    class _Fake:
        def __init__(self, account, **kw):
            self.account = account

        def chat_collect(self, **kw):
            from buddy_proxy.doubaowork.client import DoubaoWorkError

            raise DoubaoWorkError("登录已过期", kind="login_required")

    import buddy_proxy.doubaowork.provider as pm
    pm.make_client = _Fake
    with pytest.raises(HTTPException) as ei:
        p._collect("hi", catalog.get("auto"), "", 4)
    assert ei.value.status_code == 401
    assert "登录态失效" in str(ei.value.detail)


def test_collect_rate_limited_marks_cooldown_and_failover():
    _seed_account("uid-a", "sid-a")
    _seed_account("uid-b", "sid-b")
    p = DoubaoWorkProvider()

    class _Fake:
        def __init__(self, account, **kw):
            self.account = account

        def chat_collect(self, **kw):
            if self.account.uid == "uid-a":
                from buddy_proxy.doubaowork.client import DoubaoWorkError

                raise DoubaoWorkError("访问频繁", kind="rate_limited")
            return {"text": "ok", "reasoning": "", "conversation_id": "", "end_type": 3}

    import buddy_proxy.doubaowork.provider as pm
    pm.make_client = _Fake
    assert p._collect("hi", catalog.get("auto"), "", 4)["text"] == "ok"
    a = credentials.load_account("uid-a")
    assert a.cooldown_until > 0 and a.disabled is False


def test_health_and_quota_shape_without_network(monkeypatch):
    _seed_account()
    p = DoubaoWorkProvider()
    h = p.health()
    assert h["id"] == "doubaowork" and h["name"] == "豆包工作"
    assert h["configured"] is True and h["ready"] is True
    assert h["models"] == len(catalog.model_ids())
    assert h["accounts"]["total"] == 1 and h["accounts"]["usable"] == 1
    assert h["mode"] == "http"
    # health 里不能出现 sessionid
    assert "sessionid" not in json.dumps(h)

    # quota 不带网络：两个内部 fetch 都返回空 → None
    monkeypatch.setattr(p, "_fetch_subscription_summary", lambda acc: None)
    monkeypatch.setattr(p, "_fetch_credit_overview", lambda acc: [])
    assert p.quota() is None


def test_quota_parses_month_percent_and_remaining_credits(monkeypatch):
    _seed_account()
    p = DoubaoWorkProvider()
    monkeypatch.setattr(p, "_fetch_subscription_summary", lambda acc: {"data": {
        "current_subscription": {"display": {"short_name": "加量套餐"}},
        "quota_blance_usage": [{"title": "套餐", "used_percent": 12}],
        "window_limit_section": {"window_limit_groups": [
            {"window_limits": [{"end_time": 1800000000000}]}]},
    }})
    monkeypatch.setattr(p, "_fetch_credit_overview", lambda acc: [{
        "label": "剩余积分", "used": None, "total": None,
        "remaining": 2650.0, "percent": None, "unit": "credits",
    }])
    q = p.quota()
    assert q is not None
    labels = [it["label"] for it in q["items"]]
    assert "剩余积分" in labels
    assert any("月度额度" in lab for lab in labels)


def test_refresh_models_applies_brief_list_menu(monkeypatch):
    _seed_account()
    p = DoubaoWorkProvider()
    menu_payload = {"data": {"entry_list": [{
        "action_type": 11,
        "active_switch_conf": {
            "use_menu_conf_v2": True,
            "menu_conf_v2": {"model_list": {"item_list": [
                {"model_item_key": "9", "item_id": "9", "name": "Auto"},
                {"model_item_key": "ap/new-model-x", "item_id": "10001", "name": "New Model X"},
            ]}},
        },
    }]}}

    class _Fake:
        def __init__(self, account, **kw):
            self.account = account

        def fetch_brief_list(self):
            return menu_payload

    import buddy_proxy.doubaowork.provider as pm
    pm.make_client = _Fake
    models = asyncio.run(p.refresh_models(force=True))
    ids = [m["id"] for m in models]
    assert "new-model-x" in ids
    assert "auto" in ids
    assert p._last_refresh_error == ""


def test_parse_brief_list_menu_extracts_items():
    payload = {"data": {"entry_list": [{
        "action_type": 11,
        "active_switch_conf": {
            "use_menu_conf_v2": True,
            "menu_conf_v2": {"model_list": {"item_list": [
                {"model_item_key": "5", "item_id": "5", "name": "Doubao 2.1 Pro",
                 "model_extra_params": {"total_window_size": "256000"}},
                {"item_id": "9", "name": "no-key-skip"},
            ]}},
        },
    }]}}
    items = parse_brief_list_menu(payload)
    assert len(items) == 1
    assert items[0]["model_item_key"] == "5"
    assert items[0]["model_extra_params"] == {"total_window_size": "256000"}


def test_parse_brief_list_menu_ignores_other_action_types():
    payload = {"data": {"entry_list": [{"action_type": 7, "active_switch_conf": {}}]}}
    assert parse_brief_list_menu(payload) == []


def test_stream_tool_call_suppresses_tag_and_emits_tool_calls():
    """流式：<tool_call> 块不能泄给客户端，最终 chunk 带 tool_calls。"""
    _seed_account()
    p = DoubaoWorkProvider()

    raw = [
        _sse_bytes("SSE_ACK", {"ack_client_meta": {"conversation_id": "conv-s"}}),
        _sse_bytes("CHUNK_DELTA", {"text": "查一下"}),
        _sse_bytes("CHUNK_DELTA", {"text": "<tool_call>"}),
        _sse_bytes("CHUNK_DELTA", {"text": '{"name":"get_weather","arguments":{"city":"北京"}}'}),
        _sse_bytes("CHUNK_DELTA", {"text": "</tool_call>"}),
        _sse_bytes("SSE_REPLY_END", {"end_type": 3}),
    ]
    lines = []
    for chunk in raw:
        lines.extend(chunk.encode("utf-8").splitlines(keepends=True))

    class _Resp:
        headers = {"content-type": "text/event-stream"}

        def __init__(self):
            self._it = list(lines)

        def readline(self):
            return self._it.pop(0) if self._it else b""

        def close(self):
            pass

    class _Fake(client_mod.DoubaoWorkClient):
        def __init__(self, account, **kw):
            super().__init__(account=account, **kw)

        def build_request(self, **kw):
            return {"built": True}

        def open_completion(self, payload):
            return _Resp()

    p._pick_sync_account = lambda exclude=None: credentials.load_account("uid-1")
    import buddy_proxy.doubaowork.provider as pm
    pm.make_client = _Fake

    body = {"model": "auto", "stream": True, "messages": [{"role": "user", "content": "北京天气"}]}

    async def run():
        resp = await p.forward(body, "openai")
        chunks = []
        async for line in resp.body_iterator:
            chunks.append(line if isinstance(line, str) else line.decode())
        return chunks

    chunks = asyncio.run(run())
    joined = "".join(chunks)
    assert "tool_calls" in joined
    assert "get_weather" in joined
    assert "<tool_call>" not in joined
    assert "查一下" in joined
    assert '"finish_reason": "tool_calls"' in joined


def _sse_bytes(event, data):
    return f"id: 0\nevent: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def test_provider_health_when_no_accounts_configured():
    p = DoubaoWorkProvider()
    h = p.health()
    assert h["configured"] is False and h["ready"] is False
    assert h["accounts"]["total"] == 0


def test_quota_falls_back_to_next_account(monkeypatch):
    """第一个账号额度解析不出条目时，继续试下一个账号（各账号额度口径不同）。"""
    _seed_account("uid-a", "sid-a")
    _seed_account("uid-b", "sid-b")
    p = DoubaoWorkProvider()
    calls = []

    def _summary(acc):
        calls.append(acc.uid)
        if acc.uid == "uid-a":
            return None
        return {"data": {
            "current_subscription": {"display": {"short_name": "免费体验"}},
            "quota_blance_usage": [{"title": "赠送", "used_percent": 5}],
        }}

    monkeypatch.setattr(p, "_fetch_subscription_summary", _summary)
    monkeypatch.setattr(p, "_fetch_credit_overview", lambda acc: [])
    q = p.quota()
    assert q is not None and q["items"]
    assert calls[:2] == ["uid-a", "uid-b"]


def test_anthropic_protocol_stream_wraps_events():
    """protocol=anthropic 时流式输出应转成 Anthropic 事件（至少有 message_start）。"""
    _seed_account()
    p = DoubaoWorkProvider()

    raw = [
        _sse_bytes("CHUNK_DELTA", {"text": "好"}),
        _sse_bytes("SSE_REPLY_END", {"end_type": 3}),
    ]
    lines = []
    for chunk in raw:
        lines.extend(chunk.encode("utf-8").splitlines(keepends=True))

    class _Resp:
        headers = {"content-type": "text/event-stream"}

        def __init__(self):
            self._it = list(lines)

        def readline(self):
            return self._it.pop(0) if self._it else b""

        def close(self):
            pass

    class _Fake(client_mod.DoubaoWorkClient):
        def build_request(self, **kw):
            return {"built": True}

        def open_completion(self, payload):
            return _Resp()

    p._pick_sync_account = lambda exclude=None: credentials.load_account("uid-1")
    import buddy_proxy.doubaowork.provider as pm
    pm.make_client = _Fake

    body = {"model": "auto", "stream": True, "messages": [{"role": "user", "content": "hi"}]}

    async def run():
        resp = await p.forward(body, "anthropic")
        chunks = []
        async for line in resp.body_iterator:
            chunks.append(line if isinstance(line, str) else line.decode())
        return chunks

    joined = "".join(asyncio.run(run()))
    assert "event: message_start" in joined or "message_start" in joined
    assert "好" in joined


def test_stream_first_segment_emits_per_delta_not_one_blob():
    """首个事件带多个 delta 时也必须逐条发（不能攒成一个大块）。"""
    _seed_account()
    p = DoubaoWorkProvider()

    raw = [
        _sse_bytes("CHUNK_DELTA", {"text": "你"}),
        _sse_bytes("CHUNK_DELTA", {"text": "好"}),
        _sse_bytes("SSE_REPLY_END", {"end_type": 3}),
    ]
    lines = []
    for chunk in raw:
        lines.extend(chunk.encode("utf-8").splitlines(keepends=True))

    class _Resp:
        headers = {"content-type": "text/event-stream"}

        def __init__(self):
            self._it = list(lines)

        def readline(self):
            return self._it.pop(0) if self._it else b""

        def close(self):
            pass

    class _Fake(client_mod.DoubaoWorkClient):
        def build_request(self, **kw):
            return {"built": True}

        def open_completion(self, payload):
            return _Resp()

    p._pick_sync_account = lambda exclude=None: credentials.load_account("uid-1")
    import buddy_proxy.doubaowork.provider as pm
    pm.make_client = _Fake

    body = {"model": "auto", "stream": True, "messages": [{"role": "user", "content": "hi"}]}

    async def run():
        resp = await p.forward(body, "openai")
        chunks = []
        async for line in resp.body_iterator:
            chunks.append(line if isinstance(line, str) else line.decode())
        return chunks

    chunks = asyncio.run(run())
    texts = []
    for c in chunks:
        for ln in c.splitlines():
            if ln.startswith("data:") and "[DONE]" not in ln:
                try:
                    j = json.loads(ln[5:].strip())
                    for ch in j.get("choices") or []:
                        d = (ch.get("delta") or {}).get("content")
                        if d:
                            texts.append(d)
                except Exception:
                    pass
    assert texts == ["你", "好"], texts
