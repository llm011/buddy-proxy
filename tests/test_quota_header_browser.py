"""真实 Chromium 离线验额度卡标题：尺寸、换行、鼠标 / 键盘 / 触屏。"""

import os
import pathlib
import shutil
import subprocess

import pytest


def test_quota_header_in_chromium():
    if not shutil.which("node") or not all(
        os.environ.get(var) for var in ("BUDDY_PLAYWRIGHT_MODULE", "BUDDY_CHROME_PATH")
    ):
        pytest.skip("set BUDDY_PLAYWRIGHT_MODULE and BUDDY_CHROME_PATH for offline Chrome checks")
    result = subprocess.run(
        ["node", str(pathlib.Path(__file__).with_name("quota_header_browser.cjs"))],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
