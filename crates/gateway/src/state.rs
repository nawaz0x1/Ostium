//! Gateway runtime state, hot in-memory caches, rate limiters, and target selection (§2.3, §7.6).
//!
//! # Key invariants for future agents
//! 1. **Immutable Catalog Snapshots**: `GatewayState::catalog` holds an `Arc<CatalogSnapshot>` inside
//!    a `tokio::sync::RwLock`. Each incoming request clones the `Arc` once at request start so
//!    rates (`sell_rates` and `cost_rates`) remain frozen for the lifetime of that request even if
//!    an admin or auto-markup job updates prices mid-stream.
//! 2. **Short-TTL API Key Cache**: Hashed API keys are cached for `KEY_CACHE_TTL` (15 s) to avoid
//!    hitting SQLite on every request while bounding revocation propagation to ≤15 s (§7.3).
//! 3. **Two-Tier Cache Affinity**:
//!    - Hot in-memory map (`affinities`, capped at `MAX_HOT_AFFINITIES`) serves every conversation
//!      turn in nanoseconds and renews sliding `expires_at = now + affinity_ttl_sec`.
//!    - Durable SQLite table `routing_affinities` is queried on hot-cache miss and updated for
//!      explicit/protocol session hints (`X-Ostium-Session`, `prompt_cache_key`, `user`,
//!      `metadata.user_id`) so sticky sessions survive gateway restarts (§7.6).
//! 4. **Cooldowns**: Upstream targets returning `429` or `5xx` (or failing TCP/TLS connect) enter a
//!    short in-memory cooldown (`COOLDOWN_DURATION`) so traffic shifts to healthy targets, while
//!    still keeping cooled-down targets as last-resort fallbacks if *all* targets are cooled down.

use std::collections::HashMap;
use std::sync::{Arc, Mutex as StdMutex};
use std::time::{Duration, Instant};

use ostium_core::affinity::{
    AffinityStatus, SessionFingerprint, WeightedTarget, compute_affinity_key,
    rendezvous_target_order,
};
use ostium_store::crypto::sha256_hex;
use ostium_store::models::{
    AuthenticatedApiKey, CatalogModelRuntime, CatalogSnapshot, CatalogTargetRuntime,
};
use ostium_store::{OstiumStore, StoreError, unix_now};
use rand::Rng;
use reqwest::Client;
use tokio::sync::{Mutex, RwLock};

use crate::sync::sync_all_enabled_providers;

const KEY_CACHE_TTL: Duration = Duration::from_secs(5);
const COOLDOWN_DURATION: Duration = Duration::from_secs(20);
const MAX_HOT_AFFINITIES: usize = 100_000;

#[derive(Clone)]
struct CachedKeyEntry {
    auth: AuthenticatedApiKey,
    expires_at: Instant,
}

#[derive(Clone)]
struct HotAffinityEntry {
    provider_model_id: i64,
    expires_at_unix: i64,
    last_db_sync_unix: i64,
}

struct RpmWindow {
    minute_epoch: i64,
    count: i64,
}

/// Resolved routing plan for a single request: ordered candidate targets + affinity tracking info.
pub struct RoutingPlan {
    /// Targets ordered from primary choice (`[0]`) through failover fallbacks (`[1..]`).
    pub ordered_targets: Vec<CatalogTargetRuntime>,
    /// Initial affinity status if `ordered_targets[0]` succeeds (`Hit`, `New`, `Expired`, `NoAffinity`).
    /// If failover moves to `ordered_targets[1..]`, the handler upgrades this to `AffinityStatus::Fallback`.
    pub primary_affinity_status: AffinityStatus,
    /// Computed hex affinity key (present whenever a session fingerprint was extracted and affinity is enabled).
    pub affinity_key: Option<String>,
    /// Whether bindings for this fingerprint should also be persisted to SQLite (`routing_affinities`).
    pub persist_to_db: bool,
}

