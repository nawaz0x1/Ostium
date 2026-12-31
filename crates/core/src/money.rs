//! Nano-USD integer money and percentage basis-point helpers.
//!
//! # Section Map
//! - `NanoUsd` / `parse_usd_to_nano` / `format_nano_usd`: exact USD strings ↔ integer nano-USD.
//! - `parse_rate_per_token` / `parse_price_per_million`: upstream/admin rates into nano/token.
//! - `parse_percent_to_bps` / `format_bps_as_percent`: percentage markup ↔ basis points.
//! - `format_rate_per_token` / `format_rate_per_million`: RedPill-style trimmed decimal strings.
//!
//! Python parity lives in `webapp/ostium_web/money.py`; never change rounding or formatting
//! without updating both sides and their tests.
//!
//! All monetary values are stored as integer nano-USD: `1 USD = 1_000_000_000 nano`.
//! Per-token rates are therefore exact integers for everyday LLM prices:
//! `$0.14 / 1M tokens = 140 nano/token`, `$0.002 / 1M tokens = 2 nano/token`.

use std::fmt;

use serde::{Deserialize, Serialize};
use thiserror::Error;

pub const NANO_PER_USD: i64 = 1_000_000_000;
pub const BPS_PER_100_PCT: i64 = 10_000;

#[derive(Debug, Error, PartialEq, Eq)]
pub enum MoneyError {
    #[error("invalid USD amount: {0:?}")]
    InvalidAmount(String),
    #[error("amount out of range")]
    OutOfRange,
    #[error("price cannot be negative")]
    NegativePrice,
    #[error("invalid markup percentage: {0:?}")]
    InvalidMarkup(String),
}

/// An amount of USD in nano-USD (1e-9 USD), stored as a signed `i64`.
#[derive(
    Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Default, Serialize, Deserialize,
)]
#[serde(transparent)]
pub struct NanoUsd(pub i64);

impl NanoUsd {
    pub const ZERO: NanoUsd = NanoUsd(0);

    pub const fn new(nano: i64) -> Self {
        NanoUsd(nano)
    }

    pub fn parse(input: &str) -> Result<Self, MoneyError> {
        parse_usd_to_nano(input).map(NanoUsd)
    }

    pub fn checked_add(self, other: NanoUsd) -> Option<NanoUsd> {
        self.0.checked_add(other.0).map(NanoUsd)
    }

    pub fn checked_sub(self, other: NanoUsd) -> Option<NanoUsd> {
        self.0.checked_sub(other.0).map(NanoUsd)
    }

    pub fn to_usd_string(self) -> String {
        format_nano_usd(self.0)
    }
}

impl fmt::Display for NanoUsd {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "${}", format_nano_usd(self.0))
    }
}

/// Parses a USD decimal string (`"12.50"`, `"$0.002"`, `"-3.5"`) into nano-USD.
///
/// Supports up to 9 fractional digits (the exact nano-USD resolution). Underscores
/// and a leading `$` sign are ignored; surrounding whitespace is trimmed.
pub fn parse_usd_to_nano(input: &str) -> Result<i64, MoneyError> {
    let trimmed = input.trim();
    let raw = trimmed.trim_start_matches('$').trim();
    let cleaned: String = raw.chars().filter(|c| *c != '_').collect();
    if cleaned.is_empty() {
        return Err(MoneyError::InvalidAmount(input.to_string()));
    }
    let (negative, digits) = match cleaned.strip_prefix('-') {
        Some(rest) => (true, rest),
        None => (false, cleaned.strip_prefix('+').unwrap_or(&cleaned)),
    };
    if digits.is_empty() || (digits.starts_with('.') && digits.len() == 1) {
        return Err(MoneyError::InvalidAmount(input.to_string()));
    }
    let (whole_str, frac_str) = match digits.split_once('.') {
        Some((w, f)) => (w, f),
        None => (digits, ""),
    };
    if frac_str.contains('.')
        || (!whole_str.is_empty() && !whole_str.chars().all(|c| c.is_ascii_digit()))
    {
        return Err(MoneyError::InvalidAmount(input.to_string()));
    }
    if !frac_str.chars().all(|c| c.is_ascii_digit()) {
        return Err(MoneyError::InvalidAmount(input.to_string()));
    }
    if frac_str.len() > 9 {
        return Err(MoneyError::InvalidAmount(input.to_string()));
    }
    if whole_str.is_empty() && frac_str.is_empty() {
        return Err(MoneyError::InvalidAmount(input.to_string()));
    }

    let whole: i128 = if whole_str.is_empty() {
        0
    } else {
        whole_str
            .parse::<i128>()
            .map_err(|_| MoneyError::OutOfRange)?
    };
    let mut frac: i128 = if frac_str.is_empty() {
        0
    } else {
        frac_str
            .parse::<i128>()
            .map_err(|_| MoneyError::OutOfRange)?
    };
    for _ in frac_str.len()..9 {
        frac *= 10;
    }
    let mut value = whole
        .checked_mul(i128::from(NANO_PER_USD))
        .and_then(|v| v.checked_add(frac))
        .ok_or(MoneyError::OutOfRange)?;
    if negative {
        value = -value;
    }
    i64::try_from(value).map_err(|_| MoneyError::OutOfRange)
}

