"""账号写接口（order / rename / delete）必须显式作废该通道的额度缓存。

背景（2026-12-04）：``quota_epoch`` 改成只按账号 id **集合**算指纹、不含顺位
——否则管理页每点一次 ▲▼ 整个通道的额度都会掉成冷缓存重打上游（codebuddy
11 个号 = 22 发）。代价是「换顺位」不再自动作废旧快照，而额度条目的 ``#N``
是按顺位编的，旧快照会把条目画回原位。所以由写接口自己调
``_invalidate_quota_cache``：只有真正改了顺位的那一次点击会重查。

这里钉的是**接口层的副作用**：每个写接口处理完都要把 ``quota:<pid>`` 前缀的
缓存键清掉。用 codebuddy 做代表（多账号 + 带 region 的重排契约），其余通道
走同一个 helper，由 ``test_every_account_write_endpoint_invalidates_quota``
按源码扫一遍路由表兜底。
"""

from __future__ import annotations

import re
import pathlib

import pytest
from fastapi.testclient import TestClient

from buddy_proxy.codebuddy_provider import credentials as creds
from buddy_proxy.web.ui import channels


@pytest.fixture
def client():
    return TestClient(channels.app)


@pytest.fixture
def seeded():
    for aid in ("acct-a", "acct-b"):
        creds.save_account_cred({
            "account_id": aid, "token": f"t-{aid}", "refresh_token": f"r-{aid}",
            "expires_at_ms": 0, "uid": aid, "nickname": aid, "region": "cn",
        })
    yield
    for aid in ("acct-a", "acct-b"):
        creds.delete_account(aid)


def _cache_with(monkeypatch, *keys: str) -> dict:
    """给 benefits manager 塞几条假缓存，返回缓存 dict 本体供断言。"""
    cache: dict = {k: (0.0, {"items": []}) for k in keys}
    fake = type("M", (), {"invalidate_quota": None})()

    def _invalidate(pid: str) -> int:
        prefix = f"quota:{pid}"
        stale = [k for k in cache if k == prefix or k.startswith(prefix + ":")]
        for k in stale:
            del cache[k]
        return len(stale)

    fake.invalidate_quota = _invalidate
    monkeypatch.setattr(channels, "get_state",
                        lambda: type("S", (), {"benefits": fake})())
    return cache


def test_reorder_invalidates_quota_cache(client, seeded, monkeypatch):
    cache = _cache_with(monkeypatch, "quota:codebuddy:acct-a,acct-b",
                        "quota:trae:acct-a,acct-b", "checkin:codebuddy")
    r = client.post("/ui/api/codebuddy/accounts/order",
                    json={"ids": ["acct-b", "acct-a"], "region": "cn"})
    assert r.status_code == 200, r.text
    assert "quota:codebuddy:acct-a,acct-b" not in cache, "重排后 codebuddy 额度缓存必须作废"
    assert "quota:trae:acct-a,acct-b" in cache, "别的通道的缓存不该被误伤"
    assert "checkin:codebuddy" in cache, "签到状态缓存不该被连带作废"


def test_rename_invalidates_quota_cache(client, seeded, monkeypatch):
    cache = _cache_with(monkeypatch, "quota:codebuddy:acct-a,acct-b")
    r = client.post("/ui/api/codebuddy/accounts/rename",
                    json={"id": "acct-a", "alias": "新名字"})
    assert r.status_code == 200, r.text
    assert "quota:codebuddy:acct-a,acct-b" not in cache


def test_delete_invalidates_quota_cache(client, seeded, monkeypatch):
    cache = _cache_with(monkeypatch, "quota:codebuddy:acct-a,acct-b")
    r = client.post("/ui/api/codebuddy/accounts/delete", json={"id": "acct-a"})
    assert r.status_code == 200, r.text
    assert "quota:codebuddy:acct-a,acct-b" not in cache


def test_invalidate_failure_does_not_block_write(client, seeded, monkeypatch):
    """作废缓存只是附带优化：manager 抛错不能把写操作一起带崩。"""
    class _Broken:
        def invalidate_quota(self, _pid: str) -> int:
            raise RuntimeError("cache locked")

    monkeypatch.setattr(channels, "get_state",
                        lambda: type("S", (), {"benefits": _Broken()})())
    r = client.post("/ui/api/codebuddy/accounts/rename",
                    json={"id": "acct-a", "alias": "x"})
    assert r.status_code == 200, r.text


