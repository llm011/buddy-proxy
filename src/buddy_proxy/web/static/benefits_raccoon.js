// 商汤小浣熊（SenseTime Raccoon）额度/账号面板。
//
// 与其它多账号通道的区别（也是本面板存在的理由）：
//
// 1. **额度是积分不是 token**：每笔请求按模型倍率扣分（倍率 0 = 限免），
//    与 token 量无关。所以这里显示「每日积分（7 天有效）」与「可用积分」，
//    不显示 token 余额。
// 2. **登录方式不止「粘 token」**：小浣熊没有 OAuth 设备码流程，网页端只有
//    手机号+密码。所以导入弹窗给三条路——手机号+密码（可自动续期）、粘
//    xhx_token、复用本机桌面客户端登录态。只做粘 token 的话，多账号每月
//    都要人工换一遍。
// 3. **auto_renew 要显式标出来**：存了密码的账号 token 过期会自动重登，
//    没存的到期要人工重导。这个差别必须让用户一眼看到。

let RACCOON_ACCTS = null;   // 最近一次 accounts 快照
let RACCOON_IMPORTING = false;
// 改密是破坏性操作：请求在飞时不许关弹窗，否则重登失败时唯一的新密码会随弹窗
// 一起消失。closeModal 的临时包装同时覆盖遮罩、Escape 和页内关闭按钮。
let RACCOON_PASSWORD_PENDING = false;
let RACCOON_PASSWORD_CHANGED = false;
let RACCOON_PASSWORD_FLOW = 0;
let RACCOON_PASSWORD_ACCOUNT_ID = '';
let RACCOON_PASSWORD_CLOSE_GUARD = null;
let RACCOON_PASSWORD_PREV_CLOSE = null;

/** 单个账号在快照里的位置（按 index 对齐「小浣熊 #N」分组名）。
 *
 *  单账号时后端 label 不带「#N」前缀，组名就是「小浣熊」——此时只有恰好
 *  一个账号才认它（否则会把唯一那个号的名字安到别的组上）。
 */
function _raccoon_acct_for(idx) {
  if (!RACCOON_ACCTS || !RACCOON_ACCTS.length) return null;
  if (idx == null) return RACCOON_ACCTS.length === 1 ? RACCOON_ACCTS[0] : null;
  return RACCOON_ACCTS.find(a => a.index === idx) || null;
}

function _raccoon_manually_disabled(a) {
  return !!(a && typeof DISABLED_ACCOUNTS !== 'undefined'
    && (DISABLED_ACCOUNTS || []).includes(`raccoon:${a.id}`));
}

function _raccoon_unavailable(a) {
  return !!(a && (a.available === false || (a.cooling || []).length
    || _raccoon_manually_disabled(a)));
}

function _raccoon_acct_name(a, fallback) {
  const name = a ? (a.alias || a.name || a.id) : fallback;
  return `${_raccoon_unavailable(a) ? '❌ ' : ''}${name || fallback || ''}`;
}

function _raccoon_cooling_text(c) {
  const labels = {
    risk_control: '风控冷却',
    client_blocked: '上游限制 200109（本地冷却）',
    quota: '额度耗尽',
    rate: '频率窗口',
    account: '账号冷却',
  };
  // token 预算类：kind 形如 budget_tpm / budget_tpm_5min / budget_daily / budget_pool_1h。
  // 文案要说清三件事：哪个窗口、用了多少/上限多少、为什么上限比平时低。
  if (typeof c.kind === 'string' && c.kind.startsWith('budget_')) {
    return _raccoon_budget_text(c);
  }
  const seconds = c.seconds_left != null
    ? Number(c.seconds_left) : Number(c.minutes_left) * 60;
  let left;
  if (!Number.isFinite(seconds) || seconds <= 0) left = '剩余时间待刷新';
  else if (seconds >= 3600) left = `剩余 ${(seconds / 3600).toFixed(1)} 小时`;
  else if (seconds >= 60) left = `剩余 ${(seconds / 60).toFixed(1)} 分钟`;
  else left = `剩余 ${Math.ceil(seconds)} 秒`;
  return `${labels[c.kind] || (c.kind ? `${c.kind} 冷却` : '冷却')} · ${left}`;
}

