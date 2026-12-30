<div align="center">

# <img src="src/buddy_proxy/web/static/favicon.svg" width="32" height="32" align="absmiddle" /> buddy-proxy

**Turn the AI IDE / coding client subscriptions you already pay for into one standard local model gateway.**

One endpoint, routed by model name, three protocols (OpenAI Chat Completions / Responses / Anthropic Messages).

[English](README.md) · [中文文档](README_zh.md) · [Docs index](docs/README.md)

</div>

---

## 27 channels

Every channel has a reason it could not be written any other way — click through for the details.

<p align="center">
  <a href="docs/providers/codebuddy.md"><img src="docs/assets/logos/codebuddy.svg" width="44" alt="CodeBuddy" title="CodeBuddy" /></a>
  <a href="docs/providers/trae.md"><img src="docs/assets/logos/trae.png" width="44" alt="Trae" title="Trae" /></a>
  <a href="docs/providers/qoder.md"><img src="docs/assets/logos/qoder.svg" width="44" alt="Qoder" title="Qoder" /></a>
  <a href="docs/providers/kimi.md"><img src="docs/assets/logos/kimi.png" width="44" alt="Kimi" title="Kimi" /></a>
  <a href="docs/providers/antigravity.md"><img src="docs/assets/logos/antigravity.png" width="44" alt="Antigravity" title="Antigravity" /></a>
  <a href="docs/providers/gemini.md"><img src="docs/assets/logos/gemini.svg" width="44" alt="Gemini CLI" title="Gemini CLI" /></a>
  <a href="docs/providers/aistudio.md"><img src="docs/assets/logos/aistudio.svg" width="44" alt="AI Studio" title="Google AI Studio" /></a>
  <a href="docs/providers/codex.md"><img src="docs/assets/logos/codex.svg" width="44" alt="Codex" title="Codex" /></a>
  <a href="docs/providers/copilot.md"><img src="docs/assets/logos/copilot.svg" width="44" alt="Copilot" title="GitHub Copilot" /></a>
  <a href="docs/providers/codearts.md"><img src="docs/assets/logos/codearts.svg" width="44" alt="CodeArts" title="CodeArts" /></a>
  <a href="docs/providers/comate.md"><img src="docs/assets/logos/comate.png" width="44" alt="Comate" title="Comate" /></a>
  <a href="docs/providers/kiro.md"><img src="docs/assets/logos/kiro.svg" width="44" alt="Kiro" title="Kiro" /></a>
  <a href="docs/providers/raccoon.md"><img src="docs/assets/logos/raccoon.png" width="44" alt="Raccoon" title="Raccoon" /></a>
  <a href="docs/providers/doubao.md"><img src="docs/assets/logos/doubao.png" width="44" alt="Doubao" title="Doubao" /></a>
  <a href="docs/providers/dumate.md"><img src="docs/assets/logos/dumate.svg" width="44" alt="DuMate" title="DuMate" /></a>
  <a href="docs/providers/joycode.md"><img src="docs/assets/logos/joycode.png" width="44" alt="JoyCode" title="JoyCode" /></a>
  <a href="docs/providers/qwenpc.md"><img src="docs/assets/logos/qwenpc.png" width="44" alt="QwenWork" title="QwenWork" /></a>
  <a href="docs/providers/mimo.md"><img src="docs/assets/logos/mimo.png" width="44" alt="MiMo" title="MiMo" /></a>
  <a href="docs/providers/inkstone.md"><img src="docs/assets/logos/inkstone.png" width="44" alt="Inkstone" title="Inkstone" /></a>
  <a href="docs/providers/loomy.md"><img src="docs/assets/logos/loomy.png" width="44" alt="Loomy" title="Loomy" /></a>
  <a href="docs/providers/deepseek.md"><img src="docs/assets/logos/deepseek.png" width="44" alt="DeepSeek" title="DeepSeek official" /></a>
  <a href="docs/providers/ark.md"><img src="docs/assets/logos/ark.png" width="44" alt="Ark" title="Volcengine Ark" /></a>
  <a href="docs/providers/zcode.md"><img src="docs/assets/logos/zhipu.png" width="44" alt="ZCode" title="ZCode" /></a>
  <a href="docs/providers/glm.md"><img src="docs/assets/logos/zhipu.png" width="44" alt="GLM" title="GLM official" /></a>
  <a href="docs/providers/zcode-start.md"><img src="docs/assets/logos/zhipu.png" width="44" alt="ZCode Start" title="ZCode Start Plan" /></a>
  <a href="docs/providers/yuntoken.md"><img src="docs/assets/logos/yuntoken.svg" width="44" alt="YunToken" title="YunToken" /></a>
  <a href="docs/providers/runninghub.md"><img src="docs/assets/logos/runninghub.png" width="44" alt="RunningHub" title="RunningHub" /></a>
