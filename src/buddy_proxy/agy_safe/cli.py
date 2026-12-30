"""官方未修改 ``agy`` CLI 的隔离调用封装。

本机实测（agy 1.6.5）：
- ``--no-server`` 是**顶层全局 flag**，必须放在子命令（``login`` / ``usage`` /
  ``models`` / ``-p``）之前；放在 ``agy usage --no-server --json`` 会报 exit 2。
- 隔离三件套环境变量缺一不可：
  - ``HOME=<profile_dir>``
  - ``AGY_CLI_FORCE_FILE_TOKEN_STORAGE=true``（绕开全局 macOS Keychain）
  - ``AGY_CLI_DISABLE_AUTO_UPDATE=true``（避免多 profile 并发自更新二进制冲突）
"""

from __future__ import annotations

import logging
import json
import os
import pathlib
import re
import select
import shlex
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any

from buddy_proxy.core import net

from . import profiles

log = logging.getLogger(__name__)

LOGIN_SESSION_TTL_S = 300.0
_URL_RE = re.compile(r"https://accounts\.google\.com/[^\s]+")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_MODEL_LINE_RE = re.compile(r"^([a-zA-Z0-9][a-zA-Z0-9._-]*)\s{2,}(.+?)\s*$")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


class AgyCliError(RuntimeError):
    def __init__(self, message: str, *, status_code: int = 502, kind: str = "cli_error"):
        super().__init__(message)
        self.status_code = status_code
        self.kind = kind


def resolve_agy_bin() -> str | None:
    """解析 ``agy`` 可执行文件路径：``AGY_SAFE_BIN`` > ``PATH`` > ``~/.local/bin/agy``。"""
    env_bin = os.environ.get("AGY_SAFE_BIN", "").strip()
    if env_bin:
        return env_bin
    found = shutil.which("agy")
    if found:
        return found
    local_bin = pathlib.Path.home() / ".local" / "bin" / "agy"
    if local_bin.exists():
        return str(local_bin)
    return None


def require_agy_bin() -> str:
    binary = resolve_agy_bin()
    if not binary:
        raise AgyCliError(
            "未找到官方 agy CLI（请安装 agy 或设置 AGY_SAFE_BIN 环境变量）",
            status_code=503,
            kind="missing_binary",
        )
    return binary


def configured_proxy() -> str:
    try:
        val = str(net.provider_proxy("agy-safe") or "").strip()
    except Exception:  # noqa: BLE001
        return ""
    # net.provider_proxy 可能返回哨兵值 "env"/"auto"/"direct"；只有真实 URL
    # （含 scheme://）才允许覆盖 HTTP_PROXY/HTTPS_PROXY/ALL_PROXY。
    if val in ("env", "auto", "direct"):
        return ""
    return val if "://" in val else ""


def build_isolated_env(profile_dir: pathlib.Path, *, proxy: str | None = None) -> dict[str, str]:
    """构造完全隔离的 ``agy`` 子进程环境变量。"""
    env = dict(os.environ)
    env["HOME"] = str(profile_dir)
    env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "true"
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    eff_proxy = (proxy if proxy is not None else configured_proxy()).strip()
    if eff_proxy:
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            env[key] = eff_proxy
    return env


def build_cmd(args: list[str], *, agy_bin: str | None = None) -> list[str]:
    """把 ``--no-server`` 固定放在子命令之前（agy 1.6.5 实测约束）。"""
    binary = agy_bin or require_agy_bin()
    return [binary, "--no-server", *args]


def _classify_cli_error(text: str, returncode: int | None = None) -> tuple[int, str]:
    low = (text or "").lower()
    if any(k in low for k in ("not signed in", "please sign in", "run 'agy login'", "unauthenticated", "invalid_grant")):
        return 401, "login_required"
    if any(k in low for k in ("429", "rate limit", "quota exceeded", "quota exhausted", "resource_exhausted", "too many requests")):
        return 429, "rate_limited"
    if any(k in low for k in ("timeout", "timed out", "deadline exceeded")):
        return 504, "timeout"
    return 502, "cli_error"


