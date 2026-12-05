// ---- 日期范围选择器 ----
// RANGE.q 记录当前快捷键（如 'd14'）；手改起止日期后 q 置空、退化为自定义区间。
// 数据保留 30 天，故起止限制在 [今天-29, 今天]。
function ymd(d) {
  const p = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}
function dayOffsetStr(off) {
  const d = new Date(); d.setHours(12, 0, 0, 0); d.setDate(d.getDate() + off);
  return ymd(d);
}
const QUICK_RANGES = [
  { key: 'today', label: '今天', from: 0, to: 0 },
  { key: 'yest', label: '昨天', from: -1, to: -1 },
  { key: 'd3', label: '3 天', from: -2, to: 0 },
  { key: 'd7', label: '7 天', from: -6, to: 0 },
  { key: 'd14', label: '14 天', from: -13, to: 0 },
  { key: 'd30', label: '30 天', from: -29, to: 0 },
];
function rangeFromQuick(q) {
  const r = QUICK_RANGES.find(x => x.key === q);
  return r ? { start: dayOffsetStr(r.from), end: dayOffsetStr(r.to), q } : null;
}
function validDateParam(value) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value || '')) return false;
  const d = new Date(value + 'T12:00:00');
  return !Number.isNaN(d.getTime()) && ymd(d) === value;
}
function rangeFromUrl(params) {
  const quick = params.get('range');
  const quickRange = quick && rangeFromQuick(quick);
  if (quickRange) return quickRange;
  const start = params.get('start'), end = params.get('end');
  if (!validDateParam(start) || !validDateParam(end) || start > end) return null;
  return { start, end };
}
const INITIAL_URL_PARAMS = new URLSearchParams(location.search);
const URL_RANGE = rangeFromUrl(INITIAL_URL_PARAMS);
let RANGE = URL_RANGE || rangeFromQuick('today');
if (!URL_RANGE) {
  try {
    const s = JSON.parse(localStorage.getItem('bp-range') || 'null');
    if (s && s.q) { const r = rangeFromQuick(s.q); if (r) RANGE = r; }
    else if (s && validDateParam(s.start) && validDateParam(s.end) && s.start <= s.end)
      RANGE = { start: s.start, end: s.end };
  } catch (e) {}
}
function persistRange() {
  try {
    localStorage.setItem('bp-range',
      JSON.stringify(RANGE.q ? { q: RANGE.q } : { start: RANGE.start, end: RANGE.end }));
  } catch (e) {}
}
function inRange(dateStr) { return dateStr >= RANGE.start && dateStr <= RANGE.end; }
function tsInRange(ts) { const d = ymd(new Date(ts * 1000)); return d >= RANGE.start && d <= RANGE.end; }
function rangeLabel() {
  const q = QUICK_RANGES.find(x => x.key === RANGE.q);
  return q ? q.label : `${RANGE.start} → ${RANGE.end}`;
}
function renderRangeQuick() {
  document.getElementById('rb-quick').innerHTML = QUICK_RANGES.map(r =>
    `<button class="rb-btn${RANGE.q === r.key ? ' active' : ''}" data-q="${r.key}">${r.label}</button>`).join('');
  const s = document.getElementById('rb-start'), e = document.getElementById('rb-end');
  s.min = e.min = dayOffsetStr(-29); s.max = e.max = dayOffsetStr(0);
  s.value = RANGE.start; e.value = RANGE.end;
}
function rerenderRange() { if (STATS) render(); }
document.getElementById('rb-quick').addEventListener('click', ev => {
  const b = ev.target.closest('.rb-btn'); if (!b) return;
  RANGE = rangeFromQuick(b.dataset.q); persistRange(); syncUrlFromState();
  RECENT_PAGE = 1; renderRangeQuick(); rerenderRange();
});
function onDateInput() {
  let s = document.getElementById('rb-start').value, e = document.getElementById('rb-end').value;
  if (!s || !e) return;
  if (s > e) { const t = s; s = e; e = t; }
  RANGE = { start: s, end: e }; // 手改起止 → 脱离快捷选项
  persistRange(); syncUrlFromState();
  RECENT_PAGE = 1; renderRangeQuick(); rerenderRange();
}
document.getElementById('rb-start').addEventListener('change', onDateInput);
document.getElementById('rb-end').addEventListener('change', onDateInput);

