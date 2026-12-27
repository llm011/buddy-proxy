"""豆包工作（doubaowork）前端面板测试（node 桩真跑 benefits_doubaowork.js）。

与 test_kiro_panel_ui.py 同构：把面板段抽出来用最小 DOM 桩真跑。盯这几件事：

- **标准多账号模板复用**：每账号一块 ``.pat-pkg``，按钮组走 ``acctToolbar`` +
  ``acctRenameButton`` / ``acctMoveButtons`` / ``acctDisableButton`` /
  ``acctDeleteButton``；两栏 ``.pat-quota-grid``；
- **卡片标题**：``alias > nickname > 豆包工作 #尾号``（一眼认出是谁）；
- **删除**：走 ``confirmAccountDelete`` 标准弹窗，不再用 ``window.confirm``；
- **顺位/删除分发**：``acctMove('doubaowork', …)`` → ``doubaoworkMoveAccount`` 调
  ``/accounts/order``；``acctDelete('doubaowork', id)`` → ``doubaoworkDeleteAccount``
  走确认弹窗后调 ``/accounts/delete``；
- **导入**：``dbwImportLocal`` 显式传 ``{cdp: false}``，不碰 CDP/9223；
- **刷新昵称**：调用 ``/accounts/refresh-nicknames``。
"""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess

import pytest

_STATIC = pathlib.Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"
PANEL_JS = _STATIC / "benefits_doubaowork.js"
HELPERS_JS = _STATIC / "benefits_accounts.js"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="需要 node 跑面板 JS（CI 有，本机可选）"
)

_STUB = """
let PANEL = {innerHTML: ''};        // #doubaowork-panel
globalThis.esc = s => String(s)
  .replace(/&/g, '&amp;').replace(/</g, '&lt;')
  .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
globalThis.quotaItemsHtml = (items, key) =>
  '<div class="qbody" data-qfold="' + esc(key) + '">' + items.length + '</div>';
globalThis.quotaItemHtml = it => '<div class="qitem">' + esc(it.label) + '</div>';
globalThis.quotaProviderFold = () => ({badge: '', toggle: '', bodyStart: '', bodyEnd: ''});
globalThis.quotaAccountTotal = () => '<span class="acct-total"></span>';
globalThis.renderQuotaLoadingCard = () => {};
globalThis.BENEFITS = {providers: []};
globalThis.__SYNC_CALLS = 0;
globalThis.syncQuotaFold = () => { globalThis.__SYNC_CALLS++; };
const MODAL = {};
globalThis.MODAL = MODAL;
globalThis.__FOOT = '';
globalThis.__CLOSED = 0;
globalThis.setModalFoot = html => { globalThis.__FOOT = html; };
globalThis.closeModal = () => { globalThis.__CLOSED++; };
globalThis.document = {
  querySelector: () => null,
  querySelectorAll: () => [],
  getElementById: id => {
    if (id === 'doubaowork-panel') return PANEL;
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
    script = (
        _STUB
        + HELPERS_JS.read_text(encoding="utf-8")
        + "\n"
        + PANEL_JS.read_text(encoding="utf-8")
        + "\n(async () => {\n" + body
        + "\n})().catch(e => { console.error(e); process.exit(1); });\n"
    )
    proc = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr}"
    return proc.stdout


_ACCTS = [
    {"id": "2490874153145003", "alias": "", "nickname": "凌艺宾", "label": "凌艺宾",
     "name": "凌艺宾", "index": 1, "status": "ok", "reason": "", "disabled": False,
     "days_left": 59.5, "has_device_cookie": True},
    {"id": "2553529766254206", "alias": "工作号", "nickname": "jason", "label": "工作号",
     "name": "工作号", "index": 2, "status": "ok", "reason": "", "disabled": False,
     "days_left": 59.5, "has_device_cookie": True},
    {"id": "340166084946715", "alias": "", "nickname": "", "label": "豆包工作 #946715",
     "name": "豆包工作 #946715", "index": 3, "status": "disabled",
     "reason": "login_required", "disabled": True, "days_left": 59.5,
     "has_device_cookie": True},
]


def test_doubaowork_panel_uses_standard_account_template():
    out = _run_js(f"""
