// 每行模型 id 旁的复制按钮：点一下把**带通道前缀的完整模型名**（就是客户端
// 请求 model 字段该填的值）写进剪贴板。裸名常常在多通道撞车（ark 与 codebuddy
// 都有 deepseek-v4.1-flash），只复制裸名等于没告诉用户走哪条通道。
function _copyBtnHtml(provider, model) {
  const full = provider + '/' + model;
  // 不放文案进 title 之外的属性：整串要能原样塞进 onclick 的单引号字面量
  return `<button class="ghost copy-model" title="复制 ${esc(full)}" data-copy="${esc(full)}" data-label="复制" onclick='copyModelName(this,${jsq(full)})'>复制</button>`;
}

async function copyModelName(btn, full) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(full);
    } else {
      // 非安全上下文（http://局域网IP:8787 访问是常见情况）没有 clipboard API，
      // 退回 textarea + execCommand；失败才报错，不能静默什么都不发生。
      const ta = document.createElement('textarea');
      ta.value = full;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand('copy');
      document.body.removeChild(ta);
      if (!ok) throw new Error('execCommand 失败');
    }
    toast(`已复制 ${full}`);
    if (btn) {
      // 复原文案必须是**模板里的初始常量**，不能读当前 textContent：连点两次时
      // 第二次读到的已经是「已复制」，两个 timer 一前一后会把它写回去再等 1.2s，
      // 看起来像卡住。各按钮初始文案不同（「复制」/「复制键名」/图标），由模板用
      // data-label 声明，缺省回退「复制」；纯图标按钮用 data-copied-label="✓"
      // 让短暂的复制反馈也留在图标语汇里。
      const label = btn.dataset.label || '复制';
      btn.textContent = btn.dataset.copiedLabel || '已复制';
      clearTimeout(btn._copyT);
      btn._copyT = setTimeout(() => { btn.textContent = label; }, 1200);
    }
  } catch (e) {
    toast('复制失败，请手动选择：' + full, true);
  }
}

// 模型页「置顶」（2026-12-19，一次性）：把一行挪到列表**全局**最前，不固定。
//
// 模型页是**按通道切块**的（codebuddy 一段、zrae 一段…），所以「跑到第一位」=
// 把该行所在通道块整体提到最前，再把这几行排在块内最前。置顶数据来自
// /ui/api/models 的 pinned_top，后端读一次就清空——下一次取列表（切页签、
// 手动刷新，models 页本身没有自动轮询）自然回到原来的排序，不需要用户再点
// 一次「取消」。
// 放 window 上而不是顶层 `let`：离线浏览器测试用 CDP `Runtime.evaluate` 读全局，
// `let` 的绑定它看不到（读到 undefined，测试里改的值也和页面里不是同一个）。
window.MODELS_TOP = [];

function topHitOf(g) {
  if (!window.MODELS_TOP.length) return null;
  const models = new Set();
  let best = -1;
  for (let i = 0; i < window.MODELS_TOP.length; i++) {
    const it = window.MODELS_TOP[i];
    if (it.provider !== g.id) continue;
    if (!(g.models || []).some(m => bareModelId(m.id, g.id) === it.model)) continue;
    models.add(it.model);
    if (best < 0) best = i;
  }
  return best < 0 ? null : {rank: best, models};
}

// 稳定排序：有置顶的通道按「最近置顶的在最前」；没有的保持后端给的顺序。
function orderTopGroups(groups) {
  if (!window.MODELS_TOP.length) return groups;
  return groups.map((g, i) => ({g, i, hit: topHitOf(g)}))
    .sort((a, b) => {
      const ra = a.hit ? a.hit.rank : Infinity;
      const rb = b.hit ? b.hit.rank : Infinity;
      return ra === rb ? a.i - b.i : (ra < rb ? -1 : 1);
    })
    .map(x => x.g);
}

// 行内「置顶」：REST 落库 → 内存里也提一份（立刻显示 📌）→ 重取列表。
// 后端下一次 GET 会把它作为 pinned_top 下发并清空，所以这里存进 MODELS_TOP
// 后重画即可；若此时列表数据还没回来，renderGroups 会先用这份本地值。
// **必须清掉旧数据里的 pinned_top**：上一轮消费掉的那条若还挂在 MODELS 上，
// renderGroups 一进来就会拿它把刚存下的置顶覆盖回去，表现是「点完立刻恢复」。
async function modelMoveToTopFromRow(provider, model) {
  const bare = bareModelId(model, provider);
  try {
    const r = await api('/ui/api/model-order/top', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({provider, model: bare}),
    });
    // 清掉列表数据里那一轮消费掉的 pinned_top：renderGroups 只在拿到新的
    // pinned_top 时才覆盖本地置顶，但留着旧的会让「双击后再重画」的路径误读回
    // 上一条已兑现的置顶。
    if (MODELS) MODELS.pinned_top = null;
    window.MODELS_TOP = [{provider, model: bare}];
    renderGroups();
    toast(`已置顶 ${bare}（一次性：下次刷新恢复）`);
    if (r && r.created_order) {
      // 新下的顺序卡片要进顺序页/页面数据：不强制重取的话，顺序页可能还停在没有
      // 这张卡的状态。这里只作废缓存，当前页仍是模型页，不会白跑一次渲染。
      ensureData('order', true).catch(() => {});
    }
    ensureData('models', true).catch(() => {});
  } catch (e) { toast('置顶失败: ' + e.message, true); }
}

