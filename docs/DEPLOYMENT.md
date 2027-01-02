# Ostium Server Deployment & File Retention Guide

This guide covers deploying Ostium on a Linux server, updating it, migrating an existing
database, and exactly which files must be kept vs which can be safely deleted.

Related: [`SETUP.md`](SETUP.md) (first-run/production details), [`OPERATIONS.md`](OPERATIONS.md)
(backups/restore/troubleshooting), [`UPGRADING.md`](UPGRADING.md) (safe upgrade rules),
[`ANTSEED.md`](ANTSEED.md) (deploying an Antseed seller alongside Ostium on AWS: provider
`Quantflow` → local Ostium gateway, ports UDP 6881/TCP 6882, systemd with nvm PATH).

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
├── update_and_restart.sh   # automated git pull + backup + deps + conditional rebuild + restart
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

**Ubuntu / Debian:**

```bash
sudo apt update
sudo apt install -y git curl python3 python3-venv python3-pip
sudo mkdir -p /opt/ostium
sudo chown -R "$USER":"$USER" /opt/ostium
```

**Amazon Linux 2023 / EC2 (`ec2-user`):**

```bash
sudo dnf install -y git curl gcc gcc-c++ pkgconfig python3 python3-pip python3-devel openssl-devel
# Python 3.11 is recommended for the webapp (see Python version note below):
# sudo dnf install -y python3.11 python3.11-pip
sudo mkdir -p /opt/ostium
sudo chown -R ec2-user:ec2-user /opt/ostium
```

*(Amazon Linux 2 uses `yum` instead of `dnf`; package names are similar: `gcc`, `pkgconfig`,
`python3`, `python3-pip`, `openssl-devel`.)*

> **Python version:** use **Python 3.11+** (or 3.10+) for `ostium-web`. FastAPI/Pydantic
> evaluates annotations like `str | None` at runtime; on Python 3.9 startup fails with
> `TypeError: Unable to evaluate type annotation 'str | None'`. Either rebuild `.venv` with
> `python3.11` (recommended) or install the compatibility shim inside `.venv`:
> `pip install eval_type_backport`.

Rust/Cargo is not needed on the server when using the release archive.

### 2.3 Download and extract

The archive filename matches the release tag, e.g. `v0.2.0-alpha.0`:

```bash
cd /opt/ostium
RELEASE_TAG="v0.2.0-alpha.0"
BASE="https://github.com/nawaz0x1/Ostium/releases/download/${RELEASE_TAG}"
ARCHIVE="ostium-${RELEASE_TAG}-linux-x86_64.tar.gz"

curl -fLO "${BASE}/${ARCHIVE}"
curl -fLO "${BASE}/${ARCHIVE}.sha256"
ls -lh "${ARCHIVE}" "${ARCHIVE}.sha256"
sha256sum -c "${ARCHIVE}.sha256"
tar -xzf "${ARCHIVE}" --strip-components=1
```

`sha256sum` should print `OK`, and `ls -la` should show `ostium-gateway`, `run.sh`,
`webapp/`, and `migrations/`.

If `curl` returns `404` / `Not Found`:
- The GitHub Actions release workflow may still be running (tag push triggers it); check the
  repository **Releases** tab.
- If the repository is private, unauthenticated `curl` cannot download assets — use GitHub CLI
  (`gh auth login && gh release download "$RELEASE_TAG" -R nawaz0x1/Ostium`), or download the
  archive locally and `scp` it to the server.
- Or skip the archive and build from Git (§3).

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
User=ec2-user
# Use the owner of /opt/ostium and data/ (e.g. ostium or ubuntu) — avoid running as root.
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

`systemctl status` should show `active (exited)`; `curl -sf http://127.0.0.1:3001/health` should
succeed. With the service enabled, Ostium **stays running after you close SSH and starts
automatically on reboot**. Ensure ownership matches `User=`:

```bash
sudo chown -R ec2-user:ec2-user /opt/ostium
```

If you started Ostium manually with `./run.sh start`, stop it first with `./run.sh stop` before
enabling the service so ports are not duplicated.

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

#### Direct port access for testing (EC2 / AWS Security Group)

While testing over plain HTTP (before Caddy/Cloudflare), bind to all interfaces and open the
ports temporarily:

```bash
# /opt/ostium/.env
OSTIUM_GATEWAY_BIND=0.0.0.0:3000
OSTIUM_WEB_BIND=0.0.0.0:3001
OSTIUM_SECURE_COOKIES=false
```

Restart and confirm listeners:

```bash
cd /opt/ostium && ./run.sh restart
ss -tulpn | grep -E ':(3000|3001)'
```

In **AWS EC2 Console → Instance → Security → Security group → Edit inbound rules**, add:

