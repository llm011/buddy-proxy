"""豆包 campaign v3 签到单测；全部使用假 CDP，不起 App、不连端口。"""
from __future__ import annotations

import json
import logging
import threading
import time

import pytest

from buddy_proxy.doubao import checkin as doubao_checkin
from buddy_proxy.doubao.cdp_client import CDPDoubaoClient
from buddy_proxy.doubao.provider import DoubaoProvider


class FakeSocket:
    def __init__(self):
        self.commands: list[tuple[str, dict]] = []
        self.closed = False
        self.href = doubao_checkin._PAGE_URL

    def cmd(self, method, params, timeout=20.0):
        self.commands.append((method, params))
        expression = params.get("expression", "")
        if "fetch(" in expression:
            return {"result": {"result": {"value": {"http": 500, "body": ""}}}}
        if expression == "location.href":
            return {"result": {"result": {"value": self.href}}}
        if expression == "document.readyState":
            return {"result": {"result": {"value": "complete"}}}
        if "performance.getEntriesByType" in expression:
            # 模拟页面 JS 已执行 delete('msToken') / delete('a_bogus') 后的结果。
            assert "url.searchParams.delete('msToken')" in expression
            assert "url.searchParams.delete('a_bogus')" in expression
            return {"result": {"result": {"value":
                "?aid=1044603&device_id=test-device&web_id=test-web&web_tab_id=test-tab"}}}
        if "getBoundingClientRect" in expression:
            return {"result": {"result": {"value": {"x": 320, "y": 180}}}}
        return {"result": {"result": {"value": None}}}

    def close(self):
        self.closed = True


class FakeClient:
    """按页面 fetch 的真实 URL + POST body 回放，另记录共享 target 命令。"""

    def __init__(self, responses=None, *, ready=True, existing_page=True):
        self.responses = responses or {}
        self.ready = ready
        self.existing_page = existing_page
        self.port = 9223
        self._ws_lock = threading.Lock()
        self._ws = self
        self._login_state: bool | None = None
        self._sockets: list[FakeSocket] = []
        self.created_targets = 0
        self.closed_targets: list[str] = []
        self.commands: list[str] = []
        self.requests: list[tuple[str, dict]] = []
        self.clicks = 0
        self.page_options: list[dict] = []
        self.target = {
            "id": "user-signin", "type": "webview", "url": doubao_checkin._PAGE_URL,
            "webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/page/user-signin",
        }

    @property
    def is_ready(self):
        return self.ready

    def login_state_sync(self, timeout=15.0):
        response = self.responses.get("POST /chat/completion", (0, ""))
        http, payload = response
        body = payload if isinstance(payload, str) else json.dumps(payload)
        data = None
        try:
            data = json.loads(body) if body else None
        except ValueError:
            pass
        return doubao_checkin.login_state_from_probe(http, data, body)

    def _fetch_targets(self):
        targets = [self.target] if self.existing_page else []
        targets.extend({"id": f"new-{i}", "type": "page",
                        "url": doubao_checkin._PAGE_URL,
                        "webSocketDebuggerUrl": f"ws://127.0.0.1:9223/devtools/page/new-{i}"}
                       for i in range(1, self.created_targets + 1))
        return targets

    def cmd(self, method, params, timeout=20.0):
        self.commands.append(method)
        if method == "Target.createTarget":
            self.created_targets += 1
            return {"result": {"targetId": f"new-{self.created_targets}"}}
        if method == "Target.closeTarget":
            self.closed_targets.append(params["targetId"])
            return {"result": {"success": True}}
        raise AssertionError(f"unexpected shared CDP command: {method}")


@pytest.fixture(autouse=True)
def _fake_page_websocket(monkeypatch):
    def _connect(_host, _port, _path):
        socket = FakeSocket()
        if "main-app" in _path:
            socket.href = "chrome://doubaowork-chat/chat"
        _fake_page_websocket.sockets.append(socket)
        return socket
    _fake_page_websocket.sockets = []
    monkeypatch.setattr(doubao_checkin, "_WS", _connect)


