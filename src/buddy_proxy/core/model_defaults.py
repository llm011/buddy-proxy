"""Defaults are keyed by channel + stable public model, not by the order chain."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

SETTING_KEY = "model_defaults"
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
PROTOCOLS = ("openai", "responses", "anthropic")


@dataclass(frozen=True)
class Effort:
    levels: tuple[str, ...] = ()
    inherited: str | None = None
    # Wire modes only apply to the exact target, never to a fallback candidate.
    wire: str = "chat"
    protocols: tuple[str, ...] = PROTOCOLS


def effort_levels(values: Any) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple)):
        return ()
    supported = {value.lower() for value in values if isinstance(value, str)}
    return tuple(level for level in EFFORT_LEVELS if level in supported)


def normalize_settings(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict):
        return {}
    result = {}
    for key, value in raw.items():
        if not isinstance(key, str) or len(key) > 512 or not isinstance(value, dict):
            continue
        provider, _, model = key.partition("/")
        if not provider.strip() or not model.strip():
            continue
        entry = {}
        effort = value.get("effort")
        window = value.get("window")
        if effort in EFFORT_LEVELS:
            entry["effort"] = effort
        if type(window) is int and 0 < window <= 10_000_000:
            entry["window"] = window
        if entry:
            result[f"{provider.strip()}/{model.strip()}"] = entry
    return result


def configured(state: Any, provider: str, model: str) -> dict:
    return (getattr(state, "model_defaults", None) or {}).get(f"{provider}/{model}", {})


def explicit_effort(body: dict, original: dict | None) -> bool:
    # Presence matters: false, zero, none and null must not silently enable thinking.
    for source in (body, original or {}):
        if any(k in source for k in ("reasoning_effort", "thinking", "enable_thinking",
                                     "strength", "thinking_level", "reasoning_level")):
            return True
        for key in ("reasoning", "output_config"):
            value = source.get(key)
            if isinstance(value, dict) and "effort" in value:
                return True
            if key == "reasoning" and key in source and not isinstance(value, dict):
                return True
    return False


def inject_effort(body: dict, original: dict | None, protocol: str, effort: str,
                  capability: Effort) -> tuple[dict, dict | None]:
    if (effort not in capability.levels or protocol not in capability.protocols
            or explicit_effort(body, original)):
        return body, original
    if capability.wire == "deepseek" and protocol != "openai":
        if original is None:
            return body, original
        field = "reasoning" if protocol == "responses" else "output_config"
        existing = original.get(field)
        if field in original and not isinstance(existing, dict):
            return body, original
        return body, {**original, field: {**(existing or {}), "effort": effort}}
    return {**body, "reasoning_effort": effort}, original


def explicit_window(body: dict, original: dict | None) -> bool:
    return any(key in source for source in (body, original or {}) for key in (
        "context_window", "context_length", "memory_profile_key", "is_max_mode",
    ))
