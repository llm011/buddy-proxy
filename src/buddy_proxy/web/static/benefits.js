// ---- 打卡「下次时间」----
// 后端给 next_ts（epoch 秒）+ next_ts_source（upstream=上游时间窗 /
// inferred=上游没给、按实测零点轮换推断）。推断的要标出来：那是我们从打卡
// 记录反推的，不是上游契约，说成准点会误导。
function fmtNextClock(ts) {
  const d = new Date(ts * 1000), now = new Date();
  const hhmm = `${String(d.getHours()).padStart(2,'0')}:${String(d.getMinutes()).padStart(2,'0')}`;
  const sameDay = d.toDateString() === now.toDateString();
  if (sameDay) return `今天 ${hhmm}`;
  const tmr = new Date(now); tmr.setDate(now.getDate() + 1);
  if (d.toDateString() === tmr.toDateString()) return `明天 ${hhmm}`;
  return `${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')} ${hhmm}`;
}
function nextTimeHtml(c) {
  if (!c || c.next_ts == null) return '';
  const inferred = c.next_ts_source === 'inferred';
  // 未签到时 next_ts 是本轮**截止**（qoder 的窗口此刻过期即失效），措辞要区分：
  // 「可打卡中，X 后截止」比「下次 X」更贴合用户当下该做的事。
  const verb = (c.claimable && !c.done_today) ? '截止' : '下次';
  const tip = inferred
    ? '上游未提供每日轮换时刻，按打卡记录推断为本地零点'
    : '时刻来自上游返回的时间窗';
  // 推断值用虚线框 + 斜体表示「不确定」，替掉原先贴在「分后」后面的「≈」：
  // 那个位置读着像错字，而且它只区分了来源，没说清「哪里不确定」。
  // 倒计时尾巴（「21 小时 33 分后」）按用户反馈撤了——第一行太挤，绝对时刻
  // 已够用；连带的 fmtCountdown / .cd 样式 / cd 更新分支一并清掉。
  return `<span class="br-next${inferred ? ' inferred' : ''}" title="${esc(tip)}" data-next-ts="${c.next_ts}">` +
    `<span class="lbl">${verb}</span>` +
    `<b class="at" data-next-clock>${esc(fmtNextClock(c.next_ts))}</b></span>`;
}
// 时钟每秒对一次表（纯本地计算，不打上游）；只在签到页可见且真有元素时跑。
let NEXT_TIME_TIMER = null;
function nextTimeWanted() {
  // 签到已独立成页（2026-11-07）：判 page-checkin，不是 page-benefits。
  // 判错页的后果是「进了签到页倒计时不刷新、停在页面加载那一刻」。
  const page = document.getElementById('page-checkin');
  return !!page && page.classList.contains('active')
    && document.visibilityState === 'visible'
    && !!document.querySelector('[data-next-ts]');
}
function renderNextTimes() {
  document.querySelectorAll('[data-next-ts]').forEach(el => {
    const clock = el.querySelector('[data-next-clock]');
    // 过点后本地时钟文案也要跟上（数据要等下一轮刷新才换）
    if (clock) clock.textContent = fmtNextClock(Number(el.dataset.nextTs));
  });
}
function syncNextTimeAuto() {
  if (nextTimeWanted()) {
    renderNextTimes();                       // 立刻算一次，别等第一秒
    if (!NEXT_TIME_TIMER) NEXT_TIME_TIMER = setInterval(renderNextTimes, 1000);
  } else if (NEXT_TIME_TIMER) {
    clearInterval(NEXT_TIME_TIMER);
    NEXT_TIME_TIMER = null;
  }
}
document.addEventListener('visibilitychange', syncNextTimeAuto);

// ---- 权益到期告警横幅 ----
// 后端算好 expiring（谁快到期、还剩几天）与 low_quota（哪个通道快烧干），
// 这里只渲染不判规则——阈值与「积分类才做量过滤」的逻辑都在 benefits
// 一处，免得两边各写一份慢慢走偏。
//
// 形态是**两级列表**（用户 2026-11-04 要求）：
//   第 1 级 = 通道。每个通道一行，summary 里一眼看到「哪个通道、余额告急
//            多少、几项临期、最近哪天」；默认收起，点开才看明细。
//   第 2 级 = 该通道的明细行。多账号通道按「账号 #N」逐行铺开，每行是
//            「账号 / 资源包名 / 到期日 / 剩余天数」，4 天内到期的打
//            「N 天内」标签。
// 这样同一个通道无论有 1 个还是 30 个资源包，外层都只占一行（用户
// 2026-11-03 的旧版聚合会直接合并成一条、丢掉账号归属；现在改成折叠，
// 信息还在，但默认不刷屏）。
//
// 余额告急与到期**不再互相顶掉**：同一通道两边都命中时，仍然只占一行，
// 展开后两种明细都在。旧版「同通道与余额告急去重」会把 4 天内到期的资源包
// 藏掉，正是这次要修的（用户 2026-11-04）。
//
// 空壳包（余量 0）在渲染前收掉，但 4 天内的例外放行：这条原本是 2026-11-03
// 「同类合并」里的一半（另一半——同类包并成一行——已经被两级折叠取代：通道行
// 本来就只占一条，再合并会把「点开看每个包、哪个账号」的信息也合掉）。
//
// 展开状态存在 EXPIRY_FOLD 而不是 DOM 上：整页每 30 秒重建一次 innerHTML，
// 挂 DOM 里会被下一轮刷掉（用户刚点开、30 秒后自己收回去）。
const EXPIRY_FOLD = { open: {} };

