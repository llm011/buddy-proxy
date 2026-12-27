// ---- 豆包工作（doubaowork）面板 ----
// 纯 HTTP 多模型渠道的账号池 + 额度（月度已用百分比 / 剩余积分）。
// 账号操作自己一套接口：/ui/api/doubaowork/accounts（GET）、.../import-local、
// .../import（手工粘贴 cookie 串）、.../delete。不碰任何 CDP/浏览器。
let DBW_ACCTS = null;   // 最近一次账号池快照（不含 cookie）
let DBW_BUSY = false;   // 账号操作在途锁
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
    return `<tr>
      <td>${esc(c.name || ('豆包工作 #' + c.index))}<span class="muted"> #${esc(c.index)}</span></td>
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

function _dbw_status_text(a) {
  if (!a) return '';
  const bits = [];
  if (a.disabled) bits.push('已失效' + (a.reason ? `（${a.reason}）` : ''));
  else if (a.expired) bits.push('已过期');
  else if (a.status === 'cooling') bits.push('限流冷却中');
  if (a.days_left != null && a.status === 'ok') bits.push(`会话还剩约 ${a.days_left} 天`);
  if (a.has_device_cookie === false) bits.push('仅 sessionid（无设备 cookie）');
  return bits.join(' · ');
}

function dbwToast(msg) { if (typeof toast === 'function') toast(msg); }

async function dbwRefreshAccounts() {
  try {
    const r = await api('/ui/api/doubaowork/accounts');
    DBW_ACCTS = r.accounts || [];
  } catch (e) {
    DBW_ACCTS = [];
  }
}

async function dbwImportLocal() {
  if (DBW_BUSY) return;
  DBW_BUSY = true;
  try {
    const r = await api('/ui/api/doubaowork/accounts/import-local', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({cdp: true}),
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
    dbwToast(`已导入账号（尾号 ${String(r.uid || '').slice(-6)}）`);
  } catch (e) {
    dbwToast(`导入失败：${e && e.message ? e.message : e}`);
  } finally {
    DBW_BUSY = false;
    if (typeof renderDoubaoWorkPanel === 'function') renderDoubaoWorkPanel();
  }
}

async function dbwDeleteAccount(id) {
  if (!id || DBW_BUSY) return;
  const a = (DBW_ACCTS || []).find(x => x.id === id);
  const name = (a && a.name) || id.slice(-6);
  if (!window.confirm(`删除豆包工作账号 ${name}？删除后该账号的 Cookie 会被移除，转发不再使用它。`)) return;
  DBW_BUSY = true;
  try {
    const r = await api('/ui/api/doubaowork/accounts/delete', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({id}),
    });
    DBW_ACCTS = (r.accounts || {}).accounts || [];
    dbwToast(`已删除 ${name}`);
  } catch (e) {
    dbwToast(`删除失败：${e && e.message ? e.message : e}`);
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

function renderDoubaoWorkPanel() {
  const panel = document.getElementById('doubaowork-panel');
  if (!panel) return;
  const dw = (BENEFITS.providers || []).find(p => p.id === 'doubaowork' && !p.disabled);
  if (!dw) { panel.innerHTML = ''; return; }
  if (dw.loading || dw.load_error) return renderQuotaLoadingCard(panel, '豆包工作', '纯 HTTP 多模型', dw);

  const accts = DBW_ACCTS || [];
  const quota = dw.quota || {supported: false, items: []};
  const rows = accts.map(a => `
    <div class="pat-pkg" data-dbw-uid="${esc(a.id)}">
      <span class="pat-pkg-name">${esc(a.name || ('豆包工作 #' + a.index))}</span>
      <div class="muted" style="font-size:11px;margin:1px 0 6px">${esc(_dbw_status_text(a))}</div>
      <div style="font-size:12px">${esc(_dbw_credit_text(dbwCreditFor(a.id)))}</div>
      <div style="margin-top:6px"><button class="ghost danger" style="font-size:11px;padding:2px 8px" title="从本地池删除该账号 Cookie" onclick="dbwDeleteAccount('${esc(a.id)}')">删除</button></div>
    </div>`).join('');
  panel.innerHTML = `
    <div class="chart-card" style="margin-top:14px">
      <div class="pat-head">
        <span class="name">豆包工作</span>
        <span class="tag">纯 HTTP 多模型</span>
        <span class="pat-head-mid muted">账号 ${accts.length} 个 · 可用 ${DBW_ACCTS ? accts.filter(a => !a.disabled && !a.expired && a.status !== 'cooling').length : '…'} 个</span>
        <span class="pat-head-actions">
          ${providerRefreshButton('doubaowork')}
          <button class="ghost" title="从本机豆包工作 App 一次性导入全部已登录账号的 Cookie" onclick="dbwImportLocal()">从本机导入</button>
        </span>
      </div>
      ${dbwQuotaItems(quota)}
      <div class="pat-quota-grid">${rows || '<div class="empty" style="padding:12px 0">还没有账号：点「从本机导入」，或粘贴 Cookie 串导入</div>'}</div>
      <div style="display:flex;gap:8px;align-items:center;margin-top:8px">
        <input id="dbw-cookie-input" type="password" placeholder="粘贴 Cookie 串（sessionid=...; ttwid=...）" style="flex:1" />
        <button class="ghost" onclick="dbwImportCookie()">导入 Cookie</button>
      </div>
      <div class="muted" style="font-size:11px;margin-top:6px">会话 Cookie 有效期约 60 天；账号失效/限流会自动切换下一个账号。聊天为纯 HTTP 直连，不需要开着浏览器。</div>
    </div>
    ${dbwCreditTable()}`;
  dbwRefreshAccounts().then(() => {
    if (JSON.stringify(DBW_ACCTS) !== JSON.stringify(accts) && typeof renderDoubaoWorkPanel === 'function') {
      renderDoubaoWorkPanel();
    }
  });
  if (!DBW_CREDITS) dbwLoadCredits();
}
