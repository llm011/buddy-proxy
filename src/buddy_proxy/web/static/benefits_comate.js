// ---- COMATE 面板：自动发现或导入已有的官方 License，不伪装浏览器 OAuth ----
const COMATE_STATE = { status: null, saving: false };

function _comateSource(source) {
  return ({env: '环境变量', cli: '官方 CLI', zulu: 'Comate IDE', ui: '手动导入', state: '本机保存'})[source] || source || '未知';
}

/** 一个账号此刻能不能用（与「还剩多少额度」是两件事）。
 *
 *  冷却优先：它是 failover 的内存态，转发刚撞过 401/429 才会有，而额度快照要缓存
 *  几分钟——只看探针会把「刚被限流」显示成可用，用户接着发又撞一次墙。
 *  ``unknown``（网络/响应异常）绝不能画成「不可用」：一次抖动把好号标红，用户就
 *  会去删号重登。只有上游**明确拒绝**才是不可用。
 */
function _comateAvailability(acct, probe) {
  // 严格判 true：别家通道的同名字段是数组，这里只认 comate 自己的布尔值。
  if (acct && acct.cooling === true) {
    return {cls: 'bad', text: `冷却中 ${acct.minutes_left}min · 暂不可用`};
  }
  if (!probe) return {cls: '', text: '状态检测中…'};
  if (probe.state === 'rejected') return {cls: 'bad', text: '不可用'};
  if (probe.state === 'unknown') return {cls: 'warn', text: '状态未知'};
  return {cls: 'ok', text: '可用'};
}

// inHeading：放进 .acct-plan-heading 时要带 no-nat，否则两三个字的短徽标会被
// 「五字下限」（给 codebuddy 订阅标签量的）撑成一块空白。
function _comateBadge(avail, inHeading) {
  const dot = avail.cls ? `<i style="display:inline-block;width:6px;height:6px;border-radius:50%;background:currentColor;margin-right:4px;vertical-align:1px"></i>` : '';
  return `<span class="tag ${avail.cls}${inHeading ? ' no-nat' : ''}" data-comate-state="${avail.cls || 'pending'}">${dot}${esc(avail.text)}</span>`;
}

