"""发现 JoyCode 桌面端拉起的本地 sidecar，并读取非敏感账号元数据。"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


APP_PATH = Path("/Applications/JoyCode.app")
API_PREFIX = "/api/saas/openai/v1"


def joycode_home() -> Path:
    return Path(os.path.expanduser(os.getenv("JOYCODE_HOME", "~/.joycode")))


def app_path() -> Path:
    return Path(os.getenv("JOYCODE_APP_PATH", str(APP_PATH))).expanduser()


def app_version() -> str:
    try:
        text = (app_path() / "Contents/Info.plist").read_text("utf-8")
        match = re.search(
            r"<key>CFBundleShortVersionString</key>\s*<string>([^<]+)</string>", text)
        return match.group(1) if match else ""
    except OSError:
        return ""


@dataclass(frozen=True)
class JoyCodeEndpoint:
    pid: int
    port: int
    bearer_token: str = field(default="", repr=False, compare=False)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}{API_PREFIX}"

    @property
    def models_url(self) -> str:
        return f"{self.base_url}/models"

    @property
    def responses_url(self) -> str:
        return f"{self.base_url}/responses"


def _find_sidecar() -> tuple[int, str] | None:
    try:
        result = subprocess.run(
            ["pgrep", "-lf", "codex-app-server"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    for line in result.stdout.splitlines():
        pid_text, _, command = line.strip().partition(" ")
        executable = command.split(" ", 1)[0]
        if not executable.endswith("/codex-app-server"):
            continue
        try:
            return int(pid_text), command
        except ValueError:
            continue
    return None


def discover() -> JoyCodeEndpoint | None:
    found = _find_sidecar()
    if found is None:
        return None
    pid, command = found
    match = re.search(r"(?:^|\s)--port(?:=|\s+)(\d+)(?:\s|$)", command)
    if match is None:
        # 0.7.0 不再传 --port，端口写在 model_providers 的本地 base_url 里。
        match = re.search(r'base_url="http://127\.0\.0\.1:(\d+)/api/saas/openai/v1"', command)
    if match is None:
        return None
    token = re.search(r'experimental_bearer_token="([^"]+)"', command)
    try:
        return JoyCodeEndpoint(
            pid=pid, port=int(match.group(1)),
            bearer_token=token.group(1) if token else "",
        )
    except ValueError:
        return None


def identity() -> dict[str, str]:
    try:
        data = json.loads((joycode_home() / "auth.json").read_text("utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
    account_id = str(data.get("userId") or tokens.get("account_id") or "")
    display_name = str(data.get("realName") or data.get("userName") or "")
    if not account_id and not data.get("refresh_token") and not tokens.get("refresh_token"):
        return {}
    return {"account_id": account_id or "joycode", "display_name": display_name or "JoyCode"}


def describe_state() -> dict[str, Any]:
    endpoint = discover()
    installed = app_path().is_dir()
    state: dict[str, Any] = {
        "ready": endpoint is not None,
        "installed": installed,
        "running": endpoint is not None,
        "port": endpoint.port if endpoint else None,
        "pid": endpoint.pid if endpoint else None,
        "app_version": app_version(),
        **identity(),
    }
    if endpoint:
        state["base_url"] = endpoint.base_url
        state["hint"] = "JoyCode 本地 API 已就绪"
    elif installed:
        state["hint"] = "请先打开并登录 JoyCode 桌面端；当前版本需由桌面端拉起本地 API。"
    else:
        state["hint"] = "未检测到 JoyCode.app，请先安装并登录 JoyCode 桌面端。"
    return state
