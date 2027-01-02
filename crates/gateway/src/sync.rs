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

use futures_util::StreamExt;

use ostium_core::pricing::parse_upstream_models_payload;
use ostium_store::OstiumStore;
use ostium_store::models::PriceSyncReport;
use reqwest::Client;
use serde_json::Value;
use thiserror::Error;

use crate::url_policy::{ensure_upstream_allowed, validate_http_url};

const MAX_SYNC_RESPONSE_BYTES: usize = 5 * 1024 * 1024;

#[derive(Debug, Error)]
pub enum SyncError {
    #[error("store error: {0}")]
    Store(#[from] ostium_store::StoreError),
    #[error("HTTP transport error calling upstream /models: {0}")]
    Http(#[from] reqwest::Error),
    #[error("invalid upstream URL: {0}")]
    UrlPolicy(String),
    #[error("upstream returned HTTP {status}")]
    UpstreamStatus { status: u16 },
    #[error("upstream returned invalid JSON on /models")]
    InvalidJson,
    #[error("upstream response exceeded size limit")]
    ResponseTooLarge,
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
    let parsed_url =
        validate_http_url(&url, "provider /models URL").map_err(SyncError::UrlPolicy)?;
    ensure_upstream_allowed(&parsed_url)
        .await
        .map_err(SyncError::UrlPolicy)?;
    let client = http
        .get(parsed_url)
        .timeout(Duration::from_millis(
            (provider.timeout_ms.clamp(2_000, 60_000)) as u64,
        ))
        .header("Accept", "application/json");
    let mut req = client;
    if !api_key.is_empty() {
        req = req.bearer_auth(&api_key);
    }
    if let Some(extra) = &provider.extra_headers {
        for (k, v) in extra {
            let key_lower = k.trim().to_ascii_lowercase();
            if key_lower.is_empty()
                || key_lower
                    .chars()
                    .any(|c| c == ':' || c == '\r' || c == '\n' || c == ' ')
                || v.contains('\r')
                || v.contains('\n')
                || matches!(
                    key_lower.as_str(),
                    "host" | "content-length" | "transfer-encoding" | "connection"
                )
            {
                continue;
            }
            req = req.header(k, v);
        }
    }

    let resp = req.send().await?;
    let status = resp.status();
    if let Some(len) = resp.content_length()
        && len as usize > MAX_SYNC_RESPONSE_BYTES
    {
        return Err(SyncError::ResponseTooLarge);
    }
    let mut stream = resp.bytes_stream();
    let mut bytes = Vec::new();
    while let Some(chunk) = stream.next().await {
        let chunk = chunk?;
        if bytes.len() + chunk.len() > MAX_SYNC_RESPONSE_BYTES {
            return Err(SyncError::ResponseTooLarge);
        }
        bytes.extend_from_slice(&chunk);
    }

    if !status.is_success() {
        return Err(SyncError::UpstreamStatus {
            status: status.as_u16(),
        });
    }

    let payload: Value = serde_json::from_slice(&bytes).map_err(|_| SyncError::InvalidJson)?;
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
                    provider_id = p.id,
                    models_seen = rep.upstream_models_seen,
                    costs_synced = rep.costs_synced,
                    models_repriced = rep.reprice.models_repriced,
                    "completed upstream provider price sync"
                );
            }
            Err(err) => {
                tracing::warn!(provider_id = p.id, error = %err, "upstream provider price sync failed");
            }
        }
        results.push(res);
    }
    results
}
