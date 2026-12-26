"""「账号管理」弹窗前端契约（``account_manager.js`` + ``index.html`` 入口）。

用 node 跑真 JS（桩掉 DOM 与 api），盯这些行为：

- 弹窗按通道分组渲染 GET /ui/api/accounts 的回包，**失效号也在列表里**
  （token missing / 冷却 / cred_invalid 有对应标签）；不按额度 items 过滤；
- 删除走 POST /ui/api/accounts/delete（{channel, id}），成功后：
  - 就地更新弹窗列表（该通道账号换成回包里的新列表，不重开弹窗）；
  - 把回包的 ``quota`` 并进 ``BENEFITS``，**只**重绘该通道面板，绝不 ``refreshAll()``；
- 不支持删除的通道（``can_delete=false``）渲染禁用按钮 + 原因，不调删除接口；
- index.html：标签文案「账号/额度」、账号管理按钮 onclick 指向 ``openAccountManager``。

JS 由本机 ``node`` 执行；没有 node 时整文件跳过（CI 有 node）。
"""
from __future__ import annotations

import pathlib
import re
import shutil
import subprocess

import pytest

STATIC = pathlib.Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="需要 node 跑前端 JS（CI 有，本机可选）"
)

_STUB = r"""
// ---- DOM / globals 桩（真实现由 index.html 与其它 js 提供）----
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
globalThis.document = {
  getElementById: mkEl,
  querySelector: () => null,
  querySelectorAll: () => [],
  body: {appendChild() {}},
};
globalThis.esc = s => String(s == null ? '' : s)
  .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
globalThis.toast = (m, isErr) => { globalThis.__TOASTS.push([m, !!isErr]); };
globalThis.__TOASTS = [];
globalThis.setModalFoot = html => { globalThis.__FOOT = html; };
globalThis.closeModal = () => {};
globalThis.confirmAccountDelete = async () => true;
globalThis.ACCT_CONFIRM_OPEN = false;
globalThis.DISABLED_ACCOUNTS = [];
globalThis.syncQuotaFold = () => { globalThis.__SYNC = (globalThis.__SYNC || 0) + 1; };
globalThis.refreshAll = () => { globalThis.__REFRESHED = (globalThis.__REFRESHED || 0) + 1; };
globalThis.BENEFITS = {providers: [{id: 'codebuddy', quota: {supported: true, items: []}}]};
globalThis.__CALLS = [];
globalThis.__RESP = null;
globalThis.api = async (path, opts) => {
  globalThis.__CALLS.push({path, method: (opts && opts.method) || 'GET',
                           body: opts && opts.body ? JSON.parse(opts.body) : null});
  if (globalThis.__RESP && globalThis.__RESP[path]) return globalThis.__RESP[path](opts);
  throw new Error('no stub for ' + path);
};
// 各面板重绘函数：只记名，不真画
for (const name of ['renderCodebuddyPanel', 'renderCodebuddyIntlPanel', 'renderTraePanel',
                    'renderTraeIntlPanel', 'renderKimiPanel', 'renderRaccoonPanel',
                    'renderCodexPanel', 'renderCopilotPanel', 'renderQoderPanel',
                    'renderQoderIntlPanel', 'renderAntigravityPanel', 'renderComatePanel',
                    'renderJoyCodePanel', 'renderKiroPanel', 'renderCodeArtsPanel',
                    'renderInkstonePanel', 'renderTraepatPanel', 'renderRunningHubPanel']) {
  globalThis['__RENDERED_' + name] = 0;
  globalThis[name] = () => { globalThis['__RENDERED_' + name]++; };
}
globalThis.loadCodebuddyAccounts = async () => { globalThis.__LOADED = 'codebuddy'; };
globalThis.acctMergeProviderSnapshot = entry => {
  if (!globalThis.BENEFITS || !entry) return;
  const list = globalThis.BENEFITS.providers || [];
  const i = list.findIndex(p => p && p.id === entry.id);
  if (i >= 0) list[i] = entry; else list.push(entry);
};
globalThis.__dummy = 0;
"""


def _run_js(body: str) -> str:
    script = (
        _STUB
        + (STATIC / "account_manager.js").read_text(encoding="utf-8")
        + "\n(async () => {\n" + body
        + "\n})().catch(e => { console.error(e); process.exit(1); });\n"
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr}"
    return proc.stdout


_FEED = r"""
const FEED = {channels: [
  {id: 'codebuddy', name: 'CodeBuddy', can_delete: true, unsupported_reason: null,
   delete: {pid: 'codebuddy', kind: 'id'},
   accounts: [
     {id: 'cb-1', display_name: '主号', token: 'missing', cooling: []},
     {id: 'cb-2', display_name: '备号', token: 'ok',
      cooling: [{kind: 'quota', minutes_left: 30}]},
   ]},
  {id: 'dumate', name: 'DuMate', can_delete: false,
   unsupported_reason: '复用本机 App 登录态，不能删除账号',
   accounts: [{id: 'dm-1', display_name: '本机搭子'}]},
]};
globalThis.__RESP = {'/ui/api/accounts': () => FEED};
"""


