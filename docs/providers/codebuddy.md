# CodeBuddy

<img src="../assets/logos/codebuddy.svg" width="56" align="right" alt="CodeBuddy" />

腾讯 CodeBuddy 的订阅额度转发通道，也是本项目的默认通道（`--default-provider codebuddy`）。

CodeBuddy 的特殊之处在于它是**唯一一个把客户端身份做成硬风控**的上游：system prompt 里带 Claude Code / Codex / dsh 的指纹会直接被整条通道拒绝。所以这条通道的核心工作量不在协议转换，而在**身份脱敏**和**错误分类**。

---

## 快速上手

```bash
buddy start                 # 默认通道，无需额外开关
```

凭据来自环境变量、本地 secrets 或 `~/.buddy-proxy/` 下的账号文件；多账号在管理页导入。

---

## 特色一：Harness 身份脱敏

CodeBuddy 会对 system prompt 做**签名校验**，命中即回：

```
11128 Illegal API invocation from an unapproved channel
```

这是**整条通道级**的拒绝 —— 换账号没用、换模型没用、换参数没用。

`--desensitize` 的两层处理：

1. **零宽空格**插入合规词，避免后端关键词审核误伤 —— 但这一招**过不了 11128**，通道校验看的是整段模板形状，不是关键词。
2. **整段替换**：当 system prompt 携带 CodeBuddy 在线上硬拒的客户端指纹（Claude Code、Codex、**DeepSeek Harness / dsh**）时，整个 prompt 被替换成一段简短的行为契约摘要。这是唯一有效的路径。

### 扫描面在扩大

2026-11-08 实测：上游把签名扫描面从「第一条 system 的首段」扩大到了「**所有 system / assistant 消息的每个 text 块首段**」。旧实现完全漏扫 → 11128 一路漏到底层兜底 → 通道被判死、冷却 5→60 分钟。

修好扫描面后（`_neutralize_leading_system`），正常请求不该再落到 11128 上。兜底仍保留，因为未识别的新客户端签名还会从这里透出来。

### 2026-12-13：指纹不止 persona，还有计费标记行

Claude Code 2.1.278 往 system 首块里多塞了一行：

```
x-anthropic-billing-header: cc_version=2.1.278.4ea; cc_entrypoint=cli;
```

**这一行自己就是 11128 的触发点** —— persona 已经掩码、只剩它，照样被拒。而这条标记此前**完全没有处理**（`grep -rni billing.header src` 零命中），于是 Claude Code 2.1.278 的**每一条**请求都被判成「非授权渠道」：一条 64 字节的 `/model` 切换 warmup 探针（`max_tokens: 1` + `"Hi"`）就够把整条通道打进 5 分钟冷却（300s 内 3 次升到 1 小时），期间 `_target_blocked` 跳过所有 codebuddy 候选，`models_api` 给每一行都打 `reason: "channel_block"`，管理页就显示成「渠道封禁」。直接 curl 测试是好的 —— 因为手搓的请求不带这行。

现在 `core/agent_identity.py` 会把这行**整行删掉**（不是换成掩码：`cc_entrypoint=cli` 这类字段对模型没有任何语义价值）。实测边界（cn 账号 / `step-5`，逐条对照）：

| 打到上游的 system | 结果 |
|---|---|
| `x-anthropic-billing-header`（裸 token / 带值 / 大写 / 前导空格） | 400/11128 |
| `x-anthropic-billing-headerfoo` / `-v2` / `header2` / `header_`（粘连） | 400/11128 |
| `anthropic-billing-header`（少 `x-`） | 200 |
| `x-anthropic-billing`（少 `-header`） | 200 |
| `cc_version=2.1.278.4ea; cc_entrypoint=cli;`（去掉头） | 200 |
| 行中出现 / 制表符前缀 | 200 |
| 掩码在前、标记行在第二行 | 200 |

判据是**行首前缀匹配**（大小写不敏感，允许前导空格），不是整词 —— 所以正则里**不能加 `\b`**。非首条 system/developer 里出现时**不改**（实测只有首条会被扫），但会记一条 warning，免得客户端哪天挪了位置又静默失效。

教训和 2026-11-28 的 Kimi 那条一样：**别以为「身份声明」只有 persona 一种形态**，客户端每次大版本都可能往 system 里加新的自我标识。加完一道要拿**真实请求**回放验证，别只跑自己编的句式。

---

## 特色二：把上游错误码分成四档

CodeBuddy 的 failover 规则是仓库里最细的 —— 同一个 HTTP 状态码背后是完全不同的处置：

| 码 | 含义 | 换号 | 冷却 |
|---|---|---|---|
| `401` | 凭据失效 | ✅ | 账号级 |
| `429` + `14018` | 单账号额度耗尽 | ✅ | 账号级 |
| `429` + `6004` | **只有这个模型被限流** | ✅ | **不冷却账号**，只跳这一格 |
| `400` + `11158` | 账号套餐没这个模型的权限 | ✅ | 不冷却账号，只跳这一格 |
| `400` + `11128` | 整条通道拒绝这类客户端 | ❌ | **通道级**，模型键用 `*` |

### 为什么 6004 / 11158 不能冷却账号

