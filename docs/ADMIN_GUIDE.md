# Ostium Admin Guide — Controlling Everything

<img src="banner.png" alt="Ostium — Rust gateway + Python control plane" width="100%">

> Visual reference: [`SCREENSHOTS.md`](SCREENSHOTS.md) shows every admin tab (Overview, Providers,
> Upstream Models, Public Models, Load Balancing, Users, API Keys, Settings, Import/Export, Audit Log)
> with annotated screenshots.

Open **`http://127.0.0.1:3001/admin`** (or `https://app.<domain>/admin`) and sign in as an `admin` or `maintainer`. The control room has left-hand tabs:

Public navigation also includes dedicated **`/models`** (searchable catalog), **`/docs`** (single-page harness setup), **`/login`** and **`/signup`** pages. Sidebar sections: **Overview**, **Catalog & Pricing** (`Providers · Upstream Models · Public Models · Load Balancing`), **Access & Billing** (`Users · API Keys · Payments`), **System** (`Settings · Import / Export · Audit Log`). The active section is reflected in the URL hash (e.g. `/admin#payments`, `/admin#settings`) and survives refresh/back; Overview includes Quick Actions for common tasks.

Every mutation is CSRF-protected, role-checked server-side, and recorded in `admin_audit_log`.

---

## Roles at a Glance

| Capability | user | maintainer | admin |
|---|---:|---:|---:|
| Own dashboard, keys, usage | ✅ | ✅ | ✅ |
| Providers: add/edit/delete/test/sync | — | ✅ | ✅ |
| Upstream costs, public models, markup, manual prices, targets | — | ✅ | ✅ |
| User credits, notes, non-admin status/email, all API keys | — | ✅ | ✅ |
| Global settings, roles, admin accounts, config import, provider-secrets export | — | — | ✅ |

Guard rails: the **last active admin** can never be demoted/suspended/deleted; role changes invalidate the target's sessions; maintainers cannot modify admin accounts.

---

## 1. Overview

Shows registered users, billed requests, revenue, upstream cost + margin, tokens/cached tokens, **profit breakdown**, and **provider health**:
- **Profit Breakdown by Model** and **Profit Breakdown by Provider**: per row you see **Provider Cost (You Pay)**, **Your Revenue (Customer Paid)**, **Your Profit**, and **Margin %** (computed from snapshotted request rates). API: `GET /admin/api/overview` returns `profit_by_model` and `profit_by_provider` with `revenue_nano`, `provider_cost_nano`, `profit_nano`, `margin_bps`.
- **Provider health**:
- `Alive` / `Unreachable` / `Not tested`, HTTP status, latency in ms, last checked time, message.
- **Test All Providers** calls `POST /admin/api/providers/{id}/test` for each provider and refreshes health.

## 2. Providers

- **+ Add Provider** modal: Name, Slug, Base URL (must be `http://` or `https://`, e.g. `https://models.relace.ai/v1`), API key, timeout ms, `stream_usage`, enabled.
- Row actions:
  - **Test** — `POST /admin/api/providers/{id}/test`; fetches `GET {base_url}/models`, stores health in `provider_health`, reports model count/latency. SSRF guard blocks link-local/metadata addresses and redirects.
  - **Sync /models** — `POST /admin/api/providers/{id}/sync`; imports/updates provider model costs and reprices auto-markup models. Message: `"Synced N model costs; repriced M public models."`
  - **Edit** — change name/slug/base URL/timeout/flags; leave key blank to keep existing, enter new value to replace (AES-256-GCM re-encrypted).
  - **Delete** — only possible when no `provider_models` reference it (otherwise disable it instead).

API key secrets are never returned by the admin API or logs; the admin UI uses password fields for entry.

## 3. Upstream Models & Costs

Lists synced/manual upstream models with Provider, upstream model ID, context/output limits, cost per 1M (input/output/cached), `synced` vs `manual` source, enabled flag.
- **+ Add Manual Model**: choose provider, upstream model ID, cost $/1M for input/output/cached/cache-write, optional limits, enabled.
- **Edit Cost**: updates manual cost (`cost_source='manual'`); future `/models` syncs preserve manual overrides unless forced overwrite via API. Reprices targets immediately.
- **Delete**: blocked if a public model target references it — remove the target first.

## 4. Public Models, Routing & Pricing