def _payload(*, checked=True, task_status=3, **overrides):
    daily = {
        "checked_in_today": checked, "continuous_days": 6, "total_days": 9,
        "last_checkin_date": "2026-11-01",
        "reward": {"reward_amount": 200, "reward_type": "quota_grant"},
        "reward_status": 3 if checked else 0,
    }
    daily.update(overrides)
    return {"code": 0, "data": {
        "campaign_code": "pc_incentive_task_mvp_v3",
        "example_cases": ["x" * 30000],
        "tasks": [
            {"campaign_code": "daily_signin", "campaign_group_code": "pc_incentive_task_mvp_v3",
             "task_kind": "daily_signin", "task_status": task_status,
             "reward_mode": 2, "daily_checkin": daily},
            {"campaign_code": "select_work_fields", "task_kind": "chat_activity",
             "task_status": 1},
        ],
    }}


def _login(*, http=200, code=710020202):
    return (http, {"code": code, "message": "common invalid param"})


def _responses(**kwargs):
    return {
        "POST /chat/completion": _login(),
        "POST /alice/ug/campaign/v3/detail/": (200, _payload(**kwargs)),
    }


class FakePage:
    """fetch 层假页面；target 隔离由下面的真实 CheckinPage 测试覆盖。"""

    def __init__(self, client, **kwargs):
        self.client = client
        client.page_options.append(kwargs)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def click_checkin(self):
        self.client.clicks += 1

    def request(self, path, body, timeout, **kwargs):
        self.client.requests.append((path, body))
        status, payload = self.client.responses.get(
            f"POST {path}", (404, "<html>Page not found</html>"))
        return status, payload, payload if isinstance(payload, str) else json.dumps(payload)


@pytest.fixture
def fake_page(monkeypatch):
    monkeypatch.setattr(doubao_checkin, "CheckinPage", FakePage)


def test_status_uses_real_campaign_and_normalises_reward(fake_page):
    client = FakeClient(_responses(checked=True))
    status, path = doubao_checkin.fetch_checkin_status(client)
    assert path == doubao_checkin._DETAIL_PATH
    assert status["checked_in"] is True and status["claimable"] is False
    assert status["streak_days"] == 6 and status["total_times"] == 9
    assert status["daily_credit"] == 200
    assert client.requests[-1] == (
        doubao_checkin._DETAIL_PATH, {"campaign_group_code": "pc_incentive_task_mvp_v3"})


def test_status_never_guesses_unknown_or_other_task(fake_page):
    wrong_group = _payload()
    wrong_group["data"]["tasks"][0]["campaign_group_code"] = "other"
    for payload in (
        {"code": 0, "data": {}},
        {"code": 0, "data": {"campaign_code": "pc_incentive_task_mvp_v3", "tasks": []}},
        {"code": 0, "data": {"campaign_code": "pc_incentive_task_mvp_v3", "tasks": [
            {"task_kind": "daily_signin", "campaign_code": "daily_signin",
             "campaign_group_code": "pc_incentive_task_mvp_v3", "daily_checkin": {}},
            {"task_kind": "daily_signin", "campaign_code": "daily_signin",
             "campaign_group_code": "pc_incentive_task_mvp_v3", "daily_checkin": {}},
        ]}},
        wrong_group,
        {"code": 0, "data": {"campaign_code": "other", "tasks": _payload()["data"]["tasks"]}},
    ):
        client = FakeClient({"POST /chat/completion": _login(),
                             "POST /alice/ug/campaign/v3/detail/": (200, payload)})
        assert doubao_checkin.fetch_checkin_status(client) == (None, "")


def test_status_normalises_missing_counters_without_guessing_checkin(fake_page):
    client = FakeClient(_responses(checked=True, total_days=None, continuous_days=None))
    status, _ = doubao_checkin.fetch_checkin_status(client)
    assert status["checked_in"] is True
    assert status["total_times"] == 0 and status["streak_days"] == 0


