"""Prism UI 第一批接入的静态契约。

Prism 组件库以「预打包 ESM」形式平铺在 ``static/prism-*.js``（共享 runtime
chunk + 各组件入口）。页面通过 ``prism_bridge.js`` 动态 ``import()`` 加载，
所以这里验证三件事：

1. 页面引用的 Prism CSS / bridge 脚本都真实存在（由 test_ui_admin 的 serve 测试兜 200）；
2. bridge 引用的模块路径（``/ui/prism-<name>.js``）在 static 里都有对应文件，
   且入口文件里 ``import './prism-chunk-*.js'`` 的 chunk 也全在（离线就能在
   浏览器里跑通）；
3. 首批接入点（语音页 6 个下拉、日志页每页条数）都挂了 ``data-prism-select``，
   并调用了 ``enhanceSelect``。
"""

from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/buddy_proxy/web/static"

_IMPORT_RE = re.compile(r"""import\s*(?:[^'"]*?from\s*)?['"]([^'"]+)['"]""")


def _local_chunks(path: pathlib.Path) -> set[str]:
    """文件里 ``./xxx.js`` 形式的相对 import 目标。"""
    text = path.read_text(encoding="utf-8")
    return {m for m in _IMPORT_RE.findall(text) if m.startswith("./")}


def test_prism_assets_referenced_by_index_are_served():
    """index.html 引用了 prism 资源，且 static 里真的有这些文件（不依赖 TestClient 夹具）。"""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for url in ("/ui/prism-ui.css", "/ui/prism-bridge.css", "/ui/prism_bridge.js"):
        assert url in html, f"index.html 未引用 {url}"
        name = url[len("/ui/"):]
        assert (STATIC / name).is_file(), f"{url} 指向的 {name} 不存在"



def test_prism_module_entry_and_chunks_exist_on_disk():
    entries = sorted(STATIC.glob("prism-*.js"))
    assert {p.name for p in entries} >= {
        "prism-select.js", "prism-button.js", "prism-dialog.js", "prism-elements.js",
    }, "Prism 浏览器产物缺失"
    for entry in entries:
        if entry.name.startswith(("prism_chunk",)):
            continue
        for dep in _local_chunks(entry):
            target = STATIC / dep[2:]
            assert target.is_file(), f"{entry.name} 引用了不存在的 {dep}"


def test_bridge_only_imports_names_that_exist():
    bridge = (STATIC / "prism_bridge.js").read_text(encoding="utf-8")
    assert "PRISM_ROOT + 'prism-' + name + '.js'" in bridge, (
        "bridge 的 loadModule 应拼出 /ui/prism-<name>.js"
    )
    assert "PRISM_ROOT = '/ui/'" in bridge, "PRISM_ROOT 应指向 /ui/"
    loaded = set(re.findall(r"loadModule\('([\w-]+)'\)", bridge))
    assert loaded, "bridge 应该通过 loadModule() 加载组件模块"
    for name in loaded:
        assert (STATIC / f"prism-{name}.js").is_file(), f"prism-{name}.js 不存在"


def test_speech_selects_marked_for_prism_enhancement():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for el_id in ("sp-tts-voice", "sp-tts-model", "sp-tts-emotion",
                  "sp-tts-format", "sp-asr-lang", "sp-asr-format"):
        m = re.search(rf'<select[^>]*id="{el_id}"[^>]*>', html)
        assert m, f"语音页找不到 #{el_id} 的 <select>"
        assert "data-prism-select" in m.group(0), f"#{el_id} 未标 data-prism-select"
    speech = (STATIC / "speech.js").read_text(encoding="utf-8")
    assert "enhanceSelect" in speech, "speech.js 应该在 init 时调用 prismUI.enhanceSelect"


