"""MiniMax Code 通道单测 —— 全离线，不访问上游。

锁定的契约（2026-12-13 接入时用真实 OAuth token 实测确认，见各测试注释）：

1. **认证头只能是 Bearer**：OAuth token 不是 API secret key。实测打
   ``/v1/chat/completions`` 与 ``/v1/responses`` 时带 ``x-api-key`` 会被回 401
   ``Please carry the API secret key in the 'Authorization' field``。与
   ``minimax`` 通道（key，两种头都收）刻意不同。
2. **基址取 ``resource_url``**：由授权服务器按账号所在区下发（实测国内账号是
   ``https://api.minimaxi.com``）。写死 ``api.minimax.cn`` 会打到不认这个 token
   的网关上（1004 登录失败）。
3. **三协议直通且用 original**：与 ``minimax`` 通道同构——responses/anthropic
   必须发协议转换前的请求体。
4. **token 自动刷新**：access token 快过期时用 refresh_token 换，并发只刷一次。
5. **合规边界**：不读桌面端凭据、不带 ``User-Agent: MiniMaxAgent`` 之类的
   客户端伪装头——用测试钉住，免得后人「优化」时把伪装头加回来。
"""
from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from buddy_proxy.providers import minimax_code_oauth as oauth
from buddy_proxy.providers.minimax_code import (
    MiniMaxCodeProvider,
    auth_headers,
    fetch_remains,
)


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _isolate_state(tmp_path, monkeypatch):
    """隔离状态目录与凭据，绝不读真实用户的 token。"""
    monkeypatch.setenv("BUDDY_PROXY_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("MINIMAX_CODE_BASE_URL", raising=False)


def _creds(**over) -> dict:
    base = {
        "access_token": "tok-abc",
        "refresh_token": "ref-abc",
        "expires_at": time.time() + 3600,
        "resource_url": "https://api.minimaxi.com",
        "notification_message": "Current Plan: Build",
    }
    base.update(over)
    return base


def _provider(handler, *, creds: dict | None = None) -> MiniMaxCodeProvider:
    """构造 provider：落一份凭据，并把 httpx client 换成 MockTransport。"""
    oauth.save_credentials(creds if creds is not None else _creds())
    p = MiniMaxCodeProvider()
    p._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return p


def _recording_provider(**kw):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["host"] = request.url.host
        seen["body"] = json.loads(request.content)
        seen["auth"] = request.headers.get("authorization")
        seen["x_api_key"] = request.headers.get("x-api-key")
        seen["ua"] = request.headers.get("user-agent")
        seen["anthropic_version"] = request.headers.get("anthropic-version")
        return httpx.Response(200, json=_CHAT_JSON)

    return _provider(handler, **kw), seen


_CHAT_JSON = {
    "id": "076d4b97f7f6a363d65d3432a6cd485c", "object": "chat.completion",
    "model": "MiniMax-M4",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"},
                 "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
}

#: 2026-12-13 真实响应（脱敏）。``*_count`` 全是 0——官方只报百分比。
_REMAINS_PAYLOAD = {
    "model_remains": [{
        "end_time": 1797113659218,
        "model_name": "general",
        "current_interval_total_count": 0,
        "current_interval_usage_count": 0,
        "current_interval_remaining_percent": 99,
        "current_weekly_total_count": 0,
        "current_weekly_usage_count": 0,
        "weekly_end_time": 1797687861774,
        "current_weekly_remaining_percent": 58,
    }],
    "base_resp": {"status_code": 0, "status_msg": "success"},
}


# ---------------------------------------------------------------------------
# 认证头
# ---------------------------------------------------------------------------

def test_auth_headers_use_bearer_never_x_api_key():
    """OAuth token 只能用 Bearer：带 x-api-key 打 openai/responses 会 401。"""
    h = auth_headers("tok-abc")
    assert h["Authorization"] == "Bearer tok-abc"
    assert "x-api-key" not in h


def test_auth_headers_add_anthropic_version_only_for_anthropic():
    assert auth_headers("t", protocol="anthropic").get("anthropic-version") == "2023-06-01"
    assert auth_headers("t", protocol="openai").get("anthropic-version") is None


def test_forward_never_sends_x_api_key_or_spoofed_client_headers():
    """合规边界：不带 x-api-key，也不带桌面端的 User-Agent 伪装头。

    本通道走的是官方 CLI 自己的 OAuth，不靠伪装成桌面端客户端拿权益。
    """
    p, seen = _recording_provider()
    asyncio.run(p.forward(
        {"model": "MiniMax-M4", "messages": [{"role": "user", "content": "hi"}],
         "stream": False}, "openai"))
    assert seen["x_api_key"] is None
    assert seen["auth"] == "Bearer tok-abc"
    assert "MiniMaxAgent" not in (seen["ua"] or "")
    assert "Mavis" not in (seen["ua"] or "")


# ---------------------------------------------------------------------------
# 基址
# ---------------------------------------------------------------------------

def test_base_url_prefers_resource_url():
    """授权服务器下发的 resource_url 优先，不能写死 api.minimax.cn。"""
    assert oauth.api_base(_creds()) == "https://api.minimaxi.com"


def test_base_url_falls_back_when_resource_url_missing():
    assert oauth.api_base(_creds(resource_url="")) == oauth.DEFAULT_API_BASE


def test_base_url_env_override_wins(monkeypatch):
    monkeypatch.setenv("MINIMAX_CODE_BASE_URL", "https://relay.test/")
    assert oauth.api_base(_creds()) == "https://relay.test"


def test_forward_targets_resource_url_host():
    p, seen = _recording_provider()
    asyncio.run(p.forward(
        {"model": "MiniMax-M4", "messages": [], "stream": False}, "openai"))
    assert seen["host"] == "api.minimaxi.com"


# ---------------------------------------------------------------------------
# 转发
# ---------------------------------------------------------------------------

def test_openai_forward_uses_body_and_official_path():
    p, seen = _recording_provider()
    resp = asyncio.run(p.forward(
        {"model": "minimax-m4", "messages": [{"role": "user", "content": "hi"}],
         "stream": False}, "openai"))
    assert resp.status_code == 200
    assert seen["path"] == "/v1/chat/completions"
    # 别名在发上游前必须归一：官方不认 minimax-m4
    assert seen["body"]["model"] == "MiniMax-M4"


def test_responses_forward_uses_original_body():
    """responses 必须发 original（Responses 形状），不是转换后的 chat。"""
    p, seen = _recording_provider()
    original = {"model": "MiniMax-M4", "input": "hi", "max_output_tokens": 16,
                "stream": False}
    asyncio.run(p.forward({"model": "MiniMax-M4", "messages": [], "stream": False},
                          "responses", original=original))
    assert seen["path"] == "/v1/responses"
    assert "input" in seen["body"]
    assert "messages" not in seen["body"]


def test_anthropic_forward_uses_anthropic_prefix():
    p, seen = _recording_provider()
    original = {"model": "MiniMax-M4", "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}], "stream": False}
    asyncio.run(p.forward({"model": "MiniMax-M4", "messages": [], "stream": False},
                          "anthropic", original=original))
    assert seen["path"] == "/anthropic/v1/messages"
    assert seen["body"]["max_tokens"] == 16
    assert seen["anthropic_version"] == "2023-06-01"


def test_internal_fields_are_not_forwarded():
    p, seen = _recording_provider()
    asyncio.run(p.forward(
        {"model": "MiniMax-M4", "messages": [], "stream": False,
         "_buddy_internal": "x"}, "openai"))
    assert "_buddy_internal" not in seen["body"]


def test_nonstream_response_is_read_before_json():
    """非流式必须显式 aread()，否则 httpx 抛 ResponseNotRead。"""
    p, _ = _recording_provider()
    resp = asyncio.run(p.forward(
        {"model": "MiniMax-M4", "messages": [{"role": "user", "content": "hi"}],
         "stream": False}, "openai"))
    assert json.loads(resp.body)["model"] == "MiniMax-M4"


def test_streaming_passes_through_sse():
    sse = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n'

    def handler(r):
        return httpx.Response(200, content=sse,
                              headers={"content-type": "text/event-stream"})

    p = _provider(handler)

    async def run():
        resp = await p.forward(
            {"model": "MiniMax-M4", "messages": [{"role": "user", "content": "hi"}],
             "stream": True}, "openai")
        return resp, b"".join([c async for c in resp.body_iterator])

    resp, body = asyncio.run(run())
    assert resp.media_type == "text/event-stream"
    assert body == sse, "SSE 必须原样透传，不做本地转换"


def test_upstream_error_is_passed_through():
    err = {"type": "error", "error": {"type": "authorized_error",
                                      "message": "login fail: Please carry the API secret key"}}

    def handler(r):
        return httpx.Response(401, json=err)

    p = _provider(handler)
    resp = asyncio.run(p.forward(
        {"model": "MiniMax-M4", "messages": [], "stream": False}, "openai"))
    assert resp.status_code == 401
    assert "API secret key" in json.loads(resp.body)["error"]["message"]


def test_transport_error_becomes_502():
    def handler(r):
        raise httpx.ConnectError("boom")

    p = _provider(handler)
    with pytest.raises(Exception) as ei:
        asyncio.run(p.forward({"model": "MiniMax-M4", "messages": [], "stream": False},
                              "openai"))
    assert ei.value.status_code == 502


def test_timeout_becomes_504():
    def handler(r):
        raise httpx.ReadTimeout("slow")

    p = _provider(handler)
    with pytest.raises(Exception) as ei:
        asyncio.run(p.forward({"model": "MiniMax-M4", "messages": [], "stream": False},
                              "openai"))
    assert ei.value.status_code == 504


def test_missing_credentials_raises_actionable_401():
    """没登录时给可操作的提示，指向 buddy login minimax-code。"""
    p = MiniMaxCodeProvider()
    with pytest.raises(Exception) as ei:
        p.ensure_auth()
    assert ei.value.status_code == 401
    assert "buddy login minimax-code" in json.dumps(ei.value.detail)


# ---------------------------------------------------------------------------
# 模型目录 / 路由归属
# ---------------------------------------------------------------------------

def test_models_carry_capability_metadata():
    """目录复用 minimax 通道的实测表，能力字段必须齐全。

    漏写 ``images`` 会让首次刷新前的 /v1/models 把能读图的 M4 报成纯文本，
    客户端据此把用户发的图片整张剥掉。
    """
    models = {m["id"]: m for m in MiniMaxCodeProvider().models()}
    assert models["MiniMax-M4"]["images"] is True
    assert models["MiniMax-M4"]["max_output"] == 262144
    assert models["MiniMax-M3"]["images"] is False


def test_owned_by_is_this_channel():
    assert all(m["owned_by"] == "minimax-code" for m in MiniMaxCodeProvider().models())


def test_route_priority_lower_than_minimax_and_codebuddy():
    """裸名撞车时让位：不能把既有流量静默改道到本通道。"""
    from buddy_proxy.providers.minimax import MiniMaxProvider
    assert MiniMaxCodeProvider.route_priority < MiniMaxProvider.route_priority < 100


def test_accepts_model_exact_and_prefixed():
    p = MiniMaxCodeProvider()
    assert p.accepts_model("MiniMax-M4")
    assert p.accepts_model("minimax-code/MiniMax-M4")
    assert not p.accepts_model("minimax/MiniMax-M4")
    assert not p.accepts_model("gpt-4o")


def test_alias_never_wins_in_exact_round():
    """别名轮是兜底：aliases=False 时只认 id，别抢别的通道的模型。"""
    p = MiniMaxCodeProvider()
    assert p.accepts_model("minimax-m4", aliases=True)
    assert not p.accepts_model("minimax-m4", aliases=False)


# ---------------------------------------------------------------------------
# 凭据落盘 / 刷新
# ---------------------------------------------------------------------------

def test_credentials_file_is_private(tmp_path):
    oauth.save_credentials(_creds())
    mode = oauth.credential_file().stat().st_mode & 0o777
    assert mode == 0o600, "凭据文件必须 0600"


def test_load_credentials_rejects_malformed(tmp_path):
    oauth.credential_file().write_text("{not json")
    assert oauth.load_credentials() is None
    oauth.credential_file().write_text(json.dumps({"access_token": ""}))
    assert oauth.load_credentials() is None


def test_access_token_returns_current_token_when_fresh():
    oauth.save_credentials(_creds())
    assert oauth.access_token() == "tok-abc"


def test_access_token_refreshes_when_expiring(monkeypatch):
    """快过期时用 refresh_token 换新，并落盘。"""
    oauth.save_credentials(_creds(expires_at=time.time() + 10))
    calls: list[dict] = []

    def fake_post(url, fields, *, timeout=20.0):
        calls.append({"url": url, "fields": fields})
        return {"status": "success", "access_token": "tok-new", "refresh_token": "ref-new",
                "expired_in": (time.time() + 7200) * 1000,
                "resource_url": "https://api.minimaxi.com"}

    monkeypatch.setattr(oauth, "_post_form", fake_post)
    assert oauth.access_token() == "tok-new"
    assert calls[0]["fields"]["grant_type"] == "refresh_token"
    assert calls[0]["fields"]["refresh_token"] == "ref-abc"
    assert oauth.load_credentials()["access_token"] == "tok-new"


def test_refresh_keeps_old_refresh_token_when_upstream_omits_it(monkeypatch):
    """上游不回新 refresh_token 时保留旧的，否则下一次刷新就没凭据了。"""
    oauth.save_credentials(_creds(expires_at=time.time() + 10))
    monkeypatch.setattr(oauth, "_post_form", lambda *a, **k: {
        "status": "success", "access_token": "tok-new",
        "expired_in": (time.time() + 7200) * 1000})
    oauth.access_token()
    assert oauth.load_credentials()["refresh_token"] == "ref-abc"


def test_refresh_without_refresh_token_points_to_login(monkeypatch):
    oauth.save_credentials(_creds(expires_at=time.time() + 10, refresh_token=""))
    with pytest.raises(oauth.MiniMaxCodeAuthError) as ei:
        oauth.access_token()
    assert "buddy login minimax-code" in str(ei.value)


def test_refresh_retries_on_server_error_then_succeeds(monkeypatch):
    """授权服务器 5xx / 抽风时退避重试，别一次抖动就把用户踢去重新登录。"""
    oauth.save_credentials(_creds(expires_at=time.time() + 10))
    calls: list[int] = []
    monkeypatch.setattr(oauth.time, "sleep", lambda _s: None)

    def fake_post(url, fields, *, timeout=20.0):
        calls.append(1)
        if len(calls) == 1:
            raise oauth.MiniMaxCodeHTTPError("boom HTTP 502", 502)
        return {"status": "success", "access_token": "tok-new", "refresh_token": "ref-new",
                "expired_in": (time.time() + 7200) * 1000}

    monkeypatch.setattr(oauth, "_post_form", fake_post)
    assert oauth.access_token() == "tok-new"
    assert len(calls) == 2, "第一次 5xx 之后应该重试"


def test_refresh_retries_on_network_error_then_succeeds(monkeypatch):
    """网络错误 / 超时同样重试。"""
    oauth.save_credentials(_creds(expires_at=time.time() + 10))
    calls: list[int] = []
    monkeypatch.setattr(oauth.time, "sleep", lambda _s: None)

    def fake_post(url, fields, *, timeout=20.0):
        calls.append(1)
        if len(calls) == 1:
            raise oauth.MiniMaxCodeAuthError("请求失败: timed out")
        return {"status": "success", "access_token": "tok-new", "refresh_token": "ref-new",
                "expired_in": (time.time() + 7200) * 1000}

    monkeypatch.setattr(oauth, "_post_form", fake_post)
    assert oauth.access_token() == "tok-new"
    assert len(calls) == 2


def test_refresh_does_not_retry_on_client_error(monkeypatch):
    """4xx 是凭据真的坏了，重试没意义，直接让用户重新登录（与 mmx-cli 一致）。"""
    oauth.save_credentials(_creds(expires_at=time.time() + 10))
    calls: list[int] = []
    monkeypatch.setattr(oauth.time, "sleep", lambda _s: None)

    def fake_post(url, fields, *, timeout=20.0):
        calls.append(1)
        raise oauth.MiniMaxCodeHTTPError("nope HTTP 401", 401)

    monkeypatch.setattr(oauth, "_post_form", fake_post)
    with pytest.raises(oauth.MiniMaxCodeAuthError) as ei:
        oauth.access_token()
    assert len(calls) == 1, "4xx 不该重试"
    assert "buddy login minimax-code" in str(ei.value)


def test_refresh_gives_up_after_attempts(monkeypatch):
    """一直 5xx 就重试满次数后抛，文案要带重新登录的提示。"""
    oauth.save_credentials(_creds(expires_at=time.time() + 10))
    calls: list[int] = []
    monkeypatch.setattr(oauth.time, "sleep", lambda _s: None)

    def fake_post(url, fields, *, timeout=20.0):
        calls.append(1)
        raise oauth.MiniMaxCodeHTTPError("boom HTTP 503", 503)

    monkeypatch.setattr(oauth, "_post_form", fake_post)
    with pytest.raises(oauth.MiniMaxCodeAuthError) as ei:
        oauth.access_token()
    assert len(calls) == oauth._REFRESH_ATTEMPTS
    assert "buddy login minimax-code" in str(ei.value)


def test_access_token_without_credentials_points_to_login():
    with pytest.raises(oauth.MiniMaxCodeAuthError) as ei:
        oauth.access_token()
    assert "buddy login minimax-code" in str(ei.value)


# ---------------------------------------------------------------------------
# 设备码登录
# ---------------------------------------------------------------------------

def test_start_device_login_returns_code_and_uri(monkeypatch):
    seen: dict = {}

    def fake_post(url, fields, *, timeout=20.0):
        seen.update({"url": url, "fields": fields})
        return {"base_resp": {"status_code": 0},
                "user_code": "PHFT-ET4T",
                "verification_uri": "https://platform.minimaxi.com/oauth-authorize?user_code=PHFT-ET4T",
                "expired_in": (time.time() + 900) * 1000, "interval": 3000}

    monkeypatch.setattr(oauth, "_post_form", fake_post)
    session = oauth.start_device_login()
    assert session["user_code"] == "PHFT-ET4T"
    assert session["verification_uri"].startswith("https://platform.minimaxi.com/")
    assert seen["url"] == f"{oauth.ACCOUNT_BASE}/oauth2/device/code"
    # scope 只够用订阅额度，不申请多余权限
    assert seen["fields"]["scope"] == "openid profile coding_plan"
    assert seen["fields"]["code_challenge_method"] == "S256"
    assert seen["fields"]["client_id"] == oauth.CLIENT_ID


def test_start_device_login_rejects_business_error(monkeypatch):
    monkeypatch.setattr(oauth, "_post_form", lambda *a, **k: {
        "base_resp": {"status_code": 1004, "status_msg": "bad client"}})
    with pytest.raises(oauth.MiniMaxCodeAuthError) as ei:
        oauth.start_device_login()
    assert "1004" in str(ei.value)


def test_poll_device_login_stores_token(monkeypatch):
    monkeypatch.setattr(oauth, "_post_form", lambda *a, **k: {
        "status": "success", "access_token": "tok-x", "refresh_token": "ref-x",
        "expired_in": (time.time() + 7200) * 1000,
        "resource_url": "https://api.minimaxi.com",
        "notification_message": "Current Plan: Build"})
    creds = oauth.poll_device_login({"user_code": "AAA", "verifier": "v",
                                     "deadline": time.time() + 60, "interval": 0.01,
                                     "account_base": oauth.ACCOUNT_BASE})
    assert creds["access_token"] == "tok-x"
    assert oauth.load_credentials()["resource_url"] == "https://api.minimaxi.com"


def test_poll_device_login_waits_through_pending(monkeypatch):
    replies = iter([
        {"status": "pending"},
        {"status": "pending"},
        {"status": "success", "access_token": "tok-x", "refresh_token": "ref-x",
         "expired_in": (time.time() + 7200) * 1000},
    ])
    monkeypatch.setattr(oauth, "_post_form", lambda *a, **k: next(replies))
    creds = oauth.poll_device_login({"user_code": "AAA", "verifier": "v",
                                     "deadline": time.time() + 60, "interval": 0.01,
                                     "account_base": oauth.ACCOUNT_BASE})
    assert creds["access_token"] == "tok-x"


def test_poll_device_login_raises_on_rejection(monkeypatch):
    monkeypatch.setattr(oauth, "_post_form", lambda *a, **k: {"status": "expired"})
    with pytest.raises(oauth.MiniMaxCodeAuthError) as ei:
        oauth.poll_device_login({"user_code": "AAA", "verifier": "v",
                                 "deadline": time.time() + 60, "interval": 0.01,
                                 "account_base": oauth.ACCOUNT_BASE})
    assert "expired" in str(ei.value)


def test_poll_device_login_gives_up_after_deadline(monkeypatch):
    monkeypatch.setattr(oauth, "_post_form", lambda *a, **k: {"status": "pending"})
    with pytest.raises(oauth.MiniMaxCodeAuthError) as ei:
        oauth.poll_device_login({"user_code": "AAA", "verifier": "v",
                                 "deadline": time.time() - 1, "interval": 0.01,
                                 "account_base": oauth.ACCOUNT_BASE})
    assert "过期" in str(ei.value)


# ---------------------------------------------------------------------------
# 额度
# ---------------------------------------------------------------------------

def test_quota_reports_percent_windows_without_fake_total(monkeypatch):
    """额度与 minimax 通道同构：只给百分比，不编 total。"""
    oauth.save_credentials(_creds())
    monkeypatch.setattr(
        "buddy_proxy.providers.minimax_code.fetch_remains",
        lambda base, token: _REMAINS_PAYLOAD)
    items = MiniMaxCodeProvider().quota()["items"]
    assert [i["label"] for i in items] == ["5 小时窗口", "周窗口"]
    assert items[0]["percent"] == 1.0     # 上游给剩余 99% → 本仓库约定是已用
    assert items[1]["percent"] == 42.0
    assert all(i["unit"] == "percent" for i in items)
    assert all(i["total"] is None for i in items)


def test_quota_never_sets_expire_ts(monkeypatch):
    """窗口重置不是权益到期：填 expire_ts 会让到期横幅误报。"""
    oauth.save_credentials(_creds())
    monkeypatch.setattr(
        "buddy_proxy.providers.minimax_code.fetch_remains",
        lambda base, token: _REMAINS_PAYLOAD)
    assert all(i.get("expire_ts") is None for i in MiniMaxCodeProvider().quota()["items"])


def test_quota_requires_login():
    with pytest.raises(RuntimeError) as ei:
        MiniMaxCodeProvider().quota()
    assert "buddy login minimax-code" in str(ei.value)


def test_fetch_remains_uses_bearer_and_coding_plan_path(monkeypatch):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("authorization")
        seen["x_api_key"] = request.headers.get("x-api-key")
        return httpx.Response(200, json=_REMAINS_PAYLOAD)

    real_client = httpx.Client
    monkeypatch.setattr(
        "buddy_proxy.core.net.provider_client",
        lambda provider, **kw: real_client(transport=httpx.MockTransport(handler)))
    payload = fetch_remains("https://api.minimaxi.com", "tok-abc")
    assert payload["model_remains"][0]["current_weekly_remaining_percent"] == 58
    assert seen["path"] == "/v1/coding_plan/remains"
    assert seen["auth"] == "Bearer tok-abc"
    assert seen["x_api_key"] is None


def test_fetch_remains_401_points_to_login(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "expired"}})

    real_client = httpx.Client
    monkeypatch.setattr(
        "buddy_proxy.core.net.provider_client",
        lambda provider, **kw: real_client(transport=httpx.MockTransport(handler)))
    with pytest.raises(RuntimeError) as ei:
        fetch_remains("https://api.minimaxi.com", "tok-abc")
    assert "buddy login minimax-code" in str(ei.value)