/** token 预算停用文案。后端给的是结构化 budget（used/limit/scale/cascade/slow_start）。 */
function _raccoon_budget_text(c) {
  const b = c.budget || {};
  const winLabels = { tpm: '每分钟', tpm_5min: '每 5 分钟', daily: '今日', pool_1h: '全池每小时' };
  const win = winLabels[b.kind] || '预算';
  const fmt = n => {
    n = Number(n) || 0;
    return n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1e3 ? `${(n / 1e3).toFixed(0)}K` : String(n);
  };
  const used = (b.used && b.used[b.kind]) || 0;
  const limit = (b.limit && b.limit[b.kind]) || 0;
  let why = '';
  // 用 scale 数值区分：0.25 = 再犯号观察期（4h），0.5 = 级联减半。
  // 不再只看 slow_start/cascade 标志——后端现在有两档力度。
  const scale = Number(b.scale) || 1;
  if (b.slow_start) {
    why = scale <= 0.26 ? '（再犯号观察期，阈值 1/4）' : '（解封慢启动，阈值减半）';
  } else if (b.cascade) why = '（池内有号被封，阈值减半）';
  const seconds = Number(c.seconds_left) || 0;
  let left;
  if (!Number.isFinite(seconds) || seconds <= 0) left = '恢复时间待刷新';
  else if (seconds >= 3600) left = `剩余 ${(seconds / 3600).toFixed(1)} 小时`;
  else if (seconds >= 60) left = `剩余 ${(seconds / 60).toFixed(1)} 分钟`;
  else left = `剩余 ${Math.ceil(seconds)} 秒`;
  return `token 预算 · ${win} ${fmt(used)}/${fmt(limit)}${why} · ${left}`;
}

/** 账号副标题：手机号 / 自动续期 / 当前可用性。 */
function _raccoon_sub_html(a) {
  if (!a) return '';
  const bits = [];
  if (a.phone) bits.push(`<span class="mono">${esc(a.phone)}</span>`);
  if (a.auto_renew) {
    bits.push('<span style="color:var(--ok)">自动续期</span>');
  } else {
    bits.push('<span style="color:var(--warn)">需手动重导（无密码）</span>');
  }
  const cooling = (a.cooling || []).map(_raccoon_cooling_text);
  if (cooling.length) {
    bits.push(`<span style="color:var(--err);font-weight:600">${esc(cooling.join(' · '))}</span>`);
  } else if (a.available === false) {
    bits.push('<span style="color:var(--err);font-weight:600">暂不可用</span>');
  } else if (_raccoon_manually_disabled(a)) {
    bits.push('<span style="color:var(--warn);font-weight:600">已手动下线</span>');
  } else {
    bits.push('<span style="color:var(--ok);font-weight:600">✓ 可用</span>');
  }
  return `<div class="muted" style="font-size:11px;margin:1px 0 6px" data-raccoon-sub>` +
    bits.join(' · ') + `</div>`;
}

function _raccoon_availability_html() {
  const accts = RACCOON_ACCTS || [];
  if (!accts.length) return '';
  const blocked = accts.filter(_raccoon_unavailable).length;
  const cls = !blocked ? '' : blocked === accts.length ? ' bad' : ' warn';
  return `<span class="tag${cls}">可用 ${accts.length - blocked}/${accts.length}</span>`;
}

function _raccoon_move_btns(idx, n, id) {
  return acctMoveButtons('raccoon', idx, n, id);
}

// ---- 账号操作 ---------------------------------------------------------------

async function loadRaccoonAccounts() {
  try {
    // 同一通道在飞时复用（acctFetch）：30s 轮询 + 整页重绘叠加不再并排多发
    const r = await acctFetch('raccoon', () => api('/ui/api/raccoon/accounts'));
    if (!r.enabled) { RACCOON_ACCTS = []; return; }
    const accts = r.accounts || [];
    RACCOON_DESKTOP_OK = !!r.desktop_available;
    if (JSON.stringify(accts) === JSON.stringify(RACCOON_ACCTS)) return;
    const snapshotMissing = !RACCOON_ACCTS || !RACCOON_ACCTS.length;
    RACCOON_ACCTS = accts;
    if (!accts.length) return;
    if (snapshotMissing && !ACCT_NO_RERENDER && typeof renderRaccoonPanel === 'function') {
      // 首份快照到位：整卡重渲（账号名直出、按钮带上 id），再拉取走早退
      renderRaccoonPanel();
      syncQuotaFold();
      return;
    }
    fillRaccoonAccounts(accts);
    syncQuotaFold();
  } catch (e) {
    // 静默：账号接口抖动不清面板（额度还在），下轮 30s 自动重试
  }
}

