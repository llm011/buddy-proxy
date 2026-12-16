"""PAT 配置：多账号 profiles 校验、通道开关与状态文件路径。

``TRAE_PAT_BEARER_PROFILES`` 是严格 JSON 数组，每项必须包含 ``bearer``，
可选 ``id``、``priority``，不接受其他字段。配置存在时不会回退旧的
``TRAE_PAT_BEARER``；旧变量只在 profiles 完全未设置时兼容。
"""

from __future__ import annotations

from dataclasses import dataclass
import errno
import hashlib
import json
import logging
import os
import pathlib
import re
import threading
from typing import Any

from fastapi import HTTPException

log = logging.getLogger(__name__)

_BEARER = "TRAE_PAT_BEARER"
_BEARER_PROFILES = "TRAE_PAT_BEARER_PROFILES"
_AUTH_URL = "TRAE_PAT_AUTH_URL"
_TOKEN_URL = "TRAE_PAT_TOKEN_URL"
_PLUS_GATEWAY = "TRAE_PAT_PLUS_GATEWAY"
_TOKEN_FILE = "TRAE_PAT_TOKEN_FILE"

_MAX_PROFILES = 16
_PROFILE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_REFRESH_MARGIN_S = 2 * 3600
_EXCHANGE_TIMEOUT_S = 20
_CHAT_TIMEOUT_S = 180
# 仅连接建立前可安全重放的瞬时错误；总尝试次数 = 首次 + 3 次重试。
_CONNECT_RETRY_DELAYS_S = (0.3, 1.0, 2.0)
_CONNECT_RETRY_ERRNOS = frozenset({errno.ECONNREFUSED, errno.ENETUNREACH, errno.EHOSTUNREACH})
# 账号级认证/限流的短冷却；429 可由 Retry-After 覆盖。
_ACCOUNT_COOLDOWN_S = 60
_FAILOVER_SSE_CODES = frozenset({4008, 4009, 4031, 4220, 4221, 4222, 4223, 4224, 4227})
# 账号+模型级的「该账号对这次请求不可用」码：换号有意义，但**不能**进
# _FAILOVER_SSE_CODES 走 _mark_cooldown 的整账号冷却——会误伤该账号对其他模型的
# 服务（免费号没 glm-5.4，glm-5.3 照常能用）。单独记 (账号, 模型) 级跳过，见
# cooldown._mark_model_skip。与 trae 通道 sse.py 的 _ACCOUNT_ENTITLEMENT_SSE_CODES /
# _ACCOUNT_CONTEXT_SSE_CODES 同一套语义（2026-12-03 实测：PAT 漏了这整块，glm-5.4
# 每次都打在同一个没权益的号上直接 403，后面 10 个号一个没试）。
#   1005 = 套餐权益不足（该账号套餐不含此模型）
#   4026 = 上下文超限（真实上限按账号浮动，换号可能过）
_ACCOUNT_MODEL_SSE_CODES = frozenset({1005, 4026})
# 4026 只说明这次请求太长，客户端压缩上下文后很快重试短请求，跳过窗口要短。
_ACCOUNT_MODEL_SKIP_TTL_S = 600.0
_CONTEXT_OVERFLOW_SKIP_TTL_S = 60.0
# 上游频控码（请求队列满 / 访问量过大）：按账号×模型计数、几十秒自愈，不是
# 额度耗尽。首个语义事件前撞到即换号（见 pacing），全部账号都限频时报 429
# 让 model_order 换备选通道，而不是当 502 透传成带内错误。
_RATE_LIMIT_SSE_CODES = frozenset({3004, 4050, 4051})
# 内部 Copilot 通道只应在本地私有环境配置网关地址；仓库不内置可识别的内网域名。
_INTERNAL_GATEWAY_ENV = "TRAE_PAT_INTERNAL_GATEWAY"
_USER_AGENT_ENV = "TRAE_PAT_USER_AGENT"
_DEFAULT_USER_AGENT = "TraeCLI/1.0"


def internal_chat_base() -> str:
    """返回私有内部通道基址；未配置时为空，调用方决定是否降级或报错。"""
    return os.environ.get(_INTERNAL_GATEWAY_ENV, "").strip().rstrip("/")


def pat_user_agent() -> str:
    """PAT 交换请求 UA；默认使用通用名称，私有客户端指纹由本地环境覆盖。"""
    return os.environ.get(_USER_AGENT_ENV, _DEFAULT_USER_AGENT).strip() or _DEFAULT_USER_AGENT


