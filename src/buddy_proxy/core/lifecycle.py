"""进程生命周期诊断日志：把「谁拉起的 / 为什么退出的」落到固定文件。

## 为什么需要

2026-12-26 一天内 buddy-proxy 被非人工拉起/重启多次（12 次 ``startup`` 事件里
7 次和 ``git pull`` 对不上），而 ``logs/proxy.sh.log`` 既没有时间戳也没有退出
码——事后只能靠上下游日志推断，无法回答「这次是谁杀的、为什么」。

本模块把每次 **启动** 和 **退出** 写成一行 JSON 追加到固定路径
``~/.buddy-proxy/logs/lifecycle.jsonl``（状态目录在系统盘，不受外置 SSD 挂载
影响；写失败一律静默吞掉，诊断绝不拖垮服务）：

- ``start``：pid / ppid（+ 父进程命令行，一眼看出是 launchd、proxy.sh 还是
  别的 shell）/ pgid / sid（是否已脱离调用方进程组）/ 可执行文件 / cwd /
  版本号 / 监听地址 / 时间；
- ``signal``：收到 SIGTERM / SIGINT / SIGHUP 时 **先落盘**，再交给 uvicorn
  的 ``handle_exit``（它注册的正是这几个信号的处理器）；记录信号名、
  时间、当前 RSS、in-flight 无法从信号侧得知（看 uvicorn 的 graceful 日志）；
- ``exit``：atexit 钩子记录退出原因与 exit_code；
- ``unhandled_exception`` / ``asyncio_exception``：写 traceback；
- ``launcher_exit``：**SIGKILL 进程自己来不及写任何日志**，由启动器
  ``proxy.sh`` 在子进程退出后补记 ``returncode``（``-9`` = SIGKILL、
  ``-15`` = SIGTERM）。

## 测试隔离

``BUDDY_PROXY_LIFECYCLE_LOG`` 可整体覆盖路径（测试用，不污染真实状态目录）。
"""

from __future__ import annotations

import atexit
import json
import os
import pathlib
import platform
import signal
import subprocess
import sys
import threading
import time
import traceback
from typing import Any

from buddy_proxy.core.paths import state_dir

# 同一信号连发时只记第一条（避免 SIGTERM 重发把日志刷爆）。
_SIGNAL_RECORDED: set[str] = set()
_LOCK = threading.Lock()
_START_TS = time.time()
_ATEXIT_INSTALLED = False
_EXCEPTHOOK_INSTALLED = False


