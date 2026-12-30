// ---- 豆包工作（doubaowork）面板 ----
// 纯 HTTP 多模型渠道的账号池 + 额度（月度已用百分比 / 剩余积分）。
// 复用通用多账号额度面板模板（benefits_accounts.js）：.pat-head / .pat-quota-grid /
// .pat-pkg / acctToolbar（✎ 改名 / ▲▼ 顺位 / 📌 置顶 / ⏸ 下线 / ✕ 删除）/
// confirmAccountDelete / acctRenamePrompt / acctMove / acctDelete。
// 账号接口：/ui/api/doubaowork/accounts（GET）、.../import-local（默认 {cdp:false}，
// 不碰 CDP/9223）、.../delete、.../order、.../rename、.../refresh-nicknames。
// 聊天全程纯 HTTP，不需要浏览器。
//
// 积分（逐账号余额 + 扣减估算）**不做独立表格**：每个账号卡的「剩 X 积分 · 更新于 …」
// 那一行就是它的展示位，会员/最近扣减/单次估算都并进同一张卡；面板头部
// pat-head-mid 放「剩 X 积分 · N 账号合计」跨账号胶囊（Trae 同款），标题栏的「刷新积分」
// 小按钮逐账号重查 overview。一个 provider = 一块面板，和其它多账号渠道一致。

let DBW_ACCTS = null;   // 最近一次账号池快照（不含 cookie）
let DBW_BUSY = false;   // 账号操作在途锁
let DBW_MOVING = false; // 顺位调整在途锁
let DBW_CREDITS = null; // 最近一次逐账号积分快照（/ui/api/doubaowork/credits）
let DBW_CREDITS_INFLIGHT = null;  // 在飞的那一发积分拉取（去重：轮询/重绘不叠发）
let DBW_CREDITS_AT = 0;           // 上次拉积分的时间（30s 内不重拉，用户点刷新除外）

// 积分快照里每个 uid 的余额/变动按 uid 索引（列表接口返回数组）。
function dbwCreditFor(uid) {
  if (!DBW_CREDITS || !Array.isArray(DBW_CREDITS.accounts)) return null;
  return DBW_CREDITS.accounts.find(c => c.uid === uid) || null;
}

function dbwFmtTime(ts) {
  if (!ts) return '';
  try {
    const d = new Date(ts * 1000);
    const p = n => String(n).padStart(2, '0');
    return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  } catch (e) { return ''; }
}

/** 会员标签：订阅返回 short_name / product_name 时才显示（免费体验没有就空着）。 */
function _dbw_member_text(c) {
  const sub = (c && c.subscription) || {};
  const name = sub.short_name || sub.product_name || '';
  if (!name) return '';
  return sub.end_time ? `${name} · 至 ${dbwFmtDate(sub.end_time)}` : name;
}

function dbwFmtDate(ms) {
  if (!ms) return '';
  try {
    const d = new Date(ms);
    const p = n => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
  } catch (e) { return ''; }
}

function _dbw_acct_by_id(id) {
  return (DBW_ACCTS || []).find(a => a.id === id) || null;
}

/** 账号显示名：用户别名 > passport 官方昵称 > 「豆包工作 #尾号」。 */
function _dbw_acct_name(a, fallback) {
  if (a) return a.alias || a.nickname || a.name || a.label || ('豆包工作 #' + (a.id || '').slice(-6));
  return fallback || '';
}

