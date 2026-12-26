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

import json
import pathlib
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from buddy_proxy import __main__ as main
from buddy_proxy.core import settings as settings_mod
from buddy_proxy.core import state as state_mod

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_APP = (_ROOT / "src/buddy_proxy/web/static/app.js").read_text(encoding="utf-8")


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


def test_default_disabled_branch_yields_by_real_id_for_renamed_flags():
    """``--gemini`` 注册出的是 ``gemini-cli``：让位必须按真实 id 减。

    白名单存 flag 名（``apply_enabled_providers`` 要拿它翻 ``args.gemini``），
    而 ``registered`` 里装的是注册后的 id。拿 ``gemini`` 去减 ``gemini-cli``
    减不掉 —— 勾选启用后重启会「注册了但仍被历史默认值停用」。
    """
    registered = {"codebuddy", "trae", "comate", "gemini-cli"}

    assert settings_mod.configured_disabled_providers({}, registered) == {"gemini-cli"}
    assert settings_mod.configured_disabled_providers(
        {"enabled_providers": ["gemini"]}, registered,
    ) == set()
    assert settings_mod.enabled_provider_ids({"enabled_providers": ["gemini", "glm"]}) == {
        "gemini-cli", "glm",
    }


def test_gemini_cli_prefix_hint_points_at_real_flag():
    """``gemini-cli/`` 前缀的启用提示必须给真实开关 ``--gemini``。

    ``gemini-cli`` 不在 ``KNOWN_PROVIDER_IDS`` 里，通用兜底会编出一个不存在的
    ``--gemini-cli`` / ``GEMINI-CLI_ENABLED=1``——用户照着做永远开不起来。
    """
    flag = settings_mod.PROVIDER_ID_TO_FLAG.get("gemini-cli", "gemini-cli")
    assert flag == "gemini"
    assert flag in settings_mod.FLAG_PROVIDER_IDS
    assert "--gemini-cli" not in settings_mod.provider_enable_hint(flag)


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


def test_unregistered_static_providers_use_friendly_names(client):
    api, _state = client
    rows = {r["id"]: r for r in api.get("/ui/api/settings").json()["providers"]}

    assert rows["traepat"]["name"] == "Trae PAT (服务账号直连)"
    assert rows["traeintl"]["name"] == "Trae 海外版"
    assert "从 IDE 导入" in rows["traepat"]["hint"]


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
    """取消勾选同样要重启才生效（下次启动不注册），所以两个方向都报 pending_restart。"""
    api, _state = client
    api.post("/ui/api/provider-toggle", json={"provider": "glm", "disabled": False})
    response = api.post("/ui/api/provider-toggle", json={"provider": "glm", "disabled": True})

    assert response.status_code == 200
    assert response.json() == {
        "ok": True, "provider": "glm", "disabled": True, "pending_restart": True,
    }
    assert settings_mod.load_settings()["enabled_providers"] == []


def test_toggle_gemini_writes_flag_name_and_drops_real_id_from_blacklist(client):
    """``gemini`` 写白名单用 flag 名，但黑名单里可能存的是真实 id ``gemini-cli``。"""
    api, state = client
    state.disabled_providers = {"gemini-cli", "mimo"}

    response = api.post("/ui/api/provider-toggle", json={"provider": "gemini", "disabled": False})

    assert response.status_code == 200
    assert response.json() == {
        "ok": True, "provider": "gemini", "disabled": False, "pending_restart": True,
    }
    assert settings_mod.load_settings()["enabled_providers"] == ["gemini"]
    assert state.disabled_providers == {"mimo"}


def test_registered_gemini_cli_toggle_goes_down_registered_path(client):
    """已注册（真实 id ``gemini-cli``）时必须走已注册分支，不能再写 enabled_providers。

    否则界面上是「已注册」那一行，点一下却进了未注册分支：写一份白名单、
    返回 pending_restart，前端提示重启 —— 而它本来就注册着，重启毫无意义。
    """
    api, state = client
    state.providers = {**state.providers, "gemini-cli": SimpleNamespace(name="Gemini CLI")}

    # 前端传真实 id（已注册行的 id 就是它）
    response = api.post("/ui/api/provider-toggle", json={"provider": "gemini-cli", "disabled": True})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "provider": "gemini-cli", "disabled": True}
    assert state.disabled_providers == {"gemini-cli"}
    assert settings_mod.load_settings().get("enabled_providers") in (None, [])

    # 传 flag 名同样落到真实 id 上
    response = api.post("/ui/api/provider-toggle", json={"provider": "gemini", "disabled": False})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "provider": "gemini-cli", "disabled": False}
    assert state.disabled_providers == set()


