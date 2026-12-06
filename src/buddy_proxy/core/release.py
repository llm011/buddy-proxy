"""版本发布与「有新版本」检测。

## 版本号从哪来

唯一事实来源是 ``pyproject.toml`` 的 ``version``。CI（``.github/workflows/release.yml``）
在每次 push 到 ``main`` 时自动把 patch 位 +1 并回提交，所以「一次合并 = 一个新版本」；
要发大版本时人工改 ``pyproject.toml``（或跑 ``uv version --bump minor``）即可覆盖默认节奏。

运行中的进程读的是**已安装**包的版本（``importlib.metadata``），而检测目标读的是
``origin/main`` 上的 ``pyproject.toml``——两者口径必须一致，否则会出现「本地明明已经
是最新代码，却提示有新版」。见 :func:`remote_version`。

## 为什么由服务端检测、而不是浏览器直连 GitHub

页面只允许访问本机（``/ui/api/*`` 本来就只对本机开放）。浏览器直连 GitHub 要跨墙，
国内网络下既慢又不可靠，还要处理 CORS 与凭据。改为服务端 ``git fetch``：

- 走的是本机已经配好的 SSH 凭据，无额外 token；
- 实测 ``git fetch origin main`` 3–5 秒（增量，无变化时也只是几秒），
  后台线程每 5 分钟跑一次，不占请求路径；
- 浏览器侧一次都不出网，只问 ``127.0.0.1``。

``fetch`` 失败（断网、墙、凭据过期）只是「本次检测不到」，不抛给页面——网络问题
不该让管理页报错，最多是提示延迟。
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import re
import subprocess
import threading
import time
from typing import Any

from . import paths

_log = logging.getLogger(__name__)

#: 轮询间隔。用户明确要求「5 分钟一次」；也是 ``/ui/api/release`` 在无缓存时
#: 触发后台刷新的节流窗口——页面刷新再频繁也不会打穿到 git。
POLL_INTERVAL_S = 300.0

#: ``git`` 子命令超时。fetch 实测 3–5 秒，留足余量；超时按「本次失败」处理，
#: 不阻塞后续轮询（否则一次卡死的 fetch 会让检测永久停摆）。
_GIT_TIMEOUT_S = 30.0

#: 发布说明最多列几条。用户要求「一般写几点就行」——commit 多了页面会很长，
#: 超出部分折成「等 N 项改动」。
MAX_NOTES = 8

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]


def _state_file() -> pathlib.Path:
    return paths.state_file("release_check.json")


def _run_git(*args: str) -> str:
    """跑一条只读 git 命令，返回 stdout；失败抛 ``RuntimeError``。

    ``check=False`` + 手动判断：``git`` 的失败原因在 stderr，要原样带出来才能
    区分「不是 git 仓库」和「远端不可达」。
    """
    try:
        proc = subprocess.run(  # noqa: S603 - 固定子命令，无用户输入拼接
            ["git", *args],
            cwd=str(_REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"git {args[0]} 执行失败: {type(exc).__name__}: {exc}") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"git {args[0]} 失败: {proc.stderr.strip()[:300]}")
    return proc.stdout


def _read_version(text: str) -> str:
    """从 ``pyproject.toml`` 文本里取 ``version``（只认 ``[project]`` 段那个）。"""
    m = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return m.group(1) if m else ""


def installed_version() -> str:
    """当前**运行中代码**的版本。

    优先读 ``_REPO_ROOT/pyproject.toml``——``_REPO_ROOT`` 由本模块的 ``__file__``
    推导，也就是「正在跑的这一份源码」所在仓库。服务跑在 worktree 里时
    （``PYTHONPATH=.../buddy-proxy-joycode/src``）它自然指向那个 worktree，
    与真正被 import 的代码一致。

    **不能只信** ``importlib.metadata``：那是 venv 里 ``*.dist-info`` 的记录，
    只有 ``uv sync`` 才会更新。用户 ``git pull`` 之后没重装依赖（很常见，
    ``buddy update`` 才会跑 sync），元数据还停在旧版本，于是「远端 2.0.5、
    本地 dist-info 2.0.4」→ 明明已经是最新代码却一直提示有新版本。
    所以 dist-info 只作兜底（源码树不可读时才用）。
    """
    try:
        text = (_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        version = _read_version(text)
        if version:
            return version
    except OSError:
        pass
    try:
        import importlib.metadata as md
        return md.version("buddy-proxy")
    except Exception:  # noqa: BLE001 - 开发态/未安装时元数据可能不存在
        return ""


def remote_version() -> str:
    """``origin/main`` 上的版本号（读远端 tree，不切分支、不动工作区）。

    用 ``git show origin/main:pyproject.toml`` 而不是「checkout 后读文件」：
    服务进程可能跑在带未提交改动的 worktree 里，任何 checkout 都可能毁掉
    用户正在改的东西。``git show`` 只读对象库，安全。
    """
    return _read_version(_run_git("show", "origin/main:pyproject.toml"))


def _version_tuple(v: str) -> tuple[int, ...]:
    """把 ``2.0.10`` 拆成 ``(2, 0, 10)`` 供比较。

    直接字符串比大小会得到 ``"2.0.10" < "2.0.9"``（字典序），patch 过 9 之后
    就再也检测不到新版本了。
    """
    out: list[int] = []
    for part in (v or "").split("."):
        m = re.match(r"\d+", part)
        out.append(int(m.group()) if m else 0)
    return tuple(out) or (0,)


def is_newer(candidate: str, base: str) -> bool:
    """``candidate`` 是否比 ``base`` 新（版本号比较，缺位补 0）。"""
    if not candidate:
        return False
    a, b = _version_tuple(candidate), _version_tuple(base)
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) > b + (0,) * (n - len(b))


def _since_ref(current: str) -> str:
    """算「我这一版之后有哪些改动」时的起点。

    优先用 ``v<当前版本>`` 标签：那才是「我装的这个版本」在主线上的位置。
    退而求其次用 ``HEAD``。

    为什么不能一律用 ``HEAD``：服务可能跑在某个 worktree 的功能分支上
    （``buddy-proxy-joycode`` 之类），那里的 ``HEAD`` 含着一堆还没合进 main 的
    提交，``HEAD..origin/main`` 算出来的差集既不是「新版本带来的改动」，也会把
    同一批 commit 重复列出来。用标签锚定主线才稳定。
    """
    if current:
        tag = f"v{current}"
        try:
            _run_git("rev-parse", "--verify", "--quiet", f"{tag}^{{commit}}")
            return tag
        except RuntimeError:
            pass  # 没有这个标签（首次发版前/本地开发态），回退到 HEAD
    return "HEAD"


def _git_log_notes(current: str, limit: int = MAX_NOTES) -> list[str]:
    """从「当前版本之后的 origin/main 提交」里提取发布说明。

    取提交标题（squash 合并后一条 PR 就是一条提交，标题里已带 PR 号），
    去掉合并噪音与自动发版提交。git 默认倒序（最新在前），页面按序展示。
    """
    try:
        raw = _run_git(
            "log", f"--max-count={limit}", "--no-merges",
            "--pretty=format:%s", f"{_since_ref(current)}..origin/main",
        )
    except RuntimeError:
        return []
    notes = [
        line.strip() for line in raw.splitlines()
        if line.strip() and not line.strip().startswith("chore(release):")
    ]
    return notes[:limit]


def _git_count_ahead(current: str) -> int:
    try:
        raw = _run_git("rev-list", "--count", f"{_since_ref(current)}..origin/main").strip()
        return int(raw or 0)
    except (RuntimeError, ValueError):
        return 0


def check(*, fetch: bool = True) -> dict[str, Any]:
    """做一次检测，返回给页面的完整结果（永不抛异常）。

    结果形状::

        {"current": "2.0.4", "latest": "2.0.5", "has_update": true,
         "behind": 3, "notes": ["feat: ...", ...],
         "checked_at": 1764..., "error": null, "fetch_ok": true}

    ``error`` 非空时 ``has_update`` 一律为 false——网络/凭据问题不等于「有新版本」，
    宁可不提示也不能误报。
    """
    result: dict[str, Any] = {
        "current": installed_version(),
        "latest": "",
        "has_update": False,
        "behind": 0,
        "notes": [],
        "checked_at": int(time.time()),
        "error": None,
        "fetch_ok": False,
    }
    if fetch:
        try:
            _run_git("fetch", "origin", "main", "--quiet")
            result["fetch_ok"] = True
        except RuntimeError as exc:
            result["error"] = str(exc)
    try:
        latest = remote_version()
    except RuntimeError as exc:
        result["error"] = result["error"] or str(exc)
        latest = ""
    result["latest"] = latest
    if latest and is_newer(latest, result["current"]):
        result["has_update"] = True
        result["behind"] = _git_count_ahead(result["current"])
        result["notes"] = _git_log_notes(result["current"])
    return result


# ---------------------------------------------------------------------------
# 后台轮询
# ---------------------------------------------------------------------------

_lock = threading.Lock()
_cache: dict[str, Any] | None = None
_last_at: float = 0.0
_checking = False


def _reconcile_current(result: dict[str, Any]) -> dict[str, Any]:
    """用当前源码版本修正缓存里的 current / has_update。

    更新前检测的缓存可能来自旧进程。``git pull`` 已把源码和 pyproject 换成新版，
    但旧进程尚未重启（或磁盘缓存刚被新进程加载），此时 current 仍是旧版本。
    版本号必须按当前文件重算，否则更新后刷新页面会再弹一次「有新版本」。
    """
    result = dict(result)
    current = installed_version()
    result["current"] = current
    latest = str(result.get("latest") or "")
    result["has_update"] = bool(
        latest and not result.get("error") and is_newer(latest, current))
    if not result["has_update"]:
        result["behind"] = 0
        result["notes"] = []
    return result


def cached() -> dict[str, Any]:
    """最近一次检测结果（不触发检测）。从未检测过时返回占位结果。"""
    with _lock:
        if _cache is not None:
            return _reconcile_current(_cache)
    return {
        "current": installed_version(), "latest": "", "has_update": False,
        "behind": 0, "notes": [], "checked_at": 0, "error": None,
        "fetch_ok": False, "pending": True,
    }


def _store(result: dict[str, Any]) -> None:
    global _cache, _last_at
    with _lock:
        _cache = dict(result)
        _last_at = time.time()
    try:
        _state_file().write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass  # 缓存落盘只是加速首屏，写不了不影响功能


def refresh(*, force: bool = False) -> dict[str, Any]:
    """同步跑一次检测并更新缓存。

    ``force=False`` 时若距上次检测不足 :data:`POLL_INTERVAL_S` 就直接返回缓存——
    这是 ``/ui/api/release`` 的节流：多个标签页同时打开也只打一次 git。
    """
    global _checking
    with _lock:
        if not force and _cache is not None and time.time() - _last_at < POLL_INTERVAL_S:
            return dict(_cache)
        if _checking:
            # 已经有一轮在跑：**只读**缓存返回，绝不能在这里调 cached()——
            # cached() 自己也要拿 _lock，而 threading.Lock 不可重入，会在持锁
            # 状态下自锁死（接口永久挂起，且此后每次请求都卡住）。
            if _cache is not None:
                return dict(_cache)
            return {
                "current": installed_version(), "latest": "", "has_update": False,
                "behind": 0, "notes": [], "checked_at": 0, "error": None,
                "fetch_ok": False, "pending": True,
            }
        _checking = True
    try:
        result = check()
        result = _reconcile_current(result)
        _store(result)
        return result
    finally:
        with _lock:
            _checking = False


def refresh_async() -> None:
    """在后台线程跑一次检测（供轮询循环与接口的非阻塞刷新用）。"""
    if _checking:
        return

    def _work() -> None:
        try:
            refresh(force=True)
        except Exception as exc:  # noqa: BLE001 - 后台任务不能把异常抛进事件循环
            _log.warning("版本检测失败: %s: %s", type(exc).__name__, exc)

    threading.Thread(target=_work, name="release-check", daemon=True).start()


def _load_disk_cache() -> None:
    """启动时把上次结果读回内存，避免首屏显示「检测中」。

    只用于展示：真正的「是否有新版」仍以每次 fetch 的结果为准，磁盘缓存
    可能已经过时（用户重启前刚有人合了 PR）。
    """
    global _cache, _last_at
    try:
        data = json.loads(_state_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if isinstance(data, dict):
        with _lock:
            _cache = _reconcile_current(data)
            _last_at = 0.0  # 视为过期，首次请求会重新检测


#: 由页面触发更新时传给 ``buddy update`` 的环境变量。
#:
#: 更新完页面会自己 reload（用户明确要求「更新完刷新页面」），再让 CLI 去
#: ``open`` 一个新标签页只会多出一屏重复的管理页——还会在用户眼前抢焦点。
#: ``buddy`` 的 ``open_ui`` 认这个键，置 1 就整个跳过。
_NO_OPEN_UI_ENV = "BUDDY_NO_OPEN_UI"


def _update_log_file() -> pathlib.Path:
    return paths.state_file("update.log")


#: 上次成功拉起更新的时刻（``time.time()``）。用来挡住重复触发。
_update_started_at = 0.0

#: 重复触发的冷却窗口。一次更新 = pull + uv sync + 重启，通常十几秒到一分钟；
#: 窗口内再来一次只会拉出第二个 ``buddy update`` 与第一个抢同一棵树，
#: 两个 ``uv sync`` 并发甚至可能写坏 venv。前端会禁用按钮，但**多标签页**
#: 或直接 curl 挡不住，所以判定必须在服务端。
_UPDATE_COOLDOWN_S = 120.0


def start_update(force: bool = False) -> tuple[bool, int, dict[str, Any]]:
    """拉起一次真实更新，**立刻返回**（不等待更新完成）。

    返回 ``(ok, http_status, payload)``：``ok=False`` 时页面按 ``http_status``
    报错，``payload["message"]`` 是给人看的原因。

    为什么这样拆：更新走到最后要重启服务，也就是 ``kill`` 掉调用它的这个进程。
    在这里同步等结果必然拿不到响应。所以 ``buddy update`` 用**独立会话**
    （``start_new_session=True``）拉起——它不在我们的进程组里，重启时
    ``pkill -f "buddy_proxy --host ..."`` 和 ``kill <pid>`` 都碰不到它，
    更新能一路走完。页面靠轮询 ``/ui/api/release`` 判断什么时候起来。
    """
    if not (_REPO_ROOT / ".git").exists():
        return False, 409, {
            "message": f"{_REPO_ROOT} 不是 git 仓库，无法自动更新"}

    script = _REPO_ROOT / "buddy"
    if not script.exists():
        return False, 409, {"message": f"找不到更新脚本 {script}"}

    # 脏工作树一律不更新：`git pull --ff-only` 要么失败、要么把别人的在途改动
    # 搅进半截状态。这个仓库主工作区经常有人同时在改，静默覆盖是数据丢失。
    #
    # **只拦已跟踪文件的改动**（``--untracked-files=no``）。未跟踪文件不影响
    # ``pull --ff-only``：只要远端没新增同名文件，它压根不参与合并；真撞名了
    # git 自己会拒绝并给出可读的报错，我们照样能把原文带回去。反过来把 ``??``
    # 也算脏，代价很大——这个仓库常年挂着几个未跟踪的 scratch 目录（实测
    # ``src/buddy_proxy/inkstone/`` 就在），按钮会一直 409，用户得先处理掉
    # 一堆与更新无关的文件才能用。
    try:
        dirty = _run_git("status", "--porcelain", "--untracked-files=no").strip()
    except RuntimeError as exc:
        return False, 409, {"message": f"无法检查工作树状态: {exc}"}
    if dirty and not force:
        lines = dirty.splitlines()
        shown = "\n".join(lines[:10])
        more = f"\n…另有 {len(lines) - 10} 项" if len(lines) > 10 else ""
        return False, 409, {
            "message": "工作树有未提交改动，已中止更新（避免覆盖它们）：\n"
                       f"{shown}{more}\n请先提交或 stash 后再试。"}

    global _update_started_at
    now = time.time()
    if now - _update_started_at < _UPDATE_COOLDOWN_S:
        left = int(_UPDATE_COOLDOWN_S - (now - _update_started_at))
        return False, 429, {
            "message": f"上一次更新还在进行中（或刚刚结束），请 {left} 秒后再试"}

    log_path = _update_log_file()
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_fh = open(log_path, "w", encoding="utf-8")  # noqa: SIM115 - 交给子进程持有
    except OSError as exc:
        return False, 500, {"message": f"无法写更新日志 {log_path}: {exc}"}

    env = {**os.environ, _NO_OPEN_UI_ENV: "1"}
    if force:
        env["BUDDY_UPDATE_FORCE_STASH"] = "1"
    try:
        # 用 bash 显式解释：脚本本身有 shebang，但 PATH 里没有 `buddy` 时
        # 相对路径调用会 ENOENT。显式给解释器更稳。
        proc = subprocess.Popen(  # noqa: S603 - 固定脚本路径，无用户输入
            ["bash", str(script), "update"],
            cwd=str(_REPO_ROOT),
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
            start_new_session=True,   # 脱离本进程组，重启杀不到它
        )
    except OSError as exc:
        log_fh.close()
        return False, 500, {"message": f"启动更新进程失败: {type(exc).__name__}: {exc}"}
    finally:
        # 子进程已继承 fd，父侧关掉不会影响它写日志
        try:
            log_fh.close()
        except OSError:
            pass

    _update_started_at = now
    _log.info("已拉起更新进程 pid=%s，日志 %s", proc.pid, log_path)
    return True, 202, {
        "started": True,
        "pid": proc.pid,
        "log": str(log_path),
        "message": "正在更新，完成后页面会自动刷新",
    }


def poll_forever() -> None:
    """常驻轮询：每 :data:`POLL_INTERVAL_S` 秒检测一次，永不返回。

    由 ``__main__`` 在启动时 ``_spawn_bg``。异常一律吞掉并记日志——轮询线程
    死掉会让「有新版本」永久失效，比偶发一次检测失败糟糕得多。
    """
    _load_disk_cache()
    while True:
        try:
            refresh(force=True)
        except Exception as exc:  # noqa: BLE001
            _log.warning("版本轮询失败: %s: %s", type(exc).__name__, exc)
        time.sleep(POLL_INTERVAL_S)
