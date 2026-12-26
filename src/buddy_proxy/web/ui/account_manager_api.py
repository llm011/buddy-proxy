"""管理 UI：跨通道「账号管理」聚合接口。

额度页的通道面板按 ``quota.items`` 分组渲染——某个账号额度查询失败
（``query_failed``）时不一定单独成卡，于是**失效账号在列表里看不见、也就
点不到删除按钮**（owner 的痛点：「登录失效的账号在额度列表里看不到，所以
更没法删掉」）。

所以单独给一个「账号管理」弹窗的数据源：**按本地账号列表**
（``accounts_status`` / ``list_accounts``）列全部账号，与额度查询结果无关。
``GET /ui/api/accounts`` 一次返回全部通道；删除走在它旁边的
``POST /ui/api/accounts/delete``——它调完整的那条通道删除路由（凭据/索引/
冷却/额度缓存作废一处不落），再把**该通道的账号快照与重查后的额度快照**
塞回响应，前端据此只重绘一个面板、不整页 refreshAll。

为什么在聚合层统一删除而不是让前端直接打各通道的 ``/accounts/delete``：
各通道回包形状不一（``{accounts:{accounts:[...]}}`` / ``{accounts:[...]}`` /
``{ok:true}`` / 只有 ``{"id"}`` 的 kiro 与 comate），有的还**根本不带额度
快照**（codex/kimi/qoder/trae… 删完只回账号列表，额度条还在 BENEFITS 里
挂着，被删账号的卡要等下一轮轮询才消失）。统一收口后前端只认一种回包。

状态**不能只看本地凭据**：codebuddy 等通道的 ``token`` 字段只判
``bool(cred["refresh_token"])``——文件里有 refresh_token 字符串就写 ``ok``，
即使它已被上游吊销（2026-12 实报：#5 号 refresh 返回 401 invalid_grant /
12153，``/ui/api/codebuddy/accounts`` 仍 ``token: "ok"``、无 ``cred_invalid``，
弹窗 11 个号全绿「正常」，下面的额度面板却写「1/11 个账号取不到额度（#5）」）。
所以这里**只读内存里已缓存好的额度结果**（不触网、不重查上游），把
``query_failed`` 的账号序号贴回对应账户（``quota_error`` / ``cred_invalid``），
让弹窗与额度面板说同一件事。
"""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException, Request

from buddy_proxy.core.state import app
from buddy_proxy.web.ui.channels.helpers import _provider_quota_after_write

from .common import _ensure_local

#: 调各通道路由函数用的本机请求空壳（路由里只读 ``request.client.host``）。
_LOCAL_REQUEST = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))

#: 汇总失败说明条里「N/M 个账号取不到额度（#1、#5、#9）」的括号正文。
#: 各通道格式统一是 ``#N`` 用中文顿号/逗号/空格分隔（codebuddy 用「、」，
#: 个别改过格式的也兼容半角），所以直接抓 ``#\d+`` 就够稳。
_FAILED_IDX_RE = re.compile(r"#\s*(\d+)")


class _FakeRequest:
    """给「需要读 JSON body」的通道删除路由用的假 Request。"""

    def __init__(self, body: dict[str, Any], query: dict[str, str] | None = None):
        self._body = body
        self.query_params = query or {}
        self.headers: dict[str, str] = {}

    async def json(self) -> dict[str, Any]:
        return self._body

    async def body(self) -> bytes:
        import json

        return json.dumps(self._body).encode()