def _run_profile_cmd(
    account_id: str,
    args: list[str],
    *,
    timeout: float = 25.0,
) -> subprocess.CompletedProcess[str]:
    pdir, wdir = profiles.ensure_profile_dirs(account_id)
    cmd = build_cmd(args)
    env = build_isolated_env(pdir)
    try:
        return subprocess.run(
            cmd,
            cwd=str(wdir),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except FileNotFoundError as exc:
        raise AgyCliError(
            f"无法执行 agy CLI（{cmd[0]} 不存在）",
            status_code=503,
            kind="missing_binary",
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise AgyCliError(
            f"agy 命令超时（{int(timeout)}s）",
            status_code=504,
            kind="timeout",
        ) from exc


def _extract_email(text: str) -> str:
    m = _EMAIL_RE.search(text or "")
    return m.group(0) if m else ""


def check_login_status(account_id: str, *, timeout: float = 15.0, mark_failed: bool = True) -> dict[str, Any]:
    """执行 ``agy --no-server login --status`` 并回写本地状态。"""
    proc = _run_profile_cmd(account_id, ["login", "--status"], timeout=timeout)
    out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    signed_in = proc.returncode == 0
    email = _extract_email(out) if signed_in else ""
    existing = profiles.get_account(account_id)
    fields: dict[str, Any] = {
        "last_status_at": time.time(),
        "last_error": "" if signed_in else (out[:200] or "未登录"),
    }
    if signed_in:
        fields["last_login_ok"] = True
    elif mark_failed or (existing is not None and existing.last_login_ok is not None):
        fields["last_login_ok"] = False
    if email:
        fields["email"] = email
    profiles.update_account(account_id, **fields)
    return {
        "ok": signed_in,
        "signed_in": signed_in,
        "email": email,
        "message": out[:300] if out else ("已登录" if signed_in else "未登录"),
    }


def parse_usage_json(raw: str) -> dict[str, Any]:
    """解析 ``agy --no-server usage --json`` 的真实输出结构，缺失字段容错。"""
    text = (raw or "").strip()
    if not text:
        raise AgyCliError("agy usage 返回空输出", status_code=502, kind="parse_error")
    data: dict[str, Any] | None = None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            data = parsed
    except json.JSONDecodeError:
        # 容错：个别版本可能在 JSON 前后夹杂提示行
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            try:
                parsed = json.loads(text[start:end + 1])
                if isinstance(parsed, dict):
                    data = parsed
            except json.JSONDecodeError:
                pass
    if data is None:
        raise AgyCliError(f"无法解析 agy usage JSON: {text[:160]}", status_code=502, kind="parse_error")

    status = str(data.get("status") or "").upper()
    if status and status not in ("SUCCESS", "OK"):
        err_msg = str(data.get("error") or data.get("response") or status)[:240]
        code, kind = _classify_cli_error(err_msg)
        raise AgyCliError(err_msg, status_code=code, kind=kind)

    cmd_data = ((data.get("command") or {}).get("data") or {}) if isinstance(data.get("command"), dict) else {}
    groups_raw = cmd_data.get("groups") if isinstance(cmd_data, dict) else None
    groups: list[dict[str, Any]] = []
    buckets: list[dict[str, Any]] = []
    if isinstance(groups_raw, list):
        for g in groups_raw:
            if not isinstance(g, dict):
                continue
            gname = str(g.get("name") or "").strip() or "Default"
            gbuckets: list[dict[str, Any]] = []
            for b in g.get("buckets") or []:
                if not isinstance(b, dict):
                    continue
                frac = b.get("remaining_fraction")
                try:
                    remaining_frac = max(0.0, min(1.0, float(frac))) if frac is not None else None
                except (TypeError, ValueError):
                    remaining_frac = None
                entry = {
                    "id": str(b.get("id") or "").strip(),
                    "group": gname,
                    "name": str(b.get("name") or "").strip(),
                    "window": str(b.get("window") or "").strip(),
                    "remaining_fraction": remaining_frac,
                    "remaining_pct": round(remaining_frac * 100, 1) if remaining_frac is not None else None,
                    "used_pct": round((1.0 - remaining_frac) * 100, 1) if remaining_frac is not None else None,
                    "reset_time": str(b.get("reset_time") or "").strip() or None,
                    "description": str(b.get("description") or "").strip(),
                }
                gbuckets.append(entry)
                buckets.append(entry)
            groups.append({
                "name": gname,
                "description": str(g.get("description") or "").strip(),
                "buckets": gbuckets,
            })

    # 兜底：若 command.data.groups 缺失，解析 TSV response 文本
    if not buckets and isinstance(data.get("response"), str):
        for line in data["response"].splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            gname, bname, pct_raw = parts[0].strip(), parts[1].strip(), parts[2].strip()
            reset_time = parts[3].strip() if len(parts) >= 4 and parts[3].strip() else None
            pct_val: float | None = None
            m = re.search(r"(\d+(?:\.\d+)?)\s*%", pct_raw)
            if m:
                pct_val = max(0.0, min(100.0, float(m.group(1))))
            window = "5h" if "five" in bname.lower() or "5" in bname.lower() else ("weekly" if "week" in bname.lower() else "")
            entry = {
                "id": "",
                "group": gname or "Default",
                "name": bname,
                "window": window,
                "remaining_fraction": (pct_val / 100.0) if pct_val is not None else None,
                "remaining_pct": round(pct_val, 1) if pct_val is not None else None,
                "used_pct": round(100.0 - pct_val, 1) if pct_val is not None else None,
                "reset_time": reset_time,
                "description": "",
            }
            buckets.append(entry)

    pcts = [b["remaining_pct"] for b in buckets if b.get("remaining_pct") is not None]
    min_remaining = min(pcts) if pcts else None
    tier = ""
    email = ""
    for src in (cmd_data, data):
        if isinstance(src, dict):
            tier = tier or str(src.get("tier") or src.get("plan") or "").strip()
            email = email or str(src.get("email") or "").strip()

    return {
        "groups": groups,
        "buckets": buckets,
        "min_remaining_pct": min_remaining,
        "tier": tier,
        "email": email,
        "description": str(cmd_data.get("description") or "").strip() if isinstance(cmd_data, dict) else "",
    }


def _read_jsonrpc_response(
    proc: subprocess.Popen[str],
    target_id: int,
    deadline: float,
) -> dict[str, Any] | None:
    """从 ACP stdio 子进程读取指定 ``id`` 的 JSON-RPC 响应，超时返回 ``None``。"""
    if proc.stdout is None:
        return None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            ready, _, _ = select.select([proc.stdout], [], [], remaining)
        except (OSError, ValueError, TypeError):
            ready = [proc.stdout]
        if not ready:
            return None
        line = proc.stdout.readline()
        if not line:
            return None
        text = line.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("id") == target_id:
            return obj


def _terminate_proc(proc: subprocess.Popen[str]) -> None:
    if proc.stdin is not None:
        try:
            proc.stdin.close()
        except OSError:
            pass
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=3)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
            proc.wait(timeout=2)
        except Exception:  # noqa: BLE001
            pass


def extract_acp_tier(session_result: dict[str, Any] | None) -> tuple[str, str]:
    """从 ACP ``session/new`` 响应的 ``result._meta.antigravity.tier`` 提取 ``(name, id)``。"""
    if not isinstance(session_result, dict):
        return "", ""
    result = session_result.get("result") if isinstance(session_result.get("result"), dict) else session_result
    meta = result.get("_meta") if isinstance(result, dict) else None
    ag_meta = meta.get("antigravity") if isinstance(meta, dict) else None
    raw_tier = ag_meta.get("tier") if isinstance(ag_meta, dict) else None
    if isinstance(raw_tier, dict):
        name = str(raw_tier.get("name") or "").strip()[:64]
        tid = str(raw_tier.get("id") or "").strip()[:64]
        return name or tid, tid
    if isinstance(raw_tier, str):
        val = raw_tier.strip()[:64]
        return val, ""
    return "", ""


def fetch_tier_via_acp(account_id: str, *, timeout: float = 15.0) -> dict[str, str]:
    """通过官方 ``agy --no-server acp`` 的 ``initialize`` → ``session/new`` 读取套餐。

    只做元数据握手，**绝不**发送 ``session/prompt``，不消耗对话额度；
    若旧版 ``agy`` 未声明 ``_meta.antigravity.tier`` 能力，直接安全返回空值。
    """
    pdir, wdir = profiles.ensure_profile_dirs(account_id)
    cmd = build_cmd(["acp"])
    env = build_isolated_env(pdir)
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(wdir),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
    except (FileNotFoundError, OSError):
        return {"tier": "", "tier_id": ""}

    deadline = time.monotonic() + max(1.0, float(timeout))
    try:
        if proc.stdin is None:
            return {"tier": "", "tier_id": ""}
        proc.stdin.write(json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "buddy-proxy", "version": "0.1.0"},
            },
        }) + "\n")
        proc.stdin.flush()
        init_resp = _read_jsonrpc_response(proc, 1, deadline)
        caps = ((init_resp or {}).get("result") or {}).get("agentCapabilities") if isinstance(init_resp, dict) else None
        ag_caps = ((caps or {}).get("_meta") or {}).get("antigravity") if isinstance(caps, dict) else None
        if not isinstance(ag_caps, dict) or not ag_caps.get("tier"):
            return {"tier": "", "tier_id": ""}

        proc.stdin.write(json.dumps({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/new",
            "params": {"cwd": str(wdir), "mcpServers": []},
        }) + "\n")
        proc.stdin.flush()
        sess_resp = _read_jsonrpc_response(proc, 2, deadline)
        name, tid = extract_acp_tier(sess_resp)
        sid = ((sess_resp or {}).get("result") or {}).get("sessionId") if isinstance(sess_resp, dict) else None
        if sid:
            try:
                proc.stdin.write(json.dumps({
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "session/close",
                    "params": {"sessionId": sid},
                }) + "\n")
                proc.stdin.flush()
                _read_jsonrpc_response(proc, 3, min(deadline, time.monotonic() + 2.0))
            except OSError:
                pass
        return {"tier": name, "tier_id": tid}
    except OSError:
        return {"tier": "", "tier_id": ""}
    finally:
        _terminate_proc(proc)


