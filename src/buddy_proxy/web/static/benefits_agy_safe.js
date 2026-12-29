// ---- AGY Safe（官方未修改 agy CLI · 多 profile 隔离）面板 ----
// 复用全站 .pat-head / .pat-quota-grid / .pat-pkg / acctToolbar / Prism 开关组件。
// 绝不读取 Keychain 或提取 token；每个账号独占隔离 profile 目录。

let AGY_SAFE_ACCTS = null;
let AGY_SAFE_MOVING = false;
let AGY_SAFE_LOGIN_SESSION = null;

function _agySafeByIndex(idx) {
  if (!AGY_SAFE_ACCTS) return null;
  return AGY_SAFE_ACCTS.find(a => a.index === idx) || null;
}

function _agySafeShortGroup(name) {
  const full = String(name || '').trim();
  if (!full) return 'Default';
  return full.replace(/\s+models$/i, '').replace(/\s+and\s+/gi, ' & ').trim() || full;
}

function _agySafeFmtNum(val) {
  const n = Number(val);
  if (!Number.isFinite(n)) return '—';
  const rounded = Math.round(n * 10) / 10;
  return Number.isInteger(rounded) ? String(rounded) : rounded.toFixed(1);
}

function _agySafePctTone(pct) {
  if (pct <= 20) return 'bad';
  if (pct <= 50) return 'warn';
  return 'ok';
}

function _agySafeAggregateSummary(items, accts) {
  const acctList = Array.isArray(accts) ? accts : [];
  const acctByIdx = new Map();
  for (const a of acctList) {
    if (a && a.index != null) acctByIdx.set(Number(a.index), a);
  }
  const failedIdx = new Set();
  for (const it of items || []) {
    if (!it || !it.query_failed) continue;
    const m = /^AGY-Safe #(\d+)\b/.exec(String(it.label || ''));
    if (m) failedIdx.add(Number(m[1]));
  }
  const buckets = { weekly: new Map(), '5h': new Map(), other: new Map() };
  for (const it of items || []) {
    if (!it || it.query_failed) continue;
    const rem = Number(it.remaining);
    if (it.remaining == null || !Number.isFinite(rem)) continue;
    const totRaw = it.total != null ? Number(it.total) : 100;
    const tot = Number.isFinite(totRaw) && totRaw > 0 ? totRaw : 100;
    const label = String(it.label || '');
    const m = /^AGY-Safe #(\d+)\s*·\s*(.+)$/.exec(label);
    const idx = m ? Number(m[1]) : 0;
    if (idx > 0 && failedIdx.has(idx)) continue;
    if (idx > 0 && acctByIdx.has(idx) && acctByIdx.get(idx).last_login_ok !== true) continue;
    const wkey = it.window === 'weekly' ? 'weekly' : (it.window === '5h' ? '5h' : 'other');
    const fallbackGroup = m ? m[2].split(/\s*·\s*/)[0].trim() : label;
    const gname = String(it.group || fallbackGroup || '').trim() || 'Default';
    const target = buckets[wkey];
    const cur = target.get(gname) || { name: gname, short: _agySafeShortGroup(gname), remaining: 0, total: 0, count: 0 };
    cur.remaining += rem;
    cur.total += tot;
    cur.count += 1;
    target.set(gname, cur);
  }
  return {
    weekly: [...buckets.weekly.values()],
    '5h': [...buckets['5h'].values()],
    other: [...buckets.other.values()],
  };
}

function _agySafeSummaryRowHtml(label, cls, groups) {
  if (!groups || !groups.length) return '';
  const chips = groups.map(g => {
    const pct = g.total > 0 ? Math.max(0, Math.min(100, (g.remaining / g.total) * 100)) : 0;
    const tone = _agySafePctTone(pct);
    const color = tone === 'bad' ? 'var(--err)' : (tone === 'warn' ? 'var(--warn)' : 'var(--ok)');
    return `<span class="agysafe-sum-chip" title="${esc(g.name)}（${g.count} 个账号合计）">` +
      `<span class="agysafe-sum-name">${esc(g.short)}</span>` +
      `<span class="mono agysafe-sum-num" style="color:${color}">${_agySafeFmtNum(g.remaining)}</span>` +
      `<span class="mono muted"> / ${_agySafeFmtNum(g.total)} · </span>` +
      `<span class="mono agysafe-sum-pct" style="color:${color}">${_agySafeFmtNum(pct)}%</span>` +
      `</span>`;
  }).join('');
  return `<div class="agysafe-sum-row">` +
    `<span class="tag ${cls} agysafe-sum-tag">${esc(label)}</span>` +
    `<div class="agysafe-sum-chips">${chips}</div>` +
    `</div>`;
}

