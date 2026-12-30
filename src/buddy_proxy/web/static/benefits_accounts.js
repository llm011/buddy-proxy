// ---- 多账号额度面板公共 helper（新通道接入时直接复用）----
// antigravity / kimi / qoder 的「多账号 · 自动切换」面板是同一模板：按「<通道名> #N」
// 分组额度条目、每组一块（标题=账号名、副标题=状态、↻/▲▼/✕ 按钮组）、账号快照
// 异步回填就地更新。那三处已稳定、各有密集 node 桩测试覆盖，故不动它们；本文件
// 把可复用件抽成参数化 helper，**新接入的多账号通道（如 dumate）用它一处组装**，
// 未来再接入照 dumatePanel 的样子写一个 CONFIG 即可，不必重抄这套逻辑。
//
// 复用件：confirmAccountDelete（删除确认弹窗）/ acctSubHtml（账号状态副标题）/
//         acctMoveButtons（▲▼ 顺位）/ acctDeleteButton + acctRowButtons（账号按钮组）/
//         groupAccountsByPrefix（按「<Prefix> #N」切分组）/ acctLoad（账号快照回填，
//         含首份快照整卡重渲 + 就地回填 + syncQuotaFold 校准）
//
// 依赖 app.js 全局：api / toast / esc / refreshAll / syncQuotaFold / closeModal / setModalFoot
// 以及 benefits.js 全局：BENEFITS / quotaItemsHtml / quotaItemHtml / refreshProviderQuota。
'use strict';

// 删除确认弹窗（各多账号通道共用）：复用 index.html 的 overlay/modal 骨架，不用系统
// confirm。Promise 化：「删除该账号」resolve(true)；取消/遮罩/Esc（汇入 closeModal）
// resolve(false)。closeModal 是 app.js 全局函数，临时替换拦下全部关闭路径、关完还原。
let ACCT_CONFIRM_OPEN = false;
//: 已开启「负载均衡」的通道 id 列表（GET /ui/api/settings 的 load_balance）。
//: 放模块级而不是 DOM：整页 30s 重建一次，DOM 上的状态会被冲掉。
let LOAD_BALANCE_ON = [];
//: 已开启「会话轮转」的通道 id 列表（GET /ui/api/settings 的 session_rotation，
//: 与 LOAD_BALANCE_ON 互斥）。
let SESSION_ROTATION_ON = [];
//: 被手动「临时下线」的账号键列表（GET /ui/api/settings 的 disabled_accounts，
//: 形如 "antigravity:u@x.com"）。账号卡片据此渲染「禁用/启用」按钮态。
let DISABLED_ACCOUNTS = [];
//: 已开启均衡的通道里，哪些模型因「缓存按账号隔离」被自动跳过。
//: {provider: [model, ...]}，来源 GET /ui/api/settings 的 load_balance_excluded。
//: 与 LOAD_BALANCE_ON 分开存：一个是「开没开」，一个是「开了之后哪些模型不跟着转」。
let LOAD_BALANCE_EXCLUDED = {};
function confirmAccountDelete(opts) {
  if (ACCT_CONFIRM_OPEN) return Promise.resolve(false);
  ACCT_CONFIRM_OPEN = true;
  return new Promise(resolve => {
    let done = false;
    const finish = v => {
      if (done) return;
      done = true;
      // 确认（v=true）时**不在这里清锁**：resolve 是微任务，调用方的在飞锁置位要等
      // 下一拍——这中间窗口里再点 ✕ 会叠开第二个确认框永远等不到表态（前端测试
      // test_delete_account_inflight_clicks_ignored 抓过）。锁交给确认方（delete 的
      // finally）在请求真正收尾后清；取消（v=false）没有后续请求，立即清。
      if (!v) ACCT_CONFIRM_OPEN = false;
      resolve(v);
    };
    document.getElementById('modal-title').textContent = opts.title;
    document.getElementById('modal-body').innerHTML =
      `<p style="margin:0 0 6px">确定删除 <b>${esc(opts.name)}</b>？</p>` +
      `<p class="muted" style="margin:0;font-size:12px">${opts.extra}</p>`;
    setModalFoot(
      `<button class="ghost" onclick="closeModal()">取消</button>` +
      `<button class="danger" onclick="globalThis.__acctDelYes()">${esc(opts.yes || '删除该账号')}</button>`);
    const prevClose = globalThis.closeModal;
    globalThis.closeModal = () => {
      globalThis.closeModal = prevClose;   // 先还原再走原关闭，别的弹窗不受污染
      finish(false);
      if (prevClose) prevClose();
    };
    globalThis.__acctDelYes = () => { finish(true); globalThis.closeModal(); };
    document.getElementById('overlay').classList.add('show');
  });
}

// 冷却时长格式化：≥2h 按小时（6h 拉黑档读着不像「360min」），否则按分钟。
function acctCoolLeft(min) {
  return min >= 120 ? (min / 60).toFixed(1) + 'h' : min + 'min';
}

/** 账号状态副标题（进度条上面那行 muted 小字）。
 *  通用 bits：region / 冷却（cooling[].kind+minutes_left）。
 *  kind='blacklist' 标「疑似拉黑」引导删除；kind='quota'→「额度冷却」，其余→「账号冷却」。
 *  通道特有 bit（如 dumate 的累计签到）经 subExtra(a, bits) 注入。
 *  不再显示「token 剩 Xh」：access token 几小时就自动刷新（qoder 甚至曾把毫秒当
 *  秒算出 4.97 亿小时），对「还能用多久」毫无参考价值——用户 2026-10-05 明确不要。 */
function acctSubHtml(a, subExtra, dataAttr) {
  if (!a) return '';
  const bits = [];
  if (subExtra) subExtra(a, bits);
  if (a.region) bits.push(a.region === 'cn' ? 'CN 区' : 'Global 区');
  for (const c of a.cooling || []) {
    const left = acctCoolLeft(c.minutes_left);
    bits.push(c.kind === 'blacklist' ? `疑似拉黑 剩${left}`
      : `${c.kind === 'quota' ? '额度' : '账号'}冷却 ${left}`);
  }
  return bits.length
    ? `<div class="muted" style="font-size:11px;margin:1px 0 6px" ${dataAttr}>${esc(bits.join(' · '))}</div>`
    : '';
}

/** ✎ 改名按钮（要账号 id；快照没到时不渲染，同 ✕）。
 *  预填的当前显示名不内联进 onclick——alias 是用户自由文本（引号/反斜杠都可能有），
 *  字符串字面量拼参数会碎；prompt 里按 id 从各通道快照现查。 */
function acctRenameButton(pid, acct) {
  // 共用账号池的通道在按钮层就映射到实际 rename 端点（qoderintl 与 qoder
  // 同池同端点）——按钮 → 弹窗 → 提交整条链路只认端点 pid，不必每处特判。
  const ep = pid === 'qoderintl' ? 'qoder' : (pid === 'codebuddyintl' ? 'codebuddy' : pid);
  return acct
    ? `<button class="ghost" title="重命名该账号（只改显示名，凭据不动）" ` +
      `onclick="acctRenamePrompt('${ep}','${acct.id}')">✎</button>` : '';
}

/** 按账号 id 找显示名（备注名优先，其次昵称/邮箱，最后才退回裸 id）。
 *
 *  各通道的账号快照数组分散在不同文件里，且不是每个页面都会加载全部；
 *  所以这里逐个 typeof 守卫地拼起来查。弹窗标题、明细弹窗都要用这个，
 *  否则用户看到一串 pu-01a20304-… 根本认不出是哪个号。 */
