# Kiro（AWS CodeWhisperer）

<img src="../assets/logos/kiro.svg" width="56" align="right" alt="Kiro" />

AWS CodeWhisperer（现 Kiro IDE）的订阅额度转发，多账号。

**仓库里唯一一个上游回二进制分帧协议的通道** —— AWS EventStream，不是 SSE。

---

## 快速上手

```bash
buddy login kiro --import    # 导入 Kiro IDE 的 ~/.aws/sso/cache/kiro-auth-token.json（推荐）
buddy login kiro             # 或走 AWS SSO device code
buddy start --kiro
```

### 为什么导入优先

Kiro 的官方登录要过 AWS SSO / IAM Identity Center，device code 流程需要先知道**企业 start URL**（`https://d-xxxxxxxx.awsapps.com/start`）和注册过的 client —— 这些只有 Kiro 客户端自己知道。

所以两条路都实现：能读到本机 client 注册信息就走 device code，读不到只能让用户从 IDE 里登录一次再导入。管理页默认推荐「导入」。

**导入必须先在内存里刷新 + 探活拿到 `userInfo.userId` 再落盘**：同一企业目录下的多个账号共用相同的 `profileArn` 和 `clientIdHash`，先落盘的话，第二个账号会在探活前就把第一个的凭据文件覆盖掉（真实踩坑）。

---

## 特色一：上游是 AWS EventStream 二进制帧

`generateAssistantResponse` 回的是 **vnd.amazon.eventstream** —— 带长度前缀和 CRC 的二进制分帧，**不是** `data: ...` 文本行。直接按 SSE 读会得到一堆乱码。

每帧（大端整数）：

```
[4B 总长][4B headers 长度][4B prelude CRC][headers][payload][4B 消息 CRC]
```

headers 里 `:event-type` 决定 payload 语义（`:message-type: event`）：

| `:event-type` | payload | 用途 |
|---|---|---|
| `assistantResponseEvent` | `{"content": "..."}` | 正文增量 |
| `contextUsageEvent` | `{"contextUsagePercentage": 2.05}` | 上下文占用 |
| `meteringEvent` | `{"unit":"credit","usage":0.0053}` | 真实计费 |
| `toolUseEvent` | 多帧增量 | 工具调用 |
| `error` | 上游错误 | 应在此之前被 HTTP 状态码挡住 |

帧头编码 `[1B 名字长][名字][1B 类型][值]`，字符串型的值前有 2B 长度。非字符串类型本通道用不到，但**必须能正确跳过** —— 否则后面所有 header 都会读歪。

上层给的往往是任意切的 TCP chunk，所以要自己累积缓冲按总长切分：一个逻辑帧可能横跨多个 chunk，也可能一个 chunk 里有多帧。流末尾的半帧用 `final=True` 宽容处理 —— 结构明显不对就丢弃一个字节重新对齐，避免卡住调用方。

两种输出都是**增量**的：拿到一帧就立刻产出，不等整轮结束，首字节体验与上游一致。

---

## 特色二：两个会误导排查方向的硬约束

| 约束 | 违反的后果 | 看起来像 |
|---|---|---|
| `User-Agent` 必须带 `Kiro/<version>` | `403 Your subscription does not support this application` | token 失效 / 订阅不支持 |
| 请求体**不能**带 `editorState` | `400 REQUEST_BODY_INVALID` | 参数写错 |

这两条都极容易误判成账号问题。`profileArn` 反而可带可不带（两种都验过）。

---

## 特色三：工具必须放在每一条 user 消息里

Kiro 的 `tools` 形状与 OpenAI 不同（`tools: [{toolSpecification: {name, description, inputSchema: {json: ...}}}]` —— `inputSchema` 外面套了一层 `json`，是 Bedrock 的 union 标签，直接放 JSON Schema 上去上游不认）。

**调用位置是硬约束**：必须放在**每一条** `userInputMessage.userInputMessageContext` 里（**含 history 的每一条**），不能放 `conversationState.toolConfig` —— 后者回 `TOOL_CONFIG_MISSING`（Bedrock 说「用了 toolUse 却没说有哪些工具」）。

