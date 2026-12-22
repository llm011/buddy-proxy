"""管理 UI：通道接口共用的工具函数。

从 ``web/ui/channels.py`` 拆分而来，避免各通道模块与主模块循环导入。
"""

from __future__ import annotations

import logging

from fastapi import HTTPException, Request

log = logging.getLogger(__name__)


def _ensure_local(request: Request) -> None:
    """本机管理接口守卫（转发到 ``channels._ensure_local``）。

    为什么要转发而不是各模块直接 import：测试 monkeypatch
    ``channels._ensure_local`` 来跳过鉴权，各模块各自 import 会让 patch 失效。
    统一从这里走，主模块上的 patch 才能覆盖所有通道接口。
    """
    from .. import channels as _channels

    _channels._ensure_local(request)


def _invalidate_quota_cache(provider_id: str) -> None:
    """账号写操作（reorder/rename/delete）后作废该通道的额度缓存。

    ``quota_epoch`` 自 2026-12-04 起**只按账号 id 集合**算指纹、不含顺位
    （否则管理页每点一次 ▲▼ 整个通道的额度都会掉成冷缓存重打上游）。
    代价是「换顺位」不再自动作废旧快照——而额度条目的 ``#N`` 是按顺位编的，
    旧快照会把条目画回原位。所以由写接口自己显式作废：只有真正改了顺位的
    那一次点击会重查，60s 轮询 / 切页签 / 别的通道的写操作都不受影响。
    rename 不改顺位，但账号名在额度条目里（前端按快照回填），一并作废。
    """
    # get_state() 在 proxy 未初始化时会抛 503（单测直连 app、未走 startup）；
    # 作废缓存是附带优化，拿不到 state 就跳过，不能把写操作一起带崩。
    # 延迟从 channels 模块取：测试 monkeypatch channels.get_state，直接 import
    # 会让 patch 失效（拆模块前测试就是这么打的补丁）。
    from .. import channels as _channels
    try:
        manager = getattr(_channels.get_state(), "benefits", None)
    except Exception:  # noqa: BLE001 - 未初始化：没有缓存可作废
        return
    if manager is not None and hasattr(manager, "invalidate_quota"):
        try:
            manager.invalidate_quota(provider_id)
        except Exception:  # noqa: BLE001 - 作废失败只影响新鲜度，不挡写操作
            log.warning("作废 %s 额度缓存失败", provider_id, exc_info=True)


def _invalidate_after_write(provider_id: str) -> None:
    """写接口（order/rename/delete）的第一步：作废该通道额度缓存。

    ``test_account_write_invalidates_quota`` 按源码扫「路由函数体第一条语句」，
    所以写接口统一以这一行为开头——重排路由真的要重查（见
    :func:`_provider_quota_after_write`），调用它即可，别在这里也作废。
    """
    _invalidate_quota_cache(provider_id)


async def _provider_quota_after_write(provider_id: str, *, refresh: bool = False) -> dict:
    """作废该通道额度缓存；``refresh=True`` 时再重查一次，返回该通道的新条目。

    卡片顺序和「通道 #N」都来自额度快照（条目按顺位编号），所以重排接口的
    响应必须带上**重查后**的快照，前端重绘才真的换位——只返回账号状态的话，
    用户看到的是「toast 说调整了但位置没动」（2026-12-14 实报）。rename/
    delete 默认只作废不重查：名字由账号快照回填。不过 codebuddy 的 delete
    也传 ``refresh=True``：删号后额度条目里还留着该账号的块，前端要就地换掉
    面板就得靠响应带回的新快照，不能为这一下整页 refreshAll（其余通道的
    delete 仍只返回账号状态，前端老路径 refreshAll）。

    重排路由在第一步调用 ``_invalidate_after_write``，拿到账号状态后再调用本
    函数（这里再作废一次是幂等空操作）——账号重排是本地磁盘操作，几百毫秒就
    完，没必要等完上游额度查询才开始。

    重查失败不抛：作废/重查只是附带优化，不能把已经成功的写操作变成 500。
    也**不要**给 accounts 的 GET 加作废：那样 30s 轮询会让每次点击都掉成冷
    缓存、同步等全部上游（最慢几十秒）。
    """
    from .. import channels as _channels

    try:
        state = _channels.get_state()
    except Exception:  # noqa: BLE001 - 未初始化（单测直连 app）：没有面板要刷
        return {}
    manager = getattr(state, "benefits", None)
    if manager is None:
        return {}
    try:
        manager.invalidate_quota(provider_id)
        if not refresh:
            return {}
        snap = await manager.snapshot(
            getattr(state, "disabled_providers", set()) or set())
    except Exception:  # noqa: BLE001 - 刷不新就让前端等下一轮
        log.warning("写操作后重查 %s 额度失败", provider_id, exc_info=True)
        return {}
    return next((p for p in snap.get("providers") or []
                 if p.get("id") == provider_id), {})


def _query_int(request: Request, name: str, default: int, *, maximum: int | None = None) -> int:
    """解析正整数查询参数；非法输入给 400，而不是漏成未捕获的 ValueError。"""
    raw = request.query_params.get(name)
    try:
        value = int(raw or default)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail={"error": {
            "message": f"{name} 必须是正整数"}}) from exc
    value = max(1, value)
    return min(value, maximum) if maximum is not None else value


def _local_str_to_epoch(value: str) -> float | None:
    """``YYYY-MM-DD HH:MM:SS``（无时区、按本机时间）→ epoch 秒；解析不了返回 None。

    CodeBuddy 的 ``requestTime`` 就是这种形态：上游按账号所在时区出数、不带
    偏移量。本机时区与账号时区一致时才准——不一致会有偏差，但比丢掉时间强，
    hover 仍展示原始串（``time_raw``）供核对。
    """
    import time as _t
    text = (value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return _t.mktime(_t.strptime(text, fmt))
        except ValueError:
            continue
    return None
