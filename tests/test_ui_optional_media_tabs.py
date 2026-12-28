"""「显示视频生成页签」「显示图片生成页签」两个独立开关。

与语音 / RunningHub 页签的关键差别是**默认值相反**：那两个是「新功能，默认
收起」，媒体页签在加开关之前一直显示，所以这里「没存过」必须等于「显示」，
否则老用户升级后会突然少两个页签。

四件事分开测：

1. 兼容默认值：localStorage 里没有键 → 两个页签都显示（升级前行为）；
2. 独立性：关掉视频不影响图片，关掉图片不影响视频，各写各的键；
3. 持久化：关掉后写盘，重新加载页面（重新读 localStorage）仍然关着；
4. 回退：正停在被隐藏的页签上时退回总览；hash / 记忆值直接指向已隐藏的
   页签也进不去。

开关只管控制台显隐：不碰 /v1/images/* 、/v1/video_generations 接口、鉴权
和通道设置，所以这里不需要任何后端夹具。
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_STATIC = _ROOT / "src/buddy_proxy/web/static"
_APP = (_STATIC / "app.js").read_text(encoding="utf-8")
_INDEX = (_STATIC / "index.html").read_text(encoding="utf-8")

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="需要 node 跑前端 JS（CI 有，本机可选）"
)


def _snippet(pattern: str) -> str:
    found = re.search(pattern, _APP, re.S)
    assert found, f"app.js 里找不到片段: {pattern}"
    return found.group(0)


def _run_js(*, saved: dict[str, str] | None, actions: str) -> dict:
    """跑真实的显隐 / switchTab 代码。`saved` 是页面加载前 localStorage 的内容。"""
    prefs = _snippet(
        r"const MEDIA_TAB_PREFS = \[.*?(?=\n// ---- 语音页签)")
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
    // index.html 里媒体页签**不带** hidden（默认显示），语音/RunningHub 带。
    this.hidden = tab === 'speech' || tab === 'runninghub';
    this.classList = new ClassList();
    this.textContent = '';
    this.innerHTML = '';
    this.style = {};
  }
  appendChild() {}
}
const TAB_NAMES = ['overview', 'video', 'image', 'speech', 'runninghub'];
const tabs = TAB_NAMES.map(name => new Element('', name));
const pages = TAB_NAMES.map(name => new Element('page-' + name));
const elements = {};
for (const id of ['modal-title', 'modal-body', 'overlay', 'rangebar']) elements[id] = new Element(id);
globalThis.document = {
  documentElement: {
    getAttribute() { return 'light'; },
    setAttribute() {},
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
const storage = new Map(Object.entries(process.env.SAVED_PREFS ? JSON.parse(process.env.SAVED_PREFS) : {}));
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
globalThis.api = async () => ({providers: [], speech_available: false});
globalThis.mediaInit = () => {};
globalThis.mediaLeave = () => {};
const TABS = ['overview', 'log', 'models', 'order', 'checkin', 'benefits', 'speech', 'video', 'image', 'runninghub'];
const RANGE_TABS = new Set(['overview', 'log']);
let showRunningHub = false;
let showSpeech = false, speechAvailable = false;
""" + prefs + switch + r"""
// 与 app.js 启动段一致：读偏好 → 同步一次显隐
_readMediaTabPrefs();
syncMediaTabVisibility();
const videoTab = tabs.find(el => el.dataset.tab === 'video');
const imageTab = tabs.find(el => el.dataset.tab === 'image');
const out = {};
""" + actions + r"""
out.storage = Object.fromEntries(storage);
console.log(JSON.stringify(out));
"""
    proc = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "SAVED_PREFS": json.dumps(saved) if saved else ""},
    )
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


# ---- 1. 兼容默认值 ----

def test_both_tabs_shown_when_never_configured():
    """升级前没有这两个键：必须保持显示，不能升级后突然少两个页签。"""
    result = _run_js(saved=None, actions="out.videoHidden = videoTab.hidden; out.imageHidden = imageTab.hidden;")
    assert result["videoHidden"] is False
    assert result["imageHidden"] is False
    assert result["storage"] == {}, "只是读取偏好，不该在加载时写盘"


@pytest.mark.parametrize("dirty", ["", "yes", "true", "0 ", "00"])
def test_dirty_stored_value_falls_back_to_shown(dirty):
    """只有显式的 '0' 才算关。脏值一律按显示处理，宁可多显示也不能把页签弄丢。"""
    result = _run_js(
        saved={"bp-show-video": dirty},
        actions="out.videoHidden = videoTab.hidden;",
    )
    assert result["videoHidden"] is False, f"脏值 {dirty!r} 不应隐藏页签"


