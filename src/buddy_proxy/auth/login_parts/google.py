"""Google 系（Gemini / Antigravity）的 OAuth 登录入口。

从 ``auth/login.py`` 拆出。这类登录会复用本机 cli / agy 已有登录态，
所以逻辑比纯浏览器 OAuth 麻烦；``_ask_default_yes`` 同样经 ``_core()`` 现取
（测试是按 ``auth.login._ask_default_yes`` 打补丁的）。
"""

from __future__ import annotations

import sys


def _core():
    from .. import login as _m
    return _m


def _print_gemini_ready(cred: dict) -> None:
    print(f"[OK] gemini 登录成功: {cred.get('email') or '(未知邮箱)'}")
    print(f"     tier: {cred.get('tier')}  project: {cred.get('project_id')}")
    print("     凭据与本机 gemini CLI（~/.gemini）已互通，两边任一登录即可互用。")
    print("     启动代理时加 --gemini（或 GEMINI_ENABLED=1）即可启用该通道。")
    print("     若网关正在运行，需 `buddy restart` 才会加载新凭据。")


def _login_gemini(open_browser: bool = True, **_kwargs) -> int:
    """gemini 登录：Google OAuth（PKCE + 本地回调），免费 Code Assist 通道。

    流程与 gemini CLI 的 authWithWeb 一致：本地随机端口收回调 → code 换
    token → loadCodeAssist/onboardUser 拿托管项目 → 凭据落盘
    ``~/.buddy-proxy/gemini_oauth.json``。

    与本机 Gemini CLI 互通：两边用同一个 OAuth client，登录结果双向同步——
    进入时先读 ``~/.gemini/oauth_creds.json``，有可用登录态就问用户是否
    直接采用（默认 yes，省一次浏览器授权）；登录成功后也会把凭证按 CLI
    的格式写回 ``~/.gemini``。

    --no-browser 供远程 SSH：链接在本地浏览器打开后，把跳转的完整 URL
    粘回终端（也支持浏览器能回跳本机时直接等回调）。

    中间态（token 已保存、onboarding 没完成）不重开浏览器：直接重试
    onboarding——OAuth 授权已经成功过，再点一次纯浪费。
    """
    from buddy_proxy.gemini import cli_bridge
    from buddy_proxy.gemini.credentials import load_cred
    from buddy_proxy.gemini.login import LoginError, adopt_cli_login, login_interactive, resume_onboarding

    buddy_cred = load_cred()

    # 1) 本机 Gemini CLI 已有登录态 → 问一声，默认直接用（省一次浏览器授权）
    cli_creds = cli_bridge.load_cli_creds()
    if cli_creds is not None:
        usable, note = cli_bridge.cli_creds_usable(cli_creds)
        if usable:
            who = cli_bridge.cli_cached_email() or "未知账号"
            print(f"[Gemini] 检测到本机 Gemini CLI 已有登录态（{who}，{note}）。")
            if buddy_cred and buddy_cred.get("project_id") and buddy_cred.get("email") \
                    and buddy_cred["email"] != who:
                # 直接采用会覆盖 buddy 已有登录态——把当前账号亮出来，别让人
                # 回车之后才发现换号了
                print(f"         （当前 buddy 登录的是 {buddy_cred['email']}，"
                      f"直接采用会切换到 CLI 的账号）")
            if _core()._ask_default_yes("         直接使用它吗？（跳过浏览器授权，Y/n）"):
                try:
                    cred = adopt_cli_login()
                except LoginError as exc:
                    print(f"\n[X] 采用 Gemini CLI 登录态失败: {exc}")
                    return 1
                _print_gemini_ready(cred)
                return 0
        else:
            print(f"[Gemini] 本机 Gemini CLI 登录态不可用（{note}），改走浏览器登录。")

    cred = buddy_cred
    if cred:
        if cred.get("project_id"):
            print("[OK] gemini 已有登录态；重新登录会覆盖（换号/刷新授权请继续）。")
            print(f"     当前账号: {cred.get('email') or '(未知)'}  project: {cred.get('project_id')}")
        else:
            # 上次 OAuth 成功但 onboarding 没走完：token 还在，先试免浏览器续跑
            print("[Gemini] 检测到已保存的 token 但缺 project（上次 onboarding 未完成），")
            print("         先尝试直接续跑 onboarding（不需要再点浏览器授权）…")
            try:
                cred = resume_onboarding()
            except LoginError as exc:
                print(f"[Gemini] 续跑失败: {exc}")
                print("         如已修好账号问题仍失败，可删掉凭据文件后重新走完整登录：")
                print(f"         rm ~/.buddy-proxy/gemini_oauth.json && buddy login gemini")
                return 1
            _print_gemini_ready(cred)
            return 0

    try:
        cred = login_interactive(open_browser=open_browser)
    except KeyboardInterrupt:
        print("\n[Gemini] 已取消。")
        return 1
    except LoginError as exc:
        print(f"\n[X] gemini 登录失败: {exc}")
        return 1
    _print_gemini_ready(cred)
    return 0


