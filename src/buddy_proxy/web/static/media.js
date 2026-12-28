// 媒体汇总页：「🎬 视频生成」「🖼️ 图片生成」两个 tab。
//
// 全网关的媒体模型分两套协议：
// - MiniMax H3 图片/视频**不在** chat 模型目录里，走本网关新增的
//   /v1/images/generations 与 /v1/video_generations（异步任务，需要轮询）；
// - codex / antigravity / loomy / runninghub 的生图/生视频模型走
//   /v1/chat/completions，图片/视频 URL 藏在 message.images[] 或 markdown 里。
//
// 卡片列表由两处拼成：MiniMax 固定 4/2 张（health 里标是否配了 key）+ 从
// /ui/api/models 按 type 发现的其它通道媒体模型。loomy 的 seedance 系列上游
// 标了 type=video，但 provider 走的是普通 chat 转发（上游未开放视频生成），
// 必须在前端禁用并标明，不能只是「列出来」。
//
// 评测/测试约束：本文件顶层不能访问 document / fetch / location（node 测试
// 只 eval 纯函数），所有 DOM/网络动作都放在函数里、由 mediaInit/mediaRender
// 懒触发。

const MG_POST_INTERVAL_MS = 5000;
const MG_VIDEO_TIMEOUT_MS = 15 * 60 * 1000;

// MiniMax 固定媒体模型规格（与 media_api.py 的 _VIDEO_SPECS 同口径）。
// 不在 /ui/api/models 里，只能前端写死；接口侧的 /health.media 会带
// image_models / video_models，能用就用它的列表，规格仍以官方文档为准。
const MG_MINIMAX_IMAGE_SPECS = [
  { id: 'MiniMax-H3-Image', desc: '图片生成 · 文生图 / 参考图' },
  { id: 'MiniMax-H3-Image-Highspeed', desc: '图片生成 · 高速版' },
];
const MG_MINIMAX_VIDEO_SPECS = [
  { id: 'MiniMax-H3', desc: '视频生成 · 768P/2K', resolutions: ['768P', '2K'], duration: [4, 15] },
  { id: 'MiniMax-H3-Highspeed', desc: '视频生成 · 高速版 480P/768P', resolutions: ['480P', '768P'], duration: [4, 15] },
  { id: 'MiniMax-H3-Lite', desc: '视频生成 · 轻量版 480P/768P', resolutions: ['480P', '768P'], duration: [4, 15] },
  { id: 'MiniMax-H3-Max', desc: '视频生成 · 旗舰版 480P/768P', resolutions: ['480P', '768P'], duration: [5, 15] },
];

const MG_VIDEO_STATUS_TEXT = {
  queued: '排队中',
  running: '生成中',
  succeeded: '已完成',
  failed: '失败',
  cancelled: '已取消',
};

const MG_DEFAULT_SEL = {
  image: 'minimax/MiniMax-H3-Image',
  video: 'minimax/MiniMax-H3',
};

const mediaState = {
  inited: false,
  health: null,        // /health 的 media 段；null = 尚未加载
  healthLoaded: false,
  healthErr: '',
  sel: { image: MG_DEFAULT_SEL.image, video: MG_DEFAULT_SEL.video },
  forms: { image: {}, video: {} },  // forms[tab][cardKey] = {字段: 值}
  results: { image: null, video: null },
  cards: { image: [], video: [] },
  busy: { image: false, video: false },
  // 视频异步任务状态（跨 tab 切换保留）：
  // {taskId, startedAt, status, url, error, model, polling, inFlight, timer, elapsedTimer}
  videoTask: null,
};

// ---- 纯函数（node 测试直接 eval；不得依赖 DOM/网络） ----

function mgBareId(groupId, id) {
  const gid = String(groupId || '');
  let mid = String(id || '');
  if (gid && mid.startsWith(gid + '/')) mid = mid.slice(gid.length + 1);
  return mid;
}

function mgChatModel(groupId, id) {
  // provider/models_api 剥过前缀的裸名与带前缀的都不重复拼前缀
  const gid = String(groupId || '');
  const mid = String(id || '');
  if (gid && (mid === gid || mid.startsWith(gid + '/'))) return mid;
  return gid ? gid + '/' + mid : mid;
}

// loomy 的 seedance 上游目录标 type=video，但 provider 只把它当普通 chat
// 转发（没有视频生成实现）。必须按通道+模型名特判，不能只看 type。
function mgIsSeedance(groupId, id) {
  const gid = String(groupId || '').toLowerCase();
  const bare = mgBareId(gid, id).toLowerCase();
  return gid === 'loomy' && /seedance/.test(bare);
}

function mgCardDisabled(card) {
  return !!card && !!card.disabled;
}

function mgMinimaxCards(kind, health) {
  const specs = kind === 'image' ? MG_MINIMAX_IMAGE_SPECS : MG_MINIMAX_VIDEO_SPECS;
  let models = specs.map(s => s.id);
  if (health && Array.isArray(health[kind + '_models']) && health[kind + '_models'].length) {
    models = health[kind + '_models'].map(String);
  }
  let configured = true;
  let reason = '';
  if (health && health.configured === false) {
    configured = false;
    reason = '未配置 MiniMax key（写 ~/.buddy-proxy/minimax_api_key 或设 MINIMAX_API_KEY）';
  }
  return models.map(id => {
    const spec = specs.find(s => s.id === id);
    const base = {
      key: 'minimax/' + id,
      groupId: 'minimax',
      id,
      chatModel: 'minimax/' + id,
      kind,
      api: 'minimax',
      name: id,
      desc: (spec && spec.desc) || (kind === 'image' ? '图片生成' : '视频生成'),
      disabled: !configured,
      disabledReason: configured ? '' : reason,
    };
    if (kind === 'video') {
      base.resolutions = (spec && spec.resolutions) || ['480P', '768P'];
      base.duration = (spec && spec.duration) || [4, 15];
    }
    return base;
  });
}

// 从 /ui/api/models 的 groups 里发现媒体模型。
// 返回按「MiniMax 固定卡在前、其它通道按组顺序」排列的卡片数组。
function mgDiscover(models, health) {
  const out = [];
  try {
    out.push(...mgMinimaxCards('image', health));
    out.push(...mgMinimaxCards('video', health));
  } catch (e) { /* 保持容错：目录异常不能打崩页面 */ }
  // 两套卡都拼出来，由调用方（_mgCardsFor）按 tab 的 kind 过滤。
  const groups = (models && Array.isArray(models.groups)) ? models.groups : [];
  for (const g of groups) {
    if (!g || typeof g !== 'object') continue;
    const gid = String(g.id || '');
    if (!gid || gid === 'minimax') continue;
    const list = Array.isArray(g.models) ? g.models : [];
    for (const m of list) {
      if (!m || typeof m !== 'object') continue;
      const rawId = String(m.id || '');
      if (!rawId) continue;
      const bare = mgBareId(gid, rawId);
      const type = String(m.type || '').toLowerCase();
      let kind = '';
      if (type === 'image' || type === 'video') kind = type;
      // type 缺失时用模型名启发式补（老通道/内置模型可能没带 type）
      if (!kind) {
        if (/seedance/i.test(bare)) kind = 'video';
        else if (/gpt-image|image|seedream/i.test(bare)) kind = 'image';
        else if (/video/i.test(bare)) kind = 'video';
      }
      if (!kind) continue;
      const seedance = mgIsSeedance(gid, bare);
      if (seedance) kind = 'video';
      const disabled = !!seedance || !!g.disabled || !!m.disabled;
      let disabledReason = '';
      if (seedance) disabledReason = '上游未开放';
      else if (g.disabled) disabledReason = '通道已停用';
      else if (m.disabled) disabledReason = '模型已停用';
      out.push({
        key: gid + '/' + bare,
        groupId: gid,
        id: bare,
        chatModel: mgChatModel(gid, rawId),
        kind,
        api: 'chat',
        name: String(m.description || m.name || rawId),
        desc: '',
        disabled,
        disabledReason,
        upstreamUnavailable: seedance,
        locked: seedance,
        rawType: type || null,
      });
    }
  }
  return out;
}

