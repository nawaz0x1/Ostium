# Ostium Operations & Runbook

Companion to [`SETUP.md`](SETUP.md) (installation/deployment) and [`ARCHITECTURE.md`](ARCHITECTURE.md) (design). This covers day-to-day operation, monitoring, backups, troubleshooting and incident handling.

---

> **Server deployment & file retention:** see [`DEPLOYMENT.md`](DEPLOYMENT.md) for release-archive/Git deployment, required `migrations/`, **Cloudflare Tunnel** public access, what can be deleted vs must be kept, and DB migration/reset rules.
>
> **Upgrades and feature releases:** follow [`UPGRADING.md`](UPGRADING.md) — back up the DB + `.enc_key`, keep migrations additive, preserve `/v1` API/model-slug compatibility, and use the pre-deploy checklist so existing users and keys are unaffected.

## 1. Local / Development Run Commands

Quickest boot for the whole system: `./run.sh start` (add `status`, `logs`, `stop`, `restart`). Details in [`SETUP.md`](SETUP.md) §3; manual commands below.

```bash
# Rust gateway release build
make build                       # target/release/ostium-gateway

# Python webapp dependencies (one-time)
python3 -m venv .venv && source .venv/bin/activate
pip install -r webapp/requirements-dev.txt

# Run Rust gateway (:3000)
export OSTIUM_DATABASE_URL="sqlite://data/ostium.db"
export OSTIUM_ENCRYPTION_KEY="$(cat data/.enc_key)"
./target/release/ostium-gateway

# Run Python control plane (:3001) in a second terminal
source .venv/bin/activate
export OSTIUM_DATABASE_URL="sqlite://data/ostium.db"
export OSTIUM_ENCRYPTION_KEY="$(cat data/.enc_key)"
export OSTIUM_ADMIN_EMAIL="admin@ostium.local"
export OSTIUM_ADMIN_PASSWORD="replace-with-your-admin-password"
PYTHONPATH=webapp python3 -m ostium_web
```

Health checks:
```bash
curl -sf http://127.0.0.1:3001/health   # ostium-web
curl -sf http://127.0.0.1:3000/health   # ostium-gateway (shows catalog_version/models_enabled)
```

## 2. Production Service Layout

- `ostium-web.service`: `/opt/ostium/venv/bin/python -m ostium_web`, `WorkingDirectory=/opt/ostium/webapp`, `PYTHONPATH=/opt/ostium/webapp`, `EnvironmentFile=/etc/ostium/ostium.env`, bind `127.0.0.1:3001`.
- `ostium-gateway.service`: `/opt/ostium/bin/ostium-gateway`, bind `127.0.0.1:3000`, `TimeoutStopSec=90` for graceful stream drain, `LimitNOFILE=65535`.
- `migrations/` copied to `/opt/ostium/migrations` (or set `OSTIUM_MIGRATIONS_DIR`).
- Caddy: `yourdomain.com` + `app.yourdomain.com` → `127.0.0.1:3001`; `api.yourdomain.com` → `127.0.0.1:3000` with `flush_interval -1` and no gzip/zstd on SSE.
- Systemd status/logs: `sudo journalctl -u ostium-web -f`, `sudo journalctl -u ostium-gateway -f`.

## 3. Monitoring Checklist

| Check | How |
|---|---|
| Processes alive | `systemctl is-active ostium-web ostium-gateway`; `curl /health` on both |
| Catalog sync | `/admin` Overview shows health; `curl http://127.0.0.1:3000/health` shows `catalog_version`, `models_enabled` |
| Provider connectivity | Admin Console → Overview/Providers → Test / Test All Providers; health persisted in `provider_health` |
| Upstream failures | Gateway logs `upstream transport failure`, `cooldown`; usage events status codes |
| Margin risk | Admin Console Models show `SELL < COST!` badge; `/admin/api/models` `has_margin_warning` |
| Billing | Admin Overview revenue vs upstream cost/margin; check `usage_events.shadow_billed` |
| Audit | `/admin` Audit Log or `/admin/api/audit-log` |
| DB/WAL | `ls -lh data/ostium.db*`; `PRAGMA wal_checkpoint`; Litestream replication lag |
| Disk/free memory | Host monitoring; `journalctl` for SQLite busy/overflow errors |

## 4. Enabling Live Billing

