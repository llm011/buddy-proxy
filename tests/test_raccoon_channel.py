"""raccoon 通道核心不变量。

这个通道最容易踩的四个坑，每个都用一条测试钉住：

1. **密码加密格式**：必须与上游网页端同款（AES-CFB + IV 前置 + Base64）。
   格式错了 = 自动续期永远失败，而那正是本通道相对开源实现的主要增量。
2. **未知模型不能静默回落**：上游对未知模型名回 200 但换默认模型，
   必须请求前拦截 + 首帧比对回显，两层缺一不可。
3. **模型级 429 只挡一个模型**：上游的 ``user_model_rate_limited`` 是
   「账号×模型」窗口（恢复中位数 25 分钟），把整号摘掉会让同账号其它模型
   白白不可用。
4. **并发闸门**：上游并发上限约 5，超了停摆 25 分钟，必须本地卡住。
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import json
import time

import pytest

from buddy_proxy.core.aes_pure import aes_cbc_encrypt
from buddy_proxy.raccoon import credentials as creds
from buddy_proxy.raccoon import failover
from buddy_proxy.raccoon import login as raccoon_login
from buddy_proxy.raccoon import upstream
from buddy_proxy.raccoon.rate_limit import AccountConcurrencyLimiter


# ---------------------------------------------------------------------------
# 1. 密码加密格式
# ---------------------------------------------------------------------------

def _reference_cfb_encrypt(password: str, iv: bytes) -> bytes:
    """独立实现的 AES-CFB128 参考（不复用被测代码的循环）。"""
    key = b"senseraccoon2023"
    plain = password.encode("utf-8")
    out = b""
    prev = iv
    for i in range(0, len(plain), 16):
        chunk = plain[i:i + 16]
        keystream = aes_cbc_encrypt(key, b"\x00" * 16, prev)[:len(chunk)]
        enc = bytes(chunk[j] ^ keystream[j] for j in range(len(chunk)))
        out += enc
        prev = (enc + b"\x00" * 16)[:16]
    return out


def test_password_encrypt_matches_upstream_format():
    """密文必须是「16 字节 IV 前置 + AES-CFB 密文」的 Base64。

    这条锁的是**格式**（不是随机性）：IV 是随机的，所以用「解出来的明文
    正确」+「结构与参考实现一致」两条一起判。
    """
    for password in ("12345678", "a" * 16, "b" * 17, "中文密码测试12345"):
        blob = raccoon_login.encrypt_password(password)
        raw = base64.b64decode(blob)
        iv, cipher = raw[:16], raw[16:]
        assert len(iv) == 16, "IV 必须 16 字节且前置"
        assert len(cipher) == len(password.encode()), "CFB 是流模式，密文长度等于明文长度"
        # 用同一 IV 独立重算，必须逐字节相同
        assert cipher == _reference_cfb_encrypt(password, iv)
        # 自洽解密
        assert raccoon_login.decrypt_password(blob) == password


def test_password_encrypt_uses_random_iv():
    """每次加密用新 IV：同一密码两次密文必须不同（否则 IV 复用是密码学错误）。"""
    a = raccoon_login.encrypt_password("samepassword")
    b = raccoon_login.encrypt_password("samepassword")
    assert a != b
    assert raccoon_login.decrypt_password(a) == raccoon_login.decrypt_password(b)


def test_short_password_rejected_before_network():
    """密码 < 8 位本地拒绝（上游要求），省一次网络往返。"""
    with pytest.raises(raccoon_login.AuthError) as ei:
        raccoon_login.login_with_password("13800000000", "short")
    assert "8" in str(ei.value)


# ---------------------------------------------------------------------------
# 2. 会话解析与身份
# ---------------------------------------------------------------------------

def _fake_jwt(uid: str = "Raccoon-pu-abc", exp: int = 0) -> str:
    """造一个形状合法的 JWT（不验签，只测解析）。"""
    import json

    header = base64.urlsafe_b64encode(json.dumps({"alg": "none"}).encode()).rstrip(b"=")
    payload = base64.urlsafe_b64encode(
        json.dumps({"sub": uid, "exp": exp}).encode()).rstrip(b"=")
    return f"{header.decode()}.{payload.decode()}.sig"


def test_parse_session_accepts_all_paste_shapes():
    """粘 token 的四种形态都要认：裸 JWT / JSON / cookie 串 / 带 Bearer。"""
    token = _fake_jwt()
    assert raccoon_login._parse_session_blob(token) == token
    assert raccoon_login._parse_session_blob(f"Bearer {token}") == token
    assert raccoon_login._parse_session_blob('{"access_token": "%s"}' % token) == token
    assert raccoon_login._parse_session_blob(f"xhx_token={token}; other=1") == token


def test_parse_session_rejects_garbage():
    assert raccoon_login._parse_session_blob("not-a-token") == ""
    assert raccoon_login._parse_session_blob("") == ""


def test_jwt_uid_and_expiry():
    token = _fake_jwt(uid="Raccoon-pu-xyz", exp=1800000000)
    assert creds.jwt_uid(token) == "Raccoon-pu-xyz"
    assert creds.jwt_expiry(token) == 1800000000
    assert creds.jwt_uid("garbage") == ""
    assert creds.jwt_expiry("garbage") == 0


def test_token_without_exp_is_treated_as_valid():
    """没有 exp 不等于过期——交给上游 401 判死比本地瞎猜准。"""
    assert creds.access_token_valid({"access_token": _fake_jwt(exp=0)}) is True


# ---------------------------------------------------------------------------
# 3. 模型：不静默回落
# ---------------------------------------------------------------------------

def test_unknown_model_is_rejected_not_fallback():
    """未知模型必须 400，不能发出去让上游静默换模型。"""
    from fastapi import HTTPException

    from buddy_proxy.raccoon.provider import RaccoonProvider

    provider = RaccoonProvider()
    with pytest.raises(HTTPException) as ei:
        provider._resolve_model("no-such-model")
    assert ei.value.status_code == 400
    assert "未知模型" in str(ei.value.detail)


def test_known_model_resolves_with_or_without_prefix():
    from buddy_proxy.raccoon.provider import RaccoonProvider

    provider = RaccoonProvider()
    first = provider.models()[0]["id"]
    assert provider._resolve_model(first)["id"] == first
    # 不带 sn- 前缀也认（客户端手打时常见）
    bare = first.removeprefix("sn-")
    assert provider._resolve_model(bare)["id"] == first


def test_model_capacity_reflects_account_and_model_cooldowns(monkeypatch):
    from buddy_proxy.raccoon.provider import RaccoonProvider

    provider = RaccoonProvider()
    model = provider.models()[0]["id"]
    upstream = provider._resolve_model(model)["upstream"]
    other_model = next(m["id"] for m in provider.models() if m["id"] != model)
    monkeypatch.setattr(failover, "list_accounts", lambda: [
        creds.AccountRef(id="acct-1", name="a", priority=0, added_at=0),
        creds.AccountRef(id="acct-2", name="b", priority=1, added_at=0),
    ])
    failover._clear_all_cooldowns()
    assert provider.has_model_capacity(model) is True

    failover.mark_model_cooldown("acct-1", upstream)
    assert provider.has_model_capacity(model) is True
    failover.mark_model_cooldown("acct-2", upstream)
    assert provider.has_model_capacity(model) is False
    assert provider.has_model_capacity(other_model) is True

    failover.mark_cooldown("acct-1", risk_control=True)
    failover.mark_cooldown("acct-2", risk_control=True)
    assert provider.has_model_capacity(other_model) is False


def test_model_echo_mismatch_detected():
    """首帧 model 回显不一致必须被识别（这是「问 A 答 B」的唯一硬证据）。"""
    assert upstream.model_echo_matches({"model": "sn-glm-5-3"}, "sn-glm-5-3") is True
    assert upstream.model_echo_matches({"model": "sn-other"}, "sn-glm-5-3") is False
    # 缺失回显不阻断：不是所有版本都回显
    assert upstream.model_echo_matches({}, "sn-glm-5-3") is True


# ---------------------------------------------------------------------------
# 4. 模型级限流只挡一个模型
# ---------------------------------------------------------------------------

def test_model_rate_limit_only_blocks_that_model(monkeypatch):
    """模型级 429 只挡「账号×模型」，同账号其它模型仍可用。"""
    failover._clear_all_cooldowns()
    monkeypatch.setattr(failover, "list_accounts",
                        lambda: [creds.AccountRef(id="acct-1", name="a",
                                                  priority=0, added_at=0)])

    assert [a.id for a in failover.available_accounts("sn-glm-5-3")] == ["acct-1"]

    failover.mark_model_cooldown("acct-1", "sn-glm-5-3", reason="429")
    # 被限流的模型：摘掉
    assert failover.available_accounts("sn-glm-5-3") == []
    # 其它模型：不受影响
    assert [a.id for a in failover.available_accounts("sn-kimi-k3")] == ["acct-1"]
    # 不指定模型（通道级判断）：账号本身没被冷却，仍算可用
    assert [a.id for a in failover.available_accounts()] == ["acct-1"]


def test_credit_exhaustion_cools_whole_account(monkeypatch):
    """积分耗尽（402）是账号级：整号停摆，不分模型。"""
    failover._clear_all_cooldowns()
    monkeypatch.setattr(failover, "list_accounts",
                        lambda: [creds.AccountRef(id="acct-2", name="b",
                                                  priority=0, added_at=0)])
    failover.mark_cooldown("acct-2", quota=True, reason="积分耗尽")
    assert failover.available_accounts("sn-glm-5-3") == []
    assert failover.available_accounts("sn-kimi-k3") == []


def test_rate_limit_signal_classification():
    assert failover.is_model_rate_limited(429, "user_model_rate_limited", "") is True
    assert failover.is_credit_exhausted(402, "", "") is True
    assert failover.is_credit_exhausted(429, "user_model_rate_limited", "") is False


# ---------------------------------------------------------------------------
# 5. 并发闸门
# ---------------------------------------------------------------------------

def test_concurrency_limiter_blocks_beyond_limit():
    """超过上限必须排队，不能直接打到上游（停摆 25 分钟的代价太高）。"""
    limiter = AccountConcurrencyLimiter(max_concurrent=2, queue_timeout_s=0.3)

    async def run():
        a = await limiter.acquire("acct")
        b = await limiter.acquire("acct")
        assert a is not None and b is not None
        # 第三个：排队超时后返回 None
        c = await limiter.acquire("acct")
        assert c is None
        # 释放一个后又能拿到
        a.release()
        d = await limiter.acquire("acct")
        assert d is not None
        b.release()
        d.release()

    asyncio.run(run())
    assert limiter.snapshot()["inflight"] == {}


def test_concurrency_limiter_per_account():
    """限流按账号隔离：一个账号占满不影响另一个。"""
    limiter = AccountConcurrencyLimiter(max_concurrent=1, queue_timeout_s=0.2)

    async def run():
        a = await limiter.acquire("acct-a")
        assert a is not None
        b = await limiter.acquire("acct-b")
        assert b is not None, "另一个账号不该被 A 的占满挡住"
        a.release()
        b.release()

    asyncio.run(run())


def test_lease_release_is_idempotent():
    """lease 重复 release 不能把计数减成负数（流式收尾路径会重复调）。"""
    limiter = AccountConcurrencyLimiter(max_concurrent=2, queue_timeout_s=0.2)

    async def run():
        lease = await limiter.acquire("acct")
        lease.release()
        lease.release()
        lease.release()
        assert limiter.inflight("acct") == 0

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 6. 目录与积分解析
# ---------------------------------------------------------------------------

def test_parse_catalog_real_structure():
    """解析上游**真实**目录形状：``data.categories[].models[]``。

    2026-11-23 实测踩过：我按 ``data`` 是 list 写解析器，一个模型都取不出来，
    于是 models.json 里手猜的名字被发出去，上游回
    ``100004 param model unsupport``（真实名字带版本后缀如 ``-1017``）。

    这条用真实响应结构锁住解析器。
    """
    payload = {"code": 0, "data": {"categories": [{
        "type": "chat", "default_model": "raccoon-090dd3",
        "models": [
            {"name": "raccoon-090dd3", "visible": False,
             "billing_effective_multiplier": 1},
            {"name": "sn-glm-5-3-flash", "visible": True,
             "billing_effective_multiplier": 0.2,
             "tags": ["general", "vision"],
             "params": {"context_window": 1000000, "max_tokens": 100000}},
            {"name": "sn-sensenova-6-8-flash-lite", "visible": True,
             "billing_effective_multiplier": 0,
             "tags": ["vision", "reasoning"],
             "params": {"context_window": 256000}},
        ],
    }]}}
    models = upstream.parse_catalog(payload)
    # visible=false 的内部代号不进对外列表
    assert [m["id"] for m in models] == [
        "sn-sensenova-6-8-flash-lite", "sn-glm-5-3-flash"]
    free = models[0]
    assert free["free"] is True and free["multiplier"] == 0.0
    assert free["context_window"] == 256000
    assert free["vision"] is True and free["reasoning"] is True
    paid = models[1]
    assert paid["free"] is False and paid["multiplier"] == 0.2
    assert paid["context_window"] == 1000000
    assert paid["max_output"] == 100000


def test_parse_catalog_missing_multiplier_defaults_to_paid():
    """倍率缺失按 1.0（付费）——不能默认当免费，否则会优先烧错额度。"""
    models = upstream.parse_catalog({"data": [{"model": "sn-x"}]})
    assert models[0]["multiplier"] == 1.0
    assert models[0]["free"] is False


def test_parse_balance_returns_empty_on_garbage():
    """拿不到余额返回空 dict，不能编 0（0 会被读成「没额度了」）。"""
    assert upstream.parse_balance(None) == {}
    assert upstream.parse_balance("nope") == {}
    assert upstream.parse_balance({"unrelated": 1}) == {}


def test_parse_balance_reads_daily_pool():
    parsed = upstream.parse_balance({"data": {
        "credits": 1234.5, "daily_points": 300.0, "daily_limit": 2100.0,
        "expire_at": 1795000000,
    }})
    assert parsed["credits"] == 1234.5
    assert parsed["daily_points"] == 300.0
    assert parsed["daily_limit"] == 2100.0
    assert parsed["expire_at"] == 1795000000


# ---------------------------------------------------------------------------
# 7. 凭据去重（多账号管理的关键）
# ---------------------------------------------------------------------------

def test_same_uid_upsert_updates_instead_of_duplicating(tmp_path, monkeypatch):
    """同 uid 重新导入必须就地更新——否则 30 天换一次 token 会堆出重复账号。

    重复行会让同一账号被当成两个号并发：既翻倍统计，又绕过按账号算的并发
    上限（正是把账号推向风控的路径）。
    """
    monkeypatch.setenv("RACCOON_STATE_DIR", str(tmp_path / "raccoon"))
    monkeypatch.setattr(creds, "_STORE",
                        creds.AccountStore(label="raccoon-test",
                                           state_dir_fn=creds.raccoon_state_dir,
                                           max_accounts=None))
    token = _fake_jwt(uid="Raccoon-pu-dup")
    first = creds.save_account_cred({"access_token": token, "uid": "Raccoon-pu-dup"})
    second = creds.save_account_cred({"access_token": token + "x", "uid": "Raccoon-pu-dup"})
    assert first.id == second.id
    assert len(creds.list_accounts()) == 1
    # priority/added_at 不变（重导不改变 failover 顺位）
    assert second.priority == first.priority

# ---------------------------------------------------------------------------
# 8. 登录请求体必须与上游口径一致（100004 回归）
# ---------------------------------------------------------------------------

def test_login_body_matches_upstream_spec():
    """登录请求体三处必须对齐，错一处就是 ``100004 params_unsupport_error``。

    2026-11-23 实测踩过：只加密密码、手机号传明文 + 用旧接口，上游直接回
    ``400 100004 params_unsupport_error``。三处分别是：

    1. 走 IAM 接口 ``/api/iam/v1/auth/login/password/phone``（不是旧
       ``login_with_password``——旧接口不再补发当天积分）；
    2. **手机号也要加密**（与密码同一个加密函数）；
    3. ``nation_code`` 带 ``+`` 前缀。
    """
    import base64
    import json as _json
    from unittest import mock

    def _jwt(uid="Raccoon-pu-x", exp=1797000000):
        h = base64.urlsafe_b64encode(_json.dumps({"alg": "none"}).encode()).rstrip(b"=")
        p = base64.urlsafe_b64encode(
            _json.dumps({"sub": uid, "exp": exp}).encode()).rstrip(b"=")
        return f"{h.decode()}.{p.decode()}.sig"

    captured = []

    class _Resp:
        def __init__(self, code, payload):
            self.status_code = code
            self._p = payload
            self.text = _json.dumps(payload)

        def json(self):
            return self._p

    def _fake_post(self, url, json=None, headers=None):
        captured.append({"url": url, "body": json, "headers": headers or {}})
        if "iam/confirm" in url:
            return _Resp(200, {"code": 0, "data": {}})
        return _Resp(200, {"code": 0, "data": {"access_token": _jwt()}})

    with mock.patch("httpx.Client.post", _fake_post):
        raccoon_login.login_with_password("+86 138-0000-1111", "testpass1234")

    login_req = captured[0]
    assert login_req["url"].endswith("/api/iam/v1/auth/login/password/phone"), \
        "必须走 IAM 接口：旧 login_with_password 不再补发当天每日积分"
    assert login_req["body"]["nation_code"] == "+86", "nation_code 要带 + 前缀"
    # 手机号必须是密文（明文会被上游判「参数不受支持」），且解出来是纯数字
    assert raccoon_login.decrypt_password(login_req["body"]["phone"]) == "13800001111"
    assert "+86" not in login_req["body"]["phone"]
    # 密码不得明文上网
    assert "testpass1234" not in login_req["body"]["password"]
    # IAM 确认是必需第二步：不确认的会话打 /api/web/* 全 400
    confirm = captured[1]
    assert confirm["url"].endswith("/api/web/auth/v1/iam/confirm")
    assert "xhx_token" in confirm["headers"]


def test_phone_normalization():
    """手机号归一：去分隔符与 +86/86 前缀（上游要纯数字，国家码单独传）。"""
    for raw in ("+86 138-0000-1111", "8613800001111", "138 0000 1111",
                "(138) 0000-1111", "13800001111"):
        assert raccoon_login.normalize_phone(raw) == "13800001111", raw


def test_sealed_password_is_not_decryptable_with_public_key():
    """落盘密文**不能**用上游那个公开 key 解开——否则等于没加密。

    这是「落盘用本机密钥」的核心断言：开源代码里能查到的 ``senseraccoon2023``
    必须解不开磁盘上的密文，只有本机 ``.secret`` 能解。
    """
    sealed = raccoon_login.seal_password("mysecretpassword")
    # 用上游公开 key 解：必须失败（解出乱码或抛错，不能等于原文）
    try:
        wrong = raccoon_login.decrypt_password(sealed)
    except Exception:  # noqa: BLE001 - 解不开是预期结果之一
        wrong = ""
    assert wrong != "mysecretpassword"
    # 用本机 key 解：必须正确
    assert raccoon_login.unseal_password(sealed) == "mysecretpassword"

# ---------------------------------------------------------------------------
# 9. 资源包展示：不许编上限（2026-11-23 用户实报回归）
# ---------------------------------------------------------------------------

def test_parse_bills_extracts_real_packs():
    """流水 → 资源包：每笔发放一个包，带金额与到期时间。

    上游 ``/points/v1/balance`` 只给汇总剩余量，看不出「有几个包」。
    真实包明细只在 ``/points/v2/bills?type=income`` 里。
    """
    payload = {"data": {"items": [
        {"event_name": "每日积分发放", "biz_type": "daily_grant", "points": 300,
         "grant_at": "2026-11-23T00:00:00+08:00",
         "expire_at": "2026-11-29T23:59:59+08:00"},
        {"event_name": "新人注册礼包", "biz_type": "reward_grant", "points": 3000,
         "grant_at": "2026-11-23T01:24:46+08:00"},
    ], "has_more": False}}
    bills = upstream.parse_bills(payload)
    assert len(bills) == 2
    # 快到期的排前面
    assert bills[0]["event"] == "每日积分发放"
    assert bills[0]["points"] == 300.0
    assert bills[0]["expire_at"].startswith("2026-11-29")
    assert bills[1]["event"] == "新人注册礼包"
    assert bills[1]["points"] == 3000.0
    assert bills[1]["expire_at"] == ""   # 无到期时间 = 永不过期


def test_used_derived_from_real_grants_not_invented():
    """「已用」必须由**上游真实数据**推出，不能按规则编。

    2026-11-23 用户实报：「我都没用过一点积分，不可能 2100 里只剩下 300」。
    我当时按「每天 300 × 7 天」推了个 2100 当上限，于是「剩 300」被算成
    「已用 1800 / 85.71%」——纯属编数。

    正确口径（两者都是上游给的）：

        已用 = Σ(未过期发放流水) − 当前可用积分

    用户账号实测：发放 300 + 3000 = 3300，balance 也 3300 → 已用 0，
    与其「一分没用」的自述一致。
    """
    from buddy_proxy.raccoon.provider import RaccoonProvider

    # 到期时间取「未来」而不是写死日期：2026-11-30 当天起，写死的
    # 2026-11-29 23:59:59 已过期，provider 会按过期丢弃该包（契约见
    # test_expired_packs_are_not_rendered），fixture 从此取不到「每日积分
    # 发放」，断言全部失配——CI 连续两天红（2026-11-30 实录）。
    tz = datetime.timezone(datetime.timedelta(hours=8))
    expire_at = (datetime.datetime.now(tz) + datetime.timedelta(days=6)
                 ).strftime("%Y-%m-%dT23:59:59+08:00")

    provider = RaccoonProvider()
    parsed = {"credits": 3300.0, "daily_points": 300.0,
              "reward_points": 3000.0, "monthly_points": 0.0, "topup_points": 0.0}
    bills = [
        {"event": "每日积分发放", "points": 300.0,
         "grant_at": "2026-11-23T00:00:00+08:00",
         "expire_at": expire_at},
        {"event": "新人注册礼包", "points": 3000.0, "grant_at": "", "expire_at": ""},
    ]
    items = provider._items_from_balance(parsed, "", bills)

    head = next(it for it in items if it["label"].endswith("积分总额"))
    assert head["total"] == 3300.0, "分母 = 未过期发放合计（上游流水之和）"
    assert head["remaining"] == 3300.0
    assert head["used"] == 0.0, "一分没用就必须是 0，不能是推算出来的 1800"
    assert head["percent"] == 0.0
    # 必须有 total+used 才能让现成组件画出进度条（head_only 会被跳过）
    assert not head.get("head_only"), "积分总额不能标 head_only，否则没有进度条"

    # 单包条目**不画进度条**：单笔发放没有可信上限
    packs = [it for it in items if it is not head]
    for it in packs:
        assert it.get("percent") is None, f"单包不该有百分比：{it}"
        assert it.get("total") is None, f"单包不该有分母：{it}"

    labels = [it["label"] for it in items]
    assert any("每日积分发放" in x for x in labels)
    assert any("新人注册礼包" in x for x in labels)


def test_used_reflects_actual_consumption():
    """真花了积分时，已用要跟着变（不是恒 0）。"""
    from buddy_proxy.raccoon.provider import RaccoonProvider

    provider = RaccoonProvider()
    # 发放 3300，只剩 2300 → 花了 1000
    parsed = {"credits": 2300.0}
    bills = [
        {"event": "每日积分发放", "points": 300.0, "grant_at": "", "expire_at": ""},
        {"event": "新人注册礼包", "points": 3000.0, "grant_at": "", "expire_at": ""},
    ]
    items = provider._items_from_balance(parsed, "", bills)
    head = next(it for it in items if it["label"].endswith("积分总额"))
    assert head["total"] == 3300.0
    assert head["used"] == 1000.0
    assert round(head["percent"], 1) == 30.3


def test_expired_grants_excluded_from_denominator():
    """已过期的发放不算进分母——否则「已用」会凭空变大。"""
    from buddy_proxy.raccoon.provider import RaccoonProvider

    provider = RaccoonProvider()
    parsed = {"credits": 3000.0}
    bills = [
        # 已过期（2020 年）
        {"event": "过期包", "points": 500.0, "grant_at": "",
         "expire_at": "2020-01-01T00:00:00+08:00"},
        {"event": "新人注册礼包", "points": 3000.0, "grant_at": "", "expire_at": ""},
    ]
    items = provider._items_from_balance(parsed, "", bills)
    head = next(it for it in items if it["label"].endswith("积分总额"))
    assert head["total"] == 3000.0, "过期包不进分母"
    assert head["used"] == 0.0


def test_no_bills_means_no_progress_bar():
    """拿不到流水时不画进度条（没有可信分母），只显示剩余量。"""
    from buddy_proxy.raccoon.provider import RaccoonProvider

    provider = RaccoonProvider()
    items = provider._items_from_balance({"credits": 3300.0}, "", [])
    for it in items:
        assert it.get("total") is None
        assert it.get("percent") is None
    assert any(it["remaining"] == 3300.0 for it in items)

def test_expire_ts_is_epoch_seconds_not_iso_string():
    """``expire_ts`` 必须是 **epoch 秒**，不能是 ISO 字符串。

    2026-11-23 用户实报「每日积分发放 · NaN-NaN-NaN 到期」：前端
    ``fmtExpireMmdd`` 按 ``new Date(ts * 1000)`` 算，传 ISO 字符串会得到
    Invalid Date → 渲染成 NaN-NaN-NaN。

    这条锁死契约：所有条目的 ``expire_ts`` 要么是 ``None``，要么是数字。
    """
    from buddy_proxy.raccoon.provider import RaccoonProvider

    # 同 test_used_derived_from_real_grants_not_invented：到期取未来，
    # 写死日期过了当口整个包被过期过滤掉（2026-11-30 CI 红）。
    tz = datetime.timezone(datetime.timedelta(hours=8))
    future_day = datetime.datetime.now(tz) + datetime.timedelta(days=6)
    expire_at = future_day.strftime("%Y-%m-%dT23:59:59+08:00")

    provider = RaccoonProvider()
    parsed = {"credits": 3300.0}
    bills = [
        {"event": "每日积分发放", "points": 300.0,
         "grant_at": "2026-11-23T00:00:00+08:00",
         "expire_at": expire_at},
        {"event": "新人注册礼包", "points": 3000.0, "grant_at": "", "expire_at": ""},
    ]
    items = provider._items_from_balance(parsed, "", bills)

    for it in items:
        exp = it.get("expire_ts")
        assert exp is None or isinstance(exp, (int, float)), (
            f"expire_ts 必须是 epoch 秒或 None，实际 {exp!r}（ISO 字符串会让前端"
            f"渲染成 NaN-NaN-NaN）：{it['label']}")

    # 有到期时间的那笔要转成正确的 epoch（就是上面构造的 23:59:59 +08:00）
    pack = next(it for it in items if "每日积分发放" in it["label"])
    assert pack["expire_ts"] is not None
    dt = datetime.datetime.fromtimestamp(pack["expire_ts"], tz)
    assert dt.date() == future_day.date()
    assert (dt.hour, dt.minute, dt.second) == (23, 59, 59)


def test_expired_packs_are_not_rendered():
    """已过期的资源包不渲染到面板——已作废、余额里已扣掉，显示出来会让用户
    以为还有额度可用（2026-11-25 用户实报「看着过期的发放积分，不知道是不是
    能用」）。与算 granted_total 时的过期过滤必须同口径。"""
    from buddy_proxy.raccoon.provider import RaccoonProvider

    provider = RaccoonProvider()
    parsed = {"credits": 3300.0}
    bills = [
        {"event": "已过期的每日发放", "points": 300.0, "grant_at": "",
         "expire_at": "2020-01-01T00:00:00+08:00"},   # 已过期
        {"event": "有效每日发放", "points": 300.0, "grant_at": "",
         "expire_at": "2099-12-31T23:59:59+08:00"},   # 未过期
        {"event": "永久包", "points": 3000.0, "grant_at": "", "expire_at": ""},
    ]
    items = provider._items_from_balance(parsed, "", bills)
    labels = [it["label"] for it in items]
    assert not any("已过期的每日发放" in x for x in labels), "过期包不该渲染"
    assert any("有效每日发放" in x for x in labels)
    assert any("永久包" in x for x in labels)


def test_single_pack_does_not_fake_remaining():
    """单包不能把「发放量」塞进 remaining——上游 /points/v2/bills 给的是发放
    了多少，不是还剩多少。之前塞进去会显示「剩 300 · 已用未知」，双重误导：
    300 不是真剩余，单包已用又拿不到（expense 流水不带包归属）。

    现在 remaining=None、发放量写进 note，前端走「无数字」分支只显示到期日。"""
    from buddy_proxy.raccoon.provider import RaccoonProvider

    provider = RaccoonProvider()
    parsed = {"credits": 3300.0}
    bills = [
        {"event": "每日积分发放", "points": 300.0, "grant_at": "",
         "expire_at": "2099-12-31T23:59:59+08:00"},
        {"event": "新人注册礼包", "points": 3000.0, "grant_at": "", "expire_at": ""},
    ]
    items = provider._items_from_balance(parsed, "", bills)
    # 总额行保留真剩余（= available），单包行不能有 remaining
    head = next(it for it in items if it["label"].endswith("积分总额"))
    assert head["remaining"] == 3300.0
    packs = [it for it in items if it is not head]
    assert packs, "应该有单包条目"
    for it in packs:
        assert it.get("remaining") is None, f"单包不能伪造剩余量：{it}"
        # 发放量必须写进 note（用户要知道这份包有多大）
        assert "发放" in (it.get("note") or ""), f"单包 note 应含发放量：{it}"

    # 无到期时间的包：expire_ts 必须是 None（组件据此不画到期）
    no_exp = next(it for it in items if "新人注册礼包" in it["label"])
    assert no_exp["expire_ts"] is None

# ---------------------------------------------------------------------------
# 10. 签到：以流水为准，金额进日历
# ---------------------------------------------------------------------------

def test_has_daily_grant_today_uses_bills_not_http():
    """今日是否签到只看流水里的 ``daily_grant``，不看接口返回码。

    上游对重复操作回 200 但余额不动（假成功），所以流水是唯一可信判据。
    """
    from datetime import datetime, timedelta, timezone

    tz = timezone(timedelta(hours=8))
    today = datetime.now(tz).replace(hour=10, minute=0, second=0, microsecond=0)
    yesterday = today - timedelta(days=1)

    bills = [
        {"biz_type": "daily_grant",
         "grant_at": today.isoformat(), "points": 300.0},
        {"biz_type": "reward_grant",
         "grant_at": today.isoformat(), "points": 3000.0},
    ]
    assert upstream.has_daily_grant_today(bills) is True

    # 只有昨天那笔 → 今天没签
    old = [{"biz_type": "daily_grant",
            "grant_at": yesterday.isoformat(), "points": 300.0}]
    assert upstream.has_daily_grant_today(old) is False

    # 有别的发放但没 daily_grant → 今天没签
    only_reward = [{"biz_type": "reward_grant",
                    "grant_at": today.isoformat(), "points": 3000.0}]
    assert upstream.has_daily_grant_today(only_reward) is False


def test_today_grant_points_comes_from_bill_not_hardcoded():
    """签到金额取流水里的 ``points``，**不硬编码 300**。

    上游调过面额（CodeArts 的活动从 1000 降到过 100），写死会与实际到账不符。
    """
    from datetime import datetime, timedelta, timezone

    from buddy_proxy.raccoon.provider import _today_daily_grant_points

    tz = timezone(timedelta(hours=8))
    today = datetime.now(tz).replace(hour=10, minute=0, second=0, microsecond=0)
    bills = [{"biz_type": "daily_grant", "grant_at": today.isoformat(),
              "points": 250.0}]
    assert _today_daily_grant_points(bills) == 250.0
    # 没有今天的发放 → None（不是 0，0 会把日历的合计糊掉）
    assert _today_daily_grant_points([]) is None


def test_next_daily_reset_is_next_midnight_cst():
    """下次发放时刻是次日 00:00（+08:00），且明确标 ``inferred``。

    上游没有「下次刷新」字段，是按「每天 00:00 发」的规则推的，界面要标注
    来源而不是说成上游契约。
    """
    from datetime import datetime, timedelta, timezone

    tz = timezone(timedelta(hours=8))
    now = datetime.now(tz).replace(hour=15, minute=30, second=0, microsecond=0)
    nxt = upstream.next_daily_reset_epoch(now=now.timestamp())
    dt = datetime.fromtimestamp(nxt, tz)
    assert dt.hour == 0 and dt.minute == 0
    assert dt.date() == (now + timedelta(days=1)).date()


def test_checkin_status_and_claim_carry_credits():
    """签到状态/领取都要带 ``credits``，日历侧边栏靠它显示「加了多少」。

    2026-11-23 改成多账号聚合后，单账号分支仍直接返回 ``"credits": credits``，
    多账号分支则累加进 ``status["credits"]``——两条路都必须带上。
    """
    import inspect

    from buddy_proxy.raccoon import quota
    from buddy_proxy.raccoon.provider import RaccoonProvider

    assert getattr(RaccoonProvider, "supports_checkin", False) is True
    # 单账号直通分支在 _checkin_for_account / _claim_for_account 里
    # （实现已拆到 quota.py，provider 上是转发，看实现源码才有意义）
    assert '"credits": credits' in inspect.getsource(
        quota._checkin_for_account)
    assert '"credits": credits' in inspect.getsource(
        quota._claim_for_account)
    # 多账号聚合分支：累加后写入
    for fn in (quota.checkin_status, quota.checkin_claim):
        src = inspect.getsource(fn)
        assert 'status["credits"] = total_credits' in src, \
            f"{fn.__name__} 的多账号分支要累加 credits（日历取这个值）"


def test_checkin_dates_feed_the_calendar():
    """签到必须回 ``checkin_dates``，否则「打卡日历」里看不到小浣熊。

    2026-11-23 用户实报「打卡日历里也没有展示小浣熊的」。日历靠各通道返回的
    ``checkin_dates`` 合并历史（见 ``BenefitsManager.snapshot``），raccoon 原来
    一个都不给。上游没有签到历史接口，只能从流水里的 ``daily_grant`` 反推。
    """
    import inspect

    from buddy_proxy.raccoon import quota
    from buddy_proxy.raccoon.provider import (
        RaccoonProvider,
        _daily_grant_dates,
    )

    # 单账号与多账号两条路都要带上（实现已拆到 quota.py）
    assert '"checkin_dates"' in inspect.getsource(
        quota._checkin_for_account)
    assert '"checkin_dates"' in inspect.getsource(
        quota._claim_for_account)
    assert '"checkin_dates": sorted(all_dates)' in inspect.getsource(
        quota.checkin_status)

    # 反推口径：只认 daily_grant，按 +08:00 取日期，去重排序
    bills = [
        {"biz_type": "daily_grant", "grant_at": "2026-11-23T00:00:05+08:00",
         "points": 300},
        {"biz_type": "daily_grant", "grant_at": "2026-11-22T00:00:03+08:00",
         "points": 300},
        {"biz_type": "daily_grant", "grant_at": "2026-11-23T00:00:05+08:00",
         "points": 300},   # 重复日期只留一条
        {"biz_type": "consume", "grant_at": "2026-11-21T10:00:00+08:00",
         "points": -2},    # 消费流水不是签到
    ]
    assert _daily_grant_dates(bills) == ["2026-11-22", "2026-11-23"]

# ---------------------------------------------------------------------------
# 11. 流式必须直通（不能过 gemini 转换器）
# ---------------------------------------------------------------------------

def test_chat_path_is_billing_v2():
    """v1 会正常回答却不扣分、不出账；聊天端点必须固定在计费的 v2。"""
    from buddy_proxy.raccoon.upstream import CHAT_PATH

    assert CHAT_PATH == "/api/web/llm/v2/chat/completions"


def test_upstream_chat_always_non_stream():
    """上游 chat 请求保持非流式，客户端流式响应由本地合成。

    v2 恢复计费后不顺便切换原生 SSE，避免修计费时引入另一组流式变化。
    这条直接锁 ``forward`` 的源码：``build_chat_body`` 的 stream 参数必须是
    字面量 ``False``，且 ``client.send`` 的 stream 也必须是 ``False``。
    改成 ``stream=stream`` 当场红。
    """
    import inspect

    from buddy_proxy.raccoon.provider import RaccoonProvider

    src = inspect.getsource(RaccoonProvider.forward)
    code = [ln.strip() for ln in src.splitlines()
            if not ln.lstrip().startswith("#")]
    assert any("build_chat_body(body, model=upstream_model, stream=False)" in ln
               for ln in code), "上游 chat body 必须强制 stream=False"
    assert not any("stream=stream" in ln for ln in code), \
        "不能把客户端的 stream 透给上游——当前出口使用本地合成"
    # 客户端要流式时走合成
    assert "_synthesize_openai_stream" in src
    assert "_synthesize_anthropic_stream" in src


def test_synthesize_openai_stream_emits_full_frame_sequence():
    """合成流要产出完整的 OpenAI SSE 帧序列，usage 不能丢。

    帧序：role → content → finish_reason → usage → [DONE]。
    usage 必须保留——metrics 靠它记 token，丢了就是「日志里看不到 token」。
    """
    import asyncio

    from buddy_proxy.raccoon.provider import _synthesize_openai_stream

    payload = {
        "id": "chatcmpl-1", "created": 1700000000,
        "model": "sn-deepseek-v4-1-flash-1017",
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": "4"}}],
        "usage": {"prompt_tokens": 37, "completion_tokens": 33,
                  "total_tokens": 70},
    }

    async def run():
        return [c async for c in _synthesize_openai_stream(payload, "m")]

    out = asyncio.run(run())
    joined = "".join(out)
    assert '"role": "assistant"' in joined
    assert '"content": "4"' in joined
    assert '"finish_reason": "stop"' in joined
    assert '"prompt_tokens": 37' in joined, "usage 帧必须保留"
    assert joined.rstrip().endswith("data: [DONE]")
    # usage 帧的 choices 必须是空数组（OpenAI 兼容口径）
    usage_line = next(ln for ln in joined.splitlines() if '"usage"' in ln)
    assert '"choices": []' in usage_line


def test_synthesize_openai_stream_keeps_reasoning_and_tool_calls():
    """合成流要保留 reasoning_content 与 tool_calls（agent 客户端全靠后者）。

    tool_calls 丢了的症状是「跑一次就停」而不是报错，很难查。
    """
    import asyncio

    from buddy_proxy.raccoon.provider import _synthesize_openai_stream

    payload = {
        "id": "c", "created": 1, "model": "m",
        "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": None,
            "reasoning_content": "想想",
            "tool_calls": [{"id": "call_1", "type": "function",
                            "function": {"name": "f", "arguments": "{}"}}],
        }}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
    }

    async def run():
        return [c async for c in _synthesize_openai_stream(payload, "m")]

    joined = "".join(asyncio.run(run()))
    assert "想想" in joined, "reasoning_content 不能丢"
    assert '"call_1"' in joined, "tool_calls 不能丢"
    assert '"tool_calls"' in joined
    assert '"finish_reason": "tool_calls"' in joined


def test_synthesize_releases_lease_even_on_error():
    """合成流出错也必须释放 lease（否则并发名额永久泄漏）。

    2026-11-23 用户实报「raccoon 越来越慢，最后全是 429」就是 lease 泄漏：
    每断开一次漏一个名额，漏满（每账号 2）就永久拿不到。
    """
    import asyncio

    from buddy_proxy.raccoon.provider import _synthesize_openai_stream

    class _Lease:
        def __init__(self):
            self.released = 0

        def release(self):
            self.released += 1

    lease = _Lease()
    # choices 是字符串而不是 list → 访问 [0] 抛 TypeError
    bad = {"choices": "not-a-list"}

    async def run():
        try:
            async for _ in _synthesize_openai_stream(bad, "m", lease=lease):
                pass
        except Exception:  # noqa: BLE001
            pass

    asyncio.run(run())
    assert lease.released == 1, "异常路径也必须释放 lease"


def test_multiplier_label_for_model_page():
    """模型页 tag 位显示积分倍率，``x0`` 显式标「限免」。"""
    from buddy_proxy.web.ui.models_api import _multiplier_label

    assert _multiplier_label({"multiplier": 0}) == "x0 限免"
    assert _multiplier_label({"multiplier": 0.25}) == "x0.25"
    assert _multiplier_label({"multiplier": 1.0}) == "x1"
    # 没有倍率字段的通道不显示（不能编一个）
    assert _multiplier_label({}) is None
    assert _multiplier_label({"multiplier": True}) is None

# ---------------------------------------------------------------------------
# 12. 积分消耗进 metrics（按笔数×倍率，不是按 token 估算）
# ---------------------------------------------------------------------------

def test_credit_uses_balance_delta_not_multiplier():
    """积分必须用**余额差**结算，不能按倍率瞎算。

    2026-11-23 实测证伪了「1 × 倍率」：同一模型倍率固定，但短请求扣 2 分、
    中等扣 10、长扣 14——差 7 倍。说明它**按 token 量计费**，倍率只是单价
    系数。凭倍率算出来的数字与账单完全不符。

    正确口径：请求前后各读一次余额，差值就是本条消耗（与 antigravity 的
    池水位落差同一个思路）。账单流水虽记了 ``points=-2``，但不带模型名和
    请求 id，无法归属到具体请求。
    """
    from buddy_proxy.raccoon.provider import RaccoonProvider

    provider = RaccoonProvider()

    # 正常下降：差值就是消耗
    frame: dict = {}
    provider._settle_credit(frame, 3300.0, 3298.0)
    assert frame["ag_credit"] == 2.0
    # 这是「余额相减」推出来的，不是接口返回的单次扣费 → **不能**自标精确
    assert frame.get("ag_credit_exact") is not True

    # 余额没动 / 反而涨了 → 不写（面板记 —，不拿 0 冒充免费）
    for before, after in ((3300.0, 3300.0), (3300.0, 3301.0)):
        f: dict = {}
        provider._settle_credit(f, before, after)
        assert "ag_credit" not in f, f"余额没降就不该记：{before}→{after}"

    # 读不到余额 → 不写
    for before, after in ((None, 3298.0), (3300.0, None)):
        f = {}
        provider._settle_credit(f, before, after)
        assert "ag_credit" not in f


def test_no_multiplier_based_credit_remains():
    """确认「按倍率算积分」的实现已经彻底删掉（防止回退）。"""
    import inspect

    from buddy_proxy.raccoon import provider as raccoon_provider

    src = inspect.getsource(raccoon_provider)
    assert "_request_credit" not in src, (
        "按倍率算积分的 _request_credit 必须删掉——它与真实账单不符")


def test_credit_not_marked_exact():
    """余额差**不能**标 ``ag_credit_exact``：它不是接口返回的单次扣费。

    历史：这里原先断言 ``ag_credit_exact = True``，理由写的是「小浣熊的倍率
    是上游明文规则」——那个理由早就不成立了（按倍率算积分的实现已被证伪并
    删掉，见上一个测试）。现在的口径是请求前后余额相减，上游没有任何接口
    告诉我们「本条扣了几分」，并发时差值还会互相污染。

    2026-11-24 用户定规矩：**不是接口返回的，日志里的积分一律带 ≈**。所以
    不标 exact，让 observability 记成 ``credit_estimated=True``，面板显示「≈N」，
    与 kiro/qoder 那种接口实扣的字段区分开。
    """
    import inspect

    from buddy_proxy.raccoon import quota

    # 实现已拆到 quota.py，provider 上只剩转发
    src = inspect.getsource(quota._settle_credit)
    assert 'frame["ag_credit"] = delta' in src
    assert 'frame["ag_credit_exact"] = True' not in src, (
        "余额差不是接口实扣，不能自标精确——否则面板上和 kiro/qoder 的真实字段长得一样")


def test_raccoon_frame_credit_is_rendered_as_estimated():
    """端到端：raccoon 的 frame 结算值经 observability 必须被标成估算。"""
    from buddy_proxy.codebuddy_provider.observability import _credit_or_estimate, _frame_credit
    from buddy_proxy.raccoon.provider import RaccoonProvider

    frame = {}
    RaccoonProvider()._settle_credit(frame, 3300.0, 3298.0)
    settled = _frame_credit(frame)
    assert settled == 2.0
    # observability 的分支：settled 非 None → credit = settled，
    # credit_estimated = not ag_credit_exact  →  True
    assert not bool(frame.get("ag_credit_exact"))
    # 没有接口 credit 时估算路径返回 None，不干扰上面的判断
    assert _credit_or_estimate("raccoon", "sn-x", {"credit": None, "prompt_tokens": 0,
                                                   "completion_tokens": 0}) == (None, False)

def test_anthropic_stream_emits_content_blocks():
    """anthropic 出口必须真的产出 content_block，不能只有 start/stop。

    2026-11-23 实测：最初走了 ``gemini._to_anthropic_stream``（按 Gemini 事件
    形状解析），结果整条流只有 ``message_start`` 紧跟 ``message_stop``，
    **没有一个 content_block**——客户端拿到空回复。这与 openai 出口踩的是
    同一个坑（上游是 OpenAI 形态，不能过 Gemini 的转换器）。

    改用 ``AnthropicStreamConverter``（mimo/copilot/ark 同款，本来就吃
    OpenAI chunk）。上游统一非流式后，输入换成**本地合成的 chunk**，
    但转换器不变——这条测试锁的是「有 content_block」这个结果。
    """
    import asyncio

    from buddy_proxy.raccoon.provider import _synthesize_anthropic_stream

    payload = {
        "id": "c", "created": 1, "model": "sn-glm-5-3-flash",
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": "OK"}}],
        "usage": {"prompt_tokens": 15, "completion_tokens": 3},
    }

    async def run():
        return [ev async for ev in
                _synthesize_anthropic_stream(payload, "sn-glm-5-3-flash")]

    joined = "".join(asyncio.run(run()))
    assert "message_start" in joined
    assert "content_block_start" in joined, "必须有内容块（否则客户端拿到空回复）"
    assert "OK" in joined, "内容必须进 content_block"
    assert "message_stop" in joined, "必须有收尾事件"
    assert "content_block_delta" in joined
    assert "content_block_stop" in joined
    # usage 要透传（message_delta 里带 input/output）
    assert '"input_tokens": 15' in joined or '"input_tokens":15' in joined


def test_raccoon_never_uses_gemini_stream_converters():
    """raccoon 模块里不能出现 gemini 的流转换器（同一个坑）。

    2026-11-23 实测：上游是 OpenAI 形态（``choices``/``usage``），却过了
    ``gemini._to_anthropic_stream`` / ``_to_openai_stream``——它们按 Gemini
    形状（``candidates``/``parts``）解析，整条流被当成「没有语义事件」丢掉：
    anthropic 出口只剩 message_start/stop、没有 content_block；openai 出口
    客户端拿不到内容、metrics 里 token 恒为 0。

    上游非流式 + 本地合成后，输入是合成 chunk、仍走
    ``AnthropicStreamConverter``（它本来就吃 OpenAI chunk）。这条守卫整个
    模块，比只查某一个函数更难绕过。
    """
    import inspect

    from buddy_proxy.raccoon import provider as raccoon_provider
    from buddy_proxy.raccoon import synthesize as raccoon_synth

    # 2026-12-06 起出口合成器搬到 raccoon/synthesize.py，守卫整个包而不只是
    # provider.py——搬走的那一半同样不能引 gemini 的流转换器。
    src = inspect.getsource(raccoon_provider) + inspect.getsource(raccoon_synth)
    code_lines = [ln for ln in src.splitlines()
                  if not ln.lstrip().startswith("#")]
    offenders = [ln.strip() for ln in code_lines
                 if "_to_anthropic_stream(" in ln or "_to_openai_stream(" in ln]
    assert not offenders, (
        "raccoon 不能引 gemini 的流转换器——上游是 OpenAI 形态，"
        f"转换会把整条流当无语义事件丢掉：{offenders}")
    # 必须用吃 OpenAI chunk 的那个
    assert "AnthropicStreamConverter" in src

def test_account_risk_control_is_account_level_not_model_level():
    """``200108`` 账号风控必须整号长冷却，不能降级成模型级。

    2026-11-23 实测：账号已被风控时，我的代码把它当模型级限流处理，结果
    同一秒打出 4 条 429（每个模型都去撞一次）——持续给上游发「异常调用」
    信号，风控窗口越拉越长。

    正确行为：整号长冷却，所有模型都不再尝试。
    """
    from buddy_proxy.raccoon import failover

    # 识别
    assert failover.is_account_risk_control(
        429, "200108", "系统检测到当前账号存在异常调用") is True
    assert failover.is_account_risk_control(
        429, "", "200108 系统检测到当前账号存在异常调用") is True
    # 模型级限流不能被误判成账号风控
    assert failover.is_account_risk_control(
        429, "user_model_rate_limited", "") is False

    # 冷却时长：12 小时起（不是模型级那种 60 秒）。
    # 原来这里是 1800（30 分钟），但那是 2026-11-23 凭感觉取的，没有实测依据。
    # 2026-11-29 用 52 次真实风控事件反查，上游实际封 min=116 / 中位=408 /
    # max=870 分钟——30 分钟覆盖 0/52，每次都必然再撞一次。
    assert failover._RISK_CONTROL_COOLDOWN_S == 43200.0
    assert failover._RISK_CONTROL_COOLDOWN_S > 3600.0, "风控是账号级长封，不能是小时级以下"


# ---------------------------------------------------------------------------
# 7. lease 泄漏：客户端断开时必须释放并发名额
# ---------------------------------------------------------------------------

def test_synthesize_stream_releases_lease_when_cancelled():
    """客户端断开（cancel）时 lease 必须释放——否则名额被永久吃掉。

    2026-11-23 用户实报「小浣熊越来越慢，最后全是 429」的根因：结算在
    ``lease.release()`` 之前 await，客户端中途断开时 ``CancelledError`` 打在
    结算上——它继承 ``BaseException``，``except Exception`` 兜不住，于是跳过
    释放。每断开一次漏一个名额（每账号上限 2），漏满就永久拿不到，全通道
    停摆；症状极具误导性：上游正常，本地却排队 90s 报「并发排队超时」。

    上游非流式 + 本地合成后，结算挪到合成流收尾，对象换成
    ``_synthesize_openai_stream``。锁的语义不变：cancel 打在结算那个 await
    上，名额仍要还回来。

    ⚠️ 两个坑（都踩过）：
    1. 结算必须**真的阻塞住**。合成流产帧是瞬间完成的，结算立刻返回的话，
       cancel 打上去时流早跑完、lease 早释放过——测试在「漏释放」的实现上也
       绿（假绿）。
    2. ``_balance_now`` 跑在 ``asyncio.to_thread`` 里，**线程本身不可 cancel**，
       ``asyncio.run`` 退出时会 join 线程池。所以这里的 sleep 必须短（0.3s），
       否则测试要陪着线程睡完（踩过：写 5s 导致 pytest 卡住）。
    """
    from buddy_proxy.raccoon.provider import _synthesize_openai_stream

    class _Lease:
        def __init__(self):
            self.released = 0

        def release(self):
            self.released += 1

    class _SlowProvider:
        def _balance_now(self, token):
            # 睡够长，保证 cancel 一定打在结算的 await 上。这里不能太短：
            # 0.3s 时结算已经跑完并正常释放了，前提校验会报「期间不该已释放」
            # （实测踩过）。线程本身不可 cancel，asyncio.run 退出时会 join 它，
            # 所以这个值也决定测试总耗时——1s 是「稳定卡住」与「不拖慢」的折中。
            time.sleep(1.0)
            return 1.0

        def _settle_credit(self, *a, **k):
            pass

    payload = {"id": "c", "created": 1, "model": "m",
               "choices": [{"index": 0, "finish_reason": "stop",
                            "message": {"role": "assistant", "content": "hi"}}],
               "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                         "total_tokens": 2}}
    lease = _Lease()

    async def run():
        stream = _synthesize_openai_stream(
            payload, "m", lease=lease, provider=_SlowProvider(),
            access_token="tok", balance_before=1.0,
        )
        seen_usage = False

        async def consume():
            nonlocal seen_usage
            async for frame in stream:
                if '"usage"' in frame:
                    seen_usage = True

        task = asyncio.create_task(consume())
        for _ in range(100):          # 等它进入结算阶段
            await asyncio.sleep(0.01)
            if seen_usage:
                break
        assert seen_usage, "usage 帧应该已经发出（说明已进入结算阶段）"
        await asyncio.sleep(0.1)
        assert lease.released == 0, "结算期间名额不该已释放（前提校验）"
        task.cancel()                 # 客户端断开，CancelledError 打在结算上
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run())
    assert lease.released == 1, (
        "cancel 后 lease 没有释放——名额泄漏，漏满 max_concurrent 后"
        "整个通道会永久 429"
    )


# ---------------------------------------------------------------------------
# 12. 设备绑定（200108 风控的真正根因）
# ---------------------------------------------------------------------------

def test_bind_device_body_uses_upstream_field_names():
    """绑定请求体字段名/枚举值都是上游契约，写错就绑不上（= 迟早被风控）。

    2026-11-23 用户问「这个异常是由什么引发的，得定位出来、修掉，不然新号
    还是会被风控」。挖出来的根因：原来发的是 ``{"device_id": ...}``，而上游
    要 ``client_device_id``——绑定请求**一直 400**，设备从未绑上，``user_info``
    永远 ``trusted: false / reason: session_without_bound_device``。所有模型
    调用都来自未绑定设备的会话，累积后整号风控。

    这条测试锁住那串逐个试出来的字段（少一个上游就回 params_empty_error）。
    """
    from buddy_proxy.raccoon.upstream import bind_device_body

    body = bind_device_body("dev-abc")
    required = {
        "client_device_id", "client_device_id_source", "client_platform",
        "client_version", "device_name", "os", "os_version", "application",
        "push_permission",
    }
    missing = required - set(body)
    assert not missing, f"绑定请求体缺字段（上游会回 params_empty_error）：{missing}"
    assert body["client_device_id"] == "dev-abc"
    # 枚举值的坑：只认 denied，且 os_version 必须是版本号格式
    assert body["push_permission"] == "denied", \
        "push_permission 只认 denied，default/granted 会 invalid_push_endpoint"
    assert body["os_version"][0].isdigit(), \
        "os_version 必须是版本号格式，写 'web' 会 format invalid"


def test_chat_headers_carry_device_id():
    """模型调用必须带设备头，否则「已绑定设备 + 陌生会话」仍被判异常。

    绑定只是第一步：绑定成功后上游按设备认会话，聊天请求却不声明自己属于
    那台设备，等于未绑定设备在调模型——风控照样触发。
    """
    from buddy_proxy.raccoon.upstream import build_headers

    bare = build_headers("tok")
    assert "X-Client-Device-ID" not in bare, "不给 device_id 时不带设备头（兼容旧调用）"

    full = build_headers("tok", "dev-xyz")
    assert full["X-Client-Device-ID"] == "dev-xyz"
    for key in ("X-Client-Platform", "X-Client-Version", "X-Raccoon-Language"):
        assert key in full, f"聊天请求缺浏览器指纹头 {key}"
    # 认证双形态不能被设备头挤掉
    assert full["Authorization"] == "Bearer tok"
    assert "xhx_token=tok" in full["Cookie"]


def test_page_boot_and_chat_share_the_same_device_fingerprint():
    """签到（页面启动）与聊天的设备头必须一致。

    两边不一致上游会当成两台设备，等于自己把绑定作废。
    """
    from buddy_proxy.raccoon.upstream import build_headers, page_boot_requests

    chat = build_headers("tok", "dev-xyz")
    boot = page_boot_requests("tok", "dev-xyz", "https://example.com")
    boot_headers = boot[0][2]
    for key in ("X-Client-Device-ID", "X-Client-Platform", "X-Client-Version",
                "X-Raccoon-Language", "Accept-Language"):
        assert chat.get(key) == boot_headers.get(key), \
            f"{key} 在聊天与页面启动之间不一致（上游会当两台设备）"


def test_ensure_device_bound_is_best_effort(monkeypatch):
    """绑定失败不能阻断转发——它是加固动作，不是前置条件。"""
    from buddy_proxy.raccoon import provider as prov

    prov._bound_ok.clear()
    prov._bind_retry_after.clear()

    def boom(*a, **k):
        raise RuntimeError("network down")

    monkeypatch.setattr(prov.httpx, "Client", boom)
    # 不抛异常
    prov._ensure_device_bound("acct-x", "tok")
    assert "acct-x" not in prov._bound_ok, "失败不该标记为已绑定"
    assert "acct-x" in prov._bind_retry_after, "失败要记重试时刻，别每个请求都撞"


def test_gate_only_handles_non_stream():
    """闸门只处理非流式响应，不能再出现读 SSE 的分支。

    上游请求全部非流式，客户端要流式由合成流负责。以前闸门里有一条读
    ``aiter_lines()`` 的 SSE 分支，改成全非流式之后不可达；
    留着会让后来者以为流式仍走上游，排查时往错的方向找。

    这条锁两个点：签名里没有 ``stream`` 参数、源码里没有 ``aiter_lines``。
    """
    import inspect

    from buddy_proxy.raccoon.provider import RaccoonProvider

    sig = inspect.signature(RaccoonProvider._gate_first_event)
    assert "stream" not in sig.parameters, (
        "闸门不该再有 stream 参数——上游只有非流式一条路")

    src = inspect.getsource(RaccoonProvider._gate_first_event)
    # 去掉 docstring 再判：docstring 里**应该**说明「以前有 SSE 分支、为什么
    # 删掉」，那是必要的历史记录，不算实现。只查真正的代码行。
    body = src.split('"""')
    code_src = body[0] + (body[2] if len(body) > 2 else "")
    code = [ln for ln in code_src.splitlines() if not ln.lstrip().startswith("#")]
    assert not any("aiter_lines" in ln for ln in code), (
        "闸门里不该再读 SSE——上游非流式，那段分支不可达")
    assert "_GATE_BUFFER_MAX_LINES" not in code_src, "缓冲行上限随 SSE 分支一起删掉了"


