-- Admin-configurable site branding: name, logo, default theme and accent color.
-- Additive/idempotent so both Rust `sqlx::migrate!` and Python `db.py` can apply repeatedly.

INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES
    ('site_name', 'Ostium', 0),
    ('site_logo_url', '', 0),
    ('site_logo_text', 'O', 0),
    ('site_default_theme', 'dark', 0),
    ('accent_color', '#f5a623', 0);
