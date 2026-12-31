# Ostium Web App Transition: Rust → Python (FastAPI)

> **Status:** **Implemented.** `ostium-web` (control plane, `:3001`) replaced Rust `crates/web` with a Python **FastAPI + Jinja2 + small vanilla JS** application under `webapp/ostium_web`. `ostium-gateway` (data plane, `:3000`) **stays in Rust** (`crates/gateway`). Both services continue to share one SQLite WAL database, the same migrations, and the same table schema. For current runtime architecture see [`ARCHITECTURE.md`](ARCHITECTURE.md); for admin features see [`ADMIN_GUIDE.md`](ADMIN_GUIDE.md).

---

## 1. Rationale

| Concern | Control plane (`ostium-web`, `:3001`) | Data plane (`ostium-gateway`, `:3000`) |
|---|---|---|
| Traffic profile | Low QPS: logins, dashboard pages, admin CRUD, occasional `/models` sync | High QPS, long-lived SSE streams, concurrent JSON completions |
| Latency sensitivity | User-perceived page loads; tens of ms acceptable | Per-token TTFT, proxy overhead matters; memory safety under load |
| Change velocity | Frequent UI/UX, branding, forms, tables, admin control-room workflows | Routing, streaming, failover, billing correctness — change slowly |
| Ecosystem | Mature Python web stack (FastAPI, Jinja2, vanilla JS/HTML, Argon2, cryptography) | Rust Axum, `tokio`, `reqwest`, `sqlx`, static binary |

**Decision:** keep the latency-, concurrency-, and memory-safety-critical inference path in Rust, and move the human-facing control plane to Python for developer velocity and ecosystem leverage.

Operational separation is preserved: restarting/redeploying the Python web app **never drops active SSE streams** on the Rust gateway. The two processes are independently supervised and updated.

---

## 2. Resulting Architecture

```
                    ┌──────────────────────────────┐
  <domain>, app.*   │  ostium-web (Python)         │
  ─────────────────▶│  FastAPI + Jinja2 + small vanilla JS     │──┐
                    │  127.0.0.1:3001              │  │
                    └──────────────────────────────┘  │
                                                       ▼
                                         ┌──────────────────────────┐
                                         │ data/ostium.db (SQLite)  │
                                         │ WAL, shared schema       │
                                         └──────────────────────────┘
                                                       ▲
                    ┌──────────────────────────────┐   │
  api.*             │  ostium-gateway (Rust)       │───┘
  ─────────────────▶│  Axum / SSE / failover       │
                    │  127.0.0.1:3000              │
                    └──────────────────────────────┘
```

- **Python `ostium-web` (`:3001`):** landing page, signup/login, user dashboard (API keys, wallet, usage), `/admin` staff console (providers, `/models` price sync & auto-markup, targets, credits, roles, settings), plus the admin/user JSON APIs.
- **Rust `ostium-gateway` (`:3000`):** `GET /v1/models`, `GET /v1/models/{*slug}`, `POST /v1/chat/completions` (JSON + SSE), sticky cache-affinity routing, pre-first-byte failover, and the background provider `/models` price-sync worker.
- **Shared DB:** `OSTIUM_DATABASE_URL` (default `sqlite://data/ostium.db`). Both processes open the same file, apply the same `migrations/` (starting at `0001_initial.sql`), and read/write the same tables (`users`, `sessions`, `api_keys`, `providers`, `provider_models`, `models`, `model_prices`, `model_targets`, `wallets`, `holds`, `ledger_entries`, `usage_events`, `admin_audit_log`, `settings`, …). Migrations remain **single-sourced** in `migrations/` and are shared, not forked.

---

## 3. Compatibility & Safety Contract (Must Never Break)

The Python app is a drop-in replacement for the Rust control plane against an **existing database and running gateway**. Any deviation from the contracts below breaks interoperability.

### 3.1 `OSTIUM_ENCRYPTION_KEY` derivation & AES-256-GCM blob format

Both processes must derive the identical 32-byte key from the raw `OSTIUM_ENCRYPTION_KEY` value (`strip()` whitespace first; reject empty):