/// Shared state for the Axum data-plane gateway (`ostium-gateway`).
#[derive(Clone)]
pub struct GatewayState {
    pub store: OstiumStore,
    pub http: Client,
    catalog: Arc<RwLock<Arc<CatalogSnapshot>>>,
    key_cache: Arc<Mutex<HashMap<String, CachedKeyEntry>>>,
    affinities: Arc<Mutex<HashMap<String, HotAffinityEntry>>>,
    cooldowns: Arc<Mutex<HashMap<i64, Instant>>>,
    rpm_windows: Arc<Mutex<HashMap<i64, RpmWindow>>>,
    tpm_windows: Arc<Mutex<HashMap<i64, RpmWindow>>>,
    concurrency: Arc<StdMutex<HashMap<i64, usize>>>,
}

/// Returned when an API key's `max_concurrent` in-flight request limit is reached.
#[derive(Debug, Clone, Copy)]
pub struct ConcurrencyLimitExceeded;

/// RAII guard releasing one in-flight request slot for an API key (`max_concurrent`).
pub struct ConcurrencyGuard {
    map: Arc<StdMutex<HashMap<i64, usize>>>,
    key_id: i64,
}

impl Drop for ConcurrencyGuard {
    fn drop(&mut self) {
        let mut map = self
            .map
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        if let Some(n) = map.get_mut(&self.key_id) {
            *n = n.saturating_sub(1);
            if *n == 0 {
                map.remove(&self.key_id);
            }
        }
    }
}

impl GatewayState {
    /// Constructs a `GatewayState`, loading the initial `CatalogSnapshot` from SQLite and building
    /// a connection-pooled `reqwest::Client`.
    pub async fn new(store: OstiumStore) -> Result<Self, StoreError> {
        let initial_snapshot = store.load_catalog_snapshot().await?;
        let http = Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .pool_idle_timeout(Duration::from_secs(90))
            .pool_max_idle_per_host(32)
            .tcp_keepalive(Duration::from_secs(30))
            .connect_timeout(Duration::from_secs(15))
            .user_agent(concat!("ostium-gateway/", env!("CARGO_PKG_VERSION")))
            .build()
            .expect("failed to build reqwest HTTP client");

        Ok(Self {
            store,
            http,
            catalog: Arc::new(RwLock::new(initial_snapshot)),
            key_cache: Arc::new(Mutex::new(HashMap::new())),
            affinities: Arc::new(Mutex::new(HashMap::new())),
            cooldowns: Arc::new(Mutex::new(HashMap::new())),
            rpm_windows: Arc::new(Mutex::new(HashMap::new())),
            tpm_windows: Arc::new(Mutex::new(HashMap::new())),
            concurrency: Arc::new(StdMutex::new(HashMap::new())),
        })
    }

    /// Returns an atomic clone of the current `CatalogSnapshot`.
    pub async fn snapshot(&self) -> Arc<CatalogSnapshot> {
        self.catalog.read().await.clone()
    }

    /// Checks `settings.catalog_version` in SQLite and reloads the immutable `CatalogSnapshot`
    /// only when the version has advanced (§7.3).
    pub async fn refresh_catalog_if_needed(&self) -> Result<Arc<CatalogSnapshot>, StoreError> {
        let db_version = self.store.get_catalog_version().await?;
        {
            let cur = self.catalog.read().await;
            if cur.settings.catalog_version == db_version {
                return Ok(cur.clone());
            }
        }
        let fresh = self.store.load_catalog_snapshot().await?;
        let mut write_guard = self.catalog.write().await;
        *write_guard = fresh.clone();
        drop(write_guard);
        // Any catalog/version bump (keys, users, allowlists, models) invalidates cached API-key auth.
        self.key_cache.lock().await.clear();
        Ok(fresh)
    }

