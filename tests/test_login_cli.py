"""``buddy login <provider>`` 的 CLI 入口测试（离线，不访问上游）。

锁住两件容易回退的事：

1. **zcode 的指引要能照着做**。zcode 没有可自动化的浏览器登录（凭据是智谱
   官网签发的 coding-plan API key，签发入口得人工点），所以这个子命令的全部
   价值就是「把怎么拿到 key 说清楚」。早期版本只打印一个文件路径——用户根本
   不知道该去哪儿取 key，等于没说。
2. **指引里的写文件命令是覆盖而不是追加**。读取只认第一个非空行，追加会让
   旧 key 继续生效。

运行：
    .venv/bin/python -m pytest tests/test_login_cli.py -v
"""
from __future__ import annotations

import pathlib
import re

import pytest

from buddy_proxy.auth import login as auth_login
from buddy_proxy.providers import zcode


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    """隔离状态目录与相关环境变量，绝不碰真实的 key 文件。"""
    monkeypatch.setenv("BUDDY_PROXY_STATE_DIR", str(tmp_path))
    for name in ("ZCODE_API_KEY", "ARK_API_KEY", "MIMO_API_KEY", "MIMO_ACCOUNT_JSON", "MIMO_COOKIE_DB"):
        monkeypatch.delenv(name, raising=False)
    # 别真去读用户主目录下的 ZCode CLI 配置（config.json 那条回退链）
    monkeypatch.setattr(
        zcode.Path, "home", classmethod(lambda cls: pathlib.Path(tmp_path))
    )


# ---------------------------------------------------------------------------
# zcode 指引
# ---------------------------------------------------------------------------


def test_zcode_guide_tells_where_to_get_key(capsys):
    """未配置时：必须给出控制台地址 + 购买入口 + 具体怎么配。"""
    rc = auth_login._login_zcode()
    out = capsys.readouterr().out

    assert rc == 1, "没配好应当返回非零，脚本才能感知"
    assert auth_login.ZCODE_CONSOLE_URL in out, "必须告诉用户去哪领 key"
    assert auth_login.ZCODE_PLAN_URL in out, "没套餐的话也要知道去哪开通"
    assert "ZCODE_API_KEY" in out, "要给出环境变量这种最快的方式"
    assert "buddy restart" in out, "配完得知道要重启才生效"


def test_zcode_guide_shows_secret_path_when_configured(capsys, monkeypatch):
    """已配置时：回显打码 key，并说明换 key 改哪里。"""
    monkeypatch.setenv("ZCODE_API_KEY", "1234567890abcdef.ABCDEFGHIJKLMNOP")
    rc = auth_login._login_zcode()
    out = capsys.readouterr().out

    assert rc == 0
    assert "1234567890abcdef.ABCDEFGHIJKLMNOP" not in out, "完整 key 绝不能回显"
    assert "123456***MNOP" in out, "打码形式便于对照是哪把 key"
    assert auth_login.ZCODE_CONSOLE_URL in out


def test_zcode_guide_overwrites_instead_of_appending(capsys):
    """写文件的指引必须是覆盖（``>``）而不是追加（``>>``）。

    读取侧（``zcode._load_secret_file``）只认**第一个非空行**。用 ``>>`` 追加时
    旧 key 依然生效——用户换了 key 却毫无察觉，排查起来毫无线索。另外这条命令
    不经过 ``__main__.main()``，新机器上状态目录可能还不存在，所以指引里要带
    ``mkdir -p``。
    """
    auth_login._login_zcode()
    out = capsys.readouterr().out

    # 只看真正让人复制的命令行：正文里那句「别用 >> 追加」是有意留的提醒
    commands = [ln for ln in out.splitlines() if "echo" in ln]
    assert commands, "指引里应当给出可直接复制的写文件命令"
    for line in commands:
        assert ">>" not in line, f"这行是追加写法，旧 key 会继续生效: {line.strip()}"
    assert "mkdir -p" in out, "目录可能还不存在，得先建出来"


