"""纯本地只读：将本机 ``agy`` CLI 与 Orca ACP 的 ``transcript.jsonl`` 增量同步至 ``metrics.jsonl``。

设计约束：
- 统一归入 ``provider: "agy-safe"``，通过 ``client`` 区分来源：
  - 终端/独立 ``agy`` CLI：``client: "agy-cli"``
  - Orca ACP 会话：``client: "orca-acp"``
- **严禁**发任何网络/上游探针；
- **严禁**读取或保存对话正文（``content`` / ``thinking`` / ``tool_calls`` 等全部丢弃，只取统计元数据）；
- **明确排除** ``agy-safe/profiles/``，避免与代理自身直写的记录重复计数；
- 游标文件（``~/.buddy-proxy/agy_log_cursor.json``，0600 原子写）+ 确定性 ``log_id`` 幂等去重；
- 首次无游标启动时仅导入当地时区 ``00:00:00`` 起的记录，更早历史跳过并将游标推至完整行末尾。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import pathlib
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from buddy_proxy.core import paths

from . import profiles

log = logging.getLogger(__name__)

PROVIDER_ID = "agy-safe"
CLIENT_AGY_CLI = "agy-cli"
CLIENT_ORCA_ACP = "orca-acp"
DEFAULT_INTERVAL_S = 30.0
MAX_SEEN_IDS = 20_000

_AUTH_EMAIL_RE = re.compile(r"applyAuthResult:\s*email=([^\s,]+)")
_TERMINAL_STATUSES = frozenset({"DONE", "ERROR", "FAILED", "CANCELLED", "CANCELED"})
_TRANSCRIPT_REL = pathlib.Path(".system_generated") / "logs" / "transcript.jsonl"


@dataclass(frozen=True)
class ParsedTranscriptRow:
    """从单行 ``transcript.jsonl`` 提取的纯统计元数据（不含任何对话正文）。"""

    log_id: str
    ts: float
    model: str
    status: int
    error: str
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    conv_id: str
    step_index: int


def default_interval_s() -> float:
    raw = os.environ.get("AGY_LOG_SYNC_INTERVAL_S", "").strip()
    if not raw:
        return DEFAULT_INTERVAL_S
    try:
        return max(1.0, float(raw))
    except ValueError:
        return DEFAULT_INTERVAL_S


def default_cli_root() -> pathlib.Path:
    override = os.environ.get("AGY_LOG_SYNC_CLI_DIR", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    return pathlib.Path.home() / ".gemini" / "antigravity-cli"


def default_orca_root() -> pathlib.Path:
    override = os.environ.get("AGY_LOG_SYNC_ORCA_DIR", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    return pathlib.Path.home() / "Library" / "Application Support" / "orca" / "agy-sessions"


def default_cursor_path() -> pathlib.Path:
    override = os.environ.get("AGY_LOG_SYNC_CURSOR_PATH", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    return paths.state_dir() / "agy_log_cursor.json"


def local_day_start_ts(now: float | None = None) -> float:
    """返回 ``now`` 所在本地时区当天的 ``00:00:00`` Unix 秒时间戳。"""
    dt = datetime.fromtimestamp(time.time() if now is None else now).astimezone()
    return dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _iso_to_ts(value: Any) -> float | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def make_log_id(conv_id: str, step_index: int) -> str:
    """确定性 32 位十六进制 ``log_id``（对齐 ``reconciliation._LOG_ID_RE``）。"""
    digest = hashlib.sha256(f"agy-local:{conv_id}:{step_index}".encode("utf-8")).hexdigest()
    return digest[:32]


def _is_excluded_path(path: pathlib.Path, excluded_roots: tuple[pathlib.Path, ...]) -> bool:
    """严格排除 ``agy-safe/profiles/``（即使经 symlink 或自定义 ``AGY_SAFE_HOME``）。"""
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    for root in excluded_roots:
        try:
            resolved_root = root.resolve()
        except OSError:
            resolved_root = root
        try:
            resolved.relative_to(resolved_root)
            return True
        except ValueError:
            pass
    parts = [p.lower() for p in resolved.parts]
    for i in range(len(parts) - 1):
        if parts[i] == "agy-safe" and parts[i + 1] == "profiles":
            return True
    return False


def _atomic_write_json_0600(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = ""
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            json.dump(data, tmp, ensure_ascii=False, indent=2)
            tmp.write("\n")
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp_name = tmp.name
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    finally:
        if tmp_name:
            try:
                pathlib.Path(tmp_name).unlink(missing_ok=True)
            except OSError:
                pass


def parse_transcript_line(line: bytes | str, conv_id: str) -> ParsedTranscriptRow | None:
    """解析单行 ``transcript.jsonl``，仅保留统计元数据，丢弃一切正文/思考/工具调用字段。"""
    if isinstance(line, bytes):
        text = line.decode("utf-8", errors="replace").strip()
    else:
        text = line.strip()
    if not text:
        return None
    try:
        raw = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(raw, dict):
        return None
    if raw.get("type") != "PLANNER_RESPONSE":
        return None
    status_str = str(raw.get("status") or "").strip().upper()
    if status_str not in _TERMINAL_STATUSES:
        return None

    try:
        inp = max(0, int(raw.get("input_tokens") or 0))
        out = max(0, int(raw.get("output_tokens") or 0))
        cached = max(0, int(raw.get("cache_read_tokens") or 0))
    except (TypeError, ValueError):
        return None
    # 已核实口径：input_tokens 是未命中缓存部分，cache_read_tokens 是命中缓存部分，
    # OpenAI / metrics 口径 prompt_tokens 含缓存。
    prompt_tokens = inp + cached
    if prompt_tokens == 0 and out == 0 and cached == 0:
        return None

    ts = _iso_to_ts(raw.get("created_at"))
    if ts is None:
        return None

    try:
        step_index = int(raw.get("step_index"))
    except (TypeError, ValueError):
        return None

    model = str(raw.get("model") or "(unknown)").strip()[:80] or "(unknown)"
    if status_str == "DONE":
        http_status = 200
        err = ""
    else:
        http_status = 500
        err_code = raw.get("error_code")
        err = f"agy_status:{status_str}" + (f"({err_code})" if err_code is not None else "")

    return ParsedTranscriptRow(
        log_id=make_log_id(conv_id, step_index),
        ts=round(ts, 3),
        model=model,
        status=http_status,
        error=err,
        prompt_tokens=prompt_tokens,
        completion_tokens=out,
        cached_tokens=cached,
        conv_id=conv_id,
        step_index=step_index,
    )


def _extract_email_from_file(path: pathlib.Path) -> str:
    """读取单个日志文件中的最后一个 ``applyAuthResult: email=...``。"""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    matches = _AUTH_EMAIL_RE.findall(text)
    return matches[-1].strip()[:80] if matches else ""


def _latest_email_from_logs(
    log_dir: pathlib.Path,
    pattern: str,
    cache: dict[tuple[str, str], tuple[str, int, str]] | None = None,
) -> str:
    """按 mtime 倒序扫日志文件，命中首个含 ``applyAuthResult: email=...`` 的文件即止。"""
    if not log_dir.is_dir():
        return ""
    candidates: list[tuple[int, str, pathlib.Path]] = []
    try:
        for p in log_dir.glob(pattern):
            try:
                st = p.stat()
            except OSError:
                continue
            candidates.append((st.st_mtime_ns, p.name, p))
    except OSError:
        return ""
    if not candidates:
        return ""
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    newest_mtime, newest_name, _ = candidates[0]
    cache_key = (str(log_dir), pattern)
    if cache is not None:
        cached = cache.get(cache_key)
        if cached and cached[0] == newest_name and cached[1] == newest_mtime:
            return cached[2]
    email = ""
    for _mtime, _name, path in candidates:
        email = _extract_email_from_file(path)
        if email:
            break
    if cache is not None:
        cache[cache_key] = (newest_name, newest_mtime, email)
    return email


def _discover_sources(
    cli_root: pathlib.Path,
    orca_root: pathlib.Path,
    excluded_roots: tuple[pathlib.Path, ...],
) -> list[tuple[pathlib.Path, str, str, pathlib.Path, str]]:
    """返回 ``(transcript_path, client, conv_id, log_dir, log_pattern)`` 列表。"""
    items: list[tuple[pathlib.Path, str, str, pathlib.Path, str]] = []

    cli_brain = cli_root / "brain"
    if cli_brain.is_dir():
        cli_log_dir = cli_root / "log"
        for conv_dir in sorted(cli_brain.iterdir()):
            if not conv_dir.is_dir():
                continue
            tpath = conv_dir / _TRANSCRIPT_REL
            if not tpath.is_file() or _is_excluded_path(tpath, excluded_roots):
                continue
            items.append((tpath, CLIENT_AGY_CLI, conv_dir.name, cli_log_dir, "cli-*.log"))

    if orca_root.is_dir():
        for session_dir in sorted(orca_root.iterdir()):
            if not session_dir.is_dir():
                continue
            brain_dir = session_dir / "brain"
            if not brain_dir.is_dir():
                continue
            log_dir = session_dir / "log"
            for conv_dir in sorted(brain_dir.iterdir()):
                if not conv_dir.is_dir():
                    continue
                tpath = conv_dir / _TRANSCRIPT_REL
                if not tpath.is_file() or _is_excluded_path(tpath, excluded_roots):
                    continue
                items.append((tpath, CLIENT_ORCA_ACP, conv_dir.name, log_dir, "acp-server-*.log"))

    return items


def _load_existing_log_ids(log_path: pathlib.Path | None) -> set[str]:
    """从当前 ``metrics.jsonl`` 提取已有 ``log_id``（防游标丢失后重复导入）。"""
    if log_path is None or not log_path.exists():
        return set()
    ids: set[str] = set()
    try:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                lid = rec.get("log_id") if isinstance(rec, dict) else None
                if isinstance(lid, str) and lid:
                    ids.add(lid)
    except OSError:
        pass
    return ids


class AgyLogSyncer:
    """纯本地只读增量同步器。"""

    def __init__(
        self,
        metrics: Any,
        *,
        cli_root: pathlib.Path | None = None,
        orca_root: pathlib.Path | None = None,
        cursor_path: pathlib.Path | None = None,
        excluded_roots: tuple[pathlib.Path, ...] | None = None,
    ) -> None:
        self.metrics = metrics
        self.cli_root = pathlib.Path(cli_root) if cli_root is not None else default_cli_root()
        self.orca_root = pathlib.Path(orca_root) if orca_root is not None else default_orca_root()
        self.cursor_path = pathlib.Path(cursor_path) if cursor_path is not None else default_cursor_path()
        self.excluded_roots = (
            tuple(pathlib.Path(p) for p in excluded_roots)
            if excluded_roots is not None
            else (profiles.profiles_root(),)
        )
        self._lock = threading.Lock()
        self._email_cache: dict[tuple[str, str], tuple[str, int, str]] = {}

    def _load_cursor(self) -> tuple[bool, dict[str, Any]]:
        if not self.cursor_path.exists():
            return False, {"version": 1, "bootstrapped_at": time.time(), "files": {}, "seen_ids": []}
        try:
            raw = json.loads(self.cursor_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 损坏游标视同首次启动，由 log_id 幂等兜底
            return False, {"version": 1, "bootstrapped_at": time.time(), "files": {}, "seen_ids": []}
        if not isinstance(raw, dict):
            return False, {"version": 1, "bootstrapped_at": time.time(), "files": {}, "seen_ids": []}
        files = raw.get("files") if isinstance(raw.get("files"), dict) else {}
        seen = raw.get("seen_ids") if isinstance(raw.get("seen_ids"), list) else []
        return True, {
            "version": 1,
            "bootstrapped_at": float(raw.get("bootstrapped_at") or time.time()),
            "files": files,
            "seen_ids": [str(x) for x in seen if x],
        }

    def sync_once(self, *, now: float | None = None) -> dict[str, int]:
        """执行一轮增量扫描与导入，返回统计摘要。"""
        with self._lock:
            ref_now = time.time() if now is None else float(now)
            has_cursor, cursor = self._load_cursor()
            files_state: dict[str, Any] = cursor["files"]
            seen_list: list[str] = cursor["seen_ids"]
            seen_set: set[str] = set(seen_list)
            # 无游标时（含游标被删/损坏）从当前 metrics.jsonl 预热已存在 log_id，防止重导。
            if not has_cursor:
                seen_set.update(_load_existing_log_ids(getattr(self.metrics, "log_path", None)))

            min_ts: float | None = None if has_cursor else local_day_start_ts(ref_now)
            imported = 0
            skipped_old = 0
            skipped_dup = 0
            dirty = not has_cursor
            pending: list[tuple[ParsedTranscriptRow, str, str]] = []
            sources = _discover_sources(self.cli_root, self.orca_root, self.excluded_roots)

            for tpath, client, conv_id, log_dir, log_pattern in sources:
                key = str(tpath)
                try:
                    st = tpath.stat()
                except OSError:
                    continue
                size = st.st_size
                mtime_ns = st.st_mtime_ns
                prev = files_state.get(key) if isinstance(files_state.get(key), dict) else {}
                offset = int(prev.get("offset") or 0)
                prev_mtime_ns = int(prev.get("mtime_ns") or 0)
                email_hint = str(prev.get("email_hint") or "")

                if size < offset:
                    # 文件被截断/轮转，重置从头读（靠 log_id 去重）。
                    offset = 0
                elif prev and size == offset and mtime_ns == prev_mtime_ns:
                    continue

                # 新发现的文件在已存在游标时仍只扫当天及之后，避免误拷贝旧文件刷爆日志。
                file_min_ts = min_ts if not has_cursor else (local_day_start_ts(ref_now) if not prev else None)

                try:
                    with open(tpath, "rb") as fh:
                        fh.seek(offset)
                        chunk = fh.read()
                except OSError:
                    continue

                if not chunk:
                    files_state[key] = {
                        "offset": offset,
                        "mtime_ns": mtime_ns,
                        "size": size,
                        "email_hint": email_hint,
                    }
                    dirty = True
                    continue

                last_nl = chunk.rfind(b"\n")
                if last_nl < 0:
                    # 半行未写完，不推进 offset，等下一轮补全。
                    continue
                complete = chunk[:last_nl + 1]
                new_offset = offset + len(complete)

                email = _latest_email_from_logs(log_dir, log_pattern, self._email_cache) or email_hint
                for raw_line in complete.splitlines():
                    parsed = parse_transcript_line(raw_line, conv_id)
                    if parsed is None:
                        continue
                    if file_min_ts is not None and parsed.ts < file_min_ts:
                        skipped_old += 1
                        continue
                    if parsed.log_id in seen_set:
                        skipped_dup += 1
                        continue
                    seen_set.add(parsed.log_id)
                    pending.append((parsed, client, email))

                files_state[key] = {
                    "offset": new_offset,
                    "mtime_ns": mtime_ns,
                    "size": size,
                    "email_hint": email,
                }
                dirty = True

            # 按 ts 升序落盘，避免跨会话首次补导时旧记录覆盖 _prev_prompt / prefix_reuse。
            pending.sort(key=lambda item: (item[0].ts, item[0].conv_id, item[0].step_index))
            for parsed, client, email in pending:
                self.metrics.record(
                    provider=PROVIDER_ID,
                    model=parsed.model,
                    protocol="agy-local",
                    status=parsed.status,
                    # 这是一条模型步骤记录，不是完整请求。created_at 是步骤时间，
                    # 不保证对应首正文或请求结束；Orca ACP 直连也不经过网关埋点。
                    duration_ms=None,
                    ttft_ms=None,
                    stream=False,
                    prompt_tokens=parsed.prompt_tokens,
                    completion_tokens=parsed.completion_tokens,
                    cached_tokens=parsed.cached_tokens,
                    error=parsed.error,
                    client=client,
                    account=email,
                    usage_trace={
                        "source": client,
                        "session_hash": parsed.conv_id[:80],
                    },
                    ts=parsed.ts,
                    log_id=parsed.log_id,
                )
                seen_list.append(parsed.log_id)
                imported += 1

            if dirty:
                if len(seen_list) > MAX_SEEN_IDS:
                    seen_list = seen_list[-MAX_SEEN_IDS:]
                cursor["seen_ids"] = seen_list
                _atomic_write_json_0600(self.cursor_path, cursor)

            return {
                "files": len(sources),
                "imported": imported,
                "skipped_old": skipped_old,
                "skipped_dup": skipped_dup,
            }


class AgyLogSyncManager:
    """随 FastAPI/uvicorn startup/shutdown 启停的后台轮询任务。"""

    def __init__(
        self,
        syncer: AgyLogSyncer,
        *,
        interval_s: float | None = None,
    ) -> None:
        self.syncer = syncer
        self.interval_s = default_interval_s() if interval_s is None else max(1.0, float(interval_s))
        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="buddy-agy-log-sync")

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            self._task = None

    async def _run(self) -> None:
        assert self._stop_event is not None
        while not self._stop_event.is_set():
            try:
                res = await asyncio.to_thread(self.syncer.sync_once)
                if res.get("imported"):
                    log.info(
                        "agy_log_sync imported=%d skipped_old=%d skipped_dup=%d files=%d",
                        res["imported"], res["skipped_old"], res["skipped_dup"], res["files"],
                    )
            except Exception as exc:  # noqa: BLE001 - 同步异常不得影响代理主流程
                log.warning("agy_log_sync failed: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.interval_s)
            except asyncio.TimeoutError:
                continue
