// ---- 豆包工作（doubaowork）面板 ----
// 纯 HTTP 多模型渠道的账号池 + 额度（月度已用百分比 / 剩余积分）。
// 复用通用多账号额度面板模板（benefits_accounts.js）：.pat-head / .pat-quota-grid /
// .pat-pkg / acctToolbar（✎ 改名 / ▲▼ 顺位 / 📌 置顶 / ⏸ 下线 / ✕ 删除）/
// confirmAccountDelete / acctRenamePrompt / acctMove / acctDelete。
// 账号接口：/ui/api/doubaowork/accounts（GET）、.../import-local（默认 {cdp:false}，
// 不碰 CDP/9223）、.../import（手工粘贴 cookie 串）、.../delete、.../order、.../rename、
// .../refresh-nicknames。聊天全程纯 HTTP，不需要浏览器。

let DBW_ACCTS = null;   // 最近一次账号池快照（不含 cookie）
let DBW_BUSY = false;   // 账号操作在途锁
let DBW_MOVING = false; // 顺位调整在途锁
let DBW_CREDITS = null; // 最近一次逐账号积分快照（/ui/api/doubaowork/credits）

// 积分快照里每个 uid 的余额/变动按 uid 索引（列表接口返回数组）。
function dbwCreditFor(uid) {
  if (!DBW_CREDITS || !Array.isArray(DBW_CREDITS.accounts)) return null;
  return DBW_CREDITS.accounts.find(c => c.uid === uid) || null;
}

function dbwFmtTime(ts) {
  if (!ts) return '';
  try {
    const d = new Date(ts * 1000);
    const p = n => String(n).padStart(2, '0');
    return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  } catch (e) { return ''; }
}

function dbwFmtDate(ms) {
  if (!ms) return '';
  try {
    const d = new Date(ms);
    const p = n => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
  } catch (e) { return ''; }
}

function _dbw_acct_by_id(id) {
  return (DBW_ACCTS || []).find(a => a.id === id) || null;
}

/** 账号显示名：用户别名 > passport 官方昵称 > 「豆包工作 #尾号」。 */
function _dbw_acct_name(a, fallback) {
  if (a) return a.alias || a.nickname || a.name || a.label || ('豆包工作 #' + (a.id || '').slice(-6));
  return fallback || '';
}

/** 账号状态副标题（简洁）：可用/已失效原因/冷却中/会话剩余天数。 */
function _dbw_sub_html(a) {
  if (!a) return '';
  const bits = [];
  const manualOff = typeof DISABLED_ACCOUNTS !== 'undefined'
    && (DISABLED_ACCOUNTS || []).includes(`doubaowork:${a.id}`);
  if (manualOff) bits.push('<span style="color:var(--warn)">已临时下线</span>');
  if (a.status === 'disabled') {
    const why = a.reason || 'login_required';
    bits.push(`<span style="color:var(--err)">登录失效（${esc(why)}）</span>`);
  } else if (a.status === 'expired') {
    bits.push('<span style="color:var(--err)">会话已过期</span>');
  } else if (a.status === 'cooling') {
    bits.push(`<span style="color:var(--warn)">限流冷却中${a.reason ? `（${esc(a.reason)}）` : ''}</span>`);
  } else if (manualOff) {
    bits.push('<span style="color:var(--warn)">已临时下线（点击「恢复」重新参与转发）</span>');
  } else {
    bits.push('<span style="color:var(--ok)">✓ 可用</span>');
    if (a.days_left != null) bits.push(`会话还剩约 ${esc(a.days_left)} 天`);
  }
  if (a.has_device_cookie === false) bits.push('仅 sessionid（无设备 cookie）');
  return `<div class="muted" style="font-size:11px;margin:1px 0 6px" data-dbw-sub>`
    + bits.join(' · ') + `</div>`;
}

function _dbw_credit_text(c) {
  // 单账号卡片里的积分摘要：剩多少、最近变化、单次均耗。
  if (!c) return '';
  const bits = [];
  if (c.remaining != null) bits.push(`剩 ${Number(c.remaining).toLocaleString()} 积分`);
  else if (c.status === 'login_required') bits.push('登录失效，查不到积分');
  else if (c.subscription) bits.push('订阅额度按月度已用比例计，无绝对积分');
  if (c.last_delta != null) {
    const s = c.last_delta > 0 ? '+ ' + c.last_delta : String(c.last_delta);
    bits.push(`最近变动 ${s}`);
  }
  if (c.avg_per_call != null) bits.push(`估算单次约 ${c.avg_per_call}`);
  if (c.updated_at) bits.push(`更新于 ${dbwFmtTime(c.updated_at)}`);
  return bits.join(' · ');
}

