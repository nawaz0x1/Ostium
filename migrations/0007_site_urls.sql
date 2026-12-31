-- Admin-configurable site domain and public URLs (docs snippets, API host display, callbacks).
-- Additive/idempotent so both Rust `sqlx::migrate!` and Python `db.py` can apply repeatedly.

INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES
    ('site_domain', '', 0),
    ('public_web_url', '', 0),
    ('public_gateway_url', '', 0);
