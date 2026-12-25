// ---- 本机服务进程资源（CPU / 常驻内存 / 采样状态）----
// 数据来自 /ui/api/overview 的 process 字段（core/process_stats.py）。
// 只展示 Buddy Proxy Python 服务进程自身；WorkBuddy 桌面应用是另一个进程树，
// 不混算（口径也写在 index.html 区块副标题里）。
//
// 采集不可用（平台不支持/读取失败/数据过期）时一律显示「不可用/—」，
// 绝不能把缺失值画成 0% 或 0 MB——「采不到」和「真的占用为零」是两回事。
const PROC_STATUS_TEXT = {
  ok: '采样正常',
  warming: '首次采样中',
  stale: '采样数据过期',
  unavailable: '采集不可用',
};
function _procClock(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  const p = n => String(n).padStart(2, '0');
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}
function renderProcessStats(p) {
  const el = document.getElementById('process-cards');
  if (!el) return;
  if (p === undefined) {
    p = (typeof OVERVIEW !== 'undefined' && OVERVIEW && OVERVIEW.process) || null;
  }
  if (!p) {
    el.innerHTML = '<div class="empty">暂无采样数据</div>';
    return;
  }

  const status = p.status || (p.available === false ? 'unavailable' : 'warming');
  const statusText = PROC_STATUS_TEXT[status] || PROC_STATUS_TEXT.unavailable;
  const unavailable = status === 'unavailable' || p.available === false;
  const stale = status === 'stale';
  const warming = status === 'warming';

  // CPU：后端按采样窗口给单核百分比（多核满载可 >100%）。warming 时没有基线，
  // 显示「采样中」而不是 0.0%。
  const cpuHtml = unavailable
    ? '<small>采集不可用</small>'
    : (p.cpu_percent == null
        ? '<small>采样中…</small>'
        : `${p.cpu_percent.toFixed(1)}<small>% · 单核口径</small>`);

  const rssHtml = unavailable
    ? '<small>采集不可用</small>'
    : (p.rss_mb == null
        ? '<small>采样中…</small>'
        : `${p.rss_mb.toFixed(1)}<small> MB · 当前常驻</small>`);

  // 采样状态卡：状态必须同时有文字和色点，不只靠颜色区分（dataviz 可访问性）。
  let statusDetail;
  if (unavailable) {
    statusDetail = '<small>本机采集失败，不影响代理运行</small>';
  } else if (stale) {
    statusDetail = `<small>数据已过期 · ${p.age_seconds ?? '—'}s 未更新</small>`;
  } else if (warming) {
    statusDetail = `<small>后台每 ${p.interval_seconds ?? 2}s 采样，稍候刷新</small>`;
  } else {
    const age = p.age_seconds == null ? '' : ` · ${p.age_seconds}s 前`;
    statusDetail = `<small>${p.interval_seconds ?? 2}s 窗口${age} · 更新 ${_procClock(p.sampled_at)}</small>`;
  }

  const dotCls = unavailable ? ' off' : (stale ? ' warn' : (warming ? ' pending' : ''));
  el.innerHTML = `
    <div class="card">
      <div class="k">CPU 占用</div>
      <div class="v proc-v">${cpuHtml}</div>
    </div>
    <div class="card">
      <div class="k">常驻内存</div>
      <div class="v proc-v">${rssHtml}</div>
    </div>
    <div class="card">
      <div class="k">采样状态</div>
      <div class="v proc-v proc-status"><span class="dot${dotCls}"></span>${esc(statusText)}</div>
      ${statusDetail}
    </div>`;
}

