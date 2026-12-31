//! Axum HTTP handlers for the public data-plane gateway (`api.<domain>`):
//! - `GET /health`
//! - `GET /v1/models` and `GET /v1/models/{*slug}` (RedPill-style priced catalog + `ETag` / `304`, §3.1)
//! - `POST /v1/chat/completions` (OpenAI JSON + SSE streaming pass-through with keep-alives,
//!   cache-affinity sticky routing, failover before first byte, and shadow/live settlement, §7.1).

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
use ostium_core::pricing::{HoldConfig, PricingError, compute_settlement, plan_hold};
use ostium_core::usage::{
    SseUsageAccumulator, estimate_prompt_tokens_for_hold, extract_openai_response_usage,
};
use ostium_store::StoreError;
use ostium_store::crypto::generate_request_id;
use ostium_store::models::UsageEventInput;
use ostium_store::unix_now;
use serde_json::{Value, json};
use tokio::sync::mpsc;
use tokio_stream::wrappers::ReceiverStream;

use crate::state::GatewayState;

/// Builds the complete data-plane Axum `Router` with an 8 MB body limit (§8).
pub fn build_gateway_router(state: GatewayState) -> Router {
    Router::new()
        .route("/health", get(handle_health))
        .route("/v1/models", get(handle_list_models))
        .route("/v1/models/{*slug}", get(handle_retrieve_model))
        .route("/v1/chat/completions", post(handle_chat_completions))
        .layer(DefaultBodyLimit::max(8 * 1024 * 1024))
        .with_state(state)
}

