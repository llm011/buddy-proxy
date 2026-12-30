// ---- AGY Safe（官方未修改 agy CLI · 多 profile 隔离）面板 ----
// 复用全站 .pat-head / .pat-quota-grid / .pat-pkg / acctToolbar / Prism 开关组件。
// 绝不读取 Keychain 或提取 token；每个账号独占隔离 profile 目录。

let AGY_SAFE_ACCTS = null;
let AGY_SAFE_LOCAL_SWITCH_SUPPORTED = true;
let AGY_SAFE_MOVING = false;
let AGY_SAFE_LOGIN_SESSION = null;
let AGY_SAFE_AUTH_URL = '';
let AGY_SAFE_LOGIN_TOKEN = 0;
let AGY_SAFE_PREV_CLOSE = null;
let AGY_SAFE_SUBMITTING = false;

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

function _agySafeTierInfo(a) {
  if (!a) return null;
  const rawName = String(a.tier || '').trim();
  const rawId = String(a.tier_id || '').trim();
  const provided = String(a.tier_label || '').trim();
  const probe = `${rawId} ${rawName} ${provided}`.toLowerCase();
  if (!probe.trim()) return null;
  let label = provided;
  let cls = 'agysafe-tier-custom';
  if (probe.includes('ultra')) {
    label = label || 'Ultra';
    cls = 'agysafe-tier-ultra';
  } else if (probe.includes('pro')) {
    label = label || 'Pro';
    cls = 'agysafe-tier-pro';
  } else if (probe.includes('plus')) {
    label = label || 'Plus';
    cls = 'agysafe-tier-plus';
  } else if (probe.includes('free')) {
    label = label || 'Free';
    cls = 'agysafe-tier-free';
  } else {
    label = label || rawName || rawId;
  }
  const titleParts = [];
  if (rawName) titleParts.push(rawName);
  if (rawId && rawId !== rawName) titleParts.push(rawId);
  if (a.tier_manual) titleParts.push('手动设置');
  const title = titleParts.join(' · ') || label;
  return { label, cls, title };
}

function _agySafeTierBadgeHtml(a) {
  const info = _agySafeTierInfo(a);
  if (!info) return '';
  return `<span class="agysafe-tier-badge ${info.cls}" title="${esc(info.title)}" data-agysafe-tier>${esc(info.label)}</span>`;
}

