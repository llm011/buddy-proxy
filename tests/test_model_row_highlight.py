"""模型行双击高亮：内存态、重渲保留、交互控件不误触。"""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess

import pytest

STATIC = pathlib.Path(__file__).resolve().parents[1] / "src" / "buddy_proxy" / "web" / "static"
STATE = STATIC / "chart_models.js"
RENDER = STATIC / "chart_log.js"
# renderGroups 调一次性置顶的纯函数（topHitOf / orderTopGroups），切片时一起带上
TOP_RE = re.compile(r"window\.MODELS_TOP = \[\];.*?(?=\n// 行内「置顶」)", re.S)

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="需要 node")


def _run(body: str) -> dict:
    state = STATE.read_text(encoding="utf-8")
    render_text = RENDER.read_text(encoding="utf-8")
    render = re.search(r"function renderGroups\(\) \{.*?(?=\nlet RECENT_PAGE)", render_text, re.S)
    top = TOP_RE.search(render_text)
    assert render and top
    script = f"""
const listeners = new Map(), elements = new Map();
function element(id) {{
  if (!elements.has(id)) elements.set(id, {{
    value: '', innerHTML: '', textContent: '', hidden: false, disabled: false,
    classList: {{toggle() {{}}}},
    addEventListener(type, fn) {{
      const k = id + ':' + type;
      if (!listeners.has(k)) listeners.set(k, []);
      listeners.get(k).push(fn);
    }},
    focus() {{}},
    querySelector() {{ return null; }},
  }});
  return elements.get(id);
}}
globalThis.document = {{getElementById: element, querySelector: () => null, querySelectorAll: () => []}};
globalThis.localStorage = {{getItem: () => null, setItem: () => {{}}}};
globalThis.esc = s => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
globalThis.jsq = s => JSON.stringify(s);
globalThis.bareModelId = (id, provider) => {{
  const p = String(provider || ''), s = String(id || '');
  return p && s.startsWith(p + '/') ? s.slice(p.length + 1) : s;
}};
globalThis.fmtMs = ms => ms + 'ms';
globalThis.fmtNum = n => String(n);
globalThis.refreshStickyVars = () => {{}};
globalThis._copyBtnHtml = (provider, model) => `<button data-copy="${{provider}}/${{model}}">复制</button>`;
globalThis.MODELS = {{groups: [
  {{id: 'trae', name: 'Trae', models: [{{id: 'gpt-6', name: 'GPT 6'}}, {{id: 'claude', name: 'Claude'}}]}},
  {{id: 'qoder', name: 'Qoder', models: [{{id: 'gpt-6', name: 'GPT 6'}}]}},
]}};
const window = globalThis;
window.MODELS_TOP = [];
{top.group(0)}
{state}
{render.group(0)}
function fire(id, type, ev) {{ (listeners.get(id + ':' + type) || []).forEach(fn => fn(ev)); }}
function row(key, text) {{
  const r = {{key, text, highlighted: false}};
  r.classList = {{toggle(name, on) {{ if (name === 'highlighted') r.highlighted = !!on; }}}};
  r.querySelector = () => ({{textContent: text}});
  r.closest = () => ({{dataset: {{gid: key.split('/')[0]}}}});
  return r;
}}
function dbl(key, control = null) {{
  const r = row(key, key.split('/').slice(1).join('/'));
  const target = {{closest(sel) {{
    if (control && sel.includes(control)) return {{}};
    if (sel === '#groups tbody tr') return r;
    if (sel === '.group') return {{dataset: {{gid: key.split('/')[0]}}}};
    return null;
  }}}};
  fire('groups', 'dblclick', {{target}});
  return r.highlighted;
}}
{body}
"""
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_real_browser_double_click_highlight_and_refresh_clear():
    import os

    module = os.environ.get("BUDDY_PLAYWRIGHT_MODULE")
    chrome = os.environ.get("BUDDY_CHROME_PATH")
    if not module or not chrome:
        pytest.skip("set BUDDY_PLAYWRIGHT_MODULE and BUDDY_CHROME_PATH for offline Chrome checks")
    proc = subprocess.run(
        ["node", str(pathlib.Path(__file__).with_name("model_highlight_browser.cjs"))],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = json.loads(proc.stdout)
    assert out["rerenderPreserved"] and out["refreshCleared"] and out["toggleOff"]
    assert out["highlightBackground"] in {"rgba(216, 182, 100, 0.13)", "rgba(216, 182, 100, 0.17)"}


def test_double_click_toggles_and_rerender_preserves_memory_state():
    out = _run(r"""
const first = dbl('trae/gpt-6');
renderGroups();
const html = element('groups').innerHTML;
const preserved = /<tr class="highlighted">\s*<td data-model-key="trae\/gpt-6"/.test(html);
const other = /<tr class="highlighted">\s*<td data-model-key="qoder\/gpt-6"/.test(html);
const second = dbl('trae/gpt-6');
console.log(JSON.stringify({first, preserved, other, second, size: HIGHLIGHTED_MODELS.size}));
""")
    assert out == {"first": True, "preserved": True, "other": False, "second": False, "size": 0}


@pytest.mark.parametrize("control", ["button", "input", "summary", "a"])
def test_double_click_on_controls_does_not_highlight(control):
    out = _run(f"console.log(JSON.stringify({{highlighted: dbl('trae/gpt-6', {json.dumps(control)})}}));")
    assert out["highlighted"] is False
