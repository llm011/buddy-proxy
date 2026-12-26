"""检查/引导型通道的登录入口。

从 ``auth/login.py`` 拆出：这一组不自己跑 OAuth，多数是检查本机已有凭据、
打印配置指引，或复用别的客户端登录态。

交互辅助运行时经 ``_core()`` 从 ``auth.login`` 现取：测试是
``monkeypatch.setattr(auth_login, "_ask_default_yes", ...)`` 打的补丁，
直接 import 会拿到旧对象、patch 静默失效。
"""

from __future__ import annotations

import sys
from pathlib import Path


def _core():
    from .. import login as _m
    return _m


ZCODE_CONSOLE_URL = "https://bigmodel.cn/usercenter/proj-mgmt/apikeys"
ZCODE_PLAN_URL = "https://bigmodel.cn/glm-coding"

#: DeepSeek 开放平台地址（取 key / 充值余额）。同上：打印给人看，不写死在正文。
DEEPSEEK_CONSOLE_URL = "https://platform.deepseek.com/api_keys"
DEEPSEEK_TOPUP_URL = "https://platform.deepseek.com/top_up"

#: 火山方舟控制台取 key 的入口；与 zcode/deepseek 一样只打印，不落任何凭据。
ARK_CONSOLE_URL = "https://console.volcengine.com/ark/region:ark+cn-beijing/apiKey"

#: MiniMax 开放平台地址（取 key / 开通 Coding Plan）。同上：只打印给人看。
#: 写最终落点的短地址（2026-12-13 实测 200）：旧域名 platform.minimaxi.com 会
#: 302 到 platform.minimax.cn / www.minimax.cn，长地址换域名后照样能开，但贴进
#: 终端或文档里会跟着跳转漂走。
MINIMAX_CONSOLE_URL = "https://platform.minimax.cn/console/keys"
MINIMAX_PLAN_URL = "https://www.minimax.cn/m-plan"


def _login_zcode(**_kwargs) -> int:
    """zcode 无交互登录：凭据是 API key，这里检查配置并打印指引。

    zcode 没有可自动化的浏览器登录：它要的是智谱官网签发的 coding-plan
    API key，而签发入口在控制台里需要人工点（本项目的 key 也不算 OAuth
    凭据，没法用 device flow 换）。所以这个子命令的职责就是**把怎么拿到
    key 说清楚**——光打印一个文件路径，用户不知道该去哪儿取。
    """
    from buddy_proxy.providers.zcode import resolve_credentials, secret_file_path

    key, base = resolve_credentials()
    if key:
        print(f"[OK] zcode 凭据已配置: {key[:6]}***{key[-4:]}  base: {base}")
        print("     zcode 用 API key 认证，无需登录；换 key 改下面任意一处即可：")
        print("     1. 环境变量 ZCODE_API_KEY")
        print(f"     2. 文件 {secret_file_path()}（首行裸 key 或 name=value）")
        print("     3. 本机 ZCode CLI 登录 coding-plan（读 ~/.zcode/v2/config.json）")
        print(f"     控制台（换 key）: {ZCODE_CONSOLE_URL}")
        return 0
    print("[!] zcode 未配置凭据。它要的是智谱 coding-plan API key，不是账号密码。")
    print()
    print(f"    ① 领 key：{ZCODE_CONSOLE_URL}")
    print("       登录智谱账号 → 新建 API Key → 复制（形如 xxxxxxxx.yyyyyyyy 两段）")
    print(f"       还没有 coding-plan 套餐的话先开通：{ZCODE_PLAN_URL}")
    print("    ② 配到本机，任选一种：")
    print("       a) 环境变量（临时）：export ZCODE_API_KEY=<粘贴 key>")
    # 用 `>` 不用 `>>`：读取只认第一个非空行，追加会让旧 key 继续生效，
    # 用户换了 key 却毫无察觉。目录也一并建出来——这条命令不经过
    # __main__.main()，新机器上 ~/.buddy-proxy 可能还不存在。
    secret = secret_file_path()
    print(f"       b) 写文件（长期）: mkdir -p {secret.parent} && "
          f"echo '<粘贴 key>' > {secret}")
    print("          然后 chmod 600（key 是明文凭据）")
    print("          （`>` 是覆盖：重复配置时把旧 key 换掉，别用 `>>` 追加）")
    print("       c) 已装 ZCode CLI 的话，在 CLI 里登录 coding-plan 也行 "
          "（读 ~/.zcode/v2/config.json）")
    print("    ③ 让网关重新读取：buddy restart")
    return 1


