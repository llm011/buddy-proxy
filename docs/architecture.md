# Architecture

`buddy-proxy` is a local FastAPI gateway that exposes OpenAI Chat Completions,
Responses, and Anthropic Messages APIs over several upstream providers.

## Account-card UI actions

Quota panels share `acctToolbar` and the body-mounted dropdown in
`web/static/benefits_accounts.js`. Only move-up/down and the menu trigger stay
visible. Channel adapters supply supported actions; original handlers retain
region selection, confirmation, and backend request semantics. The dropdown
activates the original control rather than cloning it, preserving delegated
listeners (including RunningHub). Missing account IDs disable unsafe actions.

CodeBuddy CN/global cards wrap the account name and subscription badge in one
`.acct-plan-heading` grid item so the badge cannot become a full-width row.
Silent backfills update only the name, placing cooldown metadata after the
heading wrapper; narrow cards truncate text without overlapping toolbar controls.

Browser regression coverage lives in `tests/account_toolbar_browser.cjs` and
`tests/test_account_toolbar_unification.py`, including keyboard navigation,
repeated account backfills, callback parameters, and narrow-card layouts.

## Package layout

The flat package root was reorganized into domain subpackages (no
backward-compat shims — imports point at the new paths):

```text
src/buddy_proxy/
  __main__.py            # CLI entry + repo-root resolution (parents[2])
  trae_provider.py       # published trae-cli entrypoint + trae façade
  core/                  # state, settings, paths, logging_setup, aes_pure (纯 Python
                         #   AES, shared by trae + qoder), account_store (多账号索引 +
                         #   0600 凭据文件 + flock 的共同底座), metrics
                         #   (aggregation/persistence), metrics_protocol
                         #   (usage normalization + SSE extraction),
                         #   credit_estimate, desensitize, checkin, errors
  protocols/             # anthropic_adapter, responses_adapter,
                         #   responses_projection, dsml_parser (解析层),
                         #   dsml_scanner (底层扫描原语)
  web/                   # routes, tools_api (固定打 DeepSeek 官方的
                         #   /v1/tools/search + /v1/tools/fetch), ui,
                         #   model_list + models_config.json + static/
  providers/             # base.py (BaseProvider), zcode.py, glm.py (官方 key 子类),
                         #   ark.py (本地接入点表), deepseek.py (官方 API 直通 +
                         #   余额；route_priority=50 让撞车裸名让位)
  auth/                  # login, trae_work_login, trae_work_login_server
  codebuddy_provider/    # default provider pkg; client.py = CodeBuddy HTTP client
  trae/                  # trae domain (credentials, transport, sse, pat, ...)
  qoder/                 # qoder domain (provider + convert/errors/quota helpers)
  doubao/                # doubao domain (provider, cdp_client, checkin, payloads, ws)
  dumate/                # DuMate domain (discovery = local-proxy discovery + inapp-key,
                         #   cookies = pure-stdlib AES-256-GCM bceConsole cookie decrypt,
                         #   checkin = daily sign-in + points quota/usage-records, provider)
  comate/                # Baidu Comate / Zulu Agent domain (license discovery via
                         #   official CLI/IDE, agent conversations, XML client tools)
```

`core.state` imports `providers.base` at runtime (the contract only depends on the
stdlib + fastapi, so no cycle) and types the CodeBuddy client as `Any`: importing
`codebuddy_provider.client` would run the package `__init__` → `observability` →
`core.state` and recreate the cycle. There is no `if TYPE_CHECKING:` fallback any
more — that switch only moved the problem to whoever might move the import out of
the block. The layering rule is enforced by `tests/test_module_boundaries.py`
instead (see *Module boundaries*).

## Module boundaries

The layers are not just a diagram — `tests/test_module_boundaries.py` parses the AST
of every module and fails the build when a boundary is crossed:

- **Leaf modules** (`core/cooldown.py`, `core/account_failover.py`,
  `core/account_store.py`, `core/aes_pure.py`, `core/paths.py`, `core/errors.py`,
  `asyncutil.py`, …) may import only the standard library. Anything importable from
  every layer must not depend back on any of them.
- **`core`** must not import a channel package at module level. Reading channel
  constants is done inside a function with a fallback (`core/credit_estimate.py` is
  the only current case), so a missing channel can never take the core down at import.
- **Channels** (`trae`, `qoder`, `gemini`, `codex`, `copilot`, `doubao`, …) must not import each
  other at module level. Cross-channel coupling is allowed, but each pair must be
  listed in `_DECLARED_COUPLING` with a reason and marked `module` or `lazy`; the test
  compares the list to reality in both directions, so new coupling forces a decision
  and deleted coupling removes the stale reason. Shared code with no channel meaning
  is moved down into `core` instead (this is how `core/aes_pure.py` came to exist).
- **`protocols`** depends only on `core` / `protocols`.
- **`web`** is the entry layer: only `web` itself and `__main__.py` may import it.

`providers.base` is the `BaseProvider` contract, not a channel, so every channel may
import it without registering a coupling.

## Event-loop discipline

The proxy is one process with one asyncio loop shared by HTTP requests, streaming
forwards and the admin UI. A synchronous `httpx` / `urllib` / `time.sleep` /
`subprocess` call inside an `async def` does not raise — it freezes every in-flight
request until it returns, which looks like "the proxy is up but wedged".
`tests/test_event_loop_discipline.py` scans the AST for those calls; wrap them in
`await asyncio.to_thread(...)` / `run_in_executor(...)`, or, when blocking is truly
required, write `# async-ok: <reason>` on the same line. The check covers module-level
verbs and known sync APIs; instance-method calls (`client.get(...)`) and indirect
blocking through sync helpers remain review territory.


## Request path

```text
/v1/chat/completions ─┐
/v1/responses         ├─ web/routes.py: protocol normalization
/v1/messages          ┘
                         │
                         ▼
             codebuddy_provider.forward.forward_chat()
             - defaults, explicit provider prefix, model lookup
             - disabled/scheduled model policy
             - unified metrics instrumentation
                         │
             ┌───────────┼────────────┐
             ▼           ▼            ▼
        CodeBuddy      Trae/PAT      ZCode / Doubao
```

- **`web/routes.py`** owns public protocol endpoints and request parsing.
- **`web/tools_api.py`** owns `/v1/tools/search` and `/v1/tools/fetch`. These are
  the deliberate exception to the rule below: they carry no model name (only a
  query/URL) and the endpoints are DeepSeek-private with no equivalent on any
  other channel, so they are hard-wired to the official API instead of going
  through `forward_chat`. Adding a second implementation of them would be a
  reason to revisit that, not a reason to route them by model name.
- **`codebuddy_provider/forward.py`** owns cross-provider routing and model
  availability policy. New protocol endpoints must use this path rather than
  call a provider directly.
- **`providers/base.py`** defines the deliberately small `BaseProvider` contract:
  model catalog, authentication, forwarding, health, and optional check-in /
  quota capabilities.
- **`codebuddy_provider/`** contains the default provider's routing,
  instrumentation, upstream pipeline, provider implementation, and the
  `client.py` CodeBuddy HTTP client. Its quota path layers two upstream
  sources: `get-user-resource-summary` for the per-pack capacity numbers and
  `get-user-resource` (resource instances) aggregated per pack for the
  expiry dates — the second source is best-effort and must never fail the
  quota card.
