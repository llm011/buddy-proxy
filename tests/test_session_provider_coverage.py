"""用户选号策略必须看最终候选池；真实账号身份供成功提交钩子使用。"""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.responses import JSONResponse

from buddy_proxy.core import load_balance as lb
from buddy_proxy.core.metrics import ACCOUNT_META


class SelectionReached(BaseException):
    """在第一次实际尝试前停止，保证测试不触网或凭据。"""


@pytest.fixture(autouse=True)
def isolated_context():
    lb.clear_sessions()
    token = ACCOUNT_META.set({})
    sid = lb.set_session_key("coverage-session")
    yield
    lb.reset_session_key(sid)
    ACCOUNT_META.reset(token)
    lb.clear_sessions()


def state_for(pid):
    return SimpleNamespace(session_rotation={pid}, load_balance=set(), disabled_accounts=set())


@pytest.mark.parametrize("enabled, expected", [(True, "a"), (False, "b")])
def test_antigravity_busy_primary_stays_sticky(monkeypatch, enabled, expected):
    from buddy_proxy.antigravity import provider as mod

    accounts = [SimpleNamespace(id="a"), SimpleNamespace(id="b")]
    state = state_for("antigravity")
    lb.reorder(state, "antigravity", accounts, model="upstream")
    if not enabled:
        state.session_rotation.clear()
    provider = mod.AntigravityProvider()
    provider._models = [{"id": "local", "upstream": "upstream"}]
    provider._model_by_id = {"local": provider._models[0]}
    monkeypatch.setattr(provider, "ensure_auth", lambda: None)
    monkeypatch.setattr(mod, "_lb_state", lambda: state)
    monkeypatch.setattr(mod.failover, "available_accounts", lambda **kw: accounts)
    monkeypatch.setattr(provider._rate_limiter, "pick_account_order", lambda pool: list(reversed(pool)))
    monkeypatch.setattr(provider, "_get_client", AsyncMock(return_value=object()))
    monkeypatch.setattr(mod, "ensure_account_token", lambda aid: ("dummy", {"project_id": "p"}))
    attempted = []

    async def acquire(aid, **kwargs):
        attempted.append(aid)
        raise SelectionReached

    monkeypatch.setattr(provider._rate_limiter, "acquire", acquire)
    with pytest.raises(SelectionReached):
        asyncio.run(provider.forward({"model": "local", "messages": []}, "openai"))
    assert attempted == [expected]


@pytest.mark.parametrize("pid", ["qoder", "qoderintl"])
def test_qoder_capability_filter_precedes_session_assignment(monkeypatch, pid):
    from buddy_proxy.qoder import provider as mod
    from buddy_proxy.qoder.intl_provider import QoderIntlProvider

    provider = mod.QoderProvider() if pid == "qoder" else QoderIntlProvider()
    accounts = [SimpleNamespace(id="unsupported"), SimpleNamespace(id="supported")]
    monkeypatch.setattr(mod, "_lb_state", lambda: state_for(pid))
    monkeypatch.setattr(mod.failover, "available_accounts", lambda *args: accounts)
    monkeypatch.setattr(provider, "resolve_model", lambda model: "upstream")
    monkeypatch.setattr(provider, "_account_supports", lambda model, aid: aid == "supported")
    seen = []
    real_reorder = lb.reorder

    def reorder(state, provider_id, pool, **kwargs):
        seen.append((provider_id, [a.id for a in pool]))
        return real_reorder(state, provider_id, pool, **kwargs)

    monkeypatch.setattr(mod.lb_mod, "reorder", reorder)

    def stop(aid):
        assert aid == "supported"
        raise SelectionReached

    monkeypatch.setattr(mod, "ensure_account_token", stop)
    with pytest.raises(SelectionReached):
        asyncio.run(provider.forward({"model": "local"}, "openai"))
    assert seen == [(pid, ["supported"])]


@pytest.mark.parametrize("pid", ["trae", "traeintl"])
def test_trae_entitlement_filter_precedes_session_assignment(monkeypatch, pid):
    from buddy_proxy.trae import provider as mod
    from buddy_proxy.trae.intl_provider import TraeIntlProvider

    provider = mod.TraeProvider() if pid == "trae" else TraeIntlProvider()
    accounts = [SimpleNamespace(id="unsupported"), SimpleNamespace(id="supported")]
    monkeypatch.setattr(mod, "_lb_state", lambda: state_for(pid))
    monkeypatch.setattr(mod.failover, "available_accounts", lambda *args: accounts)
    monkeypatch.setattr(mod, "_debug_dump", lambda *args, **kwargs: None)
    monkeypatch.setattr(mod, "_model_overflow_recently", lambda model: False)
    monkeypatch.setattr(mod, "_entitlement_skipped", lambda aid, model: aid == "unsupported")
    monkeypatch.setattr(provider, "_max_inject", lambda model: False)
    monkeypatch.setattr(provider, "_uses_native_mode", lambda: False)
    seen = []
    real_reorder = lb.reorder

    def reorder(state, provider_id, pool, **kwargs):
        seen.append((provider_id, [a.id for a in pool]))
        return real_reorder(state, provider_id, pool, **kwargs)

    monkeypatch.setattr(mod.lb_mod, "reorder", reorder)
    monkeypatch.setattr(provider, "_forward_once", AsyncMock(return_value=JSONResponse({"ok": True})))
    response = asyncio.run(provider.forward({"model": "auto", "messages": [{"role": "user", "content": "hi"}]}, "openai"))
    assert response.status_code == 200
    assert seen == [(pid, ["supported"])]
    assert ACCOUNT_META.get()["account"] == "supported"