**6004**（2026-11-08 实测）的提示原文是「您的使用量已超出频率限制，将在 `<时间>` 重置，**您也可以切换其他模型继续使用**」—— 同账号的 deepseek / glm / kimi-k3 实测都照常 200，只有被限的那个模型不行。

不做这个区分的后果是真实踩过的：一次 kimi-k3.1-pro 限流，把 **6 个账号全部冷却 5 分钟** —— 期间这些账号连 deepseek 都用不了，用户看到的是「所有账号都坏了」。

**11158**（2026-11-24 实测）是账号 × 模型的授权分层：`glm-5.4` 上线后 7 个 CN 账号里 6 个回

```
400 {"code":11158,"msg":"model [glm-5.4] is not allowed for user type [personal_free_user]"}
```

只有付费账号返回 200。这不是请求写错了 —— 同一个请求换个账号就能过，所以**必须换号**，否则一个能用的账号排在后面永远轮不到它，用户看到的是「模型明明在目录里却一直 400」。但账号本身完全健康（同账号的 glm-5.3 照常 200），所以只跳这一格、不冷却账号。

**11128** 反过来：换号无用、整通道该歇。它用固定模型键 `*` 占位，冷却按 `(provider, model)` 记，命中即整条通道跳过。

### 从错误体里抠码

错误体可能是**多层嵌套**的，而且日志链路上的错误体常被截断（`stream_upstream` 只留前 500 字节）。

两个坑：

- `{"Code":11128}` 大写 C 会一路漏到底、被当普通 400 上抛（2026-11-07 事故）。
- 外壳的 `code=400` 是 HTTP 状态码，先读它就会把 `details` 里的 11128 遮掉 —— 所以要先递归 `error` / `detail` / `details` / `cause` / `data` / `message` / `msg` 这些包裹字段，同层的 `code` 才有资格被读。

截断的 JSON 走**括号配平**再解一次；截断点落在字符串值中间时，那一段的首引号是某个字段值的开引号 —— 配平时要处理。解不动才放弃。渠道封禁的 code 在错误体靠前位置，丢掉尾巴仍能解出就够。

---

## 特色三：流式场景的首事件闸门

`stream_upstream` 撞非 200 时会把错误帧当**首个 yield** 吐出来再 return —— 下游视角是 **200 的 SSE 假成功**。必须在吐给客户端之前把错误帧还原成 `HTTPException`，才能安全换号。

没有这道闸门，账号 A 额度耗尽时客户端拿到的是一个空流，failover 以为成功了。

---

## 海外版（`codebuddyintl`）

CodeBuddy 桌面端本就有 intl / CN 两份产品配置（`product-ide.json` vs `product-ide-cn.json`），**唯一差异是上游 host**：

| 通道 | host |
|---|---|
| `codebuddy` | `https://copilot.tencent.com` |
| `codebuddyintl` | `https://www.codebuddy.ai` |

2026-10 实测两边 `/v2/plugin` 协议**逐字节同构**（auth/state、token 轮询、chat 网关同一套），海外账号只是换域名登录/转发，**凭据形状完全一致**。

所以 CN 与海外**共用同一个账号 store**（`index.json` + per-account cred 文件），账号落 `region` 标（`cn` / `global`）区分归属；`forward()` / `checkin` / `quota` 全部继承父类，父类按 `self._region` 只取本区账号。

### 为什么要独立 id 而不是运行期开关

照 `traeintl` / `qoderintl` 的先例，同上游家族的另一个变体用独立 provider id 的子类：

- 前缀路由互不干扰（`codebuddyintl/<模型>` 显式指定）
- 管理页 CN 与海外**各一张额度卡**，额度卡标签 `CodeBuddy 海外版 #N` 与 `CodeBuddy #N` 区分
- 模型目录**只发布带前缀的**，不参与裸名自动匹配，**绝不混进 CN 的静态表**

### 条件注册

没登过海外账号时**不挂通道** —— `codebuddyintl/` 前缀走「通道未启用」的明确报错。

> 只看索引**不看冷却**：全冷却时通道仍该注册，让转发侧 429 快速失败，而不是误报成「没开」。

---

## 多账号

动机是 2026-10-06 的事故：单账号额度耗尽（429 / code 14018）即整条通道挂掉。

- `credentials` 存每账号凭据，`failover` 管冷却
- `forward` 按 failover 顺位逐账号尝试，账号级错误冷却当前号换下一个
- 账号卡片显示账号类型：非订阅显示 `普通号`，付费订阅显示到期日

---

## 流水线

`pipeline.py` 承担复杂转发：

| 函数 | 职责 |
|---|---|
| `stream_upstream` | 流式转发 —— DSML 清洗、原生 `tool_calls` 修复、协议事件转换、空闲 / 总时长双重超时 |
| `collect_upstream` | 聚合上游流式响应为单个 OpenAI JSON（非流式场景） |
| `convert_nonstream` | 聚合结果转目标协议 |

---

## 延伸

- 源码：`src/buddy_proxy/codebuddy_provider/`（`failover_rules.py` 是错误分类的全部依据，注释里带每条规则的实测日期和踩坑记录）
