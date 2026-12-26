"""豆包工作纯 HTTP 渠道：凭据账号池（credentials）单测。

全部在临时 ``BUDDY_PROXY_STATE_DIR`` 下跑，不碰真实 ~/.buddy-proxy。
"""

from __future__ import annotations

import json
import time

import pytest

from buddy_proxy.doubaowork import credentials


@pytest.fixture(autouse=True)
def _state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("BUDDY_PROXY_STATE_DIR", str(tmp_path))
    yield tmp_path


def _write_local_state(tmp_path, multi_sids: str) -> None:
    """在临时 HOME 下伪造一个 Doubao Local State 文件。"""
    path = tmp_path / "Library" / "Application Support" / "DoubaoWork"
    path.mkdir(parents=True, exist_ok=True)
    (path / "Local State").write_text(json.dumps({
        "saman": {"local_storage_app_for_web": json.dumps({"x-tt-multi-sids": multi_sids})},
        "aha": {"device": {"device_id": "3506796878367920", "install_id": "3506796878372016"}},
    }), encoding="utf-8")


def test_parse_multi_sids_urlencoded_pipe():
    raw = "2490874153145003%3Aaaa%7C2553529766254206%3Abbb%7C2490874153145003%3Accc"
    assert credentials.parse_multi_sids(raw) == [
        ("2490874153145003", "aaa"),
        ("2553529766254206", "bbb"),
    ]


def test_parse_multi_sids_plain_and_empty():
    assert credentials.parse_multi_sids("1:s1|2:s2") == [("1", "s1"), ("2", "s2")]
    assert credentials.parse_multi_sids("") == []
    assert credentials.parse_multi_sids("garbage") == []


def test_save_load_list_roundtrip():
    acc = credentials.Account(
        uid="2490874153145003", sessionid="sid-1", sessionid_ss="sid-1",
        device_id="1234567890", expires_at=time.time() + 60 * 86400,
        imported_at=time.time(), source="test",
        extra={"ttwid": "tw", "odin_tt": "od"},
    )
    credentials.save_account(acc)
    loaded = credentials.load_account("2490874153145003")
    assert loaded is not None and loaded.sessionid == "sid-1"
    assert loaded.extra == {"ttwid": "tw", "odin_tt": "od"}
    assert [a.uid for a in credentials.list_accounts()] == ["2490874153145003"]
    # 落盘 0600，不暴露 cookie 到 public_view
    import stat
    f = credentials.accounts_dir() / "2490874153145003.json"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    view = loaded.public_view()
    assert "sessionid" not in json.dumps(view)
    assert view["uid_tail"] == "145003"


def test_expired_and_disabled_accounts_are_not_usable():
    now = time.time()
    credentials.save_account(credentials.Account(
        uid="u-expired", sessionid="a", expires_at=now - 10, imported_at=1,
    ))
    credentials.save_account(credentials.Account(
        uid="u-ok", sessionid="b", expires_at=now + 86400, imported_at=2,
    ))
    assert [a.uid for a in credentials.usable_accounts()] == ["u-ok"]
    credentials.mark_disabled("u-ok", "login_required")
    assert credentials.usable_accounts() == []
    credentials.mark_ok("u-ok")
    assert [a.uid for a in credentials.usable_accounts()] == ["u-ok"]


def test_cooldown_and_pick_skips_it():
    credentials.save_account(credentials.Account(uid="u1", sessionid="s", imported_at=1))
    credentials.mark_cooldown("u1", 60)
    assert credentials.usable_accounts() == []
    assert credentials.pick_account() is None
    acc = credentials.load_account("u1")
    assert acc.cooldown_until > time.time()


def test_pick_account_exclude():
    credentials.save_account(credentials.Account(uid="u1", sessionid="s1", imported_at=1))
    credentials.save_account(credentials.Account(uid="u2", sessionid="s2", imported_at=2))
    assert credentials.pick_account().uid == "u1"
    assert credentials.pick_account(exclude={"u1"}).uid == "u2"
    assert credentials.pick_account(exclude={"u1", "u2"}) is None