function renderComatePanel() {
  const panel = document.getElementById('comate-panel');
  if (!panel) return;
  const cm = (BENEFITS.providers || []).find(p => p.id === 'comate' && !p.disabled && p.quota && p.quota.supported);
  if (!cm) { panel.innerHTML = ''; return; }
  const st = COMATE_STATE.status;
  const ready = !!(st && st.ready);
  const items = ready ? (cm.quota.items || []) : [];
  // 额度查不到 ≠ 没额度。传 [] 会被 quotaProviderExhausted 判成「全部耗尽」，
  // 于是正在正常转发的中转站顶着「无剩余额度」红标并自动收起面板（用户
  // 2026-12-03 报障）。只有**确实拿到条目**时才让折叠逻辑判定余额；查不到
  // （daily_cost 回 data:null、没配网页 Cookie）按未知处理：不折叠、不挂角标。
  const fold = quotaProviderFold(items.length ? items : null, 'comate');
  const quotaMsg = items.length ? '' : (cm.quota.message || '额度暂不可查询，不影响转发。');
  const stateText = st ? (ready ? `已配置 ${st.accounts.length} 个账号 · 自动换号` : '未配置') : '检测中…';
  const probes = (cm.quota && cm.quota.accounts) || [];
  const accounts = ready ? (st.accounts || []) : [];
  // 通道级条目（网页余额，account_id 为空）不属于任何一个 License：多账号时
  // 按账号过滤会把它整个丢掉，用户配了 Cookie 却一条余额都看不到。单独成卡。
  const channelItems = items.filter(q => !q.account_id);
  const cardHtml = a => {
    const probe = probes.find(x => x.account_id === a.id)
      || probes.find(x => x.index === a.index);
    const avail = _comateAvailability(a, probe);
    const mine = items.filter(q => q.account_id === a.id || (!q.account_id && (st.accounts.length === 1 || q.label.startsWith(`Comate #${a.index} `))));
    const note = probe && probe.note
      ? `<div class="muted" style="font-size:11px;padding:2px 0 4px">${esc(probe.note)}</div>` : '';
    return `<div class="pat-pkg" data-comate-account="${esc(a.id)}">
      <span class="acct-plan-heading"><span class="pat-pkg-name">#${a.index} ${esc(a.name)}</span>${_comateBadge(avail, true)}<button type="button" class="ghost" title="添加 License / 保存网页 Cookie" style="margin-left:auto;flex:0 0 auto" onclick="openComateConfig()">配置</button></span>
      <div class="muted" style="font-size:11px;margin:4px 0 8px">${esc(a.id)} · ${esc(_comateSource(a.source))}</div>
      ${quotaItemsHtml(mine, 'comate') || (note ? '' : `<div class="muted" style="font-size:11px;padding:4px 0">${esc(quotaMsg)}</div>`)}
      ${note}
      ${acctToolbar('comate', {acct: a, buttons:
        (a.persistent ? acctMoveButtons('comate',
          (st.accounts || []).filter(x => x.persistent).findIndex(x => x.id === a.id) + 1,
          (st.accounts || []).filter(x => x.persistent).length, a.id) : '') +
        `<button type="button" class="ghost" onclick="renameComateAccount('${esc(a.id)}')">别名</button>` +
        (a.persistent ? `<button type="button" class="ghost" onclick="deleteComateLicense('${esc(a.id)}')">删除</button>` : '')})}
      ${a.persistent ? '' : '<span class="tag">环境变量</span>'}
    </div>`;
  };
  const channelHtml = channelItems.length && accounts.length > 1
    ? `<div class="pat-pkg" data-comate-channel="web">
        <span class="pat-pkg-name">网页登录账号</span>
        <div class="muted" style="font-size:11px;margin:4px 0 8px">来自 comate.baidu.com 的 Cookie，不属于上面任何一个 License</div>
        ${quotaItemsHtml(channelItems, 'comate')}
      </div>` : '';
  panel.innerHTML = `
    <div class="chart-card" style="margin-top:14px">
      <div class="pat-head" role="button" tabindex="0" onclick="quotaProviderHeaderClick(event, this)" onkeydown="quotaProviderHeaderKey(event, this)">
        <span class="name">文心快码 (Comate)</span>
        <span class="tag">云端直连 · 无需常驻客户端</span>${fold.badge}
        <span class="pat-head-mid"><span class="muted" style="font-size:11px">
          <i style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${ready ? 'var(--ok)' : 'var(--warn)'}"></i>
          ${esc(stateText)}
        </span></span>
        <span class="pat-head-actions">${accounts.length ? '' : '<button type="button" class="ghost" title="添加 License / 保存网页 Cookie" onclick="openComateConfig()">配置</button>'}${providerRefreshButton('comate')}${fold.toggle}</span>
      </div>
      ${fold.bodyStart}<div class="pat-quota-grid">
        ${accounts.length ? accounts.map(cardHtml).join('') : `<div class="pat-pkg"><div class="muted">${esc(st && st.hint || '正在检查本机 Comate 登录态…')}</div></div>`}
        ${channelHtml}
      </div></div>${fold.bodyEnd}
    </div>`;
  loadComateStatus();
}

