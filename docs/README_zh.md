# buddy-proxy 文档索引

本目录是 [buddy-proxy](../README_zh.md) 的全部延伸文档。主 README 只讲「怎么跑起来」，
**每条通道的特色、踩过的坑、为什么这么写，全在这里**。

> 五篇顶层文档与本索引都是双语：`X.md` 是英文、`X_zh.md` 是中文。中文读者请走
> `_zh`；`architecture.md` 与 28 篇通道详情页只有一份（英文 / 中文）。

---

## 目录

```
docs/
├── README_zh.md        ← 本页（中文导航）；README.md 是英文版
├── architecture.md     ← 整体架构与不变量（仅英文）
├── models_zh.md        ← 模型目录、路由规则、候选 failover、积分口径
├── cli_zh.md           ← buddy / proxy.sh / 命令行参数 / 环境变量 / 状态目录
├── clients_zh.md       ← Codex CLI、Claude Code、OpenCode、Grok、OMP 接入
├── ui_zh.md            ← 管理界面 /ui 的全部功能
├── providers/          ← 28 条通道的详情页（仅中文）
├── benchmarks/         ← 性能 / 配额实测记录
├── investigations/     ← 事故与逆向排查记录
└── assets/logos/       ← 通道 logo（入库存放，不外链）
```

---

## 基础

| 文档 | 内容 |
|---|---|
| [architecture.md](architecture.md) | 三协议入口、provider 抽象接口、路由与 failover、状态目录（仅英文） |
| [models_zh.md](models_zh.md) | 模型目录来源、裸名 / 前缀路由、候选 failover、积分口径 |
| [cli_zh.md](cli_zh.md) | `buddy` / `proxy.sh` / 命令行参数 / 环境变量 / 状态目录 |
| [clients_zh.md](clients_zh.md) | Codex CLI、Claude Code、OpenCode、Grok CLI、Oh My Pi 接入 |
| [ui_zh.md](ui_zh.md) | 管理界面 `/ui`：模型、模型顺序、打卡 & 额度、统计、请求日志、对账 |

所有通道都实现同一套 provider 抽象（`models()` / `ensure_auth()` / `forward()` /
`health()` / `has_model_capacity()` / `accepts_model()` / `checkin_status()` /
`checkin_claim()` / `quota()` / `refresh_models()`），差异只在各自的上游协议与凭据链。

---

## 通道（27）

### 订阅额度 / 免费额度

| 通道 | 一句话特色 | 详情 |
|---|---|---|
| CodeBuddy | 默认通道；**客户端身份做成硬风控**，核心工作量在身份脱敏与错误四档分类 | [codebuddy.md](providers/codebuddy.md) |
| Trae | 一条通道拆三个独立 provider（CN / 海外 / PAT）；解密 IDE 本地登录态 | [trae.md](providers/trae.md) |
| Qoder | COSY 签名**纯 Python 从零复刻**，不加载厂商 wasm | [qoder.md](providers/qoder.md) |
| Kimi | 仓库 failover 结构的模板，`CooldownTracker` 的源头 | [kimi.md](providers/kimi.md) |
| Antigravity | **防封号实践最密集**的通道，一次 OAuth 解锁三族模型 | [antigravity.md](providers/antigravity.md) |
| Gemini CLI | 指纹**逐字节对齐本机真实 CLI**；与 gemini CLI 双向互通 | [gemini.md](providers/gemini.md) |
| Codex | 唯一上游不是 Chat Completions 的通道，自带 Responses 双向投影 | [codex.md](providers/codex.md) |
| GitHub Copilot | 三端点 × 三协议出口矩阵 + 工具 schema 收敛层 | [copilot.md](providers/copilot.md) |
| CodeArts | 上游只有加密 SSE，**传输层加密栈自己实现**（HMAC + ECDH + SM4-GCM） | [codearts.md](providers/codearts.md) |
| Comate | 纯 Python 直连，不跑厂商 Node 插件 / wasm | [comate.md](providers/comate.md) |
| Kiro | 唯一上游回 **AWS EventStream 二进制帧**（不是 SSE）的通道 | [kiro.md](providers/kiro.md) |
| 小浣熊 Raccoon | **防封号工程最重**：并发闸门 / token 预算 / 设备台账三个机制 | [raccoon.md](providers/raccoon.md) |
| 豆包工作CDP (Doubao) | 复用 App 内置 Chromium，**纯 stdlib CDP 零依赖**；不支持 tool use | [doubao.md](providers/doubao.md) |
| 豆包工作 (DoubaoWork) | **纯 HTTP 多模型直连** + Cookie 账号池，不依赖 CDP/浏览器；工具调用走文本约定 | [doubaowork.md](providers/doubaowork.md) |
| 百度搭子 DuMate | 直连桌面 App 的本地 OpenAI 兼容代理，**无需云端 token** | [dumate.md](providers/dumate.md) |
| JoyCode | 复用桌面端自己拉起的本地 sidecar（Responses API） | [joycode.md](providers/joycode.md) |
| 千问办公 QwenPC | 原生双协议零转换；凭证架构经过三次试错 | [qwenpc.md](providers/qwenpc.md) |
| MiMo | OpenAI 直通，登录只能走官方长轮询 | [mimo.md](providers/mimo.md) |
| 书生·端砚 Inkstone | Electron 桌面 Agent，**自研模型调用协议**（非 OpenAI 兼容） | [inkstone.md](providers/inkstone.md) |
| Loomy | Electron 桌面 Agent，内核是 OpenCode，标准 OpenAI 兼容协议 | [loomy.md](providers/loomy.md) |

