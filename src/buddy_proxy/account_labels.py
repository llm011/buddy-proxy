"""账号 id → 显示名的**完整**解析表。

``core.account_names`` 负责「扫各通道 ``accounts_status``」这件通用的事，但它
不能 import 具体通道（分层约束，见 ``tests/test_module_boundaries.py``）。而
Trae PAT 的显示名要靠 ``trae.pat.accounts_status`` 拼出来，且没有 fallback 路径
——所以需要一层**知道 trae 存在**的聚合。

放在根级而不是 ``web``：``buddy logs``（CLI）和 ``/ui/api/logs``（Web）都要用，
放在 Web 侧会让 CLI 反向依赖 Web。

新增一个「没有统一 ``accounts_status`` 形态」的通道时，在这里补一个 provider，
而不是往 ``core`` 里塞 import——core 保持与通道无关。
"""

from __future__ import annotations

from typing import Callable

from buddy_proxy.core import account_names


def traepat_profile_names() -> dict[str, str]:
    """Trae PAT profile 的显示名：``PAT #序号（profile id）``。

    PAT 没有可编辑 alias，标题本身就是用户识别它的稳定名称；序号与额度卡
    保持一致（取原配置下标，而不是按 priority 重排后的位置）。
    """
    try:
        from buddy_proxy.trae.pat import accounts_status as pat_accounts_status

        accounts = (pat_accounts_status(start_keeper=False) or {}).get("accounts") or []
    except Exception:
        return {}
    out: dict[str, str] = {}
    for index, account in enumerate(accounts, start=1):
        if not isinstance(account, dict) or not account.get("id"):
            continue
        display_index = account.get("display_index") or index
        out[str(account["id"])] = f"PAT #{display_index}（{account['id']}）"
    return out


#: 额外的、不属于 ``<channel>.failover`` 形态的来源。
_EXTRA_SOURCES: tuple[Callable[[], dict[str, str]], ...] = (traepat_profile_names,)


def account_name_map(
    sources: tuple[str, ...] | None = None,
) -> dict[str, str]:
    """完整解析表。``sources`` 仅供测试注入假通道。"""
    return account_names.account_name_map(sources, extra=_EXTRA_SOURCES)


def display_account(account_id: object, name_map: dict[str, str] | None = None) -> str:
    """单个 id 的展示名；解析不到返回原值（方便直接对账）。"""
    key = str(account_id or "")
    if not key:
        return ""
    return (name_map if name_map is not None else account_name_map()).get(key, key)


def reset_cache() -> None:
    account_names.reset_cache()