function fmtExpireDate(ts) {
  const d = new Date(ts * 1000), now = new Date();
  const mmdd = `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  // 不在今年的补上年份，免得「01-05」看不出是明年
  return d.getFullYear() === now.getFullYear() ? mmdd : `${d.getFullYear()}-${mmdd}`;
}
function fmtDaysLeft(days) {
  if (days < 0) return `已过期 ${Math.abs(Math.round(days))} 天`;
  if (days < 1) return '今天到期';
  return `剩 ${Math.round(days)} 天`;
}
// 余量只对积分类有意义（天数/次数/千分制/dollar 的 remaining 是各自的
// 量纲，铺出来只会让人困惑）。points 与 credit 都是积分（DuMate 发的是
// points），漏掉就会把「还剩多少」藏起来。
function _expiryAmountOf(e) {
  if ((e.unit !== 'credit' && e.unit !== 'points') || e.remaining == null) return null;
  const n = Number(e.remaining);
  return Number.isFinite(n) ? n : null;
}
// 后端拆出的包名（已剥掉「通道 #N ·」前缀）；老响应没有 item_label 时
// 退回原 label，保证前端先于后端更新也能渲染。
function _expiryItemName(e) {
  return e.item_label != null && e.item_label !== '' ? e.item_label : e.label;
}
// 余额告急的单行文案：credit 通道铺绝对值（那是它的告警依据），其余量纲
// 铺占比。label 由后端剥过通道名前缀，形如「#1 · 总额度」，多账号下能看出
// 告的是哪个号。
function _expiryLowText(p) {
  const isCredit = p.unit === 'credit';
  const amt = isCredit
    ? `剩 ${fmtNum(p.remaining)} credits`
    : (p.percent_left != null ? `剩 ${fmtNum(p.percent_left)}%` : '余额不足');
  return `余额告急${p.label ? ' · ' + p.label : ''} · ${amt}`;
}
// 账号排序：#1、#2 …；没有账号前缀的（单账号通道）排在最后，但仍算一组。
function _acctNum(a) {
  const m = String(a || '').match(/#(\d+)/);
  return m ? Number(m[1]) : 9999;
}
// 把 expiring + low_quota 合成「每通道一组」。同一通道的两种告警合并成
// 一行，正是用户要的「同一个通道只写一条」；后端 low_quota 目前本就是
// 一通道一条，这里再兜一道重复（降级/旧响应）也不会多铺行。
function buildAlertGroups(expiring, lowQuota) {
  const groups = new Map();
  const get = (pid, name) => {
    const key = String(pid == null ? '' : pid);
    let g = groups.get(key);
    if (!g) {
      g = {provider: key, provider_name: name || key, lows: [], items: []};
      groups.set(key, g);
    } else if (!g.provider_name && name) {
      g.provider_name = name;
    }
    return g;
  };
  for (const e of (expiring || [])) {
    if (!e || typeof e !== 'object') continue;
    get(e.provider, e.provider_name).items.push(e);
  }
  for (const p of (lowQuota || [])) {
    if (!p || typeof p !== 'object') continue;
    get(p.provider, p.provider_name).lows.push(p);
  }
  const out = [...groups.values()];
  for (const g of out) {
    const byAcct = new Map();
    for (const e of g.items) {
      const acct = String(e.account || '');
      if (!byAcct.has(acct)) byAcct.set(acct, []);
      byAcct.get(acct).push(e);
    }
    // 每个账号内按到期先后（后端已升序，这里再稳一次，旧响应也不乱）
    for (const items of byAcct.values()) {
      items.sort((a, b) => (Number(a.expire_ts) || 0) - (Number(b.expire_ts) || 0));
    }
    g.accounts = [...byAcct.entries()].sort((a, b) => _acctNum(a[0]) - _acctNum(b[0]));
    g.earliest = g.items.reduce((a, e) => {
      if (!a) return e;
      return (Number(e.expire_ts) || 0) < (Number(a.expire_ts) || 0) ? e : a;
    }, null);
    g.hasOver = g.items.some(e => Number(e.days_left) < 0);
    g.urgentCount = g.items.filter(e => e.urgent).length;
    // 同一通道若有多条余额告急（理论上不会），取最紧的一条渲染 summary；
    // 明细里仍全部列出，不丢信息。
    g.low = g.lows.reduce((a, p) => {
      if (!a) return p;
      const av = Number(a.percent_left), pv = Number(p.percent_left);
      if (!Number.isFinite(av)) return Number.isFinite(pv) ? p : a;
      if (!Number.isFinite(pv)) return a;
      return pv < av ? p : a;
    }, null);
  }
  // 余额告急最急（现在就没得用），其次已过期，再按最近到期排
  out.sort((a, b) => {
    if (a.lows.length !== b.lows.length) return b.lows.length - a.lows.length;
    if (a.hasOver !== b.hasOver) return a.hasOver ? -1 : 1;
    const at = a.earliest ? Number(a.earliest.expire_ts) || 0 : Infinity;
    const bt = b.earliest ? Number(b.earliest.expire_ts) || 0 : Infinity;
    if (at !== bt) return at < bt ? -1 : 1;
    return String(a.provider).localeCompare(String(b.provider));
  });
  return out;
}
// 第 2 级：通道展开后的明细。先铺余额告急（如果有），再逐账号铺资源包。
function renderAlertGroupBody(g, urgentDays) {
  let html = '';
  for (const p of g.lows) {
    const isCredit = p.unit === 'credit';
    const amt = isCredit
      ? `剩 ${fmtNum(p.remaining)} credits`
      : (p.percent_left != null ? `剩 ${fmtNum(p.percent_left)}%` : '余额不足');
    html += `<div class="eb-subrow eb-lowrow">` +
      `<span class="eb-acct">余额</span>` +
      `<span class="eb-label">${esc(p.label || '余额告急')} · ${esc(amt)}</span>` +
      `<span class="eb-date">—</span>` +
      `<span class="eb-days over">${p.percent_left != null ? esc(fmtNum(p.percent_left)) + '%' : '告急'}</span>` +
      `</div>`;
  }
  for (const [acct, items] of g.accounts) {
    for (const e of items) {
      const over = Number(e.days_left) < 0;
      const amt = _expiryAmountOf(e) != null && e.remaining != null
        ? `<span class="eb-hint">· 剩 ${fmtNum(e.remaining)}</span>` : '';
      const urgent = e.urgent
        ? `<span class="eb-urgent">${esc(String(urgentDays))} 天内</span>` : '';
      html += `<div class="eb-subrow">` +
        `<span class="eb-acct">${esc(acct || '')}</span>` +
        `<span class="eb-label">${esc(_expiryItemName(e))}${amt}</span>` +
        `<span class="eb-date">${esc(fmtExpireDate(e.expire_ts))}</span>` +
        `<span class="eb-days${over ? ' over' : ''}">${esc(fmtDaysLeft(e.days_left))}${urgent}</span>` +
        `</div>`;
    }
  }
  return html || '<div class="eb-subrow"><span class="eb-label eb-hint">无明细</span></div>';
}
// 第 1 级：一个通道一行 <details>。summary 里把「余额告急」「N 项临期」
// 压成徽标，右侧给最近到期日与剩余天数；展开才显示第 2 级明细。
function renderAlertGroup(g, urgentDays) {
  const open = !!EXPIRY_FOLD.open[g.provider];
  const badges = [];
  if (g.low) {
    badges.push(`<span class="eb-badge low">${esc(_expiryLowText(g.low))}</span>`);
  }
  if (g.items.length) {
    const n = g.items.length;
    const u = g.urgentCount;
    badges.push(`<span class="eb-badge${u ? ' urgent' : ''}">` +
      `${esc(String(n))} 项临期${u ? `（${esc(String(u))} 项 ${esc(String(urgentDays))} 天内）` : ''}</span>`);
  }
  const first = g.earliest;
  const dateHtml = first
    ? `<span class="eb-date">${esc(fmtExpireDate(first.expire_ts))}</span>`
    : `<span class="eb-date">—</span>`;
  let daysHtml;
  if (first) {
    daysHtml = `<span class="eb-days${Number(first.days_left) < 0 ? ' over' : ''}">${esc(fmtDaysLeft(first.days_left))}</span>`;
  } else {
    const p = g.low;
    daysHtml = `<span class="eb-days over">${p && p.percent_left != null ? esc(fmtNum(p.percent_left)) + '%' : '告急'}</span>`;
  }
  return `<details class="eb-group" data-eb-group="${esc(g.provider)}"${open ? ' open' : ''}>` +
    `<summary>` +
    `<span class="eb-prov">${esc(g.provider_name)}</span>` +
    `<span class="eb-label">${badges.join(' ')}</span>` +
    `${dateHtml}${daysHtml}</summary>` +
    `<div class="eb-sub">${renderAlertGroupBody(g, urgentDays)}</div>` +
    `</details>`;
}
// 嵌套 <details> 的展开状态回写。外层 #expirybar 是常驻元素，监听器只挂
// 一次；内层每次重建，靠冒泡/toggle 捕获统一收。
function bindExpiryFold(el) {
  if (!el || el.__ebBound || !el.addEventListener) return;
  el.__ebBound = true;
  el.addEventListener('toggle', ev => {
    const d = ev.target;
    if (!d || !d.dataset || !d.dataset.ebGroup) return;
    EXPIRY_FOLD.open[d.dataset.ebGroup] = !!d.open;
  }, true);
}
function renderExpiryBanner() {
  const el = document.getElementById('expirybar');
  if (!el) return;
  // 窗口天数以后端下发为准；老响应缺字段时退回 7（与后端默认一致）。
  const warnDays = Number(BENEFITS && BENEFITS.expiry_warn_days) || 7;
  // 「4 天内」紧急窗口同理，前端不自己存常量。
  const urgentDays = Number(BENEFITS && BENEFITS.expiry_urgent_days) || 4;
  // 空壳包（余量为 0）一律不铺出来：到期也带不走任何额度，只会把真告警淹了
  // （用户 2026-11-03 报障：DuMate 每天一个 login_bonus 小包，全是 0；
  // 2026-11-06 又反馈 CodeBuddy 三个剩 0 的包因为 4 天内到期被顶成临期告警，
  // 「太傻瓜了」）。所以这条**不看 days_left / urgent**——后端 4 天例外只豁免
  // 「余量小」，不豁免「余量为空」，这里守住同一条口径。
  // 判不出余量的（`_expiryAmountOf` 给 null：量纲不是 credit/points、字段
  // 缺失、或 NaN）照常放行，别把「不知道」当成「是 0」。
  //
  // 阈值是 0.05 而不是 0：下面渲染用 `fmtNum`（`Math.round(x * 10) / 10`），
  // 不足 0.05 一律显示成「剩 0」。只滤 `> 0` 的话，`remaining = 0.004` 这种尾差
  // 会被放行，用户看到的还是「剩 0 · 2 天后到期」——和这次要修的现象一样。
  // 与后端 `EXPIRY_EMPTY_REMAINING` 保持同一个数。
  //
  // 老后端没有 `urgent` 字段（静态资源先更新、服务还没重启）时按同一条规则
  // 自己算，徽标和「N 天内」标签才有得用。
  const isUrgent = e => (e && e.urgent != null)
    ? !!e.urgent
    : (Number(e && e.days_left) >= 0 && Number(e && e.days_left) <= urgentDays);
  // 判空阈值 0.05 与后端 `benefits.EXPIRY_EMPTY_REMAINING` 是同一个数，两边
  // 要一起改。写成字面量是因为这里的函数会被测试按 `function name(...)`
  // 逐个抽出来单独跑，顶层 const 带不进去。
  const list = ((BENEFITS && BENEFITS.expiring) || []).filter(e => {
    const amt = _expiryAmountOf(e);
    return amt == null || amt >= 0.05;
  }).map(e => (e && e.urgent == null)
    // 老响应：把推导出来的紧急标记补回条目，徽标和「N 天内」标签才有得用
    ? Object.assign({}, e, {urgent: isUrgent(e)}) : e);
  const low = (BENEFITS && BENEFITS.low_quota) || [];
  if (!list.length && !low.length) {
    el.className = 'expirybar';
    el.innerHTML = '';
    el.open = false;
    return;
  }
  bindExpiryFold(el);
  const hasOver = list.some(e => Number(e.days_left) < 0);
  el.className = 'expirybar show' + (hasOver ? ' expired' : '');
  const groups = buildAlertGroups(list, low);
  // 两种告警的汇总各说各的段，都命中就用「 · 」接上。计数按条目/通道：
  // 通道数只算一遍（同一通道两边都命中不重复数）。
  const expHead = list.length
    ? (hasOver ? `有 ${list.length} 项权益已过期或即将到期`
               : `有 ${list.length} 项权益将在 ${warnDays} 天内到期`)
    : '';
  const lowChannels = new Set(low.map(p => p && p.provider).filter(Boolean)).size;
  const lowHead = lowChannels ? `${lowChannels} 个通道余额告急` : '';
  const head = [expHead, lowHead].filter(Boolean).join(' · ');
  // 不依赖「后端已排序」这个隐含前提：旧响应/测试桩乱序时，最近一项
  // 仍要取真正最早的那条，否则 summary 会指错日子。
  const soonest = list.reduce((a, e) => {
    if (!a) return e;
    return (Number(e.expire_ts) || 0) < (Number(a.expire_ts) || 0) ? e : a;
  }, null);
  const soonHint = soonest
    ? `<span class="eb-hint"> · 最近一项 ${esc(fmtExpireDate(soonest.expire_ts))}（${esc(fmtDaysLeft(soonest.days_left))}）</span>`
    : '';
  el.innerHTML =
    `<summary><span class="eb-count"><b>⏳ ${esc(head)}</b>${soonHint}</span>` +
    `<span class="eb-hint">展开通道 ▾</span></summary>` +
    `<div class="eb-list">${groups.map(g => renderAlertGroup(g, urgentDays)).join('')}</div>`;
}

// ---- 打卡日历 + 自动打卡 + 各通道额度 ----
// opts.quiet：静默重绘（签到强刷用 POST 返回的快照重画时走这条）。只换签到区
// ——签到行 / 日历 / 到期横幅 / 下方通用额度卡 / 角标——不重建各通道的
// 「多账号」面板和侧边导航：整块重写会让正在点的按钮失效，而且每个面板重渲
// 尾部都会再拉一发 accounts，一次强刷就刮出一串请求（2026-11-01 用户实报）。
// 静默期间账号加载器只就地回填（acctNoRerender），已渲染的面板补一次加载器，
// 让快照里新出现的账号也能把名字/按钮补上——没变就走加载器的早退，不发请求。
// 非静默路径下 fill<X>Accounts 会整卡重渲（与渲染同一份快照，按钮组不会叠第二份）；
// 静默才只回填。
const CHECKIN_DETAIL_FOLD = { open: {} };
// 「状态未知」默认只露卡片第一行。与账号明细折叠分开存：同一通道可以
// 先展开错误说明，再单独展开逐账号状态，两个开关不能互相覆盖。
const CHECKIN_UNKNOWN_FOLD = { open: {} };

function checkinUnknownToggle(pid) {
  CHECKIN_UNKNOWN_FOLD.open[pid] = !CHECKIN_UNKNOWN_FOLD.open[pid];
  const card = document.getElementById('checkin-card-' + pid);
  const head = document.getElementById('checkin-unknown-head-' + pid);
  const open = !!CHECKIN_UNKNOWN_FOLD.open[pid];
  if (card) card.classList.toggle('ck-unknown-open', open);
  if (head) head.setAttribute('aria-expanded', String(open));
}

function checkinAccountState(a) {
  const cls = a.error ? 'bad'
    : a.unavailable || a.inactive ? ''
    : a.ok === false ? 'bad'
    : a.claimable ? 'pending' : 'ok';
  const label = a.error ? '查询失败'
    : a.unavailable ? '暂无可领奖励'
    : a.inactive ? '无活动'
    : a.ok === false ? '失败'
    : a.claimable ? '可领' : '已签到';
  return {cls, label};
}

function checkinAccountDetails(c) {
  // 卡片要挂「验证并领取」的通道（目前只有小浣熊手动领取）。c 上没有 pid，
  // 入口函数在 benefits_raccoon_claim.js 里按账号自身状态判断，不认识的号
  // 返回空串——其它通道的账号卡跟以前一模一样。
  const entryFn = typeof raccoonClaimEntryHtml === 'function'
    ? raccoonClaimEntryHtml : null;
  const boxesFn = typeof raccoonClaimBoxHtml === 'function'
    ? raccoonClaimBoxHtml : null;
  // 账号行带 data-account：重绘时按账号增量替换卡片，在途的验证码靠它
  // 找回自己的位置（见 raccoonSyncCheckinGrid）。id 顺带让测试/排查能定位。
  return (c.accounts || []).map(a => {
    const st = checkinAccountState(a);
    const name = a.name || ('#' + a.index);
    const message = a.error || a.message;
    const credit = a.daily_credit > 0 ? `<span class="muted">每日 +${esc(fmtCredit(a.daily_credit))}</span>` : '';
    const entry = (entryFn && a.id) ? entryFn(a.id, a) : '';
    const dataAttr = a.id ? ` data-account="${esc(a.id)}"` : '';
    // 验证码区**一起**画在卡片里，不留给后面「追加」：追加是先插一个空 div
    // 再把节点搬进去，而已验证过的号上再点「验证并领取」没有 entry 行
    // （入口只在可领时画），追加就成了往挂载点里塞一块永远不搬走的空壳——
    // 实测每个号会出现两份 [data-account]。
    // 在途的验证码由 raccoonSyncGridCards 跳过这张卡，这条路径不会被触发。
    const boxState = (typeof RACCOON_CLAIM_BOXES !== 'undefined')
      ? RACCOON_CLAIM_BOXES.get(a.id) : null;
    const box = (boxesFn && boxState) ? boxesFn(a.id) : '';
    return `<div class="ck-account-card ${st.cls}"${dataAttr}>
      <div class="ck-account-head"><strong>${esc(name)}</strong><span class="br-state ${st.cls}">${esc(st.label)}</span></div>
      ${credit}${message ? `<div class="ck-account-message">${esc(message)}</div>` : ''}
      ${entry}
      ${boxState ? `<div class="rc-claim-mount" data-claim-mount="${esc(a.id)}">${box}</div>` : ''}
    </div>`;
  }).join('');
}

/** 小浣熊卡片的按钮文案：手动领取的通道，点这里只能把人引到账号行里。 */
function claimInCard(p, pending, state) {
  if (p.id !== 'raccoon') return '';
  return pending > 0 ? '账号里验证并领取' : '今日已处理';
}

/**
 * 重建/维护签到卡片网格：按通道增量，**不整块 innerHTML**。
 *
 * 以前每轮整块重建（``grid.innerHTML = rows.map(...)``）。签到页每 60s 重绘
 * 一次，而卡片里现在挂着验证码 iframe——整块重建 = 用户正拖的验证码被销毁，
 * 表现为「点开了、拖了一下，什么都没了」。所以：
 *
 *   - 通道卡以 ``#checkin-card-<pid>`` 为键：没了的删、缺了的补；
 *   - 卡片内容按「服务端数据指纹」比对，新数据才替换内部；
 *   - 替换前先调 ``raccoonExpandedCards`` 把正展开验证码的卡片**跳过**——
 *     数据变了也等这轮领完再刷新，不打断。
 *
 * 代价是比一行 innerHTML 啰嗦；换来的是在途状态不会被打断。
 */
function raccoonSyncCheckinGrid(grid, rows) {
  if (!grid) return;
  if (!rows.length) {
    grid.innerHTML = '<div class="empty" style="grid-column:1/-1;padding:14px 0">当前没有支持打卡的通道</div>';
    return;
  }
  // 空态占位不是通道卡，先清掉
  const placeholder = grid.querySelector(':scope > .empty');
  if (placeholder) placeholder.remove();
  const keep = new Set();
  // 必须自己兜成 Set：这些文件是用普通 <script> 加载的，函数里 new Set()
  // 出来的对象不是「真 Set」——它会丢掉 .has()（和 .add()），只有 [Symbol.iterator]。
  // 于是 ''|| new Set()'' 的兜底分支返回的集合 .has() 是 undefined，整张卡的
  // 更新判定全部落到「数据变了就重绘」，跳过逻辑等于没写（实测踩过）。
  const holdRaw = typeof raccoonExpandedCards === 'function'
    ? raccoonExpandedCards() : null;
  const hold = (holdRaw && typeof holdRaw.has === 'function') ? holdRaw : new Set();
  for (const p of rows) {
    const html = checkinCardHtml(p);
    const sig = _checkinCardSig(p);
    const id = `checkin-card-${p.id}`;
    keep.add(id);
    let card = document.getElementById(id);
    if (!card) {
      grid.insertAdjacentHTML('beforeend', html);
      const fresh = document.getElementById(id);
      if (fresh) fresh.dataset.sig = sig;
      continue;
    }
    if (!hold.has(p.id) && card.dataset.sig !== sig) {
      // outerHTML 赋值是「先删旧节点再插解析出来的新节点」的**两步**：旧的
      // 被删时它的子树一起离开文档，但**还没被销毁**。验证码区要是没先摘掉，
      // 解析新卡片时就还挂在 mount 上、被一起复制进新卡，旧卡一删就出现
      // 两份（实测：账号行出现重复的领取入口）。
      // 所以：先摘掉所有领取区，再换卡片，再搬回去（raccoonSyncClaimBoxes）。
      card.querySelectorAll('[data-claim-mount] .rc-claim').forEach(el => el.remove());
      card.outerHTML = html;
      const replaced = document.getElementById(id);
      if (replaced) replaced.dataset.sig = sig;
    }
  }
  grid.querySelectorAll(':scope > .ck-card').forEach(el => {
    if (!keep.has(el.id)) el.remove();
  });
}

/** 卡片数据指纹：变了才重绘那张卡（见 raccoonSyncCheckinGrid）。 */
function _checkinCardSig(p) {
  // 数据指纹：服务端快照里这张卡画的东西。**只用来判断「要不要重绘」**，
  // 所以绝不能带上领取区的内存状态——否则正展开的卡片在拖动时永远被判
  // 「数据变了」，绕开 hold 的跳过。
  const c = p.checkin || {};
  return JSON.stringify([
    p.disabled || false, c.supported, c.inactive, c.error, c.query_failed,
    c.unavailable, c.done_today, c.checked_in, c.claimable, c.message,
    c.daily_credit, c.record_only, c.streak_days,
    c.next_ts, c.next_ts_source, c.accounts || [],
  ]);
}



function checkinDetailToggle(btn) {
  const pid = btn.dataset.checkinFold;
  CHECKIN_DETAIL_FOLD.open[pid] = !CHECKIN_DETAIL_FOLD.open[pid];
  const open = CHECKIN_DETAIL_FOLD.open[pid];
  const body = document.getElementById('checkin-details-' + pid);
  if (body) body.hidden = !open;
  if (btn) {
    btn.setAttribute('aria-expanded', String(open));
    btn.textContent = open ? '收起账号 ▴' : '账号明细 ▾';
  }
}

// ---- 签到页：今日概览 + 通道卡片 + 日历 ----
// 2026-11-07 从「打卡 & 额度」拆出来独立成页。原先签到被压在十来张额度卡上面，
// 滚两屏就看不见；而签到是每天都要看一眼的动作，额度只是偶尔查。拆开后这一页
// 只回答三件事：今天签了没、谁还没签、点一下全领。
//
// 数据仍来自同一份 /ui/api/benefits 快照——拆页是展示层的事，不多打一次上游。

/** 单通道今日状态归一：卡片配色、概览计数、页签角标共用这一套口径。 */
function checkinChannelState(p) {
  const c = p.checkin || {};
  // 还在等上游（后端 fast=1 首屏拿不到缓存时会标 ``loading``，随后由前端的
  // 子请求补数据）：这是「加载中」，不是「状态未知」。以前两者混成一个红色的
  // 「状态未知」，用户分不清是没查完还是查失败了（2026-12-11 实报）。
  // 放在 error 之前判：error 是已经查完的结论，能先判掉就别画 spinner。
  if (c.error || c.query_failed) return 'unknown';
  if (p.loading) return 'loading';
  if (c.inactive) return 'inactive';
  if (c.unavailable) return 'unavailable';
  const accounts = c.accounts || [];
  if (accounts.length) {
    const pending = accounts.filter(a => a.claimable && !a.checked_in && a.ok !== false);
    if (pending.length) return 'pending';
    const failed = accounts.filter(a => a.ok === false || a.error);
    if (failed.length === accounts.length) return 'failed';
    return 'done';
  }
  if (c.done_today) return 'done';
  if (c.claimable) return 'pending';
  // 「进行中」：有档位配置、分数也读到了，只是今天还没攒够第一档（Loomy 的
  // pet-work 就是这样，0 分 → 差 60 分才到 tier_1）。这不是「未知」，把它
  // 画成告警色的状态未知会让用户以为签到坏了。后端用 ``progress_only`` 明确
  // 区分「还在攒分」与「读不到分数」。
  if (c.progress_only) return 'progress';
  return 'unknown';
}

const CK_STATE_LABEL = {
  done: '已签到', pending: '待签到', unknown: '状态未知',
  // 加载中不在标签表里用文字表达：checkinCardHtml 画 spinner + 「查询中」，
  // 这里留一项只为兼容按 state 查表的调用方。
  loading: '查询中',
  inactive: '无活动', unavailable: '无可领奖励', failed: '领取失败',
  // 档位制通道（Loomy）的「今天还在攒分」，既不是已签也不是待签
  progress: '进行中',
};

/** 今日仍可领取的账号数（多账号通道按号算，而不是按通道算）。 */
function checkinPendingAccounts(p) {
  const c = p.checkin || {};
  const accounts = c.accounts || [];
  if (accounts.length) {
    return accounts.filter(a => a.claimable && !a.checked_in && a.ok !== false).length;
  }
  return (!c.done_today && c.claimable) ? 1 : 0;
}

// 打卡日历右侧明细当前选中的日期（YYYY-MM-DD）。放模块级而不是 DOM/闭包里：
// renderCheckin() 每 30s 整块重建，选中态要跨重绘存活。
// 声明放在 renderCheckin 之前：它在 renderCheckin 内部被读写，写在函数后面虽然
// 靠「调用发生在文件执行完之后」也能跑（不会踩 TDZ），但读起来像引用了未声明变量。
let CAL_SELECTED = null;

// 签到页「自动打卡」是 Prism Checkbox（`#auto-checkin-host` 里挂载）。
// 首次调用时挂载，之后只更新 checked；bridge 未就绪时退回原生外壳。
let AUTO_CHECKIN_CTL = null;
function syncAutoCheckinControl(checked) {
  if (typeof document === 'undefined') return null;
  const host = document.getElementById('auto-checkin-host');
  if (!host) return AUTO_CHECKIN_CTL;
  if (!AUTO_CHECKIN_CTL || host._uiCtl !== AUTO_CHECKIN_CTL) {
    const render = (typeof window !== 'undefined' && window.uiControls)
      ? window.uiControls.renderPrismCheckbox : null;
    if (typeof render === 'function') {
      AUTO_CHECKIN_CTL = render(host, {
        checked: !!checked,
        ariaLabel: '自动打卡',
      });
      return AUTO_CHECKIN_CTL;
    }
    return null;
  }
  if (AUTO_CHECKIN_CTL.checked !== !!checked) AUTO_CHECKIN_CTL.setChecked(!!checked);
  return AUTO_CHECKIN_CTL;
}

/** 读「自动打卡」当前勾选值（saveCheckinSettings 用）。 */
function readAutoCheckinChecked() {
  const host = typeof document !== 'undefined' ? document.getElementById('auto-checkin-host') : null;
  const ctl = host && host._uiCtl;
  if (ctl) return !!ctl.checked;
  const input = host && host.querySelector && host.querySelector('input[type="checkbox"]');
  if (input) return !!input.checked;
  const legacy = typeof document !== 'undefined' ? document.getElementById('auto-checkin') : null;
  return !!(legacy && legacy.checked);
}

function renderCheckin(opts) {
  if (!BENEFITS) return;
  const quiet = !!(opts && opts.quiet);
  const page = document.getElementById('page-checkin');
  if (!page) return;

  // 自动打卡设置（元素在签到页，渲染前先同步值）
  syncAutoCheckinControl(!!BENEFITS.auto_checkin);
  const timeEl = document.getElementById('checkin-time');
  if (timeEl) timeEl.value = BENEFITS.checkin_time || '09:30';
  const enabled = BENEFITS.checkin_enabled_providers || [];
  const hintEl = document.getElementById('checkin-hint');
  if (hintEl) {
    hintEl.textContent = enabled.length
      ? '每天自动为: ' + enabled.join(', ') : '暂无支持打卡的通道';
  }

  // 只列「支持签到且当前有活动」的通道（traeintl 无端点、codebuddyintl 档期
  // 未开时整行隐藏，理由见原实现）。
  const rows = (BENEFITS.providers || []).filter(p =>
    p.checkin.supported && !p.checkin.inactive);

  // ---- 今日概览 ----
  let pendingChannels = 0, pendingAccounts = 0, doneChannels = 0, dailyTotal = 0;
  rows.forEach(p => {
    const st = checkinChannelState(p);
    const n = checkinPendingAccounts(p);
    if (n > 0) { pendingChannels++; pendingAccounts += n; }
    else if (st === 'done') doneChannels++;
    // 加载中的通道还没有 daily_credit，不能算作「已完成」，也不能进每日合计
    if (st === 'loading') return;
    if (p.checkin.daily_credit > 0 && !p.checkin.inactive) {
      dailyTotal += Number(p.checkin.daily_credit) || 0;
    }
  });
  const valueEl = document.getElementById('ck-hero-value');
  const subEl = document.getElementById('ck-hero-sub');
  if (valueEl) {
    valueEl.textContent = pendingAccounts > 0
      ? `${pendingAccounts} 个账号待领` : '今日已全部签到';
  }
  if (subEl) {
    subEl.textContent = pendingAccounts > 0
      ? `${pendingChannels} 个通道还有可领奖励，点右侧「一键领取」`
      : `共 ${rows.length} 个通道有签到活动${dailyTotal ? ` · 每日合计 +${fmtCredit(dailyTotal)}` : ''}`;
  }
  const kpis = document.getElementById('ck-kpis');
  if (kpis) {
    kpis.innerHTML = [
      ['通道', `${doneChannels}/${rows.length}`, '已完成'],
      ['待领', String(pendingAccounts), '账号'],
      ['每日', dailyTotal ? `+${fmtCredit(dailyTotal)}` : '—', '合计'],
    ].map(([k, v, u]) => `<div class="ck-kpi"><span class="ck-kpi-k">${esc(k)}</span>` +
      `<span class="ck-kpi-v">${esc(v)}</span><span class="ck-kpi-u">${esc(u)}</span></div>`).join('');
  }
  const allBtn = document.getElementById('ck-claim-all');
  if (allBtn && !allBtn.dataset.busy) {
    allBtn.disabled = pendingAccounts === 0;
    allBtn.textContent = pendingAccounts === 0 ? '今日已完成' : '一键领取';
  }

  // ---- 通道卡片网格 ----
  // 按通道增量维护，不整块重建：卡片里有验证码 iframe，整块 innerHTML 会把
  // 正在拖的验证码一起销毁（见 raccoonSyncCheckinGrid 的注释）。
  raccoonSyncCheckinGrid(document.getElementById('checkin-rows'), rows);
  // 接着对回领取区的内存状态：把验证码区搬进新卡片、回填按钮/状态行。
  // 放在 renderCheckin 内部而不是某个调用方：切页签、强刷单通道、领取后的
  // refreshCheckinOnly、首屏四个调用点都走这里，漏一个就不同步。
  if (typeof raccoonSyncClaimBoxes === 'function') raccoonSyncClaimBoxes();
  syncNextTimeAuto();

  // ---- 打卡日历 ----
  const cal = document.getElementById('cal');
  if (cal) {
    const days = BENEFITS.calendar || [];
    window._calTips = {};
    const DOW = ['一', '二', '三', '四', '五', '六', '日'];
    const DOW_FULL = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];
    const now = new Date();
    const pad2 = n => String(n).padStart(2, '0');
    const todayStr = `${now.getFullYear()}-${pad2(now.getMonth() + 1)}-${pad2(now.getDate())}`;
    // 起点补齐到周一，让列与星期对齐
    const first = new Date(now); first.setDate(now.getDate() - (days.length - 1 || 34));
    const padN = (first.getDay() + 6) % 7;
    const cellCount = Math.ceil((days.length + padN) / 7) * 7;
    let html = DOW.map(w => `<div class="dow">${w}</div>`).join('');
    for (let i = 0; i < cellCount; i++) {
      if (i < padN) { html += '<div class="day blank"></div>'; continue; }
      const d = days[i - padN];
      if (!d) { html += '<div class="day blank"></div>'; continue; }
      const hit = (d.providers || []).length > 0;
      html += `<div class="day${hit ? ' hit' : ''}${d.date === todayStr ? ' today' : ''}" data-date="${d.date}">${Number(d.date.slice(8))}</div>`;
    }
    cal.innerHTML = html;
    // 悬停 tooltip 数据：日期 + 星期 + 各通道当日领取
    const dowOf = ds => DOW_FULL[(new Date(ds + 'T12:00:00').getDay() + 6) % 7];
    days.forEach(d => {
      const lines = (d.providers || []).map(pid => {
        const credit = fmtCredit((d.credits || {})[pid]);
        return `<div class="t-p"><i style="background:${pcolor(pid)}"></i>${esc(pid)}${credit != null ? ` <b style="color:var(--ok)">+${esc(credit)}</b>` : ''}</div>`;
      });
      window._calTips[d.date] =
        `<div class="t-date">${d.date} ${dowOf(d.date)}${d.date === todayStr ? ' · 今天' : ''}</div>` +
        (lines.length ? lines.join('') : '<div class="t-p muted">当天未打卡</div>');
    });
    // ---- 右侧「当天明细」：默认选中今天，点格子换日期 ----
    // 整页每 30s 重建 innerHTML，选中的日期存在 CAL_SELECTED 里（不是在 DOM
    // 上），重绘后仍在同一天上，不会把用户选好的日子弹回今天。
    window._calDays = days;
    window._calDowOf = dowOf;
    window._calToday = todayStr;
    const hasSel = days.some(d => d.date === CAL_SELECTED);
    if (!hasSel) CAL_SELECTED = todayStr;
    renderCalDetail();
    cal.querySelectorAll('.day[data-date]').forEach(el => {
      el.classList.toggle('sel', el.dataset.date === CAL_SELECTED);
    });
  }

/** 右侧「当天明细」：选中日签了哪些通道、各领多少积分、合计多少。 */
function renderCalDetail() {
  const box = document.getElementById('cal-detail');
  if (!box) return;
  const days = window._calDays || [];
  const todayStr = window._calToday || '';
  const dowOf = window._calDowOf || (() => '');
  const date = CAL_SELECTED;
  const d = days.find(x => x.date === date);
  const head = `<div class="ck-cal-d-head">
      <span class="ck-cal-d-date mono">${esc(date || '—')}</span>
      <span class="muted">${esc(date ? dowOf(date) : '')}${date === todayStr ? ' · 今天' : ''}</span>
    </div>`;
  if (!d) {
    box.innerHTML = head + `<div class="empty" style="padding:16px 0">选一天看当天的签到明细</div>`;
    return;
  }
  const providers = d.providers || [];
  const credits = d.credits || {};
  const statusCredits = d.status_credits || {};
  const accountsByPid = d.accounts || {};
  const todayStatus = date === todayStr;
  // 今天优先按「已签状态 + 确定积分」汇总；历史日期只使用本机领取记录。
  let total = 0;
  let hasAmount = false;
  for (const pid of providers) {
    const raw = todayStatus && statusCredits[pid] != null
      ? statusCredits[pid] : credits[pid];
    if (raw == null) continue;
    const v = Number(raw);
    if (!Number.isFinite(v)) continue;
    total += v;
    hasAmount = true;
  }
  if (!providers.length) {
    box.innerHTML = head +
      `<div class="empty" style="padding:16px 0">当天未打卡${date === todayStr ? '，点上方「一键领取」' : ''}</div>`;
    return;
  }
  const rows = providers.map(pid => {
    const fromStatus = todayStatus && statusCredits[pid] != null;
    const credit = fmtCredit(fromStatus ? statusCredits[pid] : credits[pid]);
    const head = `<div class="ck-cal-d-row${(accountsByPid[pid] || []).length ? ' parent' : ''}">
      <span class="ck-cal-d-name"><i style="background:${pcolor(pid)}"></i>${esc(pid)}</span>
      <span class="mono ${credit != null ? '' : 'muted'}"
            ${fromStatus ? 'title="按今日已签账号的确定积分汇总，包含在其他机器/客户端完成的签到"'
              : credit == null ? 'title="上游签到历史合并进来的日子没有本地领取金额记录"' : 'title="本机实际领取记录"'}>${credit != null ? '+' + esc(credit) : '—'}</span>
    </div>`;
    // 「本机领过哪几个号」：小浣熊是多账号手动领取，只写一个通道名看不出
    // 还有几个号没到账（用户 2026-12-10 实报）。子行只在有账号级记录时出现，
    // 别的通道/老记录照旧一行。
    const subs = (accountsByPid[pid] || []).map(name =>
      `<div class="ck-cal-d-sub"><span class="ck-cal-d-name">${esc(name)}</span>` +
      `<span class="muted">已领</span></div>`).join('');
    return head + subs;
  }).join('');
  const totalTxt = hasAmount
    ? `<b class="mono">+${esc(fmtCredit(total))}</b>`
    : `<b class="mono muted" title="当天有签到记录，但没有本地领取金额（上游历史合并进来的日子）">—</b>`;
  const totalTitle = todayStatus && hasAmount
    ? 'title="按已签账号的确定积分汇总，不等同于本机实际领取"'
    : '';
  box.innerHTML = head + `<div class="ck-cal-d-list">${rows}</div>` +
    `<div class="ck-cal-d-foot"><span class="muted">${providers.length} 个通道</span>` +
    `<span class="grow"></span><span${totalTitle}>${todayStatus ? '已签积分' : '当日合计'} ${totalTxt}</span></div>`;
}

/** 点日历格子：锁定选中日期并刷新右侧明细（tooltip 仍可悬停速览）。 */
function selectCalDay(date) {
  if (!date) return;
  CAL_SELECTED = date;
  const cal = document.getElementById('cal');
  if (cal) {
    cal.querySelectorAll('.day[data-date]').forEach(el => {
      el.classList.toggle('sel', el.dataset.date === date);
    });
  }
  renderCalDetail();
}

// 到期/余额告警横幅挂在额度页，这里不渲染（避免两页各挂一份）
  if (typeof refreshCheckinBadge === 'function') refreshCheckinBadge();
  if (quiet) return;
}

