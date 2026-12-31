//! OpenAI and Anthropic usage extraction, SSE stream usage tracking, and token estimation.

use serde::{Deserialize, Serialize};
use serde_json::Value;

/// Normalized billable token quantities (§6.3).
///
/// Each bucket is mutually exclusive for billing:
/// - `input_tokens`: uncached prompt tokens (`prompt_tokens - cached_tokens` on OpenAI)
/// - `cached_input_tokens`: prompt-cache read tokens
/// - `cache_write_tokens`: prompt-cache creation tokens
/// - `output_tokens`: completion tokens (includes `reasoning_tokens`)
/// - `reasoning_tokens`: informational subset of `output_tokens`
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub struct BillableUsage {
    pub input_tokens: u64,
    pub cached_input_tokens: u64,
    pub cache_write_tokens: u64,
    pub output_tokens: u64,
    pub reasoning_tokens: u64,
    pub total_tokens: u64,
    pub estimated: bool,
}

/// Heuristic byte-to-token estimator (`ceil(bytes / 4)`).
pub const fn estimate_tokens_from_bytes(bytes: usize) -> u64 {
    (bytes as u64).div_ceil(4)
}

/// Conservative prompt token estimate used when planning balance holds (§6.5):
/// `estimate_tokens(request_json_bytes) * 1.25 + 64`.
pub const fn estimate_prompt_tokens_for_hold(request_json_bytes: usize) -> u64 {
    let base = estimate_tokens_from_bytes(request_json_bytes);
    base + (base / 4) + 64
}

/// Parses an OpenAI `usage` object into `BillableUsage` (§6.3).
pub fn parse_openai_usage_object(usage: &Value) -> Option<BillableUsage> {
    let obj = usage.as_object()?;
    let prompt_tokens = obj
        .get("prompt_tokens")
        .or_else(|| obj.get("input_tokens"))
        .and_then(|v| v.as_u64());
    let completion_tokens = obj
        .get("completion_tokens")
        .or_else(|| obj.get("output_tokens"))
        .and_then(|v| v.as_u64());
    let total_reported = obj.get("total_tokens").and_then(|v| v.as_u64());

    if prompt_tokens.is_none() && completion_tokens.is_none() && total_reported.is_none() {
        return None;
    }

    let prompt = prompt_tokens.unwrap_or(0);
    let output = completion_tokens.unwrap_or(0);
    if prompt == 0 && output == 0 && total_reported.unwrap_or(0) == 0 {
        return None;
    }

    let raw_cached = obj
        .get("prompt_tokens_details")
        .and_then(|d| d.get("cached_tokens"))
        .or_else(|| obj.get("prompt_cache_hit_tokens"))
        .or_else(|| obj.get("cached_tokens"))
        .and_then(|v| v.as_u64())
        .unwrap_or(0);
    let cached_input_tokens = raw_cached.min(prompt);
    let input_tokens = prompt - cached_input_tokens;

    let cache_write_tokens = obj
        .get("prompt_tokens_details")
        .and_then(|d| d.get("cache_write_tokens"))
        .or_else(|| obj.get("cache_creation_input_tokens"))
        .and_then(|v| v.as_u64())
        .unwrap_or(0);

    let reasoning_tokens = obj
        .get("completion_tokens_details")
        .and_then(|d| d.get("reasoning_tokens"))
        .and_then(|v| v.as_u64())
        .unwrap_or(0)
        .min(output);

    let total_tokens = input_tokens + cached_input_tokens + cache_write_tokens + output;

    Some(BillableUsage {
        input_tokens,
        cached_input_tokens,
        cache_write_tokens,
        output_tokens: output,
        reasoning_tokens,
        total_tokens,
        estimated: false,
    })
}

