//! Upstream `/models` price fetcher and periodic auto-markup synchronization worker (§6.8, §7.5).
//!
//! # Architecture notes for future agents
//! - Both `ostium-gateway` (periodic background sync when `settings.auto_price_sync_enabled = true`)
//!   and `ostium-web` (on-demand Admin "Sync & Reprice Now" actions) use the exact same sync flow:
//!   1. Decrypt the provider's API key via `OstiumStore::get_provider_with_secret`.
//!   2. Issue `GET {provider.base_url}/models` with `Authorization: Bearer <key>` and any
//!      configured `extra_headers`.
//!   3. Parse the JSON response with `ostium_core::pricing::parse_upstream_models_payload`, which
//!      normalizes RedPill/OpenRouter/Relace `pricing.*`, `pricing_per_million.*`, and LiteLLM
//!      `*_cost_per_token` fields into integer nano-USD `TokenRates`.
//!   4. Persist via `OstiumStore::sync_provider_models_and_reprice`, which preserves manual cost
//!      overrides (`cost_source = 'manual'`) unless `force_overwrite_manual` is requested, and
//!      recomputes selling prices for all `models.auto_markup_enabled = 1` models using basis-point
//!      integer math (`markup_bps`).

use std::time::Duration;

use ostium_core::pricing::parse_upstream_models_payload;
use ostium_store::OstiumStore;
use ostium_store::models::PriceSyncReport;
use reqwest::Client;
use serde_json::Value;
use thiserror::Error;

#[derive(Debug, Error)]
pub enum SyncError {
    #[error("store error: {0}")]
    Store(#[from] ostium_store::StoreError),
    #[error("HTTP transport error calling upstream /models: {0}")]
    Http(#[from] reqwest::Error),
    #[error("upstream {provider_slug} returned HTTP {status}: {body_preview}")]
    UpstreamStatus {
        provider_slug: String,
        status: u16,
        body_preview: String,
    },
    #[error("upstream {0} returned invalid JSON on /models: {1}")]
    InvalidJson(String, String),
}

/// Fetches `GET {provider.base_url}/models` for a single provider, imports/updates its
/// `provider_models` costs, and triggers automatic percentage-markup repricing on any
/// public models targeting this provider (§6.8).
pub async fn sync_provider_prices_via_http(
    http: &Client,
    store: &OstiumStore,
    provider_id: i64,
    force_overwrite_manual: bool,
    actor_staff_id: Option<i64>,
) -> Result<PriceSyncReport, SyncError> {
    let (provider, api_key) = store.get_provider_with_secret(provider_id).await?;
    let url = format!("{}/models", provider.base_url.trim_end_matches('/'));

    let mut req = http
        .get(&url)
        .timeout(Duration::from_millis(
            (provider.timeout_ms.clamp(2_000, 60_000)) as u64,
        ))
        .header("Accept", "application/json");

    if !api_key.is_empty() {
        req = req.bearer_auth(&api_key);
    }
    if let Some(extra) = &provider.extra_headers {
        for (k, v) in extra {
            req = req.header(k, v);
        }
    }

    let resp = req.send().await?;
    let status = resp.status();
    let bytes = resp.bytes().await?;

    if !status.is_success() {
        let preview = String::from_utf8_lossy(&bytes[..bytes.len().min(240)]).to_string();
        return Err(SyncError::UpstreamStatus {
            provider_slug: provider.slug,
            status: status.as_u16(),
            body_preview: preview,
        });
    }

    let payload: Value = serde_json::from_slice(&bytes)
        .map_err(|e| SyncError::InvalidJson(provider.slug.clone(), e.to_string()))?;
    let upstream_models = parse_upstream_models_payload(&payload);

    let report = store
        .sync_provider_models_and_reprice(
            provider.id,
            &upstream_models,
            force_overwrite_manual,
            actor_staff_id,
        )
        .await?;

    Ok(report)
}

/// Syncs all currently enabled providers sequentially and returns their `PriceSyncReport`s.
///
/// Individual provider errors are logged and skipped so one temporarily unreachable upstream
/// does not block price updates from healthy upstreams.
pub async fn sync_all_enabled_providers(
    http: &Client,
    store: &OstiumStore,
    actor_staff_id: Option<i64>,
) -> Vec<Result<PriceSyncReport, SyncError>> {
    let providers = match store.list_providers().await {
        Ok(list) => list,
        Err(e) => {
            tracing::error!("auto-price-sync failed to list providers: {e}");
            return Vec::new();
        }
    };

    let mut results = Vec::new();
    for p in providers.into_iter().filter(|p| p.enabled) {
        let res = sync_provider_prices_via_http(http, store, p.id, false, actor_staff_id).await;
        match &res {
            Ok(rep) => {
                tracing::info!(
                    provider = %rep.provider_slug,
                    models_seen = rep.upstream_models_seen,
                    costs_synced = rep.costs_synced,
                    models_repriced = rep.reprice.models_repriced,
                    "completed upstream provider price sync"
                );
            }
            Err(err) => {
                tracing::warn!(provider = %p.slug, error = %err, "upstream provider price sync failed");
            }
        }
        results.push(res);
    }
    results
}