Each model row shows ID, name/slug, pricing mode badge (`AUTO +X% (basis)` + fixed add-ons or `MANUAL`), margin warning (`SELL < COST`), current sell prices per 1M, visibility, target count, and inline list of targets with Remove buttons.

Row actions:
- **Edit Model** — metadata (display name, description, context length, max output, sort order, visibility), automatic markup on/off, markup % override (blank inherits global), fixed overrides for input/output/cached/cache-write (blank inherits global), max vs weighted basis.
- **Auto-Markup** — same percentage + fixed-point controls with clear hints/preview showing inherited global defaults; save triggers immediate repricing of the model. **Percent input convention (UI):** `20` or `20%` = +20.00%; a bare fraction `< 1` such as `0.2` is auto-interpreted as a fraction = +20.00% (so `0.2` = `20%`); to explicitly mean 0.20% write `0.2%`. A live preview under every markup field shows the exact percent/basis points before saving. Raw API `markup_percent` remains a standard percent number (`20` = +20%, `0.2` = +0.20%).
- **Manual Price** — set explicit sell prices $/1M and disable auto-markup (`source='manual'`).
- **Hide / Publish** — toggles `enabled` (hidden models disappear from `/v1/models` and routing).
- **Clear Affinity** — removes sticky conversation bindings for this model.
- **+ Link Target** — choose an upstream model from a dropdown (shows provider/model and cost), weight 0–100, priority, enabled; linking immediately recomputes auto-markup and bumps `catalog_version`.
- **+ Add Public Model** — creates slug/display name/description/context/max output, auto-markup master toggle, **separate percentage-markup and fixed-point-markup toggles**, markup % and fixed add-ons, basis, visibility, sort order. If the slug matches an enabled synced upstream model ID, Ostium **auto-links the target at weight 100 and prices the model immediately**.
- **Percentage vs fixed-point toggles**: master `auto_markup_enabled` on a model plus independent `percentage_markup_enabled` and `fixed_markup_enabled` switches per model; global settings `percentage_markup_enabled` / `fixed_markup_enabled` apply to all models. Disabled percentage behaves as 0% markup; disabled fixed behaves as $0 add-on.
- Models with no target or $0 price show explicit `NO TARGET — LINK UPSTREAM` / `NO PRICE YET` badges.

Pricing formula for every bucket (`input`, `output`, `cached_input`, `cache_write`):
```text
sell_nano = round_half_up(basis_cost_nano × (10000 + markup_bps) / 10000) + fixed_nano
```
Example: Relace DeepSeek V4.1 Flash cost `$0.10 / $0.40 / $0.002` per 1M; +50% and fixed `$0.05 / $0.20 / $0.01` → sell `$0.20 / $0.80 / $0.013` per 1M.

Multi-target basis:
- `max` if you want to sell below cost on no failover route.
- `weighted` average by target weight if targeting predictable blended cost.

`$0` missing upstream cost guard: if all active targets report zero input and output, repricing is skipped with a `missing_upstream_cost` warning.

### Restricted / hidden models for specific users

Each public model has an access mode controlled from **Public Models → Access** (or the Edit Model modal) and `POST /admin/api/models/{id}/access`:
- **Public** — visible in `GET /v1/models`, anonymous landing `/`, `/docs`, and callable by all active users/keys.
- **Restricted** — hidden from anonymous users and from non-allowed users. Only selected users in the allowlist (plus maintainers/admins for testing) can see it in `GET /v1/models` (when authenticated), in their logged-in landing/docs catalog, and call it through the gateway.
- The allowlist is a multi-select of existing users (`visibility: "restricted"`, `allowed_user_ids: [1, 2, ...]`). Restricted models return `404 model_not_found` to other callers so their existence is not leaked.
- A key's own `allowed_model_ids` allowlist still applies on top of user-level access: both must allow the model when the key has an allowlist configured.
- Changing access bumps `catalog_version` so the Rust gateway hot-reloads its catalog snapshot.
- **Edit Model → Public model slug / model ID** can be changed (letters, numbers, `. _ : / @ + -`; max 128 chars). The slug is what clients send as `"model"`. Renaming updates the public catalog immediately (`catalog_version` bump), rejects duplicate slugs, keeps price/target/branding rows (bound by model ID), and automatically rewrites any API-key `allowed_models` allowlist entry from the old slug to the new one. Existing clients must switch to the new model ID.
- **Delete** on a Public Models row permanently removes the model from the catalog and deletes its prices, routing targets, affinity bindings, access allowlist, markup toggles, and branding. Past `usage_events` remain for historical usage/profit reporting; the action is audited as `model.delete` and cannot be undone. (Use **Hide** instead if you only want to unpublish temporarily.)

