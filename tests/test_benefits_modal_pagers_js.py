"""三个官方明细弹窗共用同一套紧凑分页，且各自仍跳自己的回调。"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess

import pytest

_STATIC = pathlib.Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="需要 node")


def _run(script: str) -> dict:
    stub = r"""
const els = {};
globalThis.document = {getElementById: id => (els[id] ||= {innerHTML: '', textContent: '',
  classList: {add(){}, remove(){}, contains(){return false;}}}),
  querySelectorAll: () => [], body: {appendChild(){}}};
globalThis.esc = s => String(s);
globalThis.setModalFoot = html => { els['modal-foot'] = els['modal-foot'] || {innerHTML: ''};
  els['modal-foot'].innerHTML = html; };
globalThis.closeModal = () => {};
globalThis.api = async () => ({});
globalThis.toast = () => {};
"""
    sources = "\n".join(
        (_STATIC / name).read_text(encoding="utf-8")
        for name in (
            "usage_log_pager.js",
            "benefits_accounts.js",   # acctDisplayName：标题要按 id 查备注名
            "benefits_usage_logs.js",
            "benefits_loomy.js",
            "benefits_inkstone.js",
        )
    )
    full = stub + sources + "\n(async () => {\n" + script + "\n})().catch(e => { console.error(e); process.exit(1); });\n"
    proc = subprocess.run(["node", "-e", full], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr[-1500:]
    line = next(ln for ln in proc.stdout.splitlines() if ln.startswith("@@"))
    return json.loads(line[2:])


@pytest.mark.parametrize("state,pager,go", [
    ("UL", "_ulPager", "usageLogsGo"),
    ("LUL", "_loomyPager", "loomyUsageGo"),
    ("IUL", "_inkstonePager", "inkstoneLogsGo"),
])
def test_offset_pagers_share_compact_layout_and_keep_own_callback(state, pager, go):
    out = _run(f"""
{state} = {{provider: 'trae', page: 388, pageSize: 30, total: 11629}};
{pager}();
console.log('@@' + JSON.stringify({{foot: document.getElementById('modal-foot').innerHTML}}));
""")
    foot = out["foot"]
    assert 'class="log-pager"' in foot
    assert 'aria-label="上一页"' in foot and 'aria-label="下一页"' in foot
    assert f'onclick="{go}(1)"' in foot and f'onclick="{go}(388)"' in foot
    assert 'onclick="usageLogsGo' not in foot or go == "usageLogsGo"
    assert 'aria-current="page"' in foot
    assert "共 11629 条 · 第 388/388 页" in foot
    assert "下一页 ›" not in foot


def test_shared_pager_wraps_and_uses_minimum_click_size():
    css = (_STATIC / "style.css").read_text(encoding="utf-8")
    assert ".modal-foot { margin-top: 16px; display: flex; flex-wrap: wrap;" in css
    # 页码组整行不换行、用绝对定位居中；窄屏（<=520px）才退回自适应布局。
    assert ".log-pager-nav { display: flex; flex-wrap: nowrap;" in css
    assert "position: absolute; left: 50%; transform: translateX(-50%);" in css
    assert ".log-pager-nav button { min-width: 30px; min-height: 30px;" in css
    assert ".log-pager-summary { flex: 1 1 auto; min-width: 0;" in css


def test_pager_is_single_row_with_summary_left_nav_center_close_right():
    """底部只有一行：摘要 / 页码 / 按钮组。分成两行时页码独占一行、关闭另起一行，
    弹窗底空出一整条（用户截图反馈）。"""
    out = _run("""
UL = {provider: 'trae', page: 1, pageSize: 30, total: 900};
_ulPager();
const foot = document.getElementById('modal-foot').innerHTML;
console.log('@@' + JSON.stringify({foot}));
""")
    foot = out["foot"]
    # 页码组和按钮组必须在同一个 .log-pager-row 里
    row_start = foot.index('class="log-pager-row"')
    nav_at = foot.index('class="log-pager-nav"')
    tail_at = foot.index('class="log-pager-tail"')
    assert row_start < nav_at < tail_at
    # 只允许出现一次 log-pager-row
    assert foot.count('class="log-pager-row"') == 1


def test_detail_modals_offer_refresh_and_close_button_is_top_right_only():
    """明细弹窗要能就地刷新（停留久了数据会旧）；关闭只在右上角 ×，底部不再放。"""
    out = _run("""
