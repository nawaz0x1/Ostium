//! Axum HTTP handlers for the public data-plane gateway (`api.<domain>`):
//! - `GET /health`
//! - `GET /v1/models` and `GET /v1/models/{*slug}` (RedPill-style priced catalog + `ETag` / `304`, §3.1)
//! - `POST /v1/chat/completions` (OpenAI JSON + SSE streaming pass-through with keep-alives,
//!   cache-affinity sticky routing, failover before first byte, and shadow/live settlement, §7.1)
//! - `POST /v1/messages` and `POST /v1/messages/count_tokens` (Anthropic Messages compatibility,
//!   translated through the same shared `proxy_chat` pipeline and `ApiFormat` response layer, §7.2).
//!
//! # Request pipeline (`proxy_chat`, numbered inline)
//! auth → RPM/TPM/max-concurrent limits → JSON validation → model allowlist/spend cap → catalog
//! snapshot lookup → live balance hold clamp (if shadow billing off) → session fingerprint +
//! affinity routing → ordered target attempts with pre-first-byte failover/cooldown → response
//! (OpenAI pass-through or Anthropic translation) → usage parsing/settlement → `usage_events`.
//!
//! Security: public errors/responses never contain upstream provider slugs, URLs, costs or margins.
//! No prompt/completion content is logged or persisted. Only token counts, rate snapshots, latency,
//! status, and keyed affinity hashes are stored.

use std::convert::Infallible;
use std::time::{Duration, Instant};

use axum::Router;
use axum::body::{Body, Bytes};
use axum::extract::{DefaultBodyLimit, Path, State};
use axum::http::{HeaderMap, HeaderValue, StatusCode, header};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use futures_util::StreamExt;
use ostium_core::affinity::{AffinityStatus, extract_session_fingerprint};
use ostium_core::anthropic::{
    AnthropicSseTranslator, anthropic_to_openai, estimate_anthropic_input_tokens,
    openai_to_anthropic,
};
use ostium_core::catalog::{PublicModelsListResponse, compute_models_etag};
use ostium_core::pricing::{
    HoldConfig, PricingError, SettlementQuote, compute_settlement, plan_hold,
};
use ostium_core::usage::{
    SseUsageAccumulator, estimate_prompt_tokens_for_hold, extract_openai_response_usage,
};
use ostium_store::StoreError;
use ostium_store::crypto::generate_request_id;
use ostium_store::models::{AuthenticatedApiKey, CatalogModelRuntime, UsageEventInput};
use ostium_store::unix_now;
use serde_json::{Value, json};
use tokio::sync::mpsc;
use tokio_stream::wrappers::ReceiverStream;

use crate::state::GatewayState;
use crate::url_policy::{ensure_upstream_allowed, validate_http_url};

const MAX_UPSTREAM_JSON_BYTES: usize = 32 * 1024 * 1024;

/// Reads an upstream JSON response with a hard size cap (prevents OOM from hostile upstreams).
async fn read_limited_body(resp: reqwest::Response, max_bytes: usize) -> Result<Bytes, ()> {
    if let Some(len) = resp.content_length()
        && len > max_bytes as u64
    {
        return Err(());
    }
    let mut stream = resp.bytes_stream();
    let mut buf: Vec<u8> = Vec::new();
    while let Some(chunk) = stream.next().await {
        let chunk = chunk.map_err(|_| ())?;
        if buf.len().saturating_add(chunk.len()) > max_bytes {
            return Err(());
        }
        buf.extend_from_slice(&chunk);
    }
    Ok(Bytes::from(buf))
}

fn settlement_or_hold(
    usage: &ostium_core::usage::BillableUsage,
    sell: &ostium_core::pricing::TokenRates,
    cost: &ostium_core::pricing::TokenRates,
    fallback_charge_nano: i64,
) -> SettlementQuote {
    match compute_settlement(usage, sell, cost) {
        Ok(q) => q,
        Err(e) => {
            tracing::error!("settlement computation overflow/error: {e}; billing reserved hold");
            SettlementQuote {
                charge_nano: fallback_charge_nano,
                cost_nano: 0,
                margin_nano: fallback_charge_nano,
            }
        }
    }
}

/// Builds the complete data-plane Axum `Router` with an 8 MB body limit (§8).
pub fn build_gateway_router(state: GatewayState) -> Router {
    Router::new()
        .route("/health", get(handle_health))
        .route("/v1/models", get(handle_list_models))
        .route("/v1/models/{*slug}", get(handle_retrieve_model))
        .route("/v1/chat/completions", post(handle_chat_completions))
        .route("/v1/messages", post(handle_messages))
        .route("/v1/messages/count_tokens", post(handle_count_tokens))
        .layer(DefaultBodyLimit::max(8 * 1024 * 1024))
        .with_state(state)
}

/// Wire format of the response returned to the client.
///
/// Both formats share the same auth/routing/failover/metering pipeline; only request translation
/// (Anthropic → OpenAI) and response translation (OpenAI → Anthropic, JSON + SSE) differ.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ApiFormat {
    OpenAi,
    Anthropic,
}

impl ApiFormat {
    fn endpoint(self) -> &'static str {
        match self {
            ApiFormat::OpenAi => "/v1/chat/completions",
            ApiFormat::Anthropic => "/v1/messages",
        }
    }
}

