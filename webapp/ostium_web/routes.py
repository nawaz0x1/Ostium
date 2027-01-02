"""FastAPI application: parity JSON API + polished Jinja2 UI for ``ostium-web``.

Route/section map (all routes are sync ``def`` handlers so blocking SQLite/crypto/HTTP/requests
work runs in FastAPI's threadpool and never blocks the event loop):

- Pages: ``GET /`` landing/catalog, ``GET /app`` user dashboard, ``GET /docs`` connect/setup guide
  (alias ``/connect``), ``GET /admin`` staff control room, ``GET /health``.
- Auth: ``POST /auth/signup`` (respects ``signup_enabled``, grants optional trial promo credit,
  creates dev-log verification token), ``POST /auth/login``, ``POST /auth/logout`` (CSRF),
  ``GET /auth/verify``.
- User self-service (session cookie): ``GET /api/me``, ``GET/POST /api/keys``,
  ``DELETE /api/keys/{id}``, ``GET /api/usage``.
- Admin JSON API: overview, providers (CRUD/test/sync/sync-all), provider models, public models
  (partial update/auto-markup/manual price/targets/visibility/affinity), users (credits/set
  balance/role/status/email/notes), global API keys (create/update limits/revoke), settings,
  config export/import, audit log.

Cross-cutting rules:
- ``require_user/require_staff/require_admin`` enforce session + CSRF before mutations; all errors
  are normalized to ``{"error": "..."}`` JSON with Rust-compatible status mapping.
- Security middleware adds CSP/nosniff/DENY/referrer policy/HSTS/cache-control and enforces the
  2 MB JSON body cap. All money/markup inputs are validated via ``money.parse_*`` and capped.
- State is held in ``app.state.store`` (SQLite repository) and ``app.state.rate_limiter``.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
from xml.sax.saxutils import escape as xml_escape
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.concurrency import run_in_threadpool

from .auth import (
    AuthRateLimiter,
    CSRF_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    attach_session_cookies,
    clear_session_cookies,
    client_ip,
    extract_cookie,
    require_admin,
    require_staff,
    require_user,
    WebError,
)
from .config import Config, load_config
from .crypto import EncryptionKey, sha256_hex
from .db import Database
from .money import (
    MoneyError,
    format_bps_as_percent,
    format_nano_usd,
    format_rate_per_million,
    parse_percent_to_bps,
    parse_price_per_million,
    parse_usd_to_nano,
)
from .store import Store, StoreError, rates_dict, validation
from .url_policy import (
    validate_data_or_image_url,
    validate_http_url,
    validate_public_url,
)
from . import payments as crypto_payments
from .payments import PaymentError
from .sync import (
    SyncError,
    sync_all_enabled_providers,
    sync_provider_prices_via_http,
    test_provider_connectivity,
)

log = logging.getLogger("ostium_web")

from . import __version__

APP_VERSION = __version__
MAX_WEB_BODY_BYTES = 2 * 1024 * 1024


class BodyLimitMiddleware:
    """ASGI-level request body cap that also catches chunked bodies without Content-Length."""

    def __init__(self, app, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method") not in ("POST", "PUT", "PATCH", "DELETE"):
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        raw_len = headers.get(b"content-length")
        if raw_len:
            try:
                if int(raw_len) > self.max_bytes:
                    await _send_413(send)
                    return
            except ValueError:
                await _send_413(send)
                return
        events = []
        total = 0
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                return
            chunk = message.get("body", b"") or b""
            total += len(chunk)
            if total > self.max_bytes:
                await _send_413(send)
                return
            events.append(message)
            if not message.get("more_body", False):
                break
        index = 0

        async def replay():
            nonlocal index
            if index < len(events):
                msg = events[index]
                index += 1
                return msg
            return {"type": "http.request", "body": b"", "more_body": False}

        await self.app(scope, replay, send)


async def _send_413(send) -> None:
    body = b'{"error":"request body too large"}'
    await send({
        "type": "http.response.start",
        "status": 413,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ],
    })
    await send({"type": "http.response.body", "body": body})


def _store_error_status(kind: str) -> int:
    return {
        "validation": 400,
        "not_found": 404,
        "conflict": 409,
        "unauthorized": 401,
        "forbidden": 403,
    }.get(kind, 500)


def _json_error(status_code: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": message})


def _mapping(payload: Any, allow_empty: bool = False) -> dict[str, Any]:
    """Validates request JSON is an object (or returns {} when the endpoint accepts empty bodies)."""
    if payload is None:
        if allow_empty:
            return {}
        raise WebError(400, "request body is required")
    if not isinstance(payload, dict):
        raise WebError(400, "invalid JSON body")
    return payload


def _require_str(payload: dict[str, Any], key: str) -> str:
    v = payload.get(key)
    if not isinstance(v, str):
        raise WebError(400, f"field '{key}' is required")
    return v


def _opt_int(payload: dict[str, Any], key: str, default: int | None = None) -> int | None:
    v = payload.get(key)
    if v is None:
        return default
    if isinstance(v, bool):
        raise WebError(400, f"field '{key}' must be an integer")
    try:
        return int(v)
    except (TypeError, ValueError) as exc:
        raise WebError(400, f"field '{key}' must be an integer") from exc


def _opt_bool(payload: dict[str, Any], key: str, default: bool) -> bool:
    v = payload.get(key)
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() in ("true", "1", "yes", "on")
    return bool(v)


def _resolve_markup_bps(payload: dict[str, Any]) -> int | None:
    """Resolves a model/global markup from ``markup_bps`` or decimal ``markup_percent`` (0-100000000 bps)."""
    if payload.get("markup_bps") is not None:
        try:
            bps = int(payload["markup_bps"])
        except (TypeError, ValueError) as exc:
            raise WebError(400, "markup_bps must be an integer") from exc
        if bps < 0:
            raise WebError(400, "markup_bps cannot be negative")
        if bps > 100_000_000:
            raise WebError(400, "markup_bps out of range")
        return bps
    pct = payload.get("markup_percent")
    if isinstance(pct, str) and pct.strip():
        try:
            return parse_percent_to_bps(pct.strip())
        except MoneyError as exc:
            raise WebError(400, str(exc)) from exc
    if pct is not None and not isinstance(pct, str):
        raise WebError(400, "invalid markup_percent")
    return None


def _resolve_fixed_bucket(direct_nano: Any, per_million_str: Any) -> int | None:
    """Resolves a fixed-point add-on from nano-USD or USD-per-1M string; blank inherits defaults."""
    if direct_nano is not None:
        try:
            nano = int(direct_nano)
        except (TypeError, ValueError) as exc:
            raise WebError(400, "fixed markup must be an integer") from exc
        if nano < 0:
            raise WebError(400, "fixed-point markup cannot be negative")
        if nano > 9_223_372_036_854_775_807:
            raise WebError(400, "fixed-point markup out of range")
        return nano
    if per_million_str is not None:
        if not isinstance(per_million_str, str):
            raise WebError(400, "invalid fixed markup value")
        if not per_million_str.strip():
            return None
        try:
            return parse_price_per_million(per_million_str.strip())
        except MoneyError as exc:
            raise WebError(400, str(exc)) from exc
    return None


def _resolve_fixed_overrides(payload: dict[str, Any]) -> dict[str, int | None]:
    return {
        "input_nano": _resolve_fixed_bucket(
            payload.get("fixed_markup_input_nano"), payload.get("fixed_input_per_million")
        ),
        "output_nano": _resolve_fixed_bucket(
            payload.get("fixed_markup_output_nano"), payload.get("fixed_output_per_million")
        ),
        "cached_input_nano": _resolve_fixed_bucket(
            payload.get("fixed_markup_cached_input_nano"),
            payload.get("fixed_cached_input_per_million"),
        ),
        "cache_write_nano": _resolve_fixed_bucket(
            payload.get("fixed_markup_cache_write_nano"),
            payload.get("fixed_cache_write_per_million"),
        ),
    }


def _parse_rates_per_million(
    inp: Any, out: Any, cached: Any, write: Any
) -> dict[str, int]:
    try:
        return rates_dict(
            parse_price_per_million(inp if isinstance(inp, str) else str(inp)),
            parse_price_per_million(out if isinstance(out, str) else str(out)),
            parse_price_per_million(cached if isinstance(cached, str) else str(cached)),
            parse_price_per_million(write if isinstance(write, str) else str(write)),
        )
    except MoneyError as exc:
        raise WebError(400, str(exc)) from exc


def _settings_display(raw: dict[str, str]) -> dict[str, Any]:
    """Adds human-friendly derived settings (percent, fixed $/1M, trial USD) to raw settings map."""
    out: dict[str, Any] = {k: v for k, v in raw.items() if not k.endswith("_enc")}
    out.setdefault("auto_price_sync_mode", "interval")
    out.setdefault("auto_price_sync_time", "03:00")
    out.setdefault("percentage_markup_enabled", "true")
    out.setdefault("fixed_markup_enabled", "true")
    out.setdefault("rate_limits_enabled", "true")
    out.setdefault("default_rpm_limit", "0")
    out.setdefault("default_tpm_limit", "0")
    out.setdefault("default_max_concurrent", "0")
    out.setdefault("site_domain", "")
    out.setdefault("public_web_url", "")
    out.setdefault("public_gateway_url", "")
    out.setdefault("site_name", "Quantflow")
    out.setdefault("site_browser_title", "")
    out.setdefault("landing_headline", "One API.")
    out.setdefault("landing_headline_highlight", "Every model.")
    out.setdefault(
        "landing_lead",
        "Call published LLM models with one key. Live pricing, streaming, exact usage billing and automatic prompt-cache routing.",
    )
    out.setdefault("site_logo_url", "")
    out.setdefault("site_logo_text", "O")
    out.setdefault("site_logo_box_enabled", "true")
    out.setdefault("site_logo_box_color", "#ffffff")
    out.setdefault("site_default_theme", "system")
    out.setdefault("accent_color", "#f5a623")
    out.setdefault("contact_enabled", "true")
    out.setdefault("contact_title", "Contact Us")
    out.setdefault(
        "contact_description",
        "Need help with your account, API keys, billing or integrations? Reach out through one of the channels below.",
    )
    out.setdefault("contact_email", "")
    out.setdefault("contact_response_time", "We usually reply within 1 business day.")
    out.setdefault("contact_support_url", "")
    out.setdefault("contact_discord_url", "")
    out.setdefault("contact_x_url", "")
    out.setdefault("contact_github_url", "")
    try:
        out["default_markup_percent"] = format_bps_as_percent(
            int(raw.get("default_markup_bps", "5000"))
        )
    except (ValueError, TypeError):
        pass
    for nano_key, ppm_key in (
        ("default_fixed_input_nano", "default_fixed_input_per_million"),
        ("default_fixed_output_nano", "default_fixed_output_per_million"),
        ("default_fixed_cached_input_nano", "default_fixed_cached_input_per_million"),
        ("default_fixed_cache_write_nano", "default_fixed_cache_write_per_million"),
    ):
        try:
            out[ppm_key] = format_rate_per_million(int(raw.get(nano_key, "0")))
        except (ValueError, TypeError):
            pass
    try:
        out["trial_credit_usd"] = format_nano_usd(int(raw.get("trial_credit_nano", "0")))
    except (ValueError, TypeError):
        pass
    return out


_SAFE_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?(\:[0-9]{1,5})?$")


def _safe_request_host(request: Request) -> str:
    host = request.headers.get("host", "").strip().lower()
    if host.startswith("["):
        end_b = host.find("]")
        return host[: end_b + 1] if end_b != -1 else ""
    return host if _SAFE_HOST_RE.fullmatch(host) else ""


def _public_gateway_base(request: Request, store: Any = None) -> str:
    """Public gateway base URL shown in docs and key setup (admin setting → env → derived)."""
    if store is not None:
        try:
            configured = (store.get_setting("public_gateway_url") or "").strip()
        except Exception:
            configured = ""
        if configured:
            try:
                return validate_public_url(configured, "public_gateway_url").rstrip("/")
            except ValueError:
                pass
    override = os.environ.get("OSTIUM_PUBLIC_GATEWAY_URL", "").strip()
    if override:
        try:
            return validate_public_url(override, "OSTIUM_PUBLIC_GATEWAY_URL").rstrip("/")
        except ValueError:
            pass
    host = _safe_request_host(request).split(":")[0]
    if host in ("", "localhost", "127.0.0.1", "::1", "testserver"):
        domain = ""
        if store is not None:
            try:
                domain = (store.get_setting("site_domain") or "").strip().lower()
            except Exception:
                domain = ""
        domain = domain.replace("https://", "").replace("http://", "").strip("/")
        if domain and re.fullmatch(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[0-9]{1,5})?", domain):
            return f"https://{domain}" if domain.startswith("api.") else f"https://api.{domain}"
        return "http://127.0.0.1:3000"
    root = host
    for prefix in ("app.", "www."):
        if root.startswith(prefix):
            root = root[len(prefix) :]
    return f"{request.url.scheme}://api.{root}"

def _model_vendor_info(slug: str, name: str) -> tuple[str, str]:
    """Maps a model slug/name to a display vendor + local logo asset slug."""
    text = f"{slug} {name}".lower()
    rules = [
        (("claude", "anthropic"), ("Anthropic", "claude")),
        (("deepseek",), ("DeepSeek", "deepseek")),
        (("qwen", "alibaba", "tongyi"), ("Qwen", "qwen")),
        (("gemini", "google", "gemma"), ("Google", "gemini")),
        (("gpt", "openai", "chatgpt", "o1", "o3", "o4"), ("OpenAI", "openai")),
        (("llama", "meta"), ("Meta", "meta")),
        (("mistral", "mixtral", "codestral"), ("Mistral", "mistral")),
        (("kimi", "moonshot"), ("Moonshot", "kimi")),
        (("glm", "zhipu", "z-ai", "zai"), ("Z.ai", "glm")),
        (("grok", "xai", "x-ai"), ("xAI", "grok")),
    ]
    for needles, result in rules:
        if any(n in text for n in needles):
            return result
    return ("Model", "default")


def _landing_model_view(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    view = []
    for m in models:
        sell = m["current_sell"]
        detected_vendor, logo_slug = _model_vendor_info(m["slug"], m["display_name"])
        vendor = str(m.get("vendor_name") or "").strip() or detected_vendor
        logo_url = str(m.get("logo_url") or "").strip()
        view.append(
            {
                "id": m["slug"],
                "slug": m["slug"],
                "display_name": m["display_name"],
                "description": m["description"],
                "vendor": vendor,
                "logo_slug": logo_slug,
                "logo_url": logo_url,
                "context_length": m["context_length"],
                "max_output_tokens": m["max_output_tokens"],
                "pricing_per_million": {
                    "prompt": format_rate_per_million(sell["input_nano"]),
                    "completion": format_rate_per_million(sell["output_nano"]),
                    "input_cache_read": format_rate_per_million(sell["cached_input_nano"]),
                    "input_cache_write": format_rate_per_million(sell["cache_write_nano"]),
                },
                "supported_features": [],
                "supported_parameters": [],
            }
        )
    return view


def _validate_image_url(raw: Any, label: str = "logo_url") -> str:
    try:
        return validate_data_or_image_url(str(raw or ""), label)
    except ValueError as exc:
        raise WebError(400, str(exc)) from exc

def _parse_model_branding(body: dict[str, Any]) -> tuple[str | None, str | None]:
    logo_url = _validate_image_url(body.get("logo_url"), "logo_url") if "logo_url" in body else None
    vendor = None
    if "vendor_name" in body:
        vendor = str(body.get("vendor_name") or "").strip()
        if len(vendor) > 64:
            raise WebError(400, "vendor_name is too long (max 64 chars)")
    return logo_url, vendor


def _decorate_admin_models(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Adds derived vendor/logo fields for admin previews and edit modals."""
    for m in models:
        detected, logo_slug = _model_vendor_info(m["slug"], m["display_name"])
        m["logo_slug"] = logo_slug
        m["effective_vendor"] = (m.get("vendor_name") or "").strip() or detected
        custom_logo = (m.get("logo_url") or "").strip()
        m["effective_logo_url"] = custom_logo or f"/static/logos/{logo_slug}.svg"
        m["has_custom_logo"] = bool(custom_logo)
    return models


