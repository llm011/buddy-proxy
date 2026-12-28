"""模型顺序页置顶的真实前端行为：排序、按钮状态与 POST 接线。"""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest


_STATIC = Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"
_APP = (_STATIC / "app_order.js").read_text(encoding="utf-8")

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="需要 node 跑前端 JS（CI 有，本机可选）"
)


def _run_js(body: str) -> dict:
    """加载完整 app_order.js，用最小 DOM 桩执行，避免只做源码字符串断言。"""
    script = r"""
const elements = {
  'order-list': {innerHTML: '', querySelectorAll: () => []},
  'order-summary': {textContent: ''},
};
const document = {getElementById: id => elements[id] || null};
let ORDER = {
  items: ['alpha', 'beta', 'gamma'].map(model => ({model, targets: [], marks: []})),
  pinned: ['gamma', 'beta'],
};
let MODELS = {groups: []};
let ORDER_PROVIDER_LIST = ['fakeprov'];
let ORDER_OPTIONS = {};
const requests = [];
const toasts = [];
function esc(value) {
  return String(value ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;')
    .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}
function jsq(value) { return esc(JSON.stringify(String(value ?? ''))); }
async function api(path, options) {
  const payload = JSON.parse(options.body);
  requests.push({path, options, payload});
  const rest = ORDER.pinned.filter(name => name !== payload.model);
  return {pinned_list: payload.pinned ? [payload.model, ...rest] : rest};
}
function toast(message, error = false) { toasts.push({message, error}); }
""" + _APP + "\n(async () => {\n" + body + r"""
})().catch(error => { console.error(error && error.stack || error); process.exit(1); });
"""
    proc = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr[:3000]}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_page_rows_put_recent_pins_first_and_keep_unpinned_stable():
    out = _run_js(r"""
const before = orderRows().map(row => row.model);
const sorted = pageRows().map(row => row.m);
ORDER_DRAFT.delta = [];
const withDraft = pageRows().map(row => row.m);
renderOrderPage();
const html = elements['order-list'].innerHTML;
console.log(JSON.stringify({
  before, sorted, withDraft, html,
  renderedKeys: Array.from(html.matchAll(/data-key="([^"]+)"/g), match => match[1]),
  summary: elements['order-summary'].textContent,
  draftHead: html.split('data-key="delta"')[1].split('<div class="order-body">')[0],
}));
""")
    assert out["before"] == ["alpha", "beta", "gamma"], "展示排序不得改写接口原数组"
    assert out["sorted"] == ["gamma", "beta", "alpha"]
    assert out["withDraft"] == ["gamma", "beta", "alpha", "delta"], (
        "未保存草稿不能因置顶排序消失或跑到已置顶项之前")
    assert out["renderedKeys"] == ["gamma", "beta", "alpha", "delta"]
    assert out["summary"] == "4 个模型已配顺序"
    assert "order-pin" not in out["draftHead"], "未保存草稿不能提供必定 404 的置顶动作"

    html = out["html"]
    gamma_card = re.search(r'<div class="card order-card order-pinned" data-key="gamma">', html)
    assert gamma_card, "已置顶卡片必须有可辨识样式"
    # 2026-11-30 置顶按钮简化为纯图标 📌（active 态靠 class 区分），文字状态
    # 保留在 title 提示里；「已置顶/置顶」文案不再占卡片宽度。
    assert re.search(
        r'class="ghost order-pin active"[^>]*'
        r'onclick="event\.stopPropagation\(\);orderTogglePin\(&quot;gamma&quot;\)"'
        r'>📌</button>', html), "已置顶按钮要带 active 状态类（安全编码后的模型键）"
    assert re.search(
        r'class="ghost order-pin"[^>]*>📌</button>', html), "未置顶卡片要有置顶按钮"


