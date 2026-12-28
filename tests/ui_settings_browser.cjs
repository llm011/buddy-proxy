// 界面设置弹窗的真实浏览器检查：页签开关 + ? 图标 tooltip。
//
// 为什么需要浏览器：这里量的都是 CSS 文本断言证明不了的东西——
//   - 禁用行里的 ? 图标**实际渲染**的不透明度（父行 opacity 会连带压暗子元素，
//     子元素写 opacity:1 也还原不了，只有量出来才知道）；
//   - tooltip 的 hover / 键盘 focus / Esc 分层 / 触屏点击；
//   - 窄屏下 tooltip 是否换行、是否留在视口内。
//
// 离线：静态文件经 page.route 在浏览器进程内拦截映射到 http://bp.test/ui/，
// 不开端口、不碰运行中的服务；/ui/api/* 由下面的桩返回最小可用数据。
// 由 test_ui_settings_browser.py 调用（需 BUDDY_PLAYWRIGHT_MODULE + BUDDY_CHROME_PATH）。
const fs = require('fs');
const path = require('path');
const { chromium } = require(process.env.BUDDY_PLAYWRIGHT_MODULE);

const staticDir = path.resolve(__dirname, '../src/buddy_proxy/web/static');
const TYPES = {
  '.js': 'application/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.html': 'text/html; charset=utf-8',
  '.svg': 'image/svg+xml',
};

function apiStub(pathname, speechAvailable) {
  if (pathname === '/ui/api/overview') {
    return { authenticated: true, uptime_seconds: 1234, default_model: { raw: '', provider: '', model: '' },
             default_provider: 'codebuddy', settings: { ok: true } };
  }
  if (pathname === '/ui/api/settings') {
    return {
      providers: [
        { id: 'codebuddy', name: 'CodeBuddy', enabled: true, registered: true, can_enable: false, hint: '' },
        { id: 'trae', name: 'Trae', enabled: true, registered: true, can_enable: false, hint: '' },
        { id: 'minimax', name: 'MiniMax 官方 API', enabled: true, registered: true, can_enable: false, hint: '' },
      ],
      speech_available: speechAvailable,
      default_model: null, default_provider: 'codebuddy', auto_checkin: false, checkin_time: '09:00',
      load_balance: [], session_rotation: [], disabled_accounts: [], load_balance_excluded: {},
      trae_max_mode: true, path: '/tmp/settings.json',
    };
  }
  if (pathname === '/ui/api/stats') return { daily: [], model_daily: [], totals: {}, clients: [], accounts: [], models: [] };
  if (pathname === '/ui/api/models') return { groups: [], hidden_models: [] };
  if (pathname === '/ui/api/model-order') return { order: [] };
  if (pathname === '/health') {
    return { ok: true, media: { configured: true, image_models: ['MiniMax-H3-Image'], video_models: ['MiniMax-H3'] } };
  }
  if (pathname === '/ui/api/benefits') return { providers: [], today: {} };
  if (pathname === '/ui/api/generic-relays') return { relays: [] };
  if (pathname === '/ui/api/model-mix') return { slices: [] };
  if (pathname === '/ui/api/logs') return { rows: [], total: 0 };
  if (pathname === '/ui/api/release') return { current: 'v0', latest: 'v0', update_available: false };
  return {};
}

