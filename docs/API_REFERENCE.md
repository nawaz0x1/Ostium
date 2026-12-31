# Ostium API Reference

Two surfaces:
- **Data plane (Rust gateway, default `http://127.0.0.1:3000`)**: `/health`, `/v1/models`, `/v1/models/{slug}`, `POST /v1/chat/completions` (OpenAI), `POST /v1/messages` + `POST /v1/messages/count_tokens` (Anthropic Messages compatibility).
- **Control plane (Python webapp, default `http://127.0.0.1:3001`)**: pages (`/`, `/app`, `/docs`, `/admin`) + `/auth/*`, `/api/*`, `/admin/api/*`.

All JSON error responses use `{"error": "..."}` on control-plane routes and OpenAI `{"error":{"message","type","code"}}` on gateway routes.

---

## 1. Data-Plane Gateway (`ostium-gateway`)

### `GET /health`
No auth. Returns `{"status":"ok","service":"ostium-gateway","version":"0.2.0-alpha.0","catalog_version":N,"models_enabled":N}`.

### `GET /v1/models`
RedPill-style priced public catalog. Public by default; if `settings.public_models_endpoint=false`, requires `Authorization: Bearer sk-ost-...`. Supports `ETag`/`If-None-Match` (304) and `Cache-Control: public, max-age=60`.

```json
{
  "object": "list",
  "data": [{
    "id": "deepseek-v4.1-flash-1214",
    "object": "model",
    "owned_by": "ostium",
    "name": "DeepSeek V4.1 Flash 1214",
    "pricing": {
      "prompt": "0.0000002",
      "completion": "0.0000008",
      "input_cache_read": "0.000000013"
    },
    "pricing_per_million": {
      "prompt": "0.2",
      "completion": "0.8",
      "input_cache_read": "0.013"
    },
    "currency": "USD",
    "billing_unit": "per_token"
  }]
}
```
No upstream provider slug/base URL/cost/margin is ever included.

### `GET /v1/models/{slug}`
Single model object same shape; 404 if unknown/disabled.

### `POST /v1/chat/completions`
Auth: `Authorization: Bearer sk-ost-...` (or `x-api-key`). Body is OpenAI chat-completions JSON (`model`, `messages`, `stream`, tools/multimodal fields passed through).

Request headers:
- `X-Ostium-Session` / `X-Session-Id` — optional explicit sticky-cache conversation key.
- `prompt_cache_key` / `user` / `metadata.user_id` — protocol hints also used for affinity.

Response headers:
- `X-Ostium-Request-Id`, `X-Ostium-Model`, `X-Ostium-Latency-Ms`.
- `Content-Type: application/json` or `text/event-stream` (SSE with `data: ...` chunks ending `data: [DONE]`, plus `: keepalive` comments while idle).

Errors:
| Status | Code | Cause |
|---|---|---|
| 401 | `missing_api_key` / `invalid_api_key` | missing/revoked/unknown/expired key |
| 403 | `key_disabled` / `model_not_allowed` / `key_spend_limit_exceeded` | key limits |
| 404 | `model_not_found` | slug not in catalog |
| 429 | `rate_limit_exceeded` | RPM / TPM / max concurrent limit |
| 402 | `insufficient_balance` | live billing and wallet too low |
| 503 | `no_healthy_provider` | no active targets |
| 400/422 | upstream error relayed | non-retryable client error, uncharged |

Failover: transport errors and `401/402/403/404/408/409/425/429/5xx` retry on next target before first byte; `429`/`5xx` cool down the target for 20 s; fallback success re-binds affinity.

### `POST /v1/messages` (Anthropic Messages compatibility)

Translated by the gateway to the same OpenAI-compatible upstream pipeline (§7.2). Auth: `x-api-key: sk-ost-...` or `Authorization: Bearer sk-ost-...`; `anthropic-version` accepted/ignored.