def _login_deepseek(**_kwargs) -> int:
    """deepseek 官方渠道无交互登录：凭据是 DeepSeek 开放平台签发的 API key。

    与 glm/zcode 同属「key 型」通道——没有账号密码可登、也没有可实现的
    OAuth/device flow（key 在控制台人工签发），所以本子命令的全部价值就是把
    「去哪儿领、怎么配、怎么验证」说清楚。除了对话用的 ``--deepseek``，顺带
    提一句 ``/v1/tools/search``、``/v1/tools/fetch`` 用的也是这把 key——用户
    常以为那是两个独立服务，不知道配一次两处都能用。
    """
    from buddy_proxy.providers.deepseek import (
        DeepSeekProvider,
        resolve_api_key,
        secret_file_path,
    )

    key = resolve_api_key()
    if key:
        print(f"[OK] deepseek 凭据已配置: {key[:6]}***{key[-4:]}")
        provider = DeepSeekProvider()
        print(f"     base: {provider.health().get('base_url')}")
        print("     deepseek 用 API key 认证，无需登录；换 key 改下面任意一处即可：")
        print("     1. 环境变量 DEEPSEEK_API_KEY")
        print(f"     2. 文件 {secret_file_path()}（首行裸 key 或 name=value）")
        print(f"     控制台（换 key）: {DEEPSEEK_CONSOLE_URL}")
        print("     这把 key 同时供 /v1/tools/search 与 /v1/tools/fetch 使用。")
        return 0
    print("[!] deepseek 未配置凭据。它要的是 DeepSeek 开放平台的 API key，不是账号密码。")
    print()
    print(f"    ① 领 key：{DEEPSEEK_CONSOLE_URL}")
    print("       登录后 → API Keys → 创建 → 复制（形如 sk-xxxxxxxx）")
    print(f"       余额/充值：{DEEPSEEK_TOPUP_URL}（官方为预付费余额，不是订阅套餐）")
    print("    ② 配到本机，任选一种：")
    print("       a) 环境变量（临时）：export DEEPSEEK_API_KEY=<粘贴 key>")
    secret = secret_file_path()
    print(f"       b) 写文件（长期）: mkdir -p {secret.parent} && "
          f"echo '<粘贴 key>' > {secret}")
    print("          然后 chmod 600（key 是明文凭据）")
    print("          （`>` 是覆盖：重复配置时把旧 key 换掉，别用 `>>` 追加）")
    print("    ③ 让网关重新读取：buddy restart（启动参数里要有 --deepseek）")
    print("       配好这把 key，/v1/tools/search 与 /v1/tools/fetch 也就同时可用了。")
    return 1


