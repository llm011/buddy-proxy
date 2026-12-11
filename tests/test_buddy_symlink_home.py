"""``buddy`` 通过符号链接启动时必须解析回真实仓库目录。"""

from __future__ import annotations

import os
import pathlib
import shlex
import shutil
import subprocess

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
BUDDY = REPO / "buddy"


pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("readlink") is None,
    reason="需要 bash 与 readlink",
)


def test_relative_symlink_resolves_buddy_home_without_env(tmp_path: pathlib.Path) -> None:
    root = tmp_path / "root"
    work = root / "app"
    bin_dir = root / "bin"
    work.mkdir(parents=True)
    bin_dir.mkdir(parents=True)

    shutil.copy2(BUDDY, work / "buddy")
    (work / "buddy").chmod(0o755)

    proxy_log = tmp_path / "proxy.log"
    proxy = work / "proxy.sh"
    proxy.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> {shlex.quote(str(proxy_log))}\n",
        encoding="utf-8",
    )
    proxy.chmod(0o755)

    link = bin_dir / "buddy"
    link.symlink_to(pathlib.Path("../app/buddy"))

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    for command in ("curl", "open", "xdg-open"):
        executable = fake_bin / command
        executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        executable.chmod(0o755)

    env = os.environ.copy()
    env["HOME"] = str(tmp_path)
    env.pop("BUDDY_HOME", None)
    env["PATH"] = f"{fake_bin}:{os.environ['PATH']}"

    proc = subprocess.run(
        [str(link), "start"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert proc.returncode == 0, proc.stderr
    assert proxy_log.read_text(encoding="utf-8").splitlines() == ["start"]
