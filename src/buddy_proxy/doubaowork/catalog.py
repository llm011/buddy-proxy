"""豆包工作多模型目录（纯 HTTP 直连）。

**上游 key 有版本日期后缀**（``person-*-261111`` 之类），上游换版后会改后缀，
甚至直接改 key（例：豆包 2.1 Pro 从 ``5`` 改成 ``seed-pro-60b``、GLM 5.4 从
``ap/glm-5.4`` 改成 ``person-glm-5-4``）。因此这里把「友好模型名 → 上游 key」
做成静态表 + 刷新时用上游 ``mode_model/menu`` 的真实菜单覆盖
（:func:`apply_menu`）。

实测（2026-12-27，豆包工作桌面端模型选择器，账号 254206）：

- 菜单接口 ``POST /alice/slot/mode_model/menu``（body ``{"page_scene":"web_conversation"}``）
  **query ``aid=1044603``** 才能拿到完整 23 项带 ``multiplier`` 的菜单
  （官方 CLI 默认的 ``aid=1072024`` 只返回 11~12 项精简菜单且无倍率）；
- 23 项 = 3 个「自动档」（较快/均衡/深度，``item_id=10002``）+ 20 个模型
  （``item_id=10001``）；每项含 ``multiplier.text``（倍率）、``tag_list``（标签）、
  ``context_length_config``（窗口档位）、``model_extra_params``（窗口参数）、
  ``reasoning_effort_config``（合法 reasoning_effort 档位）。

旧版 ``_STATIC`` 里的老 key（``9``/``5``/``4``/``ap/glm-5.4`` …）已失效，
统一按「名称 → 友好 id」映射到当前菜单项，不再堆叠重复条目。
"""

from __future__ import annotations

import logging
import re
from typing import Any, Iterable

log = logging.getLogger(__name__)

#: 默认模型（与 doubao2api / doubao-cli 一致：DeepSeek V4.1 Flash 限时低价档）。
DEFAULT_MODEL = "deepseek-v4-flash"

#: 模型输出上限（上游菜单没给 max_output，统一 65536）。
_DEFAULT_MAX_OUTPUT = 65536

