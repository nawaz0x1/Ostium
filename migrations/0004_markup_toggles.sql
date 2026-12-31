-- Independent percentage-markup and fixed-point-markup toggles (global settings + per-model).
-- Additive/idempotent so both Rust `sqlx::migrate!` and Python `db.py` can apply repeatedly.

CREATE TABLE IF NOT EXISTS model_markup_toggles (
    model_id INTEGER PRIMARY KEY REFERENCES models(id) ON DELETE CASCADE,
    percentage_enabled INTEGER NOT NULL DEFAULT 1,
    fixed_enabled INTEGER NOT NULL DEFAULT 1
);

INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES
    ('percentage_markup_enabled', 'true', 0),
    ('fixed_markup_enabled', 'true', 0);
