"""管理页「🎬 视频生成 / 🖼️ 图片生成」两个 tab 的契约与前端纯函数测试。

后端媒体端点与模型目录的 type 透传已分别有 test_media_api.py /
test_media_model_catalog.py 覆盖。这里锁前端行为：

1. 静态接线：index.html 有 tab/容器/脚本引用，app.js 在切页/渲染/离开时调
   media.js 的钩子，media.js 覆盖三种协议与 loomy seedance 禁用文案，CSS 有
   卡片网格样式。
2. node 纯函数（不访问 DOM/网络）：模型发现（MiniMax 固定卡 + type 发现 +
   health 未配置禁用）、loomy seedance 强制禁用、任务状态归一化、chat 响应
   媒体解析、cURL 生成、prefixed 模型名不重复拼前缀。

**绝不调用 MiniMax 媒体 API**（计费）；这里只跑前端纯函数，不发任何请求。
"""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_STATIC = _ROOT / "src/buddy_proxy/web/static"
_INDEX = (_STATIC / "index.html").read_text(encoding="utf-8")
_APP = (_STATIC / "app.js").read_text(encoding="utf-8")
_MEDIA = (_STATIC / "media.js").read_text(encoding="utf-8")
_CSS = (_STATIC / "style.css").read_text(encoding="utf-8")

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="需要 node 跑前端 JS（CI 有，本机可选）"
)


# ---- 静态接线 ----

def test_index_has_media_tabs_and_containers():
    assert 'data-tab="video"' in _INDEX and '🎬 视频生成' in _INDEX
    assert 'data-tab="image"' in _INDEX and '🖼️ 图片生成' in _INDEX
    assert 'id="page-video"' in _INDEX and 'id="page-image"' in _INDEX
    assert 'id="mg-video-body"' in _INDEX and 'id="mg-image-body"' in _INDEX
    assert 'id="mg-video-status"' in _INDEX and 'id="mg-image-status"' in _INDEX
    assert '<script src="/ui/media.js"></script>' in _INDEX


def test_app_calls_media_hooks():
    assert re.search(r"mediaRender\(tab\)", _APP)
    assert re.search(r"mediaInit\(name\)", _APP)
    assert re.search(r"mediaLeave\(\)", _APP)
    assert "'video'" in _APP and "'image'" in _APP


def test_media_js_covers_all_protocols_and_disabled_seedance():
    assert "/v1/images/generations" in _MEDIA
    assert "/v1/video_generations" in _MEDIA
    assert "/v1/chat/completions" in _MEDIA
    assert "MiniMax-H3-Image" in _MEDIA
    assert "MiniMax-H3" in _MEDIA
    assert "上游未开放" in _MEDIA
    assert "setInterval" in _MEDIA and "clearInterval" in _MEDIA
    # 视频结果必须用 <video> 播放
    assert "<video controls" in _MEDIA


def test_media_page_has_card_grid_css():
    assert ".mg-cards" in _CSS
    assert "grid-template-columns" in _CSS
    assert ".mg-card.sel" in _CSS
    assert ".mg-card.off" in _CSS
    assert ".mg-card-tags .tag" in _CSS and "white-space: normal" in _CSS


# ---- node 纯函数 ----

def _run_js(expr: str) -> object:
    """在 node 里加载 media.js（顶层只定义常量/函数），执行表达式取返回值。"""
    script = (
        "const fs = require('fs');\n"
        f"const src = fs.readFileSync({json.dumps(str(_STATIC / 'media.js'))}, 'utf8');\n"
        "const names = [\n"
        "  'mgBareId','mgChatModel','mgIsSeedance','mgCardDisabled','mgDiscover',\n"
        "  'mgFindCard','mgDefaultFor','mgTaskStatus','mgNormalizeTask','mgContentUrls',\n"
        "  'mgParseOutputs','mgTextFromContent','mgCurlText','mgStatusLabel',\n"
        "  'mgIsTerminalStatus','MG_MINIMAX_IMAGE_SPECS','MG_MINIMAX_VIDEO_SPECS',\n"
        "];\n"
        "const fn = new Function(src + '\\n; return {' + names.map(n => n + ':' + n).join(',') + '};');\n"
        "const api = fn();\n"
        "for (const n of names) globalThis[n] = api[n];\n"
        f"const out = {expr};\n"
        "console.log(JSON.stringify(out));\n"
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True)
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr}"
    lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
    return json.loads(lines[-1])


