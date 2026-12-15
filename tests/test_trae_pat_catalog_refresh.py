"""Trae PAT「重新拉取」上游目录的离线测试。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from buddy_proxy.trae import pat
from buddy_proxy.trae.pat import catalog as pat_catalog
from buddy_proxy.trae.pat_provider import TraePatProvider


@pytest.fixture(autouse=True)
def _isolate_discovered_catalog(monkeypatch):
    pat.clear_discovered_models()
    monkeypatch.setenv("TRAE_PAT_BEARER_PROFILES", '[{"id":"primary","bearer":"b"}]')
    monkeypatch.setenv("TRAE_PAT_PLUS_GATEWAY", "https://offline.invalid")
    monkeypatch.setenv("WB_TRAE_NATIVE_FUNCTION", "chat_v3")
    yield
    pat.clear_discovered_models()


def _entry(name: str, **overrides) -> dict:
    entry = {
        "config_name": name,
        "config_switch": True,
        "is_invisible_to_user": False,
        "display_config": {
            "display_name": name.title(),
            "multimodal": True,
        },
        "context_window_tokens": {"dev": 128000, "max": 1000000},
    }
    entry.update(overrides)
    return entry


def test_parse_catalog_entry_normalizes_new_model():
    record = pat_catalog.parse_catalog_entry(
        _entry("DeepSeek-V4-Pro-Official", model_type="reasoning_model"), "chat_v3"
    )
    assert record == {
        "id": "deepseek-v4-pro-official",
        "config_name": "DeepSeek-V4-Pro-Official",
        "upstream_model": "DeepSeek-V4-Pro-Official",
        "display_name": "Deepseek-V4-Pro-Official",
        "max_input": 128000,
        "reasoning": True,
        "images": True,
        "function": "chat_v3",
    }


def test_parse_catalog_entry_reads_nested_reasoning_flag():
    record = pat_catalog.parse_catalog_entry(_entry(
        "Some-New-Model",
        display_config={
            "display_name": "Some New Model",
            "model_type": "reasoning_model",
            "features": {"reasoning": {"enable": True}},
        },
    ))
    assert record is not None
    assert record["reasoning"] is True


@pytest.mark.parametrize(
    "entry",
    [
        _entry("summary"),
        _entry("custom_model_test"),
        _entry("custom_openai_compatible//gpt-x"),
        _entry("hidden-model", is_invisible_to_user=True),
        _entry("off-model", config_switch=False),
        _entry("builder-model", display_config={"builder": True}),
        _entry("user-custom", display_config={"is_custom_model": True}),
    ],
)
def test_parse_catalog_entry_filters_non_conversation_or_hidden(entry):
    assert pat_catalog.parse_catalog_entry(entry) is None


def test_merge_discovered_catalog_makes_model_callable_and_preserves_static():
    added = pat.merge_discovered_catalog([
        {
            "id": "zz-new-model",
            "config_name": "ZZ-New-Model",
            "upstream_model": "ZZ-New-Model",
            "display_name": "ZZ New",
            "max_input": 256000,
            "reasoning": True,
            "images": False,
            "function": "solo_agent",
        },
        # 静态目录已有 glm-5.3（忽略大小写）：不得覆盖人工配置。
        {"id": "glm-5.3", "config_name": "glm-5.3", "display_name": "Upstream GLM"},
    ])

    assert added == ["zz-new-model"]
    assert pat.is_pat_model("zz-new-model")
    assert pat.pat_gateway_is_plus("zz-new-model")
    assert pat.PAT_MODELS["zz-new-model"] == ("ZZ-New-Model", "ZZ-New-Model")
    assert pat.PAT_MODEL_FUNCTIONS["zz-new-model"] == "solo_agent"
    meta = pat.pat_model_meta()
    assert meta["zz-new-model"]["name"] == "ZZ New"
    assert meta["zz-new-model"]["max_input"] == 256000
    assert "catalog_discovered" in meta["zz-new-model"]

    # 幂等：同一轮/下一轮刷新不重复报新增。
    assert pat.merge_discovered_catalog([
        {"id": "zz-new-model", "config_name": "ZZ-New-Model"},
    ]) == []


def test_refresh_pat_catalog_merges_default_and_solo_tables(monkeypatch):
    monkeypatch.setattr(
        pat, "_get_profile_credentials",
        lambda profile, **kwargs: SimpleNamespace(token="t", uid="u"),
    )

    def fake_fetch(plus, credentials, function):
        assert plus == "https://offline.invalid"
        if function == "chat_v3":
            return [_entry("qwen4-max"), _entry("glm-5.3")]
        if function == "solo_agent":
            return [_entry("kimi-k3.1-pro")]
        return []

    monkeypatch.setattr(pat_catalog, "fetch_catalog_table", fake_fetch)
    result = pat_catalog.refresh_pat_catalog()

    assert set(result["added"]) == {"qwen4-max", "kimi-k3.1-pro"}
    assert pat.is_pat_model("qwen4-max")
    assert pat.is_pat_model("kimi-k3.1-pro")
    # 默认表已有的模型不被强制改成 solo function。
    assert "qwen4-max" not in pat.PAT_MODEL_FUNCTIONS
    assert pat.PAT_MODEL_FUNCTIONS["kimi-k3.1-pro"] == "solo_agent"
    # 静态模型虽然出现在上游表里，但不算运行时新增。
    assert "glm-5.3" not in pat.PAT_DISCOVERED_MODELS


def test_provider_refresh_models_returns_discovered_models(monkeypatch):
    from buddy_proxy.trae import pat_provider

    monkeypatch.setattr(pat_provider, "pat_enabled", lambda: True)

    def fake_refresh():
        pat.merge_discovered_catalog([
            {"id": "zz-provider-new", "config_name": "ZZ-Provider-New",
             "display_name": "ZZ Provider New"},
        ])
        return {"count": 1, "added": ["zz-provider-new"]}

    monkeypatch.setattr(pat_catalog, "refresh_pat_catalog", fake_refresh)
    provider = TraePatProvider()

    assert callable(provider.refresh_models)
    models = asyncio.run(provider.refresh_models(force=True))
    assert any(m["id"] == "zz-provider-new" for m in models)