/** 账号快照就地回填（首份快照后的回填路径）。 */
function fillRaccoonAccounts(accts) {
  if (!ACCT_NO_RERENDER && typeof renderRaccoonPanel === 'function') {
    renderRaccoonPanel();
    return;
  }
  for (const a of accts) {
    const el = (accts.length === 1)
      ? document.querySelector('#raccoon-panel .pat-pkg-name')
      : document.querySelector(`#raccoon-panel [data-raccoon-idx="${a.index}"]`);
    if (!el) continue;
    el.textContent = _raccoon_acct_name(a, a.id);
    if (el.nextElementSibling && el.nextElementSibling.hasAttribute('data-raccoon-sub')) {
      el.nextElementSibling.remove();
    }
    const sub = _raccoon_sub_html(a);
    if (sub) el.insertAdjacentHTML('afterend', sub);
  }
}

let RACCOON_DESKTOP_OK = false;

let RACCOON_MOVING = false;

/** ▲▼/置顶。卡片顺序来自额度快照（条目按顺位编「小浣熊 #N」），所以响应带回的
 *  ``quota`` 必须先进 BENEFITS 再重绘——只重绘账号快照的话画出来还是旧顺序，
 *  用户看到「toast 说调整了，位置没动」（2026-12-14 实报）。 */
async function raccoonMoveAccount(idx, delta, id, pin) {
  if (!RACCOON_ACCTS) await loadRaccoonAccounts();
  const plan = acctMovePlan(RACCOON_ACCTS, idx, delta, id, pin, RACCOON_MOVING);
  if (!plan) return;
  RACCOON_MOVING = true;
  try {
    const r = await api('/ui/api/raccoon/accounts/order', {
      method: 'POST', body: JSON.stringify({ ids: plan.ids }),
    });
    RACCOON_ACCTS = r.accounts || [];
    // 走 globalThis：测试/旧面板会在这里给 render*Panel 赋桩，直接调词法名
    // 拿到的是源码里那份，未必是当前生效的那份。
    acctApplySnapshotAndRender(r.quota, () => renderRaccoonPanel());
    const moved = (RACCOON_ACCTS || []).find(a => a.id === plan.moved) || {};
    const name = _raccoon_acct_name(moved, plan.moved);
    toast(`${name} 已移到顺位 #${plan.to}`);
  } catch (e) {
    toast('调整失败：' + e.message, 'err');
  } finally {
    RACCOON_MOVING = false;
  }
}

async function raccoonDeleteAccount(id) {
  const a = (RACCOON_ACCTS || []).find(x => x.id === id);
  const name = (a && (a.alias || a.name || a.id)) || id;
  if (!confirm(`删除账号「${name}」？\n\n这会清掉本地凭据（含已存的手机号密码）。`)) return;
  try {
    const r = await api('/ui/api/raccoon/accounts/delete', {
      method: 'POST', body: JSON.stringify({ id }),
    });
    RACCOON_ACCTS = r.accounts || [];
    renderRaccoonPanel();
    toast('账号已删除');
  } catch (e) {
    toast('删除失败：' + e.message, 'err');
  }
}

/**
 * 手动解除账号冷却。
 *
 * 后端默认**先探一次上游**再决定清不清：本地冷却只是我们自己的记账，
 * 与上游是否真解封是两件事。若上游仍判 200108/200109，清了立刻重试会让
 * 重试本身变成新的「异常调用」，等于把封禁续上。所以这里把后端的
 * still_blocked 结果如实展示，而不是假装成功。
 */
async function raccoonClearCooldown(id) {
  toast('正在探测上游状态…');
  try {
    const r = await api('/ui/api/raccoon/accounts/clear-cooldown', {
      method: 'POST', body: JSON.stringify({ id }),
    });
    RACCOON_ACCTS = r.accounts || [];
    renderRaccoonPanel();
    const blocked = r.still_blocked || [];
    if (blocked.length) {
      const st = blocked[0].state;
      const why = st === '200109'
        ? '上游判定为非官方客户端访问，限制几小时内自动解除、不支持提前恢复'
        : st === '200108'
          ? '上游账号风控（实测中位 6.5 小时）'
          : `上游状态 ${st}`;
      toast(`未解除：${why}。冷却已保留，避免重试加重封禁`, 'err', 6000);
    } else if ((r.cleared || []).length) {
      toast('已解除冷却');
    } else {
      toast('该账号当前没有冷却');
    }
  } catch (e) {
    toast('解除失败：' + e.message, 'err');
  }
}

/** 手动强制重新登录（用落盘的手机号+密码）。 */
async function raccoonRelogin(id) {
  toast('正在重新登录…');
  try {
    const r = await api('/ui/api/raccoon/accounts/relogin', {
      method: 'POST', body: JSON.stringify({ id }),
    });
    RACCOON_ACCTS = r.accounts || [];
    renderRaccoonPanel();
    toast('会话已刷新');
  } catch (e) {
    toast('重新登录失败：' + e.message, 'err');
  }
}