globalThis.BENEFITS = {{providers: [{{
  id: 'doubaowork', name: '豆包工作',
  quota: {{supported: true, items: []}},
}}]}};
globalThis.DB_TEST_ACCTS = {json.dumps(_ACCTS, ensure_ascii=False)};
DBW_ACCTS = globalThis.DB_TEST_ACCTS;
globalThis.DISABLED_ACCOUNTS = [];
globalThis.api = async () => ({{enabled: true, accounts: {json.dumps(_ACCTS, ensure_ascii=False)}}});
globalThis.toast = () => {{}};
globalThis.refreshAll = () => {{}};
renderDoubaoWorkPanel();
const html = PANEL.innerHTML;
console.log(JSON.stringify({{
  hasGrid: html.includes('class="pat-quota-grid"'),
  pkgCount: (html.match(/class="pat-pkg"/g) || []).length,
  agMoveCount: (html.match(/class="ag-move acct-toolbar"/g) || []).length,
  hasRename: html.includes("acctRenamePrompt('doubaowork','2490874153145003')"),
  hasMove: html.includes("acctMove('doubaowork'"),
  hasDisable: html.includes("setAccountDisabled('doubaowork'"),
  hasDel: html.includes("acctDelete('doubaowork','2553529766254206')"),
  showsNickname: html.includes('>凌艺宾<'),
  showsAliasOverNickname: html.includes('>工作号<') && !html.includes('>jason<'),
  showsTail: html.includes('>豆包工作 #946715<'),
  showsFailReason: html.includes('login_required'),
  hasRefreshNickBtn: html.includes('doubaoworkRefreshNicknames()'),
  hasImportLocal: html.includes('dbwImportLocal()'),
  hasCookieInput: html.includes('dbw-cookie-input'),
  hasImportCookie: html.includes('dbwImportCookie('),
}}));
""")
    data = json.loads(out)
    for key in ("hasGrid", "hasRename", "hasMove", "hasDisable", "hasDel",
                "showsNickname", "showsAliasOverNickname", "showsTail",
                "showsFailReason", "hasRefreshNickBtn", "hasImportLocal"):
        assert data[key] is True, f"{key} 不满足: {data}"
    assert data["hasCookieInput"] is False, "底部的 Cookie 输入框已按用户要求移除"
    assert data["hasImportCookie"] is False, "只服务输入框的 dbwImportCookie 已移除"
    assert data["pkgCount"] == 3 and data["agMoveCount"] == 3


def test_doubaowork_js_source_has_no_window_confirm_and_registers_prefix():
    src = PANEL_JS.read_text(encoding="utf-8")
    assert "window.confirm" not in src
    assert "confirmAccountDelete" in src
    assert "acctToolbar" in src
    helpers = HELPERS_JS.read_text(encoding="utf-8")
    assert "doubaowork: 'doubaowork'" in helpers
    assert "DBW_ACCTS" in helpers


def test_doubaowork_move_and_delete_dispatch():
    out = _run_js(f"""
const calls = [];
globalThis.BENEFITS = {{providers: [{{
  id: 'doubaowork', name: '豆包工作', quota: {{supported: true, items: []}},
}}]}};
globalThis.DB_TEST_ACCTS = {json.dumps(_ACCTS, ensure_ascii=False)};
DBW_ACCTS = globalThis.DB_TEST_ACCTS;
globalThis.DISABLED_ACCOUNTS = [];
globalThis.api = async (path, opts) => {{
  const method = (opts && opts.method) || 'GET';
  const body = opts && opts.body;
  calls.push({{path, method, body}});
  if (path === '/ui/api/doubaowork/accounts') return {{enabled: true, accounts: {json.dumps(_ACCTS, ensure_ascii=False)}}};
  if (path === '/ui/api/doubaowork/accounts/order') {{
    return {{ok: true, accounts: [{{id: '2553529766254206', label: '工作号', index: 1}},
      {{id: '2490874153145003', label: '凌艺宾', index: 2}},
      {{id: '340166084946715', label: '豆包工作 #946715', index: 3}}]}};
  }}
  if (path === '/ui/api/doubaowork/accounts/delete') {{
    return {{ok: true, accounts: {json.dumps(_ACCTS[:1] + _ACCTS[1:2], ensure_ascii=False)}}};
  }}
  if (path === '/ui/api/doubaowork/accounts/refresh-nicknames') {{
    return {{ok: true, updated: ['2490874153145003'], failed: [], accounts: {json.dumps(_ACCTS, ensure_ascii=False)}}};
  }}
  return {{ok: true}};
}};
globalThis.toast = () => {{}};
globalThis.refreshAll = () => {{}};
renderDoubaoWorkPanel();
await new Promise(r => setTimeout(r, 10));
await acctMove('doubaowork', 1, 1, '2490874153145003');
const delP = acctDelete('doubaowork', '2553529766254206');
await new Promise(r => setTimeout(r, 5));
globalThis.__acctDelYes();
await delP;
await new Promise(r => setTimeout(r, 0));
await doubaoworkRefreshNicknames();
console.log(JSON.stringify(calls));
""")
    calls = json.loads(out)
    order = [c for c in calls if c["path"] == "/ui/api/doubaowork/accounts/order"]
    assert order and json.loads(order[0]["body"]) == {
        "ids": ["2553529766254206", "2490874153145003", "340166084946715"]}
    delete = [c for c in calls if c["path"] == "/ui/api/doubaowork/accounts/delete"]
    assert delete and json.loads(delete[0]["body"]) == {"id": "2553529766254206"}
    nick = [c for c in calls if c["path"] == "/ui/api/doubaowork/accounts/refresh-nicknames"]
    assert nick and nick[0]["method"] == "POST"


def test_doubaowork_import_local_does_not_touch_cdp():
    out = _run_js("""
