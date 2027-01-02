//! `ostium-gateway` binary entrypoint (`api.<domain>` data-plane HTTP server).
//!
//! Environment variables:
//! - `OSTIUM_DATABASE_URL`: SQLite URL (default `sqlite://data/ostium.db`)
//! - `OSTIUM_ENCRYPTION_KEY`: 32-byte master key for decrypting provider API keys
//! - `OSTIUM_GATEWAY_BIND`: socket address to listen on (default `127.0.0.1:3000`)
//! - `RUST_LOG`: tracing filter (`debug` for verbose logs)
//!
//! Startup steps: init tracing → open shared store (runs embedded SQL migrations, including
//! `0002_control_plane.sql`) → load initial `CatalogSnapshot` → spawn background catalog-version
//! poller (2 s) and auto price-sync loop → bind Axum router with 8 MB body cap → graceful shutdown
//! on Ctrl+C (drains active connections).

use std::net::SocketAddr;

use ostium_gateway::{GatewayState, build_gateway_router};
use ostium_store::OstiumStore;
use ostium_store::crypto::EncryptionKey;
use tokio::net::TcpListener;

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| "ostium_gateway=info,ostium_store=info".into()),
        )
        .init();

    let db_url = std::env::var("OSTIUM_DATABASE_URL")
        .unwrap_or_else(|_| "sqlite://data/ostium.db".to_string());
    if let Some(path) = db_url.strip_prefix("sqlite://")
        && let Some(parent) = std::path::Path::new(path).parent()
        && !parent.as_os_str().is_empty()
    {
        std::fs::create_dir_all(parent)?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = std::fs::set_permissions(parent, std::fs::Permissions::from_mode(0o700));
        }
    }

    let enc_key = EncryptionKey::from_env_or_dev_default()?;
    let store = OstiumStore::connect(&db_url, enc_key).await?;
    if let Some(path) = db_url.strip_prefix("sqlite://") {
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            for suffix in ["", "-wal", "-shm"] {
                let p = format!("{path}{suffix}");
                if std::path::Path::new(&p).exists() {
                    let _ = std::fs::set_permissions(&p, std::fs::Permissions::from_mode(0o600));
                }
            }
        }
        let _ = path;
    }
    let state = GatewayState::new(store).await?;
    state.spawn_background_tasks();

    let bind_str =
        std::env::var("OSTIUM_GATEWAY_BIND").unwrap_or_else(|_| "127.0.0.1:3000".to_string());
    let addr: SocketAddr = bind_str.parse()?;
    let listener = TcpListener::bind(addr).await?;
    tracing::info!("ostium-gateway listening on http://{addr}");

    let app = build_gateway_router(state);
    axum::serve(listener, app)
        .with_graceful_shutdown(shutdown_signal())
        .await?;

    Ok(())
}

async fn shutdown_signal() {
    let ctrl_c = async {
        let _ = tokio::signal::ctrl_c().await;
    };
    #[cfg(unix)]
    let terminate = async {
        if let Ok(mut sig) =
            tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
        {
            sig.recv().await;
        }
    };
    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();
    tokio::select! {
        _ = ctrl_c => {},
        _ = terminate => {},
    }
    tracing::info!("ostium-gateway shutting down gracefully...");
}
