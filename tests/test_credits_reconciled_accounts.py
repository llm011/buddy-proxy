"""总览积分图：对账后的真实扣减要进图，且能按账号展开。

两个用户实报（2026-12-08），同一个根因层、两处表现：

1. 「我刚把 raccoon 日志做了对账，它已经有积分消耗，但还是没有显示进度条信息」
   —— 对账结果只存在 ``metrics.jsonl.reconciliation.json`` 里，由
   ``reconciliation.apply`` 在**读日志**时合并。而总览图读的是
   ``snapshot()["model_daily"]``，来自内存 ``_daily`` 桶；桶在启动回灌
   （``_rebuild_mix_counts``）和实时 ``record()`` 时都只看原始行，从没走过
   覆盖层。于是对完账的 raccoon 依然 ``credit_sum=0``，被前端归进
   「0 / 未上报」。

2. 「之前展开去看不同账号的消耗，这功能怎么没了？」
   —— ``_daily`` 的键原来是 ``(date, provider, model)``，账号维度在聚合时就
   丢了，前端无论怎么展开都变不出来。现在键带 ``account``，由
   ``model_daily`` 透出，前端在「通道 → 模型」下面再列一层账号。
"""
from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import time

import pytest

from buddy_proxy.core import reconciliation
from buddy_proxy.core.metrics import MetricsCollector, _date_str

_STATIC = pathlib.Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"


def _write_log(path: pathlib.Path, rows: list[dict]) -> None:
    path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
        encoding="utf-8",
    )


def _row(ts: float, **extra) -> dict:
    """raccoon 同款：只有 token、没有 credit（上游不回传单次积分）。"""
    row = {
        "ts": ts, "provider": "raccoon", "model": "sn-kimi",
        "status": 200, "duration_ms": 800, "prompt_tokens": 100,
        "completion_tokens": 20, "cached_tokens": 0, "error": "",
        "credit": None, "credit_estimated": False,
        "account": "pu-account-a",
    }
    row.update(extra)
    return row


def _model_daily(m: MetricsCollector) -> list[dict]:
    return m.snapshot(days=30)["model_daily"]


# ---------------------------------------------------------------------------
# 1. 对账覆盖层要进 model_daily
# ---------------------------------------------------------------------------
def test_reconciled_credit_reaches_model_daily_after_restart(tmp_path):
    """对完账 → 重启（走 _rebuild_mix_counts 全量重建）→ 图上能看到实扣。

    这条正是用户看到的路径：对账是**查询之后**才落盘的，下一次读必须生效。
    """
    path = tmp_path / "metrics.jsonl"
    ts = time.time() - 60
    _write_log(path, [_row(ts), _row(ts + 1)])

    collector = MetricsCollector(path)
    before = {(b["provider"], b["model"]): b for b in _model_daily(collector)}
    assert before[("raccoon", "sn-kimi")]["credit_sum"] == 0  # 原始行没有 credit

    # 模拟用户对账：把这两行各认领一笔官方消耗
    rows = collector._read_all(path)
    reconciliation.save_matches(
        path, [(rows[0], 1.5, ts, "raccoon_usage", False),
               (rows[1], 2.25, ts + 1, "raccoon_usage", False)])

    restarted = MetricsCollector(path)
    after = {(b["provider"], b["model"]): b for b in _model_daily(restarted)}
    assert after[("raccoon", "sn-kimi")]["credit_sum"] == pytest.approx(3.75)
    assert after[("raccoon", "sn-kimi")]["credit_est_sum"] == 0


def test_reconciled_credit_appears_without_restart(tmp_path):
    """对账保存后必须立刻生效 —— 用户不会为了看图而重启。

    2026-12-08 的抱怨就是「对完账图里没反应」。如果只有启动时才重建桶，
    他在同一次会话里对完账回到总览，看到的还是旧值，会误以为对账失败、
    再对一遍（重复认领同一笔流水）。
    """
    path = tmp_path / "metrics.jsonl"
    ts = time.time() - 60
    _write_log(path, [_row(ts)])

    collector = MetricsCollector(path)          # 同一个实例，不重新 new
    rows = collector._read_all(path)
    reconciliation.save_matches(path, [(rows[0], 3.5, ts, "raccoon_usage", False)])

    # 还没刷新：桶里仍是 0（覆盖层只落了盘，内存没动）
    assert _model_daily(collector)[0]["credit_sum"] == 0

    collector.reload_reconciliation()
    after = {(b["provider"], b["model"]): b for b in _model_daily(collector)}
    assert after[("raccoon", "sn-kimi")]["credit_sum"] == pytest.approx(3.5)


def test_reload_is_idempotent(tmp_path):
    """重复刷新不能把积分累加成双倍（清空后重建，不是叠加）。"""
    path = tmp_path / "metrics.jsonl"
    ts = time.time() - 60
    _write_log(path, [_row(ts)])
    collector = MetricsCollector(path)
    rows = collector._read_all(path)
    reconciliation.save_matches(path, [(rows[0], 2.0, ts, "raccoon_usage", False)])

    collector.reload_reconciliation()
    collector.reload_reconciliation()
    collector.reload_reconciliation()
    after = {(b["provider"], b["model"]): b for b in _model_daily(collector)}
    assert after[("raccoon", "sn-kimi")]["credit_sum"] == pytest.approx(2.0)


