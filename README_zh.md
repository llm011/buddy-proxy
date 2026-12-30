<div align="center">

# <img src="src/buddy_proxy/web/static/favicon.svg" width="32" height="32" align="absmiddle" /> buddy-proxy

**把你已有的 AI IDE / coding 客户端订阅额度，变成一个标准的本地模型网关。**

一个端点，按模型名路由，三种协议（OpenAI Chat Completions / Responses / Anthropic Messages）。

[English](README.md) · [中文文档](README_zh.md) · [文档索引](docs/README_zh.md)

</div>

---

## 27 条通道

每条通道都有自己「非这样不可」的理由 —— 点击进详情页。

<p align="center">
  <a href="docs/providers/codebuddy.md"><img src="docs/assets/logos/codebuddy.svg" width="44" alt="CodeBuddy" title="CodeBuddy" /></a>
  <a href="docs/providers/trae.md"><img src="docs/assets/logos/trae.png" width="44" alt="Trae" title="Trae" /></a>
  <a href="docs/providers/qoder.md"><img src="docs/assets/logos/qoder.svg" width="44" alt="Qoder" title="Qoder" /></a>
  <a href="docs/providers/kimi.md"><img src="docs/assets/logos/kimi.png" width="44" alt="Kimi" title="Kimi" /></a>
  <a href="docs/providers/antigravity.md"><img src="docs/assets/logos/antigravity.png" width="44" alt="Antigravity" title="Antigravity" /></a>
  <a href="docs/providers/gemini.md"><img src="docs/assets/logos/gemini.svg" width="44" alt="Gemini CLI" title="Gemini CLI" /></a>
  <a href="docs/providers/aistudio.md"><img src="docs/assets/logos/aistudio.svg" width="44" alt="AI Studio" title="Google AI Studio" /></a>
  <a href="docs/providers/codex.md"><img src="docs/assets/logos/codex.svg" width="44" alt="Codex" title="Codex" /></a>
  <a href="docs/providers/copilot.md"><img src="docs/assets/logos/copilot.svg" width="44" alt="Copilot" title="GitHub Copilot" /></a>
  <a href="docs/providers/codearts.md"><img src="docs/assets/logos/codearts.svg" width="44" alt="CodeArts" title="CodeArts" /></a>
  <a href="docs/providers/comate.md"><img src="docs/assets/logos/comate.png" width="44" alt="Comate" title="Comate" /></a>
  <a href="docs/providers/kiro.md"><img src="docs/assets/logos/kiro.svg" width="44" alt="Kiro" title="Kiro" /></a>
  <a href="docs/providers/raccoon.md"><img src="docs/assets/logos/raccoon.png" width="44" alt="Raccoon" title="商汤小浣熊" /></a>
  <a href="docs/providers/doubao.md"><img src="docs/assets/logos/doubao.png" width="44" alt="Doubao" title="豆包" /></a>
  <a href="docs/providers/dumate.md"><img src="docs/assets/logos/dumate.svg" width="44" alt="DuMate" title="百度搭子" /></a>
  <a href="docs/providers/joycode.md"><img src="docs/assets/logos/joycode.png" width="44" alt="JoyCode" title="JoyCode" /></a>
  <a href="docs/providers/qwenpc.md"><img src="docs/assets/logos/qwenpc.png" width="44" alt="QwenWork" title="千问办公" /></a>
  <a href="docs/providers/mimo.md"><img src="docs/assets/logos/mimo.png" width="44" alt="MiMo" title="小米 MiMo" /></a>
  <a href="docs/providers/inkstone.md"><img src="docs/assets/logos/inkstone.png" width="44" alt="Inkstone" title="书生·端砚" /></a>
  <a href="docs/providers/loomy.md"><img src="docs/assets/logos/loomy.png" width="44" alt="Loomy" title="Loomy" /></a>
  <a href="docs/providers/deepseek.md"><img src="docs/assets/logos/deepseek.png" width="44" alt="DeepSeek" title="DeepSeek 官方" /></a>
  <a href="docs/providers/ark.md"><img src="docs/assets/logos/ark.png" width="44" alt="Ark" title="火山方舟" /></a>
  <a href="docs/providers/zcode.md"><img src="docs/assets/logos/zhipu.png" width="44" alt="ZCode" title="ZCode" /></a>
  <a href="docs/providers/glm.md"><img src="docs/assets/logos/zhipu.png" width="44" alt="GLM" title="GLM 官方" /></a>
  <a href="docs/providers/zcode-start.md"><img src="docs/assets/logos/zhipu.png" width="44" alt="ZCode Start" title="ZCode Start Plan" /></a>
  <a href="docs/providers/yuntoken.md"><img src="docs/assets/logos/yuntoken.svg" width="44" alt="YunToken" title="YunToken" /></a>
  <a href="docs/providers/runninghub.md"><img src="docs/assets/logos/runninghub.png" width="44" alt="RunningHub" title="RunningHub" /></a>
