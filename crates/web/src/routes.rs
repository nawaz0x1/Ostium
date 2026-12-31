//! Axum routes for the `ostium-web` control plane (`<domain>` and `app.<domain>`):
//! - Public pages: `GET /`, `GET /health`
//! - Auth endpoints: `POST /auth/signup`, `POST /auth/login`, `POST /auth/logout`, `GET /auth/verify`
//! - User endpoints: `GET /app`, `GET /api/me`, `GET /api/keys`, `POST /api/keys`, `DELETE /api/keys/{id}`, `GET /api/usage`
//! - Staff/Admin endpoints (`/admin` and `/admin/api/*`), including provider `/models` sync and
//!   automatic percentage-markup configuration (§4.3, §6.8).

use std::collections::HashMap;
use std::time::Duration;

use axum::Router;
use axum::extract::{Path, Query, State};
use axum::http::{HeaderMap, StatusCode};
use axum::response::{Html, IntoResponse, Redirect, Response};
use axum::routing::{delete, get, post};
use ostium_core::pricing::{AutoPriceBasis, TokenRates};
use ostium_core::{
    format_bps_as_percent, format_rate_per_million, parse_percent_to_bps, parse_price_per_million,
    parse_usd_to_nano,
};
use ostium_gateway::sync::{sync_all_enabled_providers, sync_provider_prices_via_http};
use ostium_store::models::{ModelFixedMarkupOverrides, Role};
use ostium_store::{OstiumStore, StoreError};
use reqwest::Client;
use serde::Deserialize;
use serde_json::{Value, json};

use crate::auth::{
    SESSION_COOKIE_NAME, SESSION_TTL_SEC, attach_session_cookies, clear_session_cookies,
    extract_cookie, require_admin, require_staff, require_user, web_json_error,
};
use crate::ui::{render_admin_console, render_landing_page, render_user_dashboard};

#[derive(Clone)]
pub struct WebState {
    pub store: OstiumStore,
    pub http: Client,
    pub secure_cookies: bool,
}

impl WebState {
    pub fn new(store: OstiumStore, secure_cookies: bool) -> Self {
        let http = Client::builder()
            .timeout(Duration::from_secs(30))
            .user_agent(concat!("ostium-web/", env!("CARGO_PKG_VERSION")))
            .build()
            .expect("failed to build reqwest client");
        Self {
            store,
            http,
            secure_cookies,
        }
    }
}

pub fn build_web_router(state: WebState) -> Router {
    Router::new()
        .route("/health", get(handle_health))
        .route("/", get(handle_landing))
        .route("/auth/signup", post(handle_signup))
        .route("/auth/login", post(handle_login))
        .route("/auth/logout", post(handle_logout))
        .route("/auth/verify", get(handle_verify_email))
        // User dashboard & self-service API
        .route("/app", get(handle_user_app))
        .route("/api/me", get(handle_api_me))
        .route("/api/keys", get(handle_list_keys).post(handle_create_key))
        .route("/api/keys/{id}", delete(handle_revoke_key))
        .route("/api/usage", get(handle_user_usage))
        // Staff & Admin control room
        .route("/admin", get(handle_admin_page))
        .route("/admin/api/overview", get(handle_admin_overview))
        .route(
            "/admin/api/providers",
            get(handle_admin_list_providers).post(handle_admin_create_provider),
        )
        .route(
            "/admin/api/providers/{id}/sync",
            post(handle_admin_sync_provider),
        )
        .route(
            "/admin/api/pricing/sync-all",
            post(handle_admin_sync_all_providers),
        )
        .route(
            "/admin/api/provider-models",
            get(handle_admin_list_provider_models).post(handle_admin_upsert_provider_model),
        )
        .route(
            "/admin/api/models",
            get(handle_admin_list_models).post(handle_admin_create_model),
        )
        .route(
            "/admin/api/models/{id}/auto-markup",
            post(handle_admin_configure_auto_markup),
        )
        .route(
            "/admin/api/models/{id}/price",
            post(handle_admin_set_manual_price),
        )
        .route(
            "/admin/api/models/{id}/targets",
            post(handle_admin_upsert_target),
        )
        .route("/admin/api/users", get(handle_admin_list_users))
        .route(
            "/admin/api/users/{id}/credits",
            post(handle_admin_adjust_credits),
        )
        .route("/admin/api/users/{id}/role", post(handle_admin_change_role))
        .route(
            "/admin/api/settings",
            get(handle_admin_get_settings).post(handle_admin_update_settings),
        )
        .route("/admin/api/audit-log", get(handle_admin_audit_log))
        .with_state(state)
}

fn map_store_error(err: StoreError) -> Response {
    match err {
        StoreError::Validation(m) => web_json_error(StatusCode::BAD_REQUEST, &m),
        StoreError::NotFound(m) => web_json_error(StatusCode::NOT_FOUND, &m),
        StoreError::Conflict(m) => web_json_error(StatusCode::CONFLICT, &m),
        StoreError::Unauthorized(m) => web_json_error(StatusCode::UNAUTHORIZED, &m),
        StoreError::Forbidden(m) => web_json_error(StatusCode::FORBIDDEN, &m),
        other => {
            tracing::error!("store error in ostium-web: {other}");
            web_json_error(StatusCode::INTERNAL_SERVER_ERROR, "internal server error")
        }
    }
}

