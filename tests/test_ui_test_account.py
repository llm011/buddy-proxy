"""模型测试弹窗：候选账号列表 + 指定账号 + 回包里的「所用账号」。

覆盖：
- ``GET /ui/api/test/accounts``：有账号池的通道给脱敏候选，其它给空列表
- ``POST /ui/api/test``：带 ``account_id`` 时只把该账号送进选号，回包带 ``account``
- 指定了不存在的账号 / 不支持选号的通道 → 400，不悄悄换号
- 不指定账号时保持原行为（``account_auto`` 为真、不猜）

完全离线：账号快照用 monkeypatch 注入假数据，不发上游。
"""
from __future__ import annotations

import time
from types import SimpleNamespace
from unittest import mock

import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from buddy_proxy import __main__ as m
from buddy_proxy.core import state as st
from buddy_proxy.core import test_account
from buddy_proxy.core.metrics import MetricsCollector
from buddy_proxy.providers.base import BaseProvider


# ---------------------------------------------------------------------------
# 假 provider / 假 state
# ---------------------------------------------------------------------------
class AccountPickerProvider(BaseProvider):
    """复刻 codebuddy/trae 的选号路径：读 ``available_accounts``，选第一个。

    账号池是模块级函数（和真实通道一样），测试里 monkeypatch 它。
    """

    id = "fakepool"
    name = "Fake Pool Provider"

    def __init__(self, pool):
        self._pool = pool
        self.last_body = None

    def models(self):
        return [{"id": "fake-model", "description": "Fake Model"}]

    def ensure_auth(self):
        pass

    def _accounts(self):
        return test_account.filter_candidates(self._pool())

    async def forward(self, body, protocol, original=None):
        self.last_body = dict(body)
        accounts = self._accounts()
        if not accounts:
            raise HTTPException(status_code=429, detail={"error": {"message": "没有可用账号"}})
        chosen = accounts[0]
        # 与真实通道选号点同一行埋点
        test_account.note_account(getattr(chosen, "id", chosen))
        return JSONResponse({
            "id": "chatcmpl-fake",
            "model": body.get("model"),
            "choices": [{"message": {"role": "assistant", "content": "pong"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        })


class PlainProvider(AccountPickerProvider):
    """单账号通道：没有账号池，也不调 note_account。"""

    id = "plain"

    async def forward(self, body, protocol, original=None):
        self.last_body = dict(body)
        return JSONResponse({
            "id": "chatcmpl-plain",
            "model": body.get("model"),
            "choices": [{"message": {"role": "assistant", "content": "pong"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        })


def _make_state(providers, tmp_path):
    return SimpleNamespace(
        providers=providers,
        mock_dir=None,
        started_at=time.time(),
        enable_desensitize=False,
        enable_optimize_context=False,
        verbose_llm=False,
        default_provider="codebuddy",
        default_model=None,
        disabled_models=set(),
        hidden_models=set(),
        disabled_providers=set(),
        model_schedules={},
        model_order={},
        load_balance=set(),
        session_rotation=set(),
        disabled_accounts=set(),
        metrics=MetricsCollector(tmp_path / "metrics.jsonl"),
        write_log=mock.MagicMock(),
        ensure_auth=mock.MagicMock(),
        logger=mock.MagicMock(),
        runtime_info={"app_version": "test", "system_version": "test"},
    )


@pytest.fixture(autouse=True)
def _isolated_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("BUDDY_PROXY_SETTINGS", str(tmp_path / "settings.json"))


@pytest.fixture()
def env(tmp_path, monkeypatch):
    pool = [SimpleNamespace(id="uid-aaaa111222333"),
            SimpleNamespace(id="uid-bbbb444555666")]
    provider = AccountPickerProvider(lambda: list(pool))
    plain = PlainProvider(lambda: [])
    state = _make_state({"fakepool": provider, "plain": plain}, tmp_path)
    monkeypatch.setattr(st, "proxy_state", state)
    client = TestClient(m.app)
    return SimpleNamespace(state=state, provider=provider, plain=plain,
                           pool=pool, client=client)


def _patch_accounts(monkeypatch, rows):
    """把「按通道读本地账号快照」换成假数据（不碰真实凭据目录）。

    同时登记 ``fakepool`` 为可指定账号的通道——线上这份清单是真实通道
    （codebuddy/trae/doubaowork…），测试用假 provider 就得自己往表里加。
    """
    from buddy_proxy.web.ui import models_api

    async def _fake_status(pid):
        return {"accounts": rows} if pid == "fakepool" else None

    monkeypatch.setattr(models_api, "_test_account_status", _fake_status)
    monkeypatch.setitem(models_api._TEST_ACCOUNT_STATUS, "fakepool",
                        ("(fake)", "(fake)", None))
    monkeypatch.setattr(test_account, "HOOK_POINTS",
                        test_account.HOOK_POINTS | {"fakepool"})


# ---------------------------------------------------------------------------
# 候选账号列表
# ---------------------------------------------------------------------------
def test_accounts_lists_candidates_masked(env, monkeypatch):
    _patch_accounts(monkeypatch, [
        {"id": "uid-aaaa111222333", "nickname": "小明", "index": 1},
        {"id": "uid-bbbb444555666", "nickname": "小红", "index": 2,
         "cooling": [{"kind": "quota", "minutes_left": 3.0}]},
    ])
    body = env.client.get("/ui/api/test/accounts?provider=fakepool&model=fake-model").json()
    assert body["supported"] is True
    rows = body["accounts"]
    assert [r["id"] for r in rows] == ["uid-aaaa111222333", "uid-bbbb444555666"]
    # 展示文本只带昵称 + 尾号，不是完整 id
    assert rows[0]["display"] == "小明 · 222333"
    assert "uid-aaaa111222333" not in rows[0]["display"]
    assert rows[1]["disabled"] is True and rows[1]["reason"] == "冷却中"
    assert rows[0]["disabled"] is False


def test_accounts_empty_for_unsupported_or_unknown(env):
    body = env.client.get("/ui/api/test/accounts?provider=plain").json()
    assert body == {"accounts": [], "supported": False}
    body = env.client.get("/ui/api/test/accounts?provider=nope").json()
    assert body == {"accounts": [], "supported": False}
    body = env.client.get("/ui/api/test/accounts").json()
    assert body == {"accounts": [], "supported": False}


def test_accounts_infers_provider_from_prefixed_model(env, monkeypatch):
    _patch_accounts(monkeypatch, [
        {"id": "uid-aaaa111222333", "nickname": "小明", "index": 1},
    ])
    body = env.client.get("/ui/api/test/accounts?model=fakepool/fake-model").json()
    assert body["supported"] is True
    assert body["accounts"][0]["id"] == "uid-aaaa111222333"


# ---------------------------------------------------------------------------
# POST /ui/api/test：指定账号
# ---------------------------------------------------------------------------
def test_ui_test_pins_account_and_reports_it(env, monkeypatch):
    _patch_accounts(monkeypatch, [
        {"id": "uid-aaaa111222333", "nickname": "小明", "index": 1},
        {"id": "uid-bbbb444555666", "nickname": "小红", "index": 2},
    ])
    body = env.client.post("/ui/api/test", json={
        "provider": "fakepool", "model": "fake-model",
        "account_id": "uid-bbbb444555666",
    }).json()
    assert body["ok"] is True
    # 指定第二个号：实际选号只剩它 → 走的不是默认第一个
    assert body["account"] == "小红 · 555666"
    assert body["account_id"] == "555666"   # 只回尾号，不回完整 id
    assert body["account_auto"] is False


def test_ui_test_unknown_account_is_400(env, monkeypatch):
    _patch_accounts(monkeypatch, [
        {"id": "uid-aaaa111222333", "nickname": "小明", "index": 1},
    ])
    r = env.client.post("/ui/api/test", json={
        "provider": "fakepool", "model": "fake-model",
        "account_id": "uid-not-there-999",
    })
    assert r.status_code == 400
    assert "不在" in r.json()["detail"]["error"]["message"]


def test_ui_test_unsupported_provider_with_account_is_400(env):
    r = env.client.post("/ui/api/test", json={
        "provider": "plain", "model": "fake-model", "account_id": "whatever",
    })
    assert r.status_code == 400
    assert "不支持指定账号" in r.json()["detail"]["error"]["message"]


def test_ui_test_without_account_keeps_auto_behaviour(env, monkeypatch):
    _patch_accounts(monkeypatch, [
        {"id": "uid-aaaa111222333", "nickname": "小明", "index": 1},
        {"id": "uid-bbbb444555666", "nickname": "小红", "index": 2},
    ])
    body = env.client.post("/ui/api/test", json={
        "provider": "fakepool", "model": "fake-model"}).json()
    assert body["ok"] is True
    # 没指定账号：选号点选到谁就报谁，仍是自动路由
    assert body["account"] == "小明 · 222333"
    assert body["account_id"] == "222333"
    assert body["account_auto"] is False


def test_ui_test_account_auto_when_provider_does_not_note(env):
    body = env.client.post("/ui/api/test", json={
        "provider": "plain", "model": "fake-model"}).json()
    assert body["ok"] is True
    assert body["account"] == "" and body["account_auto"] is True


def test_filter_candidates_only_pins_current_context():
    rows = [SimpleNamespace(id="a1"), SimpleNamespace(id="a2")]
    assert [test_account.account_id_of(r) for r in test_account.filter_candidates(rows)] == ["a1", "a2"]
    with test_account.pin_account("a2"):
        assert [test_account.account_id_of(r) for r in test_account.filter_candidates(rows)] == ["a2"]
        # 指定了不在候选里的号 → 空列表（调用方走「没有可用账号」而不是换号）
        with test_account.pin_account("nope"):
            assert test_account.filter_candidates(rows) == []
    assert [test_account.account_id_of(r) for r in test_account.filter_candidates(rows)] == ["a1", "a2"]


def test_mask_account_trims_tail():
    assert test_account.mask_account("uid-1234567890", name="阿明") == "阿明 · 567890"
    assert test_account.mask_account("abc123", name="") == "abc123"
    assert test_account.mask_account("") == ""


# ---------------------------------------------------------------------------
# doubaowork：候选 id 必须是完整 uid（pin 按 Account.uid 全串比）
# ---------------------------------------------------------------------------
def test_doubaowork_candidate_id_is_full_uid_and_pins():
    """``_doubaowork_test_accounts`` 的 id 要能让 ``filter_candidates`` 命中。

    线上踩过：候选 id 写成 uid 尾 6 位，前端传 ``"254206"`` 后候选池被滤成空，
    报 401「doubaowork 账号池无可用账号」。这里验证「尾号条 → 完整 uid」的回查，
    以及拿这份 id 去 pin 后候选非空。
    """
    from buddy_proxy.web.ui import models_api

    def _acc(uid, **kw):
        return SimpleNamespace(uid=uid, **kw)

    accounts = [
        _acc("uid-aaaa-145003", nickname="小A"),
        _acc("uid-bbbb-254206", nickname="小B", disabled=True, disabled_reason="login_required"),
    ]
    payload = {"items": [
        {"uid_tail": "145003", "nickname": "小A", "disabled": False},
        {"uid_tail": "254206", "nickname": "小B", "disabled": True,
         "disabled_reason": "login_required"},
        # 账号已删/查不到：不拿尾号冒充 id，直接丢
        {"uid_tail": "999999", "nickname": "已删", "disabled": False},
    ]}

    import buddy_proxy.doubaowork.credentials as dw_creds
    orig = dw_creds.list_accounts
    dw_creds.list_accounts = lambda: list(accounts)
    try:
        rows = models_api._doubaowork_test_accounts(payload)
        assert [r["id"] for r in rows] == ["uid-aaaa-145003", "uid-bbbb-254206"]
        assert rows[1]["disabled"] is True and rows[1]["disabled_reason"] == "login_required"

        # 用返回的 id 去 pin：候选必须非空（线上 bug 就是这里空掉）
        with test_account.pin_account(rows[0]["id"]):
            kept = test_account.filter_candidates(accounts)
        assert [a.uid for a in kept] == ["uid-aaaa-145003"]
    finally:
        dw_creds.list_accounts = orig
