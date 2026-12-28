let SCHEDULE_CTX = null;  // { provider, model }

function openScheduleModal(provider, model, windows) {
  SCHEDULE_CTX = { provider, model };
  document.getElementById('modal-title').textContent = `设置可用时段 · ${provider}/${model}`;
  const rows = (windows && windows.length ? windows : []).map(w => scheduleRow(w[0], w[1])).join('');
  document.getElementById('modal-body').innerHTML = `
    <div class="muted" style="font-size:13px;margin-bottom:10px">
      仅在下列时间窗内可调用，窗口外请求直接失败。<b>起 &gt; 止 视为跨天</b>（如 22:00→次日 08:00）。
      不添加任何时段 = 恢复全天可用。时区：Asia/Shanghai。
    </div>
    <div id="sched-rows">${rows}</div>
    <button class="ghost" style="margin-top:8px" onclick="addScheduleRow()">+ 添加时段</button>`;
  setModalFoot(`
    <button class="ghost" onclick="closeModal()">取消</button>
    <button class="primary" onclick="saveSchedule()">保存</button>`);
  document.getElementById('overlay').classList.add('show');
}

function scheduleRow(start, end) {
  return `<div class="sched-row" style="display:flex;gap:8px;align-items:center;margin-bottom:8px">
    <input type="time" class="sched-start" value="${esc(start || '22:00')}" style="flex:1">
    <span class="muted">→</span>
    <input type="time" class="sched-end" value="${esc(end || '08:00')}" style="flex:1">
    <button class="ghost" title="删除此时段" onclick="this.closest('.sched-row').remove()">✕</button>
  </div>`;
}

function addScheduleRow() {
  document.getElementById('sched-rows').insertAdjacentHTML('beforeend', scheduleRow('', ''));
}

async function saveSchedule() {
  if (!SCHEDULE_CTX) return;
  const windows = [];
  document.querySelectorAll('#sched-rows .sched-row').forEach(row => {
    const s = row.querySelector('.sched-start').value;
    const e = row.querySelector('.sched-end').value;
    if (s && e && s !== e) windows.push([s, e]);
  });
  try {
    await api('/ui/api/model-schedule', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ ...SCHEDULE_CTX, windows })});
    toast(windows.length
      ? `${SCHEDULE_CTX.provider}/${SCHEDULE_CTX.model} 限时可用：${windows.map(w => w.join('~')).join(', ')}`
      : `${SCHEDULE_CTX.provider}/${SCHEDULE_CTX.model} 已恢复全天可用`);
    closeModal();
    refreshAll();
  } catch (e) { toast('保存失败: ' + e.message, true); }
}

// ── 模型顺序页（独立页签：一眼看全所有已配顺序的模型，就地拖拽编辑）──
// 与模型页行内的「顺序」按钮改的是同一份数据（/ui/api/model-order）。这里存在的
// 意义是把入口从「藏在每行操作列的按钮里」提到一级页签，并按模型铺开。
// 展开态与草稿都存在 ORDER_PAGE 里，整页重绘（render() 由轮询/写操作触发）不丢编辑中
// 的内容——否则 30s 轮询一到，正在拖的顺序就被刷回旧值。

// 遍历 MODELS，收集「带 order 配置」的模型，形状 {p, m, targets[], marks[]}
// 通道目录里的 m["id"] 可能自带通道前缀（qoder 组里是 qoder/qwen3.8-max），
// 而 model_order 的键用的是**剥前缀的裸名**（转发侧按裸名路由，见 ui.py
// _bare_model_id）。不剥就会渲染出 qoder/qoder/qwen3.8-max 这种永远不生效的键。
function bareModelId(id, provider) {
  const p = String(provider || '');
  const s = String(id || '');
  return p && s.startsWith(p + '/') ? s.slice(p.length + 1) : s;
}

// 顺序页的卡片**就是 model_order 里的键**，一个键一张卡，多的一张都不画。
//
// 曾经的写法是「遍历通道目录，每个 通道+模型 组合画一张卡」——同一个模型名在
// 四个通道各画一份，页面上就成了四张一模一样的（用户原话：「配置什么就展示什么，
// 别搞这么复杂」）。现在渲染源只有一个：`/ui/api/model-order` 返回的键。
function orderRows() {
  const items = (ORDER && ORDER.items) || [];
  return items.filter(it => it && it.model);
}

