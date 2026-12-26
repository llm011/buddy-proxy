// ---- 请求日志「对账」：按通道 + 账号勾选，逐笔认领官方消耗明细 ----
//
// 入口在日志页工具条：日期范围同一行、刷新按钮右侧（index.html 里常驻，
// 不参与 renderLogFilters 的 innerHTML 重写——否则 30s 轮询会把它冲掉）。
//
// 服务端把「扫日志 → 拉官方流水 → 双向唯一匹配」做成可持久化的后台任务，
// 关掉弹窗不影响进度，重新打开会接着显示。前端只负责选择、轮询和列出
// 匹配不上的原因；任何数字都来自后端，不在这里推算。
let RECONCILE_POLL = 0;
let RECONCILE_JOB = null;
// 上一次列表接口返回的分组。渠道快捷勾选要按 provider 找到对应的行，
// 只认服务端给的分组，不在前端重新归并日志行。
let RECONCILE_GROUPS = [];

function reconcileQuery() {
  return `start=${encodeURIComponent(RANGE.start)}&end=${encodeURIComponent(RANGE.end)}`;
}

// 一组「可提交」：账号可用、有记录、还没全部对账。已全部对账的组重跑没有
// 意义，所以既不高亮也不算进渠道按钮的计数（和服务端 start 的兜底一致）。
function reconcileUsable(g) {
  // 「还可对账」= 还有非错误且未对账的行。错误行不参与（服务端 claim 里跳过），
  // 算进剩余会让这组永远可勾选、点了又什么都没做。
  const remaining = Math.max(0, (g.count || 0) - (g.errors || 0) - (g.reconciled || 0));
  return Boolean(g && g.eligible && remaining > 0);
}

/** 当前对账弹窗里的所有勾选 host（`[data-recon-idx]`）。
 *  用 host 而不是原生 input：Prism Checkbox 渲染的是 button[role=checkbox]，
 *  没有 input[type=checkbox] 可查。 */
function reconcileBoxes() {
  return [...document.querySelectorAll('.recon-item [data-recon-idx]')];
}

function reconcileBoxChecked(host) {
  const ctl = host && host._uiCtl;
  if (ctl) return !!ctl.checked;
  const input = host && host.querySelector('input[type="checkbox"]');
  return !!(input && input.checked);
}

function reconcileSetChecked(host, on) {
  const ctl = host && host._uiCtl;
  if (ctl) { ctl.setChecked(!!on); return; }
  const input = host && host.querySelector('input[type="checkbox"]');
  if (input) input.checked = !!on;
}

function reconcileIdxOf(host, fallbackPos) {
  const raw = host && host.getAttribute ? host.getAttribute('data-recon-idx') : null;
  if (raw !== null && raw !== '') return Number(raw);
  return fallbackPos;
}

function reconcileIndices(provider) {
  return RECONCILE_GROUPS
    .map((g, i) => [g, i])
    .filter(([g]) => g.provider === provider && reconcileUsable(g))
    .map(([, i]) => i);
}

/** 点渠道按钮：该渠道下所有可选行一次勾上；已全勾则整体取消。 */
function toggleReconcileProvider(btn) {
  const boxes = reconcileBoxes();
  const byIdx = new Map();
  boxes.forEach((host, pos) => byIdx.set(reconcileIdxOf(host, pos), host));
  const idxs = reconcileIndices(btn.dataset.provider);
  if (!idxs.length) return;
  const allOn = idxs.every(i => byIdx.get(i) && reconcileBoxChecked(byIdx.get(i)));
  idxs.forEach(i => {
    const host = byIdx.get(i);
    if (host) reconcileSetChecked(host, !allOn);
  });
  syncReconcileSelection();
}

/** 勾选状态是唯一事实来源：渠道按钮高亮与「开始对账」可用性都从它推。 */
function syncReconcileSelection() {
  const boxes = reconcileBoxes();
  const byIdx = new Map();
  boxes.forEach((host, pos) => byIdx.set(reconcileIdxOf(host, pos), host));
  document.querySelectorAll('.recon-prov').forEach(btn => {
    const idxs = reconcileIndices(btn.dataset.provider);
    const on = idxs.length > 0 && idxs.every(i => byIdx.get(i) && reconcileBoxChecked(byIdx.get(i)));
    btn.classList.toggle('active', on);
    btn.setAttribute('aria-pressed', on ? 'true' : 'false');
  });
  const start = document.getElementById('recon-start');
  if (start) start.disabled = !boxes.some(h => reconcileBoxChecked(h));
}

