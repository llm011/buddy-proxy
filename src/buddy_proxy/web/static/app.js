// ---- 数据加载：按需拉取 ----
// 四个数据集各有归属页，惰性加载：
//   overview          轻量，随当前页轮询更新顶栏状态
//   benefits          额度/签到共享，只在对应页按低频轮询更新
//   stats              各页的统计区块与筛选候选，见 dataForTab()
//   models             模型页，首次进入时拉
//   logs               请求日志页，仅在日志页可见时拉
// 每个 loader 并发去重（同键进行中的 Promise 复用），避免重复请求。
//
// 五个数据集全局：必须在加载期就存在（=null），不能只在赋值时才诞生。
// 非严格模式下「赋值」会自动建全局属性，但在首次赋值之前**读取**未声明的
// 标识符仍会抛 ReferenceError——render() 里 `if (MODELS)` / `if (ORDER)` 就是
// 这种读取，首屏（ORDER 尚未加载）会因此整段抛错、被 loadData 的 catch 吞成
// toast，五个页签全空。@180 拆分 app.js 时这行声明被漏掉了。
let OVERVIEW = null, MODELS = null, STATS = null, BENEFITS = null, ORDER = null;
const LOADED = { overview: false, benefits: false, stats: false, models: false, order: false };
const INFLIGHT = {};
// 每次 force 递增：标记出「force 之前发起」的请求。它们的响应可能早于本地写操作，
// 一律丢弃（见 markStale / ensureData），否则写操作后会把写前快照当最新数据渲染。
const GEN = { overview: 0, benefits: 0, stats: 0, models: 0, order: 0 };
// loadData 序号：并发/重叠的 loadData 只有最后发起的那次负责 render()，
// 避免「早发起、晚返回」的旧数据覆盖新统计。
let LOAD_SEQ = 0;
function markStale(key) {
  if (INFLIGHT[key]) INFLIGHT[key].stale = true;  // 在飞 → 作废其结果
  delete LOADED[key];  // 即使没有在飞请求（下次进入该页要重取），也别让旧缓存继续挡路
}
const PROVIDER_BENEFITS_CTRL = {};
const PROVIDER_BENEFITS_TIMEOUT_MS = 38000;
// 首屏会对十几个 loading 通道各发一个子请求。同源 HTTP/1.1 一般只给 6 条连接，
// 排在后面的请求虽然还没真正发出，但它们自己的 38s 超时已经在跑，容易被提前
// abort 成「加载失败」且不再补拉——这就是「前几个出来、后面再也不出来」的
// 来源。这里前端限流 4 个（给页面其它轮询留连接），超时只在真正发车时计时。
const PROVIDER_BENEFITS_ACTIVE_MAX = 4;
const PROVIDER_BENEFITS_QUEUE = [];
let PROVIDER_BENEFITS_ACTIVE = 0;
const PROVIDER_BENEFITS_SEQ = {};

function fetchProviderBenefits(pid) {
  // 新请求取代同通道旧请求：旧的可能还在飞/还在排队，都要作废。
  PROVIDER_BENEFITS_SEQ[pid] = (PROVIDER_BENEFITS_SEQ[pid] || 0) + 1;
  const seq = PROVIDER_BENEFITS_SEQ[pid];
  const old = PROVIDER_BENEFITS_CTRL[pid];
  if (old) {
    try { old.abort(); } catch (e) {}
  }
  const qi = PROVIDER_BENEFITS_QUEUE.findIndex(job => job.pid === pid);
  if (qi >= 0) PROVIDER_BENEFITS_QUEUE.splice(qi, 1);
  PROVIDER_BENEFITS_QUEUE.push({pid, seq});
  _pumpProviderBenefits();
}

function _pumpProviderBenefits() {
  while (PROVIDER_BENEFITS_ACTIVE < PROVIDER_BENEFITS_ACTIVE_MAX
      && PROVIDER_BENEFITS_QUEUE.length) {
    const job = PROVIDER_BENEFITS_QUEUE.shift();
    if (PROVIDER_BENEFITS_SEQ[job.pid] !== job.seq) continue;
    _runProviderBenefits(job);
  }
}

function _runProviderBenefits(job) {
  const pid = job.pid;
  PROVIDER_BENEFITS_ACTIVE++;
  const ctrl = new AbortController();
  PROVIDER_BENEFITS_CTRL[pid] = ctrl;
  let timedOut = false;
  let settled = false;
  const finish = () => {
    if (settled) return;
    settled = true;
    clearTimeout(timer);
    if (PROVIDER_BENEFITS_CTRL[pid] === ctrl) delete PROVIDER_BENEFITS_CTRL[pid];
    PROVIDER_BENEFITS_ACTIVE--;
    _pumpProviderBenefits();
  };
  const timer = setTimeout(() => {
    timedOut = true;
    try { ctrl.abort(); } catch (e) {}
  }, PROVIDER_BENEFITS_TIMEOUT_MS);

  fetch('/ui/api/benefits/provider/' + encodeURIComponent(pid), {signal: ctrl.signal})
    .then(async res => {
      const data = await res.json().catch(() => null);
      if (!res.ok) throw new Error((data && data.detail && data.detail.error && data.detail.error.message) || `HTTP ${res.status}`);
      return data;
    })
    .then(entry => {
      finish();
      if (PROVIDER_BENEFITS_SEQ[pid] !== job.seq) return;
      if (!entry || !BENEFITS || !Array.isArray(BENEFITS.providers)) return;
      const idx = BENEFITS.providers.findIndex(x => x.id === pid);
      if (idx >= 0) BENEFITS.providers[idx] = entry;
      if (typeof renderBenefits === 'function') renderBenefits();
    })
    .catch(err => {
      finish();
      if (PROVIDER_BENEFITS_SEQ[pid] !== job.seq) return;
      // 被新请求主动取消时不覆盖状态
      if (err && err.name === 'AbortError' && !timedOut) return;
      if (!BENEFITS || !Array.isArray(BENEFITS.providers)) return;
      const idx = BENEFITS.providers.findIndex(x => x.id === pid);
      if (idx >= 0) {
        BENEFITS.providers[idx] = Object.assign({}, BENEFITS.providers[idx], {
          loading: false,
          load_error: timedOut ? '查询超时' : (err && err.message ? err.message : '加载失败'),
        });
      }
      if (typeof renderBenefits === 'function') renderBenefits();
    });
}