@dataclass(frozen=True, slots=True)
class PatProfile:
    id: str
    bearer: str
    priority: int
    index: int
    cloud_ide_token: str = ""
    uid: str = ""
    expires_at: float = 0.0
    alias: str = ""
    # 内部员工号：请求走私有内部网关而不是公共外网网关。
    internal: bool = False

    @property
    def cache_key(self) -> str:
        # id 可调整展示或排序；凭据归属必须绑定 bearer（或直传 token），避免配置重排后串用。
        secret = self.bearer if self.bearer else f"direct:{self.cloud_ide_token}"
        digest = hashlib.sha256(secret.encode()).hexdigest()[:20]
        return f"profile-{digest}"


@dataclass(frozen=True, slots=True)
class PatCredentials:
    token: str
    uid: str
    machine_id: str
    device_id: str


class _PatConfigError(ValueError):
    """配置错误；消息必须保持脱敏。"""



def _profiles_configured() -> bool:
    return _BEARER_PROFILES in os.environ


def _load_profiles() -> tuple[PatProfile, ...]:
    """读取并严格校验账号配置，结果按 ``priority/index`` 稳定排序。"""
    if _profiles_configured():
        raw = os.environ.get(_BEARER_PROFILES, "")
        try:
            parsed = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            # 带上「值有多长、从哪来」，否则用户看到「不是合法 JSON」只会去翻
            # .env——而 2026-11-25 那次真正的问题在 shell 里残留的坏值把 .env
            # 挡住了。长度 0/1 基本就是空值或半截括号，能直接指路。
            raise _PatConfigError(
                f"TRAE_PAT_BEARER_PROFILES 不是合法 JSON（当前值长度 {len(raw or '')}；"
                "若 .env 里配置正常，检查 shell/服务环境里是否残留同名变量把它挡住了）"
            ) from exc
        if not isinstance(parsed, list) or not parsed:
            raise _PatConfigError("TRAE_PAT_BEARER_PROFILES 必须是非空 JSON 数组")
        if len(parsed) > _MAX_PROFILES:
            raise _PatConfigError(f"TRAE_PAT_BEARER_PROFILES 最多允许 {_MAX_PROFILES} 个账号")
        profiles: list[PatProfile] = []
        ids: set[str] = set()
        secrets: set[str] = set()
        # alias 是管理页 ✎ 写的显示名（见 rename_profile），不参与凭据/排序。
        # internal 标记内部员工号（走私有内部网关），见 internal_chat_base。
        allowed = {"bearer", "cloud_ide_token", "uid", "expires_at", "id", "priority",
                   "alias", "internal"}
        for index, item in enumerate(parsed):
            if not isinstance(item, dict) or not set(item) <= allowed:
                raise _PatConfigError("TRAE_PAT_BEARER_PROFILES 项字段无效")
            has_bearer = "bearer" in item and bool(item.get("bearer"))
            has_direct = "cloud_ide_token" in item and bool(item.get("cloud_ide_token"))
            if not has_bearer and not has_direct:
                raise _PatConfigError("TRAE_PAT_BEARER_PROFILES 项字段无效")
            account_id = item.get("id", f"profile-{index}")
            bearer = item.get("bearer", "") or ""
            direct_token = item.get("cloud_ide_token", "") or ""
            uid = str(item.get("uid") or "")
            raw_exp = item.get("expires_at", 0.0)
            try:
                expires_at = float(raw_exp or 0.0)
            except (TypeError, ValueError):
                raise _PatConfigError("TRAE_PAT_BEARER_PROFILES expires_at 无效") from None
            priority = item.get("priority", index)
            if not isinstance(account_id, str) or not _PROFILE_ID_RE.fullmatch(account_id):
                raise _PatConfigError("TRAE_PAT_BEARER_PROFILES 含非法 id")
            if has_bearer and (not isinstance(bearer, str) or bearer != bearer.strip()
                               or len(bearer) > 8192 or any(ord(char) < 32 or ord(char) == 127 for char in bearer)):
                raise _PatConfigError("TRAE_PAT_BEARER_PROFILES 含非法 bearer")
            if has_direct and (not isinstance(direct_token, str) or direct_token != direct_token.strip()
                               or len(direct_token) > 8192 or any(ord(char) < 32 or ord(char) == 127 for char in direct_token)):
                raise _PatConfigError("TRAE_PAT_BEARER_PROFILES 含非法 cloud_ide_token")
            if isinstance(priority, bool) or not isinstance(priority, int) or not 0 <= priority <= 1000:
                raise _PatConfigError("TRAE_PAT_BEARER_PROFILES priority 必须是 0..1000 的整数")
            alias = item.get("alias", "")
            if not isinstance(alias, str) or len(alias) > 64 or any(
                    ord(char) < 32 or ord(char) == 127 for char in alias):
                raise _PatConfigError("TRAE_PAT_BEARER_PROFILES alias 无效")
            internal = item.get("internal", False)
            if not isinstance(internal, bool):
                raise _PatConfigError("TRAE_PAT_BEARER_PROFILES internal 必须是布尔值")
            secret_key = f"b:{bearer}" if has_bearer else f"d:{direct_token}"
            if account_id in ids or secret_key in secrets:
                raise _PatConfigError("TRAE_PAT_BEARER_PROFILES 含重复账号")
            ids.add(account_id)
            secrets.add(secret_key)
            profiles.append(PatProfile(
                account_id, bearer, priority, index,
                cloud_ide_token=direct_token, uid=uid, expires_at=expires_at,
                alias=alias, internal=internal,
            ))
        return tuple(sorted(profiles, key=lambda profile: (profile.priority, profile.index)))

    bearer = os.environ.get(_BEARER, "").strip()
    if not bearer:
        return ()
    return (PatProfile("legacy", bearer, 0, 0),)