function _agySafeSummaryBarHtml(items, accts) {
  const agg = _agySafeAggregateSummary(items, accts);
  const rows = [
    _agySafeSummaryRowHtml('周额度', 'warn', agg.weekly),
    _agySafeSummaryRowHtml('5小时', '', agg['5h']),
    _agySafeSummaryRowHtml('其他', '', agg.other),
  ].filter(Boolean);
  if (!rows.length) return '';
  return `<div class="agysafe-summary" data-agysafe-summary>${rows.join('')}</div>`;
}

function _agySafeSummaryHtml(accts) {
  const usable = (accts || []).filter(a => a.last_login_ok === true).length;
  const total = (accts || []).length;
  if (total <= 0) return '';
  return `<span class="muted" style="font-size:12px">${usable}/${total} 账号已登录</span>`;
}

function _agySafeSubHtml(a, hideError) {
  if (!a) return '';
  const bits = [];
  const manualOff = typeof DISABLED_ACCOUNTS !== 'undefined'
    && (DISABLED_ACCOUNTS || []).includes(`agy-safe:${a.id}`);
  if (manualOff) {
    bits.push('<span style="color:var(--warn)">已临时下线</span>');
  }
  if (a.last_login_ok === true) {
    bits.push('<span style="color:var(--ok)">✓ 已登录</span>');
  } else if (a.last_login_ok === false) {
    bits.push(`<span style="color:var(--err)">未登录/失效</span>`);
  } else {
    bits.push('<span class="muted">待登录</span>');
  }
  if (a.tier) bits.push(esc(a.tier));
  if (a.last_error && !hideError) bits.push(esc(String(a.last_error).slice(0, 120)));
  return bits.length
    ? `<div class="muted" style="font-size:11px;margin:1px 0 6px" data-agysafe-sub>${bits.join(' · ')}</div>`
    : '';
}

function renderAgySafePanel() {
  const panel = document.getElementById('agy-safe-panel');
  if (!panel) return;
  const entry = (BENEFITS && BENEFITS.providers || []).find(p => p.id === 'agy-safe' && !p.disabled);
  if (!entry) { panel.innerHTML = ''; return; }

  const rawItems = (entry.quota && Array.isArray(entry.quota.items)) ? entry.quota.items : [];
  const groups = new Map();
  for (const it of rawItems) {
    const label = it && typeof it.label === 'string' ? it.label : '';
    const m = /^AGY-Safe #(\d+)\s*·\s*(.+)$/.exec(label);
    const idx = m ? Number(m[1]) : 0;
    const sub = m ? m[2] : label;
    if (!groups.has(idx)) groups.set(idx, []);
    groups.get(idx).push(Object.assign({}, it, { label: sub }));
  }

  const accts = AGY_SAFE_ACCTS || [];
  const cardIndices = accts.length
    ? accts.map(a => a.index)
    : [...groups.keys()].filter(k => k > 0).sort((a, b) => a - b);

  let bodyHtml = '';
  if (!cardIndices.length) {
    bodyHtml = `<div class="empty" style="padding:14px 0;text-align:left">
      <div style="margin-bottom:8px">尚未添加 <b>agy-safe</b> 隔离账号。</div>
      <div class="muted" style="font-size:12px;margin-bottom:10px">
        基于官方未修改 <code>agy</code> CLI 隔离运行（独立 HOME + 文件态凭据 + <code>--no-server</code>），不碰主 Keychain 登录态，保留原生 system prompt，适合 agent / 编码任务。
      </div>
      <button class="primary" onclick="agySafeOpenAddModal()">+ 添加账号</button>
    </div>`;
  } else {
    const total = cardIndices.length;
    const cards = cardIndices.map((idx, pos) => {
      const a = _agySafeByIndex(idx);
      const aid = a ? a.id : '';
      const displayName = a ? (a.alias || a.email || a.name || `AGY-Safe #${idx}`) : `AGY-Safe #${idx}`;
      const its = groups.get(idx) || [];
      const failed = its.find(it => it.query_failed);
      const isPending = a && a.last_login_ok == null;
      const itemsBody = failed
        ? `<div class="muted" style="font-size:12px;padding:6px 0;color:var(--warn)">${esc(failed.error || '额度查询失败')}</div>`
        : (its.length ? quotaItemsHtml(its, 'agy-safe:' + idx)
          : `<div class="muted" style="font-size:12px;padding:6px 0">${isPending ? '待登录（请点击「登录」完成授权）' : '暂无额度数据（点击右上角刷新）'}</div>`);
      const moveBtns = aid && total > 1
        ? acctMoveButtons('agy-safe', pos + 1, total, aid)
        : '';
      const loginBtn = aid && (!a || a.last_login_ok !== true)
        ? `<button class="ghost" title="发起隔离登录" onclick="agySafeStartLogin('${aid}')">登录</button>`
        : '';
      const toolbar = aid
        ? acctToolbar('agy-safe', { acct: Object.assign({}, a, { _toolbarFirst: pos === 0 }), buttons: loginBtn + moveBtns })
        : '';
      return `<div class="pat-pkg" data-agysafe-idx="${idx}">
        <div class="pat-pkg-head">
          <div class="pat-pkg-name">${esc(displayName)}</div>
          <span class="pat-ops">${toolbar}</span>
        </div>
        ${_agySafeSubHtml(a, Boolean(failed))}
        ${itemsBody}
      </div>`;
    });
    bodyHtml = `<div class="pat-quota-grid">${cards.join('')}</div>`;
  }

  const fold = quotaProviderFold(cardIndices.length ? rawItems : 'empty', 'agy-safe');
  const summaryBar = cardIndices.length ? _agySafeSummaryBarHtml(rawItems, accts) : '';
  panel.innerHTML = `
    <div class="chart-card" style="margin-top:14px">
      <div class="pat-head" role="button" tabindex="0" onclick="quotaProviderHeaderClick(event, this)" onkeydown="quotaProviderHeaderKey(event, this)">
        <span class="name">AGY Safe</span>
        <span class="tag">官方 CLI · 隔离</span>${fold.badge}
        <span class="pat-head-mid">${_agySafeSummaryHtml(accts)}</span>
        <span class="pat-head-actions">
          ${providerSessionRotationToggle('agy-safe', cardIndices.length > 1)}
          ${providerRefreshButton('agy-safe')}
          <button class="ghost" onclick="agySafeOpenAddModal()" title="新建隔离 profile 并授权登录">+ 添加账号</button>
          ${fold.toggle}
        </span>
      </div>
      ${fold.bodyStart}${summaryBar}${bodyHtml}${fold.bodyEnd}
    </div>`;
  if (typeof mountProviderToggles === 'function') mountProviderToggles(panel);
  loadAgySafeAccounts();
}

