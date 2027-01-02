<p align="center">
  <img src="docs/banner.png" alt="Ostium — Rust gateway + Python control plane · OpenAI + Anthropic compatible" width="100%">
</p>

<p align="center">
  <img src="https://img.shields.io/badge/release-v0.2.0--alpha.0-ffd800?style=flat-square&labelColor=0d0d0d" alt="Release: v0.2.0-alpha.0">
  <img src="https://img.shields.io/badge/Rust-2024%20Edition-0d0d0d?style=flat-square" alt="Rust 2024 Edition">
  <img src="https://img.shields.io/badge/API-OpenAI%20%2B%20RedPill%20%2Fv1%2Fmodels-ffd800?style=flat-square&labelColor=0d0d0d" alt="OpenAI compatible">
  <img src="https://img.shields.io/badge/storage-SQLite%20WAL-0d0d0d?style=flat-square" alt="SQLite WAL">
  <img src="https://img.shields.io/badge/license-PolyForm%20Noncommercial-ffd800?style=flat-square&labelColor=0d0d0d" alt="License: PolyForm Noncommercial 1.0.0">
</p>

**Ostium** is a self-hosted, multi-tenant **LLM API resale & routing gateway** written in **Rust** (`axum` + `tokio` + `sqlx` SQLite WAL):

- **Users** create an account, browse your public model catalog with **your live prices** (`GET /v1/models`), mint `sk-ost-…` API keys, and call models through a drop-in OpenAI-compatible data plane (`POST /v1/chat/completions`, JSON + SSE streaming).
- **Operators (`admin` / `maintainer`)** connect upstream providers (encrypted at rest with AES-256-GCM), attach one or more weighted providers per public model, and configure **manual prices** or **automatic provider price sync + 50% percentage markup + fixed-point (`in` / `out` / `cached`) add-ons**.

