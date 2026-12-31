# Changelog

All notable changes to Ostium are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased] - 0.2.0-alpha.0 (Rust Gateway + Python Webapp)

### Changed

- **Control plane moved to Python (FastAPI + Jinja2)** — `crates/web` (Rust Axum HTML/API server) replaced by `webapp/ostium_web` (Python) while `ostium-gateway` remains Rust for high-throughput SSE/JSON proxying. Both share the same SQLite WAL DB, migrations, AES-256-GCM provider-key format, Argon2id password hashes, API-key/session hashing, integer nano-USD invariants, and auto-markup formula. See [`docs/WEBAPP_TRANSITION.md`](docs/WEBAPP_TRANSITION.md).
- **Feature-rich admin console**: all-user management (credits add/subtract/set-exact-balance, role changes with last-admin guard, suspend/activate, edit email, internal notes), global API-key management (RPM/TPM/concurrency limits, spend caps, model allowlists, expiry, revoke), provider CRUD + live connectivity health tests (persisted in `provider_health`), upstream cost editing, per-model metadata/markup/manual-price/target routing/visibility/cache-affinity clearing, full global settings, JSON config export (optional admin provider-secrets export) and import with `dry_run` preview, `merge`, and `replace_config`, plus complete audit log.
- **New additive migration** `migrations/0002_control_plane.sql` (`provider_health`, `user_notes`).
- **Gateway per-key limit enforcement** — the Rust gateway now enforces admin-configured API-key `rpm_limit`, `tpm_limit`, and `max_concurrent` (plus existing spend cap/allowlist/expiry), returning OpenAI-shaped `429 rate_limit_exceeded` responses.
- **Security hardening** — SSRF/redirect protection and extra-header validation for provider sync/tests, atomic set-balance ledger adjustment, CSRF-protected logout, byte-validated config imports (booleans/money/markup bounds), secret-free export by default, trusted-proxy IP rate limiting, and hardened admin UI forms.
- **CI, release workflow and Makefile** run Rust fmt/clippy/tests plus Python `pytest` end-to-end tests against the built Rust gateway; release archives ship `ostium-gateway` + `webapp/` instead of the Rust `ostium-web` binary.

### Added

- **Rust gateway workspace (`ostium-core`, `ostium-store`, `ostium-gateway`) + Python control plane (`webapp/`)** — decoupled processes sharing one SQLite WAL database (`migrations/0001_initial.sql`, `0002_control_plane.sql`) so control-plane restarts never drop active SSE streams.
- **Automatic provider price check + 50% percentage & fixed-point (`in`/`out`/`cached`) markup** — background worker (`auto_price_sync_enabled`, `auto_price_sync_interval_sec`) and on-demand Admin sync (`POST /admin/api/providers/{id}/sync`, `POST /admin/api/pricing/sync-all`) fetch `GET {provider.base_url}/models`, extract RedPill/OpenRouter/Relace/LiteLLM pricing into exact nano-USD rates, preserve manual overrides, and compute public selling prices via `cost * (1 + markup%) + fixed_addon` (`50%` default + per-bucket fixed USD/1M add-ons for Input, Output, and Cached Input) with `max`/`weighted` multi-provider basis and a missing-cost `$0` safety guard.
- **RedPill-style priced public catalog (`GET /v1/models` & `GET /v1/models/{*slug}`)** — exposes selling prices in `pricing` (USD/token) and `pricing_per_million` (USD/1M), supports `ETag` / `If-None-Match` (`304 Not Modified`), and never leaks upstream provider names, costs, or margins.
- **Relace modality-array price parsing** — parses `input_modalities[].pricing[]` / `output_modalities[].pricing[]` (`prompt`, `cached_prompt`, `completion`) plus `max_context_length` / `max_length` metadata from live Relace `/models` responses, and adds `/admin` target-linking controls so synced upstream models can be attached to public models from the browser.
- **Conversation-scoped cache-affinity sticky routing** — pins multi-turn conversations (`X-Ostium-Session` → `prompt_cache_key`/`user`/`metadata.user_id` → canonical prefix hash) using Weighted Rendezvous Hashing so upstream prompt caches stay warm, and re-binds on pre-first-byte failover.
- **Accounts, RBAC (`user` / `maintainer` / `admin`), wallets & audit log** — Argon2id password hashing, `HttpOnly` cookie sessions + `X-CSRF-Token` validation, SHA-256 hashed `sk-ost-…` user API keys, AES-256-GCM encrypted provider keys (`OSTIUM_ENCRYPTION_KEY`), last-active-admin demotion guard, append-only `ledger_entries` & `admin_audit_log`, and shadow/live usage metering.
- **Agent & contributor documentation** — added [`AGENTS.md`](AGENTS.md) and updated [`docs/PLAN.md`](docs/PLAN.md), [`README.md`](README.md), and [`SECURITY.md`](SECURITY.md).

### Removed (vs `v0.1.0-alpha` C prototype)

