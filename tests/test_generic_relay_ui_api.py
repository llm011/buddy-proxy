from __future__ import annotations

import json
import os
import pathlib
import stat
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from buddy_proxy.core import state as state_mod
from buddy_proxy.core.state import app
# 导入 UI 包才会把 /ui/api/* 路由注册到同一个 app。
from buddy_proxy.web import ui as _ui  # noqa: F401
from buddy_proxy.providers.generic_relay import GenericRelayProvider


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("BUDDY_PROXY_STATE_DIR", str(tmp_path))
    state = SimpleNamespace(providers={}, default_model=None)
    monkeypatch.setattr(state_mod, "proxy_state", state)
    client = TestClient(app)
    return tmp_path, state, client


def _payload(**overrides):
    relay = {
        "id": "relay-a",
        "name": "Test Relay",
        "base_url": "http://gw.test",
        "api": "anthropic-messages",
        "auth": "bearer",
        "models": [{"id": "fast", "upstream_id": "vendor/real", "contextWindow": 128000}],
    }
    relay.update(overrides)
    return {"relay": relay, "api_key": "sk-test-secret"}


def test_save_list_and_hot_register(env):
    tmp_path, state, client = env
    r = client.post("/ui/api/generic-relays/save", json=_payload())
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["relay"]["id"] == "relay-a"
    assert data["relay"]["has_api_key"] is True
    assert "sk-test-secret" not in r.text

    config_path = tmp_path / "generic_relays.json"
    key_path = tmp_path / "generic_relays" / "relay-a.key"
    assert config_path.exists() and key_path.exists()
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    assert json.loads(config_path.read_text())["relays"][0]["models"][0]["upstream_id"] == "vendor/real"

    provider = state.providers["relay-a"]
    assert isinstance(provider, GenericRelayProvider)
    assert provider.accepts_model("relay-a/fast")

    g = client.get("/ui/api/generic-relays")
    assert g.status_code == 200
    item = g.json()["relays"][0]
    assert item["base_url"] == "http://gw.test"
    assert item["has_api_key"] is True
    assert "sk-test-secret" not in g.text


def test_edit_without_key_keeps_existing_key(env):
    _, _, client = env
    assert client.post("/ui/api/generic-relays/save", json=_payload()).status_code == 200
    payload = _payload(name="Renamed")
    payload["api_key"] = ""
    r = client.post("/ui/api/generic-relays/save", json=payload)
    assert r.status_code == 200, r.text
    assert r.json()["relay"]["has_api_key"] is True


def test_create_without_key_is_rejected(env, monkeypatch):
    monkeypatch.delenv("GENERIC_RELAY_RELAY_A_API_KEY", raising=False)
    _, _, client = env
    payload = _payload()
    payload["api_key"] = ""
    r = client.post("/ui/api/generic-relays/save", json=payload)
    assert r.status_code == 400
    assert "API Key" in r.json()["detail"]["error"]["message"]


def test_ui_includes_relay_manager_and_github_link(env):
    _, _, client = env
    html = client.get("/ui").text
    assert "/ui/app_generic_relays.js" in html
    assert 'href="https://github.com/llm011/buddy-proxy"' in html
    assert 'target="_blank"' in html
    assert "rel=\"noopener noreferrer\"" in html


def test_invalid_relay_is_rejected(env):
    _, _, client = env
    r = client.post("/ui/api/generic-relays/save", json=_payload(id="Bad ID"))
    assert r.status_code == 400


def test_delete_removes_provider_and_key(env):
    tmp_path, state, client = env
    assert client.post("/ui/api/generic-relays/save", json=_payload()).status_code == 200
    r = client.post("/ui/api/generic-relays/delete", json={"id": "relay-a"})
    assert r.status_code == 200, r.text
    assert "relay-a" not in state.providers
    assert not (tmp_path / "generic_relays" / "relay-a.key").exists()
    assert client.get("/ui/api/generic-relays").json()["relays"] == []