</p>

<details open>
<summary><b>通道速览</b>（每条都有具体的特色说明）</summary>

<br>

### 订阅 / 免费额度

| 通道 | 特色 |
|---|---|
| **[CodeBuddy](docs/providers/codebuddy.md)** | 默认通道。**唯一把客户端身份做成硬风控**的上游 —— 核心工作量不在协议转换，在身份脱敏与错误四档分类 |
| **[Trae](docs/providers/trae.md)** | 一条通道拆成三个独立 provider（CN / 海外 / PAT）；解密 IDE 本地登录态 |
| **[Qoder](docs/providers/qoder.md)** | COSY 签名**纯 Python 从零复刻**，不加载厂商 wasm |
| **[Kimi](docs/providers/kimi.md)** | 仓库 failover 结构的模板 —— `CooldownTracker` 的源头 |
| **[Antigravity](docs/providers/antigravity.md)** | **防封号实践最密集**的通道；一次 OAuth 解锁 Gemini / Claude / GPT-OSS 三族 |
| **[Gemini CLI](docs/providers/gemini.md)** | 指纹**逐字节对齐本机真实 CLI**（不是抄第三方）；与 gemini CLI 双向互通 |
| **[Codex](docs/providers/codex.md)** | 唯一上游不是 Chat Completions 的通道，自带 Responses 双向投影 |
| **[Copilot](docs/providers/copilot.md)** | 三端点 × 三协议出口矩阵 + 把 MCP 工具 schema 救回来的收敛层 |
| **[CodeArts](docs/providers/codearts.md)** | 上游只有加密 SSE，**传输层加密栈自己实现**（HMAC-SHA256 + ECDH + SM4-GCM） |
| **[Comate](docs/providers/comate.md)** | 纯 Python 直连，不跑厂商 Node 插件 / wasm；上游是「会话 + 任务 + 执行」三段式 |
| **[Kiro](docs/providers/kiro.md)** | 唯一上游回 **AWS EventStream 二进制帧**（不是 SSE）的通道 |
| **[小浣熊](docs/providers/raccoon.md)** | **防封号工程最重**：并发闸门 / token 预算 / 设备台账，三个机制都是被真实封号逼出来的 上游确认改密后先加密保存新密码，再重新登录。 遇到 200109 停止本次请求，仅冷却受限账号；倒计时不是上游解封承诺。 |
| **[豆包工作CDP](docs/providers/doubao.md)** | 复用 App 内置 Chromium，**纯 stdlib CDP 零依赖**；不支持 tool use。每日签到改为**纯 HTTP**（`item/reward/claim`）优先、CDP 按钮兜底，并**遍历 `multi_sids` 里的全部账号** |
| **[豆包工作](docs/providers/doubaowork.md)** | **纯 HTTP 多模型直连**（DeepSeek / Kimi / GLM / 豆包）+ Cookie 账号池，不依赖 CDP/浏览器；**纯模型接口、永不创建上游会话**（不会在豆包 App 多出对话）；工具调用走文本约定；每日签到也是纯 HTTP 逐号查/领 —— 展示名「豆包工作」；账号卡接入标准多账号模板（自动拉昵称 / 别名 / ▲▼ 顺位 / 📌 置顶 / ⏸ 临时下线 / ✕ 删除）；积分**逐账号**余额 + 对话扣减估算（`/ui/api/doubaowork/credits`） |
| **[百度搭子](docs/providers/dumate.md)** | 直连桌面 App 的本地 OpenAI 兼容代理，**无需任何云端 token** |
| **[JoyCode](docs/providers/joycode.md)** | 复用桌面端自己拉起的本地 sidecar（Responses API） |
| **[千问办公](docs/providers/qwenpc.md)** | 原生双协议零转换；凭证架构经过三次试错 |
| **[MiMo](docs/providers/mimo.md)** | OpenAI 直通；登录只能走官方长轮询 |
| **[书生·端砚](docs/providers/inkstone.md)** | Electron 桌面 Agent，**自研模型调用协议**（非 OpenAI 兼容） |
| **[Loomy](docs/providers/loomy.md)** | Electron 桌面 Agent，内核是 OpenCode，走标准 OpenAI 兼容协议 |

