// ---- 模型平均耗时对比：同一模型在各通道的分组柱状图（纯 SVG）----
// 模型平均耗时图：x 轴为通道，柱为各模型；LATENCY_MODEL = null → 各模型并列，否则只看该模型
let LATENCY_MODEL = null;
// renderLatency 产出的视图数据（供 mousemove tooltip 读取）
let LATENCY_DATA = null;
function renderLatency() {
  const models = RANGE_MODELS;
  const el = document.getElementById('chart-latency');
  if (!models.length) {
    el.innerHTML = '<div class="empty">范围内暂无请求数据</div>';
    document.getElementById('legend-latency').innerHTML = '';
    LATENCY_DATA = null;
    return;
  }
  const providers = [...new Set(models.map(m => m.provider))];
  // 按模型聚合跨通道数据，取请求量前 8（与模型 Top10 口径一致）
  const byModel = new Map();
  for (const m of models) {
    const e = byModel.get(m.model) || { total: 0, provs: {} };
    e.total += m.count;
    e.provs[m.provider] = m;
    byModel.set(m.model, e);
  }
  // 按平均耗时正序（用户 2026-12-06 要求）：最快的排前面，一眼看出哪个模型/通道
  // 最慢。耗时相同再按请求量倒序，保证轮询时顺序稳定。
  const avgOf = e => {
    let ms = 0, n = 0;
    for (const m of Object.values(e.provs)) {
      if (!m.count) continue;
      ms += (m.avg_ms || 0) * m.count;
      n += m.count;
    }
    return n ? ms / n : 0;
  };
  const top = [...byModel.entries()]
    .sort((a, b) => avgOf(a[1]) - avgOf(b[1]) || b[1].total - a[1].total);
  const topNames = top.map(([n]) => n);
  // 数据刷新后所选模型可能已无请求，自动退回“全部”
  if (LATENCY_MODEL && !topNames.includes(LATENCY_MODEL)) LATENCY_MODEL = null;
  const filt = LATENCY_MODEL;
  const shown = filt ? [filt] : topNames;
  // 模型固定 8 色板（柱色区分模型；通道色仍用于请求趋势图）
  const MCOLORS = ['#5b8def', '#e5a54b', '#4fc48f', '#e06c9f', '#9a7be0', '#4fb8d8', '#c9d05a', '#e07b5b'];
  const mcolor = new Map(topNames.map((n, i) => [n, MCOLORS[i % MCOLORS.length]]));
  LATENCY_DATA = { providers, topNames, byModel, mcolor };
  // 每组为实际模型留最小柱宽和间距；密集数据横向滚动，不能跨组挤到相邻热区。
  const groupWidth = Math.max(100, ...providers.map(p =>
    shown.filter(name => byModel.get(name).provs[p]).length * 8 + 20));
  const W = Math.max(1100, 54 + providers.length * groupWidth);
  const H = 250, padL = 46, padB = 24, padT = 18;
  const base = H - padB;
  const max = Math.max(1, ...providers.flatMap(p =>
    shown.map(n => (byModel.get(n).provs[p] || {}).avg_ms || 0)));
  const slot = providers.length ? (W - padL - 8) / providers.length : 1;
  // 线性坐标会让一个分钟级请求压平所有秒级柱；统一用 log1p 压缩，轴与真实数字仍明确。
  const heightOf = ms => Math.log1p(Math.max(0, ms) / 1000) / Math.log1p(max / 1000) * (base - padT);

  let svg = `<svg viewBox="0 0 ${W} ${H}" style="width:100%;min-width:${W > 1100 ? W : 600}px;height:auto">`;
  // 先铺分组淡底色，再画横向网格线，避免底色把网格线遮断（有的有横线、有的没有）。
  providers.forEach((p, i) => {
    const x0 = padL + i * slot;
    if (i % 2) {
      svg += `<rect x="${x0 + 3}" y="${padT}" width="${Math.max(0, slot - 6)}" height="${base - padT}" fill="var(--card2)" fill-opacity="0.55" rx="6"/>`;
    }
  });
  for (let i = 0; i <= 4; i++) {
    const y = base - (base - padT) * i / 4;
    svg += `<line x1="${padL}" y1="${y}" x2="${W-4}" y2="${y}" stroke="var(--line)" stroke-width="1"/>` +
           `<text x="${padL-6}" y="${y+4}" fill="var(--muted)" font-size="11" text-anchor="end">${fmtMs(Math.round(Math.expm1(Math.log1p(max / 1000) * i / 4) * 1000))}</text>`;
  }
  providers.forEach((p, i) => {
    const x0 = padL + i * slot;
    if (i) svg += `<line x1="${x0}" x2="${x0}" y1="${padT}" y2="${base}" stroke="var(--line-soft)" stroke-dasharray="3 4"/>`;
    const localNames = shown.filter(name => byModel.get(name).provs[p]);
    const n = localNames.length;
    const inner = slot - 14;
    const bw = Math.min(38, Math.max(5, (inner - (n - 1) * 3) / n));
    const xStart = x0 + (slot - (n * bw + (n - 1) * 3)) / 2;
    // 组内最慢的模型标数值；单模型视图每根都标
    let slowest = null;
    for (const name of shown) {
      const m = byModel.get(name).provs[p];
      if (m && (!slowest || m.avg_ms > slowest.avg_ms)) slowest = m;
    }
    localNames.forEach((name, k) => {
      const m = byModel.get(name).provs[p];
      if (!m) return;
      const h = heightOf(m.avg_ms);
      const x = xStart + k * (bw + 3);
      const y = base - h;
      svg += `<rect data-latency-provider="${esc(p)}" x="${x}" y="${y}" width="${bw}" height="${h}" fill="${mcolor.get(name)}" rx="2"/>`;
      if (n === 1 || m === slowest)
        svg += `<text x="${x + bw/2}" y="${Math.max(10, y - 4)}" fill="var(--text)" font-size="10.5" font-weight="600" text-anchor="middle">${fmtMs(m.avg_ms)}</text>`;
    });
    svg += `<text x="${x0 + slot/2}" y="${H - 6}" fill="var(--muted)" font-size="11.5" text-anchor="middle">${esc(p)}</text>`;
    // 整列悬停热区：移入即显示该通道下各模型耗时明细
    svg += `<rect class="hitzone" data-p="${esc(p)}" x="${x0}" y="${padT}" width="${slot}" height="${base - padT}" fill="transparent"/>`;
  });
  svg += '</svg>';
  el.innerHTML = svg;

  // 图例（可点选）：全部 + 请求量前 8 的模型（点模型只看它）
  const items = [`<span class="legend-item${filt ? '' : ' active'}" data-model="" title="点击显示所有模型">全部</span>`]
    .concat(topNames.map(n =>
      `<span class="legend-item${filt === n ? ' active' : ''}" data-model="${esc(n)}" title="只显示 ${esc(n)}">
         <i style="background:${mcolor.get(n)}"></i>${esc(n)}</span>`));
  document.getElementById('legend-latency').innerHTML = items.join('');
  // 副标题 = 「这张图回答什么」+ 当前范围/过滤态。
  // 两段都要留：只写说明会让人看不出当前是哪天的数据，只写范围又回到原来那种
  // 只有标题没有解释的状态（用户 2026-11-29：「图也有混乱，想想我需要看什么」）。
  const subEl = document.getElementById('latency-sub');
  if (subEl) {
    const what = '按通道分组 · 对数压缩柱高，标注为真实平均耗时（包含失败）';
    subEl.textContent = filt
      ? `${what} · 仅 ${filt} · ${rangeLabel()}`
      : `${what} · ${rangeLabel()}（点下方图例可只看某模型）`;
  }
}
// 图例点选：点某模型只看它；再点一次或点「全部」回到并列视图
 document.getElementById('legend-latency').addEventListener('click', e => {
  const item = e.target.closest('.legend-item');
  if (!item) return;
  const n = item.dataset.model; // '' = 全部
  const next = (n === '') ? null : n;
  LATENCY_MODEL = (LATENCY_MODEL === next && next !== null) ? null : next;
  renderLatency();
});
