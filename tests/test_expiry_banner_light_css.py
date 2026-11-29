"""到期告警横幅的亮色主题配色契约。

2026-11-29 用户报障：亮色主题下额度页顶部横幅里粉底上的粉字看不清。
像素实测：横幅底 #fef3c7，而 ``.eb-badge`` / ``.eb-urgent`` 的文字仍是
暗色主题的 ``#ffd0d0``——对比度约 1:1。根因有二：

1. 亮色覆盖块第二条选择器写漏了通配符（``.expirybar`` 没有 ``*``），
   只覆盖到自身和几个单列的选择器；
2. 即便补上 ``*``，``.expirybar .eb-badge.low``（0-2-2）仍比
   ``[data-theme] .expirybar *``（0-2-1 + 属性选择器）高一档特异性，
   亮色规则压不过徽标自己的粉色声明。

这些只存在于 style.css，JS 测试拦不住；这里按「 selectors 存在且顺序正确」
锁死，改掉任意一条测试当场红。
"""

from __future__ import annotations

import pathlib
import re

STYLE_CSS = pathlib.Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static/style.css"


def _css_without_comments() -> str:
    return re.sub(r"/\*.*?\*/", "", STYLE_CSS.read_text(encoding="utf-8"), flags=re.S)


def test_light_expiry_override_covers_all_descendants():
    """亮色覆盖必须带 ``.expirybar *``——漏了通配符的后代全留在粉字。"""
    css = _css_without_comments()
    assert re.search(
        r'\[data-theme="light"\] \.expiring-banner \*,\s*'
        r'\[data-theme="light"\] \.warn-banner \*,\s*'
        r'\[data-theme="light"\] \.expirybar \*',
        css,
    ), "亮色到期横幅覆盖缺少 .expirybar * 通配项"


def test_light_badge_override_beats_dark_pink():
    """徽标/紧急标签要显式给亮色配色，特异性压过暗色的 #ffd0d0。"""
    css = _css_without_comments()
    m = re.search(
        r'\[data-theme="light"\] \.expirybar \.eb-badge,\s*'
        r'\[data-theme="light"\] \.expirybar \.eb-urgent\s*\{([^}]*)\}',
        css,
    )
    assert m, "找不到亮色 .eb-badge/.eb-urgent 覆盖块"
    decl = m.group(1)
    assert re.search(r"color\s*:\s*#991b1b", decl), "徽标亮色字色必须换深红"
    assert "#ffd0d0" not in decl, "亮色徽标不允许残留暗色粉字"


def test_dark_pink_only_in_dark_scoped_rules():
    """``#ffd0d0`` 只允许出现在暗色横幅规则里——亮色规则里出现即回归。"""
    css = _css_without_comments()
    for m in re.finditer(r"[^{}]*\{[^}]*#ffd0d0[^}]*\}", css):
        block = m.group(0)
        assert "[data-theme=\"light\"]" not in block, (
            f"亮色规则里出现 #ffd0d0: {block.strip()[:80]}"
        )
