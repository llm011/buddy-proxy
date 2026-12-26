// ---- 豆包工作（doubaowork）面板 ----
// 纯 HTTP 多模型渠道的账号池 + 额度（月度已用百分比 / 剩余积分）。
// 账号操作自己一套接口：/ui/api/doubaowork/accounts（GET）、.../import-local、
// .../import（手工粘贴 cookie 串）、.../delete。不碰任何 CDP/浏览器。
let DBW_ACCTS = null;   // 最近一次账号池快照（不含 cookie）
let DBW_BUSY = false;   // 账号操作在途锁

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
      <button class="ghost danger" title="删除该账号" onclick="dbwDeleteAccount('${esc(a.id)}')">✕</button>
    </div>`).join('');
  panel.innerHTML = `
    <div class="chart-card" style="margin-top:14px">
      <div class="pat-head">
        <span class="name">豆包工作</span>
        <span class="tag">纯 HTTP 多模型</span>
        <span class="pat-head-mid muted">账号 ${accts.length} 个 · 可用 ${(dw.health && dw.health.accounts && dw.health.accounts.usable) || 0} 个</span>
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
    </div>`;
  dbwRefreshAccounts().then(() => {
    if (JSON.stringify(DBW_ACCTS) !== JSON.stringify(accts) && typeof renderDoubaoWorkPanel === 'function') {
      renderDoubaoWorkPanel();
    }
  });
}