function dbwCreditTable() {
  const cs = (DBW_CREDITS && DBW_CREDITS.accounts) || [];
  if (!cs.length) return '';
  const reqs = (DBW_CREDITS && DBW_CREDITS.recent_requests) || [];
  const deltaMap = new Map();
  for (const d of ((DBW_CREDITS && DBW_CREDITS.deltas) || [])) {
    if (!deltaMap.has(d.uid)) deltaMap.set(d.uid, []);
    if (deltaMap.get(d.uid).length < 5) deltaMap.get(d.uid).push(d);
  }
  const rows = cs.map(c => {
    const sub = c.subscription || {};
    const win = c.window || {};
    // 会员列带上到期时间（订阅版 …145003 有 end_time；免费体验没有）。
    const mem = ((sub.short_name || sub.product_name) || '—') + (sub.end_time ? ` · 至 ${dbwFmtDate(sub.end_time)}` : '');
    const winText = win.total_amount != null
      ? `${win.feature_group || '活动赠送额度'} ${win.used_amount || 0}/${win.total_amount}（${win.used_percent != null ? win.used_percent : '?'}%）`
      : '—';
    const ds = (deltaMap.get(c.uid) || []).map(d =>
      `<span class="mono" title="${esc(new Date(d.from_ts * 1000).toLocaleString())} → ${esc(new Date(d.to_ts * 1000).toLocaleString())}">${d.delta > 0 ? '+' : ''}${d.delta}</span>` +
      (d.calls ? ` <span class="muted">(${d.calls} 次调用)</span>` : '')).join('　');
    const shown = c.alias || c.nickname || c.name || ('豆包工作 #' + c.index);
    return `<tr>
      <td>${esc(shown)}<span class="muted"> #${esc(c.index)}</span></td>
      <td class="mono">${c.remaining != null ? `<b>${esc(Number(c.remaining).toLocaleString())}</b>` : '<span class="muted">—</span>'}</td>
      <td>${esc(mem)}</td>
      <td style="font-size:12px">${esc(winText)}</td>
      <td class="mono">${c.last_delta != null ? `<b>${c.last_delta > 0 ? '+' : ''}${esc(c.last_delta)}</b>` : '<span class="muted">—</span>'}</td>
      <td style="font-size:12px">${ds || '<span class="muted">—</span>'}</td>
      <td style="font-size:12px">${esc(dbwFmtTime(c.updated_at))}</td>
    </tr>`;
  }).join('');
  return `<div class="chart-card" style="margin-top:14px">
    <div class="pat-head">
      <span class="name">积分余额与扣减</span>
      <span class="pat-head-mid muted">按账号独立统计（每个账号用自己的 Cookie 查 overview） · 本次共 ${
        (DBW_CREDITS && DBW_CREDITS.total_remaining != null) ? esc(Number(DBW_CREDITS.total_remaining).toLocaleString()) : '—'
      } 积分 · 已记录 ${(DBW_CREDITS && DBW_CREDITS.request_count) || 0} 次对话</span>
      <span class="pat-head-actions">
        <button class="ghost" title="逐账号调上游 overview 刷新剩余积分" onclick="dbwRefreshCredits()">刷新积分</button>
      </span>
    </div>
    <table class="tbl" style="width:100%;font-size:13px">
      <thead><tr><th>账号</th><th>剩余积分</th><th>会员</th><th>额度窗口</th><th>最近变动</th><th>近几次变动（调用数）</th><th>更新时间</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>
    <div class="muted" style="font-size:11px;margin-top:6px">积分是各账号自有的（不是共享池）；每次「刷新积分」会把当前余额追加进本地历史，相邻两次余额差值与这段时间内的成功对话次数对应，得出「最近变动」与「估算单次消耗」（${
      esc((DBW_CREDITS && DBW_CREDITS.estimate_note) || '估算值，非上游逐次账单')
    }）。${
      reqs.length ? `最近对话：${esc(reqs.slice(0, 3).map(r => (r.model || '?') + '@' + dbwFmtTime(r.ts)).join('、'))}` : ''
    }</div>
  </div>`;
}

