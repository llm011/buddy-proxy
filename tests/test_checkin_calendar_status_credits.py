"""今日签到日历：已签状态积分与本机领取记录分开，不把异地签到显示成未知。"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
from pathlib import Path
from types import SimpleNamespace
import shutil
import subprocess

import pytest

from buddy_proxy.benefits import BenefitsManager, _signed_credit_sum


def _sum(status):
    return _signed_credit_sum(status)


def test_signed_credit_sum_only_counts_confirmed_signed_accounts():
    status = {"checked_in": True, "accounts": [
        {"index": 1, "checked_in": True, "daily_credit": 100},
        {"index": 2, "checked_in": True, "daily_credit": 200},
        {"index": 3, "checked_in": False, "claimable": True, "daily_credit": 100},
        {"index": 4, "error": "刷新失败"},
    ]}
    assert _sum(status) == 300


def test_signed_credit_sum_does_not_invent_unknown_amounts():
    assert _sum({"checked_in": True, "daily_credit": 0}) is None
    assert _sum({"checked_in": True, "query_failed": True, "daily_credit": 100}) is None
    assert _sum({"accounts": [{"checked_in": True, "error": "刷新失败"}]}) is None


def test_signed_credit_sum_single_account_uses_done_today():
    assert _sum({"done_today": True, "claimable": False, "daily_credit": 100}) == 100


def test_snapshot_today_uses_status_credits_without_changing_claim_history(tmp_path):
    from buddy_proxy.benefits import CheckinHistory

    today = dt.date.today().isoformat()
    CheckinHistory(tmp_path / "checkin.jsonl").append("codebuddy", ok=True, credits=500)

    class Provider:
        id = "codebuddy"
        name = "CodeBuddy"
        supports_checkin = True

        def checkin_status(self):
            return {
                "checked_in": True,
                "claimable": False,
                "accounts": [
                    {"checked_in": True, "daily_credit": 100},
                    {"checked_in": True, "daily_credit": 200},
                ],
            }

        def quota(self):
            return None

    state = SimpleNamespace(providers={"codebuddy": Provider()})
    manager = BenefitsManager(tmp_path / "checkin.jsonl", state)
    snapshot = asyncio.run(manager.snapshot())
    today_row = snapshot["calendar"][-1]
    assert today_row["date"] == today
    assert today_row["credits"] == {"codebuddy": 500}
    assert today_row["status_credits"] == {"codebuddy": 300}


def test_real_browser_checkin_layout_unknown_fold_and_status_credit():
    if not os.environ.get("BUDDY_PLAYWRIGHT_MODULE") or not os.environ.get("BUDDY_CHROME_PATH"):
        pytest.skip("set BUDDY_PLAYWRIGHT_MODULE and BUDDY_CHROME_PATH for offline Chrome checks")
    result = subprocess.run(
        ["node", str(Path(__file__).with_name("checkin_calendar_browser.cjs"))],
        capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    metrics = json.loads(result.stdout)
    assert metrics["first"] == "ck-hero"
    assert metrics["before"]["height"] == metrics["before"]["headHeight"] + metrics["before"]["cardFrame"]
    assert metrics["before"]["bodyDisplay"] == "none"
    assert metrics["after"]["bodyDisplay"] == "flex"
    assert "+300" in metrics["detail"] and "+500" not in metrics["detail"]