def test_log_pager_select_enhanced():
    log = (STATIC / "chart_log.js").read_text(encoding="utf-8")
    assert 'data-prism-select' in log, "日志页「每页条数」下拉应标 data-prism-select"
    assert "enhanceSelect" in log, "chart_log.js 应该在渲染后调用 enhanceSelect"


def test_generic_relay_selects_enhanced():
    """通用渠道表单的协议/鉴权两个下拉接入 Prism（discover 多选列表是 size=5 的
    列表框，不是下拉，保持原生）。"""
    js = (STATIC / "app_generic_relays.js").read_text(encoding="utf-8")
    for el_id in ("gr-api", "gr-auth"):
        m = re.search(rf'<select[^>]*id="{el_id}"[^>]*>', js)
        assert m, f"通用渠道表单找不到 #{el_id} 的 <select>"
        assert "data-prism-select" in m.group(0), f"#{el_id} 未标 data-prism-select"
    assert "enhanceSelect" in js, "app_generic_relays.js 应该在渲染后调用 enhanceSelect"


# 模型测试弹窗的账号下拉（#run-test-account）刻意留到独立的「测试弹窗修复」分支：
# 那个分支正在改 app_run_test.js 的同一区段，这里只记录接点，等修复合入后再补
# wiring 断言，避免两边的 patch 互相覆盖。
def test_run_test_account_select_deferred_to_test_modal_fix():
    js = (STATIC / "app_run_test.js").read_text(encoding="utf-8")
    assert 'id="run-test-account"' in js, "模型测试弹窗的账号下拉骨架应存在"
    assert "enhanceSelect" not in js, "账号下拉的 Prism 接入应与测试弹窗修复分开提交"


def test_runninghub_selects_enhanced():
    js = (STATIC / "benefits_runninghub.js").read_text(encoding="utf-8")
    assert 'id="rh-wf-billing-select" data-prism-select' in js, "工作流计费下拉未标 data-prism-select"
    assert 'class="rh-wf-field"' in js and 'data-prism-select' in js, "工作流 LIST 字段下拉未标 data-prism-select"
    assert "enhancePrismSelects" in js, "benefits_runninghub.js 应该在弹窗渲染后 enhance"


def test_media_selects_enhanced():
    js = (STATIC / "media.js").read_text(encoding="utf-8")
    assert '<select id="mg-${tab}-${name}" data-prism-select>' in js, "媒体表单下拉未标 data-prism-select"
    assert "enhanceSelect" in js, "media.js 应该在表单重绘后 enhance"


def test_prism_vendored_assets_match_published_version():
    """static/prism-* 是 @llm011/prism-ui 的正式发布产物（含 lazy 入口与 0.3.0
    的 chunk），入口文件引用的 chunk 必须都在 static 里。"""
    for entry in ("prism-select.js", "prism-button.js", "prism-dialog.js",
                  "prism-lazy.js", "prism-switch.js", "prism-checkbox.js"):
        assert (STATIC / entry).is_file(), f"缺少 {entry}"
    lazy = (STATIC / "prism-lazy.js").read_text(encoding="utf-8")
    assert "mountSelect" in lazy and "enhance" in lazy, "lazy 入口应包含 definePrismLazy 与组件表"
    ui_css = (STATIC / "prism-ui.css").read_text(encoding="utf-8")
    assert 'data-prism-theme="prism-light"' in ui_css, "prism-ui.css 应含 0.3.0 的 prism-light 主题"


def test_bridge_updates_mounted_key_after_handle_update():
    """onValueChange 走 handle.update() 推值后要同步 mountedKey，否则下一次
    refresh()/MutationObserver 触发的 mount() 会误判成「变了」而多一次重挂
    （trigger 节点换掉、焦点丢）。"""
    bridge = (STATIC / "prism_bridge.js").read_text(encoding="utf-8")
    block = bridge[bridge.index("state.dispose.update({ value: state.value })"):]
    assert "mountedKey =" in block[:400], (
        "handle.update() 之后要重算 mountedKey（key 里带 state.value）"
    )
