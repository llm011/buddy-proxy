# Command-line reference

`buddy` is the everyday entry point. It is a shell script shipped with the repository, not a
Python command installed by `uv sync`. `buddy start` launches the proxy with the default
provider configured in the repo — do **not** treat it as the Python module CLI and append
provider arguments to it.

Once the launchd service is installed, `buddy start/stop/restart` go through `launchctl`
automatically; otherwise they fall back to `proxy.sh`'s PID management.

---

## `buddy` commands

```bash
./buddy install            # One-time: put buddy on your PATH so it works globally
buddy start                # Start (if not running) and open http://127.0.0.1:8787/ui
buddy stop | restart | status | logs
buddy ui                   # Only open the admin UI (starting the service if needed)
buddy login [provider]     # Upstream login / self-check
buddy usage                # Plan, remaining quota, reset time and expiry for every account of every provider
buddy logs                 # Request stats: success rate, latency percentiles, TTFT, tokens, cache, credits
buddy doctor               # Health check: service / settings file / provider accounts / metrics files / disk
buddy update               # Update to the latest code (git pull → uv sync → restart)
buddy proxy [provider] [addr|direct]   # Configure an outbound proxy per provider
buddy service install | status | uninstall   # Register as a macOS launchd service
```

`PROXY_HOST` (default `127.0.0.1`), `PROXY_PORT` (default `8787`) and `PROXY_EXTRA_ARGS`
apply to both `start` and `service install`.

### Providers supported by `buddy login`

```
codebuddy (=workbuddy, =cb, =codebuddyintl overseas)   trae (=traeintl overseas)   qoder (=qoderintl overseas)
zcode    glm    ark    doubao    dumate    comate    joycode    qwenpc    mimo
gemini (=gemini-cli)   antigravity   kimi   raccoon   codex   copilot   deepseek   minimax   yuntoken
kiro     loomy    inkstone    codearts
```

**Three providers have no `login` subcommand.** AI Studio and ZCode Start authenticate with
an API key (`GEMINI_API_KEY` / `ZCODE_API_KEY`), and RunningHub uses its own key. None of
them do interactive login, so `buddy login aistudio` is simply rejected by the shell
whitelist. `inkstone` accepts the command, but it is **not a login**: the web login enforces
an Aliyun CAPTCHA that a script cannot get past, so this command only reads the credentials
the desktop app already holds and runs a health check on them.

`trae` / `qoder` / `codebuddy` accept `--region cn|global` (the two regions keep separate
accounts). `traeintl` / `qoderintl` / `codebuddyintl` are just aliases for `--region global` —
logging into an overseas account also enables the matching overseas provider, which gets its
own quota card on the admin page.

---

## `buddy usage` — check quota

```bash
buddy usage                       # All providers → all accounts: plan items, remaining, reset, expiry
buddy usage -p trae -p qoder      # Only these providers (ids: `buddy usage --list-providers`)
buddy usage -a '#2'               # Only account #2 (`#N` is printed by buddy usage itself)
buddy usage --refresh kimi        # Force a real upstream refresh (default reads the admin panel cache)
buddy usage --json                # Structured output, for scripts
```

- The data is the admin panel cache from `/ui/api/benefits` **merged with local account
  state**. Cooldowns and "credential expires within 24 hours" exist only locally — an account
  that just hit a 429 and is cooling down still shows "80% remaining" in the quota view and
  looks perfectly healthy.
- When the service is not running, it still lists the accounts known locally (read-only, no
  network) and tells you to run `buddy start` to see quotas.
- Exit codes: `0` all good; `2` something needs attention (expiring soon / low balance);
  `1` the command failed. Handy for `buddy usage -p trae || notify`.

---

## `buddy logs` — query requests

```bash
buddy logs                        # Full-history stats: volume, success rate, p50/p90/p95/p99, TTFT, tokens + cache hits, credits
buddy logs --today                # Or --days 3 / --start 2026-11-01 --end 2026-11-07
buddy logs -p codebuddy -m claude-sonnet-4-5
buddy logs -a '#2' -n 50          # The last 50 requests of one account
buddy logs --csv > logs.csv       # Every filtered row, machine-readable
buddy logs --json
buddy logs --raw                  # Plain tail -f of the service log (the old behavior)
buddy logs -f                     # Live: replay the last 20 records, then stream new ones (Ctrl-C to stop)
buddy logs -f -p antigravity -a '#2' -n 0    # Only new requests of one account, no replay
```

- The data source is `metrics.jsonl` on disk plus the daily archives — the same rows as
  `/ui/api/logs`. That means **history is queryable even when the service is down**, which is
  exactly when you need it most.
- `-f/--follow` follows **request records**, not the service event log, because only the
  former carry provider / model / client / account. Filters and the stats view share one set
  of predicates, so the numbers and the rows always agree. It follows the current inode (a
  new file after rotation is picked up) and exits with 130 on Ctrl-C; `-f` and `--csv` are
  mutually exclusive.
- `-p/-m/-c/-a` match exactly; `-a '#2'` also matches records that stored the account without
  the `#`.
