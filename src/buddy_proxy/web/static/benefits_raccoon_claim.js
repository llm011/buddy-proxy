// 小浣熊每日积分「验证并领取」（父页面一侧）。
//
// 背景（2026-12-09）：上游把每日 300 分改成了独立的领取流程——
//   POST /points/v2/daily-claim/prepare  → 拿一次性 claim_token
//   POST /points/v2/daily-claim          → 带阿里云验证码 captcha_param 提交
// 验证码是阿里云的人机验证（sceneId=1pkmy0x3, prefix=hk1r5l，从前端
// bundle 里挖出来的），必须真人在浏览器里过。
//
// 分工：
//   1. 这里点「验证并领取」→ 调 /ui/api/checkin/raccoon/claim/start
//      让服务端 prepare 并把 claim_token 存在服务端（不下发浏览器）；
//   2. 该账号的 iframe 里渲染验证码（见 benefits_raccoon_claim_frame.html），
//      用户拖一下滑块；
//   3. iframe 把 captcha_param postMessage 回来 → 这里调
//      /ui/api/checkin/raccoon/claim/submit，服务端提交并按流水核对到账。
//
// **为什么验证码放在 iframe 里**（2026-12-10 实报「只能一个个签」「乱跳
// 账号」后真机实测）：阿里云 SDK 是全局单例，在同一个文档里 init 第二个
// 容器会把第一个容器清空，回调也只归最后一次 init。iframe 各自一份全局
// 状态，多账号就能同时挂着验证码。
//
// **为什么验证码挂在「这个号的账号卡」里、而且卡片网格不再整块重建**
// （2026-12-10 第二版）：第一版把领取按钮放到网格下面一个独立区域，用户的
// 反馈是「按钮呢，被你改没了」——账号卡里写着「点下方「验证并领取」」，
// 而按钮在整页最底下，根本对不上号。现在一块领取区就挂在这个账号的
// 卡片里（见 benefits.js 的 checkinAccountDetails + raccoonClaimEntryHtml），
// 哪个号点了就哪个号下面出验证码。
//
// 但签到页每 60s 会重绘，以前的写法是 `grid.innerHTML = ...` 整块换掉——
// 在途的验证码会跟着被销毁。所以重绘改成「按账号增量维护卡片」(benefits.js
// 的 raccoonSyncCheckinGrid)，按钮已展开或正在验证的卡片原地不动。

//: 阿里云验证码配置（上游 bundle 里的常量）。硬编码是刻意的：
//: 它来自 xiaohuanxiong.com 自己的前端，没有公开的配置接口；
//: 上游改值时这里要跟着改，所以把它单独拎出来、写清楚来源。
const RACCOON_CAPTCHA = {
  sceneId: '1pkmy0x3',
  prefix: 'hk1r5l',
  sdkUrl: 'https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js',
  frameUrl: '/ui/benefits_raccoon_claim_frame.html',
};

//: 已挂出验证码的账号 → {iframe, phase, state}。
//: phase: 'prepare'（在等服务端 prepare）/ 'captcha'（等用户过滑块）
//:      / 'submit'（验证码已过，正在提交）。
const RACCOON_CLAIM_BOXES = new Map();
//: 每轮领取的序号。iframe 的 WindowProxy 跨导航不变，所以「收起再点开」后
//: 旧文档迟到的 verified 事件来源校验区分不出来，得靠 round 丢弃。
const RACCOON_CLAIM_ROUND = {n: 0};

