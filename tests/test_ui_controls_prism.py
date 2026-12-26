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

import pytest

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


def test_prism_controlled_checked_toggles_four_times():
    """PR #625 线上回归：mountSwitch/mountCheckbox 的 `checked` 是受控 prop。

    React 会把 `input.checked` 强制回挂载时的布尔值。若不重挂，第一次点击只
    触发一次 onChange 且 UI 不动，第二次起 onClick 不再触发 onChange（因为
    React 认为值没变）——表现就是「点一下切了主题但圆点没动，再点没反应」。
    适配层必须在每次用户切换后重挂 Prism 组件（把新的 checked 传进去）。
    """
    import json, shutil, subprocess

    if shutil.which("node") is None:
        pytest.skip("需要 node")

    js = r"""
const fs = require('fs');
globalThis.window = globalThis;
// 最小 DOM：够 ui_controls.js 跑 Prism 分支即可（只走 callbacks，不查真实 DOM）
function makeEnv() {
  const host = { innerHTML: '', isConnected: true, querySelector: () => null,
                 querySelectorAll: () => [] };
  let root = null;
  const log = [];
  // 模拟真实 mountSwitch：受控 checked + wrapper 内部 useState（只有非受控才更新）。
  // 关键复刻：受控时 input.checked 永远等于挂载时的 checked；React 在 onClick 后
  // 认为值未变，下一次点击**不会再触发** onChange。
  function makeMount(kind) {
    return function (container, opts) {
      const checked0 = opts.checked !== undefined ? !!opts.checked
                      : !!opts.defaultChecked;
      let alive = true;
      const state = { checked: checked0, aria: checked0 ? 'true' : 'false' };
      const input = {
        get checked() { return state.checked; },
        set checked(v) { /* 受控：忽略外部写入 */ },
        click() {
          if (!alive) return;
          const next = !state.checked;
          if (opts.checked !== undefined) {
            // 受控路径：onChange 被调用一次，但值没被外部更新 → React 下一次
            // 不会再认为点击改变了值（复刻「第二次点无效」）
            if (state.fired !== true) { state.fired = true; opts.onCheckedChange?.(next); }
            else { /* 被 React 还原为受控值，无 onChange */ }
            return;
          }
          state.checked = next;
          opts.onCheckedChange?.(next);
        },
        addEventListener() {},
        getAttribute(k) { return k === 'aria-checked' ? state.aria : null; },
      };
      container.querySelector = (s) => (s.includes('input') ? input : null);
      const unmount = () => { alive = false; root = null; };
      root = { input, state };
      log.push(['mount', kind, opts.checked, state.checked]);
      return Promise.resolve(unmount);
    };
  }
  window.prismUI = { prismReady: () => Promise.resolve(true),
                     mountSwitch: makeMount('switch'),
                     mountCheckbox: makeMount('checkbox') };
  return { host, log, get root() { return root; } };
}
const ui = fs.readFileSync(process.env.UI_CONTROLS_JS, 'utf8');
const env = makeEnv();
globalThis.document = { getElementById: () => null, addEventListener() {} };
eval(ui);
const changes = [];
const ctl = window.renderPrismSwitch(env.host, {
  checked: true,
  onChange: (on) => changes.push(on),
});
(async () => {
  await new Promise(r => setTimeout(r, 20));
  const seq = [];
  for (let i = 0; i < 4; i++) {
    const input = env.host.querySelector('input');
    input.click();
    await new Promise(r => setTimeout(r, 20));
    seq.push({ ctl: ctl.checked, changes: changes.slice(), rootChecked: env.root && env.root.state.checked });
  }
  console.log(JSON.stringify({ seq, mounts: env.log.filter(x => x[0] === 'mount').length }));
})();
"""
    import os
    proc = subprocess.run(
        ["node", "-e", js],
        capture_output=True, text=True, timeout=30,
        env={**os.environ, "UI_CONTROLS_JS": str(STATIC / "ui_controls.js")},
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    seq = out["seq"]
    # 4 次点击：onChange 依次 false / true / false / true，每次 ctl 与实际一致
    assert [s["changes"] for s in seq] == [
        [False], [False, True], [False, True, False], [False, True, False, True],
    ], seq
    # 每次状态翻转都要重挂一次（mount 次数 ≥ 4 次翻转）
    assert out["mounts"] >= 4, out