def test_no_orphan_stream_timeout_constant():
    """``_TIMEOUT_STREAM`` 不该再存在（上游只有非流式，它是孤儿）。

    留着会让人以为流式还单独走一套超时，实际所有请求都吃
    ``_TIMEOUT_NONSTREAM``。这条顺便把「首字延迟受 read 超时约束」这个后果
    记在测试里。
    """
    from buddy_proxy.raccoon import provider

    assert not hasattr(provider, "_TIMEOUT_STREAM"), (
        "_TIMEOUT_STREAM 已无使用者，删掉；上游只有非流式一条路")
    assert provider._TIMEOUT_NONSTREAM.read == 60.0, (
        "非流式 read 超时是「整条响应」上限，客户端流式的首字延迟也受它约束；"
        "60s 是刻意收的——超时就该立刻失败换号，不能吃满 300s")


# ---------------------------------------------------------------------------
# 工具调用：截断的半截参数必须丢弃
# ---------------------------------------------------------------------------
def _tool_frames(payload):
    """跑合成器，收集所有 tool_call 帧和 finish_reason。"""
    import json as _json

    from buddy_proxy.raccoon import provider

    async def _run():
        tools, finishes = [], []
        async for frame in provider._synthesize_openai_stream(payload, "m"):
            if not frame.startswith("data: "):
                continue
            body = frame[len("data: "):].strip()
            if body == "[DONE]":
                break
            for choice in _json.loads(body).get("choices") or []:
                delta = choice.get("delta") or {}
                tools.extend(delta.get("tool_calls") or [])
                if choice.get("finish_reason"):
                    finishes.append(choice["finish_reason"])
        return tools, finishes

    return asyncio.run(_run())


