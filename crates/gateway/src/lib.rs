//! `ostium-gateway` library entrypoint.
//!
//! Exposes [`GatewayState`], [`build_gateway_router`], and [`sync`] so integration tests and the
//! `ostium-gateway` binary share the exact same production code paths.

pub mod routes;
pub mod state;
pub mod sync;
pub mod url_policy;

pub use routes::build_gateway_router;
pub use state::GatewayState;
