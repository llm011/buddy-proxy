// ---- TRAE WORK 面板（qoder 同款布局：每账号一块，标题=账号名、副标题=区域/冷却，
//      ▲▼ 顺位 / ✕ 删除 / ✎ 改名 / ↻ 刷新）----
// 数据两路：额度走 /ui/api/benefits 里 trae 条目（label 带「Trae #N · 」前缀），
// 账号状态走 /ui/api/trae/accounts（纯本地不触网，failover.accounts_status）。
// trae 与 qoder 的结构差异：总额度条是 head_only（各权益包的合计），明细列表
// **不能相加**（权益包是总额度的拆分，sum 会重复计算）——合计行改用 head_only
// 那条自己的数字（quotaHeadSum 非 sum_items 分支正好「取第一条有数的」）。
// 签到仍在上方「各通道签到」卡里（supports_checkin=True），本面板只管额度。
let TRAE_ACCTS = null;   // 最近一次 accounts 快照；render 先用它，避免每 30s 闪回「Trae #N」
let TRAE_MOVING = false; // 面板账号操作（重排/删除）在途：期间忽略新的点按

function _trae_acct_for(idx) {
  // idx=null（单账号组名无 Trae #N 前缀）只在恰有一个账号时能对上
  if (!TRAE_ACCTS) return null;
  if (idx == null) return TRAE_ACCTS.length === 1 ? TRAE_ACCTS[0] : null;
  return TRAE_ACCTS.find(a => a.index === idx) || null;
}

// 套餐标记条目（免费 / Free plan / 会员 Pro·Lite·Ultra…）——它们是「这个账号
// 是什么套餐」，不是一笔可花可用的额度。免费套餐在上游只是一个带 end_time 的
// entitlement（`free_utc202611_<uid>`，quota 里全是 enable_solo_* 能力位、
// 没有任何数字），画成明细行就成了「免费 · 11-30 到期」——既和标题的 Free
// 徽标重复，又让人以为「免费也会到期」（2026-11-23 用户实报）。所以：
// 只有带真实额度数字的套餐条（如「会员 Lite 连续包月 剩 2000」）才进明细，
// 纯标记条只喂给标题徽标。
function _trae_is_plan_label(lbl) {
  const s = String(lbl || '').trim();
  if (!s) return false;
  if (s === '免费' || s === 'Free plan' || s === 'Free') return true;
  return /会员|Pro|Lite|Plus|Team|Ultra/i.test(s);
}

function _trae_has_quota_number(it) {
  return (it && (it.total != null || it.remaining != null || it.used != null)) || false;
}

function _trae_plan_badge(its) {
  if (!Array.isArray(its) || !its.length) return '';
  for (const it of its) {
    const lbl = String((it && it.label) || '').trim();
    if (!lbl || !_trae_is_plan_label(lbl)) continue;
    if (lbl === '免费' || lbl === 'Free plan' || lbl === 'Free') {
      // 免费套餐不标到期：上游的 end_time 只是本期免费额度的周期边界，
      // 不是「免费资格要过期了」，标上去只会制造焦虑。
      return '<span class="tag" style="margin-left:6px;opacity:.75">Free</span>';
    }
    const exp = it.expire_ts && typeof fmtExpireMmdd === 'function' ? fmtExpireMmdd(it.expire_ts) : '';
    const expTxt = exp ? ` · ${exp} 到期` : '';
    return `<span class="tag ok" style="margin-left:6px">${esc(lbl + expTxt)}</span>`;
  }
  return '';
}

function _trae_sub_html(a) {
  // 副标题：仅冷却（CN/海外已分面板展示，不再重复显示「CN 区」）。
  // 凭据失效（缺 rt / 上游 400/403 拒刷）：标红「凭据失效·需重登」，与冷却
  // 区分——这不是「稍后自动恢复」，用户要删号或重登才能修好。
  if (!a) return '';
  const inv = a.cred_invalid
    ? '<span class="tag" style="color:var(--danger);margin-left:6px">凭据失效·需重登</span>' : '';
  return acctSubHtml(Object.assign({}, a, { region: '' }), null, 'data-trae-sub') + inv;
}

