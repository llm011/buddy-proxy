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


def test_account_import_replace_delete_never_echoes_license(monkeypatch, tmp_path):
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
    assert len(credentials.list_accounts()) == 1, "单账号导入必须支持换号而不是撞 max_accounts"
    assert credentials.discover().license == second

    deleted = client.request("DELETE", "/ui/api/comate/account",
                             json={"id": replaced.json()["account_id"]})
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["ready"] is False
    assert second not in deleted.text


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