def test_settings_list_does_not_duplicate_registered_gemini(client):
    """``gemini-cli`` 已注册时，未注册列表里不能再冒出一条 ``gemini``。"""
    api, state = client
    state.providers = {**state.providers, "gemini-cli": SimpleNamespace(name="Gemini CLI")}

    rows = api.get("/ui/api/settings").json()["providers"]
    ids = [r["id"] for r in rows]

    assert "gemini-cli" in ids
    assert "gemini" not in ids, "同一个通道出现了两行：已注册的 gemini-cli 和未启用的 gemini"
    row = next(r for r in rows if r["id"] == "gemini-cli")
    assert row["registered"] is True and row["can_enable"] is False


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


# ---------------------------------------------------------------------------
# 设置弹窗的通道网格（node 跑真实 app.js 片段）
# ---------------------------------------------------------------------------

_PRELUDE = r"""
globalThis.window = globalThis;
class ClassList {
  constructor() { this.values = new Set(); }
  add(name) { this.values.add(name); }
  contains(name) { return this.values.has(name); }
  toggle() {}
}
class Element {
  constructor(id) { this.id = id; this.textContent = ''; this.innerHTML = ''; this.classList = new ClassList(); }
}
const elements = {};
for (const id of ['modal-title', 'modal-body', 'overlay', 'generic-relay-list']) elements[id] = new Element(id);
globalThis.document = {
  documentElement: { getAttribute: () => 'light' },
  getElementById: id => elements[id] || null,
  querySelector: () => null,
};
globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.currentTab = () => 'overview';
globalThis.setModalFoot = () => {};
globalThis.api = async () => ({providers: PROVIDERS});
globalThis.esc = s => String(s ?? '').replace(/[&<>"']/g, c =>
  ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
globalThis.jsq = v => JSON.stringify(v);
globalThis.toggleProvider = () => {};
"""

_RUN = r"""
openUiSettings().then(() => {
  console.log(JSON.stringify({html: elements['modal-body'].innerHTML}));
}).catch(error => { console.error(error); process.exitCode = 1; });
"""


def _render_settings(providers: list[dict]) -> str:
    """把 app.js 里的 openUiSettings 抽出来在 node 里跑一遍，返回弹窗 HTML。"""
    chunk = re.search(
        r"let showRunningHub = false;.*?(?=\n\(function initGlobalTooltip)", _APP, re.S)
    assert chunk, "app.js 里找不到 openUiSettings 所在片段（结构改了？）"
    script = (f"const PROVIDERS = {json.dumps(providers)};\n"
              + _PRELUDE + chunk.group(0) + _RUN)
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])["html"]


@pytest.mark.skipif(shutil.which("node") is None, reason="需要 node 跑前端 JS")
def test_provider_grid_renders_three_states():
    """未注册通道的三种渲染：已注册可勾 / 未注册可勾（名字后带「需重启」） / 未注册不可勾（灰+开法）。"""
    html = _render_settings([
        {"id": "codebuddy", "name": "CodeBuddy", "enabled": True,
         "registered": True, "can_enable": False, "hint": ""},
        {"id": "trae", "name": "Trae", "enabled": True,
         "registered": True, "can_enable": False, "hint": ""},
        {"id": "glm", "name": "glm", "enabled": False,
         "registered": False, "can_enable": True, "hint": "加 --glm（或设 GLM_ENABLED=1）"},
        {"id": "minimax-code", "name": "minimax-code", "enabled": True,
         "registered": False, "can_enable": True, "hint": "加 --minimax-code（或设 MINIMAX_CODE_ENABLED=1）"},
        {"id": "traepat", "name": "traepat", "enabled": False,
         "registered": False, "can_enable": False, "hint": "设 TRAE_PAT_BEARER 后随 --trae 一起注册"},
    ])

    # 未注册但有独立开关：可勾、名字后带「需重启」；enabled 决定勾没勾上
    # 现在是 Prism Checkbox 挂载 host（`#prov-check-<id>`），enabled 状态由
    # mountUiSettingsControls 在浏览器里通过 options.checked 传入。
    assert 'id="prov-check-glm"' in html
    assert 'id="prov-check-minimax-code"' in html
    assert '<span class="muted prov-pending">（需重启）</span>' in html
    assert "buddy restart" in html

    # 没独立开关的：不能勾，但真实开法要摆在眼前
    assert 'toggleProvider("traepat"' not in html
    assert "id=\"prov-check-traepat\"" not in html
    assert 'class="prov-static"' in html
    assert "TRAE_PAT_BEARER" in html

    # 已注册的老行为不变
    assert 'id="prov-check-trae"' in html
    # 挂载回调里通道勾选走 toggleProvider
    assert "onChange: (on) => toggleProvider(p.id, on)" in _APP
