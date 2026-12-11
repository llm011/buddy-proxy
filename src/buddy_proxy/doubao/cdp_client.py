"""豆包工作 CDP 客户端 —— 直连本地 DoubaoWork.app 的内置 Chromium。

与 ``BrowserClient``（Playwright，自己开 Chromium 连 doubao.com）不同，
本客户端**复用豆包工作 App 自带的 Helper（Chromium 147）**：

1. 优先**复用主 App**：探测 ``--remote-debugging-port`` 已开则直接连接；
   未开时用 ``open -a DoubaoWork --args --remote-debugging-port=<port>``
   拉起主 App（不杀用户进程，主 App 自带 ``--saman-from-chat=<主AppPID>``
   开 CDP），用户界面正常可用。
2. 主 App 不可用时才退回**独立 Helper**（``--saman-from-chat=1``），
   从磁盘 profile 自动加载完整登录态，无需扫码。
3. 纯 stdlib WebSocket 直连 CDP（避开 playwright 在沙箱被 SIGTERM 的问题）。
4. 在 ``chrome://doubaowork-chat/chat`` 页面的 JS 环境里 ``fetch``
   ``/chat/completion``，自动带 httpOnly cookie + a_bogus 签名。
5. 流式：JS 后台 fetch 逐块读 SSE push 到 window 队列，Python 轮询取回
   （该 Helper 不派发 ``Runtime.consoleAPICalled`` 事件，不能走 console 桥）。

关键坑（踩坑总结）：
- 独立 Helper 必须加 ``--disable-features=SpareRendererForSitePerProcess``，
  否则 10 秒后 spare renderer 崩溃连锁拖垮 network service。
- 只在**退回独立 Helper** 时才 ``pkill -KILL -f DoubaoWork``（单例锁拦截
  伪 pid 启动）；复用主 App 时绝不杀进程。
- CDP 客户端帧必须 masked（RFC6455 规定）。

接口与 ``BrowserClient`` 对齐，供 ``DoubaoProvider`` 无缝切换。
"""

from __future__ import annotations

import asyncio
import json
import logging
import pathlib
import subprocess
import threading
import time
import urllib.request
import uuid
from typing import Any, AsyncGenerator, Optional

from .checkin import login_state_from_probe
from .payloads import _build_agent_payload, _build_classic_payload
from .ws import WSClosed, _WS

log = logging.getLogger(__name__)

# 豆包工作 Helper 二进制路径
HELPER_BIN = (
    "/Applications/DoubaoWork.app/Contents/Helpers/"
    "DoubaoWork Browser.app/Contents/MacOS/DoubaoWork Browser"
)

DEFAULT_BOT_ID = "7338286299411103781"
DEFAULT_PORT = 9223

# 主 App 主可执行文件（open -a 拉起的那个「豆包工作」进程）
APP_BIN_PATTERN = "DoubaoWork.app/Contents/MacOS/DoubaoWork"

# 一次 App 身份启动里，等调试端口起来的秒数（App 冷启动要拉起内嵌 Chromium）
_MAIN_APP_CDP_WAIT_S = 30

# 「App 身份」进程：主 App + 它内嵌的 Helper。Helper 本身路径里也含
# ``DoubaoWork.app``，所以一条正则同时覆盖两者；pkill -f 是正则匹配。
_APP_PROCESS_PATTERN = "DoubaoWork\\.app/Contents/"

# **裸**独立 Helper（``--saman-from-chat=1``，无 UI）。App 自己在
# ``--saman-from-chat=<主AppPID>`` 里带真实 pid，所以只认 ``=1`` 才能把
# 「代理起的裸 Helper」和「App 自己的内嵌 Helper」区分开，绝不误杀后者。
_BARE_HELPER_PATTERN = r"--saman-from-chat=1( |$)"

# 豆包工作 profile 目录与 Chromium 单例锁。
_PROFILE_DIR = pathlib.Path.home() / "Library/Application Support/DoubaoWork"
_SINGLETON_FILES = ("SingletonLock", "SingletonSocket", "SingletonCookie")


def _is_app_chat_url(url: str | None) -> bool:
    """是否 App 自己的聊天窗口（内部 WebUI 页）。

    /json/list 里 scheme 显示为 ``doubaowork://``（location.href 则是
    ``chrome://doubaowork-chat/chat/...``），所以按路径特征匹配而非 scheme。
    这是 App 同款请求上下文（自带 bdms/web_id/登录态）：2026-09-09 实测，
    纯 www.doubao.com 标签页发消息 LLM 回复正常但调不了工具（agent 任务
    卡死），App 聊天页才是工具可用的上下文。
    """
    return "doubaowork-chat/chat" in (url or "")


def _usable_chat_href(href: str | None) -> bool:
    """该页面的 JS 环境是否可直接发 /chat/completion（无需新开标签页）。"""
    if not href:
        return False
    return "doubao.com" in href or _is_app_chat_url(href)


def _main_app_installed() -> bool:
    """豆包工作主 App 是否已安装（常见位置）。"""
    for p in (
        pathlib.Path("/Applications/DoubaoWork.app"),
        pathlib.Path.home() / "Applications" / "DoubaoWork.app",
    ):
        if p.exists():
            return True
    return False

# 一方模型 -> use_deep_think（与 doubao_provider._DOUBAO_CHAT_MODELS 对齐）
# 这里只保留常量，模型表仍由 DoubaoProvider 维护。

