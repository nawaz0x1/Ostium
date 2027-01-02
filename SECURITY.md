# Security

## Reporting a Vulnerability

Please open a private security advisory on GitHub (or email the maintainer) instead of filing a public issue for anything that could expose provider keys, session tokens, API keys, or billing/ledger integrity.

## Built-in Protections (Rust gateway + Python webapp, `0.2.0-alpha.0`)

- **Encrypted upstream credentials at rest**: Provider API keys are encrypted with **AES-256-GCM** using random 96-bit nonces (`OSTIUM_ENCRYPTION_KEY`, 32-byte key from environment) before being stored in `providers.api_key_enc`. Decrypted keys never appear in admin API responses or logs.
- **Hashed user credentials & encrypted copyable API keys**:
  - User passwords use **Argon2id** with per-user cryptographic salts.
  - User API keys (`sk-ost-…`) are authenticated by their **SHA-256** hash and display prefix only; an AES-256-GCM encrypted copy (`api_key_secrets`, same `OSTIUM_ENCRYPTION_KEY` blob format as provider keys) is stored so the **owner** can reveal/copy their own active key later from the dashboard via a CSRF-protected owner-only endpoint. Admin APIs never reveal another user's raw secret; deleting a key cascades and removes the encrypted copy.
  - Browser session tokens (`ostium_session`, `HttpOnly; SameSite=Lax`) are 256-bit random values stored hashed (SHA-256) in `sessions`.
- **CSRF & RBAC enforcement**:
  - Every state-changing session-authenticated route (`POST` / `DELETE`) requires a matching `X-CSRF-Token` header verified against `sessions.csrf_token_hash`.
  - Server-side role checks separate `user`, `maintainer`, and `admin` privileges. Role promotions/demotions and global system settings are `admin`-only, protected by a **last-active-admin guard**, immediately invalidate the target user's sessions, and record an append-only row in `admin_audit_log`.
- **Privacy by design (zero prompt storage)**:
  - Gateway-side response caching is intentionally absent — prompts and completions are never written to disk or SQLite. Only token counts, nano-USD rates/charges, latency, status codes, and keyed session-affinity hashes are persisted.
  - Public endpoints (`GET /v1/models`, `POST /v1/chat/completions`) never expose upstream provider identities, costs, or margins.
- **Bounded inputs & TLS**:
  - Gateway request bodies are capped at 8 MB (`DefaultBodyLimit`); webapp request bodies are capped at 2 MB at the ASGI receive layer (including chunked requests).
  - Upstream HTTPS requests use `reqwest` + `rustls` with certificate and hostname verification enabled.
- **Fail-closed encryption key**: both processes refuse to start without `OSTIUM_ENCRYPTION_KEY` (explicit `OSTIUM_ALLOW_INSECURE_DEV_KEY=1` is required for the legacy dev fallback). Provider/crypto secrets and `*_enc` settings are redacted from staff pages, API responses, and non-secret config exports.
- **Safe billing & wallet integrity**: live billing is the default on fresh databases (`shadow_billing_enabled=false`; shadow mode is an explicit admin opt-in). Pre-request wallet holds atomically reserve `available → reserved`, enforce key spend caps concurrently, settle/idempotently bill usage in `BEGIN IMMEDIATE` transactions, cap charges at available funds, release expired holds in a background sweep, and DB triggers reject negative wallet balances.
- **SSRF & redirect hardening**: provider sync and chat proxy disable HTTP redirects and reject link-local/metadata/unspecified addresses; loopback/private upstreams require explicit `OSTIUM_ALLOW_PRIVATE_UPSTREAMS=1`. Provider URL changes while a secret is stored are blocked for maintainers unless the key is re-entered or an admin performs the change.
- **XSS/RBAC hardening**: model slug validation runs on create, update, and import; dynamic copy actions use `data-*` attributes instead of inline JS; settings/import URL, logo, accent color, and theme values are validated; maintainers cannot modify staff-owned accounts or API keys; signup trial credit is granted only after email verification.
- **Payment validation**: NOWPayments webhook signatures are verified with HMAC-SHA512 and constant-time comparison; invoice provider/currency/amount/confirmation checks run before crediting, webhook event IDs are deduplicated, and underpaid or mismatched callbacks are rejected.

## Production Deployment Checklist

1. Bind `ostium-gateway` (Rust, `127.0.0.1:3000`) and `ostium-web` (Python FastAPI, `127.0.0.1:3001`) to loopback behind a TLS-terminating reverse proxy (e.g., Caddy or Nginx) with `OSTIUM_SECURE_COOKIES=true`. Serve the Python webapp from a dedicated venv (`requirements.txt` with audited minimum versions / lockfile in production), never as root.
2. Generate a strong 32-byte `OSTIUM_ENCRYPTION_KEY` (`openssl rand -hex 32`), store it in a `0600` environment file AND back it up in an offline password manager (losing this key makes encrypted provider API keys unrecoverable).
3. Restrict SQLite database directory permissions to `0700` / `0600` and replicate WAL changes to private encrypted object storage via Litestream.
4. Never commit `data/`, `.env` files, or real API keys. `OSTIUM_AUTH_RATE_LIMIT_PER_MIN` throttles login/signup per IP; the webapp enforces a 2 MB request body cap, CSRF on all session-authenticated mutations, `no-store` on non-static responses, and hardened security headers/CSP (`object-src`/`frame-src`/`worker-src 'none'`).
5. Config export bundles never include user credentials, password hashes, session tokens, API-key hashes, or `*_enc` ciphertexts; the optional provider-secrets export is **admin-only** and must be handled as sensitive material (delete after migration). Imports are admin-only, CSRF-protected, strictly validated (settings/URLs/slugs/providers), and audited; `dry_run` previews before applying.
6. Set `OSTIUM_ADMIN_PASSWORD` to a unique strong value (no default is used for fresh installs), change the local admin password from any documented dev value, enable `OSTIUM_SECURE_COOKIES=true` behind HTTPS, and set `OSTIUM_ALLOW_PRIVATE_UPSTREAMS=1` only when intentionally targeting self-hosted loopback/LAN upstreams. Keep backups pruned (`OSTIUM_BACKUP_RETENTION_DAYS`, default 14).
