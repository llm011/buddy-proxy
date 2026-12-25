"""本机 Buddy Proxy 服务进程的资源采样（CPU 占用 / 常驻内存）。

**统计对象只有当前 buddy_proxy Python 进程本身**——管理页就运行在这个进程里，
直接自省即可，不需要枚举 ``ps``：

- 不聚合 WorkBuddy 桌面应用（``/Applications/WorkBuddy.app`` 的 Electron
  多进程及其 node sandbox 子进程）。那是独立应用，混算会让「代理自身占用」
  失去意义；界面上也会明确标注这一范围。
- 不读取/返回命令行、可执行文件路径、PID 等信息。资源卡用不到这些，而
  命令行里可能带配置路径，暴露到管理页面没有收益（任务要求不暴露命令行/路径）。

口径：

- ``rss_mb`` 是**当前常驻内存**（macOS ``proc_taskinfo.pti_resident_size`` /
  Linux ``/proc/self/statm`` 的 resident pages），不是 ``/health`` 里
  ``ru_maxrss`` 那种只增不减的历史峰值。
- ``cpu_percent`` 是相邻采样窗口内累计 CPU 时间增量除以墙钟增量，按
  **占单核百分比**表示（与活动监视器、``ps %cpu`` 一致，多核满载可超过
  100%）。首次采样没有基线，CPU 为 ``None``（状态 ``warming``），绝不能
  报成 0%——「采不到」和「占用为零」是两件事。

后台 daemon 线程按固定间隔采样并缓存，``/ui/api/overview`` 只读缓存、不做
阻塞式测量；线程惰性启动，任何采样异常都降级为 ``unavailable``，不影响
总览其余数据。
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
import threading
import time
from ctypes import Structure, c_int, c_uint64, c_void_p, byref, sizeof
from typing import Callable, Optional

log = logging.getLogger(__name__)

TARGET = "buddy_proxy"
#: 后台采样间隔（秒）。界面文案里的「近 N 秒」取自这里，避免前后端各写一份。
INTERVAL_S = 2.0
#: 最近一次成功采样距今超过该秒数，视为数据过期（采样线程可能已卡死/退出）。
STALE_AFTER_S = 10.0
_MB = 1024 * 1024

# 状态码：ok 有完整 CPU 窗口；warming 已有内存但还没有 CPU 基线；
# stale 数据陈旧；unavailable 平台不支持或采集失败。
STATUS_OK = "ok"
STATUS_WARMING = "warming"
STATUS_STALE = "stale"
STATUS_UNAVAILABLE = "unavailable"

REASON_UNSUPPORTED = "unsupported_platform"
REASON_ERROR = "sampler_error"


class _UnsupportedPlatform(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# 平台读取器（可在测试中注入假实现）
# ---------------------------------------------------------------------------

def _cpu_seconds() -> float:
    """进程累计 CPU 时间（user+system，秒）。``resource`` 仅 Unix 可用。"""
    try:
        import resource
    except ImportError as exc:  # Windows 等非 Unix
        raise _UnsupportedPlatform("resource module unavailable") from exc
    ru = resource.getrusage(resource.RUSAGE_SELF)
    return ru.ru_utime + ru.ru_stime


def _rss_bytes_darwin() -> int:
    # struct proc_taskinfo（sys/proc_info.h），arm64/x86_64 布局一致：
    # 前 6 个 uint64 后接 12 个 int32，共 96 字节。只需要第 2 个字段
    # pti_resident_size（偏移 8），但按完整结构取，避免硬编码偏移。
    class _ProcTaskInfo(Structure):
        _fields_ = [
            ("pti_virtual_size", c_uint64),
            ("pti_resident_size", c_uint64),
            ("pti_total_user", c_uint64),
            ("pti_total_system", c_uint64),
            ("pti_threads_user", c_uint64),
            ("pti_threads_system", c_uint64),
            ("pti_policy", c_int),
            ("pti_faults", c_int),
            ("pti_pageins", c_int),
            ("pti_cow_faults", c_int),
            ("pti_messages_sent", c_int),
            ("pti_messages_received", c_int),
            ("pti_syscalls_mach", c_int),
            ("pti_syscalls_unix", c_int),
            ("pti_csw", c_int),
            ("pti_threadnum", c_int),
            ("pti_numrunning", c_int),
            ("pti_priority", c_int),
        ]

    libc = ctypes.CDLL(None)
    libc.proc_pidinfo.argtypes = [c_int, c_int, c_uint64, c_void_p, c_int]
    libc.proc_pidinfo.restype = c_int
    buf = _ProcTaskInfo()
    # PROC_PIDTASKINFO = 4（sys/proc_info.h）；arg 对该 flavor 为 0。
    ret = libc.proc_pidinfo(os.getpid(), 4, 0, byref(buf), sizeof(buf))
    if ret != sizeof(buf):
        raise OSError(f"proc_pidinfo returned {ret}")
    return int(buf.pti_resident_size)


def _rss_bytes_linux() -> int:
    # /proc/self/statm: size resident shared text lib data dt（页数）。
    with open("/proc/self/statm", "r", encoding="utf-8") as fh:
        parts = fh.read().split()
    if len(parts) < 2:
        raise OSError("unexpected /proc/self/statm format")
    pages = int(parts[1])
    try:
        page_size = os.sysconf("SC_PAGE_SIZE")
    except (ValueError, OSError):
        page_size = 4096
    return pages * page_size


def _rss_bytes() -> int:
    if sys.platform == "darwin":
        return _rss_bytes_darwin()
    if sys.platform.startswith("linux"):
        return _rss_bytes_linux()
    raise _UnsupportedPlatform(f"no RSS reader for {sys.platform}")


# ---------------------------------------------------------------------------
# 采样器
# ---------------------------------------------------------------------------

class ProcessSampler:
    """带后台采样线程的进程指标采样器；所有公开方法都不向调用方抛异常。"""

    def __init__(
        self,
        *,
        interval: float = INTERVAL_S,
        stale_after: float = STALE_AFTER_S,
        cpu_reader: Callable[[], float] = _cpu_seconds,
        rss_reader: Callable[[], int] = _rss_bytes,
        monotonic: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.interval = interval
        self.stale_after = stale_after
        self._cpu_reader = cpu_reader
        self._rss_reader = rss_reader
        self._monotonic = monotonic
        self._wall_clock = wall_clock
        self._lock = threading.RLock()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        # 上一窗口的累计 CPU 时间与单调时钟。
        self._prev: Optional[tuple[float, float]] = None
        self._rss_bytes: Optional[int] = None
        self._cpu_percent: Optional[float] = None
        self._sampled_at: Optional[float] = None
        self._available = True
        self._reason: Optional[str] = None

    # -- 采样 -------------------------------------------------------------

    def sample_once(self) -> None:
        """读一次当前资源并推进 CPU 窗口；任何读取失败都降级而不是抛出。"""
        with self._lock:
            now_mono = self._monotonic()
            try:
                rss = self._rss_reader()
                cpu_seconds = self._cpu_reader()
            except _UnsupportedPlatform:
                self._mark_unavailable(REASON_UNSUPPORTED)
                return
            except Exception as exc:  # noqa: BLE001 - 采样自身不能打挂总览
                # 只记异常类型：消息里可能带 /proc 等路径，不进界面也不进日志原文。
                log.warning("process stats sampling failed: %s", type(exc).__name__)
                self._mark_unavailable(REASON_ERROR)
                return

            cpu_percent: Optional[float] = None
            if self._prev is not None:
                prev_mono, prev_cpu = self._prev
                elapsed = now_mono - prev_mono
                cpu_delta = cpu_seconds - prev_cpu
                if elapsed <= 0:
                    # 单调钟理论上不会回拨；出现异常时记 0% 并重置基线，
                    # 不能让 None 被前端误显示成「采样中」或假零以外的状态。
                    cpu_percent = 0.0
                else:
                    # CPU 时间倒退（理论上也不会）同样钳到 0；多核满载可 >100%，
                    # 不做上限截断——上限会掩盖「多核吃满」这一真实信号。
                    cpu_percent = max(0.0, cpu_delta / elapsed * 100.0)
            self._prev = (now_mono, cpu_seconds)
            self._rss_bytes = int(rss)
            self._cpu_percent = cpu_percent
            self._sampled_at = self._wall_clock()
            self._available = True
            self._reason = None

    def _mark_unavailable(self, reason: str) -> None:
        # 失败时清空数值：界面必须显示「—」而不是继续展示可能误导的旧值/0。
        self._available = False
        self._reason = reason
        self._cpu_percent = None
        self._rss_bytes = None
        self._sampled_at = None
        self._prev = None

    # -- 后台线程 ---------------------------------------------------------

    def start(self) -> None:
        """惰性启动后台采样线程（幂等）。"""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            thread = threading.Thread(
                target=self._run_forever, name="buddy-process-stats", daemon=True
            )
            self._thread = thread
            thread.start()

    def _run_forever(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.sample_once()
            except Exception as exc:  # noqa: BLE001 - 线程绝不能因一次采样退出
                log.warning("process stats loop error: %s", type(exc).__name__)

    def close(self) -> None:
        """停止后台线程（主要供测试使用）。"""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=self.interval + 1.0)
        with self._lock:
            self._thread = None

    # -- 对外快照 ---------------------------------------------------------

    def snapshot(self) -> dict:
        """返回可直接放进 /ui/api/overview 的安全结构，永不抛异常。"""
        try:
            self.start()
            with self._lock:
                if self._sampled_at is None and self._available:
                    # 首个 overview 请求同步补一次：RSS 立即可见，CPU 仍处于 warming。
                    self.sample_once()
                sampled_at = self._sampled_at
                age = (
                    max(0.0, self._wall_clock() - sampled_at)
                    if sampled_at is not None
                    else None
                )
                if not self._available:
                    status = STATUS_UNAVAILABLE
                elif self._cpu_percent is None:
                    status = STATUS_WARMING
                elif age is not None and age > self.stale_after:
                    status = STATUS_STALE
                else:
                    status = STATUS_OK

                return {
                    "available": self._available,
                    "target": TARGET,
                    "cpu_percent": (
                        round(self._cpu_percent, 1)
                        if self._cpu_percent is not None
                        else None
                    ),
                    "rss_mb": (
                        round(self._rss_bytes / _MB, 1)
                        if self._rss_bytes is not None
                        else None
                    ),
                    "status": status,
                    "reason": self._reason,
                    "sampled_at": sampled_at,
                    "age_seconds": round(age, 1) if age is not None else None,
                    "interval_seconds": self.interval,
                }
        except Exception as exc:  # noqa: BLE001 - 最后一道防线：overview 不能被拖挂
            log.warning("process stats snapshot failed: %s", type(exc).__name__)
            return _unavailable_snapshot(REASON_ERROR, self.interval)


def _unavailable_snapshot(reason: str, interval: float) -> dict:
    return {
        "available": False,
        "target": TARGET,
        "cpu_percent": None,
        "rss_mb": None,
        "status": STATUS_UNAVAILABLE,
        "reason": reason,
        "sampled_at": None,
        "age_seconds": None,
        "interval_seconds": interval,
    }


#: 模块级单例：管理接口只读这一个采样器。
_sampler = ProcessSampler()


def snapshot() -> dict:
    return _sampler.snapshot()