#: 弹窗按这个顺序列通道组。与额度页各面板呈现顺序一致（codebuddy 在前，
#: traepat / runninghub 收尾）。不在表里的通道一律不进弹窗。
#:
#: - ``accounts``：取本地账号列表的路由函数名（``web.ui.channels`` 重新导出的）
#: - ``delete``：删除路由函数名；``None`` = 该通道不支持删除（弹窗置灰 + 原因）
#: - ``filter``：从共享账号池里只取该区账号（intl 通道）
#: - ``delete_kind``：``"id"`` POST ``{"id"}``（默认）/ ``"kiro"`` DELETE 路径
#:   参数 / ``"account_id"`` POST ``{"account_id"}`` / ``"comate"`` DELETE body
#: - ``per_account_delete``：删除路由是否按单个账号生效（comate 的 DELETE
#:   ``/account`` 会清掉整个 License，弹窗里不提供单删）
_CHANNEL_SPECS: tuple[dict[str, object], ...] = (
    {"id": "codebuddy", "name": "CodeBuddy", "accounts": "ui_codebuddy_accounts",
     "delete": "ui_codebuddy_accounts_delete"},
    {"id": "codebuddyintl", "name": "CodeBuddy 海外版", "accounts": "ui_codebuddyintl_accounts",
     "delete": "ui_codebuddy_accounts_delete", "delete_pid": "codebuddy",
     "filter": {"region": "global"}, "region": "global"},
    {"id": "trae", "name": "Trae", "accounts": "ui_trae_accounts",
     "delete": "ui_trae_accounts_delete"},
    {"id": "traeintl", "name": "Trae 海外版", "accounts": "ui_trae_accounts",
     "delete": "ui_trae_accounts_delete", "delete_pid": "trae",
     "filter": {"region": "global"}, "region": "global"},
    {"id": "kimi", "name": "Kimi", "accounts": "ui_kimi_accounts",
     "delete": "ui_kimi_accounts_delete"},
    {"id": "raccoon", "name": "小浣熊", "accounts": "ui_raccoon_accounts",
     "delete": "ui_raccoon_accounts_delete"},
    {"id": "codex", "name": "Codex", "accounts": "ui_codex_accounts",
     "delete": "ui_codex_accounts_delete"},
    {"id": "copilot", "name": "Copilot", "accounts": "ui_copilot_accounts",
     "delete": "ui_copilot_accounts_delete"},
    {"id": "qoder", "name": "Qoder", "accounts": "ui_qoder_accounts",
     "delete": "ui_qoder_accounts_delete"},
    {"id": "qoderintl", "name": "Qoder 海外版", "accounts": "ui_qoder_accounts",
     "delete": "ui_qoder_accounts_delete", "delete_pid": "qoder",
     "filter": {"region": "global"}, "region": "global"},
    {"id": "antigravity", "name": "Antigravity", "accounts": "ui_antigravity_accounts",
     "delete": "ui_antigravity_accounts_delete"},
    {"id": "dumate", "name": "DuMate", "accounts": "ui_dumate_accounts", "delete": None,
     "unsupported": "复用本机 App 登录态，无多账号 failover，不能删除账号"},
    {"id": "comate", "name": "文心快码 (Comate)", "accounts": "ui_comate_account",
     "delete": "ui_comate_account_delete", "delete_kind": "comate",
     "per_account_delete": False,
     "unsupported": "删除 License 会清掉整个 Comate 登录态（整账号），入口在额度卡「配置」"},
    {"id": "joycode", "name": "JoyCode", "accounts": "ui_joycode_accounts", "delete": None,
     "unsupported": "复用本机 JoyCode 客户端登录态，不能删除账号"},
    {"id": "kiro", "name": "Kiro", "accounts": "ui_kiro_accounts",
     "delete": "ui_kiro_account_delete", "delete_kind": "kiro"},
    {"id": "codearts", "name": "CodeArts", "accounts": "ui_codearts_accounts",
     "delete": "ui_codearts_accounts_delete"},
    {"id": "inkstone", "name": "端砚", "accounts": "ui_inkstone_accounts",
     "delete": "ui_inkstone_accounts_delete"},
    {"id": "traepat", "name": "Trae PAT", "accounts": "ui_traepat_accounts",
     "delete": "ui_traepat_accounts_delete"},
    {"id": "runninghub", "name": "RunningHub", "accounts": "ui_runninghub_accounts",
     "delete": "ui_runninghub_accounts_delete", "delete_kind": "account_id"},
)


def _channels_module():
    from . import channels as _ch

    return _ch


def _route(name: str):
    """按名取 ``web.ui.channels`` 里重新导出的路由函数。"""
    return getattr(_channels_module(), name, None)


def _spec_by_id(pid: object) -> dict[str, object] | None:
    return next((s for s in _CHANNEL_SPECS if s["id"] == pid), None)


def _normalize_account(spec: dict[str, object], acct: object) -> object:
    """把不同通道的账号字段收敛成弹窗能统一渲染的形状。

    - ``id``：统一成 ``id``（runninghub 是 ``account_id``）
    - ``display_name``：``alias`` / ``nickname`` / ``name`` / ``email`` /
      ``display_name`` / ``label`` / ``login`` / ``id`` 的优先链
    - ``token``：无此字段的通道（kiro 的 has_refresh_token 等）按自有字段推导
      ``"ok"|"missing"``
    """
    if not isinstance(acct, dict):
        return acct
    out = dict(acct)
    aid = out.get("id") or out.get("account_id")
    if aid is not None:
        out["id"] = str(aid)
    name = (out.get("alias") or out.get("nickname") or out.get("name")
            or out.get("email") or out.get("display_name") or out.get("label")
            or out.get("login") or out.get("id"))
    out["display_name"] = str(name or out.get("id") or "")
    if out.get("token") is None:
        if "has_refresh_token" in out:
            out["token"] = "ok" if out.get("has_refresh_token") else "missing"
        elif "auto_renew" in out:
            out["token"] = "ok" if out.get("auto_renew") else "missing"
        elif "expires_at" in out:
            out["token"] = "ok" if out.get("expires_at") else "missing"
        elif "source" in out:  # comate license 条目
            out["token"] = "ok" if out.get("source") else "missing"
        elif "banned" in out:
            out["token"] = "missing" if out.get("banned") else "ok"
    return out