    /// Spawns background maintenance tasks:
    /// 1. Catalog version watcher (polls `settings.catalog_version` every 2 s).
    /// 2. Automatic upstream provider `/models` price sync + auto-markup loop (§6.8):
    ///    - `auto_price_sync_mode = "interval"`: every `auto_price_sync_interval_sec` (min 60 s).
    ///    - `auto_price_sync_mode = "daily"`: once per UTC day when current UTC time reaches
    ///      `auto_price_sync_time` (`HH:MM`). Changing the scheduled time triggers a fresh run
    ///      because the run key includes `(day, scheduled_minutes)`.
    ///    - Ticks every 10 s and uses the latest hot-swapped `CatalogSnapshot` settings.
    pub fn spawn_background_tasks(&self) {
        let state_for_catalog = self.clone();
        tokio::spawn(async move {
            let mut ticker = tokio::time::interval(Duration::from_secs(2));
            loop {
                ticker.tick().await;
                if let Err(e) = state_for_catalog.refresh_catalog_if_needed().await {
                    tracing::warn!("catalog version poll failed: {e}");
                }
            }
        });

        let state_for_sweep = self.clone();
        tokio::spawn(async move {
            let mut ticker = tokio::time::interval(Duration::from_secs(60));
            loop {
                ticker.tick().await;
                if let Err(e) = state_for_sweep.store.release_expired_holds().await {
                    tracing::warn!("expired-hold sweep failed: {e}");
                }
                if let Err(e) = state_for_sweep.store.purge_expired_affinities().await {
                    tracing::warn!("expired-affinity sweep failed: {e}");
                }
            }
        });

        let state_for_sync = self.clone();
        tokio::spawn(async move {
            let mut last_sync: Option<Instant> = None;
            let mut last_daily_key: Option<(i64, u32)> = None;
            let mut ticker = tokio::time::interval(Duration::from_secs(10));
            loop {
                ticker.tick().await;
                let snap = state_for_sync.snapshot().await;
                if !snap.settings.auto_price_sync_enabled {
                    continue;
                }
                let now_unix = unix_now();
                let due = if snap.settings.auto_price_sync_mode == "daily" {
                    let sched_minutes =
                        parse_hhmm_minutes(&snap.settings.auto_price_sync_time).unwrap_or(3 * 60);
                    let Some(current_minutes) = utc_minutes_of_day(now_unix) else {
                        continue;
                    };
                    let day = now_unix.div_euclid(86_400);
                    let key = (day, sched_minutes);
                    if current_minutes >= sched_minutes && last_daily_key != Some(key) {
                        last_daily_key = Some(key);
                        true
                    } else {
                        false
                    }
                } else {
                    let interval = Duration::from_secs(snap.settings.auto_price_sync_interval_sec);
                    match last_sync {
                        None => true,
                        Some(prev) => prev.elapsed() >= interval,
                    }
                };
                if due {
                    last_sync = Some(Instant::now());
                    let _ = sync_all_enabled_providers(
                        &state_for_sync.http,
                        &state_for_sync.store,
                        None,
                    )
                    .await;
                    let _ = state_for_sync.refresh_catalog_if_needed().await;
                }
            }
        });
    }

    /// Authenticates a raw `sk-ost-...` secret using the short-TTL hot cache backed by SQLite.
    pub async fn authenticate_key(
        &self,
        raw_secret: &str,
    ) -> Result<AuthenticatedApiKey, StoreError> {
        let key_hash = sha256_hex(raw_secret.trim());
        let now = Instant::now();
        {
            let cache = self.key_cache.lock().await;
            if let Some(entry) = cache.get(&key_hash)
                && entry.expires_at > now
            {
                return Ok(entry.auth.clone());
            }
        }

        let auth = self.store.authenticate_api_key(raw_secret).await?;
        let mut cache = self.key_cache.lock().await;
        if cache.len() > 50_000 {
            cache.retain(|_, v| v.expires_at > now);
        }
        cache.insert(
            key_hash,
            CachedKeyEntry {
                auth: auth.clone(),
                expires_at: now + KEY_CACHE_TTL,
            },
        );
        Ok(auth)
    }

    /// Checks and increments the per-key requests-per-minute counter. Returns `false` on `429`.
    pub async fn check_rpm_limit(&self, key_id: i64, rpm_limit: Option<i64>) -> bool {
        let Some(limit) = rpm_limit.filter(|&l| l > 0) else {
            return true;
        };
        let minute_epoch = unix_now() / 60;
        let mut map = self.rpm_windows.lock().await;
        let win = map.entry(key_id).or_insert(RpmWindow {
            minute_epoch,
            count: 0,
        });
        if win.minute_epoch != minute_epoch {
            win.minute_epoch = minute_epoch;
            win.count = 0;
        }
        if win.count >= limit {
            return false;
        }
        win.count += 1;
        true
    }