function retryProviderBenefits(pid) {
  if (!BENEFITS || !Array.isArray(BENEFITS.providers)) return;
  const idx = BENEFITS.providers.findIndex(x => x.id === pid);
  if (idx >= 0) {
    const next = Object.assign({}, BENEFITS.providers[idx], {loading: true});
    delete next.load_error;
    BENEFITS.providers[idx] = next;
    if (typeof renderBenefits === 'function') renderBenefits();
  }
  fetchProviderBenefits(pid);
}

const LOADERS = {
  overview: () => api('/ui/api/overview').then(v => { OVERVIEW = v; LOADED.overview = true; }),
  benefits: () => api('/ui/api/benefits?fast=1').then(v => {
    BENEFITS = v;
    LOADED.benefits = true;
    const pending = (v && v.providers || []).filter(p => p && p.loading && !p.disabled);
    for (const p of pending) {
      fetchProviderBenefits(p.id);
    }
  }),
  stats:    () => api('/ui/api/stats').then(v => { STATS = v; LOADED.stats = true; }),
  models:   () => api('/ui/api/models').then(v => { MODELS = v; LOADED.models = true; }),
  order:    () => api('/ui/api/model-order').then(v => { ORDER = v; LOADED.order = true; }),
};

function ensureData(key, force) {
  if (!force && LOADED[key]) return Promise.resolve();
  if (force) {
    GEN[key]++;      // 调用方都在 force 之前捕获了 gen，故本次强制的返回仍算数
    markStale(key);
  }
  if (INFLIGHT[key]) {
    // force 撞上在飞请求：在飞的那发是「force 之前」发起的，可能带着写操作
    // 之前的旧数据（写操作 → 刷新 → 旧在飞返回 → 被世代守卫作废 → 本次刷新
    // 白跑，界面停留旧值直到下轮轮询——顺位调整后面板不换位即此）。等它落定
    // 再补一发真正的重取，本次刷新的语义才算兑现。非 force 的去重不受影响。
    if (!force) return INFLIGHT[key];
    return INFLIGHT[key].catch(() => {}).then(() => ensureData(key, true));
  }
  const gen = GEN[key];
  const p = LOADERS[key]().finally(() => { delete INFLIGHT[key]; });
  // 结果已被更新的 force 取代 → 不渲染、不标记 LOADED，让后续按需重取。
  // 旁路 continuation 也要接住拒绝；原 p 仍交调用方报告失败，不能额外派生
  // 未处理拒绝（额度 503 时会让已成功的模型状态刷新也产生控制台异常）。
  p.then(() => {
    if (gen === GEN[key]) return;
    if (key === 'overview') OVERVIEW = null;
    if (key === 'benefits') BENEFITS = null;
    if (key === 'stats') STATS = null;
    if (key === 'models') MODELS = null;
    if (key === 'order') ORDER = null;
    delete LOADED[key];
  }, () => {});
  INFLIGHT[key] = p;
  return p;
}

// 强制重取时作废日志页的已渲染标记：新请求可能已产生新日志行，
// 否则 renderRecent() 会因 qs 相同而跳过，导致刷新后看不到最新记录。
function invalidateRecent() {
  RECENT_QS = null;
  MIX_QS = null;  // 头部饼图同理：强制刷新要看到新请求带来的变化
  // 只作废日志接口自己的去重条目；整表 clear() 会把 overview/benefits/models
  // 正在飞的条目一起丢掉，之后平白多打一轮请求。
  for (const k of [...GET_INFLIGHT.keys()])
    if (k.startsWith('/ui/api/logs') || k.startsWith('/ui/api/model-mix'))
      GET_INFLIGHT.delete(k);
}

// 当前页需要哪些数据集。注意每个页签都带上 stats：
// 概览卡片与 renderRecent() 读的都是 STATS，缺了它 render() 会直接抛错。
function dataForTab(name) {
  if (name === 'models') return ['stats', 'models'];
  // 顺序页只吃 /ui/api/model-order（配置的键就是卡片）；models 只用来填「+ 新增模型」
  // 的下拉候选，二者互不干扰。
  if (name === 'order') return ['stats', 'order', 'models'];
  if (name === 'log') return ['stats'];
  // 签到页与额度页共用同一份 /ui/api/benefits 快照（签到状态和额度都在里面），
  // 分页只是展示层的拆分，不多打一次上游。
  if (name === 'checkin') return ['stats', 'benefits'];
  if (name === 'benefits') return ['stats', 'benefits'];
  // 媒体页（图片/视频生成）要 MODELS 汇总全通道媒体模型，同时带 stats（render 惯例）
  if (name === 'video' || name === 'image') return ['stats', 'models'];
  return name === 'overview' ? ['stats', 'order'] : ['stats'];
}

// 拉取指定数据集后统一渲染一次。
// force（manual / poll）：重取而非吃缓存。重取会作废同键在飞请求，故这里统一
// 在发起前记下各键的世代；重取完成后若已被更晚的重取取代，就不 render——
// 否则「写操作 → 拿到写前快照 → 覆盖刚渲染好的新值」。
// 注意：只对真正发起/命中的键渲染，避免「全部已缓存」时白跑一次 render()
// —— render() 里的日志页分支会打最慢的 /ui/api/logs，重复 render 会放大成多次请求。
async function loadData(keys, manual, poll, quiet) {
  const want = [...new Set(keys)];
  const seq = ++LOAD_SEQ;  // 本次调用的序号：只有最后到达的那次负责渲染
  if (manual) invalidateRecent();  // 手动刷新/写操作后：日志视图需重取
  try {
    await Promise.all(want.map(k => ensureData(k, manual || poll)));
    if (seq !== LOAD_SEQ) return;  // 已有更晚的 loadData 在跑，由它渲染
    render(); if (manual && !quiet) toast('已刷新');
  } catch (e) { toast('加载失败: ' + e.message, true); }
}

