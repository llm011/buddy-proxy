const JOYCODE_STATE = { accts: null };

function renderJoyCodePanel() {
  const panel = document.getElementById('joycode-panel');
  if (!panel) return;
  const provider = (BENEFITS.providers || []).find(
    p => p.id === 'joycode' && !p.disabled && p.quota && p.quota.supported);
  if (!provider) { panel.innerHTML = ''; return; }
  loadJoyCodeStatus();
  const st = JOYCODE_STATE.status;
  const ready = !!(st && st.ready);
  const acct = acctFor(JOYCODE_STATE, 1);
  const items = provider.quota.items || [];
  const headSum = quotaHeadSum({items});
  const fold = quotaProviderFold(items.length ? items : 'empty', 'joycode');
  const hint = st ? st.hint : '正在检测本地 API…';
  panel.innerHTML = `
    <div class="chart-card" style="margin-top:14px">
      <div class="pat-head" role="button" tabindex="0" onclick="quotaProviderHeaderClick(event, this)" onkeydown="quotaProviderHeaderKey(event, this)">
        <span class="name">JoyCode</span>
        <span class="tag">本地代理 · 仅转发客户端 System Prompt</span>${fold.badge}
        <span class="pat-head-mid"><span class="muted" style="font-size:11px">
          <i style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${ready ? 'var(--ok)' : 'var(--warn)'}"></i>
          ${ready ? '已就绪' : '未就绪'}${st && st.app_version ? ` · v${esc(st.app_version)}` : ''}${st && st.authenticated ? ' · 已登录' : ''}
        </span></span>
        <span class="pat-head-actions">${providerRefreshButton('joycode')}${fold.toggle}</span>
      </div>
      ${fold.bodyStart}<div class="pat-quota-grid"><div class="pat-pkg">
        <span class="pat-pkg-name">${esc(acct ? (acct.display_name || acct.id) : '本机账号')}</span>
        ${ready || items.length ? `${headSum ? `<div style="display:flex;align-items:center;margin:0 0 6px">${headSum}</div>` : ''}${quotaItemsHtml(items, 'joycode')}`
          : `<div class="muted" style="font-size:11px;line-height:1.5;padding:8px 0">${esc(hint)}</div>`}
        <div class="muted" style="font-size:11px;margin-top:6px">请求日志记录上游 Token；JoyCode 未提供单次积分字段，积分列不估算。</div>
      </div></div>${fold.bodyEnd}
    </div>`;
  loadJoyCodeAccounts().catch(() => {});
}

async function loadJoyCodeStatus() {
  try {
    const previous = JOYCODE_STATE.status;
    const status = await api('/ui/api/joycode/status');
    JOYCODE_STATE.status = status;
    if (JSON.stringify(status) !== JSON.stringify(previous)) {
      renderJoyCodePanel();
      syncQuotaFold();
    }
  } catch (e) {
    JOYCODE_STATE.status = null;
  }
}

function fillJoyCodeAccounts() {
  const acct = acctFor(JOYCODE_STATE, 1);
  const el = document.querySelector('#joycode-panel .pat-pkg-name');
  if (acct && el) el.textContent = acct.display_name || acct.id;
}

function loadJoyCodeAccounts() {
  return acctLoad({
    pid: 'joycode',
    nameOf: a => a.display_name || a.id,
    render: renderJoyCodePanel,
    fill: fillJoyCodeAccounts,
  }, JOYCODE_STATE);
}
