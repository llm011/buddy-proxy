"""豆包工作纯 HTTP 渠道：client 单测（全是假响应，不触网）。"""

from __future__ import annotations

import io
import json
import urllib.error

import pytest

from buddy_proxy.doubaowork import client as client_mod
from buddy_proxy.doubaowork import credentials


@pytest.fixture(autouse=True)
def _state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("BUDDY_PROXY_STATE_DIR", str(tmp_path))
    yield tmp_path


def _account(uid="u1", sid="sid-1"):
    return credentials.Account(
        uid=uid, sessionid=sid, sessionid_ss=sid, device_id="1234567890123456",
        expires_at=1e12, imported_at=1.0,
    )


class _FakeResp:
    def __init__(self, body=b"", headers=None, status=200, json_body=False, events=None):
        self.status = status
        self.headers = headers or ({"content-type": "application/json"} if json_body else {"content-type": "text/event-stream"})
        self._lines = events or []
        self._body = body
        self.closed = False

    def readline(self):
        if self._lines:
            return self._lines.pop(0)
        return b""

    def read(self):
        return self._body

    def close(self):
        self.closed = True


def _sse(event, data):
    return f"id: 0\nevent: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")


def test_classify_error_login_required():
    for status, code, msg in (
        (401, "", ""),
        (200, "710012001", ""),
        (200, "", "登录已过期，请重新登录"),
        (200, "", "login invalid"),
    ):
        kind, retryable = client_mod._classify_error(status, code, msg)
        assert kind == "login_required", (status, code, msg)
        assert retryable is False


def test_classify_error_rate_limited_and_risk():
    assert client_mod._classify_error(429, "", "")[0] == "rate_limited"
    assert client_mod._classify_error(200, "710022004", "")[0] == "rate_limited"
    assert client_mod._classify_error(200, "", "当前服务访问频繁，请稍后重试")[0] == "rate_limited"
    assert client_mod._classify_error(200, "", "请完成验证码")[0] == "risk_control"


def test_classify_error_http_and_permission():
    assert client_mod._classify_error(403, "", "")[0] == "permission_denied"
    kind, retryable = client_mod._classify_error(503, "", "")
    assert kind == "http" and retryable is True


def test_login_expired_headers():
    assert client_mod._is_login_expired_headers({"x-tt-flow-login": "0"}) is True
    assert client_mod._is_login_expired_headers({"x-tt-agw-login": "0"}) is True
    assert client_mod._is_login_expired_headers({"x-tt-flow-login": "1"}) is False
    assert client_mod._is_login_expired_headers({}) is False


def test_headers_include_cookie_and_ua():
    acc = credentials.Account(uid="u", sessionid="sid", extra={"ttwid": "tw"})
    c = client_mod.make_client(acc)
    h = c.headers()
    assert h["user-agent"].endswith("DoubaoCli/2.41.1")
    assert "sessionid=sid" in h["cookie"]
    assert "ttwid=tw" in h["cookie"]
    assert h["agw-js-conv"] == "str"


def test_query_has_device_fingerprint_and_chat_tz():
    acc = credentials.Account(uid="u", sessionid="sid", device_id="987")
    c = client_mod.make_client(acc)
    chat_q = c._query(for_chat=True)
    assert "device_id=987" in chat_q and "fp=verify_987" in chat_q and "tz_name=" in chat_q
    list_q = c._query(for_chat=False)
    assert "tz_name" not in list_q and "fp=verify_987" in list_q


def test_chat_collect_parses_chunks(monkeypatch):
    acc = _account()
    c = client_mod.make_client(acc)
    events = [
        _sse("SSE_ACK", {"ack_client_meta": {"conversation_id": "3846", "section_id": "s1"}}),
        _sse("CHUNK_DELTA", {"text": "你"}),
        _sse("CHUNK_DELTA", {"text": "好"}),
        _sse("SSE_REPLY_END", {"end_type": 3}),
    ]
    resp = _FakeResp(events=events)
    monkeypatch.setattr(c, "open_completion", lambda payload: resp)
    result = c.chat_collect(text="hi", model_item_key="5", item_id="5")
    assert result["text"] == "你好"
    assert result["end_type"] == 3
    assert resp.closed is True
    # 本地估算 usage（上游 SSE 不返回 usage）
    assert result["usage"]["prompt_tokens"] > 0
    assert result["usage"]["completion_tokens"] > 0


def test_chat_collect_normalizes_zero_conversation_id(monkeypatch):
    """message_storage_type=1 时上游 ack 回 conversation_id="0" → 归一化成 ""。"""
    acc = _account()
    c = client_mod.make_client(acc)
    events = [
        _sse("SSE_ACK", {"ack_client_meta": {"conversation_id": "0"}}),
        _sse("CHUNK_DELTA", {"text": "好"}),
        _sse("SSE_REPLY_END", {"end_type": 3}),
    ]
    monkeypatch.setattr(c, "open_completion", lambda payload: _FakeResp(events=events))
    result = c.chat_collect(text="hi", model_item_key="5")
    assert result["conversation_id"] == ""


def test_build_request_ignores_conversation_id_and_sets_ephemeral_flags():
    acc = _account()
    c = client_mod.make_client(acc)
    payload = c.build_request(
        text="hi", model_item_key="5", conversation_id="38462334779429122",
    )
    assert payload["option"]["message_storage_type"] == 1
    assert payload["option"]["need_create_conversation"] is False
    assert payload["client_meta"]["conversation_id"] == ""


