// ---- COMATE 面板：自动发现或导入已有的官方 License，不伪装浏览器 OAuth ----
const COMATE_STATE = { status: null, saving: false };

function _comateSource(source) {
  return ({env: '环境变量', cli: '官方 CLI', zulu: 'Comate IDE', ui: '手动导入', state: '本机保存'})[source] || source || '未知';
}

function renderComatePanel() {
  const panel = document.getElementById('comate-panel');
  if (!panel) return;
  const cm = (BENEFITS.providers || []).find(p => p.id === 'comate' && !p.disabled && p.quota && p.quota.supported);
  if (!cm) { panel.innerHTML = ''; return; }
  // 30 秒额度刷新不能把用户正在粘贴的 License 清掉，也不能抢走输入焦点。
  if (document.activeElement && document.activeElement.id === 'comate-license') return;
  const st = COMATE_STATE.status;
  const ready = !!(st && st.ready);
  const items = ready ? (cm.quota.items || []) : [];
  const headSum = quotaHeadSum({items});
  const fold = quotaProviderFold(ready ? items : null, 'comate');
  const stateText = st ? (ready ? `已配置 · ${_comateSource(st.source)}` : '未配置') : '检测中…';
  const account = ready ? (st.display_name || st.account_id) : '本机 Comate 账号';
  panel.innerHTML = `
    <div class="chart-card" style="margin-top:14px">
      <div class="pat-head">
        <span class="name">文心快码 (Comate)</span>
        <span class="tag">云端直连 · 无需常驻客户端</span>${fold.badge}
        <span class="pat-head-mid"><span class="muted" style="font-size:11px">
          <i style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${ready ? 'var(--ok)' : 'var(--warn)'}"></i>
          ${esc(stateText)}
        </span></span>
        <span class="pat-head-actions">${fold.toggle}${providerRefreshButton('comate')}</span>
      </div>
      ${fold.bodyStart}<div class="pat-quota-grid"><div class="pat-pkg">
        <span class="pat-pkg-name">${esc(account)}</span>
        ${ready ? `<div class="muted" style="font-size:11px;margin:4px 0 8px">账号标识 ${esc(st.account_id)} · 来源 ${esc(_comateSource(st.source))}</div>` : ''}
        ${ready
          ? `${headSum ? `<div style="display:flex;align-items:center;margin:0 0 6px">${headSum}</div>` : ''}${quotaItemsHtml(items, 'comate') || '<div class="muted" style="font-size:11px;padding:4px 0">该账号暂无可查询的日用量；不影响对话转发。</div>'}`
          : `<div class="muted" style="font-size:11px;line-height:1.6;padding:5px 0">${esc(st && st.hint || '正在检查本机 Comate 登录态…')}</div>`}
        <form onsubmit="return importComateLicense(event)" style="margin-top:10px;display:flex;gap:7px;flex-wrap:wrap">
          <input id="comate-license" name="license" type="password" autocomplete="off" spellcheck="false"
                 placeholder="粘贴已取得的 Comate License" style="flex:1;min-width:220px" />
          <button type="submit" ${COMATE_STATE.saving ? 'disabled' : ''}>${COMATE_STATE.saving ? '保存中…' : (ready ? '更换 License' : '导入 License')}</button>
          ${ready && st.source !== 'env' ? '<button type="button" onclick="deleteComateLicense()">删除本机保存值</button>' : ''}
        </form>
        <div class="muted" style="font-size:11px;line-height:1.5;margin-top:7px">
          这里不是网页登录：首次 License 仍需从官方 Comate / Zulu CLI 登录取得。保存后客户端可关闭或卸载；凭据仅本机 0600 保存，不回显。
          ${st && st.source === 'env' ? '<br>当前 COMATE_LICENSE 环境变量优先，删除本机保存值不会改变正在使用的环境变量。' : ''}
        </div>
      </div></div>${fold.bodyEnd}
    </div>`;
  loadComateStatus();
}

async function loadComateStatus() {
  try {
    const prev = COMATE_STATE.status;
    const next = await api('/ui/api/comate/account');
    COMATE_STATE.status = next;
    if (JSON.stringify(prev) !== JSON.stringify(next)) {
      renderComatePanel();
      syncQuotaFold();
    }
  } catch (_) { COMATE_STATE.status = null; }
}

async function importComateLicense(event) {
  event.preventDefault();
  const input = document.getElementById('comate-license');
  const license = (input.value || '').trim();
  if (!license) { toast('请先粘贴从官方客户端取得的 License', true); return false; }
  COMATE_STATE.saving = true;
  const submit = event.target.querySelector('button[type="submit"]');
  if (submit) submit.disabled = true;
  try {
    COMATE_STATE.status = await api('/ui/api/comate/account', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({license}),
    });
    input.value = '';
    toast('Comate License 已安全保存；无需保持客户端运行');
    await loadBenefits();
  } catch (e) { toast('导入失败：' + e.message, true); }
  finally {
    COMATE_STATE.saving = false;
    renderComatePanel();
    syncQuotaFold();
  }
  return false;
}

async function deleteComateLicense() {
  const st = COMATE_STATE.status;
  if (!st || !st.account_id) return;
  if (!confirm('删除本机保存的 Comate License？官方客户端里的登录态不受影响。')) return;
  try {
    COMATE_STATE.status = await api('/ui/api/comate/account', {
      method: 'DELETE', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({id: st.account_id}),
    });
    toast('已删除本机保存值');
    await loadBenefits();
    renderComatePanel();
  } catch (e) { toast('删除失败：' + e.message, true); }
}
