"""CodeBuddy 额度面板：失败账号卡（不重复）+ 账号管理删除后同步（2026-12 实报）。

## 背景（owner 反馈 + 截图）

「账号/额度」页 CodeBuddy 卡片里同一个失效账号（#4 凭据失效）出现了**两行**：

    CodeBuddy 额度查询失败 / 剩 1/11 个账号取不到额度（#4） · 已用未知
    CodeBuddy #4 · 额度查询失败 / 剩 凭据失效，需重登或删除 · 已用未知

原因：后端 ``quota()`` 在多账号失败时同时插了一条"汇总失败条"（「N/M 个账号
取不到额度（#N）」）和一条逐账号失败条；前端 ``renderCodebuddyPanel`` 又把
两条都当 ``notices`` 横贯全宽渲染了一遍——同一个号既不是一个带名字/删除按钮
的账号卡，又出现两次。

## 现在

- 后端多账号只出**逐账号条**（label 带 ``CodeBuddy #N · `` 前缀 + query_failed），
  单账号才用汇总条兜底（见 test_codebuddy_exhausted_demote.py）；
- 前端把逐账号失败条画成**账号卡**（标题=账号名、带 ✕ 删除/✎ 改名/▲▼），
  排在正常账号卡后面（trae 同款）；汇总条/孤条不是 #N 前缀的才继续当 notice；
- 账号管理弹窗删号成功后：弹窗列表就地更新、``quota`` 并回 BENEFITS、**只**
  重绘该通道面板（不整页 refreshAll）；响应没带 quota 时走单通道补拉
  （``/ui/api/benefits/provider/{pid}``，同样只动这一个通道）——被删账号的卡
  立刻消失，不必等下一轮 60s 轮询。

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
let PANEL = {innerHTML: ''};
let INTL_PANEL = {innerHTML: ''};
const ELS = {'codebuddy-panel': PANEL, 'codebuddyintl-panel': INTL_PANEL};
globalThis.esc = s => String(s == null ? '' : s)
  .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
globalThis.quotaItemHtml = it => '<div class="qitem">' + esc(it.label || '') + '</div>';
globalThis.quotaItemsHtml = (items, key) => '<div class="qbody" data-qfold="' + esc(key) + '">' +
  (items || []).filter(it => !it.head_only).map(quotaItemHtml).join('') + '</div>';
globalThis.quotaHeadSum = () => '';
globalThis.quotaAccountTotal = () => '';
globalThis.quotaProviderFold = () => ({badge: '', toggle: '', bodyStart: '', bodyEnd: ''});
globalThis.providerLoadBalanceToggle = () => '';
globalThis.providerRefreshButton = () => '';
globalThis.renderQuotaLoadingCard = () => {};
globalThis.syncQuotaFold = () => {};
globalThis.toast = () => {};
globalThis.confirmAccountDelete = async () => true;
globalThis.ACCT_CONFIRM_OPEN = false;
globalThis.DISABLED_ACCOUNTS = [];
globalThis.acctRenameButton = () => '';
globalThis.acctDisableButton = () => '';
globalThis.acctToolbar = (pid, o) => `<span class="acct-toolbar">${(o && o.buttons) || ''}</span>`;
globalThis.acctSubHtml = () => '';
globalThis.acctPinButton = () => '';
globalThis.acctDisplayName = id => {
  const a = (CODEBUDDY_ACCTS || []).concat(CODEBUDDY_INTL_ACCTS || []).find(x => x.id === id);
  return (a && (a.alias || a.nickname || a.id)) || id;
};
globalThis.acctMergeProviderSnapshot = entry => {
  if (!entry || !BENEFITS) return;
  const list = BENEFITS.providers || [];
  const i = list.findIndex(p => p && p.id === entry.id);
  if (i >= 0) list[i] = entry; else list.push(entry);
};
globalThis.document = {
  getElementById: id => ELS[id] || null,
  querySelector: () => null,
  querySelectorAll: () => [],
};
globalThis.__API_CALLS = [];
globalThis.__API_RESP = async () => ({enabled: true, accounts: []});
globalThis.api = async (path, opts) => {
  globalThis.__API_CALLS.push({path, method: (opts && opts.method) || 'GET'});
  return globalThis.__API_RESP(path, opts);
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
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr}"
    return proc.stdout


def test_failed_account_renders_one_card_not_two_notice_rows():
    """同一失效账号（#4）只出现一次：一张失败账号卡（带 ✕ 删除），
    不再有一条「N/M 个账号取不到额度（#4）」汇总 notice 和它并列重复。"""
    out = _run_js(r"""
globalThis.BENEFITS = {providers: [{id: 'codebuddy', quota: {supported: true, items: [
  {label: 'CodeBuddy 额度查询失败', remaining: '1/11 个账号取不到额度（#4）',
   percent: null, used: null, query_failed: true},
  {label: 'CodeBuddy #1 · 资源包', remaining: 200, total: 200, percent: 0},
  {label: 'CodeBuddy #4 · 额度查询失败', remaining: '凭据失效，需重登或删除',
   percent: null, used: null, query_failed: true, cred_invalid: true},
]}}]};
CODEBUDDY_ACCTS = [
  {index: 1, id: 'a', alias: '一号', cooling: []},
  {index: 4, id: 'd', alias: '4号', cooling: []},
];
renderCodebuddyPanel();
console.log(JSON.stringify({html: PANEL.innerHTML}));
""")
    html = json.loads(out.strip().splitlines()[-1])["html"]
    # 失败账号画成账号卡：带 data-codebuddy-failed="4"、账号名、删除按钮
    assert 'data-codebuddy-failed="4"' in html
    assert "4号" in html
    assert "codebuddyDeleteAccount('d')" in html
    assert "凭据失效，需重登或删除" in html
    # 汇总条（1/11 个账号取不到额度）不再出现——它会和账号卡重复同一个失效号
    assert "1/11 个账号取不到额度" not in html, "汇总失败条不该和失败账号卡重复"
    # 正常账号卡仍在
    assert "一号" in html


