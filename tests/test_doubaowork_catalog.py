"""豆包工作纯 HTTP 渠道：模型目录（catalog）单测。"""

from __future__ import annotations

import pytest

from buddy_proxy.doubaowork import catalog


@pytest.fixture(autouse=True)
def _reset_catalog():
    catalog.reset()
    yield
    catalog.reset()


def test_static_catalog_covers_expected_families():
    ids = catalog.model_ids()
    for expected in ("auto", "doubao-2.1-pro", "deepseek-v4-flash", "kimi-k3",
                     "kimi-k3.1-pro", "glm-5.3", "glm-5.3-flash"):
        assert expected in ids, f"缺模型 {expected}"


def test_get_by_alias_and_item_key():
    assert catalog.get("doubao")["item_key"] == "9"
    assert catalog.get("deepseek")["item_key"] == "person-deepseek-v4-1-flash-261017"
    # 上游 key 直传也能路由
    spec = catalog.get("person-kimi-k3-1-pro-261111")
    assert spec is not None and spec["item_key"] == "person-kimi-k3-1-pro-261111"


def test_get_unknown_returns_none():
    assert catalog.get("no-such-model") is None
    assert catalog.get("") is None


def test_apply_menu_routes_menu_keys_and_keeps_friendlier_ids():
    menu = [
        {"model_item_key": "9", "item_id": "9", "name": "Auto", "model_extra_params": {"total_window_size": "256000"}},
        {"model_item_key": "5", "item_id": "5", "name": "Doubao 2.1 Pro"},
        {"model_item_key": "ap/glm-5.4", "item_id": "10001", "name": "GLM 5.4",
         "model_extra_params": {"not_vlm": "false"}},
    ]
    count = catalog.apply_menu(menu)
    assert count == 3
    # 原有友好 id 仍在，item_key 仍可解析
    assert catalog.get("auto")["item_key"] == "9"
    assert catalog.get("doubao-2.1-pro")["item_key"] == "5"
    spec = catalog.get("ap/glm-5.4")
    assert spec is not None and spec["item_key"] == "ap/glm-5.4"
    # 菜单项里的 extra 被保留
    assert catalog.get("glm-5.4")["extra"] == {"not_vlm": "false"}


def test_apply_menu_updates_key_for_existing_friend_id():
    menu = [{"model_item_key": "person-glm-5-3-261111", "item_id": "10001", "name": "GLM 5.3"}]
    catalog.apply_menu(menu)
    spec = catalog.get("glm-5.3")
    assert spec["item_key"] == "person-glm-5-3-261111"
    # 旧的 person-glm 5.3 之外，其它模型条目仍保留
    assert catalog.get("kimi-k3") is not None


def test_apply_menu_empty_keeps_catalog():
    before = catalog.model_ids()
    assert catalog.apply_menu([]) == 0
    assert catalog.model_ids() == before


def test_snapshot_restore_roundtrip():
    snap = catalog.snapshot()
    assert snap and all("item_key" in m for m in snap)
    catalog.reset()
    catalog.apply_menu([{"model_item_key": "5", "item_id": "5", "name": "Doubao 2.1 Pro"}])
    assert catalog.restore(snap) is True
    assert catalog.get("glm-5.3")["item_key"] == "person-glm-5-3-261111"


def test_restore_rejects_bad_shapes():
    assert catalog.restore([]) is False
    assert catalog.restore([{"id": "x"}]) is False
    assert catalog.restore([{"id": "", "item_key": "9"}]) is False


def test_models_include_tool_call_and_context():
    m = next(x for x in catalog.models() if x["id"] == "deepseek-v4-flash")
    assert m["tool_call"] is True
    assert m["context"] == 300000
    assert m["ratio"]