def _payload(args: str, finish_reason: str):
    return {
        "id": "x", "created": 1, "model": "m",
        "choices": [{
            "message": {"content": "", "tool_calls": [{
                "index": 0, "id": "c1", "type": "function",
                "function": {"name": "Grep", "arguments": args},
            }]},
            "finish_reason": finish_reason,
        }],
        "usage": {},
    }


def test_truncated_tool_arguments_are_dropped():
    """被 max_tokens 截断时，半截 JSON 参数不能发给客户端。

    实测 sn-kimi-k3-1-pro：``max_tokens=40`` 返回 ``'{"path":"src'``、
    ``max_tokens=50`` 返回 ``'{"path":"src'``——都是**不完整 JSON**。原样发出
    后，客户端（Kimi）解析失败，报的就是用户看到的
    ``invalid_tool_arguments: Tool call "Grep" ... must have required
    property 'pattern'``。看着像代理丢了参数，其实上游根本没传完。
    """
    tools, finishes = _tool_frames(_payload('{"path":"src', "length"))
    assert tools == [], "半截参数的 tool_call 必须整条丢弃"
    assert finishes == ["length"], "截断语义要保留，客户端据此重试"


def test_truncated_but_complete_arguments_are_kept():
    """参数恰好完整（只是后面没输出了）时不能误丢。"""
    tools, finishes = _tool_frames(_payload('{"pattern":"foo"}', "length"))
    assert len(tools) == 1, "参数是合法 JSON 就该照常发"
    assert tools[0]["function"]["arguments"] == '{"pattern":"foo"}'
    assert finishes == ["length"]


