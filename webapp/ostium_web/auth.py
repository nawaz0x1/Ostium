"""Session cookies, CSRF verification and server-side RBAC helpers.

Security contract (mirrors the removed Rust ``crates/web/src/auth.rs`` and
``docs/WEBAPP_TRANSITION.md`` §3.3):

- ``ostium_session`` cookie: ``HttpOnly; SameSite=Lax; Secure`` when configured; SQLite stores
  only SHA-256(token) in ``sessions.token_hash``.
- ``ostium_csrf`` cookie: readable by same-origin JS; every session-authenticated POST/DELETE
  (including logout) must echo it in ``X-CSRF-Token``; verified against
  ``sessions.csrf_token_hash`` using constant-time comparison.
- RBAC helpers are server-side guards called at the top of every protected route:
  ``require_user`` (any active session), ``require_staff`` (maintainer/admin), ``require_admin``.
- ``AuthRateLimiter`` is a small in-memory per-IP sliding window used for login/signup abuse
  control; it is intentionally per-process (single-host deployment).
"""

from __future__ import annotations

import hmac
import threading
import time
from collections import defaultdict, deque
from typing import Any

from fastapi import Request, Response

from .crypto import sha256_hex
from .store import Store, StoreError, forbidden, unauthorized

SESSION_COOKIE_NAME = "ostium_session"
CSRF_COOKIE_NAME = "ostium_csrf"
SESSION_TTL_SEC = 7 * 24 * 3600


class WebError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def extract_cookie(request: Request, name: str) -> str | None:
    """Reads a cookie value from Starlette's parsed cookies or the raw Cookie header fallback."""
    val = request.cookies.get(name)
    if val and val.strip():
        return val
    # Fallback for unusual header cases (e.g. multiple Cookie headers).
    raw = request.headers.get("cookie")
    if not raw:
        return None
    for part in raw.split(";"):
        k, sep, v = part.strip().partition("=")
        if sep and k.strip() == name and v.strip():
            return v.strip()
    return None


def client_ip(request: Request) -> str:
    """Resolves the client IP used for rate limiting and audit metadata.

    The direct peer is trusted only when it is loopback (Caddy on the same host); in that case the
    right-most X-Forwarded-For hop is used, which is the value appended by the trusted proxy. For
    direct/non-loopback peers the socket address is used so clients cannot spoof XFF.
    """
    peer = request.client.host if request.client else "unknown"
    if peer in ("127.0.0.1", "::1", "localhost"):
        xff = request.headers.get("x-forwarded-for")
        if xff:
            # Right-most hop is appended by the trusted local proxy (resists client spoofing).
            return xff.split(",")[-1].strip()
    return peer


def attach_session_cookies(
    response: Response, session_token: str, csrf_token: str, secure: bool
) -> None:
    """Sets both auth cookies after successful login/signup (7-day max-age)."""
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=session_token,
        max_age=SESSION_TTL_SEC,
        path="/",
        httponly=True,
        samesite="lax",
        secure=secure,
    )
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=csrf_token,
        max_age=SESSION_TTL_SEC,
        path="/",
        httponly=False,
        samesite="lax",
        secure=secure,
    )


def clear_session_cookies(response: Response, secure: bool = False) -> None:
    response.delete_cookie(
        SESSION_COOKIE_NAME, path="/", samesite="lax", secure=secure
    )
    response.delete_cookie(CSRF_COOKIE_NAME, path="/", samesite="lax", secure=secure)


def require_user(request: Request, store: Store, verify_csrf: bool) -> dict[str, Any]:
    """Authenticates the session cookie and optionally verifies ``X-CSRF-Token``.

    Returns ``{"user": {...}, "csrf_token_hash": "..."}`` or raises ``WebError`` 401/403.
    """
    raw_token = extract_cookie(request, SESSION_COOKIE_NAME)
    if not raw_token:
        raise WebError(401, "authentication required")
    try:
        auth = store.authenticate_session(raw_token)
    except StoreError as exc:
        raise WebError(500, "internal session error") from exc
    if auth is None:
        raise WebError(401, "invalid or expired session")
    if verify_csrf:
        provided = (request.headers.get("x-csrf-token") or "").strip()
        if not provided or not hmac.compare_digest(
            sha256_hex(provided), auth["csrf_token_hash"]
        ):
            raise WebError(403, "missing or invalid X-CSRF-Token header")
    return auth


def require_staff(request: Request, store: Store, verify_csrf: bool) -> dict[str, Any]:
    """Requires an active ``maintainer`` or ``admin`` session (403 for regular users)."""
    auth = require_user(request, store, verify_csrf)
    if auth["user"]["role"] not in ("maintainer", "admin"):
        raise WebError(403, "staff privileges (maintainer or admin) required")
    return auth


def require_admin(request: Request, store: Store, verify_csrf: bool) -> dict[str, Any]:
    """Requires an active ``admin`` session (used for roles, settings, config import, secrets)."""
    auth = require_user(request, store, verify_csrf)
    if auth["user"]["role"] != "admin":
        raise WebError(403, "admin privileges required")
    return auth


class AuthRateLimiter:
    """Small in-memory per-IP sliding-window limiter for login/signup/reset abuse.

    Keys are ``action:ip`` (e.g. ``login:1.2.3.4``); each key keeps timestamps within the last
    60 seconds. When the map grows beyond 10k keys only idle buckets are evicted so active limits
    are never reset wholesale. Thread-safe because sync FastAPI routes run in a threadpool.
    """

    def __init__(self, limit_per_minute: int) -> None:
        self.limit = max(1, int(limit_per_minute))
        self._lock = threading.Lock()
        self._events: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            q = self._events[key]
            cutoff = now - 60.0
            while q and q[0] < cutoff:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            if len(self._events) > 10_000:
                # Evict only idle buckets instead of resetting every active limit.
                stale = [
                    k
                    for k, events in self._events.items()
                    if not events or events[-1] < cutoff
                ]
                for k in stale[:2000]:
                    self._events.pop(k, None)
            return True