/** 单通道卡片：状态一眼可辨，账号胶囊在中间，操作沉底。 */
function checkinCardHtml(p) {
  const c = p.checkin || {};
  const state = checkinChannelState(p);
  const loading = state === 'loading';
  const label = c.record_only && state === 'done'
    ? '今日已尝试' : CK_STATE_LABEL[state] || '状态未知';
  // 加载中的徽标：灰底 + 转圈的 spinner + 「查询中」。不能复用「状态未知」的
  // 红徽标——那是查完之后的失败结论，两者要一眼分得开（2026-12-11 用户要求）。
  const statusBadge = state === 'loading'
    ? `<span class="ck-status ck-loading"><span class="ck-spin" aria-hidden="true"></span>查询中</span>`
    : `<span class="ck-status ck-${state}"${(c.error || c.message) ? ` title="${esc(c.error || c.message)}"` : ''}>${esc(label)}</span>`;
  const accounts = c.accounts || [];
  const pending = checkinPendingAccounts(p);

  // 账号胶囊：状态由配色 + 字形表达（✓ 已签 / ＋ 可领 / ✕ 失败）
  const pills = accounts.map(a => {
    const st = checkinAccountState(a);
    const name = a.name || ('#' + a.index);
    const tip = [name, st.label, a.error || a.message].filter(Boolean).join(' · ');
    return `<span class="ck-pill${st.cls ? ' ' + st.cls : ''}" title="${esc(tip)}">` +
      `<span class="sr-only">${esc(st.label)}</span>` +
      `<span class="ck-pill-name">${esc(name)}</span>` +
      `${a.id ? acctRenameButton(p.id, a) : ''}</span>`;
  }).join('');

  const reward = (c.daily_credit > 0 && !c.inactive)
    ? `每日 +${fmtCredit(c.daily_credit)}${accounts.length > 1 ? `（${accounts.length} 账号）` : ''}`
    : '';
  const streak = c.streak_days >= 2 ? `连续 ${c.streak_days} 天` : '';

  // 明细折叠状态存 CHECKIN_DETAIL_FOLD：整页 30s 重建，挂 DOM 会被刷回去
  const multi = accounts.length > 1;
  // 小浣熊**单账号**也要展开明细：「验证并领取」入口挂在账号卡里，
  // 而单账号时后端只下发一个 accounts 元素（以前不带，2026-12-09 补上）。
  // 没这个例外，单账号用户永远点不到手动领取。
  const hasClaimEntry = accounts.some(
    a => a.id && a.claimable && !a.checked_in && !a.error && a.ok !== false
      && /^pu-[0-9a-f-]{8,}$/.test(String(a.id)));
  const expandable = multi || hasClaimEntry;
  // 有验证码入口时默认展开——藏起来等于没有入口
  const open = expandable && (CHECKIN_DETAIL_FOLD.open[p.id] || hasClaimEntry);
  const toggle = expandable
    ? `<button class="ghost ck-detail-toggle" data-checkin-fold="${esc(p.id)}" ` +
      `aria-expanded="${open}" aria-controls="checkin-details-${esc(p.id)}" ` +
      `onclick="checkinDetailToggle(this)">${open ? '收起账号 ▴' : '账号明细 ▾'}</button>` : '';
  const details = expandable
    ? `<div class="ck-account-grid" id="checkin-details-${esc(p.id)}"${open ? '' : ' hidden'}>` +
      checkinAccountDetails(c) + '</div>' : '';

  const unknown = state === 'unknown';
  const showMessage = (state === 'progress' || unknown) && c.message
    ? `<div class="ck-message">${esc(c.message)}</div>` : '';
  const unknownOpen = unknown && !!CHECKIN_UNKNOWN_FOLD.open[p.id];
  const unknownBody = unknown ? `
    <div class="ck-unknown-details">
      ${showMessage}
      ${pills ? `<div class="ck-card-accounts">${pills}</div>` : ''}
      <div class="ck-card-foot">
        ${nextTimeHtml(c) || '<span class="ck-next-empty">—</span>'}
        <div class="ck-actions">
          ${toggle}
          <button class="ghost" onclick="refreshCheckin('${esc(p.id)}', this)"
                  title="绕过缓存，真打上游重查该通道签到状态">刷新</button>
          <button class="primary" disabled title="状态未知，先点「刷新」重查">已签</button>
        </div>
      </div>
      ${details}
    </div>` : '';
  if (unknown) {
    return `<article class="ck-card ck-unknown${unknownOpen ? ' ck-unknown-open' : ''}" id="checkin-card-${esc(p.id)}">
      <div class="ck-card-top ck-unknown-head" id="checkin-unknown-head-${esc(p.id)}"
           role="button" tabindex="0" aria-expanded="${unknownOpen}"
           aria-controls="checkin-unknown-body-${esc(p.id)}"
           onclick="checkinUnknownToggle('${esc(p.id)}')"
           onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();checkinUnknownToggle('${esc(p.id)}')}">
        <span class="ck-badge" style="--c:${pcolor(p.id)}">${esc((p.name || p.id).slice(0, 1).toUpperCase())}</span>
        <div class="ck-card-title">
          <h3>${esc(p.name || p.id)}</h3>
          <div class="ck-card-meta">${reward ? `<span>${esc(reward)}</span>` : ''}${streak ? `<span>${esc(streak)}</span>` : ''}</div>
        </div>
        ${statusBadge}
        <span class="chev ck-unknown-chev" aria-hidden="true">▾</span>
      </div>
      <div class="ck-unknown-body" id="checkin-unknown-body-${esc(p.id)}">${unknownBody}</div>
    </article>`;
  }
  // 加载中同样不可点：这时按钮上的「打卡」其实还不知道今天领没领，点下去
  // 拿到的只是一次多打上游。数据补上来后卡片重绘，按钮自然恢复。
  const disabled = unknown || loading || pending === 0;

  return `<article class="ck-card ck-${state}" id="checkin-card-${esc(p.id)}">
    <div class="ck-card-top">
      <span class="ck-badge" style="--c:${pcolor(p.id)}">${esc((p.name || p.id).slice(0, 1).toUpperCase())}</span>
      <div class="ck-card-title">
        <h3>${esc(p.name || p.id)}</h3>
        <div class="ck-card-meta">${reward ? `<span>${esc(reward)}</span>` : ''}${streak ? `<span>${esc(streak)}</span>` : ''}</div>
      </div>
      ${statusBadge}
    </div>
    ${showMessage}
    ${pills ? `<div class="ck-card-accounts">${pills}</div>` : ''}
    <div class="ck-card-foot">
      ${nextTimeHtml(c) || '<span class="ck-next-empty">—</span>'}
      <div class="ck-actions">
        ${toggle}
        <button class="ghost" onclick="refreshCheckin('${esc(p.id)}', this)"
                title="绕过缓存，真打上游重查该通道签到状态">刷新</button>
        <button class="primary" ${disabled ? 'disabled' : ''}
                onclick="claimNow('${esc(p.id)}', this)">
          ${claimInCard(p, pending, state)
            || (pending > 0 ? `${c.record_only ? '领取' : '打卡'}${pending > 1 ? ` (${pending})` : ''}`
                : c.record_only ? '已尝试' : (state === 'progress' ? '未达标' : '已签'))}</button>
      </div>
    </div>
    ${details}
  </article>`;
}