def fetch_usage(account_id: str, *, timeout: float = 25.0) -> dict[str, Any]:
    """执行 ``agy --no-server usage --json`` 并解析额度，顺带刷新登录状态与套餐。"""
    proc = _run_profile_cmd(account_id, ["usage", "--json"], timeout=timeout)
    combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    if proc.returncode != 0:
        code, kind = _classify_cli_error(combined, proc.returncode)
        msg = combined[:240] or f"agy usage exit {proc.returncode}"
        fields: dict[str, Any] = {
            "last_status_at": time.time(),
            "last_error": msg,
        }
        if kind == "login_required":
            fields["last_login_ok"] = False
        profiles.update_account(account_id, **fields)
        raise AgyCliError(msg, status_code=code, kind=kind)
    usage = parse_usage_json(proc.stdout or "")
    fields = {
        "last_login_ok": True,
        "last_status_at": time.time(),
        "last_error": "",
    }
    if usage.get("email"):
        fields["email"] = usage["email"]
    profiles.update_account(account_id, **fields)
    existing = profiles.get_account(account_id)
    if not (existing and existing.tier_manual):
        tier_name = str(usage.get("tier") or "").strip()
        tier_id = ""
        if not tier_name:
            try:
                acp_tier = fetch_tier_via_acp(account_id, timeout=min(15.0, float(timeout)))
                tier_name = acp_tier.get("tier") or ""
                tier_id = acp_tier.get("tier_id") or ""
            except Exception as exc:  # noqa: BLE001 - 套餐探测失败不影响额度结果
                log.debug("agy-safe ACP tier probe skipped for %s: %s", account_id, exc)
        if tier_name or tier_id:
            profiles.update_tier(account_id, tier_name, tier_id=tier_id, manual=False)
            usage["tier"] = tier_name
            usage["tier_id"] = tier_id
    return usage