UL = {provider: 'trae', page: 2, pageSize: 30, total: 900};
_ulPager();
const trae = document.getElementById('modal-foot').innerHTML;
LUL = {page: 1, pageSize: 30, total: 60};
_loomyPager();
const loomy = document.getElementById('modal-foot').innerHTML;
IUL = {page: 1, pageSize: 30, total: 60};
_inkstonePager();
const ink = document.getElementById('modal-foot').innerHTML;
console.log('@@' + JSON.stringify({trae, loomy, ink}));
""")
    # 每个通道都指向自己的 fetch，不能跨通道
    assert "usageLogsFetch()" in out["trae"]
    assert "loomyUsageFetch()" in out["loomy"]
    assert "inkstoneLogsFetch()" in out["ink"]
    for key in ("trae", "loomy", "ink"):
        assert 'class="ghost log-pager-refresh"' in out[key], key
        # 底部不再有「关闭」按钮（右上角 × 是唯一的关闭入口）
        assert "onclick=\"closeModal()\"" not in out[key], key


def test_modal_skeleton_has_top_right_close_and_empty_foot():
    html = (_STATIC / "index.html").read_text(encoding="utf-8")
    assert 'class="modal-x"' in html
    assert 'aria-label="关闭"' in html
    # 底部按钮槽默认是空的：关闭只留右上角一个入口
    assert '<div class="modal-foot" id="modal-foot"></div>' in html


def test_detail_dialogs_ignore_backdrop_click():
    """翻页类弹窗点遮罩不关：选文字/滚动时蹭到旁边空白就关掉，代价太大。"""
    src = (_STATIC / "app_run_test.js").read_text(encoding="utf-8")
    assert "modal-no-dismiss" in src
    # 关窗时必须把标记一起清掉，否则后续普通弹窗也点遮罩关不掉
    assert "remove('show', 'modal-no-dismiss')" in src
    for name in ("benefits_usage_logs.js", "benefits_inkstone.js", "benefits_loomy.js"):
        js = (_STATIC / name).read_text(encoding="utf-8")
        assert "modal-no-dismiss" in js, name


def test_run_test_modal_ignores_backdrop_click():
    """模型「测试」弹窗点遮罩不关：请求在飞（最长 120s），误碰一下关掉就丢结果。"""
    src = (_STATIC / "app_run_test.js").read_text(encoding="utf-8")
    # runTest 打开弹窗时必须带 modal-no-dismiss
    start = src.index("async function runTest(")
    body = src[start:src.index("try {", start)]
    assert "modal-no-dismiss" in body, "runTest 打开弹窗要带 modal-no-dismiss"
    # 仍然有显式关闭入口：× / Esc / 底部关闭按钮
    assert "closeModal()" in src
    assert "Escape" in src


def test_index_loads_shared_pager_before_consumers():
    html = (_STATIC / "index.html").read_text(encoding="utf-8")
    assert html.index("usage_log_pager.js") < html.index("benefits_usage_logs.js")
    assert html.index("usage_log_pager.js") < html.index("benefits_loomy.js")
    assert html.index("usage_log_pager.js") < html.index("benefits_inkstone.js")


def test_real_browser_pager_stays_inside_modal_and_clickable():
    """真实 Chrome 量 620px 弹窗与 375px 窄屏，防止只靠 CSS 字符串自欺。"""
    module = os.environ.get("BUDDY_PLAYWRIGHT_MODULE")
    chrome = os.environ.get("BUDDY_CHROME_PATH")
    if not module or not chrome:
        pytest.skip("set BUDDY_PLAYWRIGHT_MODULE and BUDDY_CHROME_PATH for offline Chrome checks")
    result = subprocess.run(
        ["node", str(pathlib.Path(__file__).with_name("modal_pager_browser.cjs"))],
        capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    measured = json.loads(result.stdout)
    # 真实容器：620px 视口下 modal 内容区 534px；375px 下 289px。
    assert [m["modalContentWidth"] for m in measured] == [534, 289]
    for item in measured:
        assert item["footScrollWidth"] <= item["footClientWidth"]
        assert min(item["buttonHeights"]) >= 30
        assert item["overlap"] is False


def test_dialog_title_uses_account_note_not_raw_id():
    """标题必须给备注名，不能把 pu-01a20304-… 这种上游 id 甩给用户。

    调用方（benefits_raccoon / trae / codebuddy）只传 id，显示名要在这里按 id
    现查——用户给账号起备注就是为了看得懂。
    """
    out = _run("""