def test_complete_tool_call_is_unaffected():
    """正常（未截断）的工具调用行为不变。"""
    tools, finishes = _tool_frames(_payload('{"pattern":"foo"}', "tool_calls"))
    assert len(tools) == 1
    assert finishes == ["tool_calls"]


def test_tool_index_is_enumeration_order():
    """index 按枚举序号重新编号。

    上游实测**会**自己编号（两个调用返回 0/1），所以这不是修上游的 bug；
    但 index 是流式协议的聚合键，让「发出的 index」与「帧顺序」严格对应，
    参数才不会落到错误的工具上。
    """
    import json as _json

    from buddy_proxy.raccoon import provider

    payload = {
        "id": "x", "created": 1, "model": "m",
        "choices": [{
            "message": {"content": "", "tool_calls": [
                # 故意让上游给的 index 与顺序不一致
                {"index": 5, "id": "a", "type": "function",
                 "function": {"name": "Grep", "arguments": '{"pattern":"x"}'}},
                {"index": 2, "id": "b", "type": "function",
                 "function": {"name": "Glob", "arguments": '{"pattern":"y"}'}},
            ]},
            "finish_reason": "tool_calls",
        }],
        "usage": {},
    }

    async def _run():
        out = []
        async for frame in provider._synthesize_openai_stream(payload, "m"):
            if not frame.startswith("data: "):
                continue
            body = frame[len("data: "):].strip()
            if body == "[DONE]":
                break
            for choice in _json.loads(body).get("choices") or []:
                for tc in (choice.get("delta") or {}).get("tool_calls") or []:
                    out.append(tc)
        return out

    calls = asyncio.run(_run())
    assert [c["index"] for c in calls] == [0, 1], "index 必须重编号成 0、1"
    assert [c["function"]["name"] for c in calls] == ["Grep", "Glob"]