- The per-account table only shows a provider column when the same id appears under more than
  one provider, and it folds long UUIDs — the point is to let you spot a bad account at a
  glance, not to fill the screen with 36-character ids.

---

## `buddy doctor` — health check

```bash
buddy doctor
buddy doctor --json
```

It checks whether the service is listening, whether the settings file parses, provider
account status, the metrics files and the disk.

> Of the two cases where the **exit code is non-zero**, one deserves a special mention: a
> `settings.json` that fails to parse. To make sure a single misplaced comma cannot take the
> gateway down, `load_settings()` **silently ignores** a broken file — the price is that all
> your switches fall back to their defaults at once, with **no warning at all**. This command
> is the only place you can see it.

---

## `buddy update`

In the repo it was installed from: `git pull --ff-only` → `uv sync` → restart the service.

- **It refuses to run with uncommitted changes.** It does not stash, does not merge, and does
  not touch work in progress. Untracked scratch files are ignored (same precheck as the web
  update button).
- `--ff-only` means it **fails loudly** on a diverged branch instead of creating an unexpected
  merge commit. The original error text (`Not possible to fast-forward` vs `Could not read from
  remote`) is passed through as-is, so you can tell "branch diverged" from "remote
  unreachable".
- If `uv sync` fails, **the service keeps running**; it will not restart onto a broken set of
  dependencies.

---

## `proxy.sh`

`buddy` calls it internally; use it directly when you want finer control:

```bash
./proxy.sh start          # Start in the background and return immediately
./proxy.sh stop | restart | status | logs | ui
./proxy.sh login codebuddy

./proxy.sh start -p 9000 -H 0.0.0.0
PROXY_PORT=9000 PROXY_EXTRA_ARGS="--desensitize --optimize-context" ./proxy.sh start
```

- It auto-detects `.venv/bin/python`, preferring the project venv.
- **Resident supervisor + zero-downtime rolling reload** (`buddy_proxy.core.supervisor` /
  `gatewayctl`): after `start`, the port is held by a resident supervisor's listening
  socket and the service is its worker child (inheriting the same fd). `restart` **no
  longer stops first and starts after**: it spawns a second worker, waits until its
  `/health` returns 200 and it is ready (`BUDDY_PROXY_READY_FILE` marker written once
  uvicorn has started accepting), then sends SIGTERM to the old worker so it drains
  its in-flight connections in the background — the listening port never closes, so
  **0 Connection refused during the whole restart** and in-flight long streams are not
  cut. If a worker dies unexpectedly (OOM/crash), the supervisor respawns it within
  1–2 s with exponential backoff (1/2/5/15/60 s). Only an explicit `stop` really stops
  it (and tells the supervisor not to respawn).
- **Per-port global mutex + cooldown**: state/lock/supervisor control socket live in a
  **globally shared** directory `~/.buddy-proxy/instances/<port>/` (no longer each
  worktree's own `logs/`). start/stop/restart for the same (host, port) are serialized
  with `fcntl.flock`, so concurrent restarts from multiple worktrees no longer stomp on
  each other; restart also has a minimum cooldown (default 1 s, tunable via
  `BUDDY_PROXY_RESTART_MIN_INTERVAL`) to prevent a stampede. The state directory can be
  overridden with `BUDDY_PROXY_STATE_DIR` (tests isolate with tmp_path, never touching
  real state).
- **Global `pattern_kill` removed**: stop/restart paths only act on the port's listener
  and this instance's PID, checking the command line before every kill; they no longer
  `ps`-scan the whole machine and batch `kill -9` by host/port (that was the root cause
  of cross-worktree mis-kills of the live 8787). `pattern_kill` remains only as a
  function definition and its unit test; the lifecycle paths no longer call it.
- Graceful `kill` first, then `kill -9` if it has not exited after 45 seconds (the
  supervisor does not impose the 45 s hard kill on the old worker: uvicorn's
  `timeout_graceful_shutdown=30` bounds it; an explicit stop waits up to 300 s).
- `lifecycle.jsonl`'s `version` (and `app_version` in `proxy.log` /
  `buddy-proxy.jsonl`) is read from the repository's `pyproject.toml` when
  running from a source tree (falls back to `importlib.metadata` in a wheel), so
  an auto-bump of `pyproject.toml` shows up without reinstalling the package.