// ---- 请求日志快速筛选（通道 / 模型 / 客户端）----
// 点一次选中、再点取消；组内多选 = OR，组与组之间 = AND；全不选 = 不筛。
// 通道/模型候选从当前日期范围有流量的数据动态生成（RANGE_MODELS）；
// 客户端候选来自日志接口返回的 RANGE_CLIENTS（该维度统计里没有，只能从日志行收集）。
const LOG_FILTERS = {
  provider: new Set((INITIAL_URL_PARAMS.get('provider') || '').split(',').filter(Boolean)),
  model: new Set((INITIAL_URL_PARAMS.get('model') || '').split(',').filter(Boolean)),
  client: new Set((INITIAL_URL_PARAMS.get('client') || '').split(',').filter(Boolean)),
  account: new Set((INITIAL_URL_PARAMS.get('account') || '').split(',').filter(Boolean)),
};

// 「只看异常」开关。与上面四组白名单**不是同一类**：白名单是「从这些值里选」，
// 这是个布尔谓词，所以单独一个变量、单独渲染成一行，不进 LOG_FILTERS。
// 判据在后端（core.metrics.is_error：status>=400 或 error 非空），前端只传参
// ——在前端按 status 自己筛会漏掉「网关把上游异常折成 200+error」那类。
let LOG_ONLY_ERROR = INITIAL_URL_PARAMS.get('only_error') === '1';

// 日期范围与请求日志筛选写进 query，刷新/复制链接后仍能恢复当前视图。
// 保留其它 query 参数和 hash（tab 仍由现有 hash 机制管理）。
function syncUrlFromState() {
  const url = new URL(location.href);
  for (const key of ['range', 'start', 'end']) url.searchParams.delete(key);
  if (RANGE.q) url.searchParams.set('range', RANGE.q);
  else {
    url.searchParams.set('start', RANGE.start);
    url.searchParams.set('end', RANGE.end);
  }
  for (const key of ['provider', 'model', 'client', 'account']) {
    url.searchParams.delete(key);
    if (LOG_FILTERS[key].size)
      url.searchParams.set(key, [...LOG_FILTERS[key]].sort().join(','));
  }
  // 只写 '1'，不写 '0'：默认态不该在 URL 里留一条无意义参数
  url.searchParams.delete('only_error');
  if (LOG_ONLY_ERROR) url.searchParams.set('only_error', '1');
  history.replaceState(null, '', url.pathname + url.search + url.hash);
}

// 筛选区折叠状态（默认收起超过一行的部分）。存模块变量而非 DOM：整页每 30s
// 重建 innerHTML + 每次点按钮都重渲本函数，挂 DOM 上的状态会被冲掉。
let LOG_FILTERS_OPEN = false;

