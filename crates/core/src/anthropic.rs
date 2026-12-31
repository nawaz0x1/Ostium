//! Anthropic Messages API (`/v1/messages`, `count_tokens`) compatibility layer.
//!
//! Pure translation + streaming state machine shared by the gateway route handlers:
//! - [`anthropic_to_openai`] converts Anthropic request JSON into an OpenAI
//!   `POST /chat/completions` body (system prompt, multimodal blocks, `tool_use`/`tool_result`,
//!   tools/tool_choice, stop sequences, max_tokens/temperature/top_p/stream).
//! - [`openai_to_anthropic`] converts a non-streaming OpenAI chat completion response into an
//!   Anthropic `message` object with `text`/`tool_use` blocks, mapped stop reason, and usage.
//! - [`AnthropicSseTranslator`] converts OpenAI SSE chunks into the Anthropic SSE event sequence:
//!   `message_start` → `content_block_start` → `content_block_delta` (`text_delta` /
//!   `input_json_delta`) → `content_block_stop` → `message_delta` → `message_stop`.
//! - [`estimate_anthropic_input_tokens`] provides the free `/v1/messages/count_tokens` estimate.
//!
//! No floats are used for money/usage; all token counts are integers.

use serde_json::{Value, json};

fn collect_text_blocks(content: Option<&Value>, sep: &str) -> String {
    match content {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Array(items)) => {
            let mut out = String::new();
            for b in items {
                if let Some(obj) = b.as_object()
                    && obj.get("type").and_then(Value::as_str) == Some("text")
                    && let Some(text) = obj.get("text").and_then(Value::as_str)
                {
                    if !out.is_empty() {
                        out.push_str(sep);
                    }
                    out.push_str(text);
                }
            }
            out
        }
        _ => String::new(),
    }
}

fn gen_tool_id() -> String {
    use std::sync::atomic::{AtomicU64, Ordering};
    use std::time::{SystemTime, UNIX_EPOCH};
    static COUNTER: AtomicU64 = AtomicU64::new(1);
    let seq = COUNTER.fetch_add(1, Ordering::Relaxed);
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos() as u64)
        .unwrap_or(0);
    format!("toolu_{nanos:x}{seq:x}")
}

/// Builds an Anthropic image content block's OpenAI `image_url` part.
fn image_part(block: &Value) -> Option<Value> {
    let src = block.get("source")?.as_object()?;
    let url = match src.get("type").and_then(Value::as_str) {
        Some("base64") => {
            let media = src
                .get("media_type")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .unwrap_or("image/png");
            let data = src.get("data").and_then(Value::as_str)?;
            format!("data:{media};base64,{data}")
        }
        Some("url") => src.get("url").and_then(Value::as_str)?.to_string(),
        _ => return None,
    };
    Some(json!({
        "type": "image_url",
        "image_url": { "url": url }
    }))
}

fn map_tool_choice(tc: &Value) -> Option<Value> {
    let obj = tc.as_object()?;
    match obj.get("type").and_then(Value::as_str)? {
        "auto" => Some(Value::String("auto".into())),
        "any" => Some(Value::String("required".into())),
        "none" => Some(Value::String("none".into())),
        "tool" => {
            let name = obj.get("name").and_then(Value::as_str)?;
            Some(json!({
                "type": "function",
                "function": { "name": name }
            }))
        }
        _ => None,
    }
}