## 4b. Load Balancing & Sticky Session Routing

Dedicated **Load Balancing** tab shows every public model and its selected upstream providers:
- **+ Select Provider / Add Target** — dropdown of synced upstream models (shows provider/model/cost), weight 0–100, priority (higher = preferred), enabled.
- Each target row shows **Effective Load Share %** (normalized weight among enabled targets), `Edit Weight/Priority`, and `Remove`.
- Routing uses deterministic **Weighted Rendezvous Hashing** for new conversations; **sticky cache-affinity** then pins each session/conversation to the chosen target until sliding TTL expiry (`affinity_ttl_sec`), using `X-Ostium-Session`/`X-Session-Id`, `prompt_cache_key`/`user`/`metadata.user_id`, or content-prefix fingerprint. Failover before first byte re-binds affinity to the surviving provider. Admins can clear bindings per model (`Clear Session Bindings`).
- **Persisted Session Bindings** table shows active/total bindings from `routing_affinities`; API: `GET /admin/api/routing/affinity` returns `{total_active, rows}`.

## 4c. Users — self-service password change

Users manage their own profile, active browser sessions and password at **`/account`**:
- Change password requires the current password + new password (min 8 chars, Argon2id hash); all other browser sessions are revoked while the current session stays signed in.
- Users can also click **Sign Out Other Devices** without changing their password.
- Admins never see existing passwords (only Argon2id hashes are stored).

## 5. Users

Table shows all users with role, status, available/reserved balance, lifetime topped-up/spent.
- **Credits** — append-only ledger entry (`topup`, `adjustment`, `refund`, `promo`) with required reason (audited).
- **Set Balance** — sets the exact total balance atomically via one audited `adjustment` for the difference; refuses below reserved funds.
- **Role** (admin only) — user/maintainer/admin, reason required, last-admin guard, target sessions invalidated.
- **Suspend / Activate** — sets `active`/`suspended`, invalidates sessions; admin-only for admin accounts.
- **Email** — change email (marks unverified, invalidates sessions; admin-only for admin accounts).
- **Password** — set a new password for any user (min 8 chars, reason required, Argon2id hash; revokes all target sessions so they must sign in again with the new password; never logged/stored in audit details; maintainers cannot change admin/maintainer passwords or modify staff-owned API keys).
- **Notes** — view/add internal `user_notes` (never visible to the user).
- **+ API Key** — create an API key for that user; secret is shown once to staff, and the owner can copy/reveal it later from their dashboard (encrypted at rest). In the user dashboard keys can be **paused** (temporary disable, resumable), **resumed**, or permanently **deleted**; **legacy hash-only keys** (created before encrypted copy storage) show **Link Existing Secret** (paste the old raw key; verified against its stored SHA-256 and encrypted so Copy works later) and **Replace with Copyable Key** (new key with same settings, old key paused); admin API Keys table labels disabled keys as Paused/Disabled and supports enabling/disabling via Edit Limits or revoke.

## 6. API Keys & Request Limits

Global table across all users: owner email, name/prefix, status (`Enabled`/`Disabled`/`Revoked`), limits, spend vs cap, last used.
- **Edit Limits** modal: name, enabled, expiry (unix epoch; blank = never), RPM limit, **TPM limit**, **max concurrent**, lifetime spend cap USD (**blank clears the cap**), allowed model slugs (comma-separated; blank = all).
- **Revoke** — irreversible `enabled=0, revoked_at=now`.
- **+ Create API Key** — choose user and limits; secret shown once.

Gateway enforcement (Rust):
- `rpm_limit` → per-minute request counter.
- `tpm_limit` → per-minute estimated prompt-token counter (pre-check; returns 429).
- `max_concurrent` → in-flight request slots (held across streaming until stream ends).
- `spend_limit_nano`, `allowed_models`, `expires_at`, `enabled`, user status → auth/request checks.
Violations return OpenAI-shaped `429`/`403` with `code: rate_limit_exceeded`.

## 7. Settings & Pricing (Admin only)

