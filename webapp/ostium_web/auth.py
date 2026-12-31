"""Session cookies, CSRF verification and server-side RBAC helpers."""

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
    """Uses the trusted reverse-proxy XFF hop only when the direct peer is loopback."""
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
    auth = require_user(request, store, verify_csrf)
    if auth["user"]["role"] not in ("maintainer", "admin"):
        raise WebError(403, "staff privileges (maintainer or admin) required")
    return auth


def require_admin(request: Request, store: Store, verify_csrf: bool) -> dict[str, Any]:
    auth = require_user(request, store, verify_csrf)
    if auth["user"]["role"] != "admin":
        raise WebError(403, "admin privileges required")
    return auth


class AuthRateLimiter:
    """Small in-memory per-IP sliding-window limiter for login/signup/reset abuse."""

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
