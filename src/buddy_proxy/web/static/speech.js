// 语音页（TTS 试听 / ASR 转写 / 客户端用法）。
//
// 调的是 /v1/audio/* 本身（不是 /ui/api 代理）——这样页面演示的请求路径和
// 客户端用的完全一致，用户照抄 curl 就能复现。语音端点和 /v1/chat 一样
// 不校验客户端 key（本机专用网关）；真正的 MiniMax key 在服务端注入。
//
// 状态：speechState.ttsBlob 保存最近一次合成的音频 Blob，切页签回来不丢试听。
const speechState = { ttsBlob: null, ttsUrl: null, ttsMeta: '', asrText: '', asrFormat: 'json' };

function _spBase() {
  // 用当前页面 origin，用户从局域网打开也能跟着走
  return location.origin;
}

function _spEl(id) { return document.getElementById(id); }

function _spSetErr(id, msg) {
  const el = _spEl(id);
  if (!el) return;
  el.textContent = msg || '';
  el.classList.toggle('show', !!msg);
}

function _spErrText(body, status) {
  // 与 ui_api.js 的 errMessage 同口径：detail.error.message → error.message → 状态码
  const pick = o => (o && typeof o === 'object' && typeof o.message === 'string') ? o.message : '';
  return pick(body) || pick(body && body.error)
    || (body && body.detail && (pick(body.detail) || pick(body.detail.error)))
    || (typeof (body && body.detail) === 'string' ? body.detail : '')
    || (status + ' error');
}

// 语速滑块的实时数值
function speechBindSpeed() {
  const r = _spEl('sp-tts-speed');
  const v = _spEl('sp-tts-speed-val');
  if (!r || !v) return;
  const sync = () => { v.textContent = Number(r.value).toFixed(1); };
  r.addEventListener('input', sync);
  sync();
}

// ---- TTS ----
async function speechTts() {
  const text = (_spEl('sp-tts-text')?.value || '').trim();
  if (!text) { toast('先输入要合成的文本', true); return; }
  _spSetErr('sp-tts-err', '');
  const btn = _spEl('sp-tts-go');
  if (btn) { btn.disabled = true; btn.textContent = '合成中…'; }
  const payload = {
    model: _spEl('sp-tts-model')?.value || 'speech-2.8-hd',
    input: text,
    voice: _spEl('sp-tts-voice')?.value || 'male-qn-qingse',
    response_format: _spEl('sp-tts-format')?.value || 'mp3',
    speed: Number(_spEl('sp-tts-speed')?.value || 1),
  };
  const emotion = _spEl('sp-tts-emotion')?.value || '';
  if (emotion) payload.emotion = emotion;

  try {
    const r = await fetch(_spBase() + '/v1/audio/speech', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(_spErrText(body, r.status));
    }
    const blob = await r.blob();
    const fmt = (r.headers.get('x-buddy-audio-format') || payload.response_format || 'mp3').toLowerCase();
    // content-type 按响应来，播不出来时浏览器自己回退
    const type = blob.type || (fmt === 'wav' ? 'audio/wav'
      : fmt === 'flac' ? 'audio/flac' : fmt === 'opus' ? 'audio/ogg' : 'audio/mpeg');
    if (speechState.ttsUrl) { URL.revokeObjectURL(speechState.ttsUrl); }
    speechState.ttsBlob = blob;
    speechState.ttsUrl = URL.createObjectURL(blob);
    speechState.ttsMeta = `${(blob.size / 1024).toFixed(1)} KB · ${fmt} · ${payload.voice} · ${payload.model}`;
    _spRenderPlayer();
    toast('合成完成，已加载到播放器');
  } catch (e) {
    _spSetErr('sp-tts-err', '合成失败：' + e.message);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '合成并试听'; }
  }
}

function _spRenderPlayer() {
  const wrap = _spEl('sp-tts-player');
  const audio = _spEl('sp-tts-audio');
  const meta = _spEl('sp-tts-meta');
  if (!wrap || !audio) return;
  if (!speechState.ttsUrl) { wrap.hidden = true; return; }
  wrap.hidden = false;
  audio.src = speechState.ttsUrl;
  if (meta) meta.textContent = speechState.ttsMeta || '';
  // 自动播放：用户刚点了按钮，浏览器允许；失败静默（用户可点播放）
  audio.play().catch(() => {});
}