def test_index_html_does_not_hide_media_tabs_by_default():
    """首屏骨架里媒体页签不能带 hidden：默认显示的页签若先隐藏再由 JS 放出来，会闪一下。"""
    for name in ("video", "image"):
        m = re.search(rf'<button[^>]*data-tab="{name}"[^>]*>', _INDEX)
        assert m, f"index.html 缺 {name} 页签"
        assert not re.search(r"\shidden(?:\s|>)", m.group(0)), \
            f"{name} 页签默认显示，骨架里不应带 hidden"


# ---- 2. 独立性 ----

def test_hiding_video_leaves_image_alone():
    result = _run_js(saved=None, actions="""
setMediaTabVisible('video', false);
out.videoHidden = videoTab.hidden;
out.imageHidden = imageTab.hidden;
""")
    assert result["videoHidden"] is True
    assert result["imageHidden"] is False, "关掉视频不应影响图片页签"
    assert result["storage"] == {"bp-show-video": "0"}, "只写自己的键"


def test_hiding_image_leaves_video_alone():
    result = _run_js(saved=None, actions="""
setMediaTabVisible('image', false);
out.videoHidden = videoTab.hidden;
out.imageHidden = imageTab.hidden;
""")
    assert result["imageHidden"] is True
    assert result["videoHidden"] is False, "关掉图片不应影响视频页签"
    assert result["storage"] == {"bp-show-image": "0"}, "只写自己的键"


def test_both_can_be_hidden_and_re_shown_independently():
    result = _run_js(saved=None, actions="""
setMediaTabVisible('video', false);
setMediaTabVisible('image', false);
out.bothHidden = videoTab.hidden && imageTab.hidden;
setMediaTabVisible('video', true);
out.videoBackImageStillHidden = !videoTab.hidden && imageTab.hidden;
""")
    assert result["bothHidden"] is True
    assert result["videoBackImageStillHidden"] is True, "重新打开视频不应把图片一起打开"
    assert result["storage"] == {"bp-show-video": "1", "bp-show-image": "0"}


def test_unknown_tab_name_is_ignored():
    """开关只认这两个页签：传别的名字不能凭空建出偏好。"""
    result = _run_js(saved=None, actions="""
setMediaTabVisible('speech', false);
setMediaTabVisible('overview', false);
""")
    assert result["storage"] == {}


# ---- 3. 持久化（跨刷新保留） ----

def test_hidden_state_survives_reload():
    """关掉 → 刷新（重新读 localStorage）→ 仍然关着；另一个不受影响。"""
    first = _run_js(saved=None, actions="setMediaTabVisible('image', false);")
    saved = first["storage"]
    assert saved == {"bp-show-image": "0"}

    reloaded = _run_js(
        saved=saved,
        actions="out.imageHidden = imageTab.hidden; out.videoHidden = videoTab.hidden;",
    )
    assert reloaded["imageHidden"] is True, "刷新后应记得用户关掉了图片页签"
    assert reloaded["videoHidden"] is False


def test_shown_state_survives_reload():
    """关掉再打开后存的是 '1'，刷新后显示（不能把 '1' 误当成没存过以外的状态）。"""
    first = _run_js(saved={"bp-show-video": "0"}, actions="setMediaTabVisible('video', true);")
    assert first["storage"] == {"bp-show-video": "1"}
    reloaded = _run_js(saved=first["storage"], actions="out.videoHidden = videoTab.hidden;")
    assert reloaded["videoHidden"] is False


# ---- 4. 回退到可见页 ----

def test_hiding_current_tab_falls_back_to_overview():
    result = _run_js(saved=None, actions="""
switchTab('video');
out.onVideoBefore = currentTab() === 'video' && pages[1].classList.contains('active');
setMediaTabVisible('video', false);
out.fellBack = currentTab() === 'overview' && pages[0].classList.contains('active');
out.videoPageInactive = !pages[1].classList.contains('active');
""")
    assert result["onVideoBefore"] is True
    assert result["fellBack"] is True, "隐藏当前页签后必须退回总览"
    assert result["videoPageInactive"] is True, "被隐藏页签的页面主体不能还挂着 active"


def test_hiding_other_tab_does_not_move_current_tab():
    """停在视频页时关掉图片页：不该把用户从视频页踢走。"""
    result = _run_js(saved=None, actions="""
switchTab('video');
setMediaTabVisible('image', false);
out.stayOnVideo = currentTab() === 'video';
""")
    assert result["stayOnVideo"] is True


