"""AGY Safe 授权登录弹窗的 node 桩测试。

盯住弹窗的完整状态机：打开即开始登录（不要求先填别名）、加载态、紧凑面板、
复制登录链接、打开浏览器、Enter / 「继续」提交、取消/关闭清理后端会话、XSS 链接守卫。
"""

from __future__ import annotations

import pathlib
import shutil
import subprocess

import pytest

_STATIC = pathlib.Path(__file__).resolve().parents[1] / "src/buddy_proxy/web/static"
JS_PATH = _STATIC / "benefits_agy_safe.js"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="需要 node 跑 AGY Safe 弹窗 JS（CI 有，本机可选）"
)


def _run(script: str) -> dict:
    src = JS_PATH.read_text(encoding="utf-8")
    stub = """
let __els = {};
function __cls() {
  return { _s: new Set(),
    add(c) { this._s.add(c); }, remove(...cs) { cs.forEach(c => this._s.delete(c)); },
    contains(c) { return this._s.has(c); } };
}
function __el(id) {
  if (!__els[id]) __els[id] = { id, textContent: '', innerHTML: '', value: '', classList: __cls(),
    focus() { __focused = id; }, select() {} };
  return __els[id];
}
let __focused = null;
globalThis.__calls = [];
globalThis.__toasts = [];
globalThis.__closed = 0;
globalThis.__opened = [];
globalThis.__copied = [];
globalThis.esc = s => String(s ?? '')
  .replace(/&/g, '&amp;').replace(/</g, '&lt;')
  .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
globalThis.toast = (msg, err) => { __toasts.push([msg, !!err]); };
globalThis.setModalFoot = html => { __el('modal-foot').innerHTML = html || ''; };
globalThis.closeModal = () => { __closed++; __el('overlay').classList.remove('show'); return 'closed'; };
globalThis.document = {
  getElementById(id) { return __el(id); },
  querySelector() { return null; },
  querySelectorAll() { return []; },
};
globalThis.window = { open: (...args) => { __opened.push(args); return {}; } };
const __clip = { text: null, fail: false, async writeText(t) {
  if (this.fail) throw new Error('denied');
  this.text = t;
  __copied.push(t);
} };
Object.defineProperty(globalThis, 'navigator', { value: { clipboard: __clip }, configurable: true });
globalThis.__clip = __clip;
globalThis.__state = () => ({
  session: typeof AGY_SAFE_LOGIN_SESSION === 'undefined' ? 'undef' : AGY_SAFE_LOGIN_SESSION,
  url: typeof AGY_SAFE_AUTH_URL === 'undefined' ? 'undef' : AGY_SAFE_AUTH_URL,
  title: __el('modal-title').textContent,
  body: __el('modal-body').innerHTML,
  foot: __el('modal-foot').innerHTML,
  overlay: __el('overlay').classList.contains('show'),
  focused: __focused,
  closed: __closed,
  toasts: __toasts.map(t => [...t]),
  calls: __calls.map(c => [c[0], c[1] ? {...c[1]} : c[1]]),
  opened: __opened.map(a => [...a]),
  copied: [...__copied],
});
globalThis.__reset = () => {
  __els = {}; __focused = null;
  globalThis.__calls = []; globalThis.__toasts = [];
  globalThis.__closed = 0; globalThis.__opened = []; globalThis.__copied = [];
};
"""
    out = subprocess.check_output(["node", "-e", stub + src + "\n" + script], text=True)
    import json

    return json.loads(out.strip().splitlines()[-1])


_AUTH = "https://accounts.google.com/o/oauth2/v2/auth?client_id=x&state=1"


