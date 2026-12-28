const fs = require('fs');
const path = require('path');
const {chromium} = require(process.env.BUDDY_PLAYWRIGHT_MODULE);

const staticDir = path.resolve(__dirname, '../src/buddy_proxy/web/static');
const css = fs.readFileSync(path.join(staticDir, 'style.css'), 'utf8');
const js = fs.readFileSync(path.join(staticDir, 'app_order.js'), 'utf8');

(async () => {
  const browser = await chromium.launch({executablePath: process.env.BUDDY_CHROME_PATH, headless: true});
  try {
    const results = [];
    for (const theme of ['dark', 'light']) {
      for (const width of [1180, 375]) {
        const page = await browser.newPage({viewport: {width, height: 800}});
        await page.setContent(`<style>${css}</style><main class="wrap"><div id="order-list"></div></main>`);
        await page.evaluate(theme => document.documentElement.dataset.theme = theme, theme);
        await page.addScriptTag({content: `
          let ORDER = {items: [{model:'alpha', targets:['qoder/alpha','trae/alpha'], marks:[]},
                               {model:'beta', targets:['raccoon/beta','trae/beta','qoder/beta','dumate/beta'], marks:[]}],
                       pinned:['beta']};
          let MODELS = {groups:[]};
          let ORDER_PROVIDER_LIST = [];
          let ORDER_OPTIONS = {};
          function esc(value) { return String(value ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'); }
          function jsq(value) { return esc(JSON.stringify(String(value ?? ''))); }
          ${js}
          document.getElementById('order-list').innerHTML = pageRows().map(orderPageCard).join('');
        `});
        const metrics = await page.evaluate(() => {
          const style = el => {
            const s = getComputedStyle(el);
            return {height: el.getBoundingClientRect().height, padding: s.padding,
                    fontSize: s.fontSize, radius: s.borderRadius, color: s.color,
                    background: s.backgroundColor, border: s.borderColor};
          };
          const heads = [...document.querySelectorAll('.order-head')];
          return {
            width: innerWidth,
            heads: heads.map(head => ({
              scrollWidth: head.scrollWidth,
              clientWidth: head.clientWidth,
              buttons: [...head.querySelectorAll('button')].map(style),
              chainVisible: getComputedStyle(head.querySelector('.order-chain')).textOverflow === 'ellipsis',
            })),
          };
        });
        results.push({theme, ...metrics});
        for (const head of metrics.heads) {
          if (head.scrollWidth > head.clientWidth) throw new Error(`head overflow: ${JSON.stringify(metrics)}`);
          // 卡片头四个动作统一为纯图标按钮：📌 置顶 / ✎ 改名 / ⧉ 复制 / 🧪 测试
          const [pin, rename, copy, test] = head.buttons;
          if (head.buttons.length !== 4) throw new Error(`expected 4 head buttons, got ${head.buttons.length}: ${JSON.stringify(metrics)}`);
          for (const key of ['height','padding','fontSize','radius']) {
            if (pin[key] !== rename[key] || pin[key] !== copy[key] || pin[key] !== test[key]) {
              throw new Error(`button mismatch ${key}: ${JSON.stringify(metrics)}`);
            }
          }
          if (head.buttons.some(b => b.height !== 28)) throw new Error(`wrong click height: ${JSON.stringify(metrics)}`);
        }
        await page.close();
      }
    }
    console.log(JSON.stringify(results));
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e); process.exit(1); });