fn anthropic_error_type_for_status(status: StatusCode) -> &'static str {
    match status.as_u16() {
        400 => "invalid_request_error",
        401 => "authentication_error",
        402 => "invalid_request_error",
        403 => "permission_error",
        404 => "not_found_error",
        413 => "request_too_large",
        429 => "rate_limit_error",
        529 => "overloaded_error",
        s if s >= 500 => "api_error",
        _ => "invalid_request_error",
    }
}

/// Formats an OpenAI-compatible JSON error response (`{"error":{"message","type","code"}}`).
fn openai_error_response(
    status: StatusCode,
    err_type: &str,
    code: &str,
    message: &str,
    request_id: Option<&str>,
) -> Response {
    api_error_response(
        ApiFormat::OpenAi,
        status,
        err_type,
        code,
        message,
        request_id,
    )
}

/// Formats a format-aware error response (OpenAI or Anthropic error envelope).
fn api_error_response(
    format: ApiFormat,
    status: StatusCode,
    err_type: &str,
    code: &str,
    message: &str,
    request_id: Option<&str>,
) -> Response {
    let body = match format {
        ApiFormat::OpenAi => json!({
            "error": {
                "message": message,
                "type": err_type,
                "code": code,
            }
        }),
        ApiFormat::Anthropic => json!({
            "type": "error",
            "error": {
                "type": anthropic_error_type_for_status(status),
                "message": message,
            }
        }),
    };
    let mut resp = (status, axum::Json(body)).into_response();
    if let Some(req_id) = request_id
        && let Ok(val) = HeaderValue::from_str(req_id)
    {
        resp.headers_mut().insert("X-Ostium-Request-Id", val);
    }
    resp
}

