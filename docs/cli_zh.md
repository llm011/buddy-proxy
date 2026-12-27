# 命令行参考

`buddy` 是日常入口（shell 脚本，随仓库分发，不是 `uv sync` 装出来的 Python 命令）；
`buddy start` 用仓库配置好的默认通道启动，**不要**把它当 Python 模块 CLI 追加 provider 参数。
装了 launchd 服务后，`buddy start/stop/restart` 自动走 `launchctl`；否则回落到 `proxy.sh` 的 PID 管理。

---

## `buddy` 命令

```bash
./buddy install            # 一次性：把 buddy 装到 PATH（之后可全局用）
buddy start                # 启动（若未运行）并打开 http://127.0.0.1:8787/ui
buddy stop | restart | status | logs
buddy ui                   # 只开管理界面（必要时先拉起服务）
buddy login [provider]     # 上游登录 / 自检
buddy usage                # 各通道各账号的套餐、剩余额度、重置与到期
buddy logs                 # 请求统计：成功率、延迟分位、TTFT、token、缓存、积分
buddy doctor               # 体检：服务 / 设置文件 / 通道账号 / 指标文件 / 磁盘
buddy update               # 更新到最新代码（git pull → uv sync → restart）
buddy proxy [provider] [addr|direct]   # 按通道配出站代理
buddy service install | status | uninstall   # 注册成 macOS launchd 服务
```

`PROXY_HOST`（默认 `127.0.0.1`）、`PROXY_PORT`（默认 `8787`）、`PROXY_EXTRA_ARGS`
对 `start` 和 `service install` 同时生效。

### `buddy login` 支持的通道

```
codebuddy (=workbuddy, =cb, =codebuddyintl 海外)   trae (=traeintl 海外)   qoder (=qoderintl 海外)
zcode    glm    ark    doubao    dumate    comate    joycode    qwenpc    mimo
gemini (=gemini-cli)   antigravity   kimi   raccoon   codex   copilot   deepseek   minimax   yuntoken
kiro     loomy    inkstone    codearts
```

**三个通道没有 `login` 子命令**：AI Studio 与 ZCode Start 用 API key（`GEMINI_API_KEY` /
`ZCODE_API_KEY`），RunningHub 靠自己的 key —— 它们不走交互式登录，敲 `buddy login aistudio`
只会被 shell 白名单拒掉。`inkstone` 能敲但**不是登录**：网页登录强制阿里云验证码，脚本过不去，
这条命令只是读桌面端已登录的凭据做体检。

`trae` / `qoder` / `codebuddy` 接受 `--region cn|global`（两个区的账号各自独立）；
`traeintl` / `qoderintl` / `codebuddyintl` 就是 `--region global` 的别名 —— 登了海外账号
会同时启用对应的海外通道，在管理页各占一张额度卡。

---

## `buddy usage` —— 查额度

```bash
buddy usage                       # 全通道 → 全账号：套餐项、剩余、重置、到期
buddy usage -p trae -p qoder      # 只看这几个通道（id 见 `buddy usage --list-providers`）
buddy usage -a '#2'               # 只看 2 号账号（`#N` 由 buddy usage 自己打印）
buddy usage --refresh kimi        # 强制走上游真刷新（默认读管理面板缓存）
buddy usage --json                # 结构化输出，给脚本用
```

- 数据 = 管理页 `/ui/api/benefits` 的面板缓存 **合并本地账号状态**。冷却、
  「凭据 24 小时内过期」只在本地有 —— 一个刚吃了 429 正在冷却的账号，
  光看额度会显示「还剩 80%」，看着完全正常。
- 服务没起时仍会列出本地已知账号（只读、不联网），并提示 `buddy start` 才查得到额度。
- 退出码：`0` 一切正常；`2` 有需要留意的（临近到期 / 余额低）；`1` 执行失败。
  方便 `buddy usage -p trae || notify`。

---

## `buddy logs` —— 查请求

```bash
buddy logs                        # 全历史统计：总量、成功率、p50/p90/p95/p99、TTFT、token + 缓存命中、积分
buddy logs --today                # 或 --days 3 / --start 2026-11-01 --end 2026-11-07
buddy logs -p codebuddy -m claude-sonnet-4-5
buddy logs -a '#2' -n 50          # 某个账号最近 50 条请求
buddy logs --csv > logs.csv       # 过滤后的全部行，机器可读
buddy logs --json
buddy logs --raw                  # 纯 tail -f 服务日志（老行为）
buddy logs -f                     # 实时：先回放最近 20 条，再流式追加（Ctrl-C 停）
buddy logs -f -p antigravity -a '#2' -n 0    # 只要某个账号的新请求，不回放
```

- 数据源是磁盘上的 `metrics.jsonl` + 按日归档 —— 和 `/ui/api/logs` 同一批行，
  所以**服务挂了也能查历史**，而那正是最需要查的时候。
- `-f/--follow` 跟的是**请求记录**而不是服务事件日志，因为只有前者带
  通道 / 模型 / 客户端 / 账号。过滤条件与统计视图共用同一套谓词，所以数字和行永远对得上。
  它跟随当前 inode（轮转后的新文件也能接上），Ctrl-C 以 130 退出；`-f` 与 `--csv` 互斥。
- `-p/-m/-c/-a` 是精确匹配；`-a '#2'` 同时匹配记录里没带 `#` 的账号。
- 账号维度那张表只有同一个 id 出现在多个通道下时才显示通道列，并折叠长 UUID ——
  目的是一眼认出某个坏账号，不是把 36 位 id 铺满屏。