function mgFindCard(cards, key) {
  return (cards || []).find(c => c && c.key === key) || null;
}

function mgDefaultFor(tab, cards) {
  const want = MG_DEFAULT_SEL[tab] || '';
  const wantCard = want ? mgFindCard(cards, want) : null;
  if (wantCard && !wantCard.disabled) return want;
  const first = (cards || []).find(c => !c.disabled);
  if (first) return first.key;
  return (cards && cards[0] && cards[0].key) || '';
}

function mgTaskStatus(payload) {
  // 兼容 payload.task 或顶层
  let raw = payload;
  if (raw && typeof raw === 'object' && raw.task && typeof raw.task === 'object') raw = raw.task;
  const s = String((raw && (raw.status || raw.task_status)) || '').toLowerCase();
  if (s === 'succeeded' || s === 'success' || s === 'completed' || s === 'done') return 'succeeded';
  if (s === 'failed' || s === 'error') return 'failed';
  if (s === 'cancelled' || s === 'canceled') return 'cancelled';
  if (s === 'running' || s === 'processing' || s === 'in_progress') return 'running';
  if (s === 'queued' || s === 'pending' || s === 'submitted') return 'queued';
  return s || '';
}

function mgContentUrls(content) {
  // content 可能是 {url}、url 字符串、或 [{url}, ...]
  const out = [];
  if (!content) return out;
  if (typeof content === 'string') {
    if (content.trim()) out.push(content.trim());
    return out;
  }
  if (Array.isArray(content)) {
    for (const c of content) out.push(...mgContentUrls(c));
    return out;
  }
  if (typeof content === 'object') {
    const u = content.url || content.video_url || content.image_url;
    if (typeof u === 'string' && u.trim()) out.push(u.trim());
  }
  return out;
}

function mgNormalizeTask(payload) {
  let raw = payload;
  if (raw && typeof raw === 'object' && raw.task && typeof raw.task === 'object') raw = raw.task;
  if (!raw || typeof raw !== 'object') raw = {};
  const urls = mgContentUrls(raw.content);
  const status = mgTaskStatus(raw);
  let error = '';
  const e = raw.error;
  if (typeof e === 'string') error = e;
  else if (e && typeof e === 'object') error = String(e.message || e.code || '');
  const taskId = String(raw.id || raw.task_id || '');
  const url = urls[0] || (typeof raw.url === 'string' ? raw.url : '');
  const progress = (typeof raw.progress === 'number') ? raw.progress : null;
  return { taskId, status, url, error, progress, content_urls: urls };
}

function mgIsTerminalStatus(status) {
  return status === 'succeeded' || status === 'failed' || status === 'cancelled';
}

function mgStatusLabel(status) {
  if (!status) return '未知状态';
  return MG_VIDEO_STATUS_TEXT[status] || status;
}

function mgTextFromContent(content) {
  // chat message.content 可能是字符串或 [{type:'text', text}] 数组
  if (typeof content === 'string') return content;
  if (Array.isArray(content)) {
    return content.map(p => {
      if (typeof p === 'string') return p;
      if (p && typeof p === 'object' && typeof p.text === 'string') return p.text;
      return '';
    }).filter(Boolean).join('\n');
  }
  return '';
}

