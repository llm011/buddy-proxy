"""本地 agy 日志增量同步与 agy-safe transcript token 回填单元测试。"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
from datetime import datetime, timezone

from buddy_proxy.agy_safe import log_sync
from buddy_proxy.agy_safe.provider import AgySafeProvider, read_transcript_usage
from buddy_proxy.core.metrics import MetricsCollector


def _write_transcript(root: pathlib.Path, conv_id: str, rows: list[dict], *, trailing_partial: str = "") -> pathlib.Path:
    tpath = root / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    with open(tpath, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        if trailing_partial:
            fh.write(trailing_partial)
    return tpath


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _today_ts(hour_offset: float = 1.0) -> float:
    return log_sync.local_day_start_ts() + hour_offset * 3600


def _yesterday_ts() -> float:
    return log_sync.local_day_start_ts() - 3600


def test_parse_transcript_line_token_formula_and_drops_content() -> None:
    row = {
        "step_index": 9,
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "status": "DONE",
        "created_at": "2026-12-30T01:00:00Z",
        "model": "gemini-helium-high",
        "input_tokens": 9404,
        "output_tokens": 895,
        "cache_read_tokens": 33303,
        "content": "SECRET CONVERSATION BODY",
        "thinking": "SECRET THOUGHT",
        "tool_calls": [{"name": "shell", "args": "cat ~/.ssh/id_rsa"}],
    }
    parsed = log_sync.parse_transcript_line(json.dumps(row), "conv-abc")
    assert parsed is not None
    assert parsed.cached_tokens == 33303
    assert parsed.prompt_tokens == 9404 + 33303
    assert parsed.completion_tokens == 895
    assert parsed.status == 200
    assert parsed.error == ""
    assert len(parsed.log_id) == 32
    assert parsed.log_id == log_sync.make_log_id("conv-abc", 9)
    assert "SECRET" not in repr(parsed)


def test_parse_transcript_line_skips_non_terminal_and_zero_tokens() -> None:
    running = {
        "step_index": 1, "type": "PLANNER_RESPONSE", "status": "RUNNING",
        "created_at": "2026-12-30T01:00:00Z", "model": "m", "input_tokens": 100, "output_tokens": 10,
    }
    assert log_sync.parse_transcript_line(json.dumps(running), "c1") is None

    zero = {
        "step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE",
        "created_at": "2026-12-30T01:00:00Z", "model": "m",
        "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
    }
    assert log_sync.parse_transcript_line(json.dumps(zero), "c1") is None

    user_input = {
        "step_index": 3, "type": "USER_INPUT", "status": "DONE",
        "created_at": "2026-12-30T01:00:00Z", "input_tokens": 100, "output_tokens": 10,
    }
    assert log_sync.parse_transcript_line(json.dumps(user_input), "c1") is None


def test_sync_bootstrap_imports_only_today_and_skips_yesterday(tmp_path: pathlib.Path) -> None:
    cli_root = tmp_path / "cli"
    orca_root = tmp_path / "orca"
    cursor_path = tmp_path / "agy_log_cursor.json"
    metrics = MetricsCollector(tmp_path / "metrics.jsonl")

    (cli_root / "log").mkdir(parents=True)
    (cli_root / "log" / "cli-1.log").write_text("info applyAuthResult: email=cli-user@example.com, ok=true\n")

    sess_dir = orca_root / "sess-hash-1"
    (sess_dir / "log").mkdir(parents=True)
    (sess_dir / "log" / "acp-server-1.log").write_text("applyAuthResult: email=orca-user@example.com, ok=true\n")

    _write_transcript(cli_root / "brain", "conv-cli", [
        {
            "step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
            "created_at": _iso_utc(_yesterday_ts()), "model": "gemini-helium-high",
            "input_tokens": 500, "output_tokens": 50, "cache_read_tokens": 0,
            "content": "YESTERDAY SECRET",
        },
        {
            "step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE",
            "created_at": _iso_utc(_today_ts(0.5)), "model": "gemini-helium-high",
            "input_tokens": 1000, "output_tokens": 120, "cache_read_tokens": 200,
            "content": "TODAY SECRET",
        },
    ])
    _write_transcript(sess_dir / "brain", "conv-orca", [
        {
            "step_index": 5, "type": "PLANNER_RESPONSE", "status": "DONE",
            "created_at": _iso_utc(_today_ts(0.6)), "model": "gemini-helium-medium",
            "input_tokens": 300, "output_tokens": 40, "cache_read_tokens": 700,
            "thinking": "ORCA SECRET",
        },
    ])

    syncer = log_sync.AgyLogSyncer(
        metrics,
        cli_root=cli_root,
        orca_root=orca_root,
        cursor_path=cursor_path,
        excluded_roots=(tmp_path / "agy-safe" / "profiles",),
    )
    res = syncer.sync_once(now=_today_ts(1.0))
    assert res["imported"] == 2
    assert res["skipped_old"] == 1
    assert res["skipped_dup"] == 0

    raw_metrics = (tmp_path / "metrics.jsonl").read_text(encoding="utf-8")
    assert "SECRET" not in raw_metrics
    cursor_raw = cursor_path.read_text(encoding="utf-8")
    assert "SECRET" not in cursor_raw
    assert (os.stat(cursor_path).st_mode & 0o777) == 0o600

    rows = [json.loads(line) for line in raw_metrics.splitlines() if line.strip()]
    by_client = {r["client"]: r for r in rows}
    assert set(by_client.keys()) == {"agy-cli", "orca-acp"}
    assert by_client["agy-cli"]["provider"] == "agy-safe"
    assert by_client["agy-cli"]["account"] == "cli-user@example.com"
    assert by_client["agy-cli"]["prompt_tokens"] == 1200
    assert by_client["agy-cli"]["cached_tokens"] == 200
    assert by_client["agy-cli"]["completion_tokens"] == 120
    assert by_client["agy-cli"]["duration_ms"] is None
    assert by_client["agy-cli"]["usage_trace"]["source"] == "agy-cli"

    assert by_client["orca-acp"]["account"] == "orca-user@example.com"
    assert by_client["orca-acp"]["prompt_tokens"] == 1000
    assert by_client["orca-acp"]["cached_tokens"] == 700
    assert by_client["orca-acp"]["ttft_ms"] is None
    assert by_client["orca-acp"]["duration_ms"] is None


def test_sync_incremental_cursor_dedup_partial_and_truncation(tmp_path: pathlib.Path) -> None:
    cli_root = tmp_path / "cli"
    orca_root = tmp_path / "orca"
    cursor_path = tmp_path / "cursor.json"
    metrics = MetricsCollector(tmp_path / "metrics.jsonl")

    row1 = {
        "step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
        "created_at": _iso_utc(_today_ts(0.2)), "model": "gemini-helium-high",
        "input_tokens": 100, "output_tokens": 10, "cache_read_tokens": 0,
    }
    row2 = {
        "step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE",
        "created_at": _iso_utc(_today_ts(0.3)), "model": "gemini-helium-high",
        "input_tokens": 200, "output_tokens": 20, "cache_read_tokens": 100,
    }
    partial_prefix = json.dumps(row2)[:-10]
    tpath = _write_transcript(cli_root / "brain", "conv-inc", [row1], trailing_partial=partial_prefix)

    syncer = log_sync.AgyLogSyncer(
        metrics, cli_root=cli_root, orca_root=orca_root,
        cursor_path=cursor_path, excluded_roots=(),
    )
    res1 = syncer.sync_once(now=_today_ts(1.0))
    assert res1["imported"] == 1

    # 重启（新 syncer 实例）不重导，半行也未丢失
    syncer2 = log_sync.AgyLogSyncer(
        metrics, cli_root=cli_root, orca_root=orca_root,
        cursor_path=cursor_path, excluded_roots=(),
    )
    res2 = syncer2.sync_once(now=_today_ts(1.1))
    assert res2["imported"] == 0

    # 补全半行后仅导入 row2
    with open(tpath, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row2)[-10:] + "\n")
    res3 = syncer2.sync_once(now=_today_ts(1.2))
    assert res3["imported"] == 1

    # 删除游标后重扫，依赖确定性 log_id + metrics.jsonl 去重，不重复写入
    cursor_path.unlink()
    res4 = syncer2.sync_once(now=_today_ts(1.3))
    assert res4["imported"] == 0
    assert res4["skipped_dup"] == 2

    # 文件截断重写：offset 重置为 0，仅导入新 step_index=3
    row3 = {
        "step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE",
        "created_at": _iso_utc(_today_ts(0.4)), "model": "gemini-helium-high",
        "input_tokens": 50, "output_tokens": 5, "cache_read_tokens": 0,
    }
    _write_transcript(cli_root / "brain", "conv-inc", [row3])
    res5 = syncer2.sync_once(now=_today_ts(1.4))
    assert res5["imported"] == 1

    lines = [line for line in (tmp_path / "metrics.jsonl").read_text().splitlines() if line.strip()]
    assert len(lines) == 3


def test_sync_excludes_agy_safe_profiles(tmp_path: pathlib.Path) -> None:
    profiles_root = tmp_path / "agy-safe" / "profiles"
    fake_profile_cli = profiles_root / "p-123" / ".gemini" / "antigravity-cli"
    _write_transcript(fake_profile_cli / "brain", "conv-prof", [
        {
            "step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
            "created_at": _iso_utc(_today_ts(0.2)), "model": "gemini-helium-high",
            "input_tokens": 999, "output_tokens": 99, "cache_read_tokens": 0,
        },
    ])
    metrics = MetricsCollector(tmp_path / "metrics.jsonl")
    syncer = log_sync.AgyLogSyncer(
        metrics,
        cli_root=fake_profile_cli,
        orca_root=tmp_path / "orca-empty",
        cursor_path=tmp_path / "cursor.json",
        excluded_roots=(profiles_root,),
    )
    res = syncer.sync_once(now=_today_ts(1.0))
    assert res["files"] == 0
    assert res["imported"] == 0


def test_email_extraction_picks_latest_log_match(tmp_path: pathlib.Path) -> None:
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    old_log = log_dir / "cli-1.log"
    old_log.write_text("applyAuthResult: email=old@example.com, x=1\n")
    os.utime(old_log, (1000, 1000))

    new_log = log_dir / "cli-2.log"
    new_log.write_text(
        "applyAuthResult: email=first@example.com, x=1\n"
        "applyAuthResult: email=latest@example.com, x=2\n"
    )
    os.utime(new_log, (2000, 2000))

    empty_newest = log_dir / "cli-3.log"
    empty_newest.write_text("nothing here\n")
    os.utime(empty_newest, (3000, 3000))

    cache: dict = {}
    assert log_sync._latest_email_from_logs(log_dir, "cli-*.log", cache) == "latest@example.com"
    # 命中缓存后仍返回相同邮箱
    assert log_sync._latest_email_from_logs(log_dir, "cli-*.log", cache) == "latest@example.com"


def test_null_duration_does_not_pollute_latency_metrics(tmp_path: pathlib.Path) -> None:
    metrics = MetricsCollector(tmp_path / "metrics.jsonl")
    now = datetime.now(tz=timezone.utc).timestamp()
    metrics.record(
        provider="agy-safe", model="gemini-helium-high", status=200,
        duration_ms=1000, prompt_tokens=100, completion_tokens=20, ts=now - 10,
    )
    metrics.record(
        provider="agy-safe", model="gemini-helium-high", status=200,
        duration_ms=None, ttft_ms=None, prompt_tokens=200, completion_tokens=30,
        client="agy-cli", ts=now - 5,
    )

    snap = metrics.snapshot(days=7)
    assert snap["summary"]["total_24h"] == 2
    assert snap["summary"]["avg_ms_24h"] == 1000
    m = next(x for x in snap["models"] if x["provider"] == "agy-safe")
    assert m["count"] == 2
    assert m["avg_ms"] == 1000

    scan = metrics.logs_scan(providers=["agy-safe"])
    assert scan["total"] == 2
    assert scan["duration_ms"]["avg"] == 1000
    assert scan["duration_ms"]["p50"] == 1000
    assert scan["duration_ms"]["p95"] == 1000
    assert scan["by_provider"][0]["avg_ms"] == 1000

    # 重启回读（_rebuild_mix_counts）后也不得把 null 当 0ms 拉低均值
    reloaded = MetricsCollector(tmp_path / "metrics.jsonl")
    rsnap = reloaded.snapshot(days=7)
    rm = next(x for x in rsnap["models"] if x["provider"] == "agy-safe")
    assert rm["count"] == 2
    assert rm["avg_ms"] == 1000


def test_read_transcript_usage_and_collect_chat_backfill(tmp_path: pathlib.Path, monkeypatch) -> None:
    pdir = tmp_path / "profile-1"
    wdir = pdir / "workspace"
    wdir.mkdir(parents=True)
    conv_id = "conv-backfill-1"
    _write_transcript(pdir / ".gemini" / "antigravity-cli" / "brain", conv_id, [
        {
            "step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
            "created_at": "2026-12-30T01:00:00Z", "model": "gemini-helium-high",
            "input_tokens": 12442, "output_tokens": 23, "cache_read_tokens": 500,
        },
    ])

    usage = read_transcript_usage(pdir, conv_id)
    assert usage == {
        "prompt_tokens": 12942,
        "completion_tokens": 23,
        "cached_tokens": 500,
        "total_tokens": 12965,
    }
    assert read_transcript_usage(pdir, "../escape") is None

    # 模拟 agy stream-json 返回 0 usage，但带 conversation_id
    class _FakeProc:
        returncode = 0

        async def communicate(self):
            ev = {
                "type": "result",
                "status": "SUCCESS",
                "response": "ok",
                "conversation_id": conv_id,
                "usage": {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0},
            }
            return (json.dumps(ev) + "\n").encode("utf-8"), b""

    async def _fake_exec(*_args, **_kwargs):
        return _FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    provider = AgySafeProvider()
    resp = asyncio.run(
        provider._collect_chat(
            ["agy"], wdir, {}, "gemini-helium-high", "profile-1", 10.0, profile_dir=pdir,
        )
    )
    payload = json.loads(resp.body.decode("utf-8"))
    assert payload["usage"] == usage


def test_sync_handles_error_status_rows() -> None:
    # Orca 真实日志中存在 status="ERROR" 且带 token 的行（已终态）
    err_row = {
        "step_index": 21,
        "type": "PLANNER_RESPONSE",
        "status": "ERROR",
        "created_at": "2026-12-29T17:35:35Z",
        "model": "gemini-helium-high",
        "input_tokens": 5226,
        "output_tokens": 245,
        "cache_read_tokens": 45028,
        "error_code": 4,
        "error": "SOME SECRET RAW ERROR TEXT",
    }
    parsed = log_sync.parse_transcript_line(json.dumps(err_row), "conv-err")
    assert parsed is not None
    assert parsed.status == 500
    assert parsed.error == "agy_status:ERROR(4)"
    assert parsed.prompt_tokens == 5226 + 45028
    assert "SECRET" not in parsed.error


def test_sync_sorts_pending_records_by_ts(tmp_path: pathlib.Path) -> None:
    cli_root = tmp_path / "cli"
    metrics = MetricsCollector(tmp_path / "metrics.jsonl")
    # conv-a 晚于 conv-b，目录顺序是 conv-a 在前，应按 ts 升序写入（conv-b 在前）
    _write_transcript(cli_root / "brain", "conv-a", [
        {
            "step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
            "created_at": _iso_utc(_today_ts(2.0)), "model": "gemini-helium-high",
            "input_tokens": 200, "output_tokens": 20, "cache_read_tokens": 0,
        },
    ])
    _write_transcript(cli_root / "brain", "conv-b", [
        {
            "step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
            "created_at": _iso_utc(_today_ts(1.0)), "model": "gemini-helium-high",
            "input_tokens": 100, "output_tokens": 10, "cache_read_tokens": 0,
        },
    ])
    syncer = log_sync.AgyLogSyncer(
        metrics, cli_root=cli_root, orca_root=tmp_path / "orca",
        cursor_path=tmp_path / "cursor.json", excluded_roots=(),
    )
    res = syncer.sync_once(now=_today_ts(3.0))
    assert res["imported"] == 2
    rows = [json.loads(line) for line in (tmp_path / "metrics.jsonl").read_text().splitlines() if line.strip()]
    assert [r["prompt_tokens"] for r in rows] == [100, 200]


def test_collect_chat_captures_conversation_id_from_init_event(tmp_path: pathlib.Path, monkeypatch) -> None:
    pdir = tmp_path / "profile-2"
    wdir = pdir / "workspace"
    wdir.mkdir(parents=True)
    conv_id = "conv-init-only"
    _write_transcript(pdir / ".gemini" / "antigravity-cli" / "brain", conv_id, [
        {
            "step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
            "created_at": "2026-12-30T01:00:00Z", "model": "gemini-helium-high",
            "input_tokens": 500, "output_tokens": 50, "cache_read_tokens": 100,
        },
    ])

    class _FakeProc:
        returncode = 0

        async def communicate(self):
            ev1 = {"type": "init", "conversation_id": conv_id}
            ev2 = {"type": "result", "status": "SUCCESS", "response": "ok", "usage": {"input_tokens": 0, "output_tokens": 0}}
            return (json.dumps(ev1) + "\n" + json.dumps(ev2) + "\n").encode("utf-8"), b""

    async def _fake_exec(*_args, **_kwargs):
        return _FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    provider = AgySafeProvider()
    resp = asyncio.run(
        provider._collect_chat(
            ["agy"], wdir, {}, "gemini-helium-high", "profile-2", 10.0, profile_dir=pdir,
        )
    )
    payload = json.loads(resp.body.decode("utf-8"))
    assert payload["usage"]["prompt_tokens"] == 600
    assert payload["usage"]["cached_tokens"] == 100