- **`trae/`** is split by responsibility (credentials, transport, SSE,
  native tools, text fallback, non-stream collection, and PAT). `trae_provider.py`
  remains the published `trae-cli` entrypoint and trae façade (not a shim to remove).
  `trae/provider.py` composes responsibility mixins while retaining the original
  class/import path, native transport override hooks, and module globals.
  `provider_catalog.py` owns catalog refresh and generation convergence;
  `provider_accounts.py` owns Work check-in/quota aggregation;
  `provider_forward.py` owns regional account failover and protocol dispatch;
  `provider_stream.py` owns native/text SSE delivery and reader timeout handling;
  `provider_gate.py` owns first-semantic-event commitment and dedicated executor
  adaptation; `provider_policy.py` owns native rejection pacing and account/model
  error classification. Implementations lazily resolve facade hooks at runtime:
  copying bindings would break replacement monkeypatches, and binding transport
  methods directly would bypass PAT/Intl overrides. Mutable policy state and pools
  remain facade-owned so old imports and replacement patches still address the
  same runtime objects. No module-level back-import cycle is introduced.
  These boundaries change structure only, not protocol, retry or billing policy;
  `tests/test_trae_provider_boundaries.py` characterizes imports, rebinding, PAT
  isolation and stream commitment and enforces the 700-line module ceiling.
  `trae/collection.py` collects non-stream SSE through the provider's existing
  override/patch hooks. It keeps upstream `reasoning_content` separate from
  `content`, including reasoning-only/tool-call responses; the Anthropic adapter
  converts that field into a thinking block. Streaming reasoning is unchanged.
  Trae native history conversion (`native_tools._native_messages`) currently does
  not forward input `reasoning_content`. Preserving output reasoning and obtaining
  a multi-turn 200 are not evidence of upstream reasoning replay and do not satisfy
  DeepSeek official's strict reasoning-replay acceptance; no unsupported input
  fields are added by this structural extraction.
  `trae/usage.py` preserves upstream usage extensions in both transports and maps
  explicitly present cache counts to `prompt_tokens_details.cached_tokens`;
  explicit zero stays zero and missing evidence is not invented. Credit estimation
  is unchanged. This wire preservation is not evidence that a particular live
  upstream returned reasoning or achieved a cache hit.
- **`web/ui/`** provides localhost-only administration endpoints (split by
  responsibility: channels, models, settings, queries, page) and the bundled
  UI under `web/static/`: an `index.html` skeleton, `style.css`, and small
  classic-script modules served explicitly from `/ui/{name}` (the whitelist in
  `web/ui/page.py` must list every script). `ui_format.js` / `ui_api.js` hold
  shared formatting and request helpers. Chart modules separate request trends,
  credit consumption, latency, the log/model list, and the model-share donut;
  `app_state.js` owns the shared date range, `app.js` rendering, and
  `app_run_test.js` the final initialization. Model actions and model-order
  interactions live in their own modules rather than an oversized `app.js`.
  The benefits UI is split by responsibility: `benefits.js` holds the calendar,
  expiry alerts and shared rendering; `benefits_accounts.js` shared account
  helpers; `benefits_checkin.js` check-in actions; `benefits_quota.js` and
  `benefits_nav.js` quota folding and side navigation. Multi-account check-in
  rows stay compact by default and expose an independent details toggle;
  `CHECKIN_DETAIL_FOLD` preserves it across redraws without intercepting account
  actions. Provider-level exhaustion folding (`PROVIDER_QUOTA_FOLD`) is separate
  from item-height folding (`QUOTA_FOLD`): only known numeric zero balances fold
  the provider body, while errors, unknown values and empty results stay open.
  Manual overrides survive redraws and recovered balances always reopen. The
  remaining
  `benefits_<provider>.js` files hold their provider panels. `benefits_panels.js`
  retains the Trae PAT panel, while `benefits_dumate.js` also owns the
  account-loader registry. Classic scripts share top-level bindings, so the
  explicit script order in `index.html` preserves initialization dependencies;
  `app_run_test.js` is intentionally last. `chart_credits.js` consumes
  `MetricsCollector.snapshot().model_daily` and keeps upstream `credit_sum`
  separate from locally estimated `credit_est_sum` in both views and tooltips.
  The overview uses the same date-range predicate as request charts, defaulting
  to today when neither URL nor saved state supplies a selection. `overview.js`
  renders actual-model usage (one row per model, without duplicating shared
  model-order targets), traffic totals and on-demand trend controls. Credit
  provider details retain open state across redraws; empty-model credit buckets
  remain account-level rather than being allocated to models. Credit trends are
  calculated on dialog open and traffic trends on disclosure expansion. Latency
  uses a shared log1p scale with inverse-transformed ticks and real-value labels.
  These are frontend aggregations of existing `/stats` and `/model-order` data;
  no logical request attribution or new upstream requests are introduced.
  The panel mount order in `index.html` is also the visible quota-card order:
  regional twins stay adjacent (CN then Global), Kimi sits between Trae and
  Qoder, and the operational Trae PAT card is intentionally last. Dedicated
  panels put one provider-wide quota refresh in the title rather than repeating
  it on every account card; Trae Global has a separate quota panel and an
  explicit unsupported-check-in row. The UI may update runtime settings but
  must use `core/settings.py` for persistence.
