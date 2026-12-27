// 请求日志表格的离线 Chrome 布局测量：在断点两侧检查列宽、省略、吸顶、
// 行高（紧凑）与"任何宽度都是同一张表，不再切成卡片列表"。
const fs = require('fs');
const path = require('path');
const { chromium } = require(process.env.BUDDY_PLAYWRIGHT_MODULE || 'playwright');

const staticDir = path.resolve(__dirname, '../src/buddy_proxy/web/static');
const readStatic = name => fs.readFileSync(path.join(staticDir, name), 'utf8');
const html = readStatic('index.html');
const css = readStatic('style.css');
const logSection = html.match(/<section class="page" id="page-log">[\s\S]*?<\/section>/)[0]
  .replace('class="page"', 'class="page active"');

const rows = [
  {
    ts: Math.floor(new Date('2026-12-21T16:01:00').getTime() / 1000),
    provider: 'traepat',
    account: 'sa_a8a64841aa4a3962',
    account_name: 'PAT #1（sa_a8a64841aa4a3962）',
    model: 'deepseek-v4.1-flash-1214-max',
    client: 'deepseek-harness/0.3.0-rc.5',
    status: 200,
    ttft_ms: 1800,
    duration_ms: 114000,
    prompt_tokens: 178040,
    completion_tokens: 20392,
    cached_tokens: 178040,
    prefix_reuse: 1,
    credit: 0.123456,
    credit_estimated: true,
    usage_trace: {
      request_id: 'trace-long-1',
      session_hash: 'sess-long-1',
      send_count: 3,
      send_reasons: ['stream', 'retry'],
      source: 'deepseek-harness',
      interrupted: false,
    },
  },
  {
    ts: Math.floor(new Date('2026-12-21T16:01:00').getTime() / 1000),
    provider: 'relay',
    model: 'ssd',
    client: 'ethan',
    status: 200,
    ttft_ms: 699,
    duration_ms: 3000,
    prompt_tokens: 113570,
    completion_tokens: 774,
    cached_tokens: 113570,
    prefix_reuse: 1,
  },
  {
    ts: Math.floor(new Date('2026-12-21T16:01:00').getTime() / 1000),
    provider: 'ark',
    account: 'acct-very-long-account-id-for-layout-contract',
    account_name: '非常长的通道账号名称用来测试省略号和换行表现-2026',
    model: 'some-extremely-long-model-name-that-should-not-break-layout-ultra-max-2026-1214',
    client: 'claude-code/2.1.123456789-beta',
    status: 200,
    ttft_ms: 12345,
    duration_ms: 289000,
    prompt_tokens: 999999,
    completion_tokens: 88888,
    cached_tokens: 123456,
    prefix_reuse: 0.48,
    credit: 12.34,
    reconciled: true,
  },
  {
    ts: Math.floor(new Date('2026-12-21T16:01:00').getTime() / 1000),
    provider: 'ark',
    model: 'credit-medium-model',
    client: 'credit-medium-client',
    status: 200,
    ttft_ms: 123,
    duration_ms: 456,
    prompt_tokens: 1000,
    completion_tokens: 200,
    cached_tokens: 0,
    prefix_reuse: 0,
    credit: 12345.67,
    credit_estimated: true,
  },
  {
    ts: Math.floor(new Date('2026-12-21T16:01:00').getTime() / 1000),
    provider: 'ark',
    model: 'credit-boundary-model',
    client: 'credit-boundary-client',
    status: 200,
    ttft_ms: 123,
    duration_ms: 456,
    prompt_tokens: 1000,
    completion_tokens: 200,
    cached_tokens: 0,
    prefix_reuse: 0,
    credit: 1234567.89,
    credit_estimated: true,
  },
];

const widths = [1198, 1101, 1100, 1000, 390, 375];

