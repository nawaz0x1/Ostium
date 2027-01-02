//! Ostium SQLite persistence layer, migrations, role guards, catalog snapshot loader,
//! and automatic provider price sync + percentage-markup repricing engine.
//!
//! # Section Map (search for these headings)
//! - Settings & catalog version (bump on any gateway-visible catalog change)
//! - Identity: users, sessions, email tokens, last-admin-guarded role changes
//! - Wallets & audited credit adjustments (ledger invariant in one transaction)
//! - API keys (hashed secrets, RPM/TPM/concurrency/spend/model allowlist fields)
//! - Providers & provider models (AES-256-GCM encrypted keys; synced vs manual costs)
//! - Public catalog, targets, manual prices & auto-markup repricing
//! - Affinity bindings, usage metering/settlement & admin overview/audit reads
//! - Catalog snapshot loader (read model consumed by Rust gateway; Python mirrors admin views)
//!
//! Python control-plane parity lives in `webapp/ostium_web/store.py`; both apply the same
//! `migrations/*.sql` and must keep encryption/password hashing/money/HTML contracts identical
//! (see `docs/WEBAPP_TRANSITION.md`).

pub mod crypto;
pub mod models;

use std::collections::{HashMap, HashSet};
use std::str::FromStr;
use std::sync::Arc;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use ostium_core::catalog::{
    ModelCapabilities, PublicModelObject, PublicModelsListResponse, compute_models_etag,
};
use ostium_core::pricing::{
    AutoMarkupDecision, AutoMarkupPolicy, AutoPriceBasis, TargetCostInput, TokenRates,
    UpstreamModelInfo, compute_auto_markup_rates,
};
use serde_json::json;
use sqlx::sqlite::{SqliteConnectOptions, SqliteJournalMode, SqlitePoolOptions, SqliteSynchronous};
use sqlx::{Row, Sqlite, SqlitePool, Transaction};
use thiserror::Error;
use tokio::sync::Mutex;

use crate::crypto::{
    CryptoError, EncryptionKey, generate_api_key, generate_random_token, hash_password, sha256_hex,
    verify_password,
};
use crate::models::*;

#[derive(Debug, Error)]
pub enum StoreError {
    #[error("database error: {0}")]
    Db(#[from] sqlx::Error),
    #[error("migration error: {0}")]
    Migrate(#[from] sqlx::migrate::MigrateError),
    #[error("crypto error: {0}")]
    Crypto(#[from] CryptoError),
    #[error("not found: {0}")]
    NotFound(String),
    #[error("conflict: {0}")]
    Conflict(String),
    #[error("unauthorized: {0}")]
    Unauthorized(String),
    #[error("forbidden: {0}")]
    Forbidden(String),
    #[error("validation error: {0}")]
    Validation(String),
    #[error("insufficient wallet balance: need {required_nano}, available {available_nano}")]
    InsufficientFunds {
        available_nano: i64,
        required_nano: i64,
    },
    #[error("API key spend limit exceeded")]
    SpendLimitExceeded,
}

fn dummy_password_hash() -> &'static str {
    static DUMMY: std::sync::OnceLock<String> = std::sync::OnceLock::new();
    DUMMY.get_or_init(|| hash_password("ostium-dummy-password-not-used").unwrap_or_default())
}

pub fn unix_now() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs() as i64
}

/// Shared SQLite store with single-writer serialization (`write_lock`) and AES-256-GCM key encryption.
#[derive(Clone)]
pub struct OstiumStore {
    pool: SqlitePool,
    write_lock: Arc<Mutex<()>>,
    enc_key: EncryptionKey,
}

impl OstiumStore {
    /// Opens a SQLite database URL (e.g. `"sqlite://data/ostium.db"` or `"sqlite::memory:"`),
    /// applies WAL + FULL durability pragmas, and runs embedded migrations.
    pub async fn connect(db_url: &str, enc_key: EncryptionKey) -> Result<Self, StoreError> {
        let is_memory = db_url.contains(":memory:");
        let opts = SqliteConnectOptions::from_str(db_url)?
            .create_if_missing(true)
            .foreign_keys(true)
            .busy_timeout(Duration::from_millis(5_000))
            .journal_mode(if is_memory {
                SqliteJournalMode::Memory
            } else {
                SqliteJournalMode::Wal
            })
            .synchronous(SqliteSynchronous::Full)
            .pragma("temp_store", "MEMORY");

        let max_conns = if is_memory { 1 } else { 8 };
        let pool = SqlitePoolOptions::new()
            .max_connections(max_conns)
            .connect_with(opts)
            .await?;
        let is_fresh_db: i64 = sqlx::query_scalar(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='settings'",
        )
        .fetch_one(&pool)
        .await
        .unwrap_or(1);

        sqlx::migrate!("../../migrations").run(&pool).await?;
        if is_fresh_db == 0 {
            // Security default: fresh deployments bill live until an admin explicitly enables shadow mode.
            sqlx::query("UPDATE settings SET value = 'false' WHERE key = 'shadow_billing_enabled'")
                .execute(&pool)
                .await?;
        }

        Ok(Self {
            pool,
            write_lock: Arc::new(Mutex::new(())),
            enc_key,
        })
    }

    pub fn pool(&self) -> &SqlitePool {
        &self.pool
    }

    // ── Settings & catalog version ──────────────────────────────────────────

    pub async fn get_setting(&self, key: &str) -> Result<Option<String>, StoreError> {
        let row = sqlx::query("SELECT value FROM settings WHERE key = ?")
            .bind(key)
            .fetch_optional(&self.pool)
            .await?;
        Ok(row.map(|r| r.get::<String, _>("value")))
    }

    pub async fn get_all_settings(&self) -> Result<HashMap<String, String>, StoreError> {
        let rows = sqlx::query("SELECT key, value FROM settings")
            .fetch_all(&self.pool)
            .await?;
        let mut map = HashMap::with_capacity(rows.len());
        for r in rows {
            map.insert(r.get("key"), r.get("value"));
        }
        Ok(map)
    }

    pub async fn update_settings(
        &self,
        actor_admin_id: i64,
        updates: &[(&str, &str)],
        ip: Option<&str>,
    ) -> Result<(), StoreError> {
        let _guard = self.write_lock.lock().await;
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;
        let now = unix_now();
        for (k, v) in updates {
            sqlx::query(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)
                 ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            )
            .bind(k)
            .bind(v)
            .bind(now)
            .execute(&mut *tx)
            .await?;
        }
        Self::bump_catalog_version_tx(&mut tx, now).await?;
        Self::insert_audit_tx(
            &mut tx,
            actor_admin_id,
            "settings.update",
            Some("settings"),
            None,
            &json!({ "keys": updates.iter().map(|(k, v)| (*k, *v)).collect::<Vec<_>>() })
                .to_string(),
            ip,
            now,
        )
        .await?;
        tx.commit().await?;
        Ok(())
    }

    async fn bump_catalog_version_tx(
        tx: &mut Transaction<'_, Sqlite>,
        now: i64,
    ) -> Result<i64, StoreError> {
        let current: i64 = sqlx::query("SELECT value FROM settings WHERE key = 'catalog_version'")
            .fetch_optional(&mut **tx)
            .await?
            .and_then(|r| r.get::<String, _>("value").parse::<i64>().ok())
            .unwrap_or(1);
        let next = current + 1;
        sqlx::query(
            "INSERT INTO settings (key, value, updated_at) VALUES ('catalog_version', ?, ?)
             ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        )
        .bind(next.to_string())
        .bind(now)
        .execute(&mut **tx)
        .await?;
        Ok(next)
    }

    #[allow(clippy::too_many_arguments)]
    async fn insert_audit_tx(
        tx: &mut Transaction<'_, Sqlite>,
        admin_id: i64,
        action: &str,
        target_type: Option<&str>,
        target_id: Option<&str>,
        details: &str,
        ip: Option<&str>,
        now: i64,
    ) -> Result<(), StoreError> {
        sqlx::query(
            "INSERT INTO admin_audit_log (admin_id, action, target_type, target_id, details, ip, created_at)
             VALUES (?, ?, ?, ?, ?, ?, ?)",
        )
        .bind(admin_id)
        .bind(action)
        .bind(target_type)
        .bind(target_id)
        .bind(details)
        .bind(ip)
        .bind(now)
        .execute(&mut **tx)
        .await?;
        Ok(())
    }

    // ── Identity: Users, Sessions, Email Tokens, Staff Roles ────────────────

    pub async fn seed_admin_if_needed(
        &self,
        email: &str,
        password: &str,
    ) -> Result<UserRecord, StoreError> {
        if let Some(existing) = self.get_user_by_email(email).await? {
            return Ok(existing);
        }
        self.create_user(email, password, Role::Admin, true).await
    }

    pub async fn create_user(
        &self,
        email: &str,
        password: &str,
        role: Role,
        verified: bool,
    ) -> Result<UserRecord, StoreError> {
        let email = email.trim().to_lowercase();
        if !email.contains('@') || email.len() < 3 {
            return Err(StoreError::Validation("invalid email address".into()));
        }
        if password.len() < 8 {
            return Err(StoreError::Validation(
                "password must be at least 8 characters".into(),
            ));
        }
        let pw_hash = hash_password(password)?;
        let now = unix_now();
        let verified_at = verified.then_some(now);

        let _guard = self.write_lock.lock().await;
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;

        let dup = sqlx::query("SELECT id FROM users WHERE email = ?")
            .bind(&email)
            .fetch_optional(&mut *tx)
            .await?;
        if dup.is_some() {
            return Err(StoreError::Conflict("email is already registered".into()));
        }

        let res = sqlx::query(
            "INSERT INTO users (email, password_hash, role, status, email_verified_at, created_at, updated_at)
             VALUES (?, ?, ?, 'active', ?, ?, ?)",
        )
        .bind(&email)
        .bind(&pw_hash)
        .bind(role.as_str())
        .bind(verified_at)
        .bind(now)
        .bind(now)
        .execute(&mut *tx)
        .await?;
        let user_id = res.last_insert_rowid();

        sqlx::query(
            "INSERT INTO wallets (user_id, available_nano, reserved_nano, lifetime_topped_up_nano, lifetime_spent_nano, updated_at)
             VALUES (?, 0, 0, 0, 0, ?)",
        )
        .bind(user_id)
        .bind(now)
        .execute(&mut *tx)
        .await?;

        tx.commit().await?;

        Ok(UserRecord {
            id: user_id,
            email,
            role,
            status: "active".into(),
            email_verified_at: verified_at,
            created_at: now,
            updated_at: now,
        })
    }

    pub async fn get_user_by_email(&self, email: &str) -> Result<Option<UserRecord>, StoreError> {
        let row = sqlx::query(
            "SELECT id, email, role, status, email_verified_at, created_at, updated_at
             FROM users WHERE email = ?",
        )
        .bind(email.trim())
        .fetch_optional(&self.pool)
        .await?;
        Ok(row.map(|r| Self::map_user_row(&r)))
    }

    pub async fn get_user_by_id(&self, user_id: i64) -> Result<Option<UserRecord>, StoreError> {
        let row = sqlx::query(
            "SELECT id, email, role, status, email_verified_at, created_at, updated_at
             FROM users WHERE id = ?",
        )
        .bind(user_id)
        .fetch_optional(&self.pool)
        .await?;
        Ok(row.map(|r| Self::map_user_row(&r)))
    }

    pub async fn list_users(&self) -> Result<Vec<UserRecord>, StoreError> {
        let rows = sqlx::query(
            "SELECT id, email, role, status, email_verified_at, created_at, updated_at
             FROM users ORDER BY id ASC",
        )
        .fetch_all(&self.pool)
        .await?;
        Ok(rows.iter().map(Self::map_user_row).collect())
    }

    fn map_user_row(r: &sqlx::sqlite::SqliteRow) -> UserRecord {
        let role_str: String = r.get("role");
        UserRecord {
            id: r.get("id"),
            email: r.get("email"),
            role: Role::parse(&role_str).unwrap_or(Role::User),
            status: r.get("status"),
            email_verified_at: r.get("email_verified_at"),
            created_at: r.get("created_at"),
            updated_at: r.get("updated_at"),
        }
    }

    pub async fn authenticate_user(
        &self,
        email: &str,
        password: &str,
    ) -> Result<UserRecord, StoreError> {
        if password.len() > 4096 {
            return Err(StoreError::Unauthorized("invalid email or password".into()));
        }
        let row = sqlx::query(
            "SELECT id, email, password_hash, role, status, email_verified_at, created_at, updated_at
             FROM users WHERE email = ?",
        )
        .bind(email.trim().to_lowercase())
        .fetch_optional(&self.pool)
        .await?;
        let Some(row) = row else {
            let _ = verify_password(password, dummy_password_hash());
            return Err(StoreError::Unauthorized("invalid email or password".into()));
        };
        let status: String = row.get("status");
        let pw_hash: Option<String> = row.get("password_hash");
        let password_ok = pw_hash
            .as_deref()
            .map(|h| verify_password(password, h))
            .unwrap_or(false);
        if !password_ok || status != "active" {
            return Err(StoreError::Unauthorized("invalid email or password".into()));
        }
        Ok(Self::map_user_row(&row))
    }

