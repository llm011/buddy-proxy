"""签到卡「状态未知」契约（dumate 报障 2026-10-07，静态断言）。

报障：dumate 已在另一台机器自动签到，但本机 8787 面板显示「未打卡」。根因是
本机无 DuMate 登录态 → 后端拿到 ``None`` → 面板把它画成「未签到」+ 可点的
「立即打卡」，把「拿不到状态」谎报成「今天还没打」。

后端修法见 ``tests/test_dumate_provider.py`` / ``tests/test_checkin_rotation.py``
（返回 ``query_failed`` 失败结构）。这里锁前端：``error`` 与 ``query_failed``
都要走「状态未知」徽标，并且此时「立即打卡」按钮禁用——绝不能是可点状态。

渲染函数整体依赖 BENEFITS/DOM，离网 JS harness 的桩成本与这几行不成比例，
故对 benefits.js 做静态断言（与 ``test_checkin_card_declutter.py`` 同思路）。
改成结构性重构时这里要跟着挪。
"""

from __future__ import annotations

import pathlib

BENEFITS_JS = (pathlib.Path(__file__).resolve().parents[1]
               / "src/buddy_proxy/web/static/benefits.js")


def test_query_failed_renders_unknown_badge():
    """``query_failed`` 与 ``error`` 同样进「状态未知」分支。"""
    text = BENEFITS_JS.read_text(encoding="utf-8")
    assert "c.error || c.query_failed" in text, \
        "query_failed 必须与 error 同判——否则会退化成「未签到」"
    assert "状态未知" in text


def test_unknown_state_disables_claim_button():
    """状态未知时打卡按钮禁用（不能显示成可领）。

    2026-11-07 卡片化重构后，禁用条件收敛成一条 ``disabled``：
    ``unknown || loading || pending === 0``——状态未知、加载中与「今天已无可领」
    同属不可点。
    """
    text = BENEFITS_JS.read_text(encoding="utf-8")
    assert "const disabled = unknown || loading || pending === 0;" in text, \
        "unknown / loading 都要并进 disabled 条件，否则按钮仍可点"
    assert "${disabled ? 'disabled' : ''}" in text, "disabled 条件要真作用到按钮上"


def test_loading_state_is_not_unknown():
    """还没查完时画「加载中」，不能画成红色的「状态未知」（2026-12-11）。

    后端 fast=1 首屏拿不到缓存会标 ``entry["loading"] = True``，随后前端子请求
    补数据。「还没查完」和「查完发现拿不到」是两件事：都画成红色「状态未知」，
    用户分不清是网络问题还是要等（实报：「不要显示状态未知，加个 loading」）。
    """
    text = BENEFITS_JS.read_text(encoding="utf-8")
    fn = text[text.index("function checkinChannelState"):]
    fn = fn[:fn.index("\n}")]
    assert "if (p.loading) return 'loading';" in fn, \
        "loading 要在状态归一里单独判"
    # 已经查完的失败结论优先：error/query_failed 不能被 loading 盖掉
    assert fn.index("c.error || c.query_failed") < fn.index("p.loading")
    assert 'ck-status ck-loading' in text and 'ck-spin' in text, \
        "加载中要画转圈，而不是红徽标"
    assert "const disabled = unknown || loading || pending === 0;" in text, \
        "加载中也不能点打卡"


def test_card_tolerates_missing_checkin_on_loading_entries():
    """``entry["loading"]`` 的通道没有 ``checkin`` 详情也要能画出来。

    后端标 loading 时只给了 ``checkin: {supported: true}``，没有 done_today /
    daily_credit 等键；渲染每一层都必须容忍缺字段（以前靠默认快照全有数据，
    一加 loading 这条路就会踩空）。
    """
    text = BENEFITS_JS.read_text(encoding="utf-8")
    for fn_name in ("function checkinChannelState", "function checkinPendingAccounts",
                    "function checkinCardHtml"):
        fn = text[text.index(fn_name):]
        fn = fn[:fn.index("\n}")]
        assert "const c = p.checkin || {};" in fn, f"{fn_name} 没兜 p.checkin 缺失"


def test_unknown_badge_not_pending():
    """状态未知绝不能画成「待签到」。"""
    text = BENEFITS_JS.read_text(encoding="utf-8")
    # 状态归一函数里 unknown 分支必须先于 pending 判定返回
    fn = text[text.index("function checkinChannelState"):]
    fn = fn[:fn.index("\n}")]
    assert "if (c.error || c.query_failed) return 'unknown';" in fn
    assert fn.index("return 'unknown'") < fn.index("return 'pending'"), \
        "unknown 必须在 pending 之前判掉"
    assert "unknown: '状态未知'" in text
