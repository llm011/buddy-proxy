"""PAT explicit-session affinity regression tests; all upstreams are offline mocks."""
from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException

from buddy_proxy.core import load_balance as session
from buddy_proxy.core.load_balance import SESSION_KEY, extract_session_key
from buddy_proxy.trae import pat
from buddy_proxy.trae.pat import chat, models, pacing
from buddy_proxy.trae.pat_provider import TraePatProvider

OK = 'event: output\ndata: {"response":"ok"}\n\nevent: done\ndata: {}\n\n'


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("BUDDY_PROXY_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("TRAE_PAT_TOKEN_FILE", str(tmp_path / "tokens.json"))
    monkeypatch.setenv("TRAE_PAT_PLUS_GATEWAY", "https://offline.invalid")
    monkeypatch.setenv("TRAE_PAT_PACE_MAX_WAIT_S", "0")
    monkeypatch.setenv("TRAE_PAT_BEARER_PROFILES", json.dumps([
        {"id": "primary", "bearer": "b-primary", "priority": 0},
        {"id": "backup", "bearer": "b-backup", "priority": 1}]))
    monkeypatch.setattr(chat, "start_token_keeper", lambda: None)
    monkeypatch.setattr(pat, "_reload_pat_models", lambda: None)
    monkeypatch.setattr(pat, "PAT_MODELS", {"m": ("up-m", "cfg"), "other": ("up-other", "cfg")})
    monkeypatch.setattr(pat, "PAT_PLUS_MODELS", pat.PAT_MODELS)
    monkeypatch.setattr(pat, "PAT_MODEL_RATE_LIMITS", {})
    monkeypatch.setattr(pat, "_channel_exhausted", {})
    monkeypatch.setattr(pat, "_quota_code_hits", {})
    monkeypatch.setattr(pat, "_get_profile_credentials", lambda p, **_: pat.PatCredentials(
        "token", p.id, "machine", "device"))
    token = SESSION_KEY.set("")
    pacing._reset_for_tests()
    session.clear_sessions()
    yield
    SESSION_KEY.reset(token)
    pacing._reset_for_tests()
    session.clear_sessions()


@pytest.mark.parametrize("stream", [False, True])
def test_rotation_toggle_off_preserves_primary_and_on_rotates(monkeypatch, stream):
    calls, _, _ = install(monkeypatch)
    request(stream, "a", rotation=False)
    request(stream, "b", rotation=False)
    assert not session.session_router()._bindings
    request(stream, "a")
    request(stream, "b")
    request(stream, "a")
    assert calls == ["primary", "primary", "primary", "backup", "primary"]


def install(monkeypatch, *, failure=None):
    calls = []
    payloads = []
    failing = [failure]

    def post(_url, payload, cred, _stream):
        calls.append(cred.uid)
        payloads.append(json.loads(payload))
        if cred.uid == "primary" and failing[0]:
            return f'event: error\ndata: {{"code":{failing[0]}}}\n\n'
        return OK

    def source(url, payload, cred, _stop):
        raw = post(url, payload, cred, True)
        return iter(pat._parse_sse(raw))

    monkeypatch.setattr(pat, "_post_chat", post)
    monkeypatch.setattr(pat, "_stream_profile_events", source)
    return calls, payloads, failing


def selection(profiles, model):
    return session.session_router().select("traepat", SESSION_KEY.get(), profiles,
                                          model=model, account_id=lambda p: p.cache_key)


def request(stream, sid="s", model="m", rotation=True):
    token = SESSION_KEY.set(sid)
    try:
        return (list(pat.stream_pat_native([], model, session_rotation=rotation)) if stream
                else pat.send_pat_native([], model, False, session_rotation=rotation))
    finally:
        SESSION_KEY.reset(token)


@pytest.mark.parametrize("stream", [False, True])
def test_successful_failover_sticks_after_cooldown_recovers(monkeypatch, stream):
    calls, payloads, failing = install(monkeypatch, failure=4050)
    request(stream)
    assert calls == ["primary", "backup"]
    assert payloads[0] == payloads[1]  # upstream UUID generation remains unchanged
    failing[0] = None
    pacing._reset_for_tests()  # offline simulated recovery, not real runtime state
    request(not stream)
    request(stream, sid="different")
    request(stream, sid="s", model="other")
    request(stream, sid="")
    assert calls == ["primary", "backup", "backup", "backup", "primary", "primary"]
    assert payloads[2]["session_id"] != payloads[0]["session_id"]
    assert all(key[2] not in {"s", "different"} for key in session.session_router()._bindings)


@pytest.mark.parametrize("stream", [False, True])
def test_window_wait_prefers_bound_then_timeout_success_rebinds(monkeypatch, stream):
    monkeypatch.setattr(pat, "PAT_MODEL_RATE_LIMITS", {"m": (1, 0.03)})
    calls, _, _ = install(monkeypatch)
    request(stream)
    monkeypatch.setenv("TRAE_PAT_PACE_MAX_WAIT_S", "1")
    request(stream)
    assert calls == ["primary", "primary"]  # backup available but wait for primary
    monkeypatch.setenv("TRAE_PAT_PACE_MAX_WAIT_S", "0")
    request(stream)
    assert calls == ["primary", "primary", "backup"]
    pacing._reset_for_tests()
    request(stream)
    assert calls[-1] == "backup"


@pytest.mark.parametrize("stream", [False, True])
def test_ninth_works_tenth_is_paced(monkeypatch, stream):
    data = json.loads(models._MODEL_CONFIG_FILE.read_text())
    spec = next(m["rate_limit"] for m in data["models"]
                if m["id"] == "gpt-6.1-sol" and m["provider"] == "traepat")
    assert spec == {"requests": 9, "window_s": 75}
    monkeypatch.setattr(pat, "PAT_MODEL_RATE_LIMITS", {"m": models._parse_rate_limit(spec)})
    calls, _, _ = install(monkeypatch)
    for _ in range(9):
        request(stream)
    assert calls == ["primary"] * 9
    request(stream)
    assert calls == ["primary"] * 9 + ["backup"]


@pytest.mark.parametrize("code", [4008, 4031, 4227, 4050, 4051])
@pytest.mark.parametrize("stream", [False, True])
def test_safe_failure_success_binding(monkeypatch, stream, code):
    calls, _, failing = install(monkeypatch, failure=code)
    request(stream)
    failing[0] = None
    pacing._reset_for_tests()
    monkeypatch.setattr(chat, "_ordered_available_profiles", lambda _: pat.ensure_pat_config())
    request(stream)
    assert calls == ["primary", "backup", "backup"]


@pytest.mark.parametrize("stream", [False, True])
def test_failed_backup_does_not_rebind(monkeypatch, stream):
    install(monkeypatch)
    profiles = pat.ensure_pat_config()
    session_key = SESSION_KEY.set("s")
    binding = selection(profiles, "m")
    SESSION_KEY.reset(session_key)
    pacing.mark_rate_limited(profiles[0], "m")
    if stream:
        monkeypatch.setattr(pat, "_stream_profile_events", lambda *_: iter([
            ("output", {"response": "partial"}), ("error", {"code": 4050})]))
        request(stream)  # committed error cannot replay or bind a failed backup
    else:
        monkeypatch.setattr(pat, "_post_chat", lambda *_: 'event: error\ndata: {"code":3003}\n\n')
        request(stream)
    assert session.session_router()._bindings[binding.key][0] == profiles[0].cache_key
    pacing._reset_for_tests()
    calls, _, _ = install(monkeypatch)
    request(stream)
    assert calls == ["primary"]


def test_sticky_and_backup_share_wait_deadline(monkeypatch):
    install(monkeypatch)
    profiles = pat.ensure_pat_config()
    monkeypatch.setattr(pat, "PAT_MODEL_RATE_LIMITS", {"m": (1, 75)})
    for profile in profiles:
        assert pacing.try_reserve(profile, "m")
    deadlines = []

    def wait(_profiles, _model, _stop, *, deadline):
        deadlines.append(deadline)
        return False

    monkeypatch.setattr(chat, "wait_for_slot", wait)
    with pytest.raises(HTTPException) as caught:
        request(False)
    assert caught.value.status_code == 429
    assert len(deadlines) == 2
    assert deadlines[0] == deadlines[1]


def test_cancelled_sticky_stream_does_not_reserve(monkeypatch):
    calls, _, _ = install(monkeypatch)
    stop = threading.Event()
    stop.set()
    token = SESSION_KEY.set("s")
    try:
        assert list(pat.stream_pat_native([], "m", stop=stop)) == []
    finally:
        SESSION_KEY.reset(token)
    assert not calls
    assert not pacing._slots


def test_ttl_capacity_provider_model_and_thread_safety(monkeypatch):
    monkeypatch.setattr(session, "MAX_SESSIONS", 8)
    monkeypatch.setattr(session, "SESSION_TTL_S", 10)
    now = [100.0]
    monkeypatch.setattr(session.time, "monotonic", lambda: now[0])
    profiles = pat.ensure_pat_config()

    def bind(i):
        token = SESSION_KEY.set(f"sid-{i}")
        try:
            binding = selection(profiles, "m")
            binding.success(profiles[1])
            return binding
        finally:
            SESSION_KEY.reset(token)

    with ThreadPoolExecutor(max_workers=12) as pool:
        bindings = list(pool.map(bind, range(200)))
    assert len(session.session_router()._bindings) == 8
    assert all(k[0] == "traepat" and len(k[2]) == 64 for k in session.session_router()._bindings)
    now[0] += 11
    latest = bindings[-1]
    token = SESSION_KEY.set("sid-199")
    try:
        assert selection(profiles, "m").preferred == profiles[0].cache_key
    finally:
        SESSION_KEY.reset(token)
    assert latest.key in session.session_router()._bindings
    assert len(session.session_router()._bindings) == 1


@pytest.mark.parametrize("stream", [False, True])
def test_real_concurrent_late_primary_cannot_undo_backup(monkeypatch, stream):
    monkeypatch.setattr(pat, "PAT_MODEL_RATE_LIMITS", {"m": (1, 75)})
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def post(_url, _payload, cred, _stream):
        calls.append(cred.uid)
        if cred.uid == "primary":
            entered.set()
            assert release.wait(5)
        return OK

    monkeypatch.setattr(pat, "_post_chat", post)
    monkeypatch.setattr(pat, "_stream_profile_events", lambda url, payload, cred, stop:
                        iter(pat._parse_sse(post(url, payload, cred, True))))
    with ThreadPoolExecutor(max_workers=2) as pool:
        slow = pool.submit(request, stream)
        try:
            assert entered.wait(5)
            pool.submit(request, stream).result(5)
        finally:
            release.set()
        slow.result(5)
    pacing._reset_for_tests()
    request(stream)
    assert calls == ["primary", "backup", "backup"]


def test_late_primary_success_does_not_undo_successful_failover():
    profiles = pat.ensure_pat_config()
    token = SESSION_KEY.set("same")
    try:
        slow_primary = selection(profiles, "m")
        fast_backup = selection(profiles, "m")
        fast_backup.success(profiles[1])
        slow_primary.success(profiles[0])
        assert selection(profiles, "m").preferred == profiles[1].cache_key
    finally:
        SESSION_KEY.reset(token)


def test_concurrent_first_turns_claim_same_primary(monkeypatch):
    profiles = pat.ensure_pat_config()
    barrier = threading.Barrier(2)

    def claim():
        token = SESSION_KEY.set("same")
        try:
            barrier.wait()
            return selection(profiles, "m").preferred
        finally:
            SESSION_KEY.reset(token)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(lambda _: claim(), range(2))) == [profiles[0].cache_key] * 2


@pytest.mark.parametrize("stream", [False, True])
def test_provider_forward_propagates_session_context(monkeypatch, stream):
    calls, _, _ = install(monkeypatch)
    observed = []
    original = session.session_router().select

    def binding(*args, **kwargs):
        observed.append(SESSION_KEY.get())
        return original(*args, **kwargs)

    monkeypatch.setattr(session.session_router(), "select", binding)
    from types import SimpleNamespace
    from buddy_proxy.trae import pat_provider
    monkeypatch.setattr(pat_provider, "_lb_state",
                        lambda: SimpleNamespace(session_rotation={"traepat"}))

    async def run():
        token = SESSION_KEY.set(extract_session_key({"X-Session-ID": "provider-sid"}))
        try:
            response = await TraePatProvider().forward({
                "model": "m", "stream": stream,
                "messages": [{"role": "user", "content": "hi"}]}, "openai")
        finally:
            SESSION_KEY.reset(token)  # routes resets before StreamingResponse consumption
        if stream:
            async for _ in response.body_iterator:
                pass
        else:
            assert json.loads(response.body)["choices"][0]["message"]["content"] == "ok"

    asyncio.run(run())
    assert observed == ["provider-sid"]
    assert calls == ["primary"]
