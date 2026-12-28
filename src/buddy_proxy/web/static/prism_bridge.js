// Prism UI 组件桥。
//
// Prism 的浏览器产物是 ESM（`static/prism-*.js` 预打包好的 React / Base UI 运行时
// + 各组件入口），而 buddy-proxy 的界面脚本都是普通非模块脚本，所以这里做三件事：
//
// 1. 用动态 `import()` 按需加载组件模块，把 `mount*` 挂到 `window.prismUI` 上，
//    让非模块化的老代码也能用（`prismUI.mountSelect(...)`）；
// 2. 给原生 `<select>` 一个渐进增强的包装：调用方先给它填好 `<option>`，再交给
//    `prismUI.enhanceSelect(el)`。挂载失败（模块 404 / 不支持 import / 组件抛错）
//    就原地保留原生下拉，绝不把页面卡住；
// 3. 升级之后原生 `<select>` 仍是**唯一数据源**：`el.value` / `el.options` /
//    `querySelectorAll('select')` 照常工作，Prism 只是套在上面的一层皮肤。
//
// 主题：`data-prism-theme="dark"` 挂在 `<html>` 上（index.html 的骨架属性），
// portal 出去的弹层从 `<html>` 继承 token；`prism-bridge.css` 对齐 buddy-proxy 的
// 金黑 token（见 style.css 的 :root）。
//
// 该脚本必须在其余业务脚本**之前**加载（index.html 里排在第一个）：

const PRISM_ROOT = '/ui/';
const modules = Object.create(null);   // name → Promise<module>
const enhanced = new WeakSet();        // 已升级的原生 select（防重复包装）
const bootWaiters = [];                // 首屏绑定完成的等待者

function ui() {
  if (!window.prismUI) window.prismUI = {};
  return window.prismUI;
}

/** 动态加载一个 Prism 组件模块（相对 `/ui/`，文件名固定 `prism-<name>.js`）。 */
function loadModule(name) {
  if (modules[name]) return modules[name];
  const url = PRISM_ROOT + 'prism-' + name + '.js';
  // 预打包产物是一堆互相 import 的 chunk：弱网/重载时偶尔会有一次拉取失败，
  // 重试一次就能好（headless Chrome 直接 import 偶发「Failed to fetch
  // dynamically imported module」，同 URL 当场再 import 就 200）。只在真正
  // 失败时重试一次，成功后缓存，不重复请求。
  const load = () => import(url).catch(() => new Promise((resolve, reject) => {
    setTimeout(() => { import(url).then(resolve, reject); }, 250);
  }));
  modules[name] = load();
  return modules[name];
}

/**
 * 直接往容器里挂一个 Prism Select（调用方自管 DOM，不回读原生控件）。
 * 失败会抛错，由调用方决定退回原生控件。
 *
 * @param {HTMLElement} container
 * @param {{items: Array<{value:string,label:string,disabled?:boolean}>, value?: string,
 *          name?: string, disabled?: boolean, placeholder?: string,
 *          onValueChange?: (v: string|null) => void}} options
 * @returns {Promise<() => void>} 卸载函数
 */
async function mountSelect(container, options) {
  const mod = await loadModule('select');
  return mod.mountSelect(container, options);
}

/**
 * 把原生 `<select>` 原位升级成 Prism Select 皮肤。
 *
 * 读当前选项 → 在原位置之后插入 Prism 组件 → 原生 select 被 `hidden`；
 * 任一步抛错就恢复原生控件。用户选值会回写原生 select 并触发 `change`；
 * 老代码改 `innerHTML` 重填选项时 `MutationObserver` 会重挂；`el.value = x`
 * 通过访问器拦截后转发到 Prism 的受控 value。
 *
 * 注意：模块没到位时（`modules.select` 还是 Promise）先只登记、不动 DOM，
 * 等 `boot()` 的 then 里统一调用 `_mountNow` 再真正挂载——不能在模块到位前
 * 就 `el.hidden = true`，否则「加载失败」时页面会留下一个看不见也点不动的空壳。
 *
 * @param {HTMLSelectElement} el
 * @returns {boolean} 是否成功登记
 */
