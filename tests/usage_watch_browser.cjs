const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require(process.env.BUDDY_PLAYWRIGHT_MODULE || 'playwright');
const read = file => fs.readFileSync(path.join(__dirname, '../src/buddy_proxy/web/static', file), 'utf8');
const html = read('index.html');
const log = html.match(/<section class="page" id="page-log">[\s\S]*?<\/section>/)[0];
assert.ok(html.includes('src="/ui/usage_watch.js"'));
const overlay = `<div class="overlay" id="overlay"><div class="modal">
  <button type="button" class="modal-x" aria-label="关闭" onclick="closeModal()">×</button>
  <h3 id="modal-title"></h3><div id="modal-body"></div><div class="modal-foot" id="modal-foot"></div>
</div></div>`;

(async () => {
  const browser = await chromium.launch({executablePath: process.env.BUDDY_CHROME_PATH});
  try {
    const page = await browser.newPage({viewport: {width: 375, height: 800}});
    page.setDefaultTimeout(4000);
    await page.setContent(`<style>${read('style.css')}</style><div class="wrap">${log.replace('class="page"', 'class="page active"')}</div>${overlay}`);
    const evil = `"><img src=x onerror="window.pwned=1">`;
    await page.evaluate(value => {
      const metrics = {requests: 2, dispatches: 3, sends: 4, unknown_sends: 1,
        prompt_tokens: 198, cached_tokens: 111, uncached_tokens: 87, completion_tokens: 26};
      const usage_trace = {request_id: value, session_hash: value, send_count: null,
        send_reasons: [value], source: value, interrupted: true};
      const row = {provider: 'test', model: 'm', status: 200,
        context_trace: [{provider: 'raccoon', model: 'm', reason: 'context_window_exceeded'}]};
      window.calls = [];
      window.fetch = async (url, opts) => {
        const data = opts && JSON.parse(opts.body);
        calls.push(data || url);
        if (url.startsWith('/ui/api/logs?')) return Response.json({rows: [row, {...row, client: 'claude-code'}, {...row, client: 'claude-code', usage_trace}, {...row, usage_trace}]});
        if (url.startsWith('/ui/api/trace-series?')) return Response.json({
          points: [
            {ts: 1797411600, ttft_ms: 120, duration_ms: 900},
            {ts: 1797411700, ttft_ms: null, duration_ms: 1500},
            {ts: 1797411800, ttft_ms: 80, duration_ms: 400},
          ], total: 3, drawn: 3, downsampled: false, ttft_count: 2, duration_count: 3});
        if (url === '/ui/api/usage-watch?hours=24') return Response.json({totals: metrics,
          sessions: [{...metrics, client: value, session_hash: value}], alerts: [{ts: 1, scope: value, message: value}]});
        if (url === '/ui/api/input-limits' && (!opts || opts.method === 'POST'))
          return Response.json({limits: data?.limit ? {[data.model]: data.limit} : {}});
        throw Error(url);
      };
      window.closeModal = () => {
        const el = document.getElementById('overlay');
        el.classList.remove('show', 'modal-no-dismiss');
        document.getElementById('modal-foot').innerHTML = '';
      };
      document.addEventListener('keydown', e => { if (e.key === 'Escape') closeModal(); });
      window.RANGE = {};
      window.LOG_FILTERS = {provider: [], model: [], account: [], client: []};
      window.LOG_ONLY_ERROR = false;
      window.currentTab = () => 'log';
      window.renderLogFilters = window.loadAll = () => {};
    }, evil);
    for (const file of ['ui_format.js', 'ui_api.js', 'usage_watch.js', 'chart_log.js'])
      await page.addScriptTag({content: read(file)});
    await page.evaluate(() => renderRecent());
    await page.waitForSelector('#uw-status:text("更新于")');
    assert.match(await page.textContent('#uw-totals'), /缓存命中 111.*未命中 87/);
    assert.deepEqual(await page.evaluate(() => {
      const weight = sel => getComputedStyle(document.querySelector(sel)).fontWeight;
      return [weight('.uw-title'), weight('#uw-totals b'), weight('#uw-count'),
        weight('.log-table-card thead th')];
    }), ['500', '500', '500', '500']);
    await page.click('#uw-count');
    await page.click('#uw-alert-count');
    assert.ok((await page.innerText('#uw-alerts')).includes(evil));
    assert.ok((await page.innerText('#uw-sessions')).includes(evil));
    assert.equal(await page.locator('.usage-trace').count(), 0);
    assert.equal(await page.locator('.context-trace').count(), 0, '通道列不再显示上下文详情');
    assert.ok(!(await page.innerText('#recent')).includes('上下文详情'));
    assert.equal(await page.innerText('.usage-trace-trigger'), '详情');
    const traceHtml = await page.evaluate(() => usageTraceHtml({
      usage_trace: {send_count: 1, interrupted: false},
    }));
    assert.ok(traceHtml.includes('onclick="openUsageTrace(this)"'));
    assert.ok(!traceHtml.trim().startsWith('(') && !traceHtml.trim().endsWith(')'),
      '详情入口不带括号');
    const tracePlacement = await page.evaluate(() => {
      const trigger = document.querySelector('.usage-trace-trigger');
      const td = trigger.closest('td');
      return {colIndex: [...td.parentElement.children].indexOf(td) + 1,
        text: td.innerText.replace(/\s+/g, ' ').trim()};
    });
    assert.equal(tracePlacement.colIndex, 4, '发送追踪详情入口应放在客户端列');
    assert.equal(tracePlacement.text, 'claude-code 详情');
    assert.ok((await page.evaluate(() => {
      const cell = [...document.querySelectorAll('#recent td')].find(td =>
        td.querySelector('.usage-trace-trigger') && !td.innerText.includes('claude-code'));
      return !!cell && cell.innerText.trim() === '详情';
    })), '无客户端值时只显示 详情，不要拼成 — 详情');
    assert.deepEqual(await page.evaluate(() => {
      const trigger = document.querySelector('.usage-trace-trigger');
      const snap = () => {
        const style = getComputedStyle(trigger);
        return {color: style.color, whiteSpace: style.whiteSpace};
      };
      const dark = snap();
      document.documentElement.setAttribute('data-theme', 'light');
      const light = snap();
      document.documentElement.removeAttribute('data-theme');
      return {color: dark.color, whiteSpace: dark.whiteSpace, lightColor: light.color};
    }), {color: 'rgb(96, 165, 250)', whiteSpace: 'nowrap', lightColor: 'rgb(37, 99, 235)'});
    // 375px 下日志表按设计切成卡片并隐藏 thead；贴边/吸顶几何要在桌面表格布局验证。
    await page.setViewportSize({width: 1280, height: 900});
    const flushLayout = await page.evaluate(() => {
      const card = document.querySelector('.log-table-card').getBoundingClientRect();
      const table = document.querySelector('.log-table-card table').getBoundingClientRect();
      const th = document.querySelector('.log-table-card thead th').getBoundingClientRect();
      return {cardLeft: card.left, cardTop: card.top, cardRight: card.right,
        tableLeft: table.left, tableTop: table.top, tableRight: table.right,
        thLeft: th.left, thTop: th.top};
    });
    assert.ok(Math.abs(flushLayout.tableLeft - flushLayout.cardLeft - 1) <= 1 &&
      Math.abs(flushLayout.thTop - flushLayout.cardTop - 1) <= 1 &&
      Math.abs(flushLayout.tableLeft - flushLayout.thLeft) <= 0.5,
      '日志表格应贴满卡片，表头四周不能留白边');
    await page.click('.usage-trace-trigger');
    assert.equal(await page.locator('#overlay.show').count(), 1, '点击详情应打开弹窗');
    assert.equal(await page.textContent('#modal-title'), '发送追踪详情');
    const detailText = await page.evaluate(() => document.getElementById('modal-body').textContent);
    const detailVisible = (await page.innerText('#modal-body')).replace(/\s+/g, ' ');
    assert.ok(detailText.includes(evil) && detailText.includes('未知'));
    assert.ok(/发送次数\s*未知/.test(detailVisible), '发送次数为 null 时显示 未知');
    for (const label of ['时间', '渠道/模型', '账号', '结果', '发送次数', '同渠道兜底', '顺序兜底'])
      assert.ok(detailVisible.includes(label), `新弹窗应展示 ${label}`);
    assert.ok(detailVisible.includes('未换道 · 候选被拦截'), '单候选带 reason 不应误报跨档兜底');
    assert.ok(detailVisible.includes('上下文超窗'));
    assert.ok(detailVisible.includes('时间按浏览器时区显示'));
    assert.ok(!detailText.includes('网关尝试发送次数'), '旧免责长句应移除');
    assert.ok(!detailText.includes('不代表上游确认收到或扣费'), '旧免责长句应移除');
    // 中断状态也并进「发送」行：换一条带 send_count 的 trace 再点一次。
    const interrupted = await page.evaluate(() => {
      const row = {ts: 1797411734, provider: 'p', model: 'm', status: 200,
        usage_trace: {request_id: 'r', session_hash: 's', send_count: 2,
          send_reasons: [], interrupted: true}};
      USAGE_TRACES.set('interrupted', row);
      const btn = document.createElement('button');
      btn.dataset.traceKey = 'interrupted';
      openUsageTrace(btn);
      return document.getElementById('modal-body').innerText.replace(/\s+/g, ' ');
    });
    assert.ok(interrupted.includes('发送次数 2 次（中途中断）'), interrupted);
    // 摘要字段仍是两列 .kv 网格；所有标签必须在同一左列，不能因新增字段挤错。
    const layout = await page.evaluate(() => {
      const row = {ts: 1797411734, provider: 'p', model: 'm', account: '', status: 200,
        usage_trace: {request_id: 'r', session_hash: '', send_count: 1,
          send_reasons: [], interrupted: false}, context_trace: []};
      USAGE_TRACES.set('summary-layout', row);
      const btn = document.createElement('button');
      btn.dataset.traceKey = 'summary-layout';
      openUsageTrace(btn);
      const body = document.getElementById('modal-body');
      const detail = body.querySelector('.usage-trace-detail');
      const labels = [...detail.querySelectorAll(':scope > .k')];
      const lefts = nodes => nodes.map(n => Math.round(n.getBoundingClientRect().left));
      return {
        labelLefts: lefts(labels),
        labelLeft: Math.round(labels[0].getBoundingClientRect().left),
        labels: labels.map(n => n.innerText.trim()),
      };
    });
    assert.deepEqual(layout.labels, ['时间', '渠道/模型', '账号', '结果',
      '发送次数', '同渠道兜底', '顺序兜底']);
    assert.ok(layout.labelLefts.every(x => x === layout.labelLefts[0]),
      `标签应全部左对齐在同一列: ${layout.labelLefts}`);

    const fallbackDetail = await page.evaluate(() => {
      const row = {
        ts: 1797411734, provider: 'traepat', model: 'deepseek-x', account: 'a', status: 200,
        usage_trace: {send_count: 3, interrupted: false,
          send_reasons: ['initial', 'retry', 'account_switch'],
          attempts: [
            {ts_ms: 1797411734000, account: 'a', reason: 'initial'},
            {ts_ms: 1797411735000, account: 'a', reason: 'retry'},
            {ts_ms: 1797411736000, account: 'b', reason: 'account_switch'},
          ]},
        context_trace: [
          {provider: 'glm', model: 'm', reason: 'http_429'},
          {provider: 'traepat', model: 'deepseek-x'},
        ],
      };
      USAGE_TRACES.set('fallback', row);
      const btn = document.createElement('button');
      btn.dataset.traceKey = 'fallback';
      openUsageTrace(btn);
      return document.getElementById('modal-body').innerText.replace(/\s+/g, ' ');
    });
    assert.ok(fallbackDetail.includes('同渠道兜底 是 · 换号 1 次'), fallbackDetail);
    assert.ok(fallbackDetail.includes('顺序兜底 是 · 2 个候选'), fallbackDetail);
    assert.ok(fallbackDetail.includes('HTTP 429'), fallbackDetail);
    assert.ok(fallbackDetail.includes('同渠道发送时间线'), fallbackDetail);
    await page.evaluate(() => document.getElementById('overlay').classList.remove('show'));
    await page.keyboard.press('Escape');
    assert.equal(await page.locator('#overlay.show').count(), 0);
    await page.click('.usage-trace-trigger');
    await page.keyboard.press('Escape');
    assert.equal(await page.locator('#overlay.show').count(), 0);
    await page.waitForFunction(() => document.activeElement === document.querySelector('.usage-trace-trigger'));
    await page.focus('.usage-trace-trigger');
    await page.keyboard.press('Enter');
    assert.equal(await page.locator('#overlay.show').count(), 1);
    await page.keyboard.press('Escape');
    await page.focus('.usage-trace-trigger');
    await page.keyboard.press(' ');
    assert.equal(await page.locator('#overlay.show').count(), 1);
    await page.click('.modal-x');
    assert.equal(await page.locator('#overlay.show').count(), 0);
    await page.click('.usage-trace-trigger');
    await page.evaluate(() => { RECENT_QS = null; return renderRecent(); });
    await page.keyboard.press('Escape');
    assert.equal(await page.locator('#overlay.show').count(), 0);
    assert.equal(await page.evaluate(() => !!document.activeElement?.isConnected), true);
    assert.equal(await page.locator('.usage-trace').count(), 0);
    assert.equal(await page.locator('.usage-trace-trigger').count(), 2);
    // 趋势弹窗：三个 Tag 各带一个叉，点掉一个后两个图表一起按新条件重拉。
    const curveInfo = await page.evaluate(async () => {
      const start = calls.length;
      const row = {ts: 1797411734, provider: 'test', model: 'm', client: 'claude-code',
        status: 200, usage_trace: {send_count: 1, interrupted: false}, context_trace: []};
      USAGE_TRACES.set('curves', row);
      const btn = document.createElement('button');
      btn.dataset.traceKey = 'curves';
      openUsageTrace(btn);
      const wait = ms => new Promise(r => setTimeout(r, ms));
      await wait(60);
      const body = document.getElementById('modal-body');
      const tags = [...body.querySelectorAll('.trace-filter-tag')].map(t => t.innerText.replace(/\s+/g, ' ').trim());
      const charts = body.querySelectorAll('.trace-chart svg').length;
      const paths = [...body.querySelectorAll('.trace-chart svg path')].map(p => p.getAttribute('d'));
      body.querySelector('[data-trace-filter="client"]').click();
      await wait(60);
      return {tags, charts, paths,
        tagsAfter: [...body.querySelectorAll('.trace-filter-tag')].map(t => t.dataset.traceFilter),
        chartsAfter: body.querySelectorAll('.trace-chart svg').length,
        calls: calls.slice(start)};
    });
    assert.equal(curveInfo.tags.length, 3, '初始应有通道/模型/客户端三个 Tag');
    assert.ok(curveInfo.tags.every(t => t.includes('×')), '每个 Tag 都应带一个叉');
    assert.equal(curveInfo.charts, 2, 'TTFT 与总耗时两张图');
    assert.equal(curveInfo.chartsAfter, 2, '点掉 Tag 后两张图仍在');
    assert.deepEqual(curveInfo.tagsAfter, ['provider', 'model'], '点叉应去掉客户端 Tag');
    const traceCalls = curveInfo.calls.filter(x => x.startsWith('/ui/api/trace-series?'));
    assert.equal(traceCalls.length, 2, '去掉 Tag 应重新拉一次趋势');
    assert.ok(traceCalls[0].includes('client=claude-code'));
    assert.ok(!traceCalls[1].includes('client='), '去掉后不再带客户端筛选');
    assert.ok(traceCalls[1].includes('provider=test') && traceCalls[1].includes('model=m'));
    assert.ok(curveInfo.paths.every(d => (d.match(/[ML]/g) || []).length >= 2),
      'TTFT 缺失处应断开而不是连成一条线');
    assert.deepEqual(await page.evaluate(() => calls.filter(x =>
      !x.includes('/logs?') && !x.includes('/trace-series?'))), ['/ui/api/usage-watch?hours=24']);
    await page.evaluate(() => closeModal());
    await page.click('#uw-config summary');
    await page.waitForSelector('#uw-limits:text("未配置")');
    await page.fill('[name=model]', evil);
    await page.fill('[name=limit]', '3.5');
    await page.click('#uw-form button');
    await page.fill('[name=limit]', '300');
    await page.click('#uw-form button');
    await page.click('#uw-limits button:text("编辑")');
    assert.equal(await page.inputValue('[name=model]'), evil);
    assert.equal(await page.inputValue('[name=limit]'), '300');
    assert.equal(await page.locator('#usage-watch').evaluate(el => el.scrollWidth - el.clientWidth), 0);
    await page.click('#uw-limits button:text("删除")');
    await page.waitForSelector('#uw-limits:text("未配置")');
    assert.deepEqual(await page.evaluate(() => calls.filter(x => typeof x === 'object')),
      [{model: evil, limit: 300}, {model: evil, limit: 0}]);
    assert.equal(await page.locator('img').count(), 0);
    assert.equal(await page.evaluate(() => window.pwned), undefined);
    await page.evaluate(async () => { const now = Date.now(); Date.now = () => now + 61000; await refreshUsageWatch(); });
    assert.equal(await page.evaluate(() => calls.filter(x => x === '/ui/api/usage-watch?hours=24').length), 2);
    console.log('usage watch browser OK');
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exitCode = 1; });
