"""codebuddy 顺位调整的前端即时反馈契约（2026-12-19 用户实报）。

## 背景

codebuddy 的 ▲▼ 重排接口会重查本通道全部账号额度（11 个号 × 2 个上游接口，
串行实测 7s+）。旧前端要等这个响应回来才重绘，而且「在飞锁」把等待期间的
连点直接吞掉；用户看到的体验是「点了完全没反应 / 调顺序一直没效果」。

现在前端在点击瞬间就乐观重排本地账号快照 + 额度条目（label 编号与数组顺序
一起换），立即重绘并提示；连点只把最新的完整顺位提交给后端，中间态响应不
覆盖乐观顺序。

JS 由本机 ``node`` 执行；没有 node 时整文件跳过（不是失败）——CI 有 node。
"""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess

import pytest

STATIC = pathlib.Path(__file__).resolve().parents[1] / "src" / "buddy_proxy" / "web" / "static"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="需要 node 跑面板 JS（CI 有，本机可选）"
)

_STUB = r"""
globalThis.BENEFITS = null;
globalThis.syncQuotaFold = () => {};
globalThis.refreshAll = () => {};
globalThis.toast = () => {};
globalThis.esc = s => String(s == null ? '' : s);
globalThis.document = {
  querySelector: () => null,
  querySelectorAll: () => [],
  getElementById: () => null,
};
"""


def _run_js(body: str) -> str:
    helpers = (STATIC / "benefits_accounts.js").read_text(encoding="utf-8")
    panel = (STATIC / "benefits_codebuddy.js").read_text(encoding="utf-8")
    script = (
        _STUB + helpers + "\n" + panel
        + "\n(async () => {\n" + body
        + "\n})().catch(e => { console.error(e); process.exit(1); });\n"
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True,
                          text=True, timeout=30)
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr}"
    return proc.stdout


def test_move_optimistically_reorders_and_coalesces_rapid_clicks():
    """点击瞬间 UI 就换位；连点合并提交，中间态响应不覆盖乐观顺序。"""
    out = _run_js(r"""
globalThis.BENEFITS = {providers: [{id: 'codebuddy', quota: {supported: true, items: [
  {label: 'CodeBuddy #1 · A包', remaining: 10},
  {label: 'CodeBuddy #2 · B包', remaining: 20},
  {label: 'CodeBuddy #3 · C包', remaining: 30},
]}}]};
CODEBUDDY_ACCTS = [
  {index: 1, id: 'a', alias: 'A'},
  {index: 2, id: 'b', alias: 'B'},
  {index: 3, id: 'c', alias: 'C'},
];
let CALLS = [], RESOLVERS = [];
globalThis.api = (path, opts) => {
  if (path.endsWith('/accounts/order')) {
    CALLS.push(JSON.parse(opts.body));
    return new Promise(res => RESOLVERS.push(res));
  }
  return Promise.resolve({enabled: true, accounts: []});
};
const order = () => CODEBUDDY_ACCTS.map(a => a.id);
const labels = () => BENEFITS.providers[0].quota.items.map(i => i.label);
const resp = ids => ({
  enabled: true,
  accounts: ids.map((id, i) => ({index: i + 1, id, alias: id.toUpperCase()})),
  quota: {supported: true, items: ids.map((id, i) => ({
    label: `CodeBuddy #${i + 1} · ${id.toUpperCase()}包`,
  }))},
});
// 第一下：a 从 #1 下移到 #2；不 await，先检查本地是否已经换位
const p1 = codebuddyMoveAccount(1, 1, 'a', false);
const immediate = {order: order(), labels: labels()};
// 上一发还没回：连点第二下（a 现在在 #2，再下移到 #3）
const p2 = codebuddyMoveAccount(2, 1, 'a', false);
const immediate2 = {order: order(), labels: labels()};
// 第一发响应（中间态 b,a,c）到达：不能把本地乐观顺序盖回去
RESOLVERS[0](resp(['b', 'a', 'c']));
await new Promise(r => setTimeout(r, 0));
await new Promise(r => setTimeout(r, 0));
while (RESOLVERS.length < 2) await new Promise(r => setTimeout(r, 0));
const afterFirst = {order: order(), labels: labels()};
RESOLVERS[1](resp(['b', 'c', 'a']));
await Promise.all([p1, p2]);
console.log(JSON.stringify({
  immediate, immediate2, afterFirst,
  calls: CALLS, finalOrder: order(), finalLabels: labels(),
}));
""")
    data = json.loads(out.strip().splitlines()[-1])
    assert data["immediate"] == {
        "order": ["b", "a", "c"],
        "labels": ["CodeBuddy #1 · B包", "CodeBuddy #2 · A包", "CodeBuddy #3 · C包"],
    }, "点击后必须立刻换位（不能等后端 7s 重查额度）"
    assert data["immediate2"]["order"] == ["b", "c", "a"]
    assert data["immediate2"]["labels"] == [
        "CodeBuddy #1 · B包", "CodeBuddy #2 · C包", "CodeBuddy #3 · A包"]
    assert data["calls"] == [
        {"ids": ["b", "a", "c"], "region": "cn"},
        {"ids": ["b", "c", "a"], "region": "cn"},
    ], "连点只提交最新完整顺位，且中间态不并发发出去"
    assert data["afterFirst"]["order"] == ["b", "c", "a"], "中间态响应不能覆盖乐观顺序"
    assert data["finalOrder"] == ["b", "c", "a"]
    assert data["finalLabels"] == [
        "CodeBuddy #1 · B包", "CodeBuddy #2 · C包", "CodeBuddy #3 · A包"]
