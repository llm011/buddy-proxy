"""本机 Buddy 服务进程资源采样（core/process_stats）。

钉住的关键契约：
- CPU 必须来自相邻采样窗口的增量；首个窗口无基线，报 warming 而不是 0%；
- RSS 是当前常驻内存（不是 ru_maxrss 峰值）；
- 采集失败/平台不支持时 available=False 且数值为 None（不允许假零）；
- snapshot() 任何情况下都不抛异常；
- 只统计 buddy_proxy 自身，target 固定，且不输出命令行/路径/PID。
"""

from __future__ import annotations

import time

import pytest

from buddy_proxy.core import process_stats as ps


class FakeClock:
    def __init__(self):
        self.mono = 1000.0
        self.wall_value = 2000.0

    def monotonic(self):
        return self.mono

    def wall_clock(self):
        return self.wall_value

    def advance(self, seconds):
        self.mono += seconds
        self.wall_value += seconds


@pytest.fixture
def sampler_factory():
    created = []

    def _factory(cpu_seq, rss_bytes=100 * 1024 * 1024, clock=None, **kw):
        clock = clock or FakeClock()
        cpu_it = iter(cpu_seq)
        # 间隔拉大：后台线程只在 snapshot()->start() 时启动，测试自身驱动采样，
        # 避免后台线程并发消费假 CPU 序列。
        s = ps.ProcessSampler(
            interval=kw.pop("interval", 3600.0),
            stale_after=kw.pop("stale_after", 10.0),
            cpu_reader=lambda: next(cpu_it),
            rss_reader=lambda: rss_bytes,
            monotonic=clock.monotonic,
            wall_clock=clock.wall_clock,
            **kw,
        )
        created.append(s)
        return s, clock

    yield _factory
    for s in created:
        s.close()


def test_first_sample_is_warming_with_rss_but_no_cpu(sampler_factory):
    s, clock = sampler_factory([10.0])
    s.sample_once()
    snap = s.snapshot()
    assert snap["status"] == ps.STATUS_WARMING
    assert snap["available"] is True
    assert snap["cpu_percent"] is None
    assert snap["rss_mb"] == 100.0
    assert snap["target"] == "buddy_proxy"
    # 接口不得暴露命令行、路径或 PID
    assert not {"command", "cmd", "path", "pid", "argv"} & set(snap)


def test_cpu_percent_is_window_delta_over_elapsed(sampler_factory):
    s, clock = sampler_factory([10.0, 12.0], interval=2.0)  # 2s CPU 时间
    s.sample_once()
    assert s.snapshot()["status"] == "warming"
    clock.advance(4.0)  # 墙钟 4s
    s.sample_once()
    snap = s.snapshot()
    assert snap["status"] == ps.STATUS_OK
    # 2s / 4s = 50%（单核口径；多核可超 100）
    assert snap["cpu_percent"] == 50.0
    assert snap["rss_mb"] == 100.0
    assert snap["interval_seconds"] == 2.0


def test_cpu_can_exceed_100_percent_on_multiple_cores(sampler_factory):
    s, clock = sampler_factory([0.0, 8.0])
    s.sample_once()
    clock.advance(2.0)
    s.sample_once()
    assert s.snapshot()["cpu_percent"] == 400.0


def test_clock_backwards_negative_delta_clamped_to_zero(sampler_factory):
    s, clock = sampler_factory([10.0, 11.0])
    s.sample_once()
    clock.mono -= 5.0  # 时钟回拨（单调钟异常的极端情况）
    s.sample_once()
    assert s.snapshot()["cpu_percent"] == 0.0


def test_read_failure_marks_unavailable_without_fake_zero():
    def boom():
        raise RuntimeError("secret /some/path/here")

    s = ps.ProcessSampler(cpu_reader=boom, rss_reader=lambda: 1,
                           monotonic=time.monotonic, wall_clock=time.time)
    snap = s.snapshot()
    assert snap["status"] == "unavailable"
    assert snap["available"] is False
    assert snap["cpu_percent"] is None
    assert snap["rss_mb"] is None
    assert snap["reason"] == ps.REASON_ERROR
    # 异常原文（可能含路径）不得出现在快照里
    assert "path" not in str(snap)


def test_unsupported_platform_reason():
    s = ps.ProcessSampler(
        cpu_reader=lambda: (_ for _ in ()).throw(ps._UnsupportedPlatform("x")),
        rss_reader=lambda: 1,
    )
    snap = s.snapshot()
    assert snap["status"] == "unavailable"
    assert snap["reason"] == ps.REASON_UNSUPPORTED


def test_stale_status_when_no_recent_sample(sampler_factory):
    s, clock = sampler_factory([0.0, 1.0], stale_after=10.0)
    s.sample_once()
    clock.advance(2.0)
    s.sample_once()
    clock.advance(11.0)
    snap = s.snapshot()
    assert snap["status"] == "stale"
    assert snap["available"] is True
    assert snap["age_seconds"] == 11.0


def test_snapshot_never_raises_even_if_reader_explodes():
    s = ps.ProcessSampler(
        cpu_reader=lambda: (_ for _ in ()).throw(ValueError("x")),
        rss_reader=lambda: (_ for _ in ()).throw(OSError("y")),
    )
    snap = s.snapshot()
    assert snap["status"] == "unavailable"
    assert snap["interval_seconds"] == ps.INTERVAL_S


def test_module_singleton_snapshot_is_safe_and_has_schema():
    snap = ps.snapshot()
    for key in ("available", "target", "cpu_percent", "rss_mb", "status",
                "reason", "sampled_at", "age_seconds", "interval_seconds"):
        assert key in snap
    assert snap["target"] == "buddy_proxy"
    assert snap["status"] in {
        ps.STATUS_OK, ps.STATUS_WARMING, ps.STATUS_STALE, ps.STATUS_UNAVAILABLE,
    }


def test_linux_rss_reader_parses_statm(monkeypatch, tmp_path):
    import builtins

    statm = tmp_path / "statm"
    # 1000 pages resident；sysconf 页大小注入为 4096
    statm.write_text("2000 1000 500 100 200 300 100\n")
    real_open = builtins.open

    def fake_open(path, *args, **kwargs):
        if path == "/proc/self/statm":
            return real_open(statm, *args, **kwargs)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)
    monkeypatch.setattr(
        ps.os, "sysconf", lambda name: 4096 if name == "SC_PAGE_SIZE" else 0
    )
    assert ps._rss_bytes_linux() == 1000 * 4096


def test_darwin_rss_reader_returns_positive_bytes_on_macos():
    if not __import__("sys").platform == "darwin":
        pytest.skip("仅 macOS 验证 proc_pidinfo 路径")
    assert ps._rss_bytes_darwin() > 0
