"""AntigravityProvider 纯逻辑测试（models/health/quota，不发起网络请求）。"""

from __future__ import annotations

import asyncio

import pytest


@pytest.fixture
def provider():
    from buddy_proxy.antigravity.provider import AntigravityProvider

    return AntigravityProvider()


@pytest.fixture(autouse=True)
def _quota_rpc_on_for_parsing_tests(monkeypatch):
    """先锁「默认关」，再打开开关跑额度解析测试。

    ``monkeypatch`` 会改掉模块里的常量，所以默认值只能在**打补丁之前**断言；
    放在 autouse 里能保证本文件每条用例都先过这一关（默认值被改成「开」时，
    这里立刻红，而不是安静地继续用 monkeypatch 掩盖掉）。
    """
    import os

    from buddy_proxy.antigravity import provider as ag

    if os.environ.get("ANTIGRAVITY_QUOTA_RPC", "").strip() != "1":
        assert ag._QUOTA_RPC_ENABLED is False, (
            "内部额度 RPC 默认必须是关：Google 会把第三方调用标记成非官方客户端")
    monkeypatch.setattr(ag, "_QUOTA_RPC_ENABLED", True)


def test_models_table(provider):
    models = provider.models()
    assert models, "models 表为空"
    ids = {m["id"] for m in models}
    # 2026-11-15 实测可用的一批（3.1-pro/3.6-flash 404、claude-4-6 空壳已下架）
    assert {"gemini-3.8-flash", "gemini-4-hydrogen", "gemini-4-argon",
            "claude-opus-5-5", "claude-sonnet-5-5", "gpt-oss-120b"} <= ids
    assert not {"gemini-3.1-pro", "gemini-3.6-flash",
                "claude-opus-4-6-thinking", "claude-sonnet-4-6"} & ids
    for m in models:
        assert m["owned_by"] == "antigravity"
        assert m["object"] == "model"


def test_health(provider, tmp_path, monkeypatch):
    monkeypatch.setenv("ANTIGRAVITY_OAUTH_JSON", str(tmp_path / "ag.json"))
    assert provider.health()["configured"] is False

    from buddy_proxy.antigravity import credentials as creds

    creds.save_cred({"access_token": "a", "refresh_token": "r",
                     "expiry": "2099-01-01T00:00:00+00:00",
                     "email": "u@x.com", "project_id": "p", "tier": "free-tier"})
    health = provider.health()
    assert health["configured"] is True
    assert health["email"] == "u@x.com"
    assert health["project_id"] == "p"


def test_quota_without_cred(provider, tmp_path, monkeypatch):
    monkeypatch.setenv("ANTIGRAVITY_OAUTH_JSON", str(tmp_path / "ag.json"))
    assert provider.quota() is None


def test_quota_epoch_tracks_account_list(provider):
    """缓存代随账号列表变化——benefits 的 quota 缓存键带上它，加/删号后旧快照立刻失效。

    实测过的问题（2026-10-03）：缓存键原来只有 provider id（TTL 300s），加了
    账号 #2 后界面还顶着单账号旧快照，看起来就像多账号额度被合并成一份。
    """
    from buddy_proxy.antigravity import credentials as creds

    assert provider.quota_epoch() == "empty"

    creds.save_account_cred({"access_token": "a", "refresh_token": "r",
                             "expiry": "2099-01-01T00:00:00+00:00",
                             "email": "u@x.com", "project_id": "p1"})
    one = provider.quota_epoch()
    assert one == "u@x.com", one  # 只含 id，不含 priority（顺位变化不作废缓存）

    creds.save_account_cred({"access_token": "b", "refresh_token": "r2",
                             "expiry": "2099-01-01T00:00:00+00:00",
                             "email": "v@y.com", "project_id": "p2"})
    two = provider.quota_epoch()
    assert two != one, "加了账号缓存代必须变，否则旧快照继续顶满 TTL"
    assert two == "u@x.com,v@y.com", two


def test_quota_falls_back_to_note_on_fetch_failure(provider, tmp_path, monkeypatch):
    """fetchAvailableModels 失败 → 退化为静态说明，不画假进度条。"""
    monkeypatch.setenv("ANTIGRAVITY_OAUTH_JSON", str(tmp_path / "ag.json"))
    from buddy_proxy.antigravity import credentials as creds

    creds.save_cred({"access_token": "a", "refresh_token": "r",
                     "expiry": "2099-01-01T00:00:00+00:00", "email": "u@x.com",
                     "project_id": "p"})
    monkeypatch.setattr(provider, "_fetch_available_models",
                        lambda account_id=None: (_ for _ in ()).throw(RuntimeError("down")))
    quota = provider.quota()
    assert quota is not None and len(quota["items"]) == 1
    assert quota["items"][0]["percent"] is None  # 拿不到数据就不画进度条


def test_quota_aggregates_groups(provider, tmp_path, monkeypatch):
    """fetchAvailableModels 有数据 → 按组聚合（upstream 前缀匹配变体名，组内取最小）。

    percent=已用（前端进度条语义），remaining/total 千分制；reset_ts 取组内**任一
    带 resetTime** 的模型的值（不强制最紧那个，见下方断言）。
    """
    monkeypatch.setenv("ANTIGRAVITY_OAUTH_JSON", str(tmp_path / "ag.json"))
    from buddy_proxy.antigravity import credentials as creds

    creds.save_cred({"access_token": "a", "refresh_token": "r",
                     "expiry": "2099-01-01T00:00:00+00:00", "email": "u@x.com",
                     "project_id": "p"})

    def _quota(frac, reset=None):
        info = {"remainingFraction": frac}
        if reset:
            info["resetTime"] = reset
        return {"quotaInfo": info}

    async def _fake_fetch(account_id=None):
        # 真实响应形态：models.<变体名>.quotaInfo.remainingFraction。
        # 同池模型共享同一 resetTime（2026-11-15 实测），这里照实刻画；
        # 个别变体缺 resetTime 也应并回主池，不能碎成单模型条目。
        return {"models": {
            "gemini-3.8-flash-tiered": _quota(0.9, "2026-10-02T20:28:46Z"),
            "gemini-4-hydrogen-high": _quota(0.5, "2026-10-02T20:28:46Z"),
            "gemini-4-argon-medium": _quota(0.8, "2026-10-02T20:28:46Z"),
            "gemini-3.8-flash-low": _quota(0.7),  # 缺 resetTime → 并回主池
            "claude-sonnet-5-5-medium": _quota(1.0, "2026-10-02T20:30:52Z"),
            "claude-opus-5-5-medium": _quota(1.0, "2026-10-02T20:30:52Z"),
            "gpt-oss-120b-medium": _quota(0.99, "2026-10-02T20:30:52Z"),
            "chat_20706": _quota(0.1),  # 内部条目不该被算进来
        }}

    # _fetch 被 quota() 包进 _run_sync（asyncio.run），monkeypatch 掉外层拿原始数据
    import buddy_proxy.antigravity.provider as prov

    monkeypatch.setattr(provider, "_fetch_available_models", _fake_fetch)
    monkeypatch.setattr(prov, "_run_sync", lambda factory: prov.asyncio.run(factory()))

    quota = provider.quota()
    assert len(quota["items"]) == 2
    by_label = {i["label"]: i for i in quota["items"]}
    gemini = by_label["Gemini 组"]
    cgpt = by_label["Claude/GPT 组"]
    # 池内跨模型取最小：gemini 组 min(0.9,0.8,0.5,0.7)=0.5；claude-gpt 组 min(1.0,1.0,0.99)=0.99
    assert gemini["remaining"] == 500.0 and gemini["total"] == 1000
    assert gemini["percent"] == 50.0  # 已用
    assert gemini["used"] == 500.0    # 已用千分制（与 remaining 同量纲，1-worst 反推）
    assert cgpt["remaining"] == 990.0 and cgpt["percent"] == 1.0
    assert cgpt["used"] == 10.0
    # reset_ts = 池内任一 resetTime（不强制最紧那个）：gemini 主池是 20:28:46Z。
    assert gemini["reset_ts"] == prov._iso_to_epoch("2026-10-02T20:28:46Z")
    assert cgpt["reset_ts"] == prov._iso_to_epoch("2026-10-02T20:30:52Z")
    # reset_note 讲清「这只是 5 小时窗口滚动刷新点」
    assert "5 小时" in gemini["reset_note"]
    # note 里点名最紧模型 + 列出池内模型清单
    # models_in_group 按名字排序；最紧的是谁看 note。
    assert gemini["models_in_group"] == ["gemini-3.8-flash", "gemini-4-argon",
                                         "gemini-4-hydrogen"]
    assert "gemini-4-hydrogen" in gemini["note"]  # 最紧（0.5）的点名
    assert sorted(cgpt["models_in_group"]) == sorted(
        ["claude-sonnet-5-5", "claude-opus-5-5", "gpt-oss-120b"])
    # 缺 resetTime 的变体不能单独成池：reset_ts 只反映「有 resetTime 的多数派」
    assert prov._iso_to_epoch("2026-10-02T20:28:46Z") == gemini["reset_ts"]
    assert not any("tiered" in i["label"] for i in quota["items"])