- **`cli/`** is the `buddy usage` / `buddy logs` / `buddy doctor` layer. It is
  read-only and runs in its own short-lived process, so it never imports the
  service startup chain (`__main__`, `ProxyState`) where a bad optional
  dependency could stop it from diagnosing exactly that problem. `usage.py`
  reads the running proxy's `/ui/api/benefits` cache and merges local
  `failover.accounts_status()` (cooldown / credential expiry exist only
  locally); with no service it degrades to the local account list.
  `logs.py` reuses `MetricsCollector` as a **reader** over
  `metrics.jsonl` + archives — the same on-disk rows `/ui/api/logs` serves — and
  derives its stats from `core/metrics_protocol.log_matches`, which the log
  list and the stats share so filters and counts cannot drift. `doctor.py`
  owns the channel id → display name table and the state-dir checks. Two
  derivations are deliberately centralised: the metrics directory
  (`logs.metrics_dir()`, mirroring `__main__`'s `log_file.parent`) is used by
  both `logs` and `doctor`, and account display names come from
  `failover.accounts_status()` rather than re-parsing quota labels.

## Runtime composition

`__main__.py` parses CLI/environment configuration, instantiates enabled
providers, loads persisted settings, and creates `ProxyState`. The application
currently uses a module-level FastAPI app and `ProxyState`; this is intentional
for the single-process local deployment model. Do not introduce an app factory
as a drive-by refactor: it affects lifecycle code, compatibility shims, and
existing isolated tests. Revisit it only when supporting multiple app instances,
workers, or explicit provider shutdown lifecycles.

## Multi-account state

Each multi-account channel (trae / kimi / qoder / antigravity / codex /
codebuddy / copilot) keeps its own state dir `~/.buddy-proxy/<ch>/` with `index.json` (the
account list) plus one 0600 credential file per account. The storage layer —
0600 atomic write, in-process lock + `flock`, self-heal, priority ordering,
reorder validation — lives in `core/account_store.AccountStore` and is used by
**all six** channels. What stays in each `credentials.py` is only the channel's
own semantics: `derive_id`, which fields mean "same account"
(`identity_fields`), whether identity matching is scoped to a subset of entries
(`identity_scope` — codebuddy keeps the CN and Global account systems apart even
when their uids collide), and which extra fields the index entry stores
(`entry_fields`). `AccountRef` in each `credentials.py` is the
source of truth for what the UI/logs see; **every** construction site must pass
fields as keywords and carry `alias` (the display name edited via the admin ✎
button, default `""` = fall back to the default name). Three invariants protect it:

- The index self-heal inside `list_entries_locked()` only **drops** entries whose
  id is malformed or whose credential file is missing/corrupt; it writes the
  remaining raw entries back untouched. It deliberately does not rebuild entries
  from `AccountRef` any more — that rewrite used to erase any index field the
  dataclass did not know about, so adding a field meant also editing the
  self-heal site in the same commit.
- `save_account_cred` upsert (same credential → existing account) only rewrites
  the named credential keys (`nickname`/`name`/`email`/`region`); anything
  outside that list (like `alias`) survives re-login by design. Do not "clean
  up" the dict wholesale there.
- `reorder_accounts` / `rename_account` call the channel's `list_accounts()`
  before touching the store: that is the single enumeration entry point where
  legacy single-account migration and self-heal happen. `AccountStore` only
  knows the generic index, so skipping it validates against a stale/empty list
  and makes the first admin action after an upgrade fail (`当前 0 个`).

`rename_account(account_id, alias)` (also keyword-safe, file-locked like every
other index write) is the sole writer of `alias`; the HTTP surface is
`POST /ui/api/{ch}/accounts/rename` (`{id, alias}`, empty string clears it,
`ValueError` → 404). Display names everywhere run one chain
(`alias > name/email/nickname > id`) in `failover.accounts_status()`, trae
check-in detail rows and the frontend panels, so the quota card and the
check-in card never disagree about who is who. The request log follows the
same rule via **store-id / resolve-at-display**: forward paths write the
stable account id into `metrics` `account` (trae used to write the alias at
request time — that froze old rows on a stale name), and `/ui/api/logs`
attaches `account_name` resolved through the per-channel `accounts_status`
alias chain (`web/ui/queries._account_name_map`, 60 s cache, local reads
only), so a rename retroactively relabels every historical row. Trae PAT has
no aliases; its local profile list resolves an id to `PAT #N（id）`, matching
the quota-card title. Rows that cannot be resolved (pre-change trae rows,
deleted accounts) pass through untouched.

**DuMate's per-request credit is reconstructed, not reported.** Its chat
`usage` has tokens only (verified against a live response: no `credit` /
`credits` field ever), so the log row's Credit cell would sit at `—`. The
account does publish a genuine per-entry consumption bill
(`GET /api/dumate/points/records/usage` on the bceConsole channel,
second-level `createdAt` + signed `pointsChange`), so `web/ui/queries.
_attach_dumate_credits` matches each dumate row on the current page to the
nearest bill entry by timestamp (greedy 1:1, ≤5 s, absolute value taken as
the deduction; measured ~87% of rows match at a 1.2 s median gap) and writes
`credit` + `credit_source='dumate_usage_records'`, which the cell renders
with its own tooltip. Only the page's own `[min ts − 10, max ts + 10]` span
is queried (`dumate.checkin.fetch_usage_records_cached` — 30 s per-range
cache, 24 h clamp because the upstream windows at ~24 h, and the cache
reuses a same-start/superset window since the bill is append-only), so
paging never drags 30 days each time. Upstream down / not logged in is
silent: the cell falls back to `—`, same as any channel that reports no
per-request credit. Unmatched rows are left blank on purpose — an
off-by-one claim would put a number on the wrong request.

**The overview credit charts read the same bill, aggregated per day.**
`chart_credits.js` builds both charts from `STATS.model_daily[*].credit_sum`
/ `credit_est_sum`, so a channel whose rows never carry `credit` shows up
nowhere — which is exactly why DuMate was missing from them (its per-request
`usage` has no credit). `dumate.billing.get_day_totals` fills that gap with
the account-level bill: it queries `records/usage` **one day at a time**
(measured: wide windows are unreliable — a 1-day and a 10-day window both
returned the identical total, a 14-day and a 25-day window both returned a
second identical (larger) total that was still missing the standalone
10-19 day, and only the 30-day window pulled in 10-06/10-05 while still
dropping 10-02; only the per-day query is exact, and the days sum to the
full history), marks each finished day final so a re-scan only re-queries today,
and runs the scan on a daemon thread with an 8-way pool (serial was ~16 s of
TLS handshakes; the first open of the overview now sees data in ~2 s).
`web/ui/queries._inject_dumate_credits` turns the `{date: points}` map into
synthetic `(date, "dumate", model="")` buckets appended to `model_daily` —
`count=0`, so latency / Top-10 / model-mix (all count-driven) are untouched,
and credit charts pick them up as solid "upstream" bars. The bucket is
skipped for any day metrics already carries a non-zero dumate `credit_sum`,
so if the upstream ever starts reporting per-request credit the two never
double-count. Numbers are **account-level**: they include what the account
spent in the DuMate app directly, not just what this proxy forwarded; single
account, so there is no per-account split to do.

**qoder's model catalog is per-account.** The upstream model list is bucketed
by account (a risk-controlled account may only see the Qwen3.8 pair while a
full account sees all 14, and the state drifts), so `qoder.refresh_models`
walks **every** account and stores the union — publishing one account's view
used to erase the others' models from `/v1/models`. The catalog is memory-only
per region; `__main__` installs a background warmup loop (fetch on startup,
re-fetch every `CACHE_TTL_S`) so a restart no longer strands the list on the
bundled static fallback. Per-model account restrictions are an explicit
allowlist in `qoder/models.json` (`{"id": "<public id>", "accounts":
[<uuid>, ...]}` — listed ids **support** the model; unlisted models and
`"all"` mean every account). `forward` filters candidate accounts through it
**before** the failover loop: unsupported accounts are skipped silently (no
cooldown — the account is healthy, it just lacks the entitlement) and an
empty candidate list fails fast with 404 instead of paying a slow read
timeout per restricted account. The JSON loads once at import; editing it
requires a restart.

`qoderintl` is a separate Global-region subclass of `QoderProvider`, registered
at startup only when `--qoder` is active, the primary Qoder provider is not
already Global, and a Global account exists. Its quota panel is deliberately
read-only: account management routes such as `/ui/api/qoder/accounts/order`
operate on CN accounts and must not be reused. Check-in uses the inherited
campaign provider capability and the generic `/ui/api/checkin` route; the UI
renders a separate provider row because check-in rows are provider-driven.
Adding a Global login while the server is already running still requires a
restart for registration.

**Qoder account identity comes from `/api/v1/userinfo`, never from the
token exchange.** None of the deviceToken endpoints (poll / refresh / PAT
exchange) return `name`/`email` — verified live 2026-10-08 — so accounts
logged in before identity backfill existed show up as bare UUIDs in
check-in detail rows and quota panel titles. `credentials.fetch_userinfo`
queries the (previously dead) `userinfo_url` config entry;
`backfill_identity` fills `name`/`email` into index + cred file (alias
untouched), runs once at login (`only_if_missing=False`) and lazily from
`checkin_status`/`_quota_one` when a nameless account appears (per-process
once per account; failures are swallowed — identity is cosmetic). Other
channels were swept for the same disease and are clean: trae/codebuddy/kimi
persist upstream nicknames at login, antigravity uses email as the account
id, and the single-account channels have no per-account rows at all.

Campaign check-in (`/sash/**`) is **fingerprint-targeted** (CN and Global
alike): the upstream only returns the daily `CLAIM_BENEFIT` entry to device
identities it recognizes. Requests therefore carry the desktop app's
`runtime-info`-generated `Cosy-MachineToken/Code/Type` per account
(`qoder/umid.py`, cached 1h, subprocess-based with a static-header fallback
when the binary is absent); without a recognized fingerprint the campaign list
silently omits the check-in entry and the UI misreports "no claimable reward".
For the remaining process-session targeting case, `qoder/campaigns.py` has a
strict read-only desktop-log fallback: it scans only the newest log tail, matches
payload uid exactly, rejects stale/future/expired entries, and is consulted only
when direct results contain no claim action. Direct state always wins; a desktop
claim may replace the same-id `VIEW_DETAILS` placeholder but cannot overwrite an
actual direct claim result.

The ASGI event loop is shared by model streaming and management routes, so
blocking operations must stay off-loop even when wrapped by an `async` method.
Trae's first-event gate and sync iterator both call `next()` on a blocking
upstream generator; each is driven with `asyncio.to_thread`. Qoder quota HTTP
calls run in the quota executor, but waiting for those futures must also be
asynchronous (`asyncio.wrap_future` / `wait_for`); the single-account call uses
`to_thread` as well. Otherwise a slow quota/stream request stalls health,
benefits, and unrelated model routes in the same process.

### Load balancing across accounts

Off by default: a multi-account channel always starts from its first account
(stable primary/backup). Turning on a channel's switch (`settings.json`
`load_balance`, a list of provider ids; mirrored on `ProxyState.load_balance`)
makes `core/load_balance.reorder(state, provider_id, accounts)` return a
weighted random permutation of the accounts instead.