1. If trimmed length is 64 and it decodes as hex to 32 bytes → use those bytes.
2. Else if it decodes as standard base64 to 32 bytes → use those bytes.
3. Else → `SHA-256(b"ostium-enc-key-v1:" + trimmed_utf8)`.
4. Dev fallback when unset/empty: the same derivation over `"ostium-dev-insecure-default-key-change-me"` (warn; production must set a real key).

Provider API keys in `providers.api_key_enc` (`BLOB`) use the exact byte layout:

```
[0x01] [12-byte random nonce] [AES-256-GCM ciphertext + 16-byte tag]
```

No AAD. Plaintext is UTF-8 provider API key string. Python must decrypt Rust-written blobs and write blobs Rust can decrypt (version byte `0x01`, nonce length 12, tag length 16). Wrong `OSTIUM_ENCRYPTION_KEY` or corrupted blob must fail closed.

### 3.2 Passwords, API keys, session tokens

- **Passwords:** Argon2id PHC strings (`$argon2id$...`) written by Rust's `argon2` defaults; Python verifies existing hashes and writes compatible Argon2id PHC hashes. Never store plaintext.
- **User API keys:** format `sk-ost-<48 lowercase hex chars>` (24 random bytes hex). Store `key_hash = SHA-256 hex(full_key)` and `key_prefix = "sk-ost-" + first 6 hex chars` for lookup; additionally store an AES-256-GCM encrypted copy in `api_key_secrets` (same key derivation/blob format as provider keys) so the owner can copy/reveal their own key later from the dashboard. Never log raw keys; admin APIs never expose raw secrets; deleting a key cascades its encrypted copy.
- **Session tokens:** random 256-bit hex token; store `sessions.token_hash = SHA-256 hex(raw session token)`. `sessions.csrf_token_hash = SHA-256 hex(raw csrf token)`. Email tokens likewise stored as SHA-256 hashes (`email_tokens.token_hash`).
- **Timestamps:** UTC unix seconds (`INTEGER`).

### 3.3 Cookies, CSRF, sessions, RBAC

- **Cookies:** `ostium_session` = `Path=/; HttpOnly; SameSite=Lax; Max-Age=<ttl>` (plus `; Secure` when `OSTIUM_SECURE_COOKIES=true`). `ostium_csrf` = JS-readable (`Path=/; SameSite=Lax`, no `HttpOnly`, same `Secure` flag).
- **CSRF:** all mutating requests (`POST`, `DELETE`) must present `X-CSRF-Token` whose SHA-256 equals `sessions.csrf_token_hash`; reject missing/empty/mismatched with 403. Clear both cookies on logout (`Max-Age=0`).
- **Roles:** `user`, `maintainer`, `admin` (CHECK constraint). `maintainer` may manage providers, price sync, catalog/auto-markup, credits — **not** roles or global settings. **Admin-only:** role changes and global `settings`.
- **Last-active-admin guard:** refuse to demote/suspend/delete the sole remaining active `admin`.
- **Role change side effects:** changing a user's role deletes/invalidates that target's sessions and appends a row to `admin_audit_log` (admin, action, target, details, ip, timestamp) in the same transaction.
- **Debit/credit ops** that mutate wallets must also write the matching `admin_audit_log` row in the same transaction.

### 3.4 Integer nano-USD money (zero floats)

**All money, prices, balances, charges, and markups are integers in nano-USD: `1 USD = 1_000_000_000 nano`.** Never use `float`/`f32`/`f64` for money. Parse USD strings with exact decimal/integer parsing. Python must use arbitrary-precision `int` (and `int` floor division for rounding, never `/` float division).

- **Wallet invariant (per user, always):**
  `wallets.available_nano + wallets.reserved_nano == SUM(ledger_entries.amount_nano)`
- **Atomic ledger writes:** every change to `wallets.available_nano`/`reserved_nano` must insert the matching signed `ledger_entries` row (with `balance_after_nano`, `kind`, timestamps) **and** the audit row if applicable, inside the **same** SQLite transaction. Never `UPDATE wallets` without its ledger entry.

