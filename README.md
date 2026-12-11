# <img src="src/buddy_proxy/web/static/favicon.svg" width="28" height="28" align="absmiddle" /> buddy-proxy

> A local multi-provider model gateway: it turns the subscription quotas of AI IDEs / coding clients (CodeBuddy, Trae, Qoder, Gemini, Antigravity…) into standard **OpenAI Chat Completions**, **Responses**, and **Anthropic Messages** protocols — so you can plug those models into Codex CLI, Claude Code / CC Switch, OpenCode, Grok, Oh My Pi and any OpenAI-compatible client. One endpoint, routed by model name.

> **中文文档见 [README_zh.md](README_zh.md).**

---

## Features

- **Multi-provider** — besides CodeBuddy, built-in **Trae** (decrypts the Trae IDE login, connects straight to the underlying models), **ZCode** (Zhipu GLM), **GLM official** (BigModel Coding Plan key — same upstream as ZCode, independent credentials), **Volcengine Ark** (models/endpoints from a local `ark.json`, never in code; Responses first with automatic chat fallback; all three protocols, including Claude Code over `/v1/messages`), **Doubao** (pure-stdlib CDP into the Doubao desktop app), **DuMate** (Baidu 千帆 desktop app's local proxy — GLM / Qwen / Kimi), **Xiaomi MiMo** (API key, or reuses the MiMo Desktop Xiaomi-account login), **Qoder** (COSY signing reimplemented in pure Python — Qwen3.8 / GLM / Kimi), **Gemini** (Google OAuth, Code Assist free quota — its login state is kept in sync with the local `gemini` CLI) and **Antigravity** (Google Antigravity free quota — Gemini 3.x / Claude / GPT-OSS via one OAuth login, imports the local `agy` CLI login state), **GitHub Copilot** (reuses the Copilot subscription of GitHub accounts already logged in on this machine; premium request counts show up in the quota panel), plus **DeepSeek official** (the platform's own API — native OpenAI / Responses / Anthropic passthrough, live model catalog and account balance) and **yuntoken** (self-hosted OpenAI-compatible aggregation gateway — key and base URL come from local config, never from code); all listed by `/v1/models` and routed by model name
- **Multi-account failover** — most subscription channels (codebuddy / trae / qoder / kimi / codex / copilot / antigravity…) support multiple accounts: rotated in login order as primary/backup; account-level errors (401 expired credentials / 429 quota exhausted) cool the current account down and switch to the next automatically. Per-account quota, check-in, rename / reorder / delete are all managed in the admin UI; 📌 置顶 moves an account directly to priority #1, and icon buttons use immediate styled tooltips instead of delayed native `title` hints. Quota account cards share a compact `▲ ▼ …` toolbar; pinning, rename, pause/resume, delete, and supported channel-specific actions live in the same keyboard-accessible text dropdown. CodeBuddy CN/global cards show account type beside the name: `普通号` for non-subscribers, or paid subscription with its expiry date; quota-pack names remain in the quota details
- **CodeArts Agent (Huawei Cloud)** — run `buddy login codearts` for browser OAuth, or import the desktop session from the quota card. Repeat to add accounts; re-importing the same account updates it. Includes dynamic models, history and tools, all three protocols, per-account credit quota, and daily check-in. Logged credits are **estimates** calculated from catalog prices and token usage, not official debit records. Enable with `--codearts` (or `CODEARTS_ENABLED=1`)
- **Protocol conversion** — `/v1/chat/completions` (OpenAI), `/v1/responses` (Codex CLI), `/v1/messages` (Anthropic / Claude Code)
- **Web search & fetch tools** — `POST /v1/tools/search` (ranked web results) and `POST /v1/tools/fetch` (page → Markdown). These are **DeepSeek-only private endpoints** (no OpenAI/Anthropic equivalent, and no other channel implements them), so both are pinned to `https://api.deepseek.com/v1/tools/*` and reuse the same key as the DeepSeek channel. Billed per successful request ($0.75 / 1000), not per token — hence deliberately **not cached**
- **Admin UI** — built-in web console at `/ui`: browse models grouped by provider, one-click "set as default model", one-click test per model (sends a "hi"), a per-model copy button that puts the **provider-prefixed** name (`trae/gpt-6`, `ark/ds-flash`) on the clipboard — the exact string a client's `model` field takes — and per-model request stats with charts. Providers backed by a reliable upstream catalog (Qoder / QoderIntl / Kimi / Antigravity) can refresh their model list in place. Any model can be hidden from catalogs and selectors without disabling direct requests, then restored from the “Hidden” manager; disabling remains the separate hard-rejection control. The model-order page supports 📌 pinning frequently used cards to the top (most recently pinned first); this is a persisted display preference only and never changes the upstream failover order. Loads lazily per tab, so the first paint never waits on the slowest endpoint (the request log). The benefits `fast=1` snapshot also returns cached check-in/quota data across a rotation boundary without waiting for upstream; it refreshes in the background, while ordinary snapshots still wait for the new state at that boundary
- **Model list** — `/v1/models` returns an OpenAI-compatible model list plus rich per-model metadata (context window, credits, input modalities / image support); locally hidden models are omitted consistently from this endpoint, the admin catalog, and model-order candidates. In the admin model table, double-click a model row to toggle a light highlight; this selection is memory-only and clears on browser refresh
- **Desensitization** (`--desensitize`) — inserts zero-width spaces into compliance terms inside system messages to avoid backend false-blocking by keyword review. Harness-identity templates are handled differently: when a system prompt carries a client fingerprint CodeBuddy hard-rejects on the wire (Claude Code, Codex, and **DeepSeek Harness** / dsh), it is replaced wholesale with a short behavioral-contract summary. Zero-width spaces do **not** get past CodeBuddy's channel verification (`11128 Illegal API invocation from an unapproved channel`), so whole-prompt replacement is the only working path there
- **Message compression** (`--optimize-context`) — compresses long histories / large schemas / oversized tool output for `/v1/responses`, cutting token usage dramatically
- **Tool calls** — full function calling support with automatic filtering of invalid tool definitions; `tool_choice` is normalized across both OpenAI and Anthropic shapes so it never reaches the upstream as an object
- **DSML parsing** — detects and converts DeepSeek Markup Language tool calls
- **Reasoning separation** — Trae non-stream Chat Completions preserve upstream reasoning in `message.reasoning_content`, never in answer text; reasoning-only and tool-call responses retain it for compatible clients. This does not enable thinking or guarantee every upstream returns reasoning. Trae native history conversion currently does not forward input `reasoning_content`; preserving it in responses or receiving a multi-turn 200 does not prove reasoning was replayed to Trae, nor satisfy DeepSeek official's strict reasoning-replay acceptance. Both Trae transports preserve upstream usage extensions and explicit cache zeros; absent cache evidence stays absent, with no cache/credit estimation changes.
- **Streaming** — SSE output with idle / total-duration timeout protection
- **Both wire protocols** — OpenAI (`/v1/chat/completions`) and Anthropic (`/v1/messages`, i.e. Claude Code) over the same models; each provider converts responses back to whichever protocol the client asked for

---

## Install & run

