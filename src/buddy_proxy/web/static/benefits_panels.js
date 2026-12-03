// ---- TRAE PAT 面板（额度页末尾整宽卡片）----
// 结构：每个账号的 token 状态直接回填到对应 PAT #N 额度卡标题；模型负载放在
// 账号卡之后，内部两栏排列。默认读缓存（GET，不触网），点「更新」再强制查询。
function renderTraepatPanel() {
  const panel = document.getElementById('traepat-panel');
  if (!panel) return;
  const pat = (BENEFITS.providers || []).find(p => p.id === 'traepat' && !p.disabled && p.quota && p.quota.supported);
  if (!pat) { panel.innerHTML = ''; return; }

  // 日包/周包按「PAT #N」分组（label 形如「PAT #1 · Orange 包」）。
  // 查询失败说明条（unreachable/query_failed 标记、label「PAT 额度网关不可达」
  // 等）不进卡片：它没有「 · 」后缀会被拆成独立一组，网关一抖就整页冒出
  // 「Trae PAT (服务账号直连) / 账号状态加载中… / 剩 10/10 个账号本轮未取到新
  // 数据…」的奇怪首卡（用户 2026-10-12）。失败状态由账号行的 token/冷却小字
  // 与 keeper 行传达；后端条目保留（benefits.py 的短缓存判定要用）。
  const groups = new Map();
  for (const it of pat.quota.items || []) {
    if (it.unreachable === true || it.query_failed === true) continue;
    const idx = it.label.indexOf(' · ');
    const grp = idx >= 0 ? it.label.slice(0, idx) : (pat.name || 'PAT');
    const sub = idx >= 0 ? it.label.slice(idx + 3) : it.label;
    if (!groups.has(grp)) groups.set(grp, []);
    groups.get(grp).push(Object.assign({}, it, {label: sub}));
  }
  const quotaHtml = [...groups.entries()].map(([grp, its]) => {
    const m = /^PAT #(\d+)$/.exec(grp);
    const idx = m ? Number(m[1]) : null;
    const attrs = idx == null ? '' : ` data-pat-idx="${idx}"`;
    return `<div class="pat-pkg"${attrs}>
      <div class="pat-pkg-head">
        <div class="pat-pkg-name">${esc(grp)}</div>
        <!-- 副标题先留空位：账号数据回填前的「账号状态加载中…」会被误读成
             出错（用户 2026-10-12），改静默占位，loadTraepatAccounts 回填或
             出错时才显示文字 -->
        <div class="pat-pkg-status muted"></div>
      </div>
      ${quotaItemsHtml(its, 'pat:' + grp)}
    </div>`;
  }).join('') || '<div class="empty" style="padding:12px 0">无额度数据</div>';

  // 没有账号卡（未登录 / 网关全挂）就收起明细，标题行留徽标与展开开关。
  const fold = quotaProviderFold(groups.size ? pat.quota.items || [] : 'empty', 'traepat');
  panel.innerHTML = `
    <div class="chart-card" style="margin-top:14px">
      <div class="pat-head">
        <span class="name">Trae PAT</span>
        <span class="tag">多账号 · 自愈</span>${fold.badge}
        <span class="pat-head-mid">${quotaAccountTotal(groups)}
          <span class="pat-keeper" id="pat-keeper"></span>
        </span>
        <span class="pat-head-actions">${fold.toggle}<span id="traepat-routing">${providerSessionRotationToggle('traepat', groups.size > 1)}</span>${providerRefreshButton('traepat')}
        <!-- 低频操作（从 IDE 导入 / 补签 Token）收进「…」：标题行按钮从 4 个降到 3 个，
             用户 2026-12-03 实报「开关太多」。用 modal，与账号卡「…」同一交互。 -->
        <button class="ghost" title="更多操作（从 IDE 导入 / 补签 Token）"
                onclick="traepatMoreMenu(this)">…</button></span>
      </div>
      ${fold.bodyStart}<div class="pat-quota-grid">${quotaHtml}</div>
      <div id="traepat-account-error"></div>
      <div class="pat-load-section">
        <div class="pat-col-head">
          <span>模型负载</span><span class="grow"></span>
          <button class="primary" onclick="loadTraepatStatus(this, true)">更新</button>
        </div>
        <div id="traepat-status"><div class="empty" style="padding:8px 0">加载中…</div></div>
      </div>${fold.bodyEnd}
    </div>`;
  loadTraepatAccounts();
  loadTraepatStatus(null, false);
  syncPatStatusAuto();  // 面板每次重建（含 30s loadAll）后按当前页是否可见起停自动刷新
}

