"""SQLite connection and transaction helpers for the control plane.

The Rust gateway and Python webapp share one SQLite WAL database. Every write
uses `BEGIN IMMEDIATE` with a generous `busy_timeout` so the two processes
serialize cleanly instead of corrupting or starving one another.
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .config import find_migrations_dir

log = logging.getLogger("ostium_web.db")


class Database:
    """Factory for SQLite connections with consistent pragmas and transaction semantics.

    Each operation opens a short-lived connection (``sqlite3`` is fast locally) and closes it
    immediately; write methods wrap their SQL in ``transaction(conn)`` (``BEGIN IMMEDIATE``) so
    the Rust gateway and Python webapp serialize cleanly on the shared WAL database. ``:memory:``
    is backed by a shared-cache URI and a keeper connection so per-operation connections see the
    same in-memory schema (used by tests).
    """

    def __init__(self, db_path: str, migrations_dir: str | None = None) -> None:
        self.db_path = db_path
        self.migrations_dir = migrations_dir
        self._uri = db_path.startswith("file:")
        self._memory_keeper: sqlite3.Connection | None = None
        if db_path == ":memory:":
            # Shared-cache in-memory URI so every short-lived connection sees the same DB.
            self.db_path = "file:ostium_memdb?mode=memory&cache=shared"
            self._uri = True
            self._memory_keeper = sqlite3.connect(
                self.db_path, uri=True, check_same_thread=False
            )
        elif not self._uri:
            parent = Path(db_path).resolve().parent
            if parent and not parent.exists():
                parent.mkdir(parents=True, exist_ok=True)

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.db_path,
            timeout=15.0,
            isolation_level=None,  # explicit transaction control
            check_same_thread=False,
            uri=self._uri,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 15000")
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA temp_store = MEMORY")
        return conn

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = self._open()
        try:
            yield conn
        finally:
            conn.close()

    def initialize(self) -> None:
        """Creates parent dirs, enables WAL for file DBs and applies every ``migrations/*.sql``
        file in sorted order. Migrations use ``IF NOT EXISTS``/``INSERT OR IGNORE`` so both Rust
        ``sqlx::migrate!`` and Python can initialize the same DB independently and repeatedly.
        """
        """Applies WAL mode and all shared SQL migrations idempotently (sorted by filename)."""
        migrations_dir = find_migrations_dir(self.migrations_dir)
        migration_files = sorted(migrations_dir.glob("*.sql"))
        if not migration_files:
            raise FileNotFoundError(f"no .sql migrations in {migrations_dir}")
        conn = self._open()
        try:
            if self.db_path != ":memory:" and "mode=memory" not in self.db_path:
                conn.execute("PRAGMA journal_mode = WAL")
            is_fresh = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'"
                ).fetchone()
                is None
            )
            for path in migration_files:
                conn.executescript(path.read_text(encoding="utf-8"))
            if is_fresh:
                # Security default: fresh deployments bill live until an admin opts into shadow mode.
                conn.execute(
                    "UPDATE settings SET value = 'false' WHERE key = 'shadow_billing_enabled'"
                )
                conn.commit()
            log.info("applied %d shared SQL migration(s) from %s", len(migration_files), migrations_dir)
        finally:
            conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Short ``BEGIN IMMEDIATE`` write transaction shared with the Rust gateway.

    ``BEGIN IMMEDIATE`` acquires SQLite's write lock up front, preventing mid-transaction upgrade
    failures under concurrent gateway writes. All wallet/ledger/audit mutations must run inside
    one of these transactions to preserve the invariant
    ``available_nano + reserved_nano == SUM(ledger_entries.amount_nano)``.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    else:
        conn.execute("COMMIT")
