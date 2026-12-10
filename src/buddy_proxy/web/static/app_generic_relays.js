// 配置驱动的通用下游渠道管理（设置弹窗内）。
// 依赖全局 helper：api / esc / jsq / toast / setModalFoot / openUiSettings。

let GENERIC_RELAYS_CACHE = [];

async function loadGenericRelays() {
  const data = await api('/ui/api/generic-relays');
  GENERIC_RELAYS_CACHE = Array.isArray(data.relays) ? data.relays : [];
  renderGenericRelays();
  return data;
}

function renderGenericRelays() {
  const box = document.getElementById('generic-relay-list');
  if (!box) return;
  if (!GENERIC_RELAYS_CACHE.length) {
    box.innerHTML = '<div class="muted" style="font-size:12px">还没有通用渠道。点右上角「添加渠道」填写兼容网关。</div>';
    return;
  }
  box.innerHTML = GENERIC_RELAYS_CACHE.map(r => {
    const models = (r.models || []).map(m => `
      <div class="gr-model-chip">
        <span class="mono">${esc(m.id)}</span>
        <button type="button" class="ghost gr-mini" onclick="testGenericRelay(${jsq(r.id)}, ${jsq(m.id)}, this)">测试</button>
      </div>`).join('');
    return `
      <div class="gr-card">
        <div class="gr-card-head">
          <div class="gr-card-title">
            <b>${esc(r.name || r.id)}</b>
            <span class="mono muted">${esc(r.id)}</span>
            <span class="gr-badge">${esc(r.api)}</span>
            <span class="gr-badge">${esc(r.auth)}</span>
            <span class="gr-badge ${r.has_api_key ? 'ok' : 'bad'}">${r.has_api_key ? '密钥已保存' : '缺密钥'}</span>
          </div>
          <div class="gr-card-actions">
            <button type="button" class="ghost" onclick="openGenericRelayForm(${jsq(r.id)})">编辑</button>
            <button type="button" class="ghost danger" onclick="deleteGenericRelay(${jsq(r.id)})">删除</button>
          </div>
        </div>
        <div class="gr-url muted" title="${esc(r.base_url)}">${esc(r.base_url)}</div>
        <div class="gr-models">${models || '<span class="muted">无模型</span>'}</div>
      </div>`;
  }).join('');
}

function genericModelRow(model = {}) {
  const row = document.createElement('div');
  row.className = 'gr-model-row';
  row.innerHTML = `
    <input class="gr-m-id" placeholder="对外模型 ID，如 fast-test" value="${esc(model.id || '')}">
    <input class="gr-m-upstream" placeholder="上游模型 ID（留空=同上）" value="${esc(model.upstream_id && model.upstream_id !== model.id ? model.upstream_id : '')}">
    <input class="gr-m-name" placeholder="显示名称" value="${esc(model.name || '')}">
    <input class="gr-m-ctx" type="number" min="1" placeholder="上下文窗口" value="${esc(model.context_window || '')}">
    <input class="gr-m-max" type="number" min="1" placeholder="最大输出" value="${esc(model.max_output || '')}">
    <label class="gr-check"><input type="checkbox" class="gr-m-image" ${model.images ? 'checked' : ''}>图片</label>
    <label class="gr-check"><input type="checkbox" class="gr-m-tool" ${model.tool_call ? 'checked' : ''}>工具</label>
    <label class="gr-check"><input type="checkbox" class="gr-m-reason" ${model.reasoning ? 'checked' : ''}>推理</label>
    <button type="button" class="ghost gr-mini" onclick="this.closest('.gr-model-row').remove()">移除</button>`;
  return row;
}

function addGenericModelRow(model) {
  const host = document.getElementById('gr-models');
  if (host) host.appendChild(genericModelRow(model || {}));
}

