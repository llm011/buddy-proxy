"""「更多筛选」按钮不单独占一行（用户 2026-11-30）。

## 需求原文

> 日志里的"更多筛选"按钮，不要单独占一行，收到右侧去

## 布局事实（headless Chrome 实测，1225/1280px 视口）

原状：折叠态下筛选区只有一行高（24px），但 `.lf-more` 是 `.lf-clip` 的
**普通流兄弟**（`align-self: flex-start`），渲染在裁剪层下方——独占一行
（y=179），整个工具区多出一行纯按钮行。

改法：`.lf-more` 绝对定位到 `#log-filters` 右上角（`top:0; right:0`），
与被裁后露出的第一行按钮同行（sameTop=0）。两个配套点：

1. **挂 `#log-filters` 而不是 `.lf-clip`**：clip 是 `overflow:hidden` 的
   裁剪层，绝对定位子元素照样被裁掉；log-filters 是普通块。
2. **`.lf-main` 加 `padding-right: 96px`**：第一行按钮实际能顶满整行宽
   （实测最右到 1152px），不预留按钮位，`right:0` 的按钮会直接压在
   最右按钮上（overlap=true 实测）。预留后折叠/展开两态都不重叠。

## 钉什么

纯 CSS 定位在 JS 桩里量不到，这里钉结构契约：
- `.lf-more` 必须是 absolute + right:0（谁改回流布局，独占一行就回来）；
- `#log-filters`（或 .log-filters）必须 position:relative，否则按钮的
  定位上下文会跑去找更外层（.wrap / body），right:0 飘到页面右缘；
- `.lf-main` 必须有 padding-right 预留（否则按钮盖住第一行最右按钮）。
"""

from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
STYLE = ROOT / "src/buddy_proxy/web/static/style.css"


def _css() -> str:
    return STYLE.read_text(encoding="utf-8")


def test_lf_more_is_absolutely_positioned_right():
    """「更多筛选」必须绝对定位右上：普通流（哪怕 align-self）都会独占一行。"""
    css = _css()
    m = re.search(r"\.lf-more \{[^}]*\}", css)
    assert m, "缺少 .lf-more 规则"
    rule = m.group(0)
    assert "position: absolute" in rule, "lf-more 不是绝对定位（会回到独占一行）"
    assert "right: 0" in rule, "lf-more 没钉在右侧"
    assert "top: 0" in rule, "lf-more 没钉在顶部（与第一行同高靠它）"


def test_log_filters_is_positioning_context():
    """#log-filters 必须 relative：lf-more 挂它定位，丢了上下文按钮会飘到
    页面右缘（.wrap 之外），视觉上「按钮消失了」。"""
    css = _css()
    # 匹配含 position:relative 的 .log-filters 规则（display 那条是另一个声明块）
    assert re.search(r"\.log-filters \{[^}]*position:\s*relative[^}]*\}", css), \
        "log-filters 不是定位上下文"


def test_lf_main_reserves_right_space_for_button():
    """.lf-main 必须给按钮预留右侧空间：实测第一行按钮能顶满整行宽，
    不预留则 right:0 的按钮直接盖住最右按钮。"""
    css = _css()
    m = re.search(r"\.lf-main \{[^}]*\}", css)
    assert m, "缺少 .lf-main 规则"
    rule = m.group(0)
    pad = re.search(r"padding-right:\s*(\d+)px", rule)
    assert pad, "lf-main 没有 padding-right 预留（按钮会盖住第一行最右按钮）"
    assert int(pad.group(1)) >= 90, "预留宽度不够放下按钮（实测按钮 83px）"
