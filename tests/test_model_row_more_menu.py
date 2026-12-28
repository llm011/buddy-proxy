"""模型页行内「…」菜单 + 「加入顺序」 + 顺序页锚点的前端契约。

菜单部分是源码结构断言（谁在菜单里、谁留在行上）；「加入顺序」与锚点用
node 真跑 app_order.js，避免只对字符串做断言而逻辑退化时仍然全绿。
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest


_STATIC = Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"
_CHART_LOG = (_STATIC / "chart_log.js").read_text(encoding="utf-8")
_APP_ORDER = (_STATIC / "app_order.js").read_text(encoding="utf-8")
_RUN_TEST = (_STATIC / "app_run_test.js").read_text(encoding="utf-8")
_STYLE = (_STATIC / "style.css").read_text(encoding="utf-8")

needs_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="需要 node 跑前端 JS（CI 有，本机可选）"
)


# ---------------------------------------------------------------------------
# 菜单结构：时段 / 设为默认 / 隐藏 必须在「…」里，测试 / 停用 留在行上
# ---------------------------------------------------------------------------

def _operation_cell() -> tuple[str, str]:
    """返回 (菜单之外的操作列 HTML, 菜单内部 HTML)。"""
    start = _CHART_LOG.index('<td class="num" style="white-space:nowrap">')
    end = _CHART_LOG.index("</td></tr>`;", start)
    cell = _CHART_LOG[start:end]
    m = re.search(r'<details class="row-more">(.*?)</details>', cell, re.S)
    assert m, "操作列里必须有 <details class=\"row-more\"> 菜单"
    return cell.replace(m.group(0), ""), m.group(1)


def test_low_frequency_actions_live_inside_the_more_menu():
    outside, inside = _operation_cell()
    for fn in ("setDefault(", "openScheduleModal(", "hideModel(", "orderAppendFromRow("):
        assert fn in inside, f"{fn} 应在「…」菜单里"
        assert fn not in outside, f"{fn} 不应再直接摆在行上"


def test_primary_actions_stay_on_the_row():
    outside, inside = _operation_cell()
    assert "runTest(" in outside and "runTest(" not in inside
    assert "toggleModel(" in outside and "toggleModel(" not in inside


def test_more_menu_is_keyboard_and_screen_reader_friendly():
    outside, _ = _operation_cell()
    del outside
    assert 'aria-label="更多操作' in _CHART_LOG
    assert "<summary" in _CHART_LOG


def test_menu_items_carry_no_native_tooltip():
    """说明只挂「…」上：菜单项各带一条 title 时，鼠标滑进浮层会逐条跳变
    （2026-12-19 用户实报「tooltip 没啥用」）。菜单项文字已说清做什么。"""
    _, inside = _operation_cell()
    menu = re.search(r'<div class="row-more-menu">(.*?)</div>', inside, re.S)
    assert menu and " title=" not in menu.group(1)
    assert inside.count(" title=") == 1, "只有「…」自己带一条说明"
    assert 'title="模型设置 · 设为默认 · 时段 · 置顶 · 加入顺序 · 隐藏"' in _CHART_LOG


def test_menu_closes_on_outside_click_item_click_and_escape():
    assert "function closeRowMenus" in _RUN_TEST
    assert "details.row-more[open]" in _RUN_TEST
    assert ".row-more-menu button" in _RUN_TEST
    assert "e.key === 'Escape'" in _RUN_TEST


def test_menu_floats_above_sticky_headers():
    """吸顶列头 z-index=11、组头=12；菜单低于它们会被盖住、点不到。"""
    m = re.search(r"\.row-more-menu \{[^}]*z-index:\s*(\d+)", _STYLE)
    assert m and int(m.group(1)) > 12


# ---------------------------------------------------------------------------
# 「加入顺序」与锚点：node 真跑
# ---------------------------------------------------------------------------

def _run_js(body: str, order: dict | None = None) -> dict:
    order = order if order is not None else {"items": [], "pinned": []}
    script = (
        "const ORDER_INIT = " + json.dumps(order) + ";\n"
        + r"""