@pytest.mark.parametrize("task_status", [1, 2, 4])
def test_only_unrewarded_daily_task_is_claimable(fake_page, task_status):
    client = FakeClient(_responses(checked=False, task_status=task_status))
    status, _ = doubao_checkin.fetch_checkin_status(client)
    assert status["checked_in"] is False and status["claimable"] is True
    client.responses["POST /alice/ug/campaign/v3/detail/"] = (
        200, _payload(checked=False, task_status=3))
    status, _ = doubao_checkin.fetch_checkin_status(client)
    # 即使 checked_in_today 与 task_status 矛盾，也不开放领取。
    assert status["claimable"] is False


def test_status_ignores_boolean_counters(fake_page):
    client = FakeClient(_responses(checked=True, total_days=True, continuous_days=False))
    status, _ = doubao_checkin.fetch_checkin_status(client)
    assert status["checked_in"] is True
    assert status["total_times"] == 0 and status["streak_days"] == 0


def test_login_expired_or_unknown_never_reads_status(fake_page):
    for response in ((401, ""), (200, {"code": 710012001}), (0, ""), (200, "<html>SPA</html>")):
        client = FakeClient({"POST /chat/completion": response})
        assert doubao_checkin.fetch_checkin_status(client) == (None, "")
        assert [path for path, _ in client.requests] == ["/chat/completion"]


@pytest.mark.parametrize("http, body, expected", [
    (401, None, False), (200, {"code": 710012001}, False),
    (200, {"code": 710020202}, True), (0, None, None),
    (404, "<html>Page not found</html>", None), (500, None, None),
])
def test_login_probe_only_concludes_on_clear_evidence(http, body, expected):
    assert doubao_checkin.login_state_from_probe(http, body) is expected


def test_login_probe_html_is_unknown_not_logged_in():
    assert doubao_checkin.login_state_from_probe(
        200, None, "<!DOCTYPE html><html><body>app</body></html>") is None
    assert doubao_checkin.login_state_from_probe(200, None, "not json") is None
    assert doubao_checkin.login_state_from_probe(200, []) is None
    assert doubao_checkin.login_state_from_probe(401, None, "<html>unauth</html>") is False


def test_login_probe_reads_real_sse_business_code():
    body = ('id: 0\nevent: SSE_HEARTBEAT\ndata: {}\n\n'
            'id: 0\nevent: STREAM_ERROR\n'
            'data: {"error_code":710020202,"error_msg":"common invalid param"}\n\n')
    assert doubao_checkin.login_state_from_probe(200, None, body) is True
    expired = body.replace("710020202", "710012001")
    assert doubao_checkin.login_state_from_probe(200, None, expired) is False


def test_cdp_login_probe_uses_real_chat_route(monkeypatch):
    client = CDPDoubaoClient.__new__(CDPDoubaoClient)
    client._ready = True
    client._web_id = "w1"
    monkeypatch.setattr(client, "_is_app_internal_page", lambda: True)
    seen = []
    for http, body, expected in [(200, '{"code":710020202}', True), (401, "", False),
                                 (404, "<html>nf</html>", None), (0, "boom", None)]:
        probe = {"http": http, "body": body}
        def _evaluate(expr, timeout=0, _p=probe):
            seen.append(expr)
            return _p
        monkeypatch.setattr(client, "_evaluate", _evaluate)
        assert client.login_state_sync() is expected
    assert all("/chat/completion?" in expr for expr in seen)
    assert all("/api/chat/completion/chat" not in expr for expr in seen)


