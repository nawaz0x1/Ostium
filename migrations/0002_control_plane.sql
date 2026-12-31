-- Additional control-plane tables for the Python `ostium-web` admin console.
-- Shared SQLite WAL database; safe for the Rust gateway (which only reads its own tables).

CREATE TABLE IF NOT EXISTS provider_health (
    provider_id INTEGER PRIMARY KEY REFERENCES providers(id) ON DELETE CASCADE,
    alive INTEGER NOT NULL DEFAULT 0,
    last_status INTEGER,
    latency_ms REAL,
    message TEXT,
    checked_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS user_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    author_id INTEGER NOT NULL REFERENCES users(id),
    note TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_user_notes_user_created ON user_notes(user_id, created_at DESC);
