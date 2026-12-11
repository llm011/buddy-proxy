# Comate（百度文心快码 / Zulu）

<img src="../assets/logos/comate.png" width="56" align="right" alt="Comate" />

百度 Comate（文心快码）的 SaaS 直连。**纯 Python 实现，不依赖 Node、不加载厂商 wasm** —— 网上能跑的第三方实现多半要在运行时跑 Comate 的 Node 插件。

多账号 failover，冷却走仓库共用的 `CooldownTracker`。

---

## 快速上手

```bash
buddy login comate           # 复用本机 Comate / zulu 登录态
buddy start --comate
```

凭据发现顺序固定：**环境变量 `COMATE_LICENSE` → 已保存账号 → 官方 CLI 登录文件 → 运行中的 `zulu serve`**。后两者首次命中后自动迁移进 buddy-proxy 账号库。

License 只出现在三处：内存、0600 凭据文件、官方请求头/请求体。账号清单、日志、健康状态一律只用 **SHA-256 前缀**。

---

## 特色一：上游是「会话 + 任务 + 执行」三段式，不是 chat/completions

Comate 没有 OpenAI 形状的端点。一次请求要串三步：

```
POST /api/aidevops/autocomate/rest/autowork/v2/conversation  → conversationId
POST .../autowork/v2/task        {conversationId, agentId:"1", agentVersion:12}  → taskId
POST .../autowork/v2/execute     {taskId, conversationId, query, modelKey, ...}  → SSE
```

出站必须装成官方 IDE 的样子：`ide=zulucli` / `ideVersion=1.8.1` / `pluginVersion=4.13.5`，外加 `uploadBaseInfo` / `sysInfo` / `agentInfo` / `extendUserQueryInfo` 一整套字段。响应 `content-type` 不是 `text/event-stream` 就直接判失败（拒绝把 JSON 当流解析）。

SSE 帧按**空行组帧**，兼容 `data:` 多行与任意网络断帧；结束或异常时**始终关流**。

---

## 特色二：无状态 API 上的多轮，靠本地 hash 链续接

上游 `execute` 只吃「这一轮说什么」，不认 OpenAI 的 `messages` 数组。多轮必须自己还原成**增量**，而增量必须和上游的记忆对得上 —— 对不上就答非所问。

做法是给会话做一条 **hash 链**：

```
scope = sha( "|".join( sha(license), sha(norm(system)), sha(canonical_tools), sha(model) ) )
每条消息：h[i] = sha( h[i-1] + canon(message) )
```

- `canon_message` 按角色规范化 —— assistant 串成 `id:name` 的调用链，tool 带 `tool_call_id`
- `SessionStore` 缓存 `(scope → chain)`，TTL 1800s / 最多 200 条，**take-on-use**（取走即 pop）
- `find_continuation` 从后往前找「前一条是 assistant 且其 hash 在 store 里」的位点，delta 只允许 user / tool / function

**take-on-use 是防重复计费的关键**：上游已经收到的增量，重试同一个请求时不能再发一遍。

`build_delta` 把工具结果分两路回传：

| 客户端给的 | 回给上游的形态 |
|---|---|
| 原生工具结果（命中 `pending_native`） | `toolUseResults: [{id, name, success, params, message}]` |
| 其它 | `<tool_result id name>` XML 行 |
| 纯 tool result、没有 user | 追加一行 `Continue: use the tool results above to proceed with the task.` |

---

## 特色三：工具调用走 XML 桥，且绝不泄漏半截标签

上游支持「原生 IDE 工具」，但那些工具本机没有。方案是声明一套**客户端专用 XML 工具**：

```xml
<tool_call_call id=".." name=".."><arguments>...</arguments></tool_call_call>
```

`XmlToolCallSplitter` 先扣住本桥的 XML，再交给 Trae 的通用切分器，**只在完整闭合后才解析**。流断在未闭合块中时**整块丢弃** —— 客户端永远拿不到半截标签（那会被当成普通文本输出，客户端以为模型在胡说）。

系统提示首轮注入一句 `Use only the XML client tools declared at the start; IDE tools are unavailable.`

---

## 特色四：上游硬要调它自己的 IDE 工具时，绝不在本机执行

模型有时会去调原生 IDE 工具（`read_file` 之类）。策略是**一个都不执行**，但也不能直接拒绝 —— 那样服务端任务会卡住。

`map_native_call` 做两分：

| 情况 | 处理 |
|---|---|
| 能映射到客户端声明的工具 | 当成普通 tool_call 转出去（带 `native` 溯源） |
| 映射不上 | 回一个 `success:false` 的内部结果：「这个工具在这是不可用的，请只用已声明的 XML 工具或直接用文字回答」 |