def test_claim_uses_main_app_click_and_rechecks(fake_page, monkeypatch):
    client = FakeClient(_responses(checked=False, task_status=1))
    calls = 0
    original = FakePage.request

    def _request(page, path, body, timeout, **kwargs):
        nonlocal calls
        if path == doubao_checkin._DETAIL_PATH:
            calls += 1
            if calls == 2:
                page.client.responses[f"POST {path}"] = (200, _payload(checked=True))
        return original(page, path, body, timeout, **kwargs)

    monkeypatch.setattr(FakePage, "request", _request)
    result = doubao_checkin.claim_checkin(client, doubao_checkin._DETAIL_PATH)
    assert result["checked_in"] is True and result["claimable"] is False
    assert client.clicks == 1
    assert client.page_options == [{"main_app": True}]
    assert [path for path, _ in client.requests] == [
        doubao_checkin._DETAIL_PATH, doubao_checkin._DETAIL_PATH]


def test_claim_warns_when_click_recheck_is_unconfirmed(fake_page, monkeypatch, caplog):
    client = FakeClient(_responses(checked=False, task_status=1))
    original = FakePage.request

    def _request(page, path, body, timeout, **kwargs):
        if path == doubao_checkin._DETAIL_PATH and page.client.clicks:
            page.client.requests.append((path, body))
            return 0, None, ""
        return original(page, path, body, timeout, **kwargs)

    monkeypatch.setattr(FakePage, "request", _request)
    now = [0.0]
    monkeypatch.setattr(doubao_checkin.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(doubao_checkin.time, "sleep",
                        lambda seconds: now.__setitem__(0, now[0] + seconds))
    # 全量跑时别的测试会调 setup_logging（把 buddy_proxy 的 propagate 关掉），
    # 记录走到 buddy_proxy 那层就停了，caplog 的 handler 挂在 root 上收不到——
    # 单跑不复现。库里多处这么修，见 tests/test_qoder_umid.py。
    monkeypatch.setattr(logging.getLogger("buddy_proxy"), "propagate", True)
    with caplog.at_level(logging.WARNING):
        assert doubao_checkin.claim_checkin(
            client, doubao_checkin._DETAIL_PATH, timeout=0.1) is None
    assert "click sent but recheck unconfirmed" in caplog.text
    assert client.clicks == 1
    assert [path for path, _ in client.requests] == [doubao_checkin._DETAIL_PATH] * 3


def test_claim_already_done_does_not_click_or_post(fake_page):
    client = FakeClient(_responses(checked=True))
    result = doubao_checkin.claim_checkin(client, doubao_checkin._DETAIL_PATH)
    assert result["checked_in"] is True
    assert client.clicks == 0
    assert client.page_options == [{"main_app": True}]
    assert [path for path, _ in client.requests] == [doubao_checkin._DETAIL_PATH]


def test_claim_refuses_unverified_path_or_unclaimable_status(fake_page):
    client = FakeClient()
    assert doubao_checkin.claim_checkin(client, "/api/nope") is None
    assert client.requests == []
    assert client.page_options == []
    client = FakeClient(_responses(checked=False, task_status=3))
    assert doubao_checkin.claim_checkin(client, doubao_checkin._DETAIL_PATH) is None
    assert client.clicks == 0


def test_detail_projection_handles_large_example_cases():
    client = FakeClient()
    with doubao_checkin.CheckinPage(client) as page:
        expr = None
        original = page._ws.cmd
        def _capture(method, params, timeout=20.0):
            nonlocal expr
            if "fetch(" in params.get("expression", ""):
                expr = params["expression"]
            return original(method, params, timeout)
        page._ws.cmd = _capture
        page.request(doubao_checkin._DETAIL_PATH, {"campaign_group_code": "x"}, 1,
                     daily_task_only=True)
    assert "data.data.tasks.find" in expr
    assert "t.task_kind === 'daily_signin'" in expr
    assert "example_cases" not in expr.split("return {http:")[-1]


def test_reuses_user_webview_without_touching_chat_target():
    client = FakeClient(_responses())
    with doubao_checkin.CheckinPage(client) as page:
        assert "device_id=test-device" in page.query
        assert "msToken" not in page.query and "a_bogus" not in page.query
        assert page.evaluate("location.href") == doubao_checkin._PAGE_URL
    assert client.commands == []
    assert client.created_targets == 0 and client.closed_targets == []
    assert client._ws is client  # 共享聊天 socket 没被替换或关闭


def test_creates_and_closes_only_its_background_page():
    client = FakeClient()
    # 已有页面是聊天页，不是签到页：新建独立后台页，最后只关闭 new-1。
    client.target["url"] = "chrome://doubaowork-chat/chat"  # 宿主页，非同源
    with doubao_checkin.CheckinPage(client):
        pass
    assert client.commands == ["Target.createTarget", "Target.closeTarget"]
    assert client.closed_targets == ["new-1"]
    assert client.target["id"] == "user-signin"  # 用户聊天页 id 仅作标识，不被关闭


def test_open_failure_closes_created_page_and_preserves_shared_socket(monkeypatch):
    client = FakeClient()
    client.target["url"] = "chrome://doubaowork-chat/chat"  # 宿主页，非同源
    original = FakeSocket.cmd
    def _wrong_href(socket, method, params, timeout=20.0):
        if params.get("expression") == "location.href":
            return {"result": {"result": {"value": "about:blank"}}}
        return original(socket, method, params, timeout)
    monkeypatch.setattr(FakeSocket, "cmd", _wrong_href)
    ticks = iter(range(100))
    monkeypatch.setattr(doubao_checkin.time, "monotonic", lambda: next(ticks, 100.0))
    monkeypatch.setattr(doubao_checkin.time, "sleep", lambda _seconds: None)
    with pytest.raises(RuntimeError, match="did not finish loading"):
        with doubao_checkin.CheckinPage(client):
            pass
    assert client.closed_targets == ["new-1"]
    assert client._ws is client


def _tracked_page(monkeypatch):
    """保留真实页面锁和清理，只替换页面打开与 HTTP 请求。"""
    active = 0
    maximum = [0]
    state_lock = threading.Lock()

    class TrackedPage(doubao_checkin.CheckinPage):
        def __init__(self, client, **kwargs):
            super().__init__(client, **kwargs)
            self.client = client
            self.requests = client.requests
            self.responses = client.responses

        def _open(self):
            nonlocal active
            with state_lock:
                active += 1
                maximum[0] = max(maximum[0], active)
            time.sleep(0.05)

        def __exit__(self, *args):
            nonlocal active
            try:
                time.sleep(0.05)
                return super().__exit__(*args)
            finally:
                with state_lock:
                    active -= 1

        def request(self, path, body, timeout, **kwargs):
            return FakePage.request(self, path, body, timeout, **kwargs)

    monkeypatch.setattr(doubao_checkin, "CheckinPage", TrackedPage)
    return maximum


def _join_threads(threads):
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=2)
        assert not thread.is_alive()