def _configuration_error(exc: Exception) -> HTTPException:
    # 不拼接原始 JSON、bearer 或底层异常，防止秘密进入 HTTP 响应和日志。
    return HTTPException(status_code=503, detail=f"PAT 多账号配置无效：{exc}")


def ensure_pat_config() -> tuple[PatProfile, ...]:
    """仅校验本地配置，不读网络，供 provider.ensure_auth 使用。"""
    try:
        profiles = _load_profiles()
    except _PatConfigError as exc:
        raise _configuration_error(exc) from None
    if not profiles:
        raise HTTPException(status_code=401, detail="PAT 通道未配置服务账号密钥")
    return profiles


def pat_enabled() -> bool:
    """是否存在 PAT 配置意图；配置错误留给请求期校验明确报告。

    profiles 变量一旦存在便不回退旧 bearer。即使其内容无效，也注册 provider，
    避免请求静默落入其他通道；真正转发前由 ``ensure_pat_config`` fail-closed。
    """
    if _profiles_configured():
        return True
    return bool(os.environ.get(_BEARER, "").strip())


def _token_file() -> pathlib.Path:
    configured = os.environ.get(_TOKEN_FILE, "")
    if configured:
        return pathlib.Path(configured)
    # 状态统一收敛到 ~/.buddy-proxy/；首次访问自动从 ~/.ethan/ 迁移。
    from buddy_proxy.core.paths import state_file
    return state_file("trae_pat_token.json", legacy="trae_pat_token.json")


def _parse_expires_at(raw: Any) -> float:
    if isinstance(raw, (int, float)) and raw > 0:
        value = float(raw)
        # 同名字段在不同 Trae/IDE 版本里可能是毫秒；秒级时间戳约 1.7e9，
        # 毫秒级约 1.7e12。和 auth/trae_work_login 的归一约定保持一致。
        if value > 10**12:
            value /= 1000.0
        return value
    if isinstance(raw, str) and raw.strip():
        from datetime import datetime

        text = raw.strip().replace("Z", "+00:00")
        try:
            return datetime.fromisoformat(text).timestamp()
        except ValueError:
            return 0.0
    return 0.0


def _update_env_file(env_path: pathlib.Path, serialized: str) -> None:
    # 新机器可能还没有 .env；导入 IDE 登录态本身就应负责创建它。旧实现直接
    # return 会导致只写进当前进程环境，重启后账号消失，用户还以为导入失败。
    env_path.parent.mkdir(parents=True, exist_ok=True)
    if not env_path.exists():
        env_path.write_text("", encoding="utf-8")
        os.chmod(env_path, 0o600)
    content = env_path.read_text(encoding="utf-8")
    line = f"{_BEARER_PROFILES}='{serialized}'"
    pattern = re.compile(
        r"^" + re.escape(_BEARER_PROFILES) + r"=(?:'[^']*'|\"[^\"]*\"|[^\n]*)",
        re.MULTILINE,
    )
    if pattern.search(content):
        new_content = pattern.sub(lambda _m: line, content, count=1)
    else:
        sep = "" if (not content or content.endswith("\n")) else "\n"
        new_content = f"{content}{sep}{line}\n"
    env_path.write_text(new_content, encoding="utf-8")


