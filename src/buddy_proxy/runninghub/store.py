"""RunningHub 多账号凭据与额度信息存储。

凭据文件权限固定 0600，使用原子写 + flock 防止并发写坏。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

from buddy_proxy.core.account_store import atomic_write_json, read_json_dict

_DEFAULT_STORE_PATH = Path.home() / ".buddy-proxy" / "runninghub_accounts.json"


def _store_path() -> Path:
    env = os.environ.get("RUNNINGHUB_ACCOUNTS_PATH", "").strip()
    return Path(env) if env else _DEFAULT_STORE_PATH


def _account_id_for_key(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:12]


def _account_id_for_email(email: str) -> str:
    # 同一个邮箱换密码 / 换 key 不该生成第二条记录，所以 id 只看邮箱（小写归一）。
    # 前缀 e 和按 key 算的 id 区分开，老数据迁移时不会撞。
    return "e" + hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()[:11]


def _mask_key(api_key: str) -> str:
    if len(api_key) <= 8:
        return "****"
    return f"{api_key[:4]}...{api_key[-4:]}"


def _mask_email(email: str) -> str:
    email = (email or "").strip()
    if "@" not in email:
        return "****" if email else ""
    name, _, domain = email.partition("@")
    shown = name[:2] if len(name) > 2 else name[:1]
    return f"{shown}***@{domain}"


def _read_raw() -> dict[str, Any]:
    data = read_json_dict(_store_path())
    if not isinstance(data, dict) or not isinstance(data.get("accounts"), list):
        return {"accounts": []}
    return data


def _write_raw(data: dict[str, Any]) -> None:
    atomic_write_json(_store_path(), data)


def _session_status(ws: dict[str, Any] | None) -> dict[str, Any]:
    """给 UI 看的登录态摘要：有没有、什么时候过期、上次为什么失败。"""
    if not isinstance(ws, dict) or not ws.get("access_token"):
        return {"logged_in": False}
    expires_at = float(ws.get("expires_at") or 0)
    return {
        "logged_in": True,
        "user_id": ws.get("user_id") or "",
        "expires_at": expires_at,
        "expires_in_days": round((expires_at - time.time()) / 86400, 1) if expires_at else None,
        "refreshed_at": ws.get("refreshed_at"),
        "last_error": str(ws.get("last_error") or ""),
        "last_error_at": ws.get("last_error_at"),
    }


def _public(acc: dict[str, Any]) -> dict[str, Any]:
    """脱敏后的账号视图：绝不带 password / refresh_token / 完整 access_token / api_key。"""
    out = dict(acc)
    out.pop("password", None)
    out.pop("api_key", None)
    out.pop("web_session", None)
    out["masked_email"] = _mask_email(str(acc.get("email") or ""))
    out["masked_key"] = _mask_key(str(acc.get("api_key") or ""))
    out["web_session_status"] = _session_status(acc.get("web_session"))
    out["banned"] = bool(acc.get("banned"))
    # account_info 是上游 dict 整个存进来的，万一哪天接口多回一个 apiKey/token 字段，
    # 这里兜底抹掉——别指望上游永远不加字段
    info = out.get("account_info")
    if isinstance(info, dict):
        out["account_info"] = {k: v for k, v in info.items() if not _looks_secret(k)}
    return out


def mark_banned(account_id: str, reason: str | None = None) -> bool:
    """把账号标记为「已被平台封禁」。之后 ``get_active_accounts`` 不再返回它。

    为什么需要显式标记而不是靠 last_error：封禁是**永久性**状态，靠冷却字段
    （last_error_at + 5 分钟）挡不住 dailygift 的退避循环——退避到期它还会再撞。
    落成独立字段后，循环 / 提交 / 刷新三条路都在入口就把它过滤掉。
    ``reason`` 存封禁原文（截断），UI 徽标的 tooltip 用。
    """
    data = _read_raw()
    for item in data["accounts"]:
        if item.get("account_id") == account_id:
            item["banned"] = True
            if reason:
                item["banned_reason"] = str(reason)[:200]
            item["banned_at"] = int(time.time())
            _write_raw(data)
            return True
    return False


def clear_ban(account_id: str) -> bool:
    """用户在网页上申诉解封后手动恢复该账号（relogin 成功时也自动调）。"""
    data = _read_raw()
    for item in data["accounts"]:
        if item.get("account_id") == account_id:
            if not (item.get("banned") or item.get("banned_reason")):
                return False
            item.pop("banned", None)
            item.pop("banned_reason", None)
            item.pop("banned_at", None)
            _write_raw(data)
            return True
    return False


def _looks_secret(key: str) -> bool:
    k = key.lower()
    return k.endswith(("key", "token", "secret", "password")) or "apikey" in k


def list_accounts(*, include_secret: bool = False) -> list[dict[str, Any]]:
    """列出所有已保存的 RunningHub 账号。默认脱敏 email / api_key / 登录态。"""
    result: list[dict[str, Any]] = []
    for item in _read_raw().get("accounts", []):
        if not isinstance(item, dict):
            continue
        result.append(dict(item) if include_secret else _public(item))
    return result


def get_active_accounts() -> list[dict[str, Any]]:
    """返回能用的账号（按用户排序）：有邮箱密码（网页端）或 api_key（OpenAPI）都算。

    被平台封禁的账号**不**算 active：再撞登录只会把退避循环变成永久后台噪音。
    要看被封的号走 ``list_accounts``（banned 字段随脱敏视图带出）。
    """
    out: list[dict[str, Any]] = []
    for item in _read_raw().get("accounts", []):
        if not isinstance(item, dict):
            continue
        if item.get("banned"):
            continue
        if (item.get("email") and item.get("password")) or item.get("api_key"):
            out.append(dict(item))
    return out


def get_account(account_id: str) -> dict[str, Any] | None:
    for item in _read_raw().get("accounts", []):
        if isinstance(item, dict) and item.get("account_id") == account_id:
            return dict(item)
    return None


def upsert_account(
    *,
    email: str | None = None,
    password: str | None = None,
    api_key: str | None = None,
    label: str | None = None,
    account_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """新增或更新一个 RunningHub 账号。

    主键优先按邮箱（网页端登录态），没有邮箱才按 api_key（纯 OpenAPI 账号）。
    ``password`` 传 ``None`` 表示不改密码（避免只改备注时把密码冲掉）；传非空
    则覆盖并**作废旧登录态**——密码都换了，旧 token 随时会被踢。
    """
    email = (email or "").strip()
    api_key = (api_key or "").strip()
    if not email and not api_key:
        raise ValueError("email 或 api_key 至少要有一个")
    if email and password is not None and not password:
        raise ValueError("有邮箱的账号 password 不能为空")

    aid = _account_id_for_email(email) if email else _account_id_for_key(api_key)
    data = _read_raw()
    accounts: list[dict[str, Any]] = data["accounts"]
    now = int(time.time())

    existing = next((a for a in accounts if a.get("account_id") == aid), None)
    if existing is None:
        existing = {"account_id": aid, "created_at": now, "email": email, "api_key": api_key}
        accounts.append(existing)
    else:
        if email:
            existing["email"] = email
        if api_key:
            existing["api_key"] = api_key
    if password:
        existing["password"] = password
        existing.pop("web_session", None)
    if label is not None and label.strip():
        existing["label"] = label.strip()
    elif not existing.get("label"):
        existing["label"] = email or f"rh-{api_key[-4:]}"
    if account_info is not None:
        existing["account_info"] = dict(account_info)
        existing["quota_updated_at"] = now
    existing["updated_at"] = now
    _write_raw(data)
    return _public(existing)


def update_session(account_id: str, session: dict[str, Any]) -> dict[str, Any] | None:
    """写入/更新登录态（``WebSession.to_dict()``）。"""
    data = _read_raw()
    for item in data["accounts"]:
        if item.get("account_id") == account_id:
            item["web_session"] = dict(session)
            item["session_updated_at"] = int(time.time())
            _write_raw(data)
            return _public(item)
    return None


def clear_session(account_id: str) -> bool:
    data = _read_raw()
    for item in data["accounts"]:
        if item.get("account_id") == account_id:
            item.pop("web_session", None)
            _write_raw(data)
            return True
    return False


def _positive_number(info: dict[str, Any], key: str) -> bool:
    value = info.get(key)
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def _depleted_recovered(info: dict[str, Any]) -> bool:
    """按导致耗尽的上游错误码判断对应资源是否恢复，顺序保持不变。"""
    code = str(info.get("depletedCode") or "").strip()
    if not code:
        code = str(info.get("depletedReason") or "").split(":", 1)[0].strip()
    if code == "414":
        return _positive_number(info, "activityPoints")
    if code == "605":
        return _positive_number(info, "transitionCoins") or _positive_number(info, "walletBalance")
    if code == "821":
        return _positive_number(info, "paidPoints")
    return False


def update_account_info(
    account_id: str, account_info: dict[str, Any], *, recover_depleted: bool = False,
) -> dict[str, Any] | None:
    """更新额度缓存；耗尽标记必须显式恢复，不能被普通余额刷新顺手抹掉。

    手动刷新和每日领取后的自动刷新都传 ``recover_depleted=True``，共用
    :func:`_depleted_recovered` 的错误码/资源映射，避免 605 被活动积分误恢复。
    """
    data = _read_raw()
    for item in data["accounts"]:
        if item.get("account_id") == account_id:
            previous = item.get("account_info")
            previous = previous if isinstance(previous, dict) else {}
            info = dict(account_info)
            for key in ("depletedAt", "depletedReason", "depletedCode"):
                if key in previous:
                    info[key] = previous[key]
            if recover_depleted and _depleted_recovered(info):
                for key in ("depletedAt", "depletedReason", "depletedCode"):
                    info.pop(key, None)
            item["account_info"] = info
            item["quota_updated_at"] = int(time.time())
            _write_raw(data)
            return _public(item)
    return None


def move_account_to_end(
    account_id: str, *, reason: str = "", info: dict[str, Any] | None = None, code: str = "",
) -> bool:
    """把账号挪到列表末尾，并在 account_info 里记一笔「为什么」。

    「账号用完了」的判定在上游：414 = 活动积分低于预估（门槛，不扣）、605 = 钱包 /
    过渡币付不起、821 = 消费级 key 只能花付费积分。被判了就排到最后，下次 submit
    自然轮到下一个号。不做删除——积分每天清零重置，刷新余额够用了只是清掉标记
    （clear_account_depleted），顺序不变，让用户排的序决定后续调度。

    ``info`` 可顺带写入最新的 account_info（刷新余额时用）。
    """
    data = _read_raw()
    accounts: list[dict[str, Any]] = data["accounts"]
    idx = next((i for i, a in enumerate(accounts) if a.get("account_id") == account_id), None)
    if idx is None:
        return False
    acc = accounts.pop(idx)
    if info is not None:
        acc["account_info"] = dict(info)
        acc["quota_updated_at"] = int(time.time())
    acc["account_info"] = dict(acc.get("account_info") or {})
    acc["account_info"]["depletedAt"] = int(time.time())
    acc["account_info"]["depletedReason"] = reason[:200]
    # 恢复判据必须看结构化错误码；从整段文案猜会让 605/821 被活动积分误清。
    acc["account_info"]["depletedCode"] = code.strip() or reason.split(":", 1)[0].strip()
    acc["updated_at"] = int(time.time())
    accounts.append(acc)
    _write_raw(data)
    return True


def clear_account_depleted(account_id: str) -> bool:
    """余额恢复（积分重置 / 刷新后够用了）就清掉「已耗尽」标记，但**不改顺序**——
    顺序是用户排的，自动挪过去可以，自动挪回来不行。"""
    data = _read_raw()
    for item in data["accounts"]:
        if item.get("account_id") == account_id:
            info = dict(item.get("account_info") or {})
            # 三个键都要清（不能用 or 短路——depletedAt 为真时其余会被留下）
            changed = any(key in info for key in ("depletedAt", "depletedReason", "depletedCode"))
            info.pop("depletedAt", None)
            info.pop("depletedReason", None)
            info.pop("depletedCode", None)
            if changed:
                item["account_info"] = info
                _write_raw(data)
            return changed
    return False


def delete_account(account_id: str) -> bool:
    data = _read_raw()
    before = len(data["accounts"])
    data["accounts"] = [a for a in data["accounts"] if a.get("account_id") != account_id]
    if len(data["accounts"]) == before:
        return False
    _write_raw(data)
    return True


def rename_account(account_id: str, label: str) -> bool:
    new_label = label.strip()
    if not new_label:
        return False
    data = _read_raw()
    for item in data["accounts"]:
        if item.get("account_id") == account_id:
            item["label"] = new_label
            item["updated_at"] = int(time.time())
            _write_raw(data)
            return True
    return False


def reorder_accounts(order: list[str]) -> list[dict[str, Any]]:
    data = _read_raw()
    by_id = {a.get("account_id"): a for a in data["accounts"] if a.get("account_id")}
    reordered: list[dict[str, Any]] = []
    seen: set[str] = set()
    for aid in order:
        if aid in by_id and aid not in seen:
            reordered.append(by_id[aid])
            seen.add(aid)
    for aid, item in by_id.items():
        if aid not in seen:
            reordered.append(item)
    data["accounts"] = reordered
    _write_raw(data)
    return list_accounts(include_secret=False)


# ---- 工作流（AI 应用）列表存储 ----

def _workflows_path() -> Path:
    env = os.environ.get("RUNNINGHUB_WORKFLOWS_PATH", "").strip()
    return Path(env) if env else (Path.home() / ".buddy-proxy" / "runninghub_workflows.json")


def _read_workflows_raw() -> dict[str, Any]:
    data = read_json_dict(_workflows_path())
    if not isinstance(data, dict) or not isinstance(data.get("workflows"), list):
        return {"workflows": []}
    return data


def list_workflows() -> list[dict[str, Any]]:
    return [dict(w) for w in _read_workflows_raw().get("workflows", []) if isinstance(w, dict)]


def upsert_workflow(workflow: dict[str, Any]) -> dict[str, Any]:
    wid = str(workflow.get("webappId") or "").strip()
    if not wid:
        raise ValueError("webappId 不能为空")
    data = _read_workflows_raw()
    items: list[dict[str, Any]] = data["workflows"]
    now = int(time.time())
    entry = dict(workflow)
    entry["webappId"] = wid
    entry["updated_at"] = now

    idx = next((i for i, w in enumerate(items) if str(w.get("webappId")) == wid), None)
    if idx is None:
        entry["created_at"] = now
        items.append(entry)
    else:
        entry["created_at"] = items[idx].get("created_at", now)
        items[idx] = entry
    atomic_write_json(_workflows_path(), data)
    return entry


def delete_workflow(webapp_id: str) -> bool:
    wid = str(webapp_id).strip()
    data = _read_workflows_raw()
    before = len(data["workflows"])
    data["workflows"] = [w for w in data["workflows"] if str(w.get("webappId")) != wid]
    if len(data["workflows"]) == before:
        return False
    atomic_write_json(_workflows_path(), data)
    return True


def rename_workflow(webapp_id: str, name: str, billing_type: str | None = None) -> bool:
    wid = str(webapp_id).strip()
    new_name = name.strip()
    if not wid or not new_name:
        return False
    data = _read_workflows_raw()
    for item in data["workflows"]:
        if str(item.get("webappId")) == wid:
            item["name"] = new_name
            if billing_type is not None and billing_type.strip():
                item["billingType"] = billing_type.strip()
            item["updated_at"] = int(time.time())
            atomic_write_json(_workflows_path(), data)
            return True
    return False


# ---- 任务队列存储 ----
#
# 一次站内运行 = 一条记录：提交即落盘（status=SUBMITTING），后台执行器负责把状态往前推
# （RUNNING → SUCCESS / FAILED / TIMEOUT / CANCELLED），UI 轮询列表就能看到进度，
# 不用像以前那样在弹窗里挂着一个 HTTP 请求等到出图。
#
# 记录里**不放**账号密码 / token，只放 account_id；参数原样存（nodeInfoList 是用户填的
# 表单值，没有敏感信息），失败原因存解析后的 exception_message（截断）。

_TASKS_LIMIT = 200
# 归档记录单独一份上限。归档的都是最老的任务、之后不会再被 upsert，如果和当前队列
# 共用一个按 created_at 淘汰的上限，新任务一多先把归档的挤掉，归档就白做了。
_ARCHIVED_LIMIT = 200


def _tasks_path() -> Path:
    env = os.environ.get("RUNNINGHUB_TASKS_PATH", "").strip()
    return Path(env) if env else (Path.home() / ".buddy-proxy" / "runninghub_tasks.json")


def _read_tasks_raw() -> dict[str, Any]:
    data = read_json_dict(_tasks_path())
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        return {"tasks": []}
    return data


def _write_tasks_raw(data: dict[str, Any]) -> None:
    atomic_write_json(_tasks_path(), data)


def list_tasks(*, limit: int | None = None, archived: bool = False) -> list[dict[str, Any]]:
    """按创建时间倒序（新的在前）。``limit`` 为 None 时全量。"""
    items = [
        dict(t) for t in _read_tasks_raw().get("tasks", [])
        if isinstance(t, dict) and bool(t.get("archived")) is archived
    ]
    items.sort(key=lambda t: float(t.get("created_at") or 0), reverse=True)
    return items if limit is None else items[:limit]


def get_task(task_id: str) -> dict[str, Any] | None:
    for t in _read_tasks_raw().get("tasks", []):
        if isinstance(t, dict) and str(t.get("taskId")) == str(task_id):
            return dict(t)
    return None


def upsert_task(task: dict[str, Any]) -> dict[str, Any]:
    """新增或按 ``taskId`` 更新一条任务记录；只保留最近 ``_TASKS_LIMIT`` 条。"""
    tid = str(task.get("taskId") or "").strip()
    if not tid:
        raise ValueError("taskId 不能为空")
    data = _read_tasks_raw()
    items: list[dict[str, Any]] = data["tasks"]
    now = time.time()
    entry = dict(task)
    entry["taskId"] = tid
    entry["updated_at"] = now

    idx = next((i for i, t in enumerate(items) if str(t.get("taskId")) == tid), None)
    if idx is None:
        entry.setdefault("created_at", now)
        items.append(entry)
    else:
        entry["created_at"] = items[idx].get("created_at", now)
        # 展示用的字段（名字 / 缩略图 / 成本）累计合并，别被一次只改状态的写入抹掉
        for k, v in items[idx].items():
            entry.setdefault(k, v)
        items[idx] = entry
    if len(items) > _TASKS_LIMIT:
        items.sort(key=lambda t: float(t.get("created_at") or 0), reverse=True)
        kept: list[dict[str, Any]] = []
        n_live = n_archived = 0
        for t in items:
            if t.get("archived"):
                if n_archived < _ARCHIVED_LIMIT:
                    kept.append(t)
                    n_archived += 1
            elif n_live < _TASKS_LIMIT:
                kept.append(t)
                n_live += 1
        items[:] = kept
    _write_tasks_raw(data)
    return entry


def update_task(task_id: str, **fields: Any) -> dict[str, Any] | None:
    """只改几个字段（状态推进时用），其余保留。"""
    cur = get_task(task_id)
    if cur is None:
        return None
    cur.update(fields)
    return upsert_task(cur)


def delete_task(task_id: str) -> bool:
    data = _read_tasks_raw()
    before = len(data["tasks"])
    data["tasks"] = [t for t in data["tasks"] if str(t.get("taskId")) != str(task_id)]
    if len(data["tasks"]) == before:
        return False
    _write_tasks_raw(data)
    return True
