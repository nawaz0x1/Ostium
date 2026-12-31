-- Auto price sync schedule settings for the gateway background worker.
INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES
    ('auto_price_sync_mode', 'interval', 0),
    ('auto_price_sync_time', '03:00', 0);