// 顺序页要渲染的卡片 = 配置里的键 + **还没保存、正在编辑中的**草稿键。
// 后者只有「+ 新增模型」选完到点保存之间才会出现（那时配置里还没有这个键）。
//
// 置顶优先：``ORDER.pinned`` 是用户在页面上 📌 的模型（存 settings 的
// model_order_pinned，纯展示偏好、不影响路由）。多个置顶按「最近置顶的在最上」
// 排，其余照后端给的字母序——所以模型多了也能把常用的几张开头就能看见。
function pageRows() {
  const out = [];
  const known = new Set();
  orderRows().forEach(it => {
    known.add(it.model);
    out.push({ m: it.model, order: it });
  });
  Object.keys(ORDER_DRAFT).forEach(name => {
    if (known.has(name)) return;
    out.push({ m: name, order: { targets: [], marks: [] } });
  });
  return orderPinnedFirst(out);
}

// 置顶的排前面：按 pinned 列表的顺序（最近置顶的在最上），没置顶的保持原序
function orderPinnedFirst(rows) {
  const pinned = (ORDER && Array.isArray(ORDER.pinned)) ? ORDER.pinned : [];
  if (!pinned.length) return rows;
  const rank = new Map(pinned.map((m, i) => [m, i]));
  // 显式带原下标：未置顶卡保持后端原序，且比较器不在每次比较里反复 indexOf。
  return rows.map((row, index) => ({ row, index })).sort((a, b) => {
    const ra = rank.has(a.row.m) ? rank.get(a.row.m) : Number.MAX_SAFE_INTEGER;
    const rb = rank.has(b.row.m) ? rank.get(b.row.m) : Number.MAX_SAFE_INTEGER;
    if (ra !== rb) return ra - rb;
    return a.index - b.index;
  }).map(({ row }) => row);
}

async function orderTogglePin(key) {
  const pinned = new Set((ORDER && Array.isArray(ORDER.pinned)) ? ORDER.pinned : []);
  const next = !pinned.has(key);
  try {
    const r = await api('/ui/api/model-order/pin', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ model: key, pinned: next })});
    if (ORDER) ORDER.pinned = r.pinned_list || [];
    renderOrderPage();
    toast(next ? `${key} 已置顶` : `${key} 已取消置顶`);
  } catch (e) { toast('置顶失败: ' + e.message, true); }
}

// 某个模型名的配置（来自上面的接口；草稿另有 ORDER_DRAFT）
function orderRowOf(name) {
  return orderRows().find(it => it.model === name) || null;
}

// 可选模型全集（用于「+ 新增模型」的下拉），按通道分组
function allModelOptions() {
  const out = [];
  ((MODELS && MODELS.groups) || []).forEach(g => {
    (g.models || []).forEach(m => out.push({ p: g.id, m: bareModelId(m.id, g.id) }));
  });
  return out;
}

// 页面状态：卡片键 = **裸模型名**（`glm-5.3`），与 model_order 的键同口径——
// 用户配的就是这个名字，运行时裸键对所有通道生效，所以卡片也只按名字分。
// 展开集合是纯 UI 状态，不随数据刷新重置。
let ORDER_OPEN = new Set();     // 已展开的模型名
let ORDER_DRAFT = {};           // 模型名 → [{provider, model}] 编辑中的草稿（未保存）
let ORDER_PAGE_MARKS = {};      // 模型名 → {targetKey: 剩余秒数}
let ORDER_PAGE_BLOCKED = {};    // 模型名 → {providerId: 渠道封禁剩余秒数}

// 服务端下发的 targets（"p/m" 字符串数组）→ 行对象数组
function orderTargetsToItems(targets) {
  return (targets || []).map(t => {
    const i = String(t).indexOf('/');
    return i > 0 ? { provider: String(t).slice(0, i), model: String(t).slice(i + 1) }
                 : { provider: 'codebuddy', model: String(t) };
  });
}

// 「未保存」= 草稿与服务端值**内容**不同，而不是「草稿存在」。
// 草稿在展开时就会建立（renderOrderRows 的首次填充），若只看存在性，
// 每张展开过的卡片都会永远挂着「未保存」——撤销修改后也摘不掉。
function orderIsDirty(key) {
  const draft = ORDER_DRAFT[key];
  if (!draft) return false;
  const row = orderRowOf(key);
  const server = row ? row.targets : [];
  const cur = draft.filter(i => i.model).map(i => `${i.provider}/${i.model}`);
  return cur.length !== server.length || cur.some((v, i) => v !== server[i]);
}

