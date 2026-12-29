"""Local OpenAI/Responses/Anthropic compatible proxy for CodeBuddy.

High-performance async implementation with FastAPI + httpx.

Features:
- High concurrency: 1000+ concurrent requests
- Low memory footprint: ~5KB per request
- Robust timeout handling with async iterators

Usage with uv:
    uv run python -m buddy_proxy
    uv run python -m buddy_proxy --desensitize
    uv run python -m buddy_proxy --host 127.0.0.1 --port 8787

模块结构（2026-09 拆分）：
- ``logging_setup``  日志配置与运行时信息工具
- ``state``          全局状态（ProxyState、app）
- ``model_list``     模型列表构建（本地配置 + Codex 格式）
- ``metrics``        请求指标收集（/ui 图表数据源）
- ``settings``       管理页设置持久化（默认启用模型等）
- ``codebuddy_client`` 默认 CodeBuddy 上游客户端
- ``codebuddy_provider`` 默认 CodeBuddy 上游与核心转发逻辑
- ``routes``         所有 /v1/* 代理路由
- ``ui``             /ui 管理页与管理接口
- ``__main__``       本文件：仅保留启动入口 main()
"""

from __future__ import annotations

import argparse
import socket
import asyncio
import json
import logging
import os
import pathlib
import sys
import time

import uvicorn
from fastapi import HTTPException

from buddy_proxy.codebuddy_provider.client import CodeBuddyClient
from buddy_proxy.providers.base import BaseProvider
from buddy_proxy.doubao.provider import DoubaoProvider
from buddy_proxy.core.logging_setup import setup_logging, setup_json_logging
from buddy_proxy.core import lifecycle as lifecycle_diag
from buddy_proxy.core.metrics import MetricsCollector
from buddy_proxy.benefits import BenefitsManager
from buddy_proxy.core import settings as settings_mod
from buddy_proxy.core.dotenv import parse_dotenv_text
from buddy_proxy.core.paths import ensure_state_dir
from buddy_proxy.core.state import ProxyState, app
from buddy_proxy.core.settings import normalize_default_model

# 导入 routes / ui 以注册所有 @app 路由（副作用导入）
from buddy_proxy.web import routes as _routes  # noqa: F401
from buddy_proxy.web import tools_api as _tools_api  # noqa: F401
from buddy_proxy.web import speech_api as _speech_api  # noqa: F401
from buddy_proxy.web import media_api as _media_api  # noqa: F401
from buddy_proxy.web import ui as _ui  # noqa: F401


_DEFAULT_ENV = pathlib.Path(__file__).resolve().parents[2] / ".env"

_log = logging.getLogger(__name__)

# 启动期 fire-and-forget 任务（目录预热 / 常驻刷新循环）的强引用集合。
# 事件循环只持有任务的弱引用，不挂住的话任务可能在中途被 GC 回收。
_BG_TASKS: set[asyncio.Task] = set()


def _spawn_bg(coro) -> None:
    task = asyncio.create_task(coro)
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)


def apply_enabled_providers(args: argparse.Namespace, saved: dict) -> list[str]:
    """把 settings.json 的 ``enabled_providers`` 并进 ``args``，返回实际打开的通道。

    管理页「设置 → 通道」勾选的通道走这里：注册块全是 ``if args.xxx:``，翻开关
    就能复用，不用改任何注册逻辑。

    白名单在 :func:`settings.configured_enabled_providers`（只认有独立 ``--flag``
    的通道）；这里的 ``hasattr`` 是第二道保险——手写 settings.json 敲错名字不会
    给 args 添野字段。返回打开的 id 只是为了启动日志/测试好观察。
    """
    applied: list[str] = []
    for pid in settings_mod.configured_enabled_providers(saved):
        attr = pid.replace("-", "_")
        if hasattr(args, attr):
            setattr(args, attr, True)
            applied.append(pid)
    return applied


def _load_dotenv(path: pathlib.Path | str | None = None) -> None:
    """读取仓库根 .env（若存在）注入环境变量，已有值不覆盖。

    默认路径锚定在仓库根（由模块位置推导，与启动时 CWD 无关）；
    也可用参数显式指定。用于 PAT 通道等本地私有配置（密钥/端点不入库，
    见 .token.md）。格式：KEY=VALUE，支持 # 注释与引号包裹值；
    VALUE 以 ``[``/``{`` 开头时连续收集后续行直到括号闭合，可写多行 JSON
    （如 TRAE_PAT_BEARER_PROFILES）。
    注意：仅在 main() 里、所有模块 import 完成后调用——仅 import 期读取的
    环境变量不受本函数影响。
    """
    f = pathlib.Path(path) if path else _DEFAULT_ENV
    if not f.exists():
        return
    pairs = parse_dotenv_text(f.read_text("utf-8"))
    prefer_pat_dotenv = os.environ.get("BUDDY_PAT_DOTENV_PREFER", "").strip().lower() in {
        "1", "true", "yes", "on",
    }
    for key, value in pairs:
        if not key:
            continue
        if key not in os.environ:
            os.environ[key] = value
            continue
        if prefer_pat_dotenv and key == "TRAE_PAT_BEARER_PROFILES":
            # 显式 opt-in：长寿命 shell/测试夹具可能合法但错误地 export 了同名
            # profile，默认 env 优先会把 .env 的真实账号整体遮蔽。这个开关只反转
            # PAT profiles 这一个键，不改变其它路径/开关的既有 override 语义。
            existing = os.environ[key]
            if existing != value:
                _log.info(
                    "BUDDY_PAT_DOTENV_PREFER=1 生效：TRAE_PAT_BEARER_PROFILES "
                    "改用 .env（环境值长度 %d，.env 值长度 %d）",
                    len(existing), len(value),
                )
                os.environ[key] = value
            continue
        # 已有值不覆盖是默认规则（shell 显式 export 应该赢过文件）。但有一类
        # 事故不能沉默：环境里那个值是**坏的**（比如被截断成 "["），而 .env 里
        # 是好的——坏值会一路赢下去，直到运行期某个 json.loads 才炸。
        # 2026-11-25 就是这么挂的：shell 里残留 TRAE_PAT_BEARER_PROFILES="["，
        # .env 里的 10 个账号全被挡住，报错只说「不是合法 JSON」，没人看得出
        # 问题出在 shell 而不是文件。这里只在「环境值坏 + 文件值好」时反超，
        # 两边都坏或都好都维持原有语义。
        existing = os.environ[key]
        if existing == value or _usable(existing, file_value=value):
            continue
        _log.warning(
            "%s: 环境变量里的值不可用（长度 %d），改用 .env 里的（长度 %d）",
            key, len(existing), len(value),
        )
        os.environ[key] = value


def _usable(env_value: str, *, file_value: str) -> bool:
    """环境里的值是否可以压住 ``.env`` 里的同名配置。

    默认是「可以」（显式 export 优先于文件）。唯一反超的情况：**文件里是一份
    可用的结构化配置，而环境里的那份不是**。

    「不是」包括全部解析不出结构化结果的形态：半截括号 ``"["``、空壳
    ``[]`` / ``{}`` / ``null``、以及普通字符串 ``disabled``。为什么连普通字符串
    也要反超——它在 PAT 这条链路上只会让 ``_load_profiles`` 的 ``json.loads``
    失败、通道 503，和半截括号是同一个结局；而它又是最难查的一类残留（看着
    像正常值）。既然两种都要失败，不如静默用文件里那份能跑的配置并告警。

    只有文件里也没东西可反超时才维持原语义（环境赢）：比如文件里同样是普通
    路径/开关，或者压根没配。

    2026-11-25 事故：shell 里残留 ``TRAE_PAT_BEARER_PROFILES="["``，.env 里
    10 个账号正常，坏值一路赢到运行期 ``json.loads`` 才炸，报错只说
    「不是合法 JSON」，用户只会去翻没毛病的 .env。
    """
    if not _structured_ok(file_value):
        # 文件里不是可用结构化配置：没东西可反超，维持原语义。
        return True
    return _structured_ok(env_value)


def _structured_ok(value: str) -> bool:
    """值是否是一份「真的配上了东西」的结构化配置。

    普通字符串、路径、开关一律返回 False——对需要结构化配置的键来说，它们
    等价于没配（下游 ``json.loads`` 必然失败）。
    """
    text = value.strip()
    if text[:1] not in ("[", "{"):
        return False
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return False
    return not (parsed is None or (isinstance(parsed, (list, dict)) and not parsed))


def _log_pat_source_report(report: dict) -> None:
    """把 PAT profile 来源诊断压成脱敏启动日志。

    这里只能记录 id / cache_key / 长度 / 哈希前缀；诊断模块本身已经保证
    report 不含 bearer 或 token。冲突文案保留「可能遮蔽」而非直接定罪，
    因为合法 env 也可能是用户有意的临时 override。
    """
    from buddy_proxy.core.pat_env_conflict import (
        format_source_summary,
        join_display_values,
    )

    env_source = report.get("env_source") or {}
    dotenv_source = report.get("dotenv_source") or {}
    _log.info(
        "PAT profile 来源诊断：active=%s；%s；%s",
        report.get("active_source", "unknown"),
        format_source_summary(env_source, "env"),
        format_source_summary(dotenv_source, ".env"),
    )
    conflict = report.get("conflict")
    if not conflict:
        return
    state = conflict.get("state_corroboration") or {}
    conflict_env = conflict.get("env_source") or {}
    conflict_dotenv = conflict.get("dotenv_source") or {}
    _log.warning(
        "检测到 TRAE_PAT_BEARER_PROFILES 可能被外部环境变量遮蔽：%s "
        "env ids=%s cache_keys=%s；.env ids=%s cache_keys=%s；"
        "state 佐证 env_credential_keys=%s dotenv_credential_keys=%s",
        conflict.get("message", ""),
        join_display_values(conflict_env.get("ids")),
        join_display_values(conflict_env.get("cache_keys")),
        join_display_values(conflict_dotenv.get("ids")),
        join_display_values(conflict_dotenv.get("cache_keys")),
        state.get("env_credential_keys"),
        state.get("dotenv_credential_keys"),
    )
    _log.warning("恢复 PAT .env 真实账号：%s", conflict.get("recovery_command"))
    _log.warning(
        "或本次启动显式让 .env 优先（仅覆盖 TRAE_PAT_BEARER_PROFILES）：%s",
        conflict.get("dotenv_prefer_command"),
    )