// 首屏加载当前页所需数据；自动刷新按页签分频，日志的 5s 节奏不能带动额度上游。
// 合并成一次 loadData，保证只 render 一次（否则日志页会被渲染多遍 → 重复请求）。
// poll=true（定时轮询）：走 force 真正重取——ensureData 对已 LOADED 的键会直接返回，
//   只清 RECENT_QS 的话轮询就是空转（顶栏 uptime、掉线状态、打卡角标全冻住）。
//   与 manual 的区别：不调 invalidateRecent()（日志表由下面的 RECENT_QS 控制重取）、
//   不动 GET 去重条目、不弹 toast。
async function loadAll(manual, poll) {
  const cur = currentTab();
  const quotaTab = cur === 'benefits' || cur === 'checkin';
  const keys = new Set(['overview', ...dataForTab(cur)]);
  // 额度/签到共享同一份快照，只在对应页低频拉取；手动刷新与首屏仍照常加载。
  if (poll && !quotaTab) keys.delete('benefits');
  if (poll) { RECENT_QS = null; MIX_QS = null; }  // 轮询：日志查询是活数据，需重取
  await loadData([...keys], manual, poll);
}

// 写操作（改默认模型/启停/时段/打卡/测试）后强制重取：数据已变，不能吃缓存。
// models/benefits 是写操作本身所属的页，其数据都要跟着刷新。
// quiet：调用方刚弹了更具体的操作成功提示（如「已移到顺位 #N」），别再拿
// 迟到的「已刷新」把它盖掉。
function refreshAll(quiet) {
  const cur = currentTab();
  const keys = ['overview', 'stats', ...dataForTab(cur)];
  if (cur === 'models') keys.push('benefits');
  return loadData([...new Set(keys)], true, false, quiet);
}

// 渲染当前激活页签（数据未就绪的页跳过，由 ensureData 拉回后再渲染）。
function currentTab() {
  const b = document.querySelector('.tab.active');
  return (b && b.dataset.tab) || 'overview';
}

// 设置文件告警条幅：settings.json 读不出来时贴顶展示。
// load_settings() 为容错会静默吞掉语法错误（返回 {}），代价是 model_order /
// 停用 / 时段 / 默认模型四项一起失效且毫无提示——用户只会看到「功能不见了」。
// 这里把「读不出来」显式化，并说清真正的风险：任何一次管理页保存都会用
// save_settings 的 {**previous, **update} 把整份文件覆盖成只剩那一项。
let ALERT_DISMISSED = false;   // 本次会话内用户手动关闭过：别在轮询里又弹回来
function renderAlert() {
  const el = document.getElementById('alertbar');
  if (!el) return;
  const s = (OVERVIEW && OVERVIEW.settings) || null;
  if (!s || s.ok || ALERT_DISMISSED) { el.classList.remove('show'); return; }
  el.innerHTML = `
    <span class="ab-ico">⚠️</span>
    <span class="ab-body">
      <b>设置文件无法解析，配置未生效</b>（候选顺序 / 停用 / 时段 / 默认模型
      会一起失效）。修改前请先在管理页停手：任何一次保存都会把整份文件
      覆盖成只剩该项。
      <div class="ab-detail">${esc(s.error || '未知错误')}
        ${s.mtime ? ` · 文件修改于 ${esc(s.mtime)}` : ''}
        ${s.size != null ? ` · ${s.size} 字节` : ''}</div>
      <div class="ab-detail">路径 <code>${esc(s.path)}</code>　修好后到「请求日志」点「↻ 刷新」重载</div>
    </span>
    <button class="ab-close" onclick="dismissAlert()">关闭</button>`;
  el.classList.add('show');
}
function dismissAlert() {
  ALERT_DISMISSED = true;
  document.getElementById('alertbar').classList.remove('show');
}

function render() {
  const tab = currentTab();
  renderAlert();

  // 范围选择器 + 当前范围下的模型聚合（Top10/耗时图/悬停共用）
  renderRangeQuick();
  RANGE_MODELS = modelsInRange();
  renderLogFilters();  // 筛选候选随范围数据刷新，选中态保留

  // 状态条（overview 数据未就绪时保留旧值，避免首屏闪 "undefined"）
  if (OVERVIEW) {
    const dot = document.getElementById('status-dot');
    const ok = OVERVIEW.authenticated !== false;
    dot.className = 'dot' + (ok ? '' : ' off');
    document.getElementById('status-text').textContent =
      `运行中 · 已运行 ${fmtUptime(OVERVIEW.uptime_seconds)}` + (ok ? '' : ' · codebuddy 未登录');
    document.getElementById('listen-hint').textContent =
      '默认模型: ' + (OVERVIEW.default_model.raw ? OVERVIEW.default_model.raw : '(未设置，按请求原样路由)');
  }

  // 概览卡片：请求量/平均耗时按所选范围合计（从 daily 过滤累加）
  // 守卫必须按真实数据源：这些卡片读的是 STATS.daily，只判 OVERVIEW 会在
  // 「overview 已就绪、stats 还没到」时直接抛 TypeError，把整个 render() 打断。
  if (OVERVIEW && STATS) {
    const dm = OVERVIEW.default_model;
    const rl = rangeLabel();
    const dRange = (STATS.daily || []).filter(d => inRange(d.date));
    const rTotal = dRange.reduce((n, d) => n + (d.total || 0), 0);
    const rErr = dRange.reduce((n, d) => n + (d.errors || 0), 0);
    const rDurSum = dRange.reduce((n, d) => n + (d.duration_ms_sum || 0), 0);
    const rAvg = rTotal ? Math.round(rDurSum / rTotal) : 0;
    document.getElementById('cards').innerHTML = `
    <div class="card" style="cursor:pointer" title="${dm.raw ? '当前：' + esc(dm.raw) + '。' : ''}点击去模型页修改。仅在客户端请求未带 model 字段时生效；不影响已指定 model 的请求" onclick="switchTab('models')"><div class="k">默认启用模型 ↗</div>
      <div class="v">${dm.raw ? `<span class="chip">${esc(dm.provider || 'codebuddy')}</span>${esc(dm.model)}` :
        '<small>未设置（不影响正常使用）</small>'}</div></div>
    <div class="card"><div class="k">${esc(rl)} 请求</div><div class="v">${rTotal}
      <small>错误 ${rErr}</small></div></div>
    <div class="card"><div class="k">${esc(rl)} 平均耗时</div><div class="v">${rAvg ? fmtMs(rAvg) : '—'}</div></div>
    <div class="card"><div class="k">兜底通道</div><div class="v"><span class="chip">${esc(OVERVIEW.default_provider)}</span><small>未命中模型时</small></div></div>`;
  }

  // 页签角标：模型总数 / 已配顺序数 / 打卡状态（数据未加载时留空）
  if (MODELS)
    document.getElementById('cnt-models').textContent =
      (MODELS.groups || []).reduce((n, g) => n + g.models.length, 0) || '';
  // 角标 = 配置里有几条 model_order（与页面卡片数一致，一个键一张卡）
  if (ORDER)
    document.getElementById('cnt-order').textContent = orderRows().length || '';
  // 打卡角标挪进 benefits.js（refreshBenefitsBadge）：签到强刷走静默重绘、
  // 不再整页 render，得能单独刷新这一个角标
  if (BENEFITS && typeof refreshBenefitsBadge === 'function') refreshBenefitsBadge();
  // 签到角标单独算（未签 N），与额度页解耦
  if (BENEFITS && typeof refreshCheckinBadge === 'function') refreshCheckinBadge();

  // 只渲染当前页的区块：模型页/日志页的重活不再随总览页一起跑
  if (tab === 'overview') {
    renderProcessStats();
    renderTrafficTrend(); renderOverviewTraffic(); renderRoutingUsage(); renderLatency();
    renderCreditsBars();
    // 各模型使用占比（从日志页搬来，见 chart_mix.js 顶部说明）。
    // 数据源是内存计数表，不扫磁盘，随范围/筛选联动。
    loadModelMix();
    // 副标题 = 说明句 + 当前范围。原来只写范围（「14 天 · 上游实扣与本地估算
    // 分开显示…」），读者得自己猜这张图要回答什么；补上说明句，与另两区一致。
    document.getElementById('credits-sub').textContent =
      `钱花在哪个通道 · ${rangeLabel()} · 实扣与本地估算分开显示；` +
      '只报倍率/未上报单次积分的通道在底部单列';
  } else if (tab === 'models') {
    if (MODELS) renderGroups();
  } else if (tab === 'order') {
    renderOrderPage();
  } else if (tab === 'checkin') {
    if (BENEFITS) renderCheckin();
  } else if (tab === 'benefits') {
    if (BENEFITS) renderBenefits();
  } else if (tab === 'video' || tab === 'image') {
    // 媒体页：卡片 + 试用表单由 media.js 渲染；未加载完脚本/数据时静默跳过
    if (typeof mediaRender === 'function') mediaRender(tab);
  } else if (tab === 'runninghub') {
    if (typeof renderRunningHubPanel === 'function') renderRunningHubPanel();
  } else if (tab === 'log') {
    if (STATS) renderRecent();
  }
}