def _quota_failures_by_index(items: object) -> dict[int, dict[str, Any]]:
    """从某通道已缓存的 ``quota.items`` 里抽出「哪个序号额度取不到」。

    只认 ``query_failed`` 的条目（benefits 层认的失败标记）——**不**把
    「还没查（loading）/ 缓存没拉过 / 正常条目缺数字」当失败，否则打开弹窗
    就会给一堆正常号错贴红标。返回 ``{序号: {"cred_invalid": bool, "reason": str}}``。

    两处来源：
    - 汇总说明条 ``remaining`` 形如 ``"1/11 个账号取不到额度（#5）"`` →
      解析出所有 ``#N``（trae/codebuddy 同款格式，``N`` 与账号快照 ``index``
      同源，都是 ``failover.display_index`` 算的位次）；
    - 逐账号说明条（trae / codebuddy 都有）label 形如
      ``"Trae #5 · 额度查询失败"`` → 优先级更高，能带上 ``cred_invalid`` 和原因。
    """
    out: dict[int, dict[str, Any]] = {}
    if not isinstance(items, list):
        return out
    for it in items:
        if not isinstance(it, dict) or not it.get("query_failed"):
            continue
        label = str(it.get("label") or "")
        detail_idx = None
        m = re.search(r"#\s*(\d+)\s*·", label)
        if m:
            detail_idx = int(m.group(1))
        if detail_idx is not None:
            entry = {"cred_invalid": bool(it.get("cred_invalid")),
                     "reason": str(it.get("remaining") or "").strip()[:120]}
            out[detail_idx] = entry
            continue
        # 汇总条：括号里带全部失败序号，这里把没逐账号条的也补上
        for num in _FAILED_IDX_RE.findall(str(it.get("remaining") or "")):
            try:
                idx = int(num)
            except (TypeError, ValueError):
                continue
            out.setdefault(idx, {"cred_invalid": False, "reason": ""})
    return out


def _cached_quota_items(pid: str) -> list[dict[str, Any]] | None:
    """读 ``state.benefits`` 里**当前已经缓存好**的该通道 quota.items。

    不触网、不 await 上游：只从 ``BenefitsManager._cache`` 拿现成快照（键是
    ``quota:<pid>`` 或带 ``quota_epoch`` 后缀的 ``quota:<pid>:<epoch>``）。
    没有缓存/未初始化/只有 error 兜底时返回 ``None`` —— 调用方据此跳过
    「额度失败」标注，绝不把「没查过」写成失败。
    """
    try:
        from ...core.state import get_state
        state = get_state()
    except Exception:  # noqa: BLE001 - 单测直连 app 未初始化：没有缓存可读
        return None
    manager = getattr(state, "benefits", None)
    if manager is None:
        return None
    cache = getattr(manager, "_cache", None)
    if not isinstance(cache, dict):
        return None
    key = None
    try:
        providers = manager._providers() if callable(getattr(manager, "_providers", None)) else {}
        p = providers.get(pid) if isinstance(providers, dict) else None
        if p is not None:
            key = manager._quota_key(pid, p)
    except Exception:  # noqa: BLE001 - 拿不到键就退回前缀扫描
        key = None
    candidates: list[tuple[float, Any]] = []
    prefix = f"quota:{pid}"
    for k, entry in cache.items():
        if not isinstance(k, str):
            continue
        if k == key or k == prefix or k.startswith(prefix + ":"):
            if isinstance(entry, tuple) and len(entry) == 2:
                candidates.append(entry)
    if not candidates:
        return None
    # 多个候选（epoch 变更/残留旧键）：取时间戳最新的那一份
    candidates.sort(key=lambda e: float(e[0] or 0), reverse=True)
    data = candidates[0][1]
    if not isinstance(data, dict):
        return None
    if data.get("error") or not isinstance(data.get("items"), list):
        return None
    return data["items"]


