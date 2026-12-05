const fs = require('fs');
const path = require('path');
const {chromium} = require(process.env.BUDDY_PLAYWRIGHT_MODULE);

const staticDir = path.resolve(__dirname, '../src/buddy_proxy/web/static');
const css = fs.readFileSync(path.join(staticDir, 'style.css'), 'utf8');
const html = fs.readFileSync(path.join(staticDir, 'index.html'), 'utf8');
const appState = fs.readFileSync(path.join(staticDir, 'app_state.js'), 'utf8');
const logSection = html.match(/<section class="page" id="page-log">[\s\S]*?<\/section>/)[0]
  .replace('class="page"', 'class="page active"');
const rangebar = html.match(/<div class="rangebar" id="rangebar">[\s\S]*?<\/div>/)[0];
const renderers = appState.slice(
  appState.indexOf('let LOG_FILTERS_OPEN = false;'),
  appState.indexOf("document.querySelector('.log-toolbar').addEventListener"),
);

(async () => {
  const browser = await chromium.launch({executablePath: process.env.BUDDY_CHROME_PATH, headless: true});
  try {
    const results = [];
    for (const width of [1180, 375]) {
      const page = await browser.newPage({viewport: {width, height: 800}});
      await page.setContent(`<style>${css}</style><div class="wrap">${rangebar}${logSection}</div>`);
      await page.evaluate(() => {
        const slot = document.querySelector('#page-log .range-slot');
        slot.appendChild(document.getElementById('rangebar'));
        document.getElementById('rangebar').classList.add('show');
      });
      const headerLayout = await page.evaluate(() => {
        const page = document.getElementById('page-log');
        return {
          hasRecentHeading: !!page.querySelector('h1, h2, h3, .sec-head'),
          firstElement: page.firstElementChild?.className,
          hasRecentTitle: page.textContent.includes('最近请求'),
        };
      });
      if (headerLayout.hasRecentHeading || headerLayout.firstElement !== 'log-toolbar' || headerLayout.hasRecentTitle) {
        throw new Error(`log header was not removed: ${JSON.stringify(headerLayout)}`);
      }
      await page.addScriptTag({content: `
        const RANGE_MODELS = [{provider: 'trae', model: 'step-5'}, {provider: 'raccoon', model: 'glm-5'}];
        const RANGE_CLIENTS = ['Claude Code', 'Codex'];
        const RANGE_ACCOUNTS = [{id: 'a1', name: '账号一'}];
        const LOG_FILTERS = {provider: new Set(), model: new Set(), client: new Set(), account: new Set()};
        let LOG_ONLY_ERROR = false;
        const pcolor = () => '#fff';
        const esc = s => String(s);
        ${renderers}
        renderLogFilters();
      `});
      const metrics = await page.evaluate(() => {
        const toolbar = document.querySelector('.log-toolbar');
        const refresh = document.getElementById('global-refresh');
        const error = toolbar.querySelector('[data-only-error]');
        const filter = toolbar.querySelector('.lf-row .rb-btn');
        const more = toolbar.querySelector('.lf-more');
        more.hidden = false;
        const style = el => {
          const s = getComputedStyle(el);
          return {height: el.getBoundingClientRect().height, radius: s.borderRadius,
                  padding: s.padding, fontSize: s.fontSize};
        };
        const rr = refresh.getBoundingClientRect();
        const er = error.getBoundingClientRect();
        return {
          viewport: innerWidth,
          toolbarClientWidth: toolbar.clientWidth,
          toolbarScrollWidth: toolbar.scrollWidth,
          refresh: style(refresh), error: style(error), filter: style(filter), more: style(more),
          sameRow: Math.abs(rr.top - er.top) < 1,
          refreshInside: rr.left >= toolbar.getBoundingClientRect().left && rr.right <= toolbar.getBoundingClientRect().right,
        };
      });
      results.push(metrics);
      if (metrics.toolbarScrollWidth > metrics.toolbarClientWidth) throw new Error(`toolbar overflow: ${JSON.stringify(metrics)}`);
      if (!metrics.sameRow || !metrics.refreshInside) throw new Error(`refresh placement: ${JSON.stringify(metrics)}`);
      if (metrics.refresh.height !== metrics.error.height || metrics.refresh.height !== metrics.filter.height || metrics.refresh.height !== metrics.more.height) {
        throw new Error(`button heights differ: ${JSON.stringify(metrics)}`);
      }
      if (metrics.refresh.radius !== metrics.error.radius || metrics.refresh.padding !== metrics.error.padding || metrics.refresh.fontSize !== metrics.error.fontSize) {
        throw new Error(`button styles differ: ${JSON.stringify(metrics)}`);
      }
      if (metrics.refresh.radius !== metrics.more.radius || metrics.refresh.padding !== metrics.more.padding || metrics.refresh.fontSize !== metrics.more.fontSize) {
        throw new Error(`more-filter style differs: ${JSON.stringify(metrics)}`);
      }
      await page.close();
    }
    console.log(JSON.stringify(results));
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e); process.exit(1); });