def _login_minimax_code(**_kwargs) -> int:
    """minimax-code：官方公开客户端 ``mcode-public`` 的设备码 OAuth 登录。

    与 :func:`_login_minimax` 是**两条不同的链路**：那边用开放平台签发的 API
    secret key（按 key 计费）；这边用官方公开 OAuth 客户端拿设备码，用户自己在
    浏览器里点授权，拿到的 token 与 MiniMax Code 桌面端是**同一种会话**（scope
    ``agent.default``、audience ``agent-backend``），请求打桌面端托管网关
    ``https://agent.minimax.cn/mavis/api/v1/llm/v1/messages``——按 Token Plan
    计费、闲时（北京时间 23:00–09:00）走官方 0.5 倍规则，签到接口也用同一份 token。

    **不读** MiniMax Code 桌面端的任何登录凭据。旧 CLI 流程（``oat-`` token）
    已在 2026-12 被上游拒绝（``1004 login fail``），登录时顺手把它挪到
    ``minimax_code_oauth.legacy-cli.json``，不再当有效登录。

    网关是服务端进程，**不替用户开浏览器**——只把官方给的授权链接和授权码打
    出来，用户自己复制去点；授权完成后后台轮询拿 token 并落盘。
    """
    from buddy_proxy.providers import minimax_code_oauth as oauth

    archived = oauth.archive_legacy_credentials()
    if archived is not None:
        print(f"[!] 已把旧的 CLI 凭据挪到 {archived}（上游已不再接受 ``oat-`` token），"
              "现在重新走设备码授权")

    existing = oauth.load_credentials()
    if existing:
        print(f"[OK] minimax-code 已登录  base: {oauth.api_base(existing)}")
        print(f"     scope: {existing.get('scope') or oauth.SCOPES[0]}（与桌面端同种会话）")
        print("     重新登录直接再跑一次本命令（会覆盖旧凭据）")
        return 0

    try:
        session = oauth.start_device_login()
    except oauth.MiniMaxCodeAuthError as exc:
        print(f"[X] 申请授权码失败: {exc}", file=sys.stderr)
        return 1

    print("[MiniMax Code] 请在浏览器里完成官方授权：")
    print()
    print(f"    授权链接: {session.get('verification_uri_complete') or session['verification_uri']}")
    print(f"    授权码  : {session['user_code']}")
    print()
    print("    （官方公开 OAuth 客户端 mcode-public，scope 仅 agent.default；")
    print("      本通道不读取 MiniMax Code 桌面端的任何登录凭据，也不冒充桌面端）")
    print()
    print("    等待授权中…（Ctrl-C 取消）")

    try:
        creds = oauth.poll_device_login(session)
    except KeyboardInterrupt:
        print("\n[!] 已取消，未保存任何凭据。")
        return 1
    except oauth.MiniMaxCodeAuthError as exc:
        print(f"[X] 授权失败: {exc}", file=sys.stderr)
        return 1

    print(f"[OK] minimax-code 登录成功  base: {oauth.api_base(creds)}")
    print(f"     scope: {creds.get('scope') or oauth.SCOPES[0]}")
    print("     让网关重新读取：buddy restart（启动参数里要有 --minimax-code）")
    return 0


def _login_minimax(**_kwargs) -> int:
    """minimax 官方渠道无交互登录：凭据是 MiniMax 开放平台签发的 API key。

    与 glm/deepseek 同属「key 型」通道——没有账号密码可登、也没有可实现的
    OAuth/device flow（key 在控制台人工签发），所以本子命令的全部价值就是把
    「去哪儿领、怎么配、怎么验证」说清楚。
    """
    from buddy_proxy.providers.minimax import (
        MiniMaxProvider,
        resolve_api_key,
        secret_file_path,
    )

    key = resolve_api_key()
    if key:
        print(f"[OK] minimax 凭据已配置: {key[:6]}***{key[-4:]}")
        provider = MiniMaxProvider()
        print(f"     base: {provider.health().get('base_url')}")
        print("     minimax 用 API key 认证，无需登录；换 key 改下面任意一处即可：")
        print("     1. 环境变量 MINIMAX_API_KEY")
        print(f"     2. 文件 {secret_file_path()}（首行裸 key 或 name=value）")
        print(f"     控制台（换 key）: {MINIMAX_CONSOLE_URL}")
        return 0
    print("[!] minimax 未配置凭据。它要的是 MiniMax 开放平台的 API key，不是账号密码。")
    print()
    print(f"    ① 领 key：{MINIMAX_CONSOLE_URL}")
    print("       登录后 → 接口密钥 → 创建 → 复制")
    print(f"       套餐购买/查看：{MINIMAX_PLAN_URL}（Coding Plan 按 5 小时窗 + 周窗限流）")
    print("    ② 配到本机，任选一种：")
    print("       a) 环境变量（临时）：export MINIMAX_API_KEY=<粘贴 key>")
    secret = secret_file_path()
    print(f"       b) 写文件（长期）: mkdir -p {secret.parent} && "
          f"echo '<粘贴 key>' > {secret}")
    print("          然后 chmod 600（key 是明文凭据）")
    print("          （`>` 是覆盖：重复配置时把旧 key 换掉，别用 `>>` 追加）")
    print("    ③ 让网关重新读取：buddy restart（启动参数里要有 --minimax）")
    return 1


