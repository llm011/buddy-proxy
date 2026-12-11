"""Request-log filters and shared date ranges persist in URL query parameters."""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess

import pytest

APP_JS = (
    pathlib.Path(__file__).resolve().parents[1]
    / "src/buddy_proxy/web/static/app_state.js"
)
CHART_LOG_JS = APP_JS.parent / "chart_log.js"
STYLE_CSS = APP_JS.parent / "style.css"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="需要 node 跑前端 JS（CI 有，本机可选）"
)

STATE_RE = re.compile(
    r"function ymd\(d\).*?(?=\n// 由 STATS\.model_daily)", re.S
)


def _run_state_js(url: str, body: str) -> dict:
    text = APP_JS.read_text(encoding="utf-8")
    match = STATE_RE.search(text)
    assert match, "app.js 里找不到日期与日志筛选状态切片"
    script = f"""
let currentUrl = new URL({json.dumps(url)});
globalThis.location = {{
  get href() {{ return currentUrl.href; }},
  get search() {{ return currentUrl.search; }},
  get hash() {{ return currentUrl.hash; }},
}};
globalThis.history = {{ replaceState(_state, _title, href) {{ currentUrl = new URL(href, currentUrl); }} }};
const listeners = new Map();
const elements = new Map();
function element(id) {{
  if (!elements.has(id)) elements.set(id, {{
    value: '', innerHTML: '', min: '', max: '',
    addEventListener(type, fn) {{ listeners.set(id + ':' + type, fn); }},
  }});
  return elements.get(id);
}}
globalThis.document = {{
  getElementById: element,
  // renderLogFilters 末尾的 syncLogFilterFold 要用 querySelector 找 .lf-clip /
  // .lf-more；而筛选区的点击委托挂在 .log-toolbar（「只看异常」在日期行的
  // 旁槽里，不在 #log-filters 内，见 app_state.js）。
  // 按选择器返回不同桩，并让它们都能注册监听——否则 .log-toolbar 的
  // addEventListener 会落到下面那个「只有属性、没有方法」的对象上。
  querySelector(sel) {{
    const key = sel.includes('.lf-clip') ? 'clip'
              : (sel.includes('.lf-more') ? 'more' : 'toolbar');
    if (!elements.has('q:' + key)) elements.set('q:' + key, {{
      scrollHeight: 0, classList: {{ toggle() {{}}, contains() {{ return false; }} }},
      hidden: false, textContent: '',
      addEventListener(type, fn) {{ listeners.set(key + ':' + type, fn); }},
    }});
    return elements.get('q:' + key);
  }},
}};
globalThis.getComputedStyle = () => ({{ getPropertyValue: () => '22px' }});
globalThis.localStorage = {{ setItem() {{}}, getItem() {{ return null; }} }};
globalThis.STATS = null;
globalThis.RECENT_PAGE = 1;
globalThis.RANGE_MODELS = [];
globalThis.RANGE_CLIENTS = [];
globalThis.RANGE_ACCOUNTS = [];
globalThis.renderRecent = () => {{}};
globalThis.esc = s => String(s);
globalThis.pcolor = () => '#000';
{match.group(0)}
(async () => {{
{body}
}})().catch(e => {{ console.error(e); process.exit(1); }});
"""
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_url_query_restores_filters_and_date_and_tracks_changes():
    """刷新恢复 URL 中的状态；筛选、快捷日期和自定义日期改动 URL。"""
    data = _run_state_js(
        "https://example.test/ui?keep=1&range=yest&provider=alpha,beta&client=cli-x#log",
        """
const initial = {
  range: RANGE.q,
  provider: [...LOG_FILTERS.provider].sort(),
  client: [...LOG_FILTERS.client],
};
listeners.get('toolbar:click')({
  target: { closest: () => ({ dataset: {kind: 'provider', val: 'alpha'} }) },
});
const afterFilter = new URL(location.href);
listeners.get('rb-quick:click')({
  target: { closest: () => ({ dataset: {q: 'today'} }) },
});
const afterQuick = new URL(location.href);
element('rb-start').value = '2026-09-30';
element('rb-end').value = '2026-10-02';
listeners.get('rb-start:change')();
console.log(JSON.stringify({
  initial,
  filter: afterFilter.searchParams.get('provider'),
  keep: afterFilter.searchParams.get('keep'),
  hashAfterFilter: afterFilter.hash,
  quick: afterQuick.searchParams.get('range'),
  quickStart: afterQuick.searchParams.get('start'),
  customStart: new URL(location.href).searchParams.get('start'),
  customEnd: new URL(location.href).searchParams.get('end'),
  customRange: new URL(location.href).searchParams.get('range'),
  finalHash: location.hash,
}));
""",
    )
    assert data == {
        "initial": {"range": "yest", "provider": ["alpha", "beta"], "client": ["cli-x"]},
        "filter": "beta",
        "keep": "1",
        "hashAfterFilter": "#log",
        "quick": "today",
        "quickStart": None,
        "customStart": "2026-09-30",
        "customEnd": "2026-10-02",
        "customRange": None,
        "finalHash": "#log",
    }