async function loadAgySafeAccounts() {
  const panel = document.getElementById('agy-safe-panel');
  if (!panel) return;
  try {
    const r = await acctFetch('agy-safe', () => api('/ui/api/agy-safe/accounts'));
    const next = (r && Array.isArray(r.accounts)) ? r.accounts : [];
    const changed = JSON.stringify(next) !== JSON.stringify(AGY_SAFE_ACCTS);
    AGY_SAFE_ACCTS = next;
    if (changed && typeof BENEFITS !== 'undefined' && BENEFITS) {
      renderAgySafePanel();
    }
  } catch (e) {
    // 静默：下轮轮询重试
  }
}

async function agySafeMoveAccount(idx, delta, id, pin) {
  if (AGY_SAFE_MOVING) return;
  try {
    if (!AGY_SAFE_ACCTS) {
      const r0 = await api('/ui/api/agy-safe/accounts');
      AGY_SAFE_ACCTS = r0.accounts || [];
    }
    const plan = acctMovePlan(AGY_SAFE_ACCTS, idx, delta, id, pin, AGY_SAFE_MOVING);
    if (!plan) return;
    AGY_SAFE_MOVING = true;
    const r = await api('/ui/api/agy-safe/accounts/order', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ids: plan.ids }),
    });
    AGY_SAFE_ACCTS = r.accounts || [];
    acctApplySnapshotAndRender(r.quota, () => renderAgySafePanel());
    toast(`已移到顺位 #${plan.to}`);
  } catch (e) {
    toast('调整失败: ' + e.message, true);
  } finally {
    AGY_SAFE_MOVING = false;
  }
}

async function agySafeDeleteAccount(id) {
  if (AGY_SAFE_MOVING) return;
  const a = (AGY_SAFE_ACCTS || []).find(x => x.id === id);
  const name = (a && (a.alias || a.email || a.id)) || id;
  if (!(await confirmAccountDelete({
    title: '删除 AGY Safe 账号',
    name,
    extra: '将移除该 profile 的本地索引与隔离目录（不影响主 Keychain 登录态）。',
  }))) return;
  AGY_SAFE_MOVING = true;
  try {
    const r = await api('/ui/api/agy-safe/accounts/delete', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id }),
    });
    AGY_SAFE_ACCTS = r.accounts || [];
    toast(`${name} 已删除`);
    refreshAll();
  } catch (e) {
    toast('删除失败: ' + e.message, true);
  } finally {
    AGY_SAFE_MOVING = false;
    ACCT_CONFIRM_OPEN = false;
  }
}