def _login_yuntoken(**_kwargs) -> int:
    """yuntoken 网关无交互登录：凭据是网关签发的 Bearer key + 网关基址。

    与 glm/deepseek 同属「key 型」通道。比它们多一步：**基址也要配**，
    且本仓库不内置默认地址（网关是部署方自己的基础设施，写死进开源代码
    等于替别人钉一份配置）。所以提示里把两件事分开说。
    """
    from buddy_proxy.providers.yuntoken import (
        _CONFIG_HINT,
        YuntokenProvider,
        config_file_path,
        resolve_api_key,
        resolve_base_url,
        secret_file_path,
    )

    key = resolve_api_key()
    base = resolve_base_url()
    if key and base:
        print(f"[OK] yuntoken 凭据已配置: key {key[:6]}***{key[-4:]}  base {base}")
        provider = YuntokenProvider()
        print(f"     网关：{provider.health().get('base_url')}")
        print("     换 key / 换网关地址改下面任意一处即可：")
        print("     1. 环境变量 YUNTOKEN_API_KEY 与 YUNTOKEN_BASE_URL")
        print(f"     2. 文件 {secret_file_path()}（首行裸 key）与 "
              f"{config_file_path()}（{{\"base_url\": ...}}）")
        print("     改完 buddy restart（启动参数里要有 --yuntoken）")
        print("     模型目录来自网关 GET /v1/models，启动后可在管理页「↻ 重新拉取」。")
        return 0
    missing = []
    if not key:
        missing.append("key")
    if not base:
        missing.append("base_url")
    print(f"[!] yuntoken 未配置完整（缺 {', '.join(missing)}）。")
    print("    它要的是网关签发的 Bearer key + 网关基址，不是账号密码。")
    print()
    print(f"    ① 问网关管理员领 API key 与基址（{_CONFIG_HINT}）")
    print("    ② 配到本机，任选一种：")
    print("       a) 环境变量（临时）：")
    print("          export YUNTOKEN_API_KEY=<粘贴 key>")
    print("          export YUNTOKEN_BASE_URL=<粘贴基址，如 http://<主机>:<端口>>")
    secret = secret_file_path()
    cfg = config_file_path()
    print(f"       b) 写文件（长期）: mkdir -p {secret.parent} && "
          f"echo '<粘贴 key>' > {secret}")
    print(f"          echo '{{\"base_url\": \"<粘贴基址>\"}}' > {cfg}")
    print("          然后 chmod 600 两个文件（key 是明文凭据）")
    print("          （`>` 是覆盖：重复配置时把旧值换掉，别用 `>>` 追加）")
    print("    ③ 确认网关可达：curl -H \"Authorization: Bearer <key>\" <基址>/v1/models")
    print("    ④ 让网关重新读取：buddy restart（启动参数里要有 --yuntoken）")
    return 1


def _login_glm(**_kwargs) -> int:
    """glm 官方渠道无交互登录：凭据是智谱控制台签发的 coding-plan API key。

    与 zcode 的差别只在凭据链：glm 不读 ``~/.zcode`` CLI 配置（两条 key 是
    独立购买的两个套餐，串了额度就对不上），所以这里指引的落点只有 env 和
    自有 key 文件两处。key 本身没有自动化签发/交换流程（控制台人工点），
    没有可实现的 OAuth/device flow。
    """
    from buddy_proxy.providers.glm import resolve_credentials, secret_file_path

    key, base = resolve_credentials()
    if key:
        print(f"[OK] glm 凭据已配置: {key[:6]}***{key[-4:]}  base: {base}")
        print("     glm 用 API key 认证，无需登录；换 key 改下面任意一处即可：")
        print("     1. 环境变量 GLM_API_KEY")
        print(f"     2. 文件 {secret_file_path()}（首行裸 key 或 name=value）")
        print(f"     控制台（换 key）: {ZCODE_CONSOLE_URL}")
        return 0
    print("[!] glm 未配置凭据。它要的是智谱 coding-plan API key，不是账号密码。")
    print()
    print(f"    ① 领 key：{ZCODE_CONSOLE_URL}")
    print("       登录智谱账号 → 新建 API Key → 复制（形如 xxxxxxxx.yyyyyyyy 两段）")
    print(f"       套餐购买/查看：{ZCODE_PLAN_URL}")
    print("    ② 配到本机，任选一种：")
    print("       a) 环境变量（临时）：export GLM_API_KEY=<粘贴 key>")
    secret = secret_file_path()
    print(f"       b) 写文件（长期）: mkdir -p {secret.parent} && "
          f"echo '<粘贴 key>' > {secret}")
    print("          然后 chmod 600（key 是明文凭据）")
    print("          （`>` 是覆盖：重复配置时把旧 key 换掉，别用 `>>` 追加）")
    print("    ③ 让网关重新读取：buddy restart")
    return 1


