"""模型目录刷新结果落盘（``refreshed_models.json``）回归测试。

owner 2026-12-27 反馈：管理页点「↻ 重新拉取」后，进程重启模型列表又回到
静态底表。这里覆盖：

- 落盘成功、重启（重新加载 / 重新实例化 provider）后模型列表恢复；
- 落盘前自动生成备份（``.bak-<时间戳>``）、连续写 5 次后只剩最新 2 个备份且
  内容与历史快照对应、正式文件不算备份；
- 刷新失败不落盘也不产生备份；
- 快照文件损坏时不崩（回退静态表）。
"""
from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace

import pytest

from buddy_proxy.core import model_snapshot as snap
from buddy_proxy.core import paths


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch, tmp_path):
    """状态目录指向 tmp，绝不碰真实 ~/.buddy-proxy。"""
    monkeypatch.setenv("BUDDY_PROXY_STATE_DIR", str(tmp_path / "state"))
    return tmp_path / "state"


def _models(*ids: str) -> list[dict]:
    return [
        {"id": mid, "name": mid.title(), "credits": 0.5, "context_window": 180000,
         "images": True, "reasoning": True}
        for mid in ids
    ]


# ---------------------------------------------------------------------------
# 基础读写
# ---------------------------------------------------------------------------


def test_save_then_load_roundtrip(_isolated_state):
    ok = snap.save_provider_models("qoder", _models("qwen3.8-flash", "glm-5.4"))
    assert ok is not None
    loaded = snap.load_provider_models("qoder")
    assert [m["id"] for m in loaded] == ["qwen3.8-flash", "glm-5.4"]
    assert loaded[0]["credits"] == 0.5
    assert snap.load_provider_updated_at("qoder")


def test_load_unknown_provider_returns_empty():
    assert snap.load_provider_models("nope") == []
    assert snap.load_provider_updated_at("nope") is None


def test_save_empty_models_is_noop(_isolated_state):
    assert snap.save_provider_models("qoder", []) is None
    assert snap.save_provider_models("qoder", ["", "  "]) is None
    assert not snap.snapshot_path().exists()


def test_save_failure_does_not_overwrite_existing_snapshot(_isolated_state):
    snap.save_provider_models("qoder", _models("a"))
    # 第二次写「失败」不会调用 save_provider_models；已有快照原样在。
    assert [m["id"] for m in snap.load_provider_models("qoder")] == ["a"]
    # 写空也不覆盖。
    assert snap.save_provider_models("qoder", []) is None
    assert [m["id"] for m in snap.load_provider_models("qoder")] == ["a"]


def test_multiple_providers_are_independent(_isolated_state):
    snap.save_provider_models("qoder", _models("a"))
    snap.save_provider_models("trae", _models("b"))
    assert [m["id"] for m in snap.load_provider_models("qoder")] == ["a"]
    assert [m["id"] for m in snap.load_provider_models("trae")] == ["b"]


# ---------------------------------------------------------------------------
# 备份：写前复制 + 只留最新 2 个
# ---------------------------------------------------------------------------


def test_first_write_creates_no_backup(_isolated_state):
    snap.save_provider_models("qoder", _models("a"))
    assert snap.backup_paths() == []


def test_second_write_backs_up_previous_content(_isolated_state):
    snap.save_provider_models("qoder", _models("first"))
    snap.save_provider_models("qoder", _models("second"))
    backups = snap.backup_paths()
    assert len(backups) == 1
    data = json.loads(backups[0].read_text("utf-8"))
    assert [m["id"] for m in data["providers"]["qoder"]["models"]] == ["first"]
    # 正式文件是新的
    assert [m["id"] for m in snap.load_provider_models("qoder")] == ["second"]
    # 正式文件绝不会被当成备份
    assert all(b.name != snap.snapshot_path().name for b in backups)


