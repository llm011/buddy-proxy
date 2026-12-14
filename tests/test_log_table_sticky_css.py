"""请求日志表头吸顶的 CSS/HTML 契约。

长列表滚下去时列名要一直贴在顶栏下方。两处约定缺一不可：
- 表格卡片带 ``log-table-card`` 类（样式挂在这个类上，丢了类表头就不吸顶）；
- ``thead th`` 的 sticky 偏移用 ``--top-h`` 且带不透明背景（否则内容会从表头
  透出来，或者被顶栏盖住）。
"""

from __future__ import annotations

import pathlib
import re

STATIC = pathlib.Path(__file__).resolve().parents[1] / "src" / "buddy_proxy" / "web" / "static"


def _css_without_comments() -> str:
    return re.sub(r"/\*.*?\*/", "", (STATIC / "style.css").read_text(encoding="utf-8"), flags=re.S)


def _decl_block(selector: str) -> str:
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", _css_without_comments())
    assert m, f"style.css 里找不到 {selector} 的声明块"
    return m.group(1)


def test_log_table_card_has_class():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    m = re.search(r'<div class="([^"]*log-table-card[^"]*)"[^>]*>\s*<table>\s*<thead>', html)
    assert m, "日志表格卡片必须带 log-table-card 类（吸顶样式挂在它上面）"


def test_log_table_header_is_sticky_under_topbar():
    decl = _decl_block(".log-table-card thead th")
    assert re.search(r"position\s*:\s*sticky", decl), "日志表头必须 sticky"
    assert re.search(r"top\s*:\s*var\(--top-h", decl), "表头应贴在顶栏下沿（--top-h）"
    assert re.search(r"background\s*:", decl), "表头必须有不透明背景，避免滚动内容透出"


def test_log_table_card_is_flush_without_white_inset():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    tag = re.search(r'<div class="[^"]*log-table-card[^"]*"[^>]*>', html)
    assert tag, "日志表格卡片必须带 log-table-card 类"
    assert "padding" not in tag.group(0), "日志卡片不能在行内留内边距，否则表头四周会露出白边"
    decl = _decl_block(".log-table-card")
    assert re.search(r"padding\s*:\s*0", decl), "日志卡片必须贴边（padding: 0）"
