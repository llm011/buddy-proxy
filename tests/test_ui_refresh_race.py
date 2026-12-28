"""app.js 刷新机制（ensureData）的写后刷新竞态。

写操作（如 antigravity 顺位调整）后的 force 刷新若撞上「写之前发起、还在飞」
的同键请求，旧实现直接返回那发旧 promise——它的结果被世代守卫作废成 null，
本次刷新白跑，界面停留旧值直到下轮 30s 轮询。修复：等在飞落定后补一发
真正的重取。用 node 加载 app.js 的刷新机制切片（api → currentTab）做行为
断言（仿 test_antigravity_panel_ui 的 node 桩法）。
"""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess

import pytest

STATIC = pathlib.Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"
APP_JS = STATIC / "app.js"
API_JS = STATIC / "ui_api.js"
RUN_TEST_JS = STATIC / "app_run_test.js"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="需要 node 跑前端 JS（CI 有，本机可选）"
)

# 刷新机制切片：GET_INFLIGHT/api() → currentTab()（render/renderAlert 之后是
# DOM 重活，不切片内——render 用桩覆盖）。切片内 loadAll 引用 RECENT_QS
# 但不被调用。
SLICE_RE = re.compile(r"\A.*?(?=\n// 设置文件告警条幅)", re.S)


_STUB = """
globalThis.toast = () => {};
globalThis.location = {search: '', href: 'http://localhost/ui'};
globalThis.history = {replaceState() {}};
globalThis.localStorage = {getItem() { return null; }, setItem() {}};
// 万能元素桩：切片里有顶层的 DOM wiring（rb-quick 等），摸不到真 DOM
const _EL = {
  addEventListener() {}, removeEventListener() {}, insertAdjacentHTML() {},
  classList: {add() {}, remove() {}, toggle() {}, contains() { return false; }},
  textContent: '', innerHTML: '', value: '', checked: false,
  dataset: {}, style: {},
  querySelector: () => null, querySelectorAll: () => [],
};
globalThis.document = {
  getElementById: () => _EL,
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener: () => {},
};
"""


def _run_js(body: str) -> str:
    text = APP_JS.read_text(encoding="utf-8")
    m = SLICE_RE.search(text)
    assert m, "app.js 里找不到刷新机制切片（边界注释被改了？）"
    script = (
        _STUB
        + API_JS.read_text(encoding="utf-8") + "\n"
        + "let RECENT_QS = null, MIX_QS = null;\n"
        + m.group(0)
        + """
// render() 在切片里是真函数，引用一堆 DOM 重活——桩掉，调用可观察
globalThis.__RENDERS = 0;
render = () => { globalThis.__RENDERS++; };
(async () => {
"""
        + body
        + "\n})().catch(e => { console.error(e); process.exit(1); });\n"
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr}"
    return proc.stdout


def test_force_refresh_after_write_wins_over_inflight():
    """force 刷新撞上「写前在飞」请求：等它落定后补发真重取，读到写后状态。"""
    out = _run_js("""
const B_OLD = {providers: [], tag: 'old'};
const B_NEW = {providers: [], tag: 'new'};
let MOVED = false;
let SLOW_RESOLVE = null;
let benefitsFetches = 0;
globalThis.fetch = async (path) => {
  if (String(path).includes('benefits')) {
    benefitsFetches++;
    if (benefitsFetches === 1)   // 第一发：模拟点按钮时还在飞的轮询
      return new Promise(res => { SLOW_RESOLVE = () => res({
        ok: true, json: async () => B_OLD }); });
    return {ok: true, json: async () => (MOVED ? B_NEW : B_OLD)};
  }
  return {ok: true, json: async () => ({})};
};
// T0：轮询在飞（写前发起）
const poll = ensureData('benefits', true);
await new Promise(r => setTimeout(r, 5));
// T1：写操作落地后 force 刷新（refreshAll 的路径）——不能吃旧在飞的结果
MOVED = true;
const refresh = loadData(['benefits'], true);
SLOW_RESOLVE();          // 写前的慢请求带着旧数据返回
await poll; await refresh;
console.log(JSON.stringify({
  fetches: benefitsFetches,
  benefitsTag: BENEFITS && BENEFITS.tag,
  rendered: globalThis.__RENDERS,
}));
""")
    data = json.loads(out.strip().splitlines()[-1])
    assert data["fetches"] == 2, \
        f"force 要在在飞请求落定后补发真重取: {data}"
    assert data["benefitsTag"] == "new", \
        f"写后刷新必须读到写后状态，不能被写前旧数据顶掉: {data}"
    assert data["rendered"] >= 1, "刷新完成后要真的渲染"


