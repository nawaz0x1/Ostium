#!/usr/bin/env bash
# Demonstrates upstream prompt-cache hits through the Ostium Rust gateway.
#
# Usage:
#   export OSTIUM_API_KEY="sk-ost-..."          # your Ostium API key
#   ./examples/cache_hit_demo.sh
#
# Optional overrides:
#   export OSTIUM_BASE_URL="http://127.0.0.1:3000"
#   export OSTIUM_MODEL="deepseek-ai/DeepSeek-V4.1-Flash-1214"
#
# Why this works: the prompt prefix is ~220 repeated sentences (~2,400 tokens), well above
# upstream providers' prompt-cache minimum (~1,024 tokens). The first identical request writes
# the cache and reports cached_tokens=0; the second identical request reuses the same provider
# (sticky X-Ostium-Session affinity) and reports cached_tokens > 0 in usage.
set -euo pipefail

BASE="${OSTIUM_BASE_URL:-http://127.0.0.1:3000}"
KEY="${OSTIUM_API_KEY:?set OSTIUM_API_KEY=sk-ost-... first}"
MODEL="${OSTIUM_MODEL:-deepseek-ai/DeepSeek-V4.1-Flash-1214}"
SESSION="${OSTIUM_SESSION:-cache-hit-demo-session}"

# Build the same long request body once and reuse it for both calls.
BODY="$(python3 - "$MODEL" <<'PY'
import json, sys
model = sys.argv[1]
prefix = "The quick brown fox jumps over the lazy dog. " * 220
print(json.dumps({
    "model": model,
    "messages": [{"role": "user", "content": prefix + "\nReply with: pong"}],
    "max_tokens": 8,
    "stream": False,
}))
PY
)"

for i in 1 2; do
  echo "--- request $i (same body, same session) ---"
  curl -s "$BASE/v1/chat/completions" \
    -H "Authorization: Bearer $KEY" \
    -H "Content-Type: application/json" \
    -H "X-Ostium-Session: $SESSION" \
    -d "$BODY" \
  | python3 -c 'import json,sys
data = json.load(sys.stdin)
if "error" in data:
    print("ERROR:", json.dumps(data["error"]))
else:
    print("content:", data.get("choices", [{}])[0].get("message", {}).get("content"))
    print("usage:  ", json.dumps(data.get("usage")))
'
  sleep 1
done

echo
echo "Expected: request 1 cached_tokens = 0 (cache write), request 2 cached_tokens > 0 (cache hit)."
