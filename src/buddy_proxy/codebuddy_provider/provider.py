"""CodeBuddy 默认上游 provider：认证、签到/额度/流水查询与转发分派。

复杂转发逻辑（SSE 解析、DSML、协议转换）在 ``pipeline``；本模块的
``CodeBuddyProvider.forward`` 做「多账号 failover + 认证 + 构造上游请求 +
分派流式/非流式」。

**多账号**（照 qoder/trae 同款，动机 2026-10-06：单账号额度耗尽 429 code 14018
即整通道挂）：``credentials`` 存每账号凭据、``failover`` 管冷却；forward 按
failover 顺位逐账号尝试，账号级错误（401/429）冷却当前号换下一个。流式场景
靠**首事件闸门**（见 ``_forward_once``）：``stream_upstream`` 撞非 200 会把
错误帧当首个 yield 吐出来再 return——下游视角是 200 的 SSE 假成功，必须在
吐给客户端之前把错误帧还原成 HTTPException 才能安全换号。
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from buddy_proxy.providers.base import BaseProvider
from buddy_proxy.core.model_defaults import Effort, effort_levels, explicit_window
from buddy_proxy.core import cooldown as cooldown_mod
from buddy_proxy.core import load_balance as lb_mod
from buddy_proxy.core.account_store import quota_epoch_from
from buddy_proxy.core.checkin import (
    SOURCE_INFERRED,
    SOURCE_UPSTREAM,
    daily_reset_within_season,
    next_daily_reset,
    parse_upstream_datetime,
)
from buddy_proxy.core import test_account
from buddy_proxy.core.metrics import ACCOUNT_META
from buddy_proxy.core.state import diagnostic

from . import credentials as creds
from . import failover
from .request_compat import (  # noqa: F401
    _NEUTRALIZED_ROLES,
    _SYSTEM_PROMPT_MASK,
    _SYSTEM_PROMPT_MASK_TAIL_PUNCT,
    _SYSTEM_PROMPT_SIGNATURES,
    _demote_developer_role,
    _ensure_leading_system,
    _neutralize_leading_system,
    _neutralize_system_signature,
    _neutralize_text_blocks,
    _normalize_tool_choice,
)
from .failover_rules import (  # noqa: F401  普通导入：测试按旧路径 import
    _CHANNEL_BLOCK_CODES,
    _CHANNEL_BLOCK_MODEL,
    _CHANNEL_UNAVAILABLE_TYPES,
    _MODEL_NOT_ALLOWED_CODES,
    _MODEL_SCOPED_429_CODES,
    _channel_block_remaining,
    _error_frame_to_exception,
    _exc_is_channel_block,
    _exc_is_channel_unavailable,
    _exc_is_local_unknown_model,
    _is_account_error,
    _is_model_not_allowed,
    _is_model_scoped_429,
    _json_loads_tolerant,
    _note_channel_block,
    _target_blocked,
    _upstream_error_code,
)
from .observability import body_summary
from .pipeline import desensitize_body

log = logging.getLogger(__name__)

#: 多账号签到领取的账号间强制间隔（照 trae 同款）：上游活动接口对短窗口连打
#: 有频控（trae 实测零间隔必中「参与用户太多」），多账号逐个领时从第 2 个
#: 账号起先歇一拍，节奏像「人在操作」。
_CHECKIN_THROTTLE_S = 4.0

#: 「额度算耗尽」的阈值。与 ``benefits.EXPIRY_EMPTY_REMAINING`` 同口径：
#: 界面显示精度是「保留一位小数」，剩 0.04 会渲染成「剩 0」——判空必须对齐
#: 展示精度，否则用户看到「剩 0」的账号还排在第一位。
#: 这里刻意不 import benefits 的常量：provider 层不该依赖 UI 聚合层。
_EXHAUSTED_REMAINING = 0.05


def get_state():
    """经包命名空间转发 ``state.get_state``。

    本模块各方法体内的 ``get_state()`` 全局查找都经由这里：测试以
    ``monkeypatch.setattr(codebuddy_provider, "get_state", ...)`` 打补丁时
    （见 test_workbuddy_usage_records），方法体取到的是补丁对象而非导入期
    绑定的原函数。未打补丁时经包 ``__getattr__`` 解析到 observability 里
    的原函数，行为与直接导入一致。
    """
    import buddy_proxy.codebuddy_provider as _pkg

    return _pkg.get_state()


@functools.lru_cache(maxsize=1)
def _default_settings_catalog() -> dict[str, dict]:
    # Bundled CodeBuddy catalog only; private Trae overlays must not define CodeBuddy capability.
    from buddy_proxy.core.model_config import load_models_config

    return {m["id"]: m for m in load_models_config(include_local=False)["models"]
            if isinstance(m, dict) and m.get("id") and m.get("provider", "codebuddy") == "codebuddy"}


def _default_catalog_row(model: str) -> dict:
    return _default_settings_catalog().get(model, {})


class CodeBuddyProvider(BaseProvider):
    """默认的 CodeBuddy 上游，实现 BaseProvider 接口。

    与豆包（DoubaoProvider）对称统一。CodeBuddy 的复杂转发逻辑
    （SSE 解析、DSML、工具调用、协议转换）仍由本模块的
    ``stream_upstream`` / ``collect_upstream`` / ``convert_nonstream``
    承担，本类只做「认证 + 构造上游请求 + 分派流式/非流式」。
    """

    id = "codebuddy"
    name = "CodeBuddy"
    # WorkBuddy/CodeBuddy IDE 提供每日签到（billing/meter，2026-09 从 IDE asar 反查）
    supports_checkin = True

    def __init__(self, region: str = "cn") -> None:
        # 账号归属区（cn/global）。CN 通道默认 cn；海外版（codebuddyintl）
        # 子类钉 global——两通道共用同一账号 store，但 failover/签到/额度
        # 各自只看自己区的账号，绝不互捞。
        self._region = region
        super().__init__()

    def models(self) -> list[dict[str, Any]]:
        # CodeBuddy 的模型列表由 /v1/models 统一从本地配置加载，
        # 此处返回空（不参与 provider 路由的模型合并，避免重复）。
        return []

    def effort_defaults(self, model: str) -> Effort:
        if self.id != "codebuddy":
            return Effort()
        reasoning = _default_catalog_row(model).get("reasoning")
        if not isinstance(reasoning, dict):
            return Effort()
        return Effort(effort_levels(reasoning.get("supportedEfforts")),
                      reasoning.get("defaultEffort"))

    def window_defaults(self, model: str) -> tuple[tuple[int, ...], int | None]:
        if self.id != "codebuddy":
            return (), None
        row = _default_catalog_row(model)
        window = row.get("contextWindow") or {}
        if model == "kimi-k3.2-flash":
            # WorkBuddy 目录档位和网关实测见 models_config.json；不发窗口字段。
            return (300_000, 600_000, 1_000_000), 600_000
        return tuple(window.get("supportedLengths") or ()), window.get("defaultLength")

    def request_window(self, model, body, original, configured):
        if configured in self.window_defaults(model)[0] and not explicit_window(body, original):
            return body, configured
        return body, None

    def health(self) -> dict[str, Any]:
        from .health import account_health

        return {"id": self.id, "name": self.name, **account_health(self._region)}

    def ensure_auth(self) -> None:
        state = get_state()
        state.ensure_auth()

    # ---- 打卡 / 额度（/ui 管理页消费，均经 asyncio.to_thread 调用） ----
    # 端点来自 WorkBuddy IDE asar 反查（2026-09）：Desktop 走 /v2 前缀的 IDE 网关。
    # ⚠️ 签到状态必须用 checkin-activity-status（活动版）——不带 /v2 的
    # checkin-status 是另一个（web/cookie）变体，Bearer 调用只会返回全空数据。
    # 签到活动有档期（如「开学季」9/1-9/15），active=false 表示当前档期未开。

    #: 额度/签到分组标签的通道名（``CodeBuddy #N · ``）。
    _quota_tag = "CodeBuddy"

    def _accounts_for_benefits(self) -> list[Any]:
        """签到/额度遍历的账号列表：**本区全量**，不剔除冷却中的。

        冷却挡的是模型转发（quota/限流退避），签到的 billing 面与它无关；
        按冷却过滤会把在冷却的账号整条从签到卡里藏掉（2026-10-07 用户实报：
        双号只显示一个、「每日」只算一半）。全量枚举后位次天然与账号快照
        一致，display_index 的对位问题也随之消失。
        海外版（region=global）只取本区账号，与 CN 互不混用（#131）。
        """
        return [a for a in creds.list_accounts() if a.region == self._region]

    def _checkin_status_from_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """把上游 checkin-activity-status envelope 收拢成统一签到状态。"""
        if payload.get("code") not in (0, None):
            raise RuntimeError(payload.get("msg") or f"code={payload.get('code')}")
        data = payload.get("data") or {}
        active = bool(data.get("active"))
        checked_in = bool(data.get("today_checked_in"))
        status: dict[str, Any] = {
            "checked_in": checked_in,
            "claimable": active and not checked_in,
            "inactive": not active,
            "streak_days": data.get("streak_days") or 0,
            "daily_credit": data.get("today_credit") or data.get("daily_credit") or 0,
            "checkin_dates": data.get("checkin_dates") or [],
            "activity_name": data.get("activity_name") or "",
            "message": payload.get("msg", ""),
        }
        # 上游只给**整个档期**（``start_time``/``end_time``，实测
        # ``2026-09-30 00:00:00`` ~ ``2026-10-15 23:59:59``），没有每日轮换
        # 字段。轮换时刻按 logs/checkin.jsonl 反推的本地零点算，并受档期约束
        # （档期最后一天之后就没有「下次」了）。因为是推断而非上游契约，
        # source 标 inferred，界面会注明。
        if active:
            next_ts = daily_reset_within_season(data.get("end_time"))
            if next_ts is not None:
                status["next_ts"] = next_ts
                status["next_ts_source"] = SOURCE_INFERRED
        else:
            # 档期未开：「下次」就是开打时刻，这个是上游给的、不用推断。
            # 档期已过时 start_time 在过去，自然算不出来（不显示，见 base 契约）。
            opens = parse_upstream_datetime(data.get("start_time"))
            if opens is not None and opens > time.time():
                status["next_ts"] = opens
                status["next_ts_source"] = SOURCE_UPSTREAM
        return status

    def _checkin_status_for_account(
            self, acct: Any, *, index: int, multi: bool) -> tuple[dict[str, Any] | None, str]:
        """单账号签到状态查询。返回 ``(status, error)``：查询失败时 status 为
        None、error 带截断后的原因（进 per-account 明细的 title，光「查询失败」
        说不清是 token 过期还是网络问题）。"""
        try:
            payload = creds.api_post_as(acct.id, "/v2/billing/meter/checkin-activity-status")
            st = self._checkin_status_from_payload(payload)
        except Exception as e:  # noqa: BLE001 — 单账号失败不该让整页 500
            log.warning("codebuddy 签到状态查询失败（%s）: %s", acct.id, e)
            # 签到/额度也是凭据探测面：refresh_token 被吊销（401 invalid_grant /
            # 12153）时标「凭据失效」让面板/账号管理弹窗标红，别等下一次转发先撞。
            if failover.is_permanent_cred_error(e):
                failover.mark_cred_invalid(acct.id, reason=str(e)[:120])
            return None, str(e)[:120]
        if multi:
            st["message"] = f"{self._quota_tag} #{index} · {st.get('message') or ''}".strip()
        return st, ""

    def checkin_status(self) -> dict[str, Any] | None:
        """查今日签到状态。多账号**都查**，聚合：任一账号可领→可领；
        全部已签→已签；个别账号失败只在日志记、不阻塞整页（与 trae/qoder 一致）。"""
        accounts = self._accounts_for_benefits()
        if not accounts:
            return {"checked_in": False, "claimable": False, "inactive": False,
                    "message": "暂无已登录账号；先在账号面板登录"}
        if len(accounts) == 1:
            # 单账号直通：不带 accounts 明细（徽标本身就是它的状态，逐账号
            # 展开纯属噪音；与 trae 单账号分支对称）
            st, err = self._checkin_status_for_account(accounts[0], index=1, multi=False)
            if st is None:
                return {"checked_in": False, "claimable": False,
                        "message": err or "查询失败"}
            return st

        # 多账号：逐账号查询（串行即可——管理页轮询频率低，没必要开线程池），
        # 聚合任一可领 / 全部已签；per-account 明细放 ``accounts``（管理页签到卡
        # 逐账号渲染「#N 已签 / 可领 / 查询失败」）。
        claimable_accts: list[str] = []
        signed_accts: list[str] = []
        failed_accts: list[str] = []
        acct_details: list[dict[str, Any]] = []
        enabled_any = False
        total_daily = 0.0  # 「每日 +X」chip 用：多账号显示总和（前端带「（N账号）」）
        # 展示序号一律取 failover.display_index(self._region)（与 /ui 账号
        # 快照同源；区内编号）。accounts 已是本区全量列表、与区内快照位次
        # 一致，但序号仍从同一来源取——别处的子集过滤（历史教训）不能再把
        # 位次对歪。
        didx = failover.display_index(self._region)
        for pos, acct in enumerate(accounts, 1):
            i = didx.get(acct.id, pos)
            # 显示名 alias 优先（管理页 ✎ 改的名）；id 一并下发——明细行的
            # ✎ 改名按钮要拿它定位账号。
            name = acct.alias or acct.nickname or acct.uid or acct.id
            st, err = self._checkin_status_for_account(acct, index=i, multi=True)
            if st is None:
                failed_accts.append(f"#{i}")
                acct_details.append({"index": i, "id": acct.id, "name": name,
                                     "error": err or "查询失败"})
                continue
            if not st.get("inactive"):
                enabled_any = True
            if isinstance(st.get("daily_credit"), (int, float)):
                total_daily += st["daily_credit"]
            if st.get("claimable"):
                claimable_accts.append(f"#{i}")
            elif st.get("checked_in"):
                signed_accts.append(f"#{i}")
            acct_details.append({
                "index": i,
                "id": acct.id,
                "name": name,
                "checked_in": bool(st.get("checked_in")),
                "claimable": bool(st.get("claimable")),
                "inactive": bool(st.get("inactive")),
                "daily_credit": st.get("daily_credit"),
            })
        status: dict[str, Any] = {
            "checked_in": bool(signed_accts) and not claimable_accts,
            "claimable": bool(claimable_accts),
            "inactive": not enabled_any and not claimable_accts and not signed_accts,
            "message": "",
            "accounts": acct_details,
        }
        if claimable_accts:
            status["message"] = f"账号 {'、'.join(claimable_accts)} 可领"
        elif signed_accts:
            status["message"] = f"账号 {'、'.join(signed_accts)} 已签"
        if failed_accts:
            status["message"] = (status["message"] + " " if status["message"] else "") + \
                f"（{len(failed_accts)}/{len(accounts)} 个账号查询失败）"
        if total_daily:
            status["daily_credit"] = total_daily
        if enabled_any:
            status["next_ts"] = next_daily_reset()
            status["next_ts_source"] = SOURCE_INFERRED
        return status

    def checkin_claim(self) -> dict[str, Any] | None:
        """领取今日签到积分。多账号**每个都领**，但先问一句谁真的可领。

        2026-11-07 用户实报：4 个号里只有 1 个没打，点一下等了一分钟。原因是
        这里对着**全部**账号无脑 claim：已签的号各吃一次 400（「今天已签到」），
        而多账号之间又有 ``_CHECKIN_THROTTLE_S`` 的串行间隔——4 个号就是 3 次
        4 秒的等待，加上逐个上游往返，点一次要一分钟。可领与否本来就在
        ``checkin_status`` 里查得到（管理页正显示着），没必要拿 claim 去试错。

        所以先逐号查状态、**只对可领的号**发 claim；已签/无活动的号直接跳过，
        不占一次上游请求、也不占一个节流间隔。节流间隔只在真正要 claim 的账号
        之间生效（连续两个「该打的号」之间才需要像人一样歇一拍）。

        单个账号失败（网络/token）不阻塞其它账号，各自容错；汇总
        ``extra_credits`` 为各账号实领之和。本方法经 benefits 层
        ``asyncio.to_thread`` 跑，sleep 不阻塞事件循环。
        """
        accounts = self._accounts_for_benefits()
        if not accounts:
            # 枚举不剔除冷却，空列表=真没有账号，别把用户往冷却排查上带
            raise RuntimeError("暂无已登录账号；先在账号面板登录再打卡")

        didx = failover.display_index(self._region)
        # 先探明「谁可领」。查不到状态的号按「可领」处理（宁可多打一次也不
        # 漏签）：状态查询失败通常是网络抖动，直接跳过会让用户以为签过了。
        #
        # 并发探测：这是**只读**查询，各账号互不相干，串行等于把 4 个往返叠成
        # 4 倍延迟；串行节流的理由（上游对短窗口连打有频控）针对的是 claim
        # 这种会改状态的写操作，不该拖累读。线程池上限按账号数取，别开大。
        claimable: list[Any] = []
        # 记下每号的状态快照：已签的号后面要用它的 daily_credit 兜底金额
        # （本次没 claim 就拿不到实领数），省掉再查一遍上游。
        status_of: dict[str, dict[str, Any]] = {}
        if len(accounts) == 1:
            st = None
            try:
                st, _err = self._checkin_status_for_account(
                    accounts[0], index=didx.get(accounts[0].id, 1), multi=False)
            except Exception:  # noqa: BLE001 — 查询失败按可领处理
                st = None
            if st:
                status_of[accounts[0].id] = st
            if st is None or st.get("claimable") or not (
                    st.get("checked_in") or st.get("inactive")):
                claimable.append(accounts[0])
        else:
            with ThreadPoolExecutor(max_workers=min(len(accounts), 8)) as pool:
                futs = {pool.submit(self._checkin_status_for_account, acct,
                                    index=didx.get(acct.id, 1), multi=False): acct
                        for acct in accounts}
                for fut in futs:
                    acct = futs[fut]
                    try:
                        st, _err = fut.result()
                    except Exception:  # noqa: BLE001 — 查询失败按可领处理
                        st = None
                    if st:
                        status_of[acct.id] = st
                    if st is None or st.get("claimable") or not (
                            st.get("checked_in") or st.get("inactive")):
                        claimable.append(acct)
            # 保持账号原顺序，明细与节流节奏才可预期
            order = {a.id: n for n, a in enumerate(accounts)}
            claimable.sort(key=lambda a: order.get(a.id, 0))

        if len(accounts) == 1:
            # 单账号直通：不带 accounts 明细（与 checkin_status 的单账号分支对称）
            acct = accounts[0]
            payload = creds.api_post_as(acct.id, "/v2/billing/meter/daily-checkin")
            if payload.get("code") not in (0, None):
                raise RuntimeError(payload.get("msg") or f"code={payload.get('code')}")
            data = payload.get("data") or {}
            return {
                "checked_in": True,
                "extra_credits": data.get("credit") or data.get("today_credit") or data.get("daily_credit"),
                "streak_days": data.get("streak_days") or 0,
                "message": payload.get("msg", ""),
            }

        total_credits: float = 0.0
        any_claimed = False
        messages: list[str] = []
        acct_details: list[dict[str, Any]] = []
        skipped = [a for a in accounts if a not in claimable]
        # 被跳过的号也进明细：前端逐号渲染，不能让它们凭空消失
        for acct in skipped:
            i = didx.get(acct.id, 1)
            name = acct.alias or acct.nickname or acct.uid or acct.id
            acct_details.append({"index": i, "id": acct.id, "name": name,
                                 "ok": True, "skipped": True,
                                 "message": "今日已签到"})
        # 只有真正要 claim 的账号之间才需要节流
        for pos, acct in enumerate(claimable, 1):
            i = didx.get(acct.id, 1)
            name = acct.alias or acct.nickname or acct.uid or acct.id
            tag = f"#{i}"
            # 串行节流：从第 2 个**可领**账号起先等一段再打（上游活动接口对
            # 短窗口连打有频控）。异常路径同样等：哪怕上一个账号失败，下一个
            # 也照常歇一拍，节奏一致才像「人在操作」。
            if pos > 1:
                time.sleep(_CHECKIN_THROTTLE_S)
            try:
                payload = creds.api_post_as(acct.id, "/v2/billing/meter/daily-checkin")
            except Exception as e:  # noqa: BLE001 — 单账号失败不阻塞其它账号
                log.warning("codebuddy 签到领取失败（%s）: %s", acct.id, e)
                messages.append(f"{tag} 失败：{str(e)[:60]}")
                acct_details.append({"index": i, "id": acct.id, "name": name,
                                     "ok": False, "message": str(e)[:60]})
                continue
            if payload.get("code") not in (0, None):
                msg = str(payload.get("msg") or f"code={payload.get('code')}")[:60]
                messages.append(f"{tag} 失败：{msg}")
                acct_details.append({"index": i, "id": acct.id, "name": name,
                                     "ok": False, "message": msg})
                continue
            data = payload.get("data") or {}
            granted = (data.get("credit") or data.get("today_credit")
                       or data.get("daily_credit") or 0)
            try:
                total_credits += float(granted)
            except (TypeError, ValueError):
                pass
            any_claimed = True
            messages.append(f"{tag} 已领 {granted or ''}".strip())
            acct_details.append({"index": i, "id": acct.id, "name": name,
                                 "ok": True, "credits": granted,
                                 "message": str(payload.get("msg") or "")[:60]})
        # 明细按展示序号排回去，与 checkin_status 的口径一致
        acct_details.sort(key=lambda d: d["index"])
        if not claimable:
            messages.append("今日均已签到")
        # 已签的号（本次没 claim）拿不到「实领数」，但它们在签到状态里带着
        # ``daily_credit``——签到日领的就是这个数，用它补上，比留空准确：
        # 留空会让日历/明细显示「—」，看着像当天没签到（2026-11-08 用户实报：
        # codebuddy 明明签了，日历却是空的）。
        #
        # 必须**逐号**补，不能「total 为 0 才补」：混合场景下（partial claim，
        # 比如 3 个号里 1 个刚可领、2 个已签）已领的部分让 total > 0，按 total
        # 判断就会整批跳过，最后只记到那 1 个号的量、少算已签的那些。
        for acct in skipped:
            st = status_of.get(acct.id) or {}
            per = st.get("daily_credit") or st.get("today_credit")
            if not per:
                continue
            try:
                total_credits += float(per)
            except (TypeError, ValueError):
                pass
        return {
            "checked_in": any_claimed or not claimable,
            # 已签的号也计入（见上）；真的一个数都拿不到才是 None
            "extra_credits": total_credits or None,
            "message": "；".join(messages) or "没有可领取的账号",
            "accounts": acct_details,
        }

    def quota(self) -> dict[str, Any] | None:
        """查询积分资源包汇总（get-user-resource-summary）：每个包给周期额度，
        单位 credits；多账号逐个查，各账号条目带 ``CodeBuddy #N · `` 前缀供前端
        分组；个别账号失败插 ``query_failed`` 说明条（benefits 层认这个标记走
        短缓存）。

        失败账号的说明条：**多账号只出逐账号条**（label 带 ``CodeBuddy #N ·``
        前缀，前端按序号挂回对应账号卡），不再叠一条「N/M 个账号取不到额度」
        的汇总条——那样同一个失效账号会在页面上出现两次；单账号才用汇总条。

        ⚠️ 资源汇总走无前缀路径（/v2 下反而 404），与签到接口的前缀规则相反。

        查询过程中顺带做一件事：**把额度耗尽的账号自动调到顺位末尾**（用户
        2026-11-08 要求）。判定见 :meth:`_exhausted_accounts`。
        """
        accounts = self._accounts_for_benefits()
        if not accounts:
            log.warning("codebuddy 额度查询失败: 无本区账号")
            return None
        multi = len(accounts) > 1
        # 展示序号取 failover.display_index(self._region)（与 /ui 账号快照
        # 同源，理由同 checkin_status：额度块按序号对上账号后 ✕ 删除/▲▼ 顺位
        # 拿到的才是同一个账号，删号是不可逆的）。
        didx = failover.display_index(self._region)
        items: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        # 账号 id -> 该账号所有包的剩余总量（只收查询成功的）
        remaining_by_id: dict[str, float] = {}
        level = None
        # 并发查询：各账号的额度查询只读、互不相干，且每个号要连打 summary +
        # resource 两个接口；串行 11 个号实测 7s+，管理页每次刷新/调顺位都卡在
        # 这里（2026-12-19 用户实报）。与 claim() 的并发探测同一个理由：只读
        # 查询不该为写操作的频控让路。结果按账号原顺序聚合，序号不变。
        outcomes: dict[str, Any] = {}
        if len(accounts) == 1:
            try:
                outcomes[accounts[0].id] = self._quota_one_account(accounts[0])
            except Exception as e:  # noqa: BLE001 — 单账号失败不阻塞整页
                outcomes[accounts[0].id] = e
        else:
            with ThreadPoolExecutor(max_workers=min(len(accounts), 8)) as pool:
                futs = {pool.submit(self._quota_one_account, acct): acct
                        for acct in accounts}
                for fut, acct in futs.items():
                    try:
                        outcomes[acct.id] = fut.result()
                    except Exception as e:  # noqa: BLE001 — 单账号失败不阻塞整页
                        outcomes[acct.id] = e
        for pos, acct in enumerate(accounts, 1):
            i = didx.get(acct.id, pos)
            out = outcomes.get(acct.id)
            if isinstance(out, Exception):
                log.warning("codebuddy 额度查询失败（%s）: %s", acct.id, out)
                # 凭据被吊销（refresh 401 invalid_grant / 12153）：标「凭据失效」，
                # 账号管理弹窗与额度面板都标红，而不是还写 token ok。
                if failover.is_permanent_cred_error(out):
                    failover.mark_cred_invalid(acct.id, reason=str(out)[:120])
                inv_left = failover.cred_invalid_left(acct.id)
                failed.append({
                    "idx": i,
                    "cred_invalid": inv_left > 0,
                    "reason": "凭据失效，需重登或删除" if inv_left > 0 else "取不到额度",
                })
                continue
            if out is None:
                continue
            packs, lv = out
            if level is None:
                level = lv
            remaining_by_id[acct.id] = sum(
                float(p.get("remaining") or 0) for p in packs)
            prefix = f"{self._quota_tag} #{i} · " if multi else ""
            items.extend({"label": f"{prefix}{p['label']}", **{k: v for k, v in p.items() if k != "label"}}
                         for p in packs)
        # 额度耗尽 → 自动排到顺位末尾。放在聚合之后、返回之前：此时一轮查询
        # 已经完整，不会出现「查到一半就动顺位」导致序号错位。
        self._demote_exhausted_accounts(accounts, remaining_by_id)
        # 顺带把剩余量喂给负载均衡的权重表：额度页/后台预热每查一轮就刷新一次
        # 分布，转发路径直接读，不必自己再打计费接口。
        lb_mod.weights_from_items(self.id, remaining_by_id)
        if failed:
            # 失败账号的展示：**多账号只出逐账号说明条（label 带
            # 「CodeBuddy #N · 额度查询失败」前缀 + query_failed），不再在多
            # 账号时额外插一条汇总条**——两者同时在页面上会造成同一个失效账号
            # 出现两次（「1/11 个账号取不到额度（#4）」+「#4 · 凭据失效…」），
            # 用户 2026-12 实报「展示重复」。单账号没有卡可挂（前端不按 #N
            # 分组），才用一条汇总条兜底。
            # 多账号的逐账号条由前端按序号挂回对应账号卡（trae 同款）；账号
            # 管理弹窗的 _quota_failures_by_index 也认逐账号条，序号取
            # display_index（与 /ui 账号快照同源）。
            if multi:
                items.extend({
                    "label": f"{self._quota_tag} #{f['idx']} · 额度查询失败",
                    "used": None, "total": None,
                    "remaining": f["reason"],
                    "percent": None, "reset_ts": None,
                    "query_failed": True, "cred_invalid": f["cred_invalid"],
                } for f in failed)
            else:
                items.insert(0, {
                    "label": f"{self._quota_tag} 额度查询失败",
                    "used": None, "total": None,
                    "remaining": f"{len(failed)}/{len(accounts)} 个账号取不到额度"
                                 f"（{'、'.join('#%s' % f['idx'] for f in failed)}）",
                    "percent": None, "reset_ts": None,
                    "query_failed": True,
                })
        return {"items": items, "sum_items": True, "level": level}

    def _demote_exhausted_accounts(self, accounts: list[Any],
                                   remaining_by_id: dict[str, float]) -> None:
        """把**新**额度耗尽的账号挪到顺位末尾（写回 index.json 的 priority）。

        判定：**所有包剩余合计 <= 0**（``_EXHAUSTED_REMAINING`` 同口径的
        0.05 阈值——界面 ``fmtNum`` 会把它显示成「剩 0」，判空口径必须对齐
        展示精度，否则用户看到「剩 0」却还排在第一位）。

        只对**本轮新耗尽**的账号自动调序（已耗尽的号记录下来，按区分存）：
        用户手动把耗尽号调到前面后，后续每次额度刷新不该再把它打回末尾
        （2026-12-19 实报：点 ▲ 把耗尽号上移「没反应」——重排接口里的额度重查
        当场又把它贬回原位，且每次刷新都会重来一次）。恢复后再耗尽才算新事件。

        - 只调**本次查询成功**的账号：查不到的账号 `remaining_by_id` 里没有
          条目，绝不因为「没查到」就把它贬到最后（那会把网络抖动变成路由变化）；
          查不到的号沿用上次的耗尽记录，避免下次查到又当成「新耗尽」再贬一次。
        - 保持其余账号的相对顺序不变，多个新耗尽账号按原顺序追加到末尾。
        - 只在**顺序真的会变**时才写盘，避免每次额度查询都重写 index.json
          （额度查询是高频动作，无谓写盘会让 index.json 的 mtime 一直跳）。
        - 写盘失败只记日志、不影响额度返回：调顺位是附带优化，不该让整页失败。
        """
        if len(accounts) < 2:
            return
        try:
            seen = creds.load_exhausted_seen(self._region)
        except Exception:  # noqa: BLE001 - 记录读不出就当首次观测
            seen = set()
        current_exhausted: set[str] = set()
        newly_exhausted: list[str] = []
        for acct in accounts:
            if acct.id not in remaining_by_id:
                # 查询失败：不动它；但它之前若已记为耗尽就保留标记，别让一次
                # 网络抖动把它重新算成「新耗尽」再调一次序。
                if acct.id in seen:
                    current_exhausted.add(acct.id)
                continue
            if remaining_by_id[acct.id] <= _EXHAUSTED_REMAINING:
                current_exhausted.add(acct.id)
                if acct.id not in seen:
                    newly_exhausted.append(acct.id)
        if newly_exhausted:
            new_set = set(newly_exhausted)
            alive = [a.id for a in accounts if a.id not in new_set]
            exhausted = [a.id for a in accounts if a.id in new_set]
            current = [a.id for a in accounts]
            desired = alive + exhausted
            # 已经是「活的在前、死的在后」就不用动
            if current != desired:
                try:
                    creds.reorder_accounts(desired, self._region)
                except Exception as exc:  # noqa: BLE001 - 调序失败不影响额度展示
                    log.warning("codebuddy 额度耗尽自动调序失败: %s", type(exc).__name__)
                    return
                log.info("codebuddy 额度耗尽，已自动调到顺位末尾: %s",
                         "、".join(newly_exhausted))
        if current_exhausted != seen:
            try:
                creds.save_exhausted_seen(self._region, current_exhausted)
            except Exception as exc:  # noqa: BLE001 - 记录失败不影响额度展示
                log.warning("codebuddy 耗尽状态记录失败: %s", type(exc).__name__)


    def _quota_one_account(self, acct: Any) -> tuple[list[dict[str, Any]], str | None]:
        """单账号额度查询：``(packs, level)``。"""
        payload = creds.api_post_as(acct.id, "/billing/meter/get-user-resource-summary")
        if payload.get("code") not in (0, None):
            raise RuntimeError(payload.get("msg") or f"code={payload.get('code')}")
        data = payload.get("data") or {}
        sub_code = data.get("SubscriptionPackageCode") or ""
        expiry = self._package_expiry_map(acct)

        def to_float(v) -> float | None:
            try:
                return round(float(v), 2) if v not in (None, "") else None
            except (TypeError, ValueError):
                return None

        packs = []
        for p in data.get("Packages") or []:
            used, total, remain = (to_float(p.get("CycleUsedCapacity")),
                                   to_float(p.get("CycleTotalCapacity")),
                                   to_float(p.get("CycleRemainCapacity")))
            if total is None:
                continue
            if used is None:
                used = 0.0
            if remain is None:
                remain = round(total - used, 2)
            # 明细这里**必须遍历全部包**：这个 break 早先写在循环里（原先还
            # 兼着做合计累加），于是一旦包多于 4 个，明细就在断点处结束，且
            # 标题行合计只加了前 4 个——显示的剩余比账号实际少一截，用户从
            # 界面上看不出还有包没算进来。现在合计交给前端（``sum_items``），
            # 但明细照样不能截断：后端砍掉的条目前端无从得知，几个包会被
            # 永久藏起来。
            #
            # 明细这里**不再截断**（原先 ``if len(packs) < 4``）：后端砍掉的
            # 条目前端无从得知，几个包被永久藏起来。展示条数交给前端折叠
            # （``benefits.js`` 的 quotaItemsHtml：只铺没花完的 + 超限收起），
            # 那里有展开入口、用户想看能看全；后端只要如实给数据。
            packs.append({
                "label": "订阅套餐" if p.get("PackageCode") == sub_code else "资源包",
                "used": used, "total": total, "remaining": remain,
                "percent": round(used / total * 100) if total else 0,
                # 上游 ``Packages[]`` 只有周期容量字段（CycleUsed/Total/
                # Remain/CapacityUnit），没有任何日期字段（2026-10-03 实测）。
                # 有效期（expire_ts）改从 ``get-user-resource`` 逐包聚合而来
                # （见 :meth:`_package_expiry_map`）；聚合接口失败时拿不到就
                # 恒 None，条目照出——有效期是补充信息，不能把它变成整卡
                # 失败的理由。重置时间依然无从谈起（周期按发放时刻滚动，
                # 各包互不相同，单一 reset_ts 表达不了）。
                "reset_ts": None,
                "expire_ts": expiry.get(p.get("PackageCode") or ""),
                "unit": "credit",
            })
        # 不再造一条「积分余额合计」明细：它是标题行的信息（前端 quotaHeadSum
        # 已能用 ``sum_items`` 把各包加总出来），多铺一行明细反而与其它通道
        # 不一致（用户 2026-10-03：「其它的都没有」）。声明 sum_items 让前端
        # 自己合计，明细就只剩真正的各资源包。
        return packs, ("pro" if data.get("IsPaidUser") else "free")

    #: ``get-user-resource`` 单页最大条数（裂变包一日一实例，41+ 条是常态，
    #: 两页拿全即可；超出按 TotalCount 继续翻）。
    _RESOURCE_PAGE_SIZE = 100
    #: 资源实例翻页的硬上限：超过按截断处理（有效期取已见实例的），不无限翻。
    _RESOURCE_MAX_ITEMS = 1000

    def _package_expiry_map(self, acct: Any) -> dict[str, int]:
        """逐包的资源包有效期（epoch 秒），键是 PackageCode；拿不到返回空表。

        汇总接口（get-user-resource-summary）没有日期字段，有效期要从
        ``/billing/meter/get-user-resource``（资源实例列表，WorkBuddy web
        「我的资源」同源，2026-10-23 实测 200）聚合：

        - 每条实例是一个订单周期（裂变包一天一条），带 ``CycleEndTime``
          （本周期作废时刻）与 ``Status``（0=生效中，3=已耗尽/已结束）。
        - 上游 summary 的 CycleTotal/Remain = **全部实例**（含已耗尽）的
          周期容量之和（实测对账一致），所以明细里那份额度是「账号当前的
          总盘子」。用户要的有效期是「现在还能用的这份额度到哪天作废」，
          口径取**生效中（Status=0）实例里最晚的 CycleEndTime**——它对
          订阅包等于月结周期结束、对裂变包等于最近一次发放的窗口结束。
          没有生效实例时退全实例最晚值（包还在盘子里，只是当前周期用完，
          界面照样该有个日期）。
        - ``ExpiredTime``（发放后固定过期）与这里无关：已耗尽实例的它
          全在过去，不解释当前余量还能用多久，不采用。
        - 任何失败（404/风控/形状变了）都吞成空表：summary 主数据照常
          出条目，只是没有「N 天后到期」。这是**第二数据源**，不能让它
          有把整卡额度打挂的能力。
        """
        try:
            expiry: dict[str, int] = {}
            all_ends: dict[str, list[int]] = {}
            offset = 0
            while offset < self._RESOURCE_MAX_ITEMS:
                payload = creds.api_post_as(
                    acct.id, "/billing/meter/get-user-resource",
                    {"Offset": offset, "Limit": self._RESOURCE_PAGE_SIZE})
                if payload.get("code") not in (0, None):
                    log.warning("codebuddy 资源实例查询失败（%s）: %s",
                                acct.id, payload.get("msg") or payload.get("code"))
                    return {}
                # api_post_as 拿的是未解包 envelope，实测形状恒为
                # {data: {Response: {Data: {TotalCount, Accounts}}}}；形状变了
                # 拿不到 rows/total 就自然落「空 rows → 下一轮 break」，或被
                # 外层 except 吞成空表——有效期不显示，额度数字照常。
                d = (((payload.get("data") or {}).get("Response") or {})
                     .get("Data") or {})
                rows = d.get("Accounts") or []
                total = d.get("TotalCount") or 0
                for it in rows:
                    if not isinstance(it, dict):
                        continue
                    code = it.get("PackageCode") or ""
                    if not code:
                        continue
                    end = parse_upstream_datetime(it.get("CycleEndTime"))
                    if end is None:
                        continue
                    if it.get("Status") == 0:
                        cur = expiry.get(code)
                        if cur is None or end > cur:
                            expiry[code] = end
                    all_ends.setdefault(code, []).append(end)
                offset += len(rows)
                if not rows:
                    if offset < total:
                        # 页提前空了但 TotalCount 声称还有:Limit 被上游忽略
                        # 或计数虚高。不空转——照常收手,留条日志可观察。
                        log.warning("codebuddy 资源实例翻页提前终止（%s）: "
                                    "offset=%d < TotalCount=%d",
                                    acct.id, offset, total)
                    break
                if offset >= total:
                    break
            # 没有生效实例的包退全实例最晚周期（见上）；全空的丢弃。
            for code, ends in all_ends.items():
                if code not in expiry and ends:
                    expiry[code] = max(ends)
            return expiry
        except Exception as e:  # noqa: BLE001 — 第二数据源失败不阻塞额度卡
            log.warning("codebuddy 资源包有效期查询失败（%s）: %s", acct.id, e)
            return {}


    def _quota_account_ids(self) -> dict[str, str]:
        """额度标签序号（``#N``，字符串）→ 账号 id，供负载均衡把权重落到人头上。

        编号口径取 ``failover.display_index``（额度标签的 ``#N`` 就是它产生的），
        不是 ``enumerate`` 的位次——codebuddy 的额度查询用 display_index 对齐
        面板快照，两者可能不同源（删号会留下 priority 空洞）。
        """
        try:
            didx = failover.display_index(self._region)
        except Exception:  # noqa: BLE001
            return {}
        return {str(v): str(k) for k, v in (didx or {}).items()}

    def quota_epoch(self) -> str:
        """quota 缓存代：账号列表一变（登录新号/删号/换顺位）旧快照就该作废。"""
        return quota_epoch_from(creds.list_accounts)

    # ---- 计费流水（WorkBuddy web「使用记录」同源接口，2026-09-06 实测） ----

    def usage_records(
        self,
        start: str = "",
        end: str = "",
        page_num: int = 1,
        page_size: int = 20,
        account_id: str = "",
    ) -> dict[str, Any]:
        """按请求粒度的积分消耗流水（/billing/meter/get-user-request-usage）。

        端点来自 WorkBuddy web（/profile/plans-usage 页 XHR 反查）。与签到/
        资源汇总同族：走 IDE 插件 Bearer 认证即可，**无需网页 cookie**；
        copilot.tencent.com 与 www.workbuddy.cn 同路径均实测 200。

        记录字段对应网页「使用记录」列：credit=实扣积分、model、client、
        requestTime、input（prompt 原文/截断）、requestId（crb-…）。
        start/end 格式 "YYYY-MM-DD HH:MM:SS"，缺省为最近 7 天。

        多账号：``account_id`` 给出时查指定账号；缺省查 failover 首账号
        （暂无 UI 消费方，管理接口 curl 即可查，暂不做跨账号聚合）。

        用途预留：管理页消费流水视图；或按 requestTime/model 把流水 credit
        回填 metrics，对上游 usage 缺失实扣的请求做对账。
        """
        if not account_id:
            accounts = creds.list_accounts()
            if not accounts:
                raise RuntimeError("codebuddy 没有任何账号（先 `buddy login codebuddy`）")
            account_id = accounts[0].id
        if not end:
            end = time.strftime("%Y-%m-%d %H:%M:%S")
        if not start:
            start = time.strftime("%Y-%m-%d %H:%M:%S",
                                  time.localtime(time.time() - 7 * 86400))
        body = {
            "startTime": start,
            "endTime": end,
            "pageNum": max(1, int(page_num)),
            "pageSize": min(100, max(1, int(page_size))),
        }
        payload = creds.api_post_as(account_id, "/billing/meter/get-user-request-usage", body)
        if payload.get("code") not in (0, None):
            raise RuntimeError(payload.get("msg") or f"code={payload.get('code')}")
        data = payload.get("data") or {}
        records = []
        for r in data.get("data") or []:
            if not isinstance(r, dict):
                continue
            records.append({
                "request_id": r.get("requestId"),
                "credit": r.get("credit"),
                "model": r.get("model"),
                "client": r.get("client"),
                "request_time": r.get("requestTime"),
                "input": (r.get("inputTrunc") or r.get("input") or "")[:200],
            })
        return {"total": data.get("total") or len(records), "records": records}

    async def forward(
        self,
        body: dict[str, Any],
        protocol: str,
        original: dict[str, Any] | None = None,
    ) -> StreamingResponse | JSONResponse:
        diagnostic("upstream_request", protocol=protocol, **body_summary(body))

        stream = bool(body.get("stream"))
        upstream_body = dict(body)

        # 归一化 tool_choice：object 形式 → 函数名字符串（上游只接受 string）
        if "tool_choice" in upstream_body:
            upstream_body["tool_choice"] = _normalize_tool_choice(upstream_body["tool_choice"])

        # 海外版风控：messages 第一条必须是 system，否则 11128 整单被拦
        # （2026-10-15 实测，仅 www.codebuddy.ai）。CN 不碰。
        if self._region == "global" and "messages" in upstream_body:
            upstream_body["messages"] = _ensure_leading_system(upstream_body["messages"])

        # ⚠ 以下两步的顺序**不能调换**（踩过一次）：
        #   1) 先把 developer 降级成 system —— 上游不认 developer，连干净内容
        #      都 400/11128（dsh 0.2.2 起的默认角色）；
        #   2) 再扫签名 —— 降级后的那条 system 才在扫描范围内。
        # 反过来写的话，降级前它是 developer（不在扫描名单里）、降级后又没人扫，
        # 签名照样漏过去。详见文件上方「11128 渠道校验：踩坑档案」。
        upstream_body = _demote_developer_role(upstream_body)
        upstream_body = _neutralize_leading_system(upstream_body)

        # 应用脱敏处理（脱敏开关是全局 state 的，与账号无关，循环外做一次）
        state = get_state()
        if state.enable_desensitize:
            upstream_body = desensitize_body(upstream_body, compact_harness=True)

        # 始终以流式方式请求上游（聚合或转发）
        upstream_body["stream"] = True
        upstream_body.setdefault("stream_options", {"include_usage": True})

        # ---- 多账号 failover：按顺位试可用账号，账号级错误冷却换号 ----
        # 带上 model：单模型限流（code 6004）的账号不该再被选中，但账号本身
        # 仍可用于其它模型（见 failover.mark_model_cooldown）。
        accounts = test_account.filter_candidates(failover.available_accounts(
            self._region, model=str(upstream_body.get("model") or "") or None))
        # 负载均衡（额度页开关，用户 2026-11-10 需求）：开启后不再固定从顺位
        # 第一开始，而是在**已通过过滤的**这批账号里按剩余积分加权抽一次排列。
        # 过滤（冷却/区/单模型限流）与关掉时完全一致——本步只改顺序。
        accounts = lb_mod.reorder(
            get_state(), self.id, accounts,
            model=str(upstream_body.get("model") or "") or None)
        if not accounts:
            hint = "" if self._region == "cn" else "（海外版）"
            model = str(upstream_body.get("model") or "")
            # 空候选有两种成因，**两种都要报出来**——只报一种会让用户照着错的
            # 方向干等：
            #
            #   a) 账号级冷却（额度耗尽 / 凭据失效）：等一会儿或充值就好，
            #      ``cooldown_report()`` 有内容；
            #   b) 该模型在这个账号上没有权限（400/11158）：打的是
            #      ``(账号, 模型)`` 复合键，``cooldown_report()`` **查不到**
            #      （它只查账号级键），所以这一条必须单独查、单独说。
            #
            # 为什么两种要同时报：混合场景下（付费号额度耗尽 + 免费号无权限）
            # 两边都非空，只报冷却会让用户以为「充钱/等待」能解决，可权限那部分
            # 永远好不了。2026-11-24 glm-5.4 上线后这是常态：免费号第一次请求
            # 就被打成复合冷却，付费号又常常额度见底。
            account_report = failover.cooldown_report()
            denied = ([a.id for a in failover.list_accounts()
                       if failover.model_cooldown_left(a.id, model)[0] > 0]
                      if model else [])
            if denied:
                parts = [f"{len(denied)} 个账号被上游判为「套餐不支持该模型」"
                         "（code 11158，需付费账号）"]
                if account_report:
                    parts.append(f"另有账号在冷却：{account_report}")
                raise HTTPException(
                    status_code=429,
                    detail={"error": {
                        "message": (f"codebuddy{hint} 没有账号能调用模型 {model}："
                                    + "；".join(parts)
                                    + "。权限问题等待不会恢复——请换模型，"
                                      "或给该通道加一个付费账号。"),
                        "type": "model_not_allowed"}})
            raise HTTPException(
                status_code=429,
                detail={"error": {
                    "message": (f"codebuddy{hint} 所有账号均在冷却中：{account_report}"
                                "；额度冷却到点自动恢复"),
                    "type": "rate_limit_error"}})
        last_exc: BaseException | None = None
        try:
            for i, acct in enumerate(accounts):
                try:
                    return await self._forward_once(
                        upstream_body, protocol, original, acct.id, stream)
                except HTTPException as e:
                    last_exc = e
                    # 账号级错误（401 凭据失效 / 429 额度）且还有下一个账号：
                    # 冷却换号；其余错误（502 通道级/业务 4xx）换号无意义，直接透传。
                    #
                    # 429 要再细分一层：``6004`` 是**单模型**限流（提示原文
                    # 「您也可以切换其他模型继续使用」），同账号换模型照常能用。
                    # 对它只冷却 (账号, 模型) 这一格、**不冷却账号**，但照样换号
                    # ——别的账号可能没被限。以前一律按账号级处理，导致一次 kimi
                    # 限流把 6 个账号全冷却 5 分钟，连 deepseek 都用不了。
                    if _is_account_error(e) and i < len(accounts) - 1:
                        if _is_model_scoped_429(e):
                            failover.mark_model_cooldown(
                                acct.id, str(upstream_body.get("model") or ""),
                                reason=f"HTTP 429 单模型限流: {str(e.detail)[:100]}")
                        else:
                            if e.status_code == 401 and failover.is_permanent_cred_error(e.detail):
                                # refresh_token 被吊销（401 invalid_grant）：标「凭据失效」
                                # （6h 落盘），**不再**叠普通 60s 账号冷却——tracker 每账号
                                # 只存一条，后写的 mark_cooldown 会把 cred 类别顶掉，弹窗
                                # 又变回「正常」。普通 401 仍走 60s 冷却（refresh 还能救）。
                                failover.mark_cred_invalid(acct.id,
                                                           reason=str(e.detail)[:120])
                            else:
                                failover.mark_cooldown(
                                    acct.id, quota=e.status_code == 429,
                                    reason=f"HTTP {e.status_code}: {str(e.detail)[:120]}")
                        continue
                    # 400 + 11158「该账号套餐不支持该模型」：不是账号坏了，是这一格
                    # 没授权。换号（别的号可能是付费账号）并只冷却 (账号, 模型)，
                    # 否则一个能用的付费号排在后面永远轮不到，用户看到的就是
                    # 「模型在目录里却一直 400」。
                    if _is_model_not_allowed(e) and i < len(accounts) - 1:
                        failover.mark_model_cooldown(
                            acct.id, str(upstream_body.get("model") or ""),
                            reason=f"HTTP 400 账号套餐不支持该模型: {str(e.detail)[:100]}")
                        continue
                    # 最后一个账号的 401 凭据吊销（refresh_token revoked）也要标，
                    # 否则它在弹窗里还是绿色「正常」（转发已经 401 了）。
                    if e.status_code == 401 and failover.is_permanent_cred_error(e.detail):
                        failover.mark_cred_invalid(acct.id, reason=str(e.detail)[:120])
                    raise
        except HTTPException as e:
            # 渠道级风控拦截（400 + 11128）：换账号没用，但**整条通道**该歇一会。
            # 流式路径的异常在 ``_forward_once`` 的首事件闸门里抛出、绕过了上面
            # 内层循环的 ``except HTTPException``，**到不了这里**——所以它由
            # ``_forward_once`` → ``_note_channel_block`` 自己记一笔（两处都标记
            # 是幂等的）。
            if _exc_is_channel_block(e):
                _note_channel_block(self.id, e)
            # 走到这是「最后一个账号也失败」或「非账号级错误透传」。anthropic 协议
            # 的错误体用标准形状（Claude Code 等 SDK 靠它渲染错误）；openai 协议
            # 维持「抛 HTTPException → 外层 exception handler 转 JSON」不变。
            if protocol == "anthropic":
                return JSONResponse(
                    status_code=e.status_code,
                    content={
                        "type": "error",
                        "error": {"type": "api_error", "message": str(e.detail)},
                    },
                )
            raise
        # 全部账号失败（循环正常跑完不该到这，兜底）
        raise last_exc or HTTPException(status_code=429, detail=failover.cooldown_report())

    async def _forward_once(
        self,
        upstream_body: dict[str, Any],
        protocol: str,
        original: dict[str, Any] | None,
        account_id: str,
        stream: bool,
    ) -> StreamingResponse | JSONResponse:
        """单账号实际转发（forward 的 failover 循环体）。"""
        # token 与 cred 同源拿取（headers 需要 uid/enterprise_id/machine_id 等
        # 账号级身份）；刷新是同步 httpx，放线程池避免阻塞事件循环。
        try:
            token, cred = await asyncio.to_thread(creds.ensure_account_token, account_id)
        except creds.AuthError as exc:
            raise HTTPException(
                status_code=401,
                detail={"error": {"message": f"codebuddy 账号 {account_id} 凭据不可用: {exc}",
                                  "type": "authentication_error"}}) from exc
        # metrics 账号归属（observability._instrument 预置的 holder dict；
        # 直接 forward 的调用方可能没有，判空跳过）
        meta = ACCOUNT_META.get()
        if isinstance(meta, dict):
            meta["account"] = account_id
        test_account.note_account(account_id)

        headers = {
            "User-Agent": "Mozilla/5.0 (compatible; Genie-IDE/1.0)",
            **creds.auth_headers_from_cred({**cred, "token": token}),
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        url = creds.endpoint(str(cred.get("region") or "cn")) + "/v2/chat/completions"

        # 🔍 调试：输出实际发送的IDE识别headers
        state = get_state()
        if state.logger:
            ide_headers = {k: v for k, v in headers.items()
                           if k.startswith("X-IDE-") or k == "X-Product-Version" or k == "X-Machine-Id"}
            diagnostic("upstream_ide_headers", account=account_id, **ide_headers)

        if stream:
            # 流式：直接转发。经包命名空间延迟解析而非模块顶层导入：测试以
            # monkeypatch.setattr(codebuddy_provider, "stream_upstream", ...) 打
            # 补丁时（见 test_endpoints_smoke），这里必须取到补丁后的对象。
            from buddy_proxy.codebuddy_provider import stream_upstream

            raw_gen = stream_upstream(url, headers, upstream_body, protocol, original)
            # 首事件闸门：预驱动到第一个 yield 再决定放行还是换号。
            # stream_upstream 撞非 200 时**首个 yield 就是错误帧**（吐完即
            # return）——此刻 StreamingResponse 还没建、客户端一个字节都没收到，
            # 把错误帧还原成 HTTPException 抛回 failover 循环可安全换号（防假
            # 成功：若直接放行，下游收到的是 200 SSE + error 事件，且换号机会
            # 就此丢失）。见到正常首块即 committed：缓冲重放 + 续跑，绝不重试。
            try:
                first = await raw_gen.__anext__()
            except StopAsyncIteration:
                first = None
            if first is not None:
                err_exc = _error_frame_to_exception(first, protocol)
                if err_exc is not None:
                    await raw_gen.aclose()
                    # 这里抛出的异常绕过 failover 内层循环的 except，直接到
                    # ``forward`` 的外层；渠道封禁必须在此标记，否则整条通道
                    # 不会进冷却、model_order 每次都白撞第一档（2026-11-07）。
                    if _exc_is_channel_block(err_exc):
                        _note_channel_block(self.id, err_exc)
                    raise err_exc

            async def _replay():
                if first is not None:
                    yield first
                async for chunk in raw_gen:
                    yield chunk

            return StreamingResponse(
                _replay(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "Connection": "close"},
            )
        else:
            # 非流式：聚合后返回（延迟解析理由同上）。collect_upstream 撞非 200
            # 在返回前 raise HTTPException(status_code=…)，failover 循环接得住，
            # 这里**必须让它 raise**、不能吞成 JSONResponse——否则撞错的账号
            # 不会被冷却、也不会换下一个账号。
            from buddy_proxy.codebuddy_provider import collect_upstream, convert_nonstream

            collected = await collect_upstream(url, headers, upstream_body, protocol)
            return JSONResponse(content=convert_nonstream(collected, protocol, original))


# 默认 CodeBuddy provider 单例（供 forward_chat 默认路径调用）。
# 定义在 CodeBuddyProvider 类之后，实例化安全。
_default_codebuddy = CodeBuddyProvider()
