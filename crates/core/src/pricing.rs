//! Pricing, charge/cost/margin settlement math, balance holds, upstream `/models`
//! price extraction, and automatic percentage + fixed-point markup computation.
//!
//! # Section Map
//! - `TokenRates` / `compute_settlement`: per-bucket integer cost, charge and margin math.
//! - `plan_hold`: conservative balance hold + affordable `max_tokens` clamp (402 policy).
//! - `AutoPriceBasis` / `AutoMarkupPolicy` / `compute_auto_markup_rates`: Max/Weighted target
//!   aggregation, round-half-up percentage markup + fixed per-bucket add-ons, missing-cost guard.
//! - `extract_upstream_model_rates` / `parse_upstream_models_payload`: RedPill/OpenRouter,
//!   `pricing_per_million`, LiteLLM, and Relace modality-array parsing (`input_modalities[].pricing[]`).
//!
//! Python parity: `webapp/ostium_web/pricing.py`; gateway sync: `crates/gateway/src/sync.rs`,
//! `webapp/ostium_web/sync.py`; store repricing: `crates/store/src/lib.rs`,
//! `webapp/ostium_web/store.py`. Tests: `crates/core/src/pricing.rs` + `webapp/tests/test_core_units.py`.

use serde::{Deserialize, Serialize};
use serde_json::Value;
use thiserror::Error;

use crate::money::{BPS_PER_100_PCT, parse_price_per_million, parse_rate_per_token};
use crate::usage::BillableUsage;

#[derive(Debug, Error, PartialEq, Eq)]
pub enum PricingError {
    #[error("markup basis points cannot be negative: {0}")]
    NegativeMarkup(i64),
    #[error("fixed-point markup cannot be negative: {0} nano-USD")]
    NegativeFixedMarkup(i64),
    #[error("numeric overflow during pricing calculation")]
    Overflow,
    #[error(
        "insufficient balance: required at least {required_nano} nano-USD, available {available_nano} nano-USD"
    )]
    InsufficientBalance {
        available_nano: i64,
        required_nano: i64,
    },
}

/// Per-token rates in nano-USD (`1 USD = 1_000_000_000 nano`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub struct TokenRates {
    pub input_nano: i64,
    pub output_nano: i64,
    pub cached_input_nano: i64,
    pub cache_write_nano: i64,
}

impl TokenRates {
    pub const ZERO: TokenRates = TokenRates {
        input_nano: 0,
        output_nano: 0,
        cached_input_nano: 0,
        cache_write_nano: 0,
    };

    pub fn is_zero(&self) -> bool {
        self.input_nano == 0
            && self.output_nano == 0
            && self.cached_input_nano == 0
            && self.cache_write_nano == 0
    }

    /// Computes exact total amount in nano-USD for a token breakdown using `i128` intermediates.
    pub fn compute_amount(&self, usage: &BillableUsage) -> Result<i64, PricingError> {
        let total = i128::from(usage.input_tokens) * i128::from(self.input_nano)
            + i128::from(usage.cached_input_tokens) * i128::from(self.cached_input_nano)
            + i128::from(usage.cache_write_tokens) * i128::from(self.cache_write_nano)
            + i128::from(usage.output_tokens) * i128::from(self.output_nano);
        i64::try_from(total).map_err(|_| PricingError::Overflow)
    }

    /// Returns true if any bucket on `self` (selling price) is strictly lower than `cost`.
    pub fn has_negative_margin_against(&self, cost: &TokenRates) -> bool {
        self.input_nano < cost.input_nano
            || self.output_nano < cost.output_nano
            || self.cached_input_nano < cost.cached_input_nano
            || self.cache_write_nano < cost.cache_write_nano
    }
}

/// Complete financial calculation for one completed request.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub struct SettlementQuote {
    pub charge_nano: i64,
    pub cost_nano: i64,
    pub margin_nano: i64,
}

/// Computes `charge_nano`, `cost_nano`, and `margin_nano` in exact integer math.
pub fn compute_settlement(
    usage: &BillableUsage,
    sell: &TokenRates,
    cost: &TokenRates,
) -> Result<SettlementQuote, PricingError> {
    let charge_nano = sell.compute_amount(usage)?;
    let cost_nano = cost.compute_amount(usage)?;
    let margin = i128::from(charge_nano) - i128::from(cost_nano);
    let margin_nano = i64::try_from(margin).map_err(|_| PricingError::Overflow)?;
    Ok(SettlementQuote {
        charge_nano,
        cost_nano,
        margin_nano,
    })
}

/// Parameters for pre-authorizing a balance hold (§6.5).
#[derive(Debug, Clone, Copy)]
pub struct HoldConfig {
    pub default_max_tokens: u64,
    pub min_output_floor: u64,
    pub fixed_buffer_nano: i64,
    pub max_hold_per_request_nano: i64,
}

