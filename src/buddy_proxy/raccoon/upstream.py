"""小浣熊上游协议：请求构造、模型目录、积分余额。

## 协议形态

标准 OpenAI 兼容（``/api/web/llm/v2/chat/completions``），无 COSY 这类请求
签名；但需要绑定设备并携带 X-Client-* 头，否则 v2 可能触发 200108 风控。
``tool_calls``、``role=tool`` 回传与非流式 usage 都实测通过。

认证同时带 ``xhx_token``、Authorization 与 Cookie。

## 三个必须防的坑

1. **未知模型静默回落默认模型**：写错模型名，上游照样回 200，但换成默认
   模型了。请求前按目录校验（见 ``provider.forward``），回包首帧再比对
   ``model`` 回显——两层都要，只做一层仍会「问 A 答 B」。
2. **并发上限约 5**：第 6 个并发回 ``429 user_model_rate_limited``，且这是
   **账号×模型**的频率窗口，恢复中位数 25 分钟。所以要有每账号并发闸门
   （见 ``rate_limit``），不能靠上游 429 反馈。
3. **额度是积分不是 token**：每笔请求按模型倍率扣分（``0 = 限免``），与
   token 量无关。所以面板要显示积分与倍率，而不是 token 余额。

## 积分口径

上游分四个池（每日 / 奖励 / 月度 / 充值）。每日池：每天 00:00 发 300 分，
每份 7 天有效（最多累积 2100）。这是唯一会作废的余额，因此调度优先级要
看它——``daily_points`` 的剩余量决定这个号还能撑多久。
"""

from __future__ import annotations

import json
import logging
from typing import Any

log = logging.getLogger(__name__)

#: 上游端点（相对根地址）。
#:
#: **聊天必须走 v2，不能为了绕风控回切 v1。** 2026-11-27 同账号同模型对照：
#: v1 返回 200 和正常 usage，但请求前后余额差为 0、bills 没有新行；v2 返回
#: 200 后余额立即 -1，并生成对应 expense 流水。v1 是「能答但不计费」的陷阱。
#: v2 曾回 429/200108，补齐设备绑定与 X-Client-* 头后同账号实测已恢复 200。
#: 当前仍采用非流式上游 + 本地合成 SSE，避免同时改变已经稳定的流式出口。
CHAT_PATH = "/api/web/llm/v2/chat/completions"
CATALOG_PATH = "/api/web/llm/v2/model_catalog"
BALANCE_PATH = "/api/web/points/v1/balance"
#: 积分流水（``type=income`` 只留发放 = 资源包明细；``all`` 会混消费）
BILLS_PATH = "/api/web/points/v2/bills"

#: 网页应用首页。每日积分**真正入账**发生在「页面启动」这一事件上，
#: 不是登录本身（见 :func:`page_boot` 的说明）。
PAGE_HOME_PATH = "/work/home?lang=zh"
#: 页面启动时前端依次拉的几个接口（都幂等只读）。
AGREEMENT_PATH = "/api/iam/v1/products/work/agreement/check"
OFFICE_SETTING_PATH = "/api/web/office/v3/setting_info"
ONLINE_ACTIVITY_PATH = "/api/web/office/v3/online_activities/current"
#: 设备绑定：不绑的会话 ``trusted=false``，心跳恒 400，也不能延期。
BIND_DEVICE_PATH = "/api/web/auth/v1/devices_current_bind"
HEARTBEAT_PATH = "/api/web/auth/v1/devices_current_heartbeat"
#: 活动上报（埋点，幂等）。``machine_id`` 是官方 bundle 里写死的常量，
#: 照抄即可——服务端按它识别「真人客户端」。
METRICS_PATH = "/api/web/b/v1/m"
PAGE_MACHINE_ID = ("simulator-f31d2afc795804bbff66711fdc50fd44228798698e70"
                   "438c70d4ba1501b248b8")
SETTING_INFO_PATH = "/api/web/office/v3/setting_info"
USER_INFO_PATH = "/api/web/auth/v1/user_info"

#: 每日积分领取（2026-12-09 起，从 web bundle 里挖出来的两步流程）。
#: 第一步拿 ``claim_token`` 与当日 ``points``，第二步带验证码提交才真正入账。
DAILY_CLAIM_PREPARE_PATH = "/api/web/points/v2/daily-claim/prepare"
DAILY_CLAIM_SUBMIT_PATH = "/api/web/points/v2/daily-claim"

