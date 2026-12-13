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
    monkeypatch.setattr(failover, "cooldown_left", lambda aid: (3600.0, "risk_control"))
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


@pytest.mark.parametrize("kind", ["risk_control", "client_blocked"])
def test_clear_cooldown_verify_false_skips_probe(monkeypatch, kind):
    """verify=false 不探测，也不能清除 200109。"""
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
    monkeypatch.setattr(failover, "cooldown_left", lambda aid: (3600.0, kind))
    monkeypatch.setattr(failover, "clear_cooldown", lambda aid: cleared.append(aid))
    monkeypatch.setattr(failover, "accounts_status", lambda: {"accounts": []})

    req = Request({"type": "http", "app": None, "headers": [],
                   "method": "POST", "path": "/x", "query_string": b""})
    req._body = json.dumps({"id": "acct-1", "verify": False}).encode()
    out = asyncio.run(ch.ui_raccoon_accounts_clear_cooldown(req))
    assert out["cleared"] == cleared == ([] if kind == "client_blocked" else ["acct-1"])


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


def _order_request(ids):
    import asyncio
    from starlette.requests import Request

    req = Request({"type": "http", "app": None, "headers": [],
                   "method": "POST", "path": "/x",
                   "query_string": b""})
    req._body = json.dumps({"ids": ids}).encode()
    return req


def test_order_response_carries_fresh_quota_snapshot(monkeypatch):
    """重排响应必须带回**重查后**的额度快照（``quota``）。

    面板卡片的顺序和「小浣熊 #N」都来自额度快照。只返回账号状态时前端重绘
    读到的还是旧快照，表现就是「toast 说调整了，位置没动」（2026-12-14 实报）。
    这里锁住：作废缓存 → 重查 → 快照随响应返回，三者缺一即红。
    """
    import asyncio

    from buddy_proxy.web.ui import channels as ch
    monkeypatch.setattr(ch, "_ensure_local", lambda *a, **k: None)

    from buddy_proxy.raccoon import credentials as creds
    from buddy_proxy.raccoon import failover

    monkeypatch.setattr(creds, "reorder_accounts",
                        lambda ids: [type("A", (), {"id": i})() for i in ids])
    monkeypatch.setattr(failover, "accounts_status",
                        lambda: {"accounts": [{"id": "b"}, {"id": "a"}]})

    events = []

    class _Manager:
        def invalidate_quota(self, pid):
            events.append(("invalidate", pid))

        async def snapshot(self, disabled):
            events.append(("snapshot", disabled))
            return {"providers": [
                {"id": "other", "quota": {"supported": False}},
                {"id": "raccoon", "quota": {"supported": True, "items": [
                    {"label": "小浣熊 #1 · 每日积分剩余", "remaining": 10}]}},
            ]}

    state = type("S", (), {"benefits": _Manager(), "disabled_providers": {"x"}})()
    monkeypatch.setattr(ch, "get_state", lambda: state)  # helpers 延迟取 channels.get_state

    out = asyncio.run(ch.ui_raccoon_accounts_order(_order_request(["b", "a"])))

    # 作废可能出现两次（路由内显式一次、helper 里一次，都是删同一批键，幂等）；
    # 契约是「重查发生在作废之后」，别把次数钉死。
    assert events[-1] == ("snapshot", {"x"}), \
        f"必须先作废再重查（只作废不重查=前端拿到旧快照）: {events}"
    assert all(e[0] == "invalidate" for e in events[:-1]), events
    assert out["accounts"] == [{"id": "b"}, {"id": "a"}], "账号状态照常返回"
    assert out["quota"]["id"] == "raccoon", "只带本通道的快照"
    assert out["quota"]["quota"]["items"][0]["label"].startswith("小浣熊 #1")


def test_order_still_succeeds_when_quota_refresh_fails(monkeypatch):
    """额度重查失败不能把「已经成功的重排」变成 500。"""
    import asyncio

    from buddy_proxy.web.ui import channels as ch

    monkeypatch.setattr(ch, "_ensure_local", lambda *a, **k: None)

    from buddy_proxy.raccoon import credentials as creds
    from buddy_proxy.raccoon import failover

    monkeypatch.setattr(creds, "reorder_accounts", lambda ids: [])
    monkeypatch.setattr(failover, "accounts_status", lambda: {"accounts": [{"id": "b"}]})

    out = asyncio.run(ch.ui_raccoon_accounts_order(_order_request(["b"])))
    assert out == {"accounts": [{"id": "b"}]}, "拿不到额度就不带 quota 字段"
