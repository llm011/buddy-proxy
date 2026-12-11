# Codex（ChatGPT 订阅）

<img src="../assets/logos/codex.svg" width="56" align="right" alt="OpenAI" />

把 ChatGPT 订阅额度转发成三种协议。

**仓库里唯一一个上游不是 Chat Completions 的通道** —— Codex 后端是 Responses 协议 SSE，所以这条通道自带双向投影。

---

## 快速上手

```bash
buddy login codex           # OpenAI OAuth；或导入 ~/.codex/auth.json
buddy start --codex
```

---

## 特色一：自带的双向投影

`POST https://chatgpt.com/backend-api/codex/responses` 是 Responses 协议。而代理内部统一用 chat body 转发，所以 `projection.py` 负责两个方向：

| 方向 | 做什么 |
|---|---|
| 请求 | chat `messages` / `tools` / `tool_choice` / `max_tokens` → Responses `instructions` / `input` / `tools` |
| 响应（流式） | `ResponsesToChatStream` 把 SSE 事件折叠成 `chat.completion.chunk` |
| 响应（非流式） | `responses_to_chat_completion` 把 response 对象折叠成 `chat.completion` |

三种客户端协议的分派：

- `openai` → 投影成 chat chunk / chat.completion
- `responses` → **原样透传**（最省转换、最贴近原生）
- `anthropic` → 先投影成 chat，再交给 `anthropic_adapter`

> ⚠ 别和 `protocols/responses_adapter.py` 搞混 —— 那个是**反方向**（Responses → Chat 请求 / Chat SSE → Responses 事件），用于把 Codex 当客户端接别家后端。两者不通用。

### 上游事件流形状

```
response.created / response.in_progress
response.output_item.added      {item: {type: "reasoning"|"message"|"function_call"}}
response.reasoning_summary_text.delta
response.output_text.delta      {delta, item_id, output_index, content_index}
response.function_call_arguments.delta
response.output_item.done       {item: {...完整 item}}
response.completed              {response: {usage, output, ...}}
response.failed / response.incomplete / error
```

---

## 特色二：模型目录按 client_version 分代

Codex 后端的模型表是**按 `client_version` 分代**的 —— 同一个账号查询 `GET /backend-api/codex/models?client_version=<ver>`：

| client_version | 可见模型数 |
|---|---|
| 0.142 | 1 |
| 0.154 | 6 |
| 0.159+ | 9 |

所以固定用一个足够新的版本号去问，再把上游结果和 `models.json` 合并：

- 上游条目是**权威列表**（slug / context_window / display_name / description）
- `models.json` 只提供上游没有的语义：中文名、默认模型、`profile` 标注

筛选口径与 Codex CLI 展示一致：`visibility == "list"` 且 `supported_in_api != false`。`hide` 的 `gpt-reserve` / `codex-auto-review` 是内部用途，不进列表。

---

## 特色三：生图通道

`gpt-image-*` 走 `/backend-api/codex/images/generations`（2026-10 实测）：

- body `{model, prompt, store: false, stream: true}` —— `store` 与 `stream` 是硬约束
- 返回 SSE：先若干 `keepalive`，最后 `image_generation.completed`，图片在 `b64_json`（约 1254×1254 PNG，2~4 MB base64）
- **首帧要等十几秒**（上游先发 keepalive 占住连接）

所以这条路径**不能套用对话的首事件闸门** —— 它会把 keepalive 当「已提交」，换号失效。

图片模型不在对话目录表里，刷新时保持原样不删。

---

## 多账号 failover

照 kimi 的结构：429 / 403 冷却换号，401 强刷一次仍失败则换号，首个语义事件到达后绝不重放（防重复计费）。

---

## 延伸

- 源码：`src/buddy_proxy/codex/`
  - `projection.py` —— 双向投影
  - `catalog.py` —— 动态目录发现
  - `images.py` —— 生图
  - `oauth.py` —— OAuth 2.0 + PKCE
