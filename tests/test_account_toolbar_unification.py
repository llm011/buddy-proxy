"""All quota account cards share one toolbar; browser runner uses offline fixtures."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest

STATIC = Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"
PANELS = (
    "antigravity", "kimi", "codex", "copilot", "qoder", "trae", "codebuddy",
    "kiro", "raccoon", "codearts", "inkstone", "comate", "runninghub", "panels",
)


@pytest.mark.parametrize("panel", PANELS)
def test_every_account_panel_uses_shared_toolbar(panel):
    source = (STATIC / f"benefits_{panel}.js").read_text("utf-8")
    assert "acctToolbar(" in source
    assert '<span class="ag-move">' not in source.replace(
        '// 只出裸按钮——外壳 <span class="ag-move">', "")


def test_dumate_uses_shared_compatibility_adapter():
    source = (STATIC / "benefits_dumate.js").read_text("utf-8")
    assert "acctRowButtons('dumate', '', delBtn, acct)" in source
    helpers = (STATIC / "benefits_accounts.js").read_text("utf-8")
    assert "return acctToolbar(pid, {acct," in helpers


def test_no_duplicate_pat_menu_or_generic_mutation_implementation():
    source = (STATIC / "benefits_panels.js").read_text("utf-8")
    assert "function patMenuOpen(anchor, items) { acctMenuOpen(anchor, items); }" in source
    assert "let _patMenuEl" not in source
    helpers = (STATIC / "benefits_accounts.js").read_text("utf-8")
    assert "acctMoveAccountGeneric" not in helpers
    assert "acctDeleteAccountGeneric" not in helpers
    assert "new WeakMap()" in helpers


def test_shared_menu_escapes_text_and_preserves_bound_original_actions():
    helpers = (STATIC / "benefits_accounts.js").read_text("utf-8")
    assert "row.textContent = item.label" in helpers
    assert "item.source.click()" in helpers
    assert "item.source.isConnected && !item.source.disabled" in helpers
    assert "role', 'menuitem'" in helpers
    assert "ArrowDown" in helpers and "ArrowUp" in helpers and "Escape" in helpers
    assert "acctMenuScroll" in helpers


def test_shared_layout_reserves_space_instead_of_overlaying_names():
    css = (STATIC / "style.css").read_text("utf-8")
    assert ".pat-pkg.acct-managed-card" in css
    assert "grid-template-columns: minmax(0, 1fr) auto" in css
    assert ".acct-toolbar.ag-move { position: static" in css
    assert ".acct-action-source[hidden] { display: none !important; }" in css
    assert "width: 26px; height: 26px" in css


def test_runninghub_error_render_updates_source_snapshot():
    """Error markup must not leave the last successful source cached."""
    source = (STATIC / "benefits_runninghub.js").read_text("utf-8")
    assert "setHtmlIfChanged(panel.querySelector('#rh-accounts-body')," in source
    assert "panel.querySelector('#rh-accounts-body').innerHTML =" not in source
    assert "setHtmlIfChanged(bodyEl, `<div class=\"empty\" style=\"padding:18px 0;color:#ef4444\">加载失败:" in source


def test_real_browser_all_provider_menu_actions_and_layout():
    """Run real Chrome with fake accounts/APIs, never the production service.

    Opt-in locally/CI via installed Playwright module path. The JS runner covers
    actual menu clicks, keyboard, original listener dispatch, narrow light/dark
    cards, missing identities, regional providers, RunningHub order and refresh,
    and recovery of identical account data after a transient request failure.
    """
    module = os.environ.get("BUDDY_PLAYWRIGHT_MODULE")
    chrome = os.environ.get("BUDDY_CHROME_PATH")
    if not module or not chrome or not shutil.which("node"):
        pytest.skip("set BUDDY_PLAYWRIGHT_MODULE and BUDDY_CHROME_PATH for offline Chrome checks")
    result = subprocess.run(
        ["node", str(Path(__file__).with_name("account_toolbar_browser.cjs"))],
        capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