def test_both_synthesis_paths_share_tool_call_filtering():
    """两条合成路径必须共用 _iter_usable_tool_calls。

    review 时发现：第一版只在 OpenAI 合成路径里做了截断丢弃，anthropic
    合成路径照样把半截参数发出去（实测非流式 max_tokens=55 直接返回
    ``'{"'``）。这种「修一条漏一条」最容易复发，所以直接锁两条路径的
    公共入口，并验证行为一致。
    """
    import json as _json

    from buddy_proxy.raccoon import provider

    # 半截参数：两条路径都必须丢掉
    truncated = [{
        "index": 0, "id": "c1", "type": "function",
        "function": {"name": "Grep", "arguments": '{"'},
    }]
    assert provider._iter_usable_tool_calls(truncated, "length") == []

    # 完整参数：保留并重编号
    good = [
        {"index": 7, "id": "a", "type": "function",
         "function": {"name": "Grep", "arguments": '{"pattern":"x"}'}},
        {"index": 3, "id": "b", "type": "function",
         "function": {"name": "Glob", "arguments": '{"pattern":"y"}'}},
    ]
    out = provider._iter_usable_tool_calls(good, "tool_calls")
    assert [c["index"] for c in out] == [0, 1]

    # 非 tool_calls 的元素直接跳过，不能 AttributeError
    assert provider._iter_usable_tool_calls(["junk", None], "length") == []

    # 源码层面确认两个合成函数都调用了它
    import inspect

    for fn in (provider._synthesize_openai_stream,
               provider._synthesize_anthropic_stream):
        src = inspect.getsource(fn)
        assert "_iter_usable_tool_calls(" in src, (
            f"{fn.__name__} 没走公共过滤，截断参数会从这里漏出去")


