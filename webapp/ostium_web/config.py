"""Runtime configuration for the Python `ostium-web` control plane.

Environment variables mirror the Rust web binary so existing systemd units,
docs and deployment scripts keep working:

- `OSTIUM_DATABASE_URL` (default `sqlite://data/ostium.db`)
- `OSTIUM_ENCRYPTION_KEY` (shared with `ostium-gateway`)
- `OSTIUM_WEB_BIND` (default `127.0.0.1:3001`)
- `OSTIUM_ADMIN_EMAIL`, `OSTIUM_ADMIN_PASSWORD` (optional first-boot admin seed)
- `OSTIUM_SECURE_COOKIES` (`true` behind HTTPS)
- `OSTIUM_AUTH_RATE_LIMIT_PER_MIN` (default `60`)
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


# Immutable runtime configuration assembled once from environment variables. Passed explicitly
# into ``create_app(config)`` so tests can construct isolated apps with temp DBs/ports.
@dataclass(frozen=True)
class Config:
    database_url: str
    db_path: str
    bind_host: str
    bind_port: int
    admin_email: str | None
    admin_password: str | None
    secure_cookies: bool
    auth_rate_limit_per_min: int
    migrations_dir: str | None = None


def resolve_sqlite_path(database_url: str) -> str:
    """Converts a `sqlite://...` URL into a filesystem path or `:memory:` URI.

    Supports:
    - `sqlite://data/ostium.db`
    - `sqlite:///var/lib/ostium/ostium.db`
    - `sqlite::memory:` / `:memory:`
    - a plain filesystem path (also accepted for convenience)
    """
    url = database_url.strip()
    if url in (":memory:", "sqlite::memory:"):
        return ":memory:"
    if url.startswith("sqlite:///"):
        return url[len("sqlite:///") - 1 :]  # keep leading '/'
    if url.startswith("sqlite://"):
        return url[len("sqlite://") :]
    if url.startswith("file:"):
        return url
    return url


def parse_bind(bind: str) -> tuple[str, int]:
    raw = bind.strip()
    if raw.startswith("["):
        host, _, port = raw.rpartition("]:")
        host = host.lstrip("[")
    else:
        host, sep, port = raw.rpartition(":")
        if not sep:
            return raw, 3001
    try:
        return (host or "127.0.0.1"), int(port)
    except ValueError as exc:
        raise ValueError(f"invalid OSTIUM_WEB_BIND: {bind!r}") from exc


def load_config() -> Config:
    database_url = os.environ.get("OSTIUM_DATABASE_URL", "sqlite://data/ostium.db")
    db_path = resolve_sqlite_path(database_url)
    host, port = parse_bind(os.environ.get("OSTIUM_WEB_BIND", "127.0.0.1:3001"))
    secure = os.environ.get("OSTIUM_SECURE_COOKIES", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    admin_email = os.environ.get("OSTIUM_ADMIN_EMAIL")
    admin_password = os.environ.get("OSTIUM_ADMIN_PASSWORD")
    try:
        rate_limit = int(os.environ.get("OSTIUM_AUTH_RATE_LIMIT_PER_MIN", "60"))
    except ValueError:
        rate_limit = 60
    return Config(
        database_url=database_url,
        db_path=db_path,
        bind_host=host,
        bind_port=port,
        admin_email=admin_email if admin_email and admin_email.strip() else None,
        admin_password=admin_password if admin_password else None,
        secure_cookies=secure,
        auth_rate_limit_per_min=max(rate_limit, 1),
        migrations_dir=os.environ.get("OSTIUM_MIGRATIONS_DIR"),
    )


def find_migrations_dir(explicit: str | None = None) -> Path:
    # Resolution order: explicit OSTIUM_MIGRATIONS_DIR → repo/archive root ``migrations/`` next to
    # the webapp package → package-local copy → current working directory. Raises a clear error
    # when deployments forget to copy migrations beside the webapp.

    """Locates `migrations/0001_initial.sql` without duplicating the SQL file."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    pkg = Path(__file__).resolve()
    candidates.extend(
        [
            pkg.parents[2] / "migrations",
            pkg.parent / "migrations",
            Path.cwd() / "migrations",
        ]
    )
    for c in candidates:
        if (c / "0001_initial.sql").is_file():
            return c
    raise FileNotFoundError(
        "could not locate migrations/0001_initial.sql "
        "(set OSTIUM_MIGRATIONS_DIR or run from the repository root)"
    )
