async function runTest(provider, model) {
  const overlay = document.getElementById('overlay');
  document.getElementById('modal-title').textContent = `测试 ${provider ? provider + '/' : ''}${model}`;
  // 测试弹窗自己带「账号下拉 + 重新测试」：初态是等待（拉账号列表 + 发第一次请求），
  // 拿到结果后改画结果卡片，底部放账号选择和重测按钮。状态都收在 RUN_TEST 里。
  setModalFoot('');  // 这个弹窗只有固定的「关闭」；不清空会残留上一个弹窗的按钮
  overlay.classList.add('show', 'modal-no-dismiss');  // 误碰遮罩不关：测试请求在飞，关掉会丢结果
  RUN_TEST = { provider: provider || '', model: model || '', accountId: '', accounts: [], busy: true, pending: true };
  renderRunTestWait('发送 "hi" 到上游，等待回复…（最长 120s）');
  const accounts = await loadRunTestAccounts(provider, model);
  // 账号列表回来时弹窗已被关掉/重开成别的模型：这条迟到的结果作废，
  // 别拿旧列表去画新弹窗的底部。
  if (!RUN_TEST.pending) return;
  RUN_TEST.accounts = accounts;
  RUN_TEST.pending = false;
  await doRunTest();
}

// 弹窗的当前上下文：provider/model + 账号下拉的当前值 + 候选账号。
// 仅「模型测试」弹窗用；关掉/重开时整体重置，不会串到别的弹窗。
let RUN_TEST = { provider: '', model: '', accountId: '', accounts: [], busy: false, pending: false };

async function loadRunTestAccounts(provider, model) {
  // 候选账号只读本地快照，失败不影响测试本身：没有列表就只剩「自动选择」。
  try {
    const qs = new URLSearchParams();
    if (provider) qs.set('provider', provider);
    if (model) qs.set('model', model);
    const r = await api('/ui/api/test/accounts?' + qs.toString());
    return Array.isArray(r.accounts) ? r.accounts : [];
  } catch (e) {
    console.warn('模型测试：读候选账号失败', e);
    return [];
  }
}

// 等待态：只有一句提示，底部留「账号下拉 + 重新测试」——下拉在账号列表回来后才画。
function renderRunTestWait(text) {
  document.getElementById('modal-body').innerHTML =
    `<span class="spin"></span>${esc(text)}`;
  renderRunTestFoot();
}

// 底部：左「账号」下拉，右「重新测试」。测试在飞时两者都禁用，
// 防重复点击（每次都真发上游、真计费）。
function renderRunTestFoot() {
  const cur = RUN_TEST.accountId;
  const opts = ['<option value="">自动选择</option>'].concat((RUN_TEST.accounts || []).map(a => {
    const label = a.disabled ? `${a.display}（${a.reason || '不可用'}）` : a.display;
    const sel = String(a.id) === String(cur) ? ' selected' : '';
    return `<option value="${esc(a.id)}"${sel}${a.disabled ? ' disabled' : ''}>${esc(label)}</option>`;
  }));
  // 候选列表为空（单账号通道/接口失败）时仍给一个「自动选择」，但置灰下拉——
  // 不画一个点了没反应的假控件。
  const hasList = RUN_TEST.accounts && RUN_TEST.accounts.length;
  const select = hasList
    ? `<select id="run-test-account" onchange="onRunTestAccountChange(this.value)"${RUN_TEST.busy ? ' disabled' : ''}>${opts.join('')}</select>`
    : '<select id="run-test-account" disabled title="该通道没有可选账号"><option value="">自动选择</option></select>';
  // 账号选择放在底部最左（flex 靠右的那些按钮才不会把它挤到换行），
  // 样式全靠既有表单控件规则（style.css 的 select），不加新 class。
  setModalFoot(
    `<span style="margin-right:auto;display:inline-flex;align-items:center;gap:6px">
       <label for="run-test-account" style="color:var(--muted);font-size:12.5px">账号</label>${select}
     </span>` +
    `<button class="primary" id="run-test-again" onclick="doRunTest()"${RUN_TEST.busy ? ' disabled' : ''}>重新测试</button>`
  );
}