def test_open_shows_loading_then_compact_panel_without_alias_prompt():
    res = _run(
        """
globalThis.__apiReply = async (url) => {
  if (url.endsWith('/login/start')) return { session_id: 'sess-1', auth_url: %r,
    fallback_cmd: 'agy --no-server login --no-browser' };
  throw new Error('unexpected ' + url);
};
globalThis.api = (url, opts) => {
  __calls.push([url, opts && opts.body ? JSON.parse(opts.body) : null]);
  return __apiReply(url, opts);
};
(async () => {
  const p = agySafeOpenAddModal();
  // 同步阶段必须先进入加载态并亮出弹窗，不等网络
  const loading = __state();
  await p;
  const ready = __state();
  console.log(JSON.stringify({ loading, ready }));
})();
""" % _AUTH
    )
    loading = res["loading"]
    assert loading["overlay"] is True
    assert "正在获取授权链接" in loading["body"]
    assert "agysafe-spin" in loading["body"]
    assert loading["session"] is None
    # 打开即发登录请求，不再先弹别名表单
    assert loading["calls"] == [
        ["/ui/api/agy-safe/accounts/login/start", {}]
    ]
    assert "agysafe-alias-input" not in loading["body"]

    ready = res["ready"]
    assert ready["overlay"] is True
    assert ready["title"] == ""  # 标题渲染在紧凑头像行里，避免与骨架 h3 重复
    assert "AGY Safe 授权登录" in ready["body"]
    assert "在浏览器中完成登录，然后粘贴授权码" in ready["body"]
    assert "agysafe-spin" in ready["body"]
    assert 'placeholder="粘贴授权码或回调 URL"' in ready["body"]
    assert ">继续<" in ready["body"]
    assert "复制登录链接" in ready["body"]
    assert "打开浏览器" in ready["body"]
    assert 'id="agysafe-auth-url"' not in ready["body"]
    assert _AUTH not in ready["body"]  # 不再把整条超长 URL 铺在弹窗里
    assert '<details class="agysafe-advanced"' in ready['body']
    assert "agy --no-server login --no-browser" in ready["body"]
    assert ready["focused"] == "agysafe-code-input"
    assert ready["session"] == "sess-1"
    assert ready["url"] == _AUTH
    assert ready["foot"].count("agySafeCancelLogin()") == 1


def test_copy_link_opens_browser_and_submits_with_enter_or_button():
    res = _run(
        """
globalThis.__apiReply = async (url) => {
  if (url.endsWith('/login/start')) return { session_id: 'sess-1', auth_url: %r };
  if (url.endsWith('/login/submit')) return { accounts: [{ index: 1, alias: 'x' }] };
  if (url.endsWith('/login/cancel')) return { ok: true };
  throw new Error('unexpected ' + url);
};
globalThis.api = (url, opts) => {
  __calls.push([url, opts && opts.body ? JSON.parse(opts.body) : null]);
  return __apiReply(url, opts);
};
globalThis.renderAgySafePanel = () => { __rendered = (globalThis.__rendered || 0) + 1; };
globalThis.refreshProviderQuota = (p) => { globalThis.__refreshed = p; };
(async () => {
  await agySafeStartLogin(null);
  const copyOk = await agySafeCopyAuthLink();
  const afterCopy = __state();
  const openOk = agySafeOpenAuthLink();
  const afterOpen = __state();

  __el('agysafe-code-input').value = '  auth-code-123  ';
  let prevented = false;
  await agySafeCodeKeydown({ key: 'Enter', preventDefault() { prevented = true; } });
  const afterEnter = __state();
  const rendered = globalThis.__rendered || 0;
  const refreshed = globalThis.__refreshed;

  // 再开一轮，验证「继续」按钮同一个提交函数，且空白输入只提示不发请求
  globalThis.__reset();
  await agySafeStartLogin('acct-9');
  const startBody = __calls[0];
  __el('agysafe-code-input').value = '   ';
  await agySafeSubmitCode();
  const blank = __state();
  __el('agysafe-code-input').value = 'code-2';
  await agySafeSubmitCode();
  const afterButton = __state();
  console.log(JSON.stringify({ copyOk, afterCopy, openOk, afterOpen, prevented,
    afterEnter, rendered, refreshed, startBody, blank, afterButton }));
})();
""" % _AUTH
    )
    assert res["copyOk"] is True
    assert res["afterCopy"]["copied"] == [_AUTH]
    assert res["afterCopy"]["opened"] == []  # 复制只复制，不偷偷开标签页
    assert "已复制" in res["afterCopy"]["toasts"][-1][0]
    assert res["afterCopy"]["toasts"][-1][1] is False
    assert res["openOk"] is True
    assert res["afterOpen"]["opened"] == [[_AUTH, "_blank", "noopener,noreferrer"]]

    assert res["prevented"] is True
    assert res["afterEnter"]["session"] is None
    assert res["afterEnter"]["closed"] == 1
    assert res["afterEnter"]["overlay"] is False
    assert res["rendered"] == 1
    assert res["refreshed"] == "agy-safe"
    assert res["afterEnter"]["calls"][-1] == [
        "/ui/api/agy-safe/accounts/login/submit",
        {"session_id": "sess-1", "code": "auth-code-123"},
    ]
    # 成功提交不应再调 cancel
    assert all(not c[0].endswith("/login/cancel") for c in res["afterEnter"]["calls"])
    assert "登录成功" in res["afterEnter"]["toasts"][-1][0]

    assert res["startBody"] == [
        "/ui/api/agy-safe/accounts/login/start", {"id": "acct-9"}
    ]
    # 空白输入：toast 错误，不提交
    assert res["blank"]["session"] == "sess-1"
    assert "请粘贴授权码或回调 URL" in res["blank"]["toasts"][-1][0]
    assert res["blank"]["toasts"][-1][1] is True
    assert res["blank"]["calls"] == [
        ["/ui/api/agy-safe/accounts/login/start", {"id": "acct-9"}]
    ]
    assert res["afterButton"]["session"] is None
    assert res["afterButton"]["calls"][-1] == [
        "/ui/api/agy-safe/accounts/login/submit",
        {"session_id": "sess-1", "code": "code-2"},
    ]