impl Default for HoldConfig {
    fn default() -> Self {
        Self {
            default_max_tokens: 4096,
            min_output_floor: 16,
            fixed_buffer_nano: 1_000,
            max_hold_per_request_nano: 50_000_000_000, // $50 cap per single hold
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct HoldPlan {
    pub hold_nano: i64,
    pub effective_max_tokens: u64,
    pub clamped_max_tokens: bool,
}

/// Plans the balance hold and effective `max_tokens` clamp for a request (§6.5).
pub fn plan_hold(
    available_nano: i64,
    prompt_est_tokens: u64,
    requested_max_tokens: Option<u64>,
    model_max_output_tokens: Option<u64>,
    sell: &TokenRates,
    cfg: &HoldConfig,
) -> Result<HoldPlan, PricingError> {
    let desired_max = requested_max_tokens.unwrap_or(cfg.default_max_tokens);
    let capped_max = match model_max_output_tokens {
        Some(limit) if limit > 0 => desired_max.min(limit),
        _ => desired_max,
    };

    if sell.is_zero() {
        return Ok(HoldPlan {
            hold_nano: 0,
            effective_max_tokens: capped_max,
            clamped_max_tokens: requested_max_tokens.is_some_and(|r| capped_max < r),
        });
    }

    let base_prompt_nano = i128::from(prompt_est_tokens) * i128::from(sell.input_nano.max(0))
        + i128::from(cfg.fixed_buffer_nano.max(0));
    let floor_tokens = cfg.min_output_floor.min(capped_max.max(1));
    let min_required =
        base_prompt_nano + i128::from(floor_tokens) * i128::from(sell.output_nano.max(0));
    let min_required_i64 = i64::try_from(min_required).map_err(|_| PricingError::Overflow)?;

    if available_nano <= 0 || i128::from(available_nano) < min_required {
        return Err(PricingError::InsufficientBalance {
            available_nano,
            required_nano: min_required_i64,
        });
    }

    let effective_max_tokens = if sell.output_nano <= 0 {
        capped_max
    } else {
        let remaining_for_output = i128::from(available_nano) - base_prompt_nano;
        let affordable =
            u64::try_from(remaining_for_output / i128::from(sell.output_nano)).unwrap_or(u64::MAX);
        capped_max.min(affordable)
    };

    let raw_hold =
        base_prompt_nano + i128::from(effective_max_tokens) * i128::from(sell.output_nano.max(0));
    let capped_hold = raw_hold.min(i128::from(cfg.max_hold_per_request_nano));
    let hold_nano = i64::try_from(capped_hold)
        .map_err(|_| PricingError::Overflow)?
        .min(available_nano);

    Ok(HoldPlan {
        hold_nano,
        effective_max_tokens,
        clamped_max_tokens: effective_max_tokens < desired_max,
    })
}

// ── Automatic provider price sync & percentage markup (§6.8) ────────────────

/// Strategy for combining costs when a public model has multiple active upstream targets.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AutoPriceBasis {
    /// Uses the maximum cost per token bucket across active targets so no route or
    /// failover target ever sells below upstream cost.
    #[default]
    Max,
    /// Uses the weight-averaged cost across active targets (rounded half-up).
    Weighted,
}

impl AutoPriceBasis {
    pub fn as_str(self) -> &'static str {
        match self {
            AutoPriceBasis::Max => "max",
            AutoPriceBasis::Weighted => "weighted",
        }
    }

    pub fn parse(s: &str) -> Option<Self> {
        match s.trim() {
            "max" => Some(AutoPriceBasis::Max),
            "weighted" => Some(AutoPriceBasis::Weighted),
            _ => None,
        }
    }
}

/// One active target's upstream cost and routing weight for auto-markup calculation.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct TargetCostInput {
    pub cost: TokenRates,
    pub weight: u32,
}

/// Outcome of computing automatic percentage-marked-up selling prices for a public model.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AutoMarkupDecision {
    /// Selling price changed — caller should append a new `model_prices(source='auto_markup')`
    /// row and bump `catalog_version`.
    Updated(TokenRates),
    /// Computed price equals the model's current effective selling price — no DB write needed.
    Unchanged(TokenRates),
    /// Model has no active targets with `weight > 0`.
    SkippedNoTargets,
    /// Active targets report `$0` for both input and output cost, so auto-markup refuses
    /// to overwrite an existing non-zero price with `$0`.
    SkippedMissingUpstreamCost,
}