/// Translates an Anthropic Messages request JSON into an OpenAI chat-completions body.
///
/// `model` is the public model slug sent upstream later rewritten by the gateway to the target's
/// `upstream_model_id`; `stream` forces the OpenAI `stream` flag.
pub fn anthropic_to_openai(req: &Value, model: &str, stream: bool) -> Result<Value, String> {
    let Some(obj) = req.as_object() else {
        return Err("request body must be a JSON object".into());
    };
    let Some(messages) = obj.get("messages").and_then(Value::as_array) else {
        return Err("messages: field required and must be an array".into());
    };

    let mut out = serde_json::Map::new();
    out.insert("model".into(), Value::String(model.to_string()));
    let max_tokens = obj
        .get("max_tokens")
        .and_then(Value::as_u64)
        .map(|n| n.clamp(1, 10_000_000))
        .unwrap_or(1024);
    out.insert("max_tokens".into(), json!(max_tokens));
    if let Some(v) = obj.get("temperature").and_then(Value::as_f64) {
        out.insert("temperature".into(), json!(v));
    }
    if let Some(v) = obj.get("top_p").and_then(Value::as_f64) {
        out.insert("top_p".into(), json!(v));
    }
    if let Some(seqs) = obj.get("stop_sequences").and_then(Value::as_array) {
        let stops: Vec<Value> = seqs
            .iter()
            .filter_map(|v| v.as_str().map(|s| Value::String(s.to_string())))
            .collect();
        if !stops.is_empty() {
            out.insert("stop".into(), Value::Array(stops));
        }
    }
    if stream {
        out.insert("stream".into(), Value::Bool(true));
    }

    let mut openai_messages: Vec<Value> = Vec::new();
    let system_text = collect_text_blocks(obj.get("system"), "\n");
    if !system_text.is_empty() {
        openai_messages.push(json!({"role": "system", "content": system_text}));
    }

    for m in messages {
        let Some(m_obj) = m.as_object() else {
            continue;
        };
        let Some(role) = m_obj.get("role").and_then(Value::as_str) else {
            continue;
        };
        let content = m_obj.get("content");
        if role == "assistant" {
            let mut text = String::new();
            let mut tool_calls: Vec<Value> = Vec::new();
            match content {
                Some(Value::String(s)) => text.push_str(s),
                Some(Value::Array(blocks)) => {
                    for b in blocks {
                        let Some(bo) = b.as_object() else { continue };
                        match bo.get("type").and_then(Value::as_str) {
                            Some("text") => {
                                if let Some(t) = bo.get("text").and_then(Value::as_str) {
                                    text.push_str(t);
                                }
                            }
                            Some("tool_use") => {
                                let Some(name) = bo.get("name").and_then(Value::as_str) else {
                                    continue;
                                };
                                let id = bo
                                    .get("id")
                                    .and_then(Value::as_str)
                                    .filter(|s| !s.is_empty())
                                    .map(str::to_string)
                                    .unwrap_or_else(gen_tool_id);
                                let args = bo
                                    .get("input")
                                    .map(|v| v.to_string())
                                    .unwrap_or_else(|| "{}".into());
                                tool_calls.push(json!({
                                    "id": id,
                                    "type": "function",
                                    "function": { "name": name, "arguments": args }
                                }));
                            }
                            _ => {}
                        }
                    }
                }
                _ => {}
            }
            let mut am = serde_json::Map::new();
            am.insert("role".into(), Value::String("assistant".into()));
            am.insert("content".into(), Value::String(text));
            if !tool_calls.is_empty() {
                am.insert("tool_calls".into(), Value::Array(tool_calls));
            }
            openai_messages.push(Value::Object(am));
        } else {
            match content {
                Some(Value::String(s)) => {
                    openai_messages.push(json!({"role": "user", "content": s}));
                }
                Some(Value::Array(blocks)) => {
                    let mut parts: Vec<Value> = Vec::new();
                    for b in blocks {
                        let Some(bo) = b.as_object() else { continue };
                        match bo.get("type").and_then(Value::as_str) {
                            Some("text") => {
                                if let Some(t) = bo.get("text").and_then(Value::as_str) {
                                    parts.push(json!({"type": "text", "text": t}));
                                }
                            }
                            Some("image") => {
                                if let Some(p) = image_part(b) {
                                    parts.push(p);
                                }
                            }
                            Some("tool_result") => {
                                let tid =
                                    bo.get("tool_use_id").and_then(Value::as_str).unwrap_or("");
                                let text = collect_text_blocks(bo.get("content"), "\n");
                                openai_messages.push(json!({
                                    "role": "tool",
                                    "tool_call_id": tid,
                                    "content": text
                                }));
                            }
                            _ => {}
                        }
                    }
                    if parts.len() == 1
                        && parts[0].get("type").and_then(Value::as_str) == Some("text")
                    {
                        let t = parts[0]
                            .get("text")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_string();
                        openai_messages.push(json!({"role": "user", "content": t}));
                    } else if !parts.is_empty() {
                        openai_messages.push(json!({"role": "user", "content": parts}));
                    }
                }
                _ => {}
            }
        }
    }
    out.insert("messages".into(), Value::Array(openai_messages));

    if let Some(tools) = obj.get("tools").and_then(Value::as_array) {
        let mut openai_tools = Vec::new();
        for t in tools {
            let Some(t_obj) = t.as_object() else { continue };
            let Some(name) = t_obj
                .get("name")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
            else {
                continue;
            };
            let mut func = serde_json::Map::new();
            func.insert("name".into(), Value::String(name.to_string()));
            if let Some(desc) = opt_str(t_obj.get("description")) {
                func.insert("description".into(), Value::String(desc));
            }
            if let Some(schema) = t_obj.get("input_schema") {
                func.insert("parameters".into(), schema.clone());
            }
            openai_tools.push(json!({"type": "function", "function": Value::Object(func)}));
        }
        if !openai_tools.is_empty() {
            out.insert("tools".into(), Value::Array(openai_tools));
            if let Some(tc) = obj.get("tool_choice")
                && let Some(mapped) = map_tool_choice(tc)
            {
                out.insert("tool_choice".into(), mapped);
            }
        }
    }
    Ok(Value::Object(out))
}