- Removed gateway-side response caching (privacy & billing safety; provider-side cached tokens are metered and priced instead) and removed `X-Gateway-Provider` header from public responses.
- Removed the legacy C prototype sources and tooling from `main` (`src/`, `web/`, `tools/`, `tests/smoke_test.py`, `bench/`, and old C dashboard screenshots) to avoid confusion with the Rust workspace; the C implementation remains available only in the `v0.1.0-alpha` git tag.
- Switched `Makefile`, `.github/workflows/ci.yml`, and `.github/workflows/release.yml` from the C build/smoke test to the Rust workspace (`cargo fmt --check`, `cargo clippy -- -D warnings`, `cargo test --workspace`, and release builds of `ostium-gateway`; later superseded by the Rust gateway + Python webapp CI/release pipeline).

## [0.1.0-alpha] - 2026-12-28

First public alpha release. APIs, configuration fields and the on-disk storage format may change before 1.0.

### Added

- **OpenAI-compatible API** — `POST /v1/chat/completions`, generic `POST /v1/*` forwarding (completions, embeddings, responses, …), `GET /v1/models`, JSON and SSE streaming pass-through, `GET /health`.
- **Anthropic Messages API compatibility** — `POST /v1/messages` with JSON and SSE streaming, text/image content blocks, `tool_use` / `tool_result`, `tools` / `tool_choice`, and `POST /v1/messages/count_tokens`. Accepts `x-api-key` or `Authorization: Bearer`.
- **Multiple providers** — add, edit, enable/disable and delete OpenAI-compatible upstreams with model IDs or glob patterns (`*`, `deepseek-ai/*`), masked API keys and a connection test endpoint.
- **Percentage load balancing** — per-provider weights (0–100), normalized per requested model among eligible enabled providers.
- **Automatic failover** — retries on the next eligible provider for transport errors and 401/402/403/404/408/409/425/429/5xx, including streaming requests before the first byte is sent.
- **Exact-match response cache** — SHA-256 over the canonicalized JSON request, TTL, LRU eviction, size limit, per-entry browsing and deletion, clear-all, `X-No-Cache: 1` bypass and `X-Gateway-Cache: HIT / MISS / BYPASS` headers.
- **Gateway API keys** — create, reveal/copy, enable/disable and delete `sk-gw-…` keys with per-key request, cache and token counters.
- **Observability** — counters for requests, errors, unauthorized calls, upstream calls and failures, failovers, cache lifecycle, prompt/completion/total tokens, estimated-usage events, cached tokens saved, bytes, latency, and 60 one-minute buckets. Aggregated globally, per provider, per key and per model; persisted across restarts and resettable from the UI.
- **Embedded brutalist web dashboard** — Overview with 60-minute traffic chart and provider/model tables, Providers, API Keys, Cache, Playground (streaming supported) and Settings. No external JS/CSS/CDN assets.
- **Single binary, minimal dependencies** — C11, pthreads, hand-written HTTP/1.1 server, JSON parser/canonical serializer and SHA-256; libcurl loaded at runtime via `dlopen` (no curl/OpenSSL development headers needed).
- **Persistence** — providers, keys, settings, counters and cache stored in `data/` as JSON with atomic writes and `0600` permissions.
- **Seeded Relace provider** — `https://models.relace.ai/v1` with nine models, enabled on first run when `RELACE_API_KEY` is set (otherwise seeded disabled until configured in the UI).
- **Testing and CI** — 77-check end-to-end smoke suite with mock upstreams, GitHub Actions CI workflow, and a tag-triggered release workflow that builds, tests, packages and publishes binaries with SHA-256 checksums.
- **Benchmarks** — load generator, mock upstream and methodology notes (≈19.8k cache-hit req/s on 64 clients; ≈30k req/s with four parallel generators on a 12-vCPU machine).
- **Documentation** — README with banner, screenshots, architecture diagram, API guides (OpenAI, Anthropic, Claude Code, OpenCode), admin API reference, configuration, benchmarks, security notes and license summary.

### Security

- No provider keys or admin tokens are compiled into the binary or committed to the repository.
- Provider keys are masked in admin API responses; runtime data is git-ignored.
- Upstream TLS verification is enabled; dynamic output is escaped in the UI.

### Known limitations

- Streaming responses are never cached, and cache matching is exact (no semantic cache).
- Requests must use `Content-Length`; chunked request bodies receive `411`.
- The Anthropic layer skips thinking/document blocks, batches and prompt-caching breakpoints; `count_tokens` returns an estimate.
- Thread-per-connection with no thread pool or connection cap; one gateway process per data directory.
- Admin UI/API is served over plain HTTP and must sit behind TLS if exposed beyond localhost.
- Distributed under the **PolyForm Noncommercial License 1.0.0** — commercial use is not permitted.

[Unreleased]: https://github.com/nawaz0x1/Ostium/compare/v0.1.0-alpha...HEAD
[0.1.0-alpha]: https://github.com/nawaz0x1/Ostium/releases/tag/v0.1.0-alpha
