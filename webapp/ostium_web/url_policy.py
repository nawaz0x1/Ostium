"""Central outbound URL and user-supplied URL validation helpers.

Security goals:
- Reject dangerous schemes (javascript:, data:, file:, ...), embedded credentials, control/quote
  characters, and malformed host/port combinations.
- Reject cloud metadata / link-local / unspecified / multicast literal addresses.
- Keep self-hosted loopback/private upstreams usable for operators (DNS-level blocking is applied
  separately by the sync client, which also resolves hostnames).
"""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

BLOCKED_HOSTNAMES = {
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "instance-data",
    "instance-data.ec2.internal",
}

_CONTROL_OR_QUOTE_RE = re.compile(r"[\x00-\x1f\x7f'\"<>\\\s]")


def validate_http_url(
    raw: object,
    label: str = "url",
    *,
    allow_query: bool = True,
    allow_fragment: bool = True,
    max_len: int = 2048,
) -> str:
    """Returns a trimmed URL or raises ValueError with a user-safe message."""
    if not isinstance(raw, str):
        raise ValueError(f"{label} must be a string")
    val = raw.strip()
    if not val:
        return ""
    if len(val) > max_len:
        raise ValueError(f"{label} is too long")
    if _CONTROL_OR_QUOTE_RE.search(val):
        raise ValueError(f"{label} contains invalid characters")
    try:
        parts = urlsplit(val)
    except ValueError as exc:
        raise ValueError(f"{label} is not a valid URL") from exc
    if parts.scheme not in ("http", "https"):
        raise ValueError(f"{label} must start with https:// or http://")
    if parts.username is not None or parts.password is not None:
        raise ValueError(f"{label} must not contain embedded credentials")
    if not parts.hostname:
        raise ValueError(f"{label} must include a valid host")
    if not allow_query and parts.query:
        raise ValueError(f"{label} must not contain a query string")
    if not allow_fragment and parts.fragment:
        raise ValueError(f"{label} must not contain a fragment")
    try:
        _ = parts.port
    except ValueError as exc:
        raise ValueError(f"{label} has an invalid port") from exc

    host = parts.hostname.strip().lower().rstrip(".")
    if not host or host in BLOCKED_HOSTNAMES:
        raise ValueError(f"{label} host is not allowed")
    # Literal IP address checks only (hostnames are resolved and checked by the sync client).
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if (
            ip.is_link_local
            or ip.is_unspecified
            or ip.is_multicast
            or ip.is_reserved
        ):
            raise ValueError(f"{label} points to a disallowed network address")
    return val


def validate_public_url(raw: object, label: str = "url") -> str:
    """Strict base URL setting validation (no query/fragment/credentials)."""
    return validate_http_url(raw, label, allow_query=False, allow_fragment=False, max_len=1024)


def validate_provider_base_url(raw: object) -> str:
    """Validates a provider base URL stored in the DB (no trailing slash)."""
    val = validate_http_url(raw, "provider base_url", allow_query=False, allow_fragment=False)
    if not val:
        raise ValueError("provider base_url is required")
    return val.rstrip("/")


def validate_checkout_url(raw: object, label: str = "checkout_url") -> str:
    """Validates a hosted-payment redirect URL.

    Only https is accepted; local http is allowed solely for localhost/loopback hosts.
    """
    val = validate_http_url(raw, label, allow_query=True, allow_fragment=True)
    if not val:
        return ""
    parts = urlsplit(val)
    if parts.scheme == "https":
        return val
    host = (parts.hostname or "").lower()
    if parts.scheme == "http" and host in ("localhost", "127.0.0.1", "::1"):
        return val
    raise ValueError(f"{label} must use https://")


def validate_data_or_image_url(raw: object, label: str = "logo_url") -> str:
    """Allows local ``/path``, https images, or base64 image data URLs (rejects protocol-relative ``//``)."""
    if not isinstance(raw, str):
        raise ValueError(f"{label} must be a string")
    val = raw.strip()
    if not val:
        return ""
    if len(val) > 500_000:
        raise ValueError(f"{label} is too large")
    if val.startswith("//"):
        raise ValueError(f"{label} must not be protocol-relative")
    if val.startswith("data:image/"):
        if not re.match(r"^data:image/(png|jpeg|jpg|gif|webp|svg\+xml);base64,", val):
            raise ValueError(f"{label} data URL must be a base64 png/jpeg/gif/webp/svg image")
        return val
    if val.startswith("/"):
        if _CONTROL_OR_QUOTE_RE.search(val):
            raise ValueError(f"{label} contains invalid characters")
        return val
    return validate_http_url(val, label, allow_query=True, allow_fragment=True, max_len=500_000)
