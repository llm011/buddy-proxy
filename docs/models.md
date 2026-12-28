# Model Catalog and Routing

> Concrete model ids, rate multipliers and unit prices **never go into this document** — upstreams
> change them at any time, and hardcoding them here would only make the docs go stale.
> The runtime truth always lives in `GET /v1/models` and in the admin UI.

---

## Where the catalog comes from

| Source | Channels | Notes |
|---|---|---|
| Static table shipped with the package | CodeBuddy, Trae PAT | `src/buddy_proxy/web/models_config.json`; takes effect after a restart |
| Provided by the provider | Trae Work and others | Supplied by the provider's own configuration |
| Pulled from upstream live | Qoder / Kimi / Antigravity / DeepSeek / yuntoken | Triggered by "↻ Re-fetch" on the admin page; a successful non-empty result is persisted and survives restarts (see below) |
| Local private file | Volcengine Ark | `~/.buddy-proxy/ark.json` (endpoint ids **never enter the code**) |

### "↻ Re-fetch" results are persisted (survive a restart)

For a channel that supports refresh, a successful non-empty "↻ Re-fetch" on the admin Models
page is written to `~/.buddy-proxy/refreshed_models.json` (next to `settings.json`, keyed by
provider id, storing `updated_at` and the public model entries). At startup the snapshot is
restored per provider, so after a restart `/v1/models` and the admin page still show the
refreshed list instead of falling back to the static table.

- Refresh failure or empty result → **nothing is written**, the last good snapshot stays;
- Before every write the existing file is copied to `refreshed_models.json.bak-<timestamp>` and
  the live file is replaced atomically; **only the 2 newest backups are kept** (older ones are
  pruned; the live file itself is never treated as a backup);
- A corrupt snapshot is treated as "no snapshot" with a warning and the static table is used —
  the process does not crash.

Implementation: `src/buddy_proxy/core/model_snapshot.py`, the admin refresh endpoint in
`src/buddy_proxy/web/ui/models_api.py` (`/ui/api/models/refresh`), startup restore in
`src/buddy_proxy/__main__.py`.

`GET /v1/models` returns an OpenAI-compatible model list, plus per-model metadata: the context
window, the credit multiplier (`credits`), and the input modality / whether images are supported.
Media models also carry `type` (`image` / `video`); plain chat models omit it.
A model hidden from the admin page disappears **consistently** from `/v1/models`, from the admin
page catalog, and from the model-order candidates — but an explicit `<channel>/<model>` request
still reaches it.

---

## Routing rules

1. **Explicit prefix**: `codebuddy/glm-5.3`, `trae/gpt-6` — hits that channel directly. This is the most deterministic option.
2. **Bare model name**: matched against channels in registration order; the first channel that declares it wins.
3. **No match at all**: falls through to `--default-provider` (default `codebuddy`).

### Yielding on name collisions (a safety design, not a preference about ordering)

Aggregator / gateway channels (official DeepSeek, yuntoken, qwenpc) set `route_priority = 50`, so
when a bare name collides they **yield to the native channel**. The reason is safety, not aesthetics:

> Adding a `--deepseek` switch should **not** silently redirect traffic that was running on a free
> subscription quota to a per-token official API.

To reach them explicitly, write the full prefix: `deepseek/deepseek-v4-pro`.

---

## Model order (candidate failover)

Use the ✎ icon on an order card to set a browser-local label; clear it to reset. The card header's `⧉` copies the key and `🧪` tests the candidate channels — pin / rename / copy / test are one consistent icon-button set. Requests and copying still use the original model key.

The "Model order" page in the admin UI lets you attach a list of candidate channels to **one bare
model name**. Requests try them top to bottom:

| Situation | Handling |
|---|---|
| The channel fails **before anything is written to the client** | Move to the next candidate; the failed one cools down for 5 minutes (escalating to 1 hour after repeated failures) |
| **Local DNS resolution failure** | Move to the next candidate, but **no cooldown** — this is your machine's problem, not upstream's |
| ≥2 channels fail on the same model within 60 seconds | Treated as machine-level jitter: cooldown is only **30 seconds** and never escalates |
| Upstream `400 + code 11128` (risk control rejected the client) | The **entire channel** cools down for 5 minutes and is skipped (the admin page shows ⛔ channel banned) |
| A 400 "unknown model" thrown by the proxy itself | Move to the next candidate — one channel's stale catalog should not lock down the whole alias |
| Upstream **rejects for context overflow / per-message char limit** (`context_length_exceeded`, Trae `4026`, Doubao `613020001`) | Fail over to the next candidate — **not truncated, no cooldown**; only when every dispatched candidate overflows does the proxy return `400 context_length_exceeded` |
| **The stream has already been written out** | **No failover** — upstream would bill you twice |
| The candidate is disabled / outside its time window | Skipped; when none are available, the 502 names the reason and points at /ui |

