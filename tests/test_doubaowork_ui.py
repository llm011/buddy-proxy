"""豆包工作纯 HTTP 渠道：管理 UI 接口与前端面板契约测试。"""

from __future__ import annotations

import json
import pathlib

import pytest
from fastapi.testclient import TestClient

from buddy_proxy.doubaowork import credentials
from buddy_proxy.core.state import app
from buddy_proxy.web.ui import channels


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("BUDDY_PROXY_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(channels, "_ensure_local", lambda request: None)
    yield


_STATIC = pathlib.Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"


def _client():
    return TestClient(app)


def test_doubaowork_accounts_get_masks_cookie():
    credentials.save_account(credentials.Account(
        uid="2490874153145003", sessionid="secret-sid", imported_at=1.0,
        expires_at=1e12, extra={"ttwid": "tw"},
    ))
    r = _client().get("/ui/api/doubaowork/accounts")
    assert r.status_code == 200
    body = r.json()
    assert body["enabled"] is True and body["usable"] == 1
    acct = body["accounts"][0]
    assert acct["id"] == "2490874153145003"
    assert acct["name"].endswith("145003")
    assert acct["status"] == "ok"
    assert "secret-sid" not in json.dumps(body)


def test_doubaowork_accounts_import_and_delete_roundtrip():
    c = _client()
    r = c.post("/ui/api/doubaowork/accounts/import", json={
        "cookie": "sessionid=abc; ttwid=tw", "uid": "uid-import",
    })
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert credentials.load_account("uid-import") is not None
    r = c.post("/ui/api/doubaowork/accounts/delete", json={"id": "uid-import"})
    assert r.status_code == 200
    assert credentials.load_account("uid-import") is None
    r = c.post("/ui/api/doubaowork/accounts/delete", json={"id": "uid-import"})
    assert r.status_code == 404


def test_doubaowork_import_requires_cookie():
    r = _client().post("/ui/api/doubaowork/accounts/import", json={"cookie": ""})
    assert r.status_code == 400


def test_account_manager_includes_doubaowork_channel():
    credentials.save_account(credentials.Account(uid="u-1", sessionid="s", imported_at=1.0))
    r = _client().get("/ui/api/accounts")
    assert r.status_code == 200
    chans = {ch["id"]: ch for ch in r.json()["channels"]}
    assert "doubaowork" in chans
    ch = chans["doubaowork"]
    assert ch["name"] == "豆包工作"
    assert ch["accounts"] and ch["accounts"][0]["id"] == "u-1"


def test_index_has_doubaowork_panel_and_script():
    html = (_STATIC / "index.html").read_text(encoding="utf-8")
    assert 'id="doubaowork-panel"' in html
    assert "benefits_doubaowork.js" in html


def test_benefits_js_renders_doubaowork_panel():
    js = (_STATIC / "benefits.js").read_text(encoding="utf-8")
    assert "renderDoubaoWorkPanel" in js
    assert "'doubaowork'" in js


def test_panel_js_calls_doubaowork_endpoints():
    js = (_STATIC / "benefits_doubaowork.js").read_text(encoding="utf-8")
    assert "/ui/api/doubaowork/accounts" in js
    assert "/ui/api/doubaowork/accounts/import-local" in js
    assert "/ui/api/doubaowork/accounts/import" in js
    assert "/ui/api/doubaowork/accounts/delete" in js
    assert "renderDoubaoWorkPanel" in js


def test_ui_format_has_doubaowork_color():
    js = (_STATIC / "ui_format.js").read_text(encoding="utf-8")
    assert "doubaowork" in js


def test_model_page_enumerates_doubaowork_and_renamed_doubao():
    """模型页：doubaowork「豆包工作」可刷新；老 doubao 显示「豆包工作CDP」且 id 不变。"""
    import time
    import types
    from unittest import mock

    import buddy_proxy.web.ui  # noqa: F401 - 注册路由
    from buddy_proxy.core import state as st
    from buddy_proxy.doubao.provider import DoubaoProvider
    from buddy_proxy.doubaowork.provider import DoubaoWorkProvider

    monkeypatch_state = types.SimpleNamespace(
        client=mock.MagicMock(), providers={"doubaowork": DoubaoWorkProvider(), "doubao": DoubaoProvider()},
        mock_dir=None, started_at=time.time(), enable_desensitize=False, enable_optimize_context=False,
        verbose_llm=False, default_provider="codebuddy", default_model=None, disabled_models=set(),
        hidden_models=set(), disabled_providers=set(), model_schedules={}, model_order={},
        load_balance=set(), session_rotation=set(), disabled_accounts=set(),
        metrics=mock.MagicMock(), benefits=mock.MagicMock(), logger=mock.MagicMock(), json_logger=mock.MagicMock(),
    )
    old = st.proxy_state
    old_open = __import__("os").environ.get("BUDDY_PROXY_ADMIN_OPEN")
    __import__("os").environ["BUDDY_PROXY_ADMIN_OPEN"] = "1"
    st.proxy_state = monkeypatch_state
    try:
        r = _client().get("/ui/api/models")
        assert r.status_code == 200
        groups = {g["id"]: g for g in (r.json() if isinstance(r.json(), list) else r.json().get("groups", []))}
        assert groups["doubaowork"]["name"] == "豆包工作"
        assert groups["doubaowork"]["refreshable"] is True
        assert groups["doubao"]["name"] == "豆包工作CDP"
        assert groups["doubao"]["refreshable"] is False
    finally:
        st.proxy_state = old
        if old_open is None:
            __import__("os").environ.pop("BUDDY_PROXY_ADMIN_OPEN", None)
        else:
            __import__("os").environ["BUDDY_PROXY_ADMIN_OPEN"] = old_open


def test_settings_page_lists_doubaowork_channel(monkeypatch):
    import time
    import types
    from unittest import mock

    import buddy_proxy.web.ui  # noqa: F401 - 注册路由
    from buddy_proxy.core import state as st

    state = types.SimpleNamespace(
        client=mock.MagicMock(), providers={}, mock_dir=None, started_at=time.time(),
        enable_desensitize=False, enable_optimize_context=False, verbose_llm=False,
        default_provider="codebuddy", default_model=None, disabled_models=set(),
        hidden_models=set(), disabled_providers=set(), model_schedules={}, model_order={},
        load_balance=set(), session_rotation=set(), disabled_accounts=set(),
        metrics=mock.MagicMock(), benefits=mock.MagicMock(), logger=mock.MagicMock(),
        json_logger=mock.MagicMock(),
    )
    monkeypatch.setattr(st, "proxy_state", state)
    r = _client().get("/ui/api/settings")
    assert r.status_code == 200
    rows = {p["id"]: p for p in r.json()["providers"]}
    assert "doubaowork" in rows
    assert rows["doubaowork"]["name"] == "豆包工作"
    assert rows["doubao"]["name"] == "豆包工作CDP"
    assert rows["doubaowork"]["can_enable"] is True


# ---------------------------------------------------------------------------
# 标准多账号模板契约：order / rename / refresh-nicknames / 别名显示 / 临时下线
# ---------------------------------------------------------------------------


def _seed_accounts():
    import time as _t
    credentials.save_account(credentials.Account(
        uid="2490874153145003", sessionid="sid-a", imported_at=1.0,
        expires_at=_t.time() + 86400, nickname="凌艺宾"))
    credentials.save_account(credentials.Account(
        uid="2553529766254206", sessionid="sid-b", imported_at=2.0,
        expires_at=_t.time() + 86400, nickname="jason"))


def test_doubaowork_accounts_shape_for_standard_template():
    _seed_accounts()
    body = _client().get("/ui/api/doubaowork/accounts").json()
    accts = body["accounts"]
    assert [a["index"] for a in accts] == [1, 2]
    assert accts[0]["name"] == "凌艺宾" and accts[0]["label"] == "凌艺宾"
    assert accts[0]["nickname"] == "凌艺宾" and accts[0]["alias"] == ""
    assert accts[1]["name"] == "jason"
    assert "sessionid" not in json.dumps(body)


def test_doubaowork_accounts_order_persists_and_rejects_bad_ids():
    _seed_accounts()
    c = _client()
    r = c.post("/ui/api/doubaowork/accounts/order",
               json={"ids": ["2553529766254206", "2490874153145003"]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert [a["id"] for a in body["accounts"]] == ["2553529766254206", "2490874153145003"]
    assert [a["index"] for a in body["accounts"]] == [1, 2]
    # 持久化到磁盘，GET 重新读也是新顺位
    got = c.get("/ui/api/doubaowork/accounts").json()
    assert [a["id"] for a in got["accounts"]] == ["2553529766254206", "2490874153145003"]
    # 不合法的 ids 返回 400
    assert c.post("/ui/api/doubaowork/accounts/order", json={"ids": ["x"]}).status_code == 400
    assert c.post("/ui/api/doubaowork/accounts/order", json={"ids": "x"}).status_code == 400


def test_doubaowork_accounts_rename_sets_alias_over_nickname():
    _seed_accounts()
    c = _client()
    r = c.post("/ui/api/doubaowork/accounts/rename",
               json={"id": "2553529766254206", "alias": "工作号"})
    assert r.status_code == 200, r.text
    body = r.json()
    acct = next(a for a in body["accounts"] if a["id"] == "2553529766254206")
    assert acct["alias"] == "工作号"
    assert acct["name"] == "工作号" and acct["label"] == "工作号"
    assert acct["nickname"] == "jason", "改名只动 alias，官方昵称保留"
    # 清空别名回退昵称
    r = c.post("/ui/api/doubaowork/accounts/rename",
               json={"id": "2553529766254206", "alias": ""})
    acct = next(a for a in r.json()["accounts"] if a["id"] == "2553529766254206")
    assert acct["alias"] == "" and acct["name"] == "jason"
    # 缺参数/太长/不存在
    assert c.post("/ui/api/doubaowork/accounts/rename", json={"id": "x"}).status_code == 400
    assert c.post("/ui/api/doubaowork/accounts/rename",
                  json={"id": "x", "alias": "a" * 65}).status_code == 400
    assert c.post("/ui/api/doubaowork/accounts/rename",
                  json={"id": "missing", "alias": "a"}).status_code == 404


def test_doubaowork_refresh_nicknames_endpoint(monkeypatch):
    _seed_accounts()
    seen = []

    def fake_fetch(acc, timeout=10.0):
        seen.append(acc.uid)
        return "凌艺宾2" if acc.uid == "2490874153145003" else ""
    monkeypatch.setattr(credentials, "fetch_account_nickname", fake_fetch)
    r = _client().post("/ui/api/doubaowork/accounts/refresh-nicknames")
    assert r.status_code == 200, r.text
    body = r.json()
    assert sorted(seen) == ["2490874153145003", "2553529766254206"]
    assert body["updated"] == ["2490874153145003"]
    assert body["failed"] == [{"id": "2553529766254206", "reason": "failed"}]
    accts = {a["id"]: a for a in body["accounts"]["accounts"]}
    assert accts["2490874153145003"]["nickname"] == "凌艺宾2"
    # 失败的号保留旧昵称
    assert accts["2553529766254206"]["nickname"] == "jason"


def test_doubaowork_import_local_defaults_to_no_cdp(monkeypatch, tmp_path):
    fake_file = tmp_path / "Local State"
    fake_file.write_text(json.dumps({
        "saman": {"local_storage_app_for_web": json.dumps({
            "x-tt-multi-sids": "uid-cdp%3Asid1"})},
    }), encoding="utf-8")
    monkeypatch.setattr(credentials, "_LOCAL_STATE_CANDIDATES", (fake_file,))
    cdp_calls = []
    monkeypatch.setattr(credentials, "_cdp_export_cookies",
                        lambda *a, **k: cdp_calls.append(1) or [])
    monkeypatch.setattr(credentials, "fetch_account_nickname", lambda acc, timeout=10.0: "")
    r = _client().post("/ui/api/doubaowork/accounts/import-local", json={})
    assert r.status_code == 200, r.text
    assert cdp_calls == [], "纯 HTTP 渠道默认不应触碰 CDP/9223"
    assert r.json()["imported"] == 1


def test_doubaowork_candidates_respect_manual_disable(monkeypatch):
    from buddy_proxy.doubaowork import client as dw_client
    _seed_accounts()
    assert [a.uid for a in dw_client.candidates()] == ["2490874153145003", "2553529766254206"]
    monkeypatch.setattr(credentials, "is_manually_disabled",
                        lambda uid: uid == "2490874153145003")
    assert [a.uid for a in dw_client.candidates()] == ["2553529766254206"]