    /// Creates a browser session, returning `(raw_session_cookie_token, raw_csrf_token)`.
    pub async fn create_session(
        &self,
        user_id: i64,
        ttl_sec: i64,
        ip: Option<&str>,
        user_agent: Option<&str>,
    ) -> Result<(String, String), StoreError> {
        let (raw_session, session_hash) = generate_random_token();
        let (raw_csrf, csrf_hash) = generate_random_token();
        let now = unix_now();
        let expires_at = now + ttl_sec.max(300);

        let _guard = self.write_lock.lock().await;
        sqlx::query(
            "INSERT INTO sessions (token_hash, user_id, csrf_token_hash, ip, user_agent, created_at, last_seen_at, expires_at)
             VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        )
        .bind(&session_hash)
        .bind(user_id)
        .bind(&csrf_hash)
        .bind(ip)
        .bind(user_agent)
        .bind(now)
        .bind(now)
        .bind(expires_at)
        .execute(&self.pool)
        .await?;

        Ok((raw_session, raw_csrf))
    }

    pub async fn authenticate_session(
        &self,
        raw_session_token: &str,
    ) -> Result<Option<SessionAuth>, StoreError> {
        let token_hash = sha256_hex(raw_session_token.trim());
        let now = unix_now();
        let row = sqlx::query(
            "SELECT s.csrf_token_hash, u.id, u.email, u.role, u.status, u.email_verified_at, u.created_at, u.updated_at
             FROM sessions s
             JOIN users u ON u.id = s.user_id
             WHERE s.token_hash = ? AND s.expires_at > ? AND u.status = 'active'",
        )
        .bind(&token_hash)
        .bind(now)
        .fetch_optional(&self.pool)
        .await?;

        Ok(row.map(|r| SessionAuth {
            csrf_token_hash: r.get("csrf_token_hash"),
            user: Self::map_user_row(&r),
        }))
    }

    pub async fn delete_session(&self, raw_session_token: &str) -> Result<(), StoreError> {
        let token_hash = sha256_hex(raw_session_token.trim());
        let _guard = self.write_lock.lock().await;
        sqlx::query("DELETE FROM sessions WHERE token_hash = ?")
            .bind(&token_hash)
            .execute(&self.pool)
            .await?;
        Ok(())
    }

    pub async fn create_email_token(
        &self,
        user_id: i64,
        kind: &str,
        ttl_sec: i64,
    ) -> Result<String, StoreError> {
        if kind != "verify" && kind != "reset" {
            return Err(StoreError::Validation("invalid email token kind".into()));
        }
        let (raw, hash) = generate_random_token();
        let now = unix_now();
        let _guard = self.write_lock.lock().await;
        sqlx::query(
            "INSERT INTO email_tokens (user_id, kind, token_hash, expires_at, created_at)
             VALUES (?, ?, ?, ?, ?)",
        )
        .bind(user_id)
        .bind(kind)
        .bind(&hash)
        .bind(now + ttl_sec)
        .bind(now)
        .execute(&self.pool)
        .await?;
        Ok(raw)
    }

    pub async fn consume_verify_email_token(&self, raw_token: &str) -> Result<i64, StoreError> {
        let hash = sha256_hex(raw_token.trim());
        let now = unix_now();
        let _guard = self.write_lock.lock().await;
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;
        let row = sqlx::query(
            "SELECT id, user_id FROM email_tokens
             WHERE token_hash = ? AND kind = 'verify' AND used_at IS NULL AND expires_at > ?",
        )
        .bind(&hash)
        .bind(now)
        .fetch_optional(&mut *tx)
        .await?
        .ok_or_else(|| StoreError::Validation("invalid or expired verification token".into()))?;

        let token_id: i64 = row.get("id");
        let user_id: i64 = row.get("user_id");

        sqlx::query("UPDATE email_tokens SET used_at = ? WHERE id = ?")
            .bind(now)
            .bind(token_id)
            .execute(&mut *tx)
            .await?;
        sqlx::query(
            "UPDATE users SET email_verified_at = COALESCE(email_verified_at, ?), updated_at = ? WHERE id = ?",
        )
        .bind(now)
        .bind(now)
        .bind(user_id)
        .execute(&mut *tx)
        .await?;

        tx.commit().await?;
        Ok(user_id)
    }

    /// Promotes or demotes a user (`user` <-> `maintainer` <-> `admin`) (§4.3–4.4).
    ///
    /// Enforces:
    /// - Only `admin` actors may change roles.
    /// - The last active `admin` can **never** be demoted.
    /// - Target's sessions are invalidated immediately and an `admin_audit_log` entry is written.
    pub async fn change_user_role(
        &self,
        actor_admin_id: i64,
        target_user_id: i64,
        new_role: Role,
        reason: &str,
        ip: Option<&str>,
    ) -> Result<UserRecord, StoreError> {
        let reason = reason.trim();
        if reason.is_empty() {
            return Err(StoreError::Validation(
                "reason is required for role changes".into(),
            ));
        }

        let _guard = self.write_lock.lock().await;
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;
        let now = unix_now();

        let actor_row = sqlx::query("SELECT role, status FROM users WHERE id = ?")
            .bind(actor_admin_id)
            .fetch_optional(&mut *tx)
            .await?
            .ok_or_else(|| StoreError::Unauthorized("actor not found".into()))?;
        let actor_role = Role::parse(&actor_row.get::<String, _>("role")).unwrap_or(Role::User);
        let actor_status: String = actor_row.get("status");
        if !actor_role.is_admin() || actor_status != "active" {
            return Err(StoreError::Forbidden(
                "only an active admin can change staff roles".into(),
            ));
        }

        let target_row = sqlx::query(
            "SELECT id, email, role, status, email_verified_at, created_at, updated_at
             FROM users WHERE id = ?",
        )
        .bind(target_user_id)
        .fetch_optional(&mut *tx)
        .await?
        .ok_or_else(|| StoreError::NotFound("target user not found".into()))?;

        let old_role = Role::parse(&target_row.get::<String, _>("role")).unwrap_or(Role::User);
        let target_status: String = target_row.get("status");

        if old_role == Role::Admin && new_role != Role::Admin && target_status == "active" {
            let active_admins: i64 = sqlx::query_scalar(
                "SELECT COUNT(*) FROM users WHERE role = 'admin' AND status = 'active'",
            )
            .fetch_one(&mut *tx)
            .await?;
            if active_admins <= 1 {
                return Err(StoreError::Validation(
                    "cannot demote the last active admin".into(),
                ));
            }
        }

        sqlx::query("UPDATE users SET role = ?, updated_at = ? WHERE id = ?")
            .bind(new_role.as_str())
            .bind(now)
            .bind(target_user_id)
            .execute(&mut *tx)
            .await?;

        // Invalidate all sessions of the target user on role change (§4.4).
        sqlx::query("DELETE FROM sessions WHERE user_id = ?")
            .bind(target_user_id)
            .execute(&mut *tx)
            .await?;

        Self::insert_audit_tx(
            &mut tx,
            actor_admin_id,
            "user.role_change",
            Some("user"),
            Some(&target_user_id.to_string()),
            &json!({
                "old_role": old_role.as_str(),
                "new_role": new_role.as_str(),
                "reason": reason,
            })
            .to_string(),
            ip,
            now,
        )
        .await?;

        tx.commit().await?;

        Ok(UserRecord {
            id: target_user_id,
            email: target_row.get("email"),
            role: new_role,
            status: target_status,
            email_verified_at: target_row.get("email_verified_at"),
            created_at: target_row.get("created_at"),
            updated_at: now,
        })
    }

    // ── Wallets & Audited Credit Adjustments ────────────────────────────────

    pub async fn get_wallet(&self, user_id: i64) -> Result<WalletRecord, StoreError> {
        let row = sqlx::query(
            "SELECT user_id, available_nano, reserved_nano, lifetime_topped_up_nano, lifetime_spent_nano
             FROM wallets WHERE user_id = ?",
        )
        .bind(user_id)
        .fetch_optional(&self.pool)
        .await?
        .ok_or_else(|| StoreError::NotFound(format!("wallet not found for user {user_id}")))?;

        Ok(WalletRecord {
            user_id: row.get("user_id"),
            available_nano: row.get("available_nano"),
            reserved_nano: row.get("reserved_nano"),
            lifetime_topped_up_nano: row.get("lifetime_topped_up_nano"),
            lifetime_spent_nano: row.get("lifetime_spent_nano"),
        })
    }

    pub async fn adjust_user_credits(
        &self,
        actor_staff_id: i64,
        target_user_id: i64,
        amount_nano: i64,
        kind: &str,
        reason: &str,
        ip: Option<&str>,
    ) -> Result<WalletRecord, StoreError> {
        if !matches!(kind, "topup" | "adjustment" | "refund" | "promo") {
            return Err(StoreError::Validation("invalid ledger credit kind".into()));
        }
        if amount_nano == 0 {
            return Err(StoreError::Validation("amount cannot be zero".into()));
        }
        if reason.trim().is_empty() {
            return Err(StoreError::Validation("reason is required".into()));
        }

        let _guard = self.write_lock.lock().await;
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;
        let now = unix_now();

        let w = sqlx::query(
            "SELECT available_nano, reserved_nano, lifetime_topped_up_nano, lifetime_spent_nano
             FROM wallets WHERE user_id = ?",
        )
        .bind(target_user_id)
        .fetch_optional(&mut *tx)
        .await?
        .ok_or_else(|| StoreError::NotFound("target wallet not found".into()))?;

        let avail: i64 = w.get("available_nano");
        let reserved: i64 = w.get("reserved_nano");
        let topped: i64 = w.get("lifetime_topped_up_nano");
        let spent: i64 = w.get("lifetime_spent_nano");

        let new_avail = avail
            .checked_add(amount_nano)
            .ok_or_else(|| StoreError::Validation("wallet overflow".into()))?;
        if new_avail < 0 {
            return Err(StoreError::Validation(
                "adjustment would make the wallet balance negative".into(),
            ));
        }
        let new_topped = if kind == "topup" && amount_nano > 0 {
            topped.saturating_add(amount_nano)
        } else {
            topped
        };
        let balance_after = new_avail
            .checked_add(reserved)
            .ok_or_else(|| StoreError::Validation("wallet total overflow".into()))?;

        sqlx::query(
            "UPDATE wallets SET available_nano = ?, lifetime_topped_up_nano = ?, updated_at = ?
             WHERE user_id = ?",
        )
        .bind(new_avail)
        .bind(new_topped)
        .bind(now)
        .bind(target_user_id)
        .execute(&mut *tx)
        .await?;

        sqlx::query(
            "INSERT INTO ledger_entries (user_id, kind, amount_nano, balance_after_nano, description, admin_id, created_at)
             VALUES (?, ?, ?, ?, ?, ?, ?)",
        )
        .bind(target_user_id)
        .bind(kind)
        .bind(amount_nano)
        .bind(balance_after)
        .bind(reason.trim())
        .bind(actor_staff_id)
        .bind(now)
        .execute(&mut *tx)
        .await?;

        Self::insert_audit_tx(
            &mut tx,
            actor_staff_id,
            "wallet.credit_edit",
            Some("user"),
            Some(&target_user_id.to_string()),
            &json!({
                "kind": kind,
                "amount_nano": amount_nano,
                "balance_after_nano": balance_after,
                "reason": reason.trim(),
            })
            .to_string(),
            ip,
            now,
        )
        .await?;

        tx.commit().await?;

        Ok(WalletRecord {
            user_id: target_user_id,
            available_nano: new_avail,
            reserved_nano: reserved,
            lifetime_topped_up_nano: new_topped,
            lifetime_spent_nano: spent,
        })
    }

    // ── API Keys ────────────────────────────────────────────────────────────

    pub async fn create_api_key(
        &self,
        user_id: i64,
        name: &str,
        rpm_limit: Option<i64>,
        spend_limit_nano: Option<i64>,
        allowed_models: Option<&[String]>,
    ) -> Result<(ApiKeyMeta, String), StoreError> {
        let clean_name = if name.trim().is_empty() {
            "Default Key"
        } else {
            name.trim()
        };
        let (raw_secret, prefix, key_hash) = generate_api_key();
        let allowed_json = allowed_models.map(|m| serde_json::to_string(m).unwrap_or_default());
        let now = unix_now();

        let _guard = self.write_lock.lock().await;
        let res = sqlx::query(
            "INSERT INTO api_keys (user_id, name, key_prefix, key_hash, enabled, allowed_model_ids, rpm_limit, spend_limit_nano, created_at)
             VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?)",
        )
        .bind(user_id)
        .bind(clean_name)
        .bind(&prefix)
        .bind(&key_hash)
        .bind(&allowed_json)
        .bind(rpm_limit)
        .bind(spend_limit_nano)
        .bind(now)
        .execute(&self.pool)
        .await?;