/* 改密码：弹窗打开即生成强随机密码，可编辑或换一个。新密码同时已加密落盘，
   网关续期不受影响；结果只在当前弹窗里展示一次，供用户另外备份。 */
function raccoonGeneratePassword() {
  // 与后端 secrets.token_urlsafe(15) 对齐：120 bit 熵，URL-safe、无 padding。
  // 密码绝不用 Math.random 降级；Web Crypto 缺失时让用户看到可重试的错误。
  const bytes = new Uint8Array(15);
  window.crypto.getRandomValues(bytes);
  let binary = '';
  for (const b of bytes) binary += String.fromCharCode(b);
  return 'Xh' + btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function _raccoonPasswordError(message) {
  const el = document.getElementById('raccoon-change-password-error');
  if (el) el.textContent = message || '';
}

function _raccoonPasswordPending(pending) {
  RACCOON_PASSWORD_PENDING = pending;
  const input = document.getElementById('raccoon-change-password-input');
  const regenerate = document.getElementById('raccoon-change-password-regenerate');
  const submit = document.getElementById('raccoon-change-password-submit');
  const cancel = document.getElementById('raccoon-change-password-cancel');
  if (input) input.disabled = pending;
  if (regenerate) regenerate.disabled = pending;
  if (submit) {
    submit.disabled = pending;
    submit.textContent = pending ? '修改中…' : '确认修改';
  }
  if (cancel) cancel.disabled = pending;
}

function _raccoonPasswordMarkChanged() {
  // 上游已确认改密、只有重登失败时，旧密码已经不能再用于改密。锁住当前
  // flow 的编辑与提交，但保留取消/关闭，让用户先复制救号密码再退出。
  RACCOON_PASSWORD_CHANGED = true;
  const input = document.getElementById('raccoon-change-password-input');
  const regenerate = document.getElementById('raccoon-change-password-regenerate');
  const submit = document.getElementById('raccoon-change-password-submit');
  if (input) input.disabled = true;
  if (regenerate) regenerate.disabled = true;
  if (submit) {
    submit.disabled = true;
    submit.textContent = '已改密';
  }
}

function _raccoonPasswordRestoreClose(flow) {
  const guard = RACCOON_PASSWORD_CLOSE_GUARD;
  // 只有当前全局仍是自己装的包装时才还原，避免覆盖其它弹窗后来的包装。
  if (guard && globalThis.closeModal === guard) {
    globalThis.closeModal = RACCOON_PASSWORD_PREV_CLOSE;
  }
  // 旧流程不能清新弹窗的守卫状态。
  if (flow === RACCOON_PASSWORD_FLOW) {
    RACCOON_PASSWORD_CLOSE_GUARD = null;
    RACCOON_PASSWORD_PREV_CLOSE = null;
  }
}

function _raccoonPasswordGuardClose(flow) {
  // 改密请求一旦发出就不可取消：遮罩、Escape、关闭按钮全部拦住。失败后包装
  // 继续保留，但放行关闭，确保用户读完救号信息后能正常退出。
  if (RACCOON_PASSWORD_PENDING && flow === RACCOON_PASSWORD_FLOW) return;
  const prevClose = RACCOON_PASSWORD_PREV_CLOSE;
  if (flow === RACCOON_PASSWORD_FLOW) {
    RACCOON_PASSWORD_FLOW++;
    const body = document.getElementById('modal-body');
    const input = document.getElementById('raccoon-change-password-input');
    if (input) input.value = '';
    if (body) body.innerHTML = '';
  }
  _raccoonPasswordRestoreClose(flow);
  if (prevClose) prevClose();
  else document.getElementById('overlay').classList.remove('show');
}

function _raccoonPasswordRegenerate(flow) {
  if (RACCOON_PASSWORD_PENDING || RACCOON_PASSWORD_CHANGED
      || flow !== RACCOON_PASSWORD_FLOW) return;
  const input = document.getElementById('raccoon-change-password-input');
  if (!input) return;
  try {
    input.value = raccoonGeneratePassword();
    _raccoonPasswordError('');
    input.focus();
    input.select();
  } catch (e) {
    _raccoonPasswordError('无法生成随机密码：' + (e.message || String(e)));
    input.focus();
  }
}

function _raccoonPasswordShowRecovery(password) {
  const box = document.getElementById('raccoon-change-password-recovery');
  if (!box) return;
  box.hidden = false;
  document.getElementById('raccoon-change-password-recovery-password').textContent = password;
}

function _raccoonPasswordRecoveryFromError(message) {
  // 后端在「上游改密成功、但重登失败」时把新密码附在错误里。此时密码可能
  // 已经改了，不能当成普通失败让用户直接重试；必须先把救号密码显式留下来。
  if (!message.includes('密码已改为新值')) return '';
  const match = message.match(/请立刻保存新密码：([\s\S]*)$/);
  return match ? match[1].trim() : '';
}

function raccoonChangePassword(id) {
  if (RACCOON_PASSWORD_PENDING) return;
  const flow = ++RACCOON_PASSWORD_FLOW;
  RACCOON_PASSWORD_CHANGED = false;
  RACCOON_PASSWORD_ACCOUNT_ID = id;
  const acct = (RACCOON_ACCTS || []).find(a => a.id === id);
  const shown = acct ? (acct.alias || acct.name || id) : id;
  document.getElementById('modal-title').textContent = `修改 ${shown} 的密码`;
  document.getElementById('modal-body').innerHTML = `
    <div style="padding:4px 0">
      <p style="margin:0 0 10px">修改上游密码后，所有旧会话都会被吊销。网关会自动用新密码重新登录并更新凭据。</p>
      <div style="display:flex;gap:6px;margin-bottom:8px">
        <input id="raccoon-change-password-input" type="password" autocomplete="off" spellcheck="false"
          placeholder="新密码（至少 8 位）" style="flex:1;min-width:0" />
        <button id="raccoon-change-password-regenerate" class="ghost"
          onclick="_raccoonPasswordRegenerate(${flow})">换一个</button>
      </div>
      <div id="raccoon-change-password-error" class="muted" role="alert"
        style="min-height:18px;font-size:12px;color:var(--err)"></div>
      <div id="raccoon-change-password-recovery" hidden
        style="margin:10px 0;padding:10px;border:1px solid var(--err);border-radius:6px">
        <div style="font-weight:600;margin-bottom:6px">上游密码可能已经修改，请先保存这个新密码</div>
        <div class="mono" id="raccoon-change-password-recovery-password"
          style="padding:8px;user-select:all;overflow-wrap:anywhere"></div>
        <button class="ghost" style="margin-top:6px"
          onclick="raccoonCopyChangedPassword('raccoon-change-password-recovery-password', this)">复制密码</button>
      </div>
    </div>`;
  setModalFoot(
    '<button class="ghost" id="raccoon-change-password-cancel" onclick="closeModal()">取消</button>' +
    `<button id="raccoon-change-password-submit" class="primary" onclick="raccoonChangePasswordSubmit()">确认修改</button>`);
  document.getElementById('overlay').classList.add('show');

  const input = document.getElementById('raccoon-change-password-input');
  input.addEventListener('keydown', ev => {
    if (ev.key === 'Enter') { ev.preventDefault(); raccoonChangePasswordSubmit(); }
  });
  _raccoonPasswordRegenerate(flow);

  const prevClose = globalThis.closeModal;
  const guard = () => _raccoonPasswordGuardClose(flow);
  RACCOON_PASSWORD_PREV_CLOSE = prevClose;
  RACCOON_PASSWORD_CLOSE_GUARD = guard;
  globalThis.closeModal = guard;
}

async function raccoonChangePasswordSubmit() {
  if (RACCOON_PASSWORD_PENDING || RACCOON_PASSWORD_CHANGED) return;
  const input = document.getElementById('raccoon-change-password-input');
  const flow = RACCOON_PASSWORD_FLOW;
  if (!input || flow !== RACCOON_PASSWORD_FLOW) return;
  const password = input.value.trim();
  if (!password) { _raccoonPasswordError('请输入新密码'); input.focus(); return; }
  if (password.length < 8) {
    _raccoonPasswordError('新密码至少 8 位（上游要求）');
    input.focus();
    return;
  }

  _raccoonPasswordError('');
  _raccoonPasswordPending(true);
  try {
    const r = await api('/ui/api/raccoon/accounts/change-password', {
      method: 'POST', body: JSON.stringify({id: RACCOON_PASSWORD_ACCOUNT_ID, new_password: password}),
    });
    if (flow !== RACCOON_PASSWORD_FLOW) return;
    const newPw = r.password_changed && r.password_changed.new_password;
    if (!newPw) throw new Error('改密返回异常：没有拿到新密码，请勿重复提交');
    _raccoonPasswordPending(false);
    // 先不还原 closeModal：结果弹窗的「我已保存」、Escape、遮罩都要经守卫
    // 清掉一次性密码 DOM，再调用原关闭函数。
    RACCOON_ACCTS = r.accounts || [];
    renderRaccoonPanel();
    document.getElementById('modal-title').textContent = '✅ 密码已修改';
    document.getElementById('modal-body').innerHTML = `
      <div style="padding:4px 0">
        <p style="margin:0 0 10px">新密码（<b>只在这里展示一次</b>，请复制保存到别处）：</p>
        <div class="mono" id="raccoon-change-password-result"
          style="font-size:16px;padding:12px;user-select:all;overflow-wrap:anywhere">${esc(newPw)}</div>
        <button class="ghost" style="margin-top:10px"
          onclick="raccoonCopyChangedPassword('raccoon-change-password-result', this)">复制密码</button>
        <p class="muted" style="font-size:12px;margin-bottom:0">网关已用新密码重登并加密保存，续期不受影响。所有旧会话已被上游吊销。</p>
      </div>`;
    setModalFoot(`<button class="primary" id="raccoon-change-password-done"
      onclick="raccoonPasswordDone(${flow})">我已保存</button>`);
  } catch (e) {
    if (flow !== RACCOON_PASSWORD_FLOW) return;
    _raccoonPasswordPending(false);
    const message = e.message || String(e);
    const recovery = _raccoonPasswordRecoveryFromError(message);
    if (message.includes('密码已改为新值')) _raccoonPasswordMarkChanged();
    _raccoonPasswordError(message);
    if (recovery) _raccoonPasswordShowRecovery(recovery);
  }
}

function raccoonPasswordDone(flow) {
  if (flow !== RACCOON_PASSWORD_FLOW) return;
  closeModal();
}

async function raccoonCopyChangedPassword(id, btn) {
  const el = document.getElementById(id);
  if (!el) return;
  const password = el.textContent || '';
  if (!password) return;
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(password);
    } else {
      // 局域网 HTTP 访问没有 Clipboard API；沿用项目现有 execCommand 回退，
      // 但不能复用 copyModelName——它会把明文密码写进 toast。
      const ta = document.createElement('textarea');
      ta.value = password;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand('copy');
      document.body.removeChild(ta);
      if (!ok) throw new Error('复制失败');
    }
    if (btn) btn.textContent = '已复制';
  } catch (e) {
    if (btn) btn.textContent = '复制失败，请手动选择';
    const range = document.createRange();
    range.selectNodeContents(el);
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
  }
}

