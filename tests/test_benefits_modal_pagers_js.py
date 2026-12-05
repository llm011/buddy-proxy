"""三个官方明细弹窗共用同一套紧凑分页，且各自仍跳自己的回调。"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess

import pytest

_STATIC = pathlib.Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="需要 node")


def _run(script: str) -> dict:
    stub = r"""
const els = {};
globalThis.document = {getElementById: id => (els[id] ||= {innerHTML: ''})};
globalThis.esc = s => String(s);
"""
    sources = "\n".join(
        (_STATIC / name).read_text(encoding="utf-8")
        for name in (
            "usage_log_pager.js",
            "benefits_usage_logs.js",
            "benefits_loomy.js",
            "benefits_inkstone.js",
        )
    )
    full = stub + sources + "\n(async () => {\n" + script + "\n})().catch(e => { console.error(e); process.exit(1); });\n"
    proc = subprocess.run(["node", "-e", full], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr[-1500:]
    line = next(ln for ln in proc.stdout.splitlines() if ln.startswith("@@"))
    return json.loads(line[2:])


@pytest.mark.parametrize("state,pager,go", [
    ("UL", "_ulPager", "usageLogsGo"),
    ("LUL", "_loomyPager", "loomyUsageGo"),
    ("IUL", "_inkstonePager", "inkstoneLogsGo"),
])
def test_offset_pagers_share_compact_layout_and_keep_own_callback(state, pager, go):
    out = _run(f"""
{state} = {{provider: 'trae', page: 388, pageSize: 30, total: 11629}};
{pager}();
console.log('@@' + JSON.stringify({{foot: document.getElementById('modal-foot').innerHTML}}));
""")
    foot = out["foot"]
    assert 'class="log-pager"' in foot
    assert 'aria-label="上一页"' in foot and 'aria-label="下一页"' in foot
    assert f'onclick="{go}(1)"' in foot and f'onclick="{go}(388)"' in foot
    assert 'onclick="usageLogsGo' not in foot or go == "usageLogsGo"
    assert 'aria-current="page"' in foot
    assert "共 11629 条 · 第 388/388 页" in foot
    assert "下一页 ›" not in foot


def test_shared_pager_wraps_and_uses_minimum_click_size():
    css = (_STATIC / "style.css").read_text(encoding="utf-8")
    assert ".modal-foot { margin-top: 16px; display: flex; flex-wrap: wrap;" in css
    assert ".log-pager-nav { display: flex; flex-wrap: wrap;" in css
    assert ".log-pager-nav button { min-width: 30px; min-height: 30px;" in css
    assert ".log-pager-summary { flex: 1 1 auto; min-width: 0;" in css


def test_index_loads_shared_pager_before_consumers():
    html = (_STATIC / "index.html").read_text(encoding="utf-8")
    assert html.index("usage_log_pager.js") < html.index("benefits_usage_logs.js")
    assert html.index("usage_log_pager.js") < html.index("benefits_loomy.js")
    assert html.index("usage_log_pager.js") < html.index("benefits_inkstone.js")


def test_real_browser_pager_stays_inside_modal_and_clickable():
    """真实 Chrome 量 620px 弹窗与 375px 窄屏，防止只靠 CSS 字符串自欺。"""
    module = os.environ.get("BUDDY_PLAYWRIGHT_MODULE")
    chrome = os.environ.get("BUDDY_CHROME_PATH")
    if not module or not chrome:
        pytest.skip("set BUDDY_PLAYWRIGHT_MODULE and BUDDY_CHROME_PATH for offline Chrome checks")
    result = subprocess.run(
        ["node", str(pathlib.Path(__file__).with_name("modal_pager_browser.cjs"))],
        capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    measured = json.loads(result.stdout)
    # 真实容器：620px 视口下 modal 内容区 534px；375px 下 289px。
    assert [m["modalContentWidth"] for m in measured] == [534, 289]
    for item in measured:
        assert item["footScrollWidth"] <= item["footClientWidth"]
        assert min(item["buttonHeights"]) >= 30
        assert item["overlap"] is False