async function openReconcile() {
  clearTimeout(RECONCILE_POLL);
  document.getElementById('modal-title').textContent = '对账';
  document.getElementById('modal-body').innerHTML = '<span class="spin"></span>扫描所选范围内的日志…';
  setModalFoot('');
  // 不点遮罩关：里面全是勾选项，鼠标挪去点旁边的空白很容易误触，一关就得
  // 重新扫描、重新勾。只留右上角 × 和 Esc（closeModal 负责清这个标记）。
  document.getElementById('overlay').classList.add('show', 'modal-no-dismiss');
  let data;
  try {
    data = await api('/ui/api/reconciliation/groups?' + reconcileQuery());
  } catch (e) {
    document.getElementById('modal-body').innerHTML =
      `<div class="error">加载失败：${esc(e.message)}</div>`;
    return;
  }
  const groups = data.groups || [];
  RECONCILE_GROUPS = groups;
  // 已经有任务在跑（例如刚才关掉弹窗）：直接回到进度视图，不重新选择。
  if (data.latest_job && data.latest_job.status === 'running') {
    showReconcileJob(data.latest_job);
    return;
  }
  if (!groups.length) {
    document.getElementById('modal-body').innerHTML =
      `<div class="empty" style="padding:18px 0">所选范围内没有可用官方明细对账的通道记录` +
      // 别在这里列「哪些通道能对账」：名单以后端 ACCOUNTABLE_PROVIDERS 为准，
      // 前端写死过一次「Trae/Raccoon 是会话级」，后来查明它们的流水其实一条
      // 请求一行，那句话直接把两家挡在了功能外。
      `<div class="muted" style="font-size:12px;margin-top:8px">` +
      `CodeBuddy 本身就是官方实扣，不需要对账；其余通道（Raccoon / Trae / DuMate）` +
      `只要账号当前可用、且该日期范围内有日志，就会出现在这里。</div></div>`;
    return;
  }
  // 渠道快捷勾选：一个渠道下可能挂着好几个账号，逐个点太碎。按钮只做「批量
  // 勾选」，不承担筛选——列表本来就不长，藏起来反而要来回切。
  const provs = [...new Set(groups.filter(reconcileUsable).map(g => g.provider))];
  const anyUsable = provs.length > 0;
  document.getElementById('modal-body').innerHTML = `
    <p class="muted" style="margin:0 0 10px;font-size:12.5px;line-height:1.6">
      勾选「通道 + 账号」表示对这组在这个日期范围内的<b>全部记录</b>逐笔对账。
      只有官方明细能一一对应的行才会改成准确值；对不上或一对多的会保留估算，并在结果里列出原因。
    </p>
    ${anyUsable ? `
    <div class="recon-provbar">
      <span class="muted" style="font-size:12px">按渠道全选</span>
      ${provs.map(p => `
        <button type="button" class="rb-btn recon-prov" data-provider="${esc(p)}"
                aria-pressed="false" onclick="toggleReconcileProvider(this)"
                title="一键勾选 / 取消 ${esc(p)} 下的全部账号">
          <i class="lf-dot" style="background:${pcolor(p)}"></i>${esc(p)}
        </button>`).join('')}
    </div>` : ''}
    <div class="recon-list">
      ${groups.map((g, i) => {
        // 「已全部对账」的组不再默认勾选、也不参与提交：重跑只会把同一批行
        // 再认一遍，用户还得手动取消勾选。判据就是 count === reconciled，
        // 不额外落一份「这组对过了」的状态——日志行上的 reconciled 标记本身
        // 就是状态，再加一份迟早会和它对不上。默认全选走 reconcileUsable()，
        // 和服务端 start 的兜底口径保持一致。
        const reconciled = g.reconciled || 0;
        // 失败行（429/502 等）不产生官方扣减、不参与对账，不能算进「剩余」——
        // 否则这组永远显示「剩余 N」，点对账又报「0 匹配 / 0 未匹配」。
        const errors = g.errors || 0;
        const accountable = Math.max(0, g.count - errors);
        const remaining = Math.max(0, accountable - reconciled);
        const pct = accountable > 0 ? Math.round((reconciled / accountable) * 100) : 100;
        const done = g.eligible && remaining === 0;
        const usable = reconcileUsable(g);
        return `
        <div class="recon-item${usable ? '' : ' disabled'}">
          <span class="ui-ctl-host recon-check" data-recon-host="${i}"></span>
          <span class="recon-main">
            <b>${esc(g.provider)}</b>
            <span class="muted mono">${esc(g.account_name || g.account || '(未知账号)')}</span>
            <span class="muted">${g.count} 条 · 已对账 ${reconciled} (${pct}%) · 剩余 ${remaining}${errors ? ` · ${errors} 条失败不计入` : ''}</span>
          </span>
          ${done ? '<span class="muted" style="font-size:12px">已全部对账</span>'
            : g.eligible ? '' : `<span class="muted" style="font-size:12px">${esc(g.reason)}</span>`}
        </div>`;
      }).join('')}
    </div>`;
  mountReconcileChecks(groups);
  setModalFoot(`
    <span class="muted" style="font-size:12px;margin-right:auto" id="recon-hint">${
      anyUsable ? '' : '所有可用账号的记录都已完成对账'
    }</span>
    <button class="primary" id="recon-start" onclick="startReconcile()"
            ${anyUsable ? '' : 'disabled'}>开始对账</button>
    <button class="ghost" onclick="closeModal()">关闭</button>`);
  RECONCILE_JOB = null;
  // 默认全选，渠道按钮初始就该是亮着的（否则要点一次才「同步」过来）。
  syncReconcileSelection();
}

