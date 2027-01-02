# Ostium Architecture — How Everything Works Now

This document describes the current implementation (**Rust gateway + Python control plane**, `0.2.0-alpha.0`), the design choices behind it, and the exact code paths a future agent or operator needs to understand. For product specification see [`PLAN.md`](PLAN.md); for the migration rationale see [`WEBAPP_TRANSITION.md`](WEBAPP_TRANSITION.md); for step-by-step setup see [`SETUP.md`](SETUP.md).

---

## 1. Process Topology & Design Choices

Ostium is **two independent deployable processes sharing one SQLite WAL database**:

```text
                          ┌──────────────────────────────────────────────┐
 Browser / SDK / curl     │  ostium-web  (Python 3.11+)                  │
 ───────────────────────▶ │  FastAPI + Jinja2 + vanilla JS · :3001       │
                           │  control plane: auth, dashboard, admin       │
                           └──────────────────────┬───────────────────────┘
                                                  │ reads/writes
                                                  ▼
                                    data/ostium.db (SQLite WAL, full sync)
                                                  ▲
                                                  │ reads/writes usage,
                           ┌──────────────────────┴───────────────────────┐
 Client API traffic       │  ostium-gateway (Rust, Axum/Tokio) · :3000   │
 ───────────────────────▶ │  data plane: /v1/models, /v1/chat/completions │
                           │  SSE streaming, affinity, failover, metering │
                           └──────────────────────┬───────────────────────┘
                                                  │ HTTPS (pooled reqwest)
                                                  ▼
                                      Upstream LLM providers
```

### Why two languages?

| Choice | Rationale |
|---|---|
| **Gateway in Rust** | Hot path with long-lived SSE streams, per-token latency sensitivity, concurrent JSON/SSE proxying, memory safety under load. Rust/Axum/Tokio + pooled `reqwest` gives predictable latency and low memory overhead; the background `/models` price-sync loop also lives here and shares the same parser/store as the web app. |
| **Control plane in Python** | Low-QPS human-facing workload (logins, dashboards, admin CRUD, config JSON). FastAPI + Jinja2 gives much faster UI iteration and a mature ecosystem for templates, validation and admin workflows. Python is not on the inference hot path. |
| **Separate processes** | Restarting/redeploying the web app never drops live SSE streams on the gateway. The web app can run multiple Uvicorn workers while the gateway remains one binary. |
| **One SQLite WAL DB** | Simple single-host deployment, transactional ledger, WAL allows concurrent readers while writes serialize via `BEGIN IMMEDIATE`. Rust `sqlx` and Python `sqlite3` share the exact schema in `migrations/`. |
| **No gateway response cache** | Removing response caching avoids privacy risk (storing prompts/completions) and billing surprises. Provider-side prompt caching is preserved and priced via cached-input/cache-write buckets instead. |
| **Integer nano-USD everywhere** | `1 USD = 1_000_000_000 nano-USD`; zero floating-point drift in charges, balances, margins and markups. Python uses arbitrary-precision `int`; Rust uses `i64` in SQLite and `i128` intermediates. |
| **No prompt/content logging by default** | Only token counts, rate snapshots, latency, status, and keyed affinity hashes are persisted. Public responses never expose upstream provider slugs, base URLs, costs, or margins. |
| **Sticky cache-affinity routing** | Provider prompt caches are prefix-based per provider/account. Conversation-scoped bindings keep multi-turn sessions on one target via weighted rendezvous hashing, saving up to 50× input cost when upstream caches hit. |
| **Billing default** | Fresh DBs default to live billing (`shadow_billing_enabled=false`). Shadow mode is an explicit admin opt-in recording `usage_events` (`shadow_billed=1`) without wallet debits. Live mode reserves an atomic hold pre-request, enforces spend caps, settles in a `BEGIN IMMEDIATE` transaction, and preserves the wallet/ledger invariant. |

---

## 2. Code Map