/// Combined automatic markup policy (§6.8):
/// - Percentage markup in basis points (`markup_bps`, default `5000` = `50.00%`).
/// - Fixed-point per-token add-on in nano-USD (`fixed_nano`, entered in USD per 1M tokens for
///   `input`, `output`, `cached_input`, and `cache_write`).
///
/// Formula per bucket:
/// `sell_nano = round_half_up(base_cost_nano * (10_000 + markup_bps) / 10_000) + fixed_bucket_nano`
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct AutoMarkupPolicy {
    pub markup_bps: i64,
    pub fixed_nano: TokenRates,
}

impl Default for AutoMarkupPolicy {
    fn default() -> Self {
        Self {
            markup_bps: 5_000, // 50.00% default markup
            fixed_nano: TokenRates::ZERO,
        }
    }
}

impl AutoMarkupPolicy {
    pub const fn pct_only(markup_bps: i64) -> Self {
        Self {
            markup_bps,
            fixed_nano: TokenRates::ZERO,
        }
    }

    pub fn validate(&self) -> Result<(), PricingError> {
        if self.markup_bps < 0 {
            return Err(PricingError::NegativeMarkup(self.markup_bps));
        }
        for v in [
            self.fixed_nano.input_nano,
            self.fixed_nano.output_nano,
            self.fixed_nano.cached_input_nano,
            self.fixed_nano.cache_write_nano,
        ] {
            if v < 0 {
                return Err(PricingError::NegativeFixedMarkup(v));
            }
        }
        Ok(())
    }
}

/// Applies an integer basis-point percentage markup (`100 bps = 1%`, `5000 bps = 50%`)
/// to a single nano-USD per-token rate, rounded half-up.
pub fn apply_markup_bps(cost_nano: i64, markup_bps: i64) -> Result<i64, PricingError> {
    if markup_bps < 0 {
        return Err(PricingError::NegativeMarkup(markup_bps));
    }
    if cost_nano <= 0 {
        return Ok(0);
    }
    let multiplier = i128::from(BPS_PER_100_PCT) + i128::from(markup_bps);
    let numer = i128::from(cost_nano)
        .checked_mul(multiplier)
        .and_then(|v| v.checked_add(i128::from(BPS_PER_100_PCT / 2)))
        .ok_or(PricingError::Overflow)?;
    let marked_up = numer / i128::from(BPS_PER_100_PCT);
    i64::try_from(marked_up).map_err(|_| PricingError::Overflow)
}

/// Applies both percentage markup (`markup_bps`) and fixed-point per-bucket add-on (`fixed_nano`)
/// to a single token bucket (`base_cost * (1 + pct) + fixed`).
pub fn apply_hybrid_markup_bucket(
    cost_nano: i64,
    markup_bps: i64,
    fixed_nano: i64,
) -> Result<i64, PricingError> {
    if fixed_nano < 0 {
        return Err(PricingError::NegativeFixedMarkup(fixed_nano));
    }
    let pct_part = apply_markup_bps(cost_nano, markup_bps)?;
    pct_part
        .checked_add(fixed_nano)
        .ok_or(PricingError::Overflow)
}

/// Applies `markup_bps` (with zero fixed add-on) to all four token buckets of a `TokenRates`.
pub fn apply_markup_to_rates(
    base: &TokenRates,
    markup_bps: i64,
) -> Result<TokenRates, PricingError> {
    apply_markup_policy_to_rates(base, &AutoMarkupPolicy::pct_only(markup_bps))
}

/// Applies a full [`AutoMarkupPolicy`] (percentage markup + fixed-point add-ons for `input`,
/// `output`, `cached_input`, and `cache_write`) to `base` cost rates.
pub fn apply_markup_policy_to_rates(
    base: &TokenRates,
    policy: &AutoMarkupPolicy,
) -> Result<TokenRates, PricingError> {
    policy.validate()?;
    Ok(TokenRates {
        input_nano: apply_hybrid_markup_bucket(
            base.input_nano,
            policy.markup_bps,
            policy.fixed_nano.input_nano,
        )?,
        output_nano: apply_hybrid_markup_bucket(
            base.output_nano,
            policy.markup_bps,
            policy.fixed_nano.output_nano,
        )?,
        cached_input_nano: apply_hybrid_markup_bucket(
            base.cached_input_nano,
            policy.markup_bps,
            policy.fixed_nano.cached_input_nano,
        )?,
        cache_write_nano: apply_hybrid_markup_bucket(
            base.cache_write_nano,
            policy.markup_bps,
            policy.fixed_nano.cache_write_nano,
        )?,
    })
}

