"""PAT 出站请求统一走**直连**，不吃环境里的 HTTP(S)_PROXY。

为什么需要这个（2026-11-24 实测）：本机 ``urllib.request.getproxies()`` 返回
``http/https/socks -> 127.0.0.1:7890``（Clash 一类本地代理）。而
``urllib.request.urlopen`` **默认就会读这些变量**并把请求交给代理。

表现很有欺骗性：``socket``/TLS 直连 0.12s 通、``curl`` 也通，但 urllib 的请求
一律 30s 超时——因为代理连上了却转发不过去。额度页因此一直显示「PAT 额度
网关不可达」，看起来像上游挂了，实际是本地代理挡的。

为什么是「一律直连」而不是「加例外域名」：PAT 的三个上游
（``copilot-cn.bytedance.net``、``trae-api-cn.mchost.guru``、``api.trae.ai``）
都不需要代理就能访问；反过来，让它们走代理只会引入一个额外的失败点和一层
不确定性。代理是给人浏览外网用的，不该插在服务到上游的这条链路里。

## 两个逃生口

代价：如果哪天真的需要代理才能访问上游，直连会让 PAT 全链路不可用，而报错
是「网络不可达」——第一反应会去查上游。所以留了两个口，优先级高 → 低：

1. ``TRAE_PAT_PROXY=http://host:port`` —— **只给 PAT 用**的代理，不碰其它通道。
   2026-12-04 加的：家里的 macmini 连不到字节内网（``cloud.bytedance.net`` /
   ``ide.byted.org`` / ``copilot-cn.bytedance.net`` 都是 10.8.x.x），但公司里的
   MacBook 能连。于是 MacBook 起一个 HTTP CONNECT 代理，``mtun push`` 经
   ssh -R 推到 macmini 的 ``127.0.0.1:28080``，macmini 的 ``.env`` 写
   ``TRAE_PAT_PROXY=http://127.0.0.1:28080``。
   为什么不复用 ``BUDDY_PAT_USE_PROXY``：那个口走的是**环境代理**，而 macmini
   的 shell 里 ``https_proxy`` 已经指向 Clash 的 7890（翻墙用），内网域名在
   Clash 规则里是 DIRECT——等于没走代理。而且 ``.env`` 不覆盖已有环境变量，
   想在 ``.env`` 里改 ``HTTPS_PROXY`` 也改不动。
2. ``BUDDY_PAT_USE_PROXY=1`` —— 恢复走环境代理（与仓库里其它开关的命名风格
   一致）。适合「本机只有一个代理、且它确实能到上游」的场景。
3. 都没设 —— 直连。
"""

from __future__ import annotations

import os
import urllib.request

#: 不走任何代理的 opener。``ProxyHandler({})`` 是「代理表为空」，不是「禁用
#: 代理机制」——urllib 见到它就是直连。
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

#: 逃生口的环境变量名。设成非空且非 ``0`` 时恢复走环境代理。
PROXY_ENV = "BUDDY_PAT_USE_PROXY"

#: PAT 专用代理地址。非空时 PAT 的出站一律经它，优先于 ``BUDDY_PAT_USE_PROXY``。
PROXY_URL_ENV = "TRAE_PAT_PROXY"

#: ``{代理地址: opener}`` 缓存。opener 构造很便宜，但每个请求都 build 一个
#: ``ProxyHandler`` 没必要；按地址缓存，改了地址自然换新 opener。
_PROXY_OPENERS: dict[str, urllib.request.OpenerDirector] = {}


def _env_wants_proxy() -> bool:
    """读开关。每次调用都读环境是有意的——用户在管理页/重启时改的 var 立刻生效，
    不必等进程重建 opener（这个函数很便宜，一次 os.environ.get）。"""
    value = os.environ.get(PROXY_ENV, "").strip().lower()
    return value not in ("", "0", "false", "no")


def proxy_url() -> str:
    """PAT 专用代理地址；没配或显式关闭 → ``""``。

    ``direct`` / ``off`` 这类值视为「关掉专用代理、回到下一级判断」，方便在
    不删行的情况下临时停用。
    """
    value = os.environ.get(PROXY_URL_ENV, "").strip()
    return "" if value.lower() in ("", "direct", "off", "0", "false", "no") else value


def _proxy_opener(url: str) -> urllib.request.OpenerDirector:
    """按地址取（或建）一个经该代理的 opener。

    ``ProxyHandler({"http": url, "https": url})``：显式给两种 scheme，不读环境
    里的其它变量（``ftp_proxy`` 之类）。地址缺 scheme 时 urllib 会当成 ``http``，
    和 ``core.net.normalize_proxy_url`` 对裸 ``host:port`` 的处理一致。
    """
    opener = _PROXY_OPENERS.get(url)
    if opener is None:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": url, "https": url})
        )
        _PROXY_OPENERS[url] = opener
    return opener


def open_public(request: urllib.request.Request, timeout: float):
    """个人账号公网接口始终直连，不继承 PAT 的内网专用代理。"""
    return _DIRECT_OPENER.open(request, timeout=timeout)


def open_direct(request: urllib.request.Request, timeout: float):
    """取代 ``urllib.request.urlopen``，语义相同但默认不经代理。

    单列成函数是为了让测试可以 monkeypatch 本模块的这个名字换假响应，不必去
    动全局的 urllib（本仓已有测试在 monkeypatch ``urlopen``，那是更粗的做法）。

    名字里的 ``direct`` 是历史包袱：现在它可能经 ``TRAE_PAT_PROXY`` 走代理。
    没改名是因为 6 个调用点和几十个测试都认这个名字，改了收益为零。
    """
    url = proxy_url()
    if url:
        return _proxy_opener(url).open(request, timeout=timeout)
    if _env_wants_proxy():
        # 逃生口：回到默认的 urlopen（读 HTTP(S)_PROXY）。
        return urllib.request.urlopen(request, timeout=timeout)
    return _DIRECT_OPENER.open(request, timeout=timeout)