- **Order only, never filtering.** Each channel calls `reorder` *after*
  `failover.available_accounts(...)` (cooldown, region, per-model limits), so the
  switch changes who is tried first, not who may be tried. Off, or fewer than two
  candidates, returns the list unchanged. The failover loop still walks the whole
  permutation on 429/403.
- **Weights are remaining credits from an in-process `QuotaBoard`**, never fetched
  on the request path. Missing/stale (older than `MAX_QUOTA_AGE_S`) readings get
  `MIN_WEIGHT`; if no account has a reading the order is uniformly random.
- **Feeding the board.** `benefits._feed_load_balance` folds each quota result
  into the board using the channel's `_quota_account_ids()` (label `#N` to account
  id; it must come from the same list `quota()` enumerates, otherwise a weight lands
  on the wrong account). `BenefitsManager._load_balance_warm_loop` refreshes quota
  every `LOAD_BALANCE_WARM_INTERVAL_S` while at least one switch is on, so the
  weights do not depend on someone keeping the admin page open.
- **Settings write is incremental.** `POST /ui/api/settings` takes
  `{"load_balance": {"<provider>": bool}}` and changes only the named providers;
  unknown providers and non-bool values are rejected with 400.

## Models and settings

- `web/models_config.json` is the source for static CodeBuddy/PAT catalog
  metadata. New PAT entries use lowercase public model IDs even when the
  upstream model or `config_name` is case-sensitive; `upstream_model` /
  `config_name` are the explicit boundary mapping and must preserve the exact
  upstream spelling. Dynamic providers expose their catalog through
  `BaseProvider.models()`.