### 按量计费 / 官方 API

| 通道 | 特色 |
|---|---|
| **[DeepSeek](docs/providers/deepseek.md)** | 三协议**原生直通零协议转换**；Anthropic 历史自动补齐 DeepSeek 必需的 thinking 回传；预付费余额，**没有积分倍率概念** |
| **[MiniMax](docs/providers/minimax.md)** | 三协议原生直通；Coding Plan 额度**只有百分比**（上游不给绝对分母）  · 闲时提示。 |
| **[MiniMax Code](docs/providers/minimax-code.md)** | 走**官方 `mcode-public` 设备码 OAuth**（与桌面端同种会话），请求打 MiniMax Code 的**托管网关** `agent.minimax.cn`：按 Token Plan 计费、享官方**闲时 0.5×**（北京时间 23:00–09:00），每日签到也走官方接口（同一份 token，不需要桌面客户端和辅助功能权限）。请求只带 `Authorization: Bearer`，不发 API key 占位符、不冒充客户端。 |
| **[火山方舟](docs/providers/ark.md)** | 模型名与 key **一律不进代码**，模型表全来自本地 `ark.json` |
| **[AI Studio](docs/providers/aistudio.md)** | 默认走 **flex 半价档**，被拒自动回退 standard；另有隐式上下文缓存叠加降本 |
| **[ZCode](docs/providers/zcode.md)** | anthropic 零转换；openai 端点**必须带 `/coding` 前缀**（用错端点看起来像套餐没钱） |
| **[GLM](docs/providers/glm.md)** | 与 ZCode 同源但**凭据链刻意分家** —— 两条 key 两个独立套餐 |
| **[ZCode Start](docs/providers/zcode-start.md)** | 风控要求一整套身份字段，**缺一个就 3012**；套餐权限极窄 |

### 自建 / 非对话

| 通道 | 特色 |
|---|---|
| **[YunToken](docs/providers/yuntoken.md)** | 自建聚合网关直通；**基址刻意不硬编码默认值**（开源仓库不该钉死别人的基础设施） |
| **[RunningHub](docs/providers/runninghub.md)** | 唯一**不做对话**的通道：生图 / 生视频 / 跑 ComfyUI 工作流 |

</details>

---

## 快速开始

```bash
uv sync
./buddy install            # 一次性：把 buddy 装到 PATH
buddy start                # 启动并打开 http://127.0.0.1:8787/ui
buddy login codebuddy      # 登录你有的通道
```

```bash
curl http://127.0.0.1:8787/health      # 服务 + 认证状态
curl http://127.0.0.1:8787/v1/models    # 模型列表
```

默认只启用 CodeBuddy / Trae / Comate。其它通道要么加 `--<通道>` 启动参数（等价 `<通道>_ENABLED=1`），要么在管理页「设置 → 通道」里勾选，`buddy restart` 后注册 —— 通道网格里列了**全部**已知通道，没注册的标「未启用」，没有独立开关的灰掉并在旁边写清真实开法。

在管理页的模型行打开 **… → 模型设置**，可为支持的模型设置默认思考强度和上下文窗口；请求显式指定的值优先。界面设置也可独立隐藏图片和视频页签，不影响接口。

默认只监听 `127.0.0.1:8787` —— **`/v1/*` 没有任何鉴权**，暴露到 `0.0.0.0` 等于让局域网任何人花你的订阅额度。

---

## 核心能力

<table>
<tr><td width="50%" valign="top">

**三协议统一出口**

`/v1/chat/completions`（OpenAI）、`/v1/responses`（Codex CLI）、
`/v1/messages`（Claude Code）。同一个模型可以走任意一个协议，
每个通道负责把响应转回客户端要的那个形状。

</td><td width="50%" valign="top">

**多账号 failover**

大多数订阅通道支持多账号，按登录顺序主备轮换。账号级错误
（401 凭据失效 / 429 额度耗尽）冷却当前号自动换下一个。
管理页支持按剩余额度加权负载均衡、会话粘性轮转、置顶、改名、暂停。

</td></tr>
<tr><td valign="top">

**模型顺序（候选 failover）**

