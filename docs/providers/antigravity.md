# Antigravity

<img src="../assets/logos/antigravity.png" width="56" align="right" alt="Antigravity" />

Google Antigravity 免费额度的转发通道。一次 OAuth 登录同时解锁 **Gemini 3.x / 4.x**、**Claude Sonnet / Opus** 和 **GPT-OSS** 三族模型，全部走同一个 `cloudcode-pa` 上游。

> Antigravity 是 Gemini CLI 免费个人层的官方继任者 —— 2026-06-18 起 Gemini CLI 免费层 onboarding 直接返回 `UNSUPPORTED_CLIENT`。

这是仓库里防封号实践最密集的一条通道。下面的每一条都对应一次真实事故或一轮实测标定，不是防御性编程。

---

## 快速上手

```bash
buddy login antigravity     # Google OAuth；检测到本机 agy 登录态可直接导入
buddy start --antigravity   # 或设 ANTIGRAVITY_ENABLED=1
```

模型名带 `antigravity/` 前缀，档位写在请求体的 `reasoning_effort` 里：

```bash
curl http://127.0.0.1:8787/v1/chat/completions -d '{
  "model": "antigravity/gemini-4-hydrogen",
  "reasoning_effort": "xhigh",
  "messages": [{"role": "user", "content": "hi"}]
}'
```

---

## 防封号手段

### 1. 指纹逐字节对齐

上游对 User-Agent 有**两层**校验，形态和版本都得对。

**形态是准入开关**（2026-11-15 实测）—— 只有带字面 `hub/` 路径段 + 圆括号元数据的形态能路由 `gemini-4-*`：

| UA | `gemini-4-hydrogen-high` |
|---|---|
| `antigravity/3.0.0 darwin/arm64` | 404 |
| `antigravity/3.0.0 (aidev_client; os_type=darwin; arch=arm64)` | 404 |
| `antigravity/2.32.1 (aidev_client; os_type=darwin; arch=arm64)` | 404 |
| **`antigravity/hub/2.32.1 (aidev_client; os_type=darwin; arch=arm64)`** | **200** |

`hub/` 前缀与圆括号元数据**缺一不可**。修对之后 `fetchAvailableModels` 从 23 个模型涨到 **31** 个（多出 gemini-4 的 argon / hydrogen 各档），模型目录自动恢复、无需手工 seed。

**版本是流式端点的门槛** —— 旧版 `streamGenerateContent` 会被网关短路成单事件固定文案「This version of Antigravity is no longer supported.」，无 `usageMetadata` / `finishReason`。`MIN_UA_VERSION = 2.23.0`；本机客户端版本低于门槛时自动抬到 fallback，装老客户端不会把新模型锁死。

判断某次响应是不是被短路，看有没有 `usageMetadata` —— 单事件、只有 `candidates`、无 `finishReason` 的就是。对 gemini-4 返回 **404**（而非 429）先怀疑 UA 形态被改坏了。

版本探测顺序：env `ANTIGRAVITY_UA_VERSION` > 本机 `product.json` > 官方 manifest（后台每 6 小时刷新）> 内置 fallback。对话请求只带 `Authorization` / `Content-Type` / `User-Agent` 三头，固定 HTTP/1.1；未知版本不拼旧版 changelist，避免伪造不匹配的构建号。

### 2. 主动删掉官方客户端不调的 RPC

这是最贵的一条教训。

> ⛔ `retrieveUserQuotaSummary` 已于 2026-12-07 **物理删除**，永远不要恢复。
>
> 12-07 当天三个账号接连被 Google 封禁（`VALIDATION_REQUIRED` → `TOS_VIOLATION`），与 antigravity-claude-proxy issue #435 记录的封号模式完全一致：第三方以固定节奏调用这个官方客户端从不调用的内部 RPC，先 403、24~48h 内升级为账号级封禁。

相关调用代码（`fetch_quota_summary_safe` / `_summary_quota_items` / `ANTIGRAVITY_QUOTA_RPC` 开关）已全部移除 —— 不是默认关，是**不存在**。

同类风险的两条也一并收紧：

- **积分探测默认停用** —— `ANTIGRAVITY_CREDIT_PROBE_EVERY` 默认 `0`（原为 5）。「每 N 条消息贴身查一次水位」同样是官方客户端没有的调用模式。要积分数据得显式设 `>=1`，风险自担。
- **`fetchAvailableModels` 保留但节流加严** —— 它是额度面板与目录发现的数据源，官方 `agy` 启动时也调，不能一刀切停。TTL 15→30 分钟，失败走指数退避（失败后连打是最危险的信号）。

**判断新接口能不能接，先看官方 `agy` 日志里有没有同样的调用。**