- **One-time cutover (important)**: the old 8787 instance (running before the upgrade)
  still holds the port without a supervisor, and the new rolling reload only takes effect
  **after the supervisor has taken over**. So moving from the old version to the new one
  needs the owner to do **one** manual cutover at a convenient time — `buddy stop` +
  `buddy start` (or restart the launchd service once) — to turn 8787 into the
  "supervisor + worker" shape (this single cutover has a brief interruption; after that
  every `buddy restart` / `proxy.sh restart` is a zero-downtime rolling reload and no
  longer drops streams). From then on, whichever worktree calls restart goes through the
  same global lock + rolling reload, with no dropped connections and no mis-kills.

---

## Python-side arguments (`python -m buddy_proxy`)

### General

| Argument | Description |
|---|---|
| `--host HOST` | Bind address, default `127.0.0.1` (loopback only). **`/v1/*` has no authentication at all**, so binding to `0.0.0.0` lets anyone on your LAN spend your subscription quota — pass it explicitly only behind a firewall or an authenticating reverse proxy |
| `--port PORT` | Bind port, default `8787` |
| `--log-file PATH` | JSONL log (default `<project>/logs/buddy-proxy.jsonl`) |
| `--default-model MODEL` | Which model to use when a request carries no `model`. Written to the settings file on first start; afterwards `~/.buddy-proxy/settings.json` wins |
| `--default-provider NAME` | Fallback provider when a bare name matches no provider (default `codebuddy`) |
| `--desensitize` | Enable desensitization (**recommended**) |
| `--optimize-context` | Enable context compression (recommended for Codex workloads) |
| `--login` | Open a browser login at startup |
| `--no-browser` | Never open a browser automatically. Implicit / background re-authentication (for example the automatic check-in polling) **never** opens a browser or prints a login link, no matter what — it only logs one `[Auth] ...` line. If you really want an interactive login link, pass `--login` explicitly |
| `--verbose-llm` | Expanded safety diagnostics (**never** logs request / response bodies, tokens or UIDs) |
| `--mock-dir DIR` | Serve from recorded fixtures (for testing) |
| `--session-file PATH` | CodeBuddy session file |

### Provider flags

Each flag has a matching environment variable `<PROVIDER>_ENABLED=1` (equivalent to the flag).

