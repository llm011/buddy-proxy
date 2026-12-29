// Render the real quota cards and Prism controls; stub only the network at a loopback origin.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const staticDir = path.resolve(__dirname, '../src/buddy_proxy/web/static');
const types = { '.html': 'text/html', '.js': 'application/javascript', '.css': 'text/css', '.svg': 'image/svg+xml' };
const item = (label) => ({ label, used: 20, total: 100, remaining: 80, percent: 20, unit: 'credits' });
const provider = (id, name, prefix = name) => ({ id, name, checkin: { supported: false }, quota: { supported: true,
  items: [1, 2].map(n => item(`${prefix} #${n} · 订阅额度`)) } });
const benefits = { providers: [
  provider('codebuddy', 'CodeBuddy'), provider('traepat', 'Trae PAT', 'PAT'),
  provider('kiro', 'Kiro'), provider('generic-fixture', 'Generic'),
], today: {} };
const accounts = [1, 2].map(index => ({ id: `fixture-${index}`, index, token: 'ok' }));

async function startFixture() {
  const writes = [];
  const routing = { load_balance: [], session_rotation: [] };
  const server = http.createServer(async (req, res) => {
    const { pathname } = new URL(req.url, 'http://localhost');
    if (pathname.startsWith('/ui/api/') || pathname === '/health') {
      let data = {};
      switch (pathname) {
        case '/ui/api/overview':
          data = { authenticated: true, uptime_seconds: 120, default_model: { raw: '' }, settings: { ok: true } }; break;
        case '/ui/api/stats':
          data = { daily: [], model_daily: [], totals: {}, clients: [], accounts: [], models: [] }; break;
        case '/ui/api/benefits': data = benefits; break;
        case '/ui/api/benefits/refresh': data = benefits; break;
        case '/ui/api/traepat/accounts': case '/ui/api/codebuddy/accounts': case '/ui/api/kiro/accounts':
          data = { enabled: true, accounts }; break;
        case '/ui/api/settings': {
          if (req.method === 'POST') {
            let body = '';
            for await (const chunk of req) body += chunk;
            const update = JSON.parse(body);
            writes.push(update);
            for (const [kind, providers] of Object.entries(update)) {
              const other = kind === 'load_balance' ? 'session_rotation' : 'load_balance';
              for (const [pid, on] of Object.entries(providers)) {
                routing[kind] = routing[kind].filter(x => x !== pid);
                if (on) {
                  routing[kind].push(pid);
                  routing[other] = routing[other].filter(x => x !== pid);
                }
              }
            }
          }
          data = { ...routing, settings: routing,
            load_balance_excluded: { codebuddy: ['fixture-model'] }, providers: [] };
          break;
        }
      }
      res.setHeader('Content-Type', 'application/json');
      res.end(JSON.stringify(data));
      return;
    }
    const filename = pathname === '/ui' ? 'index.html' : pathname.match(/^\/ui\/([\w.-]+)$/)?.[1];
    const type = filename && types[path.extname(filename)];
    if (!type || !fs.existsSync(path.join(staticDir, filename))) { res.writeHead(404).end(); return; }
    res.setHeader('Content-Type', `${type}; charset=utf-8`);
    fs.createReadStream(path.join(staticDir, filename)).pipe(res);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const reset = () => { routing.load_balance = []; routing.session_rotation = []; writes.length = 0; };
  return { server, writes, reset, url: `http://127.0.0.1:${server.address().port}/ui#benefits` };
}

async function measure(header) {
  return header.evaluate(el => {
    const rect = node => node.getBoundingClientRect();
    const pairs = [...el.querySelectorAll('.lb-toggle')].map(host => {
      const label = host.querySelector('.prism-switch__label');
      const track = host.querySelector('.prism-switch__track');
      const a = rect(track), b = rect(label);
      return { left: rect(host).left, right: rect(host).right, top: rect(host).top,
        inner: b.left - a.right, aligned: Math.abs(a.top + a.height / 2 - b.top - b.height / 2),
        label: label.textContent };
    });
    const actions = el.querySelector('.pat-head-actions');
    const buttons = [...actions.querySelectorAll('button, .provider-quota-toggle')].map(node => {
      const { width, height, left, right, top } = rect(node);
      const { borderColor, backgroundColor } = getComputedStyle(node);
      return { width, height, left, right, top, borderColor, backgroundColor };
    });
    return { pairs, buttons, nameTop: rect(el.firstElementChild).top, actionsTop: rect(actions).top,
      left: rect(el).left, right: rect(el).right, gap: Number.parseFloat(getComputedStyle(actions).columnGap) };
  });
}

async function run() {
  const { chromium } = require(process.env.BUDDY_PLAYWRIGHT_MODULE);
  const { server, url, writes, reset } = await startFixture();
  let browser;
  try {
    browser = await chromium.launch({ executablePath: process.env.BUDDY_CHROME_PATH });
    const cases = [
      { width: 1280, theme: 'light' }, { width: 1280, theme: 'dark' },
      { width: 320, theme: 'light', touch: true }, { width: 320, theme: 'dark', touch: true, fallback: true },
    ];
    for (const { width, theme, touch, fallback } of cases) {
      const ctx = await browser.newContext({ viewport: { width, height: 850 }, isMobile: !!touch, hasTouch: !!touch });
      const page = await ctx.newPage();
      const errors = [];
      page.on('pageerror', e => errors.push(e.message));
      if (fallback) await page.route('**/ui/prism-switch.js', route => route.abort());
      await page.addInitScript(theme => localStorage.setItem('bp_theme', theme), theme);
      await page.goto(url);
      const codebuddy = page.locator('#codebuddy-panel .pat-head');
      const generic = page.locator('#quota-list .provider-quota-head');
      const pat = page.locator('#traepat-panel .pat-head');
      const kiro = page.locator('#kiro-panel .pat-head[onclick]');
      const switchByName = (header, name) => header.getByRole('switch', { name, exact: true });
      const balance = switchByName(codebuddy, '负载均衡');
      const rotation = switchByName(codebuddy, '会话轮转');
      await Promise.all([balance, rotation, switchByName(generic, '负载均衡'), switchByName(pat, '会话轮转')]
        .map(loc => loc.waitFor()));
      assert.equal(await switchByName(pat, '负载均衡').count(), 0);
      assert.equal(await balance.evaluate(el => el.closest('.lb-toggle')._uiCtl.isPrism), !fallback);
      const imported = codebuddy.getByRole('button', { name: '导入 CodeBuddy 账号', exact: true });
      const fold = codebuddy.locator('.provider-quota-toggle');
      assert.equal((await imported.innerText()).trim(), '');
      assert.equal(await kiro.getByRole('button', { name: '导入 auth 文件', exact: true }).count(), 1);
      const geometry = await measure(codebuddy);
      for (const layout of [geometry, await measure(generic), await measure(pat), await measure(kiro)]) {
        for (const p of layout.pairs) {
          assert(p.inner >= 0 && p.inner * 2 <= layout.gap && p.aligned <= 1, JSON.stringify(layout));
        }
        for (const p of [...layout.pairs, ...layout.buttons]) {
          assert(p.left >= layout.left - 1 && p.right <= layout.right + 1, JSON.stringify(layout));
        }
      }
      assert.deepEqual(geometry.pairs.map(p => p.label), ['负载均衡', '会话轮转']);
      const [balanceBox, rotationBox] = geometry.pairs;
      if (balanceBox.top === rotationBox.top) assert(rotationBox.left - balanceBox.right >= geometry.gap - 1);
      assert.equal(geometry.actionsTop > geometry.nameTop + 18, !!touch, JSON.stringify(geometry));
      const [importBox, refreshBox, foldBox] = geometry.buttons;
      assert.equal(geometry.buttons.length, 3);
      assert.equal(importBox.width, 28);
      assert.equal(importBox.height, 29);
      assert.equal(importBox.width, refreshBox.width);
      assert.equal(importBox.width, foldBox.width);
      assert.equal(importBox.height, refreshBox.height);
      assert.equal(importBox.height, foldBox.height);
      assert.equal(importBox.top, refreshBox.top);
      assert.equal(importBox.top, foldBox.top);
      assert.equal(importBox.borderColor, refreshBox.borderColor);
      assert.equal(importBox.backgroundColor, refreshBox.backgroundColor);
      if (theme === 'dark') {
        assert.equal(importBox.borderColor, foldBox.borderColor);
        assert.equal(importBox.backgroundColor, foldBox.backgroundColor);
      }
      assert.equal(await page.locator('html').getAttribute('data-theme'), theme);
      if (process.env.BUDDY_QUOTA_SCREENSHOTS) {
        await codebuddy.screenshot({ path: path.join(process.env.BUDDY_QUOTA_SCREENSHOTS, `${width}-${theme}.png`) });
      }
      console.log(JSON.stringify({ width, theme, fallback: !!fallback, codebuddy: geometry }));

      if (touch) {
        // 82px per switch + 10px between them: constrain the actual card so they must split rows.
        await codebuddy.evaluate(el => { el.style.maxWidth = '168px'; });
        const narrow = await measure(codebuddy);
        assert(narrow.pairs[1].top > narrow.pairs[0].top, JSON.stringify(narrow));
        for (const pair of narrow.pairs) {
          assert(pair.left >= narrow.left && pair.right <= narrow.right && pair.aligned <= 1);
          assert.equal(pair.inner, 4);
        }
        await codebuddy.evaluate(el => { el.style.removeProperty('max-width'); });
      }

      if (theme === 'light' || touch) {
        // The native input covers the label; send real input at the text position rather than
        // forcing a Playwright click on the span hidden behind that input.
        const activateLabel = async name => {
          const label = codebuddy.getByText(name, { exact: true });
          await label.scrollIntoViewIfNeeded();
          const { x, y, width, height } = await label.boundingBox();
          if (touch) await page.touchscreen.tap(x + width / 2, y + height / 2);
          else await page.mouse.click(x + width / 2, y + height / 2);
        };
        const foldState = await fold.getAttribute('aria-expanded');
        await activateLabel('负载均衡');
        await page.waitForFunction(() => {
          const card = document.getElementById('codebuddy-panel');
          return card.querySelector('.lb-skip') && card.querySelector('[data-lb-kind="balance"] input:checked');
        });
        assert.equal(await fold.getAttribute('aria-expanded'), foldState);
        if (touch) await activateLabel('会话轮转');
        else {
          await codebuddy.focus();
          await page.keyboard.press('Tab');
          assert(await balance.evaluate(el => document.activeElement === el));
          await page.keyboard.press('Tab');
          assert(await rotation.evaluate(el => document.activeElement === el));
          await page.keyboard.press('Space');
        }
        await page.waitForFunction(() => {
          const card = document.getElementById('codebuddy-panel');
          return !card.querySelector('.lb-skip') && card.querySelector('[data-lb-kind="rotation"] input:checked');
        });
        assert.equal(await fold.getAttribute('aria-expanded'), foldState);
        assert.deepEqual(writes, [{ load_balance: { codebuddy: true } }, { session_rotation: { codebuddy: true } }]);
        assert.equal(await balance.isChecked(), false);
      }

      if (touch) await imported.tap();
      else {
        if (theme === 'light') {
          await imported.hover();
          await page.locator('#bp-tooltip.show').filter({ hasText: '选 JSON 文件' }).waitFor();
          await page.mouse.move(0, 0);
        }
        await imported.focus();
        await page.locator('#bp-tooltip.show').filter({ hasText: '选 JSON 文件' }).waitFor();
        await page.keyboard.press(theme === 'light' ? 'Enter' : 'Space');
      }
      await page.locator('#modal-title').filter({ hasText: '导入 CodeBuddy 账号' }).waitFor();
      assert.equal(await page.locator('#modal-body input[type="file"][multiple]').count(), 1);
      assert.equal(await fold.getAttribute('aria-expanded'), 'true');
      assert.deepEqual(errors, []);
      await ctx.close();
      reset();
    }
  } finally {
    if (browser) await browser.close();
    server.close();
  }

}

if (process.argv.includes('--serve')) {
  startFixture().then(({ url }) => console.log(url));
} else {
  run().catch(e => { console.error(e); process.exitCode = 1; });
}