def test_non_force_dedup_unchanged():
    """非 force 的在飞去重保持原样（同键并发只发一发）。"""
    out = _run_js("""
let statsFetches = 0;
globalThis.fetch = async () => {
  statsFetches++;
  return {ok: true, json: async () => ({daily: []})};
};
const a = ensureData('stats', false);
const b = ensureData('stats', false);
await Promise.all([a, b]);
console.log(JSON.stringify({fetches: statsFetches}));
""")
    data = json.loads(out.strip().splitlines()[-1])
    assert data["fetches"] == 1, f"非 force 并发要去重成单发: {data}"


@pytest.mark.parametrize("tab", ["overview", "log", "benefits", "order", "models"])
@pytest.mark.parametrize("enabled", [True, False])
def test_provider_toggle_refreshes_cross_tab_status(tab, enabled):
    """设置弹窗能从任何页打开；写后不能留下顺序页读取的旧停用标记。"""
    out = _run_js(
        (STATIC / "app_model_actions.js").read_text(encoding="utf-8")
        + (STATIC / "app_order_rows.js").read_text(encoding="utf-8")
        + f"\nconst initialTab = {json.dumps(tab)};\n"
        + f"const enabled = {json.dumps(enabled)};\n"
        + """
const paths = [];
let disabled = enabled;
MODELS = {groups: [{id: 'traepat', disabled}, {id: 'traeintl', disabled: true}]};
BENEFITS = {providers: [{id: 'traepat', disabled}]};
LOADED.models = LOADED.benefits = true;
currentTab = () => initialTab;
globalThis.fetch = async (path, opts = {}) => {
  paths.push(String(path));
  let data = {};
  if (path === '/ui/api/provider-toggle') {
    disabled = JSON.parse(opts.body).disabled;
    data = {ok: true, provider: 'traepat', disabled};
  } else if (path === '/ui/api/models') {
    data = {groups: [{id: 'traepat', disabled}, {id: 'traeintl', disabled: true}]};
  } else if (String(path).startsWith('/ui/api/benefits')) {
    data = {providers: [{id: 'traepat', disabled}]};
  }
  return {ok: true, json: async () => data};
};
await toggleProvider('traepat', enabled);
// 真实切页路径：已加载的 MODELS 会命中缓存，不能指望切页替写操作刷新。
currentTab = () => 'order';
await loadData(dataForTab('order'));
globalThis.esc = s => String(s);
const html = orderRow({provider: 'traepat', model: 'glm-5.3'}, 0, {}, 'glm-5.3', {});
console.log(JSON.stringify({
  disabled: disabledProviderSet().has('traepat'),
  internationalDisabled: disabledProviderSet().has('traeintl'),
  quotaDisabled: BENEFITS.providers[0].disabled,
  hasDisabledBadge: html.includes('通道已停用'),
  modelFetches: paths.filter(p => p === '/ui/api/models').length,
  benefitsFetches: paths.filter(p => p.startsWith('/ui/api/benefits')).length,
}));
"""
    )
    result = json.loads(out.strip().splitlines()[-1])
    assert result["disabled"] is not enabled, result
    assert result["hasDisabledBadge"] is not enabled, result
    assert result["quotaDisabled"] is not enabled, result
    assert result["internationalDisabled"] is True, "不能误改同家族其它通道"
    assert result["modelFetches"] == 1, "写后应刷新一次模型快照，切页不重复拉取"
    assert result["benefitsFetches"] == 1, "额度与模型必须同步刷新"