| Type | Port range | Source |
|---|---|---|
| Custom TCP | `3000-3001` | **My IP** (recommended for testing) or `0.0.0.0/0` only temporarily |

Then open `http://<EC2-public-ip>:3001` and call `http://<EC2-public-ip>:3000/v1/models`.

**Before going to production** (Caddy/Cloudflare Tunnel), switch `.env` back to
`127.0.0.1:3000`/`127.0.0.1:3001`, set `OSTIUM_SECURE_COOKIES=true` behind HTTPS, and remove
the `3000-3001` inbound rule — keep only SSH + 80/443 (or no inbound web ports with Cloudflare
Tunnel).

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
5. Change the initial admin password, keep `OSTIUM_SECURE_COOKIES=true`, and configure providers/models. Self-hosted loopback/LAN upstreams require `OSTIUM_ALLOW_PRIVATE_UPSTREAMS=1` (metadata/link-local addresses remain blocked). Backups are pruned automatically after `OSTIUM_BACKUP_RETENTION_DAYS` (default 14).

---

## 2.10 Expose publicly with Cloudflare Tunnel (no open inbound ports)

Cloudflare Tunnel is the easiest way to expose a server that is behind NAT or should not have
ports `80`/`443` open. `cloudflared` makes an outbound connection to Cloudflare; users reach

- `https://app.yourdomain.com` → webapp `http://127.0.0.1:3001`
- `https://api.yourdomain.com` → gateway `http://127.0.0.1:3000`

You do **not** need Caddy or any inbound firewall rules for port 80/443. Only allow outbound
HTTPS/QUIC (cloudflared uses TCP/UDP 7844 outbound to Cloudflare; normal outbound HTTP/HTTPS is
enough in most networks).

### Option A — Zero Trust dashboard (token install, easiest)

1. Add your domain to Cloudflare (nameservers delegated to Cloudflare).
2. In **Cloudflare Zero Trust → Networks → Tunnels → Create a tunnel**:
   - Connector: **Cloudflared**
   - Name: `ostium`
   - Copy the install command/token and run it on the server:
     ```bash
     # Example command shown by the dashboard (token differs per tunnel)
     sudo cloudflared service install <TUNNEL_TOKEN>
     sudo systemctl enable --now cloudflared
     sudo systemctl status cloudflared
     ```
     Or install the package first:
     ```bash
     curl -L https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb -o /tmp/cloudflared.deb
     sudo dpkg -i /tmp/cloudflared.deb
     ```
3. In the tunnel → **Public Hostname** add two routes:
   | Public hostname | Service URL |
   |---|---|
   | `app.yourdomain.com` | `http://127.0.0.1:3001` |
   | `api.yourdomain.com` | `http://127.0.0.1:3000` |
   Leave path/path filters empty. Cloudflare automatically creates proxied CNAME DNS records
   pointing to `<tunnel-id>.cfargotunnel.com`.

### Option B — config file + CLI (self-managed)

```bash
cloudflared tunnel login
cloudflared tunnel create ostium
# Note the Tunnel UUID printed; credentials are saved at ~/.cloudflared/<UUID>.json
sudo mkdir -p /etc/cloudflared
sudo cp ~/.cloudflared/<UUID>.json /etc/cloudflared/
```

Create `/etc/cloudflared/config.yml`:

```yaml
tunnel: <TUNNEL_UUID>
credentials-file: /etc/cloudflared/<TUNNEL_UUID>.json

ingress:
  - hostname: app.yourdomain.com
    service: http://127.0.0.1:3001
  - hostname: api.yourdomain.com
    service: http://127.0.0.1:3000
  - service: http_status:404
```

Create DNS routes and install as a service:

```bash
cloudflared tunnel route dns ostium app.yourdomain.com
cloudflared tunnel route dns ostium api.yourdomain.com
sudo cloudflared --config /etc/cloudflared/config.yml service install
sudo systemctl enable --now cloudflared
sudo systemctl status cloudflared
cloudflared tunnel info ostium
```

### Server `.env` changes for the tunnel

Keep origins on loopback inside `/opt/ostium/.env`:

```bash
OSTIUM_GATEWAY_BIND=127.0.0.1:3000
OSTIUM_WEB_BIND=127.0.0.1:3001
OSTIUM_SECURE_COOKIES=true
```

Restart:

```bash
cd /opt/ostium
./run.sh restart
./run.sh status
```

`OSTIUM_SECURE_COOKIES=true` is **required** because users access the dashboard over HTTPS.
Keep `3000`/`3001` bound to `127.0.0.1`; do not open them in UFW/cloud firewall.

### Configure domain / API host in Admin

Log in at `https://app.yourdomain.com/admin` → **Settings → Domain, API Host & Public URLs**:

