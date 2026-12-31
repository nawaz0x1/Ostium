# Upgrading Ostium Safely (Post-Deploy UI & Feature Changes)

Yes — you can safely change the UI and add features after deploying Ostium. Existing users,
balances, API keys, providers, models and usage history are **not harmed** as long as you follow the
rules below.

> See also: [`SETUP.md`](SETUP.md) for initial deployment, [`OPERATIONS.md`](OPERATIONS.md) for
> backups/restore, monitoring and incidents, and [`ARCHITECTURE.md`](ARCHITECTURE.md) for how the
> Rust gateway and Python webapp share one SQLite WAL database.

---

## Why existing users are generally safe

- **Persistent shared database:** users, wallets, ledger entries, API keys, providers, models,
  usage events, settings and audit history live in `data/ostium.db` (SQLite WAL). Deploying new
  code does **not** wipe or replace the database.
- **UI-only changes live in `webapp/`:** restarting `ostium-web` updates the dashboard/admin/docs
  without touching the Rust gateway. API clients keep working during the webapp restart, and active
  SSE streams on the gateway are unaffected.
- **API keys keep working:** authentication uses the stored `key_hash`, plus optional encrypted
  `api_key_secrets` for copy-later/reveal. New UI features do not invalidate existing keys.
- **Sessions survive normal restarts:** browser sessions remain valid unless you intentionally
  change session/token handling.
- **Gateway feature additions are safe when backward-compatible:** keep existing endpoints and
  request/response shapes working: `POST /v1/chat/completions`, `POST /v1/messages`,
  `POST /v1/messages/count_tokens`, `GET /v1/models`, `GET /v1/models/{*slug}`. Add fields instead
  of removing/renaming them.

---

## Rules to avoid harming production users

### 1. Back up before every deploy/upgrade

Use Litestream if configured, or copy the database files plus the encryption key while services are
stopped:

```bash
./run.sh stop
mkdir -p "/backup/$(date +%F-%H%M)"
cp -a data/ostium.db data/ostium.db-wal data/ostium.db-shm data/.enc_key \
      "/backup/$(date +%F-%H%M)/"
```

If an old DB only has `ostium.db` (no `-wal`/`-shm` files yet), copy what exists.

### 2. Never lose or change `data/.enc_key`

Keep the same `OSTIUM_ENCRYPTION_KEY` across deploys. Without the original key, encrypted provider
API keys and stored copyable user API keys cannot be decrypted. `run.sh` reads
`data/.enc_key` by default; do not delete or regenerate it in production.

### 3. Make schema changes additive

- Add a new numbered migration (e.g. `migrations/0006_your_feature.sql`) rather than editing old
  migrations that production already applied.
- Prefer new tables and new columns with safe defaults, `CREATE TABLE IF NOT EXISTS`, and
  `INSERT OR IGNORE`.
- Avoid dropping/renaming columns, destructive data rewrites, or changing money/ledger semantics
  without a tested migration and rollback plan.
- Migrations must stay idempotent where practical: both Rust `sqlx::migrate!` and Python
  `db.py` apply the shared `migrations/*.sql` files.
- **Test migrations against a copy of the production database first**, not an empty test DB only.

### 4. Don't break public contracts

- Do not remove or rename `/v1/...` endpoints or change existing JSON fields in breaking ways; add
  new fields instead.
- Keep existing public **model slugs** working. If you rename a model, keep the old slug as an alias
  — clients hardcode model names.
- Preserve API-key auth formats (`Authorization: Bearer sk-ost-...`, `x-api-key`) and error
  response shapes.

### 5. Gateway restarts drop in-flight streams

- **UI-only features:** deploy/restart only `ostium-web`; `ostium-gateway` stays up with zero
  gateway downtime.
- **Rust gateway changes:** restarting `ostium-gateway` briefly interrupts active SSE/chat streams
  (a few seconds). Deploy at low traffic or drain/graceful-shutdown first. Existing requests may
  need one retry, but accounts, keys and data remain intact.

### 6. Be careful with live billing and markup changes

- Changing markup toggles, global markup, fixed add-ons, sync schedule or model prices immediately
  affects what users are charged (`catalog_version` bumps and `/v1/models` updates).
- Test pricing/markup changes on a staging DB first or during shadow billing; announce price
  changes to users before applying them in live billing.
- Never overwrite `wallets.available_nano` without a matching `ledger_entries` insert inside the
  same `BEGIN IMMEDIATE` transaction (wallet ↔ ledger invariant).

### 7. Do not delete production DB files

Deleting `data/ostium.db*` creates a fresh empty system and removes all existing users, credits,
providers, API keys and usage history. Only delete DB files for an intentional reset, and always
stop services first.

### 8. Keep a rollback plan

- Keep the previous release archive/binary (e.g. `ostium-gateway` binary and webapp commit).
- Prefer backward-compatible additive migrations so the old version can still run against the new
  DB if needed.
- For destructive schema changes, rollback means restoring the pre-deploy DB backup; never rely on
  reversing a migration after it has run in production.

---

## Practical deployment flow

```bash
# 1. Backup existing data
./run.sh stop
mkdir -p "/backup/$(date +%F-%H%M)"
cp -a data/ostium.db data/ostium.db-wal data/ostium.db-shm data/.enc_key \
      "/backup/$(date +%F-%H%M)/"

# 2. Deploy new release files (keep the same data/ directory and .enc_key)

# 3. Start — shared migrations run automatically and idempotently
./run.sh start

# 4. Verify health
curl -sf http://127.0.0.1:3000/health
curl -sf http://127.0.0.1:3001/health

# 5. Smoke test: login, list models, use an existing API key
```

### UI-only update shortcut

For changes confined to `webapp/` templates/static/routes/store (no gateway binary change):

```bash
./run.sh stop       # or restart only ostium-web
./run.sh start
```

Restarting only `ostium-web` avoids interrupting gateway traffic. Restart both when you change the
Rust gateway, shared migrations or environment configuration that both processes read.

---

## Pre-deploy checklist

- [ ] Backup of `data/ostium.db*` and `data/.enc_key` exists
- [ ] `OSTIUM_ENCRYPTION_KEY` unchanged
- [ ] New migrations are additive and tested against a copy of the production DB
- [ ] Existing `/v1` endpoints, JSON fields and model slugs remain backward-compatible
- [ ] Pricing/markup changes reviewed and (if live billing) announced to users
- [ ] Previous release binary/commit saved for rollback
- [ ] Both `/health` endpoints and an existing API key tested after deploy
