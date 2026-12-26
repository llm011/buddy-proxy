"""模型分组折叠态：保留必要操作，去掉重复胶囊和过高留白。"""
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"


def test_collapsed_group_is_compact_and_uses_theme_status():
    css = (STATIC / "style.css").read_text()
    assert ".group.collapsed .group-head" in css
    assert "min-height: 42px" in css
    assert ".group.collapsed .group-head .provider-id { display: none; }" in css
    assert ".group-head .provider-health.ok { color: var(--ok); }" in css
    assert ".group.collapsed { margin-bottom: 8px; border-radius: 8px; }" in css


def test_group_head_drops_redundant_pills_not_controls():
    js = (STATIC / "chart_log.js").read_text()
    assert '<span class="provider-id muted">${g.id}</span>' in js
    assert '<span class="provider-health ${okFlag ? \'ok\' : \'bad\'}">${healthTxt}</span>' in js
    # 通道启用开关已换成 Prism Checkbox（挂载见 mountGroupEnableControls）
    assert 'class="provider-enable ui-ctl-row"' in js
    assert 'data-prov-enable=' in js
    assert 'render(host, {' in js and 'onChange: (on) => toggleProvider(id, on)' in js
    assert '<span class="tag">${g.id}</span>' not in js
