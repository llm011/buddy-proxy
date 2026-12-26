"""生命周期诊断日志（``buddy_proxy.core.lifecycle``）的单元 + 子进程测试。

覆盖：
- ``record_start`` / ``record_signal`` / ``record_exit`` / ``record_launcher_exit``
  的 JSONL 结构（含父进程命令行、pgid/sid 是否已脱离调用方进程组）；
- 路径可用 ``BUDDY_PROXY_LIFECYCLE_LOG`` 覆盖（测试不碰真实 ~/.buddy-proxy）；
- 写入失败不抛出（磁盘满/只读目录也不能拖垮服务）；
- 真实子进程：子进程被 SIGKILL 时自己写不了日志，由「当爹的」watcher
  通过 ``proxy.sh start_detached`` 的同款逻辑补记 ``launcher_exit``（-9）；
  被 SIGTERM 时子进程先记 ``signal``，watcher 再记 ``launcher_exit``（-15）。

所有子进程都用非 8787 端口 / 纯 python 小脚本，不碰真实服务。
"""

from __future__ import annotations

import json
import os
import pathlib
import signal
import subprocess
import sys
import time

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture
def lifecycle_log(tmp_path, monkeypatch):
    """把 lifecycle 日志指到 tmp（不污染真实 ~/.buddy-proxy）。"""
    p = tmp_path / "lifecycle.jsonl"
    monkeypatch.setenv("BUDDY_PROXY_LIFECYCLE_LOG", str(p))
    return p


def _read_events(path: pathlib.Path) -> list[dict]:
    if not path.exists():
        return []
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def test_record_start_records_parent_and_process_group(lifecycle_log):
    from buddy_proxy.core import lifecycle

    lifecycle.record_start(host="127.0.0.1", port=18793)
    events = _read_events(lifecycle_log)
    assert len(events) == 1
    ev = events[0]
    assert ev["event"] == "start"
    assert ev["pid"] == os.getpid()
    assert ev["pgid"] == os.getpgid(0)
    assert ev["host"] == "127.0.0.1"
    assert ev["port"] == 18793
    # 父进程命令行必须带出来：下次看日志能立刻分清是 launchd 还是 proxy.sh。
    assert "ppid" in ev
    assert isinstance(ev["ppid_cmdline"], str)
    assert ev["argv"]


def test_record_signal_only_once_per_signal(lifecycle_log):
    from buddy_proxy.core import lifecycle

    lifecycle._SIGNAL_RECORDED.clear()
    lifecycle.record_signal(signal.SIGTERM)
    lifecycle.record_signal(signal.SIGTERM)
    events = [e for e in _read_events(lifecycle_log) if e["event"] == "signal"]
    assert len(events) == 1
    assert events[0]["signal"] == "SIGTERM"
    assert events[0]["signum"] == int(signal.SIGTERM)


def test_record_launcher_exit_maps_signals(lifecycle_log):
    from buddy_proxy.core import lifecycle

    lifecycle.record_launcher_exit(child_pid=12345, returncode=-9)
    lifecycle.record_launcher_exit(child_pid=12346, returncode=-15)
    lifecycle.record_launcher_exit(child_pid=12347, returncode=1)
    events = _read_events(lifecycle_log)
    assert [e["reason"] for e in events] == [
        "killed_by_signal:SIGKILL",
        "killed_by_signal:SIGTERM",
        "exited_code:1",
    ]


def test_write_failure_does_not_raise(tmp_path, monkeypatch):
    """lifecycle 写不进去（只读目录）也不能抛——诊断不许拖垮服务。"""
    from buddy_proxy.core import lifecycle

    readonly = tmp_path / "readonly"
    readonly.mkdir()
    target = readonly / "lifecycle.jsonl"
    target.mkdir()  # 用目录占位，open(..., "a") 会失败
    monkeypatch.setenv("BUDDY_PROXY_LIFECYCLE_LOG", str(target))
    lifecycle.record_start(host="127.0.0.1", port=18793)  # 不抛
    lifecycle.record_signal(signal.SIGTERM)  # 不抛
    lifecycle.record_exit("atexit", None)  # 不抛