async function openGenericRelayForm(relayId) {
  let relay = null;
  if (relayId) {
    if (!GENERIC_RELAYS_CACHE.length) await loadGenericRelays();
    relay = GENERIC_RELAYS_CACHE.find(x => x.id === relayId) || null;
    if (!relay) {
      const data = await api('/ui/api/generic-relays');
      relay = (data.relays || []).find(x => x.id === relayId) || null;
    }
  }
  const isEdit = Boolean(relay);
  document.getElementById('modal-title').textContent = isEdit ? '编辑通用渠道' : '添加通用渠道';
  document.getElementById('modal-body').innerHTML = `
    <div class="gr-form">
      <label class="gr-field">
        <span>渠道 ID</span>
        <input id="gr-id" class="gr-input" placeholder="relay-a" value="${esc(relay?.id || '')}" ${isEdit ? 'disabled' : ''}>
        <small>小写字母、数字和连字符；会成为模型前缀 <span class="mono">渠道ID/模型ID</span>。</small>
      </label>
      <label class="gr-field">
        <span>显示名称</span>
        <input id="gr-name" class="gr-input" placeholder="例如：Custom Relay A" value="${esc(relay?.name || '')}">
      </label>
      <label class="gr-field">
        <span>Base URL</span>
        <input id="gr-base" class="gr-input" placeholder="https://gateway.example" value="${esc(relay?.base_url || '')}">
        <small>不要带 <span class="mono">/v1</span> 也可以；程序会按协议补 <span class="mono">/v1/messages</span> 或 <span class="mono">/v1/chat/completions</span>。</small>
      </label>
      <div class="gr-grid2">
        <label class="gr-field">
          <span>API 协议</span>
          <select id="gr-api" class="gr-input">
            <option value="anthropic-messages" ${relay?.api === 'anthropic-messages' ? 'selected' : ''}>Anthropic Messages</option>
            <option value="openai-chat" ${relay?.api === 'openai-chat' ? 'selected' : ''}>OpenAI Chat Completions</option>
          </select>
        </label>
        <label class="gr-field">
          <span>鉴权方式</span>
          <select id="gr-auth" class="gr-input">
            <option value="bearer" ${(relay?.auth || 'bearer') === 'bearer' ? 'selected' : ''}>Authorization: Bearer</option>
            <option value="x-api-key" ${relay?.auth === 'x-api-key' ? 'selected' : ''}>x-api-key</option>
          </select>
        </label>
      </div>
      <label class="gr-field">
        <span>API Key</span>
        <input id="gr-key" class="gr-input" type="password" autocomplete="new-password"
               placeholder="${isEdit && relay?.has_api_key ? '已保存；留空表示不修改' : '填写下游 API Key'}">
      </label>
      <div class="gr-models-head">
        <span>模型目录</span>
        <button type="button" class="ghost" onclick="addGenericModelRow()">+ 添加模型</button>
      </div>
      <div id="gr-models" class="gr-model-rows"></div>
      <div class="muted" style="font-size:12px">对外模型 ID 可使用中性别名；真实上游模型名填在第二列，只保存在本机配置中。</div>
    </div>`;
  setModalFoot(`
    <button type="button" class="ghost" onclick="openUiSettings()">取消</button>
    <button type="button" class="primary" id="gr-save-btn" onclick="saveGenericRelayForm()">保存并热生效</button>`);

  const models = relay?.models?.length ? relay.models : [{}];
  models.forEach(m => addGenericModelRow(m));
}

function collectGenericRelayForm() {
  const id = document.getElementById('gr-id').value.trim().toLowerCase();
  const name = document.getElementById('gr-name').value.trim() || id;
  const base_url = document.getElementById('gr-base').value.trim().replace(/\/+$/, '');
  const api = document.getElementById('gr-api').value;
  const auth = document.getElementById('gr-auth').value;
  const api_key = document.getElementById('gr-key').value.trim();
  const models = [...document.querySelectorAll('.gr-model-row')].map(row => {
    const publicId = row.querySelector('.gr-m-id').value.trim();
    const upstreamId = row.querySelector('.gr-m-upstream').value.trim();
    const modelName = row.querySelector('.gr-m-name').value.trim();
    const ctx = Number(row.querySelector('.gr-m-ctx').value || 0);
    const maxOut = Number(row.querySelector('.gr-m-max').value || 0);
    return {
      id: publicId,
      ...(upstreamId ? { upstream_id: upstreamId } : {}),
      ...(modelName ? { name: modelName } : {}),
      ...(ctx > 0 ? { contextWindow: ctx } : {}),
      ...(maxOut > 0 ? { maxTokens: maxOut } : {}),
      input: [
        ...(row.querySelector('.gr-m-image').checked ? ['text', 'image'] : ['text']),
      ],
      images: row.querySelector('.gr-m-image').checked,
      tool_call: row.querySelector('.gr-m-tool').checked,
      reasoning: row.querySelector('.gr-m-reason').checked,
    };
  }).filter(m => m.id);
  return { relay: { id, name, base_url, api, auth, models }, api_key };
}