/// Computes the new selling `TokenRates` for an auto-priced public model from its active targets
/// using `policy` (percentage markup + fixed-point `in`/`out`/`cached` add-ons).
pub fn compute_auto_markup_rates(
    targets: &[TargetCostInput],
    basis: AutoPriceBasis,
    policy: &AutoMarkupPolicy,
    existing_sell: Option<TokenRates>,
    allow_zero_free: bool,
) -> Result<AutoMarkupDecision, PricingError> {
    policy.validate()?;
    let active: Vec<&TargetCostInput> = targets.iter().filter(|t| t.weight > 0).collect();
    if active.is_empty() {
        return Ok(AutoMarkupDecision::SkippedNoTargets);
    }

    let base = match basis {
        AutoPriceBasis::Max => TokenRates {
            input_nano: active
                .iter()
                .map(|t| t.cost.input_nano.max(0))
                .max()
                .unwrap_or(0),
            output_nano: active
                .iter()
                .map(|t| t.cost.output_nano.max(0))
                .max()
                .unwrap_or(0),
            cached_input_nano: active
                .iter()
                .map(|t| t.cost.cached_input_nano.max(0))
                .max()
                .unwrap_or(0),
            cache_write_nano: active
                .iter()
                .map(|t| t.cost.cache_write_nano.max(0))
                .max()
                .unwrap_or(0),
        },
        AutoPriceBasis::Weighted => {
            let total_w: i128 = active.iter().map(|t| i128::from(t.weight)).sum();
            let weighted_bucket = |f: fn(&TokenRates) -> i64| -> Result<i64, PricingError> {
                let sum: i128 = active
                    .iter()
                    .map(|t| i128::from(f(&t.cost).max(0)) * i128::from(t.weight))
                    .sum();
                let avg = (sum + total_w / 2) / total_w;
                i64::try_from(avg).map_err(|_| PricingError::Overflow)
            };
            TokenRates {
                input_nano: weighted_bucket(|r| r.input_nano)?,
                output_nano: weighted_bucket(|r| r.output_nano)?,
                cached_input_nano: weighted_bucket(|r| r.cached_input_nano)?,
                cache_write_nano: weighted_bucket(|r| r.cache_write_nano)?,
            }
        }
    };

    if base.input_nano == 0 && base.output_nano == 0 && !allow_zero_free {
        return Ok(AutoMarkupDecision::SkippedMissingUpstreamCost);
    }

    let computed = apply_markup_policy_to_rates(&base, policy)?;
    if existing_sell == Some(computed) {
        Ok(AutoMarkupDecision::Unchanged(computed))
    } else {
        Ok(AutoMarkupDecision::Updated(computed))
    }
}

// ── Upstream `/models` response parsing ─────────────────────────────────────

/// Parsed metadata and optional cost rates for one model from `GET {provider.base_url}/models`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct UpstreamModelInfo {
    pub upstream_model_id: String,
    pub display_name: Option<String>,
    pub context_length: Option<i64>,
    pub max_output_tokens: Option<i64>,
    /// Present only when the upstream payload actually reported pricing fields.
    pub reported_cost: Option<TokenRates>,
}

fn json_val_to_rate_per_token(v: &Value) -> Option<i64> {
    match v {
        Value::String(s) => parse_rate_per_token(s).ok(),
        Value::Number(n) => parse_rate_per_token(&n.to_string()).ok(),
        _ => None,
    }
}

fn json_val_to_rate_per_million(v: &Value) -> Option<i64> {
    match v {
        Value::String(s) => parse_price_per_million(s).ok(),
        Value::Number(n) => parse_price_per_million(&n.to_string()).ok(),
        _ => None,
    }
}

fn first_rate<F>(obj: &serde_json::Map<String, Value>, keys: &[&str], parse_fn: F) -> Option<i64>
where
    F: Fn(&Value) -> Option<i64>,
{
    for key in keys {
        if let Some(val) = obj.get(*key)
            && !val.is_null()
            && let Some(rate) = parse_fn(val)
        {
            return Some(rate);
        }
    }
    None
}

