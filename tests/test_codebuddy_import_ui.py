"""CodeBuddy 面板导入图标前端测试（node 桩真跑 benefits_codebuddy.js）。

盯三件事（用户 2026-12-09 的要求：界面上有按钮、选文件而不是粘贴、批量）：

- **按钮常在**：卡头 ``pat-head-actions`` 里必须有 ``codebuddyOpenImport()``
  入口——没账号时也要能导（这正是加这个功能的起因）。
- **选文件**：弹窗里是 ``<input type="file" multiple>``，不是 textarea；
  提交时把**每个**文件 ``f.text()`` 读出来一起发（多选 = 批量）。
- **结果回显**：新增 / 跳过 / 失败三类都要写进弹窗，且失败原因要给用户看；
  有新增时重拉 benefits 让额度卡跟上。

JS 由本机 ``node`` 执行；没有 node 时整文件跳过（不是失败）——CI 有 node。
"""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess

import pytest

_STATIC = pathlib.Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"
PANEL_JS = _STATIC / "benefits_codebuddy.js"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="需要 node 跑面板 JS（CI 有，本机可选）"
)

_STUB = """
let PANEL = {innerHTML: ''};        // #codebuddy-panel
globalThis.esc = s => String(s)
  .replace(/&/g, '&amp;').replace(/</g, '&lt;')
  .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
globalThis.quotaItemHtml = it => '<div class="qitem">' + esc(it.label) + '</div>';
globalThis.quotaItemsHtml = (items, key) =>
  '<div class="qbody" data-qfold="' + esc(key) + '">' +
  items.map(globalThis.quotaItemHtml).join('') + '</div>';
globalThis.quotaHeadSum = () => '';
globalThis.quotaAccountTotal = () => '<span class="acct-total">TOTAL</span>';
globalThis.quotaProviderFold = () => ({badge: '', toggle: '', bodyStart: '', bodyEnd: ''});
globalThis.providerLoadBalanceToggle = () => '';
globalThis.providerRefreshButton = () => '<button class="ghost">↻</button>';
globalThis.acctToolbar = (pid, o) => '<div class="acct-toolbar">' + (o.buttons || '') + '</div>';
globalThis.acctRenameButton = () => '';
globalThis.acctDisableButton = () => '';
globalThis.acctPinButton = () => '';
globalThis.acctDisplayName = a => a.alias || a.nickname || a.id;
globalThis.BENEFITS = {};
globalThis.syncQuotaFold = () => {};
globalThis.acctFetch = async (pid, fn) => fn();
globalThis.refreshAll = () => {};
// 弹窗骨架
const MODAL = {};
globalThis.__FOOT = '';
globalThis.__CLOSED = 0;
globalThis.__TOASTS = [];
globalThis.__LOADED = [];
globalThis.setModalFoot = html => { globalThis.__FOOT = html; };
globalThis.closeModal = () => { globalThis.__CLOSED++; };
globalThis.toast = (msg, isErr) => { globalThis.__TOASTS.push([msg, !!isErr]); };
globalThis.loadData = async (keys, manual) => { globalThis.__LOADED.push([keys, !!manual]); };
// 文件选择框：files 由测试注入
const FILE_INPUT = {files: []};
globalThis.FILE_INPUT = FILE_INPUT;
globalThis.document = {
  querySelector: sel => (sel === '#modal-foot button.primary'
    ? {disabled: false, textContent: '导入'} : null),
  querySelectorAll: () => [],
  getElementById: id => {
    if (id === 'codebuddy-panel') return PANEL;
    if (id === 'codebuddy-import-files') return FILE_INPUT;
    if (id === 'codebuddy-import-result') return MODAL.__result ||
      (MODAL.__result = {innerHTML: ''});
    if (id === 'modal-title' || id === 'modal-body' || id === 'overlay') {
      if (!MODAL[id]) MODAL[id] = {textContent: '', innerHTML: '', className: '',
        classList: {_s: new Set(),
                    add(c) { this._s.add(c); },
                    remove(c) { this._s.delete(c); },
                    contains(c) { return this._s.has(c); }}};
      return MODAL[id];
    }
    return null;
  },
};
"""