def test_unreconciled_rows_stay_zero(tmp_path):
    """没被对账的行不能被顺手「补」出积分——覆盖层是逐行的严格匹配。"""
    path = tmp_path / "metrics.jsonl"
    ts = time.time() - 60
    _write_log(path, [_row(ts), _row(ts + 1)])
    rows = MetricsCollector(path)._read_all(path)
    reconciliation.save_matches(
        path, [(rows[0], 1.5, ts, "raccoon_usage", False)])

    after = {(b["provider"], b["model"]): b for b in _model_daily(MetricsCollector(path))}
    assert after[("raccoon", "sn-kimi")]["credit_sum"] == pytest.approx(1.5)


def test_overlay_id_matches_across_archive_boundary(tmp_path):
    """指纹序号必须在**整批**上算：跨归档文件也不会串行。

    若逐文件 identify，同名内容在第二个文件里会从 0 重新编号，覆盖层就会
    张冠李戴——把 A 行的积分记到 B 行头上。
    """
    path = tmp_path / "metrics.jsonl"
    ts = time.time() - 60
    archive = tmp_path / f"metrics.jsonl.{_date_str(ts)}"
    # 两条内容完全相同的行，分别落在归档和当前文件
    _write_log(archive, [_row(ts)])
    _write_log(path, [_row(ts)])

    # 只给归档那条对账；序号 0 属于归档、1 属于当前文件
    collected: list[dict] = []
    for p in (path, *sorted(path.parent.glob(path.name + ".*"))):
        collected.extend(MetricsCollector(path)._read_all(p))
    # 先按文件顺序（当前文件在前）识别一次，取第二行（归档那条）
    reconciliation.save_matches(
        path, [(collected[1], 7.0, ts, "raccoon_usage", False)])

    rows = {(b["provider"], b["model"]): b for b in _model_daily(MetricsCollector(path))}
    # 两行同内容同桶，合计应为 7.0 而不是 14.0（后者说明两条都命中了覆盖层）
    assert rows[("raccoon", "sn-kimi")]["credit_sum"] == pytest.approx(7.0)


def test_single_account_credit_unchanged_without_overlay(tmp_path):
    """没有任何覆盖层时，口径与改动前一致（实时 record 的积分照常进桶）。"""
    m = MetricsCollector(None)
    m.record("qoder", "a", credit=1.25)
    m.record("qoder", "a", credit=2.75, credit_estimated=True)
    rows = {(b["provider"], b["model"]): b for b in _model_daily(m)}
    assert rows[("qoder", "a")]["credit_sum"] == pytest.approx(1.25)
    assert rows[("qoder", "a")]["credit_est_sum"] == pytest.approx(2.75)


# ---------------------------------------------------------------------------
# 2. model_daily 带账号维度，且不影响耗时/Top10 的既有口径
# ---------------------------------------------------------------------------
def test_model_daily_splits_credit_by_account(tmp_path):
    """同一天同通道同模型的两个账号，积分要能分开看。"""
    m = MetricsCollector(None)
    m.record("raccoon", "sn-kimi", credit=1.0, account="acct-a")
    m.record("raccoon", "sn-kimi", credit=2.0, account="acct-b")
    m.record("raccoon", "sn-kimi", credit=3.0, account="acct-a")

    by_acct = {(b["provider"], b["model"], b["account"]): b for b in _model_daily(m)}
    assert by_acct[("raccoon", "sn-kimi", "acct-a")]["credit_sum"] == pytest.approx(4.0)
    assert by_acct[("raccoon", "sn-kimi", "acct-b")]["credit_sum"] == pytest.approx(2.0)


def test_account_split_does_not_fragment_models_table():
    """拆账号只影响积分明细：按模型的合并表仍是一行，请求数不丢。

    这是最容易退化的地方——桶键加了 account 后忘了在 snapshot 里合回
    (provider, model)，同一个模型会在 Top10 里出现多行、每行次数都变小。
    """
    m = MetricsCollector(None)
    m.record("raccoon", "sn-kimi", account="acct-a", duration_ms=100)
    m.record("raccoon", "sn-kimi", account="acct-b", duration_ms=300)
    m.record("raccoon", "sn-kimi", account="acct-a", duration_ms=200)

    snap = m.snapshot(days=30)
    models = [x for x in snap["models"] if x["model"] == "sn-kimi"]
    assert len(models) == 1, "按账号拆桶后必须在 snapshot 里合回模型级"
    assert models[0]["count"] == 3
    assert models[0]["avg_ms"] == 200
    # 按天序列的 total 同理
    day = next(d for d in snap["daily"] if d["total"])
    assert day["total"] == 3
    assert day["by_provider"]["raccoon"] == 3