/// Extracts `TokenRates` from an upstream model JSON object if pricing is reported.
///
/// Supports:
/// - RedPill / OpenRouter / Relace `pricing.{prompt, completion, input_cache_read, input_cache_write}`
/// - `pricing.{input, output, cached_input, cache_write}` (USD per token)
/// - `pricing_per_million.{prompt/input, completion/output, ...}` (USD per 1M tokens)
/// - LiteLLM top-level `input_cost_per_token`, `output_cost_per_token`, etc.
pub fn extract_upstream_model_rates(item: &Value) -> Option<TokenRates> {
    let obj = item.as_object()?;

    if let Some(pricing) = obj.get("pricing").and_then(|v| v.as_object()) {
        let input = first_rate(
            pricing,
            &["prompt", "input", "input_cost_per_token"],
            json_val_to_rate_per_token,
        );
        let output = first_rate(
            pricing,
            &["completion", "output", "output_cost_per_token"],
            json_val_to_rate_per_token,
        );
        let cached = first_rate(
            pricing,
            &[
                "input_cache_read",
                "cached_input",
                "cache_read",
                "prompt_cache_read",
            ],
            json_val_to_rate_per_token,
        );
        let cache_write = first_rate(
            pricing,
            &["input_cache_write", "cache_write", "prompt_cache_write"],
            json_val_to_rate_per_token,
        );
        if input.is_some() || output.is_some() {
            return Some(TokenRates {
                input_nano: input.unwrap_or(0),
                output_nano: output.unwrap_or(0),
                cached_input_nano: cached.unwrap_or(0),
                cache_write_nano: cache_write.unwrap_or(0),
            });
        }
    }

    if let Some(ppm) = obj.get("pricing_per_million").and_then(|v| v.as_object()) {
        let input = first_rate(ppm, &["prompt", "input"], json_val_to_rate_per_million);
        let output = first_rate(ppm, &["completion", "output"], json_val_to_rate_per_million);
        let cached = first_rate(
            ppm,
            &["input_cache_read", "cached_input", "cache_read"],
            json_val_to_rate_per_million,
        );
        let cache_write = first_rate(
            ppm,
            &["input_cache_write", "cache_write"],
            json_val_to_rate_per_million,
        );
        if input.is_some() || output.is_some() {
            return Some(TokenRates {
                input_nano: input.unwrap_or(0),
                output_nano: output.unwrap_or(0),
                cached_input_nano: cached.unwrap_or(0),
                cache_write_nano: cache_write.unwrap_or(0),
            });
        }
    }

    // Relace / rich-modality schema:
    // `input_modalities[].pricing[]` and `output_modalities[].pricing[]` arrays of
    // `{"type": "prompt"|"cached_prompt"|"completion", "unit": "token", "cost_usd": "..."}`.
    if let Some(rates) = extract_modality_array_rates(obj) {
        return Some(rates);
    }

    // LiteLLM / flat per-token fields on the model object itself
    let flat_in = first_rate(obj, &["input_cost_per_token"], json_val_to_rate_per_token);
    let flat_out = first_rate(obj, &["output_cost_per_token"], json_val_to_rate_per_token);
    if flat_in.is_some() || flat_out.is_some() {
        let flat_cached = first_rate(
            obj,
            &["cache_read_input_token_cost", "cached_input_cost_per_token"],
            json_val_to_rate_per_token,
        );
        let flat_write = first_rate(
            obj,
            &[
                "cache_creation_input_token_cost",
                "cache_write_cost_per_token",
            ],
            json_val_to_rate_per_token,
        );
        return Some(TokenRates {
            input_nano: flat_in.unwrap_or(0),
            output_nano: flat_out.unwrap_or(0),
            cached_input_nano: flat_cached.unwrap_or(0),
            cache_write_nano: flat_write.unwrap_or(0),
        });
    }

    None
}

/// Parses one Relace-style modality pricing entry (`{"type": "...", "unit": "token",
/// "cost_usd": "0.0000001"}`) into nano-USD per token. If an upstream reports a per-million
/// unit instead of per-token, it is converted via [`parse_price_per_million`].
fn modality_pricing_entry_rate(entry: &Value) -> Option<i64> {
    let obj = entry.as_object()?;
    let cost_val = obj.get("cost_usd")?;
    let unit = obj
        .get("unit")
        .and_then(|v| v.as_str())
        .unwrap_or("token")
        .to_ascii_lowercase();
    let per_million = matches!(
        unit.as_str(),
        "1m" | "million" | "per_million" | "per_1m" | "usd_per_1m"
    );
    if per_million {
        json_val_to_rate_per_million(cost_val)
    } else {
        json_val_to_rate_per_token(cost_val)
    }
}

