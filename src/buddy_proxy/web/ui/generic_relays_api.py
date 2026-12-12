"""Local settings UI APIs for configuration-driven generic relay providers."""

from __future__ import annotations

import asyncio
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
    key_file_path,
    load_relay_configs,
    public_config,
    rename_api_key,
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


def _replace_provider_ref(value: Any, old_id: str, new_id: str) -> Any:
    if not isinstance(value, str):
        return value
    if value == old_id:
        return new_id
    for prefix in (old_id + "/", old_id + ":"):
        if value.startswith(prefix):
            return new_id + value[len(old_id):]
    return value


def _migrate_renamed_provider(old_id: str, new_id: str) -> None:
    """Rewrite saved routing references when a generic provider id changes."""
    saved = settings_mod.load_settings()
    update: dict[str, Any] = {}

    exact_list_fields = (
        "disabled_providers",
        "load_balance",
        "session_rotation",
    )
    for field in exact_list_fields:
        raw = saved.get(field)
        if not isinstance(raw, list):
            continue
        changed = False
        out: list[str] = []
        for item in raw:
            new_item = _replace_provider_ref(item, old_id, new_id)
            changed |= new_item != item
            if isinstance(new_item, str):
                out.append(new_item)
        if changed:
            update[field] = list(dict.fromkeys(out))

    prefixed_list_fields = (
        "disabled_models",
        "hidden_models",
        "disabled_accounts",
    )
    for field in prefixed_list_fields:
        raw = saved.get(field)
        if not isinstance(raw, list):
            continue
        changed = False
        out: list[str] = []
        for item in raw:
            new_item = _replace_provider_ref(item, old_id, new_id)
            changed |= new_item != item
            if isinstance(new_item, str):
                out.append(new_item)
        if changed:
            update[field] = sorted(set(out))

    if isinstance(saved.get("default_model"), str):
        new_default = _replace_provider_ref(saved["default_model"], old_id, new_id)
        if new_default != saved["default_model"]:
            update["default_model"] = new_default

    if saved.get("default_provider") == old_id:
        update["default_provider"] = new_id

    for dict_field in ("model_order", "model_schedules"):
        raw = saved.get(dict_field)
        if not isinstance(raw, dict):
            continue
        changed = False
        new_dict: dict[str, Any] = {}
        for key, value in raw.items():
            new_key = _replace_provider_ref(key, old_id, new_id)
            if new_key != key:
                changed = True
            if dict_field == "model_order" and isinstance(value, list):
                new_value = []
                for target in value:
                    new_target = _replace_provider_ref(target, old_id, new_id)
                    changed |= new_target != target
                    new_value.append(new_target)
                value = new_value
            new_dict[new_key] = value
        if changed:
            update[dict_field] = new_dict

    if not update:
        return

    saved_settings = settings_mod.save_settings(update)
    state = get_state()
    for field in exact_list_fields + prefixed_list_fields:
        if field in update and hasattr(state, field):
            value = update[field]
            setattr(state, field, set(value) if field in prefixed_list_fields or field == "disabled_providers" else set(value))
    if "default_model" in update:
        state.default_model = update["default_model"] or None
    if "default_provider" in update and hasattr(state, "default_provider"):
        state.default_provider = update["default_provider"]
    for dict_field in ("model_order", "model_schedules"):
        if dict_field in update and hasattr(state, dict_field):
            setattr(state, dict_field, update[dict_field])
    # settings save returns merged document; keep state aligned if future fields differ.
    _ = saved_settings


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