//: 本地日期 YYYY-MM-DD（结果只在当天有效，见 raccoonPruneClaimBoxes）。
function _rcToday() {
  const d = new Date();
  const p = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

/** 账号 id → 安全的 DOM id 后缀（id 里有 '-'，不能直接进 CSS 选择器）。 */
function _rcUid(accountId) {
  return accountId.replace(/[^A-Za-z0-9_-]/g, '_');
}

/** 快照里这个账号的名字：状态行/提示要说清「领的是哪个号」，也用于对领取记录。 */
function raccoonAccountLabel(accountId) {
  for (const p of (BENEFITS && BENEFITS.providers) || []) {
    for (const a of (p.checkin && p.checkin.accounts) || []) {
      if (a.id === accountId) return a.name || a.alias || accountId;
    }
  }
  return accountId;
}

/** 浣熊通道的签到状态（快照里 id 为 raccoon 的那一个）。 */
function raccoonCheckin() {
  for (const p of (BENEFITS && BENEFITS.providers) || []) {
    if (p.id === 'raccoon' && p.checkin) return p.checkin;
  }
  return null;
}

/** 还等着手动过关卡的浣熊账号。 */
function claimableRaccoonAccounts() {
  const out = [];
  for (const p of (BENEFITS && BENEFITS.providers) || []) {
    for (const a of (p.checkin && p.checkin.accounts) || []) {
      if (a.id && /^pu-[0-9a-f-]{8,}$/.test(String(a.id))
          && a.claimable && !a.checked_in && !a.error && a.ok !== false) {
        out.push(a);
      }
    }
  }
  return out;
}

/**
 * 账号卡里那行：「验证并领取」按钮 + 状态行。
 *
 * 按钮**只给还等着领的号**。今天已经到账的号（本机手动领的、别处签的、
 * 自动巡检签的）不再挂按钮——用户 2026-12-10 实报「签完到的不用再展示
 * 按钮」：卡上已经是「已签到」，旁边再杵个「验证并领取」，点了也没用，
 * 只会让人怀疑自己点错。已领的号只留一行「已领 +X」的文字。
 *
 * 验证码本体由 ``raccoonClaimBoxHtml`` 画在同一个卡片的
 * ``[data-claim-mount]`` 里，重绘时由 ``raccoonSyncClaimBoxes`` 按内存
 * 状态回填，而不是重新造一个 iframe。
 */
function raccoonClaimEntryHtml(accountId, a) {
  const uid = _rcUid(accountId);
  const mount = `<div class="rc-claim-mount" data-claim-mount="${esc(accountId)}"></div>`;
  if (!raccoonNeedsClaim(a)) {
    const box = RACCOON_CLAIM_BOXES.get(accountId);
    if (box && box.state && box.state.text) {
      return `<div class="rc-claim-row"><span class="rc-claim-state ${esc(box.state.cls || 'ok')}"
        id="rc-claim-state-${uid}">${esc(box.state.text)}</span></div>${mount}`;
    }
    return mount;
  }
  const box = RACCOON_CLAIM_BOXES.get(accountId);
  const busy = !!box && (box.phase === 'prepare' || box.phase === 'submit');
  const btnText = box && box.phase === 'captcha' ? '收起' : '验证并领取';
  return `<div class="rc-claim-row">
    <button class="primary rc-claim-btn" data-raccoon-claim="${esc(accountId)}"
            ${busy ? 'disabled' : ''}>${esc(btnText)}</button>
    <span class="rc-claim-state muted" id="rc-claim-state-${uid}"></span>
  </div>${mount}`;
}

/**
 * 正在走领取流程的卡片对应的**通道 id**，供网格增量维护时跳过。
 *
 * 只认浣熊：别的通道没有卡片级的在途状态。返回通道 id 而不是账号 id，
 * 是因为跳过的是整张通道卡——重绘卡片会把里面的 iframe 一起换掉。
 */
function raccoonExpandedCards() {
  const out = new Set();
  for (const box of RACCOON_CLAIM_BOXES.values()) {
    if (box.phase === 'prepare' || box.phase === 'captcha' || box.phase === 'submit') {
      out.add('raccoon');
      break;
    }
  }
  return out;
}

/**
 * 这个号现在**还需要**走验证码领取吗。
 *
 * 已到账的一律不挂按钮（见 ``raccoonClaimEntryHtml``），所以这里不看
 * ``claimed_accounts``——那是本机领过谁的记录，记的还是名字，改备注名就断；
 * 「到没到账」只认上游按账号给的 ``checked_in``。
 */
function raccoonNeedsClaim(a) {
  return !!(a && a.id && a.claimable && !a.checked_in && !a.error && a.ok !== false);
}

/**
 * 一块验证码区（挂在**这个账号的卡片**里的 ``[data-claim-mount]`` 下）。
 *
 * iframe 是节点本体：整张卡片被换掉时，由 ``raccoonSyncClaimBoxes``
 * 把**同一个节点**搬进新卡片，而不是重新造一个——重建 = 正在拖的
 * 验证码被销毁。
 */
function raccoonClaimBoxHtml(accountId) {
  const uid = _rcUid(accountId);
  return `<div class="rc-claim" id="rc-claim-${uid}" data-account="${esc(accountId)}">
    <div class="rc-claim-slot" id="rc-claim-slot-${uid}" hidden>
      <iframe class="rc-claim-frame" id="rc-claim-frame-${uid}"
              title="${esc(raccoonAccountLabel(accountId))} 的验证码"
              scrolling="no" frameborder="0"></iframe>
    </div>
  </div>`;
}

/** 某账号的「验证并领取」按钮（按 id 现查：重绘会换节点，别缓存句柄）。 */
function raccoonClaimBtn(accountId) {
  return document.querySelector(
    `[data-raccoon-claim="${CSS.escape(accountId)}"]`);
}

/** 写某账号的状态行。 */
function raccoonSetClaimState(accountId, text, cls) {
  const el = document.getElementById(`rc-claim-state-${_rcUid(accountId)}`);
  if (!el) return;
  el.textContent = text || '';
  el.className = 'rc-claim-state' + (cls ? ' ' + cls : '');
}

//: 每种 phase 的按钮文案。重绘时卡片是重新生成的，不按这份表还原的话，
//: 正等验证码的号会变成可点的「验证并领取」，再点一次就重开一轮。
const RACCOON_CLAIM_BTN = {
  idle: '验证并领取', prepare: '准备中…', captcha: '收起',
  submit: '领取中…', done: '验证并领取', failed: '验证并领取',
};

/**
 * 重绘后对回内存状态：搬验证码区、回填按钮/状态行、收掉该走的。
 *
 * 调用方是 benefits.js 的 ``raccoonSyncCheckinGrid``——不管是它按新增/移除
 * 卡片做增量维护，还是通道列表变了整块重建网格，最后都走这里，所以这里
 * 只认 DOM，不假设卡片是刚生成的。
 */
function raccoonSyncClaimBoxes() {
  const today = _rcToday();
  const claimable = new Set(claimableRaccoonAccounts().map(a => a.id));
  for (const [accountId, box] of Array.from(RACCOON_CLAIM_BOXES.entries())) {
    const mount = document.querySelector(
      `[data-claim-mount="${CSS.escape(accountId)}"]`);
    const el = document.getElementById(`rc-claim-${_rcUid(accountId)}`);
    const inFlight = box.phase === 'prepare' || box.phase === 'captcha'
      || box.phase === 'submit';
    // 收掉的四种情况：
    //  - 卡片上已经没这个 mount 了（号被删、通道卡整张消失）；
    //  - 终态/空闲且跨天了（页面开着过夜，第二天那号又能领了）；
    //  - **空闲、这号已经不可领、又没有终态文案**——在别的机器签掉了；
    //  - 刷新后上游确认已到账、本机也没有领取记录：按钮整行都在
    //    ``raccoonNeedsClaim`` 里消失，mount 不在了，走第一条。
    // 在途的和有终态文案的一律留着：前者不能打断，后者要等用户看完结果。
    const stale = !mount
      || (!inFlight && (box.day !== today || (!claimable.has(accountId) && !box.state)));
    if (stale) {
      if (el) el.remove();
      RACCOON_CLAIM_BOXES.delete(accountId);
      continue;
    }
    if (el && el.parentElement !== mount) mount.appendChild(el);
    const btn = raccoonClaimBtn(accountId);
    if (btn) {
      btn.textContent = RACCOON_CLAIM_BTN[box.phase] || '验证并领取';
      btn.disabled = box.phase === 'prepare' || box.phase === 'submit';
    }
    if (box.state) raccoonSetClaimState(accountId, box.state.text, box.state.cls);
  }
}

/**
 * 点「验证并领取」：prepare → 展开 iframe 验证码。
 *
 * 多账号可以同时点：每个号一块自己的 iframe，互不干扰（见文件头）。
 */
async function raccoonClaimStart(accountId) {
  if (!accountId) return;
  const box = RACCOON_CLAIM_BOXES.get(accountId);
  if (box && (box.phase === 'prepare' || box.phase === 'captcha' || box.phase === 'submit')) {
    return;  // 这号已经在走流程，别重开
  }
  // round 用来丢弃上一轮 iframe 的迟到事件：WindowProxy 跨导航不变，所以
  // 「收起再点开」时旧文档还可能发 verified，ev.source 校验区分不出来。
  const round = (RACCOON_CLAIM_ROUND.n = (RACCOON_CLAIM_ROUND.n || 0) + 1);
  RACCOON_CLAIM_BOXES.set(accountId,
    {phase: 'prepare', state: null, day: _rcToday(), round});
  const uid = _rcUid(accountId);
  const b = raccoonClaimBtn(accountId);
  if (b) { b.disabled = true; b.textContent = '准备中…'; }
  raccoonSetClaimState(accountId, '正在向小浣熊申请领取凭证…');
  // 先把验证码区挂进**这个号的卡片**再请求：prepare 慢的时候用户也能看到
  // 「转到哪个号下面了」，不会以为点错了。
  const mount = document.querySelector(`[data-claim-mount="${CSS.escape(accountId)}"]`);
  if (!mount) {
    // 卡片不在（刚好被重绘/收起）：把状态退回失败，别留下一个卡在 prepare
    // 的 entry——它会让这个号此后一直「准备中」，再点也没反应。
    RACCOON_CLAIM_BOXES.set(accountId, {phase: 'failed', state: null, day: _rcToday(), round});
    if (b) { b.disabled = false; b.textContent = '验证并领取'; }
    raccoonSetClaimState(accountId, '验证码入口不在页面上，请展开「账号明细」后重试', 'err');
    return;
  }
  // 卡片模板可能已经把这个号的验证码区画好了（见 checkinAccountDetails），
  // 没有才补——补的时候也要带 mount 容器，不能把裸的 div 直接插进卡片。
  if (!document.getElementById(`rc-claim-${uid}`)) {
    mount.insertAdjacentHTML('beforeend', raccoonClaimBoxHtml(accountId));
  }
  try {
    const r = await api('/ui/api/checkin/raccoon/claim/start', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({account_id: accountId}),
    });
    // await 之后**重新**取节点：期间可能来过一次重绘，await 前拿的句柄
    // 已经可能是孤儿——往孤儿上设 src，验证码就画在看不见的地方了。
    const slot = document.getElementById(`rc-claim-slot-${uid}`);
    const frame = document.getElementById(`rc-claim-frame-${uid}`);
    const btn = raccoonClaimBtn(accountId);
    if (!slot || !frame) throw new Error('面板里找不到验证码容器（页面可能已重绘，请重试）');
    // claim_token 10 分钟过期（服务端 _PENDING_CLAIM_TTL_S），超时别让用户
    // 对着一个注定失败的验证码拖半天。
    const expiresAt = Date.now() + 9 * 60 * 1000;
    const entry = RACCOON_CLAIM_BOXES.get(accountId) || {day: _rcToday(), round};
    entry.phase = 'captcha';
    entry.expiresAt = expiresAt;
    entry.round = round;
    entry.state = null;
    entry.points = r.points;
    RACCOON_CLAIM_BOXES.set(accountId, entry);
    slot.hidden = false;
    if (btn) btn.textContent = '加载验证码…';
    // 每块 iframe 各自加载一份 SDK——这是能并行多个验证码的前提。
    const url = `${RACCOON_CAPTCHA.frameUrl}?account_id=${encodeURIComponent(accountId)}` +
      `&scene_id=${encodeURIComponent(RACCOON_CAPTCHA.sceneId)}` +
      `&prefix=${encodeURIComponent(RACCOON_CAPTCHA.prefix)}` +
      `&round=${round}`;
    // frame 内部在脚本执行完时会主动发 'loaded'，由 _rcOnFrameEvent 回 init。
    // 不能再挂 onload：iframe 里加载外部 SDK 慢时，onload 可能在 frame 的
    // message listener 注册**之前**就触发，那时发的 init 会被丢掉。
    frame.src = url;
    raccoonSetClaimState(accountId,
      `拖动滑块完成验证（今日可领 ${r.points != null ? r.points : '—'} 分）`);
    if (btn) { btn.disabled = false; btn.textContent = '收起'; }
  } catch (e) {
    const entry = RACCOON_CLAIM_BOXES.get(accountId) || {day: _rcToday(), round};
    entry.phase = 'failed';
    entry.round = round;
    entry.state = {text: `失败：${e.message || e}`, cls: 'err'};
    RACCOON_CLAIM_BOXES.set(accountId, entry);
    raccoonSetClaimState(accountId, entry.state.text, 'err');
    const slot = document.getElementById(`rc-claim-slot-${uid}`);
    if (slot) slot.hidden = true;
    const btn = raccoonClaimBtn(accountId);
    if (btn) { btn.disabled = false; btn.textContent = '验证并领取'; }
  }
}

