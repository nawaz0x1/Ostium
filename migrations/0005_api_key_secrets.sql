-- Encrypted-at-rest copies of user API keys so the owner can copy/reveal an existing key later.
-- Never stores plaintext: secret_enc uses the same AES-256-GCM blob layout as providers.api_key_enc
-- with OSTIUM_ENCRYPTION_KEY. Deleting an api_key cascades and removes its encrypted secret.
-- Rows created before this migration have no entry here and cannot be revealed (create a new key).

CREATE TABLE IF NOT EXISTS api_key_secrets (
    api_key_id INTEGER PRIMARY KEY REFERENCES api_keys(id) ON DELETE CASCADE,
    secret_enc BLOB NOT NULL,
    created_at INTEGER NOT NULL
);
