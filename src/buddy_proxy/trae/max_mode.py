"""Trae Max 模式：目录解析、静态兜底、全局开关、请求注入。

上游 ``get_detail_param`` 目录（CN 与海外同构）每条模型带：

- ``display_config.max_mode``：bool，该模型是否支持 Max 模式；
- ``context_window_tokens.dev``：默认档输入窗口；
- ``context_window_tokens.max``：Max 档输入窗口（``max_mode=False`` 时通常缺失）。

请求级开关：转发时在请求体顶层加 ``is_max_mode: true``（参考社区实现
traework2api / TraeWorkAssistant 实测，2026-11-25 复核）即走 Max 档。

强耦合不变量（**窗口声明 与 is_max_mode 必须一致**）：

- 对外声明的 ``context_window`` 取自 context_guard，它按此窗口预检截断；
- 若声明 1M 但请求没开 ``is_max_mode``，守卫放行 1M 却打到上游 dev 墙
  （116k/200k）→ 上游 400 原样透传，比不声明更糟；
- 因此本模块一个决策点同时驱动两件事：``models()`` 声明哪个窗口、转发时
  注不注入 ``is_max_mode``。

决策：``supports_max_mode`` 的模型，**全局开关开启时默认走 Max**（声明 max
窗口、注入 ``is_max_mode``），关闭时走 dev（声明 dev 窗口、不注入）。不支持
的模型无论开关都不注入。全局开关可在管理页 / ``settings.json`` 关掉。

扣费说明：上游按实际输入 token 计费，不按窗口保底——开 Max 只抬天花板，不
会凭空多扣到 1M。客户端（如 DSH）若设了更紧的硬压缩上限（如 256k），实际
输入与扣费都被它锁死，开 Max 只是让这 256k 能完整通过 dev 墙。

## 目录的 1M 是虚报，声明必须经 MEASURED_MAX_WINDOW 封顶（2026-11-26 实测）

上面「Max 档 = 1M」是**目录自己写的**，逐账号实测并不成立：

- ``is_max_mode`` 开/关对真实上限**毫无影响**：同一账号、同一 ~223k token 请求，
  ``max=False`` 与 ``max=True`` 在每个临界点上同过同拒；
- 真实上限**按账号浮动**：~257k token 的请求，用户401998 始终能过，Ethan1 先
  4026 后又能过（上游按负载分档），另两个号固定 4026；deepseek-v4.1-flash 实测
  到 385k 仍成功。

所以注入照旧（不注入万一哪天真生效反而亏），但**对外声明的窗口封顶在实测
最大成功值**：DSH 按声明值决定何时压缩、context_guard 按它预检截断，声明 1M
等于这两道保护全部失效——这正是 4026 的根因。遇到窗口更大的账号最多是「少
声明」（守卫截早一点），不会报错；撞 4026 时另有兜底（归账号级、换号重试、
按 (账号, 模型) 短跳过，见 provider._is_context_overflow）。

## dev 档也有两套封顶值（2026-12-27 补）

``MEASURED_MAX_WINDOW`` 只管 max 档；**dev（默认档）另收 256k**
（``MEASURED_DEV_WINDOW``）。起因：v5 的 ``solo_agent`` 体系目录把 dev 写成
350k（kimi-k3.2-flash 等，见 2026-12-27 本机 model_list_map），而 2026-11-26 的
4026 实测里 glm-5.4 在 ~230k 就有账号撞墙、~257k 才部分账号能过——dev 若按
350k 声明，关 Max 时守卫（350k×0.88≈308k）仍然放空，4026 照旧。dev 收 256k、
max 收 384k，两个封顶分开写，别合并回一个 `_cap`。
"""

from __future__ import annotations

from typing import Any

#: settings.json 里的全局开关键；缺省 True（默认开 Max，见模块 docstring）。
SETTING_KEY = "trae_max_mode"

#: 该请求级字段名由上游契约决定（2026-11-25 复核社区实现），改了会让 Max 失效。
UPSTREAM_FIELD = "is_max_mode"

