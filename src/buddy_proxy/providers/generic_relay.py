"""Configuration-driven generic downstream relay providers.

This module is the local-only extension point for OpenAI Chat Completions and
Anthropic Messages compatible gateways. It deliberately contains no endpoint,
provider name, model id, or credential: every deployment supplies those in
``~/.buddy-proxy/generic_relays.json`` and a separate owner-only key file/environment.

The design follows ``yuntoken``: the proxy remains a thin pass-through for the
configured wire protocol. Static model metadata is preferred because upstream
gateways often do not expose reliable capability/window fields.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Sequence

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from buddy_proxy.core.send_trace import note_send
from ..core.errors import describe_exception
from ..core.paths import state_dir, state_file
from ..core.settings import KNOWN_PROVIDER_IDS
from .base import BaseProvider

log = logging.getLogger(__name__)

CONFIG_NAME = "generic_relays.json"
_KEY_DIR_NAME = "generic_relays"
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")
_WIRE_OPENAI_CHAT = "openai-chat"
_WIRE_ANTHROPIC = "anthropic-messages"
_WIRE_APIS = frozenset({_WIRE_OPENAI_CHAT, _WIRE_ANTHROPIC})
_AUTH_BEARER = "bearer"
_AUTH_X_API_KEY = "x-api-key"
_AUTH_MODES = frozenset({_AUTH_BEARER, _AUTH_X_API_KEY})

_TIMEOUT = httpx.Timeout(connect=20.0, read=300.0, write=60.0, pool=15.0)
_SSE_HEADERS = {"Cache-Control": "no-cache", "Connection": "close"}
_ANTHROPIC_VERSION = "2023-06-01"
#: 上游（如 Ark / 新 Responses 后端）对输出上限有硬下界 16，低于它的请求直接 400。
#: Claude Code 的 `/model` 切换探测会发 ``max_tokens: 1``，这里和 codex 通道一样
#: 钳到 16：只抬高探测请求的上限，对真实请求（通常上千）无影响。
_MIN_MAX_TOKENS = 16


class GenericRelayConfigError(ValueError):
    """Local relay configuration is invalid.

    Messages must never contain secrets or raw request/response bodies.
    """


@dataclass(frozen=True, slots=True)
class RelayConfig:
    id: str
    name: str
    base_url: str
    wire_api: str
    auth_mode: str
    api_key_env: str | None
    api_key_file: Path | None
    headers: dict[str, str]
    models: tuple[dict[str, Any], ...]
    discover_models: bool = False
    #: 归一后的额度声明；没声明或声明写错都是 None（额度页不显示本通道）。
    quota: dict[str, Any] | None = None
    #: 配置里**原样**的额度声明。写回时用它而不是 ``quota``：声明写错时
    #: ``quota`` 已被降级成 None，若照它写回，用户在界面上保存一次就把自己的
    #: 声明静默抹掉了（坏声明得回 JSON 里改，界面不该替他删）。
    quota_raw: Any = None
    #: 声明写错的原因（不含凭据）。设置弹窗据此标红，启动时打 warning。
    quota_error: str | None = None


def config_path() -> Path:
    return state_file(CONFIG_NAME)


def _env_key_name(provider_id: str) -> str:
    return "GENERIC_RELAY_" + re.sub(r"[^A-Z0-9]+", "_", provider_id.upper()).strip("_") + "_API_KEY"


def _as_positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
        return number if number > 0 else None
    return None


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return default


def _normalize_wire_api(value: Any) -> str:
    raw = str(value or _WIRE_OPENAI_CHAT).strip()
    aliases = {
        "openai": _WIRE_OPENAI_CHAT,
        "openai-completions": _WIRE_OPENAI_CHAT,
        "openai-chat": _WIRE_OPENAI_CHAT,
        "chat-completions": _WIRE_OPENAI_CHAT,
        "anthropic": _WIRE_ANTHROPIC,
        "anthropic-messages": _WIRE_ANTHROPIC,
        "messages": _WIRE_ANTHROPIC,
    }
    wire = aliases.get(raw.lower())
    if wire is None:
        raise GenericRelayConfigError(
            f"unsupported api/wire protocol {raw!r}; supported: openai-chat, anthropic-messages"
        )
    return wire


def _normalize_auth_mode(value: Any, wire_api: str, *, auth_header: bool = False) -> str:
    if auth_header:
        return _AUTH_BEARER
    raw = str(value or "").strip().lower()
    if not raw:
        return _AUTH_BEARER if wire_api == _WIRE_OPENAI_CHAT else _AUTH_X_API_KEY
    aliases = {
        "bearer": _AUTH_BEARER,
        "authorization": _AUTH_BEARER,
        "auth-header": _AUTH_BEARER,
        "x-api-key": _AUTH_X_API_KEY,
        "api-key": _AUTH_X_API_KEY,
        "anthropic": _AUTH_X_API_KEY,
    }
    mode = aliases.get(raw)
    if mode is None:
        raise GenericRelayConfigError(f"unsupported auth mode {raw!r}; supported: bearer, x-api-key")
    return mode


#: 额度声明里允许出现的窗口字段。全部可选，但一条窗口至少要给一个能量化
#: 的字段（``remaining_percent`` / ``remaining`` / ``used``+``total``），
#: 否则渲染出来只有一行标题、看着像查询失败。
_QUOTA_WINDOW_FIELDS = (
    "label",
    "remaining_percent",
    "used",
    "total",
    "remaining",
    "reset",
    "unit",
    "note",
    "row_label",
)


def _quota_declaration_error(provider_id: str, raw: Any) -> str | None:
    """校验额度声明；返回错误文案，声明没问题返回 None。

    抽成独立函数是为了让 :func:`_parse_relay` **不因额度声明写错而失败**：
    声明是手改 JSON 的高级配置，写错的概率不低，而它一旦抛异常，整份
    ``generic_relays.json`` 就加载不了——设置弹窗的渠道列表直接 400（实测），
    启动那边整条渠道被跳过，用户看到的是渠道凭空消失、界面上查不出为什么。
    所以这里只校验、错误交由调用方降级成「本渠道不显示额度」+ 告警。
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        return "quota must be an object"
    path = str(raw.get("path") or "").strip()
    if not path.startswith("/"):
        return "quota.path must start with '/' (relative to base_url)"
    windows = raw.get("windows")
    if not isinstance(windows, list) or not windows:
        return "quota.windows must be a non-empty list"

    for i, win in enumerate(windows):
        if not isinstance(win, dict):
            return f"quota.windows[{i}] must be an object"
        unknown = sorted(set(win) - set(_QUOTA_WINDOW_FIELDS))
        if unknown:
            return f"quota.windows[{i}] has unknown keys {unknown}"
        entry = {k: str(win[k]).strip() for k in _QUOTA_WINDOW_FIELDS
                 if isinstance(win.get(k), str) and str(win[k]).strip()}
        if not entry.get("label"):
            return f"quota.windows[{i}].label is required"
        if not (entry.get("remaining_percent") or entry.get("remaining")
                or (entry.get("used") and entry.get("total"))):
            return (f"quota.windows[{i}] needs remaining_percent, remaining, "
                    "or used+total")
    if isinstance(raw.get("ok_path"), str) and raw["ok_path"].strip():
        # ok_value 必须能当数字比：留个非数字在这里，查询时才会炸，那时错误
        # 已经变成「额度查询失败」，看不出是配置写错了。
        if _as_number(raw.get("ok_value", 0)) is None:
            return "quota.ok_value must be a number"
    return None


