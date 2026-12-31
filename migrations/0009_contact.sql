-- Admin-configurable contact page content (email, social/support links, intro, response time).
-- Additive/idempotent so both Rust `sqlx::migrate!` and Python `db.py` can apply repeatedly.

INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES
    ('contact_enabled', 'true', 0),
    ('contact_title', 'Contact Us', 0),
    ('contact_description', 'Need help with your account, API keys, billing or integrations? Reach out through one of the channels below.', 0),
    ('contact_email', '', 0),
    ('contact_response_time', 'We usually reply within 1 business day.', 0),
    ('contact_support_url', '', 0),
    ('contact_discord_url', '', 0),
    ('contact_x_url', '', 0),
    ('contact_github_url', '', 0);