fn opt_str(v: Option<&Value>) -> Option<String> {
    v.and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .map(str::to_string)
}

/// Maps an OpenAI `finish_reason` to an Anthropic `stop_reason`.
pub fn map_stop_reason(finish_reason: Option<&str>, has_tool_calls: bool) -> &'static str {
    let base = match finish_reason.unwrap_or("") {
        "length" => "max_tokens",
        "tool_calls" | "function_call" => "tool_use",
        _ => "end_turn",
    };
    if base != "max_tokens" && has_tool_calls {
        "tool_use"
    } else {
        base
    }
}

fn split_openai_usage(usage: Option<&Value>) -> (u64, u64, u64) {
    let (mut prompt, mut completion, mut cached) = (0u64, 0u64, 0u64);
    if let Some(u) = usage.and_then(Value::as_object) {
        prompt = u.get("prompt_tokens").and_then(Value::as_u64).unwrap_or(0);
        completion = u
            .get("completion_tokens")
            .and_then(Value::as_u64)
            .unwrap_or(0);
        cached = u
            .get("prompt_tokens_details")
            .and_then(|d| d.get("cached_tokens"))
            .and_then(Value::as_u64)
            .unwrap_or(0)
            .min(prompt);
    }
    (prompt.saturating_sub(cached), completion, cached)
}

/// Converts a non-streaming OpenAI chat-completion JSON response into an Anthropic message.
pub fn openai_to_anthropic(oa: &Value, public_model: &str, message_id: &str) -> Value {
    let mut content: Vec<Value> = Vec::new();
    let choice = oa
        .get("choices")
        .and_then(Value::as_array)
        .and_then(|a| a.first());
    let message = choice.and_then(|c| c.get("message"));
    let mut has_tool_calls = false;

    if let Some(text) = message
        .and_then(|m| m.get("content"))
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
    {
        content.push(json!({"type": "text", "text": text}));
    }
    if let Some(tcs) = message
        .and_then(|m| m.get("tool_calls"))
        .and_then(Value::as_array)
    {
        for tc in tcs {
            let Some(tc_obj) = tc.as_object() else {
                continue;
            };
            let func = tc_obj.get("function").and_then(Value::as_object);
            let name = func
                .and_then(|f| f.get("name"))
                .and_then(Value::as_str)
                .unwrap_or("");
            let args = func
                .and_then(|f| f.get("arguments"))
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty());
            let input = args
                .and_then(|a| serde_json::from_str::<Value>(a).ok())
                .filter(Value::is_object)
                .unwrap_or_else(|| json!({}));
            let id = tc_obj
                .get("id")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .map(str::to_string)
                .unwrap_or_else(gen_tool_id);
            content.push(json!({
                "type": "tool_use",
                "id": id,
                "name": name,
                "input": input
            }));
            has_tool_calls = true;
        }
    }
    if content.is_empty() {
        content.push(json!({"type": "text", "text": ""}));
    }
    let finish_reason = choice
        .and_then(|c| c.get("finish_reason"))
        .and_then(Value::as_str);
    let stop_reason = map_stop_reason(finish_reason, has_tool_calls);
    let (input_tokens, output_tokens, cached) = split_openai_usage(oa.get("usage"));
    let mut usage = serde_json::Map::new();
    usage.insert("input_tokens".into(), json!(input_tokens));
    usage.insert("output_tokens".into(), json!(output_tokens));
    if cached > 0 {
        usage.insert("cache_read_input_tokens".into(), json!(cached));
    }

    json!({
        "id": message_id,
        "type": "message",
        "role": "assistant",
        "model": public_model,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": null,
        "usage": Value::Object(usage)
    })
}

