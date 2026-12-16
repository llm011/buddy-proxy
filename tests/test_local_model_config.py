"""本机私有模型配置覆盖测试。"""

from __future__ import annotations

import json

from buddy_proxy.core import model_config


def test_bundled_config_loads_without_local_overlay():
    data = model_config.load_models_config(include_local=False)
    assert data["models"]
    assert any(m.get("provider") == "traepat" for m in data["models"])


def test_local_overlay_replaces_only_trapat_entries(monkeypatch, tmp_path):
    local = tmp_path / "traepat_models.local.json"
    local.write_text(json.dumps({
        "models": [
            {"id": "local-only-model", "provider": "traepat", "gateway": "plus"},
            {"id": "should-not-matter", "provider": "other"},
        ]
    }), encoding="utf-8")
    monkeypatch.setenv("TRAE_PAT_MODELS_LOCAL_FILE", str(local))

    data = model_config.load_models_config()
    traepat = [m for m in data["models"] if m.get("provider") == "traepat"]

    assert [m["id"] for m in traepat] == ["local-only-model"]
    assert any(m.get("id") == "auto" for m in data["models"])
    assert all(m.get("id") != "should-not-matter" for m in data["models"])


def test_missing_or_broken_local_overlay_falls_back(monkeypatch, tmp_path):
    missing = tmp_path / "missing.json"
    monkeypatch.setenv("TRAE_PAT_MODELS_LOCAL_FILE", str(missing))
    assert model_config.load_models_config()["models"]

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("TRAE_PAT_MODELS_LOCAL_FILE", str(broken))
    assert model_config.load_models_config()["models"]
