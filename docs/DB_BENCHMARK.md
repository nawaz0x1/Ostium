# Ostium SQLite Database Benchmark

Ostium's gateway (Rust) and webapp (Python) share one SQLite WAL database (`data/ostium.db`). This benchmark measures how many **reads** and **writes** the database layer can sustain under concurrent, realistic workloads using the exact production pragmas and schema.

Script: [`benchmarks/db_bench.py`](../benchmarks/db_bench.py) (Python stdlib only; creates an isolated temporary DB, never touches `data/ostium.db`).

---

## How to Run

```bash
# Concurrent reads (auth lookups + catalog + dashboard queries)
python3 benchmarks/db_bench.py --mode read --clients 8 --duration 3

# Shadow-billing writes (usage_events inserts in BEGIN IMMEDIATE transactions)
python3 benchmarks/db_bench.py --mode write --clients 8 --duration 3

# Live-billing settlement transactions (wallet update + ledger entry + usage event)
python3 benchmarks/db_bench.py --mode settlement --clients 8 --duration 3

# Realistic gateway mix (auth cache misses, usage insert dominates, occasional dashboard/catalog)
python3 benchmarks/db_bench.py --mode gateway --clients 8 --duration 3

# General mixed load (~70% reads / 30% writes)
python3 benchmarks/db_bench.py --mode mixed --clients 8 --duration 3

# JSON output or alternate durability:
python3 benchmarks/db_bench.py --mode write --clients 16 --duration 5 --json
python3 benchmarks/db_bench.py --mode write --clients 8 --duration 5 --synchronous NORMAL
```

Options:
- `--clients N` — concurrent worker processes (default 16; default executor is `process` to avoid Python GIL limits and mirror multi-process gateway+web load; use `--executor thread` to measure single-process threads).
- `--duration SECONDS` — measurement window (default 5).
- `--synchronous FULL|NORMAL|OFF` — SQLite durability mode; production uses `FULL` (default).
- `--db PATH` — benchmark a fresh DB file at a specific path (refuses to reuse an existing file).

## What It Simulates

| Mode | Real Ostium equivalent | Operation mix |
|---|---|---|
| `read` | API key auth cache misses, catalog snapshot loads, user/admin dashboard queries | 40% auth lookup (`api_keys JOIN users` by hash), 15% catalog (models + latest `model_prices` + targets + providers), 45% dashboard (recent usage + aggregate revenue/cost/margin) |
| `write` | Shadow-billing gateway metering | 100% `usage_events` insert per transaction (`BEGIN IMMEDIATE`) with realistic token rates/charges/costs/margin |
| `settlement` | Live-billing request settlement | 100% atomic transaction: update wallet + insert ledger entry + insert usage event |
| `gateway` | Realistic shadow-billing gateway | 80% usage writes, 8% auth reads (short-TTL key cache misses), 10% dashboard reads, 2% catalog reads |
| `mixed` | General control-plane + gateway DB contention | 25% auth, 10% catalog, 35% dashboard reads; 30% usage writes |

Pragmas are identical to production (`webapp/ostium_web/db.py` and `crates/store`):
`journal_mode=WAL`, `synchronous=FULL`, `busy_timeout=15000`, `foreign_keys=ON`, `temp_store=MEMORY`, and writes wrapped in `BEGIN IMMEDIATE`.

## Sample Results (this environment)

Measured on 12 vCPU Linux, Python 3.14, 8 worker processes, 3 second runs, `synchronous=FULL`, temporary DB on the local filesystem:

| Mode | Total ops/s | Reads/s | Writes/s | p50 latency | p95 latency | Errors |
|---|---:|---:|---:|---:|---:|---:|
| `read` | **291,145** | **291,145** | 0 | 0.018 ms | 0.039 ms | 0 |
| `write` (shadow usage insert) | **27,749** | 0 | **27,749** | 0.024 ms | 0.062 ms | 0 |
| `settlement` (live billing tx) | **16,219** | 0 | **16,219** | 0.042 ms | 0.117 ms | 0 |
| `gateway` realistic mix | **7,026** | 1,421 | 5,605 | 0.067 ms | 8.479 ms | 0 |
| `mixed` 70/30-style | **7,160** | 5,040 | 2,120 | 0.124 ms | 4.350 ms | 0 |

Notes:
- **Reads scale** with concurrent processes in WAL mode (8 processes → ~291k simple indexed/aggregate reads/s).
- **Writes are serialized by SQLite's single-writer lock**; `write` hits ~27.7k shadow metering commits/s, while `settlement` (wallet + ledger + usage in one transaction) does ~16.2k tx/s. Real disk durability (`synchronous=FULL` on ext4/NVMe/cloud disk) will be lower than this sandbox filesystem — always benchmark on target hardware using `--synchronous FULL`.
- Under mixed read+write contention, throughput is bounded by write-transaction serialization; p95 reflects `BUSY` waits when many writers compete. In real gateway workloads, upstream LLM latency dominates (typically single-digit to hundreds of requests/s), far below these ceilings.
- This benchmark measures the **database layer**, not the HTTP proxy or upstream LLM latency. For gateway HTTP throughput, see existing gateway e2e tests and load-test on the target host.

## Tuning / Scaling

- WAL mode allows readers during writes; keep read transactions short (dashboard queries are indexed/limited).
- Use `synchronous=FULL` for financial durability in production; `NORMAL` is faster but may lose the last transaction on power loss.
- Batch/checkpoint WAL (`wal_autocheckpoint` / periodic `wal_checkpoint`) for long-running high-write workloads; monitor DB/WAL size.
- When write contention or multi-node needs grow, migrate to Postgres + Redis/Valkey (`docs/PLAN.md` M5).
