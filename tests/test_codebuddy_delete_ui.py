"""codebuddy 删除账号的前端就地更新契约（不整页 refreshAll）。

## 背景

用户在额度页对 CodeBuddy 做「删除账号」时，旧实现拿到 ``r.accounts`` 后调
``refreshAll()`` → ``loadData([overview, stats, benefits], true)``，整页
``/ui/api/benefits?fast=1`` 重新拉一遍、每个 provider 的额度卡都重新
loading / 重绘，别的通道的卡片跟着闪。用户要求不要整块刷新。

现在后端 delete 和 order 一样带回**重查后的** ``quota``（见
``ui_codebuddy_accounts_delete``）；前端 ``codebuddyDeleteAccount`` 成功后就地
``CODEBUDDY_ACCTS = r.accounts`` + 把 ``r.quota`` 并进 ``BENEFITS`` +
``renderCodebuddyPanel()`` / ``syncQuotaFold()``，**不**调 ``refreshAll()``。

响应没带 ``quota``（旧服务 / 重查失败）时按账号快照把被删账号的额度条目从
BENEFITS 里摘掉、后面的 ``#N`` 前移一位，同样只重绘本面板——被删账号的卡
不会拖到下一轮轮询才消失。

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


def test_delete_updates_in_place_without_full_refresh():
    """删除成功：就地换快照 + 合并返回的 quota + 只重绘本面板，不整页 refreshAll。"""
    out = _run_js(r"""
globalThis.BENEFITS = {providers: [{id: 'codebuddy', quota: {supported: true, items: [
  {label: 'CodeBuddy #1 · A包', remaining: 10},
  {label: 'CodeBuddy #2 · B包', remaining: 20},
]}}]};
CODEBUDDY_ACCTS = [
  {index: 1, id: 'a', alias: 'A'},
  {index: 2, id: 'b', alias: 'B'},
];
let CALLS = [], REFRESHED = 0, RENDERED = 0, SYNCED = 0;
// confirmAccountDelete 弹窗走 closeModal 路径：直接替掉确认函数
codebuddyConfirmDelete = async () => true;
globalThis.refreshAll = () => REFRESHED++;
globalThis.renderCodebuddyPanel = () => RENDERED++;
globalThis.syncQuotaFold = () => SYNCED++;
globalThis.api = async (path, opts) => {
  CALLS.push({path, body: opts ? JSON.parse(opts.body) : null});
  return {
    enabled: true,
    accounts: [{index: 1, id: 'b', alias: 'B'}],
    quota: {id: 'codebuddy', quota: {supported: true, items: [
      {label: 'CodeBuddy #1 · B包', remaining: 20},
    ]}},
  };
};
await codebuddyDeleteAccount('a');
console.log(JSON.stringify({
  calls: CALLS, refreshed: REFRESHED, rendered: RENDERED, synced: SYNCED,
  accts: CODEBUDDY_ACCTS.map(a => a.id),
  quotaLabels: globalThis.BENEFITS.providers[0].quota.items.map(i => i.label),
}));
""")
    data = json.loads(out.strip().splitlines()[-1])
    assert len(data["calls"]) == 1, f"只该打 delete 这一发: {data['calls']}"
    assert data["calls"][0]["path"] == "/ui/api/codebuddy/accounts/delete"
    assert data["calls"][0]["body"] == {"id": "a"}
    assert data["refreshed"] == 0, "删除不整页 refreshAll（别的通道不能跟着闪）"
    assert data["rendered"] == 1, "只重绘 codebuddy 面板"
    assert data["synced"] == 1, "重绘后校准折叠"
    assert data["accts"] == ["b"]
    assert data["quotaLabels"] == ["CodeBuddy #1 · B包"], "额度快照用响应带回的那份"


def test_delete_falls_back_to_local_quota_trim_when_no_quota_returned():
    """响应没带 quota（旧服务/重查失败）：本地摘掉被删账号的块并前移后面的 #N。"""
    out = _run_js(r"""
globalThis.BENEFITS = {providers: [{id: 'codebuddy', quota: {supported: true, items: [
  {label: 'CodeBuddy #1 · A包', remaining: 10},
  {label: 'CodeBuddy #2 · B包', remaining: 20},
  {label: 'CodeBuddy #3 · C包', remaining: 30},
  {label: '查询失败说明条', query_failed: true},
]}}]};
CODEBUDDY_ACCTS = [
  {index: 1, id: 'a', alias: 'A'},
  {index: 2, id: 'b', alias: 'B'},
  {index: 3, id: 'c', alias: 'C'},
];
let REFRESHED = 0, RENDERED = 0;
codebuddyConfirmDelete = async () => true;
globalThis.refreshAll = () => REFRESHED++;
globalThis.renderCodebuddyPanel = () => RENDERED++;
globalThis.syncQuotaFold = () => {};
globalThis.api = async () => ({
  enabled: true,
  accounts: [{index: 1, id: 'b', alias: 'B'}, {index: 2, id: 'c', alias: 'C'}],
});
await codebuddyDeleteAccount('a');
console.log(JSON.stringify({
  refreshed: REFRESHED, rendered: RENDERED,
  labels: globalThis.BENEFITS.providers[0].quota.items.map(i => i.label),
}));
""")
    data = json.loads(out.strip().splitlines()[-1])
    assert data["refreshed"] == 0, "回退路径也不整页 refreshAll"
    assert data["rendered"] == 1
    assert data["labels"] == [
        "CodeBuddy #1 · B包", "CodeBuddy #2 · C包", "查询失败说明条",
    ], "被删号的块摘掉、后面的 #N 前移一条，无编号说明条原地不动"