def test_failed_account_card_shows_name_and_delete_button():
    """逐账号失败条（后端多账号只出这一种）→ 账号卡，带 ✕ 删除（能直接删）。"""
    out = _run_js(r"""
globalThis.BENEFITS = {providers: [{id: 'codebuddy', quota: {supported: true, items: [
  {label: 'CodeBuddy #1 · 资源包', remaining: 200, total: 200, percent: 0},
  {label: 'CodeBuddy #5 · 额度查询失败', remaining: '凭据失效，需重登或删除',
   percent: null, used: null, query_failed: true, cred_invalid: true},
]}}]};
CODEBUDDY_ACCTS = [
  {index: 1, id: 'a', alias: '一号', cooling: []},
  {index: 5, id: 'e', alias: '五号', cooling: []},
];
renderCodebuddyPanel();
console.log(JSON.stringify({html: PANEL.innerHTML}));
""")
    html = json.loads(out.strip().splitlines()[-1])["html"]
    assert 'data-codebuddy-failed="5"' in html
    assert "五号" in html
    assert "codebuddyDeleteAccount('e')" in html
    assert "凭据失效，需重登或删除" in html


def test_non_cred_failure_card_says_cannot_fetch():
    """瞬态失败（不是凭据失效）的账号卡：原因写「取不到额度」，不写「凭据失效」。"""
    out = _run_js(r"""
globalThis.BENEFITS = {providers: [{id: 'codebuddy', quota: {supported: true, items: [
  {label: 'CodeBuddy #2 · 额度查询失败', remaining: '取不到额度',
   percent: null, used: null, query_failed: true, cred_invalid: false},
]}}]};
CODEBUDDY_ACCTS = [{index: 2, id: 'b', alias: '二号', cooling: []}];
renderCodebuddyPanel();
console.log(JSON.stringify({html: PANEL.innerHTML}));
""")
    html = json.loads(out.strip().splitlines()[-1])["html"]
    assert "取不到额度" in html
    assert "凭据失效" not in html