def _parse_allowed_user_ids(raw: Any) -> list[int]:
    """Parses allowed_user_ids (list or comma-separated string) into validated integer user IDs."""
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",") if p.strip()]
    elif isinstance(raw, list):
        parts = raw
    else:
        raise WebError(400, "allowed_user_ids must be a list or comma-separated string")
    out: list[int] = []
    for item in parts:
        if isinstance(item, bool):
            raise WebError(400, "allowed_user_ids must contain integer user IDs")
        try:
            uid = int(item)
        except (TypeError, ValueError) as exc:
            raise WebError(400, "allowed_user_ids must contain integer user IDs") from exc
        if uid <= 0:
            raise WebError(400, "allowed_user_ids must contain positive integer user IDs")
        if uid not in out:
            out.append(uid)
    return out


def _parse_model_access_payload(body: dict[str, Any]) -> tuple[str, list[int]]:
    visibility = str(body.get("visibility") or "public").strip().lower()
    if visibility not in ("public", "restricted"):
        raise WebError(400, "visibility must be 'public' or 'restricted'")
    return visibility, _parse_allowed_user_ids(body.get("allowed_user_ids"))


def _public_web_base(request: Request, configured: str = "") -> str:
    base = (configured or "").strip().rstrip("/")
    if base:
        try:
            return validate_public_url(base, "public_web_url").rstrip("/")
        except ValueError:
            pass
    host = _safe_request_host(request) or "127.0.0.1"
    return f"{request.url.scheme}://{host}".rstrip("/")