// License / Cookie 表单放在弹窗里，由账号卡右上角的「配置」按钮打开。
// 2026-12-13 用户报障：表单原来占着面板右侧一整张卡片，把账号额度挤到一边。
// 弹窗在 #overlay 里，不在 #comate-panel 内，所以 30 秒额度刷新重画面板不会
// 把用户正在粘贴的凭据清掉——这也是为什么 renderComatePanel 不再需要焦点守卫
// （旧版输入框就在面板里，一重画就被清空）。
function _comateConfigHtml() {
  const st = COMATE_STATE.status;
  const cookieState = st && st.web_cookie && st.web_cookie.present
    ? (st.web_cookie.expired
      ? '<span style="color:var(--err)">网页 Cookie 已失效（官方接口拒绝），请重新粘贴</span>'
      : `<span style="color:var(--ok)">已保存网页 Cookie（来源 ${esc(_comateSource(st.web_cookie.source || 'state'))}）</span>`)
    : '<span style="color:var(--warn)">未保存网页 Cookie，额度显示「不可查询」而不是 0</span>';
  return `
    <form onsubmit="return importComateLicense(event)" style="display:flex;gap:7px;flex-wrap:wrap">
      <input id="comate-license" name="license" type="password" autocomplete="off" spellcheck="false"
             placeholder="粘贴已取得的 Comate License" style="flex:1;min-width:220px" />
      <button type="submit" class="primary" ${COMATE_STATE.saving ? 'disabled' : ''}>${COMATE_STATE.saving ? '保存中…' : '添加 License'}</button>
    </form>
    <div class="muted" style="font-size:11px;line-height:1.5;margin-top:7px">
      新账号追加到池，不替换旧账号；401/429 在输出前自动换号。首次 License 仍需官方 Comate / Zulu CLI 登录取得。
      这里不是网页登录；保存后客户端可关闭或卸载，凭据仅本机 0600 保存，不回显。
      ${st && st.source === 'env' ? '<br>COMATE_LICENSE 是最高优先级临时账号，不会删除本机保存池。' : ''}
    </div>
    <div class="muted" style="font-size:11px;line-height:1.5;margin-top:14px;border-top:1px dashed var(--line,#2a2f3a);padding-top:12px">
      <b>积分明细</b>：官方余额与逐笔消耗走 comate.baidu.com 的网页登录态，不是 License——
      License 只能查到常为空的日用量。当前${cookieState}。
    </div>
    <form onsubmit="return saveComateCookie(event)" style="margin-top:7px;display:flex;gap:7px;flex-wrap:wrap">
      <input id="comate-cookie" type="password" autocomplete="off" spellcheck="false"
             placeholder="粘贴 comate.baidu.com 的 Cookie（用于积分余额与消耗明细）" style="flex:1;min-width:220px" />
      <button type="submit" class="primary">保存 Cookie</button>
      ${st && st.web_cookie && st.web_cookie.present
        ? '<button type="button" class="ghost" onclick="clearComateCookie()">清除</button>' : ''}
    </form>`;
}

function _comateConfigOpen() {
  const overlay = document.getElementById('overlay');
  const title = document.getElementById('modal-title');
  // 只认标题是「Comate 配置」的弹窗：别的弹窗（测试 / 明细）开着时不能去改它。
  return !!(overlay && overlay.classList.contains('show') && title
    && title.textContent === 'Comate 配置');
}

/** 弹窗开着时，状态刷新后重画正文（保留用户正在输入的草稿，不抢焦点）。 */
function _comateRefreshConfig() {
  if (!_comateConfigOpen()) return;
  const body = document.getElementById('modal-body');
  if (!body) return;
  // 先记住用户已经敲进去的内容，重画后再放回去。
  const draftLicense = (document.getElementById('comate-license') || {}).value || '';
  const draftCookie = (document.getElementById('comate-cookie') || {}).value || '';
  const focused = document.activeElement && document.activeElement.id;
  body.innerHTML = _comateConfigHtml();
  const lic = document.getElementById('comate-license');
  const ck = document.getElementById('comate-cookie');
  if (lic) lic.value = draftLicense;
  if (ck) ck.value = draftCookie;
  if (focused && document.getElementById(focused)) document.getElementById(focused).focus();
}

function openComateConfig() {
  document.getElementById('modal-title').textContent = 'Comate 配置';
  document.getElementById('modal-body').innerHTML = _comateConfigHtml();
  setModalFoot('');
  document.getElementById('overlay').classList.add('show');
  const input = document.getElementById('comate-license');
  if (input) input.focus();
}

