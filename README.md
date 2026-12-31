<p align="center">
  <img src="docs/banner.png" alt="Ostium — Multi-tenant LLM API Gateway written in Rust" width="100%">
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
> - [`docs/SETUP.md`](docs/SETUP.md) — **Step-by-Step Local & Production Setup Guide** (first-run walkthrough, provider sync & 50% + fixed auto-markup config, SDK examples, systemd, Caddy SSE config, and Litestream backups).
> - [`AGENTS.md`](AGENTS.md) — **Developer & AI-Agent Architecture Guide** (crate boundaries, integer money invariants, auto-markup pipeline, cache-affinity routing, and M2–M5 extension points).
> - [`docs/PLAN.md`](docs/PLAN.md) — Full product, database, billing, and milestone specification (M1–M5).
> - Legacy single-binary C prototype remains tagged at [`v0.1.0-alpha`](https://github.com/nawaz0x1/Ostium/releases/tag/v0.1.0-alpha) (source retained in `src/` during M1/M2 verification).

<p align="center">
  <img src="docs/screenshots/overview.png" alt="Ostium dashboard — overview" width="100%">
</p>

---

## Highlights (Rust M1)

- **Two decoupled Rust binaries, one SQLite WAL store** — `ostium-gateway` (high-concurrency data plane, `:3000`) and `ostium-web` (accounts, user dashboard, brutalist admin console, `:3001`). Deploying or restarting the web control plane never drops active SSE inference streams.
- **Automatic provider price check + 50% & fixed-point (`in`/`out`/`cached`) markup** — polls upstream `GET {provider.base_url}/models`, parses RedPill / OpenRouter / Relace / LiteLLM pricing schemas into integer nano-USD, preserves manual cost overrides (`cost_source = 'manual'`), and automatically updates public selling prices using:
  ```text
  sell_bucket = round_half_up(basis_cost * (1 + markup_pct)) + fixed_bucket_addon
  ```
  Defaults to **50% (`5000 bps`)** plus configurable per-1M-token fixed add-ons for **Input**, **Output**, and **Cached Input** (`max` target cost basis by default so no load-balanced or failover target ever sells below upstream cost, with a missing-upstream-cost `$0` safety guard).
- **RedPill-style priced public `/v1/models` & `/v1/models/<slug>`** — unauthenticated by default (toggleable), includes `pricing` (USD/token strings) and `pricing_per_million` (USD/1M strings), strong `ETag` / `If-None-Match` (`304 Not Modified`), and **zero leakage** of upstream provider names, costs, or margins.
- **Conversation-scoped cache-affinity sticky routing** — keeps multi-turn coding/agent sessions pinned to the same upstream provider (`X-Ostium-Session` → `prompt_cache_key` / `user` / `metadata.user_id` → canonical SHA-256 of `(system, first user message, tool names)`) via **Weighted Rendezvous Hashing** so upstream prompt caches stay warm (up to 50× input token savings), and automatically re-binds to the surviving fallback provider on failover.
- **Exact integer nano-USD accounting** — `1 USD = 1_000_000_000 nano-USD` (`i64` in SQLite, `i128` intermediates, zero floating-point drift), separate billing buckets for uncached input, cached input, cache writes, and output/reasoning tokens, append-only `ledger_entries` + `model_prices` history, and shadow-to-live billing cutover (`shadow_billing_enabled`).
- **Role-based staff security** — `user`, `maintainer` (day-to-day ops: providers, price sync, catalog, auto-markup, credit adjustments), and `admin` (staff promotions/demotions with **last-active-admin guard** + global system settings), `HttpOnly` cookie sessions + `X-CSRF-Token` verification, Argon2id password hashing, SHA-256 hashed API keys, and append-only `admin_audit_log`.

---

## Architecture

```mermaid
flowchart LR
  subgraph Clients
    SDK["OpenAI SDK / curl / OpenCode"]
    BR["Browser (Users & Staff)"]
  end

  subgraph ControlPlane["ostium-web (:3001)"]
    WEB["Auth · User Dashboard · Admin Console"]
    SYNC_ON_DEMAND["On-Demand /models Sync & Auto-Markup"]
  end

  subgraph DataPlane["ostium-gateway (:3000)"]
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

### 1. Build & run tests

```bash
cargo test --workspace
cargo clippy --workspace --all-targets -- -D warnings
```

### 2. Start the control-plane web app (`:3001`)

```bash
export OSTIUM_DATABASE_URL="sqlite://data/ostium.db"
export OSTIUM_ENCRYPTION_KEY="$(openssl rand -hex 32)"
export OSTIUM_ADMIN_EMAIL="admin@example.com"
export OSTIUM_ADMIN_PASSWORD="change-this-strong-password"

cargo run -p ostium-web
```

Open `http://127.0.0.1:3001`, sign in as `admin@example.com`, open **Admin Console** (`/admin`), add an upstream provider, click **Sync `/models` & Reprice**, and create a public model with **Auto-Markup (`50%` + optional fixed `In` / `Out` / `Cached` $/1M add-ons)**.

### 3. Start the data-plane API gateway (`:3000`)

In a second terminal (using the same `OSTIUM_DATABASE_URL` and `OSTIUM_ENCRYPTION_KEY`):

```bash
export OSTIUM_DATABASE_URL="sqlite://data/ostium.db"
export OSTIUM_ENCRYPTION_KEY="<same-32-byte-hex-key>"

cargo run -p ostium-gateway
```

### 4. Query the priced catalog & send chat completions

```bash
# Public priced catalog (RedPill-compatible, supports If-None-Match ETag caching)
curl -s http://127.0.0.1:3000/v1/models | jq .

# Chat completion (stickiness preserved automatically across turns or via X-Ostium-Session)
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
Cargo.toml                  # Rust workspace root (Edition 2024)
AGENTS.md                   # Contributor & AI-agent architecture guide
migrations/
  0001_initial.sql          # SQLite WAL schema & default settings
crates/
  core/                     # ostium-core: nano-USD money, hybrid auto-markup, usage & SSE parser,
                            #              cache-affinity rendezvous hashing, RedPill catalog builder
  store/                    # ostium-store: SQLite pool, AES-256-GCM & Argon2id, RBAC, price sync & ledger
  gateway/                  # ostium-gateway (:3000): /v1/models, /v1/chat/completions, background price sync
  web/                      # ostium-web (:3001): landing, auth/CSRF, user dashboard, /admin control room
    tests/e2e_system.rs     # End-to-end mock-upstream integration tests (gateway + web + auto-markup)
docs/
  PLAN.md                   # Complete M0–M5 product & engineering specification
```

---

## Environment Variables

| Variable | Binary | Default | Description |
|---|---|---|---|
| `OSTIUM_DATABASE_URL` | both | `sqlite://data/ostium.db` | Shared SQLite database file |
| `OSTIUM_ENCRYPTION_KEY` | both | *(dev fallback with warning)* | 32-byte hex/base64 master key for AES-256-GCM provider key encryption |
| `OSTIUM_GATEWAY_BIND` | `ostium-gateway` | `127.0.0.1:3000` | Data-plane listen address |
| `OSTIUM_WEB_BIND` | `ostium-web` | `127.0.0.1:3001` | Control-plane listen address |
| `OSTIUM_ADMIN_EMAIL` | `ostium-web` | — | Seeds initial `admin` account on startup if not present |
| `OSTIUM_ADMIN_PASSWORD` | `ostium-web` | — | Password for initial seeded `admin` account |
| `OSTIUM_SECURE_COOKIES` | `ostium-web` | `false` | Adds `; Secure` to session cookies when behind HTTPS reverse proxy |

---

## Security & License

See [`SECURITY.md`](SECURITY.md) for deployment hardening and secret management.

Ostium is released under the **PolyForm Noncommercial License 1.0.0** — see [`LICENSE`](LICENSE) for full terms.
