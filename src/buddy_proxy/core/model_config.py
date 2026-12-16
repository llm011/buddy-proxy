"""统一读取 ``models_config.json`` 并叠加本机私有模型配置。

仓库里的静态配置只保留少量公开示例；完整、随上游频繁变化的 Trae PAT 目录
（费率、额度包、窗口、内部映射等）放在状态目录的
``traepat_models.local.json``，不进入 git。

本地覆盖只替换 ``provider == "traepat"`` 的条目，其它通道仍完全以仓库配置为准。
"""

from __future__ import annotations

import json
import os
import pathlib
from typing import Any

from buddy_proxy.core.paths import state_file

_BUNDLED_CONFIG = pathlib.Path(__file__).resolve().parents[1] / "web" / "models_config.json"
_LOCAL_ENV = "TRAE_PAT_MODELS_LOCAL_FILE"


def bundled_config_path() -> pathlib.Path:
    return _BUNDLED_CONFIG


def local_config_path() -> pathlib.Path:
    configured = os.environ.get(_LOCAL_ENV, "").strip()
    if configured:
        return pathlib.Path(configured).expanduser()
    return state_file("traepat_models.local.json")


def _read_json(path: pathlib.Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError):
        # 坏本地配置不能拖垮整个网关；调用方仍可使用仓库兜底。
        return None
    if isinstance(data, list):
        data = {"models": data}
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        return None
    return data


def load_models_config(*, include_local: bool = True) -> dict[str, Any]:
    """返回合并后的模型配置。

    本地文件存在时，其中的 traepat 条目整体替换仓库里的 traepat 条目；
    非 traepat 条目保持仓库顺序和内容。
    """
    bundled = _read_json(_BUNDLED_CONFIG) or {"models": []}
    models = list(bundled.get("models") or [])
    if not include_local:
        return {"models": models}

    local = _read_json(local_config_path())
    if local is None:
        return {"models": models}

    local_trapat = [
        item for item in local.get("models", [])
        if isinstance(item, dict) and item.get("provider") == "traepat"
    ]
    kept = [
        item for item in models
        if not (isinstance(item, dict) and item.get("provider") == "traepat")
    ]
    return {"models": [*kept, *local_trapat]}


def config_signature() -> tuple[int, int]:
    """供热加载判断 bundled/local 文件是否变化（mtime_ns）。"""
    def mtime_ns(path: pathlib.Path) -> int:
        try:
            return path.stat().st_mtime_ns
        except OSError:
            return 0

    return mtime_ns(_BUNDLED_CONFIG), mtime_ns(local_config_path())