- Site domain: `yourdomain.com`
- Public web URL: `https://app.yourdomain.com`
- Public gateway URL / API host: `https://api.yourdomain.com`

Saving updates docs snippets, the landing API host and post-key setup snippets immediately.
If you use crypto top-ups, set **Payments → Public web base URL** to
`https://app.yourdomain.com` (webhook URL becomes
`https://app.yourdomain.com/webhooks/crypto/nowpayments`).

### Cloudflare settings that matter for Ostium

- **SSL/TLS mode:** `Full (strict)` (Cloudflare terminates TLS at edge; tunnel encrypts to origin).
- **WebSockets:** enabled by default; SSE streaming works through Cloudflare Tunnel. The Rust
  gateway sends SSE `: keepalive` comments so long generations stay alive.
- **Caching:** do not cache `/v1/*` or `/api/*` — Cloudflare does not cache non-GET/JSON POST by
  default, but add Cache Rules to bypass `/v1/*`, `/api/*`, `/admin*`, `/webhooks/*`.
- **WAF / Bot Fight / Rate limiting:** don't block API clients; if you enable WAF, allow `/v1/*`
  and webhook callback paths. Use API-key limits in Admin instead of aggressive edge rules.
- **Request body size:** Cloudflare Free plan allows up to 100 MB; Ostium gateway caps bodies at
  8 MB.
- **Optional admin protection:** you can put Cloudflare Access in front of
  `app.yourdomain.com/admin*` for extra SSO/email-OTP security, while keeping normal login for
  user pages.
- **Firewall:** no inbound `80/443` needed; allow SSH for management. Outbound access to
  Cloudflare is required for `cloudflared`.

### Verify the public deployment

```bash
curl -I https://app.yourdomain.com/health
curl -sf https://app.yourdomain.com/health
curl -sf https://api.yourdomain.com/health
curl -sf https://api.yourdomain.com/v1/models | head -c 300
```

1. Open `https://app.yourdomain.com/login` and sign in; cookies should be Secure (HTTPS only).
2. Create an API key and test streaming:
   ```bash
   curl -N https://api.yourdomain.com/v1/chat/completions \
     -H "Authorization: Bearer sk-ost-..." \
     -H "Content-Type: application/json" \
     -d '{"model":"YOUR_MODEL","messages":[{"role":"user","content":"hi"}],"stream":true}'
   ```
3. Confirm docs page shows `https://api.yourdomain.com` as API host.

### Troubleshooting

| Symptom | Check |
|---|---|
| Cloudflare 502/530 | `./run.sh status`; ensure gateway on `127.0.0.1:3000`, web on `127.0.0.1:3001`. |
| Tunnel offline | `sudo systemctl status cloudflared`; `journalctl -u cloudflared -n 100 --no-pager`; re-check tunnel token/config UUID. |
| Login succeeds but session drops | Ensure `OSTIUM_SECURE_COOKIES=true` behind HTTPS and that you access via the `https://` public hostname, not IP. |
| API host still shows older domain | Admin → Settings → Public gateway URL; then restart browser/cache or save again. |
| SSE stalls | Confirm cloudflared is running and no upstream proxy buffers; gateway sends keepalives. |
| Webhook from crypto provider not arriving | Set public web base URL / public hostname; ensure `/webhooks/crypto/*` isn't blocked by WAF/Access. |
| DNS not resolving | `cloudflared tunnel route dns ...` or add proxied CNAME in Cloudflare DNS pointing to `<UUID>.cfargotunnel.com`. |

---

## 3. Deploy directly from Git

Use this when you want to build on the server:

**Ubuntu/Debian:**

```bash
sudo apt install -y git curl python3 python3-venv python3-pip build-essential pkg-config libssl-dev
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y
source "$HOME/.cargo/env"
```

**Amazon Linux 2023 / EC2 (`ec2-user`):**

```bash
sudo dnf install -y git curl gcc gcc-c++ pkgconfig python3 python3-pip python3-devel openssl-devel
# Prefer Python 3.11 for webapp:
sudo dnf install -y python3.11 python3.11-pip
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y
source "$HOME/.cargo/env"
```

Then clone/build:

```bash
git clone https://github.com/nawaz0x1/Ostium.git /opt/ostium
cd /opt/ostium
python3.11 -m venv .venv && source .venv/bin/activate   # or python3 if 3.10+
pip install -r webapp/requirements.txt
cargo build --release -p ostium-gateway
# create .env as in §2.5
./run.sh start
./run.sh status
```

If the build fails with `linker 'cc' not found`, install the C compiler/linker (`gcc`) and
`openssl-devel` as shown above, then re-run cargo. On a small instance (1 GB RAM) if rustc is
OOM-killed, limit parallelism: `cargo build --release -p ostium-gateway -j 1`.

