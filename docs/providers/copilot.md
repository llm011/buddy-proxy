# GitHub Copilot

<img src="../assets/logos/copilot.svg" width="56" align="right" alt="GitHub Copilot" />

复用本机已登录 GitHub 账号的 Copilot 订阅额度。

**三条上游端点 × 三种客户端协议** 的出口矩阵是这条通道的全部复杂度，再加上一个「把 MCP 工具 schema 救回来」的收敛层。

---

## 快速上手

```bash
buddy login copilot         # 或 buddy login copilot --gh 复用本机 gh 登录
buddy start --copilot
```

---

## 特色一：请求头必须长得像 VS Code

Copilot 网关按 `copilot-integration-id` 与 editor / plugin 版本判是否放行，缺头会回 401 或「客户端不受支持」。版本号与 gh-copilot / 主流开源代理保持一致 —— **低于它一样被拒**。

`X-Initiator` 表示这一轮由谁发起（用户输入 vs 模型续跑工具循环），网关据此**计费与限流**；它取自请求体里最后一条消息的角色（`classify_initiator`）。

`/copilot_internal/*` 在 `api.github.com` 上（不是 `api.githubcopilot.com`），外加 GitHub REST 要求的 `X-GitHub-Api-Version: 2022-11-28`。

---

## 特色二：工具 schema 收敛

Copilot 的 `/v1/messages` 与 `/chat/completions` **共用同一套工具 schema 校验**。只要有一个 schema 命中下面任意一条，**整条请求**就回 `400 invalid request body`（`code: invalid_request_body`），连错误定位都不给：

1. **组合关键字与同级 `type` 并存**：`{"anyOf": [...], "type": "string"}` —— JSON Schema 规范允许，Copilot 拒绝
2. **`type` 是联合数组**：`{"type": ["null", "string"]}` 能过，但 `{"type": ["array", "null"]}` / 六类型联合会被拒 —— 只要联合里含 `"array"` 又没配套 `items`，或联合过长
3. **`items` 不在 `type: "array"` 下面**：`{"type": ["null","string"], "items": {}}`、裸 `{"items": {}}`、`items` 写成数组（旧版 tuple 校验）全被拒
4. **顶层必须是「带 `properties` 的 object`**：`{"type":"array","items":{}}`、`{}`、`{"type":"object"}` 都是 400；`{"type":"object","properties":{…}}` 才是 200

MCP 服务器（本机就有几十个）和 Claude Code 的工具集正好大量命中这几条，于是 `/model copilot/gemini-4-hydrogen` 这种请求**一律** 400 —— 不是模型不行，是历史会话里随便哪个工具的 schema 都足以把整条请求打死。

**两个端点都要收敛**。早先只在 anthropic 透传分支收敛，漏掉了 chat 出口 —— 而随包静态目录里绝大多数模型（含 `gemini-4-hydrogen`）只声明 `/chat/completions`，于是「copilot 没修好」的现场一直复现。`/responses` 端点**不校验 schema**（实测原始 249 工具 200），保持原样。

**收敛是只删不改语义**的：联合里的 `null` 去掉（可选性已经由 `required` 表达）、多类型联合优先保留 `object`/`array` 的形状信息、被拒的组合关键字形状原样保留（`anyOf` 本身能过，冲突的只是同级的 `type`）。客户端拿到的工具定义不被悄悄改窄 —— 只在**我们→上游**这一跳降级。

---

## 特色三：上游恒以 stream 请求

chat 端点不开 `stream_options.include_usage` 就一路回 `usage: null`（实测），而 `usage` 是唯一能拿到积分（`copilot_usage.total_nano_aiu`）的地方。responses 非流式则会憋完整条推理才返回。

所以**非流式客户端也在本地聚合**，两条路径行为一致。

### 三个出口都带积分

| 出口 | 积分字段 |
|---|---|
| openai | `usage.credit` |
| anthropic | `message.usage.credit` |
| responses | `response.usage.credit` |

**openai 出口永远走 chat chunk 管线**（即使是 responses 原生上游）—— 上游的 `copilot_usage` 只有经 `normalize_billing_usage` 才能变成 metrics 认的 `usage.credit`，直通会把积分丢掉。responses 出口复用 `ResponsesStreamConverter`，它把上游 `usage` 整个拷进 `response.completed`，原样也顺带把 `credit` 带出去。

---

## 特色四：四档冷却

| 档 | 触发 | 时长 | 备注 |
|---|---|---|---|
| 账号级 | 401 / 403 | 60s | **401 不自动摘除** —— token 可能只是被用户临时换掉，重启或重新登录即恢复，自动删号会让用户下次登录时莫名多一个「新」顺位 |
| 额度 | 429 | 300s | 只记账号级 —— Copilot 的 429 是账号维度，本账号所有模型一起停，换模型救不了 |
| **月度耗尽** | 402 `quota_exceeded` | **无定时重试** | 见下 |
| 模型级 | 400 `model_not_supported` / `no_available_model_endpoints` | 300s | SKU 不含该模型的确定性拒绝，账号本身健康。只冷却这一个模型 |

### 月度耗尽不能按短冷却处理

402「You have exceeded your monthly quota」是**长周期**状态 —— 5 分钟甚至 6 小时都不会恢复。

旧逻辑按 300s quota 档冷却，实测 11-17~11-21 **反复白撞 19 次**，antigravity 抖动时这条兜底永远「刚好还在冷却」。

改成发现 402 就把账号标记为耗尽、直接从 `available_accounts` 剔除，**不做任何定时重试**；只有下次额度查询确认有剩余额度时才清除标记。

---

## 特色五：首事件闸门

在向客户端吐第一个字节前完成：401 / 403 / 429 / 模型拒绝都还能换号 —— 这正是「200 空流」的根源所在（其它通道踩过）。

---

## 延伸

- 源码：`src/buddy_proxy/copilot/`
  - `schema.py` —— 工具 schema 收敛（注释里是逐条实测的拒绝矩阵）
  - `catalog.py` —— 解析 `GET /models`，决定每个模型走哪条上游端点
  - `failover.py` —— 四档冷却