def test_chat_model_does_not_double_prefix():
    assert _run_js("mgChatModel('codex', 'gpt-image-2.5')") == "codex/gpt-image-2.5"
    assert _run_js("mgChatModel('codex', 'codex/gpt-image-2.5')") == "codex/gpt-image-2.5"
    assert _run_js("mgChatModel('runninghub', 'text-to-image')") == "runninghub/text-to-image"
    assert _run_js("mgChatModel('loomy', 'Hy-Image-3.5-preview')") == "loomy/Hy-Image-3.5-preview"


def test_loomy_seedance_disabled_as_upstream_unavailable():
    assert _run_js("mgIsSeedance('loomy', 'seedance-2-0')") is True
    assert _run_js("mgIsSeedance('loomy', 'loomy/seedance-2-5')") is True
    assert _run_js("mgIsSeedance('runninghub', 'seedance-2.5')") is False
    models = {
        "groups": [{
            "id": "loomy", "disabled": False,
            "models": [
                {"id": "seedance-2-0", "type": "video", "description": "Seedance 2.0"},
                {"id": "seedance-2-5", "type": "video"},
                {"id": "Hy-Image-3.5-preview", "type": "image"},
            ],
        }]
    }
    expr = f"mgDiscover({json.dumps(models)}, null).filter(c => c.kind === 'video').map(c => ({{key: c.key, disabled: c.disabled, reason: c.disabledReason}}))"
    rows = _run_js(expr)
    by_key = {r["key"]: r for r in rows}
    assert by_key["loomy/seedance-2-0"]["disabled"] is True
    assert by_key["loomy/seedance-2-0"]["reason"] == "上游未开放"
    assert by_key["loomy/seedance-2-5"]["disabled"] is True
    assert by_key["loomy/seedance-2-5"]["reason"] == "上游未开放"


def test_discover_handles_null_models_and_minimax_health():
    # 首屏 MODELS 还没到时不能抛错，MiniMax 卡按可用展示
    rows = _run_js(
        "mgDiscover(null, null).map(c => ({key: c.key, kind: c.kind, disabled: c.disabled}))"
    )
    image = [r for r in rows if r["kind"] == "image"]
    video = [r for r in rows if r["kind"] == "video"]
    assert [r["key"] for r in image] == [
        "minimax/MiniMax-H3-Image", "minimax/MiniMax-H3-Image-Highspeed"]
    assert [r["key"] for r in video] == [
        "minimax/MiniMax-H3", "minimax/MiniMax-H3-Highspeed",
        "minimax/MiniMax-H3-Lite", "minimax/MiniMax-H3-Max"]
    assert all(r["disabled"] is False for r in rows)

    # key 未配置 → MiniMax 卡禁用并给出可操作提示
    off = _run_js(
        "mgDiscover(null, {configured: false}).map(c => ({key: c.key, disabled: c.disabled, reason: c.disabledReason}))"
    )
    assert all(r["disabled"] for r in off)
    assert "MINIMAX_API_KEY" in off[0]["reason"]
    assert "minimax_api_key" in off[0]["reason"]

    ok = _run_js("mgDiscover(null, {configured: true}).map(c => c.disabled)")
    assert ok and not any(ok)