function enhanceSelect(el) {
  if (!el || el.tagName !== 'SELECT') return false;
  if (enhanced.has(el)) return true; // 幂等
  if (!el.parentNode) return false;
  enhanced.add(el);

  const state = {
    host: null,
    dispose: null,
    observer: null,
    flushTimer: null,
    failed: false,
    value: el.value,
    protoValue: Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value'),
  };

  const readItems = () => Array.from(el.options || []).map((o) => ({
    value: o.value,
    label: (o.textContent || o.value).trim(),
    disabled: !!o.disabled,
  }));

  const unmount = () => {
    try { if (state.dispose) state.dispose(); } catch (e) {}
    state.dispose = null;
    mountedKey = null;
    if (state.host) {
      try { state.host.innerHTML = ''; } catch (e) {}
      // 没有 Prism 控件时把外壳也撤掉，别留一个空 span 在页面里
      try { if (state.host.parentNode) state.host.remove(); } catch (e) {}
      state.host = null;
    }
  };

  const teardown = () => {
    try { if (state.observer) state.observer.disconnect(); } catch (e) {}
    state.observer = null;
    try { if (state.flushTimer !== null) clearTimeout(state.flushTimer); } catch (e) {}
    state.flushTimer = null;
    unmount();
    try { if (state.host) state.host.remove(); } catch (e) {}
    state.host = null;
    try { el.hidden = false; } catch (e) {}
    try { delete el.value; } catch (e) {} // 还原原型上的访问器
    try { delete el._prismSelect; } catch (e) {}
    enhanced.delete(el);
  };

  // 上一次真正挂载时的签名：items 内容 + 当前值 + disabled。
  // 同一个签名不再重挂——日志页 30 秒重绘都会走 refresh()，没变就不该重建
  // 一次 React root（每建一次 createRoot 都是白开销）。
  let mountedKey = null;

  const itemsKey = (items) => items.map((it) => `${it.value}\u0000${it.label}\u0000${it.disabled ? 1 : 0}`).join('\u0001');

  const mount = () => {
    if (state.failed) return;
    const mod = modules.select;
    // modules.select 是 loadModule 的 Promise；boot() 拿到 module 后覆写它，
    // 这里只认「已解析出 mountSelect 的对象」。
    if (!mod || typeof mod.mountSelect !== 'function') return; // 模块还没到位
    if (!el.parentNode) return;
    const items = readItems();
    if (!items.length) {
      // 没选项：拆掉 Prism 外壳、把原生 select 放回来（例如日志页清空重填）
      unmount();
      try { el.hidden = false; } catch (e) {}
      return;
    }
    const key = itemsKey(items) + '\u0002' + state.value + '\u0002' + (el.disabled ? 1 : 0);
    if (key === mountedKey && state.dispose) return; // 没变就不重挂
    try {
      unmount(); // 清掉上一次的 React root（同时会把旧 host 摘掉）
      // 每次挂载都保证 host 在文档里：上一次空选项可能已经把 host 拆了
      if (!state.host) {
        const host = document.createElement('span');
        host.className = 'prism-select-host';
        if (el.id) host.setAttribute('data-prism-select-for', el.id);
        el.parentNode.insertBefore(host, el.nextSibling);
        state.host = host;
      }
      // mountSelect 返回带 update() 的 handle：受控 value 在选中后要推回去，
      // 否则 Prism 显示的还是挂载时的旧选项（原生 select 值已变、显示没变）。
      state.dispose = mod.mountSelect(state.host, {
        items,
        value: state.value,
        name: el.name || undefined,
        disabled: !!el.disabled,
        placeholder: el.getAttribute('title') || undefined,
        onValueChange: (v) => {
          state.value = v == null ? '' : String(v);
          try {
            if (state.protoValue && state.protoValue.set) {
              state.protoValue.set.call(el, state.value);
            }
          } catch (e) {}
          // 把新值推进受控的 Prism Select（mountSelect 的 handle.update），
          // 不然显示停在旧标签上。没有 update 时退回重挂。
          try {
            if (state.dispose && typeof state.dispose.update === 'function') {
              state.dispose.update({ value: state.value });
              // update() 之后 mountedKey 也要同步：key 里含 state.value，不同步
              // 的话下一次 refresh()/MutationObserver 触发 mount() 时会误判
              // 成「变了」而多一次 dispose+重挂（trigger 被换掉、焦点丢）。
              mountedKey = itemsKey(items) + '\u0002' + state.value + '\u0002' + (el.disabled ? 1 : 0);
            } else {
              mount();
            }
          } catch (e) {}
          // 模拟一次原生 change，内联 onchange 属性的老代码照常触发
          try {
            if (typeof el.onchange === 'function') el.onchange.call(el, { target: el });
            else el.dispatchEvent(new Event('change', { bubbles: true }));
          } catch (e) {}
        },
      });
      mountedKey = key;
      el.hidden = true; // 挂上了才藏原生控件
    } catch (e) {
      state.failed = true;
      teardown();
    }
  };

  // 老代码 `el.value = 'x'`：写回原生 select 后同步 Prism 的受控 value
  try {
    Object.defineProperty(el, 'value', {
      configurable: true,
      get() { return state.protoValue ? state.protoValue.get.call(this) : ''; },
      set(v) {
        state.value = v == null ? '' : String(v);
        if (state.protoValue) state.protoValue.set.call(this, state.value);
        // 合并到微任务：一段初始化里连写几次 el.value 只重挂一次；
        // 签名没变时 mount() 自己会短路。
        if (state.flushTimer === null) {
          state.flushTimer = setTimeout(() => {
            state.flushTimer = null;
            mount();
          }, 0);
        }
      },
    });
  } catch (e) {}

  el._prismSelect = {
    refresh: () => { state.value = el.value; mount(); },
    destroy: teardown,
  };

  // options 变了（innerHTML 重填）就重挂
  try {
    state.observer = new MutationObserver(() => {
      state.value = el.value;
      mount();
    });
    state.observer.observe(el, { childList: true, subtree: true, characterData: true });
  } catch (e) {}

  mount(); // 模块到位就立刻挂；没到位则等 boot() 拿到 module 后 refresh
  return true;
}