function mgParseOutputs(content, images, kind) {
  // 汇总 chat 响应里的媒体：message.images[] 优先，其次文本里的 markdown。
  // 返回 {images:[url...], videos:[url...], text}。
  const imgs = [];
  const vids = [];
  if (Array.isArray(images)) {
    for (const it of images) {
      if (!it) continue;
      if (typeof it === 'string') { imgs.push(it); continue; }
      const iu = it.image_url;
      const url = (iu && typeof iu === 'object') ? iu.url : (typeof iu === 'string' ? iu : '');
      if (typeof url === 'string' && url.trim()) {
        const isVid = /\.(mp4|webm|mov)(\?|#|$)/i.test(url.trim());
        if (isVid || kind === 'video') vids.push(url.trim());
        else imgs.push(url.trim());
      }
    }
  }
  const text = mgTextFromContent(content);
  const rest = [];
  // markdown 图片 ![alt](url) 与链接 [text](url)。先匹配图片，避免把图片 URL
  // 再当普通链接重复收录。
  const imgRe = /!\[[^\]]*\]\(\s*(https?:\/\/[^)\s]+)\s*(?:"[^"]*")?\s*\)/g;
  let m;
  while ((m = imgRe.exec(text)) !== null) {
    const url = m[1];
    const isVid = /\.(mp4|webm|mov)(\?|#|$)/i.test(url);
    if (isVid) vids.push(url); else imgs.push(url);
  }
  const linkRe = /\[[^\]]*\]\(\s*(https?:\/\/[^)\s]+)\s*(?:"[^"]*")?\s*\)/g;
  while ((m = linkRe.exec(text)) !== null) {
    if (m.index > 0 && text[m.index - 1] === '!') continue; // 图片链接已被上面处理
    const url = m[1];
    if (imgs.includes(url) || vids.includes(url)) continue;
    const isVidExt = /\.(mp4|webm|mov)(\?|#|$)/i.test(url);
    if (isVidExt || kind === 'video') vids.push(url); else rest.push(url);
  }
  // 普通网页链接不算媒体输出；text 里保留给调用方展示
  return { images: imgs, videos: vids, links: rest, text };
}

function mgErrText(body, status) {
  const pick = o => (o && typeof o === 'object' && typeof o.message === 'string') ? o.message : '';
  return pick(body) || pick(body && body.error)
    || (body && body.detail && (pick(body.detail) || pick(body.detail.error)))
    || (typeof (body && body.detail) === 'string' ? body.detail : '')
    || (status + ' error');
}

function mgCurlText(tab, card, origin) {
  const base = String(origin || 'http://127.0.0.1:8787');
  if (!card) return '';
  if (card.api === 'minimax') {
    if (tab === 'image') {
      return [
        '# 文生图（MiniMax 官方接口，固定走本机网关）',
        `curl -s ${base}/v1/images/generations \\`,
        "  -H 'Content-Type: application/json' \\",
        `  -d '{"model":"${card.chatModel.replace(/^minimax\//, '')}","prompt":"一只橘猫在窗台上晒太阳","aspect_ratio":"16:9","area":"2K","n":1,"response_format":"url"}'`,
        '',
        '# 图片编辑（参考图 1~16 张，支持公网 URL / data URI / mm_file://）',
        `curl -s ${base}/v1/images/edits \\`,
        "  -H 'Content-Type: application/json' \\",
        `  -d '{"model":"${card.chatModel.replace(/^minimax\//, '')}","prompt":"把背景换成海边","images":[{"image_url":"https://example.com/a.png"}],"size":"1024x1024","n":1}'`,
      ].join('\n');
    }
    return [
      '# 视频生成（异步：先建任务拿 task_id，再轮询状态）',
      `curl -s ${base}/v1/video_generations \\`,
      "  -H 'Content-Type: application/json' \\",
      `  -d '{"model":"${card.chatModel.replace(/^minimax\//, '')}","content":[{"type":"text","text":"镜头缓缓推近，一位工程师在屏幕前写代码"}],"duration":5,"resolution":"768P","ratio":"16:9","generate_audio":true}'`,
      '',
      '# 查询任务状态（status: queued / running / succeeded / failed / cancelled）',
      `curl -s ${base}/v1/video_generations/TASK_ID`,
      '',
      '# 取消排队中的任务 / 删除终态任务',
      `curl -s -X DELETE ${base}/v1/video_generations/TASK_ID`,
    ].join('\n');
  }
  // 其它通道走 /v1/chat/completions
  const model = card.chatModel;
  if (tab === 'image') {
    const extra = card.groupId === 'codex'
      ? ',"size":"1024x1024","quality":"standard"'
      : card.groupId === 'loomy'
        ? ',"size":"2304x1728","n":1'
        : card.groupId === 'runninghub'
          ? ',"aspectRatio":"1:1","resolution":"2K"'
          : '';
    return [
      '# 走 /v1/chat/completions（图片 URL 在 message.images[] 或 content 的 markdown 里）',
      `curl -s ${base}/v1/chat/completions \\`,
      "  -H 'Content-Type: application/json' \\",
      `  -d '{"model":"${model}","messages":[{"role":"user","content":"画一只橘猫在窗台上晒太阳"}],"stream":false${extra}}'`,
    ].join('\n');
  }
  const extraV = card.groupId === 'runninghub'
    ? ',"aspectRatio":"16:9","resolution":"2K","duration":5'
    : '';
  return [
    '# 走 /v1/chat/completions（非流式阻塞到任务完成，最长约 10 分钟）',
    `curl -s ${base}/v1/chat/completions \\`,
    "  -H 'Content-Type: application/json' \\",
    `  -d '{"model":"${model}","messages":[{"role":"user","content":"一枚火箭从海面升空，镜头跟随"}],"stream":false${extraV}}'`,
  ].join('\n');
}

// ---- DOM 助手 ----

function _mgBase() { return location.origin; }
function _mgEl(id) { return document.getElementById(id); }
function _mgErrFromBody(body, status) { return mgErrText(body, status); }

function _mgSetErr(tab, msg) {
  const el = _mgEl('mg-' + tab + '-err');
  if (!el) return;
  el.textContent = msg || '';
  el.classList.toggle('show', !!msg);
}

function _mgCardByKey(tab, key) {
  // 卡片缓存未建时（首次进入还没 render）现算一份，避免选中校验拿到空列表
  let cards = mediaState.cards && mediaState.cards[tab];
  if (!cards || !cards.length) {
    cards = _mgCardsFor(tab);
    mediaState.cards = mediaState.cards || {};
    mediaState.cards[tab] = cards;
  }
  return { cards, card: mgFindCard(cards, key) };
}

function _mgSelected(tab) {
  return _mgCardByKey(tab, mediaState.sel[tab]).card;
}

async function _mgFetchJson(path, opts) {
  const r = await fetch(_mgBase() + path, opts);
  if (!r.ok) {
    const body = await r.json().catch(() => ({}));
    throw new Error(_mgErrFromBody(body, r.status));
  }
  return r.json();
}

// ---- 表单值与渲染 ----

function _mgDefaultForm(tab, card) {
  if (!card) return {};
  if (card.api === 'minimax') {
    if (tab === 'image') {
      return { prompt: '', aspect: '1:1', area: '2K', size: '', n: 1 };
    }
    return {
      prompt: '',
      resolution: (card.resolutions && card.resolutions[0]) || '768P',
      duration: 5,
      ratio: '16:9',
      first_frame: '',
      generate_audio: true,
    };
  }
  if (tab === 'image') {
    if (card.groupId === 'codex') {
      return { prompt: '', size: '', quality: '', background: '' };
    }
    if (card.groupId === 'loomy') {
      return { prompt: '', size: '2304x1728', n: 1 };
    }
    if (card.groupId === 'antigravity') {
      return { prompt: '', ref: '' };
    }
    if (card.groupId === 'runninghub') {
      return { prompt: '', ref: '', aspectRatio: '', resolution: '' };
    }
    return { prompt: '' };
  }
  // 视频：runninghub / 其它 chat 通道
  return { prompt: '', first_frame: '', aspectRatio: '', resolution: '', duration: '', negativePrompt: '', seed: '' };
}

function _mgForm(tab, card) {
  const store = mediaState.forms[tab];
  if (!card) return {};
  if (!store[card.key]) store[card.key] = _mgDefaultForm(tab, card);
  // 补齐新增字段（规格更新后旧表单对象也能用）
  const def = _mgDefaultForm(tab, card);
  for (const k of Object.keys(def)) {
    if (!(k in store[card.key])) store[card.key][k] = def[k];
  }
  return store[card.key];
}

function _mgCaptureForm(tab) {
  // 把当前 DOM 里的表单值写回 state，切模型/重绘不丢
  const card = _mgSelected(tab);
  if (!card) return;
  const body = _mgEl('mg-' + tab + '-body');
  if (body && body.dataset.mgCard !== card.key) return;  // DOM 不是当前卡
  const f = _mgForm(tab, card);
  const read = (name) => {
    const el = _mgEl('mg-' + tab + '-' + name);
    if (!el) return undefined;
    if (el._uiCtl) return !!el._uiCtl.checked;   // Prism Checkbox（挂载在 host 上）
    if (el._mgCtl) return !!el._mgCtl.checked;
    if (el.type === 'checkbox') return el.checked;
    return el.value;
  };
  if (tab === 'image') {
    if (card.api === 'minimax') {
      const v = read('prompt'); if (v !== undefined) f.prompt = v;
      const a = read('aspect'); if (a !== undefined) f.aspect = a;
      const ar = read('area'); if (ar !== undefined) f.area = ar;
      const sz = read('size'); if (sz !== undefined) f.size = sz;
      const n = read('n'); if (n !== undefined && n !== '') f.n = n;
    } else if (card.groupId === 'codex') {
      for (const k of ['prompt', 'size', 'quality', 'background']) {
        const v = read(k); if (v !== undefined) f[k] = v;
      }
    } else if (card.groupId === 'loomy') {
      for (const k of ['prompt', 'size', 'n']) {
        const v = read(k); if (v !== undefined) f[k] = v;
      }
    } else if (card.groupId === 'antigravity') {
      for (const k of ['prompt', 'ref']) {
        const v = read(k); if (v !== undefined) f[k] = v;
      }
    } else {
      for (const k of ['prompt', 'ref', 'aspectRatio', 'resolution']) {
        const v = read(k); if (v !== undefined) f[k] = v;
      }
    }
  } else if (card.api === 'minimax') {
    for (const k of ['prompt', 'resolution', 'duration', 'ratio', 'first_frame', 'generate_audio']) {
      const v = read(k); if (v !== undefined) f[k] = v;
    }
  } else {
    for (const k of ['prompt', 'first_frame', 'aspectRatio', 'resolution', 'duration', 'negativePrompt', 'seed']) {
      const v = read(k); if (v !== undefined) f[k] = v;
    }
  }
}

function _mgOption(val, label, cur) {
  const v = String(val == null ? '' : val);
  const c = String(cur == null ? '' : cur);
  return `<option value="${esc(v)}"${v === c ? ' selected' : ''}>${esc(label != null ? label : v)}</option>`;
}

function _mgField(label, inner) {
  return `<label class="sp-field">${esc(label)}${inner}</label>`;
}

function _mgSelect(name, tab, opts, cur) {
  return `<select id="mg-${tab}-${name}" data-prism-select>${opts.map(o => _mgOption(o.value, o.label, cur)).join('')}</select>`;
}

function _mgInput(name, tab, value, opts) {
  const o = opts || {};
  const type = o.type || 'text';
  const attrs = [
    `id="mg-${tab}-${name}"`,
    `type="${type}"`,
    `value="${esc(value == null ? '' : value)}"`,
  ];
  if (o.placeholder) attrs.push(`placeholder="${esc(o.placeholder)}"`);
  if (o.min !== undefined) attrs.push(`min="${esc(o.min)}"`);
  if (o.max !== undefined) attrs.push(`max="${esc(o.max)}"`);
  if (o.step !== undefined) attrs.push(`step="${esc(o.step)}"`);
  if (o.required) attrs.push('required');
  return `<input ${attrs.join(' ')}>`;
}

function _mgTextarea(name, tab, value, placeholder, cls) {
  return `<textarea class="${cls || 'mg-prompt'}" id="mg-${tab}-${name}" rows="4" placeholder="${esc(placeholder || '')}">${esc(value || '')}</textarea>`;
}

function _mgFormHtml(tab, card) {
  if (!card) return '';
  const f = _mgForm(tab, card);
  const parts = [];
  parts.push(_mgTextarea('prompt', tab, f.prompt,
    tab === 'image' ? '描述想生成的图片，例如：一只橘猫在窗台上晒太阳，暖色调，胶片质感' : '描述想生成的视频，例如：镜头缓缓推近，一位工程师在屏幕前写代码',
    'mg-prompt'));

  if (tab === 'image') {
    if (card.api === 'minimax') {
      const aspects = ['1:1', '16:9', '9:16', '4:3', '3:4', '3:2', '2:3', '21:9'];
      const areas = ['auto', '1K', '2K', '4K'];
      parts.push(`<div class="sp-row">
        ${_mgField('宽高比', _mgSelect('aspect', tab, aspects.map(a => ({ value: a })), f.aspect))}
        ${_mgField('面积档位', _mgSelect('area', tab, areas.map(a => ({ value: a })), f.area))}
        ${_mgField('自定义尺寸（可选，填了只传 size 不传比例）', _mgInput('size', tab, f.size, { placeholder: '如 2720x1536', }))}
        ${_mgField('张数 n（1~10）', _mgInput('n', tab, f.n, { type: 'number', min: 1, max: 10, step: 1 }))}
      </div>
      <div class="muted" style="font-size:12px;margin-top:6px">自定义尺寸面积需 655,360 ~ 20,000,000 像素、宽高比 1:3 ~ 3:1；留空则用「宽高比 + 面积档位」。</div>`);
    } else if (card.groupId === 'codex') {
      parts.push(`<div class="sp-row">
        ${_mgField('尺寸 size', _mgSelect('size', tab, [
          { value: '', label: '不传（默认）' }, { value: 'auto' }, { value: '1024x1024' },
          { value: '1536x1024' }, { value: '1024x1536' },
        ], f.size))}
        ${_mgField('质量 quality', _mgSelect('quality', tab, [
          { value: '', label: '不传（默认）' }, { value: 'auto' }, { value: 'standard' }, { value: 'hd' },
        ], f.quality))}
        ${_mgField('背景 background', _mgSelect('background', tab, [
          { value: '', label: '不传（默认）' }, { value: 'auto' }, { value: 'transparent' }, { value: 'opaque' },
        ], f.background))}
      </div>`);
    } else if (card.groupId === 'loomy') {
      parts.push(`<div class="sp-row">
        ${_mgField('尺寸 size', _mgSelect('size', tab, [
          { value: '2304x1728' }, { value: '1024x1024' },
        ], f.size))}
        ${_mgField('张数 n（1~4）', _mgInput('n', tab, f.n, { type: 'number', min: 1, max: 4, step: 1 }))}
      </div>
      <div class="muted" style="font-size:12px;margin-top:6px">Loomy 每个模型固定 110 积分/张（与 size / n 无关）；模型名只是上游别名，画质以实际输出为准。</div>`);
    } else if (card.groupId === 'antigravity') {
      parts.push(`<div class="sp-row">
        ${_mgField('参考图 data URL（可选，仅支持 data:image/…）',
          _mgInput('ref', tab, f.ref, { placeholder: 'data:image/png;base64,…（http URL 会被上游跳过）' }))}
      </div>`);
    } else if (card.groupId === 'runninghub') {
      parts.push(`<div class="sp-row">
        ${_mgField('参考图 URL（可选）', _mgInput('ref', tab, f.ref, { placeholder: 'https://…' }))}
        ${_mgField('宽高比 aspectRatio（可留空/自定义）', _mgInput('aspectRatio', tab, f.aspectRatio, { placeholder: '如 16:9' }))}
        ${_mgField('分辨率 resolution（可留空）', _mgSelect('resolution', tab, [
          { value: '', label: '不传' }, { value: '1K' }, { value: '2K' }, { value: '4K' },
        ], f.resolution))}
      </div>`);
    }
  } else {
    if (card.api === 'minimax') {
      const res = (card.resolutions || ['768P', '2K']).map(r => ({ value: r }));
      const dur = card.duration || [4, 15];
      const ratios = ['16:9', '9:16', '1:1', '4:3', '3:4', '3:2', '2:3', '21:9'];
      const ff = String(f.first_frame || '').trim();
      let ratioSel = _mgSelect('ratio', tab, ratios.map(r => ({ value: r })), f.ratio);
      if (ff) ratioSel = ratioSel.replace('<select ', '<select disabled ');
      parts.push(`<div class="sp-row">
        ${_mgField('分辨率 resolution', _mgSelect('resolution', tab, res, f.resolution))}
        ${_mgField(`时长 duration（${dur[0]}~${dur[1]} 秒）`,
          _mgInput('duration', tab, f.duration, { type: 'number', min: dur[0], max: dur[1], step: 1 }))}
        ${_mgField('宽高比 ratio（纯文本必填）', ratioSel +
          `<div class="muted" id="mg-video-ratio-hint" style="font-size:11px"${ff ? '' : ' hidden'}>带首帧图时宽高比由素材决定，ratio 不会透传。</div>`)}
        ${_mgField('首帧图 URL（可选，填了宽高比由素材决定）',
          `<input id="mg-video-first_frame" type="text" value="${esc(f.first_frame || '')}" placeholder="https://… 或 data:image/…" oninput="mediaFirstFrameChanged('video')">`)}
      </div>
      <span class="mg-check ui-ctl-row" id="mg-${tab}-generate_audio-wrap">
        <span class="ui-ctl-host" id="mg-${tab}-generate_audio" data-mg-check="${tab}|generate_audio"></span>
        <span class="ui-ctrl-label">生成音频 generate_audio</span>
      </span>`);
    } else {
      parts.push(`<div class="sp-row">
        ${_mgField('首帧图 URL（可选）', _mgInput('first_frame', tab, f.first_frame, { placeholder: 'https://…' }))}
        ${_mgField('宽高比 aspectRatio（可留空）', _mgInput('aspectRatio', tab, f.aspectRatio, { placeholder: '如 16:9' }))}
        ${_mgField('分辨率 resolution（可留空）', _mgSelect('resolution', tab, [
          { value: '', label: '不传' }, { value: '1K' }, { value: '2K' }, { value: '4K' },
        ], f.resolution))}
        ${_mgField('时长 duration（秒，可留空）', _mgInput('duration', tab, f.duration, { type: 'number', min: 1, step: 1 }))}
        ${_mgField('负面提示 negativePrompt（可留空）', _mgInput('negativePrompt', tab, f.negativePrompt))}
        ${_mgField('随机种子 seed（可留空）', _mgInput('seed', tab, f.seed, { type: 'number', step: 1 }))}
      </div>
      <div class="muted" style="font-size:12px;margin-top:6px">非流式提交后网关会阻塞轮询到任务完成，最长约 10 分钟。</div>`);
    }
  }
  parts.push(`<div class="sp-row">
    <button type="button" class="primary" id="mg-${tab}-go" onclick="mediaSubmit(${jsq(tab)})">${tab === 'image' ? '生成图片' : '生成视频'}</button>
    <span class="muted" style="font-size:12px">${esc(card.chatModel)}</span>
  </div>
  <div class="sp-err" id="mg-${tab}-err" role="alert"></div>`);
  return parts.join('\n');
}

function _mgCardHtml(tab, card) {
  const cls = ['mg-card'];
  if (card.key === mediaState.sel[tab]) cls.push('sel');
  if (card.disabled) cls.push('off');
  const tags = [];
  if (card.key === mediaState.sel[tab] && !card.disabled) tags.push('<span class="tag ok">当前</span>');
  if (card.disabled) tags.push(`<span class="tag bad">${esc(card.disabledReason || '不可用')}</span>`);
  if (card.groupId === 'loomy' && !card.disabled) tags.push('<span class="tag">Loomy</span>');
  const onclick = card.disabled ? '' : ` onclick="mediaSelect(${jsq(tab)}, ${jsq(card.key)})"`;
  return `<div class="${cls.join(' ')}"${onclick} title="${esc(card.chatModel)}">
    <div class="mg-card-name">${esc(card.name)}</div>
    <div class="mg-card-sub">${esc(card.chatModel)}${card.desc ? ' · ' + esc(card.desc) : ''}</div>
    <div class="mg-card-tags">${tags.join('')}</div>
  </div>`;
}

function _mgCardsFor(tab) {
  const models = (typeof MODELS === 'undefined') ? null : MODELS;
  const all = mgDiscover(models, mediaState.health);
  return all.filter(c => c.kind === tab);
}

function _mgStatusText() {
  const h = mediaState.health;
  if (mediaState.healthErr) return '状态获取失败：' + mediaState.healthErr;
  if (!mediaState.healthLoaded) return '';
  if (!h) return '未获取到 /health 的 media 状态';
  if (h.error) return '状态异常：' + String(h.error);
  if (h.configured === false) return '未配置 MiniMax key（写 ~/.buddy-proxy/minimax_api_key 或设 MINIMAX_API_KEY）';
  return '已配置 MiniMax key · ' + (h.base_url || '');
}

function _mgUpdateStatus() {
  for (const tab of ['image', 'video']) {
    const el = _mgEl('mg-' + tab + '-status');
    if (el) el.textContent = _mgStatusText();
  }
}

function _mgUpdateCurl(tab) {
  const el = _mgEl('mg-' + tab + '-curl-code');
  if (el) el.textContent = mgCurlText(tab, _mgSelected(tab), _mgBase());
}

function _mgResultHtml(tab) {
  const r = mediaState.results[tab];
  if (!r) return '';
  if (r.kind === 'video') {
    // 非 MiniMax 视频通道（runninghub）一次性返回 URL
    const items = r.items || [];
    const vids = items.filter(it => it.video);
    const imgs = items.filter(it => !it.video && it.url);
    const errs = items.filter(it => it.error);
    return `<div class="mg-result">
      ${vids.map(it => `<video controls playsinline src="${esc(it.url)}"></video>
        <div class="sp-row"><a class="ghost" href="${esc(it.url)}" target="_blank" rel="noopener">打开视频</a></div>`).join('')}
      ${imgs.map(it => `<img src="${esc(it.url)}" alt="生成结果">`).join('')}
      ${errs.map(it => `<div class="mg-item-err">${esc(it.error)}</div>`).join('')}
      ${r.text ? `<pre class="sp-out">${esc(r.text)}</pre>` : ''}
    </div>`;
  }
  const items = r.items || [];
  const imgHtml = items.map((it, i) => {
    if (it.error) return `<div class="mg-item-err">第 ${i + 1} 张失败：${esc(it.error)}</div>`;
    if (!it.url) return '';
    return `<div class="mg-item">
      <img src="${esc(it.url)}" alt="生成图片 ${i + 1}">
      <div class="sp-row">
        <a class="ghost" href="${esc(it.url)}" target="_blank" rel="noopener">打开原图</a>
        ${it.size ? `<span class="tag">${esc(it.size)}</span>` : ''}
        ${it.revised_prompt ? `<details class="mg-revised"><summary>revised_prompt</summary><pre class="sp-out">${esc(it.revised_prompt)}</pre></details>` : ''}
      </div>
    </div>`;
  }).join('');
  return `<div class="mg-result">
    ${imgHtml}
    ${r.points != null ? `<div class="muted" style="font-size:12px;margin-top:6px">本次消耗 ${esc(String(r.points))} 积分</div>` : ''}
    ${r.text ? `<pre class="sp-out">${esc(r.text)}</pre>` : ''}
    <div class="muted" style="font-size:12px;margin-top:6px">模型：${esc(r.model || '')}${r.elapsed != null ? ' · 用时 ' + (r.elapsed / 1000).toFixed(1) + 's' : ''}</div>
  </div>`;
}

function _mgTaskHtml() {
  const t = mediaState.videoTask;
  if (!t) return '';
  const term = mgIsTerminalStatus(t.status);
  const statusLabel = t.error ? '失败' : mgStatusLabel(t.status);
  const dotCls = t.error || t.status === 'failed' ? 'bad'
    : t.status === 'succeeded' ? 'ok'
      : t.status === 'cancelled' ? 'warn' : 'run';
  const elapsed = t.startedAt ? Math.max(0, Math.round((Date.now() - t.startedAt) / 1000)) : 0;
  const busy = t.inFlight ? ' · 查询中…' : '';
  const actions = [];
  actions.push(`<button type="button" class="ghost" onclick="mediaRefreshTask()">↻ 刷新状态</button>`);
  if (!term && t.polling) {
    actions.push(`<button type="button" class="ghost" onclick="mediaStopPolling()">⏹ 停止轮询</button>`);
  }
  // 上游只有 queued 能取消（running 官方直接报错）；running 时不给这个
  // 按钮，免得点下去只收到错误 toast。
  if (t.status === 'queued') {
    actions.push(`<button type="button" class="ghost" onclick="mediaCancelTask()">✕ 取消任务</button>`);
  }
  return `<div class="mg-task">
    <div class="sp-head">
      <span class="sp-title">🎬 任务状态</span>
      <span class="muted" style="font-size:12px">task_id: <span class="mono">${esc(t.taskId || '')}</span></span>
    </div>
    <div class="mg-task-line">
      <span class="mg-dot ${dotCls}"></span>
      <span class="mg-task-status">${esc(statusLabel)}${esc(busy)}</span>
      <span class="muted" style="font-size:12px">已用时 <span id="mg-task-elapsed">${elapsed}</span> 秒</span>
      ${t.polling ? '<span class="muted" style="font-size:12px">· 每 5 秒自动查询</span>' : '<span class="muted" style="font-size:12px">· 已停止自动查询</span>'}
    </div>
    ${t.error ? `<div class="sp-err show">${esc(t.error)}</div>` : ''}
    ${t.url ? `<video controls playsinline src="${esc(t.url)}"></video>
      <div class="sp-row"><a class="ghost" href="${esc(t.url)}" target="_blank" rel="noopener">打开视频</a></div>` : ''}
    <div class="sp-row">${actions.join('')}</div>
  </div>`;
}

function _mgHtml(tab) {
  const cards = _mgCardsFor(tab);
  const cur = mgFindCard(cards, mediaState.sel[tab]);
  const curHtml = cur ? _mgFormHtml(tab, cur) : '<div class="muted">没有可用的模型</div>';
  const cardsHtml = cards.length
    ? cards.map(c => _mgCardHtml(tab, c)).join('')
    : '<div class="muted" style="font-size:12px">未发现该类型的模型</div>';
  const curl = mgCurlText(tab, cur, _mgBase());
  return `<div class="mg-cards">${cardsHtml}</div>
    <div class="card sp-card">
      <div class="sp-head">
        <span class="sp-title">${tab === 'image' ? '🖼️ 试用图片生成' : '🎬 试用视频生成'}</span>
        <span class="muted" style="font-size:12px">${esc(cur ? cur.chatModel : '')}</span>
      </div>
      ${curHtml}
    </div>
    ${tab === 'image' ? `<div id="mg-image-result">${_mgResultHtml('image')}</div>` : ''}
    ${tab === 'video' ? `<div id="mg-video-slot">${_mgVideoSlotHtml()}</div>` : ''}
    <div class="card sp-card">
      <div class="sp-head">
        <span class="sp-title">🧩 客户端 / API 用法</span>
        <span class="muted" style="font-size:12px">base_url 指向本机即可</span>
      </div>
      <div class="muted" style="font-size:12px;line-height:1.7">
        把 <code class="mono">base_url</code> 设为 <code class="mono">http://127.0.0.1:8787/v1</code>
        （<code class="mono">api_key</code> 随便填非空值即可，本机不校验客户端 key）。
        MiniMax 图片/视频走 <code class="mono">/v1/images/*</code> 与
        <code class="mono">/v1/video_generations</code>（复用 MINIMAX_API_KEY）；
        其它通道的媒体模型走 <code class="mono">/v1/chat/completions</code>。
      </div>
      <pre class="sp-code mono" id="mg-${tab}-curl-code">${esc(curl)}</pre>
      <div class="sp-row">
        <button type="button" class="ghost" onclick="mediaCopyCurl(${jsq(tab)})">📋 复制 cURL</button>
        <button type="button" class="ghost" onclick="mediaRefreshHealth()">↻ 刷新状态</button>
      </div>
    </div>`;
}

// ---- 渲染 ----

function _mgSig(tab, cards) {
  return cards.map(c => c.key + (c.disabled ? ':0' : ':1')).join('|')
    + '|h=' + (mediaState.healthLoaded ? (mediaState.health && mediaState.health.configured) : 'u');
}

function mediaRender(tab) {
  if (tab !== 'video' && tab !== 'image') return;
  const body = _mgEl('mg-' + tab + '-body');
  if (!body) return;
  const cards = _mgCardsFor(tab);
  // 选中项不在当前卡片列表里，或它已被禁用而还有可用卡 → 回退默认
  const selNow = mgFindCard(cards, mediaState.sel[tab]);
  if (!selNow || (selNow.disabled && cards.some(c => !c.disabled))) {
    mediaState.sel[tab] = mgDefaultFor(tab, cards);
  }
  mediaState.cards = mediaState.cards || {};
  mediaState.cards[tab] = cards;
  const sig = _mgSig(tab, cards);
  const cur = mgFindCard(cards, mediaState.sel[tab]);
  // 只在「卡片集合 / 禁用状态 / 选中项 / 健康状态」变化时重绘，避免自动刷新
  // 把用户正在输入的表单和视频播放器冲掉。
  const sigFull = sig + '|sel=' + mediaState.sel[tab];
  if (body.dataset.mgKind === tab && body.dataset.mgSig === sigFull && body.innerHTML.trim()) {
    _mgUpdateStatus();
    _mgUpdateTaskDom();
    return;
  }
  // 重绘前先记下表单输入（DOM 里渲染的必须是当前选中的卡）
  _mgCaptureForm(tab);
  body.dataset.mgKind = tab;
  body.dataset.mgSig = sigFull;
  body.dataset.mgCard = mediaState.sel[tab];
  body.innerHTML = _mgHtml(tab);
  if (typeof window !== 'undefined' && window.prismUI && typeof window.prismUI.enhanceSelect === 'function') {
    body.querySelectorAll('select[data-prism-select]').forEach((el) => {
      try { window.prismUI.enhanceSelect(el); } catch (e) {}
    });
  }
  _mgMountCheckControls(tab);
  _mgUpdateStatus();
  _mgUpdateTaskDom();
  if (tab === 'video' && mediaState.videoTask && !mgIsTerminalStatus(mediaState.videoTask.status)
      && !mediaState.videoTask.polling && !mediaState.videoTask.paused) {
    _mgStartPolling();
  }
  _mgUpdateCurl(tab);
}

/** 媒体页「生成音频」之类的复选框挂成 Prism Checkbox。
 *  host 是 `#mg-<tab>-generate_audio`，state 在 `_mgForm(tab, card)` 里；
 *  onChange 回写 state，切模型/重绘不丢。host 已有 `_uiCtl` 时跳过（幂等）。
 *  ui_controls.js 缺失时退回原生 checkbox，保证 _mgCaptureForm 仍能读到值。 */
function _mgMountCheckControls(tab) {
  if (typeof document === 'undefined' || !document.querySelectorAll) return;
  const body = _mgEl('mg-' + tab + '-body');
  if (!body) return;
  const card = _mgSelected(tab);
  const f = card ? _mgForm(tab, card) : null;
  if (!f) return;
  const hosts = body.querySelectorAll('[data-mg-check]');
  if (!hosts || typeof hosts.forEach !== 'function') return;
  const render = (typeof window !== 'undefined' && window.uiControls)
    ? window.uiControls.renderPrismCheckbox : null;
  hosts.forEach((host) => {
    if (!host || host._uiCtl) return;
    const raw = host.getAttribute('data-mg-check') || '';
    const [mtab, key] = raw.split('|');
    if (mtab !== tab || !key) return;
    if (typeof render === 'function') {
      render(host, {
        checked: !!f[key],
        ariaLabel: key === 'generate_audio' ? '生成音频 generate_audio' : key,
        onChange: (on) => { f[key] = !!on; },
      });
      return;
    }
    // 兜底：ui_controls.js 没加载上（老缓存 / 脚本失败）→ 原生 checkbox
    const input = document.createElement('input');
    input.type = 'checkbox';
    input.id = 'mg-' + tab + '-' + key;
    input.checked = !!f[key];
    input.addEventListener('change', () => { f[key] = !!input.checked; });
    const wrap = document.createElement('label');
    wrap.className = 'prism-inline';
    wrap.appendChild(input);
    host.innerHTML = '';
    host.appendChild(wrap);
    // 让 _mgCaptureForm 的 read() 找到值（read 先看 el._mgCtl，再看 el.type）
    host._mgCtl = {
      get checked() { return f[key]; },
    };
  });
}

function _mgUpdateTaskDom() {
  const el = _mgEl('mg-video-task');
  if (!el) return;
  const t = mediaState.videoTask;
  // 轮询只是刷新状态文案；用签名跳过无变化的 innerHTML 重写，避免视频被
  // 重建打断播放（以及输入焦点丢失）。
  const sig = t ? [t.taskId, t.status, t.url, t.error, t.polling, t.inFlight].join('|') : '';
  if (el.dataset.mgTaskSig === sig) return;
  el.dataset.mgTaskSig = sig;
  el.innerHTML = _mgTaskHtml();
}

function _mgResultsForVideo() {
  // 视频任务区与 runninghub 一次性结果都在视频表单下面
  const slot = _mgEl('mg-video-slot');
  if (!slot) return;
  slot.innerHTML = _mgVideoSlotHtml();
  _mgUpdateTaskDom();
}

function _mgVideoSlotHtml() {
  let html = '';
  const t = mediaState.videoTask;
  if (t) {
    html += `<div class="card sp-card" id="mg-video-task-wrap">
      <div id="mg-video-task">${_mgTaskHtml()}</div>
    </div>`;
  }
  if (mediaState.results.video) html += `<div class="card sp-card" id="mg-video-result">${_mgResultHtml('video')}</div>`;
  return html;
}

function mediaLeave() {
  _mgStopTimers();
  if (mediaState.videoTask) mediaState.videoTask.polling = false;
}

function _mgStopTimers() {
  const t = mediaState.videoTask;
  if (t) {
    if (t.timer) { clearInterval(t.timer); t.timer = null; }
    if (t.elapsedTimer) { clearInterval(t.elapsedTimer); t.elapsedTimer = null; }
  }
}

function _mgStopPollingOnly() {
  const t = mediaState.videoTask;
  if (!t) return;
  if (t.timer) { clearInterval(t.timer); t.timer = null; }
  if (t.elapsedTimer) { clearInterval(t.elapsedTimer); t.elapsedTimer = null; }
  t.polling = false;
}

function _mgStartPolling() {
  const t = mediaState.videoTask;
  if (!t) return;
  _mgStopTimers();
  t.polling = true;
  _mgUpdateTaskDom();
  _mgPollVideo().finally(() => {
    _mgUpdateTaskDom();
    // 立即查询可能已到终态（同步 mock 场景），不要再挂定时器
    if (mediaState.videoTask !== t || !t.polling || mgIsTerminalStatus(t.status)) return;
    if (!t.timer) t.timer = setInterval(_mgPollVideo, MG_POST_INTERVAL_MS);
    if (!t.elapsedTimer) {
      t.elapsedTimer = setInterval(() => {
        const el = _mgEl('mg-task-elapsed');
        if (el && t.startedAt) el.textContent = String(Math.max(0, Math.round((Date.now() - t.startedAt) / 1000)));
      }, 1000);
    }
  });
}

async function mediaRefreshTask() {
  const t = mediaState.videoTask;
  if (!t || !t.taskId) return;
  await _mgPollVideo(true);
  if (!mgIsTerminalStatus(t.status) && !t.polling) {
    t.startedAt = Date.now();
    t.paused = false;
    _mgStartPolling();
  }
}

function mediaStopPolling() {
  const t = mediaState.videoTask;
  if (t) t.paused = true;
  _mgStopPollingOnly();
  _mgUpdateTaskDom();
}

async function mediaCancelTask() {
  const t = mediaState.videoTask;
  if (!t || !t.taskId) return;
  try {
    await _mgFetchJson('/v1/video_generations/' + encodeURIComponent(t.taskId), { method: 'DELETE' });
    t.error = '';
    toast('已取消任务');
    _mgPollVideo(true);
  } catch (e) {
    toast('取消失败：' + e.message, true);
  }
}

async function _mgPollVideo(force) {
  const t = mediaState.videoTask;
  if (!t || !t.taskId) return;
  if (t.inFlight) return;
  if (!force && mgIsTerminalStatus(t.status)) { _mgStopPollingOnly(); return; }
  if (!force && t.startedAt && Date.now() - t.startedAt > MG_VIDEO_TIMEOUT_MS) {
    _mgStopPollingOnly();
    t.error = '轮询超时，可点「刷新状态」继续';
    _mgUpdateTaskDom();
    return;
  }
  t.inFlight = true;
  _mgUpdateTaskDom();
  try {
    const j = await _mgFetchJson('/v1/video_generations/' + encodeURIComponent(t.taskId));
    const n = mgNormalizeTask(j);
    if (t.taskId !== (mediaState.videoTask && mediaState.videoTask.taskId)) return;
    if (n.status) t.status = n.status;
    if (n.url) t.url = n.url;
    t.error = n.error || '';
    if (mgIsTerminalStatus(t.status)) {
      _mgStopPollingOnly();
      if (t.status === 'succeeded') {
        t.error = '';
        toast('视频生成完成');
      } else if (t.status === 'failed' && !t.error) {
        t.error = '任务失败';
      }
    }
  } catch (e) {
    // 网络抖动 / 5xx / 网关重启不该把自动轮询永久停掉：任务还在上游跑，
    // 停掉只会让用户以为丢了。保留轮询，只标一个可恢复的错误提示；
    // 用户点「刷新状态」会走 force 分支并重新记时。
    t.error = '查询失败：' + e.message + '（会自动重试，也可点「刷新状态」）';
  } finally {
    t.inFlight = false;
    _mgUpdateTaskDom();
  }
}

// ---- 选择 / 刷新 ----

function mediaSelect(tab, key) {
  if (tab !== 'video' && tab !== 'image') return;
  const cards = _mgCardsFor(tab);
  const card = mgFindCard(cards, key);
  if (!card || card.disabled) return;
  if (mediaState.sel[tab] === key) return;
  _mgCaptureForm(tab);
  mediaState.sel[tab] = key;
  const body = _mgEl('mg-' + tab + '-body');
  if (body) {
    body.dataset.mgSig = '';
    // 旧 DOM 还是上一张卡；清掉渲染标记，render 时才不会拿旧 DOM 的值塞进
    // 新卡的表单状态（字段名重叠，会把 prompt/size 串过去）。
    body.dataset.mgCard = '';
  }
  mediaRender(tab);
}

function mediaCopyCurl(tab) {
  const text = mgCurlText(tab, _mgSelected(tab), _mgBase());
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(() => toast('已复制 cURL 用法'))
      .catch(() => toast('复制失败，请手动选择文本', true));
  } else {
    toast('当前环境不支持剪贴板，请手动选择文本', true);
  }
}

