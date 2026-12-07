// ---- 积分消耗：按通道横向条 + 按天堆叠趋势（与请求趋势同款布局，对齐阅读）----
// 数据 = STATS.model_daily 里各桶累加的 credit_sum（上游实扣）/ credit_est_sum
// （本地估算，trae/zcode 等不给单次消耗的通道）。两档分开展示：混加会把真扣
// 和估的揉成一个数，看不出可信度。只报了倍率、没有单次消耗的通道（kimi 等）
// 不在图里——倍率×次数不是消耗，画了会误导。
// dumate 的逐条 usage 不带积分，但它是**账号级真实扣减**：后端
// `_inject_dumate_credits` 按天把账号账单补成合成桶（model 留空、count=0）
// 并进 model_daily，所以这里照常当「上游实扣」画——图里看到的就是账号真实
// 消耗（含用户直接在 App 里用的量，不止经本代理转发的）。
let CREDITS_VIEW = [];
const CREDITS_OPEN = new Set();
let CREDITS_MISSING_OPEN = false;
function creditsByProvider() {
  const per = new Map();  // provider -> {real, est}
  for (const b of (STATS && STATS.model_daily) || []) {
    if (!inRange(b.date)) continue;
    const real = b.credit_sum || 0, est = b.credit_est_sum || 0;
    if (!real && !est) continue;
    let e = per.get(b.provider);
    if (!e) per.set(b.provider, e = { real: 0, est: 0 });
    e.real += real; e.est += est;
  }
  return [...per.entries()].map(([provider, e]) => ({ provider, ...e }))
    .sort((a, b) => (b.real + b.est) - (a.real + a.est));
}