// 失败账号的说明条（query_failed 逐账号，后端 label 带「Trae #N · 」前缀）：
// 画成一张**该账号的卡片**——标题=账号名、带 ✕ 删除按钮，让用户能直接处理
// 取不到额度的号（2026-12 实报：此前只有一条汇总 notice，8 个失效号删不掉也
// 重登不了）。不画进度条，只显示 remaining 文案。
function _trae_failed_card_html(it, pid) {
  // pid: 'trae' | 'traeintl'（海外账号卡用 traeintl 的按钮路由；与正常账号卡一致）
  const m = /^Trae(?: 海外版)? #(\d+)$/.exec((String(it.label || '').match(/^(.*?)\s*·/) || [])[1] || '');
  const idx = m ? Number(m[1]) : null;
  const acct = _trae_acct_for(idx);
  const p = pid || 'trae';
  const inv = !!it.cred_invalid || (acct && acct.cred_invalid);
  const delBtn = acct
    ? `<button class="ghost danger" title="${inv ? '删除该失效账号' : '删除该账号'}" ` +
      `onclick="traeDeleteAccount('${acct.id}')">✕</button>` : '';
  const rowBtns = acct
    ? acctToolbar(p, {acct, buttons: `${acctRenameButton(p, acct)}${acctDisableButton(p, acct)}${delBtn}`}) : '';
  const title = acct ? (acct.alias || acct.nickname || acct.id) : (it.label || '');
  return `<div class="pat-pkg" data-trae-failed="${idx || ''}">
      <span class="pat-pkg-name"${idx ? ` data-trae-idx="${idx}"` : ''}>${esc(title)}</span>
      ${_trae_sub_html(acct)}
      <div class="qitem" style="color:var(--warn)">${esc(it.remaining || '额度查询失败')}${inv ? '（需重登或删除）' : ''}</div>
      ${rowBtns}
    </div>`;
}

function _trae_move_btns(idx, n, id) {
  return acctMoveButtons('trae', idx, n, id);
}

function traeConfirmDelete(id) {
  const a = (TRAE_ACCTS || []).find(x => x.id === id);
  const name = (a && (a.alias || a.nickname || a.id)) || id;
  return confirmAccountDelete({
    title: '删除 Trae 账号',
    name,
    extra: '该账号的凭据文件一并移除，转发不再使用它。不再使用或凭据失效' +
      '（转发持续 401）的账号删掉后即不再白耗一轮 failover。',
  });
}

async function traeMoveAccount(idx, delta, id, pin) {
  if (TRAE_MOVING) return;
  TRAE_MOVING = true;
  try {
    if (!TRAE_ACCTS) {  // 按钮随额度数据先到、账号状态可能还没回：补一次快照
      // 这里**不走** acctFetch：加载器整个在飞去重，借到的可能是重排前那趟，
      // 拿旧顺序去算下一位次就挪错人了
      const r0 = await api('/ui/api/trae/accounts');
      TRAE_ACCTS = r0.accounts || [];
    }
    const accts = TRAE_ACCTS;
    if (id) {  // 按 id 校正到快照里的真实位次（面板重绘滞后时 idx 会过期）
      const at = accts.findIndex(a => a.id === id);
      if (at < 0) return;
      idx = at + 1;
    }
    const to = pin ? 1 : idx + delta;
    if (to < 1 || to > accts.length) return;
    const ids = accts.map(a => a.id);
    const [moved] = ids.splice(idx - 1, 1);
    ids.splice(to - 1, 0, moved);
    const r = await api('/ui/api/trae/accounts/order', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ids})});
    TRAE_ACCTS = r.accounts || [];
    const movedName = (accts.find(a => a.id === moved) || {}).nickname || moved;
    toast(`${movedName} 已移到顺位 #${to}`);
    refreshAll();
  } catch (e) { toast('调整失败: ' + e.message, true); }
  finally { TRAE_MOVING = false; }
}

