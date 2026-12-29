// ---- 账号管理弹窗（跨通道：全部本地账号 + 删除）----
// 痛点（owner）：「登录失效的账号在额度列表里看不到，所以更没法删掉」。
// 额度页各通道面板按 quota.items 分组渲染，某个号额度查不到（query_failed）时
// 不一定单独成卡，于是失效号在列表里看不见、也就点不到删除按钮。
//
// 这个弹窗的数据源是 GET /ui/api/accounts：**按本地账号索引**列每个通道的
// 全部账号（不看额度查询结果），所以 token 缺失、刷新失败、冷却中的号全在。
//
// 删除走 POST /ui/api/accounts/delete（channel + id，统一回包含该通道最新
// 账号快照与重查后的额度快照 quota）。删除成功后：
//   - 弹窗列表就地移除该行（不重开、不整页刷新）；
//   - 该通道的全局账号快照数组同步改掉（面板下一次渲染用的是新快照）；
//   - quota 并进 BENEFITS、只重绘**该通道**面板（不 refreshAll()——那会把
//     整页 benefits 重拉一遍、所有通道的卡都重新 loading/闪一遍）。
// 不支持删除的通道（dumate / joycode 复用本机登录态；comate 是整 License）
// 置灰并写明原因，绝不静默调 no-op。

let ACCT_MGR = null;   // 弹窗状态：{channels, busy, error, loaded}
let ACCT_MGR_BUSY = false;  // 删除/刷新在途：忽略重复点按
let ACCT_MGR_DELETING = null;  // 正在删的 key `${channel}:${id}`

/** pid → 该通道面板的「重绘函数」（quota 合并后只重绘这一个面板）。
 *  intl 通道也有自己的面板；comate/joycode 的账号状态另由 load* 兜底。 */
const ACCT_MGR_RENDER = {
  codebuddy: 'renderCodebuddyPanel',
  codebuddyintl: 'renderCodebuddyIntlPanel',
  'agy-safe': 'renderAgySafePanel',
  trae: 'renderTraePanel',
  traeintl: 'renderTraeIntlPanel',
  kimi: 'renderKimiPanel',
  raccoon: 'renderRaccoonPanel',
  codex: 'renderCodexPanel',
  copilot: 'renderCopilotPanel',
  qoder: 'renderQoderPanel',
  qoderintl: 'renderQoderIntlPanel',
  antigravity: 'renderAntigravityPanel',
  comate: 'renderComatePanel',
  joycode: 'renderJoyCodePanel',
  kiro: 'renderKiroPanel',
  codearts: 'renderCodeArtsPanel',
  inkstone: 'renderInkstonePanel',
  traepat: 'renderTraepatPanel',
  runninghub: 'renderRunningHubPanel',
};

/** 该通道账号面板的「重新拉账号快照」函数（删后同步全局快照数组）。
 *  只调用那些有独立 loader 的；comate 的 loadComateStatus 在 COMATE_STATE 上。 */
const ACCT_MGR_LOADER = {
  codebuddy: 'loadCodebuddyAccounts',
  codebuddyintl: 'loadCodebuddyIntlAccounts',
  'agy-safe': 'loadAgySafeAccounts',
  trae: 'loadTraeAccounts',
  kimi: 'loadKimiAccounts',
  raccoon: 'loadRaccoonAccounts',
  codex: 'loadCodexAccounts',
  copilot: 'loadCopilotAccounts',
  qoder: 'loadQoderAccounts',
  qoderintl: 'loadQoderIntlAccounts',
  antigravity: 'loadAntigravityAccounts',
  kiro: 'loadKiroAccounts',
  inkstone: 'loadInkstoneAccounts',
  traepat: 'loadTraepatAccounts',
};

/** 删号后「该通道额度快照」的轻量补拉（响应没带 ``quota`` 时的兜底）。
 *
 *  为什么必须补这一发：删号接口在重查失败/旧服务下不带 ``quota``，前端只重绘
 *  本面板的话被删账号的卡还在 ``BENEFITS`` 里挂着（旧快照），要等下一轮
 *  60s 轮询才消失——用户看到的就是「删了还在」。这里只拉**这一个通道**的
 *  额度快照（``/ui/api/benefits/provider/{pid}``，走单通道接口、不碰别的通道），
 *  把结果并回 ``BENEFITS`` 后重绘该通道面板；绝不 ``refreshAll()``（那会把
 *  /ui/api/benefits 整包重拉、所有通道一起 loading/闪屏）。
 *
 *  ⚠️ 这一发是**后台跑**的，不能等它再重绘：删号接口已作废该通道额度缓存，
 *  单通道接口会同步重查上游（最慢几十秒）——等它的话删号后要卡很久面板才变。
 *  所以调用方先立刻重绘一次（快照里摘掉被删号 / 渠道自己本地摘），这里拿到
 *  新快照后再补一次重绘。
 *
 *  返回 true=拿到了新条目；false=没拿到（接口缺失/失败），调用方保留现状。 */
