"""raccoon 额度面板渲染。

2026-11-23 用户两次实报，各对应一条不变量：

1. 「数据不对，我都没用过一点积分，不可能 2100 里只剩下 300」
   → 不许编上限。上游只给剩余量，所以 ``total`` / ``used`` / ``percent``
   必须全为 ``None``（见 test_raccoon_channel 的同名断言）。
2. 「你要复用我多账号的逻辑呀，这里我目前只登录了一个账号，你要用现成的
   组件来展示」
   → 单账号时资源包必须画进 **.pat-pkg 账号卡**（复用 kimi/antigravity 的
   卡片组件），而不是全部横贯全宽摊成说明条。

第 2 条的根因很隐蔽：kimi/antigravity 用
``percent == null && used == null`` 判定「静态说明条」，但本通道刻意不编
上限，正常条目的 percent/used 天然都是 null —— 照抄那段判据会把**所有**
资源包误判成说明条，账号卡里一条明细都没有。
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "src" / "buddy_proxy" / "web" / "static"

_STUB = r"""
const panels = new Map();
function mkClassList() {
  return {_s: new Set(),
    add(c) { this._s.add(c); }, remove(c) { this._s.delete(c); },
    contains(c) { return this._s.has(c); }};
}
globalThis.__FOOT = '';
globalThis.__CLOSED = 0;
globalThis.closeModal = () => { globalThis.__CLOSED++; };
globalThis.setModalFoot = html => { globalThis.__FOOT = html; };
function mkEl(id) {
  const el = {id, type:undefined, textContent:'', value:'', disabled:false, hidden:false,
    listeners:{}, dataset:{}, classList:mkClassList(),
    insertAdjacentHTML(){}, closest(){return null;},
    focus(){}, select(){ this.selected = true; },
    addEventListener(ev, fn){ this.listeners[ev] = fn; }};
  let html = '';
  Object.defineProperty(el, 'innerHTML', {
    get() { return html; },
    set(value) {
      html = value;
      if (id !== 'modal-body') return;
      // modal-body 重建时，旧弹窗的 input/result 必须消失，不能像静态面板
      // 那样留在 Map 里串场。
      for (const key of panels.keys()) {
        if (key.startsWith('raccoon-change-password-')) panels.delete(key);
      }
      const re = /<([a-z0-9]+)((?: [^>]*)?)>/g;
      const found = [];
      let m;
      while ((m = re.exec(html))) found.push(m);
      for (const m of found) {
        const idMatch = m[2].match(/\bid="([^"]+)"/);
        if (!idMatch || !idMatch[1].startsWith('raccoon-change-password-')) continue;
        const child = mkEl(idMatch[1]);
        if (m[1] === 'input') {
          const type = m[2].match(/\btype="([^"]+)"/);
          if (type) child.type = type[1];
        }
        if (/\bhidden\b/.test(m[2])) child.hidden = true;
        panels.set(idMatch[1], child);
      }
      for (const key of ['raccoon-change-password-result',
                         'raccoon-change-password-recovery-password']) {
        const child = panels.get(key);
        if (!child) continue;
        const match = html.match(new RegExp('id="' + key + '"[^>]*>([^<]*)</div>'));
        if (match) child.textContent = match[1].replace(/<[^>]*>/g, '')
          .replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&')
          .replace(/&quot;/g, '"').replace(/&#39;/g, "'");
      }
    },
  });
  return el;
}
globalThis.document = {
  createElement(tag) {
    return {tag, value:'', style:{}, select(){}, textContent:'', disabled:false,
      hidden:false, listeners:{},
      focus(){}, addEventListener(ev, fn){ this.listeners[ev] = fn; }};
  },
  body: {appendChild(){}, removeChild(){}},
  execCommand() { return true; },
  getElementById(id) {
    if (!panels.has(id)) panels.set(id, mkEl(id));
    return panels.get(id);
  },
  querySelector(sel) {
    const p = panels.get('raccoon-panel');
    if (!p || !p.innerHTML) return null;
    const m = p.innerHTML.match(/<span class="pat-pkg-name"[^>]*>([^<]*)<\/span>/);
    if (!m) return null;
    return {
      textContent: m[1],
      _html: p.innerHTML,
      hasAttribute(){ return false; },
      remove(){},
      insertAdjacentHTML(pos, html){ globalThis.__SUB = html; },
      get nextElementSibling(){
        return globalThis.__SUB ? {hasAttribute: () => true, remove(){ globalThis.__SUB = null; }} : null;
      },
    };
  },
  querySelectorAll(){ return []; },
};
globalThis.esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
globalThis.pcolor = () => '#000';
globalThis.acctFetch = async (pid, fn) => fn();
globalThis.api = async () => ({enabled: true, accounts: []});
globalThis.syncQuotaFold = () => {};
globalThis.toast = () => {};
// 不 stub openModal：真实页面没有它，弹窗必须走骨架节点 + overlay.show。
globalThis.acctMoveButtons = () => '';
globalThis.acctRenameButton = () => '';
globalThis.acctDisableButton = () => '';
globalThis.quotaHeadSum = () => '';
globalThis.quotaAccountTotal = () => '';
globalThis.quotaProviderFold = () => ({badge:'', toggle:'', bodyStart:'', bodyEnd:''});
globalThis.providerLoadBalanceToggle = () => '';
globalThis.providerRefreshButton = () => '';
globalThis.ACCT_NO_RERENDER = false;
"""


def rcA(n):
    """raccoon 账号快照条目（多账号时前端按 index 对齐「小浣熊 #N」）。"""
    return {"index": n, "id": f"id{n}", "name": f"acct{n}", "cooling": []}