def test_status_calls_do_not_overlap_on_a_shared_checkin_page(monkeypatch):
    client = FakeClient(_responses())
    maximum = _tracked_page(monkeypatch)
    results = []
    threads = [threading.Thread(target=lambda: results.append(
        doubao_checkin.fetch_checkin_status(client))) for _ in range(2)]
    _join_threads(threads)
    assert len(results) == 2 and all(status is not None for status, _ in results)
    assert maximum[0] == 1


def test_claim_call_serialises_status_preflight_and_claim(monkeypatch):
    client = FakeClient(_responses(checked=True))
    maximum = _tracked_page(monkeypatch)
    threads = [threading.Thread(
        target=lambda: doubao_checkin.claim_checkin(client, doubao_checkin._DETAIL_PATH))
        for _ in range(2)]
    _join_threads(threads)
    assert maximum[0] == 1


def _provider_with(monkeypatch, responses):
    provider = DoubaoProvider()
    client = FakeClient(responses)
    provider._client = client
    client.launch_flags = []

    async def _started(*, allow_launch=True):
        client.launch_flags.append(allow_launch)
        provider._started = True

    monkeypatch.setattr(provider, "_ensure_started", _started)
    return provider, client


def test_provider_status_ok(monkeypatch, fake_page):
    provider, client = _provider_with(monkeypatch, _responses(checked=True))
    status = provider.checkin_status()
    assert status["checked_in"] is True and "query_failed" not in status
    assert status["daily_credit"] == 200
    assert client._login_state is True
    assert client.launch_flags == [False], "状态查询必须禁止拉起 App"