Only network-class failures (transport errors, 5xx) take part in the "machine-level jitter"
determination. A 429 is upstream's own state: two channels returning 429 at the same time still
take the full cooldown as usual.

### Context overflow: let the client compact, don't truncate behind its back

Some clients (Codex, for one) manage their own history against the context window declared by
`/v1/models` and decide when to compact. If the proxy then silently truncates history to fit the
**actual candidate channel's** smaller window, the client only sees a reply cut off mid-way — it
never gets the "time to compact" signal (measured 2026-12-13: `gpt-6.x` on codex, declared
272000, silently lost a few turns around the ~238k mark).

For candidate routing:

- **`model_order` sequence**: **no local window-budget pre-skip and no silent truncation**.
  Declared windows differ across channels and some channels do not declare one; pre-skipping
  at `window × 0.88` would skip the first-choice channel (e.g. `doubaowork`) even when it
  could serve the request. The proxy sends the complete request to candidates in order and
  fails over only when an upstream **actually rejects** with an overflow error (including
  Doubao `613020001`, a per-message text limit of ~262,144 characters) before any bytes
  reach the client. Overflow **does not cool down** the candidate. Only when all dispatched
  candidates reject for overflow does the proxy return `400 context_length_exceeded`.
- **Explicit `<channel>/<model>` prefix** (client pinned one channel): still checks locally
  against the declared window × 0.88 and returns `400 context_length_exceeded` without
  calling upstream.
- **Overflow plus candidates skipped for another reason** (disabled / outside its time
  window / cooling down / channel banned): the 400 also names those candidates, because
  compacting alone would not fix them.
- **Bare-name auto match / fallback channel**: the client may not know the real window, so the
  original silent truncation stays (keep system + the newest message, drop whole middle turns).

The request log shows 24-hour session totals and alerts (200K per input, 5M per session, 3M/min or 30M/h per provider, 20 requests/min per session, three extra sends). Cache reads are included in input, not an invoice. Old records lack send counts and session identity. Optional `input_limits` map client model names (including prefixes, case insensitive) to estimated input caps. Above the cap, the gateway returns 400 before routing. Set zero in the UI to remove.

Only Raccoon, CodeBuddy and Trae currently supply calibration samples. Request logs show routing decisions, raw and adjusted estimates, input budgets and reported usage. A skipped candidate has no usage. Strict checks use in-memory calibration by provider, model, protocol and size. After 30 comparable samples and 10 validation requests, the adjustment is bounded to 0.90–1.50 × the raw estimate (95th percentile of actual/estimated × 1.10). An upstream overflow or underestimate stops downward adjustment. No extra probes are sent. Restarting resets samples.

Note: `input_limits` soft caps estimate input as JSON characters ÷ 3 (including tool schemas), which can differ several-fold from real prompt tokens. An overflow `400` never cools down a candidate — the request is too big, the channel is not broken.

---

## Model switches and time windows

- **Disabling** a `(channel, model)` pair → requests fail fast.
- **Time window** restrictions → for example, only allow it during `22:00–08:00` or `12:00–14:00`.
- **Hidden** → removed from the catalog and the selectors, but an explicit request still reaches it (one notch weaker than disabled).

All three are persisted in `~/.buddy-proxy/settings.json`.

---

## Credits

Rate multipliers and unit prices are **fetched from upstream live and never written into this
document**. `data[].credits` from `/v1/models` is the runtime truth.

The Credit column in the logs has three possible sources, and the UI **distinguishes them
explicitly**:

| Marker | Meaning |
|---|---|
| Solid number | The real charge reported by upstream (CodeBuddy, Qoder, DuMate after reconciliation) |
| `≈` / 45% opacity | Estimated locally as tokens × unit price — **not a bill** |
| `—` | The channel has no concept of credits (DeepSeek prepaid balance, yuntoken, etc.); we do not invent one |

> **Cached tokens are nearly free**: a measured request with 164k input tokens and a 99% cache hit
> rate cost 0.12 credits, while a 12k-input request with no cache cost 0.31 — a large input column
> does not mean a large bill.

DuMate is a special case: its per-response `usage` carries **no credits**, but the account does keep
a real, per-request consumption ledger (`records/usage`, with second-level timestamps). The logs
match entries 1:1 by timestamp (tolerance ≤5s). A matched row shows the **real charge**, not an
estimate; an unmatched row shows `—` — we never apportion the cost.