def test_quota_pool_split_ignores_missing_reset_in_fixture():
    """``_exact_pools`` 单测：缺 resetTime 并回主池，其余 resetTime 精确各成一池。"""
    import buddy_proxy.antigravity.provider as prov

    fracs = [
        (0.9, prov._iso_to_epoch("2026-11-15T12:28:46Z"), "gemini-3.8-flash-tiered"),
        (0.9, prov._iso_to_epoch("2026-11-15T12:28:46Z"), "gemini-4-hydrogen-high"),
        (0.5, 0.0, "gemini-no-reset"),
        (0.8, prov._iso_to_epoch("2026-11-22T08:12:41Z"), "gemini-4-argon-high"),
    ]
    pools = prov._exact_pools(fracs)
    assert len(pools) == 2
    assert [n for _f, _r, n in pools[0]] == [
        "gemini-3.8-flash-tiered", "gemini-4-hydrogen-high", "gemini-no-reset"]
    assert [n for _f, _r, n in pools[1]] == ["gemini-4-argon-high"]

    # 全部缺 resetTime / 空输入：不分裂，也不抛异常
    assert prov._exact_pools([]) == []
    only_missing = [(0.4, 0.0, "a"), (0.3, 0.0, "b")]
    assert len(prov._exact_pools(only_missing)) == 1

    # 只差几分钟的 resetTime 也是独立池（同池实测严格相等，容差并池是误伤）
    near = [
        (0.9, prov._iso_to_epoch("2026-11-15T12:28:46Z"), "gemini-3.8-flash-tiered"),
        (0.9, prov._iso_to_epoch("2026-11-15T12:28:46Z"), "gemini-4-hydrogen-high"),
        (0.6, prov._iso_to_epoch("2026-11-15T12:33:46Z"), "gemini-other"),
    ]
    near_pools = prov._exact_pools(near)
    assert len(near_pools) == 2 and [n for _f, _r, n in near_pools[1]] == ["gemini-other"]


def test_quota_splits_argon_weekly_pool(provider, tmp_path, monkeypatch):
    """resetTime 不同的模型必须拆成独立的池，不被组内 min 掩盖。

    2026-11-15 实测（两个账号一致）：hydrogel/3.8/旧代共享一个池（resetTime 当日），
    gemini-4-argon 三档 resetTime 落在一周后，是另一池。旧实现按 group 合并、
    组内取 min，argon 独立水位被 hydrogen 掩盖，界面只能看到一个混合数。

    ⚠ 夹具保留 11-15 那次的形状（argon 晚一周）是为了覆盖「拆池」这条逻辑，
    **不代表 argon 现在仍是独立周池**——2026-11-25 复测它的 resetTime 已与其余
    Gemini 相同、并回了主池。池的判据始终是 resetTime 是否相等，不是模型名。
    """
    monkeypatch.setenv("ANTIGRAVITY_OAUTH_JSON", str(tmp_path / "ag.json"))
    from buddy_proxy.antigravity import credentials as creds

    creds.save_cred({"access_token": "a", "refresh_token": "r",
                     "expiry": "2099-01-01T00:00:00+00:00", "email": "u@x.com",
                     "project_id": "p"})

    async def _fake_fetch(account_id=None):
        return {"models": {
            "gemini-3.8-flash-tiered": {"quotaInfo": {"remainingFraction": 0.90,
                                                      "resetTime": "2026-11-15T12:28:46Z"}},
            "gemini-4-hydrogen-high": {"quotaInfo": {"remainingFraction": 0.90,
                                                     "resetTime": "2026-11-15T12:28:46Z"}},
            "gemini-4-argon-high": {"quotaInfo": {"remainingFraction": 0.80,
                                                  "resetTime": "2026-11-22T08:12:41Z"}},
            "gemini-4-argon-low": {"quotaInfo": {"remainingFraction": 0.80,
                                                 "resetTime": "2026-11-22T08:12:41Z"}},
        }}

    import buddy_proxy.antigravity.provider as prov

    monkeypatch.setattr(provider, "_fetch_available_models", _fake_fetch)
    monkeypatch.setattr(prov, "_run_sync", lambda factory: prov.asyncio.run(factory()))
    # 模拟 refresh_models 后目录里已有这些模型（argon 是动态发现的，静态表里没有）。
    provider._models = [
        {"id": "gemini-3.8-flash", "upstream": "gemini-3.8-flash-tiered", "group": "gemini"},
        {"id": "gemini-4-hydrogen", "group": "gemini"},
        {"id": "gemini-4-argon", "group": "gemini"},
    ]

    items = provider.quota()["items"]
    labels = [i["label"] for i in items]
    # 两条 Gemini 池（其余模型 + Argon），各自独立读数。
    #
    # 标签**不再写周期**（「5 小时池」「周池」都去掉了）：2026-11-25 复测发现
    # 旧标签把周期说反了——argon 的 resetTime 已与其余 Gemini 相同（并回主池），
    # 而 Claude/GPT 组才是周额度。周期由每条的 ``window`` 字段说，见下方断言。
    assert "Gemini 组（其余 Gemini 模型）" in labels
    assert "Gemini 组（Gemini 4 Argon）" in labels
    by_label = {i["label"]: i for i in items}
    shared = by_label["Gemini 组（其余 Gemini 模型）"]
    argon = by_label["Gemini 组（Gemini 4 Argon）"]
    assert shared["remaining"] == 900.0
    assert argon["remaining"] == 800.0  # 之前会被 min(0.9,0.8)=800 混在一起
    assert argon["models_in_group"] == ["gemini-4-argon"]
    assert shared["models_in_group"] == ["gemini-3.8-flash", "gemini-4-hydrogen"]
    assert argon["reset_ts"] == prov._iso_to_epoch("2026-11-22T08:12:41Z")
    assert shared["reset_ts"] == prov._iso_to_epoch("2026-11-15T12:28:46Z")
    # 周期按 resetTime 跨度判：夹具里两个时间都在 2026-11（早已过去），
    # gap ≤ 0 → 都不可能是周窗口。这里只断言字段存在且取值合法，
    # 真正的「周 vs 5 小时」判别由 test_quota_window_kind_* 用固定 now 精确覆盖。
    assert shared["window"] in ("weekly", "rolling_5h", "unknown")
    assert argon["window"] in ("weekly", "rolling_5h", "unknown")


def test_quota_pool_labels_stay_unique_when_pools_unrecognized(provider, tmp_path, monkeypatch):
    """两个独立池都不含 argon → 通用后缀会撞车，兜底加重置时刻保证 label 唯一。"""
    monkeypatch.setenv("ANTIGRAVITY_OAUTH_JSON", str(tmp_path / "ag.json"))
    from buddy_proxy.antigravity import credentials as creds

    creds.save_cred({"access_token": "a", "refresh_token": "r",
                     "expiry": "2099-01-01T00:00:00+00:00", "email": "u@x.com",
                     "project_id": "p"})

    async def _fake_fetch(account_id=None):
        return {"models": {
            "gemini-3.8-flash-tiered": {"quotaInfo": {"remainingFraction": 0.9,
                                                      "resetTime": "2026-11-15T12:28:46Z"}},
            "gemini-4-hydrogen-high": {"quotaInfo": {"remainingFraction": 0.9,
                                                     "resetTime": "2026-11-15T12:28:46Z"}},
            "gemini-5-neo-high": {"quotaInfo": {"remainingFraction": 0.6,
                                                "resetTime": "2026-11-21T03:00:00Z"}},
        }}

    import buddy_proxy.antigravity.provider as prov

    monkeypatch.setattr(provider, "_fetch_available_models", _fake_fetch)
    monkeypatch.setattr(prov, "_run_sync", lambda factory: prov.asyncio.run(factory()))
    provider._models = [
        {"id": "gemini-3.8-flash", "upstream": "gemini-3.8-flash-tiered", "group": "gemini"},
        {"id": "gemini-4-hydrogen", "group": "gemini"},
        {"id": "gemini-5-neo", "group": "gemini"},
    ]

    labels = [i["label"] for i in provider.quota()["items"]]
    assert len(labels) == 2
    assert len(set(labels)) == 2  # 不撞车
    assert any("重置" in lab for lab in labels)