async function mediaRefreshHealth() {
  for (const tab of ['video', 'image']) _mgCaptureForm(tab);
  try {
    const h = await _mgFetchJson('/health');
    mediaState.health = (h && typeof h === 'object') ? (h.media || null) : null;
    mediaState.healthLoaded = true;
    mediaState.healthErr = '';
    toast('状态已刷新');
  } catch (e) {
    mediaState.healthErr = e.message;
    toast('状态获取失败：' + e.message, true);
  }
  _mgUpdateStatus();
  for (const tab of ['video', 'image']) {
    const body = _mgEl('mg-' + tab + '-body');
    if (body) body.dataset.mgSig = '';
  }
  const cur = (typeof currentTab === 'function') ? currentTab() : 'image';
  if (cur === 'video' || cur === 'image') mediaRender(cur);
}

// ---- 提交 ----

function _mgCardPayloadCommon(tab, card, f) {
  // 校验并返回待提交数据；失败抛 Error
  const prompt = String(f.prompt || '').trim();
  if (!prompt) throw new Error('先输入 prompt');
  if (tab === 'image' && prompt.length > 32000) throw new Error('prompt 不能超过 32000 字符');
  if (tab === 'video' && prompt.length > 7000) throw new Error('prompt 不能超过 7000 字符');
  return prompt;
}