async function dbwRefreshCredits() {
  try {
    const r = await api('/ui/api/doubaowork/credits/refresh', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
    DBW_CREDITS = r;
    dbwToast('已刷新积分');
  } catch (e) {
    dbwToast(`刷新积分失败：${e && e.message ? e.message : e}`);
  } finally {
    if (typeof renderDoubaoWorkPanel === 'function') renderDoubaoWorkPanel();
  }
}

async function dbwLoadCredits() {
  try {
    DBW_CREDITS = await api('/ui/api/doubaowork/credits');
  } catch (e) {
    DBW_CREDITS = null;
  }
  if (typeof renderDoubaoWorkPanel === 'function') renderDoubaoWorkPanel();
}

function dbwToast(msg) { if (typeof toast === 'function') toast(msg); }

// ---- 账号加载 ----

let DBW_ACCTS_LAST_FETCH = 0;
function resetDbwAcctsShortCache() { DBW_ACCTS_LAST_FETCH = 0; }
async function loadDoubaoWorkAccounts(force) {
  if (!force && DBW_ACCTS && DBW_ACCTS.length
      && Date.now() - DBW_ACCTS_LAST_FETCH < 3000) return;
  return acctFetch('doubaowork', () => (async function() {
    DBW_ACCTS_LAST_FETCH = Date.now();
    try {
      const r = await api('/ui/api/doubaowork/accounts');
      if (!r.enabled) { DBW_ACCTS = []; return; }
      const list = r.accounts || [];
      if (JSON.stringify(list) === JSON.stringify(DBW_ACCTS)) return;  // 没变不动 DOM
      DBW_ACCTS = list;
      if (ACCT_NO_RERENDER) fillDoubaoWorkAccounts(list);
      else if (typeof renderDoubaoWorkPanel === 'function') renderDoubaoWorkPanel();
      syncQuotaFold();
    } catch (e) {
      // 静默：账号接口抖动不清面板，下轮 30s 自动重试
    }
  })());
}

/** 账号快照就地回填（静默重绘期间用，避免整卡重渲冲掉别处 DOM）。 */
function fillDoubaoWorkAccounts(accts) {
  for (const a of accts) {
    const el = document.querySelector(`#doubaowork-panel [data-dbw-idx="${a.index}"]`);
    if (!el) continue;
    el.textContent = _dbw_acct_name(a, a.id);
    if (el.nextElementSibling && el.nextElementSibling.hasAttribute('data-dbw-sub')) {
      el.nextElementSibling.remove();
    }
    const sub = _dbw_sub_html(a);
    if (sub) el.insertAdjacentHTML('afterend', sub);
  }
}

// 兼容旧名（其它文件/测试可能仍调 dbwRefreshAccounts）。
async function dbwRefreshAccounts() {
  await loadDoubaoWorkAccounts();
}

// ---- 账号写操作（顺位 / 删除 / 改名 / 刷新昵称 / 导入）----

/** ▲▼ / 📌 置顶：提交完整 id 顺序到 /accounts/order，持久化顺位。 */
async function doubaoworkMoveAccount(idx, delta, id, pin) {
  if (DBW_MOVING) return;
  DBW_MOVING = true;
  try {
    if (!DBW_ACCTS || !DBW_ACCTS.length) {
      const r0 = await api('/ui/api/doubaowork/accounts');
      DBW_ACCTS = r0.accounts || [];
    }
    const plan = acctMovePlan(DBW_ACCTS, idx, delta, id, pin, false);
    if (!plan) return;
    const r = await api('/ui/api/doubaowork/accounts/order', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ids: plan.ids}),
    });
    DBW_ACCTS = r.accounts || [];
    const acctApply = typeof acctApplySnapshotAndRender === 'function'
      ? acctApplySnapshotAndRender : null;
    if (acctApply && r.quota) {
      acctApply(r.quota, () => renderDoubaoWorkPanel());
    } else if (typeof renderDoubaoWorkPanel === 'function') {
      renderDoubaoWorkPanel();
      if (typeof syncQuotaFold === 'function') syncQuotaFold();
    }
    dbwToast('顺位已更新');
  } catch (e) {
    dbwToast('调整失败：' + (e && e.message ? e.message : e));
  } finally {
    DBW_MOVING = false;
  }
}

