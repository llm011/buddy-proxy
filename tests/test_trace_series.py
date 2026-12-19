"""发送追踪详情弹窗的 TTFT / 总耗时趋势曲线（后端数据 + 前端弹窗契约）。

用户 2026-12-20 的要求：

1. 弹窗里画两条折线：TTFT 和总耗时（不是缓存命中率）；
2. 数据取当前日志行的「通道 + 模型 + 客户端」三项同时相同的全部日志，
   尽量每个点都画出来；
3. 三个筛选条件做成带 × 的 Tag，点掉哪个就按剩下的条件把两张图一起刷新。

这里钉住三条最容易退化的性质：前后端筛选口径与日志表一致；每个点都进曲线、
TTFT 缺失时断开而不是连成假线；点掉 Tag 会重新请求且两张图一起更新。
"""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess

import pytest

from buddy_proxy.core.metrics import MetricsCollector

ROOT = pathlib.Path(__file__).resolve().parents[1]
STATIC = ROOT / "src" / "buddy_proxy" / "web" / "static"


def _write_rows(path: pathlib.Path, rows: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                    encoding="utf-8")


def _row(ts: float, **kw) -> dict:
    base = {"ts": ts, "provider": "codebuddy", "model": "m", "client": "claude-code",
            "status": 200, "duration_ms": 1000, "ttft_ms": 200}
    base.update(kw)
    return base


@pytest.fixture()
def collector(tmp_path):
    path = tmp_path / "metrics.jsonl"
    _write_rows(path, [
        _row(100.0, duration_ms=1000, ttft_ms=200),
        _row(200.0, duration_ms=1500, ttft_ms=None, stream=True),
        _row(300.0, duration_ms=0, ttft_ms=None, status=429, error="rate limited"),
        _row(400.0, provider="trae", duration_ms=900, ttft_ms=100),
        _row(500.0, model="other", duration_ms=800, ttft_ms=90),
        _row(600.0, client="dsh", duration_ms=700, ttft_ms=80),
        _row(700.0, duration_ms=2000, ttft_ms=300, local_rejection=True),
    ])
    return MetricsCollector(log_path=path)


def test_series_uses_same_triple_filter_as_log_list(collector):
    """默认三项同时匹配；通道/模型/客户端组间 AND、组内 OR。"""
    res = collector.trace_series(providers=["codebuddy"], models=["m"], clients=["claude-code"])
    assert res["total"] == 3
    assert [p["ts"] for p in res["points"]] == [100.0, 200.0, 300.0]
    assert res["downsampled"] is False
    assert res["drawn"] == 3
    # 每个点都保留，包含 429 的 0 耗时和 ttft 缺失行
    assert [p["ttft_ms"] for p in res["points"]] == [200, None, None]
    assert [p["duration_ms"] for p in res["points"]] == [1000, 1500, 0]


def test_series_drops_local_rejection_and_reports_counts(collector):
    """本地拒绝不是真实上游请求，混进曲线会伪造耗时；口径与 logs_scan 一致。"""
    res = collector.trace_series(providers=["codebuddy"], models=["m"])
    assert all(p["ts"] != 700.0 for p in res["points"])
    assert res["total"] == 4  # 含 dsh 客户端，去掉 local_rejection
    assert res["ttft_count"] == 2
    assert res["duration_count"] == 4


def test_series_filters_date_range_locally(collector):
    """start/end 按本地日期裁剪，不能把范围外的点带进来。"""
    import time as _time
    d1 = _time.strftime("%Y-%m-%d", _time.localtime(100.0))
    d2 = _time.strftime("%Y-%m-%d", _time.localtime(100.0))
    res = collector.trace_series(start=d1, end=d2, providers=["codebuddy"], models=["m"])
    assert all(d1 <= _time.strftime("%Y-%m-%d", _time.localtime(p["ts"])) <= d2
               for p in res["points"])
    assert collector.trace_series(providers=["trae"])["total"] == 1


