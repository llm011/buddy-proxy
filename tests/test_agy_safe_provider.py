"""Tests for the agy-safe provider (unmodified official agy CLI multi-profile wrapper).

All tests use isolated tmp dirs and fake ``agy`` scripts — zero network calls,
zero real Keychain touches, zero quota usage.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import os
import stat
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from buddy_proxy.agy_safe import cli, profiles
from buddy_proxy.agy_safe.provider import (
    AgySafeProvider,
    _messages_to_prompt,
    parse_stream_json_event,
)
from buddy_proxy.core import account_names, load_balance as lb
from buddy_proxy.core.metrics import ACCOUNT_META


REAL_USAGE_JSON = json.dumps({
    "conversation_id": "",
    "status": "SUCCESS",
    "response": (
        "Gemini Models\tWeekly Limit Remaining\t96%\t2027-01-05T17:17:42Z\n"
        "Gemini Models\tFive Hour Limit Remaining\t90%\t2026-12-29T22:17:42Z\n"
        "Claude and GPT models\tWeekly Limit Remaining\t100%\t\n"
        "Claude and GPT models\tFive Hour Limit Remaining\t100%\t\n"
    ),
    "duration_seconds": 0,
    "num_turns": 0,
    "usage": {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0, "cache_read_tokens": 0, "total_tokens": 0},
    "command": {
        "name": "usage",
        "data": {
            "description": "Quota description",
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {
                            "id": "gemini-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 0.9555,
                            "reset_time": "2027-01-05T17:17:42Z",
                        },
                        {
                            "id": "gemini-5h",
                            "name": "Five Hour Limit Remaining",
                            "window": "5h",
                            "remaining_fraction": 0.8963,
                            "reset_time": "2026-12-29T22:17:42Z",
                        },
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "buckets": [
                        {"id": "3p-weekly", "name": "Weekly Limit Remaining", "window": "weekly", "remaining_fraction": 1},
                        {"id": "3p-5h", "name": "Five Hour Limit Remaining", "window": "5h", "remaining_fraction": 1},
                    ],
                },
            ],
        },
    },
})


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGY_SAFE_HOME", str(tmp_path / "agy-safe"))
    monkeypatch.setenv("BUDDY_PROXY_STATE_DIR", str(tmp_path / "state"))
    lb.clear_sessions()
    account_names.reset_cache()
    yield tmp_path
    lb.clear_sessions()
    account_names.reset_cache()


def _write_fake_agy(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake_agy.py"
    script.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body), encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


# ---------------------------------------------------------------------------
# Profile CRUD & isolation
# ---------------------------------------------------------------------------


def test_profile_crud_lifecycle(isolated_env: Path):
    p1 = profiles.create_account(alias="工作号")
    p2 = profiles.create_account(alias="备用号")
    assert profiles.profile_dir(p1.id).is_dir()
    assert profiles.workspace_dir(p1.id).is_dir()
    assert [p.id for p in profiles.list_accounts()] == [p1.id, p2.id]

    profiles.rename_account(p1.id, "主力号")
    assert profiles.get_account(p1.id).alias == "主力号"

    profiles.reorder_accounts([p2.id, p1.id])
    assert [p.id for p in profiles.list_accounts()] == [p2.id, p1.id]

    with pytest.raises(ValueError):
        profiles.reorder_accounts([p1.id])  # missing id

    st = profiles.accounts_status()
    assert st["total"] == 2
    assert st["usable"] == 0
    assert st["accounts"][0]["alias"] == "备用号"

    p1_dir = profiles.profile_dir(p1.id)
    assert profiles.delete_account(p1.id) is True
    assert not p1_dir.exists()
    assert profiles.delete_account(p1.id) is False
    assert [p.id for p in profiles.list_accounts()] == [p2.id]


def test_profile_invalid_id_rejected(isolated_env: Path):
    with pytest.raises(ValueError):
        profiles.create_account(account_id="../escape")


def test_isolated_env_and_cmd_flags(isolated_env: Path):
    p = profiles.create_account(alias="iso")
    pdir = profiles.profile_dir(p.id)
    env = cli.build_isolated_env(pdir, proxy="http://127.0.0.1:7890")
    assert env["HOME"] == str(pdir)
    assert env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "true"
    assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
    assert env["HTTP_PROXY"] == "http://127.0.0.1:7890"
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:7890"
    assert env["ALL_PROXY"] == "http://127.0.0.1:7890"

    cmd = cli.build_cmd(["usage", "--json"], agy_bin="/usr/local/bin/agy")
    assert cmd == ["/usr/local/bin/agy", "--no-server", "usage", "--json"]


# ---------------------------------------------------------------------------
# Usage & models parsing
# ---------------------------------------------------------------------------


def test_parse_real_usage_json():
    parsed = cli.parse_usage_json(REAL_USAGE_JSON)
    assert len(parsed["groups"]) == 2
    assert len(parsed["buckets"]) == 4
    assert parsed["min_remaining_pct"] == 89.6
    b_5h = next(b for b in parsed["buckets"] if b["id"] == "gemini-5h")
    assert b_5h["window"] == "5h"
    assert b_5h["reset_time"] == "2026-12-29T22:17:42Z"
    b_3p = next(b for b in parsed["buckets"] if b["id"] == "3p-5h")
    assert b_3p["reset_time"] is None
    assert b_3p["remaining_pct"] == 100.0


def test_parse_usage_tsv_fallback():
    raw = json.dumps({
        "status": "SUCCESS",
        "response": "Gemini Models\tFive Hour Limit Remaining\t80%\t2026-12-30T00:00:00Z\n",
    })
    parsed = cli.parse_usage_json(raw)
    assert len(parsed["buckets"]) == 1
    assert parsed["buckets"][0]["remaining_pct"] == 80.0
    assert parsed["buckets"][0]["window"] == "5h"


def test_parse_usage_error_raises():
    with pytest.raises(cli.AgyCliError) as ei:
        cli.parse_usage_json(json.dumps({"status": "ERROR", "error": "Please sign in"}))
    assert ei.value.status_code == 401


def test_parse_models_output_strips_spinner():
    raw = (
        "\r⠋ Fetching available models...\r⠙ Fetching available models...\r"
        "gemini-4-neon-medium          Gemini Neon (Medium)\n"
        "claude-sonnet-5-5-high        Claude Sonnet 5.5 (High)\n"
    )
    models = cli.parse_models_output(raw)
    assert [m["id"] for m in models] == ["gemini-4-neon-medium", "claude-sonnet-5-5-high"]
    assert all(m["owned_by"] == "agy-safe" for m in models)


# ---------------------------------------------------------------------------
# Login --no-browser URL extraction & code submission (fake agy)
# ---------------------------------------------------------------------------


def test_login_no_browser_start_and_submit(isolated_env: Path, monkeypatch: pytest.MonkeyPatch):
    fake = _write_fake_agy(
        isolated_env,
        """
        import os, sys
        assert "--no-server" in sys.argv
        assert sys.argv.index("--no-server") < sys.argv.index("login")
        assert os.environ.get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE") == "true"
        assert os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE") == "true"
        if "--no-browser" in sys.argv:
            print("Open this URL in a browser to sign in with Google:", flush=True)
            print("  https://accounts.google.com/o/oauth2/auth?state=abc123", flush=True)
            print("Paste the authorization code (or full callback URL) and press Enter:", flush=True)
            code = sys.stdin.readline().strip()
            if code == "valid-code":
                print("Signed in as alice@example.com", flush=True)
                sys.exit(0)
            print("Error: invalid code", flush=True)
            sys.exit(1)
        if "--status" in sys.argv:
            print("Signed in as alice@example.com", flush=True)
            sys.exit(0)
        """,
    )
    monkeypatch.setenv("AGY_SAFE_BIN", str(fake))

    mgr = cli.LoginManager()
    started = mgr.start(alias="测试号")
    assert started["ok"] is True
    assert "https://accounts.google.com/o/oauth2/auth?state=abc123" == started["auth_url"]
    assert "AGY_CLI_FORCE_FILE_TOKEN_STORAGE=true" in started["fallback_cmd"]
    assert "--no-server login --no-browser" in started["fallback_cmd"]

    res = mgr.submit_code(started["session_id"], "valid-code")
    assert res["ok"] is True
    prof = profiles.get_account(started["account_id"])
    assert prof is not None
    assert prof.last_login_ok is True
    assert prof.email == "alice@example.com"


# ---------------------------------------------------------------------------
# Provider quota, session_rotation, stream-json & cancellation
# ---------------------------------------------------------------------------


def test_quota_and_error_tolerance(isolated_env: Path, monkeypatch: pytest.MonkeyPatch):
    p1 = profiles.create_account(alias="ok-acc")
    p2 = profiles.create_account(alias="bad-acc")
    p3 = profiles.create_account(alias="pending-acc")
    profiles.update_account(p1.id, last_login_ok=True)
    profiles.update_account(p2.id, last_login_ok=True)
    # p3 保持 last_login_ok=None（等待首次 OAuth 授权），quota() 应跳过探测
    fake = _write_fake_agy(
        isolated_env,
        f"""
        import os, sys
        home = os.environ.get("HOME", "")
        if {p3.id!r} in home:
            raise AssertionError("pending profile should not be probed")
        if {p2.id!r} in home:
            print("Error: Please sign in to view account usage.", file=sys.stderr)
            sys.exit(1)
        print({REAL_USAGE_JSON!r})
        """,
    )
    monkeypatch.setenv("AGY_SAFE_BIN", str(fake))
    prov = AgySafeProvider()
    q = prov.quota()
    assert q is not None
    assert q["summary"]["accounts"] == 3
    assert q["summary"]["usable"] == 1
    assert q["failed_accounts"] == ["#2"]
    assert q["level"] == "90%"
    assert profiles.get_account(p1.id).last_login_ok is True
    assert profiles.get_account(p2.id).last_login_ok is False
    assert profiles.get_account(p3.id).last_login_ok is None


def test_quota_items_keep_5h_window_and_used_percent(isolated_env: Path, monkeypatch):
    # 完全合成的 CLI 输出，余额与重置时间都不是实际快照。
    usage_json = json.dumps({"status": "SUCCESS", "command": {"data": {"groups": [{
        "name": "Fixture Models",
        "buckets": [
            {"window": "5h", "remaining_fraction": 0.375, "reset_time": "2000-01-01T05:00:00Z"},
            {"window": "weekly"},
        ],
    }]}}})
    profile = profiles.create_account(alias="fixture")
    profiles.update_account(profile.id, last_login_ok=True)
    fake = _write_fake_agy(isolated_env, f"print({usage_json!r})")
    monkeypatch.setenv("AGY_SAFE_BIN", str(fake))

    short, weekly = AgySafeProvider().quota()["items"]
    assert (short["window"], short["label"]) == ("5h", "AGY-Safe #1 · Fixture Models · 5小时")
    assert (short["used"], short["percent"], short["remaining"]) == (62.5, 62.5, 37.5)
    assert short["reset_ts"] == 946702800
    assert (weekly["window"], weekly["percent"], weekly["remaining"], weekly["reset_ts"]) == (
        "weekly", None, None, None,
    )


def test_session_rotation_sticky_and_skips_invalid(isolated_env: Path, monkeypatch: pytest.MonkeyPatch):
    p1 = profiles.create_account(alias="one")
    p2 = profiles.create_account(alias="two")
    p3 = profiles.create_account(alias="dead")
    profiles.update_account(p1.id, last_login_ok=True)
    profiles.update_account(p2.id, last_login_ok=True)
    profiles.update_account(p3.id, last_login_ok=False)

    fake_state = SimpleNamespace(
        session_rotation={"agy-safe"},
        load_balance=set(),
        disabled_accounts=set(),
    )
    monkeypatch.setattr("buddy_proxy.agy_safe.provider._lb_state", lambda: fake_state)
    prov = AgySafeProvider()

    t1 = lb.set_session_key("session-A")
    try:
        a1 = prov._select_account("gemini-4-neon-medium")
        a1_repeat = prov._select_account("gemini-4-neon-medium")
    finally:
        lb.reset_session_key(t1)

    t2 = lb.set_session_key("session-B")
    try:
        a2 = prov._select_account("gemini-4-neon-medium")
    finally:
        lb.reset_session_key(t2)

    assert a1.id == a1_repeat.id
    assert {a1.id, a2.id} == {p1.id, p2.id}
    assert p3.id not in {a1.id, a2.id}


def test_forward_collect_and_stream_json(isolated_env: Path, monkeypatch: pytest.MonkeyPatch):
    prof = profiles.create_account(alias="runner")
    profiles.update_account(prof.id, last_login_ok=True)
    seen_log = isolated_env / "seen.json"
    fake = _write_fake_agy(
        isolated_env,
        f"""
        import json, os, sys
        assert "--dangerously-skip-permissions" not in sys.argv
        assert sys.argv.index("--no-server") < sys.argv.index("-p")
        with open({str(seen_log)!r}, "w", encoding="utf-8") as f:
            json.dump({{
                "argv": sys.argv,
                "cwd": os.getcwd(),
                "home": os.environ.get("HOME"),
                "force_file": os.environ.get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE"),
                "no_update": os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE"),
            }}, f)
        print(json.dumps({{"type": "delta", "delta": "Hello "}}), flush=True)
        print(json.dumps({{"type": "delta", "delta": "World"}}), flush=True)
        print(json.dumps({{
            "type": "result",
            "status": "SUCCESS",
            "response": "Hello World",
            "usage": {{"input_tokens": 12, "output_tokens": 4, "total_tokens": 16, "cache_read_tokens": 3}},
        }}), flush=True)
        """,
    )
    monkeypatch.setenv("AGY_SAFE_BIN", str(fake))
    prov = AgySafeProvider()

    meta: dict = {}
    tok = ACCOUNT_META.set(meta)
    try:
        # Non-streaming
        resp = asyncio.run(prov.forward({
            "model": "agy-safe/gemini-4-neon-medium",
            "messages": [
                {"role": "system", "content": "Be brief"},
                {"role": "user", "content": "Hi"},
                {"role": "assistant", "content": "Hello"},
                {"role": "user", "content": "Say Hello World"},
            ],
            "stream": False,
        }, "openai"))
        data = json.loads(resp.body.decode("utf-8"))
        assert data["choices"][0]["message"]["content"] == "Hello World"
        assert data["usage"]["prompt_tokens"] == 12
        assert data["usage"]["completion_tokens"] == 4
        assert meta["provider"] == "agy-safe"
        assert meta["account"] == prof.id
        assert meta["usage"]["total_tokens"] == 16

        seen = json.loads(seen_log.read_text(encoding="utf-8"))
        assert seen["cwd"] == str(profiles.workspace_dir(prof.id))
        assert seen["home"] == str(profiles.profile_dir(prof.id))
        assert seen["force_file"] == "true"
        assert seen["no_update"] == "true"
        assert "--dangerously-skip-permissions" not in seen["argv"]

        # Streaming
        async def _collect_stream():
            sresp = await prov.forward({
                "model": "gemini-4-neon-medium",
                "messages": [{"role": "user", "content": "Hi"}],
                "stream": True,
            }, "openai")
            chunks = []
            async for part in sresp.body_iterator:
                chunks.append(part.decode("utf-8") if isinstance(part, bytes) else part)
            return "".join(chunks)

        raw_sse = asyncio.run(_collect_stream())
        assert "Hello " in raw_sse
        assert "World" in raw_sse
        assert "data: [DONE]" in raw_sse
    finally:
        ACCOUNT_META.reset(tok)


def test_messages_to_prompt_preserves_history():
    prompt = _messages_to_prompt([
        {"role": "system", "content": "You are helpful"},
        {"role": "user", "content": "First"},
        {"role": "assistant", "content": "Reply"},
        {"role": "user", "content": "Second"},
    ])
    assert "[System]" in prompt and "You are helpful" in prompt
    assert "First" in prompt and "Reply" in prompt and "Second" in prompt


def test_parse_stream_json_error_event():
    ev = parse_stream_json_event(json.dumps({"type": "error", "message": "429 quota exceeded"}))
    assert ev["kind"] == "error"
    assert ev["status_code"] == 429


def test_parse_stream_json_non_text_frames_are_not_deltas():
    """思考/工具/元数据帧不能被当成正文 delta。

    这些帧若映射成 delta，外层 ``_metrics_stream`` 会把它误记成首 token，
    TTFT 就变成「思考/工具开始耗时」而不是用户看到正文的时间。
    """
    thinking = parse_stream_json_event(json.dumps({
        "type": "delta", "delta": {"type": "thinking", "thinking": "let me think"},
    }))
    assert thinking["kind"] == "ignore"

    tool = parse_stream_json_event(json.dumps({
        "type": "tool_call", "tool_call": {"name": "shell", "args": "ls"},
    }))
    assert tool["kind"] == "ignore"

    # init 帧只携带 conversation_id，供 transcript 回填 usage，不算正文
    init = parse_stream_json_event(json.dumps({
        "type": "init", "conversation_id": "conv-xyz",
    }))
    assert init["kind"] == "ignore"
    assert init["conversation_id"] == "conv-xyz"

    # 真正的正文增量仍被识别
    body = parse_stream_json_event(json.dumps({
        "type": "delta", "delta": {"type": "text", "text": "Hi"},
    }))
    assert body["kind"] == "delta" and body["text"] == "Hi"


def test_configured_proxy_ignores_sentinels(monkeypatch: pytest.MonkeyPatch):
    for sentinel in ("env", "auto", "direct", ""):
        monkeypatch.setattr(cli.net, "provider_proxy", lambda _pid, s=sentinel: s)
        assert cli.configured_proxy() == ""
    monkeypatch.setattr(cli.net, "provider_proxy", lambda _pid: "http://127.0.0.1:7890")
    assert cli.configured_proxy() == "http://127.0.0.1:7890"


def test_login_start_failure_cleans_orphan_profile(isolated_env: Path, monkeypatch: pytest.MonkeyPatch):
    fake = _write_fake_agy(
        isolated_env,
        """
        import sys
        print("failed to start", flush=True)
        sys.exit(1)
        """,
    )
    monkeypatch.setenv("AGY_SAFE_BIN", str(fake))
    mgr = cli.LoginManager()
    with pytest.raises(cli.AgyCliError):
        mgr.start(alias="orphan", url_timeout=2.0)
    assert profiles.list_accounts() == []


def test_login_submit_verifies_persisted_status(isolated_env: Path, monkeypatch: pytest.MonkeyPatch):
    fake = _write_fake_agy(
        isolated_env,
        """
        import sys
        if "--no-browser" in sys.argv:
            print("https://accounts.google.com/o/oauth2/auth?state=xyz", flush=True)
            print("Paste the authorization code (or full callback URL) and press Enter:", flush=True)
            code = sys.stdin.readline().strip()
            # 模拟退出码 0 但未真正落盘凭据
            assert code == "pastedcode"
            sys.exit(0)
        if "--status" in sys.argv:
            print("Error: not signed in", flush=True)
            sys.exit(1)
        """,
    )
    monkeypatch.setenv("AGY_SAFE_BIN", str(fake))
    mgr = cli.LoginManager()
    started = mgr.start(alias="verify-fail")
    with pytest.raises(cli.AgyCliError) as ei:
        mgr.submit_code(started["session_id"], "pasted\r\ncode\n")
    assert ei.value.kind == "login_not_persisted"
    prof = profiles.get_account(started["account_id"])
    assert prof is not None
    assert prof.last_login_ok is False
    assert "未检测到登录凭据" in prof.last_error


def test_agy_safe_auth_url_link_and_xss_guard():
    import shutil
    import subprocess

    js_path = Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static/benefits_agy_safe.js"
    src = js_path.read_text(encoding="utf-8")
    assert 'id="agysafe-auth-url"' not in src
    assert "placeholder=\"粘贴授权码或回调 URL\"" in src
    assert "复制登录链接" in src
    assert "打开浏览器" in src
    assert "window.open" in src or "w.open" in src
    assert "noopener,noreferrer" in src
    if shutil.which("node"):
        probe = (
            src
            + "\nconst res = ["
            + "_agySafeSafeHref('https://accounts.google.com/o/oauth2/auth?state=1'),"
            + "_agySafeSafeHref('http://127.0.0.1:8080/callback'),"
            + "_agySafeSafeHref('javascript:alert(1)'),"
            + "_agySafeSafeHref('data:text/html,xss'),"
            + "_agySafeSafeHref('not-a-url')"
            + "]; console.log(JSON.stringify(res));"
        )
        out = subprocess.check_output(["node", "-e", probe], text=True)
        vals = json.loads(out.strip().splitlines()[-1])
        assert vals[0].startswith("https://accounts.google.com/o/oauth2/auth?state=1")
        assert vals[1].startswith("http://127.0.0.1:8080/callback")
        assert vals[2:] == ["", "", ""]


def test_agy_safe_summary_aggregation():
    import shutil
    import subprocess

    if not shutil.which("node"):
        pytest.skip("node required for JS summary aggregation test")
    js_path = Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static/benefits_agy_safe.js"
    src = js_path.read_text(encoding="utf-8")
    probe = (
        "function esc(s) { return String(s ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/\"/g,'&quot;'); }\n"
        + src
        + "\nconst accts = ["
        + "  {index: 1, last_login_ok: true},"
        + "  {index: 2, last_login_ok: true},"
        + "  {index: 3, last_login_ok: false},"
        + "];\n"
        + "const items = ["
        + "  {label:'AGY-Safe #1 · Gemini Models', group:'Gemini Models', window:'weekly', remaining:89, total:100},"
        + "  {label:'AGY-Safe #1 · Gemini Models · 5小时', group:'Gemini Models', window:'5h', remaining:64.2, total:100},"
        + "  {label:'AGY-Safe #1 · Claude and GPT models', group:'Claude and GPT models', window:'weekly', remaining:100, total:100},"
        + "  {label:'AGY-Safe #1 · Claude and GPT models · 5小时', group:'Claude and GPT models', window:'5h', remaining:100, total:100},"
        + "  {label:'AGY-Safe #2 · Gemini Models', group:'Gemini Models', window:'weekly', remaining:95.9, total:100},"
        + "  {label:'AGY-Safe #2 · Gemini Models · 5小时', group:'Gemini Models', window:'5h', remaining:90.5, total:100},"
        + "  {label:'AGY-Safe #2 · Claude and GPT models', group:'Claude and GPT models', window:'weekly', remaining:100, total:100},"
        + "  {label:'AGY-Safe #2 · Claude and GPT models · 5小时', group:'Claude and GPT models', window:'5h', remaining:100, total:100},"
        + "  {label:'AGY-Safe #2 · Extra Pool', group:'Extra Pool', window:'weekly', remaining:40, total:100},"
        + "  {label:'AGY-Safe #3 · 额度查询失败', query_failed:true, error:'Please sign in'},"
        + "  {label:'AGY-Safe #3 · Gemini Models', group:'Gemini Models', window:'weekly', remaining:10, total:100},"
        + "];\n"
        + "const agg = _agySafeAggregateSummary(items, accts);\n"
        + "const html = _agySafeSummaryBarHtml(items, accts);\n"
        + "const emptyHtml = _agySafeSummaryBarHtml([{label:'AGY-Safe #3 · 额度查询失败', query_failed:true}], accts);\n"
        + "console.log(JSON.stringify({agg, html, emptyHtml}));"
    )
    out = subprocess.check_output(["node", "-e", probe], text=True)
    res = json.loads(out.strip().splitlines()[-1])
    weekly = {g["short"]: g for g in res["agg"]["weekly"]}
    h5 = {g["short"]: g for g in res["agg"]["5h"]}
    assert weekly["Gemini"]["remaining"] == pytest.approx(184.9)
    assert weekly["Gemini"]["total"] == 200
    assert weekly["Gemini"]["count"] == 2
    assert weekly["Claude & GPT"]["remaining"] == 200
    assert weekly["Claude & GPT"]["total"] == 200
    assert weekly["Extra Pool"]["remaining"] == 40
    assert weekly["Extra Pool"]["count"] == 1
    assert h5["Gemini"]["remaining"] == pytest.approx(154.7)
    assert h5["Gemini"]["total"] == 200
    assert h5["Claude & GPT"]["remaining"] == 200
    assert "周额度" in res["html"] and "5小时" in res["html"]
    assert "184.9" in res["html"] and "92.5%" in res["html"]
    assert "154.7" in res["html"] and "77.4%" in res["html"]
    assert "NaN" not in res["html"]
    assert res["emptyHtml"] == ""


def test_account_names_includes_agy_safe():
    assert "agy_safe.profiles" in account_names.source_modules()


def test_agy_safe_is_position_3_in_channel_specs_and_settings(monkeypatch: pytest.MonkeyPatch):
    from buddy_proxy.web.ui import account_manager_api, settings_api

    spec_ids = [s["id"] for s in account_manager_api._CHANNEL_SPECS]
    assert spec_ids.index("agy-safe") == 2

    fake_state = SimpleNamespace(
        disabled_providers=set(),
        providers={
            "codebuddy": SimpleNamespace(id="codebuddy", name="CodeBuddy"),
            "codebuddyintl": SimpleNamespace(id="codebuddyintl", name="CodeBuddy Intl"),
            "trae": SimpleNamespace(id="trae", name="Trae"),
            "agy-safe": SimpleNamespace(id="agy-safe", name="AGY Safe (官方 CLI)"),
        },
        default_model=None,
        default_provider="codebuddy",
        load_balance=set(),
        session_rotation=set(),
        disabled_accounts=set(),
    )
    monkeypatch.setattr(settings_api, "get_state", lambda: fake_state)
    monkeypatch.setattr(settings_api, "_ensure_local", lambda req: None)
    monkeypatch.setattr(settings_api, "read_checkin_settings", lambda: {"auto_checkin": False, "checkin_time": "09:00"})
    res = asyncio.run(settings_api.ui_settings_get(SimpleNamespace()))
    assert [p["id"] for p in res["providers"][:3]] == ["codebuddy", "codebuddyintl", "agy-safe"]


def test_normalize_tier_label_and_manual_override(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGY_SAFE_HOME", str(tmp_path))
    assert profiles.normalize_tier_label("Google AI Pro", "g1-pro-tier") == "Pro"
    assert profiles.normalize_tier_label("Google AI Ultra", "g1-ultra-tier") == "Ultra"
    assert profiles.normalize_tier_label("", "g1-plus-tier") == "Plus"
    assert profiles.normalize_tier_label("Free", "free-tier") == "Free"
    assert profiles.normalize_tier_label("Enterprise", "") == "Enterprise"
    assert profiles.normalize_tier_label("", "") == ""

    prof = profiles.create_account(alias="acct1", account_id="p-tier1")
    profiles.update_tier(prof.id, "Google AI Pro", tier_id="g1-pro-tier", manual=False)
    got = profiles.get_account(prof.id)
    assert got is not None and got.tier == "Google AI Pro" and got.tier_id == "g1-pro-tier" and got.tier_manual is False

    # 手动覆盖后，自动回写不得覆写用户值
    profiles.update_tier(prof.id, "Ultra", manual=True)
    profiles.update_tier(prof.id, "Google AI Pro", tier_id="g1-pro-tier", manual=False)
    got = profiles.get_account(prof.id)
    assert got is not None and got.tier == "Ultra" and got.tier_id == "" and got.tier_manual is True

    # 手动清空恢复自动识别
    profiles.update_tier(prof.id, "", manual=True)
    got = profiles.get_account(prof.id)
    assert got is not None and got.tier == "" and got.tier_manual is False
    profiles.update_tier(prof.id, "Google AI Pro", tier_id="g1-pro-tier", manual=False)
    got = profiles.get_account(prof.id)
    assert got is not None and got.tier == "Google AI Pro" and got.tier_id == "g1-pro-tier"

    status = profiles.accounts_status()["accounts"][0]
    assert status["tier"] == "Google AI Pro"
    assert status["tier_label"] == "Pro"
    assert status["tier_id"] == "g1-pro-tier"
    assert status["tier_manual"] is False


def test_fetch_tier_via_acp_fake_cli(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGY_SAFE_HOME", str(tmp_path))
    fake_agy = tmp_path / "fake_agy.py"
    log_file = tmp_path / "acp_methods.log"
    fake_agy.write_text(
        f"""#!/usr/bin/env python3