def test_provider_status_is_query_failed_not_unsigned(monkeypatch, fake_page):
    provider, _ = _provider_with(monkeypatch, {})
    status = provider.checkin_status()
    assert status["query_failed"] is True and status["claimable"] is False
    assert status["checked_in"] is False


def test_provider_status_explains_app_not_running(monkeypatch, fake_page):
    """被动查询发现 App 没开时，提示要可操作，不能说成未登录或接口故障。"""
    provider, client = _provider_with(monkeypatch, _responses(checked=True))
    client.ready = False
    status = provider.checkin_status()
    assert status["query_failed"] is True
    assert "豆包工作未运行" in status["message"]
    assert "不会自动拉起" in status["message"]


def test_provider_claim_refuses_when_already_signed(monkeypatch, fake_page):
    provider, client = _provider_with(monkeypatch, _responses(checked=True))
    state = provider.checkin_claim()
    assert "已签到" in state["message"]
    assert all(path != doubao_checkin._CLAIM_PATH for path, _ in client.requests)
    assert [path for path, _ in client.requests] == [
        doubao_checkin._LOGIN_PROBE, doubao_checkin._DETAIL_PATH]


def test_provider_claim_already_signed_never_launches(monkeypatch, fake_page):
    """已签到的手动打卡必须走纯被动路径，一次都不许拉起 App。

    2026-11-30 用户实测：签到成功后再点「立即打卡」，``allow_launch=True``
    的启动链路照样执行 ``open -a DoubaoWork``，把正在使用的豆包工作激活
    到前台。已签到是终态，没有任何需要「拉起 App」才能完成的事。
    """
    provider, client = _provider_with(monkeypatch, _responses(checked=True))
    state = provider.checkin_claim()
    assert "已签到" in state["message"]
    assert client.launch_flags == [False], "已签到时仍拉起了 App"


def test_provider_claim_passive_unreachable_falls_back_to_launch(monkeypatch, fake_page):
    """被动查询连不上（App 没开）时保留原有语义：手动点击允许拉起。"""
    provider, client = _provider_with(monkeypatch, _responses(checked=False))
    client.ready = False  # 被动 start 连不上 -> _run_checkin 返回 None
    provider.checkin_claim()
    assert client.launch_flags[-1] is True, "手动打卡应保留拉起 App 的能力"


def test_provider_checkin_uses_only_the_isolated_page_probe(monkeypatch, fake_page):
    provider, client = _provider_with(monkeypatch, _responses(checked=True))
    monkeypatch.setattr(client, "login_state_sync",
                        lambda *args, **kwargs: pytest.fail("聊天页不应重复探测"))
    assert provider.checkin_status()["checked_in"] is True


def test_provider_failure_message_uses_probe_result(monkeypatch, fake_page):
    provider, client = _provider_with(monkeypatch, {"POST /chat/completion": (401, "")})
    assert provider.checkin_status()["message"].startswith("豆包未登录")
    assert client._login_state is False
    provider, client = _provider_with(monkeypatch, {"POST /chat/completion": (0, "")})
    assert "登录态未确认" in provider.checkin_status()["message"]
    assert client._login_state is None


# ---- pc_version 动态化（2026-11-08）-----------------------------------------
#
# 原先 `_PAGE_QUERY` 把 `pc_version=2.34.12` 写死。App 升级后真实客户端带的是
# 新版本号（实测 2.35.19），写死值等于让上游一直把我们当旧客户端——哪天版本
# 变成硬门槛就会整条签到链路失效。现在改为从页面 UA 读实时版本覆盖。