/** 收起某块的验证码（iframe 留着，下次点开还要用）。 */
function raccoonClaimCollapse(accountId) {
  const box = RACCOON_CLAIM_BOXES.get(accountId);
  const uid = _rcUid(accountId);
  const slot = document.getElementById(`rc-claim-slot-${uid}`);
  const frame = document.getElementById(`rc-claim-frame-${uid}`);
  const btn = raccoonClaimBtn(accountId);
  if (frame && frame.contentWindow) {
    frame.contentWindow.postMessage(
      {type: 'rc-cmd', account_id: accountId, cmd: 'destroy'}, '*');
  }
  if (slot) slot.hidden = true;
  if (btn) { btn.disabled = false; btn.textContent = '验证并领取'; }
  if (box && box.phase !== 'done' && box.phase !== 'failed') {
    box.phase = 'idle';
    box.state = null;
    raccoonSetClaimState(accountId, '');
  }
  // 已领过的号收起验证码后，卡片上要能继续说清「已领 +X」——不能连同
  // 状态行一起消失（那是用户来判断「这个号到底签没签」的唯一凭据）。
}

/** iframe 回来的事件：ready / verified / error / loaded。 */
function _rcOnFrameEvent(ev) {
  const d = ev.data || {};
  if (d.type !== 'rc-event' || !d.account_id) return;
  const accountId = d.account_id;
  const box = RACCOON_CLAIM_BOXES.get(accountId);
  if (!box || box.phase !== 'captcha') return;
  // 只认这个账号自己的 iframe：page 上还有别的 iframe（各通道面板），
  // 任何窗口都能 postMessage 一个 'rc-event'。不校验来源的话，一个伪造的
  // {account_id, event:'verified', captcha_param:''} 就能替任意账号触发提交。
  const own = document.getElementById(`rc-claim-frame-${_rcUid(accountId)}`);
  if (!own || ev.source !== own.contentWindow) return;
  // 上一轮 iframe 文档迟到的事件：round 对不上就丢（见 RACCOON_CLAIM_ROUND）。
  if (d.round != null && Number(d.round) !== box.round) return;
  if (d.event === 'loaded') {
    // iframe 脚本执行完了、listener 已就位：现在发 init 才不会丢。
    // 放在这里而不是 iframe 的 onload——外部 SDK 加载慢时 onload 可能早于
    // frame 里 addEventListener('message')。
    const frame = document.getElementById(`rc-claim-frame-${_rcUid(accountId)}`);
    if (frame && frame.contentWindow) {
      frame.contentWindow.postMessage(
        {type: 'rc-cmd', account_id: accountId, cmd: 'init'}, '*');
    }
    return;
  }
  if (d.event === 'ready') {
    // 状态行在这里补：卡片可能刚重绘过（那行会被换成新的空节点），
    // 只靠 raccoonClaimStart 写的那一次会丢。
    const text = `拖动滑块完成验证（今日可领 ${box.points != null ? box.points : '—'} 分）`;
    raccoonSetClaimState(accountId, text);
    return;
  }
  if (d.event === 'error') {
    box.phase = 'failed';
    box.state = {text: `验证码加载失败：${d.message || '未知原因'}`, cls: 'err'};
    raccoonSetClaimState(accountId, box.state.text, 'err');
    return;
  }
  if (d.event !== 'verified') return;
  if (Date.now() > (box.expiresAt || 0)) {
    box.phase = 'failed';
    box.state = {text: '领取凭证已过期，请重新点「验证并领取」', cls: 'err'};
    raccoonSetClaimState(accountId, box.state.text, 'err');
    raccoonClaimCollapse(accountId);
    return;
  }
  box.phase = 'submit';
  raccoonSetClaimState(accountId, '验证通过，正在领取…');
  _rcSubmit(accountId, d.captcha_param || '');
}