def _apply_quota_failures(spec: dict[str, object],
                          accounts: list[Any]) -> list[Any]:
    """把缓存里的额度查询失败（``query_failed``）贴到对应账号上。

    账号管理与额度面板必须说同一件事：面板写「1/11 个账号取不到额度（#5）」
    时，弹窗里那条也绝不能是绿色「正常」。序号按快照自带的 ``index`` 对齐
    ——与 ``failover.display_index`` 同源（codebuddy/trae 的 ``#N`` 就是它）。
    """
    items = _cached_quota_items(str(spec["id"]))
    if items is None:
        return accounts
    failed = _quota_failures_by_index(items)
    if not failed:
        return accounts
    out: list[Any] = []
    for acct in accounts:
        if isinstance(acct, dict):
            idx = acct.get("index")
            try:
                idx_int = int(idx) if idx is not None else None
            except (TypeError, ValueError):
                idx_int = None
            info = failed.get(idx_int) if idx_int is not None else None
            if info is not None:
                acct = dict(acct)
                acct["quota_error"] = info.get("reason") or "额度查询失败"
                if info.get("cred_invalid"):
                    acct["cred_invalid"] = True
        out.append(acct)
    return out


def _capability(spec: dict[str, object]) -> dict[str, object]:
    """该通道的删除能力描述（前端据 ``can_delete`` 决定是否画删除按钮）。"""
    route = spec.get("delete")
    per_account = bool(spec.get("per_account_delete", True))
    has_route = bool(route) and _route(str(route)) is not None
    if has_route and per_account:
        delete_pid = str(spec.get("delete_pid") or spec["id"])
        return {
            "can_delete": True,
            "delete": {
                "pid": delete_pid,
                "kind": str(spec.get("delete_kind") or "id"),
                "id_field": "account_id" if spec.get("delete_kind") == "account_id" else "id",
                "region": spec.get("region"),
            },
            "unsupported_reason": None,
        }
    reason = spec.get("unsupported")
    if not reason and not has_route:
        reason = "该通道未提供账号删除接口"
    return {"can_delete": False, "delete": None, "unsupported_reason": reason}


def _error_message(exc: object) -> str:
    if isinstance(exc, HTTPException):
        detail = exc.detail
        if isinstance(detail, dict):
            err = detail.get("error")
            if isinstance(err, dict) and err.get("message"):
                return str(err["message"])[:200]
        return f"HTTP {exc.status_code}"
    text = str(exc)[:200]
    return text or exc.__class__.__name__


async def _fetch_channel(spec: dict[str, object]) -> dict[str, object]:
    """取一个通道的本地账号列表（复用该通道路由，单通道失败只标自己 error）。"""
    fn = _route(str(spec["accounts"]))
    base: dict[str, object] = {
        "id": spec["id"],
        "name": spec["name"],
        "accounts": [],
        **_capability(spec),
    }
    if fn is None:
        base["error"] = f"账号接口缺失：{spec['accounts']}"
        return base
    try:
        payload = await fn(_LOCAL_REQUEST)
    except Exception as exc:  # noqa: BLE001 - 单通道异常不拖垮整页
        base["error"] = _error_message(exc)
        return base
    accounts = payload.get("accounts") if isinstance(payload, dict) else None
    if not isinstance(accounts, list):
        accounts = []
    flt = spec.get("filter")
    if isinstance(flt, dict):
        accounts = [a for a in accounts
                    if isinstance(a, dict) and all(a.get(k) == v for k, v in flt.items())]
    base["accounts"] = _apply_quota_failures(
        spec, [_normalize_account(spec, a) for a in accounts])
    if isinstance(payload, dict) and payload.get("enabled") is False:
        base["enabled"] = False
    return base


@app.get("/ui/api/accounts")
async def ui_accounts(request: Request):
    """「账号管理」弹窗数据源：按通道列出**全部本地账号**（额度查询失败也列）。

    与 ``/ui/api/benefits`` 的区别：这里完全不碰上游——每个通道只读本地
    凭据索引（``accounts_status`` / ``list_accounts``，纯本地不触网），所以
    额度查询失败、token 缺失、冷却中的账号也全都列得出来，弹窗里就能删。

    状态字段 = 本地快照 + **内存里已缓存的额度结果**（``state.benefits`` 的
    quota 缓存，不触网）：该通道当前有 ``query_failed`` 记录时，对应序号的
    账号会带 ``quota_error``（必要时 ``cred_invalid``）——与额度面板的
    「N/M 个账号取不到额度」一致；没有缓存/没查过则不加任何失败标记。

    回包 ``{"channels": [{"id","name","accounts":[...],"can_delete": bool,
    "delete": {...}|null,"unsupported_reason": str|null,"error": str|null}]}``；
    单个通道失败带 ``error``，其它通道照常返回。
    """
    _ensure_local(request)
    results = await asyncio.gather(*(_fetch_channel(spec) for spec in _CHANNEL_SPECS))
    return {"channels": list(results)}


