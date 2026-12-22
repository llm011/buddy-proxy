"""从 IDE 导出的 session JSON 批量导入 codebuddy 账号（**只新增、不覆盖**）。

导入同时认两种落盘外形（2026-12 接入 WorkBuddy 导出）：

1. **CodeBuddy session**（`85244887261.json` 那种）
   ``{account: {uid, nickname, ...}, auth: {accessToken, refreshToken,
   expiresAt, domain, realm}, machineId}`` —— 与 ``CodeBuddyClient`` 的
   ``session_file`` 完全一致，直接交给 ``credentials.session_to_cred`` 摊平；
2. **WorkBuddy 扁平导出**（``56621433.json`` 那种）：**数组**，每项是扁平
   账号对象 ``{id, email, uid, nickname, access_token, refresh_token,
   token_type, expires_at(ms), domain, auth_raw: {accessToken, refreshToken,
   expiresAt(秒), domain, realm}, ...}``，没有 ``auth``。

两者的字段名、嵌套、**时间单位**都不同，所以这里先统一过一遍
``normalize_session`` 转成第 1 种形状，后面的映射/查重/落盘只认一套。原始
payload 在 parse 阶段原样保留（``import_sessions`` 对裸 session 也能用）。

## 为什么单独一个模块

``save_account_cred`` 是**幂等 upsert**：命中既有账号（按 account_id → uid →
refresh_token，同 region 内）就整份更新凭据。重新登录走它是对的，但导入
是另一回事——用户从别处攒了一堆 JSON 往里倒，**撞上已有账号时要跳过**
（用户 2026-12-09 明确要求「重复就忽略」），既不能顶掉人家正在用的 token，
也不该因为一次误导入把别名/顺位搞乱。所以这里在 upsert **之前**先查重，
命中就跳过、记一条 skipped。

## 单位坑：expiresAt 是秒

IDE 落盘的 ``auth.expiresAt`` 是**秒**（样例 1799080889 → 2027-01-05），
而 store 里存的是 ``expires_at_ms``（毫秒）。``session_to_cred`` 是给
``CodeBuddyClient`` 的历史 session 用的，它按毫秒原样搬；在这里必须自己
换算，否则写进去的过期时间会停在 1970 年，账号永远被判「已过期」。

## region

样例 JSON 里 ``auth.realm`` 带区（``cn`` / ``global``），优先用它；没有
就按 ``auth.domain`` 猜（``codebuddy.ai`` → global，其余 cn）。绝不静默
把海外账号写进 CN 区——两区账号体系独立，uid 撞车也不能互并。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from . import credentials as creds

log = logging.getLogger(__name__)

#: 海外版域名后缀（``auth.domain`` 猜区用；CN 是 codebuddy.cn）。
_INTL_DOMAIN_SUFFIXES = ("codebuddy.ai",)


class ImportError_(ValueError):
    """导入项本身不合法（不是 JSON / 缺 accessToken / 形状不对）。"""


def _region_of(auth: dict[str, Any]) -> str:
    """决定这条凭据归哪个区（cn / global）。

    ``auth.realm`` 是 IDE 落盘时带的权威字段（样例里就是 ``"cn"``）；缺失时
    才退回按域名猜。两边都没有按 cn——与 ``derive_account_id`` 的默认一致。
    """
    realm = str(auth.get("realm") or "").strip().lower()
    if realm in ("cn", "global"):
        return realm
    domain = str(auth.get("domain") or "").strip().lower()
    if any(domain.endswith(sfx) for sfx in _INTL_DOMAIN_SUFFIXES):
        return "global"
    return "cn"


def _expires_at_ms(raw: Any) -> int:
    """``auth.expiresAt`` → 毫秒；识别不了返回 0（= 视为长期有效）。

    IDE 落盘是**秒**（10 位），但 ``CodeBuddyClient.refresh`` 回写的也是同
    一个字段且同样是秒（``client.py`` 的 ``ensure_authenticated`` 拿它直接
    和 ``now_ms`` 比之前先判 ``not expires_at``，历史上两种单位都出现过）。
    这里按位数判断：10 位当秒、13 位当毫秒原样用，和 qoder 的 ``_to_ms``
    同口径。缺失/0 → 0，交给 ``_is_expired`` 的「无过期时间视为未过期」。
    """
    try:
        value = int(raw or 0)
    except (TypeError, ValueError):
        return 0
    if value <= 0:
        return 0
    # 1e11 以下当秒（1970 年后的秒级时间戳到 5138 年才超过它），以上当毫秒。
    return value * 1000 if value < 1e11 else value


def _existing_ids() -> dict[str, str]:
    """已有账号的身份指纹 → account_id（查重用，同区隔离）。

    指纹取 uid 与 refresh_token 两路（与 ``upsert_locked`` 的
    ``identity_fields`` 同一套），键带 region 前缀避免 CN/海外互并。
    uid 优先：同一个 uid 换一个 refresh_token 仍然是同一个账号。
    """
    found: dict[str, str] = {}
    for ref in creds.list_accounts():
        region = str(ref.region or "cn")
        if ref.uid:
            found.setdefault(f"{region}|uid|{ref.uid.strip()}", ref.id)
        cred = creds.load_account_cred(ref.id) or {}
        rt = str(cred.get("refresh_token") or "").strip()
        if rt:
            found.setdefault(f"{region}|rt|{rt}", ref.id)
    return found


def _is_workbuddy_flat(payload: Any) -> bool:
    """是不是 WorkBuddy 扁平导出（每项一个账号对象，没有 ``auth`` 层）。"""
    return (
        isinstance(payload, dict)
        and not isinstance(payload.get("auth"), dict)
        and any(
            k in payload
            for k in (
                "auth_raw", "access_token", "refresh_token",
                "accessToken", "refreshToken", "uid",
            )
        )
    )


def _first_nonempty(*values: Any) -> str:
    """第一个非空串（WorkBuddy 的 ``auth_raw`` 优先、顶层兜底用）。"""
    for v in values:
        s = str(v or "").strip()
        if s:
            return s
    return ""


def _expires_at_seconds(raw: Any) -> int | None:
    """把任意来源的过期时间归一成**秒**（``session_to_cred`` 吃的单位）；拿不到返回 None。

    IDE 落盘的 ``auth.expiresAt`` / WorkBuddy ``auth_raw.expiresAt`` 是秒（10 位），
    WorkBuddy 顶层的 ``expires_at`` 却是毫秒（13 位）。这里按值域归一：≥1e11 当
    毫秒整除 1000（非整千毫秒向下取整）转秒，其余当秒。非法值（0/负数/非数字）返回
    None，交给调用方换下一个候选字段——这样 ``auth_raw.expiresAt`` 缺失时还能落到
    顶层毫秒值上。
    """
    try:
        value = int(raw or 0)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return value // 1000 if value >= 1e11 else value


def _workbuddy_access_token(payload: dict[str, Any]) -> str:
    """WorkBuddy 扁平项的 access token 取值顺序（``auth_raw`` 优先、顶层驼峰/下划线兜底）。

    ``_workbuddy_auth`` 与 ``_reject_reason`` 共用这一份顺序——两边各写一套的话，
    多认一个字段就会一边放行一边判缺 token。
    """
    raw = payload.get("auth_raw") if isinstance(payload.get("auth_raw"), dict) else {}
    return _first_nonempty(
        raw.get("accessToken"),
        payload.get("access_token"),
        payload.get("accessToken"),
    )


def _workbuddy_refresh_token(payload: dict[str, Any]) -> str:
    """WorkBuddy 扁平项的 refresh token 取值顺序（与 access token 同款）。"""
    raw = payload.get("auth_raw") if isinstance(payload.get("auth_raw"), dict) else {}
    return _first_nonempty(
        raw.get("refreshToken"),
        payload.get("refresh_token"),
        payload.get("refreshToken"),
    )


def _workbuddy_auth(payload: dict[str, Any]) -> dict[str, Any]:
    """WorkBuddy 扁平项 → session 形状的 ``auth`` dict（``auth_raw`` 优先，顶层兜底）。"""
    raw = payload.get("auth_raw") if isinstance(payload.get("auth_raw"), dict) else {}
    expires = None
    for candidate in (
        raw.get("expiresAt"), payload.get("expires_at"), payload.get("expiresAt"),
    ):
        seconds = _expires_at_seconds(candidate)
        if seconds is not None:
            expires = seconds
            break
    auth: dict[str, Any] = {
        "accessToken": _workbuddy_access_token(payload),
        "refreshToken": _workbuddy_refresh_token(payload),
        "domain": _first_nonempty(raw.get("domain"), payload.get("domain")),
        "realm": _first_nonempty(raw.get("realm"), payload.get("realm")),
    }
    if expires is not None:
        auth["expiresAt"] = expires
    return auth


def normalize_session(payload: Any) -> dict[str, Any]:
    """任意一种导出形状 → ``session_to_cred`` 能吃的 session dict。

    - CodeBuddy session（``auth`` 是 dict）：**原样返回**，不碰它的字段；
    - WorkBuddy 扁平项：补出 ``auth``（``auth_raw`` 优先、顶层 ``access_token`` /
      ``refresh_token`` 兜底；过期时间归一成秒）与 ``account``（``account.uid`` ←
      顶层 ``uid``，``account.nickname`` ← 顶层 ``nickname`` 或脱敏 ``email``；两
      者都为空返回空串，让 ``import_sessions`` 用文件名兜底）；
    - 其它（非 dict / 缺 token 的空壳）：原样返回，由 ``_reject_reason`` 判拒。
    """
    if not isinstance(payload, dict) or isinstance(payload.get("auth"), dict):
        return payload
    if not _is_workbuddy_flat(payload):
        return payload
    account = {
        "uid": _first_nonempty(payload.get("uid")),
        "nickname": _first_nonempty(payload.get("nickname"), payload.get("email")),
    }
    return {
        "auth": _workbuddy_auth(payload),
        "account": account,
        # machineId 留空：auth_headers_from_cred 会按本机生成稳定值，别编一个。
        "machineId": _first_nonempty(payload.get("machineId"), payload.get("machine_id")),
    }


def _reject_reason(payload: Any) -> str:
    """这一项为什么不能导入（能导就返回空串）；两种导出形状都认。

    - 有 ``auth`` 对象：按 CodeBuddy session 判——``auth.accessToken`` 非空才行
      （保持原有报错文案「缺 auth.accessToken」）；
    - 没有 ``auth``、像 WorkBuddy 扁平项：``auth_raw.accessToken`` 与顶层
      ``access_token`` 任一非空即可。
    """
    if not isinstance(payload, dict):
        return "不是对象（数组项需为 session 对象）"
    auth = payload.get("auth")
    if isinstance(auth, dict):
        if not str(auth.get("accessToken") or "").strip():
            return "缺 auth.accessToken"
        return ""
    token = _workbuddy_access_token(payload)
    if token:
        return ""
    if payload.get("auth_raw") is not None or any(
        k in payload for k in ("access_token", "accessToken")
    ):
        return "缺 auth_raw.accessToken 或 access_token"
    return "缺 auth 字段（或 access_token）"


def _looks_like_session(payload: Any) -> bool:
    """一份 JSON 是不是 codebuddy session / WorkBuddy 导出项（宽松判：有 token 就行）。"""
    return not _reject_reason(payload)


def parse_sessions(text: str, *, collect_rejects: bool = False):
    """把一段文本解析成**若干份** session dict。

    支持三种写法（用户 2026-12-09 要批量，现实中这三种都会出现）：

    1. 单个 session 对象 —— 一个 ``85244887261.json`` 就是这种；
    2. session 数组 —— 有人会把多个导出拼成一个数组文件；
    3. 多个 JSON 对象首尾相接（NDJSON / 手工拼接）—— 逐个 ``raw_decode``
       吃下去，跳过中间的空行。

    解析不出任何合法 session 时抛 ``ImportError_``，让调用方把原因回给用户
    （"不是合法 JSON" 比 "导入 0 个" 有用得多）。

    ``collect_rejects=True`` 时不再因「没解析出任何账号」抛异常，而是返回
    ``(sessions, rejects)``：``rejects`` 记下每一项被丢掉的原因（``{"label",
    "reason"}``）。数组里混进缺 accessToken 的项、拼接文件尾部被截断——这些
    都不该静默消失，用户得知道少了哪几项、为什么少（PR #523 review）。
    只有「内容为空」照旧抛，那是整份文件没内容，不属于「丢了某几项」。
    """
    stripped = (text or "").strip()
    if not stripped:
        raise ImportError_("内容为空")
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        payload = None
    if payload is not None:
        if isinstance(payload, list):
            items: list[dict[str, Any]] = []
            rejects: list[dict[str, str]] = []
            for i, p in enumerate(payload):
                reason = _reject_reason(p)
                if reason:
                    rejects.append({"label": f"第 {i + 1} 项", "reason": reason})
                else:
                    items.append(p)
            if not items and not collect_rejects:
                raise ImportError_(
                    "数组里没有可导入的账号（每项需含 auth.accessToken 或 access_token）")
            return (items, rejects) if collect_rejects else items
        reason = _reject_reason(payload)
        if reason:
            if not collect_rejects:
                raise ImportError_(
                    "不是 codebuddy / workbuddy 导出的 JSON（缺 auth.accessToken 或 access_token）")
            return [], [{"label": "第 1 份", "reason": reason}]
        return ([payload], []) if collect_rejects else [payload]

    # 多份 JSON 首尾相接：逐个解码，容忍中间的空行/换行。
    items = []
    rejects = []
    decoder = json.JSONDecoder()
    idx = 0
    while idx < len(stripped):
        while idx < len(stripped) and stripped[idx].isspace():
            idx += 1
        if idx >= len(stripped):
            break
        try:
            obj, end = decoder.raw_decode(stripped, idx)
        except json.JSONDecodeError as exc:
            if not collect_rejects:
                raise ImportError_(f"第 {len(items) + 1} 份 JSON 解析失败: {exc}") from exc
            # 尾部被截断（手工拼接最常见的坏法）：前面已经吃下来的好 session
            # 要保住，不能整份文件连坐作废。
            rejects.append({"label": f"第 {len(items) + len(rejects) + 1} 份",
                            "reason": f"JSON 解析失败: {exc}"[:200]})
            break
        idx = end
        reason = _reject_reason(obj)
        if reason:
            rejects.append({"label": f"第 {len(items) + len(rejects) + 1} 份", "reason": reason})
        else:
            items.append(obj)
    if not items and not collect_rejects:
        raise ImportError_("没解析出可导入的账号（每份需含 auth.accessToken 或 access_token）")
    return (items, rejects) if collect_rejects else items


def import_sessions(
    sessions: list[dict[str, Any]],
    *,
    labels: list[str] | None = None,
) -> dict[str, Any]:
    """批量导入，**已存在的账号跳过不覆盖**。

    ``labels``：与 ``sessions`` 等长的显示名兜底（一般是文件名去掉扩展名，
    如 ``85244887261``）——样例 JSON 的 ``account.nickname`` 是空串，
    全靠这个才在面板上有个人能认出来的名字。

    返回 ``{"imported": [...], "skipped": [...], "failed": [...]}``，每项
    只带非秘密字段（account_id / uid / nickname / region / 文件名），**绝不
    回显 token**——导入接口的响应会进浏览器日志。
    """
    existing = _existing_ids()
    imported: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    seen_in_batch: dict[str, str] = {}

    for i, session in enumerate(sessions):
        label = str(labels[i]) if labels and i < len(labels) else ""
        # 两种导出形状统一成 session 形状再用；原始 payload 不动。快照返回的是
        # 归一化副本，不污染调用方手里的原始 dict。
        snapshot = normalize_session(session)
        try:
            cred = creds.session_to_cred(snapshot)
        except Exception as exc:  # noqa: BLE001 - 单份失败不挡整批
            failed.append({"label": label, "reason": f"解析失败: {exc}"[:200]})
            continue
        token = str(cred.get("token") or "").strip()
        if not token:
            failed.append({"label": label, "reason": "缺 auth.accessToken"})
            continue

        auth = snapshot.get("auth") if isinstance(snapshot.get("auth"), dict) else {}
        region = _region_of(auth)
        cred["region"] = region
        cred["expires_at_ms"] = _expires_at_ms(auth.get("expiresAt"))
        # machine_id 缺失时 auth_headers_from_cred 会现场补一个稳定的，这里
        # 不自己造——两处各造一个会各写各的。
        cred["source"] = "import"
        if not str(cred.get("nickname") or "").strip() and label:
            cred["nickname"] = label

        uid = str(cred.get("uid") or "").strip()
        rt = str(cred.get("refresh_token") or "").strip()
        keys = [f"{region}|uid|{uid}" if uid else "", f"{region}|rt|{rt}" if rt else ""]
        keys = [k for k in keys if k]

        # 先查重（已有账号 + 本批前面刚导入的），命中就跳过——save_account_cred
        # 是 upsert，撞上就会顶掉现有 token，这里必须在它之前拦下。
        hit = next((existing[k] for k in keys if k in existing), None)
        if hit is None:
            hit = next((seen_in_batch[k] for k in keys if k in seen_in_batch), None)
        if hit is not None:
            skipped.append({"label": label, "account_id": hit,
                            "uid": uid, "region": region})
            log.info("codebuddy 导入跳过已存在账号 %s (uid=%s)", hit, uid or "?")
            continue

        try:
            ref = creds.save_account_cred(cred)
        except Exception as exc:  # noqa: BLE001 - 单份失败不挡整批
            failed.append({"label": label, "reason": str(exc)[:200]})
            continue

        for k in keys:
            existing.setdefault(k, ref.id)
            seen_in_batch.setdefault(k, ref.id)
        imported.append({"label": label, "account_id": ref.id, "uid": ref.uid,
                         "nickname": ref.nickname, "region": ref.region})
        log.info("codebuddy 导入新账号 %s (uid=%s region=%s)", ref.id, uid or "?", region)

    return {"imported": imported, "skipped": skipped, "failed": failed}
