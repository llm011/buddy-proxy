// 额度条目的标题汇总、单条 HTML 与折叠（PAT 面板与额度列表共用）。
//
// 不能一律把 items 加起来——各家 items 的语义不同：
// - Qoder：订阅额度 + 加油包 + 专属积分是**并存的三份额度**，加起来才是账号
//   总量（上游自己的 totalUsagePercentage 就是这么算的）。只取第一条会显示
//   剩 1621/2000，而实际还有 100 + 1030 没算进去。
// - Trae：``总额度`` 已经是账号总量，下面的权益包只是它的**明细**（且
//   used/total 为空），加起来就是重复计算。
// - ZCode / MiMo：各条是不同口径（5 小时窗口 vs 月窗口；百分比 vs 天数），
//   量纲都不同，相加没有意义。
//
// 所以由后端用 ``sum_items: true`` 显式声明「这些条目可以合计」，前端只认
// 这个标记，不靠猜——靠猜的话，下一个新通道就会被默默算错。
//
// quotaSumOf / quotaHeadSumHtml 拆成纯函数（不碰 DOM）：「单个资源包合计」与
// 「跨账号合计」（quotaAccountTotal）共用同一套「哪些条目算数」的判断——量纲
// 口径只准有一处定义，否则两处迟早分叉，标题行的数就跟子卡对不上。
function quotaHeadSum(q) {
  return quotaHeadSumHtml(quotaSumOf(q.items || [], !!q.sum_items));
}

