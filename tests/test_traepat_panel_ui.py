"""Trae PAT 面板结构回归：账号状态并入额度卡标题、负载独立两栏。"""

from pathlib import Path


_STATIC = Path(__file__).parents[1] / "src/buddy_proxy/web/static"


def test_account_status_is_backfilled_into_matching_quota_card():
    js = (_STATIC / "benefits_panels.js").read_text("utf-8")

    assert 'data-pat-idx="${idx}"' in js
    assert 'const idx = Number(a.display_index) || (i + 1)' in js
    assert 'card.querySelector(\'.pat-pkg-name\')' in js
    # alias 回填（改名后显示别名而非裸 id）
    assert 'displayName' in js
    assert 'a.alias' in js
    assert "tokenText(a.token)" in js
    assert "bits.push(`剩 ${a.hours_left}h`)" in js
    # 账号操作：▲▼ 常驻 + 「…」菜单（改名/内网/删除收进 modal，减少按钮）
    assert "acctMove('traepat'" in js
    assert "traepatAcctMenu" in js
    assert "setTraepatInternal" in js
    assert "acctDelete('traepat'" in js
    # 按钮容器必须是流式 .pat-ops，不能再用会压住状态行的绝对定位 .ag-move
    assert "className = 'pat-ops'" in js
    assert "className = 'ag-move'" not in js, "PAT 卡不能用绝对定位按钮（会压状态行）"
    assert "P${a.priority}" not in js, "priority 对用户无意义，不应显示 P10 之类内部值"
    assert 'id="traepat-accounts"' not in js, "不应再在卡片尾部集中重复账号状态"


def test_low_frequency_header_actions_moved_into_menu():
    """补签 Token / 从 IDE 导入 收进「…」菜单，标题行不再直接摆两个按钮。

    2026-12-03 用户实报「开关太多」：标题行 4 个按钮（会话轮转 + ↻ + 从 IDE 导入
    + 补签 Token）压成一排。
    """
    js = (_STATIC / "benefits_panels.js").read_text("utf-8")
    head_start = js.index('<div class="pat-head"')
    head_end = js.index('</div>', head_start)
    header = js[head_start:head_end]

    # 标题行只留「…」入口
    assert "traepatMoreMenu(this)" in header
    assert "refreshTraepatTokens(this)" not in header, "补签 Token 应已收进菜单"
    assert "importTraepatFromIde(this)" not in header, "从 IDE 导入 应已收进菜单"
    # 菜单里两个操作都还在
    assert "refreshTraepatTokens()" in js
    assert "importTraepatFromIde()" in js


def test_menus_are_dropdowns_not_modals():
    """「…」必须是下拉浮层，不是居中弹窗。

    2026-12-03 用户实报「点击变成弹窗？太奇怪了，下拉菜单就行了呀」。同时
    下拉不能是 details（.pat-pkg overflow:hidden 会裁掉浮层），也不能放按钮
    （菜单项就是普通文字行）。
    """
    js = (_STATIC / "benefits_panels.js").read_text("utf-8")
    css = (_STATIC / "style.css").read_text("utf-8")

    # 两个菜单都走 patMenuOpen（挂 body 的 fixed 浮层）
    assert "function patMenuOpen(" in js
    shared = (_STATIC / "benefits_accounts.js").read_text("utf-8")
    assert "document.body.appendChild(el)" in shared
    # 不再用 modal 骨架
    for fn in ("traepatMoreMenu", "traepatAcctMenu"):
        start = js.index(f"function {fn}(")
        body = js[start:start + 900]
        assert "setModalFoot" not in body, f"{fn} 不该再弹 modal"
        assert "overlay" not in body, f"{fn} 不该再弹 modal"
        assert "patMenuOpen(" in body or "acctMenuOpen(" in body
    # 菜单项是 div.opick-item 纯文字行，不是 button
    assert "row.className = 'opick-item'" in shared
    assert ".acct-menu" in css


def test_model_load_is_after_quota_and_uses_two_column_grid():
    panel = (_STATIC / "benefits_panels.js").read_text("utf-8")
    checkin = (_STATIC / "benefits_checkin.js").read_text("utf-8")
    css = (_STATIC / "style.css").read_text("utf-8")

    assert panel.index('class="pat-quota-grid"') < panel.index('class="pat-load-section"')
    assert 'class="pat-load-grid"' in checkin
    assert ".pat-load-grid" in css
    assert "repeat(2, minmax(0, 1fr))" in css


def test_pat_provider_has_safe_catalog_refresh_not_work_probe():
    """traepat 可以有目录刷新，但不能继承 work 通道的探测式 refresh_models。

    继承版按 self._region（cn）取 work 模型表、拿 work 凭证逐模型发真实请求，
    再用探测结果过滤 PAT 的 models_config 静态列表——模型对不上还白付积分；
    2026-12-15 起改为 PAT 自己的 get_detail_param 全量目录拉取。模型页按钮按
    callable 判定；这里钉死它不是 work 探测实现。
    """
    import inspect

    from buddy_proxy.trae.pat_provider import TraePatProvider

    assert inspect.iscoroutinefunction(TraePatProvider.refresh_models)
    assert TraePatProvider.__dict__["refresh_models"].__module__ == "buddy_proxy.trae.pat_provider"


def test_internal_account_shows_no_charge_hint():
    """内网员工号必须标注「glm/deepseek 不扣额度」，否则日包 used=0 会被误读成
    「没在用」，实际是「压根不计费」。

    2026-12-03 逐模型对照实测：glm-5.4 / deepseek-v4.1-flash 调用前后 6 个包
    全部无变化；gpt-6.1-sol 则 daily_gpt_6_1 从 3.76125 涨到 3.76132。
    文案必须把「gpt 照常计费」也写上，不能笼统说「内网不扣额度」。
    """
    js = (_STATIC / "benefits_panels.js").read_text("utf-8")
    assert "if (a.internal) bits.push(" in js
    assert "glm/deepseek 不扣额度" in js
    assert "gpt 照常计费" in js, "只说不扣额度会误导 gpt 系列"
