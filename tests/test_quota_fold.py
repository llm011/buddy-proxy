"""额度列表折叠：只铺没消耗完的 + 限高裁切 + 展开后已用完的沉底。

背景（2026-10-03 用户反馈）：Trae 一次返回 28 条权益包，其中 12 条「签到奖励」
各自独立且大多已花光，界面上重复行铺满一屏，真正还有余额的几条被淹掉。用户
要求：默认只展示没消耗完的、超过最大高度就折叠、点击展开；展开时已消耗完的
排到底部；所有通道一致。

三块逻辑分开测：
1. **判定** ``quotaSpent``——哪些算「已用完」。判错方向会把「用量未知」的条目
   当成已用完收起来，正好藏掉最该看的那条。
2. **分组** ``quotaItemsHtml``——活动项在前、已用完沉底且默认 hidden。
3. **校准** ``syncQuotaFold``——按实际高度决定裁不裁、按钮露不露、记住展开态。
"""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess

import pytest

STATIC = pathlib.Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"
BENEFITS_JS = STATIC / "benefits_quota.js"
BENEFITS_CORE_JS = STATIC / "benefits.js"
# 2026-10 前端按职责拆分（benefits.js 超 700 行）：面板段挪到 benefits_panels.js
# （traepat/antigravity/qoder）与 benefits_checkin.js（kimi）。额度折叠函数
# （quotaSpent/quotaItemsHtml/syncQuotaFold/quotaFoldToggle）在 benefits_quota.js。
PANELS_JS = [STATIC / name for name in (
    "benefits_panels.js", "benefits_antigravity.js", "benefits_qoder.js",
    "benefits_trae.js", "benefits_codebuddy.js", "benefits_kimi.js",
    "benefits_codex.js", "benefits_dumate.js", "benefits_kiro.js",
)]
# DuMate 面板（benefits_dumate.js）单列：它有一条独一份的 status 驱动自重建，
# 额度明细也走 quotaItemsHtml，一并进接线检查。
DUMATE_JS = STATIC / "benefits_dumate.js"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="需要 node 跑前端 JS（CI 有，本机可选）"
)

_FNS = ("quotaSpent", "quotaRemaining", "quotaMoreButton", "quotaItemsHtml",
        "quotaBoxContentClipped", "syncQuotaFold",
        "quotaFoldToggle", "quotaItemHtml", "fmtExpireMmdd", "quotaProviderExhausted",
        "_loadProviderFoldState", "_persistProviderFoldState",
        "quotaProviderFold", "quotaProviderHeaderClick", "quotaProviderHeaderKey",
        "quotaProviderToggle",
        "quotaProviderSetAll", "remainSpan")


def _extract_fn(text: str, name: str) -> str:
    match = re.search(rf"^function {name}\(.*?\n\}}\n", text, re.S | re.M)
    assert match, f"benefits.js 里找不到 {name}（被改名/挪走了？）"
    return match.group(0)


def _extract_const(text: str, name: str) -> str:
    match = re.search(rf"^const {name} = .*?;\n", text, re.S | re.M)
    assert match, f"benefits.js 里找不到 const {name}"
    return match.group(0)


#: syncQuotaFold 要的 DOM 面很窄（遍历 .qbody、量高度、开关按钮），这里手搓
#: 等价结构，比引 jsdom 轻得多。**测的是判定逻辑**：给一个自然高度，看它裁不
#: 裁、按钮露不露、文案对不对——而不是测浏览器怎么算 scrollHeight。
_DOM_STUB = """
globalThis.__boxes = [];
globalThis.__boxesOf = key => globalThis.__boxes.filter(b => b.dataset.qfold === key);

// mkBox(key, scrollHeight, spentCount, actCount, lastBottom) → {box, btn}；btn 是 box 的
// 下一个兄弟（真实 DOM 里 quotaItemsHtml 就是这么排的，见 test_fold_button_
// follows_body_in_markup）。actCount 默认 3——留出「还有没用完的」这个常见
// 情形，全用完的场景显式传 0。lastBottom 给定时模拟「最后一条可见内容的边框
// 底边相对 box 顶」的真实几何（quotaBoxContentClipped 走矩形判定）；不给则
// children 为空，回退 scrollHeight 判定（旧用例的桩面）。
globalThis.mkBox = (key, scrollHeight, spentCount, actCount, lastBottom) => {
  const act = actCount === undefined ? 3 : actCount;
  const cls = new Set();
  const spent = spentCount ? {hidden: false, count: spentCount} : null;
  const box = {
    dataset: {qfold: key},
    scrollHeight,
    classList: {
      toggle(c, force) { force ? cls.add(c) : cls.delete(c); },
      contains: c => cls.has(c),
    },
    _cls: cls,
    querySelector: sel => sel === '.qspent' ? spent : null,
    parentElement: {},
    _spent: spent,
    getBoundingClientRect: () => ({top: 0, bottom: 208}),
    children: lastBottom === undefined ? [] : [
      {hidden: false, getBoundingClientRect: () => ({bottom: lastBottom, top: lastBottom - 31})},
    ],
  };
  const btn = {
    dataset: {qfold: key, act: String(act), spent: String(spentCount || 0),
              total: String(act + (spentCount || 0))},
    hidden: null, textContent: '',
    classList: {contains: c => c === 'qmore'},
  };
  box.nextElementSibling = btn;
  globalThis.__boxes.push(box);
  return {box, btn};
};

globalThis.document = {
  querySelectorAll: sel => sel === '.qbody[data-qfold]' ? globalThis.__boxes : [],
  getElementById: id => globalThis.__providerBodies && globalThis.__providerBodies[id] || null,
};
globalThis.getComputedStyle = () => ({getPropertyValue: () => '208px'});
"""

_STUB = """
globalThis.esc = s => String(s ?? '').replace(/[&<>"']/g, c =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
globalThis.fmtNum = n => String(n);
"""


def _run(body: str) -> str:
    text = BENEFITS_JS.read_text(encoding="utf-8")
    src = "".join(_extract_fn(text, n) for n in _FNS)
    src += _extract_const(text, "QUOTA_FOLD")
    src += _extract_const(text, "_PROVIDER_FOLD_STORAGE_KEY")
    src += _extract_const(text, "PROVIDER_QUOTA_FOLD")
    proc = subprocess.run(
        ["node", "-e", _STUB + _DOM_STUB + src + "\n" + body],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr}"
    return proc.stdout


def _last(out: str):
    return json.loads(out.strip().splitlines()[-1])


def _item(label: str, remaining=None, total=None, used=None, **extra) -> dict:
    """造一条额度条目（Python 字面量，靠 json.dumps 变成 JS——JSON 是 JS 的
    子集，比手搓 JS 文本少一层引号/大括号的坑）。"""
    it = {"label": label, "remaining": remaining, "total": total, "used": used,
          "percent": 0, "reset_ts": None, "expire_ts": None, "unit": "credit"}
    it.update(extra)
    return it


