"""请求日志页「只看异常」筛选项（用户 2026-11-29）。

## 需求

日志页加一个按钮，点一下把所有异常请求筛出来。

## 为什么是服务端过滤

日志表是**服务端分页**的（最多 30 天归档、当前页 20 条）。在前端过滤当前页
只能在 20 条里挑出几条，`total` 和翻页数全错——用户看到「共 3 条」却翻不到
第 4 条异常。所以判据必须在后端，且与统计口径**共用同一个函数**。

## 判据为什么不能只看 status

网关会把上游异常折成 ``200 + error``（``is_error`` 的 docstring 记了这件事）。
只按 ``status >= 400`` 筛，这类行会被漏掉；而它们在表格里是标红的——于是
「只看异常」的结果比目视到的红行少，这是最难解释的那种不一致。

这里同时钉住：``log_matches(only_error=...)`` 与 ``query_logs`` 行为一致
（协议层与收集器不能各写一套）。
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess

import pytest

from buddy_proxy.core.metrics import MetricsCollector
from buddy_proxy.core.metrics_protocol import log_matches

ROOT = pathlib.Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/buddy_proxy/web/static"


@pytest.fixture()
def collector(tmp_path):
    m = MetricsCollector(log_path=tmp_path / "metrics.jsonl")
    m.record(provider="trae", model="ok-model", status=200)
    m.record(provider="trae", model="ok-model", status=200)
    m.record(provider="trae", model="500-model", status=500)
    # 网关折成的 200+error：状态码正常，但确实是失败
    m.record(provider="raccoon", model="folded-err", status=200, error="upstream boom")
    m.record(provider="raccoon", model="rate-limited", status=429)
    return m


def test_only_error_filters_status_and_folded_errors(collector):
    """500 与「200+error」都要被筛出来，正常行不能进。"""
    res = collector.query_logs(only_error=True)
    assert res["total"] == 3
    models = sorted(r["model"] for r in res["rows"])
    assert models == ["500-model", "folded-err", "rate-limited"]


def test_only_error_keeps_one_row_per_error(collector):
    """筛出来的行里不能混进成功行（否则「只看异常」名不副实）。"""
    res = collector.query_logs(only_error=True)
    for row in res["rows"]:
        assert row.get("error") or int(row.get("status") or 0) >= 400


def test_without_only_error_returns_everything(collector):
    """默认不筛：开关是纯增量，不能悄悄改变原有行为。"""
    assert collector.query_logs()["total"] == 5


def test_only_error_composes_with_provider_filter(collector):
    """与通道白名单是 AND：先按通道收窄，再只留异常。"""
    res = collector.query_logs(providers=["trae"], only_error=True)
    assert res["total"] == 1
    assert res["rows"][0]["model"] == "500-model"


def test_credit_total_follows_the_same_filtered_rows(collector):
    """积分合计必须按**同一批筛选后的行**算，否则合计与列表对不上。"""
    res = collector.query_logs(only_error=True)
    assert res["credit_total"]["rows"] == res["total"]


def test_log_matches_shares_the_criterion():
    """协议层的判据与统计口径同一套：200+error 也算异常。"""
    assert log_matches({"status": 500}, only_error=True) is True
    assert log_matches({"status": 200, "error": "x"}, only_error=True) is True
    assert log_matches({"status": 200}, only_error=True) is False
    # 老记录没有 status 字段：视为成功，不该被当成异常
    assert log_matches({}, only_error=True) is False
    # 关掉开关时它不该拦任何行
    assert log_matches({"status": 500}, only_error=False) is True


def test_endpoint_exposes_only_error(tmp_path):
    """``/ui/api/logs`` 要能接住 only_error 参数（前端传的是 true）。

    注意 ``query_logs`` 在本接口里是作为**可调用对象**传给 ``_run_ui_query``
    的（不是直接调用），所以不能匹配 ``query_logs(...)`` 那种括号形式。
    """
    src = (ROOT / "src/buddy_proxy/web/ui/queries.py").read_text(encoding="utf-8")
    assert "only_error: bool = False" in src
    # 必须真的透传下去，而不是收下参数就丢掉
    call = src[src.index("result = await _run_ui_query("):]
    call = call[:call.index(")\n")]
    assert "only_error" in call, "接口收下 only_error 却没传给 query_logs"


def test_frontend_sends_only_error_as_server_filter():
    """前端要把开关转成查询参数，而不是自己过滤当前页。"""
    js = (STATIC / "chart_log.js").read_text(encoding="utf-8")
    assert "only_error=true" in js, "前端没把 only_error 传给后端"
    # 反例钉：在前端按 status 过滤当前页会让 total / 翻页全错
    assert not re.search(r"rows\.filter\([^)]*status\s*>=\s*400", js), \
        "不该在前端对当前页做异常过滤（total 与翻页会错）"


def test_error_toggle_renders_into_the_date_row_not_a_standalone_line():
    """「只看异常」要渲染进日期那一行的右端，不再单独占一行。

    2026-11-29 用户两次提到这件事：「只看异常，为什么单独一行」→「把这个按钮
    放到日期筛选的同一行后面」。而它**仍不能**折进 `.lf-clip`（折起来就看不
    见了，等于要多点一次），所以渲染目标是日期行里的旁槽
    `#log-toolbar-aside`，在 `index.html` 里与 `.range-slot` 同一行。
    """
    js = (STATIC / "app_state.js").read_text(encoding="utf-8")
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "data-only-error" in js

    body = js[js.index("function renderLogFilters()"):js.index("function syncLogFilterFold")]
    # 渲染目标必须先是旁槽，兜底才是 .lf-errbar（旁槽缺失时也还能用）。
    # 定位用真正写进 innerHTML 的模板字面量，别裸搜 'lf-errbar'——上面的注释
    # 已经提过这个名字，会先命中注释、比出一个相反的假结论。
    aside_at = body.index("getElementById('log-toolbar-aside')")
    fallback_at = body.index('<div class="lf-errbar">')
    assert aside_at < fallback_at, "旁槽应为首选渲染目标，.lf-errbar 只是兜底"

    # 旁槽必须真的和 .range-slot 在同一行容器里，且位于它之后
    row_start = html.index('class="toolbar-row"')
    row_end = html.index('</div>', html.index('id="log-toolbar-aside"'))
    row = html[row_start:row_end]
    assert 'class="range-slot"' in row, "日期范围不在同一行容器里"
    assert 'id="log-toolbar-aside"' in row, "旁槽不在日期那一行里"
    assert row.index('range-slot') < row.index('log-toolbar-aside'), \
        "按钮应该在日期后面"

    # 反例钉：不能再把它塞进 #log-filters 的 innerHTML 里（那样要么占整行、
    # 要么落进折叠区，两种都被用户否掉了）
    assert "`<div class=\"lf-errbar\">${errBtn}</div>` +\n    `<div class=\"lf-clip" not in body, \
        "异常按钮又被拼回 #log-filters 的 innerHTML 里了"


def test_log_header_is_removed_and_toolbar_buttons_are_unified():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    js = (STATIC / "chart_log.js").read_text(encoding="utf-8")
    page_start = html.index('<section class="page" id="page-log">')
    toolbar_start = html.index('<div class="log-toolbar">', page_start)
    head = html[page_start:toolbar_start]
    assert "最近请求" not in head, "用户要求去掉整行标题，不能只删副标题"
    assert 'class="sec-head"' not in head, "日志页不能残留独立标题行"
    assert "recent-sub" not in head
    assert "global-refresh" not in head, "刷新应移到日期/筛选工具条"
    toolbar = html[html.index('<div class="log-toolbar">'):html.index('<div class="log-filters"')]
    assert 'id="global-refresh"' in toolbar and 'id="log-toolbar-aside"' in toolbar
    assert 'class="rb-btn"' in toolbar
    row = toolbar[toolbar.index('<div class="toolbar-row">'):toolbar.index('</div>', toolbar.index('id="log-toolbar-aside"'))]
    assert row.index('id="global-refresh"') < row.index('id="log-toolbar-aside"'), (
        "刷新必须留在动态旁槽外，避免 innerHTML 重渲丢掉倒计时重置 listener")
    assert 'title="TTFT = 首个 token 延迟（流式请求）"' in html
    assert "recent-sub" not in js, "移除标题后不能再更新不存在的副标题节点"
    assert ".log-toolbar .rb-btn { min-height: 28px;" in css
    assert ".toolbar-row { display: flex; align-items: center; flex-wrap: wrap;" in css


def test_real_browser_log_toolbar_buttons_match_and_do_not_overflow():
    module = os.environ.get("BUDDY_PLAYWRIGHT_MODULE")
    chrome = os.environ.get("BUDDY_CHROME_PATH")
    if not module or not chrome:
        pytest.skip("set BUDDY_PLAYWRIGHT_MODULE and BUDDY_CHROME_PATH for offline Chrome checks")
    result = subprocess.run(
        ["node", str(ROOT / "tests/log_toolbar_browser.cjs")],
        capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    measured = json.loads(result.stdout)
    assert [m["viewport"] for m in measured] == [1180, 375]
    for item in measured:
        assert item["sameRow"] and item["refreshInside"]
        assert item["toolbarScrollWidth"] <= item["toolbarClientWidth"]
        assert item["refresh"] == item["error"] == item["filter"] == item["more"]
        assert item["refresh"]["height"] == 28
        assert item["refresh"]["radius"] == "999px"


def test_error_toggle_click_is_handled_before_generic_buttons():
    """点异常开关要命中它自己的分支。

    它复用 .rb-btn 的样式，所以也会命中 `closest('.rb-btn')`。分支判据必须是
    **dataset 上的标记**，不能再调一次 `closest('[data-only-error]')`——那样
    普通筛选按钮也会被误判成异常开关（测试桩里 closest 常常无视选择器直接
    返回一个对象，此时「点通道」会变成「切异常开关」，筛选静默失效）。

    委托节点是 `.log-toolbar`（共同父节点）：按钮在日期行的旁槽里，不在
    `#log-filters` 内部，挂后者收不到点击（按钮会「点了没反应」）。
    """
    js = (STATIC / "app_state.js").read_text(encoding="utf-8")
    assert "document.querySelector('.log-toolbar').addEventListener" in js, \
        "事件委托还挂在 #log-filters 上，收不到旁槽里那个按钮的点击"
    handler = js[js.index("document.querySelector('.log-toolbar').addEventListener"):]
    handler = handler[:handler.index("\n});")]
    assert "dataset.onlyError" in handler, "没用 dataset 标记区分异常开关"
    assert handler.index("dataset.onlyError") < handler.index("dataset.kind"), \
        "异常开关的判断必须早于通用 kind 分支"
    assert "LOG_ONLY_ERROR = !LOG_ONLY_ERROR" in handler


def test_only_error_state_survives_url_roundtrip():
    """刷新页面后筛选态要还在（写进 URL，与其它筛选同一套机制）。"""
    js = (STATIC / "app_state.js").read_text(encoding="utf-8")
    assert "INITIAL_URL_PARAMS.get('only_error')" in js, "初始态没从 URL 恢复"
    assert "url.searchParams.set('only_error', '1')" in js, "没写回 URL"
    # 默认态不该在 URL 里留 ?only_error=0 这种噪音
    assert "searchParams.delete('only_error')" in js

def test_err_toggle_css_does_not_depend_on_log_filters_ancestor():
    """警示色选择器不能带 `.log-filters` 前缀。

    按钮渲染在日期行的旁槽 `#log-toolbar-aside` 里，**不在** `#log-filters`
    内部。一旦选择器写成 `.log-filters .rb-btn.err-toggle`，三条规则全部失配，
    选中态退化回 `.rb-btn.active` 的通用深黑（#111827）——「现在看的是坏的
    那些」这层警示语义当场丢掉，而颜色变黑看着并不像坏掉，只是没那么扎眼，
    极易漏看。

    真实数据（2026-11-29 CDP 实测）：移出容器后 ON 态 bg=rgb(17,24,39)，
    移回容器内才恢复 rgb(220,38,38)。
    """
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    offenders = [
        line.strip() for line in css.splitlines()
        if ".log-filters" in line and "err-toggle" in line
    ]
    assert not offenders, (
        "err-toggle 的样式又挂在 .log-filters 后代选择器上了；按钮不在那个容器里，"
        f"这些规则会全部失配：{offenders}"
    )
    # 正向钉：不带前缀的规则必须存在，且选中态用的是错误色而非通用深色
    assert ".rb-btn.err-toggle.active" in css, "缺少选中态规则"
    active = css[css.index(".rb-btn.err-toggle.active"):]
    active = active[:active.index("}")]
    assert "var(--err)" in active, "选中态没用错误色（警示语义会丢）"
