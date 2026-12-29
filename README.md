<p align="center">
  <img src="docs/banner.png" alt="Ostium — OpenAI-compatible LLM gateway written in C" width="100%">
</p>

<p align="center">
  <img src="https://img.shields.io/badge/release-v0.1.0--alpha-ffd800?style=flat-square&labelColor=0d0d0d" alt="Release: v0.1.0-alpha">
  <img src="https://img.shields.io/badge/C-11-0d0d0d?style=flat-square" alt="C11">
  <img src="https://img.shields.io/badge/API-OpenAI%20compatible-ffd800?style=flat-square&labelColor=0d0d0d" alt="OpenAI compatible">
  <img src="https://img.shields.io/badge/API-Anthropic%20%2Fv1%2Fmessages-ffd800?style=flat-square&labelColor=0d0d0d" alt="Anthropic Messages API compatible">
  <img src="https://img.shields.io/badge/runtime-libcurl%20only-0d0d0d?style=flat-square" alt="Runtime dependency: libcurl only">
  <img src="https://img.shields.io/badge/license-PolyForm%20Noncommercial-ffd800?style=flat-square&labelColor=0d0d0d" alt="License: PolyForm Noncommercial 1.0.0">
</p>

**Ostium** is a self-hosted LLM gateway in a single C binary: one front door for multiple providers, with percentage load balancing, automatic failover, an exact-match response cache, API keys, and counts for everything. It speaks **OpenAI** (`/v1/chat/completions`, …) and **Anthropic** (`/v1/messages`) so clients built for either ecosystem can use it.

