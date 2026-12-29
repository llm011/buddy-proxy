"""请求日志表格的列宽与窄屏布局契约。

桌面端用 fixed table layout，把长模型名/账号/客户端名限制在单元格内省略。
窄屏（≤1100px）**仍然是同一张表**——不再把 9 列压成纵向卡片列表：每条请求
一行、列对齐，一屏能看到 20+ 条。窄屏下把列宽换成百分比、收窄内边距，
表头/单元格一律省略溢出，整页不出现横向滚动。
这些断言锁定“退化时会立刻坏”的结构，而不是只测某个像素值。
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess

import pytest

STATIC = pathlib.Path(__file__).resolve().parents[1] / "src" / "buddy_proxy" / "web" / "static"

HEADERS = ["时间", "通道", "模型", "客户端", "TTFT", "总耗时", "Tokens", "积分", "状态"]


def _css_without_comments() -> str:
    return re.sub(r"/\*.*?\*/", "", (STATIC / "style.css").read_text(encoding="utf-8"), flags=re.S)


def _decl_block(selector: str) -> str:
    css = _css_without_comments()
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css)
    assert m, f"style.css 里找不到 {selector} 的声明块"
    return re.sub(r"\s+", "", m.group(1))


def _media_body(query: str) -> str:
    css = _css_without_comments()
    marker = f"@media (max-width: {query})"
    start = css.index(marker)
    open_brace = css.index("{", start)
    depth = 0
    for index in range(open_brace, len(css)):
        if css[index] == "{":
            depth += 1
        elif css[index] == "}":
            depth -= 1
            if depth == 0:
                return css[open_brace + 1 : index]
    raise AssertionError(f"找不到 {marker} 的完整声明块")


def _row_template() -> str:
    js = (STATIC / "chart_log.js").read_text(encoding="utf-8")
    m = re.search(r"return `<tr>.*?</tr>`;", js, flags=re.S)
    assert m, "chart_log.js 里找不到日志行模板"
    return m.group(0)


def test_desktop_log_table_uses_fixed_layout():
    decl = _decl_block(".log-table-card > table")
    assert "table-layout:fixed" in decl


def test_long_text_cells_ellipsize_instead_of_wrapping():
    for selector in (
        ".log-model",
        ".provider-name",
        ".acct-name",
        ".client-name",
        ".token-values",
    ):
        decl = _decl_block(selector)
        assert "overflow:hidden" in decl, f"{selector} 缺少 overflow:hidden"
        assert "text-overflow:ellipsis" in decl, f"{selector} 缺少 text-overflow:ellipsis"
        assert "white-space:nowrap" in decl, f"{selector} 缺少 white-space:nowrap"


def test_credit_cell_clips_extreme_unformatted_numbers():
    decl = _decl_block(".log-credit")
    assert "overflow:hidden" in decl
    assert "text-overflow:ellipsis" in decl


def test_client_and_token_compounds_keep_controls_on_one_line():
    client = _decl_block(".client-cell")
    assert "display:flex" in client
    trigger = _decl_block(".log-table-card .client-cell .usage-trace-trigger")
    assert "flex:01auto" in trigger.replace(" ", "")
    assert "text-overflow:ellipsis" in trigger
    dot = _decl_block(".provider-dot")
    assert "flex-shrink:0" in dot
    pline = _decl_block(".provider-line")
    assert "flex:00auto" in pline.replace(" ", "")
    assert "width:270px" in _decl_block(".log-table-card thead th:nth-child(2)")
    assert "width:94px" in _decl_block(".log-table-card thead th:nth-child(4)")

    tokens = _decl_block(".token-line")
    assert "display:flex" in tokens
    assert "justify-content:flex-end" in tokens


def test_row_template_keeps_nine_cells_instead_of_card_fields():
    """一行 9 个 <td>，不再挂 data-label（卡片模式才用 data-label 当字段名）。"""
    row = _row_template()
    assert row.count("<td") == len(HEADERS)
    assert "data-label=" not in row
    for label in ("时间", "通道", "模型", "客户端", "TTFT", "总耗时", "Tokens", "积分", "状态"):
        assert label in (STATIC / "index.html").read_text(encoding="utf-8"), f"表头缺少列：{label}"

    # 每列都还有自己的 class，便于窄屏按列收窄列宽。
    for cls in ("log-time", "log-provider", "log-model", "log-client",
                "log-ttft", "log-duration", "log-tokens", "log-credit", "log-status"):
        assert cls in row, f"日志行缺少列 class：{cls}"

    assert 'title="${esc(r.model)}"' in row
    assert 'data-tip="${esc(tokTip)}"' in row
    js = (STATIC / "chart_log.js").read_text(encoding="utf-8")
    assert "usageTraceHtml(r, clientLabel)" in js
    assert "${clientCell}" in row
    assert ">详情</button>" not in js
    assert 'class="muted acct-name"' in js


def test_narrow_viewports_stay_a_table_not_labeled_cards():
    """≤1100px 也是同一张表：不隐藏 thead、不把 tr/td 改成 block/grid。"""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert re.search(
        r'<div class="[^"]*log-table-card[^"]*"[^>]*>\s*<table>\s*<thead>', html
    ), "log-table-card 和 table 之间不能插入 wrapper（会改变 sticky 滚动容器）"

    media = re.sub(r"[\s;]+", "", _media_body("1100px"))
    for banned in (
        "thead{display:none}",
        "display:block",
        "display:grid",
        "content:attr(data-label)",
        "grid-template-columns",
    ):
        assert banned not in media, f"窄屏不能退回卡片布局：{banned}"

    # 窄屏列宽改成百分比（表格始终 100% 宽，不产生横向滚动）。
    assert "width:12%" in media
    assert "width:22%" in media
    assert "width:7%" in media
    # 表头文字超宽时同样省略，而不是用 nowrap 把表格撑宽。
    assert "overflow:hidden" in media and "text-overflow:ellipsis" in media


def test_real_browser_layout_at_breakpoint_boundaries():
    module = os.environ.get("BUDDY_PLAYWRIGHT_MODULE")
    chrome = os.environ.get("BUDDY_CHROME_PATH")
    if not module or not chrome:
        pytest.skip("set BUDDY_PLAYWRIGHT_MODULE and BUDDY_CHROME_PATH for offline Chrome checks")

    result = subprocess.run(
        ["node", str(pathlib.Path(__file__).with_name("log_table_layout_browser.cjs"))],
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    measured = json.loads(result.stdout)
    assert [item["viewport"] for item in measured] == [1198, 1101, 1100, 1000, 390, 375]
    for item in measured:
        assert item["docScrollX"] <= 1, item
        assert item["tableScrollWidth"] <= item["tableClientWidth"] + 1, item
        # 任何宽度都是表格：表头可见、sticky、fixed 布局
        assert item["tableLayout"] == "fixed", item
        assert item["theadDisplay"] != "none", item
        assert item["thPosition"] == "sticky", item
        assert item["tracePresent"] and item["traceSameLine"], item
        # 紧凑行高：窄屏收紧（一屏 ~18+ 条）；桌面保持用户认可的「原来的表格」
        if item["viewport"] <= 1100:
            assert item["rowHeight"] <= 50, item
            assert item["visibleRowsAt900"] >= 18, item
        else:
            assert item["rowHeight"] <= 60, item
            assert item["visibleRowsAt900"] >= 15, item


def test_provider_and_account_name_stay_inline():
    """通道名与 (账号) 同一行横向显示，账号不再独占一行缩进。"""
    cell = _decl_block(".provider-cell")
    assert "flex-direction:row" in cell
    assert "align-items:center" in cell
    acct = _decl_block(".acct-name")
    assert "display:block" not in acct
    assert "margin-left:0" in acct.replace(" ", "")
