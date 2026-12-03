"""``trae/pat/net.py`` 的代理选择：``TRAE_PAT_PROXY`` > ``BUDDY_PAT_USE_PROXY`` > 直连。

背景（2026-12-04）：家里的 macmini 连不到字节内网，PAT 的 token 刷新一律
``URLError``。修法是 MacBook 起一个 HTTP CONNECT 代理、``mtun push`` 推到
macmini 的 ``127.0.0.1:28080``，``.env`` 写 ``TRAE_PAT_PROXY``。

为什么不能复用 ``BUDDY_PAT_USE_PROXY``：那个口走环境代理，而 macmini 的 shell
里 ``https_proxy`` 已经指向 Clash 的 7890（翻墙用），内网域名在 Clash 规则里是
DIRECT。且 ``.env`` 不覆盖已有环境变量，改 ``HTTPS_PROXY`` 也改不动。

这些测试锁三件事：
1. 配了 ``TRAE_PAT_PROXY`` 就经它，**不管**环境代理是什么；
2. 没配时行为和以前完全一样（直连 / 逃生口）；
3. 流式那条路（httpx）和 urllib 那条路选同一个代理——否则主路径（流式）还是
   直连，改了等于没改。
"""

from __future__ import annotations

import io
import json
import urllib.request
from contextlib import contextmanager

import pytest

from buddy_proxy.trae import benefits_api
from buddy_proxy.trae.pat import net


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """每条测试从干净状态开始：两个开关都清掉，opener 缓存清空。"""
    monkeypatch.delenv(net.PROXY_ENV, raising=False)
    monkeypatch.delenv(net.PROXY_URL_ENV, raising=False)
    monkeypatch.setattr(net, "_PROXY_OPENERS", {})
    yield


# ---- proxy_url() ------------------------------------------------------------


def test_proxy_url_empty_when_unset():
    assert net.proxy_url() == ""


@pytest.mark.parametrize("value", ["direct", "off", "0", "false", "no", "  "])
def test_proxy_url_treats_off_words_as_empty(monkeypatch, value):
    """``direct`` / ``off`` 这类值 = 关掉专用代理，回到下一级判断。

    留这个口是为了不删行也能临时停用（注释掉再放开容易漏）。
    """
    monkeypatch.setenv(net.PROXY_URL_ENV, value)
    assert net.proxy_url() == ""


def test_proxy_url_strips_whitespace(monkeypatch):
    monkeypatch.setenv(net.PROXY_URL_ENV, "  http://127.0.0.1:28080\n")
    assert net.proxy_url() == "http://127.0.0.1:28080"


# ---- open_direct()：urllib 这条路 ---------------------------------------------


def _spy_openers(monkeypatch) -> list[str]:
    """把三个 opener 的 open 都换成记录器，返回调用轨迹。"""
    seen: list[str] = []

    class _FakeOpener:
        def __init__(self, tag: str) -> None:
            self.tag = tag

        def open(self, request, timeout=None):
            seen.append(self.tag)
            return f"{self.tag}-RESP"

    monkeypatch.setattr(net, "_DIRECT_OPENER", _FakeOpener("direct"))
    monkeypatch.setattr(
        net, "_proxy_opener", lambda url: _FakeOpener(f"proxy:{url}")
    )
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda r, timeout=None: seen.append("env") or "env-RESP"
    )
    return seen


def test_open_direct_goes_through_pat_proxy_when_set(monkeypatch):
    """配了 ``TRAE_PAT_PROXY`` → 经它，timeout 原样传下去。"""
    seen = _spy_openers(monkeypatch)
    monkeypatch.setenv(net.PROXY_URL_ENV, "http://127.0.0.1:28080")
    req = urllib.request.Request("https://example.invalid/")

    assert net.open_direct(req, timeout=7) == "proxy:http://127.0.0.1:28080-RESP"
    assert seen == ["proxy:http://127.0.0.1:28080"]


def test_pat_proxy_wins_over_env_escape_hatch(monkeypatch):
    """两个都设时 ``TRAE_PAT_PROXY`` 优先。

    这是 macmini 的真实场景：shell 里 ``BUDDY_PAT_USE_PROXY`` 可能被别的实验
    打开了，但我们要的是走 28080 那个内网代理，不是 Clash。
    """
    seen = _spy_openers(monkeypatch)
    monkeypatch.setenv(net.PROXY_ENV, "1")
    monkeypatch.setenv(net.PROXY_URL_ENV, "http://127.0.0.1:28080")

    net.open_direct(urllib.request.Request("https://example.invalid/"), timeout=1)
    assert seen == ["proxy:http://127.0.0.1:28080"], "专用代理必须压过环境代理逃生口"


def test_open_direct_still_direct_by_default(monkeypatch):
    """没配任何开关 → 直连 opener。改之前的行为，不能变。"""
    seen = _spy_openers(monkeypatch)
    req = urllib.request.Request("https://example.invalid/")

    assert net.open_direct(req, timeout=3) == "direct-RESP"
    assert seen == ["direct"]


def test_open_direct_env_escape_hatch_still_works(monkeypatch):
    """只设 ``BUDDY_PAT_USE_PROXY`` → 回到读环境代理的 urlopen。"""
    seen = _spy_openers(monkeypatch)
    monkeypatch.setenv(net.PROXY_ENV, "1")

    assert net.open_direct(urllib.request.Request("https://example.invalid/"), timeout=1) == "env-RESP"
    assert seen == ["env"]