### 3.5 Auto-markup pricing

For each active target of an `auto_markup_enabled=1` model, compute basis cost per bucket (`input`, `output`, `cached_input`, `cache_write`):

- `auto_price_basis='max'` (**default**): per-bucket maximum across active targets (never sell below cost).
- `auto_price_basis='weighted'`: weighted average by target `weight`.
- Effective `markup_bps`: model override if non-NULL, else `settings.default_markup_bps` (default **`5000` = 50.00%**; `100 bps = 1%`). Fixed add-ons inherit model columns if non-NULL else `settings.default_fixed_*_nano`.
- **Formula (round half up, integer only):**
  ```
  sell_nano = (base_cost_nano * (10000 + markup_bps) + 5000) // 10000 + fixed_nano
  ```
  (Python `//` on non-negative integers matches Rust's `(x + 5000) / 10000` truncating integer division.)
- **Missing-cost `$0` guard:** if active targets report `0` for both input and output cost, **skip** repricing (`SkippedMissingUpstreamCost`); never overwrite live non-zero prices with `$0`.
- **Dedupe:** insert a `model_prices` row (`source='auto_markup'`, `markup_bps`, `fixed_*_nano`, `effective_from`) and bump `settings.catalog_version` **only** when at least one bucket value actually changed.
- **Cost source:** sync updates `provider_models` where `cost_source='synced'`; `cost_source='manual'` is preserved unless explicitly force-overwritten.

### 3.6 Upstream `/models` parsing compatibility (Relace modality arrays)

`parse_upstream_models_payload` must support all existing shapes, including Relace `/v1/models`:
- `pricing.prompt`, `pricing.completion`, `pricing.input_cache_read`, `pricing.input_cache_write`
- `pricing_per_million`
- LiteLLM `input_cost_per_token`, `output_cost_per_token`, etc.
- **Relace modality arrays:** `input_modalities[].pricing[]` and `output_modalities[].pricing[]` entries of the form `{"type": "prompt"|"cached_prompt"|"completion", "unit": "token", "cost_usd": "..."}` (also accept `type` aliases `input`/`input_cache_read`/`cached_input`/`cache_read`). Parse `cost_usd` per token exactly into nano-USD (no floats). Also extract `context_length` / `max_output_tokens` from modality metadata where present.

### 3.7 SQLite concurrency rules

Every connection must use: `PRAGMA journal_mode=WAL;` `PRAGMA synchronous=FULL;` `PRAGMA busy_timeout=5000` (or higher); `PRAGMA foreign_keys=ON;`. All mutating operations use **`BEGIN IMMEDIATE`** to serialize writers across Rust + Python. In Python/FastAPI, **never block the event loop**: use synchronous (`def`) route handlers (run in threadpool) or `anyio.to_thread.run_sync` for DB/crypto/file operations; crypto (Argon2, AES) is CPU-bound and must run off the event loop. Respect SQLite single-writer serialization and keep transactions short.

---

## 4. Deployment Changes

- **Python venv** on the host: `/opt/ostium/venv` with pinned `webapp/requirements.txt` (FastAPI, Uvicorn, Jinja2, `cryptography`, `argon2-cffi`, `requests`; pytest/httpx in `requirements-dev.txt`). No system build tools needed on target if wheels are available.
- **Rust gateway** remains a single static-ish release binary: `/opt/ostium/bin/ostium-gateway`.
- **Release assets** now ship `ostium-gateway` binary **plus** the Python webapp files (`webapp/` with app, templates, static, `requirements.txt`); the Rust `ostium-web` binary is no longer shipped (or kept only as a temporary rollback artifact).
- **Env file** `/etc/ostium/ostium.env` unchanged in spirit: `OSTIUM_DATABASE_URL`, `OSTIUM_ENCRYPTION_KEY`, `OSTIUM_GATEWAY_BIND=127.0.0.1:3000`, `OSTIUM_WEB_BIND=127.0.0.1:3001`, `OSTIUM_SECURE_COOKIES=true`, `OSTIUM_ADMIN_EMAIL`, `OSTIUM_ADMIN_PASSWORD` (first boot only), plus Python logging/uvicorn config. **Both** services must load the **same** `OSTIUM_ENCRYPTION_KEY`.
- **systemd unit `ostium-web.service`** now runs the Python app, e.g.:
  ```ini
  [Service]
  User=ostium
  Group=ostium
  WorkingDirectory=/opt/ostium/webapp
  EnvironmentFile=/etc/ostium/ostium.env
  Environment=PYTHONPATH=/opt/ostium/webapp
  Environment=PYTHONUNBUFFERED=1
  ExecStart=/opt/ostium/venv/bin/python -m ostium_web
  # or: /opt/ostium/venv/bin/uvicorn ostium_web.main:app --host 127.0.0.1 --port 3001 --workers 2 --proxy-headers
  Restart=always
  ```
  Keep `User=ostium`, `ReadWritePaths=/var/lib/ostium`, `Restart=always`. `ostium-gateway.service` is unchanged.
- **Caddy is unchanged:** `yourdomain.com` / `app.yourdomain.com` reverse-proxy to `127.0.0.1:3001` (Python); `api.yourdomain.com` reverse-proxies to `127.0.0.1:3000` (Rust, `flush_interval -1`, no SSE compression).
- **Litestream** and backup/restore runbooks are unchanged (still one SQLite WAL DB).

---

## 5. Migration, Rollback & Parity Testing

### Migration
1. Implement the Python webapp against the **existing** `migrations/0001_initial.sql` schema plus additive `migrations/0002_control_plane.sql` (`provider_health`, `user_notes`); do not create divergent schemas. Rust `sqlx::migrate!` applies both idempotently when rebuilding the gateway.
2. Run Python webapp alongside Rust gateway against a copy of the production DB; verify login, provider key decryption, price sync, auto-markup, API key auth from the gateway, and wallet/ledger invariants.
3. Cut over `ostium-web.service` to the Python app (`python -m ostium_web` or `uvicorn ostium_web.main:app` from the venv); keep the last Rust `ostium-web` binary from the previous release available in `/opt/ostium/bin/` for one release as rollback.

### Rollback
Because both implementations share the DB, schema, encryption, hashing, and cookie/CSRF contracts, rollback is simply pointing `ostium-web.service` back to the previous release's Rust `ostium-web` binary with the same env file (additive `0002_control_plane.sql` tables are harmless to it). **No data migration or re-encryption is required.** Do not change wallet/ledger/pricing semantics during the transition; any forward DB change must remain backward-readable for rollback.

### Parity & Cross-Compat Tests
- **Crypto cross-compat:** fixtures encrypted by Rust decrypt in Python and vice versa (AES key derived via all three key formats; blob version/nonce/tag layout). Argon2id hashes generated by Rust verify in Python and vice versa. API key generation/hash and session/CSRF SHA-256 hashing match byte-for-byte.
- **Relace `/models` parsing:** compare Rust `parse_upstream_models_payload` and Python parser outputs on real RedPill/OpenRouter/Relace/LiteLLM fixtures (including modality arrays and context lengths).
- **Auto-markup parity:** table-driven cases for `max`/`weighted`, model vs global `markup_bps`, fixed add-ons, rounding half-up boundaries, `$0` missing-cost skip, dedupe/no `catalog_version` bump on no-op.
- **End-to-end with Rust gateway:** Python-created provider + encrypted key synced by Rust gateway; Python-created API key accepted by `POST /v1/chat/completions`; Rust-billed `usage_events` visible in Python dashboard; wallet/ledger invariant assertions after concurrent writes.
- **RBAC/CSRF tests:** role permissions, admin-only settings, last-active-admin guard, role-change session invalidation, audit rows, CSRF rejection on `POST`/`DELETE`, cookie attributes (`HttpOnly`, `SameSite=Lax`, `Secure` when enabled).