def test_live_version_replaces_hardcoded_pc_version():
    """UA 里有版本 → 兜底 query 的 pc_version 被换成实时值，其余参数不动。"""
    client = FakeClient()
    page = doubao_checkin.CheckinPage(client)
    page.evaluate = lambda expr, timeout=20.0: (
        "2.35.19" if "SamanthaDoubaoWork" in expr else None)

    query = page._query_with_live_version()
    assert "pc_version=2.35.19" in query
    assert "pc_version=2.34.12" not in query
    # 渠道标识不能跟着版本一起改（必须是豆包工作的值，见
    # test_fallback_query_uses_doubao_work_app_id）
    assert "aid=1044603" in query and "version_code=20800" in query
    assert "web_platform=desktop" in query


def test_live_version_falls_back_when_ua_has_no_version():
    """UA 里读不到版本（非桌面端 UA / 页面还没就绪）→ 原样用兜底 query。"""
    client = FakeClient()
    page = doubao_checkin.CheckinPage(client)
    for bogus in ("", None, "not-a-version", "2", {"ERROR": "boom"}):
        page.evaluate = lambda expr, timeout=20.0, _v=bogus: _v
        assert page._query_with_live_version() == doubao_checkin._PAGE_QUERY


def test_live_version_never_returns_malformed_query():
    """替换后仍必须以 ? 开头且不含残留占位——request() 直接拼这个串。"""
    client = FakeClient()
    page = doubao_checkin.CheckinPage(client)
    page.evaluate = lambda expr, timeout=20.0: "3.0.0"
    query = page._query_with_live_version()
    assert query.startswith("?")
    assert query.count("pc_version=") == 1
    assert " " not in query


def test_page_query_has_single_pc_version_placeholder():
    """兜底值里只能有一个 pc_version，否则正则只会替换掉第一个。"""
    assert doubao_checkin._PAGE_QUERY.count("pc_version=") == 1


def test_prefers_same_origin_subframe_over_landing_page():
    """状态查询优先复用主 App 的同源子 frame，不另开活动落地页。"""
    client = FakeClient()
    sub = {
        "id": "same-origin", "type": "iframe",
        "url": "https://www.doubao.com/drive-iframe/drive/home/",
        "webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/page/same-origin",
    }
    client._targets = [client.target, sub]  # 落地页在前、子 frame 在后
    client.target = sub  # _fetch_targets 之后选中它
    with doubao_checkin.CheckinPage(client):
        pass
    # 选中的是同源 frame，就不该新建页面
    assert client.created_targets == 0
    assert client.closed_targets == []


def test_claim_selects_main_app_instead_of_same_origin_iframe(monkeypatch):
    client = FakeClient()
    iframe = {
        "id": "same-origin", "type": "iframe",
        "url": "https://www.doubao.com/drive-iframe/drive/home/",
        "webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/page/same-origin",
    }
    main = {
        "id": "main-app", "type": "webview",
        "url": "doubaowork://doubaowork-chat/chat",
        "webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/page/main-app",
    }
    monkeypatch.setattr(client, "_fetch_targets", lambda: [iframe, main])
    with doubao_checkin.CheckinPage(client, main_app=True) as page:
        assert page._target_id == "main-app"
        assert page.evaluate("location.href") == "chrome://doubaowork-chat/chat"
    assert client.created_targets == 0 and client.closed_targets == []
    assert client.commands == []


def test_claim_never_falls_back_to_iframe_or_new_landing_page():
    client = FakeClient()
    client.target = {
        "id": "same-origin", "type": "iframe",
        "url": "https://www.doubao.com/drive-iframe/drive/home/",
        "webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/page/same-origin",
    }
    with pytest.raises(RuntimeError, match="main App chat page"):
        with doubao_checkin.CheckinPage(client, main_app=True):
            pass
    assert client.created_targets == 0 and client.closed_targets == []
    assert client.commands == []
    assert _fake_page_websocket.sockets == []