def _js(items) -> str:
    return json.dumps(items, ensure_ascii=False)


# ---------------------------------------------------------------------------
# quotaSpent：哪些算「已用完」
# ---------------------------------------------------------------------------

def test_spent_recognises_zero_and_negative():
    """余量 0 或负数算用完（负数是上游超额记账时会出现的值）。"""
    out = _run("""
console.log(JSON.stringify([
  quotaSpent({remaining: 0}),
  quotaSpent({remaining: -5}),
  quotaSpent({remaining: 1}),
]));
""")
    assert _last(out) == [True, True, False], out


def test_spent_accepts_numeric_string_zero():
    """``"0"`` 这类数字字符串也要认（上游把数额发成字符串是常事）。"""
    out = _run("""
console.log(JSON.stringify([quotaSpent({remaining: '0'}), quotaSpent({remaining: '0.0'})]));
""")
    assert _last(out) == [True, True], out


def test_spent_infers_from_used_and_total():
    """没有 remaining 但给了 used/total 时按同样的回填规则算——与
    ``quotaItemHtml`` 里那条 ``total - used`` 保持一致，否则同一张卡上标题
    说「用完」而条目区说「未知」。"""
    out = _run("""
console.log(JSON.stringify([
  quotaSpent({remaining: null, used: 200, total: 200}),
  quotaSpent({remaining: null, used: 50, total: 200}),
]));
""")
    assert _last(out) == [True, False], out


def test_unknown_remaining_is_not_spent():
    """**关键**：拿不到余量的一律不算用完——那是「未知」，不是「没花」。

    判反的代价很直接：``trae.pat.quota._failure_notice`` 的说明条
    （remaining 是「2/9 个账号查询失败」这类文案）和 ``reset_pending`` 的
    「用量待确认」都是这种形态，被当成已用完收进折叠区，正好把最该看见的
    那条藏起来。
    """
    out = _run("""
console.log(JSON.stringify([
  quotaSpent({remaining: null}),
  quotaSpent({remaining: null, used: null, total: null}),
  quotaSpent({remaining: null, used: 5, total: null}),
  quotaSpent({remaining: '2/9 个账号查询失败'}),
  quotaSpent({remaining: ''}),
  quotaSpent({remaining: true}),
]));
""")
    assert _last(out) == [False] * 6, out


# ---------------------------------------------------------------------------
# quotaItemsHtml：活动项在前，已用完沉底且默认隐藏
# ---------------------------------------------------------------------------

def test_spent_items_hidden_by_default():
    """默认只铺没消耗完的：已用完的区块带 ``hidden``，活动项照常渲染。"""
    items = [_item("签到奖励", 0.0, 200, 200),
             _item("会员 Pro 连续包月", 0.0, 4000, 4000),
             _item("每月登录赠送", 500.0, 500)]
    out = _run("""
const html = quotaItemsHtml(%s, 'trae');
console.log(JSON.stringify({
  hidden: /class="qspent" hidden/.test(html),
  hasActive: html.includes('每月登录赠送'),
  spentBlock: html.includes('已用完 2 项'),
  activeBeforeSpent: html.indexOf('每月登录赠送') < html.indexOf('已用完 2 项'),
}));
""" % _js(items))
    assert _last(out) == {"hidden": True, "hasActive": True,
                          "spentBlock": True, "activeBeforeSpent": True}, out


def test_expanded_shows_spent_at_bottom():
    """展开后已用完的可见，且排在活动项**之后**——它们是历史，不是当前状态。"""
    items = [_item("签到奖励", 0.0, 200, 200), _item("每月登录赠送", 500.0, 500)]
    out = _run("""
QUOTA_FOLD.open['trae'] = true;
const html = quotaItemsHtml(%s, 'trae');
console.log(JSON.stringify({
  hidden: /class="qspent" hidden/.test(html),
  order: html.indexOf('每月登录赠送') < html.indexOf('签到奖励'),
}));
""" % _js(items))
    assert _last(out) == {"hidden": False, "order": True}, out


def test_all_spent_group_gets_placeholder():
    """一条都不剩时给占位文案——否则收起状态下整组看着是空的，像加载失败。"""
    out = _run("""
const html = quotaItemsHtml(%s, 'trae');
console.log(JSON.stringify({empty: html.includes('权益已全部用完')}));
""" % _js([_item("签到奖励", 0.0, 200, 200)]))
    assert _last(out) == {"empty": True}, out


def test_head_only_item_not_listed_but_kept_for_headline():
    """head_only（Trae「总额度」）只供标题行数字，明细列表不单列。

    总额度是各权益包的合计，再有自己一条带进度条的明细就是重复
    （用户 2026-10-04 反馈）。明细里不该出现它，但标题行仍要用它的数字——
    这里只锁「明细不渲染 + 不参与折叠计数」，标题行口径见 test_quota_headline_ui。
    """
    items = [dict(_item("总额度", 4000.0, 9500), head_only=True),
             _item("会员 Pro 连续包月", 4000.0, 4000.0),
             _item("签到奖励", 0.0, 200.0, 200.0)]
    out = _run("""
const html = quotaItemsHtml(%s, 'trae');
console.log(JSON.stringify({
  hasTotal: html.includes('总额度'),
  hasPack: html.includes('会员 Pro 连续包月'),
  spentCount: (html.match(/已用完 (\\d+) 项/) || [])[1],
  total: (html.match(/data-total="(\\d+)"/) || [])[1],
}));
""" % _js(items))
    assert _last(out) == {"hasTotal": False, "hasPack": True,
                          "spentCount": "1", "total": "2"}, out


def test_only_head_only_items_renders_nothing():
    """整组只有 head_only 条（不该发生，但空 render 好过渲染个空壳）。"""
    out = _run("""
console.log(JSON.stringify({html: quotaItemsHtml(%s, 'x')}));
""" % _js([dict(_item("总额度", 4000.0, 9500), head_only=True)]))
    assert _last(out) == {"html": ""}, out


def test_unknown_items_stay_visible_not_folded():
    """端到端守住「未知不折叠」：说明条留在可见区、不进已用完区块。"""
    items = [{"label": "PAT 额度网关不可达", "remaining": "10/10 个账号查询失败",
              "total": None, "used": None, "percent": None, "reset_ts": None,
              "expire_ts": None, "unit": None}]
    out = _run("""
const html = quotaItemsHtml(%s, 'traepat');
console.log(JSON.stringify({
  visible: html.includes('查询失败'),
  noSpentBlock: !html.includes('qspent'),
}));
""" % _js(items))
    assert _last(out) == {"visible": True, "noSpentBlock": True}, out