// 顺序页的行渲染依赖通道下拉（ORDER_PROVIDER_LIST）与模型候选（ORDER_OPTIONS），
// 这两样原本只在打开弹窗时加载。这里幂等补齐：拉不到就退化成纯手输，不阻断页面。
async function ensureOrderOptions() {
  // 通道停用状态会在任意页面切换，不能只按「列表非空」永久缓存——那样关掉
  // 一个通道后，顺序页仍会把旧通道列进下拉。重新拉一次轻量 options 即可。
  await loadOrderOptions(true).catch(() => { ORDER_OPTIONS = {}; });
  // 通道列表以选项接口为准（后端已过滤停用通道；MODELS 只在模型页加载过才有值）
  ORDER_PROVIDER_LIST = Object.keys(ORDER_OPTIONS || {}).length
    ? Object.keys(ORDER_OPTIONS)
    : ((MODELS && MODELS.groups) || []).filter(g => !g.disabled).map(g => g.id);
}

function renderOrderPage() {
  const box = document.getElementById('order-list');
  if (!box) return;
  // 本页的数据源是 ORDER（配置的键）。MODELS 只给「+ 新增模型」的下拉用，
  // 不能拿它当加载门槛：那会让配置早就到了、却因为模型目录慢或拉失败而一直
  // 停在「加载中…」。ORDER 非空即当前世代的数据（ensureData 会在代次失配时
  // 把它置回 null），所以这里不必再额外判「加载完没有」。
  if (!ORDER) { box.innerHTML = '<div class="empty">加载中…</div>'; return; }
  // 选项还没到位时先拉一次再重绘（只触发一轮：拉到后 ORDER_PROVIDER_LIST 非空）
  if (!ORDER_PROVIDER_LIST.length) {
    ensureOrderOptions().then(() => { if (currentTab() === 'order') renderOrderPage(); });
  }

  const rows = pageRows();
  const sum = document.getElementById('order-summary');
  if (sum) sum.textContent = rows.length ? `${rows.length} 个模型已配顺序` : '';

  if (!rows.length) {
    box.innerHTML = '<div class="empty">还没有配置任何模型顺序 —— 点右上角「+ 新增模型」开始。'
      + '<br><span class="muted" style="font-size:12px">未配置的模型按模型 id 自动匹配通道（历史行为）。</span></div>';
    return;
  }

  box.innerHTML = rows.map(r => orderPageCard(r)).join('');
  // 拖拽/编辑只绑一次：整块容器用事件委托，避免每张卡片重复绑定
  bindOrderPage(box);
  // 有待定位的卡（锚点跳转 / 刷新后带 #order/<键>）：画出来才能滚，滚完即清
  if (ORDER_PENDING_FOCUS && orderFocusCard(ORDER_PENDING_FOCUS)) ORDER_PENDING_FOCUS = null;
}

// 显示名仅归当前浏览器；路由、复制和草稿始终使用原键。
function orderLabel(key) {
  try { return localStorage.getItem('buddy.order.label.' + key) || ''; }
  catch { return ''; }
}

function orderRename(key) {
  const value = prompt(`修改 ${key} 的显示名（仅当前浏览器，留空恢复原名）`, orderLabel(key));
  if (value === null) return;
  const label = value.trim();
  try {
    const id = 'buddy.order.label.' + key;
    if (label && label !== key) localStorage.setItem(id, label);
    else localStorage.removeItem(id);
  } catch {
    toast('无法保存显示名，请检查浏览器存储权限', 'err');
    return;
  }
  renderOrderPage();
}