def test_account_field_defaults_to_empty_string():
    """没有账号概念的通道（或老数据）落空串，前端据此显示「未标注账号」。"""
    m = MetricsCollector(None)
    m.record("qoder", "a", credit=1.0)
    row = next(b for b in _model_daily(m) if b["provider"] == "qoder")
    assert row["account"] == ""


# ---------------------------------------------------------------------------
# 3. 前端：展开通道后按账号列出消耗
# ---------------------------------------------------------------------------
pytestmark_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="需要 node 跑积分图 JS（CI 有，本机可选）"
)

_JSTUB = r"""
const listeners = new Map();
const elements = new Map();
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    innerHTML: '',
    addEventListener(type, fn) { listeners.set(id + ':' + type, fn); },
  });
  return elements.get(id);
}
globalThis.document = { getElementById: element };
let RANGE = {start: '2026-10-01', end: '2026-10-02', q: null};
function inRange(date) { return date >= RANGE.start && date <= RANGE.end; }
function rangeLabel() { return RANGE.start === RANGE.end ? '今天' : RANGE.start + ' → ' + RANGE.end; }
function pcolor(p) { return {raccoon: '#333333'}[p]; }
function esc(s) { return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;'); }
function fmtCredit(v) { return Number(v).toFixed(2); }
function fmtNum(v) { return String(v); }
let TOOLTIP = null;
function showChartTip(html) { TOOLTIP = html; }
function hideChartTip() { TOOLTIP = null; }
let STATS = {model_daily: [
  {date: '2026-10-01', provider: 'raccoon', model: 'sn-kimi',
   account: 'acct-a', credit_sum: 1.5, credit_est_sum: 0},
  {date: '2026-10-01', provider: 'raccoon', model: 'sn-kimi',
   account: 'acct-b', credit_sum: 2.5, credit_est_sum: 0},
  {date: '2026-10-01', provider: 'qoder', model: 'glm',
   account: '', credit_sum: 4, credit_est_sum: 0},
], credits_accounts: {'acct-a': '主号', 'acct-b': '备用号'}};
"""


def _run_chart(body: str) -> dict:
    script = _JSTUB + (_STATIC / "chart_credits.js").read_text(encoding="utf-8") + "\n" + body
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytestmark_node
def test_expanded_provider_lists_credit_per_account():
    """展开通道后要能看到每个账号花了多少（用显示名，不是裸 id）。"""
    data = _run_chart("""
renderCreditsBars();
console.log(JSON.stringify({html: element('chart-credits-providers').innerHTML}));
""")
    html = data["html"]
    assert 'data-credit-account="acct-a"' in html
    assert 'data-credit-account="acct-b"' in html
    assert "主号" in html and "备用号" in html
    # 账号级数值各自独立（表格里实扣/估算分列，"实扣"单位在表头）
    assert '<td class="num col-real">1.50</td>' in html
    assert '<td class="num col-real">2.50</td>' in html
    # 模型行仍是两账号合计
    assert '<td class="num col-real">4.00</td>' in html


@pytestmark_node
def test_account_without_name_falls_back_to_id():
    """账号名解析不到时显示 id，不能显示空白。"""
    data = _run_chart("""
STATS.credits_accounts = {};
renderCreditsBars();
console.log(JSON.stringify({html: element('chart-credits-providers').innerHTML}));
""")
    assert "acct-a" in data["html"] and "acct-b" in data["html"]


@pytestmark_node
def test_provider_total_is_not_double_counted_by_account_rows():
    """账号明细只是展开后的拆分，通道合计不能因此翻倍。"""
    data = _run_chart("""
renderCreditsBars();
console.log(JSON.stringify({bars: creditsByProvider()}));
""")
    bars = {b["provider"]: b for b in data["bars"]}
    assert bars["raccoon"]["real"] == pytest.approx(4.0)


@pytestmark_node
def test_accounts_sorted_by_combined_real_plus_estimate():
    """账号按「实扣 + 估算」降序——比较函数不能把 a 的估算写成加号。

    这行的比较函数曾经漏了一对括号，实际按 ``(b.real - a.real) + b.est + a.est``
    排序，估算值大的账号会被错误地提前。用一个 est 非 0 的用例锁住。
    """
    data = _run_chart("""
STATS = {model_daily: [
  {date: '2026-10-01', provider: 'raccoon', model: 'sn-kimi',
   account: 'acct-a', credit_sum: 1, credit_est_sum: 20},
  {date: '2026-10-01', provider: 'raccoon', model: 'sn-kimi',
   account: 'acct-b', credit_sum: 10, credit_est_sum: 0},
], credits_accounts: {}};
renderCreditsBars();
const html = element('chart-credits-providers').innerHTML;
console.log(JSON.stringify({order: ['acct-a', 'acct-b'].map(a => html.indexOf(a))}));
""")
    # acct-a 合计 21 > acct-b 合计 10，必须排在前面（indexOf 更小）
    assert data["order"][0] < data["order"][1]