def test_missing_url_model_renders_warning_chip_and_banner():
    """URL 里的模型不在当前范围候选中时，仍要给出可点击的删除入口。

    2026-12-11 用户实报：``model=glm-5.4`` 已不在今天的模型候选里，旧实现只按
    候选渲染按钮，于是这个选中态完全消失；用户不点地址栏就无法取消筛选，还会
    误以为今天没有日志。
    """
    data = _run_state_js(
        "https://example.test/ui?range=today&model=glm-5.4",
        """
globalThis.RANGE_MODELS = [
  {provider: 'relay', model: 'ssd'},
  {provider: 'codebuddy', model: 'deepseek-v4.1-flash'},
];
renderLogFilters();
const html = element('log-filters').innerHTML;
console.log(JSON.stringify({html}));
""",
    )
    html = data["html"]
    stale_btn = re.search(
        r'<button[^>]*class="rb-btn active lf-stale"[^>]*data-kind="model"[^>]*'
        r'data-val="glm-5\.4"[^>]*>',
        html,
    )
    assert stale_btn, "失效模型必须渲染成带 lf-stale 的选中胶囊"
    assert "当前日期范围的模型候选中没有" in stale_btn.group(0)
    assert "lf-stale-x" in html
    assert "lf-stalebar" in html
    assert "清除失效筛选" in html
    assert "glm-5.4" in html

    valid_btn = re.search(
        r'<button[^>]*data-kind="model"[^>]*data-val="ssd"[^>]*>', html
    )
    assert valid_btn, "有效模型候选仍要正常渲染"
    assert "lf-stale" not in valid_btn.group(0), "有效候选不能被误标成失效"


def test_clicking_stale_chip_removes_only_that_url_filter():
    data = _run_state_js(
        "https://example.test/ui?range=today&model=glm-5.4",
        """
globalThis.RANGE_MODELS = [{provider: 'relay', model: 'ssd'}];
renderLogFilters();
listeners.get('toolbar:click')({
  target: { closest: () => ({ dataset: {kind: 'model', val: 'glm-5.4'} }) },
});
console.log(JSON.stringify({
  model: new URL(location.href).searchParams.get('model'),
  html: element('log-filters').innerHTML,
}));
""",
    )
    assert data["model"] is None
    assert "glm-5.4" not in data["html"]
    assert "lf-stalebar" not in data["html"]


def test_clear_stale_button_preserves_valid_filters():
    data = _run_state_js(
        "https://example.test/ui?range=today&model=glm-5.4,ssd",
        """
globalThis.RANGE_MODELS = [{provider: 'relay', model: 'ssd'}];
renderLogFilters();
listeners.get('toolbar:click')({
  target: { closest: () => ({ dataset: {clearStale: '1'} }) },
});
console.log(JSON.stringify({
  model: new URL(location.href).searchParams.get('model'),
  html: element('log-filters').innerHTML,
}));
""",
    )
    assert data["model"] == "ssd"
    assert "glm-5.4" not in data["html"]
    assert 'data-val="ssd"' in data["html"]
    assert "lf-stalebar" not in data["html"]


def test_clear_stale_keeps_account_only_filter_when_provider_was_absent():
    """account-only 是后端支持的合法筛选，不能被别的失效项连带清掉。

    2026-12-11 review：旧孤儿清理只看 ``provider.size === 0``，于是 URL 里本来就
    没有 provider、只有 account 的场景，在清除另一个失效 model 时也会误删账号。
    """
    data = _run_state_js(
        "https://example.test/ui?model=ghost-model&account=acc-1",
        """
globalThis.RANGE_MODELS = [];
globalThis.RANGE_CLIENTS = [];
globalThis.RANGE_ACCOUNTS = [];
renderLogFilters();
listeners.get('toolbar:click')({
  target: { closest: () => ({ dataset: {clearStale: '1'} }) },
});
const url = new URL(location.href);
console.log(JSON.stringify({
  model: url.searchParams.get('model'),
  account: url.searchParams.get('account'),
  html: element('log-filters').innerHTML,
}));
""",
    )
    assert data["model"] is None
    assert data["account"] == "acc-1"
    assert 'data-val="acc-1"' in data["html"]