function acctDisplayName(id) {
  if (!id) return '';
  const snap = [].concat(
    (typeof AG_ACCTS !== 'undefined' ? AG_ACCTS : []) || [],
    (typeof QODER_ACCTS !== 'undefined' ? QODER_ACCTS : []) || [],
    (typeof KIMI_ACCTS !== 'undefined' ? KIMI_ACCTS : []) || [],
    (typeof CODEX_ACCTS !== 'undefined' ? CODEX_ACCTS : []) || [],
    (typeof COPILOT_ACCTS !== 'undefined' ? COPILOT_ACCTS : []) || [],
    (typeof TRAE_ACCTS !== 'undefined' ? TRAE_ACCTS : []) || [],
    (typeof CODEBUDDY_ACCTS !== 'undefined' ? CODEBUDDY_ACCTS : []) || [],
    (typeof CODEBUDDY_INTL_ACCTS !== 'undefined' ? CODEBUDDY_INTL_ACCTS : []) || [],
    (typeof AGY_SAFE_ACCTS !== 'undefined' ? AGY_SAFE_ACCTS : []) || [],
    (typeof DUMATE_STATE !== 'undefined' && DUMATE_STATE ? DUMATE_STATE.accts : []) || [],
    (typeof KIRO_ACCTS !== 'undefined' ? KIRO_ACCTS : []) || [],
    (typeof INKSTONE_STATE !== 'undefined' && INKSTONE_STATE ? INKSTONE_STATE.accts : []) || [],
    (typeof RACCOON_ACCTS !== 'undefined' ? RACCOON_ACCTS : []) || [],
    (typeof DBW_ACCTS !== 'undefined' ? DBW_ACCTS : []) || [],
    (typeof LOOMY_ACCTS !== 'undefined' ? LOOMY_ACCTS : []) || [],
    (typeof BENEFITS !== 'undefined' && BENEFITS.providers
      ? BENEFITS.providers.flatMap(p => (p.checkin && p.checkin.accounts) || []) : []));
  const a = snap.find(x => x && x.id === id);
  return a ? (a.alias || a.name || a.email || a.nickname || a.id) : id;
}

/** 改名弹窗（四通道共用，复用 index.html 的 overlay/modal 骨架）。
 *  current 缺省时按 id 从快照数组现查；清空提交 = 恢复默认名（后端空串语义）。 */
function acctRenamePrompt(pid, id, current) {
  if (current == null) {
    // 预填从快照数组现查（守卫逻辑收在 acctDisplayName 里）
    current = acctDisplayName(id);
  }
  // 说明文字用和卡片标题一致的显示名；只有它和裸 id 不同时才把 id 作为
  // 灰色小字附在下面，既看得懂在改哪个号，又保留对账用的原始 id。
  const shown = current || id;
  const idHint = shown !== id
    ? `<div class="muted mono" style="font-size:11px;margin:0 0 8px">账号 id：${esc(id)}</div>` : '';
  document.getElementById('modal-title').textContent = '重命名账号';
  document.getElementById('modal-body').innerHTML =
    `<p style="margin:0 0 8px">给 <b>${esc(shown)}</b> 起个显示名 ` +
    `（只改管理页显示，凭据与顺位不动）：</p>` + idHint +
    `<input id="acct-rename-input" type="text" maxlength="64" value="${esc(current || '')}" ` +
    `style="width:100%" placeholder="留空则恢复默认名">` +
    `<p class="muted" style="margin:8px 0 0;font-size:12px">清空并保存 = 恢复默认名（邮箱 / 官方昵称）。</p>`;
  setModalFoot('<button class="ghost" onclick="closeModal()">取消</button>' +
    `<button class="primary" onclick="acctRenameSubmit('${pid}','${id}')">保存</button>`);
  document.getElementById('overlay').classList.add('show');
  const input = document.getElementById('acct-rename-input');
  if (input) {
    input.focus(); input.select();
    // 输入框里回车 = 点「保存」。用户敲完名字本能按 Enter，没这个监听
    // 就毫无反应（2026-12-04 实报）。Escape 走全局 closeModal，不重复处理。
    input.addEventListener('keydown', ev => {
      if (ev.key === 'Enter') { ev.preventDefault(); acctRenameSubmit(pid, id); }
    });
  }
}

async function acctRenameSubmit(pid, id) {
  const input = document.getElementById('acct-rename-input');
  const alias = input ? input.value.trim() : '';
  try {
    const r = await api(`/ui/api/${pid}/accounts/rename`, {
      method: 'POST', body: JSON.stringify({id, alias}),
    });
    // 就地更新快照（各面板的全局数组）+ 立即重渲，不等 30s 轮询。
    // 快照数组都在别的文件里用 let 声明，这里 typeof 守卫着取——本文件是
    // 'use strict'，直接引用未声明标识符会 ReferenceError（被 catch 吞成
    // 「重命名失败」，改名看似发了请求实际没生效）。
    // trae 不在 AG/QODER/KIMI/DUMATE 之列（它只有签到明细行、无快照数组），
    // 名字由后端 name 链（alias 优先）下发，renderBenefits 重渲即生效。
    const newAlias = (r && r.accounts && (r.accounts.find(x => x.id === id) || {}).alias) ?? alias;
    const snaps = [
      (typeof AG_ACCTS !== 'undefined' ? AG_ACCTS : null),
      (typeof QODER_ACCTS !== 'undefined' ? QODER_ACCTS : null),
      (typeof INTL_ACCTS !== 'undefined' ? INTL_ACCTS : null),
      (typeof KIMI_ACCTS !== 'undefined' ? KIMI_ACCTS : null),
      (typeof CODEX_ACCTS !== 'undefined' ? CODEX_ACCTS : null),
      (typeof TRAE_ACCTS !== 'undefined' ? TRAE_ACCTS : null),
      (typeof CODEBUDDY_ACCTS !== 'undefined' ? CODEBUDDY_ACCTS : null),
      (typeof CODEBUDDY_INTL_ACCTS !== 'undefined' ? CODEBUDDY_INTL_ACCTS : null),
      (typeof DUMATE_STATE !== 'undefined' && DUMATE_STATE ? DUMATE_STATE.accts : null),
      (typeof KIRO_ACCTS !== 'undefined' ? KIRO_ACCTS : null),
      (typeof INKSTONE_STATE !== 'undefined' && INKSTONE_STATE ? INKSTONE_STATE.accts : null),
      // raccoon 卡片标题同样走 alias 优先，改名后要就地更新，否则要等 30s 轮询。
      (typeof RACCOON_ACCTS !== 'undefined' ? RACCOON_ACCTS : null),
      (typeof DBW_ACCTS !== 'undefined' ? DBW_ACCTS : null),
      (typeof AGY_SAFE_ACCTS !== 'undefined' ? AGY_SAFE_ACCTS : null),
    ];
    for (const arr of snaps) {
      const a = (arr || []).find(x => x.id === id);
      if (a) {
        a.alias = newAlias;
        if (pid === 'kiro' || pid === 'inkstone') a.label = newAlias || a.name || a.id;
      }
    }
    // Trae/Qoder 签到明细行的名字来自后端，不在明细里复制 alias——照 rename
    // 响应就地改 name，免得要等下轮 benefits 轮询才看到新名字。
    if ((pid === 'trae' || pid === 'qoder') &&
        typeof BENEFITS !== 'undefined' && BENEFITS.providers) {
      const st = (r.accounts || []).find(x => x.id === id) || {};
      const displayName = pid === 'trae'
        ? st.nickname
        : (st.alias || st.name || st.email || st.id);
      for (const p of BENEFITS.providers) {
        const row = (p.checkin && p.checkin.accounts || []).find(x => x.id === id);
        if (row && displayName != null) row.name = displayName;
      }
    }
    if (typeof renderAntigravityPanel === 'function') renderAntigravityPanel();
    if (typeof renderKimiPanel === 'function') renderKimiPanel();
    if (typeof renderCodexPanel === 'function') renderCodexPanel();
    if (typeof renderCopilotPanel === 'function') renderCopilotPanel();
    if (typeof renderQoderPanel === 'function') renderQoderPanel();
    if (typeof renderQoderIntlPanel === 'function') renderQoderIntlPanel();
    if (typeof renderTraePanel === 'function') renderTraePanel();
    if (typeof renderCodebuddyPanel === 'function') renderCodebuddyPanel();
    if (typeof renderCodebuddyIntlPanel === 'function') renderCodebuddyIntlPanel();
    if (typeof renderDumatePanel === 'function') renderDumatePanel();
    if (typeof renderKiroPanel === 'function') renderKiroPanel();
    if (typeof renderRaccoonPanel === 'function') renderRaccoonPanel();
    if (typeof renderDoubaoWorkPanel === 'function') renderDoubaoWorkPanel();
    if (typeof renderAgySafePanel === 'function') renderAgySafePanel();
    if (typeof renderBenefits === 'function') renderBenefits();
    closeModal();
    toast(alias ? `已重命名为「${alias}」` : '已恢复默认名');
  } catch (e) {
    toast(`重命名失败：${e && e.message ? e.message : e}`, true);
  }
}