def test_nonstream_payload_drops_truncated_tool_arguments():
    """**非流式**返回前必须清掉半截参数。

    这是漏掉的那条路径：``forward`` 里非流式直接
    ``return JSONResponse(content=payload)``，**不经过** ``_synthesize_*``
    那两条合成函数。所以第一版只在合成路径加过滤时，非流式实测仍然返回
    ``arguments: '{'``，用户看到的还是
    ``invalid_tool_arguments: must have required property 'pattern'``。

    修复前后实测（``sn-kimi-k3-1-pro``，同一句 prompt）：

        修复前 mt=40 → finish=length, arguments='{'
        修复后 mt=40 → finish=length, 无 tool_calls
    """
    from buddy_proxy.raccoon.provider import _sanitize_payload_tool_calls

    payload = {
        "choices": [{
            "finish_reason": "length",
            "message": {
                "role": "assistant", "content": "",
                "tool_calls": [{
                    "index": 0, "id": "c1", "type": "function",
                    "function": {"name": "Grep", "arguments": "{"},
                }],
            },
        }],
    }
    out = _sanitize_payload_tool_calls(payload)
    assert "tool_calls" not in out["choices"][0]["message"], (
        "半截参数必须整条删掉；留空数组会让客户端以为「有调用但内容为空」")
    assert out["choices"][0]["finish_reason"] == "length"


def test_nonstream_payload_keeps_complete_tool_calls():
    """完整参数要原样保留（含上游给的 index）。"""
    from buddy_proxy.raccoon.provider import _sanitize_payload_tool_calls

    payload = {
        "choices": [{
            "finish_reason": "tool_calls",
            "message": {"tool_calls": [{
                "index": 0, "id": "a", "type": "function",
                "function": {"name": "Grep", "arguments": '{"pattern":"x"}'},
            }]},
        }],
    }
    out = _sanitize_payload_tool_calls(payload)
    tcs = out["choices"][0]["message"]["tool_calls"]
    assert len(tcs) == 1
    assert json.loads(tcs[0]["function"]["arguments"]) == {"pattern": "x"}


def test_nonstream_payload_partial_drop_keeps_the_good_one():
    """一条截断一条完整时，只丢坏的那条。"""
    from buddy_proxy.raccoon.provider import _sanitize_payload_tool_calls

    payload = {
        "choices": [{
            "finish_reason": "length",
            "message": {"tool_calls": [
                {"index": 0, "id": "a", "type": "function",
                 "function": {"name": "Grep", "arguments": '{"pattern":"x"}'}},
                {"index": 1, "id": "b", "type": "function",
                 "function": {"name": "Glob", "arguments": '{"patt'}},
            ]},
        }],
    }
    out = _sanitize_payload_tool_calls(payload)
    tcs = out["choices"][0]["message"]["tool_calls"]
    assert [t["function"]["name"] for t in tcs] == ["Grep"]


@pytest.mark.parametrize("payload", [
    None, {}, {"choices": None}, {"choices": []},
    {"choices": [{}]}, {"choices": [{"message": None}]},
    {"choices": [{"message": {"tool_calls": "not-a-list"}}]},
])
def test_nonstream_sanitize_tolerates_odd_payloads(payload):
    """畸形 payload 不能崩——错误处理本身变成 500 就本末倒置了。"""
    from buddy_proxy.raccoon.provider import _sanitize_payload_tool_calls

    _sanitize_payload_tool_calls(payload)  # 不抛即通过


@pytest.mark.parametrize("label,arguments,should_keep", [
    # 完整的三种形态，都不能误杀
    ("标准 JSON 字符串", '{"pattern":"x"}', True),
    ("dict 形态（少数兼容实现）", {"pattern": "x"}, True),
    ("零参工具空字符串", "", True),
    ("零参工具空对象", "{}", True),
    ("零参工具空白串", "   ", True),
    ("arguments 缺失", None, True),
    # 真正半截的必须丢
    ("只有左花括号", "{", False),
    ("截断的键值", '{"path":"src', False),
    ("截断的字符串值", '{"pattern": "TO', False),
])
def test_truncated_args_detection_does_not_over_drop(label, arguments, should_keep):
    """截断判定要**只丢真的半截**，不能顺手丢合法的。

    review 时发现原实现有两个过度丢弃：

    1. ``arguments`` 是 dict 时，``json.loads(dict)`` 抛 TypeError → 被当成
       半截丢掉。可这是少数兼容实现的正常输出，丢掉等于吞了一条合法调用。
    2. 零参工具上游常给 ``""`` 而不是 ``"{}"``，原实现也把它当半截丢掉。

    两种都会让「明明有工具调用，客户端却收不到」——比原 bug 更难查。
    """
    from buddy_proxy.raccoon.provider import _iter_usable_tool_calls

    tc = {"index": 0, "id": "a", "type": "function",
          "function": {"name": "T", "arguments": arguments}}
    kept = bool(_iter_usable_tool_calls([tc], "length"))
    assert kept is should_keep, f"{label}: 期望 {'保留' if should_keep else '丢弃'}"


def test_nonstream_payload_keeps_dict_arguments():
    """非流式清洗同样不能把 dict 形态的参数删掉。"""
    from buddy_proxy.raccoon.provider import _sanitize_payload_tool_calls

    payload = {"choices": [{
        "finish_reason": "length",
        "message": {"tool_calls": [{
            "index": 0, "id": "a", "type": "function",
            "function": {"name": "Grep", "arguments": {"pattern": "x"}},
        }]},
    }]}
    out = _sanitize_payload_tool_calls(payload)
    tcs = out["choices"][0]["message"]["tool_calls"]
    assert tcs[0]["function"]["arguments"] == {"pattern": "x"}


# ---------------------------------------------------------------------------
# 风控冷却递进：12h -> 24h，成功一次清零
# ---------------------------------------------------------------------------

def test_risk_control_cooldown_escalates_and_resets():
    """连续风控要递进，成功后回到最短档。

    实测依据（2026-11-29 反查 11-23~11-29 共 52 次风控）：从命中到该账号下次
    真正成功的间隔是 min=116 / 中位=408 / max=870 分钟。固定 12h 覆盖 41/52，
    剩下 11 次会在冷却刚过期时再撞一次——日志里这种「解封即再犯」是成串出现的
    （同一账号 14h 内连打 3 次），说明它进了更长的惩罚窗口，继续按 12h 试只是
    白费一次请求额度。
    """
    from buddy_proxy.raccoon import failover

    acct = "test-acct-escalation"
    failover.note_risk_recovered(acct)   # 从干净状态开始

    first = failover._risk_cooldown_seconds(acct)
    second = failover._risk_cooldown_seconds(acct)
    third = failover._risk_cooldown_seconds(acct)

    assert first == 43200.0, "第一次风控应是 12h"
    assert second == 86400.0, "连续第二次应翻到 24h"
    assert third == 86400.0, "封顶 24h，不能无限涨"
    assert failover.risk_streak(acct) == 3

    # 成功一次就清零：下次再中重新从 12h 起算
    failover.note_risk_recovered(acct)
    assert failover.risk_streak(acct) == 0
    assert failover._risk_cooldown_seconds(acct) == 43200.0


def test_risk_streak_does_not_carry_across_long_gaps():
    """隔了很久再中，不算「连续」——不能因为上个月被封过就跳到 24h。"""
    from buddy_proxy.raccoon import failover

    acct = "test-acct-gap"
    failover.note_risk_recovered(acct)
    failover._risk_cooldown_seconds(acct)          # streak=1
    # 手动把上次命中时刻推到窗口之外
    with failover._risk_lock:
        failover._risk_last_hit[acct] -= (
            failover._RISK_CONTROL_STREAK_WINDOW_S + 60)
    assert failover._risk_cooldown_seconds(acct) == 43200.0, (
        "超过连续窗口应重新从最短档起算")
    failover.note_risk_recovered(acct)


def test_mark_cooldown_risk_control_uses_escalation():
    """``mark_cooldown(risk_control=True)`` 必须走递进，而不是固定常量。"""
    from buddy_proxy.raccoon import failover

    acct = "test-acct-mark"
    failover.note_risk_recovered(acct)
    try:
        first = failover.mark_cooldown(acct, risk_control=True, reason="t")
        assert first == 43200.0
        failover.clear_cooldown(acct)
        second = failover.mark_cooldown(acct, risk_control=True, reason="t")
        assert second == 86400.0, "连续第二次风控应退到 24h"
    finally:
        failover.note_risk_recovered(acct)
        failover.clear_cooldown(acct)


def test_risk_streak_advances_even_with_retry_after():
    """上游给了 ``Retry-After`` 时也必须推进连续计数。

    review 时发现的坑：第一版写成 ``if risk_control and not retry_after``，
    带了 Retry-After 就整条跳过计数。而 200108 的响应是**可能**带这个头的——
    一旦带，那些「解封即再犯」的账号会永远停在 12h、按 12h 周期反复撞，递进
    等于没做。
    """
    from buddy_proxy.raccoon import failover

    acct = "test-acct-retry-after"
    failover.note_risk_recovered(acct)
    try:
        # 上游给 600s：时长用它，但计数要涨
        first = failover.mark_cooldown(acct, risk_control=True,
                                       retry_after="600", reason="t")
        assert first == 600.0
        assert failover.risk_streak(acct) == 1
        failover.clear_cooldown(acct)

        second = failover.mark_cooldown(acct, risk_control=True,
                                        retry_after="600", reason="t")
        assert second == 600.0
        assert failover.risk_streak(acct) == 2, "带 Retry-After 时计数没推进"

        failover.clear_cooldown(acct)
        # 第三次上游没给 Retry-After → 用递进值，此时应已到 24h 档
        third = failover.mark_cooldown(acct, risk_control=True, reason="t")
        assert third == 86400.0
    finally:
        failover.note_risk_recovered(acct)
        failover.clear_cooldown(acct)


# ---------------------------------------------------------------------------
# 5. 内容安全拒绝（400 + 100041）不能当账号故障
# ---------------------------------------------------------------------------

def test_content_rejected_classifier_is_narrow():
    """只认 400+100041 语义，不能把别的 400 一网打尽。

    判据放宽到「任何 400」的话，参数错/模型名错也会被归成「内容被拒」，
    日志里就再也分不清「上游不收这段内容」和「我们发错了格式」。
    """
    detail = ('{"error":{"code":100041,"message":"Inappropriate input/output '
              'rejected for security reasons"}}')
    assert failover.is_content_rejected(400, "100041", detail) is True
    # 码抠不出来时按文案兜底
    assert failover.is_content_rejected(400, "", detail) is True
    # 普通 400（参数/模型名错误）不能命中
    assert failover.is_content_rejected(
        400, "100001", '{"error":{"code":100001,"message":"bad param"}}') is False
    # 积分耗尽、限流也不是内容拒绝
    assert failover.is_content_rejected(429, "", "user_model_rate_limited") is False
    assert failover.is_content_rejected(402, "", "积分不足") is False