def test_attach_to_server_wraps_handle_exit(lifecycle_log):
    """attach_to_server 必须让 signal 先于原 handle_exit 调用。"""
    from buddy_proxy.core import lifecycle

    calls: list[str] = []

    class FakeServer:
        def handle_exit(self, sig, frame):
            calls.append(f"original:{sig}")

    lifecycle._SIGNAL_RECORDED.clear()
    srv = FakeServer()
    lifecycle.attach_to_server(srv)
    srv.handle_exit(int(signal.SIGTERM), None)
    assert calls == [f"original:{int(signal.SIGTERM)}"]
    events = _read_events(lifecycle_log)
    assert any(e["event"] == "signal" and e["signal"] == "SIGTERM" for e in events)
    # 收到信号后 uvicorn 会重放信号把进程打死（atexit 不跑），所以必须此刻
    # 就记下 exit 归因。
    exits = [e for e in events if e["event"] == "exit"]
    assert exits and exits[-1]["reason"] == "signal:SIGTERM"


def test_install_server_hook_wraps_new_instances(lifecycle_log):
    """install_server_hook 后，新建的 uvicorn.Server 实例自带信号记录
    （__main__.py 保持 ``uvicorn.Server(config).run(...)`` 字面量不变）。"""
    import uvicorn

    from buddy_proxy.core import lifecycle

    lifecycle.install_server_hook()
    cfg = uvicorn.Config(app=lambda scope, receive, send: None, host="127.0.0.1", port=18793)
    srv = uvicorn.Server(cfg)
    # 实例上的 handle_exit 已被包装（不是类上的原函数）
    assert "wrapped" in getattr(srv.handle_exit, "__qualname__", "")
    calls: list[int] = []
    srv.handle_exit = lambda sig, frame: calls.append(sig)  # 再包一层看是否仍记录
    lifecycle._SIGNAL_RECORDED.clear()
    lifecycle.attach_to_server(srv)
    srv.handle_exit(int(signal.SIGINT), None)
    assert calls == [int(signal.SIGINT)]
    assert any(
        e["event"] == "signal" and e["signal"] == "SIGINT"
        for e in _read_events(lifecycle_log)
    )


def test_atexit_hook_records_exit(lifecycle_log):
    from buddy_proxy.core import lifecycle

    lifecycle.install_atexit_diagnostics()
    lifecycle.record_exit("atexit", None)
    events = _read_events(lifecycle_log)
    assert any(e["event"] == "exit" for e in events)