def _unwrap_accounts(payload: object) -> list[dict[str, Any]] | None:
    """从各通道删除回的包形状里取账号数组。

    形状有三种：``{"accounts": [...]}``、``{"accounts": {"accounts": [...]}}``
    （codebuddy 的 import/delete 回的是 inner status）、以及 ``{"ok": true}``
    （kiro / comate 的 DELETE，没有账号列表）。
    """
    if not isinstance(payload, dict):
        return None
    accounts = payload.get("accounts")
    if isinstance(accounts, dict):
        accounts = accounts.get("accounts")
    if isinstance(accounts, list):
        return [a for a in accounts if isinstance(a, dict)]
    return None


async def _invoke_delete(spec: dict[str, object], aid: str) -> object:
    """按通道的 ``delete_kind`` 调它的删除路由。"""
    fn = _route(str(spec["delete"]))
    if fn is None:
        raise HTTPException(status_code=404,
                            detail={"error": {"message": f"通道 {spec['id']} 不支持删除"}})
    kind = str(spec.get("delete_kind") or "id")
    if kind == "kiro":
        return await fn(aid, _LOCAL_REQUEST)
    if kind == "account_id":
        return await fn(_FakeRequest({"account_id": aid}))
    if kind == "comate":
        return await fn(_FakeRequest({"id": aid}))
    return await fn(_FakeRequest({"id": aid}))


@app.post("/ui/api/accounts/delete")
async def ui_accounts_delete(request: Request):
    """「账号管理」弹窗里删一个账号（按通道分组）。

    请求体 ``{"channel": "<组 id>", "id": "<账号 id>"}``。调**该通道真实的
    删除路由**（凭据 + 索引 + 冷却 + 额度缓存作废全在那边），成功后就地重读
    本通道账号快照，并**重查一次额度**塞进 ``quota``（同 codebuddy delete 的
    约定）：前端据此只重绘这一个面板，不整页 ``refreshAll()``。

    回包 ``{"channel","accounts","quota"|null,"enabled"}``；不支持删除的通道
    返回 400（而不是静默 no-op 假装删掉）。
    """
    _ensure_local(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - body 不是 JSON
        raise HTTPException(status_code=400, detail={"error": {"message": "请求体不是 JSON"}})
    if not isinstance(body, dict):
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "请求体必须是 JSON 对象"}})
    pid = str(body.get("channel") or "").strip()
    aid = body.get("id")
    if not pid or not isinstance(aid, str) or not aid.strip():
        raise HTTPException(status_code=400,
                            detail={"error": {"message": "缺少 channel 或 id"}})
    spec = _spec_by_id(pid)
    if spec is None:
        raise HTTPException(status_code=404,
                            detail={"error": {"message": f"未知通道分组: {pid}"}})
    cap = _capability(spec)
    if not cap["can_delete"]:
        raise HTTPException(
            status_code=400,
            detail={"error": {"message": str(cap.get("unsupported_reason") or "该通道不支持删除账号")}})
    aid = aid.strip()
    try:
        await _invoke_delete(spec, aid)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - 统一成可读 400/500 文案
        raise HTTPException(status_code=500,
                            detail={"error": {"message": f"删除失败：{_error_message(exc)}"}}) from exc

    snapshot = await _fetch_channel(spec)
    if snapshot.get("error"):
        raise HTTPException(status_code=500,
                            detail={"error": {"message": f"账号已删，但重读列表失败：{snapshot['error']}"}})
    # 重查谁的额度用**组 id**（pid），不是删除路由的 pid：intl 组（codebuddyintl /
    # traeintl / qoderintl）在 BENEFITS.providers 里各有自己的条目，前端海外面板
    # 读的是 `id === 'codebuddyintl'` 那条；拿 CN 的 `codebuddy` 条目回来，合并时
    # id 对不上，海外面板不会重绘（得等下一轮轮询）。
    quota = await _provider_quota_after_write(pid, refresh=True)
    return {
        "channel": pid,
        "accounts": snapshot.get("accounts") or [],
        "enabled": snapshot.get("enabled", True),
        "quota": quota or None,
    }