// 吸顶偏移：应用顶栏 + 通道条高度（动态测量，写进 CSS 变量供 sticky 使用）
function refreshStickyVars() {
  const tb = document.querySelector('.topbar');
  if (tb) document.documentElement.style.setProperty('--top-h', tb.offsetHeight + 'px');
  const gh = document.querySelector('#page-models .group-head');
  // 模型页未激活时 display:none 测不出高度，保持上次值即可（切页签时会再刷新）
  if (gh && gh.offsetHeight > 0)
    document.documentElement.style.setProperty('--grp-h', gh.offsetHeight + 'px');
}
window.addEventListener('resize', refreshStickyVars);

// ---- 页签 ----
const TABS = ['overview', 'log', 'models', 'order', 'checkin', 'benefits', 'speech', 'video', 'image', 'runninghub'];

(function initTheme() {
  const saved = localStorage.getItem('bp_theme') || 'light';
  document.documentElement.setAttribute('data-theme', saved);
})();

function setTheme(theme) {
  document.documentElement.setAttribute('data-theme', theme);
  localStorage.setItem('bp_theme', theme);
  // 界面设置里外观是开关 + 文字；开关只表达开/关，「现在是浅色还是深色」
  // 得靠这行文字说清楚，否则用户看不出开关对应哪个值。
  const label = document.getElementById('ui-theme-label');
  if (label) label.textContent = theme === 'dark' ? '深色' : '浅色';
}

let showRunningHub = false;
try { showRunningHub = localStorage.getItem('bp-show-runninghub') === '1'; } catch (e) {}

function syncRunningHubVisibility() {
  const tab = document.querySelector('.tab[data-tab="runninghub"]');
  if (tab) tab.hidden = !showRunningHub;
  if (!showRunningHub && currentTab() === 'runninghub') switchTab('overview');
}

function setRunningHubVisible(visible) {
  showRunningHub = visible;
  try { localStorage.setItem('bp-show-runninghub', visible ? '1' : '0'); } catch (e) {}
  syncRunningHubVisibility();
}

// ---- 媒体页签（视频生成 / 图片生成）：各自独立开关，默认显示 ----
//
// 与上面两个页签的默认值**相反**：语音 / RunningHub 是「新功能，默认收起」，
// 而媒体页签在加这个开关之前一直显示，老用户升级后不能突然少两个页签。
// 所以这里「没存过」= 显示，只有用户显式关掉才隐藏（存 '0'）。
//
// 两个开关互不影响：关掉视频不影响图片，反之亦然。它们只管控制台顶栏的
// 页签显隐，不碰 /v1/images/* 、/v1/video_generations 等接口、鉴权和通道
// 设置——接口照常可用，只是控制台里没有入口。
//
// 为什么不做成一个「显示媒体页签」：用户可能只想留图片生成、把视频收起来
// （视频页会轮询任务状态），合并成一个开关就没法只关一半。
const MEDIA_TAB_PREFS = [
  {tab: 'video', key: 'bp-show-video'},
  {tab: 'image', key: 'bp-show-image'},
];
const mediaTabVisible = {};

function _readMediaTabPrefs() {
  for (const p of MEDIA_TAB_PREFS) {
    let stored = null;
    try { stored = localStorage.getItem(p.key); } catch (e) {}
    // 只有显式的 '0' 才算关；null（没存过）、'1'、以及任何脏值都按显示处理，
    // 保证「未配置 = 升级前行为」。
    mediaTabVisible[p.tab] = stored !== '0';
  }
}

function syncMediaTabVisibility() {
  for (const p of MEDIA_TAB_PREFS) {
    const tab = document.querySelector(`.tab[data-tab="${p.tab}"]`);
    if (tab) tab.hidden = !mediaTabVisible[p.tab];
    // 正停在被隐藏的页签上（或 hash / 记忆值直接指向它）时退回总览，
    // 否则用户会停在一个「没有对应页签的页面」上。
    if (!mediaTabVisible[p.tab] && currentTab() === p.tab) switchTab('overview');
  }
}

function setMediaTabVisible(tabName, visible) {
  const p = MEDIA_TAB_PREFS.find(x => x.tab === tabName);
  if (!p) return;
  mediaTabVisible[tabName] = !!visible;
  try { localStorage.setItem(p.key, visible ? '1' : '0'); } catch (e) {}
  syncMediaTabVisibility();
}

