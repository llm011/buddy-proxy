// ---- 书生·端砚：逐账号额度与管理 ----
const INKSTONE_STATE = {accts: null, logging: false};
let INKSTONE_MOVING = false;

function renderInkstonePanel() {
  const panel = document.getElementById('inkstone-panel');
  if (!panel) return;
  const provider = (BENEFITS.providers || []).find(p => p.id === 'inkstone' && !p.disabled);
  if (!provider) { panel.innerHTML = ''; return; }
  const items = (provider.quota && provider.quota.supported && provider.quota.items) || [];
  const accts = INKSTONE_STATE.accts || [];
  const count = Math.max(accts.length, ...items.map(it => {
    const m = String(it.label || '').match(/^Inkstone #(\d+)/);
    return m ? Number(m[1]) : 0;
  }), 0);
  const groups = new Map();
  for (let i = 1; i <= count; i++) groups.set(i, []);
  for (const it of items) {
    const parts = String(it.label || '').split(' · ');
    const m = parts[0].match(/^Inkstone #(\d+)$/);
    const idx = m ? Number(m[1]) : 1;
    if (!groups.has(idx)) groups.set(idx, []);
    groups.get(idx).push({...it, label: parts.length >= 3 ? parts.slice(2).join(' · ') : it.label});
  }
  const cards = [...groups.entries()].sort((a, b) => a[0] - b[0]).map(([idx, its]) => {
    const acct = accts.find(a => a.index === idx);
    const name = acct ? acct.label : (its[0] ? String(its[0].label).split(' · ')[0] : `账号 #${idx}`);
    const buttons = acct
      ? '<button class="ghost" onclick="inkstoneBrowserLogin()">登录</button>' +
        acctRenameButton('inkstone', acct) + acctMoveButtons('inkstone', idx, count, acct.id) +
        acctDeleteButton('inkstone', acct, '本地保存的登录快照会一并删除')
      : '';
    return `<div class="pat-pkg"><span class="pat-pkg-name">${esc(name)}</span>
      ${its.length ? quotaItemsHtml(its, 'inkstone:' + idx) : '<div class="muted">暂无额度数据</div>'}
      ${acctToolbar('inkstone', {acct, buttons: buttons + `<button class="ghost" onclick="openInkstoneUsageLogs('${acct ? acct.id : ''}')">📜 明细</button>`})}</div>`;
  }).join('');
  // 有账号卡时保持展开：查询失败不是额度为零，失败原因要在卡里直接可见。
  const fold = quotaProviderFold(count ? null : 'empty', 'inkstone');
  panel.innerHTML = `<div class="chart-card" style="margin-top:14px"><div class="pat-head">
    <span class="name">书生·端砚</span><span class="tag">多账号 · 自动切换</span>${fold.badge}
    <span class="pat-head-mid">${quotaAccountTotal(groups, false)}<span class="muted">${count} 个账号</span></span>
    <span class="pat-head-actions">${fold.toggle}${providerLoadBalanceToggle('inkstone', count > 1)}
      ${providerRefreshButton('inkstone')}<button class="ghost" ${INKSTONE_STATE.logging ? 'disabled' : ''} onclick="inkstoneBrowserLogin()">${INKSTONE_STATE.logging ? '等待浏览器登录…' : '浏览器登录'}</button><button class="ghost" onclick="inkstoneImportAccounts()">从客户端导入</button></span>
    </div>${fold.bodyStart}${INKSTONE_STATE.logging ? '<div class="muted" style="padding:8px 0">请在 Chrome 官方页面完成登录和验证码，最长等待 10 分钟。</div>' : ''}${cards ? `<div class="pat-quota-grid">${cards}</div>` : '<div class="empty">还没有账号，请点击“浏览器登录”</div>'}${fold.bodyEnd}</div>`;
  loadInkstoneAccounts();
}

function loadInkstoneAccounts() {
  return acctLoad({pid: 'inkstone', render: renderInkstonePanel,
    fill: renderInkstonePanel}, INKSTONE_STATE);
}

async function inkstoneBrowserLogin() {
  if (INKSTONE_STATE.logging) return;
  INKSTONE_STATE.logging = true;
  renderInkstonePanel();
  toast('已打开本机浏览器，请完成端砚登录和验证码');
  try {
    const r = await api('/ui/api/inkstone/accounts/login', {method: 'POST', body: '{}'});
    INKSTONE_STATE.accts = r.accounts || [];
    toast(`✓ 已登录 ${r.account.label}，当前共 ${INKSTONE_STATE.accts.length} 个端砚账号`);
    refreshAll();
  } catch (e) { toast('登录失败: ' + e.message, true); }
  finally { INKSTONE_STATE.logging = false; renderInkstonePanel(); }
}

async function inkstoneImportAccounts() {
  try {
    const r = await api('/ui/api/inkstone/accounts/import', {method: 'POST', body: '{}'});
    INKSTONE_STATE.accts = r.accounts || [];
    toast(`已导入，当前共 ${INKSTONE_STATE.accts.length} 个端砚账号`);
    refreshAll();
  } catch (e) { toast('导入失败: ' + e.message, true); }
}

async function inkstoneMoveAccount(idx, delta, id, pin) {
  if (INKSTONE_MOVING) return;
  INKSTONE_MOVING = true;
  try {
    const ids = (INKSTONE_STATE.accts || []).map(a => a.id);
    const from = ids.indexOf(id), to = pin ? 0 : from + delta;
    if (from < 0 || to < 0 || to >= ids.length) return;
    ids.splice(to, 0, ids.splice(from, 1)[0]);
    await api('/ui/api/inkstone/accounts/order', {method: 'POST', body: JSON.stringify({ids})});
    toast('顺位已更新');
    refreshAll();
  } catch (e) { toast('调整失败: ' + e.message, true); }
  finally { INKSTONE_MOVING = false; }
}

async function inkstoneDeleteAccount(id) {
  if (INKSTONE_MOVING) return;
  const a = (INKSTONE_STATE.accts || []).find(x => x.id === id);
  if (!(await confirmAccountDelete({title: '删除端砚账号', name: a ? a.label : id,
    extra: '只删除 buddy 保存的登录快照，不影响官方客户端。删除后不会自动从客户端复活。'}))) return;
  INKSTONE_MOVING = true;
  try {
    await api('/ui/api/inkstone/accounts/delete', {method: 'POST', body: JSON.stringify({id})});
    toast('账号已删除');
    refreshAll();
  } catch (e) { toast('删除失败: ' + e.message, true); }
  finally { INKSTONE_MOVING = false; ACCT_CONFIRM_OPEN = false; }
}

// ---- INKSTONE（书生·端砚）官方积分明细弹窗 ----
//
// 面板按账号分组，每卡有双窗口额度、改名、顺位、删除和该账号的官方明细。
//
// 数据来自 /ui/api/inkstone/usage-logs，上游是
// `GET /api/tokenplan/v1/credits/transactions`。
//
// ## 这个接口差点被漏掉
//
// 不带日期参数时它回 **400 `field "start_date" is not set`**，不是 404。所以
// 按路径猜一圈（/credits/records、/credits/usage、/credits/ledger…
// 全是 404）时很容易得出「端砚没有流水接口」的结论——一开始就漏了。
// `start_date` / `end_date` **都必填**。
//
// ## 单据粒度和 loomy 不一样
//
// loomy 一笔 = 一次模型调用（带 balanceBefore→After）。端砚一笔可能是
// **多次请求的按天汇总**：实测 `request_count=23` 配 `credit_delta=-0.023`。
// 所以不能把「笔均消耗」当成「单次调用单价」，表格里必须把 request_count
// 摆出来，否则用户会算错。
//
// 复用 benefits_usage_logs.js 的弹窗骨架（#modal-body / #modal-foot /
// closeModal / api / esc），但状态独立——那套按 USAGE_LOGS_CFG 表驱动，
// 塞进来会把端砚混进「官方消耗明细」通用表。

let INKSTONE_LOG_KIND = 'all';   // 'all' 全部 / 'consume' 只消费 / 'platform_grant' 只发放
let IUL = null;                  // 当前弹窗状态；null = 没打开

const INKSTONE_KIND_TABS = [
  ['all', '全部'],
  ['consume', '消费'],
  ['platform_grant', '平台发放'],
];

function resetInkstoneUsageLogs() {
  // 与 resetUsageLogs 同理：关闭后仍有在途请求时必须让响应失效，
  // 否则它会覆盖随后打开的其它弹窗。
  if (IUL) IUL.seq += 1;
  IUL = null;
}

// 视图切换放**正文顶部**而不是底栏：620px 弹窗底栏还要放翻页、总数和关闭，
// 塞进去会溢出（loomy 那边实测把「逐笔流水」裁成「流水」）。
function _inkstoneKindTabs() {
  const mk = (v, label) => {
    const on = INKSTONE_LOG_KIND === v;
    return `<button class="${on ? 'primary' : 'ghost'}" ` +
      `onclick="inkstoneLogsSwitch('${v}')">${label}</button>`;
  };
  return `<div style="display:flex;gap:8px;margin-bottom:10px;align-items:center">` +
    INKSTONE_KIND_TABS.map(([v, label]) => mk(v, label)).join('') +
    `<span class="muted" style="margin-left:auto;font-size:11.5px">` +
    `近 ${IUL ? IUL.days : 30} 天</span></div>`;
}

async function openInkstoneUsageLogs(accountId) {
  const acct = (INKSTONE_STATE.accts || []).find(a => a.id === accountId);
  IUL = {page: 1, pageSize: 30, total: 0, days: 30, fetching: false,
         accountId: accountId || '', seq: (IUL ? IUL.seq : 0) + 1};
  document.getElementById('modal-title').textContent =
    `书生·端砚 积分明细${acct ? ` · ${acct.label}` : ''}`;
  document.getElementById('modal-body').innerHTML =
    '<span class="spin"></span>拉取端砚积分流水…';
  setModalFoot('');
  document.getElementById('overlay').classList.add('show');
  await inkstoneLogsFetch();
}

function inkstoneLogsSwitch(kind) {
  if (!IUL || kind === INKSTONE_LOG_KIND) return;
  INKSTONE_LOG_KIND = kind;
  IUL.page = 1;
  IUL.total = 0;
  IUL.seq += 1;
  inkstoneLogsFetch();
}

async function inkstoneLogsGo(page) {
  if (!IUL || IUL.fetching || page === IUL.page) return;
  IUL.page = page;
  await inkstoneLogsFetch();
}

async function inkstoneLogsFetch() {
  if (!IUL || IUL.fetching) return;
  IUL.fetching = true;
  const seq = IUL.seq;
  const body = document.getElementById('modal-body');
  const foot = document.getElementById('modal-foot');
  try {
    body.innerHTML = '<span class="spin"></span>拉取中…';
    const r = await api(`/ui/api/inkstone/usage-logs?kind=${encodeURIComponent(INKSTONE_LOG_KIND)}` +
      `&page=${IUL.page}&page_size=${IUL.pageSize}&days=${IUL.days}&id=${encodeURIComponent(IUL.accountId)}`);
    if (!IUL || seq !== IUL.seq) return;   // 已切视图 / 已关闭
    if (r.error) {
      body.innerHTML = _inkstoneKindTabs() +
        `<pre class="view" style="color:#ffb3b3">拉取失败：${esc(r.error)}</pre>`;
      foot.innerHTML = '<button onclick="closeModal()">关闭</button>';
      return;
    }
    IUL.total = r.total || 0;
    _inkstoneRenderRows(r.rows || [], r.start_date, r.end_date);
    _inkstonePager();
  } catch (e) {
    if (IUL && seq === IUL.seq) {
      body.innerHTML = _inkstoneKindTabs() +
        `<pre class="view" style="color:#ffb3b3">${esc(e.message || String(e))}</pre>`;
      foot.innerHTML = '<button onclick="closeModal()">关闭</button>';
    }
  } finally {
    if (IUL && seq === IUL.seq) IUL.fetching = false;
  }
}

function _inkstoneTime(ts, raw) {
  // occurred_ts 解析不出来时退回上游原始字符串——比显示「—」有用，
  // 至少用户知道那是哪一天。
  if (!ts) return raw || '—';
  const pad = n => String(n).padStart(2, '0');
  const d = new Date(ts * 1000);
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
    `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function _inkstoneTimeTip(ts, raw) {
  if (!ts) return raw || '';
  const pad = n => String(n).padStart(2, '0');
  const d = new Date(ts * 1000);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
    `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

// 收支用正负号 + 颜色区分。上游 credit_delta 是**带符号字符串**，正数是发放
// （+10000.000），负数是消费（-0.217）；只显示绝对值会让「怎么还涨了」出现。
function _inkstoneCredit(r) {
  const n = Number(r.delta);
  if (!isFinite(n)) return '—';
  const positive = n > 0;
  const shown = Math.abs(n) < 0.001 && n !== 0 ? n.toFixed(4) : Math.abs(n);
  return `<span class="${positive ? 'ok' : ''}">` +
    `${positive ? '+' : (n < 0 ? '-' : '')}${shown}</span>`;
}

function _inkstoneRenderRows(rows, startDate, endDate) {
  const body = document.getElementById('modal-body');
  const range = (startDate && endDate)
    ? `<div class="muted" style="font-size:11.5px;margin-bottom:8px">` +
      `统计区间 ${esc(startDate)} ~ ${esc(endDate)}</div>` : '';
  if (!rows.length) {
    body.innerHTML = _inkstoneKindTabs() + range +
      '<div class="empty" style="padding:24px 0">这个区间没有积分流水</div>';
    return;
  }
  const trs = rows.map(r => {
    const tip = _inkstoneTimeTip(r.occurred_ts, r.occurred_at);
    // 模型列：消费行有 model；发放行没有模型，显示包名/备注
    const who = r.model
      ? `<span class="mono">${esc(r.model)}</span>`
      : `<span class="muted">${esc(r.package_id || '—')}</span>`;
    // request_count 必须摆出来：一笔 = 多次请求的日汇总，不给这个数
    // 用户会把「笔均消耗」当成「单次调用单价」，算出来差几十倍。
    const reqs = r.request_count > 0
      ? `<span class="muted">${r.request_count} 次</span>` : '<span class="muted">—</span>';
    const kindCls = r.kind === 'consume' ? '' : 'tag';
    return `<tr>
      <td class="mono muted"${tip ? ` title="${esc(tip)}"` : ''}>${_inkstoneTime(r.occurred_ts, r.occurred_at)}</td>
      <td><span class="${kindCls}" style="${r.kind === 'consume' ? '' : 'opacity:.85'}">${esc(r.kind_name || r.kind || '—')}</span></td>
      <td>${who}</td>
      <td class="muted">${esc(r.remark || '—')}</td>
      <td class="num mono">${reqs}</td>
      <td class="num mono">${_inkstoneCredit(r)}</td>
    </tr>`;
  }).join('');
  body.innerHTML = _inkstoneKindTabs() + range +
    `<table class="trae-logs"><thead><tr>` +
    `<th class="mono muted">时间</th><th>类型</th><th>模型</th><th>说明</th>` +
    `<th class="num">请求数</th><th class="num">积分</th>` +
    `</tr></thead><tbody>${trs}</tbody></table>`;
}

function _inkstonePager() {
  const foot = document.getElementById('modal-foot');
  const close = '<button onclick="closeModal()">关闭</button>';
  const pages = Math.max(1, Math.ceil((IUL.total || 0) / IUL.pageSize));
  if (!IUL.total) { foot.innerHTML = close; return; }
  const p = IUL.page;
  const nav = (label, page, disabled) =>
    `<button class="ghost" ${disabled ? 'disabled' : ''} onclick="inkstoneLogsGo(${page})">${label}</button>`;
  const nums = [];
  const span = s => { if (s >= 1 && s <= pages && nums.indexOf(s) < 0) nums.push(s); };
  [1, 2, pages - 1, pages, p - 1, p, p + 1].forEach(span);
  nums.sort((a, b) => a - b);
  const pageHtml = nums.map((n, i) =>
    (i && nums[i] - nums[i - 1] > 1 ? '<span class="muted">…</span>' : '') +
    `<button class="${n === p ? 'primary' : 'ghost'}" onclick="inkstoneLogsGo(${n})">${n}</button>`
  ).join('');
  foot.innerHTML = nav('‹ 上一页', p - 1, p <= 1) +
    `<span class="muted" style="margin:0 6px">${pageHtml}</span>` +
    nav('下一页 ›', p + 1, p >= pages) +
    `<span class="muted" style="margin-left:auto">共 ${IUL.total} 条 · 第 ${p}/${pages} 页</span>` +
    close;
}
