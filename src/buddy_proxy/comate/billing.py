"""Comate 官方消耗明细与积分余额（网页登录 Cookie 通道）。

## 这两个接口确实存在（2026-12-03 从官网个人中心 bundle 提取，并实测鉴权）

``https://comate.baidu.com`` 个人中心的「积分使用情况 / Agent 使用情况」由两条
接口喂（打包前的源码见 ``_next/static/chunks/879-*.js``）：

    GET /api/user/agent/balance                                  # 各积分池余额
    GET /api/user/agent/usage?start=&end=&pageNum=&pageSize=      # 逐笔消耗流水

``usage`` 的 ``data.content[]`` 每行带 ``createTime`` / ``type`` /
``promptTokens`` / ``completionTokens`` / ``cacheReadTokens`` /
``cacheWriteTokens`` / ``mode`` / ``usedCount``——``usedCount`` 就是这一笔真实
扣掉的积分。``balance`` 的 ``data`` 按 ``seatPoints`` / ``addonPoints`` /
``giftPoints`` / ``standalonePackPoints`` 四个池各给 ``totalPoints`` /
``usedPoints`` / ``availablePoints``。

## 为什么不能拿 CLI License 调

实测（本机真账号，2026-12-03）：把 provider 自己那套 ``login-name`` /
``Uuap-login-name`` 头套到这两个 endpoint 上，两个都回

    {"status":"UNAUTHORIZED","message":"没有授权!","data":null}

而同一次请求里 ``/api/openapi/v3/agent/daily_cost`` 仍是 200（虽然 ``data:null``）。
也就是说这两条走的是**百度网页登录态（cookie）**，不是 Agent License。官方
CLI 自己也只封装了 ``daily_cost``（``fetchSaasUserQuota``），从没调过这两条。

所以本模块只在拿到网页 cookie 时才工作；没有就返回 ``None``，调用方显示
「不可查询」，**绝不编一个 0**——把「查不到」画成「已用完」是这个通道被用户
投诉过一次的原始 bug。
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from .client import BASE_URL
from .credentials import comate_state_dir

log = logging.getLogger(__name__)

BALANCE_PATH = "/api/user/agent/balance"
USAGE_PATH = "/api/user/agent/usage"

#: 网页接口的 RTT 实测 ~200-600ms，与额度查询共用 15s 上限即可。
_TIMEOUT_S = 15.0
#: 余额/流水的面板缓存：额度页 30s 刷一次，缓存比它短一点不会读到明显过期值。
_CACHE_TTL_S = 25.0
#: 失败退避：没 cookie / 上游 401 时别每 30s 重打一次公网。
_FAIL_BACKOFF_S = 120.0

#: 拿不到网页登录态时的可操作提示（面板与 CLI 共用，不出现秘密）。
MISSING_COOKIE_HINT = (
    "官方消耗明细走网页登录 Cookie：请登录 comate.baidu.com 个人中心，"
    "从开发者工具复制 Cookie 后粘贴保存（License 本身查不到明细）。"
)

_cache: dict[str, tuple[float, Any]] = {}
#: path -> (退避截止时刻, 失败原因)。带原因是为了让面板说得出「Cookie 被拒了」
#: 还是「这次网络抖了」——只回「不可查询」用户不知道该去重取 Cookie 还是等一等。
_fail_until: dict[str, tuple[float, str]] = {}


def _cookie_path():
    return comate_state_dir() / "web_cookie.json"


def load_web_cookie() -> str:
    """``COMATE_WEB_COOKIE`` 优先，其次本机保存值。只返回值本身，不记录。"""
    env = os.environ.get("COMATE_WEB_COOKIE", "").strip()
    if env:
        return env
    try:
        data = json.loads(_cookie_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    value = data.get("cookie") if isinstance(data, dict) else None
    return value.strip() if isinstance(value, str) else ""


def save_web_cookie(cookie: str) -> bool:
    """0600 落盘；空串等同删除。返回是否还有可用值。"""
    value = str(cookie or "").strip()
    path = _cookie_path()
    if not value:
        clear_web_cookie()
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    # 先按 0600 建临时文件再 replace：避免「先 chmod 后写」之间被读到明文。
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"cookie": value}, handle)
    os.replace(tmp, path)
    _cache.clear()
    _fail_until.clear()
    return True


def clear_web_cookie() -> None:
    try:
        _cookie_path().unlink()
    except OSError:
        pass
    _cache.clear()
    _fail_until.clear()


def reset_cache() -> None:
    """外部改了 Cookie 或想让下一次面板刷新立刻重查时调用。"""
    _cache.clear()
    _fail_until.clear()


def _fail_reason(path: str) -> str:
    """当前生效的失败原因（已过退避窗口就不报）。"""
    hit = _fail_until.get(path)
    if not hit or hit[0] <= time.monotonic():
        return ""
    return hit[1]


def cookie_status() -> dict[str, Any]:
    """面板用：只说有没有、有没有被拒，不回显 cookie 本身。"""
    present = bool(load_web_cookie())
    reason = _fail_reason(BALANCE_PATH) or _fail_reason(USAGE_PATH)
    return {
        "present": present,
        "source": "env" if os.environ.get("COMATE_WEB_COOKIE", "").strip() else ("state" if present else ""),
        # 过期与被拒要能区分出来：前者用户去重取 Cookie 就能修好，后者可能只是
        # 那一刻网络抖动，退避过去会自愈。
        "expired": reason == "unauthorized",
        "reason": reason,
    }


def _headers(cookie: str) -> dict[str, str]:
    # 官方前端 ``a8`` 只发 Content-Type + Accept-Language；cookie 由浏览器自动带。
    # Referer 在网关侧补上，让来源看起来像个人中心页面而不是裸客户端。
    return {
        "Cookie": cookie,
        "Accept-Language": "zh-CN,zh",
        "Content-Type": "application/json",
        "Referer": f"{BASE_URL}/zh/user",
    }


def _get(path: str, params: dict[str, Any] | None = None) -> Any | None:
    """打一条网页接口并解包 ``{status:"OK", data:...}``；任何失败都返回 None。"""
    cookie = load_web_cookie()
    if not cookie:
        return None
    now = time.monotonic()
    hit = _fail_until.get(path)
    if hit and hit[0] > now:
        return None
    try:
        with httpx.Client(base_url=BASE_URL, timeout=_TIMEOUT_S) as http:
            response = http.get(path, params=params or {}, headers=_headers(cookie))
    except (httpx.HTTPError, OSError):
        _fail_until[path] = (now + _FAIL_BACKOFF_S, "network")
        log.warning("comate web billing request failed: %s", path)
        return None
    if response.status_code in (401, 403):
        # cookie 过期：退避一阵，别每个面板周期都打一次。
        _fail_until[path] = (now + _FAIL_BACKOFF_S, "unauthorized")
        log.warning("comate web cookie rejected: %s", path)
        return None
    if response.status_code >= 400:
        _fail_until[path] = (now + _FAIL_BACKOFF_S, "http")
        return None
    try:
        payload = response.json()
    except ValueError:
        _fail_until[path] = (now + _FAIL_BACKOFF_S, "bad_json")
        return None
    if not isinstance(payload, dict):
        return None
    # 未登录时上游仍回 HTTP 200，靠 status 字段区分——只看 200 会把
    # UNAUTHORIZED 当成「余额为 0」，正是要避免的谎报。
    if str(payload.get("status") or "").upper() != "OK":
        status = str(payload.get("status") or "").upper()
        _fail_until[path] = (now + _FAIL_BACKOFF_S,
                             "unauthorized" if status == "UNAUTHORIZED" else "status")
        return None
    _fail_until.pop(path, None)
    data = payload.get("data")
    return data if isinstance(data, (dict, list)) else None


def _cached(key: str, compute) -> Any:
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and now - hit[0] < _CACHE_TTL_S:
        return hit[1]
    value = compute()
    # 失败结果不缓存整段 TTL：cookie 刚补上时应当立刻生效。
    if value is not None:
        _cache[key] = (now, value)
    return value


def fetch_balance() -> dict[str, Any] | None:
    """各积分池余额；拿不到网页登录态返回 None（不是空 dict）。"""
    return _cached("balance", lambda: _normalize_balance(_get(BALANCE_PATH)))


def _points_triplet(node: Any) -> dict[str, float] | None:
    if not isinstance(node, dict):
        return None
    out: dict[str, float] = {}
    for key in ("totalPoints", "usedPoints", "availablePoints"):
        value = node.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            out[key] = float(value)
    return out or None


def _normalize_balance(data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    pools: dict[str, dict[str, float]] = {}
    for key in ("seatPoints", "addonPoints", "giftPoints", "standalonePackPoints"):
        triplet = _points_triplet(data.get(key))
        if triplet:
            pools[key] = triplet
    if not pools:
        return None
    return {"pools": pools,
            "next_update": str(data.get("seatPointsNextUpdate") or "")}


def _parse_ts(value: Any) -> float | None:
    """``createTime`` → 时间戳；只有日期没有时分秒时返回 None。

    为什么按 **+08:00 固定解析**而不是本地时区：上游回的是北京时间业务时间。
    用 ``datetime.strptime(...).timestamp()`` 会按本机时区解释，在非 +08:00 的
    机器上整体偏移几小时，于是日志认领**全部落空**——表现成「有 Cookie 但积分
    列恒为 —」，不报错、极难查。固定偏移与机器无关，这才是可复现的口径。

    为什么日期粒度返回 None：那样一批流水会全挤在当天 0 点，时间戳认领会把它
    们任意指派给当天头几条请求——错得看不出来，比留空更糟。
    """
    text = str(value or "").strip()
    if not text or ":" not in text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text[:19], fmt).replace(
                tzinfo=timezone(timedelta(hours=8))).timestamp()
        except ValueError:
            continue
    return None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _normalize_row(row: Any) -> dict[str, Any] | None:
    if not isinstance(row, dict):
        return None
    used = _number(row.get("usedCount"))
    if used is None:
        return None
    return {
        "ts": _parse_ts(row.get("createTime")),
        "create_time": str(row.get("createTime") or ""),
        "type": str(row.get("type") or ""),
        "model": str(row.get("mode") or ""),
        "used": used,
        "prompt_tokens": int(_number(row.get("promptTokens")) or 0),
        "completion_tokens": int(_number(row.get("completionTokens")) or 0),
        "cache_read_tokens": int(_number(row.get("cacheReadTokens")) or 0),
        "cache_write_tokens": int(_number(row.get("cacheWriteTokens")) or 0),
    }


def _fetch_usage_page(start: str, end: str, page_num: int, page_size: int) -> dict[str, Any] | None:
    data = _get(USAGE_PATH, {"start": start, "end": end,
                             "pageNum": page_num, "pageSize": page_size})
    return data if isinstance(data, dict) else None


def fetch_usage_records(start_ts: float, end_ts: float, *, page_size: int = 100,
                        max_pages: int = 3) -> list[dict[str, Any]] | None:
    """逐笔消耗流水（时间窗内，自动翻页）。

    ``max_pages`` 刻意压得很小（默认 3）：日志页只问「这一页时间跨度」，而每页
    都是一次公网往返。翻到上限还没取全时**返回 None**，不是返回半份——半份结果
    会让「官方还有几页没拉到」在界面上表现成「这些请求确实没花钱」，正是这个
    模块反复要避免的谎报。调用方会把没认领到的行继续显示为「—」。

    返回 ``None`` 同样表示查不到（未登录 / 上游异常 / 没翻完），与「这窗口内
    没有消耗」的空列表严格区分。
    """
    # 时间窗按 +08:00 切日：上游按北京时间记账，用本机时区切会跨错日。
    tz = timezone(timedelta(hours=8))
    start = datetime.fromtimestamp(start_ts, tz).strftime("%Y-%m-%d")
    end = datetime.fromtimestamp(end_ts, tz).strftime("%Y-%m-%d")
    rows: list[dict[str, Any]] = []
    seen = 0
    total: int | None = None
    for page in range(max_pages):
        data = _fetch_usage_page(start, end, page, page_size)
        if data is None:
            return None
        content = data.get("content")
        if not isinstance(content, list):
            return None
        for item in content:
            row = _normalize_row(item)
            if row is not None:
                rows.append(row)
        seen += len(content)
        if total is None:
            value = data.get("totalElements")
            total = int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
        if not content or (total is not None and seen >= total):
            return rows
    # 翻到上限仍未取全：不完整，宁可说「查不到」。
    return None


def usage_records_cached(start_ts: float, end_ts: float) -> list[dict[str, Any]] | None:
    """日志页用：窗口按天对齐后缓存，避免每翻一页都重打公网。

    缓存键也按 +08:00 切日，与请求参数同一口径——两边不一致会出现「同一个键
    对应不同时间窗」的串味缓存。
    """
    tz = timezone(timedelta(hours=8))
    lo = datetime.fromtimestamp(start_ts, tz).strftime("%Y-%m-%d")
    hi = datetime.fromtimestamp(end_ts, tz).strftime("%Y-%m-%d")
    return _cached(f"usage:{lo}:{hi}",
                   lambda: fetch_usage_records(start_ts, end_ts))