| Path | Purpose |
|---|---|
| `crates/core/src/money.rs` | Nano-USD parsing/formatting, RedPill rate strings, basis points/percentage parsing. |
| `crates/core/src/pricing.rs` | Settlement math, hold planning, upstream `/models` parsing (RedPill/OpenRouter/Relace modality arrays/LiteLLM), hybrid percentage + fixed-point auto-markup. |
| `crates/core/src/usage.rs` | OpenAI/Anthropic usage parsing, SSE stream accumulator, token estimation. |
| `crates/core/src/affinity.rs` | Session fingerprinting and deterministic weighted rendezvous routing. |
| `crates/core/src/catalog.rs` | RedPill-style public model representation, pricing strings and ETag builder (zero provider leakage). |
| `crates/core/src/anthropic.rs` | Anthropic Messages request/response/SSE translation, stop_reason/usage mapping, and free `count_tokens` estimate. |
| `crates/store/src/lib.rs` | SQLite pool/WAL, schema introspection, RBAC + last-admin guard, wallet/ledger adjustments, provider sync + transactional auto-repricing, catalog snapshot loader, usage queries. |
| `crates/store/src/crypto.rs` | AES-256-GCM provider-key encryption, Argon2id password hashes, API-key/session-token generation. |
| `crates/store/src/models.rs` | Typed domain records and runtime catalog snapshot structures. |
| `crates/gateway/src/state.rs` | Immutable `CatalogSnapshot` hot-swap, API-key cache, affinity hot map, cooldowns, RPM/TPM/concurrency limiters, target ordering. |
| `crates/gateway/src/routes.rs` | `GET /health`, `GET /v1/models`, `GET /v1/models/{slug}`, `POST /v1/chat/completions` (OpenAI JSON + SSE), `POST /v1/messages` + `POST /v1/messages/count_tokens` (Anthropic compatibility), failover and metering. |
| `crates/gateway/src/sync.rs` | Upstream `/models` HTTP fetcher and auto-sync worker used by gateway + web app. |
| `webapp/ostium_web/config.py` | Environment configuration (`OSTIUM_*`), bind parsing, migration directory resolution. |
| `webapp/ostium_web/crypto.py` | Byte-compatible Python port of Rust crypto (AES-GCM blob, Argon2id PHC, key derivation). |
| `webapp/ostium_web/money.py` / `pricing.py` | Byte-compatible money and pricing/auto-markup parsers. |
| `webapp/ostium_web/db.py` | SQLite connection pragmas, shared-memory support, `BEGIN IMMEDIATE` transaction helper, migrations. |
| `webapp/ostium_web/store.py` | Python SQLite repository: auth, users/roles, credits/ledger, API keys, providers/models/targets/prices, sync/reprice, provider health, notes, config export/import, usage/admin reads. |
| `webapp/ostium_web/auth.py` | Session/CSRF cookies, RBAC helpers, login/signup rate limiter, client IP resolution. |
| `webapp/ostium_web/routes.py` | FastAPI app factory, security middleware, exception mapping, all page (`/`, `/app`, `/docs`, `/admin`) + JSON API routes. |
| `webapp/ostium_web/sync.py` | HTTP provider sync/test with SSRF guard, header validation, health persistence. |
| `webapp/ostium_web/templates/` + `static/` | Landing, user dashboard, full-featured admin control room, brutalist CSS, vanilla JS helpers. |
| `migrations/0001_initial.sql` | Shared core schema + default settings. |
| `migrations/0002_control_plane.sql` | `provider_health`, `user_notes` tables for the Python control plane. |
| `webapp/tests/` | pytest unit, security, admin API, gateway e2e and limit-enforcement suites. |

---

## 3. Gateway Request Lifecycle (`POST /v1/chat/completions`)

Implemented in `crates/gateway/src/routes.rs`:

1. **Request ID + auth**: extract `Authorization: Bearer sk-ost-…` (or `x-api-key`), hash with SHA-256, look up in SQLite via a 15-second in-memory key cache. Rejects missing/revoked/disabled/expired keys and non-active users.
2. **Per-key limits**: RPM (per-minute counter), TPM (estimated prompt tokens pre-check per-minute counter), and `max_concurrent` (RAII in-memory slot guard held across the whole request/stream). Limit violations return OpenAI-shaped `429 rate_limit_exceeded` with `X-Ostium-Request-Id`.
3. **Request validation**: 8 MB body cap, JSON object validation, required `model`, key `allowed_models` allowlist, lifetime `spend_limit_nano`.
4. **Catalog snapshot**: clone current immutable `CatalogSnapshot` (`Arc`) so sell/cost rates are frozen for the request even if prices update mid-stream. Background task polls `settings.catalog_version` every 2 s and hot-swaps.
5. **Model resolution**: lookup enabled public model slug → `sell_rates` + ordered targets. Empty targets → `503 no_healthy_provider`.
6. **Live balance pre-check** (when `shadow_billing_enabled=false`): estimate prompt tokens, plan a hold, clamp `max_tokens` to affordable output tokens down to `min_output_floor`; insufficient balance → `402 insufficient_balance`.
7. **Routing & sticky affinity** (`state.rs`): extract session fingerprint from `X-Ostium-Session`/`X-Session-Id` → `prompt_cache_key`/`user`/`metadata.user_id` → canonical hash of `(system, first user message, tool names)`. If a valid binding exists, route there (`affinity_status=hit`); otherwise deterministic weighted rendezvous hashing over active targets (`new`). Bindings renew sliding TTL (`affinity_ttl_sec`, default 3600 s) and explicit/protocol hints persist in `routing_affinities`.
8. **Upstream call & failover**: rewrite `model` to `upstream_model_id`, add `stream_options.include_usage` for streaming when provider supports it, call `{base_url}/chat/completions` with provider key + custom headers. Retryable transport errors / `401,402,403,404,408,409,425,429,5xx` try the next target; `429`/`5xx` mark a 20 s cooldown. Failover is only allowed before the first byte reaches the client. Non-retryable `400/422` relay upstream body without billing. On fallback success, affinity re-binds to the fallback target (`fallback`).
9. **Response**: non-stream returns upstream JSON; stream pipes SSE chunks with backpressure and `: keepalive\n\n` every 15 s. Public headers: `X-Ostium-Request-Id`, `X-Ostium-Model`, `X-Ostium-Latency-Ms`. No upstream provider identifiers or costs are exposed.
10. **Metering/settlement**: parse usage from JSON or SSE final chunk (`cached_tokens` split from prompt tokens, reasoning tokens inside output); estimate from bytes when missing (`estimated=1`). Compute `charge_nano`, `cost_nano`, `margin_nano` with exact integers and insert a `usage_events` row (rates snapshotted). In live mode, apply wallet settlement/ledger entry; shadow mode records `shadow_billed=1` without deducting.

### Anthropic-compatible endpoints (`POST /v1/messages`, `/v1/messages/count_tokens`)

`handle_messages` parses the Anthropic request, validates `model`/`messages`, and uses
`crates/core/src/anthropic.rs::anthropic_to_openai` to translate `system`, multimodal content blocks
(text/image), assistant `tool_use`, user `tool_result`, `tools`/`tool_choice`, stop sequences,
`max_tokens`, temperature/top_p and stream flag into the OpenAI body. It then calls the **same**
`proxy_chat` pipeline (auth via `x-api-key` or Bearer, RPM/TPM/concurrency limits, catalog pricing,
live hold clamp, cache affinity, failover, metering) with `ApiFormat::Anthropic`:
- Non-stream responses are converted by `openai_to_anthropic` into an Anthropic `message`
  (`content` text/tool_use blocks, mapped `stop_reason`, usage split with
  `cache_read_input_tokens` when cached tokens exist).
- Streaming pipes upstream OpenAI SSE chunks through `AnthropicSseTranslator`, emitting
  `message_start` immediately, then `content_block_start`/`content_block_delta`
  (`text_delta`/`input_json_delta`)/`content_block_stop`, `message_delta` (final usage + stop
  reason), `message_stop`; idle keep-alives use `event: ping` frames instead of SSE comments.
- Errors use Anthropic envelope `{"type":"error","error":{"type","message"}}` with status mapping.
- `POST /v1/messages/count_tokens` authenticates the key, validates the body and returns a free
  `{"input_tokens": N}` estimate (no upstream call, no balance hold, no usage event).

`GET /v1/models` & `/v1/models/{slug}`

