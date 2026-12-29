"""账号 id → 当前显示名。

日志里落库的是**稳定 id**，名字在展示端实时解析——这样改名后所有历史日志行
跟着用新名字，而不是冻结成写入时的字符串。

两个消费方共用这一份表：

* ``/ui/api/logs``（Web 日志页「通道」列的括号）
* ``buddy logs``（CLI 的「按账号」与明细表）

放 ``core`` 而不是任一侧，是因为它们原本各写一套：CLI 直接把 id 截断显示，
Web 有一张表但漏了通道，于是同一个账号在日志页和额度页显示成两个东西
（2026-11-29 用户：「写的账号，跟额度里标的名字都对不上」）。共用一份能保证
「额度页叫什么，日志就显示什么」，也不会再出现某一侧单独漏掉某个通道。

**不在日志写入侧做解析**：那会把名字冻结在写日志的那一刻，改名后历史行说谎。
"""

from __future__ import annotations

import importlib
import time
from typing import Any, Callable

#: 有多账号、且往日志 ``account`` 字段写 id 的通道。取值是能拿到
#: ``accounts_status()`` 的模块路径后缀。
#:
#: 大多数通道把它放在 ``failover.py``（纯本地读 index.json，不触网），
#: **inkstone 是例外**——它在 ``credentials.py``，因为书生的账号就是凭据本身
#: （每条记录一个 session + 套餐），没有单独的 failover 层。早期实现只扫
#: ``failover``，于是书生的日志永远只显示 ``24000318`` 这种 id。
_SOURCES = (
    "codebuddy_provider.failover",
    "agy_safe.profiles",
    "trae.failover",
    "antigravity.failover",
    "qoder.failover",
    "kimi.failover",
    "codex.failover",
    "copilot.failover",
    "raccoon.failover",
    "inkstone.credentials",
    "doubaowork.credentials",
)

#: 名字解析结果的缓存时长。各通道的 ``accounts_status`` 都是本地文件读取，
#: 但日志页每翻一页都会调一次，缓存能省掉重复 IO；改名最多延迟这么久可见。
NAME_TTL_S = 60.0

#: 缓存按**来源集合**分键。测试会注入假通道，若共用一份缓存就会串味
#: （假通道的名字漏进默认表）；分键后两者各自在 TTL 内命中。
_cache: dict[tuple[str, ...], tuple[float, dict[str, str]]] = {}


def _display_name(account: dict[str, Any]) -> str:
    """账号条目的优先展示名：alias > nickname > name > email > label。

    ``label`` 放最后：它是书生那类通道的原生字段，含义与 name 相同但没有
    alias 概念，其它通道不提供。
    """
    return str(
        account.get("alias")
        or account.get("nickname")
        or account.get("name")
        or account.get("email")
        or account.get("label")
        or ""
    )


def source_modules() -> tuple[str, ...]:
    """通道模块名的默认集合（``<channel>.failover`` 形式）。

    ``inkstone`` 是 ``credentials``：书生的账号就是凭据本身，没有单独的
    failover 层。要在默认表里补通道，改这里。
    """
    return _SOURCES


def account_name_map(
    sources: tuple[str, ...] | None = None,
    extra: tuple[Callable[[], dict[str, str]], ...] | None = None,
) -> dict[str, str]:
    """账号 id → 当前显示名（跨通道全局表；id 是 UUID/数字短 id，不会跨通道撞）。

    解析不到的值不进表，调用方原样显示原始值：trae 历史行写的是**当时**的
    alias，无法映射回 id，只能如实显示旧名；已删号同理。

    单个通道抛错（凭据目录损坏等）只跳过它，不拖垮整张表。
    """
    global _cache
    key = sources if sources is not None else _SOURCES
    now = time.monotonic()
    ts, cached = _cache.get(key, (0.0, {}))
    if now - ts < NAME_TTL_S and cached:
        return cached

    out: dict[str, str] = {}
    for mod_path in key:
        try:
            status = importlib.import_module(f"buddy_proxy.{mod_path}").accounts_status()
        except Exception:
            continue
        for account in (status or {}).get("accounts") or []:
            if not isinstance(account, dict):
                continue
            aid = account.get("id")
            display = _display_name(account)
            # 名字 == id 时不必进表：解析结果与原始值相同，进表只是白占内存，
            # 还会让「解析到名字」和「没解析到」在调用方看起来一样。
            if aid and display and display != str(aid):
                out[str(aid)] = display

    # 额外来源由调用方注入（见 ``extra``）。Trae PAT 就走这条路：它的显示名是
    # 「PAT #序号（profile id）」这种拼出来的形式，且拿它的函数在 ``trae.pat``
    # 而不是 ``trae.failover``——**core 不该 import 具体通道**（会破坏分层，
    # 并被 tests/test_module_boundaries.py 拦住）。让知道 trae 的那一层提供数据，
    # core 只负责合并。
    for extra_source in extra or ():
        try:
            entries = extra_source()
        except Exception:
            continue
        for aid, display in (entries or {}).items():
            if aid and display:
                out[str(aid)] = str(display)

    _cache[key] = (now, out)
    return out


def display_account(account_id: Any, name_map: dict[str, str] | None = None) -> str:
    """单个 id 的展示名；解析不到返回原值。"""
    key = str(account_id or "")
    if not key:
        return ""
    return (name_map if name_map is not None else account_name_map()).get(key, key)


def reset_cache() -> None:
    """清掉缓存（测试用，也供改名后立即刷新的调用方使用）。"""
    _cache.clear()