let ORDER = JSON.parse(JSON.stringify(ORDER_INIT));
let MODELS = {groups: []};
let ORDER_PROVIDER_LIST = ['fakeprov'];
let ORDER_OPTIONS = {};
const requests = [];
const toasts = [];
const document = {getElementById: () => null, querySelector: () => null};
function esc(v) { return String(v ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;')
  .replace(/>/g, '&gt;').replace(/"/g, '&quot;'); }
function jsq(v) { return esc(JSON.stringify(String(v ?? ''))); }
function currentTab() { return 'models'; }
function switchTab() {}
async function ensureData() {}
async function refreshAll() {}
async function api(path, options) {
  const payload = JSON.parse(options.body);
  requests.push({path, payload});
  return {ok: true, targets: payload.targets.map(t => `${t.provider}/${t.model}`)};
}
function toast(message, error = false, action = null) {
  toasts.push({message, error, action: action && {text: action.text, href: action.href}});
}
"""
        + _APP_ORDER
        + "\n(async () => {\n" + body + r"""
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
"""
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr[:3000]}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


@needs_node
def test_best_key_prefers_exact_then_loose_then_snapshot_suffix():
    out = _run_js(r"""
const keys = ['glm-5.3', 'gpt-5-codex-max', 'deepseek-v4-pro', 'kimi-k3'];
console.log(JSON.stringify({
  exact: orderBestKey('GLM-5.3', keys),
  loose: orderBestKey('glm_5_3', keys),
  close: orderBestKey('deepseek-v4-pro-0929', keys),
  // gpt-5 是 gpt-5-codex-max 的前缀，但多出来的 codexmax 不是快照后缀，不能吞进去
  tooFar: orderBestKey('gpt-5', keys),
  none: orderBestKey('hy4', keys),
  empty: orderBestKey('hy4', []),
  dated: orderBestKey('deepseek-v4-pro-20250929', keys),
  latest: orderBestKey('kimi-k3-latest', ['kimi-k3']),
}));
""")
    assert out == {
        "exact": "glm-5.3", "loose": "glm-5.3", "close": "deepseek-v4-pro",
        "tooFar": None, "none": None, "empty": None,
        "dated": "deepseek-v4-pro", "latest": "kimi-k3",
    }


@needs_node
def test_best_key_never_merges_different_versions_of_a_model():
    """PR #457 review：kimi-k3 / kimi-k3.1-pro、glm-5 / glm-5.3 长度比都很高，
    但是不同版本。顺序卡的键就是路由键，并错了请求会被转到另一个版本上。"""
    out = _run_js(r"""
console.log(JSON.stringify({
  k3: orderBestKey('kimi-k3', ['kimi-k3.1-pro']),
  k31: orderBestKey('kimi-k3.1-pro', ['kimi-k3']),
  glm5: orderBestKey('glm-5', ['glm-5.3']),
  glm53: orderBestKey('glm-5.3', ['glm-5']),
}));
""")
    assert out == {"k3": None, "k31": None, "glm5": None, "glm53": None}


@needs_node
def test_append_goes_last_in_best_matching_card_and_toast_links_to_it():
    out = _run_js(r"""
await orderAppendFromRow('codebuddy', 'codebuddy/GLM-5.3');
console.log(JSON.stringify({requests, toasts}));
""", order={"items": [{"model": "glm-5.3", "targets": ["qoder/glm-5.3", "zcode/glm-5.3"],
                       "marks": []}], "pinned": []})
    (req,) = out["requests"]
    assert req["path"] == "/ui/api/model-order"
    assert req["payload"]["model"] == "glm-5.3", "要写进名字最匹配的那张卡，而不是新建大小写不同的键"
    assert [f"{t['provider']}/{t['model']}" for t in req["payload"]["targets"]] == [
        "qoder/glm-5.3", "zcode/glm-5.3", "codebuddy/GLM-5.3"], "必须追加在最后一位"
    (toast,) = out["toasts"]
    assert not toast["error"]
    assert "第 3/3 位" in toast["message"] and "glm-5.3" in toast["message"]
    assert toast["action"] == {"text": "查看顺序", "href": "#order/glm-5.3"}


@needs_node
def test_append_creates_a_card_when_nothing_matches():
    out = _run_js(r"""
await orderAppendFromRow('qoder', 'qoder/hy4');
console.log(JSON.stringify({requests, toasts}));
""", order={"items": [{"model": "glm-5.3", "targets": ["qoder/glm-5.3"], "marks": []}],
            "pinned": []})
    (req,) = out["requests"]
    assert req["payload"]["model"] == "hy4"
    assert [f"{t['provider']}/{t['model']}" for t in req["payload"]["targets"]] == ["qoder/hy4"]
    assert "新建" in out["toasts"][0]["message"]
    assert out["toasts"][0]["action"]["href"] == "#order/hy4"


@needs_node
def test_append_is_idempotent_and_reports_existing_position_without_posting():
    out = _run_js(r"""
await orderAppendFromRow('zcode', 'glm-5.3');
console.log(JSON.stringify({requests, toasts}));
""", order={"items": [{"model": "glm-5.3", "targets": ["qoder/glm-5.3", "zcode/glm-5.3"],
                       "marks": []}], "pinned": []})
    assert out["requests"] == [], "已在顺序里就不能再 POST（否则会改写别人的排序）"
    assert "第 2 位" in out["toasts"][0]["message"]
    assert out["toasts"][0]["action"]["href"] == "#order/glm-5.3"


@needs_node
def test_append_builds_on_unsaved_draft_instead_of_dropping_it():
    out = _run_js(r"""
ORDER_DRAFT['glm-5.3'] = [{provider: 'qoder', model: 'glm-5.3'}, {provider: 'trae', model: 'glm-5.3'}];
await orderAppendFromRow('codebuddy', 'glm-5.3');
console.log(JSON.stringify({requests, draft: ORDER_DRAFT['glm-5.3'] || null}));
""", order={"items": [{"model": "glm-5.3", "targets": ["qoder/glm-5.3"], "marks": []}],
            "pinned": []})
    targets = [f"{t['provider']}/{t['model']}" for t in out["requests"][0]["payload"]["targets"]]
    assert targets == ["qoder/glm-5.3", "trae/glm-5.3", "codebuddy/glm-5.3"]
    assert out["draft"] is None, "保存后草稿必须作废，否则页面继续显示旧草稿"


@needs_node
def test_anchor_hash_round_trips_keys_with_special_characters():
    out = _run_js(r"""
const keys = ['glm-5.3', 'a/b c', '中文模型'];
console.log(JSON.stringify({
  back: keys.map(k => orderAnchorFromHash(orderAnchorHash(k))),
  plain: orderAnchorFromHash('#order'),
  other: orderAnchorFromHash('#models'),
  bad: orderAnchorFromHash('#order/%E0%A4%A'),
}));
""")
    assert out["back"] == ["glm-5.3", "a/b c", "中文模型"]
    assert out["plain"] is None and out["other"] is None
    assert out["bad"] is None, "畸形编码不能抛异常把启动脚本打断"


def test_startup_splits_anchor_so_tab_is_order_not_unknown_name():
    """`#order/glm-5.3` 整串当页签名会静默落回总览；启动脚本必须先拆锚点。"""
    assert "orderAnchorFromHash(location.hash)" in _RUN_TEST
    assert "'order' : location.hash" in _RUN_TEST
    assert "ORDER_PENDING_FOCUS" in _RUN_TEST
