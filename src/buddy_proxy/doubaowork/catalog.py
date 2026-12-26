"""豆包工作多模型目录（纯 HTTP 直连）。

**上游 key 有版本日期后缀**（``person-*-261111`` 之类），上游换版后会改后缀。
因此这里把「友好模型名 → 上游 key」做成静态表 + 刷新时用上游 ``brief_list`` 的真实
菜单覆盖（``override_catalog_from_menu``）。

实测（2026-12-27 本机账号 ``brief_list``）：

- ``9`` Auto / ``5`` Doubao 2.1 Pro / ``4`` Doubao 2.1 Turbo
- ``seed-lite-7b`` 豆包 2.1 Lite / ``seed-2-2-preview`` 豆包 2.2 Turbo
- ``deepseek-v4.1-flash-1214-bytedance`` DeepSeek V4.1 Flash 1214
- ``ap/glm-5.4`` GLM 5.4 / ``ap/gpt-6.2-*`` 等第三方模型

旧版 ``person-*`` key（深度求索/月之暗面/智谱）在部分账号菜单里仍存在，故静态表
保留二者：``deepseek-v4-flash``/``kimi-k3.1-pro``/``glm-5.3-flash`` 等老 key，
``brief_list`` 刷新后与真实菜单对齐。
"""

from __future__ import annotations

import logging
from typing import Any, Iterable

log = logging.getLogger(__name__)

#: 默认模型（与 doubao2api / doubao-cli 一致：DeepSeek V4.1 Flash 限时低价档）。
DEFAULT_MODEL = "deepseek-v4-flash"

#: 静态目录：**友好 id → (上游 model_item_key, 显示名, 描述, 窗口, 输出上限, 倍率)**
#: 倍率 ``ratio`` 仅作展示（上游无 API 返回倍率，与 doubao2api 静态目录一致）。
_STATIC: dict[str, dict[str, Any]] = {
    "auto": {
        "item_key": "9", "item_id": "9", "name": "豆包工作 · 自动",
        "desc": "豆包工作「自动」模型（按任务路由，免费）",
        "context": 256000, "max_output": 32768, "ratio": "免费",
    },
    "doubao-2.1-pro": {
        "item_key": "5", "item_id": "5", "name": "豆包 2.1 Pro",
        "desc": "豆包 2.1 Pro（工作模式，0.65x）",
        "context": 256000, "max_output": 32768, "ratio": "0.65x",
    },
    "doubao-2.1-turbo": {
        "item_key": "4", "item_id": "4", "name": "豆包 2.1 Turbo",
        "desc": "豆包 2.1 Turbo（工作模式）",
        "context": 256000, "max_output": 32768, "ratio": "",
    },
    "doubao-2.1-lite": {
        "item_key": "seed-lite-7b", "item_id": "10001", "name": "豆包 2.1 Lite",
        "desc": "豆包 2.1 Lite（工作模式，限时 0.01x）",
        "context": 256000, "max_output": 32768, "ratio": "限时 0.01x",
    },
    "doubao-2.2-turbo": {
        "item_key": "seed-2-2-preview", "item_id": "10001", "name": "豆包 2.2 Turbo",
        "desc": "豆包 2.2 Turbo（工作模式，预览）",
        "context": 256000, "max_output": 32768, "ratio": "",
    },
    "deepseek-v4-flash": {
        "item_key": "person-deepseek-v4-1-flash-261017", "item_id": "10001",
        "name": "DeepSeek V4.1 Flash",
        "desc": "DeepSeek V4.1 Flash（豆包工作内，限时 0.01x）",
        "context": 300000, "max_output": 65536, "ratio": "限时 0.01x",
    },
    "deepseek-v4-flash-1214": {
        "item_key": "deepseek-v4.1-flash-1214-bytedance", "item_id": "10001",
        "name": "DeepSeek V4.1 Flash 1214",
        "desc": "DeepSeek V4.1 Flash 1214 版（豆包工作内，实测菜单项）",
        "context": 300000, "max_output": 65536, "ratio": "",
    },
    "deepseek-v4-pro": {
        "item_key": "person-deepseek-v4-pro-ga-260813", "item_id": "10001",
        "name": "DeepSeek V4 Pro",
        "desc": "DeepSeek V4 Pro（豆包工作内，0.46x）",
        "context": 300000, "max_output": 65536, "ratio": "0.46x",
    },
    "kimi-k3": {
        "item_key": "person-kimi-k3-261111", "item_id": "10001", "name": "Kimi K3",
        "desc": "Kimi K3（豆包工作内，1.48x）",
        "context": 300000, "max_output": 65536, "ratio": "1.48x",
    },
    "kimi-k3.1-pro": {
        "item_key": "person-kimi-k3-1-pro-261111", "item_id": "10001",
        "name": "Kimi K3.1 Pro",
        "desc": "Kimi K3.1 Pro（豆包工作内，0.95x）",
        "context": 300000, "max_output": 65536, "ratio": "0.95x",
    },
    "kimi-k3.1-pro-fast": {
        "item_key": "person-kimi-k3-1-pro-highspeed-261111", "item_id": "10001",
        "name": "Kimi K3.1 Pro 高速",
        "desc": "Kimi K3.1 Pro 高速（豆包工作内，1.44x）",
        "context": 300000, "max_output": 65536, "ratio": "1.44x",
    },
    "glm-5.3": {
        "item_key": "person-glm-5-3-261111", "item_id": "10001", "name": "GLM 5.3",
        "desc": "GLM 5.3（豆包工作内，0.80x）",
        "context": 300000, "max_output": 65536, "ratio": "0.80x",
    },
    "glm-5.3-flash": {
        "item_key": "person-glm-5-3-flash-261111", "item_id": "10001",
        "name": "GLM 5.3 Flash",
        "desc": "GLM 5.3 Flash（豆包工作内，0.08x）",
        "context": 300000, "max_output": 65536, "ratio": "0.08x",
    },
    "glm-5.4": {
        "item_key": "ap/glm-5.4", "item_id": "10001", "name": "GLM 5.4",
        "desc": "GLM 5.4（豆包工作内，实测菜单项）",
        "context": 256000, "max_output": 65536, "ratio": "",
    },
}