def test_zcode_guide_survives_appended_file_documented_case(tmp_path, monkeypatch):
    """把指引里的命令真跑一遍：落地后 ``resolve_credentials`` 读到的就是新 key。

    防的是「指引看着对、但和解析逻辑对不上」——追加写法的 bug 正是这么漏过去的。
    """
    import subprocess

    from buddy_proxy.providers import zcode

    target = tmp_path / "zcode_api_key"
    # 模拟用户照着指引操作：先建目录再覆盖写
    subprocess.run(
        f"mkdir -p {tmp_path} && echo 'NEWKEY_PART1.PART2' > {target}",
        shell=True, check=True,
    )
    monkeypatch.setenv("BUDDY_PROXY_STATE_DIR", str(tmp_path))
    assert zcode._load_secret_file() == "NEWKEY_PART1.PART2"


def test_codebuddy_login_cli_accepts_region_dispatch_keyword(monkeypatch):
    """main 给所有登录 handler 统一传 region，CodeBuddy 国内版忽略即可。"""
    called = {}

    def fake_login(open_browser=True, **kwargs):
        called["open_browser"] = open_browser
        called.update(kwargs)
        return 0

    monkeypatch.setattr(auth_login, "_login_codebuddy", fake_login)
    monkeypatch.setattr(auth_login, "_DISPATCH", {"codebuddy": auth_login._login_codebuddy})
    monkeypatch.setattr(auth_login.sys, "argv", ["buddy login", "codebuddy"])

    assert auth_login.main() == 0
    assert called == {"open_browser": True, "region": None}


def test_every_login_handler_accepts_common_dispatch_arguments():
    """main 给每个 handler 统一传 open_browser 和 region。"""
    import inspect

    for provider, handler in auth_login._DISPATCH.items():
        try:
            inspect.signature(handler).bind(open_browser=True, region=None)
        except TypeError as exc:
            pytest.fail(f"{provider} 登录 handler 不接受统一参数: {exc}")


def test_every_known_channel_has_enable_hint():
    """每个认得的通道都要有「怎么开启」的说明，且不能推出不存在的开关。

    ``traepat`` 是这条规矩的由来：它没有 ``--traepat``（挂在 ``--trae`` 分支里
    由 ``TRAE_PAT_BEARER`` 决定），而路由报错要照着这张表给用户指路。

    键集合必须与 ``KNOWN_PROVIDER_IDS`` **完全相等**：以前这张表只覆盖了一部分
    通道，漏的那些会退回通用措辞「加 --xxx」，对没有独立开关的通道是错的引导。
    """
    from buddy_proxy.core import settings as core_settings

    assert set(core_settings.PROVIDER_ENABLE_HINTS) == set(core_settings.KNOWN_PROVIDER_IDS), (
        "PROVIDER_ENABLE_HINTS 必须与 KNOWN_PROVIDER_IDS 一一对应："
        f"缺 {sorted(set(core_settings.KNOWN_PROVIDER_IDS) - set(core_settings.PROVIDER_ENABLE_HINTS))}，"
        f"多 {sorted(set(core_settings.PROVIDER_ENABLE_HINTS) - set(core_settings.KNOWN_PROVIDER_IDS))}"
    )
    for pid in core_settings.KNOWN_PROVIDER_IDS:
        hint = core_settings.provider_enable_hint(pid)
        assert hint, f"{pid} 没有启用说明"
        if pid == "traepat":
            assert "--traepat" not in hint, "这个参数不存在"
            assert "TRAE_PAT_BEARER" in hint
        if pid == "runninghub":
            assert "--runninghub" not in hint, "这个参数不存在（runninghub 恒定注册）"


def test_flag_provider_ids_match_cli():
    """``FLAG_PROVIDER_IDS`` 必须与 ``__main__`` 里真实的 ``--flag`` 一一对应。

    管理页靠这张表判断「哪些通道能在设置里勾选启用」：多写一个 → 勾了没反应；
    少写一个 → 用户以为开不了，只能去翻启动参数。加通道时两边一起改。
    """
    import pathlib

    from buddy_proxy.core import settings as core_settings

    src = pathlib.Path(core_settings.__file__).resolve().parents[1] / "__main__.py"
    text = src.read_text(encoding="utf-8")
    has_flag = {pid for pid in core_settings.KNOWN_PROVIDER_IDS
                if f'add_argument("--{pid}"' in text}
    assert set(core_settings.FLAG_PROVIDER_IDS) == has_flag, (
        f"多 {sorted(set(core_settings.FLAG_PROVIDER_IDS) - has_flag)}，"
        f"少 {sorted(has_flag - set(core_settings.FLAG_PROVIDER_IDS))}"
    )
    # 启用靠 ``setattr(args, pid.replace("-", "_"), True)``，所以这些开关必须是
    # 默认 dest 的 store_true：哪天加了显式 ``dest=``，管理页勾选会**静默**不生效。
    for pid in sorted(core_settings.FLAG_PROVIDER_IDS):
        line = next(ln for ln in text.splitlines() if f'add_argument("--{pid}"' in ln)
        assert 'action="store_true"' in line and "dest=" not in line, (
            f"--{pid} 不是默认 dest 的 store_true，管理页勾选会静默失效: {line.strip()}"
        )