def _run_js(body: str, *, accts=None) -> str:
    # 账号快照必须和面板代码同一个脚本里声明（见 test_move_redraws 的注释）
    prelude = (f"RACCOON_ACCTS = {json.dumps(accts)};\n" if accts is not None else "")
    script = (
        _STUB
        # 真实组件：ui_format（fmtNum 等）+ 额度组件（quotaItemHtml 等）。
        # 面板依赖它们，不能自己造 stub —— 那样测不到「是否真的复用了组件」。
        + (STATIC / "ui_format.js").read_text(encoding="utf-8")
        + (STATIC / "benefits_quota.js").read_text(encoding="utf-8")
        + (STATIC / "benefits_accounts.js").read_text(encoding="utf-8")
        + (STATIC / "benefits_raccoon.js").read_text(encoding="utf-8")
        # 换掉面板自己那份 toast：它要 page 上的 #toast 元素，桩里没有。
        # 必须在同一脚本里给 **绑定** 赋值——见 test_move_redraws 的注释。
        + "\n" + prelude + "toast = () => {};\n(async () => {\n" + body
        + "\n})().catch(e => { console.error(e); process.exit(1); });\n"
    )
    if "raccoonChangePassword(" in body or "raccoonChangePasswordSubmit(" in body:
        # 改密成功后的重渲不属于本组单测目标；真实面板渲染由上面那些用例覆盖。
        # 在源码之后、用例之前替换，避免函数声明覆盖 globalThis 赋值。
        marker = "\n" + (STATIC / "benefits_raccoon.js").read_text(encoding="utf-8")
        override = "\nfunction renderRaccoonPanel() {}\n"
        script = script.replace(marker, marker + override, 1)
    # 脚本是 ui_format + benefits_quota + benefits_accounts + benefits_raccoon
    # 四个完整文件再拼内联用例，最大的几个 body 让单个 ``node -e`` 参数在 Linux
    # 上撞 MAX_ARG_STRLEN（单参数 128KiB，E2BIG「Argument list too long」；
    # macOS 的 ARG_MAX 大得多，本地不会暴露）。写临时文件执行，绕开单参数上限，
    # 也避免以后前端 JS 再增长时反复顶爆。
    fd, tmp_path = tempfile.mkstemp(prefix="raccoon-ui-", suffix=".js")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(script)
        proc = subprocess.run(["node", tmp_path], capture_output=True,
                              text=True, timeout=30)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr}"
    return proc.stdout


def _packs_json() -> str:
    """JS 字面量（None → null）。"""
    return json.dumps(_packs())


def _packs():
    """真实上游形状：只有剩余量，没有上限。"""
    return [
        {"label": "每日积分发放", "remaining": 300, "total": None,
         "used": None, "percent": None,
         "expire_ts": "2026-11-29T23:59:59+08:00"},
        {"label": "新人注册礼包", "remaining": 3000, "total": None,
         "used": None, "percent": None},
        {"label": "可用积分合计", "remaining": 3300, "total": None,
         "used": None, "percent": None},
    ]


def test_single_account_packs_render_inside_account_card():
    """单账号：资源包必须在 .pat-pkg 账号卡里，不能摊成全宽说明条。

    这条是用户第二次实报的回归。根因是照抄了 kimi 的
    ``percent == null && used == null → 说明条`` 判据，而本通道正常条目
    天然满足该条件。
    """
    out = _run_js(f"""
globalThis.BENEFITS = {{providers: [{{
  id: 'raccoon', name: '商汤小浣熊', disabled: false,
  quota: {{supported: true, items: {_packs_json()}}},
}}]}};
renderRaccoonPanel();
const html = document.getElementById('raccoon-panel').innerHTML;
console.log(JSON.stringify({{
  html,
  hasCard: html.includes('class="pat-pkg"'),
  hasGrid: html.includes('pat-quota-grid'),
  // 明细必须在 qbody（卡片内的折叠体）里
  packsInBody: html.includes('data-qfold="raccoon:小浣熊"'),
  // 不能出现在 notice 区（那是不带卡片的全宽说明条）
  leakedAsNotice: html.includes('class="qnotice"'),
  showsPack1: html.includes('每日积分发放'),
  showsPack2: html.includes('新人注册礼包'),
}}));
""")
    data = json.loads(out)
    assert data["hasCard"], "单账号也必须渲染账号卡（复用 .pat-pkg 组件）"
    assert data["hasGrid"], "账号卡应放进 .pat-quota-grid（与其它通道一致）"
    assert data["packsInBody"], "资源包明细必须在账号卡的 qbody 里"
    assert not data["leakedAsNotice"], (
        "资源包被误判成静态说明条了——说明 notices 判据写错了"
        "（本通道不编上限，percent/used 天然为 null，不能用它判说明条）")
    assert data["showsPack1"] and data["showsPack2"], "两个资源包都要显示"


