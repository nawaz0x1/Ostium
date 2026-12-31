//! Session cookie parsing, CSRF verification, and server-side RBAC helpers (§4.3–4.4, §8).
//!
//! # Security rules for future agents
//! - Browser sessions use an `HttpOnly; SameSite=Lax; Path=/` cookie (`ostium_session`) holding a
//!   256-bit random hex token; SQLite stores **only** its SHA-256 hash (`sessions.token_hash`).
//! - Every state-changing request (`POST` / `PUT` / `PATCH` / `DELETE`) authenticated via session
//!   cookie must present the matching CSRF token in the `X-CSRF-Token` header (or `_csrf` cookie
//!   double-submit header) whose SHA-256 matches `sessions.csrf_token_hash`.
//! - Role checks (`require_user`, `require_staff`, `require_admin`) are enforced server-side on
//!   every route:
//!   - `Role::Maintainer` can manage providers, sync prices, configure auto-markup/catalog, and
//!     adjust user credits, **but cannot** promote/demote staff or mutate global system settings.
//!   - `Role::Admin` has full control, subject to the last-active-admin guard in `OstiumStore`.

use axum::http::{HeaderMap, HeaderValue, StatusCode, header};
use axum::response::{IntoResponse, Response};
use ostium_store::OstiumStore;
use ostium_store::crypto::sha256_hex;
use ostium_store::models::SessionAuth;
use serde_json::json;

pub const SESSION_COOKIE_NAME: &str = "ostium_session";
pub const CSRF_COOKIE_NAME: &str = "ostium_csrf";
pub const SESSION_TTL_SEC: i64 = 7 * 24 * 3600;

pub fn extract_cookie(headers: &HeaderMap, name: &str) -> Option<String> {
    for val in headers.get_all(header::COOKIE) {
        let Ok(raw) = val.to_str() else {
            continue;
        };
        for pair in raw.split(';') {
            if let Some((k, v)) = pair.trim().split_once('=')
                && k.trim() == name
            {
                let v = v.trim();
                if !v.is_empty() {
                    return Some(v.to_string());
                }
            }
        }
    }
    None
}

pub fn attach_session_cookies(
    headers: &mut HeaderMap,
    session_token: &str,
    csrf_token: &str,
    secure: bool,
) {
    let sec_flag = if secure { "; Secure" } else { "" };
    let sess_cookie = format!(
        "{SESSION_COOKIE_NAME}={session_token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL_SEC}{sec_flag}"
    );
    // CSRF cookie is readable by same-origin JS/HTMX so it can echo `X-CSRF-Token` on mutations.
    let csrf_cookie = format!(
        "{CSRF_COOKIE_NAME}={csrf_token}; Path=/; SameSite=Lax; Max-Age={SESSION_TTL_SEC}{sec_flag}"
    );
    if let Ok(v) = HeaderValue::from_str(&sess_cookie) {
        headers.append(header::SET_COOKIE, v);
    }
    if let Ok(v) = HeaderValue::from_str(&csrf_cookie) {
        headers.append(header::SET_COOKIE, v);
    }
}

pub fn clear_session_cookies(headers: &mut HeaderMap) {
    let clear_sess = format!("{SESSION_COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0");
    let clear_csrf = format!("{CSRF_COOKIE_NAME}=; Path=/; SameSite=Lax; Max-Age=0");
    if let Ok(v) = HeaderValue::from_str(&clear_sess) {
        headers.append(header::SET_COOKIE, v);
    }
    if let Ok(v) = HeaderValue::from_str(&clear_csrf) {
        headers.append(header::SET_COOKIE, v);
    }
}

pub fn web_json_error(status: StatusCode, msg: &str) -> Response {
    (status, axum::Json(json!({ "error": msg }))).into_response()
}

/// Loads the active session and optionally validates `X-CSRF-Token` for mutating requests.
pub async fn require_user(
    store: &OstiumStore,
    headers: &HeaderMap,
    verify_csrf: bool,
) -> Result<SessionAuth, Response> {
    let Some(raw_token) = extract_cookie(headers, SESSION_COOKIE_NAME) else {
        return Err(web_json_error(
            StatusCode::UNAUTHORIZED,
            "authentication required",
        ));
    };
    let auth = match store.authenticate_session(&raw_token).await {
        Ok(Some(a)) => a,
        Ok(None) => {
            return Err(web_json_error(
                StatusCode::UNAUTHORIZED,
                "invalid or expired session",
            ));
        }
        Err(e) => {
            tracing::error!("session lookup error: {e}");
            return Err(web_json_error(
                StatusCode::INTERNAL_SERVER_ERROR,
                "internal session error",
            ));
        }
    };

    if verify_csrf {
        let provided = headers
            .get("X-CSRF-Token")
            .and_then(|v| v.to_str().ok())
            .map(str::trim)
            .unwrap_or("");
        if provided.is_empty() || sha256_hex(provided) != auth.csrf_token_hash {
            return Err(web_json_error(
                StatusCode::FORBIDDEN,
                "missing or invalid X-CSRF-Token header",
            ));
        }
    }

    Ok(auth)
}

/// Requires `Role::Maintainer` or `Role::Admin` (§4.3).
pub async fn require_staff(
    store: &OstiumStore,
    headers: &HeaderMap,
    verify_csrf: bool,
) -> Result<SessionAuth, Response> {
    let auth = require_user(store, headers, verify_csrf).await?;
    if !auth.user.role.is_staff() {
        return Err(web_json_error(
            StatusCode::FORBIDDEN,
            "staff privileges (maintainer or admin) required",
        ));
    }
    Ok(auth)
}

/// Requires `Role::Admin` exclusively (for staff role changes and global system settings, §4.3).
pub async fn require_admin(
    store: &OstiumStore,
    headers: &HeaderMap,
    verify_csrf: bool,
) -> Result<SessionAuth, Response> {
    let auth = require_user(store, headers, verify_csrf).await?;
    if !auth.user.role.is_admin() {
        return Err(web_json_error(
            StatusCode::FORBIDDEN,
            "admin privileges required",
        ));
    }
    Ok(auth)
}