    /// Checks and increments the per-key tokens-per-minute counter using an estimated token count.
    pub async fn check_tpm_limit(
        &self,
        key_id: i64,
        tpm_limit: Option<i64>,
        estimated_tokens: i64,
    ) -> bool {
        let Some(limit) = tpm_limit.filter(|&l| l > 0) else {
            return true;
        };
        let minute_epoch = unix_now() / 60;
        let cost = estimated_tokens.max(1);
        let mut map = self.tpm_windows.lock().await;
        if map.len() > 100_000 {
            map.clear();
        }
        let win = map.entry(key_id).or_insert(RpmWindow {
            minute_epoch,
            count: 0,
        });
        if win.minute_epoch != minute_epoch {
            win.minute_epoch = minute_epoch;
            win.count = 0;
        }
        if win.count + cost > limit {
            return false;
        }
        win.count += cost;
        true
    }

    /// Acquires a concurrency slot for the API key (`max_concurrent`), if configured.
    pub fn acquire_concurrency(
        &self,
        key_id: i64,
        max_concurrent: Option<i64>,
    ) -> Result<Option<ConcurrencyGuard>, ConcurrencyLimitExceeded> {
        let Some(limit) = max_concurrent.filter(|&l| l > 0) else {
            return Ok(None);
        };
        let mut map = self
            .concurrency
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        if map.len() > 100_000 {
            map.clear();
        }
        let active = map.entry(key_id).or_insert(0);
        if *active >= limit as usize {
            return Err(ConcurrencyLimitExceeded);
        }
        *active += 1;
        drop(map);
        Ok(Some(ConcurrencyGuard {
            map: self.concurrency.clone(),
            key_id,
        }))
    }

    pub async fn mark_target_cooldown(&self, provider_model_id: i64) {
        let mut cd = self.cooldowns.lock().await;
        cd.insert(provider_model_id, Instant::now() + COOLDOWN_DURATION);
    }

    async fn is_cooled_down(&self, provider_model_id: i64) -> bool {
        let mut cd = self.cooldowns.lock().await;
        if let Some(&until) = cd.get(&provider_model_id) {
            if Instant::now() < until {
                return true;
            }
            cd.remove(&provider_model_id);
        }
        false
    }

    /// Computes the ordered target list for a request, honoring sticky cache-affinity bindings
    /// and weighted rendezvous hashing (§7.6).
    pub async fn plan_routing(
        &self,
        snap: &CatalogSnapshot,
        model: &CatalogModelRuntime,
        principal_scope: &str,
        fingerprint: Option<&SessionFingerprint>,
    ) -> RoutingPlan {
        if model.targets.is_empty() {
            return RoutingPlan {
                ordered_targets: Vec::new(),
                primary_affinity_status: AffinityStatus::NoAffinity,
                affinity_key: None,
                persist_to_db: false,
            };
        }

        // Partition healthy vs cooled-down targets so healthy ones are always tried first,
        // while cooled-down targets remain available as emergency last-resort fallbacks.
        let mut cooled_ids = Vec::new();
        for t in &model.targets {
            if self.is_cooled_down(t.provider_model_id).await {
                cooled_ids.push(t.provider_model_id);
            }
        }
        let is_healthy = |pm_id: i64| !cooled_ids.contains(&pm_id);

        // Fallback when affinity is disabled or request body had no fingerprintable content.
        let (Some(fp), true) = (fingerprint, snap.settings.affinity_enabled) else {
            let ordered = weighted_random_order(&model.targets, &cooled_ids);
            return RoutingPlan {
                ordered_targets: ordered,
                primary_affinity_status: AffinityStatus::NoAffinity,
                affinity_key: None,
                persist_to_db: false,
            };
        };

        let affinity_key = compute_affinity_key(principal_scope, model.id, fp);
        let persist_to_db = fp.should_persist_to_db();
        let now = unix_now();

        // Check hot in-memory affinity map first, then durable SQLite table if applicable.
        let mut bound_pm_id: Option<i64> = None;
        let mut saw_expired = false;
        {
            let mut map = self.affinities.lock().await;
            if let Some(entry) = map.get(&affinity_key) {
                if entry.expires_at_unix > now {
                    bound_pm_id = Some(entry.provider_model_id);
                } else {
                    saw_expired = true;
                    map.remove(&affinity_key);
                }
            }
        }

        if bound_pm_id.is_none()
            && persist_to_db
            && let Ok(Some(db_bind)) = self.store.get_affinity_binding(&affinity_key, now).await
        {
            bound_pm_id = Some(db_bind.provider_model_id);
        }

        // Build deterministic weighted rendezvous ranking over all eligible targets.
        let weighted_inputs: Vec<WeightedTarget> = model
            .targets
            .iter()
            .map(|t| WeightedTarget {
                provider_model_id: t.provider_model_id,
                weight: t.weight,
                priority: t.priority,
            })
            .collect();
        let hrw_ids = rendezvous_target_order(&affinity_key, &weighted_inputs);

        let target_by_pm = |pm_id: i64| -> Option<CatalogTargetRuntime> {
            model
                .targets
                .iter()
                .find(|t| t.provider_model_id == pm_id)
                .cloned()
        };

        let mut primary_status = if saw_expired {
            AffinityStatus::Expired
        } else {
            AffinityStatus::New
        };

        let mut ordered_healthy = Vec::with_capacity(model.targets.len());
        let mut ordered_cooled = Vec::new();

        // If an active binding exists and its target is still enabled & healthy, pin it first!
        if let Some(pinned_pm) = bound_pm_id
            && is_healthy(pinned_pm)
            && let Some(pinned_target) = target_by_pm(pinned_pm)
        {
            primary_status = AffinityStatus::Hit;
            ordered_healthy.push(pinned_target);
        }

        for pm_id in hrw_ids {
            if ordered_healthy.iter().any(|t| t.provider_model_id == pm_id) {
                continue;
            }
            if let Some(t) = target_by_pm(pm_id) {
                if is_healthy(pm_id) {
                    ordered_healthy.push(t);
                } else {
                    ordered_cooled.push(t);
                }
            }
        }
        ordered_healthy.extend(ordered_cooled);

        RoutingPlan {
            ordered_targets: ordered_healthy,
            primary_affinity_status: primary_status,
            affinity_key: Some(affinity_key),
            persist_to_db,
        }
    }