@pytest.mark.parametrize("enabled, expected", [(False, ["key-a"] * 3), (True, ["key-a", "key-b", "key-a"])])
def test_runninghub_session_rotation_polls_with_submit_key(monkeypatch, enabled, expected):
    from buddy_proxy.runninghub import provider as mod

    state = state_for("runninghub")
    if not enabled:
        state.session_rotation.clear()
    monkeypatch.setattr(mod, "get_state", lambda: state)
    monkeypatch.setattr(mod, "get_active_accounts", lambda: [
        {"account_id": "web-only", "email": "example", "password": "dummy"},
        {"account_id": "a", "api_key": "key-a"},
        {"account_id": "b", "api_key": "key-b"},
    ])
    provider = mod.RunningHubProvider()
    submitted = []
    polled = []

    async def submit(key, endpoint, payload):
        submitted.append(key)
        return {"taskId": "task"}

    async def wait(key, task_id, model, interval, deadline):
        polled.append(key)
        return JSONResponse({"ok": True})

    monkeypatch.setattr(mod, "submit_task", submit)
    monkeypatch.setattr(provider, "_wait_non_stream", wait)
    for sid in ["one", "two", "one"]:
        token = lb.set_session_key(sid)
        try:
            response = asyncio.run(provider.forward({"model": "runninghub/text-to-image", "messages": [{"role": "user", "content": "hi"}]}))
        finally:
            lb.reset_session_key(token)
        assert response.status_code == 200
        assert ACCOUNT_META.get()["account"] == ("a" if submitted[-1] == "key-a" else "b")
    assert submitted == expected
    assert polled == submitted


def test_runninghub_failed_submit_does_not_commit_backup(monkeypatch):
    from buddy_proxy.runninghub import provider as mod

    monkeypatch.setattr(mod, "get_state", lambda: state_for("runninghub"))
    monkeypatch.setattr(mod, "get_active_accounts", lambda: [{"account_id": "a", "api_key": "key-a"}, {"account_id": "b", "api_key": "key-b"}])
    provider = mod.RunningHubProvider()
    monkeypatch.setattr(mod, "submit_task", AsyncMock(side_effect=mod.RunningHubError("rejected", status_code=429)))
    response = asyncio.run(provider.forward({"model": "runninghub/text-to-image", "messages": [{"role": "user", "content": "hi"}]}))
    assert response.status_code == 429
    selection = ACCOUNT_META.get()["_session_selection"]
    assert selection.preferred == "a"
    assert mod.submit_task.await_count == 1


def test_kiro_failover_records_actual_final_account(monkeypatch):
    from buddy_proxy.kiro import provider as mod

    accounts = [SimpleNamespace(id="a", region="us-east-1", label="a"), SimpleNamespace(id="b", region="us-east-1", label="b")]
    provider = mod.KiroProvider()
    monkeypatch.setattr(mod.creds, "list_accounts", lambda: accounts)
    monkeypatch.setattr(mod, "_lb_state", lambda: state_for("kiro"))
    monkeypatch.setattr(mod, "_chat_to_kiro", lambda *args: {})
    monkeypatch.setattr(provider, "_token_for", AsyncMock(return_value=("dummy", {})))
    responses = [httpx.Response(402), httpx.Response(200)]
    monkeypatch.setattr(provider, "_post_chat", AsyncMock(side_effect=responses))
    monkeypatch.setattr(provider, "_respond", AsyncMock(return_value=JSONResponse({"ok": True})))
    response = asyncio.run(provider.forward({"model": "local"}, "openai"))
    assert response.status_code == 200
    assert ACCOUNT_META.get()["account"] == "b"


def test_pat_panel_has_rotation_and_uses_snapshot_when_quota_missing():
    source = (Path(__file__).parents[1] / "src/buddy_proxy/web/static/benefits_panels.js").read_text()
    assert "providerSessionRotationToggle('traepat', groups.size > 1)" in source
    assert "providerSessionRotationToggle('traepat', (r.accounts || []).length > 1)" in source


