"""界面设置弹窗的真实浏览器检查（页签开关 + ? 图标 tooltip）。

``ui_settings_browser.cjs`` 在离线 Chromium 里加载真实的静态文件并量出实际
渲染结果，这里断言测量值。与 ``test_ui_optional_media_tabs.py``（node 里跑
JS 片段）的分工：那边验逻辑，这边验**浏览器里真正渲染出来的样子**——
CSS 文本断言证明不了的东西。

典型例子：禁用行里的 ? 图标。曾写成 ``.ui-ctl-row.disabled .ui-help { opacity: 1 }``，
CSS 契约测试全绿，但父行的 ``opacity: .62`` 作用于整个子树，图标实际仍被压到
约 62%（截图里明显发灰）。只有量实际渲染值才拦得住。

没有浏览器时整组跳过（CI 无 Chromium）：

    BUDDY_PLAYWRIGHT_MODULE=<playwright 模块路径> \\
    BUDDY_CHROME_PATH=<Chromium 可执行文件> pytest tests/test_ui_settings_browser.py
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess

import pytest

_MAX_ROW_HEIGHT_PX = 28   # 单行控件行：复选框 20px + 上下余量；长说明会把行撑到 40px+


@pytest.fixture(scope="module")
def measured():
    module = os.environ.get("BUDDY_PLAYWRIGHT_MODULE")
    chrome = os.environ.get("BUDDY_CHROME_PATH")
    if not module or not chrome:
        pytest.skip("set BUDDY_PLAYWRIGHT_MODULE and BUDDY_CHROME_PATH for offline Chrome checks")
    result = subprocess.run(
        ["node", str(pathlib.Path(__file__).with_name("ui_settings_browser.cjs"))],
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_no_page_errors(measured):
    assert measured["errors"] == [], measured["errors"]


# ---- 页签开关 ----

def test_media_tabs_default_to_shown(measured):
    """没存过偏好时两个页签都显示：保留升级前行为。"""
    assert measured["defaultTabs"] == {"videoHidden": False, "imageHidden": False}


def test_dialog_lists_both_switches_and_focusable_help_icons(measured):
    dialog = measured["dialog"]
    assert dialog["title"] == "界面设置"
    for label in ("显示视频生成页签", "显示图片生成页签"):
        assert label in dialog["labels"], dialog["labels"]
    # 三处长说明都收进 ? 图标，且图标可被键盘聚焦
    icons = {icon["id"]: icon for icon in dialog["helpIcons"]}
    assert set(icons) == {"show-speech-help", "ui-tabs-help", "ui-providers-help"}
    for icon_id, icon in icons.items():
        assert icon["tabindex"] == "0", f"#{icon_id} 必须可被键盘聚焦"
        assert icon["role"] == "img", icon_id
        assert icon["hasTip"] and icon["wraps"], f"#{icon_id} 要带可换行的 tooltip 文案"
    assert dialog["strayHintBlock"] is False, "语音依赖说明不应再是常驻文字块"
    # 常态下设置行保持单行高度：长说明没有把行撑高
    assert max(dialog["rowHeights"]) <= _MAX_ROW_HEIGHT_PX, dialog["rowHeights"]


def test_switches_are_independent(measured):
    assert measured["afterHideVideo"] == {"videoHidden": True, "imageHidden": False}
    assert measured["storageAfterHideVideo"] == {"bp-show-video": "0"}, "只写自己的键"
    # 关掉图片后重新打开视频：图片不能跟着一起打开
    assert measured["afterReshowVideo"] == {"videoHidden": False, "imageHidden": True}


def test_switch_state_survives_reload(measured):
    assert measured["afterReload"] == {"videoHidden": False, "imageHidden": True}


def test_hiding_current_tab_falls_back_to_overview(measured):
    assert measured["onVideoBeforeHide"] == "video"
    assert measured["afterHidingCurrent"] == {"active": "overview", "videoPageActive": False}


def test_hidden_tab_cannot_be_reached_directly(measured):
    assert measured["hashToHidden"] == "overview"
    assert measured["directUrlToHidden"] == "overview"


# ---- tooltip ----

def test_tooltip_opens_on_hover_and_closes_on_leave(measured):
    tip = measured["tooltip"]
    assert tip["hover"]["shown"] is True
    assert "关闭后禁止该通道调用" in tip["hover"]["text"]
    assert tip["afterMouseLeave"] == {"shown": False}


def test_tooltip_is_reachable_and_dismissable_by_keyboard(measured):
    tip = measured["tooltip"]
    assert tip["reachedByTab"] is True, "键盘 Tab 必须能走到 ? 图标"
    assert tip["focus"]["shown"] is True
    assert tip["focusRingWidth"] != "0px", "键盘聚焦时要有可见的焦点环"


def test_escape_is_layered_tooltip_first_then_dialog(measured):
    """第一次 Esc 只关提示，第二次才关弹窗。

    两个监听器都挂在 document 上：不拦的话同一次 Esc 会把提示和弹窗一起关掉，
    用户只想关掉挡字的提示，却把整个设置弹窗弄没了。
    """
    tip = measured["tooltip"]
    assert tip["beforeEsc"] == {"tip": True, "dialog": True}
    assert tip["afterEsc1"] == {"tip": False, "dialog": True}, "第一次 Esc 不应关弹窗"
    assert tip["afterEsc2"] == {"tip": False, "dialog": False}
    # 没有提示显示时，Esc 直接关弹窗（原有行为不变）
    assert tip["reopened"]["dialog"] is True
    assert tip["escWithoutTip"] == {"tip": False, "dialog": False}


def test_escape_dismisses_tooltip_when_hover_and_focus_match(measured):
    tip = measured["tooltip"]
    assert tip["beforeCombinedEsc"] == {"tip": True, "dialog": True}
    assert tip["afterCombinedEsc1"] == {"tip": False, "dialog": True}
    assert tip["afterCombinedEsc2"] == {"tip": False, "dialog": False}


# ---- 禁用行里的 ? 图标 ----

def test_help_icon_stays_fully_visible_in_disabled_row(measured):
    """开关因未启用 MiniMax 而不可用时，说明图标不能跟着变淡。

    禁用的 checkbox 聚不了焦，「为什么点不动」只能靠这个图标传达；它若随行
    一起变灰，键盘和读屏用户就看不到原因。
    """
    row = measured["disabledRow"]
    assert row["rowIsDisabled"] is True
    assert row["rowOpacity"] == 1, "带 ? 图标的禁用行必须整行不透明"
    assert row["helpOpacity"] == 1, "? 图标不能跟着禁用行变淡"
    # 控件和文字仍然压暗，用户才看得出这个开关当前不可用
    assert row["labelOpacity"] < 1 and row["hostOpacity"] < 1
    assert row["checkboxTabindex"] == "-1", "禁用的控件不在 Tab 序列里"
    assert row["helpTabindex"] == "0", "图标必须仍在 Tab 序列里"
    assert "先在上面的通道里勾选" in row["helpTip"], "不可用时要给出可操作的说明"
    assert row["focusOpensTip"]["shown"] is True


# ---- 窄屏与触屏 ----

def test_tooltips_wrap_and_stay_in_viewport_on_narrow_screen(measured):
    narrow = measured["narrow"]
    assert narrow["dialogWidth"] <= 390
    for icon_id in ("show-speech-help", "ui-tabs-help", "ui-providers-help"):
        tip = narrow[icon_id]
        assert tip["shown"] is True, icon_id
        assert tip["wraps"] is True, f"#{icon_id} 的说明在窄屏下要换行"
        assert tip["inViewport"] is True, f"#{icon_id} 的 tooltip 超出了视口: {tip}"
        assert tip["width"] <= 390
    assert max(narrow["rowHeights"]) <= _MAX_ROW_HEIGHT_PX, narrow["rowHeights"]


def test_tooltip_opens_on_touch_tap_and_closes_on_tap_elsewhere(measured):
    assert measured["touchTapOpens"]["shown"] is True
    assert measured["touchTapOpens"]["wraps"] is True
    assert measured["touchTapElsewhere"] == {"shown": False}
