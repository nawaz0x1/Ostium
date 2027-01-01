//! Public catalog representation and RedPill-style `/v1/models` response builder (§3.1).
//!
//! Deliberately contains **zero** upstream provider IDs, upstream model IDs, costs, or margins
//! so public API responses can never leak upstream provider details by construction.

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::money::{format_rate_per_million, format_rate_per_token};
use crate::pricing::TokenRates;

/// Capabilities JSON stored on `models.capabilities`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ModelCapabilities {
    #[serde(default = "default_input_modalities")]
    pub input_modalities: Vec<String>,
    #[serde(default = "default_output_modalities")]
    pub output_modalities: Vec<String>,
    #[serde(default = "default_supported_parameters")]
    pub supported_parameters: Vec<String>,
    #[serde(default = "default_supported_endpoints")]
    pub supported_endpoints: Vec<String>,
    #[serde(default = "default_supported_features")]
    pub supported_features: Vec<String>,
}

fn default_input_modalities() -> Vec<String> {
    vec!["text".to_string()]
}
fn default_output_modalities() -> Vec<String> {
    vec!["text".to_string()]
}
fn default_supported_parameters() -> Vec<String> {
    vec![
        "temperature".to_string(),
        "top_p".to_string(),
        "max_tokens".to_string(),
        "stop".to_string(),
    ]
}
fn default_supported_endpoints() -> Vec<String> {
    vec![
        "/v1/chat/completions".to_string(),
        "/v1/messages".to_string(),
    ]
}
fn default_supported_features() -> Vec<String> {
    vec!["streaming".to_string()]
}

impl Default for ModelCapabilities {
    fn default() -> Self {
        Self {
            input_modalities: default_input_modalities(),
            output_modalities: default_output_modalities(),
            supported_parameters: default_supported_parameters(),
            supported_endpoints: default_supported_endpoints(),
            supported_features: default_supported_features(),
        }
    }
}

impl ModelCapabilities {
    pub fn from_json_or_default(raw: &str) -> Self {
        serde_json::from_str(raw).unwrap_or_default()
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PublicPricingBlock {
    pub prompt: String,
    pub completion: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub input_cache_read: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub input_cache_write: Option<String>,
}

impl PublicPricingBlock {
    pub fn per_token(rates: &TokenRates) -> Self {
        Self {
            prompt: format_rate_per_token(rates.input_nano),
            completion: format_rate_per_token(rates.output_nano),
            input_cache_read: (rates.cached_input_nano > 0)
                .then(|| format_rate_per_token(rates.cached_input_nano)),
            input_cache_write: (rates.cache_write_nano > 0)
                .then(|| format_rate_per_token(rates.cache_write_nano)),
        }
    }

    pub fn per_million(rates: &TokenRates) -> Self {
        Self {
            prompt: format_rate_per_million(rates.input_nano),
            completion: format_rate_per_million(rates.output_nano),
            input_cache_read: (rates.cached_input_nano > 0)
                .then(|| format_rate_per_million(rates.cached_input_nano)),
            input_cache_write: (rates.cache_write_nano > 0)
                .then(|| format_rate_per_million(rates.cache_write_nano)),
        }
    }
}

/// Public `/v1/models/<slug>` object (§3.1).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PublicModelObject {
    pub id: String,
    pub object: &'static str,
    pub created: i64,
    pub owned_by: String,
    pub name: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub description: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub context_length: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub max_output_length: Option<i64>,
    pub input_modalities: Vec<String>,
    pub output_modalities: Vec<String>,
    pub pricing: PublicPricingBlock,
    pub pricing_per_million: PublicPricingBlock,
    pub currency: &'static str,
    pub billing_unit: &'static str,
    pub supported_parameters: Vec<String>,
    pub supported_endpoints: Vec<String>,
    pub supported_features: Vec<String>,
    pub deprecation_date: Option<String>,
    pub metadata: serde_json::Value,
}

impl PublicModelObject {
    #[allow(clippy::too_many_arguments)]
    pub fn build(
        slug: String,
        display_name: String,
        description: Option<String>,
        created_at: i64,
        context_length: Option<i64>,
        max_output_tokens: Option<i64>,
        capabilities: ModelCapabilities,
        deprecation_date_iso: Option<String>,
        sell_rates: &TokenRates,
    ) -> Self {
        Self {
            id: slug,
            object: "model",
            created: created_at,
            owned_by: "ostium".to_string(),
            name: display_name,
            description,
            context_length,
            max_output_length: max_output_tokens,
            input_modalities: capabilities.input_modalities,
            output_modalities: capabilities.output_modalities,
            pricing: PublicPricingBlock::per_token(sell_rates),
            pricing_per_million: PublicPricingBlock::per_million(sell_rates),
            currency: "USD",
            billing_unit: "per_token",
            supported_parameters: capabilities.supported_parameters,
            supported_endpoints: capabilities.supported_endpoints,
            supported_features: capabilities.supported_features,
            deprecation_date: deprecation_date_iso,
            metadata: serde_json::json!({}),
        }
    }