function orderPageCard(r) {
  const key = r.m;   // 卡片键 = model_order 的键本身
  const open = ORDER_OPEN.has(key);
  const pinned = (ORDER && Array.isArray(ORDER.pinned)) ? ORDER.pinned.includes(key) : false;
  // 未保存草稿不在后端 model_order 里，先不出置顶按钮，否则点击必定 404。
  const configured = !!orderRowOf(key);
  const label = orderLabel(key);
  // 草稿优先：用户正在编辑时不要被新拉到的数据覆盖
  const items = ORDER_DRAFT[key] || orderTargetsToItems(r.order.targets);
  const marks = ORDER_PAGE_MARKS[key] || {};
  // 渠道封禁挂在通道上、每个候选行都带一份，标题计数按「通道」去重，不按行累加
  const markCount = Object.keys(marks).length + Object.keys(ORDER_PAGE_BLOCKED[key] || {}).length;
  // 标题里展示**通道的顺序**（`qoder → codebuddy`），这是这张卡片真正要回答的
  // 问题：请求这个模型时，依次找哪些上游。用草稿优先的 items 而不是服务端
  // targets，编辑中就能立刻看到改动后的样子。
  const chain = items.filter(i => i.model).map(i => i.provider).join(' → ');

  return `<div class="card order-card${pinned ? ' order-pinned' : ''}" data-key="${esc(key)}">
    <div class="order-head">
      <div class="order-head-main" onclick="orderToggle('${esc(key)}')">
        <span class="chev" style="transform:rotate(${open ? 0 : -90}deg)">▾</span>
        <span class="mono order-title" title="${esc(label || key)}">${esc(label || key)}</span>
        ${label ? `<small class="mono muted">${esc(key)}</small>` : ''}
        ${markCount ? `<span class="tag bad" style="cursor:pointer" title="有目标处于冷却中，点击清除全部冷却，立即重试" onclick="event.stopPropagation();clearOrderMarks('${esc(key)}','${esc(key)}')">⏸ ${markCount}</span>` : ''}
        <span class="tag bad order-dirty" title="有未保存的修改" style="${orderIsDirty(key) ? '' : 'display:none'}">未保存</span>
        <span class="order-chain mono">${esc(chain)}</span>
      </div>
      ${configured ? `<button class="ghost order-pin${pinned ? ' active' : ''}" title="${pinned ? '已置顶，点击取消' : '置顶：排到最前面（可多个，最近置顶的在最上）'}"
              onclick="event.stopPropagation();orderTogglePin(${jsq(key)})">📌</button>` : ''}
      <button class="ghost order-rename" title="修改显示名，不改变调用键" onclick="orderRename(this.closest('.order-card').dataset.key)">✎</button>
      <button class="ghost copy-model" data-label="⧉" data-copied-label="✓"
              title="复制 ${esc(key)}（本卡片的键；要带通道前缀的全名请用下面某一档的「复制」）"
              onclick="event.stopPropagation();copyModelName(this,${jsq(key)})">⧉</button>
      <button class="ghost order-test" title="测试这个模型键的候选通道" onclick="runTest('','${esc(key)}')">🧪</button>
    </div>
    ${open ? `<div class="order-body">
      <div class="order-rows" data-key="${esc(key)}"></div>
      <div class="order-actions">
        <button class="ghost" onclick="orderPageAdd('${esc(key)}')">+ 添加目标</button>
        <span class="spacer"></span>
        <button class="ghost" onclick="orderPageReset('${esc(key)}')">撤销修改</button>
        <button class="primary" onclick="orderPageSave('${esc(key)}')">保存</button>
        <button class="ghost danger" title="清空全部目标 = 恢复按模型 id 自动匹配的历史路由"
                onclick="orderPageClear('${esc(key)}')">清空</button>
      </div>
    </div>` : ''}
  </div>`;
}

// 展开/收起：只影响这一张卡片的 DOM，不整体重绘（避免打断其它卡片的编辑）
function orderToggle(key) {
  if (ORDER_OPEN.has(key)) ORDER_OPEN.delete(key); else ORDER_OPEN.add(key);
  renderOrderPage();
}

// 给每个 .order-rows 容器绑一次事件，再填行内容。
// 绑定（bindOrderRowEvents）与渲染（renderOrderRows）分开，是为了避免
// renderOrderRows → bindOrderPage → renderOrderRows 的无限递归。
function bindOrderPage(box) {
  box.querySelectorAll('.order-rows').forEach(el => renderOrderRows(el.dataset.key));
}

// 把 DOM 行回写成草稿（DOM 是编辑期真源，草稿是保存时读的真源）
function orderPageSync(key) {
  const el = document.querySelector(`.order-rows[data-key="${CSS.escape(key)}"]`);
  if (!el) return;
  ORDER_DRAFT[key] = Array.from(el.querySelectorAll('.order-row')).map(r => ({
    provider: orderProviderOf(r),
    model: (r.querySelector('.order-model').value || '').trim(),
  }));
}