def test_account_name_backfilled_after_snapshot():
    """账号快照到达后，卡片标题要换成手机号并显示续期状态。"""
    out = _run_js(f"""
globalThis.BENEFITS = {{providers: [{{
  id: 'raccoon', name: '商汤小浣熊', disabled: false,
  quota: {{supported: true, items: {_packs_json()}}},
}}]}};
globalThis.api = async () => ({{enabled: true, accounts: [
  {{id:'u1', name:'18576630731', alias:'', index:1, phone:'18576630731',
    auto_renew:true, cooling:[]}},
]}});
renderRaccoonPanel();
await new Promise(r => setTimeout(r, 80));
const html = document.getElementById('raccoon-panel').innerHTML;
console.log(JSON.stringify({{
  html,
  phone: html.includes('18576630731'),
  autoRenew: html.includes('自动续期'),
  needsManual: html.includes('需手动重导'),
}}));
""")
    data = json.loads(out)
    assert data["phone"], "账号快照到达后卡片标题应是手机号"
    assert data["autoRenew"], "有密码的账号要标「自动续期」"
    assert not data["needsManual"], "有密码时不该显示「需手动重导」"


def test_query_failed_renders_as_notice_not_card():
    """查询失败才是真正的说明条（横贯全宽），不能塞进账号卡。"""
    out = _run_js("""
globalThis.BENEFITS = {providers: [{
  id: 'raccoon', name: '商汤小浣熊', disabled: false,
  quota: {supported: true, items: [
    {label: '小浣熊', remaining: '查询失败', query_failed: true,
     used: null, total: null, percent: null},
  ]},
}]};
renderRaccoonPanel();
const html = document.getElementById('raccoon-panel').innerHTML;
console.log(JSON.stringify({
  hasNotice: html.includes('查询失败'),
  hasCard: html.includes('class="pat-pkg"'),
}));
""")
    data = json.loads(out)
    # 真实组件把说明条也渲染成 .qitem（remaining 是字符串文案），
    # 所以判据是「不进账号卡」而不是某个 class 名。
    assert data["hasNotice"], "query_failed 的文案要显示出来"
    assert not data["hasCard"], "查询失败时不该画空账号卡"

def test_progress_bar_rendered_by_shared_component():
    """进度条必须由现成的 ``quotaItemHtml`` 画出来（别自己写一套）。

    用户两次追问「进度条呢？你没用现成的组件吧？」。这条断言渲染结果里出现
    **组件产出的** ``class="qbar"``。

    组件契约（读 benefits_quota.js 得出）：``qbar`` 只在
    ``used + total 同时有值`` 时才画；``head_only`` 的条目会被
    ``quotaItemsHtml`` 跳过，只由 ``quotaHeadSum`` 渲染成标题行文字、
    **没有进度条**。所以「积分总额」不能标 head_only。
    """
    out = _run_js("""
globalThis.BENEFITS = {providers: [{
  id: 'raccoon', name: '商汤小浣熊', disabled: false,
  quota: {supported: true, items: [
    {label: '积分总额', remaining: 3300, total: 3300, used: 0, percent: 0,
     unit: 'credits'},
    {label: '新人注册礼包', remaining: 3000, total: null, used: null,
     percent: null, unit: 'credits'},
  ]},
}]};
renderRaccoonPanel();
const html = document.getElementById('raccoon-panel').innerHTML;
console.log(JSON.stringify({
  hasBar: html.includes('class="qbar"'),
  hasQitem: html.includes('class="qitem"'),
  hasQhead: html.includes('class="qhead"'),
  htmlLen: html.length,
}));
""")
    data = json.loads(out)
    assert data["hasQitem"], "没走组件的 qitem 结构（quotaItemsHtml 没生效）"
    assert data["hasQhead"], "没走组件的 qhead 结构"
    assert data["hasBar"], (
        "进度条没渲染出来——组件要求 used+total 同时有值才画 qbar")