_STABLE_FLAGS = [
    "--saman-from-chat=1",
    "--no-first-run",
    "--no-sandbox",
    "--disable-gpu",
    "--disable-software-rasterizer",
    "--disable-dev-shm-usage",
    "--disable-background-networking",
    "--disable-sync",
    "--disable-extensions",
    "--disable-default-apps",
    "--disable-features=SpareRendererForSitePerProcess",
]


class CDPDoubaoClient:
    """直连豆包工作 Helper 的 CDP 客户端。"""

    def __init__(self, port: int = DEFAULT_PORT, helper_bin: str = HELPER_BIN):
        self.port = port
        self.helper_bin = helper_bin
        self._proc: subprocess.Popen | None = None
        self._ws: _WS | None = None
        self._ready = False
        self._web_id: str = ""
        self._consecutive_failures = 0
        self._last_error_code = 0
        # 所有 CDP 命令（含 to_thread 并发调用）都经此锁串行化，
        # 避免多请求同时读写同一 WebSocket 导致 id 串号 / 响应丢失 / 串流。
        self._ws_lock = threading.Lock()

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------

    @property
    def is_ready(self) -> bool:
        """就绪 = 已连接 **且** 底层 WebSocket 仍然存活。

        ``_ready`` 只在 ``start()`` 成功时置 True，断线后没人复位；豆包 App
        回收渲染进程时服务端既不回 close 帧也不 FIN，光看 ``_ready`` 会一直
        停在 True，于是 ``DoubaoProvider._reconnect`` 误判「已连好」直接短路，
        每个请求都撞在死 socket 上报 ``WSClosed``。这里把 ``_ws.alive`` 一并
        纳入判断，死连接才会被识别、进而触发重连自愈。
        """
        return self._ready and (self._ws is None or self._ws.alive)

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    @property
    def last_error_code(self) -> int:
        return self._last_error_code

    def record_success(self) -> None:
        self._consecutive_failures = 0

    def record_failure(self, error_code: int = 0) -> None:
        self._consecutive_failures += 1
        self._last_error_code = error_code

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def _probe_cdp(self) -> bool:
        """探测端口上是否已有可用的 CDP（主 App 已开调试端口）。"""
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}/json/version", timeout=2
            ) as resp:
                return resp.status == 200
        except Exception:
            return False

    async def _connect_chat(self) -> None:
        """连接 chat 页面 target，等 bdms 就绪并提取 web_id。"""
        chat = await self._wait_for_target()
        if not chat:
            raise RuntimeError("CDP target not found")
        ws_url = chat["webSocketDebuggerUrl"]
        path = ws_url.split(f":{self.port}", 1)[1]
        self._ws = _WS("127.0.0.1", self.port, path)

        # 连到的可能只是 Helper 的占位页（无 bdms/cookie，直接发请求会报
        # 710020202 invalid param）—— 此时新开独立标签页。绝不能 Page.navigate
        # 现有 target：background 页承载 agent 运行时（工具桥），导航走它会
        # 导致 App 端「工作环境准备中」卡死、工具全部失灵（2026-09-08 实测）。
        # App 自己的聊天窗口（doubaowork-chat/chat）与豆包域名页可直接用：
        # 在它们里面 fetch 就是 App 同款上下文（2026-09-09 实测工具可用）。
        href = await asyncio.to_thread(self._evaluate, "location.href")
        if not _usable_chat_href(href):
            log.info("CDPDoubaoClient: target is %s, opening dedicated tab for chat", href)
            # Target.createTarget 新开一个聊天标签（不动 App 自己的页面）。
            with self._ws_lock:
                r = self._ws.cmd(
                    "Target.createTarget",
                    {"url": "https://www.doubao.com/chat/", "background": False},
                )
            new_target_id = (r.get("result") or {}).get("targetId")
            if not new_target_id:
                # 不做 Page.navigate 兜底：能连上的非豆包页只剩 App 内部页，
                # 导航它们正是 269fe33 要修的劫持事故，宁可明确报错。
                raise RuntimeError(
                    f"Target.createTarget 失败（target={href}），无法安全地"
                    "开辟聊天页面；请手动打开一个豆包聊天窗口后重试"
                )
            # 重连到新开标签页的 target
            await asyncio.to_thread(self._switch_to_target_by_id, new_target_id)
            # 等导航完成（readyState=complete 且已到豆包域名）
            deadline = time.time() + 30
            while time.time() < deadline:
                href = await asyncio.to_thread(self._evaluate, "location.href")
                rs = await asyncio.to_thread(self._evaluate, "document.readyState")
                if "doubao.com" in (href or "") and rs == "complete":
                    break
                await asyncio.sleep(0.5)

        await self._wait_for_bdms()
        self._web_id = await self._extract_web_id() or ""
        self._ready = True
        log.info("CDPDoubaoClient: ready (web_id=%s)", self._web_id[:20])

    async def start(self, *, allow_launch: bool = True) -> None:
        """确保 CDP 可用：优先复用主 App（共存，不杀用户进程），其次「App 身份
        启动 Helper」，最后才退回裸 Helper 直连。

        为什么不再「首次请求直接裸 Helper」：裸 Helper 会以同一份 profile 抢走
        Chromium 单例锁（``SingletonLock -> <host>-<pid>``）。之后用户自己点开
        豆包工作 App，App 发现锁被一个无 UI 的 Helper 占着就起不来，表现就是
        「豆包工作打不开」。所以只有「App 身份启动也拿不到 CDP」时才用裸 Helper。

        ``allow_launch=False`` 只复用端口上已有的 CDP，绝不执行 ``open -a`` 或
        启动 Helper。签到状态查询走这条路径：它被 /ui 面板与自动打卡轮询，
        若允许启动，用户每次打开管理页都会把已退出的豆包工作重新拉起来。
        """
        # 1) 端口已有 CDP 直接复用（主 App 正在跑且开了调试端口）。
        #    但**复用前**先确认这不是本进程遗留的裸 Helper —— 见
        #    ``_reclaim_from_stale_bare_helper``。
        if await asyncio.to_thread(self._probe_cdp):
            await asyncio.to_thread(self._reclaim_from_stale_bare_helper)
            if await asyncio.to_thread(self._probe_cdp):
                log.info(
                    "CDPDoubaoClient: reuse existing CDP on port %d", self.port
                )
                await self._connect_chat()
                return
            log.warning(
                "CDPDoubaoClient: 清理裸 Helper 后调试口消失，改走 App 身份启动"
            )

        if not allow_launch:
            # 被动查询（签到状态）只搭便车：App 没开就返回，由调用方展示
            # 「未运行」而不是替用户启动一个桌面 App。真正的聊天转发和手动
            # 签到仍走默认 allow_launch=True。
            log.debug("CDPDoubaoClient: no CDP to reuse; passive start skips launch")
            return

        # 2) 由 App 身份拉起（主 App 已在跑时 open -a 只激活，不杀进程）
        self._require_main_app_installed()
        launched = await asyncio.to_thread(self._launch_main_app)
        if launched and await self._wait_cdp_ready():
            log.info("CDPDoubaoClient: 主 App CDP ready on port %d", self.port)
            await self._connect_chat()
            return
        log.warning("CDPDoubaoClient: 主 App 未开 CDP，回退独立 Helper")

        # 3) 裸 Helper 直连。
        # 主 App 正在运行但没开调试口时（open -a 对已运行实例只激活、不传参），
        # 绝不能 pkill 用户正在用的豆包 App，也绝不另起 Helper 去抢它的单例锁
        # —— 明确报错让用户决策。
        if await asyncio.to_thread(self._main_app_running):
            raise RuntimeError(
                "豆包主 App 正在运行但未开启 CDP 调试端口（无法给已运行的实例"
                "追加启动参数）。请先完全退出豆包（Cmd+Q）后重试；代理不会强杀"
                "正在使用的豆包 App。"
            )

        # App 身份启动失败：先停掉残留进程，否则单例锁仍被占着。
        await asyncio.to_thread(self._kill_app_processes)
        await asyncio.sleep(2)
        cmd = [self.helper_bin, f"--remote-debugging-port={self.port}", *_STABLE_FLAGS]
        # Popen 要 fork/exec，macOS 上偶发几十毫秒；这里已经在 async 启动链路里，
        # 直接调会把整个事件循环（含正在流式转发的请求）一起卡住，挪到线程。
        self._proc = await asyncio.to_thread(
            subprocess.Popen,
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        log.info("CDPDoubaoClient: Helper started pid=%s port=%d", self._proc.pid, self.port)
        await self._connect_chat()

    # ------------------------------------------------------------------
    # 内部：App 进程探测 / 清理
    # ------------------------------------------------------------------

    def _require_main_app_installed(self) -> None:
        """App 未安装时 Helper（在 App bundle 内）必然也缺失，提前给出可操作
        提示，而不是白等 30s 后抛难以理解的 FileNotFoundError。"""
        if not _main_app_installed():
            raise RuntimeError(
                "未检测到豆包工作 App（DoubaoWork.app 不存在）。"
                "请先安装豆包工作并完成登录后重试。"
            )

    def _launch_main_app(self) -> bool:
        """``open -g -a DoubaoWork --args --remote-debugging-port=<port>``。

        ``-g`` 是关键：对已运行的 App，裸 ``open -a`` 会把它激活到前台；
        后台签到/轮询/代理补启动都不该打断用户当前工作。冷启动时也尽量在
        后台启动，不主动抢焦点。

        返回是否可能拉起成功；``open`` 自身报错（App 未注册等）时为 False。
        """
        try:
            r = subprocess.run(
                ["open", "-g", "-a", "DoubaoWork", "--args",
                 f"--remote-debugging-port={self.port}"],
                capture_output=True,
                timeout=10,
            )
        except Exception as e:  # noqa: BLE001 - 任何拉起异常都走兜底
            log.warning("CDPDoubaoClient: 主 App 拉起异常（%s）", e)
            return False
        if r.returncode != 0:
            detail = (r.stderr or b"").decode("utf-8", "replace").strip()
            log.warning("CDPDoubaoClient: 主 App 拉起失败（%s）", detail or r.returncode)
            return False
        return True

    async def _wait_cdp_ready(self, timeout: float = _MAIN_APP_CDP_WAIT_S) -> bool:
        """等 App 把调试端口拉起来（App 冷启动要先拉起内嵌 Chromium）。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            await asyncio.sleep(1)
            if await asyncio.to_thread(self._probe_cdp):
                return True
        return False

    @staticmethod
    def _main_app_running() -> bool:
        """豆包主 App 进程是否在运行（pgrep 不可用时按「在跑」处理，宁可不启动
        也不抢用户 App 的锁）。"""
        try:
            return subprocess.run(
                ["pgrep", "-f", APP_BIN_PATTERN],
                capture_output=True,
            ).returncode == 0
        except OSError:
            return True

    @staticmethod
    def _bare_helper_pids() -> list[int]:
        """当前在跑的**裸** Helper pid（``--saman-from-chat=1``，无 UI）。

        App 自己的内嵌 Helper 带 ``--saman-from-chat=<主AppPID>``，不会命中，
        所以这里只会捞到「代理自己起的、或历史遗留的裸 Helper」。
        """
        try:
            r = subprocess.run(
                # ``--`` 必须加：模式以 ``--`` 开头，否则 pgrep 会把它当选项，
                # 直接 rc=2 退出（被误读成「没有裸 Helper」这个最危险的假阴性）。
                ["pgrep", "-f", "--", _BARE_HELPER_PATTERN], capture_output=True
            )
        except OSError:
            return []
        if r.returncode != 0:
            return []
        pids = []
        for line in (r.stdout or b"").decode("utf-8", "replace").split():
            try:
                pids.append(int(line))
            except ValueError:
                continue
        return pids

    def _reclaim_from_stale_bare_helper(self) -> None:
        """端口上只有一个**裸 Helper** 时，把它清掉并释放单例锁。

        为什么必须管：裸 Helper 与用户自己的 App 共用同 profile，它占着
        ``SingletonLock``，用户点开豆包工作时 App 会因单例锁被无 UI 进程
        持有而**闪退**——这正是「豆包工作一直打不开」。更糟的是它往往不是本
        进程起的（proxy 早已重启），``self._proc`` 为空，``stop()`` 永远不会
        收拾它，于是故障长期留在机器上。

        判定很保守：只有「裸 Helper 在跑」且「主 App 没在跑」时才动手。主
        App 在跑说明用户正在用，此时端口上的 CDP 属于 App，正常复用即可。
        """
        if self._main_app_running():
            return
        pids = self._bare_helper_pids()
        if not pids:
            return
        log.warning(
            "CDPDoubaoClient: 端口上的 CDP 属于裸 Helper %s（主 App 未运行），"
            "它会占着单例锁导致用户打不开豆包工作 —— 先清理再交给 App 身份启动",
            pids,
        )
        for pid in pids:
            self._kill_process_tree(pid)
        # 等进程真正退出，否则锁文件可能被它重建
        for _ in range(20):
            if not self._bare_helper_pids():
                break
            time.sleep(0.1)
        self._clear_singleton_files()

    @staticmethod
    def _kill_process_tree(pid: int) -> None:
        """杀掉 ``pid`` 及其所有后代。

        裸 Helper 是 Chromium：主进程被杀后，renderer / network 子进程仍可能
        继续持有 ``127.0.0.1:<port>`` 的 LISTEN，导致回收完 ``_probe_cdp()``
        依然为 True，``start()`` 又去「复用」一个半死的 CDP。所以必须整棵树
        一起收掉（先收子进程，避免它们被 init 收养后找不到 ppid 关系）。
        """
        # 先递归收集后代，再从最深的开始杀
        order: list[int] = []

        def _collect(parent: int) -> None:
            try:
                r = subprocess.run(
                    ["pgrep", "-P", str(parent)], capture_output=True
                )
            except OSError:
                return
            if r.returncode != 0:
                return
            for tok in (r.stdout or b"").decode("utf-8", "replace").split():
                try:
                    child = int(tok)
                except ValueError:
                    continue
                _collect(child)
                order.append(child)

        _collect(pid)
        for target in order + [pid]:
            try:
                subprocess.run(["kill", "-9", str(target)], check=False)
            except OSError:
                pass

    @staticmethod
    def _lock_owner_pid(path: pathlib.Path) -> int | None:
        """解析 ``SingletonLock`` 指向的 pid（形如 ``<host>-<pid>``）。"""
        try:
            target = path.readlink().name
        except OSError:
            return None
        tail = target.rsplit("-", 1)[-1]
        try:
            return int(tail)
        except ValueError:
            return None

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        """``kill -0`` 探活：进程存在（含僵尸）即可，不发送信号。

        注意 ``kill -0`` 的 rc 不能直接当「存活」用：进程属于别的用户时
        返回 1 且 stderr 是 ``Operation not permitted``——那是**权限**拒绝，
        进程明明活着。只有 ``No such process`` 才算真死。把 EPERM 误判成
        死亡，就会去删一个活着的 App 的锁（正是上一版的问题）。
        """
        try:
            r = subprocess.run(["kill", "-0", str(pid)], capture_output=True)
        except OSError:
            return False
        if r.returncode == 0:
            return True
        err = (r.stderr or b"").decode("utf-8", "replace").lower()
        # ESRCH = 不存在；其余（EPERM 等）都说明进程还在
        return "no such process" not in err

    @classmethod
    def _clear_singleton_files(cls) -> None:
        """删掉**指向已死 pid** 的单例锁（这才是 App 起不来的直接原因）。

        绝不无条件删：``SingletonSocket`` / ``SingletonCookie`` 是 App 活着时
        正在用的 IPC 通道，误删会打断它。所以 ``SingletonLock`` 先读属主 pid，
        只有那个 pid 不在了才清；socket/cookie 只在锁确实被清掉时才跟着清。
        """
        lock = _PROFILE_DIR / "SingletonLock"
        owner = cls._lock_owner_pid(lock) if lock.is_symlink() else None
        if owner is not None and cls._pid_alive(owner):
            log.info(
                "CDPDoubaoClient: 单例锁属主 pid=%s 仍存活，保持不动", owner
            )
            return
        for name in _SINGLETON_FILES:
            p = _PROFILE_DIR / name
            try:
                if p.is_symlink() or p.exists():
                    p.unlink()
                    log.info("CDPDoubaoClient: removed stale profile lock %s", name)
            except OSError as e:  # noqa: BLE001 - 清不掉也不该中断启动
                log.warning("CDPDoubaoClient: 清理 %s 失败（%s）", name, e)

    @staticmethod
    def _kill_app_processes() -> None:
        """清理 App 身份启动残留的 Helper / 主 App 进程（精确路径匹配）。"""
        try:
            subprocess.run(
                ["pkill", "-KILL", "-f", _APP_PROCESS_PATTERN], check=False
            )
        except OSError:
            pass

    async def stop(self) -> None:
        self._drop_connection()
        if self._proc:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
            self._proc = None
        self._ready = False

    def _drop_connection(self) -> None:
        """丢掉当前 WebSocket 与会话态，但**不碰进程**。

        豆包 App 刷新页面 / 被关掉再打开后，旧 ``_ws`` 指向的 target 已经消失；
        而 ``is_ready`` 只在 ``start()`` 里置位，断线后没人复位，于是 ``start()``
        看见端口上（新）有 CDP 就直接 ``_connect_chat()``——它以为已经就绪，
        实际仍握着死连接，每个请求都 ``Broken pipe``。重连前必须先复位。
        """
        ws, self._ws = self._ws, None
        if ws:
            try:
                ws.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响重连
                pass
        self._ready = False
        self._web_id = ""

    async def is_alive(self) -> bool:
        return self._ready and self._proc is not None and self._proc.poll() is None

    async def restart(self, *, allow_launch: bool = True) -> None:
        await self.stop()
        # 本进程自己起的 Helper 已经在 stop() 里收掉；主 App 身份起的
        # （``_proc`` 为空，进程归 launchd 管）不动，start() 会复用它的调试口。
        await self.start(allow_launch=allow_launch)

    # ------------------------------------------------------------------
    # 内部：CDP 辅助
    # ------------------------------------------------------------------

    def _switch_to_target_by_id(self, target_id: str) -> None:
        """切换 WebSocket 连接到指定 target（Target.createTarget 后重连）。

        createTarget 返回的 targetId 不带 webSocketDebuggerUrl，需要从
        /json/list 里按 id 匹配再重连。
        """
        deadline = time.time() + 20
        while time.time() < deadline:
            for t in self._fetch_targets():
                if t.get("id") == target_id and t.get("webSocketDebuggerUrl"):
                    ws_url = t["webSocketDebuggerUrl"]
                    path = ws_url.split(f":{self.port}", 1)[1]
                    new_ws = _WS("127.0.0.1", self.port, path)
                    old = self._ws
                    self._ws = new_ws
                    if old:
                        try:
                            old.close()
                        except Exception:
                            pass
                    return
            time.sleep(0.3)
        raise RuntimeError(f"new tab target {target_id} not found in /json/list")

    def _evaluate(self, expr: str, timeout: float = 30.0, await_promise: bool = True) -> Any:
        """同步执行 Runtime.evaluate（返回 JS 值或错误标记）。

        经 ``_ws_lock`` 串行化：并发请求（to_thread 调用）不会交叉读写
        同一 WebSocket，避免 CDP 响应 id 串号。
        """
        if not self._ws:
            raise RuntimeError("CDP not connected")
        with self._ws_lock:
            try:
                r = self._ws.cmd(
                    "Runtime.evaluate",
                    {"expression": expr, "returnByValue": True,
                     "awaitPromise": await_promise},
                    timeout=timeout,
                )
            except WSClosed:
                # 命令撞上死连接：``_ws.alive`` 已在 WS 层置 False，这里再复位
                # ``_ready``，让**直接读 _ready 的路径**（login_state_sync /
                # chat_completion 的就绪判断）也拿到真实状态。只有**确诊断开**
                # 才复位；单纯的读超时（页面这一帧慢）不算断线，保持 ``_ready``
                # 以免无谓重连——那正是 ``_WS`` 把 timeout 与 fatal 分开的原因。
                if self._ws is None or not self._ws.alive:
                    self._ready = False
                raise
        result = r.get("result", {})
        if "exceptionDetails" in result:
            desc = (
                result["exceptionDetails"].get("exception", {}).get("description")
                or result["exceptionDetails"].get("text")
            )
            return {"ERROR": str(desc)[:500]}
        return result.get("result", {}).get("value")

    def page_origin(self, timeout: float = 10.0) -> str:
        """当前 target 页面的 origin（``chrome://doubaowork-chat`` 之类）。

        签到/登录探针据此决定该用同源相对路径（App 内部页）还是绝对 URL
        （豆包域名页）。取不到返回空串，调用方按「不是内部页」处理。
        """
        try:
            origin = self._evaluate("location.origin", timeout)
        except Exception:  # noqa: BLE001 - 探测失败不影响主流程
            return ""
        return origin if isinstance(origin, str) else ""

    def _is_app_internal_page(self) -> bool:
        """本 target 是否为 App 内部页（非 http(s) origin）。"""
        origin = self.page_origin()
        return bool(origin) and not origin.startswith(("http://", "https://"))

    def evaluate(self, expr: str, timeout: float = 20.0) -> Any:
        """公开的页面求值入口（签到等非对话用途用，同步，由调用方线程化）。

        与 ``_evaluate`` 同一实现、同一把 ``_ws_lock``：对话流与签到请求不会
        交叉读写同一条 WebSocket。
        """
        return self._evaluate(expr, timeout=timeout)

    def _fetch_targets(self) -> list[dict[str, Any]]:
        """同步拉取 /json/list（失败返回空列表）。"""
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}/json/list", timeout=2
            ) as resp:
                return json.loads(resp.read())
        except Exception:
            return []

    async def _wait_for_target(self, timeout: float = 60.0) -> dict[str, Any] | None:
        """找可用的 chat target。

        优先级：
        1. App 自己的聊天窗口（doubaowork-chat/chat）—— App 同款上下文，
           bdms/web_id/登录态齐全，工具可用（2026-09-09 实测）；
        2. 豆包域名页面（主 App 复用场景下已存在）；
        3. 宽限 5s 后返回任意 type=page（独立 Helper 的占位页），由
           _connect_chat 新开独立标签页，绝不导航 App 内部页。
        """
        deadline = time.time() + timeout
        grace = time.time() + 5  # 最多等 5s 让聊天页出现
        fallback: dict[str, Any] | None = None
        while time.time() < deadline:
            web_page: dict[str, Any] | None = None
            for t in await asyncio.to_thread(self._fetch_targets):
                url = t.get("url", "")
                if not t.get("webSocketDebuggerUrl") or t.get("type") != "page":
                    # 只认真正的页面。iframe（drive-iframe 等）虽在豆包域名
                    # 下，但 localStorage 里没有 web_id、bdms 上下文也不对，
                    # 连上后请求会 710020202。
                    continue
                if _is_app_chat_url(url):
                    return t
                if web_page is None and "doubao.com" in url:
                    web_page = t
                if fallback is None:
                    fallback = t
            if web_page is not None:
                return web_page
            await asyncio.sleep(0.3)
            if fallback is not None and time.time() > grace:
                return fallback
        return fallback

    async def _wait_for_bdms(self, timeout: float = 30.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            r = await asyncio.to_thread(self._evaluate, "typeof window.bdms")
            if r == "object":
                return
            await asyncio.sleep(0.5)
        log.warning("bdms not ready after %ss", timeout)

    async def _extract_web_id(self) -> str:
        expr = (
            "(() => { try { const v = JSON.parse(localStorage.getItem('samantha_web_web_id') || '{}');"
            " return v.web_id || ''; } catch(e) { return ''; } })()"
        )
        r = await asyncio.to_thread(self._evaluate, expr)
        return r if isinstance(r, str) else ""

    def _build_query_params(self) -> dict[str, str]:
        return {
            "aid": "1044603",
            "device_platform": "web",
            "doubao_device_platform": "desktop",
            "web_id": self._web_id or "",
            "version_code": "20800",
            "language": "zh",
            "real_aid": "1044603",
        }

    # ------------------------------------------------------------------
    # 登录辅助
    # ------------------------------------------------------------------

    async def wait_for_login(self, timeout: int = 120) -> bool:
        """检查服务端登录态；``timeout`` 只在未就绪时用于启动等待。

        **必须问服务端，不能看 ``localStorage.flow_web_has_login``**：那是前端
        缓存，服务端会话过期后它仍是 ``true``，于是签到面板一直「状态未知」、
        调用方以为已登录。问法是对真实聊天路由 ``/chat/completion`` 空 POST 看
        401（与 ``doubao/checkin.py`` 的 ``login_state`` 同一判据）。
        """
        if not self._ready:
            await self.start()
        return await asyncio.to_thread(self.login_state_sync, timeout)

    def login_state_sync(self, timeout: float = 15.0) -> bool | None:
        """同步版服务端登录态：``True`` 已登录 / ``False`` 明确未登录 / ``None``
        没探到（页面求值失败、网络没打通、Chat 路由回了非 200 的 404/5xx 页）。

        签到在 ``asyncio.to_thread`` 的同步路径里跑，不能再套一层 ``asyncio.run``；
        这里直接求值。探针返回 ``{http, body}``，判定口径与
        ``doubao/checkin.py`` 的 ``login_state`` 相同（只有明确证据才下结论）。

        请求地址按页面 origin 走相对路径：App 聊天页是 ``chrome://`` 内部页，
        在那里发 ``https://www.doubao.com`` 绝对地址属于跨域，**会话 cookie
        不带**，服务端回 200 + SPA 页面（会被当成「已登录」）。同源相对路径
        才是 App 自己发请求的上下文（2026-10-31 实测）。
        """
        if not self._ready:
            return None
        qs = "&".join(
            f"{k}={v}" for k, v in sorted(self._build_query_params().items())
        )
        url = f"/chat/completion?{qs}" if self._is_app_internal_page() \
            else f"https://www.doubao.com/chat/completion?{qs}"
        js = f"""
        (async () => {{
          try {{
            const r = await fetch({url!r}, {{
              method: 'POST', credentials: 'include',
              headers: {{'Content-Type': 'application/json'}}, body: '{{}}',
            }});
            return {{http: r.status, body: (await r.text()).slice(0, 500)}};
          }} catch (e) {{ return {{http: 0, body: String(e)}}; }}
        }})()
        """
        try:
            probe = self._evaluate(js, timeout)
        except Exception:  # noqa: BLE001 - 探针失败按「没探到」处理
            return None
        if not isinstance(probe, dict) or "http" not in probe:
            return None
        http = probe.get("http")
        body = probe.get("body") or ""
        data: Any = None
        try:
            data = json.loads(body)
        except (TypeError, ValueError):
            data = None  # 非 JSON（SPA 首页 / 404 页）
        state = login_state_from_probe(http, data, body)
        if state is False:
            log.warning("CDPDoubaoClient: 豆包服务端登录态无效（401/登录已过期），"
                        "需要重新扫码登录")
        elif state is None:
            log.warning("CDPDoubaoClient: 豆包登录态探针未下结论（http=%s），本次按未知处理",
                        http)
        return state

    # ------------------------------------------------------------------
    # 核心：chat_completion（对齐 BrowserClient 接口）
    # ------------------------------------------------------------------

    async def chat_completion(
        self,
        text: str,
        conversation_id: Optional[str] = None,
        bot_id: Optional[str] = None,
        use_deep_think: int = 0,
        model_spec: Optional[dict[str, Any]] = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """发送消息并 yield 解析后的 SSE 事件（与 BrowserClient 格式一致）。

        ``model_spec`` 非 None 时走 **agent 管线**（App 选模型时的同款协议：
        ``agent_mode=1`` + ``model_config.model_item_key`` + ``aggregate_params``
        + ``general_task_param``），可路由到 App 模型菜单里的具体模型
        （Turbo/Pro/Orange/Gemini/GPT）。经典管线（无 model_spec）会**忽略**
        模型字段，永远路由到服务端默认豆包模型（2026-09 实测）。

        model_spec 字段：
        - ``item_key``: 模型菜单的 model_item_key（str，如 "4"=Turbo）
        - ``extra``: model_extra_params（如 {"total_window_size": "256000"}）
        - ``provider``: provider_id（一方模型空串，Gemini/GPT 为 "cis"）
        - ``reasoning_effort``: 推理强度（3低/4中/5高/6极高/7最高，默认 5）
        """
        if not self._ready:
            raise RuntimeError("CDP client not ready")

        need_create = conversation_id is None or conversation_id == ""
        effective_bot_id = bot_id or DEFAULT_BOT_ID
        now_ms = int(time.time() * 1000)
        now_sec = int(time.time())

        if model_spec is not None:
            payload = _build_agent_payload(
                text, model_spec, need_create, effective_bot_id,
                conversation_id or "", now_ms, now_sec,
            )
        else:
            payload = _build_classic_payload(
                text, use_deep_think, need_create, effective_bot_id,
                conversation_id or "", now_ms, now_sec,
            )

        query = self._build_query_params()
        query_string = "&".join(f"{k}={v}" for k, v in sorted(query.items()))
        url = f"https://www.doubao.com/chat/completion?{query_string}"

        log.info("CDP POST /chat/completion (conv=%s, deep_think=%s, model=%s)",
                 conversation_id or "new", use_deep_think,
                 model_spec.get("item_key") if model_spec else "classic")

        # 流式：JS 读 SSE 逐块 console.log，Python 监听 consoleAPICalled
        async for event in self._stream_fetch(url, payload):
            yield event

    def _build_classic_payload(
        self,
        text: str,
        use_deep_think: int,
        need_create: bool,
        bot_id: str,
        conversation_id: str,
        now_ms: int,
        now_sec: int,
    ) -> dict[str, Any]:
        """委托 ``payloads._build_classic_payload``（2026-10 拆分，保留方法形状）。"""
        return _build_classic_payload(
            text, use_deep_think, need_create, bot_id, conversation_id, now_ms, now_sec)

    def _build_agent_payload(
        self,
        text: str,
        model_spec: dict[str, Any],
        need_create: bool,
        bot_id: str,
        conversation_id: str,
        now_ms: int,
        now_sec: int,
    ) -> dict[str, Any]:
        """委托 ``payloads._build_agent_payload``（2026-10 拆分，保留方法形状）。"""
        return _build_agent_payload(
            text, model_spec, need_create, bot_id, conversation_id, now_ms, now_sec)

    async def _stream_fetch(
        self, url: str, payload: dict[str, Any]
    ) -> AsyncGenerator[dict[str, Any], None]:
        """在页面 JS 里 fetch 并流式读取 SSE，逐块回传。

        用「window 队列 + evaluate 轮询」作为桥：
        - JS 在后台 async IIFE 里 fetch，逐块解析 SSE，把事件 push 到
          ``window.__dwChunks`` 数组（元素是 JSON 字符串）。
        - Python 循环 ``Runtime.evaluate`` 读取 ``shift()`` 取走事件。

        不用 console.log 桥——实测该 Helper 不派发 consoleAPICalled 事件。
        关键：``awaitPromise=False`` 启动的 async IIFE 会在后台持续执行
        （已实测验证），fetch 不受 evaluate 返回影响。
        """
        if not self._ws:
            raise RuntimeError("CDP not connected")

        queue_name = f"__dwChunks_{uuid.uuid4().hex[:10]}"
        payload_json = json.dumps(payload, ensure_ascii=False)

        js = f"""
        (async () => {{
          const q = {json.dumps(queue_name)};
          window[q] = [];
          try {{
            const res = await fetch({json.dumps(url)}, {{
              method: 'POST',
              credentials: 'include',
              headers: {{'Content-Type': 'application/json'}},
              body: {json.dumps(payload_json)},
            }});
            window[q].push('__HTTP_STATUS__:' + res.status);
            if (!res.ok) {{
              const errBody = await res.text();
              window[q].push('__HTTP_ERROR__:' + res.status + ':' + errBody.slice(0, 500));
              window[q].push('__DONE__');
              return;
            }}
            const reader = res.body.getReader();
            const decoder = new TextDecoder();
            let currentEvent = '';
            let buffer = '';
            while (true) {{
              const {{done, value}} = await reader.read();
              if (done) break;
              buffer += decoder.decode(value, {{stream: true}});
              const lines = buffer.split('\\n');
              buffer = lines.pop();
              for (const line of lines) {{
                const t = line.trim();
                if (!t) continue;
                if (t.startsWith('event: ')) {{ currentEvent = t.slice(7); continue; }}
                if (t.startsWith('id: ')) continue;
                if (!t.startsWith('data: ')) continue;
                const ds = t.slice(6);
                if (!ds || ds === '{{}}') continue;
                try {{
                  const obj = JSON.parse(ds);
                  obj._event = currentEvent;
                  window[q].push(JSON.stringify(obj));
                }} catch(e) {{}}
              }}
            }}
            if (buffer.trim()) {{
              const t = buffer.trim();
              if (t.startsWith('data: ')) {{
                const ds = t.slice(6);
                if (ds && ds !== '{{}}') {{
                  try {{
                    const obj = JSON.parse(ds);
                    obj._event = currentEvent;
                    window[q].push(JSON.stringify(obj));
                  }} catch(e) {{}}
                }}
              }}
            }}
            window[q].push('__DONE__');
          }} catch(e) {{
            window[q].push('__ERROR__:' + e.message);
          }}
        }})()
        """

        # 启动后台 JS（awaitPromise=False，后台持续跑；经 _ws_lock 串行化，
        # 不阻塞事件循环）
        await asyncio.to_thread(self._evaluate, js, 10.0, False)

        # 轮询队列：每次取走一批事件
        drain_js = (
            f"(() => {{ const q = window[{json.dumps(queue_name)}];"
            f" if (!q || q.length === 0) return '[]';"
            f" const batch = q.splice(0, q.length);"
            f" return JSON.stringify(batch); }})()"
        )
        # 空闲超时：以「最近一次收到数据」计，长回复（>180s 仍在出数据）不会被误杀
        idle_timeout = 180.0
        last_activity = time.time()
        while time.time() - last_activity < idle_timeout:
            await asyncio.sleep(0.15)
            r = await asyncio.to_thread(self._evaluate, drain_js, 10.0)
            if not isinstance(r, str):
                continue
            try:
                batch = json.loads(r)
            except json.JSONDecodeError:
                continue
            if batch:
                last_activity = time.time()
            for item in batch:
                if item == "__DONE__":
                    await self._cleanup_queue(queue_name)
                    return
                if item.startswith("__ERROR__:"):
                    yield {"error": True, "status": 0, "body": item[len("__ERROR__:"):]}
                    await self._cleanup_queue(queue_name)
                    return
                if item.startswith("__HTTP_ERROR__:"):
                    rest = item[len("__HTTP_ERROR__:"):]
                    status = int(rest.split(":", 1)[0])
                    body = rest.split(":", 1)[1] if ":" in rest else ""
                    yield {"error": True, "status": status, "body": body}
                    await self._cleanup_queue(queue_name)
                    return
                if item.startswith("__HTTP_STATUS__:"):
                    continue
                try:
                    obj = json.loads(item)
                    yield obj
                except json.JSONDecodeError:
                    continue
        # 超时
        await self._cleanup_queue(queue_name)
        yield {"error": True, "status": 0, "body": f"Stream idle timeout ({idle_timeout:.0f}s)"}

    async def _cleanup_queue(self, queue_name: str) -> None:
        """删除页面侧轮询队列，避免长会话下浏览器内存无界增长。"""
        try:
            await asyncio.to_thread(
                self._evaluate,
                f"delete window[{json.dumps(queue_name)}]",
                5.0,
            )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # SSE 解析辅助（与 BrowserClient 对齐）
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_text(event: dict[str, Any]) -> str:
        """从 SSE 事件提取文本（复用 BrowserClient 逻辑）。"""
        event_type = event.get("_event", "")

        if event_type == "CHUNK_DELTA" and isinstance(event.get("text"), str):
            return event["text"]

        if "patch_op" in event:
            for op in event["patch_op"]:
                pv = op.get("patch_value", {})
                for block in pv.get("content_block", []):
                    tb = block.get("content", {}).get("text_block", {})
                    if tb.get("text"):
                        return tb["text"]
                if op.get("patch_object") == 102:
                    raw = pv.get("content", "")
                    if raw:
                        try:
                            parsed = json.loads(raw)
                            if parsed.get("text"):
                                return parsed["text"]
                        except (json.JSONDecodeError, TypeError):
                            pass

        if event_type == "STREAM_MSG_NOTIFY":
            content = event.get("content", {})
            if isinstance(content, dict):
                for block in content.get("content_block", []):
                    tb = block.get("content", {}).get("text_block", {})
                    if tb.get("text"):
                        return tb["text"]

        return ""

    @staticmethod
    def extract_conversation_id(event: dict[str, Any]) -> Optional[str]:
        ack = event.get("ack_client_meta", {})
        if ack.get("conversation_id"):
            return ack["conversation_id"]
        meta = event.get("meta", {})
        if meta.get("conversation_id"):
            return meta["conversation_id"]
        return None
