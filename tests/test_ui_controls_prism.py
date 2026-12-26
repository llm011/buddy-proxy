"""Prism Switch / Checkbox 适配层（ui_controls.js）的静态契约。

界面里原生 checkbox 与手写开关已换成 Prism Switch / Checkbox。调用方统一走
``static/ui_controls.js`` 的 ``renderPrismSwitch(host, opts)`` /
``renderPrismCheckbox(host, opts)``：

1. 优先用 ``window.prismUI.mountSwitch`` / ``mountCheckbox``（由 prism_bridge.js
   在 feat/prism-27-mounts 里挂出，返回 Promise<卸载函数>）；
2. bridge 还没合入 / 模块加载失败 / ``mount*`` 不存在时，自动退回
   ``prism-ui.css`` 同款 class 的原生外壳，点击与禁用行为一致；
3. 页面脚本里不能再残留原生 ``<input type="checkbox">``（业务 HTML / JS 模板），
   读值不再依赖 ``.checked`` DOM 读取。
"""
from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/buddy_proxy/web/static"

_BUSINESS_JS = sorted(
    p for p in STATIC.glob("*.js")
    if not p.name.startswith("prism-") and p.name != "ui_controls.js"
)
_HTML = (STATIC / "index.html").read_text(encoding="utf-8")


def test_business_templates_have_no_native_checkbox_left():
    """所有业务 JS 模板与 index.html 都不再直接写 <input type="checkbox">。"""
    offenders = []
    for path in [*_BUSINESS_JS]:
        text = path.read_text(encoding="utf-8")
        if re.search(r'<input[^>]*type="checkbox"', text):
            offenders.append(path.name)
    if re.search(r'<input[^>]*type="checkbox"', _HTML):
        offenders.append("index.html")
    assert not offenders, f"还在模板里写原生 checkbox: {offenders}"


def test_index_loads_ui_controls_before_business_scripts():
    assert '<script src="/ui/ui_controls.js"></script>' in _HTML
    assert _HTML.index("ui_controls.js") < _HTML.index("app.js")
    assert _HTML.index("prism_bridge.js") < _HTML.index("ui_controls.js")


def test_adapter_has_prism_first_with_native_fallback():
    js = (STATIC / "ui_controls.js").read_text(encoding="utf-8")
    assert "renderPrismSwitch" in js and "renderPrismCheckbox" in js
    assert "mountSwitch" in js and "mountCheckbox" in js
    assert "prismReady" in js
    # 原生兜底使用与 prism-ui.css 同款 class
    assert "prism-switch" in js and "prism-checkbox-input" in js and "prism-inline" in js
    # 卸载生命周期：挂载返回的 unmount 要登记并能在 destroy / 重挂时调用
    assert "unmount" in js and "destroy" in js
    assert "window.uiControls" in js


def test_settings_modal_hosts_and_disposal():
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert 'id="ui-theme-host"' in app
    assert 'id="show-runninghub-host"' in app
    assert 'id="show-speech-host"' in app
    assert 'id="prov-check-${esc(p.id)}"' in app
    # 重开弹窗前要销毁上一轮挂载，避免 React root 泄漏
    assert "disposeUiSettingsControls()" in app
    assert "UI_SETTINGS_CONTROLS" in app
    # 通道勾选回调仍然走 toggleProvider
    assert "onChange: (on) => toggleProvider(p.id, on)" in app
    # 旧的 .ui-switch 手写样式已从 app.js / style.css 删除
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert ".ui-switch:checked::after" not in css
    assert ".ui-switch {" not in css


def test_old_handwritten_switch_gone_from_style_css():
    """旧 .ui-switch 的圆点在 38×22 盒子里 translateX(16px) 会裁掉上沿（owner 截图）。"""
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert "translateX(16px)" not in css.split(".ui-switch-row", 1)[1][:600]


def test_all_callsites_route_through_ui_controls():
    expected = {
        "app.js": "mountUiSettingControl",
        "chart_log.js": "mountGroupEnableControls",
        "benefits_accounts.js": "mountProviderToggles",
        "benefits.js": "syncAutoCheckinControl",
        "log_reconcile.js": "mountReconcileChecks",
        "media.js": "_mgMountCheckControls",
        "release_toast.js": "mountReleaseForceControl",
        "app_generic_relays.js": "mountGenericCapControls",
    }
    for name, marker in expected.items():
        text = (STATIC / name).read_text(encoding="utf-8")
        assert marker in text, f"{name} 缺 {marker}"
        assert "renderPrism" in text, f"{name} 没有调 renderPrism*"
