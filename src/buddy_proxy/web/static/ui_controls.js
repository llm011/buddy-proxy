// Prism Switch / Checkbox 适配层。
//
// Prism 的 mountSwitch / mountCheckbox 由 prism_bridge.js 挂在 window.prismUI
// 上（见 feat/prism-27-mounts）。本文件不直接依赖它们存在——bridge 还没合入、
// 或组件模块加载失败时，自动退回 `prism-ui.css` 里那套同款 class 的原生控件
// 外壳，页面照常渲染、点击照常工作，不会白屏或丢事件。
//
// 用法（业务代码只认这两个函数）：
//
//   const ctl = renderPrismSwitch(host, {
//     checked, onChange: (next) => {...},   // 或 defaultChecked（非受控）
//     label: '',                            // Prism 组件的 label 文案（外置时留空）
//     disabled, ariaLabel, className,
//   });
//   ctl.checked / ctl.setChecked(v) / ctl.setDisabled(v) / ctl.destroy();
//
// 设计要点：
// - host 是 Prism 挂载的容器（React root 渲染在里面）；调用方不得往 host
//   里写 innerHTML。外置的标签/提示放 host 外面（`<label class="ui-ctl-row">`）。
// - 退回原生控件时也模拟 Prism 的 DOM 结构（`<label class="prism-switch">`
//   / `<label class="prism-inline">`），两种路径的视觉与点击行为完全一致。
// - 挂载是异步的：Prism 路径 await mountSwitch/mountCheckbox 拿到卸载函数；
//   host 被移除或 destroy() 之后到达的卸载函数立刻执行，不泄漏 React root。
// - 同一 host 只保留一个挂载：重复调用先销毁旧的。
// - Prism 的 mountSwitch/mountCheckbox 把 checked/disabled 当**受控 prop**：
//   只挂一次、之后改传参不会生效（React 会把 input.checked 强制回挂载时的
//   值，第二次点击也不会再触发 onCheckedChange）。所以每次用户切换、外部
//   setChecked/setDisabled 之后都要 remount 一次，把新值作为挂载参数传进去。

