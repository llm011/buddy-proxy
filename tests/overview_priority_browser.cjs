// Offline browser fixtures: no production state or upstream access.
const {chromium}=require(process.env.BUDDY_PLAYWRIGHT_MODULE);
const fs=require('fs'),path=require('path'),assert=require('node:assert/strict');
const root=path.join(__dirname,'../src/buddy_proxy/web/static');
(async()=>{const browser=await chromium.launch({executablePath:process.env.BUDDY_CHROME_PATH,headless:true});try{
const page=await browser.newPage({viewport:{width:1100,height:900}});
await page.setContent('<div id="chart-credits-providers"></div><dialog id="credits-trend-dialog"><div id="chart-credits-daily"></div></dialog><details id="overview-daily" class="overview-fold"><summary><span>按天请求趋势</span><span class="overview-fold-range" id="daily-fold-range"></span></summary><div id="chart-daily"></div></details><div id="legend-daily"></div><div id="traffic-sub"></div><div id="chart-latency"></div><div id="legend-latency"></div><div id="latency-sub"></div><div id="chart-routing"></div><div id="overview-traffic-summary"></div><div id="chart-tip"></div>');
await page.addStyleTag({content:fs.readFileSync(path.join(root,'style.css'),'utf8')});
await page.evaluate(()=>{
 window.STATS={daily:[
  {date:'2026-12-03',total:1,errors:0,by_provider:{z:1}},
  {date:'2026-12-04',total:10,errors:1,by_provider:{p:6,q:4,zero:0}}],model_daily:[
  {date:'2026-12-04',provider:'p',model:'a',credit_sum:2,credit_est_sum:1},
  {date:'2026-12-04',provider:'p',model:'b',credit_sum:4},
  {date:'2026-12-04',provider:'dumate',model:'',credit_sum:3}]};
 window.RANGE_MODELS=[{provider:'p',model:'a',count:6,avg_ms:2000},{provider:'q',model:'a',count:4,avg_ms:600000}];
 window.ORDER={items:[{model:'p/a'},{model:'q/a'}]};
 window.inRange=d=>d==='2026-12-04';window.rangeLabel=()=> '今天';window.esc=s=>String(s??'');
 window.fmtCredit=n=>n.toFixed(2);window.fmtNum=n=>String(n);window.fmtMs=n=>String(n)+'ms';window.pcolor=()=> '#5b8def';
 window.hideChartTip=()=>{};window.showChartTip=()=>{};
});
const tooltip=fs.readFileSync(path.join(root,'chart_tooltips.js'),'utf8');
await page.addScriptTag({content:tooltip.slice(tooltip.indexOf('const chartTip ='),tooltip.indexOf("document.getElementById('chart-daily')"))});
for(const file of ['charts.js','chart_credits.js','chart_latency.js','overview.js'])await page.addScriptTag({content:fs.readFileSync(path.join(root,file),'utf8')});
await page.evaluate(()=>{renderCreditsBars();renderLatency();renderRoutingUsage();renderTrafficTrend();});
assert.equal(await page.locator('#chart-daily svg').count(),0);assert.equal(await page.locator('#chart-credits-daily svg').count(),0);
assert.equal(await page.locator('.overview-model-card').count(),1);
assert((await page.locator('.overview-credit-models').allTextContents()).some(x=>x.includes('账号级 / 未分配模型')));
await page.locator('[data-credit-provider="p"] summary').click();await page.evaluate(()=>renderCreditsBars());
assert(await page.locator('[data-credit-provider="p"]').evaluate(e=>e.open));
await page.evaluate(()=>openCreditsTrend());assert(await page.locator('#credits-trend-dialog').evaluate(e=>e.open));assert.equal(await page.locator('#chart-credits-daily svg').count(),1);
await page.locator('#chart-credits-daily .hitzone').hover();
assert(await page.locator('#credits-trend-dialog #chart-tip').isVisible(), 'trend tooltip must be inside modal top layer');
await page.keyboard.press('Escape');
await page.waitForTimeout(50);
assert.equal(await page.locator('body > #chart-tip').count(),1);
await page.evaluate(()=>{document.getElementById('overview-daily').open=true;renderTrafficTrend();});assert.equal(await page.locator('#chart-daily svg').count(),1);
// 标题栏必须有确定的布局与焦点样式，不能把 UA 的 summary 默认外观漏出来。
const summaryStyle=await page.locator('#overview-daily summary').evaluate(e=>{const s=getComputedStyle(e);return {display:s.display,border:s.borderTopWidth,outlineStyle:s.outlineStyle};});
assert.equal(summaryStyle.display,'flex');assert.equal(summaryStyle.border,'1px');assert.equal(summaryStyle.outlineStyle,'none');
// 图例是通道维度：零请求通道不出现，非零通道带当前范围的合计数。
assert.equal(await page.locator('#legend-daily [data-prov="zero"]').count(),0);
assert.equal(await page.locator('#legend-daily [data-prov="z"]').count(),0);
assert((await page.locator('#legend-daily [data-prov="p"]').textContent()).includes('6 次'));
assert.equal(await page.locator('#daily-fold-range').textContent(),'今天 · 10 次请求');
// 折叠时只更新轻量汇总，不计算 SVG；切范围后标题不能残留旧数字。
await page.evaluate(()=>{document.getElementById('overview-daily').open=false;});
await page.evaluate(()=>{window.inRange=d=>d==='2026-12-03';window.rangeLabel=()=> '昨天';renderTrafficTrend();});
assert.equal(await page.locator('#daily-fold-range').textContent(),'昨天 · 1 次请求');
assert.equal(await page.locator('#chart-daily svg').count(),1,'折叠时不得重算 SVG');
// 图例按钮不能命中文件末尾的全局金色按钮皮肤；active 样式必须可辨识。
await page.evaluate(()=>{window.inRange=d=>d==='2026-12-04';window.rangeLabel=()=> '今天';document.getElementById('overview-daily').open=true;renderTrafficTrend();});
const legendStyle=await page.locator('#legend-daily [data-prov="p"]').evaluate(e=>{const s=getComputedStyle(e);return {color:s.color,background:s.backgroundColor,border:s.borderTopColor,fontWeight:s.fontWeight};});
const allStyle=await page.locator('#legend-daily [data-prov=""]').evaluate(e=>{const s=getComputedStyle(e);return {color:s.color,background:s.backgroundColor,border:s.borderTopColor,fontWeight:s.fontWeight};});
assert.notDeepEqual(legendStyle,allStyle,'active 与普通图例必须有不同的计算样式');
assert.equal(legendStyle.fontWeight,'400');
await page.locator('#legend-daily [data-prov="p"]').click();
assert.equal(await page.evaluate(()=>DAILY_PROV),'p');
assert.equal(await page.locator('#chart-daily rect:not(.hitzone)').count(),1);
const heights=await page.locator('#chart-latency rect[fill="#5b8def"]').evaluateAll(es=>es.map(e=>+e.getAttribute('height')));
assert.equal(heights.length,2);assert(heights[0]>20 && heights[1]>heights[0],'outlier must not flatten second-level bar');
await page.evaluate(()=>{
 RANGE_MODELS=Array.from({length:10},(_,p)=>Array.from({length:20},(_,m)=>({provider:'p'+p,model:'m'+m,count:1,avg_ms:1000+m*1000}))).flat();
 renderLatency();
});
assert(await page.locator('[data-latency-provider]').evaluateAll(bars=>bars.every(bar=>{
 const p=bar.dataset.latencyProvider;
 const zone=document.querySelector(`#chart-latency .hitzone[data-p="${p}"]`);
 const x=+bar.getAttribute('x'),w=+bar.getAttribute('width');
 return x>=+zone.getAttribute('x') && x+w<=+zone.getAttribute('x') + +zone.getAttribute('width');
})), 'dense bars must stay inside their own provider hitzone');
for(const theme of ['dark','light']){await page.evaluate(t=>document.documentElement.dataset.theme=t,theme);await page.setViewportSize({width:420,height:900});assert(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth));}
console.log('offline overview interactions, lazy trends, aggregation and compressed scale OK');
}finally{await browser.close();}})().catch(e=>{console.error(e);process.exit(1)});