/** 账号状态副标题（简洁）：可用/已失效原因/冷却中/会话剩余天数。 */
function _dbw_sub_html(a) {
  if (!a) return '';
  const bits = [];
  const manualOff = typeof DISABLED_ACCOUNTS !== 'undefined'
    && (DISABLED_ACCOUNTS || []).includes(`doubaowork:${a.id}`);
  if (manualOff) bits.push('<span style="color:var(--warn)">已临时下线</span>');
  if (a.status === 'disabled') {
    const why = a.reason || 'login_required';
    bits.push(`<span style="color:var(--err)">登录失效（${esc(why)}）</span>`);
  } else if (a.status === 'expired') {
    bits.push('<span style="color:var(--err)">会话已过期</span>');
  } else if (a.status === 'cooling') {
    bits.push(`<span style="color:var(--warn)">限流冷却中${a.reason ? `（${esc(a.reason)}）` : ''}</span>`);
  } else if (manualOff) {
    bits.push('<span style="color:var(--warn)">已临时下线（点击「恢复」重新参与转发）</span>');
  } else {
    bits.push('<span style="color:var(--ok)">✓ 可用</span>');
    if (a.days_left != null) bits.push(`会话还剩约 ${esc(a.days_left)} 天`);
  }
  if (a.has_device_cookie === false) bits.push('仅 sessionid（无设备 cookie）');
  return `<div class="muted" style="font-size:11px;margin:1px 0 6px" data-dbw-sub>`
    + bits.join(' · ') + `</div>`;
}

/** 账号卡片里的积分行：剩多少 · 会员 · 最近变动 · 估算单次 · 更新于。
 *
 *  没有值时**不写占位**（不显示「0」也不显示「—」）：查不到余额就不出这一行，
 *  卡片保持和其它多账号渠道一样的简洁；有余额但还没有扣减记录，就只写余额。
 *  但「查过/查不到」仍要能分开：`status === 'unknown'` 是**查过但拿不到数**
 *  （overview 没给 remaining），给一句浅灰「积分未获取」，别让它和「0 积分」
 *  混成同一个空白。会员只在 credits 返回了 subscription 时出小标签（和标题同
 *  一行，不另占位置）。 */
function _dbw_credit_text(c) {
  if (!c) return '';
  const bits = [];
  if (c.remaining != null) {
    bits.push(`剩 ${Number(c.remaining).toLocaleString()} 积分`);
  } else if (c.status === 'login_required') {
    bits.push('登录失效，查不到积分');
  } else if (c.subscription && !c.subscription.skipped) {
    bits.push('订阅额度按月度已用比例计，无绝对积分');
  } else if (c.status === 'unknown') {
    bits.push('积分未获取');  // 查过但没有余额（不是 0 积分），给个准话
  } else if (c.status === 'disabled') {
    return '';  // 已下线：账号卡已有下线状态，不再补一句
  } else {
    return '';  // 没余额也没订阅：不写一句「—」占地方
  }
  if (c.last_delta) {
    const s = c.last_delta > 0 ? '+ ' + c.last_delta : String(c.last_delta);
    bits.push(`最近变动 ${s}`);
  }
  if (c.avg_per_call != null) bits.push(`单次约 ${c.avg_per_call}`);
  if (c.updated_at) bits.push(`更新于 ${dbwFmtTime(c.updated_at)}`);
  return bits.join(' · ');
}

/** 会员小标签（卡片标题行右侧）：只有 credits 给出订阅信息才渲染。 */
function _dbw_member_tag(c) {
  const text = _dbw_member_text(c);
  if (!text) return '';
  return `<span class="tag" style="font-size:10px;padding:0 5px;line-height:1.6" title="${esc(text)}">${esc(text)}</span>`;
}

// ---- 积分拉取 / 刷新（面板标题栏「刷新积分」按钮）----

// 积分接口连续失败时的退避：失败后不立刻再打，每失败一次就往后拖，封顶 5 分钟
// （面板 30s 重绘会触发 dbwLoadCredits，不能让它变成「每 30s 打一通失败请求」）。
let DBW_CREDITS_FAILS = 0;

/** 拉一次积分快照（GET，不打上游）。在飞复用；30s 内不重拉，除非 force。
 *  失败走退避：首次失败后等 1 分钟再试，之后每次翻倍、封顶 5 分钟，成功清零
 *  （面板 30s 重绘会反复调这里，不能让失败变成「每 30s 打一通」）。 */