/** 删除账号（标准确认弹窗 confirmAccountDelete，不用浏览器原生 confirm）。 */
async function doubaoworkDeleteAccount(id) {
  if (!id || DBW_BUSY) return;
  const a = _dbw_acct_by_id(id);
  const name = _dbw_acct_name(a, id.slice(-6));
  if (!(await confirmAccountDelete({
      title: '删除豆包工作账号',
      name,
      extra: '该账号的本地 Cookie 会一并移除，转发不再使用它。如果只是登录过期，重新从本机导入或粘贴 Cookie 即可恢复，不必删号。',
      yes: '删除该账号'}))) return;
  DBW_BUSY = true;
  try {
    const r = await api('/ui/api/doubaowork/accounts/delete', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({id}),
    });
    DBW_ACCTS = r.accounts || [];
    dbwToast(`已删除 ${name}`);
    if (r.quota && typeof acctApplySnapshotAndRender === 'function') {
      acctApplySnapshotAndRender(r.quota, () => renderDoubaoWorkPanel());
    } else if (typeof renderDoubaoWorkPanel === 'function') {
      renderDoubaoWorkPanel();
      if (typeof syncQuotaFold === 'function') syncQuotaFold();
    }
  } catch (e) {
    dbwToast(`删除失败：${e && e.message ? e.message : e}`);
  } finally {
    DBW_BUSY = false;
    ACCT_CONFIRM_OPEN = false;  // 确认时从 confirmAccountDelete 接手的锁，到这里才放
  }
}

/** 手动刷新昵称：对池内未失效/未过期账号并发重拉 passport 昵称。 */
async function doubaoworkRefreshNicknames() {
  if (DBW_BUSY) return;
  DBW_BUSY = true;
  try {
    const r = await api('/ui/api/doubaowork/accounts/refresh-nicknames', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}',
    });
    DBW_ACCTS = r.accounts || [];
    const upd = (r.updated || []).length;
    const failed = (r.failed || []).length;
    dbwToast(`已刷新昵称：更新 ${upd} 个${failed ? `，失败 ${failed} 个` : ''}`);
  } catch (e) {
    dbwToast(`刷新昵称失败：${e && e.message ? e.message : e}`);
  } finally {
    DBW_BUSY = false;
    if (typeof renderDoubaoWorkPanel === 'function') renderDoubaoWorkPanel();
    if (typeof syncQuotaFold === 'function') syncQuotaFold();
  }
}

async function dbwImportLocal() {
  if (DBW_BUSY) return;
  DBW_BUSY = true;
  try {
    const r = await api('/ui/api/doubaowork/accounts/import-local', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({cdp: false}),  // 纯 HTTP 渠道不碰 CDP/9223
    });
    DBW_ACCTS = (r.accounts || {}).accounts || [];
    dbwToast(`已导入/更新 ${r.imported || 0} / ${r.updated || 0} 个账号（尾号 ${(r.accounts || []).join(', ')}）`);
  } catch (e) {
    dbwToast(`导入失败：${e && e.message ? e.message : e}`);
  } finally {
    DBW_BUSY = false;
    if (typeof renderDoubaoWorkPanel === 'function') renderDoubaoWorkPanel();
  }
}

async function dbwImportCookie() {
  const cookie = (document.getElementById('dbw-cookie-input') || {}).value || '';
  if (!cookie.trim()) { dbwToast('请粘贴 Cookie 串（至少含 sessionid=...）'); return; }
  if (DBW_BUSY) return;
  DBW_BUSY = true;
  try {
    const r = await api('/ui/api/doubaowork/accounts/import', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({cookie: cookie.trim()}),
    });
    DBW_ACCTS = (r.accounts || {}).accounts || [];
    dbwToast(`已导入账号（尾号 ${String(r.uid || '').slice(-6)}${r.nickname ? ' · ' + r.nickname : ''}）`);
  } catch (e) {
    dbwToast(`导入失败：${e && e.message ? e.message : e}`);
  } finally {
    DBW_BUSY = false;
    if (typeof renderDoubaoWorkPanel === 'function') renderDoubaoWorkPanel();
  }
}

function dbwQuotaItems(quota) {
  // 复用通用 quota item 渲染（quotaItemsHtml 在所有面板里都有）
  if (!quota || !Array.isArray(quota.items) || !quota.items.length) return '';
  return quotaItemsHtml(quota.items, 'doubaowork');
}

