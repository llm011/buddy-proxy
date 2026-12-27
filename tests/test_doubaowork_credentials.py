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


# ---------------------------------------------------------------------------
# 昵称自动拉取 / 别名 / 顺位 / 日志显示名
# ---------------------------------------------------------------------------


def test_parse_passport_nickname_prefers_nickname_then_screen_name():
    assert credentials.parse_passport_nickname(
        {"code": 0, "data": {"nickname": "阿宾", "screen_name": "凌艺宾"}}) == "阿宾"
    assert credentials.parse_passport_nickname(
        {"code": 0, "data": {"screen_name": "凌艺宾"}}) == "凌艺宾"
    assert credentials.parse_passport_nickname(
        {"code": 0, "data": {"nickname": "  ", "screen_name": "jason"}}) == "jason"


def test_parse_passport_nickname_ignores_business_error_code():
    # 失效账号业务码非 0（如 710012001）：拿不到昵称，不能误当成功
    assert credentials.parse_passport_nickname(
        {"code": 710012001, "data": {"screen_name": "x"}}) == ""
    assert credentials.parse_passport_nickname({"code": 0, "data": {}}) == ""
    assert credentials.parse_passport_nickname(None) == ""
    assert credentials.parse_passport_nickname({"code": 0, "data": "oops"}) == ""


def test_refresh_nickname_writes_nickname_and_keeps_alias(monkeypatch):
    credentials.save_account(credentials.Account(
        uid="u1", sessionid="sid", imported_at=1, alias="我的备注", nickname=""))
    monkeypatch.setattr(credentials, "fetch_account_nickname", lambda acc, timeout=10.0: "凌艺宾")
    acc, status = credentials.refresh_nickname(credentials.load_account("u1"))
    assert status == "ok" and acc is not None
    saved = credentials.load_account("u1")
    assert saved.nickname == "凌艺宾"
    assert saved.alias == "我的备注", "拉昵称不能覆盖用户自定义别名"
    assert saved.display_name == "我的备注"


def test_refresh_nickname_failure_does_not_overwrite_existing(monkeypatch):
    credentials.save_account(credentials.Account(
        uid="u1", sessionid="sid", imported_at=1, nickname="凌艺宾"))
    monkeypatch.setattr(credentials, "fetch_account_nickname", lambda acc, timeout=10.0: "")
    acc, status = credentials.refresh_nickname(credentials.load_account("u1"))
    assert status == "failed"
    assert credentials.load_account("u1").nickname == "凌艺宾"


def test_import_cookie_fills_nickname_best_effort(monkeypatch):
    monkeypatch.setattr(credentials, "fetch_account_nickname", lambda acc, timeout=10.0: "jason")
    res = credentials.import_from_cookie_header("sessionid=abc; ttwid=tw", uid="uid-nick")
    assert res["ok"] is True and res["nickname"] == "jason"
    saved = credentials.load_account("uid-nick")
    assert saved.nickname == "jason"
    # 重新导入（已有昵称）不会重复打接口、也不会被空结果清掉
    calls = []
    monkeypatch.setattr(credentials, "fetch_account_nickname",
                        lambda acc, timeout=10.0: calls.append(acc.uid) or "")
    res2 = credentials.import_from_cookie_header("sessionid=abc2", uid="uid-nick")
    assert res2["ok"] is True and res2["nickname"] == "jason"
    assert calls == []
    assert credentials.load_account("uid-nick").nickname == "jason"


def test_import_local_state_fills_nickname_for_missing_only(tmp_path, monkeypatch):
    fake_file = tmp_path / "Local State"
    fake_file.write_text(json.dumps({
        "saman": {"local_storage_app_for_web": json.dumps({
            "x-tt-multi-sids": "uidA%3AsidA%7CuidB%3AsidB"})},
    }), encoding="utf-8")
    monkeypatch.setattr(credentials, "_LOCAL_STATE_CANDIDATES", (fake_file,))
    # uidA 已有昵称+别名：不覆盖也不重复拉；uidB 没有：补拉
    credentials.save_account(credentials.Account(
        uid="uidA", sessionid="old", imported_at=1, nickname="旧昵称", alias="别名A"))
    seen = []
    monkeypatch.setattr(credentials, "fetch_account_nickname",
                        lambda acc, timeout=10.0: seen.append(acc.uid) or "新昵称B")
    result = credentials.import_from_local_state()
    assert result["imported"] == 1 and result["updated"] == 1
    assert seen == ["uidB"]
    a = credentials.load_account("uidA")
    assert a.nickname == "旧昵称" and a.alias == "别名A"
    assert credentials.load_account("uidB").nickname == "新昵称B"


def test_import_cookie_survives_nickname_network_failure(monkeypatch):
    def boom(acc, timeout=10.0):
        raise RuntimeError("network down")
    monkeypatch.setattr(credentials, "fetch_account_nickname", boom)
    res = credentials.import_from_cookie_header("sessionid=abc", uid="uid-boom")
    assert res["ok"] is True
    assert credentials.load_account("uid-boom") is not None