/** 额度条目里出现的账号分组数（形如「ZCode #2 · …」的 #N 前缀去重计数）。
 *  没有分组前缀 = 单账号通道，返回 1。用于判断要不要显示负载均衡开关。 */
// Loomy 的「📜 明细」按钮：走通用额度卡（没有专属面板），所以按钮在这里
// 按 provider 内联。只有 loomy 有——它的官方积分流水能拉到逐笔粒度，其它
// 通用卡通道（zcode/glm/ark/mimo）没有对应的明细接口。
function loomyLogsButton(pid) {
  if (pid !== 'loomy') return '';
  return `<button class="ghost" title="查看 Loomy 官方积分消耗明细（逐笔流水 / 按功能汇总）" ` +
    `onclick="openLoomyUsageLogs()">📜 明细</button>`;
}

// 端砚的「📜 明细」：走 /ui/api/inkstone/usage-logs
// （上游 GET /api/tokenplan/v1/credits/transactions，start_date/end_date 必填）。
// 和 loomy 并列而不是合成一个函数：两边数据形状差得远——loomy 一笔=一次调用带
// 前后余额，端砚一笔可能是按天汇总（带 request_count），表头都不一样。
function inkstoneLogsButton(pid) {
  if (pid !== 'inkstone') return '';
  return `<button class="ghost" title="查看端砚官方积分流水（消费 / 平台发放，含请求数）" ` +
    `onclick="openInkstoneUsageLogs()">📜 明细</button>`;
}