# 账号管理写操作互斥：排序/改名/删除与 import_from_ide 都是「读 env → 改 → 写回」，
# 两个并发写会互相覆盖掉对方那一条。
_profiles_write_lock = threading.Lock()


def _read_profiles_items() -> list[dict[str, Any]]:
    """当前 profiles 的原始条目（未排序、含秘密；仅进程内使用，不得进日志/响应）。"""
    raw = os.environ.get(_BEARER_PROFILES, "").strip()
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise _PatConfigError(
            f"TRAE_PAT_BEARER_PROFILES 不是合法 JSON（当前值长度 {len(raw)}；"
            "若 .env 里配置正常，检查 shell/服务环境里是否残留同名变量把它挡住了）"
        ) from exc
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise _PatConfigError("TRAE_PAT_BEARER_PROFILES 必须是非空 JSON 数组")
    return items


def _write_profiles_items(items: list[dict[str, Any]],
                          env_path: pathlib.Path | None = None) -> None:
    serialized = json.dumps(items, ensure_ascii=False, separators=(",", ":"))
    os.environ[_BEARER_PROFILES] = serialized
    _update_env_file(env_path if env_path is not None else pathlib.Path(".env"), serialized)


def reorder_profiles(ids: list[str]) -> list[dict[str, Any]]:
    """按给定 id 顺序重写 ``priority``（管理页 ▲▼/置顶）。

    必须提交**完整** id 列表：漏一个或多个都拒绝，否则「完整顺序」的语义不成立，
    漏掉的那个 priority 不变、可能插到中间去。新 priority 取 10/20/30…，给以后
    新追加的账号留出空档（追加时取 max+10）。返回重排后的账号状态。
    """
    profiles = ensure_pat_config()
    current = [profile.id for profile in profiles]
    if sorted(ids) != sorted(current):
        raise _PatConfigError("ids 必须是当前全部账号 id 的完整顺序列表")
    by_id = {item.get("id", f"profile-{i}"): item
             for i, item in enumerate(_read_profiles_items())}
    items = []
    for position, account_id in enumerate(ids):
        item = dict(by_id[account_id])
        item["priority"] = (position + 1) * 10
        items.append(item)
    with _profiles_write_lock:
        _write_profiles_items(items)
    log.info("PAT 账号顺位已调整（共 %d 个）", len(items))
    return accounts_status_snapshot()


def rename_profile(account_id: str, alias: str) -> list[dict[str, Any]]:
    """改账号别名（仅管理页显示名，凭据与顺位不动）；空串 = 恢复默认显示名。"""
    account_id = str(account_id or "").strip()
    alias = str(alias or "").strip()
    if len(alias) > 64:
        raise _PatConfigError("别名过长（≤64 字符）")
    items = _read_profiles_items()
    target = None
    for item in items:
        if str(item.get("id") or "").strip() == account_id:
            target = item
            break
    if target is None:
        raise _PatConfigError(f"账号不存在: {account_id}")
    if alias:
        target["alias"] = alias
    else:
        target.pop("alias", None)
    with _profiles_write_lock:
        _write_profiles_items(items)
    return accounts_status_snapshot()


def set_profile_internal(account_id: str, internal: bool) -> list[dict[str, Any]]:
    """切换账号的内部通道开关（管理页）。

    内部账号走私有网关福利池，不扣 standard 日额度；通常需要办公网/VPN。
    关闭后回公共外网通道。凭据与顺位不动。
    """
    account_id = str(account_id or "").strip()
    items = _read_profiles_items()
    target = next((it for it in items
                   if str(it.get("id") or "").strip() == account_id), None)
    if target is None:
        raise _PatConfigError(f"账号不存在: {account_id}")
    if internal:
        target["internal"] = True
    else:
        target.pop("internal", None)
    with _profiles_write_lock:
        _write_profiles_items(items)
    log.info("PAT 账号 %s 内网通道已%s", account_id, "开启" if internal else "关闭")
    return accounts_status_snapshot()