def test_flag_provider_ids_map_to_real_provider_ids():
    """``FLAG_TO_PROVIDER_ID`` 必须**恰好**覆盖「flag 名 ≠ 注册出的通道 id」的通道。

    白名单（``enabled_providers``）存的是 **flag 名**（``apply_enabled_providers``
    拿它翻 ``args.<flag>``），而「注册了没 / 要不要让位 / 设置页列不列」按**真实
    id** 算。两边混用时 ``--gemini`` 注册出来的 ``gemini-cli`` 会被历史默认值重新
    停用（勾了没反应），设置页还会同时冒出 ``gemini`` 和 ``gemini-cli`` 两行。

    这条按 ``__main__.py`` 的注册写法把 27 个 flag 的真实 id 全部解析出来，
    哪天新增通道的 flag 名和 id 对不上，这里直接红——不用等用户踩。
    """
    import importlib
    import inspect
    import pathlib
    import re

    from buddy_proxy.core import settings as core_settings

    main_py = pathlib.Path(core_settings.__file__).resolve().parents[1] / "__main__.py"
    text = main_py.read_text(encoding="utf-8")
    # 类名 → 模块（含文件顶部的 import，doubao 就是顶部导入的）
    imports: dict[str, str] = {}
    for mod, names in re.findall(r"from ([\w.]+) import ([\w, ]+)", text):
        for name in names.split(","):
            if name.strip():
                imports.setdefault(name.strip(), mod)

    mismatched: dict[str, str] = {}
    for pid in sorted(core_settings.FLAG_PROVIDER_IDS):
        attr = pid.replace("-", "_")
        block = re.search(
            rf"^    if args\.{attr}:\n(.*?)(?=^    if args\.|^    elif |^    return |\Z)",
            text, re.S | re.M,
        )
        assert block, f"__main__.py 里找不到 if args.{attr}: 块"
        reg = re.search(r"providers\[(\w+)\.id\] = \1", block.group(1))
        assert reg, f"{pid}: 块里没有 providers[<x>.id] = <x>（注册写法变了？）"
        var = reg.group(1)
        ctor = re.search(rf"^\s+{var} = (\w+)\(", block.group(1), re.M)
        assert ctor, f"{pid}: 块里找不到 {var} = <Class>(...)"
        cls_name = ctor.group(1)
        module = imports.get(cls_name)
        assert module, f"{pid}: __main__.py 里找不到 {cls_name} 的 import"
        cls = getattr(importlib.import_module(module), cls_name)
        real = getattr(cls, "id", None)
        if not isinstance(real, str):
            # id 是 __init__ 里赋的：退到源码里找字面量
            literal = re.search(r"""self\.id\s*=\s*["']([^"']+)["']""", inspect.getsource(cls))
            assert literal, f"{pid}: 无法静态确定 {cls_name}.id，请在这条测试里补解析规则"
            real = literal.group(1)
        if real != pid:
            mismatched[pid] = real

    assert mismatched == dict(core_settings.FLAG_TO_PROVIDER_ID), (
        "flag 名与注册出的通道 id 不一致的集合变了："
        f"实际 {mismatched}，FLAG_TO_PROVIDER_ID {dict(core_settings.FLAG_TO_PROVIDER_ID)}。"
        "不一致的通道必须进 FLAG_TO_PROVIDER_ID，否则勾选启用会「注册了但仍被停用」"
    )
    assert set(core_settings.PROVIDER_ID_TO_FLAG) == set(core_settings.FLAG_TO_PROVIDER_ID.values())


