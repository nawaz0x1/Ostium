//! Cache-affinity session fingerprinting and weighted rendezvous routing (§7.6).

use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};

/// How a session fingerprint was derived.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FingerprintKind {
    /// From `X-Ostium-Session` or `X-Session-Id` header (durable in DB).
    ExplicitHeader,
    /// From `prompt_cache_key`, `user`, or `metadata.user_id` (durable in DB).
    ProtocolHint,
    /// SHA-256 of canonical `(system, first user message, tool names)` (hot memory cache).
    ContentPrefix,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SessionFingerprint {
    pub kind: FingerprintKind,
    pub value_hash: String,
}

impl SessionFingerprint {
    pub fn should_persist_to_db(&self) -> bool {
        matches!(
            self.kind,
            FingerprintKind::ExplicitHeader | FingerprintKind::ProtocolHint
        )
    }
}

fn sha256_hex(parts: &[&[u8]]) -> String {
    let mut hasher = Sha256::new();
    for (idx, part) in parts.iter().enumerate() {
        if idx > 0 {
            hasher.update([0x1f]);
        }
        hasher.update(part);
    }
    hex::encode(hasher.finalize())
}

/// Extracts a conversation-scoped `SessionFingerprint` from request headers and JSON body (§7.6).
///
/// Never retains raw prompt text — even explicit hints are hashed immediately.
pub fn extract_session_fingerprint(
    explicit_session_header: Option<&str>,
    body: &Value,
) -> Option<SessionFingerprint> {
    if let Some(hdr) = explicit_session_header
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        return Some(SessionFingerprint {
            kind: FingerprintKind::ExplicitHeader,
            value_hash: sha256_hex(&[b"hdr", hdr.as_bytes()]),
        });
    }

    // OpenAI `prompt_cache_key` or `user`, or Anthropic `metadata.user_id`
    let proto_hint = body
        .get("prompt_cache_key")
        .and_then(|v| v.as_str())
        .or_else(|| body.get("user").and_then(|v| v.as_str()))
        .or_else(|| {
            body.get("metadata")
                .and_then(|m| m.get("user_id"))
                .and_then(|v| v.as_str())
        })
        .map(str::trim)
        .filter(|s| !s.is_empty());

    if let Some(hint) = proto_hint {
        return Some(SessionFingerprint {
            kind: FingerprintKind::ProtocolHint,
            value_hash: sha256_hex(&[b"proto", hint.as_bytes()]),
        });
    }

    // Content prefix fingerprint: canonical (system prompt, first user message, tool names).
    // Stable across turns 1..N of a multi-turn conversation!
    let obj = body.as_object()?;
    let mut system_buf = String::new();
    let mut first_user_buf = String::new();
    let mut saw_first_user = false;

    if let Some(top_sys) = obj.get("system") {
        append_text_content(&mut system_buf, top_sys);
    }

    if let Some(messages) = obj.get("messages").and_then(|v| v.as_array()) {
        for msg in messages {
            let role = msg.get("role").and_then(|r| r.as_str()).unwrap_or("");
            match role {
                "system" | "developer" => {
                    if let Some(c) = msg.get("content") {
                        append_text_content(&mut system_buf, c);
                    }
                }
                "user" if !saw_first_user => {
                    saw_first_user = true;
                    if let Some(c) = msg.get("content") {
                        append_text_content(&mut first_user_buf, c);
                    }
                }
                _ => {}
            }
        }
    }

    let mut tool_names: Vec<&str> = Vec::new();
    if let Some(tools) = obj.get("tools").and_then(|v| v.as_array()) {
        for tool in tools {
            if let Some(name) = tool
                .get("function")
                .and_then(|f| f.get("name"))
                .or_else(|| tool.get("name"))
                .and_then(|n| n.as_str())
            {
                tool_names.push(name);
            }
        }
    }
    tool_names.sort_unstable();
    let tools_joined = tool_names.join(",");

    if system_buf.is_empty() && first_user_buf.is_empty() && tools_joined.is_empty() {
        return None;
    }

    Some(SessionFingerprint {
        kind: FingerprintKind::ContentPrefix,
        value_hash: sha256_hex(&[
            b"prefix",
            system_buf.as_bytes(),
            first_user_buf.as_bytes(),
            tools_joined.as_bytes(),
        ]),
    })
}

fn append_text_content(out: &mut String, content: &Value) {
    match content {
        Value::String(s) => {
            if !out.is_empty() {
                out.push('\n');
            }
            out.push_str(s);
        }
        Value::Array(blocks) => {
            for b in blocks {
                if let Some(t) = b.get("text").and_then(|v| v.as_str()) {
                    if !out.is_empty() {
                        out.push('\n');
                    }
                    out.push_str(t);
                }
            }
        }
        _ => {}
    }
}

/// Computes `affinity_key = hex(SHA-256(principal_scope, model_id, fingerprint))`.
///
/// `principal_scope` is e.g. `"key:42"` for an API key or `"playground:7"` for Playground.
pub fn compute_affinity_key(
    principal_scope: &str,
    model_id: i64,
    fingerprint: &SessionFingerprint,
) -> String {
    let model_str = model_id.to_string();
    sha256_hex(&[
        principal_scope.as_bytes(),
        model_str.as_bytes(),
        fingerprint.value_hash.as_bytes(),
    ])
}

/// Candidate upstream target with weight `1..=100` and optional priority group.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct WeightedTarget {
    pub provider_model_id: i64,
    pub weight: u32,
    pub priority: i32,
}