#: 友好名别名（与 doubao2api 一致）。
ALIASES: dict[str, str] = {
    "doubao": "auto",
    "deepseek": "deepseek-v4-flash",
    "kimi": "kimi-k3",
    "glm": "glm-5.3",
}

#: 上游 key → 友好 id（按 ``_STATIC`` 生成，反过来也能路由）。
_KEY_TO_ID: dict[str, str] = {spec["item_key"]: mid for mid, spec in _STATIC.items()}

#: 运行时目录（``brief_list`` 刷新后可强制替换，见 :func:`apply_menu`）。
_CURRENT: dict[str, dict[str, Any]] = {mid: dict(spec) for mid, spec in _STATIC.items()}


def reset() -> None:
    """测试用：把运行时目录恢复成静态表。"""
    _CURRENT.clear()
    _CURRENT.update({mid: dict(spec) for mid, spec in _STATIC.items()})
    _KEY_TO_ID.clear()
    _KEY_TO_ID.update({spec["item_key"]: mid for mid, spec in _STATIC.items()})


def model_ids() -> list[str]:
    return list(_CURRENT.keys())


def models() -> list[dict[str, Any]]:
    """对外模型列表（OpenAI ``/v1/models`` 形状，不含 id 前缀）。"""
    out: list[dict[str, Any]] = []
    for mid, spec in _CURRENT.items():
        entry: dict[str, Any] = {
            "id": mid,
            "object": "model",
            "name": spec.get("name") or mid,
            "description": spec.get("desc") or "",
            "context": spec.get("context"),
            "max_output": spec.get("max_output"),
            "ratio": spec.get("ratio") or "",
            "item_key": spec.get("item_key") or "",
            "tool_call": bool(spec.get("tool_call", True)),
            "reasoning": True,
        }
        out.append(entry)
    return out


def get(model: str, *, allow_alias: bool = True) -> dict[str, Any] | None:
    """按友好 id / 别名 / 上游 key 找到目录项（返回副本）。"""
    name = (model or "").strip()
    if not name:
        return None
    if name in _CURRENT:
        return dict(_CURRENT[name])
    alias = ALIASES.get(name)
    if allow_alias and alias and alias in _CURRENT:
        return dict(_CURRENT[alias])
    # 上游 key 直传（允许客户端把 model_item_key 当模型名）
    id_from_key = _KEY_TO_ID.get(name)
    if id_from_key and id_from_key in _CURRENT:
        return dict(_CURRENT[id_from_key])
    for mid, spec in _CURRENT.items():
        if spec.get("item_key") == name:
            return dict(spec)
    return None