def test_import_from_local_state_creates_accounts(tmp_path, monkeypatch):
    # 让 credentials 的 Local State 候选路径指向临时目录
    fake_file = tmp_path / "Local State"
    fake_file.write_text(json.dumps({
        "saman": {"local_storage_app_for_web": json.dumps({
            "x-tt-multi-sids": "uid1%3Asid1%7Cuid2%3Asid2",
        })},
    }), encoding="utf-8")
    monkeypatch.setattr(credentials, "_LOCAL_STATE_CANDIDATES", (fake_file,))
    result = credentials.import_from_local_state()
    assert result["imported"] == 2
    assert result["accounts"] == ["uid1", "uid2"]
    accounts = credentials.list_accounts()
    assert {a.sessionid for a in accounts} == {"sid1", "sid2"}
    # 默认 60 天有效期
    assert all(a.days_left and 59 < a.days_left <= 60 for a in accounts)
    # 每个账号稳定派生 device_id
    assert all(a.device_id.isdigit() and len(a.device_id) == 16 for a in accounts)


def test_import_from_local_state_merges_cdp_device_cookies(tmp_path, monkeypatch):
    fake_file = tmp_path / "Local State"
    fake_file.write_text(json.dumps({
        "saman": {"local_storage_app_for_web": json.dumps({"x-tt-multi-sids": "uid1%3Asid1"})},
    }), encoding="utf-8")
    monkeypatch.setattr(credentials, "_LOCAL_STATE_CANDIDATES", (fake_file,))
    cdp_cookies = [
        {"name": "sessionid", "value": "sid1", "domain": ".doubao.com", "expires": 1800000000},
        {"name": "sessionid_ss", "value": "sid1ss", "domain": ".doubao.com", "expires": 1800000000},
        {"name": "ttwid", "value": "tw-value", "domain": ".doubao.com", "expires": 1800000000},
        {"name": "odin_tt", "value": "odin-value", "domain": ".doubao.com", "expires": 1800000000},
        {"name": "passport_csrf_token", "value": "csrf", "domain": ".doubao.com"},
        {"name": "sessionid", "value": "other-sid", "domain": ".doubao.com"},  # 不匹配 uid1
    ]
    result = credentials.import_from_local_state(cdp_cookies=cdp_cookies)
    assert result["imported"] == 1
    acc = credentials.load_account("uid1")
    assert acc.sessionid_ss == "sid1ss"
    assert acc.extra["ttwid"] == "tw-value"
    assert acc.extra["odin_tt"] == "odin-value"
    assert acc.extra["passport_csrf_token"] == "csrf"
    assert acc.expires_at == pytest.approx(1800000000)
    # cookie_header 里 sessionid 打头 + 设备 cookie 都在
    hdr = acc.cookie_header()
    assert hdr.startswith("sessionid=sid1; sessionid_ss=sid1ss")
    assert "ttwid=tw-value" in hdr


def test_import_from_local_state_no_state_returns_error(tmp_path, monkeypatch):
    monkeypatch.setattr(credentials, "_LOCAL_STATE_CANDIDATES", (tmp_path / "nope",))
    result = credentials.import_from_local_state()
    assert result["imported"] == 0 and result.get("error")


def test_import_from_cookie_header_manual():
    res = credentials.import_from_cookie_header(
        "sessionid=abc123; ttwid=tw; passport_csrf_token=csrf", uid="uid-manual"
    )
    assert res["ok"] is True and res["uid"] == "uid-manual"
    acc = credentials.load_account("uid-manual")
    assert acc.sessionid == "abc123"
    assert acc.extra == {"ttwid": "tw", "passport_csrf_token": "csrf"}


def test_import_from_cookie_header_rejects_missing_sessionid():
    res = credentials.import_from_cookie_header("ttwid=tw", uid="u1")
    assert res["ok"] is False


def test_import_from_cookie_header_derives_uid_from_uid_tt():
    res = credentials.import_from_cookie_header("sessionid=abc; uid_tt=999")
    assert res["ok"] is True and res["uid"] == "999"


def test_parse_cookie_header():
    assert credentials.parse_cookie_header("a=1; b=2; c=") == {"a": "1", "b": "2", "c": ""}


def test_pool_summary_counts_expiring():
    now = time.time()
    credentials.save_account(credentials.Account(
        uid="soon", sessionid="s", expires_at=now + 2 * 86400, imported_at=1,
    ))
    credentials.save_account(credentials.Account(
        uid="later", sessionid="s", expires_at=now + 50 * 86400, imported_at=2,
    ))
    summary = credentials.pool_summary()
    assert summary["accounts"] == 2
    assert summary["usable"] == 2
    assert summary["expiring_soon"] == 1
    assert all("sessionid" not in json.dumps(it) for it in summary["items"])