def test_quota_full_quota_reads_as_full_not_zero(provider, tmp_path, monkeypatch):
    """上游满额（所有 remainingFraction=1）时，读数必须是「满额」而不是被读成 0。

    实测背景（2026-10-04，两个 g1-pro-tier 账号）：上游对每个模型都只回
    remainingFraction=1 + resetTime=当下+5h，且只在逼近池上限时才下调。旧实现把
    percent（已用）留成 0、进度条画成空的，用户把「已用 0%」读成「额度是 0」。
    这里锁住：满额时 remaining==total、used==0，进度条语义（percent=已用）为 0。
    """
    monkeypatch.setenv("ANTIGRAVITY_OAUTH_JSON", str(tmp_path / "ag.json"))
    from buddy_proxy.antigravity import credentials as creds

    creds.save_cred({"access_token": "a", "refresh_token": "r",
                     "expiry": "2099-01-01T00:00:00+00:00", "email": "u@x.com",
                     "project_id": "p"})

    async def _fake_fetch(account_id=None):
        return {"models": {
            "gemini-3.8-flash-tiered": {"quotaInfo": {"remainingFraction": 1, "resetTime": "2026-10-04T21:40:18Z"}},
            "gemini-4-hydrogen-xhigh": {"quotaInfo": {"remainingFraction": 1, "resetTime": "2026-10-04T21:40:18Z"}},
            "claude-sonnet-5-5-medium": {"quotaInfo": {"remainingFraction": 1, "resetTime": "2026-10-04T21:40:18Z"}},
            "gpt-oss-120b-medium": {"quotaInfo": {"remainingFraction": 1, "resetTime": "2026-10-04T21:40:18Z"}},
        }}

    import buddy_proxy.antigravity.provider as prov

    monkeypatch.setattr(provider, "_fetch_available_models", _fake_fetch)
    monkeypatch.setattr(prov, "_run_sync", lambda factory: prov.asyncio.run(factory()))

    quota = provider.quota()
    assert len(quota["items"]) == 2
    for it in quota["items"]:
        assert it["remaining"] == 1000.0 and it["total"] == 1000
        assert it["used"] == 0.0 and it["percent"] == 0.0
        assert it["note"].startswith("模型：")
    assert quota["level"] == "free-tier"  # 凭据没写 tier_name 时的兜底


def test_quota_reset_falls_back_when_tightest_has_no_resettime(provider, tmp_path, monkeypatch):
    """最紧的那个模型恰好没带 resetTime 时，仍用组内别的模型补上——不整组丢 reset。

    上游可以只给部分变体回 resetTime（实测内部条目 chat_*/tab_* 就没有）。若
    reset_ts 硬取「最紧那个」，而它恰好没带，整组就不显示重置时间——信息白丢。
    """
    monkeypatch.setenv("ANTIGRAVITY_OAUTH_JSON", str(tmp_path / "ag.json"))
    from buddy_proxy.antigravity import credentials as creds

    creds.save_cred({"access_token": "a", "refresh_token": "r",
                     "expiry": "2099-01-01T00:00:00+00:00", "email": "u@x.com",
                     "project_id": "p"})

    async def _fake_fetch(account_id=None):
        return {"models": {
            # 最紧的（0.5）没有 resetTime，另一个有
            "gemini-4-hydrogen-high": {"quotaInfo": {"remainingFraction": 0.5}},
            "gemini-3.8-flash-tiered": {"quotaInfo": {"remainingFraction": 0.9,
                                                      "resetTime": "2026-10-02T20:28:46Z"}},
        }}

    import buddy_proxy.antigravity.provider as prov

    monkeypatch.setattr(provider, "_fetch_available_models", _fake_fetch)
    monkeypatch.setattr(prov, "_run_sync", lambda factory: prov.asyncio.run(factory()))

    quota = provider.quota()
    it = next(i for i in quota["items"] if i["label"] == "Gemini 组")
    assert it["remaining"] == 500.0          # 水位仍按最紧的算
    assert it["reset_ts"] == prov._iso_to_epoch("2026-10-02T20:28:46Z")  # 但 reset 没丢


def test_quota_clamps_out_of_range_fraction(provider, tmp_path, monkeypatch):
    """上游发 >1 的 remainingFraction（余量）时钳到 100%，不渲染「剩 1,500 / 1,000」。"""
    monkeypatch.setenv("ANTIGRAVITY_OAUTH_JSON", str(tmp_path / "ag.json"))
    from buddy_proxy.antigravity import credentials as creds

    creds.save_cred({"access_token": "a", "refresh_token": "r",
                     "expiry": "2099-01-01T00:00:00+00:00", "email": "u@x.com",
                     "project_id": "p"})

    async def _fake_fetch(account_id=None):
        return {"models": {
            "gemini-3.8-flash-tiered": {"quotaInfo": {"remainingFraction": 1.5,
                                                      "resetTime": "2026-10-02T20:28:46Z"}},
        }}

    import buddy_proxy.antigravity.provider as prov

    monkeypatch.setattr(provider, "_fetch_available_models", _fake_fetch)
    monkeypatch.setattr(prov, "_run_sync", lambda factory: prov.asyncio.run(factory()))

    it = next(i for i in provider.quota()["items"] if i["label"] == "Gemini 组")
    assert it["remaining"] == 1000.0 and it["used"] == 0.0 and it["percent"] == 0.0
    assert it["note"].startswith("模型：")


def test_models_json_load_fallback(tmp_path, monkeypatch):
    """models.json 损坏时兜底单模型，不崩。"""
    import buddy_proxy.antigravity.provider as prov

    monkeypatch.setattr(prov, "_MODELS_JSON",
                        tmp_path / "broken.json")  # 不存在 → OSError 分支
    models = prov._load_models()
    assert models and models[0]["id"] == "gemini-3.8-flash"
    (tmp_path / "broken.json").write_text("{bad")
    assert prov._load_models()[0]["id"] == "gemini-3.8-flash"


def test_endpoint_order_matches_reference():
    """daily 优先、prod 兜底（参考实现同序），写死防手滑改反。"""
    from buddy_proxy.antigravity.provider import ENDPOINTS

    assert ENDPOINTS[0].startswith("https://daily-cloudcode-pa")
    assert ENDPOINTS[1] == "https://cloudcode-pa.googleapis.com"


def test_iso_to_epoch():
    from buddy_proxy.antigravity.provider import _iso_to_epoch

    assert _iso_to_epoch("2026-10-02T20:28:46Z") > 0
    assert _iso_to_epoch("2026-10-02T20:28:46+08:00") > 0
    assert _iso_to_epoch("") == 0.0
    assert _iso_to_epoch(None) == 0.0
    assert _iso_to_epoch("garbage") == 0.0


def test_quota_multi_account_labels_and_failure_notice(provider, tmp_path, monkeypatch):
    """多账号：并发查询、label 带 AG #N 前缀、失败账号不拖垮整页只插说明条。"""
    import buddy_proxy.antigravity.provider as prov
    from buddy_proxy.antigravity import credentials as creds

    creds.save_account_cred({"access_token": "a", "refresh_token": "r",
                             "expiry": "2099-01-01T00:00:00+00:00",
                             "email": "u@x.com", "project_id": "p"})
    creds.save_account_cred({"access_token": "a2", "refresh_token": "r2",
                             "expiry": "2099-01-01T00:00:00+00:00",
                             "email": "v@y.com", "project_id": "p2"})
    monkeypatch.setattr(provider, "_fetch_available_models", lambda account_id: (
        (_ for _ in ()).throw(RuntimeError("down")) if account_id == "v@y.com"
        else {"models": {
            "gemini-3.8-flash-tiered": {"quotaInfo": {"remainingFraction": 0.9,
                                                      "resetTime": "2026-10-02T20:28:46Z"}},
            "claude-sonnet-5-5-medium": {"quotaInfo": {"remainingFraction": 1.0}},
        }}))
    # _quota_one 的工厂直跑（绕开临时事件循环，mock 是普通函数不是 coroutine）
    monkeypatch.setattr(prov, "_run_sync", lambda factory: factory())

    quota = provider.quota()
    items = quota["items"]
    assert items[0]["query_failed"] is True  # 说明条插首位（benefits 认标记走短缓存）
    assert "1/2 个账号查询失败" in items[0]["remaining"]
    ag1 = [i for i in items if i["label"].startswith("AG #1 · ")]
    assert len(ag1) == 2  # u@x.com 的 Gemini/Claude 两组
    # 按 label 取而不是按位置：分池后条目顺序由 resetTime 决定，位置不再稳定。
    gemini = next(i for i in ag1 if i["label"] == "AG #1 · Gemini 组")
    assert gemini["remaining"] == 900.0 and gemini["percent"] == 10.0
    assert gemini["reset_ts"] == prov._iso_to_epoch("2026-10-02T20:28:46Z")
    assert not any(i["label"].startswith("AG #2") for i in items)  # 失败账号无条目


def test_health_multi_account_lists_accounts(provider, tmp_path, monkeypatch):
    from buddy_proxy.antigravity import credentials as creds

    creds.save_account_cred({"access_token": "a", "refresh_token": "r",
                             "expiry": "2099-01-01T00:00:00+00:00",
                             "email": "u@x.com", "project_id": "p", "tier": "free-tier"})
    creds.save_account_cred({"access_token": "a2", "refresh_token": "r2",
                             "expiry": "2099-01-01T00:00:00+00:00",
                             "email": "v@y.com", "project_id": "p2"})
    health = provider.health()
    assert health["configured"] is True
    assert health["email"] == "u@x.com" and health["project_id"] == "p"  # 主账号语义兼容
    assert [a["email"] for a in health["accounts"]] == ["u@x.com", "v@y.com"]
    assert health["accounts"][1]["project_id"] == "p2"


