"""``buddy service install`` 写出的 launchd plist 要带上代理环境变量。

踩过的坑：aistudio 通道本机必须经 Clash（``127.0.0.1:7897``）才能连到 Google，
于是把 ``AISTUDIO_PROXY=...`` 写进了仓库根的 ``.env``——**结果一点用都没有**。
``proxy.sh`` 不 source 它，``buddy service install`` 生成的 plist 里也只有
``PYTHONPATH`` 一项，launchd 启动的进程环境里根本没有这个变量。表现是通道
``configured: true``、一转发就 connect timeout，而手跑 ``proxy.sh`` 时（终端里
有 ``https_proxy``）却正常——两边行为不一致，极难对上。

这里直接用真实 bash 调 ``svc_write_plist``，再 ``plistlib`` 读回来断言语义，
比 grep 字符串可靠（缩进/实体转义变了也不误报）。
"""

from __future__ import annotations

import os
import pathlib
import plistlib
import shutil
import subprocess

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
BUDDY = REPO / "buddy"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="需要 bash")


def _write_plist(tmp_path: pathlib.Path, env_text: str | None) -> dict:
    """拷一份 buddy 到临时 BUDDY_HOME，铺好 .env，只跑 ``svc_write_plist``。"""
    home = tmp_path / "home"
    (home / "logs").mkdir(parents=True)
    shutil.copy(BUDDY, home / "buddy")
    if env_text is not None:
        (home / ".env").write_text(env_text, encoding="utf-8")

    # buddy 是带 `set -euo pipefail` + 主 case 的脚本，直接 source 会跑主流程、
    # 调 launchctl。所以只把 svc_write_plist/svc_env_xml 这几个函数体抽出来，
    # 配上固定的变量前缀单独执行。
    lib = home / "lib.sh"
    text = (home / "buddy").read_text(encoding="utf-8")
    # svc_env_xml 在 svc_write_plist 上面，一起带出来
    start = min(
        i for i in (
            text.find("\nsvc_env_xml() {"),
            text.find("\nsvc_write_plist() {"),
        ) if i >= 0
    ) + 1
    body = text[start:]
    # 截到函数结束：从 svc_write_plist 开始到下一个顶层锚点（cmd_service）
    body = body.split("\ncmd_service() {", 1)[0]
    preamble = (
        "set -uo pipefail\n"
        'SERVICE_LABEL="com.buddy.proxy.test"\n'
        f'BUDDY_HOME="{home}"\n'
        "PROXY_HOST=127.0.0.1\n"
        "PROXY_PORT=18787\n"
        'EXTRA_ARGS="--aistudio"\n'
        f'PLIST="{tmp_path / "out.plist"}"\n'
        'python_bin() { echo /usr/bin/python3; }\n'
    )
    lib.write_text(preamble + body + "\nsvc_write_plist\n", encoding="utf-8")

    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(home),
           "BUDDY_HOME": str(home)}
    proc = subprocess.run(["bash", str(lib)], capture_output=True, text=True,
                          timeout=30, env=env)
    if proc.returncode == 0:
        dump = (tmp_path / "out.plist").read_text(encoding="utf-8")
        print("\n=== lib.sh\n" + lib.read_text() + "\n=== plist\n" + dump)
    assert proc.returncode == 0, proc.stderr + "\n--- lib.sh ---\n" + lib.read_text()
    if not (tmp_path / "out.plist").exists():
        # 抽函数体是按锚点切的；锚点改名后这里会变成「空跑成功」，下面的
        # 断言只会说「没有 PYTHONPATH」，看不出是抽取本身坏了。
        raise AssertionError("svc_write_plist 没写出 plist —— 函数抽取坏了？\n"
                             + lib.read_text(encoding="utf-8"))
    return plistlib.loads((tmp_path / "out.plist").read_bytes())


def _plist_env(tmp_path: pathlib.Path, env_text: str | None) -> dict:
    data = _write_plist(tmp_path, env_text)
    return data.get("EnvironmentVariables", {})