def _run_js(body: str) -> str:
    # 公共件（acctMergeProviderSnapshot 等）在真实页面上先于面板加载，这里同样
    # 拼进来——导入成功后就地合并 quota 走的是它。
    helpers = (_STATIC / "benefits_accounts.js").read_text(encoding="utf-8")
    script = (
        _STUB
        + helpers
        + PANEL_JS.read_text(encoding="utf-8")
        + "\n(async () => {\n" + body
        + "\n})().catch(e => { console.error(e); process.exit(1); });\n"
    )
    proc = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr}"
    return proc.stdout


def _provider(items):
    return {"id": "codebuddy", "name": "CodeBuddy",
            "quota": {"supported": True, "items": items}}


def _item(n, label, pct):
    return {"label": f"CodeBuddy #{n} · {label}", "used": pct, "total": 100,
            "remaining": 100 - pct, "percent": pct, "unit": "percent"}


def test_import_button_always_present():
    """没账号时导入图标仍须可达；图标隐藏给读屏器，按钮自身有名称和说明。"""
    out = _run_js(r"""
globalThis.BENEFITS = {providers: [%s]};
globalThis.api = async () => ({enabled: false, accounts: []});
renderCodebuddyPanel();
const actions = PANEL.innerHTML.split('class="pat-head-actions">')[1].split('</span>')[0];
const button = actions.match(/<button[^>]*onclick="codebuddyOpenImport\(\)">[\s\S]*?<\/button>/);
console.log(JSON.stringify(button && button[0]));
""" % json.dumps(_provider([])))
    button = json.loads(out.strip().splitlines()[-1])
    assert button, "卡头要有导入入口"
    assert 'aria-label="导入 CodeBuddy 账号"' in button
    assert 'title="导入 CodeBuddy 账号（选 JSON 文件，可多选；已存在的账号跳过不覆盖）"' in button
    assert '<svg aria-hidden="true"' in button
    assert not re.sub(r"<[^>]*>", "", button).strip()


def test_open_import_shows_file_picker_not_textarea():
    """导入是**选文件**（用户 2026-12-09 明确），不是粘贴。"""
    out = _run_js("""
codebuddyOpenImport();
console.log(JSON.stringify({
  title: document.getElementById('modal-title').textContent,
  body: document.getElementById('modal-body').innerHTML,
  foot: globalThis.__FOOT,
  shown: document.getElementById('overlay').classList.contains('show'),
}));
""")
    data = json.loads(out.strip().splitlines()[-1])
    assert "导入" in data["title"]
    body = data["body"]
    assert 'type="file"' in body, "必须是文件选择框"
    assert "multiple" in body, "支持一次多选（批量）"
    assert ".json" in body, "限定 JSON"
    assert "<textarea" not in body, "不要粘贴框——用户要的是选文件"
    assert "已存在的账号" in body, "弹窗里说清「重复就跳过」"
    assert "codebuddyImportSubmit()" in data["foot"]
    assert data["shown"]