### 3. 本地限频闸门，宁可排队不换 429

标定过两轮，结论相反：

- 2026-11-14~21（1913 条成功样本）：正常 10s 突发 p95=4、p99=5~6，60s RPM p95=11~14、p99=14~18。当时把默认值放到「高于正常 p99」（12/30），让 agent 调用链零感知。
- **2026-12-01 事故后改为「略高于实测最大」（8/15）** —— 放太宽的代价是真出现异常流量时本地不拦、等 Google 回 429，而 **429 是账号级污点**，比本地排队贵得多。当天 48 秒 11 发就吃到 `RESOURCE_EXHAUSTED`，本地 10s 闸门（12）一次都没触发。

当前默认值：

| 闸门 | 默认 | 说明 |
|---|---|---|
| 并发上限 | 每账号 6 个在途 | 流式直到流关闭才释放 |
| 10s 突发窗口 | 8 次 | 双滑窗之一 |
| 60s 窗口 | 15 次 | 双滑窗之二 |

多账号时优先挑「此刻无需排队」的账号；全满载时按最短预计等待异步排队，不把并发峰值砸向上游换 429。

### 4. 三档冷却 + 疑似拉黑识别

冷却状态机在 `core.account_failover.CooldownTracker`，antigravity 通过 `extra_kinds` 注入特有的 `blacklist` 档：

| 触发 | 冷却 |
|---|---|
| 429（额度） | 尊重 `Retry-After`（钳 1s~7d），默认 5 分钟 |
| 403 / 凭据失效 / 上游超时 | 60 秒 |
| 403「Verify your account to continue.」 | **6 小时 + `blacklist` 类别** |

最后一条是 Google 风控把账号挡在 antigravity 外（能登录、凭据有效，但上游一律拒）。这不上 60s 档 —— 那只会每分钟白打一次上游。面板副标题标「疑似拉黑」引导删除。

**429 原因落在冷却 reason 里**：上游 `error.message` 永远是同一句 `Resource has been exhausted`，真正的区分在 `error.details`（`quotaMetric` / `quotaId` / `reason`），按白名单截断 + sha256 拼进 reason。既无 `Retry-After` 又无 details 的**裸 429** 额外标 `[裸429: 无Retry-After/无details]` —— 这种多半不是配额窗口，更像风控 / 地区资格拒绝。

冷却状态**只放内存不落盘** —— 重启清零的代价只是每账号重探一次（本来也要探），换来零状态文件管理。全账号冷却时转发直接 429（通道级快速失败），全部试败时报错带逐账号画像。

### 5. 首事件闸门，防重复计费

`streamGenerateContent` 撞错时下游视角是 200 的 SSE 假成功。闸门压住第一个上游事件再定性：

- 带内 429 / 403 error（一个字节没出网）→ 冷却换号
- **真负载**（`text` / `functionCall` / `inlineData`）出现即 committed，缓冲行经 `_ReplayStream` 补放、**绝不重放**
- 语义前 EOF → 换全新连接重发，仍空再换号

**纯 thinking 不算 commit**（2026-11-16）—— 上游偶发只发 `thought: true` 的 parts（或空 candidates）就 `finishReason: STOP`、0 output token 收尾。以前见 candidates 就透传，客户端拿到「成功但空内容」（dsh → `EMPTY_RESPONSE` 重试 5 次后中止）。现在继续等真负载；真负载前 EOF 一律按空内容换号，全部账号都空时 502 `stream returned no content`。

连续空流走**独立**健康状态（`empty_health.py`）：第一次偶发空流不惩罚，同账号同模型连续两轮后进 2 分钟降权，成功立即清零 —— 不污染额度冷却，不连坐其它模型。

### 6. 超时分级

2026-10-03 实测驱动：

| 阶段 | 超时 | 说明 |
|---|---|---|
| 流式 read | 90s | 相邻两次读上限；首事件前卡死抛 `TimeoutException`，短冷却换号 |
| 非流式 read | 120s | 一次读拿全响应 = 总上限（实测成功最长 16s） |
| connect | 15s | |
| failover 循环 | 180s | 尝试期预算（首个账号不受挡），防超时换号把 N 个账号串成分钟级等待 |

旧值 600s 曾让挂死调用白等 10 分钟（5 单 504 实录）。

### 7. 身份清洗与 system 隔离

`systemInstruction` **只保留**官方 Antigravity 身份断言；调用方自己的 system 用 `<system-instructions>…</system-instructions>` 完整移到首条 user content。

原因：常见 Claude Code / dsh agent 模板在身份字段里会触发伪装 429。实测 dsh 的 `You are an AI agent powered by DeepSeek Harness.` 放在 4 KB prompt 首位时，**每一个请求**都回单事件 `429 RESOURCE_EXHAUSTED` 且无 reason；把这一句换成 `You are the assistant.` 就回 200 —— 零宽空格无效。