function _mgButtonBusy(tab, busy) {
  const btn = _mgEl('mg-' + tab + '-go');
  if (!btn) return;
  btn.disabled = !!busy;
  btn.textContent = busy ? (tab === 'image' ? '生成中…' : '提交中…') : (tab === 'image' ? '生成图片' : '生成视频');
}

function mediaSubmit(tab) {
  if (tab === 'video') return mediaSubmitVideo();
  return mediaSubmitImage();
}

async function mediaSubmitImage() {
  const tab = 'image';
  const card = _mgSelected(tab);
  if (!card || card.disabled) {
    _mgSetErr(tab, '当前模型不可用' + (card && card.disabledReason ? '：' + card.disabledReason : ''));
    return;
  }
  _mgCaptureForm(tab);
  const f = _mgForm(tab, card);
  let prompt;
  try { prompt = _mgCardPayloadCommon(tab, card, f); } catch (e) { _mgSetErr(tab, e.message); return; }
  _mgSetErr(tab, '');
  mediaState.busy.image = true;
  _mgButtonBusy(tab, true);
  const startedAt = Date.now();
  try {
    let result;
    if (card.api === 'minimax') {
      const payload = { model: card.id, prompt, n: Math.min(10, Math.max(1, parseInt(f.n, 10) || 1)), response_format: 'url' };
      const size = String(f.size || '').trim();
      if (size) {
        payload.size = size;
      } else {
        const aspect = String(f.aspect || '1:1');
        const area = String(f.area || 'auto');
        if (aspect && aspect !== 'auto') payload.aspect_ratio = aspect;
        if (area && area !== 'auto') payload.area = area.toUpperCase();
      }
      const j = await _mgFetchJson('/v1/images/generations', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const items = (Array.isArray(j.data) ? j.data : []).map(it => {
        if (it && it.error) return { error: String(it.error.message || it.error.code || '生成失败') };
        const url = it && (it.url || (it.b64_json ? 'data:image/png;base64,' + it.b64_json : ''));
        return { url, size: it && it.size, revised_prompt: it && it.revised_prompt };
      });
      result = { cardKey: card.key, model: card.chatModel, kind: 'image', items, text: '', points: j.usage && (j.usage.points_consumed != null ? j.usage.points_consumed : null) };
    } else {
      const chat = _mgChatImagePayload(card, prompt, f);
      const j = await _mgFetchJson('/v1/chat/completions', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(chat),
      });
      const msg = (((j || {}).choices || [])[0] || {}).message || {};
      const parsed = mgParseOutputs(msg.content, msg.images, 'image');
      const items = parsed.images.map(url => ({ url }));
      const points = j.usage && j.usage.points_consumed;
      result = {
        cardKey: card.key, model: card.chatModel, kind: 'image', items,
        text: parsed.text && !items.length ? parsed.text : '',
        points: points != null ? points : null,
      };
    }
    result.elapsed = Date.now() - startedAt;
    mediaState.results.image = result;
    _mgRenderImageResult();
    toast('图片生成完成');
  } catch (e) {
    _mgSetErr(tab, '生成失败：' + e.message);
  } finally {
    mediaState.busy.image = false;
    _mgButtonBusy(tab, false);
  }
}

