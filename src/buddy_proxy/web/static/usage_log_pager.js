// ---- 官方消耗明细弹窗的共用分页条 ----
// 三个通道只负责传自己的跳页回调；布局和点击尺寸在这里统一，避免某个
// 通道单独加按钮后又把 620px 弹窗撑开。cursor 分页没有总页数，只传前后动作。
// 关闭不在这里画：所有弹窗共用 index.html 骨架里右上角那个 ×。
'use strict';

function renderUsageLogPager(foot, opts) {
  // 没有数据时（opts 为 null）底部整块留空——以前这里塞一个「关闭」，现在
  // 关闭统一在右上角，底部再放一个就是两个入口。
  if (!opts) {
    foot.innerHTML = '';
    return;
  }
  const {page, pages, prevDisabled, nextDisabled, prevAction, nextAction,
         onPage, summary, pageLabel, onRefresh} = opts;
  // 刷新按钮：弹窗开着不动时数据会过期（后台还在跑、别处刚消耗），给个就地重取
  // 当前页的入口，省得关掉重开、重新翻到原来那页。
  const refresh = onRefresh
    ? `<button type="button" class="ghost log-pager-refresh" title="刷新当前页"` +
      ` aria-label="刷新" onclick="${onRefresh()}">刷新</button>`
    : '';
  const button = (label, action, disabled, cls, aria) =>
    `<button type="button" class="${cls}"${disabled ? ' disabled' : ''}` +
    ` aria-label="${aria}" title="${aria}" onclick="${action()}">${label}</button>`;
  const prev = button('‹', prevAction, prevDisabled, 'ghost log-pager-arrow', '上一页');
  const next = button('›', nextAction, nextDisabled, 'ghost log-pager-arrow', '下一页');
  let numbers = '';
  if (pages > 1) {
    const nums = [];
    const add = n => { if (n >= 1 && n <= pages && nums.indexOf(n) < 0) nums.push(n); };
    [1, 2, pages - 1, pages, page - 1, page, page + 1].forEach(add);
    nums.sort((a, b) => a - b);
    numbers = nums.map((n, i) =>
      (i && nums[i] - nums[i - 1] > 1 ? '<span class="muted log-pager-gap">…</span>' : '') +
      `<button type="button" class="${n === page ? 'primary' : 'ghost'}"` +
      `${n === page ? ' aria-current="page"' : ''} aria-label="第 ${n} 页" ` +
      `title="第 ${n} 页" onclick="${onPage(n)}">${n}</button>`
    ).join('');
  } else if (pageLabel) {
    numbers = `<span class="muted log-pager-page-label">${pageLabel}</span>`;
  }
  // 一行三段：摘要靠左、页码居中、刷新靠右。不要拆成两个 div——拆开时页码独占
  // 一行、按钮另起一行，弹窗底部空出一整条（用户截图反馈过）。
  // 页码用绝对定位居中，左右两段宽度不同也不会把页码挤偏。
  foot.innerHTML =
    '<div class="log-pager">' +
      `<div class="log-pager-row">` +
        `<span class="muted log-pager-summary">${summary || ''}</span>` +
        `<div class="log-pager-nav" role="navigation" aria-label="明细分页">${prev}${numbers}${next}</div>` +
        `<span class="log-pager-tail">${refresh}</span>` +
      `</div>` +
    '</div>';
}
