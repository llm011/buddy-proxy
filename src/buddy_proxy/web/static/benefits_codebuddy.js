// ---- CODEBUDDY 面板（qoder/trae 同款布局：每账号一块，标题=账号名、副标题=冷却，
//      ▲▼ 顺位 / ✕ 删除 / ✎ 改名 / ↻ 刷新）----
// 数据两路：额度走 /ui/api/benefits 里 codebuddy 条目（label 带「CodeBuddy #N · 」
// 前缀），账号状态走 /ui/api/codebuddy/accounts（纯本地不触网，failover.accounts_status）。
// codebuddy 无 region（全部账号同域 copilot.tencent.com），副标题只有冷却位。
// 各资源包是并存份额（后端 sum_items: true），quotaHeadSum 走 sum_items 分支合计。
// 签到仍在上方「各通道签到」卡里（supports_checkin=True），本面板只管额度。
let CODEBUDDY_ACCTS = null;  // 最近一次 accounts 快照；render 先用它，避免每 30s 闪回「CodeBuddy #N」
let CODEBUDDY_MOVING = false;  // 重排请求提交循环在途（连点时合并到同一循环）
let CODEBUDDY_PENDING_IDS = null;  // 待提交的最新完整顺位（连点 ▲▼ 只发最后一份）
let CODEBUDDY_DELETING = false;  // 删除在途：期间忽略顺位调整，避免和删除竞态

function _codebuddy_acct_for(idx) {
  // idx=null（单账号组名无 CodeBuddy #N 前缀）只在恰有一个账号时能对上
  if (!CODEBUDDY_ACCTS) return null;
  if (idx == null) return CODEBUDDY_ACCTS.length === 1 ? CODEBUDDY_ACCTS[0] : null;
  return CODEBUDDY_ACCTS.find(a => a.index === idx) || null;
}

function _codebuddy_plan_badge(its) {
  if (!Array.isArray(its) || !its.length) return '';
  const sub = its.find(it => String((it && it.label) || '') === '订阅套餐' && (it.total || 0) > 0);
  if (sub) {
    const exp = sub.expire_ts && typeof fmtExpireMmdd === 'function' ? fmtExpireMmdd(sub.expire_ts) : '';
    const expTxt = exp ? ` · ${exp} 到期` : '';
    return `<span class="tag ok" title="付费订阅${esc(expTxt)}">付费订阅${esc(expTxt)}</span>`;
  }
  // 资源包是额度来源，不是账号类型；未订阅的账号统一用用户能理解的身份标签。
  // no-nat：.acct-plan-heading > .tag 有 min-width（见 CSS），是为了让「付费订阅 ·
  // 12-31 到期」这类长标签不被挤成省略号；但「普通号」只有三个字，留着那个下限
  // 会撑出一块比文字宽得多的框（截图上就是名字后面挂个空心胶囊）。
  return '<span class="tag no-nat">普通号</span>';
}

function _codebuddy_sub_html(a) {
  // 副标题（进度条上面那行 muted 小字）：冷却（无 region——codebuddy 全账号同域）
  if (!a) return '';
  const bits = [];
  for (const c of a.cooling || []) {
    const left = c.minutes_left >= 120 ? (c.minutes_left / 60).toFixed(1) + 'h' : c.minutes_left + 'min';
    bits.push(`${c.kind === 'quota' ? '额度' : '账号'}冷却 ${left}`);
  }
  return bits.length
    ? `<div class="muted" style="font-size:11px;margin:1px 0 6px" data-codebuddy-sub>${esc(bits.join(' · '))}</div>`
    : '';
}

// 失败账号卡（query_failed 逐账号条，label 形如「CodeBuddy #N · 额度查询失败」）：
// 画成一张**该账号的卡片**——标题=账号名、带 ✕ 删除按钮，排在正常账号卡后面
// （trae 同款）。2026-12 实报：以前逐账号条被当 notice 横贯全宽画一遍，
// 顶上还多一条「N/M 个账号取不到额度（#4）」汇总条，同一个失效号既看不见是
// 哪个号（没名字、没删除按钮）又出现两次；改成账号卡后一个账号只出现一次，
// 用户能直接在这个号上重登/删除。
function _codebuddy_failed_card_html(it) {
  const m = /^CodeBuddy #(\d+)$/.exec(((String(it.label || '').match(/^(.*?)\s*·/) || [])[1] || ''));
  const idx = m ? Number(m[1]) : null;
  const acct = _codebuddy_acct_for(idx);
  const inv = !!it.cred_invalid || !!(acct && acct.cred_invalid);
  const title = acct
    ? (acct.alias || acct.nickname || acct.id)
    : (it.label || '');
  const delBtn = acct
    ? `<button class="ghost danger" title="${inv ? '删除该失效账号' : '删除该账号'}" ` +
      `onclick="codebuddyDeleteAccount('${acct.id}')">✕</button>` : '';
  const moveBtns = (acct && idx != null)
    ? _codebuddy_move_btns(idx, Math.max((CODEBUDDY_ACCTS || []).length, 1), acct.id) : '';
  const rowBtns = acct
    ? acctToolbar('codebuddy', {acct, buttons: `${acctRenameButton('codebuddy', acct)}${moveBtns}${acctDisableButton('codebuddy', acct)}${delBtn}`})
    : '';
  const reason = [it.remaining || '额度查询失败', inv && it.remaining && !/凭据失效/.test(String(it.remaining)) ? '（需重登或删除）' : '']
    .filter(Boolean).join('');
  return `<div class="pat-pkg" data-codebuddy-failed="${idx != null ? idx : ''}">
      <div class="acct-plan-heading"><span class="pat-pkg-name"${idx != null ? ` data-codebuddy-idx="${idx}"` : ''}>${esc(title)}</span></div>
      ${_codebuddy_sub_html(acct)}
      <div class="qitem" style="color:var(--warn)">${esc(reason)}</div>
      ${rowBtns}
    </div>`;
}