def _parse_quota_spec(provider_id: str, raw: Any) -> dict[str, Any] | None:
    """校验配置里的 ``quota`` 声明；没声明就是 None（额度页不显示本通道）。

    **代码只提供机制**：端点路径、字段名、窗口顺序全部来自本机 0600 配置，
    这里不内置任何上游地址或字段名——与本模块「不内置任何 endpoint/provider
    name/model id」的约定一致。

    形状::

        {"path": "/coding_plan/remains",      # 相对 base_url，GET
         "items_path": "model_remains",       # 可选：条目所在的数组字段
         "ok_path": "base_resp.status_code",  # 可选：业务错误码（0 为成功）
         "ok_value": 0,
         "error_path": "base_resp.status_msg",
         "level": "…",                        # 可选：套餐档位
         "windows": [{"label": "5 小时窗口",
                      "remaining_percent": "current_interval_remaining_percent",
                      "reset": "end_time"}, …]}

    **``windows`` 的顺序即语义**：管理页标题行取 ``items[0]``，所以配置里
    把最容易撞到的那档放最前（见 ``providers.base.BaseProvider.quota``）。

    校验已在 :func:`_quota_declaration_error` 里做过，这里只做归一；
    声明本身写错时不会走到这里（调用方降级成不显示额度）。
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        return None
    path = str(raw.get("path") or "").strip()
    windows = raw.get("windows")
    if not path or not isinstance(windows, list):
        return None

    parsed_windows: list[dict[str, str]] = []
    for win in windows:
        if not isinstance(win, dict):
            continue
        entry = {k: str(win[k]).strip() for k in _QUOTA_WINDOW_FIELDS
                 if isinstance(win.get(k), str) and str(win[k]).strip()}
        if entry:
            parsed_windows.append(entry)
    if not parsed_windows:
        return None

    spec: dict[str, Any] = {"path": path, "windows": parsed_windows}
    for key in ("items_path", "ok_path", "error_path", "level"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            spec[key] = value.strip()
    if "ok_path" in spec:
        spec["ok_value"] = _as_number(raw.get("ok_value", 0)) or 0.0
    return spec


def _normalize_model(provider_id: str, item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise GenericRelayConfigError(f"relay {provider_id!r}: model entries must be objects")
    model_id = str(
        item.get("id")
        or item.get("model")
        or item.get("upstream_id")
        or item.get("upstreamId")
        or ""
    ).strip()
    if not model_id:
        raise GenericRelayConfigError(f"relay {provider_id!r}: model id is required")
    # id 是客户端可见的稳定别名；upstream_id 才是真发给下游的模型名。
    # 这样真实模型路径只留在本机 0600 配置里，不会出现在客户端模型选择中。
    upstream_id = str(item.get("upstream_id") or item.get("upstreamId") or model_id).strip()

    context_window = (
        _as_positive_int(item.get("contextWindow"))
        or _as_positive_int(item.get("context_window"))
        or _as_positive_int(item.get("max_input"))
        or _as_positive_int(item.get("max_input_tokens"))
        or _as_positive_int(item.get("input_token_limit"))
        or _as_positive_int(item.get("context_length"))
    )
    max_output = (
        _as_positive_int(item.get("maxTokens"))
        or _as_positive_int(item.get("max_tokens"))
        or _as_positive_int(item.get("max_output"))
        or _as_positive_int(item.get("max_output_tokens"))
    )
    input_modalities = (
        item.get("input")
        or item.get("inputModalities")
        or item.get("input_modalities")
        or item.get("supported_input_modalities")
        or item.get("modalities")
    )
    if isinstance(input_modalities, str):
        input_modalities = [input_modalities]
    if isinstance(input_modalities, list):
        modalities = [str(x).strip().lower() for x in input_modalities if str(x).strip()]
    else:
        modalities = []
    images = _as_bool(item.get("images"), "image" in modalities) or _as_bool(
        item.get("supportsImages"), False
    )
    tool_call = _as_bool(
        item.get("tool_call"),
        _as_bool(item.get("supportsToolCall"), _as_bool(item.get("supports_tool_calls"), False)),
    )
    reasoning = _as_bool(
        item.get("reasoning"),
        _as_bool(
            item.get("supportsReasoning"),
            _as_bool(item.get("supports_reasoning"), _as_bool(item.get("thinking"), False)),
        ),
    )
    name = str(
        item.get("name")
        or item.get("displayName")
        or item.get("display_name")
        or model_id
    ).strip()

    model: dict[str, Any] = {
        "id": model_id,
        "upstream_id": upstream_id,
        "object": "model",
        "created": 0,
        "owned_by": provider_id,
        "name": name,
        "tool_call": tool_call,
        "images": images,
        "reasoning": reasoning,
    }
    if context_window:
        model["context_window"] = context_window
        model["max_input"] = context_window
    if max_output:
        model["max_output"] = max_output
        model["max_output_tokens"] = max_output
    if modalities:
        model["input"] = modalities
        model["input_modalities"] = modalities
    description = item.get("description") or item.get("desc")
    if isinstance(description, str) and description.strip():
        model["description"] = description.strip()
        model["desc"] = description.strip()
    return model


def _parse_relay(item: Any) -> RelayConfig:
    if not isinstance(item, dict):
        raise GenericRelayConfigError("each relay entry must be an object")

    provider_id = str(item.get("id") or item.get("name") or "").strip().lower()
    if not _ID_RE.fullmatch(provider_id):
        raise GenericRelayConfigError(
            "relay id must be 2-63 chars, start with a letter/digit, and contain only "
            "lowercase letters, digits, and hyphens"
        )
    if provider_id in KNOWN_PROVIDER_IDS:
        raise GenericRelayConfigError(
            f"relay id {provider_id!r} is reserved by a built-in provider; choose another id"
        )

    base_url = str(item.get("base_url") or item.get("baseUrl") or item.get("baseURL") or "").strip()
    base_url = base_url.rstrip("/")
    if not base_url:
        raise GenericRelayConfigError(f"relay {provider_id}: base_url is required")
    if not (base_url.startswith("http://") or base_url.startswith("https://")):
        raise GenericRelayConfigError(f"relay {provider_id}: base_url must start with http:// or https://")

    wire_api = _normalize_wire_api(item.get("api") or item.get("wire_api"))
    auth_mode = _normalize_auth_mode(
        item.get("auth") or item.get("auth_mode"),
        wire_api,
        auth_header=_as_bool(item.get("authHeader"), False),
    )

    api_key_env = item.get("api_key_env") or item.get("apiKeyEnv")
    if api_key_env is not None:
        api_key_env = str(api_key_env).strip() or None

    key_file_value = item.get("api_key_file") or item.get("apiKeyFile") or item.get("key_file")
    api_key_file: Path | None = None
    if key_file_value:
        key_path = Path(str(key_file_value)).expanduser()
        api_key_file = key_path if key_path.is_absolute() else state_dir() / key_path

    raw_headers = item.get("headers") or {}
    if not isinstance(raw_headers, dict):
        raise GenericRelayConfigError(f"relay {provider_id}: headers must be an object")
    headers = {str(k): str(v) for k, v in raw_headers.items() if str(k).strip()}

    raw_models = item.get("models") or []
    if not isinstance(raw_models, list):
        raise GenericRelayConfigError(f"relay {provider_id}: models must be a list")
    models = tuple(_normalize_model(provider_id, model) for model in raw_models)
    discover_models = _as_bool(item.get("discover_models") or item.get("discoverModels"), False)
    if not models and not discover_models:
        raise GenericRelayConfigError(
            f"relay {provider_id}: at least one model is required unless discover_models is true"
        )

    display_name = str(
        item.get("display_name") or item.get("displayName") or item.get("name") or provider_id
    ).strip()
    raw_quota = item.get("quota")
    quota_error = _quota_declaration_error(provider_id, raw_quota)
    if quota_error:
        # 额度声明写错不该把整条渠道拖掉（转发、key、模型都是好的）：降级成
        # 「本通道不显示额度」+ 告警，原声明留在 quota_raw 里供界面标红/写回。
        log.warning("relay %s: quota declaration ignored: %s", provider_id, quota_error)
    return RelayConfig(
        id=provider_id,
        name=display_name or provider_id,
        base_url=base_url,
        wire_api=wire_api,
        auth_mode=auth_mode,
        api_key_env=api_key_env,
        api_key_file=api_key_file,
        headers=headers,
        models=models,
        discover_models=discover_models,
        quota=None if quota_error else _parse_quota_spec(provider_id, raw_quota),
        quota_raw=raw_quota,
        quota_error=quota_error,
    )


def load_relay_configs(path: Path | None = None) -> list[RelayConfig]:
    """Load and strictly validate local relay configuration.

    Missing config is an empty mechanism, not an error. Malformed config raises
    :class:`GenericRelayConfigError` so startup can report the bad local file.
    """
    config_file = path or config_path()
    if not config_file.exists():
        return []
    try:
        payload = json.loads(config_file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise GenericRelayConfigError(
            f"{config_file.name} is not valid JSON at line {exc.lineno} column {exc.colno}"
        ) from exc
    except OSError as exc:
        raise GenericRelayConfigError(f"cannot read {config_file.name}: {describe_exception(exc)}") from exc

    if isinstance(payload, list):
        raw_relays = payload
    elif isinstance(payload, dict):
        raw_relays = payload.get("relays") or payload.get("providers") or []
    else:
        raise GenericRelayConfigError("relay config root must be an object or list")
    if not isinstance(raw_relays, list):
        raise GenericRelayConfigError("relay config 'relays' must be a list")

    configs = [_parse_relay(item) for item in raw_relays]
    ids = [cfg.id for cfg in configs]
    if len(ids) != len(set(ids)):
        raise GenericRelayConfigError("relay ids must be unique")
    return configs


def build_generic_relay_providers(path: Path | None = None) -> list["GenericRelayProvider"]:
    """Build providers from local config; one bad entry must not disable all relays."""
    config_file = path or config_path()
    try:
        payload = json.loads(config_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("generic relays config ignored: %s", exc)
        return []

    if isinstance(payload, list):
        raw_relays = payload
    elif isinstance(payload, dict):
        raw_relays = payload.get("relays") or payload.get("providers") or []
    else:
        log.warning("generic relays config root must be an object or list")
        return []
    if not isinstance(raw_relays, list):
        log.warning("generic relays config 'relays' must be a list")
        return []

    providers: list[GenericRelayProvider] = []
    seen: set[str] = set()
    for item in raw_relays:
        try:
            cfg = _parse_relay(item)
            if cfg.id in seen:
                raise GenericRelayConfigError("relay ids must be unique")
            seen.add(cfg.id)
            providers.append(GenericRelayProvider(cfg))
        except Exception as exc:  # noqa: BLE001 - skip only this local relay
            log.warning("generic relay entry skipped: %s", describe_exception(exc))
    return providers


def config_to_dict(cfg: RelayConfig) -> dict[str, Any]:
    """Serialize the canonical config without credentials or runtime fields."""
    models: list[dict[str, Any]] = []
    for model in cfg.models:
        item: dict[str, Any] = {"id": model["id"]}
        if model.get("upstream_id") and model["upstream_id"] != model["id"]:
            item["upstream_id"] = model["upstream_id"]
        if model.get("name"):
            item["name"] = model["name"]
        if model.get("context_window"):
            item["contextWindow"] = model["context_window"]
        if model.get("max_output"):
            item["maxTokens"] = model["max_output"]
        if model.get("input"):
            item["input"] = model["input"]
        if "tool_call" in model:
            item["tool_call"] = model["tool_call"]
        if "images" in model:
            item["images"] = model["images"]
        if "reasoning" in model:
            item["reasoning"] = model["reasoning"]
        if model.get("description"):
            item["description"] = model["description"]
        models.append(item)

    data: dict[str, Any] = {
        "id": cfg.id,
        "name": cfg.name,
        "base_url": cfg.base_url,
        "api": cfg.wire_api,
        "auth": cfg.auth_mode,
        "models": models,
    }
    if cfg.api_key_env:
        data["api_key_env"] = cfg.api_key_env
    if cfg.api_key_file is not None:
        try:
            data["api_key_file"] = str(cfg.api_key_file.relative_to(state_dir()))
        except ValueError:
            data["api_key_file"] = str(cfg.api_key_file)
    if cfg.headers:
        data["headers"] = cfg.headers
    if cfg.discover_models:
        data["discover_models"] = True
    if cfg.quota_raw is not None:
        # 额度声明是纯机制数据（端点与字段名），不含凭据，**原样**写回。
        # 不写回的话，UI 保存一次就把额度卡配置静默抹掉了；写回归一后的
        # ``cfg.quota`` 同样不行——声明写错时它已被降级成 None，照它写回等于
        # 替用户把坏声明删了（坏声明得回 JSON 里改，界面不该替他动）。
        data["quota"] = cfg.quota_raw
    return data


def write_relay_configs(configs: Sequence[RelayConfig], path: Path | None = None) -> Path:
    """Atomically write relay config; the document never contains API keys."""
    target = path or config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    document = {"version": 1, "relays": [config_to_dict(cfg) for cfg in configs]}
    fd, tmp_name = tempfile.mkstemp(prefix=".generic_relays.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(document, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, target)
        os.chmod(target, 0o600)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def key_file_path(provider_id: str) -> Path:
    return state_dir() / _KEY_DIR_NAME / f"{provider_id}.key"


def write_api_key(provider_id: str, api_key: str) -> Path:
    """Write a provider key with owner-only permissions and atomic replacement."""
    key = api_key.strip()
    if not key:
        raise GenericRelayConfigError("API key must not be empty")
    if len(key) > 8192 or any(ord(ch) < 32 or ord(ch) == 127 for ch in key):
        raise GenericRelayConfigError("API key contains invalid characters or is too long")
    target = key_file_path(provider_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(target.parent, 0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{provider_id}.", suffix=".key.tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(key + "\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, target)
        os.chmod(target, 0o600)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def delete_api_key(provider_id: str) -> None:
    try:
        key_file_path(provider_id).unlink()
    except FileNotFoundError:
        pass


def rename_api_key(old_provider_id: str, new_provider_id: str) -> None:
    """Move the UI-managed key file when a provider id is renamed."""
    old_path = key_file_path(old_provider_id)
    new_path = key_file_path(new_provider_id)
    if not old_path.exists():
        return
    new_path.parent.mkdir(parents=True, exist_ok=True)
    os.replace(old_path, new_path)
    os.chmod(new_path, 0o600)


def public_config(cfg: RelayConfig) -> dict[str, Any]:
    """Sanitized config for the local settings UI."""
    key = ""
    provider = GenericRelayProvider(cfg)
    try:
        key = provider._resolve_api_key()
    except Exception:  # noqa: BLE001 - UI should still render config if key file is unreadable
        key = ""
    models = []
    for model in cfg.models:
        models.append({
            "id": model["id"],
            "upstream_id": model.get("upstream_id") or model["id"],
            "name": model.get("name") or model["id"],
            "context_window": model.get("context_window"),
            "max_output": model.get("max_output"),
            "input": model.get("input") or [],
            "tool_call": bool(model.get("tool_call")),
            "images": bool(model.get("images")),
            "reasoning": bool(model.get("reasoning")),
        })
    return {
        "id": cfg.id,
        "name": cfg.name,
        "base_url": cfg.base_url,
        "api": cfg.wire_api,
        "auth": cfg.auth_mode,
        "api_key_env": cfg.api_key_env,
        "has_api_key": bool(key),
        "models": models,
        "discover_models": cfg.discover_models,
        # 声明写错时不静默降级：界面据此标红并提示改 JSON，否则用户只会看到
        # 「额度页没有这个通道」，查不出是配置写错了。
        "has_quota": bool(cfg.quota),
        "quota_error": cfg.quota_error,
    }


def _join_base(base_url: str, suffix: str) -> str:
    base = base_url.rstrip("/")
    if base.endswith("/v1"):
        return base + suffix
    return base + "/v1" + suffix


def _anthropic_error_payload(status_code: int, payload: Any) -> dict[str, Any]:
    """Normalize upstream error bodies for Anthropic-message clients."""
    if isinstance(payload, dict) and payload.get("type") == "error" and isinstance(payload.get("error"), dict):
        return payload

    message = ""
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        message = str(error.get("message") or error.get("type") or "")
    elif isinstance(error, str):
        message = error
    elif isinstance(payload, dict):
        message = str(payload.get("message") or payload.get("detail") or "")
    if not message:
        message = f"upstream request failed with HTTP {status_code}"

    kind_by_status = {
        400: "invalid_request_error",
        401: "authentication_error",
        403: "permission_error",
        404: "not_found_error",
        408: "timeout_error",
        409: "invalid_request_error",
        422: "invalid_request_error",
        429: "rate_limit_error",
        504: "timeout_error",
        529: "overloaded_error",
    }
    kind = kind_by_status.get(status_code, "api_error" if status_code >= 500 else "invalid_request_error")
    return {"type": "error", "error": {"type": kind, "message": message[:1000]}}


class GenericRelayProvider(BaseProvider):
    """One configured generic downstream gateway."""

    route_priority = 50

    def __init__(
        self,
        config: RelayConfig | None = None,
        *,
        provider_id: str = "generic-relay",
        name: str = "Generic Relay",
        base_url: str = "",
        wire_api: str = _WIRE_OPENAI_CHAT,
        auth_mode: str = _AUTH_BEARER,
        api_key: str = "",
        api_key_env: str | None = None,
        api_key_file: Path | str | None = None,
        headers: dict[str, str] | None = None,
        models: Sequence[dict[str, Any]] | None = None,
        discover_models: bool = False,
    ) -> None:
        if config is None:
            config = RelayConfig(
                id=provider_id,
                name=name,
                base_url=base_url,
                wire_api=_normalize_wire_api(wire_api),
                auth_mode=_normalize_auth_mode(auth_mode, wire_api),
                api_key_env=api_key_env,
                api_key_file=Path(api_key_file) if api_key_file else None,
                headers=dict(headers or {}),
                models=tuple(models or ()),
                discover_models=discover_models,
            )
        self.config = config
        self.id = config.id
        self.name = config.name
        self._api_key = api_key
        self._models = list(config.models)
        self._models_error = ""
        self._client: httpx.AsyncClient | None = None

    def models(self) -> Sequence[dict[str, Any]]:
        return list(self._models)

    def accepts_model(self, model: str, aliases: bool = True) -> bool:
        del aliases
        want = (model or "").strip()
        if not want:
            return False
        bare = want.removeprefix(f"{self.id}/")
        return any(str(m.get("id") or "") == bare for m in self._models)

    def _resolve_upstream_model(self, model: str) -> str:
        bare = (model or "").strip().removeprefix(f"{self.id}/")
        for entry in self._models:
            if str(entry.get("id") or "") == bare:
                return str(entry.get("upstream_id") or entry.get("id") or bare)
        return bare

    def _resolve_api_key(self) -> str:
        if self._api_key:
            return self._api_key
        env_name = self.config.api_key_env or _env_key_name(self.id)
        env_key = os.environ.get(env_name, "").strip()
        if env_key:
            return env_key
        if self.config.api_key_file is not None:
            try:
                return self.config.api_key_file.read_text(encoding="utf-8").strip()
            except OSError:
                return ""
        default_key_file = state_dir() / _KEY_DIR_NAME / f"{self.id}.key"
        try:
            return default_key_file.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def ensure_auth(self) -> None:
        missing: list[str] = []
        if not self.config.base_url:
            missing.append("base_url")
        if not self._resolve_api_key():
            missing.append("API key（环境变量或 0600 key 文件）")
        if missing:
            raise HTTPException(
                status_code=401,
                detail={
                    "error": {
                        "message": f"通用中继 {self.id} 未配置完整：缺 {' 与 '.join(missing)}。",
                        "type": "authentication_error",
                    }
                },
            )

    def _auth_headers(self, *, stream: bool) -> dict[str, str]:
        key = self._resolve_api_key()
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if stream else "application/json",
        }
        if self.config.auth_mode == _AUTH_X_API_KEY:
            headers["x-api-key"] = key
            headers["anthropic-version"] = _ANTHROPIC_VERSION
        else:
            headers["Authorization"] = f"Bearer {key}"
        headers.update(self.config.headers)
        return headers

    def _endpoint(self, kind: str) -> str:
        if kind == "chat":
            return _join_base(self.config.base_url, "/chat/completions")
        if kind == "messages":
            return _join_base(self.config.base_url, "/messages")
        if kind == "models":
            suffix = "/models"
            if self.config.wire_api == _WIRE_ANTHROPIC:
                suffix = "/models?limit=1000"
            return _join_base(self.config.base_url, suffix)
        raise AssertionError(kind)

    async def forward(
        self,
        body: dict[str, Any],
        protocol: str,
        original: dict[str, Any] | None = None,
    ) -> StreamingResponse | JSONResponse:
        self.ensure_auth()
        stream = bool(body.get("stream", False))
        public_model = str(body.get("model") or "").strip()
        upstream_model = self._resolve_upstream_model(public_model)

        convert_to_anthropic = False
        if self.config.wire_api == _WIRE_OPENAI_CHAT:
            if protocol == "responses":
                raise HTTPException(
                    status_code=501,
                    detail={
                        "error": {
                            "message": (
                                f"通用中继 {self.id} 配置为 openai-chat，"
                                "但当前客户端使用 Responses 协议；请改用 OpenAI Chat 或 Anthropic Messages 客户端。"
                            ),
                            "type": "unsupported_protocol",
                        }
                    },
                )
            endpoint = self._endpoint("chat")
            upstream_body = {k: v for k, v in body.items() if not k.startswith("_")}
            # /v1/messages 已把 Anthropic 请求转成 chat body；OpenAI 上游响应还要
            # 转回 Anthropic 形状，否则 Claude Code 会收到 choices 而不是 message。
            convert_to_anthropic = protocol == "anthropic"
        elif protocol == "anthropic":
            endpoint = self._endpoint("messages")
            source = original if isinstance(original, dict) and original else body
            upstream_body = {k: v for k, v in source.items() if not k.startswith("_")}
        else:
            raise HTTPException(
                status_code=501,
                detail={
                    "error": {
                        "message": (
                            f"通用中继 {self.id} 配置为 anthropic-messages，"
                            "但当前客户端协议不是 Anthropic Messages；请改用 Claude Code/Anthropic 客户端，"
                            "或把下游配置为 openai-chat。"
                        ),
                        "type": "unsupported_protocol",
                    }
                },
            )

        if upstream_model:
            upstream_body["model"] = upstream_model
        upstream_body["stream"] = stream
        # 低于上游硬下界会被 400 拒掉（Claude Code 切模型探测 max_tokens=1），
        # 且 400 是确定性错误、不会触发 model_order 换档，表现为「切不到该模型」。
        for key in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
            value = upstream_body.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and 0 < value < _MIN_MAX_TOKENS:
                upstream_body[key] = _MIN_MAX_TOKENS

        client = await self._get_client()
        try:
            request = client.build_request(
                "POST",
                endpoint,
                json=upstream_body,
                headers=self._auth_headers(stream=stream),
            )
            note_send()
            response = await client.send(request, stream=True)
        except httpx.TimeoutException as exc:
            log.warning("generic relay %s upstream timeout: %s", self.id, describe_exception(exc))
            raise HTTPException(
                status_code=504,
                detail={"error": {"message": f"generic relay {self.id} upstream timeout", "type": "timeout"}},
            ) from exc
        except httpx.HTTPError as exc:
            log.warning("generic relay %s upstream error: %s", self.id, describe_exception(exc))
            raise HTTPException(
                status_code=502,
                detail={"error": {"message": f"generic relay {self.id} upstream error", "type": "bad_gateway"}},
            ) from exc

        if response.status_code >= 400:
            await response.aread()
            try:
                payload = response.json()
            except Exception:
                payload = {
                    "error": {"message": response.text[:500], "type": "upstream_error"},
                }
            finally:
                await response.aclose()
            if convert_to_anthropic:
                payload = _anthropic_error_payload(response.status_code, payload)
            return JSONResponse(status_code=response.status_code, content=payload)

        if stream:
            if convert_to_anthropic:
                from ..protocols.anthropic_adapter import sse_to_anthropic_stream

                client_model = str((original or {}).get("model") or public_model or upstream_model)
                return StreamingResponse(
                    sse_to_anthropic_stream(response, client_model),
                    media_type="text/event-stream",
                    headers=_SSE_HEADERS,
                )
            return StreamingResponse(
                _pass_through_stream(response, ensure_done=protocol == "openai"),
                media_type="text/event-stream",
                headers=_SSE_HEADERS,
            )

        await response.aread()
        try:
            payload = response.json()
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail={"error": {"message": f"generic relay {self.id} returned non-JSON", "type": "bad_gateway"}},
            ) from exc
        finally:
            await response.aclose()
        if convert_to_anthropic:
            from ..protocols.anthropic_adapter import chat_completion_to_anthropic_message

            payload = chat_completion_to_anthropic_message(payload, original)
        return JSONResponse(content=payload)

    async def fetch_remote_models(self) -> list[dict[str, Any]]:
        """Fetch and normalize the gateway's model catalog without saving it."""
        self.ensure_auth()
        client = await self._get_client()
        try:
            response = await client.get(self._endpoint("models"), headers=self._auth_headers(stream=False))
        except httpx.HTTPError as exc:
            raise GenericRelayConfigError(f"模型接口请求失败：{describe_exception(exc)}") from exc
        if response.status_code >= 400:
            await response.aread()
            detail = response.text[:300]
            raise GenericRelayConfigError(f"模型接口返回 HTTP {response.status_code}：{detail}")
        try:
            payload = response.json()
        except Exception as exc:
            raise GenericRelayConfigError("模型接口返回的不是 JSON") from exc

        entries: Any = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(entries, list):
            models_obj = payload.get("models") if isinstance(payload, dict) else None
            entries = list(models_obj.values()) if isinstance(models_obj, dict) else models_obj
        if not isinstance(entries, list):
            raise GenericRelayConfigError("模型接口格式不支持：缺少 data 或 models 列表")

        discovered: list[dict[str, Any]] = []
        seen: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            raw_id = entry.get("id") or entry.get("model") or entry.get("name")
            if not raw_id:
                continue
            model = _normalize_model(self.id, {**entry, "id": raw_id})
            model_id = str(model["id"])
            if model_id in seen:
                continue
            seen.add(model_id)
            # Discovery candidates use the upstream id as both public alias and
            # upstream id; the form can later give it a neutral public alias.
            model["upstream_id"] = model_id
            discovered.append(model)
        if not discovered:
            raise GenericRelayConfigError("模型接口没有返回可用模型")
        return discovered

    async def refresh_models(self, force: bool = False) -> list[dict[str, Any]]:
        """Discover models from the configured endpoint.

        Static config remains the source of truth for capabilities. Discovery is
        opt-in because many gateways return only ids and no capability metadata.
        """
        del force
        if not self.config.discover_models:
            return list(self._models)
        try:
            discovered = await self.fetch_remote_models()
        except GenericRelayConfigError as exc:
            self._models_error = str(exc)
            raise RuntimeError(exc) from exc
        self._models = discovered
        self._models_error = ""
        return list(self._models)

    def health(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "configured": bool(self.config.base_url and self._resolve_api_key()),
            "wire_api": self.config.wire_api,
            "models": [str(m.get("id")) for m in self._models],
            **({"models_error": self._models_error} if self._models_error else {}),
        }

    def quota(self) -> dict[str, Any] | None:
        """按配置里的 ``quota`` 声明查额度；没声明返回 None（额度页不显示本通道）。

        同步实现：``BenefitsManager`` 经 ``asyncio.to_thread`` 调用（同
        ``deepseek.quota``），所以这里自建一次性同步 client。
        """
        spec = self.config.quota
        if not spec:
            return None
        key = self._resolve_api_key()
        if not key:
            raise RuntimeError(f"通用中继 {self.id} 未配置 API key，无法查询额度")
        return fetch_quota(self.id, self.config.base_url, spec, key,
                           self.config.auth_mode, self.config.headers)

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            # 走 core_net：裸构造的客户端既不认 ``provider_proxy``（relay 的 id
            # 就在那张表里，填了才会生效），``trust_env`` 也是 httpx 默认的
            # True——本机 getproxies() 指着 127.0.0.1:7890，出站会被交给环境
            # 代理，与 core/net.py「服务到上游默认直连」的约定相反。
            from ..core import net as core_net

            self._client = core_net.provider_async_client(self.id, timeout=_TIMEOUT)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()