async function traeDeleteAccount(id) {
  if (TRAE_MOVING) return;
  if (!(await traeConfirmDelete(id))) return;
  const a = (TRAE_ACCTS || []).find(x => x.id === id);
  const name = (a && (a.alias || a.nickname || a.id)) || id;
  TRAE_MOVING = true;
  try {
    const r = await api('/ui/api/trae/accounts/delete', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({id})});
    TRAE_ACCTS = r.accounts || [];
    toast(`${name} 已删除`);
    refreshAll();
  } catch (e) { toast('删除失败: ' + e.message, true); }
  finally {
    TRAE_MOVING = false;
    ACCT_CONFIRM_OPEN = false;
  }
}

function renderTraePanel() {
  const panel = document.getElementById('trae-panel');
  if (!panel) return;
  const trae = (BENEFITS.providers || []).find(p => p.id === 'trae' && !p.disabled);
  // 通道未注册（没加 --trae）或海外的 traeintl（独立 id）：整块不渲染
  if (!trae) { panel.innerHTML = ''; return; }
  if (trae.loading || trae.load_error) return renderQuotaLoadingCard(panel, 'Trae', 'Trae 订阅', trae);

  // 按「Trae #N」分组（label 形如「Trae #1 · 总额度」）。qoder 同款切法，
  // 两点差异：
  // - head_only 条（「总额度」= 各权益包合计）不进明细列表，但**要**用作
  //   合计行数字——quotaItemsHtml 跳过它、quotaHeadSum 非 sum_items 分支取
  //   「第一条有数的」正好是它（items[0]，后端按总额度在前排列）。
  // - 无数字条目分两种：带组前缀的（如「免费」包，只有到期日没有额度数字）
  //   归进各账号子卡片当一行明细（横贯全宽反而像独立告警——用户 2026-10-06
  //   反馈）；连前缀都没有的孤条（未登录说明等）才进 notices 横贯全宽。
  const groups = new Map();
  const planByGrp = new Map();  // grp -> 纯套餐标记条（只喂徽标，不进明细）
  const notices = [];
  const failedCards = [];  // query_failed 的**单账号**说明条（label 带「Trae #N · 」）：画成账号卡
  for (const it of (trae.quota && trae.quota.supported ? trae.quota.items : []) || []) {
    if (it.query_failed && /^Trae #\d+ · /.test(it.label || '')) {
      failedCards.push(it); continue;
    }
    if (it.query_failed ||
        (it.percent == null && it.used == null && it.label.indexOf(' · ') < 0)) {
      notices.push(it); continue;
    }
    if (it.head_only) {
      // head_only 条挂到「它前缀对应的组」的合计位；组还没出现就先攒着，
      // 循环结束后按 grp 补进去（后端顺序保证它在该组条目最前）
      const cut = it.label.indexOf(' · ');
      const grp = cut >= 0 ? it.label.slice(0, cut) : 'Trae';
      if (!groups.has(grp)) groups.set(grp, []);
      groups.get(grp).unshift(Object.assign({}, it, {
        label: cut >= 0 ? it.label.slice(cut + 3) : it.label}));
      continue;
    }
    const idx = it.label.indexOf(' · ');
    const grp = idx >= 0 ? it.label.slice(0, idx) : 'Trae';
    const sub = idx >= 0 ? it.label.slice(idx + 3) : it.label;
    if (!groups.has(grp)) groups.set(grp, []);
    // 纯套餐标记条（免费/Free plan，没有额度数字）：只喂标题徽标，不进明细。
    // 见 _trae_is_plan_label 的注释——画出来就是「免费 · 11-30 到期」那种
    // 既重复又吓人的行。单独攒在 planByGrp 里，不混进 groups（groups 直接
    // 喂 quotaItemsHtml，混进去就得在调用处过滤，破坏「各面板同构调用」）。
    if (_trae_is_plan_label(sub) && !_trae_has_quota_number(it)) {
      if (!planByGrp.has(grp)) planByGrp.set(grp, []);
      planByGrp.get(grp).push(Object.assign({}, it, {label: sub}));
      continue;
    }
    groups.get(grp).push(Object.assign({}, it, {label: sub}));
  }
  const n = Math.max(...[...groups.keys()]
    .map(g => g.match(/^Trae #(\d+)$/)).filter(Boolean).map(mm => Number(mm[1])), 1);
  const quotaHtml = [...groups.entries()].map(([grp, its]) => {
    const m = grp.match(/^Trae #(\d+)$/);
    const idx = m ? Number(m[1]) : null;
    const acct = _trae_acct_for(idx);
    const moveBtns = (m && n > 1) ? _trae_move_btns(idx, n, acct && acct.id) : '';
    const delBtn = acct
      ? `<button class="ghost danger" title="删除该账号（不再使用/凭据失效时）" ` +
        `onclick="traeDeleteAccount('${acct.id}')">✕</button>` : '';
    const renameBtn = acctRenameButton('trae', acct);
    // 「官方明细」按钮：拉 trae 官网 dashboard#usage 的会话级真实消耗，弹窗分页
    // 展示。**只 CN 区**：海外（growsg-normal）实测返回 total=0、是否真支持待
    // 确认有海外消耗的账号验证，先不给入口以免点了全是空态误导。
    const logsBtn = (acct && acct.region !== 'global')
      ? `<button class="ghost" title="查看该账号的官方消耗明细（会话级，最近 30 天）" ` +
        `onclick="openUsageLogs('trae','${acct.id}')">📜 明细</button>` : '';
    const rowBtns = acctToolbar('trae', {acct, buttons: `${renameBtn}${moveBtns}${acctDisableButton('trae', acct)}${logsBtn}${delBtn}`});
    // 合计行：总额度那条（head_only，unshift 到组首）单独供数——各权益包是
    // 它的明细不能相加，quotaHeadSum 走非 sum_items 分支取第一条有数的。
    const headSum = quotaHeadSum({items: its});
    // 徽标要同时看两组：有数字的套餐条留在 its 里（会员 Lite 那类带额度），
    // 纯标记条被摘到 planByGrp（免费套餐没有数字，画不了明细）。
    const planBadge = _trae_plan_badge(its.concat(planByGrp.get(grp) || []));
    const badgeRow = (planBadge || headSum)
      ? `<div style="display:flex;align-items:center;gap:6px;margin:2px 0 4px">${planBadge}${headSum}</div>`
      : '';
    return `
    <div class="pat-pkg">
      <span class="pat-pkg-name"${m ? ` data-trae-idx="${idx}"` : ''}>${esc(acct ? (acct.alias || acct.nickname || acct.id) : grp)}</span>
      ${_trae_sub_html(acct)}
      ${badgeRow}
      ${quotaItemsHtml(its, 'trae:' + grp)}
      ${rowBtns}
    </div>`;
  }).join('');
  const noticeHtml = notices.map(quotaItemHtml).join('');
  // 失败账号的卡片：query_failed 单账号条画成带 ✕ 删除/✎ 改名的账号卡，与
  // 正常账号的配额卡同屏（用户能直接处理失效号）。单独一张网格、排在正常
  // 账号卡后面。
  const failedHtml = failedCards.map(it => _trae_failed_card_html(it, 'trae')).join('');
  const multi = n > 1;

  // 有卡才有额度可看：一张卡都画不出来（没登录 / 查询失败）就收起整块明细，
  // 标题行留徽标与展开开关。失败账号卡也算「有卡」——不收起，否则用户看不到
  // 失效号也没法删。
  // 没登录 / 查询失败时没有任何账号卡，展开只剩一句空态：一并收起。
  const fold = quotaProviderFold((groups.size || failedCards.length || notices.length) ? trae.quota.items || [] : 'empty', 'trae');
  const gridHtml = (groups.size || failedCards.length)
    ? `<div class="pat-quota-grid">${quotaHtml}${failedHtml}</div>`
    : '<div class="empty" style="padding:12px 0">暂无账号额度数据（未登录：跑 <span class="mono">buddy login trae</span>）</div>';
  panel.innerHTML = `
    <div class="chart-card" style="margin-top:14px">
      <div class="pat-head" role="button" tabindex="0" onclick="quotaProviderHeaderClick(event, this)" onkeydown="quotaProviderHeaderKey(event, this)">
        <span class="name">Trae</span>
        <span class="tag">${multi ? '多账号 · 自动切换' : 'Trae Work'}</span>${fold.badge}
        <span class="pat-head-mid">${quotaAccountTotal(groups)}
          <span class="muted" style="font-size:11px">${multi ? '401/额度尽自动冷却换号（按登录顺位）' : '401/额度尽自动切换下一个账号'}</span>
        </span>
        <span class="pat-head-actions">${providerLoadBalanceToggle('trae', multi)}${providerRefreshButton('trae')}${fold.toggle}</span>
      </div>
      ${fold.bodyStart}${noticeHtml ? `<div style="margin:6px 0">${noticeHtml}</div>` : ''}${gridHtml}${fold.bodyEnd}
    </div>`;
  if (typeof mountProviderToggles === 'function') mountProviderToggles(panel);
  loadTraeAccounts();
}

// fillTraeAccounts：账号快照的就地回填（首份快照后的变化、以及静默重绘路径都用它）。
// 就地回填：组名换成账号名、组名后插副标题（qoder 同款）
function fillTraeAccounts(accts) {
  // 非静默：整卡重渲（与渲染同一份快照，按钮组不会叠第二份）；静默：只回填
  if (!ACCT_NO_RERENDER && typeof renderTraePanel === 'function') { renderTraePanel(); return; }
  for (const a of accts) {
    const el = (accts.length === 1)
      ? document.querySelector('#trae-panel .pat-pkg-name')
      : document.querySelector(`#trae-panel [data-trae-idx="${a.index}"]`);
    if (!el) continue;
    el.textContent = a.alias || a.nickname || a.id;
    if (el.nextElementSibling && el.nextElementSibling.hasAttribute('data-trae-sub')) {
      el.nextElementSibling.remove();
    }
    const sub = _trae_sub_html(a);
    if (sub) el.insertAdjacentHTML('afterend', sub);
  }
}

async function loadTraeAccounts() {
  try {
    // 同一通道在飞时复用（acctFetch）：30s 轮询 + 整页重绘叠加不再并排多发
    const r = await acctFetch('trae', () => api('/ui/api/trae/accounts'));
    if (!r.enabled) { TRAE_ACCTS = []; return; }
    const accts = r.accounts || [];
    // 数据没变就不动 DOM——renderTraePanel 已用同一份快照渲染过
    if (JSON.stringify(accts) === JSON.stringify(TRAE_ACCTS)) return;
    const snapshotMissing = !TRAE_ACCTS || !TRAE_ACCTS.length;
    TRAE_ACCTS = accts;
    if (!accts.length) return;
    if (snapshotMissing) {
      fillTraeAccounts(accts);
      syncQuotaFold();
      return;
    }
    fillTraeAccounts(accts);
    syncQuotaFold();
  } catch (e) {
    // 静默：账号接口抖动不清面板（额度还在），下轮 30s 自动重试
  }
}


// ---- TRAE INTL 面板（海外额度独立展示；上游没有每日签到端点）----
function renderTraeIntlPanel() {
  const panel = document.getElementById('traeintl-panel');
  if (!panel) return;
  const provider = (BENEFITS.providers || []).find(p => p.id === 'traeintl' && !p.disabled);
  if (!provider) { panel.innerHTML = ''; return; }

  // 海外额度标签由 provider 明确使用「Trae 海外版 #N · …」。保持账号分组，
  // 不并回 CN 面板，避免两区额度与币种混在同一张卡里。
  const groups = new Map();
  const notices = [];
  const failedCards = [];  // query_failed 的单账号说明条（label 带「Trae 海外版 #N · 」）：画账号卡
  for (const it of (provider.quota && provider.quota.supported ? provider.quota.items : []) || []) {
    const cut = it.label.indexOf(' · ');
    if (it.query_failed && /^Trae 海外版 #\d+ · /.test(it.label || '')) {
      failedCards.push(it); continue;
    }
    if (it.query_failed || (it.percent == null && it.used == null && cut < 0)) {
      notices.push(it); continue;
    }
    const grp = cut >= 0 ? it.label.slice(0, cut) : 'Trae 海外版';
    const sub = cut >= 0 ? it.label.slice(cut + 3) : it.label;
    if (!groups.has(grp)) groups.set(grp, []);
    const item = Object.assign({}, it, {label: sub});
    if (it.head_only) groups.get(grp).unshift(item);
    else groups.get(grp).push(item);
  }
  const quotaHtml = [...groups.entries()].map(([grp, its]) => {
    const headSum = quotaHeadSum({items: its});
    // 海外账号卡片也要「下线」按钮：traeintl 与 CN 共用 work 账号池、只按
    // region="global" 过滤（见 trae/intl_provider.py 模块 docstring），
    // 而 TraeIntlProvider 继承父类 forward → lb_mod.reorder(..., self.id, ...)，
    // self.id 就是 'traeintl'。所以 disabled_accounts 的键是 'traeintl:<id>'，
    // 禁用真实生效，只差 UI 没给入口（用户 2026-11-22 实报）。
    //
    // 分组名形如「Trae 海外版 #N」，用 N 对齐 TRAE_ACCTS 的 index 拿账号；
    // 拿不到（快照未到）时 acctDisableButton 自身返回空串，不渲染假控件。
    const m = grp.match(/#(\d+)/);
    let acct = _trae_acct_for(m ? Number(m[1]) : null);
    if (!acct) {
      // 分组名没带 #N 时按 region 兜底：海外面板只认 global 号，
      // 不能退化成「随便挑一个」（那会把 CN 号的下线按钮画到海外卡上，
      // 点下去停用的是另一个区的账号）。恰有一个海外号时才给按钮。
      const intl = (TRAE_ACCTS || []).filter(a => a.region === 'global');
      acct = intl.length === 1 ? intl[0] : null;
    }
    const rowBtns = acct
      ? acctToolbar('traeintl', {acct, buttons: acctRenameButton('traeintl', acct) + acctDisableButton('traeintl', acct)})
      : '';
    const planBadge = _trae_plan_badge(its);
    const badgeRow = (planBadge || headSum)
      ? `<div style="display:flex;align-items:center;gap:6px;margin:2px 0 4px">${planBadge}${headSum}</div>`
      : '';
    return `<div class="pat-pkg"><span class="pat-pkg-name">${esc(grp)}</span>` +
      `${rowBtns}` +
      `${badgeRow}` +
      `${quotaItemsHtml(its, 'traeintl:' + grp)}</div>`;
  }).join('');
  const noticeHtml = notices.map(quotaItemHtml).join('');
  const failedHtml = failedCards.map(it => _trae_failed_card_html(it, 'traeintl')).join('');
  // 同上：没有账号卡（未登录 / 查询为空）就收起明细，以免整块空白占屏。
  // 没登录 / 查询失败时没有任何账号卡，展开只剩一句空态：一并收起。
  const fold = quotaProviderFold((groups.size || failedCards.length || notices.length) ? provider.quota.items || [] : 'empty', 'traeintl');
  panel.innerHTML = `
    <div class="chart-card" style="margin-top:14px">
      <div class="pat-head" role="button" tabindex="0" onclick="quotaProviderHeaderClick(event, this)" onkeydown="quotaProviderHeaderKey(event, this)"><span class="name">Trae 海外版</span>
        <span class="tag">Global · 海外额度</span>${fold.badge}
        <span class="pat-head-mid">${quotaAccountTotal(groups)}
          <span class="muted" style="font-size:11px">海外版无每日签到</span>
        </span>
        <span class="pat-head-actions">${providerLoadBalanceToggle('traeintl', groups.size > 1)}${providerRefreshButton('traeintl')}${fold.toggle}</span>
      </div>
      ${fold.bodyStart}${noticeHtml ? `<div style="margin:6px 0">${noticeHtml}</div>` : ''}${(groups.size || failedCards.length) ? `<div class="pat-quota-grid">${quotaHtml}${failedHtml}</div>`
        : '<div class="empty" style="padding:12px 0">暂无海外账号额度数据（<span class="mono">buddy login traeintl</span> 后重启 Buddy）</div>'}${fold.bodyEnd}
    </div>`;
  if (typeof mountProviderToggles === 'function') mountProviderToggles(panel);
}