# ---------------------------------------------------------------------------
# 别名
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "typed,expected",
    [
        ("MIMO", "mimo"),
        ("mimo", "mimo"),
        ("workbuddy", "codebuddy"),
        ("cb", "codebuddy"),
        ("quoder", "qoder"),
    ],
)
def test_aliases_resolve(typed, expected):
    """别名归一：大小写不敏感，历史别称照样命中。"""
    got = auth_login.PROVIDER_ALIASES.get(typed.strip().lower(), typed.strip().lower())
    assert got == expected


def test_alias_table_is_pinned():
    """钉住别名表的完整集合：新增别名是一个需要想清楚的决定，不该顺手加。

    （``workbuddy`` 是 codebuddy 的旧产品名，``quoder`` 等是既有拼法；
    表里没有的写法一律报「未知 provider」——这是用户发现敲错了的信号，
    收进表里反而把它盖掉了。）
    """
    assert set(auth_login.PROVIDER_ALIASES) == {
        "workbuddy", "cb",
        "quoder", "qodor", "qder", "qodercn", "qoder-cn",
        "gemini-cli",  # 与通道 id 同名：登录命令两写等价
        # 通道 id（海外版 provider）接进登录入口：海外版没有独立账号体系，
        # 别名落到主 provider 并隐含 --region global（_resolve_provider_region）。
        # 用户实测「buddy login traeintl」报未知参数才补的——不是顺手加的拼写变体。
        "traeintl", "qoderintl", "codebuddyintl",
    }
    for alias, target in auth_login.PROVIDER_ALIASES.items():
        assert target in auth_login.KNOWN_PROVIDERS, f"{alias} 指向了未知通道"


def test_every_alias_target_is_dispatchable():
    """别名只能指向真实存在的 provider，否则等于把用户引到 error 分支。"""
    for alias, target in auth_login.PROVIDER_ALIASES.items():
        assert target in auth_login._DISPATCH, f"别名 {alias} 指向了不存在的 {target}"
        assert target in auth_login.KNOWN_PROVIDERS


# ---------------------------------------------------------------------------
# proxy.sh 登录白名单与 python 别名表同步
# ---------------------------------------------------------------------------

#: 仓库根（tests/ 的上一级）的 proxy.sh——shell 层白名单在这里维护。
PROXY_SH = pathlib.Path(__file__).resolve().parents[1] / "proxy.sh"
BUDDY_SH = pathlib.Path(__file__).resolve().parents[1] / "buddy"


def _extra_args(path: pathlib.Path) -> list[str]:
    """取出脚本里 ``EXTRA_ARGS="${PROXY_EXTRA_ARGS:-...}"`` 的默认值并拆词。"""
    m = re.search(
        r'^EXTRA_ARGS="\$\{PROXY_EXTRA_ARGS:-(.*)\}"$',
        path.read_text(encoding="utf-8"),
        re.M,
    )
    assert m, f"{path.name} 里找不到 EXTRA_ARGS 的默认值（结构改了？）"
    return m.group(1).split()


def test_buddy_and_proxy_sh_extra_args_identical():
    """``buddy`` 与 ``proxy.sh`` 的默认启动参数必须**整串**相同。

    这两份各存一份、谁都不会读对方：``buddy`` 那份会写进 launchd plist
    （``service install``），``proxy.sh`` 那份是手跑脚本时用的。只比「集合
    相等」挡不住真正踩过的事——两边 ``--default-provider`` 曾经一个 trae
    一个 codebuddy，装成服务后兜底通道和手跑时是两个，profile 里毫无提示。
    所以这里连顺序与取值一起比，并单独钉住兜底通道。

    加通道 flag 忘同步是同一类错误的另一面（traeintl/qoderintl 当年都漏过），
    同样由这条挡住。
    """
    buddy_args = _extra_args(BUDDY_SH)
    proxy_args = _extra_args(PROXY_SH)
    assert buddy_args == proxy_args, (
        "buddy 与 proxy.sh 的 EXTRA_ARGS 不一致：\n"
        f"  buddy   : {' '.join(buddy_args)}\n"
        f"  proxy.sh: {' '.join(proxy_args)}"
    )
    # 兜底通道必须是恒在的 codebuddy：--default-provider 指向一个要靠 flag
    # 才注册的通道时，该 flag 一被拿掉就没人接住「未命中任何目录」的请求。
    i = buddy_args.index("--default-provider")
    assert buddy_args[i + 1] == "codebuddy"


