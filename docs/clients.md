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