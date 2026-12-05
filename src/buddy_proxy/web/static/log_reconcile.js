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

function reconcileQuery() {
  return `start=${encodeURIComponent(RANGE.start)}&end=${encodeURIComponent(RANGE.end)}`;
}

async function openReconcile() {
  clearTimeout(RECONCILE_POLL);
  document.getElementById('modal-title').textContent = '对账';
  document.getElementById('modal-body').innerHTML = '<span class="spin"></span>扫描所选范围内的日志…';
  setModalFoot('');
  document.getElementById('overlay').classList.add('show');
  let data;
  try {
    data = await api('/ui/api/reconciliation/groups?' + reconcileQuery());
  } catch (e) {
    document.getElementById('modal-body').innerHTML =
      `<div class="error">加载失败：${esc(e.message)}</div>`;
    return;
  }
  const groups = data.groups || [];
  // 已经有任务在跑（例如刚才关掉弹窗）：直接回到进度视图，不重新选择。
  if (data.latest_job && data.latest_job.status === 'running') {
    showReconcileJob(data.latest_job);
    return;
  }
  if (!groups.length) {
    document.getElementById('modal-body').innerHTML =
      `<div class="empty" style="padding:18px 0">所选范围内没有可用官方明细对账的通道记录` +
      `<div class="muted" style="font-size:12px;margin-top:8px">` +
      `CodeBuddy 本身就是官方实扣；Trae / Raccoon 的账单是会话/任务级，不按单条请求摊分——` +
      `这两类都不会出现在这里。</div></div>`;
    return;
  }
  document.getElementById('modal-body').innerHTML = `
    <p class="muted" style="margin:0 0 10px;font-size:12.5px;line-height:1.6">
      勾选「通道 + 账号」表示对这组在这个日期范围内的<b>全部记录</b>逐笔对账。
      只有官方明细能一一对应的行才会改成准确值；对不上或一对多的会保留估算，并在结果里列出原因。
    </p>
    <div class="recon-list">
      ${groups.map((g, i) => `
        <label class="recon-item${g.eligible ? '' : ' disabled'}">
          <input type="checkbox" data-idx="${i}" ${g.eligible ? '' : 'disabled'}
                 ${g.eligible && g.count > g.reconciled ? 'checked' : ''}>
          <span class="recon-main">
            <b>${esc(g.provider)}</b>
            <span class="muted mono">${esc(g.account_name || g.account || '(未知账号)')}</span>
            <span class="muted">${g.count} 条${g.reconciled ? ` · 已对账 ${g.reconciled}` : ''}</span>
          </span>
          ${g.eligible ? '' : `<span class="muted" style="font-size:12px">${esc(g.reason)}</span>`}
        </label>`).join('')}
    </div>
    <div class="recon-actions">
      <button class="primary" id="recon-start" onclick="startReconcile()">开始对账</button>
      <span class="muted" style="font-size:12px" id="recon-hint"></span>
    </div>`;
  setModalFoot('');
  RECONCILE_JOB = null;
}

async function startReconcile() {
  const picked = [...document.querySelectorAll('.recon-item input[type="checkbox"]')]
    .filter(box => box.checked)
    .map(box => Number(box.dataset.idx));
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
          </div>`;
}

function reconcileUnmatchedHtml(job) {
  const rows = job.unmatched || [];
  if (!rows.length) return '';
  return `
    <div class="recon-unmatched">
      <div class="recon-sub">保留估算的 ${rows.length} 条</div>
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
  const used = Object.keys(job.by_source || {}).map(k =>
    `<li><span class="mono">${esc(k)}</span> <span class="muted">${job.by_source[k]} 条</span></li>`).join('');
  document.getElementById('modal-body').innerHTML = `
    ${running ? '<p class="muted" style="margin:0 0 10px">对账中，可以关闭弹窗，进度在后台继续。</p>' : ''}
    ${reconcileProgress(job)}
    ${job.error ? `<div class="error" style="margin-top:10px">${esc(job.error)}</div>` : ''}
    ${reconcileUnmatchedHtml(job)}
    <div class="recon-summary muted" style="font-size:12.5px;margin-top:10px">
      ${done ? `已对账 ${job.matched || 0} 条${job.by_source ? '（' + Object.keys(job.by_source).length + ' 个来源）' : ''}`
             : `进度 ${Math.round(job.progress || 0)}%`}
    </div>`;
  // 读屏幕器与视觉都要能读到「还剩哪些原因」：原因由后端给，前端不猜。
  document.getElementById('modal-foot').innerHTML =
    (running ? '' : '<button onclick="closeModal()">关闭</button>');
  if (job.status === 'failed') {
    document.getElementById('modal-foot').innerHTML =
      '<button onclick="openReconcile()">重试</button><button onclick="closeModal()">关闭</button>';
  }
  if (done) {
    // 对账值已在查询时合并；这里必须重取，否则看到的是缓存下的旧估算值。
    invalidateRecent();
    renderRecent();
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
    clearTimeout(RECONCILE_POLL);
    if (job.status === 'done') { invalidateRecent(); renderRecent(); }
    return;
  }
  showReconcileJob(job);
}
