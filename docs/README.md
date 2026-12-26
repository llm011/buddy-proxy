# buddy-proxy documentation index

This directory holds every document that extends the main
[buddy-proxy](../README.md) README. The main README only covers how to get the
proxy running. **What makes each provider different, the pitfalls we hit along
the way, and the reasoning behind the design all live here.**

> The in-depth provider pages are currently Chinese-only. This English index
> covers what each provider is and why it exists, so you can decide which page
> is worth opening; expect to read the linked page in Chinese.

---

## Contents

```
docs/
├── README.md           ← this page (navigation)
├── architecture.md     ← overall architecture and invariants
├── models.md           ← model catalog, routing rules, candidate failover, credit accounting
├── cli.md              ← buddy / proxy.sh / CLI flags / environment variables / state directory
├── clients.md          ← Codex CLI, Claude Code, OpenCode, Grok, OMP integration
├── ui.md               ← everything in the /ui admin console
├── providers/          ← detail pages for the 28 providers
├── benchmarks/         ← measured performance and quota records
├── investigations/     ← incident reports and reverse-engineering investigations
└── assets/logos/       ← provider logos (vendored in-repo, never hot-linked)
```

---

## Basics

| Document | What it covers |
|---|---|
| [architecture.md](architecture.md) | The three protocol entry points, the provider abstraction, routing and failover, the state directory |
| [models.md](models.md) | Where the model catalog comes from, bare-name vs. prefixed routing, candidate failover, credit accounting |
| [cli.md](cli.md) | `buddy` / `proxy.sh` / CLI flags / environment variables / state directory |
| [clients.md](clients.md) | Codex CLI, Claude Code, OpenCode, Grok CLI, Oh My Pi integration |
| [ui.md](ui.md) | The `/ui` admin console: models, model ordering, check-in & quota, stats, request logs, reconciliation |

Every provider implements the same abstraction (`models()` / `ensure_auth()` /
`forward()` / `health()` / `has_model_capacity()` / `accepts_model()` /
`checkin_status()` / `checkin_claim()` / `quota()` / `refresh_models()`). They
differ only in the upstream protocol they speak and the credential chain they
use to authenticate.

---

## Providers (27)

### Subscription credits / free tier

| Provider | One-line summary | Details |
|---|---|---|
| CodeBuddy | The default provider. **Client identity is treated as a hard risk-control surface**; most of the work is identity sanitization plus a four-tier error taxonomy | [codebuddy.md](providers/codebuddy.md) [中文] |
| Trae | One channel split into three independent providers (CN / overseas / PAT); decrypts the IDE's local login state | [trae.md](providers/trae.md) [中文] |
| Qoder | The COSY signature **reimplemented from scratch in pure Python**, with no vendor wasm loaded | [qoder.md](providers/qoder.md) [中文] |
| Kimi | The template for the repo's failover structure, and the origin of `CooldownTracker` | [kimi.md](providers/kimi.md) [中文] |
| Antigravity | The provider with the **densest anti-ban practice**; a single OAuth flow unlocks three model families | [antigravity.md](providers/antigravity.md) [中文] |
| Gemini CLI | Fingerprints **matched byte-for-byte against the real local CLI**; interoperates with the gemini CLI in both directions | [gemini.md](providers/gemini.md) [中文] |
| Codex | The only provider whose upstream is not Chat Completions; ships its own two-way Responses projection | [codex.md](providers/codex.md) [中文] |
| GitHub Copilot | A three-endpoint × three-protocol egress matrix plus a tool-schema convergence layer | [copilot.md](providers/copilot.md) [中文] |
| CodeArts | The upstream offers nothing but encrypted SSE, so **the transport encryption stack is implemented in-house** (HMAC + ECDH + SM4-GCM) | [codearts.md](providers/codearts.md) [中文] |
| Comate | Pure-Python direct connection; no vendor Node plugin or wasm | [comate.md](providers/comate.md) [中文] |
| Kiro | The only provider whose upstream replies with **AWS EventStream binary frames** rather than SSE | [kiro.md](providers/kiro.md) [中文] |
| 小浣熊 Raccoon | **The heaviest anti-ban engineering**: a concurrency gate, a token budget, and a device ledger | [raccoon.md](providers/raccoon.md) [中文] |
| 豆包工作CDP (Doubao) | Reuses the app's bundled Chromium with **pure-stdlib CDP and zero dependencies**; no tool use | [doubao.md](providers/doubao.md) [中文] |
| 豆包工作 (DoubaoWork) | **Pure HTTP multi-model** + Cookie account pool, no CDP/browser; tools via text convention | [doubaowork.md](providers/doubaowork.md) |
| 百度搭子 DuMate | Connects straight to the desktop app's local OpenAI-compatible proxy, **no cloud token required** | [dumate.md](providers/dumate.md) [中文] |
| JoyCode | Reuses the local sidecar that the desktop client starts on its own (Responses API) | [joycode.md](providers/joycode.md) [中文] |
| 千问办公 QwenPC | Native dual protocol with no conversion; the credential architecture took three attempts to get right | [qwenpc.md](providers/qwenpc.md) [中文] |
| MiMo | A straight OpenAI passthrough; login only works through the official long-polling flow | [mimo.md](providers/mimo.md) [中文] |
| 书生·端砚 Inkstone | An Electron desktop agent with a **proprietary model-invocation protocol** (not OpenAI-compatible) | [inkstone.md](providers/inkstone.md) [中文] |
| Loomy | An Electron desktop agent built on OpenCode, speaking the standard OpenAI-compatible protocol | [loomy.md](providers/loomy.md) [中文] |

