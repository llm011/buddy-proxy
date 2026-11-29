"""全局设置应在菜单右侧，窄屏不能随菜单被挤到下一行。"""
from html.parser import HTMLParser
from pathlib import Path
import re

STATIC = Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"


class TopbarParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []
        self.controls = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "topbar-row" in attrs.get("class", "").split():
            self.controls.append("row")
        if self.stack and self.stack[-1] == ("div", "topbar-row"):
            self.controls.append(attrs.get("id") or tag)
        if tag not in {"meta", "link", "input", "br", "hr", "img", "stop", "path", "rect", "circle"}:
            self.stack.append((tag, attrs.get("class", "")))

    def handle_endtag(self, tag):
        if self.stack and self.stack[-1][0] == tag:
            self.stack.pop()


def test_settings_is_last_topbar_control_outside_header():
    parser = TopbarParser()
    parser.feed((STATIC / "index.html").read_text())
    assert parser.controls == ["row", "header", "nav", "ui-settings-toggle"]


def test_topbar_centers_menu_and_keeps_settings_in_mobile_first_row():
    css = (STATIC / "style.css").read_text()
    assert "grid-template-columns: auto minmax(0, 1fr) auto" in css
    tabs = re.search(r"\.topbar-row \.tabs\s*\{([^}]+)\}", css).group(1)
    assert "justify-self: center" in tabs and "overflow-x: auto" in tabs
    assert "max-width: 100%" in tabs and "min-width: 0" in tabs
    mobile = css[css.index("@media (max-width: 1000px)"):]
    assert "#ui-settings-toggle { grid-column: 2; grid-row: 1; }" in mobile
    assert ".topbar-row .tabs { grid-column: 1 / -1; grid-row: 2; }" in mobile
