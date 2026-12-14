import shutil
import subprocess
from pathlib import Path

import pytest

from buddy_proxy.core.metrics import MetricsCollector


@pytest.mark.parametrize("disk", [False, True])
def test_context_trace_snapshot_and_local_rejection(tmp_path, disk):
    path = tmp_path / "metrics.jsonl" if disk else None
    metrics = MetricsCollector(path)
    skipped = {"provider": "raccoon", "model": "m", "protocol": "chat",
               "reason": "context_window_exceeded", "stage": "precheck",
               "messages_length": 2849, "raw_tokens": 950, "estimated_tokens": 950, "window": 1000,
               "input_budget": 880, "phase": "cold", "samples": 0, "factor": 1.0}
    dispatched = {"provider": "codebuddy", "model": "m"}
    trace = [dict(skipped, messages="secret", tools=object()),
             dict(dispatched, factor=float("nan"), stage={"token": "secret"})]
    metrics.record("codebuddy", "m", prompt_tokens=900, cached_tokens=800,
                   credit=2, context_trace=trace)
    trace[1]["reason"] = "http_429"
    metrics.record_context_rejection(model="m", protocol="chat", context_trace=trace)
    trace.clear()
    for collector in ([metrics, MetricsCollector(path)] if disk else [metrics]):
        logs = collector.query_logs(page_size=1)
        assert logs["total"] == logs["pages"] == 2
        assert logs["credit_total"]["rows"] == 1
        assert logs["credit_total"]["total"] == 2
        row, = collector.query_logs(providers=["codebuddy"])["rows"]
        assert row["context_trace"] == [skipped, dispatched]
        assert row["prompt_tokens"] == 900
        local, = collector.query_logs(only_error=True, models=["m"])["rows"]
        assert local["local_rejection"] and local["status"] == 400
        assert local["context_trace"] == [skipped, dict(dispatched, reason="http_429")]
        assert collector.snapshot()["summary"]["total_24h"] == 1
        assert collector.model_distribution()["total"] == 1
        scan = collector.logs_scan()
        assert scan["total"] == 1 and scan["errors"] == 0
        assert scan["success_rate"] == 1
    if disk:
        assert "secret" not in path.read_text()


def test_context_rejection_requires_all_skipped():
    metrics = MetricsCollector()
    for trace in ([], [{"provider": "a", "reason": "cooldown"}, {"provider": "b"}]):
        metrics.record_context_rejection(model="m", protocol="chat", context_trace=trace)
    assert not metrics.query_logs()["rows"]


def test_context_trace_is_not_rendered_in_log_table():
    """上下文详情已从日志页移除，通道列保持整洁，仅保留后端 context_trace 数据。"""
    static = Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"
    chart_log = (static / "chart_log.js").read_text(encoding="utf-8")
    style = (static / "style.css").read_text(encoding="utf-8")
    assert "contextTraceHtml" not in chart_log
    assert "上下文详情" not in chart_log
    assert "context-trace" not in chart_log
    assert ".context-trace" not in style