function _mgChatImagePayload(card, prompt, f) {
  const base = { model: card.chatModel, stream: false };
  if (card.groupId === 'codex') {
    const content = prompt;
    base.messages = [{ role: 'user', content }];
    for (const k of ['size', 'quality', 'background']) {
      const v = String(f[k] || '').trim();
      if (v) base[k] = v;
    }
    return base;
  }
  if (card.groupId === 'loomy') {
    base.messages = [{ role: 'user', content: prompt }];
    const size = String(f.size || '').trim();
    if (size) base.size = size;
    const n = parseInt(f.n, 10);
    if (n >= 1) base.n = Math.min(4, n);
    return base;
  }
  if (card.groupId === 'antigravity') {
    const ref = String(f.ref || '').trim();
    const content = ref
      ? [{ type: 'text', text: prompt }, { type: 'image_url', image_url: { url: ref } }]
      : prompt;
    base.messages = [{ role: 'user', content }];
    return base;
  }
  if (card.groupId === 'runninghub') {
    const ref = String(f.ref || '').trim();
    const content = ref
      ? [{ type: 'text', text: prompt }, { type: 'image_url', image_url: { url: ref } }]
      : prompt;
    base.messages = [{ role: 'user', content }];
    const aspect = String(f.aspectRatio || '').trim();
    if (aspect) base.aspectRatio = aspect;
    const res = String(f.resolution || '').trim();
    if (res) base.resolution = res;
    return base;
  }
  base.messages = [{ role: 'user', content: prompt }];
  return base;
}

