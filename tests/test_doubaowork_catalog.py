"""豆包工作纯 HTTP 渠道：模型目录（catalog）单测。"""

from __future__ import annotations

import pytest

from buddy_proxy.doubaowork import catalog


@pytest.fixture(autouse=True)
def _reset_catalog():
    catalog.reset()
    yield
    catalog.reset()


#: 与真实菜单（2026-12-27 23 项）同形的最小样本：含倍率/标签/窗口/effort 档位。
_REAL_MENU_ITEMS = [
    {"model_item_key": "auto_tier_fast", "item_id": "10002", "name": "较快",
     "model_description": "响应更快，适合简单任务和日常问答", "ratio": "0.01x",
     "tag_list": [], "default_mode": "3"},
    {"model_item_key": "seed-2-2-preview", "item_id": "10001", "name": "豆包 2.2 Turbo",
     "model_description": "豆包高效模型", "ratio": "0.05x", "tag_list": ["限时优惠"],
     "model_extra_params": {"memory_profile": "256k", "total_window_size": "256000"},
     "reasoning_effort_config": {"default_level": 5, "option_list": [3, 4, 5]},
     "default_mode": "3"},
    {"model_item_key": "person-kimi-k3-2-flash", "item_id": "10001", "name": "Kimi K3.2 Flash",
     "model_description": "Kimi 高效 Flash 模型", "ratio": "0.08x", "tag_list": ["新上线"],
     "model_extra_params": {"memory_profile": "300k_230", "total_window_size": "300000"},
     "context_length_config": {"default_key": "300k", "option_list": ["256k", "300k", "1m"]},
     "reasoning_effort_config": {"default_level": 5, "option_list": [3, 5, 7]},
     "default_mode": "3"},
    {"model_item_key": "seed-pro-60b", "item_id": "10001", "name": "豆包 2.1 Pro",
     "model_description": "旗舰模型", "ratio": "0.65x", "tag_list": ["即将下线"],
     "model_extra_params": {"memory_profile": "256k", "total_window_size": "256000"},
     "reasoning_effort_config": {"default_level": 5, "option_list": [3, 4, 5]},
     "default_mode": "3"},
]


def test_static_catalog_covers_expected_families():
    ids = catalog.model_ids()
    for expected in ("auto", "auto-fast", "auto-ultra", "doubao-2.1-pro",
                     "doubao-2.2-turbo", "kimi-k3.2-flash", "kimi-k3",
                     "kimi-k3.1-pro", "kimi-k3.1-pro-highspeed", "deepseek-v4-flash",
                     "glm-5.4", "glm-5.3", "glm-5.3-flash", "qwen4-max",
                     "minimax-m4", "mimo-v2.6-pro", "step-5"):
        assert expected in ids, f"缺模型 {expected}"


def test_static_ratios_come_from_real_menu():
    """倍率来自菜单 multiplier.text（不是「上游无 API 返回倍率」的旧说法）。"""
    assert catalog.get("kimi-k3.2-flash")["ratio"] == "0.08x"
    assert catalog.get("glm-5.4")["ratio"] == "0.80x"
    assert catalog.get("doubao-2.1-pro")["item_key"] == "seed-pro-60b"
    assert catalog.get("auto")["item_key"] == "auto_tier_balance"
    assert catalog.get("kimi-k3.2-flash")["effort"]["options"] == [3, 5, 7]
    m = next(x for x in catalog.models() if x["id"] == "kimi-k3.2-flash")
    assert m["ratio"] == "0.08x"
    assert m["context"] == 1_000_000  # 支持 1m 档的模型默认对齐 1M 窗口
    assert m["tags"] == ["新上线"]
    assert m["reasoning_effort_default"] == 5
    assert m["reasoning_effort_options"] == [3, 5, 7]


def test_get_by_alias_legacy_and_item_key():
    assert catalog.get("doubao")["item_key"] == "auto_tier_balance"
    assert catalog.get("deepseek")["item_key"] == "person-deepseek-v4-1-flash-261017"
    # 旧友好 id 仍能路由到新条目（改名不破坏已有配置）
    assert catalog.get("kimi-k3.1-pro-fast")["item_key"] == "person-kimi-k3-1-pro-highspeed-261111"
    assert catalog.get("deepseek-v4-flash-1214")["item_key"] == "person-deepseek-v4-1-flash-261017"
    # 上游 key 直传也能路由
    spec = catalog.get("person-kimi-k3-1-pro-261111")
    assert spec is not None and spec["item_key"] == "person-kimi-k3-1-pro-261111"
    assert catalog.get("person-kimi-k3-2-flash")["item_key"] == "person-kimi-k3-2-flash"
    assert catalog.get("person-kimi-k3-2-flash")["ratio"] == "0.08x"


