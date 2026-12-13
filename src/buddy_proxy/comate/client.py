"""Python 原生 Comate SaaS HTTP/SSE 客户端（不依赖 Node）。"""

from __future__ import annotations

import json
import platform
import uuid
from typing import Any, AsyncIterator
from urllib.parse import quote

from buddy_proxy.core.send_trace import note_send
from .credentials import account_id_for

import httpx

BASE_URL = "https://comate.baidu.com"
AUTOWORK = "/api/aidevops/autocomate/rest/autowork/v2"
MODELS_PATH = "/api/v2/api/models/available"
IDE = "zulucli"
IDE_VERSION = "1.8.1"
PLUGIN_VERSION = "4.13.5"
AGENT_VERSION = 12


class ComateError(RuntimeError):
    def __init__(self, message: str, *, status: int = 502, kind: str = "upstream", code: Any = None):
        super().__init__(message)
        self.status = status
        self.kind = kind
        self.code = code


def user_headers(license_value: str) -> dict[str, str]:
    encoded = quote(license_value, safe="")
    return {
        "login-name": encoded,
        "Uuap-login-name": encoded,
        "X-Source": "COMATE",
        "Content-Type": "application/json",
        "plugin-version": f"{IDE}-{PLUGIN_VERSION}",
        "x-skip-fcnap": "yes",
        "Accept-Language": "zh-CN,zh",
    }


def client_info(license_value: str) -> dict[str, Any]:
    return {"username": license_value, "ide": IDE, "ideVersion": IDE_VERSION,
            "pluginVersion": PLUGIN_VERSION}


def _error_for(kind: str, code: Any = None) -> ComateError:
    if str(code) in ("401", "403"):
        return ComateError("Comate license 已失效；请重新登录 Comate / zulu login，或更新 COMATE_LICENSE。",
                           status=401, kind="auth", code=code)
    if str(code) == "429":
        return ComateError("Comate 额度不足或请求过于频繁；请检查套餐额度并稍后重试。",
                           status=429, kind="quota", code=code)
    return ComateError(f"Comate {kind}失败（上游未提供可展示的错误详情）。", code=code)


def _unwrap(payload: Any, what: str) -> Any:
    if not isinstance(payload, dict):
        raise ComateError(f"Comate {what}返回了非对象响应。")
    code = payload.get("code")
    if isinstance(code, (int, float)) and not 200 <= code < 300:
        raise _error_for(what, code)
    if payload.get("success") is False:
        raise _error_for(what, payload.get("code"))
    return payload.get("data")


