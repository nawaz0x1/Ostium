# Ostium — Complete Setup & Deployment Guide

This guide walks you step-by-step through setting up **Ostium** locally for development/testing and deploying it in production on a Linux VPS with **systemd**, **Caddy** (automatic HTTPS + SSE streaming support), and **Litestream** (continuous SQLite backups).

> **Repository note:** `main` is a pure Rust workspace (`ostium-core`, `ostium-store`, `ostium-gateway`, `ostium-web`). The legacy single-binary C prototype was removed from `main` to avoid confusion and remains available only in the `v0.1.0-alpha` git tag.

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

Ostium runs as **two lightweight Rust binaries** sharing **one SQLite (WAL) database**:

| Binary | Default Bind | Public Hostname | Purpose |
|---|---|---|---|
| `ostium-web` | `127.0.0.1:3001` | `<domain>` & `app.<domain>` | Landing page, signup/login, user dashboard (API keys, wallet balance, usage), and `/admin` staff console (providers, `/models` sync, 50% + fixed-point auto-markup, targets, credits, roles, settings). |
| `ostium-gateway` | `127.0.0.1:3000` | `api.<domain>` | High-concurrency OpenAI-compatible data plane (`GET /v1/models`, `POST /v1/chat/completions`, JSON + SSE streaming), sticky cache-affinity routing, pre-first-byte failover, and background provider price sync. |

Because the binaries are separate, restarting `ostium-web` for UI or admin updates **never drops active SSE inference streams** on `ostium-gateway`.

---

## 2. Prerequisites