def _login_antigravity(open_browser: bool = True, **_kwargs) -> int:
    """antigravity 登录：Google OAuth（PKCE + 本地回调），Antigravity 免费通道。

    流程与 gemini 登录同构，client/scopes 用 Antigravity 自己的。支持多账号：
    相同邮箱重新登录=更新凭据（failover 顺位不变），新邮箱=追加为备用账号。
    与本机 agy（Antigravity CLI）互通是单向读取：agy 的登录态在系统 keyring，
    检测到就问用户是否直接采用（默认 yes，省一次浏览器授权）；keyring 只读，
    登录结果不回写（agy 没有明文文件可写）——keyring 只有一个账号坐标，第二个
    及以后的账号走浏览器授权。
    """
    from buddy_proxy.antigravity import cli_bridge
    from buddy_proxy.antigravity.credentials import list_accounts, load_account_cred
    from buddy_proxy.antigravity.login import LoginError, adopt_cli_login, login_interactive, resume_onboarding

    accounts = list_accounts()
    if accounts:
        print(f"[Antigravity] 已有 {len(accounts)} 个账号：")
        for i, a in enumerate(accounts):
            cred_i = load_account_cred(a.id) or {}
            ok = "✓" if cred_i.get("project_id") else "（缺 project，登录时可续跑 onboarding）"
            print(f"     #{i + 1} {a.email or a.id}  {ok}")

    # 1) 本机 agy 已有登录态（keyring）→ 问一声，默认直接用
    payload = cli_bridge.load_cli_creds()
    if payload is not None:
        usable, note = cli_bridge.cli_creds_usable(payload)
        if usable:
            who = cli_bridge.cli_cached_email(payload) or "未知账号"
            print(f"[Antigravity] 检测到本机 Antigravity CLI（agy）已有登录态（{who}，{note}）。")
            known = [a.email for a in accounts if a.email]
            if who in known:
                print("             （该邮箱已在账号列表里，采用它会更新对应账号的凭据）")
            elif accounts:
                print("             （这是新邮箱，采用后会追加为备用账号）")
            if _core()._ask_default_yes("             直接使用它吗？（跳过浏览器授权，Y/n）"):
                try:
                    cred = adopt_cli_login()
                    _print_antigravity_ready(cred)
                    return 0
                except LoginError as exc:
                    print(f"\n[X] 采用 agy 登录态失败: {exc}")
                    print("             落回浏览器授权流程（与 gemini 通道同款兜底）。\n")
                    # adopt 可能已把 token 落盘（onboarding 阶段失败），刷新
                    # 后让下面的 resume 分支先试免浏览器续跑
                    accounts = list_accounts()
        else:
            print(f"[Antigravity] 本机 agy 登录态不可用（{note}），改走浏览器登录。")

    pending = next(
        (a for a in accounts
         if not (load_account_cred(a.id) or {}).get("project_id")),
        None)
    if pending is not None:
        # 上次 OAuth 成功但 onboarding 没走完：token 还在，先试免浏览器续跑
        print(f"[Antigravity] 账号 {pending.email or pending.id} 缺 project（上次 onboarding 未完成），")
        print("             先尝试直接续跑 onboarding（不需要再点浏览器授权）…")
        try:
            cred = resume_onboarding(pending.id)
        except LoginError as exc:
            print(f"[Antigravity] 续跑失败: {exc}")
            print("             如已修好账号问题仍失败，可删除该账号的凭据文件后重新走完整登录：")
            print(f"             rm ~/.buddy-proxy/antigravity/{pending.id}.json && buddy login antigravity")
            return 1
        _print_antigravity_ready(cred)
        return 0

    if accounts:
        print("[OK] antigravity 已有登录态；继续登录：相同邮箱=更新凭据，"
              "新邮箱=追加为备用账号（failover 自动切换）。")

    try:
        cred = login_interactive(open_browser=open_browser)
    except KeyboardInterrupt:
        print("\n[Antigravity] 已取消。")
        return 1
    except LoginError as exc:
        print(f"\n[X] antigravity 登录失败: {exc}")
        return 1
    _print_antigravity_ready(cred)
    return 0


def _print_antigravity_ready(cred: dict) -> None:
    print(f"[OK] antigravity 登录成功: {cred.get('email') or '(未知邮箱)'}")
    print(f"     tier: {cred.get('tier')}  project: {cred.get('project_id')}")
    print("     启动代理时加 --antigravity（或 ANTIGRAVITY_ENABLED=1）即可启用该通道。")
    print("     若网关正在运行，需 `buddy restart` 才会加载新凭据。")