def test_open_direct_reads_env_every_call(monkeypatch):
    """每次调用都重读环境——改完立刻生效，不用重启进程。

    和 ``core_net`` 的 urllib 路径同一个约定（见 test_core_net_direct）。
    """
    seen = _spy_openers(monkeypatch)
    req = urllib.request.Request("https://example.invalid/")

    net.open_direct(req, timeout=1)
    monkeypatch.setenv(net.PROXY_URL_ENV, "http://127.0.0.1:1")
    net.open_direct(req, timeout=1)
    monkeypatch.setenv(net.PROXY_URL_ENV, "http://127.0.0.1:2")
    net.open_direct(req, timeout=1)
    assert seen == ["direct", "proxy:http://127.0.0.1:1", "proxy:http://127.0.0.1:2"]


def test_personal_benefits_ignore_pat_proxy(monkeypatch):
    """个人账号的公网接口不能被 PAT 内网代理劫持（曾致全账号查询失败）。"""
    seen = _spy_openers(monkeypatch)
    monkeypatch.setenv(net.PROXY_URL_ENV, "http://127.0.0.1:28080")
    monkeypatch.setenv(net.PROXY_ENV, "1")
    @contextmanager
    def response():
        yield io.BytesIO(b'{"code": 0}')

    def public_open(request, timeout):
        seen.append("direct")
        return response()

    monkeypatch.setattr(net._DIRECT_OPENER, "open", public_open)
    for call in (benefits_api.fetch_checkin_status,
                 benefits_api.fetch_ent_usage,
                 benefits_api.fetch_usage_logs):
        call(token="not-a-secret", account_id="test", region="cn")
    assert seen == ["direct"] * 3
    assert net.open_direct(urllib.request.Request("https://example.invalid/"), timeout=1) \
        == "proxy:http://127.0.0.1:28080-RESP"


# ---- _proxy_opener()：真实构造，不 mock ---------------------------------------


def test_proxy_opener_installs_proxy_handler_for_both_schemes():
    """真实 build 一个 opener，确认 http/https 两个 scheme 都指向该地址。

    不 mock 是因为这里要验的就是 ``ProxyHandler`` 的参数形状——给错 scheme
    的话 urllib 会静默直连，测试全绿但线上不通。
    """
    opener = net._proxy_opener("http://127.0.0.1:28080")
    handlers = [h for h in opener.handlers if isinstance(h, urllib.request.ProxyHandler)]
    assert len(handlers) == 1, "opener 里必须恰好有一个 ProxyHandler"
    proxies = handlers[0].proxies
    assert proxies.get("http") == "http://127.0.0.1:28080"
    assert proxies.get("https") == "http://127.0.0.1:28080"


def test_proxy_opener_does_not_leak_env_proxies(monkeypatch):
    """专用代理的 opener **不**读环境里的其它代理变量。

    如果用 ``ProxyHandler()`` 无参构造，它会读 ``getproxies()``——那正是
    ``net.py`` 开头要避开的坑。这里设一个环境代理，确认它没被混进来。
    """
    monkeypatch.setenv("ftp_proxy", "http://127.0.0.1:9")
    opener = net._proxy_opener("http://127.0.0.1:28080")
    handler = next(h for h in opener.handlers if isinstance(h, urllib.request.ProxyHandler))
    assert "ftp" not in handler.proxies


def test_proxy_opener_cached_per_url():
    """同一地址复用 opener，不同地址各建各的。"""
    a1 = net._proxy_opener("http://127.0.0.1:1")
    a2 = net._proxy_opener("http://127.0.0.1:1")
    b = net._proxy_opener("http://127.0.0.1:2")
    assert a1 is a2
    assert a1 is not b


# ---- httpx 这条路（流式）------------------------------------------------------


def test_httpx_client_follows_pat_proxy(monkeypatch):
    """流式请求的 ``httpx.Client`` 必须和 urllib 路径选同一个代理。

    这是最容易漏的地方：``open_direct`` 改了但 ``httpx.Client(timeout=...)``
    没改的话，主路径（流式）还是直连——urllib 只覆盖 token 刷新和额度查询，
    改完看起来「额度页能刷了」但聊天照样不通。
    """
    import inspect

    from buddy_proxy.trae.pat import chat

    src = inspect.getsource(chat._stream_profile_events)
    # 不真的发请求（那要打上游），只验调用点把 proxy 和 trust_env 都显式传了
    assert "proxy=pat_proxy or None" in src
    assert "trust_env=not pat_proxy and net._env_wants_proxy()" in src


def test_httpx_client_kwargs_logic():
    """把调用点那两个表达式单独验一遍，避免上面那条只是字符串匹配。"""
    for pat_proxy, env_wants, want_proxy, want_trust in [
        ("http://127.0.0.1:28080", True, "http://127.0.0.1:28080", False),
        ("http://127.0.0.1:28080", False, "http://127.0.0.1:28080", False),
        ("", True, None, True),
        ("", False, None, False),
    ]:
        assert (pat_proxy or None, not pat_proxy and env_wants) == (want_proxy, want_trust)
