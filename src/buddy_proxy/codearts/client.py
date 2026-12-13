"""CodeArts 签名 HTTP、ECDH 密钥协商与加密 SSE 客户端。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import time
import uuid
from typing import Any, AsyncIterator

import httpx

from buddy_proxy.core.send_trace import note_send
from ..core import net as core_net
from ..core.errors import describe_exception
from . import crypto
from .signer import sign_request

DEFAULT_GATEWAY = "https://snap-access.cn-north-4.myhuaweicloud.com"
CHAT_PATH = "/api/v2/chat/completions"
_TIMEOUT = httpx.Timeout(connect=20, read=600, write=180, pool=20)


class UpstreamError(RuntimeError):
    def __init__(self, message: str, *, status: int = 502, code: str = ""):
        super().__init__(message[:600])
        self.status = status
        self.code = code


def gateway() -> str:
    return os.getenv("CODEARTS_GATEWAY", DEFAULT_GATEWAY).rstrip("/")


def business_error(payload: Any, *, status: int = 200) -> UpstreamError | None:
    if not isinstance(payload, dict):
        return None
    code = str(payload.get("error_code") or "").strip()
    message = str(payload.get("error_msg") or payload.get("message") or "").strip()
    if not code and "code" in payload and payload.get("code") not in (0, "0", None):
        code = str(payload.get("code"))
    if not code:
        return None
    lowered = (code + " " + message).lower()
    mapped = status if status >= 400 else 502
    if "tm.00001041" in lowered or "并发会话" in lowered or "429" in lowered:
        mapped = 429
    elif any(x in lowered for x in ("401", "unauthorized", "invalid_token", "expired token")):
        mapped = 401
    elif any(x in lowered for x in ("quota", "余额不足", "积分不足")):
        mapped = 429
    elif "inferhub.001001005" in lowered or "hdn." in lowered:
        mapped = 400
    return UpstreamError(message or f"CodeArts 上游错误（{code}）", status=mapped, code=code)


class CodeArtsClient:
    def __init__(self, cred: dict[str, Any]):
        self.cred = cred
        self._client = core_net.provider_async_client("codearts", timeout=_TIMEOUT)
        self._key: crypto.SessionKey | None = None
        self._key_lock = asyncio.Lock()
        digest = hashlib.sha256(str(cred.get("user_id") or cred.get("access_key") or "").encode()).hexdigest()[:24]
        self.session_id = f"buddy-{digest}"

    async def aclose(self) -> None:
        await self._client.aclose()

    def _signed(self, method: str, path: str, *, body: bytes = b"",
                content_type: str | None = None) -> dict[str, str]:
        return sign_request(
            method, gateway() + path, body=body, content_type=content_type,
            access_key=str(self.cred.get("access_key") or ""),
            secret_key=str(self.cred.get("secret_key") or ""),
            security_token=str(self.cred.get("security_token") or ""),
        )

    def _identity(self) -> dict[str, str]:
        version = os.getenv("CODEARTS_CLIENT_VERSION", "26.11.300")
        return {
            "Agent-Type": "PromptCenter", "X-Language": "zh-cn",
            "User-Agent": f"codearts/{version}", "plugin-name": "codemate_vscode",
            "plugin-version": version, "ide-name": "CodeArts Agent", "ide-version": version,
        }

    def _chat_identity(self) -> dict[str, str]:
        # 消费记录按 AgentCore 的 x-ot-client-type 归因，缺省会显示 unknown。
        return {**self._identity(), "Agent-Type": "ChatAgent",
                "x-ot-client-type": "IDE",
                "x-ot-client-version": os.getenv("CODEARTS_CLIENT_VERSION", "26.11.300")}

    async def _json(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode() if payload is not None else b""
        content_type = "application/json" if payload is not None else None
        headers = {**self._signed(method, path, body=raw, content_type=content_type), **self._identity()}
        if content_type:
            headers["Content-Type"] = content_type
        try:
            response = await self._client.request(method, gateway() + path, content=raw, headers=headers)
        except httpx.HTTPError as exc:
            raise UpstreamError(f"CodeArts 网络错误：{describe_exception(exc)}") from exc
        text = response.text[:500]
        try:
            data = response.json()
        except ValueError as exc:
            raise UpstreamError(f"CodeArts 返回非 JSON（HTTP {response.status_code}）") from exc
        if response.status_code >= 400:
            error = business_error(data, status=response.status_code)
            raise error or UpstreamError(f"CodeArts HTTP {response.status_code}: {text}", status=response.status_code)
        error = business_error(data)
        if error:
            raise error
        if not isinstance(data, dict):
            raise UpstreamError("CodeArts 响应不是 JSON 对象")
        return data

    async def get_json(self, path: str) -> dict[str, Any]:
        return await self._json("GET", path)

    async def post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._json("POST", path, payload)

    async def _ensure_key(self) -> crypto.SessionKey:
        if self._key and self._key.expires_at - time.time() > 300:
            return self._key
        async with self._key_lock:
            if self._key and self._key.expires_at - time.time() > 300:
                return self._key
            private, public = crypto.new_key_exchange()
            payload = await self._json("POST", "/api/v1/security/key-exchange", {
                "clientPublicKey": public, "sessionId": secrets.token_hex(16),
                "timestamp": int(time.time() * 1000),
            })
            body = payload.get("data") if isinstance(payload.get("data"), dict) else payload
            try:
                key = crypto.finish_key_exchange(private, body)
            except (ValueError, TypeError) as exc:
                raise UpstreamError("CodeArts 密钥协商响应无效") from exc
            if not key.key_id:
                raise UpstreamError("CodeArts 密钥协商缺少 keyId")
            self._key = key
            return key

    async def chat_bytes(self, body: dict[str, Any], model: dict[str, Any]) -> AsyncIterator[bytes]:
        """上游统一流式；非流式客户端由 provider 聚合，避免模型只支持 SSE 时失败。"""
        key = await self._ensure_key()
        timestamp = int(time.time() * 1000)
        raw = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()
        encrypted, enc_headers = crypto.encrypt_chat(key, raw, timestamp)
        headers = {
            **self._signed("POST", CHAT_PATH, body=encrypted,
                           content_type="application/octet-stream"),
            **enc_headers, **self._chat_identity(), "Accept": "text/event-stream",
            "X-Encrypt-Capable": "sm4-gcm", "user-session-id": self.session_id,
            "user-msg-id": str(uuid.uuid4()), "model-id": model["id"],
            "model-name": model["name"], "x-auth-token": str(self.cred.get("security_token") or ""),
        }
        try:
            request = self._client.build_request("POST", gateway() + CHAT_PATH,
                                                  content=encrypted, headers=headers)
            note_send()
            response = await self._client.send(request, stream=True)
        except httpx.HTTPError as exc:
            raise UpstreamError(f"CodeArts 聊天连接失败：{describe_exception(exc)}") from exc
        try:
            if response.status_code >= 400:
                error_raw = (await response.aread()).decode("utf-8", errors="replace").strip()
                try:
                    error_raw = crypto.decrypt_chat_chunk(key, error_raw, 0)
                except (ValueError, UnicodeDecodeError):
                    pass
                try:
                    payload = json.loads(error_raw.removeprefix("data:").strip())
                except ValueError:
                    payload = None
                error = business_error(payload, status=response.status_code)
                raise error or UpstreamError(
                    f"CodeArts 聊天 HTTP {response.status_code}: {error_raw[:300]}",
                    status=response.status_code)
            if response.headers.get("x-encrypt-algo", "").lower() != "sm4-gcm":
                async for chunk in response.aiter_bytes():
                    yield chunk
                return
            buffer = ""
            index = 0
            async for chunk in response.aiter_text():
                buffer += chunk.replace("\r\n", "\n")
                while "\n\n" in buffer:
                    block, buffer = buffer.split("\n\n", 1)
                    if not block.strip():
                        continue
                    try:
                        plain = crypto.decrypt_chat_chunk(key, block, index)
                    except (ValueError, UnicodeDecodeError) as exc:
                        raise UpstreamError("CodeArts 加密响应解密失败") from exc
                    index += 1
                    yield plain.encode() + (b"" if plain.endswith("\n\n") else b"\n\n")
            if buffer.strip():
                plain = crypto.decrypt_chat_chunk(key, buffer, index)
                yield plain.encode() + (b"" if plain.endswith("\n\n") else b"\n\n")
        finally:
            await response.aclose()

    async def heartbeat(self, status: str) -> None:
        path = f"/snap-manager/v1/chat-session/heartbeat?status={status}"
        raw = b""
        headers = {**self._signed("PUT", path), **self._identity(),
                   "user-session-id": self.session_id}
        try:
            response = await self._client.put(gateway() + path, content=raw, headers=headers)
            if response.status_code >= 400:
                return
        except httpx.HTTPError:
            return