/// Parses a non-negative **USD per token** string (as reported by upstream `/models`
/// endpoints, e.g. `"0.00000014"`, `"0.0000001455"`, or `"1.4e-7"`) into **nano-USD per token**,
/// rounded half-up to the nearest nano-USD.
pub fn parse_rate_per_token(usd_per_token: &str) -> Result<i64, MoneyError> {
    let trimmed = usd_per_token.trim().trim_start_matches('$').trim();
    let cleaned: String = trimmed.chars().filter(|c| *c != '_').collect();
    if cleaned.is_empty() {
        return Err(MoneyError::InvalidAmount(usd_per_token.to_string()));
    }
    if cleaned.starts_with('-') {
        return Err(MoneyError::NegativePrice);
    }
    let digits_exp = cleaned.strip_prefix('+').unwrap_or(&cleaned);

    // Support scientific notation from JSON float stringification (e.g. "1.4e-7").
    let (mantissa, exp10): (&str, i32) = if let Some((m, e)) = digits_exp
        .split_once('e')
        .or_else(|| digits_exp.split_once('E'))
    {
        let exp: i32 = e
            .parse()
            .map_err(|_| MoneyError::InvalidAmount(usd_per_token.to_string()))?;
        (m, exp)
    } else {
        (digits_exp, 0)
    };

    if mantissa.is_empty() || (mantissa.starts_with('.') && mantissa.len() == 1) {
        return Err(MoneyError::InvalidAmount(usd_per_token.to_string()));
    }
    let (whole_str, frac_str) = match mantissa.split_once('.') {
        Some((w, f)) => (w, f),
        None => (mantissa, ""),
    };
    if frac_str.contains('.')
        || (!whole_str.is_empty() && !whole_str.chars().all(|c| c.is_ascii_digit()))
        || !frac_str.chars().all(|c| c.is_ascii_digit())
    {
        return Err(MoneyError::InvalidAmount(usd_per_token.to_string()));
    }
    if whole_str.is_empty() && frac_str.is_empty() {
        return Err(MoneyError::InvalidAmount(usd_per_token.to_string()));
    }

    // Represent mantissa as integer * 10^(-frac_len + exp10), then multiply by 10^9 (nano-USD).
    let combined = format!("{whole_str}{frac_str}");
    let trimmed_digits = combined.trim_start_matches('0');
    if trimmed_digits.is_empty() {
        return Ok(0);
    }
    let int_val: i128 = trimmed_digits
        .parse::<i128>()
        .map_err(|_| MoneyError::OutOfRange)?;
    let net_shift: i32 = 9 + exp10 - (frac_str.len() as i32);

    let nano: i128 = if net_shift >= 0 {
        if net_shift > 18 {
            return Err(MoneyError::OutOfRange);
        }
        let factor = 10_i128.pow(net_shift as u32);
        int_val.checked_mul(factor).ok_or(MoneyError::OutOfRange)?
    } else {
        let down = (-net_shift) as u32;
        if down > 28 {
            return Ok(0);
        }
        let divisor = 10_i128.pow(down);
        (int_val
            .checked_add(divisor / 2)
            .ok_or(MoneyError::OutOfRange)?)
            / divisor
    };

    i64::try_from(nano).map_err(|_| MoneyError::OutOfRange)
}

/// Formats nano-USD as a plain USD decimal string without the leading `$`.
///
/// Uses as many of the 9 decimal places as needed (trailing zeros trimmed),
/// e.g. `140_000_000_000` -> `"140"`, `14_000` -> `"0.000014"`,
/// `140` -> `"0.00000014"`, `-500_000_000` -> `"-0.5"`.
pub fn format_nano_usd(nano: i64) -> String {
    let neg = nano < 0;
    let abs: u128 = nano.unsigned_abs() as u128;
    let whole = abs / NANO_PER_USD as u128;
    let frac = abs % NANO_PER_USD as u128;
    let mut out = String::new();
    if neg && abs != 0 {
        out.push('-');
    }
    out.push_str(&whole.to_string());
    if frac != 0 {
        let frac_str = format!("{frac:09}");
        let trimmed = frac_str.trim_end_matches('0');
        out.push('.');
        out.push_str(trimmed);
    }
    out
}