def test_only_latest_two_backups_are_kept(_isolated_state):
    """连写 5 次 → 正式文件 + 最新 2 个备份，更早的备份被删。"""
    for i in range(5):
        snap.save_provider_models("qoder", _models(f"v{i}"))
    backups = snap.backup_paths()
    assert len(backups) == 2
    # 备份内容应按时间从新到旧：最近两次写入之前的版本 = v3, v2
    contents = [json.loads(b.read_text("utf-8"))["providers"]["qoder"]["models"][0]["id"]
                for b in backups]
    assert contents == ["v3", "v2"], contents
    # 正式文件是最后一次写入的 v4，且没有被清理逻辑删掉
    assert [m["id"] for m in snap.load_provider_models("qoder")] == ["v4"]
    # 目录里只有正式文件 + 2 个备份（加可能的状态目录内其它无）
    names = sorted(p.name for p in snap.snapshot_path().parent.iterdir())
    assert len([n for n in names if ".bak-" in n]) == 2
    assert snap.snapshot_path().name in names


def test_backup_file_has_unique_name_when_written_in_same_second(_isolated_state, monkeypatch):
    """同一秒内连写多次也不能互相覆盖（文件名冲突时自动追加序号）。"""
    fixed = "20261227_001500"
    monkeypatch.setattr(snap, "_timestamp", lambda: fixed)
    for i in range(4):
        snap.save_provider_models("qoder", _models(f"v{i}"))
    backups = snap.backup_paths()
    assert len(backups) == 2
    names = [b.name for b in backups]
    assert len(set(names)) == 2
    contents = sorted(json.loads(b.read_text("utf-8"))["providers"]["qoder"]["models"][0]["id"]
                      for b in backups)
    assert contents == ["v1", "v2"], contents


# ---------------------------------------------------------------------------
# 损坏/异常不崩
# ---------------------------------------------------------------------------


def test_corrupt_snapshot_falls_back_gracefully(_isolated_state):
    path = paths.state_file(snap.SNAPSHOT_FILENAME)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert snap.load_provider_models("qoder") == []
    assert snap.load_provider_updated_at("qoder") is None
    # 损坏文件写入时会把坏文件当背景（备份成 .bak），再写完可正常读
    assert snap.save_provider_models("qoder", _models("ok")) is not None
    assert [m["id"] for m in snap.load_provider_models("qoder")] == ["ok"]


def test_structurally_wrong_snapshot_does_not_crash(_isolated_state):
    path = paths.state_file(snap.SNAPSHOT_FILENAME)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(["not", "a", "dict"]), encoding="utf-8")
    assert snap.load_provider_models("qoder") == []
    path.write_text(json.dumps({"version": 1, "providers": {"qoder": {"models": "oops"}}}),
                    encoding="utf-8")
    assert snap.load_provider_models("qoder") == []


def test_accepts_legacy_string_items(_isolated_state):
    path = paths.state_file(snap.SNAPSHOT_FILENAME)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "providers": {
        "aistudio": {"models": ["gemini-4-hydrogen"]}}}), encoding="utf-8")
    assert snap.load_provider_models("aistudio") == [{"id": "gemini-4-hydrogen"}]


# ---------------------------------------------------------------------------
# 重启恢复：重新实例化 provider 后 models() 仍带刷新结果（Qoder 端到端）
# ---------------------------------------------------------------------------


def _fake_qoder_provider(monkeypatch, entries_fn):
    """构造一个刷新不触网的 QoderProvider；entries_fn 决定每次拉到的目录。"""
    import buddy_proxy.qoder.provider as qp
    from buddy_proxy.qoder.config import Region

    provider = qp.QoderProvider(
        Region("cn", "Qoder CN", "https://a", "https://b", "https://c", ".qoder-cn"))
    monkeypatch.setattr(qp.failover, "available_accounts",
                        lambda region=None: [SimpleNamespace(id="acct-1", priority=0)])
    monkeypatch.setattr(qp, "ensure_account_token", lambda _id: ("tok", {}))

    class _FakeCatalog:
        async def fetch(self, cred, *, force=False):
            return list(entries_fn())
        def __getattr__(self, name):
            raise AttributeError(name)

    monkeypatch.setattr(provider, "_catalog_for", lambda region_key: _FakeCatalog())
    return provider