function dbwLoadCredits(force) {
  if (DBW_CREDITS_INFLIGHT) return DBW_CREDITS_INFLIGHT;
  const backoff = DBW_CREDITS_FAILS ? Math.min(30000 * Math.pow(2, DBW_CREDITS_FAILS), 300000) : 30000;
  if (!force && Date.now() - DBW_CREDITS_AT < backoff) return Promise.resolve();
  DBW_CREDITS_AT = Date.now();
  const p = Promise.resolve().then(() => api('/ui/api/doubaowork/credits'))
    .then(r => {
      DBW_CREDITS_FAILS = 0;
      const changed = JSON.stringify(r) !== JSON.stringify(DBW_CREDITS);
      DBW_CREDITS = r;
      if (changed && typeof renderDoubaoWorkPanel === 'function') renderDoubaoWorkPanel();
      return r;
    })
    .catch(() => {
      DBW_CREDITS_FAILS += 1;
      DBW_CREDITS_AT = Date.now();  // 失败重新起算退避窗口
      return null;
    })
    .finally(() => {
      if (DBW_CREDITS_INFLIGHT === p) DBW_CREDITS_INFLIGHT = null;
    });
  DBW_CREDITS_INFLIGHT = p;
  return p;
}

/** 「刷新积分」：逐账号调上游 overview（POST 强制刷新），成功后局部更新卡片。
 *
 *  注意：成功后 `renderDoubaoWorkPanel()` 会把整个面板的 innerHTML 重写，
 *  `btn` 那个节点随之失效——所以转圈态要在**重绘之前**就复位，别指望 finally
 *  里改旧节点（那已经不是页面上的按钮了）。另外万一重绘时序不同，兜底用
 *  data 属性找回**当前**的按钮复位，避免出现「一直转圈」的僵尸按钮。 */
async function dbwRefreshCredits(btn) {
  if (DBW_CREDITS_INFLIGHT) return DBW_CREDITS_INFLIGHT;
  if (btn) { btn.disabled = true; btn.classList.add('spinning'); }
  DBW_CREDITS_AT = Date.now();
  const resetBtn = () => {
    if (btn && btn.isConnected) {
      btn.disabled = false; btn.classList.remove('spinning');
    }
    // 面板可能已经整块重绘过：按 data 属性找当前那颗按钮复位（不覆写 SVG 图标）。
    const cur = document.querySelector('#doubaowork-panel [data-dbw-refresh-credits]');
    if (cur && cur.isConnected) {
      cur.disabled = false; cur.classList.remove('spinning');
    }
  };
  const p = Promise.resolve()
    .then(() => api('/ui/api/doubaowork/credits/refresh',
      {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'}))
    .then(r => {
      DBW_CREDITS_FAILS = 0;
      DBW_CREDITS = r;
      dbwToast('已刷新积分');
      if (DBW_CREDITS_INFLIGHT === p) DBW_CREDITS_INFLIGHT = null;
      resetBtn();  // 先复位按钮并清在飞标记，再整块重绘，避免新按钮继承 disabled/spinning
      if (typeof renderDoubaoWorkPanel === 'function') renderDoubaoWorkPanel();
      return r;
    })
    .catch(e => {
      dbwToast(`刷新积分失败：${e && e.message ? e.message : e}`);
      resetBtn();
      return null;
    })
    .finally(() => {
      if (DBW_CREDITS_INFLIGHT === p) DBW_CREDITS_INFLIGHT = null;
    });
  DBW_CREDITS_INFLIGHT = p;
  return p;
}

function dbwToast(msg) { if (typeof toast === 'function') toast(msg); }

// ---- 账号加载 ----

let DBW_ACCTS_LAST_FETCH = 0;
function resetDbwAcctsShortCache() { DBW_ACCTS_LAST_FETCH = 0; }
async function loadDoubaoWorkAccounts(force) {
  if (!force && DBW_ACCTS && DBW_ACCTS.length
      && Date.now() - DBW_ACCTS_LAST_FETCH < 3000) return;
  return acctFetch('doubaowork', () => (async function() {
    DBW_ACCTS_LAST_FETCH = Date.now();
    try {
      const r = await api('/ui/api/doubaowork/accounts');
      if (!r.enabled) { DBW_ACCTS = []; return; }
      const list = r.accounts || [];
      if (JSON.stringify(list) === JSON.stringify(DBW_ACCTS)) return;  // 没变不动 DOM
      DBW_ACCTS = list;
      if (ACCT_NO_RERENDER) fillDoubaoWorkAccounts(list);
      else if (typeof renderDoubaoWorkPanel === 'function') renderDoubaoWorkPanel();
      syncQuotaFold();
    } catch (e) {
      // 静默：账号接口抖动不清面板，下轮 30s 自动重试
    }
  })());
}

/** 账号快照就地回填（静默重绘期间用，避免整卡重渲冲掉别处 DOM）。 */
function fillDoubaoWorkAccounts(accts) {
  for (const a of accts) {
    const el = document.querySelector(`#doubaowork-panel [data-dbw-idx="${a.index}"]`);
    if (!el) continue;
    el.textContent = _dbw_acct_name(a, a.id);
    if (el.nextElementSibling && el.nextElementSibling.hasAttribute('data-dbw-sub')) {
      el.nextElementSibling.remove();
    }
    const sub = _dbw_sub_html(a);
    if (sub) el.insertAdjacentHTML('afterend', sub);
  }
}

// 兼容旧名（其它文件/测试可能仍调 dbwRefreshAccounts）。
async function dbwRefreshAccounts() {
  await loadDoubaoWorkAccounts();
}

// ---- 账号写操作（顺位 / 删除 / 改名 / 刷新昵称 / 导入）----

/** ▲▼ / 📌 置顶：提交完整 id 顺序到 /accounts/order，持久化顺位。 */
async function doubaoworkMoveAccount(idx, delta, id, pin) {
  if (DBW_MOVING) return;
  DBW_MOVING = true;
  try {
    if (!DBW_ACCTS || !DBW_ACCTS.length) {
      const r0 = await api('/ui/api/doubaowork/accounts');
      DBW_ACCTS = r0.accounts || [];
    }
    const plan = acctMovePlan(DBW_ACCTS, idx, delta, id, pin, false);
    if (!plan) return;
    const r = await api('/ui/api/doubaowork/accounts/order', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ids: plan.ids}),
    });
    DBW_ACCTS = r.accounts || [];
    const acctApply = typeof acctApplySnapshotAndRender === 'function'
      ? acctApplySnapshotAndRender : null;
    if (acctApply && r.quota) {
      acctApply(r.quota, () => renderDoubaoWorkPanel());
    } else if (typeof renderDoubaoWorkPanel === 'function') {
      renderDoubaoWorkPanel();
      if (typeof syncQuotaFold === 'function') syncQuotaFold();
    }
    dbwToast('顺位已更新');
  } catch (e) {
    dbwToast('调整失败：' + (e && e.message ? e.message : e));
  } finally {
    DBW_MOVING = false;
  }
}

