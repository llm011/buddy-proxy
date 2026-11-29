"""CodeArts 多账号模型代理、积分额度和每日签到。

上游只支持加密 SSE，OpenAI 多轮与工具调用原样保留；非流式在本地聚合。
Anthropic 与 Responses 分别复用路由转换和 OpenAI 出口，不再维护三套协议。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import datetime as dt
import json
import logging
import secrets
import time
from typing import Any, AsyncIterator, Iterable
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from ..core import load_balance as lb_mod
from ..core.account_store import quota_epoch_from
from ..core.metrics import ACCOUNT_META
from ..providers.base import BaseProvider
from ..codebuddy_provider.pipeline import convert_nonstream
from ..protocols.anthropic_adapter import AnthropicStreamConverter, chat_completion_to_anthropic_message
from ..protocols.responses_adapter import ResponsesStreamConverter
from . import catalog as catalog_mod
from . import failover
from .catalog import CatalogCache
from .client import CodeArtsClient, UpstreamError, business_error
from .credentials import AccountRef, AuthError, ensure_account_cred, list_accounts

log = logging.getLogger(__name__)
_DEFAULT_MAX_TOKENS = 8192


def build_chat_body(body: dict[str, Any], model: dict[str, Any]) -> dict[str, Any]:
    messages = []
    for raw in body.get("messages") or []:
        if not isinstance(raw, dict):
            continue
        msg = dict(raw)
        if msg.get("role") == "developer":
            # 网关收到 developer 会 HTTP 200 空响应，而不是明确拒绝。
            msg["role"] = "system"
        content = msg.get("content")
        if content is None:
            msg["content"] = ""
        elif isinstance(content, list):
            normalized = []
            for part in content:
                if not isinstance(part, dict):
                    continue
                kind = part.get("type")
                if kind in ("text", "input_text"):
                    normalized.append({"type": "text", "text": str(part.get("text") or "")})
                elif kind == "image_url" and isinstance(part.get("image_url"), dict):
                    normalized.append(part)
                else:
                    raise ValueError(f"CodeArts 不支持 content 类型 {kind!r}，未发送请求")
            if all(p["type"] == "text" for p in normalized):
                msg["content"] = "".join(p["text"] for p in normalized)
            else:
                msg["content"] = normalized
        messages.append(msg)
    out = {
        "model": model["id"], "messages": messages, "stream": True,
        "max_tokens": int(body.get("max_tokens") or body.get("max_completion_tokens")
                          or min(_DEFAULT_MAX_TOKENS, model.get("max_output_tokens") or _DEFAULT_MAX_TOKENS)),
        "stream_options": {**(body.get("stream_options") or {}), "include_usage": True},
        "tool_stream": True,
    }
    for key in ("temperature", "top_p", "stop", "tools", "tool_choice", "reasoning_effort",
                "presence_penalty", "frequency_penalty", "seed", "response_format"):
        if body.get(key) is not None:
            out[key] = body[key]
    if body.get("strength") and not out.get("reasoning_effort"):
        out["reasoning_effort"] = "none" if body["strength"] == "off" else body["strength"]
    return out


def parse_sse_bytes(raw: bytes) -> list[dict[str, Any]]:
    out = []
    for block in raw.decode("utf-8", errors="replace").replace("\r\n", "\n").split("\n\n"):
        data = "\n".join(line[5:].lstrip() for line in block.splitlines() if line.startswith("data:"))
        if not data or data.strip() == "[DONE]":
            continue
        try:
            payload = json.loads(data)
        except ValueError:
            continue
        if isinstance(payload, dict):
            out.append(payload)
    return out


def aggregate_chunks(chunks: Iterable[dict[str, Any]], model: str) -> dict[str, Any]:
    cid, created = "chatcmpl-codearts-" + secrets.token_hex(8), int(time.time())
    content, reasoning = [], []
    calls: dict[int, dict[str, Any]] = {}
    finish = "stop"
    usage: dict[str, Any] = {}
    for chunk in chunks:
        cid = str(chunk.get("id") or cid)
        created = int(chunk.get("created") or created)
        if isinstance(chunk.get("usage"), dict):
            usage = chunk["usage"]
        for choice in chunk.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
            if isinstance(delta.get("content"), str):
                content.append(delta["content"])
            if isinstance(delta.get("reasoning_content"), str):
                reasoning.append(delta["reasoning_content"])
            for call in delta.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                index = int(call.get("index") or 0)
                target = calls.setdefault(index, {"id": "", "type": "function",
                                                  "function": {"name": "", "arguments": ""}})
                target["id"] = str(call.get("id") or target["id"])
                fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                target["function"]["name"] = str(fn.get("name") or target["function"]["name"])
                target["function"]["arguments"] += str(fn.get("arguments") or "")
            finish = str(choice.get("finish_reason") or finish)
    message = {"role": "assistant", "content": "".join(content)}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if calls:
        message["tool_calls"] = [calls[i] for i in sorted(calls)]
    result = {"id": cid, "object": "chat.completion", "created": created, "model": model,
              "choices": [{"index": 0, "message": message, "finish_reason": finish}]}
    if usage:
        result["usage"] = usage
    return result


def add_estimated_credit(payload: dict[str, Any], model: dict[str, Any]) -> None:
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return
    if any(isinstance(usage.get(k), (int, float)) for k in ("credit", "credits", "points_consumed")):
        return
    credit = model.get("credit") if isinstance(model.get("credit"), dict) else {}
    try:
        ratio = float(credit.get("ratio") or 0)
        input_price = float(credit.get("input_price") or 0)
        cache_price = float(credit.get("cache_price") or 0)
        output_price = float(credit.get("output_price") or 0)
    except (ValueError, TypeError):
        return
    prompt = int(usage.get("prompt_tokens") or 0)
    cached = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
    completion = int(usage.get("completion_tokens") or 0)
    estimated = ratio * ((prompt - cached) * input_price + cached * cache_price
                         + completion * output_price) / 1_000_000
    usage["credits"] = round(estimated, 6)
    usage["credit_derived"] = True
    usage["credit_basis"] = "上游目录单价与倍率 × 本次 usage token（估算，非实扣）"


class CodeArtsProvider(BaseProvider):
    id = "codearts"
    name = "华为云 CodeArts Agent（码道）"
    supports_checkin = True

    def __init__(self):
        self._catalogs: dict[str, CatalogCache] = {}
        self._clients: dict[str, CodeArtsClient] = {}
        self._catalog_error = ""

    def ensure_auth(self) -> None:
        if not list_accounts():
            raise HTTPException(status_code=401, detail={"error": {
                "message": "CodeArts 未导入账号：请在额度页从客户端导入或浏览器登录",
                "type": "authentication_error"}})

    def health(self) -> dict[str, Any]:
        accounts = list_accounts()
        return {"id": self.id, "name": self.name, "configured": bool(accounts),
                "accounts": [{"id": a.id, "name": a.alias or a.name} for a in accounts],
                "models": len(self.models()), "catalog_error": self._catalog_error}

    def models(self) -> list[dict[str, Any]]:
        merged: dict[str, dict[str, Any]] = {}
        for cache in self._catalogs.values():
            for model in cache.models:
                merged[model["id"].lower()] = model
        if not merged:
            merged = {m["model_id"].lower(): {
                "id": m["model_id"], "name": m["model_name"],
                "description": "", "context_length": m.get("context_window"),
                "max_output_tokens": m.get("max_tokens"),
                "supports_images": bool(m.get("supports_images")),
                "multiplier": None, "credit": {},
            } for m in catalog_mod.FALLBACK_MODELS}
        return [catalog_mod.model_to_openai(m, self.id) for m in merged.values()]

    def _all_known(self) -> list[dict[str, Any]]:
        return [dict(m, id=m["id"], name=str(m.get("name") or m["id"]).split("（")[0])
                for m in self.models()]

    def _resolve_model(self, raw: str) -> dict[str, Any]:
        bare = raw.strip().removeprefix(self.id + "/")
        for model in self._all_known():
            if bare.lower() in (model["id"].lower(), model["name"].lower()):
                return model
        raise HTTPException(status_code=400, detail={"error": {
            "message": f"CodeArts 未知模型 {bare}，请从 /v1/models 选择真实 model_id",
            "type": "invalid_request_error"}})

    def accepts_model(self, model: str, aliases: bool = True) -> bool:
        bare = model.strip().removeprefix(self.id + "/")
        return any(bare.lower() == m["id"].lower() or
                   (aliases and bare.lower() == m["name"].lower()) for m in self._all_known())

    def context_window(self, model: str) -> int | None:
        try:
            return self._resolve_model(model).get("context_length")
        except HTTPException:
            return None

    def model_multiplier(self, model: str) -> float | None:
        try:
            return self._resolve_model(model).get("multiplier")
        except HTTPException:
            return None

    def quota_epoch(self) -> str:
        return quota_epoch_from(list_accounts)

    async def _client_for(self, account: AccountRef) -> tuple[CodeArtsClient, dict[str, Any]]:
        cred = await asyncio.to_thread(ensure_account_cred, account.id)
        client = self._clients.get(account.id)
        if client is None or client.cred.get("security_token") != cred.get("security_token"):
            if client:
                await client.aclose()
            client = CodeArtsClient(cred)
            self._clients[account.id] = client
        return client, cred

    async def _catalog_for(self, account: AccountRef) -> list[dict[str, Any]]:
        cache = self._catalogs.setdefault(account.id, CatalogCache())
        if cache.fresh:
            return cache.models
        client, _ = await self._client_for(account)
        try:
            payload = await client.get_json("/v1/model/builtin")
            models = catalog_mod.parse_models(payload)
            if not models:
                raise UpstreamError("CodeArts 模型目录为空")
            cache.store(account.id, models)
            self._catalog_error = ""
            return models
        except (UpstreamError, AuthError) as exc:
            cache.error = str(exc)
            self._catalog_error = str(exc)
            if cache.models:
                return cache.models
            raise

    def has_model_capacity(self, model: str) -> bool:
        return bool(list_accounts()) and bool(failover.available_accounts())

    async def _open_stream(self, account: AccountRef, model: dict[str, Any],
                           upstream_body: dict[str, Any]):
        client, _ = await self._client_for(account)
        if account.id not in self._catalogs or not self._catalogs[account.id].fresh:
            try:
                models = await self._catalog_for(account)
                exact = next((m for m in models if m["id"].lower() == model["id"].lower()), None)
                if exact:
                    # 调用方后续还要用同一份目录价格计算积分，不能只替换局部变量。
                    model.clear()
                    model.update(exact)
            except (AuthError, UpstreamError):
                if model["id"] not in [m["model_id"] for m in catalog_mod.FALLBACK_MODELS]:
                    raise
        return client.chat_bytes(upstream_body, model)

    async def forward(self, body: dict[str, Any], protocol: str,
                      original: dict[str, Any] | None = None):
        self.ensure_auth()
        model = self._resolve_model(str(body.get("model") or ""))
        try:
            upstream_body = build_chat_body(body, model)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        accounts = failover.available_accounts()
        state = __import__("buddy_proxy.core.state", fromlist=["proxy_state"])
        accounts = lb_mod.reorder(getattr(state, "proxy_state", None), self.id, accounts, model=model["id"])
        if not accounts:
            raise HTTPException(status_code=429, detail={"error": {
                "message": "CodeArts 所有账号均冷却中；" + failover.cooldown_report(),
                "type": "rate_limit_error"}})
        last_error: Exception | None = None
        for account in accounts:
            meta = ACCOUNT_META.get()
            if isinstance(meta, dict):
                meta["account"] = account.id
            try:
                stream = await self._open_stream(account, model, upstream_body)
                first_events = []
                async for chunk in _iter_sse(stream):
                    error = business_error(chunk)
                    if error:
                        raise error
                    first_events.append(chunk)
                    if not _role_only(chunk):
                        break
                if not first_events:
                    raise UpstreamError("CodeArts 返回空流")
                chunks = _chain_stream(first_events, stream)
                if body.get("stream"):
                    if protocol == "anthropic":
                        return StreamingResponse(
                            _anthropic_stream(chunks, model),
                            media_type="text/event-stream",
                            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
                    if protocol == "responses":
                        return StreamingResponse(
                            _responses_stream(chunks, model),
                            media_type="text/event-stream",
                            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
                    return StreamingResponse(_openai_stream(chunks, model),
                                             media_type="text/event-stream",
                                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
                payload = aggregate_chunks([chunk async for chunk in chunks], model["id"])
                add_estimated_credit(payload, model)
                payload = convert_nonstream(payload, protocol, original or body)
                return JSONResponse(payload)
            except (AuthError, UpstreamError) as exc:
                last_error = exc
                status = exc.status if isinstance(exc, UpstreamError) else 401
                if status in (401, 403):
                    failover.mark_cooldown(account.id, reason="登录态失效，请重新导入或登录")
                elif status == 429:
                    failover.mark_cooldown(account.id, quota=True, reason=str(exc))
                elif status >= 500:
                    failover.mark_cooldown(account.id, reason=str(exc))
                log.info("CodeArts 账号 %s 请求未采用：%s", account.id, str(exc)[:200])
        detail = str(last_error or "没有可用账号")
        status = last_error.status if isinstance(last_error, UpstreamError) and last_error.status in (400, 401, 402, 429) else 502
        raise HTTPException(status_code=status, detail={"error": {
            "message": "CodeArts 所有账号均不可用：" + detail,
            "type": "rate_limit_error" if status == 429 else "bad_gateway"}})

    def _quota_for(self, account: AccountRef, index: int) -> list[dict[str, Any]]:
        prefix = f"CodeArts #{index} · {account.alias or account.name or account.id} · "

        async def fetch():
            client, _ = await self._client_for(account)
            try:
                return await client.get_json("/snap-manager/v1/statistics/plugin")
            finally:
                await client.aclose()
                self._clients.pop(account.id, None)

        try:
            payload = asyncio.run(fetch())
            return quota_items(payload, prefix)
        except Exception as exc:  # noqa: BLE001 - 单账号失败不能清空整卡
            return [{"label": prefix + "额度查询失败", "used": None, "total": None,
                     "remaining": str(exc)[:150], "percent": None, "unit": None}]

    def quota(self) -> dict[str, Any] | None:
        accounts = list_accounts()
        if not accounts:
            return {"items": [{"label": "CodeArts", "remaining": "未导入账号，请从客户端导入或浏览器登录",
                               "used": None, "total": None, "percent": None}]}
        items = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(accounts))) as pool:
            futures = [pool.submit(self._quota_for, a, i) for i, a in enumerate(accounts, 1)]
            for future in futures:
                items.extend(future.result())
        return {"items": items, "level": None}

    def _campaigns_for(self, account: AccountRef) -> list[dict[str, Any]]:
        async def fetch():
            client, _ = await self._client_for(account)
            try:
                return await client.get_json("/v1/ops/delivery?channel=IDE")
            finally:
                await client.aclose()
                self._clients.pop(account.id, None)
        data = asyncio.run(fetch()).get("data") or {}
        return [x for x in data.get("items") or [] if isinstance(x, dict) and _is_checkin(x)]

    def _checkin_one(self, account: AccountRef, index: int, *, claim: bool = False) -> dict[str, Any]:
        try:
            campaigns = self._campaigns_for(account)
            if claim:
                self._claim_campaigns(account, campaigns)
                campaigns = self._campaigns_for(account)
            return checkin_view(campaigns, index=index, account=account.alias or account.name)
        except Exception as exc:  # noqa: BLE001 - 签到失败不冷却聊天账号
            return {"index": index, "account": account.alias or account.name,
                    "checked_in": False, "claimable": False, "error": str(exc)[:180]}

    def _claim_campaigns(self, account: AccountRef, campaigns: list[dict[str, Any]]) -> None:
        async def run():
            client, _ = await self._client_for(account)
            try:
                for campaign in campaigns:
                    if not _is_checkin(campaign):
                        continue
                    status = campaign.get("status")
                    cid = campaign.get("campaignId")
                    if status == "CLAIMED":
                        await client.post_json("/v1/ops/confirm", {"campaignId": cid})
                    elif status == "ELIGIBLE" and campaign.get("claimable") is True:
                        await client.post_json("/v1/ops/claim", {
                            "campaignId": cid, "idempotentKey": secrets.token_hex(16), "channel": "IDE"})
                        # confirm 只认 campaignId，多带 channel 会 HDN.1000。
                        await client.post_json("/v1/ops/confirm", {"campaignId": cid})
            finally:
                await client.aclose()
                self._clients.pop(account.id, None)
        asyncio.run(run())

    def checkin_status(self) -> dict[str, Any] | None:
        accounts = [self._checkin_one(a, i) for i, a in enumerate(list_accounts(), 1)]
        return _checkin_aggregate(accounts)

    def checkin_claim(self) -> dict[str, Any] | None:
        accounts = [self._checkin_one(a, i, claim=True) for i, a in enumerate(list_accounts(), 1)]
        return _checkin_aggregate(accounts)


def _is_checkin(campaign: dict[str, Any]) -> bool:
    kind = str(campaign.get("type") or "").upper()
    event = str((campaign.get("extra") or {}).get("triggerEvent") or "").lower()
    title = str(campaign.get("title") or "")
    return kind == "USER_LOGIN" or event == "user.login" or (
        "签到" in title and not any(x in title for x in ("报名", "认证", "注册", "邀请")))


def _next_checkin_epoch(campaigns: list[dict[str, Any]]) -> float | None:
    tomorrow = dt.datetime.now(ZoneInfo("Asia/Shanghai")).replace(
        hour=0, minute=0, second=0, microsecond=0) + dt.timedelta(days=1)
    ends = []
    for campaign in campaigns:
        raw = str((campaign.get("extra") or {}).get("endTime") or "")
        try:
            ends.append(dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp())
        except ValueError:
            pass
    if ends and min(ends) < tomorrow.timestamp():
        return min(ends) if min(ends) > time.time() else None
    return tomorrow.timestamp()


def checkin_view(campaigns: list[dict[str, Any]], *, index: int = 1, account: str = "") -> dict[str, Any]:
    active = [c for c in campaigns if not (c.get("extra") or {}).get("triggerMode") == "AUTO_GRANT"]
    done = bool(active) and all(c.get("status") in ("CONFIRMED", "CONSUMED", "CLAIMED") for c in active)
    claimable = any(c.get("status") == "ELIGIBLE" and c.get("claimable") is True for c in active)
    amount = sum(float(c.get("benefitAmount") or 0) for c in active)
    return {"index": index, "account": account, "checked_in": done, "done_today": done,
            "claimable": claimable, "inactive": not active, "credits": amount or None,
            "next_ts": _next_checkin_epoch(active), "next_ts_source": "inferred",
            "message": "今日签到已到账" if done else f"可领取 {amount:g} 积分" if claimable else "当前没有可领取的签到"}


def _checkin_aggregate(accounts: list[dict[str, Any]]) -> dict[str, Any]:
    if not accounts:
        return {"checked_in": False, "claimable": False, "message": "未导入 CodeArts 账号", "accounts": []}
    claimable = any(a.get("claimable") for a in accounts)
    done = all(a.get("checked_in") for a in accounts if not a.get("error")) and any(a.get("checked_in") for a in accounts)
    return {**accounts[0], "checked_in": done, "done_today": done, "claimable": claimable,
            "message": "全部账号今日已签到" if done else "部分/全部账号可签到" if claimable else "签到状态见账号明细",
            "accounts": accounts}


def quota_items(payload: dict[str, Any], prefix: str) -> list[dict[str, Any]]:
    metrics = payload.get("metrics") or []
    total = next((m for m in metrics if m.get("name") == "usageTotalPackageCredit"), None)
    if not isinstance(total, dict) or "package_credit_amount" not in total:
        return [{"label": prefix + "积分套餐", "remaining": "未开通积分套餐或上游未返回积分指标",
                 "used": None, "total": None, "percent": None}]
    amount = float(total.get("package_credit_amount") or 0)
    used = float(total.get("package_credit_used") or 0)
    remain = float(total.get("package_credit_remain") or 0)
    package = payload.get("package") or {}
    items = [{"label": prefix + "积分总额", "used": used, "total": amount,
              "remaining": remain, "percent": round(used / amount * 100, 2) if amount else None,
              "unit": "credits", "note": str(package.get("package_name_cn") or "")}]
    for key, label in (("usageBasicPackageCredit", "基础套餐"),
                       ("usageOnDemandPackageCredit", "按需额度"),
                       ("usageBonusPackageCredit", "赠送积分")):
        metric = next((m for m in metrics if m.get("name") == key), None)
        if isinstance(metric, dict) and float(metric.get("package_credit_amount") or 0) > 0:
            total_i = float(metric.get("package_credit_amount") or 0)
            remain_i = float(metric.get("package_credit_remain") or 0)
            items.append({"label": prefix + label, "used": total_i - remain_i,
                          "total": total_i, "remaining": remain_i,
                          "percent": round((total_i - remain_i) / total_i * 100, 2),
                          "unit": "credits"})
    return items


async def _iter_sse(stream: AsyncIterator[bytes]) -> AsyncIterator[dict[str, Any]]:
    buffer = b""
    async for raw in stream:
        buffer += raw
        while b"\n\n" in buffer:
            block, buffer = buffer.split(b"\n\n", 1)
            for chunk in parse_sse_bytes(block + b"\n\n"):
                yield chunk
    if buffer:
        for chunk in parse_sse_bytes(buffer):
            yield chunk


def _role_only(chunk: dict[str, Any]) -> bool:
    choices = chunk.get("choices") or []
    if len(choices) != 1:
        return False
    delta = choices[0].get("delta") or {}
    return delta.get("role") == "assistant" and not choices[0].get("finish_reason") and not any(
        delta.get(k) for k in ("content", "reasoning_content", "tool_calls"))


async def _chain_stream(first: list[dict[str, Any]], rest: AsyncIterator[bytes]) -> AsyncIterator[dict[str, Any]]:
    for chunk in first:
        yield chunk
    async for chunk in _iter_sse(rest):
        error = business_error(chunk)
        if error:
            raise error
        yield chunk


async def _openai_stream(chunks: AsyncIterator[dict[str, Any]], model: dict[str, Any]) -> AsyncIterator[bytes]:
    async for chunk in chunks:
        # 直接补上游的 usage 帧；重复追加 usage 帧会让部分客户端重复记账。
        add_estimated_credit(chunk, model)
        yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode()
    yield b"data: [DONE]\n\n"


async def _responses_stream(chunks: AsyncIterator[dict[str, Any]], model: dict[str, Any]) -> AsyncIterator[str]:
    converter = ResponsesStreamConverter(model["id"])
    async for chunk in chunks:
        add_estimated_credit(chunk, model)
        for name, payload in converter.feed_chunk(chunk):
            yield f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
    for name, payload in converter.finish():
        yield f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


async def _anthropic_stream(chunks: AsyncIterator[dict[str, Any]], model: dict[str, Any]) -> AsyncIterator[str]:
    converter = AnthropicStreamConverter(model["id"])
    async for chunk in chunks:
        add_estimated_credit(chunk, model)
        for name, payload in converter.feed_chunk(chunk):
            yield f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
    for name, payload in converter.finish():
        yield f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
