# Ostium — Agent & Contributor Architecture Guide

> **Starting a new session or switching agents?** Read [`docs/HANDOFF.md`](docs/HANDOFF.md) first — it records the current feature set, local/AWS deployment state, manual update steps, known gotchas and invariants. This file defines the architecture rules that must not be broken.

> **Start here!** This guide explains how the Rust workspace is organized, the core financial/security invariants that must never be broken, how automatic provider price checking + percentage markup works, and where upcoming M2–M5 milestones plug in.
> - Step-by-step local & production setup guide: [`docs/SETUP.md`](docs/SETUP.md)
> - Full product & milestone specification: [`docs/PLAN.md`](docs/PLAN.md)

---

## 1. Workspace Layout & Crate Boundaries

Ostium is split into **two independent deployable processes** sharing one SQLite WAL database (`docs/PLAN.md` §2.1–2.4): a Rust data-plane binary (`ostium-gateway`) and a Python control-plane webapp (`ostium-web`) so control-plane restarts never drop active SSE inference streams:

| Path | Crate | Role |
|---|---|---|
| `crates/core` | `ostium-core` | Pure, IO-free domain logic: integer nano-USD money (`money.rs`), settlement/holds/upstream `/models` price extraction & percentage auto-markup (`pricing.rs`), OpenAI/Anthropic/SSE usage parsing (`usage.rs`), cache-affinity fingerprinting & weighted rendezvous hashing (`affinity.rs`), RedPill-style `/v1/models` serialization (`catalog.rs`), and Anthropic Messages request/response/SSE translation + count_tokens (`anthropic.rs`). **Keep free of DB/HTTP runtime dependencies.** |
| `crates/store` | `ostium-store` | SQLite WAL connection pool, embedded migrations (`migrations/`), single-writer lock serialization, AES-256-GCM provider key encryption & Argon2id password hashing (`crypto.rs`), typed domain records (`models.rs`), RBAC + last-admin guard, wallet/ledger invariants, and transactional provider price sync + auto-markup repricing (`lib.rs`). |
| `crates/gateway` | `ostium-gateway` | Data-plane Axum server (`api.<domain>`, default `:3000`): API-key auth cache, immutable `CatalogSnapshot` hot-swap, `GET /v1/models` + `/v1/models/{*slug}` with `ETag`/`304` (authenticated responses filter per-key allowlists + restricted-model user access), `POST /v1/chat/completions` (OpenAI JSON + SSE, `: keepalive`), `POST /v1/messages` + `POST /v1/messages/count_tokens` (Anthropic compatibility via `proxy_chat`/`ApiFormat`), RPM/TPM/max-concurrency limits (per-key override → global default → unlimited, master switch), pre-first-byte failover, sticky cache-affinity routing (`state.rs`, `routes.rs`), and background provider `/models` price sync worker (`sync.rs`). |
| `webapp/` | `ostium-web` | Python FastAPI + Jinja2 control-plane server (`<domain>` & `app.<domain>`, default `:3001`): SQLite repository (`store.py`), crypto/money/pricing parity modules, cookie sessions + CSRF + RBAC (`auth.py`), dark brutalist UI (`templates/`/`static/`), user dashboard usage charts + `/account` password/session management + `/billing` crypto top-ups; full-featured admin console (users/credits/roles/status/notes, all API-key limits + global rate-limit defaults, restricted model access allowlists, provider health/edit/delete, upstream costs, per-model percentage+fixed markup/manual prices/targets, crypto payment gateway settings + invoices, settings, JSON config export/import, audit log) in `routes.py`, `payments.py` + `templates/`/`static/`. `pytest` suite in `webapp/tests/`. |
| `migrations/` | Shared SQL migrations | `0001_initial.sql` — portable SQLite DDL & seeded default `settings`; `0002_control_plane.sql` — `provider_health` + `user_notes`; `0003_sync_schedule.sql` — scheduled auto-sync settings; `0004_markup_toggles.sql` — `model_markup_toggles` + global percentage/fixed toggle settings; `0005_api_key_secrets.sql` — AES-256-GCM encrypted copy of user API keys for owner copy/reveal later; `0006_access_billing_and_limits.sql` — `model_visibility`/`model_access` restricted model allowlists, `crypto_invoices`/`crypto_webhook_events` + crypto settings and global rate-limit defaults; `0007_site_urls.sql` — admin-configurable domain/API host/public URLs; `0008_branding.sql` — site name, logo, default theme and accent color; `0009_contact.sql` — admin-configurable contact page content/channels; `0010_model_branding.sql` — per-model custom icon/logo URL + vendor label. Both Rust `sqlx::migrate!` and Python `db.py` apply them idempotently. |