#: 模型 id 的命名空间前缀：上游目录里叫 ``sn-sensenova-6-8-flash``，
#: 归一键会剥掉 ``sn-``。对外统一保留 ``sn-`` 前缀，避免与其它通道的
#: ``sensenova-*`` 撞名（同名不同上游会让 model_order 选错）。
MODEL_PREFIX = "sn-"

#: 积分倍率为 0 的模型是**限免**，调度要优先选。
FREE_MULTIPLIER = 0.0


def build_headers(access_token: str, device_id: str = "") -> dict[str, str]:
    """上游请求头。

    **认证要同时给两种形态**（缺一个就 401）：

    * ``Authorization: Bearer <jwt>`` —— 必须。只发 ``xhx_token`` 时，
      ``/api/web/points/v1/balance`` 与 ``/api/web/office/v3/setting_info``
      一律回 ``401 {"code":200001,"message":"authorization_empty_error"}``。
      2026-11-23 实测踩过：账号登录成功、额度却一直显示「查询失败」。
    * ``Cookie: xhx_token=<jwt>`` —— 网页会话形态。部分接口（页面启动序列、
      设备绑定）按 cookie 认会话，带上更贴近真实浏览器。

    ``Origin`` / ``Referer`` / ``User-Agent`` 也带上：上游对「看起来像浏览器」
    的请求更宽容，这是成本最低的一层识别伪装（与 trae 缺 UA 吃 4011 同类）。

    ``device_id`` 给定时补上浏览器那组客户端头（``X-Client-Device-ID`` 等）。
    **模型调用必须带**：设备绑定成功后上游按设备认会话，聊天请求却不声明
    自己属于那台设备，等于「已绑定设备 + 一个不带设备标识的陌生会话在调
    模型」——正是 200108 风控要抓的形态（2026-11-23 实测根因）。
    """
    from .login import endpoint

    base = endpoint()
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/131.0.0.0 Safari/537.36"),
        "Origin": base,
        "Referer": f"{base}/",
        "Authorization": f"Bearer {access_token}",
        "xhx_token": access_token,
        "Cookie": f"xhx_token={access_token}",
    }
    if device_id:
        headers.update(client_headers(device_id, base))
    return headers


def client_headers(device_id: str, base: str) -> dict[str, str]:
    """浏览器客户端头（与 ``page_boot_requests`` 的 common 保持同一套值）。

    抽成函数是为了让「聊天」与「页面启动/绑定」用**完全一致**的设备指纹：
    两边不一致时上游会认为是两台设备，等于自己把绑定作废。
    """
    return {
        "Accept-Language": "zh-CN,zh;q=0.9",
        "X-Client-Platform": "web",
        "X-Client-Version": "156.0.0.0",
        "X-Client-Device-ID": device_id,
        "X-Raccoon-Language": "zh",
        "Origin": base,
        "Referer": f"{base}/work/home?lang=zh",
    }


def build_chat_body(body: dict[str, Any], *, model: str, stream: bool) -> dict[str, Any]:
    """把客户端请求整理成上游 chat 体。

    只做**必要**的整形，不重写协议：上游本身就是 OpenAI 形态，多改一处就多
    一处「问 A 答 B」的风险。具体只做两件事：

    1. 强制 ``model`` 为目录里的真名（客户端可能带 ``raccoon/`` 前缀）；
    2. ``stream`` 按调用方决定（不由客户端的 body 决定）。

    ⚠️ ``stream`` 目前**恒为 False**：所有上游请求都走非流式，客户端要流式由
    ``provider._synthesize_openai_stream`` 本地合成。v2 恢复计费后先保留这条
    已稳定的出口，不把「修计费」和「切原生 SSE」混成一次变更。因此
    ``stream_options.include_usage`` 那段现在走不到，但函数本身仍保留完整语义。
    """
    out = dict(body)
    out["model"] = model
    out["stream"] = bool(stream)
    if stream:
        opts = dict(out.get("stream_options") or {})
        opts["include_usage"] = True
        out["stream_options"] = opts
    else:
        out.pop("stream_options", None)
    return out