def _dig(payload: Any, dotted: str) -> Any:
    """按点号路径取值（``a.b.c``）；任一段缺失返回 None。"""
    cur = payload
    for part in dotted.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def fetch_quota(provider_id: str, base_url: str, spec: dict[str, Any], api_key: str,
                auth_mode: str = _AUTH_BEARER,
                extra_headers: dict[str, str] | None = None) -> dict[str, Any]:
    """同步拉一次额度端点并归一成本仓库的 quota 结构。

    拆成独立函数是为了可测（``quota()`` 由 ``to_thread`` 调，签名里塞不进
    mock transport）。``provider_id`` 只用来查 ``provider_proxy``——relay 的
    id 是用户自己起的，所以「按通道配代理」对通用中继同样有效。
    """
    from ..core import net as core_net

    headers = {"Accept": "application/json"}
    if auth_mode == _AUTH_X_API_KEY:
        headers["x-api-key"] = api_key
    else:
        headers["Authorization"] = f"Bearer {api_key}"
    headers.update(extra_headers or {})
    url = _join_base(base_url, spec["path"])
    with core_net.provider_client(provider_id, timeout=15.0) as client:
        resp = client.get(url, headers=headers)
    if resp.status_code >= 400:
        raise RuntimeError(f"额度接口 HTTP {resp.status_code}: {resp.text[:200]}")
    try:
        payload = resp.json()
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("额度接口返回的不是 JSON") from exc
    return parse_quota(payload, spec)