#: 静态目录：**友好 id → 目录项**。
#: ``ratio`` 是上游菜单 ``multiplier.text`` 的真实倍率（2026-12-27 实测），
#: 刷新后以菜单为准覆盖；``tags`` 是菜单 ``tag_list`` 文本（新上线/限时优惠/即将下线）。
_STATIC: dict[str, dict[str, Any]] = {
    "auto-fast": {
        "item_key": "auto_tier_fast", "item_id": "10002", "name": "较快（自动档）",
        "desc": "豆包工作「自动」较快档：响应更快，适合简单任务和日常问答",
        "context": 256000, "max_output": _DEFAULT_MAX_OUTPUT, "ratio": "0.01x",
        "tags": [],
    },
    "auto": {
        "item_key": "auto_tier_balance", "item_id": "10002", "name": "自动 · 均衡",
        "desc": "豆包工作「自动」均衡档：兼顾效果与速度，适合大多数日常工作",
        "context": 256000, "max_output": _DEFAULT_MAX_OUTPUT, "ratio": "0.25x",
        "tags": [],
    },
    "auto-ultra": {
        "item_key": "auto_tier_ultra", "item_id": "10002", "name": "自动 · 深度",
        "desc": "豆包工作「自动」深度档：推理更深入，适合复杂分析和多步骤任务",
        "context": 256000, "max_output": _DEFAULT_MAX_OUTPUT, "ratio": "0.50x",
        "tags": [],
    },
    "doubao-2.2-turbo": {
        "item_key": "seed-2-2-preview", "item_id": "10001", "name": "豆包 2.2 Turbo",
        "desc": "豆包高效模型，适合多模态理解、深度调研和专业办公",
        "context": 256000, "max_output": _DEFAULT_MAX_OUTPUT, "ratio": "0.05x",
        "tags": ["限时优惠"],
        "extra": {"memory_profile": "256k", "total_window_size": "256000"},
        "effort": {"default": 5, "options": [3, 4, 5]},
    },
    "doubao-2.1-pro": {
        "item_key": "seed-pro-60b", "item_id": "10001", "name": "豆包 2.1 Pro",
        "desc": "旗舰模型，适合复杂编程和需要分步完成的专业任务",
        "context": 256000, "max_output": _DEFAULT_MAX_OUTPUT, "ratio": "0.65x",
        "tags": ["即将下线"],
        "extra": {"memory_profile": "256k", "total_window_size": "256000"},
        "effort": {"default": 5, "options": [3, 4, 5]},
    },
    "doubao-2.1-lite": {
        "item_key": "seed-lite-7b", "item_id": "10001", "name": "豆包 2.1 Lite",
        "desc": "轻量模型，性价比高，适合日常办公任务",
        "context": 256000, "max_output": _DEFAULT_MAX_OUTPUT, "ratio": "0.01x",
        "tags": ["限时优惠"],
        "extra": {"memory_profile": "256k", "total_window_size": "256000"},
        "effort": {"default": 8, "options": [8, 3, 4, 5]},
    },
    "deepseek-v4-flash": {
        "item_key": "person-deepseek-v4-1-flash-261017", "item_id": "10001",
        "name": "DeepSeek V4.1 Flash",
        "desc": "2026.12.14 更新的 DeepSeek 高效模型，适合编程、3D 建模和多步骤自动化任务",
        "context": 300000, "max_output": _DEFAULT_MAX_OUTPUT, "ratio": "0.01x",
        "tags": ["1214 更新"],
        "extra": {"memory_profile": "300k_230", "total_window_size": "300000"},
        "effort": {"default": 5, "options": [3, 4, 5, 6, 7]},
        "context_options": ["256k", "300k", "1m"],
    },
    "deepseek-v4-pro": {
        "item_key": "person-deepseek-v4-pro-ga-260813", "item_id": "10001",
        "name": "DeepSeek V4 Pro",
        "desc": "DeepSeek 旗舰模型，适合深入分析复杂问题、连续调用工具完成任务",
        "context": 300000, "max_output": _DEFAULT_MAX_OUTPUT, "ratio": "0.46x",
        "tags": [],
        "extra": {"memory_profile": "300k_230", "total_window_size": "300000"},
        "effort": {"default": 5, "options": [3, 4, 5, 6, 7]},
        "context_options": ["256k", "300k", "1m"],
    },
    "kimi-k3.2-flash": {
        "item_key": "person-kimi-k3-2-flash", "item_id": "10001",
        "name": "Kimi K3.2 Flash",
        "desc": "Kimi 高效 Flash 模型，适合高频实时任务，支持文档批处理、辅助编程和网页自动化",
        "context": 300000, "max_output": _DEFAULT_MAX_OUTPUT, "ratio": "0.08x",
        "tags": ["新上线"],
        "extra": {"memory_profile": "300k_230", "total_window_size": "300000"},
        "effort": {"default": 5, "options": [3, 5, 7]},
        "context_options": ["256k", "300k", "1m"],
    },
    "kimi-k3.1-pro-highspeed": {
        "item_key": "person-kimi-k3-1-pro-highspeed-261111", "item_id": "10001",
        "name": "Kimi K3.1 Pro 高速",
        "desc": "K3.1 Pro 高速版，任务输出速度更快",
        "context": 300000, "max_output": _DEFAULT_MAX_OUTPUT, "ratio": "1.44x",
        "tags": [],
        "extra": {"memory_profile": "300k_230", "total_window_size": "300000"},
        "effort": {"default": 5, "options": [3, 4, 5, 6, 7]},
        "context_options": ["256k", "300k", "1m"],
    },
    "kimi-k3.1-pro": {
        "item_key": "person-kimi-k3-1-pro-261111", "item_id": "10001",
        "name": "Kimi K3.1 Pro",
        "desc": "Kimi 旗舰模型，适合复杂编程、3D 创作和多步骤任务",
        "context": 300000, "max_output": _DEFAULT_MAX_OUTPUT, "ratio": "0.95x",
        "tags": [],
        "extra": {"memory_profile": "300k_230", "total_window_size": "300000"},
        "effort": {"default": 5, "options": [3, 4, 5, 6, 7]},
        "context_options": ["256k", "300k", "1m"],
    },
    "kimi-k3": {
        "item_key": "person-kimi-k3-261111", "item_id": "10001", "name": "Kimi K3",
        "desc": "Kimi 多模态模型，适合处理长文档和分析大型代码库",
        "context": 300000, "max_output": _DEFAULT_MAX_OUTPUT, "ratio": "1.48x",
        "tags": ["即将下线"],
        "extra": {"memory_profile": "300k_230", "total_window_size": "300000"},
        "effort": {"default": 5, "options": [3, 4, 5, 6, 7]},
        "context_options": ["256k", "300k", "1m"],
    },
    "qwen4-max": {
        "item_key": "person-qwen4-max", "item_id": "10001", "name": "Qwen 4 Max",
        "desc": "千问旗舰模型，适合结合文字、图片和视频分析复杂问题",
        "context": 300000, "max_output": _DEFAULT_MAX_OUTPUT, "ratio": "0.47x",
        "tags": [],
        "extra": {"memory_profile": "300k_230", "total_window_size": "300000"},
        "effort": {"default": 5, "options": [3, 5, 6]},
        "context_options": ["256k", "300k", "1m"],
    },
    "qwen3.8-max": {
        "item_key": "person-qwen3-8-max", "item_id": "10001", "name": "Qwen 3.8 Max",
        "desc": "千问 3.8 系列旗舰模型，适合解读长文档和分析图表",
        "context": 300000, "max_output": _DEFAULT_MAX_OUTPUT, "ratio": "0.74x",
        "tags": [],
        "extra": {"memory_profile": "300k_230", "total_window_size": "300000"},
        "effort": {"default": 5, "options": [3, 5, 6]},
    },
    "qwen3.8-flash": {
        "item_key": "person-qwen3-8-flash", "item_id": "10001", "name": "Qwen 3.8 Flash",
        "desc": "千问多模态模型，兼顾速度与成本，适合解读图文和辅助编程",
        "context": 300000, "max_output": _DEFAULT_MAX_OUTPUT, "ratio": "0.05x",
        "tags": [],
        "extra": {"memory_profile": "300k_230", "total_window_size": "300000"},
        "effort": {"default": 5, "options": [3, 5, 6]},
    },
    "glm-5.4": {
        "item_key": "person-glm-5-4", "item_id": "10001", "name": "GLM 5.4",
        "desc": "智谱旗舰模型，适合跨文件开发和代码调试",
        "context": 300000, "max_output": _DEFAULT_MAX_OUTPUT, "ratio": "0.80x",
        "tags": [],
        "extra": {"memory_profile": "300k_230", "total_window_size": "300000"},
        "effort": {"default": 5, "options": [3, 5, 7]},
        "context_options": ["256k", "300k", "1m"],
    },
    "glm-5.3": {
        "item_key": "person-glm-5-3-261111", "item_id": "10001", "name": "GLM 5.3",
        "desc": "智谱旗舰文本模型，适合复杂编程和多步骤软件开发",
        "context": 300000, "max_output": _DEFAULT_MAX_OUTPUT, "ratio": "0.80x",
        "tags": [],
        "extra": {"memory_profile": "300k_230", "total_window_size": "300000"},
        "effort": {"default": 5, "options": [3, 5, 7]},
        "context_options": ["256k", "300k", "1m"],
    },
    "glm-5.3-flash": {
        "item_key": "person-glm-5-3-flash-261111", "item_id": "10001",
        "name": "GLM 5.3 Flash",
        "desc": "智谱多模态模型，适合解读图片和调试代码",
        "context": 300000, "max_output": _DEFAULT_MAX_OUTPUT, "ratio": "0.08x",
        "tags": [],
        "extra": {"memory_profile": "300k_230", "total_window_size": "300000"},
        "effort": {"default": 5, "options": [3, 5, 7]},
        "context_options": ["256k", "300k", "1m"],
    },
    "minimax-m4": {
        "item_key": "person-minimax-m4", "item_id": "10001", "name": "MiniMax M4",
        "desc": "适合编程、3D 创作和游戏相关的复杂任务",
        "context": 300000, "max_output": _DEFAULT_MAX_OUTPUT, "ratio": "0.38x",
        "tags": [],
        "extra": {"memory_profile": "300k_230", "total_window_size": "300000"},
        "effort": {"default": 5, "options": [3, 4, 5, 6, 7]},
        "context_options": ["256k", "300k"],
    },
    "minimax-m4-highspeed": {
        "item_key": "person-minimax-m4-highspeed", "item_id": "10001",
        "name": "MiniMax M4 高速",
        "desc": "MiniMax 旗舰模型高速版，输出速度约为标准版的 2～3 倍，适合复杂编程、3D 建模和游戏开发",
        "context": 300000, "max_output": _DEFAULT_MAX_OUTPUT, "ratio": "0.76x",
        "tags": [],
        "extra": {"memory_profile": "300k_230", "total_window_size": "300000"},
        "effort": {"default": 5, "options": [3, 4, 5, 6, 7]},
        "context_options": ["256k", "300k", "1m"],
    },
    "mimo-v2.6-pro": {
        "item_key": "person-mimo-v2-6-pro", "item_id": "10001", "name": "MiMo V2.6 Pro",
        "desc": "小米 MiMo 旗舰推理模型，适合复杂工作流、科学研究和网络安全任务",
        "context": 300000, "max_output": _DEFAULT_MAX_OUTPUT, "ratio": "0.07x",
        "tags": [],
        "extra": {"memory_profile": "300k_230", "total_window_size": "300000"},
        "effort": {"default": 5, "options": [3, 4, 5]},
        "context_options": ["256k", "300k", "1m"],
    },
    "mimo-v2.6-flash": {
        "item_key": "person-mimo-v2-6-flash", "item_id": "10001",
        "name": "MiMo V2.6 Flash",
        "desc": "小米多模态模型，兼顾效果与成本，适合频繁处理图文和音视频文件",
        "context": 300000, "max_output": _DEFAULT_MAX_OUTPUT, "ratio": "0.03x",
        "tags": [],
        "extra": {"memory_profile": "300k_230", "total_window_size": "300000"},
        "effort": {"default": 5, "options": [3, 4, 5]},
        "context_options": ["256k", "300k", "1m"],
    },
    "step-5": {
        "item_key": "person-step-5", "item_id": "10001", "name": "Step 5",
        "desc": "阶跃星辰旗舰模型预览版，适合复杂推理、编程和需要持续推进的任务",
        "context": 300000, "max_output": _DEFAULT_MAX_OUTPUT, "ratio": "0.38x",
        "tags": [],
        "extra": {"memory_profile": "300k_230", "total_window_size": "300000"},
        "effort": {"default": 5, "options": [3, 4, 5, 6, 7]},
        "context_options": ["256k", "300k"],
    },
}

