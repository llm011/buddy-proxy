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


def _js_function(source: str, name: str) -> str:
    """按顶层 `function name(` 切出函数体（下一个顶层 function 之前）。"""
    start = source.index(f"function {name}(")
    rest = source[start + 1:]
    ends = [rest.find(marker) for marker in ("\nfunction ", "\nasync function ")]
    ends = [at for at in ends if at > 0]
    return rest[:min(ends)] if ends else rest


def test_config_forms_live_in_modal_not_on_the_panel():
    """License / Cookie 表单只能在弹窗里；面板上只留账号卡右上角一个入口。

    回归：表单原来是一整张卡片排在账号卡右边（2026-12-13 用户报障），而且输入框
    在面板里，30 秒额度刷新一重画就把正在粘贴的凭据清掉。
    """
    js = (_STATIC / "benefits_comate.js").read_text("utf-8")
    panel = _js_function(js, "renderComatePanel")
    config = _js_function(js, "_comateConfigHtml")
    assert 'id="comate-license"' in config and 'id="comate-cookie"' in config
    assert 'id="comate-license"' not in panel, "License 输入框不能在面板里"
    assert 'id="comate-cookie"' not in panel, "Cookie 输入框不能在面板里"
    assert "activeElement" not in panel, "表单已移出面板，焦点守卫应一并删掉"
    # 入口：账号卡右上角（标题行）+ 没有账号时退到面板标题行。
    assert 'onclick="openComateConfig()">配置</button>' in panel
    assert panel.count("openComateConfig()") >= 2
    # 打开弹窗要走共享骨架，保存成功才关。
    opener = _js_function(js, "openComateConfig")
    assert "modal-body" in opener and "classList.add('show')" in opener
    assert "closeModal();" in js
    assert js.count("closeModal();") == 3, "License / Cookie 保存与清除成功后各关一次弹窗"


def test_account_card_shows_availability_from_probe_and_live_cooldown():
    """账号卡必须能一眼看出可用 / 不可用 / 状态未知。

    回归：面板原来只有一句「未返回日用量数据」，用户无从判断这个号还能不能用。
    """
    js = (_STATIC / "benefits_comate.js").read_text("utf-8")
    panel = _js_function(js, "renderComatePanel")
    assert "_comateAvailability(a, probe)" in panel
    assert "cm.quota.accounts" in panel, "探针状态必须从 quota().accounts 读"
    assert "probes.find(x => x.account_id === a.id)" in panel
    avail = _js_function(js, "_comateAvailability")
    # 冷却是实时的，优先级最高；探针三档各自映射到不同文案。
    assert "acct.cooling === true" in avail
    assert "probe.state === 'rejected'" in avail and "不可用" in avail
    assert "probe.state === 'unknown'" in avail and "状态未知" in avail
    assert "_comateRefreshConfig()" in panel or "loadComateStatus" in panel
    # 「查不到」绝不能落进「不可用」那一档，否则一次网络抖动就把好号标红。
    unknown_line = next(line for line in avail.splitlines() if "probe.state === 'unknown'" in line)
    assert "cls: 'warn'" in unknown_line and "cls: 'bad'" not in unknown_line
    assert "_comateBadge(avail, true)" in panel, "徽标要渲染进账号卡标题行"


def test_web_balance_is_not_dropped_when_there_are_several_accounts():
    """网页余额（account_id 为空）不属于任何 License；多账号时要有自己的卡。

    回归：按账号过滤时，标签不以「Comate #N 」开头的通道级条目会被整块丢掉，
    用户配了 Cookie 却一条余额都看不到。
    """
    js = (_STATIC / "benefits_comate.js").read_text("utf-8")
    panel = _js_function(js, "renderComatePanel")
    assert "items.filter(q => !q.account_id)" in panel
    assert 'data-comate-channel="web"' in panel


def test_config_modal_follows_live_status_updates_without_dropping_drafts():
    """弹窗开着时状态刷新（30 秒配额刷新会改 COMATE_STATE.status）必须跟着更新，
    且不能把用户正在粘贴的 License / Cookie 冲掉。"""
    js = (_STATIC / "benefits_comate.js").read_text("utf-8")
    load = _js_function(js, "loadComateStatus")
    assert "_comateRefreshConfig()" in load
    refresh = _js_function(js, "_comateRefreshConfig")
    assert "_comateConfigOpen()" in refresh
    assert "draftLicense" in refresh and "draftCookie" in refresh
    assert "body.innerHTML = _comateConfigHtml()" in refresh
