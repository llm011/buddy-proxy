"""模型页一次性置顶：前端排序、行内入口与「一次性」语义的静态 + 运行契约。

用户 2026-12-19 的要求：「直接让它跑到第一位，不用固定，就是一次性的改动」。
这里钉的就是三条最容易被「优化」掉的性质：

- 置顶只改**展示顺序**，不改 ``MODELS.groups`` 的原始数据；
- 置顶是通道级的：那一行所在的通道块整体提前，行在块内提前；
- 后端下发的是消费式列表（读一次就清空），所以前端不应该把它标成持久状态。

另有一条真实浏览器测试（``model_list_top_browser.cjs``）：无 playwright 的机器
当环境变量缺失时 skip（与 ``test_model_row_highlight`` 同一套）。
"""
from __future__ import annotations

import json
import pathlib
import shutil
import subprocess

import pytest

STATIC = pathlib.Path(__file__).resolve().parents[1] / "src" / "buddy_proxy" / "web" / "static"
_CHART = (STATIC / "chart_log.js").read_text(encoding="utf-8")

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="需要 node 跑前端 JS（CI 有，本机可选）")


def _run_js(body: str) -> dict:
    """加载完整 chart_log.js，用最小 DOM 桩执行排序和置顶动作。"""
    script = r"""
// chart_log.js 把一次性置顶存在 window.MODELS_TOP 上（页面里 page.evaluate /
// 内联 onclick 读的就是这一份），node 里补一个最小的 window。
const window = globalThis;
const elements = {
  'groups': {innerHTML: '', addEventListener: () => {}},
  'model-summary': {textContent: ''},
  'hidden-models-btn': {textContent: ''},
  'trae-max-mode-wrap': null, 'trae-max-mode': null,
  'model-search': {value: '', addEventListener: () => {}},
  'model-search-clear': {hidden: true, addEventListener: () => {}},
};
const document = {getElementById: id => elements[id] || null,
                  querySelectorAll: () => [], addEventListener: () => {}};
const localStorage = {getItem: () => null, setItem: () => {}};
let COLLAPSED = new Set();
let MODEL_QUERY = '';
const group = (id, names) => ({id, name: id, health: {}, models: names.map(n => ({id: n}))});
let MODELS = {groups: [group('alpha', ['z-model', 'a-model']), group('beta', ['m-model'])],
              hidden_models: []};
const calls = [];
const toasts = [];
const refreshed = [];
function bareModelId(id, provider) { return String(id).replace(new RegExp('^' + provider + '/'), ''); }
function esc(v) { return String(v ?? ''); }
function jsq(v) { return esc(JSON.stringify(String(v ?? ''))); }
function fmtMs(ms) { return String(ms); }
function toast(message, error = false) { toasts.push({message, error}); }
async function api(path, options) {
  calls.push({path, payload: JSON.parse(options.body)});
  return {ok: true, created_order: false};
}
async function ensureData(key, force) { refreshed.push([key, force]); }
// renderGroups 行模板依赖的页面级全局（chart_models.js / app.js 提供）
const HIGHLIGHTED_MODELS = new Set();
function modelHighlightKey(provider, model) { return provider + '/' + model; }
function _copyBtnHtml() { return ''; }
function refreshStickyVars() {}
function runTest() {}
function closeRowMenus() {}
""" + _CHART + "\n(async () => {\n" + body + r"""
})().catch(error => { console.error(error && error.stack || error); process.exit(1); });
"""
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr[:3000]}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_pinned_group_and_row_float_without_mutating_source_data():
    out = _run_js(r"""
const before = MODELS.groups.map(g => g.id);
MODELS.pinned_top = [{provider: 'beta', model: 'm-model'}];
renderGroups();
const html = elements['groups'].innerHTML;
MODELS.pinned_top = [];
renderGroups();
const restored = elements['groups'].innerHTML;
console.log(JSON.stringify({
  before, afterSource: MODELS.groups.map(g => g.id), html, restored,
  groupOrder: Array.from(html.matchAll(/class="group[^"]*" data-gid="([^"]+)"/g), m => m[1]),
  // 组头要看到 📌 标记：class 里带 model-top-group，组头里有 📌 置顶。
  // 向左多取一点把 <div class="group…"> 的 class 也圈进来。
  betaHead: html.slice(Math.max(0, html.indexOf('data-gid="beta"') - 200),
                      html.indexOf('data-gid="beta"') + 1500),
}));
""")
    assert out["before"] == ["alpha", "beta"], "置顶不得原地改写数据源"
    assert out["afterSource"] == ["alpha", "beta"]
    assert out["groupOrder"] == ["beta", "alpha"], "置顶行所在通道块整体提到最前"
    assert 'model-top-group' in out["betaHead"] and '📌 置顶' in out["betaHead"]
    assert "model-top" in out["html"], "置顶行要有可辨识样式"
    # 消费式：下一轮不带 pinned_top 就回到原顺序、原样式
    assert 'model-top' not in out["restored"]
    assert out["restored"].index('data-gid="alpha"') < out["restored"].index('data-gid="beta"')


