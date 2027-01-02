# Ostium Project Handoff & Current State

Use this file when starting a new chat/session or switching agents. Read it together with
[`AGENTS.md`](../AGENTS.md) (architecture invariants), [`DEPLOYMENT.md`](DEPLOYMENT.md) (server/AWS/
Cloudflare steps and file retention), [`UPGRADING.md`](UPGRADING.md) (safe upgrade rules), and
[`API_REFERENCE.md`](API_REFERENCE.md) / [`ADMIN_GUIDE.md`](ADMIN_GUIDE.md).

For Antseed seller setup on AWS see [`ANTSEED.md`](ANTSEED.md) (provider `Quantflow`,
`baseUrl http://127.0.0.1:3000`, services deepseek-v4.1-flash / deepseek-v4.1-flash-abliterated,
ports UDP 6881 + TCP 6882, systemd PATH/HOME drop-in for nvm Node, publicAddress).

> Chat history is **not** shared between sessions. Everything needed to continue work is kept in
> the repository docs and code. Do not store secrets in tracked files.

---

## Current snapshot (as of last update)

- **Architecture:** Rust data-plane gateway (`crates/gateway`, `:3000`) + Python FastAPI control
  plane (`webapp/`, `:3001`), sharing one SQLite WAL DB (`data/ostium.db`). See `crates/core`,
  `crates/store`, `webapp/ostium_web`.
- **Local services:** run with `./run.sh start`; check with `./run.sh status`. `.env` is local,
  chmod 600, git-ignored; `.env` loads automatically.
- **Local git state:** branch `main`, clean working tree, annotated tag `v0.2.0-alpha.0` points to
  the latest commit. If not pushed yet, push from an authenticated terminal:
  ```bash
  git push origin main
  git push -f origin v0.2.0-alpha.0
  ```
  (`-f` on the tag is needed if the remote tag points to an older commit; pushing the tag triggers
  `.github/workflows/release.yml` to build/test/package the GitHub release.)
- **If adding new commits:** update the tag (`git tag -fa v0.2.0-alpha.0 ...`) or bump the
  version in `Cargo.toml`/`webapp/pyproject.toml` + tag so the release workflow version check
  passes.

## Exact run/update commands (copy-paste)

### Run the whole stack locally
```bash
cd /home/nawaz/c_llm_gateway
./run.sh start       # gateway :3000 + webapp :3001, uses .env and existing data/ostium.db
./run.sh status
./run.sh logs
./run.sh stop
./run.sh restart
```
Default local URLs: web `http://127.0.0.1:3001`, gateway `http://127.0.0.1:3000`,
admin `http://127.0.0.1:3001/admin`, models `http://127.0.0.1:3001/models`, docs
`http://127.0.0.1:3001/docs`, contact `http://127.0.0.1:3001/contact`. Admin login is seeded from
`.env` (local `.env` uses `admin@ostium.local`; never commit real production credentials).

### Push latest UI/features to GitHub
```bash
cd /home/nawaz/c_llm_gateway
git push origin main
git push -f origin v0.2.0-alpha.0
```
Push from a terminal with GitHub auth; this sandbox/agent environment has no GitHub credentials.
Moving the tag triggers the release workflow; the `-f` is needed if remote tag points at an older
commit.

### Automated update on AWS (Git clone at `/opt/ostium`)
```bash
cd /opt/ostium
./update_and_restart.sh
# small EC2 if Rust rebuild needed: OSTIUM_CARGO_JOBS=1 ./update_and_restart.sh
```
It fetches/pulls `main`, stops the systemd service (or `run.sh`), backs up DB + `.enc_key` into
`data/backups/<timestamp>/`, installs py deps, rebuilds gateway only if `crates/`/Cargo/
`migrations/` changed (or `--rebuild`), restarts and waits for both health checks. Options:
`--rebuild`, `--clean-target`, `--no-pull`, `--skip-backup`, `--branch`, `--service`,
`--no-restart`, `--help`.

### Manual update AWS server (Git clone at `/opt/ostium`)
```bash
cd /opt/ostium
sudo systemctl stop ostium 2>/dev/null || ./run.sh stop
mkdir -p /backup/$(date +%F-%H%M)
cp -a data/ostium.db* data/.enc_key /backup/$(date +%F-%H%M)/ 2>/dev/null || true
git fetch origin main && git pull --ff-only origin main
source .venv/bin/activate
pip install -r webapp/requirements.txt
# Only if crates/ changed:
# cargo build --release -p ostium-gateway && cp target/release/ostium-gateway ./ostium-gateway && rm -rf target/
sudo systemctl start ostium 2>/dev/null || ./run.sh start
./run.sh status
```
UI/webapp-only changes (templates/static/routes/store) do NOT need a Rust rebuild. To avoid
restarting gateway/streams: `kill $(cat data/ostium-web.pid); sleep 1; ./run.sh start`.
After restart hard-refresh browser (**Ctrl+Shift+R**); static assets are version-busted in
`base.html`. New migrations apply automatically on webapp start (backup first).

