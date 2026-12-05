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
  // 顺序键可能带归属通道前缀，展示的是实际模型而不是逻辑路由组；共享目标不重复计数。
  const names = [];
  for (const item of (order && order.items) || []) {
    const key = String(item.model || '');
    const name = key.includes('/') ? key.slice(key.indexOf('/') + 1) : key;
    if (per.has(name) && !names.includes(name)) names.push(name);
  }
  const remaining = [...per.keys()].filter(n => !names.includes(n))
    .sort((a, b) => per.get(b).count - per.get(a).count);
  return [...names, ...remaining].map(n => {
    const r = per.get(n);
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
