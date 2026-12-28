"""语音页签：默认隐藏，且必须 MiniMax 通道已启用才允许打开。

用户 2026-12-21 要求：「这个设置再加上语音的吧，默认不打开，打开的话要先
判断 minimax 的渠道是否启用了，是的话那让勾选，不是的话提示用户。勾选上了
才在 tab 上加语音」。

三道约束分开测：

1. 默认不显示（localStorage 空 → tab hidden，switchTab 切不进去）；
2. 通道未启用时**勾不了**（checkbox disabled + 一行说明），且残留的
   localStorage=1 也不能把页签放出来（否则后端停用 MiniMax 后，老用户还能
   看到一个处处报错的死页）；
3. 通道启用且用户勾上，才出现页签并能切过去。

后端 ``speech_available`` 单独测，因为它是前端这两个开关的唯一数据源；它算错
会出现「网格里勾着 MiniMax、页签说没开」这种自相矛盾的界面。
"""

from __future__ import annotations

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
from buddy_proxy.core import settings as settings_mod
from buddy_proxy.core import state as state_mod

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_STATIC = _ROOT / "src/buddy_proxy/web/static"
_APP = (_STATIC / "app.js").read_text(encoding="utf-8")

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="需要 node 跑前端 JS（CI 有，本机可选）"
)


def _snippet(pattern: str) -> str:
    found = re.search(pattern, _APP, re.S)
    assert found, f"app.js 里找不到片段: {pattern}"
    return found.group(0)