async function _rcSubmit(accountId, captchaParam) {
  const btn = raccoonClaimBtn(accountId);
  const slot = document.getElementById(`rc-claim-slot-${_rcUid(accountId)}`);
  let res;
  try {
    res = await api('/ui/api/checkin/raccoon/claim/submit', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({account_id: accountId, captcha_param: captchaParam}),
    });
  } catch (e) {
    const box = RACCOON_CLAIM_BOXES.get(accountId);
    if (box) {
      box.phase = 'failed';
      box.state = {text: `领取失败：${e.message || '未知原因'}（可再点一次）`, cls: 'err'};
    }
    raccoonSetClaimState(accountId, `领取失败：${e.message || '未知原因'}（可再点一次）`, 'err');
    if (slot) slot.hidden = true;
    if (btn) { btn.disabled = false; btn.textContent = '验证并领取'; }
    return;
  }
  // 判据是服务端按流水核过的 checked_in，不是 HTTP 200（上游会「假成功」）。
  const got = res.credits != null ? `+${fmtCredit(res.credits)}` : '';
  const landed = res.checked_in === true;
  const text = landed ? `✓ 领取成功${got ? ' ' + got : ''}`
                      : '领取已提交，流水稍后才看到（点「刷新」确认）';
  const box = RACCOON_CLAIM_BOXES.get(accountId);
  if (box) {
    box.phase = landed ? 'done' : 'failed';
    box.state = {text, cls: landed ? 'ok' : ''};
  }
  raccoonSetClaimState(accountId, text, landed ? 'ok' : '');
  toast(landed ? `✓ 小浣熊 ${raccoonAccountLabel(accountId)} ${got ? '已领取 ' + got : '领取成功'}`
               : `小浣熊 ${raccoonAccountLabel(accountId)} 领取已提交，流水稍后才看到`);
  if (slot) slot.hidden = true;
  if (btn) { btn.disabled = false; btn.textContent = '验证并领取'; }
  // 重拉快照：服务端已作废这号的签到缓存，账号卡会变成「已签到」，
  // 这张卡重绘时按钮整行消失、只留状态行「已领 +X」。
  try { await refreshCheckinOnly(); } catch (e) { /* 下一轮轮询会补上 */ }
}

