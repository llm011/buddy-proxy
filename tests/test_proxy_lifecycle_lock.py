"""Run real management shells with fake listeners/signals, never a live proxy."""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys
import time

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture
def sandbox(tmp_path):
    work = tmp_path / "repo"
    work.mkdir()
    shutil.copy2(REPO / "proxy.sh", work / "proxy.sh")
    venv = work / ".venv" / "bin"
    venv.mkdir(parents=True)
    # fake「buddy_proxy」：不会真起一个服务，只是让 PID_FILE 里的 pid 保持存活
    # （sleep 被下面的 hooks 覆盖，因此这里自己 /bin/sleep），同时记录 fd9
    # 是否在后台拉起后仍然开着（关掉=没继承锁）。
    # 这个 shim 只认 `-m buddy_proxy`，其余 `-m buddy_proxy.core.*` 一律退出 1，
    # 让 proxy.sh 的 gatewayctl_available 判不可用、回落 legacy 实现——
    # 本测试锁的是 legacy 互斥锁/legacy 语义；supervisor 路径在
    # tests/test_gateway_supervisor.py 用真实 python 测。
    shim = venv / "python"
    shim.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = \"-m\" ] && [ \"$2\" = \"buddy_proxy\" ]; then\n"
        "  if ( : <&9 ) 2>/dev/null; then\n"
        "    printf leaked > \"$FAKE/fd-leaked\"\n"
        "  else\n"
        "    printf closed > \"$FAKE/fd-closed\"\n"
        "  fi\n"
        "  exec /bin/sleep 300\n"
        "fi\n"
        "case \"$2\" in\n"
        "  buddy_proxy.core.*) exit 1 ;;\n"
        "esac\n"
        f"exec {sys.executable} \"$@\"\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    alias = tmp_path / "alias"
    alias.symlink_to(work, target_is_directory=True)
    hooks = tmp_path / "hooks.sh"
    hooks.write_text(r'''
find_port_pid() {
    [[ -f "$FAKE/listener" ]] && cat "$FAKE/listener"
}
# Original function definitions replace these; override external commands instead.
lsof() { [[ -f "$FAKE/listener" ]] && cat "$FAKE/listener"; }
ps() { printf 'python3 -m buddy_proxy --host 127.0.0.1 --port 18787\n'; }
pkill() { printf '%s pkill\n' "$ACTOR" >> "$FAKE/events"; }
kill() {
    if [[ "$1" == -0 ]]; then [[ -f "$FAKE/alive-$2" ]]; return; fi
    printf '%s kill %s\n' "$ACTOR" "$*" >> "$FAKE/events"
    if [[ "${HOLD_STOP:-}" == 1 && "$ACTOR" == A ]]; then
        touch "$FAKE/ready-stop"
        while [[ ! -f "$FAKE/release-stop" ]]; do /bin/sleep 0.01; done
    fi
    local p="${@: -1}"
    rm -f "$FAKE/alive-$p" "$FAKE/listener"
}
# 不能 stub start_detached：proxy.sh 里同名函数的定义会覆盖这里（BASH_ENV
# 先于脚本函数定义执行）。改用沙箱 .venv/bin/python 这个 shim 观察 fd9。
sleep() {
    if [[ -n "${new_pid:-}" ]]; then
        if [[ "$MODE" == fail ]]; then
            printf '999999\n' > "$PID_FILE"
            return
        fi
        touch "$FAKE/alive-$new_pid"
        if [[ "$ACTOR" == A && ! -f "$FAKE/release" ]]; then
            touch "$FAKE/ready"
            while [[ ! -f "$FAKE/release" ]]; do /bin/sleep 0.01; done
        fi
        printf '%s\n' "$new_pid" > "$FAKE/listener"
    fi
}
''')
    env = {
        **os.environ, "BASH_ENV": str(hooks), "FAKE": str(tmp_path),
        "FAKE_PYTHON": sys.executable, "HOME": str(tmp_path / "home"),
        "PROXY_PORT": "18787", "PROXY_EXTRA_ARGS": "--fake", "MODE": "ok",
    }
    return tmp_path, work, alias, env


def wait_file(path):
    deadline = time.monotonic() + 5
    while not path.exists():
        if time.monotonic() > deadline:
            pytest.fail(f"timed out waiting for {path.name}")
        time.sleep(0.01)


