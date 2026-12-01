"""请求日志「通道」列账号名解析：落库存稳定 id，展示端按当前 alias 链出名字。

用户反馈（2026-10-07）：日志里 ``codebuddy (46d852…)`` 这种 id 缩略看不出
是谁，要求交互可见处一律用账号名；且改名后要用**新**名字——所以名字不能
写死在日志里，由 ``/ui/api/logs`` 返回时实时解析（``account_name`` 字段），
改名后历史日志行跟着变。
"""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from buddy_proxy.web.ui import queries


@pytest.fixture(autouse=True)
def _clean_cache():
    queries._reset_account_name_cache()
    yield
    queries._reset_account_name_cache()


def _fake_source(monkeypatch, rows, counter=None):
    """注册一个假的 ``buddy_proxy.fakeprov.failover`` 并指给解析表。"""
    def accounts_status():
        if counter is not None:
            counter.append(1)
        return {"accounts": rows}

    mod = SimpleNamespace(accounts_status=accounts_status)
    monkeypatch.setitem(sys.modules, "buddy_proxy.fakeprov.failover", mod)
    monkeypatch.setattr(queries, "_ACCOUNT_NAME_SOURCES", ("fakeprov",))
    # PAT 段在 _account_name_map 里是**无条件**读取的（不走 _ACCOUNT_NAME_SOURCES），
    # 而它读的是 TRAE_PAT_BEARER_PROFILES 环境变量。开发机上配了 10 个真实账号时，
    # 这些名字会混进断言里，测试就红了——必须显式清空，测试才对环境无依赖。
    from buddy_proxy.trae import pat as pat_mod
    monkeypatch.setattr(pat_mod, "accounts_status", lambda **_: {"accounts": []})


def test_account_name_map_resolves_alias_chain(monkeypatch):
    _fake_source(monkeypatch, [
        {"id": "46d852ab", "alias": "工作号", "nickname": "nb", "uid": "u1"},
        {"id": "uuid-2", "alias": "", "nickname": None, "name": "备用号"},
        {"id": "uuid-3", "alias": None, "email": "a@b.c"},
        {"id": "uuid-4", "alias": None},                       # 无名字 → 不进表
        {"id": "uuid-5", "alias": "uuid-5"},                   # 名字=id → 不进表
        "bad-row",
    ])
    m = queries._account_name_map()
    assert m == {"46d852ab": "工作号", "uuid-2": "备用号", "uuid-3": "a@b.c"}


def test_account_name_map_caches_within_ttl(monkeypatch):
    counter: list[int] = []
    _fake_source(monkeypatch, [{"id": "a1", "alias": "甲"}], counter)
    queries._account_name_map()
    queries._account_name_map()
    assert counter == [1], "60s TTL 内应命中缓存，不重复读各通道 index.json"


