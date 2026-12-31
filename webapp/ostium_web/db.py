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
    def __init__(self, db_path: str, migrations_dir: str | None = None) -> None:
        self.db_path = db_path
        self.migrations_dir = migrations_dir
        if db_path != ":memory:" and not db_path.startswith("file:"):
            parent = Path(db_path).resolve().parent
            if parent and not parent.exists():
                parent.mkdir(parents=True, exist_ok=True)

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.db_path,
            timeout=15.0,
            isolation_level=None,  # explicit transaction control
            check_same_thread=False,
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
        """Applies WAL mode and all shared SQL migrations idempotently (sorted by filename)."""
        migrations_dir = find_migrations_dir(self.migrations_dir)
        migration_files = sorted(migrations_dir.glob("*.sql"))
        if not migration_files:
            raise FileNotFoundError(f"no .sql migrations in {migrations_dir}")
        conn = self._open()
        try:
            if self.db_path != ":memory:" and "mode=memory" not in self.db_path:
                conn.execute("PRAGMA journal_mode = WAL")
            for path in migration_files:
                conn.executescript(path.read_text(encoding="utf-8"))
            log.info("applied %d shared SQL migration(s) from %s", len(migration_files), migrations_dir)
        finally:
            conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Short `BEGIN IMMEDIATE` write transaction shared with the Rust gateway."""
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
