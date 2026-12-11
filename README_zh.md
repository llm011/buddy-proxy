# buddy-proxy

> 一个本地多通道模型网关：把各家 AI IDE / 编码客户端（CodeBuddy、Trae、Qoder、Gemini、Antigravity……）的订阅额度转换成标准的 **OpenAI Chat Completions**、**Responses** 和 **Anthropic Messages** 协议——让你把这些模型接到 Codex CLI、Claude Code / CC Switch、OpenCode、Grok、Oh My Pi 以及任意 OpenAI 兼容客户端上，一个端点、按模型名路由。

> **English docs: [README.md](README.md).**

---

## 特性

- **多 Provider** — 除 CodeBuddy 外，内置 **Trae**（解密 Trae IDE 登录态直连底层模型）、**ZCode**（智谱 GLM）、**GLM 官方**（BigModel Coding Plan 官方 key，与 ZCode 同上游、凭据独立）、**火山方舟**（Volcengine Ark，模型/接入点走本地 `ark.json`、不进代码，Responses 优先自动降级 chat，三协议可直连 Claude Code）、**豆包**（纯 stdlib CDP 直连豆包工作 App）、**百度搭子**（DuMate 千帆桌面端本地代理，GLM / Qwen / Kimi）、**小米 MiMo**（API key，或复用 MiMo 桌面登录态）、**Qoder**（COSY 签名纯 Python 复刻，千问3.8 / GLM / Kimi）、**Gemini**（Google OAuth，Code Assist 免费额度——登录态与本机 gemini CLI 双向互通）与 **Antigravity**（Google Antigravity 免费额度——一个 OAuth 登录通吃 Gemini 3.x / Claude / GPT-OSS，可导入本机 `agy` CLI 登录态）、**GitHub Copilot**（复用本机已登录 GitHub 账号的订阅额度，Premium 交互数进额度面板）、**DeepSeek 官方**（预付费余额，三协议原生直通）与 **yuntoken**（自建 OpenAI 兼容聚合网关，key + 基址全走本地配置、不进代码），统一经 `/v1/models` 列出、按模型名路由
- **多账号 failover** — 多数订阅通道（codebuddy / trae / qoder / kimi / codex / copilot / antigravity…）支持多账号：按登录顺位主备轮转，账号级错误（401 凭据失效 / 429 额度耗尽）自动冷却当前账号并切换下一个；逐账号额度、签到、改名 / 顺位 / 删除都在管理页操作；📌 置顶可把账号直接移到顺位 #1，图标按钮悬停时显示即时、带样式的操作提示，不再等原生 `title` 延迟弹出。额度账号卡统一使用紧凑的 `▲ ▼ …` 工具栏；置顶、改名、下线/恢复、删除及通道支持的专属操作收进同一套支持键盘的纯文字下拉菜单。CodeBuddy 国内/海外账号类型紧跟账号名：未订阅显示「普通号」，付费订阅保留到期日；资源包名称仍在额度明细中展示
- **CodeArts Agent（华为云码道）** — 用 `buddy login codearts` 浏览器授权，或在额度卡导入桌面登录态；重复登录/导入可添加多个账号，同一账号会更新而非重复。支持动态模型目录、多轮与工具调用、三种协议、逐账号积分额度和每日签到；请求日志中的积分为按目录单价与 token 计算的**估算值**，不是上游实扣流水。启动加 `--codearts`（或 `CODEARTS_ENABLED=1`）
- **协议转换** — `/v1/chat/completions`(OpenAI)、`/v1/responses`(Codex CLI)、`/v1/messages`(Anthropic / Claude Code)
- **管理界面** — 内置 Web 控制台 `/ui`：按 provider 分组管理模型、一键「设为默认启用模型」、每个模型一键测试（发条 hi）、每个模型一键复制**带通道前缀**的全名（`trae/gpt-6`、`ark/ds-flash`——正是客户端 `model` 字段该填的值；「模型顺序」页每一档也可单独复制）、按模型维度聚合请求统计图表。模型页每个 provider 标题栏及顶栏最右侧「设置」弹窗都带通道开关，导航菜单位于状态与设置之间；首次升级默认只开放 CodeBuddy / Trae，已有 `disabled_providers` 配置保留原选择。关掉后该通道调用直接 403、启动认证与额度/签到查询跳过、`/v1/models` 不再列出、额度卡与告警隐藏、顺序页对应行置灰（codebuddy 是默认兜底通道，不可停用）；RunningHub 页签也在「设置」中单独控制，默认隐藏且不影响接口；动态目录通道可点「↻ 重新拉取」，模型也可只“隐藏”（从目录/选择器消失但直接点名仍可调用，与停用不同），并能在「已隐藏」弹窗恢复。配置分别持久化在 `disabled_providers` / `hidden_models`。从任意页签启停通道都会同步刷新模型与额度状态，重新启用后顺序页不会残留旧的「通道已停用」提示。「模型顺序」页支持 📌 置顶常用卡片（可多个，最近置顶在最前）；它只保存展示偏好，不改变上游 failover 顺序。按页签懒加载，首屏不会卡在最慢的日志接口上。额度页 `fast=1` 首屏遇到签到/额度周期刚翻转时也先回旧快照、后台刷新，不等待上游；普通快照仍在翻转点同步拿新状态
- **负载均衡（可选，按通道开启）** — 多账号通道（codebuddy / qoder / trae / kimi / codex / copilot / antigravity / kiro）默认仍是固定主备顺位。额度卡标题行的「负载均衡」开关（仅该通道账号数大于 1 时出现）打开后，转发改为按**剩余积分**加权随机排序：额度多的账号被先试的概率更大。它只重排已经通过冷却 / 区域 / 单模型限流过滤的账号，所以关掉就逐字节回到旧顺序，遇到 429/403 照旧顺着后面的账号换号。权重来自进程内的额度读数（请求路径上不会同步查上游）；某账号没有新鲜读数时记一个很小的下限权重，所有账号都没读数时退回均匀随机。读数由额度页刷新，并在任一开关开着时由后台每 10 分钟预热一次。持久化在 `settings.json` 的 `load_balance`（通道 id 列表），UI 通过 `POST /ui/api/settings` 增量写入（`{"load_balance": {"<通道>": true}}`，只动这一个通道）。
- **模型列表** — `/v1/models` 返回 OpenAI 兼容的模型列表，附带每个模型的完整元数据（上下文窗口、积分倍率、输入模态 / 图片支持）；本地隐藏项会同时从该端点、管理页目录和模型顺序候选中移除。管理页模型表格支持双击模型行切换浅色高亮；该状态只存内存，浏览器刷新后清空
- **脱敏**（`--desensitize`）— 向 system 消息里的合规关键词插入零宽空格，避免后端关键词审核误拦。带客户端指纹的 harness 模板另行处理：当 system prompt 里含 CodeBuddy 会在链路层硬拦的标识（Claude Code、Codex，以及 **DeepSeek Harness** / dsh）时，整段替换成简短的「行为约定」摘要。零宽空格**绕不过** CodeBuddy 的渠道校验（`11128 Illegal API invocation from an unapproved channel`），那条路只有整段替换有效
- **消息压缩**（`--optimize-context`）— 压缩长历史 / 大 schema / 超大工具输出，大幅降低 token 消耗
- **工具调用** — 完整的 function calling 支持，自动过滤无效工具定义；`tool_choice` 在 OpenAI / Anthropic 两种形态之间统一归一化，绝不会以 object 形式发给上游
- **DSML 解析** — 自动识别并转换 DeepSeek Markup Language 工具调用
- **推理与正文分流** — Trae 非流式 Chat Completions 将上游推理保存在 `message.reasoning_content`，不混入回答正文；仅推理或工具调用响应也保留该字段，供兼容客户端读取。这不会主动开启 thinking，也不保证每个上游都返回推理。Trae 原生历史转换目前不透传输入 `reasoning_content`，因此出口保留推理及入口多轮 200 不证明推理已回传 Trae 上游，也不构成 DeepSeek 官方严格回传验收。Trae 流式/非流式均保留上游 usage 扩展和显式缓存零值；缺失的缓存证据不补零，不改缓存或积分估算。
- **流式输出** — SSE 实时返回，带空闲 / 总时长双重超时保护
- **双协议** — 同一批模型同时提供 OpenAI（`/v1/chat/completions`）与 Anthropic（`/v1/messages`，即 Claude Code）；各 provider 负责把响应转回客户端要的协议

---

## 安装与启动