async fn handle_health() -> impl IntoResponse {
    axum::Json(json!({
        "status": "ok",
        "service": "ostium-web",
        "version": env!("CARGO_PKG_VERSION"),
    }))
}

async fn handle_landing(
    State(state): State<WebState>,
    headers: HeaderMap,
) -> Result<Html<String>, Response> {
    let snap = state
        .store
        .load_catalog_snapshot()
        .await
        .map_err(map_store_error)?;
    let current_user = if let Some(tok) = extract_cookie(&headers, SESSION_COOKIE_NAME) {
        state
            .store
            .authenticate_session(&tok)
            .await
            .ok()
            .flatten()
            .map(|s| s.user)
    } else {
        None
    };
    Ok(Html(render_landing_page(
        &snap.public_list.data,
        current_user.as_ref(),
    )))
}

// ── Authentication ──────────────────────────────────────────────────────────

#[derive(Deserialize)]
struct AuthRequest {
    email: String,
    password: String,
}

async fn handle_signup(
    State(state): State<WebState>,
    axum::Json(req): axum::Json<AuthRequest>,
) -> Response {
    let signup_open = state
        .store
        .get_setting("signup_enabled")
        .await
        .ok()
        .flatten()
        .map(|v| v != "false" && v != "0")
        .unwrap_or(true);
    if !signup_open {
        return web_json_error(StatusCode::FORBIDDEN, "new signups are currently closed");
    }

    let user = match state
        .store
        .create_user(&req.email, &req.password, Role::User, false)
        .await
    {
        Ok(u) => u,
        Err(e) => return map_store_error(e),
    };

    if let Ok(verify_tok) = state
        .store
        .create_email_token(user.id, "verify", 86_400)
        .await
    {
        tracing::info!(
            email = %user.email,
            verify_path = %format!("/auth/verify?token={verify_tok}"),
            "created email verification token (dev log)"
        );
    }

    let (sess_tok, csrf_tok) = match state
        .store
        .create_session(user.id, SESSION_TTL_SEC, None, None)
        .await
    {
        Ok(pair) => pair,
        Err(e) => return map_store_error(e),
    };

    let mut resp = (
        StatusCode::CREATED,
        axum::Json(json!({
            "user": user,
            "csrf_token": csrf_tok,
        })),
    )
        .into_response();
    attach_session_cookies(
        resp.headers_mut(),
        &sess_tok,
        &csrf_tok,
        state.secure_cookies,
    );
    resp
}

async fn handle_login(
    State(state): State<WebState>,
    axum::Json(req): axum::Json<AuthRequest>,
) -> Response {
    let user = match state
        .store
        .authenticate_user(&req.email, &req.password)
        .await
    {
        Ok(u) => u,
        Err(e) => return map_store_error(e),
    };
    let (sess_tok, csrf_tok) = match state
        .store
        .create_session(user.id, SESSION_TTL_SEC, None, None)
        .await
    {
        Ok(pair) => pair,
        Err(e) => return map_store_error(e),
    };
    let mut resp = (
        StatusCode::OK,
        axum::Json(json!({
            "user": user,
            "csrf_token": csrf_tok,
        })),
    )
        .into_response();
    attach_session_cookies(
        resp.headers_mut(),
        &sess_tok,
        &csrf_tok,
        state.secure_cookies,
    );
    resp
}

async fn handle_logout(State(state): State<WebState>, headers: HeaderMap) -> Response {
    if let Some(tok) = extract_cookie(&headers, SESSION_COOKIE_NAME) {
        let _ = state.store.delete_session(&tok).await;
    }
    let mut resp = (StatusCode::OK, axum::Json(json!({ "ok": true }))).into_response();
    clear_session_cookies(resp.headers_mut());
    resp
}

async fn handle_verify_email(
    State(state): State<WebState>,
    Query(q): Query<HashMap<String, String>>,
) -> Response {
    let Some(tok) = q.get("token") else {
        return web_json_error(StatusCode::BAD_REQUEST, "missing token parameter");
    };
    match state.store.consume_verify_email_token(tok).await {
        Ok(_) => Redirect::to("/app").into_response(),
        Err(e) => map_store_error(e),
    }
}

// ── User Dashboard & API Keys ───────────────────────────────────────────────

async fn handle_user_app(State(state): State<WebState>, headers: HeaderMap) -> Response {
    let Ok(session) = require_user(&state.store, &headers, false).await else {
        return Redirect::to("/").into_response();
    };
    let wallet = state
        .store
        .get_wallet(session.user.id)
        .await
        .unwrap_or_default();
    let keys = state
        .store
        .list_user_api_keys(session.user.id)
        .await
        .unwrap_or_default();
    let usage = state
        .store
        .list_usage_events_for_user(session.user.id, 50)
        .await
        .unwrap_or_default();

    Html(render_user_dashboard(&session.user, &wallet, &keys, &usage)).into_response()
}

