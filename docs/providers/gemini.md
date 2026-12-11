# Gemini CLI（Code Assist 免费额度）

<img src="../assets/logos/gemini.svg" width="56" align="right" alt="Gemini CLI" />

把 Gemini CLI 的 **OAuth 免费额度**（Code Assist individuals）代理成 OpenAI / Anthropic 兼容接口。

上游是 Gemini 原生协议（`cloudcode-pa` 的 v1internal 包装），不是 OpenAI/Anthropic 形态，所以请求和响应都要**双向转换** —— 与 mimo / zcode 的「直通」模式不同。

> ⚠ **数据隐私**：free tier 的 prompt 会被 Google 人工审查用于训练（`loadCodeAssist` 响应的 `privacyNotice` 明说）。敏感内容别走这条通道。

---

## 快速上手

```bash
buddy login gemini          # Google OAuth 登录（浏览器授权）
buddy start --gemini
```

凭证文件 `~/.buddy-proxy/gemini_oauth.json`（0600）：access_token 过期自动刷新；refresh_token 长期有效（Google 安装型应用不轮换）。**删掉该文件 = 退出登录。**

---

## 特色一：指纹逐字节对齐**本机真实 CLI**，不是抄第三方

封号风险的根源是「服务端看到一群自称 Gemini CLI 的流量，指纹却各不相同」。

本实现**以本机真实 gemini CLI 0.33.1 源码为准**逐项比对 —— 而不是照抄 `cpa-plugin-gemini-cli`（它的指纹是旧版猜测拼的）：

| 项 | 插件 | 本实现（对齐真 CLI 0.33.1） |
|---|---|---|
| UA | `GeminiCLI/0.34.0/<model> (darwin; arm64; terminal)` | `GeminiCLI/0.33.1/<model> (darwin; arm64) google-api-nodejs-client/9.15.1` |
| `x-goog-api-client` | `google-genai-sdk/1.41.0 gl-node/v22.19.0`（**API-key 路径的头，OAuth 路径矛盾**） | `gl-node/22.19.0` |
| `Accept` | 显式发 `application/json` / `text/event-stream` | 非流式**不带**（真 CLI 经 gaxios/undici 不设）；流式才带 `text/event-stream`（SSE 解析需要） |
| `safetySettings` | **注入 5 条 OFF**（真 CLI 全源码搜不到 `HARM_CATEGORY`） | 不发 |
| `session_id` | 不发 | 发（真 CLI 每会话 UUID） |
| `user_prompt_id` | 不发 | 发（13 位随机 hex，真 CLI `gemini.js:523`） |
| onboarding | 盲发不带 project 的 `onboardUser` 试探 | 真 CLI 逻辑：`currentTier` 判断 → free tier 才用托管项目 onboarding |

**多出来的字段和缺失的字段一样危险** —— `safetySettings` 是凭空加的，`; terminal` 是凭空加的，`google-genai-sdk/` 出现在 OAuth 请求里本身就是矛盾指纹。

### UA 尾巴是 auth 库追加的

真 CLI 的 UA 由两段拼成：`GeminiCLI/<ver>/<model> (<plat>; <arch>)`，随后 google-auth-library 的 transporter（`transporters.js` 41-46 行）发现 UA 里没有 `google-api-nodejs-client/` 就**追加** ` google-api-nodejs-client/<版本>`。

`platform.machine()` 的 `amd64` / `x86_64` 会归一成 `x64`，Windows 归一成 `win32` —— 与 Node 的 `process.arch` / `process.platform` 对齐。

### CLI 升级后必须重新对齐

**每次本机 gemini CLI 升级后**（`brew upgrade gemini-cli` 或 npm），跑一遍对齐检查（完整命令见 `src/buddy_proxy/gemini/README.md`）：

1. `gemini --version`
2. 从 `gemini-cli-core/dist/src/core/contentGenerator.js` 提 UA 模板、从 `google-auth-library/build/src/transporters.js` 提 api-client 头
3. 对比 `fingerprint.py` 的三个常量 `GEMINI_CLI_VERSION` / `AUTH_LIBRARY_UA_SUFFIX` / `GOOG_API_CLIENT`，不一致就改

**验证**：`python -m buddy_proxy.gemini.provider` 能出 `pong` 就说明指纹仍被接受。

> `GOOG_API_CLIENT = "gl-node/22.19.0"` 是写死的 —— Python 进程跑不出 node 版本。真实性靠整体一致性，单个版本号差异服务端无法甄别（用户 node 版本本就多样）。

---

## 特色二：`thoughtSignature` 靠 tool call id 回环，绕开协议丢字段

**背景**：Gemini 3 系对 `functionCall` part **强制校验** `thoughtSignature` —— 上游返回的签名必须在后续轮次原样带回，缺了直接 400：

```
Function call is missing a thought_signature in functionCall parts...
```