### If AWS is a non-git release archive
After pushing the tag and waiting for the GitHub release, download the new archive, verify
`.sha256`, extract with `--exclude='.env' --exclude='data' --exclude='.venv'`, pip install, restart
service. Never overwrite `.env`, `data/`, `.venv`. Full commands: `docs/DEPLOYMENT.md` §3.

## AWS / EC2 environment details learned during deployment

- User's instance prompt showed `ec2-user` on Amazon Linux; commands must use `dnf` (AL2023) or
  `yum` (AL2), not `apt`.
- Install build tools before cargo: `sudo dnf install -y git curl gcc gcc-c++ pkgconfig python3
  python3-pip python3-devel openssl-devel` (missing `gcc` causes `linker 'cc' not found`).
- Use `python3.11` for `.venv`: Amazon Linux default Python 3.9 fails FastAPI annotation
  `str | None` with `TypeError: Unable to evaluate type annotation`; rebuild `.venv` with
  `python3.11 -m venv .venv`, or temporary `pip install eval_type_backport`.
- On ~1 GB RAM instance use `cargo build --release -p ostium-gateway -j 1` to avoid OOM kill.
- After compiling from git: `cp target/release/ostium-gateway ./ostium-gateway && chmod +x
  ./ostium-gateway && rm -rf target/` (keep binary before removing build junk; `run.sh` checks
  `./ostium-gateway`).
- Release archive download from GitHub may fail if release workflow hasn't finished or repo is
  private; use `gh release download`/`scp` or build from Git.
- Direct testing ports: `.env` `OSTIUM_GATEWAY_BIND=0.0.0.0:3000`,
  `OSTIUM_WEB_BIND=0.0.0.0:3001`, `OSTIUM_SECURE_COOKIES=false` for plain HTTP; open
  `3000-3001` in AWS Security Group. Before HTTPS/Caddy/Cloudflare switch back to `127.0.0.1` +
  `OSTIUM_SECURE_COOKIES=true`, remove public 3000-3001 rule.
- Closing SSH: `./run.sh start` backgrounds processes with PID files, but use the provided
  systemd unit (`User=ec2-user`, `Type=oneshot`, `RemainAfterExit=yes`) and
  `systemctl enable --now ostium` to survive logout + reboot. Stop manual `run.sh` instance
  before enabling service.
- Cloudflare Tunnel instructions are in `docs/DEPLOYMENT.md` §2.10 (`app.`→3001, `api.`→3000, no
  inbound HTTP ports, set Admin → Settings domain/API URLs and `OSTIUM_SECURE_COOKIES=true`).

## User preferences / UI direction (important for future edits)

- Wants **everything configurable from Admin**: branding (site name, logo, default theme,
  accent color), domain/API host/public URLs, contact page info, rate limits, restricted model
  access, per-model icon/vendor/slug/delete, crypto payment gateway.
