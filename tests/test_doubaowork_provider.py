"""豆包工作纯 HTTP 渠道：provider（路由 / 命名 / 协议转换 / failover）单测。

不触网：所有外部调用都 monkeypatch 掉。
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from fastapi import HTTPException

from buddy_proxy.doubaowork import catalog, credentials, protocol
from buddy_proxy.doubaowork import client as client_mod
from buddy_proxy.doubaowork.provider import (
    DoubaoWorkProvider,
    _effort_for_model,
    parse_brief_list_menu,
    parse_model_menu,
)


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
    # 无会话模式：响应里不回传任何上游 conversation_id
    assert "conversation_id" not in data
    assert data["usage"]["prompt_tokens"] > 0
    assert data["usage"]["completion_tokens"] > 0
    # model_item_key 走的是 auto → auto_tier_balance（均衡档，真实菜单）
    collect = next(c["collect"] for c in calls if "collect" in c)
    assert collect["model_item_key"] == "auto_tier_balance"
    assert "conversation_id" not in collect
    assert collect["model_extra_params"] is None or isinstance(collect["model_extra_params"], dict)


def test_forward_reasoning_effort_uses_model_valid_options():
    """客户端传 effort=4 但 Kimi K3.2 Flash 合法档位只有 3/5/7 → 用菜单默认 5。"""
    _seed_account()
    p = DoubaoWorkProvider()
    fake, calls = _fake_client()
    p._pick_sync_account = lambda exclude=None: credentials.load_account("uid-1")
    import buddy_proxy.doubaowork.provider as pm
    pm.make_client = fake
    body = {"model": "kimi-k3.2-flash", "reasoning_effort": "medium",
            "messages": [{"role": "user", "content": "hi"}]}
    asyncio.run(p.forward(body, "openai"))
    collect = next(c["collect"] for c in calls if "collect" in c)
    assert collect["reasoning_effort"] == 5
    assert collect["model_item_key"] == "person-kimi-k3-2-flash"
    assert collect["model_extra_params"] == {"memory_profile": "300k_230", "total_window_size": "300000"}
    # 合法档位照用
    assert _effort_for_model(catalog.get("kimi-k3.2-flash"), 7) == 7
    assert _effort_for_model(catalog.get("kimi-k3.2-flash"), None) == 5
    assert _effort_for_model(catalog.get("doubao-2.1-lite"), None) == 8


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
    result = p._collect("hi", spec, 4)
    assert result["text"] == "好"
    # 第一个账号被标记失效，后续不再选它
    a = credentials.load_account("uid-a")
    assert a.disabled is True and a.disabled_reason == "login_required"
    assert credentials.usable_accounts()[0].uid == "uid-b"
    # 无会话模式：不保存任何上游 conversation_id / 账号绑定
    assert not hasattr(p, "_conversation_owner") and not hasattr(p, "_session_convs")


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
        p._collect("hi", catalog.get("auto"), 4)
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
    assert p._collect("hi", catalog.get("auto"), 4)["text"] == "ok"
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


def test_refresh_models_applies_mode_model_menu(monkeypatch):
    """刷新走 mode_model/menu：带倍率/窗口/effort 的完整菜单覆盖目录。"""
    _seed_account()
    p = DoubaoWorkProvider()
    menu_payload = {"data": {"menu_conf_v2": {"model_list": {"item_list": [
        {"model_item_key": "auto_tier_balance", "item_id": 10002, "name": "均衡",
         "model_description": "兼顾效果与速度", "multiplier": {"text": "0.25x"},
         "default_mode": "3"},
        {"model_item_key": "person-new-model-x", "item_id": 10001, "name": "New Model X",
         "model_description": "新模型", "multiplier": {"text": "0.12x"},
         "tag_list": [{"text": "新上线"}],
         "model_extra_params": {"memory_profile": "300k_230", "total_window_size": "300000"},
         "reasoning_effort_config": {"default_level": 5, "option_list": [{"level": 3}, {"level": 5}]},
         "context_length_config": {"default_key": "300k",
                                    "option_list": [{"key": "256k", "name": "256K"},
                                                    {"key": "300k", "name": "300K"}]},
         "default_mode": "3"},
    ]}}}}

    class _Fake:
        def __init__(self, account, **kw):
            self.account = account

        def fetch_model_menu(self):
            return menu_payload

    import buddy_proxy.doubaowork.provider as pm
    pm.make_client = _Fake
    models = asyncio.run(p.refresh_models(force=True))
    ids = [m["id"] for m in models]
    assert "new-model-x" in ids
    assert "auto" in ids
    assert len(ids) == 2  # 菜单外的旧条目不再保留
    assert p._last_refresh_error == ""
    x = catalog.get("new-model-x")
    assert x["ratio"] == "0.12x" and x["context"] == 300000
    assert x["tags"] == ["新上线"]
    assert x["effort"] == {"default": 5, "options": [3, 5]}
    assert x["context_options"] == ["256k", "300k"]


def test_refresh_models_prefers_menu_with_multiplier():
    """老账号返回无倍率精简菜单、新账号返回带倍率菜单时选带倍率的那个。"""
    _seed_account("uid-old", "sid-old")
    credentials.save_account(credentials.Account(
        uid="uid-new", sessionid="sid-new", sessionid_ss="sid-new",
        device_id="1234567890123456", expires_at=1e12, imported_at=2.0,
    ))
    p = DoubaoWorkProvider()

    class _Fake:
        def __init__(self, account, **kw):
            self.account = account

        def fetch_model_menu(self):
            if self.account.uid == "uid-old":
                return {"data": {"menu_conf_v2": {"model_list": {"item_list": [
                    {"model_item_key": "9", "item_id": "9", "name": "自动"},
                ]}}}}
            return {"data": {"menu_conf_v2": {"model_list": {"item_list": [
                {"model_item_key": "auto_tier_balance", "item_id": "10002", "name": "均衡",
                 "multiplier": {"text": "0.25x"}},
            ]}}}}

    import buddy_proxy.doubaowork.provider as pm
    pm.make_client = _Fake
    items = p._fetch_menu_items()
    assert items[0]["ratio"] == "0.25x"
    assert items[0]["model_item_key"] == "auto_tier_balance"


def test_snapshot_models_restore_snapshot_roundtrip_and_models_shape():
    """snapshot_models / restore_snapshot 写盘往返：models() 形状含 item_id/ratio/tags/extra。"""
    _seed_account()
    p = DoubaoWorkProvider()
    snap = p.snapshot_models()
    assert len(snap) == len(catalog.model_ids())
    k = next(m for m in snap if m["id"] == "kimi-k3.2-flash")
    assert k["item_key"] == "person-kimi-k3-2-flash"
    assert k["item_id"] == "10001"
    assert k["ratio"] == "0.08x"
    assert k["tags"] == ["新上线"]
    assert k["reasoning_effort_default"] == 5
    assert k["reasoning_effort_options"] == [3, 5, 7]
    assert k["extra"] == {"memory_profile": "300k_230", "total_window_size": "300000"}

    p2 = DoubaoWorkProvider()
    p2.restore_snapshot([])  # 空快照 → False，保留静态表
    assert len(catalog.model_ids()) == len(snap)
    catalog.apply_menu([{"model_item_key": "x-only", "name": "Only"}])
    assert catalog.model_ids() == ["only"]
    assert p2.restore_snapshot(snap) is True
    assert len(catalog.model_ids()) == len(snap)
    assert catalog.get("kimi-k3.2-flash")["extra"]["total_window_size"] == "300000"
    assert catalog.get("kimi-k3.2-flash")["effort"] == {"default": 5, "options": [3, 5, 7]}
    # provider.models() 透传倍率到 credits（模型页 tag 位）与 tags
    m = next(x for x in p2.models() if x["id"] == "kimi-k3.2-flash")
    assert m["credits"] == "0.08x"
    assert m["tags"] == ["新上线"]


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


def test_parse_model_menu_extracts_multiplier_tags_window_effort():
    payload = {"data": {"menu_conf_v2": {"model_list": {"item_list": [
        {"model_item_key": "person-kimi-k3-2-flash", "item_id": 10001, "name": "Kimi K3.2 Flash",
         "model_description": "Kimi 高效 Flash 模型", "multiplier": {"text": "0.08x"},
         "tag_list": [{"text": "新上线"}, {"type": 1}],
         "model_extra_params": {"memory_profile": "300k_230", "total_window_size": "300000"},
         "context_length_config": {"default_key": "300k",
                                    "option_list": [{"key": "256k", "name": "256K"},
                                                    {"key": "300k", "name": "300K"}]},
         "reasoning_effort_config": {"default_level": 5,
                                      "option_list": [{"level": 3, "name": "低"},
                                                      {"level": 5, "name": "高"}]},
         "default_mode": "3"},
        {"item_id": 9, "name": "no-key-skip"},
    ]}}}}
    items = parse_model_menu(payload)
    assert len(items) == 1
    it = items[0]
    assert it["model_item_key"] == "person-kimi-k3-2-flash"
    assert it["item_id"] == "10001"
    assert it["ratio"] == "0.08x"
    assert it["tag_list"] == ["新上线"]
    assert it["model_description"] == "Kimi 高效 Flash 模型"
    assert it["context_length_config"] == {"default_key": "300k", "option_list": ["256k", "300k"]}
    assert it["reasoning_effort_config"] == {"default_level": 5, "option_list": [3, 5]}
    assert it["default_mode"] == "3"


def test_parse_model_menu_falls_back_to_v1_menu_conf_and_returns_empty_on_garbage():
    v1 = {"data": {"menu_conf": {"model_list": {"item_list": [
        {"model_item_key": "seed-pro-60b", "item_id": 10001, "name": "豆包 2.1 Pro"},
    ]}}}}
    items = parse_model_menu(v1)
    assert len(items) == 1 and items[0]["model_item_key"] == "seed-pro-60b"
    assert parse_model_menu({}) == []
    assert parse_model_menu({"data": None}) == []
    assert parse_model_menu("garbage") == []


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


def _run_stream(p, body, protocol="openai"):
    async def run():
        resp = await p.forward(body, protocol)
        chunks = []
        async for line in resp.body_iterator:
            chunks.append(line if isinstance(line, str) else line.decode())
        return chunks

    return asyncio.run(run())


def test_stream_all_accounts_fail_raises_http_error_before_first_byte():
    """首包前全部账号失败 → 抛 HTTPException(502)，不再是 HTTP 200 + [Error: ...] 文本。"""
    _seed_account("uid-a", "sid-a")
    p = DoubaoWorkProvider()

    class _Fake:
        conversation_id = ""

        def __init__(self, account, **kw):
            self.account = account

        def build_request(self, **kw):
            return {"built": True}

        def open_completion(self, payload):
            raise client_mod.DoubaoWorkError(
                "豆包工作流内错误 613020001: stream error",
                kind="http", code="613020001", status=200,
            )

    import buddy_proxy.doubaowork.provider as pm
    pm.make_client = _Fake
    body = {"model": "kimi-k3.2-flash", "stream": True,
            "messages": [{"role": "user", "content": "只回复 ok"}]}

    async def run():
        return await p.forward(body, "openai")

    with pytest.raises(HTTPException) as ei:
        asyncio.run(run())
    assert ei.value.status_code == 400
    detail = str(ei.value.detail)
    assert ei.value.detail["error"]["type"] == "context_length_exceeded"
    assert "613020001" in detail
    # 可读账号标识（脱敏尾号），不是 "a:http" 这种
    assert ":http" not in detail
    assert "****-a" in detail or "uid-a" in detail or "****" in detail
    # 失败后状态：last_error 带 code，不含把账号尾号拼成 "4206:http" 的旧格式
    assert "613020001" in p._last_error
    assert ":http:" not in p._last_error


def test_stream_midstream_error_emits_error_chunk_not_assistant_text():
    """首包后（已吐过内容）上游再报错 → 发 error chunk 收尾，不伪装成 assistant 文本。"""
    _seed_account("uid-a", "sid-a")
    p = DoubaoWorkProvider()

    class _Resp:
        headers = {"content-type": "text/event-stream"}

        def __init__(self):
            self._it = [
                _sse_bytes("CHUNK_DELTA", {"text": "好"}).encode("utf-8"),
                _sse_bytes("STREAM_ERROR", {"error_code": 613020001, "error_msg": "stream error"}).encode("utf-8"),
            ]

        def readline(self):
            return self._it.pop(0) if self._it else b""

        def close(self):
            pass

    class _Fake(client_mod.DoubaoWorkClient):
        def build_request(self, **kw):
            return {"built": True}

        def open_completion(self, payload):
            return _Resp()

    p._pick_sync_account = lambda exclude=None: credentials.load_account("uid-a")
    import buddy_proxy.doubaowork.provider as pm
    pm.make_client = _Fake
    body = {"model": "auto", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
    chunks = _run_stream(p, body)
    joined = "".join(chunks)
    assert "好" in joined
    assert '"error"' in joined and "613020001" in joined
    assert "[Error:" not in joined
    # 没有 finish_reason=stop 的正常收尾
    assert '"finish_reason": "stop"' not in joined


def test_stream_login_required_only_returns_401():
    _seed_account("uid-a", "sid-a")
    p = DoubaoWorkProvider()

    class _Fake:
        conversation_id = ""

        def __init__(self, account, **kw):
            self.account = account

        def build_request(self, **kw):
            return {"built": True}

        def open_completion(self, payload):
            raise client_mod.DoubaoWorkError("登录已过期", kind="login_required")

    import buddy_proxy.doubaowork.provider as pm
    pm.make_client = _Fake
    body = {"model": "auto", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
    with pytest.raises(HTTPException) as ei:
        asyncio.run(p.forward(body, "openai"))
    assert ei.value.status_code == 401


def test_collect_upstream_stream_error_returns_400_context_overflow():
    """非流式：613020001 是请求超上游字符上限（非账号故障）→ 400 context_length_exceeded。"""
    _seed_account("uid-a", "sid-a")
    p = DoubaoWorkProvider()

    class _Fake:
        def __init__(self, account, **kw):
            self.account = account

        def chat_collect(self, **kw):
            raise client_mod.DoubaoWorkError(
                "豆包工作流内错误 613020001: stream error",
                kind="http", code="613020001",
            )

    import buddy_proxy.doubaowork.provider as pm
    pm.make_client = _Fake
    with pytest.raises(HTTPException) as ei:
        p._collect("hi", catalog.get("auto"), 4)
    assert ei.value.status_code == 400
    assert ei.value.detail["error"]["type"] == "context_length_exceeded"
    detail = str(ei.value.detail)
    assert "613020001" in detail
    assert ":http" not in detail


def test_context_overflow_does_not_cooldown_accounts_or_rotate():
    """613020001 是请求级错误：不换 3 个号白撞，也不给账号打冷却/记失败次数。"""
    _seed_account("uid-a", "sid-a")
    _seed_account("uid-b", "sid-b")
    p = DoubaoWorkProvider()
    calls = []

    class _Fake:
        def __init__(self, account, **kw):
            self.account = account

        def chat_collect(self, **kw):
            calls.append(self.account.uid)
            raise client_mod.DoubaoWorkError(
                "豆包工作流内错误 613020001: stream error",
                kind="http", code="613020001",
            )

    import buddy_proxy.doubaowork.provider as pm
    orig_factory = pm.make_client
    pm.make_client = _Fake
    try:
        with pytest.raises(HTTPException) as ei:
            p._collect("hi", catalog.get("auto"), 4)
    finally:
        pm.make_client = orig_factory
    assert ei.value.status_code == 400
    assert ei.value.detail["error"]["type"] == "context_length_exceeded"
    assert len(calls) == 1  # 换号无意义，只试 1 个号就止损
    st = p._pool.state(calls[0])
    assert st.failures == 0
    assert st.cooldown_until <= time.time()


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


def test_forward_nonstream_records_account_meta_for_metrics():
    """metrics 账号归属：非流式选到账号后把 uid 写进 ACCOUNT_META 的请求级 holder dict。"""
    from buddy_proxy.core.metrics_protocol import ACCOUNT_META

    _seed_account()
    p = DoubaoWorkProvider()
    fake, calls = _fake_client()
    p._pick_sync_account = lambda exclude=None: credentials.load_account("uid-1")
    import buddy_proxy.doubaowork.provider as pm
    pm.make_client = fake

    holder: dict = {}
    tok = ACCOUNT_META.set(holder)
    try:
        body = {"model": "doubaowork/auto", "messages": [{"role": "user", "content": "只回复一个字：好"}]}
        resp = asyncio.run(p.forward(body, "openai"))
        assert json.loads(resp.body)["choices"][0]["message"]["content"] == "好"
        assert holder["account"] == "uid-1"
    finally:
        ACCOUNT_META.reset(tok)


def test_forward_stream_records_account_meta_for_metrics():
    """流式路径（worker 线程里选号）也要写入同一个 holder dict，metrics 落库才能读到。"""
    from buddy_proxy.core.metrics_protocol import ACCOUNT_META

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
        def __init__(self, account, **kw):
            super().__init__(account=account, **kw)

        def build_request(self, **kw):
            return {"built": True}

        def open_completion(self, payload):
            return _Resp()

    p._pick_sync_account = lambda exclude=None: credentials.load_account("uid-1")
    import buddy_proxy.doubaowork.provider as pm
    pm.make_client = _Fake

    holder: dict = {}
    tok = ACCOUNT_META.set(holder)
    try:
        body = {"model": "auto", "stream": True, "messages": [{"role": "user", "content": "只回复：好"}]}
        chunks = _run_stream(p, body)
        assert "".join(chunks)
        assert holder["account"] == "uid-1"
    finally:
        ACCOUNT_META.reset(tok)