def test_submit_reads_every_selected_file():
    """多选 = 批量：每个文件都读成文本一起发；新增后就地用响应带回的 quota 重绘。"""
    out = _run_js("""
const CALLS = [];
let RENDERED = 0, SYNCED = 0;
// 裸赋值（不是 globalThis.*）：面板里调的是脚本作用域里的那个函数声明
renderCodebuddyPanel = () => RENDERED++;
globalThis.syncQuotaFold = () => SYNCED++;
globalThis.BENEFITS = {providers: [{id: 'codebuddy', quota: {supported: true, items: []}}]};
globalThis.api = async (path, opts) => {
  CALLS.push({path, body: JSON.parse(opts.body)});
  return {imported: [{account_id: 'a1', nickname: '一号', region: 'cn'},
                     {account_id: 'a2', nickname: '二号', region: 'cn'}],
          skipped: [], failed: [],
          accounts: {enabled: true, accounts: [{index: 1, id: 'a1', alias: '一号'}]},
          quota: {id: 'codebuddy', quota: {supported: true, items: [
            {label: 'CodeBuddy #1 · 订阅套餐'}]}}};
};
codebuddyOpenImport();
globalThis.FILE_INPUT.files = [
  {name: '85244887261.json', text: async () => '{"account":{},"auth":{"accessToken":"t1"}}'},
  {name: 'another.json', text: async () => '{"account":{},"auth":{"accessToken":"t2"}}'},
];
await codebuddyImportSubmit();
console.log(JSON.stringify({calls: CALLS, loaded: globalThis.__LOADED,
                            rendered: RENDERED, synced: SYNCED,
                            accts: CODEBUDDY_ACCTS.map(a => a.id),
                            labels: globalThis.BENEFITS.providers[0].quota.items.map(i => i.label),
                            toasts: globalThis.__TOASTS,
                            result: document.getElementById('codebuddy-import-result').innerHTML}));
""")
    data = json.loads(out.strip().splitlines()[-1])
    assert len(data["calls"]) == 1
    assert data["calls"][0]["path"] == "/ui/api/codebuddy/accounts/import"
    items = data["calls"][0]["body"]["items"]
    assert [i["name"] for i in items] == ["85244887261.json", "another.json"]
    assert items[0]["content"] == '{"account":{},"auth":{"accessToken":"t1"}}'
    assert items[1]["content"] == '{"account":{},"auth":{"accessToken":"t2"}}'
    assert data["loaded"] == [], "有新增也不再整页 loadData(['benefits'])（别的通道不该跟着重刷）"
    assert data["rendered"] == 1 and data["synced"] == 1, "只重绘 codebuddy 面板"
    assert data["accts"] == ["a1"], "账号快照用响应带回的那份"
    assert data["labels"] == ["CodeBuddy #1 · 订阅套餐"], "额度条目用响应带回的 quota"
    assert "新增" in data["toasts"][0][0]


def test_submit_without_files_warns_and_sends_nothing():
    out = _run_js("""
const CALLS = [];
globalThis.api = async (path) => { CALLS.push(path); return {}; };
codebuddyOpenImport();
globalThis.FILE_INPUT.files = [];
await codebuddyImportSubmit();
console.log(JSON.stringify({calls: CALLS, toasts: globalThis.__TOASTS}));
""")
    data = json.loads(out.strip().splitlines()[-1])
    assert data["calls"] == [], "没选文件不该打接口"
    assert data["toasts"][0][1] is True, "提示是错误态"
    assert "选择" in data["toasts"][0][0]


def test_submit_renders_skipped_and_failed_details():
    """跳过与失败都要写进弹窗（失败原因给用户看），全跳过时不算错误。"""
    out = _run_js("""
globalThis.api = async () => ({
  imported: [],
  skipped: [{account_id: 'a1', nickname: '一号', region: 'cn'}],
  failed: [{label: 'bad', reason: '第 1 份 JSON 解析失败'}],
  accounts: {enabled: true, accounts: []},
});
codebuddyOpenImport();
globalThis.FILE_INPUT.files = [{name: 'bad.json', text: async () => '{oops'}];
await codebuddyImportSubmit();
console.log(JSON.stringify({html: document.getElementById('codebuddy-import-result').innerHTML,
                            loaded: globalThis.__LOADED, toasts: globalThis.__TOASTS}));
""")
    data = json.loads(out.strip().splitlines()[-1])
    html = data["html"]
    assert "跳过" in html and "一号" in html, "跳过的账号要列出来"
    assert "bad" in html and "解析失败" in html, "失败原因要给用户看"
    assert data["loaded"] == [], "没有新增就不必重拉额度"