def test_every_account_write_endpoint_invalidates_quota():
    """源码级兜底：所有 ``/accounts/{order,rename,delete}`` 路由的函数体
    开头（docstring 之后）都必须调 ``_invalidate_quota_cache``。

    新增多账号通道时容易漏——漏了不会报错，只会「重排后额度条目还在原位」
    直到 15 分钟 TTL 过期。dumate/joycode 的 order 是 no-op、runninghub 没有
    quota，但统一调用无害（删 0 个键），不另开白名单。
    """
    # 2026-12-06 起 channels.py 按通道拆成了多个 channel_*.py，
    # 扫描整个 ui 目录下的通道模块。
    ui_dir = pathlib.Path(channels.__file__).parent
    sources = [p.read_text(encoding="utf-8") for p in sorted(ui_dir.glob("*.py"))
               if p.name not in ("__init__.py", "helpers.py")]
    route_re = re.compile(
        r'@app\.post\("/ui/api/([a-z]+)/accounts/(?:order|rename|delete)"\)\n'
        r'async def \w+\(request: Request\):\n'
        r'(?:\s*"""(?:[^"]|"(?!""))*"""\n)?'   # 可选 docstring
        r'(\s*)(\S.*)', re.S)
    missing = []
    routes = 0
    for src in sources:
        for m in route_re.finditer(src):
            pid, first_stmt = m.group(1), m.group(3)
            # 也认封装的 ``_invalidate_after_write(pid)``：它转调
            # ``_invalidate_quota_cache``，源码级扫描看不到那一跳。
            if ("_invalidate_quota_cache(" not in first_stmt
                    and "_invalidate_after_write(" not in first_stmt):
                missing.append(pid)
        routes += len(re.findall(r'/accounts/(?:order|rename|delete)"\)', src))
    assert not missing, f"这些通道的写接口没作废额度缓存: {sorted(set(missing))}"
    assert routes >= 40, f"路由数异常（{routes}），正则可能没匹配上"


def test_delete_returns_refreshed_quota_when_manager_available(client, seeded, monkeypatch):
    """delete 和 order 一样顺带返回重查后的本通道额度快照。

    前端删号后要就地换掉面板，不能整页 refreshAll；响应不带 quota 的话被删
    账号的卡要等下一轮 30s 轮询才消失。这里断言 delete 响应真的带 ``quota``。
    """

    class _Manager:
        def __init__(self) -> None:
            self.invalidated: list[str] = []

        def invalidate_quota(self, pid: str) -> int:
            self.invalidated.append(pid)
            return 1

        async def snapshot(self, disabled, fast_only=False):
            return {"providers": [
                {"id": "codebuddy", "quota": {"supported": True, "items": [
                    {"label": "CodeBuddy #1 · 剩量"}]}},
                {"id": "trae", "quota": {"supported": True, "items": []}},
            ]}

    manager = _Manager()
    monkeypatch.setattr(channels, "get_state",
                        lambda: type("S", (), {"benefits": manager,
                                               "disabled_providers": set()})())
    r = client.post("/ui/api/codebuddy/accounts/delete", json={"id": "acct-a"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["quota"]["id"] == "codebuddy", "delete 响应要带本通道的 quota 快照"
    assert body["quota"]["quota"]["items"][0]["label"] == "CodeBuddy #1 · 剩量"
    assert "codebuddy" in manager.invalidated


def test_delete_omits_quota_when_snapshot_fails(client, seeded, monkeypatch):
    """重查失败不挡删除：响应没有 quota，前端走本地摘条目的回退。"""

    class _Broken:
        def invalidate_quota(self, _pid: str) -> int:
            return 0

        async def snapshot(self, disabled, fast_only=False):
            raise RuntimeError("snapshot boom")

    monkeypatch.setattr(channels, "get_state",
                        lambda: type("S", (), {"benefits": _Broken(),
                                               "disabled_providers": set()})())
    r = client.post("/ui/api/codebuddy/accounts/delete", json={"id": "acct-a"})
    assert r.status_code == 200, r.text
    assert "quota" not in r.json(), "重查失败不带 quota，但不能把删除一起带崩"