async function openPage(browser, { mobile = false, viewport, speechAvailable = true } = {}) {
  const ctx = await browser.newContext(mobile
    ? { hasTouch: true, isMobile: true, viewport: viewport || { width: 390, height: 780 } }
    : { viewport: viewport || { width: 1280, height: 900 } });
  const page = await ctx.newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push('pageerror: ' + e.message));
  page.on('console', (m) => { if (m.type() === 'error') errors.push('console: ' + m.text()); });
  await page.route('http://bp.test/**', (route) => {
    const u = new URL(route.request().url());
    if (u.pathname === '/ui' || u.pathname === '/ui/') {
      return route.fulfill({ status: 200, contentType: TYPES['.html'],
        body: fs.readFileSync(path.join(staticDir, 'index.html'), 'utf8') });
    }
    if (u.pathname.startsWith('/ui/api/') || u.pathname === '/health') {
      return route.fulfill({ status: 200, contentType: 'application/json; charset=utf-8',
        body: JSON.stringify(apiStub(u.pathname, speechAvailable)) });
    }
    if (u.pathname.startsWith('/ui/')) {
      const file = path.join(staticDir, decodeURIComponent(u.pathname.replace(/^\/ui\//, '').split('?')[0]));
      if (!fs.existsSync(file)) return route.fulfill({ status: 404, body: 'nf' });
      return route.fulfill({ status: 200, contentType: TYPES[path.extname(file)] || 'application/octet-stream',
        body: fs.readFileSync(file) });
    }
    return route.fulfill({ status: 404, body: 'nf' });
  });
  await page.goto('http://bp.test/ui');
  await page.waitForFunction(() => {
    const el = document.getElementById('status-text');
    return el && !/加载中/.test(el.textContent);
  }, null, { timeout: 15000 }).catch(() => {});
  await page.waitForTimeout(600);
  return { ctx, page, errors };
}

// 打开设置弹窗，并把鼠标和焦点都从 ⚙️ 上挪开——它的 tooltip 是「焦点优先」的，
// 不挪开的话后面每次读 tooltip 都会读到「界面设置」而不是被测图标的说明。
async function openSettings(page) {
  await page.locator('#ui-settings-toggle').click();
  await page.waitForTimeout(700);
  await page.mouse.move(5, 5);
  await page.evaluate(() => { if (document.activeElement) document.activeElement.blur(); });
  await page.waitForTimeout(200);
}

const tipState = (page) => page.evaluate(() => {
  const t = document.getElementById('bp-tooltip');
  if (!t.classList.contains('show')) return { shown: false };
  const r = t.getBoundingClientRect();
  return {
    shown: true,
    text: t.textContent,
    width: Math.round(r.width),
    wraps: getComputedStyle(t).whiteSpace === 'normal',
    inViewport: r.left >= 0 && r.right <= window.innerWidth && r.top >= 0 && r.bottom <= window.innerHeight,
  };
});

const tabHidden = (page, name) => page.evaluate(
  (n) => document.querySelector(`.tab[data-tab="${n}"]`).hidden, name);
const activeTab = (page) => page.evaluate(() => {
  const el = document.querySelector('.tab.active');
  return el ? el.dataset.tab : null;
});
// 点复选框本体（Prism 的 button[role=checkbox]）。设置行没有「点文字也能切换」的
// 委托，点 .ui-ctrl-label 不会切换——这是既有行为，RunningHub 开关也一样。
const clickSwitch = async (page, hostId) => {
  await page.locator(`#${hostId} [role="checkbox"]`).click();
  await page.waitForTimeout(250);
};

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.BUDDY_CHROME_PATH });
  const out = { errors: [] };

  // ---- 1. 页签开关：默认值 / 独立性 / 持久化 / 回退 ----
  {
    const { ctx, page, errors } = await openPage(browser);
    out.defaultTabs = { videoHidden: await tabHidden(page, 'video'), imageHidden: await tabHidden(page, 'image') };

    await openSettings(page);
    out.dialog = await page.evaluate(() => ({
      title: document.getElementById('modal-title').textContent,
      labels: [...document.querySelectorAll('#modal-body .ui-ctrl-label')].map((e) => e.textContent),
      helpIcons: [...document.querySelectorAll('#modal-body .ui-help')].map((e) => ({
        id: e.id, tabindex: e.getAttribute('tabindex'), role: e.getAttribute('role'),
        hasTip: e.hasAttribute('data-tip'), wraps: e.getAttribute('data-tip-wrap') === '1',
      })),
      // 长说明不再作为常驻文字块铺在设置页
      strayHintBlock: !!document.getElementById('show-speech-hint'),
      // 常态下每行都是单行高度（长说明没有把行撑高）
      rowHeights: [...document.querySelectorAll('#modal-body .ui-ctl-row')].slice(0, 6)
        .map((e) => Math.round(e.getBoundingClientRect().height)),
    }));

    await clickSwitch(page, 'show-video-host');
    out.afterHideVideo = { videoHidden: await tabHidden(page, 'video'), imageHidden: await tabHidden(page, 'image') };
    out.storageAfterHideVideo = await page.evaluate(() => Object.fromEntries(
      Object.keys(localStorage).filter((k) => k.startsWith('bp-show-')).map((k) => [k, localStorage.getItem(k)])));

    await clickSwitch(page, 'show-image-host');
    await clickSwitch(page, 'show-video-host');
    out.afterReshowVideo = { videoHidden: await tabHidden(page, 'video'), imageHidden: await tabHidden(page, 'image') };

    await page.keyboard.press('Escape');
    await page.waitForTimeout(300);
    await page.reload();
    await page.waitForTimeout(1200);
    out.afterReload = { videoHidden: await tabHidden(page, 'video'), imageHidden: await tabHidden(page, 'image') };

    // 停在视频页时把它关掉 → 退回总览
    await page.locator('.tab[data-tab="video"]').click();
    await page.waitForTimeout(400);
    out.onVideoBeforeHide = await activeTab(page);
    await openSettings(page);
    await clickSwitch(page, 'show-video-host');
    out.afterHidingCurrent = {
      active: await activeTab(page),
      videoPageActive: await page.evaluate(() => document.getElementById('page-video').classList.contains('active')),
    };
    await page.keyboard.press('Escape');
    await page.waitForTimeout(200);

    // 直达已隐藏的页签：hash 与整页 URL 都应被挡住
    await page.evaluate(() => { location.hash = '#video'; });
    await page.waitForTimeout(500);
    out.hashToHidden = await activeTab(page);
    await page.goto('http://bp.test/ui#image');
    await page.waitForTimeout(1200);
    out.directUrlToHidden = await activeTab(page);

    out.errors.push(...errors);
    await ctx.close();
  }

  // ---- 2. tooltip：hover / 键盘 / Esc 分层 ----
  {
    const { ctx, page, errors } = await openPage(browser);
    await openSettings(page);
    const tip = {};

    await page.locator('#ui-providers-help').hover();
    await page.waitForTimeout(250);
    tip.hover = await tipState(page);
    await page.mouse.move(5, 5);
    await page.waitForTimeout(250);
    tip.afterMouseLeave = await tipState(page);

    // 键盘：从 ⚙️ 出发按 Tab 能走到图标
    await page.evaluate(() => document.getElementById('ui-settings-toggle').focus());
    let reached = false;
    for (let i = 0; i < 40 && !reached; i++) {
      await page.keyboard.press('Tab');
      reached = await page.evaluate(() => document.activeElement && document.activeElement.id === 'ui-providers-help');
    }
    tip.reachedByTab = reached;
    tip.focus = await tipState(page);
    tip.focusRingWidth = await page.evaluate(
      () => getComputedStyle(document.getElementById('ui-providers-help')).outlineWidth);

    // Esc 分层：第一次只关提示，第二次才关弹窗
    const layer = async () => page.evaluate(() => ({
      tip: document.getElementById('bp-tooltip').classList.contains('show'),
      dialog: document.getElementById('overlay').classList.contains('show'),
    }));
    tip.beforeEsc = await layer();
    await page.keyboard.press('Escape');
    await page.waitForTimeout(300);
    tip.afterEsc1 = await layer();
    await page.keyboard.press('Escape');
    await page.waitForTimeout(300);
    tip.afterEsc2 = await layer();

    // 没有提示显示时，Esc 直接关弹窗（原有行为不变）
    await openSettings(page);
    tip.reopened = await layer();
    await page.keyboard.press('Escape');
    await page.waitForTimeout(300);
    tip.escWithoutTip = await layer();

    // 鼠标留在同一个问号上时，第一次 Esc 也不能从 hover 状态重新打开提示。
    await openSettings(page);
    const help = page.locator('#ui-providers-help');
    await help.hover();
    await help.focus();
    tip.beforeCombinedEsc = await layer();
    await page.keyboard.press('Escape');
    tip.afterCombinedEsc1 = await layer();
    await page.keyboard.press('Escape');
    tip.afterCombinedEsc2 = await layer();

    out.tooltip = tip;
    out.errors.push(...errors);
    await ctx.close();
  }

  // ---- 3. 禁用行里的 ? 图标：实际渲染不透明度 ----
  {
    const { ctx, page, errors } = await openPage(browser, { speechAvailable: false });
    await openSettings(page);
    out.disabledRow = await page.evaluate(() => {
      const row = document.getElementById('show-speech-row');
      const opacity = (el) => parseFloat(getComputedStyle(el).opacity);
      const help = document.getElementById('show-speech-help');
      const box = row.querySelector('[role="checkbox"]');
      return {
        rowIsDisabled: row.classList.contains('disabled'),
        rowOpacity: opacity(row),
        helpOpacity: opacity(help),
        labelOpacity: opacity(row.querySelector('.ui-ctrl-label')),
        hostOpacity: opacity(row.querySelector('.ui-ctl-host')),
        helpTabindex: help.getAttribute('tabindex'),
        // 禁用的控件不在 Tab 序列里；图标必须在
        checkboxTabindex: box ? box.getAttribute('tabindex') : null,
        helpTip: help.getAttribute('data-tip'),
      };
    });
    // 图标确实能被键盘聚焦并弹出说明
    await page.locator('#show-speech-help').focus();
    await page.waitForTimeout(250);
    out.disabledRow.focusOpensTip = await tipState(page);
    out.errors.push(...errors);
    await ctx.close();
  }

  // ---- 4. 窄屏 390：tooltip 换行且留在视口内；触屏可点 ----
  {
    const { ctx, page, errors } = await openPage(browser, { viewport: { width: 390, height: 780 } });
    await openSettings(page);
    out.narrow = {};
    for (const id of ['show-speech-help', 'ui-tabs-help', 'ui-providers-help']) {
      await page.locator(`#${id}`).focus();
      await page.waitForTimeout(250);
      out.narrow[id] = await tipState(page);
      await page.keyboard.press('Escape');
      await page.waitForTimeout(200);
    }
    out.narrow.dialogWidth = await page.evaluate(
      () => Math.round(document.querySelector('#overlay .modal').getBoundingClientRect().width));
    out.narrow.rowHeights = await page.evaluate(() => [...document.querySelectorAll('#modal-body .ui-ctl-row')]
      .slice(0, 6).map((e) => Math.round(e.getBoundingClientRect().height)));
    out.errors.push(...errors);
    await ctx.close();
  }
  {
    const { ctx, page, errors } = await openPage(browser, { mobile: true });
    await openSettings(page);
    const box = await page.locator('#ui-tabs-help').boundingBox();
    await page.touchscreen.tap(box.x + box.width / 2, box.y + box.height / 2);
    await page.waitForTimeout(300);
    out.touchTapOpens = await tipState(page);
    await page.touchscreen.tap(box.x + box.width / 2, box.y + 300);
    await page.waitForTimeout(300);
    out.touchTapElsewhere = await tipState(page);
    out.errors.push(...errors);
    await ctx.close();
  }

  await browser.close();
  console.log(JSON.stringify(out));
})().catch((e) => {
  console.error(e && e.stack || e);
  process.exit(1);
});