def _slug_from_name(name: str, item_key: str) -> str:
    """从菜单项生成稳定友好 id（模型名优先，避免与上游 key 冲突）。"""
    slug = (name or "").strip().lower()
    slug = (
        slug.replace("（", "-").replace("）", "").replace("(", "-").replace(")", "")
        .replace("·", "-").replace(" ", "-").replace("_", "-")
    )
    while "--" in slug:
        slug = slug.replace("--", "-")
    slug = slug.strip("-")
    if slug and all(ch.isascii() and (ch.isalnum() or ch in ".-") for ch in slug):
        return slug
    # 中文名兜底：用 key 去重
    safe = "".join(ch for ch in (item_key or "").lower() if ch.isalnum() or ch in "-._")
    return safe or "model"


def apply_menu(items: Iterable[dict[str, Any]]) -> int:
    """用 ``brief_list`` 解析出的菜单项替换运行时目录。

    ``items`` 每项：``{"model_item_key", "item_id", "name", "model_extra_params",
    "reasoning_effort_config", "subscribe_config"}``。返回生效条目数（0 = 无变化）。

    策略：
    - 保留静态表里已存在、且当前菜单仍能命中的友好 id（如 ``deepseek-v4-flash``
      等 ``person-*`` 老 key），仅当菜单里出现同 key 的新版本时更新 item_key；
    - 菜单里新增的（如 ``ap/glm-5.4``、``gpt-6.2-sol``）按名称生成新 slug 追加；
    - 菜单里不再存在的老 key 条目保留（上游换版时用户可能仍要调用老模型名）。
    """
    merged: dict[str, dict[str, Any]] = {}
    key_seen: dict[str, str] = {}
    count = 0
    for raw in items or []:
        if not isinstance(raw, dict):
            continue
        key = str(raw.get("model_item_key") or "").strip()
        name = str(raw.get("name") or "").strip()
        if not key:
            continue
        item_id = str(raw.get("item_id") or "").strip()
        extra = raw.get("model_extra_params")
        extra = {str(k): str(v) for k, v in extra.items()} if isinstance(extra, dict) else {}
        existing = _KEY_TO_ID.get(key)
        if existing:
            spec = dict(_CURRENT.get(existing) or {})
            spec["item_key"] = key
            if item_id:
                spec["item_id"] = item_id
            if name:
                spec["name"] = name
            if extra:
                spec["extra"] = extra
            merged[existing] = spec
            key_seen[key] = existing
            count += 1
            continue
        # 新 key：先生成 slug，与已有 id 冲突时加 key 片段区分
        slug = _slug_from_name(name, key)
        if slug in merged or (slug in _CURRENT and _CURRENT[slug].get("item_key") != key):
            slug = f"{slug}-{key.split('/')[-1].split('-')[0]}"
        spec = {
            "item_key": key,
            "item_id": item_id or "10001",
            "name": name or key,
            "desc": name or key,
            "context": 256000,
            "max_output": 65536,
            "ratio": "",
            "tool_call": True,
            "extra": extra or None,
        }
        merged[slug] = spec
        key_seen[key] = slug
        count += 1
    if count == 0:
        return 0
    # 菜单里没提到的静态友好 id 继续保留（上游换版/菜单裁剪时，用户呼叫老模型名
    # 仍能路由到原 key，而不是 400 unknown model）
    for mid, spec in _STATIC.items():
        if mid not in merged:
            merged[mid] = dict(spec)
    _CURRENT.clear()
    _CURRENT.update(merged)
    _KEY_TO_ID.clear()
    _KEY_TO_ID.update({spec["item_key"]: mid for mid, spec in merged.items()})
    return count


def snapshot() -> list[dict[str, Any]]:
    """落盘用的目录快照（与 :func:`models` 同形状）。"""
    return models()


def restore(snapshot_items: list[dict[str, Any]]) -> bool:
    """启动时从落盘快照灌回目录（形状不匹配返回 False）。"""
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
        rebuilt[mid] = {
            "item_key": key,
            "item_id": str(item.get("item_id") or "10001"),
            "name": item.get("name") or mid,
            "desc": item.get("description") or item.get("desc") or "",
            "context": item.get("context"),
            "max_output": item.get("max_output"),
            "ratio": item.get("ratio") or "",
            "tool_call": bool(item.get("tool_call", True)),
        }
    if not rebuilt:
        return False
    _CURRENT.clear()
    _CURRENT.update(rebuilt)
    _KEY_TO_ID.clear()
    _KEY_TO_ID.update({spec["item_key"]: mid for mid, spec in rebuilt.items()})
    return True
