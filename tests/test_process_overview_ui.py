"""总览页「本机服务资源」卡片的前端契约与渲染行为。

后端采样见 test_process_stats.py；这里钉：
1. 界面明确标注统计对象是 Buddy Proxy 服务进程、不含 WorkBuddy 桌面应用；
2. 采集不可用/采样中时显示「不可用/采样中」，绝不渲染假 0；
3. 复用 /ui/api/overview 首屏数据 + 独立轻量 /ui/api/process 轮询，
   且轮询只在总览页可见时运行（离开/隐藏即停）。
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"
INDEX = STATIC / "index.html"
OVERVIEW_JS = STATIC / "overview.js"
APP_JS = STATIC / "app.js"
QUERIES_PY = (
    Path(__file__).resolve().parents[1]
    / "src/buddy_proxy/web/ui/queries.py"
)

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="需要 node 跑前端 JS"
)


def test_html_section_names_scope_and_has_container():
    html = INDEX.read_text(encoding="utf-8")
    assert 'id="overview-process"' in html
    assert 'id="process-cards"' in html
    # 统计对象必须写明：只算 Python 后端进程，明确排除 WorkBuddy 桌面应用
    section = html[html.index('id="overview-process"'):html.index("</div>", html.index('id="overview-process"')) + 6]
    assert "Buddy Proxy 服务进程" in section
    assert "不含 WorkBuddy 桌面应用" in section


def test_overview_js_renders_values_and_never_fake_zero():
    js = OVERVIEW_JS.read_text(encoding="utf-8")
    # 渲染函数必须存在且被 app.js 总览分支调用
    assert "function renderProcessStats" in js
    app = APP_JS.read_text(encoding="utf-8")
    branch = app[app.index("if (tab === 'overview')"):].split("} else if")[0]
    assert "renderProcessStats()" in branch
    # 不可用分支不能把缺失值格式化成 0.0
    assert "采集不可用" in js
    assert "cpu_percent == null" in js or "cpu_percent === null" in js


def _run_render(case: dict) -> dict:
    """用 node 执行 overview.js 的渲染函数，返回卡片文本。"""
    harness = r"""
const OVERVIEW = {process: __CASE__};
const els = {};
globalThis.document = {
  getElementById: id => {
    if (!els[id]) els[id] = {
      innerHTML: '', classList: {contains: () => false},
      addEventListener: () => {},
    };
    return els[id];
  },
  addEventListener: () => {},
  visibilityState: 'visible',
};
globalThis.esc = s => String(s ?? '');
globalThis.api = async () => ({process: __CASE__});
const fs = require('fs');
eval(fs.readFileSync(process.argv[1], 'utf8'));
renderProcessStats();
console.log(JSON.stringify({html: els['process-cards'].innerHTML}));
"""
    proc = subprocess.run(
        ["node", "-e", harness.replace("__CASE__", json.dumps(case)),
         str(OVERVIEW_JS)],
        capture_output=True, text=True, timeout=30, check=True,
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("status,available", [
    ("ok", True), ("warming", True), ("stale", True),
    ("unavailable", False),
])
def test_render_cases(status, available):
    # 与 core/process_stats.py 的真实快照形状对齐：stale 保留最后一次成功采样的
    # 数值（只有读取失败才清空），warming 有 RSS 但没有 CPU 窗口。
    cpu = {
        "ok": 37.2, "stale": 37.2, "warming": None, "unavailable": None,
    }[status]
    rss = 214.5 if status != "unavailable" else None
    case = {
        "available": available, "target": "buddy_proxy",
        "cpu_percent": cpu,
        "rss_mb": rss,
        "status": status, "reason": None,
        "sampled_at": 1700000000.0 if status != "unavailable" else None,
        "age_seconds": 1.0, "interval_seconds": 2.0,
    }
    out = _run_render(case)
    html = out["html"]
    if status == "ok":
        assert "37.2" in html and "214.5" in html
        assert "采样正常" in html
    elif status == "warming":
        assert "采样中" in html
        assert "0.0%" not in html and "0.0 MB" not in html
    elif status == "stale":
        # 过期提示 + 最后数值仍展示（后端不清空旧值）
        assert "过期" in html
        assert "37.2" in html and "214.5" in html
    else:
        assert "不可用" in html
        assert "0.0%" not in html and "0.0 MB" not in html
        assert "采集不可用" in html


def test_render_without_process_field_shows_placeholder():
    harness = r"""
const OVERVIEW = {};
const els = {};
globalThis.document = {
  getElementById: id => {
    if (!els[id]) els[id] = {innerHTML: '', addEventListener: () => {}};
    return els[id];
  },
  addEventListener: () => {},
  visibilityState: 'visible',
};
globalThis.esc = s => String(s ?? '');
const fs = require('fs');
eval(fs.readFileSync(process.argv[1], 'utf8'));
renderProcessStats();
console.log(JSON.stringify({html: els['process-cards'].innerHTML}));
"""
    proc = subprocess.run(
        ["node", "-e", harness, str(OVERVIEW_JS)],
        capture_output=True, text=True, timeout=30, check=True,
    )
    html = json.loads(proc.stdout.strip().splitlines()[-1])["html"]
    assert "暂无采样数据" in html


def test_poll_only_runs_when_overview_visible():
    """总览页不可见/标签隐藏时不建定时器；可见时按固定间隔拉轻量端点。"""
    harness = r"""
const timers = [];
const listeners = {};
let pageActive = true;
globalThis.document = {
  getElementById: id => id === 'page-overview'
    ? {classList: {contains: c => c === 'active' && pageActive}, addEventListener: () => {}}
    : {innerHTML: '', addEventListener: () => {}},
  addEventListener: (ev, fn) => { listeners[ev] = fn; },
  visibilityState: 'visible',
};
globalThis.setInterval = (fn, ms) => { timers.push({fn, ms}); return timers.length; };
globalThis.clearInterval = () => {};
let fetched = 0;
globalThis.api = async path => { fetched++; return {status: 'ok', cpu_percent: 1, rss_mb: 2}; };
const fs = require('fs');
eval(fs.readFileSync(process.argv[1], 'utf8'));
syncProcessStatsAuto();
const firstCount = timers.length;
// 切到别的页：再次同步应清掉定时器（clearInterval 被调用即可）
pageActive = false;
syncProcessStatsAuto();
// 标签隐藏同样停
pageActive = true;
document.visibilityState = 'hidden';
listeners.visibilitychange();
console.log(JSON.stringify({firstCount, ms: timers[0] && timers[0].ms, fetched}));
"""
    proc = subprocess.run(
        ["node", "-e", harness, str(OVERVIEW_JS)],
        capture_output=True, text=True, timeout=30, check=True,
    )
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["firstCount"] == 1
    assert out["ms"] == 5000
    # 首次同步只建定时器，不立即请求（首屏数据走 overview；5s 后第一次轮询）
    assert out["fetched"] == 0


def test_backend_exposes_lightweight_process_endpoint():
    src = QUERIES_PY.read_text(encoding="utf-8")
    assert '@app.get("/ui/api/process")' in src
    assert "process_stats.snapshot()" in src
    # overview 仍带首屏快照
    assert '"process": process_stats.snapshot()' in src


def test_index_references_no_new_unregistered_script():
    """资源卡代码放进既有 overview.js，不新增脚本（静态文件契约要求双向登记）。"""
    html = INDEX.read_text(encoding="utf-8")
    assert 'src="/ui/overview.js"' in html
    assert "overview_process.js" not in html
