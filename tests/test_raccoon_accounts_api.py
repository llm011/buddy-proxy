"""解除冷却接口：默认必须先探上游，仍被封的不能清。"""
import json
import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    from buddy_proxy.web.app import create_app  # type: ignore

    return TestClient(create_app())


def test_clear_cooldown_refuses_when_upstream_still_blocked(monkeypatch):
    """上游仍判 200109 时不清冷却——清了会立刻重试，等于把封禁续上。"""
    from buddy_proxy.web.ui import channels as ch

    monkeypatch.setattr(ch, "_ensure_local", lambda *a, **k: None)
    monkeypatch.setattr(ch, "_raccoon_probe_state", lambda aid: "200109")

    from buddy_proxy.raccoon import credentials as creds
    from buddy_proxy.raccoon import failover

    class _A:
        id = "acct-1"
        alias = ""
        name = "一号"

    monkeypatch.setattr(creds, "list_accounts", lambda: [_A()])
    cleared = []
    monkeypatch.setattr(failover, "cooldown_left", lambda aid: (3600.0, "client_blocked"))
    monkeypatch.setattr(failover, "clear_cooldown", lambda aid: cleared.append(aid))
    monkeypatch.setattr(failover, "accounts_status", lambda: {"accounts": []})

    import asyncio
    from starlette.requests import Request

    req = Request({"type": "http", "app": None, "headers": [],
                   "method": "POST", "path": "/x",
                   "query_string": b""})
    async def _body():
        return json.dumps({"id": "acct-1"}).encode()
    req._body = json.dumps({"id": "acct-1"}).encode()
    out = asyncio.run(ch.ui_raccoon_accounts_clear_cooldown(req))
    assert out["cleared"] == []
    assert out["still_blocked"] == [{"id": "acct-1", "state": "200109"}]
    assert cleared == [], "上游仍封时绝不能真的清"


def test_clear_cooldown_clears_when_upstream_ok(monkeypatch):
    """上游实测 200 时必须真的清掉——这才是用户要的功能。"""
    from buddy_proxy.web.ui import channels as ch
    from buddy_proxy.raccoon import credentials as creds
    from buddy_proxy.raccoon import failover
    import asyncio, json
    from starlette.requests import Request

    monkeypatch.setattr(ch, "_ensure_local", lambda *a, **k: None)
    monkeypatch.setattr(ch, "_raccoon_probe_state", lambda aid: "ok")

    class _A:
        id = "acct-1"
        alias = ""
        name = "一号"

    monkeypatch.setattr(creds, "list_accounts", lambda: [_A()])
    cleared = []
    monkeypatch.setattr(failover, "cooldown_left", lambda aid: (3600.0, "risk_control"))
    monkeypatch.setattr(failover, "clear_cooldown", lambda aid: cleared.append(aid))
    monkeypatch.setattr(failover, "accounts_status", lambda: {"accounts": []})

    req = Request({"type": "http", "app": None, "headers": [],
                   "method": "POST", "path": "/x", "query_string": b""})
    req._body = json.dumps({"id": "acct-1"}).encode()
    out = asyncio.run(ch.ui_raccoon_accounts_clear_cooldown(req))
    assert out["cleared"] == ["acct-1"]
    assert out["still_blocked"] == []
    assert cleared == ["acct-1"]


def test_clear_cooldown_verify_false_skips_probe(monkeypatch):
    """verify=false 是排障逃生口：不探测，无条件清。"""
    from buddy_proxy.web.ui import channels as ch
    from buddy_proxy.raccoon import credentials as creds
    from buddy_proxy.raccoon import failover
    import asyncio, json
    from starlette.requests import Request

    monkeypatch.setattr(ch, "_ensure_local", lambda *a, **k: None)

    def _boom(aid):
        raise AssertionError("verify=false 时不应探测上游")

    monkeypatch.setattr(ch, "_raccoon_probe_state", _boom)

    class _A:
        id = "acct-1"
        alias = ""
        name = "一号"

    monkeypatch.setattr(creds, "list_accounts", lambda: [_A()])
    cleared = []
    monkeypatch.setattr(failover, "cooldown_left", lambda aid: (3600.0, "risk_control"))
    monkeypatch.setattr(failover, "clear_cooldown", lambda aid: cleared.append(aid))
    monkeypatch.setattr(failover, "accounts_status", lambda: {"accounts": []})

    req = Request({"type": "http", "app": None, "headers": [],
                   "method": "POST", "path": "/x", "query_string": b""})
    req._body = json.dumps({"id": "acct-1", "verify": False}).encode()
    out = asyncio.run(ch.ui_raccoon_accounts_clear_cooldown(req))
    assert out["cleared"] == ["acct-1"]