import json, sys
log_path = {str(log_file)!r}
mode = "pro"
if "--no-server" in sys.argv and "acp" in sys.argv:
    for line in sys.stdin:
        msg = json.loads(line)
        method = msg.get("method")
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(str(method) + "\\n")
        if method == "initialize":
            print(json.dumps({{
                "jsonrpc": "2.0", "id": msg["id"],
                "result": {{"agentCapabilities": {{"_meta": {{"antigravity": {{"tier": True}}}}}}}}
            }}), flush=True)
        elif method == "session/new":
            print(json.dumps({{
                "jsonrpc": "2.0", "id": msg["id"],
                "result": {{
                    "sessionId": "sess-1",
                    "_meta": {{"antigravity": {{"tier": {{"name": "Google AI Pro", "id": "g1-pro-tier"}}}}}}
                }}
            }}), flush=True)
        elif method == "session/close":
            print(json.dumps({{"jsonrpc": "2.0", "id": msg["id"], "result": {{}}}}), flush=True)
            break
""",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)
    monkeypatch.setenv("AGY_SAFE_BIN", str(fake_agy))

    prof = profiles.create_account(alias="a1", account_id="p-acp1")
    res = cli.fetch_tier_via_acp(prof.id, timeout=5.0)
    assert res == {"tier": "Google AI Pro", "tier_id": "g1-pro-tier"}
    methods = log_file.read_text(encoding="utf-8").splitlines()
    assert methods == ["initialize", "session/new", "session/close"]
    assert "session/prompt" not in methods

    # 老版本未声明 _meta.antigravity.tier 时直接返回空值，不发 session/new
    old_agy = tmp_path / "old_agy.py"
    old_log = tmp_path / "old_methods.log"
    old_agy.write_text(
        f"""#!/usr/bin/env python3
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    with open({str(old_log)!r}, "a", encoding="utf-8") as fh:
        fh.write(str(msg.get("method")) + "\\n")
    print(json.dumps({{"jsonrpc": "2.0", "id": msg["id"], "result": {{"agentCapabilities": {{}}}}}}), flush=True)