/** ▲▼ 顺位按钮（idx 渲染时 1-based，首尾禁用对应那个）。带 id 内联：重排响应回来后、
 *  面板重绘前 DOM 还挂旧按钮（idx 是旧顺序）——点按时按快照里该 id 的实际位次挪才
 *  不动错人。id 字符集由后端 _ID_RE 约束（字母数字 ._@-），内联进 onclick 安全。 */
function acctMoveButtons(pid, idx, n, id) {
  const arg = id ? `,'${id}'` : '';
  return acctPinButton(pid, idx, id) +
    `<button class="ghost" title="上移（更优先使用）" ${idx <= 1 ? 'disabled' : ''} ` +
    `onclick="acctMove('${pid}',${idx},-1${arg})">▲</button>` +
    `<button class="ghost" title="下移" ${idx >= n ? 'disabled' : ''} ` +
    `onclick="acctMove('${pid}',${idx},1${arg})">▼</button>`;
}

/** 📌 置顶按钮：一键把账号挪到顺位 #1（= 连点 ▲ 到顶）。
 *
 *  复用各通道现成的 ``MoveAccount(idx, delta, id, pin)``。pin 必须与相对位移分开传：
 *  id 会把 idx 校正到快照里的真实位次，若只按渲染时的 idx 算 delta，旧按钮在重排后
 *  再点会算错目标甚至变成 no-op。顺位 #1 本身就禁用，与 ▲ 的禁用口径一致。 */
function acctPinButton(pid, idx, id) {
  // 没有账号 id（首屏快照未到）就不能安全置顶：1-based 通道补拉新快照后仍会用
  // 旧 idx，可能挪错人；raccoon/kiro 的 indexOf(null) 则直接 no-op。等 id 回填再出按钮。
  if (!id) return '';
  // 带文字而不是裸符号：📌 单独一个字符用户看不出是干什么的（2026-11-25 实报）；
  // icon 与模型顺序页的置顶按钮统一用 📌，全站置顶视觉一致。
  return `<button class="ghost acct-pin" title="置顶（移到顺位 #1，最优先使用）" ${idx <= 1 ? 'disabled' : ''} ` +
    `onclick="acctMove('${pid}',${idx},${1 - idx},'${id}',true)">📌 置顶</button>`;
}

/** ✕ 删除按钮（要账号 id；快照没到（首屏）时先不渲染，等下轮回填）。 */
function acctDeleteButton(pid, acct, hint) {
  return acct
    ? `<button class="ghost danger" title="删除该账号（${esc(hint)}）" ` +
      `onclick="acctDelete('${pid}','${acct.id}')">✕</button>` : '';
}

/** 下线/恢复按钮（要账号 id）：禁用后该账号不参与转发选号，但保留凭据与顺位，
 *  可随时启用恢复。与「删除」不同——删除清凭据，禁用只是暂停使用。快照没到时不渲染。
 *
 *  带文字而不只是 ⏸/▶：2026-11-21 用户实报「界面上没有这个操作」。当时是
 *  opacity:.35 + 仅 hover 才亮 + 10px 纯图标，紧挨着「✕ 删除」，既看不见也
 *  分不清哪个是删除（误点代价是凭据被清）。文字 + 常驻 + 琥珀/绿配色解决可发现性。 */
function acctDisableButton(pid, acct) {
  if (!acct || !acct.id) return '';
  const key = `${pid}:${acct.id}`;
  const off = (DISABLED_ACCOUNTS || []).includes(key);
  return off
    ? `<button class="ghost acct-enable" title="该账号已临时下线，点击恢复使用" ` +
      `onclick="setAccountDisabled('${pid}','${acct.id}',false,this)">▶ 恢复</button>`
    : `<button class="ghost acct-disable" title="临时下线该账号（暂停参与转发，可随时恢复）" ` +
      `onclick="setAccountDisabled('${pid}','${acct.id}',true,this)">⏸ 下线</button>`;
}

/** 标题栏纯图标操作的 SVG 图形（与 #665 CodeBuddy 导入图标同规格：14×14 / stroke=2）。
 *  五类操作严格区分：刷新额度/状态（双弧箭头）、刷新积分（叠币）、刷新昵称（人像+笔）、
 *  导入（托盘向上箭头）、新增（人像+加号）。 */
const QUOTA_HEADER_ICON_SVGS = {
  import: '<path d="M12 15V3m-5 5 5-5 5 5M4 15v4a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-4"/>',
  add: '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M19 8v6m3-3h-6"/>',
  refresh: '<path d="M21 12a9 9 0 1 1-2.64-6.36L21 8"/><path d="M21 3v5h-5"/>',
  refreshCredits: '<circle cx="8.5" cy="9" r="5"/><path d="M17.8 10.6A5 5 0 1 1 10.6 17.8"/><path d="M8.5 6.8v4.4M6.9 8.2h3.2"/>',
  refreshNickname: '<circle cx="9" cy="7" r="4"/><path d="M2 21v-2a4 4 0 0 1 4-4h5"/><path d="M18.5 14.5a2 2 0 1 1 2.8 2.8L16 22l-3.5.7.7-3.5z"/>',
};

function quotaHeaderIconSvg(kind) {
  const body = QUOTA_HEADER_ICON_SVGS[kind] || '';
  return `<svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" ` +
    `stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${body}</svg>`;
}

/** 渠道标题栏统一纯图标按钮（#665 模式）：
 *  - aria-label 保留给读屏与触屏可访问名称；
 *  - title 在首次悬停/聚焦时由 app.js 迁为即时 Tooltip（无原生延迟与双弹窗）；
 *  - 默认开启 data-tip-wrap="1"，长说明在窄屏内换行不裁切。 */
function quotaHeaderIconButton(kind, opts = {}) {
  const label = opts.label || '';
  const tip = opts.tip || label;
  const cls = opts.cls ? ` ${esc(opts.cls)}` : '';
  const wrap = opts.wrap === false ? '' : ' data-tip-wrap="1"';
  const disabled = opts.disabled ? ' disabled' : '';
  const attrs = opts.attrs ? ` ${opts.attrs}` : '';
  const onclick = opts.onclick ? ` onclick="${opts.onclick}"` : '';
  return `<button type="button" class="ghost provider-quota-icon${cls}" ` +
    `aria-label="${esc(label)}" title="${esc(tip)}"${wrap}${disabled}${attrs}${onclick}>` +
    `${quotaHeaderIconSvg(kind)}</button>`;
}

/** 渠道标题统一使用的整体额度刷新按钮。 */
function providerRefreshButton(pid) {
  return quotaHeaderIconButton('refresh', {
    label: '刷新本通道全部账号额度',
    tip: '刷新本通道全部账号额度（绕过缓存重查）',
    onclick: `refreshProviderQuota('${pid}', this)`,
  });
}

/** 负载均衡开关（provider 维度，额度卡标题栏）。
 *
 * 打开后该通道的转发不再固定从顺位第一开始，而是在可用账号间按剩余积分加权
 * 随机排序——额度多的账号被选中更多次，几份额度一起按比例消耗。
 *
 * 状态来自 GET /ui/api/settings 的 ``load_balance`` 数组（运行态，即时生效）。
 * 多账号才显示：单账号开不开都一样，摆个按钮只会让人以为它有作用。
 * 账号数取本通道额度卡的分组数（与面板渲染同源），不从全局推断。 */
