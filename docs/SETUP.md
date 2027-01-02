# Ostium — Complete Setup & Deployment Guide

This guide walks you step-by-step through setting up **Ostium** locally for development/testing and deploying it in production on a Linux VPS with **systemd**, **Caddy** (automatic HTTPS + SSE streaming support), and **Litestream** (continuous SQLite backups).

> **Architecture note:** the data-plane gateway (`ostium-gateway`, `:3000`, Rust) supports both **OpenAI-compatible** (`/v1/chat/completions`) and **Anthropic Messages-compatible** (`/v1/messages`, `/v1/messages/count_tokens`) APIs. The control-plane web app (`ostium-web`, `:3001`, Python FastAPI + Jinja2) provides the user dashboard, `/docs` connect guide, and full-featured admin console. Both share one SQLite WAL DB, migrations, encryption key and security contract. See [`ARCHITECTURE.md`](ARCHITECTURE.md), [`WEBAPP_TRANSITION.md`](WEBAPP_TRANSITION.md), [`ADMIN_GUIDE.md`](ADMIN_GUIDE.md), [`SCREENSHOTS.md`](SCREENSHOTS.md), [`API_REFERENCE.md`](API_REFERENCE.md), [`OPERATIONS.md`](OPERATIONS.md), [`TESTING.md`](TESTING.md), [`UPGRADING.md`](UPGRADING.md), [`DEPLOYMENT.md`](DEPLOYMENT.md), [`HANDOFF.md`](HANDOFF.md).
>
> **Repository note:** the legacy single-binary C prototype was removed from `main` to avoid confusion and remains available only in the `v0.1.0-alpha` git tag.

---

## Table of Contents