</p>

<details open>
<summary><b>Channel overview</b> (each row says what actually makes it different)</summary>

<br>

### Subscription / free quota

| Channel | What makes it different |
|---|---|
| **[CodeBuddy](docs/providers/codebuddy.md)** | The default. The only upstream that treats **client identity as a hard risk control** — the real work is identity scrubbing and a four-tier error taxonomy, not protocol conversion |
| **[Trae](docs/providers/trae.md)** | One upstream split into three independent providers (CN / global / PAT); decrypts the IDE's local login state |
| **[Qoder](docs/providers/qoder.md)** | COSY signing **reimplemented from scratch in pure Python**, no vendor wasm |
| **[Kimi](docs/providers/kimi.md)** | The template every other failover implementation here was copied from — the origin of `CooldownTracker` |
| **[Antigravity](docs/providers/antigravity.md)** | **The densest anti-ban work in the repo**; one OAuth unlocks three model families |
| **[Gemini CLI](docs/providers/gemini.md)** | Fingerprints **byte-aligned with the real local CLI** (not copied from a third party); interoperates both ways with the gemini CLI |
| **[Codex](docs/providers/codex.md)** | The only channel whose upstream isn't Chat Completions; carries its own bidirectional Responses projection |
| **[Copilot](docs/providers/copilot.md)** | Three endpoints × three protocol outputs, plus a convergence layer that rescues MCP tool schemas |
| **[CodeArts](docs/providers/codearts.md)** | Upstream only speaks encrypted SSE, so **the transport crypto stack is ours** (HMAC-SHA256 + ECDH + SM4-GCM) |
| **[Comate](docs/providers/comate.md)** | Pure Python, no vendor Node plugin / wasm; upstream is a three-stage session → task → execute flow |
| **[Kiro](docs/providers/kiro.md)** | The only channel whose upstream replies with **AWS EventStream binary frames**, not SSE |
| **[Raccoon](docs/providers/raccoon.md)** | **The heaviest anti-ban engineering**: concurrency gate, token budget, device ledger — all three were forced by real bans Password changes are saved locally in encrypted form before signing back in. 200109 stops this request and cools down only the affected account. This is not a confirmed upstream unlock time. |
| **[Doubao (CDP)](docs/providers/doubao.md)** | Drives the app's built-in Chromium over **pure-stdlib CDP, zero dependencies**; no tool use. Daily check-in now prefers **pure HTTP** with multi-account iteration — display name **豆包工作CDP** |
| **[DoubaoWork](docs/providers/doubaowork.md)** | **Pure HTTP multi-model** (DeepSeek / Kimi / GLM / Doubao) with a Cookie account pool, no CDP/browser needed; **stateless model-only** (never creates upstream conversations — no new chats in the Doubao app); tool calls via text convention; daily check-in is also pure HTTP per account — display name **豆包工作**; account cards use the standard multi-account template (auto nickname / alias / ▲▼ order / 📌 pin / ⏸ temporary disable / ✕ delete); **per-account** credit balance + per-chat deduction estimate (`/ui/api/doubaowork/credits`) |
| **[DuMate](docs/providers/dumate.md)** | Talks to the desktop app's own local OpenAI-compatible proxy — **no cloud token at all** |
| **[JoyCode](docs/providers/joycode.md)** | Reuses the local sidecar the desktop app already launches (Responses API) |
| **[QwenPC](docs/providers/qwenpc.md)** | Native dual protocol, zero conversion; the credential architecture took three attempts |
| **[MiMo](docs/providers/mimo.md)** | Straight OpenAI passthrough; login only works through the official long-poll flow |
| **[Inkstone](docs/providers/inkstone.md)** | Electron desktop agent with **its own model-call protocol** (not OpenAI-compatible) |
| **[Loomy](docs/providers/loomy.md)** | Electron desktop agent built on OpenCode, standard OpenAI-compatible protocol |