def test_models_table_upstream_names():
    """模型表的 upstream 真名必须是 fetchAvailableModels 实测可用的形态。"""
    import buddy_proxy.antigravity.provider as prov

    by_id = {m["id"]: m for m in prov.MODELS}
    # upstream 是「裸基名」，档位由 efforts 后缀拼：gemini-3.8-flash + tiered。
    # 曾写成 upstream=gemini-3.8-flash-tiered，结果拼出 -tiered-tiered（404）。
    assert by_id["gemini-3.8-flash"].get("upstream") == "gemini-3.8-flash"
    from buddy_proxy.antigravity.convert import apply_effort_suffix

    assert apply_effort_suffix(by_id["gemini-3.8-flash"], None) == "gemini-3.8-flash-tiered"
    assert apply_effort_suffix(by_id["gemini-4-argon"], "high") == "gemini-4-argon-high"
    assert apply_effort_suffix(by_id["claude-opus-5-5"], None) == "claude-opus-5-5-medium"
    assert by_id["gpt-oss-120b"].get("upstream") == "gpt-oss-120b-medium"
    assert by_id["gemini-4-hydrogen"].get("efforts") == ["low", "medium", "high", "xhigh"]
    assert by_id["gemini-3.8-flash"].get("default_effort") == "tiered"
    assert by_id["gemini-4-argon"].get("default_effort") == "medium"
    # claude 系 upstream 写成家族名（上游回传 claude-sonnet-5-5-medium），
    # 刷新时按「家族前缀」并回同一条目，对外 id 不漂移
    assert by_id["claude-sonnet-5-5"].get("upstream") == "claude-sonnet-5-5"
    assert apply_effort_suffix(by_id["claude-sonnet-5-5"], None) == "claude-sonnet-5-5-medium"


# ---------------------------------------------------------------------------
# 单次消耗估算（水位落差）：PoolKey / _credit_probe / _ReplayStream 结算
# ---------------------------------------------------------------------------

def _iso(text: str) -> float:
    import buddy_proxy.antigravity.provider as prov

    return prov._iso_to_epoch(text)


def _ag_quota(frac, reset=None):
    info = {"remainingFraction": frac}
    if reset:
        info["resetTime"] = reset
    return {"quotaInfo": info}


def test_pool_key_maps_model_to_its_pool(provider):
    """上游模型名 → 池键（组|resetTime），与面板分池同口径；读不到就空串。"""
    reset = "2026-10-02T20:28:46Z"
    data = {"models": {
        "gemini-3.8-flash-tiered": _ag_quota(0.99, reset),
        "gemini-4-hydrogen-low": _ag_quota(0.98, reset),
        "claude-sonnet-5-5-medium": _ag_quota(1.0, "2026-10-02T20:30:52Z"),
    }}
    import buddy_proxy.antigravity.provider as prov
    from buddy_proxy.antigravity.convert import apply_effort_suffix

    epoch = int(prov._iso_to_epoch(reset))
    # 运行期传的是**上游真名**（apply_effort_suffix 拼过档位），不是裸基名。
    tid = apply_effort_suffix(provider._model_by_id["gemini-3.8-flash"], None)
    assert provider._pool_key(data, tid) == f"gemini|{epoch}"
    assert provider._pool_key(data, "gemini-9-nope") == ""


def test_credit_probe_uses_watermark_drop(provider, monkeypatch):
    """第一笔只铺基线（None）；水位下降后第二笔按落差 × 系数估算。"""
    from buddy_proxy.core import credit_estimate

    credit_estimate._QUOTA_MARKS.clear()
    reset = "2026-10-02T20:28:46Z"
    fracs = iter([0.9990, 0.9950])

    async def _fake_fetch(account_id):
        return {"models": {"gemini-3.8-flash-tiered": _ag_quota(next(fracs), reset)}}

    monkeypatch.setattr(provider, "_fetch_watermark", _fake_fetch)
    async def _run():
        first = await provider._credit_probe("u@x.com", "gemini-3.8-flash-tiered", tokens=120)
        assert first == (None, None)  # 没有上一条水位可比
        return await provider._credit_probe("u@x.com", "gemini-3.8-flash-tiered", tokens=120)

    second, observed_ts = asyncio.run(_run())
    expected = round((0.9990 - 0.9950) * credit_estimate._ANTIGRAVITY_CREDITS_PER_WATERMARK, 2)
    assert second == expected
    assert observed_ts  # 本次观测时刻（诊断用）


def test_credit_probe_returns_none_when_flat_or_unreadable(provider, monkeypatch):
    """水位没降 / 查询失败 → None（记 —），不拿 0 冒充免费。"""
    from buddy_proxy.core import credit_estimate

    credit_estimate._QUOTA_MARKS.clear()
    reset = "2026-10-02T20:28:46Z"

    async def _flat(account_id):
        return {"models": {"gemini-3.8-flash-tiered": _ag_quota(1.0, reset)}}

    monkeypatch.setattr(provider, "_fetch_watermark", _flat)

    async def _flat_twice():
        await provider._credit_probe("u@x.com", "gemini-3.8-flash-tiered", tokens=120)
        return await provider._credit_probe("u@x.com", "gemini-3.8-flash-tiered", tokens=120)

    credit, observed_ts = asyncio.run(_flat_twice())
    assert credit is None  # 水位没降 → 记 —
    assert observed_ts  # 账本仍在，只是没跌

    async def _boom(account_id):
        raise RuntimeError("network down")

    monkeypatch.setattr(provider, "_fetch_watermark", _boom)

    async def _fail():
        return await provider._credit_probe("u@x.com", "gemini-3.8-flash-tiered", tokens=120)

    assert asyncio.run(_fail()) == (None, None)


def test_replay_stream_reports_usage_to_on_close():
    """转换器 aclose 收尾时把流里最后的 token 数交给 on_close，且只回调一次。"""
    import buddy_proxy.antigravity.provider as prov

    class _Resp:
        async def aclose(self):
            self.closed = True

    seen: list[tuple[int | None, int | None]] = []

    async def _on_close(p, c):
        seen.append((p, c))
        return 1.23

    resp = _Resp()
    replay = prov._ReplayStream(
        resp, ["data: {\"usageMetadata\": {\"promptTokenCount\": 157}}"],
        on_close=_on_close,
    )
    async def _drive():
        lines = [ln async for ln in replay.aiter_lines()]
        assert lines  # 缓冲行照常透传
        await replay.aclose()
        await replay.aclose()  # 幂等：只回调一次

    asyncio.run(_drive())
    assert seen == [(157, None)]


def test_settle_frame_books_single_request(provider, monkeypatch):
    """固定连接上水位逐条下降：每条收尾的落差就是这条请求的账。

    实测依据见 ``antigravity.provider._fetch_watermark``：同一连接上连发 4 条，
    收尾读数逐条单调下降（0.7562798 → 0.75617707 → …），落差与该条体量对得上。

    这里显式把采样间隔调回 1（逐条探测），覆盖的是**结算算法**本身；采样闸门
    的行为由 ``test_settle_frame_samples_instead_of_probing_every_request`` 锁。
    """
    import buddy_proxy.antigravity.provider as prov
    from buddy_proxy.core import credit_estimate

    monkeypatch.setattr(prov, "_CREDIT_PROBE_EVERY", 1, raising=True)
    credit_estimate._QUOTA_MARKS.clear()
    reset = "2026-10-02T20:28:46Z"
    # 第一条铺基线，第二条跌 0.004，第三条再跌 0.001。
    fracs = iter([0.9990, 0.9950, 0.9940])

    async def _fake_fetch(account_id):
        return {"models": {"gemini-3.8-flash-tiered": _ag_quota(next(fracs), reset)}}

    monkeypatch.setattr(provider, "_fetch_watermark", _fake_fetch)
    first: dict = {"account": "u@x.com"}
    second: dict = {"account": "u@x.com"}
    third: dict = {"account": "u@x.com"}

    async def _run():
        c1 = await provider._settle_frame(
            "u@x.com", "gemini-3.8-flash-tiered", first, 100, 20)
        c2 = await provider._settle_frame(
            "u@x.com", "gemini-3.8-flash-tiered", second, 100, 20)
        c3 = await provider._settle_frame(
            "u@x.com", "gemini-3.8-flash-tiered", third, 100, 20)
        return c1, c2, c3

    c1, c2, c3 = asyncio.run(_run())
    unit = credit_estimate._ANTIGRAVITY_CREDITS_PER_WATERMARK
    assert c1 is None  # 第一条只铺基线
    assert c2 == round(0.004 * unit, 2) == 4.0
    assert c3 == round(0.001 * unit, 2) == 1.0
    assert "ag_credit" not in first
    assert second["ag_credit"] == 4.0
    assert third["ag_credit"] == 1.0