// ---- 导入弹窗 ---------------------------------------------------------------

/** 导入账号弹窗：三条路（手机号密码 / 粘 token / 桌面端复用）。 */
function openRaccoonImport() {
  const desktopBtn = RACCOON_DESKTOP_OK
    ? `<div style="margin:10px 0;padding:10px;border:1px solid var(--line);border-radius:6px">
         <div style="font-weight:600;margin-bottom:6px">方式三：复用本机桌面客户端登录态</div>
         <div class="muted" style="font-size:11px;margin-bottom:8px">
           只读客户端保存的会话，不写入、不动它的 refresh token。</div>
         <button class="ghost" onclick="raccoonImportDesktop()">从桌面端导入</button>
       </div>` : '';
  // 全局只有 closeModal/setModalFoot（app_run_test.js），没有 openModal ——
  // 直接写骨架节点 + overlay.show，与 benefits_runninghub.js 同款做法。
  document.getElementById('modal-title').textContent = '导入小浣熊账号';
  document.getElementById('modal-body').innerHTML = `
    <div style="padding:4px 0">
      <div style="margin-bottom:12px;padding:10px;border:1px solid var(--line);border-radius:6px">
        <div style="font-weight:600;margin-bottom:6px">方式一：手机号 + 密码（推荐）</div>
        <div class="muted" style="font-size:11px;margin-bottom:8px">
          密码加密保存在本机（0600），token 过期会自动重新登录，不用一个月换一次。
          多账号就重复导入几次，每个号各自续期。</div>
        <div style="display:flex;gap:6px;margin-bottom:6px">
          <input id="raccoon-phone" placeholder="手机号" style="flex:1" />
          <input id="raccoon-pass" type="password" placeholder="密码（至少 8 位）" style="flex:1" />
        </div>
        <button class="ghost" onclick="raccoonImportPassword()">登录并保存</button>
      </div>

      <div style="margin-bottom:12px;padding:10px;border:1px solid var(--line);border-radius:6px">
        <div style="font-weight:600;margin-bottom:6px">方式二：粘贴会话 token</div>
        <div class="muted" style="font-size:11px;margin-bottom:8px">
          浏览器打开 xiaohuanxiong.com 登录 → DevTools → Application → Cookies →
          复制 <span class="mono">xhx_token</span> 的值。约 30 天到期，
          没有密码时到期需重新粘贴。</div>
        <textarea id="raccoon-session" rows="4" placeholder="xhx_token 的值（也接受整段 cookie 或 {&quot;access_token&quot;: &quot;...&quot;}）"
          style="width:100%;box-sizing:border-box;font-family:monospace;font-size:11px"></textarea>
        <button class="ghost" style="margin-top:6px" onclick="raccoonImportSession()">导入</button>
      </div>
      ${desktopBtn}
    </div>`;
  setModalFoot('');  // 弹窗内容自带按钮，底部只留「关闭」
  document.getElementById('overlay').classList.add('show');
}