class ComateClient:
    def __init__(self, license_value: str, http: httpx.AsyncClient):
        self.license = license_value
        self.account_id = account_id_for(license_value)
        self.http = http

    def headers(self, *, stream: bool = False) -> dict[str, str]:
        out = {**user_headers(self.license), "X-Trace-Id": str(uuid.uuid4())}
        if stream:
            out["Accept"] = "text/event-stream"
        return out

    async def _json(self, response: httpx.Response, what: str) -> Any:
        if response.status_code in (401, 403):
            raise _error_for(what, 401)
        if response.status_code == 429:
            raise _error_for(what, 429)
        if response.status_code >= 400:
            raise ComateError(f"Comate {what}失败：HTTP {response.status_code}。")
        try:
            payload = response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise ComateError(f"Comate {what}返回非 JSON 响应。") from exc
        return _unwrap(payload, what)

    async def list_models(self) -> list[dict[str, Any]]:
        try:
            response = await self.http.get(MODELS_PATH, params={
                "key": self.license, "type": "ZULU", "repoName": "", "loopVersion": "v2",
                "zuluVersion": PLUGIN_VERSION, "source": "plugin",
            }, headers=self.headers())
            data = await self._json(response, "模型目录")
        except httpx.HTTPError as exc:
            raise ComateError("Comate 模型目录网络请求失败，请稍后重试。") from exc
        items = data if isinstance(data, list) else data.get("models") if isinstance(data, dict) else []
        return [m for m in items or [] if isinstance(m, dict)]

    async def _post(self, path: str, body: dict[str, Any], what: str) -> Any:
        try:
            response = await self.http.post(path, json=body, headers=self.headers())
        except httpx.HTTPError as exc:
            raise ComateError(f"Comate {what}网络请求失败，请检查网络后重试。") from exc
        return await self._json(response, what)

    async def create_conversation(self) -> str:
        data = await self._post(f"{AUTOWORK}/conversation", client_info(self.license), "创建会话")
        value = data.get("id") if isinstance(data, dict) else None
        if value is None:
            raise ComateError("Comate 创建会话未返回 id。")
        return str(value)

    async def create_task(self, conversation_id: str) -> str:
        data = await self._post(f"{AUTOWORK}/task", {
            "conversationId": conversation_id,
            **client_info(self.license),
            "agentId": "1",
            "agentVersion": AGENT_VERSION,
            "agentInfo": {"agentId": "1", "agentName": "Zulu", "isProjectAgent": False},
        }, "创建任务")
        value = data.get("taskId") if isinstance(data, dict) else None
        if value is None:
            raise ComateError("Comate 创建任务未返回 taskId。")
        return str(value)

    async def create_session(self) -> tuple[str, str]:
        conversation_id = await self.create_conversation()
        return conversation_id, await self.create_task(conversation_id)

    def build_execute_body(self, *, conversation_id: str, task_id: str, query: str,
                           model_key: str, system_reminder: str = "",
                           tool_use_results: list[dict[str, Any]] | None = None,
                           is_user_query: bool = True, is_first_query: bool = False,
                           thinking: dict[str, Any] | None = None) -> dict[str, Any]:
        body = {
            **client_info(self.license),
            "taskId": task_id, "conversationId": conversation_id,
            "agentId": "1", "agentVersion": AGENT_VERSION,
            "query": query, "modelKey": model_key,
            "sendMode": "normal", "startGoal": False, "hasMcp": False,
            "isUserQuery": is_user_query, "isMockQuery": False, "localIndex": False,
            "systemReminder": system_reminder,
            "uploadBaseInfo": {
                "extName": IDE, "extVersion": PLUGIN_VERSION, "ideType": IDE,
                "ideName": IDE, "ideVersion": IDE_VERSION, "vcsType": "git",
                "vcsRepo": "", "vcsBranchName": "", "license": self.license,
                "pluginVersion": PLUGIN_VERSION, "triggerSource": "",
            },
            "sysInfo": {"os": platform.system().lower(), "defaultShell": "", "homeDir": "",
                        "installedCommands": [], "notInstalledCommands": [], "workspacePath": ""},
            "contexts": [], "toolUseResults": tool_use_results or [], "subAgents": [],
            "extendUserQueryInfo": {"commands": [], "skills": [], "subagents": [], "rules": []},
            "extend": {"isMultiWorkspace": False, "useWorkflow": False},
            "agentInfo": {"type": "main", "agentId": "1", "agentName": "Zulu",
                          "isProjectAgent": False, "isCustomAgent": False},
        }
        if is_first_query:
            body["isFirstQuery"] = True
        # 不猜模型参数：models.resolve_thinking 只返回 config 明确允许的键。
        body.update(thinking or {})
        return body

    async def start_execute(self, body: dict[str, Any]) -> httpx.Response:
        try:
            request = self.http.build_request("POST", f"{AUTOWORK}/execute", json=body,
                                              headers=self.headers(stream=True))
            note_send(self.account_id)
            response = await self.http.send(request, stream=True)
        except httpx.HTTPError as exc:
            raise ComateError("Comate 执行网络请求失败，请检查网络后重试。") from exc
        content_type = response.headers.get("content-type", "")
        if response.status_code >= 400 or "text/event-stream" not in content_type.lower():
            try:
                await response.aread()
                await self._json(response, "执行")
            finally:
                await response.aclose()
            raise ComateError("Comate 执行未返回事件流。")
        return response


async def iter_sse(response: httpx.Response) -> AsyncIterator[dict[str, Any]]:
    """按 SSE 空行组帧，兼容 data 多行与任意网络断帧；结束/异常始终关流。"""
    data_lines: list[str] = []
    try:
        async for raw in response.aiter_lines():
            line = raw.rstrip("\r")
            if not line:
                if data_lines:
                    data = "\n".join(data_lines).strip()
                    data_lines.clear()
                    if data and data != "[DONE]":
                        try:
                            event = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(event, dict):
                            yield event
                continue
            if line.startswith(":"):
                continue
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if data_lines:
            data = "\n".join(data_lines).strip()
            if data and data != "[DONE]":
                try:
                    event = json.loads(data)
                except json.JSONDecodeError:
                    event = None
                if isinstance(event, dict):
                    yield event
    finally:
        await response.aclose()


def raise_for_event(event: dict[str, Any]) -> None:
    content = event.get("content") or {}
    kind = content.get("type")
    detail = content.get("detail") or {}
    code = detail.get("code") if isinstance(detail, dict) else None
    if kind == "EXCEPTION":
        if str(code) in ("401", "403"):
            raise _error_for("执行", 401)
        if str(code) == "429":
            raise _error_for("执行", 429)
        raise ComateError("Comate 执行异常；请重试。若持续失败，请重新登录 Comate。", code=code)
    if kind in ("QUOTA_EXCEED", "DOWNGRADE"):
        raise _error_for("额度检查", 429)
    if kind == "NEED_RETRY_EXCEPTION":
        raise ComateError("Comate 暂时要求重试；请稍后重新发送请求。", status=503, kind="retry")