def normalize_model_id(raw: str) -> str:
    """目录里的上游模型名 → 对外 id（统一带 ``sn-`` 前缀）。

    上游目录里已经是 ``sn-xxx`` 形状；少数条目没有前缀，补上以保证对外
    命名一致（``/v1/models`` 里不会一半带前缀一半不带）。
    """
    name = str(raw or "").strip()
    if not name:
        return ""
    return name if name.startswith(MODEL_PREFIX) else f"{MODEL_PREFIX}{name}"


def parse_catalog(payload: Any) -> list[dict[str, Any]]:
    """上游模型目录 → 本通道的模型条目列表。

    ## 真实结构（2026-11-23 实测，别再猜）

    ``/api/web/llm/v2/model_catalog`` 返回的是**按分类分组**的形状::

        {"code": 0, "data": {"categories": [
            {"type": "chat", "default_model": "raccoon-090dd3",
             "models": [
               {"name": "sn-sensenova-6-8-flash-lite",
                "model_name": "sn-sensenova-6-8-flash-lite",
                "billing_effective_multiplier": 0,     # 0 = 限免
                "visible": true,
                "tags": ["general", "vision", ...],
                "params": {"context_window": 1000000, "max_tokens": 100000},
                "description": "Raccoon-Work", "display_description": "..."},
               ...
             ]},
        ]}}

    早期我按 ``data`` 是 list 写解析器，一个模型都取不出来——于是
    ``models.json`` 里那几个**手猜的名字**（``sn-deepseek-v4-1-flash``）
    被当真发了出去，上游回 ``100004 param model unsupport``。真实名字带
    版本后缀（``sn-deepseek-v4-1-flash-1017``），猜不出来。

    所以现在：**只信目录**，解析器同时兼容 list / categories 两种形状；
    ``visible=false`` 的条目（内部代号 ``raccoon-*``）不进对外列表。

    每个条目保留调度与展示需要的字段：

    * ``id`` / ``upstream``：对外名与上游真名（当前两者相同）
    * ``multiplier``：积分倍率（``0`` = 限免，调度优先选）
    * ``context_window`` / ``max_output``：上下文与输出上限
    * ``vision`` / ``reasoning``：能力标记（从 ``tags`` 读）
    """
    items: list[Any] = []
    if isinstance(payload, dict):
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        if isinstance(data, dict):
            cats = data.get("categories")
            if isinstance(cats, list):
                for cat in cats:
                    if isinstance(cat, dict) and isinstance(cat.get("models"), list):
                        items.extend(cat["models"])
            else:
                for key in ("models", "list", "catalog", "data"):
                    val = data.get(key)
                    if isinstance(val, list):
                        items = val
                        break
        elif isinstance(data, list):
            items = data
    elif isinstance(payload, list):
        items = payload
    if not isinstance(items, list):
        return []

    out: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        # 内部代号不对外：visible=false 的都是 raccoon-* 这类路由代号，
        # 用户选到它们只会拿到「unsupport」
        if it.get("visible") is False:
            continue
        raw_name = str(it.get("name") or it.get("model_name")
                       or it.get("model") or it.get("id") or "").strip()
        if not raw_name:
            continue
        mult = _first_number(it, ("billing_effective_multiplier", "multiplier",
                                  "billing_multiplier", "credit_multiplier", "rate"))
        if mult is None:
            mult = 1.0
        params = it.get("params") if isinstance(it.get("params"), dict) else {}
        tags = it.get("tags") if isinstance(it.get("tags"), list) else []
        tag_set = {str(t).lower() for t in tags}
        entry: dict[str, Any] = {
            "id": normalize_model_id(raw_name),
            "upstream": raw_name,
            "multiplier": float(mult),
            "free": float(mult) == FREE_MULTIPLIER,
            "description": str(it.get("display_description")
                               or it.get("description") or ""),
            "vision": "vision" in tag_set,
            "reasoning": "reasoning" in tag_set,
        }
        ctx = _first_number(params, ("context_window", "context_length", "max_context"))
        if ctx is None:
            ctx = _first_number(it, ("context_window", "context_length", "max_context"))
        if ctx:
            entry["context_window"] = int(ctx)
        max_out = _first_number(params, ("max_tokens", "max_output", "max_output_tokens"))
        if max_out is None:
            max_out = _first_number(it, ("max_output", "max_output_tokens"))
        if max_out:
            entry["max_output"] = int(max_out)
        out.append(entry)
    # 限免的排前面：调度按列表顺序取，省得每个调用点都再排一次
    out.sort(key=lambda e: (not e["free"], e["id"]))
    return out


