"""`pattern_kill` 不能误杀 `start_detached` 的 watcher。

2026-12-27 实测：`pkill -9 -f "buddy_proxy --host 127.0.0.1 --port 8787"` 把
watcher 也杀了 —— watcher 的 cmdline 是 `python -c '<脚本>' <pid_file> --host
127.0.0.1 --port 8787 ...`，里面也有连续子串 `buddy_proxy --host 127.0.0.1
--port 8787`（`$@` 拼在 argv 末尾）。watcher 一死就没人能补记
`launcher_exit`，下次服务被 SIGKILL 就成了悬案。

两条防线：
1. `start_detached` 把子进程 argv 走环境变量 base64，watcher 的 cmdline 不再带
   `--host ... --port ...` 子串；
2. `pattern_kill` 不再用 `pkill -f`，而是逐个核对 `ps` cmdline：必须是
   `python … -m buddy_proxy` 且 host/port 一致，`python -c` watcher 一律跳过。
"""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parents[1]
PROXY_SH = REPO / "proxy.sh"


def _proxy_sh_function(name: str) -> str:
    """从 proxy.sh 抽取一个函数定义（到行首 `}` 为止）。"""
    lines = PROXY_SH.read_text(encoding="utf-8").splitlines()
    out: list[str] = []
    inside = False
    for line in lines:
        if not inside and line.startswith(f"{name}() {{"):
            inside = True
        if inside:
            out.append(line)
            if line == "}":
                break
    assert inside, f"function {name} not found in proxy.sh"
    return "\n".join(out)


def _run_pattern_kill(tmp_path, fake_ps_output: str, extra_env: dict | None = None):
    """在临时脚本里跑 pattern_kill（ps stubbed 成给定输出、kill 记录到 events）。"""
    work = tmp_path / "work"
    work.mkdir()
    events = tmp_path / "events"
    script = tmp_path / "driver.sh"
    script.write_text(
        "set -euo pipefail\n"
        "PROXY_HOST=127.0.0.1\n"
        "PROXY_PORT=18795\n"
        f"EVENTS={str(events)!r}\n"
        'kill() { printf "kill %s\\n" "$*" >> "$EVENTS"; }\n'
        'ps() { printf "%s\\n" "$FAKE_PS"; }\n'
        + _proxy_sh_function("pattern_kill")
        + "\npattern_kill\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "FAKE_PS": fake_ps_output,
        **(extra_env or {}),
    }
    out = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, timeout=10
    )
    assert out.returncode == 0, (out.stdout, out.stderr)
    text = events.read_text() if events.exists() else ""
    return text.splitlines()


def test_pattern_kill_skips_watcher_python_c(tmp_path):
    """`python -c` 的 watcher（cmdline 含 -c 且这次还带 --host/--port）绝不能被 kill。"""
    ps_out = (
        "1111 /usr/bin/python3 -c 'import os\\nimport sys' /tmp/pid 1111 "
        "buddy_proxy --host 127.0.0.1 --port 18795\n"
        "2222 /usr/bin/python3 -m buddy_proxy --host 127.0.0.1 --port 18795\n"
    )
    kills = _run_pattern_kill(tmp_path, ps_out)
    assert not any("1111" in k for k in kills), kills
    assert any("2222" in k for k in kills), kills


def test_pattern_kill_only_matching_port(tmp_path):
    """不能误伤其它端口的 buddy_proxy 实例。"""
    ps_out = (
        "2222 /usr/bin/python3 -m buddy_proxy --host 127.0.0.1 --port 18795\n"
        "3333 /usr/bin/python3 -m buddy_proxy --host 127.0.0.1 --port 9000\n"
    )
    kills = _run_pattern_kill(tmp_path, ps_out)
    assert any("2222" in k for k in kills), kills
    assert not any("3333" in k for k in kills), kills


def test_pattern_kill_uses_ps_not_pkill():
    """`pattern_kill` 不再用 `pkill -f`（它的 -f 正则会把 watcher / 调用方 shell 带走）。"""
    body = _proxy_sh_function("pattern_kill")
    assert "pkill" not in body
    assert "-m[[:space:]]+buddy_proxy" in body


def test_is_proxy_cmd_requires_dash_m():
    """is_proxy_cmd 必须要求 `-m buddy_proxy`：`python -c` watcher 不算服务进程。"""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        p = pathlib.Path(td) / "driver.sh"
        p.write_text(
            "set -euo pipefail\n"
            + _proxy_sh_function("is_proxy_cmd")
            + '\nps() { printf "%s\\n" "$FAKE_PS"; }\n'
            + 'is_proxy_cmd 123 && echo yes || echo no\n',
            encoding="utf-8",
        )
        for ps_out, expect in (
            ("python3 -m buddy_proxy --host 127.0.0.1 --port 18795", "yes"),
            ("python3 -c 'import x' buddy_proxy --host 127.0.0.1 --port 18795", "no"),
        ):
            out = subprocess.run(
                ["bash", str(p)],
                env={**os.environ, "FAKE_PS": ps_out},
                capture_output=True, text=True, timeout=10,
            )
            assert out.stdout.strip() == expect, (ps_out, out.stdout, out.stderr)


def test_start_detached_passes_argv_via_env_not_argv():
    """watcher 的 argv 末尾不能再带 `--host ... --port ...`（否则 pkill -f 会连坐）。"""
    body = _proxy_sh_function("start_detached")
    assert "BUDDY_DETACH_CMD_B64" in body
    assert "base64" in body
    # 不能把 "$@" 直接拼在 python -c 的 argv 上
    assert '"$pid_file" "$@"' not in body