    /// Records or renews a conversation's sticky target binding after a successful upstream response (§7.6).
    #[allow(clippy::too_many_arguments)]
    pub async fn commit_affinity_binding(
        &self,
        affinity_key: &str,
        api_key_id: Option<i64>,
        model_id: i64,
        provider_model_id: i64,
        status: AffinityStatus,
        ttl_sec: i64,
        persist_to_db: bool,
    ) {
        let now = unix_now();
        let expires_at_unix = now + ttl_sec.max(60);
        let mut should_write_db = persist_to_db;

        {
            let mut map = self.affinities.lock().await;
            if map.len() >= MAX_HOT_AFFINITIES {
                map.retain(|_, v| v.expires_at_unix > now);
            }
            if let Some(existing) = map.get_mut(affinity_key) {
                let target_changed = existing.provider_model_id != provider_model_id;
                existing.provider_model_id = provider_model_id;
                existing.expires_at_unix = expires_at_unix;
                // Throttle DB renewal writes on `Hit` to at most once per 60s (§7.6).
                if persist_to_db && !target_changed && (now - existing.last_db_sync_unix) < 60 {
                    should_write_db = false;
                } else if should_write_db {
                    existing.last_db_sync_unix = now;
                }
            } else {
                map.insert(
                    affinity_key.to_string(),
                    HotAffinityEntry {
                        provider_model_id,
                        expires_at_unix,
                        last_db_sync_unix: if should_write_db { now } else { 0 },
                    },
                );
            }
        }

        if should_write_db {
            let source = match status {
                AffinityStatus::Fallback => "fallback",
                _ => "new",
            };
            if let Err(e) = self
                .store
                .upsert_affinity_binding(
                    affinity_key,
                    api_key_id,
                    model_id,
                    provider_model_id,
                    source,
                    ttl_sec,
                )
                .await
            {
                tracing::warn!("failed to persist routing_affinities row: {e}");
            }
        }
    }
}