/** 删除账号（标准确认弹窗 confirmAccountDelete，不用浏览器原生 confirm）。 */
async function doubaoworkDeleteAccount(id) {
  if (!id || DBW_BUSY) return;
  const a = _dbw_acct_by_id(id);
  const name = _dbw_acct_name(a, id.slice(-6));
  if (!(await confirmAccountDelete({
      title: '删除豆包工作账号',
      name,
      extra: '该账号的本地 Cookie 会一并移除，转发不再使用它。如果只是登录过期，重新从本机导入或粘贴 Cookie 即可恢复，不必删号。',
      yes: '删除该账号'}))) return;
  DBW_BUSY = true;
  try {
    const r = await api('/ui/api/doubaowork/accounts/delete', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({id}),
    });
    DBW_ACCTS = r.accounts || [];
    dbwToast(`已删除 ${name}`);
    if (r.quota && typeof acctApplySnapshotAndRender === 'function') {
      acctApplySnapshotAndRender(r.quota, () => renderDoubaoWorkPanel());
    } else if (typeof renderDoubaoWorkPanel === 'function') {
      renderDoubaoWorkPanel();
      if (typeof syncQuotaFold === 'function') syncQuotaFold();
    }
  } catch (e) {
    dbwToast(`删除失败：${e && e.message ? e.message : e}`);
  } finally {
    DBW_BUSY = false;
    ACCT_CONFIRM_OPEN = false;  // 确认时从 confirmAccountDelete 接手的锁，到这里才放
  }
}