/// Parses an Anthropic `usage` object (`input_tokens`, `cache_read_input_tokens`,
/// `cache_creation_input_tokens`, `output_tokens`) into `BillableUsage`.
pub fn parse_anthropic_usage_object(usage: &Value) -> Option<BillableUsage> {
    let obj = usage.as_object()?;
    let input = obj.get("input_tokens").and_then(|v| v.as_u64());
    let output = obj.get("output_tokens").and_then(|v| v.as_u64());
    let cache_read = obj.get("cache_read_input_tokens").and_then(|v| v.as_u64());
    let cache_write = obj
        .get("cache_creation_input_tokens")
        .and_then(|v| v.as_u64());

    if input.is_none() && output.is_none() && cache_read.is_none() && cache_write.is_none() {
        return None;
    }

    let input_tokens = input.unwrap_or(0);
    let cached_input_tokens = cache_read.unwrap_or(0);
    let cache_write_tokens = cache_write.unwrap_or(0);
    let output_tokens = output.unwrap_or(0);
    let total_tokens = input_tokens + cached_input_tokens + cache_write_tokens + output_tokens;
    if total_tokens == 0 {
        return None;
    }

    Some(BillableUsage {
        input_tokens,
        cached_input_tokens,
        cache_write_tokens,
        output_tokens,
        reasoning_tokens: 0,
        total_tokens,
        estimated: false,
    })
}

/// Extracts `BillableUsage` and `finish_reason` from a non-streaming OpenAI response body,
/// falling back to byte-length estimation (`estimated = true`) when usage is omitted.
pub fn extract_openai_response_usage(
    request_body_len: usize,
    response_body: &[u8],
) -> (BillableUsage, Option<String>) {
    let mut finish_reason = None;
    let mut content_bytes: usize = 0;

    if let Ok(json) = serde_json::from_slice::<Value>(response_body) {
        if let Some(choices) = json.get("choices").and_then(|c| c.as_array()) {
            for ch in choices {
                if finish_reason.is_none() {
                    finish_reason = ch
                        .get("finish_reason")
                        .and_then(|v| v.as_str())
                        .map(ToOwned::to_owned);
                }
                if let Some(msg) = ch.get("message") {
                    if let Some(s) = msg.get("content").and_then(|v| v.as_str()) {
                        content_bytes += s.len();
                    }
                    if let Some(s) = msg.get("reasoning_content").and_then(|v| v.as_str()) {
                        content_bytes += s.len();
                    }
                    if let Some(tc) = msg.get("tool_calls")
                        && tc.is_array()
                    {
                        content_bytes += tc.to_string().len() / 2;
                    }
                }
                if let Some(txt) = ch.get("text").and_then(|v| v.as_str()) {
                    content_bytes += txt.len();
                }
            }
        }
        if let Some(u) = json.get("usage").and_then(parse_openai_usage_object) {
            return (u, finish_reason);
        }
    }

    let input_tokens = estimate_tokens_from_bytes(request_body_len);
    let output_tokens = if content_bytes > 0 {
        estimate_tokens_from_bytes(content_bytes)
    } else {
        estimate_tokens_from_bytes(response_body.len() / 2)
    };
    (
        BillableUsage {
            input_tokens,
            cached_input_tokens: 0,
            cache_write_tokens: 0,
            output_tokens,
            reasoning_tokens: 0,
            total_tokens: input_tokens + output_tokens,
            estimated: true,
        },
        finish_reason,
    )
}

/// Incremental SSE parser that observes OpenAI stream chunks without buffering the whole response.
#[derive(Debug, Default)]
pub struct SseUsageAccumulator {
    line_buf: Vec<u8>,
    reported_usage: Option<BillableUsage>,
    finish_reason: Option<String>,
    content_bytes: usize,
}

impl SseUsageAccumulator {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn feed_chunk(&mut self, bytes: &[u8]) {
        self.line_buf.extend_from_slice(bytes);
        while let Some(pos) = self.line_buf.iter().position(|&b| b == b'\n') {
            let line: Vec<u8> = self.line_buf.drain(..=pos).collect();
            self.process_line(&line);
        }
        if self.line_buf.len() > 1024 * 1024 {
            self.line_buf.clear();
        }
    }