def test_read_source_version_prefers_pyproject(monkeypatch, tmp_path):
    """`_app_version` 在源码树里读 pyproject.toml（不是旧 egg-info）。"""
    from buddy_proxy.core import logging_setup, lifecycle

    monkeypatch.setattr(logging_setup, "read_source_version", lambda: "9.9.99")
    monkeypatch.setattr(
        logging_setup, "get_runtime_info", lambda: {"app_version": "0.0.1-old"}
    )
    # _app_version 先走 read_source_version
    assert lifecycle._app_version() == "9.9.99"


def test_start_detached_watcher_cmdline_has_no_host_port(tmp_path):
    """真起一个 start_detached：watcher 的 cmdline 不能带 --host/--port 子串。"""
    work = tmp_path / "repo"
    work.mkdir()
    script = tmp_path / "sleepy.py"
    script.write_text("import time\ntime.sleep(3)\n", encoding="utf-8")
    driver = tmp_path / "driver.sh"
    driver.write_text(
        "set -euo pipefail\n"
        f"SCRIPT_DIR={str(work)!r}\n"
        f"LOG_FILE={str(tmp_path / 'proxy.sh.log')!r}\n"
        f"PYTHON_BIN={sys.executable!r}\n"
        + _proxy_sh_function("start_detached")
        + "\n"
        # 用临时脚本代替 buddy_proxy（child 只 sleep，不监听端口），
        # 但给它传与真实启动相同的 `-m buddy_proxy --host ... --port ...` argv，
        # 这样旧实现会把这段拼进 watcher cmdline（正是 bug 的触发条件）。
        f"pid=\"$(start_detached {sys.executable!r} {str(script)!r} "
        f"-m buddy_proxy --host 127.0.0.1 --port 18795)\"\n"
        "printf '%s' \"$pid\"\n",
        encoding="utf-8",
    )
    out = subprocess.run(
        ["bash", str(driver)], capture_output=True, text=True, timeout=15,
        env={**os.environ, "PYTHONPATH": str(REPO / "src")},
    )
    assert out.returncode == 0, (out.stdout, out.stderr)
    pid = out.stdout.strip().splitlines()[-1].strip()
    try:
        assert pid.isdigit()
        ppid = subprocess.run(
            ["ps", "-o", "ppid=", "-p", pid], capture_output=True, text=True
        ).stdout.strip()
        assert ppid.isdigit()
        watcher_cmd = subprocess.run(
            ["ps", "-o", "command=", "-p", ppid], capture_output=True, text=True
        ).stdout
        # 关键：watcher cmdline 里没有 --host 127.0.0.1 --port 18795
        assert "--host 127.0.0.1 --port 18795" not in watcher_cmd, watcher_cmd
    finally:
        for p in (pid,) if isinstance(pid, str) and pid.isdigit() else ():
            subprocess.run(["kill", "-9", p], capture_output=True)
        # watcher 会等子进程退出后自然退出


def test_read_source_version_reads_pyproject():
    from buddy_proxy.core.logging_setup import read_source_version

    v = read_source_version()
    assert v is not None and v.count(".") >= 2
    assert v == _pyproject_version()
    # 不是旧 egg-info 里可能滞后的值（只要能读到 pyproject 就该一致）
    text = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    assert f'version = "{v}"' in text


def test_read_source_version_ignores_unrelated_pyproject(tmp_path, monkeypatch):
    """wheel 装进 site-packages 后旁边凑巧有 pyproject.toml，不该误读别人版本。"""
    from buddy_proxy.core import logging_setup

    # 造一个「不是 buddy-proxy 源码树」的目录：parents[3] 有 pyproject.toml，
    # 但没有 src/buddy_proxy —— 不能认成自己的源码树。
    nested = tmp_path / "a" / "b" / "c"
    nested.mkdir(parents=True)
    fake_file = nested / "logging_setup.py"
    fake_file.write_text("", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nversion = "9.9.9"\n', encoding="utf-8"
    )
    monkeypatch.setattr(logging_setup, "__file__", str(fake_file))
    assert logging_setup.read_source_version() is None


def _pyproject_version() -> str:
    import re

    text = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r'(?m)^version\s*=\s*"([^"]+)"', text)
    assert m
    return m.group(1)


def test_lifecycle_paths_no_longer_call_pattern_kill():
    """start/stop/restart 路径不许再调用全机 pattern_kill（跨实例误杀根因）。

    2026-12-27 晚：worktree A 的 ``proxy.sh restart`` 读自己那份过期 pid 后，
    ``pattern_kill`` 用 ps 扫全机把正在服务所有客户端的正式 8787 ``kill -9``，
    一晚上十来次莫名重启。修复后这是第一刀：全机 pattern 扫描不再出现在
    lifecycle 路径里，只保留「端口监听者 + 本实例 pid」的定向处理。
    """
    text = PROXY_SH.read_text(encoding="utf-8")
    # 除了函数定义那一行，其余地方不应再出现 pattern_kill 调用/引用（注释除外）。
    code_lines = [
        ln for ln in text.splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]
    call_lines = [ln for ln in code_lines if "pattern_kill" in ln]
    assert call_lines == ["pattern_kill() {"], (
        "pattern_kill 不应在 lifecycle 路径里被调用（只保留函数定义）：\n"
        + "\n".join(call_lines)
    )


def test_cmd_stop_does_not_kill_by_global_pattern():
    """cmd_stop / cmd_stop_legacy 里不能再有全机扫描后的批量 kill -9。"""
    body = _proxy_sh_function("cmd_stop_legacy")
    assert "pattern_kill" not in body
    # 也不许出现 `ps -eo` + 循环匹配所有 pid 的模式
    assert "ps -eo" not in body
