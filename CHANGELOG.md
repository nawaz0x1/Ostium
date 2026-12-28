# Changelog

All notable changes to Ostium are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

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