function agySafeOpenAddModal() {
  document.getElementById('modal-title').textContent = '添加 AGY Safe 隔离账号';
  document.getElementById('modal-body').innerHTML =
    `<p class="muted" style="margin:0 0 10px;font-size:12px">将创建独立隔离 profile 目录，使用官方 <code>agy --no-server login --no-browser</code> 完成授权，绝不触碰主 macOS Keychain。</p>` +
    `<label style="display:block;font-size:12px;margin-bottom:4px">别名（可选）</label>` +
    `<input id="agysafe-alias-input" style="width:100%;margin-bottom:10px" placeholder="例如：工作号 / 备用号">`;
  setModalFoot(
    `<button class="ghost" onclick="closeModal()">取消</button>` +
    `<button class="primary" onclick="agySafeStartLogin(null)">发起授权登录</button>`
  );
  document.getElementById('overlay').classList.add('show');
}

function _agySafeSafeHref(rawUrl) {
  const s = String(rawUrl || '').trim();
  try {
    const u = new URL(s);
    if (u.protocol === 'http:' || u.protocol === 'https:') return u.href;
  } catch (e) { /* invalid URL */ }
  return '';
}

async function agySafeStartLogin(accountId) {
  const aliasEl = document.getElementById('agysafe-alias-input');
  const alias = aliasEl ? aliasEl.value.trim() : '';
  document.getElementById('modal-title').textContent = 'AGY Safe 授权登录';
  document.getElementById('modal-body').innerHTML = `<div class="muted" style="padding:12px 0">正在启动隔离 <code>agy login --no-browser</code> 获取授权链接…</div>`;
  setModalFoot(`<button class="ghost" onclick="agySafeCancelLogin()">取消</button>`);
  document.getElementById('overlay').classList.add('show');
  try {
    const r = await api('/ui/api/agy-safe/accounts/login/start', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(accountId ? { id: accountId } : { alias }),
    });
    AGY_SAFE_LOGIN_SESSION = r.session_id;
    const safeHref = _agySafeSafeHref(r.auth_url);
    const urlHtml = safeHref
      ? `<a id="agysafe-auth-url" href="${esc(safeHref)}" target="_blank" rel="noopener noreferrer" style="color:var(--accent,#4f8cff);text-decoration:underline;cursor:pointer">${esc(safeHref)}</a>`
      : `<span>${esc(r.auth_url || '')}</span>`;
    document.getElementById('modal-body').innerHTML =
      `<p style="margin:0 0 8px;font-size:13px">1. 在浏览器打开以下授权链接完成登录：</p>` +
      `<div style="word-break:break-all;background:rgba(255,255,255,0.04);padding:8px 10px;border-radius:6px;margin-bottom:10px;font-size:12px">` +
      `${urlHtml}</div>` +
      `<p style="margin:0 0 6px;font-size:13px">2. 粘贴授权码（authorization code）或完整回调 URL：</p>` +
      `<input id="agysafe-code-input" style="width:100%;margin-bottom:10px" placeholder="粘贴 authorization code 或回调 URL">` +
      `<details style="font-size:12px" class="muted"><summary>命令行备用登录方式</summary>` +
      `<pre style="white-space:pre-wrap;word-break:break-all;margin:6px 0 0">${esc(r.fallback_cmd || '')}</pre></details>`;
    setModalFoot(
      `<button class="ghost" onclick="agySafeCancelLogin()">取消</button>` +
      `<button class="primary" onclick="agySafeSubmitCode()">完成登录</button>`
    );
    const codeInput = document.getElementById('agysafe-code-input');
    if (codeInput) codeInput.focus();
  } catch (e) {
    document.getElementById('modal-body').innerHTML = `<div style="color:var(--err);padding:8px 0">启动登录失败：${esc(e.message)}</div>`;
    setModalFoot(`<button class="ghost" onclick="closeModal()">关闭</button>`);
  }
}

async function agySafeSubmitCode() {
  const input = document.getElementById('agysafe-code-input');
  const code = input ? input.value.trim() : '';
  if (!code || !AGY_SAFE_LOGIN_SESSION) {
    toast('请粘贴授权码或回调 URL', true);
    return;
  }
  try {
    const r = await api('/ui/api/agy-safe/accounts/login/submit', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: AGY_SAFE_LOGIN_SESSION, code }),
    });
    AGY_SAFE_LOGIN_SESSION = null;
    if (r && Array.isArray(r.accounts)) AGY_SAFE_ACCTS = r.accounts;
    closeModal();
    if (typeof renderAgySafePanel === 'function') renderAgySafePanel();
    toast('AGY Safe 登录成功');
    refreshProviderQuota('agy-safe', null);
  } catch (e) {
    toast('登录失败: ' + e.message, true);
  }
}

async function agySafeCancelLogin() {
  const sid = AGY_SAFE_LOGIN_SESSION;
  AGY_SAFE_LOGIN_SESSION = null;
  if (sid) {
    try {
      await api('/ui/api/agy-safe/accounts/login/cancel', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ session_id: sid }),
      });
    } catch (e) { /* ignore */ }
  }
  closeModal();
}