### Metered / official API

| Channel | What makes it different |
|---|---|
| **[DeepSeek](docs/providers/deepseek.md)** | All three protocols **pass through natively with zero protocol conversion**; Anthropic histories get the thinking passback DeepSeek requires; prepaid balance, **no credit-multiplier concept at all** |
| **[MiniMax](docs/providers/minimax.md)** | All three protocols pass through natively; Coding Plan quota is **percentage-only** (upstream reports no absolute denominator)  · Off-peak hint. |
| **[MiniMax Code](docs/providers/minimax-code.md)** | Logs in via the **official `mcode-public` device-code OAuth** (the same session type as the desktop app) and talks to MiniMax Code's **hosted gateway** `agent.minimax.cn` — Token Plan billing, official **off-peak 0.5× (23:00–09:00 Beijing)**, and **daily check-in via the official API** (same token, no desktop client or accessibility permissions needed). Only `Authorization: Bearer` is sent; no API-key placeholder, no client spoofing. |
| **[Ark](docs/providers/ark.md)** | Model names and keys **never enter the code** — the whole model table comes from a local `ark.json` |
| **[AI Studio](docs/providers/aistudio.md)** | Defaults to the **flex half-price tier** with automatic fallback to standard; implicit context caching stacks on top |
| **[ZCode](docs/providers/zcode.md)** | Zero conversion for anthropic; the openai endpoint **must carry the `/coding` prefix** (the wrong endpoint looks like an empty plan) |
| **[GLM](docs/providers/glm.md)** | Same upstream family as ZCode but **deliberately split credentials** — two keys, two independent plans |
| **[ZCode Start](docs/providers/zcode-start.md)** | Risk control demands a whole set of identity fields, **miss one and you get 3012**; the plan is extremely narrow |

### Self-hosted / non-chat

| Channel | What makes it different |
|---|---|
| **[YunToken](docs/providers/yuntoken.md)** | Self-hosted aggregator passthrough; **the base URL deliberately has no hardcoded default** (an open-source repo shouldn't pin someone else's infrastructure) |
| **[RunningHub](docs/providers/runninghub.md)** | The only channel that **doesn't do chat**: image / video generation, ComfyUI workflows |

</details>

---

## Quick start

```bash
uv sync
./buddy install            # one-time: put buddy on your PATH
buddy start                # start and open http://127.0.0.1:8787/ui
buddy login codebuddy      # log in to whichever channels you have
```

```bash
curl http://127.0.0.1:8787/health      # service + auth status
curl http://127.0.0.1:8787/v1/models    # model list
```

Only CodeBuddy / Trae / Comate are enabled by default. Every other provider needs either its `--<provider>` startup flag (equivalent to `<PROVIDER>_ENABLED=1`) or a tick in the admin page's "Settings → Providers", registered after `buddy restart` — the grid lists **every** known provider, marks the unregistered ones 「未启用」(not enabled), and greys out those without their own switch with the real way to enable them written next to it.

In the admin UI, open a model row’s **… → 模型设置** to set default reasoning effort or context windows where supported. Explicit request values take precedence. The UI settings also let you hide the Image and Video tabs independently without disabling their APIs.

Binds to `127.0.0.1:8787` by default — **`/v1/*` has no authentication at all**, so exposing it on `0.0.0.0` lets anyone on your LAN spend your subscription.

---

## Core capabilities

<table>
<tr><td width="50%" valign="top">

**One endpoint, three protocols**

`/v1/chat/completions` (OpenAI), `/v1/responses` (Codex CLI),
`/v1/messages` (Claude Code). The same model can be reached through any
of them; each channel converts the response back into whatever shape the
client asked for.

</td><td width="50%" valign="top">

**Multi-account failover**

Most subscription channels take several accounts and rotate them in login
order. Account-level errors (401 expired credentials / 429 quota exhausted)
cool the current account down and move to the next. The admin UI adds
remaining-credit-weighted load balancing, sticky session rotation, pinning,
renaming and pausing.