---

## 2. Critical Invariants (Read Before Editing!)

### 2.1 Exact Integer Money & Basis-Point Markup (Zero Floats)
- **Nano-USD everywhere**: `1 USD = 1_000_000_000 nano-USD` (`i64` in SQLite, `i128` in intermediate multiplications).
  - `$0.14 / 1M tokens` = `140 nano/token`
  - `$0.002 / 1M tokens` = `2 nano/token`
- **Never use `f32`/`f64` for money, token charges, balances, or markups.** (The *only* `f64` in `ostium-core` is `-ln(u)/weight` inside deterministic rendezvous routing in `affinity.rs`.)
- **Wallet ↔ Ledger invariant**: For every user at all times:
  ```text
  wallets.available_nano + wallets.reserved_nano == SUM(ledger_entries.amount_nano)
  ```
  Never overwrite `wallets.available_nano` directly without inserting the matching signed row in `ledger_entries` inside the **same** SQLite transaction.

### 2.2 Automatic Provider Price Check, 50% Markup & Fixed-Point Add-ons (`docs/PLAN.md` §6.8)
- **Configuration**:
  - Global settings in `settings`:
    - `auto_price_sync_enabled` (`"true"` / `"false"`): controls the periodic background loop in `GatewayState::spawn_background_tasks`.
    - `auto_price_sync_interval_sec` (default `"3600"`, minimum `60`).
    - `default_markup_bps` (default `"5000"`, i.e. **`50.00%`**; `100 bps = 1.00%`).
    - `default_fixed_input_nano`, `default_fixed_output_nano`, `default_fixed_cached_input_nano`, `default_fixed_cache_write_nano` (default `"0"`; entered in USD per 1M tokens in admin UI/API, stored in nano-USD/token).
  - Per-model columns on `models`:
    - `auto_markup_enabled` (`0` or `1`).
    - `markup_bps` (`NULL` inherits `settings.default_markup_bps`; `0` = `0%`).
    - `fixed_markup_input_nano`, `fixed_markup_output_nano`, `fixed_markup_cached_input_nano`, `fixed_markup_cache_write_nano` (`NULL` inherits the corresponding global `default_fixed_*_nano`).
    - `auto_price_basis` (`'max'` default, or `'weighted'`).
- **Execution pipeline**:
  1. `ostium_gateway::sync::sync_provider_prices_via_http` calls `GET {provider.base_url}/models` with the decrypted provider key.
  2. `ostium_core::pricing::parse_upstream_models_payload` extracts per-token rates across RedPill/OpenRouter/Relace (`pricing.prompt`, `pricing.completion`, `pricing.input_cache_read`, `pricing.input_cache_write`), Relace modality arrays (`input_modalities[].pricing[]` / `output_modalities[].pricing[]` with `{type: "prompt"|"cached_prompt"|"completion", unit: "token", cost_usd}`), `pricing_per_million`, and LiteLLM (`input_cost_per_token`, etc.).
  3. `OstiumStore::sync_provider_models_and_reprice` updates `provider_models` where `cost_source = 'synced'` (preserving manual overrides where `cost_source = 'manual'` unless `force_overwrite_manual = true`).
  4. `OstiumStore::recompute_auto_markup_prices_tx` evaluates every public model with `auto_markup_enabled = 1`:
     - Computes basis cost across active targets (`Max` takes per-bucket maximum so no load-balanced/failover route ever sells below cost; `Weighted` takes weighted average).
     - Applies exact hybrid (% + fixed-point) markup per bucket (`input`, `output`, `cached_input`, `cache_write`):
       `sell_nano = ((base_nano * (10_000 + markup_bps) + 5_000) / 10_000) + fixed_nano`.
     - **Missing-cost safety guard**: If active targets report `0` for both input and output cost, returns `AutoMarkupDecision::SkippedMissingUpstreamCost` so an omitted upstream price **never** overwrites a live non-zero public price with `$0`.
     - **Deduplication**: Appends a `model_prices(source='auto_markup', markup_bps=..., fixed_*_nano=...)` row and bumps `settings.catalog_version` **only** when at least one rate actually changed (`AutoMarkupDecision::Updated`).