function providerLoadBalanceToggle(pid, multi, showLoadBalance = true) {
  if (!multi) return '';
  const lbOn = (LOAD_BALANCE_ON || []).includes(pid);
  const srOn = (SESSION_ROTATION_ON || []).includes(pid);
  // 被自动跳过的模型（缓存按账号隔离，轮转会白丢缓存）。只有开着「负载均衡」时
  // 才提示：会话轮转下同一会话不中途换号，缓存隔离模型也照常参与。
  const skipped = (LOAD_BALANCE_EXCLUDED || {})[pid] || [];
  const skippedNote = (lbOn && skipped.length)
    ? `<span class="lb-skip" onclick="showLoadBalanceSkipped('${pid}')" style="cursor:pointer" ` +
      `title="这些模型的缓存按账号隔离，换号会让本次前缀全部未命中，` +
      `所以即使开关打开也不参与轮转：\n${esc(skipped.join('、'))}">` +
      `已跳过 ${skipped.length} 个 ▾</span>`
    : '';
  const lbHint = lbOn
    ? '已开启：按剩余积分加权轮转（额度多的账号用得更多）'
      + (skipped.length ? `；${skipped.length} 个缓存按账号隔离的模型保持原顺位` : '')
    : '开启后按剩余积分加权轮转。缓存按账号隔离的模型会自动跳过，避免白丢缓存';
  const srHint = srOn
    ? '已开启：新会话按账号顺位轮转，同一会话粘在同一账号（含缓存隔离模型）；显式会话 ID 优先，未带时按客户端与首轮消息生成匿名指纹'
    : '开启后按会话轮转账号，同一会话固定走同一账号以保缓存；显式会话 ID 优先，Kimi Code / DSH 等未带 ID 的客户端会使用匿名会话指纹（与负载均衡互斥）';
  const toggle = (kind, checked, hint) => `<span class="lb-toggle" title="${esc(hint)}"` +
    ` data-lb-switch="${esc(pid)}" data-lb-kind="${kind}" data-lb-checked="${checked ? '1' : '0'}"></span>`;
  return (showLoadBalance ? toggle('balance', lbOn, lbHint) + skippedNote : '') +
    toggle('rotation', srOn, srHint);
}

/** 按根节点里的 `[data-lb-switch]` 空壳挂 Prism Switch。
 *
 *  每次额度面板重绘后调用；幂等（已挂过的 host 跳过）。node 桩测试没有
 *  document，调用直接返回。
 *
 *  Prism bridge 尚未就绪（window.prismUI.mountSwitch 还没挂出来）时**不能静默
 *  留空壳**：登记到 LB_PENDING，等 prismReady() resolve 或 DOM 加载完成后再补挂。
 *  所有 provider 面板（含独立 innerHTML 重绘的 codebuddy / dumate / traepat…）
 *  都靠 document 级 MutationObserver 自动挂载，不依赖调用方记得补调本函数。 */
const LB_PENDING = new Set();
let LB_RETRY_BOUND = false;
let LB_READY_AWAITED = false;
let LB_READY_PROMISE = null;
let LB_RETRY_TIMER = null;
let LB_RETRY_ATTEMPTS = 0;
// 有界补挂：Prism bridge（window.prismUI）还没挂出来时（脚本次序异常 / 模块加载慢），
// 最多再试 20 次（每次 250ms），绝不在空壳上留下永远不挂载的死循环定时器。
// 预算只在「Prism 就绪」时重置：面板 30s 重绘不会把预算一次次打满。
const LB_RETRY_MAX = 20;

function _lbRenderFn() {
  if (typeof window === 'undefined') return null;
  const fn = window.uiControls && window.uiControls.renderPrismSwitch;
  return typeof fn === 'function' ? fn : null;
}

function _lbResetRetryBudget() {
  LB_RETRY_ATTEMPTS = 0;
}

function _lbScheduleRetry() {
  if (LB_RETRY_TIMER !== null) return;
  if (LB_RETRY_ATTEMPTS >= LB_RETRY_MAX) return;
  const tick = () => {
    LB_RETRY_TIMER = null;
    LB_RETRY_ATTEMPTS += 1;
    if (typeof document === 'undefined' || !LB_PENDING.size) return;
    mountProviderToggles(document);
    if (LB_PENDING.size) _lbScheduleRetry();
  };
  const run = typeof setTimeout === 'function' ? setTimeout : null;
  if (!run) {
    // 没有定时器（极简测试桩）：退回一次性 load 回调。
    if (typeof window !== 'undefined' && typeof window.addEventListener === 'function' && !LB_RETRY_BOUND) {
      LB_RETRY_BOUND = true;
      window.addEventListener('load', () => mountProviderToggles(document), { once: true });
    }
    return;
  }
  LB_RETRY_TIMER = run(tick, 250);
}

function _lbWaitPrismReady() {
  if (typeof window === 'undefined') return;
  const p = window.prismUI;
  // 同一个 prismReady Promise 只缓存一份，不重复调（它每次返回的可能是新 Promise）。
  if (!LB_READY_PROMISE && p && typeof p.prismReady === 'function') {
    try {
      const r = p.prismReady();
      if (r && typeof r.then === 'function') LB_READY_PROMISE = r;
    } catch (e) { /* 保持 null，只走定时重试 */ }
  }
  const ready = LB_READY_PROMISE;
  if (ready && typeof ready.then === 'function') {
    // 只在「还没试过 prismReady」时挂一次回调：prismReady() 若已 resolve 而
    // uiControls 仍缺失（模块加载失败），回调里再调 mountProviderToggles 会
    // 回到本函数重新 await 同一个已 resolve 的 Promise → 无限微任务，把整个
    // 页面事件循环饿死。LB_READY_AWAITED 保证这扇门只开一次，后续靠有界
    // 定时重试（_lbScheduleRetry）兜底。
    if (!LB_READY_AWAITED) {
      LB_READY_AWAITED = true;
      ready.then(() => { _lbResetRetryBudget(); mountProviderToggles(document); }).catch(() => {});
    }
    _lbScheduleRetry();
    return;
  }
  if (typeof document !== 'undefined' && document.readyState === 'loading') {
    if (!LB_RETRY_BOUND) {
      LB_RETRY_BOUND = true;
      document.addEventListener('DOMContentLoaded', () => mountProviderToggles(document), { once: true });
      if (typeof window.addEventListener === 'function') {
        window.addEventListener('load', () => mountProviderToggles(document), { once: true });
      }
    }
  }
  _lbScheduleRetry();
}

function _mountOneProviderToggle(host) {
  if (!host || host._uiCtl) return null;
  const render = _lbRenderFn();
  if (typeof render !== 'function') {
    LB_PENDING.add(host);
    return null;
  }
  _lbResetRetryBudget();  // Prism 已就绪，重置补挂预算
  const pid = host.getAttribute('data-lb-switch');
  const kind = host.getAttribute('data-lb-kind');
  const on = host.getAttribute('data-lb-checked') === '1';
  // 让 Prism 和原生 fallback 都用自己的 label，不用手动转发点击，也不会误折叠标题行。
  const label = kind === 'balance' ? '负载均衡' : '会话轮转';
  const ctl = render(host, {
    checked: on,
    label,
    ariaLabel: label,
    onChange: (next) => {
      if (kind === 'balance') setProviderLoadBalance(pid, next, host._uiCtl);
      else setProviderSessionRotation(pid, next, host._uiCtl);
    },
  });
  // renderPrismSwitch 自己会写 host._uiCtl；这里显式再写一次，兼容测试替身。
  if (ctl) host._uiCtl = ctl;
  LB_PENDING.delete(host);
  return ctl;
}