function _codebuddy_move_btns(idx, n, id) {
  // 上/下移按钮（与 _qoder_move_btns 同构；顺位语义按快照里该 id 的实际位次挪）
  const arg = id ? `,'${id}'` : '';
  return acctPinButton('codebuddy', idx, id) +
    `<button class="ghost" title="上移（更优先使用）" ${idx <= 1 ? 'disabled' : ''} ` +
    `onclick="codebuddyMoveAccount(${idx},-1${arg})">▲</button>` +
    `<button class="ghost" title="下移" ${idx >= n ? 'disabled' : ''} ` +
    `onclick="codebuddyMoveAccount(${idx},1${arg})">▼</button>`;
}

function codebuddyConfirmDelete(id) {
  const a = (CODEBUDDY_ACCTS || []).find(x => x.id === id);
  const name = (a && (a.alias || a.nickname || a.id)) || id;
  return confirmAccountDelete({
    title: '删除 CodeBuddy 账号',
    name,
    extra: '该账号的凭据文件一并移除，转发不再使用它。不再使用或凭据失效' +
      '（转发持续 401/429 额度尽）的账号删掉后即不再白耗一轮 failover。',
  });
}

/** 乐观重排：立刻改本地账号快照 + 额度条目的「CodeBuddy #N」编号。
 *
 * 卡片顺序与「#N」都来自额度快照的 label；只改账号快照的话要等后端重查完
 * 11 个账号的额度（实测 7s+）才重绘，期间连点 ▲▼ 还因为「在飞锁」被吞掉，
 * 用户看到的就是「点了完全没反应」（2026-12-19 实报）。返回是否改了额度条目
 * （额度尚未到时无需重绘，等响应合并后再画）。
 */
