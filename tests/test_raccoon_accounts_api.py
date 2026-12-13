"""解除冷却接口：默认必须先探上游，仍被封的不能清。"""
import json
import pytest
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def isolate_cooldowns(monkeypatch):
    from buddy_proxy.raccoon import failover
    monkeypatch.setattr(failover._tracker, "snapshot", lambda: {})


@pytest.fixture()
def client(monkeypatch):
    from buddy_proxy.web.app import create_app  # type: ignore

    return TestClient(create_app())


def test_clear_cooldown_refuses_when_upstream_still_blocked(monkeypatch):
    """上游仍判 200109 时不清冷却——清了会立刻重试，等于把封禁续上。"""
    from buddy_proxy.web.ui import channels as ch
    from buddy_proxy.web.ui.channels import raccoon as _raccoon_mod

    monkeypatch.setattr(ch, "_ensure_local", lambda *a, **k: None)
    monkeypatch.setattr(_raccoon_mod, "_raccoon_probe_state", lambda aid: "200109")

    from buddy_proxy.raccoon import credentials as creds
    from buddy_proxy.raccoon import failover

    class _A:
        id = "acct-1"
        alias = ""
        name = "一号"

    monkeypatch.setattr(creds, "list_accounts", lambda: [_A()])
    marked = []
    monkeypatch.setattr(failover, "mark_cooldown",
                        lambda aid, **kw: marked.append((aid, kw["client_blocked"])))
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
    assert marked == [("acct-1", True)]
    assert out["cleared"] == []
    assert out["still_blocked"] == [{"id": "acct-1", "state": "200109"}]
    assert cleared == [], "上游仍封时绝不能真的清"


def test_clear_cooldown_clears_when_upstream_ok(monkeypatch):
    """上游实测 200 时必须真的清掉——这才是用户要的功能。"""
    from buddy_proxy.web.ui import channels as ch
    from buddy_proxy.web.ui.channels import raccoon as _raccoon_mod
    from buddy_proxy.raccoon import credentials as creds
    from buddy_proxy.raccoon import failover
    import asyncio, json
    from starlette.requests import Request

    monkeypatch.setattr(ch, "_ensure_local", lambda *a, **k: None)
    monkeypatch.setattr(_raccoon_mod, "_raccoon_probe_state", lambda aid: "ok")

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
    from buddy_proxy.web.ui.channels import raccoon as _raccoon_mod
    from buddy_proxy.raccoon import credentials as creds
    from buddy_proxy.raccoon import failover
    import asyncio, json
    from starlette.requests import Request

    monkeypatch.setattr(ch, "_ensure_local", lambda *a, **k: None)

    def _boom(aid):
        raise AssertionError("verify=false 时不应探测上游")

    monkeypatch.setattr(_raccoon_mod, "_raccoon_probe_state", _boom)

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


def test_change_password_returns_new_password_once(monkeypatch):
    """改密成功必须带 password_changed.new_password——前端要展示一次给用户。"""
    from buddy_proxy.web.ui import channels as ch
    from buddy_proxy.web.ui.channels import raccoon as _raccoon_mod
    from buddy_proxy.raccoon import login as raccoon_login
    from buddy_proxy.raccoon import failover
    import asyncio, json
    from starlette.requests import Request

    monkeypatch.setattr(ch, "_ensure_local", lambda *a, **k: None)
    monkeypatch.setattr(
        raccoon_login, "change_password",
        lambda aid, pw="": {"password": "XhNewRandom123", "cred": {}},
    )
    monkeypatch.setattr(failover, "accounts_status", lambda: {"accounts": []})

    req = Request({"type": "http", "app": None, "headers": [],
                   "method": "POST", "path": "/x", "query_string": b""})
    req._body = json.dumps({"id": "acct-1", "new_password": ""}).encode()
    out = asyncio.run(ch.ui_raccoon_accounts_change_password(req))
    assert out["password_changed"] == {"id": "acct-1", "new_password": "XhNewRandom123"}
    assert "accounts" in out


def test_change_password_auth_error_becomes_400(monkeypatch):
    """上游拒绝改密（旧密码不对等）时返回 400 + 明文，不要 500。"""
    from buddy_proxy.web.ui import channels as ch
    from buddy_proxy.web.ui.channels import raccoon as _raccoon_mod
    from buddy_proxy.raccoon import login as raccoon_login
    import asyncio, json
    from starlette.requests import Request
    from fastapi import HTTPException

    monkeypatch.setattr(ch, "_ensure_local", lambda *a, **k: None)

    def _raise(aid, pw=""):
        raise raccoon_login.AuthError("旧密码不对")

    monkeypatch.setattr(raccoon_login, "change_password", _raise)

    req = Request({"type": "http", "app": None, "headers": [],
                   "method": "POST", "path": "/x", "query_string": b""})
    req._body = json.dumps({"id": "acct-1", "new_password": ""}).encode()
    with pytest.raises(HTTPException) as ei:
        asyncio.run(ch.ui_raccoon_accounts_change_password(req))
    assert ei.value.status_code == 400


@pytest.mark.parametrize("response", [
    {"code": "OK", "data": {"access_token_revoked": True}},
    {"code": "OK"},
    {"code": "DENIED"},
])
def test_change_password_relogin_failure_carries_new_password(monkeypatch, response):
    """改密成功但重登失败时，AuthError 必须带新密码明文——这是用户的救急通道。

    上游改密后所有会话被吊销，密码又改了；如果这时新密码随异常一起丢，
    用户就只能走短信/微信救号。这条路径一旦改坏就是丢号事故，单独护住。
    """
    from buddy_proxy.raccoon import login as raccoon_login
    from buddy_proxy.raccoon import credentials as creds

    # 假凭据：旧密码 seal 后能解开
    monkeypatch.setattr(creds, "load_account_cred", lambda aid: {
        "access_token": "t.old",
        "phone": "13800000000",
        "password": raccoon_login.seal_password("OldPass123"),
        "password_enc": raccoon_login._SEAL_FORMAT,
        "uid": "u-1",
    })

    # HTTP 200 不一定是业务成功
    class _FakeResp:
        status_code = 200
        headers = {"content-type": "application/json"}
        def json(self):
            return response

    class _FakeClient:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def put(self, url, json=None, headers=None): return _FakeResp()

    monkeypatch.setattr(raccoon_login, "_client", lambda: _FakeClient())

    saved = []
    monkeypatch.setattr(raccoon_login, "save_account_cred", lambda c: saved.append(c.copy()))
    # 假重登：永远失败
    def _relogin_fails(phone, pw):
        assert len(saved) == 1
        assert saved[0]["password"] != pw
        assert raccoon_login.unseal_password(saved[0]["password"]) == pw
        assert not creds.access_token_valid(saved[0])
        raise raccoon_login.AuthError("模拟：上游抽风")
    monkeypatch.setattr(raccoon_login, "login_with_password", _relogin_fails)

    with pytest.raises(raccoon_login.AuthError) as ei:
        raccoon_login.change_password("u-1", "XhNewRandomXyz9")
    if response["code"] == "DENIED":
        assert not saved
        assert "XhNewRandomXyz9" not in str(ei.value)
        return
    # 关键断言：新密码必须出现在错误消息里
    assert "XhNewRandomXyz9" in str(ei.value)
    assert "密码已改为新值" in str(ei.value)