#: 静态兜底表（按区域）：模型对外 id（小写） -> (dev_window, max_window)。
#:
#: 只列 ``max_mode=true 且 max > dev`` 的模型——开 Max 才真正扩窗；
#: ``max == dev`` 的（如 gpt-5.2 / kimi-k2.5）开了只可能变贵不扩窗，一律不收录。
#: 目录刷新成功后 ``_discovered`` 覆盖这些值；这张表只为「还没刷新目录 / 离线
#: 启动」时让 /v1/models 有正确窗口 + 守卫能工作。
#:
#: 数据来源：2026-11-25 实测抓 CN/SG 网关 get_detail_param 全量 dump。
MAX_MODE_TABLES: dict[str, dict[str, tuple[int, int]]] = {
    "cn": {
        "deepseek-v4-pro-official": (116000, 1000000),
        "doubao-seed-2.1-pro": (256000, 1000000),
        "doubao-seed-evolving": (256000, 1000000),
        "deepseek-v4.1-flash": (116000, 1000000),
        "glm-5.2": (116000, 1000000),
        "glm-5.3": (116000, 1000000),
        "glm-5.3-flash": (116000, 1000000),
        "glm-5.3-flashx": (116000, 1000000),
        "glm-5.4": (116000, 1000000),
        "kimi-k3": (200000, 1000000),
        "kimi-k3.1-pro": (200000, 1000000),
        "kimi-k3.1-pro-highspeed": (200000, 1000000),
        "mimo-v2.6-flash": (200000, 981504),
        "mimo-v2.6-pro": (200000, 981504),
        "minimax-m3": (116000, 1000000),
        "minimax-m3.1-flash": (116000, 1000000),
        "qwen3.8-flash": (200000, 1000000),
        "qwen3.8-max": (200000, 1000000),
        "qwen4-max": (200000, 1000000),
        "step-5": (116000, 1000000),
    },
    "global": {
        "deepseek-v4-flash-0731": (200000, 1000000),
        "deepseek-v4-pro-0813": (200000, 1000000),
        "deepseek-v4.1-flash": (200000, 1000000),
        "gemini-3-flash-premium": (200000, 1000000),
        "gemini-3.1-pro": (200000, 1000000),
        "gemini-4-neon": (968000, 1000000),
        "glm-5.2": (200000, 1000000),
        "gpt-5.4": (272000, 1000000),
        "gpt-5.5": (272000, 1000000),
        "gpt-5.6-luna": (272000, 1000000),
        "gpt-5.6-sol": (272000, 1000000),
        "gpt-5.6-terra": (272000, 1000000),
        "gpt-6-astra": (272000, 1000000),
        "gpt-6-luna": (272000, 1000000),
        "gpt-6-sol": (272000, 1000000),
        "gpt-6.1-sol": (272000, 1000000),
        "gpt-6.1-terra": (272000, 1000000),
        "gpt-6.2-astra": (272000, 1000000),
        "gpt-6.2-sol": (272000, 1000000),
        "kimi-k2.7-code": (200000, 1000000),
        "kimi-k3": (200000, 1000000),
        "minimax-m3": (200000, 1000000),
    },
}

def max_mode_enabled() -> bool:
    """全局开关是否开启（默认 True）。每次现读 settings.json，管理页热改即时生效。"""
    try:
        from buddy_proxy.core import settings as _settings

        return bool(_settings.load_settings().get(SETTING_KEY, True))
    except Exception:  # noqa: BLE001 - 读设置失败不阻断转发，按默认开处理
        return True


def static_windows(region_key: str, model: str) -> tuple[int, int] | None:
    """静态兜底窗口 (dev, max)；不支持或未收录返回 None。

    ``model`` 由调用方先按 MODEL_MAP 解析到内部名（小写）再传入——别名跟随
    内部名的 Max 能力，解析在 provider 层做，避免本模块镜像一份 MODEL_MAP
    （解耦，也防两张表漂移）。
    """
    key = (model or "").strip().lower()
    if not key:
        return None
    table = MAX_MODE_TABLES.get((region_key or "cn").strip().lower()) or {}
    pair = table.get(key)
    return pair if pair else None


def supports_max_mode(region_key: str, model: str) -> bool:
    """该模型是否支持 Max 模式（静态兜底口径；目录发现的运行时值走 discovered）。"""
    return static_windows(region_key, model) is not None


#: 对外声明的窗口上限（实测）。目录与静态表把 Max 档写成 1M，但 2026-11-26
#: 逐账号实测：glm-5.4 部分账号 ~230k 就 4026，deepseek-v4.1-flash 实测到 385k；
#: 且 ``is_max_mode`` 开/关对上限**毫无影响**（临界点上同过同拒），真实上限
#: 按账号浮动。声明虚高的代价是下游（DSH 压缩时机、context_guard 预检）都按
#: 1M 算，等于没有保护。取实测见过的最大成功值（385k）向下取整到 384k 封顶；
#: 真遇到窗口更大的账号，最多是「少声明」——守卫按 384k 截断，不会报错。
MEASURED_MAX_WINDOW = 384_000