/// Extracts `sk-ost-...` from `Authorization: Bearer ...` or `x-api-key`.
fn extract_api_key_header(headers: &HeaderMap) -> Option<&str> {
    if let Some(auth) = headers
        .get(header::AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
    {
        let trimmed = auth.trim();
        if trimmed.len() > 7 && trimmed[..7].eq_ignore_ascii_case("bearer ") {
            let tok = trimmed[7..].trim();
            if !tok.is_empty() {
                return Some(tok);
            }
        }
    }
    headers
        .get("x-api-key")
        .and_then(|v| v.to_str().ok())
        .map(str::trim)
        .filter(|s| !s.is_empty())
}

fn store_auth_err_to_response(format: ApiFormat, err: StoreError, request_id: &str) -> Response {
    match err {
        StoreError::Unauthorized(msg) => api_error_response(
            format,
            StatusCode::UNAUTHORIZED,
            "authentication_error",
            "invalid_api_key",
            &msg,
            Some(request_id),
        ),
        StoreError::Forbidden(msg) => api_error_response(
            format,
            StatusCode::FORBIDDEN,
            "permission_error",
            "key_disabled",
            &msg,
            Some(request_id),
        ),
        other => {
            tracing::error!("store error during auth: {other}");
            api_error_response(
                format,
                StatusCode::INTERNAL_SERVER_ERROR,
                "server_error",
                "internal_error",
                "internal authentication error",
                Some(request_id),
            )
        }
    }
}

async fn handle_health(State(state): State<GatewayState>) -> impl IntoResponse {
    let snap = state.snapshot().await;
    axum::Json(json!({
        "status": "ok",
        "service": "ostium-gateway",
        "version": env!("CARGO_PKG_VERSION"),
        "catalog_version": snap.settings.catalog_version,
        "models_enabled": snap.public_list.data.len(),
    }))
}

/// True when the API key's authenticated user may call this model (visibility + staff override).
fn user_can_access_model(model: &CatalogModelRuntime, auth: &AuthenticatedApiKey) -> bool {
    model.visibility == "public" || auth.is_staff || model.allowed_user_ids.contains(&auth.user_id)
}

/// True when the key may see/call the model in the filtered `/v1/models` catalog.
fn key_can_see_model(model: &CatalogModelRuntime, auth: &AuthenticatedApiKey) -> bool {
    if let Some(allowed) = &auth.allowed_models
        && !allowed.iter().any(|m| m == &model.slug)
    {
        return false;
    }
    user_can_access_model(model, auth)
}

/// Builds a filtered public catalog object + ETag for an authenticated API key.
fn authenticated_catalog(
    snap: &ostium_store::models::CatalogSnapshot,
    auth: &AuthenticatedApiKey,
) -> (String, String) {
    let objects: Vec<_> = snap
        .ordered_models
        .iter()
        .filter(|m| key_can_see_model(m, auth))
        .map(|m| m.public_object.clone())
        .collect();
    let list = PublicModelsListResponse::new(objects);
    let json =
        serde_json::to_string(&list).unwrap_or_else(|_| "{\"object\":\"list\",\"data\":[]}".into());
    let etag = compute_models_etag(snap.settings.catalog_version, json.as_bytes());
    (json, etag)
}

/// `GET /v1/models` — RedPill-style priced public catalog (§3.1).
///
/// Works without an API key by default (`settings.public_models_endpoint = true`), honors
/// `If-None-Match` -> `304 Not Modified`, and never reveals upstream providers, costs, or margins.
/// With an API key, filters out restricted models the user is not allowed to access and models
/// excluded by the key's `allowed_model_ids` list.
async fn handle_list_models(State(state): State<GatewayState>, headers: HeaderMap) -> Response {
    let request_id = generate_request_id();
    let snap = state
        .refresh_catalog_if_needed()
        .await
        .unwrap_or(state.snapshot().await);

    let auth_key = match extract_api_key_header(&headers) {
        Some(raw_key) => match state.authenticate_key(raw_key).await {
            Ok(k) => Some(k),
            Err(e) => return store_auth_err_to_response(ApiFormat::OpenAi, e, &request_id),
        },
        None => {
            if !snap.settings.public_models_endpoint {
                return openai_error_response(
                    StatusCode::UNAUTHORIZED,
                    "authentication_error",
                    "missing_api_key",
                    "API key required in Authorization: Bearer header",
                    Some(&request_id),
                );
            }
            None
        }
    };

    let (body, etag, private_cache) = if let Some(auth) = &auth_key {
        let (json, etag) = authenticated_catalog(&snap, auth);
        (json, etag, true)
    } else {
        (
            snap.public_list_json.clone(),
            snap.public_etag.clone(),
            false,
        )
    };

    if let Some(inm) = headers
        .get(header::IF_NONE_MATCH)
        .and_then(|v| v.to_str().ok())
        && inm
            .split(',')
            .any(|tag| tag.trim() == etag || tag.trim() == "*")
    {
        let mut resp = StatusCode::NOT_MODIFIED.into_response();
        insert_models_cache_headers(resp.headers_mut(), &etag, &request_id, private_cache);
        return resp;
    }

    let mut resp = (
        StatusCode::OK,
        [(header::CONTENT_TYPE, "application/json")],
        body,
    )
        .into_response();
    insert_models_cache_headers(resp.headers_mut(), &etag, &request_id, private_cache);
    resp
}

/// `GET /v1/models/{*slug}` — OpenAI `models.retrieve`-compatible single model endpoint (§3.1).
async fn handle_retrieve_model(
    State(state): State<GatewayState>,
    Path(slug): Path<String>,
    headers: HeaderMap,
) -> Response {
    let request_id = generate_request_id();
    let slug = slug.trim_start_matches('/');
    let snap = state
        .refresh_catalog_if_needed()
        .await
        .unwrap_or(state.snapshot().await);

    let auth_key = match extract_api_key_header(&headers) {
        Some(raw_key) => match state.authenticate_key(raw_key).await {
            Ok(k) => Some(k),
            Err(e) => return store_auth_err_to_response(ApiFormat::OpenAi, e, &request_id),
        },
        None => {
            if !snap.settings.public_models_endpoint {
                return openai_error_response(
                    StatusCode::UNAUTHORIZED,
                    "authentication_error",
                    "missing_api_key",
                    "API key required in Authorization: Bearer header",
                    Some(&request_id),
                );
            }
            None
        }
    };

    let Some(model) = snap.models_by_slug.get(slug) else {
        return openai_error_response(
            StatusCode::NOT_FOUND,
            "invalid_request_error",
            "model_not_found",
            &format!("model '{slug}' does not exist or is disabled"),
            Some(&request_id),
        );
    };
    let allowed = match &auth_key {
        Some(auth) => key_can_see_model(model, auth),
        None => model.visibility == "public",
    };
    if !allowed {
        return openai_error_response(
            StatusCode::NOT_FOUND,
            "invalid_request_error",
            "model_not_found",
            &format!("model '{slug}' does not exist or is disabled"),
            Some(&request_id),
        );
    }

    let private_cache = auth_key.is_some() || model.visibility != "public";
    let etag = if model.visibility == "public" {
        snap.public_etag.clone()
    } else {
        let bytes = serde_json::to_vec(&model.public_object).unwrap_or_default();
        compute_models_etag(snap.settings.catalog_version, &bytes)
    };

    if let Some(inm) = headers
        .get(header::IF_NONE_MATCH)
        .and_then(|v| v.to_str().ok())
        && inm.split(',').any(|tag| tag.trim() == etag)
    {
        let mut resp = StatusCode::NOT_MODIFIED.into_response();
        insert_models_cache_headers(resp.headers_mut(), &etag, &request_id, private_cache);
        return resp;
    }

    let mut resp = (StatusCode::OK, axum::Json(&model.public_object)).into_response();
    insert_models_cache_headers(resp.headers_mut(), &etag, &request_id, private_cache);
    resp
}

fn insert_models_cache_headers(
    headers: &mut HeaderMap,
    etag: &str,
    request_id: &str,
    private_cache: bool,
) {
    if let Ok(v) = HeaderValue::from_str(etag) {
        headers.insert(header::ETAG, v);
    }
    headers.insert(
        header::CACHE_CONTROL,
        HeaderValue::from_static(if private_cache {
            "private, max-age=60"
        } else {
            "public, max-age=60"
        }),
    );
    if let Ok(v) = HeaderValue::from_str(request_id) {
        headers.insert("X-Ostium-Request-Id", v);
    }
}

/// Returns `true` when an upstream HTTP status code is eligible for pre-first-byte failover (§7.1).
fn is_retryable_upstream_status(status: u16) -> bool {
    matches!(status, 401 | 402 | 403 | 404 | 408 | 409 | 425 | 429) || (500..=599).contains(&status)
}

/// Returns `true` when a failed upstream status should put the target into temporary cooldown.
fn should_cooldown_on_status(status: u16) -> bool {
    status == 429 || (500..=599).contains(&status)
}

/// `POST /v1/chat/completions` — OpenAI chat completions proxy.
async fn handle_chat_completions(
    State(state): State<GatewayState>,
    headers: HeaderMap,
    raw_body: Bytes,
) -> Response {
    proxy_chat(state, headers, raw_body, ApiFormat::OpenAi).await
}

/// `POST /v1/messages` — Anthropic Messages compatibility endpoint (§7.2).
///
/// Translates the Anthropic request into an OpenAI chat-completions body and rejects malformed
/// requests with Anthropic-shaped errors; response translation happens inside [`proxy_chat`].
async fn handle_messages(
    State(state): State<GatewayState>,
    headers: HeaderMap,
    raw_body: Bytes,
) -> Response {
    let request_id = generate_request_id();
    let body_json: Value = match serde_json::from_slice::<Value>(&raw_body) {
        Ok(v) if v.is_object() => v,
        _ => {
            return api_error_response(
                ApiFormat::Anthropic,
                StatusCode::BAD_REQUEST,
                "invalid_request_error",
                "invalid_json",
                "Request body must be a valid JSON object",
                Some(&request_id),
            );
        }
    };
    let Some(model_slug) = body_json
        .get("model")
        .and_then(|v| v.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToOwned::to_owned)
    else {
        return api_error_response(
            ApiFormat::Anthropic,
            StatusCode::BAD_REQUEST,
            "invalid_request_error",
            "missing_model",
            "Field 'model' is required",
            Some(&request_id),
        );
    };
    let is_stream = body_json
        .get("stream")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let translated = match anthropic_to_openai(&body_json, &model_slug, is_stream) {
        Ok(v) => v,
        Err(msg) => {
            return api_error_response(
                ApiFormat::Anthropic,
                StatusCode::BAD_REQUEST,
                "invalid_request_error",
                "invalid_request",
                &msg,
                Some(&request_id),
            );
        }
    };
    let translated_bytes = match serde_json::to_vec(&translated) {
        Ok(b) => Bytes::from(b),
        Err(_) => {
            return api_error_response(
                ApiFormat::Anthropic,
                StatusCode::BAD_REQUEST,
                "invalid_request_error",
                "invalid_request",
                "Unable to encode translated request",
                Some(&request_id),
            );
        }
    };
    proxy_chat(state, headers, translated_bytes, ApiFormat::Anthropic).await
}

/// `POST /v1/messages/count_tokens` — free input-token estimate (no upstream call, no balance hold).
async fn handle_count_tokens(
    State(state): State<GatewayState>,
    headers: HeaderMap,
    raw_body: Bytes,
) -> Response {
    let request_id = generate_request_id();
    let Some(raw_key) = extract_api_key_header(&headers) else {
        return api_error_response(
            ApiFormat::Anthropic,
            StatusCode::UNAUTHORIZED,
            "authentication_error",
            "missing_api_key",
            "Missing API key in x-api-key or Authorization: Bearer header",
            Some(&request_id),
        );
    };
    if let Err(e) = state.authenticate_key(raw_key).await {
        return store_auth_err_to_response(ApiFormat::Anthropic, e, &request_id);
    }
    let body_json: Value = match serde_json::from_slice::<Value>(&raw_body) {
        Ok(v) if v.is_object() => v,
        _ => {
            return api_error_response(
                ApiFormat::Anthropic,
                StatusCode::BAD_REQUEST,
                "invalid_request_error",
                "invalid_json",
                "Request body must be a valid JSON object",
                Some(&request_id),
            );
        }
    };
    if let Err(msg) = anthropic_to_openai(&body_json, "count-only", false) {
        return api_error_response(
            ApiFormat::Anthropic,
            StatusCode::BAD_REQUEST,
            "invalid_request_error",
            "invalid_request",
            &msg,
            Some(&request_id),
        );
    }
    let input_tokens = estimate_anthropic_input_tokens(&body_json);
    let mut resp = (
        StatusCode::OK,
        axum::Json(json!({ "input_tokens": input_tokens })),
    )
        .into_response();
    if let Ok(v) = HeaderValue::from_str(&request_id) {
        resp.headers_mut().insert("X-Ostium-Request-Id", v);
    }
    resp
}

/// Shared proxy pipeline for both OpenAI `/v1/chat/completions` and Anthropic `/v1/messages`.
///
/// Expects an OpenAI-format request body (Anthropic requests are translated before calling this).
/// Handles auth, per-key limits, catalog lookup, live balance hold clamping, affinity routing,
/// pre-first-byte failover, streaming translation/keep-alives, and usage metering.
async fn proxy_chat(
    state: GatewayState,
    headers: HeaderMap,
    raw_body: Bytes,
    format: ApiFormat,
) -> Response {
    let started_instant = Instant::now();
    let created_at = unix_now();
    let request_id = generate_request_id();
    let endpoint_path = format.endpoint();

    // 1. Authenticate API key
    let Some(raw_key) = extract_api_key_header(&headers) else {
        return api_error_response(
            format,
            StatusCode::UNAUTHORIZED,
            "authentication_error",
            "missing_api_key",
            "Missing API key in Authorization: Bearer header",
            Some(&request_id),
        );
    };
    let auth_key = match state.authenticate_key(raw_key).await {
        Ok(k) => k,
        Err(e) => return store_auth_err_to_response(format, e, &request_id),
    };
    let snap = state
        .refresh_catalog_if_needed()
        .await
        .unwrap_or(state.snapshot().await);

    // 2. Per-key RPM / TPM / concurrency limits (key override → global default → unlimited)
    let (rpm_limit, tpm_limit, max_concurrent) = if snap.settings.rate_limits_enabled {
        (
            auth_key.rpm_limit.or(snap.settings.default_rpm_limit),
            auth_key.tpm_limit.or(snap.settings.default_tpm_limit),
            auth_key
                .max_concurrent
                .or(snap.settings.default_max_concurrent),
        )
    } else {
        (None, None, None)
    };
    if !state.check_rpm_limit(auth_key.key_id, rpm_limit).await {
        return api_error_response(
            format,
            StatusCode::TOO_MANY_REQUESTS,
            "rate_limit_error",
            "rate_limit_exceeded",
            "API key RPM rate limit exceeded",
            Some(&request_id),
        );
    }
    let prompt_estimate = estimate_prompt_tokens_for_hold(raw_body.len());
    if !state
        .check_tpm_limit(auth_key.key_id, tpm_limit, prompt_estimate as i64)
        .await
    {
        return api_error_response(
            format,
            StatusCode::TOO_MANY_REQUESTS,
            "rate_limit_error",
            "rate_limit_exceeded",
            "API key TPM rate limit exceeded",
            Some(&request_id),
        );
    }
    let mut concurrency_guard = match state.acquire_concurrency(auth_key.key_id, max_concurrent) {
        Ok(guard) => guard,
        Err(_) => {
            return api_error_response(
                format,
                StatusCode::TOO_MANY_REQUESTS,
                "rate_limit_error",
                "rate_limit_exceeded",
                "API key concurrent stream limit exceeded",
                Some(&request_id),
            );
        }
    };

    // 3. Parse JSON request body
    let mut body_json: Value = match serde_json::from_slice::<Value>(&raw_body) {
        Ok(v) if v.is_object() => v,
        _ => {
            return api_error_response(
                format,
                StatusCode::BAD_REQUEST,
                "invalid_request_error",
                "invalid_json",
                "Request body must be a valid JSON object",
                Some(&request_id),
            );
        }
    };

    let Some(model_slug) = body_json
        .get("model")
        .and_then(|v| v.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToOwned::to_owned)
    else {
        return api_error_response(
            format,
            StatusCode::BAD_REQUEST,
            "invalid_request_error",
            "missing_model",
            "Field 'model' is required",
            Some(&request_id),
        );
    };

    // 4. Enforce key model allowlist & lifetime spend limit
    if let Some(allowed) = &auth_key.allowed_models
        && !allowed.iter().any(|m| m == &model_slug)
    {
        return api_error_response(
            format,
            StatusCode::FORBIDDEN,
            "permission_error",
            "model_not_allowed",
            &format!("API key is not permitted to call model '{model_slug}'"),
            Some(&request_id),
        );
    }
    if let Some(cap) = auth_key.spend_limit_nano
        && auth_key.spent_nano >= cap
    {
        return api_error_response(
            format,
            StatusCode::FORBIDDEN,
            "permission_error",
            "key_spend_limit_exceeded",
            "API key spend limit reached",
            Some(&request_id),
        );
    }

    // 5. Look up model in immutable catalog snapshot (snapshot loaded above for limits too)
    let Some(model) = snap.models_by_slug.get(&model_slug).cloned() else {
        return api_error_response(
            format,
            StatusCode::NOT_FOUND,
            "invalid_request_error",
            "model_not_found",
            &format!("Model '{model_slug}' not found"),
            Some(&request_id),
        );
    };
    // Restricted/hidden models are callable only by allowlisted users or staff; answer 404 to
    // avoid leaking that a hidden model exists.
    if !user_can_access_model(&model, &auth_key) {
        return api_error_response(
            format,
            StatusCode::NOT_FOUND,
            "invalid_request_error",
            "model_not_found",
            &format!("Model '{model_slug}' not found"),
            Some(&request_id),
        );
    }

    if model.targets.is_empty() {
        return api_error_response(
            format,
            StatusCode::SERVICE_UNAVAILABLE,
            "server_error",
            "no_healthy_provider",
            "No active upstream target configured for this model",
            Some(&request_id),
        );
    }

    // 6. Live-billing pre-check & effective max_tokens clamp (§6.5) when shadow billing is off
    let mut planned_hold: Option<i64> = None;
    if !snap.settings.shadow_billing_enabled {
        let wallet = match state.store.get_wallet(auth_key.user_id).await {
            Ok(w) => w,
            Err(e) => {
                tracing::error!("failed to load wallet: {e}");
                return api_error_response(
                    format,
                    StatusCode::INTERNAL_SERVER_ERROR,
                    "server_error",
                    "wallet_error",
                    "Unable to check account balance",
                    Some(&request_id),
                );
            }
        };
        let requested_max = body_json
            .get("max_tokens")
            .or_else(|| body_json.get("max_completion_tokens"))
            .and_then(|v| v.as_u64());
        let hold_cfg = HoldConfig {
            min_output_floor: snap.settings.min_output_floor,
            ..HoldConfig::default()
        };
        let prompt_est = estimate_prompt_tokens_for_hold(raw_body.len());
        match plan_hold(
            wallet.available_nano,
            prompt_est,
            requested_max,
            model.max_output_tokens,
            &model.sell_rates,
            &hold_cfg,
        ) {
            Ok(plan) => {
                planned_hold = Some(plan.hold_nano);
                if plan.clamped_max_tokens
                    && let Some(obj) = body_json.as_object_mut()
                {
                    // Overwrite every max-output field the client supplied — leaving an existing
                    // `max_completion_tokens` untouched would bypass the affordability clamp.
                    if obj.contains_key("max_completion_tokens") || !obj.contains_key("max_tokens")
                    {
                        obj.insert(
                            "max_completion_tokens".to_string(),
                            json!(plan.effective_max_tokens),
                        );
                    }
                    if obj.contains_key("max_tokens") {
                        obj.insert("max_tokens".to_string(), json!(plan.effective_max_tokens));
                    }
                }
            }
            Err(PricingError::InsufficientBalance { .. }) => {
                return api_error_response(
                    format,
                    StatusCode::PAYMENT_REQUIRED,
                    "billing_error",
                    "insufficient_balance",
                    "Insufficient wallet balance to cover this request",
                    Some(&request_id),
                );
            }
            Err(_) => {
                return api_error_response(
                    format,
                    StatusCode::BAD_REQUEST,
                    "invalid_request_error",
                    "pricing_overflow",
                    "Invalid token parameters",
                    Some(&request_id),
                );
            }
        }
    }

    let is_stream = body_json
        .get("stream")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);

    // 7. Extract session fingerprint & resolve cache-affinity target order (§7.6)
    let explicit_sess = headers
        .get("X-Ostium-Session")
        .or_else(|| headers.get("X-Session-Id"))
        .and_then(|v| v.to_str().ok());
    let fingerprint = extract_session_fingerprint(explicit_sess, &body_json);
    let principal_scope = format!("key:{}", auth_key.key_id);
    let routing_plan = state
        .plan_routing(&snap, &model, &principal_scope, fingerprint.as_ref())
        .await;

    // 7b. Atomically reserve the planned hold before touching any upstream provider.
    let mut reserved_hold_nano: i64 = 0;
    if let Some(hold_amount) = planned_hold {
        let max_timeout_ms = routing_plan
            .ordered_targets
            .iter()
            .map(|t| t.timeout_ms)
            .max()
            .unwrap_or(180_000)
            .clamp(1_000, 3_600_000);
        let expires_at = unix_now() + (max_timeout_ms / 1000) as i64 + 300;
        match state
            .store
            .create_hold(
                &request_id,
                auth_key.user_id,
                Some(auth_key.key_id),
                hold_amount,
                expires_at,
            )
            .await
        {
            Ok(reserved) => reserved_hold_nano = reserved,
            Err(StoreError::InsufficientFunds { .. }) => {
                return api_error_response(
                    format,
                    StatusCode::PAYMENT_REQUIRED,
                    "billing_error",
                    "insufficient_balance",
                    "Insufficient wallet balance to cover this request",
                    Some(&request_id),
                );
            }
            Err(StoreError::SpendLimitExceeded) => {
                return api_error_response(
                    format,
                    StatusCode::FORBIDDEN,
                    "permission_error",
                    "key_spend_limit_exceeded",
                    "API key spend limit reached",
                    Some(&request_id),
                );
            }
            Err(e) => {
                tracing::error!("failed to reserve wallet hold: {e}");
                return api_error_response(
                    format,
                    StatusCode::INTERNAL_SERVER_ERROR,
                    "server_error",
                    "wallet_error",
                    "Unable to reserve account balance",
                    Some(&request_id),
                );
            }
        }
    }

    // 8. Attempt upstream targets in order; failover allowed ONLY before first byte reaches client
    for (attempt_idx, target) in routing_plan.ordered_targets.iter().enumerate() {
        let mut upstream_json = body_json.clone();
        if let Some(obj) = upstream_json.as_object_mut() {
            obj.insert(
                "model".into(),
                Value::String(target.upstream_model_id.clone()),
            );
            if is_stream && target.stream_usage && !obj.contains_key("stream_options") {
                obj.insert("stream_options".into(), json!({ "include_usage": true }));
            }
        }

        let upstream_bytes = match serde_json::to_vec(&upstream_json) {
            Ok(b) => b,
            Err(_) => continue,
        };

        let url = format!("{}/chat/completions", target.base_url.trim_end_matches('/'));
        let parsed_url = match validate_http_url(&url, "upstream URL") {
            Ok(u) => u,
            Err(e) => {
                tracing::warn!(provider_id = target.provider_id, error = %e, "skipping invalid upstream target URL");
                continue;
            }
        };
        if let Err(e) = ensure_upstream_allowed(&parsed_url).await {
            tracing::warn!(provider_id = target.provider_id, error = %e, "skipping disallowed upstream target address");
            state.mark_target_cooldown(target.provider_model_id).await;
            continue;
        }
        let mut req = state
            .http
            .post(parsed_url)
            .timeout(Duration::from_millis(target.timeout_ms))
            .header(header::CONTENT_TYPE, "application/json")
            .header(
                header::ACCEPT,
                if is_stream {
                    "text/event-stream"
                } else {
                    "application/json"
                },
            );
        if !target.api_key.is_empty() {
            req = req.bearer_auth(&target.api_key);
        }
        for (hk, hv) in &target.extra_headers {
            let key_lower = hk.trim().to_ascii_lowercase();
            if key_lower.is_empty()
                || key_lower
                    .chars()
                    .any(|c| c == ':' || c == '\r' || c == '\n' || c == ' ')
                || hv.contains('\r')
                || hv.contains('\n')
                || matches!(
                    key_lower.as_str(),
                    "host" | "content-length" | "transfer-encoding" | "connection"
                )
            {
                continue;
            }
            req = req.header(hk, hv);
        }

        let send_res = req.body(upstream_bytes).send().await;
        let resp = match send_res {
            Ok(r) => r,
            Err(transport_err) => {
                tracing::warn!(
                    provider_id = target.provider_id,
                    attempt = attempt_idx + 1,
                    "upstream transport failure before first byte; trying failover"
                );
                let _ = &transport_err;
                state.mark_target_cooldown(target.provider_model_id).await;
                continue;
            }
        };

        let up_status = resp.status().as_u16();
        if !(200..300).contains(&up_status) {
            if is_retryable_upstream_status(up_status) {
                if should_cooldown_on_status(up_status) {
                    state.mark_target_cooldown(target.provider_model_id).await;
                }
                continue;
            }
            // Non-retryable client error (e.g. 400 / 422): return a generic gateway error. Never
            // relay raw upstream bodies or messages (they can reveal provider identity/URLs).
            let status_code = StatusCode::from_u16(up_status).unwrap_or(StatusCode::BAD_REQUEST);
            let _ = state.store.release_hold(&request_id, "released").await;
            return api_error_response(
                format,
                status_code,
                "invalid_request_error",
                "upstream_error",
                "Upstream rejected the request",
                Some(&request_id),
            );
        }

        // Upstream succeeded (2xx)! Determine final affinity status & commit sticky binding (§7.6).
        let final_affinity_status = if attempt_idx > 0 && routing_plan.affinity_key.is_some() {
            AffinityStatus::Fallback
        } else {
            routing_plan.primary_affinity_status
        };

        if let Some(aff_key) = &routing_plan.affinity_key {
            state
                .commit_affinity_binding(
                    aff_key,
                    Some(auth_key.key_id),
                    model.id,
                    target.provider_model_id,
                    final_affinity_status,
                    snap.settings.affinity_ttl_sec,
                    routing_plan.persist_to_db,
                )
                .await;
        }

        let sell_rates = model.sell_rates;
        let cost_rates = target.cost_rates;
        let shadow_billed = snap.settings.shadow_billing_enabled;

        if !is_stream {
            // ── Non-streaming JSON completion ──
            let resp_bytes = match read_limited_body(resp, MAX_UPSTREAM_JSON_BYTES).await {
                Ok(b) => b,
                Err(_) => {
                    tracing::warn!("upstream response too large or connection closed");
                    let _ = state.store.release_hold(&request_id, "released").await;
                    return api_error_response(
                        format,
                        StatusCode::BAD_GATEWAY,
                        "upstream_error",
                        "upstream_read_failed",
                        "Upstream connection closed unexpectedly",
                        Some(&request_id),
                    );
                }
            };

            let latency_ms = started_instant.elapsed().as_millis() as i64;
            let (usage, finish_reason) = extract_openai_response_usage(raw_body.len(), &resp_bytes);
            let quote = settlement_or_hold(&usage, &sell_rates, &cost_rates, reserved_hold_nano);

            let ev = UsageEventInput {
                request_id: request_id.clone(),
                user_id: auth_key.user_id,
                api_key_id: Some(auth_key.key_id),
                source: "api".into(),
                model_id: model.id,
                model_slug: model.slug.clone(),
                provider_id: target.provider_id,
                upstream_model_id: target.upstream_model_id.clone(),
                endpoint: endpoint_path.into(),
                stream: false,
                status_code: 200,
                finish_reason,
                error_code: None,
                usage,
                sell_rates,
                cost_rates,
                charge_nano: quote.charge_nano,
                cost_nano: quote.cost_nano,
                margin_nano: quote.margin_nano,
                shadow_billed,
                latency_ms,
                ttft_ms: Some(latency_ms),
                affinity_status: final_affinity_status.as_str().into(),
                created_at,
                completed_at: unix_now(),
            };
            if let Err(e) = state.store.record_usage_event(&ev).await {
                tracing::error!("failed to record usage_event: {e}");
            }

            let out_bytes = match format {
                ApiFormat::OpenAi => resp_bytes,
                ApiFormat::Anthropic => {
                    let oa_json: Value = serde_json::from_slice(&resp_bytes).unwrap_or(Value::Null);
                    let msg_id = format!("msg_{}", request_id.trim_start_matches("req_"));
                    let anth = openai_to_anthropic(&oa_json, &model.slug, &msg_id);
                    serde_json::to_vec(&anth)
                        .map(Bytes::from)
                        .unwrap_or_else(|_| Bytes::from_static(b"{}"))
                }
            };
            let mut out = (
                StatusCode::OK,
                [(header::CONTENT_TYPE, "application/json")],
                out_bytes,
            )
                .into_response();
            attach_ostium_headers(out.headers_mut(), &request_id, &model.slug, latency_ms);
            return out;
        } else {
            // ── Streaming SSE pass-through with keep-alive & post-stream metering (§7.1–7.2) ──
            let (tx, rx) = mpsc::channel::<Result<Bytes, Infallible>>(32);
            let store_clone = state.store.clone();
            let req_id_clone = request_id.clone();
            let model_slug_clone = model.slug.clone();
            let model_id = model.id;
            let provider_id = target.provider_id;
            let upstream_model_id = target.upstream_model_id.clone();
            let user_id = auth_key.user_id;
            let key_id = auth_key.key_id;
            let req_len = raw_body.len();
            let aff_str = final_affinity_status.as_str().to_string();
            let guard_for_task = concurrency_guard.take();
            let fallback_charge = reserved_hold_nano;

            tokio::spawn(async move {
                let _concurrency_guard = guard_for_task;
                let mut byte_stream = resp.bytes_stream();
                let mut acc = SseUsageAccumulator::new();
                let mut anthropic_sse = if format == ApiFormat::Anthropic {
                    Some(AnthropicSseTranslator::new(
                        &model_slug_clone,
                        &format!("msg_{}", req_id_clone.trim_start_matches("req_")),
                        estimate_prompt_tokens_for_hold(req_len),
                    ))
                } else {
                    None
                };
                if let Some(tr) = anthropic_sse.as_mut() {
                    let mut first = String::new();
                    tr.start(&mut first);
                    if !first.is_empty() {
                        let _ = tx.send(Ok(Bytes::from(first))).await;
                    }
                }
                let mut ttft_ms: Option<i64> = None;
                let mut keepalive = tokio::time::interval(Duration::from_secs(15));
                keepalive.tick().await; // consume immediate initial tick

                loop {
                    tokio::select! {
                        biased;
                        maybe_chunk = byte_stream.next() => {
                            match maybe_chunk {
                                Some(Ok(chunk)) => {
                                    if ttft_ms.is_none() {
                                        ttft_ms = Some(started_instant.elapsed().as_millis() as i64);
                                    }
                                    acc.feed_chunk(&chunk);
                                    let out_chunk = if let Some(tr) = anthropic_sse.as_mut() {
                                        let mut out = String::new();
                                        tr.feed(&chunk, &mut out);
                                        Bytes::from(out)
                                    } else {
                                        chunk
                                    };
                                    if tx.send(Ok(out_chunk)).await.is_err() {
                                        // Client disconnected mid-stream: settle tokens observed so far (§6.6)
                                        break;
                                    }
                                }
                                Some(Err(e)) => {
                                    tracing::warn!("upstream SSE stream interrupted: {e}");
                                    break;
                                }
                                None => break,
                            }
                        }
                        _ = keepalive.tick() => {
                            // Protocol-safe keep-alive: OpenAI SSE comment or Anthropic `event: ping`.
                            let frame: Bytes = if format == ApiFormat::Anthropic {
                                Bytes::from_static(AnthropicSseTranslator::ping_frame())
                            } else {
                                Bytes::from_static(b": keepalive\n\n")
                            };
                            if tx.send(Ok(frame)).await.is_err() {
                                break;
                            }
                        }
                    }
                }

                if let Some(tr) = anthropic_sse.as_mut() {
                    let mut tail = String::new();
                    tr.finish(&mut tail);
                    if !tail.is_empty() {
                        let _ = tx.send(Ok(Bytes::from(tail))).await;
                    }
                }
                let latency_ms = started_instant.elapsed().as_millis() as i64;
                let (usage, finish_reason) = acc.finalize(req_len);
                let quote = settlement_or_hold(&usage, &sell_rates, &cost_rates, fallback_charge);

                let ev = UsageEventInput {
                    request_id: req_id_clone,
                    user_id,
                    api_key_id: Some(key_id),
                    source: "api".into(),
                    model_id,
                    model_slug: model_slug_clone,
                    provider_id,
                    upstream_model_id,
                    endpoint: endpoint_path.into(),
                    stream: true,
                    status_code: 200,
                    finish_reason,
                    error_code: None,
                    usage,
                    sell_rates,
                    cost_rates,
                    charge_nano: quote.charge_nano,
                    cost_nano: quote.cost_nano,
                    margin_nano: quote.margin_nano,
                    shadow_billed,
                    latency_ms,
                    ttft_ms,
                    affinity_status: aff_str,
                    created_at,
                    completed_at: unix_now(),
                };
                if let Err(e) = store_clone.record_usage_event(&ev).await {
                    tracing::error!("failed to record streaming usage_event: {e}");
                }
            });

            let body = Body::from_stream(ReceiverStream::new(rx));
            let mut out = Response::new(body);
            *out.status_mut() = StatusCode::OK;
            out.headers_mut().insert(
                header::CONTENT_TYPE,
                HeaderValue::from_static("text/event-stream; charset=utf-8"),
            );
            out.headers_mut()
                .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-cache"));
            out.headers_mut()
                .insert("X-Accel-Buffering", HeaderValue::from_static("no"));
            attach_ostium_headers(
                out.headers_mut(),
                &request_id,
                &model.slug,
                started_instant.elapsed().as_millis() as i64,
            );
            return out;
        }
    }

    // All targets failed before sending any bytes to the client -> 503 / 502 without leaking provider identity
    let _ = state.store.release_hold(&request_id, "released").await;
    api_error_response(
        format,
        StatusCode::SERVICE_UNAVAILABLE,
        "server_error",
        "no_healthy_provider",
        "All upstream targets for this model are currently unavailable",
        Some(&request_id),
    )
}

/// Attaches public Ostium response headers (§3).
///
/// Security note: Deliberately omits any upstream provider header (`X-Gateway-Provider` is gone).
fn attach_ostium_headers(
    headers: &mut HeaderMap,
    request_id: &str,
    model_slug: &str,
    latency_ms: i64,
) {
    if let Ok(v) = HeaderValue::from_str(request_id) {
        headers.insert("X-Ostium-Request-Id", v);
    }
    if let Ok(v) = HeaderValue::from_str(model_slug) {
        headers.insert("X-Ostium-Model", v);
    }
    if let Ok(v) = HeaderValue::from_str(&latency_ms.to_string()) {
        headers.insert("X-Ostium-Latency-Ms", v);
    }
}