def instance_lock(env) -> pathlib.Path:
    """端口级全局锁文件（在全局状态目录 instances/<port>/ 下，不在仓库 logs/）。"""
    port = env["PROXY_PORT"]
    return pathlib.Path(env["HOME"]) / ".buddy-proxy" / "instances" / port / "proxy.lock"


def events_text(state):
    """events 文件只在有 kill/pkill 记录时才被创建；没写过 = 空串。"""
    path = state / "events"
    return path.read_text() if path.exists() else ""


@pytest.mark.parametrize("action", ["start", "restart"])
@pytest.mark.parametrize("following", ["start", "stop", "restart"])
def test_concurrent_alias_lifecycle_is_serialized(sandbox, action, following):
    state, work, alias, env = sandbox
    # Existing fake instance makes restart exercise stop -> pause -> start.
    if action == "restart":
        (work / "logs").mkdir()
        (work / "logs" / "proxy.pid").write_text("888888\n")
        (state / "alive-888888").touch()
        (state / "listener").write_text("888888\n")
    first = subprocess.Popen(
        ["bash", str(work / "proxy.sh"), action], env={**env, "ACTOR": "A"},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    second = None
    try:
        wait_file(state / "ready")
        second = subprocess.Popen(
            ["bash", str(alias / "proxy.sh"), following],
            env={**env, "ACTOR": "B"}, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True,
        )
        # B must remain outside lifecycle while A has written a not-yet-listening PID.
        with pytest.raises(subprocess.TimeoutExpired):
            second.communicate(timeout=0.2)
        assert "B" not in events_text(state)
        (state / "release").touch()
        out_a = first.communicate(timeout=5)[0]
        out_b = second.communicate(timeout=5)[0]
        assert first.returncode == second.returncode == 0, (out_a, out_b)
        assert "started (pid=" in out_a
        if following == "start":
            assert "already running" in out_b
            assert "B" not in events_text(state)
        elif following == "stop":
            assert "stopped" in out_b
            assert not (work / "logs" / "proxy.pid").exists()
        else:
            assert "stopped" in out_b and "started (pid=" in out_b
        if following != "stop":
            assert (work / "logs" / "proxy.pid").read_text() == (state / "listener").read_text()
        assert os.stat(work).st_ino == os.stat(alias).st_ino
        wait_file(state / "fd-closed")
        assert not (state / "fd-leaked").exists()
        assert instance_lock(env).exists()
    finally:
        # Release blocked test shells, without ever signalling real processes.
        (state / "release").touch()
        first.communicate(timeout=5)
        if second is not None:
            second.communicate(timeout=5)


@pytest.mark.parametrize("action", ["stop", "restart"])
def test_stop_phase_holds_lock(sandbox, action):
    state, work, alias, env = sandbox
    (work / "logs").mkdir()
    (work / "logs" / "proxy.pid").write_text("888888\n")
    (state / "alive-888888").touch()
    (state / "listener").write_text("888888\n")
    (state / "release").touch()
    first = subprocess.Popen(
        ["bash", str(work / "proxy.sh"), action],
        env={**env, "ACTOR": "A", "HOLD_STOP": "1"},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    second = None
    try:
        wait_file(state / "ready-stop")
        second = subprocess.Popen(
            ["bash", str(alias / "proxy.sh"), "restart"],
            env={**env, "ACTOR": "B"}, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True,
        )
        with pytest.raises(subprocess.TimeoutExpired):
            second.communicate(timeout=0.2)
        assert "B" not in events_text(state)
        (state / "release-stop").touch()
        out_a = first.communicate(timeout=5)[0]
        out_b = second.communicate(timeout=5)[0]
        assert first.returncode == second.returncode == 0, (out_a, out_b)
        assert "started (pid=" in out_b
    finally:
        (state / "release-stop").touch()
        first.communicate(timeout=5)
        if second is not None:
            second.communicate(timeout=5)


def test_failed_start_preserves_replacement_pid(sandbox):
    state, work, _, env = sandbox
    result = subprocess.run(
        ["bash", str(work / "proxy.sh"), "start"],
        env={**env, "ACTOR": "A", "MODE": "fail"},
        capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 1
    assert "FAILED to start" in result.stdout
    assert (work / "logs" / "proxy.pid").read_text() == "999999\n"
    wait_file(state / "fd-closed")
    # Kernel lock must have been released even on failure (no stale lock dir).
    import fcntl
    with instance_lock(env).open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