迁移时只轻量替换 `You are Claude Code`、dsh 身份句等竞品身份断言，其余指令原样保留。`ANTIGRAVITY_SCRUB_IDENTITY` 可追加 `term=>replacement` 规则。

---

## 多账号与 failover

- **登录即追加**，上限 8 个；相同邮箱 = upsert 且顺位不变。
- **顺位可调**：面板每个账号卡片悬停出 ▲▼，`POST /ui/api/antigravity/accounts/order` 提交**完整** id 顺序（少 / 多 / 重复一律 400）。quota 缓存键带 priority，重排后旧快照自动失效。
- **换号条件**：429 / 403 / 401 强刷后仍拒 / 凭据层 `AuthError` / 缺 `project_id` / 上游超时或网络错（两个 endpoint 都拿不到 HTTP 响应）。业务 4xx（模型名等）原样透传**不换号**。
- **防串号**：`ensure_account_token(account_id)` 把 token 与 cred 快照同源返回，`project_id` 从同一份快照取；每账号独立刷新锁 + 锁内重读双检。

选号策略：永远从优先级最高的可用账号开始（登录顺序即优先级），坏账号靠冷却被临时摘出候选 —— 看起来像轮询，实质是主备降级。

---

## 与本机 `agy` CLI 互通（只读导入）

`agy`（官方 Antigravity CLI，Go）把 OAuth token 存系统 keyring，**没有明文配置文件可回写** —— 所以方向与 gemini 通道相反：只读导入。

- **macOS**：`security find-generic-password -s gemini -a antigravity -w`（service 归在 gemini 产品线下，二进制 strings + 本机 keychain 实测确认），读取不需要授权弹窗。
- **Linux**：go-keyring 走 Secret Service，`secret-tool lookup service gemini username antigravity`（实验性）。
- **Windows**：无对应 CLI 工具，提示手动。

keyring 值是 `go-keyring-base64:<base64(JSON)>`。两边共享同一个 `refresh_token`，各自刷新互不冲突（Google 安装型 client 不轮换 refresh_token）。

---

## 请求形态（envelope）

`POST {base}/v1internal:streamGenerateContent?alt=sse`（流式）/ `v1internal:generateContent`（非流式）：

```json
{
  "project": "<cloudaicompanionProject>",
  "model": "gemini-3.8-flash",
  "request": {
    "sessionId": "1234567890123456789",
    "contents": [],
    "generationConfig": {},
    "labels": {
      "cascade_id": "<uuid>", "root_cascade_id": "<uuid>",
      "trajectory_id": "<uuid>", "last_step_index": "0"
    }
  },
  "userAgent": "antigravity",
  "requestType": "agent",
  "requestId": "agent/<cascade>/<millis>/<trajectory>/1"
}
```

与 gemini 通道的差异：`model` 是裸名（不带 `models/` 前缀）；内层 request 带按「账号 + 首条 user 文本」派生的稳定 `sessionId`，同账号同会话的 cascade / trajectory 保持一致，step 随历史推进。同账号空流重试复用完整 envelope，不会生成第二个 `requestId`。

端点 fallback：`daily-cloudcode-pa` 优先、`cloudcode-pa` 兜底，仅在请求级网络错误 / 5xx / 404 时换端点（4xx 业务错误换端点没意义）。

---

## thoughtSignature 与 functionCall id

gemini-3 / 4 系在每个 `functionCall` part 上返回 `thoughtSignature`（~0.7–1.2 KB 密文），第二轮回传时**强制要求原样带回**，缺失直接 400。claude / gpt-oss 系不返回签名，但要求 `functionCall.id` 与 `functionResponse.id` **成对回传**。

| 模型族 | fc.id / fr.id | thoughtSignature | 哨兵值 |
|---|---|---|---|
| gemini-3/4 系 | 带上要成对 | **必带**（缺 → 400） | ✓ 200 |
| claude 系 | 必须成对 | 不需要 | ✓ 200 |
| gpt-oss | 必须成对 | 不需要 | ✓ 200 |

三族都容忍哨兵值 `skip_thought_signature_validator`（官方给无状态客户端的逃生门）。签名只在 OpenAI 的扩展字段里有容身之处，过不了 Anthropic 协议 —— 见 `convert.py` 的回环实现。

---

## 配额结构

`agy /usage` 显示两组**独立**限额，组内各模型共享 weekly + 5h 滚动双池，按 token 成本比例消耗：