#: 友好名别名（路由用；与 doubao2api 一致）。
ALIASES: dict[str, str] = {
    "doubao": "auto",
    "deepseek": "deepseek-v4-flash",
    "kimi": "kimi-k3.2-flash",
    "glm": "glm-5.4",
    "qwen": "qwen4-max",
    "minimax": "minimax-m4",
    "mimo": "mimo-v2.6-pro",
    "step": "step-5",
}

#: 旧友好 id → 新友好 id（2026-12-27 菜单改版：豆包 2.1 Pro/GLM 5.4 换 key、
#: Kimi K3.2 Flash 上线；保留旧名让已有配置继续路由）。
LEGACY_IDS: dict[str, str] = {
    "kimi-k3.1-pro-fast": "kimi-k3.1-pro-highspeed",
    "deepseek-v4-flash-1214": "deepseek-v4-flash",
}

#: 名称 → 友好 id（上游 key 改版时按显示名归并到同一个友好 id）。
_NAME_TO_ID: dict[str, str] = {
    re.sub(r"\s+", " ", (spec.get("name") or "").strip().lower()): mid
    for mid, spec in _STATIC.items()
}
#: 「自动档」按上游 key 归并（名称是「较快/均衡/深度」，与名字里的中文档位对应）。
_KEY_TO_ID_STATIC: dict[str, str] = {
    "auto_tier_fast": "auto-fast",
    "auto_tier_balance": "auto",
    "auto_tier_ultra": "auto-ultra",
}