(function initUiControls() {
  if (typeof window === 'undefined') return;
  if (window.uiControls) return;

  const mounted = new WeakMap();   // host → { destroy }

  function prismBridge() {
    return window.prismUI || null;
  }

  function prismMountFn(kind) {
    const p = prismBridge();
    if (!p) return null;
    const fn = kind === 'switch' ? p['mountSwitch'] : p['mountCheckbox'];
    return typeof fn === 'function' ? fn.bind(p) : null;
  }

  function waitReady() {
    const p = prismBridge();
    if (!p || typeof p.prismReady !== 'function') return Promise.resolve();
    try { return Promise.resolve(p.prismReady()).catch(() => {}); } catch (e) { return Promise.resolve(); }
  }

  function escapeHtml(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[c]));
  }

  function attr(name, value) {
    return value ? ` ${name}="${escapeHtml(value)}"` : '';
  }

  // ---- 原生外壳（fallback）：与 Prism 组件同款 class，样式来自 prism-ui.css ----

  function nativeSwitchHtml(o, st) {
    const label = o.label ? `<span class="prism-switch__label">${escapeHtml(o.label)}</span>` : '';
    return (
      `<label class="prism-switch${o.className ? ' ' + escapeHtml(o.className) : ''}"${o.disabled ? ' data-disabled="true"' : ''}>` +
        `<input type="checkbox" role="switch" class="prism-switch__input"${st.checked ? ' checked' : ''}` +
          `${o.disabled ? ' disabled' : ''}${attr('aria-label', o.ariaLabel)}${attr('name', o.name)}>` +
        `<span class="prism-switch__track" aria-hidden="true"><span class="prism-switch__thumb"></span></span>` +
        label +
      `</label>`
    );
  }

  function nativeCheckboxHtml(o, st) {
    const label = o.label ? `<span class="prism-checkbox-label">${escapeHtml(o.label)}</span>` : '';
    return (
      `<label class="prism-inline${o.className ? ' ' + escapeHtml(o.className) : ''}"${attr('title', o.title)}>` +
        `<input type="checkbox" class="prism-checkbox-input"${st.checked ? ' checked' : ''}` +
          `${o.disabled ? ' disabled' : ''}${attr('aria-label', o.ariaLabel)}${attr('name', o.name)}>` +
        `<span class="prism-checkbox-visual" aria-hidden="true">${st.checked ? '✓' : ''}</span>` +
        label +
      `</label>`
    );
  }

  function mountControl(kind, host, opts) {
    if (!host) {
      const noop = () => {};
      return { kind, host: null, isPrism: false, checked: false, setChecked: noop, setDisabled: noop, destroy: noop };
    }
    disposeExisting(host);
    const o = opts || {};
    const st = {
      checked: o.checked !== undefined ? !!o.checked : !!o.defaultChecked,
      disabled: !!o.disabled,
      prism: false,
      destroyed: false,
      unmount: null,
      native: null,
    };
    const onChange = typeof o.onChange === 'function' ? o.onChange : null;
    const setFromUser = (next) => {
      const val = kind === 'checkbox' ? next === true : next === true;
      if (st.checked === val) return;
      st.checked = val;
      // Prism 的 mountSwitch/mountCheckbox 里 checked 是受控 prop：React 会把
      // input 的 checked 强制回挂载时的布尔值，UI 不会跟着点击动，第二次点击
      // 也不会再触发 onChange。必须在状态变化后重挂一次，把新的 checked 传进去。
      if (st.prism) remountPrism();
      if (onChange) onChange(val);
    };

    // 销毁当前 Prism root 再挂一次（新的 checked/disabled 作为受控 prop）。
    const remountPrism = () => {
      if (st.destroyed || !st.prism) return;
      const fn = prismMountFn(kind);
      if (!fn) return;
      try { if (st.unmount) st.unmount(); } catch (e) {}
      st.unmount = null;
      st.prism = false;
      mountPrism(fn).then((ok) => { if (!ok && !st.destroyed) renderNative(); });
    };

    const record = {
      destroy() {
        st.destroyed = true;
        const fn = st.unmount;
        st.unmount = null;
        try { if (fn) fn(); } catch (e) {}
      },
    };
    mounted.set(host, record);

    const renderNative = () => {
      if (st.destroyed) return;
      st.prism = false;
      st.unmount = null;
      host.innerHTML = kind === 'switch' ? nativeSwitchHtml(o, st) : nativeCheckboxHtml(o, st);
      const input = host.querySelector('input[type="checkbox"]');
      st.native = input;
      if (input) {
        st.checked = !!input.checked;
        input.addEventListener('change', (e) => setFromUser(!!e.target.checked));
      }
    };

    const prismOptions = (checked) => ({
      label: o.label || '',
      checked,
      disabled: st.disabled,
      name: o.name || undefined,
      onCheckedChange: (next) => setFromUser(next),
    });

    const applyNativeChecked = () => {
      if (st.native) st.native.checked = st.checked;
      const box = host.querySelector('.prism-checkbox-visual');
      if (box) box.textContent = st.checked ? '✓' : '';
    };

    // 在 host 里挂 Prism 组件；返回 Promise<boolean>（是否成功挂上）
    const mountPrism = (fn) => Promise.resolve()
      .then(() => fn(host, prismOptions(st.checked)))
      .then((unmount) => {
        // host 被从 DOM 移除或已 destroy：到达的卸载函数立刻执行，不泄漏 root。
        if (st.destroyed || host.isConnected === false) {
          try { if (typeof unmount === 'function') unmount(); } catch (e) {}
          return false;
        }
        st.prism = true;
        st.unmount = typeof unmount === 'function' ? unmount : null;
        return true;
      })
      .catch(() => false);

    const usePrismNow = () => {
      const fn = prismMountFn(kind);
      if (!fn) return false;
      try { host.innerHTML = ''; } catch (e) {}
      mountPrism(fn).then((ok) => { if (!ok && !st.destroyed) renderNative(); });
      return true;
    };

    // 首屏：能马上用 Prism 就马上用；否则先渲染原生外壳（立刻可交互），
    // bridge 就绪后再升级。upgrade 只做一次，避免 waitReady 重复触发。
    if (o.prism !== false && !usePrismNow()) {
      renderNative();
      if (o.prism !== false) {
        waitReady().then(() => {
          if (st.destroyed || st.prism) return;
          if (prismMountFn(kind)) usePrismNow();
        });
      }
    } else if (o.prism === false) {
      renderNative();
    }

    const ctl = {
      kind,
      host,
      get isPrism() { return st.prism; },
      get checked() { return st.checked; },
      get disabled() { return st.disabled; },
      /** 模拟一次用户点击（外置文字/整行点击用）。 */
      toggle() {
        if (st.disabled) return;
        const input = host.querySelector('input[type="checkbox"]');
        if (input) { try { input.click(); } catch (e) {} return; }
        const root = host.querySelector('[role="checkbox"],[role="switch"]');
        if (root) { try { root.click(); } catch (e) {} }
      },
      setChecked(next) {
        const val = !!next;
        st.checked = val;
        o.checked = val;
        if (st.prism) {
          // Prism wrapper 的 checked 是受控 prop：改值只能重挂一次。
          remountPrism();
          return;
        }
        applyNativeChecked();
      },
      setDisabled(next) {
        const val = !!next;
        if (st.disabled === val) return;
        st.disabled = val;
        o.disabled = st.disabled;
        if (!st.prism) {
          if (st.native) st.native.disabled = st.disabled;
          return;
        }
        // Prism 组件的 disabled 是挂载参数（非受控），改值只能重挂一次。
        remountPrism();
      },
      destroy() {
        if (st.destroyed) return;
        record.destroy();
        mounted.delete(host);
      },
    };
    host._uiCtl = ctl;
    return ctl;
  }

  function disposeExisting(host) {
    const rec = mounted.get(host);
    if (!rec) return;
    mounted.delete(host);
    try { rec.destroy(); } catch (e) {}
  }

  function renderPrismSwitch(host, opts) {
    return mountControl('switch', host, opts);
  }

  function renderPrismCheckbox(host, opts) {
    return mountControl('checkbox', host, opts);
  }

  window.uiControls = {
    renderPrismSwitch,
    renderPrismCheckbox,
    prismSwitch: renderPrismSwitch,
    prismCheckbox: renderPrismCheckbox,
  };
  // 顶层别名，业务代码里可以直接 renderPrismSwitch(...)
  window.renderPrismSwitch = renderPrismSwitch;
  window.renderPrismCheckbox = renderPrismCheckbox;
})();
