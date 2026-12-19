// Offline real-browser check for the one-shot "move to top" in the models table.
// No production service, state or credentials: data is injected, the API is stubbed.
const fs = require('fs');
const path = require('path');
const {chromium} = require(process.env.BUDDY_PLAYWRIGHT_MODULE);

const staticDir = path.resolve(__dirname, '../src/buddy_proxy/web/static');
const css = fs.readFileSync(path.join(staticDir, 'style.css'), 'utf8');
const state = fs.readFileSync(path.join(staticDir, 'chart_models.js'), 'utf8');
const chart = fs.readFileSync(path.join(staticDir, 'chart_log.js'), 'utf8');

(async () => {
  const browser = await chromium.launch({executablePath: process.env.BUDDY_CHROME_PATH, headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 1180, height: 900}});
    const errors = [];
    page.on('pageerror', e => errors.push(e.message));
    const html = `<!doctype html><html><head><meta charset="utf-8"><style>${css}</style></head><body>
      <input id="model-search"><button id="model-search-clear" hidden></button>
      <span id="model-summary"></span><button id="hidden-models-btn"></button>
      <button id="models-expand"></button><button id="models-collapse"></button>
      <div id="groups"></div><script>
      const calls = [], toasts = [];
      MODELS = {groups: [
        {id: 'alpha', name: 'Alpha', models: [{id: 'z-model', name: 'Z'}, {id: 'a-model', name: 'A'}]},
        {id: 'beta', name: 'Beta', models: [{id: 'm-model', name: 'M'}]}
      ]};
      window.bareModelId = (id, provider) => String(id).startsWith(provider + '/') ? String(id).slice(provider.length + 1) : String(id);
      window.esc = s => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
      window.jsq = s => JSON.stringify(s);
      window.fmtMs = ms => ms + 'ms', window.fmtNum = n => String(n), window.refreshStickyVars = () => {};
      window._copyBtnHtml = (provider, model) => '<button>复制</button>';
      window.toast = (m, e) => toasts.push({message: m, error: !!e});
      window.ensureData = async () => {};
      window.api = async (p, o) => { calls.push({path: p, body: JSON.parse(o.body)}); return {ok: true, created_order: false}; };
      ${state}
      ${chart}
      renderGroups();
      </script></body></html>`;
    await page.route('http://buddy.test/**', route => route.fulfill({status: 200, contentType: 'text/html', body: html}));
    await page.goto('http://buddy.test/');
    await page.waitForFunction(() => document.querySelectorAll('#groups tbody tr').length === 3);

    const groupOrder = () => page.$$eval('#groups .group', els => els.map(e => e.dataset.gid));
    // `.mono` 也用在「近 14 天」/「近 3 次耗时」等数字单元格上，只取第一列。
    const rowKeys = () => page.$$eval('#groups tbody tr td:first-child .mono', els => els.map(e => e.textContent));

    if (JSON.stringify(await groupOrder()) !== '["alpha","beta"]') throw new Error('initial group order changed');
    // The row action lives in the "..." menu of the model row.
    // 真实浏览器里点 model id 所在的 <td>——`tr:has-text` 是 playwright 扩展，
    // 不往原生 CSS 里塞，免得哪天换成真 playwright 时被解析成无效选择器。
    // 整行文本太大又只含「…」，按 model id 单元格来定位：tr:has(td.mono) 是 CSS
    // 原生支持的关系选择器，真 playwright 和本机 shim 都能解析。
    const betaRow = page.locator('#groups tbody tr:has(td span.mono:has-text("m-model"))');
    await betaRow.locator('details summary').click();
    // 点击走组件自己的路径：给 beta 那一行的「置顶」按钮派发 click（与用户点
    // 菜单项一致：按钮 → onclick → modelMoveToTopFromRow）。不用 locator 是因为
    // 页面里有好几行同文案的按钮，按文本定位容易点到第一行。
    const betaMenuOpen = () => page.evaluate(() => {
      const btn = [...document.querySelectorAll('.row-more-menu button')]
        .find(b => (b.getAttribute('onclick') || '').startsWith('modelMoveToTopFromRow("beta","m-model")'));
      return !!(btn && btn.closest('details') && btn.closest('details').open);
    });
    for (let i = 0; i < 50 && !(await betaMenuOpen()); i++) await page.waitForTimeout(100);
    if (!(await betaMenuOpen())) throw new Error('beta row menu did not open');
    await page.evaluate(() => [...document.querySelectorAll('.row-more-menu button')]
      .find(b => (b.getAttribute('onclick') || '').startsWith('modelMoveToTopFromRow("beta","m-model")')).click());
    await page.waitForTimeout(300);
    await page.waitForFunction(() => document.querySelectorAll('#groups .group')[0].dataset.gid === 'beta');

    const calls = await page.evaluate(() => calls);
    const toasts = await page.evaluate(() => toasts);
    if (JSON.stringify(calls) !== JSON.stringify([{path: '/ui/api/model-order/top', body: {provider: 'beta', model: 'm-model'}}])) {
      throw new Error('unexpected API call ' + JSON.stringify(calls));
    }
    if (toasts.some(t => t.error)) throw new Error('toast reported failure ' + JSON.stringify(toasts));
    const betaHead = await page.locator('#groups .group[data-gid="beta"] .group-head').innerText();
    if (!betaHead.includes('置顶')) throw new Error('pinned group not marked');
    const pinStripe = await page.locator('#groups tbody tr.model-top td').first()
      .evaluate(el => getComputedStyle(el).boxShadow);
    if (!pinStripe.includes('inset')) throw new Error('pinned row has no accent stripe: ' + pinStripe);

    // One-shot: the next list load goes back to the id order. A real GET consumes
    // the server-side pin, so the fresh payload carries `pinned_top: []`.
    await page.evaluate(() => { MODELS = {groups: MODELS.groups.map(g => ({...g})), pinned_top: []}; renderGroups(); });
    if (JSON.stringify(await groupOrder()) !== '["alpha","beta"]') throw new Error('pin was not consumed on next refresh');
    if (JSON.stringify(await rowKeys()) !== '["z-model","a-model","m-model"]') throw new Error('rows not restored');
    if (await page.locator('#groups tbody tr.model-top').count()) throw new Error('row style survived the refresh');
    if (errors.length) throw new Error('page errors: ' + errors.join(' | '));
    console.log(JSON.stringify({movedFirst: true, called: calls.length, restore: await groupOrder()}));
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e); process.exit(1); });