Supported request fields: `model` (public slug), `max_tokens`, `messages` (text/image blocks, assistant `tool_use`, user `tool_result`, `system` string or blocks), `tools` (`name`, `description`, `input_schema`), `tool_choice` (`auto`→auto, `any`→required, `none`, `tool`), `temperature`, `top_p`, `stop_sequences`→`stop`, `stream`.

Non-stream response is an Anthropic `message` with `content` text and/or `tool_use` blocks, mapped `stop_reason` (`end_turn`, `max_tokens`, `tool_use`), `stop_sequence: null`, and `usage` (`input_tokens` uncached, `cache_read_input_tokens` if cached, `output_tokens`).

Streaming emits Anthropic SSE events in order: `event: message_start`, `content_block_start`, `content_block_delta` (`text_delta` or `input_json_delta`), `content_block_stop`, `message_delta` (with `stop_reason` and final usage), `message_stop`, plus `event: ping` keep-alives while idle.

```bash
curl -N http://127.0.0.1:3000/v1/messages \
  -H "x-api-key: sk-ost-..." \
  -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{"model":"deepseek-v4.1-flash-1214","max_tokens":256,"stream":true,
       "messages":[{"role":"user","content":"Say hello"}]}'
```

Errors use Anthropic envelope `{"type":"error","error":{"type":"authentication_error","message":"..."}}` (mapped: 400 `invalid_request_error`, 401 `authentication_error`, 403 `permission_error`, 404 `not_found_error`, 429 `rate_limit_error`, 5xx `api_error`).

### `POST /v1/messages/count_tokens`

Auth required (same key); free (no upstream call, no balance hold). Validates the Anthropic body and returns `{"input_tokens": N}` estimated from request JSON bytes plus message overhead. Intended for Anthropic SDKs (`messages.count_tokens`).

### Webapp connect guide (`/docs`)

The webapp exposes a public/authenticated `/docs` page (alias `/connect`) with copyable snippets for curl, OpenAI Python/Node SDKs, Anthropic SDK, Claude Code env vars, OpenAI Codex CLI config (`~/.codex/config.toml`), and OpenCode (`opencode.json`), plus a model picker and current pricing table. Base URL is derived from the request host (`https://api.<root>`) or `OSTIUM_PUBLIC_GATEWAY_URL`; local defaults to `http://127.0.0.1:3000`.

---

## 3. Control-Plane Webapp (`ostium-web`)

### Pages
- `GET /` — public landing + priced catalog + sign in/sign up forms.
- `GET /app` — user dashboard (redirects `/` if unauthenticated): balance/reserved/spend/tokens, API keys create/revoke, recent usage.
- `GET /docs` (alias `GET /connect`) — API setup guide with copyable curl/SDK/Claude Code/Codex/OpenCode snippets and model pricing table.
- `GET /admin` — staff control room (redirects `/` if not staff): all sections from [`ADMIN_GUIDE.md`](ADMIN_GUIDE.md).
- `GET /health` — `{"status":"ok","service":"ostium-web","version":"0.2.0-alpha.0"}`.
- `GET /auth/verify?token=...` — consume email verification token (dev log creates token; SMTP delivery is M3); redirects `/app`.

### Auth API
Cookies: `ostium_session` (`HttpOnly; SameSite=Lax`, plus `Secure` when `OSTIUM_SECURE_COOKIES=true`), `ostium_csrf` (JS-readable). Mutating routes require `X-CSRF-Token` header matching the session's hashed CSRF token.

`POST /auth/login` `{email, password}` → `200 {"user": {...}, "csrf_token": "..."}` + cookies.
`POST /auth/signup` `{email, password}` → `201` same shape; respects `signup_enabled`; grants configured trial credit as `promo` ledger entry.
`POST /auth/logout` — requires `X-CSRF-Token`; clears cookies/session.

```bash
curl -s -c /tmp/ostium.cookies http://127.0.0.1:3001/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"admin@ostium.local","password":"ChangeMeStrongPassword123!"}' | jq .
```

