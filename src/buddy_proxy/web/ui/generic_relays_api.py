"""Local settings UI APIs for configuration-driven generic relay providers."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from typing import Any
from urllib.parse import urlparse

from fastapi import HTTPException, Request

from buddy_proxy.core import settings as settings_mod
from buddy_proxy.core.state import app, get_state
from buddy_proxy.providers.generic_relay import (
    GenericRelayConfigError,
    GenericRelayProvider,
    _ID_RE,
    config_to_dict,
    delete_api_key,
    load_relay_configs,
    public_config,
    write_api_key,
    write_relay_configs,
)

from .common import _ensure_local, _ms


def _bad_config(exc: Exception) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={"error": {"message": str(exc) or "通用渠道配置无效"}},
    )


def _ensure_ui_request(request: Request) -> None:
    _ensure_local(request)
    # 本机接口仍可能被恶意网页跨站调用；浏览器会带 Origin，非浏览器本机工具通常不带。
    origin = request.headers.get("origin")
    if origin and urlparse(origin).netloc != request.headers.get("host", ""):
        raise HTTPException(
            status_code=403,
            detail={"error": {"message": "拒绝跨站管理请求"}},
        )


async def _sync_providers() -> list[Any]:
    """Replace only generic relay instances with the latest local config."""
    state = get_state()
    providers = getattr(state, "providers", None)
    if not isinstance(providers, dict):
        providers = {}
        state.providers = providers
    try:
        configs = load_relay_configs()
    except GenericRelayConfigError as exc:
        raise _bad_config(exc) from exc

    configured_ids = {cfg.id for cfg in configs}
    old_providers: list[GenericRelayProvider] = []
    next_providers: dict[str, GenericRelayProvider] = {}

    for pid, provider in list(providers.items()):
        if not isinstance(provider, GenericRelayProvider):
            continue
        if pid not in configured_ids:
            old_providers.append(provider)
            providers.pop(pid, None)

    for cfg in configs:
        existing = providers.get(cfg.id)
        if (
            isinstance(existing, GenericRelayProvider)
            and config_to_dict(existing.config) == config_to_dict(cfg)
        ):
            # 没变化就复用实例和连接池，避免保存 A 渠道时掐断 B/C 的进行中 SSE。
            next_providers[cfg.id] = existing
            continue
        if isinstance(existing, GenericRelayProvider):
            old_providers.append(existing)
        next_providers[cfg.id] = GenericRelayProvider(cfg)

    providers.update(next_providers)
    for provider in old_providers:
        await provider.aclose()
    return configs


@app.get("/ui/api/generic-relays")
async def generic_relays_get(request: Request):
    _ensure_ui_request(request)
    try:
        configs = load_relay_configs()
    except GenericRelayConfigError as exc:
        raise _bad_config(exc) from exc
    return {"relays": [public_config(cfg) for cfg in configs]}


@app.post("/ui/api/generic-relays/save")
async def generic_relays_save(request: Request):
    _ensure_ui_request(request)
    body = await request.json()
    raw = body.get("relay") if isinstance(body, dict) and isinstance(body.get("relay"), dict) else body
    if not isinstance(raw, dict):
        raise HTTPException(
            status_code=400,
            detail={"error": {"message": "缺少 relay 配置对象"}},
        )

    api_key = ""
    if isinstance(body, dict):
        api_key = str(body.get("api_key") or raw.get("api_key") or "").strip()

    try:
        cfg = _parse_and_validate(raw)
        existing = {item.id: item for item in load_relay_configs()}
    except GenericRelayConfigError as exc:
        raise _bad_config(exc) from exc

    old = existing.get(cfg.id)
    if old is not None:
        # 表单只暴露常用字段；手改配置里的环境变量、自定义 key 文件和请求头不能
        # 因为一次 UI 保存被抹掉。
        cfg = replace(
            cfg,
            api_key_env=cfg.api_key_env or old.api_key_env,
            api_key_file=cfg.api_key_file or old.api_key_file,
            headers=cfg.headers or old.headers,
        )

    if api_key:
        # UI 明确录入新 key 后，默认 key 文件应成为权威来源；否则合并保留下来的
        # env/custom file 会继续优先，导致新 key 写了却不生效。
        cfg = replace(cfg, api_key_env=None, api_key_file=None)

    state = get_state()
    current_provider = (getattr(state, "providers", {}) or {}).get(cfg.id)
    if current_provider is not None and not isinstance(current_provider, GenericRelayProvider):
        raise HTTPException(
            status_code=400,
            detail={"error": {"message": f"渠道 id {cfg.id} 已被内置通道占用，请换一个 id"}},
        )

    if api_key:
        try:
            write_api_key(cfg.id, api_key)
        except GenericRelayConfigError as exc:
            raise _bad_config(exc) from exc
    elif old is None:
        # New channels must have a credential source. Environment-based configs are
        # accepted when api_key_env points at a currently non-empty variable.
        import os

        env_name = cfg.api_key_env or f"GENERIC_RELAY_{cfg.id.upper().replace('-', '_')}_API_KEY"
        if not os.environ.get(env_name, "").strip():
            raise HTTPException(
                status_code=400,
                detail={"error": {"message": "新渠道需要填写 API Key"}},
            )

    configs = [item for item in load_relay_configs() if item.id != cfg.id]
    configs.append(cfg)
    configs.sort(key=lambda item: item.id)
    try:
        write_relay_configs(configs)
        await _sync_providers()
    except GenericRelayConfigError as exc:
        raise _bad_config(exc) from exc
    except OSError as exc:
        raise HTTPException(
            status_code=500,
            detail={"error": {"message": f"保存通用渠道配置失败：{exc}"}},
        ) from exc

    saved = next(item for item in load_relay_configs() if item.id == cfg.id)
    return {"ok": True, "relay": public_config(saved)}


@app.post("/ui/api/generic-relays/delete")
async def generic_relays_delete(request: Request):
    _ensure_ui_request(request)
    body = await request.json()
    relay_id = str(body.get("id") or "").strip().lower()
    if not _ID_RE.fullmatch(relay_id):
        raise HTTPException(
            status_code=400,
            detail={"error": {"message": "渠道 id 非法"}},
        )
    try:
        configs = [cfg for cfg in load_relay_configs() if cfg.id != relay_id]
        write_relay_configs(configs)
        await _sync_providers()
    except GenericRelayConfigError as exc:
        raise _bad_config(exc) from exc
    except OSError as exc:
        raise HTTPException(
            status_code=500,
            detail={"error": {"message": f"删除通用渠道失败：{exc}"}},
        ) from exc

    delete_api_key(relay_id)
    state = get_state()
    disabled = set(getattr(state, "disabled_providers", set()) or set())
    if relay_id in disabled:
        disabled.discard(relay_id)
        state.disabled_providers = disabled
        settings_mod.save_settings({"disabled_providers": sorted(disabled)})
    default_model = getattr(state, "default_model", None)
    if isinstance(default_model, str) and default_model.startswith(relay_id + "/"):
        state.default_model = None
        settings_mod.save_settings({"default_model": ""})
    return {"ok": True, "id": relay_id}


@app.post("/ui/api/generic-relays/test")
async def generic_relays_test(request: Request):
    _ensure_ui_request(request)
    body = await request.json()
    relay_id = str(body.get("provider") or body.get("id") or "").strip()
    model = str(body.get("model") or "").strip()
    prompt = str(body.get("prompt") or "只回复两个字：可用").strip() or "hi"
    if not relay_id or not model:
        raise HTTPException(
            status_code=400,
            detail={"error": {"message": "缺少 provider 或 model"}},
        )

    state = get_state()
    provider = (getattr(state, "providers", {}) or {}).get(relay_id)
    if not isinstance(provider, GenericRelayProvider):
        raise HTTPException(
            status_code=404,
            detail={"error": {"message": f"通用渠道 {relay_id} 未注册或未保存成功"}},
        )
    if not provider.accepts_model(f"{relay_id}/{model}"):
        raise HTTPException(
            status_code=400,
            detail={"error": {"message": f"渠道 {relay_id} 没有模型 {model}"}},
        )

    started = time.time()
    max_tokens = 256
    anthropic_body = {
        "model": f"{relay_id}/{model}",
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    }
    try:
        if provider.config.wire_api == "anthropic-messages":
            response = await provider.forward(anthropic_body, "anthropic", anthropic_body)
        else:
            # UI 测试覆盖 Claude Code 这条关键路径：Anthropic 请求先转 chat，
            # provider 再把 OpenAI 响应转回 Anthropic。
            from buddy_proxy.protocols.anthropic_adapter import anthropic_to_chat

            chat_body = anthropic_to_chat(anthropic_body)
            response = await provider.forward(chat_body, "anthropic", anthropic_body)
    except HTTPException as exc:
        detail = exc.detail
        message = detail.get("error", {}).get("message") if isinstance(detail, dict) else str(detail)
        return {"ok": False, "status": exc.status_code, "latency_ms": _ms(started), "error": message}
    except Exception as exc:  # noqa: BLE001 - UI needs the readable failure
        return {"ok": False, "latency_ms": _ms(started), "error": str(exc)[:300]}

    latency_ms = _ms(started)
    try:
        payload = json.loads(response.body)
    except Exception:
        return {"ok": False, "latency_ms": latency_ms, "error": "上游返回了无法解析的响应"}
    if getattr(response, "status_code", 200) >= 400 or payload.get("error"):
        err = payload.get("error")
        message = err.get("message") if isinstance(err, dict) else str(err)
        return {
            "ok": False,
            "status": getattr(response, "status_code", 502),
            "latency_ms": latency_ms,
            "error": message or "上游返回错误",
        }

    content = ""
    blocks = payload.get("content") or []
    content = "\n".join(
        block.get("text", "") for block in blocks
        if isinstance(block, dict) and block.get("type") == "text"
    ).strip()
    return {
        "ok": True,
        "latency_ms": latency_ms,
        "provider": relay_id,
        "model": payload.get("model") or model,
        "content": (content or "(空回复)")[:600],
        "usage": payload.get("usage") or {},
    }


def _parse_and_validate(raw: dict[str, Any]):
    # Imported here to keep the public module surface focused for route registration.
    from buddy_proxy.providers.generic_relay import _parse_relay

    return _parse_relay(raw)