def test_discover_discovers_other_providers_and_skips_chat_models():
    models = {
        "groups": [
            {"id": "codex", "models": [
                {"id": "gpt-image-2.5", "type": "image", "description": "GPT Image 2.5"},
                {"id": "gpt-5.2", "type": None, "description": "对话模型"},
            ]},
            {"id": "antigravity", "models": [
                {"id": "gemini-3.1-flash-image", "type": "image"},
                {"id": "gemini-3.8-flash", "type": None},
            ]},
            {"id": "loomy", "models": [
                {"id": "Hy-Image-3.5-preview", "type": "image"},
                {"id": "doubao-seedream-5.5", "type": "image"},
            ]},
            {"id": "runninghub", "models": [
                {"id": "runninghub/text-to-image", "type": "image"},
                {"id": "runninghub/text-to-video", "type": "video"},
                {"id": "runninghub/seedance-2.5", "type": "video"},
            ]},
            {"id": "disabledprov", "disabled": True, "models": [
                {"id": "pic", "type": "image"},
                {"id": "clip", "type": "video"},
            ]},
        ]
    }
    expr = (
        f"mgDiscover({json.dumps(models)}, {{configured: true}})"
        ".map(c => ({key: c.key, kind: c.kind, chat: c.chatModel, name: c.name, disabled: c.disabled, reason: c.disabledReason}))"
    )
    rows = _run_js(expr)
    keys = {r["key"]: r for r in rows}
    for key in ["codex/gpt-image-2.5", "antigravity/gemini-3.1-flash-image",
                "loomy/Hy-Image-3.5-preview", "loomy/doubao-seedream-5.5",
                "runninghub/text-to-image"]:
        assert key in keys, f"缺图片模型 {key}: {sorted(keys)}"
        assert keys[key]["kind"] == "image"
    for key in ["runninghub/text-to-video", "runninghub/seedance-2.5"]:
        assert key in keys, f"缺视频模型 {key}"
        assert keys[key]["kind"] == "video"
    # runninghub 的 type=video 不是 loomy seedance，必须可用
    assert keys["runninghub/seedance-2.5"]["disabled"] is False
    assert keys["runninghub/text-to-video"]["disabled"] is False
    # 普通对话模型不能混进来
    assert "codex/gpt-5.2" not in keys
    assert "antigravity/gemini-3.8-flash" not in keys
    # 带前缀的模型不重复拼前缀
    assert keys["runninghub/text-to-image"]["chat"] == "runninghub/text-to-image"
    assert keys["loomy/Hy-Image-3.5-preview"]["chat"] == "loomy/Hy-Image-3.5-preview"
    # 整组停用 → 禁用并说明原因
    assert keys["disabledprov/pic"]["disabled"] is True
    assert "停用" in keys["disabledprov/pic"]["reason"]
    # MiniMax 固定卡始终排最前
    assert rows[0]["key"] == "minimax/MiniMax-H3-Image"


def test_default_selection_falls_back_to_first_usable():
    assert _run_js("mgDefaultFor('image', mgDiscover(null, null))") == "minimax/MiniMax-H3-Image"
    assert _run_js("mgDefaultFor('video', mgDiscover(null, null))") == "minimax/MiniMax-H3"
    models = {"groups": [{"id": "codex", "models": [
        {"id": "gpt-image-2.5", "type": "image", "disabled": True},
    ]}]}
    expr = (
        f"mgDefaultFor('image', mgDiscover({json.dumps(models)}, {{configured: false}}))"
    )
    # 全部禁用时退回第一张卡（而不是空）
    assert _run_js(expr) == "minimax/MiniMax-H3-Image"


def test_task_status_and_normalize_variants():
    assert _run_js("mgTaskStatus({task: {status: 'RUNNING'}})") == "running"
    assert _run_js("mgTaskStatus({status: 'SUCCEEDED'})") == "succeeded"
    assert _run_js("mgTaskStatus({status: 'failed'})") == "failed"
    assert _run_js("mgTaskStatus({status: 'CANCELLED'})") == "cancelled"
    assert _run_js("mgTaskStatus({task_status: 'queued'})") == "queued"

    nested = _run_js(
        "mgNormalizeTask({task: {id: 't-1', status: 'SUCCEEDED', content: {url: 'https://x/a.mp4'}}})"
    )
    assert nested["taskId"] == "t-1"
    assert nested["status"] == "succeeded"
    assert nested["url"] == "https://x/a.mp4"

    flat = _run_js(
        "mgNormalizeTask({task_id: 't-2', status: 'running', content: 'https://x/b.mp4', error: {message: 'boom'}})"
    )
    assert flat["taskId"] == "t-2"
    assert flat["url"] == "https://x/b.mp4"
    assert flat["error"] == "boom"

    arr = _run_js(
        "mgNormalizeTask({id: 't-3', status: 'succeeded', content: [{url: 'https://x/c.mp4'}, {url: 'https://x/d.mp4'}]})"
    )
    assert arr["url"] == "https://x/c.mp4"
    assert arr["content_urls"] == ["https://x/c.mp4", "https://x/d.mp4"]

    err = _run_js("mgNormalizeTask({status: 'failed', error: '内容违规'})")
    assert err["status"] == "failed" and err["error"] == "内容违规"

    assert _run_js("mgIsTerminalStatus('succeeded')") is True
    assert _run_js("mgIsTerminalStatus('running')") is False
    assert _run_js("mgStatusLabel('queued')") == "排队中"
    assert _run_js("mgStatusLabel('running')") == "生成中"
    assert _run_js("mgStatusLabel('succeeded')") == "已完成"