def test_delete_drops_quota_block_in_middle_and_renumbers_tail():
    """删中间账号（#2）：只摘它、后面的前移，前面的不动。"""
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
codebuddyConfirmDelete = async () => true;
globalThis.renderCodebuddyPanel = () => {};
globalThis.api = async () => ({
  enabled: true,
  accounts: [{index: 1, id: 'a', alias: 'A'}, {index: 2, id: 'c', alias: 'C'}],
});
await codebuddyDeleteAccount('b');
console.log(JSON.stringify(
  globalThis.BENEFITS.providers[0].quota.items.map(i => i.label)));
""")
    labels = json.loads(out.strip().splitlines()[-1])
    assert labels == ["CodeBuddy #1 · A包", "CodeBuddy #2 · C包"], labels


def test_delete_keeps_other_providers_untouched():
    """A 通道删除：B 通道的额度快照原样不动（别的卡不能跟着闪）。"""
    out = _run_js(r"""
const other = {id: 'trae', quota: {supported: true, items: [{label: 'Trae #1 · 包'}]}};
globalThis.BENEFITS = {providers: [other, {id: 'codebuddy', quota: {supported: true, items: [
  {label: 'CodeBuddy #1 · A包', remaining: 10},
  {label: 'CodeBuddy #2 · B包', remaining: 20},
]}}]};
CODEBUDDY_ACCTS = [
  {index: 1, id: 'a', alias: 'A'},
  {index: 2, id: 'b', alias: 'B'},
];
codebuddyConfirmDelete = async () => true;
globalThis.renderCodebuddyPanel = () => {};
globalThis.api = async () => ({
  enabled: true,
  accounts: [{index: 1, id: 'b', alias: 'B'}],
});
await codebuddyDeleteAccount('a');
console.log(JSON.stringify({
  sameTrae: globalThis.BENEFITS.providers[0] === other,
  traeLabels: globalThis.BENEFITS.providers[0].quota.items.map(i => i.label),
}));
""")
    data = json.loads(out.strip().splitlines()[-1])
    assert data["sameTrae"], "别的通道条目原对象不动"
    assert data["traeLabels"] == ["Trae #1 · 包"]


def test_delete_without_account_snapshot_trims_quota_by_live_indexes():
    """删除前账号快照为空（delIdx 算不出）：按删除后的 accounts index 白名单摘掉多余块。"""
    out = _run_js(r"""
globalThis.BENEFITS = {providers: [{id: 'codebuddy', quota: {supported: true, items: [
  {label: 'CodeBuddy #1 · A包', remaining: 10},
  {label: 'CodeBuddy #2 · B包', remaining: 20},
  {label: 'CodeBuddy #3 · C包', remaining: 30},
]}}]};
CODEBUDDY_ACCTS = null;   // 快照还没回来
codebuddyConfirmDelete = async () => true;
globalThis.renderCodebuddyPanel = () => {};
globalThis.api = async () => ({
  enabled: true,
  accounts: [{index: 1, id: 'a', alias: 'A'}, {index: 2, id: 'c', alias: 'C'}],
});
await codebuddyDeleteAccount('b');   // b 的实际位次不知道；删后没有 index 3 的账号
console.log(JSON.stringify({
  labels: globalThis.BENEFITS.providers[0].quota.items.map(i => i.label),
  accts: CODEBUDDY_ACCTS.map(a => a.id),
}));
""")
    data = json.loads(out.strip().splitlines()[-1])
    assert data["accts"] == ["a", "c"]
    assert data["labels"] == ["CodeBuddy #1 · A包", "CodeBuddy #2 · B包"], \
        "没有账号对应的 #3 块被摘掉；#1/#2 与存活账号对得上"
