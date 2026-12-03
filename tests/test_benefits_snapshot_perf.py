"""snapshot 的三个性能/鲁棒性语义（2026-10-11 benefits 卡顿修复）：

1. **通道间并发**：串行时整页 = 各通道之和（实测 15-27s），并发后 = 最慢一家。
2. **stale-while-revalidate**：缓存过期先回旧值、后台刷新，页面不再整页等上游。
3. **单查询硬超时**：provider 自己的超时失灵（实测单键挂过 930s）时，
   ``QUERY_TIMEOUT_S`` 兜底把这次查询按失败短缓存，页面照常出。

运行：
    .venv/bin/python -m pytest tests/test_benefits_snapshot_perf.py -v
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from buddy_proxy import benefits as bm
from buddy_proxy.benefits import BenefitsManager


class _FakeProvider:
    """最小 provider：quota 可注入延迟/返回值/异常；不支持签到。"""

    id = "fake"
    name = "Fake"
    supports_checkin = False

    def __init__(self, pid="fake", delay=0.0, results=None):
        self.id = pid
        self.name = pid
        self.delay = delay
        self.results = list(results or [])
        self.calls = 0

    def quota(self):
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        if self.results:
            item = self.results.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return {"items": [], "level": None}


def _manager(providers):
    return BenefitsManager("/dev/null", SimpleNamespace(providers=providers))


def test_snapshot_queries_providers_concurrently():
    """并发：两家各睡 0.4s，整页应 ≈0.4s（串行至少 0.8s）。"""

    async def run():
        fakes = {"slow1": _FakeProvider("slow1", delay=0.4),
                 "slow2": _FakeProvider("slow2", delay=0.4)}
        mgr = _manager({})
        # 摘掉默认 codebuddy 通道，计时不受真实网络行为影响
        mgr._providers = lambda: dict(fakes)
        t0 = time.monotonic()
        snap = await mgr.snapshot()
        return time.monotonic() - t0, snap

    elapsed, snap = asyncio.run(run())
    ids = [p["id"] for p in snap["providers"]]
    assert set(ids) == {"slow1", "slow2"}
    assert elapsed < 0.7, f"通道查询没有并发（耗时 {elapsed:.2f}s）"


def test_snapshot_returns_stale_and_refreshes_in_background():
    """SWR：过期缓存先回旧值（不等上游），后台任务刷完下一轮见新值。"""

    async def run():
        p = _FakeProvider(results=[{"items": ["v1"], "level": None},
                                   {"items": ["v2"], "level": None}])
        mgr = _manager({"fake": p})
        snap1 = await mgr.snapshot()
        got1 = next(e for e in snap1["providers"] if e["id"] == "fake")
        assert got1["quota"]["items"] == ["v1"]  # 冷缓存同步查 → v1

        # 人为把缓存推过期（比等 QUOTA_TTL_S 快）。额度缓存的 TTL 自 2026-12 起
        # 独立于 SNAPSHOT_TTL_S（见 benefits.QUOTA_TTL_S），用短 TTL 挪时间戳
        # 已挪不进「过期」区，会让后面的后台刷新断言永远不成立。
        ts, data = mgr._cache["quota:fake"]
        mgr._cache["quota:fake"] = (ts - bm.QUOTA_TTL_S - 1, data)

        t0 = time.monotonic()
        snap2 = await mgr.snapshot()
        elapsed = time.monotonic() - t0
        got2 = next(e for e in snap2["providers"] if e["id"] == "fake")
        # 过期缓存：立刻拿旧值，不阻塞
        assert got2["quota"]["items"] == ["v1"], "过期缓存应先回旧值"
        assert elapsed < 0.1, f"过期缓存不该同步等上游（耗时 {elapsed:.2f}s）"

        # 后台刷完 → 新值进缓存，再取就是 v2
        await asyncio.gather(*mgr._refreshing.values())
        snap3 = await mgr.snapshot()
        got3 = next(e for e in snap3["providers"] if e["id"] == "fake")
        assert got3["quota"]["items"] == ["v2"]
        assert p.calls == 2, "后台刷新应再打一次上游（共 2 次）"

    asyncio.run(run())


def test_query_timeout_bounds_hang_and_short_caches_failure(monkeypatch):
    """超时兜底：上游挂死时按失败返回，不拖整页；失败短缓存 30s。"""

    async def run():
        monkeypatch.setattr(bm, "QUERY_TIMEOUT_S", 0.2)
        p = _FakeProvider(delay=5.0)  # 远超 0.2s 兜底线的「挂起」
        mgr = _manager({"fake": p})
        t0 = time.monotonic()
        snap = await mgr.snapshot()
        elapsed = time.monotonic() - t0
        got = next(e for e in snap["providers"] if e["id"] == "fake")
        assert elapsed < 2.0, f"挂起的通道该被 {0.2}s 兜底截断（耗时 {elapsed:.2f}s）"
        assert "超时" in str(got["quota"].get("error")), got["quota"]
        # 失败短缓存：窗口期内再查不打上游（底层线程仍在跑，结果丢弃）
        before = p.calls
        snap2 = await mgr.snapshot()
        assert p.calls == before
        ts, data = mgr._cache["quota:fake"]
        assert bm._is_failure(data)

    asyncio.run(run())


def test_kick_refresh_dedupes_inflight_tasks():
    """同键在飞任务去重：连续两次触发只查一次。"""

    async def run():
        mgr = _manager({})
        calls: list[str] = []

        async def fake_query(key, fn=None, *args):
            calls.append(key)
            await asyncio.sleep(0.1)
            return {"new": key}

        # 打桩 _query：_kick_refresh 调 self._query(key, fn)，实例属性可遮蔽
        mgr._query = fake_query

        mgr._kick_refresh("quota:a", lambda: None)
        mgr._kick_refresh("quota:a", lambda: None)
        mgr._kick_refresh("quota:b", lambda: None)
        assert sorted(mgr._refreshing) == ["quota:a", "quota:b"], "同键应去重"
        await asyncio.gather(*mgr._refreshing.values())
        assert sorted(calls) == ["quota:a", "quota:b"], "同键只查一次"
        assert mgr._refreshing == {}, "完成后应从在飞表摘除"

    asyncio.run(run())


def test_stale_while_revalidate_skips_failure_results(monkeypatch):
    """失败结果过期不走 SWR：同步重查（「30s 后自愈」语义，与
    test_trae_pat_failover 的 short_ttl 测试同一条钉子；先回旧错误再后台刷
    的话，short-TTL 自愈承诺就落空了——CI 在 3.10 上抓到过这个 race）。"""

    async def run():
        calls: list[int] = []

        def boom():
            calls.append(1)
            raise RuntimeError("offline")

        mgr = _manager({})
        first = await mgr._cached("k", boom)
        assert first["error"] == "offline"
        assert len(calls) == 1
        # 把失败缓存推过 FAILURE_TTL_S → 必须同步重查（而不是回旧错误+后台）
        ts, data = mgr._cache["k"]
        mgr._cache["k"] = (ts - bm.FAILURE_TTL_S - 1, data)
        second = await mgr._cached("k", boom)
        assert second["error"] == "offline"
        assert len(calls) == 2, "失败过期要同步重查，短 TTL 才能兑现自愈"
        assert not mgr._refreshing, "失败路径不该留后台任务"

    asyncio.run(run())


def test_no_slow_providers_allowlist_survives_anywhere():
    """``SLOW_PROVIDERS`` 必须保持删除状态。

    #310 引入了「慢通道名单」（默认只含 antigravity），#311 换成「任何未命中
    缓存的通道都异步预热」——名单失去消费方，但常量在文件里又躺了两个月。

    为什么用测试钉住而不是靠 code review 发现：**死常量的坏处不是浪费一行内存，
    而是它看起来像一个生效的开关。** 下一个人想让某通道走渐进加载时，会先去改
    这份名单（它就在 fast_only 相关注释旁边），改完测不出来有效果、也测不出来
    没效果——它的存在本身就是误导。

    真需要控制渐进加载的粒度，用 `_cache` 命中与否（自适应），别再引入名单。
    """
    from buddy_proxy import benefits as b

    assert not hasattr(b, "SLOW_PROVIDERS"), (
        "SLOW_PROVIDERS 又被加回来了。它没有消费方——#311 已改为按缓存命中判断。"
        "若确实需要按通道控制，请先实现消费方并让 _provider_entry 读它，"
        "再删掉这条测试。"
    )


def test_fast_only_marks_loading_for_any_cold_channel_not_a_named_list(monkeypatch):
    """fast=1 的跳过条件是「缓存未命中」，与通道名无关。

    回归对象：#310 时代只有 ``SLOW_PROVIDERS`` 里的通道（默认 ``antigravity``）
    才被跳过。这条用例的通道叫 ``codebuddy``——那个实测单查 12s、却**不在名单
    里**的真实受害者，正是 #311 要修的场景。

    **这条用例在 #310 的实现下会失败、在 #311 下通过**（名字不在名单里 →
    #310 里不会被跳过 → 同步等满上游延迟 → ``loading`` 不是 True）。写清这点
    很重要：否则将来有人看到它一直绿，会以为名单本来就是多余的，而不是
    「名单被一个更强的判据取代了」。判据是「缓存命中与否」，自适应，不靠维护。
    """
    monkeypatch.setattr(bm, "SNAPSHOT_TTL_S", 300.0, raising=False)
    monkeypatch.setattr(bm, "FAILURE_TTL_S", 30.0, raising=False)

    pid = "codebuddy"
    never_listed = _FakeProvider(pid, delay=0.0, results={"used": 1, "total": 2})
    mgr = _manager({pid: never_listed})

    snap = asyncio.run(mgr.snapshot(set(), fast_only=True))
    entry = next(e for e in snap["providers"] if e["id"] == pid)

    assert entry.get("loading") is True, (
        "冷缓存的通道在 fast=1 下必须标 loading 并后台预热，不能同步等上游"
    )


def test_fast_only_treats_expired_failure_as_cold(monkeypatch):
    """fast=1 遇到「已过期的失败缓存」必须当冷缓存：标 loading、后台重查。

    回归对象（2026-11-24 实测）：``fast_only`` 原来只判 ``key not in _cache``。
    失败结果**在**缓存里（只是 TTL 30s），于是一过期就绕过异步分支、落进
    ``_cached`` 的同步重查，整页被拖到 ``QUERY_TIMEOUT_S``——``?fast=1`` 稳定
    35.0s，codebuddy / codebuddyintl 标着 ``loading`` 却还是等满。

    这条用例在修复前会失败：第二次 ``snapshot(fast_only=True)`` 会同步等
    3s 才返回，而它本该立刻返回并标 ``loading``。
    """
    monkeypatch.setattr(bm, "SNAPSHOT_TTL_S", 300.0, raising=False)
    monkeypatch.setattr(bm, "FAILURE_TTL_S", 0.05, raising=False)

    pid = "codebuddy"
    # 第一次失败（超时类异常）→ 进缓存；之后每次真查都要 3s
    p = _FakeProvider(pid, delay=3.0, results=[RuntimeError("upstream timeout")])
    mgr = _manager({pid: p})
    mgr._providers = lambda: {pid: p}

    async def run():
        first = await mgr.snapshot(set(), fast_only=True)
        e1 = next(e for e in first["providers"] if e["id"] == pid)
        # 冷缓存：异步预热，不等
        assert e1.get("loading") is True
        # 等后台那次失败落缓存
        await asyncio.sleep(0.01)
        for t in list(mgr._refreshing.values()):
            await t
        # 让失败缓存过期
        await asyncio.sleep(0.06)
        t0 = time.monotonic()
        second = await mgr.snapshot(set(), fast_only=True)
        elapsed = time.monotonic() - t0
        e2 = next(e for e in second["providers"] if e["id"] == pid)
        return elapsed, e2

    elapsed, e2 = asyncio.run(run())
    assert e2.get("loading") is True, (
        "过期的失败缓存必须被 fast=1 当冷缓存处理（标 loading + 后台重查），"
        "不能同步重查把整页拖到 QUERY_TIMEOUT_S"
    )
    assert elapsed < 0.5, f"fast=1 被同步重查拖住了：{elapsed:.2f}s（应 <0.5s）"


def test_non_fast_snapshot_still_retries_expired_failure_synchronously(monkeypatch):
    """不带 fast=1 的普通快照：过期失败仍同步重查——行为不能被顺手改掉。

    这是「短 TTL、30s 后自愈」语义的另一半（``test_failure_result_uses_short_ttl``
    钉的是 TTL 本身，这条钉的是「过期后真去查」）。修复只该影响 ``fast=1``。
    """
    monkeypatch.setattr(bm, "SNAPSHOT_TTL_S", 300.0, raising=False)
    monkeypatch.setattr(bm, "FAILURE_TTL_S", 0.05, raising=False)

    pid = "fake"
    # 先失败一次，然后给一个好结果
    p = _FakeProvider(pid, delay=0.0,
                      results=[RuntimeError("boom"), {"items": [], "level": "ok"}])
    mgr = _manager({pid: p})
    mgr._providers = lambda: {pid: p}

    async def run():
        first = await mgr.snapshot(set())
        e1 = next(e for e in first["providers"] if e["id"] == pid)
        await asyncio.sleep(0.06)
        second = await mgr.snapshot(set())
        e2 = next(e for e in second["providers"] if e["id"] == pid)
        return e1, e2

    e1, e2 = asyncio.run(run())
    assert e1.get("loading") is None, "普通快照不该标 loading"
    assert e2["quota"]["level"] == "ok", "普通快照在失败缓存过期后应同步拿到新结果"


@pytest.mark.parametrize("scope", ["checkin", "quota"])
def test_fast_snapshot_returns_flipped_cache_without_waiting_and_dedupes(scope):
    """到点翻转的成功缓存不能阻塞 fast 首屏；重复首屏只刷新同键一次。"""
    async def run():
        now = time.time()
        old_checkin = {"checked_in": True, "claimable": False, "next_ts": now - 1}
        new_checkin = {"checked_in": False, "claimable": True, "next_ts": now + 3600}
        old_quota = {"items": [{"used": 58, "total": 58, "reset_ts": now - 1}]}
        new_quota = {"items": [{"used": 0, "total": 58, "reset_ts": now + 3600}]}
        gate = asyncio.Event()
        calls = 0

        class Rotating(_FakeProvider):
            supports_checkin = True

            async def _updated(self, query_scope):
                nonlocal calls
                if query_scope == scope:
                    calls += 1
                    await gate.wait()
                return new_checkin if query_scope == "checkin" else new_quota

            async def checkin_status(self):
                return await self._updated("checkin")

            async def quota(self):
                return await self._updated("quota")

        p = Rotating()
        mgr = _manager({"fake": p})
        mgr._providers = lambda: {"fake": p}
        # 两个缓存仍在各自 TTL 内，只有被测 scope 的状态到点翻转。
        mgr._cache["checkin:fake"] = (now, old_checkin if scope == "checkin" else new_checkin)
        mgr._cache["quota:fake"] = (now, old_quota if scope == "quota" else new_quota)
        try:
            t0 = time.monotonic()
            snap = await asyncio.wait_for(mgr.snapshot(fast_only=True), timeout=0.5)
            assert time.monotonic() - t0 < 0.5, "fast 首屏不该等翻转状态的上游查询"
            entry = snap["providers"][0]
            assert not entry.get("loading"), "有旧快照就展示它，不退成空 loading 卡"
            if scope == "checkin":
                assert entry[scope]["checked_in"] is True
            else:
                assert entry[scope]["items"][0]["used"] == 58
            await asyncio.sleep(0)
            inflight = mgr._refreshing[f"{scope}:fake"]
            # 并发首屏复用同一在飞任务；子请求也应等它，而不是重新查。
            snapshots = await asyncio.wait_for(asyncio.gather(
                *(mgr.snapshot(fast_only=True) for _ in range(4))), timeout=0.5)
            assert len(snapshots) == 4
            assert mgr._refreshing[f"{scope}:fake"] is inflight
            detail = asyncio.create_task(mgr.provider_entry("fake"))
            await asyncio.sleep(0.01)
            assert not detail.done()
            assert calls == 1
            gate.set()
            updated = await detail
            if scope == "checkin":
                assert updated[scope]["claimable"] is True
            else:
                assert updated[scope]["items"][0]["used"] == 0
            assert calls == 1, "首屏和拆分子请求不应重复打上游"
        finally:
            gate.set()
            await asyncio.gather(*list(mgr._refreshing.values()))

    asyncio.run(run())


def test_fast_quota_snapshot_respects_its_longer_ttl():
    """fast 分支不能把额度 900s TTL 偷换成签到的 300s TTL。"""
    async def run():
        now = time.time()
        p = _FakeProvider("antigravity")
        mgr = _manager({"antigravity": p})
        mgr._providers = lambda: {"antigravity": p}
        old = {"items": [{"used": 1, "total": 10, "reset_ts": now + 3600}]}
        age = (bm.SNAPSHOT_TTL_S + bm.QUOTA_TTL_S) / 2
        mgr._cache["quota:antigravity"] = (now - age, old)
        snap = await mgr.snapshot(fast_only=True)
        assert snap["providers"][0]["quota"]["items"] == old["items"]
        assert not mgr._refreshing, "额度 TTL 未过，不应触发后台刷新"
        assert p.calls == 0

    asyncio.run(run())


class _FakeCheckinProvider(_FakeProvider):
    """支持签到的假通道：checkin 慢且失败，quota 正常。"""

    supports_checkin = True

    def __init__(self, pid="fake", *, checkin_delay=0.0):
        super().__init__(pid)
        self.checkin_delay = checkin_delay
        self.checkin_calls = 0

    def checkin_status(self):
        self.checkin_calls += 1
        if self.checkin_delay:
            time.sleep(self.checkin_delay)
        raise RuntimeError("checkin timeout")


def test_provider_entry_waits_for_checkin_refresh_too(monkeypatch):
    """拆分子请求必须把 checkin 的后台刷新也等掉，不能自己再同步打一次。

    回归对象（2026-11-24 review PR #333 时实测）：``provider_entry`` 原来只
    ``await`` 了 quota 的 inflight。fast=1 把 checkin 也 kick 到后台之后，前端
    一看到顶层 ``loading`` 就打子请求，那条路 ``fast_only=False``，checkin 分支
    落回 ``_cached`` 的同步重查——延迟没消失，只是从首屏挪到了子请求，上游
    还被打了两次。

    这条锁两个指标：子请求不再多打 checkin，且不等那个慢调用第二次。
    """
    monkeypatch.setattr(bm, "SNAPSHOT_TTL_S", 300.0, raising=False)
    monkeypatch.setattr(bm, "FAILURE_TTL_S", 30.0, raising=False)

    pid = "codebuddy"
    p = _FakeCheckinProvider(pid, checkin_delay=0.6)
    mgr = _manager({pid: p})
    mgr._providers = lambda: {pid: p}

    async def run():
        first = await mgr.snapshot(set(), fast_only=True)
        e1 = next(e for e in first["providers"] if e["id"] == pid)
        assert e1.get("loading") is True, "fast=1 首屏必须立刻返回"
        assert p.checkin_calls == 1, "此时后台刷新刚发出，应该只有 1 次"
        # 前端此刻就会打子请求；它要等后台那次完成，而不是自己再打一次
        await mgr.provider_entry(pid)
        return p.checkin_calls

    calls = asyncio.run(run())
    assert calls == 1, (
        f"checkin_status 被打了 {calls} 次——子请求没有等 inflight，自己又同步查了一遍"
    )