@app.post("/ui/api/generic-relays/discover")
async def generic_relays_discover(request: Request):
    _ensure_ui_request(request)
    body = await request.json()
    raw = body.get("relay") if isinstance(body, dict) and isinstance(body.get("relay"), dict) else body
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 relay 配置对象"}})

    api_key = ""
    old_id = ""
    if isinstance(body, dict):
        api_key = str(body.get("api_key") or raw.get("api_key") or "").strip()
        old_id = str(body.get("old_id") or raw.get("old_id") or "").strip().lower()

    try:
        # 发现阶段允许模型目录为空；真正保存时仍要求至少一个模型。
        draft = {**raw, "discover_models": True}
        cfg = _parse_and_validate(draft)
        existing = {item.id: item for item in load_relay_configs()}
        old = existing.get(old_id or cfg.id)
        if old is not None and not api_key:
            cfg = replace(
                cfg,
                api_key_env=cfg.api_key_env or old.api_key_env,
                api_key_file=cfg.api_key_file or old.api_key_file,
                headers=cfg.headers or old.headers,
            )
            # UI-managed keys live at <old-id>.key while the parsed old config has
            # api_key_file=None. A renamed draft must still authenticate with it
            # before the rename is saved and the file is moved.
            if cfg.api_key_file is None and key_file_path(old.id).exists():
                cfg = replace(cfg, api_key_file=key_file_path(old.id))
        provider = GenericRelayProvider(cfg, api_key=api_key)
        models = await provider.fetch_remote_models()
        await provider.aclose()
    except GenericRelayConfigError as exc:
        raise _bad_config(exc) from exc
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - UI needs readable discovery failure
        raise HTTPException(
            status_code=502,
            detail={"error": {"message": f"拉取模型失败：{str(exc)[:300]}"}},
        ) from exc

    return {"ok": True, "models": models}


def _draft_test_content(payload: dict[str, Any], wire_api: str) -> str:
    if wire_api == "anthropic-messages":
        blocks = payload.get("content") or []
        return "\n".join(
            str(block.get("text", ""))
            for block in blocks
            if isinstance(block, dict) and block.get("type") == "text"
        ).strip()
    choices = payload.get("choices") or []
    message = (choices[0] or {}).get("message") or {} if choices else {}
    content = message.get("content") or ""
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    return str(content).strip()