def _login_ark(**_kwargs) -> int:
    """ark 无交互登录：检查 API key 与本地模型表，并给出缺失项的配置指引。"""
    from buddy_proxy.providers import ark

    key = ark.resolve_api_key()
    config = ark.load_config()
    models = ark.parse_models(config)
    if key and models:
        print(f"[OK] ark 凭据已配置: {key[:6]}***{key[-4:]}  模型: {len(models)} 个")
        print(f"     base: {ark.resolve_base_url(str(config.get('base_url') or ''))}")
        print("     换 key 改 ARK_API_KEY 或 "
              f"{ark.secret_file_path()}；模型表在 {ark.config_file_path()}。")
        return 0

    print("[!] ark 配置不完整。它用火山方舟 API key + 本地模型表，不支持账号密码登录。")
    print(f"    ① 领 key：{ARK_CONSOLE_URL}")
    if not key:
        print("    ② 配 key（任选一种）：")
        print("       a) export ARK_API_KEY=<粘贴 key>")
        secret = ark.secret_file_path()
        print(f"       b) mkdir -p {secret.parent} && echo '<粘贴 key>' > {secret}")
        print("          然后 chmod 600（`>` 是覆盖，别用 `>>` 追加）")
    if not models:
        cfg = ark.config_file_path()
        print(f"    ③ 在 {cfg} 配置 models："
              '[{"id": "ds-flash", "endpoint": "ep-..."}]')
    print("    配完后 buddy restart（启动参数里要有 --ark）")
    return 1


def _login_doubao(**_kwargs) -> int:
    """豆包工作CDP：走 CDP 直连豆包工作 App，无独立登录流程。"""
    print("豆包工作CDP（doubao）provider 无独立登录：它通过 Chrome CDP 复用本机豆包工作 App 的登录态。")
    print("启动时加 --doubao（或 DOUBAO_ENABLED=1）即可，无需 proxy.sh login。")
    print("纯 HTTP 多模型渠道是 doubaowork（豆包工作）：buddy login doubaowork 可一键导入 Cookie。")
    return 0


def _login_doubaowork(**_kwargs) -> int:
    """豆包工作（doubaowork）纯 HTTP 渠道：从本机豆包桌面端导入 Cookie 账号池。"""
    from buddy_proxy.doubaowork import credentials

    print("豆包工作（doubaowork）纯 HTTP 直连渠道：从本机豆包桌面端一次性导入登录 Cookie")
    print("（会话有效约 60 天；多账号自动 failover；运行时不依赖浏览器/CDP）。")
    print()
    summary = credentials.pool_summary()
    if summary.get("accounts"):
        print(f"[现有] 账号池 {summary['accounts']} 个，可用 {summary['usable']} 个")
    result = credentials.import_from_local_state()
    if result.get("imported", 0) + result.get("updated", 0):
        print(f"[OK] 已导入/更新 {result['imported']} / {result['updated']} 个账号（uid 尾号：{result['accounts']}）")
        print("     Cookie 落盘在 ~/.buddy-proxy/doubaowork/accounts/；启动时加 --doubaowork 即可。")
        return 0
    print(f"[未就绪] {result.get('error') or '未找到已登录账号'}")
    print("     请先在本机豆包工作 App 登录，再重试 `buddy login doubaowork`。")
    return 1