def test_all_failed_multi_renders_each_account_card_once():
    """11 个号全失败（每个号一条逐账号条）：每个号各一张卡，无汇总条重复。"""
    out = _run_js(r"""
const items = [];
const accts = [];
for (let i = 1; i <= 4; i++) {
  items.push({label: `CodeBuddy #${i} · 额度查询失败`, remaining: '取不到额度',
              percent: null, used: null, query_failed: true, cred_invalid: false});
  accts.push({index: i, id: 'id' + i, alias: `${i}号`, cooling: []});
}
globalThis.BENEFITS = {providers: [{id: 'codebuddy', quota: {supported: true, items}}]};
CODEBUDDY_ACCTS = accts;
renderCodebuddyPanel();
console.log(JSON.stringify({html: PANEL.innerHTML}));
""")
    html = json.loads(out.strip().splitlines()[-1])["html"]
    for i in range(1, 5):
        assert f'data-codebuddy-failed="{i}"' in html
    assert "个账号取不到额度" not in html
    assert "凭据失效" not in html


def test_summary_only_failure_still_renders_as_notice():
    """单账号/汇总条兜底（没有 #N 逐账号条）：仍按 notice 渲染，不丢信息。"""
    out = _run_js(r"""
globalThis.BENEFITS = {providers: [{id: 'codebuddy', quota: {supported: true, items: [
  {label: 'CodeBuddy 额度查询失败', remaining: '1/1 个账号取不到额度（#1）',
   percent: null, used: null, query_failed: true},
]}}]};
CODEBUDDY_ACCTS = [{index: 1, id: 'a', alias: '一号', cooling: []}];
renderCodebuddyPanel();
console.log(JSON.stringify({html: PANEL.innerHTML}));
""")
    html = json.loads(out.strip().splitlines()[-1])["html"]
    assert "额度查询失败" in html


# ---- 账号管理弹窗删除 → 该通道卡片同步（不整页刷新） ---------------------

def _run_account_manager(body: str) -> str:
    """跑 account_manager.js（+ 真 benefits_codebuddy.js 的渲染函数？用桩替掉同
    包其它面板），验删除成功后就地更新 + 单通道补拉。"""
    am = (STATIC / "account_manager.js").read_text(encoding="utf-8")
    script = r"""
const ELS = {};
function mkClassList() {
  const s = new Set();
  return {add: c => s.add(c), remove: c => s.delete(c),
          contains: c => s.has(c), toggle: (c, on) => on ? s.add(c) : s.delete(c)};
}
function mkEl(id) {
  if (!ELS[id]) ELS[id] = {id, innerHTML: '', textContent: '', classList: mkClassList()};
  return ELS[id];
}
globalThis.document = {getElementById: mkEl, querySelector: () => null, querySelectorAll: () => [],
                       body: {appendChild() {}}};
globalThis.esc = s => String(s == null ? '' : s);
globalThis.toast = () => {};
globalThis.setModalFoot = () => {};
globalThis.closeModal = () => {};
globalThis.confirmAccountDelete = async () => true;
globalThis.ACCT_CONFIRM_OPEN = false;
globalThis.DISABLED_ACCOUNTS = [];
globalThis.syncQuotaFold = () => {};
globalThis.refreshAll = () => { globalThis.__REFRESHED = (globalThis.__REFRESHED || 0) + 1; };
globalThis.BENEFITS = {providers: [{id: 'codebuddy', quota: {supported: true, items: []}}]};
globalThis.acctMergeProviderSnapshot = entry => {
  if (!entry || !BENEFITS) return;
  const list = BENEFITS.providers || [];
  const i = list.findIndex(p => p && p.id === entry.id);
  if (i >= 0) list[i] = entry; else list.push(entry);
};
globalThis.__CALLS = [];
globalThis.__RESP = null;
globalThis.api = async (path, opts) => {
  globalThis.__CALLS.push({path, method: (opts && opts.method) || 'GET'});
  if (globalThis.__RESP && globalThis.__RESP[path]) return globalThis.__RESP[path](opts);
  throw new Error('no stub for ' + path);
};
for (const name of ['renderCodebuddyPanel', 'renderCodebuddyIntlPanel', 'renderTraePanel',
                    'renderTraeIntlPanel', 'renderKimiPanel', 'renderRaccoonPanel',
                    'renderCodexPanel', 'renderCopilotPanel', 'renderQoderPanel',
                    'renderQoderIntlPanel', 'renderAntigravityPanel', 'renderComatePanel',
                    'renderJoyCodePanel', 'renderKiroPanel', 'renderCodeArtsPanel',
                    'renderInkstonePanel', 'renderTraepatPanel', 'renderRunningHubPanel']) {
  globalThis['__RENDERED_' + name] = 0;
  globalThis[name] = () => { globalThis['__RENDERED_' + name]++; };
}
globalThis.loadCodebuddyAccounts = async () => {};
globalThis.loadCodebuddyIntlAccounts = async () => {};
globalThis.loadTraeAccounts = async () => {};
globalThis.loadKimiAccounts = async () => {};
globalThis.loadRaccoonAccounts = async () => {};
globalThis.loadCodexAccounts = async () => {};
globalThis.loadCopilotAccounts = async () => {};
globalThis.loadQoderAccounts = async () => {};
globalThis.loadQoderIntlAccounts = async () => {};
globalThis.loadAntigravityAccounts = async () => {};
globalThis.loadKiroAccounts = async () => {};
globalThis.loadInkstoneAccounts = async () => {};
globalThis.loadTraepatAccounts = async () => {};
""" + am + "\n(async () => {\n" + body + "\n})().catch(e => { console.error(e); process.exit(1); });\n"
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr}"
    return proc.stdout