def test_fold_state_is_keyed_per_group():
    """展开态按组各记一份：展开 trae 不该把 qoder 也撑开。"""
    out = _run("""
QUOTA_FOLD.open['trae'] = true;
const a = quotaItemsHtml(%s, 'trae');
const b = quotaItemsHtml(%s, 'qoder');
console.log(JSON.stringify({
  traeOpen: !/class="qspent" hidden/.test(a),
  qoderClosed: /class="qspent" hidden/.test(b),
}));
""" % (_js([_item("A", 0.0, 200, 200)]), _js([_item("B", 0.0, 200, 200)])))
    assert _last(out) == {"traeOpen": True, "qoderClosed": True}, out


def test_fold_button_follows_body_in_markup():
    """按钮必须是 ``.qbody`` 的**紧邻下一个兄弟**。

    ``syncQuotaFold`` 靠 ``box.nextElementSibling`` 找按钮，中间插任何元素
    （比如以后有人加个说明行）都会让它静默失效——按钮永远不显示、也不报错。
    """
    out = _run("""
const html = quotaItemsHtml(%s, 'trae');
console.log(JSON.stringify({
  adjacent: /<\\/div><button class="qmore"/.test(html),
}));
""" % _js([_item("签到奖励", 0.0, 200, 200)]))
    assert _last(out) == {"adjacent": True}, out


def test_fold_button_is_the_only_button():
    """整组只有**一枚**按钮：主钮。不做第二枚浮钮。

    2026-10-31 曾加过一枚视口浮钮（绝对定位，想接住被 ``overflow-y:auto``
    推出滚动视口的主钮），它和主钮同文案、同状态。连出三次同一类事故——收起
    态两枚「展开」(2026-11-01 首图) → 浮钮包含块退化铺成整页通栏(第二图) →
    展开态两枚「收起」(2026-11-01 第三图)。为了根除，浮钮整个去掉：独一的
    按钮不可能再出现「两枚」。这里盯住数量恒为 1、属性拼得完整、带 data-qfold。
    """
    out = _run("""
const html = quotaItemsHtml(%s, 'mimo');
const btns = html.match(/<button[^>]*>/g) || [];
console.log(JSON.stringify({
  n: btns.length,
  allHaveKey: btns.every(b => /data-qfold="mimo"/.test(b)),
  clean: btns.every(b => !/undefined|=""/.test(b)),
  handlers: btns.every(b => b.includes('onclick="quotaFoldToggle(this)"')),
}));
""" % _js([_item("周窗口", 80.0, 100), _item("5 小时窗口", 0.0, 100)]))
    assert _last(out) == {"n": 1, "allHaveKey": True,
                          "clean": True, "handlers": True}, out


def test_quota_fold_has_no_float_artifacts():
    """折叠逻辑里不能再留 qfold-float 的蛛丝马迹（按钮/查找/校准全清）。

    去掉浮钮时最容易漏掉的是 syncQuotaFold 里那段「按兄弟扫浮钮」——留着
    它不报错、也找不到浮钮，白算一遍还占着一条「浮钮存在过」的暗线。这里
    直接锁死源码里不再出现 qfold-float / mkFloat 依赖。
    """
    text = BENEFITS_JS.read_text(encoding="utf-8")
    assert "qfold-float" not in text, "benefits_quota.js 还留着 qfold-float"
    style = (STATIC / "style.css").read_text(encoding="utf-8")
    assert "qfold-float" not in style, "style.css 还留着 .qfold-float 规则"


# ---------------------------------------------------------------------------
# syncQuotaFold：按实际高度校准
# ---------------------------------------------------------------------------

def test_sync_hides_button_when_nothing_to_show():
    """内容没超高、底下也没有已用完的 → 按钮藏起来。

    留着的话是个点了没有任何变化的假按钮——用户点了会以为界面坏了。
    """
    out = _run("""
mkBox('trae', 120, 0);
syncQuotaFold();
const box = __boxesOf('trae')[0];
console.log(JSON.stringify({hidden: box.nextElementSibling.hidden,
                            clipped: box._cls.has('clipped')}));
""")
    assert _last(out) == {"hidden": True, "clipped": False}, out


def test_sync_clips_and_labels_when_over_limit():
    """超高就裁，按钮文案要写清下面还压着多少条。"""
    out = _run("""
mkBox('trae', 900, 12);
syncQuotaFold();
const box = __boxesOf('trae')[0];
console.log(JSON.stringify({
  clipped: box._cls.has('clipped'), hidden: box.nextElementSibling.hidden,
  text: box.nextElementSibling.textContent, spentHidden: box._spent.hidden,
}));
""")
    assert _last(out) == {"clipped": True, "hidden": False,
                          "text": "展开全部 15 项 ▾", "spentHidden": True}, out


def test_sync_offers_expand_when_only_spent_items_remain():
    """没超高、但底下压着已用完的 → 仍要给按钮，文案点明是「已用完」。

    全用完的通道（trae 那种 12 条签到包全花光）就靠这个入口，否则用户看不到
    它们，会以为额度凭空消失了。
    """
    out = _run("""
mkBox('trae', 100, 12, 0);   // act=0：一条都没剩，全压在已用完里
syncQuotaFold();
const box = __boxesOf('trae')[0];
console.log(JSON.stringify({clipped: box._cls.has('clipped'),
                            hidden: box.nextElementSibling.hidden,
                            text: box.nextElementSibling.textContent}));
""")
    assert _last(out) == {"clipped": False, "hidden": False,
                          "text": "展开 12 项已用完 ▾"}, out


def test_toggle_reveals_spent_and_offers_collapse():
    """点一下：已用完的显示出来、不再裁切，按钮变「收起」；再点一下收回。"""
    out = _run("""
const {box, btn} = mkBox('trae', 900, 12);
syncQuotaFold();
quotaFoldToggle(btn);
const opened = {spentShown: !box._spent.hidden, clipped: box._cls.has('clipped'),
                text: btn.textContent, hidden: btn.hidden};
quotaFoldToggle(btn);
const closed = {spentShown: !box._spent.hidden, clipped: box._cls.has('clipped'),
                text: btn.textContent};
console.log(JSON.stringify({opened, closed}));
""")
    assert _last(out) == {
        "opened": {"spentShown": True, "clipped": False,
                   "text": "收起 ▴", "hidden": False},
        "closed": {"spentShown": False, "clipped": True, "text": "展开全部 15 项 ▾"},
    }, out


def test_open_state_survives_rerender():
    """整页每 30s 重建一次 innerHTML，展开态得活下来。

    状态若挂在 DOM 元素上（比如读 box.classList），下一次轮询重建后就丢了
    ——用户刚点开，30 秒后自己收回去。所以存 QUOTA_FOLD。
    """
    out = _run("""
const first = mkBox('trae', 900, 12);
syncQuotaFold();
quotaFoldToggle(first.btn);              // 用户点开
globalThis.__boxes = [];                 // 模拟轮询整页重建：旧元素全丢
const second = mkBox('trae', 900, 12);   // 新元素，滚动高度同前
syncQuotaFold();
console.log(JSON.stringify({
  stillOpen: !second.box._spent.hidden,
  notClipped: !second.box._cls.has('clipped'),
  text: second.btn.textContent,
}));
""")
    assert _last(out) == {"stillOpen": True, "notClipped": True,
                          "text": "收起 ▴"}, out