### User self-service API (session required)
| Method & path | Description |
|---|---|
| `GET /api/me` | `{"user": {...}, "wallet": {available_nano,reserved_nano,lifetime_topped_up_nano,lifetime_spent_nano}}` |
| `GET /api/keys` | `{"data": [ApiKeyMeta...]}` (prefix/metadata only; never secret) |
| `POST /api/keys` | `{name?, rpm_limit?, spend_limit_usd?, allowed_models?}` → `201 {"key": meta, "secret": "sk-ost-..."}`; secret is also stored encrypted so the owner can copy it later |
| `POST /api/keys/{id}/reveal` | CSRF-protected owner-only reveal/copy of the decrypted key secret (legacy keys without encrypted storage return 404; revoked keys 403) |
| `POST /api/keys/{id}/attach-secret` | `{secret}` — link an existing legacy key's raw secret: verifies SHA-256 against `key_hash`, encrypts/stores it so Copy works later; mismatch → 400 |
| `POST /api/keys/{id}/replace` | create a new copyable key with the same name/limits/allowed models, encrypt it, and pause the old legacy key; returns `{"key": meta, "secret": "sk-ost-..."}` |
| `POST /api/keys/{id}/pause` | temporarily pause own key (`enabled=0`, resumable; gateway rejects requests with 403 `key_disabled`) |
| `POST /api/keys/{id}/resume` | resume a paused own key (`enabled=1`) |
| `DELETE /api/keys/{id}` | soft-revoke own key permanently (legacy API; dashboard uses Pause/Delete) |
| `POST /api/keys/{id}/delete` | permanently delete own key (removes row + encrypted secret) |
| `GET /api/usage?limit` | own recent `usage_events` metadata (tokens, charge, cost, margin, latency, affinity) |

