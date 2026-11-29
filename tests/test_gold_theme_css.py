"""深色「尊贵金」主题的 CSS 契约。

2026-11-29 用户给参考图，要求暗黑主题整体换成金色调：背景近黑、卡片更深、
文字与强调取金、边框线取暗金。之前深色主题是「灰白高对比」（#fafafa 强调
+ rgba(255,255,255,*) 线条），这些颜色有的走 token、有的大量散落硬编码
（tab.active、按钮、primary、tooltip、ghost 边框……共 30+ 处），只改
:root 变量会漏一大片「灰白残影」。

这里锁三件事：
1. ``:root`` 的主题 token 必须是金系值（改回灰白当场红）；
2. 曾散落硬编码的高发位置必须引用 token（不再出现旧灰白值）；
3. ``--gold`` 派生族齐全——--gold/--gold-soft/--gold-dim/--gold-deep/
   --line-soft 缺一个，后面的替换引用就会静默失效。
"""

from __future__ import annotations

import pathlib
import re

STYLE_CSS = pathlib.Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static/style.css"
INDEX_HTML = pathlib.Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static/index.html"

GOLD = "#d8b664"
GOLD_SOFT = "#dfc084"
GOLD_DEEP = "#2d2616"
BG = "#17191a"


def _css() -> str:
    return re.sub(r"/\*.*?\*/", "", STYLE_CSS.read_text(encoding="utf-8"), flags=re.S)


def _root_block() -> str:
    css = _css()
    m = re.search(r":root\s*\{([^}]*)\}", css)
    assert m, "找不到 :root 块"
    return m.group(1)


def test_root_tokens_are_gold_family():
    root = _root_block()
    for name, value in [
        ("--bg", BG), ("--accent", GOLD), ("--gold", GOLD),
        ("--gold-soft", GOLD_SOFT), ("--gold-deep", GOLD_DEEP),
        ("--warn", GOLD),
    ]:
        assert re.search(rf"{re.escape(name)}\s*:\s*{re.escape(value)}\b", root), (
            f"{name} 必须保持尊贵金 token {value}"
        )
    # 线条必须取金的半透明，而不是白色
    assert "rgba(216, 182, 100" in root, "--line/--line-soft 必须取金系"


def test_old_grey_whites_gone_from_dark_scope():
    """旧深色主题的灰白高对比值不允许再出现在非 light 规则里。"""
    css = _css()
    dark_css = "\n".join(
        line for line in css.splitlines()
        if 'data-theme="light"' not in line
    )
    for legacy in ["#fafafa", "#f4f4f5", "#a1a1aa", "#27272a", "#3f3f46", "#e4e4e7",
                   "#18181b", "#09090b", "#141418", "#1c1c22"]:
        assert legacy not in dark_css, f"深色语境里残留旧灰白色 {legacy}"


def test_hardcoded_white_lines_replaced_by_tokens():
    """分割线/边框的 rgba(255,255,255,*) 残影必须清零（light 规则除外）。"""
    css = _css()
    occurrences = [
        (i, line) for i, line in enumerate(css.splitlines(), 1)
        if re.search(r"rgba\(255,\s?255,\s?255", line)
        and 'data-theme="light"' not in line
    ]
    assert not occurrences, f"白色线条残留在行: {occurrences[:3]}"


def test_legacy_blue_accent_gone():
    """旧蓝色 accent rgba(79,140,255,*) 残留必须清零。

    2026-11-30 用户实报「很多按钮的边不按主题色来」（设置按钮边框等）：
    金色主题上线时 CSS 里还有 17+ 处旧蓝 accent 硬编码（悬浮、选中、
    focus 光圈、签到待签态……），它们不经 token、换主题不跟随。全部替换
    为金系 rgba(216,182,100,*)；以后 accent 一律走 var(--accent)。
    通道品牌色（ui_format.js PCOLORS）是图表辨识色，不属于主题残留。
    """
    css = _css()
    assert "rgba(79,140,255" not in css, "CSS 里不允许残留旧蓝色 accent"


def test_gold_tokens_complete():
    root = _root_block()
    # 派生族每个都要被用上：定义了没人用的 token 是死代码，读的人会以为
    # 它在别处生效（--gold-dim 曾这样定义后零引用，已删）。
    css = _css()
    for name in ["--gold", "--gold-soft", "--gold-deep", "--line-soft"]:
        assert re.search(rf"{re.escape(name)}\s*:", root), f"缺少金系派生 token {name}"
        uses = len(re.findall(rf"var\({re.escape(name)}\)", css))
        assert uses >= 1, f"{name} 定义了但没有任何使用点"


def test_key_components_use_gold_tokens():
    """散落硬编码的高发位置必须引用 token：active 页签、选中胶囊、主按钮。"""
    css = _css()
    m = re.search(r"\.tab\.active\s*\{([^}]*)\}", css)
    assert m and "var(--gold)" in m.group(1), ".tab.active 要用 --gold"
    m = re.search(r"\.rb-btn\.active\s*\{([^}]*)\}", css)
    assert m and "var(--gold)" in m.group(1) and BG in m.group(1), (
        ".rb-btn.active 应为金底 + 深字（金底上不能用白字）"
    )
    m = re.search(r"button\.primary\s*\{([^}]*)\}", css)
    assert m and "var(--accent)" in m.group(1), "button.primary 强调色走 --accent"


def test_logo_and_favicon_follow_theme():
    """logo/favicon 的渐变与底色同步换金，否则金主题页上挂一个蓝绿 logo。"""
    html = INDEX_HTML.read_text(encoding="utf-8")
    assert "#a5b4fc" not in html and "#34d399" not in html, "logo 渐变不该再是蓝绿"
    assert GOLD in html, "logo 应含主金色"
    fav = (INDEX_HTML.parent / "favicon.svg").read_text(encoding="utf-8")
    assert GOLD in fav and "#a5b4fc" not in fav, "favicon 同步金系"