function mountProviderToggles(root) {
  if (typeof document === 'undefined') return [];
  const scope = root || document;
  if (!scope || typeof scope.querySelectorAll !== 'function') return [];
  // 每次重新计算，防上一轮遗留的已断开节点把补挂重试拖满。
  LB_PENDING.forEach((h) => { if (h && h.isConnected === false) LB_PENDING.delete(h); });
  const hosts = [...scope.querySelectorAll('[data-lb-switch]')];
  if (scope.matches && scope.matches('[data-lb-switch]')) hosts.push(scope);
  // 只保留仍挂在文档里、尚未挂载的空壳；被面板重绘换掉的旧 host 直接从待挂表清掉。
  LB_PENDING.forEach((h) => { if (h.isConnected !== true) LB_PENDING.delete(h); });
  const out = [];
  for (const host of hosts) {
    const ctl = _mountOneProviderToggle(host);
    if (ctl) out.push(ctl);
  }
  // 还有空壳没挂上（ui_controls 还没就绪）→ 有界重试，别留裸空壳。
  if (LB_PENDING.size) _lbWaitPrismReady();
  return out;
}

/** 额度页任何面板（含独立重绘的 codebuddy / dumate / traepat）插入新的开关空壳时
 *  自动挂载；不用各 provider 面板记得自己补调 mountProviderToggles。
 *
 *  观察 document.body 的 childList/subtree（30s 轮询重建面板也走这条路），只在
 *  新增节点里查 `[data-lb-switch]` 空壳，已挂过（host._uiCtl）跳过；非空壳的
 *  普通 DOM 插入不做任何查询。 */
function initProviderToggleAutoMount() {
  if (typeof document === 'undefined' || typeof MutationObserver === 'undefined') return;
  if (document._lbAutoMountBound) return;
  if (!document.body && !document.documentElement) return;
  document._lbAutoMountBound = true;
  mountProviderToggles(document);
  const observer = new MutationObserver(records => {
    for (const record of records) {
      for (const node of record.addedNodes) {
        if (node.nodeType !== 1) continue;
        if (node.matches && node.matches('[data-lb-switch]')) _mountOneProviderToggle(node);
        else if (node.querySelector && node.querySelector('[data-lb-switch]')) mountProviderToggles(node);
      }
    }
    if (LB_PENDING.size) _lbWaitPrismReady();
  });
  observer.observe(document.body || document.documentElement, { childList: true, subtree: true });
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => mountProviderToggles(document), { once: true });
  }
}

if (typeof document !== 'undefined' && document.body) initProviderToggleAutoMount();
else if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
  document.addEventListener('DOMContentLoaded', initProviderToggleAutoMount, { once: true });
}

/** 没有额度权重读数的通道仅提供会话选号，不展示无效的负载均衡承诺。 */
function providerSessionRotationToggle(pid, multi) {
  return providerLoadBalanceToggle(pid, multi, false);
}

/** 展开「已跳过 N 个」的模型清单（点一下弹 toast，不占版面）。 */
function showLoadBalanceSkipped(pid) {
  const models = (LOAD_BALANCE_EXCLUDED || {})[pid] || [];
  if (!models.length) { toast('没有需要跳过的模型'); return; }
  toast(`${pid} 跳过 ${models.length} 个缓存按账号隔离的模型：${models.join('、')}`
    + '（换号会让前缀全部未命中，所以保持原顺位）');
}

/** 切换某通道的负载均衡开关。后端是**增量**写入，只动这一个通道。
 *  `ctl` 可以是 ui_controls 的控件（有 setChecked/setDisabled），也可以是老调用
 *  方传入的原生 input（有 checked/disabled）。 */
async function setProviderLoadBalance(pid, on, ctl) {
  setCtlDisabled(ctl, true);
  try {
    const r = await api('/ui/api/settings', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({load_balance: {[pid]: !!on}})});
    LOAD_BALANCE_ON = (r.settings && r.settings.load_balance) || [];
    if (r.settings && Array.isArray(r.settings.session_rotation)) {
      SESSION_ROTATION_ON = r.settings.session_rotation;
    }
    // 排除表也跟着变（开关一开，该通道的隔离模型清单才有意义）
    LOAD_BALANCE_EXCLUDED = r.load_balance_excluded || LOAD_BALANCE_EXCLUDED;
    toast(on
      ? `${pid} 已开启负载均衡：按剩余积分在账号间加权轮转`
      : `${pid} 已关闭负载均衡：恢复按顺位固定主备`);
    // 标题行提示文案随状态变，重绘一次让用户看到差别
    if (typeof refreshAll === 'function') refreshAll();
  } catch (e) {
    setCtlChecked(ctl, !on);  // 失败回滚勾选，别让 UI 撒谎
    toast('切换失败: ' + e.message, true);
  } finally {
    setCtlDisabled(ctl, false);
  }
}

/** 控件兼容壳：ui_controls 的 ctl（setChecked/setDisabled）或原生 input 都能用。 */
function setCtlDisabled(ctl, v) {
  if (!ctl) return;
  if (typeof ctl.setDisabled === 'function') ctl.setDisabled(!!v);
  else ctl.disabled = !!v;
}
function setCtlChecked(ctl, v) {
  if (!ctl) return;
  if (typeof ctl.setChecked === 'function') ctl.setChecked(!!v);
  else ctl.checked = !!v;
}

/** 切换某通道的会话轮转开关（增量写入；开启时后端自动关闭同通道的负载均衡）。 */
async function setProviderSessionRotation(pid, on, ctl) {
  setCtlDisabled(ctl, true);
  try {
    const r = await api('/ui/api/settings', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({session_rotation: {[pid]: !!on}})});
    SESSION_ROTATION_ON = (r.settings && r.settings.session_rotation) || [];
    if (r.settings && Array.isArray(r.settings.load_balance)) {
      LOAD_BALANCE_ON = r.settings.load_balance;
    }
    LOAD_BALANCE_EXCLUDED = r.load_balance_excluded || {};
    toast(on
      ? `${pid} 已开启会话轮转：不同会话在账号间轮转，同会话固定同一账号`
      : `${pid} 已关闭会话轮转：恢复按顺位固定主备`);
    if (typeof refreshAll === 'function') refreshAll();
  } catch (e) {
    setCtlChecked(ctl, !on);
    toast('切换失败: ' + e.message, true);
  } finally {
    setCtlDisabled(ctl, false);
  }
}

/** 拉取负载均衡与会话轮转开关状态（一次，页面装载时调用；失败保持空表 = 全关）。 */
async function loadLoadBalanceState() {
  try {
    const r = await api('/ui/api/settings');
    LOAD_BALANCE_ON = r.load_balance || [];
    SESSION_ROTATION_ON = r.session_rotation || [];
    DISABLED_ACCOUNTS = r.disabled_accounts || [];
    LOAD_BALANCE_EXCLUDED = r.load_balance_excluded || {};
    // Trae Max 模式开关值（缺省 true）；显示与否由模型页渲染按通道决定。
    window.TRAE_MAX_MODE = r.trae_max_mode !== false;
    syncTraeMaxModeControl(window.TRAE_MAX_MODE);
  } catch (e) {
    LOAD_BALANCE_ON = [];
    SESSION_ROTATION_ON = [];
    DISABLED_ACCOUNTS = [];
    LOAD_BALANCE_EXCLUDED = {};
  }
}

/** 模型页的 Trae Max 模式是 Prism Checkbox（`#trae-max-mode-host` 里挂载）。
 *  首次调用时挂载，之后只更新 checked/disabled；bridge 未就绪时退回原生外壳。 */
let TRAE_MAX_MODE_CTL = null;
function syncTraeMaxModeControl(checked, disabled) {
  const host = document.getElementById('trae-max-mode-host');
  if (!host) return;
  if (!TRAE_MAX_MODE_CTL || host._uiCtl !== TRAE_MAX_MODE_CTL) {
    if (typeof renderPrismCheckbox !== 'function') return;
    const ctl = window.renderPrismCheckbox(host, {
      checked: !!checked,
      disabled: !!disabled,
      ariaLabel: 'Trae Max 模式',
      onChange: (on) => toggleTraeMaxMode(on),
    });
    TRAE_MAX_MODE_CTL = ctl;
    return;
  }
  TRAE_MAX_MODE_CTL.setDisabled(!!disabled);
  if (TRAE_MAX_MODE_CTL.checked !== !!checked) TRAE_MAX_MODE_CTL.setChecked(!!checked);
}

