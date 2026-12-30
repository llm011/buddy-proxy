"""``agy-safe`` provider：通过未修改的官方 ``agy`` CLI 多 profile 隔离转发请求。

安全默认：
- 每个 profile 使用专属空工作目录 ``<profile_dir>/workspace`` 作为 ``cwd``；
- 默认**不**传 ``--dangerously-skip-permissions``，防止 prompt 注入修改用户代码；
- 顶层传 ``--no-server`` + ``HOME=<profile_dir>`` +
  ``AGY_CLI_FORCE_FILE_TOKEN_STORAGE=true`` + ``AGY_CLI_DISABLE_AUTO_UPDATE=true``；
- 保留官方 CLI 原生 system prompt（已知局限：无法去除）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import pathlib
import time
import uuid
from datetime import datetime
from typing import Any, AsyncIterator, Sequence

from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from buddy_proxy.core import load_balance as lb_mod
from buddy_proxy.core import test_account
from buddy_proxy.core.metrics import ACCOUNT_META
from buddy_proxy.providers.base import BaseProvider

from . import cli, profiles

log = logging.getLogger(__name__)

PROVIDER_ID = "agy-safe"
DISPLAY_NAME = "AGY Safe (官方 CLI)"
VALID_EFFORTS = frozenset({"none", "low", "medium", "high", "xhigh", "max"})

#: 本机实测 `agy models`（1.6.5）兜底目录，未登录或刷新失败时仍可展示模型清单。
FALLBACK_MODELS: list[dict[str, Any]] = [
    {"id": "gemini-4-neon-medium", "object": "model", "owned_by": PROVIDER_ID, "name": "Gemini Neon (Medium)"},
    {"id": "gemini-4-neon-high", "object": "model", "owned_by": PROVIDER_ID, "name": "Gemini Neon (High)"},
    {"id": "gemini-4-carbon-medium", "object": "model", "owned_by": PROVIDER_ID, "name": "Gemini Carbon (Medium)"},
    {"id": "gemini-4-carbon-high", "object": "model", "owned_by": PROVIDER_ID, "name": "Gemini Carbon (High)"},
    {"id": "gemini-helium-medium", "object": "model", "owned_by": PROVIDER_ID, "name": "Gemini Helium (Medium)"},
    {"id": "gemini-helium-high", "object": "model", "owned_by": PROVIDER_ID, "name": "Gemini Helium (High)"},
    {"id": "gemini-4-hydrogen-medium", "object": "model", "owned_by": PROVIDER_ID, "name": "Gemini Hydrogen (Medium)"},
    {"id": "claude-opus-5-5-medium", "object": "model", "owned_by": PROVIDER_ID, "name": "Claude Opus 5.5 (Medium)"},
    {"id": "claude-sonnet-5-5-medium", "object": "model", "owned_by": PROVIDER_ID, "name": "Claude Sonnet 5.5 (Medium)"},
]


def _lb_state() -> Any:
    try:
        from buddy_proxy.core.state import get_state
        return get_state()
    except Exception:  # noqa: BLE001
        return None


def _iso_to_ts(value: str | None) -> float | None:
    if not value:
        return None
    try:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    return str(content or "")


def _messages_to_prompt(messages: Sequence[Any]) -> str:
    """将 OpenAI messages 扁平化为多轮提示词，确保不丢失历史上下文。"""
    if not messages:
        return ""
    if len(messages) == 1 and isinstance(messages[0], dict) and messages[0].get("role") == "user":
        return _content_to_text(messages[0].get("content"))
    parts: list[str] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").strip().lower()
        text = _content_to_text(msg.get("content")).strip()
        if not text:
            continue
        label = {"system": "System", "developer": "System", "user": "User", "assistant": "Assistant", "tool": "Tool"}.get(role, role.title())
        parts.append(f"[{label}]\n{text}")
    return "\n\n".join(parts)


def _normalize_usage(raw_usage: Any) -> dict[str, int] | None:
    if not isinstance(raw_usage, dict):
        return None
    inp = raw_usage.get("input_tokens")
    out = raw_usage.get("output_tokens")
    if inp is None and out is None:
        return None
    try:
        prompt_tokens = int(inp or 0)
        completion_tokens = int(out or 0)
        total_tokens = int(raw_usage.get("total_tokens") or (prompt_tokens + completion_tokens))
    except (TypeError, ValueError):
        return None
    res: dict[str, int] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
    }
    cache_read = raw_usage.get("cache_read_tokens")
    if cache_read is not None:
        try:
            res["cached_tokens"] = int(cache_read or 0)
        except (TypeError, ValueError):
            pass
    return res


def _usage_is_nonzero(usage: dict[str, int] | None) -> bool:
    if not isinstance(usage, dict):
        return False
    return bool(
        int(usage.get("prompt_tokens") or 0) > 0
        or int(usage.get("completion_tokens") or 0) > 0
        or int(usage.get("cached_tokens") or 0) > 0
    )


def read_transcript_usage(profile_dir: pathlib.Path | str | None, conversation_id: str) -> dict[str, int] | None:
    """只读回读该 profile 的 ``transcript.jsonl`` 最新一条非零 token 的 ``PLANNER_RESPONSE``。

    仅读取 ``input_tokens`` / ``output_tokens`` / ``cache_read_tokens``，绝不读取正文。
    """
    cid = str(conversation_id or "").strip()
    if not profile_dir or not cid or "/" in cid or "\\" in cid or ".." in cid:
        return None
    tpath = (
        pathlib.Path(profile_dir)
        / ".gemini" / "antigravity-cli" / "brain" / cid
        / ".system_generated" / "logs" / "transcript.jsonl"
    )
    if not tpath.is_file():
        return None
    latest: dict[str, int] | None = None
    try:
        with open(tpath, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    raw = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(raw, dict) or raw.get("type") != "PLANNER_RESPONSE":
                    continue
                try:
                    inp = max(0, int(raw.get("input_tokens") or 0))
                    out = max(0, int(raw.get("output_tokens") or 0))
                    cached = max(0, int(raw.get("cache_read_tokens") or 0))
                except (TypeError, ValueError):
                    continue
                if inp == 0 and out == 0 and cached == 0:
                    continue
                prompt = inp + cached
                latest = {
                    "prompt_tokens": prompt,
                    "completion_tokens": out,
                    "cached_tokens": cached,
                    "total_tokens": prompt + out,
                }
    except OSError:
        return None
    return latest


def parse_stream_json_event(line: str) -> dict[str, Any]:
    """解析 ``agy -p --output-format stream-json`` 单行 NDJSON。

    返回值类型：
    - ``{"kind": "delta", "text": "..."}``
    - ``{"kind": "result", "text": "...", "usage": {...}|None, "conversation_id": "..."}``
    - ``{"kind": "error", "message": "...", "status_code": int}``
    - ``{"kind": "ignore"}``
    """
    text = (line or "").strip()
    if not text:
        return {"kind": "ignore"}
    try:
        ev = json.loads(text)
    except json.JSONDecodeError:
        return {"kind": "ignore"}
    if not isinstance(ev, dict):
        return {"kind": "ignore"}

    etype = str(ev.get("type") or ev.get("event") or "").strip().lower()
    status = str(ev.get("status") or "").strip().upper()
    conv_id = str(ev.get("conversation_id") or "").strip()

    if etype in ("error", "failed") or status in ("ERROR", "FAILED"):
        msg = str(ev.get("error") or ev.get("message") or ev.get("response") or "agy stream error")[:240]
        code, _kind = cli._classify_cli_error(msg)
        return {"kind": "error", "message": msg, "status_code": code}

    # 最终结果事件（常见形状：{status: "SUCCESS", response: "...", usage: {...}} 或 type="result"）
    if etype == "result" or ("response" in ev and "usage" in ev):
        resp_text = ev.get("response") or ev.get("result") or ev.get("text") or ""
        return {
            "kind": "result",
            "text": str(resp_text) if resp_text is not None else "",
            "usage": _normalize_usage(ev.get("usage")),
            "conversation_id": conv_id,
        }

    # 增量文本事件（兼容 delta / content_block_delta / assistant chunk）
    delta = ev.get("delta")
    if isinstance(delta, str) and delta:
        out: dict[str, Any] = {"kind": "delta", "text": delta}
        if conv_id:
            out["conversation_id"] = conv_id
        return out
    if isinstance(delta, dict):
        dt = delta.get("text") or delta.get("content")
        if isinstance(dt, str) and dt:
            out = {"kind": "delta", "text": dt}
            if conv_id:
                out["conversation_id"] = conv_id
            return out
    if etype in ("text", "chunk", "message", "assistant"):
        val = ev.get("text") or ev.get("content")
        if isinstance(val, str) and val:
            out = {"kind": "delta", "text": val}
            if conv_id:
                out["conversation_id"] = conv_id
            return out
        if isinstance(ev.get("message"), dict):
            val = _content_to_text(ev["message"].get("content"))
            if val:
                out = {"kind": "delta", "text": val}
                if conv_id:
                    out["conversation_id"] = conv_id
                return out
    if conv_id:
        return {"kind": "ignore", "conversation_id": conv_id}
    return {"kind": "ignore"}


async def _terminate_proc(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        proc.terminate()
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
            await asyncio.wait_for(proc.wait(), timeout=1.0)
        except Exception:  # noqa: BLE001
            pass


class AgySafeProvider(BaseProvider):
    """官方未修改 ``agy`` CLI 多 profile 隔离 provider。"""

    id = PROVIDER_ID
    name = DISPLAY_NAME

    def __init__(self) -> None:
        self._models: list[dict[str, Any]] = profiles.load_models_cache() or [dict(m) for m in FALLBACK_MODELS]

    def models(self) -> Sequence[dict[str, Any]]:
        return [dict(m) for m in self._models]

    def refresh_models(self, account_id: str | None = None) -> list[dict[str, Any]]:
        target = account_id
        if not target:
            usable = [p for p in profiles.list_accounts() if p.last_login_ok is True]
            if not usable:
                all_accts = profiles.list_accounts()
                if not all_accts:
                    raise cli.AgyCliError("尚无 agy-safe profile，请先在管理页添加账号并登录", status_code=401, kind="login_required")
                target = all_accts[0].id
            else:
                target = usable[0].id
        fetched = cli.fetch_models(target)
        self._models = fetched
        profiles.save_models_cache(fetched)
        return [dict(m) for m in fetched]

    def _candidate_accounts(self) -> list[profiles.AgySafeProfile]:
        state = _lb_state()
        all_accts = profiles.list_accounts()
        # 跳过已明确失效（last_login_ok is False）及用户在管理页手动下线的账号
        out = [
            p for p in all_accts
            if p.last_login_ok is not False
            and not lb_mod.is_account_disabled(state, self.id, p.id)
        ]
        return out

    def ensure_auth(self) -> None:
        if not cli.resolve_agy_bin():
            raise HTTPException(
                status_code=503,
                detail={"error": {"message": "未找到官方 agy CLI（请安装 agy 或设置 AGY_SAFE_BIN）", "type": "missing_binary"}},
            )
        if not self._candidate_accounts():
            raise HTTPException(
                status_code=401,
                detail={"error": {
                    "message": "agy-safe 尚无可用账号，请在管理页「账号/额度 → AGY Safe」添加并登录",
                    "type": "login_required",
                }},
            )

    def health(self) -> dict[str, Any]:
        accts = profiles.list_accounts()
        usable = sum(1 for p in accts if p.last_login_ok is True)
        binary = cli.resolve_agy_bin()
        return {
            "id": self.id,
            "name": self.name,
            "authenticated": bool(binary and usable > 0),
            "agy_bin": binary or "",
            "accounts_total": len(accts),
            "accounts_usable": usable,
        }

    def quota_epoch(self) -> str:
        """账号集合指纹（不含顺位，避免 ▲▼ 顺位调整让额度整表掉冷）。"""
        ids = sorted(p.id for p in profiles.list_accounts())
        return ",".join(ids)

    def quota(self) -> dict[str, Any] | None:
        """查询全部 profile 的官方额度（由 BenefitsManager 按 QUOTA_TTL_S=1800s 缓存与退避）。"""
        accts = profiles.list_accounts()
        if not accts:
            return {"items": [], "level": None, "summary": {"accounts": 0, "usable": 0}}
        items: list[dict[str, Any]] = []
        failed_labels: list[str] = []
        min_remaining: float | None = None
        usable = 0
        for idx, prof in enumerate(accts, 1):
            prefix = f"AGY-Safe #{idx}"
            # 尚在等待首次 OAuth 授权的 profile（last_login_ok is None）跳过
            # usage 探测，避免后台轮询白打上游并缓存误导性的「Please sign in」。
            if prof.last_login_ok is None:
                continue
            try:
                usage = cli.fetch_usage(prof.id)
                usable += 1
                buckets = usage.get("buckets") or []
                if not buckets:
                    items.append({
                        "label": f"{prefix} · 额度",
                        "used": None,
                        "total": 100,
                        "remaining": None,
                        "percent": None,
                        "reset_ts": None,
                        "expire_ts": None,
                        "unit": "%",
                    })
                for b in buckets:
                    rem_pct = b.get("remaining_pct")
                    used_pct = b.get("used_pct")
                    if rem_pct is not None:
                        min_remaining = rem_pct if min_remaining is None else min(min_remaining, rem_pct)
                    win = b.get("window") or ""
                    gname = b.get("group") or "Default"
                    # benefits_quota.js 已为 window="weekly" 前置「周额度」标签，
                    # label 中不再重复写「· 周额度」。
                    if win == "weekly":
                        item_label = f"{prefix} · {gname}"
                    else:
                        bname = "5小时" if win == "5h" else (b.get("name") or win)
                        item_label = f"{prefix} · {gname} · {bname}" if bname else f"{prefix} · {gname}"
                    items.append({
                        "label": item_label,
                        "used": used_pct,
                        "total": 100,
                        "remaining": rem_pct,
                        "percent": used_pct,
                        "remaining_pct": rem_pct,
                        "window": win or None,
                        "reset_ts": _iso_to_ts(b.get("reset_time")),
                        "expire_ts": None,
                        "unit": "%",
                        "group": gname,
                    })
            except cli.AgyCliError as exc:
                failed_labels.append(f"#{idx}")
                items.append({
                    "label": f"{prefix} · 额度查询失败",
                    "used": None,
                    "total": None,
                    "remaining": None,
                    "percent": None,
                    "reset_ts": None,
                    "expire_ts": None,
                    "query_failed": True,
                    "error": str(exc)[:180],
                    "status_code": exc.status_code,
                })
        return {
            "items": items,
            "level": f"{int(round(min_remaining))}%" if min_remaining is not None else None,
            "failed_accounts": failed_labels,
            "summary": {
                "accounts": len(accts),
                "usable": usable,
                "min_remaining_pct": min_remaining,
            },
        }

    def _select_account(self, model: str) -> profiles.AgySafeProfile:
        candidates = self._candidate_accounts()
        candidates = test_account.filter_candidates(candidates)
        if not candidates:
            raise HTTPException(
                status_code=401,
                detail={"error": {
                    "message": "agy-safe 无可用账号（未登录、已下线或指定的测试账号不可用）",
                    "type": "login_required",
                }},
            )
        state = _lb_state()
        ordered = lb_mod.reorder(state, self.id, candidates, model=model)
        chosen = ordered[0]
        test_account.note_account(chosen.id)
        try:
            meta = ACCOUNT_META.get()
            if isinstance(meta, dict):
                meta["provider"] = self.id
                meta["account"] = chosen.id
                meta["model"] = model
        except Exception:  # noqa: BLE001
            pass
        return chosen

    def _build_chat_cmd(self, model: str, prompt: str, body: dict[str, Any]) -> list[str]:
        args = [
            "-p", prompt,
            "--output-format", "stream-json",
            "--disable-slash-commands",
            "--model", model,
        ]
        effort = str(body.get("reasoning_effort") or body.get("effort") or "").strip().lower()
        if effort in VALID_EFFORTS:
            args.extend(["--effort", effort])
        # 安全默认：绝不传 --dangerously-skip-permissions
        return cli.build_cmd(args)

    async def forward(
        self,
        body: dict[str, Any],
        protocol: str,
        original: dict[str, Any] | None = None,
    ) -> StreamingResponse | JSONResponse:
        self.ensure_auth()
        raw_model = str(body.get("model") or "").strip()
        model = raw_model.removeprefix(f"{self.id}/")
        if not model:
            model = self._models[0]["id"] if self._models else "gemini-4-neon-medium"
        messages = body.get("messages") or []
        prompt = _messages_to_prompt(messages)
        if not prompt.strip():
            raise HTTPException(
                status_code=400,
                detail={"error": {"message": "请求消息为空", "type": "invalid_request_error"}},
            )
        chosen = self._select_account(model)
        stream = bool(body.get("stream", False))
        timeout_s = float(os.environ.get("AGY_SAFE_TIMEOUT_S", "300"))
        cmd = self._build_chat_cmd(model, prompt, body)
        pdir, wdir = profiles.ensure_profile_dirs(chosen.id)
        env = cli.build_isolated_env(pdir)

        if stream:
            return StreamingResponse(
                self._stream_chat(cmd, wdir, env, model, chosen.id, timeout_s, profile_dir=pdir),
                media_type="text/event-stream",
            )
        return await self._collect_chat(cmd, wdir, env, model, chosen.id, timeout_s, profile_dir=pdir)

    async def _collect_chat(
        self,
        cmd: list[str],
        cwd: Any,
        env: dict[str, str],
        model: str,
        account_id: str,
        timeout_s: float,
        *,
        profile_dir: pathlib.Path | None = None,
    ) -> JSONResponse:
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(cwd),
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=503, detail={"error": {"message": f"agy 不存在: {cmd[0]}"}}) from exc

        chunks: list[str] = []
        result_text = ""
        usage: dict[str, int] | None = None
        conv_id = ""
        err_msg = ""
        err_code = 502
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except asyncio.TimeoutError as exc:
            await _terminate_proc(proc)
            raise HTTPException(status_code=504, detail={"error": {"message": f"agy 执行超时（{int(timeout_s)}s）"}}) from exc
        except asyncio.CancelledError:
            await _terminate_proc(proc)
            raise

        for line in (stdout_b or b"").decode("utf-8", errors="replace").splitlines():
            parsed = parse_stream_json_event(line)
            if parsed.get("conversation_id"):
                conv_id = str(parsed["conversation_id"])
            if parsed["kind"] == "delta":
                chunks.append(parsed["text"])
            elif parsed["kind"] == "result":
                result_text = parsed["text"]
                if parsed["usage"]:
                    usage = parsed["usage"]
            elif parsed["kind"] == "error":
                err_msg = parsed["message"]
                err_code = parsed["status_code"]

        if err_msg:
            if err_code == 401:
                profiles.update_account(account_id, last_login_ok=False, last_error=err_msg)
            raise HTTPException(status_code=err_code, detail={"error": {"message": err_msg}})

        if proc.returncode != 0 and not chunks and not result_text:
            raw_err = (stderr_b or b"").decode("utf-8", errors="replace").strip() or f"agy 退出码 {proc.returncode}"
            code, kind = cli._classify_cli_error(raw_err, proc.returncode)
            if kind == "login_required":
                profiles.update_account(account_id, last_login_ok=False, last_error=raw_err[:200])
            raise HTTPException(status_code=code, detail={"error": {"message": raw_err[:240], "type": kind}})

        content = "".join(chunks) if chunks else result_text
        if not _usage_is_nonzero(usage) and conv_id:
            fallback_usage = read_transcript_usage(profile_dir or (pathlib.Path(cwd).parent if cwd else None), conv_id)
            if fallback_usage:
                usage = fallback_usage
        if usage:
            try:
                meta = ACCOUNT_META.get()
                if isinstance(meta, dict):
                    meta["usage"] = usage
            except Exception:  # noqa: BLE001
                pass
        payload: dict[str, Any] = {
            "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }],
        }
        if usage:
            payload["usage"] = usage
        return JSONResponse(payload)

    async def _stream_chat(
        self,
        cmd: list[str],
        cwd: Any,
        env: dict[str, str],
        model: str,
        account_id: str,
        timeout_s: float,
        *,
        profile_dir: pathlib.Path | None = None,
    ) -> AsyncIterator[bytes]:
        cid = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        created = int(time.time())
        proc: asyncio.subprocess.Process | None = None
        emitted_any = False
        usage: dict[str, int] | None = None
        conv_id = ""
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(cwd),
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            deadline = time.monotonic() + timeout_s
            assert proc.stdout is not None
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
                if not raw_line:
                    break
                parsed = parse_stream_json_event(raw_line.decode("utf-8", errors="replace"))
                if parsed.get("conversation_id"):
                    conv_id = str(parsed["conversation_id"])
                if parsed["kind"] == "delta":
                    emitted_any = True
                    chunk = {
                        "id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                        "choices": [{"index": 0, "delta": {"content": parsed["text"]}, "finish_reason": None}],
                    }
                    yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8")
                elif parsed["kind"] == "result":
                    if parsed["usage"]:
                        usage = parsed["usage"]
                    if not emitted_any and parsed["text"]:
                        emitted_any = True
                        chunk = {
                            "id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                            "choices": [{"index": 0, "delta": {"content": parsed["text"]}, "finish_reason": None}],
                        }
                        yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8")
                elif parsed["kind"] == "error":
                    if parsed["status_code"] == 401:
                        profiles.update_account(account_id, last_login_ok=False, last_error=parsed["message"])
                    err_obj = {"error": {"message": parsed["message"], "type": "cli_error"}}
                    yield f"data: {json.dumps(err_obj, ensure_ascii=False)}\n\n".encode("utf-8")
                    yield b"data: [DONE]\n\n"
                    return
            await proc.wait()
            if proc.returncode != 0 and not emitted_any:
                stderr_raw = (await proc.stderr.read()).decode("utf-8", errors="replace").strip() if proc.stderr else ""
                code, kind = cli._classify_cli_error(stderr_raw, proc.returncode)
                if kind == "login_required":
                    profiles.update_account(account_id, last_login_ok=False, last_error=stderr_raw[:200])
                err_obj = {"error": {"message": stderr_raw[:240] or f"agy exit {proc.returncode}", "type": kind, "code": code}}
                yield f"data: {json.dumps(err_obj, ensure_ascii=False)}\n\n".encode("utf-8")
                yield b"data: [DONE]\n\n"
                return
            if not _usage_is_nonzero(usage) and conv_id:
                fallback_usage = read_transcript_usage(profile_dir or (pathlib.Path(cwd).parent if cwd else None), conv_id)
                if fallback_usage:
                    usage = fallback_usage
            end_chunk: dict[str, Any] = {
                "id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
            if usage:
                end_chunk["usage"] = usage
                try:
                    meta = ACCOUNT_META.get()
                    if isinstance(meta, dict):
                        meta["usage"] = usage
                except Exception:  # noqa: BLE001
                    pass
            yield f"data: {json.dumps(end_chunk, ensure_ascii=False)}\n\n".encode("utf-8")
            yield b"data: [DONE]\n\n"
        except asyncio.TimeoutError:
            err_obj = {"error": {"message": f"agy 执行超时（{int(timeout_s)}s）", "type": "timeout"}}
            yield f"data: {json.dumps(err_obj, ensure_ascii=False)}\n\n".encode("utf-8")
            yield b"data: [DONE]\n\n"
        except FileNotFoundError:
            err_obj = {"error": {"message": f"agy 不存在: {cmd[0]}", "type": "missing_binary"}}
            yield f"data: {json.dumps(err_obj, ensure_ascii=False)}\n\n".encode("utf-8")
            yield b"data: [DONE]\n\n"
        finally:
            if proc is not None:
                await _terminate_proc(proc)