def _login_dumate(**_kwargs) -> int:
    """DuMate（百度搭子）直连本地代理，无独立登录流程。"""
    from buddy_proxy.dumate import discovery

    state = discovery.describe_state()
    print("DuMate（百度搭子）provider 无独立登录：它复用本机 DuMate.app 的登录态，")
    print("经 App 内置本地代理直连 dumate-svc.baidu.com 网关。")
    print()
    if state.get("ready"):
        print(f"[OK] DuMate 本地代理已就绪：port={state.get('port')} "
              f"pid={state.get('pid')} version={state.get('app_version') or '?'}")
        print("     启动时加 --dumate（或 DUMATE_ENABLED=1）即可启用。")
        return 0
    print(f"[未就绪] {state.get('hint')}")
    print("     需要先打开并登录百度搭子桌面端，再启用 --dumate。")
    return 1


def _login_comate(**_kwargs) -> int:
    """Comate 优先只读复用官方登录态，不另造一套账号密码流程。"""
    from buddy_proxy.comate import credentials

    try:
        cred = credentials.discover()
    except Exception as exc:  # noqa: BLE001 - CLI 要把各来源的 AuthError 都变成指引
        print(f"[!] Comate 登录态未就绪: {exc}", file=sys.stderr)
        cred = None
    if cred is not None:
        print(f"[OK] Comate 凭据已就绪：{cred.display_name or '本机账号'}"
              f"（来源 {cred.source}，未打印 License）")
        print("     启动参数里加 --comate 后 buddy restart 即可使用。")
        return 0
    print("[未就绪] 请先打开并登录 Comate.app，或执行官方 `zulu login`。")
    print("     也可临时使用 COMATE_LICENSE=<你的 License>；不要在聊天或日志里粘贴它。")
    return 1
def _login_joycode(**_kwargs) -> int:
    """JoyCode 复用桌面端登录态；这里只做本机与额度链路自检。"""
    from buddy_proxy.joycode import client, discovery

    state = discovery.describe_state()
    print("JoyCode provider 无独立登录流程：请先在 JoyCode 桌面端登录。")
    if not state.get("ready"):
        print(f"[未就绪] {state.get('hint')}")
        return 1
    print(f"[OK] 本地 API 已就绪：port={state.get('port')} version={state.get('app_version') or '?'}")
    try:
        auth = client.load_auth()
        quota = client.quota()
    except (client.JoyCodeAuthError, RuntimeError) as exc:
        print(f"[登录态异常] {exc}")
        return 1
    remaining = sum(item.get("remaining", 0) for item in quota["items"])
    print(f"[OK] {auth.display_name} · 剩余积分 {remaining:g}")
    print("     启动时加 --joycode（或 JOYCODE_ENABLED=1）即可启用。")
    return 0


def _login_qwenpc(**_kwargs) -> int:
    """qwenpc 复用千问办公桌面端登录态，必要时引导 App 以 CDP 模式重启。"""
    from buddy_proxy.qwenpc import credentials

    try:
        credentials.auth_token()
    except credentials.CredentialError as exc:
        print(f"[!] qwenpc 登录失败: {exc}", file=sys.stderr)
        print("    请先安装并登录 QwenWorkCN 桌面端，再重试；首次获取凭据时"
              "App 可能提示退出并以调试模式重启。"
              "桌面端显示未登录时，先在 App 内完成扫码/登录。",
              file=sys.stderr)
        return 1
    print("[OK] qwenpc 凭据已就绪（未打印 token）")
    print(f"     缓存: {credentials.token_path()}  base: {credentials.api_base()}")
    print("     日常 token 会自动刷新；OAuth 登录态过期后重跑 buddy login qwenpc。")
    print("     启动参数里加 --qwenpc 后 buddy restart 即可使用。")
    return 0


