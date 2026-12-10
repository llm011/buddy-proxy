from __future__ import annotations

import json
import os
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