async fn handle_api_me(
    State(state): State<WebState>,
    headers: HeaderMap,
) -> Result<impl IntoResponse, Response> {
    let session = require_user(&state.store, &headers, false).await?;
    let wallet = state
        .store
        .get_wallet(session.user.id)
        .await
        .map_err(map_store_error)?;
    Ok(axum::Json(json!({
        "user": session.user,
        "wallet": wallet,
    })))
}

async fn handle_list_keys(
    State(state): State<WebState>,
    headers: HeaderMap,
) -> Result<impl IntoResponse, Response> {
    let session = require_user(&state.store, &headers, false).await?;
    let keys = state
        .store
        .list_user_api_keys(session.user.id)
        .await
        .map_err(map_store_error)?;
    Ok(axum::Json(json!({ "data": keys })))
}

#[derive(Deserialize)]
struct CreateKeyRequest {
    #[serde(default)]
    name: String,
    rpm_limit: Option<i64>,
    spend_limit_usd: Option<String>,
    allowed_models: Option<Vec<String>>,
}

async fn handle_create_key(
    State(state): State<WebState>,
    headers: HeaderMap,
    axum::Json(req): axum::Json<CreateKeyRequest>,
) -> Result<impl IntoResponse, Response> {
    let session = require_user(&state.store, &headers, true).await?;
    let spend_limit_nano = match req.spend_limit_usd.as_deref() {
        Some(s) if !s.trim().is_empty() => Some(
            parse_usd_to_nano(s)
                .map_err(|e| web_json_error(StatusCode::BAD_REQUEST, &e.to_string()))?,
        ),
        _ => None,
    };
    let (meta, raw_secret) = state
        .store
        .create_api_key(
            session.user.id,
            &req.name,
            req.rpm_limit,
            spend_limit_nano,
            req.allowed_models.as_deref(),
        )
        .await
        .map_err(map_store_error)?;

    Ok((
        StatusCode::CREATED,
        axum::Json(json!({
            "key": meta,
            "secret": raw_secret,
        })),
    ))
}

async fn handle_revoke_key(
    State(state): State<WebState>,
    Path(key_id): Path<i64>,
    headers: HeaderMap,
) -> Result<impl IntoResponse, Response> {
    let session = require_user(&state.store, &headers, true).await?;
    state
        .store
        .revoke_api_key(session.user.id, key_id)
        .await
        .map_err(map_store_error)?;
    Ok(axum::Json(json!({ "ok": true })))
}

async fn handle_user_usage(
    State(state): State<WebState>,
    headers: HeaderMap,
) -> Result<impl IntoResponse, Response> {
    let session = require_user(&state.store, &headers, false).await?;
    let events = state
        .store
        .list_usage_events_for_user(session.user.id, 100)
        .await
        .map_err(map_store_error)?;
    Ok(axum::Json(json!({ "data": events })))
}

// ── Admin & Staff Control Room ──────────────────────────────────────────────

async fn handle_admin_page(State(state): State<WebState>, headers: HeaderMap) -> Response {
    let session = match require_staff(&state.store, &headers, false).await {
        Ok(s) => s,
        Err(_) => return Redirect::to("/").into_response(),
    };
    let overview = state
        .store
        .get_admin_overview_stats()
        .await
        .unwrap_or_default();
    let providers = state.store.list_providers().await.unwrap_or_default();
    let models = state
        .store
        .list_public_models_admin()
        .await
        .unwrap_or_default();
    let provider_models = state.store.list_provider_models().await.unwrap_or_default();
    let snap = match state.store.load_catalog_snapshot().await {
        Ok(s) => s,
        Err(e) => return map_store_error(e),
    };

    Html(render_admin_console(
        &session.user,
        &overview,
        &providers,
        &models,
        &provider_models,
        snap.settings.auto_price_sync_enabled,
        snap.settings.auto_price_sync_interval_sec,
        snap.settings.default_markup_bps,
        &snap.settings.default_fixed_nano,
    ))
    .into_response()
}

async fn handle_admin_overview(
    State(state): State<WebState>,
    headers: HeaderMap,
) -> Result<impl IntoResponse, Response> {
    let _staff = require_staff(&state.store, &headers, false).await?;
    let overview = state
        .store
        .get_admin_overview_stats()
        .await
        .map_err(map_store_error)?;
    let recent = state
        .store
        .list_recent_usage_events_admin(50)
        .await
        .map_err(map_store_error)?;
    Ok(axum::Json(json!({
        "stats": overview,
        "recent_usage": recent,
    })))
}

async fn handle_admin_list_providers(
    State(state): State<WebState>,
    headers: HeaderMap,
) -> Result<impl IntoResponse, Response> {
    let _staff = require_staff(&state.store, &headers, false).await?;
    let list = state
        .store
        .list_providers()
        .await
        .map_err(map_store_error)?;
    Ok(axum::Json(json!({ "data": list })))
}

