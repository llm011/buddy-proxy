"""Prism UI 第一批接入的静态契约。

Prism 组件库以「预打包 ESM」形式平铺在 ``static/prism-*.js``（共享 runtime
chunk + 各组件入口）。页面通过 ``prism_bridge.js`` 动态 ``import()`` 加载，
所以这里验证三件事：

1. 页面引用的 Prism CSS / bridge 脚本都真实存在且能 200；
2. bridge 引用的模块路径（``/ui/prism-<name>.js``）在 static 里都有对应文件，
   且入口文件里 ``import './prism-chunk-*.js'`` 的 chunk 也全在（离线就能在
   浏览器里跑通）；
3. 首批接入点（语音页 6 个下拉、日志页每页条数）都挂了 ``data-prism-select``，
   并调用了 ``enhanceSelect``。
"""

from __future__ import annotations

import pathlib
import re

# ``env`` fixture 定义在 tests/test_ui_admin.py（隔离 settings + 假 state 的 TestClient）；
# 它不在 conftest 里，这里显式 import 过来复用同一套夹具。
from tests.test_ui_admin import env  # noqa: F401

ROOT = pathlib.Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/buddy_proxy/web/static"

_IMPORT_RE = re.compile(r"""import\s*(?:[^'"]*?from\s*)?['"]([^'"]+)['"]""")


def _local_chunks(path: pathlib.Path) -> set[str]:
    """文件里 ``./xxx.js`` 形式的相对 import 目标。"""
    text = path.read_text(encoding="utf-8")
    return {m for m in _IMPORT_RE.findall(text) if m.startswith("./")}


def test_prism_assets_referenced_by_index_are_served(env):
    html = env.client.get("/ui").text
    for url in ("/ui/prism-ui.css", "/ui/prism-bridge.css", "/ui/prism_bridge.js"):
        assert url in html, f"index.html 未引用 {url}"
        r = env.client.get(url)
        assert r.status_code == 200, f"{url} -> {r.status_code}"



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