const calls = [];
globalThis.api = async (path, opts) => {
  calls.push({path, body: opts && opts.body});
  return {imported: 2, updated: 0, accounts: ['145003', '254206'], accounts: {accounts: []}};
};
globalThis.renderDoubaoWorkPanel = () => {};
await dbwImportLocal();
console.log(JSON.stringify(calls));
""")
    calls = json.loads(out)
    imp = [c for c in calls if c["path"] == "/ui/api/doubaowork/accounts/import-local"]
    assert imp
    assert json.loads(imp[0]["body"]) == {"cdp": False}, "纯 HTTP 渠道不能默认拉 CDP cookie"


_CREDITS = {
    "total_remaining": 2826.0,
    "request_count": 4,
    "estimate_note": "估算口径：余额差值 ÷ 区间内 status==200 的 doubaowork 调用次数",
    "accounts": [
        {"uid": "2553529766254206", "remaining": 2826.0, "status": "ok",
         "updated_at": 1798377438.99, "last_delta": -25.0, "avg_per_call": 12.5,
         "subscription": {"short_name": "加强套餐", "product_name": "豆包订阅",
                          "end_time": 1800334681566, "active": True},
         "window": {"feature_group": "活动赠送额度", "total_amount": 2850.0,
                    "used_amount": 24.0, "used_percent": 0}},
        # 没余额也没订阅：卡片里不该出现任何占位符「—」或「0」
        {"uid": "2490874153145003", "remaining": None, "status": "unknown",
         "updated_at": None, "last_delta": None, "avg_per_call": None,
         "subscription": None, "window": None},
        {"uid": "340166084946715", "remaining": None, "status": "login_required",
         "updated_at": None, "last_delta": None, "avg_per_call": None,
         "subscription": None, "window": None},
    ],
}


def test_doubaowork_credits_are_inline_in_account_cards_not_a_separate_table():
    """积分并进账号卡那一行：没有独立表格、没有「积分余额与扣减」大标题。"""
    out = _run_js(f"""
