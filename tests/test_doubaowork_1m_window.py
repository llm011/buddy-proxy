"""DoubaoWork 1m 上下文档对齐测试（纯本地，无网络）。"""
from __future__ import annotations

import pytest

from buddy_proxy.doubaowork import catalog, protocol


@pytest.fixture(autouse=True)
def _reset_catalog():
    catalog.reset()
    yield
    catalog.reset()


def test_static_models_supporting_1m_declare_1m_context():
    k = catalog.get("kimi-k3.2-flash")
    assert k["context"] == 1_000_000
    assert k["memory_profile_key"] == "1m"
    # 无 1m 选项的模型不虚标
    for mid in ("minimax-m4", "step-5"):
        s = catalog.get(mid)
        assert s["context"] == 300000
        assert not s.get("memory_profile_key")


def test_build_payload_sets_memory_profile_key_only():
    req = protocol.CompletionRequest(
        text="hi", model_item_key="person-kimi-k3-2-flash",
        memory_profile_key="1m",
        model_extra_params={"memory_profile": "300k_230", "total_window_size": "300000"},
    )
    p = protocol.build_payload(req)
    mc = p["option"]["model_config"]
    assert mc["memory_profile_key"] == "1m"
    # model_extra_params 保持服务端默认不动
    assert mc["model_extra_params"]["total_window_size"] == "300000"


def test_restore_old_300k_snapshot_upgrades_and_keeps_1m():
    snap = catalog.models()
    for item in snap:
        if item["id"] == "kimi-k3.2-flash":
            item["context"] = 300000
            item.pop("memory_profile_key", None)
    assert catalog.restore(snap)
    k = catalog.get("kimi-k3.2-flash")
    assert k["context"] == 1_000_000
    assert k["memory_profile_key"] == "1m"


def test_apply_menu_promotes_1m_option_dicts():
    # 上游 context_length_config.option_list 是 dict 列表
    items = [{
        "model_item_key": "person-kimi-k3-2-flash",
        "item_id": "10001",
        "name": "Kimi K3.2 Flash",
        "model_extra_params": {"memory_profile": "300k_230", "total_window_size": "300000"},
        "context_length_config": {
            "default_key": "300k",
            "option_list": [{"key": "256k"}, {"key": "300k"}, {"key": "1m"}],
        },
    }]
    assert catalog.apply_menu(items) == 1
    s = catalog.get("kimi-k3.2-flash")
    assert s["context_options"] == ["256k", "300k", "1m"]
    assert s["context"] == 1_000_000
    assert s["memory_profile_key"] == "1m"