/// Formats a per-token rate (nano-USD/token) as a RedPill-style USD-per-token string.
///
/// Examples: `140` -> `"0.00000014"`, `2` -> `"0.000000002"`, `7500` -> `"0.0000075"`, `0` -> `"0"`.
pub fn format_rate_per_token(nano_per_token: i64) -> String {
    format_nano_usd(nano_per_token)
}

/// Formats a per-token rate (nano-USD/token) as a human-readable USD-per-1,000,000-tokens string.
///
/// Note: `1 nano/token = $0.001 / 1M tokens`, `140 nano/token = $0.14 / 1M tokens`,
/// `2 nano/token = $0.002 / 1M tokens`, `7500 nano/token = $7.5 / 1M tokens`.
/// For visual clarity on standard two-decimal prices like `100` (`0.1`) we trim trailing zeros
/// consistently (`140` -> `"0.14"`, `100` -> `"0.1"`, `2000` -> `"2"`).
pub fn format_rate_per_million(nano_per_token: i64) -> String {
    let neg = nano_per_token < 0;
    let abs: u128 = nano_per_token.unsigned_abs() as u128;
    let whole = abs / 1_000;
    let frac = abs % 1_000;
    let mut out = String::new();
    if neg && abs != 0 {
        out.push('-');
    }
    out.push_str(&whole.to_string());
    if frac != 0 {
        let frac_str = format!("{frac:03}");
        let trimmed = frac_str.trim_end_matches('0');
        out.push('.');
        out.push_str(trimmed);
    }
    out
}

/// Converts an admin-entered price in **USD per 1,000,000 tokens** to
/// **nano-USD per token** (rounded half-up to the nearest nano-USD).
///
/// Examples: `"0.14"` -> `140`, `"0.002"` -> `2`, `"7.5"` -> `7500`, `"0"` -> `0`.
pub fn parse_price_per_million(usd_per_million: &str) -> Result<i64, MoneyError> {
    let nano_per_million = i128::from(parse_usd_to_nano(usd_per_million)?);
    if nano_per_million < 0 {
        return Err(MoneyError::NegativePrice);
    }
    let per_token = (nano_per_million + 500_000) / 1_000_000;
    i64::try_from(per_token).map_err(|_| MoneyError::OutOfRange)
}

/// Parses a non-negative percentage string (e.g. `"20"`, `"20%"`, `"12.5"`, `"0.25%"`)
/// into integer basis points (`1% = 100 bps`, `100% = 10_000 bps`).
///
/// Supports up to 2 decimal places on percentages (exact basis-point resolution).
pub fn parse_percent_to_bps(input: &str) -> Result<i64, MoneyError> {
    let trimmed = input.trim().trim_end_matches('%').trim();
    if trimmed.is_empty() || trimmed.starts_with('-') {
        return Err(MoneyError::InvalidMarkup(input.to_string()));
    }
    let digits = trimmed.strip_prefix('+').unwrap_or(trimmed);
    if digits.is_empty() || (digits.starts_with('.') && digits.len() == 1) {
        return Err(MoneyError::InvalidMarkup(input.to_string()));
    }
    let (whole_str, frac_str) = match digits.split_once('.') {
        Some((w, f)) => (w, f),
        None => (digits, ""),
    };
    if frac_str.contains('.')
        || frac_str.len() > 2
        || (!whole_str.is_empty() && !whole_str.chars().all(|c| c.is_ascii_digit()))
        || !frac_str.chars().all(|c| c.is_ascii_digit())
    {
        return Err(MoneyError::InvalidMarkup(input.to_string()));
    }
    let whole: i64 = if whole_str.is_empty() {
        0
    } else {
        whole_str
            .parse::<i64>()
            .map_err(|_| MoneyError::OutOfRange)?
    };
    let mut frac: i64 = if frac_str.is_empty() {
        0
    } else {
        frac_str
            .parse::<i64>()
            .map_err(|_| MoneyError::OutOfRange)?
    };
    for _ in frac_str.len()..2 {
        frac *= 10;
    }
    // Cap maximum markup at 1,000,000% (100_000_000 bps) to prevent overflow silliness.
    let bps = whole
        .checked_mul(100)
        .and_then(|v| v.checked_add(frac))
        .ok_or(MoneyError::OutOfRange)?;
    if bps > 100_000_000 {
        return Err(MoneyError::OutOfRange);
    }
    Ok(bps)
}

