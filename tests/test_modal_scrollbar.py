from __future__ import annotations

import pathlib

STATIC = pathlib.Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"


def test_modal_body_hides_scrollbar_but_keeps_scrolling() -> None:
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert "#modal-body" in css
    assert "overflow-y: auto" in css
    assert "scrollbar-width: none" in css
    assert "-ms-overflow-style: none" in css
    assert "#modal-body::-webkit-scrollbar" in css
