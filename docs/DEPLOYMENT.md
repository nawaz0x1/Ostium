# Ostium Server Deployment & File Retention Guide

This guide covers deploying Ostium on a Linux server, updating it, migrating an existing
database, and exactly which files must be kept vs which can be safely deleted.

Related: [`SETUP.md`](SETUP.md) (first-run/production details), [`OPERATIONS.md`](OPERATIONS.md)
(backups/restore/troubleshooting), [`UPGRADING.md`](UPGRADING.md) (safe upgrade rules).

---

## 1. What is required to run Ostium on a server

Ostium consists of two processes sharing one SQLite WAL database:

- **`ostium-gateway`** — Rust data-plane API on `127.0.0.1:3000`
- **`ostium-web`** — Python FastAPI control plane/dashboard/admin on `127.0.0.1:3001`

A minimal server deployment needs these files/directories:

```text
/opt/ostium/
├── ostium-gateway          # Rust gateway binary (release build or from release archive)
├── run.sh                  # start/stop/restart/status/logs helper
├── webapp/                 # Python control plane: .py modules, templates/, static/
├── migrations/             # Shared SQL migrations (REQUIRED by Python webapp at startup)
├── .env                    # Server configuration + secrets (git-ignored, chmod 600)
├── .venv/                  # Python virtualenv with webapp/requirements.txt installed
└── data/                   # Persistent runtime data (must survive deploys)
    ├── ostium.db           # SQLite WAL database: users, keys, balances, usage, config
    ├── ostium.db-wal       # WAL file (present while/after running; keep with DB)
    ├── ostium.db-shm       # Shared-memory file (keep with DB while running)
    ├── .enc_key            # AES-256-GCM master key (or provide via OSTIUM_ENCRYPTION_KEY)
    ├── logs/               # ostium-gateway.log / ostium-web.log (optional)
    └── *.pid               # Process IDs written by run.sh (recreated automatically)
```

`docs/`, `examples/`, `README.md`, `CHANGELOG.md`, `LICENSE`, `.git/` and `target/` are useful
for reference/development but are **not required at runtime** if you deploy from the release
archive.

### Why `migrations/` matters
- The Rust binary embeds migrations at compile time via `sqlx::migrate!`.
- The **Python webapp reads `migrations/*.sql` from disk** at startup (`find_migrations_dir`),
  applies them idempotently and seeds the admin user.
- The release archive includes `migrations/`. If copying files manually, **always copy
  `migrations/`**. Without it the Python webapp fails to start.

---

## 2. Deploy from the GitHub release archive (recommended)

### 2.1 Push the release from your local machine

```bash
cd /home/nawaz/c_llm_gateway
git push origin main
git push -f origin v0.2.0-alpha.0   # only if the remote tag points to an older commit
```

Pushing a tag matching the version in `Cargo.toml` triggers `.github/workflows/release.yml`,
which tests, builds and uploads:

```text
ostium-v0.2.0-alpha.0-linux-x86_64.tar.gz
ostium-v0.2.0-alpha.0-linux-x86_64.tar.gz.sha256
```

### 2.2 Prepare the server

```bash
sudo apt update
sudo apt install -y git curl python3 python3-venv python3-pip
sudo mkdir -p /opt/ostium
sudo chown -R "$USER":"$USER" /opt/ostium
```

Rust/Cargo is not needed on the server when using the release archive.

### 2.3 Download and extract

```bash
cd /opt/ostium
# Download the two assets from GitHub Releases (curl/wget/browser), then:
sha256sum -c ostium-v0.2.0-alpha.0-linux-x86_64.tar.gz.sha256
tar -xzf ostium-v0.2.0-alpha.0-linux-x86_64.tar.gz --strip-components=1
```

Verify `migrations/`, `webapp/`, `run.sh`, `ostium-gateway` and `docs/` exist.

### 2.4 Python dependencies

```bash
cd /opt/ostium
python3 -m venv .venv
source .venv/bin/activate
pip install -r webapp/requirements.txt
```

### 2.5 Create `/opt/ostium/.env`

```bash
cd /opt/ostium
cat > .env <<EOF
OSTIUM_DATA_DIR=/opt/ostium/data
OSTIUM_DATABASE_URL=sqlite:///opt/ostium/data/ostium.db
OSTIUM_ENCRYPTION_KEY=$(openssl rand -hex 32)
OSTIUM_GATEWAY_BIND=127.0.0.1:3000
OSTIUM_WEB_BIND=127.0.0.1:3001
OSTIUM_ADMIN_EMAIL=admin@yourdomain.com
OSTIUM_ADMIN_PASSWORD=ReplaceWithALongStrongPassword!
OSTIUM_SECURE_COOKIES=true
EOF
chmod 600 .env
mkdir -p /opt/ostium/data
```