async function saveGenericRelayForm() {
  const payload = collectGenericRelayForm();
  const { relay, api_key } = payload;
  if (!/^[a-z0-9][a-z0-9-]{1,62}$/.test(relay.id)) {
    toast('渠道 ID 需为 2-63 位小写字母、数字或连字符', true);
    return;
  }
  if (!/^https?:\/\/[^\s]+$/.test(relay.base_url)) {
    toast('请填写合法的 http(s) Base URL', true);
    return;
  }
  if (!relay.models.length) {
    toast('至少填写一个模型的对外 ID', true);
    return;
  }
  const editing = Boolean(GENERIC_RELAYS_CACHE.find(x => x.id === relay.id));
  if (!editing && !api_key) {
    toast('新渠道必须填写 API Key', true);
    return;
  }
  const btn = document.getElementById('gr-save-btn');
  if (btn) { btn.disabled = true; btn.textContent = '保存中…'; }
  try {
    await api('/ui/api/generic-relays/save', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    toast('渠道已保存并立即生效');
    await openUiSettings();
    if (typeof refreshAll === 'function') refreshAll();
  } catch (e) {
    toast(`保存失败：${e.message}`, true);
    if (btn) { btn.disabled = false; btn.textContent = '保存并热生效'; }
  }
}

async function deleteGenericRelay(relayId) {
  if (!window.confirm(`确定删除渠道 ${relayId} 及其本机密钥吗？`)) return;
  try {
    await api('/ui/api/generic-relays/delete', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id: relayId }),
    });
    toast('渠道已删除');
    await openUiSettings();
    if (typeof refreshAll === 'function') refreshAll();
  } catch (e) {
    toast(`删除失败：${e.message}`, true);
  }
}

async function testGenericRelay(relayId, modelId, button) {
  const old = button ? button.textContent : '';
  if (button) { button.disabled = true; button.textContent = '测试中'; }
  let result;
  try {
    result = await api('/ui/api/generic-relays/test', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ provider: relayId, model: modelId }),
    });
  } catch (e) {
    result = { ok: false, error: e.message };
  } finally {
    if (button) { button.disabled = false; button.textContent = old; }
  }
  document.getElementById('modal-title').textContent = `测试 ${relayId}/${modelId}`;
  document.getElementById('modal-body').innerHTML = result.ok ? `
    <div class="kv">
      <span class="k">结果</span><span style="color:var(--ok)">✓ 成功</span>
      <span class="k">耗时</span><span class="mono">${fmtMs(result.latency_ms)}</span>
      <span class="k">上游模型</span><span class="mono">${esc(result.model || modelId)}</span>
    </div>
    <pre class="view">${esc(result.content || '')}</pre>` : `
    <div class="kv">
      <span class="k">结果</span><span style="color:var(--err)">✗ 失败</span>
      <span class="k">耗时</span><span class="mono">${result.latency_ms != null ? fmtMs(result.latency_ms) : '—'}</span>
      <span class="k">状态</span><span class="mono">${result.status || '—'}</span>
    </div>
    <pre class="view" style="color:#ffb3b3">${esc(result.error || '未知错误')}</pre>`;
  setModalFoot('<button type="button" class="ghost" onclick="openUiSettings()">返回渠道列表</button>');
}
