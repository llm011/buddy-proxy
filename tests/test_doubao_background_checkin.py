from __future__ import annotations

import asyncio
from types import SimpleNamespace

from buddy_proxy import benefits as benefits_mod
from buddy_proxy.benefits import BenefitsManager


class NewSignatureProvider:
    supports_checkin = True

    def __init__(self) -> None:
        self.kwargs: dict[str, object] | None = None

    def checkin_status(self):
        return {"checked_in": False, "claimable": True}

    def checkin_claim(self, **kwargs):
        self.kwargs = kwargs
        return {"message": "ok"}


class OldSignatureProvider:
    supports_checkin = True

    def __init__(self) -> None:
        self.called = False

    def checkin_status(self):
        return {"checked_in": False, "claimable": True}

    def checkin_claim(self):
        self.called = True
        return {"message": "ok"}


def _manager(tmp_path, provider):
    state = SimpleNamespace(providers={"doubao": provider}, disabled_providers=set())
    return BenefitsManager(tmp_path / "checkin.jsonl", state)


def test_claim_inner_passes_allow_launch_to_new_provider(tmp_path):
    provider = NewSignatureProvider()
    manager = _manager(tmp_path, provider)
    asyncio.run(manager._claim_and_record_inner("doubao", provider, allow_launch=False))
    assert provider.kwargs == {"allow_launch": False}


def test_claim_inner_does_not_pass_kwarg_to_old_provider(tmp_path):
    provider = OldSignatureProvider()
    manager = _manager(tmp_path, provider)
    asyncio.run(manager._claim_and_record_inner("old", provider, allow_launch=False))
    assert provider.called is True


def test_auto_tick_claims_without_launching(tmp_path, monkeypatch):
    provider = NewSignatureProvider()
    manager = _manager(tmp_path, provider)
    calls: list[dict[str, object]] = []

    async def fake_claim(pid, prov, *, allow_launch=True):
        calls.append({"pid": pid, "allow_launch": allow_launch})
        return {"ok": True}

    monkeypatch.setattr(benefits_mod, "read_checkin_settings", lambda: {
        "auto_checkin": True,
        "checkin_time": "00:00",
    })
    monkeypatch.setattr(manager, "_claim_and_record", fake_claim)
    manager._startup_seen.add("doubao")
    asyncio.run(manager._tick())
    assert calls == [{"pid": "doubao", "allow_launch": False}]
