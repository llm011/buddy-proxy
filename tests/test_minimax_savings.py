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
let presses = 0;
const button = text => ({role:()=> 'AXButton', description:()=> '按钮', name:()=>text, enabled:()=>true,
  actions:{byName:()=>({perform:()=>presses++})}});
let controls = [button('签到得 400')];
function Application() {return {processes:{whose:()=>()=>[{windows:[{entireContents:()=>controls}]}]}};}
function delay() {}
assert.equal(run(), 'panel');
controls.push(button('关闭签到'));
assert.equal(run(), 'unknown');
controls[0] = button('今日已签到');
assert.equal(run(), 'done');
assert.equal(presses, 1);
'''], check=True)