#[derive(Deserialize)]
struct CreateProviderRequest {
    name: String,
    slug: String,
    base_url: String,
    api_key: String,
    #[serde(default = "default_timeout_ms")]
    timeout_ms: i64,
    #[serde(default = "default_true")]
    stream_usage: bool,
    #[serde(default = "default_true")]
    enabled: bool,
}
fn default_timeout_ms() -> i64 {
    180_000
}
fn default_true() -> bool {
    true
}

async fn handle_admin_create_provider(
    State(state): State<WebState>,
    headers: HeaderMap,
    axum::Json(req): axum::Json<CreateProviderRequest>,
) -> Result<impl IntoResponse, Response> {
    let staff = require_staff(&state.store, &headers, true).await?;
    let prov = state
        .store
        .create_provider(
            staff.user.id,
            &req.name,
            &req.slug,
            &req.base_url,
            &req.api_key,
            req.timeout_ms,
            req.stream_usage,
            req.enabled,
        )
        .await
        .map_err(map_store_error)?;
    Ok((StatusCode::CREATED, axum::Json(prov)))
}

#[derive(Deserialize, Default)]
struct SyncProviderBody {
    #[serde(default)]
    force_overwrite_manual: bool,
}

/// `POST /admin/api/providers/{id}/sync` — checks the provider's `/models` endpoint for updated
/// prices and applies automatic percentage markup to all `auto_markup_enabled` public models (§6.8).
async fn handle_admin_sync_provider(
    State(state): State<WebState>,
    Path(provider_id): Path<i64>,
    headers: HeaderMap,
    body: Option<axum::Json<SyncProviderBody>>,
) -> Result<impl IntoResponse, Response> {
    let staff = require_staff(&state.store, &headers, true).await?;
    let force = body.map(|b| b.force_overwrite_manual).unwrap_or(false);
    let report = sync_provider_prices_via_http(
        &state.http,
        &state.store,
        provider_id,
        force,
        Some(staff.user.id),
    )
    .await
    .map_err(|e| web_json_error(StatusCode::BAD_GATEWAY, &e.to_string()))?;
    Ok(axum::Json(report))
}

/// `POST /admin/api/pricing/sync-all` — triggers provider price check + auto-markup across all
/// enabled providers at once.
async fn handle_admin_sync_all_providers(
    State(state): State<WebState>,
    headers: HeaderMap,
) -> Result<impl IntoResponse, Response> {
    let staff = require_staff(&state.store, &headers, true).await?;
    let results = sync_all_enabled_providers(&state.http, &state.store, Some(staff.user.id)).await;
    let mut reports = Vec::new();
    let mut errors = Vec::new();
    for res in results {
        match res {
            Ok(r) => reports.push(r),
            Err(e) => errors.push(e.to_string()),
        }
    }
    Ok(axum::Json(json!({
        "providers_synced": reports.len(),
        "reports": reports,
        "errors": errors,
    })))
}

async fn handle_admin_list_provider_models(
    State(state): State<WebState>,
    headers: HeaderMap,
) -> Result<impl IntoResponse, Response> {
    let _staff = require_staff(&state.store, &headers, false).await?;
    let list = state
        .store
        .list_provider_models()
        .await
        .map_err(map_store_error)?;
    Ok(axum::Json(json!({ "data": list })))
}

#[derive(Deserialize)]
struct UpsertProviderModelRequest {
    provider_id: i64,
    upstream_model_id: String,
    #[serde(default = "zero_str")]
    cost_input_per_million: String,
    #[serde(default = "zero_str")]
    cost_output_per_million: String,
    #[serde(default = "zero_str")]
    cost_cached_input_per_million: String,
    #[serde(default = "zero_str")]
    cost_cache_write_per_million: String,
    context_length: Option<i64>,
    max_output_tokens: Option<i64>,
    #[serde(default = "default_true")]
    enabled: bool,
}
fn zero_str() -> String {
    "0".into()
}

fn parse_rates_per_million(
    inp: &str,
    out: &str,
    cached: &str,
    write: &str,
) -> Result<TokenRates, Response> {
    let parse_one = |s: &str| {
        parse_price_per_million(s)
            .map_err(|e| web_json_error(StatusCode::BAD_REQUEST, &e.to_string()))
    };
    Ok(TokenRates {
        input_nano: parse_one(inp)?,
        output_nano: parse_one(out)?,
        cached_input_nano: parse_one(cached)?,
        cache_write_nano: parse_one(write)?,
    })
}