def _run_js(*, saved: str | None, available: bool) -> dict:
    """跑真实的 visibility / switchTab 代码，返回各状态快照。"""
    theme = _snippet(r"function setTheme\(theme\) \{.*?(?=\nlet showRunningHub)")
    prefs = _snippet(
        r"let showRunningHub = false;.*?(?=\n\(function initGlobalTooltip)")
    switch = _snippet(
        r"function switchTab\(name\) \{.*?(?=\ndocument\.querySelectorAll\('\.tab'\))")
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
    this.style = {};
    this.title = '';
    this.disabled = false;
    this.checked = false;
  }
  appendChild() {}
}
const TAB_NAMES = ['overview', 'speech', 'runninghub'];
const tabs = TAB_NAMES.map(name => new Element('', name));
tabs[0].classList.add('active');
const pages = TAB_NAMES.map(name => new Element('page-' + name));
pages[0].classList.add('active');
const elements = {};
for (const id of ['modal-title', 'modal-body', 'overlay', 'rangebar',
                  'show-speech', 'show-speech-row', 'show-speech-pending',
                  'show-speech-hint', 'show-runninghub']) {
  elements[id] = new Element(id);
}
globalThis.document = {
  documentElement: {
    theme: 'light',
    getAttribute(name) { return name === 'data-theme' ? this.theme : null; },
    setAttribute(name, value) { if (name === 'data-theme') this.theme = value; },
  },
  getElementById(id) { return elements[id] || null; },
  querySelector(selector) {
    const m = selector.match(/^\.tab\[data-tab="([^"]+)"\]$/);
    if (m) return tabs.find(el => el.dataset.tab === m[1]) || null;
    if (selector === '.tab.active') return tabs.find(el => el.classList.contains('active')) || null;
    return null;
  },
  querySelectorAll(selector) { return selector === '.tab' ? tabs : selector === '.page' ? pages : []; },
};
const storage = new Map();
if (process.env.INITIAL_SPEECH) storage.set('bp-show-speech', process.env.INITIAL_SPEECH);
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
globalThis.esc = value => String(value);
globalThis.jsq = value => JSON.stringify(value);
globalThis.toast = () => {};
globalThis.api = async path => {
  if (path !== '/ui/api/settings') throw new Error('unexpected API: ' + path);
  return {
    providers: [{id: 'codebuddy', name: 'CodeBuddy', enabled: true,
                 registered: true, can_enable: false, hint: ''}],
    speech_available: process.env.SPEECH_AVAILABLE === '1',
  };
};
const TABS = ['overview', 'log', 'models', 'order', 'checkin', 'benefits', 'speech', 'runninghub'];
const RANGE_TABS = new Set(['overview', 'log']);
globalThis.speechInit = () => { globalThis.speechInitCalls = (globalThis.speechInitCalls || 0) + 1; };
""" + theme + prefs + switch + r"""
async function run() {
  syncSpeechVisibility();
  const beforeLoad = tabs[1].hidden;
  await loadSpeechAvailability();
  const speechTab = tabs.find(el => el.dataset.tab === 'speech');
  const hiddenAfterLoad = speechTab.hidden;

  // 通道未启用时，即便 localStorage 里残留 1 也切不进去
  switchTab('speech');
  const blockedWhenUnavailable = currentTab() === 'overview';

  await openUiSettings();
  const html = elements['modal-body'].innerHTML;
  // 语音勾选位是 Prism Checkbox 的挂载 host；不可用时行带 disabled 类。
  const checkboxDisabled = /id="show-speech-row"[^>]*class="ui-ctl-row disabled"|class="ui-ctl-row disabled"[^>]*id="show-speech-row"/.test(html);
  // 不可用的原因要摆在眼前：行尾一句短标签 + ? 图标里完整的可操作说明。
  // 图标必须 tabindex="0"——禁用的 checkbox 聚不了焦，原因只挂在它上面的话
  // 键盘和读屏用户永远看不到「为什么点不动」。
  const pendingHintShown = html.includes('需先启用 MiniMax 通道')
    && /id="show-speech-pending"(?![^>]*hidden)/.test(html);
  const helpIconFocusable = /id="show-speech-help"[^>]*tabindex="0"|tabindex="0"[^>]*id="show-speech-help"/.test(html)
    && /id="show-speech-help"[^>]*data-tip="[^"]*MiniMax/.test(html);

  // 通道可用时：勾上 → 页签出现、可切过去；取消 → 页签消失、退回总览
  if (process.env.SPEECH_AVAILABLE === '1') {
    setSpeechVisible(true);
    switchTab('speech');
    var shownAfterCheck = !speechTab.hidden && currentTab() === 'speech';
    setSpeechVisible(false);
    var hiddenAfterUncheck = speechTab.hidden && currentTab() === 'overview';
  }
  console.log(JSON.stringify({
    beforeLoad,
    hiddenAfterLoad,
    blockedWhenUnavailable,
    checkboxDisabled,
    pendingHintShown,
    helpIconFocusable,
    shownAfterCheck: typeof shownAfterCheck === 'undefined' ? null : shownAfterCheck,
    hiddenAfterUncheck: typeof hiddenAfterUncheck === 'undefined' ? null : hiddenAfterUncheck,
    savedFlag: storage.get('bp-show-speech') || null,
  }));
}
run().catch(error => { console.error(error); process.exitCode = 1; });
"""
    proc = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        timeout=30,
        env={
            **os.environ,
            "INITIAL_SPEECH": saved or "",
            "SPEECH_AVAILABLE": "1" if available else "0",
        },
    )
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_speech_tab_hidden_by_default_and_blocked_when_minimax_disabled():
    assert _run_js(saved=None, available=False) == {
        "beforeLoad": True,
        "hiddenAfterLoad": True,
        "blockedWhenUnavailable": True,
        # 未启用时勾选框必须是 disabled，并给出可操作提示
        "checkboxDisabled": True,
        "pendingHintShown": True,
        # 原因挂在可聚焦的 ? 图标上，而不是只挂在禁用的控件上
        "helpIconFocusable": True,
        "shownAfterCheck": None,
        "hiddenAfterUncheck": None,
        "savedFlag": None,
    }


def test_stale_preference_cannot_reveal_tab_without_minimax():
    """后端停用 MiniMax 后，旧用户 localStorage 里的 1 不能把死页签放出来。"""
    result = _run_js(saved="1", available=False)
    assert result["hiddenAfterLoad"] is True
    assert result["blockedWhenUnavailable"] is True
    assert result["checkboxDisabled"] is True
    assert result["savedFlag"] == "1", "偏好值应保留，等通道恢复后仍记得用户选过"


def test_speech_tab_shows_after_user_checks_with_minimax_enabled():
    assert _run_js(saved=None, available=True) == {
        "beforeLoad": True,
        "hiddenAfterLoad": True,
        "blockedWhenUnavailable": True,
        "checkboxDisabled": False,
        "pendingHintShown": False,
        # 通道可用时 ? 图标仍在（说明依赖关系），只是文案不再是「需先启用」
        "helpIconFocusable": True,
        "shownAfterCheck": True,
        "hiddenAfterUncheck": True,
        "savedFlag": "0",
    }


def test_saved_preference_restores_speech_tab_when_available():
    result = _run_js(saved="1", available=True)
    assert result["hiddenAfterLoad"] is False, "勾过且通道可用时应直接显示"
    assert result["checkboxDisabled"] is False


def test_index_html_marks_speech_tab_hidden_by_default():
    html = (_STATIC / "index.html").read_text(encoding="utf-8")
    assert re.search(r'data-tab="speech"[^>]*\shidden(?:\s|>)', html), \
        "语音页签首屏必须是隐藏的，不能先闪一下再消失"
    assert 'id="page-speech"' in html, "页面主体仍在，只是页签受控"


def _settings_client(monkeypatch, tmp_path, providers):
    monkeypatch.setenv("BUDDY_PROXY_SETTINGS", str(tmp_path / "settings.json"))
    state = SimpleNamespace(
        providers=providers,
        disabled_providers=set(),
        default_model=None,
        default_provider="codebuddy",
        load_balance=set(),
        session_rotation=set(),
        disabled_accounts=set(),
    )
    monkeypatch.setattr(state_mod, "proxy_state", state)
    return TestClient(main.app)


def test_speech_available_requires_registered_and_enabled_minimax(tmp_path, monkeypatch):
    client = _settings_client(
        monkeypatch, tmp_path, {"minimax": SimpleNamespace(name="MiniMax 官方 API")})
    assert client.get("/ui/api/settings").json()["speech_available"] is True


def test_speech_unavailable_when_minimax_disabled(tmp_path, monkeypatch):
    client = _settings_client(
        monkeypatch, tmp_path, {"minimax": SimpleNamespace(name="MiniMax 官方 API")})
    monkeypatch.setattr(
        state_mod.proxy_state, "disabled_providers", {"minimax"}, raising=False)
    assert client.get("/ui/api/settings").json()["speech_available"] is False


def test_speech_unavailable_when_minimax_only_pending_restart(tmp_path, monkeypatch):
    """只写进 enabled_providers、还没重启时进程里没有 minimax，不能放行。"""
    client = _settings_client(monkeypatch, tmp_path, {})
    settings_mod.save_settings({"enabled_providers": ["minimax"]})
    body = client.get("/ui/api/settings").json()
    row = next(r for r in body["providers"] if r["id"] == "minimax")
    assert row["enabled"] is True and row["registered"] is False
    assert body["speech_available"] is False