Save a secure copy of `OSTIUM_ENCRYPTION_KEY`. If `OSTIUM_ENCRYPTION_KEY` is omitted, `run.sh`
auto-creates `data/.enc_key`; both processes must always use the same key.

### 2.6 Start

```bash
cd /opt/ostium
./run.sh start
./run.sh status
```

On first boot:
- `ostium-web` applies all migrations, creates `data/ostium.db`, seeds the admin account and
  generates the trial/admin setup.
- `ostium-gateway` opens the same DB, loads the catalog snapshot and starts background price sync.
- Migrations are additive/idempotent and run automatically on every restart.

### 2.7 Run on boot with systemd

```ini
# /etc/systemd/system/ostium.service
[Unit]
Description=Ostium Gateway + Webapp
After=network.target

[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory=/opt/ostium
ExecStart=/opt/ostium/run.sh start
ExecStop=/opt/ostium/run.sh stop
TimeoutStartSec=120

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now ostium
sudo systemctl status ostium
```

### 2.8 Reverse proxy, HTTPS and firewall

Caddy (`/etc/caddy/Caddyfile`):

```caddyfile
app.yourdomain.com {
    reverse_proxy 127.0.0.1:3001
}
api.yourdomain.com {
    reverse_proxy 127.0.0.1:3000
    flush_interval -1   # immediate SSE streaming
}
```

```bash
sudo apt install -y caddy
sudo systemctl reload caddy
```

Firewall (only expose SSH + HTTP/HTTPS; never expose `3000`/`3001` directly):

```bash
sudo ufw allow 22/tcp
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw enable
```

### 2.9 Configure inside Admin

Open `https://app.yourdomain.com/admin`:

1. **Settings → Domain, API Host & Public URLs**
   - Site domain: `yourdomain.com`
   - Public web URL: `https://app.yourdomain.com`
   - Public gateway URL / API host: `https://api.yourdomain.com`
2. **Settings → Branding** — site name, logo, default theme, accent color.
3. **Settings → Contact** — support email/links/intro text.
4. **Payments** — crypto gateway, payout address or NOWPayments API/IPN secret.
   Webhook callback URL: `https://app.yourdomain.com/webhooks/crypto/nowpayments`.
5. Change the initial admin password and configure providers/models.

---

## 3. Deploy directly from Git

Use this when you want to build on the server:

```bash
sudo apt install -y git curl python3 python3-venv python3-pip build-essential pkg-config
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y
source "$HOME/.cargo/env"

git clone https://github.com/nawaz0x1/Ostium.git /opt/ostium
cd /opt/ostium
python3 -m venv .venv && source .venv/bin/activate
pip install -r webapp/requirements.txt
cargo build --release -p ostium-gateway
# create .env as in §2.5
./run.sh start
```

The repository already contains `migrations/`. If deploying manually without git, copy at
minimum: `ostium-gateway`, `run.sh`, `webapp/`, `migrations/`.

### Updating a Git deployment

```bash
cd /opt/ostium
./run.sh stop
cp -a data/ostium.db* data/.enc_key /backup/$(date +%F-%H%M)/
git pull
source .venv/bin/activate
pip install -r webapp/requirements.txt
cargo build --release -p ostium-gateway
./run.sh start
./run.sh status
```

### Updating a release-archive deployment

Never overwrite `.env` or `data/`. Stop services, back up `data/`, extract the new release
preserving `.env`/`data`/`.venv`, then start:

```bash
cd /opt/ostium
./run.sh stop
cp -a data/ostium.db* data/.enc_key /backup/$(date +%F-%H%M)/
# download new archive into /tmp, verify checksum, extract preserving runtime files:
tar -xzf /tmp/ostium-vX.Y.Z-...tar.gz --strip-components=1 --exclude='.env' --exclude='data' --exclude='.venv'
source .venv/bin/activate && pip install -r webapp/requirements.txt
./run.sh start
./run.sh status
```

---

## 4. Moving an existing database to the server

For production you normally want a **fresh DB** (do not copy local demo data). If you intend to
keep your existing users/balances/API keys/providers:

1. Stop both local and server services.
2. Copy **all** of these from local to `/opt/ostium/data/`:
   - `data/ostium.db`
   - `data/ostium.db-wal` (if present)
   - `data/ostium.db-shm` (if present)
   - `data/.enc_key` (or copy its value to `OSTIUM_ENCRYPTION_KEY` in server `.env`)
