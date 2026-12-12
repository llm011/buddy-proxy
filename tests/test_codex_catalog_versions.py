"""codex 目录按 ``client_version`` 协商：新版本优先、空表退旧版。

回归背景（2026-12-13 实测）：上游目录按 ``client_version`` 分代，钉死
``0.159.0`` 时「↻ 重新拉取」只回 6 个可见模型；0.170 才出现 gpt-6.2-*、
0.180 才有 gpt-6.3-astra。所以刷新必须从新版本试起，上游对没发布的版本回空表
时退到下一个版本——但 **HTTP 错误不换版本**（那是账号/鉴权问题，该换号）。
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from buddy_proxy.codex import catalog


def _model(slug: str) -> dict:
    return {"slug": slug, "visibility": "list", "supported_in_api": True,
            "display_name": slug, "description": slug, "context_window": 1000}


class _StubClient:
    """按 ``client_version`` 回不同响应的假客户端，记录被问过的版本。"""

    def __init__(self, by_version: dict[str, object]):
        self._by_version = by_version
        self.calls: list[str] = []

    async def get(self, url, headers=None, timeout=None):
        ver = url.rsplit("client_version=", 1)[-1]
        self.calls.append(ver)
        item = self._by_version.get(ver, {"models": []})
        if isinstance(item, int):          # HTTP 状态码
            return httpx.Response(item, json={"error": "nope"})
        return httpx.Response(200, json=item)


def _fetch(client: _StubClient, **kw):
    return asyncio.run(catalog.fetch_catalog(
        client, base_url="", access_token="tok", account_id="acct", **kw))


# ── 版本序列 ────────────────────────────────────────────────────────


def test_candidate_versions_are_newest_first():
    versions = catalog.catalog_client_versions()
    assert versions == tuple(sorted(versions, key=lambda v: tuple(map(int, v.split("."))), reverse=True))
    assert versions[-1] == catalog.CATALOG_CLIENT_VERSION, "保底版本必须留在最后"


def test_env_override_goes_first(monkeypatch):
    monkeypatch.setenv(catalog.CATALOG_CLIENT_VERSION_ENV, "0.210.0")
    versions = catalog.catalog_client_versions()
    assert versions[0] == "0.210.0"
    assert versions[-1] == catalog.CATALOG_CLIENT_VERSION


# ── 协商 ────────────────────────────────────────────────────────────


def test_newest_version_wins_when_it_has_models():
    newest = catalog.catalog_client_versions()[0]
    client = _StubClient({newest: {"models": [_model("gpt-6.3-astra")]}})

    models, used = _fetch(client)

    assert used == newest
    assert [m["slug"] for m in models] == ["gpt-6.3-astra"]
    assert client.calls == [newest], "有模型就不该再问更旧的版本"


def test_empty_table_falls_back_to_older_version():
    versions = catalog.catalog_client_versions()
    newest, older = versions[0], versions[1]
    client = _StubClient({newest: {"models": []}, older: {"models": [_model("gpt-6.1-sol")]}})

    models, used = _fetch(client)

    assert used == older
    assert [m["slug"] for m in models] == ["gpt-6.1-sol"]
    assert client.calls == [newest, older]


def test_all_versions_empty_raises_and_never_returns_empty():
    client = _StubClient({})  # 每个版本都回空表
    with pytest.raises(catalog.CatalogError) as exc:
        _fetch(client)
    assert "空" in str(exc.value)
    assert client.calls == list(catalog.catalog_client_versions())


def test_http_error_does_not_try_other_versions():
    """403/401 是账号问题：必须立刻抛给调用方换号，不能在这层反复试版本。"""
    newest = catalog.catalog_client_versions()[0]
    client = _StubClient({newest: 403})

    with pytest.raises(catalog.CatalogError) as exc:
        _fetch(client)

    assert "HTTP 403" in str(exc.value)
    assert client.calls == [newest]


def test_explicit_client_version_is_single_shot():
    client = _StubClient({"0.159.0": {"models": [_model("gpt-6.1-sol")]}})
    models, used = _fetch(client, client_version="0.159.0")
    assert used == "0.159.0"
    assert client.calls == ["0.159.0"]


# ── 快照写回 ────────────────────────────────────────────────────────


def test_write_catalog_records_actual_version(tmp_path):
    path = tmp_path / "models.json"
    catalog.write_catalog(path, [{"id": "gpt-6.3-astra"}], client_version="0.180.0")
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert "client_version=0.180.0" in payload["source"]


def test_write_catalog_defaults_to_floor_version(tmp_path):
    path = tmp_path / "models.json"
    catalog.write_catalog(path, [{"id": "gpt-6.1-sol"}])
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert f"client_version={catalog.CATALOG_CLIENT_VERSION}" in payload["source"]
