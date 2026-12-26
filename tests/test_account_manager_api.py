"""跨通道「账号管理」聚合接口（``/ui/api/accounts``、``/ui/api/accounts/delete``）。

背景（owner 痛点）：「登录失效的账号在额度列表里看不到，所以更没法删掉」。
额度页通道面板按 ``quota.items`` 分组渲染，额度查不到（``query_failed``）的号
不一定单独成卡。所以单开一个按**本地账号索引**列全部账号的弹窗数据源。

覆盖：
- ``GET /ui/api/accounts`` 按通道列全部本地账号（不看额度查询结果）；
  单通道取数抛错只标记自己 ``error``，其它通道照常返回；
- ``can_delete`` 口径：dumate / joycode（复用本机登录态）与 comate
  （删 License = 清整个登录态）明确不可删 + 给出原因；
  codebuddyintl / traeintl / qoderintl 走对应 CN 删除路由且只列本区账号；
  kiro 走 DELETE 路径参数、runninghub 走 ``account_id``；
- ``POST /ui/api/accounts/delete`` 调通道真实删除路由，回包含删除后最新的
  账号快照与重查后的 ``quota``；不支持删除的通道返回 400（不静默 no-op）。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from buddy_proxy import __main__ as m
from buddy_proxy.web.ui import account_manager_api as am_api

pytestmark = pytest.mark.usefixtures("_isolated_settings")


@pytest.fixture(autouse=True)
def _isolated_settings(monkeypatch, tmp_path):
    monkeypatch.setenv("BUDDY_PROXY_SETTINGS", str(tmp_path / "settings.json"))
    # 聚合接口的删除会调通道删除路由——它们会读真凭据索引，所以这里一律把
    # 底层通道函数换掉（每条用例自己按需要覆盖）。
    yield


def _fake_channels(monkeypatch, handlers):
    """把 ``web.ui.channels`` 上的路由函数名换成本用例的桩。"""
    from buddy_proxy.web.ui import channels as ch

    for name, fn in handlers.items():
        monkeypatch.setattr(ch, name, fn)


def test_get_accounts_lists_all_channels_from_local_index(monkeypatch):
    """GET 按通道返回本地账号（token 缺失 / 冷却中的也在），字段收敛成统一形状。"""
    calls = []

    async def accounts_codebuddy(_req):
        calls.append("codebuddy")
        return {"enabled": True, "accounts": [
            {"id": "cb-1", "alias": "主号", "index": 1, "token": "missing",
             "cooling": [{"kind": "quota", "minutes_left": 30}]},
            {"id": "cb-2", "nickname": "备号", "index": 2, "token": "ok", "cooling": []},
        ]}

    async def accounts_codebuddyintl(_req):
        return {"enabled": True, "accounts": [
            {"id": "intl-1", "nickname": "global@x", "region": "global",
             "index": 1, "token": "ok", "cooling": []},
        ]}

    async def accounts_trae(_req):
        return {"enabled": True, "accounts": [
            {"id": "t-1", "nickname": "trae", "region": "cn", "index": 1,
             "token": "ok", "cooling": []},
            {"id": "t-2", "nickname": "trae-global", "region": "global", "index": 2,
             "token": "ok", "cooling": []},
        ]}

    _fake_channels(monkeypatch, {
        "ui_codebuddy_accounts": accounts_codebuddy,
        "ui_codebuddyintl_accounts": accounts_codebuddyintl,
        "ui_trae_accounts": accounts_trae,
    })
    # 其它通道都置成空列表，避免读真实本机凭据
    async def empty(_req):
        return {"enabled": True, "accounts": []}

    from buddy_proxy.web.ui import channels as ch
    for name in dir(ch):
        if name.startswith("ui_") and name.endswith("_accounts") and name not in (
                "ui_codebuddy_accounts", "ui_codebuddyintl_accounts", "ui_trae_accounts"):
            monkeypatch.setattr(ch, name, empty, raising=False)
    monkeypatch.setattr(ch, "ui_comate_account",
                        lambda _req: __import__("asyncio").sleep(0, result={
                            "enabled": True, "accounts": []}))

    with TestClient(m.app) as c:
        r = c.get("/ui/api/accounts")
    assert r.status_code == 200, r.text
    data = r.json()
    by_id = {ch["id"]: ch for ch in data["channels"]}
    assert "codebuddy" in by_id and "codebuddyintl" in by_id

    cb = by_id["codebuddy"]
    assert [a["id"] for a in cb["accounts"]] == ["cb-1", "cb-2"]
    assert cb["accounts"][0]["display_name"] == "主号"
    assert cb["accounts"][0]["token"] == "missing"
    assert cb["accounts"][0]["cooling"] == [{"kind": "quota", "minutes_left": 30}]
    assert cb["can_delete"] is True
    assert calls == ["codebuddy"]

    # intl 组只列 global 区账号，删除走 CN 路由
    intl = by_id["codebuddyintl"]
    assert [a["id"] for a in intl["accounts"]] == ["intl-1"]
    assert intl["delete"]["pid"] == "codebuddy"

    # traeintl 从 trae 共享池里只取 region=global
    traeintl = by_id["traeintl"]
    assert [a["id"] for a in traeintl["accounts"]] == ["t-2"]
    assert traeintl["delete"]["pid"] == "trae"


def test_unsupported_channels_are_explicit_and_not_silent(monkeypatch):
    """不支持删除的通道 ``can_delete=False`` 且带原因（不能静默 no-op）。"""
    from buddy_proxy.web.ui import channels as ch

    async def empty(_req):
        return {"enabled": True, "accounts": []}

    for name in dir(ch):
        if name.startswith("ui_") and name.endswith("_accounts"):
            monkeypatch.setattr(ch, name, empty, raising=False)
    monkeypatch.setattr(ch, "ui_comate_account", empty, raising=False)

    with TestClient(m.app) as c:
        data = c.get("/ui/api/accounts").json()
    by_id = {ch["id"]: ch for ch in data["channels"]}
    for pid in ("dumate", "joycode", "comate"):
        assert by_id[pid]["can_delete"] is False, pid
        assert by_id[pid]["unsupported_reason"], f"{pid} 必须写明为什么不能删"
        assert by_id[pid]["delete"] is None
    # 正常通道 can_delete=True 且带 delete 描述
    assert by_id["codebuddy"]["can_delete"] is True
    assert by_id["codebuddy"]["delete"]["pid"] == "codebuddy"


def test_single_channel_failure_does_not_break_the_rest(monkeypatch):
    """某个通道取数抛错：只有它带 error，其它通道照常返回。"""
    from buddy_proxy.web.ui import channels as ch

    async def boom(_req):
        raise RuntimeError("凭据目录损坏")

    async def ok(_req):
        return {"enabled": True, "accounts": [{"id": "a", "name": "A", "token": "ok"}]}

    for name in dir(ch):
        if name.startswith("ui_") and name.endswith("_accounts"):
            monkeypatch.setattr(ch, name, ok, raising=False)
    monkeypatch.setattr(ch, "ui_comate_account", ok, raising=False)
    monkeypatch.setattr(ch, "ui_codebuddy_accounts", boom)

    with TestClient(m.app) as c:
        r = c.get("/ui/api/accounts")
    assert r.status_code == 200
    by_id = {ch["id"]: ch for ch in r.json()["channels"]}
    assert "凭据目录损坏" in by_id["codebuddy"]["error"]
    assert by_id["trae"].get("error") is None
    assert len(by_id["trae"]["accounts"]) == 1


def test_delete_calls_channel_route_and_returns_updated_quota(monkeypatch):
    """删除：调通道真实删除路由（id body），回带该通道最新账号与重查后的 quota。"""
    from buddy_proxy.web.ui import channels as ch
    from buddy_proxy.web.ui.channels import helpers as ch_helpers

    seen = {}
    state = {"deleted": False}

    async def fake_delete(req):
        body = await req.json()
        seen["body"] = body
        state["deleted"] = True
        return {"enabled": True, "accounts": [{"id": "b", "name": "B"}]}

    async def fake_quota(pid, *, refresh=False):
        seen["quota_pid"] = (pid, refresh)
        return {"id": "codebuddy", "quota": {"supported": True, "items": []}}

    monkeypatch.setattr(ch, "ui_codebuddy_accounts_delete", fake_delete)
    monkeypatch.setattr(am_api, "_provider_quota_after_write", fake_quota, raising=False)
    # 删除后会重读账号列表（走同一路由）：先返回含被删号的旧列表，删除后返回新列表
    async def cb_accounts(_req):
        accts = ([{"id": "a", "name": "A", "token": "missing"}, {"id": "b", "name": "B"}]
                 if not state["deleted"] else [{"id": "b", "name": "B", "token": "ok"}])
        return {"enabled": True, "accounts": accts}

    monkeypatch.setattr(ch, "ui_codebuddy_accounts", cb_accounts)
    assert ch_helpers  # 同模块：_provider_quota_after_write 在 helpers 里

    with TestClient(m.app) as c:
        r = c.post("/ui/api/accounts/delete",
                   json={"channel": "codebuddy", "id": "a"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert seen["body"] == {"id": "a"}
    assert seen["quota_pid"] == ("codebuddy", True)
    assert out["channel"] == "codebuddy"
    assert [a["id"] for a in out["accounts"]] == ["b"]
    assert out["quota"]["quota"]["supported"] is True


def test_delete_unknown_or_unsupported_channel_rejected(monkeypatch):
    """未知通道 404；不支持删除的通道 400（带原因），不静默 no-op。"""
    with TestClient(m.app) as c:
        assert c.post("/ui/api/accounts/delete",
                      json={"channel": "nope", "id": "x"}).status_code == 404
        r = c.post("/ui/api/accounts/delete", json={"channel": "dumate", "id": "x"})
        assert r.status_code == 400
        assert r.json()["detail"]["error"]["message"]


def test_delete_kiro_uses_path_param_and_runninghub_uses_account_id(monkeypatch):
    """kiro: DELETE /accounts/{id}（路径参数）；runninghub: body ``account_id``。"""
    from buddy_proxy.web.ui import channels as ch

    kiro_seen, rh_seen = {}, {}

    async def kiro_delete(account_id, request):
        kiro_seen["account_id"] = account_id
        return {"ok": True}

    async def rh_delete(req):
        rh_seen["body"] = await req.json()
        return {"accounts": [{"account_id": "rh-2", "email": "b@x"}]}

    async def fake_quota(pid, *, refresh=False):
        return {"id": pid, "quota": {"supported": True, "items": []}}

    async def empty(_req):
        return {"enabled": True, "accounts": []}

    async def rh_accounts(_req):
        return {"accounts": [{"account_id": "rh-1", "email": "a@x"},
                             {"account_id": "rh-2", "email": "b@x"}]}

    for name in dir(ch):
        if name.startswith("ui_") and name.endswith("_accounts"):
            monkeypatch.setattr(ch, name, empty, raising=False)
    monkeypatch.setattr(ch, "ui_comate_account", empty, raising=False)
    monkeypatch.setattr(ch, "ui_runninghub_accounts", rh_accounts)
    monkeypatch.setattr(ch, "ui_kiro_account_delete", kiro_delete)
    monkeypatch.setattr(ch, "ui_runninghub_accounts_delete", rh_delete)
    monkeypatch.setattr(am_api, "_provider_quota_after_write", fake_quota)

    with TestClient(m.app) as c:
        r1 = c.post("/ui/api/accounts/delete", json={"channel": "kiro", "id": "u-123"})
        r2 = c.post("/ui/api/accounts/delete", json={"channel": "runninghub", "id": "rh-1"})
    assert r1.status_code == 200, r1.text
    assert kiro_seen["account_id"] == "u-123"
    assert r2.status_code == 200, r2.text
    assert rh_seen["body"] == {"account_id": "rh-1"}
    # runninghub 的账号字段是 account_id —— 规范成 id 给前端用
    assert [a["id"] for a in r2.json()["accounts"]] == ["rh-1", "rh-2"]


def test_delete_intl_group_requeries_own_provider_quota(monkeypatch):
    """删海外组（codebuddyintl）时 quota 重查要用组 id（codebuddyintl），不是
    删除路由的 pid（codebuddy）——前端海外面板读的是 BENEFITS 里 ``id ===
    'codebuddyintl'`` 的条目，拿 CN 条目回来合不上、面板不会重绘。"""
    from buddy_proxy.web.ui import channels as ch

    seen = {}

    async def fake_delete(req):
        seen["body"] = await req.json()
        return {"enabled": True, "accounts": [{"id": "intl-2", "token": "ok"}]}

    async def fake_quota(pid, *, refresh=False):
        seen["quota_pid"] = (pid, refresh)
        return {"id": pid, "quota": {"supported": True, "items": []}}

    async def intl_accounts(_req):
        return {"enabled": True, "accounts": [
            {"id": "intl-1", "nickname": "a@x", "region": "global", "token": "missing"},
            {"id": "intl-2", "nickname": "b@x", "region": "global", "token": "ok"},
        ]}

    monkeypatch.setattr(ch, "ui_codebuddy_accounts_delete", fake_delete)
    monkeypatch.setattr(ch, "ui_codebuddyintl_accounts", intl_accounts)
    monkeypatch.setattr(am_api, "_provider_quota_after_write", fake_quota, raising=False)

    with TestClient(m.app) as c:
        r = c.post("/ui/api/accounts/delete",
                   json={"channel": "codebuddyintl", "id": "intl-1"})
    assert r.status_code == 200, r.text
    assert seen["body"] == {"id": "intl-1"}
    assert seen["quota_pid"] == ("codebuddyintl", True)
    # 回包账号只含 global 区（filter 生效）
    assert [a["id"] for a in r.json()["accounts"]] == ["intl-1", "intl-2"]


# ---- 弹窗状态与额度面板一致（#5 refresh revoked 回归）-----------------------

def _fake_benefits_cache(monkeypatch, quota_items_by_pid):
    """给 ``_cached_quota_items`` 造一份内存额度缓存（不触网）。"""
    monkeypatch.setattr(
        am_api, "_cached_quota_items",
        lambda pid: quota_items_by_pid.get(pid))


def test_quota_failed_account_marked_not_normal(monkeypatch):
    """回归（2026-12 实报）：codebuddy 第 5 个号 refresh_token 被吊销 →
    额度面板「1/11 个账号取不到额度（#5）」，但 ``/ui/api/codebuddy/accounts``
    里 ``token: "ok"``、没有 ``cred_invalid`` → 弹窗 11 个号全绿「正常」。
    聚合层要把缓存里 ``query_failed`` 的账号序号贴回对应账户（quota_error /
    cred_invalid），不能因为本地凭据有 refresh_token 字符串就写「正常」。"""
    from buddy_proxy.web.ui import channels as ch

    async def cb_accounts(_req):
        accts = [{"id": f"cb-{i}", "nickname": f"号{i}", "index": i,
                  "token": "ok", "cooling": []} for i in range(1, 12)]
        return {"enabled": True, "accounts": accts}

    async def empty(_req):
        return {"enabled": True, "accounts": []}

    for name in dir(ch):
        if name.startswith("ui_") and name.endswith("_accounts"):
            monkeypatch.setattr(ch, name, empty, raising=False)
    monkeypatch.setattr(ch, "ui_comate_account", empty, raising=False)
    monkeypatch.setattr(ch, "ui_codebuddy_accounts", cb_accounts)

    _fake_benefits_cache(monkeypatch, {
        "codebuddy": [
            {"label": "CodeBuddy 额度查询失败", "used": None, "total": None,
             "remaining": "1/11 个账号取不到额度（#5）",
             "percent": None, "reset_ts": None, "query_failed": True},
            {"label": "CodeBuddy #1 · 订阅套餐", "used": 10, "total": 100,
             "remaining": 90, "percent": 10},
            {"label": "CodeBuddy #5 · 额度查询失败", "used": None, "total": None,
             "remaining": "凭据失效，需重登或删除", "percent": None,
             "reset_ts": None, "query_failed": True, "cred_invalid": True},
        ]})

    with TestClient(m.app) as c:
        r = c.get("/ui/api/accounts")
    assert r.status_code == 200, r.text
    by_id = {ch_["id"]: ch_ for ch_ in r.json()["channels"]}
    accts = {a["id"]: a for a in by_id["codebuddy"]["accounts"]}
    # #5 被标了额度失败 + 凭据失效（不再是「正常」）
    assert accts["cb-5"].get("cred_invalid") is True
    assert accts["cb-5"].get("quota_error")
    assert "凭据失效" in accts["cb-5"]["quota_error"]
    # 其它号不受影响（不能全标红）
    for i in (1, 2, 3, 4, 6, 7, 8, 9, 10, 11):
        assert accts[f"cb-{i}"].get("quota_error") is None, f"cb-{i} 不该被标失败"
        assert accts[f"cb-{i}"].get("cred_invalid") is None


def test_quota_failure_without_detail_item_still_marks_account(monkeypatch):
    """只有汇总条（codebuddy 现在只有「N/M 个账号取不到额度（#1、#5）」这种
    汇总、没有逐账号条）时，按汇总里的 ``#N`` 序号也要标出来。"""
    monkeypatch.setattr(am_api, "_cached_quota_items", lambda pid: [
        {"label": "CodeBuddy 额度查询失败", "used": None, "total": None,
         "remaining": "2/11 个账号取不到额度（#1、#5）",
         "percent": None, "reset_ts": None, "query_failed": True},
    ])
    accts = [{"id": f"cb-{i}", "index": i} for i in range(1, 12)]
    out = am_api._apply_quota_failures({"id": "codebuddy"}, accts)
    by_id = {a["id"]: a for a in out}
    assert by_id["cb-1"].get("quota_error")
    assert by_id["cb-5"].get("quota_error")
    assert by_id["cb-2"].get("quota_error") is None
    # 汇总条（无逐账号说明）没带 cred_invalid：不能凭空写 True
    assert by_id["cb-5"].get("cred_invalid") is None