1. [System Overview](#1-system-overview)
2. [Prerequisites](#2-prerequisites)
3. [Local Quickstart (Development)](#3-local-quickstart-development)
4. [Step-by-Step Initial Configuration (Providers, Auto-Markup, Targets & Keys)](#4-step-by-step-initial-configuration-providers-auto-markup-targets--keys)
5. [Connecting Client SDKs & Coding Agents](#5-connecting-client-sdks--coding-agents)
6. [Switching from Shadow Billing to Live Wallet Billing](#6-switching-from-shadow-billing-to-live-wallet-billing)
7. [Production VPS Deployment (Linux + systemd + Caddy + Litestream)](#7-production-vps-deployment-linux--systemd--caddy--litestream)
8. [Environment Variable Reference](#8-environment-variable-reference)
9. [Backup, Restore & Maintenance Runbook](#9-backup-restore--maintenance-runbook)
10. [Troubleshooting](#10-troubleshooting)

---

## 1. System Overview

Ostium runs as **two lightweight processes** sharing **one SQLite (WAL) database**: a Rust data-plane binary (`ostium-gateway`) and a Python control-plane webapp (`ostium-web`):

| Binary | Default Bind | Public Hostname | Purpose |
|---|---|---|---|
| `ostium-web` (Python FastAPI + Jinja2) | `127.0.0.1:3001` | `<domain>` & `app.<domain>` | Landing page, signup/login, user dashboard (API keys, wallet balance, usage), and `/admin` control room: all users (credits, roles, status, email, notes), all API keys & request limits, providers with live health tests, upstream costs, public models with per-model percentage + fixed markup/manual prices/targets, global settings, config export/import, audit log. |
| `ostium-gateway` (Rust) | `127.0.0.1:3000` | `api.<domain>` | High-concurrency OpenAI-compatible data plane (`GET /v1/models`, `POST /v1/chat/completions`, JSON + SSE streaming), sticky cache-affinity routing, pre-first-byte failover, and background provider price sync. |

Because the processes are separate, restarting the Python `ostium-web` for UI or admin updates **never drops active SSE inference streams** on the Rust `ostium-gateway`.

### Admin console feature highlights (`/admin`)

- **Overview:** revenue, upstream cost/margin, requests, tokens, and **provider health** (Alive/Unreachable, HTTP status, latency, last test message).
- **Providers:** add/edit/delete, test connectivity, sync `/models` & reprice, per-provider health badge.
- **Upstream Models:** edit manual cost per 1M for input/output/cached/cache-write, context/output limits, enable/disable, delete.
- **Public Models:** per-model metadata edit, automatic markup with **both percentage and fixed-point add-ons** (input/output/cached/cache-write), max vs weighted basis, manual pricing, target linking (select upstream model from dropdown, weight, priority), remove target, hide/publish, clear cache-affinity bindings.
- **Users:** view balances/reserved/lifetime spend; add/deduct credits or **set exact balance**; role changes (admin only, last-admin guard); suspend/activate (admin only); change email; internal notes; create API keys for any user.
- **API Keys:** global key list across users; edit RPM/TPM/concurrency limits, lifetime spend cap, allowed model allowlist, expiry, enabled state; revoke.
- **Settings:** auto price sync, interval, default markup %, fixed in/out/cached/cache-write add-ons, signups, public `/v1/models`, shadow billing, affinity on/off/TTL, min output floor, trial credit.
- **Export / Import:** download `ostium.config.v1` JSON (settings + providers + provider models + public models + price history + targets); optional admin-only provider secrets export; upload/paste bundle and import with `dry_run` preview, `merge`, or `replace_config`; all imports audited.
- **Audit Log:** append-only history of every mutation.

---

## 2. Prerequisites

# Python 3.11+ note

> **Use Python 3.11+ for `ostium-web` (full codebase supports 3.11/3.12/3.13/3.14).** FastAPI evaluates modern `X | None` type annotations at startup, so Python 3.9 (default on older Amazon Linux) fails with `TypeError: Unable to evaluate type annotation`. Rebuild `.venv` with Python 3.11+ (`rm -rf .venv && python3.11 -m venv .venv && pip install -r webapp/requirements.txt`) or as a temporary shim on 3.9 install `eval_type_backport`. On Amazon Linux/EC2 see [`DEPLOYMENT.md`](DEPLOYMENT.md) for `dnf` packages, `gcc`/`openssl-devel`, AWS Security Group direct-port testing, Python 3.11 setup and the `User=ec2-user` systemd unit (so Ostium survives closing SSH/reboots).

- **OS:** Linux (x86_64 or aarch64), macOS, or WSL2.
- **Rust Toolchain (gateway):** Rust `1.85+` (Edition 2024 supported). Install via [rustup](https://rustup.rs):
  ```bash
  curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh
  source "$HOME/.cargo/env"
  rustc --version
  ```
- **Python (webapp):** Python `3.11+` (3.12/3.13/3.14 supported) with `venv` and `pip`. Verify with `python3 --version`.
- **Utilities:** `openssl` (to generate secrets), `curl`, and optionally `jq` and `sqlite3`.
  *(SQLite itself is bundled into Ostium via `libsqlite3-sys`, so no system `-dev` database libraries are required to compile!)*

---

## 3. Local Quickstart (Development)

### One-command boot: `./run.sh`

```bash
python3 -m venv .venv && source .venv/bin/activate && pip install -r webapp/requirements-dev.txt
./run.sh start      # boots Rust gateway (:3000) + Python webapp (:3001), logs in data/logs/
./run.sh status     # shows PIDs + /health
./run.sh logs       # tail logs
./run.sh stop       # graceful stop
```

`./run.sh` creates `data/.enc_key` if absent, uses `data/ostium.db`, exports the shared
`OSTIUM_ENCRYPTION_KEY` to both processes, sources `./.env` if present, builds
`target/release/ostium-gateway` via cargo if missing, waits for both `/health` endpoints, and
prints URLs + admin credentials. Override defaults with `OSTIUM_DATA_DIR`, `OSTIUM_GATEWAY_BIND`,
`OSTIUM_WEB_BIND`, `OSTIUM_ADMIN_EMAIL`, `OSTIUM_ADMIN_PASSWORD`, `OSTIUM_WEB_PYTHON`,
`OSTIUM_GATEWAY_BIN`. Use the explicit manual steps below if you prefer foreground processes.

### Step 3.1 — Clone & Verify the Build

```bash
git clone https://github.com/nawaz0x1/Ostium.git
cd Ostium

# 1. Build the Rust gateway binary
make build        # cargo build --release --workspace -> target/release/ostium-gateway

# 2. Create the Python virtualenv and install webapp dependencies
python3 -m venv .venv
source .venv/bin/activate
pip install -r webapp/requirements-dev.txt

# 3. Optional: run the same checks CI runs (Rust fmt/clippy/tests + Python webapp pytest suite)
make check
```

Compiled / runnable artifacts:
- Rust data-plane binary: `./target/release/ostium-gateway`
- Python control-plane app: `webapp/` (run with `PYTHONPATH=webapp python3 -m ostium_web`)

> **Using a prebuilt release archive instead of building from source?** Download the `ostium-v*-linux-x86_64.tar.gz` asset from the GitHub Releases page, verify its `.sha256` file, extract it, create a venv (`python3 -m venv .venv && . .venv/bin/activate`) and `pip install -r webapp/requirements.txt`. The archive layout is `./ostium-gateway` (already built), `./webapp/`, `./migrations/`, `./docs/` — skip Steps 3.1 build commands and start `./ostium-gateway` instead of `./target/release/ostium-gateway`. SQLite is statically bundled, so no `-dev` packages are needed for the version of Python or operating system.

### Step 3.2 — Generate Your Master Encryption Key

Ostium encrypts upstream provider API keys in SQLite using **AES-256-GCM** (`OSTIUM_ENCRYPTION_KEY`). Generate a 32-byte hex secret once and use the **exact same key** for both `ostium-web` and `ostium-gateway`:

```bash
mkdir -p data
openssl rand -hex 32 > data/.enc_key
chmod 600 data/.enc_key
```

> **Important:** Back up `OSTIUM_ENCRYPTION_KEY` in a password manager in production. If you lose it, encrypted upstream provider API keys in SQLite cannot be decrypted and would need to be re-entered.

### Step 3.3 — Start `ostium-web` (Python Control Plane on `:3001`)

In **Terminal 1** (with the virtualenv activated):

```bash
source .venv/bin/activate
export OSTIUM_DATABASE_URL="sqlite://data/ostium.db"
export OSTIUM_ENCRYPTION_KEY="$(cat data/.enc_key)"
export OSTIUM_WEB_BIND="127.0.0.1:3001"
export OSTIUM_ADMIN_EMAIL="admin@ostium.local"
export OSTIUM_ADMIN_PASSWORD="replace-with-a-unique-strong-password"

PYTHONPATH=webapp python3 -m ostium_web
# Alternative production-style command:
# PYTHONPATH=webapp uvicorn ostium_web.main:app --host 127.0.0.1 --port 3001 --proxy-headers
```

On first boot, `ostium-web` creates `data/ostium.db` in WAL mode, applies the shared SQL migrations (`migrations/0001_initial.sql`, `migrations/0002_control_plane.sql`), and seeds your initial `admin` user (`admin@ostium.local`). It is fully compatible with an existing database created by the Rust gateway/store.

### Step 3.4 — Start `ostium-gateway` (Data Plane on `:3000`)

In **Terminal 2**:

```bash
export OSTIUM_DATABASE_URL="sqlite://data/ostium.db"
export OSTIUM_ENCRYPTION_KEY="$(cat data/.enc_key)"
export OSTIUM_GATEWAY_BIND="127.0.0.1:3000"

./target/release/ostium-gateway
```

Verify both services are healthy:

```bash
curl -s http://127.0.0.1:3001/health | jq .
# {"status":"ok","service":"ostium-web","version":"0.2.0-alpha.0"}

curl -s http://127.0.0.1:3000/health | jq .
# {"status":"ok","service":"ostium-gateway","version":"0.2.0-alpha.0"}
```

### Step 3.5 — Verify, Stop & Reset Local State

- **Check both ports are listening:** `ss -ltnp | grep -E ':(3000|3001)'`
- **Watch logs:** both processes log to stderr (Python also logs to stdout/uvicorn); set `RUST_LOG=debug` for verbose Rust logs and Python debug logging. The `ensured initial admin user` log line confirms `ostium-web` created the account.
- **Stop the services:** press `Ctrl+C` in each terminal (both handle graceful shutdown).
- **Reset a local dev database completely** (deletes users, providers, encrypted keys, wallets, usage):
  ```bash
  ./run.sh stop                       # always stop processes before deleting DB files
  rm -f data/ostium.db data/ostium.db-shm data/ostium.db-wal
  ./run.sh start                      # automatically creates a fresh DB, applies migrations, seeds admin
  ```
  A fresh database is created automatically on the next boot by the shared SQL migrations; `./run.sh`
  also re-seeds the initial admin from `OSTIUM_ADMIN_EMAIL`/`OSTIUM_ADMIN_PASSWORD` (defaults shown
  above). Keep the same `data/.enc_key` (or let `run.sh` regenerate it if you don't need old encrypted
  provider keys). Never delete DB files while the gateway or webapp is running.
- **Optional one-file launcher:** write a local `data/dev.env` (the `data/` directory is git-ignored) and source it in both terminals:
  ```bash
  cat > data/dev.env <<EOF
  export OSTIUM_DATABASE_URL="sqlite://$(pwd)/data/ostium.db"
  export OSTIUM_ENCRYPTION_KEY="$(cat data/.enc_key)"
  export OSTIUM_ADMIN_EMAIL="admin@ostium.local"
  export OSTIUM_ADMIN_PASSWORD="replace-with-a-unique-strong-password"
  export OSTIUM_WEB_BIND="127.0.0.1:3001"
  export OSTIUM_GATEWAY_BIND="127.0.0.1:3000"
  export OSTIUM_AUTH_RATE_LIMIT_PER_MIN=60
  EOF
  chmod 600 data/dev.env
  source data/dev.env   # run in both terminals before starting the binaries
  ```

---

## 4. Step-by-Step Initial Configuration (Providers, Auto-Markup, Targets & Keys)

You can configure Ostium through the browser UI at **`http://127.0.0.1:3001`** (sign in → click **Admin Console** at `/admin`), or via the Admin JSON API. Both paths are shown below.

### Step 4.1 — Sign In as Admin

**Browser:** Open `http://127.0.0.1:3001`, enter `admin@ostium.local` and your password, click **Sign In**, then click **Admin Console**.

**Or via `curl` (saving session cookies + CSRF token):**

```bash
CSRF=$(curl -s -c /tmp/ostium_cookies.txt http://127.0.0.1:3001/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"admin@ostium.local","password":"replace-with-your-admin-password"}' \
  | jq -r '.csrf_token')
echo "CSRF token: $CSRF"
```

### Step 4.2 — Add an Upstream Provider & Sync Upstream Prices

Add any OpenAI-compatible upstream provider (e.g., Relace, OpenRouter, RedPill, Together, LiteLLM, vLLM):

**Browser (`/admin` → Upstream Providers):**
1. Enter Name (`Relace`), Slug (`relace`), Base URL (`https://models.relace.ai/v1`), and Upstream API Key (`rlc-...`).
2. Click **+ Add Provider**.
3. Click **Sync `/models` & Reprice** next to the provider to import all upstream models and their per-token costs.

**Or via `curl`:**

```bash
# 1. Create provider (API key is encrypted with AES-256-GCM before touching SQLite)
PROV_ID=$(curl -s -b /tmp/ostium_cookies.txt http://127.0.0.1:3001/admin/api/providers \
  -H "Content-Type: application/json" \
  -H "X-CSRF-Token: $CSRF" \
  -d '{
    "name": "Relace",
    "slug": "relace",
    "base_url": "https://models.relace.ai/v1",
    "api_key": "rlc-your-upstream-key",
    "timeout_ms": 180000,
    "stream_usage": true,
    "enabled": true
  }' | jq -r '.id')

# 2. Fetch GET {base_url}/models to import upstream models & reported prices
curl -s -b /tmp/ostium_cookies.txt -X POST \
  "http://127.0.0.1:3001/admin/api/providers/${PROV_ID}/sync" \
  -H "Content-Type: application/json" \
  -H "X-CSRF-Token: $CSRF" \
  -d '{}' | jq .

# 3. List imported provider_models to find the provider_model_id you want to route to
curl -s -b /tmp/ostium_cookies.txt http://127.0.0.1:3001/admin/api/provider-models | jq .
```

> **Note:** If an upstream provider does not report pricing in `GET /models`, you can set or override its cost manually (USD per 1M tokens) via `POST /admin/api/provider-models` — rows marked `cost_source = 'manual'` are preserved across future `/models` syncs unless `force_overwrite_manual: true` is passed.

### Step 4.3 — Configure Global Automatic Price Sync & Default 50% + Fixed Markup

Enable background provider price polling (`ostium-gateway` checks all enabled providers every `auto_price_sync_interval_sec`) and configure your default markup policy:

```bash
curl -s -b /tmp/ostium_cookies.txt -X POST http://127.0.0.1:3001/admin/api/settings \
  -H "Content-Type: application/json" \
  -H "X-CSRF-Token: $CSRF" \
  -d '{
    "auto_price_sync_enabled": true,
    "auto_price_sync_interval_sec": 3600,
    "default_markup_percent": "50",
    "default_fixed_input_per_million": "0.02",
    "default_fixed_output_per_million": "0.05",
    "default_fixed_cached_input_per_million": "0.002"
  }' | jq .
```

How the hybrid markup formula works for every token bucket (`input`, `output`, `cached_input`, `cache_write`):

```text
sell_price = round_half_up(upstream_cost * (1 + markup_percent / 100)) + fixed_per_1M_addon
```

- Example: Upstream reports `$0.10 / 1M` input, `$0.40 / 1M` output, `$0.002 / 1M` cached.
- With **50% markup + fixed `+$0.02` in / `+$0.05` out / `+$0.002` cached per 1M**:
  - Public Input sell price: `$0.10 × 1.50 + $0.02 = $0.17 / 1M`
  - Public Output sell price: `$0.40 × 1.50 + $0.05 = $0.65 / 1M`
  - Public Cached sell price: `$0.002 × 1.50 + $0.002 = $0.005 / 1M`

### Step 4.4 — Publish a Public Model & Attach Upstream Target(s)

Create a public model slug (what your users pass in `"model": "..."`) and link one or more `provider_models` with weights (`1..=100`):

```bash
# 1. Create the public model with auto-markup enabled (50% + fixed in/out/cached add-ons)
MODEL_ID=$(curl -s -b /tmp/ostium_cookies.txt -X POST http://127.0.0.1:3001/admin/api/models \
  -H "Content-Type: application/json" \
  -H "X-CSRF-Token: $CSRF" \
  -d '{
    "slug": "deepseek-v4.1-flash",
    "display_name": "DeepSeek V4.1 Flash",
    "description": "Fast coding and agent model with prompt caching.",
    "context_length": 1048576,
    "max_output_tokens": 65536,
    "auto_markup_enabled": true,
    "markup_percent": "50",
    "fixed_input_per_million": "0.02",
    "fixed_output_per_million": "0.05",
    "fixed_cached_input_per_million": "0.002",
    "auto_price_basis": "max",
    "enabled": true,
    "sort_order": 1
  }' | jq -r '.id')

# 2. Link upstream provider_model_id (replace 1 with the id from /admin/api/provider-models)
#    Linking immediately computes the marked-up selling price and bumps catalog_version!
curl -s -b /tmp/ostium_cookies.txt -X POST \
  "http://127.0.0.1:3001/admin/api/models/${MODEL_ID}/targets" \
  -H "Content-Type: application/json" \
  -H "X-CSRF-Token: $CSRF" \
  -d '{
    "provider_model_id": 1,
    "weight": 100,
    "priority": 0,
    "enabled": true
  }' | jq .
```

Verify the public RedPill-style priced catalog on the gateway (`:3000`) — notice your marked-up selling prices are shown and **zero upstream provider details are exposed**:

```bash
curl -s http://127.0.0.1:3000/v1/models | jq .
```

### Step 4.5 — Create a User API Key & Send Your First Request

Open `http://127.0.0.1:3001/app` (or sign up a customer account) and click **+ Create API Key**, or run:

```bash
API_KEY=$(curl -s -b /tmp/ostium_cookies.txt -X POST http://127.0.0.1:3001/api/keys \
  -H "Content-Type: application/json" \
  -H "X-CSRF-Token: $CSRF" \
  -d '{"name":"Local Test Key"}' | jq -r '.secret')
echo "Your API key (save now, shown once): $API_KEY"
```

Call the gateway (`:3000`):

```bash
curl http://127.0.0.1:3000/v1/chat/completions \
  -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "deepseek-v4.1-flash",
    "messages": [{"role": "user", "content": "Say hello in one short sentence."}],
    "stream": false
  }'
```

### Step 4.6 — Confirm the Full Request Flow Worked

After the call above succeeds, verify each layer:

```bash
# 1. Your own recent requests (session cookie):
curl -s -b /tmp/ostium_cookies.txt http://127.0.0.1:3001/api/usage | jq .

# 2. Admin overview — revenue, upstream cost, margin, recent usage:
curl -s -b /tmp/ostium_cookies.txt http://127.0.0.1:3001/admin/api/overview | jq .

# 3. Priced public model object with ETag:
curl -si http://127.0.0.1:3000/v1/models/deepseek-v4.1-flash | head -20

# 4. Streaming SSE smoke check (tokens arrive incrementally, ending with [DONE]):
curl -N http://127.0.0.1:3000/v1/chat/completions \
  -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"deepseek-v4.1-flash","messages":[{"role":"user","content":"Count 1 to 5"}],"stream":true}'
```

What you should see:
- The `/v1/models` response shows **your marked-up selling prices** and **no** upstream provider slug, base URL, or raw cost.
- `/api/usage` records the call with token buckets (`input_tokens`, `cached_input_tokens`, `output_tokens`), `charge_nano`, `cost_nano`, and `margin_nano`.
- The catalog's `ETag` changes automatically whenever a provider price sync changes at least one selling rate.

---

## 5. Connecting Client SDKs & Coding Agents

> **User-facing page:** signed-in users (and anyone visiting) can open **`http://127.0.0.1:3001/docs`** (or `https://app.<domain>/docs`) for copyable snippets for **curl, OpenAI Python/Node SDK, Anthropic SDK, Claude Code, OpenAI Codex CLI, and OpenCode**, with a dynamic model selector and current prices. Set `OSTIUM_PUBLIC_GATEWAY_URL=https://api.<domain>` in production so the page shows the public gateway base URL (local default `http://127.0.0.1:3000`).

### Anthropic SDK & Claude Code

- Anthropic SDK: `base_url="http://127.0.0.1:3000"` (no `/v1` suffix in `base_url`), `api_key="sk-ost-..."`; endpoints `POST /v1/messages` + `POST /v1/messages/count_tokens`.
- Claude Code:
  ```bash
  export ANTHROPIC_BASE_URL="http://127.0.0.1:3000"
  export ANTHROPIC_AUTH_TOKEN="sk-ost-..."
  export ANTHROPIC_MODEL="deepseek-v4.1-flash-1214"
  export ANTHROPIC_SMALL_FAST_MODEL="deepseek-v4.1-flash-1214"
  claude
  ```
- OpenAI Codex CLI (`~/.codex/config.toml`):
  ```toml
  model = "deepseek-v4.1-flash-1214"
  model_provider = "ostium"

  [model_providers.ostium]
  name = "Ostium"
  base_url = "http://127.0.0.1:3000/v1"
  env_key = "OSTIUM_API_KEY"
  wire_api = "chat"
  ```
  then `export OSTIUM_API_KEY="sk-ost-..." && codex`.
- OpenCode (`opencode.json`):
  ```json
  {
    "$schema": "https://opencode.ai/config.json",
    "provider": {
      "ostium": {
        "npm": "@ai-sdk/openai-compatible",
        "name": "Ostium",
        "options": { "baseURL": "http://127.0.0.1:3000/v1", "apiKey": "sk-ost-..." },
        "models": { "deepseek-v4.1-flash-1214": { "name": "deepseek-v4.1-flash-1214" } }
      }
    }
  }
  ```

### OpenAI Python SDK

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:3000/v1",  # or https://api.yourdomain.com/v1
    api_key="sk-ost-...",
)

stream = client.chat.completions.create(
    model="deepseek-v4.1-flash",
    messages=[{"role": "user", "content": "Write a binary search in Rust."}],
    stream=True,
    extra_headers={"X-Ostium-Session": "my-coding-session-1"},  # optional explicit sticky-cache hint
)
for chunk in stream:
    if chunk.choices and chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="", flush=True)
```

> **Tip on Cache Affinity:** Even without `X-Ostium-Session`, Ostium automatically hashes `(system prompt, first user message, tool names)` or reads `prompt_cache_key` / `user` so multi-turn conversations stay pinned to the same upstream provider and hit discounted cached-input pricing!

### OpenAI Node / TypeScript SDK

```ts
import OpenAI from "openai";

const client = new OpenAI({
  baseURL: "http://127.0.0.1:3000/v1",
  apiKey: process.env.OSTIUM_API_KEY,
});

const res = await client.chat.completions.create({
  model: "deepseek-v4.1-flash",
  messages: [{ role: "user", content: "Hello from TypeScript!" }],
});
console.log(res.choices[0].message.content);
```

### OpenCode (`opencode.json`)

```json
{
  "$schema": "https://opencode.ai/config.json",
  "providers": {
    "ostium": {
      "name": "Ostium",
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "https://api.yourdomain.com/v1",
        "apiKey": "sk-ost-..."
      },
      "discovery": { "format": "openai" }
    }
  }
}
```

---

## 6. Switching from Shadow Billing to Live Wallet Billing

By default on a fresh database, `shadow_billing_enabled` is **`false`** (live billing): users need wallet credit and requests atomically hold/settle funds. Admins can explicitly enable shadow mode in **Admin → Settings** for reconciliation testing (token usage, charges, costs, and margins are recorded in `usage_events`, while `$0` balance accounts can test without `402 Payment Required`).

When you are ready to enforce live prepaid wallet balances:

1. **Credit a user's wallet** (audited append-only ledger entry — replace `1` with the target user's id from `GET /admin/api/users`):
   ```bash
   curl -s -b /tmp/ostium_cookies.txt -X POST \
     "http://127.0.0.1:3001/admin/api/users/1/credits" \
     -H "Content-Type: application/json" \
     -H "X-CSRF-Token: $CSRF" \
     -d '{"amount_usd":"25.00","kind":"topup","reason":"Initial prepaid deposit"}' | jq .
   ```
2. **Disable shadow billing** (Admin-only):
   ```bash
   curl -s -b /tmp/ostium_cookies.txt -X POST http://127.0.0.1:3001/admin/api/settings \
     -H "Content-Type: application/json" \
     -H "X-CSRF-Token: $CSRF" \
     -d '{"shadow_billing_enabled": false}' | jq .
   ```

Once `shadow_billing_enabled` is `false`:
- Requests from users with insufficient balance receive `HTTP 402` (`insufficient_balance`).
- Oversized `max_tokens` requests are automatically clamped to what the user's available balance can afford (down to `min_output_floor = 16` tokens).
- Every completed request deducts `charge_nano` from `wallets.available_nano` and writes a matching `ledger_entries(kind='usage')` row atomically.

---

## 7. Production VPS Deployment (Linux + systemd + Caddy + Litestream)

Recommended host: Ubuntu 24.04 / Debian 12 VPS with **2–4 vCPU, 4–8 GB RAM, and local NVMe SSD**.

### Step 7.1 — Create System User, Directories & Environment File

```bash
sudo useradd --system --home /var/lib/ostium --shell /usr/sbin/nologin ostium
sudo mkdir -p /opt/ostium/bin /var/lib/ostium /etc/ostium
sudo chown -R ostium:ostium /var/lib/ostium
sudo chmod 700 /var/lib/ostium

# Install the Rust gateway binary and the Python webapp
# Source checkout: build first (`make build`); prebuilt archive: replace source paths with ./ostium-gateway, ./webapp, ./migrations
sudo cp target/release/ostium-gateway /opt/ostium/bin/
sudo chmod 755 /opt/ostium/bin/ostium-gateway
sudo rm -rf /opt/ostium/webapp /opt/ostium/migrations
sudo cp -r webapp /opt/ostium/webapp
sudo cp -r migrations /opt/ostium/migrations
sudo chown -R ostium:ostium /opt/ostium/migrations
sudo rm -rf /opt/ostium/webapp/.pytest_cache
sudo find /opt/ostium/webapp -type d -name __pycache__ -prune -exec rm -rf {} +
sudo chown -R ostium:ostium /opt/ostium/webapp
sudo python3 -m venv /opt/ostium/venv
sudo /opt/ostium/venv/bin/pip install --upgrade pip
sudo /opt/ostium/venv/bin/pip install -r /opt/ostium/webapp/requirements.txt
sudo chown -R ostium:ostium /opt/ostium/venv
```

Create `/etc/ostium/ostium.env` (`chmod 600`):

```ini
OSTIUM_DATABASE_URL=sqlite:///var/lib/ostium/ostium.db
OSTIUM_ENCRYPTION_KEY=<paste-output-of-openssl-rand-hex-32>
OSTIUM_GATEWAY_BIND=127.0.0.1:3000
OSTIUM_WEB_BIND=127.0.0.1:3001
OSTIUM_SECURE_COOKIES=true
OSTIUM_ADMIN_EMAIL=admin@yourdomain.com
OSTIUM_ADMIN_PASSWORD=<strong-initial-admin-password>
OSTIUM_AUTH_RATE_LIMIT_PER_MIN=60
RUST_LOG=info
```

```bash
sudo chown root:ostium /etc/ostium/ostium.env
sudo chmod 640 /etc/ostium/ostium.env
```

> *(After first boot creates your admin account, you may remove `OSTIUM_ADMIN_PASSWORD` from `/etc/ostium/ostium.env`.)*

### Step 7.2 — `systemd` Service Units

Create `/etc/systemd/system/ostium-web.service`:

```ini
[Unit]
Description=Ostium Control Plane (Python FastAPI webapp)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=ostium
Group=ostium
WorkingDirectory=/opt/ostium/webapp
EnvironmentFile=/etc/ostium/ostium.env
Environment=PYTHONPATH=/opt/ostium/webapp
Environment=PYTHONUNBUFFERED=1
ExecStart=/opt/ostium/venv/bin/python -m ostium_web
# Or with multiple workers behind uvicorn:
# ExecStart=/opt/ostium/venv/bin/uvicorn ostium_web.main:app --host 127.0.0.1 --port 3001 --workers 2 --proxy-headers
Restart=always
RestartSec=2
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/ostium

[Install]
WantedBy=multi-user.target
```

Create `/etc/systemd/system/ostium-gateway.service`:

```ini
[Unit]
Description=Ostium Data-Plane LLM API Gateway
After=network-online.target ostium-web.service
Wants=network-online.target

[Service]
Type=simple
User=ostium
Group=ostium
WorkingDirectory=/var/lib/ostium
EnvironmentFile=/etc/ostium/ostium.env
ExecStart=/opt/ostium/bin/ostium-gateway
Restart=always
RestartSec=2
LimitNOFILE=65535
TimeoutStopSec=90
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/ostium

[Install]
WantedBy=multi-user.target
```

Enable and start both services:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now ostium-web ostium-gateway
sudo systemctl status ostium-web ostium-gateway
```

### Step 7.3 — Caddy Reverse Proxy (Automatic HTTPS + Unbuffered SSE Streaming)

Point DNS `A`/`AAAA` records for `yourdomain.com`, `app.yourdomain.com`, and `api.yourdomain.com` to your VPS IP, then configure `/etc/caddy/Caddyfile`:

```caddyfile
yourdomain.com, app.yourdomain.com {
    encode zstd gzip
    request_body {
        max_size 2MB
    }
    header {
        Strict-Transport-Security "max-age=31536000; includeSubDomains"
        X-Content-Type-Options "nosniff"
        X-Frame-Options "DENY"
        Referrer-Policy "strict-origin-when-cross-origin"
    }
    reverse_proxy 127.0.0.1:3001
}

api.yourdomain.com {
    # IMPORTANT: Do NOT enable gzip/zstd compression on SSE streams,
    # and set flush_interval -1 so tokens stream immediately chunk-by-chunk!
    request_body {
        max_size 8MB
    }
    header {
        Strict-Transport-Security "max-age=31536000; includeSubDomains"
        X-Content-Type-Options "nosniff"
    }
    reverse_proxy 127.0.0.1:3000 {
        flush_interval -1
        transport http {
            read_timeout 600s
            write_timeout 600s
        }
    }
}
```

Reload Caddy:

```bash
sudo systemctl reload caddy
```

### Step 7.4 — Continuous SQLite Backup with Litestream

Configure `/etc/litestream.yml` to continuously stream WAL frames to private S3 / Cloudflare R2 / Backblaze B2 storage:

```yaml
dbs:
  - path: /var/lib/ostium/ostium.db
    replicas:
      - type: s3
        bucket: your-private-ostium-backups
        path: prod/ostium.db
        endpoint: https://<accountid>.r2.cloudflarestorage.com
        access-key-id: ${LITESTREAM_ACCESS_KEY_ID}
        secret-access-key: ${LITESTREAM_SECRET_ACCESS_KEY}
        sync-interval: 1s
        snapshot-interval: 6h
        retention: 168h
```

---

## 8. Environment Variable Reference

| Variable | Used By | Required | Default | Description |
|---|---|---|---|---|
| `OSTIUM_DATABASE_URL` | both | Recommended | `sqlite://data/ostium.db` | Path to shared SQLite database (`sqlite:///abs/path.db` or `sqlite://rel/path.db`). |
| `OSTIUM_ENCRYPTION_KEY` | both | **Yes (always)** | — (fail-closed; dev opt-in `OSTIUM_ALLOW_INSECURE_DEV_KEY=1`) | 64-char hex (32 bytes), 32-byte base64, or high-entropy secret for AES-256-GCM provider key encryption. |
| `OSTIUM_ALLOW_PRIVATE_UPSTREAMS` | both | `false` | `false` | Set `1` to allow self-hosted loopback/private upstreams; link-local/metadata IPs remain blocked. |
| `OSTIUM_GATEWAY_BIND` | `ostium-gateway` | No | `127.0.0.1:3000` | Data-plane bind socket address. |
| `OSTIUM_WEB_BIND` | `ostium-web` | No | `127.0.0.1:3001` | Control-plane bind socket address. |
| `OSTIUM_ADMIN_EMAIL` | `ostium-web` | First boot | — | Email for initial seeded `admin` user (idempotent if already created). |
| `OSTIUM_ADMIN_PASSWORD` | `ostium-web` | First boot | — | Password (min 8 chars) for initial seeded `admin` user. |
| `OSTIUM_SECURE_COOKIES` | `ostium-web` | Yes (HTTPS) | `false` | Set `true` behind HTTPS reverse proxy so session cookies carry `; Secure`. |
| `OSTIUM_AUTH_RATE_LIMIT_PER_MIN` | `ostium-web` | No | `60` | Per-IP sliding-window limit for login/signup attempts per minute. |
| `OSTIUM_MIGRATIONS_DIR` | `ostium-web` | No | auto-detected | Override path to shared `migrations/*.sql` directory. |
| `OSTIUM_PUBLIC_GATEWAY_URL` | `ostium-web` | No | derived (`https://api.<root>` / local `:3000`) | Public gateway base URL shown on `/docs`. |
| `RUST_LOG` | both | No | `info` | Log verbosity (`debug` enables verbose mode in both processes). |

---

## 9. Backup, Restore & Maintenance Runbook

- **Create a hot consistent local SQLite snapshot** (safe while Ostium is running in WAL mode):
  ```bash
  sqlite3 /var/lib/ostium/ostium.db "VACUUM INTO '/var/lib/ostium/snapshot-$(date +%Y%m%d-%H%M%S).db';"
  ```
- **Restore from Litestream on a fresh host**:
  ```bash
  sudo systemctl stop ostium-gateway ostium-web
  sudo -u ostium litestream restore -o /var/lib/ostium/ostium.db s3://your-private-ostium-backups/prod/ostium.db
  sudo systemctl start ostium-web ostium-gateway
  ```
- **Promote an existing registered user to `maintainer` or `admin`**:
  ```bash
  curl -s -b /tmp/ostium_cookies.txt -X POST \
    "https://app.yourdomain.com/admin/api/users/<USER_ID>/role" \
    -H "Content-Type: application/json" \
    -H "X-CSRF-Token: $CSRF" \
    -d '{"role":"maintainer","reason":"Onboarded operations staff"}'
  ```

---

## 10. Troubleshooting

| Symptom | Cause & Fix |
|---|---|
| `decryption failed (wrong encryption key / corrupted ciphertext)` | `ostium-web` and `ostium-gateway` were started with different `OSTIUM_ENCRYPTION_KEY` values. Ensure both read the exact same `/etc/ostium/ostium.env`. |
| `ModuleNotFoundError: No module named 'fastapi'` | Activate the virtualenv and install `webapp/requirements.txt` (or run with `/opt/ostium/venv/bin/python` in systemd). |
| `could not locate migrations/0001_initial.sql` | Start `ostium-web` from the repo/archive root (where `migrations/` exists) or set `OSTIUM_MIGRATIONS_DIR=/path/to/migrations`. |
| `403 missing or invalid X-CSRF-Token header` | State-changing `POST`/`DELETE` routes on `ostium-web` require the `X-CSRF-Token` header matching the `ostium_csrf` cookie returned at login. |
| `503 no_healthy_provider` on `/v1/chat/completions` | Either the public model has no enabled target in `model_targets` (`weight > 0`), or the upstream provider URL/API key returned an error. Run `POST /admin/api/providers/{id}/sync` to verify connectivity. |
| Auto-markup skipped with `missing_upstream_cost` | The upstream `/models` payload omitted pricing (`$0` input and output). Ostium's safety guard refused to overwrite your public selling price with `$0`. Set manual provider costs via `POST /admin/api/provider-models`. |
| SSE stream arrives all at once instead of token-by-token | Your reverse proxy is buffering or gzip-compressing `text/event-stream`. Use `flush_interval -1` and omit `encode gzip` on `api.<domain>` (see [Step 7.3](#step-73--caddy-reverse-proxy-automatic-https--unbuffered-sse-streaming)). |