/**
 * 通用挂载入口：按组件名加载对应的 Prism Browser 模块并调用 mountXxx。
 * 支持全部 27 个组件（与 Prism React 组件一一对应）。
 * 失败时 reject（由调用方决定回退原生控件），不会静默吞错。
 */
const MOUNT_EXPORTS = {
  'accordion': 'mountAccordion',
  'alert': 'mountAlert',
  'alert-dialog': 'mountAlertDialog',
  'avatar': 'mountAvatar',
  'badge': 'mountBadge',
  'button': 'mountButton',
  'card': 'mountCard',
  'checkbox': 'mountCheckbox',
  'dialog': 'mountDialog',
  'dropdown-menu': 'mountDropdownMenu',
  'input': 'mountInput',
  'kbd': 'mountKbd',
  'popover': 'mountPopover',
  'preview-card': 'mountPreviewCard',
  'progress': 'mountProgress',
  'radio-group': 'mountRadioGroup',
  'select': 'mountSelect',
  'separator': 'mountSeparator',
  'slider': 'mountSlider',
  'spinner': 'mountSpinner',
  'switch': 'mountSwitch',
  'tabs': 'mountTabs',
  'text-field': 'mountTextField',
  'textarea': 'mountTextarea',
  'toggle': 'mountToggle',
  'toggle-group': 'mountToggleGroup',
  'tooltip': 'mountTooltip',
};

function mountPrismComponent(name, container, options) {
  const fnName = MOUNT_EXPORTS[name];
  if (!fnName) return Promise.reject(new Error('未知的 Prism 组件：' + name));
  return loadModule(name).then((mod) => {
    if (typeof mod[fnName] !== 'function') throw new Error('Prism 模块缺少导出：' + fnName);
    return mod[fnName](container, options || {});
  });
}

/** 启动：加载 select 模块，给首屏的 `[data-prism-select]` 补挂。 */
function boot() {
  const p = ui();
  p.enhanceSelect = enhanceSelect;
  p.mountSelect = mountSelect;
  p.mount = mountPrismComponent;
  p.components = Object.keys(MOUNT_EXPORTS);
  for (const name of Object.keys(MOUNT_EXPORTS)) {
    const propName = MOUNT_EXPORTS[name]; // e.g. mountDropdownMenu / mountTextField
    p[propName] = (container, options) => mountPrismComponent(name, container, options);
  }
  p.load = loadModule;
  p.ready = loadModule('select')
    .then((mod) => {
      modules.select = mod; // 从 Promise 换成已解析的 module（mount() 只认后者）
      // 模块到位后才真正挂载首屏 select（enhanceSelect 在模块到位前只登记，
      // 不会藏掉原生控件）。已经登记过的这里再 refresh 一次补挂。
      document.querySelectorAll('select[data-prism-select]').forEach((el) => {
        if (!el._prismSelect) {
          enhanceSelect(el); // mount() 在模块到位后立刻挂上
        } else {
          try { el._prismSelect.refresh(); } catch (e) {}
        }
      });
      return true;
    })
    .catch((err) => {
      if (window.console && console.warn) console.warn('[prism] select 模块加载失败：', err);
      p.failed = String((err && err.message) || err);
      return false;
    })
    .finally(() => {
      bootWaiters.splice(0).forEach((fn) => { try { fn(p); } catch (e) {} });
    });
  return p.ready;
}

/** 等首屏 Prism 绑定完成（脚本在模块就绪前调用也能安全 await）。 */
function prismReady() {
  const p = ui();
  if (p.ready) return p.ready;
  return new Promise((resolve) => { bootWaiters.push(resolve); });
}

ui();
window.prismUI.prismReady = prismReady;
boot();
