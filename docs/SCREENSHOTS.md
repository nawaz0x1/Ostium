# Ostium UI Tour & Screenshots

<img src="banner.png" alt="Ostium — Rust gateway + Python control plane · OpenAI + Anthropic compatible" width="100%">

This page is the visual tour of Ostium's public site, user dashboard, connect guide and admin
control room. All screenshots are captured from a local instance running the shared SQLite WAL
database (seeded with a demo user, providers, models, markup, API keys and sample usage).

> Related docs: [`SETUP.md`](SETUP.md) for boot/reset commands and [`ADMIN_GUIDE.md`](ADMIN_GUIDE.md)
> for every admin control shown below.

---

## Public landing & priced catalog (`/`)

![Ostium landing and public catalog](screenshots/landing.png)

- Dark brutalist landing page (with persisted **☀ Light / ☾ Dark** toggle) showing the public model
  catalog, live sell prices per 1M tokens, context/output limits and copyable API endpoints. Never
  reveals upstream providers, costs or margins.

## Homepage model listing

- The landing page lists available models with local vendor logo badges, live per-1M pricing,
  context/output limits, copy-model-ID buttons, and a persisted **Grid / Table** view toggle.

## Models catalog (`/models`)

![Ostium models page](screenshots/models.png)

- Dedicated searchable models page with live selling prices, context/output limits, API host copy button and links to setup docs.

## Contact & support (`/contact`)

![Contact page](screenshots/contact.png)

- Admin-configurable contact page: title, intro, support email, help center, Discord, X, GitHub and response-time note (blank channels hide their cards).

## Sign in & signup (`/login`, `/signup`)

| Sign in | Create account |
|---|---|
| ![Login page](screenshots/login.png) | ![Signup page](screenshots/signup.png) |

- Focused auth pages with clear links between sign in and sign up; no forms cluttering the landing page.

## User dashboard (`/app`)

![Ostium user dashboard](screenshots/dashboard.png)

- Unified **sidebar workspace** (Dashboard, Usage & Spend, API Keys, Recent Requests, Billing, Account, Docs, Admin), balance and ledger summary, and an interactive **Usage & Spend** bar chart
  with **Spend / Tokens** toggle and ranges (Today, Yesterday, Week, Month, Year, Last 6 months).
- Own API keys with editable default names (`Key 1`, `Key 2`, …), inline **✎ Rename**, **Copy**
  (encrypted copy-later), **Pause**/**Resume** (resumable disable) and **Delete**, optional
  RPM / TPM / max-concurrent / spend cap / model allowlist, plus legacy-key **Link Existing Secret** /
  **Replace with Copyable Key** options. Spend values show at least 2 decimals.
- Recent requests include token breakdown, cache hits (`cached_input_tokens`), latency, affinity
  status and spend.

## Account & security (`/account`)

![Ostium account and security page](screenshots/account.png)

- Profile details, active browser sessions, **Sign Out Other Devices**, and **Change Password**
  (current password verification, Argon2id hashing, other sessions revoked).

## Billing & crypto top-ups (`/billing`)

![Ostium billing and crypto invoices](screenshots/billing.png)

- Prepaid balance, crypto top-up invoice creation (presets/custom USD + asset selector), invoices &
  receipts with status/checkout/payout address/tx hash, and full wallet transaction ledger history.

## Connect & setup guide (`/docs`)

![Ostium docs and client setup guide](screenshots/docs.png)

- Copyable snippets for `curl`, OpenAI SDK, Anthropic Messages SDK, Claude Code, Codex and OpenCode.
- Model picker updates every snippet and shows live per-1M pricing.

## Admin control room (`/admin`)

### Overview, profit breakdown & provider health

![Admin overview with profit breakdown](screenshots/admin-overview.png)

- Revenue vs upstream cost vs profit by model and provider, request/token volume, and provider
  health at a glance.

### Providers

![Admin providers](screenshots/admin-providers.png)

- Add/edit/delete upstream providers, encrypted API keys, base URLs, priority, enabled/sync flags,
  connectivity checks and manual **Sync /models** + reprice.

### Upstream models (provider costs)

![Admin upstream models](screenshots/admin-upstream-models.png)

- Synced or manually overridden per-token costs per provider/model (input, output, cached input,
  cache write), auto-link state and public-model binding.

### Public models, pricing, markup & restricted access

![Admin public models, pricing and auto-markup](screenshots/admin-models.png)

- Create/edit public model slugs and display metadata, bind provider targets, toggle percentage and
  fixed-point markup globally or per model, override manual prices, or re-enable auto markup.
- **Access** button switches a model between **Public** and **Restricted** (hidden) with a
  multi-select allowlist of specific users; restricted models are invisible to everyone else in
  `/v1/models`, `/v1/models/{slug}` and chat calls (404) and in the web catalog.
- Percentage markup accepts fraction shorthand in the UI (`0.2` = 20%), with a live percent preview
  and explicit `%` syntax for fractional values (`0.2%`).

### Load balancing, sticky sessions & effective share

![Admin load balancing and sticky cache affinity](screenshots/admin-load-balancing.png)

- Weighted routing across active targets with effective traffic share, sticky cache-affinity
  sessions and target enable/disable controls.

### Users, credits, roles & notes

![Admin users, credits and roles](screenshots/admin-users.png)

- Search/filter users, adjust credits (with ledger entry), change roles under the last-admin guard,
  enable/disable accounts, edit admin notes and view per-user usage.

### API keys & request limits

![Admin API keys and request limits](screenshots/admin-api-keys.png)

- All users' keys with prefix, status (active / **Paused / Disabled** / revoked), RPM limit, spend
  limit, allowed models, last used time and edit/revoke controls.

### Settings, markup toggles, rate limits & sync schedule

![Admin settings and scheduled sync](screenshots/admin-settings.png)

- Unified admin **sidebar navigation** grouped by workflow (Overview, Catalog & Pricing, Access & Billing, System), with URL-hash persistence so refreshing or sharing `#settings` / `#payments` keeps the same section.
- Intuitive grouped settings cards: **Pricing & Markup**, **Automatic Price Sync**, **Rate Limiting**
  (master switch + default RPM/TPM/max-concurrent), and **Accounts & Gateway Behavior**.
- Global percentage/fixed markup toggles and defaults, auto price sync enable/disable, interval or
  daily UTC `HH:MM` schedule, shadow/live billing status and other system settings.

### Payments — crypto gateway & invoices

![Admin crypto payment gateway and invoices](screenshots/admin-payments.png)

- Configure crypto top-ups: enable/disable, provider (`manual` wallet flow or `nowpayments` hosted
  checkout + IPN webhook), payout address, accepted assets, min/max USD, invoice TTL, public web
  base URL, encrypted API key and webhook secret.
- Review all crypto invoices, payment address/tx/checkout details and mark paid / cancel / expire
  with idempotent wallet crediting.

### Import / export

![Admin import and export configuration](screenshots/admin-import-export.png)

- Export `ostium.config.v1` JSON and import with dry-run/merge/replace options and audit logging.

### Audit log

![Admin audit log](screenshots/admin-audit.png)

- Append-only admin activity trail: actor, action, target, timestamp and non-secret details.

---

## Demo data note

The dedicated screenshot instance uses a temporary seeded SQLite database (`/tmp`) and demo users;
it never touches the live `data/ostium.db`. Re-capture screenshots against any running instance by
signing in and visiting the pages above at 1440px viewport width.