async function loadTraepatAccounts() {
  const panel = document.getElementById('traepat-panel');
  const keeperBox = document.getElementById('pat-keeper');
  const errorBox = document.getElementById('traepat-account-error');
  if (!panel) return;
  try {
    // 同一通道在飞时复用（acctFetch）：30s 轮询 + 整页重绘叠加不再并排多发
    const r = await acctFetch('traepat', () => api('/ui/api/traepat/accounts'));
    if (!r.enabled) { panel.innerHTML = ''; return; }
    // 账号「…」菜单要读 alias/internal 决定菜单文案，存一份全局快照。
    window.__TRAEPAT_ACCTS = r.accounts || [];
    // 额度网关不可达时分组可能为空，以真实账号快照补开关，不把多号误判成单号。
    const routingBox = document.getElementById('traepat-routing');
    if (routingBox) routingBox.innerHTML = providerSessionRotationToggle('traepat', (r.accounts || []).length > 1);
    const tokenText = t => t === 'ok' ? 'token 正常' : t === 'expiring' ? 'token 临期' : '无 token';
    for (const [i, a] of (r.accounts || []).entries()) {
      // accounts 按 priority 排序，但额度 label 的 #N 是配置原始下标；以后者为准。
      const idx = Number(a.display_index) || (i + 1);  // 兼容滚动升级时的旧响应
      const card = panel.querySelector(`[data-pat-idx="${idx}"]`);
      if (!card) continue;  // 该账号本轮无额度数据时不凭空造一张空卡
      const name = card.querySelector('.pat-pkg-name');
      const status = card.querySelector('.pat-pkg-status');
      const displayName = a.alias ? `${a.alias}（${a.id}）` : a.id;
      if (name) name.textContent = `PAT #${idx}（${displayName}）`;
      const bits = [tokenText(a.token)];
      if (a.hours_left != null) bits.push(`剩 ${a.hours_left}h`);
      // 内网员工号：glm/deepseek 走内部 Copilot 通道**不扣额度**，但 gpt 系列
      // 照常记日包。2026-12-03 逐模型对照实测（调一次前后各查一次额度）：
      //   glm-5.4            6 个包全部无变化
      //   deepseek-v4.1-flash 6 个包全部无变化
      //   gpt-6.1-sol        daily_gpt_6_1 3.76125 → 3.76132 ✅ 计费
      // 必须显式标出来——否则用户看到日包 used=0 会以为是「没在用」，实际是
      // 「压根不计费」，两种语义完全不同。
      if (a.internal) bits.push('内网通道 · glm/deepseek 不扣额度，gpt 照常计费');
      for (const c of a.cooling || []) bits.push(`${c.kind} 冷却 ${c.minutes_left}min`);
      // 1005/4026 跳过状态（账号×模型级）
      for (const s of a.model_skips || []) bits.push(`${s.model} 跳过 ${s.minutes_left}min`);
      if (status) {
        status.textContent = bits.join(' · ');
        status.classList.toggle('warn', a.token !== 'ok' || (a.cooling || []).length > 0);
      }
      // 账号操作：只留顺位 ▲▼ 常驻，改名/内网开关/删除收进「…」。
      // 原来 ✎▲▼✕ 四个按钮绝对定位在右上角，会压住「token 正常 · 剩 Xh」状态行
      // （用户 2026-12-03 截图实报重叠）——收进菜单后既解决重叠也减少按钮。
      const head = card.querySelector('.pat-pkg-head');
      if (head) {
        let btns = head.querySelector('.pat-ops');
        if (!btns) {
          btns = document.createElement('span');
          btns.className = 'pat-ops';
          head.appendChild(btns);
        }
        const n = (r.accounts || []).length;
        // 只留 ▲▼（不用 acctMoveButtons：它还带「📌 置顶」文字按钮，PAT 卡里太宽）
        const pos = i + 1;
        const moveBtns = n > 1
          ? `<button class="ghost" title="上移（更优先使用）" ${pos <= 1 ? 'disabled' : ''} ` +
            `onclick="acctMove('traepat',${pos},-1,'${a.id}')">▲</button>` +
            `<button class="ghost" title="下移" ${pos >= n ? 'disabled' : ''} ` +
            `onclick="acctMove('traepat',${pos},1,'${a.id}')">▼</button>`
          : '';
        // 「…」用 modal 而不是浮层：.pat-pkg 是 overflow:hidden，details 浮层会被
        // 裁掉（菜单只露出一半）。modal 走全站现成的 overlay 骨架，不受裁切影响。
        const moreBtn = `<button class="ghost" title="更多操作（改名 / 内网通道 / 删除）" ` +
          `onclick="traepatAcctMenu(this,'${a.id}')">…</button>`;
        btns.innerHTML = moveBtns + moreBtn;
      }
    }
    if (errorBox) errorBox.innerHTML = '';
    // keeper 自愈状态 → 总标题；账号 token 详情已经散到各自卡片标题。
    const k = r.keeper || {};
    const kAt = k.at ? new Date(k.at * 1000).toLocaleTimeString('zh-CN') : '—';
    const kState = k.env_ready === false ? '<span style="color:var(--warn)">换 token 端点不可达，等网络恢复</span>'
      : k.env_ready === true ? `上轮补签 ${((k.refreshed || []).length)} 个${(k.waiting || []).length ? `，待补 ${(k.waiting).length} 个` : ''}`
      : '尚未运行';
    if (keeperBox) keeperBox.innerHTML =
      `每 ${Math.round((r.keepalive_s || 0) / 60)} 分钟自愈 · ${kState}（${kAt}）`;
  } catch (e) {
    if (errorBox) errorBox.innerHTML =
      `<div class="empty" style="padding:8px 0">账号状态加载失败：${esc(e.message)}</div>`;
  }
}