def test_settle_frame_skips_placeholder_frame(provider, monkeypatch):
    """没埋点（frame 不是 dict）时照常推进水位，但不往任何地方写。"""
    import buddy_proxy.antigravity.provider as prov
    from buddy_proxy.core import credit_estimate

    monkeypatch.setattr(prov, "_CREDIT_PROBE_EVERY", 1, raising=True)
    credit_estimate._QUOTA_MARKS.clear()
    reset = "2026-10-02T20:28:46Z"
    fracs = iter([0.9990, 0.9950])

    async def _fake_fetch(account_id):
        return {"models": {"gemini-3.8-flash-tiered": _ag_quota(next(fracs), reset)}}

    monkeypatch.setattr(provider, "_fetch_watermark", _fake_fetch)

    async def _run():
        await provider._settle_frame("u@x.com", "gemini-3.8-flash-tiered", None, 100, 20)
        return await provider._settle_frame("u@x.com", "gemini-3.8-flash-tiered", None, 100, 20)

    # 第二条照样能结算出数值（给调用方返回），只是没有帧可写。
    assert asyncio.run(_run()) == round(
        0.004 * credit_estimate._ANTIGRAVITY_CREDITS_PER_WATERMARK, 2)


def test_settle_frame_samples_instead_of_probing_every_request(provider, monkeypatch):
    """每 N 条才探一次水位——这是「AC 不能用了」的核心修复。

    原来的实现是**每条**成功请求收尾都打一次 fetchAvailableModels，上游调用量
    因此翻倍，而且「聊一句查一次额度」的固定节奏本身就是 bot 特征。这里锁住
    「5 条只探 1 次」，实现退化回逐条探测时立刻红。
    """
    import buddy_proxy.antigravity.provider as prov
    from buddy_proxy.core import credit_estimate

    credit_estimate._QUOTA_MARKS.clear()
    reset = "2026-10-02T20:28:46Z"
    calls: list[str] = []

    async def _fake_fetch(account_id):
        calls.append(account_id)
        return {"models": {"gemini-3.8-flash-tiered": _ag_quota(0.9990, reset)}}

    monkeypatch.setattr(provider, "_fetch_watermark", _fake_fetch)
    monkeypatch.setattr(prov, "_CREDIT_PROBE_EVERY", 5, raising=True)

    async def _run():
        return [
            await provider._settle_frame(
                "u@x.com", "gemini-3.8-flash-tiered", {"account": "u@x.com"}, 100, 20)
            for _ in range(10)
        ]

    results = asyncio.run(_run())
    assert len(calls) == 2, f"10 条请求应只探 2 次（每 5 条一次），实际 {len(calls)} 次"
    # 水位恒定 → 两次探测都只铺基线/无落差，整条链路上没有任何 ag_credit。
    assert results == [None] * 10


def test_settle_frame_probe_counter_is_per_account(provider, monkeypatch):
    """采样计数按账号隔离：A 号攒的进度不能把 B 号提前推到探测点。

    不分账号的话，多账号轮转时每个号都攒不满 N 条，水位永远读不出来——积分列
    会整片变成 —。
    """
    import buddy_proxy.antigravity.provider as prov
    from buddy_proxy.core import credit_estimate

    credit_estimate._QUOTA_MARKS.clear()
    reset = "2026-10-02T20:28:46Z"
    calls: list[str] = []

    async def _fake_fetch(account_id):
        calls.append(account_id)
        return {"models": {"gemini-3.8-flash-tiered": _ag_quota(0.9990, reset)}}

    monkeypatch.setattr(provider, "_fetch_watermark", _fake_fetch)
    monkeypatch.setattr(prov, "_CREDIT_PROBE_EVERY", 3, raising=True)

    async def _run():
        for _ in range(4):  # a 攒 4 次（应探 1 次）、b 攒 4 次（应探 1 次）
            await provider._settle_frame("a@x.com", "gemini-3.8-flash-tiered", None, 10, 1)
            await provider._settle_frame("b@x.com", "gemini-3.8-flash-tiered", None, 10, 1)

    asyncio.run(_run())
    assert calls.count("a@x.com") == 1
    assert calls.count("b@x.com") == 1


def test_credit_probe_every_one_restores_per_request_probing(provider, monkeypatch):
    """``_CREDIT_PROBE_EVERY=1`` 必须回到逐条探测（排查时的临时开关）。"""
    import buddy_proxy.antigravity.provider as prov
    from buddy_proxy.core import credit_estimate

    credit_estimate._QUOTA_MARKS.clear()
    reset = "2026-10-02T20:28:46Z"
    calls: list[str] = []

    async def _fake_fetch(account_id):
        calls.append(account_id)
        return {"models": {"gemini-3.8-flash-tiered": _ag_quota(0.9990, reset)}}

    monkeypatch.setattr(provider, "_fetch_watermark", _fake_fetch)
    monkeypatch.setattr(prov, "_CREDIT_PROBE_EVERY", 1, raising=True)

    async def _run():
        for _ in range(3):
            await provider._settle_frame("u@x.com", "gemini-3.8-flash-tiered", None, 10, 1)

    asyncio.run(_run())
    assert len(calls) == 3


def test_settle_frame_books_whole_interval_on_probing_request(provider, monkeypatch):
    """区间落差记在触发探测的那一条上，**不按条数均摊**。

    分摊会让日总量少报 1/N（其余 N-1 条都是 None），积分图会系统性偏低。
    这里锁住「一次探测的完整落差 = 这一条的 ag_credit」。
    """
    import buddy_proxy.antigravity.provider as prov
    from buddy_proxy.core import credit_estimate

    credit_estimate._QUOTA_MARKS.clear()
    reset = "2026-10-02T20:28:46Z"
    # 第 5 条那次探测铺基线 0.9990；第 10 条读到 0.9950 → 区间落差 0.004。
    fracs = iter([0.9990, 0.9950])

    async def _fake_fetch(account_id):
        return {"models": {"gemini-3.8-flash-tiered": _ag_quota(next(fracs), reset)}}

    monkeypatch.setattr(provider, "_fetch_watermark", _fake_fetch)
    monkeypatch.setattr(prov, "_CREDIT_PROBE_EVERY", 5, raising=True)

    async def _run():
        frames = [{"account": "u@x.com"} for _ in range(10)]
        out = []
        for f in frames:
            await provider._settle_frame(
                "u@x.com", "gemini-3.8-flash-tiered", f, 100, 20)
            out.append(f.get("ag_credit"))
        return out

    per_frame = asyncio.run(_run())
    unit = credit_estimate._ANTIGRAVITY_CREDITS_PER_WATERMARK
    # 只有第 10 条（第二次探测）拿到整段落差，前 9 条都是 —，且落差**不被 5 除**。
    assert per_frame[:9] == [None] * 9
    assert per_frame[9] == round(0.004 * unit, 2) == 4.0


def test_probe_interval_env_tolerates_garbage(monkeypatch):
    """``ANTIGRAVITY_CREDIT_PROBE_EVERY`` 拼错时回落默认值，不能让通道 import 崩。

    裸 ``int(os.getenv(...))`` 在模块级遇到 ``abc`` 会 ValueError，整个
    antigravity provider import 失败——一个手滑的环境变量把通道彻底打死。
    """
    import importlib

    import buddy_proxy.antigravity.provider as prov

    monkeypatch.setenv("ANTIGRAVITY_CREDIT_PROBE_EVERY", "abc")
    reloaded = importlib.reload(prov)
    try:
        assert reloaded._CREDIT_PROBE_EVERY == 5
    finally:
        monkeypatch.delenv("ANTIGRAVITY_CREDIT_PROBE_EVERY", raising=False)
        importlib.reload(prov)  # 还原模块级常量，别污染后续用例


def test_probe_interval_env_is_honoured(monkeypatch):
    """合法的环境变量要真的生效（否则「临时调成 1 排查」是句空话）。"""
    import importlib

    import buddy_proxy.antigravity.provider as prov

    monkeypatch.setenv("ANTIGRAVITY_CREDIT_PROBE_EVERY", "1")
    # 2026-12-06 常量拆到 quota_flow.py；provider 上是 re-export 的副本，
    # reload provider 不会重新读环境变量，这里直接锁源头的解析结果。
    from buddy_proxy.antigravity import quota_flow
    reloaded_src = importlib.reload(quota_flow)
    reloaded = importlib.reload(prov)
    try:
        assert reloaded_src._CREDIT_PROBE_EVERY == 1
        assert reloaded._CREDIT_PROBE_EVERY == 1
    finally:
        monkeypatch.delenv("ANTIGRAVITY_CREDIT_PROBE_EVERY", raising=False)
        importlib.reload(prov)