def test_provider_toggle_renders_models_when_benefits_refresh_fails():
    """非当前页的额度查询 503，不能阻止已启用的模型行移除旧徽标。"""
    out = _run_js(
        (STATIC / "app_model_actions.js").read_text(encoding="utf-8")
        + (STATIC / "app_order_rows.js").read_text(encoding="utf-8")
        + """
MODELS = {groups: [{id: 'traepat', disabled: true}]};
LOADED.models = true;
currentTab = () => 'order';
globalThis.esc = s => String(s);
const badge = () => orderRow({provider: 'traepat', model: 'glm-5.3'}, 0, {}, 'glm-5.3', {})
  .includes('通道已停用');
let shownBadge = badge();
const messages = [];
toast = (message, error) => messages.push({message, error: !!error});
render = () => { shownBadge = badge(); };
globalThis.fetch = async path => {
  if (String(path).startsWith('/ui/api/benefits'))
    return {ok: false, status: 503, json: async () => ({detail: 'quota unavailable'})};
  const data = path === '/ui/api/models'
    ? {groups: [{id: 'traepat', disabled: false}]} : {};
  return {ok: true, json: async () => data};
};
await toggleProvider('traepat', true);
console.log(JSON.stringify({shownBadge, cachedDisabled: disabledProviderSet().has('traepat'), messages}));
"""
    )
    result = json.loads(out.strip().splitlines()[-1])
    assert result["cachedDisabled"] is False, result
    assert result["shownBadge"] is False, "额度失败不能留下旧的停用 DOM"
    assert any(m["error"] and "刷新失败" in m["message"] for m in result["messages"]), result


def test_provider_toggle_renders_after_inflight_models_and_tab_change():
    """写前请求在飞时切页，必须等补发的新状态落定后再画当前页。"""
    out = _run_js(
        (STATIC / "app_model_actions.js").read_text(encoding="utf-8")
        + (STATIC / "app_order_rows.js").read_text(encoding="utf-8")
        + """
MODELS = {groups: [{id: 'traepat', disabled: false}]};
LOADED.models = true;
let tab = 'overview';
currentTab = () => tab;
globalThis.esc = s => String(s);
let shownBadge = false, modelFetches = 0, releaseOld, releaseNew, signalNew;
const newStarted = new Promise(resolve => { signalNew = resolve; });
render = () => {
  if (tab === 'order') shownBadge = orderRow(
    {provider: 'traepat', model: 'glm-5.3'}, 0, {}, 'glm-5.3', {}
  ).includes('通道已停用');
};
globalThis.fetch = async path => {
  if (path === '/ui/api/models') {
    modelFetches++;
    return new Promise(resolve => {
      const finish = disabled => resolve({ok: true, json: async () => ({groups: [{id: 'traepat', disabled}]})});
      if (modelFetches === 1) releaseOld = () => finish(false);
      else { releaseNew = () => finish(true); signalNew(); }
    });
  }
  return {ok: true, json: async () => ({providers: []})};
};
const old = ensureData('models', true);
let signalForce;
const forceStarted = new Promise(resolve => { signalForce = resolve; });
const originalEnsure = ensureData;
ensureData = (key, force) => {
  const pending = originalEnsure(key, force);
  if (key === 'models' && force) signalForce();
  return pending;
};
const toggle = toggleProvider('traepat', false);
await forceStarted;
tab = 'order';
const switched = loadData(dataForTab(tab));
releaseOld();
await newStarted;
await old;
await switched;  // 切页会先在旧请求落定时 render；不能把它当最终写后结果。
releaseNew();
await toggle;
console.log(JSON.stringify({shownBadge, cachedDisabled: disabledProviderSet().has('traepat'), modelFetches}));
"""
    )
    result = json.loads(out.strip().splitlines()[-1])
    assert result["cachedDisabled"] is True, result
    assert result["shownBadge"] is True, "写后补发请求的重绘不能被切页的 LOAD_SEQ 吞掉"
    assert result["modelFetches"] == 2, result