### 按量计费 / 官方 API

| 通道 | 一句话特色 | 详情 |
|---|---|---|
| DeepSeek | 三协议**全部原生直通零转换**；预付费余额，无积分倍率概念 | [deepseek.md](providers/deepseek.md) |
| MiniMax | 三协议原生直通；Coding Plan 额度**只有百分比**（上游不给绝对分母） | [minimax.md](providers/minimax.md) |
| 火山方舟 Ark | 模型名与 key **一律不进代码**，模型表全来自本地 `ark.json` | [ark.md](providers/ark.md) |
| Google AI Studio | 默认走 **flex 半价档**，被拒自动回退 standard | [aistudio.md](providers/aistudio.md) |
| ZCode | anthropic 零转换；openai 端点**必须带 `/coding` 前缀** | [zcode.md](providers/zcode.md) |
| GLM | 与 ZCode 同源但**凭据链刻意分家**，两条 key 两个套餐 | [glm.md](providers/glm.md) |
| ZCode Start Plan | 风控要求一整套身份字段，**缺一个就 3012** | [zcode-start.md](providers/zcode-start.md) |

### 自建 / 非对话

| 通道 | 一句话特色 | 详情 |
|---|---|---|
| YunToken | 自建聚合网关直通；**基址刻意不硬编码默认值** | [yuntoken.md](providers/yuntoken.md) |
| RunningHub | 唯一**不做对话**的通道：生图 / 生视频 / 跑工作流 | [runninghub.md](providers/runninghub.md) |

---

## 实测与排查记录

| 文档 | 内容 |
|---|---|
| [benchmarks/antigravity-bench.md](benchmarks/antigravity-bench.md) | Antigravity 各模型配额与延迟实测 |
| [investigations/doubao-checkin.md](investigations/doubao-checkin.md) | 豆包签到恒回 `710010702` 的四轮排查（含现场抓包存档） |
| [investigations/traepat-quota-attribution.md](investigations/traepat-quota-attribution.md) | Trae PAT 额度归属问题 |

---

## 维护约定

- **新加通道**：`docs/providers/<id>.md` 一篇 + `docs/assets/logos/<id>.(svg|png)` 一个 logo + 本页表格加一行。
- **logo 一律入库存放，不外链**。外链会失效，GitHub camo 缓存也会让图片看起来"加载中"。
  SVG 去掉根 `width`/`height` 只留 `viewBox`；PNG 统一 `sips -z 64 64`。
- **易变数据（倍率、单价、套餐额度）不写进文档** —— 上游随时会调，写死只会过时。
  `/v1/models` 的 `credits` 字段才是运行时真值。
- 通道页里的每条「特色」都应该能追溯到一次真实事故或一轮实测，否则它就不是特色，
  只是代码的复述。