def test_no_cached_quota_never_marks_anything_failed(monkeypatch):
    """没缓存 / 还没查到额度（loading / 没拉过）不能误判成失败。"""
    monkeypatch.setattr(am_api, "_cached_quota_items", lambda pid: None)
    accts = [{"id": "cb-1", "index": 1}, {"id": "cb-2", "index": 2}]
    out = am_api._apply_quota_failures({"id": "codebuddy"}, accts)
    for a in out:
        assert a.get("quota_error") is None
        assert a.get("cred_invalid") is None


def test_cached_quota_items_ignores_error_only_cache(monkeypatch):
    """缓存里只有 ``{"error": ...}``（整通道查询失败）时不当成逐账号失败。"""
    monkeypatch.setattr(am_api, "_cached_quota_items", lambda pid: None)
    assert am_api._cached_quota_items("codebuddy") is None


def test_cached_quota_items_reads_benefits_cache_without_upstream(monkeypatch):
    """``_cached_quota_items`` 只读 ``state.benefits._cache``（不触网）：能拿到
    带 epoch 后缀的键（quota:codebuddy:<epoch>）里最新那份 quota.items。"""
    import time
    from types import SimpleNamespace

    from buddy_proxy.core import state as st

    class FakeBenefitManager:
        def __init__(self, cache):
            self._cache = cache

        def _providers(self):
            return {"codebuddy": SimpleNamespace(quota_epoch=lambda: "ep1")}

        @staticmethod
        def _quota_key(pid, provider):
            return f"quota:{pid}:{provider.quota_epoch()}" if hasattr(provider, "quota_epoch") else f"quota:{pid}"

    items = [{"label": "CodeBuddy #5 · 额度查询失败", "query_failed": True,
              "remaining": "凭据失效，需重登或删除", "cred_invalid": True}]
    cache = {
        "quota:codebuddy:ep0": (time.time() - 100, {"items": [{"label": "旧快照"}]}),
        "quota:codebuddy:ep1": (time.time(), {"items": items}),
        "checkin:codebuddy": (time.time(), {"checked_in": True}),
    }
    monkeypatch.setattr(st, "proxy_state", SimpleNamespace(benefits=FakeBenefitManager(cache)))
    assert am_api._cached_quota_items("codebuddy") == items
    # 只有 error 的缓存（整通道查询失败）不算逐账号失败
    monkeypatch.setattr(st, "proxy_state", SimpleNamespace(benefits=FakeBenefitManager(
        {"quota:codebuddy:ep1": (time.time(), {"error": "网络抖动"})})))
    assert am_api._cached_quota_items("codebuddy") is None
    # 没缓存 / 没这个通道
    monkeypatch.setattr(st, "proxy_state", SimpleNamespace(benefits=FakeBenefitManager({})))
    assert am_api._cached_quota_items("codebuddy") is None