    /// Overrides the public `owned_by` brand (configured via Admin → Settings → Site name).
    pub fn with_owned_by(mut self, owned_by: impl Into<String>) -> Self {
        let value = owned_by.into();
        if !value.trim().is_empty() {
            self.owned_by = value;
        }
        self
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PublicModelsListResponse {
    pub object: &'static str,
    pub data: Vec<PublicModelObject>,
}

impl PublicModelsListResponse {
    pub fn new(data: Vec<PublicModelObject>) -> Self {
        Self {
            object: "list",
            data,
        }
    }
}

/// Computes a strong HTTP `ETag` (`"ostium-models-<hash>"`) from `catalog_version` and the
/// serialized public catalog so price or auto-markup updates invalidate `304` caches immediately.
pub fn compute_models_etag(catalog_version: i64, payload_bytes: &[u8]) -> String {
    let mut h = Sha256::new();
    h.update(catalog_version.to_le_bytes());
    h.update(payload_bytes);
    let hex_short = &hex::encode(h.finalize())[..16];
    format!("\"ostium-v{catalog_version}-{hex_short}\"")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn builds_redpill_style_public_model_without_leaking_provider() {
        let rates = TokenRates {
            input_nano: 140,
            output_nano: 400,
            cached_input_nano: 2,
            cache_write_nano: 0,
        };
        let obj = PublicModelObject::build(
            "deepseek-v4.1-flash".into(),
            "DeepSeek V4.1 Flash".into(),
            Some("Fast coding model".into()),
            1_765_400_000,
            Some(1_048_576),
            Some(65_536),
            ModelCapabilities::default(),
            None,
            &rates,
        );
        let json = serde_json::to_value(&obj).unwrap();
        assert_eq!(json["id"], "deepseek-v4.1-flash");
        assert_eq!(json["owned_by"], "ostium");
        let custom = obj.clone().with_owned_by("Nebula AI");
        let custom_json = serde_json::to_value(&custom).unwrap();
        assert_eq!(custom_json["owned_by"], "Nebula AI");
        assert_eq!(json["pricing"]["prompt"], "0.00000014");
        assert_eq!(json["pricing"]["completion"], "0.0000004");
        assert_eq!(json["pricing"]["input_cache_read"], "0.000000002");
        assert!(json["pricing"].get("input_cache_write").is_none());
        assert_eq!(json["pricing_per_million"]["prompt"], "0.14");
        assert_eq!(json["pricing_per_million"]["completion"], "0.4");
        assert_eq!(json["pricing_per_million"]["input_cache_read"], "0.002");
        let text = json.to_string();
        assert!(!text.contains("provider"));
        assert!(!text.contains("cost"));
        assert!(!text.contains("margin"));
    }
}