        let meta = ApiKeyMeta {
            id: res.last_insert_rowid(),
            user_id,
            name: clean_name.to_string(),
            key_prefix: prefix,
            enabled: true,
            expires_at: None,
            allowed_models: allowed_models.map(|s| s.to_vec()),
            rpm_limit,
            spend_limit_nano,
            spent_nano: 0,
            last_used_at: None,
            created_at: now,
            revoked_at: None,
        };
        Ok((meta, raw_secret))
    }

    pub async fn list_user_api_keys(&self, user_id: i64) -> Result<Vec<ApiKeyMeta>, StoreError> {
        let rows = sqlx::query(
            "SELECT id, user_id, name, key_prefix, enabled, expires_at, allowed_model_ids,
                    rpm_limit, spend_limit_nano, spent_nano, last_used_at, created_at, revoked_at
             FROM api_keys WHERE user_id = ? ORDER BY id DESC",
        )
        .bind(user_id)
        .fetch_all(&self.pool)
        .await?;

        Ok(rows
            .into_iter()
            .map(|r| {
                let allowed_raw: Option<String> = r.get("allowed_model_ids");
                ApiKeyMeta {
                    id: r.get("id"),
                    user_id: r.get("user_id"),
                    name: r.get("name"),
                    key_prefix: r.get("key_prefix"),
                    enabled: r.get::<i64, _>("enabled") != 0,
                    expires_at: r.get("expires_at"),
                    allowed_models: allowed_raw
                        .and_then(|s| serde_json::from_str::<Vec<String>>(&s).ok()),
                    rpm_limit: r.get("rpm_limit"),
                    spend_limit_nano: r.get("spend_limit_nano"),
                    spent_nano: r.get("spent_nano"),
                    last_used_at: r.get("last_used_at"),
                    created_at: r.get("created_at"),
                    revoked_at: r.get("revoked_at"),
                }
            })
            .collect())
    }

    pub async fn revoke_api_key(&self, user_id: i64, key_id: i64) -> Result<(), StoreError> {
        let now = unix_now();
        let _guard = self.write_lock.lock().await;
        let res = sqlx::query(
            "UPDATE api_keys SET enabled = 0, revoked_at = COALESCE(revoked_at, ?)
             WHERE id = ? AND user_id = ?",
        )
        .bind(now)
        .bind(key_id)
        .bind(user_id)
        .execute(&self.pool)
        .await?;
        if res.rows_affected() == 0 {
            return Err(StoreError::NotFound("API key not found".into()));
        }
        Ok(())
    }

    pub async fn authenticate_api_key(
        &self,
        raw_secret: &str,
    ) -> Result<AuthenticatedApiKey, StoreError> {
        let hash = sha256_hex(raw_secret.trim());
        let now = unix_now();
        let row = sqlx::query(
            "SELECT k.id, k.user_id, k.enabled, k.revoked_at, k.expires_at,
                    k.allowed_model_ids, k.rpm_limit, k.tpm_limit, k.max_concurrent,
                    k.spend_limit_nano, k.spent_nano, u.status AS user_status,
                    u.role AS user_role
             FROM api_keys k
             JOIN users u ON u.id = k.user_id
             WHERE k.key_hash = ?",
        )
        .bind(&hash)
        .fetch_optional(&self.pool)
        .await?
        .ok_or_else(|| StoreError::Unauthorized("invalid API key".into()))?;

        let enabled: i64 = row.get("enabled");
        let revoked_at: Option<i64> = row.get("revoked_at");
        let expires_at: Option<i64> = row.get("expires_at");
        let user_status: String = row.get("user_status");
        let user_role: String = row.get("user_role");

        if revoked_at.is_some() {
            return Err(StoreError::Unauthorized("API key has been revoked".into()));
        }
        if enabled == 0 {
            return Err(StoreError::Forbidden(
                "API key is paused or disabled".into(),
            ));
        }
        if user_status != "active" {
            return Err(StoreError::Forbidden("account is disabled".into()));
        }
        if let Some(exp) = expires_at
            && exp <= now
        {
            return Err(StoreError::Unauthorized("API key has expired".into()));
        }

        let allowed_raw: Option<String> = row.get("allowed_model_ids");
        Ok(AuthenticatedApiKey {
            key_id: row.get("id"),
            user_id: row.get("user_id"),
            is_staff: matches!(user_role.as_str(), "maintainer" | "admin"),
            allowed_models: allowed_raw.and_then(|s| serde_json::from_str(&s).ok()),
            rpm_limit: row.get("rpm_limit"),
            tpm_limit: row.get("tpm_limit"),
            max_concurrent: row.get("max_concurrent"),
            spend_limit_nano: row.get("spend_limit_nano"),
            spent_nano: row.get("spent_nano"),
        })
    }

    // ── Providers & Provider Models ─────────────────────────────────────────

    #[allow(clippy::too_many_arguments)]
    pub async fn create_provider(
        &self,
        actor_staff_id: i64,
        name: &str,
        slug: &str,
        base_url: &str,
        api_key: &str,
        timeout_ms: i64,
        stream_usage: bool,
        enabled: bool,
    ) -> Result<ProviderRecord, StoreError> {
        let slug = slug.trim().to_lowercase();
        let base_url = base_url.trim().trim_end_matches('/').to_string();
        if slug.is_empty() || name.trim().is_empty() {
            return Err(StoreError::Validation(
                "provider name and slug are required".into(),
            ));
        }
        if !base_url.starts_with("http://") && !base_url.starts_with("https://") {
            return Err(StoreError::Validation(
                "provider base_url must start with http:// or https://".into(),
            ));
        }
        let enc = self.enc_key.encrypt(api_key.trim())?;
        let now = unix_now();

        let _guard = self.write_lock.lock().await;
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;
        let res = sqlx::query(
            "INSERT INTO providers (name, slug, base_url, api_key_enc, kind, enabled, timeout_ms, stream_usage, created_at, updated_at)
             VALUES (?, ?, ?, ?, 'openai', ?, ?, ?, ?, ?)",
        )
        .bind(name.trim())
        .bind(&slug)
        .bind(&base_url)
        .bind(&enc)
        .bind(i64::from(enabled))
        .bind(timeout_ms.max(1_000))
        .bind(i64::from(stream_usage))
        .bind(now)
        .bind(now)
        .execute(&mut *tx)
        .await?;
        let provider_id = res.last_insert_rowid();

        Self::bump_catalog_version_tx(&mut tx, now).await?;
        Self::insert_audit_tx(
            &mut tx,
            actor_staff_id,
            "provider.create",
            Some("provider"),
            Some(&provider_id.to_string()),
            &json!({ "slug": slug, "base_url": base_url }).to_string(),
            None,
            now,
        )
        .await?;
        tx.commit().await?;

        Ok(ProviderRecord {
            id: provider_id,
            name: name.trim().to_string(),
            slug,
            base_url,
            kind: "openai".into(),
            enabled,
            timeout_ms: timeout_ms.max(1_000),
            stream_usage,
            extra_headers: None,
            created_at: now,
            updated_at: now,
        })
    }

    pub async fn list_providers(&self) -> Result<Vec<ProviderRecord>, StoreError> {
        let rows = sqlx::query(
            "SELECT id, name, slug, base_url, kind, enabled, timeout_ms, stream_usage, extra_headers, created_at, updated_at
             FROM providers ORDER BY id ASC",
        )
        .fetch_all(&self.pool)
        .await?;

        Ok(rows
            .into_iter()
            .map(|r| {
                let hdrs: Option<String> = r.get("extra_headers");
                ProviderRecord {
                    id: r.get("id"),
                    name: r.get("name"),
                    slug: r.get("slug"),
                    base_url: r.get("base_url"),
                    kind: r.get("kind"),
                    enabled: r.get::<i64, _>("enabled") != 0,
                    timeout_ms: r.get("timeout_ms"),
                    stream_usage: r.get::<i64, _>("stream_usage") != 0,
                    extra_headers: hdrs.and_then(|s| serde_json::from_str(&s).ok()),
                    created_at: r.get("created_at"),
                    updated_at: r.get("updated_at"),
                }
            })
            .collect())
    }

    pub async fn get_provider_with_secret(
        &self,
        provider_id: i64,
    ) -> Result<(ProviderRecord, String), StoreError> {
        let r = sqlx::query(
            "SELECT id, name, slug, base_url, api_key_enc, kind, enabled, timeout_ms, stream_usage, extra_headers, created_at, updated_at
             FROM providers WHERE id = ?",
        )
        .bind(provider_id)
        .fetch_optional(&self.pool)
        .await?
        .ok_or_else(|| StoreError::NotFound(format!("provider {provider_id} not found")))?;

        let blob: Vec<u8> = r.get("api_key_enc");
        let secret = self.enc_key.decrypt(&blob)?;
        let hdrs: Option<String> = r.get("extra_headers");
        let rec = ProviderRecord {
            id: r.get("id"),
            name: r.get("name"),
            slug: r.get("slug"),
            base_url: r.get("base_url"),
            kind: r.get("kind"),
            enabled: r.get::<i64, _>("enabled") != 0,
            timeout_ms: r.get("timeout_ms"),
            stream_usage: r.get::<i64, _>("stream_usage") != 0,
            extra_headers: hdrs.and_then(|s| serde_json::from_str(&s).ok()),
            created_at: r.get("created_at"),
            updated_at: r.get("updated_at"),
        };
        Ok((rec, secret))
    }

    #[allow(clippy::too_many_arguments)]
    pub async fn upsert_provider_model_manual(
        &self,
        actor_staff_id: i64,
        provider_id: i64,
        upstream_model_id: &str,
        cost: TokenRates,
        context_length: Option<i64>,
        max_output_tokens: Option<i64>,
        enabled: bool,
    ) -> Result<i64, StoreError> {
        let upstream_model_id = upstream_model_id.trim();
        if upstream_model_id.is_empty() {
            return Err(StoreError::Validation(
                "upstream_model_id is required".into(),
            ));
        }
        let now = unix_now();
        let _guard = self.write_lock.lock().await;
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;

        sqlx::query(
            "INSERT INTO provider_models (
                provider_id, upstream_model_id, enabled, context_length, max_output_tokens,
                cost_input_nano, cost_output_nano, cost_cached_input_nano, cost_cache_write_nano,
                cost_source, cost_effective_from
             ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'manual', ?)
             ON CONFLICT(provider_id, upstream_model_id) DO UPDATE SET
                enabled = excluded.enabled,
                context_length = COALESCE(excluded.context_length, provider_models.context_length),
                max_output_tokens = COALESCE(excluded.max_output_tokens, provider_models.max_output_tokens),
                cost_input_nano = excluded.cost_input_nano,
                cost_output_nano = excluded.cost_output_nano,
                cost_cached_input_nano = excluded.cost_cached_input_nano,
                cost_cache_write_nano = excluded.cost_cache_write_nano,
                cost_source = 'manual',
                cost_effective_from = excluded.cost_effective_from",
        )
        .bind(provider_id)
        .bind(upstream_model_id)
        .bind(i64::from(enabled))
        .bind(context_length)
        .bind(max_output_tokens)
        .bind(cost.input_nano)
        .bind(cost.output_nano)
        .bind(cost.cached_input_nano)
        .bind(cost.cache_write_nano)
        .bind(now)
        .execute(&mut *tx)
        .await?;

        let pm_id: i64 = sqlx::query_scalar(
            "SELECT id FROM provider_models WHERE provider_id = ? AND upstream_model_id = ?",
        )
        .bind(provider_id)
        .bind(upstream_model_id)
        .fetch_one(&mut *tx)
        .await?;

        // Auto-link slug-matching models without targets, then recompute auto-markup prices.
        let _ = Self::auto_link_matching_targets_tx(&mut tx, now, None).await?;
        let _ = Self::recompute_auto_markup_prices_tx(&mut tx, Some(actor_staff_id), now).await?;
        Self::bump_catalog_version_tx(&mut tx, now).await?;
        tx.commit().await?;
        Ok(pm_id)
    }

    pub async fn list_provider_models(&self) -> Result<Vec<ProviderModelRecord>, StoreError> {
        let rows = sqlx::query(
            "SELECT pm.id, pm.provider_id, p.slug AS provider_slug, p.name AS provider_name,
                    pm.upstream_model_id, pm.enabled, pm.context_length, pm.max_output_tokens,
                    pm.cost_input_nano, pm.cost_output_nano, pm.cost_cached_input_nano, pm.cost_cache_write_nano,
                    pm.cost_source, pm.cost_synced_at, pm.cost_effective_from
             FROM provider_models pm
             JOIN providers p ON p.id = pm.provider_id
             ORDER BY p.slug ASC, pm.upstream_model_id ASC",
        )
        .fetch_all(&self.pool)
        .await?;

        Ok(rows
            .into_iter()
            .map(|r| ProviderModelRecord {
                id: r.get("id"),
                provider_id: r.get("provider_id"),
                provider_slug: r.get("provider_slug"),
                provider_name: r.get("provider_name"),
                upstream_model_id: r.get("upstream_model_id"),
                enabled: r.get::<i64, _>("enabled") != 0,
                context_length: r.get("context_length"),
                max_output_tokens: r.get("max_output_tokens"),
                cost: TokenRates {
                    input_nano: r.get("cost_input_nano"),
                    output_nano: r.get("cost_output_nano"),
                    cached_input_nano: r.get("cost_cached_input_nano"),
                    cache_write_nano: r.get("cost_cache_write_nano"),
                },
                cost_source: r.get("cost_source"),
                cost_synced_at: r.get("cost_synced_at"),
                cost_effective_from: r.get("cost_effective_from"),
            })
            .collect())
    }

    // ── Public Catalog, Targets, Manual Prices & Auto-Markup (§6.8) ─────────

    #[allow(clippy::too_many_arguments)]
    pub async fn create_public_model(
        &self,
        actor_staff_id: i64,
        slug: &str,
        display_name: &str,
        description: Option<&str>,
        context_length: Option<i64>,
        max_output_tokens: Option<i64>,
        capabilities: Option<&ModelCapabilities>,
        initial_sell_rates: Option<TokenRates>,
        auto_markup_enabled: bool,
        markup_bps: Option<i64>,
        fixed_markup: ModelFixedMarkupOverrides,
        auto_price_basis: AutoPriceBasis,
        enabled: bool,
        sort_order: i64,
    ) -> Result<i64, StoreError> {
        let slug = slug.trim();
        if slug.is_empty() || display_name.trim().is_empty() {
            return Err(StoreError::Validation(
                "model slug and display_name are required".into(),
            ));
        }
        if let Some(bps) = markup_bps
            && bps < 0
        {
            return Err(StoreError::Validation(
                "markup_bps cannot be negative".into(),
            ));
        }
        fixed_markup.validate().map_err(StoreError::Validation)?;
        let caps_json = serde_json::to_string(&capabilities.cloned().unwrap_or_default())
            .unwrap_or_else(|_| "{}".into());
        let now = unix_now();

        let _guard = self.write_lock.lock().await;
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;

        let res = sqlx::query(
            "INSERT INTO models (
                slug, display_name, description, context_length, max_output_tokens,
                capabilities, auto_markup_enabled, markup_bps,
                fixed_markup_input_nano, fixed_markup_output_nano,
                fixed_markup_cached_input_nano, fixed_markup_cache_write_nano,
                auto_price_basis, enabled, sort_order, created_at, updated_at
             ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        )
        .bind(slug)
        .bind(display_name.trim())
        .bind(description)
        .bind(context_length)
        .bind(max_output_tokens)
        .bind(&caps_json)
        .bind(i64::from(auto_markup_enabled))
        .bind(markup_bps)
        .bind(fixed_markup.input_nano)
        .bind(fixed_markup.output_nano)
        .bind(fixed_markup.cached_input_nano)
        .bind(fixed_markup.cache_write_nano)
        .bind(auto_price_basis.as_str())
        .bind(i64::from(enabled))
        .bind(sort_order)
        .bind(now)
        .bind(now)
        .execute(&mut *tx)
        .await?;
        let model_id = res.last_insert_rowid();

        if let Some(sell) = initial_sell_rates {
            sqlx::query(
                "INSERT INTO model_prices (
                    model_id, input_nano, output_nano, cached_input_nano, cache_write_nano,
                    source, markup_bps, effective_from, created_by, created_at
                 ) VALUES (?, ?, ?, ?, ?, 'manual', NULL, ?, ?, ?)",
            )
            .bind(model_id)
            .bind(sell.input_nano)
            .bind(sell.output_nano)
            .bind(sell.cached_input_nano)
            .bind(sell.cache_write_nano)
            .bind(now)
            .bind(actor_staff_id)
            .bind(now)
            .execute(&mut *tx)
            .await?;
        }

        Self::auto_link_matching_targets_tx(&mut tx, now, Some(model_id)).await?;
        if auto_markup_enabled && initial_sell_rates.is_none() {
            let _ =
                Self::recompute_auto_markup_prices_tx(&mut tx, Some(actor_staff_id), now).await?;
        }
        Self::bump_catalog_version_tx(&mut tx, now).await?;
        Self::insert_audit_tx(
            &mut tx,
            actor_staff_id,
            "model.create",
            Some("model"),
            Some(&model_id.to_string()),
            &json!({
                "slug": slug,
                "auto_markup_enabled": auto_markup_enabled,
                "markup_bps": markup_bps,
                "fixed_markup": fixed_markup,
                "auto_price_basis": auto_price_basis.as_str(),
            })
            .to_string(),
            None,
            now,
        )
        .await?;
        tx.commit().await?;
        Ok(model_id)
    }

    /// Configures automatic percentage + fixed-point (`in`/`out`/`cached`) markup pricing on a
    /// public model and immediately recalculates its selling price if enabled.
    pub async fn configure_model_auto_markup(
        &self,
        actor_staff_id: i64,
        model_id: i64,
        auto_markup_enabled: bool,
        markup_bps: Option<i64>,
        fixed_markup: ModelFixedMarkupOverrides,
        basis: AutoPriceBasis,
    ) -> Result<RepriceReport, StoreError> {
        if let Some(bps) = markup_bps
            && bps < 0
        {
            return Err(StoreError::Validation(
                "markup_bps cannot be negative".into(),
            ));
        }
        fixed_markup.validate().map_err(StoreError::Validation)?;
        let now = unix_now();
        let _guard = self.write_lock.lock().await;
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;

        let updated = sqlx::query(
            "UPDATE models
             SET auto_markup_enabled = ?,
                 markup_bps = ?,
                 fixed_markup_input_nano = ?,
                 fixed_markup_output_nano = ?,
                 fixed_markup_cached_input_nano = ?,
                 fixed_markup_cache_write_nano = ?,
                 auto_price_basis = ?,
                 updated_at = ?
             WHERE id = ?",
        )
        .bind(i64::from(auto_markup_enabled))
        .bind(markup_bps)
        .bind(fixed_markup.input_nano)
        .bind(fixed_markup.output_nano)
        .bind(fixed_markup.cached_input_nano)
        .bind(fixed_markup.cache_write_nano)
        .bind(basis.as_str())
        .bind(now)
        .bind(model_id)
        .execute(&mut *tx)
        .await?;
        if updated.rows_affected() == 0 {
            return Err(StoreError::NotFound(format!("model {model_id} not found")));
        }

        let report = if auto_markup_enabled {
            Self::recompute_auto_markup_prices_tx(&mut tx, Some(actor_staff_id), now).await?
        } else {
            RepriceReport::default()
        };
        Self::bump_catalog_version_tx(&mut tx, now).await?;
        Self::insert_audit_tx(
            &mut tx,
            actor_staff_id,
            "model.auto_markup_config",
            Some("model"),
            Some(&model_id.to_string()),
            &json!({
                "auto_markup_enabled": auto_markup_enabled,
                "markup_bps": markup_bps,
                "fixed_markup": fixed_markup,
                "auto_price_basis": basis.as_str(),
                "models_repriced": report.models_repriced,
            })
            .to_string(),
            None,
            now,
        )
        .await?;
        tx.commit().await?;
        Ok(report)
    }

    pub async fn set_model_manual_price(
        &self,
        actor_staff_id: i64,
        model_id: i64,
        sell: TokenRates,
        disable_auto_markup: bool,
    ) -> Result<(), StoreError> {
        let now = unix_now();
        let _guard = self.write_lock.lock().await;
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;

        if disable_auto_markup {
            sqlx::query("UPDATE models SET auto_markup_enabled = 0, updated_at = ? WHERE id = ?")
                .bind(now)
                .bind(model_id)
                .execute(&mut *tx)
                .await?;
        }

        sqlx::query(
            "INSERT INTO model_prices (
                model_id, input_nano, output_nano, cached_input_nano, cache_write_nano,
                source, markup_bps, effective_from, created_by, created_at
             ) VALUES (?, ?, ?, ?, ?, 'manual', NULL, ?, ?, ?)",
        )
        .bind(model_id)
        .bind(sell.input_nano)
        .bind(sell.output_nano)
        .bind(sell.cached_input_nano)
        .bind(sell.cache_write_nano)
        .bind(now)
        .bind(actor_staff_id)
        .bind(now)
        .execute(&mut *tx)
        .await?;

        Self::bump_catalog_version_tx(&mut tx, now).await?;
        Self::insert_audit_tx(
            &mut tx,
            actor_staff_id,
            "model.set_price",
            Some("model"),
            Some(&model_id.to_string()),
            &serde_json::to_string(&sell).unwrap_or_default(),
            None,
            now,
        )
        .await?;
        tx.commit().await?;
        Ok(())
    }

    pub async fn upsert_model_target(
        &self,
        actor_staff_id: i64,
        model_id: i64,
        provider_model_id: i64,
        weight: u32,
        priority: i32,
        enabled: bool,
    ) -> Result<(), StoreError> {
        if weight > 100 {
            return Err(StoreError::Validation(
                "target weight must be between 0 and 100".into(),
            ));
        }
        let now = unix_now();
        let _guard = self.write_lock.lock().await;
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;

        sqlx::query(
            "INSERT INTO model_targets (model_id, provider_model_id, weight, priority, enabled, created_at)
             VALUES (?, ?, ?, ?, ?, ?)
             ON CONFLICT(model_id, provider_model_id) DO UPDATE SET
                weight = excluded.weight,
                priority = excluded.priority,
                enabled = excluded.enabled",
        )
        .bind(model_id)
        .bind(provider_model_id)
        .bind(i64::from(weight))
        .bind(priority)
        .bind(i64::from(enabled))
        .bind(now)
        .execute(&mut *tx)
        .await?;

        // If this model uses auto-markup, recompute its price right away from its updated targets!
        let _ = Self::recompute_auto_markup_prices_tx(&mut tx, Some(actor_staff_id), now).await?;
        Self::bump_catalog_version_tx(&mut tx, now).await?;
        tx.commit().await?;
        Ok(())
    }

    pub async fn list_model_targets(
        &self,
        model_id: i64,
    ) -> Result<Vec<ModelTargetView>, StoreError> {
        let rows = sqlx::query(
            "SELECT mt.id, mt.model_id, mt.provider_model_id, pm.provider_id, p.name AS provider_name,
                    pm.upstream_model_id, mt.weight, mt.priority, mt.enabled,
                    pm.cost_input_nano, pm.cost_output_nano, pm.cost_cached_input_nano, pm.cost_cache_write_nano
             FROM model_targets mt
             JOIN provider_models pm ON pm.id = mt.provider_model_id
             JOIN providers p ON p.id = pm.provider_id
             WHERE mt.model_id = ?
             ORDER BY mt.priority DESC, mt.weight DESC, mt.id ASC",
        )
        .bind(model_id)
        .fetch_all(&self.pool)
        .await?;

        Ok(rows
            .into_iter()
            .map(|r| ModelTargetView {
                id: r.get("id"),
                model_id: r.get("model_id"),
                provider_model_id: r.get("provider_model_id"),
                provider_id: r.get("provider_id"),
                provider_name: r.get("provider_name"),
                upstream_model_id: r.get("upstream_model_id"),
                weight: r.get::<i64, _>("weight").max(0) as u32,
                priority: r.get::<i64, _>("priority") as i32,
                enabled: r.get::<i64, _>("enabled") != 0,
                cost: TokenRates {
                    input_nano: r.get("cost_input_nano"),
                    output_nano: r.get("cost_output_nano"),
                    cached_input_nano: r.get("cost_cached_input_nano"),
                    cache_write_nano: r.get("cost_cache_write_nano"),
                },
            })
            .collect())
    }

    pub async fn list_public_models_admin(&self) -> Result<Vec<PublicModelAdminView>, StoreError> {
        let now = unix_now();
        let rows = sqlx::query(
            "SELECT id, slug, display_name, description, context_length, max_output_tokens,
                    capabilities, auto_markup_enabled, markup_bps,
                    fixed_markup_input_nano, fixed_markup_output_nano,
                    fixed_markup_cached_input_nano, fixed_markup_cache_write_nano,
                    auto_price_basis, enabled, sort_order, created_at
             FROM models ORDER BY sort_order ASC, id ASC",
        )
        .fetch_all(&self.pool)
        .await?;

        let mut out = Vec::with_capacity(rows.len());
        for r in rows {
            let model_id: i64 = r.get("id");
            let price_row = sqlx::query(
                "SELECT input_nano, output_nano, cached_input_nano, cache_write_nano,
                        source, markup_bps,
                        fixed_input_nano, fixed_output_nano, fixed_cached_input_nano, fixed_cache_write_nano
                 FROM model_prices
                 WHERE model_id = ? AND effective_from <= ?
                 ORDER BY effective_from DESC, id DESC LIMIT 1",
            )
            .bind(model_id)
            .bind(now)
            .fetch_optional(&self.pool)
            .await?;

            let (sell, price_source, applied_markup_bps, applied_fixed_nano) = match price_row {
                Some(pr) => {
                    let f_in: Option<i64> = pr.get("fixed_input_nano");
                    let f_out: Option<i64> = pr.get("fixed_output_nano");
                    let f_cache: Option<i64> = pr.get("fixed_cached_input_nano");
                    let f_write: Option<i64> = pr.get("fixed_cache_write_nano");
                    let applied_fixed = if f_in.is_some()
                        || f_out.is_some()
                        || f_cache.is_some()
                        || f_write.is_some()
                    {
                        Some(TokenRates {
                            input_nano: f_in.unwrap_or(0),
                            output_nano: f_out.unwrap_or(0),
                            cached_input_nano: f_cache.unwrap_or(0),
                            cache_write_nano: f_write.unwrap_or(0),
                        })
                    } else {
                        None
                    };
                    (
                        TokenRates {
                            input_nano: pr.get("input_nano"),
                            output_nano: pr.get("output_nano"),
                            cached_input_nano: pr.get("cached_input_nano"),
                            cache_write_nano: pr.get("cache_write_nano"),
                        },
                        pr.get::<String, _>("source"),
                        pr.get::<Option<i64>, _>("markup_bps"),
                        applied_fixed,
                    )
                }
                None => (TokenRates::ZERO, "none".to_string(), None, None),
            };

            let targets = self.list_model_targets(model_id).await?;
            let has_margin_warning = targets
                .iter()
                .filter(|t| t.enabled && t.weight > 0)
                .any(|t| sell.has_negative_margin_against(&t.cost));

            let basis_str: String = r.get("auto_price_basis");
            out.push(PublicModelAdminView {
                id: model_id,
                slug: r.get("slug"),
                display_name: r.get("display_name"),
                description: r.get("description"),
                context_length: r.get("context_length"),
                max_output_tokens: r.get("max_output_tokens"),
                capabilities_json: r.get("capabilities"),
                auto_markup_enabled: r.get::<i64, _>("auto_markup_enabled") != 0,
                markup_bps: r.get("markup_bps"),
                fixed_markup: ModelFixedMarkupOverrides {
                    input_nano: r.get("fixed_markup_input_nano"),
                    output_nano: r.get("fixed_markup_output_nano"),
                    cached_input_nano: r.get("fixed_markup_cached_input_nano"),
                    cache_write_nano: r.get("fixed_markup_cache_write_nano"),
                },
                auto_price_basis: AutoPriceBasis::parse(&basis_str).unwrap_or_default(),
                enabled: r.get::<i64, _>("enabled") != 0,
                sort_order: r.get("sort_order"),
                current_sell: sell,
                price_source,
                applied_markup_bps,
                applied_fixed_nano,
                has_margin_warning,
                created_at: r.get("created_at"),
            });
        }
        Ok(out)
    }

    /// Synchronizes a provider's `/models` payload into `provider_models` and automatically
    /// recalculates selling prices for all `auto_markup_enabled = 1` public models (§6.8).
    pub async fn sync_provider_models_and_reprice(
        &self,
        provider_id: i64,
        upstream_models: &[UpstreamModelInfo],
        force_overwrite_manual: bool,
        actor_staff_id: Option<i64>,
    ) -> Result<PriceSyncReport, StoreError> {
        let now = unix_now();
        let _guard = self.write_lock.lock().await;
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;

        let prov_row = sqlx::query("SELECT slug FROM providers WHERE id = ?")
            .bind(provider_id)
            .fetch_optional(&mut *tx)
            .await?
            .ok_or_else(|| StoreError::NotFound(format!("provider {provider_id} not found")))?;
        let provider_slug: String = prov_row.get("slug");

        let mut created_or_updated = 0usize;
        let mut costs_synced = 0usize;
        let mut manual_preserved = 0usize;
        let mut any_provider_cost_changed = false;

        for um in upstream_models {
            let existing = sqlx::query(
                "SELECT id, cost_source, cost_input_nano, cost_output_nano,
                        cost_cached_input_nano, cost_cache_write_nano
                 FROM provider_models WHERE provider_id = ? AND upstream_model_id = ?",
            )
            .bind(provider_id)
            .bind(&um.upstream_model_id)
            .fetch_optional(&mut *tx)
            .await?;

            match existing {
                None => {
                    let (rates, source, synced_at) = match um.reported_cost {
                        Some(r) => {
                            costs_synced += 1;
                            any_provider_cost_changed = true;
                            (r, "synced", Some(now))
                        }
                        None => (TokenRates::ZERO, "synced", None),
                    };
                    sqlx::query(
                        "INSERT INTO provider_models (
                            provider_id, upstream_model_id, enabled, context_length, max_output_tokens,
                            cost_input_nano, cost_output_nano, cost_cached_input_nano, cost_cache_write_nano,
                            cost_source, cost_synced_at, cost_effective_from
                         ) VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    )
                    .bind(provider_id)
                    .bind(&um.upstream_model_id)
                    .bind(um.context_length)
                    .bind(um.max_output_tokens)
                    .bind(rates.input_nano)
                    .bind(rates.output_nano)
                    .bind(rates.cached_input_nano)
                    .bind(rates.cache_write_nano)
                    .bind(source)
                    .bind(synced_at)
                    .bind(now)
                    .execute(&mut *tx)
                    .await?;
                    created_or_updated += 1;
                }
                Some(row) => {
                    let pm_id: i64 = row.get("id");
                    let cost_source: String = row.get("cost_source");
                    let old_rates = TokenRates {
                        input_nano: row.get("cost_input_nano"),
                        output_nano: row.get("cost_output_nano"),
                        cached_input_nano: row.get("cost_cached_input_nano"),
                        cache_write_nano: row.get("cost_cache_write_nano"),
                    };

                    if let Some(new_rates) = um.reported_cost {
                        if cost_source == "manual" && !force_overwrite_manual {
                            manual_preserved += 1;
                            sqlx::query(
                                "UPDATE provider_models
                                 SET context_length = COALESCE(?, context_length),
                                     max_output_tokens = COALESCE(?, max_output_tokens)
                                 WHERE id = ?",
                            )
                            .bind(um.context_length)
                            .bind(um.max_output_tokens)
                            .bind(pm_id)
                            .execute(&mut *tx)
                            .await?;
                        } else {
                            if new_rates != old_rates {
                                any_provider_cost_changed = true;
                            }
                            sqlx::query(
                                "UPDATE provider_models
                                 SET context_length = COALESCE(?, context_length),
                                     max_output_tokens = COALESCE(?, max_output_tokens),
                                     cost_input_nano = ?,
                                     cost_output_nano = ?,
                                     cost_cached_input_nano = ?,
                                     cost_cache_write_nano = ?,
                                     cost_source = 'synced',
                                     cost_synced_at = ?,
                                     cost_effective_from = CASE WHEN (? != cost_input_nano OR ? != cost_output_nano OR ? != cost_cached_input_nano OR ? != cost_cache_write_nano) THEN ? ELSE cost_effective_from END
                                 WHERE id = ?",
                            )
                            .bind(um.context_length)
                            .bind(um.max_output_tokens)
                            .bind(new_rates.input_nano)
                            .bind(new_rates.output_nano)
                            .bind(new_rates.cached_input_nano)
                            .bind(new_rates.cache_write_nano)
                            .bind(now)
                            .bind(new_rates.input_nano)
                            .bind(new_rates.output_nano)
                            .bind(new_rates.cached_input_nano)
                            .bind(new_rates.cache_write_nano)
                            .bind(now)
                            .bind(pm_id)
                            .execute(&mut *tx)
                            .await?;
                            costs_synced += 1;
                            created_or_updated += 1;
                        }
                    } else {
                        sqlx::query(
                            "UPDATE provider_models
                             SET context_length = COALESCE(?, context_length),
                                 max_output_tokens = COALESCE(?, max_output_tokens)
                             WHERE id = ?",
                        )
                        .bind(um.context_length)
                        .bind(um.max_output_tokens)
                        .bind(pm_id)
                        .execute(&mut *tx)
                        .await?;
                    }
                }
            }
        }

        let _ = Self::auto_link_matching_targets_tx(&mut tx, now, None).await?;
        let reprice = Self::recompute_auto_markup_prices_tx(&mut tx, actor_staff_id, now).await?;
        if any_provider_cost_changed || reprice.models_repriced > 0 {
            Self::bump_catalog_version_tx(&mut tx, now).await?;
        }
        if let Some(actor_id) = actor_staff_id {
            Self::insert_audit_tx(
                &mut tx,
                actor_id,
                "provider.price_sync",
                Some("provider"),
                Some(&provider_id.to_string()),
                &json!({
                    "provider_slug": provider_slug,
                    "upstream_models_seen": upstream_models.len(),
                    "costs_synced": costs_synced,
                    "manual_costs_preserved": manual_preserved,
                    "models_repriced": reprice.models_repriced,
                })
                .to_string(),
                None,
                now,
            )
            .await?;
        }

        tx.commit().await?;

        Ok(PriceSyncReport {
            provider_id,
            provider_slug,
            upstream_models_seen: upstream_models.len(),
            provider_models_created_or_updated: created_or_updated,
            costs_synced,
            manual_costs_preserved: manual_preserved,
            reprice,
        })
    }

    /// Auto-links public models that have no targets yet to enabled upstream models whose
    /// `upstream_model_id` equals the public model slug (case-insensitive), weight 100.
    async fn auto_link_matching_targets_tx(
        tx: &mut Transaction<'_, Sqlite>,
        now: i64,
        only_model_id: Option<i64>,
    ) -> Result<u64, StoreError> {
        let models = if let Some(id) = only_model_id {
            sqlx::query("SELECT id, slug FROM models WHERE id = ?")
                .bind(id)
                .fetch_all(&mut **tx)
                .await?
        } else {
            sqlx::query(
                "SELECT m.id, m.slug FROM models m WHERE m.enabled = 1
                 AND NOT EXISTS (SELECT 1 FROM model_targets mt WHERE mt.model_id = m.id)",
            )
            .fetch_all(&mut **tx)
            .await?
        };
        let mut linked = 0u64;
        for m in models {
            let model_id: i64 = m.get("id");
            let slug: String = m.get("slug");
            let pms = sqlx::query(
                "SELECT pm.id FROM provider_models pm JOIN providers p ON p.id = pm.provider_id
                 WHERE pm.enabled = 1 AND p.enabled = 1 AND lower(pm.upstream_model_id) = lower(?)",
            )
            .bind(&slug)
            .fetch_all(&mut **tx)
            .await?;
            for pm in pms {
                let pm_id: i64 = pm.get("id");
                let res = sqlx::query(
                    "INSERT OR IGNORE INTO model_targets
                        (model_id, provider_model_id, weight, priority, enabled, created_at)
                     VALUES (?, ?, 100, 0, 1, ?)",
                )
                .bind(model_id)
                .bind(pm_id)
                .bind(now)
                .execute(&mut **tx)
                .await?;
                linked += res.rows_affected();
            }
        }
        Ok(linked)
    }

    /// Standalone entry point to recompute selling prices for all `auto_markup_enabled = 1` models.
    pub async fn recompute_auto_markup_prices(
        &self,
        actor_staff_id: Option<i64>,
    ) -> Result<RepriceReport, StoreError> {
        let now = unix_now();
        let _guard = self.write_lock.lock().await;
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;
        let report = Self::recompute_auto_markup_prices_tx(&mut tx, actor_staff_id, now).await?;
        if report.models_repriced > 0 {
            Self::bump_catalog_version_tx(&mut tx, now).await?;
        }
        tx.commit().await?;
        Ok(report)
    }

    async fn recompute_auto_markup_prices_tx(
        tx: &mut Transaction<'_, Sqlite>,
        actor_staff_id: Option<i64>,
        now: i64,
    ) -> Result<RepriceReport, StoreError> {
        let settings_rows = sqlx::query(
            "SELECT key, value FROM settings WHERE key IN (
                'default_markup_bps',
                'default_fixed_input_nano',
                'default_fixed_output_nano',
                'default_fixed_cached_input_nano',
                'default_fixed_cache_write_nano',
                'percentage_markup_enabled',
                'fixed_markup_enabled'
             )",
        )
        .fetch_all(&mut **tx)
        .await?;

        let mut smap = HashMap::new();
        for sr in settings_rows {
            smap.insert(sr.get::<String, _>("key"), sr.get::<String, _>("value"));
        }
        let get_s_i64 = |k: &str, def: i64| -> i64 {
            smap.get(k)
                .and_then(|v| v.trim().parse::<i64>().ok())
                .unwrap_or(def)
                .max(0)
        };

        let get_s_bool = |k: &str, def: bool| -> bool {
            smap.get(k)
                .map(|v| {
                    matches!(
                        v.trim().to_ascii_lowercase().as_str(),
                        "true" | "1" | "yes" | "on"
                    )
                })
                .unwrap_or(def)
        };
        let global_pct_enabled = get_s_bool("percentage_markup_enabled", true);
        let global_fixed_enabled = get_s_bool("fixed_markup_enabled", true);

        let default_markup_bps = get_s_i64("default_markup_bps", 5000); // 50.00% default
        let default_fixed = TokenRates {
            input_nano: get_s_i64("default_fixed_input_nano", 0),
            output_nano: get_s_i64("default_fixed_output_nano", 0),
            cached_input_nano: get_s_i64("default_fixed_cached_input_nano", 0),
            cache_write_nano: get_s_i64("default_fixed_cache_write_nano", 0),
        };

        let models = sqlx::query(
            "SELECT m.id, m.slug, m.markup_bps,
                    m.fixed_markup_input_nano, m.fixed_markup_output_nano,
                    m.fixed_markup_cached_input_nano, m.fixed_markup_cache_write_nano,
                    m.auto_price_basis,
                    COALESCE(t.percentage_enabled, 1) AS percentage_enabled,
                    COALESCE(t.fixed_enabled, 1) AS fixed_enabled
             FROM models m
             LEFT JOIN model_markup_toggles t ON t.model_id = m.id
             WHERE m.auto_markup_enabled = 1 ORDER BY m.id ASC",
        )
        .fetch_all(&mut **tx)
        .await?;

        let mut report = RepriceReport {
            models_checked: models.len(),
            ..Default::default()
        };

        for m in models {
            let model_id: i64 = m.get("id");
            let slug: String = m.get("slug");
            let override_bps: Option<i64> = m.get("markup_bps");
            let model_pct_enabled: i64 = m.get("percentage_enabled");
            let model_fixed_enabled: i64 = m.get("fixed_enabled");
            let effective_bps = if global_pct_enabled && model_pct_enabled != 0 {
                override_bps.unwrap_or(default_markup_bps).max(0)
            } else {
                0
            };
            let overrides = ModelFixedMarkupOverrides {
                input_nano: m.get("fixed_markup_input_nano"),
                output_nano: m.get("fixed_markup_output_nano"),
                cached_input_nano: m.get("fixed_markup_cached_input_nano"),
                cache_write_nano: m.get("fixed_markup_cache_write_nano"),
            };
            let effective_fixed = if global_fixed_enabled && model_fixed_enabled != 0 {
                overrides.resolve_with_defaults(&default_fixed)
            } else {
                TokenRates::ZERO
            };
            let policy = AutoMarkupPolicy {
                markup_bps: effective_bps,
                fixed_nano: effective_fixed,
            };
            let basis = AutoPriceBasis::parse(&m.get::<String, _>("auto_price_basis"))
                .unwrap_or(AutoPriceBasis::Max);

            let target_rows = sqlx::query(
                "SELECT mt.weight, pm.cost_input_nano, pm.cost_output_nano,
                        pm.cost_cached_input_nano, pm.cost_cache_write_nano
                 FROM model_targets mt
                 JOIN provider_models pm ON pm.id = mt.provider_model_id
                 JOIN providers p ON p.id = pm.provider_id
                 WHERE mt.model_id = ? AND mt.enabled = 1 AND mt.weight > 0
                   AND pm.enabled = 1 AND p.enabled = 1",
            )
            .bind(model_id)
            .fetch_all(&mut **tx)
            .await?;

            let targets: Vec<TargetCostInput> = target_rows
                .into_iter()
                .map(|tr| TargetCostInput {
                    weight: tr.get::<i64, _>("weight").max(0) as u32,
                    cost: TokenRates {
                        input_nano: tr.get("cost_input_nano"),
                        output_nano: tr.get("cost_output_nano"),
                        cached_input_nano: tr.get("cost_cached_input_nano"),
                        cache_write_nano: tr.get("cost_cache_write_nano"),
                    },
                })
                .collect();

            let current_price_row = sqlx::query(
                "SELECT input_nano, output_nano, cached_input_nano, cache_write_nano
                 FROM model_prices
                 WHERE model_id = ? AND effective_from <= ?
                 ORDER BY effective_from DESC, id DESC LIMIT 1",
            )
            .bind(model_id)
            .bind(now)
            .fetch_optional(&mut **tx)
            .await?;

            let existing_sell = current_price_row.map(|pr| TokenRates {
                input_nano: pr.get("input_nano"),
                output_nano: pr.get("output_nano"),
                cached_input_nano: pr.get("cached_input_nano"),
                cache_write_nano: pr.get("cache_write_nano"),
            });

            let decision =
                compute_auto_markup_rates(&targets, basis, &policy, existing_sell, false)
                    .map_err(|e| StoreError::Validation(e.to_string()))?;

            match decision {
                AutoMarkupDecision::Updated(new_sell) => {
                    sqlx::query(
                        "INSERT INTO model_prices (
                            model_id, input_nano, output_nano, cached_input_nano, cache_write_nano,
                            source, markup_bps,
                            fixed_input_nano, fixed_output_nano, fixed_cached_input_nano, fixed_cache_write_nano,
                            effective_from, created_by, created_at
                         ) VALUES (?, ?, ?, ?, ?, 'auto_markup', ?, ?, ?, ?, ?, ?, ?, ?)",
                    )
                    .bind(model_id)
                    .bind(new_sell.input_nano)
                    .bind(new_sell.output_nano)
                    .bind(new_sell.cached_input_nano)
                    .bind(new_sell.cache_write_nano)
                    .bind(effective_bps)
                    .bind(effective_fixed.input_nano)
                    .bind(effective_fixed.output_nano)
                    .bind(effective_fixed.cached_input_nano)
                    .bind(effective_fixed.cache_write_nano)
                    .bind(now)
                    .bind(actor_staff_id)
                    .bind(now)
                    .execute(&mut **tx)
                    .await?;
                    report.models_repriced += 1;
                }
                AutoMarkupDecision::Unchanged(_) => {
                    report.models_unchanged += 1;
                }
                AutoMarkupDecision::SkippedNoTargets => {
                    report
                        .warnings
                        .push(format!("{slug}: skipped auto-markup (no active targets)"));
                }
                AutoMarkupDecision::SkippedMissingUpstreamCost => {
                    report.warnings.push(format!(
                        "{slug}: skipped auto-markup (missing_upstream_cost: active targets report $0)"
                    ));
                }
            }
        }

        Ok(report)
    }

    // ── Gateway Catalog Snapshot Loader (§2.3 & §3.1) ───────────────────────

    pub async fn get_catalog_version(&self) -> Result<i64, StoreError> {
        Ok(self
            .get_setting("catalog_version")
            .await?
            .and_then(|v| v.parse::<i64>().ok())
            .unwrap_or(1))
    }

    pub async fn load_catalog_snapshot(&self) -> Result<Arc<CatalogSnapshot>, StoreError> {
        let settings_map = self.get_all_settings().await?;
        let parse_bool = |k: &str, def: bool| -> bool {
            settings_map
                .get(k)
                .map(|v| matches!(v.trim(), "true" | "1" | "yes" | "on"))
                .unwrap_or(def)
        };
        let parse_i64 = |k: &str, def: i64| -> i64 {
            settings_map
                .get(k)
                .and_then(|v| v.trim().parse::<i64>().ok())
                .unwrap_or(def)
        };

        let settings = RuntimeSettings {
            catalog_version: parse_i64("catalog_version", 1),
            public_models_endpoint: parse_bool("public_models_endpoint", true),
            shadow_billing_enabled: parse_bool("shadow_billing_enabled", false),
            affinity_enabled: parse_bool("affinity_enabled", true),
            affinity_ttl_sec: parse_i64("affinity_ttl_sec", 3600).max(60),
            auto_price_sync_enabled: parse_bool("auto_price_sync_enabled", false),
            auto_price_sync_interval_sec: parse_i64("auto_price_sync_interval_sec", 3600).max(60)
                as u64,
            auto_price_sync_mode: settings_map
                .get("auto_price_sync_mode")
                .map(|s| s.trim().to_ascii_lowercase())
                .filter(|s| s == "daily" || s == "interval")
                .unwrap_or_else(|| "interval".to_string()),
            auto_price_sync_time: settings_map
                .get("auto_price_sync_time")
                .map(|s| s.trim().to_string())
                .filter(|s| s.len() == 5 && s.as_bytes()[2] == b':')
                .unwrap_or_else(|| "03:00".to_string()),
            default_markup_bps: parse_i64("default_markup_bps", 5000).max(0),
            default_fixed_nano: TokenRates {
                input_nano: parse_i64("default_fixed_input_nano", 0).max(0),
                output_nano: parse_i64("default_fixed_output_nano", 0).max(0),
                cached_input_nano: parse_i64("default_fixed_cached_input_nano", 0).max(0),
                cache_write_nano: parse_i64("default_fixed_cache_write_nano", 0).max(0),
            },
            min_output_floor: parse_i64("min_output_floor", 16).max(1) as u64,
            rate_limits_enabled: parse_bool("rate_limits_enabled", true),
            default_rpm_limit: {
                let v = parse_i64("default_rpm_limit", 0);
                (v > 0).then_some(v)
            },
            default_tpm_limit: {
                let v = parse_i64("default_tpm_limit", 0);
                (v > 0).then_some(v)
            },
            default_max_concurrent: {
                let v = parse_i64("default_max_concurrent", 0);
                (v > 0).then_some(v)
            },
        };

        // Public catalog brand: Admin → Settings → Site name (defaults to lowercase "ostium").
        let site_name = settings_map
            .get("site_name")
            .map(|s| s.trim())
            .filter(|s| !s.is_empty())
            .unwrap_or("Ostium");
        let public_owned_by = if site_name.eq_ignore_ascii_case("ostium") {
            "ostium".to_string()
        } else {
            site_name.chars().take(60).collect::<String>()
        };

        let now = unix_now();
        let model_rows = sqlx::query(
            "SELECT m.id, m.slug, m.display_name, m.description, m.context_length,
                    m.max_output_tokens, m.capabilities, m.deprecation_date, m.created_at,
                    COALESCE(v.visibility, 'public') AS visibility
             FROM models m LEFT JOIN model_visibility v ON v.model_id = m.id
             WHERE m.enabled = 1 ORDER BY m.sort_order ASC, m.id ASC",
        )
        .fetch_all(&self.pool)
        .await?;

        let mut models_by_slug = HashMap::with_capacity(model_rows.len());
        let mut ordered_models = Vec::with_capacity(model_rows.len());
        let mut public_objects = Vec::with_capacity(model_rows.len());

        for mr in model_rows {
            let model_id: i64 = mr.get("id");
            let slug: String = mr.get("slug");
            let display_name: String = mr.get("display_name");
            let description: Option<String> = mr.get("description");
            let context_length: Option<i64> = mr.get("context_length");
            let max_output_tokens_i64: Option<i64> = mr.get("max_output_tokens");
            let caps_raw: String = mr.get("capabilities");
            let dep_ts: Option<i64> = mr.get("deprecation_date");
            let created_at: i64 = mr.get("created_at");
            let visibility: String = mr.get("visibility");
            let visibility = if visibility == "restricted" {
                "restricted".to_string()
            } else {
                "public".to_string()
            };
            let access_rows = sqlx::query("SELECT user_id FROM model_access WHERE model_id = ?")
                .bind(model_id)
                .fetch_all(&self.pool)
                .await?;
            let allowed_user_ids: HashSet<i64> =
                access_rows.into_iter().map(|r| r.get("user_id")).collect();

            let price_row = sqlx::query(
                "SELECT input_nano, output_nano, cached_input_nano, cache_write_nano
                 FROM model_prices
                 WHERE model_id = ? AND effective_from <= ?
                 ORDER BY effective_from DESC, id DESC LIMIT 1",
            )
            .bind(model_id)
            .bind(now)
            .fetch_optional(&self.pool)
            .await?;

            let sell_rates = price_row
                .map(|pr| TokenRates {
                    input_nano: pr.get("input_nano"),
                    output_nano: pr.get("output_nano"),
                    cached_input_nano: pr.get("cached_input_nano"),
                    cache_write_nano: pr.get("cache_write_nano"),
                })
                .unwrap_or(TokenRates::ZERO);

            let target_rows = sqlx::query(
                "SELECT mt.id AS target_id, mt.weight, mt.priority,
                        pm.id AS provider_model_id, pm.upstream_model_id,
                        pm.cost_input_nano, pm.cost_output_nano, pm.cost_cached_input_nano, pm.cost_cache_write_nano,
                        p.id AS provider_id, p.slug AS provider_slug, p.base_url, p.api_key_enc,
                        p.timeout_ms, p.stream_usage, p.extra_headers
                 FROM model_targets mt
                 JOIN provider_models pm ON pm.id = mt.provider_model_id
                 JOIN providers p ON p.id = pm.provider_id
                 WHERE mt.model_id = ? AND mt.enabled = 1 AND mt.weight > 0
                   AND pm.enabled = 1 AND p.enabled = 1
                 ORDER BY mt.priority DESC, mt.id ASC",
            )
            .bind(model_id)
            .fetch_all(&self.pool)
            .await?;

            let mut targets = Vec::with_capacity(target_rows.len());
            for tr in target_rows {
                let blob: Vec<u8> = tr.get("api_key_enc");
                let Ok(api_key) = self.enc_key.decrypt(&blob) else {
                    tracing::error!("failed to decrypt API key for provider; skipping target");
                    continue;
                };
                let extra_headers = tr
                    .get::<Option<String>, _>("extra_headers")
                    .and_then(|s| serde_json::from_str::<HashMap<String, String>>(&s).ok())
                    .unwrap_or_default();

                targets.push(CatalogTargetRuntime {
                    target_id: tr.get("target_id"),
                    provider_model_id: tr.get("provider_model_id"),
                    provider_id: tr.get("provider_id"),
                    provider_slug: tr.get("provider_slug"),
                    base_url: tr.get("base_url"),
                    api_key,
                    upstream_model_id: tr.get("upstream_model_id"),
                    timeout_ms: tr.get::<i64, _>("timeout_ms").max(1_000) as u64,
                    stream_usage: tr.get::<i64, _>("stream_usage") != 0,
                    extra_headers,
                    weight: tr.get::<i64, _>("weight").max(1) as u32,
                    priority: tr.get::<i64, _>("priority") as i32,
                    cost_rates: TokenRates {
                        input_nano: tr.get("cost_input_nano"),
                        output_nano: tr.get("cost_output_nano"),
                        cached_input_nano: tr.get("cost_cached_input_nano"),
                        cache_write_nano: tr.get("cost_cache_write_nano"),
                    },
                });
            }

            let caps = ModelCapabilities::from_json_or_default(&caps_raw);
            let deprecation_iso = dep_ts.map(|ts| ts.to_string());
            let public_object = PublicModelObject::build(
                slug.clone(),
                display_name.clone(),
                description,
                created_at,
                context_length,
                max_output_tokens_i64,
                caps,
                deprecation_iso,
                &sell_rates,
            )
            .with_owned_by(public_owned_by.clone());
            if visibility == "public" {
                public_objects.push(public_object.clone());
            }

            let runtime = Arc::new(CatalogModelRuntime {
                id: model_id,
                slug: slug.clone(),
                display_name,
                max_output_tokens: max_output_tokens_i64.and_then(|n| u64::try_from(n).ok()),
                sell_rates,
                public_object,
                targets,
                visibility,
                allowed_user_ids,
            });
            ordered_models.push(runtime.clone());
            models_by_slug.insert(slug, runtime);
        }

        let public_list = PublicModelsListResponse::new(public_objects);
        let public_list_json = serde_json::to_string(&public_list)
            .unwrap_or_else(|_| "{\"object\":\"list\",\"data\":[]}".into());
        let public_etag =
            compute_models_etag(settings.catalog_version, public_list_json.as_bytes());

        Ok(Arc::new(CatalogSnapshot {
            settings,
            models_by_slug,
            ordered_models,
            public_list,
            public_list_json,
            public_etag,
        }))
    }

    // ── Cache Affinity Persistence (§7.6) ───────────────────────────────────

    pub async fn get_affinity_binding(
        &self,
        affinity_key: &str,
        now: i64,
    ) -> Result<Option<AffinityBinding>, StoreError> {
        let row = sqlx::query(
            "SELECT affinity_key, api_key_id, model_id, provider_model_id, source, expires_at
             FROM routing_affinities WHERE affinity_key = ?",
        )
        .bind(affinity_key)
        .fetch_optional(&self.pool)
        .await?;

        let Some(r) = row else {
            return Ok(None);
        };
        let expires_at: i64 = r.get("expires_at");
        if expires_at <= now {
            return Ok(None);
        }
        Ok(Some(AffinityBinding {
            affinity_key: r.get("affinity_key"),
            api_key_id: r.get("api_key_id"),
            model_id: r.get("model_id"),
            provider_model_id: r.get("provider_model_id"),
            source: r.get("source"),
            expires_at,
        }))
    }

    pub async fn upsert_affinity_binding(
        &self,
        affinity_key: &str,
        api_key_id: Option<i64>,
        model_id: i64,
        provider_model_id: i64,
        source: &str,
        ttl_sec: i64,
    ) -> Result<(), StoreError> {
        let now = unix_now();
        let expires_at = now + ttl_sec.max(60);
        let is_fallback = i64::from(source == "fallback");
        let _guard = self.write_lock.lock().await;
        sqlx::query(
            "INSERT INTO routing_affinities (
                affinity_key, api_key_id, model_id, provider_model_id, source,
                bound_at, last_used_at, expires_at, request_count, fallback_count
             ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
             ON CONFLICT(affinity_key) DO UPDATE SET
                provider_model_id = excluded.provider_model_id,
                source = excluded.source,
                last_used_at = excluded.last_used_at,
                expires_at = excluded.expires_at,
                request_count = routing_affinities.request_count + 1,
                fallback_count = routing_affinities.fallback_count + ?",
        )
        .bind(affinity_key)
        .bind(api_key_id)
        .bind(model_id)
        .bind(provider_model_id)
        .bind(source)
        .bind(now)
        .bind(now)
        .bind(expires_at)
        .bind(is_fallback)
        .bind(is_fallback)
        .execute(&self.pool)
        .await?;
        Ok(())
    }

    /// Removes expired routing affinity bindings so long-lived keys cannot grow the DB forever.
    pub async fn purge_expired_affinities(&self) -> Result<u64, StoreError> {
        let now = unix_now();
        let res = sqlx::query("DELETE FROM routing_affinities WHERE expires_at <= ?")
            .bind(now)
            .execute(&self.pool)
            .await?;
        Ok(res.rows_affected())
    }

    pub async fn clear_model_affinities(&self, model_id: i64) -> Result<u64, StoreError> {
        let _guard = self.write_lock.lock().await;
        let res = sqlx::query("DELETE FROM routing_affinities WHERE model_id = ?")
            .bind(model_id)
            .execute(&self.pool)
            .await?;
        Ok(res.rows_affected())
    }

    // ── Usage Events & Shadow / Live Settlement ─────────────────────────────

    /// Atomically reserves funds for an in-flight request (and enforces the key spend cap).
    /// `expected_charge_nano` is the planned hold amount; returns the reserved amount.
    pub async fn create_hold(
        &self,
        request_id: &str,
        user_id: i64,
        api_key_id: Option<i64>,
        amount_nano: i64,
        expires_at: i64,
    ) -> Result<i64, StoreError> {
        if amount_nano < 0 {
            return Err(StoreError::Validation(
                "hold amount cannot be negative".into(),
            ));
        }
        let _guard = self.write_lock.lock().await;
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;
        let now = unix_now();
        if let Some(key_id) = api_key_id {
            let key = sqlx::query("SELECT spend_limit_nano, spent_nano FROM api_keys WHERE id = ?")
                .bind(key_id)
                .fetch_optional(&mut *tx)
                .await?;
            if let Some(k) = key
                && let Some(limit) = k.get::<Option<i64>, _>("spend_limit_nano")
            {
                let spent: i64 = k.get("spent_nano");
                let active_holds: i64 = sqlx::query_scalar(
                    "SELECT COALESCE(SUM(amount_nano), 0) FROM holds WHERE api_key_id = ? AND status = 'active'",
                )
                .bind(key_id)
                .fetch_one(&mut *tx)
                .await?;
                let projected = (spent as i128)
                    .saturating_add(active_holds as i128)
                    .saturating_add(amount_nano as i128);
                if projected > limit as i128 {
                    return Err(StoreError::SpendLimitExceeded);
                }
            }
        }
        let w = sqlx::query("SELECT available_nano FROM wallets WHERE user_id = ?")
            .bind(user_id)
            .fetch_optional(&mut *tx)
            .await?
            .ok_or_else(|| StoreError::NotFound(format!("wallet not found for user {user_id}")))?;
        let avail: i64 = w.get("available_nano");
        if avail < amount_nano {
            return Err(StoreError::InsufficientFunds {
                available_nano: avail.max(0),
                required_nano: amount_nano,
            });
        }
        let hold_id = format!("hold_{}", generate_random_token().0);
        sqlx::query(
            "INSERT INTO holds (id, request_id, user_id, api_key_id, amount_nano, status, created_at, expires_at)
             VALUES (?, ?, ?, ?, ?, 'active', ?, ?)",
        )
        .bind(&hold_id)
        .bind(request_id)
        .bind(user_id)
        .bind(api_key_id)
        .bind(amount_nano)
        .bind(now)
        .bind(expires_at)
        .execute(&mut *tx)
        .await?;
        sqlx::query(
            "UPDATE wallets SET available_nano = available_nano - ?, reserved_nano = reserved_nano + ?, updated_at = ? WHERE user_id = ?",
        )
        .bind(amount_nano)
        .bind(amount_nano)
        .bind(now)
        .bind(user_id)
        .execute(&mut *tx)
        .await?;
        tx.commit().await?;
        Ok(amount_nano)
    }

    /// Releases an active hold back to `available_nano` without charging.
    pub async fn release_hold(&self, request_id: &str, status: &str) -> Result<(), StoreError> {
        if !matches!(status, "released" | "expired") {
            return Ok(());
        }
        let _guard = self.write_lock.lock().await;
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;
        let hold = sqlx::query(
            "SELECT id, user_id, amount_nano FROM holds WHERE request_id = ? AND status = 'active'",
        )
        .bind(request_id)
        .fetch_optional(&mut *tx)
        .await?;
        if let Some(h) = hold {
            let amount: i64 = h.get("amount_nano");
            let user_id: i64 = h.get("user_id");
            let hold_id: String = h.get("id");
            let now = unix_now();
            sqlx::query(
                "UPDATE wallets SET available_nano = available_nano + ?, reserved_nano = reserved_nano - ?, updated_at = ? WHERE user_id = ?",
            )
            .bind(amount)
            .bind(amount)
            .bind(now)
            .bind(user_id)
            .execute(&mut *tx)
            .await?;
            sqlx::query("UPDATE holds SET status = ?, closed_at = ? WHERE id = ?")
                .bind(status)
                .bind(now)
                .bind(&hold_id)
                .execute(&mut *tx)
                .await?;
        }
        tx.commit().await?;
        Ok(())
    }

    /// Startup/periodic sweep: releases every expired active hold back to the wallet.
    pub async fn release_expired_holds(&self) -> Result<u64, StoreError> {
        let _guard = self.write_lock.lock().await;
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;
        let now = unix_now();
        let rows = sqlx::query(
            "SELECT id, user_id, amount_nano FROM holds WHERE status = 'active' AND expires_at <= ?",
        )
        .bind(now)
        .fetch_all(&mut *tx)
        .await?;
        let mut released = 0u64;
        for h in rows {
            let amount: i64 = h.get("amount_nano");
            let user_id: i64 = h.get("user_id");
            let hold_id: String = h.get("id");
            sqlx::query(
                "UPDATE wallets SET available_nano = available_nano + ?, reserved_nano = reserved_nano - ?, updated_at = ? WHERE user_id = ?",
            )
            .bind(amount)
            .bind(amount)
            .bind(now)
            .bind(user_id)
            .execute(&mut *tx)
            .await?;
            sqlx::query("UPDATE holds SET status = 'expired', closed_at = ? WHERE id = ?")
                .bind(now)
                .bind(&hold_id)
                .execute(&mut *tx)
                .await?;
            released += 1;
        }
        tx.commit().await?;
        Ok(released)
    }

    pub async fn record_usage_event(&self, ev: &UsageEventInput) -> Result<(), StoreError> {
        if ev.charge_nano < 0
            || ev.cost_nano < 0
            || ev.sell_rates.input_nano < 0
            || ev.sell_rates.output_nano < 0
            || ev.sell_rates.cached_input_nano < 0
            || ev.sell_rates.cache_write_nano < 0
            || ev.cost_rates.input_nano < 0
            || ev.cost_rates.output_nano < 0
            || ev.cost_rates.cached_input_nano < 0
            || ev.cost_rates.cache_write_nano < 0
        {
            return Err(StoreError::Validation(
                "negative billing amounts are not allowed".into(),
            ));
        }
        let tokens = |v: u64| -> i64 { i64::try_from(v).unwrap_or(i64::MAX) };
        let in_tok = tokens(ev.usage.input_tokens);
        let cached_tok = tokens(ev.usage.cached_input_tokens);
        let cache_write_tok = tokens(ev.usage.cache_write_tokens);
        let out_tok = tokens(ev.usage.output_tokens);
        let reasoning_tok = tokens(ev.usage.reasoning_tokens);
        let total_tok = tokens(ev.usage.total_tokens);

        let _guard = self.write_lock.lock().await;
        let mut tx = self.pool.begin_with("BEGIN IMMEDIATE").await?;

        // Idempotency by request_id
        let exists = sqlx::query("SELECT id FROM usage_events WHERE request_id = ?")
            .bind(&ev.request_id)
            .fetch_optional(&mut *tx)
            .await?;
        if exists.is_some() {
            return Ok(());
        }

        let hold = sqlx::query(
            "SELECT id, amount_nano FROM holds WHERE request_id = ? AND status = 'active'",
        )
        .bind(&ev.request_id)
        .fetch_optional(&mut *tx)
        .await?;
        let hold_id: Option<String> = hold.as_ref().map(|h| h.get("id"));
        let hold_amount: i64 = hold.as_ref().map(|h| h.get("amount_nano")).unwrap_or(0);

        let mut billed_charge = ev.charge_nano;
        if !ev.shadow_billed {
            let w = sqlx::query(
                "SELECT available_nano, reserved_nano, lifetime_spent_nano FROM wallets WHERE user_id = ?",
            )
            .bind(ev.user_id)
            .fetch_one(&mut *tx)
            .await?;
            let avail: i64 = w.get("available_nano");
            let reserved: i64 = w.get("reserved_nano");
            let spent: i64 = w.get("lifetime_spent_nano");
            if reserved < hold_amount {
                return Err(StoreError::Validation(
                    "wallet reserved balance is lower than active hold".into(),
                ));
            }
            let released_available = avail
                .checked_add(hold_amount)
                .ok_or_else(|| StoreError::Validation("wallet overflow".into()))?;
            let released_reserved = reserved - hold_amount;
            // Never let a wallet go negative; charge is capped at currently available funds.
            billed_charge = ev.charge_nano.min(released_available.max(0));
            let new_avail = released_available - billed_charge;
            let new_spent = spent
                .checked_add(billed_charge)
                .ok_or_else(|| StoreError::Validation("wallet overflow".into()))?;
            let balance_after = new_avail + released_reserved;
            sqlx::query(
                "UPDATE wallets SET available_nano = ?, reserved_nano = ?, lifetime_spent_nano = ?, updated_at = ? WHERE user_id = ?",
            )
            .bind(new_avail)
            .bind(released_reserved)
            .bind(new_spent)
            .bind(ev.completed_at)
            .bind(ev.user_id)
            .execute(&mut *tx)
            .await?;
            if let Some(hid) = &hold_id {
                sqlx::query("UPDATE holds SET status = 'settled', closed_at = ? WHERE id = ?")
                    .bind(ev.completed_at)
                    .bind(hid)
                    .execute(&mut *tx)
                    .await?;
            }
            if billed_charge > 0 {
                sqlx::query(
                    "INSERT INTO ledger_entries (
                        user_id, kind, amount_nano, balance_after_nano, usage_id, idempotency_key, description, created_at
                     ) VALUES (?, 'usage', ?, ?, ?, ?, ?, ?)",
                )
                .bind(ev.user_id)
                .bind(-billed_charge)
                .bind(balance_after)
                .bind(&ev.request_id)
                .bind(format!("usage:{}", ev.request_id))
                .bind(format!("{} ({})", ev.model_slug, ev.endpoint))
                .bind(ev.completed_at)
                .execute(&mut *tx)
                .await?;
            }
        } else if let Some(hid) = &hold_id {
            // Defensive: shadow requests should not normally hold funds.
            let amount = hold_amount;
            sqlx::query(
                "UPDATE wallets SET available_nano = available_nano + ?, reserved_nano = reserved_nano - ?, updated_at = ? WHERE user_id = ?",
            )
            .bind(amount)
            .bind(amount)
            .bind(ev.completed_at)
            .bind(ev.user_id)
            .execute(&mut *tx)
            .await?;
            sqlx::query("UPDATE holds SET status = 'released', closed_at = ? WHERE id = ?")
                .bind(ev.completed_at)
                .bind(hid)
                .execute(&mut *tx)
                .await?;
        }

        let margin = billed_charge.saturating_sub(ev.cost_nano);
        sqlx::query(
            "INSERT INTO usage_events (
                request_id, user_id, api_key_id, source, model_id, model_slug,
                provider_id, upstream_model_id, endpoint, stream, status_code,
                finish_reason, error_code,
                input_tokens, cached_input_tokens, cache_write_tokens, output_tokens, reasoning_tokens, total_tokens,
                estimated,
                sell_input_nano, sell_output_nano, sell_cached_nano, sell_cache_write_nano,
                cost_input_nano, cost_output_nano, cost_cached_nano, cost_cache_write_nano,
                charge_nano, cost_nano, margin_nano, shadow_billed,
                latency_ms, ttft_ms, affinity_status, created_at, completed_at
             ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        )
        .bind(&ev.request_id)
        .bind(ev.user_id)
        .bind(ev.api_key_id)
        .bind(&ev.source)
        .bind(ev.model_id)
        .bind(&ev.model_slug)
        .bind(ev.provider_id)
        .bind(&ev.upstream_model_id)
        .bind(&ev.endpoint)
        .bind(i64::from(ev.stream))
        .bind(i64::from(ev.status_code))
        .bind(&ev.finish_reason)
        .bind(&ev.error_code)
        .bind(in_tok)
        .bind(cached_tok)
        .bind(cache_write_tok)
        .bind(out_tok)
        .bind(reasoning_tok)
        .bind(total_tok)
        .bind(i64::from(ev.usage.estimated))
        .bind(ev.sell_rates.input_nano)
        .bind(ev.sell_rates.output_nano)
        .bind(ev.sell_rates.cached_input_nano)
        .bind(ev.sell_rates.cache_write_nano)
        .bind(ev.cost_rates.input_nano)
        .bind(ev.cost_rates.output_nano)
        .bind(ev.cost_rates.cached_input_nano)
        .bind(ev.cost_rates.cache_write_nano)
        .bind(billed_charge)
        .bind(ev.cost_nano)
        .bind(margin)
        .bind(i64::from(ev.shadow_billed))
        .bind(ev.latency_ms)
        .bind(ev.ttft_ms)
        .bind(&ev.affinity_status)
        .bind(ev.created_at)
        .bind(ev.completed_at)
        .execute(&mut *tx)
        .await?;

        if let Some(key_id) = ev.api_key_id {
            let add_spent = if ev.shadow_billed { 0 } else { billed_charge };
            sqlx::query(
                "UPDATE api_keys SET last_used_at = ?, spent_nano = spent_nano + ? WHERE id = ?",
            )
            .bind(ev.completed_at)
            .bind(add_spent)
            .bind(key_id)
            .execute(&mut *tx)
            .await?;
        }

        tx.commit().await?;
        Ok(())
    }

    pub async fn list_usage_events_for_user(
        &self,
        user_id: i64,
        limit: i64,
    ) -> Result<Vec<UsageEventRecord>, StoreError> {
        let rows = sqlx::query(
            "SELECT id, request_id, user_id, api_key_id, source, model_slug, endpoint, stream,
                    status_code, input_tokens, cached_input_tokens, cache_write_tokens,
                    output_tokens, reasoning_tokens, total_tokens, estimated,
                    charge_nano, cost_nano, margin_nano, shadow_billed,
                    latency_ms, affinity_status, created_at
             FROM usage_events WHERE user_id = ? ORDER BY id DESC LIMIT ?",
        )
        .bind(user_id)
        .bind(limit.clamp(1, 500))
        .fetch_all(&self.pool)
        .await?;
        Ok(rows.into_iter().map(Self::map_usage_row).collect())
    }

    pub async fn list_recent_usage_events_admin(
        &self,
        limit: i64,
    ) -> Result<Vec<UsageEventRecord>, StoreError> {
        let rows = sqlx::query(
            "SELECT id, request_id, user_id, api_key_id, source, model_slug, endpoint, stream,
                    status_code, input_tokens, cached_input_tokens, cache_write_tokens,
                    output_tokens, reasoning_tokens, total_tokens, estimated,
                    charge_nano, cost_nano, margin_nano, shadow_billed,
                    latency_ms, affinity_status, created_at
             FROM usage_events ORDER BY id DESC LIMIT ?",
        )
        .bind(limit.clamp(1, 500))
        .fetch_all(&self.pool)
        .await?;
        Ok(rows.into_iter().map(Self::map_usage_row).collect())
    }

    fn map_usage_row(r: sqlx::sqlite::SqliteRow) -> UsageEventRecord {
        UsageEventRecord {
            id: r.get("id"),
            request_id: r.get("request_id"),
            user_id: r.get("user_id"),
            api_key_id: r.get("api_key_id"),
            source: r.get("source"),
            model_slug: r.get("model_slug"),
            endpoint: r.get("endpoint"),
            stream: r.get::<i64, _>("stream") != 0,
            status_code: r.get("status_code"),
            input_tokens: r.get("input_tokens"),
            cached_input_tokens: r.get("cached_input_tokens"),
            cache_write_tokens: r.get("cache_write_tokens"),
            output_tokens: r.get("output_tokens"),
            reasoning_tokens: r.get("reasoning_tokens"),
            total_tokens: r.get("total_tokens"),
            estimated: r.get::<i64, _>("estimated") != 0,
            charge_nano: r.get("charge_nano"),
            cost_nano: r.get("cost_nano"),
            margin_nano: r.get("margin_nano"),
            shadow_billed: r.get::<i64, _>("shadow_billed") != 0,
            latency_ms: r.get("latency_ms"),
            affinity_status: r.get("affinity_status"),
            created_at: r.get("created_at"),
        }
    }

    pub async fn get_admin_overview_stats(&self) -> Result<AdminOverviewStats, StoreError> {
        let total_users: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM users")
            .fetch_one(&self.pool)
            .await?;
        let row = sqlx::query(
            "SELECT COUNT(*) AS reqs,
                    COALESCE(SUM(total_tokens), 0) AS toks,
                    COALESCE(SUM(cached_input_tokens), 0) AS cached_toks,
                    COALESCE(SUM(charge_nano), 0) AS charge,
                    COALESCE(SUM(cost_nano), 0) AS cost,
                    COALESCE(SUM(margin_nano), 0) AS margin
             FROM usage_events",
        )
        .fetch_one(&self.pool)
        .await?;

        Ok(AdminOverviewStats {
            total_users,
            total_requests: row.get("reqs"),
            total_tokens: row.get("toks"),
            cached_input_tokens: row.get("cached_toks"),
            total_charge_nano: row.get("charge"),
            total_cost_nano: row.get("cost"),
            total_margin_nano: row.get("margin"),
        })
    }

    pub async fn list_audit_logs(&self, limit: i64) -> Result<Vec<AuditLogRecord>, StoreError> {
        let rows = sqlx::query(
            "SELECT a.id, a.admin_id, u.email AS admin_email, a.action,
                    a.target_type, a.target_id, a.details, a.ip, a.created_at
             FROM admin_audit_log a
             JOIN users u ON u.id = a.admin_id
             ORDER BY a.id DESC LIMIT ?",
        )
        .bind(limit.clamp(1, 500))
        .fetch_all(&self.pool)
        .await?;

        Ok(rows
            .into_iter()
            .map(|r| AuditLogRecord {
                id: r.get("id"),
                admin_id: r.get("admin_id"),
                admin_email: r.get("admin_email"),
                action: r.get("action"),
                target_type: r.get("target_type"),
                target_id: r.get("target_id"),
                details: r.get("details"),
                ip: r.get("ip"),
                created_at: r.get("created_at"),
            })
            .collect())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn enforces_last_admin_guard_and_ledger_invariant() {
        let enc = EncryptionKey::from_secret_str("test-enc-key").unwrap();
        let store = OstiumStore::connect("sqlite::memory:", enc).await.unwrap();

        let admin1 = store
            .seed_admin_if_needed("admin@ostium.local", "password123")
            .await
            .unwrap();
        assert_eq!(admin1.role, Role::Admin);

        // Cannot demote the sole active admin!
        let err = store
            .change_user_role(admin1.id, admin1.id, Role::Maintainer, "step down", None)
            .await
            .unwrap_err();
        assert!(err.to_string().contains("last active admin"));

        // Promote a second user to admin, then demoting admin1 succeeds.
        let user2 = store
            .create_user("ops@ostium.local", "password123", Role::User, true)
            .await
            .unwrap();
        store
            .change_user_role(admin1.id, user2.id, Role::Admin, "co-admin", None)
            .await
            .unwrap();
        let demoted = store
            .change_user_role(user2.id, admin1.id, Role::Maintainer, "handoff", None)
            .await
            .unwrap();
        assert_eq!(demoted.role, Role::Maintainer);

        // Maintainer cannot change roles.
        let forbidden = store
            .change_user_role(demoted.id, user2.id, Role::User, "mutiny", None)
            .await
            .unwrap_err();
        assert!(matches!(forbidden, StoreError::Forbidden(_)));

        // Wallet + ledger invariant check: available + reserved == SUM(ledger_entries)
        let w = store
            .adjust_user_credits(
                user2.id,
                demoted.id,
                5_000_000_000,
                "topup",
                "initial $5",
                None,
            )
            .await
            .unwrap();
        assert_eq!(w.available_nano, 5_000_000_000);
        let ledger_sum: i64 = sqlx::query_scalar(
            "SELECT COALESCE(SUM(amount_nano), 0) FROM ledger_entries WHERE user_id = ?",
        )
        .bind(demoted.id)
        .fetch_one(store.pool())
        .await
        .unwrap();
        assert_eq!(w.available_nano + w.reserved_nano, ledger_sum);
    }

    #[tokio::test]
    async fn syncs_upstream_prices_and_applies_percentage_auto_markup() {
        let enc = EncryptionKey::from_secret_str("test-enc-key").unwrap();
        let store = OstiumStore::connect("sqlite::memory:", enc).await.unwrap();
        let admin = store
            .seed_admin_if_needed("admin@ostium.local", "password123")
            .await
            .unwrap();

        let prov = store
            .create_provider(
                admin.id,
                "Relace",
                "relace",
                "https://models.relace.ai/v1",
                "sk-relace-secret",
                30_000,
                true,
                true,
            )
            .await
            .unwrap();

        // Initial upstream sync: $0.10/1M input (100 nano), $0.40/1M output (400 nano), $0.002/1M cached (2 nano)
        let sync1 = store
            .sync_provider_models_and_reprice(
                prov.id,
                &[UpstreamModelInfo {
                    upstream_model_id: "deepseek-v4.1-flash".into(),
                    display_name: Some("DeepSeek V4.1 Flash".into()),
                    context_length: Some(1_048_576),
                    max_output_tokens: Some(65_536),
                    reported_cost: Some(TokenRates {
                        input_nano: 100,
                        output_nano: 400,
                        cached_input_nano: 2,
                        cache_write_nano: 0,
                    }),
                }],
                false,
                Some(admin.id),
            )
            .await
            .unwrap();
        assert_eq!(sync1.costs_synced, 1);

        let pms = store.list_provider_models().await.unwrap();
        assert_eq!(pms.len(), 1);

        // Create public model with auto_markup_enabled = true, 50% markup (5000 bps default),
        // AND fixed-point add-ons: +$0.05/1M in (50 nano), +$0.10/1M out (100 nano), +$0.004/1M cached (4 nano)
        let model_id = store
            .create_public_model(
                admin.id,
                "deepseek-v4.1-flash",
                "DeepSeek V4.1 Flash",
                Some("Fast coding model"),
                Some(1_048_576),
                Some(65_536),
                None,
                None,
                true,
                Some(5000), // 50.00% markup
                ModelFixedMarkupOverrides {
                    input_nano: Some(50),
                    output_nano: Some(100),
                    cached_input_nano: Some(4),
                    cache_write_nano: None,
                },
                AutoPriceBasis::Max,
                true,
                1,
            )
            .await
            .unwrap();

        // Attach target -> immediately triggers auto-markup calculation!
        store
            .upsert_model_target(admin.id, model_id, pms[0].id, 100, 0, true)
            .await
            .unwrap();

        let snap1 = store.load_catalog_snapshot().await.unwrap();
        let m1 = snap1.models_by_slug.get("deepseek-v4.1-flash").unwrap();
        // input:  100 * 1.50 + 50  = 200
        // output: 400 * 1.50 + 100 = 700
        // cached: 2   * 1.50 + 4   = 3 + 4 = 7
        assert_eq!(
            m1.sell_rates,
            TokenRates {
                input_nano: 200,
                output_nano: 700,
                cached_input_nano: 7,
                cache_write_nano: 0,
            }
        );
        let etag1 = snap1.public_etag.clone();

        // Re-syncing identical upstream cost does NOT create duplicate model_prices row or bump version
        let v_before = snap1.settings.catalog_version;
        let sync_noop = store
            .sync_provider_models_and_reprice(
                prov.id,
                &[UpstreamModelInfo {
                    upstream_model_id: "deepseek-v4.1-flash".into(),
                    display_name: None,
                    context_length: Some(1_048_576),
                    max_output_tokens: Some(65_536),
                    reported_cost: Some(TokenRates {
                        input_nano: 100,
                        output_nano: 400,
                        cached_input_nano: 2,
                        cache_write_nano: 0,
                    }),
                }],
                false,
                None,
            )
            .await
            .unwrap();
        assert_eq!(sync_noop.reprice.models_repriced, 0);
        assert_eq!(sync_noop.reprice.models_unchanged, 1);
        assert_eq!(store.get_catalog_version().await.unwrap(), v_before);

        // Upstream raises input cost from 100 -> 200 nano, output 400 -> 600 nano, cached 2 -> 4 nano:
        // Auto-markup updates sell prices to:
        // input:  200 * 1.50 + 50  = 350
        // output: 600 * 1.50 + 100 = 1000
        // cached: 4   * 1.50 + 4   = 6 + 4 = 10
        let sync2 = store
            .sync_provider_models_and_reprice(
                prov.id,
                &[UpstreamModelInfo {
                    upstream_model_id: "deepseek-v4.1-flash".into(),
                    display_name: None,
                    context_length: None,
                    max_output_tokens: None,
                    reported_cost: Some(TokenRates {
                        input_nano: 200,
                        output_nano: 600,
                        cached_input_nano: 4,
                        cache_write_nano: 0,
                    }),
                }],
                false,
                None,
            )
            .await
            .unwrap();
        assert_eq!(sync2.reprice.models_repriced, 1);

        let snap2 = store.load_catalog_snapshot().await.unwrap();
        let m2 = snap2.models_by_slug.get("deepseek-v4.1-flash").unwrap();
        assert_eq!(
            m2.sell_rates,
            TokenRates {
                input_nano: 350,
                output_nano: 1000,
                cached_input_nano: 10,
                cache_write_nano: 0,
            }
        );
        assert_ne!(snap2.public_etag, etag1);
    }
}
