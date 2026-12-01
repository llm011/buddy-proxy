"""静态 JS 里不许引用没定义的 ``escapeHtml``。

全局转义函数只有 ``ui_format.js`` 的 ``esc``；``escapeHtml`` 仅在
``benefits_runninghub.js`` 里作为函数内局部定义存在。#328 给额度卡加「重试」
按钮时，``benefits.js`` 的 ``renderQuotaLoadingCard`` 直接调了 ``escapeHtml``，
运行时才抛 ``escapeHtml is not defined``，额度页整页「加载失败」——而 Python
侧测试不会执行这段 JS，没有任何一条能拦住。

规则：凡是调用 ``escapeHtml(`` 的静态脚本，必须自己带 ``function escapeHtml``
（或 ``const escapeHtml =``）；否则一律改用全局 ``esc``。
"""

from __future__ import annotations

import pathlib
import re

_STATIC = pathlib.Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"
_DEF = re.compile(r"\bfunction\s+escapeHtml\b|\b(?:const|let|var)\s+escapeHtml\b")
_CALL = re.compile(r"\bescapeHtml\s*\(")


def test_scripts_calling_escape_html_define_it() -> None:
    offenders = []
    for js in sorted(_STATIC.glob("*.js")):
        text = js.read_text(encoding="utf-8")
        if _CALL.search(text) and not _DEF.search(text):
            offenders.append(js.name)
    assert not offenders, (
        f"{offenders} 调用了未定义的 escapeHtml（全局只有 esc，见 ui_format.js）"
    )


def test_quota_loading_card_uses_global_esc() -> None:
    src = (_STATIC / "benefits.js").read_text(encoding="utf-8")
    start = src.index("function renderQuotaLoadingCard")
    body = src[start : src.index("function renderBenefits", start)]
    assert "esc(err)" in body and "esc(name)" in body
    assert "escapeHtml" not in body
