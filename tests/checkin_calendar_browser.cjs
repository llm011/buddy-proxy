const fs = require('fs');
const path = require('path');
const {chromium} = require(process.env.BUDDY_PLAYWRIGHT_MODULE);

const staticDir = path.resolve(__dirname, '../src/buddy_proxy/web/static');
const css = fs.readFileSync(path.join(staticDir, 'style.css'), 'utf8');
const html = fs.readFileSync(path.join(staticDir, 'index.html'), 'utf8');
const js = fs.readFileSync(path.join(staticDir, 'benefits.js'), 'utf8');
const section = html.match(/<section class="page" id="page-checkin">[\s\S]*?<\/section>/)[0]
  .replace('class="page"', 'class="page active"');
const snapshot = {
  providers: [
    {id: 'codebuddy', name: 'CodeBuddy', checkin: {supported: true, checked_in: true,
      daily_credit: 1000, accounts: [{checked_in: true, daily_credit: 100},
                                    {checked_in: true, daily_credit: 200}]}},
    {id: 'dumate', name: 'DuMate', checkin: {supported: true, query_failed: true,
      message: '未登录，查询失败'}},
  ],
  calendar: [{date: '2026-12-05', providers: ['codebuddy'],
              credits: {codebuddy: 500}, status_credits: {codebuddy: 300}}],
};

(async () => {
  const browser = await chromium.launch({executablePath: process.env.BUDDY_CHROME_PATH, headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 1180, height: 900}});
    await page.setContent(`<style>${css}</style><div class="wrap">${section}</div>`);
    await page.addScriptTag({content: `
      const BENEFITS = ${JSON.stringify(snapshot)};
      function esc(s) { return String(s); }
      function fmtCredit(n) { return n == null ? null : String(n); }
      function pcolor() { return '#fff'; }
      function nextTimeHtml() { return ''; }
      function acctRenameButton() { return ''; }
      function syncNextTimeAuto() {}
      function refreshCheckinBadge() {}
      ${js}
    `});
    const metrics = await page.evaluate(() => {
      window.eval('renderCheckin()');
      const card = document.querySelector('.ck-card.ck-unknown');
      const btn = card.querySelector('.ck-unknown-toggle');
      const before = card.querySelector('.ck-unknown-details').hidden;
      btn.click();
      const after = card.querySelector('.ck-unknown-details').hidden;
      return {
        first: document.querySelector('#page-checkin').firstElementChild.className,
        before, after, aria: btn.getAttribute('aria-expanded'),
        detail: document.querySelector('#cal-detail').textContent,
      };
    });
    if (metrics.first !== 'ck-cal-card' || !metrics.before || metrics.after || metrics.aria !== 'true') {
      throw new Error(JSON.stringify(metrics));
    }
    if (!metrics.detail.includes('+300') || metrics.detail.includes('+500')) {
      throw new Error(`wrong status credit: ${metrics.detail}`);
    }
    console.log(JSON.stringify(metrics));
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e); process.exit(1); });