def parse_quota(payload: Any, spec: dict[str, Any]) -> dict[str, Any]:
    """按声明把上游响应映射成 ``{"items": [...], "level": ...}``。

    业务错误码优先于 HTTP 状态码：这类网关习惯返回 200 + ``status_code != 0``，
    只看 HTTP 会把「key 无效」渲染成「额度为 0」。
    """
    if not isinstance(payload, dict):
        raise RuntimeError("额度接口响应不是 JSON 对象")
    if spec.get("ok_path"):
        code = _as_number(_dig(payload, spec["ok_path"]))
        if code is not None and code != float(spec.get("ok_value", 0)):
            detail = _dig(payload, spec.get("error_path") or "") or ""
            raise RuntimeError(f"额度接口业务错误 {code:g}：{str(detail)[:120]}")

    rows: Any = payload
    if spec.get("items_path"):
        rows = _dig(payload, spec["items_path"])
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list) or not rows:
        raise RuntimeError("额度接口没有返回可用的窗口数据")

    items: list[dict[str, Any]] = []
    row_list = [row for row in rows if isinstance(row, dict)]
    # 上游按行分组时（MiniMax 现在只回一行，但这个声明是给任意中继用的），
    # 每行 × 每个窗口展开成一条，label 带行标识——只读第一行会把其余行静默
    # 丢掉，界面上不会有任何异样。行标识优先取声明的 ``row_label``，没声明就
    # 用序号；**刻意不用 ``#N``**：那个形状是「账号序号」的约定（见
    # ``benefits._quota_account_count`` / ``load_balance.remaining_by_account``），
    # 用了会让单通道被误判成多账号、凭空多出负载均衡开关。
    multi_row = len(row_list) > 1
    for idx, row in enumerate(row_list, start=1):
        for win in spec["windows"]:
            prefix = ""
            if multi_row:
                ident = str(_dig(row, win["row_label"]) or "").strip() if win.get("row_label") else ""
                prefix = f"{ident or f'第 {idx} 行'} · "
            item: dict[str, Any] = {"label": prefix + win["label"]}
            # 上游只给比例时没有绝对分母：used/total 留 None，前端只渲染百分比。
            # 拿 remaining_percent 反推 used 会让「已用 X%」看着像上游真报了数。
            item["used"] = None
            item["total"] = None
            item["remaining"] = None
            item["percent"] = None
            remaining_pct = _as_number(_dig(row, win["remaining_percent"])) \
                if win.get("remaining_percent") else None
            if remaining_pct is not None:
                remaining_pct = max(0.0, min(100.0, remaining_pct))
                # 本仓库约定 percent 是**已用**占比（见 codex.upstream.parse_usage），
                # 上游给的是剩余占比，所以要翻过来。
                item["percent"] = round(100.0 - remaining_pct, 1)
                item["remaining"] = round(remaining_pct, 1)
                item["unit"] = "percent"
            for field in ("used", "total", "remaining"):
                if not win.get(field):
                    continue
                number = _as_number(_dig(row, win[field]))
                if number is not None:
                    item[field] = number
                    item["unit"] = win.get("unit") or "count"
            reset = _as_number(_dig(row, win["reset"])) if win.get("reset") else None
            if reset:
                # 毫秒时间戳与秒都要认：声明只给字段名，不给单位。
                item["reset_ts"] = int(reset / 1000) if reset > 1e11 else int(reset)
            # 窗口周期重置，**不填 expire_ts**：填了会让横幅把「每 5 小时重置」误报
            # 成「权益快到期」（见 BaseProvider.quota 的 reset_ts / expire_ts 说明）。
            item["expire_ts"] = None
            if win.get("note"):
                item["note"] = win["note"]
            # 一条窗口一个数都没取到（字段名写错、上游改版）：前端会把它渲染成
            # 「只有标题、数字位空白」的一行，看着像查询失败又看不出为什么。
            # 直接丢掉；全丢光说明声明和响应对不上，整体报错比画一屏空行诚实。
            # 「used 有数但 total 没有」同样算没取到：没有分母前端既画不出水位也
            # 推不出剩余，只能留一行空白。
            if (item["percent"] is None and item["remaining"] is None
                    and not (item["used"] is not None and item["total"] is not None)):
                continue
            items.append(item)
    if not items:
        raise RuntimeError("额度接口响应里没有取到声明的窗口字段（检查 quota 声明的字段名）")

    out: dict[str, Any] = {"items": items}
    level = spec.get("level")
    if level:
        out["level"] = level if isinstance(level, str) else str(level)
    return out