// ---- ASR ----
async function speechAsr() {
  const input = _spEl('sp-asr-file');
  const file = input && input.files && input.files[0];
  if (!file) { toast('先选择一个音频文件', true); return; }
  _spSetErr('sp-asr-err', '');
  const btn = _spEl('sp-asr-go');
  if (btn) { btn.disabled = true; btn.textContent = '转写中…'; }
  const fmt = _spEl('sp-asr-format')?.value || 'json';
  const lang = _spEl('sp-asr-lang')?.value || '';
  const fd = new FormData();
  fd.append('file', file);
  fd.append('model', 'asr-1.0');
  fd.append('response_format', fmt);
  if (lang) fd.append('language', lang);

  try {
    const r = await fetch(_spBase() + '/v1/audio/transcriptions', { method: 'POST', body: fd });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(_spErrText(body, r.status));
    }
    const out = _spEl('sp-asr-out');
    if (fmt === 'json') {
      const j = await r.json();
      const dur = j.duration != null ? `（时长 ${Number(j.duration).toFixed(2)} 秒）` : '';
      speechState.asrText = (j.text || '') + '\n' + dur;
      speechState.asrFormat = fmt;
      if (out) { out.hidden = false; out.textContent = speechState.asrText.trim(); }
    } else {
      const text = await r.text();
      speechState.asrText = text;
      speechState.asrFormat = fmt;
      if (out) { out.hidden = false; out.textContent = text; }
    }
    toast('转写完成');
  } catch (e) {
    _spSetErr('sp-asr-err', '转写失败：' + e.message);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '转写'; }
  }
}

// ---- 用法示例 ----
function speechCurlText() {
  const base = _spBase() + '/v1';
  return [
    '# TTS：合成 mp3 音频（直接落文件，可播放）',
    `curl -s ${base}/audio/speech \\`,
    "  -H 'Content-Type: application/json' \\",
    "  -d '{\"model\":\"speech-2.8-hd\",\"input\":\"你好，我是 Buddy Proxy 语音助手\",\"voice\":\"male-qn-qingse\",\"response_format\":\"mp3\"}' \\",
    '  -o hello.mp3',
    '',
    '# TTS：要 JSON（base64）时',
    `curl -s ${base}/audio/speech \\`,
    "  -H 'Content-Type: application/json' \\",
    "  -d '{\"input\":\"你好\",\"response_format\":\"base64_json\"}'",
    '',
    '# ASR：上传音频转文字（json 回 text + duration）',
    `curl -s ${base}/audio/transcriptions \\`,
    "  -F 'file=@hello.mp3' \\",
    "  -F 'model=asr-1.0' \\",
    "  -F 'response_format=json'",
    '',
    '# ASR：带语言提示 / 字幕格式（srt / vtt / verbose_json）',
    `curl -s ${base}/audio/transcriptions \\`,
    "  -F 'file=@hello.mp3' \\",
    "  -F 'response_format=srt' -F 'language=zh'",
    '',
    '# Python（openai SDK）：base_url 指向本机即可，api_key 非空随便填',
    'from openai import OpenAI',
    'client = OpenAI(base_url="http://127.0.0.1:8787/v1", api_key="local")',
    'audio = client.audio.speech.create(model="speech-2.8-hd", voice="male-qn-qingse", input="你好")',
    'audio.stream_to_file("hello.mp3")',
  ].join('\n');
}

function speechRenderCurl() {
  const el = _spEl('sp-curl-code');
  if (el) el.textContent = speechCurlText();
}

function speechCopyCurl() {
  const text = speechCurlText();
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(() => toast('已复制 cURL / SDK 用法'))
      .catch(() => toast('复制失败，请手动选择文本', true));
  } else {
    toast('当前环境不支持剪贴板，请手动选择文本', true);
  }
}

// ---- 状态（/health 的 speech 段：是否配了 key / base_url） ----
async function speechRefreshStatus() {
  const el = _spEl('speech-status');
  try {
    const r = await fetch(_spBase() + '/health');
    const j = await r.json();
    const sp = (j && j.speech) || {};
    if (el) {
      el.textContent = sp.configured
        ? `已配置 key · ${sp.base_url || ''}` + (sp.tts_model ? ` · ${sp.tts_model}` : '')
        : '未配置 MiniMax key（写 ~/.buddy-proxy/minimax_api_key 或设 MINIMAX_API_KEY）';
    }
  } catch (e) {
    if (el) el.textContent = '状态获取失败：' + e.message;
  }
}

// 进页签时初始化（懒加载：switchTab → speechInit）
let _speechInited = false;
function speechInit() {
  if (_speechInited) return;
  _speechInited = true;
  // 语音页的 6 个下拉交给 Prism UI 皮肤（index.html 里带 data-prism-select）；
  // 模块没就绪或加载失败时它们仍是原生 select，读写路径完全一致。
  if (window.prismUI && typeof window.prismUI.enhanceSelect === 'function') {
    document.querySelectorAll('#page-speech select[data-prism-select]').forEach((el) => {
      try { window.prismUI.enhanceSelect(el); } catch (e) {}
    });
  }
  speechBindSpeed();
  speechRenderCurl();
  speechRefreshStatus();
  _spRenderPlayer();
  const out = _spEl('sp-asr-out');
  if (out && speechState.asrText) { out.hidden = false; out.textContent = speechState.asrText.trim(); }
}