function renderOrderRows(key) {
  const el = document.querySelector(`.order-rows[data-key="${CSS.escape(key)}"]`);
  if (!el) return;
  let items = ORDER_DRAFT[key];
  if (!items) {
    // 首次：从服务端拉到的 targets 建草稿
    const row = orderRowOf(key);
    if (!row) { el.innerHTML = ''; return; }
    items = ORDER_DRAFT[key] = orderTargetsToItems(row.targets);
    const marks = {};
    (row.marks || []).forEach(k => {
      const i = String(k.target).indexOf('/');
      if (i > 0) marks[orderKey(k.target.slice(0, i), k.target.slice(i + 1))] = k.cooldown_s;
    });
    // 渠道封禁另存一张表：后端下发的是 `<provider>/*` 那条，与具体模型无关，
    // 整张卡片每一档都要看到（orderRow 里据此把徽标写成「渠道封禁」）。
    const blocked = {};
    (row.marks || []).forEach(k => {
      if (k.reason === 'channel_block') {
        blocked[String(k.target.split('/')[0] || '').toLowerCase()] = k.cooldown_s;
      }
    });
    ORDER_PAGE_MARKS[key] = marks;
    ORDER_PAGE_BLOCKED[key] = blocked;
  }
  el.innerHTML = items.length
    ? items.map((it, i) => orderRow(it, i, ORDER_PAGE_MARKS[key] || {}, key,
                                    ORDER_PAGE_BLOCKED[key] || {})).join('')
    : '<div class="muted" style="font-size:13px;padding:6px 0">暂无目标 —— 保存后恢复历史路由（按模型 id 自动匹配）。</div>';
  // 只补绑新产生的容器，绝不回头调 bindOrderPage（那会再触发本函数 → 递归）
  bindOrderRowEvents(el);
}

// 只给单个容器挂事件（不渲染），供 renderOrderRows / bindOrderPage 共用
function bindOrderRowEvents(el) {
  if (!el || el.dataset.bound) return;
  el.dataset.bound = '1';
  el.addEventListener('dragstart', ev => orderPageDrag(ev, 'start'));
  el.addEventListener('dragover',  ev => orderPageDrag(ev, 'over'));
  el.addEventListener('dragend',   ev => orderPageDrag(ev, 'end'));
  el.addEventListener('drop',      ev => ev.preventDefault());
  el.addEventListener('dragleave', ev => {
    if (!el.contains(ev.relatedTarget)) orderPageDrag(ev, 'end');
  });
}

function orderPageAdd(key) {
  orderPageSync(key);
  const list = ORDER_DRAFT[key] || [];
  const prev = list.length ? list[list.length - 1].provider : '';
  list.push({ provider: prev || (ORDER_PROVIDER_LIST[0] || ''), model: '' });
  ORDER_DRAFT[key] = list;
  renderOrderRows(key);
  const el = document.querySelector(`.order-rows[data-key="${CSS.escape(key)}"]`);
  const last = el && el.querySelector('.order-row:last-child .order-model');
  if (last) last.focus();
}

function orderPageReset(key) {
  delete ORDER_DRAFT[key];
  renderOrderRows(key);
  renderOrderPageHead(key);
}

// 拖拽：与弹窗版同一套语义，只是作用域换成单张卡片的 .order-rows
function orderPageDrag(ev, phase) {
  const box = ev.currentTarget;
  const row = ev.target.closest && ev.target.closest('.order-row');
  if (phase === 'start') {
    if (!row) return;
    ORDER_DRAG_FROM = Number(row.dataset.idx);
    if (ev.dataTransfer) {
      ev.dataTransfer.effectAllowed = 'move';
      try { ev.dataTransfer.setData('text/plain', String(ORDER_DRAG_FROM)); } catch (e) {}
    }
    row.style.opacity = '0.4';
    return;
  }
  if (phase === 'over') {
    if (ORDER_DRAG_FROM === null) return;
    ev.preventDefault();
    if (!row || Number(row.dataset.idx) === ORDER_DRAG_FROM) return;
    const dragged = box.querySelector(`.order-row[data-idx="${ORDER_DRAG_FROM}"]`);
    if (!dragged) return;
    const rect = row.getBoundingClientRect();
    const after = (ev.clientY - rect.top) > rect.height / 2;
    box.insertBefore(dragged, after ? row.nextElementSibling : row);
    Array.from(box.querySelectorAll('.order-row')).forEach((r, i) => { r.dataset.idx = i; });
    ORDER_DRAG_FROM = Number(dragged.dataset.idx);
    return;
  }
  // end：回写
  if (ORDER_DRAG_FROM !== null) {
    const key = box.dataset.key;
    ORDER_DRAFT[key] = Array.from(box.querySelectorAll('.order-row')).map(r => ({
      provider: orderProviderOf(r),
      model: (r.querySelector('.order-model').value || '').trim(),
    }));
  }
  ORDER_DRAG_FROM = null;
  const key = box.dataset.key;
  if (key) { renderOrderRows(key); renderOrderPageHead(key); }
}

