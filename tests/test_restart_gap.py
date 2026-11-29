"""重启断连（kimi-code-cli fetch failed）的两条根因与修复契约。

2026-11-29 排查实录：用户反馈每次 `buddy restart` 时 kimi code cli 正在跑的
请求报 ``Error: [provider.connection_error] fetch failed``。日志与实验定位出
**两条**叠加的根因，都不是 cli 的问题：

1. **端口空窗 ~12s**：旧实现 ``uvicorn.run(app, host, port)`` 放在 ``main()``
   尾部——要等全部 provider import/初始化完才 bind。restart 的 stop→start
   之间，客户端新请求全部 ECONNREFUSED（cli 无重试，直接 fetch failed）。
   修复：provider 初始化**之前**预 bind 端口，连接堆在内核 backlog，
   ``uvicorn.Server(config).run(sockets=[...])``（uvicorn 官方入口，gunicorn
   worker 同款）接手。空窗从 ~12s 压到 ~1s（进程拉起即 accept）。
2. **10s kill -9 掐断在飞流**：``cmd_stop`` 只等 10s 就强杀；uvicorn 默认对
   SIGTERM 是无限期 graceful（实验：SIGTERM 后端口立刻关、已有连接继续服务
   到流完）。也就是说旧代码每次 restart 都在 10s 处硬掐长流。修复：
   ``timeout_graceful_shutdown=30``（上限明确）+ ``cmd_stop`` 等待对齐 45s。

本测试锁三个不变量，防止回归：
- ``__main__.py`` 预 bind 必须发生在 provider 初始化之前（位置错了等于没做）；
- ``Server(config).run(sockets=...)`` 而非 ``uvicorn.run(...)``（后者会重新
  bind，预 bind 白做）；
- ``cmd_stop`` 的等待窗口 > graceful 上限（否则又回到硬掐）。
"""

from __future__ import annotations

import pathlib
import re

REPO = pathlib.Path(__file__).resolve().parents[1]
MAIN_PY = REPO / "src" / "buddy_proxy" / "__main__.py"
PROXY_SH = REPO / "proxy.sh"


def test_prebind_happens_before_provider_init():
    """预 bind 必须在 provider 初始化之前，否则空窗没被收窄。"""
    text = MAIN_PY.read_text(encoding="utf-8")
    prebind = text.find("server_sock.bind((args.host, args.port))")
    providers = text.find("providers: dict[str, BaseProvider] = {}")
    assert prebind > 0, "__main__.py 找不到预 bind 语句"
    assert providers > 0, "__main__.py 找不到 provider 初始化"
    assert prebind < providers, (
        f"预 bind（offset {prebind}）必须早于 provider 初始化（offset {providers}）——"
        "放后面的话 import 重活期间端口仍是空窗，等于没修"
    )
    # 预 bind 的 socket 要真的交给 uvicorn（而不是 bind 完丢掉）
    assert re.search(r"run\(\s*sockets=\[server_sock\]", text) or \
        re.search(r"sockets=\[server_sock\] if server_sock", text), \
        "预 bind 的 socket 必须传给 Server.run(sockets=...)"


def test_server_run_with_sockets_not_uvicorn_run():
    """必须走 ``uvicorn.Server(config).run(sockets=...)``。

    ``uvicorn.run(app, host, port)`` 会自己 bind——预 bind 的 socket 被丢在
    一边（或撞 errno 48），修复失效。
    """
    text = MAIN_PY.read_text(encoding="utf-8")
    assert "uvicorn.Server(config).run(" in text, (
        "必须用 uvicorn.Server(config).run(sockets=...) 接住预 bind 的 socket"
    )
    # 旧的裸 uvicorn.run 调用不允许再出现（注释里的字样要排除）
    body = re.sub(r"#.*", "", text)
    assert not re.search(r"(?<!#\s)uvicorn\.run\(", body.replace("uvicorn.Server", "")), \
        "不允许残留 uvicorn.run(app, host, port)——它会绕过预 bind 重新 bind"


def test_graceful_shutdown_configured():
    """``timeout_graceful_shutdown=30`` 必须显式配置。"""
    text = MAIN_PY.read_text(encoding="utf-8")
    m = re.search(r"timeout_graceful_shutdown\s*=\s*(\d+)", text)
    assert m, "uvicorn.Config 里必须显式设置 timeout_graceful_shutdown"
    assert int(m.group(1)) >= 30, (
        "graceful 上限至少 30s：kimi cli 长会话流常见 1~3 分钟，"
        "uvicorn 默认的无限期等待配合 cmd_stop 的窗口才有意义"
    )


def test_cmd_stop_waits_longer_than_graceful():
    """``cmd_stop`` 等待窗口必须 > graceful 上限，否则到点硬掐在飞流。"""
    main_text = MAIN_PY.read_text(encoding="utf-8")
    graceful = int(re.search(r"timeout_graceful_shutdown\s*=\s*(\d+)", main_text).group(1))
    sh_text = PROXY_SH.read_text(encoding="utf-8")
    m = re.search(r"for _ in \$\(seq 1 (\d+)\); do", sh_text)
    assert m, "cmd_stop 的等待循环写法变了（找不到 seq 1 N）"
    stop_wait = int(m.group(1))
    assert stop_wait >= graceful + 10, (
        f"cmd_stop 等待 {stop_wait}s 必须 ≥ graceful {graceful}s + 10s 余量，"
        "否则 graceful 还没排完就被 kill -9——回到旧 bug"
    )