/** 切换 Trae Max 模式全局开关（写 settings.json，热生效）。 */
async function toggleTraeMaxMode(on) {
  const host = document.getElementById('trae-max-mode-host');
  const ctl = host && host._uiCtl;
  if (ctl) ctl.setDisabled(true);
  try {
    await api('/ui/api/settings', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({trae_max_mode: !!on})});
    toast(on ? '已开启 Trae Max 模式（支持的模型走大窗口并注入 is_max_mode）'
             : '已关闭 Trae Max 模式（回退默认窗口，不注入 is_max_mode）');
  } catch (e) {
    toast('保存失败: ' + e.message, true);
    if (ctl) ctl.setChecked(!on);  // 回滚
  } finally {
    if (ctl) ctl.setDisabled(false);
  }
}

/** 切换某账号的「临时下线」状态（增量写入，只动这一个账号键）。 */
async function setAccountDisabled(pid, id, on, el) {
  if (el) el.disabled = true;
  const key = `${pid}:${id}`;
  try {
    const r = await api('/ui/api/settings', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({disabled_accounts: {[key]: !!on}})});
    DISABLED_ACCOUNTS = (r.settings && r.settings.disabled_accounts) || [];
    toast(on ? `已临时下线 ${id}（不再参与转发，可随时恢复）` : `已恢复使用 ${id}`);
    if (typeof refreshAll === 'function') refreshAll();
  } catch (e) {
    toast('切换失败: ' + (e && e.message ? e.message : e), true);
  } finally {
    if (el) el.disabled = false;
  }
}

/** ▲▼ + ⏸ + ✕ 合成右上角账号按钮组。渠道级 ↻ 统一放面板标题；这里仍放块尾、
 *  绝对定位——load 的就地回填靠「名字元素的下一个兄弟是副标题」定位，
 *  中间插任何元素会乱。acct 给定时附带「临时下线」按钮（禁用/启用）。 */
function acctRowButtons(pid, moveBtns, delBtn, acct) {
  return acctToolbar(pid, {acct, buttons: moveBtns + (pid === 'dumate' ? '' : acctDisableButton(pid, acct)) + delBtn});
}

// Account actions keep their original handlers: moving a control into the menu must
// not lose provider-specific listeners, region parameters or confirmation dialogs.
const ACCT_TOOLBAR_STATE = new WeakMap();
let ACCT_MENU = null;

function acctToolbar(pid, opts) {
  const o = opts || {};
  const ready = !!(o.acct && o.acct.id);
  return `<span class="ag-move acct-toolbar" data-acct-provider="${esc(pid)}" data-acct-ready="${ready}">` +
    `<span class="acct-action-source" hidden>${o.buttons || ''}</span></span>`;
}

function acctMenuClose(restoreFocus = false) {
  if (!ACCT_MENU) return;
  const {el, anchor} = ACCT_MENU;
  ACCT_MENU = null;
  el.remove();
  anchor.setAttribute('aria-expanded', 'false');
  document.removeEventListener('pointerdown', acctMenuOutside, true);
  document.removeEventListener('keydown', acctMenuKey, true);
  document.removeEventListener('scroll', acctMenuScroll, true);
  window.removeEventListener('resize', acctMenuScroll);
  if (restoreFocus && anchor.isConnected) anchor.focus();
}
function acctMenuOutside(ev) {
  if (ACCT_MENU && !ACCT_MENU.el.contains(ev.target) && !ACCT_MENU.anchor.contains(ev.target)) acctMenuClose();
}
function acctMenuScroll(ev) {
  if (!ACCT_MENU || (ev && ev.type === 'scroll' && ACCT_MENU.el.contains(ev.target))) return;
  acctMenuClose();
}
function acctMenuKey(ev) {
  if (!ACCT_MENU) return;
  if (ev.key === 'Escape') { ev.preventDefault(); acctMenuClose(true); return; }
  if (ev.key === 'Tab') { acctMenuClose(true); return; }
  const rows = [...ACCT_MENU.el.querySelectorAll('[role="menuitem"]')].filter(e => e.getAttribute('aria-disabled') !== 'true');
  if (!rows.length) return;
  const at = rows.indexOf(document.activeElement);
  let to;
  if (ev.key === 'ArrowDown') to = (at + 1) % rows.length;
  if (ev.key === 'ArrowUp') to = (at - 1 + rows.length) % rows.length;
  if (ev.key === 'Home') to = 0;
  if (ev.key === 'End') to = rows.length - 1;
  if (to != null) { ev.preventDefault(); rows[to].focus(); }
}
function acctMenuOpen(anchor, items) {
  acctMenuClose();
  if (!anchor.isConnected || !items.length) return;
  const el = document.createElement('div');
  el.className = 'opick acct-menu';
  el.setAttribute('role', 'menu');
  for (const item of items) {
    const row = document.createElement('div');
    row.className = 'opick-item' + (item.danger ? ' danger' : '');
    row.setAttribute('role', 'menuitem');
    row.tabIndex = -1;
    row.textContent = item.label;
    if (item.title) row.title = item.title;
    row.setAttribute('aria-disabled', String(!!item.disabled));
    const invoke = () => {
      if (item.disabled || !anchor.isConnected) return;
      acctMenuClose(true);
      item.onclick();
    };
    row.addEventListener('click', invoke);
    row.addEventListener('keydown', ev => {
      if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); invoke(); }
    });
    el.appendChild(row);
  }
  document.body.appendChild(el);
  const b = anchor.getBoundingClientRect();
  const width = el.offsetWidth, height = el.offsetHeight;
  el.style.left = `${Math.max(8, Math.min(b.right - width, window.innerWidth - width - 8))}px`;
  const top = b.bottom + height + 4 <= window.innerHeight - 8 ? b.bottom + 4 : b.top - height - 4;
  el.style.top = `${Math.max(8, top)}px`;
  anchor.setAttribute('aria-expanded', 'true');
  ACCT_MENU = {el, anchor};
  document.addEventListener('pointerdown', acctMenuOutside, true);
  document.addEventListener('keydown', acctMenuKey, true);
  document.addEventListener('scroll', acctMenuScroll, true);
  window.addEventListener('resize', acctMenuScroll);
  el.querySelector('[role="menuitem"][aria-disabled="false"]')?.focus();
}

