// ---- 请求趋势柱状图（纯 SVG）。图例可点选：只显示某通道，或“全部”堆叠 ----
// DAILY_PROV = null → 堆叠展示全部通道；否则只展示该通道单色柱
let DAILY_PROV = null;
// 当前范围过滤后的 daily（供柱状图悬停 tooltip 读取，索引与图内一致）
let DAILY_VIEW = [];
function renderDailyFoldSummary() {
  // 汇总不属于懒渲染：折叠着切日期时，标题也必须跟着范围走。
  const foldRange = document.getElementById('daily-fold-range');
  if (!foldRange) return;
  const daily = (STATS.daily || []).filter(d => inRange(d.date));
  const total = daily.reduce((sum, d) => sum + (d.total || 0), 0);
  foldRange.textContent = `${rangeLabel()} · ${total} 次请求`;
}
function renderDaily() {
  const daily = (STATS.daily || []).filter(d => inRange(d.date));
  DAILY_VIEW = daily;
  const padL = 38, padB = 22, padT = 20, padR = 6;
  // 用容器实测宽度画图：固定 viewBox 撑满会被等比放大，窄图里的 10px 字
  // 到了 900px 宽的卡片上变成 24px（用户 2026-12-06 实报「字太大」）。
  const box = document.getElementById('chart-daily');
  const W = Math.max(360, Math.min(900, Math.round(box.clientWidth || 520)));
  const H = 190;
  const providerCounts = new Map();
  for (const d of daily) {
    for (const [p, n] of Object.entries(d.by_provider || {})) {
      providerCounts.set(p, (providerCounts.get(p) || 0) + (Number(n) || 0));
    }
  }
  // 图例按通道列出当前范围的合计数。零请求通道不再给一个可点却没有图的
  // 空按钮（模型占比是另一个维度，不能拿它的“几个模型”来解释这里几个通道）。
  const providers = [...providerCounts].filter(([, n]) => n > 0).map(([p]) => p)
    .sort((a, b) => providerCounts.get(b) - providerCounts.get(a));
  const filt0 = DAILY_PROV;
  // 若所选通道已不在当前范围窗口内（数据/范围刷新后），自动退回“全部”
  if (filt0 && !providers.includes(filt0)) DAILY_PROV = null;
  const filt = DAILY_PROV; // null = 全部(堆叠)
  // 当前口径下每天的值：堆叠取 total，过滤取该通道数
  const valOf = d => filt ? (d.by_provider[filt] || 0) : (d.total || 0);
  const max = Math.max(1, ...daily.map(valOf));
  const base = H - padB;
  const slot = daily.length ? (W - padL - padR) / daily.length : 1;
  const bw = Math.max(12, Math.min(56, slot * 0.55));
  const scale = (base - padT) / max; // 每单位像素高度

  let svg = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}"
    style="display:block;width:100%;max-width:${W}px;height:auto;overflow:visible"
    role="img" aria-label="按天请求趋势">`;
  // 横格线
  for (let i = 0; i <= 4; i++) {
    const y = base - (base - padT) * i / 4;
    const v = max * i / 4;
    const lbl = (Number.isInteger(v) && v < 10) || v >= 10 ? Math.round(v) : v.toFixed(1);
    svg += `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="var(--line)" stroke-width="1"/>` +
           `<text x="${padL - 6}" y="${y + 3.5}" fill="var(--muted)" font-size="10" text-anchor="end">${lbl}</text>`;
  }
  daily.forEach((d, i) => {
    const x = padL + i * slot + (slot - bw) / 2;
    const cx = x + bw / 2;
    if (filt) {
      const n = valOf(d);
      if (n) {
        const h = Math.max(1, n * scale);
        const y = base - h;
        svg += `<rect x="${x}" y="${y}" width="${bw}" height="${h}" fill="${pcolor(filt)}" rx="2"/>` +
               `<text x="${cx}" y="${Math.max(9, y - 5)}" fill="var(--text)" font-size="10.5" font-weight="600" text-anchor="middle">${n}</text>`;
      }
    } else {
      // 堆叠：自下而上逐通道画段
      let y = base;
      for (const p of providers) {
        const n = d.by_provider[p] || 0; if (!n) continue;
        const h = n * scale;
        y -= h;
        svg += `<rect x="${x}" y="${y}" width="${bw}" height="${h}" fill="${pcolor(p)}" rx="2"/>`;
      }
      if (d.total) {
        svg += `<text x="${cx}" y="${Math.max(9, y - 5)}" fill="var(--text)" font-size="10.5" font-weight="600" text-anchor="middle">${d.total}</text>`;
      }
    }
    if (valOf(d)) svg += `<text x="${cx}" y="${H - 5}" fill="var(--muted)" font-size="10" text-anchor="middle">${d.date.slice(5)}</text>`;
  });
  // 整列悬停热区：移入即显示当日明细（CSS hover 加高亮底色）
  daily.forEach((d, i) => {
    svg += `<rect class="hitzone" data-i="${i}" x="${padL + i * slot}" y="${padT}" width="${slot}" height="${base - padT}" fill="transparent"/>`;
  });
  svg += '</svg>';
  box.innerHTML = svg;

  // 图例（可点选）：全部 + 各通道。把合计数直接写出来，避免看到 3 个图例
  // 却只有一段可见色柱时误以为漏画了——小额度堆叠段在总柱里本来就很窄。
  const items = [`<button type="button" class="legend-item${filt ? '' : ' active'}" data-prov="" title="点击回到堆叠视图">全部</button>`]
    .concat(providers.map(p =>
      `<button type="button" class="legend-item${filt === p ? ' active' : ''}" data-prov="${esc(p)}" title="只显示 ${esc(p)} · 当前范围 ${providerCounts.get(p)} 次">
         <i style="background:${pcolor(p)}"></i>${esc(p)}<span class="legend-count">${providerCounts.get(p)} 次</span></button>`));
  document.getElementById('legend-daily').innerHTML = items.join('');

  // 副标题随过滤态更新。写的是总览页「流量」区的说明文字（traffic-sub）：
// 原来这里指向 #trend-sub——那是旧结构里「请求趋势」标题的副标题，2026-11-29
// 总览页分区时那个 h2 被并入「流量」区，id 也随之改掉。留着旧 id 会让
// `renderDaily()` 在最后一行抛 TypeError，而它后面的 renderModelBars /
// renderLatency / 积分两张图全在同一个 if 分支里——一次异常把**四张图**
// 一起打断，页面表现为「只有请求趋势有图，其余全空」，比删错元素难查得多。
  // 所以这里除了改 id，还要容错：副标题是装饰，不该有能力搞掉整页图表。
  const subEl = document.getElementById('traffic-sub');
  if (subEl) {
    // 说明句 + 当前范围两段都留（理由同 chart_latency.js 的 latency-sub）
    const what = '请求量随时间的变化，以及花在哪些模型上';
    subEl.textContent = filt
      ? `${what} · 仅 ${filt} · ${rangeLabel()}`
      : `${what} · ${rangeLabel()}（点图例可只看某通道）`;
  }
  renderDailyFoldSummary();
}
// 图例点选：选中某通道只展示其消耗；再点一次或点「全部」回到堆叠视图
document.getElementById('legend-daily').addEventListener('click', e => {
  const item = e.target.closest('.legend-item');
  if (!item) return;
  const p = item.dataset.prov; // '' = 全部
  const next = (p === '') ? null : p;
  DAILY_PROV = (DAILY_PROV === next && next !== null) ? null : next; // 再点同通道 = 取消过滤
  renderDaily();
});

// ---- 模型请求 Top10 横向条 ----
function renderModelBars() {
  const models = RANGE_MODELS.slice(0, 10);
  const el = document.getElementById('chart-models');
  if (!models.length) { el.innerHTML = '<div class="empty">范围内暂无请求数据</div>'; return; }
  const max = Math.max(1, ...models.map(m => m.count));
  el.innerHTML = models.map((m, mi) => `
    <div data-mi="${mi}" style="display:flex;align-items:center;gap:10px;margin:7px 0;cursor:crosshair">
      <div class="mono" style="width:190px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(m.provider + '/' + m.model)}">
        <i style="display:inline-block;width:8px;height:8px;border-radius:2px;background:${pcolor(m.provider)};margin-right:6px"></i>${esc(m.model)}
      </div>
      <div class="bar-wrap" style="flex:1"><div class="bar" style="width:${Math.max(3, m.count/max*100)}%;background:${pcolor(m.provider)}"></div></div>
      <div class="num muted" style="width:120px;font-size:12px">${m.count} 次 · ${m.avg_ms ? fmtMs(m.avg_ms) : '—'}</div>
    </div>`).join('');
}