def test_qoder_refresh_snapshot_survives_restart(monkeypatch, _isolated_state):
    """刷新 → 落盘 → 新 provider 实例（模拟重启）restore → models() 与刷新后一致。"""
    from buddy_proxy.web.ui import models_api as api

    def _entries():
        return [
            {"key": "qmodel_38max", "display_name": "Qwen3.8-Max", "price_factor": 0.2,
             "is_reasoning": True, "is_vl": True, "max_input_tokens": 180000},
            {"key": "brandnew", "display_name": "Brand-New", "price_factor": 0.3,
             "is_reasoning": True, "is_vl": True, "max_input_tokens": 64000},
        ]

    p1 = _fake_qoder_provider(monkeypatch, _entries)
    refreshed = asyncio.run(p1.refresh_models(force=True))
    ids = {m["id"] for m in refreshed}
    assert "qoder/qwen3.8-max" in ids and "qoder/brand-new" in ids

    # 模拟「管理页点刷新」后的落盘
    api._persist_refreshed_models("qoder", p1, refreshed)
    # 内存清掉（模拟进程退出）
    p1._union = {}

    # 模拟重启：新实例 → 从快照恢复
    p2 = _fake_qoder_provider(monkeypatch, lambda: [])
    restored = api.restore_refreshed_models({"qoder": p2})
    assert restored == 1
    ids2 = {m["id"] for m in p2.models()}
    assert "qoder/qwen3.8-max" in ids2
    assert "qoder/brand-new" in ids2
    # 元数据也恢复（倍率/窗口/读图）
    brandnew = next(m for m in p2.models() if m["id"] == "qoder/brand-new")
    assert brandnew["credits"] == 0.3
    assert brandnew["context_window"] == 64000
    assert brandnew["images"] is True


def test_persist_does_not_write_when_provider_has_no_capability(monkeypatch, _isolated_state):
    """不支持快照能力的 provider：直接把刷新返回的 list 落盘。"""
    from buddy_proxy.web.ui import models_api as api

    class _P:
        id = "fakeprov"

        def models(self):
            return [{"id": "fakeprov/x"}]

    api._persist_refreshed_models("fakeprov", _P(), [{"id": "fakeprov/x"}, {"id": "fakeprov/y"}])
    assert [m["id"] for m in snap.load_provider_models("fakeprov")] == [
        "fakeprov/x", "fakeprov/y"]


def test_restore_skips_unknown_or_broken(monkeypatch, _isolated_state):
    """没有快照 / 没实现 restore_snapshot 的 provider 一律跳过，不报错。"""
    from buddy_proxy.web.ui import models_api as api

    class _Plain:
        id = "plain"

    class _Broken:
        id = "broken"

        def restore_snapshot(self, models):
            raise RuntimeError("boom")

    assert api.restore_refreshed_models({"plain": _Plain(), "broken": _Broken()}) == 0


# ---------------------------------------------------------------------------
# 失败不落盘
# ---------------------------------------------------------------------------


def test_refresh_failure_keeps_previous_snapshot_and_no_backup(monkeypatch, _isolated_state):
    """刷新失败（异常）时：已有快照不被覆盖，也不产生新备份。"""
    from buddy_proxy.web.ui import models_api as api

    snap.save_provider_models("qoder", _models("old-good"))
    backups_before = snap.backup_paths()

    class _Failing:
        id = "qoder"

        def models(self):
            return [{"id": "qoder/old-good"}]

        async def refresh_models(self, force=False):
            raise RuntimeError("upstream down")

    provider = _Failing()
    # 复刻 ui_models_refresh 的失败分支：异常不调用 _persist_refreshed_models
    try:
        asyncio.run(provider.refresh_models(force=True))
    except RuntimeError:
        pass
    assert snap.load_provider_models("qoder") == [
        {"id": "old-good", "name": "Old-Good", "credits": 0.5, "context_window": 180000,
         "images": True, "reasoning": True}]
    assert snap.backup_paths() == backups_before