function renderLogFilters() {
  const el = document.getElementById('log-filters');
  if (!el) return;
  // 过滤空串：后端会给 dumate 补「账号级每日消耗」的合成桶（model 留空、
  // count=0，见 queries._inject_dumate_credits），空模型名不是合法筛选项——
  // 放进去就是列表里一个空白按钮。
  const provs = [...new Set(RANGE_MODELS.map(m => m.provider).filter(Boolean))];
  const models = [...new Set(RANGE_MODELS.map(m => m.model).filter(Boolean))];
  const clients = RANGE_CLIENTS;
  const accounts = LOG_FILTERS.provider.size ? RANGE_ACCOUNTS : [];
  const btn = (kind, val, inner) =>
    `<button class="rb-btn${LOG_FILTERS[kind].has(val) ? ' active' : ''}" data-kind="${kind}" data-val="${esc(val)}">${inner}</button>`;
  // 各组占一行（.lf-row）：组名徽章 + 该组按钮；空组整行不渲染
  const row = (label, buttons) =>
    buttons.length ? `<div class="lf-row"><span class="lf-label">${label}</span>${buttons.join('')}</div>` : '';
  // 内容放进 .lf-main，外面包一层 .lf-clip（限高）与展开按钮。折叠与否由
  // syncLogFilterFold 按**实际高度**判定——模型多寡决定要不要按钮，不能按
  // 条数硬算（窄屏 / 长模型名都会让同一批按钮高低不同）。
  //
  // 「只看异常」刻意放在 .lf-clip **外面**（不会被「更多筛选」折起来）：它是最
  // 常用的一个开关，被折进去等于没有——用户点了异常还得再展开一次。同时它是
  // 唯一「反向」的控件（其余都是白名单多选），混在那些按钮里也难认。
  //
  // 但它**不单独占一行**（2026-11-29 用户：「只看异常，为什么单独一行」）。
  // 原来它渲染成一个独立的 .lf-errbar 块，把工具区从两行撑到三行；而日期行
  // 右侧实测空着 528px、这个按钮只占 92px——放得下却空着。现在由 CSS 把它
  // 定位到日期那一行的右端（见 style.css 的 .log-filters），DOM 上仍留在
  // .lf-clip 之外，两个约束都不破。
  const errBtn =
    `<button type="button" class="rb-btn err-toggle${LOG_ONLY_ERROR ? ' active' : ''}"` +
    ` data-only-error="1" title="只显示失败请求：上游返回 4xx/5xx，或网关把上游异常折成 200 但 error 字段非空">` +
    `⚠ 只看异常</button>`;
  el.innerHTML =
    `<div class="lf-clip${LOG_FILTERS_OPEN ? ' open' : ''}" data-lffold="log">` +
      `<div class="lf-main">` +
        row('通道', provs.map(p => btn('provider', p,
          `<i class="lf-dot" style="background:${pcolor(p)}"></i>${esc(p)}`))) +
        row('账号', accounts.map(a => btn('account', a.id, esc(a.name || a.id)))) +
        row('模型', models.map(m => btn('model', m, esc(m)))) +
        row('客户端', clients.map(c => btn('client', c, esc(c)))) +
      `</div>` +
    `</div>` +
    `<button type="button" class="rb-btn lf-more" data-lffold="log" onclick="toggleLogFilterFold()" hidden></button>`;
  // 「只看异常」写进日期行的右侧旁槽（#log-toolbar-aside，在 index.html 里，
  // 与 .range-slot 同一行）。**不是**写进 #log-filters 内部：那样它会坐进
  // 折叠区、或者又独占一行——两种都被用户否掉了（2026-11-29）。
  // 旁槽可能不存在（老页面/裁剪过的 DOM），此时退回 #log-filters 内部，
  // 保证开关至少还能用，不至于「按钮凭空消失」。
  const aside = document.getElementById('log-toolbar-aside');
  if (aside) {
    // 刷新是常驻操作，筛选重渲不能把它从 innerHTML 里抹掉。
    aside.innerHTML = `<button type="button" class="rb-btn" id="global-refresh" onclick="loadAll(true)">↻ 刷新</button>` + errBtn;
  } else el.insertAdjacentHTML('afterbegin', `<div class="lf-errbar">${errBtn}</div>`);
  syncLogFilterFold();
}

// 按实际高度决定裁不裁、按钮露不露。上限来自 CSS 变量 --lffold-max（一行高），
// 两边共用一个数——改了 CSS 忘了 JS 就会出现「已经裁了但按钮不出现」的死角。
function syncLogFilterFold() {
  const box = document.querySelector('.lf-clip[data-lffold="log"]');
  if (!box) return;
  const open = LOG_FILTERS_OPEN;
  const limit = parseFloat(getComputedStyle(box).getPropertyValue('--lffold-max')) || 34;
  const clipped = !open && box.scrollHeight > limit + 1;
  box.classList.toggle('open', open);
  box.classList.toggle('clipped', clipped);
  const btn = document.querySelector('.lf-more[data-lffold="log"]');
  if (btn) {
    const show = open || clipped;
    btn.hidden = !show;
    btn.textContent = open ? '收起 ▴' : '更多筛选 ▾';
  }
}