def _make_fake_client(responses: list):
    """按序返回预置响应的 httpx.AsyncClient 替身（只实现 forward 用到的两个方法）。"""
    import httpx

    queue = list(responses)

    class _FakeClient:
        def __init__(self):
            self.built: list[httpx.Request] = []

        def build_request(self, method, url, json=None, headers=None,
                          timeout=None, **kwargs):
            req = httpx.Request(method, url, headers=headers or {})
            self.built.append(req)
            return req

        async def send(self, req, stream=False):
            return queue.pop(0)

    return _FakeClient()


class _AsyncReturn:
    def __init__(self, value):
        self._value = value

    def __await__(self):
        async def _inner():
            return self._value
        return _inner().__await__()


def _content_rejected_response():
    import httpx

    # 上游原样文案：真实事故里就是这个码 + 这句话
    body = (b'{"error":{"code":100041,"message":"Inappropriate input/output '
            b'rejected for security reasons"}}')
    return httpx.Response(400, content=body,
                          request=httpx.Request("POST", "https://example/chat"))


def _setup_forward_env(monkeypatch, n_accounts: int = 2):
    """把 forward 之外的世界全部挡掉：账号 / token / 设备 / 限流 / 埋点。"""
    from buddy_proxy.raccoon import provider as raccoon_provider

    accts = [creds.AccountRef(id=f"acct-fwd{i}", name=f"a{i}", priority=i,
                              added_at=0) for i in range(n_accounts)]
    monkeypatch.setattr(failover, "list_accounts", lambda: accts)
    monkeypatch.setattr(failover, "available_accounts", lambda model: accts)
    monkeypatch.setattr(raccoon_provider, "has_cred", lambda: True)
    monkeypatch.setattr(raccoon_provider, "ensure_account_token",
                        lambda acct_id, **kw: ("tok", {}))
    monkeypatch.setattr(raccoon_provider, "_ensure_device_bound",
                        lambda *a, **k: None)
    monkeypatch.setattr(raccoon_provider, "_device_id_for",
                        lambda acct_id: "dev")
    failover._clear_all_cooldowns()
    return accts


def test_forward_content_rejected_does_not_cool_or_switch_accounts(monkeypatch):
    """请求级验证：一次 100041 只打**一个**账号，且两个账号都不进冷却。

    2026-12-06 实测事故就是这条：同一个 prompt 被 9 个账号依次撞了一遍，
    9 个号全冷却 1 分钟、模型目标又冷却 5 分钟。请求级的断言是「上游被调用
    次数 == 1」——只断言分类器、或只看冷却表，在「先冷却再换号」的实现下
    照样能通过（冷却被清掉也能过），拦不住回归。
    """
    import asyncio

    from fastapi import HTTPException

    from buddy_proxy.raccoon.provider import RaccoonProvider

    _setup_forward_env(monkeypatch, n_accounts=2)
    provider = RaccoonProvider()
    fake = _make_fake_client([_content_rejected_response(),
                              _content_rejected_response()])
    monkeypatch.setattr(provider, "_get_client", lambda: _AsyncReturn(fake))
    monkeypatch.setattr(provider, "_balance_now", lambda tok: 100.0)

    body = {"model": "raccoon/sn-kimi-k3-1-pro", "messages": [
        {"role": "user", "content": "hello"}]}
    with pytest.raises(HTTPException) as ei:
        asyncio.run(provider.forward(body, "openai"))
    assert ei.value.status_code == 400
    assert ei.value.detail["error"]["type"] == "content_rejected"

    assert len(fake.built) == 1, (
        f"内容拒绝不许换号，实际打了 {len(fake.built)} 个账号")
    for i in range(2):
        left, _kind = failover.cooldown_left(f"acct-fwd{i}")
        assert left <= 0, "内容拒绝不许给账号打冷却"


def test_forward_creates_account_meta_so_credit_still_settles(monkeypatch):
    """ACCOUNT_META 为 None 时 forward 也要自己建一份，否则积分结算写不出去。

    结算是旁路、不建 frame 也不报错，所以退化时**完全静默**：日志的积分列
    永远是空，直到有人去翻面板才发现。这里在请求级钉住 frame 真的被写进
    ContextVar（而不是只写进一个临时 dict，那样 nobody 看得到）。
    """
    import asyncio

    import httpx

    from buddy_proxy.core.metrics import ACCOUNT_META
    from buddy_proxy.raccoon.provider import RaccoonProvider

    _setup_forward_env(monkeypatch, n_accounts=1)
    provider = RaccoonProvider()
    ok_body = json.dumps({
        "id": "chatcmpl-1",
        "model": "sn-kimi-k3-1-pro",
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": "hi"}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 1,
                  "total_tokens": 6},
    })
    ok = httpx.Response(200, content=ok_body.encode(),
                        request=httpx.Request("POST", "https://example/chat"))
    monkeypatch.setattr(provider, "_get_client",
                        lambda: _AsyncReturn(_make_fake_client([ok])))
    # 一次 forward 读两次余额：请求前快照、结算前读数
    balances = iter([100.0, 98.0])
    monkeypatch.setattr(provider, "_balance_now", lambda tok: next(balances))

    ACCOUNT_META.set(None)
    captured = {}

    async def _run():
        body = {"model": "raccoon/sn-kimi-k3-1-pro", "messages": [
            {"role": "user", "content": "hello"}]}
        await provider.forward(body, "openai")
        # 必须在**同一个**协程里读：asyncio.run 的协程跑在 contextvars
        # 复制的副本里，回到主线程时 set() 的改动看不回来。
        captured["frame"] = ACCOUNT_META.get()

    asyncio.run(_run())
    frame = captured["frame"]
    assert isinstance(frame, dict), "forward 没有建立 ACCOUNT_META frame"
    assert frame.get("account") == "acct-fwd0"
    assert frame.get("ag_credit") == 2.0


# ---------------------------------------------------------------------------
# 零余额账号：``400 + 1000007`` 必须走额度级冷却，不能每分钟白撞
# ---------------------------------------------------------------------------
# 2026-12-10 日志复核：39 次「账号 400」全部是
# ``{"error":{"code":1000007,"message":"积分余额不足，请充值后重试"}}``，
# 但 ``is_credit_exhausted`` 不认这个码，于是进了兜底分支的 **60s** 冷却——
# 零余额账号每分钟被捞回来撞一次，一条请求能把 9 个号依次撞完。

def _no_credit_response():
    import httpx

    body = json.dumps({"error": {"code": 1000007,
                                 "message": "积分余额不足，请充值后重试"}}).encode()
    return httpx.Response(400, content=body,
                          request=httpx.Request("POST", "https://example/chat"))


def test_extract_code_digs_into_error_dict():
    """错误码在 ``error`` 字典里时必须抠得出来（这是上面那条冷却的前提）。"""
    from buddy_proxy.raccoon.provider import _extract_code

    assert _extract_code(json.dumps(
        {"error": {"code": 1000007, "message": "x"}})) == "1000007"
    assert _extract_code(json.dumps({"code": 200108})) == "200108"
    # 两层嵌套 / 非 dict / 非法 JSON 都要兜住
    assert _extract_code(json.dumps(
        {"error": {"error": {"code": 200109}}})) == "200109"
    assert _extract_code("not json") == ""
    assert _extract_code(json.dumps([1, 2])) == ""
    # bool 不是码（``{"code": true}`` 若被当成码会变成 "True" 去撞集合）
    assert _extract_code(json.dumps({"code": True})) == ""


def test_is_credit_exhausted_recognizes_1000007():
    """零余额码与文案都要认；模型限流 / 风控不能被误判成积分耗尽。"""
    assert failover.is_credit_exhausted(400, "1000007", "积分余额不足，请充值后重试")
    assert failover.is_credit_exhausted(400, "", "积分余额不足，请充值后重试")
    assert failover.is_credit_exhausted(402, "", "") is True
    assert failover.is_credit_exhausted(400, "100041", "inappropriate") is False
    assert failover.is_credit_exhausted(429, "user_model_rate_limited", "") is False
    assert failover.is_credit_exhausted(400, "200108", "异常调用") is False


def test_no_credit_account_gets_quota_cooldown_not_60s(monkeypatch):
    """端到端：零余额账号冷却时长必须是额度级（≥300s），不是兜底的 60s。

    只断言分类器的测试拦不住这条——问题出在 ``forward`` 传进去的 ``code``
    来自 ``_extract_code``，那一步抠不出来时分类器再对也没用。
    """
    import asyncio

    from fastapi import HTTPException

    from buddy_proxy.raccoon import failover as fo
    from buddy_proxy.raccoon.provider import RaccoonProvider

    _setup_forward_env(monkeypatch, n_accounts=1)
    provider = RaccoonProvider()
    fake = _make_fake_client([_no_credit_response()])
    monkeypatch.setattr(provider, "_get_client", lambda: _AsyncReturn(fake))
    monkeypatch.setattr(provider, "_balance_now", lambda tok: 100.0)

    marks: list[dict] = []
    monkeypatch.setattr(fo, "_tracker", fo._new_tracker())
    orig = fo.mark_cooldown

    def _spy(account_id, **kw):
        marks.append({"account_id": account_id, **kw})
        return orig(account_id, **kw)

    monkeypatch.setattr(fo, "mark_cooldown", _spy)

    body = {"model": "raccoon/sn-kimi-k3-1-pro",
            "messages": [{"role": "user", "content": "hello"}]}
    with pytest.raises(HTTPException):
        asyncio.run(provider.forward(body, "openai"))

    assert marks, "零余额必须落冷却"
    assert marks[0].get("quota") is True, f"应走额度级冷却，实际 {marks[0]}"
    left, _kind = failover.cooldown_left("acct-fwd0")
    assert left >= 299, f"额度级冷却应 ≥300s（实测 60s 会导致每分钟白撞），实际 {left}"


# ---------------------------------------------------------------------------
# 60s 硬总时限
# ---------------------------------------------------------------------------

def test_timeout_constants_are_coherent():
    """单次 read 超时、请求总时限的数值关系必须保持。

    60s 是用户 2026-12-10 定的上限（「超过 60s 就扔掉，遇到 badcase 再调」）。
    read 若回到 60 或更大，单个号就能把预算吃光、总时限永远等不到触发点。
    """
    from buddy_proxy.raccoon import provider

    assert provider._REQUEST_DEADLINE_S == 60.0
    assert provider._TIMEOUT_NONSTREAM.read <= provider._REQUEST_DEADLINE_S
    assert provider._SIDE_CALL_BUDGET_S < provider._REQUEST_DEADLINE_S


def test_upstream_timeout_does_not_try_second_account(monkeypatch):
    """上游超时后**不再换号**：60s 是整条请求的上限，换号只是再等 60s。

    2026-12-10 实测 225s 的请求就是「4 个号依次 60s 超时」堆出来的。
    """
    import asyncio

    import httpx
    from fastapi import HTTPException

    from buddy_proxy.raccoon.provider import RaccoonProvider

    _setup_forward_env(monkeypatch, n_accounts=4)
    provider = RaccoonProvider()
    sent: list[str] = []

    class _TimeoutClient:
        def build_request(self, method, url, json=None, headers=None,
                          timeout=None, **kw):
            return {"headers": headers or {}}

        async def send(self, req, stream=False):
            sent.append(str((req.get("headers") or {}).get("xhx_token") or ""))
            raise httpx.ReadTimeout("read timed out")

    monkeypatch.setattr(provider, "_get_client",
                        lambda: _AsyncReturn(_TimeoutClient()))
    monkeypatch.setattr(provider, "_balance_now", lambda tok: 100.0)

    body = {"model": "raccoon/sn-kimi-k3-1-pro",
            "messages": [{"role": "user", "content": "hello"}]}
    with pytest.raises(HTTPException) as ei:
        asyncio.run(provider.forward(body, "openai"))

    assert ei.value.status_code == 504
    assert len(sent) == 1, f"超时后不该再换号重试（实际打了 {len(sent)} 个号）"


