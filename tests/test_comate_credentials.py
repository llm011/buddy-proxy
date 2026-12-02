"""Comate 凭据发现、持久化和脱敏测试（完全离线）。"""

from __future__ import annotations

import json
import os
import stat
from types import SimpleNamespace

from buddy_proxy.comate import credentials


SECRET = "license-SECRET-请勿输出"


def _clear_env(monkeypatch):
    monkeypatch.delenv("COMATE_LICENSE", raising=False)


def test_env_has_priority_and_does_not_write(monkeypatch, tmp_path):
    monkeypatch.setenv("BUDDY_COMATE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("COMATE_LICENSE", SECRET)
    cred = credentials.discover()
    assert cred is not None and cred.license == SECRET
    assert cred.source == "env"
    assert cred.account_id == credentials.account_id_for(SECRET)
    assert not (tmp_path / "state").exists()


def test_saved_account_precedes_cli_and_contains_no_secret_in_index(monkeypatch, tmp_path):
    _clear_env(monkeypatch)
    monkeypatch.setenv("BUDDY_COMATE_STATE_DIR", str(tmp_path / "state"))
    ref = credentials.save_license(SECRET, "工作账号")
    monkeypatch.setattr(credentials, "_cli_login", lambda: None)
    cred = credentials.discover()
    assert cred is not None and cred.account_id == ref.id
    path = credentials.comate_state_dir() / f"{ref.id}.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert SECRET not in (credentials.comate_state_dir() / "index.json").read_text()
    listed = credentials.list_accounts()
    assert len(listed) == 1 and listed[0].display_name == "工作账号"
    assert SECRET not in repr(listed)


def test_discovery_appends_new_account_and_env_is_deduplicated(monkeypatch, tmp_path):
    _clear_env(monkeypatch)
    monkeypatch.setenv("BUDDY_COMATE_STATE_DIR", str(tmp_path / "state"))
    first = credentials.save_license(SECRET, "旧账号")
    second = credentials.ComateCredential(license="second-license-secret", source="cli")
    monkeypatch.setattr(credentials, "_cli_login", lambda: second)
    accounts = credentials.available_accounts()
    assert [a.id for a in accounts][:1] == [first.id] and len(accounts) == 2
    assert credentials.available_accounts() == accounts, "同 License 重发现不能追加重复账号"
    monkeypatch.setenv("COMATE_LICENSE", SECRET)
    assert [a.account_id for a in credentials.candidates()] == [first.id, accounts[1].id]
    assert not credentials.load_account(accounts[1].id).source == "env"


def test_cli_discovery_is_migrated_to_private_account_store(monkeypatch, tmp_path):
    _clear_env(monkeypatch)
    monkeypatch.setenv("BUDDY_COMATE_STATE_DIR", str(tmp_path / "state"))
    home = tmp_path / "home"
    (home / ".comate").mkdir(parents=True)
    (home / ".comate" / "cli-login.json").write_text(
        json.dumps({"license": SECRET, "displayName": "CLI 用户"}))
    monkeypatch.setattr(credentials.Path, "home", classmethod(lambda cls: home))
    cred = credentials.discover()
    assert cred is not None and cred.source == "cli"
    files = list((tmp_path / "state").glob("*.json"))
    cred_file = next(p for p in files if p.name != "index.json")
    assert stat.S_IMODE(cred_file.stat().st_mode) == 0o600
    assert credentials.discover().display_name == "CLI 用户"


def test_zulu_pid_json_and_shell_quoted_license(monkeypatch, tmp_path):
    _clear_env(monkeypatch)
    monkeypatch.setenv("BUDDY_COMATE_STATE_DIR", str(tmp_path / "state"))
    home = tmp_path / "home"
    (home / ".comate").mkdir(parents=True)
    (home / ".comate" / "zulu-serve.pid").write_text(
        json.dumps({"pid": 51962, "port": 8190, "startedAt": 1}))
    monkeypatch.setattr(credentials.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(credentials, "_cli_login", lambda: None)
    seen = []

    def fake_ps(argv, **kwargs):
        seen.append(argv)
        return SimpleNamespace(returncode=0,
                               stdout="/Applications/Comate.app/Contents/Frameworks/Comate Helper "
                                      "(Plugin).app/Contents/MacOS/Comate Helper (Plugin) "
                                      "/Applications/Comate.app/zulu serve "
                                      "--license 'license-SECRET-请勿输出' --port 8190\n")

    monkeypatch.setattr(credentials.subprocess, "run", fake_ps)
    cred = credentials.discover()
    assert cred is not None and cred.license == SECRET and cred.source == "zulu"
    assert seen[0][1:4] == ["-p", "51962", "-o"]
    assert SECRET not in repr(credentials.describe_state())
    assert json.loads(credentials.describe_state()["account_id"].join(["\"", "\""])) == cred.account_id


def test_zulu_pid_legacy_plain_number(monkeypatch, tmp_path):
    assert (tmp_path / "pid").write_text("123\n") == 4
    assert credentials._zulu_pid(tmp_path / "pid") == 123
    (tmp_path / "bad").write_text('{"port":8190}')
    assert credentials._zulu_pid(tmp_path / "bad") is None


def test_missing_credential_hint_and_health_are_actionable_and_redacted(monkeypatch, tmp_path):
    _clear_env(monkeypatch)
    monkeypatch.setenv("BUDDY_COMATE_STATE_DIR", str(tmp_path / "empty"))
    monkeypatch.setattr(credentials, "_cli_login", lambda: None)
    monkeypatch.setattr(credentials, "_zulu_process", lambda: None)
    state = credentials.describe_state()
    assert not state["ready"]
    assert "Comate" in state["hint"] and "zulu login" in state["hint"]
    assert "COMATE_LICENSE" in state["hint"]