def test_sync_tolerates_borderline_height():
    """卡在边界上（略高于上限）不裁。

    ``scrollHeight`` 受 ``overflow:hidden`` 影响会多算首尾两条的外边距
    （headless Chrome 实测差 18px），所以判定留 1px 容差：正好等于上限、
    或刚超一两像素时不该裁——那种高度裁掉也只是把最后一条切一半。
    """
    out = _run("""
console.log(JSON.stringify([
  (mkBox('a', 208, 0), syncQuotaFold(), __boxesOf('a')[0]._cls.has('clipped')),
  (mkBox('b', 209, 0), syncQuotaFold(), __boxesOf('b')[0]._cls.has('clipped')),
  (mkBox('c', 260, 0), syncQuotaFold(), __boxesOf('c')[0]._cls.has('clipped')),
]));
""")
    assert _last(out) == [False, False, True], out


def test_sync_pat_five_items_trailing_margin_is_not_clipped():
    """Trae PAT 每组恰好 5 条日包：内容全可见时不能因尾边距误裁、多给展开钮。

    真机实测（1440 宽，.pat-quota-grid 两列）：每条 31px、条间 9px，最后一条
    边框底边 201.9px，裁剪线 208px；但 scrollHeight=211（多出的 3px 是最后
    一条的下边距）。旧判定 ``211 > 209`` 误判 clipped，按钮「展开全部 5 项」
    纯多余（用户 2026-12-16 报障：本来就只有 5 项，为啥还要展开）。
    """
    out = _run("""
// 真机几何：scrollHeight 含尾边距 211，最后一条内容底边 201.9
mkBox('pat:PAT #1', 211, 0, 5, 201.9);
syncQuotaFold();
const box = __boxesOf('pat:PAT #1')[0];
console.log(JSON.stringify({
  clipped: box._cls.has('clipped'),
  hidden: box.nextElementSibling.hidden,
  text: box.nextElementSibling.textContent,
}));
""")
    assert _last(out) == {"clipped": False, "hidden": True,
                          "text": "展开全部 5 项 ▾"}, out


def test_sync_content_bottom_beyond_limit_still_clips():
    """内容底边真的越过裁剪线时，即便 scrollHeight 口径不同也照常裁+给按钮。"""
    out = _run("""
mkBox('trae', 413, 0, 10, 403.8);   // 10 条真实超高（真机 trae:Trae #3）
syncQuotaFold();
const box = __boxesOf('trae')[0];
console.log(JSON.stringify({clipped: box._cls.has('clipped'),
                           hidden: box.nextElementSibling.hidden}));
""")
    assert _last(out) == {"clipped": True, "hidden": False}, out


def test_sync_reads_limit_from_css_variable():
    """上限只写在 CSS 变量里、由 JS 读它。两边各写一个 208，改了 CSS 忘了 JS
    就会出现「已经裁了但按钮不露」的死角。这里换掉变量值验证真的读了。"""
    out = _run("""
globalThis.getComputedStyle = () => ({getPropertyValue: () => '500px'});
mkBox('trae', 400, 0);   // 400 < 500 → 不该裁
syncQuotaFold();
const box = __boxesOf('trae')[0];
console.log(JSON.stringify({clipped: box._cls.has('clipped'),
                            hidden: box.nextElementSibling.hidden}));
""")
    assert _last(out) == {"clipped": False, "hidden": True}, out


# ---------------------------------------------------------------------------
# 接线：三处渲染都得用上，不能只有 trae 变好看
# ---------------------------------------------------------------------------

def test_all_three_panels_use_the_fold_helper():
    """主列表及各专属额度面板（含 Trae 海外版）都要走 quotaItemsHtml。

    只改主列表的话，PAT 和 antigravity 还是老样子——用户看到的仍是「其它通道
    没变」，等于没修。kimi/qoder/trae 面板（复用 antigravity 的分组结构）也要跟上。"""
    text = BENEFITS_CORE_JS.read_text(encoding="utf-8")
    assert "quotaItemsHtml(q.items || [], p.id)" in text, "主额度列表没接上折叠"
    # 面板段分布在拆出去的文件（pat/ag/kimi/qoder/trae/codebuddy）——trae 面板
    # 2026-10-06 加回（额度挪到底部专属面板，用户反馈「额度面板看不到」）；
    # codebuddy 面板同期随多账号改造加入。
    panels = "".join(p.read_text(encoding="utf-8") for p in PANELS_JS)
    calls = re.findall(r"quotaItemsHtml\(its, '(\w+):' \+ grp\)", panels)
    assert sorted(calls) == ["ag", "codebuddy", "codebuddyintl", "codex", "kimi", "kiro", "pat", "qoder", "qoderintl", "trae", "traeintl"], f"各面板没接上折叠: {calls}"


def test_render_benefits_syncs_after_rebuild():
    """重建完要调一次校准——不调的话 clipped / 按钮状态永远停在初始值。"""
    text = BENEFITS_CORE_JS.read_text(encoding="utf-8")
    body = text[text.index("function renderBenefits(opts)"):]
    body = body[:body.index("\n}\n")]
    assert "syncQuotaFold()" in body, "renderBenefits 没调 syncQuotaFold"


def test_dumate_self_rerender_recalibrates_fold():
    """DuMate 面板重渲自己后必须补一次 syncQuotaFold。

    它有一条别处没有的 status 驱动自重建：``loadDumateStatus`` 拉到本机就绪态
    **变化**后会在 await 回调里再调一次 ``renderDumatePanel()`` 换整块 DOM
    （圆点/版本/已登录）。renderBenefits 末尾那次 syncQuotaFold 早已跑完、看不到
    这次重渲后的高度，而这条路径又不经 ``acctLoad``（那里尾部有校准）——于是
    重渲出来的 .qbody 停在模板原样：未裁切、按钮 hidden。Dumate 明细 31 条
    （29 条有余额）全铺开且没有「收起」按钮（用户 2026-11-01 报障）。

    断言 **重渲调用之后** 紧跟着一次校准；只查「文件里有 syncQuotaFold」不够
    ——acctLoad 那条路径已经贡献了调用，漏的正是这条。
    """
    src = DUMATE_JS.read_text(encoding="utf-8")
    body = src[src.index("async function loadDumateStatus()"):]
    call = body.index("renderDumatePanel();")
    after = body[call:call + 800]
    assert "syncQuotaFold()" in after, \
        "DuMate status 驱动重渲后没补 syncQuotaFold——重渲出的 .qbody 不会裁切、按钮不露"


# ---------------------------------------------------------------------------
# unit=currency：预付费余额（DeepSeek 官方）
# ---------------------------------------------------------------------------

