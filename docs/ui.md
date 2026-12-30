# Admin UI (`/ui`)

Open <http://127.0.0.1:8787/ui> (or just run `buddy start` / `buddy ui`).

> **Security:** `/ui/api/*` is **localhost-only (127.0.0.1)**. To manage from the LAN you
> must set `BUDDY_PROXY_ADMIN_OPEN=1` (at your own risk). `/v1/*` is unaffected.
>
> **Performance:** every tab is **lazy-loaded and fetched in parallel**, each with its own
> skeleton screen — opening the UI never waits on the slowest query (the request log, which
> re-reads and parses the whole JSONL tail on every poll). A manual refresh invalidates
> in-flight requests, so a late stale response can never overwrite a newer one.

---

## Models

| Feature | Description |
|---|---|
| Browse by provider | All models are grouped by provider |
| **Set as default** | Requests that arrive **without a `model` field** are routed to it. Persisted in `settings.json`; `--default-model` only seeds it on first start |
| **Live search** | The box sits above the model list and filters by provider id/name or model id/name (case-insensitive, purely front-end — no request is sent). A matching provider keeps its whole table, a matching model keeps only the matching rows, and providers with no match disappear entirely. Searching force-expands everything and disables the expand/collapse buttons; clearing the box **restores your exact expand layout**. Search never touches persisted preferences, and the query survives the 30-second auto-refresh |
| **One-click test** | A 「测试」(Test) button on every row sends a real `hi` upstream and shows latency, tokens, a reply preview, **the provider/model that actually answered** (e.g. `zcode/glm-5.3`, including the case where model-order failover picked it), and **which account was used** (nickname + tail). The dialog's footer lets you pick a specific account instead of 「自动选择」(auto) and hit 「重新测试」(test again): `POST /ui/api/test` accepts `account_id`, and `GET /ui/api/test/accounts` lists candidates for providers that have an account pool. Non-streaming, `max_tokens=256` — a **real billed** upstream call |
| **Copy button** | Copies the **provider-prefixed** full name (`trae/gpt-6`) — exactly the string a client puts in its `model` field |
| **Catalog refresh** | Providers with a live-catalog capability (Qoder / Kimi / Antigravity, …) show 「↻ 重新拉取」(↻ Refetch) in the group header: it queries every account (including ones excluded by cooldown), takes the union, and atomically swaps the in-memory catalog. On partial success it **only adds, never removes** (a failed account may be the only source of some ids); if everything fails, the last good catalog is kept |
| **Hide** | Deliberately one notch weaker than disable: the model is removed from the models page, the pickers, and both `/v1/models` arrays, but an explicit `<provider>/<model>` request still works. Persisted as `hidden_models`; even if the upstream deletes the model, it can be restored from the 「已隐藏」(Hidden) dialog |
| **Disable / time window** | Disable a `(provider, model)` pair → fail fast; time windows such as `22:00–08:00` or `12:00–14:00` |
| Double-click a row | Toggles a light highlight, **in-memory only**, gone on refresh |

---

## Model order (candidate failover)

A separate tab. **However many keys are in the config, that's how many cards the page shows** — it does not expand the provider catalog.

Expanding a card gives you an interactive list of candidate upstreams: add, remove, **drag / ▲▼** to reorder. Requests are tried top to bottom.

| Situation | Handling |
|---|---|
| Fails **before anything is written to the client** | Try the next one; the failed candidate cools down for 5 minutes (escalating to 1 hour on consecutive failures) |
| **Local DNS resolution failure** | Try the next one but **do not cool it down** — that's your machine's problem, not the upstream's; cooling all three candidates would turn a 1-second network blip into 5 minutes of 「模型不可用」(model unavailable) |
| ≥2 providers fail on the same model within 60 seconds | Treated as machine-level jitter: cool down for only **30 seconds** (retroactively shortening the one that failed first) and **never escalate** |
| Upstream `400 + 11128` (risk control rejecting the client) | The **whole provider** cools down for 5 minutes and is skipped; the UI shows **⛔ 「渠道封禁」** (⛔ Channel banned), distinct from an ordinary cooldown and clearable by clicking it. If every candidate is banned, the request fails with `channel_blocked` |
| The proxy's own 「未知模型」(unknown model) 400 | Try the next one — one provider's stale catalog should not lock up the whole alias |
| Candidate disabled / outside its time window | Skipped; when **all** of them are unavailable, the 502 names the reason and points at /ui |
| **The stream has already been written** | **No failover** — the upstream would bill twice |

> 「机器级抖动」(machine-level jitter) counts network-class failures only (transport errors, 5xx).
> 429 is the upstream's own state: two providers running out of quota at the same time
> **still eat the full cooldown**.