def test_record_quota_mark_rebases_on_rise(provider):
    """水位回升（换了连接快照 / 上游重算）：本次记 —，且基线跟到新读数。

    不跟的话，下一次真跌到 0.994 时拿 0.999 的旧基线比，落差会虚增一倍。
    """
    from buddy_proxy.core import credit_estimate

    credit_estimate._QUOTA_MARKS.clear()
    credit_estimate.record_quota_mark("u@x.com", "gemini|1", 0.9990)
    credit, _ = credit_estimate.record_quota_mark("u@x.com", "gemini|1", 0.9995)
    assert credit is None
    credit, _ = credit_estimate.record_quota_mark("u@x.com", "gemini|1", 0.9955)
    # 0.9995 → 0.9955 = 0.004，而不是 0.999 → 0.9955 的 0.0035。
    assert credit == 4.0


def test_record_quota_mark_keeps_baseline_when_unreadable(provider):
    """读不到水位时不动基线：下次观测仍是「与最后一条真实读数」的落差。"""
    from buddy_proxy.core import credit_estimate

    credit_estimate._QUOTA_MARKS.clear()
    credit_estimate.record_quota_mark("u@x.com", "gemini|1", 0.9990)
    credit, observed_ts = credit_estimate.record_quota_mark("u@x.com", "gemini|1", None)
    assert credit is None
    assert observed_ts  # 返回上一条真实读数的时刻，只是不结算
    credit, _ = credit_estimate.record_quota_mark("u@x.com", "gemini|1", 0.9960)
    assert credit == 3.0


def test_record_quota_mark_isolates_accounts(provider):
    """多账号各记各的基线，互不污染。"""
    from buddy_proxy.core import credit_estimate

    credit_estimate._QUOTA_MARKS.clear()
    credit_estimate.record_quota_mark("a@x.com", "gemini|1", 0.9990)
    credit_estimate.record_quota_mark("b@x.com", "gemini|1", 0.5000)
    a, _ = credit_estimate.record_quota_mark("a@x.com", "gemini|1", 0.9970)
    b, _ = credit_estimate.record_quota_mark("b@x.com", "gemini|1", 0.5000)
    assert a == 2.0
    assert b is None