def test_currency_balance_renders_as_amount_not_water_level():
    """预付费余额要显示成「多少钱可用」，不能套「剩 X · 已用未知」。

    DeepSeek 官方是按 token 从**钱包**扣费的，/user/balance 只回「还能花多少
    钱」——没有总量分母。掉进通用分支会渲染成「剩 34.92 · 已用未知」，读起来
    像少了一个分母；用户会以为额度统计坏了。单独一条分支明确写「可用」。
    """
    out = _run("""
console.log(JSON.stringify(quotaItemHtml(
  {label: '账户余额 (CNY)', remaining: 34.92, unit: 'currency'})));
""")
    html = _last(out)
    assert "34.92" in html, html
    assert "可用" in html, f"余额没渲染成「可用」: {html}"
    assert "已用未知" not in html, f"余额不该套用量未知文案: {html}"
    assert "qbar" not in html, "没有分母就不该画水位进度条"


def test_currency_without_amount_falls_back_to_notice_text():
    """上游没给数字时走说明条（字符串 remaining），不能当 0 渲染。"""
    out = _run("""
console.log(JSON.stringify(quotaItemHtml(
  {label: '账户余额 (USD)', remaining: '余额未知（USD）', unit: 'currency'})));
""")
    html = _last(out)
    assert "余额未知（USD）" in html, html
    assert "可用" not in html, f"说明条不该被当成数字渲染: {html}"


def test_currency_balance_is_not_treated_as_spent():
    """余额是活动条目，不能被折叠进「已用完」——0.00 余额才是用完。"""
    out = _run("""
console.log(JSON.stringify([
  quotaSpent({remaining: 34.92, unit: 'currency'}),
  quotaSpent({remaining: 0, unit: 'currency'}),
]));
""")
    assert _last(out) == [False, True]


# ---------------------------------------------------------------------------
# provider 级默认折叠：未知不等于 0；两层折叠状态不能串
# ---------------------------------------------------------------------------

def test_provider_exhaustion_requires_every_item_to_be_measured_zero():
    out = _run("""
console.log(JSON.stringify([
  quotaProviderExhausted([]),
  quotaProviderExhausted([{remaining: 0}, {remaining: '0'}]),
  quotaProviderExhausted([{remaining: 0}, {used: 100, total: 100}]),
  quotaProviderExhausted([{remaining: 0}, {remaining: 1}]),
  quotaProviderExhausted([{remaining: 0}, {remaining: null}]),
  quotaProviderExhausted([{unit: 'percent', percent: 100}]),
  quotaProviderExhausted([{unit: 'percent', percent: 99}]),
  quotaProviderExhausted([{head_only: true, remaining: 0}]),
]));
""")
    # 越过 0 就展开；没有可量化的剩余（空数组、全是说明条）也算「没额度」收起
    assert _last(out) == [True, True, True, False, True, True, False, True], out


def test_provider_notice_cards_fold_but_partial_success_stays_open():
    r = _last(_run("""
console.log(JSON.stringify({
  unknown: quotaProviderExhausted([{remaining: '余额未知'}]),
  failed: quotaProviderExhausted([{remaining: 0, query_failed: true}]),
  unreachable: quotaProviderExhausted([{remaining: 0, unreachable: true}]),
  freeEmpty: quotaProviderExhausted([{remaining: 0, query_empty: true}]),
  resetOnly: quotaProviderExhausted([{remaining: 0, unit: 'reset_credit'}]),
  nullUsed: quotaProviderExhausted([{remaining: 0, used: null, total: null}]),
  // 真实 Codex / Antigravity 形状：used/total 为 null 但有正数 remaining/percent，
  // 必须算「有剩余额度」（不能被 used: null 一杆子打成 null 导致整卡挂红标收起）。
  codexActive: quotaProviderExhausted([
    {unit: 'reset_credit', used: null, total: null, remaining: null, percent: null},
    {label: 'a@x.y', unit: 'percent', percent: 9.0, used: null, total: null, remaining: 91.0},
  ]),
  percentOnlyActive: quotaProviderExhausted([
    {label: 'a@x.y', unit: 'percent', percent: 9.0, used: null, total: null, remaining: null},
  ]),
  numericRemainingWithNullTotal: quotaRemaining({remaining: 386, used: null, total: null}),
  emptyRemainingWithPercent: quotaRemaining({remaining: '', unit: 'percent', percent: 9}),
  nonNumericRemaining: quotaRemaining({remaining: '余额未知'}),
  // 说明条 + 一条有余额：这组卡是画得出来的，不能整块折掉
  partial: quotaProviderExhausted([{remaining: 0, query_failed: true}, {remaining: 5}]),
}));
"""))
    # 查不到 = 没有额度可看 → 收起（用户 2026-11-02：没额度的卡不该大敞着）
    assert r["unknown"] and r["failed"] and r["unreachable"] and r["freeEmpty"], r
    # 只有重置券的通道同样收起；带 used=null 的零剩余仍是零
    assert r["resetOnly"] is True and r["nullUsed"] is True, r
    assert r["codexActive"] is False and r["percentOnlyActive"] is False, r
    assert r["numericRemainingWithNullTotal"] == 386, r
    assert r["emptyRemainingWithPercent"] == 91, r
    assert r["nonNumericRemaining"] is None, r
    # 但「部分失败 + 部分有余额」必须保持展开：失败那组是用户要看的信息
    assert r["partial"] is False, r