function acctEnhanceToolbar(toolbar) {
  if (ACCT_TOOLBAR_STATE.has(toolbar)) return;
  const source = toolbar.querySelector('.acct-action-source');
  if (!source) return;
  const ready = toolbar.dataset.acctReady === 'true';
  const buttons = [...source.querySelectorAll('button')];
  const moves = buttons.filter(b => ['▲', '▼', '↑', '↓'].includes(b.textContent.trim()));
  const single = moves.length === 2 && moves.every(b => b.disabled);
  const menuButtons = [];
  const visible = document.createElement('span');
  visible.className = 'acct-toolbar-visible';
  for (const original of buttons) {
    const text = original.textContent.trim();
    const up = text === '▲' || text === '↑';
    const down = text === '▼' || text === '↓';
    if (up || down) {
      if (single) continue;
      const btn = document.createElement('button');
      btn.type = 'button'; btn.className = 'ghost acct-tool';
      btn.textContent = up ? '▲' : '▼';
      btn.title = up ? '上移（更优先使用）' : '下移';
      btn.disabled = original.disabled || !ready;
      btn.addEventListener('click', () => { if (original.isConnected && !original.disabled) original.click(); });
      visible.appendChild(btn);
    } else if (original.classList.contains('acct-pin') && single) {
      continue;
    } else if (text === '…') {
      // PAT's existing menu is now the shared menu too; keep its current-state factory.
      menuButtons.push({source: original, more: true});
    } else {
      let label = text.replace(/^[✎✕↻📜⏸▶🔑📌]+\s*/u, '').trim();
      if (!label) label = text === '✎' ? '改名' : text === '✕' ? '删除账号' : text === '🔑' ? '重新登录' : '刷新额度';
      if (label === '别名') label = '改名';
      if (label === '删除') label = '删除账号';
      if (label === '明细') label = '官方明细';
      if (toolbar.dataset.acctProvider === 'dumate' && text === '✕') label = '清除本地缓存';
      if (text === '↻登录') label = '重新登录';
      if (original.classList.contains('acct-pin')) label = '置顶';
      if (label === '下线') label = '临时下线';
      menuButtons.push({source: original, label, title: original.title || original.dataset.tip,
        danger: original.classList.contains('danger') || label.includes('删除')});
    }
  }
  if (menuButtons.length && ready) {
    const more = document.createElement('button');
    more.type = 'button'; more.className = 'ghost acct-tool acct-more'; more.textContent = '…';
    // 用 aria-label 而不是 title：title 是浏览器原生悬停提示，点开菜单后鼠标还停在
    // 这个按钮上，提示会悬在菜单上方挡住第一两项，几十秒才消失。aria-label 对读屏
    // 一样有名字，但不会画出这块黑条。
    more.setAttribute('aria-label', '更多账号操作'); more.setAttribute('aria-haspopup', 'menu'); more.setAttribute('aria-expanded', 'false');
    const open = () => {
      if (ACCT_MENU && ACCT_MENU.anchor === more) { acctMenuClose(true); return; }
      const items = [];
      const ranked = menuButtons.slice().sort((a, b) => {
        const rank = it => it.more ? 2 : it.label === '置顶' ? 0 : it.label === '改名' ? 1 : it.danger ? 4 : it.label === '临时下线' || it.label === '恢复' ? 3 : 2;
        return rank(a) - rank(b);
      });
      for (const item of ranked) {
        if (item.more) {
          const factory = toolbar._acctMenuItems;
          if (factory) items.push(...factory());
        } else items.push({...item, disabled: item.source.disabled,
          onclick: () => { if (item.source.isConnected && !item.source.disabled) item.source.click(); }});
      }
      acctMenuOpen(more, items);
    };
    more.addEventListener('click', open);
    more.addEventListener('keydown', ev => { if (ev.key === 'ArrowDown') { ev.preventDefault(); open(); } });
    visible.appendChild(more);
  }
  source.hidden = true;
  toolbar.appendChild(visible);
  const card = toolbar.closest('.pat-pkg');
  if (card) {
    card.classList.add('acct-managed-card');
    const heading = card.firstElementChild;
    if (heading && heading !== toolbar) heading.classList.add('acct-card-heading');
    // Toolbars previously lived inside titles, inline headers or at the card tail.
    // Put only the toolbar in the grid's right column; leave subtitle anchors untouched.
    if (toolbar.parentElement !== card) {
      const parent = toolbar.parentElement;
      card.appendChild(toolbar);
      if (parent.classList.contains('pat-ops') && !parent.children.length) parent.remove();
    }
  }
  ACCT_TOOLBAR_STATE.set(toolbar, true);
}
function acctEnhanceToolbars(root = document) {
  if (ACCT_MENU && !ACCT_MENU.anchor.isConnected) acctMenuClose();
  root.querySelectorAll('.acct-toolbar').forEach(acctEnhanceToolbar);
}
// Async loaders replace cards independently of the main render. Observe insertions
// rather than keeping function closures in a global map across endless 30s redraws.
if (typeof MutationObserver !== 'undefined' && document.body) {
  new MutationObserver(records => {
    if (ACCT_MENU && !ACCT_MENU.anchor.isConnected) acctMenuClose();
    for (const record of records) for (const node of record.addedNodes) {
      if (node.nodeType !== 1) continue;
      if (node.matches('.acct-toolbar')) acctEnhanceToolbar(node);
      node.querySelectorAll('.acct-toolbar').forEach(acctEnhanceToolbar);
    }
  }).observe(document.body, {childList: true, subtree: true});
}

/** 按「<Prefix> #N」切分组。额度 label 形如「<Prefix> #N · <条目>」，单账号无前缀。
 *  query_failed 说明条 / 无进度条语义的静态条（percent==null && used==null）不进分组，
 *  横贯全宽展示。返回 {groups, notices}。 */
function groupAccountsByPrefix(items, prefix, defaultName) {
  const groups = new Map();
  const notices = [];
  for (const it of items) {
    if (it.query_failed || (it.percent == null && it.used == null)) { notices.push(it); continue; }
    const idx = it.label.indexOf(' · ');
    const grp = idx >= 0 ? it.label.slice(0, idx) : defaultName;
    const sub = idx >= 0 ? it.label.slice(idx + 3) : it.label;
    if (!groups.has(grp)) groups.set(grp, []);
    groups.get(grp).push(Object.assign({}, it, {label: sub}));
  }
  return { groups, notices };
}

/** 界标 n = 全部「<Prefix> #N」序号最大值（自包含，不依赖快照到达时序，首屏首渲就有按钮）。 */
function accountGroupBound(groups, prefix) {
  const re = new RegExp('^' + prefix + ' #(\\d+)$');
  return Math.max(...[...groups.keys()]
    .map(g => g.match(re)).filter(Boolean).map(mm => Number(mm[1])), 1);
}

function resetAcctShortCache(pid) {
  if (typeof ACCT_LAST_LOAD !== 'undefined') ACCT_LAST_LOAD.delete(pid);
}

// ---- 账号加载去重 + 静默开关（强刷签到只该刷签到，别刮一串 accounts）----
// 同一通道的账号加载在飞时复用同一发请求：30s 轮询 + 整页重绘叠加，原来每个通道
// 会并排发好几发一模一样的 GET。键是通道 pid，单位是「整条加载器」（不只 GET），
// 这样借到的 promise 落定时快照数组、面板回填也都已经做完。
const ACCT_INFLIGHT = new Map();  // pid -> Promise（整条加载器）
// 静默重绘期间为 true（强刷签到用快照重绘）：各加载器不许整卡重渲，只就地回填，
// 否则会把刚画好的签到区/别处 DOM 冲掉。
let ACCT_NO_RERENDER = false;
function acctNoRerender(pid) { return ACCT_NO_RERENDER; }

function acctFetch(pid, fn) {
  const inflight = ACCT_INFLIGHT.get(pid);
  if (inflight) return inflight;
  const p = Promise.resolve().then(fn)
    .finally(() => { if (ACCT_INFLIGHT.get(pid) === p) ACCT_INFLIGHT.delete(pid); });
  ACCT_INFLIGHT.set(pid, p);
  return p;
}

/** 账号快照回填（通用 load）。行为：enabled=false 清快照；数据没变不动 DOM（避免 30s
 *  轮询闪回内部代号）；首份快照整卡重渲（直出账号名 + 带 id 按钮）并 syncQuotaFold；
 *  之后就地回填（换组名 + 重写副标题）并 syncQuotaFold。acctFor(idx) 按快照取账号。
 *  走 acctFetch 去重；返回的 promise 在本拍加载**开始**时就拿到（数据已同步的通道
 *  会早早落定，接着调用的加载器这时自己再发起）——别把 acctFetch 包在 async
 *  里再 await，那样返回的 promise 要等下一个微任务才存在，复用不了。
 *  静默重绘期间首份快照也只就地回填。 */
