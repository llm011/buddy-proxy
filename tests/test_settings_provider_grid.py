"""界面设置弹窗「通道」开关两列布局（用户 2026-11-30）。

## 需求原文

> 这个设置里，通道要不就分两列放就好，要不大多折行很丑

## 布局事实（headless Chrome 实测，620px 弹窗）

原状：`grid-template-columns: repeat(auto-fill, minmax(180px, 1fr))` 在
620px 弹窗里出 **3 列**、每列 ~180px；通道名中位宽 200px+，27 个里
**18 个折行**（Antigravity 折到 3 行）。

改法：两列固定（`1fr 1fr`，每列 ≈280px）+ 名字单行截断。实测全部
单行，仅 Antigravity(292px) 超 12px 被截断——label 带 `title` 全名，
截断不丢信息。2 个截断 vs 18 个折行。

## 钉什么

- `.prov-grid` 必须两列（谁改回 auto-fill 3 列，折行就回来）；
- 名字的 nowrap/ellipsis 必须落在 `.prov-name` span 上而不是整个 label：
  label 是 flex 容器，overflow 会连 checkbox 一起裁；且 span 要
  `min-width: 0` 才能在 flex 里收缩（默认 flex item 不收缩内容）；
- label 必须带 title（截断后全名唯一可见处）；
- 渲染 HTML 里名字必须包在 `.prov-name` span 里（裸文本无法套截断样式）。
"""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
STYLE = ROOT / "src/buddy_proxy/web/static/style.css"
APP_JS = ROOT / "src/buddy_proxy/web/static/app.js"


def _css() -> str:
    return STYLE.read_text(encoding="utf-8")


def _js() -> str:
    return APP_JS.read_text(encoding="utf-8")


def test_prov_grid_is_two_fixed_columns():
    """两列固定。auto-fill/minmax 在 620px 弹窗出 3 列 180px，通道名
    中位 200px+ → 27 个里 18 个折行（用户 2026-11-30 实报）。"""
    css = _css()
    m = re.search(r"\.prov-grid \{[^}]*\}", css)
    assert m, "缺少 .prov-grid 规则"
    rule = m.group(0)
    assert "1fr 1fr" in rule, "通道开关不是两列"
    assert "auto-fill" not in rule and "minmax" not in rule, \
        "两列固定，不要 auto-fill（3 列 180px 会回到大面积折行）"


def test_prov_name_ellipsis_on_span_not_label():
    """截断样式必须落在 .prov-name 上：label 是 flex 容器，overflow
    连 checkbox 一起裁；span 还要 min-width:0 才能在 flex 里收缩。"""
    css = _css()
    m = re.search(r"\.prov-grid \.prov-name \{[^}]*\}", css)
    assert m, "缺少 .prov-name 规则"
    rule = m.group(0)
    assert "white-space: nowrap" in rule, "名字没 nowrap（会折行）"
    assert "text-overflow: ellipsis" in rule, "名字没 ellipsis"
    assert "min-width: 0" in rule, "span 没 min-width:0（flex 里不收缩，ellipsis 不生效）"


def test_rendered_label_has_title_and_name_span():
    """渲染的每个 label 带 title 全名（截断后全名唯一可见处），
    名字包在 .prov-name span 里（裸文本套不上截断样式）。"""
    js = _js()
    m = re.search(r'class="prov-grid"([\s\S]*?)\.join', js)
    assert m, "app.js 里找不到通道开关渲染模板"
    tpl = m.group(1)
    assert 'title="${esc(p.name)}' in tpl, "label 没带通道名 title"
    assert '<span class="prov-name">${esc(p.name)}</span>' in tpl, \
        "通道名没包在 .prov-name span 里（截断样式套不上）"


def test_codebuddy_title_explains_disabled():
    """codebuddy 不可关闭：title 要带「（默认通道，不可关闭）」——checkbox
    disabled 了，悬停/读屏只能靠 title 解释为什么点不动。"""
    js = _js()
    m = re.search(r'class="prov-grid"([\s\S]*?)\.join', js)
    assert m, "app.js 里找不到通道开关渲染模板"
    tpl = m.group(1)
    assert "（默认通道，不可关闭）" in tpl, "codebuddy 的 title 没解释禁用原因"


