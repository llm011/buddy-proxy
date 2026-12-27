"""常驻 supervisor：持有监听 socket + 零停机滚动重载 + 崩溃自愈。

## 为什么需要

2026-12-27 的 ``lifecycle.jsonl`` 显示 8787 在一晚里被重启十几次，其中多
进程只活 6~30s 就被 SIGTERM/SIGKILL：

1. **多 worktree 各自的 PID 文件 + 全机 pattern_kill**：``proxy.sh`` 原来把
   ``PID_FILE`` 放在各自仓库 ``logs/`` 下，但 ``cmd_stop`` 的兜底
   ``pattern_kill`` 会 ``ps`` 扫全机所有 ``-m buddy_proxy --host H --port 8787``
   并 ``kill -9``——worktree A 的 restart 读取自己的（可能过期的）pid 文件后
   把正在服务全部客户端的正式 8787 直接 SIGKILL 掉。两个 worktree 同时
   restart 还会互相杀对方刚起的新实例。
2. **restart 先停后启**：``cmd_restart`` 是 ``cmd_stop || true; sleep 1;
   cmd_start``。旧进程收到 SIGTERM 后 uvicorn 立刻关闭监听 socket 不再接新
   连接，新进程还没起——期间的请求全吃 ``ECONNREFUSED``；旧进程 45s 内没排空
   完的长流还会被 ``kill -9`` 硬掐。

## 本模块的做法（四层防护的 Python 侧实现）

- **常驻 supervisor 持有监听 socket**：父进程 ``socket.socket()`` →
  ``SO_REUSEADDR`` → ``bind(host, port)`` → ``listen(2048)``，每次拉起
  worker 用 ``subprocess.Popen(pass_fds=(listen_fd,))`` 把 fd 交给
  ``python -m buddy_proxy``（``__main__.py`` 读 ``BUDDY_PROXY_PASS_SOCK_FD``
  直接 ``socket.socket(fileno=fd)`` 交给 uvicorn ``Server.run(sockets=...)``）。
  端口在内核里**从不关闭**，每个新 worker 启动即 accept——内核 backlog
  在重载窗口里兜住所有新连接。
- **滚动重载（Graceful Handover）**：收到 reload 指令时绝不先停旧 worker，
  而是先拉起新 worker、等它 ``/health`` 返回 200 且就绪（通过 fd 打开一条
  连接每 ~100ms 探一次，不额外制造业务请求），然后把新 worker 的 pid
  记进状态文件，**最后**才给旧 worker 发 SIGTERM 让它在后台慢慢排空旧连接
  （不设 45s 强杀：uvicorn 的 ``timeout_graceful_shutdown`` 自己管上限）。
- **崩溃自愈**：当前 worker 意外退出（非 graceful 退役指令）时，1~2s 内自动
  拉起新 worker，连续失败指数退避（1s, 2s, 5s, 15s, 60s）。
- **信号隔离**：每个 worker 用 ``start_new_session=True`` 起（脱离
  supervisor 进程组）；supervisor 只定向给旧 worker 的 pid 发 SIGTERM。
  supervisor 收到 SIGTERM/SIGINT 时先转发优雅停机给所有 worker、等它们退出
  再退；supervisor 被 SIGKILL 时 worker 留在自己的会话里继续服务（它们的
  监听 fd 仍然有效）。

## 控制接口

监听一个 **Unix domain socket**（默认
``<state_dir>/instances/<port>/supervisor.sock``）：一行 JSON 命令一条响应：

- ``{"cmd":"reload","token":"..."}`` → 滚动重载，返回 ``{"ok":true,
  "old_pid":..,"new_pid":..,"waited_ms":..}``
- ``{"cmd":"stop"}`` → 优雅停掉所有 worker 后退出 supervisor
- ``{"cmd":"status"}`` → 返回 supervisor/worker pid、版本、监听地址等

写操作要求 ``token`` 与 ``<state_dir>/instances/<port>/supervisor.token``
一致（0600），防止本机任意进程误触发。

## 测试

``python -m buddy_proxy.core.supervisor --port 18791 --state-dir ...``
可直接在临时端口/临时目录起一个完整 supervisor，测试零拒绝连接、并发
重启互斥、崩溃自愈（见 ``tests/test_gateway_supervisor.py``）。
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import pathlib
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any

#: 连续崩溃指数退避（秒）
BACKOFF = (1.0, 2.0, 5.0, 15.0, 60.0)
#: 连续运行多久算「稳定」，重置退避计数
STABLE_SECONDS = 30.0


def instance_dir(state_dir: pathlib.Path, port: int) -> pathlib.Path:
    """按端口隔离的运行期状态目录（全局共享，跨 worktree 同一个）。"""
    return state_dir / "instances" / str(port)


def supervisor_socket_path(state_dir: pathlib.Path, port: int) -> pathlib.Path:
    return instance_dir(state_dir, port) / "supervisor.sock"


def supervisor_token_path(state_dir: pathlib.Path, port: int) -> pathlib.Path:
    return instance_dir(state_dir, port) / "supervisor.token"


def supervisor_pid_path(state_dir: pathlib.Path, port: int) -> pathlib.Path:
    return instance_dir(state_dir, port) / "supervisor.pid"


def worker_pid_path(state_dir: pathlib.Path, port: int) -> pathlib.Path:
    return instance_dir(state_dir, port) / "worker.pid"


def _write_atomic(path: pathlib.Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def _read_text(path: pathlib.Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _log(msg: str) -> None:
    print(f"[supervisor] {time.strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


class _Worker:
    """一各个 worker 子进程的账本。"""

    __slots__ = ("proc", "pid", "started_at", "retired", "ready_path")

    def __init__(self, proc: subprocess.Popen, started_at: float):
        self.proc = proc
        self.pid = proc.pid
        self.started_at = started_at
        self.retired = False
        self.ready_path = None


class GatewaySupervisor:
    """持有监听端口、管理 worker 子进程的常驻守护者。

    所有状态都在内存中；跨进程只通过 Unix socket + pid 文件观察。线程模型：
    一个主循环线程（命令队列 + 子进程回收），信号处理器、Unix 控制服务器
    （每连接一个线程）往队列里投命令。
    """

    def __init__(
        self,
        *,
        host: str,
        port: int,
        state_dir: pathlib.Path,
        worker_argv: list[str],
        log_dir: pathlib.Path,
        state_file: pathlib.Path | None = None,
        health_timeout: float = 30.0,
        reload_settle: float = 0.25,
        min_reload_interval: float = 1.0,
    ):
        self.host = host
        self.port = port
        self.state_dir = state_dir
        self.worker_argv = worker_argv
        self.log_dir = log_dir
        self.state_file = state_file
        self.health_timeout = health_timeout
        self.reload_settle = reload_settle
        self.min_reload_interval = min_reload_interval

        self._sock: socket.socket | None = None
        self._sock_fd: int | None = None
        self._workers: list[_Worker] = []
        self._current: _Worker | None = None
        self._stopping = False
        self._reload_seq = 0
        self._last_reload_at = 0.0
        self._backoff_idx = 0
        self._fail_times: list[float] = []
        self._cmd_sock: socket.socket | None = None
        self._token = ""
        self._stop_event = threading.Event()
        self._reload_lock = threading.Lock()
        self._lock = threading.Lock()
        self._health_cache: dict[int, bool] = {}

    # ------------------------------------------------------------------ 端口

    def open_listen_socket(self) -> socket.socket:
        if self._sock is not None:
            return self._sock
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, self.port))
        sock.listen(2048)
        self._sock = sock
        self._sock_fd = sock.fileno()
        return sock

    # ----------------------------------------------------------- 控制 socket

    def start_control_socket(self) -> socket.socket:
        path = supervisor_socket_path(self.state_dir, self.port)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        # AF_UNIX 路径上限 104 字节（macOS）：测试/tmp_path 的 state_dir 可能很长，
        # 超限时 bind 到相对短名并 chdir 到目录——socket 文件仍在原始目录里，
        # 客户端用同一个路径 connect 能对上（进程 cwd 是仓库根，不是 state 目录）。
        bind_target = str(path)
        if len(bind_target.encode("utf-8")) > 100:
            prev = os.getcwd()
            os.chdir(str(path.parent))
            try:
                bind_target = path.name
                srv.bind(bind_target)
            finally:
                os.chdir(prev)
        else:
            srv.bind(bind_target)
        os.chmod(path, 0o600)
        srv.listen(16)
        srv.settimeout(0.5)
        self._cmd_sock = srv
        threading.Thread(
            target=self._accept_loop, args=(srv,), daemon=True, name="supervisor-accept"
        ).start()
        return srv

    def _accept_loop(self, srv: socket.socket) -> None:
        while not self._stopping:
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(
                target=self._handle_connection, args=(conn,), daemon=True
            ).start()

    def _handle_connection(self, conn: socket.socket) -> None:
        try:
            with conn:
                conn.settimeout(5.0)
                raw = b""
                while b"\n" not in raw:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    raw += chunk
                    if len(raw) > 65536:
                        break
                line = raw.split(b"\n", 1)[0].strip()
                if not line:
                    return
                try:
                    req = json.loads(line)
                except json.JSONDecodeError:
                    self._send(conn, {"ok": False, "error": "bad json"})
                    return
                resp = self._dispatch(req)
                self._send(conn, resp)
        except Exception as exc:  # noqa: BLE001 - 控制连接出错不能拖垮 supervisor
            try:
                self._send(conn, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _send(conn: socket.socket, obj: dict[str, Any]) -> None:
        conn.sendall((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))

    def _dispatch(self, req: dict[str, Any]) -> dict[str, Any]:
        cmd = str(req.get("cmd", ""))
        if cmd == "status":
            return self._status()
        if cmd == "ping":
            return {"ok": True, "pong": True}
        token = str(req.get("token", ""))
        if not self._token or token != self._token:
            return {"ok": False, "error": "bad token"}
        if cmd == "reload":
            return self.do_reload()
        if cmd == "stop":
            return self.do_stop()
        return {"ok": False, "error": f"unknown cmd: {cmd}"}

    def _status(self) -> dict[str, Any]:
        with self._lock:
            cur = self._current
            return {
                "ok": True,
                "supervisor_pid": os.getpid(),
                "host": self.host,
                "port": self.port,
                "worker_pid": cur.pid if cur else None,
                "workers": [w.pid for w in self._workers],
                "reload_seq": self._reload_seq,
                "stopping": self._stopping,
                "uptime_s": round(time.time() - self._started_at, 1),
            }

    # -------------------------------------------------------------- worker

    def spawn_worker(self) -> _Worker:
        """用继承的 listen fd 拉起一个新 worker。"""
        assert self._sock_fd is not None
        env = os.environ.copy()
        env["BUDDY_PROXY_PASS_SOCK_FD"] = str(self._sock_fd)
        env.setdefault("BUDDY_PROXY_STATE_DIR", str(self.state_dir))
        env["BUDDY_PROXY_SUPERVISOR_PID"] = str(os.getpid())
        # 就绪信号文件：worker（__main__.py 的 uvicorn startup 钩子）在
        # 真正开始 accept 后写它。supervisor 等它出现才退役旧 worker——
        # 只看 /health 200 不行：旧 worker 还在时谁都能回 200。
        ready_path = self.log_dir / f".worker-ready-{os.getpid()}-{time.time_ns()}"
        try:
            ready_path.unlink()
        except FileNotFoundError:
            pass
        env["BUDDY_PROXY_READY_FILE"] = str(ready_path)
        log_path = self.log_dir / "proxy.sh.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        # 用 append 打开，避免多个 worker 非追加覆盖出 NUL 空洞。
        out = open(log_path, "ab")
        try:
            proc = subprocess.Popen(
                self.worker_argv,
                stdout=out,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                env=env,
                pass_fds=(self._sock_fd,),
                start_new_session=True,
                cwd=os.getcwd(),
            )
        finally:
            out.close()
        w = _Worker(proc, time.time())
        w.ready_path = ready_path
        with self._lock:
            self._workers.append(w)
        _log(f"spawned worker pid={w.pid}")
        return w

    def probe_health(self, health_path: str = "/health", timeout: float = 1.0) -> bool:
        """通过监听 socket 发一次原始 HTTP 请求，不依赖 worker 是否已 accept。"""
        assert self._sock is not None
        try:
            with socket.create_connection((self.host, self.port), timeout=timeout) as c:
                c.settimeout(timeout)
                c.sendall(
                    f"GET {health_path} HTTP/1.1\r\nHost: {self.host}:{self.port}\r\n"
                    "Connection: close\r\n\r\n".encode("ascii")
                )
                buf = b""
                while b"\r\n\r\n" not in buf and len(buf) < 8192:
                    chunk = c.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                return b" 200 " in buf.split(b"\r\n", 1)[0]
        except OSError:
            return False

    def wait_worker_healthy(self, worker: _Worker, timeout: float | None = None) -> bool:
        """等新 worker 真正就绪（不只是「端口上有人能回 200」）。

        判据（按优先级）：
        - 进程还活着；
        - 端口 /health 返回 200；
        - **新 worker 自己的就绪标记出现**（``BUDDY_PROXY_READY_FILE``，由
          ``__main__.py`` 在 uvicorn startup 完成后写）。没标记时（轻量 worker
          等）退化为「存活 + health 200」——但会先等一个小窗口让新 worker
          起来，避免旧 worker 的 200 被误当成就绪。
        """
        deadline = time.time() + (timeout if timeout is not None else self.health_timeout)
        started = time.time()
        while time.time() < deadline:
            if worker.proc.poll() is not None:
                return False
            ready = getattr(worker, "ready_path", None)
            if ready is not None and pathlib.Path(ready).exists():
                # 新 worker 已接住连接，再确认 /health 可通
                if self._sock is not None and self.probe_health():
                    return True
            elif ready is None and self._sock is not None and self.probe_health():
                return True
            elif time.time() - started > 1.5 and self._sock is not None and self.probe_health():
                # 标记机制不可用（不写 ready 文件的 worker）时的兜底：等 1.5s
                # 让新 worker 有机会起来，健康 200 就算数。
                return True
            time.sleep(0.05)
        return False

    def retire_worker(self, worker: _Worker, *, grace_signal: int = signal.SIGTERM) -> None:
        """给旧 worker 发 SIGTERM 让其排空旧连接后自行退出（不强杀）。"""
        worker.retired = True
        try:
            worker.proc.send_signal(grace_signal)
            _log(f"sent SIGTERM to worker pid={worker.pid} (draining)")
        except ProcessLookupError:
            pass

    # -------------------------------------------------------------- 命令

    def do_reload(self) -> dict[str, Any]:
        """滚动重载：先起新 worker、健康后就绪、再优雅退役旧 worker。"""
        with self._reload_lock:
            now = time.time()
            if now - self._last_reload_at < self.min_reload_interval:
                return {
                    "ok": True,
                    "throttled": True,
                    "worker_pid": self._current.pid if self._current else None,
                }
            self._last_reload_at = now
            self._reload_seq += 1
            old = self._current
            old_pid = old.pid if old else None
            waited_ms = 0
            try:
                new = self.spawn_worker()
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"spawn failed: {exc}", "old_pid": old_pid}
            ok = self.wait_worker_healthy(new)
            waited_ms = int((time.time() - now) * 1000)
            if not ok:
                # 新 worker 起不来：不杀旧 worker，让旧 worker 继续服务。
                try:
                    new.proc.kill()
                except ProcessLookupError:
                    pass
                with self._lock:
                    if new in self._workers:
                        self._workers.remove(new)
                return {
                    "ok": False,
                    "error": "new worker did not become healthy",
                    "old_pid": old_pid,
                    "new_pid": new.pid,
                }
            # 等新 worker 真正接住连接（uvicorn 已 accept 首批连接）
            time.sleep(self.reload_settle)
            with self._lock:
                self._current = new
            self._write_worker_pid(new.pid)
            if old is not None:
                self.retire_worker(old)
            return {
                "ok": True,
                "old_pid": old_pid,
                "new_pid": new.pid,
                "waited_ms": waited_ms,
            }

    def do_stop(self) -> dict[str, Any]:
        """显式 stop：通知所有 worker 优雅退出，supervisor 随后退出。"""
        self._stopping = True
        with self._lock:
            workers = list(self._workers)
        for w in workers:
            try:
                if w.proc.poll() is None:
                    w.proc.send_signal(signal.SIGTERM)
            except ProcessLookupError:
                pass
        self._stop_event.set()
        return {"ok": True, "stopping": True, "workers": [w.pid for w in workers]}

    def _write_worker_pid(self, pid: int) -> None:
        # 两行：第一行 worker pid（proxy.sh status/兼容读法），第二行 supervisor
        # pid（新 supervisor 接手端口时据此只停旧 supervisor、不碰无主 worker）。
        path = worker_pid_path(self.state_dir, self.port)
        _write_atomic(path, f"{pid}\n{os.getpid()}\n")

    # -------------------------------------------------------------- 主循环

    def _handle_signal(self, signum: int, _frame: Any) -> None:
        _log(f"received signal {signum}, shutting down")
        self._stopping = True
        with self._lock:
            workers = list(self._workers)
        for w in workers:
            try:
                if w.proc.poll() is None:
                    w.proc.send_signal(signal.SIGTERM)
            except ProcessLookupError:
                pass
        self._stop_event.set()

    def run(self) -> int:
        self._started_at = time.time()
        self.open_listen_socket()
        self.start_control_socket()
        self._write_worker_pid(os.getpid())
        self._token = os.urandom(16).hex()
        tok_path = supervisor_token_path(self.state_dir, self.port)
        _write_atomic(tok_path, self._token)
        try:
            os.chmod(tok_path, 0o600)
        except OSError:
            pass
        _write_atomic(supervisor_pid_path(self.state_dir, self.port), f"{os.getpid()}\n")

        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

        # 首次拉起 worker
        try:
            first = self.spawn_worker()
        except Exception as exc:  # noqa: BLE001
            _log(f"initial worker spawn failed: {exc}")
            return 1
        with self._lock:
            self._current = first
        if self.wait_worker_healthy(first):
            self._write_worker_pid(first.pid)
        _log(f"supervisor ready pid={os.getpid()} on {self.host}:{self.port} worker={first.pid}")

        # 主循环：回收子进程 + 崩溃自愈
        while not self._stop_event.is_set():
            self._reap_and_heal()
            self._stop_event.wait(0.2)

        # 等 worker 退出（给 uvicorn graceful 时间，不无限等：最多等 300s）
        deadline = time.time() + 300
        while time.time() < deadline:
            with self._lock:
                remaining = [w for w in self._workers if w.proc.poll() is None]
            if not remaining:
                break
            time.sleep(0.2)
        with self._lock:
            for w in self._workers:
                if w.proc.poll() is None:
                    _log(f"force killing worker pid={w.pid} after 300s")
                    try:
                        w.proc.kill()
                    except ProcessLookupError:
                        pass
        self._cleanup()
        return 0

    def _reap_and_heal(self) -> None:
        with self._lock:
            workers = list(self._workers)
            current = self._current
        for w in workers:
            rc = w.proc.poll()
            if rc is None:
                continue
            with self._lock:
                if w in self._workers:
                    self._workers.remove(w)
            # 清掉这个 worker 的 ready 标记（不留给下一个 worker 复用）
            if getattr(w, "ready_path", None):
                try:
                    pathlib.Path(w.ready_path).unlink()
                except OSError:
                    pass
            if w.retired:
                _log(f"worker pid={w.pid} drained and exited rc={rc}")
                continue
            if self._stopping:
                continue
            # 意外退出 → 自愈（除非正在重载中，重载自己会起新的）
            if current is not None and w.pid == current.pid:
                self._on_worker_crash(w, rc)

    def _on_worker_crash(self, worker: _Worker, rc: int) -> None:
        ran = time.time() - worker.started_at
        if ran >= STABLE_SECONDS:
            self._backoff_idx = 0
        delay = BACKOFF[min(self._backoff_idx, len(BACKOFF) - 1)]
        self._backoff_idx += 1
        _log(f"worker pid={worker.pid} crashed rc={rc} after {ran:.1f}s; restarting in {delay:.0f}s")
        with self._lock:
            self._current = None
        time.sleep(delay)
        if self._stopping:
            return
        try:
            new = self.spawn_worker()
        except Exception as exc:  # noqa: BLE001
            _log(f"respawn failed: {exc}")
            return
        with self._lock:
            self._current = new
        if self.wait_worker_healthy(new):
            self._write_worker_pid(new.pid)
            _log(f"respawned worker pid={new.pid}")

    def _cleanup(self) -> None:
        for p in (
            supervisor_socket_path(self.state_dir, self.port),
            supervisor_token_path(self.state_dir, self.port),
            supervisor_pid_path(self.state_dir, self.port),
            worker_pid_path(self.state_dir, self.port),
        ):
            try:
                p.unlink()
            except FileNotFoundError:
                pass
        try:
            if self._cmd_sock is not None:
                self._cmd_sock.close()
        except OSError:
            pass
        try:
            if self._sock is not None:
                self._sock.close()
        except OSError:
            pass


# --------------------------------------------------------------------- 客户端


def request_supervisor(
    state_dir: pathlib.Path, port: int, payload: dict[str, Any], *, timeout: float = 10.0
) -> dict[str, Any] | None:
    """向 supervisor 发一条控制命令；supervisor 不在返回 None。"""
    path = supervisor_socket_path(state_dir, port)
    if not path.exists():
        return None
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            if len(str(path).encode("utf-8")) > 100:
                # macOS AF_UNIX 路径上限 104 字节：chdir 到目录后按相对名连接
                prev = os.getcwd()
                os.chdir(str(path.parent))
                try:
                    s.connect(path.name)
                finally:
                    os.chdir(prev)
            else:
                s.connect(str(path))
        except OSError:
            s.close()
            return None
        s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        s.close()
        if not buf:
            return None
        return json.loads(buf.split(b"\n", 1)[0])
    except (OSError, json.JSONDecodeError):
        return None


def read_token(state_dir: pathlib.Path, port: int) -> str:
    return _read_text(supervisor_token_path(state_dir, port)) or ""


def supervisor_alive(state_dir: pathlib.Path, port: int) -> bool:
    pid_text = _read_text(supervisor_pid_path(state_dir, port))
    if not pid_text or not pid_text.isdigit():
        return False
    try:
        os.kill(int(pid_text), 0)
    except OSError:
        return False
    resp = request_supervisor(state_dir, port, {"cmd": "ping"}, timeout=1.0)
    return bool(resp and resp.get("ok"))


# --------------------------------------------------------------------- CLI


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="gateway-supervisor",
        description="常驻 supervisor：持有监听 socket、滚动重载 worker、崩溃自愈",
    )
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--state-dir", default=None, help="运行期状态目录（默认 BUDDY_PROXY_STATE_DIR 或 ~/.buddy-proxy）")
    p.add_argument("--log-dir", default=None, help="应用日志目录（默认 <state-dir>/instances/<port>）")
    p.add_argument("--health-timeout", type=float, default=30.0)
    p.add_argument("--reload-settle", type=float, default=0.25)
    p.add_argument("--min-reload-interval", type=float, default=1.0)
    p.add_argument("--worker-cmd", default=None, help="worker 启动命令（默认用当前 python 的 -m buddy_proxy）")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.state_dir:
        state_dir = pathlib.Path(args.state_dir).expanduser()
    else:
        from buddy_proxy.core.paths import state_dir as _state_dir

        state_dir = _state_dir()
    log_dir = (
        pathlib.Path(args.log_dir).expanduser()
        if args.log_dir
        else instance_dir(state_dir, args.port)
    )
    if args.worker_cmd:
        worker_argv = json.loads(args.worker_cmd)
    else:
        worker_argv = [
            sys.executable,
            "-m",
            "buddy_proxy",
            "--host",
            args.host,
            "--port",
            str(args.port),
            "--log-file",
            str(log_dir / "buddy-proxy.jsonl"),
        ]
    sup = GatewaySupervisor(
        host=args.host,
        port=args.port,
        state_dir=state_dir,
        worker_argv=worker_argv,
        log_dir=log_dir,
        health_timeout=args.health_timeout,
        reload_settle=args.reload_settle,
        min_reload_interval=args.min_reload_interval,
    )
    return sup.run()


if __name__ == "__main__":
    sys.exit(main())