Served directly from the in-memory snapshot (`crates/core/src/catalog.rs`):
- RedPill-style fields plus `pricing` (USD/token strings) and `pricing_per_million` (USD/1M strings).
- Public by default (`settings.public_models_endpoint=true`); when false, requires a valid API key.
- `ETag` derived from `catalog_version`; `If-None-Match` → `304 Not Modified`; `Cache-Control: public, max-age=60`.
- Only enabled models ordered by `sort_order,id`; zero upstream provider/cost/margin leakage.

---

## 4. Pricing & Automatic Provider Price Sync

Shared model between Rust (`crates/core/src/pricing.rs`, `crates/store/src/lib.rs`, `crates/gateway/src/sync.rs`) and Python (`webapp/ostium_web/{pricing,store,sync}.py`):

1. **Fetch** `GET {provider.base_url}/models` using decrypted provider key + `extra_headers`. Python blocks redirects and link-local/metadata SSRF targets; Rust validates configured URLs/headers.
2. **Parse** all supported formats into nano-USD/token:
   - RedPill/OpenRouter `pricing.{prompt,completion,input_cache_read,input_cache_write}`
   - Relace `input_modalities[].pricing[]` / `output_modalities[].pricing[]` (`prompt`, `cached_prompt`, `completion`) plus `max_context_length`/`max_length`
   - `pricing_per_million.*`
   - LiteLLM `input_cost_per_token`, etc.
3. **Upsert `provider_models`** preserving `cost_source='manual'` overrides unless `force_overwrite_manual`.
4. **Auto-markup** for each `models.auto_markup_enabled=1` model with active targets:
   ```text
   basis_cost = per-bucket max (default 'max') or weighted average ('weighted')
   sell_nano  = round_half_up(basis_cost * (10_000 + markup_bps) / 10_000) + fixed_nano
   ```
   `markup_bps` defaults globally to `5000` (50%); fixed add-ons default globally/override per bucket (`input`, `output`, `cached_input`, `cache_write`). If active targets report `$0` input+output, repricing is skipped (`missing_upstream_cost`) rather than zeroing live prices.
5. **Dedupe**: append `model_prices(source='auto_markup', markup_bps, fixed_*_nano)` and bump `catalog_version` only when at least one bucket changed. Snapshotting preserves historical prices for usage reconciliation.
6. **Independent toggles**: global `percentage_markup_enabled` / `fixed_markup_enabled` and per-model `model_markup_toggles(percentage_enabled, fixed_enabled)`. Disabled percentage uses 0 bps; disabled fixed uses zero add-ons. Changing toggles reprices immediately.
7. **Auto-link**: public models with no targets whose slug matches an enabled `provider_models.upstream_model_id` (case-insensitive) auto-attach at weight 100 when created, synced, or manually cost-updated; auto-markup then prices them so `/v1/models` never stays `$0` for a matching upstream model.
8. **Triggers**: admin sync button/API, Python sync-all, gateway background loop when `auto_price_sync_enabled=true` in `interval` mode (every `interval_sec` ≥60 s) or `daily` mode (once per UTC day at `auto_price_sync_time` `HH:MM`), linking/editing targets, editing model auto-markup, or updating global markup defaults/toggles.

---

## 5. Python Control Plane Architecture

- **App factory** (`routes.create_app`): opens/migrates shared SQLite (`db.Database`), constructs `Store`, seeds initial admin if env vars set, mounts templates/static, registers security middleware (CSP, `X-Frame-Options`, `nosniff`, referrer policy, Permissions-Policy, HSTS on HTTPS/secure cookies, `Cache-Control: no-store` for non-static responses, ASGI 2 MB body cap including chunked) and exception handlers mapping `WebError`/`StoreError` to `{"error": "..."}`.
- **Auth** (`auth.py`): `ostium_session` cookie is `HttpOnly; SameSite=Lax; Secure` when configured; DB stores only SHA-256 token hash. `ostium_csrf` cookie is JS-readable; every session-authenticated mutation requires `X-CSRF-Token` matching `sessions.csrf_token_hash` (including logout). RBAC helpers: `require_user`, `require_staff` (`maintainer`/`admin`), `require_admin`. Last-active-admin guard is enforced inside store transactions on demotion/status change.
- **RBAC boundaries**:
  - `maintainer`: providers, price sync/tests, provider models, public models/pricing/targets, user credits, notes, non-admin user status/email, API keys. Cannot change roles, admin accounts, global settings, or import config.
  - `admin`: everything, including role changes, admin accounts, global settings, config import and provider-secrets export.
