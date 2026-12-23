# 接入客户端

所有客户端都连同一个端点：`http://127.0.0.1:8787/v1`（Anthropic 协议是 `/v1/messages`）。
API Key 留空（或填你的 `--api-key`），`model` 填 `/v1/models` 里任意 id。

---

## Codex CLI

`~/.codex/config.toml`：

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

### 推理强度会正确传下去

Anthropic 客户端用 `thinking: {type: "enabled", budget_tokens: N}` 表达强度，
而网关后面的通道（qoder / codebuddy / ark / dumate）说的是 chat 的 `reasoning_effort`。
`/v1/messages` 现在会**先把预算映射成档位**再转发：

| budget_tokens | 档位 |
|---|---|
| ≤ 2048 | `low` |
| ≤ 8192 | `medium` |
| 更高 | `high` |
| `type: "disabled"` | `none` |

2026-11-04 之前这个字段是**直接丢掉**的 —— 客户端里设了，等于静默没生效。
客户端若在 Anthropic body 里直接写 `reasoning_effort`，它优先于 `thinking`；两者都没有就什么都不加。
不支持 effort 的上游会自己忽略。

`/v1/responses` 也有同一个洞：Codex CLI 发的 Responses 原生形状
`reasoning: {effort: ...}` 被丢掉、只有 `reasoning_effort` 会转发 —— 现在两者都映射，
显式 `reasoning_effort` 仍优先，`reasoning.effort: null` 表示「用默认」（什么都不写）。

---

## OpenCode

`opencode.json`：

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

`~/.grok/config.toml`：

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

`~/.omp/agent/models.yml`：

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

## 其它 OpenAI 兼容客户端

| 项 | 值 |
|---|---|
| Base URL | `http://127.0.0.1:8787/v1` |
| API Key | 留空（或你的 `--api-key`） |
| Model | `/v1/models` 里的任意 id |

不知道模型名？管理页每个模型行都有一个复制按钮，复制出来的就是
**带通道前缀**的完整字符串（如 `trae/gpt-6`、`ark/ds-flash`）—— 正是客户端
`model` 字段该填的东西。

---

## 三个协议端点

| 协议 | 端点 | 谁在用 |
|---|---|---|
| OpenAI Chat Completions | `POST /v1/chat/completions` | 绝大多数客户端 |
| Responses | `POST /v1/responses` | Codex CLI |
| Anthropic Messages | `POST /v1/messages` | Claude Code / CC Switch |

同一个模型可以走任意一个协议，每个通道负责把响应转回客户端要的那个形状。
注意个别通道有协议限制（见各通道页，例如 AI Studio 的 `/v1/responses` 在发请求前就回 501）。

---

## 联网检索 / 抓取

两个**非路由**端点：

| 端点 | 作用 |
|---|---|
| `POST /v1/tools/search` | 排序过的网页搜索结果 |
| `POST /v1/tools/fetch` | 抓页面转 Markdown |

它们是 **DeepSeek 独有的私有 API**（OpenAI / Anthropic 没有对应物，别的通道也没实现），
所以写死走 `https://api.deepseek.com/v1/tools/*`，用同一把 DeepSeek key。
**按成功请求计费**（失败、空结果、超时都免费；单价以上游为准，数字只在
`tools_api.py` 的注释里）—— 这也正是
**刻意不做缓存**的原因：缓存会让账单和实时行为脱钩。

> ⚠ 它们**不受 `--deepseek` 开关管**。只要配了 `DEEPSEEK_API_KEY` /
> `~/.buddy-proxy/deepseek_api_key`，网关一启动就在（`/health` 的 `tools` 字段会报就绪状态）。

调用方应把 408 / 429 / 5xx 当可重试，其它 4xx 当确定性错误；上游错误体原样透传。


## 媒体生成（图片 / 视频）

两个入口：

1. **MiniMax 官方媒体端点**（固定走 MiniMax，复用 `MINIMAX_API_KEY`，不要求开 `--minimax`）：

```bash
# 文生图：response_format=url（默认）或 b64_json；单张失败在 data[].error
curl -s http://127.0.0.1:8787/v1/images/generations \
  -H 'Content-Type: application/json' \
  -d '{"model":"MiniMax-H3-Image","prompt":"一只橘猫在窗台上晒太阳","aspect_ratio":"16:9","area":"2K","n":1}'

# 图片编辑：1~16 张参考图（公网 URL / mm_file:// / data URI）
curl -s http://127.0.0.1:8787/v1/images/edits \
  -H 'Content-Type: application/json' \
  -d '{"model":"MiniMax-H3-Image","prompt":"把背景换成海边","images":[{"image_url":"https://example.com/a.png"}],"size":"1024x1024"}'

# 视频：先建任务拿 task_id（比值 + 面积二选一、duration/resolution 按模型规格）
curl -s http://127.0.0.1:8787/v1/video_generations \
  -H 'Content-Type: application/json' \
  -d '{"model":"MiniMax-H3","content":[{"type":"text","text":"镜头缓缓推近"}],"duration":5,"resolution":"768P","ratio":"16:9","generate_audio":true}'

# 轮询状态：queued / running / succeeded / failed / cancelled；成片在 task.content.url
curl -s http://127.0.0.1:8787/v1/video_generations/TASK_ID

# 取消排队中的任务 / 删除终态任务
curl -s -X DELETE http://127.0.0.1:8787/v1/video_generations/TASK_ID
```

2. **其它通道的媒体模型走 chat 协议**（codex `gpt-image-*`、antigravity `gemini-*-image`、
   loomy 生图、runninghub 生图/生视频）：图片/视频 URL 在响应的 `message.images[]` 或
   content 的 markdown 里（`![generated](url)` / `[生成视频](url)`），按扩展名或模型类型识别。
   runninghub 视频是非流式阻塞，网关会轮询到任务完成（最长约 10 分钟）。

```bash
curl -s http://127.0.0.1:8787/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"runninghub/text-to-video","messages":[{"role":"user","content":"一枚火箭从海面升空"}],"stream":false}'
```

> loomy 的 `seedance-*` 上游目录标了 `type=video`，但 provider 只做普通 chat 转发、
> 没有视频生成实现，属于上游未开放，管理页卡片已禁用。
> 管理页「🎬 视频生成 / 🖼️ 图片生成」页签可以直接试用并生成对应 cURL。