async function saveComateCookie(event) {
  event.preventDefault();
  const input = document.getElementById('comate-cookie');
  const cookie = (input.value || '').trim();
  if (!cookie) { toast('请先粘贴 comate.baidu.com 的 Cookie', true); return false; }
  try {
    COMATE_STATE.status = await api('/ui/api/comate/web-cookie', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({cookie}),
    });
    input.value = '';
    toast('网页 Cookie 已保存；积分余额与消耗明细将按官方接口查询');
    await loadBenefits();
    closeModal();
  } catch (e) { toast('保存失败：' + e.message, true); }
  finally { renderComatePanel(); syncQuotaFold(); }
  return false;
}

async function clearComateCookie() {
  if (!confirm('清除保存的 Comate 网页 Cookie？删除后积分余额与消耗明细将不可查询（转发不受影响）。')) return;
  try {
    COMATE_STATE.status = await api('/ui/api/comate/web-cookie', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({cookie: ''}),
    });
    toast('已清除网页 Cookie');
    await loadBenefits();
    closeModal();
  } catch (e) { toast('清除失败：' + e.message, true); }
  finally { renderComatePanel(); syncQuotaFold(); }
  return false;
}

async function loadComateStatus() {
  try {
    const prev = COMATE_STATE.status;
    const next = await api('/ui/api/comate/account');
    COMATE_STATE.status = next;
    if (JSON.stringify(prev) !== JSON.stringify(next)) {
      renderComatePanel();
      syncQuotaFold();
      // 配置弹窗开着时也要跟着更新 Cookie 状态，否则看到的是打开那一刻的旧值。
      _comateRefreshConfig();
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
    closeModal();
  } catch (e) {
    toast('导入失败：' + e.message, true);
    // 失败时**不关**弹窗：用户粘贴的 License 还在框里，关掉就得重粘一遍。
    if (submit) { submit.disabled = false; submit.textContent = '添加 License'; }
  }
  finally {
    COMATE_STATE.saving = false;
    renderComatePanel();
    syncQuotaFold();
  }
  return false;
}

async function renameComateAccount(accountId) {
  const account = (COMATE_STATE.status.accounts || []).find(a => a.id === accountId);
  const alias = prompt('给这个 Comate 账号设置本地别名：', account ? account.alias || account.name : '');
  if (alias === null) return;
  try {
    COMATE_STATE.status = await api('/ui/api/comate/accounts/rename', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({id: accountId, alias}),
    });
    renderComatePanel();
  } catch (e) { toast('改名失败：' + e.message, true); }
}

async function deleteComateLicense(accountId) {
  if (!accountId) return;
  if (!confirm('删除这个本机保存的 Comate License？其它账号不受影响，官方客户端登录态也不会被修改。')) return;
  try {
    COMATE_STATE.status = await api('/ui/api/comate/account', {
      method: 'DELETE', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({id: accountId}),
    });
    toast('已删除本机保存值');
    await loadBenefits();
    renderComatePanel();
  } catch (e) { toast('删除失败：' + e.message, true); }
}

// Environment accounts cannot be reordered into the persistent license pool.
let COMATE_MOVING = false;
async function comateMoveAccount(idx, delta, id, pin) {
  if (COMATE_MOVING) return;
  COMATE_MOVING = true;
  try {
    const st = await api('/ui/api/comate/account');
    const ids = (st.accounts || []).filter(a => a.persistent).map(a => a.id);
    const at = ids.indexOf(id);
    const to = pin ? 0 : at + delta;
    if (at < 0 || to < 0 || to >= ids.length) return;
    const [moved] = ids.splice(at, 1);
    ids.splice(to, 0, moved);
    COMATE_STATE.status = await api('/ui/api/comate/accounts/order', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ids})});
    renderComatePanel();
    refreshAll();
  } catch (e) { toast('调整失败: ' + e.message, true); }
  finally { COMATE_MOVING = false; }
}