// 只更新卡片头部（未保存标记/链路），不整页重绘
function renderOrderPageHead(key) {
  const card = document.querySelector(`.order-card[data-key="${CSS.escape(key)}"]`);
  if (!card) return;
  const head = card.querySelector('.order-head');
  const items = ORDER_DRAFT[key] || [];
  const dirty = head.querySelector('.order-dirty');
  if (dirty) dirty.style.display = orderIsDirty(key) ? '' : 'none';
  // 标题里的通道顺序随编辑实时更新（拖拽/换 provider 后立刻反映）。
  const chain = items.filter(i => i.model).map(i => i.provider).join(' → ');
  const tail = head.querySelector('.order-chain');
  if (tail) tail.textContent = chain;
}

// 保存时读的「真源」。卡片**展开**时 DOM 是编辑真源（输入框里的字可能还没回写草稿）；
// **折叠**时没有输入框，能代表这轮意图的只有 `ORDER_DRAFT[key]`。
//
// 这里返回 null 表示「拿不到可信的界面状态」——两种情况：
//   1. 既没展开、也没有草稿（比如刚刷新完页面，orderPage() 的 not-open 分支把
//      `ORDER_DRAFT[key]` 重置成了 `[]`）。此时 `[]` 只是占位，不代表用户想清空。
//   2. 展开着但行数对不上（渲染竞态）。宁可就地提示重来，也不要把空数组当成
//      用户输入发出去，把服务端配置**静默抹平**——这正是「折叠态保存一下配置就没了」
//      的成因。返回 [] 才是用户真的把行都删光了，那是合法的「恢复历史路由」。
function orderPageIntendedItems(key) {
  const el = document.querySelector(`.order-rows[data-key="${CSS.escape(key)}"]`);
  if (!el) {
    // 折叠态：没有 DOM 可读。只有草稿存在（说明这轮编辑过）才认它；
    // 连草稿都没有就是「没展开过」，不可信。
    return ORDER_DRAFT[key] ? ORDER_DRAFT[key].filter(it => it.model) : null;
  }
  const rows = Array.from(el.querySelectorAll('.order-row'));
  const items = rows.map(r => ({
    provider: orderProviderOf(r),
    model: (r.querySelector('.order-model').value || '').trim(),
  })).filter(it => it.model);
  // 输入框里已经填了名的行数，和草稿里的行数对不上 → 渲染竞态，不可信
  const draft = (ORDER_DRAFT[key] || []).filter(it => it.model);
  if (rows.length && items.length !== draft.length && draft.length) return null;
  return items;
}

async function orderPageSave(key) {
  orderPageSync(key);
  const items = orderPageIntendedItems(key);
  if (items === null) {
    toast('界面还没同步好，请重新展开这张卡片再保存', true);
    return;
  }
  const asked = items.map(t => `${t.provider}/${t.model}`);
  // 按键就是裸模型名，provider 留空 —— 后端会用「裸名」形态落键，运行时对
  // 所有发布该模型名的通道都生效（这正是用户要的「写一遍就够」）。
  const model = key;
  try {
    const r = await api('/ui/api/model-order', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ provider: '', model, targets: items })});
    const saved = r.targets || [];
    // 按下标一对一比是够的：服务端回的是**已经归一化过**的列表（去重/别名/截断都在
    // 写盘时做完），所以 `saved` 与 `asked` 逐项不同就代表真的被规范化过。实测别名
    // 撞车（草稿里加 workbuddy/glm-5.3）时它会正确地报出来——那不是误报。
    const changed = asked.some((a, i) => saved[i] !== a);
    toast(items.length
      ? `${key} 候选顺序：${saved.join(' → ')}` + (changed ? '（已按通道目录规范化）' : '')
      : `${key} 已恢复历史路由`);
    delete ORDER_DRAFT[key];
    delete ORDER_PAGE_MARKS[key];
    delete ORDER_PAGE_BLOCKED[key];
    await refreshAll();
    renderOrderPage();
  } catch (e) { toast('保存失败: ' + e.message, true); }
}

// 「清空」= 明确表达「恢复历史路由」的意图，绕开 orderPageSync（它靠 DOM 反写草稿，
// 折叠态没容器时会把那时的 `[]` 原样当成用户输入）。这是不可逆操作，先问一句。
async function orderPageClear(key) {
  if (!confirm(`清空 ${key} 的全部候选，恢复按模型 id 自动匹配的历史路由？`)) return;
  ORDER_DRAFT[key] = [];
  const el = document.querySelector(`.order-rows[data-key="${CSS.escape(key)}"]`);
  if (el) renderOrderRows(key);   // 展开态让界面立刻反映清空，再走保存
  await orderPageSave(key);
}

