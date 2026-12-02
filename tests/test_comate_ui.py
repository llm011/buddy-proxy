"""Comate 本机 License 管理 API 与面板契约（不访问上游）。"""

from __future__ import annotations

import pathlib
from types import SimpleNamespace

from fastapi.testclient import TestClient

from buddy_proxy.comate import credentials
from buddy_proxy.comate.provider import ComateProvider
from buddy_proxy.web.ui import channels


_STATIC = pathlib.Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"


def _isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("BUDDY_PROXY_ADMIN_OPEN", "1")
    monkeypatch.setenv("BUDDY_COMATE_STATE_DIR", str(tmp_path / "comate"))
    monkeypatch.delenv("COMATE_LICENSE", raising=False)
    monkeypatch.setattr(credentials.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(channels, "get_state", lambda: SimpleNamespace(providers={}))
    return TestClient(channels.app)


def test_account_import_append_delete_never_echoes_license(monkeypatch, tmp_path):
    client = _isolated(monkeypatch, tmp_path)
    first = "license-first-secret"
    second = "license-second-secret"

    empty = client.get("/ui/api/comate/account")
    assert empty.status_code == 200
    assert empty.json()["ready"] is False

    saved = client.post("/ui/api/comate/account", json={"license": first})
    assert saved.status_code == 200, saved.text
    assert saved.json()["ready"] is True
    assert first not in saved.text
    assert len(saved.json()["account_id"]) == 16
    index = (tmp_path / "comate" / "index.json").read_text("utf-8")
    assert first not in index

    replaced = client.post("/ui/api/comate/account", json={"license": second})
    assert replaced.status_code == 200, replaced.text
    assert second not in replaced.text
    assert len(credentials.list_accounts()) == 2, "新账号必须追加而不是删除旧账号"
    assert credentials.discover().license == first
    assert {a["id"] for a in replaced.json()["accounts"]} == {saved.json()["account_id"], replaced.json()["account_id"]}

    deleted = client.request("DELETE", "/ui/api/comate/account",
                             json={"id": replaced.json()["account_id"]})
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["ready"] is True
    assert len(deleted.json()["accounts"]) == 1
    assert credentials.discover().license == first
    assert second not in deleted.text


def test_order_rename_and_targeted_cache_delete(monkeypatch, tmp_path):
    client = _isolated(monkeypatch, tmp_path)
    first = client.post("/ui/api/comate/account", json={"license": "first"}).json()
    second = client.post("/ui/api/comate/account", json={"license": "second"}).json()
    ids = [second["account_id"], first["account_id"]]
    ordered = client.post("/ui/api/comate/accounts/order", json={"ids": ids})
    assert ordered.status_code == 200 and [a["id"] for a in ordered.json()["accounts"]] == ids
    renamed = client.post("/ui/api/comate/accounts/rename", json={"id": ids[0], "alias": "备用账号"})
    assert renamed.status_code == 200 and renamed.json()["accounts"][0]["name"] == "备用账号"

    provider = ComateProvider()
    provider._catalogs = {ids[0]: ({"comate/second": {}}, {"second": {}}, 1.0),
                          ids[1]: ({"comate/first": {}}, {"first": {}}, 1.0)}
    provider._session_scopes = {ids[0]: {"scope-b"}, ids[1]: {"scope-a"}}
    provider.sessions.set("scope-a", object())
    provider.sessions.set("scope-b", object())
    monkeypatch.setattr(channels, "get_state", lambda: SimpleNamespace(providers={"comate": provider}))
    removed = client.request("DELETE", "/ui/api/comate/account", json={"id": ids[0]})
    assert removed.status_code == 200 and list(provider._catalogs) == [ids[1]]
    assert provider.sessions.has("scope-a") and not provider.sessions.has("scope-b")


def test_account_import_rejects_empty_and_bad_delete(monkeypatch, tmp_path):
    client = _isolated(monkeypatch, tmp_path)
    assert client.post("/ui/api/comate/account", json={"license": "  "}).status_code == 400
    assert client.request("DELETE", "/ui/api/comate/account", json={}).status_code == 400
    assert client.request("DELETE", "/ui/api/comate/account",
                          json={"id": "missing"}).status_code == 404


def test_panel_is_explicit_import_not_fake_oauth():
    js = (_STATIC / "benefits_comate.js").read_text("utf-8")
    html = (_STATIC / "index.html").read_text("utf-8")
    main = (_STATIC / "benefits.js").read_text("utf-8")
    assert 'id="comate-license"' in js
    assert 'type="password"' in js
    assert "这里不是网页登录" in js
    assert "官方 Comate / Zulu CLI" in js
    assert "renderComatePanel();" in main
    assert "'dumate', 'comate'" in main
    assert '<script src="/ui/benefits_comate.js"></script>' in html
    # 输入值只能读自密码框并交给本机 API，不能拼进面板 HTML 或日志。
    assert "input.value = '';" in js
    assert "console.log" not in js
    assert "'/ui/api/comate/account'" in js
    assert "q.account_id === a.id" in js and "st.accounts.length === 1" in js