def test_provider_fold_defaults_manual_override_and_persistence():
    """未记忆时按余额决定默认态（有余额展开、无余额收起）；任何通道都带开关且记入 localStorage，刷新后恢复。"""
    out = _run("""
const store = {};
globalThis.localStorage = {
  getItem: k => Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null,
  setItem: (k, v) => { store[k] = String(v); },
};
const body = {hidden: false};
globalThis.__providerBodies = {'provider-quota-trae': body, 'provider-quota-qoder': {hidden: false}};
const mkBtn = (key, expanded) => {
  const attrs = {'aria-expanded': String(expanded), 'aria-controls': 'provider-quota-' + key};
  return {
    dataset: {providerFold: key},
    getAttribute: n => attrs[n] ?? null,
    setAttribute: (n, v) => { attrs[n] = String(v); },
    title: '', textContent: '',
  };
};

// 1. 耗尽通道默认收起；有余额通道默认展开，且同样带折叠按钮
const firstTrae = quotaProviderFold([{remaining: 0}], 'trae');
const firstQoder = quotaProviderFold([{remaining: 10}], 'qoder');

// 2. 手动展开耗尽通道、手动收起有余额通道 → 立即写入 localStorage
quotaProviderToggle(mkBtn('trae', false));
quotaProviderToggle(mkBtn('qoder', true));
const saved = JSON.parse(store['bp-quota-fold']);

// 3. 哪怕额度随后变化（trae 来新额度、或继续耗尽），用户手动偏好仍保持
const traeOpen = quotaProviderFold([{remaining: 0}], 'trae').bodyStart;
const qoderCollapsedEvenWithQuota = quotaProviderFold([{remaining: 10}], 'qoder').bodyStart;

// 4. 模拟刷新页面：清空内存 PROVIDER_QUOTA_FOLD，只留 localStorage 重新加载
PROVIDER_QUOTA_FOLD.open = {};
PROVIDER_QUOTA_FOLD._loaded = false;
const afterReloadTrae = quotaProviderFold([{remaining: 0}], 'trae');
const afterReloadQoder = quotaProviderFold([{remaining: 10}], 'qoder');

console.log(JSON.stringify({
  traeInitHidden: firstTrae.bodyStart.includes(' hidden'),
  traeBadge: firstTrae.badge.includes('无剩余额度'),
  qoderInitHidden: firstQoder.bodyStart.includes(' hidden'),
  qoderHasToggle: firstQoder.toggle.includes('provider-quota-toggle'),
  saved,
  traeOpenHidden: traeOpen.includes(' hidden'),
  qoderCollapsedHidden: qoderCollapsedEvenWithQuota.includes(' hidden'),
  reloadTraeHidden: afterReloadTrae.bodyStart.includes(' hidden'),
  reloadQoderHidden: afterReloadQoder.bodyStart.includes(' hidden'),
  reloadQoderToggleCollapsed: afterReloadQoder.toggle.includes('aria-expanded="false"')
    && afterReloadQoder.toggle.includes('<span class="chev" aria-hidden="true">▾</span>'),
}));
""")
    r = _last(out)
    assert r["traeInitHidden"] is True and r["traeBadge"] is True
    assert r["qoderInitHidden"] is False and r["qoderHasToggle"] is True
    assert r["saved"] == {"trae": True, "qoder": False}
    assert r["traeOpenHidden"] is False
    assert r["qoderCollapsedHidden"] is True
    assert r["reloadTraeHidden"] is False
    assert r["reloadQoderHidden"] is True
    assert r["reloadQoderToggleCollapsed"] is True


def test_provider_fold_corrupt_storage_falls_back_gracefully():
    """localStorage 损坏或含非法值时不崩溃，回退到默认规则。"""
    out = _run("""
globalThis.localStorage = {
  getItem: () => '{bad json',
  setItem: () => {},
};
const f = quotaProviderFold([{remaining: 5}], 'kimi');
PROVIDER_QUOTA_FOLD._loaded = false;
globalThis.localStorage = {
  getItem: () => JSON.stringify({kimi: 'not-bool', codex: false}),
  setItem: () => {},
};
const kimiF = quotaProviderFold([{remaining: 5}], 'kimi');
const codexF = quotaProviderFold([{remaining: 5}], 'codex');
console.log(JSON.stringify({
  corruptOpen: !f.bodyStart.includes(' hidden'),
  kimiOpen: !kimiF.bodyStart.includes(' hidden'),
  codexCollapsed: codexF.bodyStart.includes(' hidden'),
}));
""")
    r = _last(out)
    assert r["corruptOpen"] is True
    assert r["kimiOpen"] is True
    assert r["codexCollapsed"] is True


def test_provider_fold_markup_uses_stable_escaped_id_not_item_fold():
    out = _run("""
const f = quotaProviderFold([{remaining: 0}], 'traeintl');
console.log(JSON.stringify({html: f.toggle + f.bodyStart + f.bodyEnd,
  itemStateIndependent: Object.keys(QUOTA_FOLD.open).length === 0}));
""")
    r = _last(out)
    assert 'aria-controls="provider-quota-traeintl"' in r["html"]
    assert 'id="provider-quota-traeintl"' in r["html"]
    assert "data-qfold" not in r["html"] and "qbody" not in r["html"]
    assert r["itemStateIndependent"] is True


def test_every_provider_panel_uses_outer_fold_helper():
    core = BENEFITS_CORE_JS.read_text(encoding="utf-8")
    # 通用额度卡也走外层折叠；「一条明细都没有」时传 'empty' 让它收起（空态不占屏）
    assert "quotaProviderFold(" in core and ", p.id)" in core
    panels = "".join(p.read_text(encoding="utf-8") for p in PANELS_JS)
    expected = {"traepat", "antigravity", "qoder", "qoderintl", "trae", "traeintl",
                "codebuddy", "codebuddyintl", "kimi", "codex", "dumate", "kiro"}
    # 第一个参数可能是「有卡才给 items、没卡给 'empty'」的条件式，[^)] 配平不了，
    # 这里只认「最后一个参数是通道 id」这一要点，不深究前面的表达式。
    calls = set(re.findall(r"quotaProviderFold\([^;\n]+?, '(\w+)'\)", panels))
    assert calls == expected, f"专属通道外层折叠接线不全: {calls}"


def test_log_refresh_lives_inside_log_page_not_topbar():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    topbar = html[html.index('<div class="topbar">'):html.index('</div>\n\n<!-- 设置文件')]
    log = html[html.index('<section class="page" id="page-log">'):html.index('<section class="page" id="page-models">')]
    assert "global-refresh" not in topbar
    assert log.count('id="global-refresh"') == 1
    assert 'onclick="loadAll(true)"' in log
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "右上角" not in app
    assert "请求日志" in app and "↻ 刷新" in app


def test_provider_toggle_open_recalculates_inner_quota_fold():
    """默认收起的面板初次展开时，需重跑 syncQuotaFold() 校准内部 .qbody 高度与按钮。"""
    out = _run("""
const {box, btn} = mkBox('trae:acct1', 0, 0, 12);
const bodyEl = {
  hidden: true,
  // 模拟浏览器：父元素 hidden=true 时 scrollHeight=0，展开后变成真实高度 460
  set hiddenVal(v) {},
};
let isHidden = true;
Object.defineProperty(bodyEl, 'hidden', {
  get() { return isHidden; },
  set(v) { isHidden = v; box.scrollHeight = v ? 0 : 460; },
});
globalThis.__providerBodies = {'provider-quota-trae': bodyEl};
// 初次渲染时面板默认收起，syncQuotaFold 量到 0 → 按钮隐藏
syncQuotaFold();
const hiddenBefore = btn.hidden;
const toggleBtn = {
  dataset: {providerFold: 'trae'},
  getAttribute: n => n === 'aria-expanded' ? 'false' : 'provider-quota-trae',
  setAttribute() {}, title: '', textContent: '',
};
quotaProviderToggle(toggleBtn);
console.log(JSON.stringify({
  hiddenBefore,
  clippedAfter: box.classList.contains('clipped'),
  btnShownAfter: btn.hidden === false,
  btnTextAfter: btn.textContent,
}));
""")
    r = _last(out)
    assert r["hiddenBefore"] is True
    assert r["clippedAfter"] is True
    assert r["btnShownAfter"] is True
    assert r["btnTextAfter"] == "展开全部 12 项 ▾"


