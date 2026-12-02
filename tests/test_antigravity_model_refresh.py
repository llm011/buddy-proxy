"""Antigravity 运行时模型目录刷新（全离线）。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

import buddy_proxy.antigravity.provider as prov


def _account(account_id: str) -> SimpleNamespace:
    return SimpleNamespace(id=account_id)


def _ids(provider: prov.AntigravityProvider) -> set[str]:
    return {str(model["id"]) for model in provider.models()}


@pytest.fixture(autouse=True)
def _quota_rpc_on(monkeypatch):
    """本文件验证的是目录合并/容错逻辑，上游调用全被 fake 掉了，统一放开开关。

    目录刷新本身不受开关管（见 test_antigravity_provider.py 里的
    ``test_refresh_models_still_works_when_rpc_switch_is_off``）；这里放开只是
    为了不依赖默认值。
    """
    monkeypatch.setattr(prov, "_QUOTA_RPC_ENABLED", True)


def test_refresh_unions_accounts_preserves_verified_and_derives_new_models(monkeypatch):
    provider = prov.AntigravityProvider()
    static_snapshot = [dict(model) for model in prov.MODELS]
    accounts = [_account("a1"), _account("a2"), _account("broken")]
    monkeypatch.setattr(prov, "list_accounts", lambda: accounts)

    async def fake_fetch(account_id: str):
        if account_id == "broken":
            raise RuntimeError("offline")
        if account_id == "a1":
            return {"models": {
                "gemini-4-argon-low": {},
                "gemini-4-flash-extra-low": {},
                "gemini-4-flash-medium": {},
                "claude-sonnet-5-5": {},
                "chat_20706": {},
            }}
        return {"models": {
            "gemini-4-argon-high": {},
            "gemini-4-flash-high": {},
            "gpt-next-tiered": {},
            "tab_jump": {},
        }}

    monkeypatch.setattr(provider, "_fetch_available_models", fake_fetch)
    refreshed = asyncio.run(provider.refresh_models(force=True))

    refreshed_ids = {model["id"] for model in refreshed}
    assert {
        "gemini-4-argon",
        "gemini-4-flash",
        "claude-sonnet-5-5",
        "gpt-next",
    } <= refreshed_ids
    # broken 账号失败，本轮只能新增，不能把上一版 id 当成已下架。
    assert {model["id"] for model in static_snapshot} <= refreshed_ids
    assert "chat_20706" not in _ids(provider)
    assert "tab_jump" not in _ids(provider)

    by_id = provider._model_by_id
    # 本地实测条目的 metadata / upstream / effort 策略原样保留。
    local = next(model for model in static_snapshot if model["id"] == "gemini-4-argon")
    assert by_id["gemini-4-argon"] == local
    assert by_id["gemini-4-argon"] is not local

    dynamic = by_id["gemini-4-flash"]
    assert dynamic["upstream"] == "gemini-4-flash"
    assert dynamic["efforts"] == ["extra-low", "medium", "high"]
    assert dynamic["default_effort"] == "medium"
    assert dynamic["group"] == "gemini"

    # Claude 裸名里的版本/家族都属于固定模型名，不能被后缀归一化误伤。
    claude = by_id["claude-sonnet-5-5"]
    assert claude["id"] == "claude-sonnet-5-5"
    # 家族名 upstream + effort 后缀（claude-sonnet-5-5-medium）并入同一条目，
    # 对外 id 保持 models.json 声明的裸名
    assert claude["upstream"] == "claude-sonnet-5-5"
    assert claude["group"] == "claude-gpt"

    tiered = by_id["gpt-next"]
    assert tiered["efforts"] == ["tiered"]
    assert tiered["default_effort"] == "tiered"
    assert tiered["group"] == "claude-gpt"

    # 刷新只改实例目录，不得改模块级冷启动表，也不得污染另一个实例。
    assert prov.MODELS == static_snapshot
    assert "gemini-4-flash" not in _ids(prov.AntigravityProvider())


def test_refresh_blocks_stale_families_and_pins_verified_curated(monkeypatch):
    """上游目录吐旧代/已下架模型 + 不吐 premium curated 时：前者被拦、后者不丢。

    复刻线上实测：fetchAvailableModels 回传 gemini-2.5/3-flash/3.1-flash/3.5 等
    旧代变体，以及 gemini-3.1-pro / gemini-3.6-flash 这类**已 404 下架**的条目
    （2026-11-15 复测：`-low/-high` 均 404 NOT_FOUND），同时**不含**仍在供的
    gemini-4-* / claude-5-5 curated 条目。旧逻辑会「灌垃圾 + 丢好货」。
    """
    provider = prov.AntigravityProvider()
    monkeypatch.setattr(prov, "list_accounts", lambda: [_account("a1")])

    async def fake_fetch(_account_id: str):
        return {"models": {
            # 旧代/内部变体：全部应被 blocked_prefixes 拦掉
            "gemini-2.5-flash": {},
            "gemini-2.5-pro": {},
            "gemini-3-flash": {},
            "gemini-3-flash-agent": {},
            "gemini-3.1-flash-lite": {},
            "gemini-3.1-flash-low": {},
            "gemini-3.5-flash-lite": {},
            "gemini-3.5-flash-low": {},
            # 已下架但目录仍回传的 premium 条目（2026-11-15 实测 404）
            "gemini-3.1-pro-low": {},
            "gemini-3.1-pro-high": {},
            "gemini-3.6-flash-medium": {},
            # 混合大小写旧代名字也要拦住（blocklist 大小写不敏感）
            "Gemini-2.5-Flash-Thinking": {},
            # 上游 -disabled 占位条目：在 gemini-4 区间里，前缀表拦不住，
            # 实测 404 NOT_FOUND 且唯一没有 quotaInfo，必须按后缀丢掉
            "gemini-4-carbon-disabled": {},
            # 仍在供的 curated upstream（校验过，应保留）
            "gemini-3.8-flash-tiered": {},
            "claude-sonnet-5-5-medium": {},
            "claude-opus-5-5-medium": {},
            # 货真价实的新模型（不在前缀表里，应照常被发现）
            "gemini-4-argon-high": {},
        }}

    monkeypatch.setattr(provider, "_fetch_available_models", fake_fetch)
    asyncio.run(provider.refresh_models())
    ids = _ids(provider)

    # 旧代全军覆没（含混合大小写变体）
    for stale in ("gemini-2.5-flash", "gemini-2.5-pro", "gemini-3-flash",
                  "gemini-3-flash-agent", "gemini-3.1-flash-lite",
                  "gemini-3.1-flash-low", "gemini-3.5-flash-lite", "gemini-3.5-flash",
                  "Gemini-2.5-Flash-Thinking",
                  "gemini-3.1-pro", "gemini-3.6-flash", "gemini-4-carbon-disabled"):
        assert stale not in ids, stale
    # curated premium 虽未被上游目录回传，也必须保住（verified-sticky）；
    # 已下架的 claude-4-6 已从表里删掉，刷新不会把它拉回来。
    assert {"gemini-3.8-flash", "gemini-4-hydrogen", "gemini-4-argon",
            "claude-opus-5-5", "claude-sonnet-5-5", "gpt-oss-120b"} <= ids
    assert not {"claude-opus-4-6-thinking", "claude-sonnet-4-6"} & ids
    # 生图模型不随旧代前缀被拦（前缀收窄到 -lite），刷新后仍在
    assert "gemini-3.1-flash-image" in ids
    # 真·新模型照常收录
    assert "gemini-4-argon" in ids


def test_refresh_keeps_curated_ids_when_upstream_returns_effort_variants(monkeypatch):
    """上游回传家族 + effort 变体时，对外 id 必须仍是 models.json 的 id。

    线上实测：fetchAvailableModels 回传 gemini-4-hydrogen-xhigh、
    claude-opus-5-5-medium 这类变体名。旧合并逻辑只按「去后缀后的 base」
    精确匹配静态条目，匹配不上就另起动态条目，导致 /v1/models 里出现
    另一套同前缀 id（gemini-4-hydrogen-xhigh / claude-opus-5-5），客户端按
    旧 id 配置的请求直接 400「未知模型」。
    """
    provider = prov.AntigravityProvider()
    monkeypatch.setattr(prov, "list_accounts", lambda: [_account("a1")])

    async def fake_fetch(_account_id: str):
        return {"models": {
            "gemini-4-hydrogen-low": {},
            "gemini-4-hydrogen-xhigh": {},
            "gemini-4-argon-high": {},
            "gemini-3.8-flash-tiered": {},
            "claude-opus-5-5-medium": {},
            "claude-sonnet-5-5-medium": {},
            "gpt-oss-120b-medium": {},
        }}

    monkeypatch.setattr(provider, "_fetch_available_models", fake_fetch)
    asyncio.run(provider.refresh_models())
    ids = _ids(provider)

    # 对外 id 与静态表一致，不出现上游变体名
    assert {"gemini-4-hydrogen", "gemini-4-argon", "gemini-3.8-flash",
            "claude-opus-5-5", "claude-sonnet-5-5", "gpt-oss-120b"} <= ids
    assert not {"gemini-4-hydrogen-xhigh", "gemini-4-hydrogen-low",
                "claude-opus-5-5-medium", "claude-sonnet-5-5-medium"} & ids

    by_id = provider._model_by_id
    hydrogen = by_id["gemini-4-hydrogen"]
    # verified 条目的 metadata 原样保留，档位取并集、默认档不变
    static_hydrogen = next(m for m in prov.MODELS if m["id"] == "gemini-4-hydrogen")
    assert hydrogen["default_effort"] == static_hydrogen["default_effort"] == "high"
    assert hydrogen["efforts"] == ["low", "medium", "high", "xhigh"]
    assert hydrogen["upstream"] == "gemini-4-hydrogen"
    assert hydrogen["group"] == "gemini"
    # 家族名 upstream（claude-*-5-5）同样并入静态条目
    assert by_id["claude-opus-5-5"]["upstream"] == "claude-opus-5-5"
    assert by_id["gpt-oss-120b"]["upstream"] == "gpt-oss-120b-medium"


def test_refresh_union_appends_new_upstream_effort_without_changing_default(monkeypatch):
    """上游新见档位并入静态条目，但 default_effort 不被改写。"""
    provider = prov.AntigravityProvider()
    monkeypatch.setattr(prov, "list_accounts", lambda: [_account("a1")])

    async def fake_fetch(_account_id: str):
        return {"models": {"gemini-4-argon-extra-low": {}}}

    monkeypatch.setattr(provider, "_fetch_available_models", fake_fetch)
    asyncio.run(provider.refresh_models())

    argon = provider._model_by_id["gemini-4-argon"]
    assert argon["efforts"] == ["low", "medium", "high", "extra-low"]
    assert argon["default_effort"] == "medium"
    assert argon["description"].startswith("Gemini 4 Argon")


def test_family_prefix_match_only_folds_into_verified_entries(monkeypatch):
    """家族前缀归一限定在 curated（verified）条目，不吞上游真实新模型。"""
    provider = prov.AntigravityProvider()
    monkeypatch.setattr(prov, "list_accounts", lambda: [_account("a1")])

    async def fake_fetch(_account_id: str):
        return {"models": {
            "gemini-4-hydrogen-xhigh": {},
            "gemini-4-hydrogen-air-xhigh": {},
        }}

    monkeypatch.setattr(provider, "_fetch_available_models", fake_fetch)
    asyncio.run(provider.refresh_models())
    ids = _ids(provider)

    # verified 的 gemini-4-hydrogen 继续以基名对外
    assert "gemini-4-hydrogen" in ids
    assert "gemini-4-hydrogen-xhigh" not in ids
    # 同前缀但不在 models.json 里的真·新模型照常独立暴露
    assert "gemini-4-hydrogen-air" in ids  # -xhigh 去掉后是独立基名


def test_blocked_prefix_keeps_gross_prefix_with_explicit_exception():
    """旧代前缀保持粗粒度，生图模型靠显式例外放行。"""
    from buddy_proxy.antigravity.model_catalog import _is_blocked_base

    assert _is_blocked_base("gemini-3.1-flash-lite")
    assert _is_blocked_base("gemini-3.1-flash-low")
    assert not _is_blocked_base("gemini-3.1-flash-image")
    assert not _is_blocked_base("Gemini-3.1-Flash-Image")  # 例外大小写不敏感
    assert not _is_blocked_base("gemini-4-flash")
    # -disabled 占位条目：落在 gemini-4 区间，只能按后缀识别（实测 404）
    assert _is_blocked_base("gemini-4-carbon-disabled")
    assert _is_blocked_base("Gemini-4-Carbon-Disabled")
    assert not _is_blocked_base("gemini-4-carbon")


def test_refresh_all_failures_or_empty_keep_previous_catalog(monkeypatch):
    provider = prov.AntigravityProvider()
    before = provider.models()
    monkeypatch.setattr(
        prov, "list_accounts", lambda: [_account("a1"), _account("a2")]
    )

    async def all_fail(account_id: str):
        raise RuntimeError(f"{account_id} down")

    monkeypatch.setattr(provider, "_fetch_available_models", all_fail)
    with pytest.raises(RuntimeError, match="全部失败"):
        asyncio.run(provider.refresh_models())
    assert provider.models() == before

    async def only_internal(_account_id: str):
        return {"models": {"chat_hidden": {}, "tab_hidden": {}}}

    monkeypatch.setattr(provider, "_fetch_available_models", only_internal)
    with pytest.raises(RuntimeError, match="均无公开模型"):
        asyncio.run(provider.refresh_models())
    assert provider.models() == before


def test_refresh_with_no_available_account_keeps_previous_catalog(monkeypatch):
    provider = prov.AntigravityProvider()
    before = provider.models()
    monkeypatch.setattr(prov, "list_accounts", lambda: [])

    with pytest.raises(RuntimeError, match="没有可用于刷新"):
        asyncio.run(provider.refresh_models())
    assert provider.models() == before


def test_partial_refresh_keeps_failed_account_models_and_queries_cooled_accounts(monkeypatch):
    provider = prov.AntigravityProvider()
    accounts = [_account("healthy"), _account("cooled")]
    monkeypatch.setattr(prov, "list_accounts", lambda: accounts)
    # 即使聊天 failover 会过滤 cooled，目录刷新也必须探它。
    monkeypatch.setattr(prov.failover, "available_accounts", lambda: [accounts[0]])
    rounds = 0
    calls: list[str] = []

    async def fake_fetch(account_id: str):
        nonlocal rounds
        calls.append(account_id)
        if rounds == 0:
            return {"models": {f"{account_id}-only-low": {}}}
        if account_id == "cooled":
            raise OSError("temporary failure")
        return {"models": {"healthy-only-high": {}, "brand-new-medium": {}}}

    monkeypatch.setattr(provider, "_fetch_available_models", fake_fetch)
    asyncio.run(provider.refresh_models())
    assert {"healthy-only", "cooled-only"} <= _ids(provider)
    rounds = 1
    asyncio.run(provider.refresh_models())

    assert calls == ["healthy", "cooled", "healthy", "cooled"]
    assert {"healthy-only", "cooled-only", "brand-new"} <= _ids(provider)


def test_unknown_model_is_rejected_instead_of_routing_to_default(monkeypatch):
    provider = prov.AntigravityProvider()
    monkeypatch.setattr(provider, "ensure_auth", lambda: None)

    with pytest.raises(prov.HTTPException) as exc_info:
        asyncio.run(provider.forward(
            {"model": "antigravity/not-a-real-model"},
            "openai",
        ))
    assert exc_info.value.status_code == 400
    assert "未知模型" in str(exc_info.value.detail)


def test_refreshed_model_routes_and_drives_quota_mapping(monkeypatch):
    provider = prov.AntigravityProvider()
    account = _account("a1")
    monkeypatch.setattr(prov, "list_accounts", lambda: [account])

    async def fake_fetch(_account_id: str):
        return {"models": {
            "gemini-4-pro-low": {},
            "gemini-4-pro-high": {},
        }}

    monkeypatch.setattr(provider, "_fetch_available_models", fake_fetch)
    asyncio.run(provider.refresh_models())

    quota = provider._quota_items_from(
        {"models": {
            "gemini-4-pro-high": {
                "quotaInfo": {"remainingFraction": 0.75}
            },
            # 运行时目录里根本没有的模型不得凭上游额度响应凭空参与映射。
            "gemini-9-ghost-high": {
                "quotaInfo": {"remainingFraction": 0.1}
            },
        }},
        "",
    )
    gemini = next(q for q in quota if q["models_in_group"] == ["gemini-4-pro"])
    assert gemini["label"] == "Gemini 组"
    assert gemini["remaining"] == 750.0
    assert all("gemini-9-ghost" not in g for q in quota for g in q["models_in_group"])

    captured: dict[str, str] = {}

    def fake_convert(body, *, project_id, model, account_id=""):
        captured.update(project_id=project_id, model=model, account_id=account_id)
        return {}

    async def fake_client():
        return object()

    async def fake_send(_client, _method, _body, _headers, _stream):
        # 有真文本才算成功：空 candidates 会被首事件闸门判为「空内容」换号
        return httpx.Response(200, json={"candidates": [{
            "content": {"parts": [{"text": "pong"}], "role": "model"}}]})

    monkeypatch.setattr(provider, "ensure_auth", lambda: None)
    monkeypatch.setattr(prov.failover, "available_accounts",
                        lambda model=None: [account])
    monkeypatch.setattr(prov, "ensure_account_token", lambda _account_id: ("token", {"project_id": "p1"}))
    monkeypatch.setattr(prov, "chat_to_antigravity_request", fake_convert)
    monkeypatch.setattr(prov, "gemini_response_to_chat", lambda _payload, *, model: {"model": model})
    monkeypatch.setattr(provider, "_get_client", fake_client)
    monkeypatch.setattr(provider, "_send_with_fallback", fake_send)

    response = asyncio.run(provider.forward(
        {"model": "antigravity/gemini-4-pro", "reasoning_effort": "high"},
        "openai",
    ))
    assert response.status_code == 200
    assert captured == {"project_id": "p1", "model": "gemini-4-pro-high", "account_id": "a1"}
