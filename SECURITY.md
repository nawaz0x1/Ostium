# Security

## Reporting a vulnerability

Please open a private security advisory on GitHub (or email the maintainer) instead of filing a public issue for anything that could expose provider keys, admin tokens, cached prompts or API keys.

## Deployment notes

- `Ostium` is designed to sit on `localhost` or behind a TLS-terminating reverse proxy. The admin API and web UI are protected by a bearer admin token but are served over plain HTTP; do not expose port 8080 directly to the public internet.
- The admin token is printed at startup and stored in `data/admin_token` (mode `0600`). Provider keys and gateway API keys are stored in `data/state.json` (mode `0600`), and cached responses in `data/cache.json` (mode `0600`). Cached responses may contain prompt/response content — protect the `data/` directory accordingly, and use **Clear cache** / **Reset statistics** before handing a machine over.
- A gateway API key only grants access to `/v1/*`. The admin token grants full control over providers, keys and cache; treat it as a root credential.
- Provider API keys are never returned by the admin API (only a masked form), and the Relace key is never compiled into the binary — it is provided at runtime via `RELACE_API_KEY` (first run) or the UI/API.
- `.gitignore` excludes `data/`, `build/`, `ostium` and `*.log`; never commit your `data/` directory or `.env`-style files.

## Built-in protections

- Upstream TLS certificate and hostname verification are enabled (via libcurl).
- Dynamic HTML output is escaped in the web UI; the Playground renders model output with `textContent`.
- API keys and admin tokens are compared without early-exit content checks.
- Request bodies are bounded (64 MB), cached response bodies are bounded (default 512 KB), and upstream responses are capped at 32 MB.
