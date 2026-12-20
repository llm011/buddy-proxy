# Google AI Studio（Gemini API key）

<img src="../assets/logos/aistudio.svg" width="56" align="right" alt="AI Studio" />

Google AI Studio 的**按次计费**通道（Gemini API key）。上游是 Gemini 官方生成接口：

- 非流式 `POST /v1beta/models/{model}:generateContent`
- 流式 `POST /v1beta/models/{model}:streamGenerateContent?alt=sse`
- 认证头 **`x-goog-api-key`**（不是 Bearer）

协议转换**一行没写** —— 直接复用 [gemini-cli](gemini.md) 的 `gemini.convert`。

---

## 快速上手

```bash
echo 'AIza...' > ~/.buddy-proxy/aistudio_key   # 0600；或设 GEMINI_API_KEY
buddy start --aistudio
```

> `GEMINI_API_KEY` 这个名字和 gemini CLI 通道的环境变量重名 —— 但那条通道用的是 OAuth 凭证文件，不读这个变量，互不干扰。

---

## 特色一：默认走 **flex 半价档**，被拒自动回退

官方有两档服务级别：`standard`（默认，最优先最贵）与 `flex`（约 5 折，高峰排队）。**本通道默认 flex** —— 这是用户自掏腰包按次计费的通道，半价的意义远大于「高峰期多等几秒」。

### flex 会被直接拒绝，不是排队

2026-12-06 实测：`gemini-4-hydrogen` 带 `service_tier: "flex"` 直接回

```
503 UNAVAILABLE / This model is currently experiencing high demand
```

同一时刻带 `standard` 是 200。**flex 是「余量池」档：模型标准池吃紧时上游不排队，而是直接拒绝。**

这个 503 还会被 `forward_chat` 记进冷却、把整条候选链打穿 —— 客户端看到的是「候选上游全部不可用」，完全指不到真因。所以必须自己兜：

| 情况 | 处理 |
|---|---|
| **客户端/环境没显式点名档位**（默认 flex 是我们选的省钱姿势） | 回退 `standard` 重发一次 |
| **显式写了 `flex`** | 原样报 503 —— 用户接受排队/等待，不偷偷按全价扣钱 |

只认 **503 + 文案含 `high demand` / `UNAVAILABLE`**。429（配额/限流）与 504 不回退 —— 换成 standard 也一样失败，白花一次请求。

### 退避阶梯：3 → 6 → 10 → 20 → 30 → 60 秒

flex 连续被拒后进入退避窗口，**窗口内直接按 standard 发**，省掉一次注定 503 的往返。

- 递增而非定长：偶发一次就 3s 后回来试半价；真的持续排不上时逐步拉长
- 任意一次 flex 成功即**复位到第一档**
- `AISTUDIO_FLEX_COOLDOWN_SCALE` 可整体缩放（设 0 = 关闭退避记忆）

### 两种写法都认

`service_tier` 和 `serviceTier` 都读 —— 不同 SDK 用的是不同名字，只认一种会让「用户明明写了却还是全价」变成查不出来的静默失败。值不在白名单里就**不发**，把拼错的档位甩给上游只会换来一次 400。

---

## 特色二：第二条降本机制是隐式缓存，不归我们管

官方降本有两条**互不干扰**的机制：

| 机制 | 谁触发 | 折扣 | 代价 |
|---|---|---|---|
| Service Tier（flex） | **主动声明** | 约 5 折，输入输出都打 | 高峰排队 |
| 隐式上下文缓存 | 上游自动判断 | 缓存输入部分约 0.5 折 | **对输出不打折**，不排队 |

两者会**叠加**：flex 请求命中缓存时，缓存输入是在 flex 价上再打折。

第二条不需要发任何参数 —— 客户端只要「前缀（system + 历史）稳定」就能吃到。我们这边唯一要做的就是**别把前缀打散**。

---

## 特色三：`AISTUDIO_DEFAULT_REASONING=none` 是便宜的开关

转换层对没写 `reasoning_effort` 的请求默认给 low 档 thinking，而 **thinking 的 token 按输出计费**。

