# Ostium — Product & Engineering Plan (Rust rewrite)

> Status: **Approved — implementation starts at M1** · Date: 2026-12-29
> Scope: complete plan for rebuilding Ostium as a commercial, multi-tenant LLM gateway in Rust.
> All decisions in [§14](#14-decisions--signed-off-2026-12-29) are confirmed with the recommended options.


> **Implementation status update (2026-12-31):** The control plane (`ostium-web`, `:3001`) is now implemented as a Python **FastAPI + Jinja2 + vanilla JS** webapp under `webapp/` (instead of a Rust crate) while the data-plane gateway (`ostium-gateway`, `:3000`) remains Rust. The Rust gateway now also implements Anthropic `/v1/messages` + `/v1/messages/count_tokens` compatibility, per-key RPM/TPM/max-concurrency limits, provider health checks, config export/import, and a full-featured admin console. See [`ARCHITECTURE.md`](ARCHITECTURE.md), [`ADMIN_GUIDE.md`](ADMIN_GUIDE.md), [`API_REFERENCE.md`](API_REFERENCE.md), [`OPERATIONS.md`](OPERATIONS.md), [`TESTING.md`](TESTING.md), [`WEBAPP_TRANSITION.md`](WEBAPP_TRANSITION.md), and [`SETUP.md`](SETUP.md) for current implementation/docs; this file remains the product/milestone specification.

---

## 1. What we are building

Ostium is a **paid LLM API resale gateway**:

- **Users** create an account, add balance, browse the model catalog with **your prices**, create API keys, and call models through an **OpenAI-compatible** and **Anthropic-compatible** API at `https://api.<domain>/v1`.
- **You (admin)** connect upstream providers, attach one or more providers to each public model, and set your selling price per model. Users pay you; you pay your upstream costs.
- Ostium is **proxy + metering + billing + accounts**. It is not a model provider, and it is not a cache/reseller of cached responses.

### Goals

- Drop-in for OpenAI SDKs, Anthropic SDKs, Claude Code and OpenCode-style clients.
- Correct money: every token is counted and priced at the rates in effect when the request started; balances never silently drift.
- Simple to operate at MVP scale on **one host with SQLite**, with a clear path to Postgres and multiple gateway nodes.
- Safe by default: no prompt/content logging unless explicitly enabled, API keys hashed at rest, admin surface locked down.

### Non-goals (for the first Rust release)

- Training, fine-tuning, batch APIs, file uploads, audio/video, image generation endpoints.
- Gateway-side response caching (removed — see §7.4), semantic caching.
- Semantic routing, complex billing tiers, org/team accounts, invoicing/tax automation, OAuth providers.
- Multi-region / multi-node active-active at launch.

---

## 2. Architecture

### 2.1 Two deployables, one system

```
                              ┌────────────────────────────────────────────┐
 Browser ──▶ <domain> / app.<domain> ──▶  WEB / CONTROL PLANE (Rust, Axum)  │
            landing, signup, login,       users, sessions, API keys          │
            user dashboard, admin,        providers, models, prices          │
            top-ups, usage, invoices      wallets, ledger, audit log         │
                              └──────────────────┬─────────────────────────┘
                                                 │  reads/writes
                                                 ▼
                                       SQLite (WAL) — source of truth
                                                 ▲
                                                 │  cache + holds + settle
 SDKs / curl ──▶ api.<domain>/v1/* ───▶ API GATEWAY / DATA PLANE (Rust, Axum)
 (OpenAI + Anthropic formats)            key auth → model routing → proxy
                                         streaming pass-through → metering
```

- **`api.<domain>/v1/*` — gateway (data plane):** no HTML, no sessions, no admin UI. Auth by API key → resolve model/price/targets → hold balance → proxy upstream (weights + failover) → parse usage → settle → emit usage event. Stateless except in-memory caches → can be replicated later.
- **`<domain>` + `app.<domain>` — web app (control plane):** marketing landing page, signup/login, user dashboard (keys, usage, balance, top-up), admin console (providers, catalog, prices, users, ledger, revenue/margin, settings). Low QPS, session-based.
- **Both share one SQLite file** and live on the same host for v1. They are separate processes/binaries so a web deploy never drops API streams, and the API can be scaled/deployed independently later.

### 2.2 Why a separate gateway process

| | Web / control plane | API gateway |
|---|---|---|
| Traffic | low QPS, HTML/JSON, sessions | bursty, many long-lived SSE streams |
| Scales by | one/two instances | replicas behind a load balancer / regions |
| Secrets/surface | passwords, sessions, admin, payments | API keys, wallet operations |
| Deploys | restart anytime | restart kills live streams → drain gracefully |
| Dependencies | email, templates, admin UI | DB, HTTP client, streaming |

### 2.3 Data stores

- **SQLite** as the single source of truth for v1:
  - WAL mode, `busy_timeout=5000`, `foreign_keys=ON`, `synchronous=FULL` for wallet writes (usage/log writes may be batched).
  - Single-writer discipline: all writes go through one **writer actor** in the gateway (and the web app uses the same write-serialization pattern / short `BEGIN IMMEDIATE` transactions). Reads use WAL reader connections + in-memory caches.
  - Money stored as **nano-USD integers** (`1 USD = 1_000_000_000`).
  - Backups: **Litestream** continuous replication to object storage + periodic `VACUUM INTO` snapshots before migrations; restore drill required before launch.
- **In-memory caches** in the gateway (rebuilt from DB):
  - API key hash → `{key_id, user_id, status, limits}` (TTL ~30 s or invalidated by `catalog_version`/key version bump).
  - Catalog snapshot: models, public prices, targets, provider cost, provider config → immutable struct loaded per request, swapped atomically on version change.
  - Live config version in `settings` (`catalog_version`), polled every few seconds; admin changes bump it.
- **Postgres** is the migration target when: a second gateway node is added, HA/zero-downtime is needed for billing, write contention grows, or analytics need more power. Keep SQL portable and all DB access behind a repository layer. Redis/Valkey can then hold hot holds/rate limits.
- **No Redis in v1.** No message queue in v1: `usage_events` and ledger rows are written synchronously (short transactions); dashboard aggregates read from SQLite (add summary tables/triggers when needed).

### 2.4 Rust workspace layout

```
ostium/                       # Cargo workspace (replaces the C prototype on main)
  Cargo.toml
  crates/
    core/                     # domain types, money (nano-USD), pricing, usage parsing,
                              # OpenAI↔Anthropic translation, provider traits
    store/                    # SQLite pool, migrations, repositories, writer actor, ledger
    gateway/                  # binary: api.<domain> — Axum server, auth, holds, streaming proxy
    crates/gateway/           # binary: api.<domain> — Rust Axum data plane (OpenAI + Anthropic Messages)
    webapp/                   # Python FastAPI + Jinja2 control plane: <domain>/app.<domain> (auth, dashboard, docs, admin)
    worker/                   # optional later: price sync, hold expiry, aggregates, emails, payment watcher
  templates/                  # Askama templates + static assets for the brutalist UI
  migrations/                 # SQLx migrations (SQLite first, Postgres-compatible SQL)
  deploy/                     # Dockerfile/compose, Caddyfile, systemd units, litestream.yml
  docs/
```

Recommended crates: `axum`, `tokio`, `tower-http`, `sqlx` (SQLite, later Postgres), `reqwest` / `hyper` (upstream HTTP with connection pooling), `serde`/`serde_json`, `argon2`, `rand`, `sha2`, `askama`, `tracing`, `uuid`/`ulid`, `rustls` (via reqwest). Frontend: server-rendered Askama templates + **HTMX** + small vanilla JS for charts; no separate SPA build pipeline at MVP. Style stays brutalist (current dashboard look can be ported).

### 2.5 Process model & concurrency

- Async Tokio runtime; Axum for HTTP/1.1 + HTTP/2.
- Streaming: proxy upstream SSE chunk-by-chunk with backpressure; no request/response buffering beyond small chunks.
- Upstream HTTP client **pools connections** (keep-alive/TLS reuse) per provider.
- Web app: sessions via `HttpOnly`, `Secure`, `SameSite=Lax` cookies; CSRF tokens for state-changing form posts.
- Graceful shutdown: gateway stops accepting new connections, lets active streams finish (bounded drain timeout, e.g. 60–120 s), flushes writer queue.

---

## 3. Public API surface (data plane)

Base: `https://api.<domain>/v1`

| Endpoint | Notes |
|---|---|
| `POST /v1/chat/completions` | OpenAI chat; streaming SSE; tools, vision, json mode passed through |
| `POST /v1/messages` | Anthropic Messages; JSON + Anthropic SSE events; tools, images; streaming tool use |
| `POST /v1/messages/count_tokens` | Free estimate; no balance hold |
| `POST /v1/embeddings`, `/v1/responses`, other `POST /v1/*` | Optional pass-through once catalog supports non-chat models |
| `GET /v1/models` | **Public catalog** (no API key required by default; rate-limited): OpenAI-style list + RedPill-style rich metadata and **your prices** (see §3.1) |
| `GET /v1/models/<slug>` | Single model object with the same shape (OpenAI `models.retrieve`-compatible) |
| `GET /health` | Liveness |
| `GET /v1/usage` (optional) | Account usage summary with API key auth (later) |

- **Auth:** `Authorization: Bearer sk-...` (all endpoints); `x-api-key: sk-...` additionally on `/v1/messages*`. Keys are per-user, hashed at rest, shown once.
- **Error shape:** OpenAI clients get `{"error":{"message","type","code"}}`; `/v1/messages` gets Anthropic `{"type":"error","error":{"type","message"}}`.
  - `401` invalid/revoked key, `402` insufficient balance, `403` key/user disabled or model not allowed, `404` unknown model, `429` rate limit, `503` no healthy provider, `400` invalid request.
- **Response headers:** `X-Ostium-Request-Id`, `X-Ostium-Model`, `X-Ostium-Latency-Ms`; do **not** expose upstream provider identity to users (`X-Gateway-Provider` removed from public responses).
- Streaming is never cached; failover is only allowed **before** the first byte is sent to the client.
- Request limits: max body size (e.g. 8 MB), max `max_tokens`, per-key concurrency cap, upstream timeouts.

### 3.1 `GET /v1/models` response — prices included (RedPill-style)

Shaped like the `/v1/models` response of marketplaces such as RedPill (`pricing.prompt` / `pricing.completion` / `pricing.input_cache_read` as USD-per-token decimal strings) so model-explorer UIs and scripts can list your catalog with prices. Ostium adds human-readable `pricing_per_million` and **never reveals upstream providers**.

```json
{
  "object": "list",
  "data": [
    {
      "id": "deepseek-v4.1-flash-1214",
      "object": "model",
      "created": 1765400000,
      "owned_by": "ostium",
      "name": "DeepSeek V4.1 Flash 1214",
      "description": "Fast general-purpose coding and chat model.",
      "context_length": 1048576,
      "max_output_length": 1048576,
      "input_modalities": ["text", "image"],
      "output_modalities": ["text"],
      "pricing": {
        "prompt": "0.0000001",
        "completion": "0.0000004",
        "input_cache_read": "0.000000002",
        "input_cache_write": "0.000000125"
      },
      "pricing_per_million": {
        "prompt": "0.10",
        "completion": "0.40",
        "input_cache_read": "0.002",
        "input_cache_write": "0.125"
      },
      "currency": "USD",
      "billing_unit": "per_token",
      "supported_parameters": ["temperature", "top_p", "max_tokens", "stop", "tools"],
      "supported_endpoints": ["/v1/chat/completions", "/v1/messages"],
      "supported_features": ["tools", "vision", "reasoning", "streaming"],
      "deprecation_date": null,
      "metadata": {}
    }
  ]
}
```

Rules:

- **Field mapping:** `id` = public model slug; `object:"model"`; `created` = model creation unix time; `owned_by:"ostium"`; `name`; `description`; `context_length`; `max_output_length`; `input_modalities` (default `["text"]`); `output_modalities` = `["text"]`; `supported_parameters`; `supported_endpoints` (default `["/v1/chat/completions","/v1/messages"]`); `supported_features` (`tools`, `vision`, `reasoning`, `streaming`); `deprecation_date` (ISO-8601 date or `null`); `metadata` (reserved object).
- **`pricing`** — current `model_prices` snapshot at request time, **your selling prices only**, USD per token as trimmed decimal strings: `prompt` = uncached input, `completion` = output, `input_cache_read` = cached input, `input_cache_write` = cache write (included only when non-zero/configured).
- **`pricing_per_million`** — the same four rates in USD per 1,000,000 tokens (human-readable, trimmed to at most 6 decimals).
- **Formatting:** per-token = nano-per-token ÷ 1e9 with trailing zeros trimmed (`140` → `"0.00000014"`, `2` → `"0.000000002"`, `7500` → `"0.0000075"`); per-million = nano-per-token ÷ 1000 trimmed (`140` → `"0.14"`, `2` → `"0.002"`, `7500` → `"7.5"`).
- **Hidden:** upstream provider IDs/names, upstream model IDs, provider cost rates and margins. Only public catalog data leaves the gateway.
- **Filtering/order:** only enabled, non-removed models, ordered by `sort_order` then `id`; `deprecation_date` models stay visible until their removal date.
- **Public by default:** `/v1/models` and `/v1/models/<slug>` work without an API key (like RedPill), rate-limited per IP; setting `public_models_endpoint=false` makes them require a key. They are never billed and never place balance holds.
- **Caching:** `ETag` derived from `catalog_version` (and price version) + `If-None-Match` → `304`; `Cache-Control: public, max-age=60`.
- **Single source:** `models.capabilities` JSON holds the list fields above; admin edits them with checkboxes/tag inputs. Website Models page, Playground model picker, `/docs` and `/v1/models` all render from the same snapshot.

---

## 4. Web application surface (control plane)

### 4.1 Public / user pages (`<domain>`)

- Landing: what it is, model list + prices, docs link, sign in / sign up.
- `/docs` (or docs subdomain): quickstart with OpenAI Python/JS SDK, Anthropic SDK, Claude Code env vars, OpenCode config, curl examples, streaming notes, error codes, rate limits, cached-token explanation. **This page drives adoption — ship with M2.**
- Signup (email + password) → verification email → login.
- Forgot password / reset via email token.
- **Blog:** `/blog` (latest posts, featured post, tag filters, pagination), `/blog/<slug>` (post page with reading time, author, date, tags, share links, prev/next), `/blog/tag/<tag>`, `/blog/rss.xml` (Atom/RSS for latest posts) and `/sitemap.xml` (includes published posts); landing page shows the latest 3 posts and a "Blog" nav link. No comments in MVP (no spam/moderation surface); optional aggregate view counter (server-side, no cookies/trackers).
- **Legal & content pages** (Markdown, editable from the admin panel, sanitized rendering): `/privacy`, `/terms`, `/aup`, `/refund`, `/about`, plus landing copy and docs updates.
  - `/privacy` is plain-language and must match what the code actually does: **we do not store your prompts, messages, or completions** — requests are proxied to upstream providers and only account/billing metadata is kept (email, hashed credentials, API-key prefix, token counts/costs, timestamps, IP for security); no selling data, no ad/tracking cookies, no training on your data; **no KYC or identity verification is required** to use the API (only an email address for the account, verification and receipts); raw usage metadata retained 90 days, financial records longer; self-service data export and account deletion. Wording is drafted at M3 against the implemented behavior and reviewed before publishing — it never claims "zero data collected", because account and billing metadata is unavoidable.

### 4.2 User dashboard (`app.<domain>`) — post-login home

**Landing / Overview ("how much have I used?")** — shown immediately after login:

- **Cards:** available balance, reserved (active holds), spend today / this month / all time, requests, total tokens, active API keys.
- **Token breakdown** for selectable range (24h / 7d / 30d / 90d / all time, matching the user's local timezone display):
  - total tokens; **input (uncached)**; **cached input** (with cache-hit % and money **saved by cache** vs the uncached input price); **cache write**; **output** (with reasoning-token sub-count); estimated-usage count; average latency.
- **Graphs** (vanilla JS/SVG charts — no external libraries; queries against `usage_events` / `usage_daily`, hourly buckets for 24h/7d and daily buckets for 30d/90d/all):
  - usage over time — stacked bars for input / cached / output tokens (toggle metric: tokens, requests, spend, cache savings);
  - spend by model (bar) and tokens by model (stacked);
  - usage by API key and by source (API vs Playground);
  - recent requests table (time, model, source/key, input/cached/output tokens, cost, latency, status, estimated badge).
- **API keys:** create (name, optional expiry, RPM limit, spend limit, model allowlist) → secret shown once; enable/disable, revoke, last used, per-key spend/usage (masked key; link to usage filtered by key).
- **Models:** catalog with your prices (input / output / cached input / cache write per 1M), capabilities, context limits, copyable model slug, "Try in Playground" button.
- **Playground:** multi-turn chat UI billed to the wallet (see §7.7) — model picker with prices/context, system prompt, messages, temperature, max_tokens, streaming toggle; header always shows live **available / reserved balance** which updates after every reply; shows the estimated maximum cost/hold before sending and the actual input / cached / output tokens + cost after each reply; every reply is a real wallet deduction. **Previous records:** all previous Playground requests appear in the Usage log and Billing ledger (server-side metadata: model, tokens, cost, time, status; filter source = Playground); the chat transcripts themselves are kept only in the browser (`localStorage`, per device, "Clear history" button) — not on the server.
- **Usage:** full filterable log (date range, model, API key, source, status) with per-request rows (time, model, key/source, input / cached input / cache write / output / reasoning tokens, cost, latency/TTFT, status, estimated marker), totals, CSV export and the same graphs filtered to the selection.
- **Billing:** balance, ledger history (top-ups, charges, adjustments, promos), top-up instructions (voucher / stablecoin later), receipts/invoices later, low-balance banner + configurable email alert.
- **Docs** link and **Account** (change password/email, active sessions, delete account with balance/top-up handling, **"Export my data"** = profile + usage metadata + ledger + key metadata as JSON/CSV, scoped to the user's own account).

### 4.3 Admin console (`app.<domain>/admin`) — full control surface

The admin panel is the control room for the entire business: every entity, price, balance, setting, role and record can be viewed and managed from one place. Every mutation is authorized by role, executed transactionally, and appended to `admin_audit_log` with actor, IP, time and a JSON diff.

#### Roles & permissions

Three roles on `users.role`:

| Capability | `user` | `maintainer` | `admin` |
|---|---|---|---|
| Own dashboard, keys, usage | ✅ | ✅ | ✅ |
| View users, usage, ledger, holds, top-ups | — | ✅ | ✅ |
| Edit user status, credits, notes, revoke sessions/keys | — | ✅ | ✅ |
| Providers, credentials, provider models & cost sync | — | ✅ | ✅ |
| Catalog: models, prices, targets/weights, affinity clearing | — | ✅ | ✅ |
| Vouchers, manual top-ups, stablecoin review | — | ✅ | ✅ |
| Usage explorer + CSV exports | — | ✅ | ✅ |
| System settings (signup, trial, limits, maintenance, SMTP, content logging) | — | view only | ✅ |
| Promote/demote staff (`maintainer` ↔ `admin` ↔ `user`) | — | — | ✅ |
| Admin audit log | own actions only | read-only | ✅ full + export |
| Role management + global system configuration | — | — | ✅ |
| Bulk email broadcasts (compose, audience, queue, delivery stats) | — | — | ✅ |
| Website theme / appearance & legal/content pages | — | — | ✅ |
| Blog posts (write, edit, publish, schedule, RSS/sitemap) | — | — | ✅ |
| Data export jobs (any dataset, date/user filters) | — | ✅ | ✅ |
| Config / user / full-backup import & restore (admin-only) | — | — | ✅ |

- The first `admin` is seeded via CLI/env at setup; admins promote existing registered users (by email or id) to `maintainer` or `admin` and demote them back. **Guard:** the last active `admin` can never be demoted, deleted or suspended; role changes revoke the target's sessions and are audited.
- No impersonation ("login as user"): staff inspect data and act through explicit, audited operations instead.
- `maintainer` is the day-to-day operator (support, catalog, pricing, providers, credits); `admin` owns staff roles and global system configuration. Exact boundary is open decision #15.

#### Capability inventory (everything in the panel)

- **Dashboard / business overview:** revenue, provider cost, margin (overall, per model, per provider), margin warnings (`sell < cost`), request/token totals, input/output/cached/cache-write token split, error rate, latency, active users, wallet liabilities (available/reserved), cache-hit ratio per model/provider, affinity hit/fallback rate, upstream health/cooldown, system info (version, uptime, DB/WAL size, backup status, disk free).
- **Users:** list/search/filter/sort; user detail (email, role, status, created, last login, balance available/reserved, lifetime top-up/spend, ledger, holds, keys, sessions, usage); edit email (marked unverified until re-verified); change status (`active` / `suspended` / `deleted` soft); **edit credits** — add, subtract, grant promo, refund, or "set balance to X" (implemented as an append-only ledger `adjustment` for the difference, reason required, audited; never a silent balance overwrite); release/cancel an active hold; suspend/revoke individual keys or all sessions; internal notes; export user data (CSV/JSON metadata); soft-delete rules (refuse if balance ≠ 0 or active holds unless balance is written off via adjustment).
- **Roles & staff:** list staff; search a user → promote to `maintainer` or `admin`; demote; revoke staff sessions; last-admin guard; full history of role changes in the audit log. (Invite-by-email for staff can come later; MVP promotes existing accounts.)
- **Providers:** create/edit/delete (delete only when unused) / enable/disable; name, slug, base URL, API key (set/replace/clear; encrypted at rest, shown masked only, never retrievable), kind, timeout, `stream_usage` flag, extra headers; connection test; view request/error/latency stats and cooldown state; reset cooldown.
- **Provider models & cost:** list/sync upstream models from `GET {base_url}/models` (auto-import names, limits, pricing when reported); edit cost per token (input / output / cached input / cache write), source `synced` vs `manual`, effective date, last sync time; enable/disable individual upstream models; capabilities/limits; "sync now"; bulk cost update.
- **Catalog (public models):** create/edit/soft-delete; slug, display name, description, context/output limits, capabilities (tools/vision/reasoning), enabled, sort order; **prices** (input / output / cached input / cache write, USD per 1M tokens, with full price history + effective date; bulk markup/reprice; **automatic provider price check + percentage markup** toggle per model with markup `%` and cost-basis strategy `max` or `weighted` — see §6.8); **provider per model:** add/remove targets `(provider_model, weight 0–100, priority, enabled)`, effective-share preview, test-route preview; per-model affinity override/TTL and "clear affinity bindings"; mark deprecated/hidden.
- **Routing & affinity:** target weights/priorities; affinity enabled + TTL settings; live affinity statistics (bindings count by model/provider, hit/fallback/overflow/expired rates); search/clear bindings by model, provider or user; reset provider cooldowns.
- **Money & top-ups:** global ledger explorer (filter by user, kind, date, admin); holds explorer (active/expired/settled/released, release hold); top-ups list with status; manual top-up credit for a user; pending credit queue (vouchers, stablecoin later) with approve/reject/credit; **vouchers:** create (single/batch), amount, max redemptions, expiry, enable/disable, delete unused, redemption log; refunds/promo grants; all money ops require reason + audit.
- **API keys:** global key list/search by prefix, user, status, last used; metadata only (never the secret — hashed); edit limits (enabled, expiry, RPM/TPM/concurrency, spend cap, allowed models); revoke/disable; force logout sessions.
- **Usage explorer:** all requests across users (metadata only); filters: user, key, model, provider, status, stream, estimated, affinity status, date range; row detail with token breakdown, rate snapshot, cost, charge, margin, latency/TTFT, request id, error code; CSV export; error summary view.
- **Rate limits & abuse controls:** global defaults (RPM/TPM/concurrency), per-key overrides, login/signup/reset throttle settings, trial-credit rules, IP allow/deny lists (if enabled), flagged accounts, maintenance-mode toggle.
- **System settings (admin):** signup open/closed, trial credit amount, minimum top-up, default/max `max_tokens`, upstream timeout defaults, body/header limits, affinity settings, **automatic provider price sync & default percentage markup** (`auto_price_sync_enabled`, `auto_price_sync_interval_sec`, `default_markup_bps`), currency display, maintenance mode, announcement/banner text shown in the user dashboard, SMTP settings + send test email, `content_logging_enabled` (default off, explicit warning modal), feature flags, session idle lifetime.
- **Admin audit log:** append-only; every staff mutation and money action with actor, action, target, IP, timestamp, JSON diff; filter/search by actor/action/target/date; CSV export.
- **Bulk email broadcasts (admin-only):** compose (subject + Markdown/HTML-sandboxed body), preview, test-send to self, choose audience (all verified users, paying users, inactive, users of a model, or pasted/selected user IDs; never unverified or suppressed addresses), schedule or send now; campaigns queue and are sent in rate-limited batches by a background worker through the configured SMTP/Resend provider; automatic unsubscribe link + `email_suppressions` list (unsubscribed/bounced/complained addresses are skipped forever); per-campaign delivery stats (queued/sent/failed/bounced) and per-recipient log; cancel queued campaign; all admin-only, 2FA-protected, audited. Transactional emails (verification, reset, low balance, receipts) remain separate system messages. Also banner/announcement text on the landing/user dashboard.
- **Appearance / website theme (admin):** global theme settings for the public site, docs and user app: curated presets (default **Brutalist Yellow**, plus e.g. Terminal Green, Cobalt, Mono, Signal Red) and a custom palette (page background, surface, ink/text, muted, accent); live preview; saved as `settings.site_theme` and injected as CSS variables, with a theme version bump; reset to default. Only validated hex colors are accepted (regex + normalization) — no arbitrary CSS/JS/HTML fields, so no CSS injection/XSS. Admin console keeps its own readable styling (optionally follows the same palette).
- **Blog (admin panel → Blog):** list/filter posts by status (draft / scheduled / published / archived), tag, author, date; Markdown editor with live preview, title, auto-slug + uniqueness check, excerpt, optional cover image URL (https only; uploads later), tags, SEO title/description, featured toggle, reading time auto-calculated; publish now, schedule for a future date/time (hidden from public until then, auto-published by the worker or lazily on read), unpublish/archive/delete; autosave draft; revision history optional (audit log records publish/unpublish/delete); view post on site, copy canonical URL; aggregate view count (no cookies). RSS feed (`/blog/rss.xml`) and `sitemap.xml` regenerate automatically from published posts. Markdown is rendered through the same sanitizer as content pages (no raw HTML/script/iframe).
- **Content pages / legal editor (admin):** edit `/privacy`, `/terms`, `/aup`, `/refund`, `/about`, landing copy and docs snippets as Markdown with sanitized HTML rendering (no raw script/iframe/style), revision history (`content_pages` + audit), draft/publish toggle.
- **Data export (admin):** dataset picker — users, wallets/balances, ledger, holds, usage_events, usage_daily, top-ups, vouchers + redemptions, API keys metadata, providers/provider models (config + cost, **never API keys**), models/prices/targets, audit log, email campaigns/deliveries, user notes; filters by date range/user/model/status; format CSV (multi-dataset ZIP/JSON optional); small exports stream synchronously, large ones run as background jobs (`export_jobs`) with a download link that expires (e.g. 24 h), row count and byte size; every export requires reason + is audited; secrets, hashes of API keys? (key hashes not exported; only prefix/last4/metadata), encrypted provider keys and password hashes are never included.
- **Import / Export center — "everything" (admin-only for imports):** a single place to export, import and restore the entire business or any slice of it, built from versioned bundles (`format: "ostium.config.v1"`, `schema_version`, `bundle_id`, `created_at`).
  - **Config bundle (JSON, default):** providers (slug/name/base URL/kind/timeout/flags/headers — **API keys excluded by default**), provider_models + cost rates, models, model_prices history (effective dates preserved), model_targets (weights/priorities), non-secret settings, site theme, content pages, blog posts, docs snippets. Exported from admin → download; imported by upload or paste.
  - **Secrets option:** optional passphrase-encrypted secrets pack (Argon2id-derived key + AES-256-GCM/XChaCha20-Poly1305; contains provider API keys only) for full environment migration. Wrong passphrase fails cleanly; passphrase is never stored/recoverable; unencrypted bundles never contain secrets.
  - **Full backup bundle (JSON/ZIP, background job):** all tables — users, wallets, ledger, holds, usage_events, usage_daily, top-ups, vouchers + redemptions, API-key hashes + metadata, providers/provider_models/models/prices/targets, affinity bindings optional, audit log, content, blog, campaigns/deliveries, settings — for migration/testing between instances. Large exports run as `export_jobs` with expiring download links. (For disaster recovery the SQLite file + Litestream remains the primary mechanism; this bundle is for portability/inspection and selective restore.)
  - **Per-user bundles ("every user"):** export one user or all users as a ZIP of bundles (profile, status, role, wallet available/reserved, full ledger, holds, API keys **hashes + metadata** so keys keep working on the same/different instance, usage, top-ups, notes). Admin-only import; **users cannot import credits** (self-service is export-only to prevent balance forgery).
  - **Import modes & safety:** `dry_run` shows a diff/preview (create / update / skip counts + warnings) before anything is applied; `merge` upserts config by natural keys (provider slug, upstream_model_id, model slug, price effective_from) and never deletes existing rows absent from the bundle; `replace_config` swaps only catalog/settings/content (keeps users/finances unless full restore); `restore_full` is allowed only with explicit confirmation, automatic maintenance mode, and a pre-import snapshot (`VACUUM INTO` + timestamp) that can be rolled back. Everything runs in one transaction where feasible; validation rejects malformed/unknown-version/over-limit bundles (size/zip-bomb/JSON-depth limits). Per-user import matches by email (or explicit new email), applies balance differences as an idempotent audited ledger adjustment keyed by `bundle_id + entry id`, never silently overwrites a non-empty wallet, and is safe to re-run. Every export/import is recorded in `admin_audit_log` and `import_jobs`; import is admin-only + 2FA + reason required.
- **Not in the panel (by design):** viewing user prompts/responses (content logging stays off), recovering API secrets, raw SQL/DB console, host-level shell/backups (those stay in systemd/Litestream).

### 4.4 Staff security

- Role check (`user` / `maintainer` / `admin`) enforced server-side on every route, with permission tests per role.
- Staff accounts (`admin` + `maintainer`) get TOTP 2FA, session revocation and stricter session lifetimes; recommend the admin console on a separate hostname or behind Cloudflare Access/IP allowlist in addition to login.
- Last active admin guard; role changes require confirmation + reason and invalidate the target's sessions; no self-demotion while last admin.
- Every staff mutation writes `admin_audit_log` in the same transaction as the change (or immediately, fail-closed).
- No admin signup; the first admin is seeded by CLI/env, further admins are promoted by an existing admin.

---

## 5. Data model (SQLite)

All timestamps: unix seconds (UTC, integers). All money: **nano-USD integers** (`i64` in DB, `i128` in calculations). IDs: integer primary keys internally; public-facing opaque IDs (`uuid`/`ulid` with prefixes) where exposed (requests, ledger, holds).

```sql
-- ── Identity ────────────────────────────────────────────────────────────────
users(
  id INTEGER PRIMARY KEY,
  email TEXT NOT NULL UNIQUE COLLATE NOCASE,
  password_hash TEXT,                     -- Argon2id; NULL only for future OAuth-only users
  role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('user','maintainer','admin')),
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','suspended','deleted')),
  email_verified_at INTEGER,
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
)

email_tokens(
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
  kind TEXT NOT NULL CHECK (kind IN ('verify','reset')),
  token_hash TEXT NOT NULL UNIQUE, expires_at INTEGER NOT NULL, used_at INTEGER,
  created_at INTEGER NOT NULL
)

sessions(
  token_hash TEXT PRIMARY KEY,            -- SHA-256 of random session cookie value
  user_id INTEGER NOT NULL REFERENCES users(id),
  csrf_token_hash TEXT NOT NULL,
  ip TEXT, user_agent TEXT,
  created_at INTEGER NOT NULL, last_seen_at INTEGER NOT NULL, expires_at INTEGER NOT NULL
)
-- index: sessions(user_id), sessions(expires_at)

api_keys(
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id),
  name TEXT NOT NULL,
  key_prefix TEXT NOT NULL,               -- e.g. 'sk-ost-a1b2c3' → unique-ish lookup hint
  key_hash TEXT NOT NULL UNIQUE,          -- SHA-256 of the full secret
  enabled INTEGER NOT NULL DEFAULT 1,
  expires_at INTEGER,
  allowed_model_ids TEXT,                 -- JSON array of model slugs; NULL = all enabled models
  rpm_limit INTEGER, tpm_limit INTEGER, max_concurrent INTEGER,
  spend_limit_nano INTEGER,               -- lifetime cap for this key; NULL = none
  spent_nano INTEGER NOT NULL DEFAULT 0,
  last_used_at INTEGER, last_used_ip TEXT,
  created_at INTEGER NOT NULL, revoked_at INTEGER
)
-- index: api_keys(user_id), api_keys(key_hash) UNIQUE

-- ── Catalog: providers, upstream models/cost, public models/prices, routing ──
providers(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, slug TEXT NOT NULL UNIQUE,
  base_url TEXT NOT NULL,                 -- e.g. https://models.relace.ai/v1
  api_key_enc BLOB NOT NULL,              -- AES-256-GCM ciphertext (key from env OSTIUM_ENCRYPTION_KEY)
  kind TEXT NOT NULL DEFAULT 'openai' CHECK (kind IN ('openai')), -- 'anthropic' upstream reserved
  enabled INTEGER NOT NULL DEFAULT 1,
  timeout_ms INTEGER NOT NULL DEFAULT 180000,
  stream_usage INTEGER NOT NULL DEFAULT 0, -- send stream_options.include_usage when supported
  extra_headers TEXT,                     -- JSON map, optional
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
)

provider_models(                          -- upstream model IDs + YOUR provider cost + capabilities
  id INTEGER PRIMARY KEY,
  provider_id INTEGER NOT NULL REFERENCES providers(id),
  upstream_model_id TEXT NOT NULL,        -- exactly what is sent to the provider
  enabled INTEGER NOT NULL DEFAULT 1,
  context_length INTEGER, max_output_tokens INTEGER, capabilities TEXT, -- JSON, optional
  cost_input_nano INTEGER NOT NULL DEFAULT 0,      -- cost per token, nano-USD
  cost_output_nano INTEGER NOT NULL DEFAULT 0,
  cost_cached_input_nano INTEGER NOT NULL DEFAULT 0,
  cost_cache_write_nano INTEGER NOT NULL DEFAULT 0,
  cost_source TEXT NOT NULL DEFAULT 'manual' CHECK (cost_source IN ('manual','synced')),
  cost_synced_at INTEGER, cost_effective_from INTEGER NOT NULL,
  UNIQUE (provider_id, upstream_model_id)
)
-- index: provider_models(provider_id)

models(                                   -- PUBLIC catalog users see and call
  id INTEGER PRIMARY KEY,
  slug TEXT NOT NULL UNIQUE,              -- model id exposed in API, e.g. 'deepseek-v4.1-flash'
  display_name TEXT NOT NULL, description TEXT,
  context_length INTEGER, max_output_tokens INTEGER,
  capabilities TEXT NOT NULL DEFAULT '{}', -- JSON: {"tools":true,"vision":true,"reasoning":true,"streaming":true,
                                          --        "input_modalities":["text","image"],"supported_parameters":[...],
                                          --        "supported_endpoints":["/v1/chat/completions","/v1/messages"],
                                          --        "supported_features":["tools","vision","reasoning","streaming"]}
  deprecation_date INTEGER,               -- optional unix time; surfaced as ISO-8601 date in /v1/models
  auto_markup_enabled INTEGER NOT NULL DEFAULT 0, -- 1 = auto-sync sell prices from upstream cost + % + fixed markup
  markup_bps INTEGER,                     -- basis points (5000 = 50.00%, 100 = 1.00%); NULL inherits settings.default_markup_bps
  fixed_markup_input_nano INTEGER,        -- fixed add-on per input token (nano-USD; $0.05/1M = 50); NULL inherits global default
  fixed_markup_output_nano INTEGER,       -- fixed add-on per output token (nano-USD); NULL inherits global default
  fixed_markup_cached_input_nano INTEGER, -- fixed add-on per cached input token (nano-USD); NULL inherits global default
  fixed_markup_cache_write_nano INTEGER,  -- fixed add-on per cache-write token (nano-USD); NULL inherits global default
  auto_price_basis TEXT NOT NULL DEFAULT 'max' CHECK (auto_price_basis IN ('max','weighted')),
  enabled INTEGER NOT NULL DEFAULT 0, sort_order INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
)

model_prices(                             -- append-only price history; current = max effective_from <= now
  id INTEGER PRIMARY KEY, model_id INTEGER NOT NULL REFERENCES models(id),
  input_nano INTEGER NOT NULL,            -- SELL price per token (nano-USD)
  output_nano INTEGER NOT NULL,
  cached_input_nano INTEGER NOT NULL DEFAULT 0,
  cache_write_nano INTEGER NOT NULL DEFAULT 0,
  source TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual','auto_markup','import')),
  markup_bps INTEGER,                     -- snapshot of markup_bps applied when source='auto_markup'
  fixed_input_nano INTEGER,               -- snapshot of fixed input markup applied when source='auto_markup'
  fixed_output_nano INTEGER,              -- snapshot of fixed output markup applied when source='auto_markup'
  fixed_cached_input_nano INTEGER,        -- snapshot of fixed cached-input markup applied when source='auto_markup'
  fixed_cache_write_nano INTEGER,         -- snapshot of fixed cache-write markup applied when source='auto_markup'
  effective_from INTEGER NOT NULL, created_by INTEGER REFERENCES users(id), created_at INTEGER NOT NULL,
  UNIQUE (model_id, effective_from)
)

model_targets(                            -- provider per model (many allowed) + load balancing
  id INTEGER PRIMARY KEY,
  model_id INTEGER NOT NULL REFERENCES models(id),
  provider_model_id INTEGER NOT NULL REFERENCES provider_models(id),
  weight INTEGER NOT NULL DEFAULT 100 CHECK (weight >= 0 AND weight <= 100),
  priority INTEGER NOT NULL DEFAULT 0,    -- optional grouping (higher = preferred) for failover policy
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at INTEGER NOT NULL,
  UNIQUE (model_id, provider_model_id)
)
-- index: model_targets(model_id)

routing_affinities(                       -- sticky routing for upstream prompt-cache continuity (see §7.6)
  affinity_key TEXT PRIMARY KEY,          -- hex SHA-256 of (api_key_id or playground user_id, model_id, session fingerprint)
  api_key_id INTEGER REFERENCES api_keys(id), -- NULL for Playground bindings (user_id is hashed into affinity_key)
  model_id INTEGER NOT NULL REFERENCES models(id),
  provider_model_id INTEGER NOT NULL REFERENCES provider_models(id),
  source TEXT NOT NULL DEFAULT 'new' CHECK (source IN ('new','fallback','overflow')),
  bound_at INTEGER NOT NULL, last_used_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
  request_count INTEGER NOT NULL DEFAULT 0, fallback_count INTEGER NOT NULL DEFAULT 0
)
-- index: routing_affinities(expires_at), routing_affinities(model_id)

-- ── Money: wallets, holds, ledger, top-ups, vouchers ────────────────────────
wallets(
  user_id INTEGER PRIMARY KEY REFERENCES users(id),
  available_nano INTEGER NOT NULL DEFAULT 0,   -- spendable (may be slightly negative only via under-hold rule, see §6.6)
  reserved_nano INTEGER NOT NULL DEFAULT 0 CHECK (reserved_nano >= 0),
  lifetime_topped_up_nano INTEGER NOT NULL DEFAULT 0,
  lifetime_spent_nano INTEGER NOT NULL DEFAULT 0,
  updated_at INTEGER NOT NULL
)

holds(
  id TEXT PRIMARY KEY,                    -- ulid
  request_id TEXT NOT NULL UNIQUE,        -- idempotency for the whole request
  user_id INTEGER NOT NULL REFERENCES users(id),
  api_key_id INTEGER REFERENCES api_keys(id), -- NULL for Playground requests (source='playground')
  amount_nano INTEGER NOT NULL CHECK (amount_nano >= 0),
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','settled','released','expired')),
  created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, closed_at INTEGER
)
-- index: holds(user_id, status), holds(status, expires_at)

ledger_entries(                           -- APPEND-ONLY; source of truth for total balance
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id),
  kind TEXT NOT NULL CHECK (kind IN ('topup','usage','adjustment','refund','promo')),
  amount_nano INTEGER NOT NULL,           -- signed: credit +, debit −
  balance_after_nano INTEGER NOT NULL,    -- total (available+reserved) after this entry
  hold_id TEXT, usage_id TEXT, topup_id TEXT,
  idempotency_key TEXT UNIQUE,            -- prevents duplicate apply
  description TEXT, admin_id INTEGER REFERENCES users(id),
  created_at INTEGER NOT NULL
)
-- index: ledger_entries(user_id, created_at)

topups(
  id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
  amount_nano INTEGER NOT NULL CHECK (amount_nano > 0),
  method TEXT NOT NULL CHECK (method IN ('manual','voucher','stablecoin','stripe')),
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','credited','failed')),
  reference TEXT, tx_hash TEXT UNIQUE,    -- stablecoin tx hash / voucher id / external ref
  ledger_entry_id INTEGER REFERENCES ledger_entries(id),
  created_by INTEGER REFERENCES users(id), notes TEXT,
  created_at INTEGER NOT NULL, credited_at INTEGER
)

vouchers(
  id TEXT PRIMARY KEY, code_hash TEXT NOT NULL UNIQUE, amount_nano INTEGER NOT NULL,
  max_redemptions INTEGER NOT NULL DEFAULT 1, redeemed_count INTEGER NOT NULL DEFAULT 0,
  expires_at INTEGER, enabled INTEGER NOT NULL DEFAULT 1,
  created_by INTEGER REFERENCES users(id), created_at INTEGER NOT NULL
)
voucher_redemptions(
  id INTEGER PRIMARY KEY, voucher_id TEXT NOT NULL REFERENCES vouchers(id),
  user_id INTEGER NOT NULL REFERENCES users(id), ledger_entry_id INTEGER REFERENCES ledger_entries(id),
  created_at INTEGER NOT NULL, UNIQUE (voucher_id, user_id)
)

-- ── Usage (metadata only — never prompt/response content by default) ───────
usage_events(
  id INTEGER PRIMARY KEY, request_id TEXT NOT NULL UNIQUE,
  user_id INTEGER NOT NULL, api_key_id INTEGER, -- NULL for Playground requests
  source TEXT NOT NULL DEFAULT 'api' CHECK (source IN ('api','playground')),
  model_id INTEGER NOT NULL, model_slug TEXT NOT NULL,
  provider_id INTEGER NOT NULL, upstream_model_id TEXT NOT NULL,
  endpoint TEXT NOT NULL,                 -- '/v1/chat/completions', '/v1/messages', ...
  stream INTEGER NOT NULL DEFAULT 0,
  status_code INTEGER NOT NULL,           -- 200, 402, 429, 502, ...
  finish_reason TEXT, error_code TEXT,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  cached_input_tokens INTEGER NOT NULL DEFAULT 0,
  cache_write_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  reasoning_tokens INTEGER NOT NULL DEFAULT 0,   -- informational; included in output_tokens billing
  total_tokens INTEGER NOT NULL DEFAULT 0,
  estimated INTEGER NOT NULL DEFAULT 0,
  sell_input_nano INTEGER, sell_output_nano INTEGER, sell_cached_nano INTEGER, sell_cache_write_nano INTEGER,
  cost_input_nano INTEGER, cost_output_nano INTEGER, cost_cached_nano INTEGER, cost_cache_write_nano INTEGER,
  charge_nano INTEGER NOT NULL DEFAULT 0, cost_nano INTEGER NOT NULL DEFAULT 0,
  margin_nano INTEGER NOT NULL DEFAULT 0,
  hold_id TEXT, latency_ms INTEGER, ttft_ms INTEGER, upstream_request_id TEXT,
  affinity_status TEXT,                   -- 'hit','new','fallback','expired','no_affinity'
  created_at INTEGER NOT NULL, completed_at INTEGER
)
-- indexes: usage_events(user_id, created_at DESC), (api_key_id, created_at),
--           (model_id, created_at), (provider_id, created_at), (status_code, created_at)

usage_daily(                              -- nightly rollup for fast dashboards; raw rows can then be pruned
  day TEXT NOT NULL,                      -- 'YYYY-MM-DD' UTC
  user_id INTEGER NOT NULL, model_id INTEGER NOT NULL, provider_id INTEGER NOT NULL,
  source TEXT NOT NULL CHECK (source IN ('api','playground')),
  api_key_id INTEGER NOT NULL DEFAULT 0,  -- 0 = Playground / no API key
  requests INTEGER NOT NULL, errors INTEGER NOT NULL,
  input_tokens INTEGER NOT NULL DEFAULT 0, cached_input_tokens INTEGER NOT NULL DEFAULT 0,
  cache_write_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
  reasoning_tokens INTEGER NOT NULL DEFAULT 0,
  charge_nano INTEGER NOT NULL DEFAULT 0, cost_nano INTEGER NOT NULL DEFAULT 0, margin_nano INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (day, user_id, model_id, provider_id, source, api_key_id)
)
-- raw usage_events retention: settings.usage_retention_days (default 90); ledger / topups / audit kept long-term

-- ── Admin audit & settings ──────────────────────────────────────────────────
admin_audit_log(
  id INTEGER PRIMARY KEY, admin_id INTEGER NOT NULL REFERENCES users(id), -- staff actor (maintainer or admin)
  action TEXT NOT NULL, target_type TEXT, target_id TEXT, details TEXT, ip TEXT,
  created_at INTEGER NOT NULL
)
user_notes(                               -- internal staff notes on a user (not visible to the user)
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
  author_id INTEGER NOT NULL REFERENCES users(id), note TEXT NOT NULL, created_at INTEGER NOT NULL
)
-- index: user_notes(user_id, created_at), admin_audit_log(admin_id, created_at), admin_audit_log(target_type, target_id)

content_pages(                            -- editable landing/legal/docs pages (sanitized Markdown)
  slug TEXT PRIMARY KEY,                  -- 'privacy','terms','aup','refund','about','landing','docs'
  title TEXT NOT NULL, body_md TEXT NOT NULL, published INTEGER NOT NULL DEFAULT 1,
  updated_by INTEGER REFERENCES users(id), updated_at INTEGER NOT NULL
)

blog_posts(                               -- public blog (admin-authored, sanitized Markdown)
  id INTEGER PRIMARY KEY,
  slug TEXT NOT NULL UNIQUE,              -- validated lowercase kebab-case
  title TEXT NOT NULL, excerpt TEXT, body_md TEXT NOT NULL,
  cover_image_url TEXT,                   -- https URL only (optional)
  tags TEXT NOT NULL DEFAULT '[]',        -- JSON array of tag slugs
  author_id INTEGER NOT NULL REFERENCES users(id), author_name TEXT NOT NULL, -- display name snapshot
  status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','scheduled','published','archived')),
  featured INTEGER NOT NULL DEFAULT 0,
  seo_title TEXT, seo_description TEXT,
  view_count INTEGER NOT NULL DEFAULT 0,  -- aggregate only, no per-visitor tracking
  published_at INTEGER,                  -- publication / scheduled time (UTC)
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
)
-- index: blog_posts(status, published_at DESC), blog_posts(slug) UNIQUE

email_campaigns(                          -- admin-only bulk email broadcasts (transactional mail is separate)
  id TEXT PRIMARY KEY, subject TEXT NOT NULL, body_md TEXT NOT NULL,
  audience TEXT NOT NULL,                 -- JSON: {"type":"all_verified"|"paying"|"inactive"|"model_users"|"user_ids", ...}
  status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','queued','sending','sent','cancelled','failed')),
  scheduled_at INTEGER, created_by INTEGER NOT NULL REFERENCES users(id),
  created_at INTEGER NOT NULL, started_at INTEGER, finished_at INTEGER,
  total_recipients INTEGER NOT NULL DEFAULT 0, sent_count INTEGER NOT NULL DEFAULT 0, failed_count INTEGER NOT NULL DEFAULT 0
)
email_deliveries(
  id INTEGER PRIMARY KEY, campaign_id TEXT NOT NULL REFERENCES email_campaigns(id),
  user_id INTEGER REFERENCES users(id), email TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','sent','failed','bounced','unsubscribed')),
  provider_message_id TEXT, error TEXT, created_at INTEGER NOT NULL, sent_at INTEGER
)
-- index: email_deliveries(campaign_id, status), email_deliveries(email)
email_suppressions(email TEXT PRIMARY KEY, reason TEXT NOT NULL, created_at INTEGER NOT NULL)

export_jobs(                              -- admin data exports (also used for user self-export if async)
  id TEXT PRIMARY KEY, requested_by INTEGER NOT NULL REFERENCES users(id),
  dataset TEXT NOT NULL, filters TEXT, format TEXT NOT NULL DEFAULT 'csv',
  status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','done','failed','expired')),
  file_path TEXT, row_count INTEGER, byte_size INTEGER, error TEXT,
  created_at INTEGER NOT NULL, completed_at INTEGER, expires_at INTEGER
)
-- index: export_jobs(requested_by, created_at)

import_jobs(                              -- admin config / per-user / full-restore imports
  id TEXT PRIMARY KEY, requested_by INTEGER NOT NULL REFERENCES users(id),
  kind TEXT NOT NULL CHECK (kind IN ('config','secrets','users','full_restore')),
  mode TEXT NOT NULL CHECK (mode IN ('dry_run','merge','replace_config','restore_full')),
  file_name TEXT, bundle_id TEXT, format_version TEXT,
  status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','done','failed','rolled_back')),
  summary TEXT,                           -- JSON: created/updated/skipped counts + warnings
  snapshot_path TEXT,                     -- pre-import DB snapshot for rollback
  error TEXT, created_at INTEGER NOT NULL, completed_at INTEGER
)
-- index: import_jobs(requested_by, created_at), import_jobs(status)

settings(
  key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at INTEGER NOT NULL
)
-- keys: catalog_version, signup_enabled, trial_credit_nano, default_rpm_limit,
--       min_topup_nano, maintenance_mode, content_logging_enabled (default 'false'),
--       affinity_enabled ('true'), affinity_ttl_sec ('3600', sliding idle expiry),
--       auto_price_sync_enabled ('false'), auto_price_sync_interval_sec ('3600'),
--       default_markup_bps ('5000', i.e. 50.00% markup),
--       default_fixed_input_nano ('0'), default_fixed_output_nano ('0'),
--       default_fixed_cached_input_nano ('0'), default_fixed_cache_write_nano ('0'),
--       usage_retention_days ('90'), min_output_floor ('16'),
--       site_theme (JSON palette/preset), theme_version, bulk_email_from_name/address,
--       public_models_endpoint ('true')
```

Notes:

- **`wallets.available_nano + wallets.reserved_nano`** must always equal `SUM(ledger_entries.amount_nano)` for the user. Enforced by writing both in the same transaction and checked by a test invariant.
- **`provider_models`** is where "provider per model" cost lives; **`model_targets`** is where "which providers serve this public model" lives. Cost changes don't rewrite `usage_events` (they store snapshots).
- Deleting a provider/model is soft (disable) once referenced by `usage_events`; hard deletes only for unused rows (FK `RESTRICT`).
- Rate limiting for v1 is per-gateway-process in-memory (fixed/sliding window); persisted limits live on `api_keys`. Move counters to Redis when multiple gateway nodes exist.
- Schema will be created by SQLx migrations, SQLite-first but written in portable SQL where practical.

---

## 6. Money & billing specification

### 6.1 Units

- Money: **nano-USD** integer (`1 USD = 1_000_000_000 nano`). Balances, charges, costs, ledger, prices all integer nano.
- Admin enters prices in **USD per 1,000,000 tokens** (up to 6 decimals). Conversion: `rate_nano_per_token = price_per_1m_usd × 1000`.
  Examples: `$0.14 / 1M` → `140` nano/token; `$0.002 / 1M` → `2` nano/token; `$2.00 / 1M` → `2000` nano/token.
- Token counts are non-negative integers; `cost = tokens × rate_nano` computed in `i128`, stored `i64`. No floating point anywhere in charging.

### 6.2 Pricing fields (per public model)

| Field | Meaning |
|---|---|
| `input` | uncached prompt tokens |
| `output` | completion tokens (includes reasoning tokens) |
| `cached_input` | cached prompt read tokens (provider-side prompt cache hits) |
| `cache_write` | prompt-cache creation tokens (Anthropic-style cache writes; default 0 for OpenAI-style upstreams) |

### 6.3 Usage parsing → billable quantities

**OpenAI-compatible upstreams**
- `prompt_tokens_details.cached_tokens` (or 0 if absent) = `cached_input_tokens`; `cached ≤ prompt_tokens`.
- `input_tokens = prompt_tokens − cached_tokens`.
- `output_tokens = completion_tokens` (reasoning tokens, if reported separately, are already inside completion tokens and billed as output).
- `cache_write_tokens = 0`.

**Anthropic-format upstreams** (direct or via translation)
- `input_tokens` = uncached input; `cache_read_input_tokens` = cached input; `cache_creation_input_tokens` = cache writes (sum of 5m/1h buckets for now; split rates can come later); `output_tokens` = output. Do **not** add them into a single input number before billing — price each bucket separately.

**Missing / malformed usage**
- If upstream reports no usable usage (or stream ends without a usage chunk): estimate tokens from byte lengths (`ceil(bytes/4)` heuristic, plus tool-call JSON), mark `estimated=1`, show the marker in user/admin usage rows.
- If failover occurs before any output: only the final successful attempt's usage is billed to the user; failed attempts are recorded (cost/margin visibility) but charged 0 to the user.

### 6.4 Charge & cost formulas

```
charge_nano = input_tokens  * sell_input_nano
            + cached_in     * sell_cached_nano
            + cache_write   * sell_cache_write_nano
            + output_tokens * sell_output_nano

cost_nano   = input_tokens  * cost_input_nano
            + cached_in     * cost_cached_input_nano
            + cache_write   * cost_cache_write_nano
            + output_tokens * cost_output_nano
margin_nano = charge_nano - cost_nano
```

Rates are snapshotted into `usage_events` at request start. Changing a price creates a new `model_prices` row; old rows keep their original snapshot. Admin UI warns when `sell < cost` for any active target.

### 6.5 Hold (pre-authorization) formula

```
prompt_est_tokens = estimate_tokens(request JSON) * 1.25 + 64          -- conservative
hold_nano = prompt_est_tokens * sell_input_nano
          + max_tokens        * sell_output_nano
          + small fixed buffer (e.g. 1000 nano)                        -- covers cached/cache-write variance
hold_nano = min(hold_nano, max_hold_per_request_setting)
```

- `effective_max_tokens = min(requested max_tokens (or configured default), model.max_output_tokens, affordable output tokens)` where `affordable output tokens` is the largest output count whose hold still fits in `available` after covering the prompt estimate. If `effective_max_tokens` is below the configured floor (e.g. 16 tokens) or `available` cannot cover prompt estimate + floor → **402 insufficient_balance**. Otherwise the upstream request's `max_tokens` is rewritten to `effective_max_tokens` and the hold is reserved for that amount. This avoids rejecting Claude-Code-style requests with huge `max_tokens` when the remaining balance only covers a shorter reply (documented in user docs; normal `max_tokens` stop reason if the cap is hit). Open decision #5.
- Before the request: atomically move `hold_nano` from `available` → `reserved` (`BEGIN IMMEDIATE`), insert `holds` row.
- `hold.expires_at = now + upstream_timeout_sec + 300`: it must outlive the longest allowed stream. Holds are never expired while their request is still active; the sweep only releases stale holds left behind by crashed processes.
- For `/v1/messages/count_tokens`: no hold.

### 6.6 Settlement

On completion (or abort):

1. Compute tokens (from usage or estimate) and `charge_nano` using rates resolved at request start.
2. In one short transaction:
   - `holds.status = settled`, `closed_at = now`
   - `wallets.reserved_nano -= hold_nano`
   - `wallets.available_nano += hold_nano - charge_nano`
   - insert `ledger_entries(kind='usage', amount_nano = -charge_nano, balance_after_nano = new total)`
   - insert `usage_events` with tokens, rate snapshots, cost, charge, margin.
3. **If `charge_nano > hold_nano`** (under-estimate): the extra is taken from `available_nano`. If available is insufficient, `available_nano` is allowed to go negative only by this request's shortfall; the user's keys are blocked from new requests until the balance is positive again (UI shows "balance due"). Shortfall is logged for admin review. (Hold buffer makes this rare.)
4. **Upstream failure before any output, client disconnect before response, validation errors:** move `reserved` back to `available`, mark hold `released`, charge 0, record usage event with error status.
5. **Client disconnect mid-stream:** charge usage estimated/reported up to disconnect; release the remainder.
6. **Crash recovery:** a sweep at gateway startup and periodically releases holds with `status='active'` and `expires_at < now + grace` (e.g. 15 min) — since upstream connection died with the process, charge 0 for those unless a usage event was already settled (idempotency by `request_id`).
7. **Idempotency:** `usage_events.request_id` unique, `holds.request_id` unique, settlement checks hold status = `active` inside the transaction; re-running settlement for the same request is a no-op.

### 6.7 Top-ups, adjustments, promos

- **Top-up (manual/voucher/stablecoin/stripe):** insert `topups` row + `ledger_entries(kind='topup', +amount)` + `wallets.available += amount` + `lifetime_topped_up += amount` in one transaction. Stablecoin credits require a unique `tx_hash` and confirmations before crediting.
- **Admin adjustment:** signed `ledger_entries(kind='adjustment')` with required reason; written to `admin_audit_log`.
- **Promo/trial credit:** `kind='promo'`; tracked separately in reporting; non-refundable/non-withdrawable policy documented in ToS.
- **Refunds:** `kind='refund'` adjustment by admin only in MVP.

### 6.8 Automatic provider price check, percentage markup & fixed-point add-ons

When enabled, Ostium automatically polls upstream provider pricing, updates `provider_models` costs, and recalculates public `model_prices` by applying **both a percentage markup (default 50%) and optional fixed-point USD-per-1M add-ons for input, output, and cached tokens**:

- **Controls:**
  - Global settings: `auto_price_sync_enabled` (`true`/`false`), `auto_price_sync_interval_sec` (default `3600` s, min `60` s), `default_markup_bps` (default `5000` = **`50.00%`**; integer basis points where `100 bps = 1.00%`), plus global default fixed-point add-ons `default_fixed_input_nano`, `default_fixed_output_nano`, `default_fixed_cached_input_nano`, `default_fixed_cache_write_nano` (entered in USD per 1M tokens, stored in nano-USD/token; default `0`).
  - Per-model settings on `models`: `auto_markup_enabled` (`0` or `1`), optional `markup_bps` override (`NULL` inherits `settings.default_markup_bps`), optional per-bucket fixed-point add-ons (`fixed_markup_input_nano`, `fixed_markup_output_nano`, `fixed_markup_cached_input_nano`, `fixed_markup_cache_write_nano`, where `NULL` inherits the corresponding global default), and `auto_price_basis` (`'max'` default, or `'weighted'`).
  - Manual trigger: admin/maintainer can click **"Sync & Reprice Now"** (`POST /admin/api/providers/:id/sync` or `POST /admin/api/pricing/sync-all`) at any time even when periodic background polling is disabled.
- **Upstream `/models` price extraction:**
  - Fetches `GET {provider.base_url}/models` for enabled providers and parses per-token or per-million pricing formats reported by OpenAI-compatible marketplaces (e.g. RedPill / OpenRouter / Relace `pricing.{prompt, completion, input_cache_read, input_cache_write}`, `pricing.{input, output, cached_input, cache_write}`, `pricing_per_million.*`, or LiteLLM `input_cost_per_token` / `output_cost_per_token`).
  - Rows with `cost_source = 'manual'` keep their manual override unless the staff member explicitly switches them back to `'synced'` or forces overwrite.
- **Multi-provider basis & exact integer hybrid (% + fixed-point) markup formula:**
  - Collect all active targets for the public model (`model_targets.enabled = 1 AND weight > 0 AND provider.enabled = 1 AND provider_model.enabled = 1`).
  - Compute basis cost per token bucket (`input`, `output`, `cached_input`, `cache_write`):
    - `'max'` (default, margin-safe): `base_bucket = max(target.cost_bucket_nano)` across active targets so no load-balanced or failover target ever sells below upstream cost.
    - `'weighted'`: weighted average across active targets rounded half-up: `sum(cost_i * weight_i) / sum(weight_i)`.
  - Apply percentage markup + fixed-point add-on in `i128` integer math (rounded half-up to the nearest nano-USD/token):
    `sell_bucket_nano = ((base_bucket_nano * (10_000 + effective_markup_bps) + 5_000) / 10_000) + effective_fixed_bucket_nano`
    (with `effective_markup_bps >= 0` and `effective_fixed_bucket_nano >= 0`).
    For example, if upstream costs `$0.10 / $0.40 / $0.01` per 1M (`100 / 400 / 10` nano/token), a **50% markup (`5000 bps`) + fixed add-ons of `+$0.05 / +$0.20 / +$0.005` per 1M (`+50 / +200 / +5` nano/token)** produces exact selling rates of `$0.20 / $0.80 / $0.02` per 1M (`200 / 800 / 20` nano/token).
- **Safety guards & history:**
  - **Missing-price guard:** if active targets have zero/unreported input and output costs (`base_input == 0 && base_output == 0`), auto-markup refuses to overwrite an existing non-zero public price with `$0` (or fixed-only) and records a `missing_upstream_cost` warning instead.
  - **No-op deduplication:** a new `model_prices` row (`source = 'auto_markup'`, snapshotting `markup_bps` and all fixed add-ons) is appended and `settings.catalog_version` bumped **only** when at least one of the four rates differs from the model's current effective price. In-flight requests keep their snapshotted rates, and `/v1/models` `ETag` updates immediately on real price changes.

---

## 7. Request lifecycle & routing

### 7.1 OpenAI-format request (non-stream or stream)

1. Accept connection → assign `request_id` (ULID) → read bounded body.
2. Auth: hash bearer key → cached key record. Check enabled, expiry, user status, key spend limit, model allowlist.
3. Rate limits: per-key RPM/TPM sliding window + max concurrent streams (in-memory; reject 429 early).
4. Parse body: `model` slug → look up catalog snapshot → enabled public model + current sell prices. If unknown/disabled: 404 (no hold).
5. Resolve eligible targets (`model_targets` where target enabled, provider_model enabled, provider enabled, weight > 0) → weighted random order; track tried set.
6. Estimate hold → atomic hold (402 on insufficient balance).
7. Build upstream request (pass-through body; rewrite `model` to `upstream_model_id`; strip client auth; add provider key; optionally add `stream_options.include_usage=true` if `providers.stream_usage` and client did not set it; for Anthropic `/v1/messages`, translate to OpenAI chat-completions body).
8. Call upstream with pooled client + timeout. Stream case: immediately pipe SSE chunks to the client (OpenAI format or translated Anthropic events); capture usage from final chunk(s). Non-stream: parse JSON, extract usage, translate if needed.
9. Failover: if attempt failed before any bytes were sent to the client and error is retryable (connect/TLS/timeout errors, 401/402/403/404/408/409/425/429/5xx) → mark provider cooldown briefly on 429/5xx, pick next untried target, repeat from step 7 (the hold stays). Non-retryable errors (400/422) → relay error, release hold, no charge.
10. Settle hold (§6.6), emit `usage_event`, return/extend response headers (`X-Ostium-Request-Id`, `X-Ostium-Model`, `X-Ostium-Latency-Ms`).

### 7.2 Anthropic-format request (`POST /v1/messages`)

Same pipeline: Anthropic body → validate (`max_tokens` required, default if missing) → translate to OpenAI chat-completions → run steps 1–10 → translate response back: JSON `message` with `text`/`tool_use` blocks, stop reasons, usage (`input_tokens`, `cache_read_input_tokens`, `cache_creation_input_tokens`, `output_tokens` where available), or Anthropic SSE event stream (`message_start` → `content_block_start` → deltas (`text_delta`/`input_json_delta`) → `content_block_stop` → `message_delta` → `message_stop`). Auth via `x-api-key` or Bearer.

**Streaming keep-alive / proxy compatibility.** While waiting for the first upstream chunk or during long reasoning gaps, the gateway emits protocol-safe keep-alives about every 15 s — SSE comment lines (`: keepalive\n\n`) for OpenAI streams and official `event: ping` frames for Anthropic streams — so clients, load balancers and CDNs do not time out idle connections. Reverse proxies must have response buffering off and idle timeouts above the upstream timeout (see §10). Keep-alives are not logged, billed or cached.

### 7.3 Catalog & config propagation

- Admin mutations bump `settings.catalog_version` (and restart/notify gateway via version poll every 2–5 s, or a lightweight `POST /internal/reload` with a shared secret on the same host).
- Gateway swaps its immutable catalog snapshot atomically; in-flight requests keep their snapshot and rate snapshots.
- Key disable/revoke: gateway checks key cache version / TTL (≤ 30 s); admin UI warns "takes effect within 30 s"; optional internal revoke push for immediate effect.

### 7.4 Caching (explicit correction)

- **No gateway-side response cache.** Identical requests are sent upstream again and billed as real usage.
- **Provider-side prompt caching** is passed through and **parsed/priced** (cached-input and cache-write fields above); users see cached tokens and their discounted price in usage.
- Any future response cache must be a deliberate, off-by-default margin feature (privacy + billing implications).

### 7.5 Upstream provider management

- Provider CRUD + connection test. API keys encrypted at rest with `OSTIUM_ENCRYPTION_KEY` (32-byte key from env, never in DB); masked in UI/logs.
- Price sync & auto-markup job (background loop when `auto_price_sync_enabled=true`, plus admin-triggered "Sync Now"): `GET {base_url}/models` → import/refresh `provider_models` with pricing when reported (convert per-token or per-million strings/numbers to nano/token; manual overrides with `cost_source='manual'` survive sync unless admin opts to overwrite) → recompute selling prices for models with `auto_markup_enabled=1` using `markup_bps` (§6.8) and bump `catalog_version` when prices change.
- Health/cooldowns: in-memory per gateway; provider-level and target-level. Optional auto-disable alerting in admin UI.
- Compatibility flags per provider: `stream_usage` (add `stream_options.include_usage`), custom headers. `kind='anthropic'` upstream reserved for later direct Anthropic providers.

### 7.6 Cache-affinity routing (sticky sessions)

**Problem.** Provider-side prompt caching is prefix-based and scoped to the upstream provider/model/account. If a multi-turn conversation is load-balanced randomly per request across providers, every provider switch loses the prompt cache: full input is billed again at the uncached rate (e.g. $0.10 vs $0.002 per 1M cached tokens on Relace DeepSeek — a 50× difference) and time-to-first-token increases. For agent/coding workloads, where most input tokens are repeated context, this is the single largest avoidable cost. We therefore do **not** route each request independently.

**Affinity key (what "the same conversation" means).** `affinity_key = SHA-256(api_key_id, model_id, session_fingerprint)` where `session_fingerprint` is chosen in this order:

1. Explicit client hint: `X-Ostium-Session` (also accept `X-Session-Id`) header — documented for SDK/agent integrations.
2. Protocol-provided hints: OpenAI `prompt_cache_key` (preferred) or `user`; Anthropic `metadata.user_id` (Claude Code sends it).
3. Content prefix fingerprint: SHA-256 over canonical `(system message, first user message, tool names)` — stable across all turns of a conversation, never stores raw prompt text. This works with plain OpenAI/Anthropic SDKs without extra headers.
4. If none of the above exist (e.g. embeddings, weird bodies): no affinity → normal weighted routing.

Scoping by conversation (not by the whole API key) avoids pinning unrelated workloads to one provider. A pin at `(api_key, model)` granularity is the acceptable fallback only when no session/prefix info is available; the admin can see affinity hit rates to judge whether keys are over-pinned.

**Binding & selection.**

- Table `routing_affinities` (plus an in-memory hot map in the gateway). An active, unexpired binding whose target, provider_model and provider are still enabled/healthy wins: route there (`affinity_status='hit'`).
- **No binding:** select deterministically with **weighted rendezvous hashing** (highest-random-weight) over the eligible targets: `score_i = -ln(u(affinity_key, target_id)) / weight_i`. This keeps new-conversation distribution proportional to weights, makes concurrent first requests of the same conversation agree without a lock race, and changes only a small share of bindings when a target is added/removed. Insert the binding (`source='new'`).
- **TTL:** sliding idle expiry, `affinity_ttl_sec` default **3600 s**, renewed on every hit. No fixed wall-clock cap: if a coding session runs for three hours, it stays pinned; once idle past the TTL the binding expires silently and the next request is treated as new. Provider cache eviction may happen sooner — staying pinned is never worse than switching. Expired rows are pruned periodically.
- **Failover:** on a retryable error before any byte reaches the client, order remaining candidates by descending rendezvous score (excluding tried targets). When a fallback succeeds, **re-bind the affinity to the fallback target** (`source='fallback'`) and put the failed provider on a short cooldown — the conversation sticks to where its new cache was just written instead of ping-ponging back when the primary recovers. Charge the user only for the successful attempt. If all fail, release the hold and keep the previous binding until expiry.
- **Soft affinity:** a pinned target is abandoned (and the binding re-pointed, `source='overflow'`) if it is disabled/removed/unhealthy, or (later, multi-node/scale) if it exceeds a configured provider concurrency or rate budget. Cache loss from overflow is recorded in `affinity_status` so admins can see it.
- **Admin/config changes:** disabling a provider/target/model invalidates affected bindings lazily; changing weights does **not** move existing conversations (new ones use the new weights). Optional "clear affinity bindings" for a model. Setting `affinity_enabled=false` falls back to plain per-request weighted routing (not recommended for cache-heavy models).
- **Persistence & cardinality:** hot map in gateway memory with an LRU cap (e.g. 200k bindings). Explicit-session-hint bindings are also written to `routing_affinities` (batched via the writer actor, `last_used_at`/expiry renewal at most once per minute per binding) so they survive restarts; content-fingerprint-only bindings may stay memory-only (or be sampled) because one-shot prompts would otherwise create one DB row per request. Expired rows are pruned periodically. Losing a content-fingerprint binding on restart only costs one cache miss. On later multi-node deployments the table (Postgres) + a short-TTL local cache keeps bindings global; deterministic rendezvous still resolves any cache miss consistently.
- **Provider credentials:** if a provider later gets multiple upstream API keys/accounts for rate-limit headroom, the affinity binding targets the specific provider credential (not just the provider), so prompt-cache namespace stays consistent; credential rotation is treated like a target change (re-bind on next request).
- **Privacy:** only keyed hashes are stored; no prompt/response text.

**Metrics & economics.**

- Per request: `usage_events.affinity_status` (`hit`, `new`, `fallback`, `expired`, `no_affinity`) and the existing cached-token counters.
- Admin overview / model detail: cache-hit ratio (`cached_input_tokens / prompt_tokens`) by model **and provider**, affinity hit rate, fallback rate, cost/1k tokens with and without cache, effective margin per provider. Sell price is per public model, so provider cost and cache discount determine margin — weights should favor the providers that give the best blended cost/cache behaviour.
- Users see cached tokens billed at the model's cached-input price in their usage rows (already in §6).

**What we deliberately do not do.**

- No gateway-side response cache (unchanged, §7.4).
- No mid-stream failover or re-routing (cannot preserve a response once bytes were sent).
- No per-request "cheapest provider" switching inside a conversation — that is exactly what destroys prompt caches. Provider choice for a new conversation can later be score-based (expected cost including cache hit odds × margin) using the metrics above, but stickiness always wins once a conversation is bound.

### 7.7 Playground (in-dashboard, billed, no API-key secret needed)

- The Playground is a multi-turn chat UI served by the web app at `app.<domain>/playground`. It never exposes or stores API key secrets, so it cannot call the public API with the user's key.
- **Flow:** browser → web app (`POST /app/playground/stream`, session-authenticated + CSRF) → gateway internal endpoint (`POST /internal/v1/chat/completions`, bound to `127.0.0.1`) with an HMAC-signed assertion header: `X-Ostium-Internal: v1;<unix_ts>;<user_id>;<hex_signature>` signed with `OSTIUM_INTERNAL_SECRET` (shared env on the same host). The gateway rejects non-loopback callers, bad signatures, timestamps older than 30 s, and rate-limits per user (e.g. RPM + 1–2 concurrent streams).
- The gateway then runs the **exact same pipeline** as a public request: catalog lookup, effective-`max_tokens` clamp, balance hold (`api_key_id NULL`, `source='playground'`), weighted routing + cache affinity (keyed by user_id + model + session fingerprint), streaming with keep-alives, usage parsing, settlement, `usage_events.source='playground'`. Playground spend counts in the same wallet, usage graphs and billing history (filterable as "Playground").
- **UI:** model picker with your prices/context, system prompt, multi-turn messages, temperature, `max_tokens`, streaming toggle; shows estimated maximum cost/hold before sending and the actual input / cached / output tokens + cost after each reply; 402/429/upstream errors shown inline. Conversation state stays in the browser (no server-side prompt storage by default).
- **Balance & previous records:** the Playground header shows the live available/reserved balance and the estimated maximum cost before sending; after settlement it refreshes to the new balance and shows the actual tokens/cost. Every Playground reply is a normal `usage_events` row (`source='playground'`), so previous Playground calls are listed in the Usage log and Billing ledger with the same detail as API calls (filter source = Playground). Chat transcripts stay in the browser localStorage per device with a clear-history control; nothing prompt-related is stored server-side by default (an opt-in server-side transcript store is out of MVP scope because it would contradict the privacy page).
- `/internal/*` endpoints are never exposed through the public proxy; see §8.

---

## 8. Security, privacy, abuse

- **Passwords:** Argon2id (tuned params). **Sessions:** random 256-bit tokens, hashed in DB, HttpOnly/Secure/SameSite=Lax cookies, rotation on login, idle+absolute expiry, logout everywhere.
- **API keys:** `sk-ost-` + 32 bytes random base62/hex; store SHA-256 hash + prefix; show once; last-used timestamp; constant-time compare not needed for hash lookup.
- **Admin:** role checked server-side; staff TOTP 2FA; recommend admin console on separate hostname or behind Cloudflare Access/IP allowlist; separate session lifetime; all admin mutations in `admin_audit_log`.
- **Bulk email / content / theme / blog safety:** broadcasts are admin-only + 2FA + audited, rate-limited through a queue, always include an unsubscribe link, honour `email_suppressions`, and skip unverified/bounced addresses (anti-spam compliance). Markdown rendering for content pages/broadcasts/blog strips raw HTML/script/iframe; blog slugs are validated kebab-case and cover images restricted to https URLs; theme input accepts validated hex colors only (no arbitrary CSS/JS). Blog is admin-only to write/publish, audited, with no comments/third-party trackers.
- **Secrets:** env file `0600` or systemd `EnvironmentFile`; `OSTIUM_ENCRYPTION_KEY` for provider keys; `OSTIUM_INTERNAL_SECRET` for web→gateway loopback assertions (Playground); DB backup encryption; never log keys, tokens, Authorization headers, or prompt content. Loopback-only `/internal/*` routes reject non-local peers and signed timestamps older than 30 s.
- **TLS:** Caddy/nginx terminates TLS; HSTS; force HTTPS. Gateway bound to loopback/local only; public via reverse proxy. SSE: proxy buffering off, long read timeouts, compression off (or careful).
- **Privacy:** default **metadata-only** logging (`usage_events` has no prompt/response text); no content stored for cache; error messages sanitized before returning/logging; no upstream provider identity in user-facing output.
- **Input limits:** JSON body ≤ 8 MB; nested depth limit; header size limit; `max_tokens` cap; request timeout; max concurrent streams per key; signup/login rate limits + captcha/Turnstile if abused; trial credit anti-farming (email verification, IP/device heuristics, small amount).
- **SSRF:** providers/base URLs editable by admin only; validate URL scheme (https/http) and optionally block link-local/metadata addresses; test connection endpoint restricted.
- **Dependencies:** `cargo audit`/`cargo deny` in CI; pinned lockfile; minimal dependency set.
- **Backups:** Litestream to private bucket; DB file/dir permissions `0700`/`0600`; encryption at rest if host provider supports it. Export files live outside the web root with random names, are admin-only, expire after 24 h, and never contain password hashes, API-key hashes, provider key ciphertext or plaintext secrets — except the explicit **full backup bundle** (admin-only 2FA, audited, auto-expiring download, clearly marked sensitive) and the passphrase-encrypted secrets pack.
- **Import safety:** imports are admin-only + 2FA + audited; uploaded bundles are size/depth limited (zip-bomb safe), schema/version validated, previewed with a dry-run diff, applied in transactions, and preceded by an automatic DB snapshot that supports rollback. User bundles can never be uploaded by users (export-only for them). Secrets are accepted only inside passphrase-encrypted packs; unencrypted bundles with embedded provider keys are rejected.
- **Privacy claims vs code:** the published `/privacy` wording (no prompt/completion storage, metadata only, no KYC, no ad/trackers, no data sale) is enforced by defaults (`content_logging_enabled=false`, no response cache, no third-party analytics, retention job) and checked in the M3 release checklist.

---

## 9. Rate limits, abuse & quotas

- **Per-key:** RPM (requests/min), TPM (tokens/min, post-hoc tracked; approximate pre-check via estimate), max concurrent streams, optional monthly/lifetime spend cap, optional model allowlist, optional expiry.
- **Per-user:** global concurrency cap + daily spend velocity alerts (M4).
- **Per-IP (public/auth pages):** signup/login/reset rate limits; gateway 429 with `Retry-After` and OpenAI/Anthropic-shaped errors.
- Implemented in-memory per gateway process for v1 (single node); counters persist only as audit metadata. Move to Redis/Valkey when scaling to multiple gateway nodes.
- Enforcement order (cheap → expensive): auth → key status/limits → model lookup → rate limit → balance hold → upstream.

---

## 10. Operations & deployment (single host, v1)

```
Internet ──▶ Caddy (443, TLS) ──┬─▶ <domain>/app.<domain> → web process  (:3001, loopback)
                                └─▶ api.<domain>/v1/*     → gateway      (:3000, loopback)
                                           │
                                           ├─▶ SQLite file (WAL)  /var/lib/ostium/ostium.db
                                           └─▶ upstream providers (HTTPS)
Litestream ──▶ object storage (S3/B2/R2)  ← continuous WAL replication + snapshots
```

- **Host:** Linux VPS with local SSD, 2–4 vCPU / 4–8 GB RAM is plenty for launch; 2 vCPU/2 GB works for low traffic. Ubuntu/Debian.
- **Processes:** systemd units `ostium-web`, `ostium-gateway`, `litestream` with `Restart=always`, dedicated `ostium` user, env files `0600`. Docker Compose optional if preferred.
- **Caddy config essentials:** reverse_proxy to both processes; `flush_interval -1` for SSE on api host; `read_timeout`/`write_timeout` generous for long streams; request body size cap; security headers for web; `encode zstd gzip` **not** on api host streaming.
- **SQLite pragmas at open:** `journal_mode=WAL`, `synchronous=FULL`, `busy_timeout=5000`, `foreign_keys=ON`, `wal_autocheckpoint=1000`, `temp_store=MEMORY`.
- **Writer actor:** single dedicated connection/thread for writes; bounded channel; failures logged + retried idempotently (hold/settle APIs return error to request handler so it can fail closed).
- **Graceful shutdown:** stop accepting; drain active streams up to configurable timeout; flush writer queue; close DB.
- **Migrations:** checked-in SQL migrations; run by a `migrate` subcommand at deploy; `VACUUM INTO` backup before migrating; backward-compatible rollout (expand/contract) once live.
- **Observability:** `tracing` structured logs (JSON to stderr/journald), request IDs, no secrets; `/metrics` (Prometheus text) on internal port with counters: requests by model/status, tokens, charge/cost/margin, hold failures, upstream errors/latency, stream counts, DB write latency. Alerts (healthchecks/Uptime Kuma): process down, 5xx rate, upstream error rate, DB disk > 80%, Litestream replication lag, signup failures, low balance rejects spike.
- **Backups & DR:** Litestream continuous (RPO seconds); nightly snapshot; documented restore runbook; quarterly restore drill. Single host = single point of failure; acceptable for alpha, not for paid launch with SLA claims — keep expectations clear until multi-node/Postgres.
- **Data growth & retention:** nightly rollup into `usage_daily`; prune raw `usage_events` older than `usage_retention_days` (default 90); ledger, top-ups and audit log are financial records and are kept long-term. Deleted users are anonymized in metadata but their financial rows remain. Monitor DB size and VACUUM/checkpoint health.
- **Encryption key lifecycle:** `OSTIUM_ENCRYPTION_KEY` encrypts provider API keys at rest with versioned ciphertext; keep a copy in a password manager/secure offline backup outside the host (losing it means provider keys must be re-entered, DB is otherwise unusable for upstream calls). Support a rotate/re-encrypt maintenance command.
- **Email deliverability:** dedicated sending subdomain, SPF + DKIM + DMARC configured; handle bounces/complaints; transactional emails (verification, reset, low balance, receipts, critical service notices) and admin-approved bulk broadcasts share the provider; bounce/complaint webhooks feed `email_suppressions`.
- **Status & communication:** public status page or at least a `/status` note, incident runbook, staff alert destination (email/Telegram); advance notice to users for price changes and model deprecations (e.g. 7 days) via dashboard banner/email.
- **SLO targets (v1):** gateway added latency p50 < 5 ms / p95 < 25 ms (excluding upstream and client); zero double-charges; no lost top-ups; RTO < 30 min from Litestream restore.

---

## 11. Testing & verification

- **Unit tests:** money math (nano-USD, i128), usage parsing (OpenAI/Anthropic variants, cached/cache-write/reasoning, missing usage), token estimator, pricing resolution, hold formula, API-key hashing, password hashing, error mapping.
- **Store tests (in-memory/temp SQLite):** migrations up/down, repository CRUD, transactions.
- **Ledger invariants (property/randomized):** `available + reserved == SUM(ledger_entries)`, `reserved == SUM(active holds amounts)` (per user), no negative reserved, idempotent settlement, concurrent holds never overspend (spawn N tasks against small balance), sweep of expired holds.
- **Integration tests with mock upstreams** (port existing mock patterns): OpenAI + Anthropic non-stream/stream, tool calls, cached-token usage, failover before/after first byte, client disconnect mid-stream, upstream timeout/500/malformed usage, 402 insufficient balance, rate-limit 429, key revoked/disabled, model mapping/weights distribution.
- **Translation conformance:** Anthropic SSE event sequence, tool_use/tool_result mapping, usage mapping.
- **User dashboard & Playground tests:** SQL aggregations for input / cached / cache-write / output / reasoning breakdown, cache-hit % and cache-savings money, hourly/daily buckets and per-model/per-key grouping match seeded events; CSV export columns; Playground HMAC auth accepts valid loopback assertions and rejects tampered/expired/non-loopback requests; playground calls bill the user with `source='playground'`, `api_key_id NULL`, and show up in usage filters.
- **Cache affinity tests:** same session/fingerprint sticks across turns; concurrent first requests bind to the same target; weighted rendezvous distribution matches weights across many affinity keys; sliding TTL renewal and expiry; failover re-binds to the successful fallback; disabled target invalidates binding; missing hints fall back to no-affinity weighted routing.
- **Load tests:** gateway throughput/latency under concurrent streams; hold/settlement write throughput with writer actor; long-running stream memory profile.
- **Security checks:** authz tests (user cannot access admin/other users' data), CSRF, session fixation, key hash-only storage, SSRF base URL validation, secret leakage grep in logs/responses, `cargo audit`.
- **`/v1/models` pricing tests:** public list works without a key (and requires one when `public_models_endpoint=false`); each object's `pricing`/`pricing_per_million` strings match the current `model_prices` (e.g. 140 nano/token → `"0.00000014"` / `"0.14"`, 2 → `"0.000000002"` / `"0.002"`); disabled/hidden models excluded and order follows `sort_order,id`; no upstream provider id/cost/margin appears anywhere in the payload; `/v1/models/<slug>` matches the list entry; `ETag`/`If-None-Match` returns 304; price change bumps ETag immediately; requests are not billed.
- **Auto price sync & percentage markup tests:** parsing upstream `/models` pricing formats (RedPill/OpenRouter/Relace per-token strings, per-million strings, LiteLLM `*_cost_per_token`); `cost_source='manual'` rows preserved during sync; exact basis-point markup math (`140` nano + `20%` → `168` nano); multi-target `'max'` vs `'weighted'` basis; missing-cost guard never overwrites a non-zero public price with `$0`; unchanged upstream prices do not append duplicate `model_prices` rows or bump `catalog_version`; upstream price change appends `model_prices(source='auto_markup')` and immediately updates `/v1/models`.
- **Import/export tests:** config bundle round-trip into a fresh DB reproduces providers/provider_models/models/prices/targets/settings/theme/pages/blog; merge upserts by natural keys without deleting unrelated rows; replace_config keeps users/wallets/ledger; dry-run counts match applied counts; API keys/secrets absent from default bundle; encrypted secrets pack round-trips with the right passphrase and fails with a wrong one; per-user bundle import is idempotent (re-run adds no duplicate ledger/usage), preserves balances via audited adjustments, and cannot be triggered by a non-admin; malformed/oversized/unknown-version bundles rejected atomically; pre-import snapshot restore works; every import writes `import_jobs` + audit.
- **Blog tests:** draft posts hidden from public routes/RSS/sitemap; publish makes `/blog/<slug>` visible and included in RSS/sitemap; scheduled post stays hidden until its time then becomes visible; slug uniqueness/validation; Markdown sanitizer strips script/iframe/event handlers in blog bodies; archived/deleted posts disappear from listing/feeds; only admin/maintainer-permitted staff can mutate blog (permission test).
- **Bulk email / theme / export tests:** campaign audience selection only targets verified+non-suppressed recipients, unsubscribe link honored, queue rate-limit and cancel; theme palette validation rejects non-hex/injection payloads, presets apply; Markdown sanitizer strips script/iframe/event handlers; export redaction (no password hashes, API-key hashes, provider secrets) and expiry; user self-export is scoped to own rows.
- **Staff role & credit-edit tests:** permission matrix per role (user / maintainer / admin) on every sensitive route (role changes and system settings are admin-only); promotion/demotion, session invalidation on role change, last-admin guard; admin credit add/subtract/set-balance produce exactly one balanced ledger entry with reason + audit row; hold release; user-notes and audit-log access rules.
- **Backup/restore test:** Litestream restore to temp dir and boot services against it.
- **Shadow billing rollout:** deploy with charging computed + logged but **not deducted** for a day; reconcile against upstream dashboards manually; then enable live holds/deduction.
- CI (`.github/workflows/ci.yml` rewrite): fmt, clippy `-D warnings`, `cargo test`, `cargo audit`; release workflow builds `ostium-web`/`ostium-gateway` archives with checksums on `v*` tags.

---

## 12. Legal & compliance checklist

- **Upstream reseller terms (blocker):** confirm each provider permits reselling/shared API access to your users (Relace, Tokens.bd, etc.); keep a written record. Add new providers only after reviewing their terms.
- **Publish policies** on the landing site: Terms of Service, Acceptable Use Policy, Privacy Policy, Refund Policy, contact/support.
- **Data:** metadata-only logging default; state retention periods; account deletion; no training on user prompts; upstream data processing noted in privacy policy.
- **Consumer disclosures:** prices per 1M tokens, cached pricing, that usage is estimated when upstream omits usage, that balances are prepaid, expiry of promo credits, no cash refunds policy.
- **Payments (later):** stablecoin top-ups — decide chain/token (e.g. USDC on Base/Polygon/Ethereum), one deposit address per user or shared address + unique memo/reference, confirmation depth, credit at USD 1:1 (stablecoin depeg policy), idempotent tx hash crediting, reorg handling, manual review threshold, accounting records. Check local tax/KYC obligations before enabling crypto sales. Stripe/card optional later.
- **License:** project remains PolyForm Noncommercial 1.0.0; commercial operation by the licensor is permitted. Decide CLA before accepting outside code contributions.
- **Business identity:** legal entity/name, contact address and support email must exist before publishing ToS/Privacy/Refund pages; check local tax/VAT/bookkeeping obligations for digital services and crypto receipts.
- **Stablecoin treasury & custody:** use a dedicated treasury wallet (hardware wallet or multisig) separate from the hot server; the server only needs a watch-only address/indexer API. Define confirmation depth (e.g. 6–12 blocks or chain-finality equivalent), reorg handling, minimum deposit, a depeg/USD-1:1 crediting policy, a manual-review threshold for large deposits, and a testnet rehearsal before mainnet. Crypto payments are irreversible — the refund policy must say so; support goodwill credits via audited adjustments.
- **Abuse & takedown:** publish an abuse/DMCA contact and process for illegal content; reserve the right to suspend accounts; log staff actions in the audit log.
- **Privacy operations:** document retention (raw usage metadata 90 days by default, financial records longer), user data export/delete flow, staff access policy, and that prompts are sent to upstream providers for processing (name the categories of subprocessors in the privacy policy).
- **Privacy page content:** plain-language `/privacy` stating no prompt/completion storage, metadata-only collection, no KYC/identity verification, no ad/tracker cookies, no data sale, upstream processing, self-service export/delete; wording must stay truthful to the code (it says what minimal data *is* kept, not "nothing is collected").
- **Bulk email compliance:** only verified opted-in-capable recipients, unsubscribe link + suppression list, physical sender identity/address in footer, provider bounce/complaint handling (CAN-SPAM/GDPR-style rules); admin-only with 2FA + audit; no marketing to unverified addresses.
- **User exports:** self-service "Export my data" plus admin dataset exports follow data-portability expectations; exports audited and auto-expired.
- **Imports & encrypted backups:** full backup bundles and secrets packs contain sensitive data — store encrypted at rest, restrict to admin + 2FA, delete after retention, never commit; customer data imported into another instance keeps the same privacy/retention promises; passphrase loss for the secrets pack is unrecoverable by design (document it).

---

## 13. Milestones & acceptance criteria

| Milestone | Scope | Done when |
|---|---|---|
| **M0 — Sign-off** | Confirm §14 decisions; host/domain ready; upstream resale terms checked | Decisions recorded in this doc |
| **M1 — Foundation, accounts, catalog, shadow gateway** | Rust workspace; SQLite migrations + store/writer actor; web: signup/login/sessions/email-token flows (SMTP or dev log), user API keys (hashed), roles `user`/`maintainer`/`admin` with seeded first admin, admin-only promotion/demotion + last-admin guard, admin providers + provider_models + models + targets + prices + **automatic provider price check & percentage markup (§6.8)**; gateway: key auth, catalog snapshot, weighted routing/failover with **cache-affinity sticky sessions (§7.6)**, OpenAI `/v1/chat/completions` (JSON+SSE), **public `/v1/models` + `/v1/models/<slug>` with RedPill-style pricing fields (§3.1)**, usage parsing & `usage_events` incl. cached tokens & affinity status, **shadow charges (logged, not deducted)** | Mock-upstream integration tests pass (incl. affinity sticky/fallback/TTL and auto-markup sync); real Relace call works through gateway and a multi-turn conversation hits upstream cached tokens while staying on one provider; admin can add provider & public model & prices (manual or auto-markup from upstream `/models`); unauthenticated `GET /v1/models` returns the priced catalog with no upstream provider info; maintainer can operate but cannot change roles/settings; admin can promote a user to maintainer/admin; user can create key and see requests in dashboard |
| **M2 — Wallets, live billing, Anthropic API** | Holds/settlement/ledger/top-up (manual credit), 402/effective-max_tokens clamp, low-balance UX; Anthropic `/v1/messages` + `count_tokens` with streaming tools; **user post-login overview with token breakdown (input/cached/cache-write/output) and usage graphs**, full usage log + CSV, **billed Playground** (§7.7), billing page; admin revenue/cost/margin dashboard, users list/detail, credit editing via audited ledger adjustments (incl. set-balance), ledger/holds/usage explorers, provider cost/margin views; price/sell margin warnings; invariant/property tests; shadow→live cutover | Concurrency/ledger tests pass; streaming + non-streaming billing exact on mock & real upstream incl. cached tokens; no negative surprises in reconciliation; Anthropic smoke tests + real Relace tool-stream works; user dashboard graphs/breakdown match seeded usage; Playground streams a real reply and appears billed as `source='playground'` |
| **M3 — Onboarding, docs, blog, pages, appearance, hardening** | Public landing + `/docs` with SDK/Claude Code/OpenCode snippets & pricing table; **public blog** (`/blog`, `/blog/<slug>`, tags, RSS, sitemap, latest-on-landing) with **admin blog editor** (Markdown, drafts, scheduling, featured, cover URL, SEO); **Privacy/Terms/AUP/Refund/About content pages (admin Markdown editor, sanitized)**; **admin Appearance: theme presets + custom palette**; **admin data exports** (datasets, filters, CSV/ZIP, audited, expiring) + **user "Export my data"**; email verification/reset + low-balance email; rate limits (RPM/TPM/concurrency), signup/login throttles, trial credit, vouchers; admin audit-log UI/export, system settings, banner/announcements, user notes; staff TOTP 2FA; Litestream + restore drill; `/metrics` + basic alerts; graceful shutdown/drain | New user can sign up, verify, get trial credit, create key, call a model, see billing; `/privacy` published and true to code (no prompt storage, no KYC); admin publishes a blog post that appears at `/blog/<slug>` + RSS + sitemap and schedules another for later; admin changes theme and sees it live on landing/user app/blog; admin exports a dataset (no secrets) and user exports own data; docs tested by copying snippets; restore drill documented |
| **M4 — Top-ups, payments, bulk email, import/export center** | Voucher redemption polish; **admin bulk email broadcasts** (compose/preview/test, audiences, queue + rate-limited worker, unsubscribe + suppression, delivery stats/cancel); **Import/Export center** (config bundle export/import, encrypted secrets pack, per-user bundles, full backup bundle, dry-run, merge/replace modes, pre-import snapshot + rollback, `import_jobs`); stablecoin deposit watcher (chain/indexer, confirmations, idempotent `tx_hash`, admin review queue) or Stripe; invoices/receipts (basic); staff access hardening (admin host allowlist/Access, 2FA audit) | Config bundle round-trips into a fresh DB; dry-run matches applied counts; per-user bundle re-import is idempotent; secrets pack fails with wrong passphrase; snapshot restore works; testnet stablecoin deposit credits once; admin sends test broadcast, unsubscribe suppresses future sends, delivery log matches; audit covers money + email + import ops |
| **M5 — Scale path (when needed)** | Postgres migration; Redis/Valkey for holds/rate limits; second gateway node behind LB; read replicas/aggregates; price sync worker; load tests at target concurrency | Two gateway nodes settle atomically; measured latency/throughput at target load; documented runbooks |

---

## 14. Decisions — signed off (2026-12-29)

| # | Decision | Recommendation | Status |
|---|---|---|---|
| 1 | Auth methods for MVP | Email + password (Argon2id), email verification + reset via SMTP/Resend; OAuth (GitHub/Google) later | ✅ confirmed |
| 2 | Email delivery provider for verification/reset | Resend or any SMTP (configurable); dev mode logs links | ✅ confirmed |
| 3 | Frontend approach | Server-rendered Askama + HTMX + small vanilla JS (Rust everywhere, no SPA build); Leptos SPA only if needed later | ✅ confirmed |
| 4 | Public model naming | Friendly slugs (`deepseek-v4.1-flash`) mapped via `model_targets` to upstream IDs; allow slug equal to upstream ID if desired | ✅ confirmed |
| 5 | Insufficient balance / max_tokens policy | Clamp effective `max_tokens` to what available balance covers (after prompt estimate + 16-token floor); 402 only if prompt + floor can't be covered. See §6.5 | ✅ confirmed |
| 6 | Trial credit & min top-up | e.g. $0.25–$1 trial for verified emails; min top-up configurable; USD only | ✅ confirmed |
| 7 | Gateway response cache | Remove entirely for MVP; price provider-side cached tokens only | ✅ confirmed |
| 8 | Content logging | Metadata only by default; no prompt/response storage | ✅ confirmed |
| 9 | Payments at launch | Manual admin credits + voucher codes first; stablecoin watcher next (chain/token TBD: USDC on Base?) | ✅ confirmed |
| 10 | Price entry units | Admin enters USD per 1M tokens (input/output/cached input/cache write); stored nano-USD/token; provider cost sync from `/models` where available, manual override | ✅ confirmed |
| 11 | C prototype disposition | Keep `v0.1.0-alpha` tag as legacy C; replace `main` tree with Rust workspace at M1; C sources removed from `main` to avoid confusion (`src/`, `web/`, `tools/`, `tests/smoke_test.py`, `bench/` retired) | ✅ done |
| 12 | Hosting & domains | Single Linux VPS (e.g. 2–4 vCPU, 4–8 GB, local SSD) + Caddy + systemd + Litestream; `api.<domain>`, `app.<domain>`, `<domain>` | ✅ confirmed |
| 13 | Admin access model | Same users table with `role` in user/maintainer/admin; admin console behind separate hostname/Access/IP allowlist; TOTP 2FA for staff | ✅ confirmed |
| 14 | Cache-affinity / sticky routing | Conversation-scoped sticky routing (§7.6): key = api_key + model + session fingerprint (explicit session header → `prompt_cache_key`/`user`/`metadata.user_id` → hash of system + first user message + tool names), sliding idle TTL 3600 s, weighted rendezvous for new bindings, re-bind on fallback, affinity metrics in admin | ✅ confirmed (recommended design) |
| 15 | Staff roles & admin control | Three roles: `user`, `maintainer` (day-to-day ops: users/credits/notes, providers, catalog/pricing, targets, vouchers/top-ups, usage, affinity clear), `admin` (everything + promote/demote staff + global settings + audit export). Credits edited only as audited ledger adjustments (including "set balance to X"). Last-admin guard. Staff TOTP 2FA. See §4.3–4.4 | ✅ confirmed |
| 16 | Usage retention & rollups | Nightly `usage_daily` aggregates kept indefinitely; raw `usage_events` pruned after 90 days (`usage_retention_days`); financial tables (ledger, top-ups, audit) permanent; deleted users anonymized in metadata | ✅ confirmed |
| 17 | Stablecoin rail & treasury | Chain/token to confirm (e.g. USDC on Base); one deposit address per user (or memo/reference); watch-only indexer + confirmations + unique tx hash; separate hardware/multisig treasury; manual review above threshold; testnet first | ✅ confirmed |
| 18 | Playground auth & billing | Web→gateway loopback-only internal endpoint with HMAC assertion (`OSTIUM_INTERNAL_SECRET`); same pipeline, holds and model prices as API; billed to user's wallet with `source='playground'`, `api_key_id NULL`; live balance shown; previous Playground calls visible in usage/billing; chat transcripts browser-only. **Confirmed scope: Playground bills tokens/cost from the user's wallet and users see balance + previous records** | ✅ confirmed (as requested) |
| 19 | Admin bulk email | Admin-only; verified + non-suppressed recipients; audience filters; queue + rate-limited worker via SMTP/Resend; unsubscribe link + suppression list; delivery log/stats; audited; 2FA | ✅ confirmed |
| 20 | Website theme & content pages | Admin Appearance: presets (brutalist default) + custom palette (validated hex colors → CSS variables), live preview; legal/content pages edited as sanitized Markdown with revisions/publish toggle | ✅ confirmed |
| 21 | Privacy page wording & no KYC | Publish `/privacy` stating: no prompt/message/completion storage, metadata-only (email, hashed credentials, usage/cost, timestamps, security IP), no KYC/identity verification, no ad/tracker cookies, no data sale, upstream processing disclosed, self-service export/delete. Accurate wording (not "zero data collected") | ✅ confirmed (required; worded accurately) |
| 22 | Public blog | Server-rendered blog at `/blog`, `/blog/<slug>`, `/blog/tag/<tag>`, RSS + sitemap, latest posts on landing; admin-only Markdown editor with live preview, drafts, scheduling, tags, featured, cover image URL, SEO fields, aggregate view count; sanitized rendering; no comments, no third-party trackers; optional future: guest posts/authors, image uploads, newsletter | ✅ confirmed |
| 23 | Export/import everything | Admin Import/Export center: versioned `ostium.config.v1` JSON config bundle (provider keys excluded by default; optional Argon2id+AES-GCM secrets pack), per-user bundles (export all or one; admin-only import; idempotent; balances via audited ledger adjustments; users export-only), full backup bundle, `dry_run` preview, `merge` / `replace_config` / `restore_full` modes, automatic pre-import DB snapshot + rollback, `import_jobs` + audit; admin-only + 2FA; SQLite/Litestream remains primary disaster-recovery | ☐ confirm |
| 24 | Priced public `/v1/models` (RedPill-style) | `GET /v1/models` + `/v1/models/<slug>` return OpenAI list plus rich metadata and **your selling prices** in `pricing` (USD per token strings: `prompt`, `completion`, `input_cache_read`, `input_cache_write`) and `pricing_per_million`; public by default (rate-limited, toggleable); never exposes upstream providers/costs/margins; ETag caching; same snapshot powers Models page/Playground/docs. See §3.1 | ✅ confirmed (requested; fields as specified) |
| 25 | Automatic provider price check + 50% & fixed-point (`in`/`out`/`cached`) markup | Optional background + on-demand upstream `/models` price sync (`auto_price_sync_enabled`, `auto_price_sync_interval_sec`, `default_markup_bps` default `5000` = `50%`, plus `default_fixed_{input,output,cached_input,cache_write}_nano`) and per-model `auto_markup_enabled` + `markup_bps` + per-bucket `fixed_markup_*_nano` + `auto_price_basis` (`max` default across active targets for margin safety, or `weighted`); exact integer `cost * (1 + pct) + fixed` math, missing-cost guard, deduplicated `model_prices(source='auto_markup')` history + immediate `catalog_version`/`ETag` bump. See §6.8 | ✅ confirmed (requested) |

---

## 15. Risks & mitigations

| Risk | Mitigation |
|---|---|
| Upstream ToS forbids resale / shared key use | Verify in writing before launch; keep providers swappable via `model_targets` |
| Billing bug over/under-charges users | Integer nano-USD, snapshot rates, ledger invariants, shadow billing, reconciliation, idempotent settlement |
| Under-hold / overdraft on long outputs | Conservative hold (max_tokens + prompt buffer), shortfall policy, block-on-negative, alerts |
| SQLite single point of failure / corruption | WAL + FULL sync, Litestream continuous backup, restore drills, snapshots before migrations, disk monitoring |
| SQLite write contention at growth | Writer actor, short transactions, batch usage inserts if needed; Postgres migration path |
| Trial credit farming / stolen API keys | Email verification, small trial, rate limits, key hashing + prefix, revoke, anomaly alerts |
| Prompt privacy incident | No content logging default, redaction in errors/logs, no response cache |
| Provider outage / rate limits | Multi-target routing, weighted failover before first byte, cooldowns, admin alerts |
| Price changes by upstream shrink margin | Price sync, sell<cost warnings, price snapshot & margin reporting |
| Stablecoin payment fraud/reorg/volatility | Confirmations, unique tx hash, manual review threshold, USD 1:1 credit policy, testnet rehearsal |
| Scope creep (teams, OAuth, batch, fine-tunes) | Explicit non-goals for v1; revisit after M3 |

---

## 16. Relationship to the existing C prototype

- The C code (tag `v0.1.0-alpha`) validated the gateway core: HTTP server, libcurl upstream, weighted routing/failover, Anthropic↔OpenAI translation, tests. It has been **replaced** on `main` by the Rust workspace at M1, and the legacy C sources were **removed from `main`** (`src/`, `web/`, `tools/`, `tests/smoke_test.py`, `bench/`) to avoid confusion; history and the `v0.1.0-alpha` tag remain as reference.
- Behavioral-spec coverage lives in Rust `crates/*` unit tests, `crates/gateway/tests/e2e_gateway.rs` (gateway + auto-markup end-to-end), and Python `webapp/tests/` (control plane, security, gateway limits, Anthropic compatibility, docs).
- **Removed from the product:** gateway-side response cache, raw upstream provider headers to users, admin-only single-tier auth, the existing `sk-gw-` keys and admin token (new user/API-key system replaces them).
- README, CHANGELOG, SECURITY, setup guide (`docs/SETUP.md`), CI, release workflow and Makefile are Rust-native; `docs/banner` keeps the Ostium branding.

---

*End of plan — approved 2026-12-29. Implementation begins at M1.*
