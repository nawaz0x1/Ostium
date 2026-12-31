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
  - Gateway request bodies are capped at 8 MB (`DefaultBodyLimit`).
  - Upstream HTTPS requests use `reqwest` + `rustls` with certificate and hostname verification enabled.

## Production Deployment Checklist

1. Bind `ostium-gateway` (Rust, `127.0.0.1:3000`) and `ostium-web` (Python FastAPI, `127.0.0.1:3001`) to loopback behind a TLS-terminating reverse proxy (e.g., Caddy or Nginx) with `OSTIUM_SECURE_COOKIES=true`. Serve the Python webapp from a dedicated venv (`requirements.txt` pinned), never as root.
2. Generate a strong 32-byte `OSTIUM_ENCRYPTION_KEY` (`openssl rand -hex 32`), store it in a `0600` environment file AND back it up in an offline password manager (losing this key makes encrypted provider API keys unrecoverable).
3. Restrict SQLite database directory permissions to `0700` / `0600` and replicate WAL changes to private encrypted object storage via Litestream.
4. Never commit `data/`, `.env` files, or real API keys. `OSTIUM_AUTH_RATE_LIMIT_PER_MIN` throttles login/signup per IP; the webapp enforces a 2 MB request body cap, CSRF on all session-authenticated mutations, and strict security headers/CSP.
5. Config export bundles never include user credentials, password hashes, session tokens, or API-key hashes; the optional provider-secrets export is **admin-only** and must be handled as sensitive material (delete after migration). Imports are admin-only, CSRF-protected, validated, and audited; `dry_run` previews before applying.
