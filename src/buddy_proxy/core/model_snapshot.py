"""模型目录「刷新结果」的落盘快照（``~/.buddy-proxy/refreshed_models.json``）。

管理页「模型」页点「↻ 重新拉取」后，各 provider 把上游目录写进**内存**
（``self._discovered`` / ``self._models`` / ``DISCOVERED_CREDITS`` …），进程
一重启就回到静态底表——owner 2026-12-27 反馈「重启 buddy 之后，重新获取的
模型列表就又重置了」就是这个问题。

本模块提供**统一**的落盘 / 读回机制（不按 provider 各写一份）：

- 存储：状态目录（与 ``settings.json`` 同级）下的 ``refreshed_models.json``；
- 结构：``{"version": 1, "providers": {"<provider id>": {"updated_at": 1798…,
  "models": [...]}}}``——按 provider id 分桶（``trae`` / ``traeintl`` /
  ``qoder`` / ``qoderintl`` / ``aistudio`` …），``models`` 就是 ``refresh_models``
  成功时对外返回的那份条目列表（含展示名、context_window/max_input、
  max_output、credits/倍率、图片能力等渲染 ``/v1/models`` 所需字段）；
- **只落盘「刷新成功且非空」的结果**：刷新失败时调用方压根不会调
  :func:`save_provider_models`，已有好快照原样保留；
- **写前先备份 + 只保留最新两个备份**（owner 明确要求）：现有正式文件先复制
  成 ``refreshed_models.json.bak-<时间戳>``，再用临时文件 + ``os.replace``
  原子替换正式文件；随后扫描同目录下该文件的全部 ``.bak-`` 备份，按修改时间
  排序**只留最新 2 个**，更早的删掉。备份是独立的 ``.bak-`` 文件，正式文件
  自己永远不算备份、不会被清理逻辑删掉；
- **损坏不崩进程**：文件解析失败（非法 JSON / 结构不对）当「没有快照」处理
  并 warning，调用方回退静态底表。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
from typing import Any, Iterable

from .paths import ensure_state_dir, state_file

log = logging.getLogger(__name__)

#: 落盘文件名（状态目录下，与 ``settings.json`` 同级）。
SNAPSHOT_FILENAME = "refreshed_models.json"

#: 备份文件名前缀：``refreshed_models.json.bak-<时间戳>``。
_BACKUP_INFIX = ".bak-"

#: 最多保留的备份个数（不含正式文件本身）。
MAX_BACKUPS = 2

#: 进程内互斥：多个 provider 并发刷新时串行读写同一个 JSON 文件。
_lock = threading.Lock()


def snapshot_path() -> "os.PathLike[str]":
    """正式快照文件路径（``~/.buddy-proxy/refreshed_models.json``）。"""
    return state_file(SNAPSHOT_FILENAME)


def backup_paths() -> list["os.PathLike[str]"]:
    """当前该文件的全部 ``.bak-`` 备份，按修改时间从新到旧排。

    只认 :func:`_backup_current` 生成的那种命名（``<正式名>.bak-<时间戳>``，
    同秒冲突时追加 ``-<序号>``）——同目录里手工放的其它 ``.bak-`` 前缀文件
    不会被当成我们的备份纳入清理。
    """
    path = snapshot_path()
    parent = path.parent
    pattern = re.compile(re.escape(path.name + _BACKUP_INFIX) + r"\d{8}_\d{6}(?:-\d+)?$")
    try:
        entries = [p for p in parent.iterdir() if pattern.match(p.name)]
    except OSError:
        return []
    # 按 mtime 排序（同一秒内连续写多次时 mtime 可能相同，再按名字兜底——
    # 名字里带序号/时间戳，字典序大的是更新的那个）。
    entries.sort(key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
    return entries


def _load_all() -> dict[str, Any]:
    """读整份快照；不存在/损坏都返回空骨架（不抛）。"""
    path = snapshot_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 1, "providers": {}}
    except (OSError, ValueError) as exc:
        log.warning("refreshed_models.json 读取失败（按无快照处理）: %s", exc)
        return {"version": 1, "providers": {}}
    if not isinstance(raw, dict):
        log.warning("refreshed_models.json 结构异常（非 dict），忽略")
        return {"version": 1, "providers": {}}
    providers = raw.get("providers")
    if not isinstance(providers, dict):
        providers = {}
    return {"version": 1, "providers": providers}


def load_provider_models(provider_id: str) -> list[dict[str, Any]]:
    """取某 provider 的最近一次刷新快照；没有/损坏返回 ``[]``。

    返回的条目是**深拷贝**（调用方可以随意改，不会污染缓存）。
    """
    if not provider_id:
        return []
    with _lock:
        data = _load_all()
    bucket = data["providers"].get(provider_id)
    if not isinstance(bucket, dict):
        return []
    models = bucket.get("models")
    if not isinstance(models, list):
        return []
    out: list[dict[str, Any]] = []
    for item in models:
        if isinstance(item, dict):
            out.append(json.loads(json.dumps(item, ensure_ascii=False)))
        elif isinstance(item, str) and item.strip():
            # 历史/容错形状：纯字符串条目当 id 用（与 models_api._model_id_of 同口径）。
            out.append({"id": item.strip()})
    return out


def load_provider_updated_at(provider_id: str) -> str | None:
    """某 provider 快照的 ``updated_at``（ISO 字符串）；没有则 ``None``。"""
    with _lock:
        data = _load_all()
    bucket = data["providers"].get(provider_id)
    if isinstance(bucket, dict):
        value = bucket.get("updated_at")
        if isinstance(value, str):
            return value
    return None


def _timestamp() -> str:
    return time.strftime("%Y%m%d_%H%M%S")


def _backup_current() -> "os.PathLike[str] | None":
    """把现有正式文件复制成一份新备份；正式文件不存在则什么也不做。

    返回新备份的路径（没备份时为 ``None``）。备份名带时间戳；同一秒内连写
    多次时自动追加序号，不吃掉之前的备份。
    """
    path = snapshot_path()
    if not path.exists():
        return None
    base = f"{path.name}{_BACKUP_INFIX}{_timestamp()}"
    target = path.with_name(base)
    n = 1
    while target.exists():
        target = path.with_name(f"{base}-{n}")
        n += 1
    shutil.copy2(path, target)
    return target


def _prune_backups(keep: int = MAX_BACKUPS) -> list[str]:
    """只保留最新的 ``keep`` 个备份，删掉更早的；返回被删的文件名。"""
    removed: list[str] = []
    for old in backup_paths()[keep:]:
        try:
            old.unlink()
            removed.append(old.name)
        except OSError as exc:
            log.warning("旧备份清理失败 %s: %s", old, exc)
    return removed


def save_provider_models(
    provider_id: str,
    models: Iterable[dict[str, Any] | str],
    *,
    updated_at: str | None = None,
) -> "os.PathLike[str] | None":
    """把某 provider 的刷新结果写进快照文件（写前备份、只留最新 2 个备份）。

    - ``models`` 为空或没有一条有效条目时**不写**（返回 ``None``）——空结果
      不能覆盖已有的好快照；
    - 现有正式文件先复制成 ``.bak-<时间戳>`` 备份，再原子替换正式文件
      （临时文件 + ``os.replace``），最后清理旧备份只留最新
      :data:`MAX_BACKUPS` 个；
    - 写失败只 log warning（落盘失败不影响本次刷新的内存结果），返回 ``None``。
    """
    items: list[dict[str, Any]] = []
    for m in models or []:
        if isinstance(m, dict):
            mid = str(m.get("id") or "").strip()
            if mid:
                items.append(m)
        elif isinstance(m, str) and m.strip():
            items.append({"id": m.strip()})
    if not items or not provider_id:
        return None

    path = snapshot_path()
    with _lock:
        data = _load_all()
        data["providers"][provider_id] = {
            "updated_at": updated_at or time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "models": items,
        }
        try:
            ensure_state_dir()
            _backup_current()
            tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            log.warning("refreshed_models.json 写入失败（%s）: %s", provider_id, exc)
            return None
        removed = _prune_backups()
    if removed:
        log.info("refreshed_models.json 旧备份已清理: %s", ", ".join(removed))
    return path