function _quota_account_count(items) {
  const ids = new Set();
  for (const it of items || []) {
    const m = /^[^\s]+ #(\d+) · /.exec(String(it.label || ''));
    if (m) ids.add(m[1]);
  }
  return ids.size || 1;
}

function renderQuotaLoadingCard(panel, name, tag, p) {
  const err = p && p.load_error;
  const pid = p && p.id;
  const rightHtml = err && pid
    ? `<span class="muted" style="font-size:12px;margin-right:8px">${esc(err)}</span><button class="ghost" onclick="retryProviderBenefits(${jsq(pid)})">↻ 重试</button>`
    : `<span class="muted" style="font-size:12px">⟳ 额度加载中…</span>`;
  panel.innerHTML = `
    <div class="chart-card" style="margin-top:14px">
      <div class="pat-head">
        <span class="name">${esc(name)}</span>
        ${tag ? `<span class="tag">${esc(tag)}</span>` : ''}
        <span class="grow"></span>
        ${rightHtml}
      </div>
    </div>`;
}

function renderBenefits(opts) {
  if (!BENEFITS) return;
  const quiet = !!(opts && opts.quiet);
  renderExpiryBanner();

  // traepat 的日包/周包挪到底部 PAT 面板内展示，这里排除，避免重复且缩短页面
  // traepat/antigravity/kimi/codex/qoder/qoderintl/trae/traeintl/codebuddy/dumate 的额度
  // 挪到底部专属面板内展示，这里排除，避免重复且缩短页面。
  // 停用的通道整卡不展示（模型页 provider 开关，用户 2026-10-06 需求）
  // 排除表里是「有专属面板」的通道：它们的额度在各自面板里展示，这里不再重复。
  // ⚠ 新增通道时**只有确实做了专属面板**才能加进这个表；否则它在两个地方都
  // 不出现——踩过一次：kiro 既没有专属面板、又没被排除表之外的逻辑覆盖，
  // 结果额度卡整块消失（后端数据明明有）。各专属面板都在这里登记。
  const _PANEL_PROVIDERS = new Set(['traepat', 'antigravity', 'agy-safe', 'kimi', 'doubaowork', 'raccoon', 'codex',
    'qoder', 'qoderintl', 'trae', 'traeintl', 'codebuddy', 'codebuddyintl',
    'dumate', 'comate', 'joycode', 'kiro', 'codearts', 'inkstone']);
  const qps = (BENEFITS.providers || []).filter(
    p => !p.disabled && p.quota.supported && !_PANEL_PROVIDERS.has(p.id));
  // zcode / zcode-start 是同一家产品的两档套餐，卡片排一起好对照——providers
  // 默认按通道注册顺序排，zcode-start 落在队尾、和 zcode 中间隔着 glm/mimo 的卡
  const zcIdx = qps.findIndex(p => p.id === 'zcode');
  const zcsIdx = qps.findIndex(p => p.id === 'zcode-start');
  if (zcIdx >= 0 && zcsIdx > zcIdx + 1) {
    const [zcs] = qps.splice(zcsIdx, 1);
    qps.splice(zcIdx + 1, 0, zcs);
  }
  document.getElementById('quota-list').innerHTML = qps.length ? qps.map(p => {
    const q = p.quota;
    const items = quotaItemsHtml(q.items || [], p.id);
    const headSum = quotaHeadSum(q);
    const fold = quotaProviderFold(q.items || [], p.id);
    // 多账号判定：通用卡的额度条目不带「#N」分组时仍是单账号通道
    // （zcode/glm/ark/mimo 等），此时不显示负载均衡开关——它没有第二个号
    // 可轮转，摆个按钮只会让人以为按下去有作用。
    const accN = _quota_account_count(q.items || []);
    return `<div class="chart-card" style="margin-bottom:12px">
      <div class="provider-quota-head" role="button" tabindex="0" onclick="quotaProviderHeaderClick(event, this)" onkeydown="quotaProviderHeaderKey(event, this)">
        <span style="font-weight:600">${esc(p.name)}</span>
        ${q.level ? `<span class="tag">${esc(q.level)}</span>` : ''}${fold.badge}
        ${p.id === 'zcode' && q.reset_tickets && q.reset_tickets.supported && q.reset_tickets.total_count > 0
          ? `<button type="button" class="tag" style="cursor:pointer;border:1px solid var(--accent,#3ecf8e);color:var(--accent,#3ecf8e);background:transparent" onclick="openZcodeResetModal()" title="查看并使用 ZCode 重置券">🎫 ${q.reset_tickets.total_count} 张重置券</button>`
          : ''}
        <span class="pat-head-mid">${headSum}</span>
        <span class="pat-head-actions">${providerLoadBalanceToggle(p.id, accN > 1)}${providerRefreshButton(p.id)}${loomyLogsButton(p.id)}${inkstoneLogsButton(p.id)}${fold.toggle}</span>
      </div>${fold.bodyStart}${items || '<div class="empty" style="padding:12px 0">无额度数据</div>'}${fold.bodyEnd}</div>`;
  }).join('') : '<div class="chart-card"><div class="empty" style="padding:14px 0">当前通道均不支持额度查询</div></div>';
  if (quiet) {
    // 上面已把签到区和通用额度卡换成新快照；各通道面板原样留着，只补角标和
    // 账号回填，然后收工
    if (typeof mountProviderToggles === 'function') mountProviderToggles(document);
    syncQuotaFold();
    refreshBenefitsBadge();
    loadAllAccounts();
    return;
  }
  renderCodebuddyPanel();
  renderCodebuddyIntlPanel();
  if (typeof renderAgySafePanel === 'function') renderAgySafePanel();
  renderTraePanel();
  renderTraeIntlPanel();
  renderTraepatPanel();
  renderKimiPanel();
  if (typeof renderDoubaoWorkPanel === 'function') renderDoubaoWorkPanel();
  renderRaccoonPanel();
  renderCodexPanel();
  renderCopilotPanel();
  if (typeof renderRunningHubPanel === 'function') renderRunningHubPanel();
  renderQoderPanel();
  renderQoderIntlPanel();
  renderAntigravityPanel();
  renderDumatePanel();
  renderComatePanel();
  renderJoyCodePanel();
  renderKiroPanel();
  renderCodeArtsPanel();
  renderInkstonePanel();
  if (typeof mountProviderToggles === 'function') mountProviderToggles(document);
  syncQuotaFold();  // 样式与布局就位后按实际高度校准（各面板都已重建完）
  renderBenefitsNav();
}

