"""通过本机 MiniMax Code 中文签到面板领取；不读取客户端账号凭据。"""

import subprocess
import threading
from datetime import datetime
from pathlib import Path

from ..core.paths import state_file

_LOCK = threading.Lock()
_SCRIPT = r"""
function run() {
    const apps = Application('System Events').processes.whose({bundleIdentifier: 'com.minimax.agent.cn'})();
    if (apps.length !== 1 || !apps[0].windows.length) return 'offline';
    const win = apps[0].windows[0];
    let pressed = false;
    for (let attempt = 0; attempt < 8; attempt++) {
        const buttons = win.entireContents().filter(e => e.role() === 'AXButton');
        const labels = e => [e.description(), e.name()];
        const panel = buttons.some(e => labels(e).includes('关闭签到'));
        if (panel && buttons.some(e => labels(e).includes('今日已签到'))) return 'done';
        if (!pressed) {
            const targets = buttons.filter(e => labels(e).some(t => /^签到得\s*\d[\d,]*$/.test(t)) && e.enabled());
            if (!panel || targets.length !== 1) return 'panel';
            targets[0].actions.byName('AXPress').perform();
            pressed = true;
        }
        delay(0.5);
    }
    return 'unknown';
}
"""


def enabled() -> bool:
    return state_file("minimax_code_checkin").is_file() and Path("/usr/bin/osascript").exists()


def status() -> dict:
    # 轮询福利页不操作桌面；只缓存有界面回执的当天成功记录。
    marker = state_file("minimax_code_checked_date")
    done = marker.is_file() and marker.read_text().strip() == datetime.now().date().isoformat()
    return {"checked_in": done, "claimable": not done,
            "message": "今日已签到" if done else "请打开 MiniMax Code 中文版的每日签到面板"}


def claim() -> dict:
    with _LOCK:
        if not enabled():
            raise RuntimeError("本机未启用 MiniMax Code 签到")
        current = status()
        if current["checked_in"]:
            return current
        today = datetime.now().date().isoformat()
        try:
            result = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-"], input=_SCRIPT, text=True,
                                    capture_output=True, timeout=20, check=False)
        except subprocess.TimeoutExpired:
            raise RuntimeError("MiniMax Code 签到超时，请查看客户端") from None
        if result.returncode:
            raise RuntimeError("无法操作 MiniMax Code，请检查 macOS 辅助功能及自动化权限")
        if result.stdout.strip() != "done" or today != datetime.now().date().isoformat():
            raise RuntimeError("签到未确认，请打开 MiniMax Code 中文版每日签到面板后重试")
        state_file("minimax_code_checked_date").write_text(today)
        return status()