def test_hint_is_help_icon_with_tooltip_instead_of_visible_block():
    """长开通提示不再直接铺在设置页；名字后放 ? 图标，hover/focus 用气泡展示。"""
    css = _css()
    js = _js()
    assert 'class="prov-help"' in js
    assert 'data-tip="${esc(p.hint)}"' in js
    assert 'data-tip-wrap="1"' in js
    # 问号在通道行里：点它不能触发行点击（行点击会切换勾选）
    assert 'onclick="event.stopPropagation()"' in js
    assert "（未启用）' + esc(p.hint || '')" not in js
    assert "（未启用，需重启）" in js
    assert "prov-hint" not in js

    help_css = re.search(r"\.prov-help \{[^}]*\}", css)
    assert help_css and "border-radius: 50%" in help_css.group(0)
    wrap_css = re.search(r"#bp-tooltip\.bp-tooltip-wrap \{[^}]*\}", css)
    assert wrap_css and "white-space: normal" in wrap_css.group(0)


def test_long_descriptions_live_in_tooltips_not_visible_blocks():
    """设置页的长说明收进 ? 图标的 tooltip，常态不占多行（用户 2026-12-28 要求）。

    涉及三处：语音页签的 MiniMax 依赖说明、「页签设置仅控制控制台展示」、
    「通道」标题下关于关闭后果的说明。信息不能丢——要能在 tooltip 里读到。
    """
    js = _js()
    # 三处说明都还在，只是搬进了 data-tip
    assert "/v1/audio/speech" in js and "/v1/audio/transcriptions" in js
    assert "页签设置仅控制控制台展示" in js
    assert "关闭后禁止该通道调用" in js
    # 不再作为常驻的多行文字块铺在设置页
    assert 'id="show-speech-hint"' not in js, "语音依赖说明不应再是常驻文字块"
    assert '<div class="muted" style="margin:6px 0 12px;font-size:12px">关闭后禁止该通道调用' not in js
    assert '<div class="muted" style="margin-top:8px;font-size:12px">页签设置仅控制控制台展示' not in js


def test_help_icons_are_keyboard_reachable_and_survive_disabled_row():
    """? 图标要能被键盘聚焦（tabindex=0），且不跟着禁用的行一起变淡。

    禁用的 checkbox 聚不了焦：开关因未启用 MiniMax 而不可用时，「为什么点不动」
    只能靠这个始终可聚焦的图标传达。

    图标由 app.js 里的 help() 在运行时拼出（id 是模板变量），所以这里跑真实的
    openUiSettings 检查**渲染结果**，而不是在源码里找字面量。
    """
    html = _render_dialog([
        {"id": "codebuddy", "name": "CodeBuddy", "enabled": True,
         "registered": True, "can_enable": False, "hint": ""},
    ], speech_available=False)
    # _render_settings 的 api 桩不带 speech_available → 语音行处于「不可用」态，
    # 正是要验的那个场景。
    for icon_id in ("show-speech-help", "ui-tabs-help", "ui-providers-help"):
        m = re.search(rf'<span[^>]*id="{icon_id}"[^>]*>', html)
        assert m, f"弹窗里缺帮助图标 #{icon_id}"
        tag = m.group(0)
        assert 'tabindex="0"' in tag, f"#{icon_id} 必须可被键盘聚焦"
        assert 'data-tip=' in tag, f"#{icon_id} 要带 tooltip 文案"
        assert 'data-tip-wrap="1"' in tag, f"#{icon_id} 是长说明，要允许换行"
        assert 'role="img"' in tag and 'aria-label=' in tag, f"#{icon_id} 要有可读名称"
    # 不可用时的原因必须能在 ? 图标里读到（不是只挂在禁用的控件上）
    speech_help = re.search(r'<span[^>]*id="show-speech-help"[^>]*>', html).group(0)
    assert "MiniMax" in speech_help, "说明里要点明依赖的是 MiniMax 通道"
    assert "先在上面的通道里勾选" in speech_help, "不可用时要给出可操作的说明"
    # 语音行确实是禁用态，证明上面的检查覆盖的是「禁用行里的图标」
    assert re.search(r'id="show-speech-row"[^>]*class="ui-ctl-row disabled"|class="ui-ctl-row disabled"[^>]*id="show-speech-row"', html)

    css = _css()
    # 禁用行里的 ? 图标不能跟着变淡。
    #
    # 注意不能写成 `.ui-ctl-row.disabled .ui-help { opacity: 1 }`：父行的
    # opacity .62 作用于整个子树，子元素还原不了（实测图标自身 opacity=1，
    # 但随行一起被压到约 62%，截图里明显发灰）。所以必须让**行本身**不透明，
    # 只压暗控件和文字。
    m = re.search(r"\.ui-ctl-row\.disabled:has\(\.ui-help\) \{[^}]*\}", css)
    assert m and "opacity: 1" in m.group(0), \
        "带 ? 图标的禁用行必须整行不透明，否则图标会随行的 opacity 一起变淡"
    assert not re.search(r"\.ui-ctl-row\.disabled \.ui-help \{[^}]*opacity: 1", css), \
        "子元素的 opacity: 1 抵消不了父行的 opacity，这条规则是无效的"
    # 控件和文字仍然要压暗，否则用户看不出这个开关当前不可用
    dimmed = re.search(
        r"\.ui-ctl-row\.disabled:has\(\.ui-help\) > \.ui-ctl-host,[^{]*\{[^}]*\}", css)
    assert dimmed and "opacity: .62" in dimmed.group(0), "禁用行的控件和文字仍应压暗"
    # .prov-help 清掉了 outline，键盘可达的图标要补回焦点环
    m = re.search(r"\.ui-help:focus-visible \{[^}]*\}", css)
    assert m and "outline:" in m.group(0) and "outline: none" not in m.group(0), \
        "键盘 Tab 到 ? 图标时要看得见焦点环"