// 签到页签角标（「✓ 已签」/「待签 N」）。按**账号**算，不是按通道算：
// 多账号通道里 4 个号只差 1 个时，按通道算会显示「未签 1」，用户点进去却看到
// 一整行账号、不知道该领谁；按账号算与「一键领取」实际会打的数量一致。
function refreshCheckinBadge() {
  if (!BENEFITS) return;
  const el = document.getElementById('cnt-checkin');
  if (!el) return;
  const ck = (BENEFITS.providers || []).filter(p => p.checkin.supported);
  if (!ck.length) { el.textContent = ''; el.className = 'cnt'; return; }
  const pending = ck.filter(p => !p.checkin.inactive)
    .reduce((n, p) => n + checkinPendingAccounts(p), 0);
  if (!pending) { el.textContent = '✓ 已签'; el.className = 'cnt ok'; }
  else { el.textContent = `待签 ${pending}`; el.className = 'cnt warn'; }
}

// 额度页签角标：只关心「有没有通道有额度」，不再兼职签到角标（拆页后各算各的）
function refreshBenefitsBadge() {
  if (!BENEFITS) return;
  const el = document.getElementById('cnt-benefits');
  if (!el) return;
  const q = (BENEFITS.providers || []).filter(p => p.quota && p.quota.supported);
  el.textContent = q.length ? String(q.length) : '';
  el.className = 'cnt';
}

