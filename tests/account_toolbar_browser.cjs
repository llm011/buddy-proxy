// Offline real-browser regression runner. No production service, state or credentials.
const {chromium} = require(process.env.BUDDY_PLAYWRIGHT_MODULE || 'playwright');
const fs = require('fs');
const path = require('path');
const assert = require('node:assert/strict');
const STATIC = path.join(__dirname, '../src/buddy_proxy/web/static');
(async () => {
  const browser = await chromium.launch({executablePath: process.env.BUDDY_CHROME_PATH || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', headless: true});
  const page = await browser.newPage({viewport: {width: 1100, height: 900}});
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.setContent('<div id="fixture"></div><div id="overlay"><div id="modal-title"></div><div id="modal-body"></div><div id="modal-foot"></div></div>');
  await page.addStyleTag({content: fs.readFileSync(path.join(STATIC, 'style.css'),'utf8')});
  await page.evaluate(() => {
    window.CALLS = []; window.BENEFITS = {providers: []};
    window.esc = s => String(s ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
    window.toast = (...args) => CALLS.push(['toast', ...args]);
    window.refreshAll = () => {};
    window.closeModal = () => {};
    window.setModalFoot = s => document.getElementById('modal-foot').innerHTML = s;
    window.syncQuotaFold = () => {};
    window.quotaItemsHtml = () => '<div class="qbody"><div class="qitem">quota</div></div>';
    window.quotaItemHtml = () => '<div class="qitem">quota</div>';
    window.quotaHeadSum = () => '';
    window.quotaAccountTotal = () => '';
    window.quotaProviderFold = () => ({badge:'',toggle:'',bodyStart:'',bodyEnd:''});
    window.syncPatStatusAuto = () => {};
    window.loadTraepatStatus = () => {};
    window.pcolor = () => '#000';
    window.api = async (url, opts) => {
      CALLS.push([url,opts?.body && JSON.parse(opts.body)]);
      return {enabled: true, ready:true, accounts:window.ACCOUNTS || [], keeper:{}, keepalive_s:0};
    };
  });
  for (const file of ['benefits_accounts.js','benefits_antigravity.js','benefits_kimi.js','benefits_codex.js','benefits_copilot.js','benefits_qoder.js','benefits_trae.js','benefits_codebuddy.js','benefits_kiro.js','benefits_raccoon.js','benefits_codearts.js','benefits_inkstone.js','benefits_comate.js','benefits_dumate.js','benefits_panels.js']) {
    await page.addScriptTag({content: fs.readFileSync(path.join(STATIC,file),'utf8')});
  }
  const fixtures = [
    ['antigravity','AG','renderAntigravityPanel','AG_ACCTS'],
    ['kimi','Kimi','renderKimiPanel','KIMI_ACCTS'],
    ['codex','Codex','renderCodexPanel','CODEX_ACCTS'],
    ['copilot','Copilot','renderCopilotPanel','COPILOT_ACCTS'],
    ['qoder','Qoder','renderQoderPanel','QODER_ACCTS'],
    ['trae','Trae','renderTraePanel','TRAE_ACCTS'],
    ['codebuddy','CodeBuddy','renderCodebuddyPanel','CODEBUDDY_ACCTS'],
    ['kiro','Kiro','renderKiroPanel','KIRO_ACCTS'],
    ['raccoon','小浣熊','renderRaccoonPanel','RACCOON_ACCTS'],
    ['codearts','CodeArts','renderCodeArtsPanel','CODEARTS_STATE.accts'],
    ['inkstone','Inkstone','renderInkstonePanel','INKSTONE_STATE.accts'],
    ['comate','Comate','renderComatePanel','COMATE_STATE.status'],
    ['dumate','DuMate','renderDumatePanel','DUMATE_STATE.accts'],
    ['traepat','PAT','renderTraepatPanel','window.__TRAEPAT_ACCTS'],
  ];
  for (const [pid,prefix,render,snapshot] of fixtures) {
    await page.evaluate(({pid,prefix,render,snapshot}) => {
      document.getElementById('fixture').innerHTML = `<div id="${pid}-panel"></div>`;
      const accounts = ['a','b'].map((id,i)=>({id, index:i+1, display_index:i+1, priority:(i+1)*10, name:id, nickname:id, email:id+'@example.invalid', label:id, alias:'', region:'cn', persistent:true, token:'ok', cooling:[],auto_renew:true,internal:true}));
      window.ACCOUNTS = pid==='dumate' ? [accounts[0]] : accounts;
      const value = snapshot === 'COMATE_STATE.status' ? {ready:true,accounts,source:'state'} : window.ACCOUNTS;
      eval(`${snapshot} = ${JSON.stringify(value)}`);
      if(pid==='dumate') eval('DUMATE_STATE.status = {ready:true,installed:true}');
      BENEFITS = {providers:[{id:pid,name:pid,quota:{supported:true,items:window.ACCOUNTS.map((a,i)=>({label:`${prefix} #${i+1} · quota`,used:10,total:100,remaining:90,percent:10,unit:'credit',account_id:a.id}))}}]};
      window[render]();
    }, {pid,prefix,render,snapshot});
    await page.waitForTimeout(100);
    await page.evaluate(() => acctEnhanceToolbars());
    const toolbar = page.locator('.acct-toolbar').first();
    assert(await toolbar.count(), `${pid}: no toolbar`);
    const texts = await toolbar.locator('.acct-toolbar-visible button').allTextContents();
    assert(texts.includes('…'), `${pid}: missing menu`);
    assert(texts.every(x=>['▲','▼','…'].includes(x)), `${pid}: legacy visible controls ${texts}`);
    await toolbar.locator('.acct-more').click();
    // 点开菜单后鼠标仍停在「…」上：如果按钮带 title，浏览器的原生提示会悬在菜单
    // 上方挡住头两项。无障碍名字走 aria-label，不画黑条。
    assert.equal(await toolbar.locator('.acct-more').getAttribute('title'), null,
      `${pid}: acct-more must not have title (native tooltip covers the menu)`);
    assert.equal(await toolbar.locator('.acct-more').getAttribute('aria-label'), '更多账号操作',
      `${pid}: acct-more lost its accessible name`);
    const labels = await page.locator('.acct-menu [role=menuitem]').allTextContents();
    assert(labels.length, `${pid}: empty menu`);
    assert.equal(await page.locator('.acct-menu button').count(),0);
    if(pid==='raccoon') assert(labels.includes('重新登录'), 'raccoon relogin missing');
    if(pid==='traepat') assert(labels.includes('关闭内网通道'), 'PAT current internal state missing');
    const boxes = await page.evaluate(() => {
      const card=document.querySelector('.acct-managed-card');
      const heading=card?.querySelector('.acct-card-heading');
      const toolbar=card?.querySelector('.acct-toolbar');
      return [heading?.getBoundingClientRect().right,toolbar?.getBoundingClientRect().left];
    });
    assert(boxes[0] <= boxes[1], `${pid}: title overlaps toolbar ${boxes}`);
    await page.keyboard.press('Escape');
    assert.equal(await page.locator('.acct-menu').count(),0);
    // Invoke every enabled menu row and verify it reaches that exact original control.
    if(pid === 'traepat') {
      await page.evaluate(()=>loadTraepatAccounts());
      await page.waitForTimeout(30);
      assert.equal(await page.locator('.acct-toolbar').count(),2,'PAT repeated fill must not duplicate toolbars');
      await page.locator('.acct-more').first().click();
      await page.locator('.acct-menu [role=menuitem]').filter({hasText:'关闭内网通道'}).click();
      await page.waitForTimeout(20);
      assert((await page.evaluate(()=>CALLS)).some(c=>c[0]==='/ui/api/traepat/accounts/internal'&&c[1]?.id==='a'&&c[1]?.internal===false));
    }
    if(pid !== 'traepat') {
      const expected = await toolbar.locator('.acct-action-source button').evaluateAll(buttons=>buttons.filter(b=>!['▲','▼','↑','↓'].includes(b.textContent.trim())&&!b.disabled).map((b,i)=>{
        const key='original-'+i;b.dataset.testKey=key;
        b.addEventListener('click',ev=>{ev.preventDefault();ev.stopImmediatePropagation();CALLS.push(['original',key]);},true);
        return key;
      }));
      for(const label of labels) {
        await toolbar.locator('.acct-more').click();
        const row=page.locator('.acct-menu [role=menuitem]').filter({hasText:label}).first();
        if(await row.getAttribute('aria-disabled')==='true'){await page.keyboard.press('Escape');continue;}
        await row.click();
      }
      const actual=await page.evaluate(()=>CALLS.filter(c=>c[0]==='original').splice(-100).map(c=>c[1]));
      for(const key of expected) assert(actual.includes(key),`${pid}: action lost ${key}`);
      await page.evaluate(()=>{CALLS=CALLS.filter(c=>c[0]!=='original');});
    }
    console.log(pid, texts.join(' '), labels.join(' / '));
  }
  // Regional cards share the same controls while keeping their own endpoint and identity.
  for (const [pid,prefix,render,snapshot] of [
    ['qoderintl','Qoder','renderQoderIntlPanel','INTL_ACCTS'],
    ['traeintl','Trae','renderTraeIntlPanel','TRAE_ACCTS'],
    ['codebuddyintl','CodeBuddy 海外版','renderCodebuddyIntlPanel','CODEBUDDY_INTL_ACCTS'],
  ]) {
    await page.evaluate(({pid,prefix,render,snapshot}) => {
      document.getElementById('fixture').innerHTML = `<div id="${pid}-panel"></div>`;
      const accounts=[{id:'global-a',index:1,name:'Global',nickname:'Global',region:'global',cooling:[]}];
      eval(`${snapshot} = ${JSON.stringify(accounts)}`);window.ACCOUNTS=accounts;
      BENEFITS={providers:[{id:pid,name:pid,quota:{supported:true,items:[{label:`${prefix} #1 · quota`,used:10,total:100,remaining:90,percent:10}]}}]};
      window[render]();
    },{pid,prefix,render,snapshot});
    await page.waitForTimeout(100);
    await page.locator('.acct-more').first().click();
    assert(await page.locator('.acct-menu [role=menuitem]').count(),`${pid}: menu lost`);
    assert.equal(await page.locator('.acct-menu button').count(),0);
    console.log(pid,await page.locator('.acct-menu [role=menuitem]').allTextContents());
    await page.keyboard.press('Escape');
  }
  // Subscription identity stays beside the name, not a full-width grid row.
  // Use the real two-column account container and actual provider render/fill paths.
  for (const theme of ['dark', 'light']) {
    for (const width of [1100, 721, 420]) {
      await page.setViewportSize({width, height: 900});
      for (const intl of [false, true]) {
        await page.evaluate(({theme, intl}) => {
          document.documentElement.dataset.theme = theme;
          const pid = intl ? 'codebuddyintl' : 'codebuddy';
          const prefix = intl ? 'CodeBuddy 海外版' : 'CodeBuddy';
          document.getElementById('fixture').innerHTML = `<div class="wrap"><div id="${pid}-panel"></div></div>`;
          const accounts = ['a', 'b', 'c'].map((id, i) => ({id, index:i+1,
            nickname:'测'.repeat(i === 1 ? 64 : 35),
            region:intl ? 'global' : 'cn', cooling:[]}));
          window.ACCOUNTS = accounts;
          if (intl) CODEBUDDY_INTL_ACCTS = accounts; else CODEBUDDY_ACCTS = accounts;
          window.fmtExpireMmdd = () => '2027-01-03';
          BENEFITS = {providers:[{id:pid, quota:{supported:true, items:accounts.map((a,i) => ({
            label:`${prefix} #${i+1} · ${i === 1 ? '订阅套餐' : i === 0 ? '资源包' : '赠送积分'}`,
            used:10, total:100, percent:10, expire_ts:1798934400,
          }))}}]};
          (intl ? renderCodebuddyIntlPanel : renderCodebuddyPanel)();
          acctEnhanceToolbars();
        }, {theme, intl});
        await page.waitForTimeout(30);
        const result = await page.evaluate(intl => {
          const cards = [...document.querySelectorAll('.pat-quota-grid > .pat-pkg')];
          const labels = cards.map(card => card.querySelector('.acct-plan-heading > .tag')?.textContent);
          const badgesIntact = () => cards.every((card, i) => {
            const badges = card.querySelectorAll('.acct-plan-heading > .tag');
            if (badges.length !== 1 || badges[0].textContent !== labels[i]) return false;
            const el = badges[0];
            const name = card.querySelector('.pat-pkg-name').getBoundingClientRect();
            const badge = el.getBoundingClientRect();
            const toolbar = card.querySelector('.acct-toolbar').getBoundingClientRect();
            const style = getComputedStyle(el);
            const canvas = document.createElement('canvas');
            const context = canvas.getContext('2d'); context.font = style.font;
            const identity = i === 1 ? '付费订阅' : '普通号';
            const needed = context.measureText(identity + (el.scrollWidth > el.clientWidth ? '…' : '')).width;
            const available = el.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
            return available >= needed &&
              Math.abs((name.top + name.bottom) / 2 - (badge.top + badge.bottom) / 2) < 1 &&
              name.right <= badge.left && badge.right <= toolbar.left;
          });
          if (!badgesIntact()) return {labels, aligned:false};
          ACCT_NO_RERENDER = true;
          const fill = intl ? fillCodebuddyIntlAccounts : fillCodebuddyAccounts;
          const accts = ACCOUNTS.map(a => ({...a, alias:'Renamed '+ '测'.repeat(64),
            cooling:[{kind:'quota', minutes_left:5}]}));
          fill(accts); fill(accts);
          const attr = intl ? 'data-codebuddyintl-sub' : 'data-codebuddy-sub';
          const fillOk = cards.every(card => card.querySelector('.pat-pkg-name').textContent.startsWith('Renamed') &&
            card.querySelectorAll(`[${attr}]`).length === 1 &&
            !card.querySelector(`.acct-plan-heading [${attr}]`)) && badgesIntact();
          fill(accts.map(a => ({...a, cooling:[]})));
          const cleared = cards.every(card => intl
            ? card.querySelectorAll(`[${attr}]`).length === 1 && !card.querySelector(`[${attr}]`).textContent.includes('冷却')
            : !card.querySelector(`[${attr}]`)) && badgesIntact();
          ACCT_NO_RERENDER = false;
          return {labels, aligned:true, fillOk, cleared};
        }, intl);
        assert.deepEqual(result.labels, ['普通号', '付费订阅 · 2027-01-03 到期', '普通号']);
        assert(result.aligned, `${theme}/${width}/${intl}: plan badge left heading row or overlaps actions`);
        assert(result.fillOk && result.cleared, `${theme}/${width}/${intl}: silent fill loses badge or layout ${JSON.stringify(result)}`);
      }
    }
  }
  await page.setViewportSize({width:1100,height:900});
  // RunningHub's original event listeners must survive moving controls into the menu.
  await page.evaluate(() => {
    document.getElementById('fixture').innerHTML='<div id="runninghub-page-box"></div>';
    window.RH_FAIL_ACCOUNTS=false;
    window.fetch=async (url,opts)=>{
      if(window.RH_FAIL_ACCOUNTS&&url==='/ui/api/runninghub/accounts') throw new Error('temporary failure');
      if(window.RH_FAIL_TASKS&&url.startsWith('/ui/api/runninghub/tasks?')) throw new Error('temporary task failure');
      return {ok:true,json:async()=>{
        CALLS.push([url,opts?.body&&JSON.parse(opts.body)]);
        return {accounts:[{account_id:'rh-a',label:'A',email:'a@example.invalid',account_info:{}},{account_id:'rh-b',label:'B',account_info:{}}],workflows:[],tasks:[],gift:{accounts:[]}};
      }};
    };
    window.setHtmlIfChanged=(el,html)=>{if(el.innerHTML===html)return false;el.innerHTML=html;return true;};
  });
  await page.addScriptTag({content:fs.readFileSync(path.join(STATIC,'benefits_runninghub.js'),'utf8')});
  await page.evaluate(()=>renderRunningHubPanel());
  await page.waitForTimeout(100);
  assert.equal(await page.locator('.acct-toolbar').count(),2);
  await page.locator('.acct-more').first().click();
  assert((await page.locator('.acct-menu [role=menuitem]').allTextContents()).includes('重新登录'));
  await page.locator('.acct-menu [role=menuitem]').filter({hasText:'刷新额度'}).click();
  await page.waitForTimeout(50);
  assert((await page.evaluate(()=>CALLS)).some(c=>c[0]==='/ui/api/runninghub/accounts/refresh'&&c[1]?.account_id==='rh-a'));
  await page.locator('.acct-toolbar-visible button').nth(1).click();
  await page.waitForTimeout(50);
  assert((await page.evaluate(()=>CALLS)).some(c=>c[0]==='/ui/api/runninghub/accounts/order'&&c[1]?.order?.join(',')==='rh-b,rh-a'));
  console.log('runninghub listeners and down order passed');
  // An error replaces account markup; identical successful data must recover the
  // cards and rebind actions instead of being suppressed by the source cache.
  await page.evaluate(async()=>{window.RH_FAIL_ACCOUNTS=true;await renderRunningHubPanel();});
  assert((await page.locator('#rh-accounts-body').textContent()).includes('加载失败: temporary failure'));
  assert.equal(await page.locator('#rh-accounts-body .acct-toolbar').count(),0);
  await page.evaluate(async()=>{window.RH_FAIL_ACCOUNTS=false;await renderRunningHubPanel();});
  await page.waitForTimeout(50);
  assert(!(await page.locator('#rh-accounts-body').textContent()).includes('加载失败'));
  assert.equal(await page.locator('#rh-accounts-body .acct-toolbar').count(),2,'RunningHub identical data must recover after failure');
  await page.evaluate(()=>{CALLS=[];});
  await page.locator('#rh-accounts-body .acct-more').first().click();
  await page.locator('.acct-menu [role=menuitem]').filter({hasText:'刷新额度'}).click();
  await page.waitForTimeout(50);
  assert.equal((await page.evaluate(()=>CALLS)).filter(c=>c[0]==='/ui/api/runninghub/accounts/refresh'&&c[1]?.account_id==='rh-a').length,1,'recovered toolbar refresh must invoke its original handler once');
  // The task queue uses the same source cache and must recover its empty state.
  await page.evaluate(async()=>{window.RH_FAIL_TASKS=true;await renderRunningHubPanel();});
  await page.waitForTimeout(50);
  assert((await page.locator('#rh-queue-body').textContent()).includes('temporary task failure'));
  await page.evaluate(async()=>{window.RH_FAIL_TASKS=false;await renderRunningHubPanel();});
  await page.waitForTimeout(50);
  assert((await page.locator('#rh-queue-body').textContent()).includes('暂无任务'));
  assert(!(await page.locator('#rh-queue-body').textContent()).includes('加载失败'));
  console.log('runninghub identical-data recovery passed');
  // Real action invocation: listeners on hidden originals remain alive, cannot run twice.
  await page.evaluate(() => {
    document.getElementById('fixture').innerHTML=acctToolbar('fixture',{acct:{id:'x'},buttons:'<button id="old-up">▲</button><button id="old-down">▼</button><button id="old-delete" class="danger">✕</button>'});
    document.getElementById('old-delete').addEventListener('click',()=>CALLS.push(['delete','x']));
    document.getElementById('old-up').disabled=true;
    acctEnhanceToolbars();
  });
  assert(await page.locator('.acct-toolbar-visible button').first().isDisabled());
  await page.locator('.acct-more').click();
  await page.keyboard.press('Enter');
  assert.equal(await page.evaluate(()=>CALLS.filter(c=>c[0]==='delete').length),1);
  // Keyboard navigation skips disabled rows and labels render as text, never HTML.
  await page.evaluate(()=>{
    document.getElementById('fixture').innerHTML=acctToolbar('fixture',{acct:{id:'x'},buttons:'<button id="s1" disabled>置顶</button><button id="s2">&lt;img src=x onerror=alert(1)&gt;</button><button id="s3">恢复</button>'});
    document.getElementById('s3').addEventListener('click',()=>CALLS.push(['restore','x']));
    acctEnhanceToolbars();
  });
  await page.locator('.acct-more').focus();await page.keyboard.press('ArrowDown');
  assert.equal(await page.locator('.acct-menu img').count(),0);
  assert.equal(await page.evaluate(()=>document.activeElement.textContent),'<img src=x onerror=alert(1)>');
  await page.keyboard.press('ArrowDown');assert.equal(await page.evaluate(()=>document.activeElement.textContent),'恢复');
  await page.keyboard.press('Enter');
  assert.equal(await page.evaluate(()=>CALLS.filter(c=>c[0]==='restore').length),1);
  assert(await page.locator('.acct-more').evaluate(e=>e===document.activeElement));
  // Missing identity must not expose actions, and card removal closes a live menu.
  await page.evaluate(() => { document.getElementById('fixture').innerHTML=acctToolbar('fixture',{acct:null,buttons:'<button>▲</button><button>✕</button>'});acctEnhanceToolbars(); });
  assert.equal(await page.locator('.acct-more').count(),0);
  assert(await page.locator('.acct-toolbar-visible button').first().isDisabled());
  // Narrow account cards still reserve a real column for actions, in both themes.
  for (const theme of ['dark','light']) {
    await page.setViewportSize({width:420,height:700});
    await page.evaluate(theme=>{
      document.documentElement.dataset.theme=theme;
      document.getElementById('fixture').innerHTML='<div class="pat-quota-grid"><div class="pat-pkg"><span class="pat-pkg-name">A very long account name that must truncate</span><div class="muted">Status</div>'+acctToolbar('fixture',{acct:{id:'x'},buttons:'<button>▲</button><button>▼</button><button>✕</button>'})+'</div></div>';
      acctEnhanceToolbars();
    },theme);
    const b=await page.evaluate(()=>{
      const title=document.querySelector('.acct-card-heading').getBoundingClientRect();
      const toolbar=document.querySelector('.acct-toolbar').getBoundingClientRect();
      return {right:title.right,left:toolbar.left,width:toolbar.width,button:getComputedStyle(document.querySelector('.acct-tool')).width};
    });
    assert(b.right<=b.left,`${theme}: narrow title overlap`);assert.equal(b.button,'26px');
    await page.locator('.acct-more').click();
    await page.evaluate(()=>window.dispatchEvent(new Event('resize')));
    assert.equal(await page.locator('.acct-menu').count(),0,'resize must close menu');
    await page.locator('.acct-more').click();
    await page.evaluate(()=>document.querySelector('.acct-toolbar').remove());
    await page.waitForTimeout(20);
    assert.equal(await page.locator('.acct-menu').count(),0,'removed card must close menu');
  }
  assert.deepEqual(errors, [], errors.join('\n'));
  await browser.close();
})().catch(e=>{console.error(e);process.exit(1);});