function _agySafeLocalBadgeHtml(a) {
  if (!a || !a.is_local_active) return '';
  return `<span class="agysafe-local-badge" title="当前本机 Orca / agy CLI 正在使用此账号" data-agysafe-local-active>本机当前</span>`;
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
      `<span class="mono muted agysafe-sum-sep">/</span>` +
      `<span class="mono muted agysafe-sum-total">${_agySafeFmtNum(g.total)}</span>` +
      `<span class="mono muted agysafe-sum-dot">·</span>` +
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
    // CLI 仍靠 label 分清周额度与 5 小时窗；Web 已有周期标签，不重复展示后缀。
    const displayLabel = it && it.window === '5h' ? sub.replace(/\s*·\s*5小时$/, '') : sub;
    if (!groups.has(idx)) groups.set(idx, []);
    groups.get(idx).push(Object.assign({}, it, { label: displayLabel }));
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
      const nameTitle = a
        ? (a.alias && a.email ? `${a.alias} (${a.email})` : (a.email || a.alias || a.id || displayName))
        : displayName;
      const its = groups.get(idx) || [];
      const failed = its.find(it => it.query_failed);
      const isPending = a && a.last_login_ok == null;
      const itemsBody = failed
        ? `<div class="muted" style="font-size:12px;padding:6px 0;color:var(--warn)">${esc(failed.error || '额度查询失败')}</div>`
        : (its.length ? quotaItemsHtml(its, 'agy-safe:' + idx)
          : `<div class="muted" style="font-size:12px;padding:6px 0">${isPending ? '待登录（请点击「登录」完成授权）' : '暂无额度数据（点击右上角刷新）'}</div>`);
      const editBtn = aid
        ? `<button class="ghost" title="重命名或编辑套餐" onclick="agySafeOpenEditModal('${esc(aid)}')">改名</button>`
        : '';
      const canSwitchLocal = aid && a && a.last_login_ok === true && a.has_token !== false;
      const switchLocalBtn = !canSwitchLocal
        ? ''
        : (a.is_local_active
          ? `<button class="ghost" disabled title="当前已是本机 agy/Orca 账号">当前本机账号</button>`
          : (AGY_SAFE_LOCAL_SWITCH_SUPPORTED === false
            ? `<button class="ghost" disabled title="当前系统不是 macOS，不支持切换本机 Keychain 账号">设为本机当前账号</button>`
            : `<button class="ghost" title="将本机 Orca / agy 登录态切换到此账号" onclick="agySafeSwitchLocalAccount('${esc(aid)}')">设为本机当前账号</button>`));
      const moveBtns = aid && total > 1
        ? acctMoveButtons('agy-safe', pos + 1, total, aid)
        : '';
      const loginBtn = aid && (!a || a.last_login_ok !== true)
        ? `<button class="ghost" title="发起隔离登录" onclick="agySafeStartLogin('${esc(aid)}')">登录</button>`
        : '';
      const toolbar = aid
        ? acctToolbar('agy-safe', { acct: Object.assign({}, a, { _toolbarFirst: pos === 0 }), buttons: loginBtn + editBtn + switchLocalBtn + moveBtns })
        : '';
      return `<div class="pat-pkg" data-agysafe-idx="${idx}">
        <div class="pat-pkg-head">
          <div class="pat-pkg-name-wrap">
            <span class="pat-pkg-name" title="${esc(nameTitle)}">${esc(displayName)}</span>
            ${_agySafeTierBadgeHtml(a)}${_agySafeLocalBadgeHtml(a)}
          </div>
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
          <span class="provider-quota-icons">
            ${quotaHeaderIconButton('add', {
              label: '添加账号',
              tip: '添加账号：新建隔离 profile 并授权登录',
              onclick: 'agySafeOpenAddModal()',
            })}${providerRefreshButton('agy-safe')}${fold.toggle}
          </span>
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
    const nextSupported = r && typeof r.local_switch_supported === 'boolean' ? r.local_switch_supported : AGY_SAFE_LOCAL_SWITCH_SUPPORTED;
    const changed = JSON.stringify(next) !== JSON.stringify(AGY_SAFE_ACCTS) || nextSupported !== AGY_SAFE_LOCAL_SWITCH_SUPPORTED;
    AGY_SAFE_ACCTS = next;
    AGY_SAFE_LOCAL_SWITCH_SUPPORTED = nextSupported;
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

async function agySafeSwitchLocalAccount(id) {
  if (AGY_SAFE_MOVING) return;
  const a = (AGY_SAFE_ACCTS || []).find(x => x && x.id === id);
  if (a && a.is_local_active) {
    toast('已是当前本机账号');
    return;
  }
  AGY_SAFE_MOVING = true;
  try {
    const r = await api('/ui/api/agy-safe/accounts/switch-local', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id }),
    });
    if (r && Array.isArray(r.accounts)) AGY_SAFE_ACCTS = r.accounts;
    if (r && typeof r.local_switch_supported === 'boolean') {
      AGY_SAFE_LOCAL_SWITCH_SUPPORTED = r.local_switch_supported;
    }
    const target = (r && (r.email || r.name)) || (a && (a.email || a.alias || a.id)) || id;
    toast(`已将本机 agy/Orca 账号切换为 ${target}（新开或重开会话后生效）`);
    if (typeof renderAgySafePanel === 'function') renderAgySafePanel();
  } catch (e) {
    toast('切换失败: ' + (e && e.message ? e.message : e), true);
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
  return agySafeStartLogin(null);
}

function agySafePickTier(value) {
  const input = document.getElementById('agysafe-edit-tier');
  if (input) input.value = value || '';
}

function agySafeEditKeydown(ev, id) {
  if (!ev || ev.key !== 'Enter') return;
  if (typeof ev.preventDefault === 'function') ev.preventDefault();
  return agySafeSubmitEdit(id);
}

function agySafeOpenEditModal(id) {
  const a = (AGY_SAFE_ACCTS || []).find(x => x && x.id === id);
  if (!a) return;
  const shown = a.alias || a.email || a.id;
  const presets = ['Pro', 'Ultra', 'Plus', 'Free'];
  const presetBtns = presets.map(p =>
    `<button type="button" class="ghost agysafe-tier-pick" onclick="agySafePickTier('${p}')">${p}</button>`
  ).join('') +
    `<button type="button" class="ghost agysafe-tier-pick" onclick="agySafePickTier('')">清空（自动识别）</button>`;
  const titleEl = document.getElementById('modal-title');
  if (titleEl) titleEl.textContent = '编辑 AGY Safe 账号';
  document.getElementById('modal-body').innerHTML =
    `<div class="agysafe-edit">` +
    `<p style="margin:0 0 8px">编辑 <b>${esc(shown)}</b>（仅改本地元数据，凭据与顺位不动）：</p>` +
    `<div class="muted mono" style="font-size:11px;margin:0 0 10px">账号 id：${esc(a.id)}</div>` +
    `<label class="agysafe-edit-label" for="agysafe-edit-alias">显示名</label>` +
    `<input id="agysafe-edit-alias" type="text" maxlength="64" value="${esc(a.alias || '')}" placeholder="留空则使用邮箱" onkeydown="agySafeEditKeydown(event,'${esc(a.id)}')">` +
    `<label class="agysafe-edit-label" for="agysafe-edit-tier" style="margin-top:10px">套餐</label>` +
    `<input id="agysafe-edit-tier" type="text" maxlength="64" value="${esc(a.tier || '')}" placeholder="如 Pro / Ultra / Plus / Free，留空自动识别" onkeydown="agySafeEditKeydown(event,'${esc(a.id)}')">` +
    `<div class="agysafe-tier-picks">${presetBtns}</div>` +
    `<p class="muted" style="margin:8px 0 0;font-size:12px">手动填写后会保留该值；清空并保存则恢复由官方 CLI 自动识别。</p>` +
    `</div>`;
  setModalFoot(
    `<button class="ghost" type="button" onclick="closeModal()">取消</button>` +
    `<button class="primary" type="button" onclick="agySafeSubmitEdit('${esc(a.id)}')">保存</button>`
  );
  const overlay = document.getElementById('overlay');
  if (overlay) overlay.classList.add('show');
  const aliasInput = document.getElementById('agysafe-edit-alias');
  if (aliasInput && typeof aliasInput.focus === 'function') {
    aliasInput.focus();
    if (typeof aliasInput.select === 'function') aliasInput.select();
  }
}

async function agySafeSubmitEdit(id) {
  const aliasEl = document.getElementById('agysafe-edit-alias');
  const tierEl = document.getElementById('agysafe-edit-tier');
  const alias = aliasEl ? aliasEl.value.trim() : '';
  const tier = tierEl ? tierEl.value.trim() : '';
  try {
    const r = await api('/ui/api/agy-safe/accounts/rename', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id, alias, tier }),
    });
    if (r && Array.isArray(r.accounts)) AGY_SAFE_ACCTS = r.accounts;
    if (typeof closeModal === 'function') closeModal();
    if (typeof renderAgySafePanel === 'function') renderAgySafePanel();
    toast('已保存账号信息');
  } catch (e) {
    toast('保存失败: ' + (e && e.message ? e.message : e), true);
  }
}

function _agySafeSafeHref(rawUrl) {
  const s = String(rawUrl || '').trim();
  try {
    const u = new URL(s);
    if (u.protocol === 'http:' || u.protocol === 'https:') return u.href;
  } catch (e) { /* invalid URL */ }
  return '';
}

function _agySafeFireCancel(sessionId) {
  if (!sessionId) return Promise.resolve();
  try {
    const p = api('/ui/api/agy-safe/accounts/login/cancel', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId }),
    });
    return p && typeof p.catch === 'function' ? p.catch(() => {}) : Promise.resolve(p);
  } catch (e) {
    return Promise.resolve();
  }
}

function _agySafeDisarmModalClose() {
  if (AGY_SAFE_PREV_CLOSE) {
    globalThis.closeModal = AGY_SAFE_PREV_CLOSE;
    AGY_SAFE_PREV_CLOSE = null;
  }
}

// 遮罩点击、Esc 和右上角 × 在 app_run_test.js 里都直接调 closeModal()。
// 只把按钮 onclick 改成取消会漏掉这三条退路，后端 agy login 子进程会一直挂着，
// 所以弹窗打开期间临时包一层 closeModal，关闭时先还原再放行原始实现。
function _agySafeArmModalClose() {
  if (AGY_SAFE_PREV_CLOSE || typeof globalThis.closeModal !== 'function') return;
  AGY_SAFE_PREV_CLOSE = globalThis.closeModal;
  globalThis.closeModal = function agySafeModalClose() {
    return _agySafeCloseModal(true);
  };
}

function _agySafeRunOriginalClose() {
  if (typeof globalThis.closeModal === 'function') {
    globalThis.closeModal();
  } else {
    const overlay = document.getElementById('overlay');
    if (overlay) overlay.classList.remove('show');
    if (typeof setModalFoot === 'function') setModalFoot('');
  }
}

function _agySafeCloseModal(cancelSession) {
  AGY_SAFE_LOGIN_TOKEN++;
  const sid = AGY_SAFE_LOGIN_SESSION;
  AGY_SAFE_LOGIN_SESSION = null;
  AGY_SAFE_AUTH_URL = '';
  _agySafeDisarmModalClose();
  _agySafeRunOriginalClose();
  return cancelSession ? _agySafeFireCancel(sid) : Promise.resolve();
}

function _agySafeLoginHeadHtml(subtitle) {
  return (
    `<div class="agysafe-head">` +
    `<span class="agysafe-icon" aria-hidden="true">` +
    `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">` +
    `<path d="M12 3.5 5 20h2.8l1.4-3.6h5.6L16.2 20H19L12 3.5Z"/>` +
    `<path d="M10.1 14.2h3.8"/>` +
    `</svg></span>` +
    `<div class="agysafe-headtext">` +
    `<div class="agysafe-title" role="heading" aria-level="3">AGY Safe 授权登录</div>` +
    `<div class="agysafe-subtitle"><span class="spin agysafe-spin" aria-hidden="true"></span>${esc(subtitle)}</div>` +
    `</div></div>`
  );
}

