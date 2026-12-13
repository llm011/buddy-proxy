"""通过本机 MiniMax Code 中文签到面板领取；不读取客户端账号凭据。"""

import subprocess
import threading
from datetime import datetime
from pathlib import Path

from ..core.paths import state_file

_LOCK = threading.Lock()
_SCRIPT = r"""
function run() {
    ObjC.import('Cocoa');
    ObjC.import('ApplicationServices');
    const apps = $.NSRunningApplication.runningApplicationsWithBundleIdentifier('com.minimax.agent.cn');
    if (!$.AXIsProcessTrusted()) return 'permission';
    if (Number(apps.count) !== 1) return 'offline';
    const app = $.AXUIElementCreateApplication(apps.firstObject.processIdentifier);
    function get(e, key) {
        const out = Ref();
        if ($.AXUIElementCopyAttributeValue(e, $('AX' + key), out) === 0)
            return ObjC.castRefToObject(out[0]);
    }
    const windows = get(app, 'Windows');
    if (!windows || !Number(windows.count)) return 'offline';
    const win = windows.firstObject;
    const value = (e, key) => ObjC.unwrap(get(e, key));
    const children = e => ObjC.unwrap(get(e, 'Children')) || [];
    function controls() {
        const result = [], stack = [win];
        // 超出预算时丢弃整轮结果，不能用部分列表判断领取按钮是否唯一。
        const deadline = Date.now() + 3000;
        let budget = 4000;
        while (stack.length) {
            if (--budget < 0 || Date.now() >= deadline) return null;
            const e = stack.pop(), role = value(e, 'Role');
            if (role === 'AXButton' || role === 'AXMenuItem') {
                result.push({e, role, labels: [value(e, 'Title'), value(e, 'Description')]});
            } else if (role !== 'AXStaticText') stack.push(...children(e));
        }
        return result;
    }
    const press = e => $.AXUIElementPerformAction(e, $('AXPress')) === 0;
    return claimPanel(controls, value, children, get, press);
}

// 只操作当前窗口；菜单、签到面板和回执都可能异步出现，各按钮最多按一次。
function claimPanel(controls, value, children, get, press) {
    let opened = false, selected = false, pressed = false;
    for (let attempt = 0; attempt < 12; attempt++) {
        const all = controls();
        if (!all) return 'busy';
        const buttons = all.filter(b => b.role === 'AXButton');
        const panel = buttons.some(b => b.labels.includes('关闭签到'));
        if (panel && buttons.some(b => b.labels.includes('今日已签到'))) return 'done';
        if (panel && !pressed) {
            const targets = buttons.filter(b => b.labels.some(t => /^签到得\s*\d[\d,]*$/.test(t)) && value(b.e, 'Enabled'));
            if (targets.length === 1) {
                if (!press(targets[0].e)) return 'unknown';
                pressed = true;
            }
        } else if (!panel && !pressed && !selected) {
            const menu = all.filter(b => b.role === 'AXMenuItem' && b.labels.includes('每日签到'));
            if (menu.length === 1 && value(menu[0].e, 'Enabled')) {
                if (!press(menu[0].e)) return 'panel';
                selected = true;
            } else if (!opened) {
                const usage = buttons.filter(b => b.labels.some(t => /^用量[:：]/.test(t)));
                if (usage.length !== 1 || menu.length) return 'panel';
                const parent = get(usage[0].e, 'Parent');
                if (!parent || value(parent, 'Role') !== 'AXGroup' || !children(parent).some(c =>
                    /^站内信/.test(value(c, 'Description'))) || !press(parent)) return 'panel';
                opened = true;
            }
        }
        delay(0.4);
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
            "message": "今日已签到" if done else "请保持中文 MiniMax Code 已登录、窗口打开且侧栏展开"}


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
        if result.stdout.strip() == "offline":
            raise RuntimeError("请打开 MiniMax Code 中文版并登录，保持窗口打开")
        if result.stdout.strip() == "busy":
            raise RuntimeError("MiniMax Code 界面读取超时，请切换到空白任务后重试")
        if result.returncode or result.stdout.strip() == "permission":
            raise RuntimeError("无法操作 MiniMax Code，请检查 macOS 辅助功能权限")
        if result.stdout.strip() != "done" or today != datetime.now().date().isoformat():
            raise RuntimeError("签到未确认，请打开 MiniMax Code 中文版每日签到面板后重试")
        state_file("minimax_code_checked_date").write_text(today)
        return status()