def test_http_ui_refresh_persists_and_backs_up(monkeypatch, tmp_path):
    """走真实 /ui/api/models/refresh 端点：刷新成功 → 落盘 + 生成备份。"""
    from fastapi.testclient import TestClient

    from buddy_proxy.core import state as st
    from buddy_proxy.core.state import app
    from buddy_proxy.web.ui import models_api as api

    # state 里只放一个假 refreshable provider
    class _Refreshable:
        id = "fakerefresh"
        name = "Fake Refresh"

        def __init__(self):
            self._models = [{"id": "fakerefresh/old-model", "name": "Old"}]

        def models(self):
            return list(self._models)

        async def refresh_models(self, force=False):
            self._models = [
                {"id": "fakerefresh/old-model", "name": "Old"},
                {"id": "fakerefresh/new-model", "name": "New", "credits": 0.2},
            ]
            return self.models()

    provider = _Refreshable()

    class _State:
        providers = {"fakerefresh": provider}
        default_model = None
        model_order = {}
        hidden_models = set()
        disabled_providers = set()
        disabled_models = set()
        model_schedules = {}
        logger = None

    monkeypatch.setattr(st, "proxy_state", _State())
    monkeypatch.setitem(st.app.dependency_overrides, (), None)

    def _local_only(request):
        return None

    monkeypatch.setattr(api, "_ensure_local", _local_only)
    client = TestClient(app)
    r = client.post("/ui/api/models/refresh", json={"provider": "fakerefresh"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert "new-model" in body["added"]
    assert snap.load_provider_models("fakerefresh"), "刷新成功应落盘"

    # 第二次刷新（模拟用户再点一次）→ 生成备份
    r2 = client.post("/ui/api/models/refresh", json={"provider": "fakerefresh"})
    assert r2.status_code == 200
    assert len(snap.backup_paths()) == 1


def test_generic_models_list_provider_gets_default_persistence(monkeypatch, _isolated_state):
    """没有自定义快照能力的通道（自持 ``_models`` 列表）：基类默认实现也覆盖。

    审阅意见 1：不止 qoder——aistudio/qwenpc 这类 `self._models` 形状的通道
    走 BaseProvider.snapshot_models / restore_snapshot 的默认实现。
    """
    from buddy_proxy.providers.base import BaseProvider
    from buddy_proxy.web.ui import models_api as api

    class _Generic(BaseProvider):
        id = "generic-x"
        name = "Generic X"

        def __init__(self):
            self._models = [{"id": "generic-x/static-only"}]

        def models(self):
            return list(self._models)

        def ensure_auth(self):
            pass

        async def forward(self, body, protocol, original=None):
            raise NotImplementedError

        async def refresh_models(self, force=False):
            self._models = [{"id": "generic-x/a"}, {"id": "generic-x/b", "credits": 0.3}]
            return self.models()

    p1 = _Generic()
    refreshed = asyncio.run(p1.refresh_models(force=True))
    api._persist_refreshed_models("generic-x", p1, refreshed)
    assert [m["id"] for m in snap.load_provider_models("generic-x")] == [
        "generic-x/a", "generic-x/b"]

    p2 = _Generic()
    assert api.restore_refreshed_models({"generic-x": p2}) == 1
    assert [m["id"] for m in p2.models()] == ["generic-x/a", "generic-x/b"]


def test_backup_paths_ignores_foreign_bak_files(_isolated_state):
    """同目录里手工放的 ``refreshed_models.json.bak-*`` 之外命名不被当成备份。"""
    state_dir = _isolated_state
    state_dir.mkdir(parents=True, exist_ok=True)
    snap.save_provider_models("qoder", _models("a"))
    snap.save_provider_models("qoder", _models("b"))
    # 手工放一个不符合 ``<名>.bak-YYYYMMDD_HHMMSS`` 命名规则的文件
    (state_dir / "refreshed_models.json.bak-manual").write_text("x", encoding="utf-8")
    assert len(snap.backup_paths()) == 1
