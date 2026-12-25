"""总览页与请求日志页的信息架构（用户 2026-11-29）。

## 需求原文

> 其次把日期选择跟表格挨到一块，各模型使用占比放到总览页去。然后总览页我
> 感觉有点乱，是不是要分区域，然后图也有混乱，你再理理吧，想想我需要看什么

三件事各自的原因不同，这里分开钉：

1. **日期选择贴住表格**。日期条原在页面最顶，中间隔着标题和（当时还在日志页
   的）占比图；改一次范围要往回滚。现在放进 `.log-toolbar`，与筛选按钮、
   表格连成「表头工具区」。
2. **各模型使用占比挪到总览页**。它回答「谁占大头」，是总览问题；日志页的
   用途是逐条排查。原来放在日志页顶部，还默认折叠——等于占位不干活。
3. **总览页分区**。六张图平铺、只有 h2 没有分组，看不出哪几张在回答同一个
   问题。现在分「流量 / 积分 / 耗时」三块。分区感由标题层级 + 留白承担，
   **不画分隔线**（2026-11-30 用户：线太密、标题不明显——卡片各自带 border，
   再加横线只添噪音）。

## 为什么这些要写成测试

纯布局改动没有行为断言可依赖，改坏了也不会报错——CSS/HTML 是最容易被后续
改动「顺手整理掉」的地方（比如有人觉得 `ov-sec` 这层 div 多余就删了）。
钉结构，而不是钉像素。
"""

from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
INDEX = ROOT / "src/buddy_proxy/web/static/index.html"
STYLE = ROOT / "src/buddy_proxy/web/static/style.css"


def _html() -> str:
    return INDEX.read_text(encoding="utf-8")


def _section(name: str) -> str:
    """取某个 page 区段的 HTML。"""
    html = _html()
    start = html.index(f'id="page-{name}"')
    # 到下一个 page 区段为止
    nxt = html.find('class="page', start)
    return html[start:nxt if nxt != -1 else len(html)]


def _css() -> str:
    return STYLE.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. 日期选择贴住表格
# ---------------------------------------------------------------------------

def test_date_range_lives_in_log_toolbar_next_to_the_table():
    """日期条必须挂在日志页的工具区里，且工具区在表格**之前**。"""
    log = _section("log")
    assert "log-toolbar" in log, "日志页缺少工具区容器"
    toolbar = log.index('class="log-toolbar"')
    table = log.index("<table>")
    assert toolbar < table, "工具区必须在表格之前（否则是「表格下面的日期」）"
    # 日期挂载点跟着进工具区
    assert log.index('class="range-slot"') > toolbar, "日期挂载点没进工具区"


def test_range_slot_is_still_the_mount_point_switchTab_moves():
    """``switchTab`` 靠移动 `#rangebar` 到这个挂载点实现「一个组件两页共用」。

    挂载点被改名/删掉的话，日期选择器会整块消失（`switchTab` 找不到 slot
    就直接隐藏 rangebar），而不是报错——所以这条必须钉。
    """
    app = (ROOT / "src/buddy_proxy/web/static/app.js").read_text(encoding="utf-8")
    assert ".range-slot" in app, "switchTab 找不到挂载点选择器"
    # 两个用到日期范围的页都各自留着一个挂载点
    for page in ("overview", "log"):
        assert 'class="range-slot"' in _section(page), f"{page} 页缺 range-slot 挂载点"


# ---------------------------------------------------------------------------
# 2. 各模型使用占比到总览页
# ---------------------------------------------------------------------------

def test_model_mix_card_moved_to_overview():
    """占比图在总览页，且**不在**日志页了。"""
    assert 'id="log-mix"' in _section("overview"), "总览页没有占比图卡片"
    assert 'id="log-mix"' not in _section("log"), "占比图还留在日志页（应已挪走）"


def test_mix_card_sits_in_traffic_section_next_to_model_top10():
    """它要和「模型 Top10」在同一个分区里——两张图同口径，放一起才有意义。"""
    ov = _section("overview")
    sec = ov[ov.index('<h2>流量'): ]
    assert 'id="chart-models"' in sec, "流量区里没有模型 Top10"
    assert 'id="log-mix"' in sec, "占比图不在流量区"


def test_mix_visibility_follows_overview_not_log():
    """可见性判断要跟着搬到总览页，否则整张图永不刷新。"""
    js = (ROOT / "src/buddy_proxy/web/static/chart_mix.js").read_text(encoding="utf-8")
    assert "function mixTabVisible()" in js
    body = js[js.index("function mixTabVisible()"):]
    body = body[:body.index("}")]
    assert "'overview'" in body, "mixTabVisible 还认着日志页"
    # 两处调用点都要用它，不能留硬编码的 'log'
    assert "currentTab() !== 'log'" not in js, "还有写死日志页的可见性判断"


