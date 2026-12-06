"""``auto`` 代理探测：本地端口会变，写死一个地址必然过期。

## 这些断言防的是什么退化

2026-12-06：用户 `.env` 写死 ``AISTUDIO_PROXY=http://127.0.0.1:7890``，
而「饿饭加速器」当时跑在 TUN 模式（**没有任何本地端口**）或干脆未连接。
结果每个 aistudio 请求都打到死端口，换档层当网络故障连续 3 次，升到
**1 小时**冷却，用户看到「候选上游全部不可用：处于冷却」。

所以这里钉三件事：

1. ``auto`` 能被识别、能探测到真在监听的端口；
2. 探测不到时**退化为直连**而不是报错（TUN 模式就是这条路）；
3. 结果有 TTL 缓存——VPN 掉线时不能每个请求都扫一遍端口。
"""

from __future__ import annotations

import socket

import pytest

from buddy_proxy.core import net


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(net, "_PROVIDER_PROXY_CACHE", None)
    monkeypatch.setattr(net, "_PROBE_CACHE", None)
    monkeypatch.delenv("AISTUDIO_PROXY_PORTS", raising=False)
    yield
    monkeypatch.setattr(net, "_PROBE_CACHE", None)


def _patch_socket(monkeypatch, listening: set[int]):
    """把 ``net.socket.socket`` 换成假的，记录探测过的端口顺序。"""
    calls: list[int] = []

    class _FakeSocket:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def settimeout(self, _):
            return None

        def connect_ex(self, addr):
            calls.append(addr[1])
            return 0 if addr[1] in listening else 111

    monkeypatch.setattr(net.socket, "socket", lambda *_a, **_kw: _FakeSocket())
    return calls


# ---- 归一化 ---------------------------------------------------------------

@pytest.mark.parametrize("raw", ["auto", "AUTO", "probe", " auto "])
def test_normalize_recognizes_auto(raw):
    assert net.normalize_proxy_url(raw) == "auto"


def test_normalize_leaves_urls_alone():
    assert net.normalize_proxy_url("127.0.0.1:7890") == "http://127.0.0.1:7890"


# ---- 探测 -----------------------------------------------------------------

def test_probe_returns_first_listening_port(monkeypatch):
    _patch_socket(monkeypatch, {7897, 1080})
    assert net.probe_local_proxy() == "http://127.0.0.1:7897"


def test_probe_returns_empty_when_nothing_listens(monkeypatch):
    _patch_socket(monkeypatch, set())
    assert net.probe_local_proxy() == ""


def test_probe_result_is_cached_within_ttl(monkeypatch):
    calls = _patch_socket(monkeypatch, {7890})
    assert net.probe_local_proxy() == "http://127.0.0.1:7890"
    first = len(calls)
    assert net.probe_local_proxy() == "http://127.0.0.1:7890"
    assert len(calls) == first, "5 秒内第二次探测必须走缓存，不能重新扫端口"


def test_probe_empty_result_is_also_cached(monkeypatch):
    calls = _patch_socket(monkeypatch, set())
    assert net.probe_local_proxy() == ""
    first = len(calls)
    assert net.probe_local_proxy() == ""
    assert len(calls) == first, "「没探到」也要缓存，否则掉线时每个请求都扫一遍"


def test_probe_ports_override_via_env(monkeypatch):
    monkeypatch.setenv("AISTUDIO_PROXY_PORTS", "1080, 9999")
    _patch_socket(monkeypatch, {1080})
    assert net.probe_local_proxy() == "http://127.0.0.1:1080"


# ---- resolve_proxy_kwargs -------------------------------------------------

def test_resolve_auto_with_listening_port_sets_proxy(monkeypatch):
    _patch_socket(monkeypatch, {7890})
    kwargs = net.resolve_proxy_kwargs("auto")
    assert kwargs["proxy"] == "http://127.0.0.1:7890"
    assert kwargs["trust_env"] is False


def test_resolve_auto_without_port_falls_back_to_direct(monkeypatch):
    _patch_socket(monkeypatch, set())
    kwargs = net.resolve_proxy_kwargs("auto")
    assert "proxy" not in kwargs
    assert kwargs["trust_env"] is False, "TUN 模式没有本地端口，直连才是对的"


def test_resolve_env_uses_trust_env():
    assert net.resolve_proxy_kwargs("env") == {"trust_env": True}


def test_resolve_url_pins_proxy():
    kwargs = net.resolve_proxy_kwargs("http://127.0.0.1:7897")
    assert kwargs["proxy"] == "http://127.0.0.1:7897"
    assert kwargs["trust_env"] is False


# ---- 与 provider_client_kwargs 的接线 -------------------------------------

def test_provider_client_kwargs_honors_auto_from_settings(tmp_path, monkeypatch):
    settings = tmp_path / "settings.json"
    settings.write_text('{"provider_proxy": {"aistudio": "auto"}}', encoding="utf-8")
    monkeypatch.setenv("BUDDY_PROXY_SETTINGS", str(settings))
    monkeypatch.setattr(net, "_PROVIDER_PROXY_CACHE", None)
    _patch_socket(monkeypatch, {7897})
    kwargs = net.provider_client_kwargs("aistudio")
    assert kwargs["proxy"] == "http://127.0.0.1:7897"