async function refreshTraepatTokens(btn) {
  const old = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = '补签中…'; }
  try {
    const r = await api('/ui/api/traepat/refresh-tokens', {method: 'POST'});
    const n = (r.refreshed || []).length;
    const waiting = r.waiting || [];
    if (r.env_ready === false) {
      toast(`补签端点暂不可达，${waiting.length} 个账号等待中`, true);
    } else if (waiting.length) {
      toast(`已补签 ${n} 个，仍有 ${waiting.length} 个待补`, true);
    } else {
      toast(`✓ Token 补签完成${n ? `（更新 ${n} 个）` : '（无需更新）'}`);
    }
    await loadTraepatAccounts();
  } catch (e) { toast('Token 补签失败：' + e.message, true); }
  if (btn) { btn.disabled = false; btn.textContent = old || '补签 Token'; }
}

async function importTraepatFromIde(btn) {
  const old = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = '导入中…'; }
  try {
    const r = await api('/ui/api/traepat/import-ide', {method: 'POST'});
    const action = r.updated ? '已更新' : '已导入';
    const who = r.uid || r.id || 'desktop';
    toast(`✓ ${action} IDE 账号 ${who}（共 ${r.total} 个）`);
    await loadTraepatAccounts();
  } catch (e) { toast('从 IDE 导入失败：' + e.message, true); }
  if (btn) { btn.disabled = false; btn.textContent = old || '从 IDE 导入'; }
}

// ---- traepat 账号排序 / 删除（与其他通道的 MoveAccount/DeleteAccount 同形状）----

let TRAEPAT_MOVING = false;

async function traepatMoveAccount(idx, delta, id, pin) {
  if (TRAEPAT_MOVING) return;
  TRAEPAT_MOVING = true;
  try {
    // 按钮随额度数据先到、账号状态可能还没回：补一次快照。
    // 不走 acctFetch——加载器整个在飞去重，借到的可能是重排前那趟。
    const r0 = await api('/ui/api/traepat/accounts');
    const accts = r0.accounts || [];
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
    await api('/ui/api/traepat/accounts/order', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ids})});
    const movedName = (accts.find(a => a.id === moved) || {}).alias || moved;
    toast(`${movedName} 已移到顺位 #${to}`);
    refreshAll();
  } catch (e) { toast('调整失败: ' + e.message, true); }
  finally { TRAEPAT_MOVING = false; }
}

// ---- PAT 面板下拉菜单（挂 body 的 fixed 浮层）----
// 不能用 details 浮层：.pat-pkg 是 overflow:hidden，浮层会被裁掉；也不该用
// modal——点「…」弹个居中对话框太重（用户 2026-12-03：「点击变成弹窗？太奇怪了，
// 下拉菜单就行了」）。沿用 opick 的做法：fixed 定位挂 body，点外面/Esc 关闭，
// 菜单项是纯文字行（不是按钮）。
let _patMenuEl = null;

function patMenuClose() {
  if (_patMenuEl) { _patMenuEl.remove(); _patMenuEl = null; }
  document.removeEventListener('mousedown', patMenuOutside, true);
  document.removeEventListener('keydown', patMenuEsc, true);
}

