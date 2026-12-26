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

import pathlib
import re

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