def parse_models_output(raw: str) -> list[dict[str, Any]]:
    """解析 ``agy --no-server models`` 文本输出（剔除 spinner 控制符）。"""
    clean = _ANSI_RE.sub("", raw or "")
    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for chunk in re.split(r"[\r\n]+", clean):
        line = chunk.strip()
        if not line or "Fetching available models" in line:
            continue
        m = _MODEL_LINE_RE.match(line)
        if not m:
            continue
        mid, name = m.group(1).strip(), m.group(2).strip()
        if mid in seen:
            continue
        seen.add(mid)
        models.append({
            "id": mid,
            "object": "model",
            "owned_by": "agy-safe",
            "name": name,
        })
    return models


def fetch_models(account_id: str, *, timeout: float = 25.0) -> list[dict[str, Any]]:
    proc = _run_profile_cmd(account_id, ["models"], timeout=timeout)
    if proc.returncode != 0:
        combined = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
        code, kind = _classify_cli_error(combined, proc.returncode)
        raise AgyCliError(combined[:240] or f"agy models exit {proc.returncode}", status_code=code, kind=kind)
    models = parse_models_output(proc.stdout or "")
    if not models:
        raise AgyCliError("agy models 未返回任何模型条目", status_code=502, kind="parse_error")
    return models


def manual_login_command(account_id: str) -> str:
    """返回可在用户终端手动执行的安全隔离登录命令（fallback 指引）。"""
    pdir = profiles.profile_dir(account_id)
    binary = resolve_agy_bin() or "agy"
    return (
        f"HOME={shlex.quote(str(pdir))} "
        "AGY_CLI_FORCE_FILE_TOKEN_STORAGE=true "
        "AGY_CLI_DISABLE_AUTO_UPDATE=true "
        f"{shlex.quote(binary)} --no-server login --no-browser"
    )