// ---- 语音页签（默认隐藏，且要求 MiniMax 通道已启用）----
//
// 两道门都要过：用户勾了「显示语音页签」**且** MiniMax 通道启用。只勾不看
// 通道，就会出现页签在、但每个请求都报「未配置 key / 通道没开」的死页；
// 只看通道不勾，则通道一开页签自己冒出来，等于绕过用户的显隐选择。
//
// 通道状态以 /ui/api/settings 的 speech_available 为准（后端按 providers 里
// minimax 的 enabled 算），与设置弹窗里通道网格的勾选状态同源，不会打架。
let showSpeech = false;
try { showSpeech = localStorage.getItem('bp-show-speech') === '1'; } catch (e) {}
let speechAvailable = false;

function syncSpeechVisibility() {
  const tab = document.querySelector('.tab[data-tab="speech"]');
  const visible = showSpeech && speechAvailable;
  if (tab) tab.hidden = !visible;
  if (!visible && currentTab() === 'speech') switchTab('overview');
}

function setSpeechVisible(visible) {
  showSpeech = visible;
  try { localStorage.setItem('bp-show-speech', visible ? '1' : '0'); } catch (e) {}
  syncSpeechVisibility();
}

// 启动时拉一次通道状态：只想决定页签显不显示，拉失败就按「不可用」处理，
// 不能让一个 502 把整个控制台的页签逻辑带崩。
async function loadSpeechAvailability() {
  try {
    const cfg = await api('/ui/api/settings');
    speechAvailable = !!cfg.speech_available;
  } catch (e) {
    speechAvailable = false;
  }
  syncSpeechVisibility();
}

// 界面设置弹窗里挂载的 Prism 控件（Switch / Checkbox）。弹窗每次重开都会
// 整块重写 modal-body.innerHTML，prism_bridge.js 的 mount* 是 React root，
// 不先 unmount 就换 DOM 会留下孤儿 root；这里集中记录、重开前统一销毁。
let UI_SETTINGS_CONTROLS = [];

function disposeUiSettingsControls() {
  for (const ctl of UI_SETTINGS_CONTROLS) {
    try { ctl.destroy(); } catch (e) {}
  }
  UI_SETTINGS_CONTROLS = [];
}

/** 在弹窗里挂一个 Prism 开关/复选框，并登记到清理表。`host` 是挂载容器。 */
function mountUiSettingControl(kind, host, opts) {
  if (!host) return null;
  const fn = (typeof window !== 'undefined' && window.uiControls)
    ? window.uiControls[kind === 'switch' ? 'renderPrismSwitch' : 'renderPrismCheckbox']
    : null;
  if (typeof fn !== 'function') return null;
  const ctl = fn(host, opts);
  UI_SETTINGS_CONTROLS.push(ctl);
  return ctl;
}

// 语音页签 ? 图标里的说明。通道可用与否只差最后一句「怎么开」，所以放在一个
// 函数里按状态拼：弹窗首次渲染（openUiSettings）和通道状态变化后的重算
// （refreshSpeechAvailability）都读这里，改文案只改一处，不会两边不一致。
function speechHelpText(available) {
  const base = '语音页签依赖 MiniMax 语音接口（/v1/audio/speech · /v1/audio/transcriptions）。';
  return available ? base
    : base + '先在上面的通道里勾选 MiniMax 官方 API 并配置 key，再回来打开这个页签。';
}

// 通道开关变化后重算语音前置条件：用户在弹窗里把 MiniMax 勾上（或关掉），
// 那个复选框应立刻能勾、或立刻变灰，而不是等下次打开弹窗才更新。
async function refreshSpeechAvailability() {
  await loadSpeechAvailability();
  const row = document.getElementById('show-speech-row');
  const ctl = row && row._speechCtl;
  const pending = document.getElementById('show-speech-pending');
  const helpEl = document.getElementById('show-speech-help');
  if (ctl) {
    ctl.setDisabled(!speechAvailable);
    if (!speechAvailable) ctl.setChecked(false);
    else ctl.setChecked(showSpeech);
  }
  if (pending) pending.hidden = speechAvailable;
  if (row) row.classList.toggle('disabled', !speechAvailable);
  // 说明文案跟着通道状态变：通道刚被勾上时，? 里不能再写着「需先启用」。
  if (helpEl) helpEl.setAttribute('data-tip', speechHelpText(speechAvailable));
}

