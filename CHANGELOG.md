# Changelog

All notable changes to Ostium are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [Semantic Versioning](https://semver.org/).

## [0.2.0-alpha.0] - 2026-12-31

Rust Gateway + Python Webapp — first alpha release combining the Rust data-plane gateway with the Python FastAPI control plane, feature-rich admin console, Anthropic API compatibility, auto-markup pricing and encrypted API-key management.

### Added

- **Dark brutalist UI theme + persisted light/white mode toggle** — warm charcoal default with cream typography and amber/orange accents, plus a header Dark/Light switch stored in `localStorage` (high-contrast cream paper light mode). Buttons stay dark with amber text in both themes.
- **Reimagined intuitive navigation & admin UX** — unified workspace sidebar for Dashboard/Billing/Account/Admin; admin sidebar grouped by workflow (Overview, Catalog & Pricing, Access & Billing, System) with URL-hash deep links (`/admin#payments`, `/admin#settings`) that survive refresh; Quick Actions on admin Overview; grouped settings cards with toggle cards; dashboard key creation simplified with collapsible Advanced limits & allowlist; clearer labels, hints and empty states throughout.
- **Editable API-key names & 2-decimal spend display** — key creation form now sits above the created-key/setup panels with an editable default name (`Key 1`, `Key 2`, …); users can rename keys later via inline **✎ Rename** (`POST /api/keys/{id}/rename`); spend columns use at least 2 decimal places (`$0.00`, `$1.50`) while preserving extra precision for tiny costs.
- **Automated update script (`update_and_restart.sh`)** — server helper for Git deployments: preflight clean-tree/fetch check, systemd/run.sh stop, DB+`.enc_key` backup to `data/backups/<timestamp>/`, fast-forward pull, pip deps, conditional Rust rebuild only when `crates/`/Cargo/`migrations/` changed (copies binary to `./ostium-gateway`), health-checked restart, failure recovery attempt; flags `--rebuild`, `--clean-target`, `--no-pull`, `--skip-backup`, `--branch`, `--service`, `--no-restart`. Included in release archive and documented in `docs/DEPLOYMENT.md`.
- **Site-name branding now flows into `/v1/models` `owned_by`** — Rust catalog snapshot reads `settings.site_name` and brands public model objects accordingly (default `ostium`); changing Site name in Admin reprices/rebumps catalog version and updates `/v1/models` after gateway snapshot refresh.
- **Shadow billing visibility on dashboard** — when `shadow_billing_enabled=true` (default), usage is metered/priced but wallet balance/lifetime spend/key spend do not move; authenticated pages now show a big red top warning bar explaining how admins switch to live billing (`Admin → Settings → Accounts & Gateway Behavior → Shadow billing`). Live mode deducts wallet and writes `ledger_entries(kind='usage')` per request.
- **Admin user password reset + live wallet balance UI** — Users table has a **Password** action (`POST /admin/api/users/{id}/password`) that sets a new Argon2id password with required audit reason, revokes all target sessions and audits without storing the password; user dashboard/account/billing poll `/api/me` every 8s (and on tab focus) so admin credit changes update balances live, while gateway billing already reads wallets directly from SQLite per request.
- **Editable public model slug in Admin** — Edit Model now exposes the client-facing `slug` / model ID; renames validate characters/uniqueness, bump `catalog_version`, keep prices/targets/branding intact, migrate API-key `allowed_models` allowlists to the new slug, and audit old/new slug.
- **Permanent public-model delete in Admin** — Public Models table now has a danger **Delete** button (`POST /admin/api/models/{id}/delete`) that removes the model + price history/targets/affinity/access/markup toggles/branding in one transaction while keeping historical usage events; **Hide/Publish** remains for temporary unpublishing.
- **Antseed seller deployment guide** — added [`docs/ANTSEED.md`](docs/ANTSEED.md): full AWS setup for selling via Antseed using the local Ostium gateway (`Quantflow` provider, service/pricing config, env file with own identity key, Base ETH registration, AWS Security Group UDP 6881 + TCP 6882, host firewall, systemd unit/drop-in with nvm PATH + HOME fixing `status=127`, `publicAddress`, doctor/external reachability and troubleshooting).
- **Deployment & file-retention guide** — added [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md): server deployment from GitHub release archive or Git, required runtime files (`migrations/`, gateway binary, webapp, `.env`, data), systemd/Caddy/firewall setup, **Cloudflare Tunnel public access** (dashboard token + config file, DNS, HTTPS cookies, admin domain/API host, SSE/WAF/cache notes, troubleshooting), moving existing DB + `.enc_key`, updates/rollback, and a keep-vs-delete matrix.
- **Compact token counts** — context/max-output values formatted as `128K` / `1.05M`, card price labels stay on one line (Input/Output/Cached per 1M).
- **Homepage model grid/table views with vendor logos** — available models render as beautiful logo cards or a compact table (persisted Grid/Table toggle), with price buckets, context/output chips, copy-model-ID and connect actions; `/models` uses the same logos and searchable cards.
- **Dedicated Models, Login & Signup pages** — top-level `/models` searchable priced catalog; separate `/login` and `/signup` pages; landing page simplified to a concise hero with a macOS-style curl terminal and a compact model preview; globally larger, more readable typography.
- **Post-key-creation setup + single-page harness docs** — creating an API key reveals the configured API host and ready-to-copy setup snippets with harness buttons (curl, Claude Code, Codex, OpenCode); `/docs` is one sequential setup page with harness jump/select buttons, model picker and optional API-key input that fills every copyable snippet.
- **Dynamic modern setup docs** — harness buttons (Claude Code, Codex CLI, OpenCode, Cursor, Cline, Aider, Kilo Code, Roo Code, Continue, Zed, Crush, OpenAI/Anthropic Python SDKs, TypeScript/Node.js, cURL) switch the config snippet instantly; API key + model selectors update snippets live; "Create a new key for X" fills the new secret into the key field; per-harness docs links.
- **Admin-configurable contact page (`/contact`)** — enable/disable, title, intro text, support email, response-time note, help/discord/X/GitHub links editable from Admin Settings (`migrations/0009_contact.sql`).
- **Per-model custom icons & vendor labels** — admins can set a model logo URL/data URL and vendor display name in Add/Edit Public Model; shown on the homepage grid/table, `/models`, and admin Public Models table (`migrations/0010_model_branding.sql`). Built-in local vendor logo badges included as automatic fallbacks.
- **Admin branding, logo & color theme + configurable domain/API host** — Settings now controls site name, logo image URL/data URL, logo mark, default Dark/Light theme, accent color, site domain/IP, public web URL and public gateway URL/API host (migrations `0007_site_urls.sql` + `0008_branding.sql`); branding flows into header, footer, titles, docs snippets, key setup and crypto callbacks.
- **User usage & spend charts** — dashboard bar charts for spend and tokens (input / cache hit / output) with range switching for Today, Yesterday, Week (last 7 days), Month (last 30 days), Year (last 12 months) and Last 6 months. Backed by `GET /api/usage/stats` (UTC zero-filled hourly/daily/monthly buckets + per-model breakdown).
- **Account & security page (`/account`)** — users change their own password (verifies current password, Argon2id hash, revokes other sessions) and manage active devices / sign out other sessions without admin help.
- **Restricted / hidden models for specific users** — per-model `visibility` (`public`/`restricted`) + user allowlist (`model_access` table, Admin Public Models → Access). Rust gateway filters `/v1/models`, hides restricted models from `/v1/models/{slug}` and chat for non-allowed users (404, no leakage), and Python landing/docs filter by signed-in user; staff retain testing access.
- **Global rate-limit controls** — `rate_limits_enabled` master switch and `default_rpm_limit` / `default_tpm_limit` / `default_max_concurrent` defaults in Settings; per-key overrides still win. User and admin key creation now exposes RPM, TPM, concurrency, spend cap and model allowlist.
- **Crypto payment gateway + billing page (`/billing`)** — admin-configurable crypto top-ups with `manual` wallet flow (payout address, user tx-hash submission, admin confirm) or `nowpayments` hosted checkout + signed IPN webhook (`POST /webhooks/crypto/nowpayments`). Invoices, receipts, wallet transactions, `/admin` Payments tab, encrypted API key/webhook secret at rest, and idempotent ledger crediting (`crypto_invoice:<ref>`); migration `0006_access_billing_and_limits.sql`.
- **Profit breakdown in Admin Overview** — per-model and per-provider tables/API showing provider cost (what you pay), revenue (what users paid), profit, and margin % from snapshotted usage events (`GET /admin/api/overview` → `profit_by_model` / `profit_by_provider`).
- **Independent percentage + fixed-point markup toggles** — global settings `percentage_markup_enabled` / `fixed_markup_enabled` and per-model toggles in `model_markup_toggles` (migration `0004_markup_toggles.sql`), both configurable from admin UI/API with immediate repricing.
- **Scheduled auto price sync** — choose `interval` (N seconds) or `daily` sync at a selected `HH:MM` UTC time via `auto_price_sync_mode` / `auto_price_sync_time`; gateway background worker runs once per UTC day at that time.
- **Load Balancing admin tab** — per-model provider selection, weights/priority editing, effective load share %, target removal, sticky-session explanation, and persisted affinity binding summary (`GET /admin/api/routing/affinity`).
- **Auto-link slug-matching models** — public models whose slug matches a synced upstream model ID now auto-link at weight 100 (on creation, provider sync, or manual cost update) and reprice immediately, fixing `$0` prices on `/v1/models`.
- **Anthropic Messages API compatibility in the Rust gateway** — `POST /v1/messages` with JSON + Anthropic SSE streaming (`message_start`, `content_block_start`, `content_block_delta` `text_delta`/`input_json_delta`, `content_block_stop`, `message_delta`, `message_stop`, `event: ping` keep-alives), system/multimodal/`tool_use`/`tool_result`/tools/tool_choice translation, `x-api-key` auth, Anthropic error envelope, and shared routing/failover/metering; plus free `POST /v1/messages/count_tokens`.
- **`/docs` Connect & Setup Guide page** — user-facing snippets for curl, OpenAI Python/Node SDKs, Anthropic SDK, Claude Code, OpenAI Codex CLI and OpenCode with copy buttons, dynamic public model picker, gateway base URL, and live pricing table.
- **Expanded documentation set** — new `docs/ARCHITECTURE.md`, `docs/ADMIN_GUIDE.md`, `docs/API_REFERENCE.md`, `docs/OPERATIONS.md`, `docs/TESTING.md` alongside updated SETUP, WEBAPP_TRANSITION, AGENTS, SECURITY and README.
- **Extended test suites** — Anthropic gateway e2e, API-key RPM/TPM/concurrency enforcement, security headers/cookies/rate-limit/CSRF/RBAC edge tests, docs link/page tests, Rust Anthropic/limit unit tests.

- **Rust gateway workspace (`ostium-core`, `ostium-store`, `ostium-gateway`) + Python control plane (`webapp/`)** — decoupled processes sharing one SQLite WAL database (`migrations/0001_initial.sql`, `0002_control_plane.sql`) so control-plane restarts never drop active SSE streams.
- **Automatic provider price check + 50% percentage & fixed-point (`in`/`out`/`cached`) markup** — background worker (`auto_price_sync_enabled`, `auto_price_sync_interval_sec`) and on-demand Admin sync (`POST /admin/api/providers/{id}/sync`, `POST /admin/api/pricing/sync-all`) fetch `GET {provider.base_url}/models`, extract RedPill/OpenRouter/Relace/LiteLLM pricing into exact nano-USD rates, preserve manual overrides, and compute public selling prices via `cost * (1 + markup%) + fixed_addon` (`50%` default + per-bucket fixed USD/1M add-ons for Input, Output, and Cached Input) with `max`/`weighted` multi-provider basis and a missing-cost `$0` safety guard.
- **RedPill-style priced public catalog (`GET /v1/models` & `GET /v1/models/{*slug}`)** — exposes selling prices in `pricing` (USD/token) and `pricing_per_million` (USD/1M), supports `ETag` / `If-None-Match` (`304 Not Modified`), and never leaks upstream provider names, costs, or margins.
- **Relace modality-array price parsing** — parses `input_modalities[].pricing[]` / `output_modalities[].pricing[]` (`prompt`, `cached_prompt`, `completion`) plus `max_context_length` / `max_length` metadata from live Relace `/models` responses, and adds `/admin` target-linking controls so synced upstream models can be attached to public models from the browser.
- **Conversation-scoped cache-affinity sticky routing** — pins multi-turn conversations (`X-Ostium-Session` → `prompt_cache_key`/`user`/`metadata.user_id` → canonical prefix hash) using Weighted Rendezvous Hashing so upstream prompt caches stay warm, and re-binds on pre-first-byte failover.
- **Accounts, RBAC (`user` / `maintainer` / `admin`), wallets & audit log** — Argon2id password hashing, `HttpOnly` cookie sessions + `X-CSRF-Token` validation, SHA-256 hashed `sk-ost-…` user API keys, AES-256-GCM encrypted provider keys (`OSTIUM_ENCRYPTION_KEY`), last-active-admin demotion guard, append-only `ledger_entries` & `admin_audit_log`, and shadow/live usage metering.
- **Agent & contributor documentation** — added [`AGENTS.md`](AGENTS.md) and updated [`docs/PLAN.md`](docs/PLAN.md), [`README.md`](README.md), and [`SECURITY.md`](SECURITY.md).

- **User dashboard API-key lifecycle** — encrypted copy-later storage (`api_key_secrets`), owner-only reveal/copy, resumable **Pause / Resume**, permanent **Delete**, and legacy hash-only key recovery via **Link Existing Secret** (SHA-256 verification) or **Replace with Copyable Key**.
- **One-command boot script (`./run.sh`)** — starts/stops/restarts/checks both services against the shared DB, auto-creates `data/.enc_key`, loads optional `.env`, logs to `data/logs/`, waits for both `/health` endpoints and prints URLs/credentials.
- **SQLite WAL capacity benchmark** — `benchmarks/db_bench.py` (multi-process executor, reservoir latency sampling, read/write/gateway/settlement/mixed modes) and [`docs/DB_BENCHMARK.md`](docs/DB_BENCHMARK.md): ~291k reads/s, ~27.7k shadow usage writes/s, ~16.2k live settlement tx/s, ~7k ops/s realistic gateway mix on the test host.
- **Visual documentation** — refreshed brutalist banner (`docs/banner.svg` / `docs/banner.png`), screenshots of landing, dashboard, `/docs` and every admin tab in [`docs/SCREENSHOTS.md`](docs/SCREENSHOTS.md), embedded in README and admin guide.

### Changed

- **Control plane moved to Python (FastAPI + Jinja2)** — `crates/web` (Rust Axum HTML/API server) replaced by `webapp/ostium_web` (Python) while `ostium-gateway` remains Rust for high-throughput SSE/JSON proxying. Both share the same SQLite WAL DB, migrations, AES-256-GCM provider-key format, Argon2id password hashes, API-key/session hashing, integer nano-USD invariants, and auto-markup formula. See [`docs/WEBAPP_TRANSITION.md`](docs/WEBAPP_TRANSITION.md).
- **Feature-rich admin console**: all-user management (credits add/subtract/set-exact-balance, role changes with last-admin guard, suspend/activate, edit email, internal notes), global API-key management (RPM/TPM/concurrency limits, spend caps, model allowlists, expiry, revoke), provider CRUD + live connectivity health tests (persisted in `provider_health`), upstream cost editing, per-model metadata/markup/manual-price/target routing/visibility/cache-affinity clearing, full global settings, JSON config export (optional admin provider-secrets export) and import with `dry_run` preview, `merge`, and `replace_config`, plus complete audit log.
- **New additive migration** `migrations/0002_control_plane.sql` (`provider_health`, `user_notes`).
- **Gateway per-key limit enforcement** — the Rust gateway now enforces admin-configured API-key `rpm_limit`, `tpm_limit`, and `max_concurrent` (plus existing spend cap/allowlist/expiry), returning OpenAI-shaped `429 rate_limit_exceeded` responses.
- **Security hardening** — SSRF/redirect protection and extra-header validation for provider sync/tests, atomic set-balance ledger adjustment, CSRF-protected logout, byte-validated config imports (booleans/money/markup bounds), secret-free export by default, trusted-proxy IP rate limiting, and hardened admin UI forms.
- **CI, release workflow and Makefile** run Rust fmt/clippy/tests plus Python `pytest` end-to-end tests against the built Rust gateway; release archives ship `ostium-gateway` + `webapp/` instead of the Rust `ostium-web` binary.

### Removed (vs `v0.1.0-alpha` C prototype)

- Removed gateway-side response caching (privacy & billing safety; provider-side cached tokens are metered and priced instead) and removed `X-Gateway-Provider` header from public responses.
- Removed the legacy C prototype sources and tooling from `main` (`src/`, `web/`, `tools/`, `tests/smoke_test.py`, `bench/`, and old C dashboard screenshots) to avoid confusion with the Rust workspace; the C implementation remains available only in the `v0.1.0-alpha` git tag.
- Switched `Makefile`, `.github/workflows/ci.yml`, and `.github/workflows/release.yml` from the C build/smoke test to the Rust workspace (`cargo fmt --check`, `cargo clippy -- -D warnings`, `cargo test --workspace`, and release builds of `ostium-gateway`; later superseded by the Rust gateway + Python webapp CI/release pipeline).

## [0.1.0-alpha] - 2026-12-28

First public alpha release. APIs, configuration fields and the on-disk storage format may change before 1.0.

### Added

- **OpenAI-compatible API** — `POST /v1/chat/completions`, generic `POST /v1/*` forwarding (completions, embeddings, responses, …), `GET /v1/models`, JSON and SSE streaming pass-through, `GET /health`.
- **Anthropic Messages API compatibility** — `POST /v1/messages` with JSON and SSE streaming, text/image content blocks, `tool_use` / `tool_result`, `tools` / `tool_choice`, and `POST /v1/messages/count_tokens`. Accepts `x-api-key` or `Authorization: Bearer`.
- **Multiple providers** — add, edit, enable/disable and delete OpenAI-compatible upstreams with model IDs or glob patterns (`*`, `deepseek-ai/*`), masked API keys and a connection test endpoint.
- **Percentage load balancing** — per-provider weights (0–100), normalized per requested model among eligible enabled providers.
- **Automatic failover** — retries on the next eligible provider for transport errors and 401/402/403/404/408/409/425/429/5xx, including streaming requests before the first byte is sent.
- **Exact-match response cache** — SHA-256 over the canonicalized JSON request, TTL, LRU eviction, size limit, per-entry browsing and deletion, clear-all, `X-No-Cache: 1` bypass and `X-Gateway-Cache: HIT / MISS / BYPASS` headers.
- **Gateway API keys** — create, reveal/copy, enable/disable and delete `sk-gw-…` keys with per-key request, cache and token counters.
- **Observability** — counters for requests, errors, unauthorized calls, upstream calls and failures, failovers, cache lifecycle, prompt/completion/total tokens, estimated-usage events, cached tokens saved, bytes, latency, and 60 one-minute buckets. Aggregated globally, per provider, per key and per model; persisted across restarts and resettable from the UI.
- **Embedded brutalist web dashboard** — Overview with 60-minute traffic chart and provider/model tables, Providers, API Keys, Cache, Playground (streaming supported) and Settings. No external JS/CSS/CDN assets.
- **Single binary, minimal dependencies** — C11, pthreads, hand-written HTTP/1.1 server, JSON parser/canonical serializer and SHA-256; libcurl loaded at runtime via `dlopen` (no curl/OpenSSL development headers needed).
- **Persistence** — providers, keys, settings, counters and cache stored in `data/` as JSON with atomic writes and `0600` permissions.
- **Seeded Relace provider** — `https://models.relace.ai/v1` with nine models, enabled on first run when `RELACE_API_KEY` is set (otherwise seeded disabled until configured in the UI).
- **Testing and CI** — 77-check end-to-end smoke suite with mock upstreams, GitHub Actions CI workflow, and a tag-triggered release workflow that builds, tests, packages and publishes binaries with SHA-256 checksums.
- **Benchmarks** — load generator, mock upstream and methodology notes (≈19.8k cache-hit req/s on 64 clients; ≈30k req/s with four parallel generators on a 12-vCPU machine).
- **Documentation** — README with banner, screenshots, architecture diagram, API guides (OpenAI, Anthropic, Claude Code, OpenCode), admin API reference, configuration, benchmarks, security notes and license summary.

### Security

- No provider keys or admin tokens are compiled into the binary or committed to the repository.
- Provider keys are masked in admin API responses; runtime data is git-ignored.
- Upstream TLS verification is enabled; dynamic output is escaped in the UI.

### Known limitations

- Streaming responses are never cached, and cache matching is exact (no semantic cache).
- Requests must use `Content-Length`; chunked request bodies receive `411`.
- The Anthropic layer skips thinking/document blocks, batches and prompt-caching breakpoints; `count_tokens` returns an estimate.
- Thread-per-connection with no thread pool or connection cap; one gateway process per data directory.
- Admin UI/API is served over plain HTTP and must sit behind TLS if exposed beyond localhost.
- Distributed under the **PolyForm Noncommercial License 1.0.0** — commercial use is not permitted.

[Unreleased]: https://github.com/nawaz0x1/Ostium/compare/v0.2.0-alpha.0...HEAD
[0.2.0-alpha.0]: https://github.com/nawaz0x1/Ostium/releases/tag/v0.2.0-alpha.0
[0.1.0-alpha]: https://github.com/nawaz0x1/Ostium/releases/tag/v0.1.0-alpha