// 「+ 新增模型」：选**模型名**，选中即以空顺序展开（保存后生效）。
// 列表只显示裸模型名、不显示通道：用户配的是「这个模型名走什么顺序」，通道是
// 运行时解析归属用的实现细节。同名模型被多通道发布时也只列一条（一个名字一张卡、
// 一份配置）。
function orderAddModel() {
  const existing = new Set(orderRows().map(it => it.model.toLowerCase()));
  const names = [];
  const seenName = new Set();
  allModelOptions().forEach(o => {
    // 大小写不敏感去重：同一条目在目录里常同时有 `DeepSeek-V4-Flash` 和
    // `deepseek-v4-flash` 两个写法，全列出来只是噪声（6 组这样的重复）。
    const k = o.m.toLowerCase();
    if (seenName.has(k)) return;
    seenName.add(k);
    names.push(o.m);
  });
  names.sort((a, b) => a.localeCompare(b));
  document.getElementById('modal-title').textContent = '新增模型顺序';
  document.getElementById('modal-body').innerHTML = `
    <div class="muted" style="font-size:13px;margin-bottom:10px">
      选一个模型名即可 —— 之后就按这张卡片里的顺序依次尝试，默认用第一个。
    </div>
    <input id="order-new-search" placeholder="搜索模型名…" style="width:100%;margin-bottom:8px">
    <div id="order-new-list" class="order-new-list"></div>`;
  setModalFoot('<button class="ghost" onclick="closeModal()">取消</button>');
  const draw = (q) => {
    const kw = (q || '').trim().toLowerCase();
    const hit = names.filter(n => !kw || n.toLowerCase().includes(kw));
    document.getElementById('order-new-list').innerHTML = hit.length
      ? hit.map(n => {
          const has = existing.has(n.toLowerCase());
          return `<div class="order-new-item">
            <span class="mono on-m">${esc(n)}</span>
            ${has ? '<span class="tag">已配置</span>' : ''}
            <span class="spacer"></span>
            <button class="ghost" onclick="orderAddModelPick('','${esc(n)}')">${has ? '编辑' : '添加'}</button>
          </div>`;
        }).join('')
      : '<div class="muted">没有匹配的模型</div>';
  };
  draw('');
  const s = document.getElementById('order-new-search');
  s.addEventListener('input', () => draw(s.value));
  s.focus();
  document.getElementById('overlay').classList.add('show');
}

// 选一个模型名 → 直接以该名字建/展开卡片。**不再解析「归属通道」**：键就是裸名，
// 运行时对每个发布它的通道都生效，所以没有「这份顺序归哪个通道」这个问题。
// provider 参数仅为兼容调用方保留（一律为空）。
function orderAddModelPick(provider, model) {
  const key = model;
  ORDER_OPEN.add(key);
  if (!ORDER_DRAFT[key]) {
    const row = orderRowOf(key);
    // 已配置的沿用其 targets；未配置的从空开始
    ORDER_DRAFT[key] = row ? orderTargetsToItems(row.targets) : [];
  }
  closeModal();
  orderGoto(key);
}

// ── 顺序页锚点 ──
// 锚点格式 `#order/<编码后的模型键>`：switchTab 只认 `#order`，键放在斜杠后面。
// 卡片本身用 data-key 定位（不加 id：键里可能有 . / 等字符，做 id 还得再编码一层）。
function orderAnchorHash(key) {
  return '#order/' + encodeURIComponent(String(key));
}

// 页面刚打开时数据还没到，卡片不存在：先记下要定位的键，等 renderOrderPage
// 真画出卡片再消费。立刻 setTimeout 去找会在冷启动时稳定落空。
let ORDER_PENDING_FOCUS = null;

function orderFocusCard(key) {
  const card = document.querySelector(`.order-card[data-key="${CSS.escape(key)}"]`);
  if (!card) return false;
  card.scrollIntoView({block: 'center', behavior: 'smooth'});
  card.classList.remove('order-flash');
  void card.offsetWidth;  // 重启动画：连点两次也要再闪一次
  card.classList.add('order-flash');
  return true;
}

// 跳到顺序页并定位到某张卡：展开 → 重绘 → 滚到中间 → 闪一下，最后把锚点写回地址栏
// （switchTab 会把 hash 重置成 `#order`，所以写回必须在它之后）。
function orderGoto(key) {
  ORDER_OPEN.add(key);
  ORDER_PENDING_FOCUS = key;
  switchTab('order');
  renderOrderPage();
  try {
    history.replaceState(null, '', location.pathname + location.search + orderAnchorHash(key));
  } catch (e) {}
}