#: 运行时目录（``mode_model/menu`` 刷新后覆盖，见 :func:`apply_menu`）。
_CURRENT: dict[str, dict[str, Any]] = {}


def _from_static() -> dict[str, dict[str, Any]]:
    out = {mid: dict(spec) for mid, spec in _STATIC.items()}
    for spec in out.values():
        _promote_1m(spec)
    return out


def reset() -> None:
    """测试用：把运行时目录恢复成静态表。"""
    _CURRENT.clear()
    _CURRENT.update(_from_static())


def model_ids() -> list[str]:
    return list(_CURRENT.keys())


_CTX_KEY_TOKENS = {"256k": 256000, "300k": 300000, "1m": 1_000_000}


def _clean_context_options(raw_opts: Any) -> list[str]:
    """``context_length_config.option_list`` 元素可能是 ``{"key":"1m",...}`` 或纯字符串。"""
    out: list[str] = []
    for item in raw_opts or []:
        key = str(item.get("key") or "") if isinstance(item, dict) else str(item)
        key = key.strip()
        if key and key not in out:
            out.append(key)
    return out


def _promote_1m(spec: dict[str, Any]) -> None:
    """菜单带 ``1m`` 档位的模型默认对齐到 1M 窗口并带上切档参数。

    原因：``model_order`` 把 doubaowork 排第一，但路由的 strict 窗口预检会按
    ``context × 0.88`` 跳过窗口小于输入的通道。此前声明默认档 300k，35 万 token
    的会话就会直接跳过 doubaowork 转去 codebuddy。上游确认切档只发
    ``model_config.memory_profile_key='1m'``（不改 ``model_extra_params``），
    因此对支持 1m 的模型直接声明 1M 并带 ``memory_profile_key``；没有 1m 选项的
    模型保持原真实窗口不虚标。
    """
    opts = spec.get("context_options") or []
    if "1m" in opts:
        spec["context"] = 1_000_000
        spec["memory_profile_key"] = "1m"
    elif opts and opts[-1] in _CTX_KEY_TOKENS:
        # 未开放 1m 的模型：若显式有默认档则对齐该档，不高于 default_key
        spec["memory_profile_key"] = ""