/// Estimates input tokens for `/v1/messages/count_tokens` from request JSON bytes (ceil(bytes/4)).
pub fn estimate_anthropic_input_tokens(req: &Value) -> u64 {
    let bytes = req.get("system").map(|v| v.to_string().len()).unwrap_or(0)
        + req
            .get("messages")
            .map(|v| v.to_string().len())
            .unwrap_or(0)
        + req.get("tools").map(|v| v.to_string().len()).unwrap_or(0);
    // Account for message/role/tool overhead in addition to text bytes.
    let base = (bytes as u64).div_ceil(4);
    let message_count = req
        .get("messages")
        .and_then(Value::as_array)
        .map(|a| a.len() as u64)
        .unwrap_or(0);
    base + message_count * 4 + 4
}

/// Streaming OpenAI SSE → Anthropic SSE translator.
pub struct AnthropicSseTranslator {
    model: String,
    message_id: String,
    line_buf: Vec<u8>,
    started: bool,
    next_block: usize,
    text_block: Option<usize>,
    text_open: bool,
    tools: Vec<ToolSlot>,
    finish_reason: Option<String>,
    input_tokens: u64,
    cached_tokens: u64,
    output_tokens: u64,
    have_usage: bool,
    finished: bool,
}

#[derive(Default)]
struct ToolSlot {
    oa_index: usize,
    block_index: usize,
    started: bool,
    id: String,
    name: String,
}

impl AnthropicSseTranslator {
    pub fn new(model: &str, message_id: &str, estimated_input_tokens: u64) -> Self {
        Self {
            model: model.to_string(),
            message_id: message_id.to_string(),
            line_buf: Vec::with_capacity(4096),
            started: false,
            next_block: 0,
            text_block: None,
            text_open: false,
            tools: Vec::new(),
            finish_reason: None,
            input_tokens: estimated_input_tokens,
            cached_tokens: 0,
            output_tokens: 0,
            have_usage: false,
            finished: false,
        }
    }

    fn emit(out: &mut String, event: &str, data: &Value) {
        out.push_str("event: ");
        out.push_str(event);
        out.push_str("\ndata: ");
        out.push_str(&data.to_string());
        out.push_str("\n\n");
    }

    /// Emits `message_start` immediately (useful to send as soon as the upstream stream begins).
    pub fn start(&mut self, out: &mut String) {
        self.ensure_started(out);
    }

    fn ensure_started(&mut self, out: &mut String) {
        if self.started {
            return;
        }
        self.started = true;
        let msg = json!({
            "id": self.message_id,
            "type": "message",
            "role": "assistant",
            "model": self.model,
            "content": [],
            "stop_reason": null,
            "stop_sequence": null,
            "usage": { "input_tokens": self.input_tokens, "output_tokens": 0 }
        });
        Self::emit(
            out,
            "message_start",
            &json!({"type": "message_start", "message": msg}),
        );
    }

    fn close_text(&mut self, out: &mut String) {
        if !self.text_open {
            return;
        }
        if let Some(idx) = self.text_block {
            Self::emit(
                out,
                "content_block_stop",
                &json!({"type": "content_block_stop", "index": idx}),
            );
        }
        self.text_open = false;
    }

    fn slot_for(&mut self, oa_index: usize) -> usize {
        if let Some(pos) = self.tools.iter().position(|t| t.oa_index == oa_index) {
            return pos;
        }
        self.tools.push(ToolSlot {
            oa_index,
            ..Default::default()
        });
        self.tools.len() - 1
    }