async fn handle_admin_upsert_provider_model(
    State(state): State<WebState>,
    headers: HeaderMap,
    axum::Json(req): axum::Json<UpsertProviderModelRequest>,
) -> Result<impl IntoResponse, Response> {
    let staff = require_staff(&state.store, &headers, true).await?;
    let cost = parse_rates_per_million(
        &req.cost_input_per_million,
        &req.cost_output_per_million,
        &req.cost_cached_input_per_million,
        &req.cost_cache_write_per_million,
    )?;
    let pm_id = state
        .store
        .upsert_provider_model_manual(
            staff.user.id,
            req.provider_id,
            &req.upstream_model_id,
            cost,
            req.context_length,
            req.max_output_tokens,
            req.enabled,
        )
        .await
        .map_err(map_store_error)?;
    Ok((StatusCode::CREATED, axum::Json(json!({ "id": pm_id }))))
}

async fn handle_admin_list_models(
    State(state): State<WebState>,
    headers: HeaderMap,
) -> Result<impl IntoResponse, Response> {
    let _staff = require_staff(&state.store, &headers, false).await?;
    let list = state
        .store
        .list_public_models_admin()
        .await
        .map_err(map_store_error)?;
    Ok(axum::Json(json!({ "data": list })))
}

#[derive(Deserialize)]
struct CreatePublicModelRequest {
    slug: String,
    display_name: String,
    description: Option<String>,
    context_length: Option<i64>,
    max_output_tokens: Option<i64>,
    /// Optional initial manual selling price in USD per 1M tokens.
    input_per_million: Option<String>,
    output_per_million: Option<String>,
    cached_input_per_million: Option<String>,
    cache_write_per_million: Option<String>,
    /// Automatic provider price check + percentage + fixed-point (`in`/`out`/`cached`) markup controls (§6.8).
    #[serde(default)]
    auto_markup_enabled: bool,
    markup_percent: Option<String>,
    markup_bps: Option<i64>,
    fixed_input_per_million: Option<String>,
    fixed_output_per_million: Option<String>,
    fixed_cached_input_per_million: Option<String>,
    fixed_cache_write_per_million: Option<String>,
    fixed_markup_input_nano: Option<i64>,
    fixed_markup_output_nano: Option<i64>,
    fixed_markup_cached_input_nano: Option<i64>,
    fixed_markup_cache_write_nano: Option<i64>,
    auto_price_basis: Option<String>,
    #[serde(default = "default_true")]
    enabled: bool,
    #[serde(default)]
    sort_order: i64,
}

fn resolve_markup_bps(
    markup_bps: Option<i64>,
    markup_percent: Option<&str>,
) -> Result<Option<i64>, Response> {
    if let Some(bps) = markup_bps {
        if bps < 0 {
            return Err(web_json_error(
                StatusCode::BAD_REQUEST,
                "markup_bps cannot be negative",
            ));
        }
        return Ok(Some(bps));
    }
    if let Some(pct) = markup_percent.map(str::trim).filter(|s| !s.is_empty()) {
        let bps = parse_percent_to_bps(pct)
            .map_err(|e| web_json_error(StatusCode::BAD_REQUEST, &e.to_string()))?;
        return Ok(Some(bps));
    }
    Ok(None)
}

fn resolve_fixed_bucket(
    direct_nano: Option<i64>,
    per_million_str: Option<&str>,
) -> Result<Option<i64>, Response> {
    if let Some(nano) = direct_nano {
        if nano < 0 {
            return Err(web_json_error(
                StatusCode::BAD_REQUEST,
                "fixed-point markup cannot be negative",
            ));
        }
        return Ok(Some(nano));
    }
    if let Some(raw) = per_million_str.map(str::trim).filter(|s| !s.is_empty()) {
        let nano = parse_price_per_million(raw)
            .map_err(|e| web_json_error(StatusCode::BAD_REQUEST, &e.to_string()))?;
        return Ok(Some(nano));
    }
    Ok(None)
}

#[allow(clippy::too_many_arguments)]
fn resolve_fixed_markup_overrides(
    in_nano: Option<i64>,
    in_ppm: Option<&str>,
    out_nano: Option<i64>,
    out_ppm: Option<&str>,
    cache_nano: Option<i64>,
    cache_ppm: Option<&str>,
    write_nano: Option<i64>,
    write_ppm: Option<&str>,
) -> Result<ModelFixedMarkupOverrides, Response> {
    Ok(ModelFixedMarkupOverrides {
        input_nano: resolve_fixed_bucket(in_nano, in_ppm)?,
        output_nano: resolve_fixed_bucket(out_nano, out_ppm)?,
        cached_input_nano: resolve_fixed_bucket(cache_nano, cache_ppm)?,
        cache_write_nano: resolve_fixed_bucket(write_nano, write_ppm)?,
    })
}