@app.post("/ui/api/generic-relays/test-draft")
async def generic_relays_test_draft(request: Request):
    """Test an unsaved form draft so users can verify protocol/header/key/model."""
    _ensure_ui_request(request)
    body = await request.json()
    raw = body.get("relay") if isinstance(body, dict) and isinstance(body.get("relay"), dict) else body
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 relay 配置对象"}})

    api_key = str(body.get("api_key") or raw.get("api_key") or "").strip() if isinstance(body, dict) else ""
    old_id = str(body.get("old_id") or raw.get("old_id") or "").strip().lower() if isinstance(body, dict) else ""
    model = str(body.get("model") or "").strip() if isinstance(body, dict) else ""

    try:
        draft = {**raw, "discover_models": True}
        cfg = _parse_and_validate(draft)
        existing = {item.id: item for item in load_relay_configs()}
        old = existing.get(old_id or cfg.id)
        if old is not None and not api_key:
            cfg = replace(
                cfg,
                api_key_env=cfg.api_key_env or old.api_key_env,
                api_key_file=cfg.api_key_file or old.api_key_file,
                headers=cfg.headers or old.headers,
            )
            if cfg.api_key_file is None and key_file_path(old.id).exists():
                cfg = replace(cfg, api_key_file=key_file_path(old.id))
        provider = GenericRelayProvider(cfg, api_key=api_key)

        if not model:
            model = str((cfg.models[0] or {}).get("id") or "") if cfg.models else ""
        started = time.time()
        if not model:
            models = await provider.fetch_remote_models()
            await provider.aclose()
            return {
                "ok": True,
                "mode": "models",
                "latency_ms": _ms(started),
                "model_count": len(models),
                "content": f"连接成功，拉到 {len(models)} 个模型",
            }

        prompt = "只回复两个字：可用"
        if cfg.wire_api == "anthropic-messages":
            test_body = {
                "model": model,
                "max_tokens": 32,
                "messages": [{"role": "user", "content": prompt}],
            }
            response = await asyncio.wait_for(
                provider.forward(test_body, "anthropic", test_body), timeout=45
            )
        else:
            test_body = {
                "model": model,
                "max_tokens": 32,
                "stream": False,
                "messages": [{"role": "user", "content": prompt}],
            }
            response = await asyncio.wait_for(
                provider.forward(test_body, "openai"), timeout=45
            )
        latency_ms = _ms(started)
        status_code = getattr(response, "status_code", 200)
        raw_body = getattr(response, "body", b"")
        if isinstance(raw_body, bytes):
            raw_body = raw_body.decode("utf-8", "replace")
        try:
            payload = json.loads(raw_body) if raw_body else {}
        except json.JSONDecodeError:
            payload = {}
        await provider.aclose()

        if status_code >= 400 or payload.get("error"):
            error = payload.get("error")
            message = error.get("message") if isinstance(error, dict) else str(error or raw_body[:300])
            return {
                "ok": False,
                "mode": "chat",
                "status": status_code,
                "latency_ms": latency_ms,
                "error": str(message or f"HTTP {status_code}")[:500],
            }
        content = _draft_test_content(payload, cfg.wire_api)
        return {
            "ok": True,
            "mode": "chat",
            "status": status_code,
            "latency_ms": latency_ms,
            "model": payload.get("model") or model,
            "content": content or "(上游返回空内容)",
            "usage": payload.get("usage") or {},
        }
    except GenericRelayConfigError as exc:
        raise _bad_config(exc) from exc
    except asyncio.TimeoutError as exc:
        return {"ok": False, "mode": "chat", "error": "测试超时（45s），请检查地址/网络或模型 ID"}
    except HTTPException as exc:
        detail = exc.detail
        message = detail.get("error", {}).get("message") if isinstance(detail, dict) else str(detail)
        return {"ok": False, "mode": "chat", "status": exc.status_code, "error": str(message)[:500]}
    except Exception as exc:  # noqa: BLE001 - UI needs readable draft test failure
        return {"ok": False, "mode": "chat", "error": f"测试失败：{str(exc)[:500]}"}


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
    old_id = ""
    if isinstance(body, dict):
        api_key = str(body.get("api_key") or raw.get("api_key") or "").strip()
        old_id = str(body.get("old_id") or raw.get("old_id") or "").strip().lower()

    try:
        cfg = _parse_and_validate(raw)
        existing = {item.id: item for item in load_relay_configs()}
    except GenericRelayConfigError as exc:
        raise _bad_config(exc) from exc

    if old_id and not _ID_RE.fullmatch(old_id):
        raise HTTPException(status_code=400, detail={"error": {"message": "原渠道 ID 非法"}})
    source_id = old_id or cfg.id
    renamed = bool(old_id and old_id != cfg.id)
    if renamed and old_id not in existing:
        raise HTTPException(status_code=400, detail={"error": {"message": f"原渠道 {old_id} 不存在"}})
    if cfg.id in existing and cfg.id != source_id:
        raise HTTPException(status_code=400, detail={"error": {"message": f"渠道 ID {cfg.id} 已存在"}})

    old = existing.get(source_id)
    uses_default_key_file = True
    if old is not None:
        # 表单只暴露常用字段；手改配置里的环境变量、自定义 key 文件和请求头不能
        # 因为一次 UI 保存被抹掉。
        cfg = replace(
            cfg,
            api_key_env=cfg.api_key_env or old.api_key_env,
            api_key_file=cfg.api_key_file or old.api_key_file,
            headers=cfg.headers or old.headers,
            # 表单不暴露额度声明（端点 + 字段名是手改 JSON 的高级配置）；不带上
            # 旧值的话，用户在界面上改个显示名，额度卡就跟着消失了。
            # 用 quota_raw 而不是 quota：声明写错时 quota 已被降级成 None，
            # 照它合并等于替用户把坏声明删掉（坏声明得回 JSON 里改）。
            quota_raw=old.quota_raw,
            quota=cfg.quota or old.quota,
            quota_error=cfg.quota_error or old.quota_error,
        )
        old_default_key = key_file_path(source_id)
        uses_default_key_file = (
            old.api_key_file is None or old.api_key_file == old_default_key
        )
        if renamed and not api_key and old.api_key_file == old_default_key:
            # 旧配置可能显式写着 generic_relays/<old-id>.key。文件会迁移到
            # <new-id>.key；继续保留旧路径会让界面误报“缺密钥”。
            cfg = replace(cfg, api_key_file=None)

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

    configs = [
        item
        for item in load_relay_configs()
        if item.id != cfg.id and item.id != source_id
    ]
    configs.append(cfg)
    configs.sort(key=lambda item: item.id)
    try:
        write_relay_configs(configs)
        await _sync_providers()
        if renamed:
            if api_key:
                delete_api_key(source_id)
            elif uses_default_key_file:
                rename_api_key(source_id, cfg.id)
            _migrate_renamed_provider(source_id, cfg.id)
    except GenericRelayConfigError as exc:
        raise _bad_config(exc) from exc
    except OSError as exc:
        raise HTTPException(
            status_code=500,
            detail={"error": {"message": f"保存通用渠道配置失败：{exc}"}},
        ) from exc

    saved = next(item for item in load_relay_configs() if item.id == cfg.id)
    return {"ok": True, "relay": public_config(saved), "renamed": renamed}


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
