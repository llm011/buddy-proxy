"""RunningHub 页签由本地界面设置控制，默认不展示。"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from buddy_proxy import __main__ as main
from buddy_proxy.benefits import BenefitsManager
from buddy_proxy.core import settings as settings_mod
from buddy_proxy.core import state as state_mod

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_STATIC = _ROOT / "src/buddy_proxy/web/static"
_APP = (_STATIC / "app.js").read_text(encoding="utf-8")

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="需要 node 跑前端 JS（CI 有，本机可选）"
)


def _run_settings(saved: str | None = None) -> dict:
    theme = re.search(
        r"function setTheme\(theme\) \{.*?(?=\nlet showRunningHub)", _APP, re.S
    )
    prefs = re.search(
        r"let showRunningHub = false;.*?(?=\n\(function initGlobalTooltip)", _APP, re.S
    )
    switch = re.search(
        r"function switchTab\(name\) \{.*?(?=\ndocument\.querySelectorAll\('\.tab'\))",
        _APP,
        re.S,
    )
    assert theme and prefs and switch
    script = r"""
globalThis.window = globalThis;
class ClassList {
  constructor() { this.values = new Set(); }
  toggle(name, force) { if (force) this.values.add(name); else this.values.delete(name); }
  add(name) { this.values.add(name); }
  remove(name) { this.values.delete(name); }
  contains(name) { return this.values.has(name); }
}
class Element {
  constructor(id, tab) {
    this.id = id;
    this.dataset = tab ? {tab} : {};
    this.hidden = false;
    this.classList = new ClassList();
    this.textContent = '';
    this.innerHTML = '';
  }
  appendChild() {}
}
const tabs = ['overview', 'runninghub'].map(name => new Element('', name));
tabs[0].classList.add('active');
const pages = ['overview', 'runninghub'].map(name => new Element('page-' + name));
pages[0].classList.add('active');
const elements = {};
for (const id of ['modal-title', 'modal-body', 'overlay', 'rangebar']) elements[id] = new Element(id);
globalThis.document = {
  documentElement: {
    theme: 'light',
    getAttribute(name) { return name === 'data-theme' ? this.theme : null; },
    setAttribute(name, value) { if (name === 'data-theme') this.theme = value; },
  },
  getElementById(id) { return elements[id] || null; },
  querySelector(selector) {
    if (selector === '.tab.active') return tabs.find(el => el.classList.contains('active')) || null;
    if (selector === '.tab[data-tab="runninghub"]') return tabs[1];
    return null;
  },
  querySelectorAll(selector) { return selector === '.tab' ? tabs : selector === '.page' ? pages : []; },
};
const storage = new Map();
const initial = process.env.INITIAL_RUNNINGHUB;
if (initial) storage.set('bp-show-runninghub', initial);
globalThis.localStorage = {
  getItem(key) { return storage.has(key) ? storage.get(key) : null; },
  setItem(key, value) { storage.set(key, value); },
};
globalThis.location = {href: 'https://example.test/ui'};
globalThis.history = {replaceState() {}};
globalThis.currentTab = () => {
  const active = tabs.find(el => el.classList.contains('active'));
  return active ? active.dataset.tab : 'overview';
};
globalThis.refreshStickyVars = () => {};
globalThis.loadData = () => Promise.resolve();
globalThis.dataForTab = () => ['stats'];
globalThis.setModalFoot = () => {};
globalThis.api = async path => {
  if (path !== '/ui/api/settings') throw new Error('unexpected API: ' + path);
  return {providers: [
    {id: 'codebuddy', name: 'CodeBuddy', enabled: true},
    {id: 'trae', name: 'Trae', enabled: true},
    {id: 'mimo', name: 'Xiaomi MiMo', enabled: false},
  ]};
};
globalThis.esc = value => String(value);
globalThis.jsq = value => JSON.stringify(value);
const providerChanges = [];
globalThis.toggleProvider = (id, enabled) => providerChanges.push([id, enabled]);
const TABS = ['overview', 'log', 'models', 'order', 'checkin', 'benefits', 'runninghub'];
const RANGE_TABS = new Set(['overview', 'log']);
""" + theme.group(0) + prefs.group(0) + switch.group(0) + r"""
async function run() {
  const initiallyHidden = tabs[1].hidden;
  const initiallyEnabled = showRunningHub && !initiallyHidden;
  switchTab('runninghub');
  const blocked = currentTab() === 'overview' && !pages[1].classList.contains('active');
  await openUiSettings();
  const html = elements['modal-body'].innerHTML;
  // 开关/复选框现在是 Prism 组件挂载 host（`#ui-theme-host` / `#show-*-host`），
  // 通道勾选位是 `#prov-check-<id>` + disabled 标记。
  const dialogShowsOption = elements['modal-title'].textContent === '界面设置'
    && html.includes('id="show-runninghub-host"')
    && html.includes('id="ui-theme-host"');
  const providerOptions = html.includes('Xiaomi MiMo')
    && html.includes('id="prov-check-mimo"')
    && html.includes('prov-item disabled')
    && !html.includes('id="runninghub"');
  // 通道勾选回调走 toggleProvider（mountUiSettingsControls 里绑定）
  new Function('toggleProvider("mimo", true)')();
  setTheme('dark');
  const themeWorks = document.documentElement.theme === 'dark' && storage.get('bp_theme') === 'dark';
  setRunningHubVisible(true);
  switchTab('runninghub');
  const enabled = !tabs[1].hidden && currentTab() === 'runninghub'
    && storage.get('bp-show-runninghub') === '1';
  setRunningHubVisible(false);
  console.log(JSON.stringify({
    initiallyHidden, blocked, dialogShowsOption, providerOptions, themeWorks, enabled,
    providerChanges,
    disabled: tabs[1].hidden && currentTab() === 'overview'
      && storage.get('bp-show-runninghub') === '0',
    initiallyEnabled,
  }));
}
run().catch(error => { console.error(error); process.exitCode = 1; });
"""
    proc = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "INITIAL_RUNNINGHUB": saved or ""},
    )
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_default_hidden_and_checkbox_controls_visibility_and_routes():
    assert _run_settings() == {
        "initiallyHidden": True,
        "blocked": True,
        "dialogShowsOption": True,
        "providerOptions": True,
        "themeWorks": True,
        "enabled": True,
        "providerChanges": [["mimo", True]],
        "disabled": True,
        "initiallyEnabled": False,
    }


def test_saved_preference_restores_runninghub_tab():
    assert _run_settings("1")["initiallyEnabled"] is True


def test_settings_button_next_to_status_and_tab_is_hidden_by_default():
    """主题切换已并入设置弹窗，顶栏只剩 ⚙️ 一个入口（2026-11-29 用户要求）。"""
    html = (_STATIC / "index.html").read_text(encoding="utf-8")
    assert 'id="theme-toggle"' not in html, "顶栏不应再有独立主题按钮"
    assert 'toggleTheme' not in html, "主题只能走设置弹窗，不再有顶栏入口"
    assert re.search(
        r'<button[^>]*id="ui-settings-toggle"[^>]*onclick="openUiSettings\(\)"',
        html,
    )
    assert re.search(r'data-tab="runninghub"[^>]*\shidden(?:\s|>)', html)


def test_first_upgrade_enables_only_codebuddy_and_trae():
    registered = {"codebuddy", "trae", "mimo", "zcode", "deepseek", "runninghub"}
    assert settings_mod.configured_disabled_providers({}, registered) == {
        "mimo", "zcode", "deepseek",
    }
    assert settings_mod.configured_disabled_providers(
        {"disabled_providers": []}, registered,
    ) == set()


def test_disabled_provider_skips_quota_and_checkin_queries():
    class Provider:
        name = "Disabled"
        supports_checkin = True

        def quota(self):
            raise AssertionError("停用通道不应查询额度")

        def checkin_status(self):
            raise AssertionError("停用通道不应查询签到")

    manager = BenefitsManager("/dev/null", SimpleNamespace(providers={}))
    entry = asyncio.run(manager._provider_entry(
        "disabled", Provider(), {"disabled"}, {}, "2026-11-28",
    ))
    assert entry["disabled"] is True
    assert entry["checkin"] == {"supported": True, "inactive": True}
    assert entry["quota"] == {"supported": False}


def test_settings_api_returns_provider_switches_and_toggle_updates_runtime(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv("BUDDY_PROXY_SETTINGS", str(tmp_path / "settings.json"))
    state = SimpleNamespace(
        providers={
            "trae": SimpleNamespace(name="Trae"),
            "mimo": SimpleNamespace(name="Xiaomi MiMo"),
            "runninghub": SimpleNamespace(name="RunningHub"),
        },
        disabled_providers={"mimo"},
        default_model=None,
        default_provider="codebuddy",
        load_balance=set(),
        session_rotation=set(),
        disabled_accounts=set(),
    )
    monkeypatch.setattr(state_mod, "proxy_state", state)
    client = TestClient(main.app)

    response = client.get("/ui/api/settings")
    assert response.status_code == 200
    rows = response.json()["providers"]
    assert rows[:3] == [
        {"id": "codebuddy", "name": "CodeBuddy", "enabled": True,
         "registered": True, "can_enable": False, "hint": ""},
        {"id": "trae", "name": "Trae", "enabled": True,
         "registered": True, "can_enable": False, "hint": ""},
        {"id": "mimo", "name": "Xiaomi MiMo", "enabled": False,
         "registered": True, "can_enable": False, "hint": ""},
    ]
    # 没注册的通道也要列出来（runninghub 除外：它有自己的页签显隐开关）。
    # 以前它们在设置页根本看不见，用户不知道有这条通道、更不知道怎么开。
    unregistered = {r["id"]: r for r in rows if not r["registered"]}
    assert set(unregistered) == (
        set(settings_mod.KNOWN_PROVIDER_IDS) - {"codebuddy", "trae", "mimo", "runninghub"})
    assert unregistered["glm"]["can_enable"] is True
    assert unregistered["glm"]["enabled"] is False
    assert unregistered["traepat"]["can_enable"] is False
    assert "TRAE_PAT_BEARER" in unregistered["traepat"]["hint"]

    response = client.post("/ui/api/provider-toggle", json={
        "provider": "mimo", "disabled": False,
    })
    assert response.status_code == 200
    assert state.disabled_providers == set()
    assert settings_mod.load_settings()["disabled_providers"] == []
    mimo = next(r for r in client.get("/ui/api/settings").json()["providers"]
                if r["id"] == "mimo")
    assert mimo["enabled"] is True


def test_disabling_default_provider_falls_back_to_codebuddy(tmp_path, monkeypatch):
    monkeypatch.setenv("BUDDY_PROXY_SETTINGS", str(tmp_path / "settings.json"))
    state = SimpleNamespace(
        providers={"trae": SimpleNamespace(name="Trae")},
        disabled_providers=set(), default_model="trae/gpt-test", default_provider="trae",
        load_balance=set(), session_rotation=set(), disabled_accounts=set(),
    )
    monkeypatch.setattr(state_mod, "proxy_state", state)
    client = TestClient(main.app)

    response = client.post("/ui/api/provider-toggle", json={
        "provider": "trae", "disabled": True,
    })
    assert response.status_code == 200
    assert state.default_provider == "codebuddy"
    assert state.default_model is None
    assert settings_mod.load_settings()["default_provider"] == "codebuddy"
    assert settings_mod.load_settings()["default_model"] == ""

    response = client.post("/ui/api/settings", json={"default_provider": "trae"})
    assert response.status_code == 400
    assert state.default_provider == "codebuddy"