def test_display_name_priority_alias_nickname_tail():
    acc = credentials.Account(uid="2553529766254206", sessionid="s", nickname="jason")
    assert acc.display_name == "jason"
    acc.alias = "工作号"
    assert acc.display_name == "工作号"
    bare = credentials.Account(uid="2553529766254206", sessionid="s")
    assert bare.display_name == "豆包工作 #254206"


def test_reorder_accounts_persists_order_and_survives_rename():
    for i, uid in enumerate(("u1", "u2", "u3"), 1):
        credentials.save_account(credentials.Account(
            uid=uid, sessionid="s", imported_at=float(i)))
    assert [a.uid for a in credentials.list_accounts()] == ["u1", "u2", "u3"]
    ordered = credentials.reorder_accounts(["u3", "u1", "u2"])
    assert [a.uid for a in ordered] == ["u3", "u1", "u2"]
    # 重命名/写昵称不打乱顺位
    credentials.rename_account("u2", "第二个")
    credentials.set_nickname("u1", "宾")
    assert [a.uid for a in credentials.list_accounts()] == ["u3", "u1", "u2"]
    # 重新导入（只更新 cookie）也不打乱顺位
    credentials.save_account(credentials.load_account("u1"))
    assert [a.uid for a in credentials.list_accounts()] == ["u3", "u1", "u2"]
    # 非法顺序报 ValueError
    import pytest as _pt
    with _pt.raises(ValueError):
        credentials.reorder_accounts(["u1", "u1", "u2"])
    with _pt.raises(ValueError):
        credentials.reorder_accounts(["u1", "u2"])


def test_rename_account_and_set_nickname_are_independent():
    credentials.save_account(credentials.Account(uid="u1", sessionid="s", imported_at=1))
    credentials.rename_account("u1", "  我的别名  ")
    credentials.set_nickname("u1", "官方昵称")
    acc = credentials.load_account("u1")
    assert acc.alias == "我的别名" and acc.nickname == "官方昵称"
    assert acc.display_name == "我的别名"
    # 清空别名回退到昵称
    credentials.rename_account("u1", "")
    assert credentials.load_account("u1").display_name == "官方昵称"
    with pytest.raises(ValueError):
        credentials.rename_account("missing", "x")


def test_accounts_status_contract_for_account_names(monkeypatch):
    from buddy_proxy.core import account_names

    credentials.save_account(credentials.Account(
        uid="2553529766254206", sessionid="s", imported_at=1, nickname="jason",
        alias="", expires_at=time.time() + 86400))
    credentials.save_account(credentials.Account(
        uid="2490874153145003", sessionid="s", imported_at=2, nickname="凌艺宾",
        alias="主号", expires_at=time.time() + 86400))
    status = credentials.accounts_status()
    assert status["enabled"] is True
    assert [a["id"] for a in status["accounts"]] == ["2553529766254206", "2490874153145003"]
    assert "sessionid" not in json.dumps(status)
    account_names.reset_cache()
    name_map = account_names.account_name_map(sources=("doubaowork.credentials",))
    assert name_map["2553529766254206"] == "jason"
    assert name_map["2490874153145003"] == "主号"


def test_refresh_all_nicknames_skips_disabled_and_reports_failures(monkeypatch):
    now = time.time()
    credentials.save_account(credentials.Account(
        uid="ok1", sessionid="s", imported_at=1, expires_at=now + 86400))
    credentials.save_account(credentials.Account(
        uid="dead", sessionid="s", imported_at=2, expires_at=now + 86400,
        disabled=True, disabled_reason="login_required"))
    seen = []
    monkeypatch.setattr(credentials, "fetch_account_nickname", lambda acc, timeout=10.0: (
        seen.append(acc.uid) or "名字"))
    result = credentials.refresh_all_nicknames()
    assert seen == ["ok1"], "失效账号不应被刷新（避免反复打上游）"
    assert result["updated"] == ["ok1"]
    assert result["failed"] == []
    assert credentials.load_account("ok1").nickname == "名字"
    assert credentials.load_account("dead").nickname == ""
    # 失败如实记录
    monkeypatch.setattr(credentials, "fetch_account_nickname", lambda acc, timeout=10.0: "")
    result = credentials.refresh_all_nicknames()
    assert result["updated"] == [] and result["failed"] == [{"id": "ok1", "reason": "failed"}]
    assert credentials.load_account("ok1").nickname == "名字"


def test_maybe_fill_nickname_bg_throttles(monkeypatch):
    monkeypatch.setattr(credentials, "_NICKNAME_ATTEMPTED", {})
    credentials.save_account(credentials.Account(uid="u1", sessionid="s", imported_at=1))
    calls = []
    monkeypatch.setattr(credentials, "refresh_nickname",
                        lambda acc, timeout=10.0: calls.append(acc.uid) or (acc, "ok"))
    acc = credentials.load_account("u1")
    assert credentials.maybe_fill_nickname_bg(acc) is True
    deadline = time.time() + 2
    while not calls and time.time() < deadline:
        time.sleep(0.01)
    assert calls == ["u1"]
    # 1 小时内第二次不再发起
    assert credentials.maybe_fill_nickname_bg(credentials.load_account("u1")) is False