// 「一键领取」：把所有可领账号的通道依次打完。
// 后端 claim 已按通道聚合（多账号通道内部会先探状态、只领该领的），所以这里
// 按通道串行调用即可；单个通道失败不影响后续通道，最后统一报结果。
// 与逐卡按钮共用 claimNow 的后端路径，不另开接口。
async function claimAllCheckin(btn) {
  const rows = (BENEFITS && BENEFITS.providers || []).filter(p =>
    p.checkin && p.checkin.supported && !p.checkin.inactive
    && checkinPendingAccounts(p) > 0);
  if (!rows.length) { toast('今天已经没有可领的签到了'); return; }
  if (btn) { btn.dataset.busy = '1'; btn.disabled = true; btn.textContent = '领取中…'; }
  const done = [], failed = [];
  try {
    for (const p of rows) {
      try {
        const r = await api('/ui/api/checkin', {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({provider: p.id})});
        if (r && r.ok) done.push(p.id);
        else failed.push(`${p.id} ${(r && (r.message || r.error)) || '失败'}`);
      } catch (e) {
        failed.push(`${p.id} ${e.message}`);
      }
    }
  } finally {
    if (btn) { delete btn.dataset.busy; btn.disabled = false; btn.textContent = '一键领取'; }
  }
  if (failed.length) toast(`✓ ${done.length} 个通道已领；失败：${failed.join('、')}`, true);
  else toast(`✓ 已领取 ${done.length} 个通道`);
  // 领完只重拉快照并重绘签到页，不整页重建（额度面板/账号面板都不必跟着动）
  await refreshCheckinOnly();
}