/// Weighted random permutation (without replacement) used only when affinity is disabled or
/// a request carries no session/content fingerprint.
fn weighted_random_order(
    targets: &[CatalogTargetRuntime],
    cooled_ids: &[i64],
) -> Vec<CatalogTargetRuntime> {
    let mut healthy: Vec<CatalogTargetRuntime> = targets
        .iter()
        .filter(|t| !cooled_ids.contains(&t.provider_model_id))
        .cloned()
        .collect();
    let mut cooled: Vec<CatalogTargetRuntime> = targets
        .iter()
        .filter(|t| cooled_ids.contains(&t.provider_model_id))
        .cloned()
        .collect();

    let mut ordered = weighted_shuffle(&mut healthy);
    ordered.extend(weighted_shuffle(&mut cooled));
    ordered
}

fn weighted_shuffle(pool: &mut Vec<CatalogTargetRuntime>) -> Vec<CatalogTargetRuntime> {
    let mut out = Vec::with_capacity(pool.len());
    let mut rng = rand::thread_rng();
    while !pool.is_empty() {
        let total_w: u32 = pool.iter().map(|t| t.weight.max(1)).sum();
        let mut pick = rng.gen_range(0..total_w);
        let mut chosen_idx = 0;
        for (i, t) in pool.iter().enumerate() {
            let w = t.weight.max(1);
            if pick < w {
                chosen_idx = i;
                break;
            }
            pick -= w;
        }
        out.push(pool.remove(chosen_idx));
    }
    out
}

/// Parses a UTC `HH:MM` schedule string into minutes since midnight.
fn parse_hhmm_minutes(s: &str) -> Option<u32> {
    let (h, m) = s.trim().split_once(':')?;
    let h: u32 = h.parse().ok()?;
    let m: u32 = m.parse().ok()?;
    if h > 23 || m > 59 {
        return None;
    }
    Some(h * 60 + m)
}

/// Returns UTC minutes since midnight for a unix timestamp.
fn utc_minutes_of_day(unix_secs: i64) -> Option<u32> {
    if unix_secs < 0 {
        return None;
    }
    Some(((unix_secs % 86_400) / 60) as u32)
}

#[cfg(test)]
mod tests {
    use super::*;
    use ostium_store::crypto::EncryptionKey;

    async fn test_state() -> GatewayState {
        let enc = EncryptionKey::from_secret_str("state-test-key").unwrap();
        let store = OstiumStore::connect("sqlite::memory:", enc).await.unwrap();
        GatewayState::new(store).await.unwrap()
    }

    #[tokio::test]
    async fn enforces_tpm_rpm_and_concurrency_limits() {
        let state = test_state().await;

        // No limits configured => always allowed.
        assert!(state.check_tpm_limit(1, None, 1_000).await);
        assert!(state.check_rpm_limit(1, None).await);

        // TPM: 1-token budget rejects any estimated prompt usage.
        assert!(!state.check_tpm_limit(2, Some(1), 100).await);
        // TPM: a 500-token budget allows five 100-token requests per minute, rejects the sixth.
        for _ in 0..5 {
            assert!(state.check_tpm_limit(3, Some(500), 100).await);
        }
        assert!(!state.check_tpm_limit(3, Some(500), 100).await);

        // RPM: limit of 1 allows one request per minute window.
        assert!(state.check_rpm_limit(4, Some(1)).await);
        assert!(!state.check_rpm_limit(4, Some(1)).await);

        // max_concurrent: one guard at a time; dropping releases the slot.
        let guard = state.acquire_concurrency(5, Some(1)).unwrap();
        assert!(guard.is_some());
        assert!(state.acquire_concurrency(5, Some(1)).is_err());
        drop(guard);
        assert!(state.acquire_concurrency(5, Some(1)).unwrap().is_some());
    }

    #[test]
    fn parses_daily_sync_schedule_times() {
        assert_eq!(parse_hhmm_minutes("00:00"), Some(0));
        assert_eq!(parse_hhmm_minutes("03:15"), Some(195));
        assert_eq!(parse_hhmm_minutes("23:59"), Some(1439));
        assert_eq!(parse_hhmm_minutes("24:00"), None);
        assert_eq!(parse_hhmm_minutes("12:60"), None);
        assert_eq!(parse_hhmm_minutes("bad"), None);
        // Unix 0 => 00:00 UTC; 3600 => 01:00 UTC.
        assert_eq!(utc_minutes_of_day(0), Some(0));
        assert_eq!(utc_minutes_of_day(3600), Some(60));
    }
}