代理是 `src/` 下的普通 Python 包，用 [uv](https://docs.astral.sh/uv/) 安装依赖后，日常通过 `buddy` 脚本管理：

```bash
uv sync
./buddy install            # 一次性安装 buddy 命令到 PATH
buddy start                # 启动代理并打开管理页
```

管理页文件上传需要的 `python-multipart` 已列入运行依赖。拉取依赖变更后，请先 `uv sync` 再重启（或使用 `buddy update`）；单独 `buddy restart` 不会安装缺少的包。

尚未安装脚本时，在仓库目录内使用 `./buddy start`。登录上游用 `buddy login <provider>`；
`buddy` 是仓库提供的 shell 脚本，不是 `uv sync` 自动安装的 Python 命令。

首次运行会自动创建状态目录 `~/.buddy-proxy/`（权限 `0700`，可用
`BUDDY_PROXY_STATE_DIR` 整体覆盖）。机器本地的东西都在这里：`settings.json`
（默认模型、已停用/隐藏模型、已停用通道、各通道负载均衡开关、限时窗口）、Trae Work 凭证 `trae_work.json`、PAT token
缓存 `trae_pat_token.json`、yuntoken 网关的 key 与基址（`yuntoken_api_key` /
`yuntoken.json`）、客户端名映射 `buddy_client_names.json`。目录内含凭证，
注意别被备份或版本控制带走。启动时会以 `[State] ...` 打印实际路径。

首次使用：按上文说明先安装 `buddy` 包装命令，然后启动代理并按需登录：

```bash
buddy start
buddy login codebuddy
```

默认监听 `http://127.0.0.1:8787`，管理界面在 **http://127.0.0.1:8787/ui**。

### `buddy` 命令（推荐）

`buddy` 是日常使用的入口：一条命令启动 + 自动打开管理页，也可以把代理注册成 macOS 系统服务（launchd，登录自启 + 崩溃自动拉起）。

```bash
# 安装前在仓库目录里用 ./buddy；一次性安装到 PATH 后可在任意目录用 buddy
./buddy install            # 安装到 /usr/local/bin（不可写时退回 ~/.local/bin）

buddy start                # 启动（未运行时）并打开 http://127.0.0.1:8787/ui
buddy stop / restart / status / logs
buddy login [provider]     # 登录/自检上游账号（codebuddy(=workbuddy, =codebuddyintl 海外)/trae(=traeintl 海外)/zcode/glm/ark/doubao/dumate/qwenpc/mimo/qoder(=qoderintl 海外)/gemini/antigravity/kimi/raccoon/codex/copilot/deepseek/yuntoken/kiro/loomy/codearts）
                           # trae/qoder 可加 --region cn|global（两区账号不通用），其它 provider 忽略该参数；
                           # traeintl/qoderintl 是登录别名，等价 --region global；登录过海外账号会自动启用独立通道，
                           # 管理页里海外额度单独一张卡
buddy usage                # 按通道 / 账号看套餐余量、重置与到期时间
buddy logs                 # 请求统计：成功率、耗时 p50/p95、首字、token、缓存、积分
buddy doctor               # 体检：服务 / 配置 / 通道 / 指标落盘 / 磁盘
buddy ui                   # 仅打开管理页（必要时先启动）
buddy update               # 更新到最新代码（git pull -> uv sync -> 重启）

# 注册为系统服务（launchd）：登录自启、崩溃自动拉起
buddy service install      # 之后 start/stop/restart 自动走 launchctl
buddy service status
buddy service uninstall
```

- 有系统服务时 `buddy start/stop/restart` 自动转 `launchctl`，否则走 `proxy.sh` 的 pid 管理
- 环境变量 `PROXY_HOST`（默认 `127.0.0.1`，只监听回环）、`PROXY_PORT`（默认 8787）、`PROXY_EXTRA_ARGS` 对 `start` 与 `service install` 生效。`/v1/*` 代理端点**本身没有鉴权**，所以默认只绑回环；绑 `0.0.0.0` 等于让同网段任何人白嫖你的订阅额度，确需 LAN 访问请显式加 `-H 0.0.0.0` 并自行加防火墙/反向代理鉴权。
- `buddy usage` / `buddy logs` / `buddy doctor` 是查询在跑的服务用的本机工具，逐个说明见下文
- **qwenpc（千问办公）**：先安装并在 QwenWorkCN App 内完成登录，再运行 `buddy login qwenpc` 复用桌面端登录态；无需另装 `websocket-client`。需要调试端口时，工具会请求退出 App 并通过 macOS LaunchServices 重启，保留正常 GUI 登录存储上下文；若 App 弹出退出确认，请确认后重试。OAuth JWT 过期时重新执行登录即可。
- **按渠道设置出站代理**：上游默认直连。Antigravity / Gemini 需要访问 Google 服务，国内网络通常要配置本地代理，例如 `buddy proxy antigravity 127.0.0.1:7890 && buddy restart`。该设置只影响指定渠道，不会把其他国内渠道也送进代理；用 `buddy proxy` 查看配置，`buddy proxy antigravity direct` 恢复直连。端口以本机代理软件实际监听为准。
- `buddy update` 在安装来源那个仓库里跑 `git pull --ff-only` → `uv sync` → 重启服务。**已跟踪文件有未提交改动时它会直接拒绝执行**——不 stash、不 merge、不碰任何在制品，所以写了一半的改动不可能被悄悄覆盖。未跟踪的临时文件与目录不拦更新，与网页更新按钮的预检同口径；万一未跟踪文件与上游新增文件撞名，git 会拒绝拉取并明确报出撞名文件。已跟踪改动被拒时会列出对应文件，并提示 `git stash` 或提交后重试。`--ff-only` 保证本地分叉时明确报错、而不是替你造一个意外的 merge commit——报错信息里会引 git 自己的原话（`Not possible to fast-forward` 对应本地分叉，`Could not read from remote` 对应连不上远端），好让你一眼分清是哪种。`uv sync` 失败则保留服务继续运行，不会用坏掉的依赖去重启。已经是最新版本时跑它也无害：只是重新同步依赖并重启一遍。

### 终端查额度 / 日志 / 体检

管理页不是什么时候都顺手。下面三个子命令回答的是**离开 UI 之后**的问题——「每个号还剩多少」「刚才那批请求慢不慢」「服务为什么没起来」。

```bash
buddy usage                       # 每个通道 → 每个账号：额度项、剩余、重置、到期
buddy usage -p trae -p qoder      # 只看这些通道（id 见 `buddy usage --list-providers`）
buddy usage -a '#2'               # 只看 #2 号账号（`buddy usage` 里显示的 #N）
buddy usage --refresh kimi        # 真去上游强刷一次（默认读面板缓存，不会额外消耗配额）
buddy usage --json                # 结构化输出，脚本用
```

- 数据来自在跑的服务的 `/ui/api/benefits` 面板缓存，并**与本地账号状态合并**（`failover.accounts_status()`）：额度表给出各项的剩余 / 总量 / 已用% / 重置 / 到期；冷却和「凭证 24 小时内过期」只有本地知道——一个 429 冷却中的号额度面板上仍显示剩 80%，只看额度会以为能随便用。
- 服务**没起**时 `buddy usage` 仍会列出本地已知账号（纯读盘、不触网），并提示 `buddy start` 之后才能看余量。
- 退出码：`0` 正常，`2` 需要留意（临近加急到期或余额告急），`1` 执行失败。可以写 `buddy usage -p trae || notify`。

```bash
buddy logs                        # 全量统计：总数、成功率、p50/p90/p95/p99、首字、token 与缓存命中、积分
buddy logs --today                # 或 --days 3 / --start 2026-11-01 --end 2026-11-07
buddy logs -p codebuddy -m claude-sonnet-4-5
buddy logs -a '#2' -n 50          # 某个账号的最近 50 条
buddy logs --csv > logs.csv       # 筛选后的全部明细，可直接丢进表格
buddy logs --json                 # 与文本视图同一组数字
buddy logs --raw                  # 服务日志的纯 tail（老行为）
buddy logs -f                     # 实时：先回放最近 20 条，再持续输出新请求（Ctrl-C 退出）
buddy logs -f -p antigravity -a '#2' -n 0   # 只看某个账号的新请求，不回放历史
```

- 数据源是磁盘上的 `metrics.jsonl` 及按天归档，即 `/ui/api/logs` 的同一批行，所以**服务挂了也查得到历史**——那往往正是最需要它的时候。
- `-f/--follow` 跟的是**请求记录**（`metrics.jsonl`）而不是服务事件日志，因为只有前者带通道/模型/客户端/账号这些能筛的字段；纯服务日志 tail 仍是 `buddy logs --raw`。`-p/-m/-c/-a` 与统计视图同一个判据，`--days`/`--today`/`--start`/`--end` 约束回放的历史行；`-n` 是回放条数（`-n 0` 只打新请求），`--json` 每条一个 JSON。输出是列宽固定的表（表头 + 分隔线，与 `buddy logs` 明细表同一套列顺序），每行带**首字（TTFT）**、耗时、入/出 token 和**积分**（`★` 表示按 token 计价估算、不是上游实扣）；没有这些数据的行补 `—`，不当 0。跨过 0 点的按天轮转会先把旧文件尾巴读完再跟新文件（不丢也不重读），Ctrl-C 退出码 130，`--csv` 与 `-f` 互斥（报错退出 2）。
- `-p/-m/-c/-a` 为精确匹配；`-a '#2'` 同时命中记录里不带 `#` 的账号。统计和明细共用同一套筛选，数字与行数永远对得上。
- 按账号表只在同一 id 真的跨多个通道时才显示通道列，长 UUID 会折叠——目的是找出某个坏号，不是把 36 位 id 全铺出来。

```bash
buddy doctor                      # 服务 / 配置文件 / 通道账号 / 指标落盘 / 磁盘
buddy doctor --json
```

- 服务没监听或任一 `settings.json` 解析失败时退出码非 0。坏掉的 settings.json 会被服务**整份静默忽略**（所有开关退回默认值），这里是唯一能看到它的地方。
- 指标目录与 `buddy logs` 用同一套推导，所以「指标落盘」说的永远是服务真正在写的那个文件。

### 用 `proxy.sh` 后台管理

`buddy` 内部即调用 `proxy.sh`；想手动精细控制时可以直接用它：

```bash
./proxy.sh start          # 后台启动，立刻返回
./proxy.sh stop           # 停止
./proxy.sh restart        # 重启
./proxy.sh status         # 显示 PID 和监听地址
./proxy.sh logs           # tail -F 日志
./proxy.sh ui             # 确保在跑并打开管理页

# 自定义 host / port / 额外参数
./proxy.sh start -p 9000 -H 0.0.0.0
PROXY_PORT=9000 PROXY_EXTRA_ARGS="--desensitize --optimize-context" ./proxy.sh start
```

脚本行为：
- 自动检测 `.venv/bin/python`（优先使用项目 venv）
- 用 `nohup ... &` 启动，`start` 命令**立即返回**，不会阻塞终端
- PID 写到 `logs/proxy.pid`，启动输出写到 `logs/proxy.sh.log`；应用日志按天滚动（`logs/proxy.log` 与 `logs/buddy-proxy.jsonl`，保留 30 天）
- 用 Python 内核文件锁串行化完整 `start` / `stop` / `restart` 生命周期（以及 `ui` 的启动），通过同一仓库路径别名并发调用也共用锁。PID 文件跨端口共享，因此锁按仓库共享；macOS 无需安装 `flock` 命令。后台子进程不保留锁，启动失败只删除属于本次启动的 PID。
- 停止用 `kill` 优雅退出；45s 内未退出会 fallback 到 `kill -9`

## 通道（Providers）

每个通道都是可选的：有什么订阅就启用什么，`buddy login <provider>` 登录，`/v1/models` 自动合并各家目录。多个通道可同时在线；多个通道都声明的裸模型名按注册顺序解析——要钉死某一家就用显式 `<provider>/` 前缀。

### CodeBuddy（默认通道）

腾讯 CodeBuddy / WorkBuddy 订阅，走 IDE 插件认证（浏览器 OAuth，`buddy login codebuddy`，别名 `workbuddy`）。能力：

- **多账号 failover** —— 账号存于 `~/.buddy-proxy/codebuddy/`（`index.json` + 每账号一份凭据文件，0600）。同账号重登只更新凭据、failover 顺位不变；新账号追加到末位。撞 401（凭据失效）/ 429（额度耗尽，如 code 14018）时该账号进入冷却（60s / 5min，尊重 `Retry-After`）并自动切换下一个账号——单账号额度耗尽不再拖垮整个通道。历史的 `~/.codebuddy-session.json` 首次触达时自动迁移为账号 #1。
- **每日签到** —— 逐账号活动签到（连签积分），管理页聚合展示、逐账号明细；领取时把每个可领的账号都领一遍。
- **积分** —— 逐账号资源包汇总（管理页按 `CodeBuddy #N · …` 分组），每个资源包条目带**有效期**
  （「· MM-DD 到期」，从资源实例接口 `get-user-resource` 按包聚合生效中实例的最晚周期结束时刻；
  订阅包=月结周期结束、裂变包=最近一次发放的窗口结束；聚合接口失败只丢有效期、不影响额度数字），
  另有按请求粒度的消耗流水（`/ui/api/codebuddy/usage-records`）。
- 账号管理：`GET /ui/api/codebuddy/accounts` 及 `order` / `rename` / `delete` / `import` 端点；管理面板支持逐账号 ▲▼ 顺位、✎ 改名、✕ 删除。
- **面板导入 JSON** —— 额度卡右上角「⬆ 导入」选文件（可一次多选批量），导入 CodeBuddy 导出的 session JSON（`{"account": {uid, enterpriseId, nickname}, "auth": {accessToken, refreshToken, expiresAt, domain, realm}}`）；单个文件里放数组或多份 JSON 首尾相接也认。**已存在的账号直接跳过**——同区 `uid` 或 `refresh_token` 撞上既有账号就不动它，不会覆盖正在用的 token，也不改别名与顺位（重新登录走的仍是「更新凭据、顺位不变」那条路）。`auth.realm` 决定账号归 CN 还是海外区（缺失时按 `auth.domain` 猜），海外账号不会被并进 CN 区。凭据仅本机 0600 落盘，接口响应不含 token。
- **海外版（`codebuddyintl`）** —— 同上游家族、换 host：`https://www.codebuddy.ai`，2026-10 实测两边 `/v2/plugin` 协议逐字节同构。登录：`buddy login codebuddy --region global`（别名 `codebuddyintl`）；海外账号在同一账号 store 里落 `region` 标，与 CN 账号互不混用。有海外账号后重启 Buddy 自动注册通道——模型用 `codebuddyintl/<模型>` 前缀显式路由，管理页单独一张「CodeBuddy 海外版」额度卡（额度 + ✎ 改名；▲▼/✕ 仍在 CN 卡）。海外登录态写在 `~/.codebuddy-session-global.json`（绝不写 CN 的历史 session 路径，避免 legacy 迁移把海外号并进 CN 区）。模型目录不再采用桌面包中过期的 `product-ide.json`：其中 Claude 3.7/4.0、GPT-5、Gemini 2.5 已全部实测返回 11102。当前表来自海外客户端在线倍率面板并逐个用真实账号调用通过（2026-10-10），同系列只保留新一代：`hy4`（x0.00）、`gpt-5.6-sol`（x3.47）、`gpt-5.6-terra`（x1.39）、`gpt-5.6-luna`（x0.14）、`gemini-3.5-flash`（x0.99）、`glm-5.3`（x0.79）、`kimi-k3`（x1.62）。

### 豆包 Provider（可选）

除 CodeBuddy 外，内置豆包 provider（纯 stdlib CDP 直连本地「豆包工作」App，零额外依赖）：

```bash
# 启用豆包 provider（需要本机已安装并登录豆包工作 App）
buddy start
```

- **原理**：复用豆包工作 App 的登录态与内置 Chromium（CDP 直连），在页面 JS 环境 fetch
  自动注入 a_bogus 风控签名，无需扫码、无需额外凭证
- **依赖**：纯 Python 标准库，不需要 Playwright / chromium

#### 正确使用姿势（重要）

豆包通道的本质是**代理替你操作本机豆包桌面 App**（DoubaoWork.app）——通过 Chrome 调试协议
（CDP，端口 9223）连进 App 内置浏览器，以你的登录态发请求。因此有一条关键原则：

> **让代理来拉起豆包，不要自己先打开豆包 App。**

- 首次 doubao 请求（或在管理页对豆包模型点「测试」）时，代理会自动：以调试模式拉起豆包 →
  连接内置浏览器 → 导航到聊天页 → 确认登录态，之后一直复用这条连接
- 如果豆包**已经先被你打开了**（没带调试参数），代理无法给运行中的 App 追加启动参数，
  首次请求会报 502：「豆包主 App 正在运行但未开启 CDP 调试端口」。这是刻意设计
  （代理绝不强杀你正在使用的 App）

#### 常见失败与恢复

| 现象 | 原因 | 恢复 |
| --- | --- | --- |
| 502「豆包主 App 正在运行但未开启 CDP 调试端口」 | 豆包先于代理启动（或你手动开过豆包） | **完全退出豆包（Cmd+Q）→ 再点一次测试/重发请求**，代理会自动以正确参数拉起它 |
| 豆包 App 升级/重启后、或长时间空闲后请求开始报错 | CDP 连接已失效。豆包 App 回收页面渲染进程、或长时间空闲让底层 socket 静默断开时，App 和调试口（9223）看着都还活着，但聊天和签到全报 `WSClosed`。旧版本只认「启动过」这一个一次性布尔，死连接会被一直当成已就绪，**重开 App 也没用，只能重启代理** | **本版本起自愈**：WebSocket 层有了 `alive` 活体标志，命令一旦撞上死连接就把连接判死，上层随即丢掉旧 socket 再重连；断线如果发生在**还没吐出任何内容之前**，会自动重连并重试一次，所以重开 App（或等下一轮请求）就够了。只有重连也失败（App 确实不在了）才会报 409「CDP connection lost」，此时重新拉起豆包再重试即可；409 是刻意设为不可换档的，不会把模型打进冷却 |
| 豆包工作 App 点不开 / 开了又退（代理已连过豆包） | 无界面的**裸 Helper**（`--saman-from-chat=1`）和 App 共用 `~/Library/Application Support/DoubaoWork`，抢走了 Chromium 单例锁（`SingletonLock -> <host>-<pid>`）；锁即使指向已死的 pid 也不会自愈，App 就一直起不来 | 本版本起代理会**自动收掉**：复用端口上的 CDP 前先确认它不是裸 Helper，并删除失效的 `SingletonLock`/`SingletonSocket`/`SingletonCookie`。手动恢复只需三步：`kill -9 <裸Helper的pid>` → `rm -f ~/Library/Application\ Support/DoubaoWork/Singleton{Lock,Socket,Cookie}` → `open -a DoubaoWork`。**不要**用 `pkill -f "DoubaoWork Browser"`——那会连带杀掉 App 自己的内嵌 Helper |
| 401「doubao not logged in」 | 豆包内登录态失效 | 打开豆包 App 重新扫码登录 → 重试 |
| 报「请先完成豆包扫码登录」 | 首次使用尚未登录 | 代理拉起豆包后在 App 里登录，等几十秒自动就绪 |

> 实测口诀：**豆包报错，先 Cmd+Q 退出豆包，再点一次测试**。90% 的豆包通道问题这一步就解决。

#### 模型列表

- 经典通道：`doubao`（默认模型快速）、`doubao-pro`（旧别名）、`doubao-think`（深度思考）、
  `doubao-expert`（专家）——服务端固定路由到当前默认豆包模型，请求里的 model 字段会被忽略
- agent 通道（App 模型菜单同款协议，真正按模型路由，2026-09 实测）：`doubao-auto`（App「自动」）、
  `doubao-2.1-turbo`、`doubao-2.1-pro`（额度消耗更快）、`orange-5.0`（支持极高/最高推理强度）、
  `gemini-3.7-flash`、`gpt-5.6-sol`（App 内提供的第三方模型）；
  请求体可带 `reasoning_effort`（3低/4中/5高/6极高/7最高，默认 5）

#### 签到

管理页「各通道签到」里豆包占一行，勾选「自动打卡」后由打卡循环每日领取，也可点「立即打卡」。
签到走 App 内置 Chromium 的**独立签到页面连接**（`doubao/checkin.py`）：复用已打开的
`https://www.doubao.com/pc/agent-explore` webview，没有时才创建后台页并只关闭自己创建的页；
不切换聊天 target、不导航或关闭用户页面。签到会话从选择 target 到请求、清理全程串行，手动领取与后台刷新不会在同一活动页上交叉执行。2026-11-01 在 DoubaoWork 2.34.12 实测，真实活动是
campaign v3 的 `pc_incentive_task_mvp_v3` / `daily_signin`，状态用
`POST /alice/ug/campaign/v3/detail/`（body 带 `campaign_group_code`），领取用页面 SDK 同款的
`POST /alice/ug/campaign/landing/checkin`（body 为 `scene`），不是旧版猜测的 `/api/activity/*`。
详情响应先在页面内提取签到任务，避免大段 `example_cases` 被截断；已签状态不重复领取，
领取必须看到 `data.checked_in=true`，再由 detail 复查确认。上述请求去掉 `msToken` / `a_bogus`
仍实测成功，不再借其它 URL 的签名。查询只认 `{"code": 0}` 和明确的 `daily_checkin` 字段；
App 未登录或响应形状不认识时卡片显示「状态未知」（不会误画成「未签到」可点），原因写在
代理日志里（`doubao checkin …`）。

登录态**只问服务端**，不看 `localStorage.flow_web_has_login`（前端缓存，服务端会话过期后仍是
`true`）：在豆包同源页对真实聊天路由 `/chat/completion` 空 POST，401 或业务码 `710012001`
= 未登录；200 + API JSON 或带业务 `error_code` 的 SSE = 已登录；其余（无响应 / 404 / 5xx /
200 + HTML）= 未确认，按「状态未知」处理，不把探针失败说成已登录或未登录。

### 百度搭子 Provider（可选）

内置 DuMate（百度搭子 / 千帆桌面端）provider，直连本机 App 的本地 OpenAI 兼容代理：

```bash
# 启用 DuMate provider（需要本机已安装并登录 DuMate.app 且在运行）
buddy start
```

- **原理**：复用 DuMate.app 内置的本地代理（`dumate-main-server`，监听
  `127.0.0.1:<port>`），以你的百度云登录态直连 `dumate-svc.baidu.com` 网关。
  无需扫码、无需配 token——本地鉴权 key（`X-Dumate-Inapp-Key`）从运行中的
  App 进程环境自动抽取，每次 App 重启自动轮换
- **前置**：本机已安装百度搭子桌面端并登录百度云账号。**不再要求 App 处于运行中**
  （2026-11-01）：`discovery` 找不到运行中的实例时，代理会从 App 包内自己拉起一个独立的
  `dumate-main-server`——登录标识从 `auth.json` 现读、inapp key 自生成（仅本机回环），
  所以关掉桌面端也能正常转发。子进程自带「stdin 读到 EOF 就退出」的看门狗，
  故代理给它一根**自己攥着写端**的管道：子进程与代理进程同生共死，代理正常退出
  或被 `kill -9` 都干净退场、不留孤儿。设 `BUDDY_DUMATE_STANDALONE=persist` 则反
  过来——写端交给子进程自己，它活得比代理久、下次启动可复用（遗留实例按 owner
  进程登记在 `state_dir()/dumate-standalone/<owner>.json`，owner 已死的自动回收）；
  设 `off` 则关闭兜底、恢复「必须开着 App」的旧行为。`buddy login dumate` 只做状态自检
- **模型**（2026-11 抓包 + 逐个实测）：`kimi-k3`、`qwen3.8-max`、
  `deepseek-v4.1-flash`、`deepseek-v4-pro`。App 的 `dm-auto-model/text.L0` 自动路由
  及其别名（`model-text` / `model-mm` / `model-gui-use` / `deepseek-v4.1-flash`）实测
  都路由到同一个 `deepseek-v4.1-flash-low-latency` 底座，故合并成一条——真实路由目标
  用响应头 `x-dumate-gw-realmodel` 核对。上下文 192k / 输出 128k，支持
  function calling，system prompt 完全可控且如实计费（实测 9.6k 字符 system
  精确计入 prompt_tokens）。海外模型（claude/gpt/gemini）未对百度账号开放
- **签到**：自动打卡循环每日领取（`POST /api/dumate/points/loginBonus`，
  bceConsole 通道）；管理页显示累计签到积分
- **额度**：走 App 自己的 bceConsole 接口拿数字积分（`GET /api/dumate/points/quota_overview`，
  注意是下划线版；camelCase 的 `quotaOverview` 永远 500）：订阅总额/已用/剩余 +
  各积分包明细（含到期日）。标题行「剩 X / Y」取第一条有数的——即「订阅积分」汇总行，
  它本身已是下面各包的合计（`head_only`），因此**不给** `sum_items`（把它和各包一起相加
  会翻倍）。数字查询拿不到时退回本地代理的布尔态 `/api/dumate/points/remaining`
  ——这条兜底会按需拉起独立实例，所以桌面端没开也不会把额度卡刷白。额度、账号身份
  与签到走的都是本机 `auth.json` + bceConsole 登录态，与本地进程在不在无关：App 关着
  时面板照样显示账号名、「已登录」和完整明细，就绪圆点写「待命 · 首次转发自动拉起」
  （琥珀待命，不是故障）；只有「未装 / 无从拉起」才退回说明文案
- **消耗流水**：真实逐笔扣减走 `GET /api/dumate/points/records/usage`
  （`startAt`/`endAt` 是**秒级**时间戳，毫秒会 500）。面板副标题显示「今日消耗
  N 分（M 次）」；`GET /ui/api/dumate/usage-records?days=N&page=&limit=` 可查原始流水
- **协议**：OpenAI chat completions；Anthropic /v1/messages 会把 OpenAI 响应转回
  anthropic 形态（与 kimi/qoder 同一套适配器），Claude Code 可直接调用
- **依赖**：纯 Python 标准库（含零依赖 AES-256-GCM 实现解密 bceConsole cookie）

### 文心快码 Comate Provider（可选）

内置 Comate / Zulu provider，把你自己的 Comate 订阅经本地网关开放为 OpenAI、Anthropic 与 Responses 三种协议。`buddy start` 默认带 `--comate`；首次使用可运行 `buddy login comate` 做只读自检。

- **认证与多账号**：支持多个已保存 License，按添加顺序稳定主备；401/429 在尚未向客户端输出时自动切换下一账号（认证冷却 60 秒、额度冷却 5 分钟）。`COMATE_LICENSE` 是不落盘的最高优先级临时账号，和保存池按账号 hash 去重；保存凭据在 `~/.buddy-proxy/comate/`，0600。官方 CLI/IDE 的新登录态会追加，不删除旧账号。可用 `COMATE_AUTH_DIR=~/.comate-account-b zulu login` 在独立目录登录第二账号，不必退出第一账号。管理页支持追加、别名、排序、单账号删除，并按账号展示日用量。没有安装客户端时可粘贴**已从官方客户端合法取得的** License；这是导入，不是独立网页 OAuth，首次签发仍需官方 Comate / Zulu CLI 登录。凭据不会进入日志或错误正文；License 失效没有伪造的自动刷新流程。
- **模型**：按账号动态读取目录，保留上游带哈希的完整 `modelId`，对外用 `comate/<modelId>` 显式寻址；上下文、思考与 effort 能力均取自目录，不按模型名猜。首版不上传图片，公开 `attachment=false`，请求中的图片会明确标为 omitted。
- **对话与工具**：上游不是无状态裸模型，而是保存会话历史的 Zulu Agent。代理用历史哈希续用 `conversationId/taskId`，只发送新增消息；改写历史或更换 system/tools/model 时自动新建会话。客户端 tools 通过受约束的 XML 协议投影为 OpenAI `tool_calls`，工具结果下一轮回传；Comate 自带 IDE 工具不会被代理在你的机器上偷偷执行。
- **协议**：OpenAI 流式/非流式、Anthropic `/v1/messages`、Responses `/v1/responses`；上游 `TOKEN_USAGE` 归一为 token usage，认证/额度错误不会包成假成功 SSE。
- **额度与积分明细**：官方确实有消耗明细接口，但走的是**网页登录态**而不是 License。`comate.baidu.com` 个人中心的「积分使用情况 / Agent 使用情况」由 `GET /api/user/agent/balance`（各积分池 total/used/available）和 `GET /api/user/agent/usage?start=&end=&pageNum=&pageSize=`（逐笔 `usedCount` 实扣积分 + 四项 token）提供。用 License 打这两条会回 `{"status":"UNAUTHORIZED"}`（实测 2026-12-03），官方 CLI 自己也只封装了 `daily_cost`。因此在管理页粘贴一次网页 Cookie（0600 保存，不回显；也可用 `COMATE_WEB_COOKIE`）即可看到真实余额，请求日志的积分列会按时间戳把 `usedCount` 认领到对应行（唯一最近且 ≤3s，并列宁可不写，来源标 `comate_usage_records`）。没有 Cookie 时余额与明细显示**不可查询**，绝不写成 0；`daily_cost` 对多数 SaaS 账号回 `data:null`，同样如实显示不可查询——把「查不到」画成「无额度」曾导致正常转发的中转站被误标为额度耗尽，这条已由面板契约测试钉住。
- **边界**：这是 Comate 客户端使用的内部 Agent 接口，不是百度承诺稳定的公开 OpenAI API；上游升级可能要求同步协议。仅供自己的本机账号使用，不共享或转售 License。实现纯 Python，不依赖 Node 或常驻 `zulu serve`。

### Trae Provider（可选）

除 CodeBuddy 和豆包外，内置 Trae provider（解密 Trae IDE 登录态，直连底层模型）：

```bash
# buddy start 默认已启用 Trae（需本机已安装并登录 Trae IDE）
buddy start
```

- **原理**：自动解密 Trae IDE 本地存储的 tc 加密登录态（AES-128-CBC + SHA-512），
  或从 `.env` 读 `TRAE_TOKEN` / `TRAE_USER_ID`，直连 `trae-api-cn.mchost.guru`
- **模型**：目录列出已验证可用的模型名及其别名（如 `deepseek-v4-pro` → `DeepSeek-V4-Pro`，
  对外统一小写、转发时还原上游大小写敏感名；step-5 这类上游只认全小写的则原样透传），
  顺序沿用上游客户端的展示顺序。
- **原生通道（2026-09 起）**：全部请求（含纯聊天）默认走 `chat_v3` 直通——
  带 `tools` 时为原生 function calling（结构化 `tool_calls` + `role:"tool"` 历史回放），
  纯聊天无服务端 agent 预设、不再注入压制指令与泄漏清洗；原生请求遇 `4001` 会回落文本协议。
  2026-10-07 起上游整体拒绝 `chat_v3` 的**流式**请求（同 body 非流式正常），流式客户端请求
  会先降级 native 非流式重试（上游整段缓冲，仍包装为 SSE 输出），也被拒才落文本协议兜底
  （同为非流式上游调用）；兜底链用**失败后节流**对抗上游的快速重试惩罚——上游对刚失败
  （4001）的账号有惩罚窗：一次流式探测被拒会把该模型「毒」~30-60s（连非流式一并
  被拒），且窗口随连续失败拉长到数分钟。代理记住该模型最近一次 4001 时刻，此后的
  上游尝试先安静等到 25s 窗外再发（`WB_TRAE_REJECT_QUIET_S` 可调；等待不产生失败，
  窗口只衰减不增长；native 一旦成功就清掉时间戳，后续请求不再陪等），
  期间读线程照常喂心跳、客户端无感；非流式被拒时先节流原路重试
  一次、再落文本协议；被拒后该模型记 ~30 分钟 TTL 标记（`WB_TRAE_STREAM_REJECT_TTL_S` 可调；探测本身会毒化安静窗，别调太短），期间直接跳过必败的
  流式尝试，每个 TTL 窗口只有一次探测付兜底税；实测 17 个模型
  16 个原生可用（仅 glm-5-turbo 不在通道）；通道还带真实 token usage
- **依赖**：纯 Python 标准库（含零依赖 AES 兜底实现），不需要 Node.js
- **注意**：免费账号有日/周调用额度，耗尽时报 `4011`（今日用量已达上限），
  错误会以友好中文文案透传
- **海外版（`traeintl`，2026-10 起）**：`buddy login trae --region global` 登录海外账号后
  自动启用独立通道（`traeintl/<model>` 寻址、额度卡单独一张、无签到——海外上游没有签到端点）。
  模型池与 CN 是**两套**（2026-10-06 probe 实测收录；`gpt-5.2` 2026-10-07
  用户点名移除，现为 9 个）：`gpt-6-sol`、`gpt-6-luna`、`gpt-5.6-sol`、
  `gpt-5.6-terra`、`gpt-5.6-luna`、`kimi-k3`、`gpt-5.4`、
  `glm-5.2`、`minimax-m3`。协议与 CN 两处不同：`messages[].content` 必须是内容块数组
  （纯字符串上游 400 反序列化错）；function 绑定按区分表——gpt-5.6 系 / `glm-5.2` /
  `minimax-m3` 在默认 `solo_work_lite` 下 4001，自动改走 `chat_v3`。IDE 下拉里有但实测
  agent 通道全 4001 的（`gpt-6-astra` / `glm-5.3` / `deepseek-v4.1-flash` / `gemini-*-preview`）
  不收录。额度只有 **Basic 美元用量**（Pro 包，`$` 真实已用/上限）：`premium_model_fast_request_limit`
  是「快速请求档位可用」的能力位、不是可花的额度（2026-10-25 用户纠正），不铺成额度行；
  `is_hide` 的垃圾包自动过滤

#### Trae 账号工具（可选：`trae-cli`）

`trae-cli` **不是登录必需工具**。Trae Work 登录请用 `buddy login trae`：它会打开授权 URL，
在浏览器完成授权后由本地回调自动接收结果。`trae-cli` 是独立的可选工具，仅用于查询/领取签到积分、
查看权益和测试对话。在仓库目录中通过项目环境运行：

```bash
trae-cli status            # 签到/积分状态（剩余积分、今日是否已签到）
trae-cli claim             # 领取今日签到积分
trae-cli usage             # 权益/用量（总额、已用比例、权益包列表）
trae-cli chat -m glm-5.3 -q "你好"    # 发一条对话测试
```

`uv sync` 会把该命令安装到项目虚拟环境；若单独安装 Python 包，命令则位于对应 Python 环境中。
认证自动加载：优先 Work 多账号状态目录 `~/.buddy-proxy/trae/`（`index.json` + 每账号
一份 0600 cred；由 `buddy login trae` 生成/追加，按 uid/refresh_token upsert——重登同号更新、新号追加）。
历史单账号 `~/.buddy-proxy/trae_work.json`（及遗留 `~/.ethan/trae_work.json`）会在首次读取时自动
迁移为账号 #1。其次解密本机 Trae IDE `storage.json`，无需手动配置 token。

国内版 Trae Work 模型目录使用小写 ID，方便与其他 provider 的 `model_order` 统一配置；例如 `doubao-seed-evolving`、`deepseek-v4-pro`。转发时会自动转换成上游要求的大小写敏感名称（如 `Doubao-Seed-Evolving`），客户端和顺序配置无需写大写。旧模型 `kimi-k2.7-code`、`deepseek-v4-flash`、`glm-5`、`glm-5-turbo` 已从目录移除
（`glm-5.2` 与 `qwen-3.7-plus` 2026-10-25 实测重新可用，但被「代际收敛」从列表隐藏——
点名写 `trae/glm-5.2` / `trae/qwen-3.7-plus` 仍可调用）。

Work 通道多账号**主备 failover**：按登录顺位优先用 #1，账号级错误（401 凭据失效 /
429 额度）冷却 60s/5min 后自动换下一个——上游 SSE 的额度码（4008 quota exceeded /
4011 / 4021 / 4031）与鉴权码（1001 / 4010）按码映射成 429/401 进同一分类
（2026-10-06 起：此前一律 502 透传不换号，双账号一空一满也会直接报错）；
签到/额度**每账号都查都领**，管理页有
`▲▼` 顺位调整 / `✕` 删除面板（同 qoder/kimi/antigravity）。
多账号时签到状态带 **per-account 明细**（`accounts`：index/name/状态），签到卡把每个
账号压成一颗**同行小胶囊**（状态点 + 名字，整颗按状态上色；已签到 / 可领 / 失败 /
查询失败与失败原因都进悬停提示）——只有聚合徽标说不清哪个账号没签上。胶囊原先
是另起一行逐个账号铺开，带明细的卡因此比不带的高出一截，两列并排时被拉到同高、
空出一大片（2026-11-01 实测 doubao 空 88px、dumate 60px），故与「各通道签到」
的单列整行改版一并收进同行。手动打卡的 toast
也逐账号报结果（谁 +N、谁失败）。明细里的 name 走
alias > nickname > uid > id 显示名链（✎ 改的名与额度面板一致），胶囊尾带 ✎ 改名入口。
单账号无明细，行为不变。

**签到设备指纹（per-account）**：签到接口是 device 维度的（一天一签、错误码随
device 变化），早期写死的「ASUS TUF + windows」指纹（trae2api 方案原版）已被上游
风控拉黑——该指纹下新设备首签一律 9074「当前参与用户太多」（2026-10-06 实测：
换机型立即成功；同刻 status 畅通，与活动热度/并发无关）。现在每账号一台**稳定**
设备：机型从真实机型池按账号 hash 派生，首签成功后把
`(device_id, brand, type)` 固化进 `~/.buddy-proxy/trae/devices.json`（0600），
之后每天同一台；claim 撞 9074 时自动换下一台备选机重试并覆盖固化记录。9095
「当前设备今日已经签到」按幂等成功处理（消息标「设备今日已签」）。

> **`buddy login trae` 排障**：若浏览器显示「登录成功」而 CLI 一直停在等待界面，
> 九成是登录 URL 的参数没和 Trae CN 客户端对齐。关键项 `plugin_version` 必须是
> **`trae-handoff-1.0`**——传版本号形态会被授权页当版本号规范化并**丢掉
> `auth_callback_url`**，回调永不发起。另外回调是**跨源 fetch**（`redirect=0`），
> 本地服务必须回 `Access-Control-Allow-Origin`，否则请求会被浏览器直接拦掉。
> 回调服务带脱敏访问日志（`[srv] GET /authorize?...`），可据此判断浏览器到底有没有打过来。

### MiMo Provider（可选）

小米 **MiMo**（platform.xiaomimimo.com），以 `mimo/<id>` 寻址（`mimo-auto`、`mimo-pro`）：

```bash
buddy start
buddy login mimo     # 打印当前生效的认证模式，或配置指引
```

认证两种，按序尝试：

1. **API key** — `MIMO_API_KEY`（配 `MIMO_BASE_URL` 可切 billing/token-plan 域）、
   `~/.mimocode/auth.json`（MiMo 桌面「API Key」模式写入）、`~/.buddy-proxy/mimo_api_key.json`。
2. **小米 SSO** — 复用本机已安装的 **MiMo 桌面** 登录态：自动读取其账号 cookie，复刻
   桌面端「两阶段换 `serviceToken`」，过期自动刷新、被拒自动重试一次。无需复制粘贴 cookie。

MiMo 上游是 OpenAI 形态，请求原样转发；**但 Anthropic（`/v1/messages`）例外**——上游没有
Anthropic 原生端点，所以要把响应**反向转换**成 Anthropic 事件流（`message_start` /
`content_block_delta` / `message_stop`，含 `thinking` 与 `tool_use` 块），否则 Claude Code
会报「0 stream events received」/「body is JSON but not a Message」。

> 排障提示：`30012` 是「**未开通会员**」而不是 token 失效——遇到它本 provider 不会去重换票。
> 管理页额度面板的 `percent` 已由上游的「剩余」换算成「已用」，且管理页显示的
> 「已用 N%」用的是 `100 - 剩余`。

### 9. Codex Provider（`codex/` 子包，可选）

把 **ChatGPT 订阅**（Plus / Pro / Team / Free）的 Codex 额度变成一条上游通道，以
`codex/<id>` 寻址：

```bash
buddy login codex    # 浏览器授权（回环 1455 收回调）；打不开浏览器时粘贴回调链接
```

- **不需要安装 Codex CLI**：登录走 OpenAI 公开的 OAuth 客户端（PKCE S256），与 Codex CLI
  同一套授权，本机没有 `~/.codex/auth.json` 也能登。反过来，已有的 `~/.codex/auth.json`
  可以在管理页面板「导入账号」里直接粘贴，或从别的机器导出后导入。
- **协议**：上游是 **Responses** 协议（`https://chatgpt.com/backend-api/codex/responses`，
  SSE），与其它通道的 Chat Completions 不同。本通道内置双向投影：请求方向把 chat body
  转成 Responses（system → `instructions`、工具平铺、assistant 历史里的推理不回放，
  因为 Responses 的 reasoning item 需要上游签名）；响应方向按入口分派——`openai` 把
  Responses SSE 转 chat delta，`responses` 原样透传，`anthropic` 再转 Anthropic 事件流。
- **多账号 failover**：重复 `buddy login codex` 换账号登录即追加备用号；401 先强刷一次
  再换号，429/403 冷却换号（`Retry-After` 优先），5xx 透传不换号。OpenAI 会**轮换
  refresh_token**，刷新得到的 RT 立即落盘。管理页支持 ▲▼ 顺位、✎ 改名、✕ 删除与导入。
- **额度**：ChatGPT 后端没有公开的额度查询端点，面板只展示各账号套餐档位与登录状态，
  不编造 `used_percent`（`rate_limits` 的解析接入点预留为
  `codex/upstream.py::parse_rate_limits`）。
- **上游只收 SSE**：`/responses` 必须 `stream: true` + `store: false`（否则直接 400）。
  因此非流式客户端（不带 `stream` 的 `/v1/chat/completions`、`/v1/messages`）也是先以
  流式请求上游、收到 `response.completed` 后再聚合回非流式响应，行为与直连一致。
- **模型目录 + 「↻ 重新拉取」**：对话模型来自 `GET /backend-api/codex/models?client_version=`
  （这张表按客户端版本分代，版本号太旧就看不到新模型，因此固定用 `0.159.0` 查询），
  只收 `visibility=list` 且 `supported_in_api!=false` 的 slug。模型页「重新拉取」会用当前账号
  重拉并写入 `~/.buddy-proxy/codex/models.json`（运行期快照，优先于随包的
  `codex/models.json`；不改仓库文件）。上游返回空表时保留旧快照，绝不把目录清空。
  当前可见：`gpt-6.1-sol`（默认，500K 上下文）、`gpt-6-astra`、`gpt-6-sol`、`gpt-6-luna`、
  `gpt-5.6-sol`、`gpt-5.6-terra`、`gpt-5.6-luna`；`gpt-reserve` / `codex-auto-review` 是
  内部用途（`visibility=hide`），不进列表。
- **生图**：`gpt-image-2.5`（默认）、`gpt-image-2.5-sunburst`、`gpt-image-2.5-flare`、
  `gpt-image-2`、`gpt-image-1.5` 走 `POST /backend-api/codex/images/generations`。用法与
  对话模型一样，用 chat 协议把 prompt 放进 user 消息即可，图片以 data URL 返回在
  `choices[0].message.images[]`（`/v1/messages` 出口转成 Anthropic `image` 块，
  `/v1/responses` 出口转成 `output_image`）。上游首帧是十几秒的 `keepalive` 心跳，
  心跳不计入「已提交」，生图失败同样按 401/403/429 换号。

#### GitHub Copilot Provider（`copilot/` 子包，可选，`--copilot`）

把本机已登录的 **GitHub Copilot 订阅**（Free / Pro / Pro+ / Business）变成上游通道，以
`copilot/<id>` 寻址：

```bash
buddy login copilot            # 优先复用本机 gh CLI 已登录的账号（gh auth token）
buddy login copilot --gh-user X   # 只导入 gh 里指定的账号
buddy login copilot --token gho_… # 直接给一把 GitHub token
```

- **不需要安装 Copilot 客户端**：凭据就是一把 GitHub OAuth token（`gho_…`），直接作
  Bearer 调 `api.githubcopilot.com`。取 token 只有三条受支持路径：`gh auth token`、
  `--token` 手工粘贴、GitHub device flow（没装 gh 时自动兜底，浏览器输码）。
  **不读 keychain、不调 `/copilot_internal/v2/token`**（后者对个人订阅已 403）。
- **必需头**：`copilot-integration-id: vscode-chat` 与 editor/plugin 版本，缺了上游会
  把请求当成非官方客户端拒掉；`X-Initiator` 按「最后一条是不是 user 消息」判定
  `user`/`agent`，带图时补 `Copilot-Vision-Request: true`。
- **协议**：上游端点由目录里每个模型的 `supported_endpoints` 决定，优先级
  `/v1/messages` > `/responses` > `/chat/completions`，三者都没有就按 chat 发。
  三条出口（openai / anthropic / responses）都走本通道自己的转换：Anthropic 入站转上游
  chat/Responses，再按客户端协议转回；非流式请求也是流式打上游后聚合，避免上游超时。
- **工具 schema 收敛（上游 `/v1/messages` 与 `/chat/completions` 都严格校验）**：
  Copilot 对工具 schema 校验很严，只要有一个工具命中「`anyOf`/`oneOf`/`allOf` 与同级
  `type` 并存」「`type` 写成联合数组且含 `array` 却无 `items`」「`items` 挂在非 `array`
  类型下」「顶层不是带 `properties` 的 object」任意一条，**整条**请求就回
  `400 invalid request body`，而且不告诉你是哪个工具。MCP 工具集（本机常见几十上百个）
  正好大量命中，于是 Claude Code 这类客户端一切到 copilot 就 400。两条出口在发往上游
  前都会把这些 schema 收敛成上游能接受的形状（删冲突的 `type`、联合收敛成单一类型、
  给 `array` 补 `items`、顶层钉成带 `properties` 的 object），只删不改语义，未命中的
  工具原样保留：anthropic 透传改 `tools[].input_schema`，chat 出口改
  `tools[].function.parameters`（含扁平写法）。`/responses` 端点不校验，保持原样。
- **多账号 failover**：重复登录 / 面板导入即追加备用号；401/403 冷却换号（并提示 token
  已被撤销，需重新 `gh auth login`）；「模型被拒」只冷却该账号上的**这个模型**（换模型
  还能用），429 额度信号则按 `Retry-After` 冷却整号——两种情况都会继续试后面的账号。管理页支持 ▲▼ 顺位、✎ 改名、✕ 删除、粘贴 token
  导入与「从本机 gh 导入」（一次导入 gh 里全部账号，逐个汇报失败原因）。
- **额度与积分**：`/copilot_internal/user` 的 `quota_snapshots` 换算成面板条目（单位
  「次」= premium 交互数，月度重置）；每次响应里的 `copilot_usage.total_nano_aiu / 1e9`
  写成 `usage.credit`，`cache_write` 映射到 `cache_creation_input_tokens`，所以
  `metrics_protocol.normalize_usage` 与统计页能直接读到 token 与积分。
- **模型目录 + 「刷新模型」**：来自 `GET /models`（多账号取并集），按语言/能力过滤掉
  编辑器内部模型；TTL 内不重复拉，面板「刷新模型」强制重拉。全部账号都失败时**保留
  旧目录**（换成空表只会让所有请求 400「未知模型」），失败原因写在 `_refresh_error`
  并在 `health()` 里如实展示。随包的 `catalog_fallback.json` 只保证冷启动/离线时
  `/v1/models` 有东西可看。

### 10. 火山方舟 Provider（`providers/ark.py`，可选）

把 **火山引擎方舟（Volcengine Ark）** 的 API key 变成一条上游通道，以 `ark/<id>` 寻址：

```bash
buddy login ark                       # 自检 key / 模型表，缺配置时打印具体步骤
python -m buddy_proxy --ark           # 或 ARK_ENABLED=1；默认 EXTRA_ARGS 里已带 --ark
```

- **模型与 key 一律不进代码**：方舟按**自定义推理接入点**（`ep-...`）计费，接入点 id 是
  账号私有资源（本通道**故意不带任何默认模型表**），所以模型表完全来自本地配置：

  ```bash
  # 1) key：首行一个裸 key，权限 0600
  mkdir -p ~/.buddy-proxy && printf '%s\n' 'YOUR_ARK_API_KEY' > ~/.buddy-proxy/ark_api_key
  chmod 600 ~/.buddy-proxy/ark_api_key
  ```

  ```json
  // 2) ~/.buddy-proxy/ark.json
  {
    "base_url": "https://ark.cn-beijing.volces.com/api/v3",
    "models": [
      {"id": "ds-flash", "endpoint": "ep-xxxxxxxxxxxxxxxx", "name": "DeepSeek Flash"}
    ]
  }
  ```

  `id` 是**对外模型名**（`/v1/models` 里就是 `ark/ds-flash`），`endpoint` 是上游真名
  `ep-...`（裸模型名的账号改写成 `"model": "..."` 亦可，二者择一）。`base_url` 可选，
  缺省北京区。配置缺失或写坏时**模型表为空而不报错**，`ensure_auth()` 会给出指向这两个
  文件的提示。环境变量 `ARK_API_KEY` / `ARK_BASE_URL` 优先于文件。

- **上游 Responses 优先、自动降级**：默认打 `/api/v3/responses`；若该接入点回
  `404 InvalidEndpointOrModel*`（明确「这个接入点干不了 responses」），本进程后续改走
  `/api/v3/chat/completions` 并只记一次日志。**400/401/403/429 一律不降级**——那是请求
  或账号的问题，换端点只会把真错误洗成另一种形状。`ARK_UPSTREAM_PROTOCOL=auto|responses|chat`
  可强制指定。
- **三协议全支持**：`/v1/chat/completions`、`/v1/responses`、`/v1/messages` 都通。
  Anthropic 出口复用 `dumate` 同一套事件机（`reasoning_content` → thinking 块、
  `tool_calls` → `tool_use` + `input_json_delta`），Claude Code 可直连；非流式
  `/v1/messages` 回一整个 Message JSON，不是 SSE。
- **首事件闸门**：上游 200 但带内是 `error` / `response.failed` 帧时，在吐第一个字节前
  还原成 HTTP 错误（`_iter_upstream_events` 解析路径与 `_pass_through_stream` 透传路径
  各有一道），不会变成「200 空流」。
- **额度**：方舟没有可匿名查询余额的公开接口，本通道 `quota()` 返回 `None`，管理页不出
  额度卡（不编造数字）。
- 发往上游恒为 `stream: true`，非流式客户端在本地聚合；回给客户端的模型名永远是
  `ark/<id>`。接入点背后托管的平台模型名（实测方舟在 Responses 事件里回的是
  `deepseek-v4-1-flash-261017` 这类底层真名，和 `ep-...` 毫无字面关系）也会被改写成
  对外名——这个名字配置里写不出来，所以由透传层从上游首条事件里学到，同一行即生效。
  另外 `response.incomplete`（`incomplete_details.reason == "max_output_tokens"`）是**正常的
  截断收尾**而不是错误：它终止流并把 `finish_reason` 标成 `length`。
- **裸名撞车**：`ark.json` 的 `id` 若与 CodeBuddy / Trae 静态目录里的模型同名，裸名仍归
  那些通道（否则新增 ark 会悄悄抢走既有流量），ark 的这个模型用 `ark/<id>` 调用
  （`route_priority = 50`，CodeBuddy 是 100）。模型页每行「复制」按钮复制的就是带前缀的
  全名，直接填进客户端的 `model` 字段即可。
### 11. DeepSeek 官方 Provider（`providers/deepseek.py`，可选）

直连 **DeepSeek 开放平台**自家 API（`https://api.deepseek.com`），中间不经过任何 IDE
登录态或第三方套餐：

```bash
buddy login deepseek      # 打印去哪领 key、怎么配、怎么验证
```

凭据取 `DEEPSEEK_API_KEY` 或 `~/.buddy-proxy/deepseek_api_key`（首行裸 key 或
`name=value`，0600）；`DEEPSEEK_BASE_URL` 可整体改基址（自建反代/网关）。
启动加 `--deepseek`（或 `DEEPSEEK_ENABLED=1`）。

本开关只管**对话通道**。下面两个工具端点共用同一把 key，但注册是无条件的——配好 key 后即使 `--deepseek` 没开它们也照常可用。这也是 `/health` 把它们放在 `tools` 字段、而不是混进 `providers` 的原因。

| 方面 | 行为 |
| --- | --- |
| 协议 | **三协议上游原生支持**，全部直通零转换：`openai` → `/v1/chat/completions`，`responses` → `/v1/responses`，`anthropic` → `/anthropic/v1/messages`（注意 anthropic 挂在 `/anthropic` 前缀下）。因此不需要 ark 那套「Responses 优先 + 降级 chat + 再翻回 anthropic」的复杂度 |
| 模型 | `deepseek-flash` 与 `deepseek-v4-pro`（1M 上下文；前者还支持图片输入）。目录从官方 `GET /models` 刷新，上游直接给能力元数据（上下文窗口、输出上限、输入模态、effort 档位），所以 `/v1/models` 报的是真实图片能力而不是猜的 |
| 模型名 | 官方**只认** `deepseek-flash` / `deepseek-v4-pro`。旧写法与 CodeBuddy 目录里的写法（`deepseek-v4.1-flash`、`deepseek-v4-flash`、`deepseek-chat`）在**本地做别名归一**——官方对这些回的是 `400` 而不是静默改名，所以由代理把差异吸收掉，别把一次费解的 400 丢给用户 |
| 额度 | 账户**余额**，查 `GET /user/balance`（预付费钱包，不是订阅套餐）。只报 `remaining`、**不填 `total`**——官方没有总量分母，编一个出来界面会显示假的「已用 N%」水位。管理页以通用额度卡展示 |
| 计费 | 按 token 从预付费余额扣。**没有积分倍率概念**，所以请求日志的 Credit 列刻意显示 `—`，不编估算值 |

**裸名不抢既有流量。** `deepseek-v4-pro` 在本地 CodeBuddy 目录里也有，而官方 API 是**要花钱**的，所以加 `--deepseek` 绝不能把本来走别处的请求静默改道。本通道声明 `route_priority = 50`（低于 CodeBuddy 的 100），撞车的裸名**仍走它原本走的那条**——即已经在声明这个名字的那家通道，绝不会改道到付费官方。通常是 CodeBuddy 静态表，但**不一定**：开着 `--mimo` 时裸名 `deepseek-v4-pro` 实际归 `mimo`，因为那个通道也声明了它、且没设 `route_priority`（2026-11-01 实测）。要显式走官方就写 `deepseek/deepseek-v4-pro`。`deepseek-flash` 不撞车，自动路由。

### 12. yuntoken 网关 Provider（`providers/yuntoken.py`，可选）

接一个**自建的 OpenAI 兼容聚合网关**（多账号池 + 负载均衡，账号轮转与配额都由
网关自己管）。对本仓库来说它就是「Bearer key + 模型目录」的直通型上游：

```bash
buddy login yuntoken      # 打印要配哪两样、怎么验证
```

凭据是**两样**：网关签发的 key 与网关基址。

- `YUNTOKEN_API_KEY` 或 `~/.buddy-proxy/yuntoken_api_key`（首行裸 key，0600）
- `YUNTOKEN_BASE_URL` 或 `~/.buddy-proxy/yuntoken.json` 的 `base_url` 字段

启动加 `--yuntoken`（或 `YUNTOKEN_ENABLED=1`）。

| 方面 | 行为 |
| --- | --- |
| 协议 | `openai` → `/v1/chat/completions`，`anthropic` → `/v1/messages`。两者上游原生支持，**全部直通零转换**（anthropic 连 `thinking` 块都是原生形状） |
| `responses` | **不支持**。上游没有该端点，本通道直接回 `501` 并提示换协议，而不是把 chat 请求打过去换一个语焉不详的 404 |
| 基址 | **没有内置默认值**。网关是你自己的基础设施，写死进开源代码等于把某个人的部署钉进去；没配时 `ensure_auth` 给一条带具体操作步骤的 `401` |
| 模型 | 目录全部来自 `GET /v1/models`，代码里**没有任何默认模型表**。上游条目只有 `id`/`description`，**没有能力元数据**（上下文窗口、工具、读图），所以这些字段一律不填——填 `images: true` 会让客户端把图片发给可能不认图的上游，填 `false` 会把能读图的当纯文本，缺字段才诚实 |
| 刷新失败 | 保留旧目录并报错，不把目录清空成空表（空表等于所有模型 404，比一句报错难查得多） |
| 额度 | 不支持（网关侧自己的账号池才有额度概念） |

**裸名不抢既有流量。** 网关目录里会出现 `glm-5`、`deepseek-3.2` 这类**公共模型名**，
与本仓库其它通道的静态表撞车。本通道声明 `route_priority = 50`（低于 CodeBuddy 的
100），撞车的裸名仍归**原本声明它**的那家通道；要显式走网关就写
`yuntoken/<模型>`，例如 `yuntoken/claude-opus-4.6`。这样加一个 `--yuntoken` 不会
把既有裸名流量静默改道到另一条计费链路上。

### 12.1 配置驱动的通用下游渠道（设置 UI）

设置弹窗（右上角 ⚙️）里的「通用下游渠道」支持接入任意 OpenAI Chat Completions 或
Anthropic Messages 兼容服务。点「添加渠道」填写渠道 ID、Base URL、协议、鉴权方式、
API Key 和模型目录；保存后原子写入本机配置并热注册，不需要重启网关。

- 配置文件：`~/.buddy-proxy/generic_relays.json`（不含密钥，权限 0600）
- 密钥文件：`~/.buddy-proxy/generic_relays/<渠道 ID>.key`（权限 0600）；也可使用
  `api_key_env` 引用环境变量
- 模型可配置对外 ID 与 `upstream_id`：客户端只看到中性别名，真实下游模型名留在本机配置
- 表单支持调用上游 `/models` 拉取候选并一键加入；能力复选框只声明图片/工具/推理支持，不是推理档位
- 渠道 ID 可在编辑时改名，会同步迁移密钥文件、默认模型、停用开关和模型顺序中的旧前缀引用
- 寻址方式：`<渠道 ID>/<对外模型 ID>`，例如 `custom-relay/chat-model`
- 转发保持薄直通：OpenAI 协议发 `/v1/chat/completions`，Anthropic 协议发 `/v1/messages`；
  流式、错误状态和响应体原样透传
- 代码不内置任何具体地址、模型或凭据；管理接口仍只允许本机访问

### 13. 联网检索 / 抓取（`web/tools_api.py`，固定走 DeepSeek 官方）

`POST /v1/tools/search` 与 `POST /v1/tools/fetch` 是 **DeepSeek 独有的私有接口**：不在
OpenAI / Anthropic 任何标准里，本仓库其它通道（CodeBuddy / Trae / Qoder / Kimi…）也一律
只有对话端点。所以这两个路由**写死官方**——「路由到别家」在物理上不存在，而写死反而
消除了「名字一样、行为不一样」的误配。它们与对话端点的另一处不同：只收 query / url，
**没有模型名**，本来就没有可路由的维度。

```bash
curl -s http://127.0.0.1:8787/v1/tools/search \
  -H 'Content-Type: application/json' \
  -d '{"query": "DeepSeek V4 release", "count": 5}'

curl -s http://127.0.0.1:8787/v1/tools/fetch \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com/article"}'
```

- 与 DeepSeek 通道**共用**同一把 key 与同一个基址（`DEEPSEEK_API_KEY` /
  `~/.buddy-proxy/deepseek_api_key` / `DEEPSEEK_BASE_URL`）；`/health` 的 `tools`
  字段一眼可见配没配好。
- 本地只做**能省一次计费往返**的轻校验（query 空/超 128 字、count 不在 1~50、url 为空），
  其余字段原样透传（官方明确未知字段会被忽略）。
- 按**成功请求次数**计费（$0.75 / 1000 次），失败 / 空结果 / 超时都不计费，所以这里
  **不做本地缓存**——缓存会让账单与实时性对不上。要省钱该少调，而不是在网关悄悄复用旧结果。
- 上游错误原样透传：401（key 无效）/ 402（余额不足）/ 404（抓不到内容）都是确定性的；
  408 / 429 / 5xx 才值得重试。

## 模型列表

`src/buddy_proxy/web/models_config.json` 中的静态目录包含 **CodeBuddy 和 Trae PAT 共 52 个条目**，无需访问上游即可读取；Trae Work 等其他通道由 provider 自己提供目录。下方列出 CodeBuddy 和 Trae Work 模型，国内 Trae Work 目录定义在 `src/buddy_proxy/trae/config.py`。`GET /v1/models` 的 `data[].credits` / `models[].credits` 会返回积分倍率（消费 × 倍率）：

**CodeBuddy 通道**（20 个）——直接用模型名，无前缀：

| id | name | credits |
|---|---|---|
| `auto` | Auto（快速 / 均衡 / 极致 → 0.21 / 0.65 / 1.20） | 动态 |
| `default` | Default | x2.20 |
| `glm-5.3` | GLM-5.3 | x0.79 |
| `glm-5.3-flash` | GLM-5.3-Flash | x0.06 |
| `glm-5.3-flashx` | GLM-5.3-FlashX | x0.14 |
| `glm-5.2` | GLM-5.2（夜间折扣） | x0.79 |
| `glm-5.1` | GLM-5.1 | x0.79 |
| `glm-5v-turbo` | GLM-5v-Turbo（读图） | x0.71 |
| `hy3` | Hy3（限时免费） | x0.00 |
| `hy4` | Hy4 | x0.00 |
| `hy4free` | hy4-free | x0.00 |
| `minimax-m3` | MiniMax-M3 | x0.25 |
| `kimi-k3` | Kimi-K3 | x1.62 |
| `kimi-k3.1-pro-highspeed` | Kimi-K3.1-Pro-Highspeed | x1.56 |
| `kimi-k2.8-preview` | Kimi-K2.8-Preview | x0.77 |
| `kimi-k2.7` | Kimi-K2.7-Code | x0.57 |
| `kimi-k2.6` | Kimi-K2.6 | x0.52 |
| `deepseek-v4.1-flash` | Deepseek-V4.1-Flash | x0.11 |
| `space-bunny` | Space-Bunny | x0.03 |
| `deepseek-v4-flash` | Deepseek-V4-Flash | x0.17 |
| `deepseek-v4-pro` | Deepseek-V4-Pro | x0.51 |

> 关于 `glm-*`：裸名会落到注册顺序里第一个声明它的通道（**zcode**，它提供
> `glm-5.3` / `glm-5.3-flash`）。唯独 `glm-5.3-flashx` 在 zcode 上被拒为
> `1311 当前订阅套餐暂未开放GLM-5.3-FlashX权限`，而 **CodeBuddy 能正常服务**
> ——这一个请显式写 `codebuddy/glm-5.3-flashx`。官方 **`glm/`** 渠道（下文）与
> zcode 同上游同模型表，想走官方套餐的 key 时显式写 `glm/<模型>` 前缀。

**Trae Work 通道**（对外列出 14 个国内模型，ID 统一小写）。倍率是当前目录值
（2026-11-17 按客户端「模型倍率」面板及 CN 目录 `get_detail_param` 跟价：`glm-5.3`
0.78、`doubao-seed-2.1-turbo` 0.10、`doubao-seed-code` 0.03；同批新增 `qwen4-max`
`x0.69`，面板上它与 `qwen3.8-flash` 都是会员档位灰锁，本机 CN 账号实测返回
`1005`，能不能调由上游按账号裁决）：

| 模型 ID | 倍率 |
|---|---|
| `glm-5.3` | x0.78 |
| `glm-5.3-flash` | x0.08 |
| `glm-5.3-flashx` | x0.31 |
| `deepseek-v4.1-flash` | x0.06 |
| `doubao-seed-evolving` | x0.80 |
| `doubao-seed-2.1-pro` | x0.80 |
| `qwen4-max` | x0.69 |
| `doubao-seed-2.1-turbo` | x0.10 |
| `step-5` | x0.48 |
| `doubao-seed-code` | x0.03 |
| `mimo-v2.6-flash` | x0.06 |
| `mimo-v2.6-pro` | x0.15 |
| `kimi-k3.1-pro` | x1.20 |
| `minimax-m3.1-flash` | x0.09 |

**代际收敛**：同一家族只要目录里有更高代际在列，旧代就不再出现在 `/v1/models`
里，但**点名照样能调**（显式写 `trae/<旧名>` 即可）。上面这批把下面这些旧代收掉了：
`glm-5.1` / `glm-5.2` 让位给 `glm-5.3`，`minimax-m3` 让位给 `minimax-m3.1-flash`，
`kimi-k3` 让位给 `kimi-k3.1-pro`，`qwen-3.7-plus` / `qwen3.8-max` / `qwen3.8-flash`
让位给 `qwen4-max`，`deepseek-v4-pro` 与 `deepseek-v4-flash-official` /
`deepseek-v4-pro-official` 让位给 `deepseek-v4.1-flash`。倍率仍按静态底表留着（旧配置继续可用）。
解析不出代际的名字（如 `doubao-seed-*`、`mimo-*`）不参与收敛，照常列出。

`kimi-k3.1-pro` 在客户端面板带「会员档位不足」灰锁，本机两个 CN 账号实测都回
`1005`——名字与倍率照目录收录，能不能调由上游按账号诚实报错。

**「↻ 重新拉取」拉的是真目录**：CN 网关 `get_detail_param` 返回完整候选目录，每条带
`consumption_rate`（就是客户端「模型倍率」面板显示的数值，2026-10-25 与面板截图逐条核对过）、
展示名、上下文窗口与读图能力。刷新时遍历本区全部账号取并集（不剔冷却），**倍率按
`consumption_rate` 抄回**到进程内 `DISCOVERED_CREDITS`（不覆盖人工核过的静态底表，重启
即回底表）；目录里**没有的新名字**会先真发一条最小请求验证（上游收下名字 ≠ 能服务，4001
拒收的不收录），已有模型不再逐条 ping。

目录顺序沿用上游客户端的展示顺序。PAT 通道仍可通过 `traepat/<模型>` 使用，但这里不再列出 PAT 模型表。要新增 / 调整 CodeBuddy 或 Trae PAT 静态模型，编辑 `src/buddy_proxy/web/models_config.json` 后重启生效。

## 管理界面（/ui）

浏览器打开 <http://127.0.0.1:8787/ui>（或 `buddy start` / `buddy ui` 自动打开）：

- **新版本提示** — 页面右下角会在有新版本时弹窗，列出几点改动，可「知道了」或
  「不再提示」。**检测在服务端做，浏览器一次都不出网**：本地进程每 5 分钟跑一次
  `git fetch origin main`（实测增量 3–5 秒），页面只问本机 `/ui/api/release`。
  仓库虽然是公开的，但国内直连 GitHub 又慢又不可靠，让浏览器去轮询 GitHub API
  会卡、要处理 CORS，私有场景还要 token——所以整条检测链留在了本地。
  `fetch` 失败（断网/墙/凭据过期）只算「本次没检测到」，**绝不误报有新版本**。
  「不再提示」按**版本号**记在 localStorage，所以忽略 2.0.5 之后，2.0.6 出来
  照样提示（用布尔值会让它变成永久静音），点过之后同时停掉轮询。
- **自动发版** — 每次合并进 `main`，CI 自动把 `pyproject.toml` 的 patch 位 +1、
  同步 `uv.lock`、回提交并打 `v<版本>` tag，同时用提交标题生成 Release Notes。
  要发大版本/小版本时，直接改 `pyproject.toml` 的 `version`（或本地
  `uv version --bump minor`）合进 main 即可，CI 在你设的版本之上继续递增 patch；
  已存在同名 tag 时跳过，不会一个版本号发两次。

- **默认启用模型** — 按 provider 分组浏览所有模型，点「设为默认」即可把某个模型设为默认；
  客户端请求**不带 `model` 字段**时自动用它补齐。设置持久化在 `~/.buddy-proxy/settings.json`
  （可用 `BUDDY_PROXY_SETTINGS` 覆盖），重启后仍生效；启动时 `--default-model zcode/glm-5.3`
  可提供初始值（设置文件里已有的值优先）
- **小浣熊改密码** — 可续期账号的「改密码」打开模态弹窗，自动用 Web Crypto 生成强随机密码，可编辑或点「换一个」。请求期间禁止重复提交和关闭弹窗；成功后新密码只展示一次，若上游改密成功但重登失败，救号密码会保留在弹窗内并可复制，不进入 toast。
- **qwenpc 超时分级** — 本通道是**原生流式**（`stream=True` 直通），所以 `httpx.Timeout(read=...)` 是**相邻两次读**的上限、不是总时长。原先写死 300s：大 context 请求从发出到上游吐出**首字节**完全可能超过它，于是 `ReadTimeout` 被当成传输层失败直接冒给客户端（形态与渠道拦截的 400 相似，根因不同；codebuddy 2026-11-07 实测踩过同一个坑）。现在**流式**读超时放宽到 1800s（与 codebuddy 同口径），**并配套空闲超时 300s** —— 上游挂着一个字节都不发时由空闲超时判死并关闭连接，两者同时存在，所以读超时调大不会让死连接拖满 30 分钟。`QWENPC_UPSTREAM_READ_TIMEOUT` / `QWENPC_UPSTREAM_IDLE_TIMEOUT` 可覆盖（秒，>0；缺省、非法、非正数一律回落默认值），**import 时求值一次，改了要重启网关才生效**。
  - **非流式请求仍是 300s，不跟着放大**：它走 `send(stream=True)` + `await resp.aread()`，**不经过** `_passthrough` 的空闲超时，此时 read 超时就是「整条响应」的上限——放大它等于让上游挂死时白等半小时。
  - 注意 raccoon **不适用**这套：它一律非流式（`build_chat_body(..., stream=False)`，客户端要流式时本地合成 SSE），此时 read 超时就是「整条响应」的上限。raccoon 的规则是**单条客户端请求 60s 硬总时限**（`_REQUEST_DEADLINE_S`）：token 刷新、余额快照、设备绑定、并发排队、上游发送、流式收尾全部共享这一个预算，到点就放弃并返回 504 交给换档层。单次发送的 read 超时还会按剩余预算再收一次，所以不会出现「前一段花了 40s + read 仍给 60s」的叠加。**上游超时后不再换下一个账号**——超时按主机/线路算，不是账号属性，2026-12-10 实测 4 个号依次 60s 超时堆出了 225s 的请求，客户端那时早该拿到失败了。同理，raccoon 是有多个账号的池子：换档层给**整条通道**打长冷却（5 分钟 / 1 小时）之前会先问 `cooldown_probe` 池里还有没有号，有就不打——2026-12-10 01:14 事故就是 4 个号超时把整条 raccoon 冷却 5 分钟、之后 70 条请求被直接跳过，剩下 5 个健康号一次都没试过。
- **模型搜索** — 模型列表上方有实时搜索框：输入即按「通道 id/名称 或 模型 id/名称」在
  前端筛选（忽略大小写与首尾空白，不发请求）。通道命中保留该组全部模型，模型命中只留
  命中行，无命中的组整体隐藏；搜索中匹配组强制展开、「全部展开/折叠」暂时禁用，清空
  （✕ 或 Esc）后精确恢复原展开/折叠布局——搜索全程不改写 localStorage 里的折叠偏好
  （`bp-collapsed`），30 秒自动刷新也不丢搜索词
- **目录刷新与隐藏** — Qoder、Kimi、Antigravity 这类实现动态目录能力的通道，标题栏显示「↻ 重新拉取」：遍历全部账号（包括因冷却暂时不参与聊天 failover 的账号）取并集并原子更新实例目录。部分账号成功时只新增、不删除上一版 id，因为失败账号可能是某模型的唯一来源；只有全部账号成功才确认下架，若所有账号都失败则保留最后一份好目录。Antigravity 的上游 `fetchAvailableModels` 列表当「脏且缺」的不可信输入处理，而非权威目录：它仍回传已淘汰的旧代（`gemini-2.5-*`、`gemini-3-flash*`、`gemini-3.1-flash*`、`gemini-3.5-*`，以及已下架的 `gemini-3.1-pro` / `gemini-3.6-flash`），由 `models.json` 的 `blocked_prefixes` 在发现时按前缀丢弃（前缀保持粗粒度，仍要用的模型用 `blocked_prefix_exceptions` 按精确基名豁免，目前只有生图模型 `gemini-3.1-flash-image`；真·新模型不在表里，照常收录；`-disabled` 占位条目 `gemini-4-carbon-disabled` 落在 `gemini-4-*` 区间前缀盖不住，改按后缀丢弃——它是列表里唯一没有 `quotaInfo` 的条目，`generateContent` 直接 404）；它又不回传能路由但目录接口不吐的 claude/gpt-oss 条目（回传的话会被并成只剩一个 effort 档），故每个 `verified: true` 条目被钉死、刷新永不下架。`gemini-2.5-flash` / `gemini-3.5-flash-lite` 直连仍可用，但没有 `quotaInfo`，不放进对外目录。模型行的“隐藏”只影响模型页、选择器与 `/v1/models` 两套数组，显式 `provider/model` 仍可调用；与“停用”（直接拒绝调用）严格不同。隐藏键写入 `settings.json` 的 `hidden_models`，上游后来下架也能在「已隐藏」弹窗清理。
- **一键测试** — 每个模型一个「测试」按钮，向上游发一条 `hi`，弹窗里返回延迟、token 用量、回复预览，以及实际响应的 provider/模型（如 `zcode/glm-5.3`；模型顺序路由时也显示最终命中的通道）
  （非流式、`max_tokens=256`，走真实上游、会产生真实调用）
- **自动打卡 & 打卡日历** — CodeBuddy / Trae / Qoder 三家上游都提供每日签到：勾选「自动打卡」后
  代理每天定时（默认 09:30，启动时当天未签会立即补签）自动领取，最近 35 天的打卡情况在日历里
  展示——日历在左、右侧是**当天明细**（该日签了哪些通道、各通道当日领取金额与合计），
  点任意格子切换查看，默认停在今天；选中日期存在 `CAL_SELECTED` 而不是 DOM 上，整页 30 秒
  重绘后不会被弹回今天。明细里金额显示 `—` 是有意的：`credits` 只记本地实际领取，上游签到
  历史合并进来的日子没有金额。悬停 tooltip 保留作速览，点击才锁定。也可点「立即打卡」手动领。签到活动有档期——CodeBuddy 档期未开时界面显示「今日无签到
  活动」且不会误打。打卡历史逐行落在 `logs/checkin.jsonl`。ZCode（智谱 Coding Plan）没有签到
  API。多账号默认仍显示紧凑胶囊，点「账号明细」可展开为两列子卡片（窄容器单列），
  显示每个账号的真实状态、消息和失败原因；单账号不显示折叠按钮，改名、强刷和立即打卡
  不会触发明细折叠，展开状态在局部刷新和整页重绘后保留
- **每通道「下次打卡时间」** — 打卡行上显示下次能领的时刻（纯本地计算，不打上游；本地每秒对一次
  表只为跨天时把「今天」翻成「明天」，离开页签或切走标签页即停。早先那个「21 小时 33 分后」的
  倒计时尾巴按用户反馈撤了——第一行太挤，绝对时刻已够用）。三家的**轮换周期不一样**，所以时刻来源也不同：Qoder 的活动窗口
  实测是「10:00 → 次日 09:59」（上游给 `startAt`/`endAt`，标 `upstream`），CodeBuddy 与 Trae
  是**本地零点**轮换——这两家上游只给整个档期（CodeBuddy）或干脆不给时间字段（Trae），零点这个
  时刻是从 `logs/checkin.jsonl` 的真实领取记录反推的，故标 `inferred`，界面上用虚线框 + 斜体时刻
  表示「这个值是推断的」（早先贴在「分后」后面的那个「≈」读着像错字，已换掉）。
  还没领时 Qoder 显示的是本轮**截止**时刻（错过即失效），已领时才是下一轮开始。算不出下次
  （活动已结束/档期已过/今天无活动）时不显示，而不是显示一个已过期的时刻。时刻一翻转，那一次
  轮询会**立刻**拿到新状态：这个时刻同时用作状态快照的到期条件（不然翻转点若落
  在快照缓存 5 分钟 TTL 之内，界面会继续显示「已签到」、按钮继续禁用，Qoder 那 5 分钟足够丢掉
  一整轮）。以防上游一直回一个很早以前的值把缓存卡死，这条提前失效只在 1 小时宽限窗口内生效
- **「今天已打过」以上游实况为准** — 本地历史按**日历日**去重，而 Qoder 按 10 点窗口轮换，两者
  对不上：凌晨的巡检会把上一轮的 `checked_in` 补记成今天已打，等 10:00 新活动开出、上游明明报
  `claimable`，旧逻辑仍按「今天打过了」整天跳过领取，界面也显示「已签到」+ 按钮禁用。实测
  `logs/checkin.jsonl` 里 Qoder 的两条记录 `message` 恰好都是「今日已领取」——那是
  `checkin_status` 在「上游已签到」时写的文案（`checkin_claim` 那条带「（无需重复领取）」后缀），
  说明两条都走的「上游已签到 → 补记」这条路，**代理自己一次都没领过**；上游那两次报的是
  `checked_in=True`，积分是被别处领走的，所以是「会漏」而非「已漏」。现在只要上游报可领就照领，
  按钮也不会再被错误禁用；对零点轮换的 CodeBuddy / Trae 是无影响的路径
- **签到「强刷」只刷签到** — 签到行上的「强刷」绕过缓存真打上游重查该通道的签到状态，返回后**只用响应里的快照原地重绘签到区**（签到行 / 日历 / 顶部角标），不再顺手把整页重拉一遍。早先它走的是「强制重拉 benefits + 整页 render」，于是点一下会连带：`stats` 也被强刷（概览卡片和图表）、各通道面板全部重建再各拉一次 `accounts`、traepat 再查一次模型负载、dumate 再探一次本地状态——一次点击打出十来个请求（2026-11-01 用户实报）。其余数据交给 30 秒轮询自然更新。另外各通道的账号快照加载器现在**同通道在飞去重**（`acctFetch`）：30 秒轮询与新一次整页重绘叠在一起时只发一发，不再并排重复请求。
- **权益到期告警** — 套餐、资源包、签到积分、加油包这类「领了就有保质期」的权益，到期时间
  现在单独采集并在界面上标出（「· MM-DD 到期」），与「· MM-DD 重置」区分开——**到期是这份额度
  作废，重置是周期回满**，两者早先共用 `reset_ts` 一个字段，Qoder 的 `expiresAt`（到期）在界面上
  就显示成「10-30 重置」，看起来像到期日没被记录。数据上拆成 `expire_ts`（到期）与 `reset_ts`
  （重置）两个字段，判断「快到期」的横幅只认前者，所以 ZCode 的 5 小时窗口、antigravity 的 weekly
  池不会被误报成「快到期了」。有权益将在 **7 天内**到期时，「打卡 & 额度」页顶部会出现一条横幅：
  汇总一行说明有几项、最近一项是哪天；明细是**两级列表**（2026-11-04 用户要求）：第一级每个
  通道只占一行（余额告急 / 几项临期 / 最近哪天），默认收起，点开才在第二级逐账号列出
  「账号 #N / 资源包 / 到期日 / 剩余天数」，已过期项标红、**4 天内**到期的再打「N 天内」标签。
  这样同一通道无论有 1 个还是 30 个资源包，外层都只有一行，账号归属也不会在聚合里丢掉；展开
  状态存在 `EXPIRY_FOLD` 而非 DOM 上（整页 30 秒重建，挂 DOM 会被下一轮刷掉）。筛选规则在后端
  一处（`benefits._expiring`），前端只渲染：除了 7 天这个时间窗，积分类（`unit == "credit"`）
  还要**剩余大于 300 积分**才提醒——每天签到送的 200 分小包一到 7 天内就会刷一排横幅，真正值钱的
  会员包反而被淹没；非积分类（MiMo 的「还剩几天」、ZCode 的次数、antigravity 的千分制）量纲不同、
  无法与 300 比较，只看天数。**4 天内例外**：进入 `EXPIRY_URGENT_DAYS = 4` 窗口的条目不再受
  300 门槛约束，因为「4 天后这份额度就彻底作废」本身就该被看见。但**凡是界面上读作「剩 0」的
  一律不报**（2026-11-06 用户反馈「剩余 0 的资源包，没必要因为日期快结束就告警吧，太傻瓜了吧」）：
  4 天例外只豁免「余量小」，不豁免「余量为空」——烧干的包过期也带不走任何额度，报出来只是
  噪音，还会把真正该看的告警挤下去。「空」的判据是 `remaining < 0.05` 而非 `== 0`：展示层
  `fmtNum` 是 `Math.round(x * 10) / 10`，不足 0.05 就显示成「剩 0」，只认 0 的话
  `remaining = 0.004` 这种尾差仍会被报出来，用户看到的还是「剩 0 · 2 天后到期」。前后端守
  同一条口径（后端 `_remaining_state`，前端过滤再兜一次，防老后端/缓存快照）；拿不到余量的
  （字段缺失、NaN、或非按量量纲）仍宽松放行，别把「不知道」当成「是 0」。Trae 的
  权益包因此顺带补全了 `used/total/remaining`：上游 `usage.credits_amount` 是**已用**不是剩余
  （2026-10-03 用账号总额度交叉校验：`Σlimit − Σamount` 与接口自报 remaining 差 0.00，反向假设
  差 3014），且 `usage` 缺失是「真·没花」不是「未知」（有记录的包已用合计恰好等于
  `usage_summary.consumed_amount`，消耗严格按到期日 FIFO）——这条与 Trae PAT 那个「缺失不能按
  0 算」的先例**相反**，两处不是一回事，代码注释里都写明了。界面上 27 个权益包全部列出（此前按
  名字去重 + 只留前 3 条，12 份未消费的额度直接看不见）。
- **余额告急告警** — 与到期告警同一条横幅、互补的另一半（2026-10-03）：权益离到期还早、
  但量快烧干的通道，只盯着期告警就要到烧干那天才被发现。阈值**按量纲分流**（同日用户澄清：
  「或不足 8%」是说给不按 Credits 计费的渠道的）：credits 渠道（CodeBuddy / Qoder / Trae）
  **只看绝对值**——合计剩余 `< 300 credits` 才报，剩 950 占比再低也不该半夜把人喊起来；
  不按 Credits 计费的渠道（ZCode / MiMo / antigravity）没有 credits 概念，**只看占比**——
  剩余 `< 8%` 报。加总口径与额度卡标题行一致，界面上看到的「剩 X / Y」就是判定的输入：
  `sum_items` 置真的通道先加总再判定（Qoder 的并存额度），没置的只取第一条（Trae 的权益包
  是总额度的明细，相加双算；CodeBuddy 自己把合计放首条，同样成立）。规则集中在后端
  `benefits._quota_low`，前端只渲染不判规则；恰好卡线（=300 / =8%）不算「不足」，不报。
  **同一个通道只占一行**（2026-11-04 用户要求）：前端按 provider 归组，余额告急与到期明细
  合并到同一个可展开的通道行里；旧版「同通道与余额告急去重」会把 4 天内到期的资源包顶掉，
  现在改成折叠而不是丢弃，展开后两种明细都在。
- **额度查询** — 各通道剩余额度一目了然：每个 provider 面板均支持手动收起与展开，折叠偏好通过 `localStorage`（`bp-quota-fold`）持久化，刷新页面或 30 秒轮询重绘后都会恢复各自状态；尚未手动切换过的通道，有余额默认展开、全部耗尽或暂无数据时默认收起并在 header 显示「无剩余额度 / 无额度数据」。查询失败、未知余量、空数据、Free/无限量说明均不按零处理。这一层与条目限高折叠独立，刷新、导入和错误提示保持可见。CodeBuddy 积分包余额合计 + 各资源包明细（credits）；
  每个专属通道面板只在标题放一个渠道级 ↻（不再每账号重复），一次作废并重查整个 provider，直接采用 POST 返回的新快照。Trae 海外版有独立额度面板和「海外版无每日签到」说明，不提供伪领取按钮；运维性质的 Trae PAT 固定在额度页最后。每张卡的标题行在总量旁带「已用 N%」。CodeBuddy 原先自立一条「积分余额合计」**明细行**
  排在首位，现已去掉（别的通道都没有这种汇总行）——改为声明 `sum_items`，合计由标题行自己算；
  「余额合计」**始终遍历全部包**，明细也不再截断（此前后端只给前 4 条，被砍掉的条目前端
  无从得知、永久看不见；现在展示条数统一交给前端折叠，用户想看能看全）；
  **列表只铺还有剩余的**：已用完（余量 ≤ 0）的条目收进底部「已用完 N 项」区块，默认隐藏、
  展开可见，沉在还在用的条目**之后**（它们是历史，不是当前状态，用虚线分隔 + 降一档亮度）。
  条目再多也不会撑满一屏：整块超过 **208px**（CSS 变量 `--qfold-max`，JS 读同一个值判断要不要
  露按钮）就裁一刀，底部渐隐、下方给「展开全部 N 项 ▾」按钮，点开撑到自然高度、按钮变「收起 ▴」。
  规则由**实际高度**判定而非「超过 N 条」——两栏布局下窄卡片的可用高度与整宽卡片不同，按条数
  定界会裁错。展开状态存在 `QUOTA_FOLD` 而非 DOM 上：整页每 30 秒重建一次 innerHTML，挂 DOM
  里会被下一轮刷掉（用户刚点开、30 秒后自己收回去）。**拿不到余量的条目不算「已用完」**——
  PAT 的失败说明条（`remaining` 是「2/9 个账号查询失败」这类文案）和 `reset_pending` 的
  「用量待确认」都是**未知**而不是「没花」，据 0 收起正好会把最该看见的故障提示藏起来。
  主额度列表、Trae PAT 面板、antigravity 面板**共用同一套**，不会只有 trae 变好看；
  Trae 总额度剩余 + 权益包到期时间；ZCode 的 5 小时 / 月用量窗口与重置时间；MiMo 的
  周额用量 + 套餐有效期。每张卡的标题行由通道给的 `sum_items` 标记决定：置位时把各条目
  **相加**，否则取第一条。**不能一律相加**——各家的条目语义不同：Qoder 的订阅额度 + 加油包
  + 专属积分是**并存的三份额度**，加起来才是账号总量（上游自己的 `totalUsagePercentage`
  就是这么算的）；而 Trae 的权益包是它已报的总额度的**明细**（加了就重复计算），ZCode / MiMo
  的各条量纲都不同（5 小时窗口 vs 月窗口；百分比 vs 天数）。所以「可合计」必须由通道显式声明，
  默认关闭，免得新通道被默默算错。**多账号/多分组面板标题行**会按渠道语义分别处理：
  `sum_items` 为真的通道（Qoder / CodeBuddy）把并存包累加为单一跨账号总量；含 `head_only`
  总计行的通道（Trae）只取总计行不重复叠加明细；其余存在多个独立分组/池的通道（如 Antigravity
  的 `Claude/GPT 组` 与各 `Gemini` 池、Kimi 的 `5 小时窗口` 与 `7 天池`、Trae PAT 各包）则按顺序
  对齐各组并在标题行以 `/` 分割列出每组剩余量（无论单账号还是多账号各组累计，均按各自水位独立染色，
  并用括号标注上限避免与 `剩 X / Y` 混淆，悬停可看逐组名称与已用百分比；仅百分比与说明条不混入
  绝对量计算）。额度数据带
  5 分钟缓存，避免频繁请求上游。Trae PAT 的 standard 池**没有主动查询接口**，用量只能从
  `4031`（额度耗尽）错误体里被动采集；而 4031 只在池已满时才出现，所以超过 `reset_ts` 的
  快照会显示成「已重置 · 用量待确认」，而不是把陈旧的 100% 当现状。
  额度页是管理页里唯一触网的接口，因此查询做了四重收敛：请求上游前先探测网关可达性
  （DNS+TCP 预检，不可达就整轮跳过、直接用各账号缓存），单账号请求超时 6 秒，账号之间并发
  查询（常驻线程池），整轮再兜一个 8 秒上限（超时未回的账号先用缓存顶上，请求仍在后台跑完，
  下轮生效）——避免耗时随账号数线性增长。网关不可达或部分账号查询失败时，页面会明确给出
  「n/m 个账号未取到新数据」的说明条并用警告色区分，而不是一直转圈让人不知道卡在哪；这类
  失败结果只缓存 30 秒（成功结果仍缓存 5 分钟），网络抖动恢复后下一轮就能自愈
- **Trae PAT 账号** — 每张额度卡标题统一为 `PAT #N（profile id）`，该账号的 token / 冷却状态
  直接放在同一标题行右侧（纯本地读取，不触网，不再在卡片尾部集中重复）；「补签 Token」放在
  面板总标题右侧，只补缺失/临期账号。模型负载独立放在账号额度卡之后，以两栏展示（10 分钟缓存），
  按负载从高到低排序、查不到负载的模型沉到最后。
  作为服务账号运维卡，Trae PAT 固定收在额度页最后；Kimi 则紧邻百度搭子上方。
- **账号改名（alias）** — qoder / kimi / antigravity 额度卡与 trae 签到明细行的账号标题旁
  有 **✎** 按钮，弹窗改的是**显示名**（`alias` 字段，只动本地索引显示，凭据与顺位不动），
  `POST /ui/api/{ch}/accounts/rename`（`{id, alias}`，空串=恢复默认名）落盘；名字全链路一致
  （额度卡标题与签到明细同一个名字）。alias 存在账号索引里独立于凭据——重登（upsert 只改
  nickname/name/email）与索引自愈重写都不丢，清空即回退邮箱/官方昵称。
- **账号副标题改版** — 三通道（qoder/kimi/antigravity）账号卡副标题的「token 剩 Xh」已删：
  access token 几小时就自动刷新，那个数字对「还能用多久」毫无参考价值（qoder 还曾把
  毫秒当秒算出 4.97 亿小时）。副标题只留有意义的位：区域 / 冷却（额度/账号/疑似拉黑）/
  缺 project 等。kimi 的额度条目改为上游**绝对积分**优先（`limits[]`/`usage` 的
  limit/used/remaining 直出，`used_ratio` 只作兜底）——早先读 ratio 时「剩 93.31/100」
  其实是百分比伪装成积分。qoder 账号卡标题行下另加**合计行**「剩 N / M · 已用 x%」
  （订阅额度+加油包+专属积分三份并存份额求和，后端 `sum_items` 声明）。
- **模型停用与时段** — 可停用/启用单个 `(provider, model)` 组合（停用后该组合调用直接失败），
  也可给模型限定时段窗口（如 `22:00–08:00`、`12:00–14:00`）。两者都持久化到设置文件
- **模型顺序（候选上游换档）** — 独立的**模型顺序**页签，**`model_order` 里配了几个键就显示几张
  卡片**，不多不少。展开后是交互式的候选上游列表：可增删，可**拖拽 ⠿ 或按 ▲▼** 调整顺序。
  请求从上往下按序尝试，某个渠道在**尚未向客户端输出任何内容**就失败时换下一档，并给失败目标打
  5 分钟冷却标记（反复失败延长至 1 小时），期间自动跳过。**本机 DNS 解析失败是唯一不打标记的
  例外**：那是你机器的毛病、不是某个上游的毛病，一次抖动会让所有候选同时失败，全打上冷却就等于
  把一秒的抖动放大成五分钟的整模型不可用、期间连重试的机会都没有（2026-10-02 实际发生过）。
  这种情况照常换下一档，只是不留标记。不是每种机器级故障都能逐条识别：DNS 事故一小时后同一晚，
  本机代理隧道中断，三个通道在 50 秒内全灭——但回来的是真的 `502 Bad Gateway` 响应体，和上游
  自己的 502 根本分不出来。所以冷却层还盯一个统计特征：**同一模型 60 秒内有 ≥2 个不同通道失败**
  即判为机器级突发——这些目标（含回头缩短先失败的那个）一律只冷却 **30 秒**、且不参与 1 小时
  升级，网络一恢复模型立即可用，不再锁满 5 分钟。只有网络类失败（传输层/5xx）参与判定：
  429 限流是上游自己的状态，两个通道一起限流也照常吃满冷却。已开始流式返回后不再换档（否则上游会
  重复计费）。CodeBuddy 流式请求撞上游非 200 时，代理会在**建流、向客户端吐任何字节之前**把那个
  带内错误块还原成异常，所以这类失败照常参与换档（2026-11-07 dsh 实测：此前它只表现为「200 SSE +
  error 事件」，换档完全看不到）。400 一般是确定性错误、不换档，但**渠道风控拦截**是例外：上游回
  `400 + code 11128`（`Illegal API invocation from an unapproved channel`）意味着这条通道当前不
  接受这个客户端的调用，换通道正是解法——命中后整条通道冷却 5 分钟（与具体模型无关），后续请求
  直接跳过它，而不是每条请求都先白撞一次 400；被跳过的那几档在管理页显示为「⛔ 渠道封禁」
（与普通冷却分开，点一下可清除），全部候选都被封禁时请求直接报 `channel_blocked`（不再硬撞一遍）。
  业务码是从错误体里「挖」出来的：先递归进 `error` / `details` / `message` 这些包裹字段，最后才看
  同层的 `code`（错误帧外层的 `code: 400` 只是 HTTP 状态，先读它会把 `details` 里的 11128 遮掉）；
  包裹值是「已转义的 JSON 字符串」，要先解一层；键名不分大小写；错误体被 500 字节截断（尾部没有
  闭合括号）也照认。每次命中都会写一行 `channel_blocked` 诊断并带 `upstream_code`，下次看日志就能
  分清「被风控挡了」和「普通 400 被原样上抛」。另一类同样换档的 400 是**本代理自己抛的「未知模型」**：
  某条通道的目录里没有你路由过来的那个模型（如种子缺 `sn-minimax-m4`），代理会在发请求前抛
  `<通道名> 未知模型: X`——这等于「这条通道用不了这个模型」，照常试下一档，不会让一条通道的目录失配
  锁死整个别名（2026-12-09 实测）。识别只认各通道固定的那句「未知模型」句式、并再核一遍该通道确实
  不认识这个模型，**不按 `error.type` 认**——`invalid_request_error` 同时被「请求体不合法」用着，
  上游透传的参数错仍原样上抛。
键就是**裸模型名**
  （`deepseek-v4.1-flash`）：含义是「指定这个模型时按这个顺序选通道，默认第一个」，一条即覆盖
  所有发布该名字的通道。目标写成 `provider/model`。清空全部目标即恢复历史行为（纯按模型 id
  路由）。候选里被管理页停用的目标按「跳过并继续」处理；若**全部**候选都被停用/不在可用时段，502 文案会直接列出这些目标并提示去 /ui 重新启用，而不是笼统地说「均处于冷却或时段限制」。持久化到设置文件的 `model_order`。模型行的 `⇄ N` 徽标区分「本通道模型冷却」与其他完整候选目标的冷却（仅其他候选冷却时保持正常色），悬停列出目标与剩余秒数；渠道封禁单独显示并按目标去重。**清候选冷却**按钮仍清整条顺序的目标级标记，提示列明受影响目标，不动顺序、不清渠道封禁
- **设置文件告警** — `load_settings()` 对损坏的设置文件是**故意**静默吞掉的（一个逗号写错不该
  让代理起不来），代价是所有依赖设置的功能会一起悄悄失效、却毫无线索。管理页现在加载时会探测
  该文件，只要「文件存在但解析不出来」就在顶部弹红色条幅，并附上原始 JSON 报错
- **请求日志对账** — 「↻ 刷新」右边的「🧾 对账」按「通道 + 账号」勾选，对所选日期范围内的**全部记录**逐笔认领官方消耗明细。只有**严格一一对应**的才改成准确值：每行找 ±5 秒内最近的官方单笔流水，且该笔流水反过来也只认这一行（双向唯一），等距并列一律不认。对不上的、已被别的请求占用的、多笔时间接近分不清的，全部保留估算并在结果里列出原因。失败请求不参与对账（它们不产生官方扣减，认领一笔就是凭空多记消费）。目前只有 DuMate 走这条严格路径（它的 `records/usage` 是真实逐笔扣减）；CodeBuddy 本身就是官方实扣，Trae / Raccoon 的账单是会话/任务级、不按单条请求摊分，都**不会**出现在对账列表里。对账在后台任务里跑：关掉弹窗不影响进度，重新打开接着显示；进度与结果按 `metrics.jsonl.reconciliation-job.json` 持久化，服务重启后旧任务会如实标成失败而不是永远转圈。结果写入独立的 `metrics.jsonl.reconciliation.json`，**原始 JSONL 一个字节都不改**——它是要留作审计的追加日志。行标识用 `record()` 写入的 `log_id`（uuid4）；没有该字段的旧行按「内容指纹 + 同内容序号」现场派生，指纹不含文件路径与 inode，所以跨天归档改名后对账结果依然能命中。覆盖在日期过滤、合计与分页**之前**合并，列表与 `credit_total` 看到的是同一个值。
- **请求日志** — 页面不再保留独立的「最近请求」标题行；日期/筛选工具条里的「↻ 刷新」执行全局数据刷新，不再常驻其他页签右上角。从 `logs/metrics.jsonl` 与 30 天归档里读取的服务端分页请求日志，可按日期范围 /
  通道 / 模型 / 客户端筛选；筛选条件和日期范围会写入 URL query，刷新或分享链接后可恢复同一视图。
  筛选按钮区**默认只露一行**（工具条按钮统一为 28px 高）：通道/模型/客户端三组一旦超过一行就裁掉
  并挂「更多筛选 ▾」，点开铺满自然高度、变「收起 ▴」；是否有得展开按实测高度判定（`--lffold-max`
  是唯一来源），展开态存模块变量，30 秒整页重建后不会自己收回去。
  页面头部还有一张**各模型使用占比**圆环图：**默认折叠**（只留标题/副标题/箭头，点箭头展开；
  接口出错时自动展开，免得错误提示被折叠藏住；折叠态同样存模块变量、重渲不丢）。扇区按模型名
  聚合（同一模型跨通道合并，悬浮框里看各通道明细），显示次数与占比、错误数，图例行可点击只看
  某一个模型。它**不复用日志查询
  那条链路**——`query_logs` 每次都要全量扫 JSONL 与归档（实测 30 天约 38 ms），而饼图读的是
  `MetricsCollector` 里一张按 `(日期, 通道, 模型)` 维护的内存计数表：`record()` 时顺手 +1，查询
  只按日期/通道/模型过滤内存（实测 **0.023 ms**，比磁盘扫描快约 1600 倍，30 秒轮询完全不心疼），
  下面日志表的通道/模型筛选也同步作用到饼图上（客户端维度计数表里没有，不参与）。代价是
  启动时整读当前文件 + 30 天归档重建一次（真实行数下约几百毫秒，只计次，不复原 token/耗时；
  按整文件读而不跟 2MB 尾部走，超 2MB 的归档才不会少算前半段）；窗口拉到比最早归档
  还早时副标题会标 `≈`，说明那几天没被计入。
  **积分**列在上游给出单次消耗时显示实扣值（CodeBuddy、Qoder 及任何填了
  `usage` 的通道），否则退回 `≈` 估算：trae 对已实测模型按输入/输出分开的实测单价
  （`MEASURED_CREDIT_RATES`，与官方使用记录对账校准）计价、并按「当前倍率/校准倍率」
  等比缩放（面板调价只改 `MODEL_CREDITS` 即自动跟进），未实测模型仍按倍率粗估；zcode 按 GLM Coding Plan
  官方抵扣系数精算（含缓存命中与时段折扣）。**dumate 另有一条**：它的 chat 响应里的
  `usage` 只有 token、没有单次积分（实测），但账号有一份真实逐笔消耗账单
  （`records/usage`，秒级时间戳），于是按时间戳把账单最近邻 1:1 认领到日志行（容差 ≤5s，
  实测约 87% 的行能对上、中位差 1.2s）——显示的是**真实扣减**、不是估算，对不上的行仍显示
  `—`；只问当前页那一段时间的账单并按区间短缓存，翻页不会把 30 天全拉一遍。以上都没有则显示 `—`。展示保留 2 位小数
  （与 Qoder 官网一致），原始精度仍在 `logs/metrics.jsonl` 里。注意**缓存命中几乎不计费**：
  输入 164k、命中约 99% 缓存的请求只扣 0.12 积分，而输入 12k、零缓存的请求扣 0.31——
  输入量大不代表扣得多。
- **统计图表** — 按 provider/模型维度聚合请求数、错误数、平均耗时、token 用量：
  按通道堆叠的每日请求柱状图、模型请求 Top 榜、最近 50 条请求明细，均跟随日期范围选择器
  （「今天」只统计当天，也可选择近 3/7/14/30 天或自定义范围）。
  **总览优先展示一天的决策信息**：默认今天（保留明确指定或已保存的日期选择），从上往下为紧凑日期筛选、渠道积分（可展开模型明细）、分通道耗时、实际模型调用的渠道占比、流量。
  耗时柱采用统一对数压缩尺度，避免极端值压平其他柱；标注和悬停保留真实平均耗时（包含失败尝试）。
  「模型顺序」配置用于组织实际模型列表，其余有调用的模型也会显示；不是逻辑路由组归因，换档尝试仍可能计多次。
  **积分趋势点击才计算并在弹窗展示**，每日请求趋势默认收起、展开时才计算；折叠栏显示当前日期范围和请求总量，图例显示各通道请求数并隐藏零请求通道。渠道积分汇总可点击展开该渠道的各模型实扣和估算。
  **上游实扣（实色）与本地估算（45% 半透明）分开显示**，悬停可分别查看两档数值；
  只上报倍率、没有单次消耗的渠道不以「倍率 × 次数」冒充积分消耗。含估算的汇总会明确标注，
  不与上游实扣混成一个无法判断可信度的数。积分随每日聚合桶持久化，重启及跨天归档回读后仍可查看。
  **dumate 也会出现在这两张图里**：它的逐条 `usage` 不带积分，但账号有一份真实每日账单，
  总览会按天补一条**账号级**合成桶（`dumate.billing`，逐日查询 + 缓存 + 后台线程刷新；
  宽窗不可靠，实测会漏掉中间的独立日期、30 天窗与逐日相加还对不上），按「上游实扣」画成实色条。因为是账号级口径，它包含当天账号的总消耗，
  **也包括你直接在桌面端用的量**，不止经本代理转发的那部分。
  模型页的耗时列**取最近 3 次**有耗时的实测均值（悬停看逐次数值与 14 天均值对照）——
  14 天均值跟近期体感差得多，看近三次更贴近「现在快不快」。
  多账号通道（qoder / kimi / antigravity / trae / traepat）的明细会在通道名后
  用括号标注实际服务的账号（failover 后是最终成功的那个）。
  每次请求完成追加一行到 `logs/metrics.jsonl`，重启后自动回读恢复历史（保留 30 天）
- **通道健康** — 各 provider 的登录/配置状态一目了然。CodeBuddy 读取多账号凭据库而非进程启动时的旧 session，显示 CN 账号数并区分「未登录」与「凭据失效」；access token 过期但可刷新时仍算可用，海外账号不污染国内默认通道。

管理页里还可以切换**兜底通道**（请求未命中任何模型时的默认路由），设置持久化在同一文件。

页签按需懒加载、需要时并发拉取，各自的骨架屏独立显示——打开管理页不再等待最慢的日志接口
（它每次轮询都要读取并解析整个 JSONL 尾部）。手动刷新会作废在飞的旧请求，因此晚到的旧响应
不可能覆盖更新的结果。

安全约定：`/ui/api/*` 管理接口**仅允许本机（127.0.0.1）访问**；确需从局域网操作管理页时设置
`BUDDY_PROXY_ADMIN_OPEN=1` 放开（自担风险）。`/v1/*` 代理端点不受此限制。

## 快速验证

```bash
curl http://127.0.0.1:8787/health      # 服务 + 认证状态
curl http://127.0.0.1:8787/v1/models    # 模型列表
```

## 接入客户端

### Codex CLI

`~/.codex/config.toml`:

```toml
[model_providers.codebuddy]
name = "CodeBuddy (via local proxy)"
base_url = "http://127.0.0.1:8787/v1"
wire_api = "responses"

[profiles.codebuddy]
model = "glm-5.3"
model_provider = "codebuddy"
```

```bash
codex --profile codebuddy "your task"
```

### Claude Code / CC Switch

```json
{
  "DeepSeek-V4": {
    "base_url": "http://127.0.0.1:8787/v1/messages",
    "api_key": "",
    "model": "deepseek-v4-pro"
  }
}
```

**推理强度。** Anthropic 客户端用 `thinking: {type: "enabled", budget_tokens: N}` 表达强度，
而本代理后面的通道（`qoder` / `codebuddy` / `ark` / `dumate`）认的是 chat 的 `reasoning_effort`。
`/v1/messages` 现在会先把预算映射成档位再转发——`≤2048` → `low`、`≤8192` → `medium`、
更大 → `high`，`type: "disabled"` → `none`。2026-11-04 之前这个字段是被整段丢掉的，
客户端设了也毫无效果、日志里还看不出来。客户端直接在 Anthropic body 里发 `reasoning_effort`
时以它为准；两个字段都没有就不写，保持原状。不支持强度的上游会忽略该字段。

`/v1/responses` 上有同一个坑：Responses 原生写法 `reasoning: {effort: ...}`（Codex CLI 就这么发）
以前也被丢掉，只有 `reasoning_effort` 被透传。现在两种都认，显式 `reasoning_effort` 优先；
`reasoning.effort` 为 `null` 表示「用默认」，不写。


### OpenCode

`opencode.json`:

```json
{
  "model": "codebuddy/glm-5.3",
  "providers": {
    "codebuddy": {
      "name": "CodeBuddy (via local proxy)",
      "package": "@opencode-ai/ai/providers/openai-compatible",
      "settings": { "baseURL": "http://127.0.0.1:8787/v1", "apiKey": "noop" },
      "models": {
        "glm-5.3":         { "modelID": "glm-5.3",         "name": "GLM-5.3" },
        "deepseek-v4-pro": { "modelID": "deepseek-v4-pro", "name": "DeepSeek V4 Pro" },
        "kimi-k2.7":       { "modelID": "kimi-k2.7",       "name": "Kimi K2.7" }
      }
    }
  }
}
```

### Grok CLI

`~/.grok/config.toml`:

```toml
[models]
default = "hy3"

[model.hy3]
model = "hy3"
base_url = "http://127.0.0.1:8787/v1"
name = "HY3 Main"
api_key = "noop"

[model.dv4f]
model = "deepseek-v4-flash"
base_url = "http://127.0.0.1:8787/v1"
name = "DeepSeek V4 Flash"
api_key = "noop"
```

### Oh My Pi (OMP)

`~/.omp/agent/models.yml`:

```yaml
providers:
  codebuddy:
    baseUrl: http://127.0.0.1:8787/v1
    api: openai-completions
    auth: none
    models:
      - id: hy3
        name: Hy3 (CodeBuddy)
        reasoning: true
        contextWindow: 192000
        maxTokens: 64000
      - id: deepseek-v4-flash
        name: DeepSeek V4 Flash (CodeBuddy)
        reasoning: true
        contextWindow: 1000000
        maxTokens: 50000
```

### 其它 OpenAI 兼容客户端

- Base URL：`http://127.0.0.1:8787/v1`
- API Key：留空（或启动时设置的 `--api-key`）
- Model：`/v1/models` 里的任意 id，如 `glm-5.3`、`deepseek-v4-pro`、`kimi-k2.7`、`auto`

---

## 命令行参数

```
--host HOST               绑定地址（默认 127.0.0.1，只监听回环；要暴露到局域网请显式传 0.0.0.0）
--port PORT               绑定端口（默认 8787）
--endpoint ENDPOINT       CodeBuddy 后端地址
--session-file PATH       会话文件（默认 ~/.codebuddy-session.json）
--log-file PATH           JSONL 日志（默认 <项目根>/logs/buddy-proxy.jsonl，可用 BUDDY_PROXY_LOG_FILE 覆盖）
--desensitize             启用脱敏（推荐）
--optimize-context        启用消息压缩（Codex 场景推荐）
--default-model MODEL     默认启用模型（如 zcode/glm-5.3）；请求未带 model 时使用，
                          首次启动写入设置文件，此后以 ~/.buddy-proxy/settings.json 为准
--default-provider NAME   兜底通道：模型名未命中任何 provider 时转发到哪个通道
                          （codebuddy/zcode/trae/doubao/mimo/qoder，默认 codebuddy）
--trae                    启用 Trae provider（解密 Trae IDE 登录态）
--zcode                   启用 ZCode provider（智谱 GLM，Anthropic 端点直通）
--glm                    启用 GLM 官方 provider（BigModel Coding Plan 官方 key，
                          与 zcode 同上游、凭据独立）
--ark                     启用火山方舟 provider（Responses 优先、自动降级 chat；
                          模型表取 ~/.buddy-proxy/ark.json，key 取 ARK_API_KEY /
                          ~/.buddy-proxy/ark_api_key）
--deepseek                启用 DeepSeek 官方 provider（OpenAI / Responses / Anthropic
                          三协议原生直通，带实时模型目录与账户余额；key 取
                          DEEPSEEK_API_KEY / ~/.buddy-proxy/deepseek_api_key）。注意
                          /v1/tools/search 与 /v1/tools/fetch **不受本开关控制**——它们只要
                          同一把 key，网关一启动就在（见「API 端点」）。裸名与本地目录撞车
                          时仍归原本那条（不会走付费官方），显式走官方用 deepseek/<模型>
--yuntoken                启用 yuntoken provider（自建 OpenAI 兼容聚合网关；openai /
                          anthropic 两协议直通、responses 回 501；模型目录来自上游
                          /v1/models，无内置模型表与默认基址。key 取 YUNTOKEN_API_KEY /
                          ~/.buddy-proxy/yuntoken_api_key，基址取 YUNTOKEN_BASE_URL /
                          ~/.buddy-proxy/yuntoken.json 的 base_url）。裸名撞车时仍归原本
                          那条，显式走网关用 yuntoken/<模型>
--doubao                  启用豆包 provider（经 CDP 驱动桌面 App）
--dumate                  启用百度搭子 provider（DuMate 本地代理，需 App 在运行）
--comate                  启用文心快码 provider（自动发现 Comate/CLI License；
                          支持 openai / anthropic / responses、动态目录与工具调用）
--mimo                    启用 MiMo provider（API key 或复用 MiMo 桌面登录态）
--qoder                   启用 Qoder provider（COSY 签名，千问3.8 / GLM / Kimi）
--antigravity             启用 Antigravity provider（Google Antigravity 免费额度，一个
                          登录通吃 Gemini 3.x / Claude / GPT-OSS；可导入本机 agy 登录态）
--gemini                  启用 Gemini provider（Google OAuth，Code Assist 免费额度；
                          登录态与本机 gemini CLI 互通）
--login                   启动时浏览器登录（会打开浏览器并打印登录链接）
--no-browser              不自动打开浏览器。隐式/后台补认证（如自动打卡轮询）
                          无论如何都不会弹浏览器、也不会打印登录链接，只留一行
                          `[Auth] ...` 日志。真想要登录链接就用 --login
--verbose-llm             输出扩展安全诊断（绝不记录请求/响应体、token 或 UID）
--mock-dir DIR            使用录制的响应（测试用）
```

环境变量：`BUDDY_PROXY_HOST`、`BUDDY_PROXY_PORT`、`CODEBUDDY_ENDPOINT`、`CODEBUDDY_MODEL`、`BUDDY_PROXY_LOG_FILE`、`BUDDY_PROXY_SETTINGS`（设置文件路径）、`BUDDY_PROXY_STATE_DIR`、`BUDDY_PROXY_ADMIN_OPEN=1`（放开管理接口的本机限制）、`PROXY_DEFAULT_PROVIDER`（兜底通道，默认 `codebuddy`）、`TRAE_ENABLED` / `ZCODE_ENABLED` / `ARK_ENABLED` / `DOUBAO_ENABLED` / `MIMO_ENABLED` / `QODER_ENABLED` / `GEMINI_ENABLED`（置 `1` 等同对应开关）、`ARK_API_KEY` / `ARK_BASE_URL` / `ARK_UPSTREAM_PROTOCOL`（`auto` / `responses` / `chat`）、`TRAE_TOKEN` / `TRAE_USER_ID`（跳过 Trae IDE 解密，直接用这两个值）、`ZCODE_API_KEY`、`ZCODE_OPENAI_BASE`、`MIMO_API_KEY` / `MIMO_BASE_URL`、`BUDDY_CLIENT_NAMES_FILE`（覆盖请求日志里的客户端名映射）。

Trae 流式调优：`WB_TRAE_HEARTBEAT_INTERVAL`（等待上游缓冲响应期间的心跳秒数，默认 45，`0` 关闭——避免像 Ethan 那种 120s 分块超时的客户端中断长生成）、`WB_TRAE_NATIVE_TOOLS`（全部 Trae 请求是否走原生通道，默认 `1`，`0` 回落到旧的提示词教文本协议）、`WB_TRAE_IDE_VERSION_CODE`（Trae 客户端版本头，默认 `20260906`——上游按此头放开各模型能力，某模型突然 4001 时调高它）、`WB_TRAE_NONSTREAM_MAX_S`（非流式聚合上限）、`WB_TRAE_SEMANTIC_TIMEOUT`、`WB_TRAE_TOKEN_KEEPALIVE_S`（后台 Token 刷新间隔）。

Trae PAT 频控：部分扩展模型上游按「账号 × 模型」限频（队列已满 / 访问量过大类错误码）。在向客户端吐出任何内容之前，PAT 通道会先换账号；所有账号都限频时返回 429，交给 `model_order` 切到下一个顺序目标（429 目标只冷却 60 秒且不升级）。模型可在 `models_config.json` 声明 `"rate_limit": {"requests": N, "window_s": W}` 做主动节流；所有账号窗口都满时最多等待 `TRAE_PAT_PACE_MAX_WAIT_S` 秒（默认 30，期间照常发心跳），仍无名额则 429。

多账号会话轮转：在额度/账号面板勾选通道的**会话轮转**，新显式会话按账号顺位轮转，同会话后续粘住账号；关闭保留稳定主备旧行为（独立负载均衡开关仍按原策略）。所有通道复用 `core.SessionRouter`，按 provider + model + session 隔离；缓存仅驻内存，空闲 6 小时过期、最多 4096 条，会话 ID 只存哈希。显式 ID 优先；Kimi Code、DSH 等不发 ID 的客户端按「客户端产品名 + 第一条 user 消息」生成匿名指纹，同会话续轮粘住、不同任务轮转（同客户端以完全相同开场新建的会话无法区分）。仅真正成功的备用会更新绑定，并发旧账号晚成功不能覆盖新备用。PAT 流式/非流式也仅在 PAT 会话轮转开关开启时复用同一通用路由。绑定账号本地窗口满时先复用 `TRAE_PAT_PACE_MAX_WAIT_S` 预算有界等待（默认 30 秒）；若窗口不能在预算内恢复，允许尝试备用避免卡死。上游明确频控/额度失败及时换号，仅备用真正成功后更新绑定，避免下轮又回原号抖动；已提交语义的流绝不重放。上游 `session_id` 生成不变。`gpt-6.1-sol` 本地窗口改为**每账号 75 秒 9 次**（6 → 9，放宽 50%），不代表上游保证相同容量。

## API 端点

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET  | `/ui`                 | 管理界面（`/` 302 跳转到 `/ui`） |
| GET  | `/ui/api/*`           | 管理接口（overview/models/stats/benefits/settings/checkin/test/logs/model-toggle/model-schedule/traepat 账号与模型状态，仅限本机） |
| GET  | `/health`             | 服务 + 认证状态 |
| GET  | `/v1/models`          | 模型列表 |
| POST | `/v1/chat/completions` | OpenAI 对话（工具 + 流式） |
| POST | `/v1/responses`       | Responses API（Codex CLI） |
| POST | `/v1/messages`        | Anthropic Messages（Claude Code） |
| POST | `/v1/tools/search`    | DeepSeek 联网检索（固定走官方 API） |
| POST | `/v1/tools/fetch`     | DeepSeek 抓网页转 Markdown（固定走官方 API） |

端点使用本地 session 认证，无需额外 token。

`/v1/tools/search` 与 `/v1/tools/fetch` 是这群端点里的异类：别的端点都按模型名路由，
而它们只收 query / url，且是 **DeepSeek 独有**的接口、别处没有对应实现，所以写死
`https://api.deepseek.com/v1/tools/*`。凭据与 DeepSeek 通道共用同一把 key
（`DEEPSEEK_API_KEY` / `~/.buddy-proxy/deepseek_api_key`；`/health` 的 `tools` 字段
可直接看就绪状态）。计费按**成功请求次数**（$0.75 / 1000 次；失败、空结果、超时都不计费），
所以这里**不做缓存**——缓存会让账单与实时性脱钩。调用方按 408 / 429 / 5xx 可重试、
其余 4xx 确定性处理；上游错误体原样透传。

---

## Provider 接口一览

各 provider 统一注册到 `providers/` 包的抽象层，`forward_chat` 按模型名路由；
模型名未命中任何 provider 时转发到兜底通道（`--default-provider`，默认 codebuddy）。

### 1. CodeBuddy Provider（`codebuddy_provider/`）

| 接口 | 说明 |
| --- | --- |
| `GET /v1/models` | 模型列表（`models_config.json` 本地配置） |
| `POST /v1/chat/completions` | OpenAI 对话（`stream_upstream` 流式 / `collect_upstream` 非流式） |
| `POST /v1/responses` | Codex CLI Responses 协议适配 |
| `POST /v1/messages` | Claude Code Anthropic Messages 协议适配 |
| `forward_chat(body, "openai"/"codex"/"anthropic")` | 按协议转换 + 按模型路由到对应 provider |
| `GET /ui/api/codebuddy/accounts` | 多账号状态（纯本地不触网，不含秘密）；`order`/`rename`/`delete` 管理顺位、别名、删除 |
| session / 多账号 | 隔离的 session 文件，`--session-file` 指定 |

### 2. 豆包 Provider（`doubao_provider.py` + `doubao/cdp_client.py`）

| 接口 | 说明 |
| --- | --- |
| `CDPDoubaoClient.start()` | 确保 CDP：① 复用已有调试口；② `open -a DoubaoWork --args --remote-debugging-port=9223` 让主 App 以调试模式起来（最多等 30s 调试口）；③ 只有前两步都不行、且主 App 已退出时才起独立 Helper（起之前先清理 App 身份启动的残留进程，避免抢单例锁把 App 锁在门外） |
| `CDPDoubaoClient.chat_completion()` | 页面内 fetch `/chat/completion`（自动带 a_bogus 签名），流式 yield SSE；`model_spec` 传入时走 agent 管线（`_build_agent_payload`，App 同款 `model_item_key` 路由），否则经典管线 |
| `DoubaoProvider.forward()` | 流式 / 非流式转换，返回 OpenAI 标准格式 |
| 模型 | 经典：`doubao`（快速）/ `doubao-pro`（旧别名）/ `doubao-think`（深度思考）/ `doubao-expert`（专家）；agent（App 菜单同款）：`doubao-auto` / `doubao-2.1-turbo` / `doubao-2.1-pro` / `orange-5.0` / `gemini-3.7-flash` / `gpt-5.6-sol` |
| 依赖 | 纯 Python 标准库，无 Playwright / chromium |

### 3. Trae Provider（`trae/` 子包）

实现已从单体 `trae_provider.py`（3400+ 行）拆分为 `trae/` 子包，按职责分模块：
`config`（常量/版本头/模型映射）、`auth_storage`（IDE 存储解密）、`benefits_api`（签到/权益）、
`credentials`（凭证与请求头）、`leak_guard`（预设泄漏防护）、`text_protocol`（教学注入/请求改写，
含文本协议解析兜底）、`native_tools`（原生 function calling）、`transport`（HTTP 发送）、
`sse`（SSE 解析/Anthropic 包装）、`provider`（编排入口）、`cli`（`trae-cli` 账号工具）、
`pat_provider` + `pat/`（PAT 底层模型通道：多账号、撞码分级冷却、
4031 快速失败）。零依赖 AES 兜底实现已移到 `core/aes_pure`（与 Qoder 的 COSY 签名共用，
通道子包之间不互相 import）。
`trae_provider.py` 保留为兼容入口，历史导入与 `python -m buddy_proxy.trae_provider` 不受影响。
`trae/provider.py` 保留公开类、native 覆写钩子与旧 globals；职责实现分别在
`provider_catalog.py`（目录发现/代际收敛）、`provider_accounts.py`（签到/额度）、
`provider_forward.py`（按区换号/协议分派）、`provider_stream.py`（SSE 传输）、
`provider_gate.py`（首语义事件提交）和 `provider_policy.py`（共享拒绝节流/错误分类）。
迁移的方法运行时读取 facade hooks，保留替换式 monkeypatch 与 PAT/海外子类覆写；
协议、重试、计费和 usage 语义不变。详见 [架构说明](docs/architecture.md)。

| 类别 | 接口 | 说明 |
| --- | --- | --- |
| 认证 | `auth_storage.decrypt_auth_data()` / `find_auth_data()` | 解密 Trae IDE 本地 `storage.json`（AES-128-CBC + SHA-512 派生） |
| 认证 | `credentials._auth()` / `_load_work_cred()` | 凭证加载：`.env`（`TRAE_TOKEN`/`TRAE_USER_ID`）→ Work 凭证 `~/.buddy-proxy/trae_work.json` → 本地解密 |
| 认证 | `auth/trae_work_login.py` / `auth/trae_work_login_server.py` | Work 登录（ExchangeToken 换 token，回调自动捕获） |
| Chat（原生） | `native_tools._send_native_chat()` | **默认通道**：`function=chat_v3` 直通 + 原生 tools（`parameters` 需 JSON 字符串），结构化 `tool_calls` 与 `role:"tool"` 历史回放，带真实 usage；上游按 `X-Ide-Version-Code` 逐模型门控（`WB_TRAE_IDE_VERSION_CODE` 可覆盖） |
| Chat（兜底） | `transport.send_trae_chat()` / `_send_trae_work_chat()` | 文本协议通道（IDE 3 级端点回退 / Work `solo_work_lite`）；原生通道 4001 拒绝时自动回落（`WB_TRAE_NATIVE_TOOLS=0` 可强制全走此路） |
| 解析 | `text_protocol` 内的工具调用解析 / 流式切分器 | 文本协议工具调用解析（教学格式 + 泄漏闸门），仅兜底路径使用 |
| PAT 通道 | `pat_provider` + `pat/`（`cooldown`/`store`/`config`/`models`/`keeper`） | `traepat/<模型>` 底层模型通道：多账号 failover、撞码分级冷却（首次 5 分钟换号，反复撞才升级到次日）、4031 通道级快速失败（`429`，5 分钟后自动重探）、standard 池用量被动采集 |
| 签到 | `benefits_api.fetch_checkin_status()` / `claim_checkin_credits()` | 查询/领取签到积分（`/trae/api/v2/ug/checkin_credits/*`） |
| 权益 | `benefits_api.fetch_ent_usage()` | 查询积分总额 / 已用量 / 权益包 |
| 双区域 | `config.TRAE_REGIONS` / `model_tables(region)` / `work_function_override(region)` | CN/global 两套取址（chat 网关 / UG 域 / 额度版本 v2 vs v1）、两套模型目录与按区分表的 function 绑定（海外 `messages[].content` 需内容块数组，见 `transport._intl_content_blocks`） |
| 海外额度 | `provider._quota_items` dollar 分支 | 只展示 Basic 美元用量（`usage.basic_usage_amount` 真实已用 / `basic_usage_limit`）；`premium_model_fast_request_limit` 是能力位不是额度、不单列；`is_hide` 的 UI 不展示包过滤 |
| 模型 | `config._map_model()` | 模型目录与外部名别名 |
| 错误 | `sse._trae_error_text()` | 14+ 个官方错误码 → 中文文案（4011 今日额度 / 1005 plan 权益不足等） |
| 账号工具 | `cli`（`trae-cli status` / `claim` / `usage` / `chat`） | 命令行查询/领取签到、看权益、发测试对话 |

### 5. yuntoken 网关 Provider（`providers/yuntoken.py`）

| 接口 | 说明 |
| --- | --- |
| 凭据 | `YUNTOKEN_API_KEY` → `~/.buddy-proxy/yuntoken_api_key`；基址 `YUNTOKEN_BASE_URL` → `~/.buddy-proxy/yuntoken.json` 的 `base_url`。基址无内置默认值 |
| 端点 | 自建 OpenAI 兼容网关：`openai` → `/v1/chat/completions`，`anthropic` → `/v1/messages`，均直通；`responses` 回 `501`（上游无该端点） |
| 模型 | 以 `yuntoken/<id>` 寻址，目录来自上游 `GET /v1/models`（无本地默认表、不猜能力字段）；裸名撞车时 `route_priority=50` 让位 |
| 管理 | `buddy login yuntoken` 打印配置位置与 `GET /v1/models` 验证步骤（不回显完整 key） |
| 错误 | 上游错误体原样透传（`{"error": {...}}` 与 `{"detail": ...}` 两种形状都照回） |

### 6. ZCode Provider（`providers/zcode.py`）

| 接口 | 说明 |
| --- | --- |
| 凭据 | `ZCODE_API_KEY` → `~/.buddy-proxy/zcode_api_key`（目录可用 `BUDDY_PROXY_STATE_DIR` 整体挪走）→ `~/.zcode/v2/config.json`（ZCode CLI 同款配置） |
| 端点 | 智谱 GLM Coding Plan 的 Anthropic 兼容端点直通；`ZCODE_OPENAI_BASE` 可覆盖 |
| 模型 | 以 `zcode/<id>` 寻址（如 `zcode/glm-5.4`），经 `/v1/models` 一并列出 |
| 登录 | `buddy login zcode`：**没有可自动化的浏览器登录**（凭据是智谱控制台签发的 coding-plan API key，得人工点），所以这条命令负责把「去哪领 key、怎么配」打印清楚 |

领 key：<https://bigmodel.cn/usercenter/proj-mgmt/apikeys>（还没套餐先开通 <https://bigmodel.cn/glm-coding>），
配到本机任选一种：`export ZCODE_API_KEY=<key>` / 写进 `~/.buddy-proxy/zcode_api_key` / 在本机 ZCode CLI 登录
coding-plan，然后 `buddy restart`。

写文件时用 `>` **覆盖**、不要用 `>>` 追加：解析只认第一个非空行，追加会让旧 key 继续生效
（换了 key 却毫无察觉）。目录不存在时先 `mkdir -p ~/.buddy-proxy`。

额度面板读的是 `/api/monitor/usage/quota/limit`。它的 `limits[]` 各条**共用同一个 `type`
（`CREDIT_LIMIT`）**，窗口靠 `unit` + `number` 区分而不是靠重置时间：`unit=3`/`number=5` 是
5 小时档，`unit=6`/`number=1` 是月档。窗口名必须从 `unit`/`number` 算——按「`nextResetTime`
还有多远」去推会**两档全错**：月档重置只在几天后（于是被叫成「每周窗口」），而 5 小时档上游
**压根不给 `nextResetTime`**（于是名字退化成裸的 `CREDIT_LIMIT`）。条目按窗口**由小到大**排，
5 小时档在前；若改回按 `nextResetTime` 排，没有时间戳的 5 小时档会被甩到末位，标题行（取
第一条）就显示了月档而不是更紧迫的那档。另外这两档是**各自独立的额度**，要分开看，不能相加。

**模型表是静态的**（`providers/zcode.py` 的 `DEFAULT_MODELS`），不从上游 `/v1/models` 拉——
这件事比看上去要紧：anthropic 端点的列表**落后于发布**。`glm-5.4`（2026-11-23 随 Coding Plan
上线）在 OpenAI 侧列表（`/api/coding/paas/v4/models`，`created=1795406400`）里已经有了，但
anthropic 侧 `/v1/models` 还停在 `glm-5.3-flashx-legal`，等它自己冒出来等于永远看不到新模型。
lite 套餐实测（2026-11-23）：1M 上下文（`"hello "×1,000,000` 通过，×1,100,000 报
`1261 Prompt exceeds max length`）、`max_tokens` 到 `131072`（`131073` 报 `1210` 范围错）、
anthropic 端点带图 200 且答对颜色、openai 端点工具调用回真 `tool_calls`。目前**没有**
`glm-5.4-flash` / `-flashx`（两者都 `1211 模型不存在`），别按 5.3 的 flash 家族类推。

`glm-5.4` **只有** zcode 和同源的 `glm` 两个通道提供（codebuddy 回 11102、traepat 不在目录），
所以目录必须自己带出能力：`models()` 从 `MODEL_CAPABILITIES` 附加 `images` / `tool_call` /
`reasoning` / `max_input` / `max_output`。不带的后果不是「少个图标」——聚合拿不到可合并的
字段，`/v1/models` 就报 `supports_images: false`，客户端据此在本地把图剥掉再发，而它明明
能看图。5.3 系列**故意不进**这张表：多通道都在报，聚合取并集更宽松，单在 zcode 侧声明
`images: false` 反而把所有通道一起收窄。

**ZCode Start Plan 错误响应**——`zcode-start/glm-5.3-flash` 的成功响应必须是 Anthropic Message（流式首个有效事件为 `message_start`）。上游即使返回 HTTP 200，若实际是额度/错误 JSON 或没有有效首事件，也不再向 Claude Code 伪报 200：额度错误（含 `1308`）转成 HTTP 429，其他无效响应转成 HTTP 502。若配置了模型顺序，未提交的失败可继续换档。OpenAI 兼容流式转换也支持上游以 LF 或 CRLF 分帧的 SSE（包括换行符跨网络块）。

**GLM 官方渠道（`providers/glm.py`，可选）**——`GlmProvider` 是 `ZcodeProvider` 的子类，
上游/直通转发/模型表/额度端点全部继承，唯一差异是凭据链：只认 `GLM_API_KEY` /
`~/.buddy-proxy/glm_api_key`，**绝不读** `~/.zcode`（两条 key 是独立购买的两个套餐，
串读会把 A 套餐的用量算到 B 头上、额度卡也对不上）。注册在 zcode 之后——两通道同时
启用时裸名 `glm-*` 仍先落 zcode，显式 `glm/<模型>` 前缀才定向官方 key。`buddy login glm`
负责打印领 key/配 key 指引（同 zcode：key 得在智谱控制台人工签发，无可自动化的登录）。
套餐权限 2026-10-06 实测（lite 档）：`glm-5.3` / `glm-5.3-flash` / `glm-5-turbo` 可用；
`glm-5.3-flashx` 仍 `1311 套餐暂未开放`，升级套餐后无需改代码即可用（预备接入）。
`glm-5.4`（2026-11-23）同套餐可用，模型表继承自 zcode。


### 7. MiMo Provider（`mimo/` 子包）

小米 **MiMo**（platform.xiaomimimo.com），以 `mimo/<id>` 寻址（`mimo-auto`、`mimo-pro`）。

| 接口 | 说明 |
| --- | --- |
| 凭据（方式一） | API key：`MIMO_API_KEY`（配 `MIMO_BASE_URL` 可切 billing/token-plan）、`~/.mimocode/auth.json`（MiMo 桌面「API Key」模式写入）、`~/.buddy-proxy/mimo_api_key.json` |
| 凭据（方式二） | **小米 SSO**：`buddy login mimo` 登录，凭据落 `~/.buddy-proxy/mimo_account.json`；没登录过则回退复用本机 MiMo 桌面登录态（读其账号 cookie），复刻桌面端的「两阶段换 `serviceToken`」，过期自动刷新、被拒自动重试一次 |
| 端点 | OpenAI 形态 `/chat/completions` 直通（流式/非流式） |
| **Anthropic（`/v1/messages`）** | 上游无 Anthropic 原生端点，故**响应反向转换**为 Anthropic 事件（`message_start`/`content_block_delta`/`message_stop`，含 `thinking` 与 `tool_use` 块），供 Claude Code 使用 |
| 登录 | `buddy login mimo` —— 打开浏览器用小米账号登录，命令行自动接住结果（同 `buddy login qoder`） |

#### 登录（`buddy login mimo`）

打开浏览器登录小米账号即可，**不用回终端做任何事**，也不用手工复制 cookie：

```bash
buddy login mimo       # 打开浏览器 → 登录 → 命令行自动继续
```

流程与 `buddy login qoder` 同构（device flow 那套）：生成登录链接 → 打开浏览器 →
长轮询等结果 → 落盘 `~/.buddy-proxy/mimo_account.json`（`0600`）。

> **为什么不用本地回调服务**（像 `buddy login trae` 那样）：小米的 `callback` 参数是
> 服务端**带签名**生成的，只认它自己白名单内的域。自建 `http://127.0.0.1:xxxx/cb`
> 会被直接拒——`{"code":10025,"desc":"Callback连接不合法"}`；拿它自己生成的
> `https://account.xiaomi.com/sts` 去试同样被拒（签名每次现算，外部无法伪造）。
> 所以走官方给第三方留的 `longPolling/loginUrl`（**不传 callback**，用 ticket 机制）。

两个踩出来的细节（2026-09 实测）：

- **`loginUrl` 是 API 端点，不是给人看的页面。** 浏览器直接开只会看到一段
  `{"code":70016,"desc":"登录验证失败"}` 的 JSON。真正的登录页（一个 SPA，二维码
  由 JS 渲染）藏在同一个响应的 `location` 字段里（`account.xiaomi.com/fe/service/login?...`），
  CLI 会跟一次跳转把它取出来。
- **必须用浏览器 UA。** 用客户端 UA 请求会直接 302，拿不到带 `location` 的那个响应体。

ticket 有效期 **300 秒**（Qoder 的 device flow 有 10 分钟）。CLI 的轮询截止时间锚定
链接自带的 `expires_in`，而不是拍脑袋的常量——ticket 过期后长轮询**依然挂住不返回任何
错误**，除了自己掐表没有别的信号可依赖。

凭据读取优先级：**登录落盘的文件优先**，没有才回退桌面 cookie 库——这样**新机器上不装
MiMo 桌面也能用**，装了桌面的老机器行为不变。API key 仍然优先于两者（配了 key 就别登录了，
登录了也不生效）。

管理页的额度面板给两行：**周额用量**与**套餐有效期**。注意这俩是**不同周期**——
额度窗口是「以订阅 `startTime` 为锚点的 7 天」，而套餐期限通常是 **30 天**。
上游 `percent` 字段是**剩余**百分比，面板已换算成「已用」。

```bash
buddy start
```

### 8. Qoder Provider（`qoder/` 子包）

阿里 **Qoder** IDE（国际版 qoder.com / 国内版 qoder.com.cn），以 `qoder/<id>` 寻址。

| 接口 | 说明 |
| --- | --- |
| 聊天面 | `/algo/api/v2/service/pro/sse/agent_chat_generation`（官方 IDE 同一个端点，也是**唯一**提供 Qwen3.8 的入口） |
| 签名 | **COSY 签名纯 Python 复刻**（无额外依赖、不打包官方 wasm）：`Authorization: Bearer COSY.<payload>.<sig>` + 必需的 `Cosy-User` 头，body 走 Qoder 私有字母表编码。国际版与国内版**都要签名**，区域只影响**取 token 的方式** |
| 凭据 | `buddy login qoder`（设备码流程 PKCE S256，可选区域）；也支持 `QODER_TOKEN` 等环境变量 |
| 额度 | 管理页额度面板：订阅额度 + 加油包 + 专属资源包（活动赠送，如「Qwen 专属积分」；各自带到期时间）（含套餐等级）；同步网络查询在线程池等待，不阻塞管理 API |
| **Anthropic（`/v1/messages`）** | 上游无 Anthropic 原生端点，故**响应反向转换**为 Anthropic 事件（`message_start`/`content_block_delta`/`message_stop`，推理内容转 `thinking` 块），供 Claude Code 使用 |

**三条上游怪癖**在 `_build_upstream` 里逐条消息归一化（不这么干整个请求会被拒；三条都是
Qoder 专属，公共转换器保持不动）：

- **`developer` role 在反序列化阶段就被拒** → 改写成 `system`，同时摘掉它可能带的
  `tool_calls`：`tool_calls` 只能挂在 `assistant` 上，`system` 带 `tool_calls` 会把后面
  那条 `tool` 回复一起带挂。
- **带 `tool_calls` 的消息，`content` 不能是 `null`**。Anthropic 的纯 tool_use
  回合转出来正是 `content: null`，于是**用过工具**的会话全挂、而裸问一句能成。上游对
  这个的报错文案**误导**——它说 `Messages with role 'tool' must be a response to a
  preceding message with 'tool_calls'`，害人往 tool 配对代码里白查——所以这里改写成 `""`。
  判据是**有没有 `tool_calls`**、不绑 role，且必须排在摘 `tool_calls` **之前**
  （顺序反了条件就永远不成立）；普通 assistant 的 `content: null` 是合法的，
  改成 `""` 反而凭空造一条空回复。

上游带内错误把真因放在 `details` 字段里（顶层 `message` 只有一句 `Error in upstream
response`）；`_describe_upstream_error` 会把它挖出来，并且失败按 Anthropic 的
`{"type":"error","error":{...}}` 形状返回，好让 Claude Code 认出这是终止性错误、而不是
对着同一个请求重试十次。

**模型名对外统一为「小写真实名」**（上游内部代号 `qmodel_38max` 这类名字看不出是什么模型）：

| 对外 id | 上游 key | 备注 |
| --- | --- | --- |
| `qoder/qwen4-max` | `qmodel_latest` | 最新一代 Qwen（0.4×，1M 上下文）；上游 key 原地改名（原名 Qwen3.7-Max），2026‑11‑17 起对外 id 是 `qwen4-max` |
| `qoder/qwen3.8-max` | `qmodel_38max` | 推理 + 读图（当前 0.2×，错峰优惠） |
| `qoder/qwen3.8-flash` | `qfmodel` | 推理 + 读图 |
| `qoder/glm-5.3` / `qoder/glm-5.3-flash` | `gmodel` / `gfmodel` | |
| `qoder/kimi-k3.1-pro` | `kmodel_latest` | |
| `qoder/minimax-m3.1-flash` | `mmodel` | |
| `qoder/deepseek-v4-pro` | `dmodel` | |
| `qoder/auto` | `auto` | 平台路由档位——上游实际**只有这一个档位**；当前也被上游关了（目录 `enable=false`） |

旧模型（Qwen3.7 系列、GLM-5.2、Kimi-K2.8-Preview、Qwen4-Max-Preview、Cantus、Sonus、DeepSeek-Flash）
**不列在列表里但仍可点名调用**——列表少一点，反而好找要用的。三种写法都接受：
对外 id、官方显示名（`Qwen3.8-Flash`）、上游内部 key（`qfmodel`）；内部 key 会在
`/v1/models` 里以 `upstream_key` 回显，便于排障对照。

**模型目录是账号级的**——全量账号报 14 个模型，受限账号可能只剩 Qwen3.8 两档（风控；
门是账号级的，且实测会漂移）。因此 `refresh_models` 遍历**全部**账号取并集（「至少一个
账号支持」）；启动时后台预热、之后每 `CACHE_TTL_S` 刷新一次（目录纯内存，没有预热的话
重启后列表会回落到打包的静态兜底表——界面曾因此只剩 2 个 qoder 模型）。个别账号缺个别
模型时，per-model 白名单放在随包的 `qoder/models.json`：条目
`{"id": "glm-5.3", "accounts": ["<uuid>", ...]}` 列出**支持**该模型的账号 id（UUID，
账号卡上可见）；未列出的模型、或 `accounts: "all"`，表示所有账号都支持。转发时**跳过**
不支持所请求模型的账号（不冷却、不算失败——账号没坏，只是没这个权益）；所有账号都不
支持时直接 404 快速失败，不再为不支持组合白付一次慢超时/带内 400。打包的兜底目录按
全量账号实测重建（三方模型恢复、倍率实测修正）；管理页给受限模型打「部分账号」标签
（悬浮显示支持账号），qoder 账号卡也提示受限情况（完整模型名单收进悬浮 tooltip，
免得十来个名字把卡撑高）。改 JSON 需重启（只加载一次，刻意保持静态）。

**Qoder 海外版（`qoderintl`）**：启动 Buddy 时已启用 `--qoder` 且存在 Global 区账号，
就会注册独立通道，管理页有单独的额度卡和签到行；额度与每日活动签到复用 Qoder provider
实现。海外额度卡是只读的，不会误调仅服务 CN 账号的重排/删除接口；账号卡标题用**账号名**
（alias 优先），多账号时分得清谁是谁。若 Buddy 已运行后才登录 Global 账号，需重启
Buddy 才会注册 `qoderintl`。

```bash
buddy start
```

#### 单次积分消耗

Qoder 上游**直接给出实扣积分**，不需要估算：每条 SSE 流末尾的 usage chunk 里除了 token
数，还有 `credits` / `original_credits` / `billable`。代理把它透传出来，管理页**积分**列
直接显示（2 位小数，完整精度仍在 `logs/metrics.jsonl` 里）。

注意这个字段在这里拼作 **`credits`（复数）**，而 CodeBuddy 是 **`credit`（单数）**——
只认一个就会把另一家的数据整条丢掉，这正是 Qoder 此前一直记 `credit: null` 的原因。
`core/metrics._credit_field` 两种都收，另以 `original_credits` 兜底。

**缓存命中几乎不计费**，所以输入列很大也可能只扣一点点。真实账号实测：

| 输入 | 命中缓存 | 未命中 | 输出 | 积分 |
|---:|---:|---:|---:|---:|
| 164,166 | 163,968 | 198 | 525 | 0.124 |
| 12,030 | 0 | 12,030 | 505 | 0.312 |

所以「输入 13 万多、只扣 0.07~0.13」是正常现象而不是 bug：约 99% 的输入命中了缓存。

#### 每日活动权益（签到）

Qoder 有个**「每日领 100 Credits」活动**（桌面端一启动就弹的那个）。它不在聊天面上，
而是走 `{openapi}/sash/api/v1/me/campaigns`；和 `/algo/**` 不同，这个面**不需要 COSY 签名**——
裸 `Authorization: Bearer <dt-token>` 就行（桌面端是在 Electron 主进程里调的，
日志里记作 `requestSource: "native_main"`）。

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| `GET` | `/sash/api/v1/me/campaigns` | 列出活动 + 领取状态 |
| `GET` | `/sash/api/v1/me/campaigns/{id}/reward` | 发奖结果 |
| `POST` | `/sash/api/v1/me/campaigns/{id}/claim` | **领取** |

Qoder 通道声明了 `supports_checkin`，因此会和 CodeBuddy 一起出现在管理页
**「打卡 & 额度」**面板里，并纳入自动打卡。多账号时逐个检查各自活动并显示账号明细，
避免首账号只有 `VIEW_DETAILS` 时把后续账号的签到奖励漏掉；手动领取会按顺位领取第一个可领账号。
若上游只返回 `VIEW_DETAILS` 等不可领取活动，界面会明确显示「有活动，暂无可领签到奖励」，
不会误报「今日无签到活动」或对其发送 claim。

**签到活动按机器指纹定向发放（2026-10-07 实锤，CN 与全球区一致）**：上游会根据
请求头里的 `Cosy-Machine*` 指纹决定要不要把当天的 `CLAIM_BENEFIT` 条目发给你——
签到条目只发给上游「认识」的设备。只带静态 `machine_id` 时，从未被代理领过的账号
（如只在桌面端签到的号）返回的活动列表里没有签到条目，界面误报「有活动，暂无可领
签到奖励」；桌面端同一账号却能看到。代理现在复刻桌面端的做法：调用 App 内置的
`runtime-info` 原生二进制（`/Applications/Qoder.app` / `Qoder CN.app` 的
`Contents/Resources/umid/` 下）生成每账号指纹，带上真实
`Cosy-MachineToken/Code/Type` 再请求，签到条目即正常出现。二进制缺失（没装桌面端）
或生成失败时回退纯静态头——已被代理领过的账号静态指纹也能看到条目（上游已登记），
新号则看不到。路径可用 `QODER_UMID_BIN` / `QODER_UMID_BIN_CN` 环境变量覆盖。
还有一层只读兜底处理进程会话定向：直连 `/sash` 仍没有 `CLAIM_BENEFIT` 时，代理只读
已安装桌面端最新 `main.log` 的末尾 2 MiB，仅接纳 payload `uid` 与账号逐字一致、日志足够
新且当前仍在 `startAt/endAt` 窗口内的签到条目；直连已有签到永远优先，别的 uid、坏行、
未来/过期窗口全部忽略，同 id 的桌面签到只替换直连降级出的 `VIEW_DETAILS` 占位。

三个值得知道的行为（均为 2026-09 真实账号实测）：

- **按天轮换，每天是新的活动 id。** 窗口就是 `10:00 → 次日 09:59`（UTC+8），
  `campaignKey` 每天自增（`act-20260923-556` → `-557`），`campaignId` 每天是新 UUID。
  永远重新拉列表，别把 id 缓存过天。
- **领取是幂等的。** 对已领过的活动再 POST 会返回 `200 {"status":"CLAIMED","replayed":true}`
  ——那是**重放**，不是新发奖（`claimedAt` 是过去那次的时间）。只有 `replayed: false`
  才代表真发了 Credits。
- **别信顶层 `claimable`** 来判断能不能领：它把 `VIEW_DETAILS` 类活动也算进来了。
  真正的判据是**逐条**看 `actionType == "CLAIM_BENEFIT" && claimStatus == "CLAIMABLE"`。

### 9. Gemini Provider（`gemini/` 子包）

Google **Gemini CLI** 的免费额度（Code Assist individuals），挂 `gemini/` 前缀：

```bash
buddy login gemini   # Google OAuth（PKCE + 本地回调）
buddy start
```

网关走的是与真实 gemini CLI 相同的 `v1internal:generateContent` 端点，请求指纹
（UA / `x-goog-api-client` / 不发 safetySettings）逐项对齐本机真 CLI 0.33.1——
对齐表与防封号注意事项见 `src/buddy_proxy/gemini/README.md`。

**缓存命中会透出**——上游 `usageMetadata.cachedContentTokenCount` 映射为 OpenAI 的
`prompt_tokens_details.cached_tokens`（`prompt_tokens` 口径已含缓存命中，这里不扣减）。
Anthropic 协议出口会把它转成 `cache_read_input_tokens` 并从 `input_tokens` 里扣除，
请求日志的缓存列随之有数。gemini 与 antigravity 两条通道共用这套转换，一起生效。

**登录与本机 gemini CLI 双向互通**（两边是同一个 OAuth client，凭证互认）：

- `buddy login gemini` 成功后，凭证按 CLI 的格式回写 `~/.gemini/`
  （`oauth_creds.json` 合并写 0600、`settings.json` 补
  `security.auth.selectedType=oauth-personal`、`google_accounts.json`
  记 active 邮箱）——写完 `gemini` 命令直接有登录态，不用再登一次。
- 反过来，`~/.gemini/oauth_creds.json` 已有可用登录态时，`buddy login gemini`
  会先问「直接使用它吗？」（默认 yes，跳过浏览器授权）；access token 过期
  会用同一 client 自动刷新，onboarding 自动补跑。

模型（免费层社区实测：flash 系约 250 请求/天、2.5-pro 约 100 请求/天，超了上游
429 原样透传）：`gemini/gemini-2.5-flash` / `-pro` / `-flash-lite`、
`gemini-3-pro-preview` / `gemini-3-flash-preview`。模型表在
`src/buddy_proxy/gemini/models.json`（`verified` 跑通后手工置 true）。

免费层的 prompt 会被 Google 审查用于训练（onboarding 响应里明说）——敏感内容
别走这条通道。

> **注意（2026-10）：** Google 已于 2026-06-18 产品性下线 Gemini CLI 免费个人层
> （onboarding 直接 `UNSUPPORTED_CLIENT`；官方 CLI 0.33.1/0.62.0 实测同样）。
> 免费个人账号请改用下面的 Antigravity 通道；本 gemini 通道继续适用于
> standard-tier（付费 / 绑了 `GOOGLE_CLOUD_PROJECT`）的场景。

> `--gemini` 只在想用这条通道时才需要；不加则 provider 不注册，`gemini/...`
> 模型名落到兜底通道。

### 10. Antigravity Provider（`antigravity/` 子包）

Google **Antigravity** 的额度（Gemini CLI 免费层的官方继任者；个人免费层与
Google AI Pro 订阅层都走这里），挂 `antigravity/` 前缀。一次 OAuth 登录同时
解锁 **Gemini 3.x、Claude Sonnet/Opus 和 GPT-OSS**；配额是两个独立池
（Gemini 组 / Claude+GPT 组），组内各模型共享 weekly + 5h 双池：

```bash
buddy login antigravity   # Google OAuth（PKCE + 本地回调）；检测到本机 agy 登录态可直接导入
buddy start
```

**登录支持从本机 `agy`（官方 Antigravity CLI）导入**——agy 把 OAuth token 存
系统 keyring（macOS `security find-generic-password -s gemini -a antigravity`），
`buddy login antigravity` 检测到会先问「直接使用它吗？」（默认 yes，跳过浏览器
授权；access token 过期自动用同一 OAuth client 刷新，onboarding 自动补跑）。
导入是**只读**的——agy 没有明文配置文件可回写，刷新后的新 token 只存我们自己的
`~/.buddy-proxy/antigravity_oauth.json`。

网关走 `cloudcode-pa.googleapis.com` 的 `/v1internal:streamGenerateContent`
端点（daily 端点优先、prod 兜底），请求指纹按 Antigravity 客户端逐项对齐
（`X-Client-Name`、身份 systemInstruction、envelope 形态——社区验证过的形态，
详见 `src/buddy_proxy/antigravity/README.md`）。上游只认
`fetchAvailableModels` 列表里的变体名（gemini 3 系裸名会被 429 伪装拒绝），
所以 `reasoning_effort` 按模型表声明的档位映射后缀（`models.json` 的
`efforts`/`default_effort`——如 `gemini-4-hydrogen` 默认 `-high`（另有 `-xhigh`）、
`gemini-3.8-flash` 实发 `gemini-3.8-flash-tiered`、`claude-opus-5-5` 实发
`claude-opus-5-5-medium`、`gpt-oss-120b` 实发 `gpt-oss-120b-medium`）。档位**不进模型 id**：对外和客户端里只有基名（`antigravity/gemini-4-hydrogen`），档位取请求体 `reasoning_effort`、缺省用 `default_effort`，所以 `antigravity/gemini-4-hydrogen-xhigh` 这种写法是未知模型（400）。刷新**不会**改变对外 id：上游回传的家族变体（`gemini-4-hydrogen-xhigh`、`claude-opus-5-5-medium`）会按最长家族前缀并回静态条目，`/v1/models` 里始终是基名。模型页手动刷新会遍历所有可用账号、取
`fetchAvailableModels` 并集，只裁掉已知 effort 后缀（绝不泛化裁掉 `-thinking` /
`-image` / `-agent` 这类模型身份），已知条目保留人工 metadata，新发现项立即可路由。
Kimi 的同一刷新按钮走官方 `GET /v1/models`；两者目录都归 provider 实例持有，整轮失败
保留旧快照，不污染其它实例。

**thoughtSignature 穿透协议转换**——gemini 系在每个 `functionCall` part 上
返回 `thoughtSignature`，多轮工具调用时上游强制要求原样带回（缺失 → `400
Function call is missing a thought_signature`）；claude/gpt-oss 系则要求
`functionCall.id` 与 `functionResponse.id` 成对回传（缺 → 400）。签名只在
OpenAI 协议的扩展字段里有容身之处，Anthropic 客户端（Claude Code 等）转换
时会把未知字段丢掉——所以走两条协议都忠实回传的通道：tool call id。响应
方向自造唯一 id 并把签名+函数名记进进程内 LRU（`gemini/thought_signature.py`），
请求方向凭 id 还原签名、把 `fc.id`/`fr.id` 配对，缓存未命中（如网关重启后）
时回落到上游接受（实测 200）的哨兵值 `skip_thought_signature_validator`。
三种行为均于 2026-10-03 对真实上游实证（矩阵见模块 docstring）。

**延迟与限频实测（2026-11-15，两个免费层账号，直连上游）**——同一短 prompt、
`maxOutputTokens=4096`（**给太小会被思考 token 吃光、返回空正文**）下的 TTFT p50：
`gemini-2.5-flash` ≈1 s、`gemini-3.5-flash-lite` ≈1 s、`gemini-3.8-flash` 7–10 s、
`gemini-4-hydrogen-xhigh` 9–14 s、`gemini-4-hydrogen-high` ≈11 s、
`gemini-4-argon` 80–86 s（独立周池，且会排在其他请求后面——后测的一次比先测的还慢）、
`claude-sonnet-5-5-medium` ≈1.7 s、`claude-opus-5-5-medium` ≈3.7 s、
`gpt-oss-120b-medium` ≈1.4 s。`gemini-2.5-flash` 与 `gemini-3.5-flash-lite`
**20 req/s 连打 5 秒（100 次）全部 200**，没探到限频天花板，TTFT 也没恶化。
池级 `remainingFraction` **不能**用来预测排队（读到 ≈1.0 时 `gemini-3.8-flash`
仍等了 30–70 s 首字）——要快慢只能实测，别看配额条。当天复核后**已从目录删除**
（2026-11-15 每个默认档都对真实账号重测）：`gemini-3.1-pro`（`-low`/`-high` 都
404 `NOT_FOUND`）、`gemini-3.6-flash`（裸名 404；`-medium` 两账号全 429，复测
挂起 >5 分钟）、`claude-sonnet-4-6` / `claude-opus-4-6-thinking`（HTTP 200，但正文
就是空壳「Claude Opus 4.6 is no longer available. Please switch to Claude Opus 5.5.」）。
完整表格与复测脚本（`tools/bench_antigravity.py`）见
[`docs/antigravity-bench.md`](docs/antigravity-bench.md)。

**空内容不再当成功**（2026-11-16）——上游偶发「只想了没答」：流里
`outputTokens: 0`、`finishReason: STOP`，parts 只有 `thought: true` 或干脆为空。
旧闸门一见 `candidates` 就透传，客户端收到的是「成功但没有内容」，dsh 归类
`EMPTY_RESPONSE` 重试 5 次后中止整轮（实测 `gemini-4-hydrogen` 长上下文第 6–8 轮
连续复现）。现在闸门只在见到**真负载**（`text` / `functionCall` / `inlineData`）
时才 commit，纯 thinking 继续等；真负载前 EOF 或带 `finishReason` 的空 candidates
都按空内容换号（不冷却账号，这不是账号问题），全部账号都空时明确返回 502
`antigravity <model> stream returned no content`，非流式同理。

模型（2026-11-15 每个默认档都实测 200；表在
`src/buddy_proxy/antigravity/models.json`）：
`antigravity/gemini-4-argon`（默认 `-medium`，可 `-low`/`-high`；**独立周池**，
首字 35–86 s，只在重推理时用）、`gemini-4-hydrogen`（默认 `-high`，可
`-low`/`-medium`/`-xhigh`；TTFT 不跟档位单调，`-low` 反而最慢 34 s）、
`gemini-3.8-flash`（默认 `tiered` 自动档，`-low`/`-medium`/`-high` 也可用）、
`gemini-3.1-flash-image`（生图：走 `chat/completions`，图片在
`choices[0].message.images[]`；Anthropic 出口转成 `image` content block）、
`claude-opus-5-5`（默认 `-medium`，可 `-low`/`-high`）、`claude-sonnet-5-5`
（默认 `-medium`，可 `-low`/`-high`）、`gpt-oss-120b`（实发
`gpt-oss-120b-medium`）。

管理面板配额区在 `fetchAvailableModels` 可达时按组显示真进度条（组内取最紧
水位）：剩余量用千分制展示（如 `989.9 / 1000`，小数看着直观）并带下次重置
时间；面板标题行同时按顺序用 `/` 分割列出各分组池的剩余量（如 `剩 X / Y / Z（各 1,000） · 千分制水位`，
多账号时按组各自累加）；拿不到（未登录/接口失败）退化为静态说明。

**请求日志的 Credit 列**——上游没有积分字段、也没有公开的抵扣公式，唯一可观测
的计费信号就是池水位 `quotaInfo.remainingFraction`。每条请求的值 = **收尾时读到
的水位与上一次读数之差**（×1000，**标定系数，不是官方口径**）。读数必须来自
**一条固定的长连接**：水位按连接/接入节点缓存，每次新建连接读到的是另一份快照
（`0.7551521 / 0.7562798 / 0.7592398` 随机跳，还会回升）；固定在一条连接上则
逐条单调下降（`0.7562798 → 0.75617707 → 0.7560655 → 0.7559592 → 0.7558411`），
落差与该条请求体量对得上（1 token ≈ 0.0000015，4393 token ≈ 0.0008）。但精度
只够**看量级**：水位只有 4 位有效数字，同样规模的一条请求实测 0.11 / 0.12，也
出现过 6.41；上游还会自己回升（空转 30 s 实测 +0.0014）。回升、读不到水位、或
落差小到 round(2) 归零时一律记 `—`（不拿 0 冒充免费），回升时基线跟到新读数，
免得下一次落差虚增。当量级参考，不要当账单。

**多账号 + 自动 failover**——换一个 Google 账号再跑一次
`buddy login antigravity` 即追加为备用账号（相同邮箱登录 = 更新该账号凭据、
顺位不变）。账号按 priority 主备降级（初始为登录顺序，**管理页可调**：
Antigravity 面板每张账号卡片悬停出 ▲▼（多账号时），点按即提交完整的
账号 id 顺序到 `POST /ui/api/antigravity/accounts/order`，priority 重写为
0..n-1——列表不全/重复一律 400，added_at 保留不动；quota 缓存键带
priority，重排后旧额度快照自动失效换新顺位；界面随即换位——写后刷新会等
在飞请求落定再补发真重取，不被写前的旧响应顶回旧顺序）。每张账号卡右上角
还有 **↻ 刷新**（kimi 面板同款）：`POST /ui/api/benefits/refresh` 作废本通道
额度缓存立即重查（`benefits.invalidate_quota`，按键前缀删、不波及他通道与
签到状态），不用等 5 分钟 TTL。卡片标题行的 **✎ 改名**（四通道同款：
qoder/kimi/antigravity + trae 签到明细行）弹窗改**显示名**（`alias` 字段，
`POST /ui/api/{qoder|kimi|antigravity|trae}/accounts/rename`）：只改管理页
显示，凭据与顺位都不动；清空提交即恢复默认名（邮箱/官方昵称）。alias 是
账号索引里的独立字段：重登（upsert 只碰 nickname/name/email 具名键）与
索引自愈重写（`kept.append(AccountRef(...))` 是唯一从 entry 重建字段的点）
都不会丢；显示名全链路同一套（额度卡标题、trae 签到明细行都走
alias > name/email/nickname > id）。主账号撞 429（额度）/ 403 /
凭据失效时进内存冷却（429 尊重 `Retry-After`，默认 5 分钟；普通 403/凭据问题
60 秒；**403「Verify your account to continue.」= Google 风控拉黑**——账号
能登录但上游一律拒，按 6 小时档冷却，面板副标题标注「疑似拉黑」）并
自动换下一个账号重放请求；业务 4xx（模型名写错等）原样透传不换号。冷却只放
内存不落盘，重启即清零（每账号重新探测一次）。全部账号都在冷却中时转发直接
429 快速失败；全部账号都试败时报错里逐账号说明当前状态（谁在额度冷却剩几分钟、
谁疑似被拉黑），不再只有一句「最后错误 HTTP xxx」。**上游超时分级**（实测
依据：成功请求首字节 p50 4.8s / p90 13s / p99 57s，非流式成功最长 16s，而
旧的 600s read 让挂死调用白等 10 分钟）：流式 90s（相邻两次读的上限，首事件
前卡死与流中卡死都按它断）、非流式 120s（= 总时长上限）、连接 15s。超时与
网络错误不再打断 failover（过去直接 504/502 穿透整个账号循环）：当前账号
进 60s 短冷却换下一个重试（机器级断网时全账号一起短冷却 = 通道级快速失败，
到点自动重探）；干净 EOF 仍不冷却。failover 另有 180s **尝试期预算**——前面
账号把时间烧完后不再开新尝试（已提交的流不受限，流中卡死由 read 超时管）。
流式请求绝不重复计费：
首个上游事件先压住，语义内容开始前的
带内 429/403 错误会换号重放；语义事件一旦出现就绝不重放。闸门对响应流只开
一次迭代器（httpx 流一次性消费，重开会抛 StreamConsumed 静默丢光剩余事件，
claude 流式曾因此完全空流），缓冲行补放与换号前排空都续跑这同一个迭代器。

凭据存放在 `~/.buddy-proxy/antigravity/`（`index.json` + 每账号一份 0600
JSON，上限 8 个）。旧的单账号文件 `~/.buddy-proxy/antigravity_oauth.json`
首次访问自动迁移为账号 #1（旧文件保留作备份）。删除账号走管理页卡片上的
✕ 按钮（`POST /ui/api/antigravity/accounts/delete`，弹窗确认——不走系统
`confirm()`，与站内弹窗组件同款）：索引
条目、cred 文件与冷却标记一并移除，比手删 JSON 文件干净（手删也会被索引
自愈兜住）。管理页有独立的 Antigravity 面板（Trae PAT 同款布局）：
每账号一块（标题=账号名——✎ 改过的别名优先、否则邮箱，副标题=冷却 /
疑似拉黑 / 缺 project 状态），
下面是它自己的各组进度条；登录新账号后 quota 快照随即失效重查（缓存键带
账号指纹），不会顶着旧单账号数据满 TTL。

> `--antigravity` 只在想用这条通道时才需要；不加则 provider 不注册，
> `antigravity/...` 模型名落到兜底通道。

### 11. 火山方舟 Provider（`providers/ark.py`）

`ArkProvider` 只做三件事：**读本地配置 → 选上游端点 → 按客户端协议翻译**。它**不带任何
默认模型表、不含任何 key**——方舟按自定义推理接入点（`ep-...`）计费，接入点 id 是账号私有
资源，写进代码既越权又没法维护。

| 接口 | 说明 |
| --- | --- |
| 配置 | 模型表：`~/.buddy-proxy/ark.json`（`{"base_url"?, "models":[{"id","endpoint"\|"model",...}]}`）；key：`ARK_API_KEY` > `~/.buddy-proxy/ark_api_key`（首行裸 key，0600）；base_url：`ARK_BASE_URL` > 文件 > 北京区默认值 |
| 配置容错 | 文件缺失/JSON 坏掉/条目非法（缺 `id`、缺接入点、`id` 重复）一律**跳过而不抛**，模型表可能为空；可操作提示留给 `ensure_auth()`（401 + 指向这两个文件的文案） |
| 上游选择 | `ARK_UPSTREAM_PROTOCOL=auto`（默认）先打 `/responses`，只有 `404 + InvalidEndpointOrModel*` 才降级 `/chat/completions` 并在进程内记忆；`responses` / `chat` 可强制。400/401/403/429 **不降级** |
| 请求 | 一律 `stream: true`；chat 上游自动补 `stream_options.include_usage`（不开就拿不到 usage）；responses 上游经 `codex.projection.chat_to_responses_request` 投影 |
| 响应（`openai`） | 上游 chat → 原样透传；上游 responses → `ResponsesToChatStream` 折叠成 chat chunk。非流式输出 `chat.completion` |
| 响应（`responses`） | 上游 responses → 原样透传；上游 chat → `ResponsesStreamConverter` 反向转换。非流式输出 `response` 对象 |
| 响应（`anthropic`） | 复用 `protocols.anthropic_adapter.sse_to_anthropic_stream`（与 dumate 同一份事件机：thinking / tool_use / usage 扣缓存），非流式回整条 Message |
| 首事件闸门 | `_iter_upstream_events`（解析路径）与 `_pass_through_stream` → `_gate_inband_error`（透传路径）**各一道**；上游 200 带内报错还原成 `HTTPException` |
| 错误透传 | 上游 ≥400 先 `aread()` 再 `aclose()`（否则拿不到真实错误体），状态码与错误体原样回客户端；网络异常 → 502，超时 → 504 |
| 对外模型名 | 恒为 `ark/<id>`（`message_start.model`、`response.model` 都是它）；`ep-...` 与接入点背后的平台模型真名都不外泄 |
| 额度 | `quota()` 恒 `None`——无公开余额接口，不出卡、不编数字 |

配置示例（**占位符**，真实接入点与 key 只写在本地）：

```json
{
  "base_url": "https://ark.cn-beijing.volces.com/api/v3",
  "models": [
    {"id": "ds-flash", "endpoint": "ep-xxxxxxxxxxxxxxxx", "name": "DeepSeek Flash"}
  ]
}
```

> `--ark` 只在想用这条通道时才需要；不加则 provider 不注册，`ark/...` 模型名落到兜底通道。

## 免责声明

本项目仅供学习与研究使用，请遵守 CodeBuddy 的服务条款，使用风险自负。
