"""总览统计卡「默认启用模型」值的换行问题（用户 2026-11-30）。

## 需求原文

> 另外你再看看有好几个样式问题，有时候它又换行变成两行了，我也没找到什么
> 规律，但这肯定是有问题的

## 根因（headless Chrome 实测，1225px 视口）

「规律」其实就是**模型名长度**：

- `.card .v` 内容 = chip(≈74px) + 模型名，卡内宽只有 240px
- 19 字符的 `deepseek-v4.1-flash` 文本 ≈ 223px → 74+223=297 > 240 → **折两行**
- 15 字符以内（`claude-opus-5-5` 等）单行通过

默认启用模型是用户可改的，改一次名字长短变一次，换行跟着变——在用户眼里
就是「随机出现两行」。minmax(210px,1fr) 的 auto-fit 让卡宽随视口档位跳变，
同一模型名在 1280/1440/1920 下换行结果一致（卡等比变宽），但在 5 卡变 4 卡
的档位边界附近会突变。

## 修复方式

一行截断（`white-space: nowrap; overflow: hidden; text-overflow: ellipsis`），
并把模型全名补进卡片 title（原来 title 只说「点击去模型页修改」，截断后
用户没有别的地方能看到全名）。选截断而不是折行：k 行下面折出来的第二行
在 4 卡布局里会让这张卡比邻居高一截、对不齐；信息不丢（title 有全文）。

## 钉什么

纯 CSS 截断在单测里量不到「折行」，这里钉结构契约：
1. `.card .v` 必须带 nowrap + ellipsis（谁删了这条，换行就回来）；
2. app.js 渲染的 title 必须带模型全名（删了它，截断就变成信息丢失）。
"""

from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
STYLE = ROOT / "src/buddy_proxy/web/static/style.css"
APP_JS = ROOT / "src/buddy_proxy/web/static/app.js"


def _css() -> str:
    return STYLE.read_text(encoding="utf-8")


def test_card_value_is_single_line_with_ellipsis():
    """`.card .v` 必须单行 + 省略号。删掉这组属性，模型名一长就折两行
    （用户 2026-11-30 实报的「没规律的换行」）。"""
    css = _css()
    m = re.search(r"\.card \.v \{[^}]*\}", css)
    assert m, "缺少 .card .v 规则"
    rule = m.group(0)
    assert "white-space: nowrap" in rule, "v 缺 nowrap（长模型名会折行）"
    assert "text-overflow: ellipsis" in rule, "v 缺 ellipsis（折行修了也看不出截断）"
    assert "overflow: hidden" in rule, "v 缺 overflow:hidden（ellipsis 不生效）"


def test_default_model_card_title_carries_full_name():
    """截断后模型全名只能从 title 看：渲染时必须把 `dm.raw` 拼进卡片 title。

    原来的 title 只有「点击去模型页修改…」——截断一加，全名就没有任何地方
    可见了。这条钉住 title 的数据来源。
    """
    js = APP_JS.read_text(encoding="utf-8")
    m = re.search(
        r'<div class="card"[^>]*title="\$\{dm\.raw[^}]*\}[^"]*"[^>]*>.*?默认启用模型',
        js, re.S,
    )
    assert m, "「默认启用模型」卡的 title 没有拼接 dm.raw 全名"


def test_chip_keeps_baseline_alignment_for_nowrap():
    """chip 的 vertical-align 必须保留：nowrap 后 chip 和文本同一行盒，
    对齐全靠它（丢了 chip 会沉到基线下）。"""
    css = _css()
    m = re.search(r"\.card \.v \.chip \{[^}]*\}", css)
    assert m, "缺少 .card .v .chip 规则"
    assert "vertical-align" in m.group(0), "chip 丢了 vertical-align（同行对齐会坏）"