def test_parse_outputs_from_images_and_markdown():
    images = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}]
    r = _run_js(f"mgParseOutputs('图片已生成。', {json.dumps(images)}, 'image')")
    assert r["images"] == ["data:image/png;base64,AAA"]
    assert r["videos"] == []
    assert r["text"] == "图片已生成。"

    r = _run_js("mgParseOutputs('![generated](https://x/a.png)', null, 'image')")
    assert r["images"] == ["https://x/a.png"]
    assert r["videos"] == []

    r = _run_js("mgParseOutputs('[生成视频](https://x/v.mp4)', null, 'video')")
    assert r["videos"] == ["https://x/v.mp4"]
    assert r["images"] == []

    r = _run_js("mgParseOutputs('![x](https://x/clip.mp4)', null, 'image')")
    assert r["videos"] == ["https://x/clip.mp4"]
    assert r["images"] == []

    # 数组型 content 取 text；无媒体时 text 原样保留
    content = [{"type": "text", "text": "第一段"}, {"type": "text", "text": "第二段"}]
    r = _run_js(f"mgParseOutputs({json.dumps(content)}, null, 'image')")
    assert r["text"] == "第一段\n第二段"
    assert r["images"] == [] and r["videos"] == []

    # 纯文本回复（如 runninghub 未返回媒体）
    r = _run_js("mgParseOutputs('任务已完成，但未返回媒体文件。', null, 'video')")
    assert r["videos"] == [] and r["images"] == []
    assert "未返回媒体文件" in r["text"]


def test_curl_text_uses_correct_endpoint():
    img = _run_js(
        "mgCurlText('image', {api: 'minimax', chatModel: 'minimax/MiniMax-H3-Image'}, 'http://127.0.0.1:8787')"
    )
    assert "http://127.0.0.1:8787/v1/images/generations" in img
    assert "/v1/images/edits" in img
    assert '"model":"MiniMax-H3-Image"' in img

    vid = _run_js(
        "mgCurlText('video', {api: 'minimax', chatModel: 'minimax/MiniMax-H3'}, 'http://127.0.0.1:8787')"
    )
    assert "http://127.0.0.1:8787/v1/video_generations" in vid
    assert "/v1/video_generations/TASK_ID" in vid
    assert "-X DELETE" in vid

    chat = _run_js(
        "mgCurlText('image', {api: 'chat', groupId: 'codex', chatModel: 'codex/gpt-image-2.5'}, 'http://127.0.0.1:8787')"
    )
    assert "/v1/chat/completions" in chat
    assert '"model":"codex/gpt-image-2.5"' in chat
    assert "quality" in chat

    rh = _run_js(
        "mgCurlText('video', {api: 'chat', groupId: 'runninghub', chatModel: 'runninghub/text-to-video'}, 'http://127.0.0.1:8787')"
    )
    assert '"model":"runninghub/text-to-video"' in rh
    assert "aspectRatio" in rh


# ---- 运行时冒烟（mock DOM + mock fetch，不触网） ----

