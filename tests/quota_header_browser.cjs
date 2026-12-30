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
const agyFixture = provider('agy-safe', 'AGY Safe');
// Synthetic CLI quota snapshot; the values and reset time are invented for this test.
agyFixture.quota.items = [1, 2].map(n => ({ label: `AGY-Safe #${n} · Fixture Models · 5小时`,
  window: '5h', used: 62.5, total: 100, remaining: 37.5, percent: 62.5, reset_ts: 946702800, unit: '%' }));
const benefits = { providers: [
  provider('codebuddy', 'CodeBuddy'),
  provider('codex', 'Codex'),
  provider('copilot', 'Copilot'),
  provider('kimi', 'Kimi'),
  provider('raccoon', 'Raccoon'),
  provider('kiro', 'Kiro'),
  provider('doubaowork', '豆包工作'),
  agyFixture,
  provider('traepat', 'Trae PAT', 'PAT'),
  provider('generic-fixture', 'Generic'),
], today: {} };
const accounts = [1, 2].map(index => ({ id: `fixture-${index}`, index, token: 'ok', status: 'ok', name: `Account ${index}` }));
const delay = (ms) => new Promise(resolve => setTimeout(resolve, ms));

async function startFixture() {
  const writes = [];
  const apiCalls = [];
  const routing = { load_balance: [], session_rotation: [] };
  const server = http.createServer(async (req, res) => {
    const { pathname } = new URL(req.url, 'http://localhost');
    if (pathname.startsWith('/ui/api/') || pathname === '/health') {
      apiCalls.push({ method: req.method, pathname });
      let data = {};
      switch (pathname) {
        case '/ui/api/overview':
          data = { authenticated: true, uptime_seconds: 120, default_model: { raw: '' }, settings: { ok: true } }; break;
        case '/ui/api/stats':
          data = { daily: [], model_daily: [], totals: {}, clients: [], accounts: [], models: [] }; break;
        case '/ui/api/benefits': data = benefits; break;
        case '/ui/api/benefits/refresh': data = benefits; break;
        case '/ui/api/traepat/accounts':
        case '/ui/api/codebuddy/accounts':
        case '/ui/api/codex/accounts':
        case '/ui/api/copilot/accounts':
        case '/ui/api/kimi/accounts':
        case '/ui/api/raccoon/accounts':
        case '/ui/api/kiro/accounts':
        case '/ui/api/doubaowork/accounts':
        case '/ui/api/agy-safe/accounts':
          data = { enabled: true, accounts }; break;
        case '/ui/api/doubaowork/credits':
          data = { accounts: { 'fixture-1': { remaining: 1200, updated_at: '2026-12-30T10:00:00Z' } }, total_remaining: 1200 }; break;
        case '/ui/api/doubaowork/credits/refresh':
          await delay(120);
          data = { accounts: { 'fixture-1': { remaining: 1250, updated_at: '2026-12-30T10:05:00Z' } }, total_remaining: 1250 }; break;
        case '/ui/api/doubaowork/accounts/refresh-nicknames':
          await delay(120);
          data = { accounts, updated: ['fixture-1'], failed: [] }; break;
        case '/ui/api/doubaowork/accounts/import-local':
          data = { accounts, added: [], skipped: ['fixture-1'], failed: [] }; break;
        case '/ui/api/agy-safe/accounts/login/start':
          data = { session_id: 'mock-session', auth_url: 'https://example.invalid/login' }; break;
        case '/ui/api/agy-safe/accounts/login/cancel':
          data = { ok: true }; break;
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
  const reset = () => { routing.load_balance = []; routing.session_rotation = []; writes.length = 0; apiCalls.length = 0; };
  return { server, writes, apiCalls, reset, url: `http://127.0.0.1:${server.address().port}/ui#benefits` };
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
    const buttons = [...actions.querySelectorAll('button.provider-quota-icon, .provider-quota-toggle')].map(node => {
      const { width, height, left, right, top } = rect(node);
      const { borderColor, backgroundColor } = getComputedStyle(node);
      const svg = node.querySelector('svg');
      return { width, height, left, right, top, borderColor, backgroundColor,
        text: (node.innerText || '').trim(),
        ariaLabel: node.getAttribute('aria-label') || '',
        svgInner: svg ? svg.innerHTML : '' };
    });
    return { pairs, buttons, nameTop: rect(el.firstElementChild).top, actionsTop: rect(actions).top,
      left: rect(el).left, right: rect(el).right, gap: Number.parseFloat(getComputedStyle(actions).columnGap) };
  });
}

async function run() {
  const { chromium } = require(process.env.BUDDY_PLAYWRIGHT_MODULE);
  const { server, url, writes, apiCalls, reset } = await startFixture();
  let browser;
  try {
    browser = await chromium.launch({ executablePath: process.env.BUDDY_CHROME_PATH });
    const cases = [
      { width: 1280, theme: 'light' }, { width: 1280, theme: 'dark' },
      { width: 320, theme: 'light', touch: true }, { width: 320, theme: 'dark', touch: true, fallback: true },
    ];
    for (const { width, theme, touch, fallback } of cases) {
      const ctx = await browser.newContext({ viewport: { width, height: 900 }, isMobile: !!touch, hasTouch: !!touch });
      const page = await ctx.newPage();
      await ctx.route('**/*', route => new URL(route.request().url()).origin === new URL(url).origin
        ? route.continue() : route.abort());
      const errors = [];
      page.on('pageerror', e => errors.push(e.message));
      if (fallback) await page.route('**/ui/prism-switch.js', route => route.abort());
      await page.addInitScript(theme => localStorage.setItem('bp_theme', theme), theme);
      await page.goto(url);
      const codebuddy = page.locator('#codebuddy-panel .pat-head');
      const codex = page.locator('#codex-panel .pat-head');
      const copilot = page.locator('#copilot-panel .pat-head');
      const kimi = page.locator('#kimi-panel .pat-head');
      const raccoon = page.locator('#raccoon-panel .pat-head');
      const kiro = page.locator('#kiro-panel .pat-head[onclick]');
      const dbw = page.locator('#doubaowork-panel .pat-head');
      const agySafe = page.locator('#agy-safe-panel .pat-head');
      const generic = page.locator('#quota-list .provider-quota-head').filter({ hasText: 'Generic' });
      const pat = page.locator('#traepat-panel .pat-head');
      const switchByName = (header, name) => header.getByRole('switch', { name, exact: true });
      const balance = switchByName(codebuddy, '负载均衡');
      const rotation = switchByName(codebuddy, '会话轮转');
      await Promise.all([
        balance, rotation, switchByName(generic, '负载均衡'), switchByName(pat, '会话轮转'),
        codex.getByRole('button', { name: '导入 Codex 账号', exact: true }),
        copilot.getByRole('button', { name: '导入 Copilot 账号', exact: true }),
        kimi.getByRole('button', { name: '导入 Kimi 账号', exact: true }),
        raccoon.getByRole('button', { name: '导入 Raccoon 账号', exact: true }),
        kiro.getByRole('button', { name: '导入 auth 文件', exact: true }),
        dbw.getByRole('button', { name: '刷新积分', exact: true }),
        dbw.getByRole('button', { name: '从本机导入', exact: true }),
        dbw.getByRole('button', { name: '刷新昵称', exact: true }),
        agySafe.getByRole('button', { name: '添加账号', exact: true }),
      ].map(loc => loc.waitFor()));

      const agyRow = page.locator('#agy-safe-panel .qitem').first();
      await agyRow.waitFor();
      assert.equal(await agyRow.locator('.wtag-long').textContent(), '5 小时窗');
      assert.match(await agyRow.innerText(), /已用 62\.5%/);
      assert.match(await agyRow.locator('.qlabel').innerText(), /重置/);
      assert.doesNotMatch(await agyRow.locator('.qlabel').innerText(), /·\s*5小时/);
      assert.equal(await switchByName(pat, '负载均衡').count(), 0);
      assert.equal(await balance.evaluate(el => el.closest('.lb-toggle')._uiCtl.isPrism), !fallback);

      const imported = codebuddy.getByRole('button', { name: '导入 CodeBuddy 账号', exact: true });
      const fold = codebuddy.locator('.provider-quota-toggle');
      assert.equal((await imported.innerText()).trim(), '');
      assert.equal(await kiro.getByRole('button', { name: '导入 auth 文件', exact: true }).count(), 1);
      // Distinct SVGs across all 5 action kinds
      const iconSvgs = await Promise.all([
        codebuddy.getByRole('button', { name: '导入 CodeBuddy 账号' }).locator('svg').innerHTML(),
        agySafe.getByRole('button', { name: '添加账号' }).locator('svg').innerHTML(),
        codebuddy.getByRole('button', { name: '刷新本通道全部账号额度' }).locator('svg').innerHTML(),
        dbw.getByRole('button', { name: '刷新积分' }).locator('svg').innerHTML(),
        dbw.getByRole('button', { name: '刷新昵称' }).locator('svg').innerHTML(),
      ]);
      assert.equal(new Set(iconSvgs).size, 5, 'five action icon kinds must be visually distinct');

      const allHeaders = [
        ['codebuddy', codebuddy], ['codex', codex], ['copilot', copilot],
        ['kimi', kimi], ['raccoon', raccoon], ['kiro', kiro],
        ['doubaowork', dbw], ['agy-safe', agySafe], ['generic', generic], ['traepat', pat],
      ];
      let geometry;
      for (const [name, header] of allHeaders) {
        const layout = await measure(header);
        if (name === 'codebuddy') geometry = layout;
        for (const p of layout.pairs) {
          assert(p.inner >= 0 && p.inner * 2 <= layout.gap && p.aligned <= 1, `${name}: ${JSON.stringify(layout)}`);
        }
        for (const p of [...layout.pairs, ...layout.buttons]) {
          assert(p.left >= layout.left - 1 && p.right <= layout.right + 1, `${name}: ${JSON.stringify(layout)}`);
        }
        for (const b of layout.buttons) {
          assert.equal(b.width, 28, `${name}: ${JSON.stringify(b)}`);
          assert.equal(b.height, 29, `${name}: ${JSON.stringify(b)}`);
          if (!b.ariaLabel.endsWith('面板')) {
            assert.equal(b.text, '', `${name} icon button should have no visible text: ${JSON.stringify(b)}`);
            assert(b.ariaLabel.length > 0, `${name} icon button needs aria-label`);
            assert(b.svgInner.length > 0, `${name} icon button needs svg`);
          }
        }
      }
      assert.deepEqual(geometry.pairs.map(p => p.label), ['负载均衡', '会话轮转']);
      const [balanceBox, rotationBox] = geometry.pairs;
      if (balanceBox.top === rotationBox.top) assert(rotationBox.left - balanceBox.right >= geometry.gap - 1);
      assert.equal(geometry.actionsTop > geometry.nameTop + 18, !!touch, JSON.stringify(geometry));
      const [importBox, refreshBox, foldBox] = geometry.buttons;
      assert.equal(geometry.buttons.length, 3);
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
        const dir = process.env.BUDDY_QUOTA_SCREENSHOTS;
        fs.mkdirSync(dir, { recursive: true });
        for (const [label, loc] of [['codebuddy', codebuddy], ['doubaowork', dbw], ['agy-safe', agySafe], ['codex', codex]]) {
          await loc.evaluate(el => el.scrollIntoView({ block: 'center' }));
          await loc.screenshot({ path: path.join(dir, `${label}-${width}-${theme}.png`) });
        }
      }
      console.log(JSON.stringify({ width, theme, fallback: !!fallback, checkedPanels: allHeaders.length }));

      if (touch) {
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

      // Hover & keyboard focus tooltip + focus-visible ring + fold toggle tooltip
      if (!touch) {
        await imported.hover();
        await page.locator('#bp-tooltip.show').filter({ hasText: '选 JSON 文件' }).waitFor();
        await page.mouse.move(0, 0);
        await fold.hover();
        await page.locator('#bp-tooltip.show').filter({ hasText: /收起面板|展开面板/ }).waitFor();
        await page.mouse.move(0, 0);
        await imported.focus();
        await page.locator('#bp-tooltip.show').filter({ hasText: '选 JSON 文件' }).waitFor();
        const ring = await imported.evaluate(el => {
          const s = getComputedStyle(el);
          return { outlineStyle: s.outlineStyle, outlineWidth: s.outlineWidth };
        });
        assert.notEqual(ring.outlineStyle, 'none', `focus-visible outline missing: ${JSON.stringify(ring)}`);
        assert(Number.parseFloat(ring.outlineWidth) >= 2, `focus-visible outline too thin: ${JSON.stringify(ring)}`);
        await page.keyboard.press(theme === 'light' ? 'Enter' : 'Space');
      } else {
        await imported.tap();
      }
      await page.locator('#modal-title').filter({ hasText: '导入 CodeBuddy 账号' }).waitFor();
      assert.equal(await page.locator('#modal-body input[type="file"][multiple]').count(), 1);
      assert.equal(await fold.getAttribute('aria-expanded'), 'true');
      // First Escape dismisses focus tooltip (layered Escape); second closes modal.
      await page.keyboard.press('Escape');
      await page.keyboard.press('Escape');
      await page.locator('#overlay').waitFor({ state: 'hidden', timeout: 2000 }).catch(async () => {
        await page.evaluate(() => closeModal());
      });

      // Verify DoubaoWork icon actions: disabled/spinning during flight, SVG restored, original APIs called
      await dbw.evaluate(el => el.scrollIntoView({ block: 'center' }));
      const creditsBtn = dbw.getByRole('button', { name: '刷新积分', exact: true });
      const creditsSvgBefore = await creditsBtn.locator('svg').innerHTML();
      if (touch) await creditsBtn.tap(); else await creditsBtn.click();
      await page.waitForFunction(() => {
        const b = document.querySelector('#doubaowork-panel [data-dbw-refresh-credits]');
        return b && (b.disabled || b.classList.contains('spinning'));
      });
      await page.waitForFunction(() => {
        const b = document.querySelector('#doubaowork-panel [data-dbw-refresh-credits]');
        return b && !b.disabled && !b.classList.contains('spinning');
      });
      assert.equal(await creditsBtn.locator('svg').innerHTML(), creditsSvgBefore);
      assert(apiCalls.some(c => c.method === 'POST' && c.pathname === '/ui/api/doubaowork/credits/refresh'));

      const nickBtn = dbw.getByRole('button', { name: '刷新昵称', exact: true });
      if (touch) await nickBtn.tap(); else await nickBtn.click();
      await page.waitForFunction(() => {
        const b = document.querySelector('#doubaowork-panel [data-dbw-refresh-nicknames]');
        return b && b.disabled && b.classList.contains('spinning');
      });
      await page.waitForFunction(() => {
        const b = document.querySelector('#doubaowork-panel [data-dbw-refresh-nicknames]');
        return b && !b.disabled && !b.classList.contains('spinning');
      });
      assert(apiCalls.some(c => c.method === 'POST' && c.pathname === '/ui/api/doubaowork/accounts/refresh-nicknames'));

      const dbwImportBtn = dbw.getByRole('button', { name: '从本机导入', exact: true });
      if (touch) await dbwImportBtn.tap(); else await dbwImportBtn.click();
      await page.waitForTimeout(80);
      assert(apiCalls.some(c => c.method === 'POST' && c.pathname === '/ui/api/doubaowork/accounts/import-local'));

      // Verify AGY Safe add button calls modal without collapsing the panel
      await agySafe.evaluate(el => el.scrollIntoView({ block: 'center' }));
      const agyFold = agySafe.locator('.provider-quota-toggle');
      const agyFoldBefore = await agyFold.getAttribute('aria-expanded');
      const agyAddBtn = agySafe.getByRole('button', { name: '添加账号', exact: true });
      if (touch) await agyAddBtn.tap(); else await agyAddBtn.click();
      await page.waitForFunction(() => {
        const ov = document.getElementById('overlay');
        return ov && ov.classList.contains('show');
      });
      assert(apiCalls.some(c => c.method === 'POST' && c.pathname === '/ui/api/agy-safe/accounts/login/start'));
      assert.equal(await agyFold.getAttribute('aria-expanded'), agyFoldBefore);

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