def test_cancel_and_global_close_paths_cancel_backend_session_and_restore_close_modal():
    res = _run(
        """
globalThis.__apiReply = async (url) => {
  if (url.endsWith('/login/start')) return { session_id: 'sess-close', auth_url: %r };
  if (url.endsWith('/login/cancel')) return { ok: true };
  throw new Error('unexpected ' + url);
};
globalThis.api = (url, opts) => {
  __calls.push([url, opts && opts.body ? JSON.parse(opts.body) : null]);
  return __apiReply(url, opts);
};
const origClose = globalThis.closeModal;
(async () => {
  // 1) 取消按钮 -> agySafeCancelLogin
  await agySafeStartLogin(null);
  await agySafeCancelLogin();
  const afterCancel = __state();
  const restoredAfterCancel = globalThis.closeModal === origClose;

  // 2) 右上角 × / 遮罩 / Esc 都是直接调全局 closeModal()
  await agySafeStartLogin(null);
  __calls = [];
  __closed = 0;
  globalThis.closeModal();
  const afterGlobalClose = __state();
  const restoredAfterGlobal = globalThis.closeModal === origClose;

  // 3) 取消流程里后端 cancel 失败也不能卡住关窗
  await agySafeStartLogin(null);
  __calls = [];
  __closed = 0;
  globalThis.api = () => Promise.reject(new Error('cancel boom'));
  await agySafeCancelLogin();
  const afterCancelFail = __state();

  // 4) 加载中关闭：迟到的 start 响应要立即补 cancel，且不能再改已关闭的弹窗
  globalThis.api = (url, opts) => {
    __calls.push([url, opts && opts.body ? JSON.parse(opts.body) : null]);
    if (url.endsWith('/login/start')) {
      return new Promise(resolve => { globalThis.__resolveStart = resolve; });
    }
    return Promise.resolve({ ok: true });
  };
  const pending = agySafeStartLogin(null);
  __el('modal-body').innerHTML = 'loading-sentinel';
  globalThis.closeModal();
  globalThis.__resolveStart({ session_id: 'sess-late', auth_url: %r });
  await pending;
  await Promise.resolve();
  const afterLate = __state();
  console.log(JSON.stringify({ afterCancel, restoredAfterCancel, afterGlobalClose,
    restoredAfterGlobal, afterCancelFail, afterLate, origCloseIsFn: typeof origClose === 'function' }));
})();
""" % (_AUTH, _AUTH)
    )
    assert res["afterCancel"]["session"] is None
    assert res["afterCancel"]["closed"] == 1
    assert res["afterCancel"]["overlay"] is False
    assert ["/ui/api/agy-safe/accounts/login/cancel", {"session_id": "sess-close"}] in res["afterCancel"]["calls"]
    assert res["restoredAfterCancel"] is True

    assert res["afterGlobalClose"]["session"] is None
    assert res["afterGlobalClose"]["closed"] == 1
    assert res["afterGlobalClose"]["overlay"] is False
    assert ["/ui/api/agy-safe/accounts/login/cancel", {"session_id": "sess-close"}] in res["afterGlobalClose"]["calls"]
    assert res["restoredAfterGlobal"] is True

    assert res["afterCancelFail"]["closed"] == 1
    assert res["afterCancelFail"]["overlay"] is False
    assert res["origCloseIsFn"] is True

    # 加载中关闭后，迟到的会话被 cancel 掉，不会把弹窗内容重新写回
    assert res["afterLate"]["body"] == "loading-sentinel"
    assert ["/ui/api/agy-safe/accounts/login/cancel", {"session_id": "sess-late"}] in res["afterLate"]["calls"]