async def _qoder_model_refresh_loop(provider) -> None:
    """qoder 模型目录常驻刷新循环：先刷一次再按 CACHE_TTL_S 节奏重复。

    失败只 log 不退出——下一轮目录刷新自会补上；循环随进程生命周期常驻。
    """
    from buddy_proxy.qoder.catalog import CACHE_TTL_S
    from buddy_proxy.core.state import get_state

    log = _log
    while True:
        if getattr(provider, "id", "") in getattr(get_state(), "disabled_providers", set()):
            await asyncio.sleep(CACHE_TTL_S)
            continue
        try:
            models = await provider.refresh_models()
            log.info("qoder 模型目录已刷新（%d 个模型）", len(models))
        except Exception as exc:  # noqa: BLE001 - 目录刷新失败不影响转发
            log.warning("qoder 模型目录刷新失败: %s", exc)
        await asyncio.sleep(CACHE_TTL_S)


async def _kiro_model_warmup_once(provider) -> None:
    """启动时拉一次 kiro 模型目录（fire-and-forget，停用通道不拉）。

    为什么需要：kiro 的目录**纯内存**、没有静态兜底表（模型表完全来自上游
    ``ListAvailableModels``）。不预热的话，进程重启后到第一次「刷新模型」
    之间目录是空的——表现是 ``/v1/models`` 里没有 kiro，且调用 ``kiro/xxx``
    直接报 ``INVALID_MODEL_ID``（踩过一次：改完代码重启，测试全挂）。
    """
    from buddy_proxy.core.state import get_state

    if provider.id in getattr(get_state(), "disabled_providers", set()):
        return
    log = _log
    try:
        models = await provider.refresh_models()
        log.info("kiro 模型目录已预热（%d 个模型）", len(models))
    except Exception as exc:  # noqa: BLE001 - 预热失败不影响转发
        log.warning("kiro 模型目录预热失败: %s", type(exc).__name__)


async def _copilot_model_warmup_once(provider) -> None:
    """启动时拉一次 copilot 目录（fire-and-forget）。

    随包的静态目录只是「保证有东西可用」，是否真在这台机器的订阅里只有上游
    ``/models`` 说了算。不预热的话，重启后到第一次请求之间用户看到的是过期的
    静态表，模型已下线时会先撞一次 400 才反应过来。
    """
    from buddy_proxy.core.state import get_state

    if provider.id in getattr(get_state(), "disabled_providers", set()):
        return
    log = _log
    try:
        count = await provider.refresh_models()
        log.info("copilot 模型目录已预热（%d 个模型）", count)
    except Exception as exc:  # noqa: BLE001 - 预热失败不影响转发
        log.warning("copilot 模型目录预热失败: %s", type(exc).__name__)


def _install_copilot_model_warmup(provider) -> None:
    async def _start() -> None:
        _spawn_bg(_copilot_model_warmup_once(provider))

    app.router.on_startup.append(_start)


async def _comate_model_warmup_once(provider) -> None:
    """Comate 目录没有静态兜底，启动后异步预热，不能拖住端口监听。"""
    from buddy_proxy.core.state import get_state

    if provider.id in getattr(get_state(), "disabled_providers", set()):
        return
    try:
        models = await provider.refresh_models()
        _log.info("comate 模型目录已预热（%d 个模型）", len(models))
    except Exception as exc:  # noqa: BLE001 - 预热失败不影响后续请求重试
        _log.warning("comate 模型目录预热失败: %s", type(exc).__name__)


def _install_comate_model_warmup(provider) -> None:
    async def _start() -> None:
        _spawn_bg(_comate_model_warmup_once(provider))

    app.router.on_startup.append(_start)


def _print_inkstone_login_guide() -> None:
    """没有端砚登录态时提示主动打开官方浏览器登录。"""
    from buddy_proxy.inkstone import credentials as ink_creds

    print("")
    print("  端砚登录需要官方网页验证码，buddy 会打开本机浏览器，不下载浏览器内核。")
    print("  执行 ./buddy login inkstone，或在额度页端砚账号卡片点击「登录」。")
    print("  登录成功后执行 ./buddy restart；同号刷新，新号追加为独立快照。")
    print("  token 有效期 14 天，过期后需主动重新登录，不会自动弹出浏览器。")
    print(f"  也可从桌面端导入现有凭据: {ink_creds.credentials_dir()}")
    print("")

def _install_kiro_model_warmup(provider) -> None:
    """把 kiro 目录预热挂到应用启动。"""
    async def _start() -> None:
        _spawn_bg(_kiro_model_warmup_once(provider))

    app.router.on_startup.append(_start)


def _install_qoder_model_warmup(provider) -> None:
    """把目录预热挂到应用启动（fire-and-forget 常驻任务，随进程生命周期）。"""
    async def _start() -> None:
        _spawn_bg(_qoder_model_refresh_loop(provider))

    app.router.on_startup.append(_start)


def _install_release_poll() -> None:
    """把「有新版本」检测挂到应用启动（常驻轮询，随进程生命周期）。

    单独一个循环而不是复用目录预热：版本检测要活一整个进程周期，而且**失败
    必须继续**（断网时跳过这一轮即可），见 core/release.py 的 poll_forever。

    用普通 daemon 线程而不是 ``_spawn_bg``：后者进的是事件循环默认线程池，
    而 ``poll_forever`` 里是 ``time.sleep`` 的长循环——占住一个池线程会让
    其它 ``to_thread`` 调用（健康检查等）少一个可用位。daemon 线程随进程退出，
    不需要额外回收。
    """
    import threading

    from buddy_proxy.core import release as _release

    async def _start() -> None:
        threading.Thread(
            target=_release.poll_forever, name="release-poll", daemon=True).start()

    app.router.on_startup.append(_start)