def test_get_unknown_returns_none():
    assert catalog.get("no-such-model") is None
    assert catalog.get("") is None


def test_apply_menu_maps_by_name_and_updates_key_ratio_window():
    """菜单刷新：按名称归并到友好 id（换 key 不堆叠）、倍率/窗口/标签/档位以菜单为准。"""
    count = catalog.apply_menu(_REAL_MENU_ITEMS)
    assert count == 4
    spec = catalog.get("doubao-2.1-pro")
    assert spec["item_key"] == "seed-pro-60b"
    assert spec["ratio"] == "0.65x"
    assert spec["tags"] == ["即将下线"]
    assert spec["effort"] == {"default": 5, "options": [3, 4, 5]}
    d = catalog.get("kimi-k3.2-flash")
    assert d["ratio"] == "0.08x" and d["context"] == 1_000_000  # 含 1m 选项 → 1M 窗口
    assert d["context_options"] == ["256k", "300k", "1m"]
    assert d["effort"] == {"default": 5, "options": [3, 5, 7]}
    assert d["extra"] == {"memory_profile": "300k_230", "total_window_size": "300000"}
    # 菜单里没出现的旧条目不再保留（上游下线了不该继续路由）
    assert catalog.get("glm-5.4") is None
    assert len(catalog.model_ids()) == 4


def test_apply_menu_upstream_key_change_does_not_duplicate():
    """同一显示名换 key（5 → seed-pro-60b）仍落到同一个友好 id，不产生重复项。"""
    catalog.reset()
    catalog.apply_menu([{"model_item_key": "seed-pro-60b", "item_id": "10001", "name": "豆包 2.1 Pro"}])
    ids = catalog.model_ids()
    assert ids == ["doubao-2.1-pro"]
    # 重复刷新同一菜单仍只是一条
    catalog.apply_menu([{"model_item_key": "seed-pro-60b", "item_id": "10001", "name": "豆包 2.1 Pro"}])
    assert catalog.model_ids() == ["doubao-2.1-pro"]


def test_apply_menu_new_unknown_model_gets_readable_slug():
    catalog.apply_menu([
        {"model_item_key": "person-seed-1-5-pro", "item_id": "10001", "name": "Seed 1.5 Pro"},
        {"model_item_key": "person-unknown-x", "item_id": "10001", "name": "新模型 X"},
    ])
    ids = catalog.model_ids()
    assert "seed-1.5-pro" in ids
    assert any(i.startswith("x") or "unknown" in i for i in ids)


def test_apply_menu_empty_keeps_catalog():
    before = catalog.model_ids()
    assert catalog.apply_menu([]) == 0
    assert catalog.model_ids() == before


def test_snapshot_restore_roundtrip_keeps_all_fields():
    """快照往返不丢 item_id / ratio / extra / effort / tags（旧版 restore 丢字段）。"""
    catalog.apply_menu(_REAL_MENU_ITEMS)
    snap = catalog.snapshot()
    assert snap and all("item_key" in m for m in snap)
    catalog.reset()
    assert catalog.get("kimi-k3.2-flash")["item_key"] == "person-kimi-k3-2-flash"
    assert catalog.get("glm-5.4") is not None  # reset 后是静态表
    assert catalog.restore(snap) is True
    assert catalog.get("glm-5.4") is None  # 恢复成刷新的 4 条
    d = catalog.get("kimi-k3.2-flash")
    assert d["item_id"] == "10001"
    assert d["ratio"] == "0.08x"
    assert d["extra"] == {"memory_profile": "300k_230", "total_window_size": "300000"}
    assert d["effort"] == {"default": 5, "options": [3, 5, 7]}
    assert d["tags"] == ["新上线"]
    assert d["mode_id"] == "3"


def test_restore_rejects_bad_shapes():
    assert catalog.restore([]) is False
    assert catalog.restore([{"id": "x"}]) is False
    assert catalog.restore([{"id": "", "item_key": "9"}]) is False


def test_models_include_tool_call_and_context():
    m = next(x for x in catalog.models() if x["id"] == "deepseek-v4-flash")
    assert m["tool_call"] is True
    assert m["context"] == 1_000_000  # 支持 1m 档的模型默认对齐 1M 窗口
    assert m["ratio"] == "0.01x"