/// Extracts pricing from Relace-style `input_modalities[]` / `output_modalities[]` arrays
/// whose entries carry a `pricing: [{type, unit, cost_usd}, ...]` list.
///
/// Supported pricing `type` values (lowercase):
/// - input: `prompt`, `input`, `input_cache_read`, `cached_prompt`, `cache_read`
/// - cached input: `cached_prompt`, `cached_input`, `cache_read`, `input_cache_read`
/// - cache write: `cache_write`, `cache_creation`, `input_cache_write`
/// - output: `completion`, `output`
fn extract_modality_array_rates(obj: &serde_json::Map<String, Value>) -> Option<TokenRates> {
    let mut input = None;
    let mut output = None;
    let mut cached = None;
    let mut cache_write = None;

    let mut visit_modalities = |key: &str, is_output: bool| {
        let Some(items) = obj.get(key).and_then(|v| v.as_array()) else {
            return;
        };
        for modality in items {
            let Some(pricing) = modality.get("pricing").and_then(|v| v.as_array()) else {
                continue;
            };
            for entry in pricing {
                let Some(kind) = entry
                    .get("type")
                    .and_then(|v| v.as_str())
                    .map(str::to_ascii_lowercase)
                else {
                    continue;
                };
                let Some(rate) = modality_pricing_entry_rate(entry) else {
                    continue;
                };
                match kind.as_str() {
                    "prompt" | "input" if !is_output => {
                        input = Some(input.map_or(rate, |old: i64| old.max(rate)));
                    }
                    "completion" | "output" if is_output => {
                        output = Some(output.map_or(rate, |old: i64| old.max(rate)));
                    }
                    "cached_prompt" | "cached_input" | "cache_read" | "input_cache_read" => {
                        cached = Some(cached.map_or(rate, |old: i64| old.max(rate)));
                    }
                    "cache_write" | "cache_creation" | "input_cache_write" => {
                        cache_write = Some(cache_write.map_or(rate, |old: i64| old.max(rate)));
                    }
                    _ => {}
                }
            }
        }
    };

    visit_modalities("input_modalities", false);
    visit_modalities("output_modalities", true);

    if input.is_none() && output.is_none() {
        return None;
    }
    Some(TokenRates {
        input_nano: input.unwrap_or(0),
        output_nano: output.unwrap_or(0),
        cached_input_nano: cached.unwrap_or(0),
        cache_write_nano: cache_write.unwrap_or(0),
    })
}

/// Extracts the maximum context length from Relace-style
/// `input_modalities[].supported_inputs.max_context_length.value` fields.
fn extract_modality_context_length(obj: &serde_json::Map<String, Value>) -> Option<i64> {
    let items = obj.get("input_modalities").and_then(|v| v.as_array())?;
    items
        .iter()
        .filter_map(|m| {
            m.get("supported_inputs")
                .and_then(|si| si.get("max_context_length"))
                .and_then(|mc| mc.get("value"))
                .and_then(|v| v.as_i64())
        })
        .filter(|&v| v > 0)
        .max()
}

/// Extracts the maximum output length from Relace-style
/// `output_modalities[].max_length.value` fields.
fn extract_modality_max_output_length(obj: &serde_json::Map<String, Value>) -> Option<i64> {
    let items = obj.get("output_modalities").and_then(|v| v.as_array())?;
    items
        .iter()
        .filter_map(|m| {
            m.get("max_length")
                .and_then(|ml| ml.get("value"))
                .and_then(|v| v.as_i64())
        })
        .filter(|&v| v > 0)
        .max()
}

