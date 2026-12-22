"""脱敏诊断：外部 ``TRAE_PAT_BEARER_PROFILES`` 是否遮蔽仓库 .env。

这个模块只使用标准库和只读文件解析，刻意不导入 ``buddy_proxy.__main__``
（那会拖入 FastAPI / uvicorn 服务链），以便 doctor 在服务异常时仍可运行。

所有输出只包含 id、cache_key、长度和哈希前缀；bearer、cloud_ide_token、
JWT/cookie 等秘密永远不进入返回值、日志或 doctor JSON。
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import unicodedata
from typing import Any

from buddy_proxy.core.dotenv import read_dotenv_pairs

PROFILES_ENV = "TRAE_PAT_BEARER_PROFILES"
DOTENV_PREFER_ENV = "BUDDY_PAT_DOTENV_PREFER"
DEFAULT_DOTENV_PATH = pathlib.Path(__file__).resolve().parents[3] / ".env"
DEFAULT_STATE_FILENAME = "trae_pat_token.json"

_TRUTHY = {"1", "true", "yes", "on"}
_CREDENTIAL_FIELDS = ("cloud_ide_token", "token", "access_token")
_DISPLAY_VALUE_LIMIT = 120
_DISPLAY_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}


def sha256_prefix(value: str, length: int = 20) -> str:
    """返回字符串 SHA256 前 ``length`` 位；仅用于脱敏比对。"""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


def profile_cache_key(item: dict[str, Any]) -> str | None:
    """与 ``PatProfile.cache_key`` 保持同一派生规则。

    诊断不能导入严格配置模块（避免 doctor 拖服务依赖），但这里必须复制同一
    哈希规则；否则 state 文件佐证会对不上真实 cache key。
    """
    bearer = item.get("bearer")
    direct_token = item.get("cloud_ide_token")
    secret = bearer if isinstance(bearer, str) and bearer else (
        f"direct:{direct_token}" if isinstance(direct_token, str) and direct_token else ""
    )
    if not secret or secret == "direct:":
        return None
    return f"profile-{sha256_prefix(secret, 20)}"


def read_dotenv_key(
    path: str | pathlib.Path | None = None,
    key: str = PROFILES_ENV,
    *,
    prefer: bool = False,
) -> str | None:
    """读取 .env 中会被启动链路采用的键值。

    重复键不能简单取最后一个：默认加载是「第一个生效，只有当前值不可用且后值
    是结构化好值时才反超」；``BUDDY_PAT_DOTENV_PREFER=1`` 则等价于对该键使用
    override，最后一个声明生效。诊断必须复刻同一选择，否则恢复命令之后的真实
    身份可能和报告里的 .env 指纹不一致。
    """
    env_path = pathlib.Path(path) if path is not None else DEFAULT_DOTENV_PATH
    values = [
        pair_value
        for pair_key, pair_value in read_dotenv_pairs(env_path)
        if pair_key == key
    ]
    if not values:
        return None
    if prefer or key != PROFILES_ENV:
        return values[-1] if prefer else values[0]

    selected = values[0]
    for candidate in values[1:]:
        if _structured_config_ok(candidate) and not _structured_config_ok(selected):
            selected = candidate
    return selected


def _fingerprint_item(index: int, item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        return {
            "index": index,
            "id": None,
            "explicit_id": False,
            "cache_key": None,
            "valid": False,
            "error_type": "not_object",
        }
    explicit_id = item.get("id")
    has_explicit_id = isinstance(explicit_id, str) and bool(explicit_id.strip())
    cache_key = profile_cache_key(item)
    has_secret = cache_key is not None
    return {
        "index": index,
        # 配置层会给缺 id 的项生成 profile-<index>；诊断输出沿用同一有效身份。
        "id": explicit_id if has_explicit_id else f"profile-{index}",
        "explicit_id": has_explicit_id,
        "cache_key": cache_key,
        # 这里的 valid 只表示能派生非空凭据指纹；严格 PatProfile 还会校验
        # id 格式、未知字段、首尾空白、priority/alias 等，二者不是同一概念。
        "valid": has_secret,
        "error_type": None if has_secret else "missing_credential",
    }


def redact_profile_source(raw: str | None) -> dict[str, Any]:
    """把一份 profiles JSON 脱敏成可安全落日志/JSON 的指纹。"""
    if raw is None:
        return {
            "present": False,
            "valid": False,
            "count": 0,
            "ids": [],
            "explicit_ids": [],
            "cache_keys": [],
            "value_len": 0,
            "sha256_prefix": None,
            "error_type": "missing",
        }

    result: dict[str, Any] = {
        "present": True,
        "valid": False,
        "count": 0,
        "ids": [],
        "explicit_ids": [],
        "cache_keys": [],
        "value_len": len(raw),
        "sha256_prefix": sha256_prefix(raw),
        "error_type": None,
    }
    try:
        parsed = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        result["error_type"] = "json_decode"
        return result
    if not isinstance(parsed, list):
        result["error_type"] = "not_array"
        return result
    if not parsed:
        result["error_type"] = "empty"
        return result

    fingerprints = [_fingerprint_item(index, item) for index, item in enumerate(parsed)]
    result["count"] = len(parsed)
    result["ids"] = [item["id"] for item in fingerprints]
    result["explicit_ids"] = [item["explicit_id"] for item in fingerprints]
    result["cache_keys"] = [item["cache_key"] for item in fingerprints]
    result["valid"] = all(item["valid"] for item in fingerprints)
    if not result["valid"]:
        bad = next(item for item in fingerprints if not item["valid"])
        result["error_type"] = bad["error_type"] or "invalid_profile"
    return result


def _truthy(value: str | None) -> bool:
    return bool(value and value.strip().lower() in _TRUTHY)


def _structured_config_ok(value: str | None) -> bool:
    """镜像 ``__main__._structured_ok``：非空 JSON 数组/对象才算结构化配置。"""
    if value is None:
        return False
    text = value.strip()
    if text[:1] not in ("[", "{"):
        return False
    try:
        parsed = json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return False
    return not (parsed is None or (isinstance(parsed, (list, dict)) and not parsed))


def _resolve_state_path(state_path: str | pathlib.Path | None) -> pathlib.Path:
    if state_path is not None:
        return pathlib.Path(state_path)
    configured = os.environ.get("TRAE_PAT_TOKEN_FILE", "").strip()
    if configured:
        return pathlib.Path(configured)
    state_dir = pathlib.Path(
        os.environ.get("BUDDY_PROXY_STATE_DIR", str(pathlib.Path.home() / ".buddy-proxy"))
    ).expanduser()
    target = state_dir / DEFAULT_STATE_FILENAME
    if target.exists():
        return target
    # 只读诊断不做 legacy 复制；若新位置还没迁移，也检查 ~/.ethan 下的旧文件。
    legacy = pathlib.Path.home() / ".ethan" / DEFAULT_STATE_FILENAME
    return legacy if legacy.exists() else target


def _read_state_profiles(path: pathlib.Path) -> dict[str, Any]:
    try:
        document = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    if isinstance(document, dict) and isinstance(document.get("profiles"), dict):
        return document["profiles"]
    return {}


def _state_corroboration(env_source: dict[str, Any], dotenv_source: dict[str, Any],
                         state_path: str | pathlib.Path | None = None) -> dict[str, Any]:
    path = _resolve_state_path(state_path)
    profiles = _read_state_profiles(path)

    def credentialed(cache_key: Any) -> bool:
        if not isinstance(cache_key, str):
            return False
        entry = profiles.get(cache_key)
        return isinstance(entry, dict) and any(
            bool(entry.get(field)) for field in _CREDENTIAL_FIELDS
        )

    env_keys = [key for key in env_source.get("cache_keys", []) if isinstance(key, str)]
    dot_keys = [key for key in dotenv_source.get("cache_keys", []) if isinstance(key, str)]
    env_credential_keys = sum(credentialed(key) for key in env_keys)
    dot_credential_keys = sum(credentialed(key) for key in dot_keys)
    return {
        "state_path": str(path),
        "state_readable": bool(profiles),
        "state_profile_keys": len(profiles),
        "env_credential_keys": env_credential_keys,
        "dotenv_credential_keys": dot_credential_keys,
        "env_cache_keys_in_state": sum(key in profiles for key in env_keys),
        "dotenv_cache_keys_in_state": sum(key in profiles for key in dot_keys),
    }


def _identity_sets(env_source: dict[str, Any], dotenv_source: dict[str, Any]
                   ) -> tuple[set[str], set[str], str]:
    # 显式 id 是用户可见的账号身份；两边都给齐 id 时，同名覆盖属于允许的
    # override，即使 bearer 已轮换也不应在本 PR 误报。缺 id 时配置层会生成
    # profile-<index>，这个名字不稳定，因此退到凭据 cache_key 比对。
    env_explicit = env_source.get("explicit_ids") or []
    dot_explicit = dotenv_source.get("explicit_ids") or []
    if env_explicit and all(env_explicit) and dot_explicit and all(dot_explicit):
        return (
            set(env_source.get("ids", [])),
            set(dotenv_source.get("ids", [])),
            "ids",
        )
    env_keys = {key for key in env_source.get("cache_keys", []) if key}
    dot_keys = {key for key in dotenv_source.get("cache_keys", []) if key}
    return env_keys, dot_keys, "cache_keys"


def inspect_profile_sources(
    env: dict[str, str] | None = None,
    dotenv_path: str | pathlib.Path | None = None,
    state_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """比对当前进程环境与 .env，返回完整脱敏来源报告。"""
    environ = os.environ if env is None else env
    env_raw = environ.get(PROFILES_ENV)
    prefer_dotenv = _truthy(environ.get(DOTENV_PREFER_ENV))
    dotenv_raw = read_dotenv_key(dotenv_path, prefer=prefer_dotenv)
    env_source = redact_profile_source(env_raw)
    dotenv_source = redact_profile_source(dotenv_raw)

    if env_raw is None:
        active_source = "dotenv" if dotenv_raw is not None else "none"
    elif prefer_dotenv and dotenv_raw is not None:
        active_source = "dotenv"
    elif (
        dotenv_raw is not None
        and _structured_config_ok(dotenv_raw)
        and not _structured_config_ok(env_raw)
    ):
        # 与 __main__._load_dotenv 的坏值反超规则保持一致。
        active_source = "dotenv"
    else:
        active_source = "env"

    state = _state_corroboration(env_source, dotenv_source, state_path)
    identity_basis = None
    conflict: dict[str, Any] | None = None
    if active_source == "env" and env_source["valid"] and dotenv_source["valid"]:
        env_identity, dot_identity, identity_basis = _identity_sets(env_source, dotenv_source)
        if env_identity != dot_identity:
            high_confidence = state["env_credential_keys"] == 0 and state["dotenv_credential_keys"] > 0
            conflict = {
                "code": "env_override_conflict",
                "severity": "warning",
                "confidence": "high" if high_confidence else "medium",
                "active_source": "env",
                "identity_basis": identity_basis,
                "message": (
                    "外部 TRAE_PAT_BEARER_PROFILES 与 .env 的账号身份集合不同，"
                    "当前环境值已能派生凭据指纹并正在遮蔽 .env；这不一定通过严格配置校验，"
                    "也可能是临时调试残留或有意 override。"
                ),
                "env_source": env_source,
                "dotenv_source": dotenv_source,
                "state_corroboration": state,
                "recovery_command": f"env -u {PROFILES_ENV} ./buddy restart",
                "dotenv_prefer_command": f"{DOTENV_PREFER_ENV}=1 ./buddy restart",
            }

    return {
        "key": PROFILES_ENV,
        "active_source": active_source,
        "dotenv_prefer": prefer_dotenv,
        "env_source": env_source,
        "dotenv_source": dotenv_source,
        "state_corroboration": state,
        "conflict": conflict,
        "recovery_command": f"env -u {PROFILES_ENV} ./buddy restart",
        "dotenv_prefer_command": f"{DOTENV_PREFER_ENV}=1 ./buddy restart",
    }


def detect_profile_override_conflict(
    env: dict[str, str] | None = None,
    dotenv_path: str | pathlib.Path | None = None,
    state_path: str | pathlib.Path | None = None,
) -> dict[str, Any] | None:
    """只返回可操作的 env 遮蔽冲突；无冲突时返回 ``None``。"""
    return inspect_profile_sources(env, dotenv_path, state_path)["conflict"]


def sanitize_display_value(value: Any) -> str:
    """把日志/终端展示值压成单行、无控制字符的文本。

    结构化报告仍保留原始 id/``None``；这里只处理展示边界，避免脏配置里的
    换行或终端控制序列伪造日志行。
    """
    if not isinstance(value, str):
        return "-"

    chars: list[str] = []
    for ch in value[:_DISPLAY_VALUE_LIMIT]:
        if ch in _DISPLAY_ESCAPES:
            chars.append(_DISPLAY_ESCAPES[ch])
        elif unicodedata.category(ch) == "Cc" or ch in ("\u2028", "\u2029"):
            chars.append(f"\\x{ord(ch):02x}")
        else:
            chars.append(ch)
    text = "".join(chars)
    if len(value) > _DISPLAY_VALUE_LIMIT:
        text += "..."
    return text or "-"


def join_display_values(values: Any) -> str:
    """安全 join 结构化列表；``None``/非字符串在展示层视为缺失。"""
    parts: list[str] = []
    for value in values or []:
        if isinstance(value, str) and value:
            parts.append(sanitize_display_value(value))
    return ",".join(parts) or "-"


def format_source_summary(source: dict[str, Any], label: str) -> str:
    """生成单行脱敏摘要，供启动日志使用。"""
    if not source.get("present"):
        return f"{label}=未设置"
    return (
        f"{label}=present valid={source.get('valid')} count={source.get('count')} "
        f"ids={join_display_values(source.get('ids'))} "
        f"cache_keys={join_display_values(source.get('cache_keys'))} "
        f"len={source.get('value_len')} sha256={source.get('sha256_prefix')}"
    )