function _agySafePrepareModal() {
  const titleEl = document.getElementById('modal-title');
  if (titleEl) titleEl.textContent = '';
  const overlay = document.getElementById('overlay');
  if (overlay) overlay.classList.add('show');
  _agySafeArmModalClose();
  setModalFoot(`<button class="ghost" type="button" onclick="agySafeCancelLogin()">取消</button>`);
}

async function agySafeStartLogin(accountId) {
  const token = ++AGY_SAFE_LOGIN_TOKEN;
  const oldSession = AGY_SAFE_LOGIN_SESSION;
  AGY_SAFE_LOGIN_SESSION = null;
  AGY_SAFE_AUTH_URL = '';
  if (oldSession) _agySafeFireCancel(oldSession);
  _agySafePrepareModal();
  document.getElementById('modal-body').innerHTML =
    `<div class="agysafe-login">${_agySafeLoginHeadHtml('正在获取授权链接…')}` +
    `<div class="agysafe-loading muted">请稍候，正在启动隔离的 agy 登录进程。</div></div>`;
  try {
    const r = await api('/ui/api/agy-safe/accounts/login/start', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(accountId ? { id: accountId } : {}),
    });
    if (token !== AGY_SAFE_LOGIN_TOKEN) {
      if (r && r.session_id) _agySafeFireCancel(r.session_id);
      return;
    }
    if (!r || !r.session_id) throw new Error('未返回登录会话');
    AGY_SAFE_LOGIN_SESSION = r.session_id;
    AGY_SAFE_AUTH_URL = String(r.auth_url || '').trim();
    document.getElementById('modal-body').innerHTML =
      `<div class="agysafe-login">${_agySafeLoginHeadHtml('在浏览器中完成登录，然后粘贴授权码')}` +
      `<div class="agysafe-code-row">` +
      `<input id="agysafe-code-input" type="text" autocomplete="off" spellcheck="false" placeholder="粘贴授权码或回调 URL" onkeydown="agySafeCodeKeydown(event)">` +
      `<button type="button" class="primary" onclick="agySafeSubmitCode()">继续</button>` +
      `</div>` +
      `<div class="agysafe-links">` +
      `<a href="#" class="agysafe-link" onclick="event.preventDefault();agySafeCopyAuthLink()">复制登录链接</a>` +
      `<a href="#" class="agysafe-link" onclick="event.preventDefault();agySafeOpenAuthLink()">打开浏览器</a>` +
      `</div>` +
      (r.fallback_cmd ? `<details class="agysafe-advanced"><summary>命令行备用登录方式</summary><pre>${esc(r.fallback_cmd)}</pre></details>` : '') +
      `</div>`;
    setModalFoot(`<button class="ghost" type="button" onclick="agySafeCancelLogin()">取消</button>`);
    const codeInput = document.getElementById('agysafe-code-input');
    if (codeInput) {
      codeInput.focus();
      if (typeof codeInput.select === 'function') codeInput.select();
    }
  } catch (e) {
    if (token !== AGY_SAFE_LOGIN_TOKEN) return;
    document.getElementById('modal-body').innerHTML =
      `<div class="agysafe-login">${_agySafeLoginHeadHtml('无法启动登录')}` +
      `<div class="agysafe-error">启动登录失败：${esc(e && e.message ? e.message : e)}</div></div>`;
    setModalFoot(`<button class="ghost" type="button" onclick="agySafeCancelLogin()">关闭</button>`);
  }
}