function patMenuOutside(ev) {
  if (_patMenuEl && !_patMenuEl.contains(ev.target)) patMenuClose();
}

function patMenuEsc(ev) {
  if (ev.key === 'Escape') patMenuClose();
}

/** 在 anchor 按钮下方弹出菜单。items: [{label, onclick, danger}]。
 *  定位规则同 opick：右缘对齐按钮，超出视口翻到上方。 */
function patMenuOpen(anchor, items) {
  patMenuClose();
  const el = document.createElement('div');
  el.className = 'opick pat-menu';
  el.innerHTML = items.map((it, i) =>
    `<div class="opick-item${it.danger ? ' danger' : ''}" data-i="${i}">${esc(it.label)}</div>`
  ).join('');
  el.addEventListener('click', ev => {
    const row = ev.target.closest('.opick-item');
    if (!row) return;
    const it = items[Number(row.dataset.i)];
    patMenuClose();
    if (it && it.onclick) it.onclick();
  });
  document.body.appendChild(el);
  const b = anchor.getBoundingClientRect();
  el.style.visibility = 'hidden'; el.style.display = 'block';
  const ew = el.offsetWidth, eh = el.offsetHeight;
  const x = Math.min(b.right - ew, window.innerWidth - ew - 8);
  let y = b.bottom + 4;
  if (y + eh > window.innerHeight - 8) y = b.top - eh - 4;
  el.style.left = `${Math.max(8, x)}px`;
  el.style.top = `${Math.max(8, y)}px`;
  el.style.visibility = '';
  _patMenuEl = el;
  setTimeout(() => {  // 跳过打开这次 mousedown，否则立刻被 outside 关掉
    document.addEventListener('mousedown', patMenuOutside, true);
    document.addEventListener('keydown', patMenuEsc, true);
  }, 0);
}

/** 面板标题行「…」：从 IDE 导入 / 补签 Token。 */
function traepatMoreMenu(btn) {
  patMenuOpen(btn, [
    {label: '从 IDE 导入', onclick: () => importTraepatFromIde()},
    {label: '补签 Token', onclick: () => refreshTraepatTokens()},
  ]);
}

/** 账号「…」：改名 / 内网通道开关 / 删除。 */
function traepatAcctMenu(btn, id) {
  // 从面板已渲染的按钮闭包拿不到账号快照，直接读全局缓存（loadTraepatAccounts
  // 每轮回填时写入）；没有就按外网、无别名处理。
  const a = (window.__TRAEPAT_ACCTS || []).find(x => x.id === id) || {id, alias: '', internal: false};
  patMenuOpen(btn, [
    {label: '改名', onclick: () => acctRenamePrompt('traepat', id)},
    {label: a.internal ? '关闭内网通道' : '开启内网通道',
     onclick: () => setTraepatInternal(id, !a.internal)},
    {label: '删除账号', danger: true, onclick: () => acctDelete('traepat', id)},
  ]);
}

/** 切换账号内网通道（copilot-cn.bytedance.net）。
 *  字节员工号走内网不扣 standard 日额度，但需连办公网/VPN——断开时该号会失败，
 *  不影响其他外网账号。 */
async function setTraepatInternal(id, on) {
  try {
    await api('/ui/api/traepat/accounts/internal', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({id, internal: !!on})});
    toast(on ? `${id} 已切到内网通道（copilot-cn，需连办公网）`
             : `${id} 已切回外网通道`);
    refreshAll();
  } catch (e) { toast('切换失败: ' + e.message, true); }
}

async function traepatDeleteAccount(id) {
  if (TRAEPAT_MOVING) return;
  const r0 = await api('/ui/api/traepat/accounts');
  const a = (r0.accounts || []).find(x => x.id === id);
  const name = (a && (a.alias || a.id)) || id;
  if (!(await confirmAccountDelete({
      title: '删除 traepat 账号',
      name,
      extra: '删除后该账号不再参与转发，凭据与本地缓存一并清除。',
      yes: '删除该账号'}))) return;
  TRAEPAT_MOVING = true;
  try {
    await api('/ui/api/traepat/accounts/delete', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({id})});
    toast(`${name} 已删除`);
    refreshAll();
  } catch (e) { toast('删除失败: ' + e.message, true); }
  finally {
    TRAEPAT_MOVING = false;
    ACCT_CONFIRM_OPEN = false;
  }
}