def _login_mimo(open_browser: bool = True, **_kwargs) -> int:
    """mimo 登录：浏览器登录小米账号（官方 longPolling，免回调）。

    与 Qoder 同构——打开链接、用户登录、命令行轮询到结果自动继续，不需要
    本地回调服务（小米的 ``callback`` 要服务端签名，自建地址会被 10025 拒掉，
    见 ``mimo/login.py`` 的模块说明）。

    已经配好 API key 时不走登录：key 优先级高于 SSO，登录了也不会生效。
    """
    from buddy_proxy.mimo.credentials import resolve_api_key
    from buddy_proxy.mimo.login import LoginError, login_interactive
    from buddy_proxy.mimo.sso import load_account_cookies

    key, base = resolve_api_key()
    if key:
        print(f"[OK] mimo 凭据已配置(API key): {key[:4]}…{key[-2:]}  base: {base}")
        print("     API key 优先于 SSO 登录态；如需改用小米账号登录，请先清除：")
        print("     环境变量 MIMO_API_KEY / ~/.mimocode/auth.json / ~/.buddy-proxy/mimo_api_key.json")
        return 0

    account = load_account_cookies()
    if account is not None:
        print(f"[OK] mimo 已有可用凭据: userId={account.user_id}")
        print("     如需换号，重新运行本命令即可（会覆盖为新账号）。")

    try:
        cred, path = login_interactive(open_browser=open_browser)
    except KeyboardInterrupt:
        print("\n[Mimo] 已取消。")
        return 1
    except LoginError as exc:
        print(f"\n[X] mimo 登录失败: {exc}")
        return 1

    print(f"[OK] mimo 登录成功: userId={cred.user_id}")
    print(f"     凭据文件: {path}")
    print("     启动代理时加 --mimo（或 MIMO_ENABLED=1）即可启用该通道。")
    print("     若网关正在运行，需 `buddy restart` 才会加载新凭据。")
    return 0


def _login_loomy(open_browser: bool = True, **_kwargs) -> int:
    """loomy 登录：**复用桌面端登录态**，不在这里做账号登录。

    为什么不实现自动登录：Loomy 的 session 由讯飞账号体系签发（短信/微信/密码
    三条路，客户端里带 ``generateRequestHeaders`` 签名 + RSA 加密），而
    session 有效期 14 天——用户重登桌面端一次的成本，远低于维护一套签名登录
    链路的成本，而且登录授权本来就该发生在官方客户端里。

    本命令做三件事：读 ``auth-session.json``、确认网关可用（拉一次 ``/models``）、
    打印积分余额。登录态失效时明确提示「去桌面端重新登录」。
    """
    from buddy_proxy.loomy import credentials as loomy_creds
    from buddy_proxy.loomy.provider import LoomyProvider

    path = loomy_creds.session_file()
    try:
        session = loomy_creds.load_session()
    except loomy_creds.AuthError as exc:
        print(f"[X] {exc}")
        print(f"     登录态文件: {path}")
        print("     请在 Loomy 桌面端完成登录后重试。")
        return 1

    base_url = loomy_creds.resolve_base_url()
    print(f"[OK] 读到 Loomy 登录态: {session.display}")
    print(f"     文件: {path}")
    print(f"     网关: {base_url}")

    provider = LoomyProvider()
    try:
        provider.ensure_auth()
    except Exception as exc:  # noqa: BLE001 - 命令里给完整可读原因
        detail = getattr(exc, "detail", None) or str(exc)
        print(f"[X] 网关校验失败: {detail}")
        print("     若提示登录失效，请重新登录 Loomy 桌面端。")
        return 1

    health = provider.health()
    print(f"[OK] 网关可用，{health.get('models')} 个模型")

    try:
        balance = provider.quota()
    except Exception:  # noqa: BLE001 - 余额查不到不影响登录结论
        balance = None
    if balance:
        items = balance.get("items") or []
        if items:
            first = items[0]
            print(f"     可用积分: {first.get('remaining')} / {first.get('total')}")

    print("     启动代理时加 --loomy（或 LOOMY_ENABLED=1）即可启用该通道。")
    print("     若网关正在运行，需 `buddy restart` 才会加载新凭据。")
    return 0