The repository already contains `migrations/`. If deploying manually without git, copy at
minimum: `ostium-gateway`, `run.sh`, `webapp/`, `migrations/`.

### Clean up build junk after compiling from Git

Copy the compiled binary to the project root before deleting `target/`, so `run.sh` can still
find it:

```bash
cd /opt/ostium
cp target/release/ostium-gateway ./ostium-gateway
chmod +x ./ostium-gateway
rm -rf target/
# Optional: trim Cargo caches and Python bytecode caches
rm -rf ~/.cargo/registry/cache ~/.cargo/registry/src ~/.cargo/git/checkouts
find /opt/ostium -name "__pycache__" -type d -exec rm -rf {} +
```

Never delete `migrations/`, `webapp/`, `run.sh`, `.venv/`, `.env`, or `data/` (see §5).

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

### Automated update script (`./update_and_restart.sh`)

The repo/release archive includes `update_and_restart.sh` (run from `/opt/ostium` in a Git clone).
It automates the manual update flow above:

```bash
cd /opt/ostium
./update_and_restart.sh
```

What it does:
1. Refuses to run with tracked local changes; runs `git fetch origin main` (no pull yet)
2. Stops systemd unit `ostium` if installed, otherwise `./run.sh stop`
3. Backs up `data/ostium.db*` + `data/.enc_key` to `data/backups/<timestamp>/`
4. Fast-forward pulls the latest `origin/main`
5. Runs `.venv/bin/python -m pip install -r webapp/requirements.txt`
6. Rebuilds `ostium-gateway` **only** if `crates/`, `Cargo.toml`, `Cargo.lock` or `migrations/`
   changed since the server's previous commit, or if no binary exists / `--rebuild` given;
   copies the binary to `./ostium-gateway` (`run.sh` prefers it)
7. Starts the service again and waits for both `/health` endpoints

Useful options:

```bash
./update_and_restart.sh --rebuild        # force Rust rebuild
./update_and_restart.sh --clean-target   # rm -rf target/ after copying binary
./update_and_restart.sh --no-pull        # restart current checkout only
./update_and_restart.sh --skip-backup    # skip DB backup (not recommended)
./update_and_restart.sh --branch main    # pull another branch
./update_and_restart.sh --service ostium # systemd unit name
./update_and_restart.sh --no-restart     # update files/deps only
./update_and_restart.sh --help
```

On a small EC2 instance limit Rust jobs: `OSTIUM_CARGO_JOBS=1 ./update_and_restart.sh --rebuild`.
If the script detects a failure after stopping services it attempts to restart the previous
version; after success it prints the new commit and tells you to hard-refresh the browser.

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
| `update_and_restart.sh` | ✅ Optional on server | Automation helper for Git-based updates; keep if you use it, safe to delete otherwise. |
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

## 6b. Common server deployment errors

| Error | Cause / fix |
|---|---|
| `tar: ... Cannot open: No such file or directory` | Archive not downloaded yet. Run the `curl -fLO` commands in §2.3; check the exact version/filename with `ls -lh`. If 404, release workflow not finished/private repo/use Git build §3. |
| `error: linker 'cc' not found` during cargo | Install C compiler: `sudo dnf install -y gcc gcc-c++ pkgconfig openssl-devel` (Amazon Linux) or `build-essential pkg-config libssl-dev` (Ubuntu), then re-run `cargo build --release -p ostium-gateway`. |
| Cargo killed / OOM on small EC2 | Use `cargo build --release -p ostium-gateway -j 1` or build on a larger instance/local machine and upload the binary/archive. |
| `TypeError: Unable to evaluate type annotation str \| None` / `eval_type_backport` | `.venv` is Python 3.9. Rebuild `.venv` with Python 3.11+ (`rm -rf .venv && python3.11 -m venv .venv && pip install -r webapp/requirements.txt`) or temporarily `pip install eval_type_backport`. Python 3.10+ is recommended. |
| Browser cannot reach `:3001`/`:3000` from outside | Bind `.env` to `0.0.0.0:3000`/`0.0.0.0:3001` for testing and allow ports `3000-3001` in AWS Security Group / firewall; set `OSTIUM_SECURE_COOKIES=false` for plain HTTP. Revert to `127.0.0.1` behind HTTPS/Caddy/Cloudflare. |
| Ostium stops when SSH closes / after reboot | `./run.sh start` uses background processes + PID files but isn't boot-persistent. Install and enable the systemd unit (§2.7, include `User=ec2-user`/service owner) and stop any manual instance first. |
| Login cookie doesn't persist on HTTPS | Set `OSTIUM_SECURE_COOKIES=true` in `.env`, restart, and use the HTTPS domain (not IP). |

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
