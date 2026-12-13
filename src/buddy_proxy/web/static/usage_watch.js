// 复用日志页轮询，不单开定时器；统计窗口固定，不带日志筛选参数。
const refreshUsageWatch = (() => {
  const get = id => document.getElementById('uw-' + id);
  const metrics = [
    ['requests', '请求'], ['dispatches', '调度'], ['sends', '已知发送'], ['unknown_sends', '发送未知'],
    ['prompt_tokens', '输入'], ['cached_tokens', '缓存命中'], ['uncached_tokens', '未命中'], ['completion_tokens', '输出'],
  ];
  const number = n => Number.isFinite(n) ? n.toLocaleString('zh-CN') : '—';
  function render({sessions, totals, alerts}) {
    get('totals').innerHTML = metrics.map(([key, label]) =>
      `<span>${label} <b>${number(totals[key])}</b></span>`).join('');
    get('count').textContent = `会话明细 (${sessions.length})`;
    get('sessions').innerHTML = sessions.length ? `<table>
      <thead><tr><th>会话</th><th>客户端</th>${metrics.map(([, label]) => `<th class="num">${label}</th>`).join('')}</tr></thead>
      <tbody>${sessions.map(s => `<tr><td class="mono">${esc(s.session_hash)}</td><td>${esc(s.client)}</td>
        ${metrics.map(([key]) => `<td class="num">${number(s[key])}</td>`).join('')}</tr>`).join('')}</tbody>
      </table>` : '暂无会话';
    get('alert-count').textContent = `告警 (${alerts.length})`;
    get('alert-count').classList.toggle('warn', alerts.length > 0);
    get('alerts').innerHTML = alerts.map(a =>
      `<div><span class="muted">${esc(fmtTime(a.ts))} · ${esc(a.scope)}</span> ${esc(a.message)}</div>`
    ).join('') || '暂无告警';
  }

  // 展开时才读取配置。保存期间禁止并发读写，不让轮询重置正在编辑的表单。
  const form = get('form');
  const config = get('config');
  let busy = false;
  async function limits(update) {
    if (busy) return;
    busy = true;
    const controls = config.querySelectorAll('button, input');
    controls.forEach(el => el.disabled = true);
    get('feedback').textContent = update ? '保存中…' : '加载中…';
    try {
      const result = await api('/ui/api/input-limits', update && {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(update),
      });
      const list = get('limits');
      list.replaceChildren();
      for (const [model, limit] of Object.entries(result.limits)) {
        const row = document.createElement('div');
        row.className = 'uw-line';
        const name = document.createElement('span');
        name.textContent = `${model} · ${number(limit)} tokens`;
        const edit = document.createElement('button');
        edit.className = 'ghost';
        edit.textContent = '编辑';
        edit.onclick = () => {
          form.elements.model.value = model;
          form.elements.limit.value = limit;
          form.elements.limit.focus();
        };
        const remove = document.createElement('button');
        remove.className = 'ghost';
        remove.textContent = '删除';
        remove.onclick = () => limits({model, limit: 0});
        row.append(name, edit, remove);
        list.append(row);
      }
      if (!list.childElementCount) list.textContent = '未配置软上限';
      get('feedback').textContent = update ? (update.limit ? '已保存' : '已删除') : '';
      if (update && form.elements.model.value.trim() === update.model) form.reset();
    } catch (e) {
      get('feedback').textContent = `${update ? '保存' : '加载'}失败：${e.message}`;
    } finally {
      controls.forEach(el => el.disabled = false);
      busy = false;
    }
  }
  config.addEventListener('toggle', () => { if (config.open) limits(); });
  form.addEventListener('submit', event => {
    event.preventDefault();
    const model = form.elements.model.value.trim();
    const limit = form.elements.limit.valueAsNumber;
    if (!model || !Number.isSafeInteger(limit) || limit < 0) {
      get('feedback').textContent = '请输入模型名和非负整数';
      return;
    }
    limits({model, limit});
  });

  let pending = false, next = 0;
  async function refresh(force = false) {
    if (document.hidden || pending || (!force && Date.now() < next)) return;
    pending = true;
    try {
      render(await api('/ui/api/usage-watch?hours=24'));
      get('status').textContent = `更新于 ${new Date().toLocaleTimeString()}`;
    } catch (e) {
      get('status').textContent = `更新失败：${e.message}`;
    } finally {
      pending = false;
      next = Date.now() + 60000;
    }
  }
  document.getElementById('global-refresh').addEventListener('click', () => refresh(true));
  return refresh;
})();