The proxy is a plain Python package under `src/`. Install its dependencies with [uv](https://docs.astral.sh/uv/), then use the `buddy` shell command for daily operation:

```bash
uv sync
./buddy install            # one-time: install the buddy command on PATH
buddy start                # start the proxy and open the admin UI
```

Dependencies include `python-multipart` for admin file uploads. After pulling dependency changes, run `uv sync` before restarting (or use `buddy update`); `buddy restart` alone does not install packages.

If you have not installed the wrapper yet, run it from the repository as `./buddy start`.
Use `buddy login <provider>` for upstream sign-in; `buddy` is a repository script, not a
Python console command supplied by `uv sync`. `buddy start` uses the repository's configured default providers; do not append provider flags as if `buddy` were the Python module CLI.

The first run creates the state directory `~/.buddy-proxy/` (mode `0700`; override with
`BUDDY_PROXY_STATE_DIR`). Everything machine-local lives there: `settings.json` (default
model, disabled/hidden models, disabled providers, per-provider load-balance switches, model time windows), the Trae Work credential `trae_work.json`,
the PAT token cache `trae_pat_token.json`, the cached MiMo token/serviceToken state,
the yuntoken gateway key/base URL (`yuntoken_api_key` / `yuntoken.json`), and
the client-name map `buddy_client_names.json`. It holds credentials — keep it out of
backups and version control. Startup prints the resolved path as `[State] ...`.

### The `buddy` command (recommended)

`buddy` is the day-to-day entry point: one command starts the proxy and opens the admin UI. It can also register the proxy as a macOS launchd service (auto-start at login, automatic restart on crash).

```bash
# Before installation, use ./buddy from the repository directory.
./buddy install            # one-time: put buddy on PATH

# After installation, use buddy from any directory.
buddy start                # start (if not running) and open http://127.0.0.1:8787/ui
buddy stop / restart / status / logs
buddy login [provider]     # upstream login/check (codebuddy(=workbuddy, =codebuddyintl global)/trae(=traeintl global)/zcode/glm/ark/doubao/dumate/qwenpc/mimo/qoder(=qoderintl global)/gemini/antigravity/kimi/raccoon/codex/copilot/deepseek/yuntoken/kiro/loomy/codearts)
                           # trae/qoder/codebuddy accept --region cn|global (accounts differ per region); other providers ignore it
                           # traeintl/qoderintl/codebuddyintl are login aliases meaning --region global; logging in a global account also enables the
                           # traeintl/qoderintl/codebuddyintl channels — separate quota cards in the UI
buddy usage                # per-channel / per-account plan, remaining quota, reset & expiry
buddy logs                 # request stats: success rate, latency p50/p95, TTFT, tokens, cache, credits
buddy doctor               # health check: service / settings / channels / metrics / disk
buddy ui                   # just open the admin UI (starts the proxy if needed)
buddy update               # update to the latest code (git pull -> uv sync -> restart)

# register as a system service (launchd)
buddy service install      # start/stop/restart now route through launchctl
buddy service status
buddy service uninstall
```

- When the service is installed, `buddy start/stop/restart` automatically use `launchctl`; otherwise they fall back to `proxy.sh`'s pid management.
- Env vars `PROXY_HOST` (default `127.0.0.1`, loopback only), `PROXY_PORT` (default `8787`) and `PROXY_EXTRA_ARGS` apply to both `start` and `service install`. The `/v1/*` proxy endpoints carry **no authentication**, so the default binds loopback; exposing them on `0.0.0.0` lets anyone on your LAN spend your subscription quota — pass `-H 0.0.0.0` explicitly only behind a firewall or an authenticating reverse proxy.
- `buddy usage` / `buddy logs` / `buddy doctor` are local tools for the running proxy. Details below.
- **qwenpc (QwenWorkCN)**: install QwenWorkCN and sign in inside the app, then run `buddy login qwenpc` to reuse its desktop session; no separate `websocket-client` installation is needed. When a debug port is required, the tool requests an app quit and relaunches through macOS LaunchServices, preserving the normal GUI login-storage context. Confirm the app's quit prompt and retry if necessary. Run the login command again when the OAuth JWT expires.
- **Per-provider outbound proxy**: upstream requests use direct connections by default. Antigravity / Gemini calls Google services and usually needs a local proxy on restricted networks: `buddy proxy antigravity 127.0.0.1:7890 && buddy restart`. This affects only the selected provider, not domestic providers. Run `buddy proxy` to inspect the configuration or `buddy proxy antigravity direct` to restore direct access. Use the port your proxy application actually listens on.

### Usage / logs / doctor from the terminal

The admin UI is not always the right place to look. These three subcommands answer the questions you ask *outside* the UI — "how much is left on each account", "was that batch slow", "why did the proxy not start".

```bash
buddy usage                       # every channel → every account: plan items, remaining, reset, expiry
buddy usage -p trae -p qoder      # only these channels (ids from `buddy usage --list-providers`)
buddy usage -a '#2'               # only account #2 (the `#N` printed by `buddy usage`)
buddy usage --refresh kimi        # force a real upstream quota refresh (default reads the panel cache)
buddy usage --json                # full structured view for scripts
```

- Data comes from the running proxy's `/ui/api/benefits` panel cache, **merged with local account state** (`failover.accounts_status()`): quota rows show remaining / total / used% / reset / expiry per item, while cooldown and "credential expires in < 24h" only exist locally — an account cooling down after a 429 still shows 80% left and looks fine if you read quota alone.
- If the proxy is **not running**, `buddy usage` still lists the locally known accounts (read-only, no network) and tells you to `buddy start` for quota.
- Exit code: `0` all fine, `2` something needs attention (expiry within the urgent window, or a low-balance warning), `1` execution failure. Handy for `buddy usage -p trae || notify`.

```bash
buddy logs                        # stats over all history: totals, success rate, p50/p90/p95/p99, TTFT, tokens + cache hit, credits
buddy logs --today                # or --days 3 / --start 2026-11-01 --end 2026-11-07
buddy logs -p codebuddy -m claude-sonnet-4-5
buddy logs -a '#2' -n 50          # last 50 requests of one account
buddy logs --csv > logs.csv       # every filtered row, machine readable
buddy logs --json                 # same numbers as the text view
buddy logs --raw                  # plain `tail -f` of the service log (old behaviour)
buddy logs -f                     # live: replay the last 20 requests, then stream new ones (Ctrl-C to stop)
buddy logs -f -p antigravity -a '#2' -n 0   # only new requests of one account, no replay
```

- Sources are the on-disk `metrics.jsonl` plus its per-day archives, i.e. the same rows as `/ui/api/logs` — so history is available **even when the proxy is down**, which is exactly when you need it.
- `-f/--follow` tails the **request records** (`metrics.jsonl`) rather than the service event log, because only those carry provider/model/client/account. `-p/-m/-c/-a` (and `--days` / `--today` / `--start` / `--end` for the replay) are applied with the same predicate as the stats view; `-n` is how many rows to replay first (`-n 0` = only new ones), `--json` prints one JSON object per line. The output is a fixed-width table (header plus rule, same column order as the `buddy logs` detail view); each row shows **TTFT (first-token time)**, duration, in/out tokens and **credit** (`★` = estimated from token pricing rather than billed upstream); rows without that data show `—` instead of `0`. It follows the current inode (so a rotated file's tail is still drained) and exits 130 on Ctrl-C; `--csv` is rejected with `-f`. Plain service log tail stays `buddy logs --raw`.
- `-p/-m/-c/-a` are exact matches; `-a '#2'` also matches rows where the account was recorded without the `#`. Stats and the request list share one filter, so the numbers always match the rows.
- The per-account table only shows a channel column when the same id appears under several channels, and folds long UUIDs — the point is to spot one bad account, not to dump 36-char ids.

```bash
buddy doctor                      # service / settings files / channel accounts / metrics file / disk
buddy doctor --json
```

- Exit code is non-zero when the proxy is not listening or any `settings.json` fails to parse — a broken settings file is silently ignored by the service (all your toggles fall back to defaults), so this is the only place you will see it.
- It uses the same metrics directory derivation as `buddy logs`, so "metrics file" always means the file the service actually writes.
- `buddy update` runs `git pull --ff-only` in the repo it was installed from, then `uv sync`, then restarts the service. It **refuses to run when tracked files have uncommitted changes** — it will not stash, merge or otherwise touch work in progress, so a half-finished edit can never be silently overwritten. Untracked scratch files and directories are ignored, matching the web update button's precheck; if one collides with a file added upstream, git refuses the pull and reports the collision. A refusal for tracked changes prints the offending files and suggests `git stash` (or committing them). `--ff-only` means a diverged branch fails loudly instead of creating a surprise merge commit — the failure message quotes git's own wording (`Not possible to fast-forward` vs `Could not read from remote`) so you can tell a diverged branch from an unreachable remote. If `uv sync` fails the service is left running rather than restarted onto broken dependencies. Running it on an already-current checkout is harmless: it just re-syncs dependencies and restarts.

### The `proxy.sh` management script

`buddy` calls `proxy.sh` internally; you can drive it directly for finer control:

```bash
./proxy.sh start          # background start, returns immediately
./proxy.sh stop           # stop the running instance
./proxy.sh restart        # restart (with the same args)
./proxy.sh status         # show PID and listening address
./proxy.sh logs           # tail -F the log file
./proxy.sh ui             # ensure it's running, then open the admin UI
./proxy.sh login codebuddy  # upstream login (also: trae / zcode / doubao / mimo / qoder)

# customize host / port / args
./proxy.sh start -p 9000 -H 0.0.0.0
PROXY_PORT=9000 PROXY_EXTRA_ARGS="--desensitize --optimize-context" ./proxy.sh start
```

The script:
- Detects `.venv/bin/python` automatically (preferring the project venv).
- Uses `nohup ... &` so `start` returns immediately — terminal is **not** blocked.
- Writes the PID to `logs/proxy.pid` and startup output to `logs/proxy.sh.log`; app logs rotate daily (`logs/proxy.log` + `logs/buddy-proxy.jsonl`, 30 days kept).
- Serializes the entire `start` / `stop` / `restart` lifecycle (and `ui` startup) using Python's kernel file lock, including concurrent calls through repository path aliases. The lock is repository-wide because the PID file is shared across ports; macOS needs no `flock` command. Background children do not retain the lock, and a failed startup only removes its own PID.
- Stops cleanly with `kill`; falls back to `kill -9` after 45s if the process doesn't exit.

---

## Models

The static catalog in `src/buddy_proxy/web/models_config.json` contains **52 CodeBuddy and Trae PAT entries** and is served without a remote dependency. Other provider catalogs, including Trae Work, are supplied by their providers. The tables below list CodeBuddy and Trae Work models; the Trae Work domestic catalog is defined in `src/buddy_proxy/trae/config.py`. `GET /v1/models` → `data[].credits` / `models[].credits` exposes the multiplier:

**CodeBuddy channel** (20) — bare model ids, no prefix:

| id | name | credits |
|---|---|---|
| `auto` | Auto (fast / balanced / ultimate → 0.21 / 0.65 / 1.20) | dynamic |
| `default` | Default | x2.20 |
| `glm-5.3` | GLM-5.3 | x0.79 |
| `glm-5.3-flash` | GLM-5.3-Flash | x0.06 |
| `glm-5.3-flashx` | GLM-5.3-FlashX | x0.14 |
| `glm-5.2` | GLM-5.2 (夜间折扣) | x0.79 |
| `glm-5.1` | GLM-5.1 | x0.79 |
| `glm-5v-turbo` | GLM-5v-Turbo (vision) | x0.71 |
| `hy3` | Hy3 (限时免费) | x0.00 |
| `hy4` | Hy4 | x0.00 |
| `hy4free` | hy4-free | x0.00 |
| `minimax-m3` | MiniMax-M3 | x0.25 |
| `kimi-k3` | Kimi-K3 | x1.62 |
| `kimi-k3.1-pro-highspeed` | Kimi-K3.1-Pro-Highspeed | x1.56 |
| `kimi-k2.8-preview` | Kimi-K2.8-Preview | x0.77 |
| `kimi-k2.7` | Kimi-K2.7-Code | x0.57 |
| `kimi-k2.6` | Kimi-K2.6 | x0.52 |
| `deepseek-v4.1-flash` | Deepseek-V4.1-Flash | x0.11 |
| `space-bunny` | Space-Bunny | x0.03 |
| `deepseek-v4-flash` | Deepseek-V4-Flash | x0.17 |
| `deepseek-v4-pro` | Deepseek-V4-Pro | x0.51 |

> Note on `glm-*`: the bare name resolves to whichever channel claims it first in registration order (**zcode**, which serves `glm-5.3` / `glm-5.3-flash`). For `glm-5.3-flashx` the zcode subscription reports `1311 当前订阅套餐暂未开放GLM-5.3-FlashX权限` while **CodeBuddy serves it fine** — so use the explicit `codebuddy/glm-5.3-flashx` prefix for that one. The official **`glm/`** channel (below) shares the same upstream and model table; use its explicit prefix to route a request over the official plan's key.

**Trae Work channel** (14 domestic models listed; IDs are lowercase). Credit multipliers are the current
catalog values, re-priced 2026-11-17 from the client's "model multiplier" panel and CN `get_detail_param`
(`glm-5.3` 0.78, `doubao-seed-2.1-turbo` 0.10, `doubao-seed-code` 0.03; the same update added
`qwen4-max` at `x0.69`, which like `qwen3.8-flash` shows a membership-tier grey lock and returns `1005`
on local CN accounts — the multiplier is recorded as published and actual availability is reported by
the upstream per account):

| id | credits |
|---|---|
| `glm-5.3` | x0.78 |
| `glm-5.3-flash` | x0.08 |
| `glm-5.3-flashx` | x0.31 |
| `deepseek-v4.1-flash` | x0.06 |
| `doubao-seed-evolving` | x0.80 |
| `doubao-seed-2.1-pro` | x0.80 |
| `qwen4-max` | x0.69 |
| `doubao-seed-2.1-turbo` | x0.10 |
| `step-5` | x0.48 |
| `doubao-seed-code` | x0.03 |
| `mimo-v2.6-flash` | x0.06 |
| `mimo-v2.6-pro` | x0.15 |
| `kimi-k3.1-pro` | x1.20 |
| `minimax-m3.1-flash` | x0.09 |

**Generation convergence**: once a family has a newer generation in the catalog, the older one stops
being listed in `/v1/models` but stays callable by its explicit name (`trae/<old-id>`). The list above
retires `glm-5.1` / `glm-5.2` (behind `glm-5.3`), `minimax-m3` (behind `minimax-m3.1-flash`),
`kimi-k3` (behind `kimi-k3.1-pro`), `qwen-3.7-plus` / `qwen3.8-max` / `qwen3.8-flash` (behind
`qwen4-max`), and `deepseek-v4-pro` plus `deepseek-v4-flash-official` / `deepseek-v4-pro-official`
(behind `deepseek-v4.1-flash`). Their multipliers stay in the static table so old configs keep working.
Names with no parseable generation (e.g. `doubao-seed-*`, `mimo-*`) never converge and are always listed.

`kimi-k3.1-pro` carries a "membership tier insufficient" grey lock in the client panel and returns
`1005` on both CN accounts tested here — the name and multiplier are recorded as published, and actual
availability is reported honestly by the upstream per account.

**"↻ Refresh" pulls the real catalog**: the CN gateway's `get_detail_param` returns the full candidate
catalog, each entry carrying `consumption_rate` (exactly what the client's "model multiplier" panel shows,
cross-checked row-by-row against a screenshot on 2026-10-25), the display name, context window, and image
support. Refreshing walks every account in the region and takes the union (cooldowns are not filtered), then
**copies `consumption_rate` back** as the multiplier into the in-process `DISCOVERED_CREDITS` (it never
overwrites the hand-verified static table, and a restart reverts to it). Names **not already known** in the
catalog get one minimal real request to verify serviceability first (the upstream accepting a name does not
mean it can serve it; anything rejected with 4001 is dropped), while existing models are never pinged one by
one.

The catalog order mirrors the upstream client's display order. The PAT provider remains available at `traepat/<model>` but its model table is intentionally omitted here. Edit `src/buddy_proxy/web/models_config.json` to add or tweak the static CodeBuddy / Trae PAT entries — changes take effect on restart.

First-time setup: install the `buddy` wrapper as described above, then start the proxy and sign in as needed:

```bash
buddy start
buddy login codebuddy
```

The proxy listens on `http://127.0.0.1:8787` by default; the admin UI lives at **http://127.0.0.1:8787/ui** — see [Admin UI](#admin-ui-ui) below.

## Quick check

```bash
curl http://127.0.0.1:8787/health      # service + auth status
curl http://127.0.0.1:8787/v1/models    # model list
```

## Admin UI (`/ui`)

Open <http://127.0.0.1:8787/ui> in a browser (or just run `buddy start` / `buddy ui`):

- **New-version notice** — when a newer release exists, a card appears in the bottom-right corner listing a few bullet points, with “知道了” (got it) and “不再提示” (don't tell me again). **Detection runs on the server; the browser never talks to GitHub.** A local background thread runs `git fetch origin main` every 5 minutes (measured 3–5s incremental) and the page only asks the local `/ui/api/release`. The repo is public, but GitHub is slow and unreliable from mainland China — having the browser poll the GitHub API would stall, need CORS handling, and require a token for private forks. So the whole detection chain stays local. A failed `fetch` (offline / firewall / expired credentials) simply means “nothing detected this round”; it **never reports a phantom update**. “Don't tell me again” is keyed by **version** in localStorage, so muting 2.0.5 still lets 2.0.6 through (a boolean would silence it forever), and it also stops the polling.
- **Automatic releases** — every merge into `main` makes CI bump the patch digit in `pyproject.toml`, sync `uv.lock`, commit it back, tag `v<version>`, and generate Release Notes from the commit titles. To cut a major/minor instead, just change `version` in `pyproject.toml` (or run `uv version --bump minor` locally) and merge — CI keeps incrementing the patch on top of whatever you set. An existing tag with the same name is skipped, so one version is never released twice.

- **Default model** — models are grouped by provider; click "Set as default" (设为默认) on any model to make it the proxy default. Client requests **without a `model` field** are routed to it automatically. Settings persist in `~/.buddy-proxy/settings.json` (override via `BUDDY_PROXY_SETTINGS`) and survive restarts; `--default-model zcode/glm-5.3` seeds the initial value (an existing settings file wins).
- **Model search** — a live search box sits above the models list: typing instantly filters providers and models by provider id/name or model id/name (case-insensitive, whitespace-trimmed, purely client-side — no request is made). A provider hit keeps that provider's whole table, a model hit keeps only the matching rows, and providers with no hits drop out entirely. While a query is active, matched groups are force-expanded and the expand/collapse-all buttons are disabled; clearing the box (✕ or Esc) restores your exact expand/collapse layout. Searching never touches the persisted collapse preference (`bp-collapsed` in localStorage), and the query survives the 30s auto-refresh re-render.
- **Provider on/off switch** — provider switches are available both in each model-group header and in the settings dialog at the far right of the top bar, with navigation between the status and settings controls. On the first upgrade only CodeBuddy / Trae are enabled; an existing `disabled_providers` setting keeps its previous selection. Turning a provider off rejects its calls with 403 (`provider_disabled`), skips startup authentication and quota/check-in queries, removes its models from `/v1/models`, hides its quota cards and alerts, and greys out its model-order rows. Account and model configuration stays intact so the switch can simply be turned back on. `codebuddy` is the default fallback channel and cannot be disabled. The RunningHub tab has a separate local display preference in the same dialog: hidden by default, without affecting its API. Provider state persists in `settings.json` as `disabled_providers`. Switching a provider from any tab refreshes both the model and quota snapshots, so the model-order page does not retain a stale “通道已停用” badge after re-enabling it.
- **Load balancing (opt-in, per provider)** — multi-account providers (codebuddy, qoder, trae, kimi, codex, copilot, antigravity, kiro) keep their fixed primary/backup order by default. A "负载均衡" checkbox in the provider's quota card header (shown only when the provider has more than one account) switches it to weighted-random ordering by **remaining credits**: accounts with more quota are tried first more often. It only reorders accounts that already passed the cooldown/region/per-model filters, so turning it off restores the old order exactly, and failover still walks the rest of the list on 429/403. Weights come from an in-process quota reading (never queried on the request path); an account with no fresh reading gets a small floor weight, and when no account has a reading the order is uniformly random. Readings are refreshed by the quota panel and, while any switch is on, by a background warm-up every 10 minutes. Persisted in `settings.json` as `load_balance` (list of provider ids); the UI writes it incrementally via `POST /ui/api/settings` with `{"load_balance": {"<provider>": true}}`.
- **Catalog refresh and hiding** — providers with a live catalog capability (currently Qoder, Kimi and Antigravity) expose “↻ 重新拉取” in the group header. A refresh queries every account (including accounts temporarily excluded from chat failover by cooldown), unions successful results and atomically updates that provider's in-memory catalog. A partially successful round may add models but retains the previous ids because a failed account could be their sole source; removals are confirmed only after every account responds successfully. If every account fails, the last good catalog stays active. For Antigravity the upstream `fetchAvailableModels` list is treated as untrusted input, not ground truth: it still advertises deprecated families (`gemini-2.5-*`, `gemini-3-flash*`, `gemini-3.1-flash*`, `gemini-3.5-*`), so the `blocked_prefixes` list in `models.json` drops them on discovery (gross prefixes stay gross; `blocked_prefix_exceptions` exempts exact base names such as the image model `gemini-3.1-flash-image`), while genuinely new models (not on the list) are still picked up; and it omits premium curated models (`gemini-3.1-pro` / `gemini-3.6-flash`, visible in the IDE and routable but never returned by the catalog endpoint), so every `verified: true` entry is pinned and can never be dropped by a refresh. “隐藏” is deliberately weaker than disable: it removes a model from the models tab, selectors and both arrays returned by `/v1/models`, but an explicit `provider/model` request remains callable. Hidden keys persist in `settings.json` as `hidden_models` and can be restored from the “已隐藏” dialog even after the upstream removes the model.
- **Request-log reconciliation** — the “🧾 对账” button next to “↻ 刷新” lets you tick a provider + account and reconcile **every record** in the selected date range against the upstream's per-request consumption ledger. Only **strict one-to-one** evidence flips a row from estimate to exact value: each row takes the nearest official entry within ±5 s, and that entry must in turn claim only this row (mutual nearest-neighbour). Equidistant ties are never resolved — picking one would be inventing a number. Rows with no matching entry, entries already claimed by another request, and ambiguous same-second clusters all keep their estimate and are listed with a reason. Failed requests are excluded (they produce no official charge, so claiming one would invent spend). Only DuMate takes this path today (its `records/usage` endpoint is a true per-request debit); CodeBuddy is already exact, and Trae / Raccoon ledgers are session/task-level and are deliberately **not** spread across individual requests. Reconciliation runs as a background job — closing the modal does not stop it, reopening resumes the same progress, progress/results persist in `metrics.jsonl.reconciliation-job.json`, and a job left running by a restarted process is reported as failed instead of spinning forever. Results live in a separate `metrics.jsonl.reconciliation.json`; the raw JSONL is **never rewritten** (it is the append-only audit trail). Rows are keyed by the `log_id` (uuid4) written by `record()`; older rows without it get a derived “content fingerprint + ordinal for identical content” key that excludes file paths and inodes, so results survive daily archive renames. The overlay is merged **before** date filtering, totals and pagination, so the table and `credit_total` always agree.
- **Raccoon password changes** — each auto-renew account's “改密码” action opens a modal that generates a strong Web Crypto password immediately; edit it or generate another before submitting. The request is protected against duplicate submission and cannot be dismissed while running. The result is shown once, and a failed re-login keeps a copyable recovery password visible without exposing it in toasts.
- **qwenpc timeout tiers** — this channel is **natively streaming** (`stream=True` passed straight through), so `httpx.Timeout(read=...)` bounds the gap **between two reads**, not the total duration. It used to be hard-coded to 300s: a large-context request can easily take longer than that from send to the upstream's **first** byte, so `ReadTimeout` was reported to the client as a transport failure (shaped like a channel-rejected 400, but with a different root cause — codebuddy hit the same trap on 2026-11-07). The **streaming** read timeout is now 1800s (same tier as codebuddy) **paired with a 300s idle timeout**: an upstream that holds the connection without sending a single byte is killed by the idle timeout and the connection is closed. Both exist together, so raising the read timeout cannot let a dead connection hang for 30 minutes. `QWENPC_UPSTREAM_READ_TIMEOUT` / `QWENPC_UPSTREAM_IDLE_TIMEOUT` override them (seconds, >0; missing, malformed and non-positive values all fall back to the defaults), **evaluated once at import — restart the gateway for changes to take effect**.
  - **Non-streaming requests stay at 300s and are deliberately not widened**: they go through `send(stream=True)` + `await resp.aread()` and **never pass** the idle timeout in `_passthrough`, so their read timeout bounds the **whole response** — widening it would only make a stalled upstream hang for half an hour.
  - raccoon does **not** use this scheme: it is always non-streaming (`build_chat_body(..., stream=False)`, with SSE synthesized locally when the client wants a stream), so its read timeout bounds the **whole response**. raccoon's rule is a **hard 60 s total budget per client request** (`_REQUEST_DEADLINE_S`): token refresh, balance snapshot, device binding, concurrency queuing, the upstream send and the stream tail all share it, and an exhausted budget returns 504 so the failover layer moves on. The per-send read timeout is additionally clamped to whatever is left, so it cannot stack ("40 s spent, then another 60 s of read"). **An upstream timeout no longer retries the next account** — timeouts are a per-host/route property, not a per-account one; measured 2026-12-10, four accounts timing out in sequence produced a 225 s request the client should have been failed long before. For the same reason, before the failover layer puts a **channel-level** long cooldown (5 min / 1 h) on raccoon it asks `cooldown_probe` whether the pool still has accounts, and does not cool the channel if it does: the 2026-12-10 01:14 incident was four timeouts cooling the whole channel for 5 minutes while five healthy accounts were never tried (70 subsequent requests skipped outright).
- **One-click test** — every model row has a "Test" (测试) button that sends a real `hi` upstream and shows latency, token usage, the reply preview, and the actual responding provider/model (for example, `zcode/glm-5.3`, including when model-order routing selects the provider). Non-streaming, `max_tokens=256` — a real, billable upstream call.
- **Stats & charts** — per-provider/per-model request counts, errors, average latency and token usage: a stacked daily chart, a top-models bar list, and the latest 50 requests. Charts follow the shared date-range selector, so “today” includes only today, while the other presets and custom ranges use their corresponding dates. The overview defaults to today (while preserving explicit/saved date selections) and prioritizes provider credit consumption with expandable model breakdowns, provider-grouped latency, actual model usage split by provider, then traffic. Latency bars use a shared logarithmic scale to keep outliers from flattening smaller values; labels and tooltips retain real averages, including failed attempts. Credit trends are calculated only when opened in a dialog; daily request trends stay collapsed and are calculated on expansion. Model-order keys organize the actual-model usage list, with other used models also shown; this is not logical routing-group attribution. The overview also includes **credit consumption charts**: on-demand daily stacked trends and per-provider totals (combining models within a provider). **Upstream-reported deductions (solid) and local estimates (45% opacity) remain distinct**, with separate tooltip amounts; totals containing estimates are labelled accordingly. Providers that expose only a multiplier and no per-request deduction are excluded rather than inventing consumption as multiplier × request count. **DuMate is shown here too**, even though its per-request `usage` carries no credit: the account keeps a real daily bill, so the overview injects an account-level synthetic bucket per day (from `dumate.billing`, a day-by-day query cached and refreshed on a background thread — a wide window is unreliable, measured to omit the isolated middle days and even disagree with the per-day sum at 30 days), and it renders as a solid "upstream" bar. Being account-level, it covers everything the account spent that day, including what you used in the DuMate app directly, not only what this proxy forwarded. Credit aggregates are restored from the JSONL log after restarts, including yesterday's archive. Multi-account channels (qoder / kimi / antigravity / trae / traepat) tag each request-log row with the account that actually served it in parentheses (after failover, the one that succeeded). Each completed request appends one line to `logs/metrics.jsonl`; the tail is reloaded on startup so history survives restarts (30 days kept). The model page's latency column shows the **average of the last 3 measured** request times (hover for each sample next to the 14-day average) — the 14-day average drifts far from what the channel feels like right now.
- **Provider health** — login/config status at a glance. CodeBuddy reads its multi-account store (not the process-start legacy session), shows the CN account count, and distinguishes “未登录” from “凭据失效”; an expired access token with a refresh token still counts as usable, and Global accounts never mark the CN default channel as logged in.
- **Multi-account check-in details** — compact account pills remain the default. Providers with more than one account have an independent details button that expands a two-column grid (one column in narrow containers), showing each account's real status, message and failure reason. Single-account rows have no fold control; rename, refresh and claim actions do not toggle it, and the choice survives partial refreshes and full redraws.
- **Auto check-in & calendar** — CodeBuddy / Trae / Qoder expose daily sign-in: tick "Auto check-in" (自动打卡) and the proxy claims them every day at the configured time (default 09:30; if the proxy starts later it catches up immediately). Qoder's Global account uses the same inherited campaign check-in path and appears as its own row when `qoderintl` is registered. The last 35 days are shown as a calendar — calendar on the left, **that day's breakdown** on the right (which channels signed in, how much each earned, and the total); click any cell to switch, defaulting to today. The selected date lives in `CAL_SELECTED` rather than the DOM, so the 30-second full re-render doesn't snap it back to today. Amounts showing `—` are deliberate: `credits` only records locally-claimed amounts, and days merged from upstream sign-in history carry none. The hover tooltip stays as a quick glance; clicking is what locks it in. "Check in now" (立即打卡) claims manually. Campaigns can be seasonal — when CodeBuddy's is closed the UI shows "no sign-in activity today" and skips it. History is appended to `logs/checkin.jsonl`. ZCode (GLM Coding Plan) has no sign-in API; DuMate and Doubao do (auto-claimed).
- **Next check-in time per channel** — each row shows when the next claim opens (computed locally — no upstream calls; the once-a-second tick only exists to flip "today" to "tomorrow" across midnight, and it stops when you leave the tab or the page is hidden — the old "21 小时 33 分后" countdown tail was dropped on user feedback: the first line was too crowded and the absolute time is enough). The three channels **rotate on different schedules**, so the source of the timestamp differs: Qoder's window is `10:00 → 09:59` next day (the upstream returns `startAt`/`endAt`, marked `upstream`), while CodeBuddy and Trae rotate at **local midnight** — neither upstream reports a daily rotation field at all (CodeBuddy only gives the whole campaign season, Trae no time fields whatsoever), so midnight is inferred from the real claim timestamps in `logs/checkin.jsonl`, marked `inferred` and given a dashed border plus an italic timestamp in the UI (a marker on the value itself reads as a typo). While a Qoder claim is still unclaimed the timestamp shown is the **deadline** for this round (miss it and it's gone), not the next round's start. When no next time can be computed (campaign over, season ended, nothing today) it is simply not shown rather than showing a stale timestamp. The moment that timestamp flips, the next poll picks up the new state **immediately** — that same moment doubles as the expiry condition for the cached status snapshot (otherwise, with the rotation falling inside the cache's 5-minute TTL, the UI would keep showing "已签到" and a disabled button, and those five minutes are enough for Qoder to lose a whole round). To keep an upstream that keeps returning a long-past value from wedging the cache, this early expiry only applies within a one-hour grace window.
- **"Already checked in today" defers to upstream** — local history dedupes by **calendar day**, but Qoder rotates on a 10:00 window, so the two disagree: an early-morning poll records the *previous* round's `checked_in` as a claim for today, and when the new campaign opens at 10:00 and the upstream says `claimable`, the old logic still skipped it for the whole day while the UI showed "已签到" with the button disabled. Now anything the upstream reports as claimable is claimed, and the button is no longer wrongly disabled; the midnight-rotating CodeBuddy / Trae are unaffected.
- **The check-in row's "强刷" only refreshes check-in** — it bypasses the cache to re-query that channel's check-in state upstream, and applies the returned snapshot in place: the check-in rows, the calendar and the tab badge are redrawn, nothing else. It used to force a full `benefits` reload plus a whole-page render, which also force-refreshed `stats` (overview cards and charts), rebuilt every provider panel (each firing its own `accounts` GET), re-queried the Traepat model load and re-probed the local Dumate status — one click, a dozen requests (reported 2026-11-01). Everything else now simply waits for the 30-second poll. The per-channel account-snapshot loaders also **dedupe in-flight requests per channel** (`acctFetch`), so a poll overlapping a full re-render no longer fires the same `accounts` GET several times side by side.
- **Expiry warnings** — allowances that come with a shelf life — plans, resource packs, check-in credits, top-up packs — now report their expiry as a structured field and are labelled "· MM-DD 到期" (expires) in the UI, kept distinct from "· MM-DD 重置" (resets). **Expiring means the allowance is voided; resetting means it refills on a cycle** — the two used to share one `reset_ts` field, so Qoder's `expiresAt` was rendered as "10-30 重置" and looked like the expiry was never recorded at all. They are now separate fields (`expire_ts` vs `reset_ts`) and only the former drives the warning banner, so ZCode's 5-hour window and antigravity's weekly pool are never mistaken for "about to expire". When something expires within **7 days**, a banner appears at the top of the "打卡 & 额度" tab: one summary line saying how many items and which is soonest, and **a two-level list** (2026-11-04 user request): level one is one collapsed row per channel (low balance / how many items are expiring / soonest date); expanding it shows level two — account `#N` / resource pack / expiry date / days left — with already-expired rows in red and anything inside the **4-day** window tagged "N days". A channel therefore occupies exactly one row no matter how many packs it has, and account attribution is not lost to aggregation; the expanded state lives in `EXPIRY_FOLD` rather than the DOM because the whole page is rebuilt from `innerHTML` every 30 seconds. The filtering lives in one place on the backend (`benefits._expiring`) and the frontend only renders it: besides the 7-day window, credit-class items (`unit == "credit"`) must also have **more than 300 remaining** to qualify — the 200-credit check-in packs would otherwise fill the banner the moment they enter the window and drown out the plan that actually matters; non-credit units (MiMo's days-left, ZCode's counts, antigravity's permille) are not comparable to 300 and are filtered by days alone. **The 4-day exception** (`EXPIRY_URGENT_DAYS = 4`) skips that amount filter, because an allowance about to be voided for good deserves a heads-up regardless of the 300 threshold. But **anything that reads as "0 left" is never reported** (2026-11-06 user feedback: "a pack with 0 left doesn't need an alert just because it's about to expire — that's just silly"): the 4-day exception waives the *small* amount, not the *empty* one — a drained pack takes nothing with it when it expires, so reporting it is pure noise that pushes the real warnings down. "Empty" means `remaining < 0.05`, not `== 0`: the display formatter is `Math.round(x * 10) / 10`, so anything below 0.05 renders as "0 left" anyway, and a strict `== 0` test would still surface a `remaining = 0.004` rounding residue as "0 left · expires in 2 days". Backend and frontend hold the same line (backend `_remaining_state`, frontend filter again as a fallback for an older backend or a cached snapshot); items whose remaining is genuinely unknown (field missing, NaN, or a non-amount unit) still pass, since "unknown" is not "zero". This also backfilled Trae's per-pack `used/total/remaining`: the upstream `usage.credits_amount` is **consumed**, not remaining (cross-checked on 2026-10-03 against the account total: `Σlimit − Σamount` matches the reported remaining to 0.00, the opposite assumption is off by 3014), and a missing `usage` means **genuinely unspent**, not unknown (the packs that do report usage sum exactly to `usage_summary.consumed_amount`, consumed strictly FIFO by expiry date) — the reverse of the Trae PAT precedent where a missing value must not be read as zero; both sites carry comments explaining the difference. All 27 entitlement packs are now listed (previously deduped by name and capped at 3, hiding 12 unspent allowances).
- **Low-balance warnings** — the other half of the same banner, complementary to the expiry warnings (2026-10-03): a channel whose entitlements are far from expiring but whose balance is nearly drained would otherwise only surface on the day it runs dry. The threshold **splits by unit** (clarified by the user the same day: the "or 8%" clause is for channels not billed in Credits): credit channels (CodeBuddy / Qoder / Trae) judge on the **absolute value only** — total remaining `< 300 credits` fires, and 950 left is 950 left no matter what the percentage says; channels not billed in Credits (ZCode / MiMo / antigravity) have no "credits" to count and judge on the **remaining percentage** instead — `< 8%` fires. The summation basis matches the quota card headline — what you see as "剩 X / Y" is exactly what gets judged: channels with the `sum_items` flag are summed before judging (Qoder's coexisting allowances), those without take the first item only (Trae's packs are a breakdown of the total it already reports — adding double-counts; CodeBuddy puts its own pre-computed total first, so the same rule holds). The rule lives in one place on the backend (`benefits._quota_low`) and the frontend only renders it; sitting exactly on a threshold (=300 / =8%) does not count as "below". **One row per channel** (2026-11-04 user request): the frontend groups by provider and folds the low-balance and expiry details into the same expandable channel row; the old same-channel dedupe used to hide 4-day-expiring packs, but now they are collapsed rather than discarded, and both kinds of detail survive the expand.
- **Quota** — every provider panel can be collapsed or expanded individually and persists its state in `localStorage` (`bp-quota-fold`), restoring each panel across page reloads and 30s auto-refreshes; untouched providers default to expanded when balances remain and collapsed (badged “无剩余额度” / “无额度数据”) when exhausted or empty. Errors, unknown balances, empty data and Free/unlimited notices are never treated as zero. This provider-level fold is independent of item-height folding and leaves refresh, import and error notices accessible. Remaining allowance per provider at a glance: CodeBuddy credit packs (total remaining + per-pack detail), Trae total allowance + entitlement pack expiry, ZCode 5-hour / monthly windows with reset times, MiMo weekly quota + plan validity. Every dedicated provider panel keeps one channel-wide ↻ button in its title (not one duplicate per account); it invalidates and re-queries the whole provider and applies the returned snapshot directly. Trae Global has its own quota panel and an explicit “海外版无每日签到” row with no claim button. The operational Trae PAT panel stays last. Each card headline shows "剩 X / Y · 已用 N%" next to the total. CodeBuddy used to emit its own "积分余额合计" summary *row* as the first item; that row is gone (no other channel had one) — the card now declares `sum_items` instead and the headline sums every pack itself. CodeBuddy's "total remaining" figures are always accumulated over **every** pack, and its pack detail is no longer truncated either — the backend used to return only the first 4 rows, and since the frontend never learns what was dropped, those packs were invisible for good; row counts are now handled entirely by the frontend fold described below, so everything is reachable. **Items that are used up (remaining ≤ 0) are folded away**: they go into a "已用完 N 项" block at the bottom, hidden by default and shown on expand, sitting *after* the items still in use (they are history, not current state — separated by a dashed rule and dimmed one notch). However many items there are, the block never fills the screen: past **208 px** (the `--qfold-max` CSS variable, which the JS reads so the cap lives in one place) it is clipped with a bottom fade and a "展开全部 N 项 ▾" button appears; expanding shows the natural height and flips the button to "收起 ▴". The decision is made on **measured height**, not an item count — in the two-column layout a narrow card has a different usable height than a full-width one, so a count-based rule clips the wrong thing. The expanded state lives in `QUOTA_FOLD` rather than on the DOM, because the whole page is rebuilt from `innerHTML` every 30 seconds and DOM-held state would be wiped (the user opens it, and 30 seconds later it closes itself). **Items whose remaining is unknown are never treated as used up** — the PAT failure notice (`remaining` holds text like "2/9 个账号查询失败") and `reset_pending`'s "用量待确认" are *unknown*, not *unspent*; folding them on a zero reading would hide exactly the failure the user most needs to see. The main quota list, the Trae PAT panel and the antigravity panel all share this one implementation. Each card's headline is driven by an explicit `sum_items` flag from the provider (the panel headline adds the buckets up when set, otherwise takes the first item), because the per-item rows are not comparable across channels: Qoder's subscription quota + add-on pack + dedicated credits are genuinely coexisting allowances whose sum is the account total (the upstream's own `totalUsagePercentage` is computed the same way), whereas Trae's entitlement packs are a *breakdown* of the total allowance it already reports (adding them double-counts) and ZCode / MiMo report different units (5-hour window vs monthly window; percent vs days). Providers that can be summed must therefore opt in; the default is off so a new channel is never silently mis-added. Dedicated provider panel headers (`quotaAccountTotal`) follow the same distinction: `sum_items` providers (Qoder / CodeBuddy) sum coexisting packs into one cross-account total, `head_only` providers (Trae) aggregate only their summary row, and multi-pool channels (such as Antigravity's `Claude/GPT` + `Gemini` pools, Kimi's 5h + 7d pools, and Trae PAT packs) align each group across accounts and list every group's remaining quota in order separated by `/` (coloured per pool with parenthesized caps to distinguish from a `left / total` fraction, and full per-group breakdowns on hover; `percent`-only accounts and notice rows are never mixed into absolute totals). Quota responses are cached for 5 minutes. The Trae PAT standard pool has no active query API — its usage is collected **passively** from the `4031` (quota exhausted) error body, and because that error only fires when the pool is already full, a snapshot that is past its `reset_ts` is shown as "reset · pending confirmation" rather than as a stale 100%. The quota page is the only network-touching endpoint in the admin UI, so its queries are bounded four ways: the gateway is probed for reachability first (DNS+TCP precheck — if unreachable the whole round is skipped and per-account caches are served instead), each account request times out after 6 seconds, accounts are queried concurrently on a shared thread pool, and the whole round is capped at 8 seconds (accounts that miss it fall back to their caches while their requests finish in the background) so latency does not grow with the account count. When the gateway is unreachable or some accounts fail, the page shows an explicit "n/m accounts got no fresh data" notice in a warning colour instead of spinning indefinitely; such failures are cached for only 30 seconds (successes keep the 5-minute cache) so a brief network blip self-heals on the next round.
- **Trae PAT accounts** — each quota card is titled `PAT #N（profile id）` and carries that account's local token/cooldown state on the same title row (read purely locally, never touching the network). Token refresh sits in the panel header and only fills in missing/expiring tokens; the per-model load section follows the account cards in a two-column grid (cached for 10 minutes), sorted by load descending with models that report no load sinking to the bottom. The operational Trae PAT panel is intentionally the final quota panel.
- **Account rename (alias)** — every qoder / kimi / antigravity quota card (and the trae per-account check-in rows) has an **✎** button next to the account title that opens a modal to edit the **display name** only (`alias` field via `POST /ui/api/{ch}/accounts/rename`, `{id, alias}`, empty string = back to the default name): credentials and failover priority are untouched, and the name is shared across the whole chain (quota card title and check-in rows show the same name). The alias lives in the account index, separate from credentials — re-login (upsert only rewrites the named `nickname`/`name`/`email` keys) and the index self-heal rewrite both preserve it.
- **Account subtitle rework** — the "token 剩 Xh" bit is gone from the qoder / kimi / antigravity account subtitles: access tokens auto-refresh within hours, so that number says nothing about how long the account remains usable (qoder even computed 497759890.1h once by subtracting an ms-epoch from seconds). Subtitles keep only the meaningful bits — region / cooldown (quota / account / likely-blacklisted) / missing project. Kimi's quota rows now report the upstream's **absolute credits** (`limits[]` / `usage` limit/used/remaining come first, `used_ratio` only as a fallback) — the old "剩 93.31/100" was really a percent wearing a credits costume. Qoder account cards gain a **total line** "剩 N / M · 已用 x%" under the title (subscription quota + add-on pack + dedicated credits summed — the three coexist as separate allowances; declared by the backend's `sum_items`).
- **Model toggle & schedule** — disable/enable an individual `(provider, model)` pair (a disabled pair fails fast), and restrict one to time windows such as `22:00–08:00` or `12:00–14:00`. Both persist to the settings file.
- **Model order (candidate failover)** — its own **Model order** tab shows **one card per key in `model_order`** — whatever the config lists is what the page shows, nothing expanded from the channel catalog. Each card expands to an interactive list of candidate upstreams you can add to, delete from, or **drag / ▲▼** to reorder. Requests try them top-down: when a channel fails **before anything was written to the client**, the proxy moves to the next one and marks the failed target with a 5-minute cooldown (extended to 1 hour on repeated failures), skipping it while it lasts. One failure is deliberately **not** marked: a **local DNS resolution failure**. That is your machine's problem, not the upstream's — it hits every candidate at once, so cooling them all would turn a one-second blip into five minutes of "model unavailable" with not even a re-probe, which is exactly what happened on 2026-10-02. Such a failure still moves on to the next candidate, it just leaves no mark. Not every machine-level failure is classifiable per-request, though: an hour after the DNS incident the same evening, the local proxy tunnel died and all three channels failed within 50 seconds — with genuine `502 Bad Gateway` bodies that are indistinguishable from a real upstream 502. So the cooldown layer also watches for the statistical signature: **≥2 distinct channels failing for the same model within 60 seconds** is treated as a machine-level burst — those targets are marked for only **30 seconds** (including retroactively shortening the one that failed first) and never escalate to the 1-hour tier, so the model becomes retryable the moment the network recovers instead of staying locked for 5 minutes. Only network-class failures count (transport errors and 5xx): 429 rate limiting is the upstream's own state, so two channels quota-ing out together keep their full cooldown. Once streaming has started there is no failover (the upstream would bill twice). For CodeBuddy the proxy unwraps an upstream non-200 error frame into an exception **before** it creates the stream or writes a single byte to the client, so those failures do fail over like any other (2026-11-07, dsh: previously they only ever surfaced as a `200 SSE` + `error` event, invisible to failover). A 400 is normally deterministic and is returned unchanged, with one exception: **channel-level risk control**. An upstream `400 + code 11128` (`Illegal API invocation from an unapproved channel`) means the channel currently refuses this client's calls, so switching channels is exactly the fix — the whole channel (independent of model) is cooled for 5 minutes and skipped afterwards, instead of every request bumping into the same 400 first. Skipped candidates show up in the admin UI as **⛔ channel blocked** (kept distinct from ordinary cooldowns, click to clear), and if every candidate is blocked the request fails fast with `channel_blocked` instead of bumping into the same 400 once more. Candidates disabled in the admin UI are skipped and the next one is tried; if **every** candidate is disabled or outside its schedule window, the 502 names them and points you to /ui instead of a generic "cooling down or schedule-limited". The business code is dug out of the error body: wrapper fields (`error`, `details`, `message`) are walked **before** any `code` at the same level, since the frame's outer `code: 400` is only the HTTP status and would otherwise mask the `11128` in `details`; wrapper values are escaped JSON strings and get unescaped first; key names match case-insensitively; and a body truncated at 500 bytes (no closing bracket) is still parsed. Every hit writes a `channel_blocked` diagnostic carrying `upstream_code`, so the log alone tells a risk-control block apart from a plain 400 being returned unchanged. A second kind of 400 also fails over: one **this proxy raises itself** for an unknown model. When a channel's catalog does not contain the model routed to it (e.g. a stale seed missing `sn-minimax-m4`), the proxy raises `<channel> 未知模型: X` before any request is sent — that means "this channel cannot serve this model", so the next candidate is tried and one channel's stale catalog cannot lock the whole alias (2026-12-09). It is recognised only by each channel's fixed "未知模型" phrase plus a confirmation that the channel really does not accept that model; never by `error.type` — the shared `invalid_request_error` type still propagates an upstream bad-request unchanged. The key is the **bare model name** (`deepseek-v4.1-flash`): it means "when this model is requested, try these channels in this order, the first by default", so one entry covers every channel that publishes the name. Targets are written as `provider/model`. An empty list restores the historical behaviour (route purely by model id). Persists to `model_order` in the settings file. The model row's **清候选冷却** (clear candidate cooldowns) button clears target-level marks across its full order, without touching the order or clearing channel blocks.
  The model-row `⇄ N` badge distinguishes this channel's exact model cooldown from other full candidate targets (remaining normally colored when only other candidates cool down); tooltips show targets and remaining seconds. Channel blocks are separate and deduplicated. **清候选冷却** still clears target-level marks across the entire order, listing affected targets without changing the order or clearing channel blocks.
- **Settings health banner** — `load_settings()` swallows a corrupt settings file by design (one bad comma must not take the proxy down), which used to mean *every* settings-backed feature silently vanished at once with nothing to go on. The admin UI now probes the file on load and shows a red banner at the top when it exists but cannot be parsed, quoting the raw JSON error.
- **Request log** — the log page has no separate “最近请求” title row; the “↻ 刷新” button in the date/filter toolbar refreshes all dashboard data rather than logs alone and is no longer a detached global-topbar control. Paginated request log read from `logs/metrics.jsonl` plus the 30-day archive, filtered by date range, provider, model and client. Filter and date selections are stored in URL query parameters, so refreshing or sharing the URL restores the same view. The filter buttons show **at most one row** by default (the unified toolbar button row is 28px high): once provider/model/client groups exceed one row they are clipped with a "更多筛选 ▾" button that expands to full height ("收起 ▴"); whether there is anything to expand is decided by measured height (`--lffold-max` is the single source), and the expanded state lives in a module variable so the 30-second page rebuild does not collapse it again. The page header also carries a **share-by-model** donut chart, **collapsed by default** (only title/subtitle/arrow; click the arrow to expand — it auto-expands on error so the message is never hidden behind a fold, and the folded state likewise survives re-renders): slices are grouped by model name (a model served by several channels is one slice; hover breaks it down per channel), showing request counts, share and errors, and clicking a legend row focuses that model. It deliberately does **not** reuse the log query path — `query_logs` re-scans the JSONL and archives on every call (~38 ms for 30 days), while the donut reads an in-memory `(date, provider, model)` counter table on `MetricsCollector` that `record()` bumps by one and a query filters by date only (**0.023 ms**, ~1600x cheaper, so the 30-second poll is free). The provider/model filter buttons below also narrow the chart (the client filter cannot — the counter has no client dimension); the subtitle says so while a filter is active. The trade-off is a one-time full re-read of the current file plus the 30-day archives at startup (a few hundred ms at real line counts, counting only — token/latency aggregates are untouched). It reads whole files rather than the 2 MB tail that feeds the in-memory aggregates, so an archive over 2 MB does not silently lose its first half; when the window starts before the oldest archive the subtitle marks it `≈`. The **Credit** column shows the per-request amount when the upstream reports it (CodeBuddy, Qoder, and any channel that fills `usage`), falling back to a `≈` estimate — for trae, measured per-token input/output rates (`MEASURED_CREDIT_RATES`, reconciled against the official usage records) scaled by `current multiplier / calibration multiplier` so a `MODEL_CREDITS` edit tracks panel price changes automatically, with the multiplier-based rough estimate for models not yet measured; and the official GLM Coding Plan deduction coefficients (with cache-hit and time-of-day discounts) for zcode. **DuMate has one more path**: its chat response `usage` carries only tokens and no per-request credit (verified), but the account keeps a real per-entry consumption bill (`records/usage`, second-level timestamps), so each log row is matched to the nearest bill entry by timestamp (1:1, tolerance ≤5s — measured ~87% of rows match, median gap 1.2s): what it shows is the **real deduction**, not an estimate, and rows that fail to match still show `—`; only the current page's time span is queried, with a short per-range cache, so paging does not drag the whole 30 days each time. Otherwise `—`. Shown to 2 decimals like Qoder's own site; the raw value stays in `logs/metrics.jsonl`. Note **cached tokens are nearly free**: a 164k-input request that hit ~99% cache cost 0.12 credits, while a 12k-input request with no cache cost 0.31 — so a large input column does not imply a large bill.

The admin UI also lets you switch the **fallback provider** (used when a request matches no model); it persists in the same settings file.

Tabs load lazily and load in parallel on demand, and each tab shows a skeleton until its own data arrives — opening the UI no longer waits on the request log, which is the slowest endpoint because it reads and parses the whole JSONL tail on every poll. Manual refresh invalidates in-flight requests so a late-arriving old response can never overwrite a newer one.

Security: the `/ui/api/*` admin endpoints are **restricted to localhost (127.0.0.1)**. To manage the proxy from the LAN, set `BUDDY_PROXY_ADMIN_OPEN=1` (at your own risk). `/v1/*` proxy endpoints are unaffected.

## Providers

Every channel is optional: enable the ones you have subscriptions for, log in with `buddy login <provider>`, and `/v1/models` merges their catalogs. Multiple channels can be live at once; a bare model id that several channels declare resolves by registration order — use the explicit `<provider>/` prefix to pin one.

### CodeBuddy (default channel)

Tencent CodeBuddy / WorkBuddy subscription, via the IDE plugin auth (browser OAuth, `buddy login codebuddy`, alias `workbuddy`). Features:

- **Multi-account failover** — accounts live in `~/.buddy-proxy/codebuddy/` (`index.json` + one credential file per account, mode 0600). Re-logging the same account updates it in place (failover order unchanged); a new account joins at the end. On 401 (credential invalid) / 429 (quota exhausted, e.g. code 14018) the account is cooled down (60s / 5min, `Retry-After` honored) and the next account takes over — a single exhausted account no longer takes the whole channel down. The legacy `~/.codebuddy-session.json` is migrated to account #1 on first touch.
- **Daily check-in** — per-account activity check-in (streak credits), aggregated in the UI with per-account detail; claims every claimable account one by one.
- **Credits** — resource-pack summary per account (`CodeBuddy #N · …` groups in the admin UI); each pack entry carries its **expiry date** ("· MM-DD 到期", aggregated per pack from the resource-instance endpoint `get-user-resource` as the latest cycle end among active instances — the subscription pack shows its monthly cycle end, fission packs show the latest grant's window end; if the aggregation endpoint fails only the expiry is lost, the quota numbers still render), plus per-request usage records (`/ui/api/codebuddy/usage-records`).
- Account management: `GET /ui/api/codebuddy/accounts` plus `order` / `rename` / `delete` / `import` endpoints; the admin panel exposes ▲▼ reorder, ✎ rename, ✕ delete per account.
- **JSON import from the panel** — "⬆ 导入" in the quota card header opens a file picker (multi-select for batch import) that takes CodeBuddy's exported session JSON (`{"account": {uid, enterpriseId, nickname}, "auth": {accessToken, refreshToken, expiresAt, domain, realm}}`); a single file may also hold an array or several JSON objects back to back. **Accounts that already exist are skipped outright** — if a `uid` or `refresh_token` in the same region matches an existing account nothing is touched, so a live token is never overwritten and alias/failover order stay put (re-logging in still takes the "update credentials, keep order" path). `auth.realm` decides whether an account lands in CN or Global (falling back to `auth.domain` when absent), so a global account is never merged into CN. Credentials are written locally with mode 0600 and the response never carries a token.
- **International edition (`codebuddyintl`)** — same upstream family with a different host: `https://www.codebuddy.ai`; the `/v2/plugin` protocol is byte-identical on CN and Global (verified 2026-10). Log in with `buddy login codebuddy --region global` (alias `codebuddyintl`); global accounts carry a `region` flag in the same account store and never mix with CN accounts. The channel is registered automatically on restart once a global account exists — route models explicitly as `codebuddyintl/<model>`, and the admin UI shows a separate "CodeBuddy 海外版" quota card (quota + ✎ rename; ▲▼/✕ stay on the CN card). The intl session is kept in `~/.codebuddy-session-global.json` (never in the CN legacy path, so legacy migration can't absorb an intl account). Its catalog is deliberately independent from the stale desktop `product-ide.json`: every bundled Claude 3.7/4.0, GPT-5 and Gemini 2.5 id now returns upstream `11102`. The published set was instead verified by real Global-account calls from the online multiplier panel (2026-10-10), retaining only the newest generation in each family: `hy4` (x0.00), `gpt-5.6-sol` (x3.47), `gpt-5.6-terra` (x1.39), `gpt-5.6-luna` (x0.14), `gemini-3.5-flash` (x0.99), `glm-5.3` (x0.79), and `kimi-k3` (x1.62).

### Doubao provider (optional)

A built-in provider that drives the local Doubao desktop app (DoubaoWork.app) via the Chrome DevTools Protocol — it reuses the app's own login state and injects risk-control signatures inside the page's JS context. Pure stdlib, no Playwright. Enable with `--doubao`.

> **Key rule: let the proxy launch Doubao — don't open the app yourself first.**
> On the first `doubao` request (or a "Test" click in the admin UI) the proxy automatically
> starts the app with a CDP debug port (9223), connects to its embedded browser and reuses
> your login. If Doubao is already running without that port, the proxy refuses to kill
> your app and the first request fails with 502 "主 App 正在运行但未开启 CDP 调试端口" —
> fully quit Doubao (Cmd+Q) and retry; the proxy then launches it correctly.

| Symptom | Cause | Fix |
| --- | --- | --- |
| 502 "…未开启 CDP 调试端口" | Doubao was started before the proxy | Quit Doubao (Cmd+Q) and retry — the proxy relaunches it |
| requests fail after a Doubao update/restart, **or after a long idle** | stale CDP connection. When the app recycles a page's renderer, or a long idle silently drops the socket, the app *and* the debug port (9223) both still look alive, yet every chat and check-in call raises `WSClosed`. The old code tracked readiness with a one-shot boolean that stayed `true` forever, so the dead socket was reused indefinitely — the proxy looked healthy but did nothing | **Self-healing since this release**: the WebSocket layer now carries an `alive` flag; the first command that hits a dead link marks it dead, the socket is discarded and reconnected, and a request that dies *before emitting any output* is retried once — so reopening the app (or just the next request) is enough. Only when reconnecting also fails (app really gone) do you get a 409 "CDP connection lost" — relaunch the app and retry. Non-retryable on purpose: 409 never cools the model down |
| Doubao app won't open (bounces / never shows a window) after the proxy used Doubao | A headless **bare Helper** (`--saman-from-chat=1`) shares `~/Library/Application Support/DoubaoWork` with the real app and grabs the Chromium singleton lock (`SingletonLock -> <host>-<pid>`). The lock never self-heals, even once its pid is dead, so the app stays locked out | The proxy now reclaims automatically: before reusing a CDP endpoint it checks the port isn't a bare Helper and deletes the stale `SingletonLock`/`SingletonSocket`/`SingletonCookie`. Manual recovery: `kill -9 <bare-helper-pid>` → `rm -f ~/Library/Application\ Support/DoubaoWork/Singleton{Lock,Socket,Cookie}` → `open -a DoubaoWork`. Do **not** use `pkill -f "DoubaoWork Browser"` — it also kills the app's own embedded helpers |
| 401 "doubao not logged in" | login expired | sign in inside the Doubao app, retry |

Models: classic pipeline `doubao` / `doubao-think` / `doubao-expert` (the server routes to its default model — the `model` field is ignored) and agent pipeline `doubao-auto`, `doubao-2.1-turbo`, `doubao-2.1-pro`, `orange-5.0`, `gemini-3.7-flash`, `gpt-5.6-sol` (real per-model routing via the app's own model menu; optional `reasoning_effort` 3–7).

Check-in: the "各通道签到" card lists Doubao and the auto check-in loop claims it daily (or "立即打卡" manually). It uses an **isolated connection to the sign-in page** in the app's embedded Chromium (`doubao/checkin.py`): it reuses an existing `https://www.doubao.com/pc/agent-explore` webview, or creates a background page and closes only that page. It never switches the chat target, navigates the user's page, or closes a user-owned webview. Check-in sessions are serialised from target selection through request and cleanup so a manual claim and background refresh cannot overlap on the same page. Verified on DoubaoWork 2.34.12 (2026-11-01), the real campaign is `pc_incentive_task_mvp_v3` / `daily_signin`: `POST /alice/ug/campaign/v3/detail/` reads status with `campaign_group_code`, and `POST /alice/ug/campaign/landing/checkin` claims with `scene`, exactly as the page SDK does—not the old guessed `/api/activity/*` endpoints. The page-side fetch projects only the sign-in task so large `example_cases` cannot truncate the JSON. An already-rewarded day is never claimed again; a claim requires `data.checked_in=true` and a successful detail recheck. The same detail request succeeded after removing `msToken` / `a_bogus`, so signatures are no longer borrowed from another URL. Only `{"code": 0}` plus an explicit `daily_checkin` shape counts; an unknown response stays "状态未知" rather than becoming a clickable "not signed in" state, with details in `doubao checkin …` logs.

Login is decided by the server only, never by `localStorage.flow_web_has_login` (a front-end cache that stays `true` after expiry): an empty POST to the real `/chat/completion` route in a same-origin Doubao page returning 401 or `710012001` means logged out; HTTP 200 with API JSON or an SSE business `error_code` means logged in; no response, 404/5xx, or 200 + HTML remains *unconfirmed* and is shown as unknown rather than mislabeled as either login state.

### DuMate provider (optional)

A built-in provider for Baidu's DuMate (千帆桌面端) desktop app. It connects to the app's embedded local OpenAI-compatible proxy (`dumate-main-server` on `127.0.0.1:<port>`), reusing your Baidu Cloud login to reach the `dumate-svc.baidu.com` gateway — no QR scan, no cloud token. The local auth key (`X-Dumate-Inapp-Key`) is read from the running app's process env and rotates each launch. Enable with `--dumate`.

- **Prerequisite**: DuMate.app installed and logged into a Baidu Cloud account. **The app does not need to be open** (2026-11-01): if `discovery` finds no running instance, the proxy spawns its own standalone `dumate-main-server` from inside the app bundle — the login identifiers are read from `auth.json` and the in-app key is self-generated (loopback only), so a request still succeeds with the desktop app closed. The spawned child carries a watch-parent-stdin watchdog (it exits when its stdin hits EOF), so the proxy hands it a pipe whose write end the proxy itself holds — the child lives exactly as long as the proxy process, and dies cleanly when the proxy exits *or* is `kill -9`'d (no orphans). `BUDDY_DUMATE_STANDALONE=persist` inverts this: the child keeps the write end itself, so it survives the proxy and can be reused on the next launch (leftover instances are recorded per owner process in `state_dir()/dumate-standalone/<owner>.json` and reaped when their owner is gone); `BUDDY_DUMATE_STANDALONE=off` disables the fallback and restores the old "app must be running" behaviour. `buddy login dumate` only does a status check.
- **Models** (packet-captured + individually verified 2026-11): `kimi-k3`, `qwen3.8-max`, `deepseek-v4.1-flash`, `deepseek-v4-pro`. The app's `dm-auto-model/text.L0` auto-router and its aliases (`model-text` / `model-mm` / `model-gui-use` / `deepseek-v4.1-flash`) all route to the same `deepseek-v4.1-flash-low-latency` backend, so they are collapsed into one entry — confirm the real route via the `x-dumate-gw-realmodel` response header. 192k context / 128k output, function calling works, and your `system` prompt is passed through and billed verbatim (a 9.6k-char system was metered exactly into `prompt_tokens`). Overseas models (Claude / GPT / Gemini) are not open to Baidu consumer accounts.
- **Check-in**: the auto check-in loop claims daily (`POST /api/dumate/points/loginBonus` via the bceConsole channel); the panel shows cumulative check-in points.
- **Quota**: numeric points via the app's own bceConsole endpoint (`GET /api/dumate/points/quota_overview`, the underscore variant — the camelCase one always 500s): subscription total/used/remaining plus per-package breakdown with expiry dates. The headline "剩 X / Y" reads the first usable item — the 「订阅积分」 summary row, which is already the sum of the packages below it (`head_only`), so it is **not** declared `sum_items` (adding it to the packages would double-count). Falls back to the local proxy's boolean `/api/dumate/points/remaining` when the numeric query is unavailable — and that fallback spawns the standalone instance on demand, so a closed desktop app never blanks the card. Quota, account identity and check-in all ride the local `auth.json` + bceConsole login rather than the local process: with the app closed the panel still shows the account name, "已登录" and the full breakdown, and the status dot reads **待命 · 首次转发自动拉起** (amber standby, not a failure) — only "not installed / cannot auto-start" degrades to the explanatory hint.
- **Usage records**: real per-call point consumption via `GET /api/dumate/points/records/usage` (second-level `startAt`/`endAt` timestamps; ms returns 500). The panel subtitle shows today's consumed points and call count; `GET /ui/api/dumate/usage-records?days=N&page=&limit=` serves the raw ledger.
- **Protocol**: OpenAI chat completions; Anthropic `/v1/messages` is converted back from the OpenAI-shaped response (same adapter as kimi/qoder), so Claude Code works directly.
- **Dependencies**: pure Python stdlib (includes a zero-dependency AES-256-GCM to decrypt the bceConsole cookie).

### Comate provider (optional)

Use your own Baidu Comate / Zulu subscription through the local OpenAI, Anthropic and Responses endpoints. `buddy start` includes `--comate`; `buddy login comate` performs a read-only credential check.

- **Auth and multi-account failover**: saved Licenses form a stable priority pool. A 401/429 before any client output cools down that account (60s / 5min) and tries the next account; streaming never replays after output. `COMATE_LICENSE` is a non-persistent highest-priority virtual account, deduplicated by account hash. A new official CLI/IDE login is appended without replacing old accounts. For a second account without logging out the first, use an isolated official auth directory: `COMATE_AUTH_DIR=~/.comate-account-b zulu login`. The management card supports add, alias, reorder, per-account delete and daily usage. Without a local client, import a License **already obtained through an official client**; this is not independent browser OAuth and initial issuance still requires official Comate / Zulu CLI login. Credentials are stored 0600 and never logged or included in upstream error text.
- **Catalog**: model entries come from the account and keep the full hashed upstream `modelId`, addressed as `comate/<modelId>`. Context, thinking and effort capabilities come from the catalog rather than model-name guesses. This first version does not upload images: it publishes `attachment=false` and explicitly marks image parts as omitted.
- **Conversations and tools**: Comate is a stateful Zulu Agent, not a stateless LLM endpoint. History hashes let the proxy reuse `conversationId/taskId` and send only new messages; edited history or changed system/tools/model starts a fresh session. Client tools are projected through a constrained XML convention into OpenAI `tool_calls`, with results returned on the next turn. Comate's built-in IDE tools are never executed by this proxy on your machine.
- **Protocols**: streaming and non-streaming OpenAI, Anthropic `/v1/messages`, and Responses `/v1/responses`; `TOKEN_USAGE` becomes standard token usage. Auth/quota failures are not hidden inside a false-success SSE response.
- **Quota and credit detail**: official consumption endpoints exist, but they authenticate with the **web login session**, not the License. The account page's "credit usage / Agent usage" is fed by `GET /api/user/agent/balance` (per-pool total/used/available) and `GET /api/user/agent/usage?start=&end=&pageNum=&pageSize=` (per-call `usedCount` plus four token counters). Calling either with a License returns `{"status":"UNAUTHORIZED"}` (verified 2026-12-03), and the official CLI only ever wraps `daily_cost`. Paste the web cookie once in the management card (stored 0600, never echoed; `COMATE_WEB_COOKIE` also works) to see real balances; the log credit column claims `usedCount` onto the matching row by nearest timestamp (unique match within 3s — ties are left blank rather than guessed) and marks the source `comate_usage_records`. Without a cookie both balance and detail read **unavailable**, never zero; `daily_cost` returns `data:null` for most SaaS accounts and is likewise reported as unavailable. Showing "no balance" for an unknown state once mislabelled a working channel as exhausted, and a panel contract test now pins that behaviour.
- **Boundary**: this is the internal Agent interface used by Comate clients, not a stable public OpenAI API promised by Baidu. Upstream upgrades may require protocol updates. Use it only with your own local account; do not share or resell the License. The implementation is pure Python and needs neither Node nor a persistent `zulu serve` process.

### Trae provider (optional)

Decrypts the Trae IDE's locally stored login state and talks straight to the underlying models.

Implementation boundaries: `provider.py` retains the public class, native override hooks
and legacy globals; `provider_catalog.py` owns discovery/generation convergence,
`provider_accounts.py` check-in/quota, `provider_forward.py` regional failover/protocol
dispatch, `provider_stream.py` SSE delivery, `provider_gate.py` first-event commitment,
and `provider_policy.py` shared rejection/error policy. Extracted methods resolve facade
hooks at runtime to preserve replacement monkeypatches and PAT/Intl overrides; protocol,
retry, billing and usage semantics are unchanged. See [architecture](docs/architecture.md).

```bash
buddy start
```

- **How it works** — decrypts the AES-128-CBC + SHA-512 `tc` blob in the local Trae IDE storage, or reads `TRAE_TOKEN` / `TRAE_USER_ID` from `.env`, then connects to the Trae gateway directly.
- **Catalog** — lists verified model IDs and any external aliases, ordered as the upstream client displays them.
- **Native channel** — since 2026-09 all requests (plain chat included) go through the `chat_v3` direct path: with `tools` present it does native function calling (structured `tool_calls` + `role:"tool"` history replay); plain chat gets no server-side agent preset, no suppression instructions and no leak scrubbing. Native requests rejected with `4001` fall back to the text protocol. Since 2026-10-07 the upstream rejects `chat_v3` **streaming** requests outright (same body succeeds non-streaming), so for a streaming client request the proxy first retries the native channel with `stream=false` (buffered upstream, still wrapped as an SSE response) and only falls back to the text protocol (also non-streaming) if that is rejected too. The fallback chain uses **post-failure pacing** against the upstream's fast-retry penalty: the upstream rejects a request fired right after a failed one with another `4001` — a single rejected streaming probe poisons the model for ~30-60s (non-streaming calls fail too), and the window grows into minutes under dense failures — so the proxy remembers the model's last `4001` and quietly waits until 25s past that moment before any further upstream attempt (`WB_TRAE_REJECT_QUIET_S` to tune) — waiting produces no failures, so the window decays instead of growing (and a successful native call clears the timestamp, so follow-up requests don't wait along); the reader thread keeps feeding heartbeats during the wait, invisible to the client. A rejected non-streaming call is paced and retried once before the chain moves on. After a rejection the model gets a ~30-minute TTL marker (`WB_TRAE_STREAM_REJECT_TTL_S` to tune — don't set it low, the probe itself poisons the pacing window) that skips the doomed streaming attempt entirely, so only one probe per TTL window pays the fallback tax (and the penalty window stops being fed). The direct channel also returns real token usage. Set `WB_TRAE_NATIVE_TOOLS=0` to always use the legacy prompt-taught text protocol.
- **PAT channel** — `traepat/<model>` addresses the underlying-model channel with multi-account failover: each account's `4031` / `4008` / `4011` codes are classified and cooled independently, exhausted channels fail fast with a `429` instead of probing every account, and cooldowns are cleared once real credits are confirmed back. **Billing is split three ways** (measured 2026-11-24): the 4 GPT models spend their own daily packs (80/58/80/80 points, token-metered), the 19 domestic models (`glm` / `deepseek` / `kimi` / `qwen` / `doubao` / `mimo` / `minimax` / `step`) bill the **same Trae account's work balance** that the `trae` channel shows — same uid, one ledger — and 6 models (`gpt-5.4`, `gpt-5.2`, `gpt-5.5-max`, `gpt-5.6-luna-max`, `gpt-5.6-terra-max`, `gemini-3-flash`) consume **nothing at all**. Gateway and `account_type` are not billing signals: those 6 go through the plus gateway and report `ptu`/`paygo` while both counters stay flat. Relative rates are measured against `glm-5.3 = 1.0` (`kimi-k3` ×6.65 down to `qwen3.8-flash` ×0.08) and surface as a model-page tag. The `free_weekly_*` pack (300 pts) is dead — it belongs to the retired `openrouter` line and no model can spend it, so it is filtered out of the quota card. Method, raw numbers and pitfalls (wrong gateway, `1005` vs `4001`, quantisation) are in [`docs/traepat-quota-attribution.md`](docs/traepat-quota-attribution.md). All PAT outbound calls bypass the local `HTTP(S)_PROXY` (`BUDDY_PAT_USE_PROXY=1` restores it) — a proxy that accepts the connection but cannot forward turned every quota probe into a 30 s timeout while the TCP pre-check still passed.
- **Quota** — free accounts have daily/weekly caps; when exhausted you get `4011` (today's usage limit reached), forwarded with a friendly Chinese message.
- **Dependencies** — pure Python standard library (including a zero-dependency AES fallback); no Node.js required.
- **Overseas edition (`traeintl`, since 2026-10)** — log in with `buddy login trae --region global` and a separate channel spins up automatically (`traeintl/<model>` addressing, its own quota card, no check-in — the overseas upstream has no such endpoint). Its model pool is **entirely separate** from CN (probe-verified 2026-10-06; `gpt-5.2` removed on user request 2026-10-07, 9 models): `gpt-6-sol`, `gpt-6-luna`, `gpt-5.6-sol`, `gpt-5.6-terra`, `gpt-5.6-luna`, `kimi-k3`, `gpt-5.4`, `glm-5.2`, `minimax-m3`. Two protocol differences from CN: `messages[].content` must be a content-block array (a plain string gets a 400 deserialization error), and the Work function binding is a per-region table — gpt-5.6 family / `glm-5.2` / `minimax-m3` return `4001` under the default `solo_work_lite` and are routed to `chat_v3` automatically. Models visible in the IDE dropdown but rejected by the agent channel across all three functions (`gpt-6-astra` / `glm-5.3` / `deepseek-v4.1-flash` / `gemini-*-preview`) are not listed. Billing is **dollar-based** (Pro plan): "Basic usage" in real dollars spent against its limit. `premium_model_fast_request_limit` is a "fast-request tier available" capability flag, not a spendable quota (corrected 2026-10-25), so it is no longer rendered as a quota row; `is_hide` packs (hidden from the upstream UI) are filtered out.

### Optional Trae account utility (`trae-cli`)

`trae-cli` is **not needed to sign in**. Use `buddy login trae` for Trae Work login: it opens the authorization URL in a browser and completes sign-in through the local callback. `trae-cli` is a separate optional utility for checking/claiming check-in credits, viewing entitlements, and sending a test chat. From the repository, run it through the project environment:

```bash
trae-cli status            # check-in / credit status
trae-cli claim             # claim today's check-in credits
trae-cli usage             # entitlements / usage (total, used %, pack list)
trae-cli chat -m glm-5.3 -q "hello"
```

`uv sync` installs this entry point in the project virtualenv; a package install exposes it in that Python environment. Auth is loaded automatically: the Work multi-account state dir `~/.buddy-proxy/trae/` (`index.json` + one 0600 cred per account; generated/appended by `buddy login trae`, upserted by uid/refresh_token — relogin updates, a new account appends) first. The legacy single-account `~/.buddy-proxy/trae_work.json` (and `~/.ethan/trae_work.json`) is auto-migrated to account #1 on first read. Then the decrypted local Trae IDE `storage.json`. No manual token setup.

The domestic Trae Work model catalog exposes lowercase IDs so `model_order` stays consistent across providers (for example, `doubao-seed-evolving` and `deepseek-v4-pro`). Requests are translated to the case-sensitive upstream names (such as `Doubao-Seed-Evolving`) automatically. The old `kimi-k2.7-code`, `deepseek-v4-flash`, `glm-5`, and `glm-5-turbo` entries have been removed
(`glm-5.2` and `qwen-3.7-plus` are served again as of 2026-10-25 but are hidden from the listing by
generation convergence — call them explicitly as `trae/glm-5.2` / `trae/qwen-3.7-plus`).

Work channel multi-account **primary/backup failover**: account #1 by login order is preferred; account-level errors (401 credential expired / 429 quota) cool down for 60s/5min then fail over to the next. Upstream SSE quota codes (4008 quota exceeded / 4011 / 4021 / 4031) and auth codes (1001 / 4010) are mapped to 429/401 into the same classification (since 2026-10-06: previously everything passed through as 502 without switching, so with two accounts — one drained, one funded — the request still failed outright). Checkin/quota query and claim **every account**; the admin panel has `▲▼` reorder / `✕` delete (same as qoder/kimi/antigravity). With multiple accounts, the check-in status carries a per-account breakdown (`accounts`: index/name/state) and the check-in card folds each account into an **inline pill on the channel's own row** (status dot + name, tinted by state; 已签到 / 可领 / 失败 / 查询失败 and the failure reason live in the hover tooltip) — the aggregated badge alone could not tell which account actually failed. The pills used to be one line per account, which made any card carrying a breakdown taller than its neighbour and, in the old two-column grid, left the shorter card stretched to the same height with a big empty bottom (measured 2026-11-01: doubao 88px, dumate 60px, qoder 42px inside a 129px card); they were folded onto the row together with the single-column check-in card rework. Manual claims toast each account's result (who got +N, who failed). Each pill's name follows the alias > nickname > uid > id display chain (an ✎ rename shows up here too, matching the quota panels) and carries an ✎ rename button of its own. Single-account setups stay unchanged (no breakdown, same badge semantics).

**Per-account check-in device fingerprint**: the check-in API is device-scoped (one claim per device per day; error codes change with the device). The early hard-coded "ASUS TUF + windows" fingerprint (the original trae2api recipe) has been blacklisted by the upstream risk engine — under that fingerprint any *new* device fails its first claim with 9074 "当前参与用户太多" (verified 2026-10-06: switching the model string succeeds immediately; status stays fine the whole time, so it is not campaign congestion or concurrency). Each account now owns one **stable** device: the model is derived from a pool of real machine strings keyed by the account hash, and after the first successful claim the `(device_id, brand, type)` triple is pinned into `~/.buddy-proxy/trae/devices.json` (0600) so every day uses the same device; when a claim hits 9074 the next candidate device is tried automatically and the pinned record is replaced. 9095 "当前设备今日已经签到" is treated as an idempotent success (message marks it as device-already-signed).

### ZCode provider (optional)

Zhipu **GLM Coding Plan** via its Anthropic-compatible endpoint, passed through directly:

```bash
buddy start
```

Credentials come from `ZCODE_API_KEY`, `~/.buddy-proxy/zcode_api_key` (override the directory with `BUDDY_PROXY_STATE_DIR`), or `~/.zcode/v2/config.json`. `ZCODE_OPENAI_BASE` overrides the base URL. Models are listed by `/v1/models` and appear under the `zcode/` prefix (e.g. `zcode/glm-5.4`).

The model table is **static** (`DEFAULT_MODELS` in `providers/zcode.py`), not fetched from the upstream `/v1/models` — and that matters more than it looks: the anthropic endpoint's list lags the release. `glm-5.4` (shipped 2026-11-23 with the Coding Plan) appears in the OpenAI-side list (`/api/coding/paas/v4/models`, `created=1795406400`) but the anthropic-side `/v1/models` still ends at `glm-5.3-flashx-legal`, so waiting for the list to update means never seeing the new model. Measured on a lite plan (2026-11-23): 1M context (`"hello "×1,000,000` passes, ×1,100,000 gets `1261 Prompt exceeds max length`), `max_tokens` up to `131072` (`131073` gets `1210` range error), vision works through the anthropic endpoint, and tool calls come back as real `tool_calls`. There is **no** `glm-5.4-flash` / `-flashx` yet — both return `1211 模型不存在`; don't extrapolate from the 5.3 family.

Because `glm-5.4` is served **only** by zcode and its same-upstream `glm` sibling (codebuddy answers `11102`, traepat is not in that catalog), the catalog has to carry its capabilities itself: `models()` attaches `images` / `tool_call` / `reasoning` / `max_input` / `max_output` from `MODEL_CAPABILITIES`. Without that, aggregation has nothing to merge and `/v1/models` reports `supports_images: false` — the client then strips images locally before sending, even though 5.4 reads them fine. The 5.3 family deliberately stays out of that table: several channels report it, so aggregation takes the union, and a zcode-side `images: false` would narrow every channel instead.

There is no browser login to automate: the credential is an API key issued in the Zhipu console, and minting one is a manual click. `buddy login zcode` therefore just reports the current state and prints how to get a key — the console URL (<https://bigmodel.cn/usercenter/proj-mgmt/apikeys>), the plan purchase page (<https://bigmodel.cn/glm-coding>), and the three ways to configure it. Already have the ZCode CLI logged into coding-plan? That path works too; the key is read from its config.

When writing the key file, use `>` (overwrite) rather than `>>` (append): only the first non-empty line is read, so appending leaves the old key in effect and changing keys silently does nothing. Run `mkdir -p ~/.buddy-proxy` first if the directory does not exist yet.

The quota panel reads `/api/monitor/usage/quota/limit`. Its `limits[]` entries share one `type` (`CREDIT_LIMIT`) and distinguish windows by `unit` + `number`, not by the reset time: `unit=3`/`number=5` is the 5-hour window and `unit=6`/`number=1` is the monthly one. Name the windows from `unit`/`number` — deriving the name from "how far away is `nextResetTime`" gets both wrong, since the monthly window resets only a few days out (so it reads as "weekly") and the 5-hour window *has no* `nextResetTime` at all (so it degrades to a bare `CREDIT_LIMIT`). Rows are ordered smallest window first, so the 5-hour entry leads the card; ordering by `nextResetTime` instead drops the missing-timestamp 5-hour entry to the end and headlines the monthly bucket. Note the two windows are separate allowances to be read independently — they are not added together.

### ZCode Start Plan response errors

For `zcode-start/glm-5.3-flash`, a successful upstream reply must be an Anthropic Message (or a stream starting with `message_start`). An upstream HTTP 200 containing a quota/error JSON object or a stream with no valid start event now returns HTTP 429 for quota errors (including code `1308`) or HTTP 502 for malformed replies, rather than passing a misleading HTTP 200 to Claude Code. When model-order routing is configured, these pre-commit failures can fail over to the next candidate. The OpenAI-compatible streaming converter also accepts upstream SSE framed with either LF or CRLF, including line endings split across network chunks.

### GLM provider (official, optional)

The same GLM Coding Plan upstream as ZCode, but driven by **your own console-issued API key** instead of the ZCode CLI's credentials:

```bash
buddy start
```

`GlmProvider` subclasses `ZcodeProvider` — passthrough forwarding, SSE pumping, the model table and the quota endpoint are all inherited. The only difference is the credential chain: `GLM_API_KEY` or `~/.buddy-proxy/glm_api_key`, and **never** `~/.zcode` — the two channels' keys belong to independently purchased plans, and cross-reading them would bill one plan for the other's usage (and mix up the quota cards). Registered *after* zcode, so a bare `glm-*` request still lands on zcode when both are enabled; use the explicit `glm/<model>` prefix to pin the official key.

`buddy login glm` reports state and prints the key setup steps, same style as zcode (no automatable browser login — the key is minted by hand in the Zhipu console). Plan access measured 2026-10-06 (lite): `glm-5.3` / `glm-5.3-flash` / `glm-5-turbo` work; `glm-5.3-flashx` is refused with `1311 套餐暂未开放` until the plan is upgraded — the model stays in the table as a reserve, no code change needed when it unlocks. `glm-5.4` (2026-11-23) works on the same plan and is inherited from zcode's table.

### DeepSeek official provider (optional)

Straight to the DeepSeek platform's own API (`https://api.deepseek.com`) — no IDE login state or third-party plan in the middle:

```bash
buddy login deepseek      # prints where to mint the key and how to configure it
```

Credentials: `DEEPSEEK_API_KEY` or `~/.buddy-proxy/deepseek_api_key` (first line, bare value or `name=value`, mode 0600). `DEEPSEEK_BASE_URL` overrides the base for a self-hosted gateway. Enable with `--deepseek` (or `DEEPSEEK_ENABLED=1`).

This flag controls the **chat channel only**. The two tool endpoints below share the same key but are registered unconditionally — with a key configured they answer even when `--deepseek` is off, which is why `/health` reports them separately under `tools` rather than under `providers`.

| Aspect | Behavior |
| --- | --- |
| Protocols | **All three upstream-native** — `openai` → `/v1/chat/completions`, `responses` → `/v1/responses`, `anthropic` → `/anthropic/v1/messages`. Pure passthrough, zero local conversion (unlike Ark, which needs a fallback chain and back-translation) |
| Models | `deepseek-flash` and `deepseek-v4-pro` (1M context, `deepseek-flash` also takes images). The catalog is refreshed from the official `GET /models`, which returns capability metadata — context window, output limit, input modalities, effort levels — so `/v1/models` reports the real image support instead of guessing |
| Model names | The official API accepts **only** `deepseek-flash` / `deepseek-v4-pro`. Legacy or CodeBuddy-catalog spellings (`deepseek-v4.1-flash`, `deepseek-v4-flash`, `deepseek-chat`) are **aliased locally** — the upstream answers those with `400`, not a silent normalization, so the proxy absorbs the mismatch rather than handing you a confusing 400 |
| Quota | Account **balance** from `GET /user/balance` (a prepaid wallet, not a subscription plan). Reported as `remaining` with **no `total`** — there is no denominator, and inventing one would render a fake "used N%" water level. Shown as a generic quota card in the admin UI |
| Billing | Charged against the prepaid balance by token. There is **no credit-multiplier concept**, so the request log's Credit column deliberately shows `—` rather than an invented estimate |

**Bare names do not hijack existing traffic.** `deepseek-v4-pro` also exists in the local CodeBuddy catalog, and the official API is **paid** — so adding `--deepseek` must not silently reroute requests that were already going elsewhere. The channel declares `route_priority = 50`, below CodeBuddy's 100, so a colliding bare name **keeps going exactly where it already went** — whichever enabled channel declares that name, never the paid official API. That is usually the CodeBuddy static table, but not always: with `--mimo` enabled, bare `deepseek-v4-pro` resolves to `mimo`, because that channel declares the name and sets no `route_priority` (verified 2026-11-01). Write `deepseek/deepseek-v4-pro` to pin the official API explicitly. `deepseek-flash` collides with nothing and routes automatically.

### yuntoken provider (optional)

Talks to a **self-hosted OpenAI-compatible aggregation gateway** (multi-account pool with load balancing; account rotation and quota live entirely on the gateway side). To this repo it is just a passthrough upstream: a bearer key plus a model catalog.

```bash
buddy login yuntoken      # prints the two things to configure and how to verify
```

Two pieces of configuration: the key the gateway issued, and the gateway's base URL.

- `YUNTOKEN_API_KEY` or `~/.buddy-proxy/yuntoken_api_key` (first line, bare key, mode 0600)
- `YUNTOKEN_BASE_URL` or the `base_url` field of `~/.buddy-proxy/yuntoken.json`

Enable with `--yuntoken` (or `YUNTOKEN_ENABLED=1`).

| Aspect | Behavior |
| --- | --- |
| Protocols | `openai` → `/v1/chat/completions`, `anthropic` → `/v1/messages`. Both are upstream-native, so they pass straight through with zero conversion (even `thinking` blocks keep their native shape) |
| `responses` | **Not supported.** The gateway has no such endpoint, so the channel answers `501` and asks you to switch protocols instead of sending a chat request and handing back a vague 404 |
| Base URL | **No built-in default.** The gateway is your own infrastructure; hard-coding one into an open-source repo would pin somebody's deployment. When it is missing, `ensure_auth` returns a `401` that spells out the concrete steps |
| Models | The catalog comes entirely from `GET /v1/models`; there is **no default model table in code**. Upstream entries carry only `id`/`description` and **no capability metadata** (context window, tools, image input), so those fields are left unset — `images: true` would send images to an upstream that may not accept them, `false` would turn an image-capable model into text-only, and a missing field is the only honest answer |
| Refresh failure | The old catalog is kept and the error is reported; it is never cleared to an empty table (empty means every model 404s, which is far harder to diagnose than one error line) |
| Quota | Not supported (quota only exists on the gateway's own account pool) |

**Bare names do not hijack existing traffic.** The gateway catalog carries **public model names** such as `glm-5` or `deepseek-3.2` that collide with other channels' static tables here. The channel declares `route_priority = 50` (below CodeBuddy's 100), so a colliding bare name still resolves to **the channel that already declares it**; write `yuntoken/<model>` — e.g. `yuntoken/claude-opus-4.6` — to pin the gateway explicitly. That way adding `--yuntoken` never silently reroutes existing bare-name traffic onto another billing path.

### Config-driven generic upstream channels

The settings dialog (the gear in the top bar) includes **Generic upstream channels** for any OpenAI Chat Completions or Anthropic Messages-compatible service. Choose **Add channel**, enter the channel ID, base URL, protocol, authentication mode, API key, and model catalog. Saving atomically writes local configuration and hot-registers the provider without restarting the proxy.

- Config file: `~/.buddy-proxy/generic_relays.json` (no keys; mode 0600)
- Key file: `~/.buddy-proxy/generic_relays/<channel-id>.key` (mode 0600); `api_key_env` is also supported
- Each model can expose a public alias while `upstream_id` keeps the real downstream model name in local configuration
- The form can fetch candidates from the upstream `/models` endpoint and add them in one click; image/tool/reasoning checkboxes declare capabilities, not reasoning effort levels
- Renaming a channel ID migrates its key file and references in default model, disabled providers, and model order
- Address a model as `<channel-id>/<public-model-id>`, e.g. `custom-relay/chat-model`
- Forwarding remains a thin passthrough: OpenAI uses `/v1/chat/completions`, Anthropic uses `/v1/messages`; streaming, error statuses, and response bodies are passed through unchanged
- The code ships no concrete URL, model, or credential; admin APIs remain local-only

### Ark provider interface (`providers/ark.py`)

`ArkProvider` does exactly three things: **read local config → pick the upstream endpoint → translate per client protocol**. It ships **no default model table and no key** — Ark bills per custom inference endpoint (`ep-...`), and endpoint IDs are account-private, so baking them into code would be both over-reaching and unmaintainable.

| Aspect | Behavior |
| --- | --- |
| Config | Model table: `~/.buddy-proxy/ark.json` (`{"base_url"?, "models":[{"id","endpoint"\|"model",...}]}`); key: `ARK_API_KEY` > `~/.buddy-proxy/ark_api_key` (bare key on the first line, 0600); base_url: `ARK_BASE_URL` > file > Beijing default |
| Config tolerance | Missing file / broken JSON / invalid entries (no `id`, no endpoint, duplicate `id`) are **skipped, not raised**; the table may end up empty, and `ensure_auth()` (401) points at both files |
| Upstream choice | `ARK_UPSTREAM_PROTOCOL=auto` (default) tries `/responses` first and downgrades to `/chat/completions` **only** on `404 + InvalidEndpointOrModel*`, memoized for the process; `responses` / `chat` force a choice. 400/401/403/429 **never** downgrade |
| Request | Always `stream: true`; chat upstream gets `stream_options.include_usage` injected (without it usage never arrives); responses upstream goes through `codex.projection.chat_to_responses_request` |
| Response (`openai`) | chat upstream → pass through; responses upstream → `ResponsesToChatStream` folds it into chat chunks. Non-streaming returns `chat.completion` |
| Response (`responses`) | responses upstream → verbatim pass-through; chat upstream → `ResponsesStreamConverter`. Non-streaming returns a `response` object |
| Response (`anthropic`) | Reuses `protocols.anthropic_adapter.sse_to_anthropic_stream` (the same event machine as dumate: thinking / tool_use / usage minus cache reads); non-streaming returns one Message |
| First-event gate | One gate on the parsing path (`_iter_upstream_events`) **and one on the pass-through path** (`_pass_through_stream` → `_gate_inband_error`); an upstream 200 carrying in-band errors becomes an `HTTPException` |
| Error passthrough | Upstream ≥400: `aread()` then `aclose()` (otherwise the real error body is lost), status and body passed through verbatim; network error → 502, timeout → 504 |
| Public model name | Always `ark/<id>` (in `message_start.model` and `response.model`); neither `ep-...` nor the platform model behind it leaks |
| Quota | `quota()` is always `None` — no public balance API, so no card and no invented numbers |

### MiMo provider (optional)

Xiaomi **MiMo** (platform.xiaomimimo.com), exposed under the `mimo/` prefix (`mimo-auto`, `mimo-pro`):

```bash
buddy start
```

Two auth modes, tried in order:

1. **API key** — `MIMO_API_KEY` (plus `MIMO_BASE_URL` to pick the billing / token-plan host), `~/.mimocode/auth.json` (written by MiMo Desktop's "API Key" mode), or `~/.buddy-proxy/mimo_api_key.json`.
2. **Xiaomi SSO** — sign in with `buddy login mimo` (credentials land in `~/.buddy-proxy/mimo_account.json`); if you have never logged in, the proxy falls back to reusing the login state of an installed **MiMo Desktop** app. Either way it performs the same two-stage exchange the app does to obtain a short-lived `serviceToken`; tokens are refreshed automatically and a stale one is retried once. No clipboard or cookie export needed.

```bash
buddy login mimo     # opens a browser; the CLI picks up the result automatically
```

#### Sign-in (`buddy login mimo`)

Log in with a Xiaomi account in the browser — **nothing to paste, nothing to do back in
the terminal**. Same shape as `buddy login qoder` (device flow): generate a login link →
open the browser → long-poll for the result → write `~/.buddy-proxy/mimo_account.json` (`0600`).

> **Why not a local callback server** (the way `buddy login trae` works): Xiaomi's
> `callback` parameter is **server-side signed** and only whitelisted domains are accepted.
> A self-hosted `http://127.0.0.1:xxxx/cb` is rejected outright — `{"code":10025,
> "desc":"Callback连接不合法"}` — and so is Xiaomi's own `https://account.xiaomi.com/sts`
> (the signature is recomputed per request and can't be forged). So this uses the official
> `longPolling/loginUrl` endpoint instead (**no `callback`**, ticket-based).

Two details worth knowing (both found the hard way, 2026-09):

- **`loginUrl` is an API endpoint, not a page.** Opening it in a browser shows a raw
  `{"code":70016,"desc":"登录验证失败"}` blob. The real sign-in page (a SPA that renders
  the QR code client-side) is in that same response's `location` field
  (`account.xiaomi.com/fe/service/login?...`) — the CLI follows one hop to get it.
- **A browser User-Agent is required.** With a client UA the request 302s instead of
  returning the `location`-bearing body.

The ticket is valid for **300 s** (Qoder's device flow gets 10 minutes). The CLI pins its
poll deadline to that `expires_in` rather than a fixed constant — once a ticket expires,
the long-poll still hangs without returning any error, so there is nothing to react to but
your own clock.

Credential precedence: **the file written by the login flow wins**, and only if it's absent
does the proxy fall back to the desktop cookie DB — so a **fresh machine works without MiMo
Desktop installed**, and machines that do have it behave exactly as before. API keys still
outrank both (if you have one configured, logging in has no effect).

MiMo is OpenAI-shaped upstream, so requests are forwarded as-is — **except** Anthropic (`/v1/messages`) clients such as Claude Code, where the response is converted back into Anthropic events (streaming `message_start` / `content_block_delta` / `message_stop`, plus `thinking` and `tool_use` blocks) because MiMo has no native Anthropic endpoint.

The admin UI shows a quota panel with two rows: **weekly quota used** (the upstream reports *remaining* percent, which the UI converts to used) and **plan validity** (days elapsed out of the plan term). Note the two are different periods: the quota window is **7 days anchored at the subscription start**, while the plan term is usually **30 days**.

> `--mimo` is only needed when you want this channel; without it the provider is not registered and `mimo/...` model names fall through to the fallback provider.

### Qoder provider (optional)

Alibaba's **Qoder** IDE (qoder.com global / qoder.com.cn CN), exposed under the `qoder/` prefix:

```bash
buddy start
buddy login qoder     # device flow (PKCE S256); picks the region interactively
```

The client talks to Qoder's **COSY-signed** face (`/algo/api/v2/service/pro/sse/agent_chat_generation`) — the same endpoint the official IDE uses, and the only one serving the Qwen3.8 models. Signing is reimplemented in pure Python (no extra dependencies, no vendored wasm): `Authorization: Bearer COSY.<payload>.<sig>` plus the mandatory `Cosy-User` header, with the request body in Qoder's custom-alphabet encoding. Global and CN both need signing — the region only changes *how the token is obtained*.

**Model names are lowercase real names**, not the upstream codenames:

| Model id | Upstream key | Notes |
|---|---|---|
| `qoder/qwen4-max` | `qmodel_latest` | newest Qwen (0.4×, 1M context); the upstream key used to be `Qwen3.7-Max` — renamed in place 2026‑11‑17, so `qwen4-max` is the public id |
| `qoder/qwen3.8-max` | `qmodel_38max` | reasoning + vision (currently 0.2× — off-peak promo) |
| `qoder/qwen3.8-flash` | `qfmodel` | reasoning + vision |
| `qoder/glm-5.3` / `qoder/glm-5.3-flash` | `gmodel` / `gfmodel` | |
| `qoder/kimi-k3.1-pro` | `kmodel_latest` | |
| `qoder/minimax-m3.1-flash` | `mmodel` | |
| `qoder/deepseek-v4-pro` | `dmodel` | |
| `qoder/auto` | `auto` | platform-routed tier — the only tier upstream actually has; currently gated off upstream (directory `enable=false`) |

Older models (Qwen3.7 series, GLM-5.2, Kimi-K2.8-Preview, Qwen4-Max-Preview, Cantus, Sonus, DeepSeek-Flash) are **hidden from the list but still callable** — just less clutter in `/v1/models`. All three spelling forms work: the public id, the official display name (`Qwen3.8-Flash`), and the raw upstream key (`qfmodel`); the upstream key is echoed back as `upstream_key` for troubleshooting.

**The model catalog is per-account and region-scoped** — a full account reports all 14 models while a restricted one may only see the Qwen3.8 pair (risk control; the gate is account-level, and it has been seen to drift). `refresh_models` therefore walks **every account in this provider's region** and publishes the union ("at least one account supports it"); a background loop fetches it on startup and re-fetches every `CACHE_TTL_S` (the catalog lives in memory only — without the warmup a restart used to leave the list at the bundled static fallback, which is how the UI once showed just 2 qoder models). When specific accounts lost specific models, the per-model allowlist lives in `qoder/models.json` (shipped next to the provider): entries `{"id": "glm-5.3", "accounts": ["<uuid>", ...]}` list the account ids (UUIDs, shown on the account card) that **support** the model — a model not listed, or `accounts: "all"`, means every account. Forwarding **skips** accounts that do not support the requested model (no cooldown, no failure — the account is healthy, it just lacks the entitlement) and fails fast with 404 when no account supports it at all, instead of paying a slow read-timeout / in-band 400 per unsupported account. The bundled fallback catalog mirrors the full-account measurements (third-party models restored with measured price factors); the admin UI tags limited models 「部分账号」 (hover for the supporting accounts) and each qoder account card notes its restrictions with the full model list in a hover tooltip. Editing the JSON requires a restart (loaded once, deliberately static).

**Qoder Global (`qoderintl`)** is registered when Buddy starts with `--qoder` and a Global Qoder account already present. It has a separate quota card and check-in row, while reusing Qoder's quota and campaign check-in implementation. The Intl quota card is read-only and intentionally does not call the CN-only account reorder/delete APIs; account cards are titled by account name (alias first) so multiple Global accounts are distinguishable. If a Global account is added after Buddy has started, restart Buddy so the provider is registered; no separate UI sign-in implementation is needed.

Anthropic clients (`/v1/messages`, e.g. Claude Code) are supported: the proxy converts the OpenAI-shaped upstream stream into `message_start` / `content_block_delta` / `message_stop` events, including `thinking` blocks from the model's reasoning output.

Three upstream quirks are normalised per-message in `_build_upstream` before sending (all
would otherwise reject the whole request, and all are Qoder-specific — the shared converter
is left alone):

- **`developer` role is rejected at deserialisation** — rewritten to `system`, and its
  `tool_calls` (if any) dropped: `tool_calls` may only hang off an `assistant` message, so a
  `system` message carrying them poisons the `tool` reply that follows.
- **A message carrying `tool_calls` may not have `content: null`.** Anthropic's tool_use-only
  turn converts to exactly that, so any session that had *used a tool* failed while a plain
  question succeeded. The upstream's error for this is misleading — it reports
  `Messages with role 'tool' must be a response to a preceding message with 'tool_calls'`,
  which sends you hunting in the tool-pairing code — so it is rewritten to `""` here.
  The rewrite keys off `tool_calls` rather than the role, and runs *before* the `tool_calls`
  are stripped above; a plain `content: null` assistant turn is legal and left untouched.

Upstream in-band errors carry the real cause in a `details` field (`message` alone is just
`Error in upstream response`); `_describe_upstream_error` surfaces it, and failures are
returned in Anthropic's `{"type":"error","error":{...}}` shape so Claude Code recognises them
as terminal instead of retrying ten times.

### Per-request credit cost

Qoder's upstream returns the **exact** amount charged, so nothing is estimated: every SSE
stream ends with a usage chunk carrying `credits`, `original_credits` and `billable`
alongside the token counts. The proxy reads it through and the admin UI's **Credit** column
shows it directly (2 decimals; the full-precision value stays in `logs/metrics.jsonl`).

Note the field is spelled **`credits`** (plural) here and **`credit`** (singular) on
CodeBuddy — reading only one silently drops the other channel's data, which is exactly why
Qoder requests used to log `credit: null`. `core/metrics._credit_field` accepts both, plus
`original_credits` as a fallback.

**Cached tokens are nearly free**, which is why a request with a huge input column can still
cost almost nothing. Measured on a live account:

| input | cached | uncached | output | credits |
|---:|---:|---:|---:|---:|
| 164,166 | 163,968 | 198 | 525 | 0.124 |
| 12,030 | 0 | 12,030 | 505 | 0.312 |

So ~136k-input requests billed at 0.07–0.13 are expected, not a bug: roughly 99% of the
input hit cache.

### Daily activity credits (check-in)

Qoder runs a **daily "claim 100 Credits" campaign** (the popup the desktop app opens on
launch). It is served from a different face than chat — `{openapi}/sash/api/v1/me/campaigns` —
and, unlike `/algo/**`, it **needs no COSY signature**: a plain `Authorization: Bearer <dt-token>`
works (the desktop app calls it from the Electron main process, logged as `requestSource: "native_main"`).

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/sash/api/v1/me/campaigns` | list campaigns + claim status |
| `GET` | `/sash/api/v1/me/campaigns/{id}/reward` | grant result |
| `POST` | `/sash/api/v1/me/campaigns/{id}/claim` | **claim** |

The Qoder channel declares `supports_checkin`, so it shows up in the admin UI's
**打卡 & 额度** panel next to CodeBuddy and is included in auto check-in. With multiple
accounts, status is checked per account and shown as a breakdown, so a first account with
only `VIEW_DETAILS` cannot hide a later account's check-in reward; a manual claim selects
the first claimable account in priority order. If the upstream returns only non-claimable
campaigns such as `VIEW_DETAILS`, the UI says an activity exists but has no claimable
check-in reward, rather than incorrectly saying there is no activity.

**Check-in campaigns are targeted per machine fingerprint** (verified 2026-10-07, both CN
and Global): the upstream only hands today's `CLAIM_BENEFIT` entry to devices it recognizes
via the `Cosy-Machine*` headers. With only a static `machine_id`, an account that has never
been claimed through the proxy (e.g. only used on the desktop app) gets a campaign list
without the check-in entry — the desktop app, same account, still sees it, and the panel
wrongly reports "activity exists but no claimable check-in reward". The proxy now mirrors the
desktop: it shells out to the app-bundled `runtime-info` native binary (under
`Contents/Resources/umid/` of `/Applications/Qoder.app` / `Qoder CN.app`) to generate a
per-account fingerprint and sends the real `Cosy-MachineToken/Code/Type`. Without the binary
(desktop app not installed) or on failure it falls back to the static headers — accounts
already registered with the static fingerprint keep working, fresh ones will not see the
campaign. Paths can be overridden via the `QODER_UMID_BIN` / `QODER_UMID_BIN_CN` env vars. A second, read-only fallback covers the remaining process-session targeting case: if the direct `/sash` result still contains no `CLAIM_BENEFIT`, the proxy scans the newest 2 MiB of the installed desktop app's fresh `main.log` and imports only a current-window entry whose payload `uid` exactly matches the account. A direct claim entry always wins; stale logs, another uid, malformed rows and future/expired windows are ignored, and a desktop claim replaces only the same-id `VIEW_DETAILS` placeholder.

Three behaviours worth knowing (all verified against a live account, 2026-09):

- **It is per-day, keyed by a new campaign id.** The window is literally `10:00 → next 09:59`
  (UTC+8), and `campaignKey` increments daily (`act-20260923-556` → `-557`), with `campaignId`
  a fresh UUID each day. Always re-list; never cache the id across a day boundary.
- **Claiming is idempotent.** Re-claiming an already-claimed campaign returns
  `200 {"status":"CLAIMED","replayed":true}` — that is a *replay*, not a new grant
  (`claimedAt` is the past one). Only `replayed: false` means credits were actually granted.
- **Don't trust the top-level `claimable` flag** to decide whether to claim: it also covers
  `VIEW_DETAILS` campaigns and unopened windows. The real test is per entry:
  `actionType == "CLAIM_BENEFIT" && claimStatus == "CLAIMABLE"`.

Activity grants like these land in `/api/v2/quota/usage` as **dedicated resource packages**
(`dedicatedResourcePackages`), which coexist with the subscription quota and add-on packs —
they are part of the account's total allowance, each with its own (earlier) expiry. The admin
UI's quota panel shows every available package as its own row, so the total matches what the
account really has; packages with `available: false` (expired/invalidated) are skipped.

> `--qoder` is only needed when you want this channel; without it the provider is not registered and `qoder/...` model names fall through to the fallback provider.

### Gemini provider (optional)

Google's **Gemini CLI** free quota (Code Assist for individuals), exposed under the `gemini/` prefix:

```bash
buddy login gemini   # Google OAuth (PKCE + local callback)
buddy start
curl http://127.0.0.1:8787/v1/chat/completions -d '{"model":"gemini/gemini-2.5-flash","messages":[...]}'
```

The gateway talks to the same `v1internal:generateContent` endpoint as the real gemini CLI, with the CLI's own request fingerprint (UA, `x-goog-api-client`, no `safetySettings` — see `src/buddy_proxy/gemini/README.md` for the full alignment table and the risk notes).

**Cache hits are reported** — upstream `usageMetadata.cachedContentTokenCount` maps to OpenAI's `prompt_tokens_details.cached_tokens` (`prompt_tokens` already includes the cached part, OpenAI convention — no deduction here). The Anthropic-protocol exit converts it to `cache_read_input_tokens` and discounts `input_tokens` accordingly, so the request log's cached-token column fills in too. The gemini and antigravity channels share these converters, so both get it at once.

**Login is interoperable with the local `gemini` CLI** — both sides use the same OAuth client, so the credentials are mutually recognized:

- After `buddy login gemini` succeeds, the credentials are written back into `~/.gemini` in the CLI's own format (`oauth_creds.json`, `settings.json` auth type, `google_accounts.json`) — the `gemini` command has a login state immediately, without running its own login.
- When `~/.gemini/oauth_creds.json` already holds a usable login, `buddy login gemini` offers to reuse it (default yes, no browser round-trip); expired access tokens are refreshed with the same OAuth client, and onboarding is completed automatically.

Start the proxy with the configured defaults using `buddy start`. Models (free tier, community-measured: ~250 req/day flash / ~100 req/day 2.5-pro, upstream 429s pass through as-is):

| Model id | Upstream | Notes |
|---|---|---|
| `gemini/gemini-2.5-flash` / `-pro` / `-flash-lite` | Gemini 2.5 series | list lives in `src/buddy_proxy/gemini/models.json` (`verified` flags update after a real run) |
| `gemini/gemini-3-pro-preview` / `gemini-3-flash-preview` | Gemini 3 preview | may 404 until Google enables the channel for the account |

Free-tier prompts may be reviewed by Google for training (the onboarding response says so) — keep sensitive content off this channel.

> `--gemini` is only needed when you want this channel; without it the provider is not registered and `gemini/...` model names fall through to the fallback provider.

> **Note (Oct 2026):** Google product-retired the Gemini CLI free tier on 2026-06-18 (`UNSUPPORTED_CLIENT` at onboarding; confirmed with the official CLI 0.33.1/0.62.0 as well). Personal/free accounts should use the Antigravity channel below; this gemini channel keeps working for standard-tier (paid/`GOOGLE_CLOUD_PROJECT`) setups.

### Antigravity provider (optional)

Google's **Antigravity** quota (the official successor to the Gemini CLI free tier; both personal free and Google AI Pro tiers land here), exposed under the `antigravity/` prefix. One OAuth login unlocks **Gemini 3.x, Claude Sonnet/Opus and GPT-OSS** models; quota is two independent pools (a Gemini group and a Claude/GPT group), each with a weekly + 5-hour rolling limit shared by the models inside the group:

```bash
buddy login antigravity   # Google OAuth (PKCE + local callback); reuses the local agy CLI login if present
buddy start
curl http://127.0.0.1:8787/v1/chat/completions -d '{"model":"antigravity/claude-sonnet-5-5","messages":[...]}'
```

**Login imports from the local `agy` CLI (official Antigravity CLI)** — agy keeps its OAuth token in the system keychain (`security find-generic-password -s gemini -a antigravity`), and `buddy login antigravity` offers to adopt it directly (default yes, no browser round-trip; expired access tokens are refreshed with the same OAuth client, onboarding completed automatically). The import is read-only — agy has no plaintext config files to write back.

The gateway talks to `cloudcode-pa.googleapis.com/v1internal:streamGenerateContent` (daily endpoint first, prod fallback) with the Antigravity client fingerprint (`X-Client-Name`, identity system-instruction and request envelope per the community-verified shape — see `src/buddy_proxy/antigravity/README.md`). Upstream only accepts the variant names from its `fetchAvailableModels` list (bare `gemini-3.x` names get a fake 429), so `reasoning_effort` maps to the `-low/-medium/-high` suffix per the model table (`efforts`/`default_effort` in `models.json` — e.g. `gemini-4-hydrogen` defaults to `-high` (also `-xhigh`), `gemini-3.8-flash` sends as `gemini-3.8-flash-tiered`, `claude-opus-5-5` as `claude-opus-5-5-medium`, `gpt-oss-120b` as `gpt-oss-120b-medium`). The models-tab refresh walks every available account, unions its `fetchAvailableModels` results, strips only recognized effort suffixes (never identity-bearing endings such as `-thinking`/`-image`/`-agent`), preserves hand-verified metadata for known entries, and makes newly discovered models immediately routable. The public model ids never move: family variants returned upstream (`gemini-4-hydrogen-xhigh`, `claude-opus-5-5-medium`) are folded back into the static entry via the longest family prefix, so `/v1/models` keeps exposing the base names clients are configured with. Kimi uses the same UI capability against its official `GET /v1/models`; both catalogs are instance-local and keep the previous snapshot when all accounts fail. Antigravity also hard-rejects **agent-framework** self-identifications in `systemInstruction`, not just competitor models: dsh (DeepSeek Harness) sends `You are an AI agent powered by DeepSeek Harness.` as its first line and every request came back as a one-event `429 RESOURCE_EXHAUSTED` with no reason (measured 2026-11-15; replacing that single sentence with `You are the assistant.` in the same 4 KB prompt returned 200, and zero-width spaces do not get past it). `scrub_identity` therefore swaps the whole dsh prompt for the same short behavioral-contract summary the CodeBuddy channel already uses — see `src/buddy_proxy/antigravity/README.md`.

**Thought signatures survive protocol conversion** — gemini models return a `thoughtSignature` on every `functionCall` part and the upstream then *requires* it back on multi-turn tool calls (missing → `400 Function call is missing a thought_signature`); the claude/gpt-oss models instead require `functionCall.id` and `functionResponse.id` to be sent back as a pair. The signature only has a home in an OpenAI-only field, so an Anthropic client (Claude Code etc.) would drop it — the gateway therefore loops it through the one channel both protocols faithfully round-trip, the tool-call id: responses mint a unique id and stash the signature + function name in a small in-process LRU (`gemini/thought_signature.py`), requests restore by id, pair the `fc.id`/`fr.id`, and fall back to the upstream-accepted sentinel `skip_thought_signature_validator` when the cache misses (e.g. after a gateway restart). All three behaviors verified against live upstream 2026-10-03 (matrix in the module docstring).

**Measured latency and rate limits (2026-11-15, two free-tier accounts, direct to upstream)** — TTFT p50, same short prompt, `maxOutputTokens=4096` (anything small gets eaten by thinking tokens and returns an empty body): `gemini-2.5-flash` ≈1 s, `gemini-3.5-flash-lite` ≈1 s, `gemini-3.8-flash` 7–10 s, `gemini-4-hydrogen-xhigh` 9–14 s, `gemini-4-hydrogen-high` ≈11 s, `gemini-4-argon` 80–86 s (separate weekly pool, and it queues behind other requests — a second call was slower than the first), `claude-sonnet-5-5-medium` ≈1.7 s, `claude-opus-5-5-medium` ≈3.7 s, `gpt-oss-120b-medium` ≈1.4 s. Bursts of **20 req/s for 5 s (100 calls)** on `gemini-2.5-flash` and `gemini-3.5-flash-lite` returned 100/100 × 200 — the rate ceiling was never reached, and TTFT did not degrade. The pool's `remainingFraction` cannot predict queueing (it read ≈1.0 while `gemini-3.8-flash` waited 30–70 s for first byte); measure, don't trust the bar. Removed from the catalog on that date because they are no longer routable (2026-11-15, every default effort re-tested): `gemini-3.1-pro` (404 `NOT_FOUND` on `-low`/`-high`), `gemini-3.6-flash` (bare name 404; `-medium` 429 on both accounts, then hanging >5 min), `claude-sonnet-4-6` / `claude-opus-4-6-thinking` (HTTP 200, but the body is the shell "Claude Opus 4.6 is no longer available. Please switch to Claude Opus 5.5."). Full tables and the reproducer (`tools/bench_antigravity.py`) are in [`docs/antigravity-bench.md`](docs/antigravity-bench.md).

Models (verified against a real account; list lives in `src/buddy_proxy/antigravity/models.json`):

| Model id | Upstream name | Notes |
|---|---|---|
| `antigravity/gemini-4-argon` | `gemini-4-argon-medium` (default) / `-low` / `-high` | **own weekly pool** (not shared with the Gemini group); heavy reasoning only — first byte 35–86 s |
| `antigravity/gemini-4-hydrogen` | `gemini-4-hydrogen-high` (default) / `-low` / `-medium` / `-xhigh` | Gemini group quota; TTFT does not track the effort tier (low was the slowest at 34 s). The tier is **not part of the model id** — request `reasoning_effort` instead (default `high`); `antigravity/gemini-4-hydrogen-xhigh` is an unknown model |
| `antigravity/gemini-3.8-flash` | `gemini-3.8-flash-tiered` (default `tiered`) / `-low` / `-medium` / `-high` | Gemini group quota; `-tiered` is the auto tier, the fixed tiers also work |
| `antigravity/gemini-3.1-flash-image` | `gemini-3.1-flash-image` | Image generation via `chat/completions`; the image comes back in `choices[0].message.images[]` (Anthropic exit: `image` content block) |
| `antigravity/claude-opus-5-5` | `claude-opus-5-5-medium` (default) / `-low` / `-high` | Claude/GPT group quota; uses bare-`claude-*` + effort |
| `antigravity/claude-sonnet-5-5` | `claude-sonnet-5-5-medium` (default) / `-low` / `-high` | Claude/GPT group quota |
| `antigravity/gpt-oss-120b` | `gpt-oss-120b-medium` | Claude/GPT group quota |

Removed on 2026-11-15 after re-testing every effort tier against a real account: `gemini-3.1-pro` (404), `gemini-3.6-flash` (404 / 429 / hangs), `claude-sonnet-4-6` and `claude-opus-4-6-thinking` (200 but the "no longer available" shell). The first two families were also added to `blocked_prefixes`, so a catalog refresh cannot pull them back in.

Quota shows up in the admin panel when `fetchAvailableModels` is reachable: one bar per group (the tightest model's watermark inside the group), remaining on a 0–1000 scale (e.g. `989.9 / 1000`) with the next reset time. Not reachable (or not logged in) it degrades to a static note.

**Per-request Credit in the request log** — the upstream exposes no credit field and no public deduction formula, so the only billing signal is the pool watermark `quotaInfo.remainingFraction`. Each request's value is the **drop between the watermark read when it finishes and the previous reading** (×1000, a **calibrated** factor, not an official rate). The reading must come from a **pinned keep-alive connection**: it is cached per connection/edge node, so fresh connections return different snapshots (`0.7551521 / 0.7562798 / 0.7592398`, sometimes rising again); on one pinned connection it falls monotonically request by request (`0.7562798 → 0.75617707 → 0.7560655 → 0.7559592 → 0.7558411`), and the step matches that request's size (1 token ≈ 0.0000015, 4393 tokens ≈ 0.0008). It is still **coarse**: the watermark carries 4 significant digits, same-sized requests measured 0.11 / 0.12 but also 6.41, and the upstream sometimes refills on its own (idle 30 s measured +0.0014). A refill, an unreadable watermark or a sub-rounding drop is recorded as `—` rather than 0, and a refill rebases the baseline so the next drop is not inflated. Read it as an order of magnitude, not an invoice.

**Multiple accounts with automatic failover** — run `buddy login antigravity` again with a different Google account to append a backup (logging in with the same email just refreshes that account's credentials and keeps its priority). Accounts are tried in priority order, which starts as login order and can be **rearranged from the admin panel**: hovering an account card in the Antigravity panel reveals ▲▼ buttons (multi-account only) that resubmit the full account id list to `POST /ui/api/antigravity/accounts/order` and rewrite `priority` to 0..n-1 — a partial or duplicated list is rejected with 400; `added_at` (the login fact) is preserved. The quota cache key carries `priority` (`quota_epoch`), so a reorder invalidates the cached allowance snapshot and the next refresh shows the new order — and the panel now actually swaps on the spot: the post-write refresh waits out any in-flight request and re-issues a real refetch instead of being trumped by the stale pre-write response. Each account card also carries a **↻ refresh** button (same on the kimi panel): `POST /ui/api/benefits/refresh` invalidates just this channel's quota cache and re-queries immediately (`benefits.invalidate_quota`, prefix-based so epoch-suffixed keys die too; checkin state is untouched), no need to wait out the 5-minute TTL. The card title row's **✎ rename** button (same on qoder/kimi/antigravity quota cards and the trae per-account check-in rows) opens a modal to edit the **display name** (`alias` via `POST /ui/api/{qoder|kimi|antigravity|trae}/accounts/rename`): display-only — credentials and priority are untouched, empty input restores the default name (email / official nickname). The alias is a separate index field: re-login (upsert only rewrites the named `nickname`/`name`/`email` keys) and the index self-heal rewrite (`kept.append(AccountRef(...))` is the one place fields are rebuilt from an entry) both keep it; display names use one chain everywhere (alias > name/email/nickname > id) on quota cards and check-in rows alike. Note the upstream reading semantics: `fetchAvailableModels`'s `remainingFraction` only drops as usage **approaches** the pool cap — light daily use still reads 1.0, so a full-looking bar does not mean zero consumption (the consumption-driven 5h `resetTime` is what shows the pool was actually touched). When the primary hits 429 (quota) / 403 / dead credentials it is put on an in-memory cooldown (429 honors `Retry-After`, default 5 min; plain 403/credential issues 60 s; **403 "Verify your account to continue." means Google has blacklisted the account** — it still logs in fine but the upstream rejects everything, so it cools down for 6 hours and the panel subtitle flags it as "疑似拉黑 / likely blacklisted") and the next account takes over; the request itself is replayed on the fallback transparently. Business 4xx (bad model name etc.) is passed through without switching. In-memory cooldowns only — nothing is persisted, a restart re-probes every account. When all accounts are cooling down, forwarding fails fast with 429; when every account was tried and failed, the error spells out each account's state (who is quota-cooling for how long, who looks blacklisted) instead of just the last HTTP error. **Upstream timeouts are tiered** (measured 2026-10-03: first byte p50 4.8 s / p90 13 s / p99 57 s on successes, non-stream successes max 16 s — while the old 600 s read timeout made each hung call burn 10 minutes): streaming 90 s (cap between consecutive reads — covers both a stalled pre-first-event gate and a stalled mid-stream), non-streaming 120 s (effectively the total cap), connect 15 s. Timeouts and network errors no longer break failover (they used to raise 504/502 straight through the account loop): the current account gets a short 60 s cooldown and the next account retries (during a machine-wide outage every account cools briefly = channel-level fail-fast, re-probed automatically); clean EOF still cools nothing. The failover loop also carries a 180 s **attempt budget** — once earlier accounts have burned the time, no new attempt is opened (already-committed streams are unaffected; a stalled stream is bounded by the read timeout instead). Streams never double-bill: the first upstream event is held back, and an in-band 429/403 error before any semantic event switches accounts; once real content has started, the stream is never replayed. **Empty responses are no longer successes** (2026-11-16): upstream occasionally finishes with `finishReason: STOP`, zero output tokens and only `thought: true` parts (or no candidates at all). The gate used to commit on any `candidates`, so the client got a "successful" response with nothing in it — dsh classified that as `EMPTY_RESPONSE`, retried five times and aborted the turn (reproduced on `gemini-4-hydrogen` with a long context, turns 6–8). The gate now commits only on **real payload** (`text` / `functionCall` / `inlineData`), keeps waiting through pure thinking, and treats a `finishReason` with no payload or an EOF before payload as an empty response: switch accounts without cooling (it is not this account's fault), and when every account comes back empty, return an explicit 502 `antigravity <model> stream returned no content`. Non-streaming responses go through the same `_has_real_payload` check. The gate opens the response's line iterator exactly once (httpx streams are single-consume — reopening raises `StreamConsumed` and silently drops everything after the buffered lines, which used to blank claude streams entirely); both the replay adapter and the pre-switch drain continue that same iterator.

Credentials live under `~/.buddy-proxy/antigravity/` (`index.json` + one 0600 JSON per account, cap 8). The legacy single-account `~/.buddy-proxy/antigravity_oauth.json` is migrated automatically as account #1 on first access (old file kept as backup). Remove an account via the ✕ button on its card (`POST /ui/api/antigravity/accounts/delete`, confirmed through the in-app modal, not the browser's `confirm()`): index entry, cred file and cooldown marks go together — cleaner than hand-deleting the JSON (which the index self-heal also tolerates). The admin UI shows a dedicated Antigravity panel (Trae-PAT style): one block per account — titled with the account name — the ✎ alias when set, the email otherwise — subtitled with its status (cooldown / likely-blacklisted / missing-project) — followed by that account's own quota bars, while the panel header lists every pool's remaining quota in order separated by `/` (either single-account or summed per pool across accounts, with hover tooltips showing each pool name and used percentage). Quota snapshots invalidate immediately when the account list changes (cache key carries an account fingerprint), so a freshly added account never shows stale single-account data.

> `--antigravity` is only needed when you want this channel; without it the provider is not registered and `antigravity/...` model names fall through to the fallback provider.

### Codex provider (optional)

Turns a **ChatGPT subscription** (Plus / Pro / Team / Free) into an upstream channel, addressed as `codex/<id>`:

```bash
buddy login codex    # browser OAuth (loopback callback on 1455); paste the callback URL if no browser
```

- **No Codex CLI required.** Login uses OpenAI's public OAuth client (PKCE S256) — the same authorization Codex CLI uses — so it works on a machine that never installed Codex. Conversely, an existing `~/.codex/auth.json` can be pasted into the admin panel's "导入账号" dialog (or imported from another machine).
- **Protocol.** The upstream speaks the **Responses** API (`https://chatgpt.com/backend-api/codex/responses`, SSE), unlike every other channel's Chat Completions. The channel ships a bidirectional projection: requests are converted chat → Responses (system → `instructions`, tools flattened, assistant-history reasoning is *not* replayed since Responses reasoning items need an upstream signature); responses are dispatched per entry point — `openai` converts Responses SSE to chat deltas, `responses` passes the upstream stream through untouched, `anthropic` converts further into Anthropic events.
- **Multi-account failover.** Logging in again with another ChatGPT account appends a backup. 401 forces one token refresh and then switches; 429/403 cool the account down (`Retry-After` honored) and switch; 5xx passes through without switching. OpenAI **rotates `refresh_token`** — the new RT is persisted immediately. The admin panel offers ▲▼ reorder, ✎ rename, ✕ delete and import.
- **Quota.** The ChatGPT backend exposes no public quota endpoint, so the card only shows each account's plan tier and login state instead of inventing a `used_percent` (the `rate_limits` parser hook lives in `codex/upstream.py::parse_rate_limits`).
- **SSE-only upstream.** `/responses` requires `stream: true` and `store: false` (anything else is a flat 400). Non-streaming clients (no `stream` on `/v1/chat/completions` or `/v1/messages`) are therefore sent upstream as a stream and aggregated from `response.completed` — same results as a direct call.
- **Catalog + “refresh”.** Chat models come from `GET /backend-api/codex/models?client_version=` (the table is generation-gated by client version, so an old version hides new models — we pin `0.159.0`), keeping only `visibility=list` and `supported_in_api!=false`. The model page's refresh button re-fetches with the current account and writes `~/.buddy-proxy/codex/models.json` (a runtime snapshot that takes precedence over the bundled `codex/models.json`; repository files stay untouched). An empty upstream answer keeps the old snapshot instead of wiping the catalog. Currently visible: `gpt-6.1-sol` (default, 500K context), `gpt-6-astra`, `gpt-6-sol`, `gpt-6-luna`, `gpt-5.6-sol`, `gpt-5.6-terra`, `gpt-5.6-luna`; `gpt-reserve` / `codex-auto-review` are internal (`visibility=hide`) and not listed.
- **Image generation.** `gpt-image-2.5` (default), `gpt-image-2.5-sunburst`, `gpt-image-2.5-flare`, `gpt-image-2`, `gpt-image-1.5` go through `POST /backend-api/codex/images/generations`. Use them like chat models — put the prompt in the user message — and the image comes back as a data URL in `choices[0].message.images[]` (converted to an Anthropic `image` block on `/v1/messages` and an `output_image` part on `/v1/responses`). The first upstream frame is a `keepalive` heartbeat that can take 15+ seconds; heartbeats don't count as “committed”, and image failures fail over on 401/403/429 like chat.

### GitHub Copilot provider (optional, `--copilot`)

Turns a **GitHub Copilot subscription** (Free / Pro / Pro+ / Business) that is already logged in on this machine into an upstream channel, addressed as `copilot/<id>`:

```bash
buddy login copilot              # reuses the GitHub account(s) already logged in to gh (gh auth token)
buddy login copilot --gh-user X  # import only that gh account
buddy login copilot --token gho_… # paste a GitHub token directly
```

- **No Copilot client required.** The credential is a GitHub OAuth token (`gho_…`) used as the Bearer for `api.githubcopilot.com`. There are only three supported ways to obtain it: `gh auth token`, pasting it with `--token`, or the GitHub device flow (used automatically when gh is missing — enter the code in the browser). **The keychain is never read and `/copilot_internal/v2/token` is never called** (it returns 403 for personal subscriptions).
- **Required headers.** `copilot-integration-id: vscode-chat` plus editor/plugin versions — without them the gateway rejects the request as an unsupported client. `X-Initiator` is `user`/`agent` depending on whether the last message is from the user, and requests with images add `Copilot-Vision-Request: true`.
- **Protocol.** The upstream endpoint is chosen per model from the catalog's `supported_endpoints`, in the order `/v1/messages` > `/responses` > `/chat/completions` (plain chat if none is listed). All three entry points (openai / anthropic / responses) are converted by this channel: Anthropic input is converted to upstream chat/Responses and converted back per client protocol; non-streaming requests are sent upstream as a stream and aggregated to avoid upstream timeouts.
- **Tool-schema compaction (both `/v1/messages` and `/chat/completions` validate strictly).** Copilot is picky about tool schemas: if any single tool has a combinator (`anyOf`/`oneOf`/`allOf`) alongside a sibling `type`, a union `type` that includes `array` without `items`, or `items` under a non-`array` type, or a top level that isn't an object *with* `properties`, the **whole** request comes back `400 invalid request body` — and it won't tell you which tool. MCP tool sets (often dozens to hundreds of tools) hit these constantly, so a client like Claude Code 400s on every copilot model until the request is fixed. Before sending upstream those schemas are compacted into a shape upstream accepts (drop the conflicting `type`, collapse unions to a single type, add `items` to `array`, pin the top level to an object with `properties`); it only removes, never changes semantics, and untouched tools stay byte-identical. The anthropic passthrough rewrites `tools[].input_schema`; the chat exit rewrites `tools[].function.parameters` (flat shape included). The `/responses` endpoint does not validate schemas and is left alone.
- **Multi-account failover.** Logging in again or importing from the panel appends a backup. 401 cools the account down and switches (with a hint that the token was revoked and needs a fresh `gh auth login`); a model-level rejection cools only that model on that account, while 429 quota signals cool the account (honoring `Retry-After`) and move on — either way the loop keeps trying the remaining accounts before giving up. The admin panel offers ▲▼ reorder, ✎ rename, ✕ delete, paste-a-token import, and “import from local gh” (imports every gh account and reports each failure).
- **Quota and credits.** `/copilot_internal/user`'s `quota_snapshots` are turned into panel entries (unit “次” = premium requests, monthly reset); every response's `copilot_usage.total_nano_aiu / 1e9` becomes `usage.credit`, and `cache_write` maps to `cache_creation_input_tokens`, so `metrics_protocol.normalize_usage` and the stats page read tokens and credits directly.
- **Catalog + “refresh models”.** Comes from `GET /models` (union across accounts), filtering out editor-internal models; cached for a TTL and force-refetched by the panel button. If every account fails the **old catalog is kept** (an empty table would turn every request into a 400 “unknown model”), and the reason is surfaced in `health()` via `_refresh_error`. The bundled `catalog_fallback.json` only guarantees `/v1/models` is non-empty on a cold start or offline.

### Volcengine Ark provider (optional)

Turns a **Volcengine Ark (火山方舟)** API key into an upstream channel, addressed as `ark/<id>`:

```bash
buddy login ark                       # check the key/model table and print setup guidance
python -m buddy_proxy --ark           # or ARK_ENABLED=1; the default EXTRA_ARGS already includes --ark
```

- **No models and no key in the code.** Ark bills per **custom inference endpoint** (`ep-...`), and those IDs are account-private resources (this channel deliberately ships **no default model table**), so the catalog lives entirely in local config:

  ```bash
  # 1) key: a single bare key on the first line, mode 0600
  mkdir -p ~/.buddy-proxy && printf '%s\n' 'YOUR_ARK_API_KEY' > ~/.buddy-proxy/ark_api_key
  chmod 600 ~/.buddy-proxy/ark_api_key
  ```

  ```json
  // 2) ~/.buddy-proxy/ark.json
  {
    "base_url": "https://ark.cn-beijing.volces.com/api/v3",
    "models": [
      {"id": "ds-flash", "endpoint": "ep-xxxxxxxxxxxxxxxx", "name": "DeepSeek Flash"}
    ]
  }
  ```

  `id` is the **public model name** (`ark/ds-flash` in `/v1/models`); `endpoint` is the real upstream name `ep-...` (accounts that accept bare model IDs can use `"model": "..."` instead — one of the two). `base_url` is optional and defaults to the Beijing region. A missing or broken config **yields an empty model table without raising**; `ensure_auth()` then returns a 401 pointing at these two files. `ARK_API_KEY` / `ARK_BASE_URL` override the files.

- **Responses first, automatic downgrade.** Requests hit `/api/v3/responses` by default; if the endpoint answers `404 InvalidEndpointOrModel*` (i.e. this endpoint genuinely can't do responses), the process switches to `/api/v3/chat/completions` for the rest of its life and logs it once. **400/401/403/429 never downgrade** — those are request or account problems, and switching endpoints would only launder a real error into a different shape. `ARK_UPSTREAM_PROTOCOL=auto|responses|chat` forces a choice.
- **All three protocols.** `/v1/chat/completions`, `/v1/responses` and `/v1/messages` all work. The Anthropic exit reuses the same event machine as `dumate` (`reasoning_content` → thinking block, `tool_calls` → `tool_use` + `input_json_delta`), so Claude Code can connect directly; a non-streaming `/v1/messages` returns one Message JSON, not an SSE stream.
- **First-event gate.** When the upstream answers 200 but the payload is an in-band `error` / `response.failed` frame, it is restored to an HTTP error before a single byte reaches the client — both on the parsing path (`_iter_upstream_events`) and the pass-through path (`_pass_through_stream`) — never a “200 empty stream”.
- **Quota.** Ark has no public balance endpoint, so `quota()` returns `None` and the admin UI shows no quota card (no invented numbers).
- Requests to the upstream are always `stream: true`, with non-streaming clients aggregated locally. The model name returned to clients is always `ark/<id>`. The platform model actually hosted behind an endpoint (Ark reports its real name in Responses events, e.g. `deepseek-v4-1-flash-261017`, which is unrelated to `ep-...`) is rewritten to the public name too — the config can't know that name, so the pass-through layer learns it from the first upstream event and applies it to that same line. A truncated `response.incomplete` (`incomplete_details.reason == "max_output_tokens"`) is a **normal stop**, not an error: it terminates the stream and maps to `finish_reason: "length"`.
- **Bare-name collisions**: if an `id` in `ark.json` is also a CodeBuddy/Trae model name (the static catalogs), the bare name keeps going to that channel — otherwise adding ark would silently steal existing traffic. The ark model stays reachable as `ark/<id>` (`route_priority = 50` vs CodeBuddy's 100). The models page shows the prefixed name on the row's 复制 button, which is the value to paste into a client's `model` field.

## Connect clients

### Codex CLI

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

### Claude Code / CC Switch

```json
{
  "DeepSeek-V4": {
    "base_url": "http://127.0.0.1:8787/v1/messages",
    "api_key": "",
    "model": "deepseek-v4-pro"
  }
}
```

**Reasoning effort.** Anthropic clients express strength as `thinking: {type: "enabled", budget_tokens: N}`, while the channels behind this proxy (`qoder` / `codebuddy` / `ark` / `dumate`) speak chat's `reasoning_effort`. `/v1/messages` now maps the budget onto a level before forwarding — `≤2048` → `low`, `≤8192` → `medium`, above → `high`, and `type: "disabled"` → `none`. Before 2026-11-04 the field was dropped outright, so a client's setting silently did nothing on this path. A client that sends `reasoning_effort` directly in an Anthropic body wins over `thinking`; when neither is present nothing is added. Upstreams without effort support simply ignore it.

The same gap existed on `/v1/responses`: the Responses-native `reasoning: {effort: ...}` shape (what Codex CLI sends) was dropped while only `reasoning_effort` was forwarded. It is now mapped too, with an explicit `reasoning_effort` still taking precedence and `reasoning.effort: null` meaning "use the default" (nothing is written).


### OpenCode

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

### Grok CLI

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

### Oh My Pi (OMP)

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

### Other OpenAI-compatible clients

- Base URL: `http://127.0.0.1:8787/v1`
- API Key: blank (or your `--api-key`)
- Model: any id from `/v1/models`, e.g. `glm-5.3`, `deepseek-v4-pro`, `kimi-k2.7`, `auto`

---

## Command-line options

```
--host HOST               bind address (default 127.0.0.1, loopback only; pass 0.0.0.0 to expose on LAN)
--port PORT               bind port (default 8787)
--endpoint ENDPOINT       CodeBuddy backend address
--session-file PATH       session file (default ~/.codebuddy-session.json)
--log-file PATH           JSONL log (default <project>/logs/buddy-proxy.jsonl, override via BUDDY_PROXY_LOG_FILE)
--desensitize             enable desensitization (recommended)
--optimize-context        enable message compression (recommended for Codex)
--default-model MODEL     default model, e.g. zcode/glm-5.3; used when a request has no `model`
                          field. Seeded into the settings file on first start; afterwards
                          ~/.buddy-proxy/settings.json (editable from the admin UI) wins
--default-provider NAME   fallback channel for model names that match no provider
                          (codebuddy/zcode/trae/doubao/mimo, default codebuddy)
--trae                    enable the Trae provider (decrypts the Trae IDE login)
--zcode                   enable the ZCode provider (Zhipu GLM, Anthropic passthrough)
--glm                     enable the GLM official provider (BigModel Coding Plan key,
                          same upstream as zcode but independent credentials)
--ark                     enable the Volcengine Ark provider (Responses first, automatic
                          chat fallback; model table from ~/.buddy-proxy/ark.json, key from
                          ARK_API_KEY / ~/.buddy-proxy/ark_api_key)
--deepseek                enable the DeepSeek official provider (native OpenAI/Responses/
                          Anthropic passthrough, live model catalog and account balance; key
                          from DEEPSEEK_API_KEY / ~/.buddy-proxy/deepseek_api_key). Note
                          /v1/tools/search and /v1/tools/fetch are NOT gated by this flag —
                          they need only the same key and are live whenever the gateway is
                          (see "API endpoints"). Colliding bare names stay with the channel
                          already declaring them (never the paid API) — use
                          deepseek/<model> to pin the official one
--yuntoken                enable the yuntoken provider (self-hosted OpenAI-compatible
                          aggregation gateway; openai/anthropic passthrough, responses
                          answers 501; model catalog from upstream /v1/models, no built-in
                          model table or default base URL. Key from YUNTOKEN_API_KEY /
                          ~/.buddy-proxy/yuntoken_api_key, base URL from YUNTOKEN_BASE_URL /
                          the base_url field of ~/.buddy-proxy/yuntoken.json). Colliding
                          bare names stay with the channel already declaring them — use
                          yuntoken/<model> to pin the gateway
--doubao                  enable the Doubao provider (drives the desktop app over CDP)
--mimo                    enable the MiMo provider (API key or MiMo Desktop login state)
--qoder                   enable the Qoder provider (COSY-signed, Qwen3.8/GLM/Kimi)
--gemini                  enable the Gemini provider (Google OAuth, Code Assist free quota;
                          login state is shared with the local gemini CLI)
--login                   browser login at startup (opens the browser; prints the login URL)
--no-browser              don't auto-open a browser. Implicit/background re-auth (e.g. the
                          auto-checkin poll) never opens a browser and never prints a login
                          URL regardless; it only logs one `[Auth] ...` line. Use --login
                          when you actually want the interactive login link
--verbose-llm             emit expanded safe diagnostics (never logs request/response bodies, tokens, or UIDs)
--mock-dir DIR            serve recorded fixtures (testing)
```

Env vars: `BUDDY_PROXY_HOST`, `BUDDY_PROXY_PORT`, `CODEBUDDY_ENDPOINT`, `CODEBUDDY_MODEL`, `BUDDY_PROXY_LOG_FILE`, `BUDDY_PROXY_SETTINGS` (settings file path), `BUDDY_PROXY_STATE_DIR`, `BUDDY_PROXY_ADMIN_OPEN=1` (lift the localhost-only restriction on admin endpoints), `PROXY_DEFAULT_PROVIDER` (fallback channel, default `codebuddy`), `TRAE_ENABLED` / `ZCODE_ENABLED` / `ARK_ENABLED` / `DOUBAO_ENABLED` / `MIMO_ENABLED` / `QODER_ENABLED` / `GEMINI_ENABLED` (`1` enables that provider, same as the flags), `ARK_API_KEY` / `ARK_BASE_URL` / `ARK_UPSTREAM_PROTOCOL` (`auto` / `responses` / `chat`), `TRAE_TOKEN` / `TRAE_USER_ID` (skip Trae IDE decryption and use these directly), `ZCODE_API_KEY`, `ZCODE_OPENAI_BASE`, `MIMO_API_KEY` / `MIMO_BASE_URL`, `BUDDY_CLIENT_NAMES_FILE` (override the client-name map used in the request log).

Trae stream tuning: `WB_TRAE_HEARTBEAT_INTERVAL` (heartbeat while waiting for the buffered upstream response, seconds, default 45, `0` disables — keeps clients with per-chunk timeouts like Ethan's 120s from aborting long generations), `WB_TRAE_NATIVE_TOOLS` (native channel for all Trae requests — native function calling for tool requests, preset-free chat for plain ones; default `1`; `0` falls back to the legacy prompt-taught text protocol with leak guards), `WB_TRAE_IDE_VERSION_CODE` (Trae client version header, default `20260906` — the upstream gates per-model capabilities by this header; raise it when a model suddenly 4001s), `WB_TRAE_NONSTREAM_MAX_S` (non-streaming aggregation cap), `WB_TRAE_SEMANTIC_TIMEOUT`, `WB_TRAE_TOKEN_KEEPALIVE_S` (background token refresh interval).

Trae PAT rate limits: some extended models are rate-limited per account and per model upstream (queue-full / too-many-requests codes). Before any content is sent, the PAT channel switches to another account; when every account is limited it returns 429 so `model_order` fails over to the next target (429 targets cool down for only 60s and never escalate). A model can declare `"rate_limit": {"requests": N, "window_s": W}` in `models_config.json` to be paced proactively; when every account's window is full the request waits up to `TRAE_PAT_PACE_MAX_WAIT_S` seconds (default 30, heartbeats keep flowing) before giving up with 429.

Multi-account session rotation: enable a provider's **session rotation** checkbox in the quota/account panel to assign new explicit sessions round-robin and keep subsequent turns on the same account. Disabling it preserves stable primary/backup behavior (the separate load-balancing switch keeps its existing policy). Shared `core.SessionRouter` bindings are isolated by provider + model + session, in-memory, idle-expire after 6 hours, and are capped at 4096 (session IDs are hashed). Explicit IDs take priority; clients such as Kimi Code and DSH that send no ID get an anonymous fingerprint from the client product name and first user message, so follow-ups stick while distinct tasks rotate (new sessions from the same client with identical opening messages are indistinguishable). Only successful failover promotes a backup, with stale concurrent successes unable to undo that choice. PAT streaming/non-streaming reuse this same router only when PAT session rotation is enabled. A full local window first waits for the bound account within the same `TRAE_PAT_PACE_MAX_WAIT_S` budget (default 30s); if it cannot wait within that budget, it may use a backup to avoid stalling. Confirmed upstream rate/quota failures switch promptly. Only a successful backup response updates the binding, preventing a return to the old account on the next turn; committed streams are never replayed. Upstream `session_id` generation is unchanged. `gpt-6.1-sol` now permits **9 requests per account per 75 seconds** locally (6 → 9, +50%); this is not an upstream capacity guarantee.

## API endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| GET  | `/ui`                 | admin UI (`/` 302-redirects here) |
| GET  | `/ui/api/*`           | admin API (overview / models / stats / benefits / settings / checkin / test / logs / model-toggle / model-schedule / traepat accounts & model-status, localhost only) |
| GET  | `/health`             | service + auth status |
| GET  | `/v1/models`          | model list |
| POST | `/v1/chat/completions` | OpenAI chat (tools + streaming) |
| POST | `/v1/responses`       | Responses API (Codex CLI) |
| POST | `/v1/messages`        | Anthropic Messages (Claude Code) |
| POST | `/v1/tools/search`    | DeepSeek web search (fixed to the official API) |
| POST | `/v1/tools/fetch`     | DeepSeek page fetch → Markdown (fixed to the official API) |

Endpoints authenticate using the local session; no extra token is required.

`/v1/tools/search` and `/v1/tools/fetch` are the odd ones out: every other endpoint routes by model name, but these take only a query/URL and are **DeepSeek-private** APIs with no equivalent anywhere else, so they are hard-wired to `https://api.deepseek.com/v1/tools/*`. They need `DEEPSEEK_API_KEY` / `~/.buddy-proxy/deepseek_api_key` (the same key as the DeepSeek channel — `/health` reports the tool endpoints' readiness under `tools`). Billing is **per successful request** ($0.75 / 1000; failures, empty results and timeouts are free), which is why nothing is cached here — caching would decouple the bill from the realtime behaviour. Callers should treat 408/429/5xx as retryable and other 4xx as deterministic; upstream error bodies are passed through verbatim.

## Disclaimer

For learning and research purposes only. Please comply with CodeBuddy's Terms of Service. Use at your own risk.