async function _acctMgrRefreshChannelQuota(pid) {
  if (!pid || typeof BENEFITS === 'undefined' || !BENEFITS) return false;
  try {
    const entry = await api('/ui/api/benefits/provider/' + encodeURIComponent(pid));
    if (!entry || entry.id !== pid || !BENEFITS || !Array.isArray(BENEFITS.providers)) return false;
    acctMergeProviderSnapshot(entry);
    return true;
  } catch (e) {
    return false;  // 静默：下一轮轮询会补上
  }
}

/** 删号响应没带 ``quota`` 时，先在旧快照里把该账号的额度块摘掉（立刻重绘用）。
 *
 *  只认带 ``… #N · …`` 前缀的条目（各通道多账号额度标签都以展示序号编号，
 *  ``#N`` 与账号快照的 ``index`` 同源）；被删号的块摘掉、排在它后面的
 *  ``#N`` 前移一位。无编号条目（汇总说明条等）原样留着。
 *
 *  ``acct.index`` 缺失（个别通道账号不带 index）时不猜——交给后台补拉。
 *  返回是否改了快照。 */
function _acctMgrDropAccountFromQuota(channel, acct) {
  if (typeof BENEFITS === 'undefined' || !BENEFITS) return false;
  const idx = acct && acct.index != null ? Number(acct.index) : null;
  if (idx == null || !Number.isFinite(idx)) return false;
  const entry = (BENEFITS.providers || []).find(p => p && p.id === channel);
  const q = entry && entry.quota;
  if (!q || !Array.isArray(q.items)) return false;
  let changed = false;
  const out = [];
  for (const it of q.items) {
    const label = it && typeof it.label === 'string' ? it.label : '';
    // 「<前缀> #N · <子项>」或「<前缀> #N · 额度查询失败」都匹配
    const m = label.match(/^(.*?)#(\d+)(\s*·\s*.*)$/);
    if (!m) { out.push(it); continue; }
    const oldIdx = Number(m[2]);
    if (oldIdx === idx) { changed = true; continue; }
    const ni = oldIdx > idx ? oldIdx - 1 : oldIdx;
    if (ni !== oldIdx) {
      out.push(Object.assign({}, it, {label: `${m[1]}${ni}${m[3]}`}));
      changed = true;
    } else {
      out.push(it);
    }
  }
  if (!changed) return false;
  entry.quota = Object.assign({}, q, {items: out});
  return true;
}

/** 账号状态小标签（token / 冷却 / 凭据失效 / 额度失败 / 下线）。
 *  返回 [{cls,text}]，cls 是 tag 的修饰（ok/warn/bad）。
 *
 *  判定顺序：**凭据失效**（cred_invalid，红）→ **额度查询失败**（quota_error，
 *  黄）→ 冷却/封禁/下线 → 都没有才「正常」。与额度面板说同一件事——面板写
 *  「N/M 个账号取不到额度（#5）」时，这里绝不能还是绿色「正常」。 */
function _acctMgrBadges(a, ch) {
  const out = [];
  const pid = ch && ch.id;
  if (a.token === 'missing') out.push({cls: 'bad', text: 'token 缺失'});
  else if (a.token === 'expiring') out.push({cls: 'warn', text: 'token 将过期'});
  if (a.cred_invalid) out.push({cls: 'bad', text: '登录失效·需重登'});
  else if (a.quota_error) out.push({cls: 'warn', text: '额度查询失败'});
  for (const c of a.cooling || []) {
    const left = Number(c.minutes_left) || 0;
    const human = left >= 120 ? (left / 60).toFixed(1) + 'h' : Math.round(left) + 'min';
    if (c.kind === 'blacklist') out.push({cls: 'bad', text: `疑似拉黑 剩${human}`});
    else if (c.kind === 'cred') continue;  // 凭据失效已由 cred_invalid 单独成标
    else out.push({cls: 'warn', text: `${c.kind === 'quota' ? '额度' : '账号'}冷却 剩${human}`});
  }
  if (a.banned) out.push({cls: 'bad', text: '平台封禁'});
  // 下线状态（disabled_accounts 键形如 `${pid}:${id}`；region 子面板用各自 pid）
  const disabled = (typeof DISABLED_ACCOUNTS !== 'undefined' ? DISABLED_ACCOUNTS : []) || [];
  if (pid && disabled.includes(`${pid}:${a.id}`)) out.push({cls: 'warn', text: '已下线'});
  if (!out.length) out.push({cls: 'ok', text: '正常'});
  return out;
}

function _acctMgrRow(ch, a) {
  const hasId = a.id != null && String(a.id).trim() !== '';
  const name = a.display_name || a.alias || a.nickname || a.name || a.id || '';
  const subBits = [];
  if (a.region) subBits.push(a.region === 'cn' ? 'CN 区' : (a.region === 'global' ? 'Global 区' : a.region));
  if (a.index != null && ch && /#|多账号/.test(String(ch.name || '')) === false) subBits.push('#' + a.index);
  const badges = _acctMgrBadges(a, ch).map(b =>
    `<span class="tag ${b.cls}" style="font-size:10px;padding:0 4px">${esc(b.text)}</span>`).join('');
  const canDel = !!(ch.can_delete && hasId);
  const delBtn = canDel
    ? `<button class="ghost danger am-del" title="删除该账号（凭据一并移除）" ` +
      `onclick="accountManagerDelete('${esc(ch.id)}','${esc(a.id)}',this)">删除</button>`
    : (hasId
      ? `<button class="ghost" disabled title="${esc(ch.unsupported_reason || '该通道不支持删除账号')}">删除</button>`
      : '');
  const delKey = `${ch.id}:${a.id}`;
  const deleting = ACCT_MGR_DELETING === delKey;
  return `<div class="am-row" data-am-channel="${esc(ch.id)}" data-am-id="${esc(a.id)}">
      <div class="am-row-main">
        <span class="am-name">${esc(name)}</span>
        <span class="am-badges">${badges}</span>
        ${subBits.length ? `<span class="am-sub">${esc(subBits.join(' · '))}</span>` : ''}
        ${a.id && String(a.id) !== String(name)
          ? `<span class="am-id mono">${esc(a.id)}</span>` : ''}
      </div>
      <span class="am-act">${deleting ? '<span class="muted">删除中…</span>' : delBtn}</span>
    </div>`;
}

function _acctMgrChannel(ch) {
  const accts = (ch.accounts || []);
  const rows = accts.map(a => _acctMgrRow(ch, a)).join('');
  const note = ch.error
    ? `<div class="muted" style="color:var(--err);font-size:12px;padding:4px 0">读取失败：${esc(ch.error)}</div>`
    : (ch.unsupported_reason
      ? `<div class="muted" style="font-size:11px;padding:4px 0 2px">${esc(ch.unsupported_reason)}</div>` : '');
  const empty = !accts.length && !ch.error
    ? '<div class="muted" style="font-size:12px;padding:4px 0">暂无本地账号</div>' : '';
  return `<div class="am-group" data-am-group="${esc(ch.id)}">
      <div class="am-group-head">
        <span class="am-group-name">${esc(ch.name || ch.id)}</span>
        <span class="tag" style="font-size:10px;padding:0 4px">${accts.length}</span>
        ${ch.can_delete ? '' : '<span class="muted" style="font-size:10px">不支持删除</span>'}
      </div>
      ${note}${rows}${empty}
    </div>`;
}

function renderAccountManager() {
  const box = document.getElementById('account-manager-list');
  if (!box || !ACCT_MGR) return;
  const channels = (ACCT_MGR.channels || []).filter(ch => (ch.accounts || []).length || ch.error || ch.can_delete);
  if (ACCT_MGR.error) {
    box.innerHTML = `<div class="empty" style="color:var(--err);padding:14px 0">账号列表读取失败：${esc(ACCT_MGR.error)}</div>`;
    return;
  }
  if (ACCT_MGR.loading) {
    box.innerHTML = '<div class="empty" style="padding:14px 0">加载中…</div>';
    return;
  }
  const total = channels.reduce((n, ch) => n + ((ch.accounts || []).length), 0);
  box.innerHTML =
    `<div class="muted" style="font-size:12px;margin:0 0 8px">` +
    `共 ${total} 个本地账号（按通道分组，含登录失效 / 额度查不到的号）。` +
    `状态 = 本地凭据 + 额度面板最近一次查询结果（读缓存，不重查上游）；` +
    `额度面板的「N/M 个账号取不到额度」会同步标在这里。` +
    `删除会移除本机凭据，不可恢复。</div>` +
    channels.map(_acctMgrChannel).join('');
  if (!channels.length) {
    box.innerHTML += '<div class="empty" style="padding:14px 0">没有本地账号</div>';
  }
}

/** 打开「账号管理」弹窗（拉一次 /ui/api/accounts）。 */
async function openAccountManager() {
  ACCT_MGR = {channels: [], loading: true, error: null};
  document.getElementById('modal-title').textContent = '账号管理';
  document.getElementById('modal-body').innerHTML =
    '<div id="account-manager-list"><div class="empty" style="padding:14px 0">加载中…</div></div>';
  setModalFoot(
    '<button class="ghost" onclick="accountManagerRefresh()">↻ 刷新</button>' +
    '<button class="ghost" onclick="closeModal()">关闭</button>');
  document.getElementById('overlay').classList.add('show');
  await accountManagerRefresh();
}

/** 只重渲染弹窗列表（从服务端重读 /ui/api/accounts）。 */
async function accountManagerRefresh() {
  if (!ACCT_MGR) ACCT_MGR = {channels: [], loading: true, error: null};
  ACCT_MGR.loading = true;
  ACCT_MGR.error = null;
  renderAccountManager();
  try {
    const r = await api('/ui/api/accounts');
    ACCT_MGR.channels = r.channels || [];
    ACCT_MGR.loading = false;
  } catch (e) {
    ACCT_MGR.error = (e && e.message) ? e.message : String(e);
    ACCT_MGR.loading = false;
  }
  renderAccountManager();
}

/** 删一个账号：二次确认 → POST /ui/api/accounts/delete → 就地更新弹窗列表 +
 *  该通道面板（不整页 refreshAll）。 */
async function accountManagerDelete(channel, id, btnEl) {
  const ch = ((ACCT_MGR && ACCT_MGR.channels) || []).find(c => c.id === channel);
  // 前端双保险：不支持删除的通道不调删除接口（后端也会 400 拒掉）
  if (!ch || !ch.can_delete) {
    toast('该通道不支持删除账号', true);
    return;
  }
  if (ACCT_MGR_BUSY || ACCT_MGR_DELETING) return;
  const acct = ((ch && ch.accounts) || []).find(a => String(a.id) === String(id));
  const name = (acct && (acct.display_name || acct.alias || acct.nickname || acct.name)) || id;
  if (!(await confirmAccountDelete({
    title: `删除账号 · ${(ch && ch.name) || channel}`,
    name,
    extra: '该账号的本地凭据会一并移除，转发不再使用它；需要时可重新登录 / 导入。',
    yes: '删除该账号',
  }))) return;
  ACCT_MGR_DELETING = `${channel}:${id}`;
  ACCT_MGR_BUSY = true;
  renderAccountManager();
  try {
    const r = await api('/ui/api/accounts/delete', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({channel, id}),
    });
    // 1) 弹窗列表就地替换为该通道最新账号（不重开弹窗，避免滚动位置丢）
    if (ch && r && Array.isArray(r.accounts)) {
      ch.accounts = r.accounts;
    } else if (ch) {
      ch.accounts = (ch.accounts || []).filter(a => String(a.id) !== String(id));
    }
    // 2) 该通道额度快照合并 + 只重绘该面板
    //    正常：后端删除路由作废该通道额度缓存并重查，响应带回 ``quota``。
    //    兜底：响应没带 quota（旧服务/重查失败/该通道没接这套）时，先在旧快照
    //    里本地摘掉被删账号（立刻重绘，用户马上看到卡消失），再**后台**拉一次
    //    该通道单通道快照（/ui/api/benefits/provider/{pid}，不碰别的通道、不
    //    整页 refreshAll），回来再补一次重绘——不等它，因为缓存刚被作废，
    //    单通道接口会同步重查上游（慢的时候几十秒）。
    if (r && r.quota) acctMergeProviderSnapshot(r.quota);
    else _acctMgrDropAccountFromQuota(channel, acct);
    const renderName = ACCT_MGR_RENDER[channel];
    const renderFn = renderName && typeof globalThis[renderName] === 'function' ? globalThis[renderName] : null;
    if (renderFn) {
      renderFn();
      if (typeof syncQuotaFold === 'function') syncQuotaFold();
    }
    // 3) 同步该通道的全局账号快照数组（面板下次渲染不闪回旧账号）
    const loaderName = ACCT_MGR_LOADER[channel];
    const loader = loaderName && typeof globalThis[loaderName] === 'function' ? globalThis[loaderName] : null;
    if (loader) {
      // loader 内部带 acctFetch 去重 + 数据没变早退；这里等它落定即可
      try { await loader(); } catch (e) { /* 快照回填失败不影响删除结果 */ }
    }
    toast(`${name} 已删除`);
    // 4) 后台补拉该通道新快照（响应没带 quota 的那条路径）：拿到就再重绘一次。
    if (!(r && r.quota)) {
      _acctMgrRefreshChannelQuota(channel).then(ok => {
        if (!ok) return;
        if (typeof renderFn === 'function') {
          renderFn();
          if (typeof syncQuotaFold === 'function') syncQuotaFold();
        }
      }).catch(() => {});
    }
  } catch (e) {
    toast('删除失败：' + (e && e.message ? e.message : e), true);
    // 失败后重拉一次，避免本地列表与实际不一致
    try { await accountManagerRefresh(); } catch (_) {}
  } finally {
    ACCT_MGR_DELETING = null;
    ACCT_MGR_BUSY = false;
    ACCT_CONFIRM_OPEN = false;
    renderAccountManager();
  }
}