_SMOKE = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
function El(id) {
  return { id, dataset: {}, hidden: false, innerHTML: '', textContent: '',
    classList: { toggle() {}, add() {}, remove() {} } };
}
const ids = ['mg-image-body', 'mg-video-body', 'mg-image-status', 'mg-video-status',
  'mg-image-result', 'mg-video-slot', 'mg-video-task', 'mg-image-curl-code',
  'mg-video-curl-code', 'mg-image-err', 'mg-video-err', 'mg-image-go',
  'mg-video-go', 'mg-task-elapsed'];
const els = {};
for (const id of ids) els[id] = El(id);
const fetchLog = [];
const ctx = {
  console, JSON, Date, Math, String, Number, Array, Object, Error, Promise, RegExp, Set,
  setTimeout, clearTimeout, setInterval, clearInterval, encodeURIComponent,
  location: { origin: 'http://127.0.0.1:8787' },
  navigator: { clipboard: { writeText: async () => {} } },
  document: { getElementById: id => els[id] || null, querySelector: () => null },
  esc: s => String(s ?? '').replace(/[&<>"']/g, c =>
    ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])),
  jsq: s => JSON.stringify(String(s ?? '')).replace(/[&<>"']/g, c =>
    ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])),
  toast: () => {},
  currentTab: () => 'image',
  MODELS: null,
  loadData: async () => {},
  fetch: async (url, opts) => {
    fetchLog.push({ url, opts, body: opts && opts.body ? JSON.parse(opts.body) : null });
    if (url.endsWith('/health')) {
      return { ok: true, status: 200, json: async () => ({ media: {
        configured: true, base_url: 'https://api.minimax.io',
        image_models: ['MiniMax-H3-Image', 'MiniMax-H3-Image-Highspeed'],
        video_models: ['MiniMax-H3'] } }) };
    }
    if (url.endsWith('/v1/images/generations')) {
      return { ok: true, status: 200, json: async () => ({
        data: [{ url: 'https://x/a.png', size: '2048x2048', revised_prompt: 'rp' }],
        usage: { points_consumed: 7 } }) };
    }
    if (url.endsWith('/v1/chat/completions')) {
      const body = JSON.parse(opts.body);
      if (String(body.model).startsWith('runninghub/text-to-video')) {
        return { ok: true, status: 200, json: async () => ({ choices: [{ message: {
          content: '[生成视频](https://x/v.mp4)\n\n![generated](https://x/p.png)' } }] }) };
      }
      return { ok: true, status: 200, json: async () => ({ choices: [{ message: {
        content: '图片已生成。',
        images: [{ type: 'image_url', image_url: { url: 'data:image/png;base64,AAA' } }] } }],
        usage: { points_consumed: 110 } }) };
    }
    if (url.includes('/v1/video_generations/task-abc')) {
      return { ok: true, status: 200, json: async () => ({ task: {
        id: 'task-abc', status: 'SUCCEEDED', content: { url: 'https://x/video.mp4' } } }) };
    }
    if (url.endsWith('/v1/video_generations') && opts && opts.method === 'POST') {
      return { ok: true, status: 200, json: async () => ({ task_id: 'task-abc' }) };
    }
    throw new Error('unexpected fetch ' + url);
  },
};
vm.createContext(ctx);
vm.runInContext(src, ctx);
const run = (code) => vm.runInContext(code, ctx);
const wait = (ms) => new Promise(r => setTimeout(r, ms));
const out = {};
(async () => {
  // 首屏：MODELS=null 也要能画出 MiniMax 卡与表单
  run("mediaInit('image')");
  await wait(20);
  const imgHtml = els['mg-image-body'].innerHTML;
  out.imageHasMinimax = imgHtml.includes('MiniMax-H3-Image');
  out.imageHasForm = imgHtml.includes('mg-image-prompt');
  out.imageStatus = els['mg-image-status'].textContent;
  out.imageCurl = els['mg-image-curl-code'].textContent.includes('/v1/images/generations');

  // MiniMax 图片提交
  els['mg-image-prompt'] = { value: '一只橘猫', type: 'textarea' };
  els['mg-image-aspect'] = { value: '16:9', type: 'select' };
  els['mg-image-area'] = { value: '2K', type: 'select' };
  els['mg-image-size'] = { value: '', type: 'text' };
  els['mg-image-n'] = { value: '2', type: 'number' };
  els['mg-image-go'] = El('mg-image-go');
  els['mg-image-err'] = El('mg-image-err');
  await run('mediaSubmitImage()');
  const imgReq = fetchLog.find(f => f.url.endsWith('/v1/images/generations'));
  out.imagePayload = imgReq.body;
  const imgRes = els['mg-image-result'].innerHTML;
  out.imageResultHasImg = imgRes.includes('https://x/a.png');
  out.imageResultHasPoints = imgRes.includes('积分');
  out.imageErr = els['mg-image-err'].textContent;

  // 切到 codex 卡（chat 协议）
  ctx.MODELS = { groups: [
    { id: 'codex', models: [{ id: 'gpt-image-2.5', type: 'image', description: 'GPT Image 2.5' }] },
    { id: 'loomy', models: [{ id: 'seedance-2-5', type: 'video' },
      { id: 'Hy-Image-3.5-preview', type: 'image' }] },
    { id: 'runninghub', models: [{ id: 'text-to-video', type: 'video' },
      { id: 'text-to-image', type: 'image' }] },
  ] };
  run("mediaSelect('image', 'codex/gpt-image-2.5')");
  out.codexRendered = els['mg-image-body'].innerHTML.includes('gpt-image-2.5');
  els['mg-image-prompt'] = { value: '画一只猫', type: 'textarea' };
  els['mg-image-size'] = { value: '1024x1024', type: 'select' };
  els['mg-image-quality'] = { value: 'high', type: 'select' };
  els['mg-image-background'] = { value: '', type: 'select' };
  els['mg-image-go'] = El('mg-image-go');
  els['mg-image-err'] = El('mg-image-err');
  els['mg-image-result'] = El('mg-image-result');
  await run('mediaSubmitImage()');
  const chatReq = fetchLog.filter(f => f.url.endsWith('/v1/chat/completions')).pop();
  out.codexPayload = chatReq.body;
  out.codexResultHasImg = els['mg-image-result'].innerHTML.includes('data:image/png;base64,AAA');

  // 视频：MiniMax 提交 → 轮询成功 → <video>
  run("mediaRender('video')");
  els['mg-video-prompt'] = { value: '镜头推近', type: 'textarea' };
  els['mg-video-resolution'] = { value: '768P', type: 'select' };
  els['mg-video-duration'] = { value: '5', type: 'number' };
  els['mg-video-ratio'] = { value: '16:9', type: 'select' };
  els['mg-video-first_frame'] = { value: '', type: 'text' };
  els['mg-video-generate_audio'] = { value: '', type: 'checkbox', checked: true };
  els['mg-video-go'] = El('mg-video-go');
  els['mg-video-err'] = El('mg-video-err');
  els['mg-video-task'] = El('mg-video-task');
  els['mg-video-slot'] = El('mg-video-slot');
  run("mediaState.cards.video = null; mediaRender('video')");
  await run('mediaSubmitVideo()');
  await wait(40);
  const vReq = fetchLog.find(f => f.url.endsWith('/v1/video_generations')
    && f.opts && f.opts.method === 'POST');
  out.videoPayload = vReq.body;
  const vt = run('mediaState.videoTask');
  out.videoTask = vt ? { taskId: vt.taskId, status: vt.status, url: vt.url,
    polling: vt.polling, model: vt.model } : null;
  out.videoDomHasVideo = els['mg-video-task'].innerHTML.includes('<video controls');
  run('mediaLeave()');

  // runninghub 视频（chat 协议，URL 从 markdown 提取）
  run("mediaSelect('video', 'runninghub/text-to-video')");
  els['mg-video-prompt'] = { value: '火箭升空', type: 'textarea' };
  els['mg-video-first_frame'] = { value: '', type: 'text' };
  els['mg-video-aspectRatio'] = { value: '16:9', type: 'text' };
  els['mg-video-resolution'] = { value: '2K', type: 'select' };
  els['mg-video-duration'] = { value: '5', type: 'number' };
  els['mg-video-negativePrompt'] = { value: '', type: 'text' };
  els['mg-video-seed'] = { value: '', type: 'number' };
  els['mg-video-go'] = El('mg-video-go');
  els['mg-video-err'] = El('mg-video-err');
  els['mg-video-slot'] = El('mg-video-slot');
  await run('mediaSubmitVideo()');
  const rhReq = fetchLog.filter(f => f.url.endsWith('/v1/chat/completions')).pop();
  out.rhVideoPayload = rhReq.body;
  out.rhVideoSlotHasVideo = els['mg-video-slot'].innerHTML.includes('<video controls');

  console.log(JSON.stringify(out));
  process.exit(0);
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
"""


def test_media_ui_runtime_smoke():
    """用 mock DOM + mock fetch 跑通「渲染 → 提交 → 轮询」全链路。

    这里不应发真实请求：只验证前端拼的 payload 形状与结果渲染。能拦住
    『卡片缓存未建时媒体页点不动』『视频任务轮询完不刷新 DOM』这类退化。
    """
    import os

    # 源内联进 env，避免依赖相对路径
    smoke = _SMOKE.replace(
        "const src = fs.readFileSync(process.argv[1], 'utf8');",
        "const src = process.env.MEDIA_SRC;",
    )
    env = dict(os.environ, MEDIA_SRC=_MEDIA)
    proc = subprocess.run(["node", "-e", smoke], capture_output=True, text=True, env=env)
    assert proc.returncode == 0, f"node 冒烟失败:\n{proc.stderr}"
    lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
    out = json.loads(lines[-1])

    assert out["imageHasMinimax"] and out["imageHasForm"]
    assert "MiniMax" in out["imageStatus"] and out["imageCurl"]
    # MiniMax 图片：aspect+area 且 size 留空时不传 size
    assert out["imagePayload"] == {
        "model": "MiniMax-H3-Image", "prompt": "一只橘猫", "n": 2,
        "response_format": "url", "aspect_ratio": "16:9", "area": "2K",
    }
    assert out["imageResultHasImg"] and out["imageResultHasPoints"]
    assert out["imageErr"] == ""
    # codex：chat 协议，模型名不双前缀，空字段不传
    assert out["codexPayload"] == {
        "model": "codex/gpt-image-2.5", "stream": False,
        "messages": [{"role": "user", "content": "画一只猫"}],
        "size": "1024x1024", "quality": "high",
    }
    assert out["codexResultHasImg"]
    # MiniMax 视频：content 必填 text，ratio 透传，完成后有 <video>
    assert out["videoPayload"] == {
        "model": "MiniMax-H3",
        "content": [{"type": "text", "text": "镜头推近"}],
        "duration": 5, "resolution": "768P", "ratio": "16:9",
        "generate_audio": True,
    }
    assert out["videoTask"] == {
        "taskId": "task-abc", "status": "succeeded",
        "url": "https://x/video.mp4", "polling": False,
        "model": "minimax/MiniMax-H3",
    }
    assert out["videoDomHasVideo"]
    # runninghub 视频走 chat，从 markdown 提取视频
    assert out["rhVideoPayload"] == {
        "model": "runninghub/text-to-video", "stream": False,
        "messages": [{"role": "user", "content": "火箭升空"}],
        "aspectRatio": "16:9", "resolution": "2K", "duration": 5,
    }
    assert out["rhVideoSlotHasVideo"]


def test_poll_failure_keeps_polling_and_cancel_only_when_queued():
    """查询抖动不能永久停轮询；运行中的任务不给「取消任务」。"""
    # 在 node 里直接读实现（纯文本契约 + 行为验证）
    assert "会自动重试" in _MEDIA
    # 之前 catch 里无条件 _mgStopPollingOnly 会让一次 502 永久停轮询
    m = re.search(r"async function _mgPollVideo\(force\) \{.*?\n\}", _MEDIA, re.S)
    assert m, "找不到 _mgPollVideo"
    body = m.group(0)
    catch = body[body.find("catch (e)"):]
    assert "_mgStopPollingOnly()" not in catch, "查询异常分支不应停止轮询"
    # 取消按钮只在 queued 时出现
    assert "t.status === 'queued' || t.status === 'running'" not in _MEDIA
    assert "if (t.status === 'queued') {" in _MEDIA