const ACCT_LAST_LOAD = new Map();  // pid -> ts（3 秒内重复触发直接复用上次结果）
function acctLoad(cfg, state, force) {
  if (!force && state.accts && ACCT_LAST_LOAD.has(cfg.pid)
      && Date.now() - ACCT_LAST_LOAD.get(cfg.pid) < 3000) return Promise.resolve();
  return acctFetch(cfg.pid, () => (async function() {
    try {
      ACCT_LAST_LOAD.set(cfg.pid, Date.now());
      const r = await api(`/ui/api/${cfg.pid}/accounts`);
      if (!r.enabled) { state.accts = []; return; }
      const list = r.accounts || [];
      if (JSON.stringify(list) === JSON.stringify(state.accts)) return;  // 没变不动 DOM
      const snapshotMissing = !state.accts || !state.accts.length;
      state.accts = list;
      if (!list.length) return;
      if (snapshotMissing) {
        // 静默重绘期间（强刷签到只换签到区）别整卡重渲——会冲掉别处 DOM，
        // 改就地回填
        if (acctNoRerender(cfg.pid)) cfg.fill();
        else cfg.render();
        syncQuotaFold();
        return;
      }
      cfg.fill();
      syncQuotaFold();
    } catch (e) {
      // 静默：账号接口抖动不清面板（额度还在），下轮 30s 自动重试
    }
  })());
}

function acctFor(state, idx) {
  const accts = state.accts;
  if (!accts) return null;
  if (idx == null) return accts.length === 1 ? accts[0] : null;
  return accts.find(a => a.index === idx) || null;
}

// ---- 全局分发：acctMove / acctDelete ----
// 模板里统一写 acctMove/acctDelete（不同通道同一入口），这里按 pid 路由到对应
// 通道的处理。ag/kimi/qoder 用各自的 agMoveAccount/agDeleteAccount 等（不动它们）；
// trae 用 traeMoveAccount/traeDeleteAccount；dumate 用下面的 dumateMove/dumateDelete。
// 新增多账号通道时在这里登记即可。
//: pid → 处理函数前缀。**新增多账号通道必须在这里登记**，否则 acctMove
//: 算出的函数名是 `undefinedMoveAccount`，取到 undefined 后静默返回——按钮
//: 点下去毫无反应，连报错都没有（raccoon 就这么漏了：它的删除按钮是直接
//: 绑 ``raccoonDeleteAccount`` 的，所以只有 ▲▼ 失效，更难联想到分发）。
const ACCT_MOVE_PREFIX = {
  antigravity: 'ag', kimi: 'kimi', codex: 'codex', copilot: 'copilot',
  qoder: 'qoder', trae: 'trae', codebuddy: 'codebuddy', kiro: 'kiro',
  raccoon: 'raccoon', codearts: 'codearts', inkstone: 'inkstone',
  traepat: 'traepat', comate: 'comate', doubaowork: 'doubaowork', 'agy-safe': 'agySafe',
};

function acctMove(pid, idx, delta, id, pin) {
  if (pid === 'dumate') return dumateMove(idx, delta, id);
  const fn = globalThis[ACCT_MOVE_PREFIX[pid] + 'MoveAccount'];
  // 普通 ▲▼ 保持原调用形状；置顶才多传 pin，避免把 undefined 参数透给旧处理器。
  if (fn) return pin ? fn(idx, delta, id, true) : fn(idx, delta, id);
}
function acctDelete(pid, id) {
  if (pid === 'dumate') return dumateDelete(id);
  const fn = globalThis[ACCT_MOVE_PREFIX[pid] + 'DeleteAccount'];
  if (fn) fn(id);
}

/** 把某一通道的最新快照（写接口顺带返回的 ``quota``）并回全局 ``BENEFITS``。
 *
 *  只替换这一个通道，别的通道保持原样：慢返回的写响应不应把别处的新数据盖掉。
 *  面板渲染读的就是 BENEFITS，重绘前先并进来，画出的才是新数据。 */
function acctMergeProviderSnapshot(providerEntry) {
  if (!providerEntry || !BENEFITS) return;  // 首屏还没拉到：交给后续轮询
  const list = Array.isArray(BENEFITS.providers) ? BENEFITS.providers : [];
  const i = list.findIndex(p => p && p.id === providerEntry.id);
  if (i >= 0) BENEFITS.providers[i] = providerEntry;
  else BENEFITS.providers = list.concat([providerEntry]);
}

/** 从账号快照算出「把 id 挪 delta 位（或置顶）后的完整 id 顺序」，算不出就 null。
 *
 *  两个点必须按 id 校正、不能按按钮上的 idx：
 *  1. **位次**取快照里的真实位次（面板重绘滞后于快照时 idx 会过期，挪错人）；
 *  2. **在飞**时直接返回 null。``moving`` 可以是布尔，也可以是 getter——
 *     antigravity 补账号快照那段 await 发生在置锁之前，得等它返回时再查，
 *     否则两次连点会拿同一份旧顺序提交。
 *
 *  抽出来是因为 raccoon 自己写的那份只用 ``indexOf(id)``：算不出就直接静默
 *  no-op，而且改完只 toast 不重绘（卡片顺序来自带 ``#N`` 的额度快照），用户
 *  看到的是「提示成功了但位置没动」。 */
function acctMovePlan(accts, idx, delta, id, pin, moving) {
  const busy = typeof moving === 'function' ? moving() : moving;
  if (busy) return null;
  let list = (accts || []).map(a => a.id);
  if (id) {
    const at = list.indexOf(id);
    if (at < 0) return null;  // 刚被删/快照换了一版：别拿过期位次挪错人
    idx = at + 1;
  }
  const to = pin ? 1 : idx + delta;
  if (to < 1 || to > list.length) return null;
  const ids = list.slice();
  const [moved] = ids.splice(idx - 1, 1);
  ids.splice(to - 1, 0, moved);
  return { ids, moved, to };
}

/** 重排成功后，用写接口顺带返回的 ``r.quota`` 重绘该通道面板。
 *
 *  写接口（ORDER）已改为「作废额度缓存 + 重查」，把新快照放在 ``quota`` 里
 *  带回。``renderFn`` **必须由调用方显式传**：面板重绘函数名跟 pid 拼不出
 *  可靠对应（``codebuddy`` 拼出来是 ``Codebuddy``，实际叫
 *  ``renderCodebuddyPanel``；海外版还带 intl 后缀）。不传就只合并快照，交给
 *  下一轮轮询重绘——别退回按名字 ``globalThis[...]`` 瞎猜。
 *  返回 false 表示响应没带 quota（旧服务 / 查询失败），调用方自己决定刷新。
 *  重绘后**不再**跟 ``refreshAll()``：额度快照已合并、该通道面板已就地重绘，
 *  再整页重取会把别的通道卡片全重新 loading/重绘一遍（用户要的就是不整块闪）。
 *  需要补刷别的数据由各调用方自己决定。 */
function acctApplySnapshotAndRender(quotaEntry, renderFn) {
  if (!quotaEntry) return false;
  acctMergeProviderSnapshot(quotaEntry);
  if (typeof renderFn === 'function') {
    renderFn();
    if (typeof syncQuotaFold === 'function') syncQuotaFold();
  }
  return true;
}

// dumate 单账号：重排无意义（no-op）。
async function dumateMove() {}

// dumate 单账号：删除即「清除本地累计签到缓存」——确认后调后端 no-op 接口刷新
// 卡片（账号本身是 App 登录态，不能也不该真删，所以后端 /accounts/delete 是 no-op）。
let DUMATE_DEL_MOVING = false;
async function dumateDelete(id) {
  if (DUMATE_DEL_MOVING) return;
  const a = acctFor(DUMATE_STATE, 1);
  const name = a ? (a.displayName || a.id) : id;
  if (!(await confirmAccountDelete({
      title: '清除 DuMate 本地缓存',
      name,
      extra: 'DuMate 复用本机 App 登录态、无多账号 failover，删除仅清除本地累计签到缓存的展示，不影响登录态与转发。',
      yes: '清除缓存'}))) return;
  DUMATE_DEL_MOVING = true;
  try {
    const r = await api('/ui/api/dumate/accounts/delete', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({id})});
    DUMATE_STATE.accts = r.accounts || [];
    toast('已清除 DuMate 本地缓存');
    refreshAll();
  } catch (e) { toast('清除失败: ' + e.message, true); }
  finally {
    DUMATE_DEL_MOVING = false;
    ACCT_CONFIRM_OPEN = false;  // 确认时从 confirmAccountDelete 接手的锁，到这里才放
  }
}