「顺序」卡片点「✎」改名可设置当前浏览器的显示名，留空恢复；卡片头右侧的 `⧉` 复制键名、`🧪` 测试候选通道，与 `📌` 置顶统一为纯图标按钮。调用和复制仍用原模型键。

给一个裸模型名配一串候选通道，逐个尝试直到成功。
流写出之前失败才 failover（否则上游会重复计费）；
本地 DNS 失败不冷却；机器级抖动只冷却 30 秒。
上下文装不下的候选直接跳过，全部装不下则回
`400 context_length_exceeded` 让客户端 compact，
而不是悄悄截断历史。近 24 小时用量面板区分请求、派发、已观测发送和缓存读取，支持自选逐模型输入上限。请求日志可查看跳过原因、估算值和输入预算。详见 [models_zh.md](docs/models_zh.md)。

</td><td valign="top">

**额度 / 打卡 / 到期告警**

每日自动签到 + 35 天日历与当日明细；到期（作废）与重置（周期）
是两个独立字段，不会混淆；7 天内到期和低余额两级告警，
按积分 / 非积分单位分别判定阈值。额度卡标题栏可点击路由开关的文字，
账号导入、添加与刷新操作统一为纯图标 + Tooltip 按钮。
AGY Safe 按账号和模型组显示官方 5 小时额度，与单次请求积分分开。详见 [ui_zh.md](docs/ui_zh.md)。

</td></tr>
<tr><td valign="top">

**真实扣费 vs 估算，界面上分开**

上游实扣显示实心，本地估算显示 `≈` + 45% 透明；
没有积分概念的通道显示 `—`，**不编造倍率**。
DuMate 支持与上游账单逐条对账（严格一对一，平局不裁决）。

</td><td valign="top">

**脱敏与上下文压缩**

`--desensitize`：合规词插零宽空格；对 CodeBuddy 在线上硬拒的
客户端指纹（Claude Code / Codex / dsh）**整段替换**成行为契约摘要
—— 零宽空格过不了通道校验，这是唯一有效路径。
`--optimize-context`：压缩长历史 / 大 schema / 超大工具输出。

</td></tr>
</table>

---

## 接入客户端

| 客户端 | 配置 |
|---|---|
| Codex CLI | `~/.codex/config.toml` → `wire_api = "responses"` |
| Claude Code / CC Switch | `base_url` 填 `http://127.0.0.1:8787/v1/messages` |
| OpenCode / Grok CLI / Oh My Pi | `baseURL: http://127.0.0.1:8787/v1`，`apiKey: noop` |

所有客户端都是同一个端点；API Key 留空，`model` 填 `/v1/models` 里任意 id。
**完整配置示例见 [clients_zh.md](docs/clients_zh.md)**。

> 不知道模型名？管理页每个模型行都有复制按钮，复制出来的就是
> **带通道前缀**的完整字符串（`trae/gpt-6`、`ark/ds-flash`）——
> 正是客户端 `model` 字段该填的东西。

---

## 文档

| 文档 | 内容 |
|---|---|
| **[README_zh.md](docs/README_zh.md)** | **文档索引** —— 从这里进 |
| [architecture.md](docs/architecture.md) | 整体架构与不变量 |
| [models_zh.md](docs/models_zh.md) | 模型目录、路由规则、候选 failover、积分口径 |
| [cli_zh.md](docs/cli_zh.md) | `buddy` / `proxy.sh` / 命令行参数 / 环境变量 / 状态目录 |
| [clients_zh.md](docs/clients_zh.md) | 各客户端接入配置 |
| [ui_zh.md](docs/ui_zh.md) | 管理界面 `/ui` 的全部功能 |
| [docs/providers/](docs/providers/) | 27 条通道的详情页（仅中文） |

> 五篇顶层文档与索引都是双语（`X.md` 英文、`X_zh.md` 中文），英文读者从
> [English README](README.md) 进入会落到英文版。27 篇通道详情页目前只有中文。

---

## API 端点

