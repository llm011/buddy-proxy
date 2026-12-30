// ---- 华为云 CodeArts Agent：多账号额度、浏览器登录和桌面导入 ----
const CODEARTS_STATE = {accts: null, busy: false};

function renderCodeArtsPanel() {
  const panel = document.getElementById('codearts-panel');
  if (!panel) return;
  const provider = (BENEFITS.providers || []).find(p => p.id === 'codearts' && !p.disabled);
  if (!provider) { panel.innerHTML = ''; return; }
  const items = (provider.quota && provider.quota.supported && provider.quota.items) || [];
  const accts = CODEARTS_STATE.accts || [];
  const count = Math.max(accts.length, ...items.map(it => {
    const m = String(it.label || '').match(/^CodeArts #(\d+)/);
    return m ? Number(m[1]) : 0;
  }), 0);
  const groups = new Map();
  for (let i = 1; i <= count; i++) groups.set(i, []);
  for (const it of items) {
    const parts = String(it.label || '').split(' · ');
    const m = parts[0].match(/^CodeArts #(\d+)$/);
    const idx = m ? Number(m[1]) : 1;
    if (!groups.has(idx)) groups.set(idx, []);
    groups.get(idx).push({...it, label: parts.length >= 3 ? parts.slice(2).join(' · ') : it.label});
  }
  const cards = [...groups.entries()].map(([idx, its]) => {
    const acct = accts.find(a => a.index === idx);
    const name = acct ? acct.label : `账号 #${idx}`;
    const status = acct && acct.auto_renew ? '<span class="tag">自动续期</span>' : '';
    const buttons = acct ? acctRenameButton('codearts', acct) +
      acctMoveButtons('codearts', idx, count, acct.id) +
      acctDeleteButton('codearts', acct, '只删除 buddy 保存的账号快照，不影响官方客户端') : '';
    return `<div class="pat-pkg"><span class="pat-pkg-name">${esc(name)} ${status}</span>
      ${its.length ? quotaItemsHtml(its, 'codearts:' + idx) : '<div class="muted">暂无额度数据</div>'}
      ${acctToolbar('codearts', {acct, buttons})}</div>`;
  }).join('');
  const fold = quotaProviderFold(count ? null : 'empty', 'codearts');
  panel.innerHTML = `<div class="chart-card" style="margin-top:14px"><div class="pat-head" role="button" tabindex="0" onclick="quotaProviderHeaderClick(event, this)" onkeydown="quotaProviderHeaderKey(event, this)">
    <span class="name">华为云 CodeArts Agent</span><span class="tag">多账号 · 自动切换</span>${fold.badge}
    <span class="pat-head-mid">${quotaAccountTotal(groups, false)}<span class="muted">${count} 个账号</span></span>
    <span class="pat-head-actions">${providerLoadBalanceToggle('codearts', count > 1)}
      <button class="ghost" ${CODEARTS_STATE.busy ? 'disabled' : ''} onclick="codeartsBrowserLogin()">浏览器登录</button>
      <span class="provider-quota-icons">${quotaHeaderIconButton('import', {
        label: '从客户端导入',
        tip: '从本机客户端导入 CodeArts 账号',
        disabled: CODEARTS_STATE.busy,
        onclick: 'codeartsImportAccount()',
      })}${providerRefreshButton('codearts')}${fold.toggle}</span></span></div>
    ${fold.bodyStart}${CODEARTS_STATE.busy ? '<div class="muted" style="padding:8px 0">请在新打开的浏览器页面完成授权，或在钥匙串弹窗中允许读取登录态。</div>' : ''}
    ${cards ? `<div class="pat-quota-grid">${cards}</div>` : '<div class="empty">还没有账号。重复登录或切换桌面账号后导入，可添加多个账号。</div>'}${fold.bodyEnd}</div>`;
  if (typeof mountProviderToggles === 'function') mountProviderToggles(panel);
  loadCodeArtsAccounts();
}

function loadCodeArtsAccounts() {
  return acctLoad({pid: 'codearts', render: renderCodeArtsPanel, fill: renderCodeArtsPanel}, CODEARTS_STATE);
}

async function codeartsBrowserLogin() {
  if (CODEARTS_STATE.busy) return;
  CODEARTS_STATE.busy = true;
  renderCodeArtsPanel();
  try {
    const r = await api('/ui/api/codearts/accounts/login', {method: 'POST', body: '{}'});
    CODEARTS_STATE.accts = r.accounts || [];
    toast('CodeArts 登录成功，当前共 ' + CODEARTS_STATE.accts.length + ' 个账号');
    refreshAll();
  } catch (e) { toast('登录失败: ' + e.message, true); }
  finally { CODEARTS_STATE.busy = false; renderCodeArtsPanel(); }
}

async function codeartsImportAccount() {
  if (CODEARTS_STATE.busy) return;
  CODEARTS_STATE.busy = true;
  renderCodeArtsPanel();
  try {
    const r = await api('/ui/api/codearts/accounts/import', {method: 'POST', body: '{}'});
    CODEARTS_STATE.accts = r.accounts || [];
    toast('导入成功，当前共 ' + CODEARTS_STATE.accts.length + ' 个 CodeArts 账号');
    refreshAll();
  } catch (e) { toast('导入失败: ' + e.message, true); }
  finally { CODEARTS_STATE.busy = false; renderCodeArtsPanel(); }
}

async function codeartsMoveAccount(idx, delta, id, pin) {
  const ids = (CODEARTS_STATE.accts || []).map(a => a.id);
  const from = ids.indexOf(id), to = pin ? 0 : from + delta;
  if (from < 0 || to < 0 || to >= ids.length) return;
  ids.splice(to, 0, ids.splice(from, 1)[0]);
  try {
    await api('/ui/api/codearts/accounts/order', {method: 'POST', body: JSON.stringify({ids})});
    toast('CodeArts 账号顺位已更新');
    refreshAll();
  } catch (e) { toast('调整失败: ' + e.message, true); }
}

async function codeartsDeleteAccount(id) {
  const a = (CODEARTS_STATE.accts || []).find(x => x.id === id);
  if (!(await confirmAccountDelete({title: '删除 CodeArts 账号', name: a ? a.label : id,
    extra: '只删除 buddy 保存的账号快照，不影响官方客户端。'}))) return;
  try {
    await api('/ui/api/codearts/accounts/delete', {method: 'POST', body: JSON.stringify({id})});
    toast('账号已删除');
    refreshAll();
  } catch (e) { toast('删除失败: ' + e.message, true); }
  finally { ACCT_CONFIRM_OPEN = false; }
}