---

## `buddy doctor` —— 体检

```bash
buddy doctor
buddy doctor --json
```

检查服务是否在监听、设置文件能否解析、通道账号状态、指标文件、磁盘。

> **退出码非零**的两种情况里，有一种特别值得单独提：`settings.json` 解析失败。
> `load_settings()` 为了「一个逗号写错不至于把网关搞挂」会**静默忽略**坏文件 ——
> 代价是你所有的开关会一次性退回默认值，而且**没有任何提示**。这里是你唯一能看见它的地方。

---

## `buddy update`

在安装它的仓库里 `git pull --ff-only` → `uv sync` → 重启服务。

- **有未提交的改动就拒绝运行**：它不会 stash、不会 merge、不会碰你在途的工作。
  未跟踪的临时文件会被忽略（与网页更新按钮的前置检查一致）。
- `--ff-only` 意味着分支分叉时**响亮地失败**而不是造一个意外的 merge commit；
  报错原文（`Not possible to fast-forward` vs `Could not read from remote`）原样保留，
  好让你分清「分叉了」和「远端连不上」。
- `uv sync` 失败时**服务保持运行**，不会重启到一堆坏依赖上。

---

## `proxy.sh`

`buddy` 内部就是调它；想要更细的控制可以直接用：

```bash
./proxy.sh start          # 后台启动，立即返回
./proxy.sh stop | restart | status | logs | ui
./proxy.sh login codebuddy

./proxy.sh start -p 9000 -H 0.0.0.0
PROXY_PORT=9000 PROXY_EXTRA_ARGS="--desensitize --optimize-context" ./proxy.sh start
```

- 自动探测 `.venv/bin/python`（优先项目 venv）。
- **常驻 supervisor + 零停机滚动重载**（`buddy_proxy.core.supervisor` / `gatewayctl`）：
  `start` 之后端口由常驻 supervisor 持有的监听 socket 占着，服务是它的 worker
  子进程（继承同一个 fd）。`restart` **不再先停后启**：先拉起第二个 worker、等它
  `/health` 返回 200 且就绪（`BUDDY_PROXY_READY_FILE` 就绪标记，uvicorn 已 accept）
  才给旧 worker 发 SIGTERM 让它在后台慢慢排空旧连接——监听端口全程不关，
  **重启全程 0 个 Connection refused**，在飞的长流不会被硬掐。worker 意外退出
  （OOM/崩溃）时 supervisor 1~2s 内自动拉起（指数退避 1/2/5/15/60s）。显式
  `stop` 才真正停（并通知 supervisor 不再自动拉起）。
- **按端口全局互斥 + 冷却**：状态/锁/supervisor 控制 socket 放**全局共享**目录
  `~/.buddy-proxy/instances/<port>/`（不再放各 worktree 自己的 `logs/`），
  同一 (host, port) 的 start/stop/restart 用 `fcntl.flock` 串行化，多 worktree
  同时 `restart` 不再互相踩踏；restart 还有最小冷却间隔（默认 1s，
  `BUDDY_PROXY_RESTART_MIN_INTERVAL` 可调）防雪崩。状态目录可用
  `BUDDY_PROXY_STATE_DIR` 覆盖（测试用 tmp_path 隔离，绝不碰真实状态）。
- **彻底去掉全机 `pattern_kill`**：stop/restart 路径只定向处理「端口监听者」与
  「本实例 pid」，每次 kill 前都核对命令行；不再 `ps` 扫全机按 host/port 批量
  `kill -9`（那是跨 worktree 误杀正式 8787 的根因）。`pattern_kill` 仅保留函数
  定义与它的单测，lifecycle 路径不再调用。
- 优雅 `kill`，45 秒不退再 `kill -9`（supervisor 对旧 worker 不设 45s 强杀：
  uvicorn 的 `timeout_graceful_shutdown=30` 自己管上限；显式 stop 最多等 300s）。
- 源码树运行时，`lifecycle.jsonl` 的 `version`（以及 `proxy.log` / `buddy-proxy.jsonl` 的
  `app_version`）读仓库根 `pyproject.toml` 的 `project.version`（wheel 安装时回退
  `importlib.metadata`），auto-bump 版本号不用重装包就能读到最新值。