def test_submit_reports_all_skipped_as_ok():
    """全部都是已存在账号：提示「全部跳过」，不是错误。"""
    out = _run_js("""
globalThis.api = async () => ({imported: [],
  skipped: [{account_id: 'a1', nickname: '一号', region: 'cn'}], failed: [],
  accounts: {enabled: true, accounts: []}});
codebuddyOpenImport();
globalThis.FILE_INPUT.files = [{name: 'a.json', text: async () => '{}'}];
await codebuddyImportSubmit();
console.log(JSON.stringify({toasts: globalThis.__TOASTS}));
""")
    data = json.loads(out.strip().splitlines()[-1])
    assert data["toasts"][0][1] is False, "全部跳过不是错误"
    assert "跳过" in data["toasts"][0][0]


def test_submit_shows_api_error_in_modal():
    out = _run_js("""
globalThis.api = async () => { throw new Error('HTTP 400 缺少 items'); };
codebuddyOpenImport();
globalThis.FILE_INPUT.files = [{name: 'a.json', text: async () => '{}'}];
await codebuddyImportSubmit();
console.log(JSON.stringify({html: document.getElementById('codebuddy-import-result').innerHTML,
                            toasts: globalThis.__TOASTS}));
""")
    data = json.loads(out.strip().splitlines()[-1])
    assert "导入失败" in data["html"]
    assert "缺少 items" in data["html"]
    assert data["toasts"][0][1] is True


def test_double_click_does_not_double_import():
    """导入在途时重复点按要忽略（写盘 + 快照重拉不能并排跑两趟）。"""
    out = _run_js("""
let CALLS = 0;
globalThis.api = async () => {
  CALLS++;
  await new Promise(r => setTimeout(r, 20));
  return {imported: [], skipped: [], failed: [], accounts: {enabled: true, accounts: []}};
};
codebuddyOpenImport();
globalThis.FILE_INPUT.files = [{name: 'a.json', text: async () => '{}'}];
const p1 = codebuddyImportSubmit();
const p2 = codebuddyImportSubmit();   // 在途：应直接返回
await Promise.all([p1, p2]);
console.log(JSON.stringify({calls: CALLS}));
""")
    data = json.loads(out.strip().splitlines()[-1])
    assert data["calls"] == 1, "在途时第二次点按不该再打接口"


def test_submit_success_swaps_foot_to_done_only():
    """导完就收口（用户 2026-12-10）：结果展示后底部只剩「完成」，
    文件选择框禁用——不能让用户对着结果再点「导入」导一遍。"""
    out = _run_js("""
globalThis.api = async () => ({imported: [{account_id: 'a1', nickname: '一号', region: 'cn'}],
  skipped: [], failed: [], accounts: {enabled: true, accounts: []}});
codebuddyOpenImport();
globalThis.FILE_INPUT.files = [{name: 'a.json', text: async () => '{}'}];
await codebuddyImportSubmit();
console.log(JSON.stringify({foot: globalThis.__FOOT,
                            disabled: !!globalThis.FILE_INPUT.disabled}));
""")
    data = json.loads(out.strip().splitlines()[-1])
    assert "完成" in data["foot"], "成功后底部要有「完成」"
    assert "取消" not in data["foot"], "成功后不再需要取消"
    assert "codebuddyImportSubmit()" not in data["foot"], "不能再留可点的导入入口"
    assert data["disabled"], "结果已出，文件选择框要禁用"


def test_submit_failure_keeps_import_button_for_retry():
    """失败要能换文件重试：底部仍是「取消/导入」，按钮可点。"""
    out = _run_js("""
globalThis.api = async () => { throw new Error('HTTP 400 缺少 items'); };
codebuddyOpenImport();
globalThis.FILE_INPUT.files = [{name: 'a.json', text: async () => '{}'}];
await codebuddyImportSubmit();
const btn = document.querySelector('#modal-foot button.primary');
console.log(JSON.stringify({foot: globalThis.__FOOT, disabled: btn.disabled,
                            text: btn.textContent,
                            fileDisabled: !!globalThis.FILE_INPUT.disabled}));
""")
    data = json.loads(out.strip().splitlines()[-1])
    assert "codebuddyImportSubmit()" in data["foot"], "失败后仍可重新导入"
    assert data["disabled"] is False and data["text"] == "导入", "失败后按钮恢复可点"
    assert not data["fileDisabled"], "失败后要能换文件"
