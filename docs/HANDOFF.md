# Ostium Project Handoff & Current State

Use this file when starting a new chat/session or switching agents. Read it together with
[`AGENTS.md`](../AGENTS.md) (architecture invariants), [`DEPLOYMENT.md`](DEPLOYMENT.md) (server/AWS/
Cloudflare steps and file retention), [`UPGRADING.md`](UPGRADING.md) (safe upgrade rules), and
[`API_REFERENCE.md`](API_REFERENCE.md) / [`ADMIN_GUIDE.md`](ADMIN_GUIDE.md).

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
  API Keys/limits; Settings (**Branding/logo/default theme/accent color**, **domain/API host/public
  URLs**, **Contact page** content, pricing, sync schedule, rate-limit defaults, gateway
  behavior); Payments (crypto gateway manual/NOWPayments + invoices); Import/Export; Audit Log.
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