设 `AISTUDIO_DEFAULT_REASONING=none` 就是「不思考，直接答」—— 标题生成、分类、简单问答这类任务便宜很多。

**默认不设**：thinking 对代码任务是真的有用，为省几分钱把推理关掉、结果变差，不划算。只有用户显式设了才生效。

---

## 特色四：模型名**必须带 `aistudio/` 前缀**，且别名要清空

裸名 `gemini-4-hydrogen` 同时被 antigravity / copilot 声明（antigravity 走**免费额度**）。本通道去抢裸名 = **计费通道静默改道**。

所以 `accepts_model` 显式覆盖基类，**只认带前缀的名字**。

### 光覆盖 `accepts_model` 不够，别名也必须清空

`BaseProvider.models()` 默认会塞一条裸名别名 `aliases: [m["id"]]`，而 `_resolve_auto` 的精确轮除了比 id，**也会比 `model in m["aliases"]`**。

于是裸名会在「别的通道没启用」时被这里认走 —— UI 上点 `aistudio/gemini-4-hydrogen` 测试，请求却打到裸名路径、被上游判成 `high demand` 503。**别名一登记，前缀就形同虚设。**

2026-12-06 那次 503 就是这个原因。现在 `models()` 显式给 `aliases: []`。

---

## 特色五：花费是本地累计的估算，不是账单

AI Studio **没有公开的余额查询接口**（试过 `countTokens` 之外没有可查项）。

`quota()` 不返回 `None` —— `None` 在 /ui 是「这个通道没有额度概念」，卡片会整个消失，用户就完全看不到花了多少钱。而按次计费的通道，用户最关心的恰恰是「花了多少」。**没有累计记录时也返回一条可展示条目**（`remaining: 0`，文案「暂无记录」），卡片不消失。

所以给一条**明确标注是估算**的条目（`unit: "currency"`，与 DeepSeek 钱包条目同口径）：

```
本机累计花费（估算）  $x.xxxx
AI Studio 无余额接口；重启归零，不含其它客户端直连花费
```

- `remaining` 是**数字**（美元金额），不是 `$0.0000` 这种字符串 —— 前端 `benefits_quota.js` 的 currency 分支要求 `Number.isFinite(Number(rem))`，字符串会被当说明条而不是金额。
- **不给 total** —— 没有分母，也不假装知道余额；也因此不会触发 `_quota_low` 的「余额告急」横幅。真实账单去 AI Studio 控制台看。

单价表在 `core/credit_estimate.py` 的 `AISTUDIO_RATES`（取自官方 pricing 页 2026-12-21 的 Paid Tier Standard 价：`gemini-4-hydrogen` $1.50/$7.50、`gemini-4-carbon` $4.00/$20.00、`gemini-4-neon` $3.00/$15.00、`gemini-3-flash-preview` $0.50/$3.00 等），未收录的具体型号按族前缀兜底（`AISTUDIO_RATE_FAMILIES`）。有单价后 `usage.cost_usd` 才会被写上。

### 花费由 provider 算，不交给 observability 层

`estimate_credit` 在 observability 层拿不到请求体，不知道这次走的是 flex 还是 standard，**半价就漏掉了**。provider 是唯一知道 `service_tier` 的地方。

同时把 `usage.service_tier` 写回响应 —— 面板据此显示「flex 半价」，用户能直接确认自己省了钱，而不是只能从账单反推。**回退发生过时照实写 standard**，别让面板显示 flex。

### 流式也必须记账

流式是 Agent 客户端的主路径，只在非流式记账的话，面板上这条通道的花费长期是 0，用户会以为「没花钱」。`_cost_tracking_stream` 包住 chunk 流，在**最后一帧**改 usage 并累加。

**只改数据帧、不改控制流**：解析失败/没有 usage 就原样透传，绝不因为记账把一条已经成功的流变成错误流。

---

## 特色六：本机直连 Google 必超时，代理策略是 `auto`

客户端 `trust_env=True` 读环境变量，另支持 `AISTUDIO_PROXY` 显式覆盖。优先级：

