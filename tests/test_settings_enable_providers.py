"""设置页「勾选启用未注册通道」的行为契约（离线，不访问上游）。

背景：通道注册只由 CLI flag / ``{PREFIX}_ENABLED=1`` 驱动，而设置页原来只列
``state.providers``。用户不知道启动参数时，这些通道在设置页**既看不见也开不了**
（实测：GET 只有已注册的那几条，settings.json 也只有黑名单没有白名单）。

这组测试盯住新增的三件事：

1. ``enabled_providers`` 的白名单：手写 settings.json 敲错名字不能变成
   ``setattr(args, 任意名, True)``；
2. 启动时 ``apply_enabled_providers`` 把白名单并进 ``args``；
3. ``/ui/api/provider-toggle`` 对未注册通道的三条路径（可开 / 无独立开关 / 未知）。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from buddy_proxy import __main__ as main
from buddy_proxy.core import settings as settings_mod
from buddy_proxy.core import state as state_mod


# ---------------------------------------------------------------------------
# configured_enabled_providers
# ---------------------------------------------------------------------------


def test_configured_enabled_providers_only_accepts_flag_providers():
    """白名单过滤 + strip；脏数据（未知 id / 非字符串 / 非 list）一律丢弃。"""
    assert settings_mod.configured_enabled_providers({
        "enabled_providers": ["glm", "nope", "minimax-code", " zcode "],
    }) == {"glm", "minimax-code", "zcode"}

    # 没有独立开关的通道不能通过白名单：勾了也注册不了，只会误导人
    assert settings_mod.configured_enabled_providers({
        "enabled_providers": ["traepat", "traeintl", "runninghub", "codebuddy"],
    }) == set()

    assert settings_mod.configured_enabled_providers({}) == set()
    assert settings_mod.configured_enabled_providers({"enabled_providers": None}) == set()
    assert settings_mod.configured_enabled_providers({"enabled_providers": "glm"}) == set()
    assert settings_mod.configured_enabled_providers({
        "enabled_providers": ["glm", 1, None, {"a": 1}],
    }) == {"glm"}


def test_default_disabled_branch_yields_to_enabled_but_explicit_does_not():
    """默认停用分支要让位给 enabled，否则勾选的通道重启后仍被历史默认值停掉。

    显式写下的 ``disabled_providers`` 不让位：那是用户手动停用的决定，
    toggle 勾选启用时会顺手把它摘掉（见 ``test_toggle_..._drops_blacklist``）。
    """
    registered = {"codebuddy", "trae", "comate", "glm", "mimo"}

    assert settings_mod.configured_disabled_providers({}, registered) == {"glm", "mimo"}
    assert settings_mod.configured_disabled_providers(
        {"enabled_providers": ["glm"]}, registered,
    ) == {"mimo"}
    assert settings_mod.configured_disabled_providers(
        {"disabled_providers": ["glm"]}, registered,
    ) == {"glm"}


# ---------------------------------------------------------------------------
# apply_enabled_providers
# ---------------------------------------------------------------------------


def test_apply_enabled_providers_flips_existing_flags_only():
    """只翻 args 上真实存在的开关；``minimax-code`` → ``args.minimax_code``。"""
    args = SimpleNamespace(minimax_code=False, glm=False, trae=False)
    applied = main.apply_enabled_providers(args, {"enabled_providers": ["minimax-code", "glm"]})

    assert sorted(applied) == ["glm", "minimax-code"]
    assert args.minimax_code is True
    assert args.glm is True
    assert args.trae is False


def test_apply_enabled_providers_never_adds_wild_attrs():
    """第二道保险：白名单之外的名字不会给 args 添野字段。"""
    args = SimpleNamespace(glm=False)
    assert main.apply_enabled_providers(args, {"enabled_providers": ["evil", "glm"]}) == ["glm"]
    assert not hasattr(args, "evil")


# ---------------------------------------------------------------------------
# /ui/api/provider-toggle 未注册通道
# ---------------------------------------------------------------------------


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("BUDDY_PROXY_SETTINGS", str(tmp_path / "settings.json"))
    state = SimpleNamespace(
        providers={"trae": SimpleNamespace(name="Trae")},
        disabled_providers=set(),
        default_model=None,
        default_provider="codebuddy",
        load_balance=set(),
        session_rotation=set(),
        disabled_accounts=set(),
    )
    monkeypatch.setattr(state_mod, "proxy_state", state)
    return TestClient(main.app), state


def test_toggle_unregistered_flag_provider_writes_enabled_and_waits_restart(client):
    api, _state = client
    response = api.post("/ui/api/provider-toggle", json={"provider": "glm", "disabled": False})

    assert response.status_code == 200
    body = response.json()
    assert body == {"ok": True, "provider": "glm", "disabled": False, "pending_restart": True}
    assert settings_mod.load_settings()["enabled_providers"] == ["glm"]

    # 设置页要能看到「已勾选、但还没注册」
    row = next(r for r in api.get("/ui/api/settings").json()["providers"] if r["id"] == "glm")
    assert row["registered"] is False
    assert row["enabled"] is True
    assert row["can_enable"] is True


def test_toggle_unregistered_drops_blacklist_so_restart_actually_enables(client):
    """历史黑名单里留着它时，勾选启用要顺手摘掉——否则重启后是「注册了但仍停用」。"""
    api, state = client
    state.disabled_providers = {"glm", "mimo"}

    response = api.post("/ui/api/provider-toggle", json={"provider": "glm", "disabled": False})

    assert response.status_code == 200
    assert state.disabled_providers == {"mimo"}
    assert settings_mod.load_settings()["disabled_providers"] == ["mimo"]
    assert settings_mod.load_settings()["enabled_providers"] == ["glm"]


def test_toggle_unregistered_again_removes_from_enabled(client):
    api, _state = client
    api.post("/ui/api/provider-toggle", json={"provider": "glm", "disabled": False})
    response = api.post("/ui/api/provider-toggle", json={"provider": "glm", "disabled": True})

    assert response.status_code == 200
    assert response.json() == {
        "ok": True, "provider": "glm", "disabled": True, "pending_restart": False,
    }
    assert settings_mod.load_settings()["enabled_providers"] == []


def test_toggle_unregistered_without_own_flag_returns_400_with_real_hint(client):
    """没有独立开关的通道拒绝勾选，但要把真实开法写在报错里，而不是「未知通道」。"""
    api, _state = client
    response = api.post("/ui/api/provider-toggle", json={"provider": "traepat"})

    assert response.status_code == 400
    message = response.json()["detail"]["error"]["message"]
    assert "没有独立开关" in message
    assert "TRAE_PAT_BEARER" in message
    assert settings_mod.load_settings().get("enabled_providers") in (None, [])


def test_toggle_unknown_provider_still_404(client):
    api, _state = client
    response = api.post("/ui/api/provider-toggle", json={"provider": "nope"})
    assert response.status_code == 404