/** 手动刷新昵称：对池内未失效/未过期账号并发重拉 passport 昵称。 */
async function doubaoworkRefreshNicknames() {
  if (DBW_BUSY) return;
  DBW_BUSY = true;
  const btn = document.querySelector('#doubaowork-panel [data-dbw-refresh-nicknames]');
  if (btn) { btn.disabled = true; btn.classList.add('spinning'); }
  try {
    const r = await api('/ui/api/doubaowork/accounts/refresh-nicknames', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}',
    });
    DBW_ACCTS = r.accounts || [];
    const upd = (r.updated || []).length;
    const failed = (r.failed || []).length;
    dbwToast(`已刷新昵称：更新 ${upd} 个${failed ? `，失败 ${failed} 个` : ''}`);
  } catch (e) {
    dbwToast(`刷新昵称失败：${e && e.message ? e.message : e}`);
  } finally {
    DBW_BUSY = false;
    if (btn && btn.isConnected) { btn.disabled = false; btn.classList.remove('spinning'); }
    if (typeof renderDoubaoWorkPanel === 'function') renderDoubaoWorkPanel();
    if (typeof syncQuotaFold === 'function') syncQuotaFold();
  }
}

async function dbwImportLocal() {
  if (DBW_BUSY) return;
  DBW_BUSY = true;
  try {
    const r = await api('/ui/api/doubaowork/accounts/import-local', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({cdp: false}),  // 纯 HTTP 渠道不碰 CDP/9223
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

// ---- 跨账号积分合计（面板头部 pat-head-mid 胶囊）----

/** 头部「剩 X 积分 · N 账号合计」的跨账号汇总（Trae 同款 quotaAccountTotal 思路）。
 *
 *  数据只来自 DBW_CREDITS.accounts 里**有数值 remaining** 的账号（查不到/登录
 *  失效/已下线的账号不参与合计——它们卡里本来也没有余额数，不能凭空当 0）。
 *  积分没有可靠的分母（活动赠送额度只有余额，没有总上限），而 `quotaAccountTotal`
 *  只在 `total > 0` 时才写「已用 N%」——传 `total: null` 它会把账号当「没额度」
 *  跳过，所以这里自己拼一段和 `quotaAccountTotal` 同样式的胶囊：只显示
 *  「剩 X 积分 · N 账号合计」，**绝不显示「已用 100%」这种误导文案**。
 *
 *  账号名做成逐号在 title 里的明细（截图里看不出的来历，悬停可查）。
 *  还没加载回来（DBW_CREDITS 为 null）时返回加载占位，不显示 0。 */
function dbwCreditsSumCapsule(credits) {
  if (!credits || !Array.isArray(credits.accounts)) {
    return '<span class="muted" style="font-size:11px">积分汇总加载中…</span>';
  }
  const rows = [];
  for (const c of credits.accounts) {
    if (!c || c.remaining == null) continue;
    const rem = Number(c.remaining);
    if (!Number.isFinite(rem)) continue;
    rows.push({name: _dbw_acct_name({id: c.uid, alias: c.alias, nickname: c.nickname, label: c.name}), rem});
  }
  if (!rows.length) return '';
  const remSum = rows.reduce((a, r) => a + r.rem, 0);
  const tip = `跨账号合计：各账号卡剩余积分相加\n`
    + rows.map((r, i) => `${i + 1}. ${r.name}：剩 ${r.rem.toLocaleString()}`).join('\n');
  return `<span class="mono" title="${esc(tip)}">`
    + `<span style="color:var(--ok);font-weight:600">剩 ${remSum.toLocaleString()}</span>`
    + `<span class="muted" style="font-size:11px"> 积分 · ${rows.length} 账号合计</span></span>`;
}

// ---- 面板渲染 ----

function renderDoubaoWorkPanel() {
  const panel = document.getElementById('doubaowork-panel');
  if (!panel) return;
  const dw = (BENEFITS.providers || []).find(p => p.id === 'doubaowork' && !p.disabled);
  if (!dw) { panel.innerHTML = ''; return; }
  if (dw.loading || dw.load_error) return renderQuotaLoadingCard(panel, '豆包工作', '纯 HTTP 多模型', dw);

  const accts = DBW_ACCTS || [];
  const n = Math.max(accts.length, 1);
  const multi = accts.length > 1;

  // 账号卡片：标题（别名/昵称/尾号）、状态副标题、积分摘要、标准按钮组。
  // 快照没到（首屏首渲 accts 为空）时先用占位卡兜底，等 loadDoubaoWorkAccounts
  // 回来整卡重渲出带 id 的按钮。
  const rows = accts.length
    ? accts.map((a, i) => {
        const idx = a.index || (i + 1);
        const renameBtn = acctRenameButton('doubaowork', a);
        const moveBtns = n > 1 ? acctMoveButtons('doubaowork', idx, n, a.id) : '';
        const disableBtn = acctDisableButton('doubaowork', a);
        const delBtn = acctDeleteButton('doubaowork', a, '登录失效/不再使用时');
        const logsBtn = `<button class="ghost" title="查看豆包官方额度消耗明细" onclick="openUsageLogs('doubaowork','${esc(a.id)}')">📜 明细</button>`;
        const rowBtns = acctToolbar('doubaowork', {
          acct: a, buttons: `${logsBtn}${renameBtn}${moveBtns}${disableBtn}${delBtn}`,
        });
        const c = dbwCreditFor(a.id);
        const creditText = _dbw_credit_text(c);
        const memTag = _dbw_member_tag(c);
        const creditLine = creditText
          ? `<div class="muted" style="font-size:12px" data-dbw-credit>${esc(creditText)}</div>` : '';
        return `
        <div class="pat-pkg" data-dbw-uid="${esc(a.id)}">
          <span class="pat-pkg-name" data-dbw-idx="${esc(idx)}">${esc(_dbw_acct_name(a, '豆包工作 #' + idx))}</span>
          ${memTag}
          ${_dbw_sub_html(a)}
          ${creditLine}
          ${rowBtns}
        </div>`;
      }).join('')
    : '';

  const usable = accts.filter(a => a.status === 'ok').length;
  const head = `
    <div class="pat-head">
      <span class="name">豆包工作</span>
      <span class="tag">${multi ? '多账号 · 自动切换' : '纯 HTTP 多模型'}</span>
      <span class="pat-head-mid">${dbwCreditsSumCapsule(DBW_CREDITS)}
        <span class="muted" style="font-size:11px"> · 账号 ${accts.length} 个 · 可用 ${usable} 个</span>
      </span>
      <span class="pat-head-actions">
        <span class="provider-quota-icons">
          ${quotaHeaderIconButton('import', {
            label: '从本机导入',
            tip: '从本机导入：从本机豆包工作 App 一次性导入全部已登录账号的 Cookie（纯 HTTP，不碰 CDP）',
            onclick: 'dbwImportLocal()',
          })}
          ${quotaHeaderIconButton('refreshNickname', {
            label: '刷新昵称',
            tip: '刷新昵称：重拉 passport 昵称（失效/过期账号跳过）',
            attrs: 'data-dbw-refresh-nicknames',
            disabled: DBW_BUSY,
            cls: DBW_BUSY ? 'spinning' : '',
            onclick: 'doubaoworkRefreshNicknames()',
          })}
          ${quotaHeaderIconButton('refreshCredits', {
            label: '刷新积分',
            tip: '刷新积分：逐账号调上游 overview 刷新剩余积分（不动账号池）',
            attrs: 'data-dbw-refresh-credits',
            disabled: !!DBW_CREDITS_INFLIGHT,
            cls: DBW_CREDITS_INFLIGHT ? 'spinning' : '',
            onclick: 'dbwRefreshCredits(this)',
          })}
          ${providerRefreshButton('doubaowork')}
        </span>
      </span>
    </div>`;

  panel.innerHTML = `
    <div class="chart-card" style="margin-top:14px" data-doubaowork-panel>
      ${head}
      <div class="pat-quota-grid">${rows || '<div class="empty" style="padding:12px 0">还没有账号：点「从本机导入」导入</div>'}</div>
    </div>`;
  loadDoubaoWorkAccounts();
  // 积分快照按需拉一次（在飞复用 + 30s 节流）：面板 30s 重绘不会叠发。
  if (!DBW_CREDITS) dbwLoadCredits();
}
