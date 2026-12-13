"""▲▼ 重排后，卡片必须按**重排后的额度快照**重绘，而不是只弹 toast。

2026-12-14 实报（raccoon）：点上移/下移只有 toast 提示成功，相对位置没变，
刷新才动。根因是多账号面板的卡片顺序和「通道 #N」都来自额度快照：

- 前端重排成功后只更新了**账号快照**就重绘，额度快照还是旧的；
- 后端的 order 接口也只返回账号状态，作废了额度缓存却没重查——所以刷新前
  拿到的一直是旧快照。

现在后端 order 响应带 ``quota``（作废后重查的新快照），前端先并进 BENEFITS
再重绘。这里逐个通道跑真实的 move 函数，锁住这条链路：谁把「重绘时读真正
生效的那份 BENEFITS」改成「只 toast」或「只重绘账号快照」，这里立刻红。

JS 由本机 ``node`` 执行；没有 node 时整文件跳过（不是失败）——CI 有 node。
"""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess

import pytest

STATIC = pathlib.Path(__file__).resolve().parents[1] / "src" / "buddy_proxy" / "web" / "static"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="需要 node 跑面板 JS（CI 有，本机可选）"
)

#: 通道 → (前端文件, move 函数, 账号快照变量, 额度 label 前缀, 重绘函数名)。
#: 重绘函数名单独列：它按 Pascal(id) 拼，codebuddy 拼出来是 Codebuddy，
#: 实际函数叫 renderCodebuddyPanel，拼不出来的不能从 id 推。
_CASES = {
    "kimi": ("benefits_kimi.js", "kimiMoveAccount", "KIMI_ACCTS", "Kimi", "renderKimiPanel"),
    "qoder": ("benefits_qoder.js", "qoderMoveAccount", "QODER_ACCTS", "Qoder", "renderQoderPanel"),
    "codebuddy": ("benefits_codebuddy.js", "codebuddyMoveAccount",
                  "CODEBUDDY_ACCTS", "CodeBuddy", "renderCodebuddyPanel"),
    # 单独一条测试（test_raccoon_move_...）：文件里还有别的顶层调用，
    # 走 _CASES 的通用桩会炸在无关代码上。
}
_SKIP = {"raccoon"}

_STUB = r"""
globalThis.BENEFITS = null;
globalThis.syncQuotaFold = () => {};
globalThis.refreshAll = () => {};
globalThis.toast = () => {};
globalThis.quotaItemsHtml = () => '';
globalThis.quotaHeadSum = () => '';
globalThis.quotaAccountTotal = () => '';
globalThis.quotaProviderFold = () => ({badge:'', toggle:'', bodyStart:'', bodyEnd:''});
globalThis.acctToolbar = () => '';
globalThis.acctRenameButton = () => '';
globalThis.acctDisableButton = () => '';
globalThis.providerLoadBalanceToggle = () => '';
globalThis.providerRefreshButton = () => '';
globalThis.acctSubHtml = () => '';
globalThis.esc = s => String(s == null ? '' : s);
"""


def _run_js(case: str, body: str) -> str:
    fname = {"raccoon": "benefits_raccoon.js"}.get(case) or _CASES[case][0]
    helpers = (STATIC / "benefits_accounts.js").read_text(encoding="utf-8")
    panel = (STATIC / fname).read_text(encoding="utf-8")
    # 只取面板文件里的 move 函数和快照变量声明；其余同名全局由文件级注释
    # 之外的代码引用，统一用上面的桩兜住。
    script = (
        _STUB
        + helpers
        + "\n" + panel
        + "\n(async () => {\n" + body
        + "\n})().catch(e => { console.error(e); process.exit(1); });\n"
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True,
                          text=True, timeout=30)
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr}"
    return proc.stdout