// 已在本通道转过请求、但当前范围里没有任何一条 reported 积分消耗的通道。
//
// 用户 2026-12-06：「积分消耗现在看着不全」。原因不是数据丢了——raccoon 等
// 通道的日志行只有 token，没有 ``credit``（未对账前连估算都没有），按上面的
// 口径它们压根进不了图，看上去就像「这个通道没被统计」。所以这里把**有流量、
// 没积分**的通道单列出来，标明「未上报」，而不是静默省略。
function creditsUnreportedProviders() {
  const have = new Set(creditsByProvider().map(r => r.provider));
  const seen = new Map();  // provider -> 请求数
  for (const m of (typeof RANGE_MODELS !== 'undefined' && RANGE_MODELS) || []) {
    if (!m.count || have.has(m.provider)) continue;
    seen.set(m.provider, (seen.get(m.provider) || 0) + m.count);
  }
  return [...seen.entries()]
    .map(([provider, count]) => ({ provider, count }))
    .sort((a, b) => b.count - a.count);
}
function renderCreditsBars() {
  const el = document.getElementById('chart-credits-providers');
  const rows = creditsByProvider();
  // 在销毁旧 DOM 前采集状态，避免用户刚点击但 toggle 事件尚未派发时丢展开态。
  if (el.querySelectorAll) el.querySelectorAll('[data-credit-provider]').forEach(row => {
    if (row.open) CREDITS_OPEN.add(row.dataset.creditProvider);
    else CREDITS_OPEN.delete(row.dataset.creditProvider);
  });
  const missingEl = el.querySelector && el.querySelector('[data-credit-missing]');
  if (missingEl) CREDITS_MISSING_OPEN = !!missingEl.open;
  // 模型行的展开态也存活在这里：data-model-toggle 在 innerHTML 重建后
  // 都是新元素，旧 DOM 上的 hidden 状态不会被带过来，必须在生成 HTML
  // 时按 Set 直接写 hidden 属性。
  const modelOpenSet = (typeof CREDITS_MODEL_OPEN !== 'undefined') ? CREDITS_MODEL_OPEN : new Set();
  const missing = creditsUnreportedProviders();
  if (!rows.length) {
    el.innerHTML = '<div class="empty">范围内暂无积分消耗数据（仅统计上报了单次消耗的通道）</div>' +
      creditsUnreportedHtml(missing);
    return;
  }
  const max = Math.max(1e-9, ...rows.map(r => r.real + r.est));
  // 模型明细保持 provider/model 两个维度，账号级账单不能按次数摊到模型。
  const per = new Map();
  // provider -> model -> account -> {real, est}
  //
  // 账号维度是 2026-12-08 补的：用户报「展开去看不同账号的消耗，这功能没了」。
  // 后端 model_daily 的桶现在带 ``account``，这里按 provider→model→account
  // 三层聚起来，展开某个通道就能看到「哪个号花了多少」。``account`` 为空的行
  // （老数据 / 无账号概念的通道）归到「未标注账号」，不静默丢掉。
  const perAcct = new Map();
  for (const b of (STATS && STATS.model_daily) || []) {
    if (!inRange(b.date) || !(b.credit_sum || b.credit_est_sum)) continue;
    if (!per.has(b.provider)) per.set(b.provider, new Map());
    const key = b.model || '账号级 / 未分配模型';
    const group = per.get(b.provider);
    if (!group.has(key)) group.set(key, {real: 0, est: 0});
    const entry = group.get(key);
    entry.real += b.credit_sum || 0; entry.est += b.credit_est_sum || 0;
    // 第三层：按账号再拆一次（只用于展开明细，不参与上面的合计）
    if (!perAcct.has(b.provider)) perAcct.set(b.provider, new Map());
    const acctGroup = perAcct.get(b.provider);
    if (!acctGroup.has(key)) acctGroup.set(key, new Map());
    const acctKey = b.account || '';
    const aMap = acctGroup.get(key);
    if (!aMap.has(acctKey)) aMap.set(acctKey, {real: 0, est: 0});
    const aEntry = aMap.get(acctKey);
    aEntry.real += b.credit_sum || 0; aEntry.est += b.credit_est_sum || 0;
  }
  // 账号显示名：后端 /ui/api/stats 给 credits_accounts（id -> 显示名）；
  // 解析不到就显示 id 本身，绝不显示空白。
  const acctName = id => {
    if (!id) return '未标注账号';
    const m = (STATS && STATS.credits_accounts) || {};
    return m[id] || id;
  };
  const text = v => `${v.real ? fmtCredit(v.real) + ' 实扣' : ''}${v.real && v.est ? ' + ' : ''}${v.est ? '≈' + fmtCredit(v.est) + ' 估算' : ''}`;
  // 模型/账号明细用同一张表：模型、账号、实扣、估算 4 列。
  // 模型行可点击展开/收起它名下的账号行（默认收起，多账号通道不至于一打开
  // 就几十行长表）。行样式区分：模型行加粗 + 微底色 + ▸/▾ 三角，账号行缩进。
  el.innerHTML = rows.map((r, i) => {
    const modelRows = [...per.get(r.provider).entries()]
      .sort((a, b) => b[1].real + b[1].est - a[1].real - a[1].est)
      .map(([model, v]) => {
        const acctMap = (perAcct.get(r.provider) || new Map()).get(model) || new Map();
        const groupKey = `${r.provider}::${model}`;
        const isOpen = modelOpenSet.has(groupKey);
        const acctRows = [...acctMap.entries()]
          .sort((a, b) => (b[1].real + b[1].est) - (a[1].real + a[1].est))
          .map(([aid, av]) => `<tr class="overview-credit-acct" data-credit-account="${esc(aid)}" data-model-group="${esc(groupKey)}"${isOpen ? '' : ' hidden'}>` +
            `<td class="col-model"></td>` +
            `<td class="mono col-acct">${esc(acctName(aid))}</td>` +
            `<td class="num col-real">${av.real ? fmtCredit(av.real) : '—'}</td>` +
            `<td class="num col-est">${av.est ? '≈' + fmtCredit(av.est) : '—'}</td>` +
            `</tr>`).join('');
        const modelRow = `<tr class="overview-credit-model-row" data-model-toggle="${esc(groupKey)}"${acctMap.size ? '' : ' data-no-children'}>` +
          `<td class="mono col-model"><span class="tw">${acctMap.size ? (isOpen ? '▾' : '▸') : ''}</span>${esc(model)}</td>` +
          `<td class="col-acct muted">${acctMap.size ? acctMap.size + ' 账号' : '—'}</td>` +
          `<td class="num col-real">${v.real ? fmtCredit(v.real) : '—'}</td>` +
          `<td class="num col-est">${v.est ? '≈' + fmtCredit(v.est) : '—'}</td>` +
          `</tr>`;
        return modelRow + acctRows;
      }).join('');
    return `<details class="overview-credit-group" data-credit-provider="${esc(r.provider)}"${CREDITS_OPEN.has(r.provider) ? ' open' : ''}>
      <summary data-ci="${i}"><span class="mono">${esc(r.provider)}</span><span class="overview-credit-track"><i style="width:${(r.real + r.est) / max * 100}%;background:${pcolor(r.provider)}"></i></span><b>${text(r)}</b></summary>
      <div class="overview-credit-models">
        <table class="overview-credit-table">
          <thead><tr><th class="col-model">模型</th><th class="col-acct">账号</th><th class="num col-real">实扣</th><th class="num col-est">估算</th></tr></thead>
          <tbody>${modelRows}</tbody>
        </table>
      </div>
      </details>`;
  }).join('') + creditsUnreportedHtml(missing);
}

