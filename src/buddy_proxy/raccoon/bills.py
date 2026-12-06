"""账单统计与设备绑定（raccoon）。

从 ``provider.py`` 拆出：

- 签到日历要的「今天签到加了多少」——从 bills 里挑 ``daily_grant``，**不硬编码
  面额**（上游调过额）；
- 设备绑定链路（client id 只从 :func:`devices.derive_client_id` 来，见
  ``_ensure_device_bound`` 的注释：用上游回显的 ``device_id`` 回填会在第二次
  请求起发错值）。

``_derive_device_id`` / ``_device_id_for`` 是旧调用点的兼容壳，保留在这里
而不是删掉：测试与历史脚本按这两个名字取 client id。
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any


from . import devices
from .login import endpoint
from .upstream import BIND_DEVICE_PATH, USER_INFO_PATH, bind_device_body, build_headers

log = logging.getLogger(__name__)



def _provider_mod():
    """延迟取 provider 模块：测试按旧路径 monkeypatch 的名字要现取。"""
    from . import provider as _m
    return _m


def _today_daily_grant_points(bills: list[dict[str, Any]]) -> float | None:
    """今天那笔 ``daily_grant`` 的积分金额；没有返回 None。

    签到日历侧边栏要显示「今天签到加了多少」，数据源就是这笔流水的
    ``points``。**不硬编码 300**：上游调整过面额（CodeArts 的活动就从
    1000 降到过 100），写死会与实际到账不符。
    """
    from datetime import datetime, timedelta, timezone

    tz = timezone(timedelta(hours=8))
    today = datetime.now(tz).date()
    for bill in bills or []:
        if str(bill.get("biz_type") or "") != "daily_grant":
            continue
        try:
            dt = datetime.fromisoformat(str(bill.get("grant_at") or ""))
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        if dt.astimezone(tz).date() == today:
            pts = bill.get("points")
            return float(pts) if isinstance(pts, (int, float)) else None
    return None


def _daily_grant_dates(bills: list[dict[str, Any]]) -> list[str]:
    """从发放流水反推**历史签到日期**（``YYYY-MM-DD``，+08:00 口径）。

    为什么需要它：签到日历（``/ui`「打卡日历」）靠各通道返回的
    ``checkin_dates`` 合并历史，raccoon 原来**一个都不给**，于是日历里
    完全没有小浣熊——用户实报「打卡日历里也没有展示小浣熊的」（2026-11-23）。

    上游没有「签到历史」接口，但流水里每笔 ``daily_grant`` 都带 ``grant_at``，
    那就是当天签到到账的时刻，逐条取日期即可。``_bills`` 默认只拉 50 条
    income，覆盖最近几十天，够日历用（35 天窗口）。
    """
    from datetime import datetime, timedelta, timezone

    tz = timezone(timedelta(hours=8))
    out: list[str] = []
    for bill in bills or []:
        if str(bill.get("biz_type") or "") != "daily_grant":
            continue
        try:
            dt = datetime.fromisoformat(str(bill.get("grant_at") or ""))
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        day = dt.astimezone(tz).date().isoformat()
        if day not in out:
            out.append(day)
    return sorted(out)


def _derive_device_id(account_id: str, generation: int = 0) -> str:
    """兼容旧调用点：真正的实现在 :func:`devices.derive_client_id`。

    这里保留一个薄封装是因为多条测试与诊断脚本按名字引用它；逻辑绝不能再有
    第二份——两份实现迟早分叉，而分叉的表现就是「聊天与签到用两台设备」。
    """
    return devices.derive_client_id(account_id, generation)


def _device_id_for(account_id: str) -> str:
    """聊天头只发与登录会话绑定的 client_id，绝不发上游 record_id。

    2026-12-01 线上回归确认：绑定链路已改用 ``devices.client_id_for``，这里
    却仍优先读 cred 里的 ``dev...`` 记录回执。前两个 200109 账号的聊天头
    因此与绑定码不一致；设备台账修好了，实际聊天请求仍在发错码。
    """
    return devices.client_id_for(account_id)


#: 上次确认「设备已受信」的时刻（monotonic）。用来**限频**复查，不是用来跳过。
#:
#: 原来这里是个 ``set``：一旦加入就永远不再查 ``user_info``。上游撤销信任
#: （换会话、记录失效）时本地完全看不见，继续用旧会话打模型，直到撞
#: 200108/200109——这正是「用一阵就被禁」的机制。
#: 实测 2026-11-30：4 个号的 ``trusted`` 在本地毫无操作的情况下被上游改成
#: ``false``。所以信任必须定期由上游复核。
_bound_ok: dict[str, float] = {}

#: 复查间隔（秒）。
#:
#: ⚠ 这个值不能小。**绑定/重绑是写操作，本身就会被上游算作异常行为。**
#: 2026-11-30 02:39 实测：我为了验证机制，在几分钟内对同一个账号连续调了
#: 4~5 次 ``devices_current_bind``（换不同 client_id 试），该账号当场从 200
#: 变成 ``429 200109 非官方客户端访问，限制几小时``。
#:
#: 所以「自动重绑」这把刀有刃：救得回来，但绑得太勤等于自己把号送进封禁。
#: 取 30 分钟：既能在信任被撤销后较及时发现（相对 200108 的 6.5h 封禁，
#: 30 分钟的错会话窗口可忽略），又把写操作频率压到「一个号一天最多 48 次」。
_BOUND_RECHECK_S = 1800.0

#: 两次**绑定写操作**之间的最小间隔（秒）。比复查更严：复查可以读，
#: 绑定不能写。1 小时一次，一天最多 24 次写。
_BIND_MIN_INTERVAL_S = 3600.0

#: 上次执行绑定写操作的时刻（monotonic）。
_bind_last_write: dict[str, float] = {}

#: 绑定失败后的重试间隔（秒）：绑不上时别每个请求都撞一次上游。
_bind_retry_after: dict[str, float] = {}
_BIND_RETRY_S = 600.0


def _ensure_device_bound(account_id: str, access_token: str) -> None:
    """确保该账号的设备已绑定；信任失效就立刻重绑（失败静默，不阻断转发）。

    ## 两个 id 必须分开（历史 bug 的根源）

    上游 ``devices_current_bind`` 有**两个不同的** id：

    * ``client_device_id``（我们发）——自己编的设备标识，属于会话的一部分。
      上游要求它与会话建立时用的值一致，否则 ``400 device_session_mismatch``。
    * ``data.device_id``（上游回）——设备**记录** id（58 字符），只读回执。

    原实现把 ``data.device_id`` 写回 cred 的 ``device_id``，而 ``_device_id_for``
    又优先读它去填 ``client_device_id``——从第二次请求起就在发错的值，上游判
    ``trusted=false / reason=device_session_mismatch``。之后 ``_bound_ok`` 内存
    缓存把它标成"已绑定"，错值一直发下去，表现成「用一阵就被判异常调用」。

    现在 client id 只从 :func:`devices.derive_client_id` 来（只依赖 account_id），
    上游记录 id 存台账做诊断，两者绝不互串。

    ## 为什么每次都要查一次 user_info

    原来的早退条件是「``account_id in _bound_ok`` 就 return」，于是上游**撤销**
    信任（换会话、记录失效）时本地完全看不到，继续发请求直到撞 200108。
    实测 2026-11-30：4 个号的 ``trusted`` 在毫无本地操作的情况下被上游改成了
    ``false``。所以信任状态必须**由上游判定**，本地缓存只能用来省掉"重复的
    绑定写操作"，不能用来跳过检查。

    失败不抛：绑定是降低风控概率的加固，不该把能用的转发搞挂。
    """
    now = time.monotonic()
    if now < _bind_retry_after.get(account_id, 0.0):
        return
    # 复查限频（不是跳过）：见 _BOUND_RECHECK_S 的说明
    checked_at = _bound_ok.get(account_id, 0.0)
    if checked_at and now - checked_at < _BOUND_RECHECK_S:
        return
    client_id = devices.client_id_for(account_id)
    try:
        base = endpoint()
        headers = _provider_mod().build_headers(access_token, client_id)
        headers["Accept"] = "application/json"
        with _provider_mod().httpx.Client(timeout=_provider_mod()._TIMEOUT) as c:
            info = c.get(f"{base}{USER_INFO_PATH}", headers=headers)
            trusted = False
            upstream_dev = ""
            session_id = ""
            if info.status_code < 400:
                try:
                    data = info.json().get("data") or {}
                    td = data.get("trusted_device") or {}
                    trusted = bool(td.get("trusted")) and not td.get("needs_bind")
                    upstream_dev = str(td.get("device_id") or "")
                    session_id = str(td.get("session_id") or "")
                    suspicious = devices.is_suspicious(data)
                except (ValueError, AttributeError):
                    suspicious = False
            else:
                suspicious = False
            if trusted and not suspicious:
                devices.record_bind(account_id, client_id=client_id,
                                    record_id=upstream_dev, session_id=session_id)
                _bound_ok[account_id] = now
                return
            if suspicious:
                # 写操作节流：**只有真正要下发 bind 时才检查**。
                #
                # 一开始把这段放在函数开头，结果它和复查限频叠加：30 分钟复查
                # 到期 → 又撞上 60 分钟写限频 → 实际 60 分钟才复查一次，等于
                # 复查间隔被写间隔吞掉。读 user_info 是廉价的、不触发风控的，
                # 只有 bind 是写操作，必须分开节流。
                wrote_at = max(_bind_last_write.get(account_id, 0.0),
                               devices.last_bind_write_at(account_id))
                if wrote_at and now - wrote_at < _BIND_MIN_INTERVAL_S:
                    log.info(
                        "raccoon 账号 %s 设备信任失效，但距上次绑定仅 %.0fs"
                        "（下限 %.0fs），本轮先不重绑",
                        account_id, now - wrote_at, _BIND_MIN_INTERVAL_S)
                    _bound_ok[account_id] = now
                    return
                log.info("raccoon 账号 %s 设备会话被判不匹配（expected=%s…），重绑",
                         account_id, client_id[:8])
            # 绑定失败时按台账历史依次回退：上游可能仍认某个旧的 client_id
            # （换会话/记录失效并不总是等价于旧登记全作废）。这是这次能把 5 个
            # 号全部救回来的机制——派生值恰好就是历史值。只回退 client_id，
            # 绝不回退上游 record_id（发了必定 400 device_session_mismatch）。
            # ⚠ **一次只发一个绑定请求**。
            #
            # 早先这里是 `for candidate in candidate_client_ids(...)` 循环回退，
            # 最多连发 8 个写请求。2026-11-30 实测：连续几次 bind 就把账号打成
            # ``200109``（上游把「反复绑定」直接当非官方客户端行为）。回退改为
            # **跨轮**进行——每轮只用当前候选，失败就把该候选记进台账排到末尾，
            # 下一轮（至少 _BIND_MIN_INTERVAL_S 之后）才用下一个。
            candidates = devices.candidate_client_ids(account_id)
            client_id = candidates[0] if candidates else devices.derive_client_id(account_id)
            resp = c.post(f"{base}{BIND_DEVICE_PATH}",
                          headers=_provider_mod().build_headers(access_token, client_id) | {
                              "Accept": "application/json"},
                          json=bind_device_body(client_id))
            # 落盘「已下发 bind」：节流状态只在内存的话，重启就清零，下一条
            # 请求会再绑一次；而上游把短时间内反复绑定直接当非官方客户端
            # 行为（2026-11-30 实测：几次 bind 就打成 200109）。
            _bind_last_write[account_id] = now
            devices.mark_bind_write(account_id, at=now)
            if resp.status_code >= 400:
                # 只有上游明确说 device_session_mismatch 才算「这个设备码被拒」。
                # 401（会话过期）/429（频率或风控）都会让 bind 失败，但换码救不了，
                # 反而多一次「陌生设备上线」的异常信号——所以下面两个动作必须一起判。
                detail = resp.text[:500]
                if devices.is_device_mismatch_response(resp.status_code, detail):
                    devices.mark_client_id_rejected(account_id, client_id)
                    if devices.should_rotate(account_id):
                        gen = devices.rotate_generation(account_id)
                        if gen is not None:
                            log.warning(
                                "raccoon 账号 %s 当前设备码已被上游拒绝，换到第 %d 代"
                                "（%s…）", account_id, gen,
                                devices.derive_client_id(account_id, gen)[:8])
                raise RuntimeError(f"HTTP {resp.status_code}: {detail}")
            try:
                payload = resp.json()
            except ValueError:
                payload = {}
            data = payload.get("data") or {}
            devices.record_bind(
                account_id, client_id=client_id,
                record_id=str(data.get("device_id") or ""),
                session_id=str(data.get("session_id") or ""))
            _bound_ok[account_id] = now
            _bind_retry_after.pop(account_id, None)
            log.info("raccoon 账号 %s 设备已绑定（trusted），风控风险降低",
                     account_id)
    except Exception as exc:  # noqa: BLE001 - 加固动作，失败不阻断转发
        _bind_retry_after[account_id] = now + _BIND_RETRY_S
        log.warning("raccoon 账号 %s 设备绑定失败（%s），%.0fs 后重试",
                    account_id, exc, _BIND_RETRY_S)


def _epoch_from_iso(value: str) -> float:
    """ISO 时间 → epoch 秒；解析失败返回 0（当作「没有到期时间」）。

    上游的 ``expire_at`` 形如 ``2026-11-29T23:59:59+08:00``（带时区）。
    解析不了就不当过期——宁可多算进分母，也别把一个有效包当过期剔掉
    （那会让「已用」凭空变大）。
    """
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        from datetime import datetime

        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return 0.0