def test_ui_save_without_key_preserves_advanced_fields(env):
    tmp_path, _, client = env
    config_path = tmp_path / "generic_relays.json"
    config_path.write_text(json.dumps({"version": 1, "relays": [{
        "id": "relay-a",
        "name": "Old",
        "base_url": "http://gw.test",
        "api": "openai-chat",
        "auth": "bearer",
        "api_key_env": "RELAY_A_TOKEN",
        "api_key_file": "custom.key",
        "headers": {"X-Test-Header": "kept"},
        "models": [{"id": "old"}],
    }]}), encoding="utf-8")

    payload = _payload(name="Renamed")
    payload["api_key"] = ""
    r = client.post("/ui/api/generic-relays/save", json=payload)
    assert r.status_code == 200, r.text
    saved = json.loads(config_path.read_text())["relays"][0]
    assert saved["name"] == "Renamed"
    assert saved["api_key_env"] == "RELAY_A_TOKEN"
    assert saved["api_key_file"] == "custom.key"
    assert saved["headers"] == {"X-Test-Header": "kept"}


def test_ui_save_with_new_key_makes_default_file_authoritative(env):
    tmp_path, state, client = env
    config_path = tmp_path / "generic_relays.json"
    config_path.write_text(json.dumps({"version": 1, "relays": [{
        "id": "relay-a",
        "name": "Old",
        "base_url": "http://gw.test",
        "api": "openai-chat",
        "auth": "bearer",
        "api_key_env": "RELAY_A_TOKEN",
        "api_key_file": "custom.key",
        "models": [{"id": "old"}],
    }]}), encoding="utf-8")

    payload = _payload(name="Renamed")
    payload["api_key"] = "new-secret"
    r = client.post("/ui/api/generic-relays/save", json=payload)
    assert r.status_code == 200, r.text
    saved = json.loads(config_path.read_text())["relays"][0]
    assert "api_key_env" not in saved
    assert "api_key_file" not in saved
    assert (tmp_path / "generic_relays" / "relay-a.key").read_text().strip() == "new-secret"

    provider = state.providers["relay-a"]
    assert isinstance(provider, GenericRelayProvider)
    assert provider._resolve_api_key() == "new-secret"


def test_unchanged_relay_provider_instance_is_reused(env):
    _, state, client = env
    assert client.post("/ui/api/generic-relays/save", json=_payload()).status_code == 200
    first = state.providers["relay-a"]
    assert client.post("/ui/api/generic-relays/save", json=_payload()).status_code == 200
    assert state.providers["relay-a"] is first


def test_save_rejects_reserved_and_live_builtin_ids(env):
    _, state, client = env
    r = client.post("/ui/api/generic-relays/save", json=_payload(id="deepseek"))
    assert r.status_code == 400

    state.providers["busy-channel"] = object()
    r = client.post("/ui/api/generic-relays/save", json=_payload(id="busy-channel"))
    assert r.status_code == 400


def test_cross_origin_post_is_rejected(env):
    _, _, client = env
    r = client.post(
        "/ui/api/generic-relays/save",
        json=_payload(),
        headers={"Origin": "https://evil.example"},
    )
    assert r.status_code == 403