- Wants docs kept up to date with every feature, deployment rule, and AWS/Cloudflare gotcha.
- **Responsive audit fixes:** mobile hero single-column ≤1100px + wrapped terminal; models tables horizontally scroll on mobile with no Max Output column; admin settings tooltips fixed-position (no overflow); active mobile sidebar auto-scroll; chart JS sizes viewBox to container width; light accent-text contrast token; footer flex sticky; Quantflow copy in login/account/docs; system theme default.
- **Brand logo/favicon:** built-in SVG at `webapp/ostium_web/static/brand/quantflow-logo.svg` used by default in header + favicon (`/favicon.ico` redirects to it); admin can override `site_logo_url`; `site_logo_box_enabled` (default true) + `site_logo_box_color` (default `#ffffff`) control the rounded header logo box.
- **Security hardening:** fail-closed `OSTIUM_ENCRYPTION_KEY`; live billing default on fresh DBs + atomic wallet holds/spend caps/expired-hold sweep; SSRF guard/redirect-off in Rust & Python (`OSTIUM_ALLOW_PRIVATE_UPSTREAMS=1` for loopback/LAN); provider secret-rebind guard for maintainers; staff-owned account/key RBAC; slug/import/settings validation; `*_enc` secret redaction; CSP/no-store/ASGI body cap; webhook amount/currency/status validation; trial credit after email verification; `run.sh` requires explicit `OSTIUM_ADMIN_PASSWORD`; update script split-unit detection + backup retention.
- **Theme default is `system`** (follows OS/browser light-dark preference live; admin can pin dark/light; header toggle stores per-browser override).
- **Brand/site name is always `Quantflow`** (migration `0012` updates old default `Ostium`/empty to Quantflow; codebase/project is still named Ostium). Browser tab uses `site_browser_title` if set else `Quantflow`; `/v1/models` `owned_by` uses settings `site_name`.
- UI should be **intuitive, modern, high-contrast**:
  - Dark default + working persisted **light/white mode** toggle; buttons stay dark; footer
    links dark/high contrast in light mode; fonts larger/readable.
  - Unified sidebar workspace; admin sidebar grouped with hash deep links and quick actions;
    grouped settings cards; detailed hover **`?`** tooltips on settings fields.
  - Landing page concise (no long text/feature strip), macOS-style curl terminal, compact model
    preview with **Grid/Table** toggle + local vendor logos; `/models` also has Grid/Table toggle
    near search/listing, logos, compact `K`/`M` context/max output, one-line price boxes.
  - `/docs` is one page with dynamic harness selector buttons (Claude Code, Codex, OpenCode,
    Cursor, etc.) that swap config instantly; post-key creation setup panel shows API host +
    copyable harness snippets with the new key.
  - Separate `/login`, `/signup`, `/models`, `/contact` pages; user can change password at
    `/account`, rename API keys later, spend shows min 2 decimal places.
- Avoid bringing back: C prototype files, `run_local.sh` duplicate, old light-only theme,
  oversized landing copy, stale docs screenshots without updating docs.

## Implemented feature set

- **Gateway API:** `POST /v1/chat/completions` (OpenAI JSON/SSE), `POST /v1/messages` +
  `/v1/messages/count_tokens` (Anthropic compatibility), `GET /v1/models` & `/v1/models/{slug}`
  (ETag/304, public/restricted filtering), key auth cache, RPM/TPM/max-concurrency limits
  (per-key override → global default → unlimited, master switch), weighted/sticky routing,
  pre-first-byte failover, exact integer nano-USD billing, shadow/live wallet mode, background
  provider `/models` price sync (interval or daily UTC).
- **Pricing:** percentage markup + fixed USD/1M add-ons per bucket (input/output/cached/cache-write),
  global + per-model toggles/overrides, `max`/`weighted` target cost basis, missing-cost `$0`
  safety guard, append-only `model_prices`, auto-link slug matching upstream IDs.
  - `sell = round_half_up(cost × (1 + markup_bps/10000)) + fixed_addon`
  - 30% markup on `$0.10/1M` = `$0.13/1M` (markup on cost, not margin). Help `?` tooltips added
    across admin Settings with detailed explanations.
- **Admin console:** grouped sidebar (hash deep links `/admin#settings` etc.), Overview profit
  breakdown by model/provider + provider health + Quick Actions; Providers/health/sync;
  Upstream Models/costs; Public Models (edit metadata, **editable public slug**, auto/manual
  markup, manual prices, targets, load balancing, visibility/access, custom **model icon/logo +
  vendor label**, **permanent Delete** keeping usage history); Users/credits/roles/status/notes;
  User management includes **Password reset** (Argon2id, audited, sessions revoked); API Keys/limits; Settings (**Branding/logo/default theme/accent color**, **domain/API host/public
  URLs**, **Contact page** content, pricing, sync schedule, rate-limit defaults, gateway
  behavior); Payments (crypto gateway manual/NOWPayments + invoices); Import/Export; Audit Log.
- **Live balance updates:** user dashboard/account/billing poll `/api/me` every 8s + on tab focus; gateway live billing reads wallet from SQLite per request.
- **User area:** sidebar workspace; dashboard with spend/token bar charts (Today/Yesterday/Week/
  Month/Year/Last 6 months, enlarged axis labels); API keys (editable default names `Key 1`,
  `Key 2`, …, inline **Rename** later, copy/reveal encrypted, pause/resume, delete, legacy
  link/replace, optional RPM/TPM/concurrency/spend cap/model allowlist; spend shows min 2
  decimals); post-key setup panel showing configured API host + copyable harness snippets
  (curl/Claude Code/Codex/OpenCode); `/account` password change + active sessions; `/billing`
  crypto top-ups/invoices/transactions; `/docs` modern dynamic single-page harness selector
  (15 harnesses, live model/key input, **Create a new key for X**); `/models` searchable catalog
  with **Grid/Table** toggle, logos, compact `K`/`M` context/max output, one-line price labels;
  `/login` & `/signup` dedicated pages; `/contact` admin-configurable support page; `/` concise
  landing with macOS-style curl terminal + grid/table model preview.
