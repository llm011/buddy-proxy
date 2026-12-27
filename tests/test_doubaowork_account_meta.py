"""doubaowork 日志账号归属（ACCOUNT_META）+ 菜单 mode 层级解析回归测试。

背景：``logs/metrics.jsonl`` 里 doubaowork 记录的 ``account`` 一直是空串，日志页
通道后看不到账号。修法照 codebuddy：写 ``metrics.ACCOUNT_META`` 预置的 holder
dict。流式路径的 worker 在 ``asyncio.to_thread`` 里跑，ContextVar 不跨线程传播，
所以必须在进 to_thread 之前的主协程上下文里取到 holder dict 传给 worker 写。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from buddy_proxy.core.metrics import ACCOUNT_META
from buddy_proxy.doubaowork import catalog, credentials, protocol
from buddy_proxy.doubaowork.provider import DoubaoWorkProvider, parse_model_menu


def _fake_account(uid="2553529766254206", nickname="jason"):
    return SimpleNamespace(uid=uid, nickname=nickname, alias="", disabled=False,
                           expired=False, cooldown_until=0)


def _patch_pool(monkeypatch, accounts):
    monkeypatch.setattr(credentials, "list_accounts", lambda: accounts)
    monkeypatch.setattr(credentials, "load_account", lambda uid: accounts[0])
    monkeypatch.setattr(credentials, "mark_ok", lambda uid: None)
    monkeypatch.setattr(credentials, "mark_disabled", lambda uid, reason="": None)
    monkeypatch.setattr(credentials, "mark_cooldown", lambda uid, seconds, reason="": None)
    monkeypatch.setattr(credentials, "is_manually_disabled", lambda uid: False)


class _FakeClient:
    """假 client：流式/非流式都吐一段固定文本。"""

    def __init__(self, uid="u"):
        self.conversation_id = "0"
        self._parser = None

    def build_request(self, **kw):
        return kw

    def open_completion(self, payload):
        return payload

    def iter_events(self, resp):
        yield SimpleNamespace(name="CHUNK_DELTA", deltas=[("text", "ok")])

    def chat_collect(self, **kw):
        return {"text": "ok", "reasoning": "", "conversation_id": "0", "usage": {}}


def _run_stream(p, body):
    async def run():
        resp = await p.forward(body, "openai")
        out = ""
        async for chunk in resp.body_iterator:
            out += chunk if isinstance(chunk, str) else chunk.decode()
        return out

    return asyncio.run(run())


def test_stream_forward_records_actual_account_uid_in_metrics_holder(monkeypatch):
    """流式路径：worker 线程写 ACCOUNT_META holder → 主协程可见实际账号 uid。"""
    acc = _fake_account()
    _patch_pool(monkeypatch, [acc])
    import buddy_proxy.doubaowork.provider as pm
    monkeypatch.setattr(pm, "make_client", lambda a, **kw: _FakeClient())

    holder: dict = {}
    token = ACCOUNT_META.set(holder)
    try:
        p = DoubaoWorkProvider()
        body = {"model": "kimi-k3.2-flash", "stream": True,
                "messages": [{"role": "user", "content": "hi"}]}
        out = _run_stream(p, body)
        assert "ok" in out
        assert holder.get("account") == acc.uid
    finally:
        ACCOUNT_META.reset(token)


def test_nonstream_forward_records_account_uid_in_metrics_holder(monkeypatch):
    """非流式路径：_collect 在主协程里写入 holder。"""
    acc = _fake_account(uid="1234567890123456")
    _patch_pool(monkeypatch, [acc])
    import buddy_proxy.doubaowork.provider as pm
    monkeypatch.setattr(pm, "make_client", lambda a, **kw: _FakeClient())

    holder: dict = {}
    token = ACCOUNT_META.set(holder)
    try:
        p = DoubaoWorkProvider()
        body = {"model": "deepseek-v4-flash", "stream": False,
                "messages": [{"role": "user", "content": "hi"}]}
        asyncio.run(p.forward(body, "openai"))
        assert holder.get("account") == acc.uid
    finally:
        ACCOUNT_META.reset(token)


def test_account_meta_write_is_noop_without_holder(monkeypatch):
    """直接 forward 的调用方没有 _instrument 预置 holder 时判空跳过，不炸。"""
    acc = _fake_account()
    _patch_pool(monkeypatch, [acc])
    import buddy_proxy.doubaowork.provider as pm
    monkeypatch.setattr(pm, "make_client", lambda a, **kw: _FakeClient())

    token = ACCOUNT_META.set(None)
    try:
        p = DoubaoWorkProvider()
        body = {"model": "kimi-k3.2-flash", "stream": True,
                "messages": [{"role": "user", "content": "hi"}]}
        out = _run_stream(p, body)
        assert "ok" in out
    finally:
        ACCOUNT_META.reset(token)


def test_parse_model_menu_inherits_mode_level_agent_mode():
    """菜单 mode_list 的 agent_mode 按 mode_id 继承到模型条目（Chat=2/Work=1）。"""
    payload = {"data": {"menu_conf_v2": {
        "mode_list": {"item_list": [
            {"mode_id": "1", "agent_mode": 2, "name": "Chat"},
            {"mode_id": "3", "agent_mode": 1, "name": "Work"},
        ]},
        "model_list": {"item_list": [
            {"model_item_key": "person-kimi-k3-2-flash", "item_id": 10001,
             "name": "Kimi K3.2 Flash", "default_mode": "3"},
            {"model_item_key": "auto_tier_balance", "item_id": 10002,
             "name": "自动 · 均衡", "default_mode": "3", "agent_mode": 1},
        ]},
    }}}
    items = parse_model_menu(payload)
    by_key = {it["model_item_key"]: it for it in items}
    assert by_key["person-kimi-k3-2-flash"]["agent_mode"] == "1"
    assert by_key["auto_tier_balance"]["agent_mode"] == "1"


def test_catalog_apply_menu_keeps_agent_mode_and_restore_roundtrip(monkeypatch, tmp_path):
    monkeypatch.setenv("BUDDY_PROXY_STATE_DIR", str(tmp_path))
    catalog.reset()
    try:
        catalog.apply_menu([{
            "model_item_key": "person-kimi-k3-2-flash", "item_id": "10001",
            "name": "Kimi K3.2 Flash", "ratio": "0.08x", "default_mode": "3",
            "agent_mode": "1",
        }])
        spec = catalog.get("kimi-k3.2-flash")
        assert spec and spec.get("agent_mode") == "1"
        snap = catalog.snapshot()
        catalog.reset()
        assert catalog.restore(snap)
        assert catalog.get("kimi-k3.2-flash").get("agent_mode") == "1"
    finally:
        catalog.reset()


def test_build_payload_chat_mode_keeps_model_choice_for_third_party():
    """无会话 Chat 模式（agent_mode=2）请求体：第三方模型 key 三处一致，且不建会话。"""
    payload = protocol.build_payload(protocol.CompletionRequest(
        text="只回复：ok", model_item_key="person-kimi-k3-2-flash", item_id="10001",
        mode_id="3", reasoning_effort=5, agent_mode="2",
        model_extra_params={"memory_profile": "300k_230", "total_window_size": "300000"},
    ))
    opt = payload["option"]
    assert opt["agent_mode"] == 2
    assert opt["message_storage_type"] == 1
    assert opt["need_create_conversation"] is False
    assert payload["client_meta"]["conversation_id"] == ""
    assert opt["model_config"]["model_item_key"] == "person-kimi-k3-2-flash"
    assert opt["aggregate_params"]["model_item_key"] == "person-kimi-k3-2-flash"
    assert opt["conversation_init_ext"]["model_item_key"] == "person-kimi-k3-2-flash"
    assert payload["ext"]["agent_mode"] == "2"
    assert json.loads(payload["ext"]["general_task_param"])["thread_local_message_id"]