- **GEMINI MODELS** —— gemini-3.x / 4.x 系（其中 gemini-4-argon 在上游是自己的周池）
- **CLAUDE AND GPT MODELS** —— claude-opus / sonnet-5-5、gpt-oss

**上游只给单值，且只在逼近池上限时才下调**：`fetchAvailableModels` 每个模型变体带 `quotaInfo.remainingFraction`（0~1）+ `resetTime`（下一个 5 小时窗口的滚动刷新点），**没有 weekly / 5h 分池字段**。`fetchUserStatus` / `fetchCredits` / `getUserQuota` 均 404；`loadCodeAssist` 的 `paidTier.availableCredits` 只有 `creditType` / `minimumCreditAmountForUsage`，**没有 `creditAmount`**。所以 weekly 池的剩余根本没有接口可查。

**分池判据是 `resetTime` 精确相等**：同一池内各模型的 `resetTime` 秒级字面值都一样，不同池差整周。所以组内出现次数最多的 `resetTime` 是主池，其余每个不同的 `resetTime` 各成一池 —— 不做「差多少分钟才算另一池」的容差判断（早期版本的阈值会漏掉只差几分钟的新池）。

面板按池聚合，**池内取最小剩余**代表水位，展示用千分制。

### 积分估算：只能看量级

上游没有积分字段，唯一可观测的计费信号就是 `remainingFraction`。口径是每条请求收尾读一次水位、与上一次读数相减。前提是**读数必须来自固定连接**（2026-11-16 实测）：

- 每次新建连接读：`0.7551521 / 0.7562798 / 0.7592398` 随机跳，还会「回升」—— 水位按连接 / 接入节点缓存
- 复用同一条连接连读 8 次：恒为同一值

落差精度只有 4 位有效数字，同样规模的一条请求实测 0.11 / 0.12，也出现过 6.41（约 60 倍）；上游还会不规律回升（空转 30s 实测 +0.0014）。回升那条记 `—` 并把基线跟到新读数；读不到水位、没动、或落差归零时一律记 `—`，不拿 0 冒充「免费」。

---

## 模型名与 effort 后缀

上游**只认 `fetchAvailableModels` 列表里的名字**：

- gemini 3/4 系**裸名会被伪装拒绝** —— 早期是 429 `RESOURCE_EXHAUSTED`（伪装成配额错误的「模型不存在」），2026-11-15 复测多为 404 `NOT_FOUND`。必须带 effort 后缀，各模型可用档位不同。
- `gemini-3.8-flash` 的默认变体是 `-tiered`，实测 `-low` / `-medium` / `-high` 也可用。
- **下架模型有两种伪装**：`gemini-3.1-pro`（各档均 404）、`gemini-3.6-flash`（裸名 404，`-medium` 全 429 后挂起）。claude 这边更阴 —— `claude-sonnet-4-6` 直接回 **200**，正文却是「Claude Opus 4.6 is no longer available.」的空壳。**「200 且非空」不等于模型可用，验新模型时要看正文。**

**档位不进模型 id**：`/v1/models` 只暴露基名（`antigravity/gemini-4-hydrogen`），档位取自请求体的 `reasoning_effort`，缺省用 `default_effort`。所以 `/model antigravity/gemini-4-hydrogen-xhigh` 这种旧写法现在会 400 `未知模型` —— 不是模型下架，是 id 变了。

`upstream` 写**裸基名**、档位交给 `efforts` —— 写成 `gemini-3.8-flash-tiered` 再加 `tiered` 档会拼成 `gemini-3.8-flash-tiered-tiered`（2026-11-15 真实 404 事故，有测试守着）。

---

## 出站代理

上游在墙外，本机可访问代理时：

```bash
buddy proxy antigravity 127.0.0.1:7890
buddy restart
```

配置存 `settings.json` 的 `provider_proxy` 映射，适用于任意已接线的 provider。值为 `direct` 显式直连，`env` 用环境代理，`buddy proxy antigravity --unset` 删除；未配置时按 `BUDDY_UPSTREAM_USE_PROXY` 决定，默认直连。

---

## 凭据存储

`~/.buddy-proxy/antigravity/`：`index.json`（账号清单，priority 即 failover 顺位）+ 每账号一份 `<account_id>.json`（0600 原子写，`account_id` 由 email 规范化）。删掉某账号 JSON = 退出该账号（索引自愈）；删 `index.json` = 全退出。

历史单账号文件 `~/.buddy-proxy/antigravity_oauth.json` 首次访问时自动迁移为账号 #1（旧文件保留作备份）。

---

## 延伸

- [模型速度与限频实测](../benchmarks/antigravity-bench.md)
- 源码内文档：`src/buddy_proxy/antigravity/README.md`（指纹对齐表、配额结构完整实测记录）