def lifecycle_log_path() -> pathlib.Path:
    """生命周期日志文件路径（``BUDDY_PROXY_LIFECYCLE_LOG`` 可覆盖）。"""
    override = os.environ.get("BUDDY_PROXY_LIFECYCLE_LOG", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    return state_dir() / "logs" / "lifecycle.jsonl"


def _append_to(path: pathlib.Path, event: dict[str, Any]) -> None:
    """追加一行 JSON 到指定文件。任何失败都不抛出——诊断不能影响主流程。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 - 诊断落盘失败绝不抛
        pass


def _append(event: dict[str, Any]) -> None:
    """追加一行 JSON 到当前 lifecycle 日志路径。任何失败都不抛出。"""
    _append_to(lifecycle_log_path(), event)


def _read_cmdline(pid: int) -> str:
    """读进程命令行（``ps`` 而非 psutil，少一个依赖）。"""
    try:
        out = subprocess.run(
            ["ps", "-o", "command=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
        )
        return (out.stdout or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _proc_info(pid: int) -> dict[str, Any]:
    """进程身份 + 命令行，用于判断「谁拉起的它」。

    ``ppid_cmdline`` / ``cmdline`` 依赖 ``ps``；ps 不可用或权限不足时返回空串，
    **属于可接受的降级**（其余字段照常记录）。排查时若看到空串，先确认 ps 可跑。
    """
    info: dict[str, Any] = {"pid": pid, "cmdline": _read_cmdline(pid)}
    try:
        info["ppid"] = os.getppid()
    except Exception:  # noqa: BLE001
        info["ppid"] = None
    try:
        info["pgid"] = os.getpgid(0)
    except Exception:  # noqa: BLE001
        info["pgid"] = None
    try:
        info["sid"] = os.getsid(0)
    except Exception:  # noqa: BLE001
        info["sid"] = None
    if info.get("ppid") is not None:
        info["ppid_cmdline"] = _read_cmdline(int(info["ppid"]))
    return info


def _rss_bytes() -> int | None:
    """当前进程 RSS（best-effort；拿不到就 None）。"""
    try:
        import resource

        val = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # ru_maxrss：macOS 字节、Linux KiB。
        return int(val) if sys.platform == "darwin" else int(val) * 1024
    except Exception:  # noqa: BLE001
        return None


def _app_version() -> str | None:
    # 源码树运行时优先读仓库 pyproject.toml：importlib.metadata 读的是 .venv 里
    # 安装时写入的 egg-info（auto-bump 没重装包时是旧值，2026-12-27 实测 2.0.298）。
    try:
        from buddy_proxy.core.logging_setup import read_source_version

        v = read_source_version()
        if v:
            return v
    except Exception:  # noqa: BLE001
        pass
    try:
        from buddy_proxy.core.state import proxy_state

        return proxy_state.runtime_info.get("app_version")
    except Exception:  # noqa: BLE001
        try:
            from importlib.metadata import version

            return version("buddy-proxy")
        except Exception:  # noqa: BLE001
            return None


def _signal_name(signum: int) -> str:
    try:
        return signal.Signals(signum).name
    except Exception:  # noqa: BLE001
        return f"SIG{signum}"


def record_start(*, host: str, port: int) -> None:
    """记录一次启动。由 ``__main__.main()`` 在打印 listening 前调用。"""
    pid = os.getpid()
    _append(
        {
            "ts": time.time(),
            "event": "start",
            "pid": pid,
            **_proc_info(pid),
            "exe": sys.executable,
            "argv": sys.argv,
            "cwd": os.getcwd(),
            "version": _app_version(),
            "python": platform.python_version(),
            "platform": platform.platform(),
            "host": host,
            "port": port,
        }
    )


def record_signal(signum: int) -> None:
    """记录收到的信号（在 uvicorn 的 graceful shutdown 之前）。"""
    name = _signal_name(signum)
    with _LOCK:
        if name in _SIGNAL_RECORDED:
            return
        _SIGNAL_RECORDED.add(name)
    _append(
        {
            "ts": time.time(),
            "event": "signal",
            "signal": name,
            "signum": int(signum),
            "pid": os.getpid(),
            "pgid": _safe_getpgid(),
            "rss_bytes": _rss_bytes(),
            "uptime_s": round(max(0.0, time.time() - _START_TS), 1),
        }
    )


def _safe_getpgid() -> int | None:
    try:
        return os.getpgid(0)
    except Exception:  # noqa: BLE001
        return None


def record_exit(reason: str, exit_code: int | None) -> None:
    """记录退出（atexit 钩子调用）。"""
    _append(
        {
            "ts": time.time(),
            "event": "exit",
            "reason": reason,
            "exit_code": exit_code,
            "pid": os.getpid(),
            "uptime_s": round(max(0.0, time.time() - _START_TS), 1),
        }
    )


def record_launcher_exit(*, child_pid: int, returncode: int | None) -> None:
    """启动器（proxy.sh）在子进程退出后补记一条。

    SIGKILL 时子进程写不了任何东西，只有当爹的知道 ``returncode = -9``。
    由 ``proxy.sh`` 用 ``python -c`` 直接调用本函数（独立进程，不依赖服务）。

    每条记录都带 ``child_pid``：watcher 自己也被 setsid 到独立会话，``stop``
    后紧接 ``start`` 时旧 watcher 可能晚于新实例才落盘——按 ``child_pid``
    过滤即可对应到具体那一次启动，不会和新实例的 ``start`` 混在一起。
    """
    if returncode is None:
        reason = "unknown"
    elif returncode < 0:
        reason = f"killed_by_signal:{_signal_name(-returncode)}"
    else:
        reason = f"exited_code:{returncode}"
    _append(
        {
            "ts": time.time(),
            "event": "launcher_exit",
            "child_pid": int(child_pid),
            "returncode": returncode,
            "reason": reason,
        }
    )


# ---------------------------------------------------------------------------
# 安装：uvicorn 信号入口 / atexit / 未捕获异常
# ---------------------------------------------------------------------------


def attach_to_server(server) -> None:  # noqa: ANN001
    """包装 uvicorn ``Server.handle_exit``，让信号记录先于优雅关闭。

    ``uvicorn.Server.run()`` 里 ``install_signal_handlers()`` 会把 SIGTERM /
    SIGINT 注册成 ``self.handle_exit``（SIGHUP 同理）。我们在 ``run()`` 之前
    包一层：先写 lifecycle，再调原 ``handle_exit``。

    另外，uvicorn 在优雅关闭完成后会 ``signal.raise_signal(捕获到的信号)``
    重放（进程以信号方式终止），**不会**走到 ``__main__`` 的 finally / atexit
    ——所以收到信号那一刻就把「退出归因 = 信号」记下来，不指望退出路径再补。
    """
    original = getattr(server, "handle_exit", None)
    if original is None:
        return

    def wrapped(sig, frame):  # noqa: ANN001
        try:
            record_signal(sig)
        except Exception:  # noqa: BLE001
            pass
        result = original(sig, frame)
        # 记一条 exit_by_signal：这个进程接下来就会因为 uvicorn 重放该信号而死。
        try:
            record_exit(f"signal:{_signal_name(sig)}", None)
        except Exception:  # noqa: BLE001
            pass
        return result

    try:
        server.handle_exit = wrapped  # type: ignore[method-assign]
    except Exception:  # noqa: BLE001
        pass


_SERVER_HOOK_INSTALLED = False


def _write_ready_marker() -> None:
    """supervisor 滚动重载的就绪信号：uvicorn 已 start 完（在 accept 连接）后写。

    supervisor 的 ``/health`` 探活打的是它自己持有的 listen socket——旧 worker
    还在时谁都能回 200，**不能**证明新 worker 已接住连接。``BUDDY_PROXY_READY_FILE``
    （supervisor 在 spawn 时注入）写出来才说明新进程真的起来了，此时才给旧
    worker 发 SIGTERM。写失败静默忽略（没设这个变量的路径没有副作用）。
    """
    path = os.environ.get("BUDDY_PROXY_READY_FILE", "").strip()
    if not path:
        return
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(f"{os.getpid()}\n")
    except OSError:
        pass


def _mark_startup_ready(self) -> None:  # noqa: ANN001
    """包 ``Server.startup``：await 结束 = uvicorn 已在 accept 连接。"""
    try:
        _write_ready_marker()
    except Exception:  # noqa: BLE001
        pass


def install_server_hook() -> None:
    """包 ``uvicorn.Server.__init__``，让每个实例自动 attach。

    ``__main__.py`` 里保持 ``uvicorn.Server(config).run(sockets=...)`` 的字面
    形式（tests/test_restart_gap.py 断言预 bind socket 交给 Server.run），
    所以在 import 期挂这个钩子而不是改那一行代码。
    """
    global _SERVER_HOOK_INSTALLED
    if _SERVER_HOOK_INSTALLED:
        return
    try:
        import uvicorn  # 延迟 import：lifecycle 模块本身不强制依赖 uvicorn
    except Exception:  # noqa: BLE001 - 没装 uvicorn 的测试环境跳过
        return
    original_init = uvicorn.Server.__init__
    original_startup = uvicorn.Server.startup

    async def patched_startup(self, *args, **kwargs):  # noqa: ANN001
        result = await original_startup(self, *args, **kwargs)
        _mark_startup_ready(self)
        return result

    def patched_init(self, *args, **kwargs):  # noqa: ANN001
        original_init(self, *args, **kwargs)
        attach_to_server(self)

    try:
        uvicorn.Server.__init__ = patched_init  # type: ignore[method-assign]
        uvicorn.Server.startup = patched_startup  # type: ignore[method-assign]
        _SERVER_HOOK_INSTALLED = True
    except Exception:  # noqa: BLE001
        pass


_ORIG_HOOK = sys.excepthook


def _excepthook(exc_type, exc, tb):  # noqa: ANN001
    try:
        _append(
            {
                "ts": time.time(),
                "event": "unhandled_exception",
                "pid": os.getpid(),
                "type": getattr(exc_type, "__name__", str(exc_type)),
                "message": str(exc),
                "traceback": "".join(traceback.format_exception(exc_type, exc, tb)),
            }
        )
    except Exception:  # noqa: BLE001
        pass
    _ORIG_HOOK(exc_type, exc, tb)


def install_excepthook() -> None:
    global _EXCEPTHOOK_INSTALLED
    if not _EXCEPTHOOK_INSTALLED:
        sys.excepthook = _excepthook
        _EXCEPTHOOK_INSTALLED = True


def install_asyncio_exception_handler(loop) -> None:  # noqa: ANN001
    """把 asyncio 未处理异常写进 lifecycle 日志。"""
    try:
        prev = loop.get_exception_handler()

        def _handler(loop, context):  # noqa: ANN001
            try:
                exc = context.get("exception")
                _append(
                    {
                        "ts": time.time(),
                        "event": "asyncio_exception",
                        "pid": os.getpid(),
                        "message": str(context.get("message", "")),
                        "type": type(exc).__name__ if exc is not None else None,
                        "traceback": (
                            "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
                            if exc is not None
                            else ""
                        ),
                    }
                )
            except Exception:  # noqa: BLE001
                pass
            if prev is not None:
                prev(loop, context)

        loop.set_exception_handler(_handler)
    except Exception:  # noqa: BLE001
        pass


def install_atexit_diagnostics() -> None:
    """注册 atexit 钩子：正常/异常退出都会留一条 exit。

    路径在**注册时**快照：测试里 `BUDDY_PROXY_LIFECYCLE_LOG` 常被 monkeypatch
    指向 tmp，pytest 进程退出时 env 已还原，若此刻再读 `lifecycle_log_path()`
    会把测试进程的 exit 污染到真实 ~/.buddy-proxy/logs/lifecycle.jsonl。
    """
    global _ATEXIT_INSTALLED
    if _ATEXIT_INSTALLED:
        return
    _ATEXIT_INSTALLED = True
    registered_path = lifecycle_log_path()

    def _on_exit() -> None:
        _append_to(
            registered_path,
            {
                "ts": time.time(),
                "event": "exit",
                "reason": "atexit",
                "exit_code": None,
                "pid": os.getpid(),
                "uptime_s": round(max(0.0, time.time() - _START_TS), 1),
            },
        )

    atexit.register(_on_exit)
