"""raccoon 多账号 failover：稳定主备 + 内存冷却。

核心冷却状态机收敛到 :class:`buddy_proxy.core.account_failover.CooldownTracker`
（antigravity/qoder/trae/kimi 共用）。本模块只保留 raccoon 自己的失败语义：

- **账号级冷却**（60s）：401/403——会话失效或普通上游拒绝。
- **额度冷却**（300s）：402 / 积分耗尽。
- **风控冷却**（30min）：``200108``——上游明确判定整号异常调用，不能
  和普通账号冷却混为一谈；管理页要据此显示「风控冷却」与剩余时长。
- **模型级冷却**（``账号\\x00模型``）：``429 user_model_rate_limited``——这是
  **账号×模型**的频率窗口，恢复中位数 25 分钟，只挡这一个模型，不该把整号
  摘掉（同账号其它模型仍可用）。
- **需重新登录**（长冷却）：会话被上游判死（``needs_relogin``）。有手机号+
  密码时优先自动重登（见 ``login.relogin_account``），没有才冷却并提示用户。

永远从优先级最高的可用账号开始（导入顺序即优先级），坏账号靠冷却被临时
摘出候选。

**冷却落盘（本通道是唯一开启的）**：``core/account_failover`` 默认不落盘——
60s / 5min 的短冷却重启清零无害，重探一次的代价远小于带着不信任启动。但 raccoon
的**风控冷却**（200108，30 分钟）不成立：重探不是免费的，重探本身就是「异常
调用」。2026-11-26 01:50:41 实测：5 个号全在冷却中 → 重启 → 冷却随进程消失
→ 新进程 +3 秒内全部重打上游 → 同一秒重新判风控、重新冷却 30 分钟，该区间
39 次请求 0 次成功。重启等于主动延长封禁。所以只对超过阈值的冷却落盘
（见 ``_new_tracker``），短冷却仍是纯内存。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from ..core.account_failover import CooldownTracker, diagnose_available
from . import rate_limit, token_budget
from .credentials import (
    AccountRef,
    has_relogin_cred,
    list_accounts,
    load_account_cred,
    raccoon_state_dir,
    token_expiry_epoch,
)

log = logging.getLogger(__name__)

#: 模型级冷却键的分隔符（账号 id 不含 \x00）。
_MODEL_KEY_SEP = "\x00"

#: 冷却快照文件名（落在 raccoon 自己的状态目录，与凭据同目录）。
_COOLDOWN_FILE = "cooldowns.json"

#: 只有冷却时长不低于它才落盘。取值覆盖 raccoon 全部的长冷却档位：风控 30min
#: （_RISK_CONTROL_COOLDOWN_S）、需重登 1h（_RELOGIN_COOLDOWN_S）；而 60s 的
#: 账号级 / 模型级短冷却在阈值之下，保持纯内存——重启重探它们是免费的。
_PERSIST_MIN_SECONDS = 300.0


def _cooldown_path() -> Path:
    return raccoon_state_dir() / _COOLDOWN_FILE


def _new_tracker() -> CooldownTracker:
    """构造带持久化的 tracker，并对账掉已删账号的键。

    **对账**（持久化后才需要）：旧进程的快照里可能有用户后来删掉的账号。进程
    重启本来会把它清掉，落盘后它会跨重启一直活着；而 ``clear(账号id)`` 清不掉
    模型级复合键（键是 ``账号\\x00模型`` 拼出来的，不等于账号 id）。这里按当前
    真实账号列表过一遍：不是任何现存账号的键、也不是任何现存账号的复合键，剔除
    并回写。账号列表读不出来（None/异常）时**不动**快照——宁可多留一条幽灵冷却
    （最多让一个不存在的账号「被跳过」，无害），也不能把活账号的冷却误删。
    """
    # 传**函数**而不是路径：本模块的 tracker 在 import 时构造，那时把路径定死
    # 的话，之后环境变量（RACCOON_STATE_DIR）再变它也不跟——测试夹具想隔离
    # 状态目录隔不掉，冷却会写进真实目录。
    tracker = CooldownTracker(
        persist_path=_cooldown_path,
        persist=True,
        persist_min_seconds=_PERSIST_MIN_SECONDS,
    )
    try:
        alive = {str(a.id) for a in (list_accounts() or ())}
    except Exception:  # noqa: BLE001 - 见 docstring：读不到账号列表就不对账
        return tracker
    if not alive:
        return tracker
    stale = [k for k, (left, _kind) in tracker.snapshot().items()
             if left > 0 and not _key_belongs(k, alive)]
    if stale:
        for key in stale:
            tracker.clear(key)
    return tracker


def _key_belongs(key: str, alive: set[str]) -> bool:
    """冷却键是否属于现存账号：账号 id 本身，或 ``账号id\\x00模型`` 复合键。"""
    if key in alive:
        return True
    acct, sep, _model = key.partition(_MODEL_KEY_SEP)
    return bool(sep) and acct in alive


#: 模块级冷却状态机（账号级，收敛自各通道的 copy-paste 实现）。
_tracker = _new_tracker()

#: 活引用 tracker 内部 dict（测试直接清空用）。
_cooldowns = _tracker._cooldowns

#: 上游「该账号 × 该模型」频率窗口的冷却首枪时长。实测恢复中位数 25 分钟，
#: 但首枪给 60s 就够——真有持续限流会在下一次尝试时翻倍。
_MODEL_RATE_COOLDOWN_S = 60.0

#: 会话被判死后的冷却（没有密码可自动续期时）。
_RELOGIN_COOLDOWN_S = 3600.0


def _model_key(account_id: str, model: str) -> str:
    return f"{account_id}{_MODEL_KEY_SEP}{model}"


def is_model_rate_limited(code: int, error_code: str = "", message: str = "") -> bool:
    """是不是「账号 × 模型」的频率窗口（429 ``user_model_rate_limited``）。

    与账号级 429（积分耗尽）区分：前者只挡这一个模型，后者整号停摆。
    """
    if error_code == "user_model_rate_limited":
        return True
    text = (message or "").lower()
    if "user_model_rate_limited" in text or "rate_limited" in text:
        return True
    return code == 429 and "model" in text


#: 上游 200108 的实测封禁时长分档（秒）。2026-11-30 用 11-23 ~ 11-29 的 28 天
#: metrics 重新标定，n=36 次风控命中，量「命中到该账号下一次真正成功」的间隔：
#:
#:     min=0min  p25=248min  中位=388min  p75=731min  max=870min
#:     ≤60min 覆盖 2/36 · ≤240min 9/36 · ≤480min 24/36 · ≤720min 27/36 · ≤1440min 36/36
#:
#: 分布是**双峰**的，这决定了不能用一个固定值：
#:
#: * 一簇在 ≤60min（2/36）——短封，退避到点就该重试；
#: * 主体在 4~12h；
#: * 长尾到 14.5h，但**没有超过 24h 的**（36/36 在 1440min 内恢复）。
#:
#: 所以第一次取 12h（覆盖 27/36），连续命中翻倍到 24h 封顶。24h 是实测上界，
#: 再长没有依据、只会白白闲置；而第一次就取 24h 会让一半账号闲置一倍时间。
#:
#: ⚠ 这个值不是「上游承诺的惩罚时长」，它只是**退避**：不知道封多久时，
#: 挑一个大多数情况够用、且被证明不会永远等不到的值。所以配合下面的半开探路
#: （``probe_target``）——退避到点必须先探一次，探失败才翻倍，而不是闷头等满。
_RISK_CONTROL_COOLDOWN_S = 43200.0

#: 同一账号**连续**被风控时的退避档位（秒）。第一次 12h，之后翻倍到 24h 封顶。
#:
#: 为什么需要递进：12h 只覆盖 27/36，剩下 9 次（最长 870min = 14.5h）会在退避
#: 到点时账号其实还封着，探路会被再拒一次——那次拒绝本身又算一次「异常调用」，
#: 等于自己把封禁续上。递进让第二次起自动退到更保守的档位。
#:
#: 键是「连续命中次数」，任何一次成功请求都会把计数清零（见 ``note_risk_recovered``）。
_RISK_CONTROL_ESCALATION_S = (43200.0, 86400.0)

#: 判定「连续」的窗口：距上次风控命中不超过这么久，才算同一轮连续风控。
#: 取 24h——比最长的单次封禁（870min≈14.5h）宽，但又不至于把隔天的偶发命中
#: 串成一次。
_RISK_CONTROL_STREAK_WINDOW_S = 86400.0

#: 「半开」探路：冷却到点后不是立刻把它当健康账号全速打，而是只放**一个**请求
#: 出去试水；成功才解除，失败就翻倍退避。
#:
#: 为什么必须这样：上游 200108 是**账号级**判定，探路请求一旦被拒，不只是浪费
#: 一次额度——它本身就是新的「异常调用」，会把封禁窗口续上。2026-11-28 02:07
#: 实测过一次连锁：一个客户端请求在同一秒把两个号撞成风控，随后冷却到点的探路
#: 又把剩下几个号挨个锁住，5 个号全挂、连续几小时无一可用。
#:
#: 实现放在 ``available_accounts``：冷却已到点但还没探过的号，只有在
#: 「本次请求没有任何其它可用账号」时才放出去（即探路时刻只有 1 个在途），
#: 避免探路请求与正常流量叠在一起，让上游看到「刚解封就并发」。
PROBE_AFTER_COOLDOWN_S = 0.0  # 冷却到点即进入待探路状态（语义常量，见 probe_target）

#: 每个账号最近一次风控命中的时刻（单调递增的 wall clock 秒）。用于判断「连续」，
#: 只放内存：重启后计数清零可以接受——重启本身已经让账号歇了一会儿，重新从
#: 12h 起算不会更糟。
_risk_last_hit: dict[str, float] = {}
_risk_streak: dict[str, int] = {}
_risk_lock = threading.Lock()

#: 被账号级限制过、且**还没有过一次成功请求**的账号。冷却到点后必须半开探路。
#:
#: 单独一张表而不是靠 ``_risk_streak > 0``：streak 只在内存里，进程重启就清零，
#: 而冷却标记是落盘的（``cooldowns.json``）。重启后从盘上恢复冷却后，streak
#: 说「没命中过」、盘说「曾经被封」——以盘为准，见 ``_restore_probe_pending``。
_probe_pending: set[str] = set()

#: 待探路账号的类别（``risk_control`` / ``client_blocked``）。200109 的探路要
#: 错峰并带全池熔断，200108 不需要，所以不能只存一个集合。
_probe_kind: dict[str, str] = {}

#: 200109 半开探路的全局节流（2026-12-15 9 个号在同一小时陆续 200109 后加）。
#: 即使一次只放一个探路请求，成功后下一请求立刻探下一个号，上游看到的仍是
#: 「同一批号接连解封、接连试探」；探路再吃一次 200109 更说明池子还在被盯。
#: * 一个 200109 号探路成功后，至少隔这么久才放下一个 200109 待探号；
#: * 任何一次新的 200109（含探路再次被拒）都让全池 200109 探路暂停这么久。
CLIENT_PROBE_SPACING_S = 15 * 60.0
CLIENT_PROBE_FUSE_S = 60 * 60.0
_client_probe_next_at = 0.0

#: 探路状态落盘文件。``cooldowns.json`` 只保留未过期的冷却，重启时若一个
#: 200109 号的冷却刚好已到期，它的「待探路」标记就会随过期条目一起消失，
#: 重启后直接被当成健康号全速打。所以待探路集合（含已过期但未证明恢复的）
#: 另存一份，跨重启保留到 ``note_risk_recovered`` 真正成功为止。
_PROBE_STATE_FILE = "probe_pending.json"


def _probe_state_path() -> Path:
    return raccoon_state_dir() / _PROBE_STATE_FILE


def _load_probe_state() -> tuple[dict[str, str], float]:
    """读盘上的待探路状态；损坏/缺失都当空，不影响启动。"""
    try:
        raw = json.loads(_probe_state_path().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}, 0.0
    if not isinstance(raw, dict):
        return {}, 0.0
    pending_raw = raw.get("pending")
    pending: dict[str, str] = {}
    if isinstance(pending_raw, dict):
        for aid, kind in pending_raw.items():
            if isinstance(aid, str) and aid and kind in _ACCOUNT_LEVEL_KINDS:
                pending[aid] = str(kind)
    next_raw = raw.get("client_probe_next_at")
    next_at = (float(next_raw) if isinstance(next_raw, (int, float))
               and not isinstance(next_raw, bool) else 0.0)
    return pending, max(0.0, next_at)


def _persist_probe_state() -> None:
    """best-effort 原子写待探路状态：写失败只影响重启恢复，不能影响转发。"""
    try:
        with _risk_lock:
            pending = {aid: _probe_kind.get(aid, "risk_control")
                       for aid in _probe_pending}
            next_at = _client_probe_next_at
        path = _probe_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(
            json.dumps({"version": 1, "pending": pending,
                        "client_probe_next_at": next_at}),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001
        log.debug("raccoon probe state persist failed", exc_info=True)


def _risk_cooldown_seconds(account_id: str) -> float:
    """按该账号的连续命中次数给出本次风控冷却时长（并推进计数）。"""
    now = time.time()
    with _risk_lock:
        last = _risk_last_hit.get(account_id, 0.0)
        if now - last > _RISK_CONTROL_STREAK_WINDOW_S:
            streak = 0
        else:
            streak = _risk_streak.get(account_id, 0)
        idx = min(streak, len(_RISK_CONTROL_ESCALATION_S) - 1)
        _risk_last_hit[account_id] = now
        _risk_streak[account_id] = streak + 1
    return _RISK_CONTROL_ESCALATION_S[idx]


def note_risk_recovered(account_id: str) -> None:
    """该账号成功请求了一次：清掉连续限制计数与待探路标记。

    只有真成功才清——这正是「半开」的含义：探路失败会再次 mark，计数继续
    往上走，退避更长。200109 号探路成功还要把下一个 200109 待探号往后错开
    ``CLIENT_PROBE_SPACING_S``，避免同一批解封号被接连试探。
    """
    global _client_probe_next_at
    now = time.time()
    changed = False
    with _risk_lock:
        _risk_streak.pop(account_id, None)
        _risk_last_hit.pop(account_id, None)
        was_pending = account_id in _probe_pending
        kind = _probe_kind.pop(account_id, None)
        if was_pending:
            _probe_pending.discard(account_id)
            changed = True
            if kind == "client_blocked":
                _client_probe_next_at = max(
                    _client_probe_next_at, now + CLIENT_PROBE_SPACING_S)
    if changed:
        _persist_probe_state()


def _restore_probe_pending() -> None:
    """从持久化冷却 + 待探路状态文件恢复（进程启动时调一次）。"""
    global _client_probe_next_at
    try:
        active = {k: kind for k, (left, kind) in _tracker.snapshot().items()
                  if left > 0 and kind in _ACCOUNT_LEVEL_KINDS}
    except Exception:  # noqa: BLE001 - 读不到快照就当没有，不影响启动
        active = {}
    persisted, persisted_next = _load_probe_state()
    merged: dict[str, str] = dict(persisted)
    merged.update(active)
    # 对账掉已删账号；读不到账号列表（空/异常）时不动，避免误删待探路标记。
    try:
        alive = {str(a.id) for a in (list_accounts() or ())}
    except Exception:  # noqa: BLE001
        alive = set()
    if alive:
        merged = {aid: kind for aid, kind in merged.items() if aid in alive}
    with _risk_lock:
        _probe_pending.update(merged)
        _probe_kind.update(merged)
        if persisted_next > _client_probe_next_at:
            _client_probe_next_at = persisted_next


def risk_streak(account_id: str) -> int:
    """当前连续风控次数（诊断/面板用）。"""
    with _risk_lock:
        return _risk_streak.get(account_id, 0)


#: 上游「账号级限制」的两个业务码，含义与时长不同，**必须分开**：
#:
#: * ``200108``「系统检测到当前账号存在异常调用，模型调用功能已暂时受限」——
#:   模型调用受限，实测恢复中位 388min、最长 870min（n=36）。
#: * ``200109``「检测到异常调用或非官方客户端访问，账号已临时限制使用，限制将在
#:   **几小时后**自动解除，**期间不支持提前恢复**」——整号限制，上游明说不可
#:   提前解封。
#:
#: 2026-11-30 实测发现：``200109`` 原来**完全没被识别**。它的文案里是
#: 「检测到异常调用」，而 :func:`is_account_risk_control` 只匹配「存在异常调用」，
#: 差两个字就落到兜底的 ``mark_cooldown`` = **60 秒**冷却。于是上游说「几小时后
#: 解除」，我们每分钟重打一次，每次都是新的「非官方客户端访问」——
#: 这直接解释了用户感知的「冷却时间不对」和「越禁越久」。
CODE_RISK_CONTROL = "200108"
CODE_CLIENT_BLOCKED = "200109"

#: 上游对**请求内容**的安全审核拒绝（``400 + 100041``，文案「Inappropriate
#: input/output rejected for security reasons」）。
#:
#: 它与上面两个账号级风控码的性质完全不同，**不能**混为一谈：
#:
#: * 200108/200109 是「这个账号被限制了」——换号有意义，且必须冷却；
#: * 100041 是「这段内容我不收」——换哪个账号都是同一个答案。
#:
#: 2026-12-06 实测事故：一个触发内容审核的 prompt，把 9 个账号依次撞了一遍，
#: 全部回 100041，于是 9 个账号**全被冷却 1 分钟**、整个
#: ``sn-kimi-k3-1-pro`` 目标又冷却 5 分钟，用户看到的是「所有账号都可用却不
#: 让我用」。实际上账号一个都没坏，只是这段内容上游不收。
CODE_CONTENT_REJECTED = "100041"

#: 零余额账号的业务码（``400 + 1000007``，文案「积分余额不足，请充值后重试」）。
#: 实测不是文档里的 402——认不出来就会落进 60s 兜底冷却，见
#: :func:`is_credit_exhausted` 的说明。
CODE_NO_CREDIT = "1000007"

#: ``200109`` 的退避档位（秒）。上游只说「几小时」，没有给具体时长，所以取
#: 4h 起步（「几小时」的下沿），连续命中翻倍到 24h。比 200108 短是因为它的
#: 文案明确限定在「几小时」，而 200108 的实测中位数就有 6.5h。
_CLIENT_BLOCKED_ESCALATION_S = (14400.0, 86400.0)


def is_account_risk_control(code: int, error_code: str = "",
                            message: str = "") -> bool:
    """是否是**账号级风控**（``200108`` 或 ``200109``）。

    与模型级限流（``user_model_rate_limited``）必须分开：

    * 模型级只挡一个模型，其它模型还能用；
    * 账号级是**整个账号**被限制，必须整号长冷却——否则每个模型都去撞一次，
      等于持续给上游发「异常调用」信号，把风控窗口越拉越长
      （2026-11-23 实测：账号已冷却时并发重试，同一秒打出 4 条 429）。
    """
    if str(error_code) in (CODE_RISK_CONTROL, CODE_CLIENT_BLOCKED):
        return True
    text = (message or "")
    if CODE_RISK_CONTROL in text or CODE_CLIENT_BLOCKED in text:
        return True
    # 文案兜底：两个码的措辞不同（「存在异常调用」vs「检测到异常调用或非官方
    # 客户端访问」），所以**不能**只匹配其中一种说法——只匹配前者就漏掉了
    # 200109，而它是更重的那一档。
    return "异常调用" in text or "非官方客户端" in text


def is_client_blocked(code: int, error_code: str = "", message: str = "") -> bool:
    """是否 ``200109``（整号封禁，上游明说不可提前解除）。"""
    if str(error_code) == CODE_CLIENT_BLOCKED:
        return True
    text = message or ""
    return CODE_CLIENT_BLOCKED in text or "非官方客户端" in text


def is_content_rejected(code: int, error_code: str = "", message: str = "") -> bool:
    """是否上游按**内容安全**拒绝了这次请求（``400 + 100041``）。

    判据刻意收得很窄：必须是 400 且错误码命中，或文案里出现上游那句原文。
    不能只凭「400」判定——400 也可能是参数/模型名错误，那些换了号同样没用，
    但错误的成因不同，混进来会让日志失去区分度。

    这个判定**只影响冷却与换号**（见 ``provider.forward`` 的调用点），不改
    任何重试/计费逻辑。
    """
    if str(error_code) == CODE_CONTENT_REJECTED:
        return True
    # 文案兜底：上游偶尔把码放进 message 里而 error_code 抠不出来。
    return "inappropriate input/output" in (message or "").lower()


def is_credit_exhausted(code: int, error_code: str = "", message: str = "") -> bool:
    """积分是否耗尽（整号停摆，不是单模型限流）。

    必读 ``CODE_NO_CREDIT``（``1000007``）：真实上游的零余额账号回的是
    **HTTP 400 + 业务码 1000007 +「积分余额不足，请充值后重试」**，不是文档里
    的 402。2026-12-10 的日志里 39 次「账号 400」全部是这个码，但因为这里
    不认，它们全落进了兜底分支的**短冷却 60s**——账号每分钟被捞回来撞一次，
    一条请求能把 9 个号依次撞完，最后报成「通道故障」。
    """
    if code == 402 or str(code) == "402":
        return True
    if str(error_code) in _NO_CREDIT_CODES:
        return True
    text = (message or "").lower()
    return (error_code in ("insufficient_credits", "credits_exhausted", "no_credit")
            or "积分不足" in text or "积分余额不足" in text
            or "insufficient credit" in text)


#: 「零余额」的业务码。``1000007`` 是实测（见 :func:`is_credit_exhausted`）；
#: 另外两个是上游文档/历史版本里出现过的写法，留着无额外风险。
_NO_CREDIT_CODES = frozenset({CODE_NO_CREDIT, "insufficient_credits",
                              "credits_exhausted", "no_credit"})


def _client_blocked_seconds(account_id: str) -> float:
    """``200109`` 的退避时长（按该账号连续命中次数递进，4h → 24h）。

    与 :func:`_risk_cooldown_seconds` 共用 ``_risk_streak`` 计数：两个码都属于
    「账号级限制」，交替出现时应当一起升级，而不是各自从头算。
    """
    return _escalate(account_id, _CLIENT_BLOCKED_ESCALATION_S)


def _escalate(account_id: str, ladder: tuple[float, ...]) -> float:
    """推进连续命中计数并返回本次应使用的退避秒数。"""
    now = time.time()
    with _risk_lock:
        last = _risk_last_hit.get(account_id, 0.0)
        streak = 0 if now - last > _RISK_CONTROL_STREAK_WINDOW_S else _risk_streak.get(account_id, 0)
        idx = min(streak, len(ladder) - 1)
        _risk_last_hit[account_id] = now
        _risk_streak[account_id] = streak + 1
    return ladder[idx]


def mark_cooldown(account_id: str, *, retry_after: str | None = None,
                  quota: bool = False, risk_control: bool = False,
                  client_blocked: bool = False,
                  reason: str = "") -> float:
    """把账号冷却一段时间。``retry_after``（Retry-After 头）优先于默认时长。

    ``risk_control`` 单独留档，避免面板把 200108 风控和 60s 网络/会话抖动
    都显示成同一种「账号冷却」；这个类别也会随长冷却一起落盘。
    """
    global _client_probe_next_at
    if client_blocked:
        # 200109 单独一档：上游说「几小时、不支持提前恢复」，套用 200108 的
        # 12h 起步会白等一倍，套用 60s 兜底则等于每分钟去撞一次。
        seconds = retry_after or str(int(_client_blocked_seconds(account_id)))
        now = time.time()
        with _risk_lock:
            _probe_pending.add(account_id)
            _probe_kind[account_id] = "client_blocked"
            # 新的 200109（包括探路再次被拒）→ 全池 200109 探路熔断这么久。
            _client_probe_next_at = max(
                _client_probe_next_at, now + CLIENT_PROBE_FUSE_S)
        _persist_probe_state()
        # 200109 不只是这个号的事：池子里有一个被盯上，其它的会更快被牵连
        # （2026-12-03 远端 16:00 那轮，第一个号 50 条才倒、后面 24–31 条就倒）。
        # 所以同时触发全池 token 预算减半，并登记它的解封慢启动。
        token_budget.budget().note_client_blocked(account_id)
        return _tracker.mark(account_id, retry_after=seconds,
                             kind="client_blocked",
                             reason=reason, log=log)
    kind = "risk_control" if risk_control else "quota" if quota else "account"
    if risk_control:
        # 计数**必须**先推进，与有没有 Retry-After 无关。
        #
        # 一开始写成 ``if risk_control and not retry_after``——review 时发现上游
        # 200108 是可能带 Retry-After 头的，那条路径不推进计数，于是「解封即
        # 再犯」的账号会永远停在 12h、按 12h 周期反复撞，递进形同虚设。
        with _risk_lock:
            _probe_pending.add(account_id)
            _probe_kind[account_id] = "risk_control"
        _persist_probe_state()
        escalated = _risk_cooldown_seconds(account_id)
        # 时长仍优先尊重上游给的 Retry-After（那是一手信息），没有才用递进值。
        seconds = retry_after or str(int(escalated))
        return _tracker.mark(account_id, retry_after=seconds,
                             kind=kind, reason=reason, log=log)
    return _tracker.mark(account_id, retry_after=retry_after,
                         kind=kind, reason=reason, log=log)


def mark_model_cooldown(account_id: str, model: str, *,
                        retry_after: str | None = None, reason: str = "") -> float:
    """只冷却「账号 × 模型」这一个组合（429 频率窗口）。"""
    return _tracker.mark(_model_key(account_id, model),
                         retry_after=retry_after, kind="quota",
                         reason=reason, log=log)


def model_cooldown_left(account_id: str, model: str) -> tuple[float, str]:
    return _tracker.left(_model_key(account_id, model))


def mark_relogin_needed(account_id: str, reason: str = "") -> float:
    """会话被判死且无法自动续期：长冷却，等用户重新导入。"""
    return _tracker.mark(account_id, retry_after=str(int(_RELOGIN_COOLDOWN_S)),
                         kind="account",
                         reason=reason or "会话失效，需重新登录", log=log)


def clear_cooldown(account_id: str) -> None:
    """清掉该账号的冷却标记（删除账号后调用，防内存残留）。

    必须连「账号\\x00模型」复合键一起清：``mark_model_cooldown`` 的键是拼接出来
    的，不等于账号 id，只 ``clear(账号id)`` 清不掉它。持久化前漏掉无所谓（进程
    重启清空）；落盘后复合键会一直活着——账号删了、它的模型级冷却还在盘上，
    重启后被恢复成谁也对不上的幽灵条目。删除账号当下就得清干净，不能等重启时
    的对账（那只是兜底）。
    """
    _tracker.clear(account_id)
    prefix = f"{account_id}{_MODEL_KEY_SEP}"
    for key in [k for k, (left, _kind) in _tracker.snapshot().items()
                if left > 0 and k.startswith(prefix)]:
        _tracker.clear(key)


def cooldown_left(account_id: str) -> tuple[float, str]:
    """剩余冷却秒数与类别（0, "" 表示没在冷却）。"""
    return _tracker.left(account_id)


def _needs_probe(account_id: str) -> bool:
    """该账号是否「被账号级限制过、冷却已到点、但还没用一次成功证明恢复」。

    两个来源都要认，缺一个就有漏洞：

    * 内存里的 ``_risk_streak``（本进程内命中过、还没成功过）；
    * **持久化的冷却类别**——进程重启会把 ``_risk_streak`` 清零，但
      ``cooldowns.json`` 里的 ``risk_control`` / ``client_blocked`` 标记还在。
      只看内存就会出现：重启 → 冷却到点 → 直接当健康号全速打 → 又撞一次封禁。
      2026-11-26 01:50 实测过这个循环（那时还没有探路机制，5 个号全在冷却、
      重启后 +3 秒全部重打上游）。

    用一个「已证明恢复」的集合做判据，比看计数更直接：命中就记进 ``_needs_probe``，
    成功（``note_risk_recovered``）才摘掉。
    """
    with _risk_lock:
        return account_id in _probe_pending


#: 属于「账号级限制」的冷却类别（都走半开探路）。
_ACCOUNT_LEVEL_KINDS = ("risk_control", "client_blocked")


def risk_control_left(account_id: str) -> float:
    """剩余的账号级限制冷却秒数（200108 / 200109）；否则为 0。"""
    left, kind = cooldown_left(account_id)
    return left if kind in _ACCOUNT_LEVEL_KINDS and left > 0 else 0.0


def probe_target(*, now: float | None = None) -> str | None:
    """挑一个「风控冷却刚到期、可以放一个请求试水」的账号；没有则 ``None``。

    **不需要手工还位**：占位由 ``rate_limit.limiter().inflight(id)`` 自动判定——
    请求发出就计入在途，:meth:`Lease.release` 时归零。早先用一张 ``set`` 手工
    维护，但 ``forward()`` 有十几条 return/continue 分支（限流跳过、token 刷新
    失败、上游 4xx、首事件闸门失败…），漏一条这个号就永远不再被探路，而且是
    静默失效。借在途计数就没有「谁忘了还」这个问题。

    同一时刻全通道只放一个探路请求：只要**任何**待探路账号还在途，就返回
    ``None``（原实现只检查遍历到的第一个待探号，别的待探号在途时可能放行
    第二个）。200109 待探号还受全局 ``_client_probe_next_at`` 约束：成功探路
    后错峰 ``CLIENT_PROBE_SPACING_S``，新的 200109/探路失败熔断
    ``CLIENT_PROBE_FUSE_S``。
    """
    now = time.time() if now is None else float(now)
    accts = list_accounts()
    with _risk_lock:
        pending = set(_probe_pending)
        kinds = dict(_probe_kind)
        next_at = _client_probe_next_at
    for a in accts:
        if a.id in pending and rate_limit.limiter().inflight(a.id) > 0:
            return None  # 上一次探路还没回来，先别放新的
    for a in accts:
        if cooldown_left(a.id)[0] > 0:
            continue
        if a.id not in pending:
            continue
        if kinds.get(a.id, "risk_control") == "client_blocked" and now < next_at:
            continue
        return a.id
    return None


def is_probing(account_id: str) -> bool:
    """该账号是否正处于探路（已被放出去、结果未归）。"""
    return _needs_probe(account_id) and rate_limit.limiter().inflight(account_id) > 0


def _last_risk_hit(account_id: str) -> float:
    with _risk_lock:
        return _risk_last_hit.get(account_id, 0.0)


#: 普通流量按「最久未使用」轮转，而不是稳定主备。2026-12-06 实测旧策略在
#: 12:49 重启后把前三个号各打到 50 次并相继 200109，池内其它号只用了几次。
#: 用实际发送时间排序：被封/到阈值的账号从候选剔除后自然换下一个健康号，
#: 不会像固定计数器那样把跳过和新增账号的顺序弄乱。进程重启后从日志回填。
_last_used: dict[str, float] = {}
_last_used_lock = threading.Lock()


def _reset_spread() -> None:
    """清空公平轮转历史（服务重载/测试隔离；不清限流与冷却）。"""
    with _last_used_lock:
        _last_used.clear()


def spread_accounts(accounts: list[AccountRef]) -> list[AccountRef]:
    """最久未使用的健康账号排前面；同秒未用过的保持账号配置顺序。"""
    with _last_used_lock:
        return sorted(accounts, key=lambda a: _last_used.get(a.id, 0.0))


def note_request_sent(account_id: str, *, now: float | None = None) -> None:
    """真正发出请求时记录选号时间（失败也记录：上游同样看到了这次请求）。"""
    with _last_used_lock:
        _last_used[account_id] = time.time() if now is None else float(now)


def restore_usage(rows: list[dict[str, Any]], *, now: float | None = None) -> None:
    """从已有请求日志恢复轮转位置及本地限流窗口（只补，不重复累计）。

    预算原来只在内存里，重启后 24h 累计归零，防护形同虚设；这里以日志的
    wall-clock ts 对齐到单调时钟，只恢复仍在 24h 内的 raccoon 成功请求。
    启动时调用一次；运行中新增请求仍走各窗口自己的 record，不能每轮重灌。
    """
    import time as _time

    wall_now = _time.time()
    mono_now = _time.monotonic()
    now_mono = mono_now if now is None else float(now)
    recent = [r for r in rows
              if r.get("provider") == "raccoon"
              and isinstance(r.get("ts"), (int, float))
              and 0 < wall_now - float(r["ts"]) <= token_budget._WIN_DAY_S
              and not r.get("error") and int(r.get("status") or 0) < 400]
    # 只认已结算且带 prompt 量的行：和运行时 record 的口径一致，不能把失败
    # 请求当消耗，也不能凭空猜 usage 缺失的行。
    recent.sort(key=lambda r: float(r["ts"]))
    # 先整体记完、再翻轮转位：24h 累计是重灌无妨的幂等护栏，可「最久未用」
    # 必须保持原始先后——中途重灌会把 window/budget 推后，但 _last_used 只跟
    # 日志时间走。
    for row in recent:
        aid = str(row.get("account") or "")
        if not aid:
            continue
        mono = now_mono - (wall_now - float(row["ts"]))
        rate_limit.window().record(aid, now=mono)
        prompt = row.get("prompt_tokens")
        if isinstance(prompt, (int, float)) and not isinstance(prompt, bool):
            token_budget.budget().record(aid, int(prompt), now=mono)
    with _last_used_lock:
        for row in recent:
            aid = str(row.get("account") or "")
            if aid:
                _last_used[aid] = float(row["ts"])


def available_accounts(model: str = "") -> list[AccountRef]:
    """当前可用的账号（按 failover 顺位）：剔除冷却中的。

    ``model`` 给定时同时剔除「该账号 × 该模型」被限流的组合——这是关键：
    模型级 429 不该把整号摘掉，同账号其它模型仍要能用。
    """
    accts = list_accounts()
    # 半开探路：风控冷却已到点、但还没被成功请求清零的号，**不能**直接当成
    # 健康号参与正常选号——它们只是「可能已经解封」。这类号统一排队，等
    # probe_target() 逐个放出去试水，一次只放一个。
    probe_holder = probe_target()
    budget = token_budget.budget()
    out: list[AccountRef] = []
    for a in accts:
        if cooldown_left(a.id)[0] > 0:
            continue
        if _needs_probe(a.id):
            # 冷却刚到点（left 归零、待探路标记还在）：200109 的号从这里开始
            # 慢启动。放在 available_accounts 而不是 mark_cooldown：解封时刻
            # 只有这里知道——冷却时长是 4h→24h 递进的，mark 时拿不到。
            # 用 _needs_probe 判而不是 cooldown_left 的 kind：后者到期后返回
            # (0, "")，类别就丢了；_probe_pending 要等成功一次才摘，跨到期保留。
            # 200108 不需要慢启动：它是「模型调用受限」，解封即恢复。
            budget.note_unblocked(a.id)
        if model and model_cooldown_left(a.id, model)[0] > 0:
            continue
        if _needs_probe(a.id) and a.id != probe_holder:
            continue
        out.append(a)
    diagnose_available('raccoon', _tracker, accts, out, log=log)
    return spread_accounts(out)


def cooldown_report() -> str:
    """全部账号冷却状态的一句话画像（通道耗尽报错用）。"""
    return _tracker.report(
        [a.id for a in list_accounts()],
        labels={"risk_control": "风控冷却"},
    )


def model_cooldown_report(model: str) -> str:
    """该模型上被限流的账号画像（429 时补充说明用）。"""
    parts: list[str] = []
    for a in list_accounts():
        left, _kind = model_cooldown_left(a.id, model)
        if left > 0:
            parts.append(f"{a.id} 该模型限流剩 {left / 60:.0f}min")
    return "；".join(parts)


def accounts_status() -> dict[str, Any]:
    """UI 账号状态面板数据（纯本地，不触网、不含秘密）。"""
    accounts = list_accounts()
    rate_win = rate_limit.window()
    budget = token_budget.budget()
    items: list[dict[str, Any]] = []
    for i, a in enumerate(accounts):
        cred = load_account_cred(a.id) or {}
        exp = token_expiry_epoch(cred)
        hours_left = round((exp - time.time()) / 3600, 1) if exp > 0 else None
        cooling: list[dict[str, Any]] = []
        left, kind = cooldown_left(a.id)
        if left > 0:
            cooling.append({
                "kind": kind,
                "seconds_left": round(left, 1),
                "minutes_left": round(left / 60, 1),
            })
        # 滑动窗口到顶时转发会直接跳过该账号，但它不会写进 CooldownTracker。
        # 面板若只看 cooling，会把这种「暂时不可用」误报成可用，所以一并透出。
        rate_left = rate_win.recovery_in(a.id)
        if rate_left > 0:
            cooling.append({
                "kind": "rate",
                "seconds_left": round(rate_left, 1),
                "minutes_left": round(rate_left / 60, 1),
            })
        # token 预算到顶同理：不进 CooldownTracker，但账号确实不可用。
        # 原因要分情况给（tpm / tpm_5min / daily），再叠加「为什么阈值比平时低」
        # （级联刹车 / 解封慢启动）——用户看到「停用」时第一反应是「为什么」，
        # 只说「预算到顶」等于没说。
        budget_stop = budget.stop_reason(a.id)
        if budget_stop:
            cooling.append({
                "kind": f"budget_{budget_stop['kind']}",
                "seconds_left": budget_stop["seconds_left"],
                "minutes_left": round(budget_stop["seconds_left"] / 60, 1),
                "budget": budget_stop,
            })
        items.append({
            "id": a.id,
            "name": a.alias or a.name or a.id,
            "alias": a.alias,
            "index": i + 1,
            "phone": str(cred.get("phone") or ""),
            "uid": str(cred.get("uid") or ""),
            "token": "ok" if cred.get("access_token") else "missing",
            # 有密码 = 能自动续期，面板据此显示「自动续期」而不是「需重新导入」
            "auto_renew": has_relogin_cred(cred),
            "hours_left": max(hours_left, 0.0) if hours_left is not None else None,
            "available": not cooling,
            "cooling": cooling,
        })
    return {"enabled": bool(items), "accounts": items}


def _clear_all_cooldowns() -> None:
    """测试隔离用。"""
    global _client_probe_next_at
    _tracker.clear_all()
    with _risk_lock:
        _probe_pending.clear()
        _probe_kind.clear()
        _risk_streak.clear()
        _risk_last_hit.clear()
        _client_probe_next_at = 0.0
    _persist_probe_state()


# 进程启动即从落盘冷却里恢复待探路集合——重启不该让一个被封过的号变成
# 「看起来健康」的全速账号。
_restore_probe_pending()