function mediaFirstFrameChanged(tab) {
  if (tab !== 'video') return;
  const ff = _mgEl('mg-video-first_frame');
  const ratio = _mgEl('mg-video-ratio');
  const hint = _mgEl('mg-video-ratio-hint');
  if (!ff || !ratio) return;
  const has = !!String(ff.value || '').trim();
  ratio.disabled = has;
  if (typeof window !== 'undefined' && window.prismUI && typeof window.prismUI.enhanceSelect === 'function' && ratio._prismSelect) {
    try { ratio._prismSelect.refresh(); } catch (e) {}
  }
  if (hint) hint.hidden = !has;
  _mgCaptureForm(tab);
}

function _mgRenderImageResult() {
  const slot = _mgEl('mg-image-result');
  if (!slot) return;
  slot.innerHTML = _mgResultHtml('image');
}

async function mediaSubmitVideo() {
  const tab = 'video';
  const card = _mgSelected(tab);
  if (!card || card.disabled) {
    _mgSetErr(tab, '当前模型不可用' + (card && card.disabledReason ? '：' + card.disabledReason : ''));
    return;
  }
  _mgCaptureForm(tab);
  const f = _mgForm(tab, card);
  let prompt;
  try { prompt = _mgCardPayloadCommon(tab, card, f); } catch (e) { _mgSetErr(tab, e.message); return; }
  _mgSetErr(tab, '');
  mediaState.busy.video = true;
  _mgButtonBusy(tab, true);
  const startedAt = Date.now();
  try {
    if (card.api === 'minimax') {
      const firstFrame = String(f.first_frame || '').trim();
      const content = [{ type: 'text', text: prompt }];
      if (firstFrame) {
        content.push({ type: 'image_url', image_url: { url: firstFrame }, role: 'first_frame' });
      }
      const dur = card.duration || [4, 15];
      const duration = Math.min(dur[1], Math.max(dur[0], parseInt(f.duration, 10) || 5));
      const payload = {
        model: card.id,
        content,
        duration,
        resolution: String(f.resolution || (card.resolutions && card.resolutions[0]) || '768P').toUpperCase(),
        generate_audio: !!f.generate_audio,
      };
      if (!firstFrame) {
        const ratio = String(f.ratio || '').trim();
        if (ratio && ratio !== 'adaptive') payload.ratio = ratio;
      }
      const j = await _mgFetchJson('/v1/video_generations', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const taskId = String((j && j.task_id) || '');
      if (!taskId) throw new Error('提交成功但未返回 task_id');
      // 清掉旧任务/结果，开始新的轮询
      _mgStopTimers();
      mediaState.results.video = null;
      mediaState.videoTask = {
        taskId, startedAt: Date.now(), status: 'queued', url: '', error: '',
        model: card.chatModel, polling: true, inFlight: false, paused: false,
        timer: null, elapsedTimer: null,
      };
      _mgResultsForVideo();
      _mgStartPolling();
      toast('任务已提交，开始轮询状态');
    } else {
      const payload = _mgChatVideoPayload(card, prompt, f);
      const j = await _mgFetchJson('/v1/chat/completions', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const msg = (((j || {}).choices || [])[0] || {}).message || {};
      const parsed = mgParseOutputs(msg.content, msg.images, 'video');
      const items = [
        ...parsed.videos.map(url => ({ url, video: true })),
        ...parsed.images.map(url => ({ url, video: false })),
      ];
      mediaState.results.video = {
        cardKey: card.key, model: card.chatModel, kind: 'video', items,
        text: parsed.text && !items.length ? parsed.text : '',
        points: j.usage && (j.usage.points_consumed != null ? j.usage.points_consumed : null),
        elapsed: Date.now() - startedAt,
      };
      _mgResultsForVideo();
      toast(items.length ? '视频生成完成' : '任务已完成，但未返回媒体文件');
    }
  } catch (e) {
    _mgSetErr(tab, '生成失败：' + e.message);
  } finally {
    mediaState.busy.video = false;
    _mgButtonBusy(tab, false);
  }
}

function _mgChatVideoPayload(card, prompt, f) {
  const base = { model: card.chatModel, stream: false };
  const firstFrame = String(f.first_frame || '').trim();
  const content = firstFrame
    ? [{ type: 'text', text: prompt }, { type: 'image_url', image_url: { url: firstFrame } }]
    : prompt;
  base.messages = [{ role: 'user', content }];
  if (card.groupId === 'runninghub') {
    for (const k of ['aspectRatio', 'resolution', 'duration', 'negativePrompt', 'seed']) {
      const v = String(f[k] == null ? '' : f[k]).trim();
      if (v) base[k] = k === 'duration' || k === 'seed' ? Number(v) : v;
    }
  }
  return base;
}

// ---- 初始化 ----

async function _mgLoadHealth() {
  try {
    const h = await _mgFetchJson('/health');
    mediaState.health = (h && typeof h === 'object') ? (h.media || null) : null;
    mediaState.healthLoaded = true;
    mediaState.healthErr = '';
  } catch (e) {
    mediaState.healthErr = e.message || String(e);
  }
  _mgUpdateStatus();
}

function mediaInit(tab) {
  if (tab !== 'video' && tab !== 'image') return;
  if (!mediaState.inited) {
    mediaState.inited = true;
    _mgLoadHealth().then(() => {
      // health 回来立即可用，不等模型目录
      const cur = (typeof currentTab === 'function') ? currentTab() : tab;
      if (cur === 'video' || cur === 'image') mediaRender(cur);
    });
  }
  // 模型目录没到就补拉一次；loadData 回来后 app.js 会调 mediaRender
  if (typeof MODELS === 'undefined' || MODELS === null) {
    if (typeof loadData === 'function') {
      loadData(['stats', 'models'], false, false, false).catch(() => {});
    }
  }
  if (tab === 'video' && mediaState.videoTask && !mgIsTerminalStatus(mediaState.videoTask.status)
      && !mediaState.videoTask.polling && !mediaState.videoTask.paused) {
    _mgStartPolling();
  }
}