@pytest.mark.parametrize("status", ["SUCCESS", "FAILED", "TIMEOUT", "QUERY_ERROR"])
def test_runninghub_stream_captures_key_and_explicit_success(monkeypatch, status):
    from buddy_proxy.runninghub import provider as mod

    monkeypatch.setattr(mod, "get_state", lambda: state_for("runninghub"))
    monkeypatch.setattr(mod, "get_active_accounts", lambda: [{"account_id": "a", "api_key": "key-a"}])
    monkeypatch.setattr(mod, "submit_task", AsyncMock(return_value={"taskId": "task-a"}))
    if status == "QUERY_ERROR":
        query = AsyncMock(side_effect=mod.RunningHubError("query failed"))
    else:
        query = AsyncMock(return_value={"status": "RUNNING" if status == "TIMEOUT" else status})
    monkeypatch.setattr(mod, "query_task", query)
    if status == "TIMEOUT":
        monkeypatch.setenv("RUNNINGHUB_MAX_WAIT", "0")
    provider = mod.RunningHubProvider()
    holder = ACCOUNT_META.get()

    async def run():
        response = await provider.forward({"model": "runninghub/text-to-image", "stream": True, "messages": [{"role": "user", "content": "hi"}]})
        assert holder["_session_success"] is False
        # 模拟 HTTP 路由返回后上下文清空；生成器必须使用创建时捕获的账号与 holder。
        token = ACCOUNT_META.set({})
        try:
            pieces = [chunk async for chunk in response.body_iterator]
        finally:
            ACCOUNT_META.reset(token)
        assert "data: [DONE]" in pieces[-1]

    asyncio.run(run())
    query.assert_awaited_once_with("key-a", "task-a")
    assert holder["_session_success"] is (status == "SUCCESS")


def test_runninghub_registered_provider_can_save_session_option(monkeypatch):
    from buddy_proxy.web.ui import settings_api as mod

    state = SimpleNamespace(providers={"runninghub": object()}, disabled_providers=set(), load_balance=set(), session_rotation=set())
    monkeypatch.setattr(mod, "get_state", lambda: state)
    monkeypatch.setattr(mod, "_ensure_local", lambda request: None)
    monkeypatch.setattr(mod.settings_mod, "save_settings", lambda update: update)
    request = SimpleNamespace(json=AsyncMock(return_value={"session_rotation": {"runninghub": True}}))
    response = asyncio.run(mod.ui_settings_post(request))
    assert response["ok"] is True
    assert state.session_rotation == {"runninghub"}


@pytest.mark.skipif(shutil.which("node") is None, reason="需要 node 验证实际 UI 渲染")
def test_real_ui_session_only_controls_and_runninghub_api_count():
    static = Path(__file__).parents[1] / "src/buddy_proxy/web/static"
    helper = (static / "benefits_accounts.js").read_text()
    runninghub = (static / "benefits_runninghub.js").read_text()
    stub = r'''
class Element {
  constructor() { this.dataset = {}; this.innerHTML = ''; this.textContent = ''; }
  querySelector(s) { return CHILDREN[s] || null; }
  querySelectorAll() { return []; }
  addEventListener() {}
}
const PANEL = new Element();
const CHILDREN = {};
for (const id of ['rh-queue-body','rh-queue-count','rh-workflows-body','rh-accounts-body',
 'rh-gift-loop-tag','rh-wf-import-btn','rh-queue-refresh','rh-queue-archived','rh-queue-clear',
 'rh-claim-all-btn','rh-import-btn','rh-refresh-all-btn','rh-session-routing']) CHILDREN['#'+id] = new Element();
globalThis.window = globalThis;
globalThis.document = {getElementById(id) { return id === 'runninghub-page-box' ? PANEL : null; },
 createElement() { return new Element(); }, head: {appendChild() {}}};
function esc(s) { return String(s); }
let ACCOUNTS = [{account_id:'a', masked_key:'a***'}, {account_id:'b',masked_key:'b***'},
 {account_id:'web-only'}, {account_id:'banned',masked_key:'z***',banned:true}];
globalThis.fetch = async path => ({ok:true, async json() {
 if(path.includes('/accounts')) return {accounts:ACCOUNTS};
 if(path.includes('/workflows')) return {workflows:[]};
 if(path.includes('/daily-gift')) return {gift:{accounts:{}}};
 if(path.includes('/tasks')) return {tasks:[]};
 throw new Error(path);
}});
'''
    action = r'''
(async () => {
 const only = providerSessionRotationToggle('traepat', true);
 const both = providerLoadBalanceToggle('kimi', true);
 await renderRunningHubPanel();
 const multi = CHILDREN['#rh-session-routing'].innerHTML;
 ACCOUNTS = [{account_id:'a',masked_key:'a***'}, {account_id:'web-only'}];
 await renderRunningHubPanel();
 console.log(JSON.stringify({only,both,multi,single:CHILDREN['#rh-session-routing'].innerHTML}));
})().catch(e => { console.error(e); process.exit(1); });
'''
    result = subprocess.run(["node", "-e", stub + helper + runninghub + action], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout.strip())
    rotation = 'data-lb-kind="rotation"'
    balance = 'data-lb-kind="balance"'
    assert rotation in data["only"] and balance not in data["only"]
    assert rotation in data["multi"] and balance not in data["multi"]
    assert rotation in data["both"] and balance in data["both"]
    assert data["single"] == ""
    index = (static / "index.html").read_text()
    assert index.index('src="/ui/benefits_accounts.js"') < index.index('src="/ui/benefits_runninghub.js"')
