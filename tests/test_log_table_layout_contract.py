"""请求日志表格的列宽与窄屏卡片布局契约。

桌面端用 fixed table layout，把长模型名/账号/客户端名限制在单元格内省略；
1100px 以下改成卡片，避免固定短列与长文本的固有最小宽度把整页撑出横向滚动。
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

LABELS = ["时间", "通道", "模型", "客户端", "TTFT", "总耗时", "Tokens", "积分", "状态"]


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
    assert "flex:00auto" in trigger.replace(" ", "")

    tokens = _decl_block(".token-line")
    assert "display:flex" in tokens
    assert "justify-content:flex-end" in tokens


def test_row_template_exposes_nine_labels_and_preserves_tooltips():
    js = (STATIC / "chart_log.js").read_text(encoding="utf-8")
    row = _row_template()
    assert row.count('data-label=') == 9
    for label in LABELS:
        assert f'data-label="{label}"' in row, f"日志行缺少窄屏标签：{label}"

    assert 'title="${esc(r.model)}"' in row
    assert 'data-tip="${esc(tokTip)}"' in row
    assert "const traceBtn = usageTraceHtml(r);" in js
    assert "${traceBtn}" in row
    assert 'class="muted acct-name"' in js


def test_narrow_viewports_become_labeled_cards_without_wrapper():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert re.search(
        r'<div class="[^"]*log-table-card[^"]*"[^>]*>\s*<table>\s*<thead>', html
    ), "log-table-card 和 table 之间不能插入 wrapper（会改变 sticky 滚动容器）"

    media = re.sub(r"[\s;]+", "", _media_body("1100px"))
    assert ".log-table-cardthead{display:none}" in media
    assert ".log-table-cardtbody#recenttd{display:grid" in media
    assert "content:attr(data-label)" in media
    assert 'td[colspan="9"]' in media
    assert ".log-table-card.log-status.tag{justify-self:start}" in media
    assert ".log-table-card.client-cell{align-items:flex-start}" in media
    assert ".log-table-card.log-model,.log-table-card.provider-name,.log-table-card.acct-name,.log-table-card.client-name{" in media
    assert "white-space:normal" in media
    assert "overflow-wrap:anywhere" in media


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

    desktop = {item["viewport"]: item for item in measured if item["viewport"] > 1100}
    for width, item in desktop.items():
        assert item["tableLayout"] == "fixed", item
        assert item["theadDisplay"] != "none", item
        assert item["thPosition"] == "sticky", item
        assert item["modelClipped"], item
        assert item["traceSameLine"], item

    cards = {item["viewport"]: item for item in measured if item["viewport"] <= 1100}
    for width, item in cards.items():
        assert item["theadDisplay"] == "none", item
        assert "时间" in item["labelBefore"], item
        assert item["statusJustifySelf"] == "start", item
        assert item["statusWidth"] < item["statusCellWidth"] - 2, item
        assert item["tracePresent"] and item["traceSameLine"], item
        assert item["cardTextOverflow"] <= 1, item
