// 小浣熊每日积分「验证并领取」。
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
//   2. 阿里云 SDK 在页面里渲染验证码，用户拖一下滑块；
//   3. 通过后 SDK 回调里拿到 captcha_param → 调
//      /ui/api/checkin/raccoon/claim/submit，服务端提交并按流水核对到账。
//
// 为什么要内嵌而不是「开个网页自己点」：用户明确要求（2026-12-09）
// 「把验证做到界面上，我手动来操作也行」。内嵌之后整个流程不出管理页。

//: 阿里云验证码配置（上游 bundle 里的常量）。硬编码是刻意的：
//: 它来自 xiaohuanxiong.com 自己的前端，没有公开的配置接口；
//: 上游改值时这里要跟着改，所以把它单独拎出来、写清楚来源。
const RACCOON_CAPTCHA = {
  sceneId: '1pkmy0x3',
  prefix: 'hk1r5l',
  sdkUrl: 'https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js',
};

//: SDK 加载状态：避免重复注入 <script>。'loading' / 'ready' / 'error'。
let RACCOON_CAPTCHA_SDK = null;
//: 每个账号一个验证码实例（SDK 的 init 是按 element 绑定的，不能复用）。
const RACCOON_CAPTCHA_INSTANCES = new Map();
//: 正在进行中的账号：防止重复点击。
const RACCOON_CLAIM_PENDING = new Set();
//: 每个账号的**展示结果**（``{text, cls}``）。领取成功后签到页会整块重绘，
//: 重绘出来的那张账号卡是新的空状态行；这里记住结果，重绘时回填，用户才能
//: 看到「✓ 领取成功」，而不是重绘完跟没点过一样。
const RACCOON_CLAIM_STATE = new Map();

/** 按账号取当前 DOM 里的句柄（每次现查，不缓存旧节点）。 */
function _rcHandles(accountId) {
  const uid = accountId.replace(/[^A-Za-z0-9_-]/g, '_');
  return {
    btn: document.getElementById(`rc-claim-btn-${uid}`),
    stateEl: document.getElementById(`rc-claim-state-${uid}`),
    slot: document.getElementById(`rc-claim-slot-${uid}`),
  };
}