响应侧 `toolUseEvent` 是**多帧增量**：

```
{"name":"get_weather","toolUseId":"tooluse_XXX"}          首帧：name + id
{"input":"","name":"get_weather",...}                    中间帧：input 碎片
{"input":"{\"city\"",...}                                （是 JSON 字符串的碎片，
{"input":": \"北京\"}",...}                                不能逐帧 json.loads）
{"name":"get_weather","stop":true,"toolUseId":"..."}      末帧：stop
```

历史侧还有一个硬约束：tool 结果必须紧随 assistant 之后一个**独立 user 轮次**的 `toolResults`，**不能与其他 user 消息合并** —— 否则最后一条被 pop 成 `currentMessage`、结果丢失，上游报 `TOOL_USE_RESULT_MISMATCH`。

`_fix_tool_pairing` 负责给缺失的结果补占位（用户可能工具跑完就不再说话、也可能点「跳过」），三种形态分别处理：后面没有 user 消息 → 补一条只含 toolResults 的 user；后面有 user 但缺部分 id → 塞进那条；id 全缺 → 同上。**只补紧邻的那一条，不重排历史顺序** —— 那会改变对话语义，风险更大。

---

## 特色四：usage 是推出来的

EventStream **只给两样东西**：`contextUsagePercentage` 与 `credit`。没有 inputTokens / outputTokens / 缓存命中数，响应头里也没有缓存字段（逐项查过，只有 `Cache-Control: no-cache`）。

所以：

- **input**：由 `ctx% × 窗口` 反推。比原来「恒为 0」有用得多 —— 日志的 `↑` 列终于有数字了
- **output**：只能按字符估（4 字符/token）。上游不给任何数据，**UI 上必须能看出来**（token 列带「≈」），否则用户会拿它做精确统计
- **credit**：`meteringEvent` 的真实值，原样透传
- **缓存**：上游不提供，**不填**。填 0 会被误读成「查了但没命中」，留空才是「上游没报」

> 实测确认：credit 随输入长度线性上涨，说明输入确实计费；但缓存命中与否没有任何可观测字段。

---

## 特色五：账号坐标不能拿 profileArn

同一 AWS IAM Identity Center 企业目录下的**所有用户共用同一个 `profileArn`**（如 `.../profile/KGVMAMAMGGDK`）和同一个 `clientIdHash`（它是 `startUrl` 的 SHA1）。优先用它们当坐标，导入第二个企业账号时会算出完全相同的 id，直接把前一个账号覆盖掉。

坐标优先级：`userId` → `email` → `profileArn` → `clientIdHash` → token 哈希。`userId` 和 `email` 才是**单用户级**唯一标识。

---

## 协议映射

| 客户端协议 | 做法 |
|---|---|
| `openai` | chat 请求体直接翻译成 Kiro 的 `conversationState` |
| `anthropic` | routes 层已把 anthropic 转成 chat，本通道照 chat 处理，**响应**再用 Anthropic 事件流输出 |
| `responses` | 不支持，回 501 并给出可操作提示 |

Kiro 没有独立的 system 字段 —— system 内容拼到**当前用户消息**前面（社区实现的通行做法，实测可用）。

> `history` 必须真的发给上游，否则模型完全失忆。踩过的坑：转换函数一开始只返回 `(content, model_id)`，把算好的 `turns` 直接丢掉，于是每次请求都只有最后一条 user 消息 —— 表现是「聊了两句，第三句就忘了前面说过什么」，而换别的通道正常，极易误判成上游问题。

---

## 延伸

- 源码：`src/buddy_proxy/kiro/`
  - `stream.py` —— EventStream 二进制解析 + 两种协议的 SSE 输出
  - `convert.py` —— 消息折叠 / 工具配对修复 / 模型名解析（纯函数，不碰网络）
  - `credentials.py` —— 多账号存储 + OIDC 刷新 + auth 文件导入
  - `login.py` —— 导入 / device code 两条路
