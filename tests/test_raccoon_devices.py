"""raccoon 设备台账：客户端 id 与上游记录 id 必须严格分开。

2026-11-30 真实故障：``_remember_device_id`` 把上游回的 ``data.device_id``
（58 字符记录 id）写进 cred 的 ``device_id``，而 ``_device_id_for`` 又优先读它
去填 ``client_device_id``。从第二次请求起就在发错的值，上游判
``trusted=false / reason=device_session_mismatch``，最终演成 200108/200109
「用一阵就被禁」。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from buddy_proxy.raccoon import devices


@pytest.fixture()
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("RACCOON_STATE_DIR", str(tmp_path))
    yield tmp_path


def test_derive_is_stable_and_only_needs_account_id(state_dir):
    a = devices.derive_client_id("acct-1")
    assert a == devices.derive_client_id("acct-1")
    assert len(a) == devices.CLIENT_ID_LEN
    assert a != devices.derive_client_id("acct-2")


def test_client_id_never_reads_cred_field(state_dir):
    """台账为空时必须回派生值——不能去读 cred 里可能被污染的值。"""
    account = "acct-x"
    # 台账为空
    assert devices.client_id_for(account) == devices.derive_client_id(account)


def test_record_bind_prefers_recorded_client_id(state_dir):
    account = "acct-x"
    devices.record_bind(account, client_id="mychosenid", record_id="devLONG" * 8)
    assert devices.client_id_for(account) == "mychosenid"
    entry = devices.get(account)
    # 上游记录 id 单独保存，绝不能顶替 client id
    assert entry["record_id"].startswith("devLONG")
    assert entry["client_id"] == "mychosenid"


def test_candidate_order_history_then_derived(state_dir):
    account = "acct-x"
    devices.record_bind(account, client_id="first-id")
    devices.record_bind(account, client_id="second-id")
    cands = devices.candidate_client_ids(account)
    assert cands[0] == "second-id", "最近成功的优先"
    assert "first-id" in cands, "更早成功的也要能回退"
    assert devices.derive_client_id(account) in cands, "当前代派生值必须兜底"
    assert len(cands) == len(set(cands)), "不能有重复"


def test_candidates_are_not_a_single_value(state_dir):
    """候选必须真的有多条可选。

    2026-12-01 线上发现：``history`` 有七八条，去重后全是同一个稳定值，
    ``candidate_client_ids`` 退化成单元素列表——「回退到上一个候选」等于
    什么也没做，换码逻辑形同虚设。
    """
    account = "acct-x"
    old = devices.derive_client_id(account)
    devices.record_bind(account, client_id=old)
    devices.mark_client_id_rejected(account, old)
    assert devices.rotate_generation(account, now=1000.0) == 1
    cands = devices.candidate_client_ids(account)
    assert cands[0] == devices.derive_client_id(account, 1), "换码后新码必须优先"
    assert len(cands) == 2, "只有旧码和新码，不偷偷把未来代际也试一遍"
    assert len(cands) == len(set(cands))


def test_generation_zero_keeps_historical_value(state_dir):
    """升级不能让已有账号被动换码——0 代必须与历史实现逐字节相同。"""
    import hashlib

    account = "acct-x"
    legacy = hashlib.sha256(f"raccoon-device:{account}".encode()).hexdigest()[:32]
    assert devices.derive_client_id(account) == legacy
    assert devices.derive_client_id(account, 0) == legacy
    assert devices.derive_client_id(account, 1) != legacy


def test_rotate_generation_moves_to_new_code(state_dir):
    account = "acct-x"
    gen = devices.rotate_generation(account, now=1000.0)
    assert gen == 1
    assert devices.generation_for(account) == 1
    assert devices.derive_client_id(
        account, 1) in devices.candidate_client_ids(account)


def test_rotate_generation_respects_cooldown(state_dir):
    """换码有冷却：短时间内连续换码与「反复绑定」同样是异常信号。"""
    account = "acct-x"
    assert devices.rotate_generation(account, now=1000.0) == 1
    assert devices.rotate_generation(account, now=1000.0 + 60) is None
    later = 1000.0 + devices.ROTATE_MIN_INTERVAL_S + 1
    assert devices.rotate_generation(account, now=later) == 2


def test_rotate_generation_stops_at_cap(state_dir):
    account = "acct-x"
    now = 1000.0
    for expected in range(1, devices.MAX_GENERATION + 1):
        assert devices.rotate_generation(account, now=now) == expected
        now += devices.ROTATE_MIN_INTERVAL_S + 1
    assert devices.rotate_generation(account, now=now) is None, "到上限不能再换"


def test_rejected_bound_code_is_not_sent_back(state_dir):
    """拒绝码必须退出聊天/签到出站值，不能只在候选列表里沉底。"""
    account = "acct-x"
    old = devices.derive_client_id(account)
    devices.record_bind(account, client_id=old)
    assert devices.client_id_for(account) == old
    devices.mark_client_id_rejected(account, old)
    assert devices.client_id_for(account) == "", "唯一码被拒时不能明知故犯再发"
    assert devices.rotate_generation(account, now=1000.0) == 1
    assert devices.client_id_for(account) == devices.derive_client_id(account, 1)


def test_only_explicit_device_mismatch_triggers_rotation(state_dir):
    account = "acct-x"
    old = devices.derive_client_id(account)
    devices.record_bind(account, client_id=old)
    devices.mark_client_id_rejected(account, old)
    assert devices.should_rotate(account) is True
    for status, detail in ((401, "session expired"), (429, "200109"),
                           (400, "param client_device_id empty")):
        assert devices.is_device_mismatch_response(status, detail) is False
    assert devices.is_device_mismatch_response(
        400, "param device_session_mismatch invalid") is True


def test_is_suspicious_matches_upstream_signals(state_dir):
    """``device_session_mismatch`` 的三个上游信号都要认。"""
    assert devices.is_suspicious({"trusted_device": {"trusted": False}}) is True
    assert devices.is_suspicious({"trusted_device": {"needs_bind": True}}) is True
    assert devices.is_suspicious(
        {"trusted_device": {"reason": "device_session_mismatch"}}) is True
    assert devices.is_suspicious(
        {"trusted_device": {"device_bind_state": "suspicious"}}) is True
    assert devices.is_suspicious({"device_bind_state": "suspicious"}) is True
    # 正常
    assert devices.is_suspicious(
        {"trusted_device": {"trusted": True, "needs_bind": False,
                            "device_bind_state": "bound"}}) is False
    assert devices.is_suspicious({}) is False


def test_rejects_overlong_client_id(state_dir):
    account = "acct-x"
    devices.record_bind(account, client_id="x" * 200)
    assert devices.get(account) == {}, "超长 id 不能入账（上游 varchar(64)）"


def test_ledger_is_atomic_and_readable(state_dir):
    devices.record_bind("a", client_id="c1", record_id="r1")
    raw = json.loads((state_dir / "devices.json").read_text(encoding="utf-8"))
    assert raw["version"] == 1
    assert raw["accounts"]["a"]["client_id"] == "c1"


def test_corrupt_ledger_does_not_raise(state_dir):
    (state_dir / "devices.json").write_text("{not json", encoding="utf-8")
    assert devices.get("a") == {}
    assert devices.client_id_for("a") == devices.derive_client_id("a")


def test_clear_removes_account(state_dir):
    devices.record_bind("a", client_id="c1")
    devices.clear("a")
    assert devices.get("a") == {}


def test_history_is_bounded(state_dir):
    for i in range(devices._HISTORY_LIMIT + 5):
        devices.record_bind("a", client_id=f"id-{i}")
    hist = devices.get("a")["history"]
    assert len(hist) == devices._HISTORY_LIMIT
    assert hist[-1]["client_id"] == f"id-{devices._HISTORY_LIMIT + 4}"


def test_rejected_client_id_sinks_to_end(state_dir):
    """被上游拒过的 client_id 要排到候选末尾。

    2026-11-30 02:39 实测：连续几次 bind 就把账号打成 ``429 200109``——上游把
    「反复绑定」直接当非官方客户端行为。所以失败的候选必须沉底，别每轮都先试它。
    """
    account = "acct-x"
    devices.record_bind(account, client_id="good-id")
    devices.mark_client_id_rejected(account, "good-id")
    cands = devices.candidate_client_ids(account)
    assert "good-id" in cands
    assert cands.index("good-id") > 0, "被拒过的不能排第一"
    # 派生值应当先于被拒的试试
    assert cands[0] == devices.derive_client_id(account)


def test_mark_rejected_does_not_change_client_id(state_dir):
    """记拒绝不能动主字段——主字段只由成功绑定更新。"""
    account = "acct-x"
    devices.record_bind(account, client_id="kept")
    devices.mark_client_id_rejected(account, "kept")
    assert devices.get(account)["client_id"] == "kept"


def test_chat_device_header_never_uses_upstream_record_id(state_dir, monkeypatch):
    """绑定修好还不够：实际聊天头也必须绕开 cred 里的 record_id。"""
    import buddy_proxy.raccoon.provider as P

    account = "acct-x"
    record_id = "dev660e" + "x" * 53
    devices.record_bind(account, client_id="bound-client", record_id=record_id)
    monkeypatch.setattr(P, "load_account_cred", lambda _aid: {"device_id": record_id})

    assert P._device_id_for(account) == "bound-client"


def test_read_and_write_throttles_are_independent():
    """复查（读）与绑定（写）必须分开限频，不能互相吞掉。

    早先两个都放在函数开头，结果：30 分钟复查到期 → 又撞上 60 分钟写限频
    → 实际 60 分钟才复查一次，复查间隔被写间隔吃掉，信任失效最多滞后一小时。
    读 ``user_info`` 是廉价的、不触发风控的；只有 ``bind`` 是写操作。
    """
    import buddy_proxy.raccoon.provider as P

    assert P._BOUND_RECHECK_S < P._BIND_MIN_INTERVAL_S, (
        "复查窗口必须比写窗口短，否则一定被吞掉")
    assert P._BOUND_RECHECK_S >= 900, "复查太勤会多打上游"
    assert P._BIND_MIN_INTERVAL_S >= 1800, (
        "绑定太勤会被判 200109（实测连续几次 bind 就把号打封）")


def test_bind_write_time_is_persisted_across_restart(state_dir):
    """「已下发 bind」的时刻必须落盘。

    2026-12-02 复盘：写节流只在 ``provider._bind_last_write`` 内存里，重启即
    清零，重启后的第一条请求就会再绑一次设备；而上游把短时间内反复绑定当
    非官方客户端行为（2026-11-30 实测几次 bind 就打成 200109）。台账里没有
    这个字段时，测试会在下面第一次断言就红。
    """
    account = "acct-bind"
    assert devices.last_bind_write_at(account) == 0.0

    devices.mark_bind_write(account, at=1234.0)
    assert devices.last_bind_write_at(account) == 1234.0

    # 读的是台账文件而不是内存：进程重启后 provider 走的就是这条路径
    ledger = json.loads((state_dir / "devices.json").read_text())
    assert ledger["accounts"][account]["last_bind_write_at"] == 1234.0

    # 删号/重置要把这个字段一起清掉，否则新号会继承旧号的节流窗口
    devices.reset_generation(account)
    assert devices.last_bind_write_at(account) == 0.0