- **Money/ledger invariant**: every wallet change and matching `ledger_entries` row + audit entry happen in the same `BEGIN IMMEDIATE` transaction. `set_balance` computes the delta atomically inside the transaction. Trial credit at signup is an idempotent `promo` ledger entry.
- **Templates**: server-rendered Jinja2 with autoescape; admin data embedded as escaped JSON (`tojson`) and DOM-built modal fields (no untrusted HTML injection). Vanilla JS helper `apiPost` sends CSRF headers.
- **Sync/test** (`sync.py`): shared HTTP helpers; provider health stored in `provider_health` and shown in the admin console.

---

## 6. Database & Concurrency Model

- `OSTIUM_DATABASE_URL` default `sqlite://data/ostium.db`.
- Pragmas: `journal_mode=WAL` (file DB), `synchronous=FULL`, `busy_timeout=5000/15000`, `foreign_keys=ON`, `temp_store=MEMORY`.
- Writes use short `BEGIN IMMEDIATE` transactions; Python opens a connection per operation (`isolation_level=None`) and never holds one across long I/O. FastAPI routes are synchronous (`def`), so blocking SQLite/crypto/HTTP work runs in the threadpool, never blocking the event loop.
- Migrations are **single-sourced** in `migrations/`; Rust `sqlx::migrate!` embeds them at build time, Python `Database.initialize()` executes all `*.sql` idempotently.
- Core tables: `users`, `sessions`, `email_tokens`, `api_keys`, `wallets`, `holds`, `ledger_entries`, `providers`, `provider_models`, `models`, `model_prices`, `model_targets`, `routing_affinities`, `usage_events`, `usage_daily`, `admin_audit_log`, `settings`, plus control-plane `provider_health`, `user_notes`.

---

## 7. Security Model

- **Secrets**: `OSTIUM_ENCRYPTION_KEY` derivation: 64-hex → 32-byte base64 → SHA-256(`"ostium-enc-key-v1:" + trimmed`). Provider key blob `[0x01][12-byte nonce][ciphertext+tag]`; dev fallback warns and must never be used in production.
- **Credentials**: Argon2id PHC password hashes; raw `sk-ost-` keys shown once and only SHA-256 hash + prefix stored; session/email tokens stored hashed.
- **Web protections**: CSRF on all session mutations, HttpOnly/SameSite/Secure cookies, last-admin guard, session invalidation on role/email/status change, login/signup per-IP rate limiting (trusted proxy handling), validation/caps on money/markup imports, SSRF-safe provider sync/tests, secret-free export default, admin-only secrets export/import, audit log for every mutation.
- **Gateway**: loopback bind behind Caddy, 8 MB request cap, provider identity scrubbing, per-key limits, no content logging.

---

## 8. Known Scope / Current Limitations (M1 + Admin Depth)

- Data plane implements OpenAI `/v1/chat/completions` plus Anthropic `/v1/messages` and `/v1/messages/count_tokens` (JSON + SSE text/tool translation) plus priced `/v1/models`. Billed Playground, full live hold settlement sweep, TOTP 2FA, SMTP delivery/password reset, blog/content CMS, vouchers/stablecoin, bulk email, full user backup restore remain M2–M5 (`docs/PLAN.md`).
- Limits/cooldowns/affinity hot maps are per gateway process (in-memory); SQLite is single-host. Horizontal scaling path: Postgres + Redis/Valkey + multiple gateways (M5).
- `shadow_billing_enabled` defaults to false (live billing) on fresh DBs; admins may explicitly opt into shadow mode for reconciliation testing. Live billing uses atomic `holds` (`available → reserved`), spend-cap checks on existing active holds, `BEGIN IMMEDIATE` settlement transactions, capped charges (no negative wallets), and a periodic expired-hold sweep.
