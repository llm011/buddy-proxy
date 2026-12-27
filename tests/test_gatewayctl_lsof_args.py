"""回归测试：gatewayctl 调 lsof 时 -iTCP 必须与端口连写（-iTCP:8787）。

macOS 的 lsof 不接受拆开的 `['-iTCP', '8787']`（会把 8787 当文件名报
status error 并返回非零/空 stdout），曾导致 gatewayctl 永远把在跑的 8787
误判为「not running」，stop 没停旧进程、start 的 supervisor bind 报 Address in use。
"""
from __future__ import annotations

from types import SimpleNamespace

from buddy_proxy.core import gatewayctl


def test_listener_info_passes_combined_itcp_flag(monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        # 模拟真实 macOS lsof：拆开的 -iTCP 会报 status error 并输出空 stdout
        if "-iTCP" in cmd:
            return SimpleNamespace(returncode=1, stdout="", stderr="status error")
        return SimpleNamespace(returncode=0, stdout="p23582\ncomm:python3\n", stderr="")

    # 第二条 ps 调用也走同一个 fake_run，按 argv 首元素分流
    def router(cmd, **kwargs):
        if cmd[0] == "ps":
            return SimpleNamespace(returncode=0, stdout="python -m buddy_proxy --port 8787\n", stderr="")
        return fake_run(cmd, **kwargs)

    monkeypatch.setattr(gatewayctl.subprocess, "run", router)
    info = gatewayctl._listener_info(8787)
    assert f"-iTCP:{8787}" in seen["cmd"]
    assert "-iTCP" not in seen["cmd"]
    assert info["pid"] == 23582