function agySafeCodeKeydown(ev) {
  if (!ev || ev.key !== 'Enter') return;
  if (typeof ev.preventDefault === 'function') ev.preventDefault();
  return agySafeSubmitCode();
}

async function agySafeSubmitCode() {
  if (AGY_SAFE_SUBMITTING) return;
  const input = document.getElementById('agysafe-code-input');
  const code = input ? input.value.trim() : '';
  if (!code || !AGY_SAFE_LOGIN_SESSION) {
    toast('请粘贴授权码或回调 URL', true);
    return;
  }
  const token = AGY_SAFE_LOGIN_TOKEN;
  const sid = AGY_SAFE_LOGIN_SESSION;
  AGY_SAFE_SUBMITTING = true;
  try {
    const r = await api('/ui/api/agy-safe/accounts/login/submit', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sid, code }),
    });
    // 提交期间用户可能已取消/关闭弹窗；此时结果不能把已关闭的弹窗再操作一遍。
    if (token !== AGY_SAFE_LOGIN_TOKEN) return;
    if (r && Array.isArray(r.accounts)) AGY_SAFE_ACCTS = r.accounts;
    _agySafeCloseModal(false);
    if (typeof renderAgySafePanel === 'function') renderAgySafePanel();
    toast('AGY Safe 登录成功');
    refreshProviderQuota('agy-safe', null);
  } catch (e) {
    toast('登录失败: ' + (e && e.message ? e.message : e), true);
  } finally {
    AGY_SAFE_SUBMITTING = false;
  }
}