_CURRENT.update(_from_static())


def _public_entry(mid: str, spec: dict[str, Any]) -> dict[str, Any]:
    """目录项 → 对外模型条目（OpenAI ``/v1/models`` 形状，不含 id 前缀）。"""
    effort = spec.get("effort") if isinstance(spec.get("effort"), dict) else {}
    tags = list(spec.get("tags") or [])
    entry: dict[str, Any] = {
        "id": mid,
        "object": "model",
        "name": spec.get("name") or mid,
        "description": spec.get("desc") or "",
        "context": spec.get("context"),
        "max_output": spec.get("max_output"),
        "ratio": spec.get("ratio") or "",
        "tags": tags,
        "item_key": spec.get("item_key") or "",
        "item_id": str(spec.get("item_id") or "10001"),
        "tool_call": bool(spec.get("tool_call", True)),
        "reasoning": True,
    }
    if effort.get("default") is not None:
        entry["reasoning_effort_default"] = effort.get("default")
    if effort.get("options"):
        entry["reasoning_effort_options"] = list(effort["options"])
    if spec.get("extra"):
        entry["extra"] = dict(spec["extra"])
    if isinstance(spec.get("mode_id"), str) and spec["mode_id"]:
        entry["mode_id"] = spec["mode_id"]
    if isinstance(spec.get("agent_mode"), str) and spec["agent_mode"]:
        entry["agent_mode"] = spec["agent_mode"]
    if spec.get("context_options"):
        entry["context_options"] = list(spec["context_options"])
    if spec.get("memory_profile_key"):
        entry["memory_profile_key"] = spec["memory_profile_key"]
    return entry