def test_discover_renamed_draft_uses_old_default_key(env, monkeypatch):
    _, _, client = env
    assert client.post("/ui/api/generic-relays/save", json=_payload(id="old-a")).status_code == 200

    async def fake_fetch(self):
        assert self._resolve_api_key() == "sk-test-secret"
        return [{"id": "m1", "name": "M1"}]

    monkeypatch.setattr(GenericRelayProvider, "fetch_remote_models", fake_fetch)
    r = client.post(
        "/ui/api/generic-relays/discover",
        json={
            "relay": {
                "id": "new-a",
                "base_url": "http://gw.test",
                "api": "openai-chat",
                "models": [],
            },
            "api_key": "",
            "old_id": "old-a",
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["models"][0]["id"] == "m1"


def test_discovery_ui_keeps_old_id_and_hidden_rule():
    root = pathlib.Path(__file__).resolve().parents[1]
    js = (root / "src/buddy_proxy/web/static/app_generic_relays.js").read_text(encoding="utf-8")
    css = (root / "src/buddy_proxy/web/static/style.css").read_text(encoding="utf-8")
    assert "old_id: payload.old_id" in js
    assert ".gr-discover-panel[hidden]" in css


def test_discover_draft_models_without_saving(env, monkeypatch):
    _, _, client = env

    async def fake_fetch(self):
        return [
            {
                "id": "upstream-model",
                "name": "Upstream Model",
                "context_window": 128000,
                "images": True,
                "tool_call": True,
            }
        ]

    monkeypatch.setattr(GenericRelayProvider, "fetch_remote_models", fake_fetch)
    r = client.post(
        "/ui/api/generic-relays/discover",
        json={
            "relay": {
                "id": "draft",
                "base_url": "http://gw.test",
                "api": "openai-chat",
                "models": [],
            },
            "api_key": "sk-test",
        },
    )
    assert r.status_code == 200, r.text
    models = r.json()["models"]
    assert models[0]["id"] == "upstream-model"
    assert models[0]["context_window"] == 128000
    assert models[0]["tool_call"] is True

    config_path = env[0] / "generic_relays.json"
    assert not config_path.exists()


def test_rename_migrates_key_config_and_settings(env):
    tmp_path, state, client = env
    from buddy_proxy.core import settings as settings_mod

    initial = _payload(id="old-a")
    assert client.post("/ui/api/generic-relays/save", json=initial).status_code == 200
    settings_mod.save_settings({
        "disabled_providers": ["old-a"],
        "default_provider": "old-a",
        "default_model": "old-a/fast",
        "model_order": {"old-a/fast": ["old-a/fast"]},
    })

    renamed = _payload(id="new-a")
    renamed["old_id"] = "old-a"
    renamed["api_key"] = ""
    r = client.post("/ui/api/generic-relays/save", json=renamed)
    assert r.status_code == 200, r.text
    assert r.json()["renamed"] is True

    config = json.loads((tmp_path / "generic_relays.json").read_text())
    assert [item["id"] for item in config["relays"]] == ["new-a"]
    assert not (tmp_path / "generic_relays" / "old-a.key").exists()
    assert (tmp_path / "generic_relays" / "new-a.key").read_text().strip() == "sk-test-secret"

    saved_settings = settings_mod.load_settings()
    assert saved_settings["disabled_providers"] == ["new-a"]
    assert saved_settings["default_provider"] == "new-a"
    assert saved_settings["default_model"] == "new-a/fast"
    assert saved_settings["model_order"] == {"new-a/fast": ["new-a/fast"]}
    assert "old-a" not in state.providers
    assert isinstance(state.providers["new-a"], GenericRelayProvider)


def test_rename_updates_explicit_default_key_file_reference(env):
    tmp_path, _, client = env
    assert client.post("/ui/api/generic-relays/save", json=_payload(id="old-a")).status_code == 200

    config_path = tmp_path / "generic_relays.json"
    config = json.loads(config_path.read_text())
    config["relays"][0]["api_key_file"] = "generic_relays/old-a.key"
    config_path.write_text(json.dumps(config), encoding="utf-8")

    payload = _payload(id="new-a")
    payload["old_id"] = "old-a"
    payload["api_key"] = ""
    r = client.post("/ui/api/generic-relays/save", json=payload)
    assert r.status_code == 200, r.text
    assert r.json()["relay"]["has_api_key"] is True

    saved = json.loads(config_path.read_text())["relays"][0]
    assert saved["id"] == "new-a"
    assert "api_key_file" not in saved
    assert (tmp_path / "generic_relays" / "new-a.key").exists()
    assert not (tmp_path / "generic_relays" / "old-a.key").exists()


def test_rename_with_new_key_removes_old_key_file(env):
    tmp_path, _, client = env
    assert client.post("/ui/api/generic-relays/save", json=_payload(id="old-a")).status_code == 200

    payload = _payload(id="new-a")
    payload["old_id"] = "old-a"
    payload["api_key"] = "new-secret"
    r = client.post("/ui/api/generic-relays/save", json=payload)
    assert r.status_code == 200, r.text
    assert not (tmp_path / "generic_relays" / "old-a.key").exists()
    assert (tmp_path / "generic_relays" / "new-a.key").read_text().strip() == "new-secret"


def test_rename_to_existing_id_is_rejected(env):
    _, _, client = env
    assert client.post("/ui/api/generic-relays/save", json=_payload(id="old-a")).status_code == 200
    assert client.post("/ui/api/generic-relays/save", json=_payload(id="new-a")).status_code == 200

    payload = _payload(id="new-a")
    payload["old_id"] = "old-a"
    payload["api_key"] = ""
    r = client.post("/ui/api/generic-relays/save", json=payload)
    assert r.status_code == 400


def test_auth_default_linkage_is_present():
    root = pathlib.Path(__file__).resolve().parents[1]
    js = (root / "src/buddy_proxy/web/static/app_generic_relays.js").read_text(encoding="utf-8")
    assert "function recommendedGenericAuth" in js
    assert "api.anthropic.com" in js
    assert "authTouched" in js
    assert "gr-auth-hint" in js
    assert "testGenericRelayDraftRow" in js
    assert "gr-row-test-btn" in js
    assert "/ui/api/generic-relays/test-draft" in js


def test_test_draft_openai_chat_success(env, monkeypatch):
    from fastapi.responses import JSONResponse

    _, _, client = env
    relay = _payload()["relay"]
    relay["api"] = "openai-chat"

    async def fake_forward(self, body, protocol, original=None):
        assert protocol == "openai"
        assert body["model"] == "fast"
        return JSONResponse({
            "choices": [{"message": {"content": "可用"}}],
            "usage": {"total_tokens": 12},
        })

    monkeypatch.setattr(GenericRelayProvider, "forward", fake_forward)
    r = client.post(
        "/ui/api/generic-relays/test-draft",
        json={"relay": relay, "api_key": "sk-test", "model": "fast"},
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["ok"] is True
    assert data["mode"] == "chat"
    assert data["content"] == "可用"


def test_test_draft_without_model_discovers_models(env, monkeypatch):
    _, _, client = env
    relay = _payload()["relay"]
    relay["models"] = []

    async def fake_fetch(self):
        return [{"id": "m1"}, {"id": "m2"}]

    monkeypatch.setattr(GenericRelayProvider, "fetch_remote_models", fake_fetch)
    r = client.post(
        "/ui/api/generic-relays/test-draft",
        json={"relay": relay, "api_key": "sk-test"},
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["ok"] is True
    assert data["mode"] == "models"
    assert data["model_count"] == 2


def test_ui_save_without_quota_declaration_keeps_it(env):
    """表单不暴露额度声明：在界面上改个显示名，额度卡不能跟着消失。"""
    tmp_path, state, client = env
    config_path = tmp_path / "generic_relays.json"
    quota = {
        "path": "/coding_plan/remains",
        "items_path": "model_remains",
        "ok_path": "base_resp.status_code",
        "ok_value": 0,
        "windows": [{"label": "5 小时窗口", "remaining_percent": "pct", "reset": "end_time"}],
    }
    config_path.write_text(json.dumps({"version": 1, "relays": [{
        "id": "relay-a",
        "name": "Old",
        "base_url": "http://gw.test",
        "api": "openai-chat",
        "auth": "bearer",
        "models": [{"id": "old"}],
        "quota": quota,
    }]}), encoding="utf-8")

    payload = _payload(name="Renamed")
    payload["api_key"] = ""
    r = client.post("/ui/api/generic-relays/save", json=payload)
    assert r.status_code == 200, r.text
    saved = json.loads(config_path.read_text())["relays"][0]
    assert saved["name"] == "Renamed"
    assert saved["quota"] == quota
    # 热注册出来的 provider 也要带着声明，否则改完要重启才出额度卡
    assert state.providers["relay-a"].config.quota == quota


def test_bad_quota_declaration_does_not_break_settings_ui(env):
    """声明写错时设置弹窗要照常列出渠道，并标出「额度声明有误」。"""
    tmp_path, state, client = env
    bad = {"path": "coding_plan/remains", "windows": [{"label": "w", "remaining_percent": "p"}]}
    (tmp_path / "generic_relays.json").write_text(json.dumps({"version": 1, "relays": [
        {"id": "good", "base_url": "http://a.test", "api": "openai-chat",
         "models": [{"id": "m"}]},
        {"id": "typo", "base_url": "http://b.test", "api": "openai-chat",
         "models": [{"id": "m"}], "quota": bad},
    ]}), encoding="utf-8")

    r = client.get("/ui/api/generic-relays")
    assert r.status_code == 200, r.text
    relays = {x["id"]: x for x in r.json()["relays"]}
    assert set(relays) == {"good", "typo"}
    assert relays["typo"]["has_quota"] is False
    assert "path" in relays["typo"]["quota_error"]
    assert relays["good"]["quota_error"] is None

    # 界面上保存一次不能替用户把坏声明删掉
    payload = {"relay": {"id": "typo", "name": "Renamed", "base_url": "http://b.test",
                         "api": "openai-chat", "auth": "bearer", "models": [{"id": "m"}]},
               "api_key": "", "old_id": "typo"}
    assert client.post("/ui/api/generic-relays/save", json=payload).status_code == 200
    saved = json.loads((tmp_path / "generic_relays.json").read_text())["relays"]
    assert next(x for x in saved if x["id"] == "typo")["quota"] == bad