// ---- 面板渲染 ----

function renderDoubaoWorkPanel() {
  const panel = document.getElementById('doubaowork-panel');
  if (!panel) return;
  const dw = (BENEFITS.providers || []).find(p => p.id === 'doubaowork' && !p.disabled);
  if (!dw) { panel.innerHTML = ''; return; }
  if (dw.loading || dw.load_error) return renderQuotaLoadingCard(panel, '豆包工作', '纯 HTTP 多模型', dw);

  const accts = DBW_ACCTS || [];
  const quota = dw.quota || {supported: false, items: []};
  const n = Math.max(accts.length, 1);
  const multi = accts.length > 1;

  // 账号卡片：标题（别名/昵称/尾号）、状态副标题、积分摘要、标准按钮组。
  // 快照没到（首屏首渲 accts 为空）时先用占位卡兜底，等 loadDoubaoWorkAccounts
  // 回来整卡重渲出带 id 的按钮。
  const rows = accts.length
    ? accts.map((a, i) => {
        const idx = a.index || (i + 1);
        const renameBtn = acctRenameButton('doubaowork', a);
        const moveBtns = n > 1 ? acctMoveButtons('doubaowork', idx, n, a.id) : '';
        const disableBtn = acctDisableButton('doubaowork', a);
        const delBtn = acctDeleteButton('doubaowork', a, '登录失效/不再使用时');
        const logsBtn = `<button class="ghost" title="查看豆包官方额度消耗明细" onclick="openUsageLogs('doubaowork','${esc(a.id)}')">📜 明细</button>`;
        const rowBtns = acctToolbar('doubaowork', {
          acct: a, buttons: `${logsBtn}${renameBtn}${moveBtns}${disableBtn}${delBtn}`,
        });
        const creditText = _dbw_credit_text(dbwCreditFor(a.id));
        return `
        <div class="pat-pkg" data-dbw-uid="${esc(a.id)}">
          <span class="pat-pkg-name" data-dbw-idx="${esc(idx)}">${esc(_dbw_acct_name(a, '豆包工作 #' + idx))}</span>
          ${_dbw_sub_html(a)}
          ${creditText ? `<div style="font-size:12px">${esc(creditText)}</div>` : ''}
          ${rowBtns}
        </div>`;
      }).join('')
    : '';

  const usable = accts.filter(a => a.status === 'ok').length;
  const head = `
    <div class="pat-head">
      <span class="name">豆包工作</span>
      <span class="tag">${multi ? '多账号 · 自动切换' : '纯 HTTP 多模型'}</span>
      <span class="pat-head-mid muted">账号 ${accts.length} 个 · 可用 ${usable} 个</span>
      <span class="pat-head-actions">
        ${providerRefreshButton('doubaowork')}
        <button class="ghost" title="从本机豆包工作 App 一次性导入全部已登录账号的 Cookie（纯 HTTP，不碰 CDP）" onclick="dbwImportLocal()">从本机导入</button>
        <button class="ghost" title="重拉 passport 昵称（失效/过期账号跳过）" onclick="doubaoworkRefreshNicknames()">刷新昵称</button>
      </span>
    </div>`;

  panel.innerHTML = `
    <div class="chart-card" style="margin-top:14px" data-doubaowork-panel>
      ${head}
      ${dbwQuotaItems(quota)}
      <div class="pat-quota-grid">${rows || '<div class="empty" style="padding:12px 0">还没有账号：点「从本机导入」，或粘贴 Cookie 串导入</div>'}</div>
      <div style="display:flex;gap:8px;align-items:center;margin-top:8px">
        <input id="dbw-cookie-input" type="password" placeholder="粘贴 Cookie 串（sessionid=...; ttwid=...）" style="flex:1" />
        <button class="ghost" onclick="dbwImportCookie()">导入 Cookie</button>
      </div>
      <div class="muted" style="font-size:11px;margin-top:6px">会话 Cookie 有效期约 60 天；账号失效/限流会自动切换下一个账号。聊天为纯 HTTP 直连，不需要开着浏览器。</div>
    </div>
    ${dbwCreditTable()}`;
  loadDoubaoWorkAccounts();
  if (!DBW_CREDITS) dbwLoadCredits();
}