Fields saved via `POST /admin/api/settings`:
- **Global rate limiting**: `rate_limits_enabled` master switch, `default_rpm_limit`, `default_tpm_limit`, `default_max_concurrent` (0 = unlimited). These defaults apply to keys without their own limit; per-key overrides in **API Keys** always win. Turning the master switch off disables RPM/TPM/concurrency enforcement (spend caps and model access still apply).
- **Landing page hero & browser tab title**: `landing_headline` + `landing_headline_highlight` (two big homepage headline lines), `landing_lead` (homepage description), `site_browser_title` (browser tab title; blank = automatically use `site_name`). The old "OpenAI + Anthropic compatible" eyebrow was removed from the homepage.
- **Logo box**: `site_logo_box_enabled` (default `true`) toggles a rounded colored box behind the header logo, and `site_logo_box_color` sets its hex background (default `#ffffff`). The built-in Quantflow SVG logo is used when `site_logo_url` is blank.
- **Branding, logo & color theme**: `site_default_theme` supports **`system`** (default, follows OS/browser `prefers-color-scheme` live), `dark` and `light`; per-browser header toggle overrides and is stored in `localStorage`. Also `site_name`, `site_logo_url` (https/http/path/data:image base64), `site_logo_text` (1–4 char fallback mark), `site_default_theme` (`dark`/`light`), `accent_color` (hex like `#f5a623`). Applied to the header, footer, page titles, theme default, CSS accent variables, charts, links and active states.
- **Contact page**: `contact_enabled`, `contact_title`, `contact_description`, `contact_email`, `contact_response_time`, `contact_support_url`, `contact_discord_url`, `contact_x_url`, `contact_github_url` — control every card/channel on public `/contact`; blank channel hides its card.
- **Per-model icons & vendor labels**: in Public Models, **Add Public Model** / **Edit Model** accept `vendor_name` (display label) and `logo_url` (https://, http://, /path, or base64 `data:image/...`). Custom icons appear on the homepage grid/table, `/models` and the admin Public Models table; leave blank to use automatic local vendor logos (`/static/logos/*.svg`).
- **Domain, API host & public URLs**: `site_domain` (domain/IP used to derive an API host when blank), `public_web_url`, `public_gateway_url` (exact API host shown in docs/key setup and used in copy-paste snippets; accepts URL with IP/port e.g. `http://203.0.113.10:3000`). Also used as fallback crypto webhook base.
- Auto price sync enabled + **schedule mode**: `interval` (every N seconds, min 60) or `daily` at a chosen **UTC time** (`HH:MM`, e.g. `04:30`); the gateway background worker runs the sync once per UTC day when that time is reached. Changing the time schedules a fresh run for the new time.
- **Global markup toggles**: `percentage_markup_enabled` (apply % markup to all models) and `fixed_markup_enabled` (apply fixed add-ons to all models). Toggling triggers immediate repricing.
- Default markup % (default 50) and default fixed add-ons $/1M for input/output/cached/cache-write
- Signups open/closed, public `/v1/models` without key, **shadow billing** (when ON: usage is metered/priced in `usage_events` and dashboard charts, but wallets are NOT deducted, `lifetime_spent_nano` and key `spent_nano` stay 0; uncheck and save to switch to live billing — new requests then pre-check balance, deduct wallet, increment lifetime spend/key spend and append `ledger_entries(kind='usage')`; past shadow usage is not retroactively charged; authenticated pages show a big red top warning bar while shadow mode is on), cache affinity on/off + TTL, min output token floor, trial credit USD

Saving markup defaults immediately recomputes all auto-markup models that inherit globals. **Sync All Providers & Reprice Now** triggers sync across enabled providers.

## 7b. Payments — Crypto Payment Gateway (Admin settings; staff invoice review)

The **Payments** tab configures crypto top-ups and reviews all invoices:
- **Gateway provider**: `manual` (configured payout address; user submits a tx hash; admin clicks **Mark Paid & Credit** after verifying the chain) or `nowpayments` (hosted checkout; signed IPN webhook at `POST /webhooks/crypto/nowpayments` automatically marks invoices paid and credits wallets).
- **Settings**: enabled toggle, accepted currencies (e.g. `USDT,USDC,BTC,ETH`), manual payout address, NOWPayments API base URL, public web base URL (used to build the IPN callback URL), min/max top-up in USD, invoice TTL minutes, API key and IPN/webhook secret. Secrets are encrypted at rest with `OSTIUM_ENCRYPTION_KEY`, redacted from API/UI/non-secret exports, and can be cleared with explicit checkboxes.
- **Invoices table**: every invoice across users with ref, user, amount, asset, provider, status (`pending`/`confirming`/`paid`/`expired`/`failed`/`canceled`), address/tx/checkout, timestamps and actions (mark paid, cancel, expire). Marking paid is **idempotent** via ledger `idempotency_key = crypto_invoice:<ref>` so duplicate webhooks/admin clicks never double-credit.
- Users create invoices from **`/billing`** and see their invoices, checkout links, payout address/tx submission and wallet transaction history. Balance credits use a normal `topup` ledger entry and preserve `available + reserved == SUM(ledger)`.

## 8. Import / Export

Bundle format `ostium.config.v1` (JSON) contains:
- `settings` (all settings except `catalog_version` is re-bumped on import)
- `providers` (name/slug/base URL/kind/enabled/timeout/stream_usage; `extra_headers` and `api_key` only in explicit admin **secrets export**)
- `provider_models` (provider slug, upstream model ID, costs, source, limits, effective date)
- `models` (slug, metadata, capabilities, auto-markup config, basis, visibility, sort order)
- `model_prices` (full history per model slug)
- `model_targets` (model slug → provider slug/upstream model, weight, priority, enabled)

Buttons:
- **Export Config JSON** (staff allowed; never includes provider secrets or headers, users, password hashes, sessions, API-key hashes).
- **Export Config + Provider Keys (Admin)** (admin-only; includes `api_key` + `extra_headers`; treat as secret).
- **Import Bundle** (admin-only, CSRF): select JSON file or paste; modes:
  - `dry_run` — runs in a transaction and rolls back; reports counts/warnings only.
  - `merge` — upserts settings/providers/provider models/models/prices/targets; preserves unrelated rows; provider key omitted from bundle keeps existing stored key.
  - `replace_config` — like merge but disables providers/models absent from the bundle (never deletes users/finances).
- Validation: format/schema version, list size ≤5000, money/markup bounds, boolean normalization, header injection rules; everything audited.

## 9. Audit Log

Latest 100 entries from `admin_audit_log` with time, action, actor email, target type/id, JSON details. Actions include provider create/update/delete/price_sync, model create/update/visibility/auto_markup/set_price/target_delete/clear_affinity, user role_change/status_change/email_change/note_add, wallet.credit_edit, key create/update/revoke, settings.update, config.import.

---

## Useful Admin API Cheat-Sheet

All mutating requests need the session cookie (`-b cookies.txt`) and `X-CSRF-Token` from login. See [`API_REFERENCE.md`](API_REFERENCE.md) for the full list with curl examples.

| Action | Endpoint |
|---|---|
| Login | `POST /auth/login` |
| Add provider | `POST /admin/api/providers` |
| Test provider connectivity | `POST /admin/api/providers/{id}/test` |
| Sync provider `/models` & reprice | `POST /admin/api/providers/{id}/sync` |
| Update provider | `PUT /admin/api/providers/{id}` |
| Add/edit manual provider cost | `POST /admin/api/provider-models`, `PUT /admin/api/provider-models/{id}` |
| Create public model | `POST /admin/api/models` |
| Edit model / markup | `PUT /admin/api/models/{id}`, `POST /admin/api/models/{id}/auto-markup` |
| Manual price | `POST /admin/api/models/{id}/price` |
| Link/remove target | `POST /admin/api/models/{id}/targets`, `DELETE /admin/api/models/{id}/targets/{target_id}` |
| User credits / set balance | `POST /admin/api/users/{id}/credits` |
| User role / status / email / notes | `POST /admin/api/users/{id}/role`, `/status`, `/email`, `/notes` |
| Global API keys / limits | `GET /admin/api/keys`, `PUT /admin/api/keys/{id}`, `DELETE /admin/api/keys/{id}` |
| Model access (restricted users) | `POST /admin/api/models/{id}/access` |
| Crypto settings / invoices | `GET/POST /admin/api/crypto/settings`, `GET /admin/api/crypto/invoices`, `POST /admin/api/crypto/invoices/{ref}/mark-paid`, `POST /admin/api/crypto/invoices/{ref}/status` |
| Settings | `GET/POST /admin/api/settings` |
| Sticky/routing summary | `GET /admin/api/routing/affinity` |
| Export / Import config | `POST /admin/api/export`, `POST /admin/api/import` |
| Audit log | `GET /admin/api/audit-log` |