function _raccoonImportDone(r) {
  RACCOON_ACCTS = r.accounts || [];
  const who = (r.imported && (r.imported.name || r.imported.id)) || '账号';
  closeModal();
  renderRaccoonPanel();
  toast(`已导入：${who}`);
}

async function raccoonImportPassword() {
  const phone = (document.getElementById('raccoon-phone').value || '').trim();
  const password = document.getElementById('raccoon-pass').value || '';
  if (!phone || !password) { toast('请填手机号与密码', 'err'); return; }
  if (password.length < 8) { toast('密码至少 8 位（上游要求）', 'err'); return; }
  try {
    const r = await api('/ui/api/raccoon/accounts/import', {
      method: 'POST', body: JSON.stringify({ phone, password }),
    });
    _raccoonImportDone(r);
  } catch (e) {
    toast('登录失败：' + e.message, 'err');
  }
}

async function raccoonImportSession() {
  const session = (document.getElementById('raccoon-session').value || '').trim();
  if (!session) { toast('请粘贴 token', 'err'); return; }
  try {
    const r = await api('/ui/api/raccoon/accounts/import', {
      method: 'POST', body: JSON.stringify({ session }),
    });
    _raccoonImportDone(r);
  } catch (e) {
    toast('导入失败：' + e.message, 'err');
  }
}