/// Formats basis points as a trimmed percentage number string (without `%`).
///
/// Examples: `2000` -> `"20"`, `1250` -> `"12.5"`, `25` -> `"0.25"`, `0` -> `"0"`.
pub fn format_bps_as_percent(bps: i64) -> String {
    let neg = bps < 0;
    let abs = bps.unsigned_abs();
    let whole = abs / 100;
    let frac = abs % 100;
    let mut out = String::new();
    if neg && abs != 0 {
        out.push('-');
    }
    out.push_str(&whole.to_string());
    if frac != 0 {
        let frac_str = format!("{frac:02}");
        out.push('.');
        out.push_str(frac_str.trim_end_matches('0'));
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_usd_amounts_exactly() {
        assert_eq!(parse_usd_to_nano("1"), Ok(1_000_000_000));
        assert_eq!(parse_usd_to_nano("$12.50"), Ok(12_500_000_000));
        assert_eq!(parse_usd_to_nano("0.000000001"), Ok(1));
        assert_eq!(parse_usd_to_nano("-3.5"), Ok(-3_500_000_000));
        assert_eq!(parse_usd_to_nano(" 1_000.25 "), Ok(1_000_250_000_000));
        assert_eq!(parse_usd_to_nano(".5"), Ok(500_000_000));
    }

    #[test]
    fn rejects_bad_amounts() {
        assert!(parse_usd_to_nano("").is_err());
        assert!(parse_usd_to_nano("abc").is_err());
        assert!(parse_usd_to_nano("1.2.3").is_err());
        assert!(parse_usd_to_nano("0.0000000001").is_err()); // 10 decimals
        assert!(parse_usd_to_nano("1e3").is_err());
    }

    #[test]
    fn parses_per_token_rates_including_sub_nano_and_scientific() {
        assert_eq!(parse_rate_per_token("0.00000014"), Ok(140));
        assert_eq!(parse_rate_per_token("0.000000002"), Ok(2));
        assert_eq!(parse_rate_per_token("0.0000001455"), Ok(146)); // 145.5 rounded half-up
        assert_eq!(parse_rate_per_token("1.4e-7"), Ok(140));
        assert_eq!(parse_rate_per_token("2E-9"), Ok(2));
        assert_eq!(parse_rate_per_token("0"), Ok(0));
        assert!(parse_rate_per_token("-0.000001").is_err());
    }

    #[test]
    fn formats_redpill_rates() {
        assert_eq!(format_rate_per_token(140), "0.00000014");
        assert_eq!(format_rate_per_token(2), "0.000000002");
        assert_eq!(format_rate_per_token(7500), "0.0000075");
        assert_eq!(format_rate_per_million(140), "0.14");
        assert_eq!(format_rate_per_million(2), "0.002");
        assert_eq!(format_rate_per_million(7500), "7.5");
    }

    #[test]
    fn converts_price_per_million_to_nano_per_token() {
        assert_eq!(parse_price_per_million("0.14"), Ok(140));
        assert_eq!(parse_price_per_million("0.002"), Ok(2));
        assert_eq!(parse_price_per_million("7.5"), Ok(7500));
        assert_eq!(parse_price_per_million("2"), Ok(2000));
        assert_eq!(parse_price_per_million("0"), Ok(0));
        assert_eq!(parse_price_per_million("0.0005"), Ok(1));
        assert!(parse_price_per_million("-1").is_err());
    }

    #[test]
    fn parses_and_formats_markup_bps() {
        assert_eq!(parse_percent_to_bps("20"), Ok(2000));
        assert_eq!(parse_percent_to_bps("20%"), Ok(2000));
        assert_eq!(parse_percent_to_bps("12.5%"), Ok(1250));
        assert_eq!(parse_percent_to_bps("0.25"), Ok(25));
        assert_eq!(parse_percent_to_bps("0"), Ok(0));
        assert!(parse_percent_to_bps("-5").is_err());
        assert!(parse_percent_to_bps("1.234").is_err());
        assert_eq!(format_bps_as_percent(2000), "20");
        assert_eq!(format_bps_as_percent(1250), "12.5");
        assert_eq!(format_bps_as_percent(25), "0.25");
    }
}
