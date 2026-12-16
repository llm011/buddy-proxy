"""PAT 模型目录：models_config.json 中 traepat 条目的热加载缓存。

按 mtime 热加载；plus（扩展目录）与 public（公网）分池，支持按模型覆盖
function（如 gpt-6-astra 仅 solo_agent）。模块导入时加载一次。
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
from typing import Any

from buddy_proxy.core.model_config import config_signature, load_models_config

# 接缝约定：函数体内对「测试可注入接缝」（monkeypatch 打在本包命名空间上的
# 名字，见包 __init__ 兼容约定）及包内共享状态经 _ns 调用期解析。
import buddy_proxy.trae.pat as _ns

log = logging.getLogger(__name__)

# ───────────────────────── 模型目录 ─────────────────────────

def _find_models_config() -> pathlib.Path:
    """向上定位 buddy_proxy 包内的 models_config.json。

    拆分教训（2026-09-09）：本文件从 trae/pat.py 移入 trae/pat/models.py 后，
    硬编码 parents[1] 错位到 trae/ 目录，模型目录静默加载为空（stat 失败
    被吞掉），traepat 全部模型 400。改为向上搜索，层级变化不再敏感。

    2026-09-11：models_config.json 迁入 web/ 子包后不再是本文件的直系祖先，
    故每级祖先同时探测 ``<parent>/web/models_config.json``。
    """
    for parent in pathlib.Path(__file__).resolve().parents:
        for candidate in (parent / "models_config.json", parent / "web" / "models_config.json"):
            if candidate.is_file():
                return candidate
    raise FileNotFoundError("models_config.json 未在包目录上游找到")


_MODEL_CONFIG_FILE = _find_models_config()
PAT_MODELS: dict[str, tuple[str, str]] = {}
PAT_PLUS_MODELS: dict[str, tuple[str, str]] = {}
PAT_PUBLIC_MODELS: dict[str, tuple[str, str]] = {}
# 模型 -> function 覆盖（个别模型只在特定 function 下开放，如 gpt-6-astra 仅
# solo_agent；缺省走 WB_TRAE_NATIVE_FUNCTION / chat_v3）
PAT_MODEL_FUNCTIONS: dict[str, str] = {}
# 模型 -> 上游频控窗口 (requests, window_s)，见 pacing；未声明的模型不节流
PAT_MODEL_RATE_LIMITS: dict[str, tuple[int, float]] = {}
# 模型 -> 这份用量记在哪（models_config.json 的 ``quota_pack``）：
# 日包名 / 「CN 共享余额」/ 「免费（不扣余额）」。2026-11-23 逐模型实测填充，
# 现在没有缺省值——目录里每个模型都有归属。
PAT_MODEL_QUOTA_PACKS: dict[str, str] = {}
# 模型 -> 实测费率倍数（models_config.json 的 ``credit_rate``，以
# **glm-5.3 = 1.0** 为基准）。三种取值语义不同，UI 上也分开渲染：
#   数字 > 0 → 相对 glm-5.3 的倍数（同样的 prompt 花多少倍余额）
#   0        → 实测不扣共享余额（调用前后 total_balance 没变）
#   None     → 走日包：余额维度不扣，但花的是包里按 token 折的点，不是免费
# 实测方法与原始读数见 models_config.json 的 credit_rate / quota_pack 注释。
PAT_MODEL_CREDIT_RATES: dict[str, float | None] = {}
_config_signature: tuple[int, int] | None = None
# 「重新拉取」发现的运行时模型：只活在当前进程，不写 models_config.json。
# key 是对外小写 id；value 同时保留转发所需的 upstream/config 与展示元数据。
PAT_DISCOVERED_MODELS: dict[str, dict[str, Any]] = {}


def _parse_rate_limit(spec: Any) -> tuple[int, float] | None:
    """``{"requests": N, "window_s": W}`` → (N, W)；缺失/非法返回 None（不节流）。"""
    if not isinstance(spec, dict):
        return None
    try:
        requests = int(spec.get("requests"))
        window = float(spec.get("window_s"))
    except (TypeError, ValueError):
        return None
    if requests <= 0 or window <= 0:
        return None
    return requests, window


def _reload_pat_models() -> None:
    global _config_signature
    try:
        signature = config_signature()
    except OSError:
        return
    if _config_signature == signature:
        return
    plus: dict[str, tuple[str, str]] = {}
    public: dict[str, tuple[str, str]] = {}
    functions: dict[str, str] = {}
    rate_limits: dict[str, tuple[int, float]] = {}
    quota_packs: dict[str, str] = {}
    credit_rates: dict[str, float | None] = {}
    try:
        data = load_models_config()
        for model in data.get("models", []):
            if model.get("provider") != "traepat":
                continue
            model_id = str(model.get("id") or "").strip()
            upstream = str(model.get("upstream_model") or model_id)
            config = str(model.get("config_name") or model_id)
            if model_id and upstream:
                (plus if model.get("gateway") == "plus" else public)[model_id] = (upstream, config)
            override = str(model.get("function") or "").strip()
            if model_id and override:
                functions[model_id] = override
            limit = _parse_rate_limit(model.get("rate_limit"))
            if model_id and limit:
                rate_limits[model_id] = limit
            pack = str(model.get("quota_pack") or "").strip()
            if model_id and pack:
                quota_packs[model_id] = pack
            # ``credit_rate: null`` 与「缺这个键」不同：前者是实测走过、余额维度
            # 确实不扣（GPT 日包），后者是还没测。用 in 判断再取值。
            if model_id and "credit_rate" in model:
                raw_rate = model.get("credit_rate")
                credit_rates[model_id] = None if raw_rate is None else float(raw_rate)
    except Exception as exc:
        log.warning("PAT 模型配置解析失败（沿用上次内容）: %s", type(exc).__name__)
        return
    PAT_PLUS_MODELS.clear()
    PAT_PLUS_MODELS.update(plus)
    PAT_PUBLIC_MODELS.clear()
    PAT_PUBLIC_MODELS.update(public)
    PAT_MODEL_FUNCTIONS.clear()
    PAT_MODEL_FUNCTIONS.update(functions)
    PAT_MODEL_RATE_LIMITS.clear()
    PAT_MODEL_RATE_LIMITS.update(rate_limits)
    PAT_MODEL_QUOTA_PACKS.clear()
    PAT_MODEL_QUOTA_PACKS.update(quota_packs)
    PAT_MODEL_CREDIT_RATES.clear()
    PAT_MODEL_CREDIT_RATES.update(credit_rates)
    PAT_MODELS.clear()
    PAT_MODELS.update({**plus, **public})
    _apply_discovered_models()
    _config_signature = signature
    log.info("PAT 模型目录已加载：扩展 %d + 公网 %d", len(plus), len(public))


def _apply_discovered_models() -> None:
    """把运行时发现项重新挂到三个路由表里。

    配置热加载会 clear 静态表；发现项不属于文件，必须在重建后补回，否则一次
    models_config mtime 变化就会让刚拉到的新模型从转发白名单消失。
    """
    for model_id, record in PAT_DISCOVERED_MODELS.items():
        pair = (record.get("upstream_model") or model_id,
                record.get("config_name") or record.get("upstream_model") or model_id)
        PAT_MODELS[model_id] = pair
        # 目录来自 plus 网关 get_detail_param；新发现项默认走 plus 聊天网关。
        # 已由静态配置声明 gateway 的模型不会进入 discovered（merge 时跳过）。
        PAT_PLUS_MODELS[model_id] = pair
        function = record.get("function")
        # chat_v3 是转发默认值；写进覆盖表只会制造噪音，且热加载后语义不变。
        default_function = os.environ.get("WB_TRAE_NATIVE_FUNCTION", "chat_v3")
        if isinstance(function, str) and function and function != default_function:
            PAT_MODEL_FUNCTIONS[model_id] = function


def merge_discovered_catalog(entries: list[dict[str, Any]]) -> list[str]:
    """合并上游目录记录，返回本次真正新增的对外 id。

    静态配置里的同 id（忽略大小写）永远优先：刷新只补新模型，不能用上游目录
    覆盖人工标定的费率、额度包、窗口或 gateway 分池。
    """
    _reload_pat_models()
    static_ids = {model_id.lower() for model_id in PAT_MODELS}
    added: list[str] = []
    for entry in entries:
        model_id = str(entry.get("id") or "").strip().lower()
        config_name = str(entry.get("config_name") or entry.get("upstream_model") or model_id).strip()
        if not model_id or not config_name:
            continue
        if model_id in static_ids:
            continue
        if model_id not in PAT_DISCOVERED_MODELS:
            added.append(model_id)
        PAT_DISCOVERED_MODELS[model_id] = {
            "id": model_id,
            "name": entry.get("display_name") or config_name,
            "upstream_model": str(entry.get("upstream_model") or config_name),
            "config_name": config_name,
            "max_input": entry.get("max_input"),
            "reasoning": bool(entry.get("reasoning")),
            "images": bool(entry.get("images")),
            "function": entry.get("function") or "",
        }
    _apply_discovered_models()
    return added


def clear_discovered_models() -> None:
    """测试/重置用：清空运行时发现项并从路由表摘掉。"""
    discovered_ids = set(PAT_DISCOVERED_MODELS)
    PAT_DISCOVERED_MODELS.clear()
    for model_id in discovered_ids:
        PAT_MODELS.pop(model_id, None)
        PAT_PLUS_MODELS.pop(model_id, None)
        PAT_MODEL_FUNCTIONS.pop(model_id, None)


def pat_model_names() -> list[str]:
    _ns._reload_pat_models()
    return list(PAT_MODELS)


def pat_model_meta() -> dict[str, dict[str, Any]]:
    _ns._reload_pat_models()
    meta: dict[str, dict[str, Any]] = {}
    try:
        data = load_models_config()
        meta = {str(model.get("id")): model for model in data.get("models", [])
                if model.get("provider") == "traepat" and model.get("id")}
    except Exception:
        meta = {}
    for model_id, record in PAT_DISCOVERED_MODELS.items():
        meta.setdefault(model_id, {
            "id": model_id,
            "name": record.get("name") or model_id,
            "max_input": record.get("max_input"),
            "reasoning": bool(record.get("reasoning")),
            "images": bool(record.get("images")),
            "catalog_discovered": True,
        })
    return meta


def pat_gateway_is_plus(model: str) -> bool:
    _ns._reload_pat_models()
    return model in _ns.PAT_PLUS_MODELS


def is_pat_model(model: str) -> bool:
    _ns._reload_pat_models()
    return model in _ns.PAT_MODELS


_reload_pat_models()
