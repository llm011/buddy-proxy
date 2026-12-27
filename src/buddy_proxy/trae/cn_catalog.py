"""Trae CN 模型目录拉取（``get_detail_param``，2026-10-25 实测）。

与海外（``intl_catalog``）同一个端点、同一套 work 凭证，区别只在网关：
CN 是 ``trae-api-cn.mchost.guru``。返回的 ``config_info_list`` 每条带

- ``config_name``：上游真名（大小写敏感，Doubao-/DeepSeek- 大写前缀）；
- ``display_config.display_name``：客户端面板上的展示名；
- ``display_config.multimodal``：是否读图；
- ``display_config.is_invisible_to_user``：True = 客户端不展示（内部/下架件）；
- ``display_contact_config.consumption_rate.data.rate``：**客户端「模型倍率」
  面板显示的就是这个值**（实测 kimi-k3 1.83 / minimax-m3.1-flash 0.09 /
  qwen3.8-max 1.5，与面板截图逐条吻合）。活动折扣另在 ``activity_discount``
  里，``consumption_rate`` 是**当前实付**倍率（如 Doubao-Seed-2.1-Pro 限时
  1 折时 0.08、活动到期后回到 0.8）；
- ``context_window_tokens.dev``：上下文窗口。

过滤口径与海外一致：``custom_model*``（用户自定义占位）与
``summary`` / ``fast_apply`` / ``title_generation`` / ``input_optimization``
（IDE 内部 function）不是对话模型，一律丢弃；``config_switch`` 为 False 的
视为已下架；``is_invisible_to_user`` 为 True 的不进目录（曾经手 probe 收录过
的 glm-5.1 / kimi-k2.7-code 现在就藏在这个标记后）；``display_config`` 带
``is_custom_model`` / ``builder`` 的是用户自建模型，同样不收。这条判据只有
两个字段撑着（2026-10-25 实测：这类条目 ``config_name`` 不带前缀、
``is_invisible_to_user`` 是 None 而非 True，除此之外与正常条目没有区别）——
上游形状一变，用户自建模型就会重新漏进 ``/v1/models`` 并被拿去探测，届时
要在 ``display_config`` 里重新找新的标记字段。

**目录 ≠ 可调**：``kimi-k3.1-pro`` 在目录里可见，但本机两个 CN 账号实测都回
``code:1005``（``extra.plan=1``，会员档位不足），所以拉取侧只负责「发现 +
抄倍率」，可用性仍由 provider 的真请求探测裁决。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .config import BASE_URL_CN
from .credentials import _work_headers

log = logging.getLogger(__name__)

_FETCH_TIMEOUT_S = 30

#: 非对话模型（IDE 内部 function），与 intl_catalog 同名同口径。
_INTERNAL_CONFIG_NAMES = frozenset({
    "summary", "fast_apply", "fast_apply_new", "title_generation",
    "input_optimization",
})


def _as_obj(value: Any) -> dict[str, Any]:
    """``display_*_config`` 有时是 JSON 字符串、有时已是对象（实测两种都出现）。"""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _rate_of(entry: dict[str, Any]) -> float | None:
    """取当前实付倍率；缺字段/形状变化返回 None（不猜）。"""
    contact = _as_obj(entry.get("display_contact_config"))
    rate = ((contact.get("consumption_rate") or {}).get("data") or {}).get("rate")
    try:
        return float(rate)
    except (TypeError, ValueError):
        return None


def fetch_cn_catalog(cred: dict[str, Any]) -> list[dict[str, Any]]:
    """用单个 CN 账号的 work 凭证拉候选目录。

    返回 ``[{"name", "display_name", "rate", "context_window", "multimodal"}]``
    （只含对用户可见的对话模型，顺序随上游）。失败抛 ``RuntimeError``——
    调用方（``provider.refresh_models``）逐账号容错，单账号失败只收缩并集。
    """
    region = str(cred.get("region") or "cn").strip().lower()
    if region == "global":
        raise RuntimeError("fetch_cn_catalog 只拉 CN 目录，海外走 intl_catalog")
    headers = {**_work_headers(cred), "Accept": "application/json"}
    body = json.dumps({
        # function 取值不影响目录内容（与 intl_catalog 同款实测结论）。
        "function": "chat_v3",
        "need_prompt": False,
        "poly_prompt": False,
    }).encode("utf-8")
    request = urllib.request.Request(
        f"{BASE_URL_CN}/api/ide/v1/get_detail_param",
        data=body, headers=headers, method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=_FETCH_TIMEOUT_S) as response:
            raw = json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        try:
            exc.read()
        except Exception:  # noqa: BLE001 - 排空响应体即可
            pass
        raise RuntimeError(f"CN 模型目录 HTTP {exc.code}") from None
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        reason = getattr(exc, "reason", exc)
        raise RuntimeError(f"CN 模型目录网络错误：{reason}") from None

    entries: list[dict[str, Any]] = []
    for entry in raw.get("config_info_list") or []:
        if not isinstance(entry, dict):
            continue
        name = entry.get("config_name")
        if not isinstance(name, str) or not name:
            continue
        if name.startswith("custom_model") or name in _INTERNAL_CONFIG_NAMES:
            continue
        if entry.get("config_switch") is False:
            continue
        if entry.get("is_invisible_to_user") is True:
            continue
        display = _as_obj(entry.get("display_config"))
        # 用户自己在 IDE 里加的自定义模型（实测：BC-GLM-5.3-Flash /
        # BC-Kimi-K3 / gpt-5.5 …）：``config_name`` 不带 custom_model 前缀、
        # ``is_invisible_to_user`` 是 None 而不是 True，只能靠 display_config
        # 里的 ``is_custom_model`` / ``builder`` 认出来。这类名字是**别人
        # 账号的私有配置**，既不该发布进 /v1/models，也不该拿去探测。
        if display.get("is_custom_model") or display.get("builder"):
            continue
        ctx = entry.get("context_window_tokens")
        dev_ctx = ctx.get("dev") if isinstance(ctx, dict) else None
        max_ctx = ctx.get("max") if isinstance(ctx, dict) else None
        entries.append({
            "name": name,
            # 对外 id 统一小写（与 MODEL_IDS / model_order 口径一致）；上游
            # 原样名仍按原大小写发给网关（见 config.MODEL_MAP 的映射约定）
            "id": name.lower(),
            "display_name": display.get("display_name") or name,
            "rate": _rate_of(entry),
            # context_window 保持 dev（默认档窗口）；max_window 是 Max 档窗口，
            # max_mode 标该模型支不支持 Max。三者由 max_mode.effective_window
            # 合成最终对外声明的窗口（见 max_mode.py 模块 docstring）。
            "context_window": dev_ctx if isinstance(dev_ctx, int) else None,
            "max_window": max_ctx if isinstance(max_ctx, int) else None,
            "max_mode": bool(display.get("max_mode")),
            "multimodal": bool(display.get("multimodal")),
        })
    if not entries:
        # 正常至少 20+ 条；空表大概率是响应形状变了，按失败处理保住旧快照。
        raise RuntimeError("CN 模型目录为空（上游响应形状可能已变化）")
    return entries


# ───────────────────────── 客户端 state.vscdb 模型表（2026-12-27 新增） ─────────────────────────
#
# 背景：``get_detail_param``（上面这个端点）只下发旧一代/免费模型目录，**不含**
# v5/generate 新上架的会员模型（kimi-k3.2-flash / minimax-m4-highspeed /
# deepseek-v4.1-flash-1214 / doubao-seed-2.2-turbo 等）。官方客户端把这些模型
# 画在本地 state.vscdb 的 ``<uid>_AI.agent.model.model_list_map`` 键里（每次
# 客户端拉完目录会写回）。这里只读该 SQLite 文件（不打上游），把 chat_v3 /
# solo_agent 分组转成与 ``fetch_cn_catalog`` 同形的条目。
#
# 找不到客户端/库文件（如部署在无 Trae 客户端的机器上）时返回空列表——调用方
# 按「没有额外候选」处理，不报错。
_STATE_DB_KEY_SUFFIX = "_AI.agent.model.model_list_map"
#: v5 目录分组（按优先级；solo_agent 是 Agent 面板——v5/generate 实际发的
#: ``agent_type`` 是 solo_agent_lite / solo_agent_remote（都是它的降级/变体，
#: 本机目录里被列在 solo_agent 组下），chat_v3 是普通对话面板。
#:
#: ⚠ 顺序必须是 solo_agent 在前（2026-12-27 实测）：同一模型两个分组的
#: ``context_window_tokens.dev`` 不一样——kimi-k3.2-flash 在 chat_v3 是 200k、
#: 在 solo_agent 是 350k。去重是「先到先得」，反过来（chat_v3 优先）会把
#: dev 档声明成 200k，而 v5 实际按 solo_agent 体系的 350k 放行 → 声明与
#: 实际窗口不一致（见 max_mode.py 的强耦合不变量）。
_V5_MODEL_GROUPS = ("solo_agent", "chat_v3")


def _state_db_candidates() -> list[Path]:
    """本机 Trae CN 客户端 state.vscdb 的候选路径（按 OS 惯例）。"""
    import sys as _sys

    home = Path.home()
    cands: list[Path] = []
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        if appdata:
            cands.append(Path(appdata) / "Trae CN" / "User" / "globalStorage" / "state.vscdb")
    elif _sys.platform == "darwin":
        cands.append(home / "Library" / "Application Support" / "Trae CN"
                     / "User" / "globalStorage" / "state.vscdb")
    else:
        cands.append(home / ".config" / "Trae CN" / "User" / "globalStorage"
                     / "state.vscdb")
    return cands


def _model_entry_from_map(item: dict[str, Any]) -> dict[str, Any] | None:
    """把 model_list_map 的一条模型记录转成目录条目（同 fetch_cn_catalog 形状）。"""
    name = str(item.get("name") or "").strip()
    if not name:
        return None
    feats = item.get("features") if isinstance(item.get("features"), dict) else {}
    rate_doc = feats.get("consumption_rate") if isinstance(feats.get("consumption_rate"), dict) else {}
    rate_raw = (rate_doc.get("data") or {}).get("rate")
    try:
        rate = float(rate_raw) if rate_raw is not None else None
    except (TypeError, ValueError):
        rate = None
    ctx = item.get("context_window_tokens") if isinstance(item.get("context_window_tokens"), dict) else {}
    dev_ctx = ctx.get("dev")
    max_ctx = ctx.get("max")
    if not isinstance(dev_ctx, int):
        cws = item.get("context_window_size")
        if isinstance(cws, dict):
            dev_ctx = cws.get("default")
            max_arr = cws.get("max")
            if isinstance(max_arr, list) and max_arr and isinstance(max_arr[0], int):
                max_ctx = max_ctx if isinstance(max_ctx, int) else max_arr[0]
    return {
        "name": name,
        "id": name.lower(),
        "display_name": str(item.get("display_name") or name),
        "rate": rate,
        "context_window": dev_ctx if isinstance(dev_ctx, int) else None,
        "max_window": max_ctx if isinstance(max_ctx, int) else None,
        # 注意：fetch_cn_catalog 的同名字段从 ``display_config.max_mode`` 取，
        # 但实测 model_list_map 的 max_mode 在**条目顶层**、display_config 恒为
        # null——这里必须读顶层（读 display_config 会永远拿到 False）。
        "max_mode": bool(item.get("max_mode")),
        "multimodal": bool(item.get("multimodal")),
    }


def read_local_model_map(uid: str | None = None) -> list[dict[str, Any]]:
    """从本机 Trae CN 客户端的 state.vscdb 读 v5 对话模型表（只读，尽力而为）。

    返回与 :func:`fetch_cn_catalog` 同形的条目列表；无客户端 / 无库 / 解析失败
    返回 ``[]``（调用方把它当「无额外候选」，不影响主目录）。

    同一个 uid 在 ``ItemTable`` 里通常有两行互补的 ``model_list_map``
    （``<uid>:...`` 与 ``<uid>_...``，条目数不同、solo_agent 组内容也不完全
    重叠），这里**把同 uid 的候选行按组并集**，不再按条目数挑最大一行（挑一行
    会在实测里丢掉只存在于短行的 kimi-k3.2-flash）。

    ⚠ 前提：**只在装了 Trae CN 客户端的机器上有效**（读其
    ``~/Library/Application Support/Trae CN/User/globalStorage/state.vscdb`` 等）。
    部署到没有客户端的机器上这一步为空，新模型只剩 ``config.MODEL_IDS`` 静态底表
    兜底；``provider_catalog.refresh_models`` 已按「失败返回 []、不影响主流程」处理。
    """
    db_path: Path | None = None
    for cand in _state_db_candidates():
        if cand.is_file():
            db_path = cand
            break
    if db_path is None:
        return []
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        rows = con.execute(
            "select key, value from ItemTable where key like ?",
            ("%" + _STATE_DB_KEY_SUFFIX,),
        ).fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        con.close()
    if not rows:
        return []
    # 同一个 uid 在 ItemTable 里往往有两行（``<uid>:AI.agent...`` 与
    # ``<uid>_AI.agent...``），内容互补而不是包含（2026-12-27 实测：
    # ``<uid>`` 后缀那行的 solo_agent 24 条不含 kimi-k3.2-flash、总数 135；
    # ``<uid>_`` 那行 solo_agent 25 条含 k3.2、总数 71）。旧实现按「list 条目
    # 总数最大」只挑一行，于是挑中了 135 那行 → k3.2 丢失（/v1/models ctx
    # 为 None、守卫无窗口）。**改成把所有候选行按组并集**：先 solo_agent 组
    # （去重按 id，先到先得），再 chat_v3 兜底。
    #
    # uid 预过滤仍然是「优先同 uid」语义：先按 uid 挑；一行都没匹配则退回全量行。
    uid_s = str(uid or "").strip()
    parsed: list[tuple[str, dict[str, Any]]] = []
    for key, value in rows:
        text = value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            continue
        if isinstance(data, dict):
            parsed.append((str(key), data))
    if not parsed:
        return []
    if uid_s:
        # 同 uid 的行有两种 key 前缀：``<uid>_AI...`` 与 ``<uid>:AI...``（2026-12-27
        # 实测两行并存、内容互补），两种都必须算「同 uid」，只认 ``_`` 会把长行
        # 整行滤掉（k3.2 就只在短行里）。
        prefixes = (uid_s + "_", uid_s + ":")
        same_uid = [(k, d) for k, d in parsed if k.startswith(prefixes)]
        if same_uid:
            parsed = same_uid
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    # 外层组、内层行的顺序依赖：先扫完全部行的 solo_agent，再扫 chat_v3——
    # 这样某行的 chat_v3 条目不会抢在另一行 solo_agent 的同 id 条目前面（v5
    # 实际走 solo_agent 体系）。反过来（外层行、内层组）就会出现「长行的
    # chat_v3 先到」的老毛病，别调换。
    for g in _V5_MODEL_GROUPS:
        for _key, data in parsed:
            for item in data.get(g) or []:
                if not isinstance(item, dict):
                    continue
                e = _model_entry_from_map(item)
                if e is None or e["id"] in seen:
                    continue
                seen.add(e["id"])
                entries.append(e)
    return entries