_FEED = r"""
globalThis.__RESP = {'/ui/api/accounts': () => ({channels: [
  {id: 'codebuddy', name: 'CodeBuddy', can_delete: true, unsupported_reason: null,
   accounts: [{id: 'cb-1', display_name: '主号', token: 'ok'},
              {id: 'cb-2', display_name: '备号', token: 'ok'}]},
]})};
"""


def test_delete_without_quota_in_response_falls_back_to_single_channel_fetch():
    """删除响应没带 quota：先本地摘掉被删账号立刻重绘（不等上游），再**后台**
    拉该通道单通道快照并回 BENEFITS 后补一次重绘；不整页 refreshAll。"""
    out = _run_account_manager(_FEED + r"""
globalThis.BENEFITS = {providers: [{id: 'codebuddy', quota: {supported: true, items: [
  {label: 'CodeBuddy #1 · 主号包', remaining: 10},
  {label: 'CodeBuddy #2 · 备号包', remaining: 20},
]}}]};
globalThis.__RESP = {'/ui/api/accounts': () => ({channels: [
  {id: 'codebuddy', name: 'CodeBuddy', can_delete: true, unsupported_reason: null,
   accounts: [{id: 'cb-1', display_name: '主号', token: 'ok', index: 1},
              {id: 'cb-2', display_name: '备号', token: 'ok', index: 2}]},
]})};
await openAccountManager();
globalThis.__CALLS.length = 0;
globalThis.__RESP['/ui/api/accounts/delete'] = () => ({
  channel: 'codebuddy',
  accounts: [{id: 'cb-2', display_name: '备号', token: 'ok', index: 1}],
  quota: null,
});
let resolveProvider;
globalThis.__RESP['/ui/api/benefits/provider/codebuddy'] = () => new Promise(r => { resolveProvider = r; });
await accountManagerDelete('codebuddy', 'cb-1');
// 删号刚返回：本地已摘掉被删账号并重绘，不等单通道补拉
const afterDelete = {
  rendered: globalThis.__RENDERED_renderCodebuddyPanel,
  labels: globalThis.BENEFITS.providers.find(p => p.id === 'codebuddy').quota.items.map(i => i.label),
};
// 单通道补拉是后台 Promise：让它 resolve 并等一拍
resolveProvider({id: 'codebuddy', quota: {supported: true, items: [
  {label: 'CodeBuddy #1 · 备号包', remaining: 20}]}});
await new Promise(r => setTimeout(r, 10));
const afterFetch = {
  rendered: globalThis.__RENDERED_renderCodebuddyPanel,
  labels: globalThis.BENEFITS.providers.find(p => p.id === 'codebuddy').quota.items.map(i => i.label),
};
console.log(JSON.stringify({
  calls: globalThis.__CALLS.map(c => c.path),
  refreshed: globalThis.__REFRESHED || 0,
  afterDelete, afterFetch,
}));
""")
    data = json.loads(out.strip().splitlines()[-1])
    assert "/ui/api/benefits/provider/codebuddy" in data["calls"], "没带 quota 要补拉该通道快照"
    assert "/ui/api/benefits" not in data["calls"], "不许整包拉 /ui/api/benefits"
    assert data["refreshed"] == 0, "不许 refreshAll"
    assert data["afterDelete"]["rendered"] >= 1, "删号返回后先重绘一次（不等上游）"
    assert "CodeBuddy #1 · 主号包" not in data["afterDelete"]["labels"], \
        "删号返回后立刻摘掉被删账号的额度块（不等单通道补拉）"
    assert data["afterFetch"]["labels"] == ["CodeBuddy #1 · 备号包"], \
        "后台补拉的新快照要并回 BENEFITS 再补一次重绘"