function toggleLogFilterFold() {
  LOG_FILTERS_OPEN = !LOG_FILTERS_OPEN;
  syncLogFilterFold();
}
// 事件委托挂在 .log-toolbar 这**共同父节点**上，而不是 #log-filters：
// 「只看异常」按钮渲染在日期那一行的右侧旁槽（#log-toolbar-aside），它在
// #log-filters 之外——还挂原来的容器就收不到它的点击（用户点了没反应，
// 而且因为按钮是 <button>，连默认行为都没有，看着就是「坏了」）。
document.querySelector('.log-toolbar').addEventListener('click', ev => {
  const b = ev.target.closest('.rb-btn'); if (!b) return;
  // 「只看异常」复用 .rb-btn 的样式，所以它也会命中上面这行。**按 dataset
  // 分支而不是再调一次 closest('[data-only-error]')**：后者在查到普通筛选
  // 按钮时也要多走一次选择器匹配，而且一旦 closest 的实现/桩不理会选择器
  // （测试里常见），普通筛选会被误当成异常开关，表现为「点通道没反应」。
  if (b.dataset.onlyError) {
    LOG_ONLY_ERROR = !LOG_ONLY_ERROR;
    syncUrlFromState();
    RECENT_PAGE = 1;
    renderLogFilters();
    renderRecent();
    return;
  }
  const kind = b.dataset.kind;
  const set = LOG_FILTERS[kind];
  // 认不出 kind 就别动状态：多选组不存在时往下走会 `set.has` 抛 TypeError，
  // 整块筛选区从此点不动。
  if (!set) return;
  const v = b.dataset.val;
  if (set.has(v)) set.delete(v); else set.add(v);
  if (kind === 'provider' && !LOG_FILTERS.provider.size) {
    LOG_FILTERS.account.clear();
    RANGE_ACCOUNTS = [];
  }
  syncUrlFromState();
  RECENT_PAGE = 1;
  renderLogFilters();
  renderRecent();
});

// 由 STATS.model_daily 按所选范围过滤 + 按（通道/模型）聚合，
// 结构与后端 STATS.models 一致（供 Top10、平均耗时图、悬停共用）。
let RANGE_MODELS = [];
// 客户端筛选候选（按出现次数降序），由 /ui/api/logs 响应带回（见 renderRecent）。
let RANGE_CLIENTS = [];
// 账号筛选候选（[{id, name}, ...]），选中通道时由 /ui/api/logs 响应带回。
let RANGE_ACCOUNTS = [];
// 只统计**真实有请求**的桶：count=0 的桶是「该渠道当天的账号级积分」，不是某个
// 模型的请求——前端为补上 dumate 的积分图，后端会往 model_daily 里塞
// {provider:'dumate', model:'', count:0} 的合成桶（见 queries._inject_dumate_credits）。
// 让它们进 RANGE_MODELS 会污染所有按流量口径的视图：耗时图/型号占比/Top10 里凭空
// 多出一个空模型名行、筛选区多一个空白按钮（2026-11-01 回归）。积分图直接读原始
// model_daily，不受这里影响。
function modelsInRange() {
  const md = (STATS && STATS.model_daily) || [];
  const per = new Map();
  for (const b of md) {
    if (!inRange(b.date) || !b.count) continue;
    const k = b.provider + '/' + b.model;
    let e = per.get(k);
    if (!e) {
      e = { provider: b.provider, model: b.model, count: 0, errors: 0, _sum: 0,
            duration_ms_max: 0, prompt_tokens: 0, completion_tokens: 0, last_ts: 0 };
      per.set(k, e);
    }
    e.count += b.count; e.errors += b.errors; e._sum += b.duration_ms_sum;
    e.duration_ms_max = Math.max(e.duration_ms_max, b.duration_ms_max);
    e.prompt_tokens += b.prompt_tokens; e.completion_tokens += b.completion_tokens;
    e.last_ts = Math.max(e.last_ts, b.last_ts || 0);
  }
  const out = [...per.values()].map(e => {
    e.avg_ms = e.count ? Math.round(e._sum / e.count) : 0; delete e._sum; return e;
  });
  out.sort((a, b) => b.count - a.count);
  return out;
}