@pytest.mark.parametrize("case", sorted(_CASES))
def test_move_repaints_from_returned_quota_snapshot(case):
    """move 成功后：BENEFITS 里该通道的额度条目换成响应带回的那份，并重绘。"""
    fname, fn, accts, label, render = _CASES[case]
    pid = case
    body = f"""
let ORDER_BODY = null;
globalThis.api = async (path, opts) => {{
  ORDER_BODY = opts ? JSON.parse(opts.body) : null;
  return {{
    enabled: true,
    accounts: [{{id: 'a'}}, {{id: 'b'}}],
    quota: {{id: '{pid}', quota: {{supported: true, items: [
      {{label: '{label} #1 · 新'}}, {{label: '{label} #2 · 新'}}]}}}},
  }};
}};
globalThis.REPAINTED = null;
// 只给面板源码里的函数声明赋值、不另起同名声明。写成
// ``globalThis.renderXxxPanel = ...`` 不行——面板里 ``() => renderKimiPanel()``
// 调的是源码作用域里的那个声明，globalThis 上的同名属性盖不住它（踩过）；
// 另起一个同名 ``function`` 声明也不行——同一段脚本里两次声明同名函数，
// 第二个会被解析成函数提升后的空函数，桩等于没装。
{render} = function() {{
  globalThis.REPAINTED = BENEFITS.providers.find(p => p.id === '{pid}')
    .quota.items.map(i => i.label);
}};
BENEFITS = {{providers: [{{id: '{pid}', quota: {{supported: false}}}}]}};
{accts} = [{{index: 1, id: 'a', name: 'A'}}, {{index: 2, id: 'b', name: 'B'}}];
await {fn}(1, 1, 'a', false);
console.log(JSON.stringify({{order: ORDER_BODY, repainted: globalThis.REPAINTED}}));
"""
    data = json.loads(_run_js(case, body).strip().splitlines()[-1])
    assert data["order"] and data["order"]["ids"] == ["b", "a"], \
        f"{case}: 提交完整的新顺序，实际 {data['order']}"
    assert data["repainted"] == [f"{label} #1 · 新", f"{label} #2 · 新"], (
        f"{case}: 重绘时读到的必须是响应带回的新额度快照（否则就是"
        f"「toast 说调整了但位置不动」）: {data['repainted']}"
    )


def test_raccoon_move_keeps_working_and_repaints_from_quota():
    """raccoon 的 move 是单独一份实现（不走 acctLoad 那套），也一起锁住。

    它的 toast 签名是 ``toast(msg, 'err')``、失败分支绝不能把 ``finally``
    里的在飞锁漏放——否则一次报错之后 ▲▼ 就永远没反应了。
    """
    body = """
let ORDER_BODY = null, TOASTS = [];
globalThis.api = async (path, opts) => {
  ORDER_BODY = opts ? JSON.parse(opts.body) : null;
  return {enabled: true, accounts: [{id: 'a'}, {id: 'b'}],
    quota: {id: 'raccoon', quota: {supported: true, items: [
      {label: '小浣熊 #1 · 新'}, {label: '小浣熊 #2 · 新'}]}}};
};
globalThis.REPAINTED = null;
renderRaccoonPanel = () => {
  globalThis.REPAINTED = BENEFITS.providers.find(p => p.id === 'raccoon')
    .quota.items.map(i => i.label);
};
toast = (msg) => { TOASTS.push(msg); };
BENEFITS = {providers: [{id: 'raccoon', quota: {supported: false}}]};
RACCOON_ACCTS = [{index: 1, id: 'a', name: 'A'}, {index: 2, id: 'b', name: 'B'}];
await raccoonMoveAccount(1, 1, 'a');
console.log(JSON.stringify({order: ORDER_BODY, repainted: globalThis.REPAINTED, toasts: TOASTS}));
"""
    data = json.loads(_run_js("raccoon", body).strip().splitlines()[-1])
    assert data["order"] and data["order"]["ids"] == ["b", "a"], data["order"]
    assert data["repainted"] == ["小浣熊 #1 · 新", "小浣熊 #2 · 新"], data["repainted"]
    assert data["toasts"] and data["toasts"][-1].endswith("已移到顺位 #2"), data["toasts"]