def _login_codearts(open_browser: bool = True, **_kwargs) -> int:
    """CodeArts：优先桌面导入，也可重复浏览器 OAuth 添加多个账号。"""
    from buddy_proxy.codearts import credentials as creds

    try:
        if open_browser:
            from buddy_proxy.codearts.login import login_with_browser
            ref = login_with_browser(open_browser=True)
        else:
            ref = creds.import_desktop_account()
    except (creds.AuthError, KeyboardInterrupt) as exc:
        print(f"[X] CodeArts 登录/导入失败：{exc}", file=sys.stderr)
        return 1
    print(f"[OK] CodeArts 账号已保存：{ref.alias or ref.name or ref.id}（顺位 #{ref.priority + 1}）")
    print("     重复执行可添加其它账号；同账号重新导入会更新原账号。")
    print("     启动代理加 --codearts（或 CODEARTS_ENABLED=1），重启后生效。")
    return 0


def _login_inkstone(open_browser: bool = True, **_kwargs) -> int:
    """inkstone：显式打开官方 SSO 登录页，换码后保存独立账号快照。

    验证码仍在浏览器里由用户完成，不尝试复现阿里云验证码 SDK。密码可选用于
    本次自动填表，绝不落盘；``--no-browser`` 保留桌面凭据导入与体检路径。
    """
    import getpass

    from buddy_proxy.inkstone import credentials as ink_creds
    from buddy_proxy.inkstone.login import login_with_browser
    from buddy_proxy.inkstone.provider import InkstoneProvider

    if open_browser:
        account = ""
        password = ""
        if sys.stdin.isatty():
            account = input("[Inkstone] 邮箱/手机号/用户名（留空则在浏览器手动输入）: ").strip()
            if account:
                password = getpass.getpass("[Inkstone] 密码（仅本次填表，不保存）: ")
        try:
            result = login_with_browser(account, password)
        except (ink_creds.AuthError, KeyboardInterrupt) as exc:
            print(f"[X] 端砚浏览器登录失败：{exc}", file=sys.stderr)
            return 1
        print(f"[OK] 端砚登录成功：{result['label']}（账号 id={result['id']}）")
    else:
        ink_creds.import_desktop_sessions()
    accounts = ink_creds.load_sessions()
    if not accounts:
        # 枚举为空时用单账号加载**抛一次**，错误信息才具体
        # （「未找到」/「已过期」/「解密失败」），而不是笼统的「没有账号」
        try:
            ink_creds.load_session()
        except ink_creds.AuthError as exc:
            print(f"[X] {exc}")
        path = ink_creds.credential_file()
        print(f"     凭据文件: {path}" if path else f"     凭据目录: {ink_creds.credentials_dir()}")
        print("     请在书生·端砚里完成登录后重试。")
        return 1

    base_url = ink_creds.resolve_base_url()
    total_files = len(ink_creds.credential_files())
    print(f"[OK] 已导入并读取 {len(accounts)} 个端砚账号（客户端当前 {total_files} 个凭据文件）")
    for acct in accounts:
        s = acct.session
        print(f"     #{acct.index + 1} {s.display}  ({s.environment})")
        print(f"        {acct.path.name}")

    provider = InkstoneProvider()
    try:
        provider.ensure_auth()
    except Exception as exc:  # noqa: BLE001 - 命令里给完整可读原因
        detail = getattr(exc, "detail", None) or str(exc)
        print(f"[X] 网关校验失败: {detail}")
        print("     若提示登录失效，请运行 buddy login inkstone 或点额度卡「登录」。")
        return 1

    health = provider.health()
    print(f"[OK] 网关可用，{health.get('models')} 个模型  ({base_url})")

    try:
        quota = provider.quota()
    except Exception:  # noqa: BLE001 - 余额查不到不影响登录结论
        quota = None
    if quota:
        print("     额度（Token Plan 双窗口）：")
        for item in quota.get("items") or []:
            if item.get("query_failed"):
                print(f"       {item.get('label')}: {item.get('remaining')}")
                continue
            total = item.get("total")
            shown = f"{item.get('remaining')} / {total}" if total else item.get("remaining")
            print(f"       {item.get('label')}: 剩余 {shown}")

    print("     启动代理时加 --inkstone（或 INKSTONE_ENABLED=1）即可启用该通道。")
    print("     要加账号或刷新过期登录态：重跑本命令；同号更新，新号追加。")
    print("     若网关正在运行，需 `buddy restart` 才会加载新凭据。")
    return 0