def test_copy_link_falls_back_to_textarea_when_clipboard_api_unavailable():
    res = _run(
        """
globalThis.__toasts = [];
let __copiedFallback = null;
Object.defineProperty(globalThis, 'navigator', { value: {}, configurable: true });
globalThis.document = {
  getElementById(id) { return __el(id); },
  createElement(tag) {
    return { tag, value: '', style: {}, select() { __copiedFallback = this.value; } };
  },
  body: { appendChild() {}, removeChild() {} },
  execCommand(cmd) { __execCmd = cmd; return true; },
};
globalThis.api = async () => ({ session_id: 'sess-fb',
  auth_url: 'https://accounts.google.com/o/oauth2/v2/auth?state=fallback' });
(async () => {
  await agySafeStartLogin(null);
  const ok = await agySafeCopyAuthLink();
  console.log(JSON.stringify({ ok, copied: __copiedFallback, cmd: __execCmd,
    toasts: __toasts, overlay: __el('overlay').classList.contains('show') }));
})();
"""
    )
    assert res["ok"] is True
    assert res["copied"] == "https://accounts.google.com/o/oauth2/v2/auth?state=fallback"
    assert res["cmd"] == "copy"
    assert res["toasts"][-1][0] == "已复制登录链接"
    assert res["overlay"] is True


def test_unsafe_auth_url_never_opens_or_copies():
    res = _run(
        """
globalThis.api = async (url, opts) => {
  __calls.push([url, opts && opts.body ? JSON.parse(opts.body) : null]);
  if (url.endsWith('/login/start')) return { session_id: 'sess-xss', auth_url: 'javascript:alert(1)' };
  return { ok: true };
};
(async () => {
  await agySafeStartLogin(null);
  const ready = __state();
  const openOk = agySafeOpenAuthLink();
  const copyOk = await agySafeCopyAuthLink();
  await agySafeCancelLogin();
  console.log(JSON.stringify({ ready, openOk, copyOk, final: __state() }));
})();
"""
    )
    ready = res["ready"]
    assert "javascript:" not in ready["body"]
    assert 'id="agysafe-auth-url"' not in ready["body"]
    assert res["openOk"] is False
    assert res["copyOk"] is False
    assert res["ready"]["opened"] == []
    assert res["ready"]["copied"] == []
    assert any("无效" in t[0] for t in res["final"]["toasts"])
    assert res["final"]["opened"] == []
    assert res["final"]["copied"] == []
    # 取消仍会清理这个 session
    assert ["/ui/api/agy-safe/accounts/login/cancel", {"session_id": "sess-xss"}] in res["final"]["calls"]


def test_start_failure_renders_error_and_closes_without_cancel_request():
    res = _run(
        """
globalThis.api = async (url) => {
  __calls.push([url]);
  if (url.endsWith('/login/start')) throw new Error('<script>x</script>');
  return { ok: true };
};
(async () => {
  await agySafeStartLogin(null);
  const failed = __state();
  await agySafeCancelLogin();
  const closed = __state();
  console.log(JSON.stringify({ failed, closed }));
})();
"""
    )
    assert "启动登录失败" in res["failed"]["body"]
    assert "<script>" not in res["failed"]["body"]
    assert "&lt;script&gt;" in res["failed"]["body"]
    assert res["failed"]["overlay"] is True
    assert res["failed"]["session"] is None
    assert res["closed"]["closed"] == 1
    assert res["closed"]["overlay"] is False
    assert all(not c[0].endswith("/login/cancel") for c in res["closed"]["calls"])