def models() -> list[dict[str, Any]]:
    """对外模型列表（OpenAI ``/v1/models`` 形状，不含 id 前缀）。"""
    return [_public_entry(mid, spec) for mid, spec in _CURRENT.items()]


def get(model: str, *, allow_alias: bool = True) -> dict[str, Any] | None:
    """按友好 id / 别名 / 旧友好 id / 上游 key 找到目录项（返回副本）。"""
    name = (model or "").strip()
    if not name:
        return None
    if name in _CURRENT:
        return dict(_CURRENT[name])
    legacy = LEGACY_IDS.get(name)
    if legacy and legacy in _CURRENT:
        return dict(_CURRENT[legacy])
    alias = ALIASES.get(name)
    if allow_alias and alias and alias in _CURRENT:
        return dict(_CURRENT[alias])
    # 上游 key 直传（允许客户端把 model_item_key 当模型名）
    for mid, spec in _CURRENT.items():
        if spec.get("item_key") == name:
            return dict(spec)
    return None


#: 中文 → 英文族名（名称 slug 兜底：上游菜单出现纯中文新名字时用 key 的
#: 可读片段，例如 ``person-xxx`` → ``xxx``）。
_ZH_EN = {
    "豆包": "doubao", "千问": "qwen", "高速": "highspeed", "自动档": "auto",
    "较快": "auto-fast", "均衡": "auto", "深度": "auto-ultra",
}

for _spec in _CURRENT.values():
    _promote_1m(_spec)


def _slug_from_name(name: str, item_key: str) -> str:
    """从菜单项生成稳定友好 id（模型名优先：``Kimi K3.2 Flash`` → ``kimi-k3.2-flash``）。"""
    slug = (name or "").strip().lower()
    for zh, en in _ZH_EN.items():
        slug = slug.replace(zh, en)
    slug = (
        slug.replace("（", "-").replace("）", "").replace("(", "-").replace(")", "")
        .replace("·", "-").replace(" ", "-").replace("_", "-")
    )
    while "--" in slug:
        slug = slug.replace("--", "-")
    slug = slug.strip("-")
    if slug and all(ch.isascii() and (ch.isalnum() or ch in ".-") for ch in slug):
        return slug
    # 兜底：去掉 ``person-`` / ``ap/`` 前缀和日期后缀，留下可读片段
    safe = (item_key or "").lower()
    safe = re.sub(r"^(person-|ap/)", "", safe)
    safe = re.sub(r"-\d{6}$", "", safe)
    safe = re.sub(r"[^a-z0-9.-]+", "-", safe).strip("-")
    return safe or "model"


def _int_context(value: Any, default: int = 300000) -> int:
    try:
        n = int(str(value))
    except (TypeError, ValueError):
        return default
    return n if 1000 <= n <= 10_000_000 else default