// 「有流量、无积分上报」的通道默认折叠隐藏，点击可展开查看所有。
function creditsUnreportedHtml(missing) {
  if (!missing || !missing.length) return '';
  return `<details class="overview-credit-missing" data-credit-missing${CREDITS_MISSING_OPEN ? ' open' : ''}>` +
    `<summary style="cursor:pointer">另有 ${missing.length} 个通道积分为 0 / 未上报（点击展开）</summary>` +
    `<div style="margin-top:6px;display:flex;flex-wrap:wrap;gap:6px">` +
    `${missing.map(m => `<span class="overview-credit-missing-item">` +
      `<i style="background:${pcolor(m.provider)}"></i>${esc(m.provider)} ` +
      `<small>${fmtNum(m.count)} 次</small></span>`).join('')}</div></details>`;
}

function renderCreditsDaily() {
  const md = (STATS && STATS.model_daily) || [];
  const days = [...new Set(md.filter(b => inRange(b.date) && (b.credit_sum || b.credit_est_sum))
    .map(b => b.date))].sort();
  const byDay = new Map(days.map(d => [d, new Map()]));  // date -> provider -> {real, est}
  const providers = [];
  for (const b of md) {
    if (!inRange(b.date)) continue;
    const real = b.credit_sum || 0, est = b.credit_est_sum || 0;
    if (!real && !est) continue;
    const dayMap = byDay.get(b.date);
    if (!dayMap) continue;
    let e = dayMap.get(b.provider);
    if (!e) dayMap.set(b.provider, e = { real: 0, est: 0 });
    e.real += real; e.est += est;
    if (!providers.includes(b.provider)) providers.push(b.provider);
  }
  const el = document.getElementById('chart-credits-daily');
  if (!days.length) { el.innerHTML = '<div class="empty">范围内暂无积分消耗数据</div>'; return; }
  const W = 520, H = 170, padL = 44, padB = 24, padT = 15;
  const base = H - padB;
  const slot = (W - padL - 8) / days.length;
  const bw = Math.min(30, slot - 8);
  const valOf = d => [...byDay.get(d).values()].reduce((s, e) => s + e.real + e.est, 0);
  const max = Math.max(1e-9, ...days.map(valOf));
  const scale = (base - padT) / max;
  CREDITS_VIEW = days.map(d => ({ date: d, by_provider: byDay.get(d), total: valOf(d) }));

  let svg = `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto">`;
  for (let i = 0; i <= 4; i++) {
    const y = base - (base - padT) * i / 4;
    const v = max * i / 4;
    svg += `<line x1="${padL}" y1="${y}" x2="${W-4}" y2="${y}" stroke="var(--line)" stroke-width="1"/>` +
           `<text x="${padL-6}" y="${y+4}" fill="var(--muted)" font-size="10" text-anchor="end">${v < 10 ? v.toFixed(1) : Math.round(v)}</text>`;
  }
  days.forEach((d, i) => {
    const x = padL + i * slot + (slot - bw) / 2;
    let y = base;
    for (const p of providers) {
      const e = byDay.get(d).get(p);
      if (!e) continue;
      // 实扣段在下（实色），估算段在上（半透明），与通道条的两段式一致
      for (const [v, op] of [[e.real, 1], [e.est, 0.45]]) {
        if (!v) continue;
        const h = v * scale;
        y -= h;
        svg += `<rect x="${x}" y="${y}" width="${bw}" height="${h}" fill="${pcolor(p)}" opacity="${op}" rx="2"/>`;
      }
    }
    const total = valOf(d);
    if (total) svg += `<text x="${x + bw/2}" y="${Math.max(10, y - 4)}" fill="var(--text)" font-size="9.5" font-weight="600" text-anchor="middle">${fmtCredit(total)}</text>`;
    svg += `<text x="${x + bw/2}" y="${H - 6}" fill="var(--muted)" font-size="9.5" text-anchor="middle">${d.slice(5)}</text>`;
  });
  days.forEach((d, i) => {
    svg += `<rect class="hitzone" data-i="${i}" x="${padL + i * slot}" y="${padT}" width="${slot}" height="${base - padT}" fill="transparent"/>`;
  });
  svg += '</svg>';
  el.innerHTML = svg;
}