- **OS:** Linux (x86_64 or aarch64), macOS, or WSL2.
- **Rust Toolchain:** Rust `1.85+` (Edition 2024 supported). Install via [rustup](https://rustup.rs):
  ```bash
  curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh
  source "$HOME/.cargo/env"
  rustc --version
  ```
- **Utilities:** `openssl` (to generate secrets), `curl`, and optionally `jq` and `sqlite3`.
  *(SQLite itself is bundled into Ostium via `libsqlite3-sys`, so no system `-dev` database libraries are required to compile!)*

---

## 3. Local Quickstart (Development)

### Step 3.1 — Clone & Verify the Build

```bash
git clone https://github.com/nawaz0x1/Ostium.git
cd Ostium

# Optional: run the same checks CI runs (fmt + clippy -D warnings + all tests)
make check

# Build optimized release binaries
make build        # equivalent to: cargo build --release --workspace
```

Compiled binaries are placed in:
- `./target/release/ostium-web`
- `./target/release/ostium-gateway`

> **Using a prebuilt release archive instead of building from source?** Download the `ostium-v*-linux-x86_64.tar.gz` asset from the GitHub Releases page, verify its `.sha256` file, extract it, and run `./ostium-web` / `./ostium-gateway` directly — SQLite is statically bundled, so no `-dev` packages are needed. SQL migrations are compiled into `ostium-store` via `sqlx::migrate!("../../migrations")`; the `migrations/` folder in the archive is included for reference/auditing and is not required at runtime.

### Step 3.2 — Generate Your Master Encryption Key

Ostium encrypts upstream provider API keys in SQLite using **AES-256-GCM** (`OSTIUM_ENCRYPTION_KEY`). Generate a 32-byte hex secret once and use the **exact same key** for both `ostium-web` and `ostium-gateway`:

```bash
mkdir -p data
openssl rand -hex 32 > data/.enc_key
chmod 600 data/.enc_key
```

> **Important:** Back up `OSTIUM_ENCRYPTION_KEY` in a password manager in production. If you lose it, encrypted upstream provider API keys in SQLite cannot be decrypted and would need to be re-entered.

### Step 3.3 — Start `ostium-web` (Control Plane on `:3001`)

In **Terminal 1**:

```bash
export OSTIUM_DATABASE_URL="sqlite://data/ostium.db"
export OSTIUM_ENCRYPTION_KEY="$(cat data/.enc_key)"
export OSTIUM_WEB_BIND="127.0.0.1:3001"
export OSTIUM_ADMIN_EMAIL="admin@ostium.local"
export OSTIUM_ADMIN_PASSWORD="ChangeMeStrongPassword123!"

./target/release/ostium-web
```

On first boot, `ostium-web` creates `data/ostium.db` in WAL mode, runs embedded SQL migrations (`migrations/0001_initial.sql`), and seeds your initial `admin` user (`admin@ostium.local`).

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
- **Watch logs:** both binaries log to stderr; prefix commands with `RUST_LOG=ostium_gateway=debug,ostium_store=debug,ostium_web=debug` for more detail. The seeded admin log line confirms `ostium-web` created the account.
- **Stop the services:** press `Ctrl+C` in each terminal (both handle graceful shutdown).
- **Reset a local dev database completely** (deletes users, providers, encrypted keys, wallets, usage):
  ```bash
  rm -f data/ostium.db data/ostium.db-shm data/ostium.db-wal
  ```
  Then restart Step 3.3 (and keep the same `data/.enc_key`).
- **Optional one-file launcher:** write a local `data/dev.env` (the `data/` directory is git-ignored) and source it in both terminals:
  ```bash
  cat > data/dev.env <<EOF
  export OSTIUM_DATABASE_URL="sqlite://$(pwd)/data/ostium.db"
  export OSTIUM_ENCRYPTION_KEY="$(cat data/.enc_key)"
  export OSTIUM_ADMIN_EMAIL="admin@ostium.local"
  export OSTIUM_ADMIN_PASSWORD="ChangeMeStrongPassword123!"
  export OSTIUM_WEB_BIND="127.0.0.1:3001"
  export OSTIUM_GATEWAY_BIND="127.0.0.1:3000"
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
  -d '{"email":"admin@ostium.local","password":"ChangeMeStrongPassword123!"}' \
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

By default on a fresh database, `shadow_billing_enabled` is **`true`** (M1 reconciliation mode: token usage, charges, upstream costs, and margins are computed and recorded in `usage_events`, while `$0` balance accounts can test without `402 Payment Required`).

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

# Copy compiled release binaries
sudo cp target/release/ostium-gateway target/release/ostium-web /opt/ostium/bin/
sudo chmod 755 /opt/ostium/bin/ostium-gateway /opt/ostium/bin/ostium-web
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
RUST_LOG=ostium_gateway=info,ostium_web=info,ostium_store=info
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
Description=Ostium Control Plane & Admin Web Server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=ostium
Group=ostium
WorkingDirectory=/var/lib/ostium
EnvironmentFile=/etc/ostium/ostium.env
ExecStart=/opt/ostium/bin/ostium-web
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
| `OSTIUM_ENCRYPTION_KEY` | both | **Yes (prod)** | Dev fallback (warns) | 64-char hex (32 bytes), 32-byte base64, or high-entropy secret for AES-256-GCM provider key encryption. |
| `OSTIUM_GATEWAY_BIND` | `ostium-gateway` | No | `127.0.0.1:3000` | Data-plane bind socket address. |
| `OSTIUM_WEB_BIND` | `ostium-web` | No | `127.0.0.1:3001` | Control-plane bind socket address. |
| `OSTIUM_ADMIN_EMAIL` | `ostium-web` | First boot | — | Email for initial seeded `admin` user (idempotent if already created). |
| `OSTIUM_ADMIN_PASSWORD` | `ostium-web` | First boot | — | Password (min 8 chars) for initial seeded `admin` user. |
| `OSTIUM_SECURE_COOKIES` | `ostium-web` | Yes (HTTPS) | `false` | Set `true` behind HTTPS reverse proxy so session cookies carry `; Secure`. |
| `RUST_LOG` | both | No | `info` | `tracing` log filter (e.g. `ostium_gateway=info,ostium_store=info`). |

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
| `decryption failed (wrong OSTIUM_ENCRYPTION_KEY)` | `ostium-web` and `ostium-gateway` were started with different `OSTIUM_ENCRYPTION_KEY` values. Ensure both read the exact same `/etc/ostium/ostium.env`. |
| `403 missing or invalid X-CSRF-Token header` | State-changing `POST`/`DELETE` routes on `ostium-web` require the `X-CSRF-Token` header matching the `ostium_csrf` cookie returned at login. |
| `503 no_healthy_provider` on `/v1/chat/completions` | Either the public model has no enabled target in `model_targets` (`weight > 0`), or the upstream provider URL/API key returned an error. Run `POST /admin/api/providers/{id}/sync` to verify connectivity. |
| Auto-markup skipped with `missing_upstream_cost` | The upstream `/models` payload omitted pricing (`$0` input and output). Ostium's safety guard refused to overwrite your public selling price with `$0`. Set manual provider costs via `POST /admin/api/provider-models`. |
| SSE stream arrives all at once instead of token-by-token | Your reverse proxy is buffering or gzip-compressing `text/event-stream`. Use `flush_interval -1` and omit `encode gzip` on `api.<domain>` (see [Step 7.3](#step-73--caddy-reverse-proxy-automatic-https--unbuffered-sse-streaming)). |
