"""常驻 supervisor + 零停机滚动重载 + 崩溃自愈 + 按端口互斥。

全部在**临时端口 + tmp_path 隔离的 state/log 目录**里跑，绝不碰 8787：

- 零拒绝连接：supervisor 持 listen fd，滚动重载期间持续并发请求 + 一条
  慢流，断言全程 0 个 Connection refused、0 个失败、慢流完整读完；
- 并发 restart：多目录(模拟多 worktree)同时 restart 10 次，全局 flock 串行化
  + 冷却节流，同一时刻只有一个切换动作、服务始终健康；
- 崩溃自愈：kill -9 当前 worker，supervisor 自动拉起新 worker 恢复 /health；
- 不再全机 pattern_kill：proxy.sh 的 stop/start 路径只处理端口监听者/本实例
  pid，不会扫全机杀别的实例（见 test_proxy_pattern_kill_watcher.py 的补充）。
"""

from __future__ import annotations

import json
import os
import pathlib
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
SRC = REPO / "src"

# 一个轻量 worker：继承 listen fd，提供 /health（200）、/slow（慢流）与
# 一个普通 200 响应。用纯 socket 手写 HTTP/1.1，不 depend on uvicorn 启动慢。
_WORKER_SRC = r'''
import os, socket, sys, signal, threading, time

fd = int(os.environ["BUDDY_PROXY_PASS_SOCK_FD"])
s = socket.socket(fileno=fd)
s.setblocking(True)
s.settimeout(0.2)

# 模拟 __main__.py：uvicorn startup 完成后写就绪标记。
_ready = os.environ.get("BUDDY_PROXY_READY_FILE", "").strip()
if _ready:
    try:
        with open(_ready, "w") as fh:
            fh.write(f"{os.getpid()}\n")
    except OSError:
        pass

_draining = threading.Event()
_active = 0
_active_lock = threading.Lock()

def term(sig, frame):
    _draining.set()

signal.signal(signal.SIGTERM, term)

def handle(c):
    global _active
    with _active_lock:
        _active += 1
    try:
        c.settimeout(5)
        data = b""
        while b"\r\n\r\n" not in data and len(data) < 65536:
            chunk = c.recv(4096)
            if not chunk:
                break
            data += chunk
        first = data.split(b"\r\n", 1)[0].decode("latin1", "replace")
        if " /slow" in first:
            # 慢流：分 12 段、每段睡 0.15s（约 1.8s），重载期间不应被掐断
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\n")
            for i in range(12):
                c.sendall(f"chunk{i}\n".encode())
                time.sleep(0.15)
        elif " /health" in first:
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        else:
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nhi")
    except Exception:
        pass
    finally:
        try:
            c.close()
        except Exception:
            pass
        with _active_lock:
            _active -= 1

while not _draining.is_set():
    try:
        c, _ = s.accept()
    except socket.timeout:
        continue
    except OSError:
        break
    threading.Thread(target=handle, args=(c,), daemon=True).start()

# 排空：等在飞处理线程结束再退出（uvicorn graceful shutdown 语义）
deadline = time.time() + 10
while time.time() < deadline:
    with _active_lock:
        if _active == 0:
            break
    time.sleep(0.05)
os._exit(0)
'''


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _write_worker(tmp_path: pathlib.Path) -> pathlib.Path:
    w = tmp_path / "worker.py"
    w.write_text(_WORKER_SRC, encoding="utf-8")
    return w


@pytest.fixture
def supervisor(tmp_path):
    """起一个真实 supervisor（临时端口/临时 state 目录），yield (env, proc, port)。"""
    port = _free_port()
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    logs.mkdir(parents=True)
    worker = _write_worker(tmp_path)
    env = {
        **os.environ,
        "PYTHONPATH": str(SRC),
        "BUDDY_PROXY_STATE_DIR": str(state),
    }
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "buddy_proxy.core.supervisor",
            "--host", "127.0.0.1", "--port", str(port),
            "--state-dir", str(state), "--log-dir", str(logs),
            "--worker-cmd", json.dumps([sys.executable, str(worker)]),
            "--health-timeout", "10",
        ],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    # 等 /health 200
    deadline = time.time() + 15
    while time.time() < deadline:
        if proc.poll() is not None:
            raise AssertionError("supervisor exited early: " + (proc.stdout.read() or ""))
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as r:
                if r.status == 200:
                    break
        except Exception:
            time.sleep(0.1)
    else:
        proc.kill()
        raise AssertionError("supervisor not healthy in 15s: " + (proc.stdout.read() or ""))
    yield env, proc, port, state
    try:
        # 通过控制 socket 优雅停
        from buddy_proxy.core import supervisor as sup
        tok = sup.read_token(state, port)
        sup.request_supervisor(state, port, {"cmd": "stop", "token": tok}, timeout=5)
    except Exception:
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def _reload(state: pathlib.Path, port: int) -> dict:
    from buddy_proxy.core import supervisor as sup

    tok = sup.read_token(state, port)
    resp = sup.request_supervisor(state, port, {"cmd": "reload", "token": tok}, timeout=60)
    assert resp is not None, "supervisor control socket not reachable"
    return resp


def _status(state: pathlib.Path, port: int) -> dict | None:
    from buddy_proxy.core import supervisor as sup

    return sup.request_supervisor(state, port, {"cmd": "status"}, timeout=5)