/** 把对账弹窗里每行的空勾选位挂上 Prism Checkbox。
 *  host 是 `.recon-check[data-recon-host]`；idx 写在它自己的 `data-idx` 上，
 *  reconcileBoxes() 按 `[data-recon-idx]` 查（selector 可以是任意，先给 host 打上）。 */
function mountReconcileChecks(groups) {
  if (typeof document === 'undefined' || !document.querySelectorAll) return;
  const render = (typeof window !== 'undefined' && window.uiControls)
    ? window.uiControls.renderPrismCheckbox : null;
  document.querySelectorAll('.recon-check[data-recon-host]').forEach((host) => {
    if (host._uiCtl) return;
    const raw = host.getAttribute('data-recon-host');
    const i = Number(raw);
    const g = groups && groups[i];
    if (!g) return;
    const usable = reconcileUsable(g);
    host.setAttribute('data-recon-idx', String(i));
    if (typeof render === 'function') {
      render(host, {
        checked: usable,
        disabled: !usable,
        ariaLabel: `${g.provider} ${g.account_name || g.account || '(未知账号)'}`,
        onChange: () => { syncReconcileSelection(); },
      });
    } else {
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.setAttribute('data-idx', String(i));
      input.checked = usable;
      input.disabled = !usable;
      input.addEventListener('change', () => { syncReconcileSelection(); });
      host.innerHTML = '';
      host.appendChild(input);
      host._reconFallback = input;
    }
  });
}

async function startReconcile() {
  const picked = reconcileBoxes()
    .filter(host => reconcileBoxChecked(host))
    .map(host => reconcileIdxOf(host, -1))
    .filter(i => i >= 0);
  const host = document.getElementById('modal-body');
  const hint = document.getElementById('recon-hint');
  if (!picked.length) {
    if (hint) hint.textContent = '请至少勾选一个通道 + 账号';
    return;
  }
  if (hint) hint.textContent = '';
  const btn = document.getElementById('recon-start');
  if (btn) btn.disabled = true;
  let job;
  try {
    // groups 由上一次列表接口渲染，这里按索引取回需要整份数据——重新拉一次
    // 而不是从 DOM 反推，DOM 里只有展示用的名字。
    const data = await api('/ui/api/reconciliation/groups?' + reconcileQuery());
    job = await api('/ui/api/reconciliation/start', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        start: RANGE.start, end: RANGE.end,
        groups: picked.map(i => {
          const g = (data.groups || [])[i] || {};
          return {provider: g.provider, account: g.account};
        }),
      })});
  } catch (e) {
    host.innerHTML = `<div class="error">启动失败：${esc(e.message)}</div>`;
    return;
  }
  showReconcileJob(job);
}

function reconcileProgress(job) {
  const pct = Math.max(0, Math.min(100, Number(job.progress) || 0));
  return `<div class="recon-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100"
               aria-valuenow="${pct}" aria-label="对账进度">
            <span style="width:${pct}%"></span>
          </div>
          <div class="muted" style="font-size:12px;margin-top:6px">
            ${esc(job.stage || '读取日志')} · 匹配成功后才写入本地对账结果文件，刷新或重启不会丢失
          </div>`;
}

