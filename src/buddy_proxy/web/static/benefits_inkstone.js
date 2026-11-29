// ---- INKSTONE（书生·端砚）官方积分明细弹窗 ----
//
// 和 loomy 同一个位置、同一套骨架：走**通用额度卡**（没有专属面板），按钮由
// benefits.js 的 inkstoneLogsButton() 内联挂到卡头。
//
// 数据来自 /ui/api/inkstone/usage-logs，上游是
// `GET /api/tokenplan/v1/credits/transactions`。
//
// ## 这个接口差点被漏掉
//
// 不带日期参数时它回 **400 `field "start_date" is not set`**，不是 404。所以
// 按路径猜一圈（/credits/records、/credits/usage、/credits/ledger…
// 全是 404）时很容易得出「端砚没有流水接口」的结论——一开始就漏了。
// `start_date` / `end_date` **都必填**。
//
// ## 单据粒度和 loomy 不一样
//
// loomy 一笔 = 一次模型调用（带 balanceBefore→After）。端砚一笔可能是
// **多次请求的按天汇总**：实测 `request_count=23` 配 `credit_delta=-0.023`。
// 所以不能把「笔均消耗」当成「单次调用单价」，表格里必须把 request_count
// 摆出来，否则用户会算错。
//
// 复用 benefits_usage_logs.js 的弹窗骨架（#modal-body / #modal-foot /
// closeModal / api / esc），但状态独立——那套按 USAGE_LOGS_CFG 表驱动，
// 塞进来会把端砚混进「官方消耗明细」通用表。

let INKSTONE_LOG_KIND = 'all';   // 'all' 全部 / 'consume' 只消费 / 'platform_grant' 只发放
let IUL = null;                  // 当前弹窗状态；null = 没打开

const INKSTONE_KIND_TABS = [
  ['all', '全部'],
  ['consume', '消费'],
  ['platform_grant', '平台发放'],
];

function resetInkstoneUsageLogs() {
  // 与 resetUsageLogs 同理：关闭后仍有在途请求时必须让响应失效，
  // 否则它会覆盖随后打开的其它弹窗。
  if (IUL) IUL.seq += 1;
  IUL = null;
}

// 视图切换放**正文顶部**而不是底栏：620px 弹窗底栏还要放翻页、总数和关闭，
// 塞进去会溢出（loomy 那边实测把「逐笔流水」裁成「流水」）。
function _inkstoneKindTabs() {
  const mk = (v, label) => {
    const on = INKSTONE_LOG_KIND === v;
    return `<button class="${on ? 'primary' : 'ghost'}" ` +
      `onclick="inkstoneLogsSwitch('${v}')">${label}</button>`;
  };
  return `<div style="display:flex;gap:8px;margin-bottom:10px;align-items:center">` +
    INKSTONE_KIND_TABS.map(([v, label]) => mk(v, label)).join('') +
    `<span class="muted" style="margin-left:auto;font-size:11.5px">` +
    `近 ${IUL ? IUL.days : 30} 天</span></div>`;
}

async function openInkstoneUsageLogs() {
  IUL = {page: 1, pageSize: 30, total: 0, days: 30, fetching: false,
         seq: (IUL ? IUL.seq : 0) + 1};
  document.getElementById('modal-title').textContent = '书生·端砚 积分明细';
  document.getElementById('modal-body').innerHTML =
    '<span class="spin"></span>拉取端砚积分流水…';
  setModalFoot('');
  document.getElementById('overlay').classList.add('show');
  await inkstoneLogsFetch();
}

function inkstoneLogsSwitch(kind) {
  if (!IUL || kind === INKSTONE_LOG_KIND) return;
  INKSTONE_LOG_KIND = kind;
  IUL.page = 1;
  IUL.total = 0;
  IUL.seq += 1;
  inkstoneLogsFetch();
}

async function inkstoneLogsGo(page) {
  if (!IUL || IUL.fetching || page === IUL.page) return;
  IUL.page = page;
  await inkstoneLogsFetch();
}

async function inkstoneLogsFetch() {
  if (!IUL || IUL.fetching) return;
  IUL.fetching = true;
  const seq = IUL.seq;
  const body = document.getElementById('modal-body');
  const foot = document.getElementById('modal-foot');
  try {
    body.innerHTML = '<span class="spin"></span>拉取中…';
    const r = await api(`/ui/api/inkstone/usage-logs?kind=${encodeURIComponent(INKSTONE_LOG_KIND)}` +
      `&page=${IUL.page}&page_size=${IUL.pageSize}&days=${IUL.days}`);
    if (!IUL || seq !== IUL.seq) return;   // 已切视图 / 已关闭
    if (r.error) {
      body.innerHTML = _inkstoneKindTabs() +
        `<pre class="view" style="color:#ffb3b3">拉取失败：${esc(r.error)}</pre>`;
      foot.innerHTML = '<button onclick="closeModal()">关闭</button>';
      return;
    }
    IUL.total = r.total || 0;
    _inkstoneRenderRows(r.rows || [], r.start_date, r.end_date);
    _inkstonePager();
  } catch (e) {
    if (IUL && seq === IUL.seq) {
      body.innerHTML = _inkstoneKindTabs() +
        `<pre class="view" style="color:#ffb3b3">${esc(e.message || String(e))}</pre>`;
      foot.innerHTML = '<button onclick="closeModal()">关闭</button>';
    }
  } finally {
    if (IUL && seq === IUL.seq) IUL.fetching = false;
  }
}

