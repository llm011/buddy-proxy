// 配置驱动的通用下游渠道管理（设置弹窗内）。
// 依赖全局 helper：api / esc / jsq / toast / setModalFoot / openUiSettings。

let GENERIC_RELAYS_CACHE = [];
let GR_FORM_OLD_ID = '';
let GR_DISCOVERED_MODELS = [];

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
            ${r.quota_error
              ? `<span class="gr-badge bad" title="额度声明写错，额度页不显示本渠道。请改 ~/.buddy-proxy/generic_relays.json 里的 quota 字段：${esc(r.quota_error)}">额度声明有误</span>`
              : (r.has_quota ? '<span class="gr-badge ok" title="已在额度页显示">额度页</span>' : '')}
          </div>
          <div class="gr-card-actions">
            <button type="button" class="ghost" onclick="openGenericRelayForm(${jsq(r.id)})">编辑/改名</button>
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
    <input class="gr-m-id gr-input" placeholder="对外别名，如 fast-test"
           title="客户端看到的模型名；调用时是 渠道ID/这个名字"
           aria-label="对外模型 ID" value="${esc(model.id || '')}">
    <input class="gr-m-upstream gr-input" list="gr-upstream-options"
           placeholder="上游真实 ID，可从模型接口选择"
           title="真正发给上游的模型 ID；留空则和对外别名相同"
           aria-label="上游模型 ID" value="${esc(model.upstream_id && model.upstream_id !== model.id ? model.upstream_id : '')}">
    <input class="gr-m-name gr-input" placeholder="显示名称（可选）"
           title="只在管理页/模型列表展示，不影响请求"
           aria-label="显示名称" value="${esc(model.name || '')}">
    <input class="gr-m-ctx gr-input" type="number" min="1" placeholder="上下文"
           title="上下文窗口 token 数；不知道可留空，拉取模型时会自动填充"
           aria-label="上下文窗口" value="${esc(model.context_window || '')}">
    <input class="gr-m-max gr-input" type="number" min="1" placeholder="最大输出"
           title="单次最大输出 token；不知道可留空，拉取模型时会自动填充"
           aria-label="最大输出" value="${esc(model.max_output || '')}">
    <span class="gr-check ui-ctl-row" data-gr-cap="image" title="声明支持图片输入">
      <span class="ui-ctl-host" data-gr-cap-host="image"></span>
      <span class="ui-ctrl-label">图片</span>
    </span>
    <span class="gr-check ui-ctl-row" data-gr-cap="tool" title="声明支持 function/tool calling">
      <span class="ui-ctl-host" data-gr-cap-host="tool"></span>
      <span class="ui-ctrl-label">工具</span>
    </span>
    <span class="gr-check ui-ctl-row" data-gr-cap="reason" title="只表示支持 reasoning/thinking；不是思考档位，档位在客户端推理设置里选">
      <span class="ui-ctl-host" data-gr-cap-host="reason"></span>
      <span class="ui-ctrl-label">推理</span>
    </span>
    <button type="button" class="gr-row-test-btn" title="测试当前这一行模型" onclick="testGenericRelayDraftRow(this)"><span class="gr-row-test-dot"></span>测试</button>
    <button type="button" class="ghost gr-mini gr-row-remove" title="移除这一行" onclick="this.closest('.gr-model-row').remove()">移除</button>
    <div class="gr-test-result gr-row-test" aria-live="polite"></div>`.trim();
  row.querySelector('.gr-m-upstream').addEventListener('change', () => applyGenericModelCandidate(row));
  mountGenericCapControls(row, {
    image: !!model.images,
    tool: !!model.tool_call,
    reason: !!model.reasoning,
  });
  return row;
}

/** 一行模型的「图片 / 工具 / 推理」三个能力复选框：Prism Checkbox 挂到
 *  `[data-gr-cap-host]`，状态记在 `row._grCap[cap]`（渲染读它，不再依赖
 *  input.checked——Prism 的 Checkbox 不是原生 input）。 */
/** 读一行模型的能力勾选：统一从 row._grCap 取（Prism 路径由回调维护，
 *  原生兜底也在 change 里同步），再兜底看原生 input。 */
function readCap(row) {
  const cap = row._grCap || {};
  const input = (name) => row.querySelector('.gr-m-' + name);
  return {
    image: cap.image !== undefined ? !!cap.image : !!(input('image') && input('image').checked),
    tool: cap.tool !== undefined ? !!cap.tool : !!(input('tool') && input('tool').checked),
    reason: cap.reason !== undefined ? !!cap.reason : !!(input('reason') && input('reason').checked),
  };
}

function mountGenericCapControls(row, values) {
  row._grCap = Object.assign({ image: false, tool: false, reason: false }, values || {});
  const render = (typeof window !== 'undefined' && window.uiControls)
    ? window.uiControls.renderPrismCheckbox : null;
  row.querySelectorAll('[data-gr-cap-host]').forEach((host) => {
    if (host._uiCtl) return; // 已经挂过（同一批 DOM 没换）
    const cap = host.getAttribute('data-gr-cap-host');
    const label = ({ image: '图片输入', tool: '工具调用', reason: '推理' })[cap] || cap;
    if (typeof render === 'function') {
      render(host, {
        checked: !!row._grCap[cap],
        ariaLabel: label,
        onChange: (on) => { row._grCap[cap] = !!on; },
      });
    } else {
      // ui_controls.js 缺失（老缓存/脚本加载失败）：退回原生 checkbox，
      // 保证 readGenericRelayForm 依然能读到值。
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.className = 'gr-m-' + cap;
      input.checked = !!row._grCap[cap];
      input.setAttribute('aria-label', label);
      input.addEventListener('change', () => { row._grCap[cap] = !!input.checked; });
      const wrap = document.createElement('label');
      wrap.className = 'prism-inline';
      wrap.appendChild(input);
      host.innerHTML = '';
      host.appendChild(wrap);
    }
  });
}

function addGenericModelRow(model) {
  const host = document.getElementById('gr-models');
  if (host) host.appendChild(genericModelRow(model || {}));
}

function modelCandidateToForm(candidate) {
  return {
    id: candidate.id || '',
    upstream_id: candidate.upstream_id || candidate.id || '',
    name: candidate.name || candidate.display_name || '',
    context_window: candidate.context_window || candidate.contextWindow || '',
    max_output: candidate.max_output || candidate.maxOutput || candidate.max_tokens || '',
    images: Boolean(candidate.images || candidate.input?.includes?.('image')),
    tool_call: Boolean(candidate.tool_call || candidate.supports_tool_calls),
    reasoning: Boolean(candidate.reasoning || candidate.thinking || candidate.supports_reasoning),
  };
}

function applyGenericModelCandidate(row) {
  const upstream = row.querySelector('.gr-m-upstream').value.trim();
  const candidate = GR_DISCOVERED_MODELS.find(m => m.id === upstream || m.upstream_id === upstream);
  if (!candidate) return;
  const value = modelCandidateToForm(candidate);
  if (!row.querySelector('.gr-m-id').value.trim()) row.querySelector('.gr-m-id').value = value.id;
  if (value.name) row.querySelector('.gr-m-name').value = value.name;
  if (value.context_window) row.querySelector('.gr-m-ctx').value = value.context_window;
  if (value.max_output) row.querySelector('.gr-m-max').value = value.max_output;
  // 能力复选框是 Prism 组件：更新 row._grCap 后通过 ctl.setChecked 回写。
  row._grCap = Object.assign({}, row._grCap, {
    image: !!value.images, tool: !!value.tool_call, reason: !!value.reasoning,
  });
  const setCap = (cap, on) => {
    const host = row.querySelector(`[data-gr-cap-host="${cap}"]`);
    const ctl = host && host._uiCtl;
    if (ctl) { ctl.setChecked(!!on); return; }
    const input = host && host.querySelector('input[type="checkbox"]');
    if (input) input.checked = !!on;
  };
  setCap('image', value.images);
  setCap('tool', value.tool_call);
  setCap('reason', value.reasoning);
}

function renderDiscoveryOptions() {
  const select = document.getElementById('gr-discover-select');
  const datalist = document.getElementById('gr-upstream-options');
  if (!select || !datalist) return;
  select.innerHTML = GR_DISCOVERED_MODELS.map((m, i) =>
    `<option value="${i}">${esc(m.id)}${m.name && m.name !== m.id ? ` — ${esc(m.name)}` : ''}</option>`
  ).join('');
  datalist.innerHTML = GR_DISCOVERED_MODELS.map(m =>
    `<option value="${esc(m.id)}">${esc(m.name || '')}</option>`
  ).join('');
}

async function openGenericRelayForm(relayId) {
  let relay = null;
  GR_FORM_OLD_ID = '';
  GR_DISCOVERED_MODELS = [];
  if (relayId) {
    if (!GENERIC_RELAYS_CACHE.length) await loadGenericRelays();
    relay = GENERIC_RELAYS_CACHE.find(x => x.id === relayId) || null;
    if (!relay) {
      const data = await api('/ui/api/generic-relays');
      relay = (data.relays || []).find(x => x.id === relayId) || null;
    }
    GR_FORM_OLD_ID = relayId;
  }
  const isEdit = Boolean(relay);
  document.getElementById('modal-title').textContent = isEdit ? '编辑 / 改名通用渠道' : '添加通用渠道';
  document.getElementById('modal-body').innerHTML = `
    <div class="gr-form">
      <div class="gr-help">
        先填 Base URL、协议和 Key，然后点「拉取模型」；也可以手动添加。第二列是上游真实模型 ID，
        第一列是客户端看到的别名。「推理」只表示支持思考能力，不是思考档位。
      </div>
      <div class="gr-grid2">
        <label class="gr-field">
          <span>渠道 ID${isEdit ? '（可改名）' : ''}</span>
          <input id="gr-id" class="gr-input" placeholder="relay-a" value="${esc(relay?.id || '')}">
          <small>小写字母、数字和连字符；调用前缀为 <span class="mono">渠道ID/模型ID</span>。${isEdit ? '改名会迁移本机密钥、默认模型和模型顺序引用。' : ''}</small>
        </label>
        <label class="gr-field">
          <span>显示名称</span>
          <input id="gr-name" class="gr-input" placeholder="例如：Custom Relay A" value="${esc(relay?.name || '')}">
          <small>只用于管理页展示，不参与请求。</small>
        </label>
      </div>
      <label class="gr-field">
        <span>Base URL</span>
        <input id="gr-base" class="gr-input" placeholder="https://gateway.example" value="${esc(relay?.base_url || '')}">
        <small>不要带 <span class="mono">/v1</span> 也可以；程序会按协议补 <span class="mono">/v1/messages</span> 或 <span class="mono">/v1/chat/completions</span>。</small>
      </label>
      <div class="gr-grid2">
        <label class="gr-field">
          <span>API 协议</span>
          <select id="gr-api" class="gr-input" data-prism-select>
            <option value="anthropic-messages" ${relay?.api === 'anthropic-messages' ? 'selected' : ''}>Anthropic Messages</option>
            <option value="openai-chat" ${relay?.api === 'openai-chat' ? 'selected' : ''}>OpenAI Chat Completions</option>
          </select>
        </label>
        <label class="gr-field">
          <span>鉴权方式</span>
          <select id="gr-auth" class="gr-input" data-prism-select>
            <option value="bearer" ${(relay?.auth || 'bearer') === 'bearer' ? 'selected' : ''}>Authorization: Bearer</option>
            <option value="x-api-key" ${relay?.auth === 'x-api-key' ? 'selected' : ''}>x-api-key</option>
          </select>
          <small id="gr-auth-hint"></small>
        </label>
      </div>
      <label class="gr-field">
        <span>API Key</span>
        <input id="gr-key" class="gr-input" type="password" autocomplete="new-password"
               placeholder="${isEdit && relay?.has_api_key ? '已保存；留空表示不修改' : '填写下游 API Key'}">
      </label>
      <div class="gr-models-head">
        <span>模型目录</span>
        <span class="gr-model-actions">
          <button type="button" class="ghost" id="gr-discover-btn" onclick="discoverGenericModels()">拉取模型</button>
          <button type="button" class="ghost" onclick="addGenericModelRow()">+ 添加模型</button>
        </span>
      </div>
      <div id="gr-discover-panel" class="gr-discover-panel" hidden>
        <div class="muted" id="gr-discover-status" style="font-size:12px"></div>
        <div class="gr-discover-row">
          <select id="gr-discover-select" class="gr-input" size="5"></select>
          <div class="gr-discover-buttons">
            <button type="button" class="primary" onclick="addDiscoveredModel()">添加选中</button>
            <button type="button" class="ghost" onclick="addAllDiscoveredModels()">全部加入</button>
          </div>
        </div>
      </div>
      <datalist id="gr-upstream-options"></datalist>
      <div id="gr-models" class="gr-model-rows"></div>
      <div class="muted" style="font-size:12px">勾选能力会影响客户端是否发送图片/工具/思考相关参数；不确定时可保留拉取结果或全部关闭。</div>
      <div id="gr-test-result" class="gr-test-result" aria-live="polite"></div>
    </div>`;
  setModalFoot(`
    <button type="button" class="ghost" onclick="openUiSettings()">取消</button>
    <button type="button" class="primary" id="gr-save-btn" onclick="saveGenericRelayForm()">保存并热生效</button>`);

  const models = relay?.models?.length ? relay.models : [{}];
  models.forEach(m => addGenericModelRow(m));

  const apiSel = document.getElementById('gr-api');
  const authSel = document.getElementById('gr-auth');
  const baseInput = document.getElementById('gr-base');
  const authHint = document.getElementById('gr-auth-hint');
  // 编辑已有渠道时，保存的鉴权方式视为用户明确选择；新建渠道才自动给默认值。
  let authTouched = Boolean(isEdit);
  const syncAuthHint = () => {
    if (!authHint) return;
    if (authSel.value === 'x-api-key') {
      authHint.textContent = 'Anthropic 原生头：x-api-key + anthropic-version；Anthropic 官方 API 常用。';
    } else if (apiSel.value === 'anthropic-messages') {
      authHint.textContent = '多数 Anthropic 兼容网关/中转接受 Bearer；若上游文档明确要求 x-api-key，再手动切换。';
    } else {
      authHint.textContent = 'OpenAI Chat Completions 兼容接口的标准鉴权头。';
    }
  };
  const applyRecommendedAuth = () => {
    if (authTouched) return;
    authSel.value = recommendedGenericAuth(apiSel.value, baseInput.value);
    syncAuthHint();
  };
  authSel.addEventListener('change', () => {
    authTouched = true;
    syncAuthHint();
  });
  apiSel.addEventListener('change', applyRecommendedAuth);
  baseInput.addEventListener('change', applyRecommendedAuth);
  syncAuthHint();
  // Prism UI 下拉皮肤（可选依赖）：失败保留原生 select，读写路径不变。
  if (window.prismUI && typeof window.prismUI.enhanceSelect === 'function') {
    [apiSel, authSel].forEach((el) => { try { window.prismUI.enhanceSelect(el); } catch (e) {} });
  }
}

function recommendedGenericAuth(api, baseUrl) {
  try {
    const host = new URL(baseUrl).hostname.toLowerCase();
    if (api === 'anthropic-messages' && host === 'api.anthropic.com') return 'x-api-key';
  } catch (_) {
    // Base URL 还没填完时保持通用默认 Bearer。
  }
  return 'bearer';
}

function readGenericRelayForm() {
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
    const cap = readCap(row);
    return {
      id: publicId,
      ...(upstreamId ? { upstream_id: upstreamId } : {}),
      ...(modelName ? { name: modelName } : {}),
      ...(ctx > 0 ? { contextWindow: ctx } : {}),
      ...(maxOut > 0 ? { maxTokens: maxOut } : {}),
      input: [
        ...(cap.image ? ['text', 'image'] : ['text']),
      ],
      images: !!cap.image,
      tool_call: !!cap.tool,
      reasoning: !!cap.reason,
    };
  }).filter(m => m.id || m.upstream_id);
  return {
    relay: { id, name, base_url, api, auth, models },
    api_key,
    old_id: GR_FORM_OLD_ID || undefined,
  };
}

async function discoverGenericModels() {
  const payload = readGenericRelayForm();
  const { relay, api_key } = payload;
  if (!relay.id) relay.id = 'discover-temp';
  if (!/^[a-z0-9][a-z0-9-]{1,62}$/.test(relay.id)) {
    toast('渠道 ID 需为 2-63 位小写字母、数字或连字符；也可以先留空', true);
    return;
  }
  if (!/^https?:\/\/[^\s]+$/.test(relay.base_url)) {
    toast('请先填写合法的 Base URL', true);
    return;
  }
  if (!GR_FORM_OLD_ID && !api_key) {
    toast('请先填写 API Key（已保存渠道可留空）', true);
    return;
  }
  const btn = document.getElementById('gr-discover-btn');
  const panel = document.getElementById('gr-discover-panel');
  const status = document.getElementById('gr-discover-status');
  if (btn) { btn.disabled = true; btn.textContent = '拉取中…'; }
  if (panel) panel.hidden = false;
  if (status) status.textContent = '正在请求模型接口…';
  try {
    const result = await api('/ui/api/generic-relays/discover', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ relay, api_key, old_id: payload.old_id }),
    });
    GR_DISCOVERED_MODELS = Array.isArray(result.models) ? result.models : [];
    renderDiscoveryOptions();
    if (status) status.textContent = `拉到 ${GR_DISCOVERED_MODELS.length} 个模型；可选中后添加，或直接填入上游 ID 输入框。`;
    toast(`已拉取 ${GR_DISCOVERED_MODELS.length} 个模型`);
  } catch (e) {
    if (status) status.textContent = `拉取失败：${e.message}`;
    toast(`拉取失败：${e.message}`, true);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '重新拉取'; }
  }
}

function addDiscoveredModel() {
  const select = document.getElementById('gr-discover-select');
  const index = Number(select?.value ?? -1);
  const candidate = GR_DISCOVERED_MODELS[index];
  if (!candidate) {
    toast('请先选择一个模型', true);
    return;
  }
  addGenericModelRow(modelCandidateToForm(candidate));
}

function addAllDiscoveredModels() {
  if (!GR_DISCOVERED_MODELS.length) {
    toast('请先拉取模型', true);
    return;
  }
  const existing = new Set();
  document.querySelectorAll('.gr-model-row').forEach(row => {
    existing.add(row.querySelector('.gr-m-id').value.trim());
    existing.add(row.querySelector('.gr-m-upstream').value.trim());
  });
  let added = 0;
  for (const candidate of GR_DISCOVERED_MODELS) {
    const publicId = candidate.id || '';
    const upstream = candidate.upstream_id || candidate.id;
    if (existing.has(publicId) || existing.has(upstream)) continue;
    addGenericModelRow(modelCandidateToForm(candidate));
    existing.add(publicId);
    existing.add(upstream);
    added += 1;
  }
  toast(added ? `已添加 ${added} 个模型` : '这些模型已在目录中');
}

async function testGenericRelayDraftRow(button) {
  const row = button.closest('.gr-model-row');
  const resultBox = row?.querySelector('.gr-row-test');
  if (!row || !resultBox) return;

  const payload = readGenericRelayForm();
  const { relay, api_key } = payload;
  const model = row.querySelector('.gr-m-id').value.trim()
    || row.querySelector('.gr-m-upstream').value.trim();

  const fail = (message) => {
    resultBox.className = 'gr-test-result gr-row-test error';
    resultBox.textContent = `✗ ${message}`;
  };

  if (!model) {
    fail('请先填写这个模型的对外 ID 或上游 ID。');
    toast('请先填写要测试的模型', true);
    return;
  }
  if (!/^https?:\/\/[^\s]+$/.test(relay.base_url)) {
    fail('请先填写合法的 Base URL。');
    toast('请先填写合法的 Base URL', true);
    return;
  }
  if (!GR_FORM_OLD_ID && !api_key) {
    fail('新渠道请先填写 API Key；已保存渠道可留空。');
    toast('请先填写 API Key', true);
    return;
  }
  if (!relay.id) relay.id = 'draft-test';

  const oldHtml = button.innerHTML;
  button.disabled = true;
  button.classList.add('is-loading');
  button.textContent = '测试中';
  resultBox.className = 'gr-test-result gr-row-test pending';
  resultBox.textContent = `正在测试 ${model}…`;
  try {
    const result = await api('/ui/api/generic-relays/test-draft', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ...payload, model }),
    });
    if (result.ok) {
      resultBox.className = 'gr-test-result gr-row-test ok';
      resultBox.innerHTML = `✓ 可用（${fmtMs(result.latency_ms)}）${result.model ? `，上游：${esc(result.model)}` : ''}<br>${esc(result.content || '')}`;
      toast(`模型 ${model} 测试成功`);
    } else {
      resultBox.className = 'gr-test-result gr-row-test error';
      resultBox.textContent = `✗ ${result.error || '测试失败'}${result.status ? `（HTTP ${result.status}）` : ''}`;
      toast(`模型 ${model} 测试失败`, true);
    }
  } catch (e) {
    fail(e.message);
    toast(`测试失败：${e.message}`, true);
  } finally {
    button.disabled = false;
    button.classList.remove('is-loading');
    button.innerHTML = oldHtml;
  }
}

async function saveGenericRelayForm() {
  const payload = readGenericRelayForm();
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
    toast('至少填写一个模型的对外 ID 或上游 ID', true);
    return;
  }
  const isEdit = Boolean(GR_FORM_OLD_ID);
  const idChanged = isEdit && GR_FORM_OLD_ID !== relay.id;
  if (!isEdit && !api_key) {
    toast('新渠道必须填写 API Key', true);
    return;
  }
  const btn = document.getElementById('gr-save-btn');
  if (btn) { btn.disabled = true; btn.textContent = '保存中…'; }
  try {
    const result = await api('/ui/api/generic-relays/save', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    toast(result?.renamed ? '渠道已改名并立即生效' : '渠道已保存并立即生效');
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
