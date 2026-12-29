"""对齐 Antigravity Hub 的请求头；版本后台刷新，不阻塞模型请求。"""

from __future__ import annotations

import json
import logging
import os
import platform
import plistlib
import re
import threading
import time
import urllib.request
from pathlib import Path

log = logging.getLogger(__name__)

# 2026-12-29 从官方 manifest/latest-arm64-mac.yml 实测校验的最新稳定版；
# 本机无 Antigravity.app 或版本低于门槛时作为冷启动兜底，随后由后台 manifest 刷新。
FALLBACK_UA_VERSION = "2.43.1"
# 新版 Electron Antigravity Hub 已无旧 VS Code 结构的 Resources/app/product.json；
# 未被 env 或旧版 product.json 指定时，X-Client-Version 与 Hub UA 版本保持一致。
FALLBACK_CLIENT_VERSION = FALLBACK_UA_VERSION
MIN_UA_VERSION = "2.23.0"
HUB_METADATA_PREFIX = "aidev_client"
MANIFEST_URL = (
    "https://antigravity-hub-auto-updater-974169037036.us-central1.run.app/"
    "manifest/latest-arm64-mac.yml"
)
_VERSION_TTL_S = 6 * 3600.0
_VERSION_RETRY_S = 3600.0
_CHANGE_LISTS = {
    "2.23.0": "998057262",
    "2.24.0": "1000335682",
    "2.29.0": "1013060670",
    "2.32.1": "1021296516",
    "2.32.2": "1022991777",
    "2.33.0": "1023160026",
    "2.34.0": "1026637980",
    "2.35.0": "1028447422",
    "2.35.1": "1029194470",
    "2.35.2": "1029311855",
}

_UA_VERSION: str | None = None
_LOCAL_UA_VERSION = ""
_CLIENT_VERSION: str | None = None
_LOCAL_CLIENT_VERSION = ""
_LATEST_VERSION = FALLBACK_UA_VERSION
_LATEST_CHECKED_AT = 0.0
_LATEST_RETRY_AT = 0.0
_refresh_lock = threading.Lock()
_refresh_running = False


def _product_json_paths() -> list[Path]:
    app = Path("/Applications/Antigravity.app/Contents/Resources/app/product.json")
    user_app = Path.home() / "Applications/Antigravity.app/Contents/Resources/app/product.json"
    return [app, user_app]


def _info_plist_paths() -> list[Path]:
    app = Path("/Applications/Antigravity.app/Contents/Info.plist")
    user_app = Path.home() / "Applications/Antigravity.app/Contents/Info.plist"
    return [app, user_app]


def _version_tuple(text: str) -> tuple[int, ...] | None:
    core = text.strip().split("-", 1)[0].split("+", 1)[0]
    try:
        return tuple(int(part) for part in core.split("."))
    except ValueError:
        return None


def _at_least(version: str, floor: str) -> bool:
    got, need = _version_tuple(version), _version_tuple(floor)
    if got is None or need is None:
        return False
    width = max(len(got), len(need))
    return got + (0,) * (width - len(got)) >= need + (0,) * (width - len(need))


def _fetch_latest_version() -> str:
    from ..core import net as core_net

    req = urllib.request.Request(
        MANIFEST_URL,
        headers={"User-Agent": "electron-builder", "Cache-Control": "no-cache"},
    )
    with core_net.provider_urlopen("antigravity", req, timeout=10) as resp:
        raw = resp.read(4096).decode("utf-8")
    match = re.search(r"^version:\s*['\"]?([0-9]+\.[0-9]+\.[0-9]+)", raw, re.MULTILINE)
    if not match:
        raise ValueError("Antigravity manifest 缺少合法 version")
    return match.group(1)