def test_cooling_account_gets_blocked_name_and_remaining_time():
    """风控号名字前加 ❌，副标题明确写风控与剩余时长；健康号仍标可用。"""
    out = _run_js("""
globalThis.BENEFITS = {providers: [{
  id: 'raccoon', name: '商汤小浣熊', disabled: false,
  quota: {supported: true, items: [
    {label: '小浣熊 #1 · 积分总额', remaining: 100, total: 100, used: 0, percent: 0},
    {label: '小浣熊 #2 · 积分总额', remaining: 200, total: 200, used: 0, percent: 0},
  ]},
}]};
globalThis.api = async () => ({enabled: true, accounts: [
  {id:'u1', name:'一号', alias:'', index:1, auto_renew:false, available:false,
   cooling:[{kind:'risk_control', seconds_left:125, minutes_left:2.1}]},
  {id:'u2', name:'二号', alias:'', index:2, auto_renew:true, available:true, cooling:[]},
]});
renderRaccoonPanel();
await new Promise(r => setTimeout(r, 80));
const html = document.getElementById('raccoon-panel').innerHTML;
console.log(JSON.stringify({
  blockedName: html.includes('❌ 一号'),
  healthyName: html.includes('二号') && !html.includes('❌ 二号'),
  riskText: html.includes('风控冷却 · 剩余 2.1 分钟'),
  availableText: html.includes('✓ 可用'),
  summary: html.includes('可用 1/2'),
  blockedCard: html.includes('data-raccoon-available="false"'),
}));
""")
    data = json.loads(out)
    assert data["blockedName"], "不可用账号必须在名字前加 ❌"
    assert data["healthyName"], "可用账号不能被误标成 ❌"
    assert data["riskText"], "要明确显示风控状态和剩余时长"
    assert data["availableText"] and data["summary"], "可用账号与汇总都要一眼可见"
    assert data["blockedCard"], "卡片状态属性要与后端 available 一致"


def test_cooling_account_without_quota_still_renders_card():
    """额度查询失败时也不能把正在风控的账号从面板里弄丢。"""
    out = _run_js("""
globalThis.BENEFITS = {providers: [{
  id: 'raccoon', name: '商汤小浣熊', disabled: false,
  quota: {supported: true, items: [
    {label: '小浣熊 · 查询失败', remaining: '查询失败', query_failed: true,
     used: null, total: null, percent: null},
  ]},
}]};
globalThis.api = async () => ({enabled: true, accounts: [
  {id:'u1', name:'风控号', alias:'', index:1, auto_renew:true, available:false,
   cooling:[{kind:'risk_control', seconds_left:1799, minutes_left:30}]},
]});
renderRaccoonPanel();
await new Promise(r => setTimeout(r, 80));
const html = document.getElementById('raccoon-panel').innerHTML;
console.log(JSON.stringify({
  hasCard: html.includes('class="pat-pkg"'),
  blockedName: html.includes('❌ 风控号'),
  riskText: html.includes('风控冷却'),
  notice: html.includes('查询失败'),
}));
""")
    data = json.loads(out)
    assert data["hasCard"] and data["blockedName"], "风控账号没有额度数据也要渲染账号卡"
    assert data["riskText"], "账号卡必须显示风控状态"
    assert data["notice"], "额度查询失败说明仍要保留"


def test_manually_disabled_account_is_not_counted_available():
    """手动下线不参与转发，面板不能仍把「✓ 可用」和可用汇总送给它。"""
    out = _run_js("""
DISABLED_ACCOUNTS = ['raccoon:u1'];
globalThis.BENEFITS = {providers: [{
  id: 'raccoon', name: '商汤小浣熊', disabled: false,
  quota: {supported: true, items: [
    {label: '小浣熊 · 积分总额', remaining: 100, total: 100, used: 0, percent: 0},
  ]},
}]};
globalThis.api = async () => ({enabled: true, accounts: [
  {id:'u1', name:'下线号', alias:'', index:1, auto_renew:true, available:true, cooling:[]},
]});
renderRaccoonPanel();
await new Promise(r => setTimeout(r, 80));
const html = document.getElementById('raccoon-panel').innerHTML;
console.log(JSON.stringify({
  blockedName: html.includes('❌ 下线号'),
  disabledText: html.includes('已手动下线'),
  noAvailableBadge: !html.includes('✓ 可用'),
  summary: html.includes('可用 0/1'),
}));
""")
    data = json.loads(out)
    assert data["blockedName"] and data["disabledText"], "手动下线账号要明确标成不可用"
    assert data["noAvailableBadge"] and data["summary"], "可用标记与汇总必须和转发过滤一致"