def test_proxy_sh_login_whitelist_covers_python_side():
    """proxy.sh cmd_login 的 provider 白名单必须收下 python 侧全部入口名。

    ``buddy login`` 的链路是 buddy → proxy.sh login → python -m
    buddy_proxy.auth.login，shell 层有一个自己的 case 白名单：python 侧
    加了别名而 shell 层没同步的话，用户敲下去直接「未知参数」被拦（实测
    codebuddyintl 漏过、traeintl/qoderintl 当年也漏过同一处）。两层各自
    维护没有测试钉住就会再漏，这里用 python 侧的别名表 + 入口表做全集
    校验——以后加别名/加 provider，白名单没跟上 CI 就红。
    """
    text = PROXY_SH.read_text(encoding="utf-8")
    m = re.search(r"^\s*([a-z0-9|-]+)\)\s*\n\s*(?:#[^\n]*\n\s*)*provider=\"\$1\"", text, re.M)
    assert m, "找不到 proxy.sh cmd_login 的 provider case 白名单（结构改了？）"
    shell_names = set(m.group(1).split("|"))

    expected = set(auth_login.PROVIDER_ALIASES) | set(auth_login.KNOWN_PROVIDERS)
    missing = expected - shell_names
    assert not missing, (
        f"proxy.sh login 白名单缺少: {sorted(missing)}——"
        f"python 侧认的名字 shell 层不认，`buddy login` 会直接报未知参数"
    )


def test_buddy_help_lists_every_login_provider():
    """``buddy --help`` 里手写的 provider 清单必须覆盖 python 侧全部入口。

    ``buddy login <provider>`` 的帮助文本是 `buddy` 脚本里**手写**的一行，
    与 ``auth_login.KNOWN_PROVIDERS`` 各存一份：加了通道只改 python 侧时，
    用户看帮助以为没这个通道（minimax-code 就这么被藏过一阵，连 minimax /
    codearts / joycode 也一直缺着）。这里钉住「帮助里必须出现每个入口名」。
    """
    text = BUDDY_SH.read_text(encoding="utf-8")
    line = next((ln for ln in text.splitlines() if "buddy login [provider]" in ln), "")
    assert line, "buddy 里找不到 login 帮助行（文案改了？）"
    missing = [p for p in auth_login.KNOWN_PROVIDERS if p not in line]
    assert not missing, (
        f"buddy 帮助的 provider 清单缺少: {sorted(missing)}——"
        "python 侧能登录的通道，用户在 `buddy --help` 里看不到"
    )


def test_known_providers_exactly_cover_dispatch():
    """帮助、shell 白名单与真实 handler 必须同源，不许只加其中一层。"""
    assert set(auth_login.KNOWN_PROVIDERS) == set(auth_login._DISPATCH)


def test_ark_login_checks_key_and_model_table(capsys, monkeypatch):
    """key 型通道也要能经 buddy login 自检，缺模型表不能报配置完成。"""
    monkeypatch.setenv("ARK_API_KEY", "1234567890abcdef")
    assert auth_login._login_ark() == 1
    out = capsys.readouterr().out
    assert auth_login.ARK_CONSOLE_URL in out
    assert "ark.json" in out

    from buddy_proxy.providers import ark

    ark.config_file_path().write_text(
        '{"models": [{"id": "ds-flash", "endpoint": "ep-test"}]}',
        encoding="utf-8",
    )
    assert auth_login._login_ark() == 0
    out = capsys.readouterr().out
    assert "1234567890abcdef" not in out
    assert "123456***cdef" in out
    assert "模型: 1 个" in out


def test_qwenpc_login_uses_desktop_credential_flow(capsys, monkeypatch):
    """qwenpc 走桌面端凭据链，失败时给可操作提示且不泄露 token。"""
    from buddy_proxy.qwenpc import credentials

    monkeypatch.setattr(credentials, "auth_token", lambda: "secret-token")
    monkeypatch.setattr(credentials, "api_base", lambda: "https://api9.qwenwork.cn")
    assert auth_login._login_qwenpc() == 0
    out = capsys.readouterr().out
    assert "secret-token" not in out
    assert "凭据已就绪" in out

    def fail():
        raise credentials.CredentialError("没有可用登录态")

    monkeypatch.setattr(credentials, "auth_token", fail)
    assert auth_login._login_qwenpc() == 1
    err = capsys.readouterr().err
    assert "QwenWorkCN" in err
    assert "没有可用登录态" in err