- A provider that implements optional async `refresh_models(force=True)` is
  capability-discovered by `web/ui/models_api.py`; only then does its group show
  “↻ 重新拉取”. Its return contract is `list[dict]` (entries shaped like
  `models()`); `/ui/api/models/refresh` nonetheless tolerates plain strings
  (treated as bare model names after stripping `<provider>/`) and skips other
  shapes, because an `aistudio`-style `list[str]` return used to
  `AttributeError` the endpoint into a 500. Every refreshable provider walks
  every account in its region and publishes the successful union (Trae CN
  additionally copies the upstream
  `consumption_rate` back as the credit multiplier; it only probe-verifies
  previously unknown names, never the whole table). Trae CN also filters
  client-private models at fetch time (`display_config.is_custom_model` /
  `builder` — other accounts' hand-added entries must never be republished),
  and both Trae regions run the same **generation convergence** in `models()`:
  when a family has a higher parseable generation in the pool, the lower one is
  omitted from the listing (still callable by name, multiplier untouched).
  Names without a parseable generation never converge. Catalog discovery must not
  reuse the cooldown-filtered chat
  failover list: cooldown is transient and cannot prove an account-only model was
  removed. For Kimi/Antigravity/Trae a partially successful round is therefore
  monotonic (new ids may be added, previous ids stay); only an all-account success
  may confirm removals. The replacement is provider-instance local and atomic;
  an all-failed or valid-but-empty round raises and leaves the previous catalog
  untouched. Newly discovered entries must feed the same runtime lookup
  used by forwarding, otherwise the UI would advertise a model that routing
  silently rewrites or rejects.
- `hidden_models` and `disabled_models` are intentionally different policy
  layers. A hidden `provider/model` is filtered from the models UI, selectors
  and both `/v1/models` arrays, but direct addressing still routes it; a disabled
  pair fails fast. The UI builds the hidden-recovery list from an unfiltered
  catalog and retains missing keys so stale settings remain removable.
- Any persisted model identity must be built with `core.settings.model_key(
  provider, model)`. It normalizes the legacy `workbuddy` name to `codebuddy`;
  bypassing it can make UI policy and runtime routing disagree.
- `core/settings.py` owns local settings path, normalization, and atomic
  persistence. Callers must not open or write the settings JSON directly.
  Every overwrite keeps the previous version as `settings.json.bak` first, so a
  UI write is always reversible. Backing up is best-effort and must never make
  a save fail. The file belongs to the state root: `BUDDY_PROXY_STATE_DIR`
  moves it together with accounts/metrics/logs, while an explicit
  `BUDDY_PROXY_SETTINGS` pins one file. A state-dir-only setup copies the
  legacy `~/.buddy-proxy/settings.json` in on first access, so upgrading never
  silently drops the user's defaults; writing the primary profile from an
  isolated instance is a bug, not a convenience.
- `model_order` (settings key) maps a **bare model name** to an ordered list of
  `provider/model` candidates, tried top-down by `forward._forward_with_order`.
  The key is the name the client asks for, not a channel-scoped pair: one entry
  then covers every channel that publishes it (a `glm-5.3` on four channels is
  one config, not four), and the runtime picks whichever channel claims the name
  first. `forward` also accepts the historical `<provider>/<model>` key form so
  configs written by older versions keep firing.
  **Failover is only legal when an attempt failed before any byte was committed
  to the client** — a retryable `HTTPException`, a transport-level exception
  (`_RETRYABLE_EXC`: `httpx.HTTPError` / `OSError`), or a non-2xx
  `JSONResponse`. A `StreamingResponse` is never replayed (double-billing risk;
  same invariant as `trae/pat/chat.py`). CodeBuddy reports upstream stream
  errors as an *in-band* error chunk, but `CodeBuddyProvider._forward_once`
  has a first-event gate: it drives the generator to its first yield and
  unwraps an error frame (`_error_frame_to_exception`) into an `HTTPException`
  **before** building the `StreamingResponse`, so such failures are ordinary
  pre-commit failures and do fail over. Only errors arriving after a real first
  chunk are never retried (same invariant as `trae/pat/chat.py`);
  `metrics.SSEErrorExtractor` still records that chunk as a failed request in
  `observability._metrics_stream`, so metrics never show a false green.
  A 400 is deterministic and re-raised, with one exception: a **channel block**
  — `400` whose body carries business code `11128`
  (`Illegal API invocation from an unapproved channel`) means this channel
  refuses the client outright, so the router fails over and marks the whole
  channel (`_mark_channel_block`, cooldown key `<provider>/*`, independent of
  the model) so later requests skip it instead of bumping into the same 400
  every time (2026-11-07, dsh). The block is surfaced separately: the admin UI
  reads `_channel_block_remaining` and renders `<provider>/*` marks as a
  **channel blocked** badge rather than an ordinary cooldown, and when every
  candidate is skipped for this reason the request fails fast as
  `channel_blocked` instead of probing a blocked channel once more.
  The business code is recovered by `_upstream_error_code`, which walks the
  wrapper fields (`error`, `details`, `message`, …) **before** reading any
  `code` at the same level — the outer `code: 400` in a stream error frame is
  the HTTP status and would otherwise mask the `11128` inside `details`. Each
  wrapper value is itself unescaped one level (the frame stores the upstream
  body as a JSON **string**), key names are matched case-insensitively, and a
  truncated body (`stream_upstream` keeps `error_text[:500]`) is still parsed
  via `_json_loads_tolerant`, which re-closes unterminated strings/brackets.
  Every block writes one `channel_blocked` diagnostic carrying
  `upstream_code`, so the log alone distinguishes a risk-control block from a
  plain 400 being re-raised. The mark is recorded both in the failover loop
  and inside `_forward_once`'s first-event gate, because the gate's exception
  bypasses the loop's handler; recording twice is idempotent.
  Conversely, **programming errors are not failover material**: a `TypeError`
  escaping a provider is re-raised, not treated as an upstream outage, so a real
  bug surfaces as a 500 instead of being masked by a working fallback channel.
- Routing precedence: an explicit `provider/model` prefix in the request is a
  deliberate instruction and returns before `model_order` is consulted, so a
  prefixed request never fails over. Failover applies to bare model names,
  where the router resolves the owning provider itself.
- Both of those are also **strict-context** paths (invariant I26): the
  candidate's declared window is checked up front, an overflowing candidate is
  skipped rather than truncated, and an all-overflow chain returns
  `400 context_length_exceeded`. Bare-name auto match and the fallback channel
  keep the silent truncation in `core/context_guard.py`, because the client
  there may not know which window applies.
- A prefix naming a channel in `settings.KNOWN_PROVIDER_IDS` that is *not*
  registered this run is a **400 `provider_disabled`**, not a fallthrough.
  Letting it fall through sent the whole `qoder/...` string to the fallback
  channel, which the upstream rejected as `model [...] service info not found`
  — the client then reported "model not found", hiding the real cause (the
  channel was never enabled). Prefixes that are *not* channel names
  (`openrouter/...`) still fall through: `provider/model` is a legal plain
  model id, and `trae`/`traepat` exceptions aside, the router must not claim it.
  The error text comes from `settings.PROVIDER_ENABLE_HINTS` rather than being
  assembled from the prefix — `traepat` has no `--traepat` flag (it rides the
  `--trae` branch, gated by `TRAE_PAT_BEARER`), so a generated hint would name
  a flag that does not exist. The dual-region ids follow the same shape:
  `traeintl` / `qoderintl` have no flags of their own either — they ride the
  `--trae` / `--qoder` branches and register only when at least one
  `region=global` account is logged in, so their hints point at
  `buddy login <provider> --region global` first.
- `core/cooldown.py` owns transient target health: a failed target is skipped
  for a short TTL (escalating on repeat failure). It is deliberately **in-memory
  and not persisted** — a restart is a legitimate reason to re-probe, and user
  intent lives in `settings.json`. Not every failure is cooldown material: a
  **local DNS resolution failure is machine-level**, not this upstream's fault.
  Marking it cools *every* candidate at once and amplifies one blip into a
  whole-model outage with no re-probe for five minutes (measured 2026-10-02:
  all three candidates marked, then `model_order_skip reason=cooldown` for
  5 minutes straight, zero upstream requests dispatched). `core/errors.py`
  (`is_local_dns_failure`) classifies it and `forward` skips the mark — the
  failover still moves to the next candidate, it just leaves no trace behind.
  Classification **must walk the `__cause__` chain**: every provider converts
  the `httpx`/`httpcore` error into `HTTPException(502)` at its boundary, so
  checking the top-level type alone misses all of them. `core/errors.py` is a
  leaf module (stdlib only), same convention as `core/cooldown.py`.
  `describe_exception` lives there too: `httpcore` maps some failures onto
  exceptions whose own `str()` is empty (`httpx.ReadError()`), and a bare `%s`
  on those logs a blank line — it falls back to the type name and the first
  non-empty cause.
  DNS is not the only machine-level failure mode. Same evening, ~1 hour later:
  the local Clash tunnel died and qoder/codebuddy/trae all failed within 50
  seconds — but with genuine `502 Bad Gateway` responses (the tunnel's own
  error page), which is *not* classifiable per-request: the tunnel error body
  and a real upstream 502 look identical once wrapped. So `core/cooldown.py`
  uses a statistical signal instead: **≥2 distinct channels failing for the
  same model within a 60s window ⇒ machine-level burst** (network-class
  failures only — transport errors and 5xx; 429 quota rejections are the
  upstream's own state and never enter the window, so simultaneous rate
  limiting keeps its full 5-minute cooldown and escalation) — the current target
  and the already-marked ones in the window are (re)marked for only 30s and
  never count toward escalation. The first-failing target gets shortened
  retroactively (it was marked 5 min before the second channel's failure
  proved the burst); burst evidence is wiped by `clear()` so a manual
  clear-cooldown can't be overridden by stale window entries. Accepted
  trade-off: two genuinely-broken channels failing within 60s also get 30s
  marks — failover still works, the marks just rotate faster.
- The `model_order` editor lives in its own **Model order** tab of the bundled
  `/ui` page: one card per configured model, expanding to the reorderable target
  list. **Its render source is `GET /ui/api/model-order`, which returns the
  settings field verbatim** — one item per key, so the page shows exactly what
  the config holds. It deliberately does *not* drive cards off the channel
  catalog: `GET /ui/api/models` annotates each (channel, model) pair, so a name
  published by four channels came back four times and the page drew four
  identical cards. Its channel list and model choices (for the "add model"
  picker) come from `GET /ui/api/model-order/options` (the page's global
  `MODELS` is only populated once the models tab has loaded, so the editor must
  not depend on it). Targets are picked from that list but remain free-text,
  because an upstream may accept an id its catalog does not advertise.
- A model card's key is the **bare model name** — no owning channel. The card is
  the config key, and the runtime bare key fires on every channel that publishes
  it, so a channel-scoped key would silently narrow the rule to one channel.
  Related mismatch worth remembering: the catalog's `m["id"]` carries a channel
  prefix (`qoder/deepseek-v4.1-flash`) while `model_order` targets and metrics
  are recorded against the bare name. Looking up the per-model request counts on
  the models tab with the prefixed id made that column read ~0 for every channel
  that prefixes its ids.
- Editing is **page-only**. There is deliberately no row-level order button on
  the models tab: that table's action column grew crowded and the entry point
  became unfindable. The row keeps a `⇄ n` badge (targets, plus `⏸ n` cooled) and
  a clear-cooldown button, nothing more.

## Check-in rotation

Check-in ("打卡") is per-provider: a provider opts in with
`supports_checkin = True` and implements `checkin_status` / `checkin_claim` /
`quota`. `benefits.BenefitsManager` aggregates them for the admin UI and runs
the auto-claim loop. Doubao is one of them: its check-in uses an isolated
connection to the `pc/agent-explore` target in the app's embedded Chromium
(`doubao/checkin.py`), not the chat WebSocket. It reuses a user-owned webview or
creates a temporary background page, closing only the latter; target creation,
load failure, and query completion all preserve the chat target and user pages.
Check-in sessions are serialised from target selection through request and
cleanup so a manual claim and background refresh cannot overlap on the same page.
The measured campaign v3 flow (DoubaoWork 2.34.12, 2026-11-01) is
`POST /alice/ug/campaign/v3/detail/` with `campaign_group_code=
pc_incentive_task_mvp_v3`, then only for an unrewarded `daily_signin`,
`POST /alice/ug/campaign/landing/checkin` with `scene` set to that group. The
claim response must have `data.checked_in=true` and a subsequent detail read
must agree. The page-side detail fetch returns only the daily task because the
full response's `example_cases` exceeds the transport cap. Unknown shapes return
`query_failed`; already-rewarded days never issue the claim POST.

The same detail request was verified without `msToken` / `a_bogus`, so the old
candidate-endpoint and borrowed-signature strategy is gone. **Login is decided by
the server, never by `localStorage.flow_web_has_login`** — that front-end cache
can stay `true` after the session expires. The probe is an empty POST to the real
`/chat/completion` route in the same-origin sign-in page and is tri-state
(`login_state_from_probe`): 401 or `710012001` means logged out; 200 with API
JSON or an SSE business `error_code` means logged in; no response, 404/5xx, and
200 + HTML mean *unknown*. A probe that did not conclude must not be reported as
either state. Three invariants matter because getting them wrong is silent:

- **Check-in enumeration ignores quota cooldown.** `checkin_status` /
  `checkin_claim` walk the full (region-filtered) account list, *not*
  `available_accounts()`: cooldown guards model forwarding, and filtering by
  it silently hid a cooling account from the check-in card — with two
  CodeBuddy accounts and one cooling, the card showed a single-account view
  and summed half the daily credit (user report 2026-10-07, fixed on
  CodeBuddy/Trae/Qoder alike; the quota/forward paths keep their cooldown
  filter).

- **A provider's rotation period is not necessarily a calendar day.** Qoder's
  campaign window is `10:00 → 09:59` next day (verified 2026-09), while
  CodeBuddy / Trae rotate at local midnight. Local history
  (`logs/checkin.jsonl`) dedupes by *calendar day*, so an early-morning poll
  can record the previous Qoder round as "today's claim" and make the rest of
  the day look done. **Anything the upstream reports as claimable therefore
  wins over the local record** (`benefits.claimable_now`) — both for the UI's
  `done_today` and for the auto-claim loop. A provider that contradicts itself
  (`checked_in` *and* `claimable`) is treated as already claimed, so a
  malformed reply costs at most a skipped round rather than a claim request
  per poll.
- **The timestamp source must be reported, not assumed.** `core/checkin.py`
  computes `next_ts` (the moment the current state flips) plus
  `next_ts_source`. Only Qoder's upstream actually returns a window
  (`startAt`/`endAt`, so `upstream`); CodeBuddy returns only the whole campaign
  season and Trae no time fields at all, so midnight is *inferred* from the
  real claim timestamps and must be labelled `inferred` — the UI shows "≈".
  When `next_ts` cannot be computed (season over, campaign inactive), the field
  is omitted rather than filled with a stale timestamp.
- **Multi-account channels report per-account check-in detail.** Trae's
  aggregated badge (`checked_in`/`claimable`) cannot say *which* account
  failed, so `checkin_status` (multi-account) and `checkin_claim` attach an
  `accounts` list (`index`/`name`/state, or `error: 查询失败` for a failed
  probe) and the check-in card folds each account into an inline pill on the
  channel's own row (state shown by the pill's tint, the 已签到 / 可领 / 失败 /
  查询失败 wording and any reason in its tooltip) rather than stacking a second
  line per account — the stacking made broken-down cards taller than plain ones
  and, in the old two-column grid, stretched the short neighbour with dead space
  (fixed 2026-11-01 together with the single-column check-in card rework); the claim toast
  reports each account's outcome too. Qoder also queries each same-region
  account because their campaign lists are independent; it aggregates whether
  any account can claim and exposes the per-account state. Manual Qoder claims
  still claim only the first claimable account in priority order. Single-account
  responses carry a one-row `accounts` list too (2026-10-07): the card layout
  keeps the badge row and the account row uniform across channels, instead of
  a single-account channel like qoderintl rendering a differently-shaped card.
  The aggregation also forwards `daily_credit`/`benefit_kind`/`activity_name`
  (top level and per row) — dropping them made the “每日 +100.00” chip appear
  on single-account channels only. Codebuddy and Trae had the same disease in
  their own aggregations (2026-10-07): both now forward `daily_credit` from
  their per-account payloads (`today_credit` / `credits`) through the
  aggregated rows and top level too.
  **Trae's `daily_credit` is the upstream `credits` field alone** (verified
  2026-12-04: ordinary accounts return `credits=100`, the membership account
  `credits=200`, matching the `total` of that day's new check-in entitlement
  pack one-to-one). The upstream `extra_credits` is a separate bonus allowance
  that never lands in a check-in pack; it used to be added on top, which made
  100 render as 200 and 200 as 300.
  For the same reason the **claimed** amount is read from `status` *before*
  `claim` is called, not after: `claim` succeeds with only
  `{"code":0,"message":"success"}` and no amount, while a `status` query after a
  successful claim always reports `checked_in=true` — indistinguishable from an
  account that had already signed in earlier. Post-claim fallback therefore
  recorded “how much could be claimed today” as “how much was claimed”, which
  inflated `logs/checkin.jsonl` (2026-12-04 logged 1700 credits when 900 were
  actually granted across 8 accounts). An account already signed in records
  `credits: null` (unknown) instead of an invented number.