- **Theme:** dark brutalist default + persisted high-contrast light/white mode toggle, admin
  default theme + accent color, dark buttons, dark footer links, responsive sidebar.
- **Migrations:** `0001`–`0010` in `migrations/` (see `AGENTS.md` table). Python requires the
  folder at runtime; add new migrations additively/idempotently (edit old 0001 migrations
  carefully because Python applies all `.sql` files every startup).
- **Tests:** `webapp/tests/` (54 tests at last check) + Rust core/store/gateway tests. Run:
  ```bash
  .venv/bin/python -m pytest -q webapp/tests
  cargo fmt --all --check
  cargo clippy --workspace --all-targets --offline -- -D warnings
  cargo test --workspace --offline
  ```

## AWS / server notes already documented

- `docs/DEPLOYMENT.md` §2.2/§3: Amazon Linux uses `dnf`/`yum`; install `gcc gcc-c++ pkgconfig
  python3 python3-devel openssl-devel` or cargo fails with `linker 'cc' not found`; small EC2
  may need `-j 1`.
- Python **3.11+** required for webapp (`str | None` annotations fail on Python 3.9 with
  `eval_type_backport` error; rebuild `.venv` with `python3.11` or temporary shim).
- After compiling from git, copy binary before deleting artifacts:
  `cp target/release/ostium-gateway ./ostium-gateway && rm -rf target/` (run.sh prefers root
  binary).
- Direct port testing on EC2: `.env` bind `0.0.0.0:3000`/`0.0.0.0:3001`,
  `OSTIUM_SECURE_COOKIES=false` for plain HTTP, AWS Security Group rule TCP 3000–3001; revert
  to `127.0.0.1` + `OSTIUM_SECURE_COOKIES=true` behind HTTPS/Caddy/Cloudflare.
- Systemd unit includes `User=ec2-user` (match ownership) so it survives closing SSH/reboots;
  stop manual `./run.sh` instance before enabling.
- Cloudflare Tunnel steps in `docs/DEPLOYMENT.md` §2.10 (dashboard token or config file, public
  hostnames `app.`→3001 and `api.`→3000, no inbound ports, set URLs in Admin Settings).
- Updating the server after git push:
  - Git clone: stop service, backup `data/ostium.db*` + `.enc_key`, `git pull`, reinstall
    `webapp/requirements.txt`, rebuild gateway only if `crates/` changed, restart service.
  - UI/Python-only changes: restart webapp only (`kill $(cat data/ostium-web.pid)` then
    `./run.sh start`) or `sudo systemctl restart ostium`; hard-refresh browser.
  - Never lose `.env`, `data/ostium.db*`, `data/.enc_key`, or `migrations/`.
- Docker/deploy via release archive: use GitHub release assets; archive includes binary,
  `webapp/`, `migrations/`, `run.sh`, docs. Preserve `.env`, `data/`, `.venv` when extracting.

## Useful local commands

```bash
./run.sh start | stop | restart | status | logs
PYTHONPATH=$(pwd)/webapp .venv/bin/python -m ostium_web   # foreground web
OSTIUM_DATABASE_URL=sqlite://data/ostium.db OSTIUM_ENCRYPTION_KEY=$(cat data/.enc_key) ./target/release/ostium-gateway
```

## Gotchas / invariants to preserve

- Money is integer nano-USD; never use floats for money/markup.
- Wallet invariant: `wallets.available_nano + reserved_nano == SUM(ledger_entries.amount_nano)`.
- `OSTIUM_ENCRYPTION_KEY` must stay stable or encrypted provider/copyable API keys break.
- API/Admin changes must keep backward compatibility: `/v1/*` shapes, model slugs existing
  clients use, API key allowlists (slug rename migrates allowlists automatically).
- Static asset URLs in `base.html` are cache-busted (`app.css?v=...`, `app.js?v=...`); bump
  when changing CSS/JS so browsers load updates.
- Existing tests/README required doc needles are in `webapp/tests/test_docs.py`; keep those
  strings/links valid.
- `run.sh` auto-loads `.env`; keep `.env` git-ignored and never commit real keys/passwords.
