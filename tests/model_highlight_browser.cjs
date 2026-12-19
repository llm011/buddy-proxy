const fs = require('fs');
const path = require('path');
const {chromium} = require(process.env.BUDDY_PLAYWRIGHT_MODULE);

const staticDir = path.resolve(__dirname, '../src/buddy_proxy/web/static');
const css = fs.readFileSync(path.join(staticDir, 'style.css'), 'utf8');
const state = fs.readFileSync(path.join(staticDir, 'chart_models.js'), 'utf8');
const chartLog = fs.readFileSync(path.join(staticDir, 'chart_log.js'), 'utf8');
const render = chartLog.match(/function renderGroups\(\) \{[\s\S]*?(?=\nlet RECENT_PAGE)/)[0];
const topHelpers = chartLog.match(/window\.MODELS_TOP = \[\];[\s\S]*?(?=\n\/\/ 行内「置顶」)/)[0];

(async () => {
  const browser = await chromium.launch({executablePath: process.env.BUDDY_CHROME_PATH, headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 1180, height: 800}});
    const html = `<!doctype html><html><head><meta charset="utf-8"><style>${css}</style></head><body>
      <input id="model-search"><button id="model-search-clear" hidden></button>
      <span id="model-summary"></span><button id="hidden-models-btn"></button>
      <button id="models-expand"></button><button id="models-collapse"></button>
      <div id="groups"></div><script>
      MODELS = {groups: [
        {id: 'trae', name: 'Trae', models: [{id: 'gpt-6', name: 'GPT 6'}, {id: 'claude', name: 'Claude'}]},
        {id: 'qoder', name: 'Qoder', models: [{id: 'gpt-6', name: 'GPT 6'}]}
      ]};
      window.bareModelId = (id, provider) => String(id).startsWith(provider + '/') ? String(id).slice(provider.length + 1) : String(id);
      window.esc = s => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
      window.jsq = s => JSON.stringify(s);
      window.fmtMs = ms => ms + 'ms', window.fmtNum = n => String(n), window.refreshStickyVars = () => {};
      window._copyBtnHtml = (provider, model) => '<button>复制</button>';
      ${state}
      ${topHelpers}
      ${render}
      renderGroups();
      </script></body></html>`;
    await page.route('http://buddy.test/**', route => route.fulfill({status: 200, contentType: 'text/html', body: html}));
    await page.goto('http://buddy.test/');
    await page.waitForFunction(() => document.querySelectorAll('#groups tbody tr').length === 3);
    const row = key => page.locator(`td[data-model-key="${key}"]`).locator('..');
    await row('trae/gpt-6').dblclick();
    if (!(await row('trae/gpt-6').getAttribute('class') || '').includes('highlighted')) throw new Error('double click did not highlight');
    if ((await row('qoder/gpt-6').getAttribute('class') || '').includes('highlighted')) throw new Error('same model id on another provider was highlighted');
    const bg = await row('trae/gpt-6').locator('td').first().evaluate(el => getComputedStyle(el).backgroundColor);
    await page.evaluate(() => renderGroups());
    if (!(await row('trae/gpt-6').getAttribute('class') || '').includes('highlighted')) throw new Error('rerender lost highlight');
    await row('trae/gpt-6').locator('button').first().dblclick();
    if (!(await row('trae/gpt-6').getAttribute('class') || '').includes('highlighted')) throw new Error('double click on button toggled highlight');
    await page.reload();
    if ((await row('trae/gpt-6').getAttribute('class') || '').includes('highlighted')) throw new Error('refresh did not clear highlight');
    await row('trae/gpt-6').dblclick();
    await row('trae/gpt-6').dblclick();
    if ((await row('trae/gpt-6').getAttribute('class') || '').includes('highlighted')) throw new Error('second double click did not clear highlight');
    console.log(JSON.stringify({highlightBackground: bg, rerenderPreserved: true, refreshCleared: true, toggleOff: true}));
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e); process.exit(1); });