globalThis.BENEFITS = {{providers: [{{
  id: 'doubaowork', name: '豆包工作', quota: {{supported: true, items: []}},
}}]}};
DBW_ACCTS = {json.dumps(_ACCTS, ensure_ascii=False)};
DBW_CREDITS = {json.dumps(_CREDITS, ensure_ascii=False)};
globalThis.DISABLED_ACCOUNTS = [];
globalThis.api = async () => ({{enabled: true, accounts: {json.dumps(_ACCTS, ensure_ascii=False)}}});
globalThis.toast = () => {{}};
renderDoubaoWorkPanel();
const html = PANEL.innerHTML;
console.log(JSON.stringify({{
  hasStandaloneTitle: html.includes('积分余额与扣减'),
  hasTable: html.includes('<table'),
  noDashNoise: !html.includes('—'),
  hasCreditLine: html.includes('data-dbw-credit'),
  remaining: html.includes('剩 2,826 积分'),
  lastDelta: html.includes('最近变动 -25'),
  avg: html.includes('单次约 12.5'),
  updated: html.includes('更新于 '),
  member: html.includes('加强套餐'),
  refreshBtn: html.includes('dbwRefreshCredits(this)'),
  creditLinePerAcct: (html.match(/data-dbw-credit>/g) || []).length,
  unknownHint: html.includes('积分未获取'),
}}));
""")
    data = json.loads(out)
    assert data["hasStandaloneTitle"] is False, data
    assert data["hasTable"] is False, "不该再有独立积分表格"
    assert data["noDashNoise"] is True, "非 jason 账号不该出现一堆 — 占位"
    assert data["hasCreditLine"] is True and data["remaining"] is True
    assert data["lastDelta"] is True and data["avg"] is True, data
    assert data["updated"] is True
    assert data["member"] is True, "会员标签应并进账号卡"
    assert data["refreshBtn"] is True, "刷新积分入口应仍在面板工具条里"
    # 3 个账号：一个有余额（出积分行）、一个查过但没数（一句「积分未获取」）、
    # 一个登录失效（出原因）
    assert data["creditLinePerAcct"] == 3, data
    assert data["unknownHint"] is True


def test_doubaowork_refresh_credits_hits_endpoint_once_and_rerenders():
    out = _run_js(f"""
const calls = [];
globalThis.BENEFITS = {{providers: [{{
  id: 'doubaowork', name: '豆包工作', quota: {{supported: true, items: []}},
}}]}};
DBW_ACCTS = {json.dumps(_ACCTS, ensure_ascii=False)};
globalThis.DISABLED_ACCOUNTS = [];
globalThis.api = async (path, opts) => {{
  calls.push({{path, method: (opts && opts.method) || 'GET'}});
  if (path === '/ui/api/doubaowork/credits/refresh') return {json.dumps(_CREDITS, ensure_ascii=False)};
  return {{enabled: true, accounts: {json.dumps(_ACCTS, ensure_ascii=False)}}};
}};
globalThis.toast = () => {{}};
renderDoubaoWorkPanel();
await new Promise(r => setTimeout(r, 10));
const btn = {{innerHTML: '刷新积分', disabled: false, isConnected: true,
             classList: {{add() {{}}, remove() {{}}}}}};
const before = calls.filter(c => c.path.endsWith('/credits/refresh')).length;
const a = dbwRefreshCredits(btn);
const b = dbwRefreshCredits(btn);   // 连点：在飞复用，不叠发
await Promise.all([a, b]);
await new Promise(r => setTimeout(r, 10));
console.log(JSON.stringify({{
  refreshCount: calls.filter(c => c.path.endsWith('/credits/refresh')).length - before,
  method: (calls.find(c => c.path.endsWith('/credits/refresh')) || {{}}).method,
  creditShown: PANEL.innerHTML.includes('剩 2,826 积分'),
  btnRestored: btn.innerHTML === '刷新积分' && btn.disabled === false,
}}));
""")
    data = json.loads(out)
    assert data["refreshCount"] == 1, f"连点只该打一发刷新: {data}"
    assert data["method"] == "POST"
    assert data["creditShown"] is True, "刷新完成后卡片上的积分应更新"
    assert data["btnRestored"] is True


def test_doubaowork_credit_fetch_is_deduped_and_throttled():
    """面板 30s 重绘 + 首屏：积分 GET 只发一发，节流窗口内不重复拉。"""
    out = _run_js(f"""
const calls = [];
globalThis.BENEFITS = {{providers: [{{
  id: 'doubaowork', name: '豆包工作', quota: {{supported: true, items: []}},
}}]}};
DBW_ACCTS = {json.dumps(_ACCTS, ensure_ascii=False)};
globalThis.DISABLED_ACCOUNTS = [];
globalThis.api = async path => {{
  calls.push(String(path));
  if (path === '/ui/api/doubaowork/credits') return {json.dumps(_CREDITS, ensure_ascii=False)};
  return {{enabled: true, accounts: {json.dumps(_ACCTS, ensure_ascii=False)}}};
}};
globalThis.toast = () => {{}};
renderDoubaoWorkPanel();
renderDoubaoWorkPanel();
renderDoubaoWorkPanel();
await new Promise(r => setTimeout(r, 20));
renderDoubaoWorkPanel();
await new Promise(r => setTimeout(r, 20));
console.log(JSON.stringify(calls.filter(c => c === '/ui/api/doubaowork/credits')));
""")
    credit_gets = json.loads(out)
    assert credit_gets == ["/ui/api/doubaowork/credits"], credit_gets


def test_doubaowork_head_pill_sums_credits_across_accounts_and_drops_single_account_quota_items():
    """头部 pat-head-mid 用跨账号合计胶囊（Trae 同款），不再画旧的单账号 quota items 行。"""
    out = _run_js(f"""