- **The check-in card declutters (2026-10-07).** When per-account rows are
  present, the top-level state badge is dropped — one badge per account row
  already tells the story, and the aggregate badge next to the channel name
  repeated it (kept when the aggregate query itself failed: there the badge's
  error tooltip is the only lead). The upstream campaign key
  (`activity_name`, e.g. `act-20260930-551`) is no longer rendered as a chip:
  opaque to users, who found it confusing; the field is still delivered for
  log digging.
- **Activity presence is not the same as a claimable check-in.** Qoder's
  campaign list may contain `VIEW_DETAILS` entries alongside, or instead of,
  `CLAIM_BENEFIT`. Only the latter with `CLAIMABLE` is sent to the claim API.
  A non-claimable campaign is reported as “有活动，暂无可领签到奖励” rather than
  “今日无签到活动”, and its claim button stays disabled; this preserves the
  action-type safety check without claiming that the whole activity list is empty.
- **A cached status snapshot expires at its own rotation, not just its TTL.**
  The UI counts down to `next_ts`, so the refresh right after that moment must
  actually show the new state — but the 300 s snapshot cache would otherwise
  serve the pre-rotation state, leaving "已签到" and a disabled button for up to
  five more minutes (long enough for Qoder to lose a whole round, since its
  window expires on miss). `benefits._state_flipped` therefore treats a *past*
  `next_ts` as an earlier expiry, which is free: the cached entry already
  carries the moment it stops being true. Bounded by `FLIP_GRACE_S` (1 h) so an
  upstream that keeps returning a long-past timestamp cannot render the cache
  permanently useless and hammer the upstream on every poll. Ordinary snapshots
  synchronously refresh at this boundary. The `fast=1` first-paint path instead
  returns the old snapshot and kicks a deduplicated background refresh, including
  quota `reset_ts` boundaries; provider detail requests reuse that in-flight query.
  Check-in and quota retain their distinct TTLs.
- **Force refresh is per-scope, not a blanket invalidation.** The check-in
  card's 强刷 button (`benefits_checkin.js refreshCheckin`) posts
  `/ui/api/benefits/refresh` with `checkin: true`, which drops the provider's
  `checkin:{pid}` snapshot (`BenefitsManager.invalidate_checkin`) before
  re-querying — for multi-account channels that means re-hitting the upstream
  once per account. The quota card's ↻ button posts the same endpoint *without*
  the flag and therefore must not drop the check-in cache; the two scopes are
  separate methods so a quota refresh can never carry that per-account cost.
