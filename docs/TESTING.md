# Ostium Testing Guide

Ostium has two test suites: Rust unit/integration tests for the data plane and Python pytest tests for the control plane + full-stack behavior against the real Rust gateway binary.

---

## 1. Commands

```bash
# Rust: fmt + clippy (-D warnings) + all Rust tests
cargo fmt --all -- --check
cargo clippy --workspace --all-targets -- -D warnings
cargo test --workspace

# Python webapp: install dev deps (FastAPI/uvicorn/jinja2/cryptography/argon2-cffi/requests + pytest/httpx)
python3 -m venv .venv && source .venv/bin/activate
pip install -r webapp/requirements-dev.txt

# Python tests need a built Rust gateway binary (auto-detected in target/debug or target/release;
# override with OSTIUM_GATEWAY_BIN=/abs/path/ostium-gateway)
cargo build -p ostium-gateway
PYTHONPATH=webapp python3 -m pytest -q webapp/tests

# Convenience targets
make check        # fmt + clippy + Rust tests + builds gateway + runs pytest suite
make test         # Rust tests only
make web-test     # Python tests only (builds gateway first)
```

CI (`.github/workflows/ci.yml`) runs the same sequence: Rust fmt/clippy/tests, then Python deps + pytest, then release build artifacts.

---

## 2. Test Matrix

### Rust (`crates/core`, `crates/store`, `crates/gateway`)
| Area | Tests |
|---|---|
| Money & percentages | `crates/core/src/money.rs` — USD/rate parsing, scientific notation, rounding half-up, basis points cap, RedPill formatting |
| Pricing & auto-markup | `crates/core/src/pricing.rs` — settlement math, hold planning/clamp/402, hybrid % + fixed add-on, Max/Weighted basis, `$0` guard, upstream `/models` RedPill/LiteLLM/`pricing_per_million`/Relace modality parsing |
| Usage parsing | `crates/core/src/usage.rs` — OpenAI cached/reasoning split, Anthropic cache buckets, SSE accumulator + estimation |
| Affinity/routing | `crates/core/src/affinity.rs` — hint precedence, content-prefix stability, weighted rendezvous distribution |
| Catalog | `crates/core/src/catalog.rs` — RedPill object shape, pricing formatting, zero provider leakage, ETag |
| Crypto/store | `crates/store/src/crypto.rs` — AES-GCM roundtrip/tamper/wrong key, Argon2id; `lib.rs` — DB sync/auto-markup, last-admin guard, wallet/ledger invariant |
| Gateway runtime | `crates/gateway/src/state.rs` — RPM/TPM/max-concurrency limiters & guard release; `crates/gateway/tests/e2e_gateway.rs` — mock upstream sync, multi-target Max markup, ETag/304, sticky affinity, failover, SSE metering; `crates/core/src/anthropic.rs` — request/response/SSE translation + count_tokens unit tests |

### Python (`webapp/tests`)
| File | Coverage |
|---|---|
| `test_core_units.py` | Byte-compatible crypto (key derivation modes, AES-GCM blob layout, Argon2id PHC, API key/token formats), money parsing/format/markup, pricing variants + Relace modality arrays + auto-markup guards |
| `test_e2e.py` | Full stack with **real Rust gateway binary** + mock upstream: CSRF, provider create/sync, Relace pricing, public model + 50% + fixed markup, target linking, RBAC role invalidation, last-admin guard, Python-encrypted key decrypted by Rust gateway, `/v1/models` ETag/304/no-leak, JSON/SSE chat metering, affinity hit, admin overview/audit, page rendering |
| `test_admin_features.py` | Auto-link slug-matching models; percentage/fixed global + per-model markup toggles; daily schedule settings validation; routing affinity summary; provider health test/update/delete; provider model edit/delete; model partial update/targets/visibility/manual price; users set-balance/add/subtract, suspend/activate, email, notes; admin key create/edit limits/revoke; config export redaction/secrets export, dry-run rollback, merge/replace import; import validation; partial update preservation; trial credit; logout CSRF |
| `test_web_security.py` | Security headers (CSP/nosniff/DENY/HSTS), Secure/HttpOnly cookie flags, per-IP auth rate limit, 2 MB body limit, CSRF rejection, maintainer cannot modify admin accounts |
| `test_gateway_limits.py` | Rust gateway enforcement of admin-configured per-key TPM/RPM/max-concurrent limits (SSE slow upstream) |
| `test_anthropic.py` | Real Rust gateway + mock upstream: `/v1/messages` JSON + streaming translation event order, x-api-key auth, tool/system translation, `/v1/messages/count_tokens`, Anthropic error envelopes, `/v1/messages` metering endpoint |
| `test_docs.py` | Verifies key documentation files exist, relative README links resolve, and `/docs` connect page renders curl/OpenAI/Anthropic/Claude Code/Codex/OpenCode snippets |

### Manual / deployment verification
- Local: `make check`, start web + gateway, sign in, provider test/sync, create public model/target, `/v1/models`, chat curl.
- Production checklist (`docs/SETUP.md` §7): systemd active, Caddy SSE flush, Litestream restore drill, HTTPS cookie flags, audit log writes, backup snapshot.

---

## 2b. Database Benchmark

`benchmarks/db_bench.py` measures shared SQLite read/write capacity under realistic modes (`read`, `write`, `settlement`, `gateway`, `mixed`). See [`DB_BENCHMARK.md`](DB_BENCHMARK.md) for methodology, commands and sample results.

## 3. Notes for Future Agents

- Add Rust tests in the module (`#[cfg(test)]`) for pure logic or `crates/gateway/tests/` for gateway behavior.
- Add Python tests under `webapp/tests/`; use `Config(...)` + `create_app(cfg)` with a temp DB file and `TestClient`. For gateway e2e, spawn the compiled binary with `OSTIUM_GATEWAY_BIN` detection helper patterns in `test_e2e.py`/`test_gateway_limits.py`.
- Never point tests at real upstream APIs; use `ThreadingHTTPServer` mock upstreams on loopback.
- Keep numeric expectations in cents/nano-USD integers, not floats.