/** 本地日期 YYYY-MM-DD（结果只在当天有效，见 raccoonRestoreClaimStates）。 */
function _rcToday() {
  const d = new Date();
  const p = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

/** 写状态行：先记进 RACCOON_CLAIM_STATE（重绘后能回填），再写当前节点。
 *
 * 只记**终态**（``ok`` / ``err``）：进度类文案（「正在申请凭证」「验证通过后
 * 自动提交」）依赖同时存在的那块验证码区域，而重绘会把区域整个删掉——把它
 * 回填到新卡片上就是一句没人能兑现的承诺。终态文案独立成立，才值得记住。
 */
function _rcSetState(accountId, text, cls) {
  if (cls === 'ok' || cls === 'err') {
    RACCOON_CLAIM_STATE.set(accountId,
      {text: text || '', cls, day: _rcToday()});
  }
  const {stateEl} = _rcHandles(accountId);
  if (!stateEl) return;
  stateEl.textContent = text || '';
  stateEl.className = 'rc-claim-state' + (cls ? ' ' + cls : '');
}

/**
 * 签到页重绘之后把之前的结果写回新的状态行。由 benefits.js 的
 * ``refreshCheckinOnly()`` 在 ``renderCheckin()`` 之后调用——重绘出来的
 * 状态行是空的，不回填的话「✓ 领取成功」会随重绘一起消失。
 *
 * 两条清理规则，防止隔天/已签后把旧结果贴到新卡片上：
 * - 日期不是今天 → 丢掉（页面开着过夜时，第二天那号又能领了）；
 * - 这号已经没有状态行 → 丢掉（已签后前端不再渲染领取框，说明结果已经
 *   体现在卡片状态上了）。折叠的明细不影响：HTML 照样生成，只是外层 hidden。
 */
function raccoonRestoreClaimStates() {
  const today = _rcToday();
  for (const [accountId, st] of RACCOON_CLAIM_STATE.entries()) {
    const {stateEl} = _rcHandles(accountId);
    if (!stateEl || st.day !== today) {
      RACCOON_CLAIM_STATE.delete(accountId);
      continue;
    }
    stateEl.textContent = st.text;
    stateEl.className = 'rc-claim-state' + (st.cls ? ' ' + st.cls : '');
  }
}

/** 加载阿里云验证码 SDK（幂等）。 */
function loadRaccoonCaptchaSdk() {
  if (typeof window.initAliyunCaptcha === 'function') return Promise.resolve();
  if (RACCOON_CAPTCHA_SDK) return RACCOON_CAPTCHA_SDK;
  RACCOON_CAPTCHA_SDK = new Promise((resolve, reject) => {
    // AliyunCaptchaConfig 要在脚本执行前就位，否则 SDK 内部读不到 region/prefix
    const w = window;
    if (w.AliyunCaptchaConfig == null) {
      w.AliyunCaptchaConfig = {region: 'cn', prefix: RACCOON_CAPTCHA.prefix};
    }
    let tag = document.querySelector(`script[src="${RACCOON_CAPTCHA.sdkUrl}"]`);
    const done = () => {
      if (typeof window.initAliyunCaptcha === 'function') resolve();
      else reject(new Error('验证码 SDK 未就绪'));
    };
    if (tag) {
      // 已有人在加载：直接等它
      if (typeof window.initAliyunCaptcha === 'function') return resolve();
      tag.addEventListener('load', done, {once: true});
      tag.addEventListener('error', () => reject(new Error('验证码 SDK 加载失败')),
        {once: true});
      return;
    }
    tag = document.createElement('script');
    tag.src = RACCOON_CAPTCHA.sdkUrl;
    tag.async = true;
    tag.addEventListener('load', done, {once: true});
    tag.addEventListener('error', () => reject(new Error('验证码 SDK 加载失败')),
      {once: true});
    document.head.appendChild(tag);
  }).catch(err => {
    RACCOON_CAPTCHA_SDK = null;  // 失败允许下次重试
    throw err;
  });
  return RACCOON_CAPTCHA_SDK;
}

/** 在面板里为某个账号挂一个「验证并领取」区域。 */
function raccoonClaimBoxHtml(accountId) {
  // 元素 id 用 accountId 后缀：多账号时每个号一套，互不串。
  // accountId 里可能有 '-'，不能直接当 CSS 选择器，所以统一用 getElementById。
  const uid = accountId.replace(/[^A-Za-z0-9_-]/g, '_');
  // 状态行（成功/失败提示）与 DOM 句柄放**模块级**，不放闭包：领取成功后
  // refreshCheckinOnly() 会整块重绘卡片，旧节点被换掉，闭包里的 stateEl
  // 成了脱离了文档的孤儿——后续再写它，用户也看不到。见 _rcSetState。
  return `<div class="rc-claim" data-account="${esc(accountId)}">
    <div class="rc-claim-row">
      <button class="primary rc-claim-btn" id="rc-claim-btn-${uid}"
              data-raccoon-claim="${esc(accountId)}">验证并领取</button>
      <span class="rc-claim-state muted" id="rc-claim-state-${uid}"></span>
    </div>
    <div class="rc-claim-slot" id="rc-claim-slot-${uid}" hidden></div>
  </div>`;
}

/**
 * 「验证并领取」主流程：prepare → 渲染验证码 → 用户过滑块 → submit。
 *
 * 每一步失败都写进同一个状态行，不用 toast 刷屏（这个框就在面板上，
 * 就地展示比弹窗更容易对照）。
 */
async function raccoonClaimStart(accountId) {
  if (RACCOON_CLAIM_PENDING.has(accountId)) return;
  RACCOON_CLAIM_PENDING.add(accountId);
  // 新一轮开始：上一次的终态（成功/失败）不再成立。留着它，中途来一次
  // 30s 轮询重绘就会把旧结果贴回状态行，盖掉「正在领取…」。
  RACCOON_CLAIM_STATE.delete(accountId);
  const uid = accountId.replace(/[^A-Za-z0-9_-]/g, '_');
  const {btn, slot} = _rcHandles(accountId);
  // 所有状态写入走 _rcSetState：它同时记进模块级表，重绘后能回填
  const setState = (text, cls) => _rcSetState(accountId, text, cls);
  const restore = () => {
    if (btn) { btn.disabled = false; btn.textContent = '验证并领取'; }
    RACCOON_CLAIM_PENDING.delete(accountId);
  };
  if (btn) { btn.disabled = true; btn.textContent = '准备中…'; }
  try {
    setState('正在向小浣熊申请领取凭证…');
    const r = await api('/ui/api/checkin/raccoon/claim/start', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({account_id: accountId}),
    });
    if (btn) btn.textContent = '加载验证码…';
    await loadRaccoonCaptchaSdk();
    if (!slot) throw new Error('面板里找不到验证码容器（页面可能已重绘，请重试）');
    slot.hidden = false;
    slot.innerHTML = '';
    setState(`验证通过后自动提交（今日可领 ${r.points != null ? r.points : '—'} 分）`);

    // 每次领取用一个新容器，避免上一次失败后 SDK 实例残留、滑块样式错乱
    const container = document.createElement('div');
    container.className = 'rc-captcha-element';
    slot.appendChild(container);
    const containerId = `rc-captcha-${uid}`;
    container.id = containerId;
    const trigger = document.createElement('button');
    trigger.id = `rc-captcha-trigger-${uid}`;
    trigger.style.display = 'none';
    slot.appendChild(trigger);

    // 老实例先销毁：同一个账号反复点「验证并领取」时 SDK 不允许重复 init
    const prev = RACCOON_CAPTCHA_INSTANCES.get(accountId);
    if (prev && typeof prev.destroyCaptcha === 'function') {
      try { prev.destroyCaptcha(); } catch (e) { /* 已销毁就算了 */ }
      RACCOON_CAPTCHA_INSTANCES.delete(accountId);
    }

    // eslint-disable-next-line no-undef -- window.initAliyunCaptcha（SDK 注入）
    const inst = window.initAliyunCaptcha({
      SceneId: RACCOON_CAPTCHA.sceneId,
      prefix: RACCOON_CAPTCHA.prefix,
      mode: 'embed',
      // 必须显式给 verifyType。不传时 SDK 的 sr() 虽然会推出 "3.0"，但走的是
      // 隐式分支，参数校验只 console.error（还被它自己把字号设成 0 藏起来），
      // 结果是 init 请求 200、容器里一个子节点都没有，点了「验证并领取」毫无反应。
      // 显式 '3.0'（无感验证）才会在容器里画出「点击开始验证」并回调 captchaVerifyCallback。
      verifyType: '3.0',
      element: `#${containerId}`,
      button: `#rc-captcha-trigger-${uid}`,
      captchaVerifyCallback: async (captchaVerifyParam) => {
        // 回调里返回 {captchaResult, bizResult}：SDK 按它决定是否收起验证码。
        // bizResult 为 false 时验证码会重新展开，用户可以再试一次。
        if (!captchaVerifyParam) return {captchaResult: false, bizResult: false};
        setState('验证通过，正在领取…');
        let res;
        try {
          res = await api('/ui/api/checkin/raccoon/claim/submit', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({account_id: accountId,
                                  captcha_param: captchaVerifyParam}),
          });
        } catch (e) {
          setState(`领取失败：${e.message || '未知原因'}（可再试一次）`, 'err');
          // bizResult:false → 验证码重新展开，用户可以再拖一次
          return {captchaResult: true, bizResult: false};
        }
        // 判据是服务端按流水核过的 checked_in，不是 HTTP 200（上游会「假成功」）。
        // 没到账就别报成功——状态行如实写「已提交、还在入账」。
        const got = res.credits != null ? `+${fmtCredit(res.credits)}` : '';
        const landed = res.checked_in === true;
        setState(landed ? `✓ 领取成功${got ? ' ' + got : ''}`
                        : '领取已提交，流水稍后才看到（点「刷新」确认）',
                 landed ? 'ok' : '');
        toast(landed ? `✓ 小浣熊 ${got ? '已领取 ' + got : '领取成功'}`
                     : '小浣熊领取已提交，流水稍后才看到');
        // 重拉快照、原地重绘。服务端已作废这号的签到缓存，这里拿到的是流水
        // 核过的新状态；重绘会把验证码区域整个换掉，但状态行会由
        // raccoonRestoreClaimStates() 按 RACCOON_CLAIM_STATE 回填——
        // 「✓ 领取成功」不会随着重绘消失（以前会，用户以为没领到）。
        // 先让这次 DOM 更新落地（两帧）再重绘，否则状态行可能一次都没画出来。
        await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
        try { await refreshCheckinOnly(); } catch (e) { /* 下一轮轮询会补上 */ }
        return {captchaResult: true, bizResult: true};
      },
      onBizResultCallback: () => {},
      getInstance: () => {},
      slideStyle: {width: 320, height: 40},
      language: 'cn',
    });
    if (inst) RACCOON_CAPTCHA_INSTANCES.set(accountId, inst);
    // embed 模式下 SDK 自己把容器画出来；把按钮改成「重新验证」的语义
    if (btn) { btn.textContent = '重新验证'; btn.disabled = false; }
    RACCOON_CLAIM_PENDING.delete(accountId);
  } catch (e) {
    setState(`失败：${e.message || e}`, 'err');
    if (slot) slot.hidden = true;
    restore();
  }
}

/** 面板重绘前清掉验证码实例，避免 SDK 句柄泄漏。
 *
 * 注意**不**清 RACCOON_CLAIM_STATE：重绘后要把「✓ 领取成功」回填到新卡片上。
 * 结果的有效期由服务端签到状态兜底——账号真签上了，卡片会被重新渲染成
 * 「已签到」，而那个号已经不在 accounts 里带 claimable，框本身就不再出现。
 */
function raccoonCloseClaimBoxes() {
  for (const [accountId, inst] of RACCOON_CAPTCHA_INSTANCES.entries()) {
    if (inst && typeof inst.destroyCaptcha === 'function') {
      try { inst.destroyCaptcha(); } catch (e) { /* 已销毁 */ }
    }
    RACCOON_CAPTCHA_INSTANCES.delete(accountId);
  }
}