// iframe 的事件只认 account_id + type，不处理其它来源的消息形状。
addEventListener('message', ev => {
  const d = ev.data || {};
  if (d && d.type === 'rc-event') _rcOnFrameEvent(ev);
});

/** 文档级点击委托：重绘换掉按钮节点后依然有效。 */
function _raccoonClaimClick(ev) {
  const target = ev.target;
  if (!target || typeof target.closest !== 'function') return;
  const el = target.closest('[data-raccoon-claim]');
  if (!el || typeof raccoonClaimStart !== 'function') return;
  const accountId = el.dataset.raccoonClaim;
  if (!accountId) return;
  // 已展开时按钮是「收起」
  const box = RACCOON_CLAIM_BOXES.get(accountId);
  if (box && box.phase === 'captcha') raccoonClaimCollapse(accountId);
  else if ((box && box.phase === 'done') || raccoonAccountCheckedIn(accountId)) {
    // 今天已经到账（这号本机领过，或者别处签了）——再点只会拿着一个领不了的
    // 号去换验证码。正常情况下已到账的号压根没有按钮（raccoonClaimEntryHtml
    // 只给还等着领的号），走到这里只可能是快照没刷新、按钮还挂在旧的「可领」上。
    raccoonSetClaimState(accountId, '这个号今天已经到账，无需再领', 'ok');
    toast(`小浣熊 ${raccoonAccountLabel(accountId)} 今天已经到账`);
    refreshCheckinOnly().catch(() => {});
  }
  else raccoonClaimStart(accountId);
}

/** 这个号今天从上游确认到账了没有（按账号，不看名字）。 */
function raccoonAccountCheckedIn(accountId) {
  for (const p of (BENEFITS && BENEFITS.providers) || []) {
    for (const a of (p.checkin && p.checkin.accounts) || []) {
      if (a.id === accountId) return a.checked_in === true;
    }
  }
  return false;
}
document.addEventListener('click', _raccoonClaimClick);
