-- Admin-configurable browser tab title and homepage landing hero copy.
-- Additive/idempotent so both Rust `sqlx::migrate!` and Python `db.py` can apply repeatedly.

INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES
    ('site_browser_title', '', 0),
    ('landing_headline', 'One API.', 0),
    ('landing_headline_highlight', 'Every model.', 0),
    ('landing_lead', 'Call published LLM models with one key. Live pricing, streaming, exact usage billing and automatic prompt-cache routing.', 0);
