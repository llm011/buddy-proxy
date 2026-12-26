"""统一登录入口：为各上游 provider 执行一次交互式登录/授权。

用法（一般通过 proxy.sh 调用，也可直接运行）：

    python -m buddy_proxy.auth.login codebuddy           # CodeBuddy（腾讯）浏览器授权
    python -m buddy_proxy.auth.login workbuddy           # 同 codebuddy（workbuddy 是其别名）
    python -m buddy_proxy.auth.login trae                # Trae Work (SOLO)：浏览器登录后粘贴回调链接
    python -m buddy_proxy.auth.login traeintl            # 同 trae --region global（海外版；账号落盘后 traeintl 通道自动注册）
    python -m buddy_proxy.auth.login zcode               # 检查并打印 zcode 凭据配置指引（API key，无交互登录）
    python -m buddy_proxy.auth.login doubao              # 打印豆包（CDP）说明
    python -m buddy_proxy.auth.login mimo                # 小米账号浏览器登录（同 qoder 的 device flow）
    python -m buddy_proxy.auth.login gemini              # Google OAuth（Gemini 免费通道，与 ~/.gemini 登录态互通）
    python -m buddy_proxy.auth.login antigravity         # Google OAuth（Antigravity 免费通道，Gemini/Claude/GPT 多模型；检测到本机 agy 登录态可直接导入）
    python -m buddy_proxy.auth.login kimi                # Kimi Code device flow（浏览器授权；kimi cli 导出的 token JSON 可在管理面板导入）
    python -m buddy_proxy.auth.login codex               # ChatGPT / Codex 订阅 OAuth（浏览器回环 1455 收回调；回调失败可粘贴，无需安装 Codex CLI）

可选参数：
    --no-browser    codebuddy 登录不自动打开浏览器，只打印授权链接

注意：登录态写入的凭据文件与网关共享（如 ~/.codebuddy-session.json）。
登录成功后若网关正在运行，需要 ``proxy.sh restart`` 才会加载新会话——
网关进程在启动时把 session 读进了内存，不会感知文件变化。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from buddy_proxy.core.browser import open_external_url

# 别名归一：workbuddy 是 codebuddy 的旧称/别称（腾讯 WorkBuddy 同一产品线），
# 用户两种名字都可能敲，这里统一映射。
PROVIDER_ALIASES: dict[str, str] = {
    "workbuddy": "codebuddy",
    "cb": "codebuddy",
    # Qoder 常被敲成 quoder/qodor/qder（用户拼写变体），一并归一。
    "quoder": "qoder",
    "qodor": "qoder",
    "qder": "qoder",
    "qodercn": "qoder",
    "qoder-cn": "qoder",
    # 通道 id 是 gemini-cli（/v1/models 前缀），登录命令两写等价。
    "gemini-cli": "gemini",
    # traeintl/qoderintl 是**服务端通道 id**（海外版 provider），不是登录入口——
    # 海外版没有独立账号体系（共用 work 账号池、按 region 落盘过滤）。但
    # 「buddy login traeintl」是最直觉的敲法，按别名接住：落到主 provider 并
    # 隐含 region=global（见 _resolve_provider_region 的冲突检查）。
    "traeintl": "trae",
    "qoderintl": "qoder",
    "codebuddyintl": "codebuddy",
}

KNOWN_PROVIDERS = ("codebuddy", "trae", "zcode", "glm", "ark", "doubao", "doubaowork", "dumate", "comate", "joycode", "qwenpc", "mimo", "qoder", "gemini", "antigravity", "kimi", "codex", "deepseek", "minimax", "minimax-code", "yuntoken", "kiro", "loomy", "inkstone", "codearts", "copilot", "raccoon")

#: ``--region`` 的取值归一：国内/海外的各种常见写法都认。
_REGION_ALIASES = {
    "cn": "cn", "china": "cn", "domestic": "cn", "guonei": "cn", "国内": "cn", "国内版": "cn",
    "global": "global", "intl": "global", "international": "global", "oversea": "global",
    "overseas": "global", "sg": "global", "海外": "global", "海外版": "global", "国际": "global",
    "国际版": "global",
}


def _pick_region(provider_label: str, cli_region: str | None, *, default_key: str) -> str:
    """决定登录哪个区域：``--region`` 显式 > 交互 prompt > 默认区域。

    CN 与海外账号**互不通用**（连错域必 401），而区域一旦选错，登录会拿到
    另一套 uid、额度/签到/chat 全打错域，事后很难察觉——所以交互 tty 下
    宁可多问一句。非交互（管道/CI）时不阻塞，直接用默认区域。
    """
    if cli_region:
        key = _REGION_ALIASES.get(cli_region.strip().lower(), cli_region.strip().lower())
        if key not in ("cn", "global"):
            print(f"[!] 未知区域 {cli_region!r}，按默认 {default_key} 处理", file=sys.stderr)
            return default_key
        return key
    if not sys.stdin.isatty():
        print(f"[{provider_label}] 区域: {default_key}（非交互终端，默认）")
        return default_key
    # default_key 可能是 cn 也可能是 global（qoder 的 QODER_REGION env），
    # 提示与「直接回车」的落点都要跟着它，别把默认写死成 cn 误导用户。
    cn_mark = "  ← 默认，直接回车即选它" if default_key == "cn" else ""
    gl_mark = "  ← 默认，直接回车即选它" if default_key == "global" else ""
    print(f"请选择 {provider_label} 登录区域（两区账号不通用）：")
    print(f"  1) 国内版 (cn){cn_mark}")
    print(f"  2) 海外版 (global){gl_mark}")
    try:
        answer = input("选择 [1]: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return default_key
    if answer in ("2", "global", "海外", "海外版"):
        return "global"
    if answer in ("1", "cn", "国内", "国内版"):
        return "cn"
    # 直接回车或无法识别的输入 → 默认区域（而非硬编码 cn）
    return default_key


def _login_codebuddy(open_browser: bool = True, region: str | None = None,
                     **_kwargs) -> int:
    """CodeBuddy 浏览器 OAuth 登录（region=cn/global，默认 cn）。

    区域经 ``_pick_region`` 决定（``--region`` 显式 > 交互 prompt > cn），
    与 trae/qoder 一致——交互终端不给 ``--region`` 会问一句，别静默按 cn
    走：想登海外版的用户拿到一套 CN uid 后很难察觉（两区账号连错域必 401）。
    海外版（www.codebuddy.ai）与 CN 协议同构，只是换 host + 独立 session
    文件：不能写进 CN 的历史 session 路径（~/.codebuddy-session.json），否则
    首次触达的 legacy 迁移会把海外账号并进 CN 区。
    """
    import json

    from buddy_proxy.codebuddy_provider.client import CodeBuddyClient, CodeBuddyError
    from buddy_proxy.codebuddy_provider.credentials import endpoint as cb_endpoint

    region = _pick_region("CodeBuddy", region, default_key="cn")
    endpoint = cb_endpoint(region)
    if region == "global":
        session_file = Path(os.getenv("CODEBUDDY_INTL_SESSION", "")
                            .strip() or str(Path.home() / ".codebuddy-session-global.json"))
        client = CodeBuddyClient(endpoint, session_file=session_file)
    else:
        client = CodeBuddyClient(endpoint)
    # login() 只落盘 session 文件、不更新内存 session，且浏览器超时会静默返回。
    # 因此以「文件前后快照是否变化」判定登录是否真的完成：直接读内存旧会话
    # 会把超时误判成成功（旧 session 里还留着死 token），或把首登误判成失败。
    try:
        before = client.session_file.read_bytes()
    except FileNotFoundError:
        before = b""
    try:
        client.login(open_browser=open_browser)
    except CodeBuddyError as exc:
        print(f"[!] 登录失败: {exc}", file=sys.stderr)
        return 1
    try:
        after = client.session_file.read_bytes()
    except FileNotFoundError:
        after = b""
    if not after or after == before:
        print("[!] 登录未完成：浏览器授权超时或被取消，请重试", file=sys.stderr)
        return 1
    try:
        session = json.loads(after)
    except json.JSONDecodeError:
        print("[!] 登录成功但 session 文件解析失败", file=sys.stderr)
        return 1
    auth = session.get("auth") or {}
    account = session.get("account") or {}
    if not auth.get("accessToken"):
        print("[!] 登录流程结束但 session 中没有 accessToken", file=sys.stderr)
        return 1
    # 同步进多账号 store（幂等 upsert：同 uid 重登只更新凭据、顺位不变；
    # 新账号追加到 failover 末位）。session 文件本身保留——它是 CodeBuddyClient
    # 的历史落盘位置，也是迁移源，删了会破坏「老 session 首次触达自动迁移」。
    try:
        from buddy_proxy.codebuddy_provider import credentials as cb_creds

        cred = cb_creds.session_to_cred(session)
        cred["region"] = region
        ref = cb_creds.save_account_cred(cred)
        accounts = cb_creds.list_accounts()
        pos = next((i + 1 for i, a in enumerate(accounts) if a.id == ref.id), "?")
    except Exception as exc:  # noqa: BLE001 — store 写失败不该掩盖登录成功
        print(f"[!] 登录成功但写入多账号 store 失败: {exc}", file=sys.stderr)
        pos = None
    print()
    tag = "CodeBuddy 海外版" if region == "global" else "CodeBuddy"
    print(f"[OK] {tag} 登录成功（{endpoint}）")
    if account.get("nickname") or account.get("uid"):
        print(f"    账号: {account.get('nickname') or ''} uid={account.get('uid')}")
    if pos is not None:
        print(f"    failover 顺位: #{pos}（共 {len(accounts)} 个账号）")
    print(f"    会话已写入 {client.session_file}")
    return 0


def _login_trae(open_browser: bool = True, region: str | None = None, **_kwargs) -> int:
    """Trae Work (SOLO) 一键登录：自动起本地回调服务 → 打开登录页 → 自动落盘退出。

    trae.cn 授权页（auth_type=local）要求本机 18080 回调服务在线，否则页面报
    「登录失败 - 网络错误」。这里自动拉起 trae_work_login_server，回调服务会在
    **成功或失败时都写 RESULT_PATH**，CLI 立刻收割结果——不能只把「STATE 被删」
    当成功信号，那样任何失败（nonce 被冲掉 / 缺 refreshToken / 换 token 报错）
    都会让 CLI 干等到 15 分钟超时，浏览器那边却可能已经显示「登录成功」。
    手动粘贴模式保留：python3 -m buddy_proxy.auth.trae_work_login

    ``region``（cn/global）决定授权页 host；交互 tty 下未显式给值会先问一句
    （两区账号不通用，登错区拿到的是另一套 uid）。选定后写进共享 state，
    回调服务据此换 token、选 chat 网关、给落盘账号打 region 标。
    """
    import json
    import socket
    import subprocess
    import sys
    import time

    from buddy_proxy.auth.trae_work_login import (
        OUT_PATH,
        RESULT_PATH,
        STATE_PATH,
        STATE_TTL,
        build_login_url,
    )
    from buddy_proxy.trae.config import resolve_trae_region

    reg = resolve_trae_region(_pick_region("Trae", region, default_key="cn"))

    def _port_busy() -> bool:
        with socket.socket() as s:
            s.settimeout(0.3)
            return s.connect_ex(("127.0.0.1", 18080)) == 0

    def _stop(proc: subprocess.Popen) -> None:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(3)
            except subprocess.TimeoutExpired:
                proc.kill()

    def _report_ok() -> int:
        try:
            from buddy_proxy.trae.credentials import list_accounts, load_account_cred
            accounts = [a for a in list_accounts() if a.region == reg.key] or list_accounts()
            if accounts:
                cred = load_account_cred(accounts[0].id) or {}
                expires = cred.get("expires_at", "")
                expires = expires[:10] if isinstance(expires, str) else expires
                n = len(accounts)
                suffix = f"（{reg.label} · 共 {n} 个账号）" if n > 1 else f"（{reg.label}）"
                print(
                    f"[OK] Trae Work 登录完成{suffix}：uid={cred.get('uid')} "
                    f"昵称={cred.get('nickname')} 有效期至={expires}"
                )
            else:
                print(f"[OK] Trae Work 登录完成（{reg.label}）")
        except Exception:
            print("[OK] Trae Work 登录完成")
        return 0

    url, _machine_id, _device_id, _port = build_login_url(region=reg.key)
    # 本次尝试的 nonce：只认跟它对得上的 RESULT，免得上一轮迟到的结果误杀本轮
    try:
        my_nonce = json.loads(STATE_PATH.read_text()).get("nonce") or ""
    except Exception:
        my_nonce = ""
    proc = None
    if _port_busy():
        # 端口被占不一定是我们的回调服务（也可能是别的程序或旧实例）。
        # 这种情况回调可能被黑洞掉，必须明说，别让人以为「已复用」就万事大吉。
        print("[!] 18080 已被占用，将直接复用（**请确认它确实是本项目的回调服务**；")
        print("    若不是，回调会被吞掉，登录会一直停在这里）")
    else:
        proc = subprocess.Popen(
            [sys.executable, "-m", "buddy_proxy.auth.trae_work_login_server"],
            stdout=sys.stdout,
            stderr=sys.stderr,
        )
        for _ in range(30):
            if _port_busy():
                break
            if proc.poll() is not None:
                print("[!] 本地回调服务启动失败，请检查 18080 端口占用", file=sys.stderr)
                return 1
            time.sleep(0.1)

    print("=" * 60)
    print(f"Trae Work (SOLO) 一键登录 · {reg.label}")
    print("=" * 60)
    print(f"浏览器将打开 {reg.auth_host} 授权页；完成登录后会自动回跳本机落盘凭证。")
    if open_browser:
        # webbrowser 失败时静默返回 False（SSH/无 GUI 会话等，见 core.browser）
        if not open_external_url(url):
            print("[!] 无法自动打开浏览器，请手动在浏览器打开：")
    else:
        print("请手动在浏览器打开：")
    # 对齐 gemini/kimi 等流程：URL 始终回显——SSH 下兜底 open 可能把浏览器
    # 开在远端屏幕上，本地什么都看不到，链接必须能从终端拿到
    print(f"  {url}")
    print("\n[*] 等待登录完成（最长 15 分钟，Ctrl+C 取消）...")

    deadline = time.time() + STATE_TTL
    try:
        while time.time() < deadline:
            # RESULT 是权威终态（成功/失败都会写），必须最先看
            if RESULT_PATH.exists():
                try:
                    result = json.loads(RESULT_PATH.read_text())
                except Exception:
                    result = {"ok": False, "message": "登录结果文件损坏"}
                RESULT_PATH.unlink(missing_ok=True)
                # 结果带 nonce 标记：不是本轮的就丢掉继续等（上一轮迟到的结果）
                got_nonce = result.get("nonce") or ""
                if got_nonce and my_nonce and got_nonce != my_nonce:
                    continue
                STATE_PATH.unlink(missing_ok=True)
                if result.get("ok"):
                    # server 还会跑一下 Work 通道测试再退出，稍等收割它的输出；
                    # 极端情况（挂住）超时再强制清理
                    if proc is not None:
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            _stop(proc)
                    return _report_ok()
                _stop(proc)
                print(f"[!] Trae 登录失败：{result.get('message')}", file=sys.stderr)
                print(
                    "    可重试 buddy login trae；仍不行就用手动模式："
                    "python3 -m buddy_proxy.auth.trae_work_login",
                    file=sys.stderr,
                )
                return 1
            # 兜底：旧版 server 只删 STATE 不写 RESULT，仍按成功收割
            if not STATE_PATH.exists():
                if proc is not None:
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        _stop(proc)
                return _report_ok()
            if proc is not None and proc.poll() is not None:
                print("[!] 本地回调服务意外退出", file=sys.stderr)
                return 1
            time.sleep(0.5)
    except KeyboardInterrupt:
        print()

    _stop(proc)
    STATE_PATH.unlink(missing_ok=True)
    RESULT_PATH.unlink(missing_ok=True)
    print(
        "[!] 登录未完成（超时/取消）。若浏览器那边已经显示登录成功，说明回调"
        "没落到本机服务上——上面若有 [srv] 访问日志可对照；没有则表示浏览器"
        "压根没回跳（常见于授权页把回调 URL 的 query/path 改写了）。",
        file=sys.stderr,
    )
    print(
        "    可重试 buddy login trae，或手动模式："
        "python3 -m buddy_proxy.auth.trae_work_login",
        file=sys.stderr,
    )
    return 1


#: 智谱官网地址（取 key / 买套餐）。打印给人看，别写死在正文里。
def _login_qoder(open_browser: bool = True, region: str | None = None, **_kwargs) -> int:
    """Qoder 登录：官方 device flow（PKCE），全球版/CN 版通用。

    流程：打印（并尝试打开）授权链接 → 用户在浏览器里确认 → 轮询换回
    ``dt-`` device token，作为**新账号**落盘（按 email/refresh_token 命中
    时更新原账号顺位）。

    区域：``--region cn|global`` 显式 > 交互 prompt > ``QODER_REGION`` env >
    ``cn``。CN 与全球版账号不通用，连错域会 401，所以交互 tty 下会先问一句。
    """
    from buddy_proxy.qoder.config import REGIONS, default_region_key, resolve_region
    from buddy_proxy.qoder.credentials import (
        AuthError,
        account_cred_path,
        credential_to_cred,
        list_accounts,
        poll_device_flow,
        save_account_cred,
        start_device_flow,
    )

    region_key = _pick_region("Qoder", region, default_key=default_region_key())
    region = resolve_region(region_key)
    print(f"[Qoder] 区域: {region.label} ({region.key})  端点: {region.infer_base}")
    print(f"        可用 --region 切换区域：{', '.join(REGIONS)}")

    flow = start_device_flow(region)
    print()
    print("[Qoder] 请在浏览器中打开下面的链接，并用 Qoder 账号完成授权：")
    print()
    print(f"    {flow.auth_url}")
    print()
    if open_browser:
        # 静默失败统一交给 open_external_url 兜底（失败退 open 命令再回显链接）
        if open_external_url(flow.auth_url):
            print("[Qoder] 已尝试自动打开浏览器…")
        else:
            print("[Qoder] 自动打开浏览器失败，请手动复制上面的链接。")
    print("[Qoder] 等待授权中（最多 10 分钟，Ctrl-C 可取消）…")

    ticks = {"n": 0}

    def _tick() -> None:
        ticks["n"] += 1
        if ticks["n"] % 6 == 0:
            print(f"    …仍在等待授权（已等待约 {ticks['n'] * 5} 秒）")

    try:
        cred = poll_device_flow(flow, on_tick=_tick)
    except KeyboardInterrupt:
        print("\n[Qoder] 已取消。")
        return 1
    except AuthError as exc:
        print(f"\n[X] Qoder 登录失败: {exc}")
        return 1

    ref = save_account_cred(credential_to_cred(cred))
    # deviceToken 回包没有身份字段（实测）：登录后拉一次 userinfo 回填
    # name/email，UI 各处才能直接显示账号名而不是 UUID。
    from buddy_proxy.qoder.credentials import (
        backfill_identity,
        cred_to_credential,
        load_account_cred,
    )
    backfill_identity(ref.id, only_if_missing=False)
    cred = cred_to_credential(load_account_cred(ref.id) or {})
    print()
    who = cred.email or cred.name or ref.id
    print(f"[OK] Qoder 登录成功：{who}（{cred.describe()}）")
    print(f"     凭据文件: {account_cred_path(ref.id)}")
    accounts = list_accounts()
    if len(accounts) > 1:
        mine = next((i for i, a in enumerate(accounts) if a.id == ref.id), None)
        if mine is not None:
            print(f"     账号顺位: #{mine + 1}（共 {len(accounts)} 个账号，403/额度尽自动切换下一个）")
    print("     启动代理时加 --qoder（或 QODER_ENABLED=1）即可启用该通道。")
    return 0


def _ask_default_yes(question: str) -> bool:
    """问一句，默认 yes（直接回车、EOF、非交互终端都算 yes）。"""
    if not sys.stdin.isatty():
        print(f"{question}（非交互终端，默认是）")
        return True
    try:
        answer = input(question).strip().lower()
    except EOFError:
        return True
    except KeyboardInterrupt:
        print()
        return False
    return answer in ("", "y", "yes")


def _login_kimi(open_browser: bool = True, **_kwargs) -> int:
    """Kimi Code 登录：官方 device flow（浏览器打开授权链接，CLI 轮询换 token）。

    流程：device_authorization 拿 user_code + 完整验证链接 → 自动开浏览器
    （打不开就手动复制）→ 轮询换 token → 尽力补 /v1/me 的昵称 → 多账号
    落盘 ``~/.buddy-proxy/kimi/``。已有 kimi cli 导出的 token JSON 也可以
    在管理面板直接导入，不必重走授权。
    """
    from buddy_proxy.kimi.login import LoginError, login_interactive

    try:
        login_interactive(open_browser=open_browser)
    except LoginError as exc:
        print(f"\n[X] Kimi 登录失败: {exc}")
        return 1
    except KeyboardInterrupt:
        print("\n[Kimi] 已取消。")
        return 1
    return 0


def _login_raccoon(open_browser: bool = True, **_kwargs) -> int:
    """商汤小浣熊登录：手机号+密码，或粘会话 JWT。

    为什么不像其它通道那样「开浏览器授权」：小浣熊没有 OAuth 设备码流程，
    网页端只有手机号+密码。所以这里给两条路：

    1. **手机号 + 密码**（推荐）：直接调上游登录接口换会话，并把密码加密
       落盘——之后 token 过期会**自动重新登录**，不必一个月人工换一次。
    2. **粘 xhx_token**：从浏览器 DevTools 复制会话 cookie。没有密码时的
       兜底，30 天后需重取。

    多账号：重复执行即可，同一账号（同 uid）会就地更新而不会长出重复行。
    """
    import getpass

    from buddy_proxy.raccoon import login as raccoon_login
    from buddy_proxy.raccoon.credentials import AuthError, list_accounts

    existing = list_accounts()
    if existing:
        print(f"[Raccoon] 已有 {len(existing)} 个账号：")
        for i, a in enumerate(existing):
            print(f"     #{i + 1} {a.alias or a.name or a.id}")

    print("[Raccoon] 选择登录方式：")
    print("     1) 手机号 + 密码（推荐：可自动续期，不用一个月换一次 token）")
    print("     2) 粘贴 xhx_token（从浏览器 DevTools → Cookies 复制）")
    choice = input("     请输入 1 或 2（回车=1）: ").strip() or "1"

    try:
        if choice == "2":
            print("[Raccoon] 请粘贴 xhx_token（也接受整段 cookie 或 {\"access_token\": ...}）：")
            raw = input("     > ").strip()
            ref = raccoon_login.import_session(raw)
        else:
            phone = input("[Raccoon] 手机号: ").strip()
            password = getpass.getpass("[Raccoon] 密码（输入不显示）: ")
            result = raccoon_login.login_with_password(phone, password)
            token = result["access_token"]
            info = raccoon_login.fetch_user_info(token)
            nick = str(info.get("nickname") or info.get("screen_name") or "").strip()
            ref = raccoon_login.import_session(
                token, phone=phone, password=password, nickname=nick or phone)
    except AuthError as exc:
        print(f"\n[X] Raccoon 登录失败: {exc}")
        return 1
    except KeyboardInterrupt:
        print("\n[Raccoon] 已取消。")
        return 1

    print(f"[OK] Raccoon 账号已保存：{ref.name or ref.id}")
    print(f"     账号 id: {ref.id}（顺位 #{ref.priority + 1}）")
    return 0


def _login_codex(open_browser: bool = True, **_kwargs) -> int:
    """Codex（ChatGPT 订阅）登录：OAuth 回环 + PKCE。

    流程：本地起 1455 回调服务（起不来就退化为手动粘贴）→ 打印授权 URL →
    自动开浏览器（打不开就手动复制）→ 收到 code 换 token → 多账号落盘
    ``~/.buddy-proxy/codex/``。本机 Codex CLI 的 ``~/.codex/auth.json`` 也
    可以在管理面板直接导入，不必重走授权。
    """
    from buddy_proxy.codex.login import LoginError, login_interactive

    try:
        login_interactive(open_browser=open_browser)
    except LoginError as exc:
        print(f"\n[X] Codex 登录失败: {exc}")
        return 1
    except KeyboardInterrupt:
        print("\n[Codex] 已取消。")
        return 1
    return 0


def _login_kiro(**_kwargs) -> int:
    """kiro 登录：优先导入本机 auth 文件，否则走设备码。

    Kiro 的官方登录要过 AWS SSO / IAM Identity Center，设备码流程需要企业
    start URL——那个只有 Kiro 客户端自己知道。所以**优先检测本机已登录的
    auth 文件**（IDE 登录过就有），一键导入；没有才引导走设备码。
    """
    from buddy_proxy.kiro import credentials as kiro_creds
    from buddy_proxy.kiro import login as kiro_login

    print("[kiro] 检查本机 auth 文件…")
    files = kiro_login.detected_auth_files()
    if files:
        print(f"    找到 {len(files)} 份可导入的凭据：")
        for i, item in enumerate(files, 1):
            print(f"      {i}. {item['name']}  ({item['region']}, "
                  f"{item['provider'] or '未知'})  {item['path']}")
        # 非交互环境（CI/管道）直接导入最新那份
        import sys
        if not sys.stdin.isatty():
            target = files[0]
            print(f"    非交互环境，导入最新的一份: {target['name']}")
            try:
                acct = kiro_login.import_auth_file(target["path"])
            except Exception as exc:  # noqa: BLE001
                print(f"[!] 导入失败: {exc}")
                return 1
            print(f"[OK] 已导入 {acct.label}（{acct.id}）")
            return 0
        try:
            raw = input("选择要导入的序号（回车=1，q=退出）: ").strip()
        except EOFError:
            raw = ""
        if raw.lower() == "q":
            print("已取消。")
            return 1
        index = 0
        if raw:
            try:
                index = int(raw) - 1
            except ValueError:
                print("[!] 序号不合法")
                return 1
        if not (0 <= index < len(files)):
            print("[!] 序号超出范围")
            return 1
        target = files[index]
        try:
            acct = kiro_login.import_auth_file(target["path"])
        except Exception as exc:  # noqa: BLE001
            print(f"[!] 导入失败: {exc}")
            print("    若提示 refreshToken 失效，请在 Kiro IDE 里重新登录后再试。")
            return 1
        print(f"[OK] 已导入 {acct.label}（{acct.id}, {acct.region}）")
        # 探活结果（额度 + 订阅名）
        try:
            probe = kiro_login.probe_account(acct.id)
            print(f"    订阅: {probe.get('subscription') or '未知'}")
        except Exception as exc:  # noqa: BLE001
            print(f"    [!] 探活失败: {exc}")
        print("    启用通道：在启动参数里加 --kiro（或设 KIRO_ENABLED=1）后 buddy restart")
        return 0

    print("[kiro] 本机没有可导入的 auth 文件。")
    print("    推荐做法：先在 Kiro IDE 里登录一次，再回来执行 `buddy login kiro`。")
    print("    IDE 登录后凭据会出现在 ~/.aws/sso/cache/kiro-auth-token.json。")
    print()
    print("    也可以走设备码授权（需要 IAM Identity Center 的 start URL）：")
    try:
        info = kiro_login.start_device_login()
    except Exception as exc:  # noqa: BLE001
        print(f"    [!] 设备码登录不可用: {exc}")
        return 1
    print(f"    1. 打开: {info.get('verification_uri')}")
    print(f"    2. 输入验证码: {info.get('user_code')}")
    print(f"    3. 有效期 {info.get('expires_in')} 秒")
    import time
    deadline = time.time() + float(info.get("expires_in") or 600)
    interval = max(3, int(info.get("interval") or 5))
    while time.time() < deadline:
        time.sleep(interval)
        try:
            state = kiro_login.poll_device_login()
        except Exception as exc:  # noqa: BLE001
            print(f"[!] 轮询失败: {exc}")
            return 1
        status = state.get("status")
        if status == "ok":
            acct = state.get("account") or {}
            print(f"[OK] 登录成功: {acct.get('label')}（{acct.get('id')}）")
            print("    启用通道：在启动参数里加 --kiro 后 buddy restart")
            return 0
        if status == "expired":
            print("[!] 验证码已过期，请重新执行 buddy login kiro")
            return 1
    print("[!] 等待超时")
    return 1


def _login_copilot(open_browser: bool = True, *, gh_user: str = "",
                   token: str = "", **_kwargs) -> int:
    """GitHub Copilot 登录：**优先复用 gh CLI 已登录的账号**，不另开授权页。

    Copilot 没有可替换的 token 刷新链（``/copilot_internal/v2/token`` 对个人
    订阅已 403），能用的凭据就是一把 GitHub OAuth token。本机装了 gh 且已
    ``gh auth login`` 时，``gh auth token`` 拿到的就是同一把钥匙——多一步设备码
    授权只会多一个需要用户记住的浏览器标签。

    三条路（都不打印 token 本身）：

    1. ``--token gho_...``：显式给一把（脚本/CI）；
    2. 默认：列出 ``gh auth status`` 里的账号让用户选（或 ``--gh-user`` 指定），
       逐个 ``gh auth token`` → ``/user`` 探测身份 → 落盘；
    3. 没装 gh / 全失败：GitHub OAuth **device flow**（``--no-browser`` 只打印码）。
    """
    import sys

    from buddy_proxy.copilot import credentials as cpc

    def _save(raw: str, *, source: str) -> int:
        try:
            ref = cpc.save_token(raw, source=source)
        except cpc.AuthError as exc:
            print(f"[!] 导入失败: {exc}")
            return 1
        print(f"[OK] 已保存 Copilot 账号 {ref.id}（顺位 {ref.priority}）")
        return 0

    if token:
        if not cpc.is_gho_token(token):
            print("[!] 这个看起来不是 GitHub token（应以 gho_/ghp_/ghu_ 开头）")
            return 1
        return _save(token, source="token")

    if not gh_user:
        users = cpc.gh_accounts()
        if users:
            print("本机 gh CLI 已登录的账号：")
            for i, user in enumerate(users, 1):
                print(f"  {i}. {user}")
            picked: list[str] = []
            if sys.stdin.isatty():
                try:
                    raw = input("要导入哪些账号？（序号或逗号分隔，回车=全部）: ").strip()
                except EOFError:
                    raw = ""
                if raw:
                    try:
                        picked = [users[int(x) - 1] for x in raw.split(",") if x.strip()]
                    except (ValueError, IndexError):
                        print("[!] 序号不合法")
                        return 1
            for user in picked or users:
                try:
                    _save(cpc.gh_token(user), source=f"gh:{user}")
                except cpc.AuthError as exc:
                    print(f"[!] {user}: {exc}")
            return 0
        gh_user = ""
    elif gh_user:
        try:
            return _save(cpc.gh_token(gh_user), source=f"gh:{gh_user}")
        except cpc.AuthError as exc:
            print(f"[!] {exc}")
            return 1

    print("[copilot] 没有可复用的 gh 登录态，改用 GitHub device flow…")
    try:
        cred = cpc.device_flow_login(open_browser=open_browser)
    except cpc.AuthError as exc:
        print(f"\n[X] Copilot 登录失败: {exc}")
        return 1
    except KeyboardInterrupt:
        print("\n[copilot] 已取消。")
        return 1
    ref = cpc.save_account_cred(cred)
    print(f"[OK] 已保存 Copilot 账号 {ref.id}（顺位 {ref.priority}）")
    return 0


# 实现拆到 login_parts/（guides = 检查/引导型，google = Gemini/Antigravity）。
# 普通导入 re-export：测试与 __main__ 都还是按 auth.login._login_xxx 取用，
# 而且 monkeypatch.setattr(auth_login, "_login_codebuddy", ...) 要打在本模块上。
from .login_parts.guides import (  # noqa: F401,E402
    ARK_CONSOLE_URL,
    DEEPSEEK_CONSOLE_URL,
    DEEPSEEK_TOPUP_URL,
    MINIMAX_CONSOLE_URL,
    MINIMAX_PLAN_URL,
    ZCODE_CONSOLE_URL,
    ZCODE_PLAN_URL,
    _login_ark,
    _login_codearts,
    _login_comate,
    _login_deepseek,
    _login_doubao,
    _login_doubaowork,
    _login_dumate,
    _login_glm,
    _login_inkstone,
    _login_joycode,
    _login_loomy,
    _login_mimo,
    _login_minimax,
    _login_minimax_code,
    _login_qwenpc,
    _login_yuntoken,
    _login_zcode,
)
from .login_parts.google import (  # noqa: F401,E402
    _login_antigravity,
    _login_gemini,
    _print_antigravity_ready,
    _print_gemini_ready,
)

_DISPATCH = {
    "codebuddy": _login_codebuddy,
    "trae": _login_trae,
    "zcode": _login_zcode,
    "glm": _login_glm,
    "ark": _login_ark,
    "doubao": _login_doubao,
    "doubaowork": _login_doubaowork,
    "dumate": _login_dumate,
    "comate": _login_comate,
    "joycode": _login_joycode,
    "qwenpc": _login_qwenpc,
    "mimo": _login_mimo,
    "qoder": _login_qoder,
    "gemini": _login_gemini,
    "antigravity": _login_antigravity,
    "kimi": _login_kimi,
    "raccoon": _login_raccoon,
    "codex": _login_codex,
    "deepseek": _login_deepseek,
    "minimax": _login_minimax,
    "minimax-code": _login_minimax_code,
    "yuntoken": _login_yuntoken,
    "kiro": _login_kiro,
    "loomy": _login_loomy,
    "codearts": _login_codearts,
    "inkstone": _login_inkstone,
    "copilot": _login_copilot,
}


def _resolve_provider_region(raw: str, cli_region: str | None) -> tuple[str, str | None]:
    """provider 名归一 + intl 登录别名的隐含区域。

    ``traeintl``/``qoderintl``/``codebuddyintl`` 是通道 id（服务端海外版
    provider），登录侧没有独立入口——别名落到主 provider 并隐含
    ``region=global``（账号落盘打 region 标，重启后 ``intl_enabled()`` 检测到
    海外账号自动注册通道）。显式给了别的 ``--region`` 时抛 ValueError，别让
    两个信号打架。
    """
    name = raw.strip().lower()
    provider = PROVIDER_ALIASES.get(name, name)
    region = cli_region
    if name in ("traeintl", "qoderintl", "codebuddyintl"):
        if region and region != "global":
            raise ValueError(
                f"{name} 隐含 --region global（海外版），与 --region {region} 冲突")
        region = "global"
    return provider, region


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="buddy_proxy.auth.login",
        description="各上游 provider 的统一登录入口（provider 支持 workbuddy=codebuddy 别名）",
    )
    parser.add_argument("provider", nargs="?", default="codebuddy",
                        help=f"{' / '.join(KNOWN_PROVIDERS)}，默认 codebuddy")
    parser.add_argument("--no-browser", action="store_true",
                        help="codebuddy/trae/mimo/qoder/gemini/antigravity/kimi/codex 登录不自动打开浏览器，只打印链接")
    parser.add_argument("--gh", action="store_true",
                        help="copilot：复用本机 gh CLI 已登录的账号（默认就是这条路径，"
                             "加不加都一样；显式写出来便于脚本表达意图）")
    parser.add_argument("--gh-user", default="",
                        help="copilot：只导入 gh CLI 里指定的这个 GitHub 账号")
    parser.add_argument("--token", default="",
                        help="copilot：直接给一把 GitHub token（gho_...），不读 gh/keychain")
    parser.add_argument("--region", default=None,
                        help="trae/qoder/codebuddy 登录区域：cn（国内版）/ global（海外版）。"
                             "不给且是交互终端时会问一句；两区账号不通用。"
                             "traeintl/qoderintl/codebuddyintl 隐含 global")
    args = parser.parse_args()

    try:
        provider, region = _resolve_provider_region(args.provider, args.region)
    except ValueError as exc:
        parser.error(str(exc))
    handler = _DISPATCH.get(provider)
    if handler is None:
        parser.error(f"未知 provider: {args.provider}（支持: {', '.join(KNOWN_PROVIDERS)}，"
                     f"workbuddy 是 codebuddy 的别名；traeintl/qoderintl 是 "
                     f"trae/qoder 的海外登录别名）")
    if provider == "copilot":
        return handler(open_browser=not args.no_browser, region=region,
                       gh_user=args.gh_user, token=args.token)
    return handler(open_browser=not args.no_browser, region=region)


if __name__ == "__main__":
    raise SystemExit(main())