| Flag | Provider |
|---|---|
| `--trae` | Trae (CN / overseas / PAT — three providers) |
| `--qoder` | Qoder (CN / overseas) |
| `--codebuddy` | CodeBuddy (default provider, no flag needed) |
| `--kimi` | Kimi Code subscription |
| `--antigravity` | Google Antigravity free quota |
| `--gemini` | Gemini CLI / Code Assist free quota |
| `--aistudio` | Google AI Studio (**pay per request**) |
| `--codex` | ChatGPT subscription (Responses protocol) |
| `--copilot` | GitHub Copilot subscription |
| `--codearts` | Huawei Cloud CodeArts Agent |
| `--comate` | Baidu Comate |
| `--kiro` | AWS CodeWhisperer / Kiro |
| `--raccoon` | SenseTime Raccoon |
| `--doubao` | Doubao 工作 CDP (drives the desktop app's Chromium) |
| `--doubaowork` | Doubao 工作 pure-HTTP multi-model (Cookie account pool; import via `python -m buddy_proxy.doubaowork.credentials --import-local-state`) |
| `--dumate` | Baidu Dumate |
| `--joycode` | JD JoyCode |
| `--qwenpc` | Qwen Office |
| `--mimo` | Xiaomi MiMo |
| `--loomy` | iFlytek Loomy |
| `--inkstone` | Inkstone |
| `--zcode` | Zhipu ZCode |
| `--glm` | Zhipu GLM official Coding Plan |
| `--zcode-start` | ZCode Start Plan |
| `--ark` | Volcano Ark |
| `--deepseek` | DeepSeek official API |
| `--minimax` | MiniMax official API |
| `--minimax-code` | MiniMax Code via the desktop hosted gateway (`mcode-public` device-code OAuth; Token Plan billing, off-peak 0.5×, API-based daily check-in) |
| `--yuntoken` | Self-hosted aggregation gateway |
| `(no flag)` | RunningHub — registered unconditionally at startup; there is no `--runninghub` and no `RUNNINGHUB_ENABLED`. To turn it off, disable it in the provider switches on the admin page, or add `"runninghub"` to `disabled_providers` in `~/.buddy-proxy/settings.json` |

> **Don't want to touch startup flags?** The admin page's "Settings → Providers" lists
> **every** known provider, marking the unregistered ones as 「未启用」(not enabled).
> Those with their own flag can simply be ticked (written to `enabled_providers` in
> `~/.buddy-proxy/settings.json`, registered after `buddy restart`); those without one
> (`codebuddy` / `runninghub` / `traepat` / `traeintl` / `qoderintl` / `codebuddyintl`)
> are greyed out, and the line next to them is the real way to turn them on.

> **Volatile information (model names, unit prices, plan contents) is deliberately left out of
> this table** — see the matching provider page in [docs/README.md](README.md).

---

## Environment variables

### General

`BUDDY_PROXY_HOST` / `BUDDY_PROXY_PORT` / `BUDDY_PROXY_LOG_FILE` /
`BUDDY_PROXY_SETTINGS` (settings file path) / `BUDDY_PROXY_STATE_DIR` (state directory) /
`BUDDY_PROXY_ADMIN_OPEN=1` (lift the localhost restriction on the admin API, **at your own
risk**) / `PROXY_DEFAULT_PROVIDER` / `CODEBUDDY_ENDPOINT` / `CODEBUDDY_MODEL` /
`BUDDY_CLIENT_NAMES_FILE` (client-name mapping used in request logs).

### Credentials

| Provider | Credential source (in priority order) |
|---|---|
| Ark | `ARK_API_KEY` / `~/.buddy-proxy/ark_api_key` |
| DeepSeek | `DEEPSEEK_API_KEY` / `~/.buddy-proxy/deepseek_api_key` |
| MiniMax | `MINIMAX_API_KEY` / `~/.buddy-proxy/minimax_api_key` |
| GLM | `GLM_API_KEY` / `~/.buddy-proxy/glm_api_key` |
| ZCode | `ZCODE_API_KEY` / `~/.zcode/...` |
| yuntoken | `YUNTOKEN_API_KEY` + `YUNTOKEN_BASE_URL`, or `~/.buddy-proxy/yuntoken_api_key` + the `base_url` in `yuntoken.json` |
| AI Studio | `GEMINI_API_KEY` / `~/.buddy-proxy/aistudio_key` |
| MiMo | `MIMO_API_KEY` / `MIMO_BASE_URL` |
| Comate | `COMATE_LICENSE` or the app's login state |
| Trae | `TRAE_TOKEN` / `TRAE_USER_ID` (skips the IDE decryption) |

All credential files are `0600`; the state directory is `0700`.

### Tuning

| Variable | Effect |
|---|---|
| `ARK_UPSTREAM_PROTOCOL` | `auto` / `responses` / `chat`; **no downgrade when forced** |
| `AISTUDIO_PROXY` | `auto` (default) / `direct` / `http://host:port`; `direct` is an explicit request and will not be treated as "unset" and fall back to auto |
| `AISTUDIO_FLEX_COOLDOWN_SCALE` | Scales the backoff memory after a flex rejection; set `0` to disable |
| `AISTUDIO_DEFAULT_REASONING` | Set `none` to save thinking tokens (billed as output) |
| `QWENPC_UPSTREAM_READ_TIMEOUT` / `QWENPC_UPSTREAM_IDLE_TIMEOUT` | **Evaluated at import time — restart after changing** |
| `TRAE_PAT_PACE_MAX_WAIT_S` | Longest wait when the PAT rate-limit window is full (default 30s) |
| `WB_TRAE_HEARTBEAT_INTERVAL` | Heartbeat interval while waiting for a buffered response (default 45s, `0` disables) |
| `WB_TRAE_NATIVE_TOOLS` | Default `1` uses native function calling; `0` falls back to the text protocol |
| `WB_TRAE_IDE_VERSION_CODE` | Trae client version header (default `20260212`, matching the official Trae CN 3.4.44 `Trae/<appVersion>` / `x-ide-version-code` pair) — upstream keys model capabilities off it, so raise it if models suddenly return 4001 |
| `WB_TRAE_NONSTREAM_MAX_S` / `WB_TRAE_SEMANTIC_TIMEOUT` / `WB_TRAE_TOKEN_KEEPALIVE_S` | Non-streaming aggregation cap / semantic timeout / background token refresh interval |

---

## State directory

Created on first run at `~/.buddy-proxy/` (`0700`, overridable via `BUDDY_PROXY_STATE_DIR`):

```
settings.json           Default model, disabled/hidden models, disabled providers, per-provider load-balancing switches, time windows, model order
trae_work.json          Trae Work credentials
trae_pat_token.json     Trae PAT token cache
ark.json                Volcano Ark endpoint table (model names stay out of the code)
ark_api_key / deepseek_api_key / minimax_api_key / glm_api_key / yuntoken_api_key / aistudio_key
yuntoken.json           base_url of the self-hosted gateway
buddy_client_names.json Client-name mapping
```

**It holds credentials — keep it out of backups and out of version control.** The resolved
path is printed at startup as `[State] ...`.