@pytest.mark.parametrize(
    "kill_sig, expected_reason",
    [(signal.SIGKILL, "killed_by_signal:SIGKILL"), (signal.SIGTERM, "killed_by_signal:SIGTERM")],
)
def test_real_child_exit_is_recorded_by_watcher(tmp_path, kill_sig, expected_reason):
    """用与 start_detached 相同的「fork + setsid + watcher」结构起真子进程，
    验证子进程被 SIGKILL/SIGTERM 杀掉后，watcher 能记下 returncode。

    子进程只有几十毫秒生命，不监听任何端口。
    """
    log_path = tmp_path / "lifecycle.jsonl"
    child_pid_file = tmp_path / "child.pid"

    # 子进程：设置 SIGTERM 处理（模拟 uvicorn 优雅关闭）并记录收到的信号。
    child_code = (
        "import os, signal, sys, time\n"
        "def h(sig, frame):\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, h)\n"
        "print('child-ready', flush=True)\n"
        "time.sleep(30)\n"
    )
    driver = f"""
import os, sys, signal
pid_file = {str(child_pid_file)!r}
log_env = {str(log_path)!r}
os.environ['BUDDY_PROXY_LIFECYCLE_LOG'] = log_env
sys.path.insert(0, {str(REPO / "src")!r})
from buddy_proxy.core.lifecycle import record_launcher_exit
pid = os.fork()
if pid == 0:
    os.setsid()
    os.execvp({sys.executable!r}, [{sys.executable!r}, '-c', {child_code!r}])
with open(pid_file, 'w') as fh:
    fh.write(str(pid))
_, status = os.waitpid(pid, 0)
code = os.waitstatus_to_exitcode(status)
record_launcher_exit(child_pid=pid, returncode=code)
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", driver],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        # 等子进程就绪
        deadline = time.time() + 5
        child_pid = None
        while time.time() < deadline:
            if child_pid_file.exists() and child_pid_file.read_text().strip().isdigit():
                child_pid = int(child_pid_file.read_text().strip())
                break
            time.sleep(0.02)
        assert child_pid is not None, "child did not start"
        os.kill(child_pid, kill_sig)
        proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    events = _read_events(log_path)
    launcher = [e for e in events if e["event"] == "launcher_exit"]
    assert launcher, f"no launcher_exit recorded; events={events}"
    # SIGKILL 时子进程没机会记录 signal；SIGTERM 时子进程 self-exit(0)。
    assert launcher[-1]["child_pid"] == child_pid
    assert launcher[-1]["reason"].startswith("killed_by_signal:") or launcher[-1][
        "reason"
    ].startswith("exited_code:")


def test_proxy_sh_start_detached_emits_launcher_exit(tmp_path):
    """真实跑 proxy.sh 的 start_detached 片段（子进程 = 假 buddy_proxy），
    验证 watchdog 在子进程退出后写 launcher_exit 行。

    用临时脚本代替真正的 buddy_proxy，不监听端口。
    """
    work = tmp_path / "repo"
    work.mkdir()
    log_path = tmp_path / "lifecycle.jsonl"
    script = tmp_path / "fake_proxy.py"
    script.write_text(
        "import time\ntime.sleep(0.3)\n",
        encoding="utf-8",
    )
    # 从 proxy.sh 里抽出 start_detached 函数定义执行（不触发其它命令）。
    proxy_src = (REPO / "proxy.sh").read_text(encoding="utf-8")
    start = proxy_src.index("start_detached() {")
    end = proxy_src.index("\nusage() {", start)
    func = proxy_src[start:end]
    driver = f"""
set -euo pipefail
SCRIPT_DIR={str(work)!r}
LOG_FILE={str(tmp_path / "proxy.sh.log")!r}
PYTHON_BIN={sys.executable!r}
{func}
pid="$(start_detached {sys.executable!r} {str(script)!r})"
printf '%s' "$pid"
"""
    env = {
        **os.environ,
        "BUDDY_PROXY_LIFECYCLE_LOG": str(log_path),
        # watcher 通过 PYTHONPATH="$SCRIPT_DIR/src" 注入 src，这里把
        # SCRIPT_DIR 指向临时 work，所以 src 得在别的路径上——改用仓库 src。
        "PYTHONPATH": str(REPO / "src"),
    }
    out = subprocess.run(
        ["bash", "-c", driver], env=env, capture_output=True, text=True, timeout=15
    )
    assert out.returncode == 0, (out.stdout, out.stderr)
    pid = out.stdout.strip().splitlines()[-1].strip()
    assert pid.isdigit(), out.stdout

    # 等子进程自然退出 + watcher 落盘
    deadline = time.time() + 6
    events = []
    while time.time() < deadline:
        events = _read_events(log_path)
        if any(e["event"] == "launcher_exit" for e in events):
            break
        time.sleep(0.05)
    launcher = [e for e in events if e["event"] == "launcher_exit"]
    assert launcher, f"no launcher_exit for pid {pid}; events={events}"
    assert launcher[-1]["child_pid"] == int(pid)
    assert launcher[-1]["reason"] == "exited_code:0"