function reconcileUnmatchedHtml(job) {
  const rows = job.unmatched || [];
  if (!rows.length) return '';
  return `
    <div class="recon-unmatched">
      <div class="recon-sub">未匹配成功的 ${rows.length} 条（原积分保持空白或估算）</div>
      <ul>
        ${rows.slice(0, 200).map(r => `
          <li><span class="mono muted">${fmtTime(r.ts)}</span>
            <span class="mono">${esc(r.model || '')}</span>
            <span class="muted">${esc(r.reason || '未匹配')}</span></li>`).join('')}
      </ul>
      ${rows.length > 200 ? `<div class="muted" style="font-size:12px">只列出前 200 条</div>` : ''}
    </div>`;
}

function showReconcileJob(job) {
  RECONCILE_JOB = job;
  const running = job.status === 'running';
  const done = job.status === 'done';
  const matched = Number(job.matched) || 0;
  const unmatched = (job.unmatched || []).length;
  const sources = Object.keys(job.by_source || {}).length;
  document.getElementById('modal-body').innerHTML = done ? `
    <div class="recon-done" role="status">
      <div class="recon-done-check" aria-hidden="true">✓</div>
      <h4>对账完成</h4>
      <div class="recon-done-stats">
        <span class="recon-done-ok">成功并保存 <b>${matched}</b> 条</span>
        <span class="${unmatched ? 'recon-done-warn' : ''}">未匹配 <b>${unmatched}</b> 条</span>
      </div>
      <div class="muted" style="font-size:12px">
        ${sources ? `官方明细来自 ${sources} 个来源。` : ''}${unmatched ? '未成功匹配的明细与原因如下。' : '所选记录已全部匹配。'}
      </div>
    </div>
    ${reconcileUnmatchedHtml(job)}` : `
    ${running ? '<p class="muted" style="margin:0 0 10px">对账中，可以关闭弹窗，进度在后台继续。</p>' : ''}
    ${reconcileProgress(job)}
    ${job.error ? `<div class="error" style="margin-top:10px">${esc(job.error)}</div>` : ''}
    ${reconcileUnmatchedHtml(job)}
    <div class="recon-summary muted" style="font-size:12.5px;margin-top:10px">
      ${running ? `进度 ${Math.round(job.progress || 0)}%` : '本次对账未完成'}
    </div>`;
  // 成功必须像成功：绿色勾 + 明确的条数 + 「完成」按钮，不再让用户面对一根
  // 金色进度条猜结果。失败只给「重试」，关闭仍可走右上角 × / Esc。
  document.getElementById('modal-foot').innerHTML = done
    ? '<button class="primary" onclick="closeModal()">完成</button>'
    : job.status === 'failed' ? '<button class="primary" onclick="openReconcile()">重试</button>' : '';
  if (done) {
    // 对账值只在**下一次查询**里合并进来，当前表还是旧估算值。必须作废去重
    // 标记后重取，否则 renderRecent() 会因 qs 相同直接跳过、看起来「对完没变」。
    //
    // 走 loadAll(true) 而不是先 renderRecent() 再 loadAll：那个顺序会让
    // renderRecent() 先发一个「还没作废 /ui/api/stats」的 loadData，它的 seq
    // 更小，等它回来时已被 loadAll 的 seq 取代，于是 render 被跳过——结果是
    // 日志表停在旧数据上，用户得手动再刷一次才看得到对账结果。
    // loadAll(true) 内部先 invalidateRecent() 再取数、最后统一 render()。
    loadAll(true);
  }
  if (running && job.job_id) {
    clearTimeout(RECONCILE_POLL);
    RECONCILE_POLL = setTimeout(pollReconcile, 800);
  }
}

async function pollReconcile() {
  if (!RECONCILE_JOB || !RECONCILE_JOB.job_id) return;
  let job;
  try {
    job = await api('/ui/api/reconciliation/jobs/' + encodeURIComponent(RECONCILE_JOB.job_id));
  } catch (e) {
    clearTimeout(RECONCILE_POLL);
    return;
  }
  // 弹窗已经被关掉／换成别的弹窗：不要把它抢回来。
  const overlay = document.getElementById('overlay');
  if (!overlay.classList.contains('show')
      || document.getElementById('modal-title').textContent !== '对账') {
    // 弹窗已关：后台跑完也要把日志表更新成对账后的值（同 showReconcileJob 的
    // 说明，走 loadAll(true) 而不是先 renderRecent()）。
    clearTimeout(RECONCILE_POLL);
    if (job.status === 'done' && currentTab() === 'log') loadAll(true);
    return;
  }
  showReconcileJob(job);
}
