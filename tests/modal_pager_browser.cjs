const fs = require('fs');
const path = require('path');
const {chromium} = require(process.env.BUDDY_PLAYWRIGHT_MODULE);

const staticDir = path.resolve(__dirname, '../src/buddy_proxy/web/static');
const css = fs.readFileSync(path.join(staticDir, 'style.css'), 'utf8');
const helper = fs.readFileSync(path.join(staticDir, 'usage_log_pager.js'), 'utf8');

(async () => {
  const browser = await chromium.launch({executablePath: process.env.BUDDY_CHROME_PATH, headless: true});
  try {
    const results = [];
    for (const width of [620, 375]) {
      const page = await browser.newPage({viewport: {width, height: 800}});
      await page.setContent(`<style>${css}</style><div class="overlay show"><div class="modal"><div id="modal-foot" class="modal-foot"></div></div></div>`);
      await page.addScriptTag({content: helper});
      const metrics = await page.evaluate(() => {
        const foot = document.getElementById('modal-foot');
        renderUsageLogPager(foot, {
          page: 388, pages: 388, prevDisabled: false, nextDisabled: true,
          prevAction: () => 'go(387)', nextAction: () => 'go(389)',
          onPage: n => `go(${n})`, summary: '共 11629 条 · 第 388/388 页',
          // 刷新按钮得传，否则 refresh 查询为空，下面的占用检查会崩
          onRefresh: () => 'refetch()',
        });
        const modal = document.querySelector('.modal');
        const buttons = [...foot.querySelectorAll('button')];
        const summary = foot.querySelector('.log-pager-summary').getBoundingClientRect();
        const nav = foot.querySelector('.log-pager-nav').getBoundingClientRect();
        const refresh = foot.querySelector('.log-pager-refresh').getBoundingClientRect();
        return {
          viewport: innerWidth,
          modalContentWidth: modal.clientWidth - 44,
          footScrollWidth: foot.scrollWidth,
          footClientWidth: foot.clientWidth,
          buttonHeights: buttons.map(b => Math.round(b.getBoundingClientRect().height)),
          buttonWidths: buttons.map(b => Math.round(b.getBoundingClientRect().width)),
          // 摘要和页码必须同一行且不互相压住；刷新按钮在尾部，同理。
          overlap: !(summary.right <= nav.left || summary.bottom <= nav.top) ||
                   !(nav.right <= refresh.left || nav.bottom <= refresh.top),
        };
      });
      results.push(metrics);
      if (metrics.footScrollWidth > metrics.footClientWidth) throw new Error(`overflow: ${JSON.stringify(metrics)}`);
      if (Math.min(...metrics.buttonHeights) < 30) throw new Error(`small click target: ${JSON.stringify(metrics)}`);
      if (metrics.overlap) throw new Error(`overlap: ${JSON.stringify(metrics)}`);
      await page.close();
    }
    console.log(JSON.stringify(results));
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e); process.exit(1); });