def test_provider_set_all_expands_and_collapses_every_rendered_channel():
    """标题行「全部展开 / 全部折叠」：把所有已渲染通道的外层折叠一次改齐并记忆。

    包括从没单独点过的通道（耗尽默认收起 / 有余额默认展开都要被覆盖）。
    """
    out = _run("""
const store = {};
globalThis.localStorage = {
  getItem: k => Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null,
  setItem: (k, v) => { store[k] = String(v); },
};
const mkBtn = (key, expanded) => {
  const attrs = {'aria-expanded': String(expanded), 'aria-controls': 'provider-quota-' + key};
  return {
    dataset: {providerFold: key},
    getAttribute: n => attrs[n] ?? null,
    setAttribute: (n, v) => { attrs[n] = String(v); },
    title: '', textContent: '',
    attrs,
  };
};
const bodies = {};
const btns = [];
for (const [key, expanded] of [['trae', false], ['qoder', true], ['kimi', true]]) {
  bodies['provider-quota-' + key] = {hidden: !expanded};
  btns.push(mkBtn(key, expanded));
}
globalThis.__providerBodies = bodies;
const origQsa = globalThis.document.querySelectorAll;
globalThis.document.querySelectorAll = sel =>
  sel === '.provider-quota-toggle[data-provider-fold]' ? btns : origQsa(sel);

// 有余额通道 qoder 先手动收起 → 只有它有偏好；trae（耗尽）默认收起、kimi 默认展开
quotaProviderToggle(mkBtn('qoder', true));

// 全部展开：三个通道都写 true，body 都显示，按钮都变「收起 ▴」
quotaProviderSetAll(false);
const afterExpand = JSON.parse(store['bp-quota-fold']);
const expandedState = btns.map(b => [b.attrs['aria-expanded'], b.textContent, b.title,
  bodies['provider-quota-' + b.dataset.providerFold].hidden]);

// 全部折叠：都写 false，body 全 hidden
quotaProviderSetAll(true);
const afterCollapse = JSON.parse(store['bp-quota-fold']);
const collapsedState = btns.map(b => [b.attrs['aria-expanded'], b.textContent, b.title,
  bodies['provider-quota-' + b.dataset.providerFold].hidden]);

// 刷新后默认规则不再起作用（每个通道都有显式偏好）
PROVIDER_QUOTA_FOLD.open = {};
PROVIDER_QUOTA_FOLD._loaded = false;
const reloadTrae = quotaProviderFold([{remaining: 0}], 'trae');
const reloadKimi = quotaProviderFold([{remaining: 10}], 'kimi');

console.log(JSON.stringify({afterExpand, expandedState, afterCollapse, collapsedState,
  reloadTraeHidden: reloadTrae.bodyStart.includes(' hidden'),
  reloadKimiHidden: reloadKimi.bodyStart.includes(' hidden')}));
""")
    r = _last(out)
    assert r["afterExpand"] == {"trae": True, "qoder": True, "kimi": True}
    assert r["expandedState"] == [
        ["true", "", "收起面板", False],
        ["true", "", "收起面板", False],
        ["true", "", "收起面板", False],
    ]
    assert r["afterCollapse"] == {"trae": False, "qoder": False, "kimi": False}
    assert r["collapsedState"] == [
        ["false", "", "展开面板", True],
        ["false", "", "展开面板", True],
        ["false", "", "展开面板", True],
    ]
    assert r["reloadTraeHidden"] is True
    assert r["reloadKimiHidden"] is True


def test_provider_set_all_expand_recalculates_inner_quota_fold():
    """全部展开后，原本隐藏面板里的 .qbody 也要重算裁剪与「展开全部」按钮。"""
    out = _run("""
const store = {};
globalThis.localStorage = {
  getItem: k => Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null,
  setItem: (k, v) => { store[k] = String(v); },
};
const {box, btn} = mkBox('trae:acct1', 0, 0, 12);
const bodyEl = {hidden: true};
Object.defineProperty(bodyEl, 'hidden', {
  get() { return this._h; },
  set(v) { this._h = v; box.scrollHeight = v ? 0 : 460; },
});
globalThis.__providerBodies = {'provider-quota-trae': bodyEl};
const attrs = {'aria-expanded': 'false', 'aria-controls': 'provider-quota-trae'};
const toggleBtn = {
  dataset: {providerFold: 'trae'},
  getAttribute: n => attrs[n] ?? null,
  setAttribute: (n, v) => { attrs[n] = String(v); },
  title: '', textContent: '',
};
const origQsa = globalThis.document.querySelectorAll;
globalThis.document.querySelectorAll = sel =>
  sel === '.provider-quota-toggle[data-provider-fold]' ? [toggleBtn] : origQsa(sel);
quotaProviderSetAll(false);
console.log(JSON.stringify({
  clipped: box.classList.contains('clipped'),
  btnShown: btn.hidden === false,
  btnText: btn.textContent,
}));
""")
    r = _last(out)
    assert r["clipped"] is True
    assert r["btnShown"] is True
    assert r["btnText"] == "展开全部 12 项 ▾"


def test_quota_header_has_expand_all_and_collapse_all_buttons():
    """额度页标题行挂上「全部展开 / 全部折叠」，按模型页同一套排法。"""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    quota = html[html.index('id="page-benefits"'):]
    assert quota.index('id="quota-expand"') < quota.index('id="quota-list"')
    assert quota.index('id="quota-collapse"') < quota.index('id="quota-list"')
    assert 'onclick="quotaProviderSetAll(false)">全部展开</button>' in quota
    assert 'onclick="quotaProviderSetAll(true)">全部折叠</button>' in quota
    head = quota[quota.index('class="sec-head'):quota.index('id="quota-list"')]
    # 标签改叫「账号/额度」，标题行副标题也跟着带上「本地账号管理」（2026-12 账号管理弹窗）
    assert '额度 <span class="sub">' in head and '本地账号管理 / 资源包 / 余额 / 到期' in head
    assert head.index('id="quota-expand"') < head.index('id="quota-collapse"')
    assert 'class="spacer"' in head
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert "#page-benefits > .expirybar + .sec-head { margin-top: 0; }" in css


def test_provider_set_all_selector_matches_fold_markup():
    """quotaProviderSetAll 的选中的按钮必须与 quotaProviderFold 渲染的标记对得上，
    否则真实 DOM 里一个都选不到（所有通道都用同一个 helper 出按钮）。"""
    js = BENEFITS_JS.read_text(encoding="utf-8")
    set_all = re.search(r"^function quotaProviderSetAll\(.*?\n\}\n", js, re.S | re.M).group(0)
    assert ".provider-quota-toggle[data-provider-fold]" in set_all
    assert 'class="provider-quota-toggle"' in js
    assert 'data-provider-fold="${esc(key)}"' in js
    # 小三角只是状态指示（非按钮）：aria-expanded 驱动样式旋转
    assert '<span class="chev" aria-hidden="true">▾</span>' in js
    # toggle 和 body 的 id 都由 aria-controls 关联，set_all 读的是同一个属性
    assert 'btn.getAttribute(\'aria-controls\')' in set_all
    assert 'aria-controls="${esc(id)}"' in js


