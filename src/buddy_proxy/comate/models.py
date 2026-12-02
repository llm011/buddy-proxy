"""Comate 动态模型目录与上游声明的推理参数。"""

from __future__ import annotations

from typing import Any

_ORDER = ("low", "medium", "high", "max")


def public_id(model_id: str) -> str:
    return f"comate/{model_id}"


def upstream_id(model: str) -> str:
    return model.strip()[7:] if model.strip().startswith("comate/") else ""


def levels_of(info: dict[str, Any] | None) -> list[str]:
    raw = (info or {}).get("effortConfig")
    levels = raw.get("levels") if isinstance(raw, dict) else None
    out = []
    for level in levels or []:
        value = level if isinstance(level, str) else level.get("value") if isinstance(level, dict) else None
        if isinstance(value, str) and value:
            out.append(value)
    return out


def _clamp_effort(asked: str, levels: list[str]) -> str | None:
    if asked in levels:
        return asked
    try:
        rank = _ORDER.index(asked)
    except ValueError:
        return None
    below = [v for v in levels if v in _ORDER and _ORDER.index(v) <= rank]
    return below[-1] if below else levels[0] if levels else None


def resolve_thinking(info: dict[str, Any] | None, body: dict[str, Any]) -> dict[str, Any]:
    """只发送 config 明确支持的字段；模型未入目录时保持缺省，不按名称猜。"""
    if not info or info.get("requestType") == "COMATE_DEFAULT_MODE" or info.get("supportThinking") is not True:
        return {}
    asked = str(body.get("reasoning_effort") or "").strip().lower()
    if asked in ("auto", "default"):
        asked = ""
    if asked == "xhigh":
        asked = "max"
    if asked == "minimal":
        asked = "low+off"
    off = asked in ("none", "low+off")
    want = "low" if asked == "low+off" else asked
    levels = levels_of(info)
    thinking_cfg = info.get("thinkingConfig")
    effort_cfg = info.get("effortConfig")
    out: dict[str, Any] = {}
    if isinstance(thinking_cfg, dict) and thinking_cfg.get("switchable") is True:
        out["thinkingEnabled"] = not off if asked else True
    if levels:
        default = effort_cfg.get("defaultLevel") if isinstance(effort_cfg, dict) else None
        fallback = default if default in levels else levels[0]
        out["effort"] = (_clamp_effort(want, levels) if want and not off else None) or fallback
    return out


def to_public_model(info: dict[str, Any]) -> dict[str, Any] | None:
    model_id = info.get("modelId") or info.get("id")
    if not isinstance(model_id, str) or not model_id:
        return None
    levels = levels_of(info)
    support_thinking = info.get("supportThinking") is True
    auto = info.get("requestType") == "COMATE_DEFAULT_MODE"
    efforts = [] if auto or not support_thinking else levels[:]
    thinking_cfg = info.get("thinkingConfig")
    if efforts and isinstance(thinking_cfg, dict) and thinking_cfg.get("switchable") is True:
        efforts.insert(0, "none")
    try:
        context = round(float(info.get("maxContextWindow") or 0) * 1000)
    except (TypeError, ValueError):
        context = 0
    out: dict[str, Any] = {
        "id": public_id(model_id),
        "object": "model",
        "created": 0,
        "owned_by": "comate",
        "name": str(info.get("displayName") or model_id),
        "description": f"文心快码 Comate · {info.get('displayName') or model_id}",
        "reasoning": bool(support_thinking and not auto),
        "tool_call": True,
        # 第一版仅做文本桥接；未上传 IMAGE contexts 前不能宣称支持图片。
        "attachment": False,
        "max_input": context or None,
        "upstream_config": {
            "supportThinking": info.get("supportThinking"),
            "thinkingConfig": thinking_cfg,
            "effortConfig": info.get("effortConfig"),
            "requestType": info.get("requestType"),
        },
    }
    if efforts:
        out["efforts"] = efforts
    return out
