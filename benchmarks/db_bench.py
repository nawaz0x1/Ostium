#!/usr/bin/env python3
"""SQLite WAL database benchmark for Ostium's shared gateway/web database.

This is a standalone, dependency-free benchmark (Python stdlib only) that uses the exact
SQLite pragmas and schema from the production app:
- `journal_mode=WAL`, `synchronous=FULL` (configurable), `busy_timeout=15000`, `foreign_keys=ON`.
- Writes use `BEGIN IMMEDIATE` transactions, just like `crates/store/src/lib.rs` and
  `webapp/ostium_web/db.py`, so mixed concurrent readers/writers exercise real SQLite locking.

Workload modes map to real Ostium operations:
- `read`: concurrent auth lookups, catalog snapshot reads, dashboard reads.
- `write`: concurrent metering writes (`usage_events` inserts, shadow billing).
- `settlement`: live-billing writes (wallet update + ledger entry + usage event in one transaction).
- `gateway`: realistic shadow-billing gateway mix (auth cache occasionally misses, usage insert
  dominates, occasional dashboard/catalog reads).
- `mixed`: custom 70% reads / 30% writes-style general database load.

Usage:
    python3 benchmarks/db_bench.py --mode read --clients 16 --duration 5
    python3 benchmarks/db_bench.py --mode write --clients 16 --duration 5
    python3 benchmarks/db_bench.py --mode gateway --clients 16 --duration 5
    python3 benchmarks/db_bench.py --mode settlement --clients 8 --duration 5
    python3 benchmarks/db_bench.py --mode mixed --clients 16 --duration 5

The DB is created in a temporary directory by default (so it never touches `data/ostium.db`);
pass `--db /path/file.db` to benchmark a specific file.
"""

from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import random
import shutil
import sqlite3
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = REPO_ROOT / "migrations"

# ── Schema/seed helpers ─────────────────────────────────────────────────────