def test_clearing_stale_provider_still_clears_its_orphan_account():
    data = _run_state_js(
        "https://example.test/ui?provider=ghost-provider&account=acc-1",
        """
globalThis.RANGE_MODELS = [];
globalThis.RANGE_ACCOUNTS = [];
renderLogFilters();
listeners.get('toolbar:click')({
  target: { closest: () => ({ dataset: {clearStale: '1'} }) },
});
const url = new URL(location.href);
console.log(JSON.stringify({
  provider: url.searchParams.get('provider'),
  account: url.searchParams.get('account'),
}));
""",
    )
    assert data["provider"] is None
    assert data["account"] is None


def test_stale_filters_auto_expand_but_user_collapse_is_respected():
    data = _run_state_js(
        "https://example.test/ui?model=ghost-model",
        """
globalThis.RANGE_MODELS = [];
renderLogFilters();
const firstOpen = LOG_FILTERS_OPEN;
toggleLogFilterFold();
renderLogFilters();
console.log(JSON.stringify({firstOpen, afterUserCollapse: LOG_FILTERS_OPEN}));
""",
    )
    assert data["firstOpen"] is True
    assert data["afterUserCollapse"] is False


def test_all_missing_filter_kinds_render_removable_chips_even_without_candidates():
    data = _run_state_js(
        "https://example.test/ui?provider=ghost-provider&model=ghost-model"
        "&client=ghost-client&account=ghost-account",
        """
globalThis.RANGE_MODELS = [];
globalThis.RANGE_CLIENTS = [];
globalThis.RANGE_ACCOUNTS = [];
renderLogFilters();
console.log(JSON.stringify({html: element('log-filters').innerHTML}));
""",
    )
    html = data["html"]
    for value in (
        "ghost-provider", "ghost-model", "ghost-client", "ghost-account",
    ):
        btn = re.search(rf'<button\b[^>]*data-val="{re.escape(value)}"[^>]*>', html)
        assert btn, f"缺少失效胶囊: {value}"
        assert "lf-stale" in btn.group(0), f"{value} 胶囊没有各自的 lf-stale 类"
    assert html.count("lf-stalebar") == 1


def test_client_filter_is_neutral_before_log_candidates_load():
    data = _run_state_js(
        "https://example.test/ui?client=legacy-client",
        """
globalThis.RANGE_CLIENTS = null;
globalThis.RANGE_ACCOUNTS = null;
renderLogFilters();
console.log(JSON.stringify({html: element('log-filters').innerHTML}));
""",
    )
    html = data["html"]
    assert 'data-val="legacy-client"' in html
    assert "lf-stalebar" not in html
    assert "lf-stale" not in html


def test_clear_all_log_filters_resets_boolean_and_sets():
    data = _run_state_js(
        "https://example.test/ui?model=glm-5.4&only_error=1",
        """
clearAllLogFilters();
const url = new URL(location.href);
console.log(JSON.stringify({
  model: url.searchParams.get('model'),
  onlyError: url.searchParams.get('only_error'),
  html: element('log-filters').innerHTML,
}));
""",
    )
    assert data["model"] is None
    assert data["onlyError"] is None
    assert "lf-stalebar" not in data["html"]


def test_stale_filter_ui_has_styles_and_empty_state_action():
    css = STYLE_CSS.read_text(encoding="utf-8")
    chart_js = CHART_LOG_JS.read_text(encoding="utf-8")
    app_js = APP_JS.read_text(encoding="utf-8")
    assert ".lf-stalebar" in css
    assert ".rb-btn.lf-stale" in css
    assert "clearAllLogFilters()" in chart_js
    assert "清除全部筛选条件" in chart_js
    # Node 切片测试的桩会预置数组，真实文件必须保留 null 初始值，否则慢日志
    # 候选返回前会把客户端/账号误报成失效。
    assert "let RANGE_CLIENTS = null;" in app_js
    assert "let RANGE_ACCOUNTS = null;" in app_js