def test_log_poll_does_not_refresh_benefits():
    """日志页 5s 轮询只更新日志相关数据，不得连带重查额度/签到快照。"""
    out = _run_js("""
const paths = [];
globalThis.fetch = async path => {
  paths.push(String(path));
  return {ok: true, json: async () => ({daily: [], providers: []})};
};
currentTab = () => 'log';
await loadAll(false, true);
console.log(JSON.stringify(paths));
""")
    paths = json.loads(out.strip().splitlines()[-1])
    assert any("/ui/api/stats" in path for path in paths), paths
    assert not any("/ui/api/benefits" in path for path in paths), paths


def test_quota_poll_keeps_manual_and_initial_refresh():
    """额度页自动轮询仍取共享快照，手动刷新行为不受分频改造影响。"""
    out = _run_js("""
const calls = [];
loadData = async (keys, manual, poll) => { calls.push({keys, manual: !!manual, poll: !!poll}); };
currentTab = () => 'benefits';
await loadAll();
await loadAll(true);
await loadAll(false, true);
console.log(JSON.stringify(calls));
""")
    calls = json.loads(out.strip().splitlines()[-1])
    assert all("benefits" in call["keys"] for call in calls), calls
    assert calls[0]["manual"] is False and calls[0]["poll"] is False, calls
    assert calls[1]["manual"] is True, calls
    assert calls[2]["poll"] is True, calls


def _run_poll_ticks(tab: str, ticks: int) -> dict:
    """用可控计时器跑生产轮询体，覆盖间隔和离开页面即停两条契约。"""
    src = RUN_TEST_JS.read_text(encoding="utf-8")
    timer = src[src.index("// 日志需要较快看到新请求"):]
    script = f"""
const calls = [];
let activeTab = {json.dumps(tab)};
let timerCallback = null;
globalThis.currentTab = () => activeTab;
globalThis.loadAll = (manual, poll) => calls.push({{tab: activeTab, manual: !!manual, poll: !!poll}});
globalThis.setInterval = callback => {{ timerCallback = callback; }};
globalThis.document = {{getElementById: () => null}};
{timer}
for (let i = 0; i < {ticks}; i++) timerCallback();
console.log(JSON.stringify({{calls, refreshCountdown, quietRefreshCountdown}}));
"""
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_poll_timer_isolates_log_and_quota_frequencies():
    log = _run_poll_ticks("log", 60)
    assert len(log["calls"]) == 12, log
    assert all(call["tab"] == "log" and call["poll"] for call in log["calls"]), log

    for tab in ("benefits", "checkin"):
        quota = _run_poll_ticks(tab, 60)
        assert len(quota["calls"]) == 1, (tab, quota)
        assert quota["calls"][0]["poll"] is True, quota
        assert _run_poll_ticks(tab, 59)["calls"] == []


def test_poll_timer_does_not_run_for_inactive_pages():
    for tab in ("overview", "models", "order"):
        result = _run_poll_ticks(tab, 120)
        assert result["calls"] == [], (tab, result)


# --- api() 错误消息提取：FastAPI 嵌套 detail 不能变成 [object Object] --------

API_SLICE_RE = re.compile(r"\A.*\Z", re.S)


def _run_api_js(body: str) -> str:
    """抽取 errMessage + api() 两段跑断言（避开大切片里其它 DOM 依赖）。"""
    text = API_JS.read_text(encoding="utf-8")
    m = API_SLICE_RE.search(text)
    assert m, "app.js 里找不到 errMessage/api 切片（边界注释被改了？）"
    script = m.group(0) + "\n(async () => {\n" + body + \
        "\n})().catch(e => { console.error(e); process.exit(1); });\n"
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr}"
    return proc.stdout