globalThis.BENEFITS = {{providers: [{{
  id: 'doubaowork', name: '豆包工作',
  quota: {{supported: true, items: [
    {{label: '免费体验·赠送', remaining: 100, used: 0, total: 100, unit: 'percent'}},
    {{label: '剩余积分', remaining: 2826, unit: 'credits'}},
  ]}},
}}]}};
DBW_ACCTS = {json.dumps(_ACCTS, ensure_ascii=False)};
DBW_CREDITS = {json.dumps(_CREDITS, ensure_ascii=False)};
globalThis.DISABLED_ACCOUNTS = [];
globalThis.api = async () => ({{enabled: true, accounts: {json.dumps(_ACCTS, ensure_ascii=False)}}});
globalThis.toast = () => {{}};
renderDoubaoWorkPanel();
const html = PANEL.innerHTML;
console.log(JSON.stringify({{
  hasMid: html.includes('pat-head-mid'),
  hasSum: html.includes('剩 2,826') && html.includes('1 账号合计'),
  hasAcctCount: html.includes('账号 3 个') && html.includes('可用 2 个'),
  hasOldQuotaRow: html.includes('免费体验·赠送') || html.includes('class="qbody"'),
  hasQuotaItemsFn: typeof dbwQuotaItems !== 'undefined',
  hasCreditLine: html.includes('data-dbw-credit'),
}}));
""")
    data = json.loads(out)
    assert data["hasMid"] is True, data
    assert data["hasSum"] is True, "头部胶囊应显示跨账号剩余积分合计（只有 1 个账号有余额）"
    assert data["hasAcctCount"] is True, "旁边的小字「账号 N 个 · 可用 M 个」应保留"
    assert data["hasOldQuotaRow"] is False, "旧的单账号 quota items 行应从面板顶部移除"
    assert data["hasQuotaItemsFn"] is False, "dbwQuotaItems 已无调用点，应一并删除"
    assert data["hasCreditLine"] is True, "账号卡内的积分行保留"


def test_doubaowork_head_pill_placeholder_before_credits_load_and_sum_when_loaded():
    """DBW_CREDITS 为 null 时占位「加载中…」，不显示 0；加载后合计 N 个账号。"""
    out = _run_js(f"""
globalThis.BENEFITS = {{providers: [{{
  id: 'doubaowork', name: '豆包工作', quota: {{supported: true, items: []}},
}}]}};
DBW_ACCTS = {json.dumps(_ACCTS, ensure_ascii=False)};
DBW_CREDITS = null;
globalThis.DISABLED_ACCOUNTS = [];
globalThis.api = async () => ({{enabled: true, accounts: {json.dumps(_ACCTS, ensure_ascii=False)}}});
globalThis.toast = () => {{}};
renderDoubaoWorkPanel();
const before = PANEL.innerHTML;
DBW_CREDITS = {{
  accounts: [
    {{uid: '2553529766254206', remaining: 2826.0, status: 'ok'}},
    {{uid: '239074339466058', remaining: 5168.0, status: 'ok'}},
    {{uid: '2490874153145003', remaining: null, status: 'unknown'}},
  ],
}};
renderDoubaoWorkPanel();
const after = PANEL.innerHTML;
console.log(JSON.stringify({{
  loadingPlaceholder: before.includes('积分汇总加载中'),
  noZeroBefore: !before.includes('剩 0'),
  sumAfter: after.includes('剩 7,994') && after.includes('2 账号合计'),
  noFakeUsedPct: !after.includes('已用 100%') && !after.includes('已用 '),
}}));
""")
    data = json.loads(out)
    assert data["loadingPlaceholder"] is True, data
    assert data["noZeroBefore"] is True, "加载前不能显示 0"
    assert data["sumAfter"] is True, "加载后合计 2826 + 5168 = 7,994，2 个账号有余额"
    assert data["noFakeUsedPct"] is True, "积分没有分母，绝不能出现「已用 N%」"