def test_chat_collect_non_sse_json_login_error(monkeypatch):
    acc = _account()
    c = client_mod.make_client(acc)
    body = json.dumps({"code": 710012001, "msg": "登录已过期", "message": "login invalid"}).encode()
    resp = _FakeResp(body=body, json_body=True)
    monkeypatch.setattr(c, "open_completion", lambda payload: resp)

    def _raise(*a, **k):
        return _FakeResp(body=body, json_body=True)
    monkeypatch.setattr(c, "open_completion", lambda payload: _raise())
    with pytest.raises(client_mod.DoubaoWorkError) as ei:
        c.chat_collect(text="hi", model_item_key="5")
    assert ei.value.kind == "login_required"


def test_iter_events_stops_at_reply_finish(monkeypatch):
    acc = _account()
    c = client_mod.make_client(acc)
    events = [
        _sse("CHUNK_DELTA", {"text": "好"}),
        _sse("SSE_REPLY_END", {"end_type": 3}),
        # 之后还有心跳：end_type=3 后应立即结束，不再等 EOF
        _sse("SSE_HEARTBEAT", {}),
    ]
    resp = _FakeResp(events=events)
    got = list(c.iter_events(resp))
    names = [e.name for e in got]
    assert names == ["CHUNK_DELTA", "SSE_REPLY_END"]
    assert resp.closed is True


def test_iter_events_raises_on_stream_error():
    acc = _account()
    c = client_mod.make_client(acc)
    events = [_sse("STREAM_ERROR", {"error_code": 710012001, "error_msg": "登录已过期"})]
    resp = _FakeResp(events=events)
    with pytest.raises(client_mod.DoubaoWorkError) as ei:
        list(c.iter_events(resp))
    assert ei.value.kind == "login_required"


def test_open_completion_login_header_raises(monkeypatch):
    acc = _account()
    c = client_mod.make_client(acc)

    class _Resp(_FakeResp):
        def __init__(self):
            super().__init__(headers={"content-type": "text/event-stream", "x-tt-flow-login": "0"})

    monkeypatch.setattr(c, "_open", lambda *a, **k: _Resp())
    with pytest.raises(client_mod.DoubaoWorkError) as ei:
        c.open_completion({})
    assert ei.value.kind == "login_required"


def test_open_http_error_maps_to_login_required(monkeypatch):
    acc = _account()
    c = client_mod.make_client(acc)

    def _urlopen(req, timeout=0):
        raise urllib.error.HTTPError(
            req.full_url, 401, "unauth", {"x-tt-flow-login": "0"},
            io.BytesIO(b'{"code":710012001,"msg":"expired"}'),
        )
    monkeypatch.setattr(client_mod.urllib.request, "urlopen", _urlopen)
    with pytest.raises(client_mod.DoubaoWorkError) as ei:
        c.open_completion({})
    assert ei.value.kind == "login_required"


def test_fetch_brief_list_parses_and_rejects_business_error(monkeypatch):
    acc = _account()
    c = client_mod.make_client(acc)
    ok = _FakeResp(body=json.dumps({"code": 0, "data": {"entry_list": []}}).encode(), json_body=True)
    monkeypatch.setattr(c, "_open", lambda *a, **k: ok)
    assert c.fetch_brief_list()["code"] == 0

    bad = _FakeResp(body=json.dumps({"code": 710012001, "msg": "登录已过期"}).encode(), json_body=True)
    monkeypatch.setattr(c, "_open", lambda *a, **k: bad)
    with pytest.raises(client_mod.DoubaoWorkError) as ei:
        c.fetch_brief_list()
    assert ei.value.kind == "login_required"


def test_fetch_model_menu_uses_desktop_aid_and_parses(monkeypatch):
    """mode_model/menu 必须带 aid=1044603（才返回带倍率的 23 项菜单），纯 HTTP。"""
    acc = _account()
    c = client_mod.make_client(acc)
    seen = {}

    def _fake_open(path, payload, *, for_chat=True, accept="", query=None):
        seen["path"] = path
        seen["payload"] = payload
        seen["query"] = query or ""
        seen["for_chat"] = for_chat
        return _FakeResp(body=json.dumps({"code": 0, "data": {"menu_conf_v2": {}}}).encode(), json_body=True)

    monkeypatch.setattr(c, "_open", _fake_open)
    c.fetch_model_menu()
    assert seen["path"] == "/alice/slot/mode_model/menu"
    assert seen["payload"] == {"page_scene": "web_conversation"}
    assert "aid=1044603" in seen["query"]
    assert "real_aid=1072024" in seen["query"] or "real_aid=1044603" in seen["query"]
    assert "device_id=1234567890123456" in seen["query"]


def test_fetch_model_menu_rejects_business_error(monkeypatch):
    acc = _account()
    c = client_mod.make_client(acc)
    bad = _FakeResp(body=json.dumps({"code": 710012001, "msg": "登录已过期"}).encode(), json_body=True)
    monkeypatch.setattr(c, "_open", lambda *a, **k: bad)
    with pytest.raises(client_mod.DoubaoWorkError) as ei:
        c.fetch_model_menu()
    assert ei.value.kind == "login_required"


def test_candidates_skips_disabled_and_cooling():
    credentials.save_account(credentials.Account(uid="u1", sessionid="s", imported_at=1))
    credentials.save_account(credentials.Account(uid="u2", sessionid="s", imported_at=2))
    assert [a.uid for a in client_mod.candidates()] == ["u1", "u2"]
    credentials.mark_disabled("u1", "login_required")
    assert [a.uid for a in client_mod.candidates()] == ["u2"]
    credentials.mark_cooldown("u2", 60)
    assert client_mod.candidates() == []
