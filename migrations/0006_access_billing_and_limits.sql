-- Post-release feature pack: per-model access control (restricted models for specific users),
-- global rate-limit defaults, and crypto payment invoices/webhooks.
-- Additive/idempotent so both Rust `sqlx::migrate!` and Python `db.py` can apply repeatedly.

CREATE TABLE IF NOT EXISTS model_visibility (
    model_id INTEGER PRIMARY KEY REFERENCES models(id) ON DELETE CASCADE,
    visibility TEXT NOT NULL DEFAULT 'public' CHECK (visibility IN ('public', 'restricted')),
    updated_at INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS model_access (
    model_id INTEGER NOT NULL REFERENCES models(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (model_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_model_access_user ON model_access(user_id);

CREATE TABLE IF NOT EXISTS crypto_invoices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_ref TEXT NOT NULL UNIQUE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    amount_nano INTEGER NOT NULL CHECK (amount_nano > 0),
    currency TEXT NOT NULL DEFAULT 'USD',
    crypto_currency TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT 'manual',
    provider_invoice_id TEXT,
    payment_address TEXT,
    checkout_url TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'confirming', 'paid', 'expired', 'failed', 'canceled')),
    tx_hash TEXT,
    confirmations INTEGER NOT NULL DEFAULT 0,
    amount_crypto TEXT,
    metadata TEXT,
    ledger_entry_id INTEGER REFERENCES ledger_entries(id),
    created_at INTEGER NOT NULL,
    expires_at INTEGER,
    paid_at INTEGER,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_crypto_invoices_user_created ON crypto_invoices(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_crypto_invoices_status ON crypto_invoices(status, created_at DESC);

CREATE TABLE IF NOT EXISTS crypto_webhook_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    event_id TEXT,
    invoice_ref TEXT,
    payload TEXT,
    received_at INTEGER NOT NULL
);

INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES
    ('rate_limits_enabled', 'true', 0),
    ('default_rpm_limit', '0', 0),
    ('default_tpm_limit', '0', 0),
    ('default_max_concurrent', '0', 0),
    ('crypto_payments_enabled', 'false', 0),
    ('crypto_provider', 'manual', 0),
    ('crypto_payout_address', '', 0),
    ('crypto_accepted_currencies', 'USDT,USDC,BTC,ETH', 0),
    ('crypto_api_base_url', 'https://api.nowpayments.io/v1', 0),
    ('crypto_public_base_url', '', 0),
    ('crypto_invoice_ttl_min', '60', 0),
    ('crypto_min_topup_nano', '1000000000', 0),
    ('crypto_max_topup_nano', '100000000000000', 0),
    ('crypto_api_key_enc', '', 0),
    ('crypto_webhook_secret_enc', '', 0);