async fn handle_admin_create_model(
    State(state): State<WebState>,
    headers: HeaderMap,
    axum::Json(req): axum::Json<CreatePublicModelRequest>,
) -> Result<impl IntoResponse, Response> {
    let staff = require_staff(&state.store, &headers, true).await?;
    let initial_sell = if req.input_per_million.is_some() || req.output_per_million.is_some() {
        Some(parse_rates_per_million(
            req.input_per_million.as_deref().unwrap_or("0"),
            req.output_per_million.as_deref().unwrap_or("0"),
            req.cached_input_per_million.as_deref().unwrap_or("0"),
            req.cache_write_per_million.as_deref().unwrap_or("0"),
        )?)
    } else {
        None
    };

    let markup_bps = resolve_markup_bps(req.markup_bps, req.markup_percent.as_deref())?;
    let fixed_markup = resolve_fixed_markup_overrides(
        req.fixed_markup_input_nano,
        req.fixed_input_per_million.as_deref(),
        req.fixed_markup_output_nano,
        req.fixed_output_per_million.as_deref(),
        req.fixed_markup_cached_input_nano,
        req.fixed_cached_input_per_million.as_deref(),
        req.fixed_markup_cache_write_nano,
        req.fixed_cache_write_per_million.as_deref(),
    )?;
    let basis = match req.auto_price_basis.as_deref() {
        Some(s) => AutoPriceBasis::parse(s).ok_or_else(|| {
            web_json_error(
                StatusCode::BAD_REQUEST,
                "auto_price_basis must be 'max' or 'weighted'",
            )
        })?,
        None => AutoPriceBasis::Max,
    };

    let model_id = state
        .store
        .create_public_model(
            staff.user.id,
            &req.slug,
            &req.display_name,
            req.description.as_deref(),
            req.context_length,
            req.max_output_tokens,
            None,
            initial_sell,
            req.auto_markup_enabled,
            markup_bps,
            fixed_markup,
            basis,
            req.enabled,
            req.sort_order,
        )
        .await
        .map_err(map_store_error)?;

    Ok((StatusCode::CREATED, axum::Json(json!({ "id": model_id }))))
}

#[derive(Deserialize)]
struct ConfigureAutoMarkupRequest {
    auto_markup_enabled: bool,
    markup_percent: Option<String>,
    markup_bps: Option<i64>,
    fixed_input_per_million: Option<String>,
    fixed_output_per_million: Option<String>,
    fixed_cached_input_per_million: Option<String>,
    fixed_cache_write_per_million: Option<String>,
    fixed_markup_input_nano: Option<i64>,
    fixed_markup_output_nano: Option<i64>,
    fixed_markup_cached_input_nano: Option<i64>,
    fixed_markup_cache_write_nano: Option<i64>,
    auto_price_basis: Option<String>,
}

/// `POST /admin/api/models/{id}/auto-markup` — enables/disables automatic percentage + fixed-point
/// (`in`/`out`/`cached`) markup on a public model and immediately recalculates its selling price (§6.8).
async fn handle_admin_configure_auto_markup(
    State(state): State<WebState>,
    Path(model_id): Path<i64>,
    headers: HeaderMap,
    axum::Json(req): axum::Json<ConfigureAutoMarkupRequest>,
) -> Result<impl IntoResponse, Response> {
    let staff = require_staff(&state.store, &headers, true).await?;
    let markup_bps = resolve_markup_bps(req.markup_bps, req.markup_percent.as_deref())?;
    let fixed_markup = resolve_fixed_markup_overrides(
        req.fixed_markup_input_nano,
        req.fixed_input_per_million.as_deref(),
        req.fixed_markup_output_nano,
        req.fixed_output_per_million.as_deref(),
        req.fixed_markup_cached_input_nano,
        req.fixed_cached_input_per_million.as_deref(),
        req.fixed_markup_cache_write_nano,
        req.fixed_cache_write_per_million.as_deref(),
    )?;
    let basis = match req.auto_price_basis.as_deref() {
        Some(s) => AutoPriceBasis::parse(s).ok_or_else(|| {
            web_json_error(
                StatusCode::BAD_REQUEST,
                "auto_price_basis must be 'max' or 'weighted'",
            )
        })?,
        None => AutoPriceBasis::Max,
    };

    let reprice = state
        .store
        .configure_model_auto_markup(
            staff.user.id,
            model_id,
            req.auto_markup_enabled,
            markup_bps,
            fixed_markup,
            basis,
        )
        .await
        .map_err(map_store_error)?;

    Ok(axum::Json(json!({
        "ok": true,
        "reprice": reprice,
    })))
}

#[derive(Deserialize)]
struct SetManualPriceRequest {
    input_per_million: String,
    output_per_million: String,
    #[serde(default = "zero_str")]
    cached_input_per_million: String,
    #[serde(default = "zero_str")]
    cache_write_per_million: String,
    #[serde(default = "default_true")]
    disable_auto_markup: bool,
}

async fn handle_admin_set_manual_price(
    State(state): State<WebState>,
    Path(model_id): Path<i64>,
    headers: HeaderMap,
    axum::Json(req): axum::Json<SetManualPriceRequest>,
) -> Result<impl IntoResponse, Response> {
    let staff = require_staff(&state.store, &headers, true).await?;
    let sell = parse_rates_per_million(
        &req.input_per_million,
        &req.output_per_million,
        &req.cached_input_per_million,
        &req.cache_write_per_million,
    )?;
    state
        .store
        .set_model_manual_price(staff.user.id, model_id, sell, req.disable_auto_markup)
        .await
        .map_err(map_store_error)?;
    Ok(axum::Json(json!({ "ok": true })))
}