    fn process_line(&mut self, raw_line: &[u8]) {
        let Ok(s) = std::str::from_utf8(raw_line) else {
            return;
        };
        let line = s.trim_end_matches(['\r', '\n']);
        let Some(rest) = line.strip_prefix("data:") else {
            return;
        };
        let payload = rest.trim_start();
        if payload.is_empty() || payload == "[DONE]" {
            return;
        }
        let Ok(json) = serde_json::from_str::<Value>(payload) else {
            return;
        };
        if let Some(u) = json.get("usage").and_then(parse_openai_usage_object) {
            self.reported_usage = Some(u);
        }
        if let Some(choices) = json.get("choices").and_then(|v| v.as_array())
            && let Some(ch) = choices.first()
        {
            if let Some(fr) = ch.get("finish_reason").and_then(|v| v.as_str()) {
                self.finish_reason = Some(fr.to_string());
            }
            if let Some(delta) = ch.get("delta") {
                if let Some(c) = delta.get("content").and_then(|v| v.as_str()) {
                    self.content_bytes += c.len();
                }
                if let Some(r) = delta.get("reasoning_content").and_then(|v| v.as_str()) {
                    self.content_bytes += r.len();
                }
                if let Some(tc) = delta.get("tool_calls")
                    && tc.is_array()
                {
                    self.content_bytes += tc.to_string().len() / 2;
                }
            }
        }
    }

    pub fn finalize(mut self, request_body_len: usize) -> (BillableUsage, Option<String>) {
        if !self.line_buf.is_empty() {
            let tail = std::mem::take(&mut self.line_buf);
            self.process_line(&tail);
        }
        if let Some(u) = self.reported_usage {
            return (u, self.finish_reason);
        }
        let input_tokens = estimate_tokens_from_bytes(request_body_len);
        let output_tokens = estimate_tokens_from_bytes(self.content_bytes);
        (
            BillableUsage {
                input_tokens,
                cached_input_tokens: 0,
                cache_write_tokens: 0,
                output_tokens,
                reasoning_tokens: 0,
                total_tokens: input_tokens + output_tokens,
                estimated: true,
            },
            self.finish_reason,
        )
    }
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    #[test]
    fn splits_openai_cached_and_reasoning_tokens() {
        let u = parse_openai_usage_object(&json!({
            "prompt_tokens": 1000,
            "completion_tokens": 300,
            "total_tokens": 1300,
            "prompt_tokens_details": { "cached_tokens": 850 },
            "completion_tokens_details": { "reasoning_tokens": 120 }
        }))
        .unwrap();
        assert_eq!(u.input_tokens, 150);
        assert_eq!(u.cached_input_tokens, 850);
        assert_eq!(u.output_tokens, 300);
        assert_eq!(u.reasoning_tokens, 120);
        assert_eq!(u.total_tokens, 1300);
        assert!(!u.estimated);
    }

    #[test]
    fn parses_anthropic_separate_cache_buckets() {
        let u = parse_anthropic_usage_object(&json!({
            "input_tokens": 50,
            "cache_read_input_tokens": 900,
            "cache_creation_input_tokens": 200,
            "output_tokens": 125
        }))
        .unwrap();
        assert_eq!(u.input_tokens, 50);
        assert_eq!(u.cached_input_tokens, 900);
        assert_eq!(u.cache_write_tokens, 200);
        assert_eq!(u.output_tokens, 125);
        assert_eq!(u.total_tokens, 1275);
    }

    #[test]
    fn sse_accumulator_captures_final_usage_or_estimates() {
        let mut acc = SseUsageAccumulator::new();
        acc.feed_chunk(b"data: {\"choices\":[{\"delta\":{\"content\":\"Hello \"}}]}\n\n");
        acc.feed_chunk(
            b"data: {\"choices\":[{\"delta\":{\"content\":\"world\"},\"finish_reason\":\"stop\"}]}\n\n",
        );
        acc.feed_chunk(
            b"data: {\"choices\":[],\"usage\":{\"prompt_tokens\":20,\"completion_tokens\":4,\"prompt_tokens_details\":{\"cached_tokens\":12}}}\n\ndata: [DONE]\n\n",
        );
        let (u, fr) = acc.finalize(100);
        assert_eq!(u.input_tokens, 8);
        assert_eq!(u.cached_input_tokens, 12);
        assert_eq!(u.output_tokens, 4);
        assert!(!u.estimated);
        assert_eq!(fr.as_deref(), Some("stop"));

        // Without usage chunk -> estimates
        let mut acc2 = SseUsageAccumulator::new();
        acc2.feed_chunk(
            b"data: {\"choices\":[{\"delta\":{\"content\":\"12345678\"}}]}\n\ndata: [DONE]\n\n",
        );
        let (u2, _) = acc2.finalize(40);
        assert!(u2.estimated);
        assert_eq!(u2.input_tokens, 10);
        assert_eq!(u2.output_tokens, 2);
    }
}
