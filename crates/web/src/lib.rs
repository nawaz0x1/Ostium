//! `ostium-web` library entrypoint.
//!
//! Exposes [`WebState`] and [`build_web_router`] so end-to-end integration tests can exercise the
//! full control-plane + data-plane system against a shared SQLite database.

pub mod auth;
pub mod routes;
pub mod ui;

pub use routes::{WebState, build_web_router};
