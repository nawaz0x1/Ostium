//! `ostium-web` binary entrypoint (`<domain>` & `app.<domain>` control-plane HTTP server).
//!
//! Environment variables:
//! - `OSTIUM_DATABASE_URL`: SQLite URL (default: `sqlite://data/ostium.db`)
//! - `OSTIUM_ENCRYPTION_KEY`: 32-byte master key for encrypting provider API keys
//! - `OSTIUM_WEB_BIND`: socket address to listen on (default: `127.0.0.1:3001`)
//! - `OSTIUM_ADMIN_EMAIL` + `OSTIUM_ADMIN_PASSWORD`: optional initial admin seed on first boot
//! - `OSTIUM_SECURE_COOKIES`: set to `true` behind HTTPS reverse proxy (default: `false` on loopback)

use std::net::SocketAddr;

use ostium_store::OstiumStore;
use ostium_store::crypto::EncryptionKey;
use ostium_web::{WebState, build_web_router};
use tokio::net::TcpListener;

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| "ostium_web=info,ostium_store=info".into()),
        )
        .init();

    let db_url = std::env::var("OSTIUM_DATABASE_URL")
        .unwrap_or_else(|_| "sqlite://data/ostium.db".to_string());
    if let Some(path) = db_url.strip_prefix("sqlite://")
        && let Some(parent) = std::path::Path::new(path).parent()
        && !parent.as_os_str().is_empty()
    {
        std::fs::create_dir_all(parent)?;
    }

    let enc_key = EncryptionKey::from_env_or_dev_default();
    let store = OstiumStore::connect(&db_url, enc_key).await?;

    if let (Ok(admin_email), Ok(admin_pw)) = (
        std::env::var("OSTIUM_ADMIN_EMAIL"),
        std::env::var("OSTIUM_ADMIN_PASSWORD"),
    )
        && !admin_email.trim().is_empty()
        && !admin_pw.is_empty()
    {
        let seeded = store.seed_admin_if_needed(&admin_email, &admin_pw).await?;
        tracing::info!(email = %seeded.email, id = seeded.id, "ensured initial admin user");
    }

    let secure_cookies = std::env::var("OSTIUM_SECURE_COOKIES")
        .map(|v| matches!(v.trim(), "true" | "1" | "yes"))
        .unwrap_or(false);

    let state = WebState::new(store, secure_cookies);
    let bind_str =
        std::env::var("OSTIUM_WEB_BIND").unwrap_or_else(|_| "127.0.0.1:3001".to_string());
    let addr: SocketAddr = bind_str.parse()?;
    let listener = TcpListener::bind(addr).await?;
    tracing::info!("ostium-web listening on http://{addr}");

    let app = build_web_router(state);
    axum::serve(listener, app)
        .with_graceful_shutdown(shutdown_signal())
        .await?;

    Ok(())
}

async fn shutdown_signal() {
    let _ = tokio::signal::ctrl_c().await;
    tracing::info!("ostium-web shutting down gracefully...");
}