def test_deadline_exhaustion_breaks_before_sending(monkeypatch):
    """预算在准备阶段就用完 → 不再发送，直接 504。

    失败场景：token 刷新/余额快照都是同步 HTTP，以前各自独立超时，串起来能把
    单条请求拖到分钟级；现在它们共享同一个 60s 预算，用完就停。
    为了让预算「用完」这件事可复现，这里把时钟整体前移：``time.monotonic``
    每调一次就往前跳 1000s，第一次建 deadline、下一次判过期就成立。
    """
    import asyncio

    from fastapi import HTTPException

    from buddy_proxy.raccoon import provider as prov_mod
    from buddy_proxy.raccoon.provider import RaccoonProvider

    _setup_forward_env(monkeypatch, n_accounts=3)
    provider = RaccoonProvider()
    sent: list[str] = []

    class _Client:
        def build_request(self, method, url, json=None, headers=None,
                          timeout=None, **kw):
            return {"headers": headers or {}}

        async def send(self, req, stream=False):
            sent.append("sent")
            raise AssertionError("预算已用尽时不该发送")

    fake_now = [0.0]

    def _advancing_monotonic():
        fake_now[0] += 1000.0
        return fake_now[0]

    monkeypatch.setattr(prov_mod.time, "monotonic", _advancing_monotonic)
    monkeypatch.setattr(provider, "_get_client", lambda: _AsyncReturn(_Client()))
    provider._balance_now = lambda tok: 100.0  # type: ignore[method-assign]

    body = {"model": "raccoon/sn-kimi-k3-1-pro",
            "messages": [{"role": "user", "content": "hello"}]}
    with pytest.raises(HTTPException) as ei:
        asyncio.run(provider.forward(body, "openai"))
    assert ei.value.status_code == 504
    assert "总时限" in str(ei.value.detail)
    assert sent == []


# ---------------------------------------------------------------------------
# 60s 时限的组件单测（不跑完整 forward，失败时定位更直接）
# ---------------------------------------------------------------------------

def test_call_with_deadline_times_out_and_marks_exhausted():
    """同步旁路调用超预算 → 抛 ``_DeadlineExceeded``。

    注意这里的断言**只看异常类型**：``to_thread`` 的工作线程 cancel 不掉，
    ``asyncio.run`` 收尾时 event loop 的 executor 会被 shutdown(wait=True)，
    所以测试进程里实际耗时仍等于线程跑完的时间（1s）。生产里这不是问题——
    请求已经放弃了，那个线程会自然结束；下一轮请求也不等它。断言「返回得快」
    在这里是**测不出来的**，写成那样只会逼出一个错误的心智模型。
    """
    import asyncio

    from buddy_proxy.raccoon import provider as prov_mod

    def _slow():
        time.sleep(0.3)
        return "late"

    d = prov_mod._Deadline(seconds=0.02)
    with pytest.raises(prov_mod._DeadlineExceeded):
        asyncio.run(prov_mod._call_with_deadline(_slow, deadline=d))


def test_call_with_deadline_refuses_when_already_expired():
    """预算已用完时不启动线程（启动就是白花一分钟的工作）。"""
    import asyncio

    from buddy_proxy.raccoon import provider as prov_mod

    ran: list[int] = []

    def _fn():
        ran.append(1)
        return 1

    d = prov_mod._Deadline(seconds=-1.0)
    with pytest.raises(prov_mod._DeadlineExceeded):
        asyncio.run(prov_mod._call_with_deadline(_fn, deadline=d))
    assert ran == []


def test_timeout_until_shrinks_read_to_remaining_budget():
    """发送超时按剩余预算收紧：剩 5s 就不能再给 60s 的 read。"""
    import httpx

    from buddy_proxy.raccoon import provider as prov_mod

    d = prov_mod._Deadline(seconds=5.0)
    t = prov_mod._timeout_until(d, prov_mod._TIMEOUT_NONSTREAM)
    assert t.read is not None and t.read <= 5.0
    assert t.read < httpx.Timeout(60.0).read

    # 预算用尽 → 直接拒绝，而不是给出一个 0 超时（那会变成「立刻连不上」的假故障）
    expired = prov_mod._Deadline(seconds=-1.0)
    with pytest.raises(prov_mod._DeadlineExceeded):
        prov_mod._timeout_until(expired, prov_mod._TIMEOUT_NONSTREAM)


def test_acquire_lease_passes_remaining_budget_only_when_supported(monkeypatch):
    """并发排队时间也要收进预算，并且不往不支持 ``timeout`` 的桩里硬塞。"""
    import asyncio

    from buddy_proxy.raccoon import provider as prov_mod
    from buddy_proxy.raccoon import rate_limit as rl

    seen: dict = {}

    class _Limiter:
        async def acquire(self, account_id, *, timeout_s=None):
            seen["timeout_s"] = timeout_s
            return "lease"

    monkeypatch.setattr(rl, "limiter", lambda: _Limiter())
    d = prov_mod._Deadline(seconds=10.0)
    assert asyncio.run(prov_mod._acquire_lease("a1", d)) == "lease"
    assert seen["timeout_s"] is not None and seen["timeout_s"] <= 10.0

    class _OldLimiter:
        async def acquire(self, account_id):
            return "lease-old"

    seen.clear()
    monkeypatch.setattr(rl, "limiter", lambda: _OldLimiter())
    assert asyncio.run(prov_mod._acquire_lease("a1", d)) == "lease-old"


def test_settle_within_skips_when_deadline_passed():
    """流式收尾时预算已用尽 → 跳过积分结算，不抛（内容已经发出去了）。"""
    import asyncio

    from buddy_proxy.raccoon.synthesize import _settle_within

    calls: list[str] = []

    class _P:
        def _balance_now(self, tok):
            calls.append("balance")
            return 1.0

        def _settle_credit(self, frame, before, after):
            calls.append("settle")

    asyncio.run(_settle_within(_P(), "tok", 100.0, time.monotonic() - 1))
    assert calls == []


def test_settle_within_writes_difference_when_budget_left():
    """预算充足时照常结算（别把超时保护做成「永不结算」）。"""
    import asyncio

    from buddy_proxy.raccoon.synthesize import _settle_within

    calls: list[tuple] = []

    class _P:
        def _balance_now(self, tok):
            return 97.5

        def _settle_credit(self, frame, before, after):
            calls.append((before, after))

    asyncio.run(_settle_within(_P(), "tok", 100.0, time.monotonic() + 5))
    assert calls == [(100.0, 97.5)]


def test_request_deadline_is_sixty_seconds():
    """用户定的硬上限就是 60s；改它等于改产品决策，必须同步这条测试。"""
    from buddy_proxy.raccoon import provider as prov_mod

    assert prov_mod._REQUEST_DEADLINE_S == 60.0
    assert prov_mod._MAX_EXTRA_TRIES_AFTER_TIMEOUT == 1


def test_raccoon_cooldown_probe_reflects_pool(monkeypatch):
    """``cooldown_probe`` 回答的是「池里还有没有号」，不是「现在能不能试」。

    换档层用它决定「单号失败要不要升级成整条通道冷却」。报错方向必须是保守的：
    未知模型 / 没账号时返回 ``None``（= 不能当判据），不能返回 ``True``。
    """
    from buddy_proxy.raccoon.provider import RaccoonProvider

    accts = [creds.AccountRef(id="a1", name="a1", priority=0, added_at=0)]
    monkeypatch.setattr(failover, "list_accounts", lambda: accts)
    p = RaccoonProvider()

    monkeypatch.setattr(failover, "available_accounts", lambda model: [accts[0]])
    assert p.cooldown_probe("raccoon/sn-glm-5-3") is True

    monkeypatch.setattr(failover, "available_accounts", lambda model: [])
    assert p.cooldown_probe("raccoon/sn-glm-5-3") is False

    # 未知模型：属于参数错误，不给判据
    assert p.cooldown_probe("raccoon/does-not-exist") is None

    # 一个账号都没有：交给 ensure_auth 报登录提示，同样不给判据
    monkeypatch.setattr(failover, "list_accounts", lambda: [])
    assert p.cooldown_probe("raccoon/sn-glm-5-3") is None


def test_deadline_spent_before_send_fails_over_instead_of_breaking(monkeypatch):
    """预算耗在本地准备动作上（还没打过上游）→ 继续换号，不终止整轮。

    失败场景：token 刷新慢到把 60s 吃掉。此时上游一个字节都没发，池里其它
    账号完全健康，break 掉等于因为「本地查了一次 token」就让整条通道失败，
    换档层还会给它打 5 分钟通道冷却。只有**打过上游**的尝试才该终止整轮。
    """
    import asyncio

    from fastapi import HTTPException

    from buddy_proxy.raccoon import provider as prov_mod
    from buddy_proxy.raccoon.provider import RaccoonProvider

    _setup_forward_env(monkeypatch, n_accounts=3)
    provider = RaccoonProvider()
    sent: list[str] = []

    class _Client:
        def build_request(self, method, url, json=None, headers=None,
                          timeout=None, **kw):
            return {"headers": headers or {}}

        async def send(self, req, stream=False):
            sent.append("sent")
            raise AssertionError("预算用尽时不该发送")

    # 时钟前移：第一次建 deadline，下一次判过期
    fake_now = [0.0]

    def _advancing_monotonic():
        fake_now[0] += 1000.0
        return fake_now[0]

    monkeypatch.setattr(prov_mod.time, "monotonic", _advancing_monotonic)
    monkeypatch.setattr(provider, "_get_client", lambda: _AsyncReturn(_Client()))
    provider._balance_now = lambda tok: 100.0  # type: ignore[method-assign]

    body = {"model": "raccoon/sn-kimi-k3-1-pro",
            "messages": [{"role": "user", "content": "hello"}]}
    with pytest.raises(HTTPException) as ei:
        asyncio.run(provider.forward(body, "openai"))
    # 3 个号都「没打上游」，所以都该被**走到**（逐一因预算不足停在 token
    # 刷新那一步），而不是第一个号就 break 掉整轮。
    assert ei.value.status_code == 504
    assert "token 刷新超出请求总时限" in str(ei.value.detail)
    assert sent == []


def test_stream_settle_deadline_restarts_from_now():
    """合成流的结算预算从「现在」重起，不复用请求开始的绝对时刻。

    失败场景：慢客户端读到最后一帧时 ``forward`` 的 60s 早过了，直接复用那个
    deadline 会让余额查询永远被跳过、面板积分列一直是「—」。
    """
    from buddy_proxy.raccoon.synthesize import _STREAM_SETTLE_BUDGET_S, stream_deadline

    before = time.monotonic()
    d = stream_deadline(before - 1.0)   # 请求的 deadline 已经过期 1s
    assert d is not None
    assert d > before, "必须重新起算，而不是沿用已过期的绝对时刻"
    assert d - time.monotonic() <= _STREAM_SETTLE_BUDGET_S + 0.05
    # 没传 deadline 时保持「不限时」语义（None），由 _settle_within 用默认预算
    assert stream_deadline(None) is None


# ---------------------------------------------------------------------------
# 认证头：所有会话接口都必须带 Authorization
# ---------------------------------------------------------------------------
# 2026-12-12 实测：账号 13340014911-2 的 token 还剩 23 天、设备已信任，却因为
# ``fetch_user_info`` 只发了 ``xhx_token``，上游回
# ``401 {"code":200001,"message":"authorization_empty_error"}``，本函数静默
# 返回空 dict → 昵称为空；``relogin_account`` 在昵称为空时会调它，于是**密码登录
# 成功之后**再抛 httpx.HTTPError，表现成「自动续期失败、请重新登录」。

class _RecordingClient:
    """记录请求头，按预置响应返回（只实现 get/post）。"""

    def __init__(self, status=200, payload=None):
        self.seen: list[dict[str, str]] = []
        self._status = status
        self._payload = payload if payload is not None else {
            "code": 0, "data": {"name": "RaccoonAiden", "phone": "13340014911"}}

    def get(self, url, headers=None, **kw):
        import httpx
        self.seen.append(dict(headers or {}))
        return httpx.Response(
            self._status, json=self._payload,
            request=httpx.Request("GET", url))

    def post(self, url, headers=None, json=None, **kw):
        import httpx
        self.seen.append(dict(headers or {}))
        return httpx.Response(
            self._status, json=self._payload,
            request=httpx.Request("POST", url))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_fetch_user_info_sends_authorization_bearer(monkeypatch):
    """``fetch_user_info`` 必须同时带 ``Authorization: Bearer`` 与 ``xhx_token``。

    只发 ``xhx_token`` 时上游回 ``200001 authorization_empty_error``——与 token
    是否有效无关。这条测试拦的就是「密码登录成功后仍被判续期失败」那个回归。
    """
    fake = _RecordingClient()
    monkeypatch.setattr(raccoon_login, "_client", lambda: fake)

    info = raccoon_login.fetch_user_info("tok-abc")
    assert info.get("name") == "RaccoonAiden"
    assert len(fake.seen) == 1
    h = fake.seen[0]
    assert h.get("Authorization") == "Bearer tok-abc", (
        "缺 Authorization 上游会回 authorization_empty_error；"
        f"实际头：{sorted(h)}")
    assert h.get("xhx_token") == "tok-abc"


def test_fetch_user_info_empty_when_upstream_rejects(monkeypatch):
    """上游 401 时仍然返回空 dict 而不抛（查信息失败不该阻断导入）。"""
    fake = _RecordingClient(status=401, payload={
        "code": 200001, "message": "authorization_empty_error"})
    monkeypatch.setattr(raccoon_login, "_client", lambda: fake)
    assert raccoon_login.fetch_user_info("tok-abc") == {}