- **一次性上线切换**（重要）：旧版本 8787（升级前跑着的那个）还占着端口、没有
  supervisor，新的滚动重载要**等它被 supervisor 接管后**才生效。所以从旧版本切到
  新版本需要 owner 在方便时做**唯一一次**人工切换——`buddy stop` + `buddy start`
  （或重启一次 launchd 服务），让 8787 变成「supervisor + worker」结构（这一次
  会有短暂中断，之后所有 `buddy restart` / `proxy.sh restart` 都是零停机滚动
  重载，不再断流）。之后无论哪个 worktree 调 restart，都走同一套全局锁 + 滚动
  重载，不会再断流或误杀。

---

## Python 侧参数（`python -m buddy_proxy`）

### 通用

| 参数 | 说明 |
|---|---|
| `--host HOST` | 绑定地址，默认 `127.0.0.1`（仅回环）。**`/v1/*` 没有任何鉴权**，暴露到 `0.0.0.0` 等于让局域网任何人花你的订阅额度 —— 只在有防火墙或鉴权反代时才显式传 |
| `--port PORT` | 绑定端口，默认 `8787` |
| `--log-file PATH` | JSONL 日志（默认 `<项目>/logs/buddy-proxy.jsonl`） |
| `--default-model MODEL` | 请求没带 `model` 时用哪个。首次启动写入设置文件，之后以 `~/.buddy-proxy/settings.json` 为准 |
| `--default-provider NAME` | 裸名没命中任何通道时的兜底通道（默认 `codebuddy`） |
| `--desensitize` | 开启脱敏（**推荐**） |
| `--optimize-context` | 开启上下文压缩（Codex 场景推荐） |
| `--login` | 启动时开浏览器登录 |
| `--no-browser` | 不自动开浏览器。隐式 / 后台重新认证（例如自动打卡轮询）**无论何时**都不开浏览器也不打印登录链接，只落一行 `[Auth] ...`；真要交互式登录链接请显式 `--login` |
| `--verbose-llm` | 展开的安全诊断（**绝不**记录请求 / 响应体、token、UID） |
| `--mock-dir DIR` | 用录制的 fixture 提供服务（测试用） |
| `--session-file PATH` | CodeBuddy 会话文件 |

### 通道开关

每个都有对应的环境变量 `<通道>_ENABLED=1`（与开关等价）。

| 开关 | 通道 |
|---|---|
| `--trae` | Trae（CN / 海外 / PAT 三通道） |
| `--qoder` | Qoder（CN / 海外） |
| `--codebuddy` | CodeBuddy（默认通道，无需开关） |
| `--kimi` | Kimi Code 订阅 |
| `--antigravity` | Google Antigravity 免费额度 |
| `--gemini` | Gemini CLI / Code Assist 免费额度 |
| `--aistudio` | Google AI Studio（**按次计费**） |
| `--codex` | ChatGPT 订阅（Responses 协议） |
| `--copilot` | GitHub Copilot 订阅 |
| `--codearts` | 华为云 CodeArts Agent |
| `--comate` | 百度文心快码 |
| `--kiro` | AWS CodeWhisperer / Kiro |
| `--raccoon` | 商汤小浣熊 |
| `--doubao` | 豆包（驱动桌面 App 的 CDP） |
| `--dumate` | 百度搭子 |
| `--joycode` | 京东 JoyCode |
| `--qwenpc` | 千问办公 |
| `--mimo` | 小米 MiMo |
| `--loomy` | 讯飞 Loomy |
| `--inkstone` | 书生·端砚 |
| `--zcode` | 智谱 ZCode |
| `--glm` | 智谱 GLM 官方 Coding Plan |
| `--zcode-start` | ZCode Start Plan |
| `--ark` | 火山方舟 |
| `--deepseek` | DeepSeek 官方 API |
| `--minimax` | MiniMax 官方 API |
| `--minimax-code` | MiniMax Code（`mcode-public` 设备码 OAuth，走桌面端托管网关；Token Plan 计费、闲时 0.5×、接口化每日签到） |
| `--yuntoken` | 自建聚合网关 |
| （无开关） | RunningHub —— 启动时无条件注册，没有 `--runninghub` 也没有 `RUNNINGHUB_ENABLED`。要停用就在管理页的通道开关里关掉，或往 `~/.buddy-proxy/settings.json` 的 `disabled_providers` 里加 `"runninghub"` |

> **不想改启动参数？** 管理页「设置 → 通道」里列出了**全部**已知通道，没注册的标
> 「未启用」。有独立开关的可以直接勾选（写进 `~/.buddy-proxy/settings.json` 的
> `enabled_providers`，`buddy restart` 后注册）；没有独立开关的（`codebuddy` /
> `runninghub` / `traepat` / `traeintl` / `qoderintl` / `codebuddyintl`）灰掉不可勾，
> 旁边那行提示就是它真实的开法。