</td></tr>
<tr><td valign="top">

**Model order (candidate failover)**

Use the ✎ icon on an order card to set a browser-local label; clear it to reset. The card header's `⧉` copies the key and `🧪` tests the candidate channels — pin / rename / copy / test are one consistent icon-button set. Requests and copying still use the original model key.

Attach a list of candidate channels to a bare model name and they are tried
in order until one succeeds. Failover only happens before the stream is
written (otherwise upstream bills twice); local DNS failures never trigger
a cooldown; machine-level flapping cools for just 30 seconds. A candidate
that cannot fit the request's context is skipped (or, if none can, the
request gets a `400 context_length_exceeded` to compact) instead of having
history silently truncated. The 24-hour usage panel separates requests, dispatches, observed sends and cache reads. Per-model input caps are opt-in. Request logs show skipped candidates, estimates and input budgets. See [models.md](docs/models.md).

</td><td valign="top">

**Quota / check-in / expiry alerts**

Automatic daily check-in plus a 35-day calendar with per-day detail.
Expiry (credits that are lost) and reset (the billing cycle) are two
separate fields and never get confused; expiring-within-7-days and
low-balance are two alert tiers, with thresholds evaluated per unit
(credits vs. non-credits). In quota card headers, you can click the routing switch labels
and use unified icon + tooltip buttons for account import, add, and refresh actions.
AGY Safe shows the official 5-hour quota by model group and profile, separately from per-request credits. See [ui.md](docs/ui.md).

</td></tr>
<tr><td valign="top">

**Real charges vs. estimates, shown separately**

Upstream-reported charges render solid; local estimates render as `≈` at
45% opacity; channels with no credit concept render `—` — **we don't invent
multipliers**. DuMate can be reconciled line by line against the upstream
bill (strictly one-to-one, ties never broken).

</td><td valign="top">

**Desensitization & context compression**

`--desensitize`: zero-width spaces inside sensitive terms; for CodeBuddy's
client fingerprints that upstream hard-rejects (Claude Code / Codex / dsh),
the whole block is **replaced** with a behavioral contract summary —
zero-width spaces don't survive that channel's validation, so replacement
is the only path that works. `--optimize-context`: compresses long
histories, large schemas and oversized tool output.

</td></tr>
</table>

---

## Connecting clients

| Client | Config |
|---|---|
| Codex CLI | `~/.codex/config.toml` → `wire_api = "responses"` |
| Claude Code / CC Switch | `base_url` = `http://127.0.0.1:8787/v1/messages` |
| OpenCode / Grok CLI / Oh My Pi | `baseURL: http://127.0.0.1:8787/v1`, `apiKey: noop` |

Every client hits the same endpoint; leave the API key empty and set `model`
to any id from `/v1/models`.
**Full config examples in [docs/clients.md](docs/clients.md)**.

> Don't know the model name? Every model row in the admin UI has a copy
> button, and what it copies is the **channel-prefixed** string
> (`trae/gpt-6`, `ark/ds-flash`) — exactly what the client's `model` field wants.

---

## Docs

| Doc | Contents |
|---|---|
| **[docs/README.md](docs/README.md)** | **Docs index** — start here |
| [architecture.md](docs/architecture.md) | Overall architecture and invariants |
| [models.md](docs/models.md) | Model catalog, routing rules, candidate failover, credit semantics |
| [cli.md](docs/cli.md) | `buddy` / `proxy.sh` / command-line flags / env vars / state directory |
| [clients.md](docs/clients.md) | Per-client configuration |
| [ui.md](docs/ui.md) | Everything in the `/ui` admin interface |
| [docs/providers/](docs/providers/) | One page per channel (27) — **Chinese only** |

> The five top-level docs and the index are available in both languages
> (`X.md` English, `X_zh.md` Chinese). The 27 per-channel deep dives are
> currently Chinese-only; the [docs index](docs/README.md) summarizes what each
> channel is for so you can decide which page is worth opening.

---

