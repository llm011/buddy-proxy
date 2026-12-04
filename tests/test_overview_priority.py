"""总览优先级、按需趋势及模型实际使用口径。"""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

STATIC = Path(__file__).resolve().parents[1] / 'src/buddy_proxy/web/static'


def test_overview_trends_are_lazy_and_date_defaults_to_today():
    app = (STATIC / 'app.js').read_text()
    branch = app[app.index("if (tab === 'overview')"):].split('} else if')[0]
    assert 'renderCreditsDaily()' not in branch
    assert 'renderDaily()' not in branch
    assert 'renderTrafficTrend()' in branch
    assert "rangeFromQuick('today')" in (STATIC / 'app_state.js').read_text()
    html = (STATIC / 'index.html').read_text()
    assert '<details id="overview-daily"' in html
    assert '<details id="overview-daily" open' not in html
    assert 'src="/ui/overview.js"' in html


@pytest.mark.skipif(not shutil.which('node'), reason='需要 node')
def test_actual_model_calls_do_not_duplicate_shared_order_targets():
    js = (STATIC / 'overview.js').read_text()
    body = """
const models = [
 {model:'a',provider:'p',count:3}, {model:'a',provider:'q',count:7},
 {model:'b',provider:'p',count:2}, {model:'zero',provider:'p',count:0}];
const order={items:[{model:'p/a',targets:['p/a','p/b']},{model:'q/a',targets:['p/a']}]};
console.log(JSON.stringify(routingUsageRows(models,order)));
"""
    result = subprocess.run(['node', '-e', js + body], capture_output=True, text=True, check=True)
    rows = json.loads(result.stdout)
    assert [r['model'] for r in rows] == ['a', 'b']
    assert rows[0]['count'] == 10
    assert rows[0]['providers'] == [{'provider': 'q', 'count': 7}, {'provider': 'p', 'count': 3}]


def test_latency_compresses_outliers_and_labels_actual_values():
    js = (STATIC / 'chart_latency.js').read_text()
    assert 'Math.log1p' in js and 'Math.expm1' in js
    assert 'heightOf(m.avg_ms)' in js
    assert 'fmtMs(m.avg_ms)' in js
    assert 'stroke-dasharray="3 4"' in js
    assert '对数压缩柱高' in js


def test_overview_offline_browser_interactions():
    if not os.environ.get('BUDDY_PLAYWRIGHT_MODULE') or not os.environ.get('BUDDY_CHROME_PATH'):
        pytest.skip('需要本地 Playwright/Chrome 环境')
    result = subprocess.run(
        ['node', str(Path(__file__).with_name('overview_priority_browser.cjs'))],
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