def test_api_error_message_unwraps_nested_fastapi_detail():
    """回归：``HTTPException(detail={"error":{"message":...}})`` 要报出人话。

    2026-10-05 实测：/ui/api/model-order 保存含旧 qoder 模型的条目时，后端
    返回 ``{"detail":{"error":{"message":"模型 kimi-k3 不在 qoder 通道的模型
    列表中"}}}``，而前端只取了 ``body.detail``（对象）→ ``new Error(对象)``
    → toast 显示「保存失败: [object Object]」。修复是逐层剥出 message。
    """
    out = _run_api_js("""
const cases = [
  [{detail:{error:{message:'模型 kimi-k3 不在 qoder 通道的模型列表中'}}}, 400],
  [{error:{message:'flat'}}, 502],
  [{detail:'字符串 detail'}, 400],
  [{detail:{message:'detail.message'}}, 400],
  [{}, 500],
];
globalThis.fetch = async () => ({ok:false, status:400, json: async () => ({})});
const msgs = [];
for (const [b, s] of cases) msgs.push(errMessage(b, s));
console.log(JSON.stringify(msgs));
""")
    msgs = json.loads(out.strip().splitlines()[-1])
    assert msgs[0] == "模型 kimi-k3 不在 qoder 通道的模型列表中", f"嵌套 detail 要解开: {msgs[0]}"
    assert msgs[1] == "flat"
    assert msgs[2] == "字符串 detail"
    assert msgs[3] == "detail.message"
    assert msgs[4] == "500 error"
    assert all("[object Object]" not in m for m in msgs), f"绝不能出现 [object Object]: {msgs}"


def _run_modal_js(body: str) -> None:
    modal = RUN_TEST_JS.read_text(encoding="utf-8").split("document.getElementById('overlay').addEventListener", 1)[0]
    _run_api_js(modal + """
const assert = require('node:assert/strict');
const nodes = new Map();
globalThis.document = {getElementById: id => {
  if (!nodes.has(id)) nodes.set(id, {classList: {add(){}, remove(){}}});
  return nodes.get(id);
}};
globalThis.esc = String;
globalThis.fmtMs = String;
globalThis.refreshAll = () => {};
""" + body)


def test_run_test_posts_once_and_displays_the_rejection():
    _run_modal_js("""
const calls = [];
globalThis.fetch = async (path, opts) => {
  calls.push([path.split('?')[0], opts.method]);
  if (opts.method !== 'POST') return {ok:true, json:async () => ({accounts:[]})};
  assert.deepEqual(JSON.parse(opts.body), {provider:'fixture', model:'fixture-model'});
  return {ok:true, json:async () => ({ok:false, status:400, error:'模型不在目录'})};
};
await runTest('fixture', 'fixture-model');
assert.deepEqual(calls, [['/ui/api/test/accounts', undefined], ['/ui/api/test', 'POST']]);
assert.match(nodes.get('modal-body').innerHTML, /模型不在目录/);
assert.equal(RUN_TEST.busy, false);
""")


def test_run_test_close_and_reopen_ignore_cancelled_response():
    _run_modal_js("""
let firstSignal;
let release;
let started;
const ready = new Promise(resolve => { started = resolve; });
globalThis.fetch = async (path, opts) => {
  if (opts.method !== 'POST') return {ok:true, json:async () => ({accounts:[]})};
  const model = JSON.parse(opts.body).model;
  if (model === 'old') {
    firstSignal = opts.signal;
    await new Promise(resolve => { release = resolve; started(); });
  }
  return {ok:true, json:async () => ({ok:false, error:model + ' result'})};
};
const old = runTest('fixture', 'old');
await ready;
closeModal();
assert.equal(firstSignal.aborted, true);
await runTest('fixture', 'new');
release();
await old;
assert.match(nodes.get('modal-body').innerHTML, /new result/);
assert.doesNotMatch(nodes.get('modal-body').innerHTML, /old result/);
""")


def test_run_test_bounds_account_lookup_and_response_read():
    _run_modal_js("""
const timers = [];
const realSetTimeout = setTimeout;
globalThis.setTimeout = (callback, delay) => {
  timers.push(delay);
  return realSetTimeout(callback, 0);
};
const hang = signal => new Promise((_, reject) => {
  signal.addEventListener('abort', () => reject(signal.reason), {once:true});
});
globalThis.fetch = async (path, opts) => {
  if (path.includes('/accounts')) return hang(opts.signal);
  return {ok:true, json: () => hang(opts.signal)};
};
await runTest('fixture', 'slow');
assert.deepEqual(timers, [5000, 120000]);
assert.match(nodes.get('modal-body').innerHTML, /测试超时/);
assert.equal(RUN_TEST.busy, false);
""")