// 到期日「MM-DD」，**不在今年的补上年份**（``2027-10-27``）。
//
// 到期是绝对时点，省掉年份就会与同月日的往年/明年撞形：用户看到资源包写
// 「10/27 到期」时今天是 11-05，会直接当成已过期，而它实际是明年才到期
// （CodeBuddy 的裂变包里有有效期一年的条目，正是这么撞上的）。
//
// 重置时间（``fmtReset``）**保持只显示月日**：它是按周期滚动的相对时点，
// 同一个「10-30 重置」月月复用，补年份反而噪声。
//
// 不直接复用 ``benefits.js`` 的 ``fmtExpireDate``：本文件先于它加载
// （index.html 里 benefits_quota.js 在 benefits.js 之前），运行时函数虽然
// 存在、但跨文件依赖加载顺序太脆，两处各留一份小函数更稳。
function fmtExpireMmdd(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  const md = `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  return d.getFullYear() === new Date().getFullYear() ? md : `${d.getFullYear()}-${md}`;
}

// 一组条目 → 「本组合计」的原始数值。抽出来是因为跨账号合计要的是**数**而
// 不是 HTML，但「怎么取」必须与标题行完全一致。
//
// - sumItems 为真：所有有数的条目相加，返回 ``{rem, total, n}``（n=参与条数）
// - 为假：只取第一条有数的条目（Trae 的「总额度」就是这样拿到手的）
// - 一条可用的都没有：返回 ``null``，调用方据此不渲染（否则「剩 0 / 0」）
//
// 只认「能当数字用」的值。两道剔除各有来由：
// - null / '' / 布尔：``Number(null)`` 和 ``Number('')`` 都是 0，不收的话
//   会把「没有数据」当 0 求进合计；``Number(true)`` 是 1，更不能要。
// - 收不进数字的字符串：那是**说明条**不是额度——``trae.pat.quota.
//   _failure_notice`` 的 remaining 发的是「2/9 个账号本轮未取到新数据」
//   这类文案，``quotaItemHtml`` 也正是按 ``typeof === 'string'`` 认它的。
//   不加这道判断，说明条会被当数字求和，标题行渲染成「剩 NaN / NaN」，
//   比不显示还糟。
// 注意**数字字符串（"2000"）要照收**：上游给 zcode 的 unit/number 就发过
// 字符串，额度字段同样可能这么来，直接拿 Number.isFinite 会把它误杀。
function quotaSumOf(items, sumItems) {
  const num = v => v !== null && v !== '' && typeof v !== 'boolean'
                && Number.isFinite(Number(v));
  // 重置券（unit=reset_credit）是**张数说明**不是额度水位：后端给的
  // reset_credits 张数会被 num() 当成数字收进来（title 也明说「仅显示、不计入
  // 合计」）。谁第一个撞上就能整组算错——Codex 多账号时，只有券的账号会顶掉
  // 真正那张窗口的合计。
  const usable = items.filter(it =>
    !(it.unit === 'reset_credit' || it.reset_credit === true)
    && num(it.remaining) && num(it.total));
  if (!usable.length) return null;
  if (sumItems) {
    return {
      rem: usable.reduce((a, it) => a + Number(it.remaining), 0),
      total: usable.reduce((a, it) => a + Number(it.total), 0),
      n: usable.length,
    };
  }
  return {rem: Number(usable[0].remaining), total: Number(usable[0].total), n: 1};
}

// quotaSumOf 的结果 → 标题行「剩 X / Y · 已用 N%」chip。
// 输出与拆分之前逐字节一致（tests/test_quota_headline_ui.py 在盯）。
function quotaHeadSumHtml(sum) {
  if (!sum) return '';
  if (sum.n > 1) {
    const label = `${sum.n} 项合计`;
    const used = sum.total > 0 ? ` · 已用 ${Math.round((1 - sum.rem / sum.total) * 100)}%` : '';
    return `<span class="mono" style="margin-left:auto" title="${esc(label)}">
      <span style="color:var(--ok);font-weight:600">剩 ${fmtNum(sum.rem)}</span>
      <span class="muted">/ ${fmtNum(sum.total)}${used}</span>
      <span class="muted" style="font-size:11px"> · ${esc(label)}</span></span>`;
  }
  // 单条：**列表顺序就是语义**——各家自己决定先展示哪一档（ZCode 是「窗口由
  // 小到大」，5 小时档在前；Trae 是总额度在前），前端不再自作主张挑「最紧的」。
  // 「已用 N%」放在总量后面（用户 2026-10-03：参考明细行的写法）——这是单条
  // 自己的比例，永远成立。
  const hUsed = sum.total > 0 ? ` · 已用 ${Math.round((1 - sum.rem / sum.total) * 100)}%` : '';
  return `<span class="mono" style="margin-left:auto">
      <span style="color:var(--ok);font-weight:600">剩 ${fmtNum(sum.rem)}</span>
      <span class="muted">/ ${fmtNum(sum.total)}${hUsed}</span></span>`;
}

// 「剩 N」的统一渲染：数字用**成功色**高亮加粗。
//
// 用户 2026-11-11 要求：所有通道的剩余量都要像 zcode 那样绿色高亮。之前这里
// 用 `color:var(--text)`（普通正文色），和「/ 总量 · 已用 N%」的次要信息混在
// 一起，一眼看不出哪个是重点。
//
// 颜色按水位分档，与进度条同语义：>15% 绿、≤15% 黄、≤0 红。没有分母的通道
// （DeepSeek 钱包、qwenpc 个人版）拿不到占比，一律按绿色处理——它们只有绝对
// 量，没水位可言，不该因为「无法判断」就退回灰字。
function remainSpan(text, pct) {
  let color = 'var(--ok)';
  if (typeof pct === 'number' && Number.isFinite(pct)) {
    color = pct >= 85 ? 'var(--err)' : pct >= 60 ? 'var(--warn)' : 'var(--ok)';
  }
  return `<span style="color:${color};font-weight:600">剩 ${text}</span>`;
}

function quotaItemHtml(it) {
  let pct = it.percent;
  if (pct == null && it.used != null && it.total) pct = Math.round(it.used / it.total * 100);
  const hasBar = pct != null;
  pct = Math.max(0, Math.min(100, Number(pct) || 0));
  const color = pct >= 85 ? 'var(--err)' : pct >= 60 ? 'var(--warn)' : 'var(--ok)';
  const percentOnly = it.unit === 'percent' && hasBar;
  let rem = it.remaining;
  if (rem == null && it.used != null && it.total != null) rem = it.total - it.used;
  // Codex /wham/usage 只给已用百分比，不给绝对 used/total；这种形状仍然有完整
  // 水位语义。缺 remaining 时可由 100-pct 推出，不能显示「已用未知」。
  if (rem == null && percentOnly) rem = 100 - pct;
  // 只有「分子分母都拿到」才算有绝对量：只见 total 时（例如额度网关只回包容量、
  // 还没回用量）下面的 ``percent`` 实际是 0，报出来就是「剩 300 / 300 · 已用
  // 0%」这种把未知当零的假象。百分比窗口是例外，它不需要绝对分母。
  const hasNums = rem != null;
  const hasVolume = hasNums && it.total != null;
  // 预付费余额（unit=currency，如 DeepSeek 官方）：上游给的是「还能花多少钱」，
  // 没有总量分母，所以既不是百分比水位、也没有「已用 N%」可算。单独一条分支，
  // 免得掉进下面「剩 X · 已用未知」——那句话在这种形态下是误导（用户会以为
  // 少了一个分母，实际是本来就没有）。
  //
  // 必须要求**真是数字**：余额取不到时后端发的是字符串说明文案（「余额未知」），
  // 而 hasNums 只判 ``rem != null``，字符串会照过——不卡这一道，说明条会被
  // 塞进数字位、渲染成大字「余额未知（USD） 可用」（与 quotaHeadSum 剔除
  // 字符串说明条是同一条来由）。
  const currencyOnly = it.unit === 'currency' && hasNums
    && typeof rem !== 'boolean' && rem !== '' && Number.isFinite(Number(rem));
  const fmtReset = it.reset_ts ? new Date(it.reset_ts * 1000).toLocaleString('zh-CN', {month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit'}) : '';
  // 已过重置时刻的 standard 池：后端不再给用量（那份快照是撞码时采集的，必然接近
  // 满额，池重置后不会有新数据来覆盖），这里明确说明「待下一次撞码确认」，
  // 免得看起来像池没被重置或卡在 100%。
  const pending = !hasNums && it.reset_pending;
  // reset_note：说明「这个时间点到底是什么」，拼进 title。
  //
  // 但周期不能**只**放在 title 里。2026-11-25 用户反馈「antigravity 应该有周额度
  // 吧？界面上没看到」——其实一直在：Claude/GPT 组就是周额度，只是被标成了
  // 「5 小时窗口刷新点」，而那句话又藏在鼠标悬停才出现的 title 里。用户看着
  // 「剩 1.9% · 11-26 03:30 重置」完全不知道这是周池、要等一天才回满。
  // 所以后端给出 ``window`` 时，周期直接做成正文里的一个小标签，一眼可见；
  // 细节仍在 title。
  const resetNote = typeof it.reset_note === 'string' && it.reset_note ? `（${esc(it.reset_note)}）` : '';
  // 周期标签有**三档写法**（全称 / 单字 / 色点），由 CSS 容器查询按 .qhead 的
  // 实际宽度切换（阈值与实测表都在 style.css 的 `.wtag` 注释里）。
  //
  // 为什么要分档：全称标签把「不截断所需宽度」抬高了 51~61px（真实 CSS 下实测：
  // Claude 条目 459→510px、Gemini 414→475px），而 .grid2 两栏每栏内容宽约
  // 528px——改前两种条目都宽裕，改后 Claude 那条会截断、重置时间被省略号吃掉。
  // 这正是 style.css 里 2026-11-01「tag 把 ⇄/8 挤成两行」那条注释警告的事。
  // 最终方案（色点档绝对定位、不占流内宽度）经 headless Chrome 逐像素验证：
  // 在 400~1100px 全范围内，带标签与改动前**零格变差**。
  // 用容器查询而非视口：窄窗口单栏和宽窗口两栏的可用宽度差一倍，按视口猜必错一边。
  const WIN_LABEL = {
    weekly: { long: '周额度', short: '周' },
    rolling_5h: { long: '5 小时窗', short: '5h' },
  };
  // 官方 agy usage 保留自己的窗口键，展示时与其它通道的 5 小时窗共用标签。
  const winKey = it.window === '5h' ? 'rolling_5h' : it.window;
  const win = typeof winKey === 'string' && Object.prototype.hasOwnProperty.call(WIN_LABEL, winKey)
    ? WIN_LABEL[winKey] : undefined;
  const winTag = win
    ? `<span class="tag wtag${winKey === 'weekly' ? ' warn' : ''}" title="额度周期：${esc(it.reset_note || (it.window === '5h' ? win.long : winKey))}">` +
      `<span class="wtag-long">${win.long}</span><span class="wtag-short">${win.short}</span>` +
      `<span class="wtag-dot" aria-label="${esc(win.long)}"></span></span>`
    : '';
  const reset = fmtReset && !pending
    ? (resetNote ? `<span title="${resetNote}"> · ${fmtReset} 重置</span>`
                 : ` · ${fmtReset} 重置`)
    : '';
  // 到期时间（expire_ts）与重置时间是两回事：到期是这份权益作废、不再回来，
  // 重置是周期回满。早先 Qoder 的 expiresAt 被塞进 reset_ts，界面上显示成
  // 「10-30 重置」——用户以为到期日没被记录。这里分开渲染，措辞也分开。
  const fmtExpire = fmtExpireMmdd(it.expire_ts);
  const expire = fmtExpire ? ` · ${fmtExpire} 到期` : '';
  // 查询失败说明条：后端给出 remaining 文案 + unreachable/query_failed 标记，
  // 用警告色区分于正常额度，并说明「是网络问题、已缓存、无需反复刷新」——
  // 以前这种情况页面只是转圈没有任何解释，用户不知道卡在哪。
  const noticeText = (!hasNums && !pending && typeof it.remaining === 'string') ? it.remaining : '';
  // 三类说明条分开配色：unreachable=红（网关不可达）、query_failed=黄（账号
  // 取不到额度，要动手查/删号）、query_empty=灰（账号是好的，只是 Free 层没
  // 分桶额度——不该当告警，否则用户会以为通道坏了）
  const notice = it.unreachable === true || it.query_failed === true || it.query_empty === true;
  const noticeColor = it.unreachable ? 'var(--err)'
    : (it.query_failed ? 'var(--warn)' : 'var(--muted)');
  const nums = currencyOnly
    ? `<span class="mono"><span style="color:var(--ok);font-weight:600">${fmtNum(rem)}</span> <span class="muted">可用</span></span>`
    : (hasNums
    ? (percentOnly
        ? `<span class="mono">${remainSpan(`${fmtNum(rem)}%`, pct)} · 已用 ${pct}%</span>`
        : (hasVolume
            ? `<span class="mono">${remainSpan(fmtNum(rem), pct)} / ${fmtNum(it.total)} · 已用 ${pct}%</span>`
            : `<span class="mono">${remainSpan(fmtNum(rem), hasVolume ? pct : null)} · 已用未知</span>`))
    : (pending
        ? `<span class="mono muted" title="standard 池无主动查询接口，用量仅在账号撞 4031 时被动采集；重置后成功请求不带账单事件，故用量待下次撞码确认">已于 ${fmtReset || '—'} 重置 · 用量待确认</span>`
        : (notice
            ? `<span class="mono" style="color:${noticeColor}">${esc(noticeText)}</span>`
            : (it.total != null
                // 总额已知、用量未知（如海外 Trae 的次数制：上游不给已用
                // 次数）——明说「剩 — / N · 已用未知」，别兜底成空 span
                //（那行只剩 label + 到期日，看不出是没用量还是没渲染出来）
                ? `<span class="mono"><span style="color:var(--muted)">剩 —</span> / ${fmtNum(it.total)} · 已用未知</span>`
                : '<span class="mono"></span>'))));
  // 用量为 0 时留空条（不画那撮绿点，避免「0% 却有进度」的观感）；
  // >0 时至少给 2% 让细条可见
  const bar = (hasVolume || percentOnly) && hasBar ? `<div class="qbar"><div style="width:${pct > 0 ? Math.max(2, pct) : 0}%;background:${color}"></div></div>` : '';
  // note：后端的解释性附注（如 antigravity 的「组内包含哪些模型 / 满额含义」）。
  // 以前只挂 label 的 title，但面板是窄卡、悬停提示基本看不到——用户实际反馈
  // 「额度都是 0、看不明白」就是没看到这层解释。改为正文一行小号 muted 展示：
  // 塞进 label 会把日期和数字挤折行，单独一行则不影响标题行布局。
  const note = typeof it.note === 'string' && it.note ? String(it.note) : '';
  const noteHtml = note
    ? `<div class="muted" style="font-size:11px;line-height:1.45;margin:2px 0 0">${esc(note)}</div>`
    : '';
  return `<div class="qitem"><div class="qhead">` +
    `<span class="qlabel">${winTag}${esc(it.label)}${expire}${reset}</span>` +
    `${nums}</div>${bar}${noteHtml}</div>`;
}

// ---- 额度条目分组：只铺没消耗完的 + 限高折叠 ----
//
// 为什么必须收：Trae 一次返回 28 条，其中 12 条签到奖励各自独立、且大多已
// 花光，全铺出来一屏都是「200/200 · 已用 0%」的重复行，真正还有余额的几条
// 反而被淹掉。所以默认只显示还有剩余的，已用完的收进底部那一块；条数再多，
// 整块超过最大高度就裁一刀（点按钮展开）。三处渲染（主列表 / PAT / antigravity）
// 共用这一套，免得只有 trae 变好看、别的通道还是老样子。
//
// 展开状态存在 QUOTA_FOLD 而不是 DOM 上：整页每 30s 重建一次 innerHTML，
// 状态挂 DOM 里会被下一轮刷掉——用户刚点开，30 秒后自己收回去。
const QUOTA_FOLD = { open: {} };
// 注：「点排序后小浣熊卡片默认全展开」（用户 2026-12-06）的修法是 CSS 侧的
// `.qbody[data-qfold]:not(.open)`——首帧就按收起绘制，等 syncQuotaFold 量过
// 真实高度再加 .open，中间态不会被画出来。所以这里不需要额外的「已校准」
// 全局状态。

// 条目是否「已用完」。只认余量明确 ≤0 的（含 "0" 这类数字字符串，上游发字符串
// 是常事）。拿不到余量的一律不算：null / 说明条文案（"2/9 个账号查询失败"）/
// reset_pending 的「用量待确认」都是**未知**，不是「没花」——按用完收起来，
// 正好会把最该看见的那条藏掉。
function quotaSpent(it) {
  const r = quotaRemaining(it);
  return r != null && r <= 0;
}

// 数值余量的唯一判读口径：null / 说明文字 / 空串都不是 0；百分比窗口可由
// 100-percent 推出。非法 total/used 只阻止从 total-used 反推，不允许经
// Number(null) 伪装成有数据；但后端显式发来 {used: null, total: null} 搭配
// 有效 remaining / percent 时（Codex/Antigravity/Copilot 等无绝对总量通道），
// 不能反手把有效余量抹成 null（否则「剩 91%」会整卡挂出「无剩余额度」）。
function quotaRemaining(it) {
  const numeric = v => v != null && v !== '' && typeof v !== 'boolean' && Number.isFinite(Number(v));
  let r = numeric(it.remaining) ? Number(it.remaining) : null;
  if (r == null && numeric(it.used) && numeric(it.total)) r = Number(it.total) - Number(it.used);
  if (r == null && it.unit === 'percent' && numeric(it.percent)) r = 100 - Number(it.percent);
  return r;
}

// ---- provider 级折叠：所有通道均可收起/展开 + localStorage 持久化 ----
// 与条目层 QUOTA_FOLD 完全独立。
//
// 默认状态规则（未显式切换过时）：
// 1. **有可用额度** → 默认展开；
// 2. **全部耗尽 / 压根没有额度明细**（items === 'empty' 或每条可量化的剩余 ≤ 0，
//    重置券与说明条不计）→ 默认收起，标题行留「无剩余额度 / 无额度数据」徽标；
// 3. **用户点过「收起 / 展开」** → 记进 localStorage（key: `bp-quota-fold`，格式
//    `{ [providerKey]: boolean }`），无论当前有无余额都在刷新页面 & 30s 轮询重绘后
//    按用户选择恢复；只在点击展开且原本被折叠的内容暴露出来时顺手校准内部高度。
const _PROVIDER_FOLD_STORAGE_KEY = 'bp-quota-fold';
const PROVIDER_QUOTA_FOLD = { open: {} };

function _loadProviderFoldState() {
  try {
    if (typeof localStorage === 'undefined' || !localStorage) return {};
    const raw = JSON.parse(localStorage.getItem(_PROVIDER_FOLD_STORAGE_KEY) || '{}');
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return {};
    const out = {};
    for (const [k, v] of Object.entries(raw)) {
      if (typeof v === 'boolean') out[k] = v;
    }
    return out;
  } catch (e) {
    return {};
  }
}

function _persistProviderFoldState() {
  try {
    if (typeof localStorage === 'undefined' || !localStorage) return;
    localStorage.setItem(_PROVIDER_FOLD_STORAGE_KEY, JSON.stringify(PROVIDER_QUOTA_FOLD.open));
  } catch (e) {}
}

function quotaProviderExhausted(items) {
  for (const it of items || []) {
    if (it.unit === 'reset_credit' || it.reset_credit === true) continue;
    const remaining = quotaRemaining(it);
    if (remaining == null) continue;   // 说明条 / 未知：不参与耗尽判定
    if (remaining > 0) return false;
  }
  // 没有任何一条可量化的剩余 > 0：全部耗尽，或压根没有额度明细
  return true;
}

// 普通卡和专属卡共用的外层折叠：每个通道卡片都带收起/展开开关，并记忆用户选择
// （刷新页面后从 localStorage 恢复）。未保存过偏好时按余额决定默认态：有余额
// 默认展开，耗尽/空态默认收起。
// items 传 'empty' 表示「面板压根画不出带额度的行」；传入 null/非数组（如待命引导）
// 保持非耗尽判定，但仍提供折叠开关让用户能自己收起整块面板。
function quotaProviderFold(items, key) {
  if (!PROVIDER_QUOTA_FOLD._loaded) {
    PROVIDER_QUOTA_FOLD._loaded = true;
    Object.assign(PROVIDER_QUOTA_FOLD.open, _loadProviderFoldState());
  }
  const exhausted = items === 'empty' || (Array.isArray(items) && quotaProviderExhausted(items));
  const empty = items === 'empty';
  const overridden = Object.prototype.hasOwnProperty.call(PROVIDER_QUOTA_FOLD.open, key);
  const open = overridden ? !!PROVIDER_QUOTA_FOLD.open[key] : !exhausted;
  const id = 'provider-quota-' + key.replace(/[^A-Za-z0-9_-]/g, (m, i) =>
    '-' + key.charCodeAt(i).toString(16) + '-');
  return {
    exhausted,
    open,
    badge: exhausted ? '<span class="tag ' + (empty ? '' : 'bad') + '">'
      + (empty ? '无额度数据' : '无剩余额度') + '</span>' : '',
    // 右侧小三角只是状态指示（非按钮）：展开朝下、折叠转 -90° 朝右；
    // 整行标题可点击（quotaProviderHeaderClick），所以这里不再挂 onclick。
    // 用 data-tip 让非 button 元素也走全局 #bp-tooltip（app.js 只自动迁移 button[title]）。
    toggle: `<span class="provider-quota-toggle" data-provider-fold="${esc(key)}" ` +
      `aria-expanded="${open}" aria-controls="${esc(id)}" aria-label="${open ? '收起' : '展开'}面板" ` +
      `data-tip="${open ? '收起' : '展开'}面板">` +
      `<span class="chev" aria-hidden="true">▾</span></span>`,
    bodyStart: `<div class="provider-quota-body" id="${esc(id)}"${open ? '' : ' hidden'}>`,
    bodyEnd: '</div>',
  };
}

// 点击额度卡标题行任意非交互区域 → 折叠/展开该通道（右侧小三角只显示状态）。
// 标题行里还有刷新 ↻、导入、负载均衡 / 会话轮转开关、重置券等按钮和标签，
// 点到这些交互元素时直接放行给它们自己，不能顺带把整块面板折起来。
function quotaProviderHeaderClick(ev, head) {
  const target = ev && ev.target;
  if (!target || !head) return;
  // 标题行自己带 onclick，也会被选择器命中；只让真正的子控件处理自己的点击。
  let hit = typeof target.closest === 'function'
    ? target.closest('button, a, input, select, textarea, label, [onclick]')
    : null;
  if (hit === head) hit = null;
  if (hit) return;
  // 小三角是个 span，键盘 Enter/Space 也能切换（标题行 tabindex="0"）。
  const toggle = typeof head.querySelector === 'function'
    ? head.querySelector('.provider-quota-toggle[data-provider-fold]')
    : null;
  if (toggle) quotaProviderToggle(toggle);
}

// 标题行键盘操作：Enter / Space 等同点一下标题行（角色是 role="button"）。
function quotaProviderHeaderKey(ev, head) {
  // 子控件冒泡的键盘事件必须保留默认行为，否则空格不会切换开关，Enter 也不会点击导入。
  if (!ev || ev.target !== head || (ev.key !== 'Enter' && ev.key !== ' ' && ev.key !== 'Spacebar')) return;
  if (typeof ev.preventDefault === 'function') ev.preventDefault();
  quotaProviderHeaderClick(ev, head);
}

function quotaProviderToggle(btn) {
  if (!PROVIDER_QUOTA_FOLD._loaded) {
    PROVIDER_QUOTA_FOLD._loaded = true;
    Object.assign(PROVIDER_QUOTA_FOLD.open, _loadProviderFoldState());
  }
  const key = btn.dataset.providerFold;
  const open = btn.getAttribute('aria-expanded') !== 'true';
  PROVIDER_QUOTA_FOLD.open[key] = open;
  _persistProviderFoldState();
  const body = document.getElementById(btn.getAttribute('aria-controls'));
  if (body) body.hidden = !open;
  const foldTip = (open ? '收起' : '展开') + '面板';
  btn.setAttribute('aria-expanded', String(open));
  btn.setAttribute('aria-label', foldTip);
  btn.setAttribute('data-tip', foldTip);
  btn.title = foldTip;
  // 原本默认收起的面板初次展开时，里面 .qbody 的 scrollHeight 之前是 0，
  // 展开后再校准一次才能把「展开全部 N 项」按钮和裁剪高度算对。
  if (open && typeof syncQuotaFold === 'function') syncQuotaFold();
}

// 额度页标题行的「全部展开 / 全部折叠」：一次改完页面上所有通道的外层折叠
// （就是把每个 provider-quota-toggle 挨个点一遍的效果），并写回 localStorage。
// 关键点：**每个渲染出来的通道都显式记一条偏好**（不能只改已有 override 的
// 键）——否则耗尽通道默认收起，点「全部展开」后那些没记载的通道仍会被默认
// 规则重新收起，按钮看着没反应。没渲染出三角的通道不动，留着它们的偏好。
function quotaProviderSetAll(collapse) {
  if (!PROVIDER_QUOTA_FOLD._loaded) {
    PROVIDER_QUOTA_FOLD._loaded = true;
    Object.assign(PROVIDER_QUOTA_FOLD.open, _loadProviderFoldState());
  }
  const open = !collapse;
  document.querySelectorAll('.provider-quota-toggle[data-provider-fold]').forEach(btn => {
    const key = btn.dataset.providerFold;
    PROVIDER_QUOTA_FOLD.open[key] = open;
    const body = document.getElementById(btn.getAttribute('aria-controls'));
    if (body) body.hidden = !open;
    const foldTip = (open ? '收起' : '展开') + '面板';
    btn.setAttribute('aria-expanded', String(open));
    btn.setAttribute('aria-label', foldTip);
    btn.setAttribute('data-tip', foldTip);
    btn.title = foldTip;
  });
  _persistProviderFoldState();
  // 展开后和单个展开一样：原本隐藏着的 .qbody 之前量到 0，要重算高度与按钮
  if (open && typeof syncQuotaFold === 'function') syncQuotaFold();
}

// 展开/收起按钮。**必须**紧跟 .qbody 渲染（syncQuotaFold 靠
// ``box.nextElementSibling`` 找它）——早先它排在 .qbody 后面、但前面又插了
// 一块 .qspent「已用完 N 项」，于是 syncQuotaFold 把 .qspent 当成了按钮，
// 按钮的 hidden 永远摘不掉：展开后既没有「收起」可点，也再没有「展开」
// （用户 2026-11-01 报障：「全部积分包展开后收不回去」）。
//
// **一枚就够，不做第二枚浮钮。** 早先展开态里还在视口底沿浮了一枚同样的
// 「收起」（绝对定位），想接住被 ``overflow-y:auto`` 推出滚动视口的主钮。代价
// 是它和主钮同文案、同状态，一屏里出现两枚一模一样的按钮，用户三次报障都
// 出在这条上（收起态双按钮 → 铺成整页通栏 → 展开态双按钮）。主钮本身就在
// 明细末尾，滚一下就能点到；那点便利不值这一堆坑。彻底去掉浮钮后只剩主钮
// 一枚，展开/收起各一个，状态由 syncQuotaFold 单独驱动。
function quotaMoreButton(key, cls, attrs) {
  return `<button class="${cls}" data-qfold="${esc(key)}" ${attrs}` +
    ` onclick="quotaFoldToggle(this)" hidden></button>`;
}

// 一组额度条目 → HTML。key 是这组的稳定标识（通道 id / PAT #N / AG #N），
// 用来记住展开状态；同 key 在两次渲染之间保持展开。
function minimaxOffer(now = Date.now()) {
  const hour = new Date(now + 8 * 3600000).getUTCHours();
  const when = hour >= 23 || hour < 9 ? '当前闲时' : '当前非闲时';
  return `<div class="muted">${when} · 北京时间 23:00–09:00 仅 MiniMax Code 内订阅语言模型用量按 0.5 倍扣除，积分及本网关 API 不计入优惠。</div>`;
}

function quotaItemsHtml(items, key) {
  if (!items.length) return '';
  // head_only：这条只为标题行「剩 X / Y」提供数字（Trae 的「总额度」——它是
  // 下面各权益包的合计，再单列一条带进度条的明细就是重复）。明细列表跳过它，
  // 标题行（quotaHeadSum）与余额告警仍照取 items[0]。
  const shown = items.filter(it => !it.head_only);
  if (!shown.length) return '';
  const act = [], spent = [];
  for (const it of shown) (quotaSpent(it) ? spent : act).push(it);
  const open = !!QUOTA_FOLD.open[key];
  // 已用完区块放进 .qbody **里面**：它随展开态一起显示，且不会再横在
  // .qbody 和按钮中间（那段历史正是上面那个 bug 的成因）
  const spentHtml = spent.length
    ? `<div class="qspent"${open ? '' : ' hidden'}>` +
      `<div class="qspent-head">已用完 ${spent.length} 项</div>` +
      spent.map(quotaItemHtml).join('') + '</div>'
    : '';
  // 一条都没剩时给个占位：否则收起状态下这组整个是空的，看着像加载失败
  const empty = !act.length && spent.length
    ? '<div class="empty" style="padding:10px 0">权益已全部用完</div>' : '';
  return (key === 'minimax' ? minimaxOffer() : '') +
    `<div class="qbody${open ? ' open' : ''}" data-qfold="${esc(key)}">` +
      act.map(quotaItemHtml).join('') + empty + spentHtml + '</div>' +
    quotaMoreButton(
      key, 'qmore',
      `data-act="${act.length}" data-spent="${spent.length}" data-total="${shown.length}" `,
    );
}

// 渲染后校准：按**实际高度**决定裁不裁、按钮露不露。
// 为什么不用「超过 N 条就收」：同一屏里窄卡片（两栏）和整宽卡片的可用高度
// 不同，按条数定界在窄卡片上会裁错。CSS 只管裁剪，判断在这儿做。
//
// 高度上限只写在 CSS 变量 --qfold-max 一处，这里读它——两边各写一个 208，
// 改了 CSS 忘了 JS 就会出现「已经裁了但按钮不出现」的死角。
// 收起态内容是否真的被裁剪线切掉。不能只比 scrollHeight：它把最后一条的
// 下边距也算进自然高度。实测 Trae PAT 每组恰好 5 条日包、每条 31px、条间 9px，
// 最后一条边框底边在 202px、裁剪线 208px（5 条全可见），scrollHeight 却有
// 211px（=202 + 9px 尾边距）——旧判定 211 > 209 误判 clipped，给本来全可见
// 的 5 项卡片多塞一枚「展开全部 5 项」（用户 2026-12-16 报障）。
// 改成看最后一个可见子节点的边框底边是否越过裁剪线；没有布局 API 的极简
// 测试桩回退到 scrollHeight 判定。
function quotaBoxContentClipped(box, limit) {
  const borderBottom = parseFloat(getComputedStyle(box).borderBottomWidth) || 0;
  const clipLine = limit - borderBottom; // max-height 是 border-box
  const br = typeof box.getBoundingClientRect === 'function' ? box.getBoundingClientRect() : null;
  const kids = box.children || [];
  for (let i = kids.length - 1; i >= 0; i--) {
    const el = kids[i];
    if (el.hidden) continue;
    if (getComputedStyle(el).display === 'none') continue;
    if (br && typeof el.getBoundingClientRect === 'function') {
      const bottom = el.getBoundingClientRect().bottom - br.top;
      return bottom > clipLine + 0.5;
    }
    return box.scrollHeight > limit + 1;
  }
  return box.scrollHeight > limit + 1;
}

function syncQuotaFold() {
  document.querySelectorAll('.qbody[data-qfold]').forEach(box => {
    const open = !!QUOTA_FOLD.open[box.dataset.qfold];
    // 先定已用完区块的显隐，再量高度：收起时量的正是「没消耗完的那部分」
    const spent = box.querySelector('.qspent');
    if (spent) spent.hidden = !open;
    // 上限只认 CSS 变量 --qfold-max（headless Chrome 实测 12 条时内容 465、
    // clientHeight 被夹到 208）。是否真裁看最后一条内容的边框底边，而不是
    // 含尾边距的 scrollHeight，见 quotaBoxContentClipped 的说明。
    const limit = parseFloat(getComputedStyle(box).getPropertyValue('--qfold-max')) || 208;
    const clipped = !open && quotaBoxContentClipped(box, limit);
    box.classList.toggle('open', open);
    box.classList.toggle('clipped', clipped);
    // 按钮只认「紧跟着 .qbody 的 .qmore」——不能拿 ``nextElementSibling`` 直接
    // 当按钮用：那处在别的通道里可能是普通内容块，会把「找不到按钮」误判成
    // 「按钮已处理」。
    const first = box.nextElementSibling;
    const main = first && first.classList && first.classList.contains('qmore') ? first : null;
    // 展开后总是留个「收起」入口；收起时只有真被裁了、或底下还压着已用完的
    // 条目，才值得给按钮——否则是个点了没有任何变化的假按钮
    const show = open || clipped || !!spent;
    const label = open ? '收起 ▴'
      : (!Number(main && main.dataset.act) ? `展开 ${main ? main.dataset.spent : 0} 项已用完 ▾`
        : `展开全部 ${main.dataset.total} 项 ▾`);
    if (main) { main.hidden = !show; main.textContent = label; }
  });
}

function quotaFoldToggle(btn) {
  const key = btn.dataset.qfold;
  QUOTA_FOLD.open[key] = !QUOTA_FOLD.open[key];
  syncQuotaFold();
}

// ---- 多账号通道：面板标题行的「跨账号合计 / 多组剩余」----
//
// 子卡上的合计行（quotaHeadSum）只算**一个账号**里的几个资源包。多账号通道里
// 用户真正想知道的是「这个通道总共还剩多少」，原先只能自己把几张卡加起来
// （用户 2026-11-02 提出）；若通道存在多个独立分组/池（如 Antigravity 的
// Claude/GPT 组 + Gemini 各池、Kimi 的 5h 窗口 + 7 天池），标题行必须按顺序用
// 斜杠分割列出每一组的剩余量，而不能只取第一组把后面的池子吞掉。
//
// 四条口径，缺一条就会显示成假数字：
//
// 1. **按区分别累加。** CN 与 Global 是不同面板 / 不同 provider（额度标签就不同：
//    ``CodeBuddy`` vs ``CodeBuddy 海外版``；Trae 的 CN 记 credits、海外记 dollars），
//    各自算各自的。合起来是个既不可兑付、又没有量纲的数字——所以跨区**绝不**由
//    这里合并；哪怕哪天两个区挤进同一个面板，下面按 unit 分桶也会拆成两个 chip。
//
// 2. **区分「并存包相加」/「head_only 总计」/「多独立分组」**：
//    - ``opts.sumItems`` 为真（Qoder / CodeBuddy）：各条目是同池并存份额，累加为 1 组；
//    - 存在 ``head_only`` 条（Trae）：该条本身已是全账号总计，下面权益包只是明细，只取它；
//    - 其余（Antigravity / Kimi / Trae PAT）：每条代表独立分组/池，按原始顺序对齐
//      跨账号累加，多于 1 组时用斜杠按顺序展示全部组剩余量。
//
// 3. **不可加的就明确说没加。** 上游只给比例（``percent``，没有绝对积分）的账号
//    直接跳过，被跳过的个数写进 chip（「2 账号合计 · 1 个未计入」），账号名进
//    悬停提示。宁可显示一个标注过的不完整总数，也不许拿百分比反推绝对量拼出
//    一个看起来完整的假数。
//
// 4. **单账号单组不重复占位**：只有一个账号且只有 1 组（且无未计入账号）时，
//    子卡上已经有这一行，返回 ``''``；只有一个账号但本身有多个独立分组时，仍要在
//    面板标题行用斜杠展示多组剩余。
function quotaAccountTotal(groups, opts) {
  const sumItems = !!(opts && opts.sumItems);
  if (!(groups instanceof Map) || groups.size === 0) return '';
  // 千分制 / 美元不是积分：Antigravity 的 total 恒为 1000，加出来的「剩 1,700」
  // 会被当成积分数。这类量纲在 chip 里点名，免得和 credits 混为一谈。
  const UNIT_LABEL = {permille: '千分制水位', dollar: '美元'};
  const num = v => v !== null && v !== '' && typeof v !== 'boolean'
                && Number.isFinite(Number(v));
  const pctColor = (rem, total) => {
    if (!(total > 0)) return 'var(--ok)';
    const pct = Math.round((1 - rem / total) * 100);
    return pct >= 85 ? 'var(--err)' : pct >= 60 ? 'var(--warn)' : 'var(--ok)';
  };
  // unit → {unit, counted, skipped: [组名], series: Map<key, {label, rem, total, count}>}
  const buckets = new Map();
  const bucket = unit => {
    if (!buckets.has(unit)) {
      buckets.set(unit, {unit, counted: 0, skipped: [], series: new Map()});
    }
    return buckets.get(unit);
  };
  for (const [name, items] of groups) {
    const list = items || [];
    // 没有额度数字的分组（未登录、查询失败）不算「跳过」：它压根没数据可比，
    // 标进「N 个未计入」反而让合计看起来比实际情况更可疑。
    const noticeOnly = list.length > 0 && list.every(
      it => it.unreachable === true || it.query_failed === true
        || (it.unit !== 'percent' && !quotaSumOf([it], false)));
    if (noticeOnly) continue;
    // 整组都只有比例 → 没有绝对量可加（**先判 percent**：它的 total 是 100
    // 这种占位分母，``quotaSumOf`` 照样能得出数，但那不是积分）。
    // 券行与说明条不进量纲集合：没有单位含义的条目混进来会把真数据的 unit 打偏。
    const nonNotice = list.filter(it =>
      !(it.unit === 'reset_credit' || it.reset_credit === true)
      && it.unreachable !== true
      && it.query_failed !== true
      && (it.unit === 'percent' || (num(it.remaining) && num(it.total))));
    if (!nonNotice.length) continue;   // 只剩券行/说明条：没额度可加，也不算「跳过」
    const absUnits = [...new Set(nonNotice
      .filter(it => it.unit !== 'percent')
      .map(it => it.unit || 'credit'))];
    if (!absUnits.length) { bucket('percent').skipped.push(name); continue; }
    const unit = absUnits.length === 1 ? absUnits[0] : 'credit';
    if (sumItems) {
      const sum = quotaSumOf(list, true);
      if (!sum) { bucket(unit).skipped.push(name); continue; }
      const b = bucket(unit);
      const g = b.series.get('__sum__') || {label: '', rem: 0, total: 0, count: 0};
      g.rem += sum.rem; g.total += sum.total; g.count += 1;
      b.series.set('__sum__', g);
      b.counted += 1;
      continue;
    }
    // 独立分组渠道：过滤券行、说明条与 percent 兜底行（不把 percent 混进绝对量累加）
    const usable = nonNotice.filter(it => it.unit !== 'percent');
    if (!usable.length) { bucket(unit).skipped.push(name); continue; }
    const headItems = usable.filter(it => it.head_only === true);
    const picks = headItems.length ? [headItems[0]] : usable;
    const b = bucket(unit);
    const seenKeys = new Set();
    for (let i = 0; i < picks.length; i++) {
      const it = picks[i];
      const rawLabel = String(it.label || '').trim();
      let key = rawLabel || `#${i}`;
      if (seenKeys.has(key)) {
        let k = 2;
        while (seenKeys.has(`${key}#${k}`)) k++;
        key = `${key}#${k}`;
      }
      seenKeys.add(key);
      const g = b.series.get(key) || {label: rawLabel, rem: 0, total: 0, count: 0};
      g.rem += Number(it.remaining);
      g.total += Number(it.total);
      g.count += 1;
      b.series.set(key, g);
    }
    b.counted += 1;
  }
  const chips = [];
  // 整组都不可加的账号（如只给百分比）：挂到「算了的」那份上一起标出来。
  // 不标的话它们就悄悄消失在合计里——用户看到的总数少了几个账号还不知道。
  // 顺序有讲究：先扫一遍收齐 dropped，再一次性拼 chip，中途不去碰 dropped。
  let dropped = 0, droppedNames = [];
  for (const b of buckets.values()) {
    if (b.counted) continue;
    dropped += b.skipped.length;
    droppedNames = droppedNames.concat(b.skipped);
  }
  const activeBuckets = [...buckets.values()].filter(b => b.counted > 0).length;
  for (const b of buckets.values()) {
    if (!b.counted) continue;
    const series = [...b.series.values()];
    const skipped = b.skipped.length + dropped;
    if (activeBuckets <= 1 && b.counted <= 1 && !skipped && series.length <= 1) continue;
    if (series.length === 1) {
      const g = series[0];
      const parts = [`${b.counted} 账号合计`];
      if (skipped) parts.push(`${skipped} 个未计入`);
      const used = g.total > 0 ? ` · 已用 ${Math.round((1 - g.rem / g.total) * 100)}%` : '';
      const label = `${parts.join(' · ')}${UNIT_LABEL[b.unit] ? ` · ${UNIT_LABEL[b.unit]}` : ''}`;
      const tip = `跨账号合计：各账号子卡合计相加`
        + (skipped ? `；未计入 ${skipped} 个：${b.skipped.concat(droppedNames).join('、')}` : '');
      chips.push(`<span class="mono" title="${esc(tip)}">
          <span style="color:${pctColor(g.rem, g.total)};font-weight:600">剩 ${fmtNum(g.rem)}</span>
          <span class="muted">/ ${fmtNum(g.total)}${used}</span>
          <span class="muted" style="font-size:11px"> · ${esc(label)}</span></span>`);
      continue;
    }
    const parts = [];
    if (b.counted > 1) parts.push(`${b.counted} 账号合计`);
    if (skipped) parts.push(`${skipped} 个未计入`);
    if (UNIT_LABEL[b.unit]) parts.push(UNIT_LABEL[b.unit]);
    const remHtml = series.map((g, i) => {
      const prefix = i === 0 ? '剩 ' : '';
      return `<span style="color:${pctColor(g.rem, g.total)};font-weight:600">${prefix}${fmtNum(g.rem)}</span>`;
    }).join('<span class="muted"> / </span>');
    const totals = series.map(g => g.total);
    const sameTotal = totals.every(t => t === totals[0]);
    // 多组（尤其 2 组）不写上限会和「剩 X / Y」分数撞形，用括号写明各组上限
    const capText = sameTotal && totals[0] > 0
      ? `（各 ${fmtNum(totals[0])}）`
      : (totals.some(t => t > 0)
        ? `（上限 ${totals.map(t => (t > 0 ? fmtNum(t) : '未知')).join(' / ')}）` : '');
    const tipLines = [
      `${b.counted > 1 ? '跨账号合计（按组顺序）' : '各分组剩余（按顺序）'}：`,
      ...series.map((g, i) => {
        const name = g.label || `第 ${i + 1} 组`;
        const totText = g.total > 0 ? ` / ${fmtNum(g.total)}` : '';
        const u = g.total > 0 ? `（已用 ${Math.round((1 - g.rem / g.total) * 100)}%）` : '';
        const part = b.counted > 1 && g.count < b.counted ? `（${g.count}/${b.counted} 账号）` : '';
        return `${i + 1}. ${name}：剩 ${fmtNum(g.rem)}${totText}${u}${part}`;
      }),
    ];
    if (skipped) tipLines.push(`未计入 ${skipped} 个：${b.skipped.concat(droppedNames).join('、')}`);
    const tail = parts.length
      ? `<span class="muted" style="font-size:11px"> · ${esc(parts.join(' · '))}</span>`
      : '';
    chips.push(`<span class="mono" title="${esc(tipLines.join('\n'))}">
        ${remHtml}${capText ? `<span class="muted">${esc(capText)}</span>` : ''}${tail}</span>`);
  }
  return chips.join('');
}