// 总览只显示当前范围的决策信息；趋势在用户打开后才计算。
function renderTrafficTrend() {
  renderDailyFoldSummary();
  if (document.getElementById('overview-daily').open) renderDaily();
}
function renderOverviewTraffic() {
  const rows = (STATS.daily || []).filter(d => inRange(d.date));
  const total = rows.reduce((s, d) => s + (d.total || 0), 0);
  const errors = rows.reduce((s, d) => s + (d.errors || 0), 0);
  const tokens = RANGE_MODELS.reduce((s, m) => s + (m.prompt_tokens || 0) + (m.completion_tokens || 0), 0);
  document.getElementById('overview-traffic-summary').innerHTML =
    `<span><b>${fmtNum(total)}</b> 次尝试</span><span><b>${errors}</b> 次错误</span>` +
    `<span>成功率 <b>${total ? ((total - errors) / total * 100).toFixed(1) + '%' : '—'}</b></span>` +
    `<span><b>${fmtNum(tokens)}</b> tokens</span>`;
}
function routingUsageRows(models, order) {
  const per = new Map();
  for (const m of models) {
    if (!m.count) continue;
    let row = per.get(m.model);
    if (!row) per.set(m.model, row = {model: m.model, count: 0, providers: []});
    row.count += m.count;
    row.providers.push({provider: m.provider, count: m.count});
  }
  // 按调用次数倒序（用户 2026-12-06 要求）。之前按「模型顺序」里的配置优先，
  // 配置顺序靠前但几乎没人用的模型会排在前面，读起来像热度排序又不是。
  // 次数相同再按模型名稳定排序，避免 30s 轮询时同一组卡片来回跳。
  return [...per.values()]
    .sort((a, b) => b.count - a.count || a.model.localeCompare(b.model))
    .map(r => {
      r.providers.sort((a, b) => b.count - a.count);
      return r;
    });
}
function renderRoutingUsage() {
  const el = document.getElementById('chart-routing');
  const rows = routingUsageRows(RANGE_MODELS, ORDER);
  el.innerHTML = rows.length ? rows.map(r => `<div class="overview-model-card">
    <div class="overview-model-head"><b class="mono">${esc(r.model)}</b><span>${fmtNum(r.count)} 次</span></div>
    <div class="overview-share-bar">${r.providers.map(p =>
      `<span style="width:${p.count / r.count * 100}%;background:${pcolor(p.provider)}" title="${esc(p.provider)} · ${p.count} 次"></span>`).join('')}</div>
    <div class="overview-shares">${r.providers.map(p =>
      `<span><i style="background:${pcolor(p.provider)}"></i>${esc(p.provider)} <b>${(p.count / r.count * 100).toFixed(1)}%</b> <small>${fmtNum(p.count)} 次</small></span>`).join('')}</div>
    </div>`).join('') : '<div class="empty">范围内暂无模型调用</div>';
}
// 资源卡只在总览页可见时轮询：后台采样本身每 2s 一次（core/process_stats），
// 前端 5s 取一次缓存快照即可，CPU 窗口由后端采样线程推进，不依赖页面请求。
// 不并入 loadAll：现有契约钉住「总览页不参与 5s 轮询」，而资源数据走独立轻量
// 端点 /ui/api/process（避免轮询时重跑全部通道 health）。
let PROC_STATS_TIMER = null;
const PROC_STATS_REFRESH_MS = 5000;
function processStatsAutoActive() {
  const page = document.getElementById('page-overview');
  return !!page && page.classList.contains('active')
    && document.visibilityState === 'visible';
}
async function refreshProcessStats() {
  if (!processStatsAutoActive()) { syncProcessStatsAuto(); return; }
  try {
    const p = await api('/ui/api/process');
    if (!p) return;
    // 同步回 OVERVIEW：之后整页 render() 不会把轮询结果覆盖回旧值。
    if (typeof OVERVIEW !== 'undefined' && OVERVIEW) {
      OVERVIEW = Object.assign({}, OVERVIEW, {process: p});
    }
    renderProcessStats(p);
  } catch (e) {
    // 静默保留上一帧；首次数据由 /ui/api/overview 随首屏给出，失败不打扰。
  }
}
function syncProcessStatsAuto() {
  if (processStatsAutoActive()) {
    if (!PROC_STATS_TIMER) {
      PROC_STATS_TIMER = setInterval(refreshProcessStats, PROC_STATS_REFRESH_MS);
    }
  } else if (PROC_STATS_TIMER) {
    clearInterval(PROC_STATS_TIMER);
    PROC_STATS_TIMER = null;
  }
}
// typeof 保护：本文件会被 node 切片测试直接 eval（无 document），顶层不能裸引用。
if (typeof document !== 'undefined') {
  document.addEventListener('visibilitychange', syncProcessStatsAuto);
}

function openCreditsTrend() {
  hideChartTip();
  renderCreditsDaily();
  document.getElementById('credits-trend-dialog').showModal();
}
const creditsTrendDialog = typeof document !== 'undefined' && document.getElementById('credits-trend-dialog');
if (creditsTrendDialog) creditsTrendDialog.addEventListener('close', () => {
  hideChartTip();
  const tip = document.getElementById('chart-tip');
  if (tip) document.body.appendChild(tip);
});