RACCOON_ACCTS = [{id: 'pu-01a20304-ef4f-7c26-a090-00ed0abc1cfd', alias: '小浣熊主力'}];
// fetch 打桩成 no-op，别真的发网络请求
usageLogsFetch = async () => {};
await openUsageLogs('raccoon', 'pu-01a20304-ef4f-7c26-a090-00ed0abc1cfd');
const title = document.getElementById('modal-title').textContent;
console.log('@@' + JSON.stringify({title}));
""")
    assert "小浣熊主力" in out["title"]
    assert "pu-01a20304" not in out["title"]


def test_pager_tail_holds_refresh_and_has_no_bottom_close():
    """底部只有一个尾部槽位（刷新），关闭只在右上角。

    以前 opts 为空时会画一个「关闭」，现在为空就整块留空；底部再出现第二个
    关闭入口会和右上角 × 打架。CSS 里也不能残留 .log-pager-close 的规则——
    类名已经没人画了，留着会让人以为还有这个按钮。
    """
    js = (_STATIC / "usage_log_pager.js").read_text(encoding="utf-8")
    assert "log-pager-close" not in js
    assert "log-pager-tail" in js
    assert "onclick=\"closeModal()\"" not in js
    # 没有 opts 时不能画任何东西
    no_opts = js[js.index("if (!opts)"):js.index("const {page")]
    assert "foot.innerHTML = ''" in no_opts

    css = (_STATIC / "style.css").read_text(encoding="utf-8")
    assert "log-pager-close" not in css
    assert ".log-pager-tail" in css


def test_account_plan_badge_hugs_its_text():
    """账号卡标题的标签不能比文字宽。

    用户截图：「5259-6」后面挂着一个里面只有「普通号」三字、两侧大片空白的
    胶囊。根因是 .acct-plan-heading > .tag 有 min-width: calc(5em + 18px)
    （为「付费订阅 · 12-31 到期」这类长标签留的空间），短标签继承了同一个下限。
    现在短标签用 .no-nat 归零下限；长标签靠 flex: 0 0 auto 按内容宽排版，
    只有整行放不下时才收缩。
    """
    css = (_STATIC / "style.css").read_text(encoding="utf-8")
    start = css.index(".acct-plan-heading > .tag {")
    block = css[start:css.index("}", start)]
    assert "flex: 0 0 auto" in block, "标签不能吃剩余宽度，否则名字后面会撑出一段空隙"
    assert "min-width: calc(5em + 18px)" in block, "长标签的下限要保留，到期日不能被挤没"
    no_nat = css[css.index(".acct-plan-heading > .tag.no-nat"):]
    assert "min-width: 0" in no_nat[:no_nat.index("}")], "普通号这类短标签必须放弃五字下限"

    js = (_STATIC / "benefits_codebuddy.js").read_text(encoding="utf-8")
    assert '<span class="tag no-nat">普通号</span>' in js
    # 名字走 acctDisplayName：备注名优先，别再把上游 id/nickname 当显示名
    assert "acctDisplayName(acct.id)" in js


def test_ui_settings_theme_is_a_switch_not_a_select():
    """外观只有浅色/深色两个值，下拉框要点开才知道有哪几项；开关一步到位。

    同时锁住「标签和开关挨着」——之前用 justify-content: space-between 把
    下拉框推到弹窗最右边，标签孤零零在左边。开关本体现在是 Prism Switch
    （app.js 挂 `#ui-theme-host`；ui_controls.js 负责挂载，bridge 未就绪时退回
    同款 class 原生外壳）。旧的 app.css 手写 .ui-switch 已删（选中态圆点被裁）。
    """
    js = (_STATIC / "app.js").read_text(encoding="utf-8")
    start = js.index("const theme = document.documentElement.getAttribute")
    block = js[start:js.index("</div>", start)]
    assert 'id="ui-theme-host"' in block
    assert '<select' not in block
    assert "space-between" not in block
    # 开关切换要落成 light/dark 两个值
    assert "setTheme(on ? 'dark' : 'light')" in js

    css = (_STATIC / "style.css").read_text(encoding="utf-8")
    assert ".ui-switch-row { display: flex;" in css
    assert ".ui-switch:checked::after" not in css, "旧手写开关样式已删（选中态被裁）"

    ctl = (_STATIC / "ui_controls.js").read_text(encoding="utf-8")
    assert "renderPrismSwitch" in ctl
    assert "mountSwitch" in ctl