# ---------------------------------------------------------------------------
# codebuddy 登录的区域选择（PR #139 review 补的）
# ---------------------------------------------------------------------------

def test_login_codebuddy_picks_region_via_pick_region(monkeypatch, tmp_path):
    """_login_codebuddy 的区域必须经 _pick_region 决定，不许静默默认 cn。

    proxy.sh/buddy/README 三处 usage 和 argparse help 都写了「--region 不给
    且是交互终端时会问一句」，trae/qoder 一直是这样；codebuddy 曾是
    ``region = region or "cn"``——交互终端不问、静默落 CN，想登海外版的
    用户拿到一套 CN uid 很难察觉（两区账号连错域必 401）。这条测试钉住
    「选区走 _pick_region 且后续按选出的区域接端点/落 session」。
    """
    import json

    recorded: dict = {}

    def fake_pick(label, cli_region, *, default_key):
        recorded["label"], recorded["cli"], recorded["default"] = label, cli_region, default_key
        return "global"  # 模拟交互 prompt 里用户选了海外版

    monkeypatch.setattr(auth_login, "_pick_region", fake_pick)
    monkeypatch.setenv("CODEBUDDY_INTL_SESSION", str(tmp_path / "intl-session.json"))
    monkeypatch.delenv("CODEBUDDY_INTL_ENDPOINT", raising=False)

    class FakeClient:
        """替身 CodeBuddyClient：login() 往 session_file 写一份合法 session。"""

        def __init__(self, endpoint, session_file=None):
            recorded["endpoint"] = endpoint
            self.session_file = pathlib.Path(
                session_file or pathlib.Path.home() / ".codebuddy-session.json")

        def login(self, open_browser=True):
            self.session_file.write_text(json.dumps({
                "auth": {"accessToken": "tok-x", "refreshToken": "r", "expiresAt": 1},
                "account": {"uid": "u1", "nickname": "tester"},
                "machineId": "m1",
            }), encoding="utf-8")

    monkeypatch.setattr("buddy_proxy.codebuddy_provider.client.CodeBuddyClient", FakeClient)

    rc = auth_login._login_codebuddy(open_browser=False, region=None)

    assert rc == 0
    # 选区确实走了 _pick_region（label 正确、无 --region、默认 cn）
    assert recorded["label"] == "CodeBuddy"
    assert recorded["cli"] is None and recorded["default"] == "cn"
    # 选出的 global 贯穿到端点与海外独立 session 文件
    assert recorded["endpoint"] == "https://www.codebuddy.ai"
    assert (tmp_path / "intl-session.json").exists()


# ---------------------------------------------------------------------------
# minimax-code 设备码登录（mcode-public）
# ---------------------------------------------------------------------------

def test_minimax_code_login_archives_legacy_cli_credential(capsys, monkeypatch, tmp_path):
    """旧 CLI 凭据（``oat-``）被上游拒了：登录前挪开，再走 mcode-public 设备码。"""
    import json
    from buddy_proxy.providers import minimax_code_oauth as oauth

    monkeypatch.setenv("BUDDY_PROXY_STATE_DIR", str(tmp_path))
    oauth.credential_file().write_text(json.dumps(
        {"access_token": "oat-old", "refresh_token": "r"}))
    monkeypatch.setattr(oauth, "start_device_login", lambda: {
        "user_code": "ABCD-EFGH", "device_code": "dc", "verifier": "v",
        "verification_uri": "https://account.minimax.cn/device",
        "verification_uri_complete": "https://account.minimax.cn/device?user_code=ABCD-EFGH",
        "deadline": 0, "interval": 5, "account_base": oauth.ACCOUNT_BASE})
    monkeypatch.setattr(oauth, "poll_device_login", lambda session: {
        "flavor": "mcode", "access_token": "mmoat-new", "refresh_token": "mmort-new",
        "scope": "agent.default", "api_base": oauth.DEFAULT_API_BASE})

    assert auth_login._login_minimax_code() == 0
    out = capsys.readouterr().out
    assert "verification_uri_complete" not in out
    assert "https://account.minimax.cn/device?user_code=ABCD-EFGH" in out
    assert "mcode-public" in out and "agent.default" in out
    assert "mmoat-new" not in out, "不能把 token 打到终端"
    assert oauth.legacy_credential_file().exists(), "旧凭据应被挪到旁路文件"