    fn process_json(&mut self, j: &Value, out: &mut String) {
        if let Some(u) = j.get("usage") {
            let (input, output, cached) = split_openai_usage(Some(u));
            if output > 0 || input + cached > 0 {
                self.input_tokens = input;
                self.cached_tokens = cached;
                self.output_tokens = output;
                self.have_usage = true;
            }
        }
        let Some(choices) = j.get("choices").and_then(Value::as_array) else {
            return;
        };
        for ch in choices {
            if let Some(fr) = ch.get("finish_reason").and_then(Value::as_str) {
                self.finish_reason = Some(fr.to_string());
            }
            let Some(delta) = ch.get("delta") else {
                continue;
            };
            if let Some(content) = delta
                .get("content")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
            {
                self.ensure_started(out);
                let idx = match self.text_block {
                    Some(i) => i,
                    None => {
                        let i = self.next_block;
                        self.next_block += 1;
                        self.text_block = Some(i);
                        Self::emit(
                            out,
                            "content_block_start",
                            &json!({
                                "type": "content_block_start",
                                "index": i,
                                "content_block": {"type": "text", "text": ""}
                            }),
                        );
                        i
                    }
                };
                self.text_open = true;
                Self::emit(
                    out,
                    "content_block_delta",
                    &json!({
                        "type": "content_block_delta",
                        "index": idx,
                        "delta": {"type": "text_delta", "text": content}
                    }),
                );
            }
            if let Some(tcs) = delta.get("tool_calls").and_then(Value::as_array) {
                for tc in tcs {
                    let oa_index = tc.get("index").and_then(Value::as_u64).unwrap_or(0) as usize;
                    let slot_idx = self.slot_for(oa_index);
                    let id = tc.get("id").and_then(Value::as_str).unwrap_or("");
                    let func = tc.get("function");
                    let name = func
                        .and_then(|f| f.get("name"))
                        .and_then(Value::as_str)
                        .unwrap_or("");
                    let args = func
                        .and_then(|f| f.get("arguments"))
                        .and_then(Value::as_str)
                        .unwrap_or("");
                    let started = self.tools[slot_idx].started;
                    if !started {
                        let becomes_started = !(name.is_empty() && id.is_empty());
                        if becomes_started {
                            self.ensure_started(out);
                            self.close_text(out);
                            let block_index = self.next_block;
                            self.next_block += 1;
                            let slot = &mut self.tools[slot_idx];
                            slot.started = true;
                            slot.block_index = block_index;
                            if !id.is_empty() {
                                slot.id = id.to_string();
                            }
                            if !name.is_empty() {
                                slot.name = name.to_string();
                            }
                            let block_id = if slot.id.is_empty() {
                                format!("toolu_{}", slot.block_index)
                            } else {
                                slot.id.clone()
                            };
                            let block_name = slot.name.clone();
                            Self::emit(
                                out,
                                "content_block_start",
                                &json!({
                                    "type": "content_block_start",
                                    "index": block_index,
                                    "content_block": {
                                        "type": "tool_use",
                                        "id": block_id,
                                        "name": block_name,
                                        "input": {}
                                    }
                                }),
                            );
                        }
                    }
                    if self.tools[slot_idx].started && !args.is_empty() {
                        let block_index = self.tools[slot_idx].block_index;
                        Self::emit(
                            out,
                            "content_block_delta",
                            &json!({
                                "type": "content_block_delta",
                                "index": block_index,
                                "delta": {"type": "input_json_delta", "partial_json": args}
                            }),
                        );
                    }
                }
            }
        }
    }

    /// Feeds a raw upstream SSE byte chunk and appends any translated Anthropic SSE events to `out`.
    pub fn feed(&mut self, chunk: &[u8], out: &mut String) {
        self.line_buf.extend_from_slice(chunk);
        while let Some(pos) = self.line_buf.iter().position(|b| *b == b'\n') {
            let line_bytes: Vec<u8> = self.line_buf.drain(..=pos).collect();
            let line = String::from_utf8_lossy(&line_bytes);
            let line = line.trim_end_matches(['\r', '\n']);
            let Some(rest) = line.strip_prefix("data:") else {
                continue;
            };
            let data = rest.trim();
            if data.is_empty() || data == "[DONE]" {
                continue;
            }
            if let Ok(j) = serde_json::from_str::<Value>(data) {
                self.process_json(&j, out);
            }
        }
    }

