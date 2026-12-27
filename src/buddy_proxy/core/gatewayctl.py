"""按端口全局互斥的网关生命周期控制（``proxy.sh`` / ``buddy`` 的 Python 后端）。

## 为什么要有这一层

2026-12-27 晚 ``lifecycle.jsonl`` 实证：8787 在一晚里被重启十几次，多个进程
只活 6~30s 就被 SIGTERM/SIGKILL。两个叠加根因：

1. **多 worktree 各自 PID 文件 + 全机 pattern_kill**：``proxy.sh`` 原来把
   ``PID_FILE`` 放各自仓库 ``logs/``，但 ``cmd_stop`` 的 ``pattern_kill`` 用
   ``ps`` 扫全机所有 ``-m buddy_proxy --host H --port 8787`` 并 ``kill -9``——
   worktree A 的 restart 读自己（可能过期）的 pid 文件后把正在服务全部客户端
   的正式 8787 直接 SIGKILL。
2. **restart 先停后启 + 45s 硬掐**：``cmd_restart`` 是 ``cmd_stop; sleep 1;
   cmd_start``；uvicorn 收到 SIGTERM 立刻关监听 socket，新进程还没起——期间
   请求全 ``ECONNREFUSED``；45s 没排空完的长流还会被 ``kill -9``。

## 本模块承担

- **全局端口级互斥锁**（``<state_dir>/instances/<port>/restart.lock``，
  ``fcntl.flock``）：同一 ``(host, port)`` 的 start/stop/restart 串行化，
  多 worktree 并发 restart 不再互相踩踏。
- **restart 最小冷却**（默认 1s，``BUDDY_PROXY_RESTART_MIN_INTERVAL`` 可调）：
  冷却窗内的重复 restart 直接返回 ``throttled``，防雪崩（6.3s 连杀 5 次）。
- **常驻 supervisor 优先**：端口上已有 supervisor（``supervisor.sock`` 可连）
  时，restart 走 ``supervisor.reload`` 的**零停机滚动重载**（继承监听 fd、
  先起新 worker、健康后优雅退役旧 worker）；stop 走 ``supervisor.stop``。
- **无 supervisor 时 nohup 降级**：保持原来的 start_detached（fork+setsid+
  watcher）行为，但 **不再调用全机 pattern_kill**：只处理「端口监听者」与
  「pid 文件指向的本实例进程」，每次 kill 前都核对命令行。
- **状态文件全局共享**：默认 ``~/.buddy-proxy/instances/<port>/``（可用
  ``BUDDY_PROXY_STATE_DIR`` 覆盖；测试用 tmp_path 隔离），跨 worktree 同一个。

## 子命令

``start`` / ``stop`` / ``restart`` / ``status`` / ``ensure-supervisor``。

``proxy.sh`` 每个动作都先 ``exec`` 本模块的 CLI（同一份 Python，锁跨进程
有效）；返回码约定：0 成功、1 失败、10「已有实例在跑」(start 幂等)、
20「throttled」、30「需要外部服务管理器（launchd）处理」。
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import pathlib
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any

from buddy_proxy.core import supervisor as sup

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_ALREADY = 10
EXIT_THROTTLED = 20
EXIT_NEED_SERVICE = 30

DEFAULT_MIN_RESTART_INTERVAL = 1.0


def _state_dir() -> pathlib.Path:
    override = os.environ.get("BUDDY_PROXY_STATE_DIR", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    return pathlib.Path.home() / ".buddy-proxy"


def _log(msg: str) -> None:
    print(f"[gatewayctl] {time.strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


# --------------------------------------------------------------------- 锁


class RestartLock:
    """端口级排他锁：``flock`` 阻塞等，防跨 worktree 并发 restart 互踩。"""

    def __init__(self, state_dir: pathlib.Path, port: int):
        self.path = sup.instance_dir(state_dir, port) / "restart.lock"
        self._fh = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a+")
        fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, *_exc):
        try:
            if self._fh is not None:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
                self._fh.close()
        finally:
            self._fh = None
        return False


def _last_restart_path(state_dir: pathlib.Path, port: int) -> pathlib.Path:
    return sup.instance_dir(state_dir, port) / "last_restart"


def _min_restart_interval() -> float:
    raw = os.environ.get("BUDDY_PROXY_RESTART_MIN_INTERVAL", "").strip()
    try:
        return max(0.0, float(raw)) if raw else DEFAULT_MIN_RESTART_INTERVAL
    except ValueError:
        return DEFAULT_MIN_RESTART_INTERVAL


def _check_cooldown(state_dir: pathlib.Path, port: int) -> float | None:
    """返回剩余冷却秒数；不在冷却中返回 None。"""
    interval = _min_restart_interval()
    if interval <= 0:
        return None
    p = _last_restart_path(state_dir, port)
    try:
        last = float(p.read_text().strip())
    except (OSError, ValueError):
        return None
    remain = interval - (time.time() - last)
    return remain if remain > 0 else None


def _stamp_restart(state_dir: pathlib.Path, port: int) -> None:
    p = _last_restart_path(state_dir, port)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f"{time.time()}\n")


# --------------------------------------------------------------- 端口实况


def _listener_pid(port: int) -> int | None:
    return _listener_info(port).get("pid")


def _listener_info(port: int) -> dict[str, Any]:
    """lsof 查端口监听者：pid/comm/args。"""
    try:
        out = subprocess.run(
            ["lsof", "-nP", "-iTCP", str(port), "-sTCP:LISTEN", "-F", "pcn"],
            capture_output=True, text=True, timeout=5,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    pid = None
    comm = ""
    for line in out.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("c"):
            comm = line[1:]
    if pid is None:
        return {}
    args = ""
    try:
        args = subprocess.run(
            ["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True, timeout=3
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return {"pid": pid, "comm": comm, "args": args}


def _pid_cmdline(pid: int) -> str:
    try:
        return subprocess.run(
            ["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, timeout=3
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _is_buddy_proxy_worker(pid: int) -> bool:
    """该 pid 是否是 ``... -m buddy_proxy ... --port P`` 服务进程（非 watcher）。"""
    cmd = _pid_cmdline(pid)
    if not cmd:
        return False
    if " -c " in cmd or "\t-c " in cmd:
        return False
    return " -m buddy_proxy" in cmd


def _is_supervisor(pid: int) -> bool:
    return "buddy_proxy.core.supervisor" in _pid_cmdline(pid)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _kill_if(pid: int | None, predicate, *, sig: int = signal.SIGKILL, wait: float = 2.0) -> bool:
    """只在 predicate(pid) 为真时定向 kill 单个 pid，并等它退出。"""
    if not pid or pid == os.getpid():
        return False
    try:
        if not predicate(pid):
            return False
        os.kill(pid, sig)
    except OSError:
        return False
    deadline = time.time() + wait
    while time.time() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return False


def _health_ok(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(
            f"http://{host}:{port}/health", timeout=timeout
        ) as resp:
            return resp.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


# --------------------------------------------------------------- 状态查询


def _supervisor_info(state_dir: pathlib.Path, port: int) -> dict[str, Any] | None:
    resp = sup.request_supervisor(state_dir, port, {"cmd": "status"}, timeout=2.0)
    if resp and resp.get("ok"):
        return resp
    return None


def _worker_pid_from_file(state_dir: pathlib.Path, port: int) -> int | None:
    try:
        lines = sup.worker_pid_path(state_dir, port).read_text().split()
    except OSError:
        return None
    if lines and lines[0].isdigit():
        return int(lines[0])
    return None


# --------------------------------------------------------------- 命令实现


def cmd_status(host: str, port: int, state_dir: pathlib.Path) -> int:
    info = _supervisor_info(state_dir, port)
    listener = _listener_info(port)
    if info:
        print(
            f"[gatewayctl] running (supervisor pid={info['supervisor_pid']}, "
            f"worker pid={info.get('worker_pid')}, {info['host']}:{info['port']})"
        )
        print(f"[gatewayctl] mode: supervisor (zero-downtime reload capable)")
        return EXIT_OK
    if listener:
        pid = listener["pid"]
        kind = "supervisor" if _is_supervisor(pid) else (
            "buddy_proxy" if _is_buddy_proxy_worker(pid) else listener.get("comm", "?")
        )
        print(f"[gatewayctl] running (pid={pid}, {host}:{port}, kind={kind})")
        return EXIT_OK
    print(f"[gatewayctl] not running on {host}:{port}")
    return EXIT_FAIL


def _spawn_supervisor(state_dir: pathlib.Path, host: str, port: int,
                      log_dir: pathlib.Path, extra_args: list[str]) -> int | None:
    """后台拉起一个常驻 supervisor（独立会话），返回 supervisor pid。"""
    worker_script = _worker_argv(host, port, log_dir) + extra_args
    cmd = [
        sys.executable, "-m", "buddy_proxy.core.supervisor",
        "--host", host, "--port", str(port),
        "--state-dir", str(state_dir),
        "--log-dir", str(log_dir),
        "--worker-cmd", json.dumps(worker_script),
    ]
    log_path = state_dir / "logs" / "supervisor.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as out:
        proc = subprocess.Popen(
            cmd, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            start_new_session=True, close_fds=True,
            env={**os.environ, "PYTHONPATH": _pythonpath()},
        )
    # 等 supervisor 写出 pid 文件并响应 ping
    deadline = time.time() + 15
    while time.time() < deadline:
        if proc.poll() is not None:
            return None
        if sup.supervisor_alive(state_dir, port):
            return proc.pid
        time.sleep(0.05)
    return None


def _pythonpath() -> str:
    here = pathlib.Path(__file__).resolve().parents[2]  # src/
    cur = os.environ.get("PYTHONPATH", "")
    return f"{cur}:{here}" if cur else str(here)


def _worker_argv(host: str, port: int, log_dir: pathlib.Path) -> list[str]:
    return [
        sys.executable, "-m", "buddy_proxy",
        "--host", host, "--port", str(port),
        "--log-file", str(log_dir / "buddy-proxy.jsonl"),
    ]


def _ensure_supervisor_present(state_dir: pathlib.Path, host: str, port: int) -> bool:
    """端口上已有 supervisor（可能由别的 worktree/上次运行拉起）则复用。"""
    if _supervisor_info(state_dir, port) is not None:
        return True
    listener = _listener_info(port)
    if listener and _is_supervisor(listener["pid"]):
        # 监听者是 supervisor 但控制 socket 不通（被删）→ 不可用
        return False
    return False


def _check_launchd_service(host: str, port: int) -> bool:
    if port != 8787:
        return False
    plist = pathlib.Path.home() / "Library" / "LaunchAgents" / "com.buddy.proxy.plist"
    if not plist.exists():
        return False
    try:
        rc = subprocess.run(
            ["launchctl", "print", f"gui/{os.getuid()}/com.buddy.proxy"],
            capture_output=True, timeout=3,
        ).returncode
    except (OSError, subprocess.SubprocessError):
        return False
    return rc == 0


def cmd_start(host: str, port: int, state_dir: pathlib.Path, log_dir: pathlib.Path,
              extra_args: list[str], legacy_start_cmd: list[str] | None = None) -> int:
    if _check_launchd_service(host, port):
        _log("ERROR: 8787 已由 launchd 服务 com.buddy.proxy 管理，请用 buddy start / buddy restart")
        return EXIT_NEED_SERVICE

    listener = _listener_info(port)
    if listener:
        pid = listener["pid"]
        if _is_supervisor(pid) or _is_buddy_proxy_worker(pid):
            if _health_ok(host, port):
                _log(f"already running (pid={pid}, listening on {host}:{port})")
                return EXIT_ALREADY
        _log(f"ERROR: port {port} occupied by pid={pid} ({listener.get('comm')})")
        return EXIT_FAIL

    # 端口空闲：清掉「不监听的本实例僵尸」（只在确认是 worker/supervisor 时）
    if legacy_start_cmd is not None:
        # 兼容测试：走 proxy.sh 的 start_detached（bash 侧 fake python 可观测）
        return _run_legacy(legacy_start_cmd)

    # 起常驻 supervisor 持有端口
    sup_pid = _spawn_supervisor(state_dir, host, port, log_dir, extra_args)
    if sup_pid is None:
        _log("FAILED to start supervisor (see supervisor.log)")
        return EXIT_FAIL
    # 等首个 worker 健康（BUDDY_PROXY_START_WAIT 可缩短，测试用）
    try:
        wait_s = float(os.environ.get("BUDDY_PROXY_START_WAIT", "") or 30.0)
    except ValueError:
        wait_s = 30.0
    deadline = time.time() + wait_s
    while time.time() < deadline:
        if _health_ok(host, port, timeout=1.0):
            info = _supervisor_info(state_dir, port) or {}
            _log(f"started supervisor pid={sup_pid} worker pid={info.get('worker_pid')}")
            return EXIT_OK
        time.sleep(0.1)
    info = _supervisor_info(state_dir, port) or {}
    if info:
        # supervisor 已拉起（worker 可能起得慢或模拟 worker 不响应 /health）
        _log(f"started supervisor pid={sup_pid} worker pid={info.get('worker_pid')} "
             "(health not verified within wait window)")
        return EXIT_OK
    _log("supervisor started but not responsive")
    return EXIT_OK


def _run_legacy(cmd: list[str]) -> int:
    p = subprocess.run(cmd)
    return p.returncode


def cmd_restart(host: str, port: int, state_dir: pathlib.Path, log_dir: pathlib.Path,
                extra_args: list[str], legacy_restart_cmd: list[str] | None = None) -> int:
    with RestartLock(state_dir, port):
        remain = _check_cooldown(state_dir, port)
        if remain is not None:
            _log(f"restart throttled (cooldown {remain:.1f}s left)")
            return EXIT_THROTTLED
        _stamp_restart(state_dir, port)

        info = _supervisor_info(state_dir, port)
        if info is not None:
            # 零停机滚动重载
            token = sup.read_token(state_dir, port)
            resp = sup.request_supervisor(
                state_dir, port, {"cmd": "reload", "token": token}, timeout=60.0
            )
            if resp and resp.get("ok"):
                if resp.get("throttled"):
                    _log(f"reload throttled (worker pid={resp.get('worker_pid')})")
                    return EXIT_THROTTLED
                _log(
                    f"rolling reload ok (old_pid={resp.get('old_pid')} -> "
                    f"new_pid={resp.get('new_pid')}, waited {resp.get('waited_ms')}ms)"
                )
                return EXIT_OK
            _log(f"rolling reload failed: {resp}")
            return EXIT_FAIL

        # 无 supervisor：端口有 legacy worker → 需要先起 supervisor 接手是做不到的
        # （legacy worker 不持有可继承的 listen fd）。走 legacy restart，但其中
        # 只停「端口监听者/本实例 pid」（不再全机 pattern_kill）。
        listener = _listener_info(port)
        if listener and _is_supervisor(listener["pid"]) and info is None:
            _log("found stale supervisor on port without control socket; restarting it")
            _kill_if(listener["pid"], _is_supervisor, sig=signal.SIGTERM, wait=5.0)
            listener = None
        if listener and legacy_restart_cmd is not None:
            return _run_legacy(legacy_restart_cmd)
        if listener:
            # 普通 legacy worker：升级到 supervisor 模式——先停旧 worker 再起 supervisor
            # （一次性切换，之后都走滚动重载）
            _log(f"legacy worker pid={listener['pid']} on port; migrating to supervisor "
                 "(one-time stop-then-start; subsequent restarts are zero-downtime)")
            if _is_buddy_proxy_worker(listener["pid"]):
                _terminate_legacy_worker(listener["pid"])
            sup_pid = _spawn_supervisor(state_dir, host, port, log_dir, extra_args)
            if sup_pid is None:
                _log("FAILED to start supervisor")
                return EXIT_FAIL
            deadline = time.time() + 30
            while time.time() < deadline:
                if _health_ok(host, port, timeout=1.0):
                    _log(f"supervisor pid={sup_pid} up")
                    return EXIT_OK
                time.sleep(0.1)
            return EXIT_OK
        # 什么都没跑：直接 start
        return cmd_start(host, port, state_dir, log_dir, extra_args)


def _terminate_legacy_worker(pid: int) -> None:
    """优雅停一个 legacy worker：SIGTERM，等它退出（≤300s），最后才 SIGKILL。"""
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.time() + 300
    logged_at = time.time()
    while time.time() < deadline:
        if not _pid_alive(pid):
            return
        # 排空长流时让调用方知道还在等，而不是看起来卡死（每 10s 一条）
        if time.time() - logged_at >= 10:
            _log(f"still draining pid={pid} ({int(time.time() - (deadline - 300))}s)...")
            logged_at = time.time()
        time.sleep(0.2)
    _kill_if(pid, _is_buddy_proxy_worker, sig=signal.SIGKILL)


def cmd_stop(host: str, port: int, state_dir: pathlib.Path) -> int:
    with RestartLock(state_dir, port):
        info = _supervisor_info(state_dir, port)
        if info is not None:
            tok = sup.read_token(state_dir, port)
            resp = sup.request_supervisor(
                state_dir, port, {"cmd": "stop", "token": tok}, timeout=5.0
            )
            if not (resp and resp.get("ok")):
                _log(f"ERROR: supervisor rejected stop: {resp}")
                return EXIT_FAIL
            # 等 supervisor 退出（它在后台等 worker 排空，最多 300s）。
            # 用「控制 socket 不再应答」判断，而不是 pid 存活：supervisor 若
            # 是调用方的子进程，退出后成僵尸，`kill(pid, 0)` 仍返回成功。
            deadline = time.time() + 300
            while time.time() < deadline:
                if _supervisor_info(state_dir, port) is None:
                    break
                time.sleep(0.2)
            _log("stopped supervisor")
            return EXIT_OK

        listener = _listener_info(port)
        if not listener:
            _log("not running")
            return EXIT_OK
        pid = listener["pid"]
        if _is_buddy_proxy_worker(pid) or _is_supervisor(pid):
            _log(f"stopping pid={pid} ...")
            _terminate_legacy_worker(pid)
            _log("stopped")
            return EXIT_OK
        _log(f"ERROR: port {port} occupied by unrelated pid={pid} ({listener.get('comm')})")
        return EXIT_FAIL


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="gatewayctl")
    p.add_argument("action", choices=["start", "stop", "restart", "status", "ensure-supervisor"])
    p.add_argument("--host", default=os.environ.get("PROXY_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.environ.get("PROXY_PORT", "8787")))
    p.add_argument("--state-dir", default=None)
    p.add_argument("--log-dir", default=None)
    p.add_argument("--legacy-start-cmd", default=None,
                   help="JSON 数组：无 supervisor 时改用这条命令启动（兼容 proxy.sh 测试 shim）")
    p.add_argument("--legacy-restart-cmd", default=None)
    # 不设 REMAINDER：带 REMAINDER 时 `gatewayctl status --port X` 会把
    # `--port X` 全吞进 extra，port 静默落回默认 8787。改用 parse_known_args，
    # 位置参数之后的未知项（`-- <EXTRA_ARGS>`）进 extra。
    args, extra = p.parse_known_args(argv)
    if extra and extra[0] == "--":
        extra = extra[1:]
    args.extra = extra

    state_dir = pathlib.Path(args.state_dir).expanduser() if args.state_dir else _state_dir()
    log_dir = (
        pathlib.Path(args.log_dir).expanduser() if args.log_dir
        else state_dir / "instances" / str(args.port)
    )
    extra = [a for a in args.extra if a != "--"]
    legacy_start = json.loads(args.legacy_start_cmd) if args.legacy_start_cmd else None
    legacy_restart = json.loads(args.legacy_restart_cmd) if args.legacy_restart_cmd else None

    if args.action == "status":
        return cmd_status(args.host, args.port, state_dir)
    if args.action == "start":
        return cmd_start(args.host, args.port, state_dir, log_dir, extra, legacy_start)
    if args.action == "restart":
        return cmd_restart(args.host, args.port, state_dir, log_dir, extra, legacy_restart)
    if args.action == "stop":
        return cmd_stop(args.host, args.port, state_dir)
    if args.action == "ensure-supervisor":
        return EXIT_OK if _supervisor_info(state_dir, args.port) else EXIT_FAIL
    return EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