def test_token_budget_stop_reason_is_shown_per_window():
    """token 预算停用要分情况：哪个窗口、用了多少/上限多少、为什么减半。

    2026-12-03 用户明确要求「具体的停用原因要分情况展示出来」——只说
    「预算到顶」等于没说：日窗口要等几小时，TPM 窗口一分钟就恢复，
    用户得知道该不该等。
    """
    out = _run_js("""
 globalThis.BENEFITS = {providers: [{
   id: 'raccoon', name: '商汤小浣熊', disabled: false,
   quota: {supported: true, items: [
     {label: '小浣熊 #1 · 积分总额', remaining: 100, total: 100, used: 0, percent: 0},
     {label: '小浣熊 #2 · 积分总额', remaining: 200, total: 200, used: 0, percent: 0},
     {label: '小浣熊 #3 · 积分总额', remaining: 300, total: 300, used: 0, percent: 0},
     {label: '小浣熊 #4 · 积分总额', remaining: 400, total: 400, used: 0, percent: 0},
   ]},
 }]};
 globalThis.api = async () => ({enabled: true, accounts: [
   {id:'u1', name:'日到顶', alias:'', index:1, auto_renew:true, available:false,
    cooling:[{kind:'budget_daily', seconds_left:7200, minutes_left:120,
      budget:{kind:'daily', used:{daily:12000000}, limit:{daily:12000000},
              scale:1.0, cascade:false, slow_start:false}}]},
   {id:'u2', name:'级联减半', alias:'', index:2, auto_renew:true, available:false,
    cooling:[{kind:'budget_tpm', seconds_left:30, minutes_left:0.5,
      budget:{kind:'tpm', used:{tpm:500000}, limit:{tpm:500000},
              scale:0.5, cascade:true, slow_start:false}}]},
   {id:'u3', name:'慢启动', alias:'', index:3, auto_renew:true, available:false,
    cooling:[{kind:'budget_tpm_5min', seconds_left:125, minutes_left:2.1,
      budget:{kind:'tpm_5min', used:{tpm_5min:2000000}, limit:{tpm_5min:2000000},
              scale:0.5, cascade:false, slow_start:true}}]},
   {id:'u4', name:'全池到顶', alias:'', index:4, auto_renew:true, available:false,
    cooling:[{kind:'budget_pool_1h', seconds_left:720, minutes_left:12,
      budget:{kind:'pool_1h', used:{pool_1h:6000000}, limit:{pool_1h:6000000},
              scale:0.5, cascade:true, slow_start:false}}]},
 ]});
 renderRaccoonPanel();
 await new Promise(r => setTimeout(r, 80));
 const html = document.getElementById('raccoon-panel').innerHTML;
 console.log(JSON.stringify({
   daily: html.includes('token 预算 · 今日 12.0M/12.0M · 剩余 2.0 小时'),
   tpmCascade: html.includes('token 预算 · 每分钟 500K/500K（池内有号被封，阈值减半） · 剩余 30 秒'),
   tpm5Slow: html.includes('token 预算 · 每 5 分钟 2.0M/2.0M（解封慢启动，阈值减半） · 剩余 2.1 分钟'),
   pool1h: html.includes('token 预算 · 全池每小时 6.0M/6.0M（池内有号被封，阈值减半） · 剩余 12.0 分钟'),
   allBlocked: html.includes('可用 0/4'),
 }));
 """)
    data = json.loads(out)
    assert data["daily"], "日窗口要显示「今日 用了/上限」和剩余小时"
    assert data["tpmCascade"], "级联减半要说明「池内有号被封」"
    assert data["tpm5Slow"], "慢启动要说明「解封慢启动」"
    assert data["pool1h"], "全池窗口要显示「全池每小时」与级联减半"
    assert data["allBlocked"], "四个号都停用时汇总要显示 0/4"


def test_import_modal_opens_without_openModal():
    """2026-12-04 实报：点「导入账号」console 报 openModal is not defined。

    全局从来没有 openModal（只有 app_run_test.js 的 closeModal/setModalFoot），
    这个按钮从接入第一天起就是坏的。修复后 openRaccoonImport 直接写
    modal-title/modal-body 骨架并给 overlay 加 show。
    """
    out = _run_js("""
 globalThis.RACCOON_DESKTOP_OK = false;
 const overlay = document.getElementById('overlay');
 const classes = new Set();
 overlay.classList = { add: c => classes.add(c), remove: c => classes.delete(c) };
 openRaccoonImport();
 console.log(JSON.stringify({
   title: document.getElementById('modal-title').textContent,
   shown: classes.has('show'),
   hasPhone: document.getElementById('modal-body').innerHTML.includes('raccoon-phone'),
   hasSession: document.getElementById('modal-body').innerHTML.includes('raccoon-session'),
   noDesktop: !document.getElementById('modal-body').innerHTML.includes('raccoonImportDesktop'),
 }));
 """)
    data = json.loads(out)
    assert data["title"] == "导入小浣熊账号"
    assert data["shown"], "overlay 必须加 show，否则弹窗不可见"
    assert data["hasPhone"] and data["hasSession"], "手机号密码与粘 token 两条路都要有"
    assert data["noDesktop"], "桌面端不可用时不显示方式三"


def test_change_password_modal_prefills_crypto_password_without_native_prompt():
    """改密码必须走全站模态骨架，打开即用 Web Crypto 生成可编辑密码。"""
    out = _run_js("""
    globalThis.window = globalThis;
    Object.defineProperty(globalThis, 'crypto', {value: globalThis.crypto, configurable: true, writable: true});
    window.crypto = {getRandomValues(bytes) {
      for (let i = 0; i < bytes.length; i++) bytes[i] = i * 7;
      return bytes;
    }};
    window.prompt = () => { throw new Error('native prompt called'); };
    window.alert = () => { throw new Error('native alert called'); };
    Math.random = () => { throw new Error('Math.random called'); };
    RACCOON_ACCTS = [{id:'pu-1', name:'13340014911', alias:'主力号'}];
    raccoonChangePassword('pu-1');
    const input = document.getElementById('raccoon-change-password-input');
    console.log(JSON.stringify({
      title: document.getElementById('modal-title').textContent,
      shown: document.getElementById('overlay').classList.contains('show'),
      body: document.getElementById('modal-body').innerHTML,
      password: input.value,
      inputType: input.type,
      selected: input.selected,
      foot: globalThis.__FOOT,
    }));
    """)
    data = json.loads(out)
    assert data["shown"], "必须显示共享 overlay 模态框"
    assert data["title"] == "修改 主力号 的密码"
    assert data["inputType"] == "password", "密码输入必须 masking"
    assert data["password"].startswith("Xh")
    assert len(data["password"]) == 22
    assert "=" not in data["password"] and "+" not in data["password"] and "/" not in data["password"]
    assert data["selected"], "打开后要选中随机密码，方便直接覆盖"
    assert "raccoon-change-password-regenerate" in data["body"]
    assert "raccoonChangePasswordSubmit()" in data["foot"]
    assert "留空自动生成" not in data["body"]