def open_conn(db_path: str, synchronous: str) -> sqlite3.Connection:
    """Opens a connection with the exact production pragmas used by Ostium."""
    conn = sqlite3.connect(
        db_path,
        timeout=15.0,
        isolation_level=None,  # explicit BEGIN IMMEDIATE / COMMIT control
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    conn.execute(f"PRAGMA synchronous = {synchronous}")
    conn.execute("PRAGMA temp_store = MEMORY")
    return conn


def initialize_db(db_path: str, synchronous: str) -> None:
    """Applies all migrations (0001..000N) and seeds rows needed for read/write workloads."""
    conn = open_conn(db_path, synchronous)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
            conn.executescript(sql_file.read_text(encoding="utf-8"))

        now = int(time.time())
        conn.execute("BEGIN IMMEDIATE")
        # Users + wallet + one API key row for auth lookup benchmarks.
        conn.execute(
            "INSERT INTO users (email, password_hash, role, status, created_at, updated_at) "
            "VALUES ('bench-user@local', 'not-a-real-hash', 'user', 'active', ?, ?)",
            (now, now),
        )
        user_id = conn.execute("SELECT id FROM users WHERE email='bench-user@local'").fetchone()[0]
        conn.execute(
            "INSERT INTO wallets (user_id, available_nano, reserved_nano, lifetime_topped_up_nano, "
            "lifetime_spent_nano, updated_at) VALUES (?, 1000000000000, 0, 0, 0, ?)",
            (user_id, now),
        )
        # sha256 of a fake key, only used as indexed lookup value.
        key_hash = "0" * 64
        conn.execute(
            "INSERT INTO api_keys (user_id, name, key_prefix, key_hash, enabled, created_at) "
            "VALUES (?, 'bench-key', 'sk-ost-bench', ?, 1, ?)",
            (user_id, key_hash, now),
        )
        key_id = conn.execute("SELECT id FROM api_keys WHERE key_hash=?", (key_hash,)).fetchone()[0]

        # Provider + upstream model + public model + price + target so catalog reads hit real joins.
        conn.execute(
            "INSERT INTO providers (name, slug, base_url, api_key_enc, kind, enabled, "
            "timeout_ms, stream_usage, created_at, updated_at) "
            "VALUES ('Bench Provider', 'bench-provider', 'https://bench.invalid/v1', X'01', "
            "'openai', 1, 30000, 1, ?, ?)",
            (now, now),
        )
        provider_id = conn.execute(
            "SELECT id FROM providers WHERE slug='bench-provider'"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO provider_models (provider_id, upstream_model_id, enabled, "
            "context_length, max_output_tokens, cost_input_nano, cost_output_nano, "
            "cost_cached_input_nano, cost_cache_write_nano, cost_source, cost_effective_from) "
            "VALUES (?, 'bench/upstream-model', 1, 1048576, 65536, 100, 400, 2, 0, 'manual', ?)",
            (provider_id, now),
        )
        pm_id = conn.execute(
            "SELECT id FROM provider_models WHERE upstream_model_id='bench/upstream-model'"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO models (slug, display_name, description, context_length, max_output_tokens, "
            "capabilities, auto_markup_enabled, auto_price_basis, enabled, sort_order, "
            "created_at, updated_at) VALUES ('bench-public-model', 'Bench Public Model', "
            "'Synthetic benchmark model', 1048576, 65536, '{}', 1, 'max', 1, 1, ?, ?)",
            (now, now),
        )
        model_id = conn.execute(
            "SELECT id FROM models WHERE slug='bench-public-model'"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO model_prices (model_id, input_nano, output_nano, cached_input_nano, "
            "cache_write_nano, source, markup_bps, effective_from, created_by, created_at) "
            "VALUES (?, 150, 600, 3, 0, 'auto_markup', 5000, ?, NULL, ?)",
            (model_id, now, now),
        )
        conn.execute(
            "INSERT INTO model_targets (model_id, provider_model_id, weight, priority, enabled, "
            "created_at) VALUES (?, ?, 100, 0, 1, ?)",
            (model_id, pm_id, now),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    return {
        "user_id": user_id,
        "key_hash": key_hash,
        "key_id": key_id,
        "model_id": model_id,
        "provider_id": provider_id,
        "pm_id": pm_id,
    }


# ── Operation primitives ────────────────────────────────────────────────────


def op_auth_read(conn: sqlite3.Connection, ctx: dict[str, Any], rng: random.Random) -> None:
    """Gateway API-key auth lookup (used when the 15 s in-memory key cache misses)."""
    conn.execute(
        "SELECT k.id, k.user_id, k.enabled, k.revoked_at, k.expires_at, k.allowed_model_ids, "
        "k.rpm_limit, k.tpm_limit, k.max_concurrent, k.spend_limit_nano, k.spent_nano, "
        "u.status FROM api_keys k JOIN users u ON u.id = k.user_id WHERE k.key_hash = ?",
        (ctx["key_hash"],),
    ).fetchone()


def op_catalog_read(conn: sqlite3.Connection, ctx: dict[str, Any], rng: random.Random) -> None:
    """Loads the gateway catalog snapshot rows (models + latest prices + targets)."""
    rows = conn.execute(
        "SELECT m.id, m.slug, m.display_name, m.context_length, m.max_output_tokens, "
        "mp.input_nano, mp.output_nano, mp.cached_input_nano, mp.cache_write_nano "
        "FROM models m LEFT JOIN model_prices mp ON mp.id = ("
        "  SELECT id FROM model_prices WHERE model_id = m.id AND effective_from <= ? "
        "  ORDER BY effective_from DESC, id DESC LIMIT 1"
        ") WHERE m.enabled = 1 ORDER BY m.sort_order, m.id",
        (int(time.time()),),
    ).fetchall()
    conn.execute(
        "SELECT mt.model_id, mt.weight, mt.priority, mt.enabled, pm.upstream_model_id, "
        "pm.cost_input_nano, pm.cost_output_nano, p.base_url, p.api_key_enc "
        "FROM model_targets mt JOIN provider_models pm ON pm.id = mt.provider_model_id "
        "JOIN providers p ON p.id = pm.provider_id WHERE mt.enabled = 1"
    ).fetchall()
    _ = rows


def op_dashboard_read(conn: sqlite3.Connection, ctx: dict[str, Any], rng: random.Random) -> None:
    """User dashboard recent-usage + aggregate stats reads (web control-plane traffic)."""
    conn.execute(
        "SELECT id, request_id, model_slug, status_code, input_tokens, cached_input_tokens, "
        "output_tokens, charge_nano, cost_nano, margin_nano, latency_ms, affinity_status, "
        "created_at FROM usage_events WHERE user_id = ? ORDER BY id DESC LIMIT 50",
        (ctx["user_id"],),
    ).fetchall()
    conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(total_tokens), 0), "
        "COALESCE(SUM(cached_input_tokens), 0), COALESCE(SUM(charge_nano), 0), "
        "COALESCE(SUM(cost_nano), 0), COALESCE(SUM(margin_nano), 0) FROM usage_events"
    ).fetchone()


def _insert_usage_conn(
    conn: sqlite3.Connection, ctx: dict[str, Any], rng: random.Random, seq: int
) -> None:
    now = int(time.time())
    request_id = f"bench_{os.getpid()}_{seq}"
    input_tokens = rng.randint(10, 500)
    cached_tokens = rng.randint(0, 200)
    output_tokens = rng.randint(5, 200)
    total = input_tokens + cached_tokens + output_tokens
    charge = input_tokens * 150 + cached_tokens * 3 + output_tokens * 600
    cost = input_tokens * 100 + cached_tokens * 2 + output_tokens * 400
    conn.execute(
        "INSERT INTO usage_events (request_id, user_id, api_key_id, source, model_id, model_slug, "
        "provider_id, upstream_model_id, endpoint, stream, status_code, finish_reason, "
        "input_tokens, cached_input_tokens, output_tokens, reasoning_tokens, total_tokens, "
        "sell_input_nano, sell_output_nano, sell_cached_nano, cost_input_nano, cost_output_nano, "
        "cost_cached_nano, charge_nano, cost_nano, margin_nano, shadow_billed, latency_ms, "
        "affinity_status, created_at, completed_at) "
        "VALUES (?, ?, ?, 'api', ?, 'bench-public-model', ?, 'bench/upstream-model', "
        "'/v1/chat/completions', 0, 200, 'stop', ?, ?, ?, 0, ?, 150, 600, 3, 100, 400, 2, ?, ?, ?, "
        "1, ?, 'hit', ?, ?)",
        (
            request_id,
            ctx["user_id"],
            ctx["key_id"],
            ctx["model_id"],
            ctx["provider_id"],
            input_tokens,
            cached_tokens,
            output_tokens,
            total,
            charge,
            cost,
            charge - cost,
            rng.randint(200, 2000),
            now,
            now,
        ),
    )


def op_usage_write(conn: sqlite3.Connection, ctx: dict[str, Any], rng: random.Random, seq: int) -> None:
    """One gateway usage-event insert in a short BEGIN IMMEDIATE transaction (shadow billing)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        _insert_usage_conn(conn, ctx, rng, seq)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def op_settlement_write(
    conn: sqlite3.Connection, ctx: dict[str, Any], rng: random.Random, seq: int
) -> None:
    """Live-billing settlement: wallet update + append-only ledger entry + usage event atomically."""
    now = int(time.time())
    request_id = f"bench_settle_{os.getpid()}_{seq}"
    charge = 10_000 + rng.randint(0, 50_000)
    conn.execute("BEGIN IMMEDIATE")
    try:
        wallet = conn.execute(
            "SELECT available_nano, reserved_nano, lifetime_spent_nano FROM wallets WHERE user_id = ?",
            (ctx["user_id"],),
        ).fetchone()
        available = wallet["available_nano"] - charge
        reserved = wallet["reserved_nano"]
        spent = wallet["lifetime_spent_nano"] + charge
        conn.execute(
            "UPDATE wallets SET available_nano = ?, lifetime_spent_nano = ?, updated_at = ? "
            "WHERE user_id = ?",
            (available, spent, now, ctx["user_id"]),
        )
        conn.execute(
            "INSERT INTO ledger_entries (user_id, kind, amount_nano, balance_after_nano, "
            "usage_id, idempotency_key, description, created_at) "
            "VALUES (?, 'usage', ?, ?, ?, ?, 'bench settlement', ?)",
            (
                ctx["user_id"],
                -charge,
                available + reserved,
                request_id,
                f"usage:{request_id}",
                now,
            ),
        )
        _insert_usage_conn(conn, ctx, rng, seq)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


# ── Scenario runner ─────────────────────────────────────────────────────────


def pick_weighted(items: list[tuple[Any, float]], rng: random.Random) -> Any:
    total = sum(weight for _, weight in items)
    target = rng.random() * total
    acc = 0.0
    for item, weight in items:
        acc += weight
        if target <= acc:
            return item
    return items[-1][0]


def choose_operation(mode: str, rng: random.Random) -> str:
    """Returns operation kind based on scenario weights."""
    if mode == "read":
        return pick_weighted(
            [("auth", 0.4), ("catalog", 0.15), ("dashboard", 0.45)], rng
        )
    if mode == "write":
        return "usage_write"
    if mode == "settlement":
        return "settlement_write"
    if mode == "gateway":
        # Realistic shadow-billing gateway: auth cache mostly in-memory (10% DB hits), each
        # completed request writes one usage row, occasional dashboard/catalog reads.
        return pick_weighted(
            [("auth", 0.08), ("catalog", 0.02), ("dashboard", 0.10), ("usage_write", 0.80)], rng
        )
    # mixed general DB load: ~70% reads / 30% writes
    return pick_weighted(
        [
            ("auth", 0.25),
            ("catalog", 0.10),
            ("dashboard", 0.35),
            ("usage_write", 0.30),
        ],
        rng,
    )


class WorkerStats:
    def __init__(self, max_latency_samples: int = 20_000) -> None:
        self.latencies_ms: list[float] = []
        self.max_latency_samples = max_latency_samples
        self.counts: dict[str, int] = {}
        self.errors: int = 0
        self.error_samples: list[str] = []
        self.seen = 0

    def record_latency(self, latency_ms: float, rng: random.Random) -> None:
        """Reservoir-samples latency measurements so long runs stay memory/pickle-safe."""
        self.seen += 1
        if len(self.latencies_ms) < self.max_latency_samples:
            self.latencies_ms.append(latency_ms)
        else:
            idx = rng.randint(0, self.seen - 1)
            if idx < self.max_latency_samples:
                self.latencies_ms[idx] = latency_ms


def worker(
    db_path: str,
    synchronous: str,
    ctx: dict[str, Any],
    mode: str,
    start_at: float,
    stop_at: float,
    stats: WorkerStats,
    worker_seed: int,
) -> None:
    rng = random.Random(worker_seed)
    conn = open_conn(db_path, synchronous)
    seq = 0
    try:
        while time.perf_counter() < start_at:
            time.sleep(0.001)
        while time.perf_counter() < stop_at:
            seq += 1
            op = choose_operation(mode, rng)
            t0 = time.perf_counter()
            try:
                if op == "auth":
                    op_auth_read(conn, ctx, rng)
                elif op == "catalog":
                    op_catalog_read(conn, ctx, rng)
                elif op == "dashboard":
                    op_dashboard_read(conn, ctx, rng)
                elif op == "usage_write":
                    op_usage_write(conn, ctx, rng, seq)
                elif op == "settlement_write":
                    op_settlement_write(conn, ctx, rng, seq)
                dt_ms = (time.perf_counter() - t0) * 1000.0
                stats.record_latency(dt_ms, rng)
                stats.counts[op] = stats.counts.get(op, 0) + 1
            except Exception as exc:  # noqa: BLE001 - benchmark records all failures
                stats.errors += 1
                if len(stats.error_samples) < 5:
                    stats.error_samples.append(str(exc))
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
    finally:
        conn.close()


def process_entry(
    db_path: str,
    synchronous: str,
    ctx: dict[str, Any],
    mode: str,
    start_at: float,
    stop_at: float,
    worker_seed: int,
    result_path: str,
) -> None:
    """Multiprocessing worker entry: avoids Python GIL contention and mirrors multi-process load.

    Writes results to a JSON file instead of a multiprocessing.Queue so large latency sample lists
    can never block on a full pipe (which would deadlock parent join()).
    """
    stats = WorkerStats()
    try:
        worker(db_path, synchronous, ctx, mode, start_at, stop_at, stats, worker_seed)
        payload = {
            "latencies_ms": stats.latencies_ms,
            "seen": stats.seen,
            "counts": stats.counts,
            "errors": stats.errors,
            "error_samples": stats.error_samples,
        }
    except Exception as exc:  # noqa: BLE001
        payload = {"latencies_ms": [], "seen": 0, "counts": {}, "errors": 1, "error_samples": [str(exc)]}
    Path(result_path).write_text(json.dumps(payload), encoding="utf-8")


def percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    idx = min(len(sorted_values) - 1, max(0, int(round((pct / 100.0) * (len(sorted_values) - 1)))))
    return sorted_values[idx]


def dir_size(path: Path) -> int:
    """Total size of the SQLite main DB + `-wal` + `-shm` files."""
    total = 0
    for suffix in ("", "-wal", "-shm"):
        candidate = path.parent / (path.name + suffix)
        if candidate.exists():
            total += candidate.stat().st_size
    return total


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mode", choices=["read", "write", "settlement", "gateway", "mixed"], default="mixed")
    parser.add_argument("--clients", type=int, default=16, help="concurrent worker connections/threads")
    parser.add_argument("--duration", type=float, default=5.0, help="seconds to run the workload")
    parser.add_argument("--synchronous", choices=["FULL", "NORMAL", "OFF"], default="FULL")
    parser.add_argument("--executor", choices=["process", "thread"], default="process",
                        help="process = realistic multi-process load (default); thread = single-process Python threads")
    parser.add_argument("--db", default=None, help="existing/new DB path (default: temp dir)")
    parser.add_argument("--json", action="store_true", help="emit JSON summary")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    tmpdir: str | None = None
    if args.db:
        db_path = os.path.abspath(args.db)
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        if os.path.exists(db_path):
            raise SystemExit(f"refusing to reuse existing DB {db_path}; pass a fresh path")
    else:
        tmpdir = tempfile.mkdtemp(prefix="ostium-db-bench-")
        db_path = os.path.join(tmpdir, "bench.db")

    ctx = initialize_db(db_path, args.synchronous)
    size_before = dir_size(Path(db_path))
    clients = max(1, args.clients)
    start_at = time.perf_counter() + 0.6
    stop_at = start_at + args.duration
    all_latencies: list[float] = []
    op_totals: dict[str, int] = {}
    errors = 0
    samples: list[str] = []

    if args.executor == "process":
        mp_ctx = multiprocessing.get_context("fork") if "fork" in multiprocessing.get_all_start_methods() else multiprocessing.get_context()
        results_dir = tempfile.mkdtemp(prefix="ostium-bench-results-")
        result_paths = [os.path.join(results_dir, f"worker_{i}.json") for i in range(clients)]
        procs = [
            mp_ctx.Process(
                target=process_entry,
                args=(
                    db_path,
                    args.synchronous,
                    ctx,
                    args.mode,
                    start_at,
                    stop_at,
                    args.seed + i,
                    result_paths[i],
                ),
                daemon=True,
            )
            for i in range(clients)
        ]
        for p in procs:
            p.start()
        for p in procs:
            p.join()
        for result_path in result_paths:
            if not os.path.exists(result_path):
                continue
            msg = json.loads(Path(result_path).read_text(encoding="utf-8"))
            all_latencies.extend(msg["latencies_ms"])
            errors += msg["errors"]
            samples.extend(msg["error_samples"])
            for k, v in msg["counts"].items():
                op_totals[k] = op_totals.get(k, 0) + v
        shutil.rmtree(results_dir, ignore_errors=True)
    else:
        stats_list = [WorkerStats() for _ in range(clients)]
        threads = [
            threading.Thread(
                target=worker,
                args=(db_path, args.synchronous, ctx, args.mode, start_at, stop_at, stats_list[i], args.seed + i),
                daemon=True,
            )
            for i in range(clients)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for s in stats_list:
            all_latencies.extend(s.latencies_ms)
            errors += s.errors
            samples.extend(s.error_samples)
            for k, v in s.counts.items():
                op_totals[k] = op_totals.get(k, 0) + v
    elapsed = max(0.001, time.perf_counter() - start_at)  # excludes warm-up delay
    all_latencies.sort()
    total_ops = sum(op_totals.values())
    reads = op_totals.get("auth", 0) + op_totals.get("catalog", 0) + op_totals.get("dashboard", 0)
    writes = op_totals.get("usage_write", 0) + op_totals.get("settlement_write", 0)
    p50 = statistics.median(all_latencies) if all_latencies else 0.0
    summary = {
        "mode": args.mode,
        "clients": args.clients,
        "duration_sec": round(elapsed, 3),
        "synchronous": args.synchronous,
        "executor": args.executor,
        "ops_total": total_ops,
        "ops_per_sec": round(total_ops / elapsed, 1) if elapsed > 0 else 0.0,
        "reads_total": reads,
        "reads_per_sec": round(reads / elapsed, 1) if elapsed > 0 else 0.0,
        "writes_total": writes,
        "writes_per_sec": round(writes / elapsed, 1) if elapsed > 0 else 0.0,
        "ops_breakdown": op_totals,
        "latency_ms": {
            "p50": round(p50, 3),
            "p90": round(percentile(all_latencies, 90), 3),
            "p95": round(percentile(all_latencies, 95), 3),
            "p99": round(percentile(all_latencies, 99), 3),
            "max": round(all_latencies[-1], 3) if all_latencies else 0.0,
        },
        "errors": errors,
        "error_samples": samples[:5],
        "db_bytes_before": size_before,
        "db_bytes_after": dir_size(Path(db_path)),
    }
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print(f"Ostium SQLite benchmark — mode={args.mode} clients={args.clients} executor={args.executor} duration={summary['duration_sec']}s synchronous={args.synchronous}")
        print(f"  Total throughput : {summary['ops_per_sec']:,.1f} ops/s ({total_ops:,} ops)")
        print(f"  Reads            : {summary['reads_per_sec']:,.1f} reads/s ({reads:,})")
        print(f"  Writes           : {summary['writes_per_sec']:,.1f} writes/s ({writes:,})")
        print(f"  Breakdown        : {op_totals}")
        print(f"  Latency (ms)     : p50={summary['latency_ms']['p50']} p90={summary['latency_ms']['p90']} p95={summary['latency_ms']['p95']} p99={summary['latency_ms']['p99']} max={summary['latency_ms']['max']}")
        print(f"  Errors           : {errors}")
        for e in samples[:3]:
            print(f"    error sample  : {e}")
        print(f"  DB+WAL growth    : {size_before:,} -> {summary['db_bytes_after']:,} bytes")
    if tmpdir:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return 0 if errors == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