## API endpoints

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/ui` | Admin UI (`/` 302-redirects here) |
| `GET` | `/ui/api/*` | Admin API (localhost only) |
| `GET` | `/health` | Service + auth status |
| `GET` | `/v1/models` | Model list |
| `POST` | `/v1/chat/completions` | OpenAI chat (tools + streaming) |
| `POST` | `/v1/responses` | Responses API (Codex CLI) |
| `POST` | `/v1/messages` | Anthropic Messages (Claude Code) |
| `POST` | `/v1/tools/search` | Web search (always DeepSeek official) |
| `POST` | `/v1/tools/fetch` | Fetch a page as Markdown (always DeepSeek official) |
| `POST` | `/v1/audio/speech` | TTS speech synthesis (always MiniMax official, OpenAI-compatible) |
| `POST` | `/v1/audio/transcriptions` | ASR speech recognition (always MiniMax official, OpenAI-compatible) |
| `POST` | `/v1/images/generations` | Text-to-image (always MiniMax official, H3-Image / Highspeed) |
| `POST` | `/v1/images/edits` | Image editing with 1~16 reference images (always MiniMax official) |
| `POST` | `/v1/video_generations` | Create a video task (always MiniMax official, async, returns task_id) |
| `GET` | `/v1/video_generations/{task_id}` | Query video task status |
| `DELETE` | `/v1/video_generations/{task_id}` | Cancel a queued task / delete a finished task |

Endpoints authenticate with the local session; no extra token is needed.

> `/v1/tools/*` is the exception: every other endpoint routes by model name,
> these two take only a query/URL, and DeepSeek's API is **private** (OpenAI /
> Anthropic have no equivalent and no other channel implements it), so it is
> hardwired to the official endpoint. **Billed per successful request** (failures,
> empty results and timeouts are free — the current price is upstream's to
> change, see `tools_api.py`) — which is
> also why it is **deliberately uncached**: a cache would decouple the bill
> from real behavior.

> `/v1/audio/*` is likewise hardwired to MiniMax official and shares credentials
> with `providers/minimax.py`: `MINIMAX_API_KEY` or `~/.buddy-proxy/minimax_api_key`
> (no need to enable the `--minimax` channel).
> - `POST /v1/audio/speech`: OpenAI-style JSON `{"input", "voice", "model",
>   "response_format", "speed", "emotion", "voice_setting", "audio_setting"}` →
>   **raw binary audio** (`Content-Type` by format, plus `X-Buddy-Audio-Format`);
>   `response_format=base64_json` returns `{"audio", "format", "duration_ms"}`.
> - `POST /v1/audio/transcriptions`: multipart `file` + `model` + `response_format`
>   (json / verbose_json / srt / vtt) + `language` + `stream`; `json` returns
>   `{"text", "duration"}`, other formats pass through.
>
> Try it from the admin UI's "🎙️ 语音" tab: listen to TTS, upload audio to
> transcribe, and copy ready-made cURL / SDK snippets.

> `/v1/images/*` and `/v1/video_generations*` are likewise hardwired to MiniMax official
> and share the same `MINIMAX_API_KEY` / `minimax_api_key` (no need to enable the `--minimax`
> channel). `POST /v1/images/generations` takes `{"model", "prompt", "size" or
> "aspect_ratio"+"area", "n" 1~10, "response_format", "stream", "disable_prompt_enhanced"}`
> and returns `{"data":[{"url" or "error", "size", "revised_prompt"}]}` (per-image failures
> live in `data[].error`, overall HTTP 200); `/v1/images/edits` adds
> `images: [{"image_url"}...]`. `POST /v1/video_generations` takes a multimodal
> `content` array plus `duration` / `resolution` / `ratio` / `generate_audio` and returns
> `{"task_id"}`; poll `GET /v1/video_generations/{task_id}` for
> `status` queued / running / succeeded / failed / cancelled (`task.content.url` is the
> finished video), and `DELETE` cancels a queued task or removes a finished one.
> Other channels' image/video models (codex / antigravity / loomy / runninghub) still go
> through `/v1/chat/completions`, with media URLs in `message.images[]` or markdown.
>
> The admin UI's "🎬 视频生成" and "🖼️ 图片生成" tabs aggregate every media model in the
> gateway: pick a card to try it directly, video submissions are polled automatically and
> played in a `<video>` player, with copyable cURL snippets.

---

## Disclaimer

For study and research only. Respect each upstream service's terms of service;
you use this at your own risk.