function onRunTestAccountChange(value) {
  RUN_TEST.accountId = value || '';
  renderRunTestFoot();
}

async function doRunTest() {
  if (!RUN_TEST || RUN_TEST.busy) return;
  const { provider, model } = RUN_TEST;
  RUN_TEST.busy = true;
  renderRunTestWait('发送 "hi" 到上游，等待回复…（最长 120s）');
  let r;
  try {
    const payload = { provider, model };
    if (RUN_TEST.accountId) payload.account_id = RUN_TEST.accountId;
    r = await api('/ui/api/test', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload)});
  } catch (e) {
    RUN_TEST.busy = false;
    document.getElementById('modal-body').innerHTML =
      `<pre class="view" style="color:#ffb3b3">${esc(e.message)}</pre>`;
    renderRunTestFoot();
    return;
  }
  RUN_TEST.busy = false;
  const u = r.usage || {};
  const replyProvider = String(r.provider || provider || '');
  const replyModel = String(r.model || model || '');
  const replyTarget = replyProvider && !replyModel.startsWith(replyProvider + '/')
    ? `${replyProvider}/${replyModel}` : replyModel;
  // 「所用账号」：后端给了实际用了哪个号（脱敏：昵称 · 尾号）就显示；
  // 拿不到（单账号通道/没埋点）就直接说「自动选择」，不猜、不编。
  const accountText = r.account || (r.account_auto ? '自动选择' : '—');
  document.getElementById('modal-body').innerHTML = r.ok ? `
    <div class="kv">
      <span class="k">结果</span><span style="color:var(--ok)">✓ 成功</span>
      <span class="k">耗时</span><span class="mono">${fmtMs(r.latency_ms)}</span>
      <span class="k">回复模型</span><span class="mono">${esc(replyTarget)}</span>
      <span class="k">所用账号</span><span class="mono">${esc(accountText)}</span>
      <span class="k">Tokens</span><span class="mono">${u.prompt_tokens ?? '—'} + ${u.completion_tokens ?? '—'}</span>
      <span class="k">finish</span><span class="mono">${esc(r.finish_reason || '—')}</span>
    </div>
    <pre class="view">${esc(r.content)}</pre>` : `
    <div class="kv">
      <span class="k">结果</span><span style="color:var(--err)">✗ 失败</span>
      <span class="k">耗时</span><span class="mono">${fmtMs(r.latency_ms)}</span>
      <span class="k">状态</span><span class="mono">${r.status || '—'}</span>
      <span class="k">所用账号</span><span class="mono">${esc(accountText)}</span>
    </div>
    <pre class="view" style="color:#ffb3b3">${esc(r.error || '未知错误')}</pre>`;
  renderRunTestFoot();
  refreshAll();
}

// 弹窗底部按钮槽。各弹窗自己带「取消/保存」，写进这里而不是 body 末尾，
// 否则会和骨架里固定的「关闭」并排出现两个含义重叠的按钮。
function setModalFoot(html) {
  const foot = document.getElementById('modal-foot');
  if (foot) foot.innerHTML = html || '<button class="ghost" onclick="closeModal()">关闭</button>';
}

function closeModal() {
  RUN_TEST = { provider: '', model: '', accountId: '', accounts: [], busy: false, pending: false };
  if (typeof resetUsageLogs === 'function') resetUsageLogs();
  if (typeof resetLoomyUsageLogs === 'function') resetLoomyUsageLogs();
  // modal-no-dismiss 必须一起清：忘了清的话，关掉明细弹窗后下一个普通弹窗
  // 会继承「点遮罩不关」的行为，用户会觉得坏了。
  document.getElementById('overlay').classList.remove('show', 'modal-no-dismiss');
  setModalFoot('');  // 复位：下次直接打开「测试」弹窗时不会看到上个弹窗的按钮
}
document.getElementById('overlay').addEventListener('click', e => {
  if (e.target !== e.currentTarget) return;
  // 官方明细类弹窗不靠点遮罩关：里面是翻页数据，用户挪鼠标去选文字/滚动时
  // 很容易点到旁边一片空白，一关就得重开重翻。这几个弹窗只用右上角 × 或 Esc。
  if (document.getElementById('overlay').classList.contains('modal-no-dismiss')) return;
  closeModal();
});
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeModal(); });

