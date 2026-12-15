"""PAT 上游模型目录拉取（``get_detail_param``）与运行时发现合并。

静态 ``models_config.json`` 仍决定人工核过的费率、额度包和窗口；这里只负责
把上游新上线、但还没来得及写进配置的对话模型发现到当前进程的目录里。刷新结果
不落盘（与 trae / copilot 的「重新拉取」一致），重启后回到静态目录。
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
from typing import Any

import buddy_proxy.trae.pat as _ns

from ..cn_catalog import _as_obj, _INTERNAL_CONFIG_NAMES
from .config import _EXCHANGE_TIMEOUT_S, _PLUS_GATEWAY, ensure_pat_config
from .credentials import _pat_headers
from . import net

log = logging.getLogger(__name__)


def _default_function() -> str:
    return os.environ.get("WB_TRAE_NATIVE_FUNCTION", "chat_v3")


def fetch_catalog_table(plus: str, credentials: Any, function: str) -> list[dict[str, Any]]:
    """拉单个 function 表的原始 ``config_info_list``。"""
    request = urllib.request.Request(
        f"{plus}/api/ide/v1/get_detail_param",
        data=json.dumps({"function": function,
                         "need_prompt": False, "poly_prompt": False}).encode("utf-8"),
        method="POST",
        headers=_pat_headers(credentials, "*/*"),
    )
    with net.open_direct(request, timeout=_EXCHANGE_TIMEOUT_S) as response:
        raw = json.loads(response.read().decode("utf-8", errors="replace"))
    entries = raw.get("config_info_list") or []
    return [entry for entry in entries if isinstance(entry, dict)]


def parse_catalog_entry(entry: dict[str, Any], function: str = "") -> dict[str, Any] | None:
    """把一条上游目录归一为 PAT 发现记录；非对话/隐藏/自定义条目返回 None。"""
    name = entry.get("config_name")
    if not isinstance(name, str) or not name:
        return None
    if name.startswith("custom_model") or "//" in name or name in _INTERNAL_CONFIG_NAMES:
        return None
    if entry.get("config_switch") is False or entry.get("is_invisible_to_user") is True:
        return None

    display = _as_obj(entry.get("display_config"))
    if display.get("is_custom_model") or display.get("builder"):
        return None

    context = entry.get("context_window_tokens")
    dev_window = context.get("dev") if isinstance(context, dict) else None
    max_window = context.get("max") if isinstance(context, dict) else None
    max_input = dev_window if isinstance(dev_window, int) else max_window
    model_type = entry.get("model_type") or display.get("model_type")
    features = display.get("features")
    reasoning_enabled = (
        isinstance(features, dict)
        and isinstance(features.get("reasoning"), dict)
        and features["reasoning"].get("enable") is True
    )
    reasoning = bool(display.get("reasoning")) or reasoning_enabled or model_type == "reasoning_model"

    return {
        # PAT 对外 id 走小写归一；上游真名保留在 upstream/config 里，转发时原样发。
        "id": name.lower(),
        "config_name": name,
        "upstream_model": name,
        "display_name": display.get("display_name") or name,
        "max_input": max_input if isinstance(max_input, int) else None,
        "reasoning": reasoning,
        "images": bool(display.get("multimodal")),
        "function": function,
    }


def refresh_pat_catalog() -> dict[str, Any]:
    """经本地网关同款 PAT 链路强拉目录并合并进运行时模型表。

    默认 function 表失败按整体失败处理；solo_agent 等补充表失败只降级，不影响
    默认目录。已在静态配置中的模型始终以人工配置为准，刷新不会覆盖费率/额度包。
    """
    profiles = ensure_pat_config()
    profile = profiles[0]
    credentials = _ns._get_profile_credentials(profile)
    plus = os.environ.get(_PLUS_GATEWAY, "").strip().rstrip("/")
    if not plus:
        raise RuntimeError("PAT 模型服务未配置")

    default_fn = _default_function()
    functions = {default_fn, "solo_agent"}
    functions.update(str(fn) for fn in _ns.PAT_MODEL_FUNCTIONS.values() if fn)

    tables: dict[str, list[dict[str, Any]]] = {}
    first_error: Exception | None = None
    for function in sorted(functions):
        try:
            tables[function] = fetch_catalog_table(plus, credentials, function)
        except Exception as exc:  # noqa: BLE001 - 补充表降级；默认表单独裁决
            if first_error is None:
                first_error = exc
            log.warning("PAT 目录拉取失败（function=%s）: %s", function, type(exc).__name__)

    if default_fn not in tables:
        raise RuntimeError(f"PAT 默认模型目录拉取失败: {type(first_error).__name__ if first_error else 'unknown'}")

    default_records = [
        record for entry in tables[default_fn]
        if (record := parse_catalog_entry(entry, default_fn)) is not None
    ]
    default_names = {record["config_name"] for record in default_records}
    merged: dict[str, dict[str, Any]] = {}
    for record in default_records:
        merged.setdefault(record["config_name"], record)

    for function, entries in tables.items():
        if function == default_fn:
            continue
        for entry in entries:
            record = parse_catalog_entry(entry, function)
            if record is None:
                continue
            existing = merged.get(record["config_name"])
            if existing is None:
                # 只在默认表没有该模型时采用 function 覆盖；否则默认表已经能路由。
                merged[record["config_name"]] = record
            elif record["config_name"] not in default_names:
                existing["function"] = function

    added = _ns.merge_discovered_catalog(list(merged.values()))
    log.info("PAT 目录刷新：上游 %d 条，运行时新增 %d 个", len(merged), len(added))
    return {"count": len(merged), "added": added}
