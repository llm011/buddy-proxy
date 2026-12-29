"""管理 UI：模型目录、停用/限时/顺序管理与一键测试。

模型 helpers 与相关接口同一文件——helper 的注释（裸名口径、resolve_model
映射坑）就是这些接口的实现说明，拆开反而要来回跳。
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from fastapi import HTTPException, Request

from buddy_proxy.core import cooldown as cooldown_mod
from buddy_proxy.core import model_defaults as defaults_mod
from buddy_proxy.core import model_snapshot as snapshot_mod
from buddy_proxy.core import settings as settings_mod
from buddy_proxy.core.state import app, get_state
from buddy_proxy.core.send_trace import request_scope
from buddy_proxy.web.model_list import load_models_from_local_config
from buddy_proxy.codebuddy_provider import forward_chat
from buddy_proxy.codebuddy_provider.forward import _default_codebuddy, _resolve_auto, _resolved_model_id
from buddy_proxy.codebuddy_provider.health import account_health as codebuddy_account_health
from buddy_proxy.codebuddy_provider.provider import _channel_block_remaining

from .common import TEST_MAX_TOKENS, TEST_PROMPT, TEST_TIMEOUT_S, _ensure_local, _err_text, _ms


# ---------------------------------------------------------------------------
# 模型分组（provider -> models）
# ---------------------------------------------------------------------------

def _codebuddy_models() -> list[dict[str, Any]]:
    models = []
    for m in load_models_from_local_config():
        if m.get("provider") not in (None, "codebuddy"):
            continue  # 其它 provider 专属条目（如 traepat）由各自分组展示
        models.append({
            "id": m.get("id"),
            "name": m.get("name") or m.get("id"),
            "vendor": m.get("vendor"),
            "credits": m.get("credits"),
            "tags": m.get("tags", []),
            "context_window": m.get("max_input"),
            "reasoning": bool(m.get("reasoning")),
        })
    return models


def _provider_models(provider: Any) -> list[dict[str, Any]]:
    # per-account 模型支持画像（qoder 特有，鸭子类型取；未实现 = 全账号支持）
    support_fn = getattr(provider, "model_support_map", None)
    support_map = support_fn() if callable(support_fn) else {}
    prefix = f"{provider.id}/"
    models = []
    for m in provider.models():
        # 与 /ui/api/models/refresh 的容错口径一致：dict 取 id，纯字符串当模型名，
        # 其它形状跳过（provider.models() 契约是 dict，但脏条目不该打挂模型页）。
        raw_id = _model_id_of(m)
        if not raw_id:
            continue
        mid = raw_id
        if mid.startswith(prefix):
            mid = mid[len(prefix):]
        if not isinstance(m, dict):
            m = {"id": raw_id}  # 纯字符串条目：下面统一按 dict 取字段
        # ``credits`` 是模型页那个 tag 位：raccoon 用它显示积分倍率
        # （x0 = 限免）。其它通道的 credits 语义也是「计价倍率」，
        # 口径一致，不需要为它单开字段。
        #
        # 取值规则（不能写成 ``or`` 链——0.0 会被链吞掉，见下）：
        # 1. 数字原样保留：qwenpc 的 ``price_factor: 0`` 是真实免费
        #    （会员限免），``or`` 链会把 0.0 换成 multiplier 标签，
        #    界面显示「倍率未知」，恰好丢掉最重要的「免费」（#396）。
        #    bool 一律不当数字。
        # 2. 非空字符串直通：trae 的 models() 给的就是 ``"x0.08"`` 这种
        #    展示串（``MODEL_CREDITS`` / ``DISCOVERED_CREDITS`` 同口径）。
        #    #396 把判断收紧成「仅数字」时把它们一起丢掉了——模型页
        #    trae 全组倍率变 None，用户以为「重新拉取把倍率覆盖没了」，
        #    其实是展示层回归（重新拉取本身没丢数据）。
        # 3. 都不是才退 ``multiplier``（raccoon 的字段）。
        _c = m.get("credits")
        if isinstance(_c, bool):
            _c = None
        _credits = (_c if isinstance(_c, (int, float))
                    else (_c if isinstance(_c, str) and _c.strip()
                          else _multiplier_label(m)))
        models.append({
            "id": m.get("id"),
            "name": m.get("description") or m.get("name") or m.get("id"),
            # 类型（image / video）与原始 description 必须透传：模型页靠它区分
            # 生图/生视频模型，媒体页（media.js）汇总全通道媒体模型也靠它发现
            # codex gpt-image-*、antigravity gemini-*-image、loomy、runninghub。
            # 之前这里漏了 type，导致 /ui/api/models 里所有模型 type 恒为 null。
            "type": m.get("type"),
            "description": m.get("description") or m.get("name"),
            "vendor": provider.id,
            "credits": _credits,
            "tier": m.get("tier"),
            "tags": m.get("tags", []),
            "context_window": m.get("context_window") or m.get("max_input"),
            "reasoning": bool(m.get("reasoning")),
            # 仅受账号限制的模型带 {"limited": true, "accounts": [...]}；无限制不带
            "support": support_map.get(mid),
            # 扣哪个额度包（目前只有 traepat 的 GPT 系带）。没有这个键 = 该模型
            # 不计入任何包，模型页就不显示包名——「不显示」本身就是信息，
            # 不要为了列对齐补一个「无」。
            "quota_pack": m.get("quota_pack"),
            # 实测费率倍数（以 deepseek-v4.1-flash = 1.0 为基准）。0 = 不扣余额；
            # null = 走日包（余额维度不扣，花的是包里的点）。两者都是 "不花余额"，
            # 但语义不同——UI 上别合并成一个「免费」。
            "credit_rate": m.get("credit_rate"),
        })
    return models


def _multiplier_label(m: dict[str, Any]) -> str | None:
    """积分倍率 → 模型页 tag 文案（``x0`` 显式标「限免」）。

    raccoon 这类「按倍率扣积分」的通道把倍率放在 ``multiplier`` 字段里。
    模型页的 tag 位（``credits``）本来就是放计价倍率的，直接复用——用户要
    一眼看出「哪些模型是限免的」，写在别处反而要来回对。
    """
    mult = m.get("multiplier")
    if not isinstance(mult, (int, float)) or isinstance(mult, bool):
        return None
    if float(mult) == 0:
        return "x0 限免"
    return f"x{mult:g}"


def _model_groups(state: Any, *, include_hidden: bool = False) -> list[dict[str, Any]]:
    """构建模型分组；默认摘除用户隐藏项，校验/恢复场景可取完整目录。

    ``hidden_models`` 只管曝光，不改变 provider 自己的路由目录：隐藏后直接点名
    仍可调用。provider 内置的旧模型过滤（如 Qoder ``HIDDEN_KEYS``）发生在
    ``provider.models()`` 内，比这里更早，刷新后也不会被重新展示。
    """
    groups: list[dict[str, Any]] = []

    # 默认 CodeBuddy 通道（模型来自 models_config.json）。登录态必须读多账号
    # store：legacy session 只在进程启动时加载，后续在管理页登录/导入的账号
    # 不会同步进去，读它会把正常账号误报成「未登录」。mock 模式不依赖凭据。
    cb_health = ({"authenticated": True, "token_valid": True}
                 if state.mock_dir is not None else codebuddy_account_health("cn"))
    groups.append({
        "id": "codebuddy",
        "name": "CodeBuddy（默认通道）",
        "enabled": True,
        "health": cb_health,
        "refreshable": False,
        "models": _codebuddy_models(),
    })

    for pid, p in getattr(state, "providers", {}).items():
        try:
            health = p.health()
        except Exception:
            health = {}
        groups.append({
            "id": pid,
            "name": p.name,
            "enabled": True,
            "health": health,
            "refreshable": callable(getattr(p, "refresh_models", None)),
            "models": _provider_models(p),
        })
    # zcode / zcode-start 是同一家产品的两档套餐，组排一起好对照——providers
    # 默认按通道注册顺序排，zcode-start 落在队尾、和 zcode 中间隔着别家（与
    # 额度页 benefits.js 的同款处理一致，用户 2026-10-06 需求）。
    zc_idx = next((i for i, g in enumerate(groups) if g["id"] == "zcode"), -1)
    if zc_idx >= 0:
        zcs = next((g for g in groups if g["id"] == "zcode-start"), None)
        if zcs is not None and groups.index(zcs) > zc_idx + 1:
            groups.remove(zcs)
            groups.insert(zc_idx + 1, zcs)

    # 同族通道相邻（用户 2026-10-12）：codebuddy → codebuddyintl、trae →
    # traeintl → traepat、qoder → qoderintl，其余组相对顺序保持不变。
    # 用稳定排序把同族挪到族首之后，等价于「整块平移」：各族内部的既有
    # 次序不动，不在族内的组互不搅动。
    FAMILY_HEADS = ["codebuddy", "agy-safe", "trae", "qoder"]
    FAMILIES = {h: ([h] if h == "agy-safe" else [h, f"{h}intl"]) + (["traepat"] if h == "trae" else [])
                for h in FAMILY_HEADS}
    present = {g["id"] for g in groups}
    original_order = [g["id"] for g in groups]

    def _rank(gid: str) -> int:
        for r, fam in enumerate(FAMILIES.values()):
            ids = [x for x in fam if x in present]
            if gid in ids:
                return r * 1000 + ids.index(gid)
        return 500_000 + original_order.index(gid)  # 族外保持原序
    groups.sort(key=lambda g: _rank(g["id"]))

    if not include_hidden:
        hidden = getattr(state, "hidden_models", set()) or set()
        for group in groups:
            gid = group["id"]
            group["models"] = [
                m for m in group["models"]
                if settings_mod.model_key(gid, _bare_model_id(m.get("id") or "", gid))
                not in hidden
            ]
    return groups


def _bare_model_id(model_id: str, provider_id: str) -> str:
    """去掉通道前缀，返回**转发链路上真正使用的**模型名。

    模型列表里的 ``m["id"]`` 带通道前缀（``qoder/qfmodel``），而 ``forward_chat``
    解析 ``provider/model`` 后会把前缀剥掉再转发，``_reject_if_disabled`` 拿到的
    也是裸名。所有「停用/限时窗口」的键都必须按裸名生成，否则永远命中不了。
    """
    prefix = f"{provider_id}/"
    return model_id[len(prefix):] if provider_id and model_id.startswith(prefix) else model_id


def _find_model(provider_id: str, model_id: str, state: Any) -> dict[str, Any] | None:
    """在通道的模型列表里找 ``model_id``，返回条目（找不到返回 None）。

    与 :func:`_normalize_model_ref` 共用同一套「id / 裸名」两种口径的匹配，
    避免两处判断漂移。
    """
    for group in _model_groups(state):
        if group["id"] != provider_id:
            continue
        for m in group["models"]:
            if m["id"] == model_id or _bare_model_id(m["id"], provider_id) == model_id:
                return m
    return None


def _validate_model(provider_id: str, model_id: str, state: Any) -> None:
    """校验 (provider, model) 组合真实可用，否则 400。

    接受两种口径：通道列表里的**带前缀 id**（``qoder/qfmodel``，管理页回传的
    形态）与**裸模型名**（``qfmodel``，客户端实际发给代理的形态）。
    """
    for group in _model_groups(state):
        if group["id"] == provider_id:
            if _find_model(provider_id, model_id, state) is not None:
                return
            raise HTTPException(
                status_code=400,
                detail={"error": {"message": f"模型 {model_id} 不在 {provider_id} 通道的模型列表中"}},
            )
    raise HTTPException(
        status_code=400,
        detail={"error": {"message": f"未知 provider: {provider_id}（未启用或不存在）"}},
    )


def _model_exists_anywhere(model_id: str, state: Any) -> bool:
    """裸模型名能否匹配任一已启用通道。"""
    return any(
        any(m["id"] == model_id for m in group["models"])
        for group in _model_groups(state)
    )


def _normalize_model_ref(provider: str, model: str, state: Any) -> tuple[str, str]:
    """把管理页回传的模型引用归一成 ``(provider, 裸模型名)``。

    管理页的模型列表里 ``m["id"]`` 带通道前缀（``qoder/qfmodel``），前端会按
    ``provider=<通道id>`` + ``model=<带前缀id>`` 一起回传。若直接拼键就得到
    ``qoder/qoder/qfmodel``，而转发侧一律用剥前缀后的裸名（``qoder/qfmodel``）
    ——两边永远对不上，停用形同虚设。这里统一剥成裸名，保持与转发链路一致。

    裸模型名（如 ``glm-4.7``）不受影响；``provider`` 为空时按原样返回，由调用方
    补默认通道。
    """
    bare = (model or "").strip()
    pid = (provider or "").strip()
    if pid and bare.startswith(f"{pid}/"):
        bare = _bare_model_id(bare, pid)
    # 别名（显示名/大小写变体）归一成通道的规范 id，与转发链路同一口径
    if pid:
        for p in (getattr(state, "providers", {}) or {}).values():
            if getattr(p, "id", None) != pid:
                continue
            resolve = getattr(p, "resolve_model", None)
            if callable(resolve):
                try:
                    resolved = resolve(bare)
                    if isinstance(resolved, str) and resolved:
                        return pid, resolved
                except Exception:  # noqa: BLE001 - 归一失败按原名落键
                    pass
            break
    return pid, bare


def _canonical_order_target(provider: str, model: str, state: Any) -> str:
    """把一个候选目标校验并归一成 ``provider/裸模型名``（model_order 目标口径）。

    ``provider`` 留空时用 :func:`_owner_provider` 找归属通道，**但那只用来校验**：
    调用方若用它拼 ``model_order`` 的键，务必自己剥掉前缀存裸名（键的口径见
    :func:`ui_model_order`）。

    **必须按「对外发布的 id」校验，而不是 ``_normalize_model_ref`` 的结果**：后者会把
    名字再过一遍通道的 ``resolve_model``，那是**转发期**的映射（qoder 把对外名
    ``glm-5.3`` 归一成上游内部 key ``gmodel``），拿它去比对通道目录必然失败——
    目录里发布的是 ``glm-5.3``。用 ``_normalize_model_ref`` 校验会让「选择器给出的、
    ``/v1/models`` 也确认存在的」目标被 400 拒掉。

    转发侧会自己对裸名做同样的归一，所以这里存对外名是安全的、也是可读的。
    """
    if not (provider or "").strip():
        provider, model = _split_known_prefix(model)
    if not provider:
        provider = _owner_provider(model, state)
    pid = provider.strip()
    bare = _bare_model_id(model, pid)
    _validate_model(pid, bare, state)
    return settings_mod.model_key(pid, bare)


def _split_known_prefix(model: str) -> tuple[str, str]:
    """把 ``<已知通道>/<名>`` 拆成 ``(通道, 名)``；不是这个形态就返回 ``("", 原串)``。

    为什么要拆：老配置里的键是 ``zcode/glm-5.3``，顺序页照着配置原样展示，用户
    点点改改再保存时提交回来的就是那个带前缀的串。不拆的话 ``_owner_provider``
    会去目录里找一个**名字真叫** ``zcode/glm-5.3`` 的模型，必然 400。

    **只认 :data:`settings.KNOWN_PROVIDER_IDS` 里的通道名**：``provider/model``
    本身也是合法的普通模型 id（``openrouter/gpt-5``），见不得斜杠就拆会把它们
    拆坏。别名 ``workbuddy`` 借 :func:`settings.model_key` 一并归一。
    """
    head, sep, tail = (model or "").strip().partition("/")
    if sep and tail.strip():
        pid, _, bare = settings_mod.model_key(head, tail).partition("/")
        if pid in settings_mod.KNOWN_PROVIDER_IDS:
            return pid, bare
    return "", (model or "").strip()


def _owner_provider(model: str, state: Any) -> str:
    """模型名没带通道时，找出**哪个通道认识它**（用于校验/拼 ``target``）。

    只用于「校验这个模型名是真实存在的」，**不参与 ``model_order`` 的落键**——
    键一律是裸名（`fake-model`），运行时对所有发布它的通道生效。挑第一个认识的
    通道即可：与转发侧 ``_resolve_auto`` 的「精确匹配轮」顺序一致，于是
    「能保存的」正好是「能路由到的」。
    """
    for group in _model_groups(state):
        gid = group.get("id") or ""
        if not gid:
            continue
        for item in group.get("models") or []:
            if not isinstance(item, dict):
                continue
            if _bare_model_id(item.get("id") or "", gid) == model:
                return gid
    raise HTTPException(
        status_code=400,
        detail={"error": {"message": f"没有通道发布名为 {model} 的模型"}})


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

def _model_defaults_view(state, provider, row):
    channel = _default_codebuddy if provider == "codebuddy" else state.providers.get(provider)
    bare = _bare_model_id(row["id"], provider)
    canonical_id = getattr(channel, "defaults_model_id", None)
    canonical = canonical_id(bare) if callable(canonical_id) else bare
    key = settings_mod.model_key(provider, canonical)
    effort_fn = getattr(channel, "effort_defaults", None)
    window_fn = getattr(channel, "window_defaults", None)
    effort = effort_fn(canonical) if callable(effort_fn) else defaults_mod.Effort()
    windows, inherited_window = window_fn(canonical) if callable(window_fn) else ((), None)
    return key, {
        "configured": defaults_mod.configured(state, provider, canonical),
        "effort": {"options": effort.levels, "inherited": effort.inherited,
                   "protocols": effort.protocols if effort.levels else (),
                   "reason": None if effort.levels else "未确认该通道对此模型支持可调思考档位。"},
        "window": {"options": windows, "inherited": inherited_window or row.get("context_window"),
                   "effect": "upstream" if provider == "doubaowork" else "local",
                   "reason": None if windows else "未确认可切换的窗口档位；不改上游窗口或输出上限。"},
    }


@app.get("/ui/api/model-defaults")
async def ui_get_model_defaults(request: Request, provider: str, model: str):
    _ensure_local(request)
    state = get_state()
    row = _find_model(provider, model, state)
    if row is None:
        raise HTTPException(404, detail="模型不在当前通道目录中")
    return _model_defaults_view(state, provider, row)[1]


@app.post("/ui/api/model-defaults")
async def ui_save_model_defaults(request: Request):
    _ensure_local(request)
    state = get_state()
    try:
        body = await request.json()
    except ValueError:
        body = None
    if (not isinstance(body, dict) or not isinstance(body.get("provider"), str)
            or not isinstance(body.get("model"), str) or not ({"effort", "window"} & body.keys())):
        raise HTTPException(400, detail="请提供通道、模型和要修改的档位")
    provider, model = body["provider"], body["model"]
    row = _find_model(provider, model, state)
    if row is None:
        raise HTTPException(404, detail="模型不在当前通道目录中")
    key, view = _model_defaults_view(state, provider, row)
    values = dict(view["configured"])
    for field, kind in (("effort", str), ("window", int)):
        if field not in body:
            continue
        value = body[field]
        if value is None:
            values.pop(field, None)
        elif type(value) is kind and value in view[field]["options"]:
            values[field] = value
        else:
            raise HTTPException(400, detail=f"该模型不支持所选档位：{field}")
    updated = dict(getattr(state, "model_defaults", None) or {})
    if values:
        updated[key] = values
    else:
        updated.pop(key, None)
    settings_mod.save_settings({defaults_mod.SETTING_KEY: updated})
    state.model_defaults = updated
    return {**view, "configured": values}


@app.get("/ui/api/models")
async def ui_models(request: Request):
    _ensure_local(request)
    state = get_state()
    groups = _model_groups(state)
    all_groups = _model_groups(state, include_hidden=True)

    # 已隐藏列表独立下发，供模型页顶部的恢复弹窗使用。即便模型后来被上游下架，
    # settings 里的键也保留最小条目，用户仍能清掉这条本地配置。
    hidden_keys = getattr(state, "hidden_models", set()) or set()
    hidden_items: list[dict[str, Any]] = []
    all_by_key: dict[str, dict[str, Any]] = {}
    for raw_group in all_groups:
        gid = raw_group["id"]
        for raw_model in raw_group["models"]:
            bare = _bare_model_id(raw_model.get("id") or "", gid)
            all_by_key[settings_mod.model_key(gid, bare)] = {
                "provider": gid,
                "model": bare,
                "name": raw_model.get("name") or bare,
            }
    for key in sorted(hidden_keys):
        if not isinstance(key, str) or "/" not in key:
            continue
        pid, bare = key.split("/", 1)
        hidden_items.append(all_by_key.get(key) or {
            "provider": pid, "model": bare, "name": bare, "missing": True,
        })

    # 附加每个 (provider, model) 的请求统计
    metrics = getattr(state, "metrics", None)
    stat_map: dict[tuple[str, str], dict[str, Any]] = {}
    if metrics is not None:
        for m in metrics.snapshot(days=14)["models"]:
            stat_map[(m["provider"], m["model"])] = m

    default_model = getattr(state, "default_model", None) or ""
    disabled = getattr(state, "disabled_models", set()) or set()
    schedules = getattr(state, "model_schedules", {}) or {}
    order = getattr(state, "model_order", None) or {}
    for group in groups:
        # 整通道停用标记（模型页 provider 开关）：前端整组置灰、顺序页对应模型
        # 置灰、转发侧 403——数据照返回，开关还能再打开
        group["disabled"] = group["id"] in (
            getattr(state, "disabled_providers", set()) or set())
        for m in group["models"]:
            # 指标也用**裸名**查：埋点记的 model_id 来自转发链路，是剥了通道前缀的
            # 裸名（qoder 目录里的 id 是 `qoder/deepseek-v4.1-flash`，记的是
            # `deepseek-v4.1-flash`）。用带前缀的 m["id"] 查会让这一列的计数几乎
            # 恒为 0——用户反馈「14d 请求数字一直很小」就是这个（实测 qoder 的
            # deepseek-v4.1-flash 真实 2234 次，表里显示 1）。
            bare = _bare_model_id(m["id"], group["id"])
            st = stat_map.get((group["id"], bare)) or {}
            m["stats"] = {
                "count": st.get("count", 0),
                "errors": st.get("errors", 0),
                "avg_ms": st.get("avg_ms", 0),
                # 「平均耗时」列显示的是**近三次实测**（用户 2026-10-25 要求）：
                # 14 天均值在模型换代/上游调参后与当下体感差太远。recent_ms 是
                # 明细（新→旧），前端 tooltip 逐条列出；样本不足三次就只有几条
                "recent_avg_ms": st.get("recent_avg_ms"),
                "recent_count": st.get("recent_count", 0),
                "recent_ms": st.get("recent_ms") or [],
                "last_ts": st.get("last_ts", 0),
            }
            # 键必须用**剥前缀后的裸名**构造：通道目录里 m["id"] 带前缀
            # （qoder/qoder/qfmodel 形态），而转发侧一律用剥前缀的裸名
            # （_reject_if_disabled 拿到的是裸名），两处口径必须一致，否则
            # 「停用了却还能用」/「时段不生效」。
            key = settings_mod.model_key(group["id"], bare)
            m["is_default"] = default_model in (key, m["id"])
            m["disabled"] = key in disabled
            # 候选上游顺序：有配置则附目标列表 + 各目标当前冷却标记，供前端渲染徽标/编辑器
            # **裸名键优先**（UI 保存的位置，也是用户手写配置的常见形态），再退回
            # `<通道>/<裸名>`——历史上 UI 写的是那个形态，老配置得继续认得。forward
            # 侧两种键都查，这里必须同口径，否则配了却在页面上看不见。
            order_targets = order.get(bare) if isinstance(order, dict) else None
            if not order_targets and isinstance(order, dict):
                order_targets = order.get(key)
            if order_targets:
                marks = []
                for target in order_targets:
                    if "/" not in target:
                        continue
                    t_provider, t_model = target.split("/", 1)
                    left = cooldown_mod.remaining(t_provider, t_model)
                    if left:
                        marks.append({"target": target, "cooldown_s": left})
                    # 渠道封禁（400+11128）标在 (provider, "*") 上，与具体模型无关；
                    # 每个候选行都带一份，前端据此把徽标写成「渠道封禁」而非普通冷却，
                    # 免得用户以为是模型额度/上游抖动、跑去清冷却却不改客户端身份。
                    blocked = _channel_block_remaining(t_provider)
                    if blocked:
                        marks.append({"target": f"{t_provider}/*",
                                      "cooldown_s": blocked,
                                      "reason": "channel_block"})
                m["order"] = {"targets": order_targets, "marks": marks}
            # 限时窗口：有配置则附窗口列表 + 当前是否在开放时段，供前端渲染徽标/编辑器
            windows = schedules.get(key) if isinstance(schedules, dict) else None
            if windows:
                m["schedule"] = {
                    "windows": windows,
                    "open": settings_mod.model_schedule_open(windows),
                }
    # 组内排序（2026-11-09 用户要求改成按模型 id）：
    #   1. 已停用（disabled_models）的排到最后 —— 这条是原有的，保留：
    #      停用的模型不该夹在可用模型中间打断视线；
    #   2. 同状态内按**模型 id 字典序**排。
    #
    # 之前是「保持上游目录原序」，结果每个通道的顺序都跟着各自上游的目录走：
    # codebuddy 是 kimi-k3、kimi-k3.1-pro…，trae 是 glm-5.3、glm-5.3-flash…，
    # codex 是 gpt-6.1-sol、gpt-6-astra…——同一个模型页里十来个通道、每段顺序
    # 都不一样，扫起来很乱（用户 2026-11-09 反馈「感觉有点乱」）。
    #
    # 排序键用**裸名**（去掉 ``<provider>/`` 前缀）：qoder 的条目 id 形如
    # ``qoder/glm-5.3``，直接按全串排序会让同组里所有条目都以 provider 名开头，
    # 等于只按后半段排、且前缀相同的相对顺序仍取决于原序，反而更乱。
    #
    # 按 **lower()** 排、再以原串做次级键：上游目录里同一族模型的大小写并不统一
    # （traepat 同时有 ``Doubao-Seed-2.1-Pro`` 和 ``doubao-seed-evolving``）。
    # 纯 ASCII 字典序会把所有大写开头的排到最前面（``D`` < ``d``），于是同一个
    # doubao 族被拆成两段——比原来的乱序还难扫。
    for group in groups:
        group["models"].sort(key=lambda m: (
            1 if m.get("disabled") else 0,
            _bare_model_id(str(m.get("id") or ""), str(group.get("id") or "")).lower(),
            _bare_model_id(str(m.get("id") or ""), str(group.get("id") or "")),
        ))

    # 通道分组排序：整组停用的通道整体挪到末尾（2026-11-28 用户要求）。
    #
    # 组内那条「停用排最后」只管模型级 disabled_models；整通道停用
    # （disabled_providers）原本只加 ``group["disabled"]`` 标记、不动顺序，于是
    # 被停掉的 traeintl / qoderintl / glm 仍夹在可用通道中间——扫列表时先看到
    # 一堆置灰的通道，才轮到能用的。
    #
    # 用**稳定排序**（只按 0/1 一个键）：可用组之间、停用组之间各自的相对次序
    # 原样保留。``_model_groups`` 里刚做过「同族相邻」（codebuddy → codebuddyintl
    # 这类），稳定排序不会把它们重新打散——除非其中一族真的被停用了，那种情况
    # 本就该让位（停用的整组沉底优先于同族相邻）。
    groups.sort(key=lambda g: 1 if g.get("disabled") else 0)

    # 一次性置顶：由模型页行内「置顶」（POST /ui/api/model-order/top）写入，
    # 这里读一次就清空（见 ``_take_top``），顺手剔掉已不在顺序卡片里的条目。
    # ``targets`` 是建卡候选（内部字段），与 POST 的响应同口径，不下发。
    pinned_top = [{k: v for k, v in it.items() if k != "targets"}
                  for it in _take_top(state)]
    return {"groups": groups, "default_model": default_model,
            "hidden_models": hidden_items, "pinned_top": pinned_top}


def _model_id_of(m: Any) -> str:
    """从模型条目里取 id，容错 dict 与纯字符串两种形状。

    契约是 ``dict``（``{"id": ...}``），但历史上 ``refresh_models`` 返回过
    ``list[str]``（aistudio 按模型名列表返回，2026-12-21 #609 才改成 dict；
    线上日志里 ``/ui/api/models/refresh`` 因此 AttributeError 500 过三次）。
    这里把纯字符串条目视作模型名（剥掉 ``<provider>/`` 前缀后计入 before/after），
    其它形状返回空串，由调用方跳过——一条脏数据不该把整次刷新打成 500。
    """
    if isinstance(m, dict):
        raw = m.get("id")
    elif isinstance(m, str):
        raw = m
    else:
        return ""
    return str(raw or "").strip()


def _persist_refreshed_models(provider_id: str, provider: Any, refreshed: Any) -> None:
    """把一次成功的「刷新模型」结果落盘（失败/空结果不覆盖好快照）。

    落盘内容取 provider 刷新后的对外目录（``refreshed`` 是 list 就用它，
    否则读回 ``provider.models()``）；provider 自己实现了快照能力
    （``snapshot_models``）时由它给出可持久化的条目，否则直接用目录本身。
    存储格式与备份规则见 :mod:`buddy_proxy.core.model_snapshot`。
    """
    try:
        snapshot_fn = getattr(provider, "snapshot_models", None)
        items = None
        if callable(snapshot_fn):
            items = snapshot_fn()
        if not items:
            items = refreshed if isinstance(refreshed, (list, tuple)) else provider.models()
        snapshot_mod.save_provider_models(provider_id, list(items or []))
    except Exception as exc:  # noqa: BLE001 - 落盘失败不影响本次刷新结果
        import logging

        logging.getLogger(__name__).warning(
            "模型目录快照落盘失败（%s）: %s", provider_id, exc)


def restore_refreshed_models(providers: dict[str, Any]) -> int:
    """启动时把上次落盘的刷新结果灌回各 provider（有 ``restore_snapshot`` 才做）。

    返回实际恢复了快照的 provider 个数。某个 provider 恢复失败只 warning
    （它照常回退静态底表），不影响其它通道启动。
    """
    restored = 0
    for pid, provider in (providers or {}).items():
        restore_fn = getattr(provider, "restore_snapshot", None)
        if not callable(restore_fn):
            continue
        try:
            models = snapshot_mod.load_provider_models(pid)
            if models and restore_fn(models):
                restored += 1
        except Exception as exc:  # noqa: BLE001 - 单通道恢复失败不能拦启动
            import logging

            logging.getLogger(__name__).warning(
                "模型目录快照恢复失败（%s）: %s", pid, exc)
    return restored


@app.post("/ui/api/models/refresh")
async def ui_models_refresh(request: Request):
    """从指定通道的官方/逆向目录强制重新拉取模型。

    只有实现可选 ``refresh_models`` 能力的 provider 才会在模型页显示按钮；
    静态目录通道不提供伪刷新。失败由 provider 保留旧快照后抛出，此处转成可读 502。
    刷新成功且结果非空时把新目录落盘（写前备份，只留最新 2 个备份）——
    进程重启后由 :func:`restore_refreshed_models` 灌回，不再回到静态底表。
    """
    _ensure_local(request)
    state = get_state()
    body = await request.json()
    provider_id = (body.get("provider") or "").strip()
    provider = (getattr(state, "providers", {}) or {}).get(provider_id)
    if provider is None:
        raise HTTPException(
            status_code=404,
            detail={"error": {"message": f"未知或未启用的通道: {provider_id or '(空)' }"}},
        )
    refresh = getattr(provider, "refresh_models", None)
    if not callable(refresh):
        raise HTTPException(
            status_code=400,
            detail={"error": {"message": f"{provider_id} 使用静态模型表，不支持从上游刷新"}},
        )

    def _ids(items: Any) -> set[str]:
        out: set[str] = set()
        for m in items:
            mid = _model_id_of(m)
            if mid:
                out.add(_bare_model_id(mid, provider_id))
        return out

    before = _ids(provider.models())
    try:
        refreshed = await refresh(force=True)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - 上游目录失败需转成管理页可读错误
        raise HTTPException(
            status_code=502,
            detail={"error": {"message": f"{provider_id} 模型目录刷新失败: {str(exc)[:300]}"}},
        ) from exc
    after = _ids(refreshed if isinstance(refreshed, (list, tuple)) else provider.models())
    _persist_refreshed_models(provider_id, provider, refreshed)
    # added/removed 按 provider 的公开目录口径计算；用户 hidden_models 在展示层
    # 继续过滤，不会因刷新被清掉或重新冒出来。
    return {
        "ok": True,
        "provider": provider_id,
        "count": len(after),
        "added": sorted(after - before),
        "removed": sorted(before - after),
    }


@app.post("/ui/api/model-hidden")
async def ui_model_hidden(request: Request):
    """隐藏/恢复一个模型（只影响目录曝光，直接点名仍可调用）。"""
    _ensure_local(request)
    state = get_state()
    body = await request.json()
    provider = (body.get("provider") or "").strip()
    model = (body.get("model") or "").strip()
    if not provider or not model:
        raise HTTPException(
            status_code=400, detail={"error": {"message": "缺少 provider 或 model"}})
    # 归一时允许从完整目录查找：已隐藏项不在默认 _model_groups 里，否则恢复会
    # 先被自己的隐藏过滤挡成「模型不存在」。已被上游下架的残留键也允许恢复。
    if model.startswith(f"{provider}/"):
        model = _bare_model_id(model, provider)
    found = any(
        group["id"] == provider and any(
            _bare_model_id(str(m.get("id") or ""), provider) == model
            for m in group["models"])
        for group in _model_groups(state, include_hidden=True)
    )
    key = settings_mod.model_key(provider, model)
    current = getattr(state, "hidden_models", set()) or set()
    if not isinstance(current, set):
        current = set(current)
    want_hidden = bool(body["hidden"]) if "hidden" in body else key not in current
    if want_hidden and not found:
        raise HTTPException(
            status_code=400,
            detail={"error": {"message": f"模型 {key} 不在当前通道目录中"}},
        )
    if want_hidden:
        current.add(key)
    else:
        current.discard(key)  # 下架残留项仍可清理
    state.hidden_models = current
    settings_mod.save_settings({"hidden_models": sorted(current)})
    return {"ok": True, "model": key, "hidden": want_hidden}


@app.post("/ui/api/model-toggle")
async def ui_model_toggle(request: Request):
    """停用/启用指定 (provider, model)：停用后该组合调用直接失败。

    请求体：``{"provider": "codebuddy", "model": "glm-4.7", "disabled": true}``
    未带 disabled 时按当前状态取反（切换）。持久化到 settings.json 并热更新运行态。
    """
    _ensure_local(request)
    state = get_state()
    body = await request.json()
    provider = (body.get("provider") or "").strip()
    model = (body.get("model") or "").strip()
    if not model:
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 model"}})
    provider, model = _normalize_model_ref(provider, model, state)
    # 校验组合真实存在，避免写入无效键
    _validate_model(provider or "codebuddy", model, state)

    key = settings_mod.model_key(provider, model)
    current = getattr(state, "disabled_models", set()) or set()
    if not isinstance(current, set):
        current = set(current)
    want_disabled = bool(body["disabled"]) if "disabled" in body else key not in current

    if want_disabled:
        current.add(key)
    else:
        current.discard(key)

    state.disabled_models = current
    settings_mod.save_settings({"disabled_models": sorted(current)})
    return {"ok": True, "model": key, "disabled": want_disabled}


@app.post("/ui/api/provider-toggle")
async def ui_provider_toggle(request: Request):
    """整通道停用/启用（模型页 provider 标题栏的开关，用户 2026-10-06 需求）。

    请求体：``{"provider": "zcode", "disabled": true}``；未带 disabled 按当前
    状态取反（切换）。停用后：该通道转发 403、/v1/models 组置灰、额度页/告警
    不再展示、顺序页对应模型置灰。持久化到 settings.json 并热更新运行态。

    codebuddy 是默认兜底通道（裸模型名请求的最终归属），停了整个代理就没有
    兜底了，明确拒绝停用。

    本次**没注册**的通道走 :func:`_toggle_unregistered_provider`：有独立 ``--flag``
    的写 ``enabled_providers``（下次启动注册，返回 ``pending_restart``），
    没独立开关的 400 并把真实开法写进报错。
    """
    _ensure_local(request)
    state = get_state()
    body = await request.json()
    provider = (body.get("provider") or "").strip()
    if not provider:
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 provider"}})
    if provider == "codebuddy":
        raise HTTPException(
            status_code=400,
            detail={"error": {"message": "codebuddy 是默认兜底通道，不能停用"}})
    # flag 名 ≠ 真实 id 的通道（gemini → gemini-cli）：判断「注册了没」必须按真实 id，
    # 否则已注册的 gemini-cli 会被当成未注册、再往 enabled_providers 里写一遍；
    # 反过来前端传真实 id 时也要能落回 flag 名（unregistered 分支只认 flag 名）。
    flag = settings_mod.PROVIDER_ID_TO_FLAG.get(provider, provider)
    target = settings_mod.FLAG_TO_PROVIDER_ID.get(flag, flag)
    if target not in (getattr(state, "providers", {}) or {}):
        return _toggle_unregistered_provider(state, body, flag)

    current = getattr(state, "disabled_providers", set()) or set()
    if not isinstance(current, set):
        current = set(current)
    want_disabled = bool(body["disabled"]) if "disabled" in body else target not in current
    if want_disabled:
        current.add(target)
    else:
        current.discard(target)

    state.disabled_providers = current
    settings_update: dict[str, Any] = {"disabled_providers": sorted(current)}
    if want_disabled and getattr(state, "default_provider", "codebuddy") == target:
        # 运行态同样要回退；只在启动时校验会让停用后的裸模型请求仍撞上 403。
        state.default_provider = "codebuddy"
        settings_update["default_provider"] = "codebuddy"
    if want_disabled and str(getattr(state, "default_model", "") or "").startswith(f"{target}/"):
        state.default_model = None
        settings_update["default_model"] = ""
    settings_mod.save_settings(settings_update)
    return {"ok": True, "provider": target, "disabled": want_disabled}


def _toggle_unregistered_provider(state: Any, body: dict[str, Any], provider: str) -> dict[str, Any]:
    """本次没注册的通道：写 ``enabled_providers``，下次启动才真正注册。

    以前这里一律 404——用户只能在设置页看到已注册通道，没加 flag 的通道既看不见
    也开不了，只能去翻启动参数。现在有独立 ``--flag`` 的通道可以在这里勾选
    （``__main__`` 启动时并进 ``args``），返回 ``pending_restart`` 让前端提示重启。

    没独立开关的通道（traepat / *intl / runninghub）仍然拒绝，但把真实开法写进
    报错里，而不是丢一句「未知通道」——用户真正需要的是「那我怎么开」。

    ``provider`` 必须是 **flag 名**（``enabled_providers`` 存的就是它），调用方
    已经用 ``PROVIDER_ID_TO_FLAG`` 归一过了。
    """
    if provider not in settings_mod.KNOWN_PROVIDER_IDS:
        raise HTTPException(status_code=404, detail={"error": {"message": f"未知通道 {provider}"}})
    if provider not in settings_mod.FLAG_PROVIDER_IDS:
        raise HTTPException(
            status_code=400,
            detail={"error": {"message": f"通道 {provider} 没有独立开关，管理页开不了："
                                         f"{settings_mod.provider_enable_hint(provider)}"}},
        )
    saved = settings_mod.load_settings()
    current = settings_mod.configured_enabled_providers(saved)
    want_enabled = (not bool(body["disabled"])) if "disabled" in body else provider not in current
    if want_enabled:
        current.add(provider)
    else:
        current.discard(provider)
    update: dict[str, Any] = {"enabled_providers": sorted(current)}
    # 勾选启用时顺手摘掉黑名单：否则重启后是「注册了但仍被停用」，用户会以为没生效。
    # 黑名单里可能存的是 flag 名也可能是真实 id（gemini / gemini-cli），两个都摘。
    disabled = set(getattr(state, "disabled_providers", set()) or set())
    if want_enabled:
        for key in (provider, settings_mod.FLAG_TO_PROVIDER_ID.get(provider, provider)):
            if key in disabled:
                disabled.discard(key)
                state.disabled_providers = disabled
                update["disabled_providers"] = sorted(disabled)
    settings_mod.save_settings(update)
    # 两个方向都要重启才生效：取消勾选也是「下次启动不注册」，不是立刻停用，
    # 所以这里恒为 True——前端据此提示重启，不会误报「已停用、调用直接失败」。
    return {"ok": True, "provider": provider, "disabled": not want_enabled,
            "pending_restart": True}


@app.post("/ui/api/model-schedule")
async def ui_model_schedule(request: Request):
    """设置/清除模型的限时可用窗口。

    请求体：``{"provider": "traepat", "model": "glm-5.3",
              "windows": [["22:00","08:00"], ["12:00","14:00"]]}``
    窗口经 ``normalize_windows`` 校验；``windows`` 为空列表或缺省 → 删除该键
    （模型恢复完全放开，不受时段限制）。持久化到 settings.json 并热更新运行态。
    """
    _ensure_local(request)
    state = get_state()
    body = await request.json()
    provider = (body.get("provider") or "").strip()
    model = (body.get("model") or "").strip()
    if not model:
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 model"}})
    provider, model = _normalize_model_ref(provider, model, state)
    _validate_model(provider or "codebuddy", model, state)

    key = settings_mod.model_key(provider, model)
    windows = settings_mod.normalize_windows(body.get("windows"))
    current = getattr(state, "model_schedules", {}) or {}
    if not isinstance(current, dict):
        current = dict(current)

    if windows:
        current[key] = windows
    else:
        current.pop(key, None)

    state.model_schedules = current
    # 持久化格式与 __main__ 加载对齐：每键存 {"windows": [...]}
    settings_mod.save_settings(
        {"model_schedules": {k: {"windows": v} for k, v in sorted(current.items())}})
    return {"ok": True, "model": key, "windows": windows,
            "open": settings_mod.model_schedule_open(windows) if windows else None}


@app.get("/ui/api/input-limits")
async def ui_input_limits(request: Request):
    _ensure_local(request)
    return {"limits": getattr(get_state(), "input_limits", {})}


@app.post("/ui/api/input-limits")
async def ui_set_input_limit(request: Request):
    _ensure_local(request)
    try:
        body = await request.json()
    except ValueError:
        body = None
    model = body.get("model") if isinstance(body, dict) else None
    limit = body.get("limit") if isinstance(body, dict) else None
    if (not isinstance(model, str) or not model.strip() or len(model) > 256
            or type(limit) is not int or not 0 <= limit <= 2**53 - 1):
        raise HTTPException(400, detail={"error": {"message": "请提供模型名及非负整数上限，0 删除"}})
    key = model.strip().lower()
    state = get_state()
    limits = dict(getattr(state, "input_limits", {}))
    if limit:
        limits[key] = limit
    else:
        limits.pop(key, None)
    settings_mod.save_settings({"input_limits": limits})
    state.input_limits = limits
    return {"limits": limits}


@app.post("/ui/api/model-order")
async def ui_model_order(request: Request):
    """设置/清除模型的候选上游顺序（按序尝试、未提交即失败就换下一档）。

    请求体：``{"model": "deepseek-v4.1-flash",
              "targets": [{"provider": "qoder", "model": "deepseek-v4.1-flash"},
                          {"provider": "codebuddy", "model": "deepseek-v4.1-flash"}]}``

    键是**裸模型名**（不带 ``provider/``）：用户表达的是「指定这个模型名时按这个
    顺序选通道」。每个目标经 :func:`_canonical_order_target` 校验并归一成
    ``provider/对外发布名``——**不是** ``_normalize_model_ref``：那会套用通道转发期的
    ``resolve_model`` 映射，qoder 上会把 ``glm-5.3`` 变成上游内部 key ``gmodel``，
    再拿去比对通道目录必然 400（见 helper 的注释）。非法目标 400。``targets`` 为空
    列表或缺省 → 删除该键（恢复历史路由）并顺带清掉该模型的冷却标记——用户显式改顺序
    = 重置健康判断。持久化到 settings.json 的 ``model_order`` 并热更新运行态。
    """
    _ensure_local(request)
    state = get_state()
    body = await request.json()
    provider = (body.get("provider") or "").strip()
    model = (body.get("model") or "").strip()
    if not model:
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 model"}})

    # 键与目标不同口径：**键是裸模型名，目标是 provider/模型名**。
    #
    # 键就是用户嘴里的「这个模型」：配一条 `deepseek-v4.1-flash`，请求该名字时
    # 一律按后面的顺序选实际发请求的通道。一个名字一条配置（写两遍没有意义，
    # 反而会按请求解析到哪个通道而行为不一）。所以这里接受（并忽略）前端可能
    # 传来的归属通道，只存裸名。
    #
    # **model 里自带的 `<通道>/` 也要剥掉**：老配置的键就是那个形态，页面照原样
    # 展示、用户改完提交回来的就是 `zcode/glm-5.3`；带着它落键会写出一个转发侧
    # 永远查不到的双前缀死键。
    #
    # 目标仍按对外发布名校验后拼 `provider/模型名`（**不是** `_normalize_model_ref`：
    # 那会套用通道转发期的 `resolve_model` 映射，qoder 上把 `glm-5.3` 变成上游内部
    # key `gmodel`，转发侧按 `qoder/glm-5.3` 查不到，条目成死键）。
    _, model = _split_known_prefix(model)
    key = _canonical_order_target("", model, state).split("/", 1)[-1]
    raw_targets = body.get("targets")
    targets: list[str] = []
    disabled = getattr(state, "disabled_providers", None) or set()
    if isinstance(raw_targets, list):
        for item in raw_targets:
            if not isinstance(item, dict):
                continue
            t_model = (item.get("model") or "").strip()
            if not t_model:
                continue
            t_provider = (item.get("provider") or "").strip()
            if t_provider in disabled:
                raise HTTPException(
                    status_code=400,
                    detail={"error": {
                        "message": f"通道 {t_provider} 已停用，不能加入候选顺序；"
                                   "请先在模型页重新启用该通道"}})
            # 按对外发布名校验（不走过 resolve_model 的上游 key 映射，见 helper 注释）
            targets.append(_canonical_order_target(t_provider, t_model, state))
    targets = settings_mod.normalize_order(list(dict.fromkeys(targets)))

    current = getattr(state, "model_order", None) or {}
    if not isinstance(current, dict):
        current = dict(current)
    # 清顺序时顺带清标记：用户显式改 = 重置健康判断，避免刚配完还是被冷却挡着。
    # 必须在 pop 之前取旧目标列表，否则读到的是已被删空的值。
    cleared = 0
    # **收敛同名的遗留键**：老配置里同一个模型可能既有 `<通道>/<名>` 又有裸名
    # （用户手改过、或从旧版本升上来）。保存裸名那一份时必须把带前缀的旧键一起
    # 删掉，否则一个模型在页面上就是两张卡、配置里两条规则，而哪条生效取决于
    # 转发侧的查找顺序——用户会看到「改了一条，行为没变」。
    # 只删**同名**且前缀是**已知通道**的（`x/glm-5.3` 对 `glm-5.3`）；不同模型
    # 互不影响，`openrouter/...` 这种普通模型 id 也不会被误伤。
    # 放在「写新值」之前：下面 `targets` 为空时就是「删掉这个模型」，遗留旧键
    # 也该一起走。
    for k in [k for k in current if k != key and _split_known_prefix(k)[1] == key]:
        for target in current.get(k) or []:
            if isinstance(target, str) and "/" in target:
                # 旧键上的冷却标记一并清掉：那条规则本身要没了，标记只会误导
                cleared += cooldown_mod.clear(*target.split("/", 1))
        current.pop(k, None)
    if targets:
        current[key] = targets
    else:
        for target in current.get(key) or []:
            if "/" in target:
                cleared += cooldown_mod.clear(*target.split("/", 1))
        current.pop(key, None)

    state.model_order = current
    # 存储形状与用户手写配置一致：直接存字符串数组（不像 model_schedules 包一层）
    settings_mod.save_settings({"model_order": {k: v for k, v in sorted(current.items())}})
    return {"ok": True, "model": key, "targets": targets, "marks_cleared": cleared}


@app.get("/ui/api/model-order/options")
async def ui_model_order_options(request: Request):
    """候选目标选择器数据源：``[{provider, models: [...]}, ...]``。

    只在「添加目标」时拉一次，让用户**选**而不是拼错。刻意**不**复用
    ``/ui/api/models``：那个接口带停用/时段/指标等重量级字段，这里只需要
    「有哪些通道、每个通道认识哪些模型名」，请求体越小越好。

    每个模型给两样东西：

    - ``id``：**用来写进 model_order 的规范名**（剥掉 ``qoder/<public>`` 这类
      通道内前缀，因为转发侧按裸名路由）。
    - ``label``：给人看的名（display_name / 别名），与 ``id`` 不同才显示。

    **过滤整通道停用**：候选选择器是「添加新目标」用的，不是既有配置的展示。
    停用通道仍允许保留在旧顺序里（转发侧会跳过，重新打开即可恢复），但不能
    再通过选择器加进去。限时窗口不过滤——时段外仍是合法配置。
    """
    _ensure_local(request)
    state = get_state()
    groups: list[dict[str, Any]] = []
    disabled = getattr(state, "disabled_providers", None) or set()
    for group in _model_groups(state):
        gid = group.get("id") or ""
        if not gid or gid in disabled:
            continue
        models: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in group.get("models") or []:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id") or ""
            mid = _bare_model_id(raw_id, gid)
            if not mid or mid in seen:
                continue
            seen.add(mid)
            label = (item.get("name") or "").strip()
            entry = {"id": mid, "target": settings_mod.model_key(gid, mid)}
            if label and label != mid:
                entry["label"] = label
            sup = item.get("support")
            if isinstance(sup, dict) and sup.get("limited"):
                entry["support"] = sup
            models.append(entry)
        if models:
            groups.append({"provider": gid, "models": models})
    return {"groups": groups}


@app.get("/ui/api/model-order")
async def ui_model_order_get(request: Request):
    """**顺序页唯一的数据源**：原样返回 ``model_order`` 字段。

    刻意不做任何「按通道展开」「按目录标注」——那些会让同一个模型名在多个通道
    各冒一份，页面上看起来就是一堆重复（用户原话：「配置什么就展示什么，别搞
    这么复杂」）。这里给什么，页面就画几张卡：键 → 卡片，逐字对应。

    每个键附上各目标的冷却剩余秒数（``marks``），供卡片显示 ⏸，不改变键的集合。
    """
    _ensure_local(request)
    state = get_state()
    order = getattr(state, "model_order", None)
    if not isinstance(order, dict):
        order = {}
    items: list[dict[str, Any]] = []
    for key in order:
        targets = order.get(key) or []
        if not isinstance(targets, list):
            targets = []
        marks = []
        for target in targets:
            if not isinstance(target, str) or "/" not in target:
                continue
            t_provider, t_model = target.split("/", 1)
            left = cooldown_mod.remaining(t_provider, t_model)
            if left:
                marks.append({"target": target, "cooldown_s": left})
            # 同上面的模型目录接口：渠道封禁单列一条，前端区分「渠道封禁」徽标。
            blocked = _channel_block_remaining(t_provider)
            if blocked:
                marks.append({"target": f"{t_provider}/*",
                              "cooldown_s": blocked,
                              "reason": "channel_block"})
        items.append({"model": key, "targets": targets, "marks": marks})
    return {"items": items, "pinned": _model_order_pinned(order)}


#: settings.json 里存「模型顺序页置顶模型」的键。**只影响展示顺序、不参与路由**：
#: 转发侧只看 ``model_order`` 的候选顺序，置顶列表是纯 UI 偏好。
_MODEL_ORDER_PINNED_KEY = "model_order_pinned"


def _model_order_pinned(order: dict[str, Any] | None) -> list[str]:
    """读置顶列表，顺手剔掉已不存在的模型（配置删了、置顶却还留着会占位）。

    只在读取时过滤，不回写——回写留给用户下一次切换置顶（``ui_model_order_pin``）
    时一起落盘，避免 GET 接口有写副作用。
    """
    raw = (settings_mod.load_settings() or {}).get(_MODEL_ORDER_PINNED_KEY)
    if not isinstance(raw, list):
        return []
    keys = set(order or {})
    out: list[str] = []
    for name in raw:
        if isinstance(name, str) and name in keys and name not in out:
            out.append(name)
    return out


@app.post("/ui/api/model-order/pin")
async def ui_model_order_pin(request: Request):
    """置顶 / 取消置顶一个模型（``{model, pinned}``）。

    置顶是**展示顺序**的偏好：置顶的卡片排在最前，多个置顶按「最近置顶的在最
    上」排，其余仍按后端给的字母序。不影响转发路由（那是 ``model_order`` 的
    候选顺序）。落 ``settings.json`` 的 ``model_order_pinned``，重启不丢。
    """
    _ensure_local(request)
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(
            status_code=400, detail={"error": {"message": "请求体须为 JSON 对象"}}) from None
    if not isinstance(body, dict):
        raise HTTPException(
            status_code=400, detail={"error": {"message": "请求体须为 JSON 对象"}})
    model = body.get("model")
    pinned_flag = body.get("pinned")
    if not isinstance(model, str) or not model.strip():
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 model"}})
    if not isinstance(pinned_flag, bool):
        raise HTTPException(status_code=400, detail={"error": {"message": "pinned 须为布尔值"}})
    model = model.strip()
    state = get_state()
    order = getattr(state, "model_order", None) or {}
    if model not in order:
        raise HTTPException(status_code=404,
                            detail={"error": {"message": f"模型不在顺序配置里: {model}"}})
    current = _model_order_pinned(order)
    if pinned_flag:
        current = [model] + [m for m in current if m != model]  # 最近置顶的在最上
    else:
        current = [m for m in current if m != model]
    settings_mod.save_settings({_MODEL_ORDER_PINNED_KEY: current})
    return {"ok": True, "model": model, "pinned": pinned_flag, "pinned_list": current}


#: settings.json 里存「模型页一次性置顶」的键。列表，每项
#: ``{"provider": ..., "model": ..., "targets": [...]}``，**最近置顶的在最前**。
#:
#: 为什么要连 ``targets`` 一起存：模型页的行只是「某通道发布了它」，而「置顶」
#: 要的是「这个模型在**全局**跨通道排序里排第一」——那得有一张顺序页卡片
#: （``model_order``）。没有就顺手建一张，候选取转发侧本来就会用的「按模型 id
#: 自动匹配」那一个（路由不变，只是多了一条显式配置）；候选记在置顶条目里，
#: 卡片之后被删掉时按原样重建。
_MODEL_ORDER_TOP_KEY = "model_order_top"


def _matched_targets(bare: str, state: Any) -> list[str]:
    """转发侧「按模型 id 自动匹配」时**第一个**会命中的目标。

    不能把「发布了这个名字的通道」全列上：那等于悄悄加了换档（codebuddy 也发布
    deepseek 时，一失败就会改道过去），而自动匹配只认最先解析到的那个。所以只取
    ``_resolve_auto`` 的同一个答案；解析不到（静态表里的 codebuddy 模型，不在
    ``providers`` 里）就落回 codebuddy —— 那正是转发侧的兜底通道。
    """
    owner = _resolve_auto(state, bare)
    if owner is None:
        return [f"codebuddy/{bare}"]
    return [f"{owner.id}/{_resolved_model_id(owner, bare)}"]


def _read_top(state: Any) -> list[dict[str, Any]]:
    """读置顶列表，剔掉已失效的：模型已不在任何顺序卡片的键里。"""
    raw = (settings_mod.load_settings() or {}).get(_MODEL_ORDER_TOP_KEY)
    if not isinstance(raw, list):
        return []
    order = getattr(state, "model_order", None) or {}
    keys = set(order) if isinstance(order, dict) else set()
    # 保留 ``targets``：建卡是很久以前做的一次性动作，卡片之后被删掉时这里要能
    # 看出「该补一张，候选是这些」——否则置顶会把一张关键卡片悄悄建回去，候选
    # 还可能和当初不一样。
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("provider") or "").strip()
        name = str(item.get("model") or "").strip()
        pair = (pid, name)
        if not pid or not name or pair in seen:
            continue
        if not (name in keys or f"{pid}/{name}" in keys):
            continue
        seen.add(pair)
        targets = item.get("targets")
        entry: dict[str, Any] = {"provider": pid, "model": name}
        if isinstance(targets, list) and targets:
            entry["targets"] = [str(t) for t in targets if isinstance(t, str) and t.strip()]
        out.append(entry)
    return out


def _take_top(state: Any) -> list[dict[str, Any]]:
    """读一次列表就把置顶兑现完：返回后立刻清空，下一次刷新不再排前面。

    用户要的是「这一次跑到第一位」，不是永久固定（2026-12-19）。读与清空
    不是一个原子操作：两个 GET /ui/api/models 恰好并发时可能各自拿到同一份、
    各多显示一轮——置顶是一次性的展示偏好，多一轮没有副作用，不值得为它引入
    跨函数的锁顺序。清空只在键本来就是 list 时写（文件读不出时 load_settings
    返回 {}，不能顺手把还有效的置顶清掉）。
    """
    top = _read_top(state)
    if isinstance((settings_mod.load_settings() or {}).get(_MODEL_ORDER_TOP_KEY), list):
        settings_mod.save_settings({_MODEL_ORDER_TOP_KEY: []})
    return top


@app.post("/ui/api/model-order/top")
async def ui_model_order_top(request: Request):
    """模型页行内「置顶」：让这个模型排到模型列表第一位（**一次性**，不固定）。

    与 ``model_order/pin`` 的区别：那个是顺序页的持久置顶（可多个、重启不丢）；
    这个是模型页的临时排序——下一次 GET /ui/api/models（切页签、手动刷新等）
    就回到原顺序。模型页本身没有自动轮询，所以不存在「N 秒后自己恢复」。
    """
    _ensure_local(request)
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(
            status_code=400, detail={"error": {"message": "请求体须为 JSON 对象"}}) from None
    if not isinstance(body, dict):
        raise HTTPException(
            status_code=400, detail={"error": {"message": "请求体须为 JSON 对象"}})
    provider = body.get("provider")
    model = body.get("model")
    if not isinstance(provider, str) or not provider.strip():
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 provider"}})
    if not isinstance(model, str) or not model.strip():
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 model"}})
    provider = provider.strip()
    bare = _bare_model_id(model.strip(), provider)
    state = get_state()
    # 只认「这个通道确实发布了这个模型」：400 走 `_validate_model`，模型页那一行
    # 本来就是从同一份目录画的，前端不会传来没发布过的组合。
    _validate_model(provider, bare, state)
    existing = _read_top(state)
    prev = next((it for it in existing
                 if (it["provider"], it["model"]) == (provider, bare)), None)
    top = [it for it in existing if (it["provider"], it["model"]) != (provider, bare)]
    entry: dict[str, Any] = {"provider": provider, "model": bare}
    if prev and prev.get("targets"):
        entry["targets"] = prev["targets"]

    # 让它在**全局**排序里排第一，得有顺序页卡片。没有就按「自动匹配」的候选
    # 建一张——这正是转发侧对这个模型本来就会做的事，路由不变。
    created = False
    order = getattr(state, "model_order", None) or {}
    keys = set(order) if isinstance(order, dict) else set()
    if bare not in keys and f"{provider}/{bare}" not in keys:
        targets = _matched_targets(bare, state)
        if not targets:
            targets = [f"{provider}/{bare}"]
        entry["targets"] = targets
        settings_mod.save_settings({"model_order": {**order, bare: targets}})
        state.model_order = {**order, bare: targets}
        created = True
    top.insert(0, entry)
    settings_mod.save_settings({_MODEL_ORDER_TOP_KEY: top})
    # ``targets`` 是内部实现（建卡候选，供卡片被删后重建），不进入接口响应。
    public = [{k: v for k, v in it.items() if k != "targets"} for it in top]
    return {"ok": True, "provider": provider, "model": bare,
            "created_order": created, "pinned_top": public}


@app.post("/ui/api/model-order/mark-clear")
async def ui_model_order_mark_clear(request: Request):
    """清除冷却标记（不动顺序），给「上游已恢复、现在就重试」用。

    请求体：``{"provider": "zcode", "model": "glm-5.3", "target": "zcode/glm-5.3"}``
    —— ``target`` 可选；缺省则清该模型候选列表里全部目标的标记。两者都缺省则全清。
    """
    _ensure_local(request)
    state = get_state()
    body = await request.json()
    provider = (body.get("provider") or "").strip()
    model = (body.get("model") or "").strip()
    target = (body.get("target") or "").strip()

    if target:
        if "/" not in target:
            raise HTTPException(
                status_code=400, detail={"error": {"message": "target 应为 provider/model 形态"}})
        cleared = cooldown_mod.clear(*target.split("/", 1))
        return {"ok": True, "target": target, "marks_cleared": cleared}

    if not model:
        cleared = cooldown_mod.clear()
        return {"ok": True, "marks_cleared": cleared}

    # 用规范化后的名字（对外发布名，不套 resolve_model）去查刚存的键，否则查不到。
    # 但**校验失败不报错**：清冷却是个纯缓存操作，跟「模型是否还在目录里」无关——
    # 报「模型不在通道的模型列表中」会让人以为保存失败了跑去翻配置，而实际什么都没坏
    # （模型下架后想清掉残留标记是完全合理的）。所以校验不过就退回原始名字清一次。
    try:
        key = _canonical_order_target(provider, model, state)
    except HTTPException:
        key = settings_mod.model_key(provider or "codebuddy", model)
    order = getattr(state, "model_order", None) or {}
    # 裸名键优先（UI 现在的落键位置），再退回 `<通道>/<名>`（老配置）。
    order_targets = order.get(model) or order.get(key) or []
    cleared = 0
    for item in order_targets:
        if "/" in item:
            cleared += cooldown_mod.clear(*item.split("/", 1))
    if not order_targets:
        # 没配顺序的模型：按裸名清一次（转发侧 mark_failed 用的就是裸名）
        pid, _, bare = key.partition("/")
        cleared = cooldown_mod.clear(pid, bare)
    return {"ok": True, "model": key, "marks_cleared": cleared}


@app.get("/ui/api/test/accounts")
async def ui_test_accounts(request: Request, provider: str = "", model: str = ""):
    """「模型测试」弹窗的候选账号列表（该通道有账号池时才有内容）。

    纯本地读账号快照（``accounts_status``，不触网、不含秘密），按该通道的 failover
    顺位给出；单账号通道 / 不支持选号的通道返回 ``accounts: []``，前端隐藏选择器。
    回包里的 ``id`` 是本地 uid（账号管理弹窗本来就列它），``display`` 才是给人看
    的「昵称 · 尾号」——不把 cookie/token 带出去（快照本来也不带）。
    """
    _ensure_local(request)
    state = get_state()  # 未初始化时抛 503
    pid = (provider or "").strip()
    # 管理页回传的 model 可能带通道前缀（``codebuddy/glm-5.3``），此时 provider 为空
    # 也要能反推出通道——_normalize_model_ref 只剥「和 provider 同名的前缀」，
    # 所以先按斜杠取第一段、确认是已知通道再用。
    if not pid and "/" in (model or "").strip():
        head = model.strip().split("/", 1)[0]
        if head in _TEST_ACCOUNT_STATUS:
            pid = head
    if not pid:
        return {"accounts": [], "supported": False}

    from buddy_proxy.core import test_account

    if not _test_account_pin_supported(pid):
        return {"accounts": [], "supported": False}

    try:
        from buddy_proxy.core import account_names

        row_map = account_names.account_name_map()  # id -> 展示名（各通道统一口径）
    except Exception:  # noqa: BLE001 - 名字解析失败只影响展示，不影响列表
        row_map = {}

    status = await _test_account_status(pid)
    rows = test_account.pick_display_rows((status or {}).get("accounts"))
    for row in rows:
        name = row_map.get(row["id"])
        if name and not row.get("name"):
            row["name"] = name
            row["display"] = test_account.mask_account(row["id"], name=name)
    return {"accounts": rows, "supported": True}


#: 各通道读本地账号快照的位置（模块路径 + 函数名）。与 /ui/api/accounts 同源：
#: ``<channel>.failover.accounts_status(region)``，codebuddyintl/traeintl 按区过滤。
#: **新增多账号通道的「测试弹窗指定账号」时，这里和 ``core.test_account.HOOK_POINTS``
#: 要同步加**（前者给候选列表，后者给选号点过滤）——只加一处会被
#: ``_test_account_pin_supported`` 判为不支持并返回 400。
_TEST_ACCOUNT_STATUS = {
    "codebuddy": ("buddy_proxy.codebuddy_provider.failover", "accounts_status", "cn"),
    "codebuddyintl": ("buddy_proxy.codebuddy_provider.failover", "accounts_status", "global"),
    "agy-safe": ("buddy_proxy.agy_safe.profiles", "accounts_status", None),
    "trae": ("buddy_proxy.trae.failover", "accounts_status", None),
    "traeintl": ("buddy_proxy.trae.failover", "accounts_status", None),
    "doubaowork": ("buddy_proxy.doubaowork.credentials", "pool_summary", None),
}

#: 快照形状不是 ``{accounts: [...]}`` 的通道 → 转成统一形状的转换函数名。
_TEST_ACCOUNT_SHAPERS = {
    # pool_summary 的条目是 ``public_view()``（uid_tail/nickname/disabled/…），
    # 没有 ``id``；账号管理弹窗也是按这个形状列的，这里照同一份字段转。
    "doubaowork": "_doubaowork_test_accounts",
}


def _doubaowork_test_accounts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """``pool_summary().items`` → 统一账号条目。

    **id 必须用完整 uid**：pin 过滤（``core.test_account.filter_candidates``）是按
    ``Account.uid`` 全串比的，用 uid 尾号当 id 会让候选池被滤成空（报「账号池无可用
    账号」）。``public_view()`` 只给 ``uid_tail``，所以按尾号回查 ``list_accounts()``
    拿完整 uid；回查不到（账号刚被删）就把该条丢掉，不拿尾号冒充 id。
    """
    from buddy_proxy.doubaowork import credentials

    full_by_tail: dict[str, str] = {}
    try:
        for acc in credentials.list_accounts():
            full_by_tail[acc.uid[-6:] if len(acc.uid) > 6 else acc.uid] = acc.uid
    except Exception as exc:  # noqa: BLE001 - 读不到账号池 = 没有候选，不打断弹窗
        # 读失败会让候选列表变空、前端只剩「自动选择」——留一行日志，至少排查有据。
        import logging

        logging.getLogger(__name__).warning("doubaowork 测试候选：读账号池失败：%s", exc)
        full_by_tail = {}

    out: list[dict[str, Any]] = []
    for i, item in enumerate(payload.get("items") or []):
        if not isinstance(item, dict):
            continue
        tail = str(item.get("uid_tail") or "")
        if not tail:
            continue
        full_uid = full_by_tail.get(tail)
        if not full_uid:
            continue
        out.append({
            "id": full_uid,
            "nickname": item.get("nickname") or "",
            "index": i + 1,
            "disabled": bool(item.get("disabled")),
            "disabled_reason": item.get("disabled_reason") or "",
            "expired": bool(item.get("expired")),
            "days_left": item.get("days_left"),
        })
    return out


def _test_account_pin_supported(pid: str) -> bool:
    """该通道能不能按账号指定测试：有本地账号快照 **且** 选号点接了 pin。

    ``_TEST_ACCOUNT_STATUS`` 是「谁有账号池」的清单（写在这里，跟候选列表同源）；
    ``test_account.HOOK_POINTS`` 是「谁会在选号时过滤」的清单。两者都满足才放行
    ——只有账号列表、没过滤点的通道（比如扩展出来的自定义通道）会报 400 而不是
    假装选了号却悄悄用别的。
    """
    from buddy_proxy.core import test_account

    return pid in _TEST_ACCOUNT_STATUS and test_account.supports_account_pin(pid)


async def _test_account_status(pid: str) -> dict[str, Any] | None:
    """读某通道的本地账号快照（不触网）。未知通道/读失败 → None。"""
    import importlib

    spec = _TEST_ACCOUNT_STATUS.get(pid)
    if spec is None:
        return None
    mod_path, fn_name, region = spec
    try:
        mod = importlib.import_module(mod_path)
        fn = getattr(mod, fn_name)
        if region is not None:
            data = await asyncio.to_thread(fn, region)
        else:
            data = await asyncio.to_thread(fn)
    except Exception:  # noqa: BLE001 - 账号快照读不到 = 没有候选，不打断弹窗
        return None
    if not isinstance(data, dict):
        return None
    shaper = _TEST_ACCOUNT_SHAPERS.get(pid)
    if shaper:
        data = {"accounts": globals()[shaper](data)}
    return data


@app.post("/ui/api/test")
async def ui_test(request: Request):
    """一键测试：向指定 (provider, model) 发一条 "hi"，返回延迟与回复预览。

    请求体可选 ``account_id``：给了就**只用这个账号**（找不到/该通道不支持选号
    → 400，不悄悄换号）；不给就是原来的自动路由。回包带 ``account``（实际用了
    哪个号的「昵称 · 尾号」）与 ``account_id``（脱敏 id，仅展示用），拿不到就
    返回空串并把 ``account_auto`` 标 True——不猜、不编。
    """
    _ensure_local(request)
    state = get_state()  # 未初始化时抛 503
    body = await request.json()
    provider = (body.get("provider") or "").strip()
    model = (body.get("model") or "").strip()
    if not model:
        raise HTTPException(status_code=400, detail={"error": {"message": "缺少 model"}})
    prompt = (body.get("prompt") or TEST_PROMPT).strip() or TEST_PROMPT
    want_account = (body.get("account_id") or "").strip()

    from buddy_proxy.core import test_account

    # 管理页回传的 model 带通道前缀（codebuddyintl/gpt-5.6-luna），provider 又单独给了
    # 通道 id。直接拼就得到 codebuddyintl/codebuddyintl/gpt-5.6-luna，转发侧剥一层后仍带
    # 前缀发给上游 → 11102 service info not found。先归一成裸名再拼，与 default/disable
    # /hide 诸端点同口径。
    pid, bare = _normalize_model_ref(provider, model, state)
    full_model = f"{pid}/{bare}" if pid else bare
    chat_body = {
        "model": full_model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "max_tokens": TEST_MAX_TOKENS,
    }

    # 账号快照只读一次：指定账号时它用来校验候选，回包展示「所用账号」时复用它，
    # 不在两次读之间被改名/删号搅出前后不一致的视图。
    account_rows: list[dict[str, Any]] | None = None
    if want_account:
        # 指定账号只对该通道支持的选号方式生效；先校验它确实在候选里，
        # 不在就直接 400——不能因为「找不到」而静默用别的号去计费。
        if not _test_account_pin_supported(pid):
            raise HTTPException(status_code=400, detail={"error": {
                "message": f"{pid or '该通道'} 不支持指定账号测试（只有多账号通道可选）"}})
        status = await _test_account_status(pid)
        account_rows = test_account.pick_display_rows((status or {}).get("accounts"))
        if want_account not in {r["id"] for r in account_rows}:
            # 不回显用户传上来的原文（可能整串贴进凭据）：只说账号不在候选里。
            raise HTTPException(status_code=400, detail={"error": {
                "message": f"账号不在 {pid} 的候选列表里（可能已删除或不属于该通道）"}})

    started = time.time()
    captured = ""
    try:
        with request_scope("probe"), test_account.account_scope() as cap, \
                test_account.pin_account(want_account):
            resp = await asyncio.wait_for(forward_chat(chat_body, "openai"), timeout=TEST_TIMEOUT_S)
            captured = cap.account()
    except asyncio.TimeoutError:
        return {"ok": False, "latency_ms": _ms(started),
                "error": f"测试超时（>{TEST_TIMEOUT_S}s），通道可能未就绪或上游无响应"}
    except HTTPException as exc:
        return {"ok": False, "status": exc.status_code, "latency_ms": _ms(started),
                "error": _err_text(exc.detail)}
    except Exception as exc:
        return {"ok": False, "latency_ms": _ms(started), "error": str(exc)[:300]}

    latency_ms = _ms(started)
    try:
        payload = json.loads(resp.body)
    except Exception:
        return {"ok": False, "status": resp.status_code, "latency_ms": latency_ms,
                "error": "上游返回了无法解析的响应"}

    if resp.status_code >= 400 or payload.get("error"):
        err = payload.get("error")
        message = err.get("message") if isinstance(err, dict) else str(err)
        return {"ok": False, "status": resp.status_code, "latency_ms": latency_ms,
                "error": message or f"HTTP {resp.status_code}"}

    choices = payload.get("choices") or []
    message = (choices[0].get("message") or {}) if choices else {}
    content = message.get("content")
    if isinstance(content, list):  # 兼容分块 content
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    account = await _test_account_view(captured or want_account, pid, account_rows)
    return {
        "ok": True,
        "latency_ms": latency_ms,
        "provider": getattr(resp, "_buddy_provider_id", provider),
        "model": payload.get("model") or model,
        "content": (content or "").strip()[:600] or "(空回复)",
        "finish_reason": (choices[0].get("finish_reason") if choices else None),
        "usage": payload.get("usage") or {},
        "account": account["display"],
        "account_id": account["id"],
        # 没捕获到真实账号（单账号通道 / provider 没埋点）→ True，前端显示「自动选择」
        "account_auto": not account["id"],
    }


async def _test_account_view(account_id: str, pid: str,
                             rows: list[dict[str, Any]] | None = None) -> dict[str, str]:
    """把「实际用了哪个账号」收成前端能直接显示的脱敏视图（id 只回尾号）。

    昵称按 **该通道的账号快照** 查（``/ui/api/test/accounts`` 同一份）：快照里
    每个条目的 ``display`` 已经是「昵称 · 尾号」；查不到就只给尾号——不编名字。
    ``rows`` 给了就用（``ui_test`` 校验账号时刚读过的那份），省掉重复读快照。
    """
    aid = (account_id or "").strip()
    if not aid:
        return {"id": "", "display": ""}
    from buddy_proxy.core import test_account

    if rows is None:
        status = await _test_account_status(pid)
        rows = test_account.pick_display_rows((status or {}).get("accounts"))
    name = ""
    for row in rows:
        if row["id"] == aid:
            name = row["display"]
            break
    # 前端不再回传 id，只展示尾号；这里也不把完整 id 暴露出去。
    tail = aid[-test_account.TAIL_LEN:] if len(aid) > test_account.TAIL_LEN else aid
    return {"id": tail, "display": name or test_account.mask_account(aid)}