#[derive(Deserialize)]
struct UpsertTargetRequest {
    provider_model_id: i64,
    #[serde(default = "default_weight")]
    weight: u32,
    #[serde(default)]
    priority: i32,
    #[serde(default = "default_true")]
    enabled: bool,
}
fn default_weight() -> u32 {
    100
}

async fn handle_admin_upsert_target(
    State(state): State<WebState>,
    Path(model_id): Path<i64>,
    headers: HeaderMap,
    axum::Json(req): axum::Json<UpsertTargetRequest>,
) -> Result<impl IntoResponse, Response> {
    let staff = require_staff(&state.store, &headers, true).await?;
    state
        .store
        .upsert_model_target(
            staff.user.id,
            model_id,
            req.provider_model_id,
            req.weight,
            req.priority,
            req.enabled,
        )
        .await
        .map_err(map_store_error)?;
    Ok(axum::Json(json!({ "ok": true })))
}

// ── Users, Credits & Staff Role Management ──────────────────────────────────

async fn handle_admin_list_users(
    State(state): State<WebState>,
    headers: HeaderMap,
) -> Result<impl IntoResponse, Response> {
    let _staff = require_staff(&state.store, &headers, false).await?;
    let users = state.store.list_users().await.map_err(map_store_error)?;
    Ok(axum::Json(json!({ "data": users })))
}

#[derive(Deserialize)]
struct AdjustCreditsRequest {
    amount_usd: String,
    #[serde(default = "default_credit_kind")]
    kind: String,
    reason: String,
}
fn default_credit_kind() -> String {
    "adjustment".into()
}

async fn handle_admin_adjust_credits(
    State(state): State<WebState>,
    Path(target_user_id): Path<i64>,
    headers: HeaderMap,
    axum::Json(req): axum::Json<AdjustCreditsRequest>,
) -> Result<impl IntoResponse, Response> {
    let staff = require_staff(&state.store, &headers, true).await?;
    let amount_nano = parse_usd_to_nano(&req.amount_usd)
        .map_err(|e| web_json_error(StatusCode::BAD_REQUEST, &e.to_string()))?;
    let wallet = state
        .store
        .adjust_user_credits(
            staff.user.id,
            target_user_id,
            amount_nano,
            &req.kind,
            &req.reason,
            None,
        )
        .await
        .map_err(map_store_error)?;
    Ok(axum::Json(json!({ "wallet": wallet })))
}

#[derive(Deserialize)]
struct ChangeRoleRequest {
    role: String,
    reason: String,
}

/// `POST /admin/api/users/{id}/role` — **Admin-only** promotion/demotion with last-admin guard (§4.3–4.4).
async fn handle_admin_change_role(
    State(state): State<WebState>,
    Path(target_user_id): Path<i64>,
    headers: HeaderMap,
    axum::Json(req): axum::Json<ChangeRoleRequest>,
) -> Result<impl IntoResponse, Response> {
    let admin = require_admin(&state.store, &headers, true).await?;
    let Some(new_role) = Role::parse(&req.role) else {
        return Err(web_json_error(
            StatusCode::BAD_REQUEST,
            "role must be 'user', 'maintainer', or 'admin'",
        ));
    };
    let updated = state
        .store
        .change_user_role(admin.user.id, target_user_id, new_role, &req.reason, None)
        .await
        .map_err(map_store_error)?;
    Ok(axum::Json(json!({ "user": updated })))
}

// ── Global System Settings & Audit Log ──────────────────────────────────────

async fn handle_admin_get_settings(
    State(state): State<WebState>,
    headers: HeaderMap,
) -> Result<impl IntoResponse, Response> {
    let _staff = require_staff(&state.store, &headers, false).await?;
    let mut settings = state
        .store
        .get_all_settings()
        .await
        .map_err(map_store_error)?;
    if let Some(bps_str) = settings.get("default_markup_bps")
        && let Ok(bps) = bps_str.parse::<i64>()
    {
        settings.insert("default_markup_percent".into(), format_bps_as_percent(bps));
    }
    for (nano_key, ppm_key) in [
        (
            "default_fixed_input_nano",
            "default_fixed_input_per_million",
        ),
        (
            "default_fixed_output_nano",
            "default_fixed_output_per_million",
        ),
        (
            "default_fixed_cached_input_nano",
            "default_fixed_cached_input_per_million",
        ),
        (
            "default_fixed_cache_write_nano",
            "default_fixed_cache_write_per_million",
        ),
    ] {
        if let Some(s) = settings.get(nano_key)
            && let Ok(nano) = s.parse::<i64>()
        {
            settings.insert(ppm_key.into(), format_rate_per_million(nano));
        }
    }
    Ok(axum::Json(settings))
}