def test_mix_load_is_triggered_from_overview_render():
    """总览页渲染时要真的去拉占比数据（否则卡片永远「加载中…」）。"""
    app = (ROOT / "src/buddy_proxy/web/static/app.js").read_text(encoding="utf-8")
    branch = app[app.index("if (tab === 'overview')"):]
    branch = branch[:branch.index("} else if")]
    assert "loadModelMix()" in branch, "总览页没有触发占比图加载"


def test_mix_no_longer_reads_log_page_filters():
    """图在总览页、筛选按钮在日志页——跟着筛选走会让图静默少一块。

    总览页上看不到那些筛选按钮，用户无法知道饼图为什么缺了一块。
    """
    js = (ROOT / "src/buddy_proxy/web/static/chart_mix.js").read_text(encoding="utf-8")
    assert "LOG_FILTERS" not in js, \
        "占比图还在读日志页筛选（跨页耦合：用户看不到条件却影响结果）"


# ---------------------------------------------------------------------------
# 3. 总览页分区
# ---------------------------------------------------------------------------

def test_overview_is_split_into_three_sections():
    """流量 / 积分 / 耗时三块，每块一个 h2 + 一句说明。"""
    ov = _section("overview")
    n = ov.count('class="ov-sec"')
    # 先落变量再断言：f-string 里写 'class="ov-sec"' 需要反斜杠转义引号，
    # 而 3.10 的 f-string 不允许反斜杠（ruff 按 target-version 拦）。
    # 5 个：2026-12-25 新增「本机服务资源」（置于最前），原 4 个分析分区顺序不变。
    assert n == 5, f"分区数不对：{n}"
    titles = ("积分消耗", "耗时", "模型调用", "流量")
    assert [ov.index(f'<h2>{title}') for title in titles] == sorted(ov.index(f'<h2>{title}') for title in titles)
    for title in titles:
        assert f"<h2>{title}" in ov, f"缺少「{title}」分区标题"
    # 资源区只报 Buddy Proxy 进程本身，且必须显式排除 WorkBuddy 桌面应用
    assert "本机服务资源" in ov
    assert "不含 WorkBuddy 桌面应用" in ov


def test_each_overview_section_explains_what_question_it_answers():
    """每个分区标题后面要有一句副标题，说清这张图回答什么问题。

    用户原话是「图也有混乱，想想我需要看什么」——只有标题、没有「这张图能
    回答什么」，读者仍要靠猜。
    """
    ov = _section("overview")
    for sub_id in ("traffic-sub", "latency-sub", "credits-sub"):
        assert f'id="{sub_id}"' in ov, f"缺副标题 {sub_id}"
    # 副标题必须有实际文案，不能是空 span
    for m in re.finditer(r'<span class="sub" id="(?:traffic|latency)-sub">([^<]*)<', ov):
        assert m.group(1).strip(), "副标题是空的"


def test_every_overview_chart_is_inside_a_section():
    """不能有图漏在分区外面——漏一个就回到「一堆盒子」的老样子。"""
    ov = _section("overview")
    # 去掉三个 ov-sec 的内容，剩下的不该再有图表容器
    stripped = re.sub(r'<div class="ov-sec"[^>]*>.*?\n    </div>\n', '', ov, flags=re.S)
    assert '<dialog id="credits-trend-dialog"' in stripped
    for chart_id in ("chart-daily", "chart-models", "chart-latency",
                     "chart-routing", "chart-credits-providers"):
        assert f'id="{chart_id}"' not in stripped, \
            f"{chart_id} 落在了分区外面"


def test_traffic_fold_is_separated_from_mix_card():
    """「按天请求趋势」和「各模型使用占比」之间必须有实际间距。

    2026-12-06 两次实报两块粘在一起：第一次加的是
    ``.ov-sec > .overview-fold + .mix-card``，但 HTML 里两者之间还夹着一个
    ``#chart-models[hidden]``，**相邻**兄弟选择器根本匹配不上。规则改成通用
    兄弟（``~``）后才能真正生效，这里把选择器形状钉住。
    """
    css = _css()
    rule = re.search(r"\.ov-sec\s*>\s*\.overview-fold\s*~\s*\.mix-card\s*\{([^}]*)\}", css)
    assert rule, "缺少 .overview-fold ~ .mix-card 的间距规则（相邻兄弟 + 不会匹配）"
    margin = re.search(r"margin-top:\s*([\d.]+)px", rule.group(1))
    assert margin and float(margin.group(1)) >= 12, "间距太小，两块仍会读成一块"
    # 相邻兄弟的写法已知不生效，别回退
    assert not re.search(r"\.overview-fold\s*\+\s*\.mix-card", css), \
        "相邻兄弟选择器匹配不到（中间有 hidden 的 #chart-models）"


