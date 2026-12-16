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
    assert rows[0]['usage_trace'] == trace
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


def test_trace_detail_session_hint_is_not_a_grid_item():
    """「会话」缺失提示必须留在会话值单元格里，不能当 .kv 的独立 grid 项。

    .kv 是两列网格；旧实现把提示直接塞在 <span>会话</span><span>值</span> 后面，
    它自动落到下一行第一列，把「发送 / 发送原因」的标签和值整体挤错列。
    """
    js = (STATIC / 'chart_log.js').read_text(encoding='utf-8')
    css = (STATIC / 'style.css').read_text(encoding='utf-8')
    assert '<span class="k">会话</span><div class="usage-trace-session">' in js
    assert '<span class="muted usage-trace-hint">' in js
    assert 'style="font-size:12px">本次请求未带会话标识' not in js
    assert '.usage-trace-session {' in css and '.usage-trace-hint {' in css