def delete_profile(account_id: str) -> list[dict[str, Any]]:
    """删除一个账号（从 profiles 摘掉；状态文件里的 token 缓存/冷却一并清）。"""
    account_id = str(account_id or "").strip()
    profiles = ensure_pat_config()
    target = next((profile for profile in profiles if profile.id == account_id), None)
    if target is None:
        return None
    items = [item for item in _read_profiles_items()
             if str(item.get("id") or "").strip() != account_id]
    if not items:
        raise _PatConfigError("至少保留一个账号")
    with _profiles_write_lock:
        _write_profiles_items(items)
    # cache_key 由 bearer 派生，删号后无法再从配置反查——先按旧 profiles 算好再清。
    from .store import clear_account_state
    clear_account_state(target.cache_key)
    log.info("PAT 账号已删除（剩余 %d 个）", len(items))
    return accounts_status_snapshot()


def accounts_status_snapshot() -> list[dict[str, Any]]:
    """账号状态列表（不含秘密），供管理接口在写操作后直接返回。"""
    from .keeper import accounts_status
    return accounts_status(start_keeper=False)["accounts"]


def import_from_ide(
    edition: str | None = None,
    env_path: pathlib.Path | None = None,
) -> dict[str, Any]:
    """从本机 Trae IDE 登录态导入 Cloud-IDE-JWT 到 TRAE_PAT_BEARER_PROFILES。"""
    from buddy_proxy.trae.auth_storage import _extract_auth_fields, find_auth_data

    editions = (edition,) if edition else ("cn", "global")
    picked_ed = ""
    fields: dict[str, Any] = {}
    find_error: Exception | None = None
    for ed in editions:
        try:
            data = find_auth_data(ed)
        except RuntimeError as exc:
            # find_auth_data 的真实契约是“找不到/解不开就抛 RuntimeError”，
            # 不是返回 None。这里继续尝试其它 edition，最后统一转成可操作的
            # _PatConfigError，避免接口把本机缺登录态报成 500。
            find_error = exc
            continue
        if not data:
            continue
        extracted = _extract_auth_fields(data)
        if str(extracted.get("token") or "").strip():
            picked_ed = ed
            fields = extracted
            break
    if not picked_ed:
        raise _PatConfigError(
            "未找到本机 Trae IDE 登录态，请先在 Trae 客户端登录"
        ) from find_error

    token = str(fields.get("token") or "").strip()
    uid = str(fields.get("userId") or "").strip()
    expires_at = _parse_expires_at(fields.get("expiredAt"))
    profile_id = f"desktop-{picked_ed}"

    raw = os.environ.get(_BEARER_PROFILES, "").strip()
    if raw:
        try:
            items = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise _PatConfigError(
                f"TRAE_PAT_BEARER_PROFILES 不是合法 JSON（当前值长度 {len(raw)}；"
                "若 .env 里配置正常，检查 shell/服务环境里是否残留同名变量把它挡住了）"
            ) from exc
        if not isinstance(items, list):
            raise _PatConfigError("TRAE_PAT_BEARER_PROFILES 必须是非空 JSON 数组")
    else:
        items = []

    new_entry: dict[str, Any] = {
        "id": profile_id,
        "cloud_ide_token": token,
    }
    if uid:
        new_entry["uid"] = uid
    if expires_at > 0:
        new_entry["expires_at"] = expires_at

    updated = False
    with _profiles_write_lock:
        items = _read_profiles_items()
        for i, item in enumerate(items):
            if isinstance(item, dict) and str(item.get("id") or "").strip() == profile_id:
                # 同号重导保留原 priority/alias：重新登录不改变 failover 顺位和显示名。
                new_entry.setdefault("priority", item.get("priority"))
                if item.get("alias"):
                    new_entry["alias"] = item["alias"]
                items[i] = new_entry
                updated = True
                break
        if not updated:
            if len(items) >= _MAX_PROFILES:
                raise _PatConfigError(f"TRAE_PAT_BEARER_PROFILES 最多允许 {_MAX_PROFILES} 个账号")
            # 追加到末尾：取现有最大 priority + 10（没排过序时下标即 priority，
            # 可能 >1000 上限，夹一下），新号不会插到别人前面。
            priorities = [int(it.get("priority", i) or 0)
                          for i, it in enumerate(items) if isinstance(it, dict)]
            new_entry["priority"] = min((max(priorities) + 10) if priorities else 0, 1000)
            items.append(new_entry)
        serialized = json.dumps(items, ensure_ascii=False, separators=(",", ":"))
        os.environ[_BEARER_PROFILES] = serialized
        _update_env_file(
            env_path if env_path is not None else pathlib.Path(".env"), serialized)
    return {
        "id": profile_id,
        "edition": picked_ed,
        "uid": uid,
        "expires_at": expires_at,
        "updated": updated,
        "total": len(items),
    }