    /// Flushes closing blocks, `message_delta` (stop reason + usage) and `message_stop`.
    pub fn finish(&mut self, out: &mut String) {
        if self.finished {
            return;
        }
        self.finished = true;
        self.ensure_started(out);
        self.close_text(out);
        let has_tools = self.tools.iter().any(|t| t.started);
        let mut block_indices: Vec<usize> = self
            .tools
            .iter()
            .filter(|t| t.started)
            .map(|t| t.block_index)
            .collect();
        block_indices.sort_unstable();
        for idx in block_indices {
            Self::emit(
                out,
                "content_block_stop",
                &json!({"type": "content_block_stop", "index": idx}),
            );
        }
        let stop_reason = map_stop_reason(self.finish_reason.as_deref(), has_tools);
        let mut usage = serde_json::Map::new();
        usage.insert("output_tokens".into(), json!(self.output_tokens));
        if self.have_usage {
            usage.insert("input_tokens".into(), json!(self.input_tokens));
            if self.cached_tokens > 0 {
                usage.insert("cache_read_input_tokens".into(), json!(self.cached_tokens));
            }
        }
        Self::emit(
            out,
            "message_delta",
            &json!({
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": null},
                "usage": Value::Object(usage)
            }),
        );
        Self::emit(out, "message_stop", &json!({"type": "message_stop"}));
    }