""",
        encoding="utf-8",
    )
    old_agy.chmod(0o755)
    monkeypatch.setenv("AGY_SAFE_BIN", str(old_agy))
    assert cli.fetch_tier_via_acp(prof.id, timeout=5.0) == {"tier": "", "tier_id": ""}
    assert old_log.read_text(encoding="utf-8").splitlines() == ["initialize"]


def test_rename_and_tier_endpoints_persist(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    from buddy_proxy.web.ui.channels import agy_safe as agy_safe_api

    monkeypatch.setenv("AGY_SAFE_HOME", str(tmp_path))
    monkeypatch.setattr(agy_safe_api, "_ensure_local", lambda req: None)
    monkeypatch.setattr(agy_safe_api, "_invalidate_after_write", lambda pid: None)
    prof = profiles.create_account(alias="old", account_id="p-api1")

    class FakeReq:
        def __init__(self, payload: dict):
            self._payload = payload

        async def json(self):
            return self._payload

    res = asyncio.run(agy_safe_api.ui_agy_safe_accounts_rename(FakeReq({"id": prof.id, "alias": "new", "tier": "Ultra"})))
    acct = res["accounts"][0]
    assert acct["alias"] == "new"
    assert acct["tier"] == "Ultra"
    assert acct["tier_label"] == "Ultra"
    assert acct["tier_manual"] is True

    res2 = asyncio.run(agy_safe_api.ui_agy_safe_accounts_tier(FakeReq({"id": prof.id, "tier": ""})))
    acct2 = res2["accounts"][0]
    assert acct2["tier"] == ""
    assert acct2["tier_label"] == ""
    assert acct2["tier_manual"] is False

    # 非法 tier 不得造成 alias 部分写入
    with pytest.raises(Exception):
        asyncio.run(agy_safe_api.ui_agy_safe_accounts_rename(FakeReq({"id": prof.id, "alias": "should-not-save", "tier": "x" * 65})))
    unchanged = profiles.get_account(prof.id)
    assert unchanged is not None and unchanged.alias == "new"