| 方法 | 路径 | 用途 |
|---|---|---|
| `GET` | `/ui` | 管理界面（`/` 会 302 跳到这里） |
| `GET` | `/ui/api/*` | 管理 API（仅 localhost） |
| `GET` | `/health` | 服务 + 认证状态 |
| `GET` | `/v1/models` | 模型列表 |
| `POST` | `/v1/chat/completions` | OpenAI chat（工具 + 流式） |
| `POST` | `/v1/responses` | Responses API（Codex CLI） |
| `POST` | `/v1/messages` | Anthropic Messages（Claude Code） |
| `POST` | `/v1/tools/search` | 网页搜索（固定走 DeepSeek 官方） |
| `POST` | `/v1/tools/fetch` | 抓页面转 Markdown（固定走 DeepSeek 官方） |
| `POST` | `/v1/audio/speech` | 语音合成 TTS（固定走 MiniMax 官方，OpenAI 兼容） |
| `POST` | `/v1/audio/transcriptions` | 语音识别 ASR（固定走 MiniMax 官方，OpenAI 兼容） |
| `POST` | `/v1/images/generations` | 文生图（固定走 MiniMax 官方，H3-Image / Highspeed） |
| `POST` | `/v1/images/edits` | 图片编辑（1~16 张参考图，固定走 MiniMax 官方） |
| `POST` | `/v1/video_generations` | 创建视频任务（固定走 MiniMax 官方，异步，返回 task_id） |
| `GET` | `/v1/video_generations/{task_id}` | 查询视频任务状态 |
| `DELETE` | `/v1/video_generations/{task_id}` | 取消排队 / 删除终态任务 |

端点用本地会话认证，不需要额外 token。

> `/v1/tools/*` 是例外：别的端点都按模型名路由，这两个只吃一个 query/URL，
> 而 DeepSeek 的这组 API 是**私有**的（OpenAI / Anthropic 没有对应物，别的通道也没实现），
> 所以写死走官方。**按成功请求计费**（失败、空结果、超时免费；单价以上游为准，
> 数字只在 `tools_api.py` 的注释里）——
> 这也是**刻意不做缓存**的原因：缓存会让账单和实时行为脱钩。

> `/v1/audio/*` 同理固定走 MiniMax 官方，与 `providers/minimax.py` 共用凭据：
> `MINIMAX_API_KEY` 或 `~/.buddy-proxy/minimax_api_key`（不要求开 `--minimax` 通道）。
> - `POST /v1/audio/speech`：OpenAI 风格 JSON `{"input", "voice", "model", "response_format",
>   "speed", "emotion", "voice_setting", "audio_setting"}` → **直接返回二进制音频**
>   （`Content-Type` 按格式，附 `X-Buddy-Audio-Format`）；`response_format=base64_json` 时回
>   `{"audio", "format", "duration_ms"}`。
> - `POST /v1/audio/transcriptions`：multipart `file` + `model` + `response_format`
>   （json / verbose_json / srt / vtt）+ `language` + `stream`；`json` 回
>   `{"text", "duration"}`，其余原样透传。
>
> 管理页「🎙️ 语音」页签里可以直接试听 TTS、上传音频转写，并附客户端 cURL / SDK 用法。

> `/v1/images/*` 与 `/v1/video_generations*` 同样固定走 MiniMax 官方、共用同一份
> `MINIMAX_API_KEY` / `minimax_api_key`（不要求开 `--minimax` 通道）。
> - `POST /v1/images/generations`：`{"model", "prompt", "size" 或 "aspect_ratio"+"area",
>   "n" 1~10, "response_format" "url"|"b64_json", "stream", "disable_prompt_enhanced"}`
>   → `{"data":[{"url"|"error", "size", "revised_prompt"}]}`（单张失败在 `data[].error`，
>   整体仍 200）。
> - `POST /v1/images/edits`：同上另加 `images: [{"image_url"}...]`（1~16 张，公网 URL /
>   `mm_file://` / data URI）。
> - `POST /v1/video_generations`：`{"model", "content":[{"type":"text","text"}|{"type":"image_url",
>   "image_url":{"url"},"role":"first_frame"}], "duration", "resolution", "ratio", "generate_audio"}`
>   → `{"task_id"}`；成片用 `GET /v1/video_generations/{task_id}` 轮询
>   （`status`: queued / running / succeeded / failed / cancelled，成片地址在
>   `task.content.url`）。`DELETE` 取消排队中的任务或删除终态任务。
> - 其它通道的图片/视频模型（codex / antigravity / loomy / runninghub）仍走
>   `/v1/chat/completions`，图片/视频 URL 在 `message.images[]` 或 content 的 markdown 里。
>
> 管理页「🎬 视频生成」「🖼️ 图片生成」页签汇总全网关的媒体模型：卡片选择后直接试用，
> 视频提交后自动轮询任务状态并用 `<video>` 播放，附客户端 cURL 用法。

---

## 免责声明

仅供学习研究使用。请遵守各上游服务的服务条款，使用风险自负。