def test_provider_header_click_toggles_and_ignores_interactive_children():
    """点标题行任意非交互区域折叠/展开；点到按钮/链接/输入/标签/带 onclick 的子元素
    放行给它们自己，不能顺带折起整块面板。"""
    out = _run("""
const store = {};
globalThis.localStorage = {
  getItem: k => Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null,
  setItem: (k, v) => { store[k] = String(v); },
};
const body = {hidden: false};
globalThis.__providerBodies = {'provider-quota-trae': body};
const attrs = {'aria-expanded': 'true', 'aria-controls': 'provider-quota-trae'};
const toggle = {
  dataset: {providerFold: 'trae'},
  getAttribute: n => attrs[n] ?? null,
  setAttribute: (n, v) => { attrs[n] = String(v); },
  title: '', textContent: '',
};
const head = {querySelector: sel => sel === '.provider-quota-toggle[data-provider-fold]' ? toggle : null};
const plain = {closest: () => null};
const button = {closest: sel => sel.includes('button') ? {} : null};
const link = {closest: sel => sel.includes('a,') ? {} : null};
const label = {closest: sel => sel.includes('label') ? {} : null};
const onclickChild = {closest: sel => sel.includes('[onclick]') ? {} : null};
const headItself = {closest: sel => head};
let prevented = 0;
const keyEv = (key, target = head) => ({key, target, preventDefault: () => { prevented += 1; }});

// 1. 普通区域（标题文字、空白等）→ 折叠
quotaProviderHeaderClick({target: plain}, head);
const afterPlain = [attrs['aria-expanded'], body.hidden, JSON.parse(store['bp-quota-fold']).trae];

// 2. 点到按钮 / 链接 / 标签 / 带 onclick 的子元素 → 不动
quotaProviderHeaderClick({target: button}, head);
quotaProviderHeaderClick({target: link}, head);
quotaProviderHeaderClick({target: label}, head);
quotaProviderHeaderClick({target: onclickChild}, head);
const afterIgnored = [attrs['aria-expanded'], body.hidden];

// 3. 点到标题行自身（closest 返回 head，不是 head 内部子元素）→ 展开
quotaProviderHeaderClick({target: headItself}, head);
const afterHead = [attrs['aria-expanded'], body.hidden, JSON.parse(store['bp-quota-fold']).trae];

// 4. 无 toggle / 无 target / 无 head 不崩溃
quotaProviderHeaderClick({target: plain}, {querySelector: () => null});
quotaProviderHeaderClick(null, head);
quotaProviderHeaderClick({target: plain}, null);

// 5. 键盘：标题行 role="button"，Enter / Space 等同点一下；其它键不动
quotaProviderHeaderKey(keyEv('Enter'), head);
const afterEnter = [attrs['aria-expanded'], body.hidden, prevented];
quotaProviderHeaderKey(keyEv(' '), head);
const afterSpace = [attrs['aria-expanded'], body.hidden, prevented];
quotaProviderHeaderKey(keyEv('a'), head);
quotaProviderHeaderKey(null, head);
const afterOther = [attrs['aria-expanded'], prevented];
// 6. 子控件靠原生默认动作激活，冒泡到标题行不能 preventDefault。
quotaProviderHeaderKey(keyEv('Enter', button), head);
quotaProviderHeaderKey(keyEv(' ', label), head);
const afterChildren = [attrs['aria-expanded'], prevented];
// 7. 没有小三角的标题行按 Enter 也不崩
const emptyHead = {querySelector: () => null};
quotaProviderHeaderKey(keyEv('Enter', emptyHead), emptyHead);
const afterNoToggle = [attrs['aria-expanded'], prevented];

console.log(JSON.stringify({afterPlain, afterIgnored, afterHead, afterEnter, afterSpace,
  afterOther, afterChildren, afterNoToggle}));
""")
    r = _last(out)
    assert r["afterPlain"] == ["false", True, False], r
    assert r["afterIgnored"] == ["false", True], r
    assert r["afterHead"] == ["true", False, True], r
    assert r["afterEnter"] == ["false", True, 1], r
    assert r["afterSpace"] == ["true", False, 2], r
    assert r["afterOther"] == ["true", 2], r
    assert r["afterChildren"] == ["true", 2], r
    assert r["afterNoToggle"] == ["true", 3], r


def test_provider_header_click_wired_to_every_foldable_header():
    """每个可折叠额度卡标题行都接上 quotaProviderHeaderClick，且小三角挪到最右。"""
    files = (
        "benefits_codearts.js", "benefits_comate.js", "benefits_copilot.js",
        "benefits_antigravity.js", "benefits_joycode.js", "benefits_kimi.js",
        "benefits_panels.js", "benefits_raccoon.js", "benefits_codebuddy.js",
        "benefits_codex.js", "benefits_kiro.js", "benefits_dumate.js",
        "benefits_inkstone.js", "benefits_qoder.js", "benefits_trae.js",
        "benefits.js",
    )
    for name in files:
        text = (STATIC / name).read_text(encoding="utf-8")
        toggles = text.count("${fold.toggle}")
        clicks = text.count('onclick="quotaProviderHeaderClick(event, this)"')
        keys = text.count('onkeydown="quotaProviderHeaderKey(event, this)"')
        assert toggles >= 1, f"{name}: 没找到折叠开关"
        assert toggles == clicks, f"{name}: {toggles} 个折叠开关 vs {clicks} 个标题行点击"
        assert toggles == keys, f"{name}: {toggles} 个折叠开关 vs {keys} 个标题行键盘处理"
        # 键盘可达：标题行 role="button" + tabindex="0"（和点击、键盘处理挂在同一个标签上）
        heads = text.count('role="button" tabindex="0" onclick="quotaProviderHeaderClick(event, this)"')
        assert toggles == heads, f"{name}: 标题行缺 role/tabindex：{heads}/{toggles}"
        # 小三角必须是标题行最后一个元素；允许它在图标子组内。
        at_end = re.findall(r"\$\{fold\.toggle\}(?:\s*</span>)*\s*</div>", text)
        assert len(at_end) == toggles, f"{name}: 小三角没有放到标题行最右"
        assert 'class="ghost provider-quota-toggle"' not in text
    # 非可折叠的 .pat-head（RunningHub）不接点击
    rh = (STATIC / "benefits_runninghub.js").read_text(encoding="utf-8")
    assert "quotaProviderHeaderClick" not in rh
    # 可折叠标题行才有手型与折叠旋转；复用全局 .chev 过渡
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert ".pat-head[onclick], .provider-quota-head[onclick] { cursor: pointer; user-select: none; }" in css
    assert ".pat-head[tabindex]:focus-visible" in css
    assert '.provider-quota-toggle[aria-expanded="false"] .chev { transform: rotate(-90deg); }' in css
