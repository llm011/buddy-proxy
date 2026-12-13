import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from buddy_proxy.providers import minimax_checkin as checkin


def test_claim_requires_confirmation(tmp_path, monkeypatch):
    monkeypatch.setattr(checkin, 'state_file', lambda name: tmp_path / name)
    assert not checkin.enabled()
    monkeypatch.setattr(checkin, 'enabled', lambda: True)
    run = Mock(return_value=subprocess.CompletedProcess([], 0, 'unknown'))
    monkeypatch.setattr(subprocess, 'run', run)
    with pytest.raises(RuntimeError, match='未确认'):
        checkin.claim()
    assert not checkin.status()['checked_in']
    run.return_value.stdout = 'done\n'
    assert checkin.claim()['checked_in']
    assert not checkin.claim()['claimable']
    assert run.call_count == 2


@pytest.mark.skipif(not shutil.which('node'), reason='requires Node')
def test_off_peak_and_button_guards():
    js = Path('src/buddy_proxy/web/static/benefits_quota.js').read_text()
    offer = js[js.index('function minimaxOffer'):js.index('function quotaItemsHtml')]
    subprocess.run(['node', '-e', offer + checkin._SCRIPT + '''
const assert = require('node:assert/strict');
for (const [time, expected] of [['14:59',false],['15:00',true],['00:59',true],['01:00',false]]) {
  assert.equal(minimaxOffer(Date.parse(`2026-12-13T${time}:00Z`)).includes('当前闲时'), expected);
}
let presses = [];
const button = (text, role='AXButton') => ({e:text, role, labels:[text]});
const close = button('关闭签到'), claim = button('签到得 400'), done = button('今日已签到');
let controls = [claim];
function delay() {}
const check = () => claimPanel(() => controls, (e,k) => k==='Enabled' ? true : e,
    () => ['站内信'], () => 'AXGroup', e => { presses.push(e); return true; });
assert.equal(claimPanel(() => null), 'busy');
assert.equal(check(), 'panel');
controls = [close, claim, claim];
assert.equal(check(), 'unknown');
assert.deepEqual(presses, []);
controls = [close, claim];
assert.equal(check(), 'unknown');
assert.deepEqual(presses, ['签到得 400']);
controls = [close, done];
assert.equal(check(), 'done');
presses = [];
const steps = [[button('用量: 剩余')], [button('每日签到','AXMenuItem')], [close,claim], [close,done]];
assert.equal(claimPanel(() => steps[presses.length], (e,k) => k==='Enabled' ? true : e,
    () => ['站内信'], () => 'AXGroup', e => { presses.push(e); return true; }), 'done');
assert.deepEqual(presses, ['AXGroup','每日签到','签到得 400']);
'''], check=True)


def test_only_code_schedules_desktop_checkin(monkeypatch):
    from buddy_proxy.providers.minimax import MiniMaxProvider
    from buddy_proxy.providers.minimax_code import MiniMaxCodeProvider

    code = MiniMaxCodeProvider()
    monkeypatch.setattr(checkin, 'enabled', lambda: False)
    assert not code.supports_checkin and code.checkin_status() is None
    monkeypatch.setattr(checkin, 'enabled', lambda: True)
    assert code.supports_checkin and not getattr(MiniMaxProvider(), "supports_checkin", False)
    monkeypatch.setattr(checkin, 'claim', lambda: {'checked_in': True})
    assert code.checkin_claim()['checked_in']