### Admin API (staff session + CSRF; admin-only marked)
| Method & path | Description |
|---|---|
| `GET /admin/api/overview` | `{stats, recent_usage, profit_by_model, profit_by_provider}` — profit rows include `revenue_nano`, `provider_cost_nano`, `profit_nano`, `margin_bps` |
| `GET /admin/api/providers` | providers + `health` (`alive`, `status`, `latency_ms`, `message`, `checked_at`) |
| `POST /admin/api/providers` | create `{name, slug, base_url, api_key, timeout_ms?, stream_usage?, enabled?}` |
| `PUT /admin/api/providers/{id}` | update fields; optional `api_key` replaces encrypted key |
| `DELETE /admin/api/providers/{id}` | delete (409 if referenced; disable instead) |
| `POST /admin/api/providers/{id}/test` | connectivity test, returns `{ok,status,latency_ms,message,models}` |
| `POST /admin/api/providers/{id}/sync` | sync `/models` + reprice (`{force_overwrite_manual?}`) |
| `POST /admin/api/pricing/sync-all` | sync all enabled providers |
| `GET /admin/api/provider-models` | list provider model costs |
| `POST /admin/api/provider-models` | manual upsert `{provider_id, upstream_model_id, cost_*_per_million, context_length?, max_output_tokens?, enabled?}` |
| `PUT /admin/api/provider-models/{id}` | update manual costs/limits/enabled |
| `DELETE /admin/api/provider-models/{id}` | delete if no target references it |
| `GET /admin/api/models` | public models admin view (auto-markup/fixed overrides/current_sell/price_source/margin warning) |
| `POST /admin/api/models` | create `{slug, display_name, description?, context_length?, max_output_tokens?, input_per_million?..., auto_markup_enabled?, percentage_markup_enabled?, fixed_markup_enabled?, markup_percent?, fixed_*_per_million?, auto_price_basis?, enabled?, sort_order?}`; slug matching an upstream model ID auto-links target + prices immediately |
| `PUT /admin/api/models/{id}` | partial metadata/auto-markup/visibility update |
| `POST /admin/api/models/{id}/auto-markup` | `{auto_markup_enabled, percentage_markup_enabled?, fixed_markup_enabled?, markup_percent?, fixed_*_per_million?, auto_price_basis?}` → immediate reprice report. API `markup_percent` is standard percent (`20` = +20%, `0.2` = +0.20%); the admin UI additionally auto-converts bare fractions `< 1` like `0.2` to 20% and shows a live preview. |
| `POST /admin/api/models/{id}/price` | manual sell rates `{input_per_million, output_per_million, cached_input_per_million?, cache_write_per_million?, disable_auto_markup?}` |
| `DELETE /admin/api/models/{id}` / `POST .../enable` | hide/publish model |
| `GET /admin/api/models/{id}/targets` | list targets |
| `POST /admin/api/models/{id}/targets` | link/update target `{provider_model_id, weight?, priority?, enabled?}` |
| `DELETE /admin/api/models/{id}/targets/{target_id}` | remove target + reprice |
| `POST /admin/api/models/{id}/clear-affinity` | delete routing affinity bindings |
| `GET /admin/api/routing/affinity` | persisted sticky-session binding counts per model/provider |
| `GET /admin/api/users` | list users |
| `POST /admin/api/users/{id}/credits` | `{amount_usd, kind?, reason}` or `{set_balance_usd, reason}` → wallet |
| `POST /admin/api/users/{id}/role` **(admin)** | `{role, reason}` + last-admin guard/session invalidation |
| `POST /admin/api/users/{id}/status` | `{status, reason}` (maintainer cannot modify admin) |
| `POST /admin/api/users/{id}/email` | `{email}` (marks unverified, invalidates sessions) |
| `GET/POST /admin/api/users/{id}/notes` | list/add internal notes |
| `POST /admin/api/users/{id}/keys` | create key for user `{name?, rpm_limit?, spend_limit_usd?, allowed_models?}` → `{"key","secret"}` |
| `GET /admin/api/keys` | all API keys across users + limits/spend |
| `PUT /admin/api/keys/{id}` | update `{name?, enabled?, expires_at?, rpm_limit?, tpm_limit?, max_concurrent?, spend_limit_usd?, allowed_models?}` |
| `DELETE /admin/api/keys/{id}` | revoke key |
| `GET /admin/api/settings` | all settings + derived `default_markup_percent` and `default_fixed_*_per_million` |
| `POST /admin/api/settings` **(admin)** | update settings incl. `auto_price_sync_enabled`, `auto_price_sync_mode` (`interval`/`daily`), `auto_price_sync_time` (`HH:MM` UTC), `auto_price_sync_interval_sec`, `percentage_markup_enabled`, `fixed_markup_enabled`, defaults, affinity, shadow billing, signup, min floor, trial credit; markup changes trigger reprice |
| `POST /admin/api/export` | config bundle `ostium.config.v1`; `{include_secrets}` admin-only for provider keys/headers |
| `POST /admin/api/import` **(admin)** | `{bundle, mode: dry_run|merge|replace_config}` → summary |
| `GET /admin/api/audit-log` | latest 100 audit rows |

Example: configure 50% + fixed markup and publish a model:
```bash
CSRF=$(curl -s -c /tmp/cookies http://127.0.0.1:3001/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"admin@ostium.local","password":"ChangeMeStrongPassword123!"}' | jq -r .csrf_token)

curl -s -b /tmp/cookies -X POST http://127.0.0.1:3001/admin/api/settings \
  -H 'Content-Type: application/json' -H "X-CSRF-Token: $CSRF" \
  -d '{"default_markup_percent":"50","default_fixed_input_per_million":"0.05","default_fixed_output_per_million":"0.20","default_fixed_cached_input_per_million":"0.01","auto_price_sync_enabled":true}'
```

### Error mapping
`400` validation/JSON error · `401` missing/invalid session · `403` CSRF/RBAC · `404` not found · `409` conflict (duplicate slug/email, provider in use) · `413` body >2MB · `429` auth rate limit · `500` internal (details logged, not leaked).