def test_delete_with_quota_in_response_does_not_fetch_extra():
    """响应带了 quota（后端已作废缓存并重查）：不再多发一次单通道请求。"""
    out = _run_account_manager(_FEED + r"""
await openAccountManager();
globalThis.__CALLS.length = 0;
globalThis.__RESP['/ui/api/accounts/delete'] = () => ({
  channel: 'codebuddy',
  accounts: [{id: 'cb-2', display_name: '备号', token: 'ok'}],
  quota: {id: 'codebuddy', quota: {supported: true, items: [
    {label: 'CodeBuddy #1 · B包', remaining: 20}]}},
});
await accountManagerDelete('codebuddy', 'cb-1');
console.log(JSON.stringify({calls: globalThis.__CALLS.map(c => c.path)}));
""")
    data = json.loads(out.strip().splitlines()[-1])
    assert data["calls"] == ["/ui/api/accounts/delete"], \
        "响应带 quota 时只该有 delete 这一发，不该再补拉"


# ---- 海外版（codebuddyintl）面板：同款去重 + 失败账号卡 ---------------------

def test_intl_failed_card_not_duplicated_with_summary():
    """海外版卡同样：逐账号失败条 → 账号卡，且不再叠「N/M 个账号取不到额度」汇总条。"""
    out = _run_js(r"""
globalThis.BENEFITS = {providers: [{id: 'codebuddyintl', quota: {supported: true, items: [
  {label: 'CodeBuddy 海外版 额度查询失败', remaining: '1/3 个账号取不到额度（#2）',
   percent: null, used: null, query_failed: true},
  {label: 'CodeBuddy 海外版 #1 · 资源包', remaining: 200, total: 200, percent: 0},
  {label: 'CodeBuddy 海外版 #2 · 额度查询失败', remaining: '凭据失效，需重登或删除',
   percent: null, used: null, query_failed: true, cred_invalid: true},
]}}]};
CODEBUDDY_INTL_ACCTS = [
  {index: 1, id: 'g1', alias: '海外1号', cooling: []},
  {index: 2, id: 'g2', alias: '海外2号', cooling: []},
];
renderCodebuddyIntlPanel();
console.log(JSON.stringify({html: INTL_PANEL.innerHTML}));
""")
    html = json.loads(out.strip().splitlines()[-1])["html"]
    assert 'data-codebuddyintl-failed="2"' in html
    assert "海外2号" in html
    assert "凭据失效，需重登或删除" in html
    assert "个账号取不到额度" not in html
