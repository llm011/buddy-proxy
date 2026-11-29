"""动态模型目录：ID、显示名、积分倍率、上下文和图片能力均来自上游。"""

from __future__ import annotations

import datetime as dt
import time
from typing import Any
from zoneinfo import ZoneInfo

# 仅用于未登录时说明能力；有账号后上游目录按账号刷新，不猜模型 ID。
FALLBACK_MODELS = [
    {"model_id": "GLM-5.2", "model_name": "GLM-5.2", "context_window": 202752, "max_tokens": 65536},
    {"model_id": "glm-5.3-flash", "model_name": "GLM-5.3-Flash", "context_window": 1048576, "max_tokens": 65536, "supports_images": True},
    {"model_id": "deepseek-v4.1-flash-1017", "model_name": "DeepSeek-V4.1-Flash-1017", "context_window": 1048576, "max_tokens": 65536, "supports_images": True},
    {"model_id": "glm-5.3", "model_name": "GLM-5.3", "context_window": 1048576, "max_tokens": 65536, "supports_images": False},
    {"model_id": "kimi-k3.1-pro", "model_name": "Kimi-K3.1-Pro", "context_window": 1048576, "max_tokens": 65536, "supports_images": True},
    {"model_id": "kimi-k3", "model_name": "Kimi-K3", "context_window": 1048576, "max_tokens": 65536, "supports_images": True},
    {"model_id": "glm-5.2-sft-harmony", "model_name": "GLM-5.2-ArkTS-SPARK", "context_window": 202752, "max_tokens": 65535},
    {"model_id": "openpangu-2.1-pro", "model_name": "OpenPangu-2.1-Pro", "context_window": 524288, "max_tokens": 65535},
]


def current_credit(raw: dict[str, Any], now: dt.datetime | None = None) -> dict[str, Any]:
    credits = raw.get("credit") if isinstance(raw.get("credit"), list) else []
    valid = [c for c in credits if isinstance(c, dict) and str(c.get("status") or "0") == "0"]
    if not valid:
        return {}
    off_peak = [c for c in valid if c.get("time_slot_id") == "off_peak"]
    if off_peak:
        hour = (now or dt.datetime.now(ZoneInfo("Asia/Shanghai"))).hour
        if hour >= 21 or hour < 8:
            return off_peak[0]
    return next((c for c in valid if c.get("time_slot_id") in (None, "default")), valid[0])


def parse_models(payload: dict[str, Any]) -> list[dict[str, Any]]:
    rows = payload.get("builtinModels") if isinstance(payload, dict) else None
    out = []
    for raw in rows or []:
        if not isinstance(raw, dict) or not raw.get("enable") or not raw.get("display_enabled"):
            continue
        model_id = str(raw.get("model_id") or "").strip()
        if not model_id:
            continue
        credit = current_credit(raw)
        ratio = str(credit.get("ratio_display") or "").rstrip("xX")
        try:
            multiplier = float(ratio) if ratio else None
        except ValueError:
            multiplier = None
        out.append({
            "id": model_id,
            "name": str(raw.get("model_name") or model_id),
            "description": str(raw.get("model_desc") or ""),
            "context_length": int(raw.get("context_window") or 0) or None,
            "max_output_tokens": int(raw.get("max_tokens") or 0) or None,
            "supports_images": bool(raw.get("supports_images")),
            "supports_tools": True,
            "multiplier": multiplier,
            "credit": credit,
            "raw": raw,
        })
    return out


def model_to_openai(model: dict[str, Any], provider_id: str) -> dict[str, Any]:
    name = model["name"]
    if model.get("multiplier") is not None:
        name += f"（{model['multiplier']:g}x）"
    return {
        "id": model["id"], "object": "model", "owned_by": provider_id,
        "name": name, "description": model.get("description") or "",
        "context_length": model.get("context_length"),
        "max_output_tokens": model.get("max_output_tokens"),
        "supports_images": model.get("supports_images", False),
        "supports_tools": True, "multiplier": model.get("multiplier"),
        "credit": model.get("credit") or {},
    }


class CatalogCache:
    ttl_s = 3600

    def __init__(self):
        self.models: list[dict[str, Any]] = []
        self.account_id = ""
        self.fetched_at = 0.0
        self.error = ""

    @property
    def fresh(self) -> bool:
        return bool(self.models) and time.time() - self.fetched_at < self.ttl_s

    def store(self, account_id: str, models: list[dict[str, Any]]) -> None:
        if self.account_id != account_id:
            self.models = []
        self.account_id = account_id
        self.models = models
        self.fetched_at = time.time()
        self.error = ""
