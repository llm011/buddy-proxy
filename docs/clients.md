# Client Setup

Every client connects to the same endpoint: `http://127.0.0.1:8787/v1` (for the Anthropic protocol, it's `/v1/messages`).

Leave the API Key empty (or set it to your `--api-key`), and set `model` to any id listed by `/v1/models`.

---

## Codex CLI

`~/.codex/config.toml`:

```toml
[model_providers.codebuddy]
name = "CodeBuddy (via local proxy)"
base_url = "http://127.0.0.1:8787/v1"
wire_api = "responses"

[profiles.codebuddy]
model = "glm-5.3"
model_provider = "codebuddy"
```

```bash
codex --profile codebuddy "your task"
```

---

## Claude Code / CC Switch

```json
{
  "DeepSeek-V4": {
    "base_url": "http://127.0.0.1:8787/v1/messages",
    "api_key": "",
    "model": "deepseek-v4-pro"
  }
}
```

### Reasoning effort is now passed through correctly

Anthropic clients express effort as `thinking: {type: "enabled", budget_tokens: N}`,
while the channels behind the gateway (qoder / codebuddy / ark / dumate) speak the chat-style `reasoning_effort`.

`/v1/messages` now **maps the budget to a tier first**, then forwards it:

| budget_tokens | Tier |
|---|---|
| ≤ 2048 | `low` |
| ≤ 8192 | `medium` |
| higher | `high` |
| `type: "disabled"` | `none` |

Before 2026-11-04 this field was **silently dropped** — you could set it in the client and it simply never took effect.

If a client puts `reasoning_effort` directly in the Anthropic body, it takes precedence over `thinking`. If neither is present, nothing is added. Upstreams that don't support effort ignore it on their own.

`/v1/responses` had the same hole: Codex CLI sends the native Responses shape
`reasoning: {effort: ...}`, which was dropped, and only `reasoning_effort` was forwarded. Now both are mapped,
an explicit `reasoning_effort` still wins, and `reasoning.effort: null` means "use the default" (send nothing).

---

## OpenCode

`opencode.json`:

```json
{
  "model": "codebuddy/glm-5.3",
  "providers": {
    "codebuddy": {
      "name": "CodeBuddy (via local proxy)",
      "package": "@opencode-ai/ai/providers/openai-compatible",
      "settings": { "baseURL": "http://127.0.0.1:8787/v1", "apiKey": "noop" },
      "models": {
        "glm-5.3":         { "modelID": "glm-5.3",         "name": "GLM-5.3" },
        "deepseek-v4-pro": { "modelID": "deepseek-v4-pro", "name": "DeepSeek V4 Pro" },
        "kimi-k2.7":       { "modelID": "kimi-k2.7",       "name": "Kimi K2.7" }
      }
    }
  }
}
```

---

## Grok CLI

`~/.grok/config.toml`:

```toml
[models]
default = "hy3"

[model.hy3]
model = "hy3"
base_url = "http://127.0.0.1:8787/v1"
name = "HY3 Main"
api_key = "noop"

[model.dv4f]
model = "deepseek-v4-flash"
base_url = "http://127.0.0.1:8787/v1"
name = "DeepSeek V4 Flash"
api_key = "noop"
```

---

## Oh My Pi (OMP)

`~/.omp/agent/models.yml`:

```yaml
providers:
  codebuddy:
    baseUrl: http://127.0.0.1:8787/v1
    api: openai-completions
    auth: none
    models:
      - id: hy3
        name: Hy3 (CodeBuddy)
        reasoning: true
        contextWindow: 192000
        maxTokens: 64000
      - id: deepseek-v4-flash
        name: DeepSeek V4 Flash (CodeBuddy)
        reasoning: true
        contextWindow: 1000000
        maxTokens: 50000
```

---

## Other OpenAI-compatible clients

| Item | Value |
|---|---|
| Base URL | `http://127.0.0.1:8787/v1` |
| API Key | Leave empty (or your `--api-key`) |
| Model | Any id from `/v1/models` |

Not sure about the model name? Every model row on the admin page has a copy button, and what it copies is
the full string **with the channel prefix** (e.g. `trae/gpt-6`, `ark/ds-flash`) — exactly what belongs in
the client's `model` field.

---

## The three protocol endpoints

| Protocol | Endpoint | Used by |
|---|---|---|
| OpenAI Chat Completions | `POST /v1/chat/completions` | Most clients |
| Responses | `POST /v1/responses` | Codex CLI |
| Anthropic Messages | `POST /v1/messages` | Claude Code / CC Switch |

The same model can be reached over any of the three protocols; each channel is responsible for translating the response back into the shape the client asked for.

Note that some channels have protocol restrictions (see the individual channel pages — for example, AI Studio returns 501 on `/v1/responses` before the request is even sent).

---

## 模型设置：思考强度与上下文

在 `/ui` → 模型 → 对应行的 `…` → 模型设置。每项独立选择「默认」即可清除该项，另一项不受影响。不配置时沿用通道行为，不改变路由、模型、账号选择或协议。设置随 `settings.json` 保存并立即生效。

设置以 `通道/目录模型 ID` 存储，不使用显示名或会随目录换代的上游内部 key。DeepSeek、豆包工作与 Copilot 用各自已存在的别名解析。裸名、显式指定通道和自定义顺序都在确定实际派发目标后读取设置；换档不会继承前一候选设定。客户端显式控制优先，`none`、禁用对象、`false`、`0` 和显式 `null` 不会触发模型默认值；原生对象只有摘要等非 effort 字段时可补充 effort。

### 思考强度派发支持表

`—` 表示不由本功能注入，不代表该通道拒绝客户端显式参数。只有菜单或模型目录有档位证据的目标才提供选项，刷新后失效的设置不会发送。

| 实际目标 | Chat Completions | Responses | Messages | 可选档位来源 |
| --- | --- | --- | --- | --- |
| CodeBuddy CN（明确列出 `supportedEfforts` 的模型，例如 Space-Bunny） | `reasoning_effort` | 转 Chat 后 `reasoning_effort` | 转 Chat 后 `reasoning_effort` | 仓包产品目录；Space-Bunny 为五档 |
| DeepSeek 官方 | `reasoning_effort` | `reasoning.effort` | `output_config.effort` | [官方 Thinking Mode](https://api-docs.deepseek.com/guides/thinking_mode) 与目录相交：低／高／极致 |
| Codex（已刷新且目录含档位） | 转 Responses：`reasoning.effort` | `reasoning.effort` | 转 Responses：`reasoning.effort` | 上游 `supported_reasoning_levels`；冷启动无档位的静态条目不猜 |
| Copilot（目录有档位且出口为 Chat 或 Responses） | 按实际出口投影 | 按实际出口投影 | 按实际出口投影 | 上游 `capabilities.supports.reasoning_effort`；原生 Messages 出口不注入 |
| Kimi Code（仓包已验证四个 ID） | `thinking.type=enabled` + `thinking.effort` | — | 同 Chat | 低／高／极致，见 [Kimi 通道](providers/kimi.md) |
| 豆包工作 HTTP | `option.model_config.reasoning_effort` 等既有数字字段 | — | 同 Chat | 菜单 `option_list`；例如 Kimi K3.2 Flash 为 3/5/7 |
| Antigravity（有已知后缀的目录条目） | 现有模型 effort 后缀及 Gemini 转换器 | — | 同 Chat | 目录 `efforts`；固定 ID 不推断其他变体 |
| Loomy（已加载带档位的对话目录） | `reasoning_effort` | — | 转 Chat 后 `reasoning_effort` | 上游 `reasoning_efforts` |
| 其他通道或具体模型无明确档位 | — | — | — | 仅有推理布尔标记、未知转发语义、仅支持开关或无档位目录；UI 显示不可用 |

Messages 的 `thinking` 和 `output_config.effort` 是独立字段；兼容转 Chat 时现有的显式 `reasoning_effort` 仍优先，否则检查显式禁用、`output_config.effort`、旧式预算。不会凭 Claude 官方契约给任意兼容网关注入 `budget_tokens` 或 `output_config`。

### 上下文窗口

- **豆包工作 HTTP**：从菜单档位选择已映射的 `256k`、`300k`、`1m`；使用已有的 `option.model_config.memory_profile_key`，不改 `model_extra_params` 或输出上限。原本默认对齐 1M 的模型，选择「默认」后仍沿用 1M。有效的显式 `memory_profile_key` 优先。
- **CodeBuddy CN**：Space-Bunny、Kimi K3.2 Flash 的 300K／600K／1M 来自产品目录，只用于网关输入预算预检；不发送任何窗口字段，不更改 `/v1/models` 元数据，也不扩大上游实际容量。未设置时不启用这道额外预检。
- **Trae / Trae Intl**：保留现有全局 Max 开关，现有实测 `is_max_mode` 不保证扩窗且目录封顶为 384K，未把它包装成按模型的 1M 开关。Trae PAT 的 Max 是独立模型 ID，不自动替换模型。
- **其他目标**：即使目录标了 1M 也不表示可以切档；未确认可切换的档位时禁用设置并展示原因。

使用已选择的窗口时复用网关输入估算、安全余量以及结构化超窗错误。超预算不截断消息；如果配置了顺序，会尝试下一个候选，不因本地预算拒绝给通道打冷却。`max_tokens` / `max_output_tokens` 仍是输出限制，不用作输入窗口。

## Web search / fetch

Two **non-routed** endpoints:

| Endpoint | Purpose |
|---|---|
| `POST /v1/tools/search` | Ranked web search results |
| `POST /v1/tools/fetch` | Fetch a page and convert it to Markdown |

They are **DeepSeek's own private API** — OpenAI and Anthropic have no equivalent, and no other channel implements it.
So they are hard-wired to `https://api.deepseek.com/v1/tools/*`, using the same DeepSeek key.

**Billing is per successful request** — failures, empty results and timeouts are all free. The unit price follows upstream;
the actual numbers only appear in the comments of `tools_api.py`. This is also exactly why caching is
**deliberately not implemented**: caching would decouple the bill from real-time behavior.

> ⚠ They are **not governed by the `--deepseek` switch**. As soon as `DEEPSEEK_API_KEY` /
> `~/.buddy-proxy/deepseek_api_key` is configured, they are live from gateway startup (the `tools` field of `/health` reports readiness).

Callers should treat 408 / 429 / 5xx as retryable and other 4xx as deterministic errors; upstream error bodies are passed through unchanged.


## Media generation (images / videos)

Two paths:

1. **MiniMax official media endpoints** (always MiniMax, shares `MINIMAX_API_KEY`, no need
   to enable the `--minimax` channel):

```bash
# Text-to-image: response_format=url (default) or b64_json; per-image failures in data[].error
curl -s http://127.0.0.1:8787/v1/images/generations \
  -H 'Content-Type: application/json' \
  -d '{"model":"MiniMax-H3-Image","prompt":"an orange cat sunbathing on a windowsill","aspect_ratio":"16:9","area":"2K","n":1}'

# Image editing: 1~16 reference images (public URL / mm_file:// / data URI)
curl -s http://127.0.0.1:8787/v1/images/edits \
  -H 'Content-Type: application/json' \
  -d '{"model":"MiniMax-H3-Image","prompt":"replace the background with a beach","images":[{"image_url":"https://example.com/a.png"}],"size":"1024x1024"}'

# Video: create a task to get task_id (size vs aspect+area are mutually exclusive; duration/resolution follow model specs)
curl -s http://127.0.0.1:8787/v1/video_generations \
  -H 'Content-Type: application/json' \
  -d '{"model":"MiniMax-H3","content":[{"type":"text","text":"slow push-in shot"}],"duration":5,"resolution":"768P","ratio":"16:9","generate_audio":true}'

# Poll status: queued / running / succeeded / failed / cancelled; finished video at task.content.url
curl -s http://127.0.0.1:8787/v1/video_generations/TASK_ID

# Cancel a queued task / delete a finished task
curl -s -X DELETE http://127.0.0.1:8787/v1/video_generations/TASK_ID
```

2. **Other channels' media models use the chat protocol** (codex `gpt-image-*`, antigravity
   `gemini-*-image`, loomy images, runninghub image/video): media URLs come back in
   `message.images[]` or the content markdown (`![generated](url)` / `[生成视频](url)`), detected
   by extension or model type. runninghub video is non-streaming and blocking — the gateway polls
   until the task finishes (up to ~10 min).

```bash
curl -s http://127.0.0.1:8787/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"runninghub/text-to-video","messages":[{"role":"user","content":"a rocket lifting off from the sea"}],"stream":false}'
```

> loomy's `seedance-*` is listed upstream with `type=video`, but the provider only forwards it as
> plain chat and has no video implementation — video generation is not available upstream, so
> the admin UI disables the card. Use the "🎬 视频生成 / 🖼️ 图片生成" tabs to try models and
> copy ready-made cURL.
