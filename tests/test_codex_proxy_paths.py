"""codex 的额度查询与 token 刷新必须走 core_net 的按通道代理。

回归背景（2026-12-12 实测）：``provider_proxy.codex = "auto"`` 时转发路径走
``core_net``（探到本地 7890 就用它）一切正常，但额度查询用裸 ``httpx.get``、
token 刷新用裸 ``urllib.request.urlopen``——两者都只认环境代理，于是直连
chatgpt.com 失败：面板显示「暂无账号额度数据」（看起来像整条通道不可用），
access_token 到期那天刷新还会连不上，通道直接失效。
"""
from __future__ import annotations

import json
import urllib.request

import pytest

from buddy_proxy.codex import oauth, provider as codex_provider
from buddy_proxy.core import net as core_net


# ── 额度查询 ────────────────────────────────────────────────────────


class _FakeResponse:
    status_code = 200

    def __init__(self, payload: dict):
        self._payload = payload

    def json(self) -> dict:
        return self._payload


def test_quota_fetch_uses_provider_proxy(monkeypatch):
    """额度查询要带上 core_net 解析出的代理参数，而不是裸直连。"""
    seen: dict = {}

    def _fake_get(url, **kwargs):
        seen["url"] = url
        seen["kwargs"] = kwargs
        return _FakeResponse({"rate_limit": {}})

    monkeypatch.setattr(codex_provider.httpx, "get", _fake_get)
    monkeypatch.setattr(
        codex_provider, "ensure_account_token",
        lambda account_id: ("tok", {"base_url": "", "chatgpt_account_id": "acct"}),
    )
    monkeypatch.setattr(codex_provider, "parse_usage", lambda payload: {"items": []})
    monkeypatch.setattr(core_net, "provider_proxy", lambda provider: "http://127.0.0.1:7899")

    out = codex_provider.CodexProvider()._fetch_usage("acct-1")

    assert out == {"items": []}
    assert seen["url"].endswith("/wham/usage")
    assert seen["kwargs"]["proxy"] == "http://127.0.0.1:7899"
    # 显式钉死 trust_env：否则 httpx 会把环境代理叠加在显式 proxy 之上。
    assert seen["kwargs"]["trust_env"] is False


def test_quota_fetch_direct_when_no_proxy(monkeypatch):
    """没配代理时仍然直连（不回归成「必须配代理才能查额度」）。"""
    seen: dict = {}

    def _fake_get(url, **kwargs):
        seen["kwargs"] = kwargs
        return _FakeResponse({})

    monkeypatch.setattr(codex_provider.httpx, "get", _fake_get)
    monkeypatch.setattr(
        codex_provider, "ensure_account_token",
        lambda account_id: ("tok", {"base_url": "", "chatgpt_account_id": "acct"}),
    )
    monkeypatch.setattr(codex_provider, "parse_usage", lambda payload: {"items": []})
    monkeypatch.setattr(core_net, "provider_proxy", lambda provider: "")

    codex_provider.CodexProvider()._fetch_usage("acct-1")

    assert "proxy" not in seen["kwargs"] or not seen["kwargs"]["proxy"]
    assert seen["kwargs"]["trust_env"] is False


# ── token 刷新 / 登录换码 ──────────────────────────────────────────


class _FakeHTTPResponse:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode()

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_post_form_goes_through_provider_urlopen(monkeypatch):
    """token 端点请求必须经 core_net.provider_urlopen，且通道名是 codex。"""
    seen: dict = {}

    def _fake_urlopen(provider, request, timeout=None):
        seen["provider"] = provider
        seen["url"] = request.full_url
        seen["timeout"] = timeout
        return _FakeHTTPResponse({"access_token": "new-token"})

    monkeypatch.setattr(oauth.core_net, "provider_urlopen", _fake_urlopen)
    # 裸 urlopen 一旦被调用就失败：这条路径不允许再退回去。
    monkeypatch.setattr(
        oauth.urllib.request, "urlopen",
        lambda *a, **kw: pytest.fail("token 刷新不能走裸 urllib.request.urlopen"),
    )

    parsed = oauth._post_form({"grant_type": "refresh_token"}, timeout=12.0)

    assert parsed == {"access_token": "new-token"}
    assert seen["provider"] == "codex"
    assert seen["url"] == oauth.TOKEN_URL
    assert seen["timeout"] == 12.0


def test_post_form_still_maps_http_error(monkeypatch):
    """换成 provider_urlopen 后，OpenAI 的 JSON 错误仍要拼进异常。"""
    import urllib.error

    class _Err(urllib.error.HTTPError):
        def __init__(self):
            super().__init__(oauth.TOKEN_URL, 400, "Bad Request", {}, None)

        def read(self):  # noqa: D102 - HTTPError 风格
            return json.dumps({"error": "invalid_grant",
                               "error_description": "refresh token 作废"}).encode()

    def _raise(provider, request, timeout=None):
        raise _Err()

    monkeypatch.setattr(oauth.core_net, "provider_urlopen", _raise)

    with pytest.raises(oauth.OAuthError) as exc:
        oauth._post_form({"grant_type": "refresh_token"}, timeout=5.0)
    assert "400" in str(exc.value)
    assert "refresh token 作废" in str(exc.value)


def test_provider_urlopen_rejects_socks(monkeypatch):
    """urllib 路径不支持 SOCKS：必须明确报错，不能静默直连。"""
    monkeypatch.setattr(core_net, "provider_proxy", lambda provider: "socks5://127.0.0.1:1080")
    req = urllib.request.Request(oauth.TOKEN_URL, data=b"x", method="POST")
    with pytest.raises(urllib.error.URLError):
        core_net.provider_urlopen("codex", req, timeout=1.0)