**问题**：签名只有 OpenAI 协议的 `tool_calls[i].gemini_thought_signature` 扩展字段能藏，而 **Anthropic 协议**（Claude Code 等客户端）转换 `tool_use` 块时只保留 `id`/`name`/`input` —— 未知字段被丢，签名根本到不了回程。

**方案**：两条协议都**忠实回传 tool id**（Anthropic 的 `tool_use.id` ↔ `tool_result.tool_use_id` ↔ OpenAI `tool_calls[].id`），所以把 **id 当回环通道**：

- 响应方向：自造唯一 id 时把签名/函数名记进进程内 LRU
- 请求方向：凭 id 取回

2026-10-03 真机实证：**上游不校验 id 是否等于它当时发的值**（自造 id 配对也 200），因此自造 id 安全 —— 反而避免了上游 `call_850216` 式短计数器 id 跨响应撞车串缓存。

### 各模型族的要求矩阵（同批实证）

| 模型族 | fc/fr id | thoughtSignature | 哨兵兼容 |
|---|---|---|---|
| gemini-3 系 | 带上要成对 | **必带**（缺 → 400） | ✓ 200 |
| claude 系 | 必须成对 | 不需要（上游也不回） | ✓ 200 |
| gpt-oss | 必须成对 | 不需要 | ✓ 200 |

### 兜底哨兵与两个反直觉点

签名缺失时（缓存未命中 / id 被客户端改写 / 命中但为空）gemini 系注哨兵值 `skip_thought_signature_validator`（实测 200，代价是跳过校验，可能轻微降质）。

> **「缓存命中空签名」也要注哨兵** —— 实测 `fc` 无签名 + gemini-3 → 400，和未命中一样致命。claude 开局、用户切到 gemini 的对话正是这个形态。

> **缓存刻意不做跨进程持久化** —— 签名是上游加密的思维态，落盘既不安全也没必要。

### 签名不绑定模型、不绑定账号

2026-10-03 review 自查：

- 3.1-pro 的签名在 3.6-flash 上 **200**
- 账号 A 的签名在账号 B 上 **200** —— **failover 期间安全**
- 但**垃圾签名**（非哨兵、非有效密文）会 400 `Corrupted thought signature` —— 所以 explicit 透传有风险，缓存还原的都是上游真签名

antigravity 的 2.5 系同样返回签名（140 字节）且容忍哨兵 —— 这也是 `needs_signature` 匹配**全部 gemini 系**（而非仅 gemini-3）的实证依据。

### 缓存条目也存函数名

Anthropic 的 `tool_result` 不带函数名，过去 `functionResponse` 的 `name` 只能拿 `tool_call_id` 顶替（sanitize 后是个错名字），现在可以还原真名。

---

## 特色三：与本机 gemini CLI **双向互通**

两边用的是**同一个 OAuth client**（gemini CLI 硬编码的那对）、同一组 scopes，凭证天然互认。

**登录后回写**（`buddy login gemini` 成功或 onboarding 续跑成功后），按 CLI 格式写三个文件：

| 文件 | 内容 |
|---|---|
| `~/.gemini/oauth_creds.json` | **合并写**，保留 CLI 已有的 `id_token` 等字段，0600 |
| `~/.gemini/settings.json` | `security.auth.selectedType = "oauth-personal"` —— CLI **非交互启动的硬要求**，否则直接报 "Please set an Auth method"；读改写保留用户已有配置（如 hooks） |
| `~/.gemini/google_accounts.json` | active 邮箱，照抄 CLI `cacheGoogleAccount` 的合并语义 |

写完本机 `gemini` 命令直接就有登录态，不用再跑 `gemini` 自己的登录。

**登录时优先复用**：`buddy login gemini` 进入时先读 `~/.gemini/oauth_creds.json`，有可用登录态（有 refresh_token，或 access token 未过期）就问「直接使用它吗？（跳过浏览器授权）」，**回车默认 yes**。采用时会自动刷新过期 token、补跑 onboarding、落盘我们的凭据文件并回写 CLI。

### 两个边界

- CLI 若开了 `GEMINI_FORCE_ENCRYPTED_FILE_STORAGE=true`（keychain 加密存储），我们没有解密能力，读不到也写不进，**互通自动跳过**
- CLI 运行中会自己刷新 token 并回写。两边各自刷新都正常（Google 安装型应用不轮换 refresh_token），但**如果 Google 真的下发了新 refresh_token，先刷新的一边会让另一边的旧 token 失效** —— 真遇到重新登录一边即可

测试用 `GEMINI_CLI_HOME` 把 CLI 目录指到临时位置，不碰真实配置。

---

## 特色四：onboarding 逐项对齐真 CLI

`loadCodeAssist` → （必要时）`onboardUser` → 项目 ID：