def apply_menu(items: Iterable[dict[str, Any]]) -> int:
    """用 ``mode_model/menu`` 解析出的菜单项替换运行时目录。

    ``items`` 每项：``{"model_item_key", "item_id", "name", "model_description",
    "multiplier": {"text": "0.08x"}, "tag_list": ["新上线"], "model_extra_params":
    {"total_window_size": "300000"}, "reasoning_effort_config": {...},
    "context_length_config": {...}, "default_mode": "3"}``。

    返回菜单里成功识别的条目数（0 = 无变化，保留旧目录）。

    归并策略：**以显示名（``name``）为主键**把菜单项归并到静态表的友好 id
    （``Kimi K3.2 Flash`` → ``kimi-k3.2-flash``；``auto_tier_*`` 按 key 归并），
    这样上游换 key（``5`` → ``seed-pro-60b``、``ap/glm-5.4`` → ``person-glm-5-4``）
    仍然落到同一个友好 id，不会堆叠重复项；菜单里没出现的新模型按名称生成新
    slug 追加。**不再保留菜单里没有的静态条目**（上游下线了就不该再路由过去）。
    """
    merged: dict[str, dict[str, Any]] = {}
    count = 0
    for raw in items or []:
        if not isinstance(raw, dict):
            continue
        key = str(raw.get("model_item_key") or "").strip()
        if not key:
            continue
        name = str(raw.get("name") or "").strip()
        norm = re.sub(r"\s+", " ", name.lower())
        mid = _KEY_TO_ID_STATIC.get(key) or _NAME_TO_ID.get(norm)
        if not mid:
            mid = _slug_from_name(name, key)
            # 与已合并条目冲突时加 key 片段区分
            if mid in merged and merged[mid].get("item_key") != key:
                mid = f"{mid}-{key.split('/')[-1].split('-')[0]}"
        spec: dict[str, Any] = dict(_STATIC.get(mid) or {})
        spec["item_key"] = key
        spec["item_id"] = str(raw.get("item_id") or spec.get("item_id") or "10001")
        if name:
            spec["name"] = name
        desc = str(raw.get("model_description") or "").strip()
        if desc:
            spec["desc"] = desc
        ratio = str(raw.get("ratio") or "").strip()
        if ratio:
            spec["ratio"] = ratio
        tags = raw.get("tag_list")
        if isinstance(tags, list):
            spec["tags"] = [str(t).strip() for t in tags if str(t).strip()]
        extra = raw.get("model_extra_params")
        if isinstance(extra, dict) and extra:
            spec["extra"] = {str(k): str(v) for k, v in extra.items()}
        ctx = raw.get("context_length_config")
        if isinstance(ctx, dict):
            opts = _clean_context_options(ctx.get("option_list"))
            if opts:
                spec["context_options"] = opts
                default_key = str(ctx.get("default_key") or "").strip()
                default_ctx = _ctx_from_key(default_key, ctx.get("option_list")) if default_key else None
                if default_ctx and "1m" not in opts:
                    spec["context"] = default_ctx
        if isinstance(extra, dict) and extra.get("total_window_size") and "1m" not in (spec.get("context_options") or []):
            spec["context"] = _int_context(extra.get("total_window_size"), spec.get("context") or 300000)
        _promote_1m(spec)
        effort = raw.get("reasoning_effort_config")
        if isinstance(effort, dict):
            opts = [int(o) for o in (effort.get("option_list") or []) if str(o).isdigit()]
            default = effort.get("default_level")
            spec["effort"] = {
                "default": int(default) if str(default or "").isdigit() else (opts[0] if opts else 5),
                "options": opts,
            }
        spec.setdefault("max_output", _DEFAULT_MAX_OUTPUT)
        spec.setdefault("tool_call", True)
        spec.setdefault("ratio", "")
        spec.setdefault("tags", [])
        if raw.get("default_mode"):
            spec["mode_id"] = str(raw["default_mode"])
        # 模式层级 agent_mode（Chat=2 / Work=1）：菜单 mode_list 继承而来，仅作
        # 目录元信息记录；请求侧仍固定 Chat 模式（agent_mode=2），第三方模型由
        # 上游 Chat 通道自行路由（实测官方明细按实际模型计费）。
        agent_mode = raw.get("agent_mode")
        if agent_mode is not None and str(agent_mode).strip() != "":
            spec["agent_mode"] = str(agent_mode).strip()
        merged[mid] = spec
        count += 1
    if count == 0:
        return 0
    _CURRENT.clear()
    _CURRENT.update(merged)
    return count