/** 重新拉 /ui/api/benefits 并只重绘签到页（打卡/刷新后的统一收尾）。 */
async function refreshCheckinOnly() {
  try {
    const snap = await api('/ui/api/benefits');
    if (snap && Array.isArray(snap.providers)) {
      BENEFITS = snap;
      if (typeof renderCheckin === 'function') renderCheckin({quiet: true});
      if (typeof refreshCheckinBadge === 'function') refreshCheckinBadge();
    }
  } catch (e) { /* 静默：下一轮轮询会补上 */ }
}

// 各通道账号快照加载器登记表（键 = 通道 pid）。loadAllAccounts 只对「当前
// 已经渲染出来」的面板补一发——静默重绘后快照里出现的账号能就地补上名字和
// 按钮；数据没变的话加载器自己早退，不发请求。表本体在 benefits_dumate.js
// 尾部，声明在惰性加载器之后；此处在它之后执行，渲染和刷新由 app.js 后续触发。
/** 静默地把已渲染面板的账号快照对一遍（打开静默开关：期间加载器只就地回填，
 *  不许整卡重渲）。各加载器自带 catch，这里 Promise.all 只防漏网。 */
function loadAllAccounts() {
  ACCT_NO_RERENDER = true;
  const jobs = [];
  for (const pid of Object.keys(ACCT_LOADERS)) {
    const panel = document.getElementById(`${pid}-panel`);
    if (!panel || !panel.innerHTML.trim()) continue;
    jobs.push(Promise.resolve().then(ACCT_LOADERS[pid]).catch(() => {}));
  }
  return Promise.all(jobs).finally(() => { ACCT_NO_RERENDER = false; });
}

// ---------------------------------------------------------------------------
// ZCode 重置券详情弹窗与核销
// ---------------------------------------------------------------------------
function _formatResetExpire(ms) {
  if (!ms || typeof ms !== 'number') return '未知';
  const diff = ms - Date.now();
  if (diff <= 0) return '已过期';
  const d = new Date(ms);
  const pad = n => String(n).padStart(2, '0');
  const dateStr = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  const days = Math.floor(diff / 86400000);
  const hours = Math.floor((diff % 86400000) / 3600000);
  const leftStr = days > 0 ? `剩余 ${days} 天 ${hours} 小时` : `剩余 ${Math.max(1, hours)} 小时`;
  return `${dateStr}（${leftStr}）`;
}

function _getZcodeResetTickets() {
  const p = (BENEFITS && BENEFITS.providers || []).find(x => x.id === 'zcode');
  return (p && p.quota && p.quota.reset_tickets) || null;
}

function closeZcodeResetModal() {
  const el = document.getElementById('zcode-reset-modal');
  if (el) el.remove();
}

function _renderZcodeResetModalBody(rt, msgHtml) {
  const fhCount = (rt && rt.five_hour_count) || 0;
  const wkCount = (rt && rt.week_count) || 0;
  const row = (label, rtype, count, expireAt) => `
    <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;padding:12px;border:1px solid var(--line,rgba(128,128,128,0.25));border-radius:8px;margin-bottom:10px">
      <div style="flex:1;min-width:0">
        <div style="font-weight:600;margin-bottom:4px">${label} <span class="tag">${count} 张可用</span></div>
        <div style="font-size:12px;opacity:0.75">${count > 0 ? '最早过期：' + _formatResetExpire(expireAt) : '当前无可用重置券'}</div>
      </div>
      <button type="button" class="btn" id="zcode-use-${rtype}"
        style="white-space:nowrap;flex-shrink:0"
        ${count > 0 ? '' : 'disabled'}
        onclick="useZcodeResetTicket('${rtype}')">使用重置券</button>
    </div>`;
  return `
    <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:12px">
      <div style="font-size:16px;font-weight:600">🎫 ZCode 额度重置券</div>
      <button type="button" class="btn" style="padding:2px 8px" onclick="closeZcodeResetModal()">✕</button>
    </div>
    <div style="font-size:12px;opacity:0.75;margin-bottom:12px">
      使用后对应周期的已用额度将立即恢复至 100%，优先消耗最早过期的重置券。
    </div>
    ${row('5 小时额度重置券', 'FIVE_HOUR', fhCount, rt && rt.five_hour_earliest_expire_at)}
    ${row('每周额度重置券', 'WEEK', wkCount, rt && rt.week_earliest_expire_at)}
    ${msgHtml ? `<div id="zcode-reset-msg" style="font-size:12px;margin-top:8px">${msgHtml}</div>` : '<div id="zcode-reset-msg" style="font-size:12px;margin-top:8px"></div>'}
  `;
}

function openZcodeResetModal() {
  closeZcodeResetModal();
  const rt = _getZcodeResetTickets();
  if (!rt || !rt.supported) return;
  const wrap = document.createElement('div');
  wrap.id = 'zcode-reset-modal';
  wrap.style.cssText = 'position:fixed;inset:0;z-index:9999;background:rgba(0,0,0,0.55);display:flex;align-items:center;justify-content:center;padding:16px';
  wrap.onclick = e => { if (e.target === wrap) closeZcodeResetModal(); };
  const card = document.createElement('div');
  card.className = 'chart-card';
  card.style.cssText = 'width:100%;max-width:440px;padding:18px;box-shadow:0 12px 32px rgba(0,0,0,0.35)';
  card.innerHTML = _renderZcodeResetModalBody(rt, '');
  wrap.appendChild(card);
  document.body.appendChild(wrap);
}

async function useZcodeResetTicket(resetType) {
  const label = resetType === 'FIVE_HOUR' ? '5 小时额度' : '每周额度';
  if (!window.confirm(`确认立即使用 1 张【${label}】重置券？\n使用后对应额度将恢复至 100%，不可撤销。`)) {
    return;
  }
  const btn = document.getElementById(`zcode-use-${resetType}`);
  const msgEl = document.getElementById('zcode-reset-msg');
  if (btn) { btn.disabled = true; btn.textContent = '使用中...'; }
  if (msgEl) { msgEl.textContent = ''; }
  const idem = (window.crypto && crypto.randomUUID) ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  try {
    const resp = await fetch('/ui/api/benefits/zcode/reset-use', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ reset_type: resetType, idempotency_key: idem }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      const errMsg = (data.detail && data.detail.error && data.detail.error.message) || data.message || `HTTP ${resp.status}`;
      throw new Error(errMsg);
    }
    const p = (BENEFITS && BENEFITS.providers || []).find(x => x.id === 'zcode');
    if (p && p.quota && data.reset_tickets) {
      p.quota.reset_tickets = data.reset_tickets;
    }
    const modalCard = document.querySelector('#zcode-reset-modal .chart-card');
    if (modalCard && data.reset_tickets) {
      modalCard.innerHTML = _renderZcodeResetModalBody(
        data.reset_tickets,
        `<span style="color:#3ecf8e">✓ 已成功使用 1 张${label}重置券，正在刷新额度...</span>`,
      );
    }
    if (typeof refreshProvider === 'function') {
      await refreshProvider('zcode');
    }
  } catch (err) {
    if (btn) { btn.disabled = false; btn.textContent = '使用重置券'; }
    if (msgEl) { msgEl.innerHTML = `<span style="color:#f87171">使用失败：${esc(String(err.message || err))}</span>`; }
  }
}