1. `loadCodeAssist`，metadata 固定 `IDE_UNSPECIFIED / PLATFORM_UNSPECIFIED / GEMINI`
2. 响应有 `currentTier` → 已开通，项目取 `cloudaicompanionProject`
3. 没有 `currentTier` → 走 onboarding，tier 取 `allowedTiers` 里 `isDefault` 的那个（都没有则 `legacy-tier`）
   - **free-tier 特殊**：用托管项目，`onboardUser` 请求里**不能带** `cloudaicompanionProject`（带了报 Precondition Failed —— 真 CLI `setup.js` 113-120 行注释明说）
   - 其它 tier 带上
4. `onboardUser` 是 LRO：`done=false` 且有 `name` 时轮询 `GET /v1internal/{name}`（**真 CLI 每 5 秒一次**），直到 done，从 `response.cloudaicompanionProject.id` 拿项目

> 插件把「无 currentTier」一律先盲发一次不带项目的 `onboardUser` 来「发现项目」—— 这在非 free tier 是**多余请求**，多一次无意义调用本身也是指纹差异。

---

## 特色五：401 自动刷新重试一次

access_token 失效（比如文件被手工改过）时，刷新后**重发一次**。只重试一次 —— 刷新还失败就报 401，不无限循环。

刷新是同步 `urllib`，所以丢 `asyncio.to_thread` 避免卡事件循环。

---

## 特色六：模型表放 JSON，改模型不动代码

`models.json`（随包分发）字段：`id` / `description` / `context` / `max_output` / `verified`。

**加删模型改文件，不改代码**。`verified: true` 表示你亲手跑通过，拿不准先 `verified: false`。下线的模型挪进 `_comment` 记一笔（**别直接删，留排查痕迹**）。

验证一个模型名最真实的办法是用 CLI：`gemini -m <模型> -p "hi"` —— **CLI 能用 = 通道能用**。

### free tier 配额只展示，不限流

社区实测：2.5-pro 约 100 请求/天、flash 系约 250 请求/天（官方未固化文档）。超了上游直接 429，代理**原样透传**，不做本地限流。

`quota()` 给管理页一条静态说明（量纲：条数），**不画假进度条** —— `retrieveUserQuota` 只对标准/企业 tier 有意义，free tier 服务端不回查接口。

---

## 协议

| 协议 | 链路 |
|---|---|
| openai / responses | `chat_to_gemini_request` → 非流式 `gemini_response_to_chat`；流式把上游 SSE 的每个 `response` 转成 OpenAI chunk（含 tool_calls 增量、reasoning、usage） |
| anthropic | 路由层传入的 body 已是 chat 格式，复用 openai 链路出 chunk，再经 `AnthropicStreamConverter` 包成事件流（与 mimo 同款）；非流式走 `chat_completion_to_anthropic_message` |

流式转换处理 `functionCall`（跨 chunk 聚合后仍按增量协议发）、`inlineData`（生图模型返回的图片）、`thought`（→ `reasoning_content`）；`finishReason` 映射 `STOP`→`stop` / `MAX_TOKENS`→`length` / `SAFETY`·`RECITATION`→`content_filter`，有 tool_call 时 `stop` 改 `tool_calls`。

**半截流不如补一个错误再收尾** —— 流中途异常时补一个 `finish="stop"` + `[DONE]` 再结束，而不是让客户端挂在那儿。

---

## 封号风险与已知边界

| 风险 | 说明 |
|---|---|
| 指纹错配 | 本实现已规避（见上文逐项对比） |
| 高频 / 并发轰炸 | **代理这边没有做限流** —— 自己控制 |
| preview 模型未开通道硬调 | 403 反复重试会引人注意。Gemini 3 系 preview 刚出时免费层可能要先开 EXPERIMENTAL release channel；登录时上游通常已自动开通，若 404/403 再移植 |
| 数据隐私 | free tier 的 prompt 会被人工审查用于训练 |
| token 落盘 | 只落本机 `~/.buddy-proxy/`（0700 目录 + 0600 文件），别进备份/仓库 |

---

## 延伸

- 源码：`src/buddy_proxy/gemini/`
  - `fingerprint.py` —— UA / `x-goog-api-client` / 请求头指纹（注释里是逐项对比）
  - `thought_signature.py` —— 签名 id 回环 LRU（注释里是三族实证矩阵）
  - `credentials.py` —— OAuth 凭证存取与刷新
  - `setup.py` —— `loadCodeAssist` / `onboardUser` onboarding
  - `login.py` —— PKCE + 本地回调（含 CLI 登录态采用）
  - `cli_bridge.py` —— 与本机 gemini CLI 双向互通
  - `convert.py` —— OpenAI chat ↔ Gemini v1internal 双向转换
  - `models.json` —— 模型表（**加删模型改这里**）
  - `README.md` —— 包内维护手册（指纹对齐命令、模型更新流程）
- 相关：[aistudio.md](aistudio.md) —— 同构协议、共用 `convert.py`，差别只有基址/认证/目录