def _ctx_from_key(key: str, option_list: Any) -> int | None:
    """``context_length_config.default_key`` 的档位（256k/300k/1m）→ token 数。"""
    for opt in option_list or []:
        if isinstance(opt, dict) and str(opt.get("key") or "") == key:
            label = str(opt.get("name") or key).lower().replace("k", "000")
            try:
                n = int(re.sub(r"[^0-9]", "", label))
                if 1000 <= n <= 10_000_000:
                    return n
            except ValueError:
                pass
    table = {"256k": 256000, "300k": 300000, "1m": 1_000_000, "256000": 256000, "300000": 300000, "1000000": 1_000_000}
    return table.get(key.lower())


def snapshot() -> list[dict[str, Any]]:
    """落盘用的目录快照（对外条目形状，含刷新所需全部字段，可被 :func:`restore` 无损灌回）。"""
    return models()


def restore(snapshot_items: list[dict[str, Any]]) -> bool:
    """启动时从落盘快照灌回目录（形状不匹配返回 False）。

    快照是全字段的 ``models()`` 形状（``item_key`` / ``item_id`` / ``ratio`` /
    ``context`` / ``max_output`` / ``extra`` / ``tags`` / ``reasoning_effort_*``），
    这里逐项还原，不能再丢 ``item_id`` / ``extra`` / ``effort`` 等字段——否则
    重启后对话会拿默认参数（旧版就是这么丢的）。
    """
    if not isinstance(snapshot_items, list) or not snapshot_items:
        return False
    rebuilt: dict[str, dict[str, Any]] = {}
    for item in snapshot_items:
        if not isinstance(item, dict):
            return False
        mid = str(item.get("id") or "").strip()
        key = str(item.get("item_key") or "").strip()
        if not mid or not key:
            return False
        spec: dict[str, Any] = {
            "item_key": key,
            "item_id": str(item.get("item_id") or "10001"),
            "name": item.get("name") or mid,
            "desc": item.get("description") or item.get("desc") or "",
            "context": item.get("context"),
            "max_output": item.get("max_output"),
            "ratio": item.get("ratio") or "",
            "tags": list(item.get("tags") or []),
            "tool_call": bool(item.get("tool_call", True)),
        }
        extra = item.get("extra")
        if isinstance(extra, dict) and extra:
            spec["extra"] = {str(k): str(v) for k, v in extra.items()}
        default_effort = item.get("reasoning_effort_default")
        options = item.get("reasoning_effort_options")
        if default_effort is not None or options:
            spec["effort"] = {
                "default": int(default_effort) if str(default_effort or "").isdigit() else None,
                "options": [int(o) for o in (options or []) if str(o).isdigit()],
            }
        if isinstance(item.get("mode_id"), str) and item["mode_id"]:
            spec["mode_id"] = item["mode_id"]
        if isinstance(item.get("agent_mode"), str) and item["agent_mode"]:
            spec["agent_mode"] = item["agent_mode"]
        if item.get("context_options"):
            spec["context_options"] = _clean_context_options(item["context_options"])
        if item.get("memory_profile_key"):
            spec["memory_profile_key"] = str(item["memory_profile_key"])
        _promote_1m(spec)
        rebuilt[mid] = spec
    if not rebuilt:
        return False
    _CURRENT.clear()
    _CURRENT.update(rebuilt)
    return True