def test_env_file_proxy_reaches_launchd(tmp_path):
    """用户在 .env 里写 AISTUDIO_PROXY，launchd 进程必须真的拿得到。"""
    env = _plist_env(tmp_path, "AISTUDIO_PROXY=http://127.0.0.1:7897\n")
    assert env["AISTUDIO_PROXY"] == "http://127.0.0.1:7897"
    # 原有的 PYTHONPATH 不能被挤掉
    assert env["PYTHONPATH"].endswith("/src")


def test_https_proxy_line_is_picked_up(tmp_path):
    """手跑 proxy.sh 时靠终端里的 https_proxy；装成服务也得一致。"""
    env = _plist_env(
        tmp_path,
        "# 注释行\nhttps_proxy=\"http://127.0.0.1:7897\"\n",
    )
    assert env["https_proxy"] == "http://127.0.0.1:7897"
    assert "HTTPS_PROXY" not in env   # 没写就不出，不是凭空补一个


def test_unrelated_keys_and_secrets_stay_out(tmp_path):
    """只放行代理类变量：.env 里的 key 不许被抄进 plist。"""
    env = _plist_env(
        tmp_path,
        "GEMINI_API_KEY=AIza-should-not-leak\nARK_API_KEY=abc\nAISTUDIO_PROXY=http://127.0.0.1:7897\n",
    )
    assert "GEMINI_API_KEY" not in env and "ARK_API_KEY" not in env
    assert env == {"PYTHONPATH": env["PYTHONPATH"],
                   "AISTUDIO_PROXY": "http://127.0.0.1:7897"}


def test_missing_env_file_still_produces_valid_plist(tmp_path):
    env = _plist_env(tmp_path, None)
    assert set(env) == {"PYTHONPATH"}


def test_proxy_value_with_xml_specials_is_escaped(tmp_path):
    """代理 URL 里带 ``&`` 时 plist 必须仍是合法 XML。

    裸 ``&`` 会让 ``launchctl bootstrap`` 拒绝整份 plist——服务起不来，报错
    却只出现在 launchctl 那边，跟「代理配错了」看起来毫无关系。
    ``plistlib`` 解析成功本身就说明 XML 合法，读回来的值还要是原文。
    """
    raw = "http://u:p&s@host:7897/?a=1&b=<2>"
    env = _plist_env(tmp_path, f"AISTUDIO_PROXY={raw}\n")
    assert env["AISTUDIO_PROXY"] == raw


def test_quoted_value_keeps_spaces_and_hash(tmp_path):
    """带引号时整体取引号内：密码里有 ``#`` 不能被当成行尾注释截掉。

    bash 3.2 的 ``${var%%[[:space:]]#*}`` 遇到 ``"http://a b#c"`` 会把 ``#``
    后面全切掉，而且切完剩一个没闭合的引号——CI 上就是这条红的。
    """
    env = _plist_env(tmp_path, 'AISTUDIO_PROXY="http://u:p#1@host:7897"\n')
    assert env["AISTUDIO_PROXY"] == "http://u:p#1@host:7897"


def test_unquoted_trailing_comment_is_stripped(tmp_path):
    env = _plist_env(tmp_path, "https_proxy=http://127.0.0.1:7897 # Clash\n")
    assert env["https_proxy"] == "http://127.0.0.1:7897"


def test_xml_escaped_value_roundtrip(tmp_path):
    """值里有 ``&`` ``<`` ``>`` 时，生成的文件必须是**合法 XML** 且读回原文。

    单独一条：plistlib 解析失败会把 traceback 截断在 plistlib 里，看不到
    到底是哪个变量把 XML 弄坏了；这里在失败时把原文打出来。
    """
    raw = "http://u:p&s@host:7897/?a=1&b=<2>"
    data = _write_plist(tmp_path, f"AISTUDIO_PROXY={raw}\n")
    assert data["EnvironmentVariables"]["AISTUDIO_PROXY"] == raw, \
        (tmp_path / "out.plist").read_text(encoding="utf-8")
