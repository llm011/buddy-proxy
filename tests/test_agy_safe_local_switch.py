"""agy-safe 本机账号切换（Keychain + 全局文件）与改名单元测试。"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import pathlib
import stat
import subprocess
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from buddy_proxy.agy_safe import local_switch, profiles


def _token_bytes(email: str, access: str = "tok-access-secret-1", refresh: str = "tok-refresh-secret-1") -> bytes:
    return json.dumps({
        "auth_method": "oauth",
        "id_token_email": email,
        "token": {
            "access_token": access,
            "refresh_token": refresh,
            "token_type": "Bearer",
            "expiry": "2030-01-01T00:00:00Z",
        },
        "unified": True,
    }, separators=(",", ":")).encode("utf-8")


@pytest.fixture
def isolated_home(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGY_SAFE_HOME", str(tmp_path / ".buddy-proxy" / "agy-safe"))
    return tmp_path


def _write_profile_token(account_id: str, raw: bytes) -> pathlib.Path:
    p = local_switch.profile_token_path(account_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(raw)
    os.chmod(p, 0o600)
    return p


def test_encode_and_decode_keychain_roundtrip():
    raw = _token_bytes("alice@example.com")
    encoded = local_switch.encode_keychain_value(raw + b"\n")
    assert encoded.startswith("go-keyring-base64:")
    decoded = local_switch.decode_keychain_value(encoded)
    assert decoded == raw
    assert not decoded.endswith(b"\n")
    assert local_switch.extract_token_email(decoded) == "alice@example.com"


def test_switch_rejects_unlogged_profile_without_touching_keychain(isolated_home: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(local_switch.sys, "platform", "darwin")
    prof = profiles.create_account(alias="empty")
    called = []
    monkeypatch.setattr(local_switch.subprocess, "run", lambda *a, **kw: called.append((a, kw)))
    with pytest.raises(local_switch.LocalSwitchError) as exc_info:
        local_switch.switch_local_account(prof.id)
    assert exc_info.value.status_code == 400
    assert exc_info.value.kind == "login_required"
    assert called == []
    assert not local_switch.global_token_path().exists()


def test_switch_uses_stdin_not_argv_writes_0600_and_preserves_first_backup(
    isolated_home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(local_switch.sys, "platform", "darwin")
    old_raw = _token_bytes("old@example.com", access="old-secret-token")
    old_kc = "go-keyring-base64:" + base64.b64encode(old_raw).decode("ascii")
    gpath = local_switch.global_token_path()
    gpath.parent.mkdir(parents=True, exist_ok=True)
    gpath.write_bytes(old_raw)
    os.chmod(gpath, 0o600)

    p1 = profiles.create_account(alias="A")
    profiles.update_account(p1.id, email="alice@example.com", last_login_ok=True)
    p1_raw = _token_bytes("alice@example.com", access="alice-secret-token")
    _write_profile_token(p1.id, p1_raw)

    p2 = profiles.create_account(alias="B")
    profiles.update_account(p2.id, email="bob@example.com", last_login_ok=True)
    p2_raw = _token_bytes("bob@example.com", access="bob-secret-token")
    _write_profile_token(p2.id, p2_raw)

    captured_writes: list[tuple[list[str], str]] = []
    current_kc = {"value": old_kc}

    def fake_run(cmd, input=None, **_kwargs):
        if cmd[:2] == ["security", "find-generic-password"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=current_kc["value"] + "\n", stderr="")
        if cmd == ["security", "-i"]:
            captured_writes.append((list(cmd), str(input or "")))
            line = str(input or "").strip()
            parts = line.split(" -w ", 1)
            assert len(parts) == 2
            current_kc["value"] = parts[1].strip()
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(local_switch.subprocess, "run", fake_run)

    # First switch: alice
    res1 = local_switch.switch_local_account(p1.id)
    assert res1["ok"] is True
    assert res1["id"] == p1.id
    assert res1["email"] == "alice@example.com"
    assert "alice-secret-token" not in json.dumps(res1)

    # Verify argv never contains token or encoded value
    assert len(captured_writes) == 1
    cmd_argv, stdin_cmd = captured_writes[0]
    assert cmd_argv == ["security", "-i"]
    assert "alice-secret-token" not in " ".join(cmd_argv)
    assert "go-keyring-base64:" not in " ".join(cmd_argv)
    assert stdin_cmd.startswith("add-generic-password -U -s gemini -a antigravity-unified -w go-keyring-base64:")
    assert local_switch.decode_keychain_value(current_kc["value"]) == p1_raw

    # Global file written with 0600
    assert gpath.read_bytes() == p1_raw
    assert stat.S_IMODE(gpath.stat().st_mode) == 0o600

    # First backup created with 0600
    kc_backup = local_switch.backup_dir() / "keychain.txt"
    file_backup = local_switch.backup_dir() / "antigravity-oauth-token-unified"
    assert kc_backup.read_text(encoding="utf-8") == old_kc
    assert file_backup.read_bytes() == old_raw
    assert stat.S_IMODE(kc_backup.stat().st_mode) == 0o600
    assert stat.S_IMODE(file_backup.stat().st_mode) == 0o600

    # Second switch: bob — must NOT overwrite first backup
    res2 = local_switch.switch_local_account(p2.id)
    assert res2["ok"] is True
    assert res2["email"] == "bob@example.com"
    assert gpath.read_bytes() == p2_raw
    assert kc_backup.read_text(encoding="utf-8") == old_kc
    assert file_backup.read_bytes() == old_raw


def test_is_local_active_identification_without_leaking_tokens(
    isolated_home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(local_switch.sys, "platform", "darwin")
    p1 = profiles.create_account(alias="主力")
    profiles.update_account(p1.id, email="alice@example.com", last_login_ok=True)
    _write_profile_token(p1.id, _token_bytes("alice@example.com", access="secret-a"))

    p2 = profiles.create_account(alias="备用")
    profiles.update_account(p2.id, email="bob@example.com", last_login_ok=True)
    _write_profile_token(p2.id, _token_bytes("bob@example.com", access="secret-b"))

    p3 = profiles.create_account(alias="未登录")

    kc_val = "go-keyring-base64:" + base64.b64encode(_token_bytes("BOB@example.com", access="secret-kc")).decode("ascii")
    monkeypatch.setattr(local_switch, "_read_keychain_raw", lambda: kc_val)

    payload = profiles.accounts_status()
    local_switch.annotate_accounts_local_status(payload)
    by_id = {a["id"]: a for a in payload["accounts"]}
    assert payload["local_switch_supported"] is True
    assert by_id[p1.id]["has_token"] is True
    assert by_id[p1.id]["is_local_active"] is False
    assert by_id[p2.id]["has_token"] is True
    assert by_id[p2.id]["is_local_active"] is True
    assert by_id[p3.id]["has_token"] is False
    assert by_id[p3.id]["is_local_active"] is False
    dumped = json.dumps(payload, ensure_ascii=False)
    for secret in ("secret-a", "secret-b", "secret-kc", "go-keyring-base64:"):
        assert secret not in dumped


def test_non_macos_platform_graceful_error(isolated_home: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(local_switch.sys, "platform", "linux")
    p1 = profiles.create_account(alias="linux-test")
    _write_profile_token(p1.id, _token_bytes("linux@example.com"))

    payload = profiles.accounts_status()
    local_switch.annotate_accounts_local_status(payload)
    assert payload["local_switch_supported"] is False
    assert payload["accounts"][0]["is_local_active"] is False

    with pytest.raises(local_switch.LocalSwitchError) as exc_info:
        local_switch.switch_local_account(p1.id)
    assert exc_info.value.status_code == 400
    assert "macOS" in str(exc_info.value)


def test_switch_local_endpoint_and_rename_clear(isolated_home: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    from buddy_proxy.web.ui.channels import agy_safe as routes

    monkeypatch.setattr(local_switch.sys, "platform", "darwin")
    monkeypatch.setattr(routes, "_ensure_local", lambda _req: None)

    p1 = profiles.create_account(alias="初始别名")
    profiles.update_account(p1.id, email="alice@example.com", last_login_ok=True)
    _write_profile_token(p1.id, _token_bytes("alice@example.com"))

    monkeypatch.setattr(local_switch, "_read_keychain_raw", lambda: None)
    monkeypatch.setattr(local_switch, "_write_keychain_value", lambda _v: None)

    def _req(body: dict):
        return SimpleNamespace(
            client=SimpleNamespace(host="127.0.0.1"),
            body=lambda: _coro(json.dumps(body).encode("utf-8")),
            json=lambda: _coro(body),
        )

    async def _coro(val):
        return val

    # 1) Missing id -> 400
    with pytest.raises(HTTPException) as exc:
        asyncio.run(routes.ui_agy_safe_accounts_switch_local(_req({})))
    assert exc.value.status_code == 400

    # 2) Valid switch -> 200 and marks is_local_active via global file fallback
    res = asyncio.run(routes.ui_agy_safe_accounts_switch_local(_req({"id": p1.id})))
    assert res["ok"] is True
    assert res["email"] == "alice@example.com"
    assert res["accounts"][0]["is_local_active"] is True

    # 3) Rename trim & persist, then clear alias restores email display name
    r_renamed = asyncio.run(routes.ui_agy_safe_accounts_rename(_req({"id": p1.id, "alias": "  工作号  "})))
    assert r_renamed["accounts"][0]["alias"] == "工作号"
    assert r_renamed["accounts"][0]["name"] == "工作号"

    r_cleared = asyncio.run(routes.ui_agy_safe_accounts_rename(_req({"id": p1.id, "alias": "   "})))
    assert r_cleared["accounts"][0]["alias"] == ""
    assert r_cleared["accounts"][0]["name"] == "alice@example.com"


def test_write_keychain_fails_when_stderr_non_empty_even_if_rc_zero(
    isolated_home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(local_switch.sys, "platform", "darwin")
    encoded = local_switch.encode_keychain_value(_token_bytes("alice@example.com", access="must-not-leak"))

    def fake_run(cmd, **_kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="security: error echoing must-not-leak")

    monkeypatch.setattr(local_switch.subprocess, "run", fake_run)
    with pytest.raises(local_switch.LocalSwitchError) as exc_info:
        local_switch._write_keychain_value(encoded)
    assert exc_info.value.kind == "keychain_write_failed"
    assert "must-not-leak" not in str(exc_info.value)