function renderGroups() {
  // 实测费率倍数（以 glm-5.3 = 1.0 为基准）。三种取值语义不同，
  // 不能合并：
  //   数字 > 0 → 相对 deepseek 的倍数，同样的 prompt 贵多少倍
  //   0        → 查不到扣费（不渲染标签，口径见 📦）
  //   null     → 走日包：余额维度不扣，但花的是包里按 token 折的点，不是免费
  // 「查不到扣费」的那 6 个**不再额外出标签**。
  //
  // 原来这里会按 account_type 再渲染一个「PTU 预留」/「按量未计」，而旁边
  // 📦 那个标签已经写着「PTU 预留额度（未计费）」——同一句话在一行里出现两次，
  // 读起来就是「标签重复」。
  //
  // 我一开始想让两者分工（📦 说"记在哪"、这个说"按什么口径"），但信息其实
  // 完全重合：pack 名字里已经带了 ptu/paygo 的区分。所以这里**什么都不渲染**，
  // 口径统一由 📦 标签的 tooltip 交代。
  function _creditRateTag(rate) {
    // 0 / null / undefined 都不出标签：0 的口径由 📦 交代（见上），null 是
    // 「走日包、余额维度不扣」，两者都不该在这里再冒一个标签出来。
    if (!rate) return '';
    const txt = rate === 1 ? '×1（基准）' : `×${rate}`;
    return `<span class="tag" title="费率倍数：以 GLM-5.3 为 1.0，同样的 prompt 花 ${rate} 倍余额（实测，非官方标价）">${esc(txt)}</span>`;
  }
  // 「近 3 次耗时」单元格的 tooltip：逐条列出样本（新→旧），并对照 14 天均值
  function _recentMsTitle(st) {
    const ring = (st && st.recent_ms) || [];
    // 无样本（新模型 / 只有 0 耗时的失败请求）：单元格显示 —，这里也给一句
    // 说明，别让悬停什么反应都没有
    if (!ring.length) {
      return st && st.count ? ' title="还没有带耗时的实测；重启后的前几次请求会陆续补上"' : '';
    }
    const list = ring.map((ms, i) => `第 ${i + 1} 近：${fmtMs(ms)}`).join('；');
    const avg = st.avg_ms ? `；14 天均值 ${fmtMs(st.avg_ms)}` : '';
    return ` title="${esc(`近 ${ring.length} 次实测：${list}${avg}`)}"`;
  }
  const el = document.getElementById('groups');
  // 搜索时基于原始 MODELS.groups 生成过滤视图（浅拷贝组、过滤模型行），
  // 不改数据源；COLLAPSED 完全不参与搜索态的折叠判断。
  const searching = MODEL_QUERY.trim() !== '';
  const all = MODELS.groups || [];
  // Trae Max 模式开关：仅当目录里有 trae/traeintl/traepat 通道时显示。
  // 防御性判 style：node 测试的 mock DOM element 不带 style 属性，直接写会抛
  // TypeError（renderGroups 在测试里被直接调用）。真实浏览器 element 恒有 style。
  const maxWrap = document.getElementById('trae-max-mode-wrap');
  if (maxWrap && maxWrap.style) {
    const hasTrae = all.some(g => g && /^trae/.test(g.id || ''));
    maxWrap.style.display = hasTrae ? '' : 'none';
    if (hasTrae) {
      if (typeof syncTraeMaxModeControl === 'function') syncTraeMaxModeControl(window.TRAE_MAX_MODE !== false);
    }
  }
  // 后端读一次就清空：这次的 pinned_top 只够画一轮，下一次 GET /ui/api/models
  // （切页签、手动刷新等）拿到的是空数组，自然回到按 id 排序。
  //
  // 只在列表数据**带着** pinned_top 时才覆盖本地那份：行内「置顶」先写本地再
  // 用当前（旧的）MODELS 重画，若此时无条件覆盖，会把刚置顶的条目抹掉——表现
  // 就是「点完立刻恢复原序」。
  if (Array.isArray(MODELS.pinned_top)) window.MODELS_TOP = MODELS.pinned_top;
  const groups = orderTopGroups(searching ? filteredModelGroups(all, MODEL_QUERY) : all);
  const shownModels = groups.reduce((n, g) => n + g.models.length, 0);
  const dm = MODELS.default_model || '';
  document.getElementById('model-summary').textContent = searching
    ? `命中 ${groups.length} 个通道 · ${shownModels} 个模型 · 搜索「${MODEL_QUERY.trim()}」`
    : `${all.length} 个通道 · ${shownModels} 个模型` + (dm ? ` · 默认 ${dm}` : '');
  const hidden = (MODELS.hidden_models || []).length;
  const hiddenBtn = document.getElementById('hidden-models-btn');
  if (hiddenBtn) hiddenBtn.textContent = `已隐藏${hidden ? ' ' + hidden : ''}`;
  // 搜索态下视图强制全展开、且不允许写折叠偏好，全部展开/折叠按钮禁用
  ['models-expand', 'models-collapse'].forEach(id => {
    const b = document.getElementById(id);
    if (b) b.disabled = searching;
  });
  if (!groups.length) {
    el.innerHTML = searching
      ? `<div class="empty">没有匹配「${esc(MODEL_QUERY.trim())}」的通道或模型 <button class="ghost" data-clear-model-search>清空搜索</button></div>`
      : '<div class="empty">没有可用通道</div>';
    return;
  }
  el.innerHTML = groups.map(g => {
    const h = g.health || {};
    // 一次性置顶（2026-12-19）：整体排到最前的通道组，以及组内那几行
    const topHit = topHitOf(g);
    const okFlag = (g.id === 'codebuddy')
      ? (h.authenticated && (h.token_valid !== false || h.accounts_usable > 0))
      : ('configured' in h ? h.configured !== false : (h.ready !== false && h.started !== false));
    const healthTxt = g.id === 'codebuddy'
      ? (!h.authenticated ? '未登录'
         : (h.accounts_usable === 0 ? '凭据失效'
            : (h.accounts_total > 1 ? `已登录 ${h.accounts_total} 个账号` : '已登录')))
      : h.base_url ? esc(h.base_url.replace(/^https?:\/\//, '')) : (okFlag ? '正常' : '未就绪');
    const rows = g.models.map(m => {
      const st = m.stats || {};
      const dis = !!m.disabled;
      const sch = m.schedule || null;
      const schWins = sch ? sch.windows.map(w => w[0] + '~' + w[1]).join(', ') : '';
      const schTag = sch
        ? `<span class="tag ${sch.open ? 'ok' : 'bad'}" title="限时可用：${esc(schWins)}${sch.open ? '（当前开放）' : '（当前关闭，窗口外调用被拒）'}">⏰ ${sch.open ? '开放中' : '限时'}</span>`
        : '';
      const schWinsAttr = sch ? esc(JSON.stringify(sch.windows)) : '[]';
      const dim = dis ? ' style="opacity:.5"' : '';
      const ord = m.order || null;
      // 裸名顺序在所有同名模型行共享；不能把其他候选的标记染成本行冷却。
      // 渠道封禁会随同 provider 的每个候选重复下发，单独去重/展示，不算模型冷却。
      const marksByTarget = new Map(), blocksByTarget = new Map();
      ((ord && ord.marks) || []).forEach(k => {
        const marks = k.reason === 'channel_block' ? blocksByTarget : marksByTarget;
        const old = marks.get(k.target);
        if (!old || k.cooldown_s > old.cooldown_s) marks.set(k.target, k);
      });
      const ordMarks = [...marksByTarget.values()];
      const ordBlocks = [...blocksByTarget.values()];
      const ownTarget = g.id + '/' + bareModelId(m.id, g.id);
      const ownMark = marksByTarget.get(ownTarget);
      const otherMarks = ordMarks.filter(k => k.target !== ownTarget);
      const markDetail = k => `${k.target}（剩余 ${k.cooldown_s} 秒）`;
      const cooldownTitle = [
        ownMark ? '本通道模型冷却：' + markDetail(ownMark) : '本通道模型未标记冷却：' + ownTarget,
        otherMarks.length ? '其他候选冷却：' + otherMarks.map(markDetail).join('、') : '',
      ].filter(Boolean).join('；');
      const clearTitle = '清候选冷却：清除整条顺序的目标级标记（不改顺序、不清渠道封禁）；目标：'
        + (ord ? [...new Set(ord.targets)].join('、') : '')
        + '；当前有标记：' + ordMarks.map(markDetail).join('、');
      const ordTitle = ord
        ? '候选上游顺序：' + ord.targets.join(' → ') + '；' + cooldownTitle
          + (ordBlocks.length ? '；渠道封禁：' + ordBlocks.map(markDetail).join('、') : '')
        : '';
      // 新目录可能尚未做扣费验证；不能让旧的固定 tooltip 把待验条目说成实测。
      const quotaTitle = String(m.quota_pack || '').includes('待验证')
        ? '仅核实上游目录启用，未做生成及扣费验证；实际扣费归属待验证'
        : '这份用量记在哪：该模型每次调用都记在这里，记满了即止（实测归因，非估算）';
      const ordTag = ord
        ? `<span class="tag ${ownMark ? 'bad' : 'ok'}" title="${esc(ordTitle)}">⇄ ${ord.targets.length}${ownMark ? ' · 本通道模型冷却' : ''}${otherMarks.length ? ' · 候选冷却：' + esc(otherMarks.map(k => k.target).join('、')) : ''}</span>`
          + ordBlocks.map(k => `<span class="tag bad" title="${esc('渠道封禁：' + markDetail(k) + '；独立于模型冷却，清候选冷却不会解除')}" >⛔ ${k.target === g.id + '/*' ? '本通道渠道封禁' : '候选渠道封禁：' + esc(k.target)}</span>`).join('')
        : '';
      const highlighted = HIGHLIGHTED_MODELS.has(modelHighlightKey(g.id, m.id));
      const topPin = topHit && topHit.models.has(bareModelId(m.id, g.id));
      return `<tr class="${[highlighted ? 'highlighted' : '', topPin ? 'model-top' : ''].filter(Boolean).join(' ')}">
        <td${dim} data-model-key="${esc(modelHighlightKey(g.id, m.id))}"><span class="mono">${esc(bareModelId(m.id, g.id))}</span>
            ${_copyBtnHtml(g.id, bareModelId(m.id, g.id))}
            ${m.is_default ? '<span class="badge-default">✦ 默认</span>' : ''}
            ${dis ? '<span class="tag bad">已停用</span>' : ''}
            ${schTag}
            ${ordTag}</td>
        <td class="muted"${dim}>${esc(m.name || '')}</td>
        <td${dim}>${m.credits != null ? `<span class="tag">${esc(m.credits)}</span>` : ''}${m.support ? `<span class="tag" title="受账号限制，仅支持：${esc((m.support.accounts || []).join('、'))}（转发时自动跳过不支持的账号）">部分账号</span>` : ''}${m.tier ? `<span class="tag">${esc(m.tier)}</span>` : ''}${m.quota_pack ? `<span class="tag ok" title="${esc(quotaTitle)}">📦 ${esc(m.quota_pack)}</span>` : ''}${_creditRateTag(m.credit_rate)}${m.reasoning ? '<span class="tag">reasoning</span>' : ''}</td>
        <td class="num mono muted"${dim}>${st.count || '—'}</td>
        <td class="num mono muted"${dim}${_recentMsTitle(st)}>${st.recent_count && st.recent_avg_ms != null ? fmtMs(st.recent_avg_ms) : '—'}</td>
        <td class="num" style="white-space:nowrap">
            <button class="primary" onclick='runTest(${jsq(g.id)},${jsq(bareModelId(m.id, g.id))})'>测试</button>
            <!-- 候选顺序的**编辑**入口只在「模型顺序」页签：这张表行多列窄，塞进去
                 既挤又难找（用户当初就是在这一列里找不到它）。行内只留一个
                 徽标，区分本通道模型、其他候选冷却与渠道封禁。下面菜单里的
                 「加入顺序」只做一件事：把本行追加到最匹配那张卡的末位。 -->
            ${ordMarks.length ? `<button class="ghost" title="${esc(clearTitle)}" onclick='clearOrderMarks(${jsq(g.id)},${jsq(bareModelId(m.id, g.id))})'>清候选冷却</button>` : ''}
            <button class="${dis ? 'primary' : 'ghost'}" title="${dis ? '重新启用后可正常调用' : '停用后调用此模型的请求直接失败'}" onclick='toggleModel(${jsq(g.id)},${jsq(m.id)},${dis ? 'false' : 'true'})'>${dis ? '启用' : '停用'}</button>
            <!-- 低频操作收进「…」：设为默认 / 时段 / 加入顺序 / 隐藏。用原生 details，
                 键盘与读屏免费可用；点外面/按 Esc/点菜单项由 closeRowMenus 收起。 -->
            <details class="row-more">
              <!-- 说明只挂在「…」上、菜单项一律不带 title（2026-12-19 用户实报）：
                   每项各有一条 title 时，鼠标从「…」滑进菜单会逐条跳变，而且浮层
                   盖住了触发点，看起来像同一条提示在乱换。菜单项文字本身已经
                   说清做什么，下面括号里的补充写在这条 HTML 注释里备查：
                     - 设为默认：客户端未带 model 时自动改用此模型（不影响已指定 model 的请求）
                     - 时段：仅在窗口内可调用，窗口外直接失败（支持跨天）
                     - 置顶：一次性排到列表最前，下次取列表恢复原顺序
                     - 加入顺序：追加到名字最匹配的「顺序」卡片末位；没有就新建一张
                     - 隐藏：只从模型列表和选择器隐藏；直接点名仍可调用 -->
              <summary class="ghost" title="模型设置 · 设为默认 · 时段 · 置顶 · 加入顺序 · 隐藏" aria-label="更多操作：模型设置、设为默认、时段、置顶、加入顺序、隐藏">…</summary>
              <div class="row-more-menu">
                <button class="ghost" onclick='openModelDefaults(${jsq(g.id)},${jsq(m.id)})'>模型设置</button>
                ${(m.is_default || dis) ? '' : `<button class="ghost" onclick='setDefault(${jsq(g.id)},${jsq(m.id)})'>设为默认</button>`}
                <button class="ghost" onclick='openScheduleModal(${jsq(g.id)},${jsq(m.id)},${schWinsAttr})'>${sch ? '时段·' + sch.windows.length : '时段'}</button>
                <button class="ghost" onclick='modelMoveToTopFromRow(${jsq(g.id)},${jsq(m.id)})'>置顶</button>
                <button class="ghost" onclick='orderAppendFromRow(${jsq(g.id)},${jsq(m.id)})'>加入顺序</button>
                <button class="ghost" onclick='hideModel(${jsq(g.id)},${jsq(m.id)})'>隐藏</button>
              </div>
            </details>
        </td></tr>`;
    }).join('');
    const gdis = !!g.disabled;
    const isDefaultProv = g.id === 'codebuddy';
    const swTitle = isDefaultProv ? '默认兜底通道，不能停用'
      : (gdis ? '重新启用该通道' : '停用该通道：调用直接失败，额度页不再展示，顺序页模型置灰');
    return `<div class="group${!searching && COLLAPSED.has(g.id) ? ' collapsed' : ''}${topHit ? ' model-top-group' : ''}" data-gid="${esc(g.id)}"${gdis ? ' style="opacity:.55"' : ''}>
      <div class="group-head" title="点击折叠/展开">
        <span class="dot" style="background:${gdis ? 'var(--muted)' : (okFlag ? 'var(--ok)' : 'var(--err)')}"></span>
        <span class="name">${esc(g.name)}</span>
        <span class="provider-id muted">${g.id}</span>
        ${topHit ? '<span class="tag ok" title="刚置顶的模型在这个通道；下一次刷新自动恢复原顺序">📌 置顶</span>' : ''}
        ${gdis ? '<span class="tag bad">已停用</span>' : ''}
        <span class="provider-health ${okFlag ? 'ok' : 'bad'}">${healthTxt}</span>
        <span class="provider-enable ui-ctl-row" title="${swTitle}" onclick="event.stopPropagation()">
          <span class="ui-ctl-host" data-prov-enable="${esc(g.id)}"
                data-prov-enabled="${gdis ? '0' : '1'}"${isDefaultProv ? ' data-prov-locked="1"' : ''}></span>
          <span class="ui-ctrl-label">启用</span>
        </span>
        <span class="spacer"></span>
        ${(g.id === 'codebuddy' && h.accounts_total > 0)
          ? `<button class="ghost" title="查看账号额度与登录状态" onclick='event.stopPropagation();switchTab(&quot;benefits&quot;)'>账号</button>` : ''}
        ${g.refreshable ? `<button class="ghost" title="从上游官方/逆向目录强制重新拉取，发现新增模型" onclick='event.stopPropagation();refreshProviderModels(${jsq(g.id)},this)'>↻ 重新拉取</button>` : ''}
        <span class="muted" style="font-size:12px">${g.models.length} 个模型</span>
        <span class="chev">▾</span>
      </div>
      <table>
        <thead><tr><th>模型 ID</th><th>名称</th><th>标签</th>
          <th class="num" title="本代理转发的、近 14 天的成功+失败请求数。按实际转发的通道和模型名统计（不是按客户端原始请求里的名字），最久保留 30 天。">近 14 天请求</th>
          <th class="num" title="取最近 3 次有耗时的实测（悬停看逐次明细）。14 天均值在模型换代、上游调参后和当下体感差得太远，所以这里只看近几次">近 3 次耗时</th><th class="num">操作</th></tr></thead>
        <tbody>${rows}</tbody>
      </table></div>`;
  }).join('');
  mountGroupEnableControls();
  refreshStickyVars();
}

/** 把模型页每个通道组头的「启用」原生 checkbox 换成 Prism Checkbox。
 *  renderGroups 每次重画 el.innerHTML 都会生成新的 host；旧挂载已被 DOM
 *  替换带走，这里只给当前这批 host 挂。未注册/不存在的函数直接跳过（原生
 *  外壳由 ui_controls.js 兜底，不依赖 bridge 已合入）。 */
function mountGroupEnableControls() {
  if (typeof document === 'undefined' || !document.querySelectorAll) return;
  const render = (typeof window !== 'undefined' && window.uiControls)
    ? window.uiControls.renderPrismCheckbox : null;
  if (typeof render !== 'function') return;
  document.querySelectorAll('.provider-enable [data-prov-enable]').forEach((host) => {
    if (host._uiCtl) return; // 已经挂过（同一批 DOM 没换）
    const id = host.getAttribute('data-prov-enable');
    const enabled = host.getAttribute('data-prov-enabled') === '1';
    const locked = host.getAttribute('data-prov-locked') === '1';
    render(host, {
      checked: enabled,
      disabled: locked,
      ariaLabel: (enabled ? '停用' : '启用') + ' ' + id + ' 通道',
      onChange: (on) => toggleProvider(id, on),
    });
  });
}

let RECENT_PAGE = 1, RECENT_SIZE = 20;
let RECENT_SEQ = 0;  // 并发防抖：仅最后一次请求的结果生效（范围/翻页快速切换时）
let RECENT_QS = null;  // 已渲染结果对应的查询串；相同则跳过（多次 render 不重复打请求）

// ---- 积分合计（按需展示）----
// RECENT_CREDIT：本次查询的筛选后全量合计（后端 credit_total）。
// CREDIT_SHOWN：用户点了按钮才展开；CREDIT_QS：这份数字对应的查询串。
// 三者缺一不可——没有 CREDIT_QS 的话，用户改了筛选，旧合计会继续挂在
// 新筛选的表格上面，那是比不显示更糟的误导。
let RECENT_CREDIT = null;
let CREDIT_SHOWN = false;
let CREDIT_QS = null;

function fmtCreditTotal(n) {
  // 合计常有小数长尾（0.1+0.2 这类浮点累加），固定两位；整数不补 .00
  const v = Number(n) || 0;
  return Number.isInteger(v) ? String(v) : v.toFixed(2);
}

/** 合计区域：未展开时只是一个按钮；展开后显示数字 + 收起按钮。 */
function creditTotalHtml() {
  if (!RECENT_CREDIT) return '';
  const c = RECENT_CREDIT;
  // **有数据行但没有积分**（count=0）也要给出入口，不能整块消失。
  //
  // 2026-11-09 用户实报：加了筛选（如 channel=yuntoken / model=claude-*）后
  // 按钮不见了。原因是这些通道不返回积分消耗，`count` 为 0，而当时的判断是
  // `!count → return ''`。用户的观感却是「功能没了」——尤其筛完之后正是最想
  // 知道「这批请求到底花没花钱」的时候。
  //
  // 现在的处理：**有行就显示按钮**；count=0 时展开显示「该范围内无积分记录」，
  // 明确回答「不是没算，是这些请求本来就没报消耗」。只有连行都没有（total=0，
  // 表格本身空着）才整块隐藏——那时按钮也没有意义。
  if (!c.count && !c.rows) return '';
  if (!CREDIT_SHOWN) {
    return `<button class="ghost" onclick="toggleCreditTotal()" ` +
      `title="把当前筛选范围内的积分累加起来（全量，不是当前页）">Σ 积分合计</button>`;
  }
  if (!c.count) {
    return `<span class="credit-total muted" ` +
      `title="当前筛选范围内没有任何一行带积分消耗（上游未上报）">` +
      `该范围内无积分记录` +
      `<button class="ghost" onclick="toggleCreditTotal()">收起</button></span>`;
  }
  const parts = [`合计 <b style="color:var(--ok)">${esc(fmtCreditTotal(c.total))}</b>`];
  if (c.estimated) {
    parts.push(`<span class="muted">其中估算 ${esc(fmtCreditTotal(c.estimated))}</span>`);
  }
  parts.push(`<span class="muted">${c.count} 条</span>`);
  return `<span class="credit-total" title="当前筛选范围内全量积分合计（与翻页无关）">` +
    parts.join(' · ') +
    `<button class="ghost" onclick="toggleCreditTotal()">收起</button></span>`;
}

function toggleCreditTotal() {
  CREDIT_SHOWN = !CREDIT_SHOWN;
  // 只更新合计那一个小容器，不重跑整表（合计与行数据无关，没必要再请求）
  const slot = document.getElementById('recent-credit-total');
  if (slot) slot.innerHTML = creditTotalHtml();
  else renderRecent();  // 容器不在（分页条还没渲染）：退回整表重绘
}

function recentGo(p) { RECENT_PAGE = p; renderRecent(); }
function recentSize(v) { RECENT_SIZE = +v; RECENT_PAGE = 1; renderRecent(); }

// 页码序列：首尾常驻，当前页 ±1，间隔以 '…' 占位
function recentPages(cur, total) {
  const wanted = new Set([1, total, cur - 1, cur, cur + 1]);
  const pages = [...wanted].filter(p => p >= 1 && p <= total).sort((a, b) => a - b);
  const out = [];
  let prev = 0;
  for (const p of pages) {
    if (p - prev > 1) out.push('…');
    out.push(p);
    prev = p;
  }
  return out;
}

// 服务端分页：直接读 logs/metrics.jsonl + 30 天归档，突破进程内 200 条上限。
// 该接口最慢（要全量扫归档），故对「相同查询」直接跳过（RECENT_QS），
// 并在飞请求由 api() 的 GET 去重兜住。
// 发送追踪在客户端列以蓝色「详情」展示，点击（或键盘 Enter/Space）弹层查看明细。
var USAGE_TRACES = new Map();
var USAGE_TRACE_SEQ = 0;
// 弹窗内的 TTFT / 总耗时趋势状态：每次打开弹窗换一份对象，异步响应回来时
// 按对象身份核对，避免上一份请求（或已被关掉的弹窗）把曲线写进新弹窗。
var TRACE_STATE = null;

function usageTraceHtml(row, label) {
  const trace = row && row.usage_trace;
  if (!trace) return '';
  const key = String(++USAGE_TRACE_SEQ);
  USAGE_TRACES.set(key, row);
  const text = label != null && label !== '' ? label : '—';
  return `<button type="button" class="ghost usage-trace-trigger client-name" data-trace-key="${key}"
    title="查看发送追踪详情" aria-haspopup="dialog" aria-label="查看发送追踪详情"
    onclick="openUsageTrace(this)">${text}</button>`;
}

function traceReasonText(reason) {
  const map = {
    initial: '首次发送',
    retry: '同账号重试',
    account_switch: '同渠道换号',
    cooldown: '冷却跳过',
    gated: '停用/时段限制',
    channel_blocked: '风控拦截',
    context_window_exceeded: '上下文超窗',
    channel_unavailable: '通道不可用',
    channel_unknown_model: '通道无此模型',
    channel_block: '通道拦截',
    transport_error: '传输错误',
  };
  if (map[reason]) return map[reason];
  const http = /^http_(\d+)$/.exec(String(reason || ''));
  if (http) return `HTTP ${http[1]}`;
  return reason ? String(reason) : '已派发';
}

function traceReasonTone(reason) {
  if (reason === 'initial') return 'ok';
  if (reason === 'account_switch' || reason === 'retry') return 'warn';
  if (!reason) return 'ok';
  return 'bad';
}

function traceFilterTagsHtml(filters) {
  const defs = [
    ['provider', '通道'],
    ['model', '模型'],
    ['client', '客户端'],
  ];
  return defs.map(([kind, label]) => {
    const raw = filters[kind];
    if (!raw) return '';
    const shown = kind === 'client' ? fmtClient(raw) : raw;
    return `<button type="button" class="tag trace-filter-tag" data-trace-filter="${kind}"
      onclick="traceRemoveFilter('${kind}')" title="点击去掉该筛选：${esc(raw)}">
      <span class="trace-filter-k">${label}</span><span class="trace-filter-v">${esc(shown)}</span><span class="x" aria-hidden="true">×</span></button>`;
  }).join('') || '<span class="muted" style="font-size:12px">当前未按通道 / 模型 / 客户端筛选</span>';
}

function traceRemoveFilter(kind) {
  const st = TRACE_STATE;
  if (!st || !st.filters || !st.filters[kind]) return;
  st.filters[kind] = '';
  traceRenderTags();
  traceLoadCurves();
}

function traceRenderTags() {
  const st = TRACE_STATE;
  if (!st || !st.body || typeof st.body.querySelector !== 'function') return;
  const el = st.body.querySelector('[data-trace-tags]');
  if (el) el.innerHTML = traceFilterTagsHtml(st.filters || {});
}

function traceSeriesUrl(filters) {
  const qs = [];
  if (typeof RANGE !== 'undefined' && RANGE) {
    if (RANGE.start) qs.push('start=' + encodeURIComponent(RANGE.start));
    if (RANGE.end) qs.push('end=' + encodeURIComponent(RANGE.end));
  }
  for (const [kind, param] of [['provider', 'provider'], ['model', 'model'], ['client', 'client']]) {
    const v = filters[param];
    if (v) qs.push(kind + '=' + encodeURIComponent(v));
  }
  return '/ui/api/trace-series' + (qs.length ? '?' + qs.join('&') : '');
}

// 用全部点画折线；某个指标为 null 时断开（不能连到下一个有效点，否则会把
// 两次不同请求的耗时连成一条看似连续的线）。点数少时额外画点标记，点位多时
// 只保留折线顶点，避免几千个 circle 拖慢弹窗。
function traceChartSvg(metric, points, color) {
  const W = 560, H = 170, padL = 46, padR = 10, padT = 10, padB = 22;
  const innerW = W - padL - padR, innerH = H - padT - padB;
  const t0 = points[0].ts, t1 = points[points.length - 1].ts;
  const vals = points.map(p => p[metric]).filter(v => typeof v === 'number' && isFinite(v));
  if (!vals.length) return '';
  const maxVal = Math.max(...vals);
  const yMax = maxVal > 0 ? maxVal : 1;
  const xOf = ts => t1 > t0 ? padL + (ts - t0) / (t1 - t0) * innerW : padL + innerW / 2;
  // 对数轴：耗时分布长尾严重（真实数据中位数 1.7s、最大 55s），线性轴会把
  // 绝大多数点压在底部几像素里，只剩几根尖刺；log1p 让 1s 档和 50s 档都能看清。
  const logMax = Math.log1p(yMax / 1000);
  const yOf = v => padT + innerH * (1 - Math.log1p(v / 1000) / logMax);
  const grid = [0, 1, 2, 3, 4].map(i => {
    const ratio = i / 4;
    const v = 1000 * Math.expm1(logMax * ratio);
    const y = padT + innerH * (1 - ratio);
    return `<line x1="${padL}" y1="${y.toFixed(2)}" x2="${W - padR}" y2="${y.toFixed(2)}"
      stroke="var(--line-soft)" stroke-width="1"></line>
      <text x="${padL - 6}" y="${(y + 3).toFixed(2)}" text-anchor="end"
        fill="var(--muted)" font-size="10">${esc(fmtMs(Math.round(v)))}</text>`;
  }).join('');
  let d = '';
  let prevValid = false;
  // 直接存点对象而不是 ts：并发请求的 ts 可能落到同一毫秒，靠 ts find 会
  // 在 tooltip 里显示成另一个点的值。
  const drawnPoints = [];
  const circles = [];
  const many = vals.length > 600;
  for (const p of points) {
    const v = p[metric];
    const valid = typeof v === 'number' && isFinite(v);
    if (!valid) { prevValid = false; continue; }
    const x = xOf(p.ts), y = yOf(v);
    d += (prevValid ? 'L' : 'M') + x.toFixed(2) + ' ' + y.toFixed(2) + ' ';
    prevValid = true;
    drawnPoints.push(p);
    if (!many) circles.push(`<circle cx="${x.toFixed(2)}" cy="${y.toFixed(2)}" r="1.7" fill="${color}"></circle>`);
  }
  const hit = `<rect class="hitzone" x="${padL}" y="${padT}" width="${innerW}" height="${innerH}"
    fill="transparent"></rect>`;
  const svg = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(metric)} 趋势"
    onmousemove="traceCurveMove(event, this)" onmouseleave="traceCurveLeave()">
    ${grid}
    <path d="${d.trim()}" fill="none" stroke="${color}" stroke-width="1.5"
      stroke-linejoin="round" stroke-linecap="round"></path>
    ${circles.join('')}
    <text x="${padL}" y="${H - 5}" fill="var(--muted)" font-size="10">${esc(fmtTime(t0))}</text>
    <text x="${W - padR}" y="${H - 5}" text-anchor="end" fill="var(--muted)" font-size="10">${esc(fmtTime(t1))}</text>
    ${hit}
  </svg>`;
  return {svg, geom: {points: drawnPoints, W, padL, innerW, t0, t1}};
}

function traceCurvesHtml(resp) {
  const st = TRACE_STATE;
  const points = Array.isArray(resp && resp.points) ? resp.points : [];
  const total = Number(resp && resp.total != null ? resp.total : points.length);
  const drawn = Number(resp && resp.drawn != null ? resp.drawn : points.length);
  const downsampled = !!(resp && resp.downsampled);
  // 超过后端点上限（默认 400）时只展示最新的一段；总条数仍写出来，避免
  // 用户以为更早的日志被删了。
  const note = total
    ? `共 ${fmtNum(total)} 条日志` +
      (downsampled ? `；仅显示最新 ${fmtNum(drawn)} 个点，TTFT 缺失处断开`
                   : `；曲线使用全部 ${fmtNum(points.length)} 个点，TTFT 缺失处断开`)
    : '';
  if (!points.length) {
    if (st) st.charts = {};
    return `<div class="empty">当前筛选条件下没有可用的耗时数据</div>`;
  }
  if (st) st.charts = {};
  const charts = [
    ['ttft_ms', 'TTFT（首 token 耗时）', 'var(--accent)'],
    ['duration_ms', '总耗时', 'var(--ok)'],
  ];
  const html = charts.map(([metric, title, color]) => {
    const built = traceChartSvg(metric, points, color);
    if (!built) return `<div class="trace-chart" data-metric="${metric}">
      <div class="trace-chart-head"><b>${title}</b></div>
      <div class="empty">没有 ${title} 数据（该指标未记录）</div></div>`;
    if (st) st.charts[metric] = built.geom;
    const valid = points.filter(p => typeof p[metric] === 'number' && isFinite(p[metric]));
    const max = Math.max(...valid.map(p => p[metric]));
    const last = valid[valid.length - 1][metric];
    return `<div class="trace-chart" data-metric="${metric}">
      <div class="trace-chart-head"><b>${title}</b>
        <span>${fmtNum(valid.length)} 个点 · 最高 ${esc(fmtMs(max))} · 最新 ${esc(fmtMs(last))}</span></div>
      ${built.svg}
    </div>`;
  }).join('');
  return html + (note ? `<div class="muted trace-curve-note">${esc(note)}</div>` : '');
}

async function traceLoadCurves() {
  const st = TRACE_STATE;
  if (!st || !st.body || typeof st.body.querySelector !== 'function') return;
  const el = st.body.querySelector('[data-trace-body]');
  if (!el) return;
  const seq = ++st.seq;
  traceCurveLeave();
  el.innerHTML = '<div class="empty">加载中…</div>';
  let resp;
  try {
    if (typeof api !== 'function') throw new Error('接口加载失败');
    resp = await api(traceSeriesUrl(st.filters || {}));
  } catch (e) {
    if (TRACE_STATE !== st || st.seq !== seq) return;
    el.innerHTML = `<div class="trace-error">加载趋势失败：${esc(e && e.message || e)}</div>`;
    return;
  }
  if (TRACE_STATE !== st || st.seq !== seq) return;
  st.data = resp;
  el.innerHTML = traceCurvesHtml(resp || {});
}

function traceCurveMove(event, svg) {
  const st = TRACE_STATE;
  if (!st || !st.charts || !svg || typeof event !== 'object') return;
  const wrap = svg.closest ? svg.closest('.trace-chart') : null;
  const metric = wrap && wrap.dataset ? wrap.dataset.metric : '';
  const geom = st.charts[metric];
  if (!geom || !geom.points.length) return;
  const rect = svg.getBoundingClientRect();
  if (!rect.width) return;
  const sx = (event.clientX - rect.left) / rect.width * geom.W;
  const ratio = (sx - geom.padL) / geom.innerW;
  const targetTs = geom.t0 + Math.max(0, Math.min(1, ratio)) * (geom.t1 - geom.t0);
  // geom.points 按时间升序（与 points 顺序一致），二分找最近的采样点。
  let lo = 0, hi = geom.points.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (geom.points[mid].ts < targetTs) lo = mid + 1; else hi = mid;
  }
  let idx = lo;
  if (idx > 0 && Math.abs(geom.points[idx - 1].ts - targetTs)
      <= Math.abs(geom.points[idx].ts - targetTs)) idx -= 1;
  const point = geom.points[idx];
  if (!point) return;
  const tip = `<div class="t-date">${esc(fmtTimeSec(point.ts))}</div>` +
    `<div class="t-p">TTFT <b>${point.ttft_ms != null ? esc(fmtMs(point.ttft_ms)) : '—'}</b></div>` +
    `<div class="t-p">总耗时 <b>${point.duration_ms != null ? esc(fmtMs(point.duration_ms)) : '—'}</b></div>`;
  if (typeof showChartTip === 'function') {
    showChartTip(tip, {left: event.clientX, top: rect.top + 4, width: 0, bottom: rect.top + 44});
  }
}

function traceCurveLeave() {
  if (typeof hideChartTip === 'function') hideChartTip();
}

function openUsageTrace(trigger) {
  const row = trigger && USAGE_TRACES.get(trigger.dataset.traceKey);
  const overlay = typeof document !== 'undefined' && document.getElementById('overlay');
  if (!row || !overlay) return;
  const trace = row.usage_trace || {};
  const title = document.getElementById('modal-title');
  const body = document.getElementById('modal-body');
  if (!title || !body) return;
  title.textContent = '发送追踪详情';
  const field = (label, value) =>
    `<span class="k">${label}</span><span class="mono">${esc(value)}</span>`;
  const reasons = Array.isArray(trace.send_reasons) && trace.send_reasons.length
    ? trace.send_reasons : [];
  const attempts = Array.isArray(trace.attempts) ? trace.attempts : [];
  const contextTrace = Array.isArray(row.context_trace) ? row.context_trace : [];
  const accountSwitches = reasons.filter(r => r === 'account_switch').length;
  const retries = reasons.filter(r => r === 'retry').length;
  const sameChannelFallback = accountSwitches > 0 || retries > 0 ||
    (typeof trace.send_count === 'number' && trace.send_count > 1);
  const orderSteps = contextTrace.filter(Boolean);
  const orderHasSkip = orderSteps.some(step => step.reason);
  // context_trace 会带上当前候选；成功跨档时至少有“前序失败候选 + 当前候选”两条。
  // 只有一条带 reason 的记录可能是本地拒绝/超窗，不能算已经换到下一档。
  const orderFallback = orderSteps.length > 1;
  const accountText = row.account_name
    ? `${row.account_name}（${row.account || ''}）`
    : (row.account || '—');
  const statusText = row.status ? String(row.status) : '—';
  const durationText = row.duration_ms ? fmtMs(row.duration_ms) : '—';
  const ttftText = row.ttft_ms != null ? fmtMs(row.ttft_ms) : '—';
  const fallbackBadge = (yes, text) =>
    `<span class="tag ${yes ? 'warn' : 'ok'}">${yes ? esc(text) : '否'}</span>`;

  const attemptRows = attempts.length ? attempts.map((a, i) => {
    const reason = a.reason || (i === 0 ? 'initial' : 'retry');
    return `<li class="trace-step">
      <span class="trace-step-time mono">${esc(fmtClockMs(a.ts_ms))}</span>
      <span class="tag ${traceReasonTone(reason)}">${esc(traceReasonText(reason))}</span>
      <span class="mono trace-step-account">${esc(a.account || '未记录账号')}</span>
    </li>`;
  }).join('') : reasons.length ? `<div class="trace-chips">${reasons.map(reason =>
    `<span class="tag ${traceReasonTone(reason)}">${esc(traceReasonText(reason))}</span>`).join('')}</div>
    <div class="muted usage-trace-hint">旧日志只保存原因序列，没有每次发送的秒级时间和账号。</div>`
    : '<div class="muted">没有实际发送记录（可能是本地拒绝，或该通道尚未埋点）。</div>';

  const orderRows = orderSteps.length ? orderSteps.map((step, i) => {
    const reason = step.reason || '';
    const contextText = step.estimated_tokens != null
      ? `上下文 ${fmtNum(step.estimated_tokens)}${step.window ? ` / ${fmtNum(step.window)}` : ''}`
      : '';
    return `<li class="trace-step">
      <span class="trace-step-index mono">${i + 1}</span>
      <span class="tag ${traceReasonTone(reason)}">${esc(traceReasonText(reason))}</span>
      <span class="mono trace-step-target">${esc(step.provider || '?')} / ${esc(step.model || '?')}</span>
      ${contextText ? `<span class="muted trace-step-meta">${esc(contextText)}</span>` : ''}
    </li>`;
  }).join('') : '<div class="muted">这条日志没有模型顺序候选轨迹；单通道直连或旧记录会这样。</div>';

  const sendText = trace.send_count == null ? '未知'
    : `${trace.send_count} 次（${trace.interrupted ? '中途中断' : '已结束'}）`;
  const sameFallbackText = accountSwitches
    ? `是 · 换号 ${accountSwitches} 次`
    : retries ? `是 · 同号重试 ${retries} 次` : '是 · 多次发送';
  const orderBadge = orderFallback
    ? `<span class="tag warn">是 · ${orderSteps.length} 个候选</span>`
    : orderHasSkip
      ? '<span class="tag bad">未换道 · 候选被拦截</span>'
      : '<span class="tag ok">否</span>';
  const errorHtml = row.error
    ? `<div class="trace-error"><b>错误：</b>${esc(row.error)}</div>` : '';
  body.innerHTML = `
    <div class="kv usage-trace-detail">
      ${field('时间', fmtTimeSec(row.ts))}
      ${field('渠道/模型', `${row.provider || '—'} / ${row.model || '—'}`)}
      ${field('账号', accountText)}
      ${field('结果', `${statusText} · 总耗时 ${durationText} · 首 token ${ttftText}`)}
      ${field('发送次数', sendText)}
      <span class="k">同渠道兜底</span><span>${fallbackBadge(sameChannelFallback, sameFallbackText)}</span>
      <span class="k">顺序兜底</span><span>${orderBadge}</span>
    </div>
    ${errorHtml}
    <section class="trace-section">
      <h4>同渠道发送时间线</h4>
      ${attemptRows}
    </section>
    <section class="trace-section">
      <h4>模型顺序 / 跨渠道候选</h4>
      ${orderSteps.length ? `<ol class="trace-timeline">${orderRows}</ol>` : orderRows}
    </section>
    <section class="trace-section trace-curves">
      <h4>TTFT / 总耗时趋势</h4>
      <div class="trace-filter-tags" data-trace-tags></div>
      <div class="trace-curve-body" data-trace-body><div class="empty">加载中…</div></div>
    </section>
    <details class="trace-tech">
      <summary>技术标识</summary>
      <div class="kv usage-trace-detail">
        ${field('日志 ID', row.log_id || '—')}
        ${field('请求 ID', trace.request_id || '—')}
        ${field('会话哈希', trace.session_hash || '—')}
        ${field('来源', trace.source || '—')}
      </div>
    </details>
    <div class="muted trace-note">时间按浏览器时区显示；“同渠道兜底”看重试/换号，“顺序兜底”看模型顺序里的跳过或跨渠道候选。</div>`;
  if (typeof setModalFoot === 'function') {
    setModalFoot('');
  } else {
    const foot = document.getElementById('modal-foot');
    if (foot) foot.innerHTML = '<button type="button" class="ghost" onclick="closeModal()">关闭</button>';
  }
  overlay.classList.add('show');
  const rawClient = typeof row.client === 'string' ? row.client.trim() : (row.client || '');
  TRACE_STATE = {
    row,
    body,
    overlay,
    seq: 0,
    charts: {},
    filters: {
      provider: row.provider || '',
      model: row.model || '',
      client: rawClient,
    },
  };
  traceRenderTags();
  traceLoadCurves();
  const closeBtn = overlay.querySelector('.modal-x');
  if (closeBtn && typeof closeBtn.focus === 'function') closeBtn.focus();
  // 即使调用方给的 trigger 没有 focus（测试桩/合成行），关闭时也必须清掉
  // 悬停浮层，不能把 chart-tip 留在页面上盖住别的弹窗。
  if (typeof MutationObserver === 'function') {
    const observer = new MutationObserver(() => {
      if (!overlay.classList.contains('show')) {
        observer.disconnect();
        traceCurveLeave();
        if (trigger && typeof trigger.focus === 'function' && trigger.isConnected) {
          trigger.focus();
        }
      }
    });
    observer.observe(overlay, {attributes: true, attributeFilter: ['class']});
  }
}

async function renderRecent() {
  // 日志页不可见时直接跳过：翻页/筛选/范围变化都可能调到这里，别在其它页签白跑。
  if (currentTab() !== 'log') return;
  if (typeof refreshUsageWatch === 'function') refreshUsageWatch();
  const el = document.getElementById('recent');
  const pager = document.getElementById('recent-pager');
  let qs = `start=${encodeURIComponent(RANGE.start)}&end=${encodeURIComponent(RANGE.end)}` +
           `&page=${RECENT_PAGE}&page_size=${RECENT_SIZE}`;
  if (LOG_FILTERS.provider.size)
    qs += `&provider=${encodeURIComponent([...LOG_FILTERS.provider].join(','))}`;
  if (LOG_FILTERS.model.size)
    qs += `&model=${encodeURIComponent([...LOG_FILTERS.model].join(','))}`;
  if (LOG_FILTERS.client.size)
    qs += `&client=${encodeURIComponent([...LOG_FILTERS.client].join(','))}`;
  if (LOG_FILTERS.account.size)
    qs += `&account=${encodeURIComponent([...LOG_FILTERS.account].join(','))}`;
  // 「只看异常」是服务端过滤（判据见 core.metrics.is_error），不是前端对当前页
  // 做筛选——那样只会在 20 条里挑出几条，总数和翻页全错。
  if (LOG_ONLY_ERROR) qs += '&only_error=true';

  // 同一查询已渲染过 → 直接跳过。首屏/切页签/轮询会多次 render(),
  // 该接口要全量扫归档，重复请求代价最高。
  if (qs === RECENT_QS) return;

  const seq = ++RECENT_SEQ;
  let resp;
  try {
    resp = await api('/ui/api/logs?' + qs);
  } catch (e) {
    if (seq !== RECENT_SEQ) return;  // 已被更晚的请求取代
    // 与饼图同款：404/Not Found 基本就是「进程没重启，路由还不存在」，
    // 把这句话说出来，比把后端原话直接铺在表里有用得多。
    const gone = /not found|404/i.test(e.message || '');
    el.innerHTML = `<tr><td colspan="9" class="empty">加载失败：${esc(e.message)}` +
      (gone ? '<br><span class="muted" style="font-size:12px">后端没有这个接口——改完代码后需<b>重启 proxy 进程</b>才会加载新路由。</span>' : '') +
      '</td></tr>';
    pager.innerHTML = '';
    return;
    // 失败路径不记 RECENT_QS：下次渲染（轮询/切回页签）应当重试，而不是拿着旧视图空转
  }
  if (seq !== RECENT_SEQ) return;  // 已被更晚的请求取代
  RECENT_QS = qs;  // 记录已渲染的查询。所有 return 分支都在此行之后，
                   // 故「空结果 / 无行」也照样记，不会切走再回来白重跑一次全量扫描
  const rows = resp.rows || [];
  const total = resp.total || 0;
  const pages = resp.pages || 1;
  RECENT_PAGE = resp.page || 1;  // 后端已收敛到合法区间
  // 客户端、账号筛选候选随日志数据刷新（按出现次数降序，不随已选筛选收缩）
  RANGE_CLIENTS = resp.clients || [];
  RANGE_ACCOUNTS = LOG_FILTERS.provider.size ? (resp.accounts || []) : [];
  renderLogFilters();
  if (!rows.length) {
    // only_error 也算「有筛选」：否则只看异常且结果为空时，会显示
    // 「还没有请求记录」——那句话在用户明明开了异常筛选时是错的。
    const filtered = LOG_FILTERS.provider.size || LOG_FILTERS.model.size
      || LOG_FILTERS.client.size || LOG_FILTERS.account.size || LOG_ONLY_ERROR;
    const empty = LOG_ONLY_ERROR && rows.length === 0 && !LOG_FILTERS.provider.size
      && !LOG_FILTERS.model.size && !LOG_FILTERS.client.size && !LOG_FILTERS.account.size
      ? '所选范围内没有异常请求 🎉'
      : (filtered ? '当前筛选条件下没有请求记录' : (total ? '所选范围内没有请求记录' : '还没有请求记录'));
    const clearFiltersBtn = filtered
      ? `<br><button type="button" class="ghost" onclick="clearAllLogFilters()">清除全部筛选条件</button>`
      : '';
    el.innerHTML = `<tr><td colspan="9" class="empty">${empty}${clearFiltersBtn}</td></tr>`;
    // 空结果也要保留「共 0 条」：否则界面与「请求失败」（catch 分支同样清空
    // pager）长得一模一样，用户没法区分「真的没有异常」和「接口挂了」。
    // 后端在这个响应里本来就给了 total / credit_total，信息是有的，别丢掉。
    pager.innerHTML = `<span class="muted">共 0 条</span>`;
    return;
  }
  USAGE_TRACES = new Map();
  USAGE_TRACE_SEQ = 0;
  el.innerHTML = rows.map(r => {
    const bad = (r.status >= 400 || r.error);
    const ttft = r.ttft_ms != null ? fmtMs(r.ttft_ms) : '—';
    const hasTok = (r.prompt_tokens || r.completion_tokens || r.cached_tokens);
    let tok = '—', tokTip = '';
    if (hasTok) {
      const cacheTxt = r.cached_tokens ? ` · 缓存 ${fmtNum(r.cached_tokens)}` : '';
      tok = `↑${fmtNum(r.prompt_tokens)} ↓${fmtNum(r.completion_tokens)}`;
      tokTip = `输入 ${fmtNum(r.prompt_tokens)} · 输出 ${fmtNum(r.completion_tokens)}${cacheTxt}`;
    }
    // 前缀复用率徽标：**这是判断「缓存有没有失效」唯一正确的读数**。
    //
    // ``cached / prompt`` 会随对话增长自动变小（prompt 含缓存，上一轮 100k 全命中、
    // 这轮 200k 就恒显示 50%），照那个数看会以为缓存只覆盖一半。后端给的
    // ``prefix_reuse`` = 本次 cached ÷**上一轮同账号同模型**的 prompt，1.0 就是
    // 「上一轮的内容全在缓存里」。null = 没有可比对象（会话首请求/刚重启/换了账号），
    // 那不是 0%，必须显示成「—」而不是「0%」。
    //
    // 颜色分级：>=90% 绿（正常延续）、<10% 红（缓存断了：换号或前缀被改）、
    // 中间黄（部分失效，多半是工具定义/系统提示变了）。
    const reuse = (typeof r.prefix_reuse === 'number') ? r.prefix_reuse : null;
    let reuseBadge = '';
    if (r.cached_tokens || reuse != null) {
      const pct = reuse == null ? '—' : `${Math.round(reuse * 100)}%`;
      const tone = reuse == null ? 'muted' : (reuse >= 0.9 ? 'ok' : (reuse < 0.1 ? 'bad' : 'warn'));
      const cachedNum = Number(r.cached_tokens || 0);
      const promptNum = Number(r.prompt_tokens || 0);
      const cacheShareRaw = promptNum > 0 ? Math.round(cachedNum / promptNum * 100) : null;
      // 上游计数抖动/旧脏数据可能让 cached > prompt；和后端 min(cached,prompt) 一样封顶，
      // 不把 120% 这种矛盾数字直接展示给用户。
      const cacheShare = cacheShareRaw == null ? null : Math.min(100, cacheShareRaw);
      const shareTxt = cacheShare == null ? '' : `（占输入 ${cacheShare}%）`;
      const prevTxt = r.prev_prompt_tokens
        ? `（= 命中 ÷ 上一轮输入 ${fmtNum(r.prev_prompt_tokens)}）`
        : '（无上一轮可比）';
      // hover 主要看数字：命中量、占输入比例、复用率，说明压到括号里。
      // 挂 data-tip 走全局即时 tooltip；span 上的原生 title 不在 app.js 的选靶范围，
      // 要悬停约 1 秒才弹，逐行扫日志时很慢。
      const cacheTitle = `缓存命中 ${fmtNum(cachedNum)} tokens${shareTxt} · 复用 ${pct}${prevTxt}`;
      reuseBadge = ` <span class="tag ${tone}" data-tip="${esc(cacheTitle)}">↺ ${pct}</span>`;
      tokTip += ` · 缓存 ${fmtNum(cachedNum)} · 复用 ${pct}`;
    }
    // 积分列**只展示本次请求的真实消耗**（上游实扣或本地估算）。
    //
    // 2026-11-08 用户反馈：没有实扣时会回退去显示 credits_map 里的倍率字符串
    // （``x0.11 credits``），那个值是「每 1M token 的计价倍率」，不是本次消耗，
    // 放在这一列没有意义——同一模型每一行都一样，还容易被误读成「这次花了
    // 0.11 积分」。现在拿不到真实消耗就留空（—），倍率只在「模型顺序」页展示。
    const creditTxt = r.credit != null ? fmtCredit(r.credit) : null;
    // 对账回来的值分两种可信度：唯一对应（time 上只挨着一笔）和「同秒多笔、
    // 按积分挑的那笔」。后端已经写了 reconcile_guessed，这里必须显示出来——
    // 全部渲染成同一种「实扣」，等于把猜测当实测展示。
    const reconTitle = r.reconcile_guessed
      ? `按时间戳把官方逐笔消耗认领到本行（±5s）；同一秒有多笔候选，按积分大小挑的最接近一笔，≠ 严格一一对应`
      : `按时间戳把官方逐笔消耗认领到本行（±5s，双向唯一）`;
    // 「≈」的解释必须**按通道说它真实的算法**。
    //
    // 原先只有一段写死给 trae/zcode 的文案；2026-11-24 起 raccoon / qwenpc 的
    // 余额差也带 ≈ 了，若还挂「按官方账单校准的输入/输出单价」就完全对不上——
    // 用户悬停看到的解释是别的通道的算法，比不解释更误导。
    const estTitle = (() => {
      switch (r.provider) {
        case 'raccoon':
          return '非上游实扣：小浣熊没有任何接口返回单次扣分，这里用「请求前后余额相减」推算；同账号有并发时差值会互相污染（每账号并发闸门默认 2，偏差有界）。账单流水见上游「桌面端 LLM 对话消耗」。';
        case 'qwenpc':
          return '非上游实扣：千问办公不提供单次计费字段，这里用「请求前后剩余额度相减」推算（已过滤上游的读数抖动；对账实测与非流式真实扣费一致）。';
        case 'antigravity':
          return '非上游实扣：按额度池剩余比例的水位落差换算，不是逐请求账单。';
        case 'zcode':
        case 'glm':
          return '本地估算，非上游实扣：按 GLM Coding Plan 官方抵扣系数×token（含时段折扣）。';
        case 'trae':
          return '本地估算，非上游实扣：已实测模型按官方账单校准的输入/输出单价×token（随倍率面板调价自动缩放；会话首请求实测偏高约 2~3 倍），未实测模型按倍率粗估。';
        default:
          return '本地估算，非上游实扣。';
      }
    })();
    // 多账号通道：括号内展示账号名。日志落库的是稳定 id，后端在 /ui/api/logs
    // 按各通道当前 alias 链解析成 account_name（改名后历史行跟着变）。解析不到
    // （trae 旧行存的当时 alias、或已删号）原样显示：UUID 形态截前 6 位、其余
    // 截 12 位，hover 看完整原始值。
    const shown = r.account_name || r.account;
    const acct = r.account
      ? ` <span class="muted acct-name" title="${r.account_name ? '账号 id：' : '账号：'}${esc(r.account)}">(${esc(shown)})</span>`
      : '';
    const clientLabel = r.client ? esc(fmtClient(r.client)) : '—';
    const clientCell = r.usage_trace
      ? usageTraceHtml(r, clientLabel)
      : (r.client ? `<span class="client-name">${clientLabel}</span>` : '<span class="muted">—</span>');
    const creditDisplay = creditTxt == null
      ? ''
      : (r.credit_estimated ? `≈${creditTxt}` : creditTxt);
    // 列宽只能保证常见量级；极端值会被 CSS 省略，title 必须把被截掉的完整显示值补上。
    const creditTitle = creditTxt == null
      ? ''
      : r.credit_estimated
        ? `${estTitle}\n本次显示：${creditDisplay}`
        : r.reconciled
          ? `${reconTitle}${r.reconcile_guessed ? '（按积分猜）' : ''}\n本次显示：${creditTxt}`
          : `上游实扣积分（原始值 ${r.credit}）`;
    return `<tr>
      <td class="mono muted log-time">${fmtTime(r.ts)}</td>
      <td class="log-provider"><span class="provider-cell"><span class="provider-line"><i class="provider-dot" style="display:inline-block;width:8px;height:8px;border-radius:2px;background:${pcolor(r.provider)};margin-right:6px"></i><span class="provider-name mono muted">${r.local_rejection ? '本地拒绝' : esc(r.provider)}</span></span>${acct}</span></td>
      <td class="mono log-model" title="${esc(r.model)}">${esc(r.model)}</td>
      <td class="mono muted log-client" title="客户端来源：X-Client-Name 自声明 > UA 推断（旧记录无此字段）${r.client ? `\n原始值：${esc(r.client)}` : ''}"><span class="client-cell">${clientCell}</span></td>
      <td class="num mono log-ttft">${r.ttft_ms != null ? ttft : '—'}</td>
      <td class="num mono log-duration">${r.duration_ms ? fmtMs(r.duration_ms) : '—'}</td>
      <td class="num mono log-tokens" data-tip="${esc(tokTip)}"><span class="token-line"><span class="token-values">${tok}</span>${reuseBadge}</span></td>
      <td class="num mono log-credit">${creditTxt == null ? '<span class="muted" title="该上游未提供单次积分消耗">—</span>'
        : r.credit_estimated
          ? `<b style="color:var(--ok)" title="${esc(creditTitle)}">${creditDisplay}</b>`
          : r.reconciled
          ? `<b style="color:var(--ok)" title="${esc(creditTitle)}">${creditTxt}${r.reconcile_guessed ? '<span style="font-size:11px;margin-left:2px" title="按积分猜的那笔">?</span>' : ''}</b>`
          : `<b style="color:var(--ok)" title="${esc(creditTitle)}">${creditTxt}</b>`}</td>
      <td class="log-status">${bad ? `<span class="tag bad" title="${esc(r.error || '')}">${esc(r.status || 'ERR')}</span>` : '<span class="tag ok">OK</span>'}</td>
    </tr>`;
  }).join('');
  const nav = (label, page, disabled) =>
    `<button class="ghost" ${disabled ? 'disabled' : ''} onclick="recentGo(${page})">${label}</button>`;
  // 积分合计：**按需展示**（用户 2026-11-08 要求）。
  //
  // 数字来自本次响应的 ``credit_total``——后端用**同一批筛选后的行**算的，
  // 与表格不会对不上。它是「筛选范围内全量」，与翻页无关：翻到第 2 页数字
  // 不变，所以不需要重新请求，按钮只是切换显示。
  //
  // 查询条件一变（改范围/通道/模型/客户端）旧数字就失效了，这里按 qs 比对
  // 自动收起，避免把上一次筛选的合计当成这一次的。
  if (qs !== CREDIT_QS) { CREDIT_QS = qs; CREDIT_SHOWN = false; }
  RECENT_CREDIT = resp.credit_total || null;
  pager.innerHTML =
    `<span class="muted">共 ${total} 条</span>` +
    `<span id="recent-credit-total">${creditTotalHtml()}</span>` +
    `<select title="每页条数" id="recent-page-size" data-prism-select onchange="recentSize(this.value)">` +
      [20, 50, 100].map(n => `<option value="${n}" ${n === RECENT_SIZE ? 'selected' : ''}>${n} 条/页</option>`).join('') +
    `</select>` +
    `<span class="spacer"></span>` +
    nav('«', 1, RECENT_PAGE === 1) +
    nav('‹', RECENT_PAGE - 1, RECENT_PAGE === 1) +
    recentPages(RECENT_PAGE, pages).map(p => p === '…'
      ? '<span class="muted">…</span>'
      : `<button class="${p === RECENT_PAGE ? 'primary' : 'ghost'}" onclick="recentGo(${p})">${p}</button>`).join('') +
    nav('›', RECENT_PAGE + 1, RECENT_PAGE === pages) +
    nav('»', pages, RECENT_PAGE === pages);
  // Prism UI 下拉皮肤（可选依赖）：升级失败就保留原生 select，不影响分页。
  const sizeSel = document.getElementById('recent-page-size');
  if (sizeSel && window.prismUI && typeof window.prismUI.enhanceSelect === 'function') {
    try { window.prismUI.enhanceSelect(sizeSel); } catch (e) {}
  }
}