def test_fetch_watermark_pins_connection(provider, monkeypatch):
    """积分探测必须复用同一个 client：换了连接就读到另一份快照（实测会跳）。"""
    import httpx

    import buddy_proxy.antigravity.provider as prov

    created: list[httpx.AsyncClient] = []

    class _Resp:
        status_code = 200
        request = None

        def json(self):
            return {"models": {"gemini-3.8-flash-tiered": _ag_quota(0.75, "2026-10-02T20:28:46Z")}}

        async def aclose(self):
            pass

    class _Client:
        is_closed = False

        def __init__(self, *a, **kw):
            created.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def send(self, req, stream=False):
            return _Resp()

        def build_request(self, *a, **kw):
            return None

    monkeypatch.setattr(prov.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(prov, "ensure_account_token", lambda aid: ("tok", {}))

    async def _run():
        await provider._fetch_watermark("u@x.com")
        await provider._fetch_watermark("u@x.com")
        # 面板路径仍然每次新建，两条路径不能混用同一个 client。
        await provider._fetch_available_models("u@x.com")

    asyncio.run(_run())
    assert len(created) == 2  # 探测 1 条（复用）+ 面板 1 条（新建）


def test_frame_credit_reads_settlement():
    """observability 从请求帧读结算值，读不到记 —。"""
    from buddy_proxy.codebuddy_provider.observability import _frame_credit

    meta: dict = {"ag_credit": 0.42}
    assert _frame_credit(meta) == 0.42
    assert _frame_credit({"ag_credit": None}) is None
    assert _frame_credit({}) is None
    assert _frame_credit(None) is None


# ---------------------------------------------------------------------------
# 额度周期：周额度 vs 5 小时滚动窗口（2026-11-25 实测）
# ---------------------------------------------------------------------------

def test_quota_window_kind_weekly_vs_rolling():
    """按 resetTime 距今的跨度判周期：≥24h 是周额度，否则 5 小时滚动窗。

    阈值取 24h 是因为两个真实窗口之间没有灰区：5h 窗口最远 5h，
    周窗口最远 7 天。用固定 ``now``，测试不随时间漂移。
    """
    from buddy_proxy.antigravity.provider import _quota_window_kind

    now = 1_800_000_000.0
    # 5 小时窗口：4 小时后刷新
    assert _quota_window_kind(now + 4 * 3600, now=now)[0] == "rolling_5h"
    # 刚好 5 小时（窗口上限）仍是滚动窗
    assert _quota_window_kind(now + 5 * 3600, now=now)[0] == "rolling_5h"
    # 周额度：27 小时后（slayadmos 实测形态：首次触达 + 7 天，已过 6 天）
    assert _quota_window_kind(now + 27 * 3600, now=now)[0] == "weekly"
    # 整整 6.5 天后
    assert _quota_window_kind(now + 6.5 * 86400, now=now)[0] == "weekly"
    # 刚好落在阈值上 → 算周额度（>=）
    assert _quota_window_kind(now + 24 * 3600, now=now)[0] == "weekly"
    # 已过重置时刻 / 没给 resetTime → 不编周期
    assert _quota_window_kind(now - 100, now=now)[0] == "rolling_5h"
    assert _quota_window_kind(0, now=now) == ("unknown", "上游未给出重置时间，无法判断额度周期")
    assert _quota_window_kind(None, now=now)[0] == "unknown"


def test_quota_window_kind_notes_name_the_real_wait():
    """给人看的说明必须说清「要等多久」——这正是用户此前的困惑点。"""
    from buddy_proxy.antigravity.provider import _quota_window_kind

    now = 1_800_000_000.0
    kind, note = _quota_window_kind(now + 27 * 3600, now=now)
    assert kind == "weekly"
    assert "周额度" in note and "7 天" in note
    assert "不是 5 小时" in note, "必须明确否定 5 小时，否则用户以为等等就回来"
    assert "1.1 天" in note, f"应给出具体等待时长（27h≈1.1 天），实际: {note}"

    kind, note = _quota_window_kind(now + 4 * 3600, now=now)
    assert kind == "rolling_5h"
    assert "5 小时" in note and "4 小时" in note


def test_quota_items_mark_claude_as_weekly_with_real_upstream_shape(provider, tmp_path, monkeypatch):
    """端到端：用 2026-11-25 对账出的**真实上游形状**喂进去，Claude/GPT 组
    必须被标成 ``weekly``，Gemini 组标成 ``rolling_5h``。

    真实数据（账号 slayadmos，now = 2026-11-25 00:30 +08）：
      * Claude/GPT  剩 1.9%   resetTime 2026-11-25T19:30:03Z（本地 11-26 03:30）
      * Gemini      剩 94.9%  resetTime 2026-11-24T20:35:xxZ（本地 11-25 04:35）
    此前两者都被标成「下一个 5 小时窗口刷新点」——Claude 那条是错的，
    用户看着「剩 1.9%」以为等几小时就回满，实际要等到第二天。
    """
    monkeypatch.setenv("ANTIGRAVITY_OAUTH_JSON", str(tmp_path / "ag.json"))
    from buddy_proxy.antigravity import credentials as creds

    creds.save_cred({"access_token": "a", "refresh_token": "r",
                     "expiry": "2099-01-01T00:00:00+00:00", "email": "u@x.com",
                     "project_id": "p"})

    async def _fake_fetch(account_id=None):
        return {"models": {
            "claude-opus-5-5-high": {"quotaInfo": {"remainingFraction": 0.0188608,
                                                   "resetTime": "2026-11-25T19:30:03Z"}},
            "claude-sonnet-5-5-high": {"quotaInfo": {"remainingFraction": 0.0188608,
                                                     "resetTime": "2026-11-25T19:30:03Z"}},
            "gpt-oss-120b-medium": {"quotaInfo": {"remainingFraction": 0.0188608,
                                                  "resetTime": "2026-11-25T19:30:03Z"}},
            "gemini-4-hydrogen-high": {"quotaInfo": {"remainingFraction": 0.94132346,
                                                     "resetTime": "2026-11-24T20:35:00Z"}},
            "gemini-4-argon-high": {"quotaInfo": {"remainingFraction": 0.94132346,
                                                  "resetTime": "2026-11-24T20:35:00Z"}},
        }}

    import buddy_proxy.antigravity.provider as prov

    monkeypatch.setattr(provider, "_fetch_available_models", _fake_fetch)
    monkeypatch.setattr(prov, "_run_sync", lambda factory: prov.asyncio.run(factory()))
    provider._models = [
        {"id": "claude-opus-5-5", "group": "claude-gpt"},
        {"id": "claude-sonnet-5-5", "group": "claude-gpt"},
        {"id": "gpt-oss-120b", "group": "claude-gpt"},
        {"id": "gemini-4-hydrogen", "group": "gemini"},
        {"id": "gemini-4-argon", "group": "gemini"},
    ]
    # 把「现在」钉在采集这份快照的时刻：2026-11-24T16:30:00Z（本地 11-25 00:30）
    fixed_now = prov._iso_to_epoch("2026-11-24T16:30:00Z")
    monkeypatch.setattr(prov.time, "time", lambda: fixed_now)

    by_group = {i["label"]: i for i in provider.quota()["items"]}
    claude = by_group["Claude/GPT 组"]
    gemini = by_group["Gemini 组"]

    assert claude["window"] == "weekly", "Claude/GPT 是周额度，必须标 weekly"
    assert "周额度" in claude["reset_note"]
    assert "不是 5 小时" in claude["reset_note"]
    assert claude["remaining"] == 18.9, "1.9% → 千分制 18.9"

    assert gemini["window"] == "rolling_5h"
    assert "5 小时" in gemini["reset_note"]
    assert gemini["remaining"] == 941.3


def test_quota_unused_claude_account_is_not_marked_weekly(provider, tmp_path, monkeypatch):
    """没用过 Claude 的账号是满额的，resetTime 落在几小时后——这时**不能**标周额度。

    这是「按跨度判、不按组名写死」的理由。实测 lingyibin：Claude 100%、
    resetTime 05:13（4.7 小时后），它确实还没进周窗口。若按「Claude 组 = 周」
    写死，会给一个满额的池挂上「周额度 · 约 4 小时后回满」——自相矛盾。
    """
    monkeypatch.setenv("ANTIGRAVITY_OAUTH_JSON", str(tmp_path / "ag.json"))
    from buddy_proxy.antigravity import credentials as creds

    creds.save_cred({"access_token": "a", "refresh_token": "r",
                     "expiry": "2099-01-01T00:00:00+00:00", "email": "u@x.com",
                     "project_id": "p"})

    async def _fake_fetch(account_id=None):
        return {"models": {
            "claude-opus-5-5-high": {"quotaInfo": {"remainingFraction": 1.0,
                                                   "resetTime": "2026-11-24T21:13:00Z"}},
            "gpt-oss-120b-medium": {"quotaInfo": {"remainingFraction": 1.0,
                                                  "resetTime": "2026-11-24T21:13:00Z"}},
        }}

    import buddy_proxy.antigravity.provider as prov

    monkeypatch.setattr(provider, "_fetch_available_models", _fake_fetch)
    monkeypatch.setattr(prov, "_run_sync", lambda factory: prov.asyncio.run(factory()))
    provider._models = [
        {"id": "claude-opus-5-5", "group": "claude-gpt"},
        {"id": "gpt-oss-120b", "group": "claude-gpt"},
    ]
    fixed_now = prov._iso_to_epoch("2026-11-24T16:30:00Z")
    monkeypatch.setattr(prov.time, "time", lambda: fixed_now)

    (item,) = provider.quota()["items"]
    assert item["window"] == "rolling_5h", "满额 + 几小时后刷新 = 还没进周窗口"
    assert "周额度" not in item["reset_note"]


def test_quota_claude_group_split_uses_model_names_not_duplicate_group(provider, tmp_path, monkeypatch):
    """Claude/GPT 组内部拆成两池时，后缀用模型名区分，不能重复组名。

    自审 PR #335 时发现：我把 `_quota_pool_suffix` 的兜底从「Claude/GPT 5 小时池」
    改成了「（Claude/GPT）」——与前缀重复。opus 与 sonnet/gpt-oss 的 resetTime
    一旦不同就会拆池，两个池都叫「Claude/GPT 组（Claude/GPT）」，必然撞车，
    最后落到时间戳兜底变成「…（Claude/GPT）（11-26 03:30 重置）」：
    唯一是唯一了，但又长又没信息。
    """
    monkeypatch.setenv("ANTIGRAVITY_OAUTH_JSON", str(tmp_path / "ag.json"))
    from buddy_proxy.antigravity import credentials as creds

    creds.save_cred({"access_token": "a", "refresh_token": "r",
                     "expiry": "2099-01-01T00:00:00+00:00", "email": "u@x.com",
                     "project_id": "p"})

    async def _fake_fetch(account_id=None):
        return {"models": {
            "claude-opus-5-5-high": {"quotaInfo": {"remainingFraction": 0.2,
                                                   "resetTime": "2026-11-25T19:30:03Z"}},
            "claude-sonnet-5-5-high": {"quotaInfo": {"remainingFraction": 0.7,
                                                     "resetTime": "2026-11-25T21:00:00Z"}},
            "gpt-oss-120b-medium": {"quotaInfo": {"remainingFraction": 0.7,
                                                  "resetTime": "2026-11-25T21:00:00Z"}},
        }}

    import buddy_proxy.antigravity.provider as prov

    monkeypatch.setattr(provider, "_fetch_available_models", _fake_fetch)
    monkeypatch.setattr(prov, "_run_sync", lambda factory: prov.asyncio.run(factory()))
    provider._models = [
        {"id": "claude-opus-5-5", "group": "claude-gpt"},
        {"id": "claude-sonnet-5-5", "group": "claude-gpt"},
        {"id": "gpt-oss-120b", "group": "claude-gpt"},
    ]
    monkeypatch.setattr(prov.time, "time", lambda: prov._iso_to_epoch("2026-11-24T16:30:00Z"))

    items = provider.quota()["items"]
    labels = [i["label"] for i in items]
    assert len(labels) == len(set(labels)) == 2, labels
    assert not any("（Claude/GPT）" in lab for lab in labels), f"后缀不该重复组名: {labels}"
    assert not any("重置）" in lab for lab in labels), f"不该落到时间戳兜底: {labels}"
    by_label = {i["label"]: i for i in items}
    opus = next(i for i in items if i["models_in_group"] == ["claude-opus-5-5"])
    rest = next(i for i in items if i["models_in_group"] == ["claude-sonnet-5-5", "gpt-oss-120b"])
    assert "claude-opus-5-5" in opus["label"]
    assert "claude-sonnet-5-5" in rest["label"] and "gpt-oss-120b" in rest["label"]
    assert opus["remaining"] == 200.0 and rest["remaining"] == 700.0


def test_quota_window_kind_dead_zone_does_not_contradict_itself():
    """6h~24h 的跨度两个已知窗口都解释不了 → 不硬套任何一个。

    自审 PR #335 时 reviewer 指出的盲区：原先 5.5h~24h 全判 rolling_5h，文案会是
    「5 小时滚动窗口，约 20 小时后刷新」——一句话自相矛盾。这个区间在
    2026-11-25 的实测里没出现过，但上游加新档位 / 时钟漂移就会撞上。
    认不出就说认不出。
    """
    from buddy_proxy.antigravity.provider import (
        _ROLLING_5H_MAX_GAP_S,
        _WEEKLY_WINDOW_MIN_GAP_S,
        _quota_window_kind,
    )

    now = 1_800_000_000.0
    # 阈值自检：余量档必须严格小于周额度档，否则中间地带为空、本测试形同虚设
    assert 5 * 3600 < _ROLLING_5H_MAX_GAP_S < _WEEKLY_WINDOW_MIN_GAP_S

    for hours in (8, 12, 20, 23.9):
        kind, note = _quota_window_kind(now + hours * 3600, now=now)
        assert kind == "unknown", f"gap={hours}h 应判 unknown，实际 {kind}"
        # 只陈述事实：说「约 N 小时后刷新」，不下周期结论
        assert f"约 {hours:.0f} 小时后" in note, note
        # 关键：不能出现「5 小时窗口…N 小时后刷新」这种自相矛盾
        assert "5 小时滚动窗口" not in note, f"自相矛盾的文案: {note}"
        assert "周额度" not in note, f"没依据说是周窗口: {note}"
        assert "周期未知" in note, note

    # 余量以内仍是 5h 窗（时钟偏差不该把正常的 5h 窗误判成未知）
    assert _quota_window_kind(now + 5 * 3600, now=now)[0] == "rolling_5h"
    assert _quota_window_kind(now + _ROLLING_5H_MAX_GAP_S, now=now)[0] == "rolling_5h"
    # 刚过余量 → 立刻变 unknown
    assert _quota_window_kind(now + _ROLLING_5H_MAX_GAP_S + 1, now=now)[0] == "unknown"


def test_summary_quota_items_parses_weekly_and_5h():
    from buddy_proxy.antigravity.provider import _summary_quota_items

    summary = {
        "groups": [
            {
                "displayName": "Claude and GPT models",
                "description": "Models within this group: Claude Opus, Claude Sonnet, GPT-OSS",
                "buckets": [
                    {
                        "bucketId": "3p-weekly",
                        "window": "weekly",
                        "resetTime": "2026-12-07T18:43:41Z",
                        "remainingFraction": 0.75,
                    },
                    {
                        "bucketId": "3p-5h",
                        "window": "5h",
                        "resetTime": "2026-11-30T23:43:41Z",
                        "remainingFraction": 1,
                    },
                ],
            }
        ]
    }
    items = _summary_quota_items(summary, "AG #1 · ")
    assert len(items) == 2
    assert items[0]["label"] == "AG #1 · Claude/GPT 组 · 周额度"
    assert items[0]["window"] == "weekly"
    assert items[0]["unit"] == "percent"
    assert items[0]["percent"] == 25.0
    assert items[0]["remaining"] is None
    assert items[0]["used"] is None
    assert items[0]["reset_ts"] is not None

    assert items[1]["label"] == "AG #1 · Claude/GPT 组 · 5h 额度"
    assert items[1]["window"] == "rolling_5h"
    assert items[1]["percent"] == 0.0
    assert items[1]["remaining"] == 1000.0


def test_quota_one_merges_summary_and_keeps_gemini(monkeypatch, provider):
    class _Acct:
        id = "acct-1"

    async def _fake_models(_aid):
        return {
            "models": {
                "gemini-4-hydrogen": {"quotaInfo": {"remainingFraction": 0.9, "resetTime": "2026-12-01T05:00:00Z"}},
                "claude-opus-5-5": {"quotaInfo": {"remainingFraction": 1.0, "resetTime": "2026-12-01T05:00:00Z"}},
            }
        }

    async def _fake_summary(_aid):
        return {
            "groups": [
                {
                    "displayName": "Claude and GPT models",
                    "buckets": [
                        {"window": "weekly", "remainingFraction": 0.8, "resetTime": "2026-12-07T18:43:41Z"},
                        {"window": "5h", "remainingFraction": 1.0, "resetTime": "2026-12-01T05:00:00Z"},
                    ],
                }
            ]
        }

    monkeypatch.setattr(provider, "_fetch_available_models", _fake_models)
    monkeypatch.setattr(provider, "_fetch_quota_summary_safe", _fake_summary)

    items, ok = provider._quota_one(_Acct(), 1, multi=True)
    assert ok is True
    labels = [it["label"] for it in items]
    assert "AG #1 · Claude/GPT 组 · 周额度" in labels
    assert "AG #1 · Claude/GPT 组 · 5h 额度" in labels
    assert "AG #1 · Gemini 组" in labels
    assert "AG #1 · Claude/GPT 组" not in labels



def test_error_detail_with_extras_keeps_quota_fields_and_hashes():
    """429 的 ``error.details`` 要能落到日志里（这是唯一能区分 429 原因的地方）。

    2026-12-02 排查「额度读数满额却全线 429」时，日志里只有一句
    "Resource has been exhausted"；上游其实把 quotaMetric/quotaId 放在
    details 里。同时必须遵守日志纪律：只留白名单字段，不能整段落 body。
    """
    import httpx

    from buddy_proxy.antigravity.provider import _error_detail_with_extras

    payload = {"error": {
        "code": 429,
        "message": "Resource has been exhausted (e.g. check quota).",
        "details": [{
            "@type": "type.googleapis.com/google.rpc.QuotaFailure",
            "quotaMetric": "generativelanguage.googleapis.com/requests",
            "quotaId": "GenerateRequestsPerDayPerProjectPerModel",
            "quotaValue": "100",
            "reason": "RATE_LIMIT_EXCEEDED",
            "internal_secret_marker": "must-not-leak",
        }],
    }}
    message, diag = asyncio.run(
        _error_detail_with_extras(httpx.Response(429, json=payload), False))

    assert "Resource has been exhausted" in message
    assert "quotaMetric" in diag and "GenerateRequestsPerDay" in diag
    assert "internal_secret_marker" not in diag
    assert "sha256=" in diag


def test_error_detail_with_extras_empty_without_details():
    """裸 429（没有 details）要如实返回空串，由调用方标记「裸429」。"""
    import httpx

    from buddy_proxy.antigravity.provider import _error_detail_with_extras

    payload = {"error": {"code": 429,
                         "message": "Resource has been exhausted (e.g. check quota)."}}
    message, diag = asyncio.run(
        _error_detail_with_extras(httpx.Response(429, json=payload), False))

    assert "Resource has been exhausted" in message
    assert diag == ""


def test_quota_summary_failure_warns_once_per_hour_per_account(monkeypatch):
    """额度摘要接口失败不能继续静默（原来只打 debug）。"""
    from buddy_proxy.antigravity import provider as ag

    calls: list[tuple] = []
    monkeypatch.setattr(ag.log, "warning", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(ag, "_quota_summary_warned", {})

    ag._warn_quota_summary_failure("a@x", 403)
    ag._warn_quota_summary_failure("a@x", 403)   # 一小时内重复：吞掉
    ag._warn_quota_summary_failure("b@x", 429)
    # 网络层失败也要告警（被"掐掉"未必是 4xx）
    ag._warn_quota_summary_failure("c@x", None, exc=TimeoutError("timed out"))

    assert [c[1] for c in calls] == ["a@x", "b@x", "c@x"]
    assert [c[2] for c in calls] == ["HTTP 403", "HTTP 429", "TimeoutError: timed out"]


def test_quota_panel_works_by_default_but_skips_summary_rpc(monkeypatch, provider):
    """默认配置下：面板照常用 ``fetchAvailableModels`` 画进度条，但**不打**
    ``retrieveUserQuotaSummary``。

    #451 曾把两个接口一起停掉，额度页整页没有账号卡。``fetchAvailableModels`` 是
    10-02 起的老数据源，真正新增/高频的只有摘要接口和每请求积分探测，只有这两处
    受开关管。这条锁住两头：面板必须有数据（不能退回说明条），摘要接口必须没发。
    """
    from types import SimpleNamespace

    from buddy_proxy.antigravity import provider as ag

    monkeypatch.setattr(ag, "_QUOTA_RPC_ENABLED", False)
    monkeypatch.setattr(ag, "list_accounts",
                        lambda: [SimpleNamespace(id="a@x", email="a@x")])
    monkeypatch.setattr(ag, "load_account_cred", lambda _aid: {})
    monkeypatch.setattr(ag, "_run_sync", lambda factory: ag.asyncio.run(factory()))
    # 2026-12-06 quota 编排拆到 quota_flow.py 后，那边要延迟取 provider 模块
    # 才能看到这些 patch（见 quota_flow._provider_mod 的注释）。
    from buddy_proxy.antigravity import quota_flow
    monkeypatch.setattr(quota_flow, "list_accounts", ag.list_accounts)
    monkeypatch.setattr(quota_flow, "_run_sync", ag._run_sync)

    async def fake_models(account_id=None):
        return {"models": {
            "gemini-4-hydrogen-high": {"quotaInfo": {
                "remainingFraction": 0.5, "resetTime": "2026-12-02T20:00:00Z"}},
        }}

    def boom(*a, **k):
        raise AssertionError("摘要接口默认关闭时不该取 token / 打上游")

    monkeypatch.setattr(provider, "_fetch_available_models", fake_models)
    # 摘要接口的早退发生在取 token 之前；谁删了早退，这里立刻红。
    monkeypatch.setattr(ag, "ensure_account_token", boom)

    data = provider.quota()
    assert data is not None
    labels = [i["label"] for i in data["items"]]
    assert not any("已停用" in label for label in labels), labels
    gemini = next(i for i in data["items"] if "Gemini" in i["label"])
    assert gemini["percent"] is not None, "面板必须有真进度条，不能退回纯文案条"


def test_credit_probe_skips_internal_rpc_by_default(monkeypatch, provider):
    """积分探测（每条请求收尾都会跑）默认不打 ``fetchAvailableModels``。"""
    from buddy_proxy.antigravity import provider as ag

    monkeypatch.setattr(ag, "_QUOTA_RPC_ENABLED", False)

    def boom(*a, **k):
        raise AssertionError("默认配置下不该打上游水位接口")

    monkeypatch.setattr(provider, "_fetch_watermark", boom)

    async def call():
        return await provider._credit_probe("a@x", "gemini-4-hydrogen-high", tokens=10)

    assert asyncio.run(call()) == (None, None)


def test_refresh_models_still_works_when_rpc_switch_is_off(monkeypatch, provider):
    """模型目录刷新用的是老接口 ``fetchAvailableModels``，不受开关管。

    #451 曾让它在开关关着时直接抛「已停用」，模型页「重新拉取」和 context_guard
    找不到窗口时的刷新都废了。这里锁住：开关关着时它必须真去取目录，且不抛错。
    """
    from types import SimpleNamespace

    from buddy_proxy.antigravity import provider as ag

    monkeypatch.setattr(ag, "_QUOTA_RPC_ENABLED", False)
    monkeypatch.setattr(ag, "list_accounts",
                        lambda: [SimpleNamespace(id="a@x", email="a@x")])
    calls: list[str] = []

    async def fake_models(account_id=None):
        calls.append(str(account_id))
        return {"models": {"gemini-4-argon-low": {}, "gemini-4-argon-high": {}}}

    monkeypatch.setattr(provider, "_fetch_available_models", fake_models)

    asyncio.run(provider.refresh_models())

    assert calls == ["a@x"], "目录刷新必须真的去取了 fetchAvailableModels"