def test_group_heading_keeps_spacing_after_description_moved_to_tooltip():
    """「通道」标题下的说明挪走后，标题与两列网格之间要留出间距。"""
    js = _js()
    css = _css()
    assert 'class="ui-ctl-row ui-group-head"' in js
    m = re.search(r"\.ui-ctl-row\.ui-group-head \{[^}]*\}", css)
    assert m and "margin-bottom" in m.group(0)


def _render_dialog(providers: list[dict], *, speech_available: bool) -> str:
    """跑真实的 openUiSettings，返回弹窗 HTML（node 里执行 app.js 的设置弹窗片段）。"""
    if shutil.which("node") is None:
        pytest.skip("需要 node 跑前端 JS")
    chunk = re.search(
        r"let showRunningHub = false;.*?(?=\n\(function initGlobalTooltip)", _js(), re.S)
    assert chunk, "app.js 里找不到 openUiSettings 所在片段（结构改了？）"
    script = (
        "const PROVIDERS = " + json.dumps(providers) + ";\n"
        + "const SPEECH_AVAILABLE = " + json.dumps(speech_available) + ";\n"
        + r"""
globalThis.window = globalThis;
class ClassList {
  constructor() { this.values = new Set(); }
  add(name) { this.values.add(name); }
  contains(name) { return this.values.has(name); }
  toggle() {}
}
class Element {
  constructor(id) { this.id = id; this.textContent = ''; this.innerHTML = ''; this.classList = new ClassList(); }
}
const elements = {};
for (const id of ['modal-title', 'modal-body', 'overlay', 'generic-relay-list']) elements[id] = new Element(id);
globalThis.document = {
  documentElement: { getAttribute: () => 'light' },
  getElementById: id => elements[id] || null,
  querySelector: () => null,
};
globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.currentTab = () => 'overview';
globalThis.setModalFoot = () => {};
globalThis.api = async () => ({providers: PROVIDERS, speech_available: SPEECH_AVAILABLE});
globalThis.esc = s => String(s ?? '');
globalThis.jsq = v => JSON.stringify(v);
globalThis.toggleProvider = () => {};
""" + chunk.group(0) + r"""
(async () => {
  await openUiSettings();
  console.log(JSON.stringify({html: elements['modal-body'].innerHTML}));
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])["html"]