def test_click_checkin_dispatches_real_mouse_events():
    page = doubao_checkin.CheckinPage(FakeClient())
    page._ws = FakeSocket()
    page.click_checkin()
    commands = page._ws.commands
    expression = commands[0][1]["expression"]
    assert "button,[role=\"button\"]" in expression
    assert "立即签到" in expression and "scrollIntoView" in expression
    assert "getComputedStyle" in expression and "aria-disabled" in expression
    assert "fetch(" not in expression and ".click()" not in expression
    assert commands[1:] == [
        ("Page.bringToFront", {}),
        ("Input.dispatchMouseEvent", {
            "type": "mouseMoved", "x": 320, "y": 180, "button": "none"}),
        ("Input.dispatchMouseEvent", {
            "type": "mousePressed", "x": 320, "y": 180,
            "button": "left", "clickCount": 1}),
        ("Input.dispatchMouseEvent", {
            "type": "mouseReleased", "x": 320, "y": 180,
            "button": "left", "clickCount": 1}),
    ]


@pytest.mark.parametrize("position", [None, {}, {"x": -1, "y": 20}, {"x": 20, "y": "bad"}])
def test_click_checkin_rejects_missing_or_invalid_button(position):
    page = doubao_checkin.CheckinPage(FakeClient())
    page._ws = FakeSocket()
    page.evaluate = lambda _expr: position
    with pytest.raises(RuntimeError):
        page.click_checkin()
    assert page._ws.commands == []


def test_open_without_official_query_uses_live_client_version(monkeypatch):
    original = FakeSocket.cmd

    def _cmd(socket, method, params, timeout=20.0):
        expression = params.get("expression", "")
        if "performance.getEntriesByType" in expression:
            return {"result": {"result": {"value": ""}}}
        if "SamanthaDoubaoWork" in expression:
            return {"result": {"result": {"value": "2.38.17"}}}
        return original(socket, method, params, timeout)

    monkeypatch.setattr(FakeSocket, "cmd", _cmd)
    with doubao_checkin.CheckinPage(FakeClient()) as page:
        assert "pc_version=2.38.17" in page.query
        assert "device_id=" not in page.query


# 渠道参数：查询使用豆包工作 aid，且不能把代理自己的请求当成完整 App 上下文
# ---------------------------------------------------------------------------
#
# 修正 aid 并不能修复领取：同源 iframe 的精简请求即使 aid=1044603 也失败。
# 查询仍需使用正确渠道，并且只借鉴带 device_id / web_id / web_tab_id 的
# App 请求参数，避免把自己的精简参数和旧版本号反复固化。

def test_fallback_query_uses_doubao_work_app_id():
    """查询兜底参数必须使用豆包工作的渠道标识，而非旧活动页渠道。"""
    from buddy_proxy.doubao import checkin

    q = checkin._PAGE_QUERY
    assert "aid=1044603" in q, f"aid 必须是豆包工作的 1044603：{q}"
    assert "real_aid=1044603" in q
    assert "aid=497858" not in q, "497858 是别的产品线，查询能通但领不了"
    assert "doubao_device_platform=desktop" in q
    assert "web_platform=desktop" in q


def test_detail_query_js_filters_out_own_requests():
    """抓参数时必须排除本模块自己发的请求。

    不排除的话，第一次跑完就把错误参数写进了 performance，之后 ``_DETAIL_QUERY_JS``
    永远取到那份错的 —— 也就是「改一次好一次、隔天又坏」的机制。
    """
    from buddy_proxy.doubao import checkin

    js = checkin._DETAIL_QUERY_JS
    assert "1044603" in js, "判据里必须校验 aid"
    assert "desktop" in js, "还要校验 doubao_device_platform"
    for field in ("device_id", "web_id", "web_tab_id"):
        assert f"p.get('{field}')" in js, "代理精简参数缺少设备字段，不能冒充 App 请求"