/// Uniform `(0, 1]` pseudo-random value derived deterministically from `(affinity_key, target_id)`.
fn deterministic_unit_float(affinity_key: &str, provider_model_id: i64) -> f64 {
    let id_bytes = provider_model_id.to_le_bytes();
    let mut hasher = Sha256::new();
    hasher.update(affinity_key.as_bytes());
    hasher.update([0xff]);
    hasher.update(id_bytes);
    let digest = hasher.finalize();
    let raw = u64::from_be_bytes([
        digest[0], digest[1], digest[2], digest[3], digest[4], digest[5], digest[6], digest[7],
    ]);
    // Map [0, 2^64 - 1] strictly inside (0, 1] using top 53 bits so ln(u) is always finite.
    let bits53 = (raw >> 11) + 1;
    (bits53 as f64) / ((1_u64 << 53) as f64)
}

/// Orders eligible targets deterministically using **Weighted Rendezvous Hashing** (HRW) (§7.6):
/// higher `priority` groups come first, and within a priority group targets are ordered by
/// ascending `-ln(u(affinity_key, target_id)) / weight_i` (smaller = better score = higher rank).
///
/// Properties:
/// - New conversations distribute across targets strictly proportional to `weight`.
/// - Concurrent first requests for the same conversation pick the exact same target without locks.
/// - Adding/removing a target disturbs only the minimal `w_new / sum(w)` fraction of bindings.
pub fn rendezvous_target_order(affinity_key: &str, targets: &[WeightedTarget]) -> Vec<i64> {
    let mut scored: Vec<(i32, f64, i64)> = targets
        .iter()
        .filter(|t| t.weight > 0)
        .map(|t| {
            let u = deterministic_unit_float(affinity_key, t.provider_model_id);
            let neg_ln_over_w = (-u.ln()) / (t.weight as f64);
            (t.priority, neg_ln_over_w, t.provider_model_id)
        })
        .collect();

    scored.sort_by(|a, b| {
        b.0.cmp(&a.0)
            .then_with(|| a.1.total_cmp(&b.1))
            .then_with(|| a.2.cmp(&b.2))
    });

    scored.into_iter().map(|(_, _, id)| id).collect()
}

/// Affinity outcome recorded on `usage_events.affinity_status`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AffinityStatus {
    Hit,
    New,
    Fallback,
    Expired,
    NoAffinity,
}

impl AffinityStatus {
    pub const fn as_str(self) -> &'static str {
        match self {
            AffinityStatus::Hit => "hit",
            AffinityStatus::New => "new",
            AffinityStatus::Fallback => "fallback",
            AffinityStatus::Expired => "expired",
            AffinityStatus::NoAffinity => "no_affinity",
        }
    }
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    #[test]
    fn content_prefix_fingerprint_stays_stable_across_multi_turn_conversation() {
        let turn1 = json!({
            "model": "deepseek-v4.1-flash",
            "messages": [
                {"role": "system", "content": "You are a Rust expert."},
                {"role": "user", "content": "Explain ownership."}
            ],
            "tools": [
                {"type": "function", "function": {"name": "read_file"}},
                {"type": "function", "function": {"name": "run_tests"}}
            ]
        });
        let turn2 = json!({
            "model": "deepseek-v4.1-flash",
            "messages": [
                {"role": "system", "content": "You are a Rust expert."},
                {"role": "user", "content": "Explain ownership."},
                {"role": "assistant", "content": "Each value has a single owner..."},
                {"role": "user", "content": "Now show borrowing with lifetimes."}
            ],
            "tools": [
                {"type": "function", "function": {"name": "run_tests"}},
                {"type": "function", "function": {"name": "read_file"}}
            ]
        });

        let fp1 = extract_session_fingerprint(None, &turn1).unwrap();
        let fp2 = extract_session_fingerprint(None, &turn2).unwrap();
        assert_eq!(fp1.kind, FingerprintKind::ContentPrefix);
        assert_eq!(fp1, fp2);
        assert_eq!(
            compute_affinity_key("key:1", 10, &fp1),
            compute_affinity_key("key:1", 10, &fp2)
        );
    }

    #[test]
    fn explicit_header_beats_protocol_and_content_hints() {
        let body = json!({
            "prompt_cache_key": "cache-1",
            "messages": [{"role": "user", "content": "hi"}]
        });
        let fp = extract_session_fingerprint(Some("sess-abc"), &body).unwrap();
        assert_eq!(fp.kind, FingerprintKind::ExplicitHeader);
        assert!(fp.should_persist_to_db());
    }

    #[test]
    fn weighted_rendezvous_matches_target_weight_ratios() {
        let targets = [
            WeightedTarget {
                provider_model_id: 1,
                weight: 75,
                priority: 0,
            },
            WeightedTarget {
                provider_model_id: 2,
                weight: 25,
                priority: 0,
            },
        ];
        let mut wins_1 = 0usize;
        let total = 4_000usize;
        for i in 0..total {
            let key = format!("conv-{i}");
            let order = rendezvous_target_order(&key, &targets);
            assert_eq!(order.len(), 2);
            if order[0] == 1 {
                wins_1 += 1;
            }
        }
        let share = (wins_1 as f64) / (total as f64);
        assert!(
            (0.71..=0.79).contains(&share),
            "expected ~0.75 share for weight 75/100, got {share:.4}"
        );
    }
}
