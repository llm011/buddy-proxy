import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from buddy_proxy.core import context_calibration, context_guard as guard


@pytest.fixture(autouse=True)
def isolated():
    guard.reset_cache()
    yield
    guard.reset_cache()


def check(raw=1000, provider="a", model="m", protocol="chat"):
    return guard.preflight({"raw_tokens": raw}, provider, model, protocol, 1100)


def train(n, actual=800):
    for _ in range(n):
        guard.observe(check(), actual)


def test_measurement_and_safe_snapshot():
    body = {"messages": [{"content": "私密"}], "tools": [{"args": "secret"}],
            "system": "abc", "prompt": "xyz", "input": [1], "tool_choice": "auto",
            "response_format": {"type": "json_object"}}
    lengths = {f"{k}_length": len(json.dumps(v, ensure_ascii=False)) for k, v in body.items()}
    measured = guard.measure_body(body)
    assert measured == dict(lengths, message_count=1, raw_tokens=sum(lengths.values()) // 3 + 1)
    assert guard.estimate_body_tokens(body) == measured["raw_tokens"]
    snapshot = guard.preflight({**measured, **body}, "p", "m", "chat", None)
    encoded = json.dumps(snapshot, ensure_ascii=False, allow_nan=False)
    assert "私密" not in encoded and "secret" not in encoded
    assert snapshot["window"] is None and snapshot["input_budget"] == 0
    assert guard.measure_body({})["raw_tokens"] == 0


def test_shadow_then_active_isolated_by_group():
    train(29)
    assert check()["phase"] == "cold"
    train(1)
    for i in range(10):
        c = check()
        assert (c["phase"], c["samples"], c["shadow_tokens"]) == ("shadow", 30 + i, 900)
        assert c["estimated_tokens"] == c["raw_tokens"] > c["input_budget"]
        guard.observe(json.loads(json.dumps(c)), 800)
    c = check()
    assert c["phase"] == "active" and c["factor"] == 0.9
    assert c["estimated_tokens"] == 900 <= c["input_budget"] == 968
    assert check(1001)["estimated_tokens"] == 901
    for other in (check(provider="b"), check(model="n"), check(protocol="other"), check(5000)):
        assert other["estimated_tokens"] == other["raw_tokens"] and other["samples"] == 0


@pytest.mark.parametrize("n", [30, 39, 40, 100])
def test_underestimate_and_explicit_reset_drop_inflight(n):
    train(n)
    stale = check()
    guard.observe(check(), 901)
    assert check()["samples"] == 0
    guard.observe(stale, 800)
    assert check()["samples"] == 0
    train(40)
    stale = check()
    guard.reset_calibration(stale)
    assert check()["phase"] == "cold"
    guard.observe(stale, 800)
    assert check()["samples"] == 0


def test_nearest_rank_clamp_and_rolling_limit():
    train(28)
    train(1, 900)
    train(1, 3000)
    assert check()["factor"] == 0.99
    train(10)
    assert check()["estimated_tokens"] == 990
    train(110)
    assert check()["samples"] == 100 and check()["estimated_tokens"] == 900
    guard.reset_calibration(check())
    train(40, 1400)
    assert check()["estimated_tokens"] == 1500


def test_concurrent_cold_responses_do_not_validate_shadow():
    pending = [check() for _ in range(60)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(guard.observe, pending, [800] * len(pending)))
    assert check()["samples"] == 60 and check()["shadow_samples"] == 0
    train(9)
    assert check()["phase"] == "shadow"
    train(1)
    assert check()["phase"] == "active"


def test_invalid_usage_and_eviction(monkeypatch):
    monkeypatch.setattr(context_calibration, "_MAX_GROUPS", 2)
    for invalid in (None, 0, -1, True, 1.1, "10"):
        guard.observe(check(), invalid)
    assert check()["samples"] == 0
    stale = check()
    train(1)
    check(provider="b")
    check(provider="c")
    assert check()["samples"] == 0
    guard.observe(stale, 800)
    assert check()["samples"] == 0
