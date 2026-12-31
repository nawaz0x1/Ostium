//! Store domain records, catalog runtime snapshots, and price-sync reports.

use std::collections::{HashMap, HashSet};
use std::sync::Arc;

use ostium_core::catalog::{PublicModelObject, PublicModelsListResponse};
use ostium_core::pricing::{AutoPriceBasis, TokenRates};
use ostium_core::usage::BillableUsage;
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Role {
    User,
    Maintainer,
    Admin,
}

impl Role {
    pub const fn as_str(self) -> &'static str {
        match self {
            Role::User => "user",
            Role::Maintainer => "maintainer",
            Role::Admin => "admin",
        }
    }

    pub fn parse(s: &str) -> Option<Self> {
        match s.trim() {
            "user" => Some(Role::User),
            "maintainer" => Some(Role::Maintainer),
            "admin" => Some(Role::Admin),
            _ => None,
        }
    }

    pub const fn is_staff(self) -> bool {
        matches!(self, Role::Maintainer | Role::Admin)
    }

    pub const fn is_admin(self) -> bool {
        matches!(self, Role::Admin)
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct UserRecord {
    pub id: i64,
    pub email: String,
    pub role: Role,
    pub status: String,
    pub email_verified_at: Option<i64>,
    pub created_at: i64,
    pub updated_at: i64,
}

#[derive(Debug, Clone)]
pub struct SessionAuth {
    pub user: UserRecord,
    pub csrf_token_hash: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ApiKeyMeta {
    pub id: i64,
    pub user_id: i64,
    pub name: String,
    pub key_prefix: String,
    pub enabled: bool,
    pub expires_at: Option<i64>,
    pub allowed_models: Option<Vec<String>>,
    pub rpm_limit: Option<i64>,
    pub spend_limit_nano: Option<i64>,
    pub spent_nano: i64,
    pub last_used_at: Option<i64>,
    pub created_at: i64,
    pub revoked_at: Option<i64>,
}

#[derive(Debug, Clone)]
pub struct AuthenticatedApiKey {
    pub key_id: i64,
    pub user_id: i64,
    /// True for maintainer/admin accounts; staff may access restricted models for testing.
    pub is_staff: bool,
    pub allowed_models: Option<Vec<String>>,
    pub rpm_limit: Option<i64>,
    pub tpm_limit: Option<i64>,
    pub max_concurrent: Option<i64>,
    pub spend_limit_nano: Option<i64>,
    pub spent_nano: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProviderRecord {
    pub id: i64,
    pub name: String,
    pub slug: String,
    pub base_url: String,
    pub kind: String,
    pub enabled: bool,
    pub timeout_ms: i64,
    pub stream_usage: bool,
    pub extra_headers: Option<HashMap<String, String>>,
    pub created_at: i64,
    pub updated_at: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProviderModelRecord {
    pub id: i64,
    pub provider_id: i64,
    pub provider_slug: String,
    pub provider_name: String,
    pub upstream_model_id: String,
    pub enabled: bool,
    pub context_length: Option<i64>,
    pub max_output_tokens: Option<i64>,
    pub cost: TokenRates,
    pub cost_source: String,
    pub cost_synced_at: Option<i64>,
    pub cost_effective_from: i64,
}

/// Optional per-model fixed-point markup overrides in nano-USD/token (`None` inherits global default).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub struct ModelFixedMarkupOverrides {
    pub input_nano: Option<i64>,
    pub output_nano: Option<i64>,
    pub cached_input_nano: Option<i64>,
    pub cache_write_nano: Option<i64>,
}

impl ModelFixedMarkupOverrides {
    pub fn validate(&self) -> Result<(), String> {
        for (name, val) in [
            ("fixed_markup_input_nano", self.input_nano),
            ("fixed_markup_output_nano", self.output_nano),
            ("fixed_markup_cached_input_nano", self.cached_input_nano),
            ("fixed_markup_cache_write_nano", self.cache_write_nano),
        ] {
            if let Some(v) = val
                && v < 0
            {
                return Err(format!("{name} cannot be negative"));
            }
        }
        Ok(())
    }

    pub fn resolve_with_defaults(&self, defaults: &TokenRates) -> TokenRates {
        TokenRates {
            input_nano: self.input_nano.unwrap_or(defaults.input_nano).max(0),
            output_nano: self.output_nano.unwrap_or(defaults.output_nano).max(0),
            cached_input_nano: self
                .cached_input_nano
                .unwrap_or(defaults.cached_input_nano)
                .max(0),
            cache_write_nano: self
                .cache_write_nano
                .unwrap_or(defaults.cache_write_nano)
                .max(0),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PublicModelAdminView {
    pub id: i64,
    pub slug: String,
    pub display_name: String,
    pub description: Option<String>,
    pub context_length: Option<i64>,
    pub max_output_tokens: Option<i64>,
    pub capabilities_json: String,
    pub auto_markup_enabled: bool,
    pub markup_bps: Option<i64>,
    pub fixed_markup: ModelFixedMarkupOverrides,
    pub auto_price_basis: AutoPriceBasis,
    pub enabled: bool,
    pub sort_order: i64,
    pub current_sell: TokenRates,
    pub price_source: String,
    pub applied_markup_bps: Option<i64>,
    pub applied_fixed_nano: Option<TokenRates>,
    pub has_margin_warning: bool,
    pub created_at: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ModelTargetView {
    pub id: i64,
    pub model_id: i64,
    pub provider_model_id: i64,
    pub provider_id: i64,
    pub provider_name: String,
    pub upstream_model_id: String,
    pub weight: u32,
    pub priority: i32,
    pub enabled: bool,
    pub cost: TokenRates,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct RepriceReport {
    pub models_checked: usize,
    pub models_repriced: usize,
    pub models_unchanged: usize,
    pub warnings: Vec<String>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct PriceSyncReport {
    pub provider_id: i64,
    pub provider_slug: String,
    pub upstream_models_seen: usize,
    pub provider_models_created_or_updated: usize,
    pub costs_synced: usize,
    pub manual_costs_preserved: usize,
    pub reprice: RepriceReport,
}

// ── Immutable Gateway Catalog Snapshot (§2.3 & §7.3) ────────────────────────

#[derive(Debug, Clone)]
pub struct CatalogTargetRuntime {
    pub target_id: i64,
    pub provider_model_id: i64,
    pub provider_id: i64,
    pub provider_slug: String,
    pub base_url: String,
    pub api_key: String,
    pub upstream_model_id: String,
    pub timeout_ms: u64,
    pub stream_usage: bool,
    pub extra_headers: HashMap<String, String>,
    pub weight: u32,
    pub priority: i32,
    pub cost_rates: TokenRates,
}

#[derive(Debug, Clone)]
pub struct CatalogModelRuntime {
    pub id: i64,
    pub slug: String,
    pub display_name: String,
    pub max_output_tokens: Option<u64>,
    pub sell_rates: TokenRates,
    pub public_object: PublicModelObject,
    pub targets: Vec<CatalogTargetRuntime>,
    /// `"public"` or `"restricted"` (visible only to allowlisted users / staff).
    pub visibility: String,
    /// User IDs explicitly allowed to call this model when restricted.
    pub allowed_user_ids: HashSet<i64>,
}

#[derive(Debug, Clone)]
pub struct RuntimeSettings {
    pub catalog_version: i64,
    pub public_models_endpoint: bool,
    pub shadow_billing_enabled: bool,
    pub affinity_enabled: bool,
    pub affinity_ttl_sec: i64,
    pub auto_price_sync_enabled: bool,
    pub auto_price_sync_interval_sec: u64,
    /// `"interval"` (every N seconds) or `"daily"` (at `auto_price_sync_time` UTC).
    pub auto_price_sync_mode: String,
    /// Daily schedule in `HH:MM` UTC when `auto_price_sync_mode == "daily"`.
    pub auto_price_sync_time: String,
    pub default_markup_bps: i64,
    pub default_fixed_nano: TokenRates,
    pub min_output_floor: u64,
    /// Global kill-switch for per-key/default RPM/TPM/concurrency enforcement.
    pub rate_limits_enabled: bool,
    /// Gateway-wide defaults applied when a key's own limit is NULL/0.
    pub default_rpm_limit: Option<i64>,
    pub default_tpm_limit: Option<i64>,
    pub default_max_concurrent: Option<i64>,
}

#[derive(Debug, Clone)]
pub struct CatalogSnapshot {
    pub settings: RuntimeSettings,
    pub models_by_slug: HashMap<String, Arc<CatalogModelRuntime>>,
    /// Models in catalog display order (public + restricted) for authenticated filtering.
    pub ordered_models: Vec<Arc<CatalogModelRuntime>>,
    pub public_list: PublicModelsListResponse,
    pub public_list_json: String,
    pub public_etag: String,
}

#[derive(Debug, Clone)]
pub struct AffinityBinding {
    pub affinity_key: String,
    pub api_key_id: Option<i64>,
    pub model_id: i64,
    pub provider_model_id: i64,
    pub source: String,
    pub expires_at: i64,
}

#[derive(Debug, Clone)]
pub struct UsageEventInput {
    pub request_id: String,
    pub user_id: i64,
    pub api_key_id: Option<i64>,
    pub source: String,
    pub model_id: i64,
    pub model_slug: String,
    pub provider_id: i64,
    pub upstream_model_id: String,
    pub endpoint: String,
    pub stream: bool,
    pub status_code: u16,
    pub finish_reason: Option<String>,
    pub error_code: Option<String>,
    pub usage: BillableUsage,
    pub sell_rates: TokenRates,
    pub cost_rates: TokenRates,
    pub charge_nano: i64,
    pub cost_nano: i64,
    pub margin_nano: i64,
    pub shadow_billed: bool,
    pub latency_ms: i64,
    pub ttft_ms: Option<i64>,
    pub affinity_status: String,
    pub created_at: i64,
    pub completed_at: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct UsageEventRecord {
    pub id: i64,
    pub request_id: String,
    pub user_id: i64,
    pub api_key_id: Option<i64>,
    pub source: String,
    pub model_slug: String,
    pub endpoint: String,
    pub stream: bool,
    pub status_code: i64,
    pub input_tokens: i64,
    pub cached_input_tokens: i64,
    pub cache_write_tokens: i64,
    pub output_tokens: i64,
    pub reasoning_tokens: i64,
    pub total_tokens: i64,
    pub estimated: bool,
    pub charge_nano: i64,
    pub cost_nano: i64,
    pub margin_nano: i64,
    pub shadow_billed: bool,
    pub latency_ms: Option<i64>,
    pub affinity_status: Option<String>,
    pub created_at: i64,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct WalletRecord {
    pub user_id: i64,
    pub available_nano: i64,
    pub reserved_nano: i64,
    pub lifetime_topped_up_nano: i64,
    pub lifetime_spent_nano: i64,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct AdminOverviewStats {
    pub total_users: i64,
    pub total_requests: i64,
    pub total_tokens: i64,
    pub cached_input_tokens: i64,
    pub total_charge_nano: i64,
    pub total_cost_nano: i64,
    pub total_margin_nano: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AuditLogRecord {
    pub id: i64,
    pub admin_id: i64,
    pub admin_email: String,
    pub action: String,
    pub target_type: Option<String>,
    pub target_id: Option<String>,
    pub details: Option<String>,
    pub ip: Option<String>,
    pub created_at: i64,
}