```
AISTUDIO_PROXY > settings.json 的 provider_proxy.aistudio > 默认 auto
```

**默认 `auto` 是刻意的**：加速器会换端口（7897 → 7890），也可能跑 TUN 模式（根本没有本地端口）。写死一个地址必然在某个形态下失效。`auto` 探测不到端口时退化为直连，TUN 模式正好走隧道。

### `AISTUDIO_PROXY=direct` 是明确要求，不能被当成「没配」

`direct` / `none` / `off` / `0` 都会被归一成空串 —— 但在**环境变量**里它是用户明确要求「直连」，不能回落到 `auto`。`proxy_unavailable` 的文案就让人设 `AISTUDIO_PROXY=direct` 走 TUN 隧道，照做却被静默忽略，等于把人指进同一个坑。

### 代理不可用是「机器级故障」，不进冷却

建连失败时抛 `type: proxy_unavailable`，换档层看到它会**跳过冷却标记** —— 不会 3 次连接被拒就升到 1 小时。同时丢掉缓存客户端，下次请求重新探测，**用户连上加速器后无需重启进程**。

只认**建连类**失败：连上之后才出的读/写错误（流中途断开）归上游，不能冒充「代理不可用」。

---

## 特色七：responses 协议在**发请求之前**就拒

Gemini 上游没有 Responses 形状。折叠成 chat 再包回去需要额外实测（thought / functionCall 的事件语义），没做完之前明确 **501**，让客户端改走 openai 或 anthropic 入口，而不是返回一个语义不对的半成品。

判断放在 `forward()` 最前面而不是分支里：**这条通道按次计费**，等打完上游再 501 等于每次白花一笔。放最前面是为了以后改分支时不会把「白花的钱」带回来。

---

## 特色八：其它实现细节

**上游错误透传**：状态码原样，错误体尽量按 JSON 回，客户端能看到真实原因。日志只落**截断 + sha256**（AGENTS.md 要求），不打印整段 body。

**先读完再关**：流式响应 `>= 400` 时先 `await resp.aread()` 再 `aclose()` —— 后者会丢掉未读 body，错误体只剩空壳。

**key 指纹**：日志里只用 sha256 前 8 位区分账号，**绝不落原文**。

**目录刷新**：`refresh_models()` 收 `gemini-4-*` 与 `gemini-3-*` 且 `supportedGenerationMethods` 含 `generateContent` 的条目（`DEFAULT_MODELS` 里用户指定的三个 Gemini 4 排最前，其余按上游顺序）；失败抛 `RuntimeError` 并**保留旧表**，不会把目录清空（deepseek 同款约定）。返回值是 `list[dict]`（`models()` 同形状、带 `aistudio/` 前缀），不是模型 id 字符串 —— `/ui/api/models/refresh` 的 `after` 集合按 `m["id"]` 读，返回字符串列表会 500。

**超时**：`_TIMEOUT = Timeout(connect=20, read=600, write=60, pool=15)` —— 流式首 token 前 thinking 模型会有一段静默。

---

## 与 gemini-cli 的差别只有三处

| 项 | aistudio | gemini-cli |
|---|---|---|
| 基址 | `generativelanguage.googleapis.com` | `cloudcode-pa.googleapis.com` |
| 认证 | `x-goog-api-key`（API key） | OAuth Bearer |
| 目录 | `gemini-4-*` / `gemini-3-*` | `models.json` |

协议转换一行没改。`convert` 里 `chat_to_gemini_request` 返回值外面那层 `{model, project, user_prompt_id, request}` 是 v1internal 专用的包装，AI Studio 只要里面的 `request`；`session_id` 是 v1internal 的会话标识，**必须剥掉** —— 不剥上游可能 400「Unknown name session_id」，也可能静默忽略（后者是隐蔽的无效字段）。

---

## 延伸

- 源码：`src/buddy_proxy/aistudio/provider.py`（转发）、`src/buddy_proxy/aistudio_proxy/__init__.py`（注册壳）
- 相关：[gemini.md](gemini.md) —— 共用同一套协议转换
