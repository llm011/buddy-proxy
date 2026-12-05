// ---- 官方消耗明细弹窗的共用分页条 ----
// 三个通道只负责传自己的跳页回调；布局和点击尺寸在这里统一，避免某个
// 通道单独加按钮后又把 620px 弹窗撑开。cursor 分页没有总页数，只传前后动作。
'use strict';

function renderUsageLogPager(foot, opts) {
  const close = '<button type="button" class="ghost log-pager-close" onclick="closeModal()">关闭</button>';
  if (!opts) {
    foot.innerHTML = `<div class="log-pager log-pager-close-only">${close}</div>`;
    return;
  }
  const {page, pages, prevDisabled, nextDisabled, prevAction, nextAction,
         onPage, summary, pageLabel} = opts;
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
  foot.innerHTML =
    '<div class="log-pager">' +
      `<div class="log-pager-nav" role="navigation" aria-label="明细分页">${prev}${numbers}${next}</div>` +
      `<div class="log-pager-row">${summary ? `<span class="muted log-pager-summary">${summary}</span>` : '<span></span>'}${close}</div>` +
    '</div>';
}