def create_app(config: Config | None = None) -> FastAPI:
    """Builds the FastAPI app: migrates DB, seeds admin, mounts templates/static, middleware, routes."""
    cfg = config or load_config()
    logging.basicConfig(
        level=logging.DEBUG
        if "debug" in os.environ.get("RUST_LOG", "").lower()
        else logging.INFO
    )
    enc_key = EncryptionKey.from_env_or_dev_default()
    db = Database(cfg.db_path, cfg.migrations_dir)
    db.initialize()
    store = Store(db, enc_key)
    if cfg.admin_email and cfg.admin_password:
        seeded = store.seed_admin_if_needed(cfg.admin_email, cfg.admin_password)
        log.info("ensured initial admin user email=%s id=%s", seeded["email"], seeded["id"])

    app = FastAPI(
        title="Ostium Web",
        version=APP_VERSION,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(BodyLimitMiddleware, max_bytes=MAX_WEB_BODY_BYTES)
    app.state.config = cfg
    app.state.store = store
    app.state.rate_limiter = AuthRateLimiter(cfg.auth_rate_limit_per_min)

    pkg_dir = Path(__file__).resolve().parent
    static_dir = pkg_dir / "static"
    templates_dir = pkg_dir / "templates"
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    templates = Jinja2Templates(directory=str(templates_dir))

    def _usd_filter(nano: Any) -> str:
        try:
            return format_nano_usd(int(nano))
        except (TypeError, ValueError):
            return "0"

    def _rate_filter(nano: Any) -> str:
        try:
            return format_rate_per_million(int(nano))
        except (TypeError, ValueError):
            return "0"

    def _ts_filter(ts: Any) -> str:
        try:
            return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        except (TypeError, ValueError, OSError):
            return "—"

    def _bps_pct_filter(bps: Any) -> str:
        try:
            return format_bps_as_percent(int(bps))
        except (TypeError, ValueError):
            return "0"

    def _short_tokens_filter(value: Any) -> str:
        """Formats token counts compactly: 1048576 -> 1.05M, 128000 -> 128K."""
        try:
            n = int(value)
        except (TypeError, ValueError):
            return "—"
        if n >= 1_000_000:
            s = f"{n / 1_000_000:.2f}".rstrip("0").rstrip(".")
            return f"{s}M"
        if n >= 1_000:
            s = f"{n / 1_000:.1f}".rstrip("0").rstrip(".")
            return f"{s}K"
        return str(n)

    def _usd_min2_filter(value: Any) -> str:
        """USD with at least 2 decimal places (e.g. 0 -> 0.00, 1.5 -> 1.50, 0.001946 -> 0.001946)."""
        try:
            n = int(value)
        except (TypeError, ValueError):
            return "0.00"
        plain = format_nano_usd(n)
        if "." in plain:
            whole, frac = plain.split(".", 1)
            if len(frac) < 2:
                frac = frac.ljust(2, "0")
            return whole + "." + frac
        return plain + ".00"

    templates.env.filters["usd"] = _usd_filter
    templates.env.filters["usd_min2"] = _usd_min2_filter
    templates.env.filters["short_tokens"] = _short_tokens_filter
    templates.env.filters["rate"] = _rate_filter
    templates.env.filters["ts"] = _ts_filter
    templates.env.filters["bps_pct"] = _bps_pct_filter

    # ── Exception handlers ────────────────────────────────────────────────

    @app.exception_handler(WebError)
    async def _web_error(_: Request, exc: WebError) -> JSONResponse:
        return _json_error(exc.status_code, exc.message)

    @app.exception_handler(StoreError)
    async def _store_error(_: Request, exc: StoreError) -> JSONResponse:
        if exc.kind == "validation":
            return _json_error(400, exc.message)
        if exc.kind == "not_found":
            return _json_error(404, exc.message)
        if exc.kind == "conflict":
            return _json_error(409, exc.message)
        if exc.kind == "unauthorized":
            return _json_error(401, exc.message)
        if exc.kind == "forbidden":
            return _json_error(403, exc.message)
        log.exception("store error in web app: %s", exc)
        return _json_error(500, "internal server error")

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, __: RequestValidationError) -> JSONResponse:
        return _json_error(400, "invalid JSON body")

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        msg = exc.detail if isinstance(exc.detail, str) else "request failed"
        return _json_error(exc.status_code, msg)

    # ── Security middleware ───────────────────────────────────────────────

    @app.middleware("http")
    async def security_middleware(request: Request, call_next):
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            cl = request.headers.get("content-length")
            if cl:
                try:
                    if int(cl) > MAX_WEB_BODY_BYTES:
                        return _json_error(413, "request body too large")
                except ValueError:
                    pass
        response = await call_next(request)
        headers = response.headers
        headers.setdefault("X-Content-Type-Options", "nosniff")
        headers.setdefault("X-Frame-Options", "DENY")
        headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=(), payment=(), usb=()")
        headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: https:; connect-src 'self'; object-src 'none'; frame-src 'none'; "
            "worker-src 'none'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
        )
        if cfg.secure_cookies or request.url.scheme == "https":
            headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if not request.url.path.startswith("/static/"):
            headers.setdefault("Cache-Control", "no-store")
        return response

    # ── Auth helpers on app ───────────────────────────────────────────────

    def current_user_from_request(request: Request) -> dict[str, Any] | None:
        token = extract_cookie(request, SESSION_COOKIE_NAME)
        if not token:
            return None
        try:
            auth = store.authenticate_session(token)
        except StoreError:
            return None
        return auth["user"] if auth else None

    def auth_rate_guard(request: Request, action: str) -> None:
        ip = client_ip(request)
        if not app.state.rate_limiter.allow(f"{action}:{ip}"):
            raise WebError(429, "too many authentication attempts; try again later")

    # ── Pages & health ────────────────────────────────────────────────────
    # Public landing/catalog, user dashboard, connect docs, admin control room, health checks.

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "service": "ostium-web", "version": APP_VERSION}

    @app.get("/favicon.ico")
    def favicon() -> Response:
        raw = store.get_all_settings()
        configured_logo = (raw.get("site_logo_url") or "").strip() or "/static/brand/quantflow-logo.svg"
        if configured_logo:
            try:
                logo = validate_data_or_image_url(configured_logo, "site_logo_url")
                if logo:
                    return RedirectResponse(url=logo, status_code=307)
            except ValueError:
                pass
        accent = (raw.get("accent_color") or "#f5a623").strip().lower()
        if not re.fullmatch(r"#[0-9a-f]{3}([0-9a-f]{3})?", accent):
            accent = "#f5a623"
        if len(accent) == 4:
            accent = "#" + "".join(ch * 2 for ch in accent[1:])
        logo_text = (raw.get("site_logo_text") or (raw.get("site_name") or "Q")[:1] or "Q")[:4].upper()
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
            f'<rect width="64" height="64" rx="12" fill="{accent}"/>'
            '<rect x="4" y="4" width="56" height="56" rx="9" fill="none" stroke="#0d0c09" stroke-width="4"/>'
            '<text x="32" y="45" font-family="ui-monospace,SFMono-Regular,Menlo,monospace" '
            'font-weight="900" font-size="38" text-anchor="middle" fill="#1a1305">'
            f'{xml_escape(logo_text)}</text></svg>'
        )
        return Response(
            content=svg,
            media_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    def _site_context() -> dict[str, Any]:
        raw = store.get_all_settings()
        return {
            "site_domain": raw.get("site_domain", ""),
            "public_web_url": raw.get("public_web_url", ""),
            "public_gateway_url": raw.get("public_gateway_url", ""),
            "site_name": raw.get("site_name") or "Quantflow",
            "site_title": (raw.get("site_browser_title") or raw.get("site_name") or "Quantflow").strip(),
            "landing_headline": (raw.get("landing_headline") or "One API.").strip(),
            "landing_headline_highlight": (
                raw.get("landing_headline_highlight") or "Every model."
            ).strip(),
            "landing_lead": (
                raw.get("landing_lead")
                or "Call published LLM models with one key. Live pricing, streaming, exact usage billing and automatic prompt-cache routing."
            ).strip(),
            "site_logo_url": raw.get("site_logo_url") or "",
            "site_logo_text": raw.get("site_logo_text") or "O",
            "site_logo_box_enabled": (raw.get("site_logo_box_enabled") or "true")
            .strip()
            .lower()
            in ("true", "1", "yes", "on"),
            "site_logo_box_color": raw.get("site_logo_box_color") or "#ffffff",
            "site_default_theme": raw.get("site_default_theme")
            if raw.get("site_default_theme") in ("system", "dark", "light")
            else "system",
            "accent_color": raw.get("accent_color") or "#f5a623",
            "shadow_billing_enabled": (raw.get("shadow_billing_enabled") or "true")
            .strip()
            .lower()
            in ("true", "1", "yes", "on"),
        }

    @app.get("/", response_class=HTMLResponse)
    def landing(request: Request) -> HTMLResponse:
        current_user = current_user_from_request(request)
        try:
            models = store.list_enabled_public_models_for_landing(
                current_user["id"] if current_user else None
            )
        except StoreError:
            models = []
        model_view = _landing_model_view(models)
        return templates.TemplateResponse(
            request,
            "landing.html",
            {
                "page_title": "Quantflow — LLM API Gateway",
                "current_user": current_user,
                "models": model_view,
                "default_model": model_view[0]["slug"] if model_view else "your-model-slug",
                "gateway_base": _public_gateway_base(request, store),
                "csrf_token": None,
                **_site_context(),
            },
        )

    @app.get("/models", response_class=HTMLResponse)
    def models_page(request: Request) -> HTMLResponse:
        current_user = current_user_from_request(request)
        try:
            models = store.list_enabled_public_models_for_landing(
                current_user["id"] if current_user else None
            )
        except StoreError:
            models = []
        return templates.TemplateResponse(
            request,
            "models.html",
            {
                "page_title": "Models & Pricing — Ostium",
                "current_user": current_user,
                "models": _landing_model_view(models),
                "gateway_base": _public_gateway_base(request, store),
                **_site_context(),
            },
        )

    @app.get("/contact", response_class=HTMLResponse)
    def contact_page(request: Request) -> HTMLResponse:
        current_user = current_user_from_request(request)
        raw = store.get_all_settings()
        contact = {
            "enabled": (raw.get("contact_enabled") or "true").strip().lower()
            in ("true", "1", "yes", "on"),
            "title": raw.get("contact_title") or "Contact Us",
            "description": raw.get("contact_description")
            or "Need help with your account, API keys, billing or integrations? Reach out through one of the channels below.",
            "email": raw.get("contact_email") or "",
            "response_time": raw.get("contact_response_time") or "",
            "support_url": raw.get("contact_support_url") or "",
            "discord_url": raw.get("contact_discord_url") or "",
            "x_url": raw.get("contact_x_url") or "",
            "github_url": raw.get("contact_github_url") or "",
        }
        return templates.TemplateResponse(
            request,
            "contact.html",
            {
                "page_title": f"{contact['title']} — {raw.get('site_name') or 'Quantflow'}",
                "current_user": current_user,
                "contact": contact,
                "gateway_base": _public_gateway_base(request, store),
                **_site_context(),
            },
        )

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request) -> Response:
        if current_user_from_request(request) is not None:
            return RedirectResponse(url="/app", status_code=303)
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "page_title": "Sign In — Ostium",
                "current_user": None,
                "gateway_base": _public_gateway_base(request, store),
                **_site_context(),
            },
        )

    @app.get("/signup", response_class=HTMLResponse)
    def signup_page(request: Request) -> Response:
        if current_user_from_request(request) is not None:
            return RedirectResponse(url="/app", status_code=303)
        return templates.TemplateResponse(
            request,
            "signup.html",
            {
                "page_title": "Create Account — Ostium",
                "current_user": None,
                "gateway_base": _public_gateway_base(request, store),
                **_site_context(),
            },
        )

    @app.get("/docs", response_class=HTMLResponse)
    def docs_page(request: Request) -> HTMLResponse:
        current_user = current_user_from_request(request)
        try:
            models = _landing_model_view(
                store.list_enabled_public_models_for_landing(
                    current_user["id"] if current_user else None
                )
            )
        except StoreError:
            models = []
        default_model = models[0]["slug"] if models else "your-model-slug"
        return templates.TemplateResponse(
            request,
            "docs.html",
            {
                "page_title": "Docs & Client Setup — Ostium",
                "current_user": current_user,
                "models": models,
                "default_model": default_model,
                "gateway_base": _public_gateway_base(request, store),
                **_site_context(),
            },
        )

    @app.get("/developers", response_class=HTMLResponse)
    def developers_redirect(request: Request) -> Response:
        return RedirectResponse(url="/docs", status_code=307)

    @app.get("/connect")
    def connect_redirect() -> Response:
        return RedirectResponse(url="/docs", status_code=307)

    @app.post("/auth/signup")
    def signup(request: Request, payload: Any = Body(...)) -> JSONResponse:
        auth_rate_guard(request, "signup")
        body = _mapping(payload)
        email = _require_str(body, "email")
        password = _require_str(body, "password")
        signup_open = (store.get_setting("signup_enabled") or "true").strip().lower() not in (
            "false",
            "0",
        )
        if not signup_open:
            raise WebError(403, "new signups are currently closed")
        user = store.create_user(email, password, "user", False)
        try:
            verify_tok = store.create_email_token(user["id"], "verify", 86_400)
            log.info(
                "created email verification token (dev log) email=%s user_id=%s; "
                "configure SMTP delivery or inspect email_tokens manually",
                user["email"],
                user["id"],
            )
        except StoreError as exc:
            log.warning("failed to create email verify token: %s", exc.message)
        sess_tok, csrf_tok = store.create_session(
            user["id"], 7 * 24 * 3600, client_ip(request), request.headers.get("user-agent")
        )
        response = JSONResponse(
            status_code=201, content={"user": user, "csrf_token": csrf_tok}
        )
        attach_session_cookies(response, sess_tok, csrf_tok, cfg.secure_cookies or request.url.scheme == "https")
        return response

    @app.post("/auth/login")
    def login(request: Request, payload: Any = Body(...)) -> JSONResponse:
        auth_rate_guard(request, "login")
        body = _mapping(payload)
        email = _require_str(body, "email")
        password = _require_str(body, "password")
        user = store.authenticate_user(email, password)
        sess_tok, csrf_tok = store.create_session(
            user["id"], 7 * 24 * 3600, client_ip(request), request.headers.get("user-agent")
        )
        response = JSONResponse(content={"user": user, "csrf_token": csrf_tok})
        attach_session_cookies(response, sess_tok, csrf_tok, cfg.secure_cookies or request.url.scheme == "https")
        return response

    @app.post("/auth/logout")
    def logout(request: Request) -> JSONResponse:
        token = extract_cookie(request, SESSION_COOKIE_NAME)
        if token:
            try:
                auth = store.authenticate_session(token)
            except StoreError:
                auth = None
            if auth is not None:
                provided = (request.headers.get("x-csrf-token") or "").strip()
                import hmac as _hmac

                if not provided or not _hmac.compare_digest(
                    sha256_hex(provided), auth["csrf_token_hash"]
                ):
                    raise WebError(403, "missing or invalid X-CSRF-Token header")
            try:
                store.delete_session(token)
            except StoreError:
                pass
        response = JSONResponse(content={"ok": True})
        clear_session_cookies(response, cfg.secure_cookies or request.url.scheme == "https")
        return response

    @app.get("/auth/verify")
    def verify_email(request: Request, token: str | None = None) -> Response:
        if not token:
            raise WebError(400, "missing token parameter")
        verified_user_id = store.consume_verify_email_token(token)
        # Trial credit is granted only after mailbox verification (prevents signup-credit farming).
        try:
            trial_nano = int(store.get_setting("trial_credit_nano") or "0")
        except ValueError:
            trial_nano = 0
        if trial_nano > 0:
            store.apply_signup_trial_credit(verified_user_id, trial_nano)
        return RedirectResponse(url="/app", status_code=303)

    # ── User dashboard & self-service API ─────────────────────────────────
    # Session-authenticated user routes; no-staff required. Mutations verify X-CSRF-Token via
    # ``require_user(..., True)`` and return key secrets exactly once.

    @app.get("/app", response_class=HTMLResponse)
    def user_app(request: Request) -> Response:
        token = extract_cookie(request, SESSION_COOKIE_NAME)
        if not token:
            return RedirectResponse(url="/", status_code=303)
        try:
            auth = store.authenticate_session(token)
        except StoreError:
            auth = None
        if auth is None:
            return RedirectResponse(url="/", status_code=303)
        user = auth["user"]
        wallet = store.get_wallet(user["id"])
        keys = store.list_user_api_keys(user["id"])
        usage = store.list_usage_events_for_user(user["id"], 50)
        usage_totals = store.get_user_usage_totals(user["id"])
        try:
            accessible_models = store.list_enabled_public_models_for_landing(user["id"])
        except StoreError:
            accessible_models = []
        default_model = accessible_models[0]["slug"] if accessible_models else "your-model-slug"
        gateway_base = _public_gateway_base(request, store)
        shadow_billing = (store.get_setting("shadow_billing_enabled") or "true").strip().lower() in (
            "true",
            "1",
            "yes",
            "on",
        )
        existing_names = {k["name"] for k in keys}
        key_seq = 1
        while f"Key {key_seq}" in existing_names:
            key_seq += 1
        default_key_name = f"Key {key_seq}"
        return templates.TemplateResponse(
            request,
            "dashboard.html",
            {
                "page_title": "Dashboard — Ostium",
                "current_user": user,
                "user": user,
                "wallet": wallet,
                "keys": keys,
                "usage": usage,
                "usage_totals": usage_totals,
                "gateway_base": gateway_base,
                "default_model": default_model,
                "default_key_name": default_key_name,
                "shadow_billing": shadow_billing,
                **{k: v for k, v in _site_context().items()},
            },
        )

    @app.get("/account", response_class=HTMLResponse)
    def account_page(request: Request) -> Response:
        token = extract_cookie(request, SESSION_COOKIE_NAME)
        if not token:
            return RedirectResponse(url="/", status_code=303)
        try:
            auth = store.authenticate_session(token)
        except StoreError:
            auth = None
        if auth is None:
            return RedirectResponse(url="/", status_code=303)
        user = auth["user"]
        wallet = store.get_wallet(user["id"])
        keys = store.list_user_api_keys(user["id"])
        sessions = store.list_user_sessions(user["id"], token)
        return templates.TemplateResponse(
            request,
            "account.html",
            {
                "page_title": "Account & Security — Ostium",
                "current_user": user,
                "user": user,
                "wallet": wallet,
                "keys": keys,
                "sessions": sessions,
                **_site_context(),
            },
        )

    @app.get("/billing", response_class=HTMLResponse)
    def billing_page(request: Request) -> Response:
        token = extract_cookie(request, SESSION_COOKIE_NAME)
        if not token:
            return RedirectResponse(url="/", status_code=303)
        try:
            auth = store.authenticate_session(token)
        except StoreError:
            auth = None
        if auth is None:
            return RedirectResponse(url="/", status_code=303)
        user = auth["user"]
        wallet = store.get_wallet(user["id"])
        cfg = store.get_crypto_settings(include_secrets=False)
        invoices = store.list_crypto_invoices_for_user(user["id"], 100)
        transactions = store.list_user_transactions(user["id"], 100)
        return templates.TemplateResponse(
            request,
            "billing.html",
            {
                "page_title": "Billing & Crypto Top-ups — Ostium",
                "current_user": user,
                "user": user,
                "wallet": wallet,
                "crypto_settings": cfg,
                "invoices": invoices,
                "transactions": transactions,
                **_site_context(),
            },
        )

    @app.post("/api/account/password")
    def api_change_password(request: Request, payload: Any = Body(...)) -> dict[str, Any]:
        auth = require_user(request, store, True)
        body = _mapping(payload)
        current = _require_str(body, "current_password")
        new_password = _require_str(body, "new_password")
        token = extract_cookie(request, SESSION_COOKIE_NAME)
        store.change_password(auth["user"]["id"], current, new_password, keep_session_token=token)
        return {"ok": True}

    @app.post("/api/account/sessions/revoke-others")
    def api_revoke_other_sessions(request: Request) -> dict[str, Any]:
        auth = require_user(request, store, True)
        token = extract_cookie(request, SESSION_COOKIE_NAME)
        if not token:
            raise WebError(401, "authentication required")
        revoked = store.revoke_other_sessions(auth["user"]["id"], token)
        return {"ok": True, "revoked": revoked}

    @app.get("/api/billing/config")
    def api_billing_config(request: Request) -> dict[str, Any]:
        require_user(request, store, False)
        return store.get_crypto_settings(include_secrets=False)

    @app.get("/api/billing/invoices")
    def api_billing_invoices(request: Request) -> dict[str, Any]:
        auth = require_user(request, store, False)
        return {
            "data": store.list_crypto_invoices_for_user(auth["user"]["id"], 100),
            "transactions": store.list_user_transactions(auth["user"]["id"], 100),
        }

    @app.post("/api/billing/invoices")
    def api_create_crypto_invoice(request: Request, payload: Any = Body(...)) -> JSONResponse:
        auth = require_user(request, store, True)
        body = _mapping(payload)
        amount_raw = body.get("amount_usd")
        if not isinstance(amount_raw, str) or not amount_raw.strip():
            raise WebError(400, "amount_usd is required")
        try:
            amount_nano = parse_usd_to_nano(amount_raw.strip())
        except MoneyError as exc:
            raise WebError(400, str(exc)) from exc
        currency = body.get("currency") if isinstance(body.get("currency"), str) else ""
        if not currency.strip():
            raise WebError(400, "currency is required")
        cfg = store.get_crypto_settings(include_secrets=False)
        base = _public_web_base(
            request,
            str(cfg.get("public_base_url") or store.get_setting("public_web_url") or ""),
        )
        try:
            invoice = crypto_payments.create_crypto_invoice(
                store, auth["user"]["id"], amount_nano, currency, base
            )
        except PaymentError as exc:
            raise WebError(400, str(exc)) from exc
        return JSONResponse(status_code=201, content={"invoice": invoice})

    @app.post("/api/billing/invoices/{invoice_ref}/tx")
    def api_submit_crypto_tx(
        invoice_ref: str, request: Request, payload: Any = Body(...)
    ) -> dict[str, Any]:
        auth = require_user(request, store, True)
        body = _mapping(payload)
        invoice = store.submit_crypto_tx_hash(
            auth["user"]["id"], invoice_ref, _require_str(body, "tx_hash")
        )
        return {"invoice": invoice, "ok": True}

    @app.get("/api/me")
    def api_me(request: Request) -> dict[str, Any]:
        auth = require_user(request, store, False)
        wallet = store.get_wallet(auth["user"]["id"])
        return {"user": auth["user"], "wallet": wallet}

    @app.get("/api/keys")
    def api_list_keys(request: Request) -> dict[str, Any]:
        auth = require_user(request, store, False)
        return {"data": store.list_user_api_keys(auth["user"]["id"])}

    @app.post("/api/keys")
    def api_create_key(request: Request, payload: Any = Body(default=None)) -> JSONResponse:
        auth = require_user(request, store, True)
        body = _mapping(payload, allow_empty=True)
        name = body.get("name") if isinstance(body.get("name"), str) else ""
        rpm_limit = _opt_int(body, "rpm_limit")
        tpm_limit = _opt_int(body, "tpm_limit")
        max_concurrent = _opt_int(body, "max_concurrent")
        spend_raw = body.get("spend_limit_usd")
        spend_limit_nano = None
        if isinstance(spend_raw, str) and spend_raw.strip():
            try:
                spend_limit_nano = parse_usd_to_nano(spend_raw)
            except MoneyError as exc:
                raise WebError(400, str(exc)) from exc
        allowed = body.get("allowed_models")
        if allowed is not None and not isinstance(allowed, list):
            raise WebError(400, "allowed_models must be a list of model slugs")
        if allowed is not None:
            allowed = [str(x).strip() for x in allowed if str(x).strip()]
        meta, secret = store.create_api_key(
            auth["user"]["id"], name, rpm_limit, spend_limit_nano, allowed,
            tpm_limit=tpm_limit, max_concurrent=max_concurrent,
        )
        return JSONResponse(status_code=201, content={"key": meta, "secret": secret})

    @app.delete("/api/keys/{key_id}")
    def api_revoke_key(key_id: int, request: Request) -> dict[str, Any]:
        """Soft-revokes a key (keeps the row/audit history for usage inspection)."""
        auth = require_user(request, store, True)
        store.revoke_api_key(auth["user"]["id"], key_id)
        return {"ok": True}

    @app.post("/api/keys/{key_id}/pause")
    def api_pause_key(key_id: int, request: Request) -> dict[str, Any]:
        """Temporarily pauses a key (resumable); paused keys are rejected by the gateway."""
        auth = require_user(request, store, True)
        store.pause_api_key(auth["user"]["id"], key_id)
        return {"ok": True}

    @app.post("/api/keys/{key_id}/resume")
    def api_resume_key(key_id: int, request: Request) -> dict[str, Any]:
        """Resumes a paused key so it works again immediately."""
        auth = require_user(request, store, True)
        store.resume_api_key(auth["user"]["id"], key_id)
        return {"ok": True}

    @app.post("/api/keys/{key_id}/delete")
    def api_delete_key(key_id: int, request: Request) -> dict[str, Any]:
        """Permanently deletes one of the current user's API keys."""
        auth = require_user(request, store, True)
        store.delete_user_api_key(auth["user"]["id"], key_id)
        return {"ok": True}

    @app.post("/api/keys/{key_id}/rename")
    def api_rename_key(key_id: int, request: Request, payload: Any = Body(...)) -> dict[str, Any]:
        """Renames one of the owner's API keys without changing the secret."""
        auth = require_user(request, store, True)
        body = _mapping(payload)
        name = _require_str(body, "name")
        store.rename_api_key(auth["user"]["id"], key_id, name)
        return {"ok": True, "name": name.strip()}

    @app.post("/api/keys/{key_id}/attach-secret")
    def api_attach_key_secret(
        key_id: int, request: Request, payload: Any = Body(...)
    ) -> dict[str, Any]:
        """Links an existing raw secret to a legacy hash-only key after SHA-256 verification."""
        auth = require_user(request, store, True)
        body = _mapping(payload)
        store.attach_api_key_secret(auth["user"]["id"], key_id, _require_str(body, "secret"))
        return {"ok": True}

    @app.post("/api/keys/{key_id}/replace")
    def api_replace_key(key_id: int, request: Request) -> dict[str, Any]:
        """Creates a new copyable key with the same settings and pauses the old legacy key."""
        auth = require_user(request, store, True)
        meta, secret = store.replace_api_key_with_copyable(auth["user"]["id"], key_id)
        return {"key": meta, "secret": secret}

    @app.post("/api/keys/{key_id}/reveal")
    def api_reveal_key(key_id: int, request: Request) -> dict[str, Any]:
        """Returns the decrypted secret for the owner's own key (CSRF-protected, no-store)."""
        auth = require_user(request, store, True)
        secret = store.reveal_api_key(auth["user"]["id"], key_id)
        return {"secret": secret}

    @app.get("/api/usage")
    def api_usage(request: Request) -> dict[str, Any]:
        auth = require_user(request, store, False)
        return {"data": store.list_usage_events_for_user(auth["user"]["id"], 100)}

    @app.get("/api/usage/stats")
    def api_usage_stats(request: Request, range: str = "week") -> dict[str, Any]:
        auth = require_user(request, store, False)
        return store.get_user_usage_stats(auth["user"]["id"], range)

    # ── Admin control room page & APIs ────────────────────────────────────
    # Staff endpoints: reads use require_staff(..., False); mutations use require_staff(..., True).
    # Admin-only: role changes, global settings mutations, config import, provider-secret export.
    # Store methods enforce last-admin guard, admin-target protection, ledger invariants and audit.

    @app.get("/admin", response_class=HTMLResponse)
    def admin_page(request: Request) -> Response:
        token = extract_cookie(request, SESSION_COOKIE_NAME)
        if not token:
            return RedirectResponse(url="/", status_code=303)
        try:
            auth = store.authenticate_session(token)
        except StoreError:
            auth = None
        if auth is None or auth["user"]["role"] not in ("maintainer", "admin"):
            return RedirectResponse(url="/", status_code=303)
        staff = auth["user"]
        overview = store.get_admin_overview_stats()
        providers = store.list_providers()
        models = _decorate_admin_models(store.list_public_models_admin())
        provider_models = store.list_provider_models()
        users_base = store.list_users()
        raw_settings = store.get_all_settings()
        audit_logs = store.list_audit_logs(100)
        api_keys = store.list_all_api_keys()
        targets_by_model: dict[int, list[dict[str, Any]]] = {}
        for m in models:
            tlist = store.list_model_targets(m["id"])
            active_weight = sum(t["weight"] for t in tlist if t["enabled"] and t["weight"] > 0)
            for t in tlist:
                t["share_pct"] = (
                    round(t["weight"] * 100.0 / active_weight, 1)
                    if t["enabled"] and t["weight"] > 0 and active_weight > 0
                    else 0.0
                )
            targets_by_model[m["id"]] = tlist
        affinity_summary = store.get_affinity_summary()
        notes_by_user = {u["id"]: store.list_user_notes(u["id"]) for u in users_base}
        crypto_settings = store.get_crypto_settings(include_secrets=False)
        crypto_invoices = store.list_crypto_invoices_admin(200)
        users = []
        for u in users_base:
            try:
                w = store.get_wallet(u["id"])
            except StoreError:
                w = {
                    "available_nano": 0,
                    "reserved_nano": 0,
                    "lifetime_topped_up_nano": 0,
                    "lifetime_spent_nano": 0,
                }
            users.append({**u, **w})
        settings_view = _settings_display(raw_settings)
        breakdowns = store.get_profit_breakdowns()
        admin_data = {
            "staff": staff,
            "is_admin": staff["role"] == "admin",
            "overview": overview,
            "profit_by_model": breakdowns["by_model"],
            "profit_by_provider": breakdowns["by_provider"],
            "affinity_summary": affinity_summary,
            "providers": providers,
            "models": models,
            "provider_models": provider_models,
            "targets_by_model": targets_by_model,
            "users": users,
            "notes_by_user": notes_by_user,
            "api_keys": api_keys,
            "settings": settings_view,
            "audit_logs": audit_logs,
            "crypto_settings": crypto_settings,
            "crypto_invoices": crypto_invoices,
        }
        return templates.TemplateResponse(
            request,
            "admin.html",
            {
                "page_title": "Admin Console — Ostium",
                "current_user": staff,
                "staff": staff,
                "overview": overview,
                "profit_by_model": breakdowns["by_model"],
                "profit_by_provider": breakdowns["by_provider"],
                "affinity_summary": affinity_summary,
                "providers": providers,
                "models": models,
                "provider_models": provider_models,
                "targets_by_model": targets_by_model,
                "users": users,
                "notes_by_user": notes_by_user,
                "api_keys": api_keys,
                "settings": settings_view,
                "audit_logs": audit_logs,
                "crypto_settings": crypto_settings,
                "crypto_invoices": crypto_invoices,
                "is_admin": staff["role"] == "admin",
                "admin_data": admin_data,
                **_site_context(),
            },
        )

    @app.get("/admin/api/overview")
    def admin_overview(request: Request) -> dict[str, Any]:
        require_staff(request, store, False)
        breakdowns = store.get_profit_breakdowns()
        return {
            "stats": store.get_admin_overview_stats(),
            "recent_usage": store.list_recent_usage_events_admin(50),
            "profit_by_model": breakdowns["by_model"],
            "profit_by_provider": breakdowns["by_provider"],
        }

    @app.get("/admin/api/providers")
    def admin_list_providers(request: Request) -> dict[str, Any]:
        require_staff(request, store, False)
        return {"data": store.list_providers()}

    @app.post("/admin/api/providers")
    def admin_create_provider(
        request: Request, payload: Any = Body(...)
    ) -> JSONResponse:
        staff = require_staff(request, store, True)
        body = _mapping(payload)
        provider = store.create_provider(
            staff["user"]["id"],
            _require_str(body, "name"),
            _require_str(body, "slug"),
            _require_str(body, "base_url"),
            _require_str(body, "api_key"),
            _opt_int(body, "timeout_ms", 180_000) or 180_000,
            _opt_bool(body, "stream_usage", True),
            _opt_bool(body, "enabled", True),
        )
        return JSONResponse(status_code=201, content=provider)

    @app.put("/admin/api/providers/{provider_id}")
    @app.post("/admin/api/providers/{provider_id}/update")
    def admin_update_provider(
        provider_id: int, request: Request, payload: Any = Body(...)
    ) -> dict[str, Any]:
        staff = require_staff(request, store, True)
        body = _mapping(payload)
        updates: dict[str, Any] = {}
        for key in ("name", "slug", "base_url", "api_key", "timeout_ms", "stream_usage", "enabled"):
            if key in body and body[key] is not None:
                updates[key] = body[key]
        if "timeout_ms" in updates:
            updates["timeout_ms"] = _opt_int(updates, "timeout_ms", 180_000) or 180_000
        if "stream_usage" in updates:
            updates["stream_usage"] = _opt_bool(updates, "stream_usage", True)
        if "enabled" in updates:
            updates["enabled"] = _opt_bool(updates, "enabled", True)
        if "extra_headers" in body:
            updates["extra_headers"] = body["extra_headers"] if isinstance(body["extra_headers"], dict) else None
        provider = store.update_provider(staff["user"]["id"], provider_id, updates)
        return provider

    @app.delete("/admin/api/providers/{provider_id}")
    def admin_delete_provider(provider_id: int, request: Request) -> dict[str, Any]:
        staff = require_staff(request, store, True)
        store.delete_provider(staff["user"]["id"], provider_id)
        return {"ok": True}

    @app.post("/admin/api/providers/{provider_id}/test")
    def admin_test_provider(provider_id: int, request: Request) -> dict[str, Any]:
        require_staff(request, store, True)
        try:
            return test_provider_connectivity(store, provider_id)
        except SyncError as exc:
            raise WebError(502, str(exc)) from exc

    @app.post("/admin/api/providers/{provider_id}/sync")
    def admin_sync_provider(
        provider_id: int, request: Request, payload: Any = Body(default=None)
    ) -> dict[str, Any]:
        staff = require_staff(request, store, True)
        body = _mapping(payload, allow_empty=True)
        force = _opt_bool(body, "force_overwrite_manual", False)
        try:
            return sync_provider_prices_via_http(
                store, provider_id, force, staff["user"]["id"]
            )
        except SyncError as exc:
            raise WebError(502, str(exc)) from exc

    @app.post("/admin/api/pricing/sync-all")
    def admin_sync_all(request: Request) -> dict[str, Any]:
        staff = require_staff(request, store, True)
        results = sync_all_enabled_providers(store, staff["user"]["id"])
        reports = []
        errors = []
        for report, err in results:
            if report is not None:
                reports.append(report)
            elif err:
                errors.append(err)
        return {"providers_synced": len(reports), "reports": reports, "errors": errors}

    @app.get("/admin/api/provider-models")
    def admin_list_provider_models(request: Request) -> dict[str, Any]:
        require_staff(request, store, False)
        return {"data": store.list_provider_models()}

    @app.post("/admin/api/provider-models")
    def admin_upsert_provider_model(
        request: Request, payload: Any = Body(...)
    ) -> JSONResponse:
        staff = require_staff(request, store, True)
        body = _mapping(payload)
        provider_id = _opt_int(body, "provider_id")
        if provider_id is None:
            raise WebError(400, "provider_id is required")
        upstream_id = _require_str(body, "upstream_model_id")
        cost = _parse_rates_per_million(
            body.get("cost_input_per_million", "0"),
            body.get("cost_output_per_million", "0"),
            body.get("cost_cached_input_per_million", "0"),
            body.get("cost_cache_write_per_million", "0"),
        )
        pm_id = store.upsert_provider_model_manual(
            staff["user"]["id"],
            provider_id,
            upstream_id,
            cost,
            _opt_int(body, "context_length"),
            _opt_int(body, "max_output_tokens"),
            _opt_bool(body, "enabled", True),
        )
        return JSONResponse(status_code=201, content={"id": pm_id})

    @app.put("/admin/api/provider-models/{provider_model_id}")
    @app.post("/admin/api/provider-models/{provider_model_id}/update")
    def admin_update_provider_model(
        provider_model_id: int, request: Request, payload: Any = Body(...)
    ) -> dict[str, Any]:
        staff = require_staff(request, store, True)
        body = _mapping(payload)
        existing = next(
            (x for x in store.list_provider_models() if x["id"] == provider_model_id), None
        )
        if existing is None:
            raise WebError(404, f"provider model {provider_model_id} not found")
        cost_in = body.get("cost_input_per_million")
        cost_out = body.get("cost_output_per_million")
        cost_cached = body.get("cost_cached_input_per_million")
        cost_write = body.get("cost_cache_write_per_million")
        cost = _parse_rates_per_million(
            cost_in if cost_in is not None else format_rate_per_million(existing["cost"]["input_nano"]),
            cost_out if cost_out is not None else format_rate_per_million(existing["cost"]["output_nano"]),
            cost_cached if cost_cached is not None else format_rate_per_million(existing["cost"]["cached_input_nano"]),
            cost_write if cost_write is not None else format_rate_per_million(existing["cost"]["cache_write_nano"]),
        )
        store.update_provider_model_manual(
            staff["user"]["id"],
            provider_model_id,
            cost,
            _opt_int(body, "context_length") if "context_length" in body else existing["context_length"],
            _opt_int(body, "max_output_tokens") if "max_output_tokens" in body else existing["max_output_tokens"],
            _opt_bool(body, "enabled", existing["enabled"]),
        )
        return {"ok": True}

    @app.delete("/admin/api/provider-models/{provider_model_id}")
    def admin_delete_provider_model(provider_model_id: int, request: Request) -> dict[str, Any]:
        staff = require_staff(request, store, True)
        store.delete_provider_model(staff["user"]["id"], provider_model_id)
        return {"ok": True}

    @app.get("/admin/api/models")
    def admin_list_models(request: Request) -> dict[str, Any]:
        require_staff(request, store, False)
        return {"data": _decorate_admin_models(store.list_public_models_admin())}

    @app.post("/admin/api/models")
    def admin_create_model(request: Request, payload: Any = Body(...)) -> JSONResponse:
        staff = require_staff(request, store, True)
        body = _mapping(payload)
        initial_sell = None
        if (
            body.get("input_per_million") is not None
            or body.get("output_per_million") is not None
        ):
            initial_sell = _parse_rates_per_million(
                body.get("input_per_million") or "0",
                body.get("output_per_million") or "0",
                body.get("cached_input_per_million") or "0",
                body.get("cache_write_per_million") or "0",
            )
        markup_bps = _resolve_markup_bps(body)
        fixed = _resolve_fixed_overrides(body)
        basis_raw = body.get("auto_price_basis") or "max"
        if basis_raw not in ("max", "weighted"):
            raise WebError(400, "auto_price_basis must be 'max' or 'weighted'")
        visibility, allowed_user_ids = _parse_model_access_payload(body)
        logo_url, vendor_name = _parse_model_branding(body)
        model_id = store.create_public_model(
            staff["user"]["id"],
            _require_str(body, "slug"),
            _require_str(body, "display_name"),
            body.get("description") if isinstance(body.get("description"), str) else None,
            _opt_int(body, "context_length"),
            _opt_int(body, "max_output_tokens"),
            None,
            initial_sell,
            _opt_bool(body, "auto_markup_enabled", False),
            markup_bps,
            fixed,
            basis_raw,
            _opt_bool(body, "enabled", True),
            _opt_int(body, "sort_order", 0) or 0,
            _opt_bool(body, "percentage_markup_enabled", True),
            _opt_bool(body, "fixed_markup_enabled", True),
            visibility=visibility,
            allowed_user_ids=allowed_user_ids,
            logo_url=logo_url,
            vendor_name=vendor_name,
        )
        return JSONResponse(status_code=201, content={"id": model_id})

    @app.post("/admin/api/models/{model_id}/auto-markup")
    def admin_configure_auto_markup(
        model_id: int, request: Request, payload: Any = Body(...)
    ) -> dict[str, Any]:
        staff = require_staff(request, store, True)
        body = _mapping(payload)
        if "auto_markup_enabled" not in body:
            raise WebError(400, "auto_markup_enabled is required")
        markup_bps = _resolve_markup_bps(body)
        fixed = _resolve_fixed_overrides(body)
        basis_raw = body.get("auto_price_basis") or "max"
        if basis_raw not in ("max", "weighted"):
            raise WebError(400, "auto_price_basis must be 'max' or 'weighted'")
        pct_toggle = (
            _opt_bool(body, "percentage_markup_enabled", True)
            if "percentage_markup_enabled" in body
            else None
        )
        fixed_toggle = (
            _opt_bool(body, "fixed_markup_enabled", True)
            if "fixed_markup_enabled" in body
            else None
        )
        report = store.configure_model_auto_markup(
            staff["user"]["id"],
            model_id,
            _opt_bool(body, "auto_markup_enabled", False),
            markup_bps,
            fixed,
            basis_raw,
            pct_toggle,
            fixed_toggle,
        )
        return {"ok": True, "reprice": report}

    @app.post("/admin/api/models/{model_id}/price")
    def admin_set_manual_price(
        model_id: int, request: Request, payload: Any = Body(...)
    ) -> dict[str, Any]:
        staff = require_staff(request, store, True)
        body = _mapping(payload)
        sell = _parse_rates_per_million(
            _require_str(body, "input_per_million"),
            _require_str(body, "output_per_million"),
            body.get("cached_input_per_million", "0"),
            body.get("cache_write_per_million", "0"),
        )
        store.set_model_manual_price(
            staff["user"]["id"],
            model_id,
            sell,
            _opt_bool(body, "disable_auto_markup", True),
        )
        return {"ok": True}

    @app.post("/admin/api/models/{model_id}/targets")
    def admin_upsert_target(
        model_id: int, request: Request, payload: Any = Body(...)
    ) -> dict[str, Any]:
        staff = require_staff(request, store, True)
        body = _mapping(payload)
        pm_id = _opt_int(body, "provider_model_id")
        if pm_id is None:
            raise WebError(400, "provider_model_id is required")
        store.upsert_model_target(
            staff["user"]["id"],
            model_id,
            pm_id,
            _opt_int(body, "weight", 100) if body.get("weight") is not None else 100,
            _opt_int(body, "priority", 0) if body.get("priority") is not None else 0,
            _opt_bool(body, "enabled", True),
        )
        return {"ok": True}

    @app.get("/admin/api/models/{model_id}/targets")
    def admin_list_targets(model_id: int, request: Request) -> dict[str, Any]:
        require_staff(request, store, False)
        return {"data": store.list_model_targets(model_id)}

    @app.delete("/admin/api/models/{model_id}/targets/{target_id}")
    def admin_delete_target(model_id: int, target_id: int, request: Request) -> dict[str, Any]:
        staff = require_staff(request, store, True)
        store.delete_model_target(staff["user"]["id"], model_id, target_id)
        return {"ok": True}

    @app.put("/admin/api/models/{model_id}")
    @app.post("/admin/api/models/{model_id}/update")
    def admin_update_model(
        model_id: int, request: Request, payload: Any = Body(...)
    ) -> dict[str, Any]:
        staff = require_staff(request, store, True)
        body = _mapping(payload)
        updates: dict[str, Any] = {}
        if "slug" in body:
            updates["slug"] = body["slug"]
        if "display_name" in body:
            updates["display_name"] = body["display_name"]
        if "description" in body:
            updates["description"] = body["description"]
        if "context_length" in body:
            updates["context_length"] = _opt_int(body, "context_length")
        if "max_output_tokens" in body:
            updates["max_output_tokens"] = _opt_int(body, "max_output_tokens")
        if "capabilities" in body:
            updates["capabilities"] = body["capabilities"]
        if "deprecation_date" in body:
            updates["deprecation_date"] = _opt_int(body, "deprecation_date")
        if "enabled" in body:
            updates["enabled"] = _opt_bool(body, "enabled", True)
        if "sort_order" in body:
            updates["sort_order"] = _opt_int(body, "sort_order", 0) or 0
        if "percentage_markup_enabled" in body:
            updates["percentage_markup_enabled"] = _opt_bool(
                body, "percentage_markup_enabled", True
            )
        if "fixed_markup_enabled" in body:
            updates["fixed_markup_enabled"] = _opt_bool(body, "fixed_markup_enabled", True)
        if "auto_markup_enabled" in body:
            updates["auto_markup_enabled"] = _opt_bool(body, "auto_markup_enabled", False)
        if "markup_percent" in body or "markup_bps" in body:
            updates["markup_bps"] = _resolve_markup_bps(body)
        if any(
            k in body
            for k in (
                "fixed_input_per_million",
                "fixed_output_per_million",
                "fixed_cached_input_per_million",
                "fixed_cache_write_per_million",
                "fixed_markup_input_nano",
                "fixed_markup_output_nano",
                "fixed_markup_cached_input_nano",
                "fixed_markup_cache_write_nano",
            )
        ):
            updates["fixed_markup"] = _resolve_fixed_overrides(body)
        if "auto_price_basis" in body:
            updates["auto_price_basis"] = body["auto_price_basis"]
            if updates["auto_price_basis"] not in ("max", "weighted"):
                raise WebError(400, "auto_price_basis must be 'max' or 'weighted'")
        if "visibility" in body or "allowed_user_ids" in body:
            visibility, allowed_user_ids = _parse_model_access_payload(body)
            updates["visibility"] = visibility
            updates["allowed_user_ids"] = allowed_user_ids
        if "logo_url" in body or "vendor_name" in body:
            logo_url, vendor_name = _parse_model_branding(body)
            if logo_url is not None:
                updates["logo_url"] = logo_url
            if vendor_name is not None:
                updates["vendor_name"] = vendor_name
        return store.update_public_model(staff["user"]["id"], model_id, updates)

    @app.post("/admin/api/models/{model_id}/access")
    def admin_set_model_access(
        model_id: int, request: Request, payload: Any = Body(...)
    ) -> dict[str, Any]:
        staff = require_staff(request, store, True)
        body = _mapping(payload)
        visibility, allowed_user_ids = _parse_model_access_payload(body)
        return store.set_model_access(
            staff["user"]["id"], model_id, visibility, allowed_user_ids, client_ip(request)
        )

    @app.delete("/admin/api/models/{model_id}")
    def admin_disable_model(model_id: int, request: Request) -> dict[str, Any]:
        staff = require_staff(request, store, True)
        store.set_public_model_enabled(staff["user"]["id"], model_id, False)
        return {"ok": True}

    @app.post("/admin/api/models/{model_id}/delete")
    def admin_delete_model(model_id: int, request: Request) -> dict[str, Any]:
        """Permanently delete a public model + its prices/targets/access/branding (usage history kept)."""
        staff = require_staff(request, store, True)
        return store.delete_public_model(staff["user"]["id"], model_id, client_ip(request))

    @app.post("/admin/api/models/{model_id}/enable")
    def admin_enable_model(model_id: int, request: Request) -> dict[str, Any]:
        staff = require_staff(request, store, True)
        store.set_public_model_enabled(staff["user"]["id"], model_id, True)
        return {"ok": True}

    @app.post("/admin/api/models/{model_id}/clear-affinity")
    def admin_clear_affinity(model_id: int, request: Request) -> dict[str, Any]:
        staff = require_staff(request, store, True)
        deleted = store.clear_model_affinities(staff["user"]["id"], model_id)
        return {"ok": True, "deleted": deleted}

    @app.get("/admin/api/users")
    def admin_list_users(request: Request) -> dict[str, Any]:
        require_staff(request, store, False)
        return {"data": store.list_users()}

    @app.post("/admin/api/users/{target_user_id}/credits")
    def admin_adjust_credits(
        target_user_id: int, request: Request, payload: Any = Body(...)
    ) -> dict[str, Any]:
        staff = require_staff(request, store, True)
        target_user = store.get_user_by_id(target_user_id)
        if target_user is None:
            raise WebError(404, "target user not found")
        if target_user["role"] == "admin" and staff["user"]["role"] != "admin":
            raise WebError(403, "only admins can adjust credits for an admin account")
        body = _mapping(payload)
        reason = _require_str(body, "reason")
        ip = client_ip(request)
        if body.get("set_balance_usd") is not None:
            raw = body.get("set_balance_usd")
            if not isinstance(raw, str):
                raise WebError(400, "set_balance_usd must be a string")
            try:
                target_total = parse_usd_to_nano(raw)
            except MoneyError as exc:
                raise WebError(400, str(exc)) from exc
            wallet = store.set_user_balance(
                staff["user"]["id"], target_user_id, target_total, reason, ip
            )
            return {"wallet": wallet}
        amount_raw = body.get("amount_usd")
        if not isinstance(amount_raw, str):
            raise WebError(400, "amount_usd or set_balance_usd is required")
        try:
            amount_nano = parse_usd_to_nano(amount_raw)
        except MoneyError as exc:
            raise WebError(400, str(exc)) from exc
        kind = body.get("kind") if isinstance(body.get("kind"), str) else "adjustment"
        wallet = store.adjust_user_credits(
            staff["user"]["id"],
            target_user_id,
            amount_nano,
            kind,
            reason,
            ip,
        )
        return {"wallet": wallet}

    @app.post("/admin/api/users/{target_user_id}/role")
    def admin_change_role(
        target_user_id: int, request: Request, payload: Any = Body(...)
    ) -> dict[str, Any]:
        admin = require_admin(request, store, True)
        body = _mapping(payload)
        role = _require_str(body, "role")
        if role not in ("user", "maintainer", "admin"):
            raise WebError(400, "role must be 'user', 'maintainer', or 'admin'")
        reason = _require_str(body, "reason")
        updated = store.change_user_role(
            admin["user"]["id"], target_user_id, role, reason, client_ip(request)
        )
        return {"user": updated}

    def _assert_can_manage_target(staff: dict[str, Any], target_user_id: int, action: str) -> None:
        target = store.get_user_by_id(target_user_id)
        if target is None:
            raise WebError(404, "target user not found")
        if target["role"] in ("admin", "maintainer") and staff["user"]["role"] != "admin":
            raise WebError(403, f"only admins can {action} a staff account")

    @app.post("/admin/api/users/{target_user_id}/status")
    def admin_change_user_status(
        target_user_id: int, request: Request, payload: Any = Body(...)
    ) -> dict[str, Any]:
        staff = require_staff(request, store, True)
        _assert_can_manage_target(staff, target_user_id, "change status of")
        body = _mapping(payload)
        updated = store.update_user_status(
            staff["user"]["id"],
            target_user_id,
            _require_str(body, "status"),
            _require_str(body, "reason"),
            client_ip(request),
        )
        return {"user": updated}

    @app.post("/admin/api/users/{target_user_id}/email")
    def admin_change_user_email(
        target_user_id: int, request: Request, payload: Any = Body(...)
    ) -> dict[str, Any]:
        staff = require_staff(request, store, True)
        _assert_can_manage_target(staff, target_user_id, "change email of")
        body = _mapping(payload)
        updated = store.update_user_email(
            staff["user"]["id"], target_user_id, _require_str(body, "email"), client_ip(request)
        )
        return {"user": updated}

    @app.post("/admin/api/users/{target_user_id}/password")
    def admin_change_user_password(
        target_user_id: int, request: Request, payload: Any = Body(...)
    ) -> dict[str, Any]:
        staff = require_staff(request, store, True)
        _assert_can_manage_target(staff, target_user_id, "change the password of")
        body = _mapping(payload)
        store.admin_set_user_password(
            staff["user"]["id"],
            target_user_id,
            _require_str(body, "new_password"),
            _require_str(body, "reason"),
            client_ip(request),
        )
        return {"ok": True}

    @app.get("/admin/api/users/{target_user_id}/notes")
    def admin_list_user_notes(target_user_id: int, request: Request) -> dict[str, Any]:
        require_staff(request, store, False)
        return {"data": store.list_user_notes(target_user_id)}

    @app.post("/admin/api/users/{target_user_id}/notes")
    def admin_add_user_note(
        target_user_id: int, request: Request, payload: Any = Body(...)
    ) -> JSONResponse:
        staff = require_staff(request, store, True)
        body = _mapping(payload)
        note = store.add_user_note(
            staff["user"]["id"], target_user_id, _require_str(body, "note"), client_ip(request)
        )
        return JSONResponse(status_code=201, content=note)

    @app.get("/admin/api/keys")
    def admin_list_keys(request: Request) -> dict[str, Any]:
        require_staff(request, store, False)
        return {"data": store.list_all_api_keys()}

    @app.post("/admin/api/users/{target_user_id}/keys")
    def admin_create_user_key(
        target_user_id: int, request: Request, payload: Any = Body(default=None)
    ) -> JSONResponse:
        staff = require_staff(request, store, True)
        _assert_can_manage_target(staff, target_user_id, "create an API key for")
        body = _mapping(payload, allow_empty=True)
        name = body.get("name") if isinstance(body.get("name"), str) else ""
        rpm_limit = _opt_int(body, "rpm_limit")
        tpm_limit = _opt_int(body, "tpm_limit")
        max_concurrent = _opt_int(body, "max_concurrent")
        spend_raw = body.get("spend_limit_usd")
        spend_limit_nano = None
        if isinstance(spend_raw, str) and spend_raw.strip():
            try:
                spend_limit_nano = parse_usd_to_nano(spend_raw)
            except MoneyError as exc:
                raise WebError(400, str(exc)) from exc
        allowed = body.get("allowed_models")
        if allowed is not None and not isinstance(allowed, list):
            raise WebError(400, "allowed_models must be a list of model slugs")
        if allowed is not None:
            allowed = [str(x).strip() for x in allowed if str(x).strip()]
        meta, secret = store.admin_create_key_for_user(
            staff["user"]["id"],
            target_user_id,
            name,
            rpm_limit,
            spend_limit_nano,
            allowed,
            client_ip(request),
            tpm_limit=tpm_limit,
            max_concurrent=max_concurrent,
        )
        return JSONResponse(status_code=201, content={"key": meta, "secret": secret})

    @app.put("/admin/api/keys/{key_id}")
    @app.post("/admin/api/keys/{key_id}/update")
    def admin_update_key(
        key_id: int, request: Request, payload: Any = Body(...)
    ) -> dict[str, Any]:
        staff = require_staff(request, store, True)
        body = _mapping(payload)
        updates: dict[str, Any] = {}
        if "name" in body and isinstance(body["name"], str):
            updates["name"] = body["name"]
        if "enabled" in body and body["enabled"] is not None:
            updates["enabled"] = _opt_bool(body, "enabled", True)
        if "expires_at" in body:
            updates["expires_at"] = _opt_int(body, "expires_at")
        for key in ("rpm_limit", "tpm_limit", "max_concurrent", "spend_limit_nano"):
            if key in body:
                updates[key] = _opt_int(body, key)
        if body.get("spend_limit_usd") is not None:
            raw = body["spend_limit_usd"]
            if isinstance(raw, str):
                if raw.strip():
                    try:
                        updates["spend_limit_nano"] = parse_usd_to_nano(raw)
                    except MoneyError as exc:
                        raise WebError(400, str(exc)) from exc
                else:
                    updates["spend_limit_nano"] = None
        if "allowed_models" in body:
            allowed = body["allowed_models"]
            if allowed is None:
                updates["allowed_models"] = None
            elif isinstance(allowed, list):
                updates["allowed_models"] = [str(x).strip() for x in allowed if str(x).strip()]
            else:
                raise WebError(400, "allowed_models must be a list of model slugs")
        store.admin_update_api_key(staff["user"]["id"], key_id, updates)
        return {"ok": True}

    @app.delete("/admin/api/keys/{key_id}")
    def admin_revoke_key(key_id: int, request: Request) -> dict[str, Any]:
        staff = require_staff(request, store, True)
        store.admin_revoke_api_key(staff["user"]["id"], key_id)
        return {"ok": True}

    @app.post("/admin/api/export")
    def admin_export(request: Request, payload: Any = Body(default=None)) -> JSONResponse:
        staff = require_staff(request, store, True)
        body = _mapping(payload, allow_empty=True)
        include_secrets = _opt_bool(body, "include_secrets", False)
        if include_secrets and staff["user"]["role"] != "admin":
            raise WebError(403, "admin privileges required to export provider secrets")
        bundle = store.export_config_bundle(include_secrets)
        return JSONResponse(
            content=bundle,
            headers={
                "Content-Disposition": f'attachment; filename="ostium-config-{int(bundle["exported_at"])}.json"'
            },
        )

    @app.post("/admin/api/import")
    def admin_import(request: Request, payload: Any = Body(...)) -> dict[str, Any]:
        admin = require_admin(request, store, True)
        body = _mapping(payload)
        bundle = body.get("bundle")
        mode = body.get("mode") if isinstance(body.get("mode"), str) else "dry_run"
        return store.import_config_bundle(
            admin["user"]["id"], bundle, mode, client_ip(request)
        )

    @app.get("/admin/api/settings")
    def admin_get_settings(request: Request) -> dict[str, Any]:
        require_staff(request, store, False)
        return _settings_display(store.get_all_settings())

    @app.post("/admin/api/settings")
    def admin_update_settings(
        request: Request, payload: Any = Body(...)
    ) -> dict[str, Any]:
        admin = require_admin(request, store, True)
        body = _mapping(payload)
        pairs: list[tuple[str, str]] = []
        changed_default_markup = False

        for key in (
            "signup_enabled",
            "public_models_endpoint",
            "shadow_billing_enabled",
            "affinity_enabled",
            "auto_price_sync_enabled",
            "percentage_markup_enabled",
            "fixed_markup_enabled",
            "rate_limits_enabled",
        ):
            if key in body and body[key] is not None:
                pairs.append((key, "true" if _opt_bool(body, key, False) else "false"))
                if key in ("percentage_markup_enabled", "fixed_markup_enabled"):
                    changed_default_markup = True
        if body.get("affinity_ttl_sec") is not None:
            pairs.append(("affinity_ttl_sec", str(max(_opt_int(body, "affinity_ttl_sec") or 60, 60))))
        if body.get("auto_price_sync_interval_sec") is not None:
            pairs.append(
                (
                    "auto_price_sync_interval_sec",
                    str(max(_opt_int(body, "auto_price_sync_interval_sec") or 60, 60)),
                )
            )
        if body.get("auto_price_sync_mode") is not None:
            mode = str(body["auto_price_sync_mode"]).strip().lower()
            if mode not in ("interval", "daily"):
                raise WebError(400, "auto_price_sync_mode must be 'interval' or 'daily'")
            pairs.append(("auto_price_sync_mode", mode))
        if body.get("auto_price_sync_time") is not None:
            time_raw = str(body["auto_price_sync_time"]).strip()
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", time_raw):
                raise WebError(400, "auto_price_sync_time must be HH:MM (24h UTC)")
            pairs.append(("auto_price_sync_time", time_raw))
        if body.get("min_output_floor") is not None:
            pairs.append(("min_output_floor", str(max(_opt_int(body, "min_output_floor") or 1, 1))))
        for limit_key in ("default_rpm_limit", "default_tpm_limit", "default_max_concurrent"):
            if body.get(limit_key) is not None:
                val = _opt_int(body, limit_key, 0) or 0
                if val < 0:
                    raise WebError(400, f"{limit_key} cannot be negative")
                pairs.append((limit_key, str(val)))
        if body.get("trial_credit_nano") is not None:
            pairs.append(("trial_credit_nano", str(max(_opt_int(body, "trial_credit_nano") or 0, 0))))
        if isinstance(body.get("trial_credit_usd"), str) and body["trial_credit_usd"].strip():
            try:
                pairs.append(("trial_credit_nano", str(parse_usd_to_nano(body["trial_credit_usd"]))))
            except MoneyError as exc:
                raise WebError(400, str(exc)) from exc

        default_bps: int | None = None
        if body.get("default_markup_bps") is not None:
            try:
                default_bps = int(body["default_markup_bps"])
            except (TypeError, ValueError) as exc:
                raise WebError(400, "default_markup_bps must be an integer") from exc
            if default_bps < 0:
                raise WebError(400, "markup_bps cannot be negative")
            if default_bps > 100_000_000:
                raise WebError(400, "markup_bps out of range")
        elif isinstance(body.get("default_markup_percent"), str) and body[
            "default_markup_percent"
        ].strip():
            try:
                default_bps = parse_percent_to_bps(body["default_markup_percent"].strip())
            except MoneyError as exc:
                raise WebError(400, str(exc)) from exc
        if default_bps is not None:
            pairs.append(("default_markup_bps", str(default_bps)))
            changed_default_markup = True

        for direct_key, ppm_key, setting_key in (
            (
                "default_fixed_input_nano",
                "default_fixed_input_per_million",
                "default_fixed_input_nano",
            ),
            (
                "default_fixed_output_nano",
                "default_fixed_output_per_million",
                "default_fixed_output_nano",
            ),
            (
                "default_fixed_cached_input_nano",
                "default_fixed_cached_input_per_million",
                "default_fixed_cached_input_nano",
            ),
            (
                "default_fixed_cache_write_nano",
                "default_fixed_cache_write_per_million",
                "default_fixed_cache_write_nano",
            ),
        ):
            if body.get(direct_key) is not None or body.get(ppm_key) is not None:
                val = _resolve_fixed_bucket(body.get(direct_key), body.get(ppm_key))
                if val is not None:
                    pairs.append((setting_key, str(val)))
                    changed_default_markup = True

        if "site_name" in body and body["site_name"] is not None:
            site_name = str(body["site_name"]).strip()
            if not site_name or len(site_name) > 60:
                raise WebError(400, "site_name must be 1-60 characters")
            pairs.append(("site_name", site_name))
        if "site_logo_url" in body and body["site_logo_url"] is not None:
            try:
                logo = validate_data_or_image_url(body["site_logo_url"], "site_logo_url")
            except ValueError as exc:
                raise WebError(400, str(exc)) from exc
            pairs.append(("site_logo_url", logo))
        if "site_logo_text" in body and body["site_logo_text"] is not None:
            logo_text = str(body["site_logo_text"]).strip()
            if not logo_text or len(logo_text) > 4:
                raise WebError(400, "site_logo_text must be 1-4 characters")
            pairs.append(("site_logo_text", logo_text))
        if "site_logo_box_enabled" in body and body["site_logo_box_enabled"] is not None:
            pairs.append(
                (
                    "site_logo_box_enabled",
                    "true" if _opt_bool(body, "site_logo_box_enabled", True) else "false",
                )
            )
        if "site_logo_box_color" in body and body["site_logo_box_color"] is not None:
            box_color = str(body["site_logo_box_color"]).strip().lower()
            if not re.fullmatch(r"#[0-9a-f]{3}([0-9a-f]{3})?", box_color):
                raise WebError(400, "site_logo_box_color must be a hex color like #ffffff")
            if len(box_color) == 4:
                box_color = "#" + "".join(ch * 2 for ch in box_color[1:])
            pairs.append(("site_logo_box_color", box_color))
        if "site_default_theme" in body and body["site_default_theme"] is not None:
            default_theme = str(body["site_default_theme"]).strip().lower()
            if default_theme not in ("system", "dark", "light"):
                raise WebError(400, "site_default_theme must be 'system', 'dark' or 'light'")
            pairs.append(("site_default_theme", default_theme))
        if "accent_color" in body and body["accent_color"] is not None:
            accent = str(body["accent_color"]).strip().lower()
            if not re.fullmatch(r"#[0-9a-f]{3}([0-9a-f]{3})?", accent):
                raise WebError(400, "accent_color must be a hex color like #f5a623")
            if len(accent) == 4:
                accent = "#" + "".join(ch * 2 for ch in accent[1:])
            pairs.append(("accent_color", accent))
        if "site_browser_title" in body and body["site_browser_title"] is not None:
            browser_title = str(body["site_browser_title"]).strip()
            if len(browser_title) > 120:
                raise WebError(400, "site_browser_title must be 120 characters or fewer")
            pairs.append(("site_browser_title", browser_title))
        for landing_key, label, max_len, required in (
            ("landing_headline", "landing_headline", 120, True),
            ("landing_headline_highlight", "landing_headline_highlight", 120, True),
            ("landing_lead", "landing_lead", 600, True),
        ):
            if landing_key in body and body[landing_key] is not None:
                val = str(body[landing_key]).strip()
                if len(val) > max_len:
                    raise WebError(400, f"{label} is too long (max {max_len} chars)")
                if required and not val:
                    raise WebError(400, f"{label} cannot be empty")
                pairs.append((landing_key, val))
        if "contact_enabled" in body and body["contact_enabled"] is not None:
            pairs.append(("contact_enabled", "true" if _opt_bool(body, "contact_enabled", True) else "false"))
        for text_key, label, max_len in (
            ("contact_title", "contact_title", 80),
            ("contact_description", "contact_description", 600),
            ("contact_response_time", "contact_response_time", 160),
        ):
            if text_key in body and body[text_key] is not None:
                val = str(body[text_key]).strip()
                if len(val) > max_len:
                    raise WebError(400, f"{label} is too long (max {max_len} chars)")
                if text_key == "contact_title" and not val:
                    raise WebError(400, "contact_title cannot be empty")
                pairs.append((text_key, val))
        if "contact_email" in body and body["contact_email"] is not None:
            email = str(body["contact_email"]).strip()
            if email and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
                raise WebError(400, "contact_email must be a valid email address")
            pairs.append(("contact_email", email))
        for url_key in (
            "contact_support_url",
            "contact_discord_url",
            "contact_x_url",
            "contact_github_url",
        ):
            if url_key in body and body[url_key] is not None:
                try:
                    raw_url = validate_http_url(body[url_key], url_key)
                except ValueError as exc:
                    raise WebError(400, str(exc)) from exc
                pairs.append((url_key, raw_url))
        if "site_domain" in body and body["site_domain"] is not None:
            raw_domain = str(body["site_domain"]).strip().lower()
            raw_domain = raw_domain.replace("https://", "").replace("http://", "").strip("/")
            if raw_domain and not re.fullmatch(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[0-9]{1,5})?", raw_domain):
                raise WebError(400, "site_domain must be a valid domain name (e.g. ostium.example.com)")
            pairs.append(("site_domain", raw_domain))
        for url_key, label in (("public_web_url", "public_web_url"), ("public_gateway_url", "public_gateway_url")):
            if url_key in body and body[url_key] is not None:
                try:
                    raw_url = validate_public_url(body[url_key], label).rstrip("/")
                except ValueError as exc:
                    raise WebError(400, str(exc)) from exc
                pairs.append((url_key, raw_url))

        if pairs:
            store.update_settings(admin["user"]["id"], pairs, client_ip(request))

        reprice = None
        if changed_default_markup:
            reprice = store.recompute_auto_markup_prices(admin["user"]["id"])
        return {
            "ok": True,
            "settings": _settings_display(store.get_all_settings()),
            "reprice": reprice,
        }

    @app.get("/admin/api/crypto/settings")
    def admin_get_crypto_settings(request: Request) -> dict[str, Any]:
        require_staff(request, store, False)
        return store.get_crypto_settings(include_secrets=False)

    @app.post("/admin/api/crypto/settings")
    def admin_update_crypto_settings(
        request: Request, payload: Any = Body(...)
    ) -> dict[str, Any]:
        admin = require_admin(request, store, True)
        body = _mapping(payload)
        updates: dict[str, Any] = {}
        for key in (
            "enabled",
            "provider",
            "payout_address",
            "accepted_currencies",
            "api_base_url",
            "public_base_url",
            "invoice_ttl_min",
            "min_topup_usd",
            "max_topup_usd",
            "min_topup_nano",
            "max_topup_nano",
            "api_key",
            "webhook_secret",
            "clear_api_key",
            "clear_webhook_secret",
        ):
            if key in body and body[key] is not None:
                if key == "enabled":
                    updates[key] = _opt_bool(body, key, False)
                elif key in ("clear_api_key", "clear_webhook_secret"):
                    updates[key] = _opt_bool(body, key, False)
                else:
                    updates[key] = body[key]
        if updates.get("min_topup_nano") is not None and updates.get("max_topup_nano") is not None:
            pass
        cfg = store.update_crypto_settings(admin["user"]["id"], updates, client_ip(request))
        return {"ok": True, "settings": cfg}

    @app.get("/admin/api/crypto/invoices")
    def admin_list_crypto_invoices(request: Request) -> dict[str, Any]:
        require_staff(request, store, False)
        return {"data": store.list_crypto_invoices_admin(200)}

    @app.post("/admin/api/crypto/invoices/{invoice_ref}/mark-paid")
    def admin_mark_crypto_paid(invoice_ref: str, request: Request) -> dict[str, Any]:
        staff = require_staff(request, store, True)
        invoice = store.mark_crypto_invoice_paid(
            invoice_ref, actor_admin_id=staff["user"]["id"], ip=client_ip(request)
        )
        return {"ok": True, "invoice": invoice}

    @app.post("/admin/api/crypto/invoices/{invoice_ref}/status")
    def admin_set_crypto_status(
        invoice_ref: str, request: Request, payload: Any = Body(...)
    ) -> dict[str, Any]:
        staff = require_staff(request, store, True)
        body = _mapping(payload)
        status = _require_str(body, "status").strip().lower()
        invoice = store.set_crypto_invoice_status(
            invoice_ref, status, actor_admin_id=staff["user"]["id"], ip=client_ip(request)
        )
        return {"ok": True, "invoice": invoice}

    @app.post("/webhooks/crypto/{provider}")
    async def crypto_webhook(provider: str, request: Request) -> dict[str, Any]:
        """Receives signed provider callbacks (NOWPayments IPN); no session auth, HMAC verified."""
        raw_body = await request.body()
        if len(raw_body) > MAX_WEB_BODY_BYTES:
            raise WebError(413, "request body too large")
        provider = provider.strip().lower()
        if provider != "nowpayments":
            raise WebError(404, "unsupported crypto webhook provider")
        sig = request.headers.get("x-nowpayments-sig") or request.headers.get("x-nowpayments-signature") or ""
        try:
            return await run_in_threadpool(
                crypto_payments.handle_nowpayments_webhook,
                store,
                raw_body,
                sig,
                request.headers.get("x-nowpayments-event-id"),
            )
        except PaymentError as exc:
            raise WebError(400, str(exc)) from exc
        except StoreError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("crypto webhook processing error: %s", exc)
            raise WebError(500, "webhook processing failed") from exc

    @app.get("/admin/api/routing/affinity")
    def admin_routing_affinity(request: Request) -> dict[str, Any]:
        require_staff(request, store, False)
        return store.get_affinity_summary()

    @app.get("/admin/api/audit-log")
    def admin_audit_log(request: Request) -> dict[str, Any]:
        require_staff(request, store, False)
        return {"data": store.list_audit_logs(100)}

    return app
