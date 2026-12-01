"""额度页首屏分通道渐进加载的并发调度。"""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess

import pytest

STATIC = pathlib.Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"
APP_JS = STATIC / "app.js"
PREFIX = re.compile(r"\A.*?(?=\nconst LOADERS)", re.S)

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="需要 node")


def _run_js(body: str) -> dict:
    text = APP_JS.read_text(encoding="utf-8")
    m = PREFIX.search(text)
    assert m, "找不到 provider 加载调度切片"
    script = m.group(0) + r"""
// 可控时钟：队列里的任务如果已经开始计时，这里会立刻看见 timerMs 增长。
globalThis.__timerMs = [];
globalThis.setTimeout = (fn, ms) => { globalThis.__timerMs.push(ms); return globalThis.__timerMs.length; };
globalThis.clearTimeout = () => {};
globalThis.BENEFITS = {providers: []};
globalThis.renderBenefits = () => {};
(async () => {
""" + body + """
})().catch(e => { console.error(e); process.exit(1); });
"""
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_cold_provider_fetches_are_bounded_and_eventually_finish():
    """20 个冷通道不能全部抢连接；完成一批就补下一批，最后全部回填。

    原实现一发就建 AbortController + 38s 定时器。浏览器同源连接打满后，排队请求
    仍会被计时，可能尚未真正发出就 abort，卡片只剩 load_error、quota.supported=false。
    """
    out = _run_js(r"""
const ids = Array.from({length: 20}, (_, i) => `p${i}`);
BENEFITS = {providers: ids.map(id => ({id, loading: true, quota: {supported: false}}))};
let active = 0, maxActive = 0, calls = 0;
const pending = [];
globalThis.fetch = (url) => {
  calls++; active++; maxActive = Math.max(maxActive, active);
  return new Promise(resolve => pending.push({url, resolve: (entry) => { active--; resolve({ok: true, json: async () => entry}); }}));
};
for (const id of ids) fetchProviderBenefits(id);
const initialCalls = calls;
const initialTimers = __timerMs.length;
// 一轮一轮完成，验证下一批会被泵出，而不是永久排队。
(async () => {
  while (calls < ids.length || pending.length || active > 0) {
    const batch = pending.splice(0);
    for (const job of batch) {
      const id = job.url.split('/').pop();
      job.resolve({id, quota: {supported: true, items: []}, checkin: {supported: false}});
    }
    await new Promise(resolve => setImmediate(resolve));
  }
  await new Promise(resolve => setImmediate(resolve));
  console.log(JSON.stringify({
    initialCalls, initialTimers, calls, maxActive,
    rendered: BENEFITS.providers.filter(p => p.quota.supported).length,
    queue: PROVIDER_BENEFITS_QUEUE.length,
    timerCount: __timerMs.length,
  }));
})();
""")
    assert out["initialCalls"] == 4, out
    assert out["initialTimers"] == 4, out
    assert out["calls"] == 20, out
    assert out["maxActive"] == 4, out
    assert out["rendered"] == 20, out
    assert out["queue"] == 0, out
    assert out["timerCount"] == 20, out
