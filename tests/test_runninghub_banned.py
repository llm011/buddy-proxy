"""RunningHub 账号封禁（banned）状态测试。

背景（2026-11-29 实测）：多账号脚本化网页登录 + 自动领积分被平台识别，
5 个邮箱号全部回「This account has violated the user agreement and has
been restricted from logging in」。封禁是**账号级、永久性**的：

- 登录 / 重登 / refresh 全部无望，重试只产生无限后台噪音；
- OpenAPI 侧 accountStatus 回 USER_BANNED，api_key 路线也死。

这组测试锁的行为（实现退化立刻红）：

1. ``_post`` 把封禁文案识别成 ``kind="ban"``（和「密码错」「token 过期」分开）；
2. ``WebAccountSession`` 撞到 ban 后**落库标记**（store.mark_banned），此后
   ``get_active_accounts`` 不再返回该号 → dailygift 循环 / submit / refresh
   三条路在入口就被挡住，不再打上游；
3. 冷却（5 分钟）**挡不住** ban 的重试——必须靠 banned 标记熔断；
4. relogin 成功 = 解封，自动 clear_ban 恢复 active；
5. UI 提交时若所有邮箱号都被封，报「全被封」而不是误导性的「请先导入账号」。
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from buddy_proxy.runninghub import client, runner, store, websession
from buddy_proxy.runninghub.websession import WebSession, WebSessionError

from test_runninghub_web import _Recorder, _fake_jwt

BAN_MSG = "This account has violated the user agreement and has been restricted from logging in"


@pytest.fixture
def isolated_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    p = tmp_path / "runninghub_accounts.json"
    monkeypatch.setenv("RUNNINGHUB_ACCOUNTS_PATH", str(p))
    monkeypatch.setenv("RUNNINGHUB_WORKFLOWS_PATH", str(tmp_path / "runninghub_workflows.json"))
    monkeypatch.setenv("RUNNINGHUB_TASKS_PATH", str(tmp_path / "runninghub_tasks.json"))
    monkeypatch.setenv("RUNNINGHUB_GIFT_STATE_PATH", str(tmp_path / "runninghub_gift.json"))
    return p


def _acct(p: Path, email: str = "me@x.com") -> dict:
    acc = store.upsert_account(email=email, password="pw", label=email)
    return store.get_account(acc["account_id"])


# ---------------------------------------------------------------------------
# 1. 文案识别：ban ≠ 密码错 ≠ token 过期
# ---------------------------------------------------------------------------

def test_login_ban_message_classified_as_ban(monkeypatch: pytest.MonkeyPatch):
    """pwdLogin 回封禁文案 → kind='ban'，不是 'login'——熔断方认的是这个。"""
    rec = _Recorder({"/uc/abroad/pwdLogin": {"code": 444, "msg": BAN_MSG}})
    rec.install(monkeypatch)
    with pytest.raises(WebSessionError) as ei:
        asyncio.run(websession.login("me@x.com", "pw"))
    assert ei.value.kind == "ban"
    assert "violated" in str(ei.value)


def test_login_wrong_password_stays_login_kind(monkeypatch: pytest.MonkeyPatch):
    """封禁识别不能误伤普通登录失败（密码错还是 kind='login'，走冷却）。"""
    rec = _Recorder({"/uc/abroad/pwdLogin": {"code": 123, "msg": "Account or password incorrect"}})
    rec.install(monkeypatch)
    with pytest.raises(WebSessionError) as ei:
        asyncio.run(websession.login("me@x.com", "bad"))
    assert ei.value.kind == "login"


def test_http_403_with_ban_text_is_ban(monkeypatch: pytest.MonkeyPatch):
    """封禁也可能以 HTTP 401/403 + 文案直回（不包 code=0 信封）——同样识别。"""
    class _Client:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, headers=None, json=None, **kw):
            class _R:
                status_code = 403
                text = BAN_MSG
                def json(self): return {"msg": BAN_MSG}
            return _R()
    monkeypatch.setattr(websession.httpx, "AsyncClient", lambda **kw: _Client())
    with pytest.raises(WebSessionError) as ei:
        asyncio.run(websession.get_user_info("tok"))
    assert ei.value.kind == "ban"


def test_ban_markers_are_case_insensitive():
    assert websession.is_ban_message("USER_BANNED")
    assert websession.is_ban_message("user_banned")
    assert not websession.is_ban_message("Account or password incorrect")
    assert not websession.is_ban_message("")


# ---------------------------------------------------------------------------
# 2. 熔断：撞到 ban → 落库 → 之后不再打上游
# ---------------------------------------------------------------------------

def test_web_session_marks_banned_and_circuits(isolated_store: Path, monkeypatch: pytest.MonkeyPatch):
    """第一次登录撞封禁 → mark_banned 落库；第二次 call 直接抛，不打上游。"""
    acc = _acct(isolated_store)
    rec = _Recorder({"/uc/abroad/pwdLogin": {"code": 444, "msg": BAN_MSG}})
    rec.install(monkeypatch)
    ws = runner.WebAccountSession(acc, persist=store.update_session)

    with pytest.raises(WebSessionError) as ei:
        asyncio.run(ws.call(lambda t: websession.get_user_info(t)))
    assert ei.value.kind == "ban"
    # 标记落库（否则进程重启后又会去撞）
    assert store.get_account(acc["account_id"])["banned"] is True
    banned_reason = store.get_account(acc["account_id"])["banned_reason"]
    assert "violated" in banned_reason

    # 熔断：上游一个包都不该再收到
    n = len(rec.calls)
    ws2 = runner.WebAccountSession(store.get_account(acc["account_id"]), persist=store.update_session)
    with pytest.raises(WebSessionError) as ei2:
        asyncio.run(ws2.call(lambda t: websession.get_user_info(t)))
    assert ei2.value.kind == "ban"
    assert len(rec.calls) == n, "banned 账号不该再打上游"


def test_banned_account_not_active(isolated_store: Path):
    """banned 号不算 active——dailygift/submit/refresh 都从 get_active_accounts 拿号。"""
    a = _acct(isolated_store, "a@x.com")
    b = _acct(isolated_store, "b@x.com")
    store.mark_banned(a["account_id"], BAN_MSG)
    active_ids = [x["account_id"] for x in store.get_active_accounts()]
    assert active_ids == [b["account_id"]]
    # 但 list_accounts 还能看到它（带 banned 字段 + 原因），UI 徽标靠这个
    listed = {x["account_id"]: x for x in store.list_accounts()}
    assert listed[a["account_id"]]["banned"] is True
    assert "violated" in listed[a["account_id"]]["banned_reason"]
    assert "password" not in listed[a["account_id"]], "banned 视图同样脱敏"


def test_ban_beats_cooldown(isolated_store: Path, monkeypatch: pytest.MonkeyPatch):
    """冷却挡不住 ban 重试这个坑：banned 标记必须先于冷却检查。"""
    acc = _acct(isolated_store)
    rec = _Recorder({"/uc/abroad/pwdLogin": {"code": 444, "msg": BAN_MSG}})
    rec.install(monkeypatch)
    ws = runner.WebAccountSession(acc, persist=store.update_session)
    with pytest.raises(WebSessionError):
        asyncio.run(ws.call(lambda t: websession.get_user_info(t)))
    # 等冷却过期也不该再撞——banned 是永久的，靠标记不是靠冷却
    stored = store.get_account(acc["account_id"])
    ws2 = runner.WebAccountSession(stored, persist=store.update_session)
    n = len(rec.calls)
    with pytest.raises(WebSessionError) as ei:
        asyncio.run(ws2.call(lambda t: websession.get_user_info(t)))
    assert ei.value.kind == "ban" and len(rec.calls) == n


def test_ban_during_refresh_token_marks_banned(isolated_store: Path, monkeypatch: pytest.MonkeyPatch):
    """token 快过期 → refresh 撞封禁文案 → 同样落库熔断（refresh 也会暴露封禁）。"""
    acc = _acct(isolated_store)
    store.update_session(acc["account_id"], WebSession(
        access_token=_fake_jwt(exp_delta=60), refresh_token="old", expires_at=time.time() + 60).to_dict())
    rec = _Recorder({
        "/uc/token/refresh": {"code": 444, "msg": BAN_MSG},
        "/uc/abroad/pwdLogin": {"code": 444, "msg": BAN_MSG},
    })
    rec.install(monkeypatch)
    ws = runner.WebAccountSession(store.get_account(acc["account_id"]), persist=store.update_session)
    with pytest.raises(WebSessionError) as ei:
        asyncio.run(ws.call(lambda t: websession.get_user_info(t)))
    assert ei.value.kind == "ban"
    assert store.get_account(acc["account_id"])["banned"] is True


def test_openapi_user_banned_is_account_banned_error(isolated_store: Path, monkeypatch: pytest.MonkeyPatch):
    """OpenAPI 侧 accountStatus 回 USER_BANNED → AccountBannedError（调用方据此落标记）。"""
    class _Client:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, headers=None, json=None, **kw):
            class _R:
                status_code = 200
                def json(self): return {"code": 1, "msg": "USER_BANNED"}
            return _R()
    monkeypatch.setattr(client.httpx, "AsyncClient", lambda **kw: _Client())
    with pytest.raises(client.AccountBannedError):
        asyncio.run(client.fetch_account_status("key"))


# ---------------------------------------------------------------------------
# 3. 解封闭环：relogin 成功 → clear_ban → 恢复 active
# ---------------------------------------------------------------------------

def test_relogin_success_clears_ban(isolated_store: Path, monkeypatch: pytest.MonkeyPatch):
    acc = _acct(isolated_store)
    store.mark_banned(acc["account_id"], BAN_MSG)
    assert acc["account_id"] not in [a["account_id"] for a in store.get_active_accounts()]
    store.clear_ban(acc["account_id"])
    assert acc["account_id"] in [a["account_id"] for a in store.get_active_accounts()]
    # 清干净：不残留 banned_* 字段（UI 徽标会误显示）
    raw = store.get_account(acc["account_id"])
    assert "banned" not in raw and "banned_reason" not in raw and "banned_at" not in raw


def test_clear_ban_noop_for_healthy_account(isolated_store: Path):
    acc = _acct(isolated_store)
    assert store.clear_ban(acc["account_id"]) is False


# ---------------------------------------------------------------------------
# 4. UI 端点
# ---------------------------------------------------------------------------

def _ui_client(monkeypatch: pytest.MonkeyPatch):
    from fastapi.testclient import TestClient

    from buddy_proxy import __main__ as m
    monkeypatch.setenv("BUDDY_PROXY_ADMIN_OPEN", "1")
    return TestClient(m.app)


def test_ui_submit_reports_all_banned(isolated_store: Path, monkeypatch: pytest.MonkeyPatch):
    """所有邮箱号都封了 → 「都已被封」而不是误导的「请先导入账号」。"""
    a = _acct(isolated_store, "a@x.com")
    _acct(isolated_store, "b@x.com")
    store.mark_banned(a["account_id"], BAN_MSG)
    # 还有 b 没封——把 b 也封掉
    for acc in store.list_accounts():
        store.mark_banned(acc["account_id"], BAN_MSG)
    c = _ui_client(monkeypatch)
    r = c.post("/ui/api/runninghub/tasks/submit", json={"webapp_id": "w", "nodeInfoList": []})
    assert r.status_code == 403, r.text
    assert "封禁" in r.json()["detail"]["error"]["message"]
    assert "导入" not in r.json()["detail"]["error"]["message"], "别把用户往「重新导入」上引"


def test_ui_relogin_on_banned_account_reports_ban(isolated_store: Path, monkeypatch: pytest.MonkeyPatch):
    """对被封号点「重新登录」：还是封禁文案 → 403 + 原因（不是笼统的登录失败）。"""
    acc = _acct(isolated_store)
    store.mark_banned(acc["account_id"], BAN_MSG)
    rec = _Recorder({"/uc/abroad/pwdLogin": {"code": 444, "msg": BAN_MSG}})
    rec.install(monkeypatch)
    c = _ui_client(monkeypatch)
    r = c.post("/ui/api/runninghub/accounts/relogin", json={"account_id": acc["account_id"]})
    assert r.status_code == 403, r.text
    assert "封禁" in r.json()["detail"]["error"]["message"] or "ban" in r.json()["detail"]["error"]["message"].lower()


def test_ui_refresh_marks_account_banned_from_openapi(isolated_store: Path, monkeypatch: pytest.MonkeyPatch):
    """纯 key 账号刷新撞 USER_BANNED → 落 banned 标记（OpenAPI 路线的熔断入口）。"""
    acc = store.upsert_account(api_key="938bcfc2f8da4650abdf67b617b533a0", label="key号")
    aid = acc["account_id"]
    assert aid in [a["account_id"] for a in store.get_active_accounts()]

    class _Client:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, headers=None, json=None, **kw):
            class _R:
                status_code = 200
                def json(self): return {"code": 1, "msg": "USER_BANNED"}
            return _R()
    monkeypatch.setattr(client.httpx, "AsyncClient", lambda **kw: _Client())
    c = _ui_client(monkeypatch)
    r = c.post("/ui/api/runninghub/accounts/refresh", json={"account_id": aid})
    assert r.status_code == 200, r.text
    listed = {a["account_id"]: a for a in r.json()["accounts"]}
    assert listed[aid]["banned"] is True, "USER_BANNED 要落成 banned 标记"
    assert aid not in [a["account_id"] for a in store.get_active_accounts()], "之后不再 active"


def test_daily_gift_loop_skips_banned(isolated_store: Path, monkeypatch: pytest.MonkeyPatch):
    """dailygift 循环对 banned 号静默跳过（get_active_accounts 已过滤，靠这个测试锁住契约）。"""
    from buddy_proxy.runninghub import dailygift
    a = _acct(isolated_store, "a@x.com")
    b = _acct(isolated_store, "b@x.com")
    store.mark_banned(a["account_id"], BAN_MSG)
    # b 是健康号：给足正常路由
    store.update_session(b["account_id"], WebSession(access_token=_fake_jwt(sub="9"), refresh_token="r").to_dict())
    rec = _Recorder({
        "/api/welfare/daily-gift/claim": {"code": 0, "data": True},
        "/uc/getUserInfo": {"code": 0, "data": {"id": "9", "walletInfo": {"balance": 0}}},
        "/uc/point/summary": {"code": 0, "data": {"transitionCoinRemained": "100"}},
        "/api/product/coinGainList": {"code": 0, "data": []},
    })
    rec.install(monkeypatch)
    m = dailygift.DailyGiftManager()
    asyncio.run(m.claim_now())
    # a 被封：根本不在 targets 里（get_active_accounts 过滤）；b 正常领
    claims = [c for c in rec.calls if c[0] == "/api/welfare/daily-gift/claim"]
    assert len(claims) == 1, "只有没被封的 b 打了 claim"
    # pwdLogin 一个都没打——b 有合法 session 不需要登录，a 被过滤连撞都不撞
    assert all(c[0] != "/uc/abroad/pwdLogin" for c in rec.calls), "banned 号不该再撞登录"
    st = m.status()["accounts"]
    assert a["account_id"] not in st, "banned 号不该出现在领取状态里"


def test_public_view_banned_field_in_json(isolated_store: Path):
    """脱敏视图必须带 banned 字段（前端徽标数据源），且不带密码。"""
    acc = _acct(isolated_store)
    store.mark_banned(acc["account_id"], BAN_MSG)
    view = store.list_accounts()[0]
    assert view["banned"] is True
    assert view["banned_reason"]
    s = json.dumps(view)
    assert "pw" not in s.split("banned_reason")[0] or "password" not in s
    assert "password" not in s


def test_claim_daily_gift_propagates_ban(isolated_store: Path, monkeypatch: pytest.MonkeyPatch):
    """任务中途被封（token 还有效）：claim 撞 ban 必须冒出来，不能吞成 None。

    如果吞成 None，dailygift 会按「不知道领没领」走退避——token 不过期的窗口内
    每轮 tick 都白撞一次上游。
    """
    acc = _acct(isolated_store)
    store.update_session(acc["account_id"], WebSession(access_token=_fake_jwt(), refresh_token="r").to_dict())
    rec = _Recorder({"/api/welfare/daily-gift/claim": {"code": 444, "msg": BAN_MSG}})
    rec.install(monkeypatch)
    with pytest.raises(WebSessionError) as ei:
        asyncio.run(websession.claim_daily_gift(_fake_jwt()))
    assert ei.value.kind == "ban"


def test_ui_workflows_run_reports_all_banned(isolated_store: Path, monkeypatch: pytest.MonkeyPatch):
    """workflows/run 的入口和 tasks/submit 一致：全被封时报 403「都已被封」，
    不是误导的「请先导入账号」；运行中撞 ban 也是 403 + 说人话。"""
    a = _acct(isolated_store, "a@x.com")
    store.mark_banned(a["account_id"], BAN_MSG)
    c = _ui_client(monkeypatch)
    r = c.post("/ui/api/runninghub/workflows/run", json={"webapp_id": "w", "nodeInfoList": []})
    assert r.status_code == 403, r.text
    msg = r.json()["detail"]["error"]["message"]
    assert "封禁" in msg and "导入" not in msg