def _first_number(obj: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    """按候选键取第一个数值字段（跳过 bool：``True`` 不是倍率）。"""
    for key in keys:
        val = obj.get(key)
        if isinstance(val, bool):
            continue
        if isinstance(val, (int, float)):
            return float(val)
        if isinstance(val, str):
            try:
                return float(val)
            except ValueError:
                continue
    return None


def parse_balance(payload: Any) -> dict[str, Any]:
    """积分余额 → 面板用的结构。

    上游四个池（每日 / 奖励 / 月度 / 充值），其中**每日池**是唯一会作废的，
    调度要看它。返回::

        {
          "credits": 1234.5,          # 可用总积分
          "daily_points": 300.0,      # 每日池剩余（会过期的那部分）
          "daily_limit": 2100.0,      # 每日池上限（7 天 × 300）
          "expire_at": 1795...,       # 最近一次过期时刻（epoch 秒）
          "pools": [...],             # 原始分池明细（面板展示用）
        }

    拿不到余额时返回空 dict（而不是编 0）：0 会被读成「没额度了」，
    与「查不到」是两回事。
    """
    if not isinstance(payload, dict):
        return {}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    out: dict[str, Any] = {}

    # 上游真实字段（2026-11-23 实测 /api/web/points/v1/balance）：
    #   available_points / daily_points / monthly_points / reward_points /
    #   topup_points / enterprise_topup_points / total_chargeable_points
    # 分池明细保留下来给面板展示——四个池的过期规则不同，合成一个数会误导。
    credits = _first_number(data, ("available_points", "credits", "total_credits",
                                   "balance", "available_credits", "points"))
    if credits is not None:
        out["credits"] = credits
    daily = _first_number(data, ("daily_points", "daily_credits", "daily_balance"))
    if daily is not None:
        out["daily_points"] = daily
    # 每日池上限：上游**不给**这个字段（只给当前剩余）。按官方规则「每天 300、
    # 每份 7 天有效」推上限 2100 —— 这是**规则推出来的**，不是瞎编的数，
    # 面板上会标注口径来源。
    limit = _first_number(data, ("daily_limit", "daily_max", "daily_total"))
    if limit is not None:
        out["daily_limit"] = limit
    for key, names in (
        ("monthly_points", ("monthly_points",)),
        ("reward_points", ("reward_points",)),
        ("topup_points", ("topup_points", "enterprise_topup_points")),
    ):
        val = _first_number(data, names)
        if val is not None:
            out[key] = val
    pools = data.get("pools") or data.get("windows")
    if isinstance(pools, list):
        out["pools"] = pools
    expire = data.get("expire_at") or data.get("next_expire_at")
    if isinstance(expire, (int, float)) and not isinstance(expire, bool):
        out["expire_at"] = float(expire)
    return out


def parse_bills(payload: Any) -> list[dict[str, Any]]:
    """积分发放流水 → 资源包列表（每笔独立到期）。

    这是**唯一能展示「我有几个资源包」的数据源**：``/points/v1/balance``
    只给各池的汇总剩余量，看不出包的数量、金额与到期时间。

    上游 ``/api/web/points/v2/bills?type=income`` 的条目形如::

        {
          "event_name": "每日积分发放",     # 人可读的事件名
          "biz_type": "daily_grant",        # 机器口径（daily_grant / reward_grant / …）
          "points": 300,                    # 这笔发了多少
          "created_at": "2026-11-23T01:24:58+08:00",
          "grant_at": "2026-11-23T00:00:00+08:00",
          "expire_at": "2026-11-29T23:59:59+08:00"   # 可能缺失（永不过期）
        }

    ``type=income`` 过滤掉消费流水——用 ``all`` 的话活跃账号的消费会把发放
    挤出条数窗口（参考实现实测过：60 条窗口里一条 grant 都看不到）。
    """
    if not isinstance(payload, dict):
        return []
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    out: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        points = _first_number(it, ("points", "amount", "value"))
        if points is None:
            continue
        out.append({
            "event": str(it.get("event_name") or it.get("biz_type") or "积分发放"),
            "biz_type": str(it.get("biz_type") or ""),
            "points": float(points),
            "grant_at": str(it.get("grant_at") or it.get("created_at") or ""),
            "expire_at": str(it.get("expire_at") or ""),
        })
    # 快到期的排前面（与「先烧将过期额度」的调度口径一致）
    out.sort(key=lambda e: (e["expire_at"] or "9999", e["grant_at"]))
    return out


#: 消耗明细（/points/v2/bills?type=expense）单页最大条数。实测 200 被截到 100。
_USAGE_LOGS_MAX_LIMIT = 100


def _iso_to_epoch(value: str) -> float | None:
    """上游 ISO 时间串 → epoch 秒；解析不了返回 None（别抛，流水行缺时间就空着）。

    上游带 ``+08:00`` 偏移；万一没有就按 +08:00 补（与 ``has_daily_grant_today``
    同一口径），不要落到本机时区。
    """
    from datetime import datetime, timedelta, timezone
    text = (value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
    return dt.timestamp()


def parse_usage_logs(payload: Any) -> tuple[list[dict[str, Any]], bool, str | None]:
    """解析 ``/points/v2/bills?type=expense`` 响应 → 归一化消耗行 + 分页游标。

    上游用 cursor 分页（无 total）：``data.has_more`` / ``data.next_cursor``，
    下一页请求把 ``cursor=<next_cursor>`` 带上。本函数只解析一页；翻页由调用
    方（UI 路由）持游标。

    返回 ``(rows, has_more, next_cursor)``。
    """
    if not isinstance(payload, dict):
        return [], False, None
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    items = data.get("items") if isinstance(data, dict) else None
    rows: list[dict[str, Any]] = []
    if isinstance(items, list):
        for it in items:
            if not isinstance(it, dict):
                continue
            pts = _first_number(it, ("points", "amount", "value"))
            created = str(it.get("created_at") or "")
            rows.append({
                # points 是带符号的（消耗为负），展示取绝对值
                "credits": abs(float(pts)) if pts is not None else None,
                "currency": "credits",
                "event": str(it.get("event_name") or it.get("biz_type") or ""),
                "biz_type": str(it.get("biz_type") or ""),
                "client": str(it.get("client_type") or ""),
                "time_raw": created,
                # 统一给前端 unix 秒（前端按本地时区格式化，hover 看完整秒）
                "ts": _iso_to_epoch(created),
                "bill_id": str(it.get("bill_id") or ""),
                "biz_id": str(it.get("biz_id") or ""),
                # 预览：上游 expense 流水不带用户 prompt，用事件名占位，别空着
                "preview": str(it.get("event_name") or "消耗"),
            })
    has_more = bool(data.get("has_more")) if isinstance(data, dict) else False
    cursor = data.get("next_cursor") if isinstance(data, dict) else None
    return rows, has_more, (str(cursor) if cursor else None)


def parse_setting_balance(payload: Any) -> dict[str, Any]:
    """从 ``setting_info`` 兜底读积分（``/points/v1/balance`` 回 403 时用）。

    这条兜底路径读不到 ``daily_points``——上游在那里不给分池信息。所以只
    返回 ``credits``，面板只显示总积分、不显示每日池（而不是编一个）。
    """
    if not isinstance(payload, dict):
        return {}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    out: dict[str, Any] = {}
    credits = _first_number(data, ("credits", "points", "balance",
                                   "available_credits"))
    if credits is not None:
        out["credits"] = credits
    return out


def page_headers(access_token: str, device_id: str, base: str) -> dict[str, str]:
    """页面 / 签到类请求的公共头（认证双形态 + 浏览器指纹）。

    抽出来是因为每日领取的 prepare/submit 必须和页面启动用**完全同一套**头：
    上游按设备认会话，两套头等于两台设备（与 :func:`client_headers` 同理）。
    """
    base = base.rstrip("/")
    return {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/131.0.0.0 Safari/537.36"),
        "Cookie": f"xhx_token={access_token}",
        "xhx_token": access_token,
        # 与聊天请求共用同一套客户端头：两边不一致上游会当两台设备，
        # 等于自己把绑定作废（见 client_headers 的说明）。
        **client_headers(device_id, base),
    }


def page_boot_requests(access_token: str, device_id: str,
                       base: str) -> list[tuple[str, str, dict[str, str], Any]]:
    """「页面启动」序列的请求清单（顺序与真实浏览器一致）。

    ## 这串请求现在**不负责签到**

    2026-12-09 起上游把每日积分改成了**独立的领取流程**：先 ``prepare`` 拿
    ``claim_token``，再带阿里云验证码 ``submit``（见 :func:`daily_claim_requests`）。
    只把页面打开走一遍不再发分——当天的 ``daily_grant`` 不会出现，签到会一直
    显示「尚未到账」。本串保留是因为它仍是「真人客户端在线」的低成本信号
    （设备绑定/心跳是聊天与风控信任的基础），签到前顺手跑一次没坏处。

    历史背景（2026-11-19 实测）：当时每日 300 分确实挂在「页面启动」上，
    只做 login + bind 的会话 ``trusted`` 虽为 true，当天也不发分。

    所以这里走的是把浏览器打开 ``/work/home`` 时那串请求：

    1. 首页 HTML（SSR 侧才看得到浏览器会话，是真正的「页面加载」事件）；
    2. 页面启动的三个 XHR（协议确认 / office 设置 / 在线活动）；
    3. 设备绑定 + 心跳（把会话变成 trusted，同日才认「登录过」）；
    4. 活动上报（埋点，``machine_id`` 用官方常量）。

    全部幂等只读，**尽力而为**：单步失败不影响其它步，也不该把签到判负——
    是否到账以流水为准（见 ``has_daily_grant_today``）。

    返回 ``[(method, url, headers, json_body_or_None), ...]``，由调用方执行。
    """
    base = base.rstrip("/")
    common = page_headers(access_token, device_id, base)
    html_headers = dict(common)
    html_headers["Accept"] = "text/html"
    return [
        ("GET", f"{base}{PAGE_HOME_PATH}", html_headers, None),
        ("GET", f"{base}{AGREEMENT_PATH}", common, None),
        ("GET", f"{base}{OFFICE_SETTING_PATH}", common, None),
        ("GET", f"{base}{ONLINE_ACTIVITY_PATH}", common, None),
        ("POST", f"{base}{BIND_DEVICE_PATH}", common,
         bind_device_body(device_id)),
        ("POST", f"{base}{HEARTBEAT_PATH}", common,
         {"client_device_id": device_id, "client_platform": "web"}),
        ("POST", f"{base}{METRICS_PATH}", common, {
            "common_header": {"client_agent": common["User-Agent"],
                              "machine_id": PAGE_MACHINE_ID},
            "metrics": [{"metric_type": "event",
                         "event": {"event_name": "activity"}}],
        }),
    ]


def daily_claim_prepare(access_token: str, device_id: str,
                        base: str) -> tuple[str, str, dict[str, str], Any]:
    """每日领取第一步：``(method, url, headers, body)``，POST 空对象。

    返回体里有 ``claim_token``（提交时原样带回）与当日 ``points``。
    上游对「今天已领」的行为不是直接拒绝，而是拒绝提交——所以判「是否已领」
    仍以流水为准，这一步只拿 token。
    """
    base = base.rstrip("/")
    return ("POST", f"{base}{DAILY_CLAIM_PREPARE_PATH}",
            page_headers(access_token, device_id, base), {})


def daily_claim_submit(access_token: str, device_id: str, base: str,
                       claim_token: str, captcha_param: str) -> tuple[str, str, dict[str, str], Any]:
    """每日领取第二步：带上一步的 ``claim_token`` 与已通过的验证码参数提交。

    上游对提交这段的判定是靠服务端校验 ``captcha_param``（阿里云验证码
    ``captchaVerifyParam``）。参数无效时回业务码 1000201（captchaInvalid）。

    **空串会先被通用校验拦下**（100000 request_body_error，表单整体被判空），
    根本到不了验证码那一步——所以探测无效验证码时必须给个非空占位串。
    """
    base = base.rstrip("/")
    return ("POST", f"{base}{DAILY_CLAIM_SUBMIT_PATH}",
            page_headers(access_token, device_id, base),
            {"claim_token": claim_token,
             "captcha_param": captcha_param or "invalid"})


def bind_device_body(device_id: str) -> dict[str, Any]:
    """设备绑定的请求体（字段名与枚举值都是**上游契约**，改一个就绑不上）。

    2026-11-23 排查「账号频繁被判异常调用（200108）」时挖出来的根因：
    原来这里发的是 ``{"device_id": ...}``，而上游要的是 ``client_device_id``
    ——绑定请求**一直返回 400**，设备从未真正绑上，``user_info`` 里始终是
    ``trusted: false / bound: false / reason: session_without_bound_device``。

    也就是说：所有模型调用都来自一个**未绑定设备的会话**。上游对这类会话
    的容忍度很低，累积一定调用量后就会整号风控（``200108 系统检测到当前
    账号存在异常调用``），且冷却时间越来越长。这才是「新号用一阵就被风控」
    的原因，与并发/频率无关（实测触发时在途并发只有 2，远低于上限 5）。

    字段是逐个试出来的：上游对缺参一次只报一个
    （``param client_device_id empty`` → ``..._source`` → ``client_platform``
    → ``client_version`` → ``device_name`` → ``os`` → ``os_version``
    → ``application`` → ``push_permission``）。全部补齐后返回
    ``{"code":0,"data":{"device_id":"dev..."}}``，随后 ``trusted`` 变 true。

    枚举值的坑：``push_permission`` 只认 ``denied``（``default``/``granted``
    等一律 ``invalid_push_endpoint``）；``os_version`` 必须是版本号格式
    （``15.5``，写 ``web`` 会 ``format invalid``）。
    """
    return {
        "client_device_id": device_id,
        "client_device_id_source": "web",
        "client_platform": "web",
        "client_version": "156.0.0.0",
        "device_name": "MacBook Pro",
        "os": "macOS",
        "os_version": "15.5",
        "application": "web",
        # 只认 denied：见上面的枚举说明
        "push_permission": "denied",
    }


def has_daily_grant_today(bills: list[dict[str, Any]], *,
                          now: float | None = None) -> bool:
    """今天有没有 ``daily_grant`` 发放（签到**唯一可信的判据**）。

    为什么只看流水不看 HTTP 200：上游对重复操作回 200 但余额不动（「假成功」）。
    流水是账本，账本上有这笔才算到账。

    时区按 **+08:00**（上游的 ``grant_at`` 就是这个时区）。用「本地日期」比
    「距今 24 小时」准：跨零点后昨天那笔不该再算今天的。
    """
    from datetime import datetime, timedelta, timezone

    tz = timezone(timedelta(hours=8))
    now_dt = datetime.fromtimestamp(now, tz) if now else datetime.now(tz)
    today = now_dt.date()
    for bill in bills or []:
        if str(bill.get("biz_type") or "") != "daily_grant":
            continue
        stamp = str(bill.get("grant_at") or "")
        try:
            dt = datetime.fromisoformat(stamp)
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        if dt.astimezone(tz).date() == today:
            return True
    return False


def next_daily_reset_epoch(*, now: float | None = None) -> int:
    """下一次每日积分发放时刻（次日 00:00 +08:00，epoch 秒）。

    上游没有「下次刷新」字段，但规则是每天 00:00 发——按这个推断。界面会标注
    ``next_ts_source="inferred"``，不把它说成上游契约。
    """
    import time as _time
    from datetime import datetime, timedelta, timezone

    tz = timezone(timedelta(hours=8))
    now_dt = datetime.fromtimestamp(now if now is not None else _time.time(), tz)
    tomorrow = (now_dt + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    return int(tomorrow.timestamp())


def model_echo_matches(chunk: dict[str, Any], expected: str) -> bool:
    """流式首帧的 ``model`` 回显是否与请求一致（防「静默回落默认模型」）。

    上游对未知模型不报错，直接换默认模型回 200——这是最阴的一类失败：
    客户端以为拿到了 A 的答案，实际是 B 答的。所以首帧必须比对。

    回显缺失时返回 ``True``（不阻断）：不是所有版本都回显 model，缺失不代表
    换了模型；有回显且不一致才是硬证据。
    """
    if not isinstance(chunk, dict):
        return True
    got = str(chunk.get("model") or "").strip()
    if not got:
        return True
    exp = str(expected or "").strip()
    if not exp:
        return True
    # 上游可能回显带前缀/不带前缀两种形态，统一归一后比较
    return normalize_model_id(got).lower() == normalize_model_id(exp).lower()


def sse_lines(text: str) -> list[str]:
    """把一段 SSE 文本切成 data 行（调试/测试用）。"""
    out: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            out.append(line[5:].strip())
    return out


def parse_sse_json(line: str) -> dict[str, Any] | None:
    """解析一行 SSE data；不是合法 JSON 对象返回 None。"""
    try:
        obj = json.loads(line)
    except (ValueError, TypeError):
        return None
    return obj if isinstance(obj, dict) else None