function _inkstoneTime(ts, raw) {
  // occurred_ts 解析不出来时退回上游原始字符串——比显示「—」有用，
  // 至少用户知道那是哪一天。
  if (!ts) return raw || '—';
  const pad = n => String(n).padStart(2, '0');
  const d = new Date(ts * 1000);
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
    `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function _inkstoneTimeTip(ts, raw) {
  if (!ts) return raw || '';
  const pad = n => String(n).padStart(2, '0');
  const d = new Date(ts * 1000);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
    `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

// 收支用正负号 + 颜色区分。上游 credit_delta 是**带符号字符串**，正数是发放
// （+10000.000），负数是消费（-0.217）；只显示绝对值会让「怎么还涨了」出现。
function _inkstoneCredit(r) {
  const n = Number(r.delta);
  if (!isFinite(n)) return '—';
  const positive = n > 0;
  const shown = Math.abs(n) < 0.001 && n !== 0 ? n.toFixed(4) : Math.abs(n);
  return `<span class="${positive ? 'ok' : ''}">` +
    `${positive ? '+' : (n < 0 ? '-' : '')}${shown}</span>`;
}

function _inkstoneRenderRows(rows, startDate, endDate) {
  const body = document.getElementById('modal-body');
  const range = (startDate && endDate)
    ? `<div class="muted" style="font-size:11.5px;margin-bottom:8px">` +
      `统计区间 ${esc(startDate)} ~ ${esc(endDate)}</div>` : '';
  if (!rows.length) {
    body.innerHTML = _inkstoneKindTabs() + range +
      '<div class="empty" style="padding:24px 0">这个区间没有积分流水</div>';
    return;
  }
  const trs = rows.map(r => {
    const tip = _inkstoneTimeTip(r.occurred_ts, r.occurred_at);
    // 模型列：消费行有 model；发放行没有模型，显示包名/备注
    const who = r.model
      ? `<span class="mono">${esc(r.model)}</span>`
      : `<span class="muted">${esc(r.package_id || '—')}</span>`;
    // request_count 必须摆出来：一笔 = 多次请求的日汇总，不给这个数
    // 用户会把「笔均消耗」当成「单次调用单价」，算出来差几十倍。
    const reqs = r.request_count > 0
      ? `<span class="muted">${r.request_count} 次</span>` : '<span class="muted">—</span>';
    const kindCls = r.kind === 'consume' ? '' : 'tag';
    return `<tr>
      <td class="mono muted"${tip ? ` title="${esc(tip)}"` : ''}>${_inkstoneTime(r.occurred_ts, r.occurred_at)}</td>
      <td><span class="${kindCls}" style="${r.kind === 'consume' ? '' : 'opacity:.85'}">${esc(r.kind_name || r.kind || '—')}</span></td>
      <td>${who}</td>
      <td class="muted">${esc(r.remark || '—')}</td>
      <td class="num mono">${reqs}</td>
      <td class="num mono">${_inkstoneCredit(r)}</td>
    </tr>`;
  }).join('');
  body.innerHTML = _inkstoneKindTabs() + range +
    `<table class="trae-logs"><thead><tr>` +
    `<th class="mono muted">时间</th><th>类型</th><th>模型</th><th>说明</th>` +
    `<th class="num">请求数</th><th class="num">积分</th>` +
    `</tr></thead><tbody>${trs}</tbody></table>`;
}

function _inkstonePager() {
  const foot = document.getElementById('modal-foot');
  const close = '<button onclick="closeModal()">关闭</button>';
  const pages = Math.max(1, Math.ceil((IUL.total || 0) / IUL.pageSize));
  if (!IUL.total) { foot.innerHTML = close; return; }
  const p = IUL.page;
  const nav = (label, page, disabled) =>
    `<button class="ghost" ${disabled ? 'disabled' : ''} onclick="inkstoneLogsGo(${page})">${label}</button>`;
  const nums = [];
  const span = s => { if (s >= 1 && s <= pages && nums.indexOf(s) < 0) nums.push(s); };
  [1, 2, pages - 1, pages, p - 1, p, p + 1].forEach(span);
  nums.sort((a, b) => a - b);
  const pageHtml = nums.map((n, i) =>
    (i && nums[i] - nums[i - 1] > 1 ? '<span class="muted">…</span>' : '') +
    `<button class="${n === p ? 'primary' : 'ghost'}" onclick="inkstoneLogsGo(${n})">${n}</button>`
  ).join('');
  foot.innerHTML = nav('‹ 上一页', p - 1, p <= 1) +
    `<span class="muted" style="margin:0 6px">${pageHtml}</span>` +
    nav('下一页 ›', p + 1, p >= pages) +
    `<span class="muted" style="margin-left:auto">共 ${IUL.total} 条 · 第 ${p}/${pages} 页</span>` +
    close;
}
