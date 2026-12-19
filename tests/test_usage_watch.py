import json
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from buddy_proxy.core.metrics import MetricsCollector, _date_str
from buddy_proxy.core.usage_watch import aggregate
from buddy_proxy.web.ui import queries

STATIC = __import__('pathlib').Path(__file__).resolve().parents[1] / 'src' / 'buddy_proxy' / 'web' / 'static'


def test_usage_trace_whitelist_and_dispatches(tmp_path):
    path = tmp_path / 'metrics.jsonl'
    metrics = MetricsCollector(path)
    trace = dict(request_id='r1', session_hash='s1', send_count=2, send_reasons=['retry'],
                 source='http', interrupted=True)
    metrics.record('a', 'm', client='cli', prompt_tokens=10, cached_tokens=14,
                   status=503, usage_trace={**trace, 'raw': object(), 'session_id': 'secret'})
    metrics.record('b', 'm', client='cli', prompt_tokens=30, cached_tokens=4,
                   completion_tokens=3, usage_trace=trace)
    metrics.record('b', 'm', prompt_tokens=5, usage_trace=dict(
        source='Bearer secret', send_count=True, send_reasons=[{}, 'secret value']))
    metrics.record('a', 'm')
    metrics.record_context_rejection(model='m', protocol='p', context_trace=[])
    data = path.read_text()
    assert 'secret' not in data
    rows = list(map(json.loads, data.splitlines()))
    assert rows[0]['usage_trace'] == {**trace, 'attempts': []}
    assert rows[2]['usage_trace']['send_reasons'] == []
    assert 'usage_trace' not in rows[3]
    result = metrics.usage_watch()
    session, unknown = result['sessions']
    assert session == dict(session_hash='s1', client='cli', requests=1, dispatches=2,
                           sends=4, unknown_sends=0, prompt_tokens=40, cached_tokens=14,
                           uncached_tokens=26, completion_tokens=3)
    assert not unknown['session_hash'] and unknown['unknown_sends'] == 2
    assert result['totals']['dispatches'] == 4 and result['totals']['requests'] == 3
    assert len(result['alerts']) == 1 and '额外发送 3 次' in result['alerts'][0]['message']


def test_sliding_alerts_and_unidentified():
    rows = [dict(ts=59 + i, provider='a', prompt_tokens=250_000,
                 usage_trace=dict(session_hash='s', request_id=str(i))) for i in range(20)]
    rows.insert(1, rows[0].copy())
    result = aggregate(rows)
    alerts = result['alerts']
    assert sum(a['scope'] == 'request' for a in alerts) == 21
    assert [(a['ts'], a['scope']) for a in alerts if a['scope'] != 'request'] == [
        (78, 'session'), (77, 'session'), (69, 'provider')]
    for row in rows:
        row.pop('usage_trace')
    assert not any(a['scope'] == 'session' for a in aggregate(rows)['alerts'])
    rows = [dict(ts=3599 + i * 60, provider='a', prompt_tokens=1_000_000) for i in range(30)]
    assert [a['scope'] for a in aggregate(rows)['alerts']].count('provider') == 1
    rows[-1]['ts'] = 7199
    assert not any(a['scope'] == 'provider' for a in aggregate(rows)['alerts'])


def test_usage_watch_archive_and_limits(tmp_path):
    path = tmp_path / 'metrics.jsonl'
    metrics = MetricsCollector(path)
    ts = time.time() - 86400
    archive = tmp_path / f'metrics.jsonl.{_date_str(ts)}'
    archive.write_text(''.join(json.dumps(dict(ts=ts, prompt_tokens=200_000 + i,
                       usage_trace=dict(session_hash=str(i)))) + '\n' for i in range(105)))
    assert not metrics.usage_watch(23)['sessions']
    result = metrics.usage_watch(25)
    assert len(result['sessions']) == len(result['alerts']) == 100
    assert result['sessions'][0]['session_hash'] == '104'
    assert result['totals']['requests'] == 105


@pytest.mark.anyio
@pytest.mark.parametrize('anyio_backend', ['asyncio'])
async def test_usage_watch_local_and_offloaded(monkeypatch):
    calls = []
    main = threading.get_ident()

    def query(hours):
        calls.append((hours, threading.get_ident() != main))
        return aggregate(())

    monkeypatch.delenv('BUDDY_PROXY_ADMIN_OPEN', raising=False)
    monkeypatch.setattr(queries, 'get_state', lambda: SimpleNamespace(metrics=SimpleNamespace(usage_watch=query)))
    for host, status in [('192.0.2.2', 403), ('127.0.0.1', 200)]:
        transport = httpx.ASGITransport(app=queries.app, client=(host, 9000))
        async with httpx.AsyncClient(transport=transport, base_url='http://localhost') as client:
            response = await client.get('/ui/api/usage-watch')
            assert response.status_code == status
            if status == 200:
                assert response.json() == aggregate(())
                assert (await client.get('/ui/api/usage-watch?hours=0')).status_code == 422
    assert calls == [(24, True)]


def test_safe_trace_attempts_keep_only_safe_timeline_fields():
    from buddy_proxy.core.usage_watch import safe_trace

    safe = safe_trace({
        'send_count': 2,
        'attempts': [
            {'ts_ms': 1_797_411_734_570, 'account': 'u@example.com',
             'reason': 'account_switch'},
            {'ts_ms': 'bad', 'account': 'bad\naccount', 'reason': 'not a reason'},
            {'ts_ms': 123, 'account': 'ok', 'reason': 'retry', 'extra': 'secret'},
        ],
    })

    assert safe['attempts'] == [
        {'ts_ms': 1_797_411_734_570, 'account': 'u@example.com',
         'reason': 'account_switch'},
        {'ts_ms': 123, 'account': 'ok', 'reason': 'retry'},
    ]


def test_trace_detail_shows_actionable_failover_and_cache_tooltip():
    """弹窗要直接回答时间、跨顺序兜底、同渠道换号；缓存百分比 hover 给具体 token。"""
    js = (STATIC / 'chart_log.js').read_text(encoding='utf-8')
    css = (STATIC / 'style.css').read_text(encoding='utf-8')
    assert 'fmtTimeSec(row.ts)' in js
    assert '同渠道兜底' in js and '顺序兜底' in js
    assert 'const orderFallback = orderSteps.length > 1;' in js
    assert '未换道 · 候选被拦截' in js
    assert '同渠道发送时间线' in js and '模型顺序 / 跨渠道候选' in js
    assert 'traceReasonText' in js and '同渠道换号' in js
    assert 'cacheTitle' in js and '缓存命中 ${fmtNum(cachedNum)} tokens' in js
    assert 'Math.min(100, cacheShareRaw)' in js
    assert '时间按浏览器时区显示' in js
    # 缓存徽标走全局即时 tooltip（data-tip），不再用原生 title（要悬停 ~1 秒）。
    assert 'data-tip="${esc(cacheTitle)}"' in js
    assert 'title="${esc(cacheTitle)}"' not in js
    # hover 文案收敛成一行数字：命中量 / 占输入 / 复用率，不再铺解释长句。
    assert '占输入 ${cacheShare}%' in js
    assert '100% = 上一轮内容完整命中' not in js
    assert '.trace-timeline {' in css and '.trace-step {' in css
    # 技术 ID 收进折叠区，不再占据弹窗主视野。
    assert '<details class="trace-tech">' in js
    assert '网关尝试发送次数，不代表上游确认收到或扣费' not in js