function _codebuddy_apply_order(ids, accts) {
  if (!Array.isArray(ids) || !ids.length || !Array.isArray(accts)) return false;
  const byId = new Map(accts.map(a => [a.id, a]));
  const newIndex = new Map(ids.map((aid, i) => [aid, i + 1]));
  const oldToNew = new Map();
  for (const a of accts) {
    if (newIndex.has(a.id)) oldToNew.set(a.index, newIndex.get(a.id));
  }
  CODEBUDDY_ACCTS = ids.map((aid, i) => {
    const a = byId.get(aid);
    return a ? Object.assign({}, a, {index: i + 1}) : null;
  }).filter(Boolean);
  const benefits = (typeof BENEFITS !== 'undefined') ? BENEFITS : null;
  const entry = benefits && Array.isArray(benefits.providers)
    ? benefits.providers.find(p => p.id === 'codebuddy') : null;
  const q = entry && entry.quota;
  if (!q || !Array.isArray(q.items)) return false;
  // 面板按 items 数组顺序分组，光改 label 里的 #N 不改数组顺序 → 卡片原位不动；
  // 必须按新顺位重排条目（同账号内的多个资源包保持原相对顺序）。
  const numbered = [];
  const others = [];
  q.items.forEach((it, pos) => {
    if (!it || typeof it.label !== 'string') { others.push(it); return; }
    const m = it.label.match(/^(CodeBuddy #)(\d+)( · .*)$/);
    if (!m) { others.push(it); return; }  // 查询失败说明条等无编号条目留在前面
    const oldIdx = Number(m[2]);
    const ni = oldToNew.has(oldIdx) ? oldToNew.get(oldIdx) : oldIdx;
    numbered.push({
      it: Object.assign({}, it, {label: `${m[1]}${ni}${m[3]}`}),
      ni, pos,
    });
  });
  numbered.sort((x, y) => (x.ni - y.ni) || (x.pos - y.pos));
  q.items = [...others, ...numbered.map(x => x.it)];
  return true;
}

/** 顺序提交循环：同一时刻只有一发在飞；期间的新点击合并成「最新完整顺序」
 * 等当前这发结束再发，避免旧响应把新顺序盖回去，也避免连点发一串请求。 */
async function _codebuddy_flush_order() {
  if (CODEBUDDY_MOVING) return;
  CODEBUDDY_MOVING = true;
  try {
    while (CODEBUDDY_PENDING_IDS) {
      const ids = CODEBUDDY_PENDING_IDS;
      CODEBUDDY_PENDING_IDS = null;
      let r;
      try {
        r = await api('/ui/api/codebuddy/accounts/order', {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({ids, region: 'cn'})});
      } catch (e) {
        // 失败：丢弃排队改动，回读服务端真实顺序（别把乐观顺序留在界面上）
        CODEBUDDY_PENDING_IDS = null;
        toast('调整失败: ' + e.message, true);
        try {
          const r0 = await api('/ui/api/codebuddy/accounts');
          CODEBUDDY_ACCTS = r0.accounts || [];
          // 乐观重排改过额度条目的 #N/顺序：失败回滚时用账号快照把额度条目的
          // 编号/顺序还原（按服务端 index 对齐），别让卡片编号和服务端对不上
          // 到下一轮轮询。**不** refreshAll——整页重刷会连别的通道一起闪。
          _codebuddy_apply_order((r0.accounts || []).map(x => x.id), r0.accounts || []);
          if (typeof renderCodebuddyPanel === 'function') renderCodebuddyPanel();
          if (typeof syncQuotaFold === 'function') syncQuotaFold();
        } catch (_) { /* 快照也拉不回来就等下一轮 30s 轮询 */ }
        return;
      }
      if (CODEBUDDY_PENDING_IDS) continue;  // 期间又点了：中间态不覆盖乐观顺序
      CODEBUDDY_ACCTS = r.accounts || [];
      // 重排响应带回重查过的额度快照：先并入 BENEFITS 再重绘，卡片顺序才真的变。
      // 主卡只改 CN 子集：重绘走 CN 卡自己的渲染，海外卡不受这次重排影响。
      acctApplySnapshotAndRender(r.quota, () => renderCodebuddyPanel());
    }
  } finally { CODEBUDDY_MOVING = false; }
}

async function codebuddyMoveAccount(idx, delta, id, pin) {
  if (CODEBUDDY_DELETING) return;
  try {
    if (!CODEBUDDY_ACCTS) {  // 按钮随额度数据先到、账号状态可能还没回：补一次快照
      // 这里**不走** acctFetch：加载器整个在飞去重，借到的可能是重排前那趟，
      // 拿旧顺序去算下一位次就挪错人了
      const r0 = await api('/ui/api/codebuddy/accounts');
      CODEBUDDY_ACCTS = r0.accounts || [];
    }
    const accts = CODEBUDDY_ACCTS;
    // 按 id 校正到快照里的真实位次（面板重绘滞后于快照时 idx 会过期）。
    const plan = acctMovePlan(accts, idx, delta, id, pin, false);
    if (!plan) return;
    const movedAcct = accts.find(a => a.id === plan.moved) || {};
    const movedName = movedAcct.alias || movedAcct.nickname || movedAcct.name || plan.moved;
    // 先本地生效：立刻重绘 + 提示，不等后端（后端要重查上游额度）。
    CODEBUDDY_PENDING_IDS = plan.ids;
    if (_codebuddy_apply_order(plan.ids, accts)) {
      renderCodebuddyPanel();
      if (typeof syncQuotaFold === 'function') syncQuotaFold();
    }
    toast(`${movedName} 已移到顺位 #${plan.to}`);
    await _codebuddy_flush_order();
  } catch (e) { toast('调整失败: ' + e.message, true); }
}

/** 删除成功后最大的一笔账：被删账号的额度条目还在 BENEFITS 里（label 带
 *  ``CodeBuddy #N``），旧快照会把这张卡画回来；后端 delete 响应带回重查后的
 *  ``quota`` 就整份替换本通道（条目顺序、编号一起换），**不** refreshAll()
 * ——那会把整页 benefits 重新拉一遍、所有通道的卡都重新 loading/重绘。
 *
 *  响应没带 quota（旧服务 / 重查失败）：按当前 ``accounts`` 快照把被删账号的
 *  条目从额度里摘掉、剩余条目的 ``#N`` 按新顺位重编号（被删号的 index 只会
 *  在它之后，原本的 #N 减一），其余不动——这样不用等 15 分钟轮询，被删账号
 *  的卡立刻消失，留下的号仍与账号卡对得上（同 ``_codebuddy_apply_order`` 语义，
 *  都只是把 BENEFITS 里那一条配额就地改掉，别的通道不碰）。
 *
 *  ``delIdx`` 为 null（删除前账号快照没到，算不出被删的是哪个位次）：退而用
 *  删除后的 ``accounts`` index 集合当白名单，没有对应账号的 ``#N`` 块都摘掉。
 */
function _codebuddy_drop_account_from_quota(delIdx, liveIndexes) {
  const benefits = (typeof BENEFITS !== 'undefined') ? BENEFITS : null;
  const entry = benefits && Array.isArray(benefits.providers)
    ? benefits.providers.find(p => p.id === 'codebuddy') : null;
  const q = entry && entry.quota;
  if (!q || !Array.isArray(q.items)) return false;
  const live = Array.isArray(liveIndexes) && liveIndexes.length
    ? new Set(liveIndexes.map(Number)) : null;
  let changed = false;
  const out = [];
  for (const it of q.items) {
    const m = (it && typeof it.label === 'string')
      ? it.label.match(/^(CodeBuddy #)(\d+)( · .*)$/) : null;
    if (!m) { out.push(it); continue; }  // 查询失败说明条等无编号条目原样留着
    const oldIdx = Number(m[2]);
    if (delIdx != null) {
      if (oldIdx === delIdx) { changed = true; continue; }  // 被删账号的块摘掉
      // 删号只会让排它后面的号前移一位（index 按区连续 1..n）
      const ni = oldIdx > delIdx ? oldIdx - 1 : oldIdx;
      if (ni !== oldIdx) {
        out.push(Object.assign({}, it, {label: `${m[1]}${ni}${m[3]}`}));
        changed = true;
      } else {
        out.push(it);
      }
      continue;
    }
    if (live && !live.has(oldIdx)) { changed = true; continue; }  // 位次未知：按白名单摘
    out.push(it);
  }
  if (!changed) return false;
  q.items = out;
  return true;
}

async function codebuddyDeleteAccount(id) {
  if (CODEBUDDY_MOVING || CODEBUDDY_PENDING_IDS || CODEBUDDY_DELETING) return;
  if (!(await codebuddyConfirmDelete(id))) return;
  const a = (CODEBUDDY_ACCTS || []).find(x => x.id === id);
  const name = (a && (a.alias || a.nickname || a.id)) || id;
  const delIdx = a ? a.index : null;
  CODEBUDDY_DELETING = true;
  try {
    const r = await api('/ui/api/codebuddy/accounts/delete', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({id})});
    CODEBUDDY_ACCTS = r.accounts || [];
    toast(`${name} 已删除`);
    // 就地换掉该通道的额度快照（后端 delete 现在和 order 一样带回 quota），
    // 只重绘本面板；不调 refreshAll()——那会把整页 benefits 重新拉一遍。
    if (r.quota) acctMergeProviderSnapshot(r.quota);
    else _codebuddy_drop_account_from_quota(delIdx,
      (CODEBUDDY_ACCTS || []).map(x => x.index));
    if (typeof renderCodebuddyPanel === 'function') renderCodebuddyPanel();
    if (typeof syncQuotaFold === 'function') syncQuotaFold();
  } catch (e) { toast('删除失败: ' + e.message, true); }
  finally {
    CODEBUDDY_DELETING = false;
    ACCT_CONFIRM_OPEN = false;
  }
}

function renderCodebuddyPanel() {
  const panel = document.getElementById('codebuddy-panel');
  if (!panel) return;
  const cb = (BENEFITS.providers || []).find(p => p.id === 'codebuddy');
  if (!cb) { panel.innerHTML = ''; return; }  // 通道未注册：整块不渲染
  if (cb.loading || cb.load_error) return renderQuotaLoadingCard(panel, 'CodeBuddy', 'CodeBuddy 订阅', cb);

  // 按「CodeBuddy #N」分组（label 形如「CodeBuddy #1 · 订阅套餐」），qoder 同款切法。
  // 失败账号分三档：
  //  - 逐账号失败条（label 带「CodeBuddy #N · 」前缀 + query_failed）→ 单独成卡，
  //    画成带 ✕ 删除的账号卡（trae 同款），排正常卡后面；
  //  - 渠道级汇总失败条（label「CodeBuddy 额度查询失败」，无 #N）→ 横贯全宽的
  //    notice；多账号时后端已不再下发，单账号才出现；
  //  - 其它无数字、无前缀的孤条 → notice（原样）。
  const groups = new Map();
  const notices = [];
  const failedCards = [];
  for (const it of (cb.quota && cb.quota.supported ? cb.quota.items : []) || []) {
    if (it.query_failed && /^CodeBuddy #\d+ · /.test(it.label || '')) {
      failedCards.push(it); continue;
    }
    if (it.query_failed || (it.percent == null && it.used == null)) { notices.push(it); continue; }
    const idx = it.label.indexOf(' · ');
    const grp = idx >= 0 ? it.label.slice(0, idx) : 'CodeBuddy';
    const sub = idx >= 0 ? it.label.slice(idx + 3) : it.label;
    if (!groups.has(grp)) groups.set(grp, []);
    groups.get(grp).push(Object.assign({}, it, {label: sub}));
  }
  // 去重保险（兼容旧版后端/旧缓存）：已有逐账号失败卡时，不再画「N/M 个账号
  // 取不到额度（#N）」的汇总失败条——同一个失效号会同时出现在两处，读起来像
  // 两个问题（用户 2026-12 实报「展示重复」）。逐账号卡已经点名到号，汇总条
  // 多余的只剩"N/M"这个读数。
  if (failedCards.length) {
    for (let i = notices.length - 1; i >= 0; i--) {
      const n = notices[i];
      if (n && n.query_failed && /个账号取不到额度/.test(String(n.remaining || ''))) {
        notices.splice(i, 1);
      }
    }
  }
  const n = Math.max(...[...groups.keys()]
    .map(g => g.match(/^CodeBuddy #(\d+)$/)).filter(Boolean).map(mm => Number(mm[1])), 1);
  const quotaHtml = [...groups.entries()].map(([grp, its]) => {
    const m = grp.match(/^CodeBuddy #(\d+)$/);
    const idx = m ? Number(m[1]) : null;
    const acct = _codebuddy_acct_for(idx);
    const moveBtns = (m && n > 1) ? _codebuddy_move_btns(idx, n, acct && acct.id) : '';
    const delBtn = acct
      ? `<button class="ghost danger" title="删除该账号（不再使用/凭据失效时）" ` +
        `onclick="codebuddyDeleteAccount('${acct.id}')">✕</button>` : '';
    const renameBtn = acctRenameButton('codebuddy', acct);
    // 官方消耗明细：/billing/meter/get-user-request-usage，请求级、带模型/客户端/预览
    const logsBtn = acct
      ? `<button class="ghost" title="查看该账号的官方消耗明细（请求级，最近 30 天）" ` +
        `onclick="openUsageLogs('codebuddy','${acct.id}')">📜 明细</button>` : '';
    const rowBtns = acctToolbar('codebuddy', {acct, buttons: `${renameBtn}${moveBtns}${acctDisableButton('codebuddy', acct)}${logsBtn}${delBtn}`});
    // 合计行：codebuddy 的订阅套餐/资源包是并存的份额，加起来才是账号总量
    // （后端 sum_items 声明可合计）。
    const headSum = quotaHeadSum({items: its, sum_items: true});
    return `
    <div class="pat-pkg">
      <div class="acct-plan-heading"><span class="pat-pkg-name"${m ? ` data-codebuddy-idx="${idx}"` : ''}>${esc(acct ? (typeof acctDisplayName === 'function' ? acctDisplayName(acct.id) : (acct.alias || acct.nickname || acct.id)) : grp)}</span>${_codebuddy_plan_badge(its)}</div>
      ${_codebuddy_sub_html(acct)}
      ${headSum ? `<div style="display:flex;align-items:center;margin:0 0 6px">${headSum}</div>` : ''}
      ${quotaItemsHtml(its, 'codebuddy:' + grp)}
      ${rowBtns}
    </div>`;
  }).join('');
  const noticeHtml = notices.map(quotaItemHtml).join('');
  const failedHtml = failedCards.map(it => _codebuddy_failed_card_html(it)).join('');
  const multi = n > 1;

  // 有卡才有额度可看：一张卡都画不出来（没登录 / 查询失败）就收起整块明细，
  // 标题行留徽标与展开开关（用户 2026-11-02：没额度的通道不该大敞着）。
  // 没登录 / 查询失败时没有任何账号卡，展开只剩一句空态：一并收起。
  const fold = quotaProviderFold((groups.size || failedCards.length || notices.length) ? cb.quota.items || [] : 'empty', 'codebuddy');
  const gridHtml = (groups.size || failedCards.length)
    ? `<div class="pat-quota-grid">${quotaHtml}${failedHtml}</div>`
    : `<div class="empty" style="padding:12px 0">${cb.quota && cb.quota.error ? `额度查询失败：${esc(cb.quota.error)}` : '暂无账号额度数据（未登录：跑 <span class="mono">buddy login codebuddy</span>）'}</div>`;
  panel.innerHTML = `
    <div class="chart-card" style="margin-top:14px">
      <div class="pat-head" role="button" tabindex="0" onclick="quotaProviderHeaderClick(event, this)" onkeydown="quotaProviderHeaderKey(event, this)">
        <span class="name">CodeBuddy</span>
        <span class="tag">${multi ? '多账号 · 自动切换' : 'CodeBuddy 订阅'}</span>${fold.badge}
        <span class="pat-head-mid">${quotaAccountTotal(groups, {sumItems: true})}
          <span class="muted" style="font-size:11px">${multi ? '401/额度尽自动冷却换号（按登录顺位）' : '401/额度尽自动切换下一个账号'}</span>
        </span>
        <span class="pat-head-actions">${providerLoadBalanceToggle('codebuddy', multi)}
          <span class="provider-quota-icons">
            <button type="button" class="ghost provider-quota-icon" aria-label="导入 CodeBuddy 账号" title="导入 CodeBuddy 账号（选 JSON 文件，可多选；已存在的账号跳过不覆盖）" data-tip-wrap="1" onclick="codebuddyOpenImport()">
              <svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 15V3m-5 5 5-5 5 5M4 15v4a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-4"/></svg>
            </button>${providerRefreshButton('codebuddy')}${fold.toggle}
          </span>
        </span>
      </div>
      ${fold.bodyStart}${noticeHtml ? `<div style="margin:6px 0">${noticeHtml}</div>` : ''}${gridHtml}${fold.bodyEnd}
    </div>`;
  if (typeof mountProviderToggles === 'function') mountProviderToggles(panel);
  loadCodebuddyAccounts();
}

// fillCodebuddyAccounts：账号快照的就地回填（首份快照后的变化、以及静默重绘路径都用它）。
// 就地回填：组名换成账号名、组名后插副标题（qoder 同款）
function fillCodebuddyAccounts(accts) {
  // 非静默：整卡重渲（与渲染同一份快照，按钮组不会叠第二份）；静默：只回填
  if (!ACCT_NO_RERENDER && typeof renderCodebuddyPanel === 'function') { renderCodebuddyPanel(); return; }
  for (const a of accts) {
    const el = (accts.length === 1)
      ? document.querySelector('#codebuddy-panel .pat-pkg-name')
      : document.querySelector(`#codebuddy-panel [data-codebuddy-idx="${a.index}"]`);
    if (!el) continue;
    el.textContent = a.alias || a.nickname || a.id;
    const heading = el.closest('.acct-plan-heading');
    if (heading.nextElementSibling && heading.nextElementSibling.hasAttribute('data-codebuddy-sub')) {
      heading.nextElementSibling.remove();
    }
    const sub = _codebuddy_sub_html(a);
    if (sub) heading.insertAdjacentHTML('afterend', sub);
  }
}

async function loadCodebuddyAccounts() {
  // 重排在飞（含乐观重排后刚触发的那次 GET）：服务端快照还是旧顺序，别把
  // 本地刚挪好的顺序冲回去；等提交循环结束后由响应/下一轮 30s 轮询校准。
  if (CODEBUDDY_MOVING || CODEBUDDY_PENDING_IDS || CODEBUDDY_DELETING) return;
  try {
    // 同一通道在飞时复用（acctFetch）：30s 轮询 + 整页重绘叠加不再并排多发
    const r = await acctFetch('codebuddy', () => api('/ui/api/codebuddy/accounts'));
    if (!r.enabled) { CODEBUDDY_ACCTS = []; return; }
    const accts = r.accounts || [];
    // 数据没变就不动 DOM——renderCodebuddyPanel 已用同一份快照渲染过
    if (JSON.stringify(accts) === JSON.stringify(CODEBUDDY_ACCTS)) return;
    const snapshotMissing = !CODEBUDDY_ACCTS || !CODEBUDDY_ACCTS.length;
    CODEBUDDY_ACCTS = accts;
    if (!accts.length) return;
    if (snapshotMissing) {
      fillCodebuddyAccounts(accts);
      syncQuotaFold();
      return;
    }
    fillCodebuddyAccounts(accts);
    syncQuotaFold();
  } catch (e) {
    // 静默：账号接口抖动不清面板（额度还在），下轮 30s 自动重试
  }
}

// ---- CODEBUDDY INTL 面板（额度 + ✎ 改名 + ↻ 刷新；▲▼/✕ 仍在 CodeBuddy 主卡
//      ——主卡只管 CN 账号，海外卡照 qoderintl 先例只做展示与改名；
//      rename 走 codebuddy 的共享端点，见 acctRenameSubmit 的 pid 映射）----
let CODEBUDDY_INTL_ACCTS = null;  // 最近一次 accounts 快照（global 区）；render 先用，防 30s 闪回

function renderCodebuddyIntlPanel() {
  const panel = document.getElementById('codebuddyintl-panel');
  if (!panel) return;
  const provider = (BENEFITS.providers || []).find(p => p.id === 'codebuddyintl' && !p.disabled);
  if (!provider) { panel.innerHTML = ''; return; }

  // 按「CodeBuddy 海外版 #N」分组（label 形如「CodeBuddy 海外版 #1 · 订阅套餐」），
  // CN 卡同款切法；组名兜底（单账号无前缀）用「CodeBuddy 海外版」。
  // 失败账号与 CN 卡同款：逐账号条（label 带「CodeBuddy 海外版 #N · 」前缀）
  // 单独成卡，汇总条/孤条才进 notice。
  const groups = new Map();
  const notices = [];
  const failedCards = [];
  for (const it of (provider.quota && provider.quota.supported ? provider.quota.items : []) || []) {
    if (it.query_failed && /^CodeBuddy 海外版 #\d+ · /.test(it.label || '')) {
      failedCards.push(it); continue;
    }
    if (it.query_failed || (it.percent == null && it.used == null)) { notices.push(it); continue; }
    const idx = it.label.indexOf(' · ');
    const grp = idx >= 0 ? it.label.slice(0, idx) : 'CodeBuddy 海外版';
    const sub = idx >= 0 ? it.label.slice(idx + 3) : it.label;
    if (!groups.has(grp)) groups.set(grp, []);
    groups.get(grp).push(Object.assign({}, it, {label: sub}));
  }
  // 同 CN 卡的去重保险：已有逐账号失败卡时不再画「N/M 个账号取不到额度」汇总条。
  if (failedCards.length) {
    for (let i = notices.length - 1; i >= 0; i--) {
      const n = notices[i];
      if (n && n.query_failed && /个账号取不到额度/.test(String(n.remaining || ''))) {
        notices.splice(i, 1);
      }
    }
  }
  const quotaHtml = [...groups.entries()].map(([grp, its]) => {
    const m = grp.match(/^CodeBuddy 海外版 #(\d+)$/);
    const inRegion = (CODEBUDDY_INTL_ACCTS || []);
    const acct = m ? inRegion.find(a => a && a.index === Number(m[1])) || null
      : (inRegion.length === 1 ? inRegion[0] : null);
    const title = acct
      ? (typeof acctDisplayName === 'function' ? acctDisplayName(acct.id) : (acct.alias || acct.nickname || acct.id))
      : grp;
    const headSum = quotaHeadSum({items: its, sum_items: true});
    return `<div class="pat-pkg"><div class="acct-plan-heading"><span class="pat-pkg-name"${m ? ` data-codebuddyintl-idx="${Number(m[1])}"` : ''}>${esc(title)}</span>${_codebuddy_plan_badge(its)}</div>` +
      `${acctSubHtml(acct, null, 'data-codebuddyintl-sub')}` +
      `${headSum ? `<div style="display:flex;align-items:center;margin:0 0 6px">${headSum}</div>` : ''}` +
      `${quotaItemsHtml(its, 'codebuddyintl:' + grp)}` +
      `${acct ? acctToolbar('codebuddyintl', {acct, buttons: `${acctRenameButton('codebuddyintl', acct)}` +
        `<button class="ghost" title="查看该账号的官方消耗明细（请求级，最近 30 天）" ` +
        `onclick="openUsageLogs('codebuddy','${acct.id}')">📜 明细</button>` +
        `${acctDisableButton('codebuddyintl', acct)}`}) : ''}</div>`;
  }).join('');
  const failedHtml = failedCards.map(it => _codebuddy_intl_failed_card_html(it)).join('');
  const noticeHtml = notices.map(quotaItemHtml).join('');
  // 同上：没有账号卡（未登录 / 查询为空）就收起明细，以免整块空白占屏。
  // 没登录 / 查询失败时没有任何账号卡，展开只剩一句空态：一并收起。
  const fold = quotaProviderFold((groups.size || failedCards.length || notices.length) ? provider.quota.items || [] : 'empty', 'codebuddyintl');
  const gridHtml = (groups.size || failedCards.length)
    ? `<div class="pat-quota-grid">${quotaHtml}${failedHtml}</div>`
    : '<div class="empty" style="padding:12px 0">暂无海外账号额度数据（<span class="mono">buddy login codebuddy --region global</span> 后重启 Buddy）</div>';
  panel.innerHTML = `
    <div class="chart-card" style="margin-top:14px">
      <div class="pat-head" role="button" tabindex="0" onclick="quotaProviderHeaderClick(event, this)" onkeydown="quotaProviderHeaderKey(event, this)"><span class="name">CodeBuddy 海外版</span>
        <span class="tag">Global · 额度与签到</span>${fold.badge}
        <span class="pat-head-mid">${quotaAccountTotal(groups, {sumItems: true})}</span>
        <span class="pat-head-actions">${providerLoadBalanceToggle('codebuddyintl', groups.size > 1)}${providerRefreshButton('codebuddyintl')}${fold.toggle}</span>
      </div>
      ${fold.bodyStart}${noticeHtml ? `<div style="margin:6px 0">${noticeHtml}</div>` : ''}${gridHtml}${fold.bodyEnd}
    </div>`;
  if (typeof mountProviderToggles === 'function') mountProviderToggles(panel);
  loadCodebuddyIntlAccounts();
}

// 海外版失败账号卡（query_failed 逐账号条，label 形如「CodeBuddy 海外版 #N ·
// 额度查询失败」）：同 CN 卡——单独成卡、带改名/明细/停用按钮；海外面板没有
// ✕ 删除（主卡只管 CN 账号，海外面板不做删除）。
function _codebuddy_intl_failed_card_html(it) {
  const m = /^CodeBuddy 海外版 #(\d+)$/.exec(((String(it.label || '').match(/^(.*?)\s*·/) || [])[1] || ''));
  const idx = m ? Number(m[1]) : null;
  const inRegion = (CODEBUDDY_INTL_ACCTS || []);
  const acct = idx != null ? (inRegion.find(a => a && a.index === idx) || null)
    : (inRegion.length === 1 ? inRegion[0] : null);
  const inv = !!it.cred_invalid || !!(acct && acct.cred_invalid);
  const title = acct
    ? (acct.alias || acct.nickname || acct.id)
    : (it.label || '');
  const reason = [it.remaining || '额度查询失败',
    inv && it.remaining && !/凭据失效/.test(String(it.remaining)) ? '（需重登或删除）' : '']
    .filter(Boolean).join('');
  return `<div class="pat-pkg" data-codebuddyintl-failed="${idx != null ? idx : ''}">
      <div class="acct-plan-heading"><span class="pat-pkg-name"${idx != null ? ` data-codebuddyintl-idx="${idx}"` : ''}>${esc(title)}</span></div>
      ${acctSubHtml(acct, null, 'data-codebuddyintl-sub')}
      <div class="qitem" style="color:var(--warn)">${esc(reason)}</div>
      ${acct ? acctToolbar('codebuddyintl', {acct, buttons: `${acctRenameButton('codebuddyintl', acct)}` +
        `<button class="ghost" title="查看该账号的官方消耗明细（请求级，最近 30 天）" ` +
        `onclick="openUsageLogs('codebuddy','${acct.id}')">📜 明细</button>` +
        `${acctDisableButton('codebuddyintl', acct)}`}) : ''}
    </div>`;
}

// fillCodebuddyIntlAccounts：账号快照的就地回填（首份快照后的变化、以及静默重绘路径都用它）。
// 就地回填：组名换成账号名、组名后插副标题（CN 卡同款）
function fillCodebuddyIntlAccounts(accts) {
  // 非静默：整卡重渲（与渲染同一份快照，按钮组不会叠第二份）；静默：只回填
  if (!ACCT_NO_RERENDER && typeof renderCodebuddyIntlPanel === 'function') { renderCodebuddyIntlPanel(); return; }
  for (const a of accts) {
    const el = (accts.length === 1)
      ? document.querySelector('#codebuddyintl-panel .pat-pkg-name')
      : document.querySelector(`#codebuddyintl-panel [data-codebuddyintl-idx="${a.index}"]`);
    if (!el) continue;
    el.textContent = a.alias || a.nickname || a.id;
    const heading = el.closest('.acct-plan-heading');
    if (heading.nextElementSibling && heading.nextElementSibling.hasAttribute('data-codebuddyintl-sub')) {
      heading.nextElementSibling.remove();
    }
    const sub = acctSubHtml(a, null, 'data-codebuddyintl-sub');
    if (sub) heading.insertAdjacentHTML('afterend', sub);
  }
}

async function loadCodebuddyIntlAccounts() {
  try {
    // 同一通道在飞时复用（acctFetch）：30s 轮询 + 整页重绘叠加不再并排多发
    const r = await acctFetch('codebuddyintl', () => api('/ui/api/codebuddyintl/accounts'));
    if (!r.enabled) { CODEBUDDY_INTL_ACCTS = []; return; }
    const accts = r.accounts || [];
    // 数据没变就不动 DOM——renderCodebuddyIntlPanel 已用同一份快照渲染过
    if (JSON.stringify(accts) === JSON.stringify(CODEBUDDY_INTL_ACCTS)) return;
    const snapshotMissing = !CODEBUDDY_INTL_ACCTS || !CODEBUDDY_INTL_ACCTS.length;
    CODEBUDDY_INTL_ACCTS = accts;
    if (!accts.length) return;
    if (snapshotMissing) {
      fillCodebuddyIntlAccounts(accts);
      syncQuotaFold();
      return;
    }
    fillCodebuddyIntlAccounts(accts);
    syncQuotaFold();
  } catch (e) {
    // 静默：账号接口抖动不清面板（额度还在），下轮 30s 自动重试
  }
}

// ---- JSON 导入（选文件，可多选；重复账号跳过不覆盖）----------------------
// 文件内容整个读成文本交给后端解析：单个文件可以是单个 session 对象、session
// 数组，或多份 JSON 首尾相接——三种都认（见 codebuddy_provider/importer）。
// 之所以不在前端 JSON.parse：批量时一次选 20 个文件，前端解析就得自己处理
// 跨文件去重与单位换算，后端那一份逻辑反而要写两遍。

let CODEBUDDY_IMPORTING = false;  // 导入在途：期间忽略重复点按（写盘 + 快照重拉）

function codebuddyOpenImport() {
  if (CODEBUDDY_IMPORTING) return;
  document.getElementById('modal-title').textContent = '导入 CodeBuddy 账号';
  document.getElementById('modal-body').innerHTML =
    `<p style="margin:0 0 8px">选择 CodeBuddy 导出的 JSON 文件（<span class="mono">.json</span>），` +
    `可一次多选批量导入。</p>` +
    `<p class="muted" style="margin:0 0 8px;font-size:12px">每份文件形如 ` +
    `<span class="mono">{"account": {uid, enterpriseId, nickname}, "auth": {accessToken, refreshToken, expiresAt, domain, realm}}</span>；` +
    `单个文件里放数组或多份 JSON 拼在一起也认。</p>` +
    `<p class="muted" style="margin:0 0 10px;font-size:12px">` +
    `<b>已存在的账号直接跳过</b>（同区 uid / refreshToken 撞上就不动它），` +
    `不会覆盖正在用的 token，也不改别名与顺位。凭据仅本机 0600 落盘，不回显。</p>` +
    `<input id="codebuddy-import-files" type="file" accept=".json,application/json" multiple ` +
    `style="width:100%">` +
    `<div id="codebuddy-import-result" style="margin-top:10px"></div>`;
  setModalFoot(`<button class="ghost" onclick="closeModal()">取消</button>` +
    `<button class="primary" onclick="codebuddyImportSubmit()">导入</button>`);
  document.getElementById('overlay').classList.add('show');
}

function _codebuddy_import_rows(rows, color) {
  return rows.map(r => {
    const name = esc(r.nickname || r.label || r.account_id || '（未命名）');
    const extra = r.region ? ` · ${esc(r.region)}` : '';
    return `<div class="muted" style="font-size:12px;color:${color}">· ${name}${extra}</div>`;
  }).join('');
}

async function codebuddyImportSubmit() {
  if (CODEBUDDY_IMPORTING) return;
  const input = document.getElementById('codebuddy-import-files');
  const box = document.getElementById('codebuddy-import-result');
  const files = input && input.files ? [...input.files] : [];
  if (!files.length) { toast('请先选择 JSON 文件', true); return; }

  CODEBUDDY_IMPORTING = true;
  let finished = false;  // 结果已展示：底部只剩「完成」，不再允许改选文件重导
  const btn = document.querySelector('#modal-foot button.primary');
  if (btn) { btn.disabled = true; btn.textContent = '导入中…'; }
  if (box) box.innerHTML = `<span class="muted" style="font-size:12px">读取 ${files.length} 个文件…</span>`;
  try {
    const items = await Promise.all(files.map(async f => ({
      name: f.name, content: await f.text(),
    })));
    const r = await api('/ui/api/codebuddy/accounts/import', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({items})});
    const imported = r.imported || [], skipped = r.skipped || [], failed = r.failed || [];
    finished = true;
    // 导完了就不必再让用户对着结果重新选文件导一遍：关掉文件选择、底部只留「完成」。
    if (input) input.disabled = true;
    setModalFoot(`<button class="primary" onclick="closeModal()">完成</button>`);
    if (box) {
      box.innerHTML =
        `<div style="font-size:13px;margin-bottom:4px">` +
        `✓ 新增 <b>${imported.length}</b> 个 · 跳过 <b>${skipped.length}</b> 个已存在` +
        (failed.length ? ` · <span style="color:var(--err)">失败 <b>${failed.length}</b> 个</span>` : '') +
        `</div>` +
        (imported.length ? `<div class="muted" style="font-size:12px">新增：</div>` +
          _codebuddy_import_rows(imported, 'var(--ok)') : '') +
        (skipped.length ? `<div class="muted" style="font-size:12px;margin-top:4px">跳过（已存在）：</div>` +
          _codebuddy_import_rows(skipped, '') : '') +
        (failed.length ? `<div class="muted" style="font-size:12px;margin-top:4px">失败：</div>` +
          failed.map(f => `<div class="muted" style="font-size:12px;color:var(--err)">· ` +
            `${esc(f.label || '（未命名）')}：${esc(f.reason || '未知原因')}</div>`).join('') : '');
    }
    if (imported.length) {
      toast(`✓ 新增 ${imported.length} 个账号` + (skipped.length ? `，跳过 ${skipped.length} 个已存在` : ''));
    } else if (skipped.length) {
      toast(`选中的账号都已存在，全部跳过`);
    } else if (failed.length) {
      toast(`导入失败：${failed[0].reason || '未知原因'}`, true);
    }
    // 成功导入的账号要马上出现在额度卡里：用响应带回的 quota 就地换掉本通道
    // 快照 + 重绘本面板（后端 import 现在和 delete/order 一样带回重查后的
    // quota），不整页 loadData(['benefits']) —— 那会让所有通道的卡重新 loading。
    // 响应没带 quota（旧服务/重查失败）：账号快照已更新，照样重绘一下面板
    // （新账号的名字/按钮能对上），额度条目等 30s 轮询补齐。
    if (imported.length) {
      if (r.accounts) CODEBUDDY_ACCTS = r.accounts.accounts || [];
      if (r.quota) acctMergeProviderSnapshot(r.quota);
      if (typeof renderCodebuddyPanel === 'function') renderCodebuddyPanel();
      if (typeof syncQuotaFold === 'function') syncQuotaFold();
    }
  } catch (e) {
    // 失败要能换文件重试，所以底部保持「取消/导入」，只把原因写进结果区。
    if (box) box.innerHTML = `<div style="color:var(--err);font-size:12px">导入失败：${esc(e.message)}</div>`;
    toast('导入失败: ' + e.message, true);
  } finally {
    CODEBUDDY_IMPORTING = false;
    const cur = document.querySelector('#modal-foot button.primary');
    // 成功后按钮已换成「完成」，别把它改回「导入」；只有失败/进行中才恢复可点。
    if (cur && !finished) { cur.disabled = false; cur.textContent = '导入'; }
  }
}

