-- Ostium M1 initial schema (SQLite WAL, integer nano-USD, UTC unix timestamps)

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT,
    role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('user', 'maintainer', 'admin')),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended', 'deleted')),
    email_verified_at INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS email_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('verify', 'reset')),
    token_hash TEXT NOT NULL UNIQUE,
    expires_at INTEGER NOT NULL,
    used_at INTEGER,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    csrf_token_hash TEXT NOT NULL,
    ip TEXT,
    user_agent TEXT,
    created_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_expires_at ON sessions(expires_at);

CREATE TABLE IF NOT EXISTS api_keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    name TEXT NOT NULL,
    key_prefix TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 1,
    expires_at INTEGER,
    allowed_model_ids TEXT,
    rpm_limit INTEGER,
    tpm_limit INTEGER,
    max_concurrent INTEGER,
    spend_limit_nano INTEGER,
    spent_nano INTEGER NOT NULL DEFAULT 0,
    last_used_at INTEGER,
    last_used_ip TEXT,
    created_at INTEGER NOT NULL,
    revoked_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_api_keys_user_id ON api_keys(user_id);

CREATE TABLE IF NOT EXISTS providers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    slug TEXT NOT NULL UNIQUE,
    base_url TEXT NOT NULL,
    api_key_enc BLOB NOT NULL,
    kind TEXT NOT NULL DEFAULT 'openai' CHECK (kind IN ('openai')),
    enabled INTEGER NOT NULL DEFAULT 1,
    timeout_ms INTEGER NOT NULL DEFAULT 180000,
    stream_usage INTEGER NOT NULL DEFAULT 1,
    extra_headers TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS provider_models (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider_id INTEGER NOT NULL REFERENCES providers(id) ON DELETE RESTRICT,
    upstream_model_id TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    context_length INTEGER,
    max_output_tokens INTEGER,
    capabilities TEXT,
    cost_input_nano INTEGER NOT NULL DEFAULT 0,
    cost_output_nano INTEGER NOT NULL DEFAULT 0,
    cost_cached_input_nano INTEGER NOT NULL DEFAULT 0,
    cost_cache_write_nano INTEGER NOT NULL DEFAULT 0,
    cost_source TEXT NOT NULL DEFAULT 'manual' CHECK (cost_source IN ('manual', 'synced')),
    cost_synced_at INTEGER,
    cost_effective_from INTEGER NOT NULL,
    UNIQUE (provider_id, upstream_model_id)
);
CREATE INDEX IF NOT EXISTS idx_provider_models_provider_id ON provider_models(provider_id);

CREATE TABLE IF NOT EXISTS models (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    description TEXT,
    context_length INTEGER,
    max_output_tokens INTEGER,
    capabilities TEXT NOT NULL DEFAULT '{}',
    deprecation_date INTEGER,
    auto_markup_enabled INTEGER NOT NULL DEFAULT 0,
    markup_bps INTEGER,
    fixed_markup_input_nano INTEGER,
    fixed_markup_output_nano INTEGER,
    fixed_markup_cached_input_nano INTEGER,
    fixed_markup_cache_write_nano INTEGER,
    auto_price_basis TEXT NOT NULL DEFAULT 'max' CHECK (auto_price_basis IN ('max', 'weighted')),
    enabled INTEGER NOT NULL DEFAULT 0,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS model_prices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    model_id INTEGER NOT NULL REFERENCES models(id) ON DELETE RESTRICT,
    input_nano INTEGER NOT NULL,
    output_nano INTEGER NOT NULL,
    cached_input_nano INTEGER NOT NULL DEFAULT 0,
    cache_write_nano INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual', 'auto_markup', 'import')),
    markup_bps INTEGER,
    fixed_input_nano INTEGER,
    fixed_output_nano INTEGER,
    fixed_cached_input_nano INTEGER,
    fixed_cache_write_nano INTEGER,
    effective_from INTEGER NOT NULL,
    created_by INTEGER REFERENCES users(id),
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_model_prices_lookup ON model_prices(model_id, effective_from DESC, id DESC);

CREATE TABLE IF NOT EXISTS model_targets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    model_id INTEGER NOT NULL REFERENCES models(id) ON DELETE CASCADE,
    provider_model_id INTEGER NOT NULL REFERENCES provider_models(id) ON DELETE RESTRICT,
    weight INTEGER NOT NULL DEFAULT 100 CHECK (weight >= 0 AND weight <= 100),
    priority INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL,
    UNIQUE (model_id, provider_model_id)
);
CREATE INDEX IF NOT EXISTS idx_model_targets_model_id ON model_targets(model_id);