### Pay-as-you-go / official APIs

| Provider | One-line summary | Details |
|---|---|---|
| DeepSeek | **All three protocols pass through natively with no conversion**; prepaid balance, so there is no credit multiplier to speak of | [deepseek.md](providers/deepseek.md) [中文] |
| MiniMax | All three protocols pass through natively; Coding Plan quota is **percentage-only** (upstream reports no absolute denominator) | [minimax.md](providers/minimax.md) [中文] |
| 火山方舟 Ark | Model names and keys **never appear in code**; the whole model table comes from a local `ark.json` | [ark.md](providers/ark.md) [中文] |
| Google AI Studio | Defaults to the **half-price flex tier**, falling back to standard automatically when rejected | [aistudio.md](providers/aistudio.md) [中文] |
| ZCode | Zero-conversion anthropic; the openai endpoint **must carry the `/coding` prefix** | [zcode.md](providers/zcode.md) [中文] |
| GLM | Shares an origin with ZCode but the **credential chains are deliberately kept separate**: two keys, two plans | [glm.md](providers/glm.md) [中文] |
| ZCode Start Plan | Risk control demands a full set of identity fields; **miss one and you get 3012** | [zcode-start.md](providers/zcode-start.md) [中文] |

### Self-hosted / non-chat

| Provider | One-line summary | Details |
|---|---|---|
| YunToken | A passthrough to a self-hosted aggregation gateway; **the base URL deliberately has no hardcoded default** | [yuntoken.md](providers/yuntoken.md) [中文] |
| RunningHub | The only provider that **does not do chat**: image generation, video generation, workflow execution | [runninghub.md](providers/runninghub.md) [中文] |

---

## Benchmarks and investigations

| Document | What it covers |
|---|---|
| [benchmarks/antigravity-bench.md](benchmarks/antigravity-bench.md) | Measured quota and latency for each Antigravity model |
| [investigations/doubao-checkin.md](investigations/doubao-checkin.md) | Four rounds of debugging why Doubao check-in always returns `710010702` (includes captured packet archives) |
| [investigations/traepat-quota-attribution.md](investigations/traepat-quota-attribution.md) | The Trae PAT quota attribution problem |

---

## Maintenance conventions

- **Adding a provider**: one page at `docs/providers/<id>.md`, one logo at
  `docs/assets/logos/<id>.(svg|png)`, and one new row in the table on this page.
- **Logos are always vendored into the repo, never hot-linked.** External links
  rot, and GitHub's camo cache can leave images stuck "loading". For SVG, strip
  the root `width`/`height` and keep only `viewBox`; for PNG, normalize with
  `sips -z 64 64`.
- **Don't write volatile data (multipliers, unit prices, plan quotas) into the
  docs** — upstream changes them at will, so anything hardcoded here goes stale.
  The `credits` field of `/v1/models` is the runtime source of truth.
- Every "feature" listed on a provider page should trace back to a real incident
  or a round of measurements. Otherwise it isn't a feature — it's just a restatement
  of the code.