def test_modal_lists_all_local_accounts_with_status_badges():
    """打开弹窗：按通道列出全部本地账号——token 缺失和冷却中的号都要在，且带标签。"""
    out = _run_js(_FEED + r"""
await openAccountManager();
const html = document.getElementById('account-manager-list').innerHTML;
if (!html.includes('CodeBuddy')) throw new Error('缺 CodeBuddy 组');
if (!html.includes('主号') || !html.includes('备号')) throw new Error('缺账号行');
if (!html.includes('token 缺失')) throw new Error('缺 token 缺失标签');
if (!html.includes('额度冷却')) throw new Error('缺冷却标签');
if (!html.includes('DuMate')) throw new Error('缺 DuMate 组');
if (!html.includes('复用本机 App 登录态，不能删除账号')) throw new Error('缺不可删说明');
if (!html.includes('disabled')) throw new Error('不可删通道的按钮应禁用');
console.log('ok');
""")
    assert out.strip() == "ok"


def test_delete_calls_aggregate_endpoint_and_redraws_only_that_panel():
    """删除：POST /ui/api/accounts/delete；弹窗列表就地更新；只重绘该通道面板，不 refreshAll。"""
    out = _run_js(_FEED + r"""
await openAccountManager();
document.getElementById('modal-body').innerHTML = '';
globalThis.__CALLS.length = 0;
globalThis.__RESP = {
  '/ui/api/accounts': () => ({channels: [
    {id: 'codebuddy', name: 'CodeBuddy', can_delete: true,
     accounts: [{id: 'cb-1', display_name: '主号', token: 'ok'}], delete: {pid: 'codebuddy'}},
    {id: 'dumate', name: 'DuMate', can_delete: false,
     unsupported_reason: '复用本机 App 登录态，不能删除账号', accounts: []},
  ]}),
  '/ui/api/accounts/delete': (opts) => {
    const body = JSON.parse(opts.body);
    if (body.channel !== 'codebuddy' || body.id !== 'cb-1') throw new Error('bad delete body');
    return {channel: 'codebuddy',
            accounts: [{id: 'cb-2', display_name: '备号', token: 'ok'}],
            quota: {id: 'codebuddy', quota: {supported: true, items: []}}};
  },
};
await accountManagerDelete('codebuddy', 'cb-1');
const delCall = globalThis.__CALLS.find(c => c.path === '/ui/api/accounts/delete');
if (!delCall || delCall.method !== 'POST') throw new Error('没打删除接口');
if (delCall.body.channel !== 'codebuddy' || delCall.body.id !== 'cb-1')
  throw new Error('删除请求体不对: ' + JSON.stringify(delCall.body));
if (!globalThis.__RENDERED_renderCodebuddyPanel)
  throw new Error('该重绘 codebuddy 面板');
if (globalThis.__REFRESHED) throw new Error('不该整页 refreshAll');
const merged = globalThis.BENEFITS.providers.find(p => p.id === 'codebuddy');
if (!merged || !merged.quota) throw new Error('quota 没并进 BENEFITS');
const ch = ACCT_MGR.channels.find(c => c.id === 'codebuddy');
if (ch.accounts.length !== 1 || ch.accounts[0].id !== 'cb-2')
  throw new Error('弹窗列表没就地更新: ' + JSON.stringify(ch.accounts));
const html = document.getElementById('account-manager-list').innerHTML;
if (html.includes('主号')) throw new Error('被删账号仍留在列表');
if (!html.includes('备号')) throw new Error('剩余账号不在列表');
console.log('ok');
""")
    assert out.strip() == "ok"


def test_unsupported_channel_never_calls_delete():
    """不支持删除的通道：没有删除按钮，删函数也不会调接口（直接 return）。"""
    out = _run_js(_FEED + r"""
await openAccountManager();
globalThis.__CALLS.length = 0;
await accountManagerDelete('dumate', 'dm-1');
if (globalThis.__CALLS.some(c => c.path === '/ui/api/accounts/delete'))
  throw new Error('不应调用删除接口');
console.log('ok');
""")
    assert out.strip() == "ok"