def test_change_password_regenerate_and_enter_submit_same_request():
    """换一个重新生成；Enter 与按钮共用提交路径，并把预填密码发给本机 API。"""
    out = _run_js("""
    globalThis.window = globalThis;
    Object.defineProperty(globalThis, 'crypto', {value: globalThis.crypto, configurable: true, writable: true});
    let n = 0;
    window.crypto = {getRandomValues(bytes) {
      for (let i = 0; i < bytes.length; i++) bytes[i] = ++n;
      return bytes;
    }};
    const calls = [];
    globalThis.api = async (path, opts) => {
      calls.push({path, body: JSON.parse(opts.body)});
      return {accounts: [], password_changed:{id:'u1', new_password:'XhServerResult'}};
    };
    globalThis.renderRaccoonPanel = () => {};
    raccoonChangePassword('u1');
    const input = document.getElementById('raccoon-change-password-input');
    const first = input.value;
    _raccoonPasswordRegenerate(RACCOON_PASSWORD_FLOW);
    const second = input.value;
    let prevented = false;
    await input.listeners.keydown({key:'Enter', preventDefault(){ prevented = true; }});
    console.log(JSON.stringify({first, second, prevented, calls,
      result: document.getElementById('raccoon-change-password-result').textContent,
      hasSubmit: !!panels.has('raccoon-change-password-submit')}));
    """)
    data = json.loads(out)
    assert data["first"] != data["second"], "换一个必须生成不同密码"
    assert data["prevented"], "Enter 要阻止默认行为"
    assert data["calls"] == [{"path": "/ui/api/raccoon/accounts/change-password",
                              "body": {"id": "u1", "new_password": data["second"]}}]
    assert data["result"] == "XhServerResult", "一次性结果必须用后端返回值"
    assert not data["hasSubmit"], "成功后不能残留提交按钮"


def test_change_password_missing_web_crypto_fails_closed():
    """没有 Web Crypto 时不能降级成弱随机或空密码。"""
    out = _run_js("""
    globalThis.window = globalThis;
    Object.defineProperty(globalThis, 'crypto', {value: globalThis.crypto, configurable: true, writable: true});
    window.crypto = {};
    Math.random = () => 'weak';
    raccoonChangePassword('u1');
    console.log(JSON.stringify({
      value: document.getElementById('raccoon-change-password-input').value,
      error: document.getElementById('raccoon-change-password-error').textContent,
      shown: document.getElementById('overlay').classList.contains('show'),
    }));
    """)
    data = json.loads(out)
    assert data["shown"], "即使生成失败也要打开弹窗让用户看到原因"
    assert data["value"] == "", "不能填入弱随机密码"
    assert "无法生成随机密码" in data["error"]


def test_change_password_validation_and_pending_double_submit():
    """空/过短密码不发请求；pending 时重复 Enter 只发一次，且不允许关弹窗。"""
    out = _run_js("""
    globalThis.window = globalThis;
    Object.defineProperty(globalThis, 'crypto', {value: globalThis.crypto, configurable: true, writable: true});
    window.crypto = {getRandomValues(bytes) { bytes.fill(65); return bytes; }};
    let calls = 0;
    let release;
    globalThis.api = () => { calls++; return new Promise(resolve => { release = resolve; }); };
    raccoonChangePassword('u1');
    const input = document.getElementById('raccoon-change-password-input');
    input.value = '';
    await raccoonChangePasswordSubmit();
    const emptyError = document.getElementById('raccoon-change-password-error').textContent;
    input.value = '1234567';
    await raccoonChangePasswordSubmit();
    const shortError = document.getElementById('raccoon-change-password-error').textContent;
    input.value = '12345678';
    const first = raccoonChangePasswordSubmit();
    await input.listeners.keydown({key:'Enter', preventDefault(){}});
    const overlay = document.getElementById('overlay');
    const beforeClose = overlay.classList.contains('show');
    closeModal();
    const afterClose = overlay.classList.contains('show');
    console.log(JSON.stringify({calls, emptyError, shortError, beforeClose, afterClose,
      disabled: input.disabled,
      submitDisabled: document.getElementById('raccoon-change-password-submit').disabled,
      submitText: document.getElementById('raccoon-change-password-submit').textContent}));
    release({accounts: [], password_changed:{id:'u1', new_password:'12345678'}});
    await first;
    """)
    data = json.loads(out)
    assert data["emptyError"] == "请输入新密码"
    assert data["shortError"] == "新密码至少 8 位（上游要求）"
    assert data["calls"] == 1, "pending 期间重复提交必须被拦下"
    assert data["beforeClose"] and data["afterClose"], "改密在飞时不能关弹窗"
    assert data["disabled"] and data["submitDisabled"]
    assert data["submitText"] == "修改中…"


