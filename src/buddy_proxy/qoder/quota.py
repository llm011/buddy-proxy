"""Qoder 额度 / 专属资源包的展示辅助。

2026-10 从 ``provider.py`` 拆出；旧路径 ``buddy_proxy.qoder.provider``
对以下名字保持 re-export 兼容。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .credentials import Credential


#: 专属资源包 ``status`` 枚举里明确表示「不占额度」的片段。活跃态实测是
#: ``QUOTA_DETAIL_STATUS_ACTIVE``，失效态没有真样本（手上只有一个活跃包，
#: 过期/作废长什么样抓不到），所以按「含这些词就算失效」匹配。
_PKG_INACTIVE_HINTS = (
    "EXPIRED", "INVALID", "INACTIVE", "DISABLED", "USED_UP", "DEPLETED",
)


def _pkg_active(pkg: dict[str, Any]) -> bool:
    """专属资源包是否还占额度。

    ``available``（布尔）和 ``status``（``QUOTA_DETAIL_STATUS_*`` 枚举）两个
    信号一起看——失效时上游到底翻哪个字段，没有真样本能证。只信
    ``available`` 的话，万一它只改 ``status``，过期包就会被算进总额度，
    从「少显示」翻车成「多显示」。

    ``status`` 只排除明确不活跃的枚举，**未知值放行**：上游加新状态时宁可
    多显示一行，也不要把活跃包误杀（漏显额度正是这条链路修过的老 bug）。
    """
    if not pkg.get("available", True):
        return False
    status = str(pkg.get("status") or "").upper()
    return not any(hint in status for hint in _PKG_INACTIVE_HINTS)


def _pkg_label(pkg: dict[str, Any]) -> str:
    """专属资源包的展示名。

    上游把名字放在 ``displayLabels`` 里（``dimension == "title"`` 那条，带
    ``valueI18n`` 多语言），比 ``name`` 字段（``act-20260901-170`` 这种活动
    代号）更适合给人看。按 zh-CN → en-US → value → name 依次回退，都拿不到
    就用通用名。
    """
    for entry in pkg.get("displayLabels") or []:
        if not isinstance(entry, dict) or entry.get("dimension") != "title":
            continue
        i18n = entry.get("valueI18n") or {}
        if isinstance(i18n, dict):
            for key in ("zh-CN", "en-US"):
                text = str(i18n.get(key) or "").strip()
                if text:
                    return text
        text = str(entry.get("value") or "").strip()
        if text:
            return text
    return str(pkg.get("name") or "").strip() or "专属积分"


def _expire_ts(data: dict[str, Any]) -> int | None:
    """额度**到期**时间（上游给 ``expiresAt``，毫秒）。

    名字里是 expire 不是 reset：Qoder 的 ``expiresAt`` 是这套额度**作废**的
    时刻（实测 2026-10-30），不是周期重置。早先它被当成 ``reset_ts`` 送给
    前端，界面上就显示成「10-30 重置」——语义说反了，用户以为到期日没被
    记录（见 2026-10-03 的横幅需求）。前端 ``quotaItemHtml`` 现在按两个字段
    分别渲染「到期 / 重置」，这里只负责给对字段。
    """
    value = data.get("expiresAt")
    if isinstance(value, (int, float)) and value > 0:
        # 上游偶尔用 253402214400000（9999 年）表示「不重置」，过滤掉。
        if value < 4102444800000:
            return int(value / 1000)
    return None


def _used_percent(node: dict[str, Any], used: float, total: float) -> float:
    """额度节点 -> **已用**百分比（0~100）。

    上游 ``percentage`` 是**剩余**比例、且量纲是 0~1（实测：``total=200,
    used=101, remaining=99`` 时给 ``0.51``——``remaining/total=0.495`` 对得上，
    而 ``used/total=0.505`` 对不上）。管理页 ``quotaItemHtml`` 的 ``percent``
    要的是**已用**（填进度条 +「已用 x%」+ ≥85% 变红），直接透传会出现两个
    问题：进度条画反、且 0~1 的比例永远够不到 85 的阈值（红色告警成死代码）。
    Mimo 通道同样的坑见 ``mimo/provider.py`` 的 ``_usage_items`` 注释。

    但 ``percentage`` 并不总是可信：``userQuota`` 实测给过 ``percentage: 0.0``
    而 ``used: 0.0, remaining: 2000.0``（一分没用却说剩余 0%），三者互相矛盾。
    此时 ``used``/``total`` 是自洽的、也更直观，故**优先用 counted 值**：
    只有当 ``used``/``total`` 拿不到（``total`` 为 0）才退回 ``percentage``。
    """
    if total > 0:
        return max(0.0, min(100.0, used / total * 100.0))
    pct = node.get("percentage")
    if isinstance(pct, (int, float)) and not isinstance(pct, bool):
        # 0~1 当作剩余比例换算成已用；已经是 0~100 的（>1.5）按已用原样用。
        if pct <= 1.5:
            return max(0.0, min(100.0, (1.0 - float(pct)) * 100.0))
        return max(0.0, min(100.0, float(pct)))
    return 0.0


def account_info(cred: "Credential") -> dict[str, Any]:
    return {
        "uid": cred.uid,
        "name": cred.name,
        "email": cred.email,
        "region": cred.region,
        "plan": cred.plan,
        "source": cred.source,
        "expires_at_ms": cred.expires_at_ms,
    }

def format_quota(data: dict[str, Any], cred: "Credential",
                  label_prefix: str = "") -> dict[str, Any]:
    """上游额度 -> 管理页统一结构。"""
    user_q = data.get("userQuota") or {}
    addon_q = data.get("addOnQuota") or {}

    def _total(node: dict) -> float:
        try:
            return float(node.get("total") or 0)
        except (TypeError, ValueError):
            return 0.0

    # 个人版 userQuota 常为 0，真实额度在 addOnQuota；取有额度的那一侧。
    primary, label = (addon_q, "加油包") if _total(addon_q) >= _total(user_q) else (user_q, "订阅额度")
    total = _total(primary)
    try:
        used = float(primary.get("used") or 0)
    except (TypeError, ValueError):
        used = 0.0
    try:
        remaining = float(primary.get("remaining") or 0)
    except (TypeError, ValueError):
        remaining = max(total - used, 0.0)
    percent = _used_percent(primary, used, total)

    def _item(node: dict, name: str, expire_ts: int | None = None) -> dict[str, Any]:
        total_v = _total(node)
        try:
            used_v = float(node.get("used") or 0)
        except (TypeError, ValueError):
            used_v = 0.0
        try:
            remain_v = float(node.get("remaining") or 0)
        except (TypeError, ValueError):
            remain_v = max(total_v - used_v, 0.0)
        return {
            "label": label_prefix + name,
            "used": round(used_v, 4),
            "total": round(total_v, 4),
            "remaining": round(remain_v, 4),
            "percent": round(_used_percent(node, used_v, total_v), 4),
            # Qoder 的额度不会「周期性重置」，只会到期作废，故 reset_ts 恒
            # None（前端据此不拼「重置」后缀）；到期时刻走 expire_ts。
            # 专属包自带过期时间（比账号级的更早），不传则用账号级 expiresAt。
            "reset_ts": None,
            "expire_ts": expire_ts if expire_ts is not None else _expire_ts(data),
            "unit": "credit",
        }

    # 有额度的一侧排前面（个人版 userQuota 常为 0，主力额度在 addOnQuota），
    # 但另一侧只要非零就也展示——订阅额度与加油包可以并存。
    items = [_item(primary, label)]
    other_node, other_label = (user_q, "订阅额度") if label == "加油包" else (addon_q, "加油包")
    if _total(other_node) > 0:
        items.append(_item(other_node, other_label))

    # 专属资源包（活动赠送，如「Qwen 专属积分」）：与订阅额度/加油包**并存**，
    # 是账号总额度的一部分。漏掉它会让管理页显示的积分比实际少一截
    # （实测 personal_professional 账号：userQuota 2000 + 专属包 2000，
    # 只读前两个节点就只显示 2000，用户以为额度对不上）。
    for pkg in data.get("dedicatedResourcePackages") or []:
        if not isinstance(pkg, dict):
            continue
        if not _pkg_active(pkg):
            continue  # 已失效/过期的包不占额度，不展示
        items.append(_item(
            pkg, _pkg_label(pkg), expire_ts=_expire_ts(pkg),
        ))

    return {
        "level": data.get("userType") or cred.plan or None,
        "usage_type": data.get("usageType") or "credits",
        "quota_exceeded": bool(data.get("isQuotaExceeded")),
        "total_percent": data.get("totalUsagePercentage"),
        "upgrade_url": data.get("upgradeUrl"),
        "region": cred.region,
        "items": items,
        # 上面三项（订阅额度 / 加油包 / 专属积分，各自又是列表里的一条）是
        # **并存的份额**，加起来才是账号剩余总量——管理页标题行据此求和，
        # 而不是只显示第一条（否则「剩 1621/2000」会漏掉加油包与专属积分，
        # 用户看到的就是比实际少的数）。上游自己也这么算：实测三项合计
        # 已用 37.5%，上游 totalUsagePercentage 正好是 0.38。
        "sum_items": True,
        "account": account_info(cred),
    }