def test_account_name_map_swallows_broken_channel(monkeypatch):
    # 某通道 failover 抛错（如凭据目录损坏）不该拖垮整个解析表
    boom = SimpleNamespace(accounts_status=lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setitem(sys.modules, "buddy_proxy.fakeprov.failover", boom)
    monkeypatch.setattr(queries, "_ACCOUNT_NAME_SOURCES", ("fakeprov",))
    # 同上：PAT 段无条件读环境变量，必须隔离，否则本机配了账号时这条必然红。
    from buddy_proxy.trae import pat as pat_mod
    monkeypatch.setattr(pat_mod, "accounts_status", lambda **_: {"accounts": []})
    assert queries._account_name_map() == {}


def test_account_name_map_includes_traepat_profile_names(monkeypatch):
    """PAT 没 alias，也要给通道列一个与额度卡一致的可读账号名。"""
    _fake_source(monkeypatch, [])
    import buddy_proxy.trae.pat as pat
    monkeypatch.setattr(
        pat, "accounts_status",
        lambda **_kwargs: {"accounts": [
            {"id": "sa_primary", "display_index": 2},
            {"id": "sa_backup", "display_index": 1},
        ]},
    )

    assert queries._account_name_map() == {
        "sa_primary": "PAT #2（sa_primary）",
        "sa_backup": "PAT #1（sa_backup）",
    }


def test_attach_account_names(monkeypatch):
    _fake_source(monkeypatch, [{"id": "a1", "alias": "工作号"}])
    rows = [
        {"account": "a1"},
        {"account": "unknown-id"},
        {"account": ""},
        {"account": None},
    ]
    import asyncio
    asyncio.run(queries._attach_account_names(rows))
    assert rows[0]["account_name"] == "工作号"
    for r in rows[1:]:
        assert "account_name" not in r, "解析不到就不加字段，前端原样显示"


def test_ui_logs_enriches_rows(monkeypatch):
    """端到端：/ui/api/logs 返回的行带 account_name。"""
    from buddy_proxy import __main__ as m
    from buddy_proxy.core import state as st
    from fastapi.testclient import TestClient

    _fake_source(monkeypatch, [{"id": "a1", "alias": "工作号"}])

    class FakeMetrics:
        def query_logs(self, *_a, **_k):
            return {"rows": [{"provider": "codebuddy", "account": "a1"}],
                    "total": 1, "page": 1, "page_size": 20, "pages": 1,
                    "clients": [], "from_disk": False}

    monkeypatch.setattr(st, "proxy_state", SimpleNamespace(metrics=FakeMetrics()))
    monkeypatch.setenv("BUDDY_PROXY_ADMIN_OPEN", "1")
    client = TestClient(m.app)
    r = client.get("/ui/api/logs")
    assert r.status_code == 200
    if "account_name" not in r.json()["rows"][0]:
        # 后台解析碰巧尚未完成时，本轮先给稳定 id；下一轮必须自动补上别名。
        import time
        time.sleep(0.05)
        r = client.get("/ui/api/logs")
    assert r.status_code == 200
    assert r.json()["rows"][0]["account_name"] == "工作号"


def test_charts_js_prefers_account_name():
    from pathlib import Path

    js = (Path(__file__).resolve().parents[1] / "src" / "buddy_proxy" / "web"
          / "static" / "chart_log.js").read_text(encoding="utf-8")
    assert "r.account_name || r.account" in js, "展示优先用解析出的账号名"
    assert "账号 id：" in js, "有解析名时 hover 应展示原始 id（对账用）"
    assert 'class="muted acct-name"' in js, "长 alias（rename 允许 64 字符）要限宽省略"


def test_trae_writes_stable_id_to_log():
    """trae 历史上写的是当时的 alias——统一改成落库存 id（展示端解析当前名）。"""
    import inspect
    from buddy_proxy.trae.provider import TraeProvider

    # Follow the inherited implementation rather than pinning its source file;
    # a responsibility split must not weaken the stable-account-id assertion.
    src = inspect.getsource(TraeProvider.forward)
    assert 'meta["account"] = acct.id' in src
    assert 'meta["account"] = acct.alias' not in src


def test_raccoon_registered_as_account_name_source():
    """raccoon 落库的是稳定 id（``Raccoon-pu-<uuid>`` 派生），必须注册进解析表，
    否则日志「通道」列只会显示 ``pu-01a20449…`` 这种 id 缩略，看不出是谁。"""
    assert "raccoon" in queries._ACCOUNT_NAME_SOURCES


def test_raccoon_account_name_resolves_via_failover(monkeypatch):
    """端到端：raccoon 的 alias 链要能进日志账号名解析表。"""
    from buddy_proxy.raccoon import failover as rfailover

    monkeypatch.setattr(
        rfailover, "accounts_status",
        lambda: {"accounts": [
            {"id": "Raccoon-pu-01a20449-aaaa", "alias": "主号",
             "name": "旧昵称"},
            {"id": "Raccoon-pu-9b3f11cc-bbbb", "alias": "",
             "name": "备用号"},
        ]},
    )
    queries._reset_account_name_cache()
    names = queries._account_name_map()
    assert names.get("Raccoon-pu-01a20449-aaaa") == "主号"
    assert names.get("Raccoon-pu-9b3f11cc-bbbb") == "备用号"


# ---------------------------------------------------------------------------
# 书生（inkstone）2026-11-29 用户：「写的账号，跟额度里标的名字都对不上」
# ---------------------------------------------------------------------------

def test_inkstone_is_registered_as_account_name_source():
    """书生的 ``accounts_status`` 在 ``credentials.py``，不在 ``failover.py``。

    早期实现只按 ``<channel>.failover`` 拼模块名，于是书生的日志永远只显示
    ``24000318`` 这种 id —— 而额度页显示的是「凌云壮志」，同一个账号在页面和
    「按账号」统计里成了两个东西。
    """
    from buddy_proxy.core import account_names

    assert "inkstone.credentials" in account_names.source_modules(), \
        "书生通道落在 credentials.py，不注册就会一直只显示 id"


def test_inkstone_account_name_resolves_via_credentials(monkeypatch):
    """端到端：书生的 label 要能进日志账号名解析表。"""
    from buddy_proxy.inkstone import credentials

    monkeypatch.setattr(
        credentials, "accounts_status",
        lambda: {"accounts": [
            {"id": "24000318", "label": "凌云壮志", "name": "凌云壮志"},
            {"id": "931900503", "label": "15153691559-1", "name": "15153691559-1"},
        ]},
    )
    from buddy_proxy.core import account_names
    account_names.reset_cache()
    names = account_names.account_name_map()
    assert names.get("24000318") == "凌云壮志"
    assert names.get("931900503") == "15153691559-1"


def _fake_inkstone(monkeypatch):
    """把书生通道替换成假数据。

    **不能依赖本机真实账号**：CI 上没有书生登录态，`accounts_status()` 返回空，
    这几条测试就会红（2026-11-29 CI 实测）。假数据同时钉住真实模块路径——
    书生的 ``accounts_status`` 在 ``credentials``，不在 ``failover``。
    """
    from buddy_proxy.inkstone import credentials

    monkeypatch.setattr(
        credentials, "accounts_status",
        lambda: {"accounts": [
            {"id": "24000318", "label": "凌云壮志", "name": "凌云壮志"},
        ]},
    )
    from buddy_proxy.core import account_names
    # 必须 reset：上一个用例可能已把「空结果」缓存住，不清就会继续读到空表。
    # 注意这里**不能有 yield**——带 yield 的函数体要等迭代才执行，monkeypatch
    # 就永远不生效；本机有真账号时看不出来，CI 上必红。
    account_names.reset_cache()


def test_cli_account_label_resolves_name_not_id(monkeypatch):
    """``buddy logs`` 的账号列表要显示名字，不能显示 id。

    用户就是这么发现的：终端「按账号」里是 ``24000318``，额度页是「凌云壮志」。
    """
    _fake_inkstone(monkeypatch)
    from buddy_proxy.cli.logs import _account_label

    assert _account_label({"account": "24000318"}) == "凌云壮志"
    # 解析不到要原样返回，不能吞成空串——已删号时用户需要看到原始 id 去对账
    assert _account_label({"account": "unknown-id-xyz"}) == "unknown-id-xyz"
    assert _account_label({}) == ""


def test_cli_full_name_takes_precedence():
    """聚合行若已带解析好的名字（``full_name``），不再逐行查表。"""
    from buddy_proxy.cli.logs import _account_label

    assert _account_label({"account": "24000318", "full_name": "预设名"}) == "预设名"


def test_display_account_falls_back_to_raw_id():
    from buddy_proxy.core import account_names

    assert account_names.display_account("24000318", {}) == "24000318"
    assert account_names.display_account("", {}) == ""
    assert account_names.display_account(None, {}) == ""


def test_cli_account_table_resolves_names_in_aggregate_rows(monkeypatch):
    """「按账号」表要显示名字。

    这张表的 `by_account` 行字段是 ``name``，值就是落库的原始 id。它也必须
    过解析表——否则明细写「凌云壮志」、这张表还写 ``24000318``，同一屏两个名字
    反而更容易看错（2026-11-29 实测过这个中间状态）。
    """
    _fake_inkstone(monkeypatch)
    from buddy_proxy.cli.logs import _account_table
    from buddy_proxy.cli.render import Palette

    rows = [{"name": "24000318", "providers": ["inkstone"], "count": 359,
             "errors": 0, "avg_ms": 6500}]
    text = "\n".join(_account_table(rows, Palette(False)))
    assert "凌云壮志" in text, "聚合行没解析账号名"
    assert "24000318" not in text, "仍在显示原始 id"


def test_cli_account_table_keeps_raw_id_when_unknown():
    """解析不到时不能吞成空串：已删号要能看到原始 id 去对账。"""
    from buddy_proxy.cli.logs import _account_table
    from buddy_proxy.cli.render import Palette

    rows = [{"name": "deleted-account-id", "providers": ["x"], "count": 1,
             "errors": 0, "avg_ms": 10}]
    text = "\n".join(_account_table(rows, Palette(False)))
    assert "deleted-account" in text


def test_cli_account_filter_accepts_display_name(monkeypatch):
    """``-a`` 要认显示名。

    表格里既然印的是「凌云壮志」，用户照着敲 `-a 凌云壮志` 是自然而然的事。
    落库的是 ``24000318``，精确匹配会一行都筛不出来、看着像「这个账号没请求」。
    名字→id 反查后两种写法都通（``#2`` 那种序号写法照旧支持）。
    """
    _fake_inkstone(monkeypatch)
    from buddy_proxy.cli.logs import _scan_filters

    class Args:
        start = end = days = None
        today = False
        account = ["凌云壮志"]
        provider = model = client = None

    f = _scan_filters(Args())
    assert "24000318" in f["accounts"], "显示名没反查成 id"
    assert "凌云壮志" in f["accounts"], "原始输入要保留（已删号时仍按 id 匹配）"


def test_cli_account_filter_keeps_unknown_values():
    """反查不到的名字原样保留，不能被吞掉。"""
    from buddy_proxy.cli.logs import _scan_filters

    class Args:
        start = end = days = None
        today = False
        account = ["no-such-name"]
        provider = model = client = None

    f = _scan_filters(Args())
    assert f["accounts"] == ["no-such-name"]