def test_change_password_failure_keeps_input_and_recovery_password():
    """失败保留输入并完整展示救号信息；救号密码必须可复制且不被 toast 泄露。"""
    out = _run_js("""
    globalThis.window = globalThis;
    Object.defineProperty(globalThis, 'crypto', {value: globalThis.crypto, configurable: true, writable: true});
    window.crypto = {getRandomValues(bytes) { bytes.fill(66); return bytes; }};
    const recovery = 'XhRecovery<&123';
    let calls = 0;
    globalThis.api = async () => { calls++; throw new Error('密码已改为新值，但用新密码重登失败。请立刻保存新密码：' + recovery); };
    const toasts = [];
    globalThis.toast = msg => toasts.push(msg);
    raccoonChangePassword('u1');
    const input = document.getElementById('raccoon-change-password-input');
    input.value = 'XhRecovery<&123';
    await raccoonChangePasswordSubmit();
    const box = document.getElementById('raccoon-change-password-recovery');
    const recoveryPassword = document.getElementById('raccoon-change-password-recovery-password').textContent;
    const changedBeforeReopen = RACCOON_PASSWORD_CHANGED;
    const submit = document.getElementById('raccoon-change-password-submit');
    const regenerate = document.getElementById('raccoon-change-password-regenerate');
    // 上游已改密后，输入、换一个、确认和 Enter 都不能再发起请求。
    input.value = 'AnotherPassword123';
    _raccoonPasswordRegenerate(RACCOON_PASSWORD_FLOW);
    await raccoonChangePasswordSubmit();
    await input.listeners.keydown({key:'Enter', preventDefault(){}});
    closeModal();
    const closedAfterRecovery = globalThis.__CLOSED === 1;
    const clearedAfterClose = document.getElementById('modal-body').innerHTML === '';
    const callsBeforeReopen = calls;
    raccoonChangePassword('u1');
    await raccoonChangePasswordSubmit();
    console.log(JSON.stringify({
      calls: callsBeforeReopen,
      callsAfterReopen: calls,
      value: recoveryPassword,
      changedBeforeReopen,
      disabled: input.disabled,
      regenerateDisabled: regenerate.disabled,
      submitDisabled: submit.disabled,
      submitText: submit.textContent,
      closedAfterRecovery,
      clearedAfterClose,
      recoveryHidden: box.hidden,
      recovery: recoveryPassword,
      toasts,
    }));
    """)
    data = json.loads(out)
    assert data["value"] == "XhRecovery<&123", "锁定后不能改动原密码"
    assert data["changedBeforeReopen"] is True
    assert data["disabled"] and data["regenerateDisabled"] and data["submitDisabled"]
    assert data["submitText"] == "已改密"
    assert data["closedAfterRecovery"], "救号状态必须允许关闭弹窗"
    assert data["clearedAfterClose"], "关闭后清空一次性密码 DOM"
    assert not data["recoveryHidden"], "重登失败要单独突出新密码"
    assert data["recovery"] == "XhRecovery<&123"
    assert data["toasts"] == [], "密码和原始错误不能进 toast"
    assert data["calls"] == 1, "同一救号 flow 禁止二次提交"
    assert data["callsAfterReopen"] == 2, "关闭重开后应重置锁定，允许新的改密流程"


def test_change_password_success_escapes_once_only_result_and_clears_on_close():
    """一次性结果必须转义；关闭时清空 DOM，并恢复全局 closeModal。"""
    out = _run_js("""
    globalThis.window = globalThis;
    Object.defineProperty(globalThis, 'crypto', {value: globalThis.crypto, configurable: true, writable: true});
    window.crypto = {getRandomValues(bytes) { bytes.fill(67); return bytes; }};
    globalThis.api = async () => ({accounts: [],
      password_changed:{id:'u1', new_password:'<img src=x onerror=alert(1)>'}});
    globalThis.renderRaccoonPanel = () => {};
    const originalClose = globalThis.closeModal;
    raccoonChangePassword('u1');
    await raccoonChangePasswordSubmit();
    const body = document.getElementById('modal-body').innerHTML;
    const guardedBeforeClose = globalThis.closeModal !== originalClose;
    raccoonPasswordDone(RACCOON_PASSWORD_FLOW);
    console.log(JSON.stringify({body, guardedBeforeClose,
      cleared: document.getElementById('modal-body').innerHTML,
      closed: globalThis.__CLOSED,
      restoredAfterClose: globalThis.closeModal === originalClose}));
    """)
    data = json.loads(out)
    assert "<img src=x onerror=alert(1)>" not in data["body"], "结果不能作为 HTML 注入"
    assert "&lt;img src=x onerror=alert(1)&gt;" in data["body"]
    assert data["guardedBeforeClose"], "结果展示期间仍要保留守卫，关闭时才清 DOM"
    assert data["cleared"] == "", "关闭后不能把一次性密码留在 DOM"
    assert data["closed"] == 1
    assert data["restoredAfterClose"], "关闭后必须还原全局 closeModal"