> **易变信息（模型名、单价、套餐内容）刻意不列在这张表里** —— 查
> [docs/README_zh.md](README_zh.md) 对应的通道页。

---

## 环境变量

### 通用

`BUDDY_PROXY_HOST` / `BUDDY_PROXY_PORT` / `BUDDY_PROXY_LOG_FILE` /
`BUDDY_PROXY_SETTINGS`（设置文件路径）/ `BUDDY_PROXY_STATE_DIR`（状态目录）/
`BUDDY_PROXY_ADMIN_OPEN=1`（解除管理接口的 localhost 限制，**自担风险**）/
`PROXY_DEFAULT_PROVIDER` / `CODEBUDDY_ENDPOINT` / `CODEBUDDY_MODEL` /
`BUDDY_CLIENT_NAMES_FILE`（请求日志里的客户端名映射）。

### 凭据

| 通道 | 凭据来源（按优先级） |
|---|---|
| Ark | `ARK_API_KEY` / `~/.buddy-proxy/ark_api_key` |
| DeepSeek | `DEEPSEEK_API_KEY` / `~/.buddy-proxy/deepseek_api_key` |
| MiniMax | `MINIMAX_API_KEY` / `~/.buddy-proxy/minimax_api_key` |
| GLM | `GLM_API_KEY` / `~/.buddy-proxy/glm_api_key` |
| ZCode | `ZCODE_API_KEY` / `~/.zcode/...` |
| yuntoken | `YUNTOKEN_API_KEY` + `YUNTOKEN_BASE_URL`，或 `~/.buddy-proxy/yuntoken_api_key` + `yuntoken.json` 的 `base_url` |
| AI Studio | `GEMINI_API_KEY` / `~/.buddy-proxy/aistudio_key` |
| MiMo | `MIMO_API_KEY` / `MIMO_BASE_URL` |
| Comate | `COMATE_LICENSE` 或 App 登录态 |
| Trae | `TRAE_TOKEN` / `TRAE_USER_ID`（跳过 IDE 解密） |

所有凭据文件 `0600`，状态目录 `0700`。

### 调参

| 变量 | 作用 |
|---|---|
| `ARK_UPSTREAM_PROTOCOL` | `auto` / `responses` / `chat`；**强制指定时不做降级** |
| `AISTUDIO_PROXY` | `auto`（默认）/ `direct` / `http://host:port`；`direct` 是明确要求，不会被当成「没配」回落 auto |
| `AISTUDIO_FLEX_COOLDOWN_SCALE` | 缩放 flex 被拒后的退避记忆，设 `0` 关闭 |
| `AISTUDIO_DEFAULT_REASONING` | 设 `none` 省 thinking token（按输出计费） |
| `QWENPC_UPSTREAM_READ_TIMEOUT` / `QWENPC_UPSTREAM_IDLE_TIMEOUT` | **导入时求值，改完必须重启** |
| `TRAE_PAT_PACE_MAX_WAIT_S` | PAT 限流窗口满时的最长等待（默认 30s） |
| `WB_TRAE_HEARTBEAT_INTERVAL` | 等缓冲响应时的心跳间隔（默认 45s，`0` 关） |
| `WB_TRAE_NATIVE_TOOLS` | 默认 `1` 走原生 function calling；`0` 回落文本协议 |
| `WB_TRAE_IDE_VERSION_CODE` | Trae 客户端版本头（默认 `20260212`，对齐官方 Trae CN 3.4.44 的 `Trae/<appVersion>` 与 `x-ide-version-code`）—— 上游按它分模型能力，模型突然 4001 就调高 |
| `WB_TRAE_NONSTREAM_MAX_S` / `WB_TRAE_SEMANTIC_TIMEOUT` / `WB_TRAE_TOKEN_KEEPALIVE_S` | 非流式聚合上限 / 语义超时 / 后台 token 刷新间隔 |

---

## 状态目录

首次运行创建 `~/.buddy-proxy/`（`0700`，`BUDDY_PROXY_STATE_DIR` 可改）：

```
settings.json           默认模型、停用/隐藏模型、停用通道、各通道负载均衡开关、时间窗、模型顺序
trae_work.json          Trae Work 凭据
trae_pat_token.json     Trae PAT token 缓存
ark.json                火山方舟接入点表（模型名不进代码）
ark_api_key / deepseek_api_key / minimax_api_key / glm_api_key / yuntoken_api_key / aistudio_key
yuntoken.json           自建网关的 base_url
buddy_client_names.json 客户端名映射
```

**里面有凭据 —— 别进备份、别进版本库。** 启动时会打印解析出的路径 `[State] ...`。