// 从地址栏解出 `#order/<key>` 里的键；不是这个形态返回 null。
function orderAnchorFromHash(hash) {
  const m = /^#?order\/(.+)$/.exec(String(hash || ''));
  if (!m) return null;
  try { return decodeURIComponent(m[1]); } catch (e) { return null; }
}

// 在已配置的顺序键里找「名字最匹配」的那个。
//   1. 忽略大小写后完全相同
//   2. 去掉 - _ . 空格等分隔后相同（glm-5.3 / GLM_5.3）
//   3. 一方是另一方的前缀，且多出来的部分只是日期快照（-0929 / -20250929）或
//      -latest / -preview。其余一律不算同一个模型。
// 为什么不用「子串 + 长度比」：kimi-k3 对 kimi-k3.1-pro（0.67）、glm-5 对 glm-5.3
// （0.8）长度比都很高，但它们是不同版本；顺序卡的键就是转发时的路由键，并错了
// 请求 k3.1-pro 会被转到 k3 上。宁可多建一张卡，也不把别的模型并进别人的顺序。
// 没有任何一档命中返回 null，调用方就新建一张卡。
const ORDER_SNAPSHOT_SUFFIX = /^(?:\d{4}|\d{6}|\d{8}|latest|preview)$/;
function orderBestKey(bare, keys) {
  const low = s => String(s).toLowerCase();
  const norm = s => low(s).replace(/[^a-z0-9]/g, '');
  const b = low(bare), nb = norm(bare);
  const exact = keys.find(k => low(k) === b);
  if (exact) return exact;
  const loose = keys.find(k => norm(k) === nb && nb);
  if (loose) return loose;
  let best = null, bestExtra = Infinity;
  keys.forEach(k => {
    const nk = norm(k);
    if (!nk || !nb) return;
    const [short, long] = nk.length <= nb.length ? [nk, nb] : [nb, nk];
    if (!long.startsWith(short)) return;
    if (!ORDER_SNAPSHOT_SUFFIX.test(long.slice(short.length))) return;
    // 多个候选都像快照时取多出部分最短的，结果稳定、与 keys 顺序无关
    const extra = long.length - short.length;
    if (extra < bestExtra) { best = k; bestExtra = extra; }
  });
  return best;
}

// 模型页行内「加入顺序」：把 provider/模型 追加到最匹配那张卡的**末位**。
// 不弹窗、不要求用户先去顺序页：落库后 toast 告诉落在哪张卡的第几位，并给链接跳过去。
async function orderAppendFromRow(provider, modelId) {
  const bare = bareModelId(modelId, provider);
  const target = `${provider}/${bare}`;
  try {
    // 模型页不带 order 数据（dataForTab('models') 没有它）：缺就补拉一次
    if (!ORDER) await ensureData('order');
    const keys = orderRows().map(it => it.model);
    const hit = orderBestKey(bare, keys);
    const key = hit || bare;
    // 同一张卡上有未保存草稿时以草稿为底，保存后草稿作废，不能把用户在顺序页
    // 编辑到一半的内容悄悄丢掉。
    const row = orderRowOf(key);
    const base = ORDER_DRAFT[key]
      ? ORDER_DRAFT[key].filter(i => i.model)
      : orderTargetsToItems(row ? row.targets : []);
    const at = base.findIndex(i => `${i.provider}/${i.model}`.toLowerCase() === target.toLowerCase());
    const link = {text: '查看顺序', href: orderAnchorHash(key), onclick: () => orderGoto(key)};
    if (at >= 0) {
      toast(`${target} 已在「${key}」的顺序里（第 ${at + 1} 位）`, false, link);
      return;
    }
    const items = base.concat([{provider, model: bare}]);
    const r = await api('/ui/api/model-order', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ provider: '', model: key, targets: items })});
    const saved = r.targets || [];
    delete ORDER_DRAFT[key];
    delete ORDER_PAGE_MARKS[key];
    delete ORDER_PAGE_BLOCKED[key];
    // 以服务端返回为准报位置（可能被别名/去重规范化过）
    const pos = saved.findIndex(t => String(t).toLowerCase() === target.toLowerCase());
    const where = pos >= 0 ? `第 ${pos + 1}/${saved.length} 位` : `末位（共 ${saved.length} 个）`;
    toast(hit
      ? `已加入「${key}」的顺序，${where}`
      : `没有匹配的顺序，已新建「${key}」：${saved.join(' → ')}`, false, link);
    await refreshAll();
    await ensureData('order', true);
    if (currentTab() === 'order') renderOrderPage();
  } catch (e) { toast('加入顺序失败: ' + e.message, true); }
}
