"""Ostium Python control-plane package (`ostium-web`, default `:3001`).

Module map for future maintainers / AI agents:
- ``config.py``   — env vars, SQLite URL/bind parsing, migrations directory discovery.
- ``crypto.py``   — byte-compatible port of ``crates/store/src/crypto.rs`` (AES-256-GCM provider key
                    blobs, Argon2id PHC passwords, API key/token generation, SHA-256 helpers).
- ``money.py``    — byte-compatible port of ``crates/core/src/money.rs`` (nano-USD integers,
                    RedPill rate strings, basis-point/percentage helpers).
- ``pricing.py``  — byte-compatible port of ``crates/core/src/pricing.rs`` (upstream ``/models``
                    parsing incl. Relace modality arrays, hybrid % + fixed markup math).
- ``db.py``       — SQLite connection pragmas, shared-memory helper, ``BEGIN IMMEDIATE`` helper,
                    shared migration runner.
- ``store.py``    — repository layer: users/sessions/RBAC, wallets/ledger, API keys, providers,
                    provider models, public models/prices/targets, provider health, notes,
                    config export/import, usage/admin reads.
- ``auth.py``     — session cookies, CSRF verification, RBAC guards, auth rate limiter, client IP.
- ``sync.py``     — upstream ``/models`` HTTP fetch + connectivity tests (SSRF guard) + auto-markup.
- ``routes.py``   — FastAPI app factory, security middleware, pages + JSON APIs.
- ``main.py``     — ASGI ``app`` export and Uvicorn runner for ``python -m ostium_web``.
- ``templates/``  — Jinja2 pages: landing, dashboard, docs connect guide, admin control room.
- ``static/``     — vanilla CSS/JS helpers (zero external assets/CDNs).

Shared contract with the Rust gateway is documented in ``docs/WEBAPP_TRANSITION.md`` and
``docs/ARCHITECTURE.md``; tests live in ``webapp/tests/``.
"""

__version__ = "0.2.0-alpha.0"
