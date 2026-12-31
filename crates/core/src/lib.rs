//! Ostium domain primitives shared by the gateway, web app and store.
//!
//! * [`money`] — nano-USD integer money, RedPill rate formatting, and percentage basis points
//! * [`pricing`] — billable charges, cost/margin, hold planning, upstream `/models` price parsing, and auto-markup
//! * [`usage`] — OpenAI / Anthropic usage parsing, SSE stream accumulation, and token estimation
//! * [`affinity`] — cache-affinity session fingerprints and weighted rendezvous routing
//! * [`catalog`] — public RedPill-style `/v1/models` representation and ETag generation
//! * [`anthropic`] — Anthropic Messages request/response/SSE translation and count_tokens estimate

pub mod affinity;
pub mod anthropic;
pub mod catalog;
pub mod money;
pub mod pricing;
pub mod usage;

pub use money::{
    BPS_PER_100_PCT, NANO_PER_USD, NanoUsd, format_bps_as_percent, format_nano_usd,
    format_rate_per_million, format_rate_per_token, parse_percent_to_bps, parse_price_per_million,
    parse_rate_per_token, parse_usd_to_nano,
};