/// Parses a `GET {base_url}/models` JSON payload (`{"data": [...]}` or `[...]`).
pub fn parse_upstream_models_payload(payload: &Value) -> Vec<UpstreamModelInfo> {
    let items = if let Some(arr) = payload.get("data").and_then(|v| v.as_array()) {
        arr
    } else if let Some(arr) = payload.as_array() {
        arr
    } else {
        return Vec::new();
    };

    let mut out = Vec::with_capacity(items.len());
    for item in items {
        let Some(obj) = item.as_object() else {
            continue;
        };
        let Some(id) = obj.get("id").and_then(|v| v.as_str()).map(str::trim) else {
            continue;
        };
        if id.is_empty() {
            continue;
        }
        let display_name = obj
            .get("name")
            .or_else(|| obj.get("display_name"))
            .and_then(|v| v.as_str())
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty());

        let context_length = obj
            .get("context_length")
            .or_else(|| obj.get("max_input_tokens"))
            .and_then(|v| v.as_i64())
            .filter(|&n| n > 0)
            .or_else(|| extract_modality_context_length(obj));

        let max_output_tokens = obj
            .get("max_output_length")
            .or_else(|| obj.get("max_output_tokens"))
            .or_else(|| obj.get("max_completion_tokens"))
            .or_else(|| {
                obj.get("top_provider")
                    .and_then(|tp| tp.get("max_completion_tokens"))
            })
            .and_then(|v| v.as_i64())
            .filter(|&n| n > 0)
            .or_else(|| extract_modality_max_output_length(obj));

        out.push(UpstreamModelInfo {
            upstream_model_id: id.to_string(),
            display_name,
            context_length,
            max_output_tokens,
            reported_cost: extract_upstream_model_rates(item),
        });
    }
    out
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    #[test]
    fn settlement_charge_cost_and_margin_are_exact() {
        let usage = BillableUsage {
            input_tokens: 1_000,
            cached_input_tokens: 9_000,
            cache_write_tokens: 0,
            output_tokens: 500,
            reasoning_tokens: 200,
            total_tokens: 10_500,
            estimated: false,
        };
        let sell = TokenRates {
            input_nano: 200,       // $0.20 / 1M
            output_nano: 800,      // $0.80 / 1M
            cached_input_nano: 20, // $0.02 / 1M
            cache_write_nano: 0,
        };
        let cost = TokenRates {
            input_nano: 100,      // $0.10 / 1M
            output_nano: 400,     // $0.40 / 1M
            cached_input_nano: 2, // $0.002 / 1M
            cache_write_nano: 0,
        };
        let q = compute_settlement(&usage, &sell, &cost).unwrap();
        // sell: 1000*200 + 9000*20 + 500*800 = 200_000 + 180_000 + 400_000 = 780_000
        // cost: 1000*100 + 9000*2  + 500*400 = 100_000 + 18_000  + 200_000 = 318_000
        assert_eq!(q.charge_nano, 780_000);
        assert_eq!(q.cost_nano, 318_000);
        assert_eq!(q.margin_nano, 462_000);
    }

    #[test]
    fn hold_clamps_max_tokens_to_affordable_and_rejects_under_floor() {
        let sell = TokenRates {
            input_nano: 100,
            output_nano: 1_000,
            cached_input_nano: 10,
            cache_write_nano: 0,
        };
        let cfg = HoldConfig {
            default_max_tokens: 4096,
            min_output_floor: 16,
            fixed_buffer_nano: 1_000,
            max_hold_per_request_nano: 10_000_000_000,
        };
        // prompt 100 tokens * 100 + 1000 buffer = 11_000 nano.
        // Available = 111_000 nano -> remaining 100_000 nano -> affords 100 output tokens (< 4096 requested).
        let plan = plan_hold(111_000, 100, Some(4096), Some(8192), &sell, &cfg).unwrap();
        assert_eq!(plan.effective_max_tokens, 100);
        assert!(plan.clamped_max_tokens);
        assert_eq!(plan.hold_nano, 111_000);

        // Available = 20_000 nano -> remaining 9_000 -> affords 9 tokens (< 16 floor) -> 402!
        let err = plan_hold(20_000, 100, Some(4096), None, &sell, &cfg).unwrap_err();
        assert!(matches!(err, PricingError::InsufficientBalance { .. }));
    }

    #[test]
    fn auto_markup_computes_exact_percentage_and_handles_guards() {
        // 20% markup (2000 bps) on 140 nano/token -> 168 nano/token ($0.168 / 1M)
        assert_eq!(apply_markup_bps(140, 2000).unwrap(), 168);
        // 25.5% markup (2550 bps) on 1000 nano/token -> 1255 nano/token
        assert_eq!(apply_markup_bps(1000, 2550).unwrap(), 1255);

        let targets = vec![
            TargetCostInput {
                cost: TokenRates {
                    input_nano: 100,
                    output_nano: 400,
                    cached_input_nano: 10,
                    cache_write_nano: 0,
                },
                weight: 75,
            },
            TargetCostInput {
                cost: TokenRates {
                    input_nano: 140,
                    output_nano: 500,
                    cached_input_nano: 20,
                    cache_write_nano: 0,
                },
                weight: 25,
            },
        ];

        // Max basis + 20% markup -> uses (140, 500, 20, 0) * 1.20 = (168, 600, 24, 0)
        let pct20 = AutoMarkupPolicy::pct_only(2000);
        let decision =
            compute_auto_markup_rates(&targets, AutoPriceBasis::Max, &pct20, None, false).unwrap();
        let expected_max = TokenRates {
            input_nano: 168,
            output_nano: 600,
            cached_input_nano: 24,
            cache_write_nano: 0,
        };
        assert_eq!(decision, AutoMarkupDecision::Updated(expected_max));

        // Re-running with identical existing rates returns Unchanged (no spam rows!)
        let unchanged = compute_auto_markup_rates(
            &targets,
            AutoPriceBasis::Max,
            &pct20,
            Some(expected_max),
            false,
        )
        .unwrap();
        assert_eq!(unchanged, AutoMarkupDecision::Unchanged(expected_max));

        // Hybrid 50% markup (5000 bps) + fixed-point add-ons for input (+50 nano = +$0.05/1M),
        // output (+200 nano = +$0.20/1M), and cached (+5 nano = +$0.005/1M):
        // Max base = (140, 500, 20, 0) -> * 1.50 = (210, 750, 30, 0) + (50, 200, 5, 0) = (260, 950, 35, 0)
        let hybrid_50_plus_fixed = AutoMarkupPolicy {
            markup_bps: 5_000,
            fixed_nano: TokenRates {
                input_nano: 50,
                output_nano: 200,
                cached_input_nano: 5,
                cache_write_nano: 0,
            },
        };
        let hybrid_decision = compute_auto_markup_rates(
            &targets,
            AutoPriceBasis::Max,
            &hybrid_50_plus_fixed,
            None,
            false,
        )
        .unwrap();
        assert_eq!(
            hybrid_decision,
            AutoMarkupDecision::Updated(TokenRates {
                input_nano: 260,
                output_nano: 950,
                cached_input_nano: 35,
                cache_write_nano: 0,
            })
        );

        // Weighted basis: input = (100*75 + 140*25)/100 = 110 -> +20% = 132
        let weighted =
            compute_auto_markup_rates(&targets, AutoPriceBasis::Weighted, &pct20, None, false)
                .unwrap();
        assert_eq!(
            weighted,
            AutoMarkupDecision::Updated(TokenRates {
                input_nano: 132,
                output_nano: 510,      // (400*75 + 500*25)/100 = 425 * 1.2 = 510
                cached_input_nano: 16, // (10*75 + 20*25)/100 = 12.5 -> 13 * 1.2 = 15.6 -> 16
                cache_write_nano: 0,
            })
        );

        // Missing upstream cost guard: zero cost does not overwrite existing non-zero price
        // even when fixed add-ons are configured!
        let zero_targets = vec![TargetCostInput {
            cost: TokenRates::ZERO,
            weight: 100,
        }];
        assert_eq!(
            compute_auto_markup_rates(
                &zero_targets,
                AutoPriceBasis::Max,
                &hybrid_50_plus_fixed,
                Some(expected_max),
                false
            )
            .unwrap(),
            AutoMarkupDecision::SkippedMissingUpstreamCost
        );
    }

    #[test]
    fn parses_upstream_models_pricing_variants() {
        let payload = json!({
            "object": "list",
            "data": [
                {
                    "id": "deepseek-v4.1-flash",
                    "name": "DeepSeek V4.1 Flash",
                    "context_length": 1048576,
                    "max_output_length": 65536,
                    "pricing": {
                        "prompt": "0.0000001",
                        "completion": "0.0000004",
                        "input_cache_read": "0.000000002",
                        "input_cache_write": "0.000000125"
                    }
                },
                {
                    "id": "litellm/claude-sonnet",
                    "input_cost_per_token": 0.000003,
                    "output_cost_per_token": 0.000015,
                    "cache_read_input_token_cost": 0.0000003,
                    "cache_creation_input_token_cost": 0.00000375
                },
                {
                    "id": "unpriced-model"
                }
            ]
        });

        let parsed = parse_upstream_models_payload(&payload);
        assert_eq!(parsed.len(), 3);
        assert_eq!(
            parsed[0].reported_cost,
            Some(TokenRates {
                input_nano: 100,
                output_nano: 400,
                cached_input_nano: 2,
                cache_write_nano: 125,
            })
        );
        assert_eq!(
            parsed[1].reported_cost,
            Some(TokenRates {
                input_nano: 3000,
                output_nano: 15000,
                cached_input_nano: 300,
                cache_write_nano: 3750,
            })
        );
        assert_eq!(parsed[2].reported_cost, None);
    }

    #[test]
    fn parses_relace_modality_pricing_payload() {
        // Real Relace `/v1/models` shape: prices live inside input_modalities[].pricing[]
        // and output_modalities[].pricing[] with `cost_usd` per token.
        let payload = json!({
            "object": "list",
            "data": [{
                "id": "deepseek-ai/DeepSeek-V4.1-Flash-1214",
                "name": "DeepSeek: DeepSeek V4.1 Flash 1214",
                "input_modalities": [
                    {
                        "type": "text",
                        "supported_inputs": {
                            "max_context_length": { "value": 1048576, "unit": "token" }
                        },
                        "pricing": [
                            { "type": "prompt", "unit": "token", "cost_usd": "0.0000001" },
                            { "type": "cached_prompt", "unit": "token", "cost_usd": "0.000000002" }
                        ]
                    },
                    { "type": "image" }
                ],
                "output_modalities": [{
                    "type": "text",
                    "max_length": { "value": 1048576, "unit": "token" },
                    "pricing": [
                        { "type": "completion", "unit": "token", "cost_usd": "0.0000004" }
                    ]
                }]
            }]
        });

        let parsed = parse_upstream_models_payload(&payload);
        assert_eq!(parsed.len(), 1);
        let m = &parsed[0];
        assert_eq!(m.upstream_model_id, "deepseek-ai/DeepSeek-V4.1-Flash-1214");
        assert_eq!(m.context_length, Some(1_048_576));
        assert_eq!(m.max_output_tokens, Some(1_048_576));
        assert_eq!(
            m.reported_cost,
            Some(TokenRates {
                input_nano: 100,
                output_nano: 400,
                cached_input_nano: 2,
                cache_write_nano: 0,
            })
        );
    }
}