def test_direct_access_to_hidden_tab_is_blocked():
    """hash / 记忆值直接指向已隐藏的页签：进不去，落回总览。"""
    result = _run_js(
        saved={"bp-show-video": "0", "bp-show-image": "0"},
        actions="""
switchTab('video');
out.videoBlocked = currentTab() === 'overview' && !pages[1].classList.contains('active');
switchTab('image');
out.imageBlocked = currentTab() === 'overview' && !pages[2].classList.contains('active');
""",
    )
    assert result["videoBlocked"] is True
    assert result["imageBlocked"] is True


def test_hidden_tab_is_still_reachable_once_re_shown():
    result = _run_js(saved={"bp-show-video": "0"}, actions="""
switchTab('video');
out.blockedWhileHidden = currentTab() === 'overview';
setMediaTabVisible('video', true);
switchTab('video');
out.reachableAfterShow = currentTab() === 'video' && !videoTab.hidden;
""")
    assert result["blockedWhileHidden"] is True
    assert result["reachableAfterShow"] is True


# ---- 设置弹窗里的两个开关 ----

def _dialog_html(saved: dict[str, str] | None) -> str:
    """跑真实的 openUiSettings，返回弹窗 HTML。

    这里要抽**整段**设置弹窗代码（从 RunningHub 偏好到全局 tooltip 之前），
    因为 openUiSettings 及其依赖的 mountUiSettingControl / refreshSpeechAvailability
    都定义在这一段里；只抽 MEDIA_TAB_PREFS 那一小块是不够的。
    """
    chunk = _snippet(r"let showRunningHub = false;.*?(?=\n\(function initGlobalTooltip)")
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
  constructor(id) {
    this.id = id; this.dataset = {}; this.hidden = false;
    this.classList = new ClassList(); this.textContent = ''; this.innerHTML = ''; this.style = {};
  }
  appendChild() {}
}
const elements = {};
for (const id of ['modal-title', 'modal-body', 'overlay', 'rangebar']) elements[id] = new Element(id);
globalThis.document = {
  documentElement: { getAttribute: () => 'light', setAttribute() {} },
  getElementById(id) { return elements[id] || null; },
  querySelector() { return null; },
  querySelectorAll() { return []; },
};
const storage = new Map(Object.entries(process.env.SAVED_PREFS ? JSON.parse(process.env.SAVED_PREFS) : {}));
globalThis.localStorage = {
  getItem(key) { return storage.has(key) ? storage.get(key) : null; },
  setItem(key, value) { storage.set(key, value); },
};
globalThis.currentTab = () => 'overview';
globalThis.setModalFoot = () => {};
globalThis.esc = value => String(value);
globalThis.jsq = value => JSON.stringify(value);
globalThis.api = async () => ({providers: [], speech_available: false});
globalThis.toggleProvider = () => {};
""" + chunk + r"""
(async () => {
  _readMediaTabPrefs();
  syncMediaTabVisibility();
  await openUiSettings();
  console.log(JSON.stringify({html: elements['modal-body'].innerHTML}));
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    proc = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "SAVED_PREFS": json.dumps(saved) if saved else ""},
    )
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])["html"]


def test_settings_dialog_lists_both_switches_with_distinct_hosts():
    """弹窗里要有两个独立复选框，各有自己的挂载 host 和可读标签。"""
    html = _dialog_html(None)
    assert 'id="show-video-host"' in html
    assert 'id="show-image-host"' in html
    assert "显示视频生成页签" in html
    assert "显示图片生成页签" in html
    # 两个 host 不能是同一个，否则两个开关会抢一个控件
    assert html.count('class="ui-ctl-host" id="show-video-host"') == 1
    assert html.count('class="ui-ctl-host" id="show-image-host"') == 1


def test_switch_callbacks_are_wired_to_each_own_tab():
    """挂载回调各走各的：视频开关只写视频，图片开关只写图片。"""
    app = _snippet(r"function mountUiSettingsControls\(providers\) \{.*?(?=\n/\*\* 设置弹窗)")
    assert "for (const p of MEDIA_TAB_PREFS)" in app
    assert "onChange: (on) => setMediaTabVisible(p.tab, on)" in app
    assert "checked: mediaTabVisible[p.tab]" in app, "重开弹窗时要按当前偏好回填勾选状态"


def test_media_switches_do_not_touch_provider_or_api_settings():
    """开关只管显隐：不能调 /ui/api/settings、provider-toggle 或任何后端写接口。"""
    block = _snippet(r"const MEDIA_TAB_PREFS = \[.*?(?=\n// ---- 语音页签)")
    for forbidden in ("api(", "fetch(", "toggleProvider", "save_settings", "/v1/"):
        assert forbidden not in block, f"页签显隐逻辑不应出现 {forbidden}"