3. Keep the exact same encryption key; otherwise encrypted provider keys and copy-later user
   API keys cannot be decrypted.
4. Set file ownership/permissions for the service user, e.g.
   `chown -R ostium:ostium /opt/ostium/data && chmod 600 /opt/ostium/data/.enc_key .env`.
5. `./run.sh start` — new migrations apply automatically to the existing DB.

Never delete `-wal`/`-shm` while services are running or copy only `ostium.db` without checkpointing.

---

## 5. What can be deleted vs what must be kept

| Path / item | Delete safely? | Notes |
|---|---|---|
| `data/ostium.db` | ❌ **Never on production** unless intentional full reset + backup | Contains users, wallets, ledger, API keys, providers, models, settings, usage. |
| `data/ostium.db-wal`, `data/ostium.db-shm` | ❌ while running | Must stay with DB; stop services first before copy/backup. |
| `data/.enc_key` | ❌ Never if DB has encrypted data | Losing it makes encrypted provider/copyable-user keys undecryptable. |
| `.env` | ⚠️ Keep on server | Holds bind addresses, admin seed, DB path, encryption key, secure-cookie setting. |
| `data/` directory | ❌ Do not remove | Persistent state and secrets live here. |
| `migrations/` | ❌ Do not delete on server | Python webapp requires it on startup for schema migrations. |
| `webapp/` | ❌ Required | Control plane code, templates and static assets. |
| `ostium-gateway` binary (or `target/release/ostium-gateway`) | ❌ Required | Data-plane gateway process. If deleting `target/`, first copy the release binary to `./ostium-gateway` (run.sh checks it). |
| `.venv/` | ⚠️ Required unless deps are installed elsewhere | Needed by `run.sh`; can be rebuilt with `python3 -m venv .venv && pip install -r webapp/requirements.txt`. |
| `run.sh` | ❌ Required for launcher | Alternatively use systemd commands manually. |
| `data/logs/*.log` | ✅ Safe when services are stopped | Rotate/truncate freely; logs are recreated. |
| `data/*.pid` | ✅ Safe when services are stopped | Stale PID files are recreated by `run.sh`. |
| `__pycache__/`, `*.pyc`, `.pytest_cache/` | ✅ Safe anytime | Python bytecode/test cache; regenerated automatically. |
| `benchmarks/__pycache__/` | ✅ Safe | Benchmark cache only. |
| `target/` build artifacts | ✅ Safe after copying release binary | Not needed if running `./ostium-gateway` from archive; keep `target/release/ostium-gateway` if `run.sh` launches it. |
| Release `.tar.gz` / `.sha256` after extraction | ✅ Safe to delete | Keep checksum/release provenance separately if desired. |
| `.git/` | ✅ Safe on archive deployments | Keep if updating via `git pull`. |
| `docs/`, `examples/`, `README.md`, `CHANGELOG.md` | ✅ Safe to delete at runtime | Not needed to run; useful for operators. |
| Old DB backups | ⚠️ Retention policy | Keep recent backups off-host/Litestream; delete only expired ones. |
| `tests/` / `webapp/tests/` | ✅ Safe at runtime | Required only for `pytest`. |

### Resetting a local/dev database
```bash
./run.sh stop
# Optional backup first
cp -a data/ostium.db* data/.enc_key /backup/$(date +%F-%H%M)/
rm -f data/ostium.db data/ostium.db-wal data/ostium.db-shm
./run.sh start     # auto-creates fresh DB, applies migrations, seeds admin from .env
```
For a fresh reset you may keep `.enc_key` (recommended) or let `run.sh` generate a new one if
the old encrypted data no longer matters.

---

## 6. Backups and rollback

Before any deploy/update:

```bash
./run.sh stop
cp -a data/ostium.db data/ostium.db-wal data/ostium.db-shm data/.enc_key \
      /backup/$(date +%F-%H%M)/
./run.sh start
```

- Use Litestream for continuous SQLite backups in production.
- Keep the previous release archive/binary for rollback.
- Migrations are additive so an older binary generally still opens a newer DB; for destructive
  changes, rollback by restoring the DB backup before starting the old version.

---

## 7. Quick verification checklist after deploy

```bash
./run.sh status
curl -sf http://127.0.0.1:3000/health
curl -sf http://127.0.0.1:3001/health
curl -sf https://api.yourdomain.com/v1/models | head
```

- Log in to `https://app.yourdomain.com/login`
- Confirm existing API key works (or create one from Dashboard)
- Check **Admin → Settings** shows your domain/API host
- Check **Admin → Providers → Test** connectivity and **Sync /models**
- Confirm backups are running and `.enc_key` is stored securely off-host.
