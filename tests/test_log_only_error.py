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

import pathlib
import re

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

    注意 ``query_logs`` 在本接口里是作为**可调用对象**传给 ``asyncio.to_thread``
    的（不是直接调用），所以不能匹配 ``query_logs(...)`` 那种括号形式。
    """
    src = (ROOT / "src/buddy_proxy/web/ui/queries.py").read_text(encoding="utf-8")
    assert "only_error: bool = False" in src
    # 必须真的透传下去，而不是收下参数就丢掉
    call = src[src.index("result = await asyncio.to_thread("):]
    call = call[:call.index(")\n")]
    assert "only_error" in call, "接口收下 only_error 却没传给 query_logs"


def test_frontend_sends_only_error_as_server_filter():
    """前端要把开关转成查询参数，而不是自己过滤当前页。"""
    js = (STATIC / "chart_log.js").read_text(encoding="utf-8")
    assert "only_error=true" in js, "前端没把 only_error 传给后端"
    # 反例钉：在前端按 status 过滤当前页会让 total / 翻页全错
    assert not re.search(r"rows\.filter\([^)]*status\s*>=\s*400", js), \
        "不该在前端对当前页做异常过滤（total 与翻页会错）"


def test_error_toggle_is_rendered_outside_the_collapsed_clip():
    """「只看异常」必须常显，不能折进「更多筛选」里。

    它是最常用的一个开关；折进去等于要多点一次才看得到，而且它和其余四组
    「白名单多选」语义不同（反向谓词），混在一起也难认。
    """
    js = (STATIC / "app_state.js").read_text(encoding="utf-8")
    assert "data-only-error" in js
    body = js[js.index("function renderLogFilters()"):js.index("function syncLogFilterFold")]
    # 用真正写进 innerHTML 的模板片段定位——裸搜 'lf-clip' 会先命中上方注释，
    # 比出一个假的顺序结论（注释里解释折叠机制时提了 .lf-clip）。
    err_div = body.index('<div class="lf-errbar">')
    clip_div = body.index('<div class="lf-clip')
    assert err_div < clip_div, \
        "异常开关必须渲染在 .lf-clip 之外（折起来也要常显）"


def test_error_toggle_click_is_handled_before_generic_buttons():
    """点异常开关要命中它自己的分支。

    它复用 .rb-btn 的样式，所以也会命中 `closest('.rb-btn')`。分支判据必须是
    **dataset 上的标记**，不能再调一次 `closest('[data-only-error]')`——那样
    普通筛选按钮也会被误判成异常开关（测试桩里 closest 常常无视选择器直接
    返回一个对象，此时「点通道」会变成「切异常开关」，筛选静默失效）。
    """
    js = (STATIC / "app_state.js").read_text(encoding="utf-8")
    handler = js[js.index("document.getElementById('log-filters').addEventListener"):]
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