function agySafeCancelLogin() {
  return _agySafeCloseModal(true);
}

async function agySafeCopyAuthLink() {
  const raw = AGY_SAFE_AUTH_URL;
  if (!raw || !_agySafeSafeHref(raw)) {
    toast('授权链接无效或尚未准备好', true);
    return false;
  }
  const nav = typeof navigator !== 'undefined' ? navigator : null;
  const clip = nav && nav.clipboard;
  const canClipboard = !!(clip && typeof clip.writeText === 'function' &&
    (typeof window === 'undefined' || window.isSecureContext !== false));
  try {
    if (canClipboard) {
      await clip.writeText(raw);
    } else {
      // 局域网 http 访问没有 Clipboard API，退回 textarea + execCommand，
      // 与 chart_log.js / raccoon 的复制路径保持一致。
      const ta = document.createElement('textarea');
      ta.value = raw;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand('copy');
      document.body.removeChild(ta);
      if (!ok) throw new Error('execCommand failed');
    }
    toast('已复制登录链接');
    return true;
  } catch (e) {
    toast('复制失败，请手动复制登录链接', true);
    return false;
  }
}

function agySafeOpenAuthLink() {
  const raw = AGY_SAFE_AUTH_URL;
  const safeHref = _agySafeSafeHref(raw);
  if (!safeHref) {
    toast('授权链接无效或尚未准备好', true);
    return false;
  }
  const w = typeof window !== 'undefined' ? window : null;
  if (!w || typeof w.open !== 'function') {
    toast('无法自动打开浏览器，请复制登录链接手动打开', true);
    return false;
  }
  w.open(safeHref, '_blank', 'noopener,noreferrer');
  return true;
}