# ---------------------------------------------------------------------------
# 接线
# ---------------------------------------------------------------------------

def test_channel_is_registered_with_enable_hint():
    from buddy_proxy.core.settings import KNOWN_PROVIDER_IDS, PROVIDER_ENABLE_HINTS
    assert "minimax-code" in KNOWN_PROVIDER_IDS
    assert "minimax-code" in PROVIDER_ENABLE_HINTS
    assert "--minimax-code" in PROVIDER_ENABLE_HINTS["minimax-code"]


def test_login_dispatch_knows_the_channel():
    from buddy_proxy.auth.login import _DISPATCH, KNOWN_PROVIDERS
    assert "minimax-code" in _DISPATCH
    assert "minimax-code" in KNOWN_PROVIDERS


def test_generic_relay_cannot_take_the_builtin_id():
    from buddy_proxy.providers.generic_relay import _parse_relay
    with pytest.raises(Exception):
        _parse_relay({"id": "minimax-code", "name": "x", "base_url": "https://x.test/v1",
                      "api": "openai-chat", "auth": "bearer", "models": []})


def test_health_reports_base_and_plan():
    p = _provider(lambda r: httpx.Response(200, json={}))
    health = p.health()
    assert health["configured"] is True
    assert health["base_url"] == "https://api.minimaxi.com"
    assert health["plan"] == "Current Plan: Build"