def test_refresh_button_reloads_list_only():
    """弹窗「↻ 刷新」只重拉 /ui/api/accounts，不刷新整页。"""
    out = _run_js(_FEED + r"""
await openAccountManager();
globalThis.__CALLS.length = 0;
await accountManagerRefresh();
if (!globalThis.__CALLS.some(c => c.path === '/ui/api/accounts'))
  throw new Error('刷新没打接口');
if (globalThis.__REFRESHED) throw new Error('刷新不该整页 refreshAll');
console.log('ok');
""")
    assert out.strip() == "ok"


# ---- index.html 入口与文案 --------------------------------------------------

def _html() -> str:
    return (STATIC / "index.html").read_text(encoding="utf-8")


def test_index_tab_label_is_account_and_quota():
    """顶部导航的 data-tab=benefits 按钮文字必须是「账号/额度」。"""
    html = _html()
    m = re.search(r'<button[^>]*data-tab="benefits"[^>]*>(.*?)</button>', html, re.S)
    assert m, "找不到 data-tab=benefits 的导航按钮"
    text = re.sub(r"<[^>]+>", "", m.group(1))
    assert "账号/额度" in text, f"标签文案应为「账号/额度」，实际: {text!r}"


def test_index_has_account_manager_entry_and_script():
    html = _html()
    assert "openAccountManager" in html, "页面缺「账号管理」按钮入口"
    assert 'src="/ui/account_manager.js"' in html, "index.html 必须引入 account_manager.js"


# ---- 状态标签：额度失败 / 凭据失效 不能显示成「正常」-----------------------

def test_quota_error_and_cred_invalid_badges_not_normal():
    """回归：额度失败 / 刷新失效的账号必须有红/黄标签，不能是绿色「正常」；
    只有两者都没有才显示「正常」。"""
    out = _run_js(r"""
const ch = {id: 'codebuddy', name: 'CodeBuddy'};
const failed = _acctMgrBadges({id: 'a', token: 'ok', quota_error: '凭据失效，需重登或删除'}, ch);
if (failed.some(b => b.text === '正常')) throw new Error('额度失败号不该显示正常: ' + JSON.stringify(failed));
if (!failed.some(b => b.cls === 'warn' && b.text === '额度查询失败')) throw new Error('缺额度失败标签: ' + JSON.stringify(failed));

const revoked = _acctMgrBadges({id: 'b', token: 'ok', cred_invalid: true, quota_error: 'x'}, ch);
if (revoked.some(b => b.text === '正常')) throw new Error('凭据失效号不该显示正常');
if (!revoked.some(b => b.cls === 'bad' && b.text === '登录失效·需重登')) throw new Error('缺凭据失效红标: ' + JSON.stringify(revoked));
if (revoked.some(b => b.text === '额度查询失败')) throw new Error('有 cred_invalid 时不该再叠额度失败标: ' + JSON.stringify(revoked));

const ok = _acctMgrBadges({id: 'c', token: 'ok'}, ch);
if (ok.length !== 1 || ok[0].text !== '正常' || ok[0].cls !== 'ok') throw new Error('正常号应只有正常标: ' + JSON.stringify(ok));
console.log('ok');
""")
    assert out.strip() == "ok"


def test_cred_cooling_kind_not_duplicated_as_account_cooldown():
    """``cred`` 冷却类别已由 ``cred_invalid`` 成红标，不该再叠一条黄「账号冷却」。"""
    out = _run_js(r"""
const ch = {id: 'codebuddy', name: 'CodeBuddy'};
const b = _acctMgrBadges({id: 'a', token: 'ok', cred_invalid: true,
  cooling: [{kind: 'cred', minutes_left: 360}]}, ch);
if (b.some(x => /账号冷却/.test(x.text))) throw new Error('cred 冷却不该再画账号冷却: ' + JSON.stringify(b));
if (!b.some(x => x.text === '登录失效·需重登')) throw new Error('缺登录失效标');
console.log('ok');
""")
    assert out.strip() == "ok"


def test_modal_renders_quota_failed_account_red_not_green():
    """接口回带 quota_error 的号：弹窗 HTML 里要有「额度查询失败」而不是「正常」。"""
    out = _run_js(r"""
globalThis.__RESP = {'/ui/api/accounts': () => ({channels: [
  {id: 'codebuddy', name: 'CodeBuddy', can_delete: true, unsupported_reason: null,
   accounts: [
     {id: 'cb-1', display_name: '主号', token: 'ok', cooling: []},
     {id: 'cb-5', display_name: '号5', token: 'ok', cooling: [],
      quota_error: '凭据失效，需重登或删除', cred_invalid: true},
   ]}]})};
await openAccountManager();
const html = document.getElementById('account-manager-list').innerHTML;
if (!html.includes('登录失效·需重登')) throw new Error('缺登录失效红标');
if (!html.includes('额度面板最近一次查询结果')) throw new Error('缺状态来源说明');
console.log('ok');
""")
    assert out.strip() == "ok"