> **Release status: [`v0.1.0-alpha`](https://github.com/nawaz0x1/Ostium/releases/tag/v0.1.0-alpha)** — the first public alpha. Expect rough edges; APIs, configuration fields and the storage format may change before 1.0. See [`CHANGELOG.md`](CHANGELOG.md) for what is included and the known limitations.
>
> **Rust rewrite in planning:** the next major version is being rebuilt in Rust as a multi-tenant, paid API gateway with user accounts, wallets, per-model pricing and provider-per-model routing. The full product, billing, data-model and delivery plan is in [`docs/PLAN.md`](docs/PLAN.md) — design only so far, no Rust code has been written yet.

<p align="center">
  <img src="docs/screenshots/overview.png" alt="Ostium dashboard — overview" width="100%">
</p>

> **Why "Ostium"?** Latin for *door* / *opening* — a single doorway to many model providers.

---

## Table of contents

- [Highlights](#highlights)
- [Quick start](#quick-start)
- [Screenshots](#screenshots)
- [How it works](#how-it-works)
- [OpenAI-compatible API](#openai-compatible-api)
- [Anthropic-compatible API](#anthropic-compatible-api)
- [Using Ostium from your tools](#using-ostium-from-your-tools)
- [Load balancing & failover](#load-balancing--failover)
- [Response cache](#response-cache)
- [Counters & observability](#counters--observability)
- [Admin API](#admin-api)
- [Configuration](#configuration)
- [Performance](#performance)
- [Security](#security)
- [Project layout](#project-layout)
- [Limitations & roadmap](#limitations--roadmap)
- [License](#license)

---

## Highlights

- **Two APIs, one gateway** — OpenAI-compatible endpoints *and* an Anthropic Messages-compatible endpoint (`POST /v1/messages`) with streaming and tool-use translation, so Claude-style clients can use any provider you route through Ostium.
- **Multiple providers** — add any OpenAI-compatible upstream (name, base URL, API key, model IDs or glob patterns like `deepseek-ai/*`). Enable, disable, edit or delete each one from the dashboard.
- **Percentage load balancing** — give every provider a weight (0–100). For each request the eligible providers are the enabled ones that serve the requested model; weights are normalized among those providers.
- **Automatic failover** — connection errors, 401/402/403/404/408/409/425/429 and 5xx responses are retried on the next eligible provider (up to `max_retries`, default 2 extra providers). Streaming requests fail over too, as long as nothing has been sent to the client yet.
- **Response cache** — exact-match cache for non-streaming requests. SHA-256 over the canonicalized JSON body (key order/whitespace normalized, `stream` ignored). TTL, max entries with LRU eviction, max cacheable response size, per-entry browsing/deletion, clear-all, and `X-No-Cache: 1` bypass.
- **API keys** — create, reveal/copy, enable/disable and delete gateway keys (`sk-gw-…`), each with its own counters.
- **Everything is counted** — requests, errors, unauthorized calls, upstream calls and failures, failovers, cache hits/misses/bypasses/stores/evictions/expirations, prompt/completion/total tokens, estimated-usage count, tokens saved by cache, bytes in/out, latency, plus per-minute buckets for the last 60 minutes. Counted globally, per provider, per API key and per model, persisted across restarts.
- **Web dashboard** — embedded in the binary, zero CDN/JS dependencies. Overview with traffic chart, Providers, API Keys, Cache, Playground (real requests incl. streaming), Settings. Minimal brutalist UI.
- **Single binary, tiny footprint** — C11, pthreads, hand-written HTTP server and JSON parser, SHA-256, libcurl loaded at runtime via `dlopen` (no curl/OpenSSL headers needed to build). No database, no Node, no Python at runtime. Data lives in `data/` as JSON files.
- **Anthropic / OpenAI translator** — handles `system`, `messages` content blocks (text, image, `tool_use`, `tool_result`), `tools`, `tool_choice`, streaming SSE (`message_start`, `content_block_delta`, `input_json_delta`, `message_delta`, `message_stop`) and `count_tokens`.

## Quick start

**Requirements:** Linux or WSL, `gcc` (or `cc`), `make`, `python3` (build-time only, to embed the web UI) and the `libcurl.so.4` runtime library. No `-dev` packages are required.

Prebuilt Linux x86_64 binaries (with SHA-256 checksums) are attached to every tagged release on the [Releases page](https://github.com/nawaz0x1/Ostium/releases). Or build from source:

```bash
git clone https://github.com/nawaz0x1/Ostium.git
cd Ostium
make                       # → ./ostium
./ostium --version         # ostium 0.1.0-alpha
./ostium                   # http://localhost:8080 · data in ./data
```

On first run Ostium creates `data/` (mode `0600` files) and seeds:

- the **Relace** provider (`https://models.relace.ai/v1`, weight 100) with nine DeepSeek / Kimi / GLM / Relace models. It is enabled only if `RELACE_API_KEY` is set on the first run; otherwise it is seeded disabled with no key — add the key in the UI and enable it.
- a default gateway **API key** named `default` (printed once at startup).

The startup banner prints the dashboard URL, the admin token and the first-run API key. The admin token is also stored in `data/admin_token`.

Prefer to set things up explicitly?

```bash
export GATEWAY_ADMIN_TOKEN="$(openssl rand -hex 24)"   # optional; only used on first run
export RELACE_API_KEY="rlc-..."                        # optional; only used on first run
./ostium -p 8080 -d ./data
```

Other make targets:

```bash
make test          # 77 end-to-end smoke checks (mock upstreams, no API keys needed)
make bench-tools   # builds bench/loadgen for the benchmark scripts
make clean
```

Open `http://localhost:8080/`, sign in with the admin token, and add or edit providers, create API keys, and try the Playground.

## Screenshots

**Overview** — stat cards, 60-minute traffic chart, provider and per-model tables:

![Ostium overview](docs/screenshots/overview.png)

| Providers | Playground |
|---|---|
| ![Providers](docs/screenshots/providers.png) | ![Playground](docs/screenshots/playground.png) |

<details>
<summary><b>More screenshots: API keys &amp; Cache</b></summary>

| API keys | Cache |
|---|---|
| ![API keys](docs/screenshots/keys.png) | ![Cache](docs/screenshots/cache.png) |

</details>

## How it works

```mermaid
flowchart LR
  subgraph Clients
    OA["OpenAI SDK / curl / OpenCode"]
    AN["Anthropic SDK / Claude Code"]
    UI["Browser dashboard"]
  end

  subgraph Ostium["Ostium — single C process, thread per connection"]
    direction TB
    AUTH["API key auth"] --> CACHE{"Response cache"}
    CACHE -- "HIT" --> RESP["Response"]
    CACHE -- "MISS / stream" --> ROUTE["Weighted router + failover"]
    ROUTE --> UP["Upstream client (libcurl)"]
    AN --> X["Anthropic ↔ OpenAI translator"] --> AUTH
    ADMIN["Admin API + embedded UI"] --> STATE[("State: providers · keys · cache · counters")]
    CACHE --> STATE
    ROUTE --> STATE
  end

  UP --> P1["Relace"]
  UP --> P2["Provider B"]
  UP --> P3["Provider C"]
  UI --> ADMIN
  ROUTE --> RESP
```

- **Server:** POSIX sockets, HTTP/1.1, one detached pthread per client connection (1 MB stack), chunked responses for SSE. `Expect: 100-continue` is supported for large bodies.
- **Upstream:** libcurl easy handle per call, TLS verification on, sensible timeouts. HTTPS is handled by libcurl's system CA bundle.
- **State:** providers, keys, cache and counters live in memory behind a mutex; dirty state is flushed atomically to `data/state.json` and `data/cache.json` by a background thread and on shutdown.
- **Anthropic endpoint:** `/v1/messages` translates the Anthropic request into an OpenAI chat-completions body and sends it through the gateway's own `/v1/chat/completions` pipeline (loopback), so routing, failover, API-key auth, caching and accounting are shared. Responses (JSON and SSE) are translated back to Anthropic format.

## OpenAI-compatible API

Point any OpenAI SDK at `http://localhost:8080/v1` and use a gateway key as the API key.

| Endpoint | Behaviour |
|---|---|
| `POST /v1/chat/completions` | Proxied with caching, routing, failover, SSE pass-through |
| `POST /v1/completions`, `/v1/embeddings`, `/v1/responses`, any other `POST /v1/*` | Forwarded to `{base_url}{path-without-/v1}`; non-streaming responses are cached; streaming is passed through |
| `GET /v1/models` | OpenAI-style model list built from enabled providers' model patterns |
| `GET /health` | `{"status":"ok"}` (no auth) |

```bash
curl http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer sk-gw-..." \
  -H "Content-Type: application/json" \
  -d '{"model":"deepseek-ai/DeepSeek-V4.1-Flash-1214",
       "messages":[{"role":"user","content":"Reply with exactly: pong"}],
       "max_tokens":20}'
```

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8080/v1", api_key="sk-gw-...")
r = client.chat.completions.create(
    model="deepseek-ai/DeepSeek-V4.1-Flash-1214",
    messages=[{"role": "user", "content": "Hello"}],
)
print(r.choices[0].message.content)
```

Streaming (`"stream": true`) is passed through as SSE and is never cached. Roles, tools, reasoning fields and any other OpenAI fields are forwarded untouched; only `model` is inspected for routing.

**Response headers added by Ostium:**

| Header | Values |
|---|---|
| `X-Gateway-Cache` | `HIT`, `MISS` (cacheable request stored) or `BYPASS` (stream, cache off, `X-No-Cache`) |
| `X-Gateway-Provider` | id of the provider that served the response (or the cached entry's origin) |
| `X-Gateway-Request-Id` | `req_…` |
| `X-Gateway-Latency-Ms` | latency measured by the gateway |
| `X-Gateway-Usage-Estimated` | `true` when the upstream omitted `usage` and tokens were estimated from text length |

Errors from Ostium use the OpenAI error shape: `{"error":{"message":"…","type":"…","code":"…"}}`. Upstream error responses are relayed with their original status and body.

## Anthropic-compatible API

Ostium implements the Anthropic Messages API as a compatibility layer:

| Endpoint | Behaviour |
|---|---|
| `POST /v1/messages` | JSON or SSE streaming, with text, images, `tool_use` / `tool_result`, `tools`, `tool_choice` |
| `POST /v1/messages/count_tokens` | Returns an `input_tokens` estimate (computed from the translated prompt, no upstream call) |

- **Auth:** `x-api-key: sk-gw-...` (Anthropic style) or `Authorization: Bearer sk-gw-...`. `anthropic-version` is accepted and ignored.
- **Request translation:** `system` (string or text blocks) becomes a system message; `text` and `image` blocks map to OpenAI content parts; assistant `tool_use` becomes `tool_calls`; user `tool_result` becomes `role: "tool"` messages; `tools` / `tool_choice` map to OpenAI function tools; `max_tokens`, `temperature`, `top_p` and `stop_sequences` (`stop`) are forwarded.
- **Response translation:** OpenAI `choices[0].message` becomes an Anthropic `message` with `text` and/or `tool_use` content blocks; `finish_reason` maps to `stop_reason` (`end_turn`, `max_tokens`, `tool_use`); `usage` maps to `input_tokens` / `output_tokens`.
- **Streaming:** Ostium emits the Anthropic SSE event sequence — `message_start`, `content_block_start`, `content_block_delta` (`text_delta` / `input_json_delta`), `content_block_stop`, `message_delta` (with `stop_reason` and usage), `message_stop`. `input_tokens` in `message_start` is an estimate; the final `message_delta` carries the upstream usage when available.
- **Errors** use the Anthropic shape `{"type":"error","error":{"type":"…","message":"…"}}` with mapped status codes (`invalid_request_error`, `authentication_error`, `not_found_error`, `rate_limit_error`, `api_error`, `overloaded_error`).
- **Routing, failover, keys and counters are shared** with the OpenAI endpoints because translated requests run through `/v1/chat/completions`. Non-streaming requests are cacheable; streaming is not.

```bash
curl http://localhost:8080/v1/messages \
  -H "x-api-key: sk-gw-..." \
  -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{"model":"deepseek-ai/DeepSeek-V4.1-Flash-1214",
       "max_tokens":64,
       "messages":[{"role":"user","content":"Say hello in one word."}]}'
```

```python
from anthropic import Anthropic

client = Anthropic(base_url="http://localhost:8080", api_key="sk-gw-...")   # note: no /v1 here
msg = client.messages.create(
    model="deepseek-ai/DeepSeek-V4.1-Flash-1214",
    max_tokens=256,
    system="You are concise.",
    messages=[{"role": "user", "content": "Explain response caching in one sentence."}],
)
print(msg.content[0].text)
```

### Claude Code

Claude Code speaks the Anthropic Messages API, so it can use Ostium as its endpoint. Point its base URL at Ostium and choose a model your providers serve (Claude Code's default `claude-*` IDs will not match unless one of your providers supports them):

```bash
export ANTHROPIC_BASE_URL=http://localhost:8080
export ANTHROPIC_AUTH_TOKEN=sk-gw-...            # or ANTHROPIC_API_KEY=sk-gw-...
export ANTHROPIC_MODEL=deepseek-ai/DeepSeek-V4.1-Flash-1214
# Optional: route Claude Code's background/small-model requests to a gateway model too
export ANTHROPIC_SMALL_FAST_MODEL=deepseek-ai/DeepSeek-V4.1-Flash-1214

claude
```

Streaming text and streaming tool calls are supported, so Claude Code's tool loop works through the gateway. The `claude` CLI itself is not bundled or tested in CI — the smoke suite exercises `/v1/messages` with mock providers, including streaming tool-use events.

> **Not supported in the Anthropic layer:** extended-thinking signature blocks (thinking blocks in history are skipped), document/PDF blocks, batches, and prompt-caching breakpoints. Token counting for streams is exact when the upstream reports `usage` and estimated otherwise.

## Using Ostium from your tools

- **OpenAI SDK / OpenCode / Continue / any OpenAI-compatible client:** base URL `http://localhost:8080/v1`, API key `sk-gw-...`.
- **Anthropic SDK / Claude Code:** base URL `http://localhost:8080`, API key `sk-gw-...` (see [above](#claude-code)).
- **OpenCode** can also treat Ostium as a custom provider:

  ```jsonc
  {
    "$schema": "https://opencode.ai/config.json",
    "providers": {
      "ostium": {
        "name": "Ostium",
        "package": "@opencode/ai/providers/openai-compatible",
        "settings": { "baseURL": "http://localhost:8080/v1", "apiKey": "sk-gw-..." },
        "discovery": { "format": "openai" }
      }
    }
  }
  ```

  `discovery` reads `GET /v1/models`; with wildcard patterns in your providers you may prefer listing concrete models under `"models"` instead.

## Load balancing & failover

Each provider has a **weight** from 0 to 100. On every request Ostium:

1. Finds enabled providers with weight > 0 whose model patterns match the requested model (`deepseek-ai/*` or `*` globs via `fnmatch`; `*` matches everything).
2. Picks one at random proportional to its weight **among those eligible providers** (weights are re-normalized per model).
3. If the call fails with a transport error or a retryable status (401, 402, 403, 404, 408, 409, 425, 429, any 5xx), excludes that provider and picks again, up to `max_retries` extra attempts.
4. Client errors such as 400/422 are relayed immediately (no failover), because retrying them on another provider would fail the same way.

Example: providers A (weight 30) and B (weight 70) both serve `deepseek-ai/*` → 30% / 70% of matching requests, independent of other providers. The UI shows each provider's share of total enabled weight; the per-model normalization is explained in the tooltip. Weight `0` disables traffic without turning the provider off.

## Response cache

- **Applies to:** non-streaming `POST /v1/*` responses (including `/v1/messages` non-streaming requests, which are translated to `/v1/chat/completions` first).
- **Key:** SHA-256 of the canonicalized JSON request body — object keys sorted recursively, numbers normalized, whitespace removed, top-level `stream` / `stream_options` stripped. The request path is part of the key.
- **Store policy:** only 2xx responses whose body is no larger than `cache_max_body_bytes` (default 512 KB). Identical concurrent requests may both miss and both call upstream; the last store wins.
- **TTL:** `cache_ttl_sec`, default 3600; `0` means never expire. Expired entries are removed lazily on lookup.
- **Capacity:** `cache_max_entries` (default 1000); LRU eviction by last-hit/created time.
- **Bypass:** send `X-No-Cache: 1`, use streaming, or disable the cache in Settings.
- **Visibility:** the Cache page lists entries with model, provider, tokens, hits, size, expiry; you can delete one or clear all. Cache entries and hit counts survive restarts.

```bash
# first call: MISS   → second identical call: HIT (reordered JSON keys still hit)
curl -i http://localhost:8080/v1/chat/completions -H "Authorization: Bearer sk-gw-..." \
  -H "Content-Type: application/json" -H "X-No-Cache: 0" \
  -d '{"model":"deepseek-ai/DeepSeek-V4.1-Flash-1214","messages":[{"role":"user","content":"Hello"}],"max_tokens":20}'
```

## Counters & observability

Everything is counted in memory under a mutex and persisted (stats flush every few seconds and on shutdown):

| Scope | Counters |
|---|---|
| **Global** | requests (total / ok / errors / unauthorized), upstream calls and errors, failovers, cache hits / misses / bypasses / stores / evictions / expirations, prompt / completion / total tokens, estimated-usage count, cached tokens saved, bytes in/out, latency, admin requests, uptime |
| **Per provider** | requests, successes, errors, cache hits, upstream calls, failovers, prompt/completion/total tokens, bytes in/out, total & average latency, last used, last error, last connection test |
| **Per API key** | requests, successes, errors, cache hits, prompt/completion/total tokens, bytes in/out, total latency, last used |
| **Per model** | requests, errors, cache hits, prompt/completion/total tokens, total latency |
| **Per minute** | last 60 one-minute buckets: requests, errors, cache hits, prompt & completion tokens (for the traffic chart) |
| **Cache entries** | hits, tokens, size, created/expiry timestamps |

When an upstream response has no `usage` object, Ostium estimates prompt and completion tokens from text lengths, marks the response `X-Gateway-Usage-Estimated: true`, and increments `estimated_usage`. Streaming usage is read from the final OpenAI `usage` chunk when present (Relace sends one), otherwise estimated.

## Admin API

Everything under `/admin/api` requires the admin token in `X-Admin-Token: <token>` (or `Authorization: Bearer <token>`), except `POST /admin/api/login` with `{"token":"…"}`.

| Method & path | Description |
|---|---|
| `GET /admin/api/overview` | `{stats, providers, keys, settings, cache}` snapshot (stats include the 60-minute series + per-model numbers) |
| `GET /admin/api/stats` · `POST /admin/api/stats/reset` | counters only · reset all counters (cache entries kept) |
| `GET /admin/api/providers` | list providers (keys masked) |
| `POST /admin/api/providers` | create: `{name, base_url, api_key?, models?, weight?, enabled?}` |
| `PUT /admin/api/providers/<id>` · `DELETE /admin/api/providers/<id>` | update any field / delete |
| `POST /admin/api/providers/<id>/test` | call `GET {base_url}/models`, store and return `{ok, status, latency_ms, message, models}` |
| `GET /admin/api/keys` · `POST /admin/api/keys` | list keys (full values, for copying) · create `{name}` |
| `PUT /admin/api/keys/<id>` · `DELETE /admin/api/keys/<id>` | update `{name?, enabled?}` / delete |
| `GET /admin/api/cache` · `DELETE /admin/api/cache` | cache stats + entries · clear all |
| `DELETE /admin/api/cache/<hash>` | delete one cache entry |
| `GET /admin/api/settings` · `PUT /admin/api/settings` | read / update gateway settings |
| `GET /admin/api/models` | union of model patterns exposed by enabled providers |

`models` may be a JSON array of strings or one comma/newline-separated string. An empty list is stored as `*` (all models).

## Configuration

| Flag | Environment | Default | Meaning |
|---|---|---|---|
| `-p, --port N` | `PORT` | `8080` | listen port |
| `-d, --data DIR` | `DATA_DIR` | `./data` | state / cache directory |
| — | `GATEWAY_ADMIN_TOKEN` | random | admin token, **first run only** |
| — | `RELACE_API_KEY` | — | enables the seeded Relace provider on **first run only** |

Runtime-tunable settings (UI → Settings / Cache, or `PUT /admin/api/settings`):

| Setting | Default | Notes |
|---|---|---|
| `cache_enabled` | `true` | response cache on/off |
| `cache_ttl_sec` | `3600` | 0 = never expire |
| `cache_max_entries` | `1000` | LRU eviction when full |
| `cache_max_body_bytes` | `524288` | responses larger than this are not cached |
| `upstream_timeout_sec` | `180` | whole-request timeout per upstream attempt |
| `max_retries` | `2` | extra providers tried after a failure (0–7) |
| `require_api_key` | `true` | require a gateway key on `/v1/*` (OpenAI and Anthropic endpoints) |

## Performance

Loopback benchmarks on a 12-vCPU / 11.7 GB RAM machine; see [`bench/README.md`](bench/README.md) for methodology and the load generator.

| Workload | Throughput | Latency | Ostium cost |
|---|---|---|---|
| Cache HIT, 64 clients (tiny cached body) | **19,830 req/s** | p50 2.9 ms | 2.9 cores, 16.7 MB RSS |
| Cache HIT, 4 parallel load generators (160k requests) | **29,952 req/s**, 0 failures | p50 12.4 ms | 4.0 cores |
| Uncached → local instant mock upstream, 64 concurrent | 4,762 req/s | p50 12.4 ms | 3.1 cores, 66 threads, 23.8 MB |
| Uncached → 50 ms mock upstream, 600 concurrent | 2,558 req/s | avg 220 ms | 3.0 cores, 602 threads, 107 MB |

- The cache-hit runs were **client-limited** — the load generator saturated before Ostium did.
- The uncached runs were **mock-limited** (the Python mock upstream caps around 8.6k req/s instant / 2.5k req/s with a 50 ms sleep); real throughput is bounded by your provider's latency and rate limits, not by Ostium.
- Memory per in-flight short request is ~150 KB (thread stack pages, socket buffers, request/response copies).
- Ostium is one process with an OS thread per connection, so Linux spreads work across all available cores. The hot locks are a single mutex for auth/cache/accounting; at very high synthetic loads the next bottlenecks would be per-request thread creation, a fresh libcurl handle + TLS handshake per uncached call (no upstream keep-alive), linear cache/key scans, and whole-cache serialization during persistence flushes. None of these matter at typical LLM request rates.

## Security

See [`SECURITY.md`](SECURITY.md). Key points:

- Intended for `localhost` or behind a TLS-terminating reverse proxy; the admin UI/API is bearer-token protected but plain HTTP.
- Provider keys are never returned by the admin API (masked only) and are stored in `data/state.json` (`0600`). Gateway keys and cached responses (which may contain prompts) are stored similarly — protect `data/`.
- No secret is compiled into the binary. `.gitignore` excludes `data/`, `build/`, `ostium` and logs.

## Project layout

```
src/
  main.c        startup, CLI/env, signals, background state saver
  server.c/.h   thread-per-connection HTTP/1.1 server, chunked SSE writer
  gateway.c/.h  /v1 proxy: auth, cache lookup/store, weighted routing, failover, streaming, counters
  anthropic.c/.h Anthropic /v1/messages + count_tokens compatibility layer
  admin.c/.h    /admin/api handlers
  state.c/.h    providers, keys, cache, counters, persistence
  upstream.c/.h libcurl via dlopen (no headers, no link-time dependency)
  json.c/.h     JSON DOM parser, compact + canonical serializer
  sha256.c/.h   cache-key hashing
  util.c/.h     string buffers, RNG, time, escaping
  version.h     release version string (0.1.0-alpha)
web/index.html  embedded dashboard (vanilla JS/CSS, no external assets)
tools/embed.py  embeds web/index.html into build/web_assets.h
tests/smoke_test.py  77 end-to-end checks with local mock upstreams
bench/          load generator + mock upstream + benchmark notes
docs/           banner and screenshots
.github/        CI (build + smoke test) and release workflows
CHANGELOG.md    release history and known limitations
data/           runtime state (created on first run, git-ignored)
```

## Limitations & roadmap

- Cache matching is exact after canonicalization — no semantic caching.
- Request bodies must use `Content-Length`; chunked request bodies get `411`. SSE responses use chunked encoding.
- Upstream response bodies are capped at 32 MB; client request bodies at 64 MB.
- No thread pool / connection cap yet; each connection gets a thread. Timeouts: 120 s receive, 300 s send, `upstream_timeout_sec` upstream.
- One gateway instance per data directory (JSON files, no multi-process locking).
- Anthropic layer limitations are listed [above](#anthropic-compatible-api).
- Ideas welcome: upstream connection reuse (curl multi/share), hash-indexed cache & keys, sharded locks, thread pool, Prometheus `/metrics`, rate limits per key, request/response logging.

## License

Ostium is released under the **PolyForm Noncommercial License 1.0.0** — a source-available license that permits **noncommercial use only**.

- ✅ Personal projects, hobby use, research, experiments, study, amateur pursuits
- ✅ Use by charitable organizations, educational institutions, public research / safety / health organizations, environmental organizations and government institutions
- ❌ **Commercial use is not permitted** (including use in a business or for commercial advantage). For commercial licensing, contact the maintainer.
- This is **not** an OSI-approved open-source license. See [`LICENSE`](LICENSE) for the full terms.

```
Required Notice: Copyright (c) 2026 Ostium contributors
```

Contributions are welcome for noncommercial improvements — please run `make test` before opening a PR and keep the existing code style (C11, no new dependencies).

---

<p align="center"><sub>Built with C, pthreads and a healthy respect for hard shadows. If Ostium saves you a provider bill, consider starring the repo.</sub></p>