最多 3 轮。若客户端自己也在等工具结果，内部结果**随那一轮 carry**，不抢跑；连续 3 轮都这样，就补一句 `[Comate stopped after repeated unavailable native tool calls.]` 收场，而不是无限循环。

---

## 特色五：推理参数「不按名称猜」

`resolve_thinking` 只发上游 `effortConfig.levels` **明确支持**的字段：

| 上游 config | 行为 |
|---|---|
| `requestType == "COMATE_DEFAULT_MODE"` 或 `supportThinking != True` | 一律返回 `{}` |
| 支持 | 按 `_ORDER = ("low","medium","high","max")` **就近降档** |
| `auto` / `default` | 不指定 |
| `xhigh` | `max` |
| `minimal` | `low` + 关思考 |
| `none` | `thinkingEnabled: false` |

按模型名猜「这个应该支持 thinking」是错的 —— 上游 config 才是唯一判据。

---

## 特色六：额度有两个来源，而且**不能混到一个账号头上**

| 面 | 鉴权 | 拿到什么 |
|---|---|---|
| `GET /api/user/agent/balance` | **百度网页登录态 cookie** | 四池真实余额（席位 / 加油包 / 赠送 / 独立包） |
| `GET /api/user/agent/usage` | 同上 | 逐笔流水，`usedCount` 是**这一笔真实扣掉的积分** |
| `GET /api/openapi/v3/agent/daily_cost` | CLI License 头 | 只有「今日消耗」，SaaS 账号多数回 `data:null` |

两个端点是 2026-12-03 从官网 bundle `_next/static/chunks/879-*.js` 里挖出来的。

### 为什么 License 调不动它们

把 provider 那套 `login-name` / `Uuap-login-name` 头套上去，两个都回：

```json
{"status":"UNAUTHORIZED","message":"没有授权!","data":null}
```

而**同一次请求**里 `/api/openapi/v3/agent/daily_cost` 仍是 200 —— 这两条走的是网页登录态，官方 CLI 从来没调过它们。

### 没有 cookie 就显示「不可查询」，绝不编一个 0

把「查不到」画成「已用完」是这个通道被投诉过的原始 bug。

### 余额不贴到任何 License 上

一份网页 cookie 只对应**它自己登录的那个百度账号**，而两边鉴权体系不同、账号标识也不通用，没有可靠办法绑到某个 License。所以余额走**通道级条目（`account_id` 为空）**，并在 message 里写明「余额来自 comate.baidu.com 网页登录账号」。

贴到 `candidates[0]` 会把 A 的钱记到 B 头上，还会短路掉其余账号的 daily_cost，让多账号额度整体消失。

---

## 特色七：流水必须按 +08:00 解析，翻页到上限就返回「查不到」

| 坑 | 表现 | 处理 |
|---|---|---|
| 时间戳按本地时区解析 | 整体偏移几小时，日志认领全部落空 → 表现成「有 Cookie 但积分列恒为 —」，**不报错极难查** | `_parse_ts` 固定按 **+08:00**（上游回北京时间业务时间）；缓存键也按 +08:00 切日 |
| 日期粒度 | 一批流水全挤在当天 0 点 | 日期粒度返回 `None` |
| 翻页到 `max_pages` 上限 | 半份数据会被当成「这些请求确实没花钱」 | 返回 `None`，不返回半份 |

---

## 特色八：首事件闸门 + 闸门内自动重建会话

流式转发先扣住第一个**非 usage** 事件再定性：

- 首真实输出之前遇到 auth / quota 错误 → **安全换下一账号**
- 已经产出 text / tool_call → **绝不重放**（防重复输出 + 防重复计费）
- `usage` 事件只是元数据，扣住不算「已输出」，所以缓冲后原样补发

旧服务端任务过期时，闸门内会自动**重建 conversation/task** 再试 —— 否则换号会卡死在同一个过期任务上。

---

## 协议

三协议齐活：OpenAI 原生流式 / 非流式；Anthropic 走 `sse_to_anthropic_stream` / `chat_completion_to_anthropic_message`；Responses 走 `ResponsesStreamConverter`，**出口以原始请求的 `stream` 为准**（公共层先转成 `stream:true` chat，回给客户端时要还原）。

---

## 延伸

- 源码：`src/buddy_proxy/comate/`
  - `client.py` —— SaaS HTTP/SSE 客户端（三段式建会话）
  - `sessions.py` —— hash 链多轮续接（`SessionStore` / `find_continuation` / `build_delta`）
  - `translate.py` —— XML 工具桥（`XmlToolCallSplitter`）与原生事件映射
  - `models.py` —— 动态目录 + 推理参数收敛
  - `billing.py` —— 网页登录态的余额与逐笔流水（注释里是完整实测记录）
  - `credentials.py` —— License 发现与安全保存
  - `failover.py` —— 冷却（共用 `CooldownTracker`）