> **Architecture, setup & contributor docs:**
> - [`docs/ANTSEED.md`](docs/ANTSEED.md) — **Full Antseed seller deployment on AWS**: Node/CLI, own identity key/env file, Ostium gateway as upstream (`Quantflow`), services/prices, Base ETH registration, AWS ports UDP 6881/TCP 6882, systemd unit with nvm PATH, doctor/reachability and troubleshooting.
> - [`docs/HANDOFF.md`](docs/HANDOFF.md) — **Current project snapshot & new-session handoff**: feature inventory, latest UI/API changes, AWS/Cloudflare deployment notes, commands, godchas/invariants and remaining push/deploy steps.
> - [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) — **Server deployment, updates, migrations, Cloudflare Tunnel public access, and which files to keep vs delete** (release archive + Git deploy, systemd/Caddy/Cloudflare Tunnel, existing DB migration, reset rules).
> - [`docs/SETUP.md`](docs/SETUP.md) — **Step-by-Step Local & Production Setup Guide** (first-run walkthrough, provider sync & 50% + fixed auto-markup config, admin console, SDK examples, systemd, Caddy SSE config, and Litestream backups).
> - [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — **How everything works now** (design choices, request lifecycle, routing/affinity, billing, Python webapp layers, security, code map).
> - [`docs/ADMIN_GUIDE.md`](docs/ADMIN_GUIDE.md) — **Every admin control explained** (users, credits, API keys/limits, providers/providers health, models/markup/targets, settings, export/import, audit).
> - [`docs/SCREENSHOTS.md`](docs/SCREENSHOTS.md) — **UI tour & screenshots** of the landing page, user dashboard, `/docs` guide and every admin tab (also shown inline below).
> - [`docs/API_REFERENCE.md`](docs/API_REFERENCE.md) — **OpenAI + Anthropic gateway endpoints and full control-plane JSON API** with curl examples.
> - [`docs/OPERATIONS.md`](docs/OPERATIONS.md) — Day-2 runbook, monitoring, backups/restore, live billing cutover, troubleshooting, incident checklist.
> - [`docs/UPGRADING.md`](docs/UPGRADING.md) — **Safe post-deploy UI/feature changes**: upgrade rules, additive migrations, backups, rollback and pre-deploy checklist so existing users/keys/data aren't harmed.
> - [`docs/TESTING.md`](docs/TESTING.md) — Test commands, matrix and guidance for adding tests.
> - [`docs/WEBAPP_TRANSITION.md`](docs/WEBAPP_TRANSITION.md) — **Why the control plane moved to Python (FastAPI + Jinja2) while the gateway stays Rust**, compatibility/security contract, deployment and rollback.
> - [`AGENTS.md`](AGENTS.md) — **Developer & AI-Agent Architecture Guide** (crate boundaries, integer money invariants, auto-markup pipeline, cache-affinity routing, and M2–M5 extension points).
> - [`docs/PLAN.md`](docs/PLAN.md) — Full product, database, billing, and milestone specification (M1–M5).
>
> **Repository note:** `main` contains the Rust gateway workspace (`crates/`) plus the Python control-plane webapp (`webapp/`). The legacy single-binary C prototype was removed to avoid confusion and remains available solely at the [`v0.1.0-alpha`](https://github.com/nawaz0x1/Ostium/releases/tag/v0.1.0-alpha) git tag.

---

## Highlights (Rust M1)

- **Rust data plane + Python control plane, one SQLite WAL store** — `ostium-gateway` stays Rust (Axum/Tokio, `:3000`) for hyper-fast SSE/JSON proxying, routing, metering and background price sync; `ostium-web` is a Python **FastAPI + Jinja2** app (`:3001`) for rapid, feature-rich UI iteration (accounts, dashboard, full-featured admin console with users, credits, API-key request limits, per-model pricing/markup, provider health, config export/import, and audit log). Deploying or restarting the web app never drops active SSE streams.
- **Dual API compatibility in the Rust gateway** — OpenAI `POST /v1/chat/completions` (JSON + SSE) **and** Anthropic `POST /v1/messages` (JSON + Anthropic SSE event stream with `message_start`/`content_block_delta`/`message_delta`/`message_stop`, tools, images, `tool_use`/`tool_result`, `x-api-key` auth) plus free `POST /v1/messages/count_tokens`. Both share auth, limits, affinity routing, failover and metering.
- **Built-in `/docs` connect page** — user-facing setup guide in the webapp with copyable snippets for curl, OpenAI Python/Node SDK, Anthropic SDK, Claude Code, OpenAI Codex CLI and OpenCode, plus a dynamic model picker.
- **Profit analytics, independent markup toggles & scheduled sync** — admin Overview shows profit breakdown per model and per provider (**Provider Cost (You Pay)** vs **Your Revenue** vs **Your Profit** + margin %). Percentage and fixed-point markup are independently toggleable globally and per model. Auto price sync can run every N seconds or **daily at a chosen UTC time**.
- **Per-model load balancing & sticky sessions** — dedicated Load Balancing tab to select providers per model, set weights/priority/enabled, see effective traffic share %, edit/remove targets and clear session bindings; weighted rendezvous hashing distributes new sessions and sticky cache-affinity pins each session to one provider with failover re-binding.
- **Complete admin console** — manage every user (credits add/subtract/set-balance, role, suspend/activate, change email, internal notes), all API keys across users (RPM/TPM/concurrency limits, spend caps, model allowlists, expiry, revoke), providers (alive health tests, edit/delete/sync), upstream model costs (manual or synced), public models (metadata, automatic percentage + fixed-point in/out/cached markup, manual prices, target weights/priorities, visibility, clear cache affinity), global settings, JSON config export/import (with preview dry-run, merge, replace), and the full audit log.
- **Dark brutalist UI + light mode toggle + branding/theme admin controls + intuitive workspace shell + usage charts + self-service account** — charcoal/cream/amber default theme with a persisted high-contrast light/white mode switch and dark buttons across both themes; admin-configurable **site name, logo, default theme, accent color, domain/API host and contact page info** plus per-model custom icons/vendor labels; separate `/login`, `/signup`, `/models`, `/docs` and `/contact` pages; concise macOS-style curl landing with logo model grid/table views; post-key setup snippets (curl/Claude Code/Codex/OpenCode) and dynamic single-page `/docs` harness selector; unified sidebar navigation for user pages and grouped admin sections with hash deep links + Quick Actions; user dashboard spend & token bar charts with Today / Yesterday / Week / Month / Year / Last 6 months ranges; `/account` password change (revokes other sessions) and active-device controls.
- **Restricted models, global rate limits & crypto billing** — mark a model `restricted` and assign specific users (staff still test); global rate-limit master switch + default RPM/TPM/concurrency apply when a key has no override; `/billing` + admin **Payments** tab support manual wallet top-ups or NOWPayments hosted checkout + signed IPN webhook with idempotent ledger crediting.
- **Automatic provider price check + 50% & fixed-point (`in`/`out`/`cached`) markup** — polls upstream `GET {provider.base_url}/models`, parses RedPill / OpenRouter / Relace / LiteLLM pricing schemas into integer nano-USD, preserves manual cost overrides (`cost_source = 'manual'`), and automatically updates public selling prices using:
  ```text
  sell_bucket = round_half_up(basis_cost * (1 + markup_pct)) + fixed_bucket_addon
  ```
  Defaults to **50% (`5000 bps`)** plus configurable per-1M-token fixed add-ons for **Input**, **Output**, and **Cached Input** (`max` target cost basis by default so no load-balanced or failover target ever sells below upstream cost, with a missing-upstream-cost `$0` safety guard).
- **RedPill-style priced public `/v1/models` & `/v1/models/<slug>`** — unauthenticated by default (toggleable), includes `pricing` (USD/token strings) and `pricing_per_million` (USD/1M strings), strong `ETag` / `If-None-Match` (`304 Not Modified`), and **zero leakage** of upstream provider names, costs, or margins.
- **Conversation-scoped cache-affinity sticky routing** — keeps multi-turn coding/agent sessions pinned to the same upstream provider (`X-Ostium-Session` → `prompt_cache_key` / `user` / `metadata.user_id` → canonical SHA-256 of `(system, first user message, tool names)`) via **Weighted Rendezvous Hashing** so upstream prompt caches stay warm (up to 50× input token savings), and automatically re-binds to the surviving fallback provider on failover.
- **Exact integer nano-USD accounting** — `1 USD = 1_000_000_000 nano-USD` (`i64` in SQLite, `i128` intermediates, zero floating-point drift), separate billing buckets for uncached input, cached input, cache writes, and output/reasoning tokens, append-only `ledger_entries` + `model_prices` history, and live billing by default (`shadow_billing_enabled=false`; shadow mode is an explicit admin opt-in), atomic pre-request wallet holds and spend caps.
- **Role-based staff security** — `user`, `maintainer` (day-to-day ops: providers, price sync, catalog, auto-markup, credit adjustments), and `admin` (staff promotions/demotions with **last-active-admin guard** + global system settings), `HttpOnly` cookie sessions + `X-CSRF-Token` verification, Argon2id password hashing, SHA-256 hashed API keys, and append-only `admin_audit_log`.

---

## Screenshots

**Landing & priced catalog (`/`)**

![Ostium landing and public catalog](docs/screenshots/landing.png)

**User dashboard (`/app`)** — balances, API keys (copy/pause/resume/delete), recent requests and cache hits

![Ostium user dashboard](docs/screenshots/dashboard.png)

**Connect & setup guide (`/docs`)** — copyable snippets for curl, OpenAI/Anthropic SDKs, Claude Code, Codex, OpenCode

![Ostium docs and client setup guide](docs/screenshots/docs.png)

**Admin control room (`/admin`)** — overview, profit breakdown, provider health, load balancing, users, keys, settings, import/export, audit

> Full visual tour with every tab (Providers, Upstream Models, Import/Export, Audit Log, etc.):
> [`docs/SCREENSHOTS.md`](docs/SCREENSHOTS.md).

| Overview & profit breakdown | Public models & pricing |
|---|---|
| ![Admin overview](docs/screenshots/admin-overview.png) | ![Admin public models](docs/screenshots/admin-models.png) |

| Load balancing & sticky sessions | API keys & request limits |
|---|---|
| ![Admin load balancing](docs/screenshots/admin-load-balancing.png) | ![Admin API keys](docs/screenshots/admin-api-keys.png) |

| Users, credits & roles | Settings & scheduled sync |
|---|---|
| ![Admin users](docs/screenshots/admin-users.png) | ![Admin settings](docs/screenshots/admin-settings.png) |

---

## Architecture

```mermaid
flowchart LR
  subgraph Clients
    SDK["OpenAI SDK / curl / OpenCode"]
    BR["Browser (Users & Staff)"]
  end

  subgraph ControlPlane["ostium-web — Python FastAPI (:3001)"]
    WEB["Auth · User Dashboard · Admin Console"]
    SYNC_ON_DEMAND["On-Demand /models Sync & Auto-Markup"]
  end

  subgraph DataPlane["ostium-gateway — Rust (:3000)"]
    CAT["Atomic CatalogSnapshot + Key Cache"]
    AFF["Cache-Affinity + Weighted Rendezvous Router"]
    PROXY["Pooled HTTPS Proxy + SSE Keep-Alives"]
    BG_SYNC["Periodic Provider Price Sync Worker"]
  end

  DB[("SQLite (WAL)\nusers · wallets · ledger\nproviders · models · prices\nusage_events · audit_log")]

  BR --> WEB
  WEB --> DB
  SYNC_ON_DEMAND --> DB
  SDK --> CAT --> AFF --> PROXY
  CAT <--> DB
  BG_SYNC --> DB
  PROXY --> UP1["Upstream Provider A"]
  PROXY --> UP2["Upstream Provider B"]
```

---

## Quick Start (Rust Workspace)

> **Full step-by-step guide:** see [`docs/SETUP.md`](docs/SETUP.md) for the complete local walkthrough, provider/model configuration via UI or `curl`, client SDK snippets, production systemd + Caddy + Litestream deployment, and troubleshooting.

### One-command boot (whole system)

```bash
./run.sh start      # starts Rust gateway (:3000) + Python webapp (:3001), waits for /health
./run.sh status     # PID + health for both services
./run.sh logs       # tail recent logs
./run.sh stop       # stop both
./run.sh restart    # rebuild/restart both
```

`run.sh` auto-creates `data/.enc_key`, creates `data/ostium.db`, builds `ostium-gateway` if missing,
loads optional `./.env`, logs to `data/logs/`, and seeds the admin account. Requires Python webapp
dependencies installed (`pip install -r webapp/requirements.txt`, or a venv at `.venv/`).

### 1. Build & run tests

```bash
# From the repository root
# Python control-plane dependencies
python3 -m venv .venv && . .venv/bin/activate
pip install -r webapp/requirements-dev.txt

make check          # Rust fmt/clippy/tests + Python webapp pytest suite
make build          # cargo build --release --workspace -> target/release/ostium-gateway
```

### 2. Create a local secrets directory

Both binaries must share the same SQLite file and the same `OSTIUM_ENCRYPTION_KEY`:

```bash
mkdir -p data
openssl rand -hex 32 > data/.enc_key
chmod 600 data/.enc_key
```

### 3. Start the Python control-plane web app (`:3001`)

In **Terminal 1** (with the venv active):

```bash
export OSTIUM_DATABASE_URL="sqlite://data/ostium.db"
export OSTIUM_ENCRYPTION_KEY="$(cat data/.enc_key)"
export OSTIUM_ADMIN_EMAIL="admin@example.com"
export OSTIUM_ADMIN_PASSWORD="change-this-strong-password"
export OSTIUM_WEB_BIND="127.0.0.1:3001"

PYTHONPATH=webapp python3 -m ostium_web
# or: PYTHONPATH=webapp uvicorn ostium_web.main:app --host 127.0.0.1 --port 3001 --proxy-headers
```

On first boot it creates `data/ostium.db` in WAL mode, applies `migrations/0001_initial.sql` and `migrations/0002_control_plane.sql`, and seeds the `admin` user. Open `http://127.0.0.1:3001`, sign in as `admin@example.com`, open **Admin Console** (`/admin`), add an upstream provider, click **Sync `/models` & Reprice**, and create a public model with **Auto-Markup (`50%` + optional fixed `In` / `Out` / `Cached` $/1M add-ons)**.

### 4. Start the data-plane API gateway (`:3000`)

In **Terminal 2** (same database URL and encryption key as Terminal 1):

```bash
export OSTIUM_DATABASE_URL="sqlite://data/ostium.db"
export OSTIUM_ENCRYPTION_KEY="$(cat data/.enc_key)"
export OSTIUM_GATEWAY_BIND="127.0.0.1:3000"

./target/release/ostium-gateway   # or: cargo run -p ostium-gateway
```

### 5. Query the priced catalog & send chat completions

```bash
# Health checks
curl -s http://127.0.0.1:3001/health
curl -s http://127.0.0.1:3000/health

# Public priced catalog (RedPill-compatible, supports If-None-Match ETag caching)
curl -s http://127.0.0.1:3000/v1/models | jq .

# Create a user API key from the dashboard at http://127.0.0.1:3001/app, then:
curl http://127.0.0.1:3000/v1/chat/completions \
  -H "Authorization: Bearer sk-ost-..." \
  -H "X-Ostium-Session: conv-demo-1" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "deepseek-v4.1-flash",
    "messages": [{"role": "user", "content": "Reply with: pong"}],
    "stream": false
  }'
```

---

## Automatic Provider Price Check & Markup (`50%` + Fixed Add-ons)

Ostium supports three pricing modes per public model:

1. **Pure percentage auto-markup** (default `50%`, configurable globally via `default_markup_percent` or per model via `markup_percent`).
2. **Hybrid percentage + fixed-point markup** — applies percentage markup *and* adds separate fixed USD-per-1M amounts for **Input**, **Output**, and **Cached Input** tokens:
   - Example: Upstream costs `$0.10 / $0.40 / $0.01` per 1M (`100 / 400 / 10` nano/token).
   - Policy: `+50%` + fixed `+$0.05` input / `+$0.20` output / `+$0.005` cached per 1M.
   - Resulting public price: `$0.20 / $0.80 / $0.02` per 1M (`200 / 800 / 20` nano/token).
3. **Manual fixed price** — explicit USD-per-1M selling rates recorded in append-only `model_prices`.

Safety guarantees:
- **Multi-provider margin safety**: `auto_price_basis = "max"` (default) takes the maximum cost per token bucket across active targets so failover never sells below cost (`"weighted"` average also supported).
- **Missing-price `$0` guard**: if an upstream `/models` payload omits pricing (`$0` input & output), Ostium skips repricing and emits a `missing_upstream_cost` warning rather than overwriting a live selling price with `$0`.
- **History deduplication**: `model_prices` rows and `catalog_version` / `ETag` bumps occur only when at least one rate actually changes.

---

## Workspace Layout

```text
Cargo.toml / Cargo.lock     # Rust workspace root (Edition 2024)
Makefile                    # Convenience wrappers: make check / build / test / run-web / run-gateway
AGENTS.md                   # Contributor & AI-agent architecture guide (read before editing)
SECURITY.md                 # Security model, deployment checklist and reporting
CHANGELOG.md                # Release history (Rust 0.2.0-alpha.0 + legacy v0.1.0-alpha)
migrations/
  0001_initial.sql          # SQLite WAL schema, seed data & default settings
  0002_control_plane.sql    # Additive provider_health + user_notes tables (Python admin)
crates/
  core/                     # ostium-core: nano-USD money, hybrid auto-markup, usage & SSE parser,
                            #              cache-affinity rendezvous hashing, RedPill catalog builder,
                            #              Anthropic Messages request/response/SSE translation
  store/                    # ostium-store: SQLite pool, AES-256-GCM & Argon2id, RBAC, price sync & ledger
  gateway/                  # ostium-gateway (:3000, Rust): /v1/models, /v1/chat/completions,
                            #              /v1/messages, /v1/messages/count_tokens, price sync
webapp/
  ostium_web/               # ostium-web (:3001, Python FastAPI): routes, SQLite store, crypto/money/pricing parity
    templates/              #   Jinja2 pages: landing, dashboard, /docs connect guide, full admin control room
    static/                 #   Brutalist CSS + vanilla JS (no CDN assets)
  tests/                    #   pytest: crypto/money/pricing units + admin API + full gateway e2e
  requirements.txt          #   runtime Python dependencies; requirements-dev.txt adds pytest/httpx
  pyproject.toml            #   installable `ostium-web` console script
benchmarks/
  db_bench.py               # Standalone SQLite WAL read/write/mixed/gateway capacity benchmark
docs/
  ANTSEED.md                # Full Antseed seller deployment guide on AWS (identity, provider, ports, systemd)
  HANDOFF.md                # Current project state, feature inventory and new-session handoff notes
  DEPLOYMENT.md             # Server deployment, updates, migrations, keep/delete file matrix
  SETUP.md                  # Step-by-step local + production setup and run guide
  DB_BENCHMARK.md           # SQLite read/write capacity benchmark methodology & sample results
  SCREENSHOTS.md            # UI tour: banner + screenshots of every page/admin tab
  UPGRADING.md              # Safe upgrade/feature-change rules and production deploy checklist
  ARCHITECTURE.md           # Design choices, request lifecycle, routing, billing, security, code map
  ADMIN_GUIDE.md            # Every admin console feature + admin API cheat-sheet
  API_REFERENCE.md          # OpenAI + Anthropic gateway API and control-plane JSON API
  OPERATIONS.md             # Monitoring, backups/restore, live billing, troubleshooting, incidents
  TESTING.md                # Test commands/matrix and guidance
  WEBAPP_TRANSITION.md      # Rust gateway -> Python webapp rationale, compat contract, deployment/rollback
  PLAN.md                   # Complete M0–M5 product & engineering specification
.github/workflows/
  ci.yml                    # Rust fmt/clippy/tests + Python pytest e2e + release artifacts
  release.yml               # Tag-triggered release packaging (checksums, binaries, migrations)
```

---

## Environment Variables

| Variable | Binary | Default | Description |
|---|---|---|---|
| `OSTIUM_DATABASE_URL` | both | `sqlite://data/ostium.db` | Shared SQLite database file |
| `OSTIUM_ENCRYPTION_KEY` | both | **Required** (fail-closed) | 32-byte hex/base64 master key for AES-256-GCM provider key encryption (`OSTIUM_ALLOW_INSECURE_DEV_KEY=1` only for local dev) |
| `OSTIUM_ALLOW_INSECURE_DEV_KEY` | both | `false` | Set `1` only for local dev to permit the insecure fallback encryption key when `OSTIUM_ENCRYPTION_KEY` is omitted |
| `OSTIUM_ALLOW_PRIVATE_UPSTREAMS` | both | `false` | Set `1` to allow provider sync/proxy to loopback/LAN upstreams (metadata/link-local addresses remain blocked) |
| `OSTIUM_GATEWAY_BIND` | `ostium-gateway` | `127.0.0.1:3000` | Data-plane listen address |
| `OSTIUM_WEB_BIND` | `ostium-web` | `127.0.0.1:3001` | Control-plane listen address |
| `OSTIUM_ADMIN_EMAIL` | `ostium-web` | — | Seeds initial `admin` account on startup if not present |
| `OSTIUM_ADMIN_PASSWORD` | `ostium-web` | — | Password for initial seeded `admin` account |
| `OSTIUM_SECURE_COOKIES` | `ostium-web` | `false` | Adds `; Secure` to session cookies when behind HTTPS reverse proxy |
| `OSTIUM_AUTH_RATE_LIMIT_PER_MIN` | `ostium-web` | `60` | Per-IP login/signup rate limit per minute |
| `OSTIUM_PUBLIC_GATEWAY_URL` | `ostium-web` | auto-derived | Override base URL shown on `/docs` (default local `http://127.0.0.1:3000`, proxy `https://api.<domain>`) |
| `OSTIUM_MIGRATIONS_DIR` | `ostium-web` | auto-detected | Override path to shared `migrations/*.sql` directory |
| `RUST_LOG` | both | `info` | Log verbosity (`debug` enables verbose mode) |

---

## Security & License

See [`SECURITY.md`](SECURITY.md) for deployment hardening and secret management.

Ostium is released under the **PolyForm Noncommercial License 1.0.0** — see [`LICENSE`](LICENSE) for full terms.