async function openUiSettings() {
  // 重开前先销毁上一轮挂的 Prism 控件（React root），再整块重写 modal-body。
  disposeUiSettingsControls();
  document.getElementById('modal-title').textContent = '界面设置';
  document.getElementById('modal-body').innerHTML = '<div class="muted">加载中…</div>';
  setModalFoot('');
  document.getElementById('overlay').classList.add('show');
  let cfg;
  try {
    cfg = await api('/ui/api/settings');
  } catch (e) {
    document.getElementById('modal-body').innerHTML = `<div class="error">加载失败：${esc(e.message)}</div>`;
    return;
  }
  const theme = document.documentElement.getAttribute('data-theme') || 'light';
  const providers = cfg.providers || [];
  // 打开弹窗时顺手刷新语音页签的通道前置条件：用户可能刚在别的标签页开了
  // MiniMax，或者刚保存完重启过，这里以服务端最新状态为准。
  speechAvailable = !!cfg.speech_available;
  syncSpeechVisibility();
  // 设置页的长说明不铺在行间（会把弹窗撑得很长），收进 ? 图标的 tooltip。
  // 图标用 tabindex=0 而不是只靠 hover：键盘 Tab 到它、读屏器都能拿到说明。
  // 关键：图标**不放在被禁用的控件里**——禁用的 checkbox 聚不了焦，把原因
  // 挂在它上面，键盘和读屏用户就永远看不到「为什么点不动」。
  const help = (id, text) =>
    `<span class="prov-help ui-help" id="${id}" tabindex="0" role="img" aria-label="说明" data-tip="${esc(text)}" data-tip-wrap="1">?</span>`;
  document.getElementById('modal-body').innerHTML = `
    ${/* 外观只有两个值，下拉框要点两下才知道有哪些选项，用开关一步到位。
        开关是 Prism Switch（`#ui-theme-host` 里挂载），标签和开关挨着放
        （gap 10px），不要把它俩撑到弹窗两端。 */ ''}
    <div class="ui-switch-row" style="margin-top:0">
      <span>外观</span>
      <span class="ui-ctl-host" id="ui-theme-host"></span>
      <span class="muted" id="ui-theme-label">${theme === 'dark' ? '深色' : '浅色'}</span>
    </div>
    <div class="ui-ctl-row" style="margin-top:18px">
      <span class="ui-ctl-host" id="show-runninghub-host"></span>
      <span class="ui-ctrl-label">显示 RunningHub 页签</span>
    </div>
    ${/* 语音页签要靠 MiniMax 通道：没启用时不让勾（disabled）。用 disabled 而不是
        「勾了再弹错」，是因为这里只是控制台显隐，没必要先接受一次无效操作。
        恢复勾选状态也守住这道门：残留的 localStorage=1 在通道未启用时不会把
        页签放出来。不可用的原因放在行尾的 ? 图标里（始终可聚焦），不挂在
        禁用的控件上。 */ ''}
    <div class="ui-ctl-row${speechAvailable ? '' : ' disabled'}" id="show-speech-row"
         style="margin-top:14px">
      <span class="ui-ctl-host" id="show-speech-host"></span>
      <span class="ui-ctrl-label">显示语音页签</span>
      ${speechAvailable ? '' : '<span class="muted prov-pending" id="show-speech-pending">（需先启用 MiniMax 通道）</span>'}
      ${help('show-speech-help', speechHelpText(speechAvailable))}
    </div>
    ${/* 媒体页签两个独立开关，默认显示（没存过 = 显示，见 MEDIA_TAB_PREFS 上方说明）。 */ ''}
    <div class="ui-ctl-row" style="margin-top:14px">
      <span class="ui-ctl-host" id="show-video-host"></span>
      <span class="ui-ctrl-label">显示视频生成页签</span>
    </div>
    <div class="ui-ctl-row" style="margin-top:14px">
      <span class="ui-ctl-host" id="show-image-host"></span>
      <span class="ui-ctrl-label">显示图片生成页签</span>
    </div>
    <div class="ui-ctl-row ui-ctl-note" style="margin-top:8px">
      <span class="muted" style="font-size:12px">页签设置仅控制控制台展示</span>
      ${help('ui-tabs-help', '页签设置仅控制控制台展示，不影响 RunningHub / 语音 / 图片 / 视频接口和账号数据。'
        + '关掉页签后接口照常可用，只是控制台里没有入口。')}
    </div>
    <div class="ui-ctl-row ui-group-head" style="margin-top:24px">
      <div style="font-weight:600">通道</div>
      ${help('ui-providers-help', '关闭后禁止该通道调用，并隐藏其额度与签到；账号和模型配置都会保留。')}
    </div>
    ${/* 两列固定（用户 2026-11-30：「通道要不就分两列放就好，要不大多折行很丑」）。
        原来 auto-fill minmax(180px,1fr) 在 620px 弹窗里出 3 列、每列 180px，
        而通道名中位宽 200px+，27 个里 18 个折行（headless Chrome 实测）。
        两列每列 280px：全部单行，仅 Antigravity(292px) 超 12px 被截断——
        截断配 title 全名（下见 label），2 个截断 vs 18 个折行。

        每项是 Prism Checkbox（`#prov-check-<id>` 里挂载）；文字/问号/（需重启）
        都在控件外面，点文字要能切换——把整行做成 <label> 指向 host 里的
        input 会在 Prism 路径下失效（button[role=checkbox] 不是 labelable），
        所以用 data 属性 + 事件委托。 */ ''}
    <div class="prov-grid">
      ${providers.map(p => {
        // 没注册、又没有独立开关的通道（traepat / *intl）：勾不了，只给真实开法
        if (p.registered === false && !p.can_enable) {
          return `<div class="prov-static">
          <span class="prov-name muted">${esc(p.name)}</span>
          ${p.hint ? `<span class="prov-help" tabindex="0" role="img" aria-label="配置说明" data-tip="${esc(p.hint)}" data-tip-wrap="1">?</span>` : ''}
        </div>`;
        }
        const pending = p.registered === false;
        const disabled = p.id === 'codebuddy';
        return `
        <div class="prov-item${disabled ? ' disabled' : ''}" data-provider="${esc(p.id)}"
             data-provider-label="${esc(p.name)}"
             style="cursor:${disabled ? 'not-allowed' : 'pointer'}"
             title="${esc(p.name)}${disabled ? '（默认通道，不可关闭）' : (pending ? '（未启用，需重启）' : '')}">
          <span class="ui-ctl-host prov-check-host" id="prov-check-${esc(p.id)}"></span>
          <span class="prov-name">${esc(p.name)}</span>
          ${p.hint ? `<span class="prov-help" tabindex="0" role="img" aria-label="配置说明" data-tip="${esc(p.hint)}" data-tip-wrap="1" onclick="event.stopPropagation()">?</span>` : ''}
          ${pending ? '<span class="muted prov-pending">（需重启）</span>' : ''}
        </div>`;
      }).join('')}
    </div>
    <div class="muted" style="margin-top:8px;font-size:12px">标「未启用」的通道勾选后要重启（buddy restart）才注册；灰掉的通道没有独立开关，按它下面那行提示开。</div>
    <div class="gr-head">
      <div>
        <div style="font-weight:600">通用下游渠道</div>
        <div class="muted" style="font-size:12px;margin-top:4px">
          接入 OpenAI Chat Completions 或 Anthropic Messages 兼容网关；配置和密钥只保存在本机。
        </div>
      </div>
      <button type="button" class="primary" onclick="openGenericRelayForm()">添加渠道</button>
    </div>
    <div id="generic-relay-list" class="gr-list"><div class="muted">加载中…</div></div>`;
  mountUiSettingsControls(providers);
  if (typeof loadGenericRelays === 'function') {
    loadGenericRelays().catch(e => {
      const box = document.getElementById('generic-relay-list');
      if (box) box.innerHTML = `<div class="error">渠道列表加载失败：${esc(e.message)}</div>`;
    });
  }
}

/** 把设置弹窗里生成的空容器挂上 Prism 控件（Switch / Checkbox）。
 *  只在 openUiSettings 写完 innerHTML 后调用一次；host 的 DOM 只能交给挂载器。 */
function mountUiSettingsControls(providers) {
  const theme = document.documentElement.getAttribute('data-theme') || 'light';
  mountUiSettingControl('switch', document.getElementById('ui-theme-host'), {
    checked: theme === 'dark',
    ariaLabel: '深色模式',
    onChange: (on) => setTheme(on ? 'dark' : 'light'),
  });
  mountUiSettingControl('checkbox', document.getElementById('show-runninghub-host'), {
    checked: showRunningHub,
    ariaLabel: '显示 RunningHub 页签',
    onChange: (on) => setRunningHubVisible(on),
  });
  const speechCtl = mountUiSettingControl('checkbox', document.getElementById('show-speech-host'), {
    checked: showSpeech && speechAvailable,
    disabled: !speechAvailable,
    ariaLabel: '显示语音页签',
    onChange: (on) => setSpeechVisible(on),
  });
  const speechRow = document.getElementById('show-speech-row');
  if (speechRow) speechRow._speechCtl = speechCtl;
  // 媒体页签两个开关各自独立：一个的 onChange 只写自己的 localStorage 键。
  for (const p of MEDIA_TAB_PREFS) {
    mountUiSettingControl('checkbox', document.getElementById('show-' + p.tab + '-host'), {
      checked: mediaTabVisible[p.tab],
      ariaLabel: p.tab === 'video' ? '显示视频生成页签' : '显示图片生成页签',
      onChange: (on) => setMediaTabVisible(p.tab, on),
    });
  }
  for (const p of providers) {
    if (p.registered === false && !p.can_enable) continue;
    const host = document.getElementById(`prov-check-${p.id}`);
    if (!host) continue;
    mountUiSettingControl('checkbox', host, {
      checked: !!p.enabled,
      disabled: p.id === 'codebuddy',
      ariaLabel: p.name,
      onChange: (on) => toggleProvider(p.id, on),
    });
  }
  // 通道行：点文字/行空白也能切换（问号除外，它自己的 onclick 会 stopPropagation）。
  // host 里是 Prism 的 button[role=checkbox]，不是原生 input——不能靠 <label for>。
}

/** 设置弹窗（不是页面骨架）的点击委托：一次性绑在 document 上，关闭重开
 *  都不需要重绑。只处理「点到了带 data-provider 的行、且没点在控件/问号上」。 */
function setupUiSettingsDelegation() {
  if (typeof document === 'undefined' || !document.addEventListener) return;
  if (document.documentElement && document.documentElement._uiSettingsDelegation) return;
  if (document.documentElement) document.documentElement._uiSettingsDelegation = true;
  document.addEventListener('click', (e) => {
    const t = e.target;
    if (!t || !t.closest) return;
    const item = t.closest('.prov-item[data-provider]');
    if (!item || item.classList.contains('disabled')) return;
    // 点在控件本身上：Prism/原生 input 自己会切换，别重复触发
    if (t.closest('.ui-ctl-host') || t.closest('input,button,[role="checkbox"],[role="switch"]')) return;
    if (t.closest('.prov-help')) return;
    const host = item.querySelector('.prov-check-host');
    const ctl = host && host._uiCtl;
    if (ctl && typeof ctl.toggle === 'function') { ctl.toggle(); return; }
    const input = host && (host.querySelector('input[type="checkbox"]') || host.querySelector('[role="checkbox"]'));
    if (input) { try { input.click(); } catch (err) {} }
  });
}

syncRunningHubVisibility();
// 媒体页签：index.html 里不带 hidden（默认显示），这里读偏好后立刻同步一次。
// 偏好是同步读 localStorage，首帧之前就完成，不会先闪一下再消失。
_readMediaTabPrefs();
syncMediaTabVisibility();
// 语音页签默认按「隐藏」渲染，拿到通道状态后再决定是否显示；这样通道没开时
// 不会先闪一下再消失。
syncSpeechVisibility();
loadSpeechAvailability();
setupUiSettingsDelegation();

(function initGlobalTooltip() {
  const tip = document.createElement('div');
  tip.id = 'bp-tooltip';
  tip.setAttribute('role', 'tooltip');
  document.body.appendChild(tip);
  let describedTarget = null;
  // 鼠标与键盘可能同时落在同一按钮：任一路径仍在时都必须保留提示和描述关系。
  let hoveredTarget = null;
  let focusedTarget = null;

  function clearTip(target = describedTarget) {
    if (target && target.dataset.bpTooltipDescribed !== undefined) {
      const previous = target.dataset.bpTooltipDescribed;
      if (previous) target.setAttribute('aria-describedby', previous);
      else target.removeAttribute('aria-describedby');
      delete target.dataset.bpTooltipDescribed;
    }
    if (!target || target === describedTarget) describedTarget = null;
    tip.classList.remove('show');
  }

  // 选靶：优先 [data-tip]；**按钮只有原生 title 的也算**——原生 title 要悬停约 1 秒
  // 才出、还没样式，小 icon 按钮（▲▼ ✕ ✎ 置顶 …）用户看不出是什么操作
  // （2026-11-25 实报）。首次悬停把 title 迁成 data-tip 并删掉 title：之后走这套
  // 即时 + 带样式的 tooltip，也不会和原生 tooltip 重复弹。只认 <button>，表格
  // 单元格/长文本 span 上的 title 仍走原生（那些是补充信息，不是操作说明）。
  const PICK = '[data-tip], button[title]';
  function showTip(target) {
    if (!target.hasAttribute('data-tip') && target.hasAttribute('title')) {
      const t = target.getAttribute('title');
      if (t) target.setAttribute('data-tip', t);
      // title 是这些图标按钮唯一的可访问名称，迁移后须保留给读屏器。
      if (t && !target.hasAttribute('aria-label')) target.setAttribute('aria-label', t);
      target.removeAttribute('title');
    }
    const text = target.getAttribute('data-tip');
    if (!text) return;
    if (describedTarget && describedTarget !== target) clearTip(describedTarget);
    if (target.dataset.bpTooltipDescribed === undefined) {
      target.dataset.bpTooltipDescribed = target.getAttribute('aria-describedby') || '';
      target.setAttribute('aria-describedby', [target.dataset.bpTooltipDescribed, tip.id].filter(Boolean).join(' '));
    }
    describedTarget = target;
    tip.textContent = text;
    tip.classList.toggle('bp-tooltip-wrap', target.getAttribute('data-tip-wrap') === '1');
    tip.classList.add('show');
    const r = target.getBoundingClientRect();
    const tw = tip.offsetWidth;
    const th = tip.offsetHeight;
    let left = r.left + r.width / 2 - tw / 2;
    left = Math.max(8, Math.min(left, window.innerWidth - tw - 8));
    let top = r.top - th - 6;
    if (top < 8) top = r.bottom + 6;
    tip.style.left = left + 'px';
    tip.style.top = top + 'px';
  }
  function pickTipTarget(node) {
    return node && node.closest ? node.closest(PICK) : null;
  }
  // 焦点优先：鼠标移到别的按钮时，仍获焦的按钮必须继续拥有它的读屏描述。
  // 显式判 === false，兼容未实现 isConnected 的测试桩对象。
  function syncTip() {
    if (hoveredTarget && hoveredTarget.isConnected === false) hoveredTarget = null;
    if (focusedTarget && focusedTarget.isConnected === false) focusedTarget = null;
    const target = focusedTarget || hoveredTarget;
    if (target) showTip(target); else clearTip();
  }
  // 触屏/点击触发局部重绘后，旧节点会脱离文档；及时清理避免提示浮层悬空残留。
  document.addEventListener('click', () => {
    if ((hoveredTarget && hoveredTarget.isConnected === false)
        || (focusedTarget && focusedTarget.isConnected === false)
        || (describedTarget && describedTarget.isConnected === false)) {
      syncTip();
    }
  });
  document.addEventListener('mouseover', (e) => {
    const target = pickTipTarget(e.target);
    // 从同一按钮的图标/文字间移动不应闪烁或重复布局。
    if (target && !target.contains(e.relatedTarget)) {
      hoveredTarget = target;
      syncTip();
    }
  });
  document.addEventListener('mouseout', (e) => {
    const target = pickTipTarget(e.target);
    if (target && !target.contains(e.relatedTarget) && hoveredTarget === target) {
      hoveredTarget = null;
      syncTip();
    }
  });
  // title 被迁走后原生浏览器提示不会再覆盖焦点用户，必须同步保留键盘路径。
  document.addEventListener('focusin', (e) => {
    const target = pickTipTarget(e.target);
    if (target) {
      focusedTarget = target;
      syncTip();
    }
  });
  document.addEventListener('focusout', (e) => {
    const target = pickTipTarget(e.target);
    if (target && !target.contains(e.relatedTarget) && focusedTarget === target) {
      focusedTarget = null;
      syncTip();
    }
  });
  // Esc 收起提示。键盘用户 Tab 到 ? 图标后，提示会一直挂着（焦点还在），
  // 没有别的办法让它消失；Esc 是这类浮层的通用退出键。
  // 只在「提示正因焦点而显示」时处理：鼠标悬停态移开即消失，不需要 Esc。
  //
  // 这里要 stopImmediatePropagation（不是 stopPropagation）：本监听器和
  // app_run_test.js 里「Esc 关弹窗」的那个**都挂在 document 上**，是同一节点的
  // 两个监听器。stopPropagation 只拦「传到别的节点」，拦不住同一节点上的后续
  // 监听器——实测过用 stopPropagation 时弹窗照样被关。本监听器注册在 app.js，
  // 早于 app_run_test.js，所以能拦在它前面。拦下之后 Esc 分层生效：第一次关
  // 提示，第二次才关弹窗；否则用户只想关掉挡字的提示，却把整个设置弹窗弄没了。
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape' || !focusedTarget) return;
    const target = focusedTarget;
    focusedTarget = null;
    // Esc 关闭当前提示；同一图标仍被悬停时，不应立即从悬停状态把它重新打开。
    if (hoveredTarget === target) hoveredTarget = null;
    syncTip();
    // 焦点留在图标上的话，下一次 Tab 回来或读屏器重新聚焦都会让提示再弹出。
    try { target.blur(); } catch (err) {}
    e.stopImmediatePropagation();
  });
})();
// 范围选择器仅在总览/请求日志页有意义
const RANGE_TABS = new Set(['overview', 'log']);
function switchTab(name) {
  // 与页签显隐一致：隐掉的页签不能被 hash / 记忆值直接切进去，否则用户看到
  // 一个「没有对应页签的页面」。语音要两道门都过才算可用。
  if (!TABS.includes(name)
      || (name === 'runninghub' && !showRunningHub)
      || (name === 'speech' && !(showSpeech && speechAvailable))
      // 媒体页签被用户关掉时同样切不进去（mediaTabVisible 在脚本加载时已填好）
      || (mediaTabVisible[name] === false)) name = 'overview';
  for (const b of document.querySelectorAll('.tab'))
    b.classList.toggle('active', b.dataset.tab === name);
  for (const s of document.querySelectorAll('.page'))
    s.classList.toggle('active', s.id === 'page-' + name);
  // 单一范围组件：移动到当前页顶部的挂载点；非范围页则隐藏
  const rb = document.getElementById('rangebar');
  const slot = RANGE_TABS.has(name)
    && document.querySelector('#page-' + name + ' .range-slot');
  if (slot) { slot.appendChild(rb); rb.classList.add('show'); }
  else { rb.classList.remove('show'); }
  const url = new URL(location.href);
  url.hash = name;
  history.replaceState(null, '', url.pathname + url.search + url.hash);
  try { localStorage.setItem('bp-tab', name); } catch (e) {}
  refreshStickyVars();
  if (typeof syncPatStatusAuto === 'function') syncPatStatusAuto();  // 进/离额度页 → 起停模型负载自动刷新
  if (typeof syncNextTimeAuto === 'function') syncNextTimeAuto();   // 同上：起停打卡倒计时（离开即停，不空转）
  if (typeof syncProcessStatsAuto === 'function') syncProcessStatsAuto();  // 总览页资源卡轮询（离开即停）
  if (name === 'speech' && typeof speechInit === 'function') speechInit();  // 语音页懒初始化
  if ((name === 'video' || name === 'image') && typeof mediaInit === 'function')
    mediaInit(name);  // 媒体页懒初始化（拉 /health 与模型目录）
  if (typeof mediaLeave === 'function' && name !== 'video' && name !== 'image')
    mediaLeave();  // 离开媒体页停掉视频轮询，回来可重试

  // 懒加载：进入页签时补齐该页所需数据，拉回后 render() 会渲染该页
  loadData(dataForTab(name)).catch(() => {});
}
document.querySelectorAll('.tab').forEach(
  b => b.addEventListener('click', () => switchTab(b.dataset.tab)));

// ---- 操作 ----