def test_tier_badge_renders_only_when_set_and_summary_sep_is_symmetric():
    res = _run(
        """
globalThis.BENEFITS = {
  providers: [{
    id: 'agy-safe',
    quota: {
      items: [
        { label: 'AGY-Safe #1 · Gemini Models', group: 'Gemini Models', window: 'weekly', remaining: 73, total: 100 },
        { label: 'AGY-Safe #1 · Gemini Models · 5小时', group: 'Gemini Models', window: '5h', remaining: 91, total: 100 },
      ],
    },
  }],
};
globalThis.DISABLED_ACCOUNTS = [];
globalThis.quotaItemsHtml = () => '';
globalThis.acctMoveButtons = () => '';
globalThis.acctToolbar = (_p, o) => (o && o.buttons) || '';
globalThis.quotaProviderFold = () => ({ badge: '', bodyStart: '', bodyEnd: '', toggle: '' });
globalThis.providerSessionRotationToggle = () => '';
globalThis.quotaHeaderIconButton = () => '';
globalThis.providerRefreshButton = () => '';
globalThis.api = async () => ({ accounts: AGY_SAFE_ACCTS });

AGY_SAFE_ACCTS = [
  { id: 'p-1', index: 1, alias: '', email: 'pro@example.com', last_login_ok: true, tier: 'Google AI Pro', tier_id: 'g1-pro-tier', tier_label: 'Pro' },
  { id: 'p-2', index: 2, alias: '', email: 'ultra@example.com', last_login_ok: true, tier: 'Google AI Ultra', tier_id: 'g1-ultra-tier', tier_label: 'Ultra' },
  { id: 'p-3', index: 3, alias: '', email: 'none@example.com', last_login_ok: true, tier: '', tier_id: '', tier_label: '' },
];
renderAgySafePanel();
const html = __el('agy-safe-panel').innerHTML;
console.log(JSON.stringify({
  html,
  badgeCount: (html.match(/data-agysafe-tier/g) || []).length,
  hasPro: html.includes('agysafe-tier-pro') && html.includes('>Pro<'),
  hasUltra: html.includes('agysafe-tier-ultra') && html.includes('>Ultra<'),
  hasSymSep: html.includes('agysafe-sum-sep') && html.includes('agysafe-sum-dot'),
  subHasRawTier: /data-agysafe-sub>[^<]*Google AI Pro/.test(html),
}));
"""
    )
    assert res["badgeCount"] == 2
    assert res["hasPro"] is True
    assert res["hasUltra"] is True
    assert res["hasSymSep"] is True
    assert res["subHasRawTier"] is False


def test_edit_modal_picks_tier_and_saves_alias_and_tier():
    res = _run(
        """
AGY_SAFE_ACCTS = [
  { id: 'p-1', index: 1, alias: '主力', email: 'pro@example.com', last_login_ok: true, tier: 'Pro', tier_manual: true },
];
globalThis.renderAgySafePanel = () => { globalThis.__rendered = true; };
globalThis.api = async (url, opts) => {
  __calls.push([url, opts && opts.body ? JSON.parse(opts.body) : null]);
  return { accounts: [{ id: 'p-1', index: 1, alias: '主力2', email: 'pro@example.com', last_login_ok: true, tier: 'Ultra', tier_manual: true }] };
};
(async () => {
  agySafeOpenEditModal('p-1');
  const openBody = __el('modal-body').innerHTML;
  __el('agysafe-edit-alias').value = '主力2';
  agySafePickTier('Ultra');
  await agySafeSubmitEdit('p-1');
  console.log(JSON.stringify({ openBody, calls: __calls, closed: __closed, rendered: !!globalThis.__rendered, acct: AGY_SAFE_ACCTS[0] }));
})();
"""
    )
    assert "agysafe-edit-alias" in res["openBody"]
    assert "agysafe-edit-tier" in res["openBody"]
    assert "清空（自动识别）" in res["openBody"]
    assert res["calls"] == [
        ["/ui/api/agy-safe/accounts/rename", {"id": "p-1", "alias": "主力2", "tier": "Ultra"}]
    ]
    assert res["closed"] == 1
    assert res["rendered"] is True
    assert res["acct"]["tier"] == "Ultra"