@dataclass
class _PendingLogin:
    session_id: str
    account_id: str
    proc: subprocess.Popen[str]
    auth_url: str
    created_at: float
    expires_at: float


class LoginManager:
    """管理 ``agy --no-server login --no-browser`` 交互子进程。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, _PendingLogin] = {}

    def _terminate(self, proc: subprocess.Popen[str]) -> None:
        if proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass

    def cleanup_expired(self) -> None:
        now = time.time()
        expired: list[_PendingLogin] = []
        with self._lock:
            for sid, sess in list(self._sessions.items()):
                if now >= sess.expires_at or sess.proc.poll() is not None:
                    expired.append(self._sessions.pop(sid))
        for sess in expired:
            self._terminate(sess.proc)

    def start(
        self,
        account_id: str | None = None,
        *,
        alias: str = "",
        url_timeout: float = 12.0,
    ) -> dict[str, Any]:
        self.cleanup_expired()
        if account_id:
            prof = profiles.get_account(account_id)
            if prof is None:
                raise AgyCliError(f"账号不存在: {account_id}", status_code=404, kind="not_found")
            aid = prof.id
            created_new = False
        else:
            prof = profiles.create_account(alias=alias)
            aid = prof.id
            created_new = True

        pdir, wdir = profiles.ensure_profile_dirs(aid)
        try:
            cmd = build_cmd(["login", "--no-browser"])
            env = build_isolated_env(pdir)
            proc = subprocess.Popen(
                cmd,
                cwd=str(wdir),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
        except FileNotFoundError as exc:
            if created_new:
                profiles.delete_account(aid)
            raise AgyCliError(
                "无法执行 agy CLI（请安装 agy 或设置 AGY_SAFE_BIN 环境变量）",
                status_code=503,
                kind="missing_binary",
            ) from exc
        except AgyCliError:
            if created_new:
                profiles.delete_account(aid)
            raise

        lines: list[str] = []
        auth_url = ""
        url_ready = threading.Event()

        def _reader() -> None:
            nonlocal auth_url
            if proc.stdout is None:
                url_ready.set()
                return
            for line in iter(proc.stdout.readline, ""):
                lines.append(line)
                if not auth_url:
                    m = _URL_RE.search(line)
                    if m:
                        auth_url = m.group(0).strip()
                        url_ready.set()
                if "Paste the authorization code" in line:
                    break
            url_ready.set()

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        url_ready.wait(timeout=url_timeout)

        if not auth_url:
            self._terminate(proc)
            if created_new:
                profiles.delete_account(aid)
            output = "".join(lines).strip()[:240]
            raise AgyCliError(
                f"未能获取授权 URL: {output or '超时未输出授权链接'}",
                status_code=502,
                kind="login_url_failed",
            )

        sid = uuid.uuid4().hex[:16]
        now = time.time()
        with self._lock:
            self._sessions[sid] = _PendingLogin(
                session_id=sid,
                account_id=aid,
                proc=proc,
                auth_url=auth_url,
                created_at=now,
                expires_at=now + LOGIN_SESSION_TTL_S,
            )

        return {
            "ok": True,
            "session_id": sid,
            "account_id": aid,
            "auth_url": auth_url,
            "expires_in": int(LOGIN_SESSION_TTL_S),
            "fallback_cmd": manual_login_command(aid),
        }

    def submit_code(self, session_id: str, code: str, *, timeout: float = 30.0) -> dict[str, Any]:
        sid = str(session_id or "").strip()
        # 剥除粘贴时可能夹带的换行/回车，避免只写入前半段
        auth_code = re.sub(r"[\r\n]+", "", str(code or "")).strip()
        if not sid or not auth_code:
            raise AgyCliError("缺少 session_id 或 authorization code", status_code=400, kind="bad_request")
        with self._lock:
            sess = self._sessions.pop(sid, None)
        if sess is None:
            raise AgyCliError("登录会话不存在或已过期，请重新发起登录", status_code=404, kind="session_expired")
        if time.time() >= sess.expires_at:
            self._terminate(sess.proc)
            raise AgyCliError("登录会话已超时，请重新发起登录", status_code=408, kind="session_expired")

        try:
            if sess.proc.stdin is None:
                raise AgyCliError("登录进程 stdin 不可写", status_code=500, kind="cli_error")
            sess.proc.stdin.write(auth_code + "\n")
            sess.proc.stdin.flush()
            sess.proc.stdin.close()
        except OSError as exc:
            self._terminate(sess.proc)
            raise AgyCliError(f"写入授权码失败: {exc}", status_code=502, kind="cli_error") from exc

        try:
            rest = sess.proc.stdout.read() if sess.proc.stdout is not None else ""
            rc = sess.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            self._terminate(sess.proc)
            raise AgyCliError("等待登录确认超时", status_code=504, kind="timeout") from exc

        if rc != 0:
            msg = (rest or "").strip()[:240] or f"agy login 退出码 {rc}"
            profiles.update_account(
                sess.account_id,
                last_login_ok=False,
                last_status_at=time.time(),
                last_error=msg,
            )
            raise AgyCliError(msg, status_code=401, kind="login_failed")

        email = _extract_email(rest or "")
        # 二次核实登录态确实已落盘：避免 agy login 退出码为 0 但未写出凭据文件时，
        # 误标 last_login_ok=True，随后被 quota() 立即覆盖成「Please sign in」。
        verified = check_login_status(sess.account_id, mark_failed=False)
        if not verified.get("signed_in"):
            detail = (rest or "").strip()[:200] or verified.get("message") or ""
            msg = f"授权已提交但未检测到登录凭据（请重新登录或使用命令行备用方式）: {detail}".strip(": ")
            profiles.update_account(
                sess.account_id,
                last_login_ok=False,
                last_status_at=time.time(),
                last_error=msg[:240],
            )
            raise AgyCliError(msg[:240], status_code=401, kind="login_not_persisted")
        final_email = verified.get("email") or email
        fields: dict[str, Any] = {
            "last_login_ok": True,
            "last_status_at": time.time(),
            "last_error": "",
        }
        if final_email:
            fields["email"] = final_email
        prof = profiles.update_account(sess.account_id, **fields)
        return {
            "ok": True,
            "account_id": sess.account_id,
            "account": prof.to_dict() if prof else None,
            "message": (rest or "").strip()[:240] or "登录成功",
        }

    def cancel(self, session_id: str) -> bool:
        sid = str(session_id or "").strip()
        with self._lock:
            sess = self._sessions.pop(sid, None)
        if sess is None:
            return False
        self._terminate(sess.proc)
        return True


_LOGIN_MGR = LoginManager()


def login_manager() -> LoginManager:
    return _LOGIN_MGR