def _refresh_latest_version() -> None:
    global _LATEST_VERSION, _LATEST_CHECKED_AT, _LATEST_RETRY_AT, _refresh_running
    try:
        latest = _fetch_latest_version()
        if not _at_least(latest, MIN_UA_VERSION):
            raise ValueError(f"Antigravity manifest 版本过低: {latest}")
        with _refresh_lock:
            _LATEST_VERSION = latest
            # 避免单调时钟 mock 为 0.0 时与「从未刷新」混淆。
            _LATEST_CHECKED_AT = max(time.monotonic(), 1e-6)
            _LATEST_RETRY_AT = 0.0
        log.info("antigravity Hub 最新版本: %s", latest)
    except Exception as exc:  # noqa: BLE001 - 版本刷新失败不能影响转发
        with _refresh_lock:
            _LATEST_RETRY_AT = time.monotonic() + _VERSION_RETRY_S
        log.debug("antigravity Hub 版本刷新失败，沿用缓存: %s", exc)
    finally:
        with _refresh_lock:
            _refresh_running = False


def _schedule_refresh() -> None:
    global _refresh_running
    with _refresh_lock:
        if _refresh_running:
            return
        _refresh_running = True
    threading.Thread(
        target=_refresh_latest_version, name="antigravity-version", daemon=True
    ).start()


def _refresh_latest_if_stale() -> None:
    if os.environ.get("ANTIGRAVITY_UA_VERSION", "").strip():
        return
    now = time.monotonic()
    with _refresh_lock:
        if now < _LATEST_RETRY_AT:
            return
        # 首次检查（_LATEST_CHECKED_AT <= 0）必须立即触发，不能受
        # time.monotonic() < _VERSION_TTL_S（刚开机不足 6 小时）阻塞。
        stale = _LATEST_CHECKED_AT <= 0.0 or (now - _LATEST_CHECKED_AT >= _VERSION_TTL_S)
    if stale:
        _schedule_refresh()


def _read_product_json() -> tuple[str, str]:
    ua = ""
    client = ""
    for path in _product_json_paths():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        ua = ua or str(data.get("ideVersion") or "").strip()
        client = client or str(data.get("version") or "").strip()
        if ua and client:
            break
    return ua, client