def test_switch_local_menu_badge_rename_title_and_toast():
    res = _run(
        """
globalThis.BENEFITS = { providers: [{ id: 'agy-safe', quota: { items: [] } }] };
globalThis.DISABLED_ACCOUNTS = [];
globalThis.quotaItemsHtml = () => '';
globalThis.acctMoveButtons = () => '';
globalThis.acctToolbar = (_p, o) => (o && o.buttons) || '';
globalThis.quotaProviderFold = () => ({ badge: '', bodyStart: '', bodyEnd: '', toggle: '' });
globalThis.providerSessionRotationToggle = () => '';
globalThis.quotaHeaderIconButton = () => '';
globalThis.providerRefreshButton = () => '';
globalThis.api = async (url, opts) => {
  __calls.push([url, opts && opts.body ? JSON.parse(opts.body) : null]);
  if (url.endsWith('/switch-local')) {
    return {
      ok: true,
      id: 'p-2',
      email: 'bob@example.com',
      local_switch_supported: true,
      accounts: [
        { id: 'p-1', index: 1, alias: '主力', email: 'alice@example.com', last_login_ok: true, has_token: true, is_local_active: false },
        { id: 'p-2', index: 2, alias: '', email: 'bob@example.com', last_login_ok: true, has_token: true, is_local_active: true },
        { id: 'p-3', index: 3, alias: '', email: 'pending@example.com', last_login_ok: null, has_token: false, is_local_active: false },
      ],
    };
  }
  return { accounts: AGY_SAFE_ACCTS, local_switch_supported: true };
};

AGY_SAFE_ACCTS = [
  { id: 'p-1', index: 1, alias: '主力', email: 'alice@example.com', last_login_ok: true, has_token: true, is_local_active: true },
  { id: 'p-2', index: 2, alias: '', email: 'bob@example.com', last_login_ok: true, has_token: true, is_local_active: false },
  { id: 'p-3', index: 3, alias: '', email: 'pending@example.com', last_login_ok: null, has_token: false, is_local_active: false },
];
(async () => {
  renderAgySafePanel();
  const before = __el('agy-safe-panel').innerHTML;
  await agySafeSwitchLocalAccount('p-2');
  const after = __el('agy-safe-panel').innerHTML;
  const toasts = __toasts.map(t => [...t]);
  AGY_SAFE_LOCAL_SWITCH_SUPPORTED = false;
  renderAgySafePanel();
  const unsupported = __el('agy-safe-panel').innerHTML;
  console.log(JSON.stringify({ before, after, calls: __calls, toasts, unsupported }));
})();
"""
    )
    before = res["before"]
    assert "data-agysafe-local-active" in before
    assert ">本机当前<" in before
    assert before.count("data-agysafe-local-active") == 1
    assert 'title="主力 (alice@example.com)"' in before
    assert ">改名<" in before
    assert "当前本机账号" in before
    assert "设为本机当前账号" in before
    assert "agySafeSwitchLocalAccount('p-2')" in before
    assert "agySafeSwitchLocalAccount('p-3')" not in before

    assert ["/ui/api/agy-safe/accounts/switch-local", {"id": "p-2"}] in res["calls"]
    assert any(
        "已将本机 agy/Orca 账号切换为 bob@example.com（新开或重开会话后生效）" in t[0] and not t[1]
        for t in res["toasts"]
    )
    assert res["after"].count("data-agysafe-local-active") == 1
    assert "agySafeSwitchLocalAccount('p-1')" in res["after"]
    assert "agySafeSwitchLocalAccount('p-2')" not in res["after"]

    assert 'disabled title="当前系统不是 macOS，不支持切换本机 Keychain 账号">设为本机当前账号</button>' in res["unsupported"]