async function raccoonImportDesktop() {
  try {
    const r = await api('/ui/api/raccoon/accounts/import', {
      method: 'POST', body: JSON.stringify({ from_desktop: true }),
    });
    _raccoonImportDone(r);
  } catch (e) {
    toast('导入失败：' + e.message, 'err');
  }
}

// ---- 面板渲染 ---------------------------------------------------------------

function renderRaccoonPanel() {
  const panel = document.getElementById('raccoon-panel');
  if (!panel) return;
  const provider = (BENEFITS.providers || []).find(p => p.id === 'raccoon' && !p.disabled);
  if (!provider) { panel.innerHTML = ''; return; }

  // 额度条目按「小浣熊 #N」分组（多账号带前缀，单账号不带 → 归到「小浣熊」）。
  //
  // 判据只看 ``query_failed``，**不能**照抄 kimi/antigravity 的
  // ``percent == null && used == null``：本通道刻意不编上限（上游只给剩余量），
  // 所以正常条目的 percent/used 天然都是 null。照抄会把所有资源包误判成
  // 「静态说明条」，于是账号卡里一条明细都没有、全部横贯全宽地摊在外面
  // ——2026-11-23 用户实报「还是不对呀，你要复用我多账号的逻辑」。
  const groups = new Map();
  const notices = [];
  // 账号快照先铺空组：额度查询失败/正在风控的账号也必须留下卡片，否则它们
  // 恰好没有 quota item 时会从面板消失，用户也就看不到名字前的 ❌ 与剩余时长。
  const acctCount = (RACCOON_ACCTS || []).length;
  for (const a of RACCOON_ACCTS || []) {
    const grp = acctCount > 1 ? `小浣熊 #${a.index}` : '小浣熊';
    if (!groups.has(grp)) groups.set(grp, []);
  }
  for (const it of (provider.quota && provider.quota.supported ? provider.quota.items : []) || []) {
    if (it.query_failed) { notices.push(it); continue; }
    const cut = it.label.indexOf(' · ');
    const grp = cut >= 0 ? it.label.slice(0, cut) : '小浣熊';
    const sub = cut >= 0 ? it.label.slice(cut + 3) : it.label;
    if (!groups.has(grp)) groups.set(grp, []);
    groups.get(grp).push(Object.assign({}, it, { label: sub }));
  }

  const n = Math.max(...[...groups.keys()]
    .map(g => g.match(/^小浣熊 #(\d+)$/)).filter(Boolean).map(mm => Number(mm[1])), 1);

  const quotaHtml = [...groups.entries()].map(([grp, its]) => {
    const m = grp.match(/^小浣熊 #(\d+)$/);
    const idx = m ? Number(m[1]) : null;
    const acct = _raccoon_acct_for(idx);
    const moveBtns = (m && n > 1) ? _raccoon_move_btns(idx, n, acct && acct.id) : '';
    const delBtn = acct
      ? `<button class="ghost danger" title="删除该账号（清掉本地凭据）" ` +
        `onclick="raccoonDeleteAccount('${acct.id}')">✕</button>` : '';
    const renameBtn = acctRenameButton('raccoon', acct);
    // 「解除冷却」只在该账号确实处于冷却时出现——健康号上没有这个按钮，
    // 避免用户好奇点它而触发一次无谓的上游探测请求。
    const coolingNow = acct && (acct.cooling || []).length;
    const clearBtn = coolingNow && !acct.cooling.some(c => c.kind === 'client_blocked')
      ? `<button class="ghost" title="先探测上游是否真的解封；仍被封则保留冷却" ` +
        `onclick="raccoonClearCooldown('${acct.id}')">解除冷却</button>` : '';
    // 手动续期按钮：只在「有密码」时给——没密码时点了也只会失败
    const renewBtn = (acct && acct.auto_renew)
      ? `<button class="ghost" title="用已保存的手机号密码重新登录，刷新会话" ` +
        `onclick="raccoonRelogin('${acct.id}')">↻登录</button>` : '';
    // 改密码：同样只有有密码的号才有意义（要用旧密码验证）
    const pwBtn = (acct && acct.auto_renew)
      ? `<button class="ghost" title="修改上游密码；自动生成强随机密码，可编辑或换一个。改完自动重登，新密码只展示一次" ` +
        `onclick="raccoonChangePassword('${acct.id}')">改密码</button>` : '';
    // 官方消耗明细：/points/v2/bills?type=expense，流水不带模型名，看事件/客户端
    const logsBtn = acct
      ? `<button class="ghost" title="查看该账号的官方积分消耗流水（最近 30 天）" ` +
        `onclick="openUsageLogs('raccoon','${acct.id}')">📜 明细</button>` : '';
    const rowBtns = acctToolbar('raccoon', {acct, buttons: `${renameBtn}${renewBtn}${pwBtn}${clearBtn}${moveBtns}` +
      `${acctDisableButton('raccoon', acct)}${logsBtn}${delBtn}`});
    const headSum = quotaHeadSum({ items: its });
    return `
    <div class="pat-pkg"${acct ? ` data-raccoon-available="${!_raccoon_unavailable(acct)}"` : ''}>
      <span class="pat-pkg-name"${m ? ` data-raccoon-idx="${idx}"` : ''}>${esc(_raccoon_acct_name(acct, grp))}</span>
      ${_raccoon_sub_html(acct)}
      ${headSum ? `<div style="display:flex;align-items:center;margin:0 0 6px">${headSum}</div>` : ''}
      ${quotaItemsHtml(its, 'raccoon:' + grp)}
      ${rowBtns}
    </div>`;
  }).join('');

  const noticeHtml = notices.map(quotaItemHtml).join('');
  const multi = n > 1;
  // 有账号卡时强制默认展开：全部额度查询失败会被公共折叠器判成「无剩余额度」，
  // 但此时用户最需要看到的恰恰是哪些号被风控、还要等多久。
  const fold = quotaProviderFold(groups.size ? null
    : (notices.length ? provider.quota.items || [] : 'empty'), 'raccoon');

  panel.innerHTML = `
    <div class="chart-card" style="margin-top:14px">
      <div class="pat-head" role="button" tabindex="0" onclick="quotaProviderHeaderClick(event, this)" onkeydown="quotaProviderHeaderKey(event, this)">
        <span class="name">商汤小浣熊</span>
        <span class="tag">${multi ? '多账号 · 自动切换' : 'SenseTime Raccoon'}</span>${_raccoon_availability_html()}${fold.badge}
        <span class="pat-head-mid">${quotaAccountTotal(groups)}
          <span class="muted" style="font-size:11px">积分制：按模型倍率扣分，倍率 0 = 限免</span>
        </span>
        <span class="pat-head-actions">${providerLoadBalanceToggle('raccoon', multi)}
          <span class="provider-quota-icons">${quotaHeaderIconButton('import', {
            label: '导入 Raccoon 账号',
            tip: '导入账号：手机号+密码（可自动续期）/ 粘 token / 桌面端复用',
            onclick: 'openRaccoonImport()',
          })}${providerRefreshButton('raccoon')}${fold.toggle}</span>
        </span>
      </div>
      ${fold.bodyStart}${noticeHtml ? `<div style="margin:6px 0">${noticeHtml}</div>` : ''}${groups.size ? `<div class="pat-quota-grid">${quotaHtml}</div>`
        : '<div class="empty" style="padding:12px 0">暂无账号额度数据</div>'}${fold.bodyEnd}
    </div>`;
  if (typeof mountProviderToggles === 'function') mountProviderToggles(panel);
  loadRaccoonAccounts();
}
