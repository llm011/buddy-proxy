"""页面上不留裸 `<button>`——一律用 .primary / .ghost 两个组件。

## 需求原文（2026-12-10）

> 其实签到页的很多按钮，你都是用的原始浏览器的按钮对吧，没用我们自己统一的
> 自定义按钮

## 为什么裸按钮看着像「原生」

`style.css` 里有一条全局兜底：

    button:not(.ghost):not(.tab):not(.rb-btn):not(.mix-row):not(.legend-item) {
      background: var(--card2); color: var(--gold); ... }

没有 class 的按钮靠它拿到皮肤，但那是**给忘了写 class 的人兜底**的默认
外观（金色文字、灰底），和同排 `.primary`（实心金）/ `.ghost`（描边）
并排时就是三套按钮。签到页的「保存」、十几个弹窗底的「取消 / 导入 / 保存」
原来都是裸的。

## 钉什么

- `index.html` 里每个 `<button>` 都要带 class；
- 各静态 js 里模板拼出来的 `<button>` 也要带 class（setModalFoot 那批
  最容易漏）；
- 签到页那两个关键按钮确实落在组件上：「保存」= .primary，小浣熊
  「验证并领取」= .primary（见 benefits_raccoon_claim.js）。

不检查 `.tab` / `.rb-btn` / `.mix-toggle` 这类**本身就自带样式规则**的
按钮——它们带 class，只是不在 .primary/.ghost 两件套里。
"""

from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/buddy_proxy/web/static"

#: 只认真实的开始标签：注释里出现的 `<button>`（app.js / app_state.js 都
#: 有）不算按钮——所以属性段里必须至少有一个 `=`。
_BUTTON = re.compile(r'<button\b((?:[^>]|"[^"]*")*)>')


def _classless_buttons(text: str) -> list[str]:
    return [m.group(0) for m in _BUTTON.finditer(text)
            if "=" in m.group(1) and "class=" not in m.group(1)]


def test_index_html_has_no_classless_buttons():
    bad = _classless_buttons((STATIC / "index.html").read_text(encoding="utf-8"))
    assert not bad, f"这些按钮没有 class，会退回全局兜底皮肤：{bad}"


def test_static_js_templates_have_no_classless_buttons():
    bad = {}
    for path in sorted(STATIC.glob("*.js")):
        found = _classless_buttons(path.read_text(encoding="utf-8"))
        if found:
            bad[path.name] = found
    assert not bad, (
        "静态 js 里拼出来的按钮要带 .primary / .ghost（setModalFoot 那批最容易漏）：\n"
        + "\n".join(f"  {k}: {v}" for k, v in bad.items()))


def test_checkin_page_uses_the_shared_components():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert '<button class="primary" onclick="saveCheckinSettings()">保存</button>' in html
    assert '<button class="primary ck-claim-all"' in html
    claim = (STATIC / "benefits_raccoon_claim.js").read_text(encoding="utf-8")
    assert 'class="primary rc-claim-btn"' in claim, "「验证并领取」走全局 .primary"
