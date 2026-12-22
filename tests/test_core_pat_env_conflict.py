"""TRAE PAT 环境变量/.env 遮蔽诊断的离线契约测试。

这些测试不访问网络、不读取真实 ~/.buddy-proxy；所有输入都通过显式
``env`` / ``dotenv_path`` / ``state_path`` 注入。
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

import pytest

from buddy_proxy.core.pat_env_conflict import (
    DOTENV_PREFER_ENV,
    PROFILES_ENV,
    format_source_summary,
    inspect_profile_sources,
    profile_cache_key,
    read_dotenv_key,
    redact_profile_source,
    sanitize_display_value,
)


def _profile(profile_id: str, *, secret: str | None = None,
             cloud_ide_token: str | None = None) -> dict[str, object]:
    item: dict[str, object] = {"id": profile_id}
    if secret is not None:
        item["bearer"] = secret
    if cloud_ide_token is not None:
        item["cloud_ide_token"] = cloud_ide_token
    return item


def _write_dotenv(path, profiles: list[dict[str, object]] | str) -> object:
    raw = profiles if isinstance(profiles, str) else json.dumps(profiles, ensure_ascii=False)
    path.write_text(f"{PROFILES_ENV}={raw}\n", encoding="utf-8")
    return path


def _write_state(path, profiles: list[dict[str, object]], *, credentialed: bool) -> object:
    keys: dict[str, dict[str, object]] = {}
    for profile in profiles:
        key = profile_cache_key(profile)
        assert key is not None
        entry: dict[str, object] = {"device_id": f"device-{key}", "machine_id": "machine"}
        if credentialed:
            entry["cloud_ide_token"] = profile.get("cloud_ide_token") or profile.get("bearer")
            entry["uid"] = f"uid-{key}"
        keys[key] = entry
    path.write_text(json.dumps({"version": 1, "profiles": keys}), encoding="utf-8")
    return path


def test_real_incident_shape_detects_high_confidence_shadowing(tmp_path):
    env_profiles = [
        _profile("backup", secret="ENV-FIXTURE-BEARER-BACKUP-SECRET"),
        _profile("primary", secret="ENV-FIXTURE-BEARER-PRIMARY-SECRET"),
    ]
    dot_profiles = [
        _profile(f"real-{index:02d}", cloud_ide_token=f"REAL-CLOUD-TOKEN-{index}-SECRET")
        for index in range(11)
    ]
    dotenv_path = _write_dotenv(tmp_path / ".env", dot_profiles)
    state_path = _write_state(
        tmp_path / "trae_pat_token.json", env_profiles + dot_profiles, credentialed=False
    )
    # 上面的 helper 对所有 profile 都写无凭据条目；真实场景里 .env key 应有凭据，
    # 因此单独补齐 dotenv 对应 state 条目。
    state_doc = json.loads(state_path.read_text("utf-8"))
    for profile in dot_profiles:
        key = profile_cache_key(profile)
        state_doc["profiles"][key]["cloud_ide_token"] = profile["cloud_ide_token"]
    state_path.write_text(json.dumps(state_doc), encoding="utf-8")

    report = inspect_profile_sources(
        env={PROFILES_ENV: json.dumps(env_profiles)},
        dotenv_path=dotenv_path,
        state_path=state_path,
    )

    conflict = report["conflict"]
    assert conflict is not None
    assert conflict["code"] == "env_override_conflict"
    assert conflict["severity"] == "warning"
    assert conflict["confidence"] == "high"
    assert conflict["active_source"] == "env"
    assert conflict["identity_basis"] == "ids"
    assert conflict["env_source"]["ids"] == ["backup", "primary"]
    assert conflict["dotenv_source"]["count"] == 11
    assert conflict["dotenv_source"]["ids"][0] == "real-00"
    assert conflict["recovery_command"] == f"env -u {PROFILES_ENV} ./buddy restart"
    assert conflict["dotenv_prefer_command"] == f"{DOTENV_PREFER_ENV}=1 ./buddy restart"

    state = conflict["state_corroboration"]
    assert state["env_credential_keys"] == 0
    assert state["dotenv_credential_keys"] == 11
    assert state["env_cache_keys_in_state"] == 2
    assert state["dotenv_cache_keys_in_state"] == 11

    serialized = json.dumps(report, ensure_ascii=False)
    for secret in (
        "ENV-FIXTURE-BEARER-BACKUP-SECRET",
        "ENV-FIXTURE-BEARER-PRIMARY-SECRET",
        "REAL-CLOUD-TOKEN-00-SECRET",
    ):
        assert secret not in serialized


def test_same_explicit_ids_allow_token_rotation_override(tmp_path):
    env_profiles = [_profile("primary", secret="rotated-env-bearer")]
    dot_profiles = [_profile("primary", cloud_ide_token="stable-dot-token")]
    dotenv_path = _write_dotenv(tmp_path / ".env", dot_profiles)

    report = inspect_profile_sources(
        env={PROFILES_ENV: json.dumps(env_profiles)},
        dotenv_path=dotenv_path,
        state_path=tmp_path / "state.json",
    )

    assert report["active_source"] == "env"
    assert report["conflict"] is None


def test_explicit_ids_differ_even_when_cache_keys_match(tmp_path):
    env_profiles = [_profile("old-id", secret="same-credential-secret")]
    dot_profiles = [_profile("new-id", secret="same-credential-secret")]
    dotenv_path = _write_dotenv(tmp_path / ".env", dot_profiles)

    conflict = inspect_profile_sources(
        env={PROFILES_ENV: json.dumps(env_profiles)},
        dotenv_path=dotenv_path,
    )["conflict"]

    assert conflict is not None
    assert conflict["identity_basis"] == "ids"
    assert conflict["env_source"]["cache_keys"] == conflict["dotenv_source"]["cache_keys"]
    assert conflict["env_source"]["ids"] == ["old-id"]
    assert conflict["dotenv_source"]["ids"] == ["new-id"]


def test_missing_ids_use_cache_key_identity(tmp_path):
    same_key = inspect_profile_sources(
        env={PROFILES_ENV: json.dumps([{"bearer": "same-secret"}])},
        dotenv_path=_write_dotenv(
            tmp_path / "same.env", [{"bearer": "same-secret"}]
        ),
    )
    assert same_key["conflict"] is None

    different = inspect_profile_sources(
        env={PROFILES_ENV: json.dumps([{"bearer": "env-secret"}])},
        dotenv_path=_write_dotenv(
            tmp_path / "different.env", [{"bearer": "dot-secret"}]
        ),
    )
    assert different["conflict"] is not None
    assert different["conflict"]["identity_basis"] == "cache_keys"


def test_invalid_env_json_falls_back_to_valid_dotenv(tmp_path):
    dotenv_path = _write_dotenv(
        tmp_path / ".env", [_profile("real", secret="dot-good")]
    )
    report = inspect_profile_sources(
        env={PROFILES_ENV: "["},
        dotenv_path=dotenv_path,
    )

    assert report["active_source"] == "dotenv"
    assert report["env_source"]["valid"] is False
    assert report["env_source"]["error_type"] == "json_decode"
    assert report["conflict"] is None


def test_only_one_source_does_not_conflict(tmp_path):
    env_only = inspect_profile_sources(
        env={PROFILES_ENV: json.dumps([_profile("a", secret="a")])},
        dotenv_path=tmp_path / "missing.env",
    )
    assert env_only["active_source"] == "env"
    assert env_only["conflict"] is None

    dot_only = inspect_profile_sources(
        env={},
        dotenv_path=_write_dotenv(tmp_path / ".env", [_profile("a", secret="a")]),
    )
    assert dot_only["active_source"] == "dotenv"
    assert dot_only["conflict"] is None


@pytest.mark.parametrize("truthy", ["1", "true", "TRUE", "yes", "on", " On "])
def test_dotenv_prefer_truthy_switches_active_source(tmp_path, truthy):
    dotenv_path = _write_dotenv(
        tmp_path / ".env", [_profile("dot", secret="dot-secret")]
    )
    report = inspect_profile_sources(
        env={
            PROFILES_ENV: json.dumps([_profile("env", secret="env-secret")]),
            DOTENV_PREFER_ENV: truthy,
        },
        dotenv_path=dotenv_path,
    )

    assert report["dotenv_prefer"] is True
    assert report["active_source"] == "dotenv"
    assert report["conflict"] is None


@pytest.mark.parametrize("falsy", ["0", "false", "no", "off", ""])
def test_dotenv_prefer_falsy_keeps_env_priority(tmp_path, falsy):
    dotenv_path = _write_dotenv(
        tmp_path / ".env", [_profile("dot", secret="dot-secret")]
    )
    report = inspect_profile_sources(
        env={
            PROFILES_ENV: json.dumps([_profile("env", secret="env-secret")]),
            DOTENV_PREFER_ENV: falsy,
        },
        dotenv_path=dotenv_path,
    )

    assert report["dotenv_prefer"] is False
    assert report["active_source"] == "env"
    assert report["conflict"] is not None


@pytest.mark.parametrize("credential_field", ["cloud_ide_token", "token", "access_token"])
def test_state_credential_fields_are_recognized_without_leaking(tmp_path, credential_field):
    env_profile = _profile("env", secret="env-secret")
    dot_profile = _profile("dot", secret="dot-secret")
    state_path = tmp_path / "state.json"
    state_key = profile_cache_key(dot_profile)
    state_path.write_text(
        json.dumps(
            {
                "profiles": {
                    profile_cache_key(env_profile): {"device_id": "orphan"},
                    state_key: {credential_field: "STATE-SECRET-VALUE"},
                }
            }
        ),
        encoding="utf-8",
    )

    report = inspect_profile_sources(
        env={PROFILES_ENV: json.dumps([env_profile])},
        dotenv_path=_write_dotenv(tmp_path / ".env", [dot_profile]),
        state_path=state_path,
    )

    state = report["conflict"]["state_corroboration"]
    assert state["env_credential_keys"] == 0
    assert state["dotenv_credential_keys"] == 1
    assert "STATE-SECRET-VALUE" not in json.dumps(report)


def test_duplicate_dotenv_keys_follow_loading_semantics(tmp_path):
    dotenv_path = tmp_path / ".env"
    first = json.dumps([_profile("first", secret="first-secret")])
    second = json.dumps([_profile("second", secret="second-secret")])
    dotenv_path.write_text(
        f"{PROFILES_ENV}={first}\n{PROFILES_ENV}={second}\n", encoding="utf-8"
    )

    # 默认加载：两份都合法时第一个声明生效。
    assert read_dotenv_key(dotenv_path) == first
    default_report = inspect_profile_sources(env={}, dotenv_path=dotenv_path)
    assert default_report["dotenv_source"]["ids"] == ["first"]

    # opt-in override：最后一个声明生效。
    assert read_dotenv_key(dotenv_path, prefer=True) == second
    prefer_report = inspect_profile_sources(
        env={DOTENV_PREFER_ENV: "1"}, dotenv_path=dotenv_path
    )
    assert prefer_report["dotenv_source"]["ids"] == ["second"]


def test_duplicate_dotenv_key_recovers_when_first_is_bad(tmp_path):
    dotenv_path = tmp_path / ".env"
    good = json.dumps([_profile("good", secret="good-secret")])
    dotenv_path.write_text(
        f"{PROFILES_ENV}=not-json\n{PROFILES_ENV}={good}\n", encoding="utf-8"
    )

    # 与 _load_dotenv 的坏值反超一致：第一份坏、第二份好时，有效 .env 值是好值。
    assert read_dotenv_key(dotenv_path) == good


def test_redact_keeps_none_contract_while_summary_uses_dash():
    source = redact_profile_source(json.dumps([{"id": "no-cred"}]))

    # JSON/doctor 结构化契约仍需区分“没有指纹”和空字符串。
    assert source["ids"] == ["no-cred"]
    assert source["cache_keys"] == [None]

    text = format_source_summary(source, "env")
    assert "ids=no-cred" in text
    assert "cache_keys=-" in text
    assert "None" not in text


@pytest.mark.parametrize("raw", ["[1]", "[null]", '["s"]', "[[]]"])
def test_format_source_summary_tolerates_unusable_entries(raw):
    source = redact_profile_source(raw)

    text = format_source_summary(source, "env")

    assert "None" not in text
    assert "ids=-" in text
    assert "cache_keys=-" in text
    assert "\n" not in text
    assert "\r" not in text


def test_format_source_summary_fills_generated_id_for_empty_object():
    source = redact_profile_source("[{}]")

    assert source["ids"] == ["profile-0"]
    assert source["cache_keys"] == [None]

    text = format_source_summary(source, "env")
    assert "ids=profile-0" in text
    assert "cache_keys=-" in text
    assert "None" not in text


def test_format_source_summary_escapes_log_forging_control_chars():
    forged_id = "good-id\n2026-01-01 00:00:00 [ERROR] forged-ZZH3CANARY-7q"
    source = redact_profile_source(
        json.dumps([{"id": forged_id, "bearer": "fake-bearer-secret"}])
    )

    text = format_source_summary(source, "env")

    assert "\n" not in text
    assert "\r" not in text
    assert "\t" not in text
    assert "\\n2026-01-01 00:00:00 [ERROR] forged-ZZH3CANARY-7q" in text


def test_sanitize_display_value_escapes_controls_and_limits_length():
    assert sanitize_display_value("a\tb\x1bc") == "a\\tb\\x1bc"
    assert sanitize_display_value(None) == "-"

    limited = sanitize_display_value("a" * 200)
    assert limited == "a" * 120 + "..."


def test_help_survives_unusable_env_profile(tmp_path):
    repo_root = pathlib.Path(__file__).resolve().parents[1]
    env = {key: value for key, value in os.environ.items() if key != PROFILES_ENV}
    env[PROFILES_ENV] = json.dumps([{"id": "x"}])
    env.pop("TRAE_PAT_TOKEN_FILE", None)
    env.pop(DOTENV_PREFER_ENV, None)
    env["HOME"] = str(tmp_path)
    env["BUDDY_PROXY_STATE_DIR"] = str(tmp_path / "state")
    python_path = str(repo_root / "src")
    if env.get("PYTHONPATH"):
        python_path += os.pathsep + env["PYTHONPATH"]
    env["PYTHONPATH"] = python_path

    result = subprocess.run(
        [sys.executable, "-m", "buddy_proxy", "--help"],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "Traceback" not in result.stderr