/// Formats an OpenAI-compatible JSON error response (`{"error":{"message","type","code"}}`).
fn openai_error_response(
    status: StatusCode,
    err_type: &str,
    code: &str,
    message: &str,
    request_id: Option<&str>,
) -> Response {
    let body = json!({
        "error": {
            "message": message,
            "type": err_type,
            "code": code,
        }
    });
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

fn store_auth_err_to_response(err: StoreError, request_id: &str) -> Response {
    match err {
        StoreError::Unauthorized(msg) => openai_error_response(
            StatusCode::UNAUTHORIZED,
            "authentication_error",
            "invalid_api_key",
            &msg,
            Some(request_id),
        ),
        StoreError::Forbidden(msg) => openai_error_response(
            StatusCode::FORBIDDEN,
            "permission_error",
            "key_disabled",
            &msg,
            Some(request_id),
        ),
        other => {
            tracing::error!("store error during auth: {other}");
            openai_error_response(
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
        "models_enabled": snap.models_by_slug.len(),
    }))
}

/// `GET /v1/models` — RedPill-style priced public catalog (§3.1).
///
/// Works without an API key by default (`settings.public_models_endpoint = true`), honors
/// `If-None-Match` -> `304 Not Modified`, and never reveals upstream providers, costs, or margins.
async fn handle_list_models(State(state): State<GatewayState>, headers: HeaderMap) -> Response {
    let request_id = generate_request_id();
    let snap = state
        .refresh_catalog_if_needed()
        .await
        .unwrap_or(state.snapshot().await);

    if !snap.settings.public_models_endpoint {
        let Some(raw_key) = extract_api_key_header(&headers) else {
            return openai_error_response(
                StatusCode::UNAUTHORIZED,
                "authentication_error",
                "missing_api_key",
                "API key required in Authorization: Bearer header",
                Some(&request_id),
            );
        };
        if let Err(e) = state.authenticate_key(raw_key).await {
            return store_auth_err_to_response(e, &request_id);
        }
    }

    if let Some(inm) = headers
        .get(header::IF_NONE_MATCH)
        .and_then(|v| v.to_str().ok())
        && inm
            .split(',')
            .any(|tag| tag.trim() == snap.public_etag || tag.trim() == "*")
    {
        let mut resp = StatusCode::NOT_MODIFIED.into_response();
        insert_models_cache_headers(resp.headers_mut(), &snap.public_etag, &request_id);
        return resp;
    }

    let mut resp = (
        StatusCode::OK,
        [(header::CONTENT_TYPE, "application/json")],
        snap.public_list_json.clone(),
    )
        .into_response();
    insert_models_cache_headers(resp.headers_mut(), &snap.public_etag, &request_id);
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

    if !snap.settings.public_models_endpoint {
        let Some(raw_key) = extract_api_key_header(&headers) else {
            return openai_error_response(
                StatusCode::UNAUTHORIZED,
                "authentication_error",
                "missing_api_key",
                "API key required in Authorization: Bearer header",
                Some(&request_id),
            );
        };
        if let Err(e) = state.authenticate_key(raw_key).await {
            return store_auth_err_to_response(e, &request_id);
        }
    }

    let Some(model) = snap.models_by_slug.get(slug) else {
        return openai_error_response(
            StatusCode::NOT_FOUND,
            "invalid_request_error",
            "model_not_found",
            &format!("model '{slug}' does not exist or is disabled"),
            Some(&request_id),
        );
    };

    if let Some(inm) = headers
        .get(header::IF_NONE_MATCH)
        .and_then(|v| v.to_str().ok())
        && inm.split(',').any(|tag| tag.trim() == snap.public_etag)
    {
        let mut resp = StatusCode::NOT_MODIFIED.into_response();
        insert_models_cache_headers(resp.headers_mut(), &snap.public_etag, &request_id);
        return resp;
    }

    let mut resp = (StatusCode::OK, axum::Json(&model.public_object)).into_response();
    insert_models_cache_headers(resp.headers_mut(), &snap.public_etag, &request_id);
    resp
}

fn insert_models_cache_headers(headers: &mut HeaderMap, etag: &str, request_id: &str) {
    if let Ok(v) = HeaderValue::from_str(etag) {
        headers.insert(header::ETAG, v);
    }
    headers.insert(
        header::CACHE_CONTROL,
        HeaderValue::from_static("public, max-age=60"),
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

/// `POST /v1/chat/completions` — OpenAI chat completions proxy with cache-affinity routing,
/// pre-first-byte failover, streaming SSE pass-through + keep-alives, and usage metering (§7.1).
async fn handle_chat_completions(
    State(state): State<GatewayState>,
    headers: HeaderMap,
    raw_body: Bytes,
) -> Response {
    let started_instant = Instant::now();
    let created_at = unix_now();
    let request_id = generate_request_id();

    // 1. Authenticate API key
    let Some(raw_key) = extract_api_key_header(&headers) else {
        return openai_error_response(
            StatusCode::UNAUTHORIZED,
            "authentication_error",
            "missing_api_key",
            "Missing API key in Authorization: Bearer header",
            Some(&request_id),
        );
    };
    let auth_key = match state.authenticate_key(raw_key).await {
        Ok(k) => k,
        Err(e) => return store_auth_err_to_response(e, &request_id),
    };

    // 2. Per-key RPM / TPM / concurrency limits (admin-configured on API keys)
    if !state
        .check_rpm_limit(auth_key.key_id, auth_key.rpm_limit)
        .await
    {
        return openai_error_response(
            StatusCode::TOO_MANY_REQUESTS,
            "rate_limit_error",
            "rate_limit_exceeded",
            "API key RPM rate limit exceeded",
            Some(&request_id),
        );
    }
    let prompt_estimate = estimate_prompt_tokens_for_hold(raw_body.len());
    if !state
        .check_tpm_limit(auth_key.key_id, auth_key.tpm_limit, prompt_estimate as i64)
        .await
    {
        return openai_error_response(
            StatusCode::TOO_MANY_REQUESTS,
            "rate_limit_error",
            "rate_limit_exceeded",
            "API key TPM rate limit exceeded",
            Some(&request_id),
        );
    }
    let mut concurrency_guard =
        match state.acquire_concurrency(auth_key.key_id, auth_key.max_concurrent) {
            Ok(guard) => guard,
            Err(_) => {
                return openai_error_response(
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
            return openai_error_response(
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
        return openai_error_response(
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
        return openai_error_response(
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
        return openai_error_response(
            StatusCode::FORBIDDEN,
            "permission_error",
            "key_spend_limit_exceeded",
            "API key spend limit reached",
            Some(&request_id),
        );
    }

    // 5. Look up model in immutable catalog snapshot
    let snap = state
        .refresh_catalog_if_needed()
        .await
        .unwrap_or(state.snapshot().await);

    let Some(model) = snap.models_by_slug.get(&model_slug).cloned() else {
        return openai_error_response(
            StatusCode::NOT_FOUND,
            "invalid_request_error",
            "model_not_found",
            &format!("Model '{model_slug}' not found"),
            Some(&request_id),
        );
    };

    if model.targets.is_empty() {
        return openai_error_response(
            StatusCode::SERVICE_UNAVAILABLE,
            "server_error",
            "no_healthy_provider",
            "No active upstream target configured for this model",
            Some(&request_id),
        );
    }

    // 6. Live-billing pre-check & effective max_tokens clamp (§6.5) when shadow billing is off
    if !snap.settings.shadow_billing_enabled {
        let wallet = match state.store.get_wallet(auth_key.user_id).await {
            Ok(w) => w,
            Err(e) => {
                tracing::error!("failed to load wallet: {e}");
                return openai_error_response(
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
                if plan.clamped_max_tokens
                    && let Some(obj) = body_json.as_object_mut()
                {
                    obj.insert("max_tokens".to_string(), json!(plan.effective_max_tokens));
                }
            }
            Err(PricingError::InsufficientBalance { .. }) => {
                return openai_error_response(
                    StatusCode::PAYMENT_REQUIRED,
                    "billing_error",
                    "insufficient_balance",
                    "Insufficient wallet balance to cover this request",
                    Some(&request_id),
                );
            }
            Err(_) => {
                return openai_error_response(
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

    // 8. Attempt upstream targets in order; failover allowed ONLY before first byte reaches client
    let mut last_upstream_err: Option<(u16, Bytes)> = None;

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
        let mut req = state
            .http
            .post(&url)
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
            req = req.header(hk, hv);
        }

        let send_res = req.body(upstream_bytes).send().await;
        let resp = match send_res {
            Ok(r) => r,
            Err(transport_err) => {
                tracing::warn!(
                    provider = %target.provider_slug,
                    attempt = attempt_idx + 1,
                    error = %transport_err,
                    "upstream transport failure before first byte; trying failover"
                );
                state.mark_target_cooldown(target.provider_model_id).await;
                continue;
            }
        };

        let up_status = resp.status().as_u16();
        if !(200..300).contains(&up_status) {
            let err_bytes = resp.bytes().await.unwrap_or_default();
            if is_retryable_upstream_status(up_status) {
                if should_cooldown_on_status(up_status) {
                    state.mark_target_cooldown(target.provider_model_id).await;
                }
                last_upstream_err = Some((up_status, err_bytes));
                continue;
            }
            // Non-retryable client error (e.g. 400 / 422): relay without charging and without exposing provider
            let status_code = StatusCode::from_u16(up_status).unwrap_or(StatusCode::BAD_REQUEST);
            let mut client_resp = (
                status_code,
                [(header::CONTENT_TYPE, "application/json")],
                err_bytes,
            )
                .into_response();
            attach_ostium_headers(
                client_resp.headers_mut(),
                &request_id,
                &model.slug,
                started_instant.elapsed().as_millis() as i64,
            );
            return client_resp;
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
            let resp_bytes = match resp.bytes().await {
                Ok(b) => b,
                Err(e) => {
                    tracing::warn!("error reading upstream response body: {e}");
                    return openai_error_response(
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
            let quote = compute_settlement(&usage, &sell_rates, &cost_rates).unwrap_or_default();

            let ev = UsageEventInput {
                request_id: request_id.clone(),
                user_id: auth_key.user_id,
                api_key_id: Some(auth_key.key_id),
                source: "api".into(),
                model_id: model.id,
                model_slug: model.slug.clone(),
                provider_id: target.provider_id,
                upstream_model_id: target.upstream_model_id.clone(),
                endpoint: "/v1/chat/completions".into(),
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

            let mut out = (
                StatusCode::OK,
                [(header::CONTENT_TYPE, "application/json")],
                resp_bytes,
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

            tokio::spawn(async move {
                let _concurrency_guard = guard_for_task;
                let mut byte_stream = resp.bytes_stream();
                let mut acc = SseUsageAccumulator::new();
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
                                    if tx.send(Ok(chunk)).await.is_err() {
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
                            // Protocol-safe SSE comment keep-alive (§7.2); not billed or logged.
                            if tx.send(Ok(Bytes::from_static(b": keepalive\n\n"))).await.is_err() {
                                break;
                            }
                        }
                    }
                }

                let latency_ms = started_instant.elapsed().as_millis() as i64;
                let (usage, finish_reason) = acc.finalize(req_len);
                let quote =
                    compute_settlement(&usage, &sell_rates, &cost_rates).unwrap_or_default();

                let ev = UsageEventInput {
                    request_id: req_id_clone,
                    user_id,
                    api_key_id: Some(key_id),
                    source: "api".into(),
                    model_id,
                    model_slug: model_slug_clone,
                    provider_id,
                    upstream_model_id,
                    endpoint: "/v1/chat/completions".into(),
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
    let _ = last_upstream_err;
    openai_error_response(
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
