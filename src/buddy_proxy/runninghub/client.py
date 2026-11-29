"""RunningHub OpenAPI 客户端。"""

from __future__ import annotations

import os
from typing import Any

import httpx

DEFAULT_BASE_URL = "https://www.runninghub.ai"

#: OpenAPI 侧的封禁标识。2026-11-29 实测：被封号的 api_key 查 accountStatus 回
#: ``{"msg": "USER_BANNED"}``（非 0 code）——和站内登录的封禁文案不同源但同义：
#: 都是账号级永久封禁，重试无意义。fetch_account_status 的调用方（UI refresh）
#: 靠这个 code 判定并落 banned 标记。
USER_BANNED_MARKERS = ("USER_BANNED", "ACCOUNT_BANNED", "ACCOUNT_SUSPENDED")


class RunningHubError(RuntimeError):
    """RunningHub 上游调用异常。"""

    def __init__(self, message: str, *, status_code: int = 502, code: int | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class AccountBannedError(RunningHubError):
    """账号被平台封禁（OpenAPI 侧，USER_BANNED）。永久性，重试无意义。"""

    def __init__(self, message: str = "账号已被平台封禁 (USER_BANNED)"):
        super().__init__(message, status_code=403, code=403)


def _base_url() -> str:
    return (os.environ.get("RUNNINGHUB_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")


def _headers(api_key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }


def _resolve_submit_url(endpoint: str, base_url: str) -> str:
    ep = endpoint.strip().lstrip("/")
    if ep.startswith("openapi/v2/"):
        return f"{base_url}/{ep}"
    if ep.startswith("ai-app/"):
        return f"{base_url}/openapi/v2/run/{ep}"
    if ep.startswith("workflow/"):
        return f"{base_url}/openapi/v2/run/{ep}"
    return f"{base_url}/openapi/v2/{ep}"


async def fetch_account_status(
    api_key: str,
    *,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """查询 RunningHub 账号状态与剩余额度。"""
    url = f"{_base_url()}/uc/openapi/accountStatus"
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            url,
            headers=_headers(api_key),
            json={"apikey": api_key},
        )
    if resp.status_code >= 400:
        raise RunningHubError(
            f"RunningHub 账号查询失败 (HTTP {resp.status_code})",
            status_code=resp.status_code,
        )
    data = resp.json()
    if not isinstance(data, dict) or data.get("code") not in (0, None):
        msg = data.get("msg") if isinstance(data, dict) else "响应格式异常"
        text = str(msg or "").upper()
        if any(m in text for m in USER_BANNED_MARKERS):
            raise AccountBannedError(f"账号已被平台封禁: {msg}")
        raise RunningHubError(f"RunningHub 账号查询失败: {msg}", status_code=400)
    payload = data.get("data") if isinstance(data.get("data"), dict) else data
    return {
        "remainCoins": payload.get("remainCoins"),
        "currentTaskCounts": payload.get("currentTaskCounts"),
        "remainMoney": payload.get("remainMoney"),
        # remainPoint = 站内「API 调用可用额度」，和 remainCoins（RH 币）不是一个钱包。
        # 2026-11-27 实测一个 apiType=SHARED 的号：remainCoins=994、remainMoney=null、
        # remainPoint=0.000——网页端拿 RH 币跑得通，走 API 一律 605 NOT_ENOUGH_BALANCE。
        # 不采这个字段就没法解释「站内有币、API 说没钱」，只能干瞪眼。
        "remainPoint": payload.get("remainPoint"),
        "currency": payload.get("currency"),
        "apiType": payload.get("apiType"),
        "username": (
            payload.get("username")
            or payload.get("userName")
            or payload.get("nickName")
            or payload.get("accountName")
        ),
    }


async def submit_task(
    api_key: str,
    endpoint: str,
    payload: dict[str, Any],
    *,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """提交生图/生视频任务，返回包含 taskId 的响应字典。"""
    base = _base_url()
    ep = endpoint.strip().lstrip("/")
    req_payload = dict(payload)
    if ep.startswith("ai-app/"):
        webapp_id = ep[len("ai-app/"):]
        url = f"{base}/task/openapi/ai-app/run"
        req_payload.setdefault("webappId", webapp_id)
        req_payload.setdefault("apiKey", api_key)
    else:
        url = _resolve_submit_url(endpoint, base)

    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(url, headers=_headers(api_key), json=req_payload)
    if resp.status_code >= 400:
        raise RunningHubError(
            f"RunningHub 提交任务失败 (HTTP {resp.status_code})",
            status_code=resp.status_code,
        )
    data = resp.json()
    if not isinstance(data, dict):
        raise RunningHubError("RunningHub 提交任务响应非 JSON 对象")
    # v1 /task/openapi/ai-app/run 回 {code, msg}；v2 /openapi/v2/run/... 回的是
    # 任务信封 {taskId, errorCode, errorMessage}。两种形状都要认，否则 v2 的
    # 605「余额不足」会被误报成「未返回 taskId」，根因全丢。
    if data.get("errorCode") not in (None, "", "0"):
        raise RunningHubError(
            f"RunningHub 提交任务失败: {data.get('errorMessage') or '未知错误'}",
            status_code=400,
            code=data.get("errorCode"),
        )
    if data.get("code") not in (0, None):
        raise RunningHubError(
            f"RunningHub 提交任务失败: {data.get('msg') or data.get('errorMessage') or '未知错误'}",
            status_code=400,
            code=data.get("code"),
        )
    inner = data.get("data") if isinstance(data.get("data"), dict) else data
    task_id = inner.get("taskId") or inner.get("task_id") or data.get("taskId")
    if not task_id:
        raise RunningHubError(f"RunningHub 提交任务未返回 taskId (msg={data.get('msg')})")
    return {"taskId": str(task_id), "raw": inner}


async def query_task(
    api_key: str,
    task_id: str,
    *,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """查询任务状态与输出文件列表。"""
    url = f"{_base_url()}/openapi/v2/query"
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            url,
            headers=_headers(api_key),
            json={"taskId": task_id},
        )
    if resp.status_code >= 400:
        raise RunningHubError(
            f"RunningHub 查询任务失败 (HTTP {resp.status_code})",
            status_code=resp.status_code,
        )
    data = resp.json()
    if not isinstance(data, dict):
        raise RunningHubError("RunningHub 查询任务响应非 JSON 对象")
    if data.get("code") not in (0, None):
        raise RunningHubError(
            f"RunningHub 查询任务失败: {data.get('msg') or '未知错误'}",
            status_code=400,
            code=data.get("code"),
        )
    inner = data.get("data") if isinstance(data.get("data"), dict) else data
    return inner


async def fetch_webapp_info(
    api_key: str,
    webapp_id: str,
    *,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """获取 AI 应用（ai-app）的名称、描述与可配置参数列表 nodeInfoList。"""
    url = f"{_base_url()}/api/webapp/apiCallDemo"
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.get(
            url,
            params={"apiKey": api_key, "webappId": webapp_id},
        )
    if resp.status_code >= 400:
        raise RunningHubError(
            f"获取 AI 应用信息失败 (HTTP {resp.status_code})",
            status_code=resp.status_code,
        )
    data = resp.json()
    if not isinstance(data, dict) or data.get("code") not in (0, None):
        msg = data.get("msg") if isinstance(data, dict) else "响应格式异常"
        raise RunningHubError(f"获取 AI 应用信息失败: {msg}", status_code=400)
    inner = data.get("data") if isinstance(data.get("data"), dict) else data
    node_info_list = inner.get("nodeInfoList")
    if not isinstance(node_info_list, list):
        node_info_list = []

    # 注意：2026-11-25 实测 apiCallDemo 的响应里**没有** chargeType / consumeType /
    # payType / thirdParty 任何一个字段（顶层只有 descriptionEn/curl/accessEncrypted/
    # webappName/description/statisticsInfo/nodeInfoList/covers/tags），所以下面这段
    # 推断目前永远落到「RH 金币 / 余额」。保留它是因为上游哪天补字段就能直接生效，
    # 但**不能**把它当成可靠的计费来源——真正可靠的信号是运行时上游回的
    # NOT_ENOUGH_BALANCE（见 classify_billing_error），由 run 端点学完写回本地。
    charge_raw = str(
        inner.get("chargeType")
        or inner.get("consumeType")
        or inner.get("payType")
        or ""
    ).upper()
    if charge_raw in ("MONEY", "BALANCE", "CASH", "CNY", "USD") or inner.get("thirdParty"):
        billing_type = "钱包余额"
    elif charge_raw in ("COINS", "COIN", "RH_COIN"):
        billing_type = "RH 金币"
    else:
        billing_type = "RH 金币 / 余额"

    return {
        "webappId": str(webapp_id),
        "name": inner.get("webappName") or inner.get("name") or f"ai-app-{webapp_id}",
        "description": inner.get("description") or inner.get("webappDesc") or "",
        "billingType": billing_type,
        "nodeInfoList": node_info_list,
    }


#: 上游「余额不足」类错误的标识。416 = TASK_CREATE_FAILED_BY_NOT_ENOUGH_WALLET
#: （官方错误码表），NOT_ENOUGH_BALANCE 是 ai-app/run 实际回的 msg——两者都是
#: **钱包余额**不够，不是 RH 金币不够。
_WALLET_INSUFFICIENT_MARKERS = (
    "NOT_ENOUGH_BALANCE", "NOT_ENOUGH_WALLET", "NOT_ENOUGH_MONEY",
    "INSUFFICIENT_BALANCE", "INSUFFICIENT_WALLET",
)
#: 「钱包/API 额度不足」的错误码。416 见官方错误码表，812 是企业版余额不足；
#: 605 是 ai-app/run 实测回的（官方码表里没列，msg 是 NOT_ENOUGH_BALANCE）。
_WALLET_INSUFFICIENT_CODES = ("416", "605", "812")
#: 「金币不足」类错误的标识（对称地也学一下，虽然目前没实测到）。
_COINS_INSUFFICIENT_MARKERS = (
    "NOT_ENOUGH_COINS", "NOT_ENOUGH_COIN", "INSUFFICIENT_COINS",
    "INSUFFICIENT_COIN",
)


def classify_billing_error(code: int | str | None, message: str) -> str | None:
    """从上游提交失败的错误里判断该工作流**实际**扣哪种资产。

    返回 ``"钱包余额"`` / ``"RH 金币"``，判不出返回 ``None``。这是计费类型
    唯一可靠的来源——apiCallDemo 不给字段，只有真跑一次被拒才知道。
    """
    text = str(message or "").upper()
    code_str = str(code) if code is not None else ""
    if code_str in _WALLET_INSUFFICIENT_CODES or any(m in text for m in _WALLET_INSUFFICIENT_MARKERS):
        return "钱包余额"
    if any(m in text for m in _COINS_INSUFFICIENT_MARKERS):
        return "RH 金币"
    return None


async def _upload_v2(
    api_key: str,
    filename: str,
    content: bytes,
    content_type: str,
    timeout: float,
) -> str:
    """官方现行上传接口：只有 Authorization 头 + 单个 file 字段，不给 fileType。"""
    url = f"{_base_url()}/openapi/v2/media/upload/binary"
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            url,
            headers={"Authorization": f"Bearer {api_key}"},
            files={"file": (filename or "upload.bin", content, content_type)},
        )
    if resp.status_code >= 400:
        raise RunningHubError(
            f"RunningHub 上传文件失败 (HTTP {resp.status_code})", status_code=resp.status_code
        )
    data = resp.json()
    if not isinstance(data, dict) or data.get("code") not in (0, None):
        msg = data.get("msg") if isinstance(data, dict) else "未知错误"
        raise RunningHubError(f"RunningHub 上传文件失败: {msg}")
    inner = data.get("data") if isinstance(data.get("data"), dict) else data
    file_name = inner.get("fileName") or inner.get("file_name")
    if not file_name:
        raise RunningHubError("RunningHub 上传成功但未返回 fileName")
    return str(file_name)


async def _upload_legacy(
    api_key: str,
    filename: str,
    content: bytes,
    content_type: str,
    file_type: str,
    timeout: float,
) -> str:
    """老接口 /task/openapi/upload（apiKey 走表单）。官方已标「弃用」，留作兜底。"""
    url = f"{_base_url()}/task/openapi/upload"
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            url,
            headers={"Authorization": f"Bearer {api_key}"},
            data={"apiKey": api_key, "fileType": file_type},
            files={"file": (filename or "upload.bin", content, content_type)},
        )
    if resp.status_code >= 400:
        raise RunningHubError(
            f"RunningHub 上传文件失败 (HTTP {resp.status_code})", status_code=resp.status_code
        )
    data = resp.json()
    if not isinstance(data, dict) or data.get("code") not in (0, None):
        msg = data.get("msg") if isinstance(data, dict) else "未知错误"
        raise RunningHubError(f"RunningHub 上传文件失败: {msg}")
    inner = data.get("data") if isinstance(data.get("data"), dict) else data
    file_name = inner.get("fileName") or inner.get("file_name")
    if not file_name:
        raise RunningHubError("RunningHub 上传成功但未返回 fileName")
    return str(file_name)


async def upload_file(
    api_key: str,
    filename: str,
    content: bytes,
    *,
    content_type: str = "application/octet-stream",
    file_type: str = "image",
    timeout: float = 60.0,
) -> str:
    """上传本地文件（图片/音频/视频）到 RunningHub，返回服务端 fileName。

    先走 v2 的 `/openapi/v2/media/upload/binary`，失败再退回老接口——两条路**各有
    各的脾气**，都是实测出来的：

    - 老接口 `/task/openapi/upload`（apiKey 走表单）对「会员消费 Key」直接
      `401 ApiKey verification failed`，同一个 key 查 accountStatus 却是通的；
    - v2 接口在 **.cn 域名**回 `{"code":1,"msg":"API Key不存在"}`，同一个 key 在
      **.ai 域名**成功。默认域名是 .ai，所以主路径没问题；但谁把
      RUNNINGHUB_BASE_URL 指到 .cn 时，v2 会坏而老接口可能反而能用。

    所以两条都试，只有两条都失败才报错——错误里带两条路各自的原文，别只报一条。
    """
    errors: list[str] = []
    try:
        return await _upload_v2(api_key, filename, content, content_type, timeout)
    except RunningHubError as exc:
        errors.append(f"v2: {exc}")
    try:
        return await _upload_legacy(api_key, filename, content, content_type, file_type, timeout)
    except RunningHubError as exc:
        errors.append(f"legacy: {exc}")
    raise RunningHubError("RunningHub 上传文件失败（" + "；".join(errors) + "）")
