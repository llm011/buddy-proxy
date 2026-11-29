from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx

from buddy_proxy.core.account_store import AccountStore
from buddy_proxy.inkstone import credentials, login


def _jwt(uid: str, exp: int = 2_000_000_000) -> str:
    payload = base64.urlsafe_b64encode(
        json.dumps({"jti": uid, "exp": exp}).encode()
    ).decode().rstrip("=")
    return f"header.{payload}.signature"


def test_callback_code_only_accepts_official_redirect():
    code = "uaa::code::abc"
    url = login.build_sso_login_url()
    assert "clientId=dagw07mkg1bazlxzoy31" in url
    assert login.read_callback_code(f"https://discovery.intern-ai.org.cn/?code={code}") == code
    assert login.read_callback_code(f"https://example.com/?code={code}") == ""
    assert login.read_callback_code(f"https://discovery.intern-ai.org.cn/other?code={code}") == ""
    assert login.read_callback_code("https://discovery.intern-ai.org.cn/?code=not-uaa") == ""


def test_exchange_code_saves_accounts_without_desktop(monkeypatch, tmp_path):
    store = AccountStore(label="inkstone-test", state_dir_fn=lambda: tmp_path)
    monkeypatch.setattr(login, "_STORE", store)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/users/auth"):
            code = json.loads(request.content)["code"]
            uid = "100" if code == "first" else "200"
            return httpx.Response(200, json={"code": 0, "data": {"token": _jwt(uid)}})
        token = request.headers["Authorization"].removeprefix("Bearer ")
        uid = credentials._decode_jwt_claims(token)["jti"]
        return httpx.Response(200, json={"code": 0, "data": {
            "ssoUid": uid, "username": f"user-{uid}", "nickname": f"账号-{uid}",
        }})

    real_client = login.httpx.Client
    monkeypatch.setattr(login.httpx, "Client",
                        lambda **kwargs: real_client(transport=httpx.MockTransport(handler)))
    assert login.exchange_code("first") == {"id": "100", "label": "账号-100", "priority": 0}
    assert login.exchange_code("second")["id"] == "200"
    assert login.exchange_code("first")["priority"] == 0

    assert [entry["id"] for entry in store.list_entries()] == ["100", "200"]
    saved = store.load_cred("100")
    assert saved["credential"]["user"]["nickname"] == "账号-100"
    assert saved["credential"]["expiresAtMs"] == 2_000_000_000_000


def test_browser_closes_before_exchange_and_retries_network(monkeypatch, tmp_path):
    import contextlib
    events = []

    class Process:
        def poll(self):
            return None

        def terminate(self):
            events.append("closed")

        def wait(self, timeout):
            return 0

    pages = [{"type": "page", "url": "https://sso.openxlab.org.cn/login"}]
    attempts = 0

    def exchange(code):
        nonlocal attempts
        assert events == ["closed"]
        attempts += 1
        if attempts < 2:
            raise credentials.AuthError("临时网络错误")
        return {"id": "100", "label": "账号-100", "priority": 0}

    monkeypatch.setattr(login, "_chrome_binary", lambda: "/chrome")
    monkeypatch.setattr(login, "_free_port", lambda: 9331)
    monkeypatch.setattr(login.tempfile, "TemporaryDirectory",
                        lambda **kw: contextlib.nullcontext(str(tmp_path)))
    monkeypatch.setattr(login.subprocess, "Popen", lambda *a, **kw: Process())
    monkeypatch.setattr(login, "_login_target", lambda port: pages[0])
    monkeypatch.setattr(login, "_targets", lambda port: [
        {"type": "page", "url": "https://discovery.intern-ai.org.cn/?code=uaa::code::ok"},
    ])
    monkeypatch.setattr(login, "exchange_code", exchange)
    monkeypatch.setattr(login.time, "sleep", lambda _: None)
    assert login.login_with_browser()["id"] == "100"
    assert attempts == 2


def test_login_error_does_not_fall_back_to_automatic_browser(monkeypatch, capsys):
    from buddy_proxy.auth import login as auth_login

    monkeypatch.setattr(
        "buddy_proxy.inkstone.login.login_with_browser",
        lambda *args: (_ for _ in ()).throw(credentials.AuthError("用户取消")),
    )
    monkeypatch.setattr(auth_login.sys.stdin, "isatty", lambda: False)
    assert auth_login._login_inkstone(open_browser=True) == 1
    assert "用户取消" in capsys.readouterr().err


def test_login_api_reloads_accounts_only_after_explicit_request(monkeypatch):
    from fastapi.testclient import TestClient
    from buddy_proxy.web.ui import channels

    monkeypatch.setattr(
        "buddy_proxy.inkstone.login.login_with_browser",
        lambda: {"id": "100", "label": "账号-100", "priority": 0},
    )
    monkeypatch.setattr(channels, "_inkstone_reload_accounts",
                        lambda: {"enabled": True, "accounts": [{"id": "100"}]})
    response = TestClient(channels.app).post("/ui/api/inkstone/accounts/login", json={})
    assert response.status_code == 200
    assert response.json()["account"]["id"] == "100"
    assert response.json()["accounts"] == [{"id": "100"}]


def test_login_api_returns_actionable_error(monkeypatch):
    from fastapi.testclient import TestClient
    from buddy_proxy.web.ui import channels

    def cancelled():
        raise credentials.AuthError("浏览器已关闭，登录未完成")

    monkeypatch.setattr("buddy_proxy.inkstone.login.login_with_browser", cancelled)
    response = TestClient(channels.app).post("/ui/api/inkstone/accounts/login", json={})
    assert response.status_code == 400
    assert "浏览器已关闭" in response.text


def test_account_panel_has_explicit_login_entry():
    source = (Path(__file__).parent.parent /
              "src/buddy_proxy/web/static/benefits_inkstone.js").read_text()
    assert "onclick=\"inkstoneBrowserLogin()\"" in source
    assert "/ui/api/inkstone/accounts/login" in source
    assert "过期后需你主动重新登录" in credentials._STEPS
