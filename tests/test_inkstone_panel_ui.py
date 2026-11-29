"""端砚专属额度面板与逐账号明细的接线契约。"""
from pathlib import Path

ROOT = Path(__file__).parents[1] / "src/buddy_proxy/web/static"
PANEL = (ROOT / "benefits_inkstone.js").read_text("utf-8")
CORE = (ROOT / "benefits.js").read_text("utf-8")


def test_panel_has_account_management_and_per_account_logs():
    assert "acctMoveButtons('inkstone'" in PANEL
    assert "acctRenameButton('inkstone'" in PANEL
    assert "acctDeleteButton('inkstone'" in PANEL
    assert "/ui/api/inkstone/accounts/import" in PANEL
    assert "openInkstoneUsageLogs('${acct ? acct.id : ''}')" in PANEL
    assert "id=${encodeURIComponent(IUL.accountId)}" in PANEL


def test_inkstone_excluded_from_generic_cards_and_rendered_once():
    assert "'kiro', 'codearts', 'inkstone'" in CORE
    assert "renderInkstonePanel();" in CORE


def test_failed_account_quota_is_not_mislabelled_as_exhausted():
    """查询失败的账号卡必须展开，不能由公共折叠器挂「无剩余额度」角标。"""
    assert "quotaProviderFold(count ? null : 'empty', 'inkstone')" in PANEL