- **Expiry and reset are different things and live in different fields.** A
  quota item carries `expire_ts` (the allowance is voided — plans, packs,
  check-in credits) and `reset_ts` (it refills on a cycle — ZCode's 5-hour
  window, antigravity's weekly pool). Upstreams rarely label which one they
  mean, and the *same field name* means different things in different
  channels: Qoder's `expiresAt` is an expiry, MiMo's `nextResetTime` a reset,
  Trae's `entitlement_base_info.end_time` an expiry — but Trae **PAT's**
  `end_time` is a reset (weekly/daily pools refill at midnight). All of them
  were once fed into `reset_ts` and rendered as "· 重置", which is how Qoder's
  "expires 10-30" displayed as "10-30 resets". Guessing wrong is not
  cosmetic: `benefits._expiring` only
  reads `expire_ts`, so a reset misfiled as an expiry would put "your 5-hour
  window expires in 2 hours" on the warning banner every single round. Items
  also carry `unit` (`credit` / `day` / `count` / `permille`), which gates the
  banner's amount filter — a 200-credit check-in pack expiring in 7 days is
  noise, a 4000-credit plan is not; days and counts are not comparable to a
  credit threshold and are filtered by time alone.
- **The 4-day exception waives "small", never "empty".** Anything inside the
  urgent window skips the amount threshold (2026-11-04 request), but an item
  whose `credit`/`points` remaining is below `EXPIRY_EMPTY_REMAINING` is
  dropped first (`benefits._remaining_state`), regardless of days left — a
  drained pack takes nothing with it when it expires, and reporting "0 left ·
  expires in 2 days" only buries the warnings that matter (2026-11-06
  feedback). The threshold is `0.05`, not `0`, because **the definition of
  empty has to match what the user can read**: the display formatter is
  `Math.round(x * 10) / 10`, so `remaining = 0.004` (a `round(total - used, 2)`
  residue) renders as "0 left" and must be suppressed too, or the fix is
  invisible on screen. The frontend repeats the same constant in its filter as
  a fallback for an older backend or a cached snapshot. Units whose `remaining`
  is a scale rather than an amount (`day`/`count`/`permille`) never count as
  empty, and a missing/NaN `remaining` is `unknown`, not `empty`: failing open
  on "can't tell" is deliberate, the same way an absent `unit` skips the amount
  filter.
- **A quota reading's sign convention is part of its meaning.** Antigravity
  reports *remaining* (`remainingFraction=1` means full) and has no interface
  that exposes the weekly pool at all; CLIProxyAPI shows `100%` for the same
  accounts, which is also *remaining*. buddy renders both `remaining`/`total`
  and `percent`/`used` (progress-bar semantics), so a full allowance shows as
  "剩 1000 / 1000 · 已用 0%" — correct, but it read as "quota is 0" until the
  item also spelled out "满额" and listed `models_in_group`. When one upstream
  hands the same single value to two UIs, a discrepancy is a sign convention,
  not a data difference; say so in the item's `note` rather than guessing.