### 2.3 Zero Upstream Provider Leakage & Privacy
- Public responses (`GET /v1/models`, `GET /v1/models/{*slug}`, `POST /v1/chat/completions`, error bodies, and HTTP headers) must **never** reveal upstream provider names, slugs, base URLs, costs, or margins (`X-Gateway-Provider` is intentionally removed; use `X-Ostium-Request-Id`, `X-Ostium-Model`, `X-Ostium-Latency-Ms`).
- Never log or persist prompt messages, completions, raw API keys, or session tokens.

### 2.4 Staff Roles & Last-Admin Guard (`docs/PLAN.md` §4.3–4.4)
- `Role::User`: own dashboard, keys, usage.
- `Role::Maintainer`: day-to-day operations (providers, `/models` price sync, public catalog & auto-markup config, manual credit adjustments). **Cannot** change staff roles or global `settings`.
- `Role::Admin`: full control, subject to the **last-active-admin guard** in `OstiumStore::change_user_role` (cannot demote the sole remaining active admin; role changes invalidate target sessions and append to `admin_audit_log`).

---

## 3. Running & Testing

```bash
# Rust unit + gateway e2e tests
cargo test --workspace

# Rust lint check
cargo clippy --workspace --all-targets -- -D warnings

# Python control-plane tests (needs gateway binary + requirements-dev.txt)
python3 -m venv .venv && source .venv/bin/activate && pip install -r webapp/requirements-dev.txt
cargo build -p ostium-gateway
PYTHONPATH=webapp python3 -m pytest -q webapp/tests

# Run the Python control-plane web app (:3001) with an initial seeded admin
OSTIUM_DATABASE_URL="sqlite://data/ostium.db" \
OSTIUM_ENCRYPTION_KEY="replace-with-32-byte-hex-secret-in-prod" \
OSTIUM_ADMIN_EMAIL="admin@example.com" \
OSTIUM_ADMIN_PASSWORD="change-this-password" \
PYTHONPATH=webapp python3 -m ostium_web

# Run the Rust data-plane API gateway (:3000) against the same SQLite DB
OSTIUM_DATABASE_URL="sqlite://data/ostium.db" \
OSTIUM_ENCRYPTION_KEY="replace-with-32-byte-hex-secret-in-prod" \
cargo run -p ostium-gateway
```

---

## 4. Extension Map for Upcoming Milestones (M2–M5)

- **M2 — Full Holds Lifecycle & Billed Playground** (Anthropic `/v1/messages` + `count_tokens` baseline is now implemented in `crates/core/src/anthropic.rs` + `crates/gateway/src/routes.rs`):
  - Wire `holds` table pre-authorization (`active` → `settled` / `released` / startup crash sweep) in `OstiumStore` and flip `settings.shadow_billing_enabled` to `"false"` after shadow reconciliation.
  - Add `POST /internal/v1/chat/completions` on `ostium-gateway` verifying loopback peer + `X-Ostium-Internal` HMAC signature (`OSTIUM_INTERNAL_SECRET`) for the billed Playground (`source = 'playground'`, `api_key_id = NULL`).
  - Add Playground UI + user `/docs` documentation extras (connect page `/docs` already ships curl/OpenAI/Anthropic/Claude Code/Codex/OpenCode snippets).
- **M3 — Docs, Blog, Content Pages, Theme, TOTP 2FA & Exports**:
  - Add migration `0003_content_and_blog.sql` (`content_pages`, `blog_posts`, `export_jobs`) and sanitized Markdown rendering + CSS variable theme injection in `ostium-web`.
- **M4 — Vouchers, Stablecoin Watcher, Bulk Email & Import/Export Center**:
  - Add `vouchers`/`topups`, `email_campaigns`/`email_suppressions`, and `import_jobs` (`ostium.config.v1` bundles with `dry_run`, `merge`, `replace_config`, `restore_full` + `VACUUM INTO` pre-import snapshot).

*(Note: The legacy C prototype was removed from `main` to avoid confusion; it remains available only in the `v0.1.0-alpha` git tag for historical reference. Do not reintroduce C sources, `src/`, `web/`, `tools/`, `tests/smoke_test.py`, or `bench/` into the workspace.)*