document.getElementById('chart-credits-providers').addEventListener('toggle', e => {
  const row = e.target;
  if (!row.isConnected || !row.dataset || !row.dataset.creditProvider) return;
  if (row.open) CREDITS_OPEN.add(row.dataset.creditProvider);
  else CREDITS_OPEN.delete(row.dataset.creditProvider);
}, true);

// 模型行点击 → 展开/收起它名下的账号行。重渲染会按 CREDITS_MODEL_OPEN 恢复
// 展开态（与通道级 CREDITS_OPEN 同一套思路）：innerHTML 重建后旧的行对象
// 全是新的，展开状态必须存在外面的 Set 里才活得过一次重绘。
const CREDITS_MODEL_OPEN = new Set();
document.getElementById('chart-credits-providers').addEventListener('click', e => {
  const tr = e.target.closest('[data-model-toggle]');
  if (!tr || tr.hasAttribute('data-no-children')) return;
  const key = tr.dataset.modelToggle;
  const open = !CREDITS_MODEL_OPEN.has(key);
  if (open) CREDITS_MODEL_OPEN.add(key); else CREDITS_MODEL_OPEN.delete(key);
  const tbody = tr.closest('tbody');
  if (!tbody) return;
  tbody.querySelectorAll(`[data-model-group="${CSS.escape(key)}"]`).forEach(row => {
    row.hidden = !open;
  });
  tr.querySelector('.tw') && (tr.querySelector('.tw').textContent = open ? '▾' : '▸');
}, true);

// 积分图 tooltip：通道条 → 实扣/估算分明细；按天柱 → 当日各通道分明细
document.getElementById('chart-credits-providers').addEventListener('mousemove', e => {
  const row = e.target.closest('[data-ci]');
  if (!row) { hideChartTip(); return; }
  const r = creditsByProvider()[+row.dataset.ci];
  if (!r) { hideChartTip(); return; }
  const lines = [`<div class="t-date"><i style="display:inline-block;width:8px;height:8px;border-radius:2px;background:${pcolor(r.provider)};margin-right:6px"></i>${esc(r.provider)} · ${rangeLabel()}</div>`];
  if (r.real) lines.push(`<div class="t-p">上游实扣<b style="margin-left:auto;padding-left:12px">${fmtCredit(r.real)} 积分</b></div>`);
  if (r.est) lines.push(`<div class="t-p">本地估算<b style="margin-left:auto;padding-left:12px">≈${fmtCredit(r.est)} 积分</b></div>`);
  if (r.provider === 'dumate') lines.push(`<div class="t-p muted">账号级口径：含直接在 App 里的用量，不止经本代理转发的</div>`);
  lines.push(`<div class="t-p muted">不含只报倍率、无单次消耗的通道</div>`);
  showChartTip(lines.join(''), row.getBoundingClientRect());
});
document.getElementById('chart-credits-providers').addEventListener('mouseleave', hideChartTip);

document.getElementById('chart-credits-daily').addEventListener('mousemove', e => {
  const hz = e.target.closest('rect.hitzone');
  const d = hz && CREDITS_VIEW[+hz.dataset.i];
  if (!d) { hideChartTip(); return; }
  const lines = [...d.by_provider.entries()]
    .sort((a, b) => (b[1].real + b[1].est) - (a[1].real + a[1].est))
    .flatMap(([p, v]) => {
      const rows = [];
      const label = `<i style="background:${pcolor(p)}"></i>${esc(p)}`;
      if (v.real) rows.push(`<div class="t-p">${label} · 上游实扣<b style="margin-left:auto;padding-left:12px">${fmtCredit(v.real)} 积分</b></div>`);
      if (v.est) rows.push(`<div class="t-p">${label} · 本地估算<b style="margin-left:auto;padding-left:12px">≈${fmtCredit(v.est)} 积分</b></div>`);
      return rows;
    }).join('');
  const dumateNote = d.by_provider.has('dumate')
    ? '<div class="t-p muted">dumate 为账号级口径（含直接在 App 里的用量）</div>' : '';
  showChartTip(
    `<div class="t-date">${esc(d.date)} · 上游实扣与本地估算分项</div>` +
    dumateNote +
    (lines || '<div class="t-p muted">无消耗</div>'),
    hz.getBoundingClientRect());
});
document.getElementById('chart-credits-daily').addEventListener('mouseleave', hideChartTip);