(async () => {
  const browser = await chromium.launch({
    executablePath: process.env.BUDDY_CHROME_PATH,
    headless: true,
  });
  try {
    const page = await browser.newPage({ viewport: { width: widths[0], height: 900 } });
    const errors = [];
    page.on('pageerror', error => errors.push(String(error)));

    await page.setContent(`<style>${css}</style><div class="wrap">${logSection}</div>`, {
      waitUntil: 'load',
    });
    await page.evaluate(fixtureRows => {
      window.RANGE = { start: '2026-12-21', end: '2026-12-21' };
      window.LOG_FILTERS = {
        provider: new Set(),
        model: new Set(),
        account: new Set(),
        client: new Set(),
      };
      window.LOG_ONLY_ERROR = false;
      window.currentTab = () => 'log';
      window.renderLogFilters = () => {};
      window.fetch = async url => {
        if (String(url).startsWith('/ui/api/logs')) {
          return Response.json({
            rows: fixtureRows,
            total: fixtureRows.length,
            page: 1,
            page_size: 20,
            pages: 1,
            clients: [],
            accounts: [],
          });
        }
        return Response.json({});
      };
    }, rows);

    for (const file of ['ui_format.js', 'ui_api.js', 'chart_log.js']) {
      await page.addScriptTag({ content: readStatic(file) });
    }
    await page.evaluate(() => renderRecent());
    await page.waitForSelector('#recent tr', { timeout: 5000 });
    await page.waitForTimeout(100);

    const results = [];
    for (const width of widths) {
      await page.setViewportSize({ width, height: 900 });
      await page.waitForTimeout(120);
      const metrics = await page.evaluate(() => {
        const card = document.querySelector('.log-table-card');
        const table = card.querySelector('table');
        const firstRow = table.querySelector('tbody tr');
        const modelCell = firstRow.querySelector('.log-model');
        const clientName = firstRow.querySelector('.client-name');
        const traceButton = firstRow.querySelector('.usage-trace-trigger');
        const statusTag = firstRow.querySelector('.log-status .tag');
        const thead = table.querySelector('thead');
        const th = thead.querySelector('th');
        const creditChecks = [...table.querySelectorAll('.log-credit')].map(td => {
          const value = td.querySelector('b');
          return {
            text: value ? value.textContent.replace(/\s+/g, ' ').trim() : '',
            title: value ? value.getAttribute('title') || '' : '',
            overflowX: td.scrollWidth - td.clientWidth,
          };
        });
        const mediumCredit = creditChecks.find(item => item.text.includes('12345.67'));
        const hugeCredit = creditChecks.find(item => item.text.includes('1234567.89'));
        const clientRect = clientName?.getBoundingClientRect();
        const traceRect = traceButton?.getBoundingClientRect();
        const textSelectors = ['.log-model', '.provider-name', '.acct-name', '.client-name'];
        const textOverflow = Math.max(0, ...[...table.querySelectorAll('tbody tr')].flatMap(tr =>
          textSelectors.map(selector => {
            const el = tr.querySelector(selector);
            return el ? el.scrollWidth - el.clientWidth : 0;
          }),
        ));
        const creditNoPaintOverlap = [...table.querySelectorAll('.log-credit')].every(td => {
          const statusCell = td.nextElementSibling;
          if (!statusCell) return true;
          const statusRect = statusCell.getBoundingClientRect();
          const y = statusRect.top + statusRect.height / 2;
          // 落在状态格左内边距；若积分文字未被裁切，命中测试会拿到积分 <b>。
          const hits = document.elementsFromPoint(statusRect.left + 2, y);
          return !hits.some(el => td === el || td.contains(el));
        });
        const rowHeights = [...table.querySelectorAll('tbody tr')]
          .map(tr => Math.round(tr.getBoundingClientRect().height));
        const rowHeight = Math.round(firstRow.getBoundingClientRect().height);
        const headerHeight = Math.round(thead.getBoundingClientRect().height);
        // 900px 视口里能完整看到多少条（扣掉表头高度，粗算）
        const visibleRowsAt900 = Math.floor((900 - headerHeight) / Math.max(1, rowHeight));
        const thOverflow = [...thead.querySelectorAll('th')]
          .some(node => {
            const cs = getComputedStyle(node);
            // 省略号裁剪是允许的（scrollWidth > clientWidth 正常），
            // 不裁剪才是回归：nowrap 文字把列撑宽 / 画进邻列。
            return node.scrollWidth > node.clientWidth + 1
              && !(cs.overflow === 'hidden' && cs.textOverflow === 'ellipsis');
          });

        return {
          viewport: window.innerWidth,
          docScrollX: document.documentElement.scrollWidth - window.innerWidth,
          cardWidth: Math.round(card.getBoundingClientRect().width),
          tableWidth: Math.round(table.getBoundingClientRect().width),
          tableScrollWidth: table.scrollWidth,
          tableClientWidth: table.clientWidth,
          tableLayout: getComputedStyle(table).tableLayout,
          theadDisplay: getComputedStyle(thead).display,
          thPosition: getComputedStyle(th).position,
          cardTextOverflow: textOverflow,
          creditNoPaintOverlap,
          mediumCreditOverflowX: mediumCredit?.overflowX ?? null,
          mediumCreditTitleComplete: mediumCredit?.title.includes('≈12345.67') ?? false,
          hugeCreditTitleComplete: hugeCredit?.title.includes('≈1234567.89') ?? false,
          tracePresent: Boolean(traceButton),
          traceSameLine: Boolean(clientRect && traceRect)
            && Math.abs(clientRect.top - traceRect.top) < 3,
          statusJustifySelf: getComputedStyle(statusTag).justifySelf,
          rowHeight,
          maxRowHeight: Math.max(...rowHeights),
          visibleRowsAt900,
          thOverflow,
        };
      });

      if (metrics.docScrollX > 1) {
        throw new Error(`width ${width} has document overflow: ${JSON.stringify(metrics)}`);
      }
      if (metrics.tableScrollWidth > metrics.tableClientWidth + 1) {
        throw new Error(`width ${width} table overflows: ${JSON.stringify(metrics)}`);
      }
      if (!metrics.creditNoPaintOverlap) {
        throw new Error(`width ${width} credit text paints into status cell: ${JSON.stringify(metrics)}`);
      }
      if (!metrics.mediumCreditTitleComplete || !metrics.hugeCreditTitleComplete) {
        throw new Error(`width ${width} credit title lacks full value: ${JSON.stringify(metrics)}`);
      }
      if (width > 1100 && metrics.mediumCreditOverflowX > 1) {
        throw new Error(`width ${width} common four-digit credit is clipped: ${JSON.stringify(metrics)}`);
      }
      // 任何宽度都是同一张紧凑表格：不会退回卡片
      if (metrics.tableLayout !== 'fixed') {
        throw new Error(`width ${width} should use fixed table layout`);
      }
      if (metrics.theadDisplay === 'none') {
        throw new Error(`width ${width} should show thead (not card mode)`);
      }
      if (metrics.thPosition !== 'sticky') {
        throw new Error(`width ${width} sticky header regression: ${metrics.thPosition}`);
      }
      if (metrics.tracePresent && !metrics.traceSameLine) {
        throw new Error(`width ${width} trace button leaves client line: ${JSON.stringify(metrics)}`);
      }
      if (width <= 1100) {
        // 窄屏是紧凑表格（原来卡片化时的目标）：行高收紧，一屏 18+ 行
        if (metrics.maxRowHeight > 50) {
          throw new Error(`width ${width} narrow row is too tall: ${JSON.stringify(metrics)}`);
        }
        if (metrics.visibleRowsAt900 < 18) {
          throw new Error(`width ${width} shows too few rows: ${JSON.stringify(metrics)}`);
        }
      } else {
        // 桌面宽度保持用户认可的「原来的表格」行高
        if (metrics.maxRowHeight > 60) {
          throw new Error(`width ${width} desktop row is too tall: ${JSON.stringify(metrics)}`);
        }
        if (metrics.visibleRowsAt900 < 15) {
          throw new Error(`width ${width} shows too few rows: ${JSON.stringify(metrics)}`);
        }
      }
      if (metrics.thOverflow) {
        throw new Error(`width ${width} header text overflows its column: ${JSON.stringify(metrics)}`);
      }
      results.push(metrics);
    }

    if (errors.length) throw new Error(`browser page errors: ${errors.join('\n')}`);
    console.log(JSON.stringify(results, null, 2));
  } finally {
    await browser.close();
  }
})().catch(error => {
  console.error(error);
  process.exit(1);
});