class _Probe(threading.Thread):
    """后台持续请求，记录失败（含 Connection refused）。"""

    def __init__(self, port: int):
        super().__init__(daemon=True)
        self.port = port
        self.failures: list[str] = []
        self.total = 0
        self._halt = threading.Event()

    def run(self):
        while not self._halt.is_set():
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{self.port}/ping", timeout=3
                ) as r:
                    r.read()
                    if r.status != 200:
                        self.failures.append(f"status {r.status}")
            except Exception as exc:  # noqa: BLE001
                self.failures.append(f"{type(exc).__name__}: {exc}")
            self.total += 1
            time.sleep(0.01)

    def stop(self):
        self._halt.set()


def test_rolling_reload_zero_connection_refused(supervisor, tmp_path):
    """滚动重载期间持续请求：0 Connection refused、0 失败，慢流完整读完。"""
    env, proc, port, state = supervisor
    old = _status(state, port)["worker_pid"]

    probe = _Probe(port)
    probe.start()

    # 慢流：滚动重载发生在这条慢流读取期间，必须完整收完 12 段。
    slow_result: dict = {}

    def slow_fetch():
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/slow", timeout=15) as r:
                body = r.read().decode()
            slow_result["body"] = body
        except Exception as exc:  # noqa: BLE001
            slow_result["error"] = f"{type(exc).__name__}: {exc}"

    slow_thread = threading.Thread(target=slow_fetch, daemon=True)
    slow_thread.start()
    time.sleep(0.3)

    resp = _reload(state, port)
    assert resp["ok"], resp
    assert resp["new_pid"] != old

    slow_thread.join(timeout=15)
    probe.stop()
    probe.join(timeout=5)

    assert "error" not in slow_result, slow_result
    body = slow_result["body"]
    assert "chunk0" in body and "chunk11" in body, body
    assert not probe.failures, f"rolling reload produced failures: {probe.failures[:10]}"
    assert probe.total > 10, f"probe made too few requests ({probe.total})"

    # 新 worker 确实接住了后续请求
    st = _status(state, port)
    assert st["worker_pid"] == resp["new_pid"]


def test_concurrent_restarts_are_serialized(supervisor, tmp_path):
    """多目录同时 restart 10 次：全局锁串行 + 冷却节流，服务始终健康。"""
    env, proc, port, state = supervisor
    # 让冷却窗变大，确保 10 次并发里多数被节流、不造成 10 个切换动作
    env2 = dict(env)
    state_dir = str(state)
    from buddy_proxy.core import gatewayctl

    results: list[int] = []

    def call():
        # 用 gatewayctl 的 restart（带端口级 flock + 冷却）
        rc = subprocess.run(
            [sys.executable, "-m", "buddy_proxy.core.gatewayctl", "restart",
             "--host", "127.0.0.1", "--port", str(port),
             "--state-dir", state_dir],
            env={**env2, "BUDDY_PROXY_RESTART_MIN_INTERVAL": "30"},
            capture_output=True,
        ).returncode
        results.append(rc)

    threads = [threading.Thread(target=call) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)

    assert len(results) == 10
    # 至少有一个真正执行（rc 0），其余被节流（rc 20）
    assert results.count(0) == 1, results
    assert results.count(20) == 9, results
    # 服务仍然健康可用
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as r:
        assert r.status == 200
    st = _status(state, port)
    assert st and st["ok"]
    assert st["reload_seq"] == 1, st


def test_crash_auto_heals(supervisor):
    """kill -9 当前 worker，supervisor 自动拉起新 worker 并恢复 /health。"""
    env, proc, port, state = supervisor
    old = _status(state, port)["worker_pid"]
    os.kill(old, signal.SIGKILL)

    deadline = time.time() + 10
    new_pid = None
    while time.time() < deadline:
        st = _status(state, port)
        if st and st.get("worker_pid") and st["worker_pid"] != old:
            new_pid = st["worker_pid"]
            break
        time.sleep(0.1)
    assert new_pid and new_pid != old, "supervisor did not respawn worker"
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as r:
        assert r.status == 200


def test_supervisor_requires_token_for_mutating_commands(supervisor):
    """写命令必须带正确 token，防止本机任意进程误触发重载/停止。"""
    env, proc, port, state = supervisor
    from buddy_proxy.core import supervisor as sup

    st_before = _status(state, port)
    bad = sup.request_supervisor(state, port, {"cmd": "reload", "token": "wrong"}, timeout=5)
    assert bad and bad["ok"] is False and "token" in bad.get("error", "")
    st_after = _status(state, port)
    assert st_after["reload_seq"] == st_before["reload_seq"]
    assert st_after["worker_pid"] == st_before["worker_pid"]


def test_stop_is_terminal_not_auto_respawned(supervisor):
    """显式 stop 后 supervisor 退出、不再自动拉起。"""
    env, proc, port, state = supervisor
    from buddy_proxy.core import supervisor as sup

    tok = sup.read_token(state, port)
    resp = sup.request_supervisor(state, port, {"cmd": "stop", "token": tok}, timeout=5)
    assert resp["ok"]
    proc.wait(timeout=15)
    assert proc.returncode == 0
    # 端口已释放
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        assert s.connect_ex(("127.0.0.1", port)) != 0


def test_gatewayctl_stop_sends_token_and_finishes(supervisor):
    """`gatewayctl stop` 必须带 token 且能真正停掉 supervisor（不会卡 300s）。

    回归：曾经 cmd_stop 发的 stop 命令漏带 token（supervisor 拒绝「bad token」），
    gatewayctl 却仍傻等 supervisor 退出 300s → `proxy.sh stop` 挂 2 分钟。
    """
    env, proc, port, state = supervisor
    result = subprocess.run(
        [sys.executable, "-m", "buddy_proxy.core.gatewayctl", "stop",
         "--host", "127.0.0.1", "--port", str(port), "--state-dir", str(state)],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert proc.wait(timeout=20) == 0
    assert "stopped supervisor" in result.stdout