- The key is the **bare model name** (`deepseek-v4.1-flash`) — it means "when this model is requested, try these providers in this order", so one config entry covers every provider publishing that name. Candidates are written as `provider/model`.
- An empty list = back to the historical behavior (route purely by model id).
- The **⇄ N** badge on a model row distinguishes 「本通道该模型的精确冷却」(this provider's exact cooldown for this model) from 「其它候选在冷却」(other candidates are cooling down); hovering shows the specific candidates and the seconds remaining. The **清候选冷却** (Clear candidate cooldowns) button clears target-level marks across the whole order without touching the order itself or provider bans.

---

## Check-in & quota

### Automatic check-in

CodeBuddy / Trae / Qoder expose a daily check-in: tick 「自动打卡」(Auto check-in) and the
claim runs on a schedule every day (09:30 by default; if the service started late, it
catches up immediately). Overseas Qoder accounts go through the same inherited
campaign check-in path, and get their own row when `qoderintl` is registered.

The last 35 days are shown as a calendar — **calendar on the left, that day's detail on the
right** (which providers checked in, how much each got, the total). Click any cell to
switch; today is the default. The selected date lives in `CAL_SELECTED` rather than in the
DOM, otherwise the 30-second full-page re-render would bounce it back to today. A `—` for
the amount is **deliberate**: `credits` only records what was claimed locally, and days
merged in from upstream check-in history never had one. 「立即打卡」(Check in now) claims
manually.

Campaigns can be seasonal — when the CodeBuddy campaign is off, the UI shows
「今日无签到活动」(No check-in event today) and skips. History is appended to
`logs/checkin.jsonl`.

### When the next claim opens

Each row shows when the next claim opens (**computed locally, no upstream call**; the
once-per-second heartbeat only flips 「今天」(today) to 「明天」(tomorrow) at midnight, and
stops when you leave the tab or the page is hidden — users reported that an "in 21 h 33 min"
countdown crowded the first row, and an absolute time is enough).

The three providers **rotate at different times**, so the timestamps come from different sources:

| Provider | Window | Source marker |
|---|---|---|
| Qoder | `10:00 → 09:59 next day` | `upstream` (upstream returns `startAt`/`endAt`) |
| CodeBuddy / Trae | Local midnight | `inferred` — upstream has no such field at all (CodeBuddy only gives the whole campaign season, Trae has no time fields whatsoever), so it can only be inferred from the real claim timestamps in `checkin.jsonl`; the UI marks it with a dashed border and an italic timestamp |

When Qoder's current round hasn't been claimed yet, what's shown is **this round's deadline**
(miss it and it's gone), not the start of the next round. When the next time can't be
computed (campaign over, end of season, nothing today) it is **not shown at all**, rather
than showing a stale timestamp.

The moment the timestamp flips, the next poll picks up the new state **immediately** — the
same instant is also the expiry condition for the cached snapshot (otherwise the rotation
would land inside the cache's 5-minute TTL, the UI would keep showing 「已签到」(Checked in)
with a greyed-out button, and 5 minutes is enough for Qoder to lose an entire round). To
keep an upstream that keeps returning a long-ago value from pinning the cache, this early
expiry only applies within a 1-hour grace window.

### 「今天已签」(Checked in today) is decided by the upstream

Local history dedupes by **calendar day**, while Qoder rotates at 10:00, and the two don't
line up: an early-morning poll would record **the previous round's** `checked_in` as today's
claim, so when the new campaign opened at 10:00 and the upstream said `claimable`, the old
logic skipped it all day while the UI still showed 「已签到」 with a greyed-out button. Now
**anything the upstream reports as claimable gets claimed**, and the button is no longer
wrongly greyed out. CodeBuddy / Trae, which rotate at midnight, are unaffected.

### 「强刷」(Force refresh) refreshes check-in only

It bypasses the cache, re-queries that provider's check-in state, and applies it in place:
the check-in row, the calendar, and the tab badge repaint, and nothing else moves. (The old
implementation force-refreshed the entire `benefits` payload and re-rendered the whole page,
which dragged along a `stats` refresh, rebuilt every provider panel with its own `accounts`
GET, re-queried Traepat model load, and re-probed DuMate's local state — a dozen-plus
requests from one click, reported on 2026-11-01.)
Everything else waits for the regular 30-second poll. The account snapshot loader also
**coalesces in-flight requests per provider** (`acctFetch`), so a poll colliding with a
full-page re-render doesn't fire the same `accounts` GET several times side by side.

### Expiry and low-balance alerts

The banner sits at the top of the 「打卡 & 额度」(Check-in & quota) tab. Two kinds:

**Expiring** (validity-based quota: plans, resource packs, check-in credits, top-up packs).
`expire_ts` (expiry → void) and `reset_ts` (periodic reset) are now **two independent
fields** — they used to share one, which is why Qoder's `expiresAt` was rendered as
"resets 10-30", making it look like expiry was never tracked at all. Now only the former
drives the alert, so ZCode's 5-hour window and antigravity's weekly pool are no longer
mistaken for "about to expire".

A banner appears when something expires within 7 days: a one-line summary (how many items,
which is soonest) plus a **two-level list**. The first level is one row per provider (low
balance / N items expiring / nearest date); expanding it reveals the second level (account
`#N` / resource pack / expiry date / days left), with expired items in red and anything
within 4 days marked 「N 天」(N days). **A provider takes exactly one row no matter how many
resource packs it has**, and account attribution is never aggregated away. The expand state
lives in `EXPIRY_FOLD` rather than in the DOM (the whole page is rebuilt from `innerHTML`
every 30 seconds, which would wipe DOM state — a user would expand a row and watch it
collapse by itself 30 seconds later).

The filtering logic lives in exactly one place on the backend (`benefits._expiring`); the
front end only renders. Beyond the 7-day window, credit-based entries (`unit == "credit"`)
must also have **remaining > 300** to qualify — otherwise a 200-credit check-in pack entering
the window would stuff the banner and bury the plans that actually matter. Non-credit units
(MiMo's remaining days, ZCode's count, antigravity's per-mille) aren't comparable to 300, so
they are filtered by days only.

The **4-day exception** (`EXPIRY_URGENT_DAYS = 4`) skips the amount filter, because quota
about to be permanently voided is worth flagging no matter how small. But **anything that
reads as "0 left" is never reported** (user feedback, 2026-11-06: "a resource pack about to
expire with 0 remaining doesn't need an alert, that's just silly"). The 4-day exception
waives the **small amount** case, not the **empty amount** case — a drained pack takes nothing
with it when it expires, so reporting it is pure noise that pushes real alerts down. "Empty"
is defined as `remaining < 0.05`, not `== 0`: display formatting is `Math.round(x*10)/10`, so
anything below 0.05 already renders as 「剩 0」(0 left), and a strict `== 0` would report
rounding residue like `0.004` as "0 left" too. Front end and backend hold the same line (the
front end filters again as a fallback for an old backend or a cached snapshot); entries whose
remaining is **genuinely unknown** (missing field, NaN, non-monetary unit) still pass —
"unknown" is not "zero".

**Low balance** (2026-10-03): providers that are far from expiry but nearly out of balance,
which would otherwise only surface on the day they run dry. The threshold is **per unit**:

| Provider type | Criterion | Why |
|---|---|---|
| Credit-based (CodeBuddy / Qoder / Trae) | Total remaining `< 300` credits | 950 is 950, percentages are irrelevant |
| Not credit-based (ZCode / MiMo / antigravity) | Remaining percentage `< 8%` | There's no "credit" to count |

The summation rule matches the quota card title (if the card says 「剩 X / Y」 (X of Y left) —
that's what's judged): providers carrying the `sum_items` flag are summed first (Qoder's
coexisting quota items), and those without it take only the first item (Trae's resource packs
are a **breakdown** of the total it already reports, so adding them double-counts; CodeBuddy
puts its own precomputed total first, same reasoning). The rule lives in exactly one place on
the backend (`benefits._quota_low`); the front end only renders. **Exactly equal** to the
threshold (=300 / =8%) does not count as "below".

The front end groups by provider and folds low balance and expiry into **one expandable row**
(user request, 2026-11-04) — the old per-provider dedupe hid packs expiring within 4 days;
now they are folded rather than dropped, and both kinds of detail are still there once
expanded.

### Quota cards

- Each provider panel can be **collapsed individually**, with the state in `localStorage`
  (`bp-quota-fold`), so it survives page reloads and the 30-second auto-refresh. A provider
  you have never touched defaults to expanded while it still has balance, and to collapsed
  with 「无剩余额度」(No quota left) / 「无额度数据」(No quota data) when it is exhausted or
  empty. You can also **click any non-button area of the title row** to collapse / expand it
  (clicking ↻, import, load-balancing / session-rotation toggles, reset-ticket buttons and
  other labels only triggers those). The small chevron at the far right of the title row only
  shows the current state: pointing down ▾ when expanded, rotated right ▸ when collapsed (the
  same chevron as the model list groups; it is not a button). The title row itself is
  `role="button" tabindex="0"`: focus it with Tab and press Enter / Space to toggle too
  (a focus outline shows where you are). The title row also has **expand
  all / collapse all** buttons (same pattern as the model list page); one click flips every
  rendered provider's outer fold and records it in `bp-quota-fold` (providers you never toggled
  individually also get an explicit entry, so an exhausted provider's default-collapsed state
  cannot swallow "expand all").
  Errors, unknown balances, empty data, and Free / unlimited notices are **never**
  treated as 0.
- The title row has **one ↻ button for the whole provider** (not one per account). It
  invalidates and re-queries the entire provider, applying the returned snapshot directly.
  Header import, add, credits refresh, nickname refresh, and quota refresh actions use
  unified 28×29 icon buttons (`quotaHeaderIconButton`) with distinct SVGs, `aria-label`,
  and instant Tooltip (`#bp-tooltip`) on hover or keyboard focus (plus wrapping for longer
  descriptions). Touch taps execute the action directly without being swallowed by the
  Tooltip; fold toggles also show `#bp-tooltip` hints.
- Click either a routing switch or its label to toggle it, or focus the switch and press Space.
  On narrow cards, each switch and its label stay together when the controls wrap.
- The card title shows 「剩 X / Y · 已用 N%」(X of Y left · N% used). Whether the title sums is
  decided by the `sum_items` flag the provider explicitly declares: Qoder's subscription quota
  + bonus pack + dedicated credits are **genuinely coexisting** quotas whose sum is the account
  total (upstream's own `totalUsagePercentage` computes it the same way); Trae's benefit packs
  are a **breakdown** of the total it already reports, so adding them double-counts; ZCode /
  MiMo have fundamentally different units (5-hour window vs monthly window; percentage vs
  days). So summing must be an explicit opt-in and is off by default — a new provider is never
  silently mis-summed.
- **Used-up entries are folded away**: they move into a 「已用完 N 项」(N used-up items) block
  at the bottom, collapsed by default and shown on click, placed **after** the entries still
  in use (they are history, not current state, so they are separated by a dashed line and
  dimmed one notch). When the block exceeds **208px** (`--qfold-max` — JS reads this CSS
  variable so the cap exists in exactly one place) a bottom fade plus 「展开全部 N 项 ▾」
  (Expand all N items ▾) is added; once expanded it shows its natural height and the button
  becomes 「收起 ▴」(Collapse ▴). The decision is based on **measured height**, not item count
  — in a two-column layout a narrow card and a full-width card have different usable heights,
  and cutting by count would cut the wrong thing.
- **Entries with unknown remaining are never treated as used up** — PAT failure notices
  (`remaining` holding text like 「2/9 个账号查询失败」, "2/9 accounts failed to query") and
  `reset_pending`'s 「用量待确认」(Usage pending confirmation) are **unknown**, not **unused**.
  Folding them away as 0 would hide exactly the failure the user most needs to see. The main
  quota list, the Trae PAT panel, and the antigravity panel all share this implementation.
- Multi-pool providers (antigravity's `Claude/GPT` + `Gemini` pools, Kimi's 5h + 7d pools,
  Trae PAT resource packs) are aligned by group across accounts and list each group's remaining
  in order, separated by `/` (each group is colored by pool, with the cap in parentheses, to
  distinguish it from the `left/total` fraction form); hovering shows the full group breakdown.
  Accounts that only have a percentage, and notice rows, are **never** mixed into the absolute
  total.
- A **✎** next to an account card title edits the display name (`alias`). It changes the name
  only — credentials and failover priority are untouched — and the name is shared end to end
  (the quota card title and the check-in row use the same name). The alias lives in the account
  index, separate from credentials, so re-login (the upsert only rewrites named fields such as
  `nickname`/`name`/`email`) and index self-healing rewrites both preserve it.
- The account subtitle **no longer shows 「token 剩 Xh」(token Xh left)**: access tokens refresh
  automatically within hours, so that number says nothing about how long the account stays
  usable (qoder once computed 497759890.1h — milliseconds epoch minus seconds). The subtitle
  keeps only what is meaningful: region / cooldown (quota / account / suspected ban) / missing
  items.
- Kimi's quota row now reports upstream's **absolute credits** (`limits[]` / `usage`
  limit/used/remaining take priority, `used_ratio` is only a fallback) — the old
  「剩 93.31/100」 was really a percentage wearing credits' clothes.
- Quota responses are cached for 5 minutes. The Trae PAT standard pool has **no active query
  API** — its usage is collected passively from `4031` (quota exhausted) error bodies, and that
  error only fires when the pool is already full, so a snapshot past `reset_ts` shows
  「重置 · 待确认」(Reset · pending confirmation) instead of a stale 100%.
- The quota page is the only endpoint in the admin UI that touches the network, and it is
  bounded four ways: first a DNS+TCP liveness probe of the gateway (if it's unreachable the
  whole round is skipped and each account is served from cache) → a 6-second timeout per
  account → accounts run concurrently on a shared thread pool → **an 8-second cap on the whole
  round** (timed-out accounts fall back to cache first while their requests continue in the
  background). So latency doesn't grow with the number of accounts. When the gateway is
  unreachable or some accounts fail, an explicit 「n/m 个账号无新数据」("n/m accounts have no
  fresh data") warning is shown; failures are cached for only 30 seconds (successes still for
  5 minutes), so a brief network blip heals on the next round.

### Multiple accounts

| Feature | Description |
|---|---|
| **Account manager dialog** | The 「👥 账号管理」("Account manager") button at the top of the page opens a dialog listing **every local account per provider** (`GET /ui/api/accounts`, a local credential-index read plus the already-cached quota result in memory — no upstream re-query) — so **expired, token-missing, or quota-unreachable (`query_failed`) accounts are all listed** instead of being hidden by the quota-card grouping. Each row shows its status (token missing / login expired, re-login needed / quota query failed / account or quota cooldown with time left / disabled / banned / OK) and stays consistent with the quota panel: when the panel says 「N/M 个账号取不到额度（#5）」, the matching account index gets `quota_error` (and `cred_invalid` when known) instead of showing a green 「正常」 just because a refresh_token string exists on disk; no cache / not yet queried never marks anything failed and a 「删除」("Delete") button with confirmation (`POST /ui/api/accounts/delete`, removes the credential file too). A successful delete updates the dialog list, that provider's account snapshot, and its re-queried `quota` in place — only that provider's panel repaints, never a page-wide `refreshAll`. Providers that reuse a local login session and cannot delete accounts (dumate / joycode / comate) are greyed out with the reason stated; the dialog never silently calls a no-op |
| **Load balancing** (off by default) | Providers with more than one account get a checkbox in the quota card header. When on, accounts are ordered by **random selection weighted by remaining credits**, so accounts with more left are tried more often. Reordering only happens among accounts that already passed the cooldown / region / model filters; turning it off restores the exact original order, and 429/403 still walks the rest of the list via failover. Weights come from the in-process quota readings (**never queried on the request path**); accounts without a fresh reading get a small floor weight, and if none have readings the pick is uniform random. While enabled, a background warm-up refresh runs every 10 minutes |
| **Session rotation** | When checked, each new explicit session gets an account round-robin, and later turns stick to that account. When off, the stable primary/backup order is kept (independent of the load-balancing switch). Bindings are isolated by `provider + model + session`, kept in memory, expire after 6 hours idle, and are capped at 4096 (session ids are hashed). An explicit id wins; clients without one (Kimi Code / DSH / Claude Code) use 「客户端产品名 + 首条用户消息」("client product name + first user message") as an anonymous fingerprint (Anthropic content blocks `[{type:"text"}]` on `/v1/messages` are understood too; image blocks are only counted, their base64 never enters the fingerprint), so later turns of the same task stick while different tasks rotate apart (a new session from the same client with the same opening message is indistinguishable). Only a successful failover promotes the backup; a concurrent success that has already expired cannot undo the choice. **A stream that has been written is never replayed** |
| **Account status** | Account-level errors (401 invalid credentials / 429 quota exhausted) cool down the current account and automatically switch to the next one. CodeBuddy reads the multi-account store (not the legacy session from process start), shows the CN account count, and distinguishes 「未登录」(Not logged in) from 「凭据失效」(Credentials invalid); an expired access token with a refresh token still counts as usable; an overseas account never marks the CN default provider as logged in |
| **Check-in detail** | Multi-account providers default to compact account pills with a separate expand button that opens a two-column grid (one column in a narrow container) showing each account's real status, message, and failure reason. Single-account rows have no collapse control; renaming, refreshing, and claiming never trigger a collapse, and the choice survives both partial refreshes and full-page repaints |
| **Pin 📌** | Moves the account straight to priority #1 |
| **Account operations don't redraw the page** | Delete / reorder / rename / disable only update that provider's panel in place (account snapshot + that provider's quota items) — no page-wide `refreshAll` re-fetching `benefits`, so other providers' cards don't flash back through loading/repaint. Both delete and reorder responses carry the re-queried `quota`, which the front end merges into `BENEFITS` and repaints that panel from; if a response has no `quota`, the deleted account's quota items are trimmed locally from the snapshot and the trailing `#N` numbers shifted down, still repainting only that panel. Deleting from the **account manager dialog** follows the same path: a response without `quota` falls back to one single-provider fetch (`/ui/api/benefits/provider/{pid}`), never a whole-`benefits` re-fetch, so the deleted account's card disappears at once (not after the next poll) while other providers' cards stay untouched |
| **CodeBuddy failed accounts show as account cards** | When an account's quota query fails (credentials revoked / unreachable), the CodeBuddy panel (CN and Global) renders **one account card per failed account** — title = account name, reason = 「凭据失效，需重登或删除」 or 「取不到额度」, with the usual account buttons (✕ delete, ✎ rename, ▲▼ order, 📜 usage) — in the same grid after the normal cards. It does **not** additionally stack a 「N/M 个账号取不到额度（#N）」 summary notice on top: that duplicated the same failed account twice and hid which account it was. The single-account summary notice is kept only when there is no per-account item to attach to |
| **Raccoon password change** | The 「改密码」(Change password) dialog for auto-renewing accounts immediately generates a strong password with Web Crypto; you can edit it or regenerate before submitting. The request is protected against double submission and cannot be closed while running. The result is shown only once; if re-login fails, a copyable recovery password is kept, but it does not go into a toast |

### Trae PAT panel

Each quota card is titled `PAT #N (profile id)`, and the title row carries that account's
local token / cooldown state (**a purely local read, no network**). The token refresh button
sits in the panel header and only fills in missing / about-to-expire tokens. The per-model
load section follows the account cards in a two-column grid (cached 10 minutes), sorted by
load descending with unloaded models sunk to the bottom. The operational Trae PAT panel is
deliberately placed **last**.

---

## Statistics and charts

- Per-provider / per-model request count, error count, average latency, and token usage: a
  daily stacked chart, a Top-models bar ranking, and the latest 50 requests.
- Charts follow the shared date-range picker: 「今天」(Today) includes only today, while the
  other presets and custom ranges use their corresponding dates.
- The overview defaults to today (keeping an explicit / saved choice), in priority order:
  local service resources → provider credit consumption (expandable to model detail) → latency
  grouped by provider → actual model usage split by provider → traffic. Latency bars use a
  **shared logarithmic scale** so outliers don't flatten the small ones; labels and tooltips keep
  the true averages (failed attempts included).
- **Local service resources** cover only the Buddy Proxy Python backend process itself (current
  resident memory, single-core-basis CPU over a sampling window, sampling status), **not** the
  WorkBuddy desktop app's Electron process tree. The backend samples every 2s; while the overview
  is visible the page polls the lightweight `/ui/api/process` endpoint every 5s and stops when the
  tab or page is hidden. A failed collection shows "unavailable" rather than a fake zero and never
  breaks the other sections. The endpoint is local-only; `core/process_stats.py` reads the process
  via `proc_pidinfo` (macOS) / `/proc/self/statm` (Linux) and never returns the command line, paths,
  or PID.
- The credit trend is only computed when its dialog is opened; the daily request trend is
  collapsed by default and computed on expand.
- **Upstream actual charges (solid) and local estimates (45% opacity) are always kept apart**,
  each labeled with its own amount in the tooltip, and any total that includes estimates says
  so. Providers that have only a multiplier and no per-request charge are **excluded** — we
  don't fabricate consumption out of "multiplier × request count".
- **DuMate is shown too**: its per-request `usage` carries no credits, but the account has a
  real daily bill, so the overview injects one account-level synthetic bucket per day (from
  `dumate.billing`, queried day by day and refreshed in a background-thread cache — wide
  windows are unreliable, they measurably miss isolated days in the middle, and at 30 days they
  even contradict the sum of the individual days), rendered as a solid "upstream" bar. **It is
  account-level**: it covers everything the account spent that day (including what you used
  directly in the DuMate app), not just what this proxy forwarded.
- Credit aggregation is rebuilt from the JSONL logs after a restart (yesterday's archive
  included).
- For multi-account providers (qoder / kimi / antigravity / trae / traepat), every log line is
  tagged with **the account that actually served it** (after failover, the one that succeeded).
- Every completed request appends a line to `logs/metrics.jsonl`; the tail is re-read at
  startup so history survives restarts (kept for 30 days).
- The latency column on the models page shows **the average of the last 3 real measurements**
  (hover for each sample, with the 14-day mean alongside) — a 14-day mean is too far from
  "what this provider feels like right now".

---

## Request log

- For requests forwarded through Buddy, TTFT measures from provider dispatch to the first nonblank streamed model text. It excludes routing and queue time before that dispatch, and ignores metadata, reasoning and tool frames. Non-streaming responses have duration but no separate TTFT. Imported Orca ACP records are not forwarded through Buddy and keep both timings unknown; historical records are not backfilled.
- The list is **one compact table**: 时间 / 通道 / 模型 / 客户端 / TTFT / 总耗时 / Tokens / 积分 / 状态
  (time / provider / model / client / TTFT / duration / Tokens / credits / status) — one request
  per row, columns aligned, row height ~45px (about 20 rows per screen). Narrow viewports
  (≤1100px) **stay on the same table** instead of switching to a card list: columns shrink
  proportionally and long text (model / account / client names) is ellipsized inside the cell
  (hover for the full value), with no horizontal page scroll. The header stays sticky.
- There is no separate 「最近请求」 (Recent requests) heading row; the 「↻ 刷新」(↻ Refresh) in
  the date / filter toolbar refreshes **all dashboard data**, and is no longer an isolated
  button in the global top bar.
- Paginates through `logs/metrics.jsonl` plus the 30-day archive, filterable by date range,
  provider, model, and client. Filters and the date selection live in the **URL query** — a
  refresh or a shared link restores the same view.
- The filter buttons default to **at most one row** (the unified toolbar button row height is
  28px): provider/model/client groups that exceed one row are clipped and a
  「更多筛选 ▾」(More filters ▾) appears to expand to full height (「收起 ▴」, Collapse ▴).
  Whether there is anything to expand is decided by **measured height** (`--lfold-max` is the
  single source of truth), and the expand state lives in a module variable so the 30-second
  page rebuild doesn't close it.
- The header has a **donut chart grouped by model**, **collapsed by default** (only the title /
  subtitle / arrow; click the arrow to expand — it auto-expands on error so an error message
  isn't hidden behind a fold, and the collapsed state likewise survives repaints). Slices are
  grouped by model name (the same model served by several providers is one slice; hover to
  split by provider), showing request count, share, and error count, and clicking a legend row
  focuses that model.
  > It **deliberately does not reuse the log query path** — every `query_logs` call rescans the
  > JSONL and the archive (~38ms for 30 days), whereas the donut reads an in-memory
  > `(date, provider, model)` count table on `MetricsCollector` that is incremented in
  > `record()` and filtered only by date at query time (**0.023ms**, about 1600× cheaper, so
  > the 30-second poll is effectively free). The cost is a one-time full re-read of the current
  > file plus the 30-day archive at startup (a few hundred milliseconds at real line counts,
  > counting only — token / latency aggregation is unaffected). It reads the **entire file**
  > rather than the 2MB tail fed to the in-memory aggregation, so archives larger than 2MB
  > don't silently lose their first half; when the window starts before the oldest archive, the
  > subtitle is marked `≈`.
- The provider / model filter buttons below also narrow this chart (**the client filter does
  not** — the count table has no client dimension), and the subtitle says so when a filter is
  in effect.
- **Credit column**: if the upstream reports it, the per-request amount is shown (CodeBuddy,
  Qoder, any provider that fills in `usage`); otherwise it falls back to an `≈` estimate. Trae
  uses **measured per-token input/output rates** (`MEASURED_CREDIT_RATES`, reconciled against
  the official usage records) multiplied by `current multiplier / calibration multiplier` — so
  changing `MODEL_CREDITS` automatically follows the panel's repricing; models not yet measured
  use a multiplier-based rough estimate. ZCode uses the official Coding Plan deduction
  coefficients (including cache hits and time-of-day discounts). **DuMate has one extra path**:
  each log line is matched by timestamp to the nearest billing entry (1:1, tolerance ≤5s,
  measured ~87% match rate with a 1.2s median gap) and shows the **real charge**, not an
  estimate; lines that don't match still show `—`. Only the current page's time span is queried,
  with a short cache, so paging doesn't drag in 30 days. Display keeps 2 decimal places
  (matching Qoder's official site); the raw value stays in `logs/metrics.jsonl`.

### 🧾 Reconciliation

A button next to 「↻ 刷新」(↻ Refresh). Pick a provider + account, and it reconciles **every
record** in the selected date range against the upstream's per-request consumption ledger.

Only **strict one-to-one** evidence flips a row from estimate to exact: each row takes the
nearest official entry within ±5 seconds, and that entry must in turn claim **only** this row
(mutual nearest neighbors). **Equidistant ties are never adjudicated** — picking one would be
inventing a number. Rows with no matching entry, entries already claimed by another row, and
same-second ambiguity clusters all keep their estimate along with the reason. Failed requests
are excluded (they produce no official charge, so claiming one would be inventing
consumption).

Today only DuMate goes down this path (its `records/usage` is a genuine per-request charge);
CodeBuddy is already exact; Trae / Raccoon ledgers are session- / task-level and are
**deliberately not amortized down to individual requests**.

Reconciliation is a background job — closing the dialog doesn't stop it, reopening restores
the same progress, and progress / results are persisted in
`metrics.jsonl.reconciliation-job.json`. A job left running by a restarted process is reported
as failed rather than spinning forever. Results live in a separate
`metrics.jsonl.reconciliation.json`; **the original JSONL is never rewritten** (it is an
append-only audit trail). Rows are keyed by the `log_id` (uuid4) written by `record()`; older
rows without one get a derived key of 「内容指纹 + 相同内容的序号」("content fingerprint +
ordinal among identical content"), excluding file path and inode, so results survive the
day-based archive renaming. The overlay is merged **before** date filtering, totals, and
pagination, so the table and `credit_total` always agree.

---


## Component library (Prism UI)

The **speech-page dropdowns** (voice / model / emotion / format / language / transcription format),
the **log page's "rows per page"**, the **generic-relay form's protocol / auth** selects, the
**RunningHub workflow billing and LIST field** selects and the **media generation form** selects
use the [Prism UI](../README.md) select skin. The model-test dialog's account select
(`#run-test-account`) is deferred until the separate test-modal fix lands, so the two patches do
not collide.

- The bundles are prebuilt ESM (`static/prism-*.js`; React / Base UI are inlined, no build step, no
  CDN) and are loaded by `static/prism_bridge.js` through dynamic `import()`. If the module 404s or
  fails to load, the **native `<select>` stays in place** and the rest of the page is unaffected.
- Enhancement is progressive: the native `<select>` is hidden but stays in the DOM as the single
  source of truth. `el.value` reads/writes, `el.options`, `querySelectorAll('select')` and inline
  `onchange` all keep working; when `el.innerHTML` is rewritten a `MutationObserver` remounts the
  Prism component.
- `static/prism-bridge.css` maps Prism's semantic tokens onto this page's gold/black theme (both
  `data-theme="dark"` and `light`), so components never show up in a stray blue; `static/prism-ui.css`
  is the library's untouched output.
- The vendored assets follow `@llm011/prism-ui@0.3.0` (including the `prism-lazy.js` loader and
  the `prism-light` tokens); `static/prism-*.js` is the published output, never hand-edited.
  `enhanceSelect()` in `prism_bridge.js` stays the single hook; the generic-relay
  `#gr-discover-select` is a `size=5` list box (not a dropdown) and stays native.
- Theme **follows the page's** `data-theme` (not the OS): this page has no "system" option and the
  appearance switch writes `light` or `dark`; the `prism-bridge.css` token mapping makes Prism
  controls (including portaled popups) follow the page under either OS colour scheme — measured:
  OS dark + page light → popup `rgb(255,255,255)`; OS light + page dark → popup follows dark `--card`.

### Switch / Checkbox (`ui_controls.js`)

Native checkboxes and the hand-written switch in the UI settings dialog, models page, quota cards,
reconcile dialog, media forms, check-in page and update toast are now **Prism Switch / Checkbox**,
all via `static/ui_controls.js`: `renderPrismSwitch(host, opts)` and
`renderPrismCheckbox(host, opts)`.

- **Preferred path**: `window.prismUI.mountSwitch` / `mountCheckbox` (exposed by `prism_bridge.js`
  in `feat/prism-27-mounts`; they return `Promise<unmount>`).
- **Fallback**: when the bridge isn't merged yet, the module fails, or `mount*` is absent, it falls
  back to a native shell with the same `prism-ui.css` classes — click / disabled / checked behave
  identically, without a blank screen or lost events.
- Hosts live in `index.html` or the templates (`#ui-theme-host`, `#prov-check-<id>`, …). Do **not**
  read `document.getElementById(id).checked` anymore (Prism Checkbox renders a
  `button[role=checkbox]`, not a native input) — keep state in the `onChange` callback.
- Before `openUiSettings()` rewrites `modal-body.innerHTML` it calls `disposeUiSettingsControls()`
  to unmount the previous React roots.
- Prism's `mountSwitch` / `mountCheckbox` treat `checked` / `disabled` as **controlled props**:
  mounting once and passing new values later has no effect (React forces `input.checked` back
  to the mount-time value, and a second click no longer fires `onCheckedChange` — the root
  cause of the "theme flips but the thumb stays put, second click dead" regression). The
  adapter remounts after every user toggle / `setChecked` / `setDisabled` so the new value is
  passed at mount time — don't mount another component on top of the host from outside.
- The hand-written `.ui-switch` CSS is gone (its checked thumb, translateX(16px) inside a 38×22
  box, clipped on the top/right — reported from an owner screenshot). Thumb colors now use
  `--text` / checked `--prism-accent-contrast` so both themes have contrast.
- **Quota-card 「负载均衡 / 会话轮转」(load balancing / session rotation) toggles
  (`providerLoadBalanceToggle`) are self-mounting**: `benefits_accounts.js` watches
  `document` with a `MutationObserver` for new `[data-lb-switch]` shells (covering panels
  that repaint their own `innerHTML`, such as codebuddy / dumate / traepat),
  `mountProviderToggles(root)` is idempotent, and each panel renderer calls it once after
  repainting. When the Prism bridge is not ready yet the hosts are queued and retried a
  bounded number of times — no silent empty shells. `.lb-toggle` only lays out
  「Prism Switch + label」: no pill background, border, or size override, so the switch looks
  identical across every provider panel, the settings dialog, the models page and the
  check-in page. The `.prism-switch__thumb` color override is a global two-class rule so
  the later-loaded `prism-ui.css` cannot repaint it as a dark dot.


## Media generation (images / videos)

The "🎬 视频生成" and "🖼️ 图片生成" tabs aggregate **every media model in the gateway**;
pick a card to try it directly.

| Source | Protocol | Notes |
|---|---|---|
| MiniMax H3 image/video (pinned first) | `POST /v1/images/generations` (edit `/v1/images/edits`), `POST /v1/video_generations` + `GET`/`DELETE` | Shares `MINIMAX_API_KEY` / `~/.buddy-proxy/minimax_api_key`; cards are greyed out with a hint when unset |
| codex `gpt-image-*`, antigravity `gemini-*-image`, loomy image, runninghub `text-to-image` | `POST /v1/chat/completions` | Image URLs live in `message.images[]` or the content markdown |
| runninghub `text-to-video` / `seedance-2.5` | `POST /v1/chat/completions` (non-streaming, the gateway blocks while polling, up to ~10 min) | Video URLs are extracted from `[生成视频](url)` markdown |
| loomy `seedance-*` | — | Upstream lists it with `type=video`, but the provider only forwards it as plain chat; video generation is **not available upstream**, so the card is disabled |

- **Video polling**: after `POST /v1/video_generations` returns a `task_id`, the page polls
  `GET /v1/video_generations/{task_id}` every 5 seconds and shows 排队中 / 生成中 / 已完成 /
  失败 / 已取消; a finished video plays in a `<video>` element. Buttons: refresh status, stop
  polling, cancel task; leaving the tab stops the timers and coming back resumes.
- **Form fields** follow each model's spec: MiniMax video resolution and duration range vary
  by model (H3 768P/2K, others 480P/768P; Max 5–15 s); with a first-frame image, `ratio` is
  disabled (decided by the asset). MiniMax image accepts either aspect + area level or a custom
  WxH, never both; other channels expose their own supported fields.
- **Results**: images are shown one by one with open-original links, `revised_prompt` and
  per-image errors; Loomy notes a flat 110 credits per image; finished videos play inline.
- A **client / API usage** card at the bottom of each tab generates a copyable cURL snippet
  for the currently selected model.

## Settings

| Feature | Description |
|---|---|
| **Tab display preferences** | The settings dialog has an independent checkbox for each optional tab: 「显示 RunningHub 页签」, 「显示语音页签」, 「显示视频生成页签」 and 「显示图片生成页签」. They do not affect one another and are stored only in the browser (`localStorage`). RunningHub and Speech are **hidden by default**; Video and Image generation are **shown by default**, because they were always visible before these switches existed, so upgrading does not make two tabs disappear. The Speech tab can only be ticked once the MiniMax provider is enabled; the reason is in the `?` at the end of that row. The switches only control which tabs appear in the top bar — they **do not change endpoints, authentication or provider settings**, so `/v1/images/*`, `/v1/video_generations` and the rest keep working with the tab hidden. Hiding the tab you are on falls back to Overview, and opening a hidden tab directly (via the URL or the last tab you were on) also lands on Overview |
| **Provider toggles** | Available both in the model group header and in the settings dialog at the far right of the top bar. On first upgrade only CodeBuddy / Trae / Comate are enabled (an existing `disabled_providers` keeps its previous selection). Turning one off makes calls return 403 (`provider_disabled`), skips startup auth and quota / check-in queries, removes its models from `/v1/models`, hides its quota card and alerts, and greys out its rows on the model order page — **account and model configuration are kept intact**, so switching it back restores everything. `codebuddy` is the default fallback provider and **cannot be disabled**. The RunningHub tab has a separate, purely local display preference in the same dialog (hidden by default) that does not affect its API. Switching providers from any tab refreshes both the model and quota snapshots, so the model order page never keeps a stale 「通道已停用」(Provider disabled) badge |
| **Enabling unregistered providers** | The provider grid lists **every** known provider, marking the ones that are not registered this run as 「未启用」(not enabled) — previously they were invisible on the settings page, so users had no way to learn the provider existed, let alone how to turn it on. Those with their own `--flag` can simply be ticked: it is written to `enabled_providers` in settings.json and merged into `args` at startup (it only registers after `buddy restart`, and ticking also drops the same id from `disabled_providers` so the restart does not end up "registered but still disabled"). Those without their own switch (`codebuddy` / `runninghub` / `traepat` / `traeintl` / `qoderintl` / `codebuddyintl`) are greyed out, and the line next to them is the real way to enable them — routing errors quote the same hint |
| **Fallback provider** | Which provider handles a request that matched no model at all; stored in the same settings file |
| **Settings health banner** | `load_settings()` **by design** swallows a corrupt settings file (one wrong comma should not take the gateway down), at the cost that every settings-backed feature **silently disappears at once** with no clue why. The UI probes the file on load, and if it exists but fails to parse it shows a red banner at the top quoting the original JSON error |
| **New version notice** | A card in the bottom-right corner lists a few highlights, with 「知道了」(Got it) / 「不再提示」(Don't show again). **Detection runs on the server; the browser never touches GitHub**: a local background thread runs `git fetch origin main` every 5 minutes (measured 3–5s incrementally) and the page only asks the local `/ui/api/release`. The repo is public, but GitHub is slow and unreliable from mainland China — having the browser poll the GitHub API would hang, require CORS handling, and need a token for private forks, so the whole detection chain stays local. A failed `fetch` (offline / firewall / expired credentials) only means "nothing detected this round" and **never reports a phantom update**. 「不再提示」 is stored in localStorage **per version**, so muting 2.0.5 still shows 2.0.6 (a boolean would mute forever), and it also stops the polling |

### Generic downstream relays (config-driven)

「通用下游渠道」(Generic downstream relays) in the settings dialog (⚙️ top right) lets you
plug in any OpenAI Chat Completions or Anthropic Messages compatible service. Click
「添加渠道」(Add relay) and fill in the relay ID, base URL, protocol, auth method, API key,
and model catalog; on save it is atomically written to the local config and **hot-registered**,
with no gateway restart.

- Config file: `~/.buddy-proxy/generic_relays.json` (no secrets, mode 0600)
- Key file: `~/.buddy-proxy/generic_relays/<relay ID>.key` (mode 0600); you can also use
  `api_key_env` to reference an environment variable
- Models can configure an external ID and an `upstream_id`: clients only ever see the neutral
  alias, while the real downstream model name stays in the local config
- The form can call the upstream `/models` to pull candidates and add them with one click;
  the capability checkboxes only declare image / tool / reasoning support — they are **not**
  reasoning tiers
- A relay ID can be renamed while editing, which migrates the key file, the default model, the
  disable toggle, and the old prefixed references in model order along with it
- Addressing: `<relay ID>/<external model ID>`, e.g. `custom-relay/chat-model`
- Forwarding stays a thin passthrough: the OpenAI protocol posts to `/v1/chat/completions`, the
  Anthropic protocol posts to `/v1/messages`; streaming, error statuses, and response bodies
  are passed through verbatim
- The code **hardcodes no concrete address, model, or credential**; the admin API still only
  accepts local access

#### Quota panel (optional, hand-edited JSON)

Add a `quota` declaration to a relay's config and that relay shows up on the quota panel. The
endpoint path and field names all come from the config; the code only provides the mechanism:

```json
"quota": {
  "path": "/coding_plan/remains",
  "items_path": "model_remains",
  "ok_path": "base_resp.status_code",
  "ok_value": 0,
  "error_path": "base_resp.status_msg",
  "windows": [
    {"label": "5 小时窗口", "remaining_percent": "current_interval_remaining_percent", "reset": "end_time"},
    {"label": "周窗口", "remaining_percent": "current_weekly_remaining_percent", "reset": "weekly_end_time"}
  ]
}
```

- `path` is relative to `base_url` (GET); `items_path` points at the array of windows, and when
  omitted the whole response is treated as a single row
- `ok_path` / `ok_value` / `error_path`: these gateways habitually return HTTP 200 with
  `status_code != 0`, and looking only at HTTP would render "invalid key" as "quota is 0", so
  the business error code wins
- Every window needs a `label` plus one of `remaining_percent` / `remaining` / `used`+`total`
- `remaining_percent` is the **remaining** share and is flipped into the **used** share shown on
  the quota panel; `reset` is the window reset time (milliseconds or seconds both accepted),
  mapped to `reset_ts`. `expire_ts` is **never** filled — a periodic reset is not an entitlement
  expiring, and filling it would make the banner misreport "expiring soon"
- When the upstream only gives percentages, `used` / `total` stay empty and the UI renders a
  percentage bar only
- The order of `windows` is semantics: the quota panel takes the first entry as the title row,
  so put the tier most likely to run out first
- When `items_path` resolves to multiple rows, each row × each window becomes one entry, titled
  with the `row_label` field (falls back to "第 N 行"); do **not** write the row identifier as
  `#N` — that shape is the "account index" convention, and using it makes a single relay look
  like a multi-account provider with a bogus load-balance toggle
- A **malformed declaration never takes the whole relay down**: it degrades to "this relay is not
  shown on the quota panel", the settings dialog badges that relay 「额度声明有误」 (hover for the
  reason), and forwarding, the key, and the model catalog are all unaffected; the original
  declaration stays in the JSON verbatim, and saving the relay from the UI will not delete it
- Outbound goes through `core_net`, so an entry for the relay ID in `provider_proxy` gives it a
  proxy (direct by default, environment proxies are not used)
- The form does not expose this config; saving a relay from the UI will not wipe it

### Automated releases

On every merge into `main`, CI bumps the patch component of `pyproject.toml`, syncs `uv.lock`,
commits it back, tags `v<version>`, and generates Release Notes from the commit titles. To ship
a major / minor, edit `version` in `pyproject.toml` directly (or run `uv version --bump minor`
locally) and merge — CI keeps incrementing the patch on top of the value you set. If a tag of
the same name already exists the step is skipped, so a version is never released twice.