def test_move_redraws_with_fresh_quota_snapshot():
    """点 ▼ 后卡片必须按**新**额度快照重绘，而不是只弹 toast。

    2026-12-14 实报：卡片顺序来自额度快照（「小浣熊 #N」），raccoon 原来只
    更新账号快照就重绘——画出来还是旧顺序，用户必须刷新才看到变化。这里锁住
    「响应里的 quota 先进 BENEFITS，再调用 renderRaccoonPanel」这条顺序。
    """
    # 桩必须在 body 里赋值（与面板代码同一个 eval 作用域）：这个文件把多份
    # 静态 JS 拼成一段脚本跑，别处 globalThis.toast = ... 改不动函数里的 toast。
    body = _run_js("""
const D = [['id2', 'acct2'], ['id3', 'acct3'], ['id1', 'acct1']];   // 后端把 id1 挪到 #3
globalThis.api = async () => ({
  enabled: true,
  accounts: D.map(([id, name], i) => ({index: i + 1, id, name, cooling: []})),
  quota: {id: 'raccoon', quota: {supported: true, items: D.map((_, i) => ({
    label: `小浣熊 #${i + 1} · 每日积分剩余`, remaining: i + 1}))}},
});
// 顺序要紧：面板渲染读 BENEFITS（loading/load_error 时走 loading 卡直接 return），
// 所以先把快照桩好再渲染。
BENEFITS = {providers: [{id: 'raccoon', quota: {supported: false}}]};
RACCOON_ACCTS = [1, 2, 3].map(n => ({index: n, id: 'id' + n, name: 'acct' + n, cooling: []}));
// 观测「重绘那一刻读到什么」：只给面板源码里的 renderRaccoonPanel 赋值。
// 写成 globalThis.renderRaccoonPanel = ... 盖不住它——move 里调的是源码作用域
// 里那个函数声明（踩过）。
let RENDERED = null;
globalThis.__rendered = () => RENDERED;
renderRaccoonPanel = () => {
  RENDERED = BENEFITS.providers.find(x => x.id === 'raccoon').quota.items.map(i => i.label);
};
await raccoonMoveAccount(1, 1, 'id1', false);   // #1 下移 → id2,id1,id3
console.log(JSON.stringify({rendered: globalThis.__rendered(),
                            snap: RACCOON_ACCTS.map(a => a.id)}));
""", accts=None)
    data = json.loads(body.strip().splitlines()[-1])
    assert data["snap"] == ["id2", "id3", "id1"], "本地账号快照同步成响应"
    assert data["rendered"] and data["rendered"][2].startswith("小浣熊 #3"), \
        f"重绘时读到的必须是响应带回的新额度快照: {data['rendered']}"


def test_move_uses_snapshot_position_not_stale_button_index():
    """按快照里的真实位次挪，不按按钮上那个可能过期的 idx。"""
    body = _run_js("""
globalThis.__ORDER = null;
globalThis.api = async (path, opts) => {
  globalThis.__ORDER = JSON.parse(opts.body);
  return {enabled: true, accounts: RACCOON_ACCTS};
};
globalThis.renderRaccoonPanel = () => {};
// 按钮还是按旧顺序（id1 在 #1）画的：点 ▲ 应挪到 #2（2,1,3），不是 no-op
await raccoonMoveAccount(1, -1, 'id1', false);
console.log(JSON.stringify({order: globalThis.__ORDER}));
""", accts=[rcA(2), rcA(3), rcA(1)])
    data = json.loads(body.strip().splitlines()[-1])
    assert data["order"]["ids"] == ["id2", "id1", "id3"], \
        "位次以快照为准：id1 在 #3，上移一格 → #2"


def test_move_ignored_while_previous_move_in_flight():
    """重排请求在飞时再点（面板还没重绘）不能拿旧顺序再提交一次。"""
    body = _run_js("""
let CALLS = 0;
let release;
const gate = new Promise(r => { release = r; });
globalThis.api = async () => {
  CALLS++;
  await gate;
  return {enabled: true, accounts: RACCOON_ACCTS};
};
globalThis.renderRaccoonPanel = () => {};
const first = raccoonMoveAccount(3, -1, 'id3', false);
await new Promise(r => setImmediate(r));   // 让第一发真正发出去
await raccoonMoveAccount(1, 1, 'id1', false);   // 在飞：应被挡掉
release();
await first;
console.log(JSON.stringify({calls: CALLS}));
""", accts=[rcA(1), rcA(2), rcA(3)])
    data = json.loads(body.strip().splitlines()[-1])
    assert data["calls"] == 1, "在飞期间的点按要被挡住"
