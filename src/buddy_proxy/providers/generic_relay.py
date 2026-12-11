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

        client = await self._get_client()
        try:
            request = client.build_request(
                "POST",
                endpoint,
                json=upstream_body,
                headers=self._auth_headers(stream=stream),
            )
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
                _pass_through_stream(response),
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

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=_TIMEOUT)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()


async def _pass_through_stream(response: httpx.Response) -> AsyncIterator[bytes]:
    try:
        async for chunk in response.aiter_bytes():
            if chunk:
                yield chunk
    finally:
        await response.aclose()