def _read_info_plist() -> str:
    """读取新版 Electron Antigravity.app 的 Contents/Info.plist 版本。

    新版 Antigravity Hub 改用 app.asar 打包，已无 Resources/app/product.json；
    真实安装版本位于 Info.plist 的 CFBundleShortVersionString / CFBundleVersion。
    """
    for path in _info_plist_paths():
        try:
            data = plistlib.loads(path.read_bytes())
        except (OSError, plistlib.InvalidFileException, ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        for key in ("CFBundleShortVersionString", "CFBundleVersion"):
            raw = str(data.get(key) or "").strip()
            if raw and _version_tuple(raw) is not None:
                return raw
    return ""


def _resolve_versions() -> tuple[str, str, str, str]:
    """解析 ``(ua_ver, client_ver, pinned_local_ua, pinned_local_client)``。

    ``_detect_versions`` / ``ua_version`` / ``client_version`` 共用同一份优先级：
    env > 旧版 product.json / 新版 Electron Hub Info.plist（需 >= MIN_UA_VERSION）
    > 动态 manifest / fallback；未被 env 或 product.json 固定时，X-Client-Version
    跟随最终 UA 版本。
    """
    env_ua = os.environ.get("ANTIGRAVITY_UA_VERSION", "").strip()
    env_client = os.environ.get("ANTIGRAVITY_CLIENT_VERSION", "").strip()
    prod_ua, prod_client = ("", "") if (env_ua and env_client) else _read_product_json()
    local_ua = prod_ua or ("" if env_ua else _read_info_plist())
    if env_ua:
        detected_ua, pinned_ua = env_ua, ""
    elif local_ua and _at_least(local_ua, MIN_UA_VERSION):
        detected_ua, pinned_ua = local_ua, local_ua
    else:
        detected_ua, pinned_ua = _LATEST_VERSION, ""
    if env_client:
        detected_client, pinned_client = env_client, ""
    elif prod_client:
        detected_client, pinned_client = prod_client, prod_client
    else:
        detected_client, pinned_client = detected_ua, ""
    return detected_ua, detected_client, pinned_ua, pinned_client


def _detect_versions() -> tuple[str, str]:
    detected_ua, detected_client, _, _ = _resolve_versions()
    return detected_ua, detected_client


def ua_version() -> str:
    global _LOCAL_UA_VERSION, _UA_VERSION
    env_ua = os.environ.get("ANTIGRAVITY_UA_VERSION", "").strip()
    if env_ua:
        return env_ua
    if _UA_VERSION is None:
        detected_ua, _, pinned_ua, _ = _resolve_versions()
        _LOCAL_UA_VERSION = pinned_ua
        if not _LOCAL_UA_VERSION:
            _refresh_latest_if_stale()
            detected_ua = _LATEST_VERSION
        _UA_VERSION = detected_ua
    elif _LOCAL_UA_VERSION:
        # 本机版本优先；只有未安装或本机过旧的动态模式才跟随 manifest。
        _UA_VERSION = _LOCAL_UA_VERSION
    else:
        _refresh_latest_if_stale()
        _UA_VERSION = _LATEST_VERSION
    return _UA_VERSION


def client_version() -> str:
    global _CLIENT_VERSION, _LOCAL_CLIENT_VERSION
    env_client = os.environ.get("ANTIGRAVITY_CLIENT_VERSION", "").strip()
    if env_client:
        return env_client
    if _CLIENT_VERSION is None:
        # ua_version 已解析过时只需看旧版 product.json 是否固定了 version，
        # 避免为同一请求重复读取解析 Info.plist。
        if _UA_VERSION is not None:
            _, prod_client = _read_product_json()
            _LOCAL_CLIENT_VERSION = prod_client
            _CLIENT_VERSION = prod_client or ua_version()
        else:
            _, detected_client, _, pinned_client = _resolve_versions()
            _LOCAL_CLIENT_VERSION = pinned_client
            _CLIENT_VERSION = detected_client if pinned_client else ua_version()
    elif _LOCAL_CLIENT_VERSION:
        _CLIENT_VERSION = _LOCAL_CLIENT_VERSION
    else:
        # 未被 env 或旧版 product.json 固定时，动态跟随 ua_version()（含 manifest 刷新），
        # 避免 User-Agent 与 X-Client-Version 脱节。
        _CLIENT_VERSION = ua_version()
    return _CLIENT_VERSION


def user_agent(model: str = "") -> str:
    del model  # 原生 Hub 请求不把模型名拼进 UA。
    plat = platform.system().lower()
    arch = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64"}.get(
        platform.machine().lower(), platform.machine().lower()
    )
    version = ua_version()
    metadata = f"{HUB_METADATA_PREFIX}; os_type={plat}; arch={arch}"
    changelist = _CHANGE_LISTS.get(version)
    if changelist:
        metadata += f"; cl={changelist}"
    return f"antigravity/hub/{version} ({metadata})"


def auth_headers(access_token: str, model: str = "", stream: bool = False) -> dict[str, str]:
    del stream
    return {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "User-Agent": user_agent(model),
        # 上游对「有效 token 但不像客户端」的请求会回裸 429（无 Retry-After），
        # 这三个头是 Antigravity 官方客户端必带的标识，缺一就被风控挡。
        "X-Client-Name": "antigravity",
        "X-Client-Version": client_version(),
        "x-goog-api-client": "gl-node/18.18.2 fire/0.8.6 grpc/1.10.x",
    }


def metadata_headers() -> dict[str, str]:
    headers = auth_headers(access_token="")
    headers.update({
        "X-Client-Name": "antigravity",
        "X-Client-Version": client_version(),
        "x-goog-api-client": "gl-node/18.18.2 fire/0.8.6 grpc/1.10.x",
    })
    return headers