#: **dev（默认档）** 的封顶。2026-12-27 补：v5 的 solo_agent 体系目录把 dev
#: 写成 350k（kimi-k3.2-flash 等），而 2026-11-26 的 4026 实测里 glm-5.4 在
#: ~230k 就有账号撞墙。这里取 2026-11-26 实测的「~257k 部分账号能过」这档
#: 向下取整 256k：比它更松的 dev 值（350k）一律收到 256k，比它紧的
#: （116k / 200k）原样保留。**只封 dev，不封 max 档**——max 走
#: MEASURED_MAX_WINDOW（384k）。
MEASURED_DEV_WINDOW = 256_000


def _cap(window: int) -> int:
    """Max 档封顶（见 MEASURED_MAX_WINDOW）。"""
    return min(window, MEASURED_MAX_WINDOW)


def _cap_dev(window: int) -> int:
    """dev 档封顶（见 MEASURED_DEV_WINDOW）。

    dev 与 max 分开封顶是 2026-12-27 修的一个洞：原实现让 dev 也过 ``_cap``
    （384k），solo_agent 的 dev=350k 原样放行；而 glm-5.4/kimi-k3.2-flash 的
    4026 实测上限是 ~230-257k，等于「关 Max 时守卫其实也放空」（350k×0.88
    ≈ 308k > 256k 的实测墙）。dev 收 256k 后开关关也守得住；开 Max 的
    ``discovered`` 分支（``context_window`` 取 solo_agent dev=350k）同样受益。
    """
    return min(window, MEASURED_DEV_WINDOW)


def effective_window(
    region_key: str,
    model: str,
    *,
    discovered: dict[str, Any] | None = None,
    enabled: bool | None = None,
) -> tuple[int, bool]:
    """决定本模型对外声明的上下文窗口 与 是否注入 is_max_mode。

    返回 ``(context_window, inject_max_mode)``：

    - 目录发现（``discovered``）优先：若带 ``max_mode`` 字段，按它裁决。
      ``max_mode=True`` 且有 ``max_window`` → 开关注入、声明 max；关或无 max
      → 声明 dev / 不注入。
    - 否则查静态兜底表。
    - 都不命中 → 返回 ``(None, False)``（不声明窗口、不注入；守卫跳过，让上游
      自己裁决，与改动前行为一致，不引入新故障）。

    **无 discovered 与 有 discovered 是两套「上限」**：静态兜底表（
    MAX_MODE_TABLES）是人工核过的旧表，只在目录刷新拿不到 discovered 时兜底；
    有 discovered（目录真值）时只用它自己的 dev / max + 封顶，不再叠加静态表。
    封顶：dev 经 ``_cap_dev``（256k），max 经 ``_cap``（384k）。max 档常是目录
    写的 1M，封顶差异决定了「声明窗口 = 守卫预检窗口 = 实际请求档位」三者
    一致（见模块 docstring 的强耦合不变量）。

    ``enabled`` 允许调用方注入开关值（测试 / 避免重复读文件），缺省现读。
    """
    if enabled is None:
        enabled = max_mode_enabled()

    # 0. 别名归一：调用方可能直接传对外 id（如 deepseek-v4-flash-official），
    # 静态表却按内部名（deepseek-v4-flash）收录——provider 那几处调用已经先
    # map_model_for 过了，但 direct caller（含测试/新入口）不归一就永远查不到
    # 静态兜底。这里自己归一一次，避免「有的调用方忘了」这类静默不一致。
    resolved = _resolve_alias(region_key, model)

    # 1. 目录发现值优先（运行时真值）
    info = discovered or {}
    disc_max_mode = info.get("max_mode")
    if disc_max_mode is not None:
        dev_w = info.get("context_window")
        max_w = info.get("max_window")
        if disc_max_mode and isinstance(max_w, int) and max_w > 0 and enabled:
            return (_cap(max_w), True)
        if isinstance(dev_w, int) and dev_w > 0:
            return (_cap_dev(dev_w), False)
        return (None, False)

    # 2. 静态兜底
    static = static_windows(region_key, resolved)
    if static is not None:
        dev_w, max_w = static
        if enabled and isinstance(max_w, int) and max_w > dev_w:
            return (_cap(max_w), True)
        return (_cap_dev(dev_w), False)

    return (None, False)


def _resolve_alias(region_key: str, model: str) -> str:
    """对外 id → 内部名（小写）；查不到原样返回。查表失败不阻断（返回原值）。"""
    key = (model or "").strip().lower()
    if not key:
        return key
    try:
        from . import config as _cfg

        model_map = _cfg.model_tables(region_key)[0] or {}
        for alias, internal in model_map.items():
            if str(alias).lower() == key:
                return str(internal).lower()
    except Exception:  # noqa: BLE001 - 静态表是常量，读不到只说明还没初始化
        return key
    return key