def main():
    import buddy_proxy.core.state as _state
    from buddy_proxy.core.pat_env_conflict import inspect_profile_sources

    # 必须在 _load_dotenv() 改写 os.environ 前留证：加载后再比对会把
    # 「外部 env 遮蔽 .env」和「.env 反超坏 env」混成同一个最终值。
    pat_source_report = inspect_profile_sources(dotenv_path=_DEFAULT_ENV)
    _load_dotenv()
    _log_pat_source_report(pat_source_report)
    # 首次运行先把状态目录建出来（~/.buddy-proxy/）：新用户装完没有任何
    # 状态落点，容易误以为没装好；后续 settings/凭证/客户端名都写这里。
    state_path = ensure_state_dir()

    parser = argparse.ArgumentParser(description="CodeBuddy local API proxy")
    parser.add_argument("--host", default=os.getenv("BUDDY_PROXY_HOST", "127.0.0.1"),
                        help="监听地址")
    parser.add_argument("--port", type=int, default=int(os.getenv("BUDDY_PROXY_PORT", "8787")),
                        help="监听端口")
    parser.add_argument("--endpoint", default=os.getenv("CODEBUDDY_ENDPOINT", "https://copilot.tencent.com"),
                        help="CodeBuddy 后端地址")
    parser.add_argument("--session-file", type=pathlib.Path,
                        help="会话文件路径")
    parser.add_argument("--mock-dir", type=pathlib.Path,
                        help="只使用指定目录中的真实响应 fixture，不访问 CodeBuddy 后端")
    # 默认日志目录：项目根下的 logs/（相对 __file__ 定位，部署后路径稳定）
    _default_log_dir = pathlib.Path(__file__).resolve().parents[2] / "logs"
    default_log_file = pathlib.Path(
        os.getenv(
            "BUDDY_PROXY_LOG_FILE",
            str(_default_log_dir / "buddy-proxy.jsonl"),
        )
    ).expanduser()
    parser.add_argument(
        "--log-file",
        type=pathlib.Path,
        default=default_log_file,
        help="记录完整请求/响应的 JSONL 文件（默认 <项目根>/logs/buddy-proxy.jsonl，可用 BUDDY_PROXY_LOG_FILE 覆盖）",
    )
    parser.add_argument("--desensitize", action="store_true",
                        help="启用脱敏处理，对 system 消息中的敏感词插入零宽空格（缓解审核误拦）")
    parser.add_argument("--optimize-context", action="store_true",
                        help="启用消息压缩优化（仅 /v1/responses），大幅减少 token 使用（适用于 Codex CLI 等长上下文场景）")
    parser.add_argument("--login", action="store_true",
                        help="启动时执行浏览器登录/账户查询")
    parser.add_argument("--no-browser", action="store_true",
                        help="登录时不自动打开浏览器")
    parser.add_argument("--verbose-llm", action="store_true",
                        help="输出扩展安全诊断（绝不记录请求/响应体、token 或 UID）")
    parser.add_argument("--default-model", default=None,
                        help="默认启用模型，形如 zcode/glm-5.3（或裸 glm-5.3 按路由自动匹配通道）；"
                             "客户端请求未带 model 字段时使用。"
                             "首次启动时写入设置文件，此后以 ~/.buddy-proxy/settings.json（管理页可改）为准")
    parser.add_argument("--doubao", action="store_true", default=os.getenv("DOUBAO_ENABLED", "") == "1",
                        help="启用豆包工作CDP provider（自研内联，直连豆包工作 App CDP）")
    parser.add_argument("--doubaowork", action="store_true",
                        default=os.getenv("DOUBAOWORK_ENABLED", "") == "1",
                        help="启用豆包工作纯 HTTP 多模型渠道（不依赖 CDP/浏览器；"
                             "凭据 python -m buddy_proxy.doubaowork.credentials --import-local-state）")
    parser.add_argument("--trae", action="store_true", default=os.getenv("TRAE_ENABLED", "") == "1",
                        help="启用 Trae provider（解密 Trae IDE 登录态，直连底层模型）")
    parser.add_argument("--zcode", action="store_true", default=os.getenv("ZCODE_ENABLED", "") == "1",
                        help="启用 Zcode provider（智谱 GLM，Anthropic 端点直通；"
                             "凭据取 ZCODE_API_KEY / secrets / ~/.zcode/v2/config.json）")
    parser.add_argument("--glm", action="store_true", default=os.getenv("GLM_ENABLED", "") == "1",
                        help="启用 GLM 官方 provider（智谱 BigModel Coding Plan 官方 key，"
                             "Anthropic 端点直通，与 zcode 同上游但凭据独立；"
                             "凭据取 GLM_API_KEY / ~/.buddy-proxy/glm_api_key）")
    parser.add_argument("--ark", action="store_true", default=os.getenv("ARK_ENABLED", "") == "1",
                        help="启用火山方舟 (Volcengine Ark) provider（Responses 优先、自动降级 chat，"
                             "支持 openai/responses/anthropic 三协议；凭据取 ARK_API_KEY / "
                             "~/.buddy-proxy/ark_api_key，接入点表取 ~/.buddy-proxy/ark.json）")
    parser.add_argument("--mimo", action="store_true", default=os.getenv("MIMO_ENABLED", "") == "1",
                        help="启用 MiMo provider（小米 MiMo 桌面端；"
                             "凭据取 MIMO_API_KEY 或复用桌面端小米账号登录态）")
    parser.add_argument("--qoder", action="store_true", default=os.getenv("QODER_ENABLED", "") == "1",
                        help="启用 Qoder provider（Qwen3.8-Max/Flash、DeepSeek、GLM、Kimi 等；"
                             "凭据跑 `buddy login qoder` 或设 QODER_TOKEN，"
                             "海外账号走独立通道 qoderintl；QODER_REGION 仅作默认区域回退）")
    parser.add_argument("--gemini", action="store_true", default=os.getenv("GEMINI_ENABLED", "") == "1",
                        help="启用 Gemini provider（Google Code Assist 免费通道，OAuth 登录；"
                             "凭据跑 `buddy login gemini`）")
    parser.add_argument("--antigravity", action="store_true", default=os.getenv("ANTIGRAVITY_ENABLED", "") == "1",
                        help="启用 Antigravity provider（Google Antigravity 免费通道，Gemini 3.x / Claude / GPT-OSS；"
                             "凭据跑 `buddy login antigravity`）")
    parser.add_argument("--agy-safe", action="store_true", default=os.getenv("AGY_SAFE_ENABLED", "") == "1",
                        help="启用 AGY Safe provider（基于未修改的官方 agy CLI 多 profile 隔离；"
                             "在管理页「账号/额度」添加账号并完成授权登录）")
    parser.add_argument("--kimi", action="store_true", default=os.getenv("KIMI_ENABLED", "") == "1",
                        help="启用 Kimi provider（Kimi Code 订阅通道，kimi cli 同款 OAuth；"
                             "凭据跑 `buddy login kimi` 或在管理面板导入 token JSON）")
    parser.add_argument("--raccoon", action="store_true",
                        default=os.getenv("RACCOON_ENABLED", "") == "1",
                        help="启用 商汤小浣熊 provider（SenseTime Raccoon；会话 JWT 或"
                             "手机号+密码自动续期；凭据跑 `buddy login raccoon` 或在管理面板导入）")
    parser.add_argument("--copilot", action="store_true", default=os.getenv("COPILOT_ENABLED", "") == "1",
                        help="启用 GitHub Copilot provider（复用本机已登录的 GitHub 账号与 Copilot 订阅；"
                             "凭据跑 `buddy login copilot` / `buddy login copilot --gh` 或在管理面板导入 token）")
    parser.add_argument("--codex", action="store_true", default=os.getenv("CODEX_ENABLED", "") == "1",
                        help="启用 Codex provider（ChatGPT 订阅通道，OpenAI OAuth 登录，上游 Responses 协议；"
                             "凭据跑 `buddy login codex` 或在管理面板导入 ~/.codex/auth.json）")
    parser.add_argument("--dumate", action="store_true", default=os.getenv("DUMATE_ENABLED", "") == "1",
                        help="启用 DuMate provider（百度搭子/千帆桌面端本地代理；需本机已安装并登录 DuMate.app 且在运行）")
    parser.add_argument("--comate", action="store_true", default=os.getenv("COMATE_ENABLED", "") == "1",
                        help="启用 Comate provider（百度文心快码/Zulu；优先自动复用 Comate.app 登录态，"
                             "也可 COMATE_LICENSE 或 zulu login；模型目录来自账号）")
    parser.add_argument("--joycode", action="store_true", default=os.getenv("JOYCODE_ENABLED", "") == "1",
                        help="启用 JoyCode provider（复用本机 JoyCode 桌面端登录态和本地 Responses API；需桌面端在运行）")
    parser.add_argument("--zcode-start", action="store_true", default=os.getenv("ZCODE_START_ENABLED", "") == "1",
                        help="启用 ZCode Start Plan (Trust Build) provider（glm-5.3-flash，凭据自动从 ~/.zcode/cli/config.json 读取）")
    parser.add_argument("--deepseek", action="store_true", default=os.getenv("DEEPSEEK_ENABLED", "") == "1",
                        help="启用 DeepSeek 官方 API provider（openai/responses/anthropic 三协议原生直通，"
                             "带模型目录刷新与账户余额；凭据取 DEEPSEEK_API_KEY / "
                             "~/.buddy-proxy/deepseek_api_key）。"
                             "注意 /v1/tools/search 与 /v1/tools/fetch 不归本开关管——"
                             "它们只认同一把 key，网关一启动就在（见 README「API 端点」）。"
                             "裸名与已有目录撞车时仍归原本那条通道（不会改道到付费官方），"
                             "显式走官方用 deepseek/<模型>")
    parser.add_argument("--minimax", action="store_true", default=os.getenv("MINIMAX_ENABLED", "") == "1",
                        help="启用 MiniMax 官方 API provider（openai/responses/anthropic 三协议原生直通，"
                             "带模型目录刷新与 Coding Plan 额度；凭据取 MINIMAX_API_KEY / "
                             "~/.buddy-proxy/minimax_api_key）。"
                             "模型名用官方写法 MiniMax-M4（CodeBuddy 目录里的小写 minimax-m4 会自动归一）；"
                             "裸名与已有目录撞车时仍归原本那条通道，显式走官方用 minimax/<模型>")
    parser.add_argument("--minimax-code", action="store_true",
                        default=os.getenv("MINIMAX_CODE_ENABLED", "") == "1",
                        help="启用 MiniMax Code provider（官方公开客户端 mcode-public 的设备码 OAuth，"
                             "token 与桌面端同种会话，打桌面端托管网关 agent.minimax.cn，"
                             "按 Token Plan 计费、闲时 23:00–09:00 半价，并支持接口化每日签到）。"
                             "先跑 buddy login minimax-code。显式走本通道用 minimax-code/<模型>")
    parser.add_argument("--aistudio", action="store_true", default=os.getenv("AISTUDIO_ENABLED", "") == "1",
                        help="启用 Google AI Studio provider（Gemini 官方 API key，按次计费；"
                             "openai/anthropic 两协议可用，/v1/responses 暂返回 501）。"
                             "模型对外名带 aistudio/ 前缀（裸名 gemini-4-* 归 antigravity/copilot）。"
                             "凭据取 GEMINI_API_KEY / ~/.buddy-proxy/aistudio_key；"
                             "本机需能访问 Google（走 https_proxy，或设 AISTUDIO_PROXY）")
    parser.add_argument("--yuntoken", action="store_true", default=os.getenv("YUNTOKEN_ENABLED", "") == "1",
                        help="启用 yuntoken 网关 provider（自建 OpenAI 兼容聚合网关，"
                             "openai/anthropic 两协议直通、模型目录来自上游；凭据取 "
                             "YUNTOKEN_API_KEY + YUNTOKEN_BASE_URL，或 "
                             "~/.buddy-proxy/yuntoken_api_key + yuntoken.json 的 base_url）。"
                             "裸名与已有目录撞车时仍归原本那条通道，显式走网关用 "
                             "yuntoken/<模型>")
    parser.add_argument("--qwenpc", action="store_true", default=os.getenv("QWENPC_ENABLED", "") == "1",
                        help="启用 qwenpc provider（千问办公 QwenWorkCN 桌面端的 MaaS 通道，"
                             "openai + anthropic 原生双协议、工具调用、usage）。"
                             "鉴权经 CDP 从 App 抓 OAuth JWT → mint token → 自刷新，"
                             "全程不读 Keychain；首次配置会请求重启千问（需你确认）。"
                             "模型名统一小写：qwen3.8-max。显式走用 qwenpc/<模型>")
    parser.add_argument("--loomy", action="store_true", default=os.getenv("LOOMY_ENABLED", "") == "1",
                        help="启用 loomy provider（科大讯飞 Loomy 桌面 Agent 的 iModel 网关，"
                             "openai 协议 + 流式 + 工具调用）。凭据复用桌面端登录态"
                             "（~/Library/Application Support/loomy/auth-session.json），"
                             "按积分计费（usage.points_consumed 落日志）；"
                             "签到为 pet-work 每日奖励。显式走用 loomy/<模型>")
    parser.add_argument("--codearts", action="store_true", default=os.getenv("CODEARTS_ENABLED", "") == "1",
                        help="Enable Huawei CodeArts Agent multi-account provider")
    parser.add_argument("--inkstone", action="store_true", default=os.getenv("INKSTONE_ENABLED", "") == "1",
                        help="启用 inkstone provider（书生·端砚的私有推理网关，"
                             "适配成 openai + anthropic 双协议、流式、工具调用）。"
                             "运行 ./buddy login inkstone 或点额度卡「登录」，用本机浏览器完成"
                             "官方 SSO（验证码手动完成，14 天有效）；也可导入桌面端登录态。"
                             "同号刷新，新号追加。额度为 Token Plan 双窗口（5 小时 + 7 天）。"
                             "显式走用 inkstone/<模型>")
    parser.add_argument("--kiro", action="store_true", default=os.getenv("KIRO_ENABLED", "") == "1",
                        help="启用 kiro provider（AWS CodeWhisperer / Kiro IDE 直连，"
                             "openai + anthropic 双协议、多账号、额度可查）。"
                             "凭据来自 `buddy login kiro` 或管理页「导入 auth 文件」"
                             "（读 ~/.aws/sso/cache/kiro-auth-token.json）。"
                             "裸名撞车时让位给原生通道，显式走用 kiro/<模型>")
    parser.add_argument("--default-provider", default=os.getenv("PROXY_DEFAULT_PROVIDER", "codebuddy"),
                        help="兜底通道：模型名未命中任何 provider 时转发到哪个通道 "
                             "（codebuddy/zcode/trae/doubao/mimo/qoder，默认 codebuddy；可用 PROXY_DEFAULT_PROVIDER 覆盖）")
    args = parser.parse_args()
    args.log_file = args.log_file.expanduser()
    # provider 别名归一：workbuddy 是 codebuddy 的旧称，用户配置/命令行都可能敲
    args.default_provider = {"workbuddy": "codebuddy"}.get(args.default_provider, args.default_provider)
    saved_settings = settings_mod.load_settings()
    # 管理页「设置 → 通道」勾选的通道在这里并进 args：注册块全是 ``if args.xxx:``，
    # 翻开关就能复用，不用改任何注册逻辑。必须在下面的 disabled 计算**之前**——
    # 顺序反了的话，勾选的通道会先被算进 registered，再被历史默认值停掉。
    apply_enabled_providers(args, saved_settings)
    startup_disabled_providers = settings_mod.configured_disabled_providers(
        saved_settings, settings_mod.KNOWN_PROVIDER_IDS)

    def provider_disabled(provider_id: str) -> bool:
        return provider_id in startup_disabled_providers

    # restart 时 kimi-code-cli 报 fetch failed 的根因之一是端口空窗：
    # 旧实现 uvicorn.run 在 main() 尾部，要等全部 provider import/初始化完才
    # bind（本机实测冷启动 ~0.7s，冷盘/首启更久），期间客户端的新请求全部
    # ECONNREFUSED。这里在重活之前预 bind 端口（实测空窗 0.7s→0.2s；restart
    # 全程含脚本开销 4.3s→1.9s），连接堆在内核 backlog（2048），uvicorn 起来
    # 后一并处理。Server.run(sockets=...) 是 uvicorn 官方支持的入口（gunicorn
    # worker 同款）；bind 失败（端口被占）让 OSError 原样上抛，与旧行为一致。
    # --login 走交互流程会长时间不出结果，先不占端口免得干扰诊断。
    # 常驻 supervisor 子进程模式：监听 socket 由父进程（core/supervisor.py）
    # bind/listen 并通过继承的 fd 传进来（BUDDY_PROXY_PASS_SOCK_FD）。这样旧
    # worker 永远不用先关监听端口——新 worker 继承同一个 fd 后直接 accept，
    # 整个滚动重载期间端口不空窗（见 core/supervisor.py 的说明）。
    passed_fd: int | None = None
    server_sock = None
    if not args.login:
        raw_fd = os.environ.get("BUDDY_PROXY_PASS_SOCK_FD", "").strip()
        if raw_fd:
            try:
                fd = int(raw_fd)
                server_sock = socket.socket(fileno=fd)
                server_sock.setblocking(False)
                passed_fd = fd
            except (ValueError, OSError):
                server_sock = None
    if not args.login and passed_fd is None:
        server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server_sock.bind((args.host, args.port))
        server_sock.listen(2048)

    # 设置日志
    log_dir = args.log_file.parent if args.log_file else pathlib.Path("logs")
    logger = setup_logging(log_dir)
    json_logger = setup_json_logging(args.log_file)

    # 初始化客户端
    client = CodeBuddyClient(args.endpoint, session_file=args.session_file)

    # 处理登录
    if args.login:
        client.login(open_browser=not args.no_browser)

    # 初始化额外 provider（ZCode/豆包/Trae 等）
    providers: dict[str, BaseProvider] = {}
    # ⚠️ zcode 必须**最先**注册：trae 的 T1 tier 也提供 glm-5.3 / glm-5.3-flash
    # （小写 id），若 trae 先注册，forward_chat 自动匹配会先命中 trae，glm-*
    # 请求就落不到 zcode coding-plan 通道。providers dict 按插入序遍历匹配。
    if args.zcode:
        from buddy_proxy.providers.zcode import ZcodeProvider

        zcode = ZcodeProvider()
        try:
            if not provider_disabled(zcode.id):
                zcode.ensure_auth()  # 启动时校验凭证，给出清晰的配置提示
        except HTTPException as exc:
            logger.warning("zcode provider 认证未就绪: %s", exc.detail)
        providers[zcode.id] = zcode
        logger.info("Zcode provider enabled (%s)", zcode.health().get("base_url"))
        print("[Zcode] Enabled (BigModel GLM)")
    else:
        print("[Zcode] Disabled (pass --zcode or ZCODE_ENABLED=1 to enable)")

    # glm 与 zcode 同上游同模型表：注册在 zcode 之后，裸 glm-* 自动匹配仍
    # 先落 zcode（两条通道都能接），显式 glm/<模型> 前缀才定向到官方 key。
    if args.glm:
        from buddy_proxy.providers.glm import GlmProvider

        glm = GlmProvider()
        try:
            if not provider_disabled(glm.id):
                glm.ensure_auth()  # 启动时校验凭证，给出清晰的配置提示
        except HTTPException as exc:
            logger.warning("glm provider 认证未就绪: %s", exc.detail)
        providers[glm.id] = glm
        logger.info("Glm provider enabled (%s)", glm.health().get("base_url"))
        print("[GLM] Enabled (BigModel Coding Plan 官方 key)")
    else:
        print("[GLM] Disabled (pass --glm or GLM_ENABLED=1 to enable)")

    # 火山方舟：模型表与 key 全在本地配置，代码里没有任何默认模型/接入点。
    # 缺配置时只告警不阻断启动（用户可能只是暂时没填），转发时 ensure_auth 再报。
    if args.ark:
        from buddy_proxy.providers.ark import ArkProvider

        ark = ArkProvider()
        try:
            if not provider_disabled(ark.id):
                ark.ensure_auth()  # 启动时校验 key 与模型表，给出清晰的配置提示
        except HTTPException as exc:
            logger.warning("ark provider 认证未就绪: %s", exc.detail)
        providers[ark.id] = ark
        health = ark.health()
        logger.info("Ark provider enabled (%s, %d models, upstream=%s)",
                    health.get("base_url"), health.get("models"),
                    health.get("upstream_protocol"))
        print(f"[Ark] Enabled (火山方舟, {health.get('models')} 个接入点, "
              f"上游 {health.get('upstream_protocol')})")
    else:
        print("[Ark] Disabled (pass --ark or ARK_ENABLED=1 to enable)")

    if args.mimo:
        from buddy_proxy.mimo.provider import MimoProvider

        mimo = MimoProvider()
        try:
            if not provider_disabled(mimo.id):
                mimo.ensure_auth()  # 启动时校验凭证，给出清晰的配置提示
        except HTTPException as exc:
            logger.warning("mimo provider 认证未就绪: %s", exc.detail)
        providers[mimo.id] = mimo
        logger.info("Mimo provider enabled (%s)", mimo.health().get("auth_mode"))
        print("[MiMo] Enabled (Xiaomi MiMo Desktop)")
    else:
        print("[MiMo] Disabled (pass --mimo or MIMO_ENABLED=1 to enable)")

    if args.qoder:
        from buddy_proxy.qoder.provider import QoderProvider

        qoder = QoderProvider()
        try:
            if not provider_disabled(qoder.id):
                qoder.ensure_auth()  # 启动时校验凭证，给出清晰的配置提示
        except HTTPException as exc:
            logger.warning("qoder provider 认证未就绪: %s", exc.detail)
        providers[qoder.id] = qoder
        _qh = qoder.health()
        logger.info("Qoder provider enabled (%s / %s 个账号)",
                    _qh.get("base_url"), len(_qh.get("accounts") or []))
        print(f"[Qoder] Enabled ({qoder.region().label} / {len(_qh.get('accounts') or [])} 个账号)")

        # 模型目录预热 + 周期刷新：目录是账号级分桶且纯内存（重启即丢），不预热
        # 的话启动后列表回落到本地兜底表、首次转发前 catalog 一直是空的。
        _install_qoder_model_warmup(qoder)

        # 海外通道（有 global 区账号时启用）：qoder 的双区域机制本就完整，这里
        # 只是把 global 钉成一个**独立 id** 的通道，让它与 CN 同时在线、各自
        # 路由（``qoderintl/模型``）、/ui 各一张额度卡——CN 与海外的签到、目录、
        # 计费互不混淆。条件注册见 qoder.intl_provider.intl_enabled()。
        from buddy_proxy.qoder.intl_provider import QoderIntlProvider, intl_enabled
        if qoder.region().key == "global":
            # QODER_REGION=global 时主通道**已经**是海外版，再挂一个 qoderintl
            # 就是两个同区域通道抢同一批账号（额度卡也会重复）。
            print("[Qoder Intl] Skipped (主通道已是海外版：QODER_REGION=global)")
        elif intl_enabled():
            qoder_intl = QoderIntlProvider()
            try:
                if not provider_disabled(qoder_intl.id):
                    qoder_intl.ensure_auth()
            except HTTPException as exc:
                logger.warning("qoderintl provider 认证未就绪: %s", exc.detail)
            providers[qoder_intl.id] = qoder_intl
            logger.info("Qoder 海外版 provider enabled")
            print("[Qoder Intl] Enabled (qoderintl/*)")
    else:
        print("[Qoder] Disabled (pass --qoder or QODER_ENABLED=1 to enable)")

    if args.gemini:
        from buddy_proxy.gemini.provider import GeminiProvider

        gemini = GeminiProvider()
        try:
            if not provider_disabled(gemini.id):
                gemini.ensure_auth()  # 启动时校验凭证，给出清晰的配置提示
        except HTTPException as exc:
            logger.warning("gemini provider 认证未就绪: %s", exc.detail)
        providers[gemini.id] = gemini
        _gh = gemini.health()
        logger.info("Gemini provider enabled (%s / %s)",
                    _gh.get("email"), _gh.get("project_id"))
        print(f"[Gemini] Enabled ({_gh.get('email') or '未登录'} / {_gh.get('tier') or '?'})")
    else:
        print("[Gemini] Disabled (pass --gemini or GEMINI_ENABLED=1 to enable)")

    if args.antigravity:
        from buddy_proxy.antigravity.provider import AntigravityProvider

        antigravity = AntigravityProvider()
        try:
            if not provider_disabled(antigravity.id):
                antigravity.ensure_auth()  # 启动时校验凭证，给出清晰的配置提示
        except HTTPException as exc:
            logger.warning("antigravity provider 认证未就绪: %s", exc.detail)
        providers[antigravity.id] = antigravity
        _ah = antigravity.health()
        logger.info("Antigravity provider enabled (%s / %s)",
                    _ah.get("email"), _ah.get("project_id"))
        print(f"[Antigravity] Enabled ({_ah.get('email') or '未登录'} / {_ah.get('tier') or '?'})")
    else:
        print("[Antigravity] Disabled (pass --antigravity or ANTIGRAVITY_ENABLED=1 to enable)")

    if args.agy_safe:
        from buddy_proxy.agy_safe.provider import AgySafeProvider

        agy_safe = AgySafeProvider()
        try:
            if not provider_disabled(agy_safe.id):
                agy_safe.ensure_auth()
        except HTTPException as exc:
            logger.warning("agy-safe provider 认证未就绪: %s", exc.detail)
        providers[agy_safe.id] = agy_safe
        _ash = agy_safe.health()
        logger.info("AGY Safe provider enabled (accounts=%d)", _ash.get("accounts_total", 0))
        print(f"[AGY Safe] Enabled (accounts={_ash.get('accounts_total', 0)})")
    else:
        print("[AGY Safe] Disabled (pass --agy-safe or AGY_SAFE_ENABLED=1 to enable)")

    if args.kimi:
        from buddy_proxy.kimi.provider import KimiProvider

        kimi = KimiProvider()
        try:
            if not provider_disabled(kimi.id):
                kimi.ensure_auth()  # 启动时校验凭证，给出清晰的配置提示
        except HTTPException as exc:
            logger.warning("kimi provider 认证未就绪: %s", exc.detail)
        providers[kimi.id] = kimi
        _kh = kimi.health()
        logger.info("Kimi provider enabled (%s / %s)",
                    _kh.get("nickname") or _kh.get("user_id"), _kh.get("base_url"))
        print(f"[Kimi] Enabled ({_kh.get('nickname') or '未登录'} / {len(_kh.get('accounts') or [])} 个账号)")
    else:
        print("[Kimi] Disabled (pass --kimi or KIMI_ENABLED=1 to enable)")

    if args.raccoon:
        from buddy_proxy.raccoon.provider import RaccoonProvider

        raccoon = RaccoonProvider()
        try:
            if not provider_disabled(raccoon.id):
                raccoon.ensure_auth()  # 启动时校验凭证，给出清晰的配置提示
        except HTTPException as exc:
            logger.warning("raccoon provider 认证未就绪: %s", exc.detail)
        providers[raccoon.id] = raccoon
        _rh = raccoon.health()
        logger.info("Raccoon provider enabled (%s 个账号)", len(_rh.get("accounts") or []))
        print(f"[Raccoon] Enabled ({len(_rh.get('accounts') or [])} 个账号)")
    else:
        print("[Raccoon] Disabled (pass --raccoon or RACCOON_ENABLED=1 to enable)")

    if args.codex:
        from buddy_proxy.codex.provider import CodexProvider

        codex = CodexProvider()
        try:
            if not provider_disabled(codex.id):
                codex.ensure_auth()  # 启动时校验凭证，给出清晰的配置提示
        except HTTPException as exc:
            logger.warning("codex provider 认证未就绪: %s", exc.detail)
        providers[codex.id] = codex
        _ch = codex.health()
        logger.info("Codex provider enabled (%s / %s / %s)",
                    _ch.get("email"), _ch.get("plan_type"), _ch.get("accounts"))
        print(f"[Codex] Enabled ({_ch.get('email') or '未登录'} / "
              f"{_ch.get('plan_type') or '?'} / {_ch.get('accounts') or 0} 个账号)")
    else:
        print("[Codex] Disabled (pass --codex or CODEX_ENABLED=1 to enable)")

    if args.copilot:
        from buddy_proxy.copilot.provider import CopilotProvider

        copilot = CopilotProvider()
        try:
            if not provider_disabled(copilot.id):
                copilot.ensure_auth()  # 启动时校验凭证，给出清晰的配置提示
        except HTTPException as exc:
            logger.warning("copilot provider 认证未就绪: %s", exc.detail)
        providers[copilot.id] = copilot
        _cph = copilot.health()
        logger.info("Copilot provider enabled (%s 个账号 / %s 个模型 / 目录来源 %s)",
                    _cph.get("accounts"), _cph.get("models"), _cph.get("catalog_source"))
        print(f"[Copilot] Enabled ({_cph.get('accounts') or 0} 个账号 / "
              f"{_cph.get('models') or 0} 个模型)")
        _install_copilot_model_warmup(copilot)
    else:
        print("[Copilot] Disabled (pass --copilot or COPILOT_ENABLED=1 to enable)")

    if args.doubao:
        doubao = DoubaoProvider()
        providers[doubao.id] = doubao
        logger.info("Doubao provider enabled (CDP)")
        print("[Doubao] Enabled (CDP)")
    else:
        print("[Doubao] Disabled (pass --doubao or DOUBAO_ENABLED=1 to enable)")

    if args.doubaowork:
        from buddy_proxy.doubaowork.provider import DoubaoWorkProvider

        doubaowork = DoubaoWorkProvider()
        try:
            if not provider_disabled(doubaowork.id):
                doubaowork.ensure_auth()  # 启动时软校验账号池，首个请求再报 401
        except HTTPException as exc:
            logger.warning("doubaowork provider 认证未就绪: %s", exc.detail)
        providers[doubaowork.id] = doubaowork
        _dwh = doubaowork.health()
        logger.info("DoubaoWork provider enabled (纯 HTTP 多模型 / 账号 %s / 模型 %s)",
                    (_dwh.get("accounts") or {}).get("usable"), _dwh.get("models"))
        print(f"[DoubaoWork] Enabled (账号 {(_dwh.get('accounts') or {}).get('usable') or 0} 个可用 / "
              f"{_dwh.get('models') or 0} 个模型 / 纯 HTTP)")
    else:
        print("[DoubaoWork] Disabled (pass --doubaowork or DOUBAOWORK_ENABLED=1 to enable)")

    if args.dumate:
        from buddy_proxy.dumate.provider import DumateProvider

        dumate = DumateProvider()
        providers[dumate.id] = dumate
        logger.info("Dumate provider enabled (local proxy)")
        print("[DuMate] Enabled (local proxy)")
    else:
        print("[DuMate] Disabled (pass --dumate or DUMATE_ENABLED=1 to enable)")

    # Comate 与 DuMate 同为百度桌面端订阅，但目录/计费/Agent 协议完全不同：
    # DuMate 走本地 OpenAI 兼容代理，Comate 走官方客户端同款 Zulu Agent 服务。
    # 单账号 License 是本机代理的第一步落地：先从 COMATE_LICENSE / 安全保存值 /
    # Comate CLI / 运行中的 Comate.app 做只读发现，发现成功后持久化，后续重启
    # 不必开着 IDE。`ensure_auth()` 缺失只告警，首个请求再报可操作的 401。
    if args.comate:
        from buddy_proxy.comate.provider import ComateProvider

        comate = ComateProvider()
        try:
            if not provider_disabled(comate.id):
                comate.ensure_auth()
        except HTTPException as exc:
            logger.warning("comate provider 认证未就绪: %s", exc.detail)
        providers[comate.id] = comate
        _ch = comate.health()
        logger.info("Comate provider enabled (已缓存 %s 个模型 / 账号 %s)",
                    _ch.get("models_cached"), _ch.get("account_id") or "未登录")
        if _ch.get("ready"):
            print(f"[Comate] Enabled (账号 {_ch.get('account_id')}; 模型目录启动后预热)")
        else:
            print("[Comate] Enabled 但**没有登录态**，通道暂时不可用。"
                  "打开 Comate 完成登录后重启，或执行 zulu login。")
        _install_comate_model_warmup(comate)
    else:
        print("[Comate] Disabled (pass --comate or COMATE_ENABLED=1 to enable)")

    if args.joycode:
        from buddy_proxy.joycode.provider import JoyCodeProvider

        joycode = JoyCodeProvider()
        providers[joycode.id] = joycode
        _install_copilot_model_warmup(joycode)
        logger.info("JoyCode provider enabled (local proxy)")
        print("[JoyCode] Enabled (local proxy)")
    else:
        print("[JoyCode] Disabled (pass --joycode or JOYCODE_ENABLED=1 to enable)")

    if args.zcode_start:
        from buddy_proxy.providers.zcode_start import ZCodeStartPlanProvider

        zcode_start = ZCodeStartPlanProvider()
        try:
            if not provider_disabled(zcode_start.id):
                zcode_start.ensure_auth()  # 启动时校验凭证，给出清晰的配置提示
        except HTTPException as exc:
            logger.warning("zcode-start provider 认证未就绪：%s", exc.detail)
        providers[zcode_start.id] = zcode_start
        logger.info("ZCode Start Plan provider enabled (%s)", zcode_start.health().get("base_url"))
        print("[ZCode Start Plan] Enabled (glm-5.3-flash)")
    else:
        print("[ZCode Start Plan] Disabled (pass --zcode-start or ZCODE_START_ENABLED=1 to enable)")

    # DeepSeek 官方：与 ark 同款「缺配置只告警不阻断启动」——用户可能刚装好、
    # 还没来得及填 key，转发时 ensure_auth 会再报一次可操作的 401。
    if args.deepseek:
        from buddy_proxy.providers.deepseek import DeepSeekProvider

        deepseek = DeepSeekProvider()
        try:
            if not provider_disabled(deepseek.id):
                deepseek.ensure_auth()
        except HTTPException as exc:
            logger.warning("deepseek provider 认证未就绪: %s", exc.detail)
        providers[deepseek.id] = deepseek
        health = deepseek.health()
        logger.info("DeepSeek provider enabled (%s, models=%s)",
                    health.get("base_url"), ",".join(health.get("models") or []))
        print(f"[DeepSeek] Enabled (官方 API, {len(health.get('models') or [])} 个模型; "
              f"余额可查)")
    else:
        print("[DeepSeek] Disabled (pass --deepseek or DEEPSEEK_ENABLED=1 to enable)")

    # MiniMax 官方：与 deepseek 同款「缺配置只告警不阻断启动」——用户可能刚装好、
    # 还没来得及填 key，转发时 ensure_auth 会再报一次可操作的 401。
    if args.minimax:
        from buddy_proxy.providers.minimax import MiniMaxProvider

        minimax = MiniMaxProvider()
        try:
            if not provider_disabled(minimax.id):
                minimax.ensure_auth()
        except HTTPException as exc:
            logger.warning("minimax provider 认证未就绪: %s", exc.detail)
        providers[minimax.id] = minimax
        health = minimax.health()
        logger.info("MiniMax provider enabled (%s, models=%s)",
                    health.get("base_url"), ",".join(health.get("models") or []))
        print(f"[MiniMax] Enabled (官方 API, {len(health.get('models') or [])} 个模型; "
              f"Coding Plan 额度可查)")
    else:
        print("[MiniMax] Disabled (pass --minimax or MINIMAX_ENABLED=1 to enable)")

    # MiniMax Code：公开客户端 mcode-public 的设备码 OAuth 通道。与 minimax（开放平台 API
    # key）**不是**同一条链路——那边按 key 计费，这边用 OAuth token 打桌面端托管网关，
    # 吃的是 Token Plan（闲时半价）与签到积分。
    # 缺登录态同样只告警不阻断启动，转发时 ensure_auth 会再报一次可操作的 401。
    if args.minimax_code:
        from buddy_proxy.providers.minimax_code import MiniMaxCodeProvider

        minimax_code = MiniMaxCodeProvider()
        try:
            if not provider_disabled(minimax_code.id):
                minimax_code.ensure_auth()
        except HTTPException as exc:
            logger.warning("minimax-code provider 认证未就绪: %s", exc.detail)
        providers[minimax_code.id] = minimax_code
        health = minimax_code.health()
        logger.info("MiniMax Code provider enabled (%s, models=%s)",
                    health.get("base_url"), ",".join(health.get("models") or []))
        print(f"[MiniMax Code] Enabled (设备码 OAuth → 托管网关, "
              f"{len(health.get('models') or [])} 个模型; 签到/免费积分看 /ui 福利页)")
    else:
        print("[MiniMax Code] Disabled (pass --minimax-code or MINIMAX_CODE_ENABLED=1 to enable)")

    # Google AI Studio：API key 计费通道，与 deepseek 同款「缺配置只告警不阻断」。
    #
    # 注册的是 ``aistudio_proxy`` 那个壳（id 纯净的 ``aistudio``），不是
    # ``aistudio`` 包里直接定义的那个类：前者与后者转发行为完全一致，但
    # 包名不会让 ``_resolve_auto`` 把裸名 ``gemini-4-*`` 匹配过来。
    if args.aistudio:
        from buddy_proxy.aistudio_proxy import AIStudioProvider

        aistudio = AIStudioProvider()
        try:
            if not provider_disabled(aistudio.id):
                aistudio.ensure_auth()
        except HTTPException as exc:
            logger.warning("aistudio provider 认证未就绪: %s", exc.detail)
        providers[aistudio.id] = aistudio
        _gapi = aistudio.health()
        logger.info("Gemini API provider enabled (%s, key=%s, models=%s)",
                    _gapi.get("base_url"), _gapi.get("key_fingerprint"),
                    ",".join(_gapi.get("models") or []))
        print(f"[Gemini API] Enabled (AI Studio, {len(_gapi.get('models') or [])} 个模型; "
              f"key {_gapi.get('key_fingerprint') or '未配置'})")
    else:
        print("[Gemini API] Disabled (pass --aistudio or AISTUDIO_ENABLED=1 to enable)")

    # yuntoken 网关：与 deepseek 同款直通型通道，缺配置只告警不阻断启动——
    # 用户可能刚装好、还没来得及填 key/基址，转发时 ensure_auth 会再报一次
    # 可操作的 401。模型表来自上游，启动阶段不拉（拉失败不该拖慢启动）。
    if args.yuntoken:
        from buddy_proxy.providers.yuntoken import YuntokenProvider

        yuntoken = YuntokenProvider()
        try:
            if not provider_disabled(yuntoken.id):
                yuntoken.ensure_auth()
        except HTTPException as exc:
            logger.warning("yuntoken provider 认证未就绪: %s", exc.detail)
        providers[yuntoken.id] = yuntoken
        health = yuntoken.health()
        logger.info("Yuntoken provider enabled (%s)", health.get("base_url") or "未配置基址")
        print(f"[yuntoken] Enabled (网关 {health.get('base_url') or '未配置'}; "
              f"模型目录来自上游)")
    else:
        print("[yuntoken] Disabled (pass --yuntoken or YUNTOKEN_ENABLED=1 to enable)")

    # 配置驱动的通用下游中继：~/.buddy-proxy/generic_relays.json 里每个 relay
    # 注册成一个独立 provider。代码只提供机制，不内置任何地址/模型/凭据。
    from buddy_proxy.providers.generic_relay import build_generic_relay_providers

    for generic_relay in build_generic_relay_providers():
        try:
            if not provider_disabled(generic_relay.id):
                generic_relay.ensure_auth()
        except HTTPException as exc:
            logger.warning("generic relay %s auth not ready: %s", generic_relay.id, exc.detail)
        providers[generic_relay.id] = generic_relay
        health = generic_relay.health()
        logger.info(
            "generic relay enabled (%s, wire=%s, models=%s)",
            generic_relay.id,
            health.get("wire_api"),
            ",".join(health.get("models") or []),
        )
        print(
            f"[generic-relay] Enabled {generic_relay.id} ({generic_relay.config.wire_api}; "
            f"{len(health.get('models') or [])} 个静态模型)"
        )

    # kiro：AWS CodeWhisperer 直连。与 yuntoken 同款——缺登录只告警不阻断启动
    # （用户可能刚装好还没登录，转发时 ensure_auth 会再报一次可操作的 401）。
    if args.qwenpc:
        from buddy_proxy.qwenpc.provider import QwenpcProvider

        qwenpc = QwenpcProvider()
        providers[qwenpc.id] = qwenpc
        health = qwenpc.health()
        logger.info("qwenpc provider enabled (models=%s)", ",".join(health.get("models") or []))
        # 注意：启动时不抓 JWT——那会拉起千问 App，副作用太重。首个请求时按需取。
        print(f"[qwenpc] Enabled ({len(health.get('models') or [])} 个模型; "
              f"凭证在首个请求时按需获取)")
    else:
        print("[qwenpc] Disabled (pass --qwenpc or QWENPC_ENABLED=1 to enable)")

    if args.loomy:
        from buddy_proxy.loomy.provider import LoomyProvider

        loomy = LoomyProvider()
        try:
            if not provider_disabled(loomy.id):
                loomy.ensure_auth()  # 校验登录态 + 预热模型目录，给出清晰提示
        except HTTPException as exc:
            logger.warning("loomy provider 认证未就绪: %s", exc.detail)
        providers[loomy.id] = loomy
        _lh = loomy.health()
        logger.info("Loomy provider enabled (%s / %s 个模型)",
                    _lh.get("base_url"), _lh.get("models"))
        print(f"[Loomy] Enabled ({_lh.get('models')} 个模型; "
              f"账号 {_lh.get('account') or '未登录'})")
    else:
        print("[Loomy] Disabled (pass --loomy or LOOMY_ENABLED=1 to enable)")

    if args.codearts:
        from buddy_proxy.codearts.provider import CodeArtsProvider

        codearts = CodeArtsProvider()
        try:
            if not provider_disabled(codearts.id):
                codearts.ensure_auth()
        except HTTPException as exc:
            logger.warning("codearts provider 认证未就绪: %s", exc.detail)
        providers[codearts.id] = codearts
        _cah = codearts.health()
        print(f"[CodeArts] Enabled ({len(_cah.get('accounts') or [])} 个账号 / "
              f"{_cah.get('models')} 个模型)")
    else:
        print("[CodeArts] Disabled (pass --codearts or CODEARTS_ENABLED=1 to enable)")

    if args.inkstone:
        from buddy_proxy.inkstone.provider import InkstoneProvider

        inkstone = InkstoneProvider()
        try:
            if not provider_disabled(inkstone.id):
                inkstone.ensure_auth()  # 校验登录态 + 预热模型目录，给出清晰提示
        except HTTPException as exc:
            logger.warning("inkstone provider 认证未就绪: %s", exc.detail)
        providers[inkstone.id] = inkstone
        _ih = inkstone.health()
        logger.info("Inkstone provider enabled (%s / %s 个模型)",
                    _ih.get("base_url"), _ih.get("models"))
        if _ih.get("account"):
            print(f"[Inkstone] Enabled ({_ih.get('models')} 个模型; "
                  f"账号 {_ih.get('account')})")
        else:
            # 登录必须由用户显式触发；服务启动时绝不自动弹出浏览器。
            print("[Inkstone] Enabled 但**没有登录态**，通道暂时不可用。")
            _print_inkstone_login_guide()
    else:
        print("[Inkstone] Disabled (pass --inkstone or INKSTONE_ENABLED=1 to enable)")

    if args.kiro:
        from buddy_proxy.kiro.provider import KiroProvider

        kiro = KiroProvider()
        try:
            if not provider_disabled(kiro.id):
                kiro.ensure_auth()
        except HTTPException as exc:
            logger.warning("kiro provider 认证未就绪: %s", exc.detail)
        providers[kiro.id] = kiro
        health = kiro.health()
        logger.info("Kiro provider enabled (accounts=%s)", health.get("accounts"))
        _install_kiro_model_warmup(kiro)
        print(f"[kiro] Enabled ({health.get('accounts')} 个账号; "
              f"模型目录启动时自动预热)")
    else:
        print("[kiro] Disabled (pass --kiro or KIRO_ENABLED=1 to enable)")

    from buddy_proxy.runninghub.provider import RunningHubProvider

    runninghub = RunningHubProvider()
    providers[runninghub.id] = runninghub

    # 版本检测轮询：与 provider 无关（纯本地 git），无条件挂上。
    _install_release_poll()

    if args.trae:
        from buddy_proxy.trae.provider import TraeProvider

        # 主通道钉死 CN：海外版由下面条件注册的 traeintl 独立承担（各自 id、
        # 各自额度卡）。TRAE_REGION 只作 login / legacy 凭据的默认区域回退，
        # 不再切换主通道——否则会与 traeintl 重复出两个海外通道。
        trae = TraeProvider(region="cn")
        providers[trae.id] = trae
        logger.info("Trae provider enabled")
        print("[Trae] Enabled")

        # 海外通道（有 global 区账号时启用）：chat 网关 / 模型目录 / 额度口径
        # 全按 global，无签到。条件注册见 intl_provider.intl_enabled()。
        from buddy_proxy.trae.intl_provider import TraeIntlProvider, intl_enabled
        if intl_enabled():
            trae_intl = TraeIntlProvider()
            try:
                if not provider_disabled(trae_intl.id):
                    trae_intl.ensure_auth()  # 同 qoderintl：认证未就绪只告警不拦注册
            except HTTPException as exc:
                logger.warning("traeintl provider 认证未就绪: %s", exc.detail)
            providers[trae_intl.id] = trae_intl
            logger.info("Trae 海外版 provider enabled")
            print("[Trae Intl] Enabled (traeintl/*)")

        # PAT 独立通道（配置了 TRAE_PAT_BEARER 时启用）：服务账号的扩展模型目录，
        # 与个人 trae 通道分开路由/计额（/ui 额度 Tab 各自展示）
        from buddy_proxy.trae.pat import pat_enabled
        if pat_enabled():
            from buddy_proxy.trae.pat_provider import TraePatProvider

            trae_pat = TraePatProvider()
            try:
                if not provider_disabled(trae_pat.id):
                    trae_pat.ensure_auth()  # 本地配置校验 + 拉起后台凭证自愈循环
            except HTTPException as exc:
                logger.warning("trae PAT provider 认证未就绪: %s", exc.detail)
            providers[trae_pat.id] = trae_pat
            logger.info("Trae PAT provider enabled")
            print("[Trae PAT] Enabled (traepat/*)")
    else:
        print("[Trae] Disabled (pass --trae or TRAE_ENABLED=1 to enable)")

    # codebuddy 海外通道（有 global 区账号时启用）：与 CN 共用同一账号 store
    #（账号落 region 标），只是换 host 登录/转发——www.codebuddy.ai 与
    # copilot.tencent.com 的 /v2/plugin 协议逐字节同构。条件注册见
    # codebuddy_provider.intl_provider.intl_enabled()。codebuddy 主通道
    # 常开（默认 provider），故这里无条件尝试检测，不挂在某个 flag 下。
    from buddy_proxy.codebuddy_provider.intl_provider import (
        CodeBuddyIntlProvider,
        intl_enabled as _cb_intl_enabled,
    )
    if _cb_intl_enabled():
        cb_intl = CodeBuddyIntlProvider()
        try:
            if not provider_disabled(cb_intl.id):
                cb_intl.ensure_auth()  # 同 qoderintl/traeintl：认证未就绪只告警不拦注册
        except HTTPException as exc:
            logger.warning("codebuddyintl provider 认证未就绪: %s", exc.detail)
        providers[cb_intl.id] = cb_intl
        logger.info("CodeBuddy 海外版 provider enabled")
        print("[CodeBuddy Intl] Enabled (codebuddyintl/*)")

    # 管理页设置文件里的兜底通道优先于 CLI/环境变量（UI 改动跨重启生效）
    if saved_settings.get("default_provider"):
        saved_default = normalize_default_model(saved_settings["default_provider"])
        # 两处配置不一致时必须喊出来。这个覆盖是**静默**的：plist/proxy.sh 里写着
        # ``--default-provider trae``、settings.json 里写着 codebuddy 时，实际生效的
        # 永远是后者，而启动横幅上只看得到结果、看不出「CLI 那份被丢掉了」。
        # 2026-10-21 排查「切不到模型」时正是被这处不一致带偏过。
        if args.default_provider and args.default_provider != saved_default:
            logger.warning(
                "default-provider 不一致：CLI/环境变量为 '%s'，settings.json 为 '%s'；"
                "按「管理页设置优先」采用后者。请把启动参数也改成 '%s'，否则两处会持续漂移。",
                args.default_provider, saved_default, saved_default,
            )
        args.default_provider = saved_default

    # 校验兜底通道：必须是 codebuddy 或已启用的 provider id
    if (args.default_provider != "codebuddy"
            and (args.default_provider not in providers or provider_disabled(args.default_provider))):
        logger.warning(
            "default-provider '%s' 未启用，回退为 codebuddy（已注册: %s）",
            args.default_provider, list(providers) or "无",
        )
        args.default_provider = "codebuddy"
    print(f"[Router] Default provider: {args.default_provider}")

    # 创建全局状态
    # 默认模型：CLI --default-model 提供初始值；设置文件里已有的值优先
    default_model = normalize_default_model(args.default_model or "")
    if "default_model" in saved_settings:
        default_model = normalize_default_model(saved_settings.get("default_model") or "")
    if default_model and "default_model" not in saved_settings:
        settings_mod.save_settings({"default_model": default_model})
    if default_model:
        print(f"[Default Model] {default_model} (settings: {settings_mod.settings_path()})")
    print(f"[State] {state_path}")

    # 已停用模型：settings.json 持久化的 "provider/model" 列表，命中即拒绝转发
    disabled_models = {
        settings_mod.model_key(*k.split("/", 1)) if "/" in k else settings_mod.model_key("codebuddy", k)
        for k in (saved_settings.get("disabled_models") or [])
        if isinstance(k, str) and k.strip()
    }
    if disabled_models:
        print(f"[Disabled Models] {len(disabled_models)} 个已停用: {', '.join(sorted(disabled_models))}")

    # 隐藏模型：只从模型目录与管理页摘除，直接点名仍可调用。与 disabled_models
    # 同用 provider/裸名口径，避免 qoder 这类目录 id 自带 provider 前缀时写出双前缀。
    hidden_models = {
        settings_mod.model_key(*k.split("/", 1)) if "/" in k else settings_mod.model_key("codebuddy", k)
        for k in (saved_settings.get("hidden_models") or [])
        if isinstance(k, str) and k.strip()
    }
    if hidden_models:
        print(f"[Hidden Models] {len(hidden_models)} 个已隐藏: {', '.join(sorted(hidden_models))}")

    # 整通道停用：settings.json 的 provider id 列表，命中通道转发 403、/ui 各处
    # 隐藏或置灰（模型页开关写入，用户 2026-10-06 需求）
    disabled_providers = settings_mod.configured_disabled_providers(saved_settings, providers)
    if disabled_providers:
        print(f"[Disabled Providers] {len(disabled_providers)} 个通道已停用: "
              f"{', '.join(sorted(disabled_providers))}")

    # 会话轮转：settings.json 的 provider id 列表，命中通道按显式会话标识轮转账号
    # （与负载均衡互斥，同时出现时会话轮转优先）。缺省空集 = 全部照旧。
    session_rotation = {
        k.strip() for k in (saved_settings.get("session_rotation") or [])
        if isinstance(k, str) and k.strip()
    }
    if session_rotation:
        print(f"[Session Rotation] {len(session_rotation)} 个通道按会话轮转账号: "
              f"{', '.join(sorted(session_rotation))}")

    # 负载均衡：settings.json 的 provider id 列表，命中通道改为按剩余额度加权
    # 轮转（额度页开关写入，用户 2026-11-10 需求）。缺省空集 = 全部照旧。
    load_balance = {
        k.strip() for k in (saved_settings.get("load_balance") or [])
        if isinstance(k, str) and k.strip()
    } - session_rotation
    if load_balance:
        print(f"[Load Balance] {len(load_balance)} 个通道按剩余额度轮转: "
              f"{', '.join(sorted(load_balance))}")

    # 手动禁用的账号：settings.json 的 "provider:account_id" 键列表，命中账号
    # 转发选号时剔除（管理页账号卡片「临时下线」）。缺省空集 = 无禁用。
    disabled_accounts = {
        k.strip() for k in (saved_settings.get("disabled_accounts") or [])
        if isinstance(k, str) and k.strip() and ":" in k
    }
    if disabled_accounts:
        print(f"[Disabled Accounts] {len(disabled_accounts)} 个账号已临时下线: "
              f"{', '.join(sorted(disabled_accounts))}")

    # 限时可用模型：settings.json 的 {"provider/model": {"windows": [["HH:MM","HH:MM"],...]}}，
    # 窗口外拒绝转发。键规范化 + 窗口校验，非法窗口丢弃、空窗口不入表。
    model_schedules: dict[str, list] = {}
    raw_schedules = saved_settings.get("model_schedules")
    if isinstance(raw_schedules, dict):
        for raw_key, value in raw_schedules.items():
            if not (isinstance(raw_key, str) and raw_key.strip()):
                continue
            key = (settings_mod.model_key(*raw_key.split("/", 1)) if "/" in raw_key
                   else settings_mod.model_key("codebuddy", raw_key))
            windows = value.get("windows") if isinstance(value, dict) else value
            normalized = settings_mod.normalize_windows(windows)
            if normalized:
                model_schedules[key] = normalized
    if model_schedules:
        print(f"[Model Schedules] {len(model_schedules)} 个限时模型: "
              f"{', '.join(sorted(model_schedules))}")

    # 候选上游顺序：settings.json 的 {"provider/model": ["zcode/glm-5.3", ...]}，
    # 命中时按序尝试、未提交即失败才换下一个（见 forward.py）。键归一成 model_key
    # 口径；通道未启用的目标直接丢弃并告警——留着只会变成一条永远被静默跳过的条目。
    model_order: dict[str, list[str]] = {}
    raw_order = saved_settings.get("model_order")
    if isinstance(raw_order, dict):
        for raw_key, value in raw_order.items():
            if not (isinstance(raw_key, str) and raw_key.strip()):
                continue
            key = settings_mod.normalize_order_key(raw_key)
            targets = []
            for target in settings_mod.normalize_order(value):
                pid = target.split("/", 1)[0] if "/" in target else "codebuddy"
                if pid != "codebuddy" and pid not in providers:
                    print(f"[Model Order] {key} 的目标 {target} 通道未启用，已忽略")
                    continue
                targets.append(target)
            if key and targets:
                model_order[key] = targets
    if model_order:
        print(f"[Model Order] {len(model_order)} 个模型配置候选顺序: "
              f"{', '.join(sorted(model_order))}")

    # 模型目录刷新结果回灌：上次「↻ 重新拉取」成功落盘的目录（状态目录的
    # refreshed_models.json）在启动时就灌回各 provider，重启后 /v1/models
    # 仍是刷新过的列表，不再回到静态底表（2026-12-27 owner 反馈）。没有快照/
    # 文件损坏的通道原样保持静态底表，绝不因回灌失败拦启动。
    from buddy_proxy.web.ui.models_api import restore_refreshed_models

    restored_snapshots = restore_refreshed_models(providers)
    if restored_snapshots:
        print(f"[Model Snapshots] 已从本地快照恢复 {restored_snapshots} 个通道的刷新模型目录")

    # 按模型的思考强度 / 上下文窗口默认值：settings.json 的
    # {"provider/model": {"effort": ..., "window": ...}}。缺省空 = 全部保持原行为。
    model_defaults_cfg = settings_mod.model_defaults(saved_settings)
    if model_defaults_cfg:
        print(f"[Model Defaults] {len(model_defaults_cfg)} 个模型配置了思考强度/上下文窗口默认值")

    metrics = MetricsCollector(args.log_file.parent / "metrics.jsonl")
    if "raccoon" in providers:
        # 风控窗口按 24h 滑动，不能只记本进程生命周期；重启时从同一份请求
        # 日志恢复，否则 TPM / 5 分钟短窗和轮转顺序每次重启都被清零。启动一次，
        # 不在热路径扫盘。（日窗口默认已关闭，回灌对短窗仍必要。）
        from .raccoon import failover as raccoon_failover

        since = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
        until = time.strftime("%Y-%m-%d", time.localtime())
        try:
            raccoon_failover.restore_usage(metrics._logs_in_range(since, until))
        except Exception:  # noqa: BLE001 — 回灌失败不能拦启动
            print("[raccoon] 用量回灌失败，本次按空预算启动", file=sys.stderr)

    _state.proxy_state = ProxyState(
        client=client,
        mock_dir=args.mock_dir,
        log_file=args.log_file,
        enable_desensitize=args.desensitize,
        enable_optimize_context=args.optimize_context,
        verbose_llm=args.verbose_llm,
        logger=logger,
        json_logger=json_logger,
        providers=providers,
        default_provider=args.default_provider,
        default_model=default_model or None,
        disabled_models=disabled_models,
        hidden_models=hidden_models,
        disabled_providers=disabled_providers,
        load_balance=load_balance,
        session_rotation=session_rotation,
        disabled_accounts=disabled_accounts,
        input_limits=settings_mod.input_limits(saved_settings),
        model_defaults=model_defaults_cfg,
        model_schedules=model_schedules,
        model_order=model_order,
        metrics=metrics,
        interactive_login=args.login,
    )
    # 打卡管理器要引用 state 本身，构造后挂上
    _state.proxy_state.benefits = BenefitsManager(
        args.log_file.parent / "checkin.jsonl", _state.proxy_state
    )
    _state.proxy_state.write_log(
        "startup",
        host=args.host,
        port=args.port,
    )
    logger.info(
        "Runtime: app_version=%s system_version=%s python_version=%s machine=%s",
        _state.proxy_state.runtime_info["app_version"],
        _state.proxy_state.runtime_info["system_version"],
        _state.proxy_state.runtime_info["python_version"],
        _state.proxy_state.runtime_info["machine"],
    )

    # 启动信息输出到 stdout
    print(f"CodeBuddy proxy listening on http://{args.host}:{args.port}")
    print("Endpoints: /ui /v1/models /v1/chat/completions /v1/responses /v1/messages /health")
    print(f"Admin UI: http://127.0.0.1:{args.port}/ui")

    # 同时记录到日志
    logger.info(f"CodeBuddy proxy listening on http://{args.host}:{args.port}")
    logger.info("Endpoints: /ui /v1/models /v1/chat/completions /v1/responses /v1/messages /health")

    # 生命周期诊断（2026-12-26「莫名重启」排查遗留）：启动/信号/退出各落一行
    # 到 ~/.buddy-proxy/logs/lifecycle.jsonl，不受外置 SSD 挂载影响。
    # 必须早于 uvicorn.Server.run()——run() 里会注册 SIGTERM/SIGINT 处理器。
    lifecycle_diag.install_atexit_diagnostics()
    lifecycle_diag.install_excepthook()
    lifecycle_diag.install_server_hook()
    lifecycle_diag.record_start(host=args.host, port=args.port)

    # 启动 uvicorn
    exit_reason = "uvicorn_returned"
    try:
        config = uvicorn.Config(
            app, host=args.host, port=args.port, log_level="warning",
            # SIGTERM 后给 in-flight 流 30s 排空（kimi cli 的长会话流常见
            # 1~3 分钟，30s 覆盖大多数；超时仍未完成的按 uvicorn 语义截断）。
            # proxy.sh cmd_stop 的等待窗口与此对齐（45s），别再 10s 就 kill -9。
            timeout_graceful_shutdown=30,
        )
        # 生命周期 diag：install_server_hook 在 import 期包了 uvicorn.Server.__init__，
        # 每个实例构造出来就自带「收到信号先写 lifecycle 日志」的 handle_exit。
        # 这样下面仍然是 `uvicorn.Server(config).run(...)` 的字面形式
        # （tests/test_restart_gap.py 断言预 bind 的 socket 必须交给 Server.run）。
        uvicorn.Server(config).run(sockets=[server_sock] if server_sock is not None else None)
    except BaseException as exc:  # noqa: BLE001 - 先留证再原样抛出
        exit_reason = f"exception:{type(exc).__name__}"
        raise
    finally:
        # uvicorn 优雅关闭完会把捕获到的信号 `signal.raise_signal` 重放（进程
        # 以信号方式终止），atexit 在这种路径上不会跑——这里显式补一条 exit，
        # 配合 proxy.sh watcher 的 launcher_exit 一起看，谁先谁后一目了然。
        try:
            lifecycle_diag.record_exit(exit_reason, None)
        except Exception:  # noqa: BLE001 - 诊断不能反过来妨碍退出
            pass
        # 会话内（非 persist）兜底拉起的 dumate-main-server 随本进程退出而清理，
        # 不留孤儿 Go 进程占着端口/凭据（BUDDY_DUMATE_STANDALONE=persist 时不清理）。
        try:
            from buddy_proxy.dumate import standalone

            standalone.shutdown_standalone()
        except Exception:  # noqa: BLE001 - 关停清理绝不该反过来让进程退不出
            logger.debug("dumate standalone shutdown failed", exc_info=True)


if __name__ == "__main__":
    main()