_SSE_DONE = b"data: [DONE]\n\n"


def _has_sse_done(tail: bytes) -> bool:
    """流末尾是否以 ``data: [DONE]`` 收尾（容忍没有尾随空行/换行）。"""
    return tail.rstrip().endswith(b"data: [DONE]")


async def _pass_through_stream(response: httpx.Response, *, ensure_done: bool = False) -> AsyncIterator[bytes]:
    """原样透传上游 SSE；上游干净 EOF 但漏发 ``[DONE]`` 时补一条（仅 OpenAI 协议）。

    为什么补：有些 OpenAI 兼容网关（如内部 relay）正常生成完、usage chunk
    也发了，却直接 EOF 不发 ``[DONE]`` —— 客户端 SDK 把「没有 [DONE]」当成
    流被掐断（metrics 的 interrupted、ethan 的 salvage/truncated 都会误报）。
    只在**上游正常结束**时补：异常（连接被重置等）原样上抛，不掩盖真中断；
    客户端提前断开时生成器被 aclose，也走不到补发分支。
    ``ensure_done=False`` 用于 Anthropic 原生透传——Anthropic 协议没有
    ``[DONE]`` 这个概念，往里塞会污染严格客户端的 SSE 解析。
    """
    tail = b""
    # 只对明确的上游 SSE 响应补 [DONE]：有的网关在 stream=true 时仍回
    # application/json（如带内错误体），往 JSON 尾巴塞 SSE 帧会把响应写坏。
    content_type = (response.headers.get("content-type") or "").lower()
    sse = "text/event-stream" in content_type
    try:
        async for chunk in response.aiter_bytes():
            if not chunk:
                continue
            tail = (tail + chunk)[-64:]
            yield chunk
        if ensure_done and sse and tail and not _has_sse_done(tail):
            # SSE 事件以空行（\n\n）分隔。上游最后一行可能没有换行（部分网关省略），
            # 只补一个 \n 会让 [DONE] 粘成上一帧 data 的一部分（同一事件），客户端
            # 解析不到 [DONE]；必须按尾部形态补到「空行」帧边界再发。
            if tail.endswith(b"\r\n\r\n") or tail.endswith(b"\n\n"):
                sep = b""
            elif tail.endswith(b"\r\n"):
                sep = b"\r\n"
            elif tail.endswith(b"\n"):
                sep = b"\n"
            else:
                sep = b"\n\n"
            if sep:
                yield sep
            yield _SSE_DONE
    finally:
        await response.aclose()