def test_rows_inside_pinned_group_come_first_in_order():
    out = _run_js(r"""
MODELS.pinned_top = [{provider: 'alpha', model: 'z-model'},
                     {provider: 'alpha', model: 'a-model'}];
const ordered = orderTopGroups(MODELS.groups);
renderGroups();  // 行顺序在渲染后的 HTML 里
console.log(JSON.stringify({
  order: ordered.map(g => g.id),
  rows: Array.from(elements['groups'].innerHTML.matchAll(/<span class="mono">([^<]+)<\/span>/g), m => m[1]),
}));
""")
    assert out["order"] == ["alpha", "beta"]
    assert out["rows"] == ["z-model", "a-model", "m-model"]


def test_row_action_posts_provider_and_bare_model_then_refetches():
    out = _run_js(r"""
await modelMoveToTopFromRow('alpha', 'alpha/z-model');
const shown = elements['groups'].innerHTML;
console.log(JSON.stringify({calls, toasts, refreshed, shown: shown.includes('model-top')}));
""")
    assert out["calls"] == [{"path": "/ui/api/model-order/top",
                             "payload": {"provider": "alpha", "model": "z-model"}}]
    assert out["toasts"] == [{"message": "已置顶 z-model（一次性：下次刷新自动恢复）",
                              "error": False}]
    assert ["models", True] in out["refreshed"]
    assert out["shown"] is True, "点完立刻能看到置顶效果，不必等 30 秒刷新"


def test_row_menu_exposes_top_action():
    assert "modelMoveToTopFromRow(" in _CHART
    assert ">置顶</button>" in _CHART
    assert "下次刷新自动恢复" in _CHART, "按钮提示要说清是一次性的"
    # 「加入顺序」仍是独立动作：置顶不改候选顺序，两者不能合并
    assert "orderAppendFromRow(" in _CHART


def test_real_browser_one_shot_top_moves_first_then_restores():
    """离线真实浏览器：点行内「置顶」→ 组提前 + 📌 + 左侧竖条；下一轮刷新恢复。"""
    import os

    module = os.environ.get("BUDDY_PLAYWRIGHT_MODULE")
    chrome = os.environ.get("BUDDY_CHROME_PATH")
    if not module or not chrome:
        pytest.skip("set BUDDY_PLAYWRIGHT_MODULE and BUDDY_CHROME_PATH for offline Chrome checks")
    proc = subprocess.run(
        ["node", str(pathlib.Path(__file__).with_name("model_list_top_browser.cjs"))],
        capture_output=True, text=True, timeout=90,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["movedFirst"] and out["called"] == 1
    assert out["restore"] == ["alpha", "beta"]