#[derive(Deserialize)]
struct UpdateSettingsRequest {
    signup_enabled: Option<bool>,
    public_models_endpoint: Option<bool>,
    shadow_billing_enabled: Option<bool>,
    affinity_enabled: Option<bool>,
    affinity_ttl_sec: Option<i64>,
    auto_price_sync_enabled: Option<bool>,
    auto_price_sync_interval_sec: Option<u64>,
    default_markup_percent: Option<String>,
    default_markup_bps: Option<i64>,
    default_fixed_input_per_million: Option<String>,
    default_fixed_output_per_million: Option<String>,
    default_fixed_cached_input_per_million: Option<String>,
    default_fixed_cache_write_per_million: Option<String>,
    default_fixed_input_nano: Option<i64>,
    default_fixed_output_nano: Option<i64>,
    default_fixed_cached_input_nano: Option<i64>,
    default_fixed_cache_write_nano: Option<i64>,
}

/// `POST /admin/api/settings` — **Admin-only** system settings mutation (§4.3).
///
/// If `default_markup_percent` / `default_markup_bps` or any `default_fixed_*` markup changes,
/// automatically recalculates selling prices for all `auto_markup_enabled` models!
async fn handle_admin_update_settings(
    State(state): State<WebState>,
    headers: HeaderMap,
    axum::Json(req): axum::Json<UpdateSettingsRequest>,
) -> Result<impl IntoResponse, Response> {
    let admin = require_admin(&state.store, &headers, true).await?;
    let mut pairs: Vec<(&str, String)> = Vec::new();
    let mut changed_default_markup = false;

    if let Some(v) = req.signup_enabled {
        pairs.push(("signup_enabled", v.to_string()));
    }
    if let Some(v) = req.public_models_endpoint {
        pairs.push(("public_models_endpoint", v.to_string()));
    }
    if let Some(v) = req.shadow_billing_enabled {
        pairs.push(("shadow_billing_enabled", v.to_string()));
    }
    if let Some(v) = req.affinity_enabled {
        pairs.push(("affinity_enabled", v.to_string()));
    }
    if let Some(v) = req.affinity_ttl_sec {
        pairs.push(("affinity_ttl_sec", v.max(60).to_string()));
    }
    if let Some(v) = req.auto_price_sync_enabled {
        pairs.push(("auto_price_sync_enabled", v.to_string()));
    }
    if let Some(v) = req.auto_price_sync_interval_sec {
        pairs.push(("auto_price_sync_interval_sec", v.max(60).to_string()));
    }
    if let Some(bps) = resolve_markup_bps(
        req.default_markup_bps,
        req.default_markup_percent.as_deref(),
    )? {
        pairs.push(("default_markup_bps", bps.to_string()));
        changed_default_markup = true;
    }
    if let Some(v) = resolve_fixed_bucket(
        req.default_fixed_input_nano,
        req.default_fixed_input_per_million.as_deref(),
    )? {
        pairs.push(("default_fixed_input_nano", v.to_string()));
        changed_default_markup = true;
    }
    if let Some(v) = resolve_fixed_bucket(
        req.default_fixed_output_nano,
        req.default_fixed_output_per_million.as_deref(),
    )? {
        pairs.push(("default_fixed_output_nano", v.to_string()));
        changed_default_markup = true;
    }
    if let Some(v) = resolve_fixed_bucket(
        req.default_fixed_cached_input_nano,
        req.default_fixed_cached_input_per_million.as_deref(),
    )? {
        pairs.push(("default_fixed_cached_input_nano", v.to_string()));
        changed_default_markup = true;
    }
    if let Some(v) = resolve_fixed_bucket(
        req.default_fixed_cache_write_nano,
        req.default_fixed_cache_write_per_million.as_deref(),
    )? {
        pairs.push(("default_fixed_cache_write_nano", v.to_string()));
        changed_default_markup = true;
    }

    let borrowed: Vec<(&str, &str)> = pairs.iter().map(|(k, v)| (*k, v.as_str())).collect();
    if !borrowed.is_empty() {
        state
            .store
            .update_settings(admin.user.id, &borrowed, None)
            .await
            .map_err(map_store_error)?;
    }

    let reprice = if changed_default_markup {
        Some(
            state
                .store
                .recompute_auto_markup_prices(Some(admin.user.id))
                .await
                .map_err(map_store_error)?,
        )
    } else {
        None
    };

    let settings: Value = serde_json::to_value(
        state
            .store
            .get_all_settings()
            .await
            .map_err(map_store_error)?,
    )
    .unwrap_or(Value::Null);

    Ok(axum::Json(json!({
        "ok": true,
        "settings": settings,
        "reprice": reprice,
    })))
}

async fn handle_admin_audit_log(
    State(state): State<WebState>,
    headers: HeaderMap,
) -> Result<impl IntoResponse, Response> {
    let _staff = require_staff(&state.store, &headers, false).await?;
    let logs = state
        .store
        .list_audit_logs(100)
        .await
        .map_err(map_store_error)?;
    Ok(axum::Json(json!({ "data": logs })))
}