Fresh DBs default to `shadow_billing_enabled=true` (metering recorded, wallets untouched). To enforce prepaid balances:
1. Credit user wallets (Admin → Users → Credits / Set Balance or `POST /admin/api/users/{id}/credits`).
2. Admin → Settings & Pricing → uncheck **Shadow billing** and save (or `POST /admin/api/settings {"shadow_billing_enabled": false}`).
3. Verify a low-balance user gets `402 insufficient_balance`; `max_tokens` clamp works; ledger sum matches `available + reserved`.

## 5. Backup, Restore & Upgrade

- **Hot snapshot** (safe while running in WAL mode):
  ```bash
  sqlite3 /var/lib/ostium/ostium.db "VACUUM INTO '/var/lib/ostium/snapshot-$(date +%Y%m%d-%H%M%S).db';"
  ```
- **Litestream** continuous replication configured in `/etc/litestream.yml`; restore:
  ```bash
  sudo systemctl stop ostium-gateway ostium-web
  sudo -u ostium litestream restore -o /var/lib/ostium/ostium.db s3://<bucket>/prod/ostium.db
  sudo systemctl start ostium-web ostium-gateway
  ```
- **Config backup**: Admin → Import/Export → Export Config JSON (provider secrets excluded by default; use admin secrets export only when migrating providers, delete after use).
- **Upgrade**: copy new `ostium-gateway` binary + `webapp/` + `migrations/`; `pip install -r webapp/requirements.txt`; restart `ostium-web` and `ostium-gateway`. Python and Rust apply additive migrations idempotently (`0001_initial.sql`, `0002_control_plane.sql`). Rolling back the Python webapp only needs the previous release binary/venv; DB remains compatible.
- **Encryption key**: back up `OSTIUM_ENCRYPTION_KEY` offline. Losing it makes encrypted provider keys unrecoverable (re-enter provider keys).

## 6. Troubleshooting Quick Reference

| Symptom | Fix |
|---|---|
| Webapp won't start: `No module named fastapi` | Activate venv / point systemd at `/opt/ostium/venv/bin/python`; `pip install -r webapp/requirements.txt` |
| `could not locate migrations/0001_initial.sql` | Run from repo/archive root or copy `migrations/` to `/opt/ostium/migrations` / set `OSTIUM_MIGRATIONS_DIR` |
| Provider test says SSRF/address not allowed | Provider resolves to link-local/metadata address; use a routable/private upstream URL |
| Sync says `Synced 0 model costs` | Provider `/models` lacks recognized pricing fields; set manual costs in Upstream Models; check provider slug/key |
| Auto-markup skipped `missing_upstream_cost` | Upstream reported `$0` input+output; set manual provider costs |
| **CACHED tokens stay 0 even though Affinity = HIT** | **Affinity HIT only means the gateway routed sticky to the same provider; it does not guarantee the upstream cached the prompt.** Upstream prompt caching requires a sufficiently long identical prefix (typically ~1024+ tokens on DeepSeek/Relace; verified live: 2016-token prompt → first call cached 0, second/third calls cached 1536 tokens). Very short prompts (e.g. 9 tokens), changing system/first-message/tool prefixes, or provider-side TTL eviction will show `CACHED 0`. Also the first call only writes cache (`cached=0` is expected); the second identical call should hit. Gateway parses Relace/OpenAI `prompt_tokens_details.cached_tokens` automatically. |
| `SELL < COST` warning | Raise selling price/markup or fix manual cost |
| Gateway 401/403 | Key revoked/disabled/expired, or key allowlist blocks model, or user suspended |
| Gateway 429 | API key RPM/TPM/max_concurrent limit or auth server rate limit; edit in Admin → API Keys |
| `402 insufficient_balance` | Live billing enabled and wallet can't cover prompt estimate + min output floor; top up user |
| `503 no_healthy_provider` | Public model has no enabled/weighted target or upstream provider disabled |
| CSRF 403 | Frontend/curl must send `X-CSRF-Token` matching `ostium_csrf` cookie |
| SSE buffered | Caddy missing `flush_interval -1` / compression on `api` host |

## 7. Security Incident Checklist

1. Disable compromised API keys (Admin → API Keys → Revoke) or user (Admin → Users → Suspend).
2. Rotate `OSTIUM_ENCRYPTION_KEY` requires re-encrypting provider keys (not automated yet): set new key, re-enter provider keys in Admin Console after clearing old values, or restore previous key from backup.
3. Rotate admin password by seeding a new admin email/password or changing via DB/migration tooling (password change UI is M3).
4. Export audit log JSON for forensics; preserve `data/ostium.db`.
5. If provider-secrets export was downloaded, treat as leaked and rotate upstream keys with providers.
6. Review `admin_audit_log`, `ledger_entries`, `usage_events` for unauthorized changes.