def test_series_keeps_latest_points_over_limit(tmp_path):
    """点数超上限只保留最新的 max_points 个点，ts 仍升序；默认上限 400。"""
    path = tmp_path / "metrics.jsonl"
    rows = []
    for i in range(500):
        rows.append(_row(float(i), duration_ms=100 + (i * 997) % 5000,
                         ttft_ms=10 + (i * 37) % 700))
    _write_rows(path, rows)
    c = MetricsCollector(log_path=path)
    full = c.trace_series()
    assert full["total"] == 500 and full["downsampled"] is True
    assert full["drawn"] == len(full["points"]) == 400
    assert [p["ts"] for p in full["points"]] == [float(i) for i in range(100, 500)]
    assert [p["ts"] for p in full["points"]] == sorted(p["ts"] for p in full["points"])
    assert full["ttft_count"] == 400 and full["duration_count"] == 400
    small = c.trace_series(max_points=40)
    assert small["downsampled"] is True and small["total"] == 500
    assert [p["ts"] for p in small["points"]] == [float(i) for i in range(460, 500)]
    at_limit = c.trace_series(max_points=500)
    assert at_limit["downsampled"] is False and at_limit["drawn"] == 500


def test_endpoint_returns_series_with_filters(monkeypatch):
    from buddy_proxy import __main__ as m
    from buddy_proxy.core import state as st
    from fastapi.testclient import TestClient
    from types import SimpleNamespace

    captured = {}

    class FakeMetrics:
        def trace_series(self, start=None, end=None, providers=None, models=None, clients=None):
            captured.update(start=start, end=end, providers=providers, models=models,
                            clients=clients)
            return {"points": [{"ts": 1.0, "ttft_ms": 5, "duration_ms": 9}],
                    "total": 1, "drawn": 1, "downsampled": False,
                    "ttft_count": 1, "duration_count": 1}

    monkeypatch.setattr(st, "proxy_state", SimpleNamespace(metrics=FakeMetrics()))
    monkeypatch.setenv("BUDDY_PROXY_ADMIN_OPEN", "1")
    client = TestClient(m.app)
    r = client.get("/ui/api/trace-series?start=2026-12-01&end=2026-12-20"
                   "&provider=codebuddy,trae&model=m&client=claude-code")
    assert r.status_code == 200
    assert r.json()["points"][0]["ttft_ms"] == 5
    assert captured == {
        "start": "2026-12-01", "end": "2026-12-20",
        "providers": ["codebuddy", "trae"], "models": ["m"],
        "clients": ["claude-code"],
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="需要 node 跑前端 JS")
def test_modal_renders_tags_and_two_charts_and_refetches_on_tag_removal():
    """加载完整 chart_log.js，点掉 Tag 后两张图一起按新条件重拉。"""
    chart = (STATIC / "chart_log.js").read_text(encoding="utf-8")
    fmt = (STATIC / "ui_format.js").read_text(encoding="utf-8")
    script = r"""
const window = globalThis;
window.RANGE = {start: '2026-12-01', end: '2026-12-20'};
const tagsEl = {};
const bodyEl = {
  innerHTML: '',
  querySelector(sel) {
    if (sel === '[data-trace-tags]') return tagsEl;
    if (sel === '[data-trace-body]') return bodyEl;
    return null;
  },
};
const overlay = {classList: {contains: () => true, add: () => {}},
                 querySelector: () => null};
const title = {textContent: ''};
const document = {
  getElementById(id) {
    if (id === 'overlay') return overlay;
    if (id === 'modal-title') return title;
    if (id === 'modal-body') return bodyEl;
    if (id === 'modal-foot') return {innerHTML: ''};
    return null;
  },
  querySelectorAll: () => [], addEventListener: () => {},
};
function setModalFoot() {}
const calls = [];
async function api(path) {
  calls.push(path);
  return {
    points: [
      {ts: 1797411600, ttft_ms: 120, duration_ms: 900},
      {ts: 1797411700, ttft_ms: null, duration_ms: 1500},
      {ts: 1797411800, ttft_ms: 80, duration_ms: 400},
    ], total: 3, drawn: 3, downsampled: false, ttft_count: 2, duration_count: 3,
  };
}
""" + fmt + "\n" + chart + r"""
var USAGE_TRACES_FOR_TEST = USAGE_TRACES;
(async () => {
  const row = {ts: 1797411734, provider: 'codebuddy', model: 'm',
    client: 'deepseek-harness/0.2.1-rc.5', status: 200,
    usage_trace: {send_count: 1, interrupted: false}, context_trace: []};
  USAGE_TRACES.set('k', row);
  openUsageTrace({dataset: {traceKey: 'k'}});
  await new Promise(r => setTimeout(r, 20));
  const first = {
    tags: tagsEl.innerHTML,
    body: bodyEl.innerHTML,
    url: calls[0],
  };
  traceRemoveFilter('client');
  await new Promise(r => setTimeout(r, 20));
  const second = {
    tags: tagsEl.innerHTML,
    body: bodyEl.innerHTML,
    urls: calls.slice(),
  };
  // 超出 400 点上限的提示文案
  const down = traceCurvesHtml({points: [{ts: 1, ttft_ms: 10, duration_ms: 20}],
    total: 5237, drawn: 400, downsampled: true});
  // 长尾：1s 的点和 50s 的尖刺。线性轴 1s 会贴在底部（y≈145/170），
  // 对数轴应落在图高 80% 以内（y<136）。
  const tail = traceChartSvg('duration_ms', [
    {ts: 1, duration_ms: 1000}, {ts: 2, duration_ms: 1000},
    {ts: 3, duration_ms: 50000}, {ts: 4, duration_ms: 1000},
  ], '#f00');
  const y1000 = [...tail.svg.matchAll(/[ML][\d.]+ ([\d.]+)/g)].map(m => +m[1])[0];
  console.log(JSON.stringify({first, second, down, y1000}));
})().catch(e => { console.error(e); process.exit(1); });
"""
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr[:3000]
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    first, second = out["first"], out["second"]
    # 三个 Tag，各带 × 和移除回调；客户端展示去掉预发布后缀但请求发原值
    assert first["tags"].count('class="tag trace-filter-tag"') == 3
    assert first["tags"].count('×') == 3
    for kind in ("provider", "model", "client"):
        assert f"traceRemoveFilter('{kind}')" in first["tags"]
    assert "deepseek-harness/0.2.1" in first["tags"]
    assert "通道" in first["tags"] and "模型" in first["tags"] and "客户端" in first["tags"]
    assert first["url"] == (
        "/ui/api/trace-series?start=2026-12-01&end=2026-12-20"
        "&provider=codebuddy&model=m&client=deepseek-harness%2F0.2.1-rc.5")
    # 两张图、每个点都在路径顶点里
    assert first["body"].count('class="trace-chart"') == 2
    assert first["body"].count("<svg") == 2
    assert "TTFT（首 token 耗时）" in first["body"]
    assert "总耗时" in first["body"]
    # 长尾分布下 1s 的点不能被压在底部（log 轴）
    assert out["y1000"] < 136, out["y1000"]
    # TTFT 缺失处断开：两个有效点各成一段（两个 M、没有 L），总耗时三点连成一段
    paths = re.findall(r'<path d="([^"]+)"', first["body"])
    assert len(paths) == 2
    assert paths[0].count("M") == 2 and paths[1].count("M") == 1
    assert paths[0].count("L") == 0 and paths[1].count("L") == 2
    # 点掉客户端 Tag：只剩两个 Tag，新请求不带 client，两张图仍一起刷新
    assert second["tags"].count('class="tag trace-filter-tag"') == 2
    assert "traceRemoveFilter('client')" not in second["tags"]
    assert len(second["urls"]) == 2
    assert "client=" not in second["urls"][1]
    assert "provider=codebuddy" in second["urls"][1] and "model=m" in second["urls"][1]
    assert second["body"].count("<svg") == 2
    assert "共 5,237 条日志" in out["down"]
    assert "仅显示最新 400 个点，TTFT 缺失处断开" in out["down"]
    assert "分桶" not in out["down"]