- **Providers report every quota item; the frontend decides what to show.**
  `quota()` must not truncate `items` for display. CodeBuddy used to return
  only the first 4 packs (`if len(packs) < 4`) and the cut was invisible in a
  specific way: the dropped rows are never sent, so nothing downstream can
  know they exist or say so. Trae has the same shape of bug historically
  (deduped by name, capped at 3, hiding 12 unspent allowances). Row count is a
  *view* concern, so it lives in the view: `benefits.js` renders items through
  `quotaItemsHtml`, which shows only items with remaining allowance, folds the
  used-up ones (remaining ≤ 0) into a collapsed block **after** the live ones,
  and clips the whole region past `--qfold-max` with an expand button. Three
  rules are load-bearing. (1) *Items with unknown remaining are never folded* —
  a PAT failure notice or `reset_pending` carries text, not a number, and
  reading that as zero would hide the one row that matters. (2) *The fold
  decision uses measured height, not an item count* — in the two-column layout
  a narrow card's usable height differs from a full-width card's. (3) *Expand
  state lives in `QUOTA_FOLD`, not the DOM* — the panel is rebuilt from
  `innerHTML` every 30 s (same reason as `_state_flipped` above: the page's own
  refresh cycle is the thing that would otherwise undo the user's action).
  Anything the backend withholds for display reasons is unreachable by
  construction, so "keep the payload small" is not a valid reason to trim here.

## Logging and privacy

**Never log token, UID, request body, response body, tool arguments, or bearer
credentials.** Diagnostic code records only safe metadata such as provider,
model, counts, byte length, status, and short one-way hashes. `--verbose-llm`
and `WB_DEBUG_DUMP` retain compatibility but may add only safe summaries.

## Validation before changing behavior

```bash
uv run ruff check src tests
uv run pytest -q
```

Keep provider changes small and add an offline regression test. Live upstream
probes are billable and must never print credentials or request bodies.

`uv run pytest -q` also runs the tests that encode rules which used to live only in
review comments:

- `tests/test_module_boundaries.py` — layer boundaries (see *Module boundaries*);
- `tests/test_event_loop_discipline.py` — no blocking calls inside `async def`;
- `tests/test_invariants_are_tested.py` — every row of the table below must cite a
  test that still exists;
- `tests/test_ui_admin.py` — the static-file whitelist is derived from
  `web/static/`, so every file there is served and every `*.js` must be referenced by
  `index.html` (a script nobody loads would otherwise fail silently).

## Invariants and the tests that hold them

The rules below are the load-bearing parts of the design: each one is a decision
that is cheap to state and expensive to get wrong. The middle column is where the
code enforces it; the right column is the test that fails when the rule breaks.

This table is checked, not just documentation: `tests/test_invariants_are_tested.py`
parses it and fails when a cited test no longer exists. Renaming or moving a test
therefore forces this page to move with it, which is what keeps the map from
quietly rotting into a list of rules that only *used* to be enforced.

| # | Invariant | Enforced in | Test |
|---|---|---|---|
| I1 | Once a response object has been handed to ASGI, the router never switches to the next candidate — replaying a stream can bill the upstream twice and splice two streams together for the client. | `codebuddy_provider/forward.py` (`_forward_with_order` commit guard) | `tests/test_model_order.py::test_no_failover_after_streaming_committed` |
| I2 | Deterministic 4xx (400/401/403/404) is returned to the client unchanged: another channel cannot fix a malformed request. | `codebuddy_provider/forward.py` (`_RETRYABLE_STATUS`, `_forward_with_order`) | `tests/test_model_order.py::test_non_retryable_http_exception_propagates` |
| I3 | Programming errors (`TypeError`, `KeyError`, …) are never reclassified as upstream failure: a bug that has been "fixed" by failing over is a bug nobody will find. | `codebuddy_provider/forward.py` | `tests/test_model_order.py::test_programming_error_is_not_masked_as_failover` |
| I4 | A local DNS failure fails over but leaves no cooldown mark: a machine-level network blip must not lock an entire model for minutes (2026-10-02 incident). | `core/errors.py` (`is_local_dns_failure`) + `core/cooldown.py` | `tests/test_model_order.py::test_dns_502_does_not_mark_cooldown` |
| I5 | When several channels fail on the same model inside the burst window, all of them get the short cooldown: the fault is the machine, not the upstream. | `core/cooldown.py` (`mark_failed`, `_shorten_to_burst_locked`) | `tests/test_model_order.py::test_two_channels_failing_together_get_short_cooldown` |
| I6 | A 429 starts a short cooldown and never escalates to the one-hour tier: rate limits are a sliding window, and long locks would take a model off the board for every concurrent session. | `core/cooldown.py` (`_RATE_LIMIT_COOLDOWN_S`) | `tests/test_model_order.py::test_429_short_cooldown_never_escalates` |
| I7 | Model matching runs two rounds — all channels' exact ids first, aliases only afterwards — so a channel registered earlier cannot steal another channel's model through an alias. | `codebuddy_provider/forward.py` (auto-match) | `tests/test_model_routing.py::test_two_round_routing_prefers_exact_match_over_alias` |
| I8 | Tool definitions are deduplicated by name before forwarding, first definition wins: upstreams reject duplicate function names, and it must not depend on the client. | `codebuddy_provider/forward.py` (`_dedupe_tools`) | `tests/test_tools_dedup.py::test_duplicate_names_collapse_to_first` |
| I9 | Anthropic `thinking.budget_tokens` is translated into `reasoning_effort` buckets; an explicit `reasoning_effort` in the request wins over the budget. | `protocols/anthropic_adapter.py` | `tests/test_anthropic_reasoning_effort.py::test_thinking_becomes_reasoning_effort` |
| I10 | Sensitive request/response data never reaches the log verbatim — only byte length and a short hash, applied by one last-line-of-defense function. | `core/state.py` (`safe_log_fields`) | `tests/test_endpoints_smoke.py::test_safe_log_fields_redacts_request_data` |
| I11 | Account display names resolve through one chain (`alias > name/email/nickname > id`), and logs store the stable account id so renaming an account still relabels history. | `web/ui/queries.py` (`_account_name_map`) | `tests/test_log_account_name.py::test_account_name_map_resolves_alias_chain` |
| I12 | Log rows keep the stable account id and resolve the display name only when rendering, so a rename does not require rewriting history. | `web/ui/queries.py` (`/ui/api/logs`) | `tests/test_log_account_name.py::test_trae_writes_stable_id_to_log` |
| I13 | A quota item whose remaining amount cannot be determined is never folded away as "spent": unknown is not zero, and folding it would hide the one row that explains the failure. | `web/static/benefits_quota.js` (`quotaItemsHtml`) | `tests/test_quota_fold.py::test_unknown_items_stay_visible_not_folded` |
| I14 | Account-level failover also honours the committed-stream rule: after the first real chunk, an account failure is surfaced instead of retried on the next account. | `codebuddy_provider/failover.py` + `codebuddy_provider/provider.py` | `tests/test_codebuddy_failover.py::test_forward_stream_committed_after_first_real_chunk` |
| I15 | Index self-heal only drops stale entries; every other field in an entry survives verbatim, so a new index field needs no matching change in the self-heal code. | `core/account_store.py` (`AccountStore.list_entries_locked`) | `tests/test_account_store.py::test_list_entries_self_heals_and_preserves_unknown_fields` |
| I16 | Every index and per-account credential file is written 0600 atomically (temp file created with the mode, then renamed): the credential bytes never exist in a world-readable file, not even for the duration of a `write_text` + `chmod`. | `core/account_store.py` (`atomic_write_json`, `AccountStore.write_cred`) | `tests/test_account_store.py::test_atomic_write_is_0600_and_leaves_no_tmp` |
| I17 | Index read-modify-write is one cross-process critical section (`threading.Lock` then `flock` on `index.lock`); two entry points (gateway + CLI/admin) cannot each write back a stale snapshot and lose the other's account. | `core/account_store.py` (`AccountStore.guard` / `FileLock`) | `tests/test_account_store.py::test_guard_serializes_writers_sharing_a_dir` |
| I18 | Identity matching can be scoped to a subset of index entries: two accounts whose upstream uid/refresh_token collide across regions are never merged into one failover slot. | `core/account_store.py` (`AccountStore.upsert_locked` `identity_scope`) + `codebuddy_provider/credentials.py` | `tests/test_codebuddy_intl.py::test_cross_region_same_uid_not_merged` |
| I19 | All six multi-account channels use the one shared index/credential store; a channel that grows its own atomic write, flock, or self-heal copy makes the test fail instead of silently forking the semantics. | `core/account_store.py` + each channel `credentials._STORE` | `tests/test_account_store.py::test_all_multi_account_channels_use_the_shared_store` |
| I20 | Reorder and rename go through the channel's single enumeration entry point first, so legacy single-account migration and self-heal run before validation; the generic store does not know channel migrations. | `*/credentials.py` (`list_accounts()` before `AccountStore.reorder` / `rename`) | `tests/test_antigravity_login.py::test_reorder_accounts_runs_legacy_migration_first` |
| I21 | `settings.json` lives in the state root: moving `BUDDY_PROXY_STATE_DIR` moves settings with accounts, metrics and logs, so an isolated instance never reads or writes the primary profile's settings. An explicit `BUDDY_PROXY_SETTINGS` still wins, and a state-dir-only setup copies the legacy file in on first access. | `core/settings.py` (`settings_path`) | `tests/test_settings_path.py::test_settings_follow_state_dir` |
| I22 | The legacy `settings.json` migration is atomic: a failed or concurrent copy never leaves a half-written target that `target.exists()` would later trust — otherwise the next `load_settings()` reads `{}` and the following `save_settings()` overwrites the whole profile with one key. | `core/settings.py` (`_migrate_settings`) | `tests/test_settings_path.py::test_failed_migration_leaves_no_partial_target` |
| I23 | A `400` carrying channel-block business code `11128` fails over and cools the whole channel (model-independent `*` key), while any other `400` is still returned unchanged: the first is "this channel refuses the client", the second is "this request is wrong". The code is found through escaped-string `details`, case-varied keys and a truncated body, and never confused with the wrapper's `code: 400`. | `codebuddy_provider/forward.py` (`_exc_is_channel_block`, `_note_channel_block`, `_target_blocked`), `provider.py` (`_upstream_error_code`, `_json_loads_tolerant`) | `tests/test_codebuddy_failover.py::test_forward_stream_channel_block_with_escaped_string_details` |
| I24 | The upstream read timeout is a stall detector, never the slow-start budget: it must stay well above realistic time-to-first-byte for long contexts, and total duration is capped separately. | `codebuddy_provider/pipeline.py` (`UPSTREAM_READ_TIMEOUT_S`) | `tests/test_codebuddy_failover.py::test_upstream_read_timeout_is_long_enough_for_slow_first_token` |
| I25 | A `400` that this proxy itself raises for an unknown model (`<channel> 未知模型: X`) fails over to the next candidate, so one channel whose catalog lost `X` cannot lock the whole alias; it is recognised only by the per-channel message phrase plus `provider.accepts_model(missing) is False`, never by `error.type` — the shared `invalid_request_error` type still propagates (2026-12-09 `sn-minimax-m4` incident). | `codebuddy_provider/failover_rules.py` (`_exc_is_local_unknown_model`), `forward.py` (`_forward_with_order`) | `tests/test_local_unknown_model_failover.py::test_order_fails_over_on_local_unknown_model` |
| I26 | Strict routing shares a request-local measurement across candidates. Each target uses its own bounded in-memory calibration and logs the decision independently of upstream usage.  When the client manages its own context against a window the proxy declared (a `model_order` hit or an explicit `<channel>/<model>` prefix), an over-budget request is **never** silently truncated: the candidate is skipped for the next one, and only when every candidate overflows does the client get `400 context_length_exceeded`. The overflow check and the truncation path share one budget (`context_guard.window_budget`, window × 0.88), so a client that compacts down to the reported line is not truncated anyway (2026-12-13 codex `gpt-6.x` incident: replies cut off mid-stream with no compact signal). | `codebuddy_provider/forward.py` (`_declared_window_overflow`, `_forward_with_order`, `_dispatch_once(strict_window=...)`), `core/context_guard.py` (`window_budget`) | `tests/test_strict_context_window.py::test_order_all_overflow_reports_400_to_client` |

