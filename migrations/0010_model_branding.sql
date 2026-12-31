-- Per-model display branding: custom icon/logo URL (or data URL) and display vendor label.
-- Additive/idempotent so both Rust `sqlx::migrate!` and Python `db.py` can apply repeatedly.

CREATE TABLE IF NOT EXISTS model_branding (
    model_id INTEGER PRIMARY KEY REFERENCES models(id) ON DELETE CASCADE,
    logo_url TEXT,
    vendor_name TEXT,
    updated_at INTEGER NOT NULL DEFAULT 0
);