def test_pin_button_posts_toggles_updates_state_and_rerenders():
    out = _run_js(r"""
await orderTogglePin('alpha');
const afterPin = {
  pinned: ORDER.pinned.slice(),
  keys: pageRows().map(row => row.m),
  active: elements['order-list'].innerHTML.includes(
    'class="ghost order-pin active"'),
};
await orderTogglePin('alpha');
const afterUnpin = {
  pinned: ORDER.pinned.slice(),
  keys: pageRows().map(row => row.m),
};
console.log(JSON.stringify({requests, toasts, afterPin, afterUnpin}));
""")
    assert [request["path"] for request in out["requests"]] == [
        "/ui/api/model-order/pin", "/ui/api/model-order/pin"]
    assert [request["payload"] for request in out["requests"]] == [
        {"model": "alpha", "pinned": True},
        {"model": "alpha", "pinned": False},
    ]
    assert all(request["options"]["method"] == "POST" for request in out["requests"])
    assert out["afterPin"] == {
        "pinned": ["alpha", "gamma", "beta"],
        "keys": ["alpha", "gamma", "beta"],
        "active": True,
    }
    assert out["afterUnpin"] == {
        "pinned": ["gamma", "beta"],
        "keys": ["gamma", "beta", "alpha"],
    }
    assert [item["message"] for item in out["toasts"]] == [
        "alpha 已置顶", "alpha 已取消置顶"]
    assert all(not item["error"] for item in out["toasts"])


def test_order_label_is_local_escaped_and_resettable():
    result = _run_js(r"""
  const store = new Map();
  globalThis.localStorage = {getItem: k => store.get(k), setItem: (k,v) => store.set(k,v),
                             removeItem: k => store.delete(k)};
  globalThis.prompt = () => '  <主力>  ';
  renderOrderPage = () => {};
  orderRename('alpha');
  const html = orderPageCard({m:'alpha', order:ORDER.items[0]});
  globalThis.prompt = () => null;
  orderRename('alpha');
  const saved = orderLabel('alpha');
  globalThis.prompt = () => '  ';
  orderRename('alpha');
  console.log(JSON.stringify({html, saved, size:store.size, requests}));
""")
    assert result['saved'] == '<主力>' and result['size'] == 0
    assert '&lt;主力&gt;' in result['html'] and 'data-key="alpha"' in result['html']
    assert 'copyModelName(this,&quot;alpha&quot;)' in result['html']
    assert not result['requests']


def test_order_card_head_and_row_actions_are_icons_only():
    """顺序卡头与候选行右侧的动作统一为纯图标按钮：📌 置顶 / ✎ 改名 / ⧉ 复制 /
    🧪 测试（卡片头）与 ⧉ 复制 / ▲▼ / ✕（候选行）。某个按钮单独用文字会在一排
    同尺寸 28px 按钮里显得突兀（用户 2026-12-28 实报「置顶是 icon、改名是文字、
    复制又是 icon、测试又是文字，好奇怪」）。文案留在 title 里，由全局 tooltip 接管。"""
    out = _run_js(r"""
renderOrderPage();
const headHtml = elements['order-list'].innerHTML;
console.log(JSON.stringify({headHtml}));
""")
    html = out["headHtml"]
    import re as _re
    head = html.split('<div class="order-body">')[0]
    assert '>📌</button>' in head, "置顶保持纯图标 📌"
    assert 'class="ghost order-rename"' in head and '>✎</button>' in head, "改名是纯图标 ✎"
    assert '>改名</button>' not in html, "改名按钮不能残留文字标签"
    assert '>⧉</button>' in head, "复制键名是纯图标 ⧉"
    assert 'data-label="⧉"' in head and 'data-copied-label="✓"' in head
    assert '>🧪</button>' in head, "测试是纯图标 🧪"
    assert '>测试</button>' not in html, "测试按钮不能残留文字标签"
    # 候选行：复制是同一套图标
    assert 'data-label="⧉" data-copied-label="✓"' in (_STATIC / "app_order_rows.js").read_text(encoding="utf-8")
    # 按钮都带 title（或 aria-label 语义）供可访问名称与 tooltip
    for needle in ("修改显示名，不改变调用键", "测试这个模型键的候选通道", "复制 "):
        assert needle in head, f"图标按钮丢了可访问名称：{needle!r}"