CREATE TABLE IF NOT EXISTS routing_affinities (
    affinity_key TEXT PRIMARY KEY,
    api_key_id INTEGER REFERENCES api_keys(id) ON DELETE CASCADE,
    model_id INTEGER NOT NULL REFERENCES models(id) ON DELETE CASCADE,
    provider_model_id INTEGER NOT NULL REFERENCES provider_models(id) ON DELETE CASCADE,
    source TEXT NOT NULL DEFAULT 'new' CHECK (source IN ('new', 'fallback', 'overflow')),
    bound_at INTEGER NOT NULL,
    last_used_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    request_count INTEGER NOT NULL DEFAULT 0,
    fallback_count INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_routing_affinities_expires_at ON routing_affinities(expires_at);
CREATE INDEX IF NOT EXISTS idx_routing_affinities_model_id ON routing_affinities(model_id);

CREATE TABLE IF NOT EXISTS wallets (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE RESTRICT,
    available_nano INTEGER NOT NULL DEFAULT 0,
    reserved_nano INTEGER NOT NULL DEFAULT 0 CHECK (reserved_nano >= 0),
    lifetime_topped_up_nano INTEGER NOT NULL DEFAULT 0,
    lifetime_spent_nano INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS holds (
    id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    api_key_id INTEGER REFERENCES api_keys(id) ON DELETE SET NULL,
    amount_nano INTEGER NOT NULL CHECK (amount_nano >= 0),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'settled', 'released', 'expired')),
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    closed_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_holds_user_status ON holds(user_id, status);
CREATE INDEX IF NOT EXISTS idx_holds_status_expires ON holds(status, expires_at);

CREATE TABLE IF NOT EXISTS ledger_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    kind TEXT NOT NULL CHECK (kind IN ('topup', 'usage', 'adjustment', 'refund', 'promo')),
    amount_nano INTEGER NOT NULL,
    balance_after_nano INTEGER NOT NULL,
    hold_id TEXT,
    usage_id TEXT,
    topup_id TEXT,
    idempotency_key TEXT UNIQUE,
    description TEXT,
    admin_id INTEGER REFERENCES users(id),
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ledger_user_created ON ledger_entries(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS usage_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL UNIQUE,
    user_id INTEGER NOT NULL,
    api_key_id INTEGER,
    source TEXT NOT NULL DEFAULT 'api' CHECK (source IN ('api', 'playground')),
    model_id INTEGER NOT NULL,
    model_slug TEXT NOT NULL,
    provider_id INTEGER NOT NULL,
    upstream_model_id TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    stream INTEGER NOT NULL DEFAULT 0,
    status_code INTEGER NOT NULL,
    finish_reason TEXT,
    error_code TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cached_input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    estimated INTEGER NOT NULL DEFAULT 0,
    sell_input_nano INTEGER,
    sell_output_nano INTEGER,
    sell_cached_nano INTEGER,
    sell_cache_write_nano INTEGER,
    cost_input_nano INTEGER,
    cost_output_nano INTEGER,
    cost_cached_nano INTEGER,
    cost_cache_write_nano INTEGER,
    charge_nano INTEGER NOT NULL DEFAULT 0,
    cost_nano INTEGER NOT NULL DEFAULT 0,
    margin_nano INTEGER NOT NULL DEFAULT 0,
    shadow_billed INTEGER NOT NULL DEFAULT 1,
    hold_id TEXT,
    latency_ms INTEGER,
    ttft_ms INTEGER,
    upstream_request_id TEXT,
    affinity_status TEXT,
    created_at INTEGER NOT NULL,
    completed_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_usage_user_created ON usage_events(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_usage_key_created ON usage_events(api_key_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_usage_model_created ON usage_events(model_id, created_at DESC);

CREATE TABLE IF NOT EXISTS admin_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id INTEGER NOT NULL REFERENCES users(id),
    action TEXT NOT NULL,
    target_type TEXT,
    target_id TEXT,
    details TEXT,
    ip TEXT,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_created ON admin_audit_log(created_at DESC);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES
    ('catalog_version', '1', 0),
    ('signup_enabled', 'true', 0),
    ('trial_credit_nano', '0', 0),
    ('public_models_endpoint', 'true', 0),
    ('shadow_billing_enabled', 'true', 0),
    ('affinity_enabled', 'true', 0),
    ('affinity_ttl_sec', '3600', 0),
    ('auto_price_sync_enabled', 'false', 0),
    ('auto_price_sync_interval_sec', '3600', 0),
    ('default_markup_bps', '5000', 0),
    ('default_fixed_input_nano', '0', 0),
    ('default_fixed_output_nano', '0', 0),
    ('default_fixed_cached_input_nano', '0', 0),
    ('default_fixed_cache_write_nano', '0', 0),
    ('min_output_floor', '16', 0);