// `#order/<模型键>` 是顺序页某张卡的锚点：页签取斜杠前的 `order`，键留给
// renderOrderPage 在卡片真画出来后定位（见 ORDER_PENDING_FOCUS）。不拆的话
// 整串当页签名查不到，会静默落回总览页。
const initAnchorKey = orderAnchorFromHash(location.hash);
let initTab = initAnchorKey !== null ? 'order' : location.hash.replace('#', '');
try { initTab = initTab || localStorage.getItem('bp-tab') || ''; } catch (e) {}
if (initAnchorKey !== null) { ORDER_OPEN.add(initAnchorKey); ORDER_PENDING_FOCUS = initAnchorKey; }
switchTab(initTab);
if (initAnchorKey !== null) {
  // switchTab 会把 hash 重置成 `#order`，写回去刷新才还能定位
  try { history.replaceState(null, '', location.pathname + location.search + orderAnchorHash(initAnchorKey)); } catch (e) {}
}

// 模型行「…」菜单：点菜单项、点外面、按 Esc 都收起。原生 <details> 自己不会
// 因为点了别处而关，不收的话两行的菜单会叠在一起。
function closeRowMenus(except) {
  document.querySelectorAll('details.row-more[open]').forEach(d => { if (d !== except) d.removeAttribute('open'); });
}
document.addEventListener('click', e => {
  const d = e.target.closest && e.target.closest('details.row-more');
  closeRowMenus(d || null);
  // 点的是菜单里的按钮：动作已触发，菜单也收起
  if (d && e.target.closest('.row-more-menu button')) d.removeAttribute('open');
});
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeRowMenus(null); });
// 负载均衡开关状态先取一次再首屏渲染：额度卡标题行的 toggle 直接读
// LOAD_BALANCE_ON，后到会让第一帧画成「全关」再跳出勾选（自动轮询还会
// 冲掉这个抖动）。失败不阻塞首屏——loadLoadBalanceState 自己吞异常。
loadLoadBalanceState().finally(() => loadAll());

// 日志需要较快看到新请求；额度/签到涉及上游查询，只在对应页每 60s 静默更新。
// 两套倒计时彼此独立，手动刷新只重置当前页，避免刚刷完又紧跟一次轮询。
const LOG_REFRESH_SEC = 5;
const QUIET_REFRESH_SEC = 60;
const AUTO_REFRESH_SEC = LOG_REFRESH_SEC;
let refreshCountdown = AUTO_REFRESH_SEC;
let quietRefreshCountdown = QUIET_REFRESH_SEC;
function updateRefreshCountdownLabel() {
  const btn = document.getElementById('global-refresh');
  if (btn) btn.textContent = `↻ 刷新 (${refreshCountdown}s)`;
}
const globalRefreshBtn = document.getElementById('global-refresh');
if (globalRefreshBtn) {
  globalRefreshBtn.addEventListener('click', () => {
    refreshCountdown = AUTO_REFRESH_SEC;
    updateRefreshCountdownLabel();
  });
}
updateRefreshCountdownLabel();
setInterval(() => {
  const tab = currentTab();
  if (tab === 'log') {
    refreshCountdown -= 1;
    if (refreshCountdown <= 0) {
      refreshCountdown = LOG_REFRESH_SEC;
      loadAll(false, true);
    }
  } else {
    refreshCountdown = LOG_REFRESH_SEC;
  }
  if (tab === 'benefits' || tab === 'checkin') {
    quietRefreshCountdown -= 1;
    if (quietRefreshCountdown <= 0) {
      quietRefreshCountdown = QUIET_REFRESH_SEC;
      loadAll(false, true);
    }
  } else {
    quietRefreshCountdown = QUIET_REFRESH_SEC;
  }
  updateRefreshCountdownLabel();
}, 1000);