def test_section_divider_is_whitespace_not_line():
    """块间**不许**画分隔线（用户 2026-11-30：「不要有分隔线」）。

    卡片自己都带 border，页面上线已经够密；分区感由标题层级（更大字号 +
    accent 竖条）+ 块间距承担。谁要是把 border-top 加回来，这条测试会红。
    """
    css = _css()
    assert not re.search(r"\.ov-sec\s*\+\s*\.ov-sec\s*\{[^}]*border-top", css), \
        "分区之间又画上分隔线了"


def test_section_heading_has_visual_hierarchy():
    """分区标题要有可感的层级：字号大于普通 h2、加字重、带 accent 竖条。

    用户 2026-11-30：「标题、分区都不是很明显」。只有字号差 0.5px 的两档
    标题等于没有层级——分区感必须由标题自身扛（线已经不让画了）。
    """
    css = _css()
    rules = re.findall(r"\.ov-sec h2\s*\{[^}]*\}", css)
    assert rules, "缺少 .ov-sec h2 规则"
    # 窄屏布局补充规则不重复声明字体，检查真正定义字号的公共规则。
    rule = next((r for r in rules if 'font-size:' in r), '')
    size = re.search(r"font-size:\s*([\d.]+)px", rule)
    assert size and float(size.group(1)) >= 16, "分区标题字号太小，压不住卡片标题"
    assert "font-weight: 600" in rule, "分区标题要加粗"
    bar = re.search(r"\.ov-sec h2::before\s*\{[^}]*background", css)
    assert bar, "分区标题前缺 accent 竖条（分区感的方向锚点）"


def test_section_heading_has_no_stray_top_margin():
    """分区内的 h2 不能再吃默认的 26px 上边距，否则每块顶上凭空空一截。"""
    css = _css()
    assert re.search(r"\.ov-sec h2\s*\{[^}]*margin-top:\s*0", css), \
        "分区内的 h2 没消掉默认上边距"

# ---------------------------------------------------------------------------
# 回归钉：JS 里写死的 DOM id 必须在 index.html 里真实存在
# ---------------------------------------------------------------------------

def test_every_getelementbyid_in_overview_charts_exists_in_html():
    """总览页几张图用的 id 必须都在 index.html 里。

    真实事故（2026-11-29 本次改动）：总览页分区时把「请求趋势」那个 h2 并进
    「流量」区，副标题 id 从 `trend-sub` 改成 `traffic-sub`，但 `renderDaily()`
    末尾还在写 `getElementById('trend-sub').textContent`。结果是 render() 在
    那一行抛 TypeError，而 `renderModelBars / renderLatency / 两张积分图` 全在
    同一个 `if (tab === 'overview')` 分支里、排在它后面——**一次异常把四张图
    一起打断**，页面表现为「只有第一张有图，其余空白」。

    单元测试全绿（它们各自直接调 renderXxx，不走 render()），浏览器里也不报
    可见错误，只有真跑一遍才发现。所以在这里做静态交叉检查。
    """
    html = _html()
    html_ids = set(re.findall(r'id="([^"]+)"', html))
    js_files = [
        "charts.js", "chart_mix.js", "chart_log.js", "chart_credits.js",
        "chart_latency.js", "chart_tooltips.js",
    ]
    missing = []
    for name in js_files:
        js = (ROOT / "src/buddy_proxy/web/static" / name).read_text(encoding="utf-8")
        # 该脚本自己用模板字符串注入的 id 也算「存在」——例如分页条里的
        # `<span id="recent-credit-total">` 是 chart_log.js 自己插进 DOM 的，
        # 不能要求 index.html 里也有。
        self_made = set(re.findall(r'id="([^"$]+)"', js))
        for dom_id in re.findall(r"getElementById\('([^']+)'\)", js):
            # 只校验静态字面量；动态拼出来的（模板字符串）正则匹配不到，天然跳过
            if dom_id not in html_ids and dom_id not in self_made:
                missing.append(f"{name}: #{dom_id}")
    assert not missing, (
        "这些 JS 里 getElementById 的 id 在 index.html 中不存在（会抛 TypeError "
        f"并打断整个渲染分支）：{missing}"
    )