    /// Protocol-safe Anthropic keep-alive ping frame.
    pub fn ping_frame() -> &'static [u8] {
        b"event: ping\ndata: {\"type\":\"ping\"}\n\n"
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn translates_anthropic_request_text_image_tools_tool_result() {
        let req = json!({
            "model": "public-model",
            "max_tokens": 512,
            "temperature": 0.2,
            "stop_sequences": ["END"],
            "system": [{"type": "text", "text": "You are concise."}],
            "messages": [
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": [
                    {"type": "text", "text": "Checking weather."},
                    {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {"city": "Dhaka"}}
                ]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_1", "content": [{"type": "text", "text": "sunny"}]},
                    {"type": "text", "text": "Summarize"},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAA"}}
                ]}
            ],
            "tools": [{"name": "get_weather", "description": "Weather", "input_schema": {"type": "object"}}],
            "tool_choice": {"type": "auto"}
        });
        let oa = anthropic_to_openai(&req, "public-model", true).unwrap();
        assert_eq!(oa["model"], "public-model");
        assert_eq!(oa["max_tokens"], 512);
        assert_eq!(oa["stream"], true);
        assert_eq!(oa["temperature"], 0.2);
        assert_eq!(oa["stop"], json!(["END"]));
        let msgs = oa["messages"].as_array().unwrap();
        assert_eq!(msgs[0]["role"], "system");
        assert_eq!(msgs[0]["content"], "You are concise.");
        assert_eq!(msgs[1]["role"], "user");
        assert_eq!(msgs[1]["content"], "Hello");
        assert_eq!(msgs[2]["role"], "assistant");
        assert_eq!(msgs[2]["tool_calls"][0]["function"]["name"], "get_weather");
        assert_eq!(msgs[3]["role"], "tool");
        assert_eq!(msgs[3]["tool_call_id"], "toolu_1");
        assert_eq!(msgs[3]["content"], "sunny");
        assert_eq!(msgs[4]["role"], "user");
        assert_eq!(msgs[4]["content"][0]["text"], "Summarize");
        assert_eq!(
            msgs[4]["content"][1]["image_url"]["url"],
            "data:image/png;base64,AAA"
        );
        assert_eq!(oa["tools"][0]["function"]["name"], "get_weather");
        assert_eq!(oa["tools"][0]["function"]["parameters"]["type"], "object");
        assert_eq!(oa["tool_choice"], "auto");
    }

    #[test]
    fn rejects_missing_messages() {
        assert!(anthropic_to_openai(&json!({}), "m", false).is_err());
        assert!(anthropic_to_openai(&json!([]), "m", false).is_err());
    }

    #[test]
    fn translates_openai_response_text_tools_and_usage() {
        let oa = json!({
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hi"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 80}}
        });
        let anth = openai_to_anthropic(&oa, "public-model", "msg_1");
        assert_eq!(anth["id"], "msg_1");
        assert_eq!(anth["type"], "message");
        assert_eq!(anth["model"], "public-model");
        assert_eq!(anth["content"][0]["type"], "text");
        assert_eq!(anth["content"][0]["text"], "Hi");
        assert_eq!(anth["stop_reason"], "end_turn");
        assert_eq!(anth["usage"]["input_tokens"], 20);
        assert_eq!(anth["usage"]["cache_read_input_tokens"], 80);
        assert_eq!(anth["usage"]["output_tokens"], 20);

        let tool_oa = json!({
            "choices": [{"message": {"role": "assistant", "content": null, "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": "{\"city\":\"Dhaka\"}"}}
            ]}, "finish_reason": "tool_calls"}]
        });
        let tool_anth = openai_to_anthropic(&tool_oa, "m", "msg_2");
        assert_eq!(tool_anth["content"][0]["type"], "tool_use");
        assert_eq!(tool_anth["content"][0]["name"], "get_weather");
        assert_eq!(tool_anth["content"][0]["input"]["city"], "Dhaka");
        assert_eq!(tool_anth["stop_reason"], "tool_use");
    }

    #[test]
    fn translates_openai_sse_into_anthropic_events_with_tools_and_usage() {
        let mut tr = AnthropicSseTranslator::new("public-model", "msg_3", 50);
        let mut out = String::new();
        let chunks = [
            b"data: {\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"Hel\"}}]}\n\n".as_slice(),
            b"data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"lo\"}}]}\n\n",
            b"data: {\"choices\":[{\"index\":0,\"delta\":{\"tool_calls\":[{\"index\":0,\"id\":\"call_1\",\"type\":\"function\",\"function\":{\"name\":\"get_weather\",\"arguments\":\"{\\\"city\\\":\"}}]}}]}\n\n",
            b"data: {\"choices\":[{\"index\":0,\"delta\":{\"tool_calls\":[{\"index\":0,\"function\":{\"arguments\":\"\\\"Dhaka\\\"}\"}}]},\"finish_reason\":\"tool_calls\"}]}\n\n",
            b"data: {\"choices\":[],\"usage\":{\"prompt_tokens\":100,\"completion_tokens\":25,\"prompt_tokens_details\":{\"cached_tokens\":80}}}\n\n",
            b"data: [DONE]\n\n",
        ];
        for c in chunks {
            tr.feed(c, &mut out);
        }
        tr.finish(&mut out);
        assert!(out.contains("event: message_start"));
        assert!(out.contains("event: content_block_start"));
        assert!(out.contains("\"type\":\"text_delta\""));
        assert!(out.contains("\"text\":\"Hel\""));
        assert!(out.contains("\"text\":\"lo\""));
        assert!(out.contains("\"type\":\"tool_use\""));
        assert!(out.contains("\"type\":\"input_json_delta\""));
        assert!(out.contains("\"partial_json\":\"{\\\"city\\\":\""));
        assert!(out.contains("\"type\":\"content_block_stop\""));
        assert!(out.contains("\"type\":\"message_delta\""));
        assert!(out.contains("\"stop_reason\":\"tool_use\""));
        assert!(out.contains("\"output_tokens\":25"));
        assert!(out.contains("\"cache_read_input_tokens\":80"));
        assert!(out.ends_with("event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"));
        // Ordering invariants for Anthropic clients.
        let start = out.find("event: message_start").unwrap();
        let delta = out.find("event: message_delta").unwrap();
        let stop = out.find("event: message_stop").unwrap();
        assert!(start < delta && delta < stop);
    }

    #[test]
    fn estimates_count_tokens_deterministically() {
        let req = json!({"messages": [{"role": "user", "content": "Hello world"}]});
        let est = estimate_anthropic_input_tokens(&req);
        assert!(est >= 10);
        assert_eq!(est, estimate_anthropic_input_tokens(&req));
    }
}
