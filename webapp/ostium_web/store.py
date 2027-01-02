"""SQLite repository translated from `crates/store` for the Python control plane.

Critical invariants (keep in sync with `crates/store/src/lib.rs` and
`docs/WEBAPP_TRANSITION.md`):

* All money is integer nano-USD (`1 USD = 1_000_000_000 nano`); never floats.
* `wallets.available_nano + wallets.reserved_nano == SUM(ledger_entries.amount_nano)`
  — every wallet mutation writes a matching signed ledger row in the same tx.
* Only active admins may change roles/settings; last active admin cannot be demoted;
  role changes invalidate the target user's sessions and append an audit row.
* Auto-markup: `round_half_up(cost * (10_000 + markup_bps) / 10_000) + fixed_nano`,
  deduping `model_prices` and bumping `settings.catalog_version` only on change.
"""

from __future__ import annotations

import base64
import hmac
import json
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from .crypto import (
    EncryptionKey,
    generate_api_key,
    generate_random_token,
    hash_password,
    sha256_hex,
    verify_password,
)
from .db import Database, transaction
from .money import parse_usd_to_nano
from .url_policy import validate_data_or_image_url, validate_http_url, validate_provider_base_url, validate_public_url

VALID_CREDIT_KINDS = {"topup", "adjustment", "refund", "promo"}
VALID_ROLES = {"user", "maintainer", "admin"}
I64_MAX = 9_223_372_036_854_775_807
MAX_MARKUP_BPS = 100_000_000
MODEL_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+\-]{0,127}$")


def validate_model_slug(slug: Any) -> str:
    clean = str(slug or "").strip()
    if not clean or len(clean) > 128 or not MODEL_SLUG_RE.fullmatch(clean):
        raise validation(
            "model slug must be 1-128 characters, start alphanumeric, and contain only "
            "letters, numbers, . _ : / @ + -"
        )
    return clean


def validate_setting_value(key: str, value: str) -> str:
    """Validates security-sensitive settings on config import (mirrors admin settings route)."""
    if key.endswith("_enc"):
        raise validation(f"encrypted secret setting '{key}' cannot be imported directly")
    if key == "accent_color":
        val = value.strip().lower()
        if not re.fullmatch(r"#[0-9a-f]{3}([0-9a-f]{3})?", val):
            raise validation("accent_color must be a hex color like #f5a623")
        if len(val) == 4:
            val = "#" + "".join(ch * 2 for ch in val[1:])
        return val
    if key == "site_logo_box_color":
        val = value.strip().lower()
        if not re.fullmatch(r"#[0-9a-f]{3}([0-9a-f]{3})?", val):
            raise validation("site_logo_box_color must be a hex color like #ffffff")
        if len(val) == 4:
            val = "#" + "".join(ch * 2 for ch in val[1:])
        return val
    if key == "site_login_box_placeholder":
        return value
    if key == "site_default_theme":
        val = value.strip().lower()
        if val not in ("system", "dark", "light"):
            raise validation("site_default_theme must be 'system', 'dark' or 'light'")
        return val
    if key == "site_logo_url":
        try:
            return validate_data_or_image_url(value, "site_logo_url")
        except ValueError as exc:
            raise validation(str(exc)) from exc
    if key in ("public_web_url", "public_gateway_url"):
        try:
            return validate_public_url(value, key).rstrip("/")
        except ValueError as exc:
            raise validation(str(exc)) from exc
    if key in ("contact_support_url", "contact_discord_url", "contact_x_url", "contact_github_url"):
        try:
            return validate_http_url(value, key)
        except ValueError as exc:
            raise validation(str(exc)) from exc
    if key == "site_domain":
        raw_domain = value.strip().lower().replace("https://", "").replace("http://", "").strip("/")
        if raw_domain and not re.fullmatch(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[0-9]{1,5})?", raw_domain):
            raise validation("site_domain must be a valid domain name")
        return raw_domain
    if key in ("shadow_billing_enabled", "signup_enabled", "public_models_endpoint", "rate_limits_enabled",
               "percentage_markup_enabled", "fixed_markup_enabled", "contact_enabled",
               "auto_price_sync_enabled", "site_logo_box_enabled", "enabled"):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return "true"
        if low in ("false", "0", "no", "off"):
            return "false"
        raise validation(f"{key} must be true or false")
    return value


def re_currency(value: Any) -> str:
    """Normalises a crypto currency code (letters/digits, 2-12 chars, uppercase)."""
    code = str(value or "").strip().upper()
    if not code or len(code) > 12 or not code.isalnum():
        return ""
    return code


def check_i64(value: Any, label: str, *, allow_negative: bool = False) -> int:
    if isinstance(value, bool):
        raise validation(f"{label} must be an integer")
    try:
        n = int(value)
    except (TypeError, ValueError) as exc:
        raise validation(f"{label} must be an integer") from exc
    if not allow_negative and n < 0:
        raise validation(f"{label} cannot be negative")
    if n < -I64_MAX - 1 or n > I64_MAX:
        raise validation(f"{label} is out of range")
    return n


def validate_extra_headers(value: Any) -> dict[str, str] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise validation("extra_headers must be an object of string headers")
    out: dict[str, str] = {}
    for k, v in value.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise validation("extra_headers keys and values must be strings")
        ks = k.strip()
        if not ks or any(c in ks for c in ":\r\n ") or any(c in v for c in "\r\n"):
            raise validation("invalid extra_headers entry")
        if ks.lower() in ("host", "content-length", "transfer-encoding", "connection"):
            raise validation(f"extra_headers cannot set {ks}")
        out[ks] = v.strip()
    return out


class StoreError(Exception):
    """Domain error with a Rust-compatible kind for HTTP status mapping."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message


def validation(message: str) -> StoreError:
    return StoreError("validation", message)


def not_found(message: str) -> StoreError:
    return StoreError("not_found", message)


def conflict(message: str) -> StoreError:
    return StoreError("conflict", message)


def unauthorized(message: str) -> StoreError:
    return StoreError("unauthorized", message)


def forbidden(message: str) -> StoreError:
    return StoreError("forbidden", message)


def unix_now() -> int:
    return int(time.time())


def zero_rates() -> dict[str, int]:
    return {
        "input_nano": 0,
        "output_nano": 0,
        "cached_input_nano": 0,
        "cache_write_nano": 0,
    }


def rates_dict(
    input_nano: int = 0,
    output_nano: int = 0,
    cached_input_nano: int = 0,
    cache_write_nano: int = 0,
) -> dict[str, int]:
    return {
        "input_nano": int(input_nano),
        "output_nano": int(output_nano),
        "cached_input_nano": int(cached_input_nano),
        "cache_write_nano": int(cache_write_nano),
    }


def normalise_rates(obj: Any) -> dict[str, int]:
    """Accepts a TokenRates dataclass/object or plain dict and returns a rate dict."""
    if obj is None:
        return zero_rates()
    if isinstance(obj, dict):
        return rates_dict(
            obj.get("input_nano", 0) or 0,
            obj.get("output_nano", 0) or 0,
            obj.get("cached_input_nano", 0) or 0,
            obj.get("cache_write_nano", 0) or 0,
        )
    return rates_dict(
        getattr(obj, "input_nano", 0) or 0,
        getattr(obj, "output_nano", 0) or 0,
        getattr(obj, "cached_input_nano", 0) or 0,
        getattr(obj, "cache_write_nano", 0) or 0,
    )


def _json_compact(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _bool_str(value: bool) -> str:
    return "true" if value else "false"


def apply_markup_bps(cost_nano: int, markup_bps: int) -> int:
    if markup_bps < 0:
        raise validation("markup basis points cannot be negative")
    if markup_bps > MAX_MARKUP_BPS:
        raise validation("markup basis points out of range")
    if cost_nano <= 0:
        return 0
    numer = cost_nano * (10_000 + markup_bps) + 5_000
    out = numer // 10_000
    if out > I64_MAX:
        raise validation("markup result overflow")
    return out


def apply_hybrid_bucket(cost_nano: int, markup_bps: int, fixed_nano: int) -> int:
    if fixed_nano < 0:
        raise validation("fixed-point markup cannot be negative")
    if fixed_nano > I64_MAX:
        raise validation("fixed-point markup out of range")
    out = apply_markup_bps(cost_nano, markup_bps) + fixed_nano
    if out > I64_MAX:
        raise validation("markup result overflow")
    return out


def compute_auto_markup_decision(
    targets: list[dict[str, Any]],
    basis: str,
    markup_bps: int,
    fixed: dict[str, int],
    existing_sell: dict[str, int] | None,
    allow_zero_free: bool = False,
) -> tuple[str, Any]:
    """Returns `(kind, payload)` where kind is updated|unchanged|skipped_no_targets|
    skipped_missing_upstream_cost and payload is TokenRates dict for updated/unchanged."""
    active = [t for t in targets if int(t.get("weight", 0)) > 0]
    if not active:
        return "skipped_no_targets", None

    if basis == "weighted":
        total_w = sum(int(t["weight"]) for t in active)
        base: dict[str, int] = {}
        for key in ("input_nano", "output_nano", "cached_input_nano", "cache_write_nano"):
            total = sum(max(int(t["cost"].get(key, 0)), 0) * int(t["weight"]) for t in active)
            base[key] = (total + total_w // 2) // total_w
    else:
        base = {}
        for key in ("input_nano", "output_nano", "cached_input_nano", "cache_write_nano"):
            base[key] = max(max(int(t["cost"].get(key, 0)), 0) for t in active)

    if base["input_nano"] == 0 and base["output_nano"] == 0 and not allow_zero_free:
        return "skipped_missing_upstream_cost", None

    computed = rates_dict(
        apply_hybrid_bucket(base["input_nano"], markup_bps, fixed["input_nano"]),
        apply_hybrid_bucket(base["output_nano"], markup_bps, fixed["output_nano"]),
        apply_hybrid_bucket(base["cached_input_nano"], markup_bps, fixed["cached_input_nano"]),
        apply_hybrid_bucket(base["cache_write_nano"], markup_bps, fixed["cache_write_nano"]),
    )
    if existing_sell is not None and normalise_rates(existing_sell) == computed:
        return "unchanged", computed
    return "updated", computed


# Argon2id dummy hash used for timing-equalized login of unknown accounts.
_DUMMY_PASSWORD_HASH = hash_password("ostium-dummy-password-not-used")


class Store:
    def __init__(self, db: Database, enc_key: EncryptionKey) -> None:
        self.db = db
        self.enc_key = enc_key

    # ── Settings & catalog version ──────────────────────────────────────────

    def get_setting(self, key: str) -> str | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else None

    def get_all_settings(self) -> dict[str, str]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
            return {r["key"]: r["value"] for r in rows}

    def update_settings(
        self, actor_admin_id: int, updates: list[tuple[str, str]], ip: str | None = None
    ) -> None:
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            for k, v in updates:
                conn.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (k, v, now),
                )
            self._bump_catalog_version_tx(conn, now)
            self._insert_audit_tx(
                conn,
                actor_admin_id,
                "settings.update",
                "settings",
                None,
                _json_compact({"keys": [[k, v] for k, v in updates]}),
                ip,
                now,
            )

    @staticmethod
    def _bump_catalog_version_tx(conn: sqlite3.Connection, now: int) -> int:
        row = conn.execute("SELECT value FROM settings WHERE key = 'catalog_version'").fetchone()
        try:
            current = int(row["value"]) if row else 1
        except (TypeError, ValueError):
            current = 1
        nxt = current + 1
        conn.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES ('catalog_version', ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (str(nxt), now),
        )
        return nxt

    @staticmethod
    def _insert_audit_tx(
        conn: sqlite3.Connection,
        admin_id: int,
        action: str,
        target_type: str | None,
        target_id: str | None,
        details: str,
        ip: str | None,
        now: int,
    ) -> None:
        conn.execute(
            "INSERT INTO admin_audit_log (admin_id, action, target_type, target_id, details, ip, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (admin_id, action, target_type, target_id, details, ip, now),
        )

    # ── Users, sessions, email tokens, roles ────────────────────────────────

    @staticmethod
    def _map_user_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "email": row["email"],
            "role": row["role"],
            "status": row["status"],
            "email_verified_at": row["email_verified_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def seed_admin_if_needed(self, email: str, password: str) -> dict[str, Any]:
        existing = self.get_user_by_email(email)
        if existing is not None:
            return existing
        return self.create_user(email, password, "admin", True)

    def create_user(
        self, email: str, password: str, role: str = "user", verified: bool = False
    ) -> dict[str, Any]:
        clean_email = email.strip().lower()
        if "@" not in clean_email or len(clean_email) < 3:
            raise validation("invalid email address")
        if not isinstance(password, str) or len(password) < 8:
            raise validation("password must be at least 8 characters")
        if len(password) > 512:
            raise validation("password is too long")
        if role not in VALID_ROLES:
            raise validation("invalid role")
        pw_hash = hash_password(password)
        now = unix_now()
        verified_at = now if verified else None
        with self.db.connect() as conn, transaction(conn):
            dup = conn.execute("SELECT id FROM users WHERE email = ?", (clean_email,)).fetchone()
            if dup is not None:
                raise conflict("email is already registered")
            cur = conn.execute(
                "INSERT INTO users (email, password_hash, role, status, email_verified_at, created_at, updated_at) "
                "VALUES (?, ?, ?, 'active', ?, ?, ?)",
                (clean_email, pw_hash, role, verified_at, now, now),
            )
            user_id = cur.lastrowid
            conn.execute(
                "INSERT INTO wallets (user_id, available_nano, reserved_nano, lifetime_topped_up_nano, "
                "lifetime_spent_nano, updated_at) VALUES (?, 0, 0, 0, 0, ?)",
                (user_id, now),
            )
        return {
            "id": user_id,
            "email": clean_email,
            "role": role,
            "status": "active",
            "email_verified_at": verified_at,
            "created_at": now,
            "updated_at": now,
        }

    def get_user_by_email(self, email: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT id, email, role, status, email_verified_at, created_at, updated_at "
                "FROM users WHERE email = ?",
                (email.strip(),),
            ).fetchone()
            return self._map_user_row(row) if row else None

    def get_user_by_id(self, user_id: int) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT id, email, role, status, email_verified_at, created_at, updated_at "
                "FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            return self._map_user_row(row) if row else None

    def list_users(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT id, email, role, status, email_verified_at, created_at, updated_at "
                "FROM users ORDER BY id ASC"
            ).fetchall()
            return [self._map_user_row(r) for r in rows]

    def authenticate_user(self, email: str, password: str) -> dict[str, Any]:
        if not isinstance(password, str) or len(password) > 4096:
            raise unauthorized("invalid email or password")
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT id, email, password_hash, role, status, email_verified_at, created_at, updated_at "
                "FROM users WHERE email = ?",
                (email.strip().lower(),),
            ).fetchone()
        # Always perform an Argon2 verification to avoid timing/error-based account enumeration.
        if row is None:
            # Fixed non-secret dummy PHC hash (Argon2id, matching parameters) for constant work.
            verify_password(password, _DUMMY_PASSWORD_HASH)
            raise unauthorized("invalid email or password")
        pw_hash = row["password_hash"]
        ok = bool(pw_hash) and verify_password(password, pw_hash)
        if not ok or row["status"] != "active":
            raise unauthorized("invalid email or password")
        return self._map_user_row(row)

    def create_session(
        self, user_id: int, ttl_sec: int, ip: str | None = None, user_agent: str | None = None
    ) -> tuple[str, str]:
        raw_session, session_hash = generate_random_token()
        raw_csrf, csrf_hash = generate_random_token()
        now = unix_now()
        expires_at = now + max(ttl_sec, 300)
        with self.db.connect() as conn, transaction(conn):
            conn.execute(
                "INSERT INTO sessions (token_hash, user_id, csrf_token_hash, ip, user_agent, "
                "created_at, last_seen_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (session_hash, user_id, csrf_hash, ip, user_agent, now, now, expires_at),
            )
        return raw_session, raw_csrf

    def authenticate_session(self, raw_session_token: str) -> dict[str, Any] | None:
        token_hash = sha256_hex(raw_session_token.strip())
        now = unix_now()
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT s.csrf_token_hash, u.id, u.email, u.role, u.status, u.email_verified_at, "
                "u.created_at, u.updated_at FROM sessions s JOIN users u ON u.id = s.user_id "
                "WHERE s.token_hash = ? AND s.expires_at > ? AND u.status = 'active'",
                (token_hash, now),
            ).fetchone()
            if row is None:
                return None
            user = self._map_user_row(row)
            # map_user_row reads role/status keys present in the join alias (`role`, `status`)
            return {"user": user, "csrf_token_hash": row["csrf_token_hash"]}

    def delete_session(self, raw_session_token: str) -> None:
        token_hash = sha256_hex(raw_session_token.strip())
        with self.db.connect() as conn, transaction(conn):
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))

    def create_email_token(self, user_id: int, kind: str, ttl_sec: int) -> str:
        if kind not in ("verify", "reset"):
            raise validation("invalid email token kind")
        raw, token_hash = generate_random_token()
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            conn.execute(
                "INSERT INTO email_tokens (user_id, kind, token_hash, expires_at, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (user_id, kind, token_hash, now + ttl_sec, now),
            )
        return raw

    def consume_verify_email_token(self, raw_token: str) -> int:
        token_hash = sha256_hex(raw_token.strip())
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            row = conn.execute(
                "SELECT id, user_id FROM email_tokens WHERE token_hash = ? AND kind = 'verify' "
                "AND used_at IS NULL AND expires_at > ?",
                (token_hash, now),
            ).fetchone()
            if row is None:
                raise validation("invalid or expired verification token")
            conn.execute("UPDATE email_tokens SET used_at = ? WHERE id = ?", (now, row["id"]))
            conn.execute(
                "UPDATE users SET email_verified_at = COALESCE(email_verified_at, ?), updated_at = ? WHERE id = ?",
                (now, now, row["user_id"]),
            )
            return row["user_id"]

    def change_password(
        self, user_id: int, current_password: str, new_password: str, keep_session_token: str | None = None
    ) -> None:
        """Changes a user's password after verifying the current one; logs out other sessions."""
        if len(new_password) < 8:
            raise validation("password must be at least 8 characters")
        if len(new_password) > 512:
            raise validation("password is too long")
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT id, password_hash, status FROM users WHERE id = ?", (user_id,)
            ).fetchone()
        if row is None:
            raise not_found("user not found")
        if row["status"] != "active":
            raise forbidden("account is disabled")
        if not row["password_hash"] or not verify_password(current_password, row["password_hash"]):
            raise validation("current password is incorrect")
        new_hash = hash_password(new_password)
        now = unix_now()
        keep_hash = sha256_hex(keep_session_token.strip()) if keep_session_token else None
        with self.db.connect() as conn, transaction(conn):
            conn.execute(
                "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                (new_hash, now, user_id),
            )
            if keep_hash:
                conn.execute(
                    "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
                    (user_id, keep_hash),
                )
            else:
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            self._insert_audit_tx(
                conn, user_id, "user.password_change", "user", str(user_id),
                _json_compact({"sessions_revoked": True}), None, now,
            )

    def list_user_sessions(self, user_id: int, current_token: str | None = None) -> list[dict[str, Any]]:
        """Lists active browser sessions for the account security page (no token material)."""
        current_hash = sha256_hex(current_token.strip()) if current_token else None
        now = unix_now()
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT token_hash, ip, user_agent, created_at, last_seen_at, expires_at "
                "FROM sessions WHERE user_id = ? AND expires_at > ? ORDER BY last_seen_at DESC",
                (user_id, now),
            ).fetchall()
        return [
            {
                "current": bool(current_hash and r["token_hash"] == current_hash),
                "ip": r["ip"],
                "user_agent": r["user_agent"],
                "created_at": r["created_at"],
                "last_seen_at": r["last_seen_at"],
                "expires_at": r["expires_at"],
            }
            for r in rows
        ]

    def revoke_other_sessions(self, user_id: int, current_token: str) -> int:
        """Revokes all sessions for the user except the current browser session."""
        keep_hash = sha256_hex(current_token.strip())
        with self.db.connect() as conn, transaction(conn):
            cur = conn.execute(
                "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
                (user_id, keep_hash),
            )
            return cur.rowcount

    def change_user_role(
        self,
        actor_admin_id: int,
        target_user_id: int,
        new_role: str,
        reason: str,
        ip: str | None = None,
    ) -> dict[str, Any]:
        clean_reason = reason.strip()
        if not clean_reason:
            raise validation("reason is required for role changes")
        if new_role not in VALID_ROLES:
            raise validation("role must be 'user', 'maintainer', or 'admin'")
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            actor = conn.execute(
                "SELECT role, status FROM users WHERE id = ?", (actor_admin_id,)
            ).fetchone()
            if actor is None:
                raise unauthorized("actor not found")
            if actor["role"] != "admin" or actor["status"] != "active":
                raise forbidden("only an active admin can change staff roles")
            target = conn.execute(
                "SELECT id, email, role, status, email_verified_at, created_at, updated_at "
                "FROM users WHERE id = ?",
                (target_user_id,),
            ).fetchone()
            if target is None:
                raise not_found("target user not found")
            old_role = target["role"]
            target_status = target["status"]
            if old_role == "admin" and new_role != "admin" and target_status == "active":
                active_admins = conn.execute(
                    "SELECT COUNT(*) AS n FROM users WHERE role = 'admin' AND status = 'active'"
                ).fetchone()["n"]
                if active_admins <= 1:
                    raise validation("cannot demote the last active admin")
            conn.execute(
                "UPDATE users SET role = ?, updated_at = ? WHERE id = ?",
                (new_role, now, target_user_id),
            )
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (target_user_id,))
            self._bump_catalog_version_tx(conn, now)
            self._insert_audit_tx(
                conn,
                actor_admin_id,
                "user.role_change",
                "user",
                str(target_user_id),
                _json_compact(
                    {"old_role": old_role, "new_role": new_role, "reason": clean_reason}
                ),
                ip,
                now,
            )
        return {
            "id": target_user_id,
            "email": target["email"],
            "role": new_role,
            "status": target_status,
            "email_verified_at": target["email_verified_at"],
            "created_at": target["created_at"],
            "updated_at": now,
        }

    # ── Wallets & audited credit adjustments ────────────────────────────────

    def apply_signup_trial_credit(self, user_id: int, amount_nano: int) -> None:
        """Credits a verified-trial amount as a `promo` ledger entry (no admin actor)."""
        if amount_nano <= 0:
            return
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            w = conn.execute(
                "SELECT available_nano, reserved_nano FROM wallets WHERE user_id = ?", (user_id,)
            ).fetchone()
            if w is None:
                raise not_found("wallet not found")
            idem = f"signup_trial:{user_id}"
            if conn.execute(
                "SELECT id FROM ledger_entries WHERE idempotency_key = ?", (idem,)
            ).fetchone() is not None:
                return
            new_avail = w["available_nano"] + amount_nano
            balance_after = new_avail + w["reserved_nano"]
            if new_avail > I64_MAX or balance_after > I64_MAX:
                raise validation("wallet overflow")
            conn.execute(
                "UPDATE wallets SET available_nano = ?, updated_at = ? WHERE user_id = ?",
                (new_avail, now, user_id),
            )
            conn.execute(
                "INSERT INTO ledger_entries (user_id, kind, amount_nano, balance_after_nano, "
                "description, idempotency_key, created_at) VALUES (?, 'promo', ?, ?, "
                "'Signup trial credit', ?, ?)",
                (user_id, amount_nano, balance_after, idem, now),
            )

    def get_wallet(self, user_id: int) -> dict[str, int]:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT user_id, available_nano, reserved_nano, lifetime_topped_up_nano, "
                "lifetime_spent_nano FROM wallets WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if row is None:
            raise not_found(f"wallet not found for user {user_id}")
        return {
            "user_id": row["user_id"],
            "available_nano": row["available_nano"],
            "reserved_nano": row["reserved_nano"],
            "lifetime_topped_up_nano": row["lifetime_topped_up_nano"],
            "lifetime_spent_nano": row["lifetime_spent_nano"],
        }

    def adjust_user_credits(
        self,
        actor_staff_id: int,
        target_user_id: int,
        amount_nano: int,
        kind: str,
        reason: str,
        ip: str | None = None,
    ) -> dict[str, int]:
        if kind not in VALID_CREDIT_KINDS:
            raise validation("invalid ledger credit kind")
        if amount_nano == 0:
            raise validation("amount cannot be zero")
        clean_reason = reason.strip()
        if not clean_reason:
            raise validation("reason is required")
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            w = conn.execute(
                "SELECT available_nano, reserved_nano, lifetime_topped_up_nano, lifetime_spent_nano "
                "FROM wallets WHERE user_id = ?",
                (target_user_id,),
            ).fetchone()
            if w is None:
                raise not_found("target wallet not found")
            avail = w["available_nano"]
            reserved = w["reserved_nano"]
            topped = w["lifetime_topped_up_nano"]
            spent = w["lifetime_spent_nano"]
            new_avail = avail + amount_nano
            if new_avail > 9_223_372_036_854_775_807 or new_avail < -9_223_372_036_854_775_808:
                raise validation("wallet overflow")
            if new_avail < 0:
                raise validation("adjustment would make the wallet balance negative")
            if new_avail + reserved < 0:
                raise validation("adjustment would violate reserved funds")
            new_topped = topped + amount_nano if kind == "topup" and amount_nano > 0 else topped
            balance_after = new_avail + reserved
            conn.execute(
                "UPDATE wallets SET available_nano = ?, lifetime_topped_up_nano = ?, updated_at = ? "
                "WHERE user_id = ?",
                (new_avail, new_topped, now, target_user_id),
            )
            conn.execute(
                "INSERT INTO ledger_entries (user_id, kind, amount_nano, balance_after_nano, "
                "description, admin_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (target_user_id, kind, amount_nano, balance_after, clean_reason, actor_staff_id, now),
            )
            self._insert_audit_tx(
                conn,
                actor_staff_id,
                "wallet.credit_edit",
                "user",
                str(target_user_id),
                _json_compact(
                    {
                        "kind": kind,
                        "amount_nano": amount_nano,
                        "balance_after_nano": balance_after,
                        "reason": clean_reason,
                    }
                ),
                ip,
                now,
            )
        return {
            "user_id": target_user_id,
            "available_nano": new_avail,
            "reserved_nano": reserved,
            "lifetime_topped_up_nano": new_topped,
            "lifetime_spent_nano": spent,
        }

    def set_user_balance(
        self,
        actor_staff_id: int,
        target_user_id: int,
        target_total_nano: int,
        reason: str,
        ip: str | None = None,
    ) -> dict[str, int]:
        """Atomically sets a user's total balance via one audited adjustment entry."""
        if target_total_nano < 0:
            raise validation("target balance cannot be negative")
        clean_reason = reason.strip()
        if not clean_reason:
            raise validation("reason is required")
        now = unix_now()
        reserved = 0
        lifetime_topped = 0
        lifetime_spent = 0
        new_avail = 0
        with self.db.connect() as conn, transaction(conn):
            w = conn.execute(
                "SELECT available_nano, reserved_nano, lifetime_topped_up_nano, lifetime_spent_nano "
                "FROM wallets WHERE user_id = ?",
                (target_user_id,),
            ).fetchone()
            if w is None:
                raise not_found("target wallet not found")
            reserved = w["reserved_nano"]
            lifetime_topped = w["lifetime_topped_up_nano"]
            lifetime_spent = w["lifetime_spent_nano"]
            if target_total_nano < reserved:
                raise validation("target balance cannot be below reserved funds")
            new_avail = target_total_nano - reserved
            amount_nano = new_avail - w["available_nano"]
            if amount_nano != 0:
                conn.execute(
                    "UPDATE wallets SET available_nano = ?, updated_at = ? WHERE user_id = ?",
                    (new_avail, now, target_user_id),
                )
                conn.execute(
                    "INSERT INTO ledger_entries (user_id, kind, amount_nano, balance_after_nano, "
                    "description, admin_id, created_at) VALUES (?, 'adjustment', ?, ?, ?, ?, ?)",
                    (
                        target_user_id,
                        amount_nano,
                        target_total_nano,
                        clean_reason,
                        actor_staff_id,
                        now,
                    ),
                )
                self._insert_audit_tx(
                    conn,
                    actor_staff_id,
                    "wallet.credit_edit",
                    "user",
                    str(target_user_id),
                    _json_compact(
                        {
                            "kind": "adjustment",
                            "amount_nano": amount_nano,
                            "balance_after_nano": target_total_nano,
                            "reason": clean_reason,
                        }
                    ),
                    ip,
                    now,
                )
        return {
            "user_id": target_user_id,
            "available_nano": new_avail,
            "reserved_nano": reserved,
            "lifetime_topped_up_nano": lifetime_topped,
            "lifetime_spent_nano": lifetime_spent,
        }

    # ── API keys ────────────────────────────────────────────────────────────

    def create_api_key(
        self,
        user_id: int,
        name: str,
        rpm_limit: int | None = None,
        spend_limit_nano: int | None = None,
        allowed_models: list[str] | None = None,
        tpm_limit: int | None = None,
        max_concurrent: int | None = None,
    ) -> tuple[dict[str, Any], str]:
        clean_name = name.strip() or "Default Key"
        if rpm_limit is not None:
            rpm_limit = check_i64(rpm_limit, "rpm_limit")
        if tpm_limit is not None:
            tpm_limit = check_i64(tpm_limit, "tpm_limit")
        if max_concurrent is not None:
            max_concurrent = check_i64(max_concurrent, "max_concurrent")
        if spend_limit_nano is not None:
            spend_limit_nano = check_i64(spend_limit_nano, "spend_limit_nano")
        raw_secret, prefix, key_hash = generate_api_key()
        allowed_json = _json_compact(allowed_models) if allowed_models is not None else None
        now = unix_now()
        encrypted_secret = self.enc_key.encrypt(raw_secret)
        with self.db.connect() as conn, transaction(conn):
            cur = conn.execute(
                "INSERT INTO api_keys (user_id, name, key_prefix, key_hash, enabled, "
                "allowed_model_ids, rpm_limit, tpm_limit, max_concurrent, spend_limit_nano, created_at) "
                "VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)",
                (
                    user_id, clean_name, prefix, key_hash, allowed_json,
                    rpm_limit, tpm_limit, max_concurrent, spend_limit_nano, now,
                ),
            )
            key_id = cur.lastrowid
            # Store AES-256-GCM encrypted copy for later owner copy/reveal; lookup still uses key_hash.
            conn.execute(
                "INSERT INTO api_key_secrets (api_key_id, secret_enc, created_at) VALUES (?, ?, ?)",
                (key_id, sqlite3.Binary(encrypted_secret), now),
            )
            self._bump_catalog_version_tx(conn, now)
        meta = {
            "id": key_id,
            "user_id": user_id,
            "name": clean_name,
            "key_prefix": prefix,
            "enabled": True,
            "expires_at": None,
            "allowed_models": allowed_models,
            "rpm_limit": rpm_limit,
            "tpm_limit": tpm_limit,
            "max_concurrent": max_concurrent,
            "spend_limit_nano": spend_limit_nano,
            "spent_nano": 0,
            "last_used_at": None,
            "created_at": now,
            "revoked_at": None,
        }
        return meta, raw_secret

    def list_user_api_keys(self, user_id: int) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT k.id, k.user_id, k.name, k.key_prefix, k.enabled, k.expires_at, "
                "k.allowed_model_ids, k.rpm_limit, k.tpm_limit, k.max_concurrent, k.spend_limit_nano, k.spent_nano, "
                "k.last_used_at, k.created_at, k.revoked_at, "
                "CASE WHEN EXISTS (SELECT 1 FROM api_key_secrets s WHERE s.api_key_id = k.id) "
                "THEN 1 ELSE 0 END AS has_secret "
                "FROM api_keys k WHERE k.user_id = ? ORDER BY k.id DESC",
                (user_id,),
            ).fetchall()
        out = []
        for r in rows:
            allowed = None
            if r["allowed_model_ids"]:
                try:
                    allowed = json.loads(r["allowed_model_ids"])
                except json.JSONDecodeError:
                    allowed = None
            out.append(
                {
                    "id": r["id"],
                    "user_id": r["user_id"],
                    "name": r["name"],
                    "key_prefix": r["key_prefix"],
                    "enabled": bool(r["enabled"]),
                    "expires_at": r["expires_at"],
                    "allowed_models": allowed,
                    "rpm_limit": r["rpm_limit"],
                    "tpm_limit": r["tpm_limit"],
                    "max_concurrent": r["max_concurrent"],
                    "spend_limit_nano": r["spend_limit_nano"],
                    "spent_nano": r["spent_nano"],
                    "last_used_at": r["last_used_at"],
                    "created_at": r["created_at"],
                    "revoked_at": r["revoked_at"],
                    "secret_stored": bool(r["has_secret"]),
                }
            )
        return out

    def revoke_api_key(self, user_id: int, key_id: int) -> None:
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            cur = conn.execute(
                "UPDATE api_keys SET enabled = 0, revoked_at = COALESCE(revoked_at, ?) "
                "WHERE id = ? AND user_id = ?",
                (now, key_id, user_id),
            )
            if cur.rowcount == 0:
                raise not_found("API key not found")
            self._bump_catalog_version_tx(conn, now)

    def pause_api_key(self, user_id: int, key_id: int) -> None:
        """Temporarily disables one of the user's API keys (resumable; sets enabled=0, not revoked)."""
        with self.db.connect() as conn, transaction(conn):
            cur = conn.execute(
                "UPDATE api_keys SET enabled = 0 WHERE id = ? AND user_id = ? AND revoked_at IS NULL",
                (key_id, user_id),
            )
            if cur.rowcount == 0:
                row = conn.execute(
                    "SELECT revoked_at FROM api_keys WHERE id = ? AND user_id = ?",
                    (key_id, user_id),
                ).fetchone()
                if row is None:
                    raise not_found("API key not found")
                raise forbidden("Revoked API keys cannot be paused; create a new key")
            self._bump_catalog_version_tx(conn, unix_now())

    def resume_api_key(self, user_id: int, key_id: int) -> None:
        """Re-enables a paused API key owned by the user (revoked keys cannot be resumed)."""
        with self.db.connect() as conn, transaction(conn):
            cur = conn.execute(
                "UPDATE api_keys SET enabled = 1 WHERE id = ? AND user_id = ? AND revoked_at IS NULL",
                (key_id, user_id),
            )
            if cur.rowcount == 0:
                row = conn.execute(
                    "SELECT revoked_at FROM api_keys WHERE id = ? AND user_id = ?",
                    (key_id, user_id),
                ).fetchone()
                if row is None:
                    raise not_found("API key not found")
                raise forbidden("Revoked API keys cannot be resumed; create a new key")
            self._bump_catalog_version_tx(conn, unix_now())

    def rename_api_key(self, user_id: int, key_id: int, new_name: str) -> None:
        """Renames one of the user's API keys (owner-only; does not change the secret)."""
        clean = (new_name or "").strip()
        if not clean:
            raise validation("key name is required")
        if len(clean) > 80:
            raise validation("key name is too long (max 80 chars)")
        with self.db.connect() as conn, transaction(conn):
            cur = conn.execute(
                "UPDATE api_keys SET name = ? WHERE id = ? AND user_id = ?",
                (clean, key_id, user_id),
            )
            if cur.rowcount == 0:
                raise not_found("API key not found")

    def attach_api_key_secret(self, user_id: int, key_id: int, raw_secret: str) -> None:
        """Enables copy-later for a legacy hash-only key by verifying and encrypting its secret.

        The user supplies the old raw secret; we verify SHA-256(raw_secret) equals the stored
        `api_keys.key_hash` before encrypting it into `api_key_secrets`. A mismatch is rejected
        without storing anything.
        """
        clean = raw_secret.strip()
        if not clean:
            raise validation("secret is required")
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT id, key_hash, revoked_at FROM api_keys WHERE id = ? AND user_id = ?",
                (key_id, user_id),
            ).fetchone()
            if row is None:
                raise not_found("API key not found")
            if row["revoked_at"] is not None:
                raise forbidden("Revoked API keys cannot be linked; create a new key")
            if sha256_hex(clean) != row["key_hash"]:
                raise validation("provided secret does not match this API key")
            encrypted = self.enc_key.encrypt(clean)
        with self.db.connect() as conn, transaction(conn):
            conn.execute(
                "INSERT INTO api_key_secrets (api_key_id, secret_enc, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT(api_key_id) DO UPDATE SET secret_enc = excluded.secret_enc, "
                "created_at = excluded.created_at",
                (key_id, sqlite3.Binary(encrypted), unix_now()),
            )

    def replace_api_key_with_copyable(self, user_id: int, key_id: int) -> tuple[dict[str, Any], str]:
        """Creates a new copyable key with the same settings as a legacy key and pauses the old one."""
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            old = conn.execute(
                "SELECT id, name, rpm_limit, tpm_limit, max_concurrent, spend_limit_nano, allowed_model_ids, "
                "expires_at, revoked_at FROM api_keys WHERE id = ? AND user_id = ?",
                (key_id, user_id),
            ).fetchone()
            if old is None:
                raise not_found("API key not found")
            if old["revoked_at"] is not None:
                raise forbidden("Revoked API keys cannot be replaced; create a new key")
            raw_secret, prefix, key_hash = generate_api_key()
            encrypted_secret = self.enc_key.encrypt(raw_secret)
            cur = conn.execute(
                "INSERT INTO api_keys (user_id, name, key_prefix, key_hash, enabled, "
                "allowed_model_ids, rpm_limit, tpm_limit, max_concurrent, spend_limit_nano, expires_at, created_at) "
                "VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)",
                (
                    user_id,
                    old["name"],
                    prefix,
                    key_hash,
                    old["allowed_model_ids"],
                    old["rpm_limit"],
                    old["tpm_limit"],
                    old["max_concurrent"],
                    old["spend_limit_nano"],
                    old["expires_at"],
                    now,
                ),
            )
            new_key_id = cur.lastrowid
            conn.execute(
                "INSERT INTO api_key_secrets (api_key_id, secret_enc, created_at) VALUES (?, ?, ?)",
                (new_key_id, sqlite3.Binary(encrypted_secret), now),
            )
            # Pause the replaced legacy key so it no longer duplicates active credentials.
            conn.execute(
                "UPDATE api_keys SET enabled = 0 WHERE id = ? AND user_id = ?",
                (key_id, user_id),
            )
        allowed = None
        if old["allowed_model_ids"]:
            try:
                allowed = json.loads(old["allowed_model_ids"])
            except json.JSONDecodeError:
                allowed = None
        meta = {
            "id": new_key_id,
            "user_id": user_id,
            "name": old["name"],
            "key_prefix": prefix,
            "enabled": True,
            "expires_at": None,
            "allowed_models": allowed,
            "rpm_limit": old["rpm_limit"],
            "tpm_limit": old["tpm_limit"],
            "max_concurrent": old["max_concurrent"],
            "spend_limit_nano": old["spend_limit_nano"],
            "spent_nano": 0,
            "last_used_at": None,
            "created_at": now,
            "revoked_at": None,
            "secret_stored": True,
        }
        return meta, raw_secret

    def reveal_api_key(self, user_id: int, key_id: int) -> str:
        """Returns the raw secret of an API key owned by `user_id` (decrypted from encrypted storage).

        Owner-only: caller must be authenticated as the key's user. Legacy rows without
        `api_key_secrets` cannot be revealed; revoked keys return 403.
        """
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT k.id, k.enabled, k.revoked_at, s.secret_enc "
                "FROM api_keys k LEFT JOIN api_key_secrets s ON s.api_key_id = k.id "
                "WHERE k.id = ? AND k.user_id = ?",
                (key_id, user_id),
            ).fetchone()
        if row is None:
            raise not_found("API key not found")
        if row["revoked_at"] is not None:
            raise forbidden("API key has been revoked; create a new key to copy")
        if row["secret_enc"] is None:
            raise not_found(
                "This key was created before copy-later storage existed; create a new key to copy it later"
            )
        try:
            return self.enc_key.decrypt(bytes(row["secret_enc"]))
        except Exception as exc:
            raise validation("unable to decrypt API key secret") from exc

    def delete_user_api_key(self, user_id: int, key_id: int) -> None:
        """Permanently deletes one of the user's API keys (cascades encrypted secret/affinity)."""
        with self.db.connect() as conn, transaction(conn):
            cur = conn.execute(
                "DELETE FROM api_keys WHERE id = ? AND user_id = ?", (key_id, user_id)
            )
            if cur.rowcount == 0:
                raise not_found("API key not found")

    # ── Providers & provider models ─────────────────────────────────────────

    @staticmethod
    def _map_provider_row(row: sqlite3.Row, include_headers: bool = False) -> dict[str, Any]:
        out = {
            "id": row["id"],
            "name": row["name"],
            "slug": row["slug"],
            "base_url": row["base_url"],
            "kind": row["kind"],
            "enabled": bool(row["enabled"]),
            "timeout_ms": row["timeout_ms"],
            "stream_usage": bool(row["stream_usage"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        if include_headers:
            hdrs = None
            if row["extra_headers"]:
                try:
                    hdrs = json.loads(row["extra_headers"])
                except json.JSONDecodeError:
                    hdrs = None
            out["extra_headers"] = hdrs
        return out

    def create_provider(
        self,
        actor_staff_id: int,
        name: str,
        slug: str,
        base_url: str,
        api_key: str,
        timeout_ms: int = 180_000,
        stream_usage: bool = True,
        enabled: bool = True,
    ) -> dict[str, Any]:
        clean_slug = slug.strip().lower()
        clean_name = name.strip()
        if not clean_slug or not clean_name:
            raise validation("provider name and slug are required")
        try:
            clean_url = validate_provider_base_url(base_url)
        except ValueError as exc:
            raise validation(str(exc)) from exc
        timeout_ms = max(int(timeout_ms), 1000)
        encrypted = self.enc_key.encrypt(api_key.strip())
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            try:
                cur = conn.execute(
                    "INSERT INTO providers (name, slug, base_url, api_key_enc, kind, enabled, "
                    "timeout_ms, stream_usage, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 'openai', ?, ?, ?, ?, ?)",
                    (
                        clean_name,
                        clean_slug,
                        clean_url,
                        sqlite3.Binary(encrypted),
                        1 if enabled else 0,
                        timeout_ms,
                        1 if stream_usage else 0,
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise conflict("provider slug is already in use") from exc
            provider_id = cur.lastrowid
            self._bump_catalog_version_tx(conn, now)
            self._insert_audit_tx(
                conn,
                actor_staff_id,
                "provider.create",
                "provider",
                str(provider_id),
                _json_compact({"slug": clean_slug, "base_url": clean_url}),
                None,
                now,
            )
        return {
            "id": provider_id,
            "name": clean_name,
            "slug": clean_slug,
            "base_url": clean_url,
            "kind": "openai",
            "enabled": bool(enabled),
            "timeout_ms": timeout_ms,
            "stream_usage": bool(stream_usage),
            "created_at": now,
            "updated_at": now,
        }

    def list_providers(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT p.id, p.name, p.slug, p.base_url, p.kind, p.enabled, p.timeout_ms, "
                "p.stream_usage, p.extra_headers, p.created_at, p.updated_at, "
                "h.alive AS health_alive, h.last_status AS health_status, h.latency_ms AS health_latency_ms, "
                "h.message AS health_message, h.checked_at AS health_checked_at "
                "FROM providers p LEFT JOIN provider_health h ON h.provider_id = p.id ORDER BY p.id ASC"
            ).fetchall()
        out = []
        for r in rows:
            rec = self._map_provider_row(r)
            rec["health"] = (
                {
                    "alive": bool(r["health_alive"]),
                    "status": r["health_status"],
                    "latency_ms": r["health_latency_ms"],
                    "message": r["health_message"],
                    "checked_at": r["health_checked_at"],
                }
                if r["health_checked_at"] is not None
                else None
            )
            out.append(rec)
        return out

    def get_provider_with_secret(self, provider_id: int) -> tuple[dict[str, Any], str]:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT id, name, slug, base_url, api_key_enc, kind, enabled, timeout_ms, "
                "stream_usage, extra_headers, created_at, updated_at FROM providers WHERE id = ?",
                (provider_id,),
            ).fetchone()
        if row is None:
            raise not_found(f"provider {provider_id} not found")
        blob = bytes(row["api_key_enc"])
        secret = self.enc_key.decrypt(blob)
        return self._map_provider_row(row, include_headers=True), secret

    def upsert_provider_model_manual(
        self,
        actor_staff_id: int,
        provider_id: int,
        upstream_model_id: str,
        cost: dict[str, int],
        context_length: int | None,
        max_output_tokens: int | None,
        enabled: bool = True,
    ) -> int:
        clean_id = upstream_model_id.strip()
        if not clean_id:
            raise validation("upstream_model_id is required")
        cost = normalise_rates(cost)
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            if conn.execute("SELECT id FROM providers WHERE id = ?", (provider_id,)).fetchone() is None:
                raise not_found(f"provider {provider_id} not found")
            conn.execute(
                "INSERT INTO provider_models (provider_id, upstream_model_id, enabled, "
                "context_length, max_output_tokens, cost_input_nano, cost_output_nano, "
                "cost_cached_input_nano, cost_cache_write_nano, cost_source, cost_effective_from) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'manual', ?) "
                "ON CONFLICT(provider_id, upstream_model_id) DO UPDATE SET "
                "enabled = excluded.enabled, "
                "context_length = COALESCE(excluded.context_length, provider_models.context_length), "
                "max_output_tokens = COALESCE(excluded.max_output_tokens, provider_models.max_output_tokens), "
                "cost_input_nano = excluded.cost_input_nano, "
                "cost_output_nano = excluded.cost_output_nano, "
                "cost_cached_input_nano = excluded.cost_cached_input_nano, "
                "cost_cache_write_nano = excluded.cost_cache_write_nano, "
                "cost_source = 'manual', cost_effective_from = excluded.cost_effective_from",
                (
                    provider_id,
                    clean_id,
                    1 if enabled else 0,
                    context_length,
                    max_output_tokens,
                    cost["input_nano"],
                    cost["output_nano"],
                    cost["cached_input_nano"],
                    cost["cache_write_nano"],
                    now,
                ),
            )
            pm_id = conn.execute(
                "SELECT id FROM provider_models WHERE provider_id = ? AND upstream_model_id = ?",
                (provider_id, clean_id),
            ).fetchone()["id"]
            self._auto_link_matching_targets_tx(conn, now)
            self._recompute_auto_markup_prices_tx(conn, actor_staff_id, now)
            self._bump_catalog_version_tx(conn, now)
        return pm_id

    def list_provider_models(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT pm.id, pm.provider_id, p.slug AS provider_slug, p.name AS provider_name, "
                "pm.upstream_model_id, pm.enabled, pm.context_length, pm.max_output_tokens, "
                "pm.cost_input_nano, pm.cost_output_nano, pm.cost_cached_input_nano, "
                "pm.cost_cache_write_nano, pm.cost_source, pm.cost_synced_at, pm.cost_effective_from "
                "FROM provider_models pm JOIN providers p ON p.id = pm.provider_id "
                "ORDER BY p.slug ASC, pm.upstream_model_id ASC"
            ).fetchall()
        return [
            {
                "id": r["id"],
                "provider_id": r["provider_id"],
                "provider_slug": r["provider_slug"],
                "provider_name": r["provider_name"],
                "upstream_model_id": r["upstream_model_id"],
                "enabled": bool(r["enabled"]),
                "context_length": r["context_length"],
                "max_output_tokens": r["max_output_tokens"],
                "cost": rates_dict(
                    r["cost_input_nano"],
                    r["cost_output_nano"],
                    r["cost_cached_input_nano"],
                    r["cost_cache_write_nano"],
                ),
                "cost_source": r["cost_source"],
                "cost_synced_at": r["cost_synced_at"],
                "cost_effective_from": r["cost_effective_from"],
            }
            for r in rows
        ]

    # ── Public catalog, targets, manual prices & auto-markup ────────────────

    @staticmethod
    def _normalise_fixed_overrides(overrides: dict[str, Any] | None) -> dict[str, int | None]:
        src = overrides or {}
        out: dict[str, int | None] = {}
        for key in (
            "input_nano",
            "output_nano",
            "cached_input_nano",
            "cache_write_nano",
        ):
            val = src.get(key)
            if val is not None:
                val = check_i64(val, f"fixed_markup_{key}")
            out[key] = val
        return out

    @staticmethod
    def _auto_link_matching_targets_tx(
        conn: sqlite3.Connection, now: int, only_model_id: int | None = None
    ) -> int:
        """Auto-links public models without any target to enabled upstream models with the same ID.

        Public model slug ``deepseek-ai/DeepSeek-V4.1-Flash-1214`` automatically attaches to the
        synced provider model ``deepseek-ai/DeepSeek-V4.1-Flash-1214`` at weight 100 when no target
        exists yet. This keeps the common "create model with upstream ID" flow priced and live on
        ``/v1/models`` immediately; admins can still edit/remove targets afterward.
        """
        if only_model_id is not None:
            models = conn.execute(
                "SELECT id, slug FROM models WHERE id = ?", (only_model_id,)
            ).fetchall()
        else:
            models = conn.execute(
                "SELECT m.id, m.slug FROM models m WHERE m.enabled = 1 "
                "AND NOT EXISTS (SELECT 1 FROM model_targets mt WHERE mt.model_id = m.id)"
            ).fetchall()
        linked = 0
        for m in models:
            pms = conn.execute(
                "SELECT pm.id FROM provider_models pm JOIN providers p ON p.id = pm.provider_id "
                "WHERE pm.enabled = 1 AND p.enabled = 1 "
                "AND lower(pm.upstream_model_id) = lower(?)",
                (m["slug"],),
            ).fetchall()
            for pm in pms:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO model_targets (model_id, provider_model_id, weight, priority, "
                    "enabled, created_at) VALUES (?, ?, 100, 0, 1, ?)",
                    (m["id"], pm["id"], now),
                )
                linked += cur.rowcount
        return linked

    @staticmethod
    def _set_model_branding_tx(
        conn: sqlite3.Connection,
        model_id: int,
        logo_url: str | None,
        vendor_name: str | None,
        now: int,
    ) -> None:
        """Stores optional per-model icon URL and vendor display label."""
        clean_logo = (logo_url or "").strip()
        clean_vendor = (vendor_name or "").strip()
        if len(clean_logo) > 500_000:
            raise validation("model logo_url is too large")
        if len(clean_vendor) > 64:
            raise validation("vendor_name is too long (max 64 chars)")
        if not clean_logo and not clean_vendor:
            conn.execute("DELETE FROM model_branding WHERE model_id = ?", (model_id,))
            return
        conn.execute(
            "INSERT INTO model_branding (model_id, logo_url, vendor_name, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(model_id) DO UPDATE SET logo_url = excluded.logo_url, "
            "vendor_name = excluded.vendor_name, updated_at = excluded.updated_at",
            (model_id, clean_logo or None, clean_vendor or None, now),
        )

    @staticmethod
    def _set_model_access_tx(
        conn: sqlite3.Connection,
        model_id: int,
        visibility: str,
        allowed_user_ids: list[int] | None,
        now: int,
    ) -> None:
        """Sets a model's visibility (`public`/`restricted`) and restricted-user allowlist."""
        vis = (visibility or "public").strip().lower()
        if vis not in ("public", "restricted"):
            raise validation("visibility must be 'public' or 'restricted'")
        ids: list[int] = []
        for raw in allowed_user_ids or []:
            try:
                uid = int(raw)
            except (TypeError, ValueError) as exc:
                raise validation("allowed_user_ids must contain integer user IDs") from exc
            if uid <= 0:
                raise validation("allowed_user_ids must contain integer user IDs")
            if uid not in ids:
                ids.append(uid)
        if ids:
            placeholders = ",".join("?" for _ in ids)
            found = {
                r["id"]
                for r in conn.execute(
                    f"SELECT id FROM users WHERE id IN ({placeholders})", tuple(ids)
                ).fetchall()
            }
            missing = [str(uid) for uid in ids if uid not in found]
            if missing:
                raise validation("unknown user IDs: " + ", ".join(missing))
        conn.execute(
            "INSERT INTO model_visibility (model_id, visibility, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(model_id) DO UPDATE SET visibility = excluded.visibility, updated_at = excluded.updated_at",
            (model_id, vis, now),
        )
        conn.execute("DELETE FROM model_access WHERE model_id = ?", (model_id,))
        for uid in ids:
            conn.execute(
                "INSERT OR IGNORE INTO model_access (model_id, user_id, created_at) VALUES (?, ?, ?)",
                (model_id, uid, now),
            )

    def create_public_model(
        self,
        actor_staff_id: int,
        slug: str,
        display_name: str,
        description: str | None,
        context_length: int | None,
        max_output_tokens: int | None,
        capabilities: dict[str, Any] | None,
        initial_sell_rates: dict[str, int] | None,
        auto_markup_enabled: bool,
        markup_bps: int | None,
        fixed_markup: dict[str, Any] | None,
        auto_price_basis: str,
        enabled: bool,
        sort_order: int,
        percentage_markup_enabled: bool = True,
        fixed_markup_enabled: bool = True,
        visibility: str = "public",
        allowed_user_ids: list[int] | None = None,
        logo_url: str | None = None,
        vendor_name: str | None = None,
    ) -> int:
        clean_slug = validate_model_slug(slug)
        clean_name = display_name.strip()
        if not clean_name:
            raise validation("model slug and display_name are required")
        if markup_bps is not None and int(markup_bps) < 0:
            raise validation("markup_bps cannot be negative")
        if auto_price_basis not in ("max", "weighted"):
            auto_price_basis = "max"
        fixed = self._normalise_fixed_overrides(fixed_markup)
        caps_json = _json_compact(capabilities or {})
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            if conn.execute("SELECT id FROM models WHERE slug = ?", (clean_slug,)).fetchone() is not None:
                raise conflict("model slug is already in use")
            cur = conn.execute(
                "INSERT INTO models (slug, display_name, description, context_length, max_output_tokens, "
                "capabilities, auto_markup_enabled, markup_bps, fixed_markup_input_nano, "
                "fixed_markup_output_nano, fixed_markup_cached_input_nano, fixed_markup_cache_write_nano, "
                "auto_price_basis, enabled, sort_order, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    clean_slug,
                    clean_name,
                    description,
                    context_length,
                    max_output_tokens,
                    caps_json,
                    1 if auto_markup_enabled else 0,
                    markup_bps,
                    fixed["input_nano"],
                    fixed["output_nano"],
                    fixed["cached_input_nano"],
                    fixed["cache_write_nano"],
                    auto_price_basis,
                    1 if enabled else 0,
                    int(sort_order),
                    now,
                    now,
                ),
            )
            model_id = cur.lastrowid
            conn.execute(
                "INSERT INTO model_markup_toggles (model_id, percentage_enabled, fixed_enabled) "
                "VALUES (?, ?, ?) ON CONFLICT(model_id) DO UPDATE SET "
                "percentage_enabled = excluded.percentage_enabled, fixed_enabled = excluded.fixed_enabled",
                (model_id, 1 if percentage_markup_enabled else 0, 1 if fixed_markup_enabled else 0),
            )
            if initial_sell_rates is not None:
                sell = normalise_rates(initial_sell_rates)
                conn.execute(
                    "INSERT INTO model_prices (model_id, input_nano, output_nano, cached_input_nano, "
                    "cache_write_nano, source, markup_bps, effective_from, created_by, created_at) "
                    "VALUES (?, ?, ?, ?, ?, 'manual', NULL, ?, ?, ?)",
                    (
                        model_id,
                        sell["input_nano"],
                        sell["output_nano"],
                        sell["cached_input_nano"],
                        sell["cache_write_nano"],
                        now,
                        actor_staff_id,
                        now,
                    ),
                )
            self._set_model_access_tx(conn, model_id, visibility, allowed_user_ids, now)
            self._set_model_branding_tx(conn, model_id, logo_url, vendor_name, now)
            self._auto_link_matching_targets_tx(conn, now, model_id)
            if auto_markup_enabled and initial_sell_rates is None:
                self._recompute_auto_markup_prices_tx(conn, actor_staff_id, now)
            self._bump_catalog_version_tx(conn, now)
            self._insert_audit_tx(
                conn,
                actor_staff_id,
                "model.create",
                "model",
                str(model_id),
                _json_compact(
                    {
                        "slug": clean_slug,
                        "auto_markup_enabled": auto_markup_enabled,
                        "markup_bps": markup_bps,
                        "fixed_markup": fixed,
                        "auto_price_basis": auto_price_basis,
                        "visibility": visibility,
                        "allowed_user_ids": allowed_user_ids or [],
                        "logo_url": logo_url or "",
                        "vendor_name": vendor_name or "",
                    }
                ),
                None,
                now,
            )
        return model_id

    def configure_model_auto_markup(
        self,
        actor_staff_id: int,
        model_id: int,
        auto_markup_enabled: bool,
        markup_bps: int | None,
        fixed_markup: dict[str, Any] | None,
        basis: str,
        percentage_markup_enabled: bool | None = None,
        fixed_markup_enabled: bool | None = None,
    ) -> dict[str, Any]:
        if markup_bps is not None and int(markup_bps) < 0:
            raise validation("markup_bps cannot be negative")
        if basis not in ("max", "weighted"):
            basis = "max"
        fixed = self._normalise_fixed_overrides(fixed_markup)
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            cur = conn.execute(
                "UPDATE models SET auto_markup_enabled = ?, markup_bps = ?, "
                "fixed_markup_input_nano = ?, fixed_markup_output_nano = ?, "
                "fixed_markup_cached_input_nano = ?, fixed_markup_cache_write_nano = ?, "
                "auto_price_basis = ?, updated_at = ? WHERE id = ?",
                (
                    1 if auto_markup_enabled else 0,
                    markup_bps,
                    fixed["input_nano"],
                    fixed["output_nano"],
                    fixed["cached_input_nano"],
                    fixed["cache_write_nano"],
                    basis,
                    now,
                    model_id,
                ),
            )
            if cur.rowcount == 0:
                raise not_found(f"model {model_id} not found")
            if percentage_markup_enabled is not None or fixed_markup_enabled is not None:
                existing_t = conn.execute(
                    "SELECT percentage_enabled, fixed_enabled FROM model_markup_toggles WHERE model_id = ?",
                    (model_id,),
                ).fetchone()
                cur_pct = bool(existing_t["percentage_enabled"]) if existing_t else True
                cur_fixed = bool(existing_t["fixed_enabled"]) if existing_t else True
                new_pct = percentage_markup_enabled if percentage_markup_enabled is not None else cur_pct
                new_fixed = fixed_markup_enabled if fixed_markup_enabled is not None else cur_fixed
                conn.execute(
                    "INSERT INTO model_markup_toggles (model_id, percentage_enabled, fixed_enabled) "
                    "VALUES (?, ?, ?) ON CONFLICT(model_id) DO UPDATE SET "
                    "percentage_enabled = excluded.percentage_enabled, fixed_enabled = excluded.fixed_enabled",
                    (model_id, 1 if new_pct else 0, 1 if new_fixed else 0),
                )
            if auto_markup_enabled:
                report = self._recompute_auto_markup_prices_tx(conn, actor_staff_id, now)
            else:
                report = {"models_checked": 0, "models_repriced": 0, "models_unchanged": 0, "warnings": []}
            self._bump_catalog_version_tx(conn, now)
            self._insert_audit_tx(
                conn,
                actor_staff_id,
                "model.auto_markup_config",
                "model",
                str(model_id),
                _json_compact(
                    {
                        "auto_markup_enabled": auto_markup_enabled,
                        "markup_bps": markup_bps,
                        "fixed_markup": fixed,
                        "auto_price_basis": basis,
                        "models_repriced": report["models_repriced"],
                    }
                ),
                None,
                now,
            )
        return report

    def set_model_manual_price(
        self,
        actor_staff_id: int,
        model_id: int,
        sell: dict[str, int],
        disable_auto_markup: bool,
    ) -> None:
        sell = normalise_rates(sell)
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            if conn.execute("SELECT id FROM models WHERE id = ?", (model_id,)).fetchone() is None:
                raise not_found(f"model {model_id} not found")
            if disable_auto_markup:
                conn.execute(
                    "UPDATE models SET auto_markup_enabled = 0, updated_at = ? WHERE id = ?",
                    (now, model_id),
                )
            conn.execute(
                "INSERT INTO model_prices (model_id, input_nano, output_nano, cached_input_nano, "
                "cache_write_nano, source, markup_bps, effective_from, created_by, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'manual', NULL, ?, ?, ?)",
                (
                    model_id,
                    sell["input_nano"],
                    sell["output_nano"],
                    sell["cached_input_nano"],
                    sell["cache_write_nano"],
                    now,
                    actor_staff_id,
                    now,
                ),
            )
            self._bump_catalog_version_tx(conn, now)
            self._insert_audit_tx(
                conn,
                actor_staff_id,
                "model.set_price",
                "model",
                str(model_id),
                _json_compact(sell),
                None,
                now,
            )

    def upsert_model_target(
        self,
        actor_staff_id: int,
        model_id: int,
        provider_model_id: int,
        weight: int,
        priority: int,
        enabled: bool = True,
    ) -> None:
        if weight < 0 or weight > 100:
            raise validation("target weight must be between 0 and 100")
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            if conn.execute("SELECT id FROM models WHERE id = ?", (model_id,)).fetchone() is None:
                raise not_found(f"model {model_id} not found")
            if conn.execute(
                "SELECT id FROM provider_models WHERE id = ?", (provider_model_id,)
            ).fetchone() is None:
                raise not_found(f"provider model {provider_model_id} not found")
            conn.execute(
                "INSERT INTO model_targets (model_id, provider_model_id, weight, priority, enabled, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(model_id, provider_model_id) DO UPDATE SET "
                "weight = excluded.weight, priority = excluded.priority, enabled = excluded.enabled",
                (model_id, provider_model_id, weight, priority, 1 if enabled else 0, now),
            )
            self._recompute_auto_markup_prices_tx(conn, actor_staff_id, now)
            self._bump_catalog_version_tx(conn, now)

    def list_model_targets(self, model_id: int) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT mt.id, mt.model_id, mt.provider_model_id, pm.provider_id, "
                "p.name AS provider_name, pm.upstream_model_id, mt.weight, mt.priority, mt.enabled, "
                "pm.cost_input_nano, pm.cost_output_nano, pm.cost_cached_input_nano, pm.cost_cache_write_nano "
                "FROM model_targets mt JOIN provider_models pm ON pm.id = mt.provider_model_id "
                "JOIN providers p ON p.id = pm.provider_id WHERE mt.model_id = ? "
                "ORDER BY mt.priority DESC, mt.weight DESC, mt.id ASC",
                (model_id,),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "model_id": r["model_id"],
                "provider_model_id": r["provider_model_id"],
                "provider_id": r["provider_id"],
                "provider_name": r["provider_name"],
                "upstream_model_id": r["upstream_model_id"],
                "weight": max(r["weight"], 0),
                "priority": r["priority"],
                "enabled": bool(r["enabled"]),
                "cost": rates_dict(
                    r["cost_input_nano"],
                    r["cost_output_nano"],
                    r["cost_cached_input_nano"],
                    r["cost_cache_write_nano"],
                ),
            }
            for r in rows
        ]

    def list_public_models_admin(self) -> list[dict[str, Any]]:
        now = unix_now()
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT m.id, m.slug, m.display_name, m.description, m.context_length, m.max_output_tokens, "
                "m.capabilities, m.auto_markup_enabled, m.markup_bps, m.fixed_markup_input_nano, "
                "m.fixed_markup_output_nano, m.fixed_markup_cached_input_nano, m.fixed_markup_cache_write_nano, "
                "m.auto_price_basis, m.enabled, m.sort_order, m.created_at, "
                "COALESCE(v.visibility, 'public') AS visibility, "
                "COALESCE(t.percentage_enabled, 1) AS percentage_enabled, "
                "COALESCE(t.fixed_enabled, 1) AS fixed_enabled, "
                "b.logo_url AS model_logo_url, b.vendor_name AS model_vendor_name "
                "FROM models m LEFT JOIN model_markup_toggles t ON t.model_id = m.id "
                "LEFT JOIN model_visibility v ON v.model_id = m.id "
                "LEFT JOIN model_branding b ON b.model_id = m.id "
                "ORDER BY m.sort_order ASC, m.id ASC"
            ).fetchall()
            out = []
            for r in rows:
                model_id = r["id"]
                pr = conn.execute(
                    "SELECT input_nano, output_nano, cached_input_nano, cache_write_nano, source, "
                    "markup_bps, fixed_input_nano, fixed_output_nano, fixed_cached_input_nano, "
                    "fixed_cache_write_nano FROM model_prices WHERE model_id = ? AND effective_from <= ? "
                    "ORDER BY effective_from DESC, id DESC LIMIT 1",
                    (model_id, now),
                ).fetchone()
                if pr is not None:
                    sell = rates_dict(
                        pr["input_nano"],
                        pr["output_nano"],
                        pr["cached_input_nano"],
                        pr["cache_write_nano"],
                    )
                    source = pr["source"]
                    applied_bps = pr["markup_bps"]
                    fixed_vals = (
                        pr["fixed_input_nano"],
                        pr["fixed_output_nano"],
                        pr["fixed_cached_input_nano"],
                        pr["fixed_cache_write_nano"],
                    )
                    if any(v is not None for v in fixed_vals):
                        applied_fixed = rates_dict(*[v or 0 for v in fixed_vals])
                    else:
                        applied_fixed = None
                else:
                    sell = zero_rates()
                    source = "none"
                    applied_bps = None
                    applied_fixed = None
                allowed_rows = conn.execute(
                    "SELECT user_id FROM model_access WHERE model_id = ? ORDER BY user_id",
                    (model_id,),
                ).fetchall()
                allowed_user_ids = [r["user_id"] for r in allowed_rows]
                targets = self.list_model_targets(model_id)
                has_warning = any(
                    t["enabled"]
                    and t["weight"] > 0
                    and (
                        sell["input_nano"] < t["cost"]["input_nano"]
                        or sell["output_nano"] < t["cost"]["output_nano"]
                        or sell["cached_input_nano"] < t["cost"]["cached_input_nano"]
                        or sell["cache_write_nano"] < t["cost"]["cache_write_nano"]
                    )
                    for t in targets
                )
                out.append(
                    {
                        "id": model_id,
                        "slug": r["slug"],
                        "display_name": r["display_name"],
                        "description": r["description"],
                        "context_length": r["context_length"],
                        "max_output_tokens": r["max_output_tokens"],
                        "capabilities_json": r["capabilities"],
                        "auto_markup_enabled": bool(r["auto_markup_enabled"]),
                        "markup_bps": r["markup_bps"],
                        "fixed_markup": {
                            "input_nano": r["fixed_markup_input_nano"],
                            "output_nano": r["fixed_markup_output_nano"],
                            "cached_input_nano": r["fixed_markup_cached_input_nano"],
                            "cache_write_nano": r["fixed_markup_cache_write_nano"],
                        },
                        "auto_price_basis": r["auto_price_basis"]
                        if r["auto_price_basis"] in ("max", "weighted")
                        else "max",
                        "enabled": bool(r["enabled"]),
                        "sort_order": r["sort_order"],
                        "current_sell": sell,
                        "price_source": source,
                        "applied_markup_bps": applied_bps,
                        "applied_fixed_nano": applied_fixed,
                        "has_margin_warning": has_warning,
                        "created_at": r["created_at"],
                        "percentage_markup_enabled": bool(r["percentage_enabled"]),
                        "fixed_markup_enabled": bool(r["fixed_enabled"]),
                        "visibility": r["visibility"] if r["visibility"] in ("public", "restricted") else "public",
                        "allowed_user_ids": allowed_user_ids,
                        "is_restricted": r["visibility"] == "restricted",
                        "logo_url": r["model_logo_url"] or "",
                        "vendor_name": r["model_vendor_name"] or "",
                    }
                )
        return out

    def sync_provider_models_and_reprice(
        self,
        provider_id: int,
        upstream_models: list[dict[str, Any]],
        force_overwrite_manual: bool = False,
        actor_staff_id: int | None = None,
    ) -> dict[str, Any]:
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            prov = conn.execute("SELECT slug FROM providers WHERE id = ?", (provider_id,)).fetchone()
            if prov is None:
                raise not_found(f"provider {provider_id} not found")
            provider_slug = prov["slug"]
            created_or_updated = 0
            costs_synced = 0
            manual_preserved = 0
            any_changed = False

            for um in upstream_models:
                upstream_id = um["upstream_model_id"]
                reported = um.get("reported_cost")
                reported_rates = normalise_rates(reported) if reported is not None else None
                ctx = um.get("context_length")
                max_out = um.get("max_output_tokens")
                existing = conn.execute(
                    "SELECT id, cost_source, cost_input_nano, cost_output_nano, "
                    "cost_cached_input_nano, cost_cache_write_nano FROM provider_models "
                    "WHERE provider_id = ? AND upstream_model_id = ?",
                    (provider_id, upstream_id),
                ).fetchone()
                if existing is None:
                    if reported_rates is not None:
                        rates = reported_rates
                        source = "synced"
                        synced_at = now
                        costs_synced += 1
                        any_changed = True
                    else:
                        rates = zero_rates()
                        source = "synced"
                        synced_at = None
                    conn.execute(
                        "INSERT INTO provider_models (provider_id, upstream_model_id, enabled, "
                        "context_length, max_output_tokens, cost_input_nano, cost_output_nano, "
                        "cost_cached_input_nano, cost_cache_write_nano, cost_source, cost_synced_at, "
                        "cost_effective_from) VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            provider_id,
                            upstream_id,
                            ctx,
                            max_out,
                            rates["input_nano"],
                            rates["output_nano"],
                            rates["cached_input_nano"],
                            rates["cache_write_nano"],
                            source,
                            synced_at,
                            now,
                        ),
                    )
                    created_or_updated += 1
                else:
                    pm_id = existing["id"]
                    cost_source = existing["cost_source"]
                    old_rates = rates_dict(
                        existing["cost_input_nano"],
                        existing["cost_output_nano"],
                        existing["cost_cached_input_nano"],
                        existing["cost_cache_write_nano"],
                    )
                    if reported_rates is not None:
                        if cost_source == "manual" and not force_overwrite_manual:
                            manual_preserved += 1
                            conn.execute(
                                "UPDATE provider_models SET context_length = COALESCE(?, context_length), "
                                "max_output_tokens = COALESCE(?, max_output_tokens) WHERE id = ?",
                                (ctx, max_out, pm_id),
                            )
                        else:
                            changed = reported_rates != old_rates
                            if changed:
                                any_changed = True
                            conn.execute(
                                "UPDATE provider_models SET context_length = COALESCE(?, context_length), "
                                "max_output_tokens = COALESCE(?, max_output_tokens), "
                                "cost_input_nano = ?, cost_output_nano = ?, cost_cached_input_nano = ?, "
                                "cost_cache_write_nano = ?, cost_source = 'synced', cost_synced_at = ?, "
                                "cost_effective_from = CASE WHEN (? != cost_input_nano OR ? != cost_output_nano "
                                "OR ? != cost_cached_input_nano OR ? != cost_cache_write_nano) THEN ? "
                                "ELSE cost_effective_from END WHERE id = ?",
                                (
                                    ctx,
                                    max_out,
                                    reported_rates["input_nano"],
                                    reported_rates["output_nano"],
                                    reported_rates["cached_input_nano"],
                                    reported_rates["cache_write_nano"],
                                    now,
                                    reported_rates["input_nano"],
                                    reported_rates["output_nano"],
                                    reported_rates["cached_input_nano"],
                                    reported_rates["cache_write_nano"],
                                    now,
                                    pm_id,
                                ),
                            )
                            costs_synced += 1
                            created_or_updated += 1
                    else:
                        conn.execute(
                            "UPDATE provider_models SET context_length = COALESCE(?, context_length), "
                            "max_output_tokens = COALESCE(?, max_output_tokens) WHERE id = ?",
                            (ctx, max_out, pm_id),
                        )
            self._auto_link_matching_targets_tx(conn, now)
            reprice = self._recompute_auto_markup_prices_tx(conn, actor_staff_id, now)
            if any_changed or reprice["models_repriced"] > 0:
                self._bump_catalog_version_tx(conn, now)
            if actor_staff_id is not None:
                self._insert_audit_tx(
                    conn,
                    actor_staff_id,
                    "provider.price_sync",
                    "provider",
                    str(provider_id),
                    _json_compact(
                        {
                            "provider_slug": provider_slug,
                            "upstream_models_seen": len(upstream_models),
                            "costs_synced": costs_synced,
                            "manual_costs_preserved": manual_preserved,
                            "models_repriced": reprice["models_repriced"],
                        }
                    ),
                    None,
                    now,
                )
        return {
            "provider_id": provider_id,
            "provider_slug": provider_slug,
            "upstream_models_seen": len(upstream_models),
            "provider_models_created_or_updated": created_or_updated,
            "costs_synced": costs_synced,
            "manual_costs_preserved": manual_preserved,
            "reprice": reprice,
        }

    def recompute_auto_markup_prices(self, actor_staff_id: int | None = None) -> dict[str, Any]:
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            report = self._recompute_auto_markup_prices_tx(conn, actor_staff_id, now)
            if report["models_repriced"] > 0:
                self._bump_catalog_version_tx(conn, now)
        return report

    def _recompute_auto_markup_prices_tx(
        self, conn: sqlite3.Connection, actor_staff_id: int | None, now: int
    ) -> dict[str, Any]:
        keys = (
            "default_markup_bps",
            "default_fixed_input_nano",
            "default_fixed_output_nano",
            "default_fixed_cached_input_nano",
            "default_fixed_cache_write_nano",
            "percentage_markup_enabled",
            "fixed_markup_enabled",
        )
        rows = conn.execute(
            f"SELECT key, value FROM settings WHERE key IN ({','.join('?' for _ in keys)})", keys
        ).fetchall()
        smap = {r["key"]: r["value"] for r in rows}

        def s_i64(k: str, default: int) -> int:
            try:
                return max(int(str(smap.get(k, default)).strip()), 0)
            except (ValueError, TypeError):
                return default

        def s_bool(k: str, default: bool) -> bool:
            raw = str(smap.get(k, "true" if default else "false")).strip().lower()
            return raw in ("true", "1", "yes", "on")

        global_pct_enabled = s_bool("percentage_markup_enabled", True)
        global_fixed_enabled = s_bool("fixed_markup_enabled", True)
        default_bps = s_i64("default_markup_bps", 5000)
        default_fixed = {
            "input_nano": s_i64("default_fixed_input_nano", 0),
            "output_nano": s_i64("default_fixed_output_nano", 0),
            "cached_input_nano": s_i64("default_fixed_cached_input_nano", 0),
            "cache_write_nano": s_i64("default_fixed_cache_write_nano", 0),
        }
        models = conn.execute(
            "SELECT m.id, m.slug, m.markup_bps, m.fixed_markup_input_nano, m.fixed_markup_output_nano, "
            "m.fixed_markup_cached_input_nano, m.fixed_markup_cache_write_nano, m.auto_price_basis, "
            "COALESCE(t.percentage_enabled, 1) AS percentage_enabled, "
            "COALESCE(t.fixed_enabled, 1) AS fixed_enabled "
            "FROM models m LEFT JOIN model_markup_toggles t ON t.model_id = m.id "
            "WHERE m.auto_markup_enabled = 1 ORDER BY m.id ASC"
        ).fetchall()
        report: dict[str, Any] = {
            "models_checked": len(models),
            "models_repriced": 0,
            "models_unchanged": 0,
            "warnings": [],
        }
        for m in models:
            model_id = m["id"]
            slug = m["slug"]
            override_bps = m["markup_bps"]
            model_pct_enabled = bool(m["percentage_enabled"])
            model_fixed_enabled = bool(m["fixed_enabled"])
            effective_bps = (
                max(override_bps if override_bps is not None else default_bps, 0)
                if (global_pct_enabled and model_pct_enabled)
                else 0
            )
            fixed = {}
            for key in ("input_nano", "output_nano", "cached_input_nano", "cache_write_nano"):
                col = f"fixed_markup_{key}"
                val = m[col]
                fixed[key] = (
                    max(val if val is not None else default_fixed[key], 0)
                    if (global_fixed_enabled and model_fixed_enabled)
                    else 0
                )
            basis = m["auto_price_basis"] if m["auto_price_basis"] in ("max", "weighted") else "max"
            target_rows = conn.execute(
                "SELECT mt.weight, pm.cost_input_nano, pm.cost_output_nano, "
                "pm.cost_cached_input_nano, pm.cost_cache_write_nano FROM model_targets mt "
                "JOIN provider_models pm ON pm.id = mt.provider_model_id "
                "JOIN providers p ON p.id = pm.provider_id WHERE mt.model_id = ? AND mt.enabled = 1 "
                "AND mt.weight > 0 AND pm.enabled = 1 AND p.enabled = 1",
                (model_id,),
            ).fetchall()
            targets = [
                {
                    "weight": max(r["weight"], 0),
                    "cost": rates_dict(
                        r["cost_input_nano"],
                        r["cost_output_nano"],
                        r["cost_cached_input_nano"],
                        r["cost_cache_write_nano"],
                    ),
                }
                for r in target_rows
            ]
            current = conn.execute(
                "SELECT input_nano, output_nano, cached_input_nano, cache_write_nano FROM model_prices "
                "WHERE model_id = ? AND effective_from <= ? ORDER BY effective_from DESC, id DESC LIMIT 1",
                (model_id, now),
            ).fetchone()
            existing_sell = (
                rates_dict(
                    current["input_nano"],
                    current["output_nano"],
                    current["cached_input_nano"],
                    current["cache_write_nano"],
                )
                if current
                else None
            )
            kind, payload = compute_auto_markup_decision(
                targets, basis, effective_bps, fixed, existing_sell, False
            )
            if kind == "updated":
                conn.execute(
                    "INSERT INTO model_prices (model_id, input_nano, output_nano, cached_input_nano, "
                    "cache_write_nano, source, markup_bps, fixed_input_nano, fixed_output_nano, "
                    "fixed_cached_input_nano, fixed_cache_write_nano, effective_from, created_by, created_at) "
                    "VALUES (?, ?, ?, ?, ?, 'auto_markup', ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        model_id,
                        payload["input_nano"],
                        payload["output_nano"],
                        payload["cached_input_nano"],
                        payload["cache_write_nano"],
                        effective_bps,
                        fixed["input_nano"],
                        fixed["output_nano"],
                        fixed["cached_input_nano"],
                        fixed["cache_write_nano"],
                        now,
                        actor_staff_id,
                        now,
                    ),
                )
                report["models_repriced"] += 1
            elif kind == "unchanged":
                report["models_unchanged"] += 1
            elif kind == "skipped_no_targets":
                report["warnings"].append(f"{slug}: skipped auto-markup (no active targets)")
            elif kind == "skipped_missing_upstream_cost":
                report["warnings"].append(
                    f"{slug}: skipped auto-markup (missing_upstream_cost: active targets report $0)"
                )
        return report

    # ── Usage & admin reads ─────────────────────────────────────────────────

    @staticmethod
    def _map_usage_row(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": r["id"],
            "request_id": r["request_id"],
            "user_id": r["user_id"],
            "api_key_id": r["api_key_id"],
            "source": r["source"],
            "model_slug": r["model_slug"],
            "endpoint": r["endpoint"],
            "stream": bool(r["stream"]),
            "status_code": r["status_code"],
            "input_tokens": r["input_tokens"],
            "cached_input_tokens": r["cached_input_tokens"],
            "cache_write_tokens": r["cache_write_tokens"],
            "output_tokens": r["output_tokens"],
            "reasoning_tokens": r["reasoning_tokens"],
            "total_tokens": r["total_tokens"],
            "estimated": bool(r["estimated"]),
            "charge_nano": r["charge_nano"],
            "cost_nano": r["cost_nano"],
            "margin_nano": r["margin_nano"],
            "shadow_billed": bool(r["shadow_billed"]),
            "latency_ms": r["latency_ms"],
            "affinity_status": r["affinity_status"],
            "created_at": r["created_at"],
        }

    def list_usage_events_for_user(self, user_id: int, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT id, request_id, user_id, api_key_id, source, model_slug, endpoint, stream, "
                "status_code, input_tokens, cached_input_tokens, cache_write_tokens, output_tokens, "
                "reasoning_tokens, total_tokens, estimated, charge_nano, cost_nano, margin_nano, "
                "shadow_billed, latency_ms, affinity_status, created_at FROM usage_events "
                "WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()
        return [self._map_usage_row(r) for r in rows]

    def get_user_usage_totals(self, user_id: int) -> dict[str, int]:
        """All-time usage totals for a user's dashboard cards."""
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS requests, COALESCE(SUM(input_tokens), 0) AS input_tokens, "
                "COALESCE(SUM(cached_input_tokens), 0) AS cached_input_tokens, "
                "COALESCE(SUM(output_tokens), 0) AS output_tokens, "
                "COALESCE(SUM(total_tokens), 0) AS total_tokens, "
                "COALESCE(SUM(charge_nano), 0) AS spend_nano "
                "FROM usage_events WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        return {
            "requests": int(row["requests"]),
            "input_tokens": int(row["input_tokens"]),
            "cached_input_tokens": int(row["cached_input_tokens"]),
            "output_tokens": int(row["output_tokens"]),
            "total_tokens": int(row["total_tokens"]),
            "spend_nano": int(row["spend_nano"]),
        }

    def get_user_usage_stats(self, user_id: int, range_key: str = "week") -> dict[str, Any]:
        """Time-series spend/token stats for the dashboard bar chart.

        Supported ranges: today, yesterday, week (last 7 days), month (last 30 days),
        year (last 12 months), six_months (last 6 months). Buckets are UTC: hourly for
        today/yesterday, daily for week/month, monthly for year/six_months. Every bucket is
        returned zero-filled so the chart always has stable labels.
        """
        normalized = (range_key or "week").strip().lower()
        aliases = {
            "today": "today",
            "yesterday": "yesterday",
            "week": "week",
            "7d": "week",
            "last_7_days": "week",
            "month": "month",
            "30d": "month",
            "year": "year",
            "12m": "year",
            "six_months": "six_months",
            "6m": "six_months",
            "last_6_months": "six_months",
        }
        key = aliases.get(normalized, "week")
        now = unix_now()
        now_dt = datetime.fromtimestamp(now, tz=timezone.utc)
        today_dt = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)

        buckets: list[tuple[int, str, str]] = []
        group = "day"
        if key in ("today", "yesterday"):
            group = "hour"
            base_day = today_dt if key == "today" else today_dt - timedelta(days=1)
            start_dt = base_day
            end_dt = base_day + timedelta(days=1)
            for i in range(24):
                dt = base_day + timedelta(hours=i)
                buckets.append((int(dt.timestamp()), dt.strftime("%H:00"), dt.strftime("%Y-%m-%d %H")))
            fmt = "%Y-%m-%d %H"
        elif key in ("week", "month"):
            days = 7 if key == "week" else 30
            group = "day"
            start_dt = today_dt - timedelta(days=days - 1)
            end_dt = today_dt + timedelta(days=1)
            for i in range(days):
                dt = start_dt + timedelta(days=i)
                buckets.append((int(dt.timestamp()), dt.strftime("%b %d"), dt.strftime("%Y-%m-%d")))
            fmt = "%Y-%m-%d"
        else:
            group = "month"
            months = 12 if key == "year" else 6

            def month_add(d: datetime, delta: int) -> datetime:
                total = d.year * 12 + (d.month - 1) + delta
                return d.replace(year=total // 12, month=total % 12 + 1)

            start_dt = month_add(today_dt.replace(day=1), -(months - 1))
            end_dt = month_add(today_dt.replace(day=1), 1)
            for i in range(months):
                dt = month_add(start_dt, i)
                buckets.append((int(dt.timestamp()), dt.strftime("%b %Y"), dt.strftime("%Y-%m")))
            fmt = "%Y-%m"

        start_ts = int(start_dt.timestamp())
        end_ts = int(end_dt.timestamp())
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT strftime(?, created_at, 'unixepoch') AS bucket, COUNT(*) AS requests, "
                "COALESCE(SUM(input_tokens), 0) AS input_tokens, "
                "COALESCE(SUM(cached_input_tokens), 0) AS cached_input_tokens, "
                "COALESCE(SUM(output_tokens), 0) AS output_tokens, "
                "COALESCE(SUM(total_tokens), 0) AS total_tokens, "
                "COALESCE(SUM(charge_nano), 0) AS spend_nano "
                "FROM usage_events WHERE user_id = ? AND created_at >= ? AND created_at < ? "
                "GROUP BY bucket",
                (fmt, user_id, start_ts, end_ts),
            ).fetchall()
            by_key = {r["bucket"]: r for r in rows}
            model_rows = conn.execute(
                "SELECT model_slug, COUNT(*) AS requests, COALESCE(SUM(total_tokens), 0) AS total_tokens, "
                "COALESCE(SUM(charge_nano), 0) AS spend_nano FROM usage_events "
                "WHERE user_id = ? AND created_at >= ? AND created_at < ? "
                "GROUP BY model_slug ORDER BY spend_nano DESC, total_tokens DESC",
                (user_id, start_ts, end_ts),
            ).fetchall()

        series = []
        totals = {
            "requests": 0,
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "spend_nano": 0,
        }
        for ts, label, bkey in buckets:
            r = by_key.get(bkey)
            point = {
                "start": ts,
                "label": label,
                "key": bkey,
                "requests": int(r["requests"]) if r else 0,
                "input_tokens": int(r["input_tokens"]) if r else 0,
                "cached_input_tokens": int(r["cached_input_tokens"]) if r else 0,
                "output_tokens": int(r["output_tokens"]) if r else 0,
                "total_tokens": int(r["total_tokens"]) if r else 0,
                "spend_nano": int(r["spend_nano"]) if r else 0,
            }
            series.append(point)
            for k in totals:
                totals[k] += int(point[k])
        return {
            "range": key,
            "group": group,
            "start": start_ts,
            "end": end_ts,
            "series": series,
            "totals": totals,
            "models": [
                {
                    "model_slug": r["model_slug"],
                    "requests": int(r["requests"]),
                    "total_tokens": int(r["total_tokens"]),
                    "spend_nano": int(r["spend_nano"]),
                }
                for r in model_rows
            ],
        }

    def list_recent_usage_events_admin(self, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT id, request_id, user_id, api_key_id, source, model_slug, endpoint, stream, "
                "status_code, input_tokens, cached_input_tokens, cache_write_tokens, output_tokens, "
                "reasoning_tokens, total_tokens, estimated, charge_nano, cost_nano, margin_nano, "
                "shadow_billed, latency_ms, affinity_status, created_at FROM usage_events "
                "ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._map_usage_row(r) for r in rows]

    def get_admin_overview_stats(self) -> dict[str, int]:
        with self.db.connect() as conn:
            total_users = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
            row = conn.execute(
                "SELECT COUNT(*) AS reqs, COALESCE(SUM(total_tokens), 0) AS toks, "
                "COALESCE(SUM(cached_input_tokens), 0) AS cached_toks, "
                "COALESCE(SUM(charge_nano), 0) AS charge, COALESCE(SUM(cost_nano), 0) AS cost, "
                "COALESCE(SUM(margin_nano), 0) AS margin FROM usage_events"
            ).fetchone()
        return {
            "total_users": total_users,
            "total_requests": row["reqs"],
            "total_tokens": row["toks"],
            "cached_input_tokens": row["cached_toks"],
            "total_charge_nano": row["charge"],
            "total_cost_nano": row["cost"],
            "total_margin_nano": row["margin"],
        }

    def get_affinity_summary(self) -> dict[str, Any]:
        """Returns persisted sticky-session (cache-affinity) binding counts grouped by model/target.

        The gateway keeps the hot binding map in memory and persists explicit/protocol session
        hints to ``routing_affinities``; this summary lets admins see how many conversations are
        pinned per model/provider and clear them per model. ``active`` counts rows whose sliding
        TTL has not expired yet (``expires_at > now``).
        """
        now = unix_now()
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT a.model_id, COALESCE(m.slug, 'model #' || a.model_id) AS model_slug, "
                "a.provider_model_id, COALESCE(p.name, 'Provider #' || p.id) AS provider_name, "
                "COALESCE(pm.upstream_model_id, '?') AS upstream_model_id, "
                "COUNT(*) AS total_bindings, "
                "SUM(CASE WHEN a.expires_at > ? THEN 1 ELSE 0 END) AS active_bindings "
                "FROM routing_affinities a "
                "LEFT JOIN models m ON m.id = a.model_id "
                "LEFT JOIN provider_models pm ON pm.id = a.provider_model_id "
                "LEFT JOIN providers p ON p.id = pm.provider_id "
                "GROUP BY a.model_id, a.provider_model_id ORDER BY active_bindings DESC, total_bindings DESC",
                (now,),
            ).fetchall()
        out = [
            {
                "model_id": r["model_id"],
                "model_slug": r["model_slug"],
                "provider_model_id": r["provider_model_id"],
                "provider_name": r["provider_name"],
                "upstream_model_id": r["upstream_model_id"],
                "total_bindings": r["total_bindings"],
                "active_bindings": r["active_bindings"],
            }
            for r in rows
        ]
        return {"total_active": sum(x["active_bindings"] for x in out), "rows": out}

    def get_profit_breakdowns(self) -> dict[str, Any]:
        """Per-model and per-provider financial breakdown from `usage_events` snapshots.

        Shows for each model/provider: provider cost (what upstream charged us), revenue/charge
        (what the customer paid per public selling price), profit/margin, and margin as exact
        integer basis points of revenue (`margin_bps = profit * 10000 // revenue`). Admin-only
        data; values are snapshot rates captured at request time.
        """
        with self.db.connect() as conn:
            by_model_rows = conn.execute(
                "SELECT ue.model_id, COALESCE(m.slug, ue.model_slug) AS model_slug, "
                "COALESCE(m.display_name, ue.model_slug) AS display_name, COUNT(*) AS requests, "
                "COALESCE(SUM(ue.total_tokens), 0) AS tokens, "
                "COALESCE(SUM(ue.charge_nano), 0) AS revenue_nano, "
                "COALESCE(SUM(ue.cost_nano), 0) AS provider_cost_nano, "
                "COALESCE(SUM(ue.margin_nano), 0) AS profit_nano "
                "FROM usage_events ue LEFT JOIN models m ON m.id = ue.model_id "
                "GROUP BY ue.model_id, COALESCE(m.slug, ue.model_slug) "
                "ORDER BY profit_nano DESC, requests DESC"
            ).fetchall()
            by_provider_rows = conn.execute(
                "SELECT ue.provider_id, COALESCE(p.name, 'Provider #' || ue.provider_id) AS provider_name, "
                "COALESCE(p.slug, '') AS provider_slug, COUNT(*) AS requests, "
                "COALESCE(SUM(ue.total_tokens), 0) AS tokens, "
                "COALESCE(SUM(ue.charge_nano), 0) AS revenue_nano, "
                "COALESCE(SUM(ue.cost_nano), 0) AS provider_cost_nano, "
                "COALESCE(SUM(ue.margin_nano), 0) AS profit_nano "
                "FROM usage_events ue LEFT JOIN providers p ON p.id = ue.provider_id "
                "GROUP BY ue.provider_id ORDER BY profit_nano DESC, requests DESC"
            ).fetchall()

        def row_dict(r: sqlite3.Row, extra_keys: tuple[tuple[str, str], ...]) -> dict[str, Any]:
            revenue = int(r["revenue_nano"])
            profit = int(r["profit_nano"])
            margin_bps = (profit * 10_000) // revenue if revenue > 0 else None
            out: dict[str, Any] = {
                "requests": r["requests"],
                "tokens": r["tokens"],
                "revenue_nano": revenue,
                "provider_cost_nano": int(r["provider_cost_nano"]),
                "profit_nano": profit,
                "margin_bps": margin_bps,
            }
            for key, col in extra_keys:
                out[key] = r[col]
            return out

        return {
            "by_model": [
                row_dict(r, (("model_id", "model_id"), ("model_slug", "model_slug"), ("display_name", "display_name")))
                for r in by_model_rows
            ],
            "by_provider": [
                row_dict(
                    r,
                    (
                        ("provider_id", "provider_id"),
                        ("provider_name", "provider_name"),
                        ("provider_slug", "provider_slug"),
                    ),
                )
                for r in by_provider_rows
            ],
        }

    def list_audit_logs(self, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT a.id, a.admin_id, u.email AS admin_email, a.action, a.target_type, "
                "a.target_id, a.details, a.ip, a.created_at FROM admin_audit_log a "
                "JOIN users u ON u.id = a.admin_id ORDER BY a.id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "admin_id": r["admin_id"],
                "admin_email": r["admin_email"],
                "action": r["action"],
                "target_type": r["target_type"],
                "target_id": r["target_id"],
                "details": r["details"],
                "ip": r["ip"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    # ── Rich admin operations ───────────────────────────────────────────────
    # Provider health persistence, provider/provider-model/model edits, target deletion, affinity
    # clearing, global key management, user status/email/notes, and atomic balance setting.
    # Every mutation writes an admin_audit_log row (with actor/target/details) in its transaction
    # and bumps settings.catalog_version when the gateway-visible catalog changed.

    def record_provider_health(
        self,
        provider_id: int,
        alive: bool,
        status: int | None,
        latency_ms: float | None,
        message: str,
    ) -> None:
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            conn.execute(
                "INSERT INTO provider_health (provider_id, alive, last_status, latency_ms, message, checked_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(provider_id) DO UPDATE SET "
                "alive = excluded.alive, last_status = excluded.last_status, latency_ms = excluded.latency_ms, "
                "message = excluded.message, checked_at = excluded.checked_at",
                (provider_id, 1 if alive else 0, status, latency_ms, message[:500], now),
            )

    def update_provider(
        self, actor_staff_id: int, provider_id: int, updates: dict[str, Any]
    ) -> dict[str, Any]:
        with self.db.connect() as conn:
            existing_row = conn.execute(
                "SELECT * FROM providers WHERE id = ?", (provider_id,)
            ).fetchone()
        if existing_row is None:
            raise not_found(f"provider {provider_id} not found")
        existing = self._map_provider_row(existing_row, include_headers=True)
        name = str(updates.get("name", existing["name"])).strip()
        slug = str(updates.get("slug", existing["slug"])).strip().lower()
        if not name or not slug:
            raise validation("provider name and slug are required")
        try:
            base_url = validate_provider_base_url(updates.get("base_url", existing["base_url"]))
        except ValueError as exc:
            raise validation(str(exc)) from exc
        timeout_ms = max(int(updates.get("timeout_ms", existing["timeout_ms"])), 1000)
        enabled = bool(updates.get("enabled", existing["enabled"]))
        stream_usage = bool(updates.get("stream_usage", existing["stream_usage"]))
        extra_headers = validate_extra_headers(
            updates.get("extra_headers", existing["extra_headers"])
        )
        extra_json = _json_compact(extra_headers) if extra_headers is not None else None
        api_key = updates.get("api_key")
        # Credential-rebinding guard: changing a provider's URL while it holds a stored secret
        # requires either an admin actor or re-entering/replacing the API key.
        if base_url != existing["base_url"] and existing_row["api_key_enc"] and not (
            isinstance(api_key, str) and api_key.strip()
        ):
            with self.db.connect() as conn:
                actor = conn.execute(
                    "SELECT role, status FROM users WHERE id = ?", (actor_staff_id,)
                ).fetchone()
            if actor is None or actor["status"] != "active" or actor["role"] != "admin":
                raise validation(
                    "re-enter the provider API key when changing base_url (or ask an admin)"
                )
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            try:
                if isinstance(api_key, str) and api_key.strip():
                    encrypted = self.enc_key.encrypt(api_key.strip())
                    conn.execute(
                        "UPDATE providers SET name = ?, slug = ?, base_url = ?, api_key_enc = ?, "
                        "enabled = ?, timeout_ms = ?, stream_usage = ?, extra_headers = ?, updated_at = ? "
                        "WHERE id = ?",
                        (
                            name,
                            slug,
                            base_url,
                            sqlite3.Binary(encrypted),
                            1 if enabled else 0,
                            timeout_ms,
                            1 if stream_usage else 0,
                            extra_json,
                            now,
                            provider_id,
                        ),
                    )
                else:
                    conn.execute(
                        "UPDATE providers SET name = ?, slug = ?, base_url = ?, enabled = ?, "
                        "timeout_ms = ?, stream_usage = ?, extra_headers = ?, updated_at = ? WHERE id = ?",
                        (
                            name,
                            slug,
                            base_url,
                            1 if enabled else 0,
                            timeout_ms,
                            1 if stream_usage else 0,
                            extra_json,
                            now,
                            provider_id,
                        ),
                    )
            except sqlite3.IntegrityError as exc:
                raise conflict("provider slug is already in use") from exc
            self._bump_catalog_version_tx(conn, now)
            self._insert_audit_tx(
                conn,
                actor_staff_id,
                "provider.update",
                "provider",
                str(provider_id),
                _json_compact(
                    {
                        "slug": slug,
                        "base_url": base_url,
                        "enabled": enabled,
                        "api_key_replaced": isinstance(api_key, str) and bool(api_key.strip()),
                    }
                ),
                None,
                now,
            )
        provider = self.get_provider_with_secret(provider_id)[0]
        provider.pop("extra_headers", None)
        return provider

    def delete_provider(self, actor_staff_id: int, provider_id: int) -> None:
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            try:
                cur = conn.execute("DELETE FROM providers WHERE id = ?", (provider_id,))
            except sqlite3.IntegrityError as exc:
                raise conflict(
                    "provider is referenced by provider models or usage; disable it instead"
                ) from exc
            if cur.rowcount == 0:
                raise not_found(f"provider {provider_id} not found")
            self._bump_catalog_version_tx(conn, now)
            self._insert_audit_tx(
                conn,
                actor_staff_id,
                "provider.delete",
                "provider",
                str(provider_id),
                "{}",
                None,
                now,
            )

    def delete_provider_model(self, actor_staff_id: int, provider_model_id: int) -> None:
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            try:
                cur = conn.execute(
                    "DELETE FROM provider_models WHERE id = ?", (provider_model_id,)
                )
            except sqlite3.IntegrityError as exc:
                raise conflict(
                    "provider model is targeted by a public model; remove the target first"
                ) from exc
            if cur.rowcount == 0:
                raise not_found(f"provider model {provider_model_id} not found")
            self._recompute_auto_markup_prices_tx(conn, actor_staff_id, now)
            self._bump_catalog_version_tx(conn, now)
            self._insert_audit_tx(
                conn,
                actor_staff_id,
                "provider_model.delete",
                "provider_model",
                str(provider_model_id),
                "{}",
                None,
                now,
            )

    def update_provider_model_manual(
        self,
        actor_staff_id: int,
        provider_model_id: int,
        cost: dict[str, int],
        context_length: int | None,
        max_output_tokens: int | None,
        enabled: bool,
    ) -> None:
        cost = normalise_rates(cost)
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            row = conn.execute(
                "SELECT provider_id, upstream_model_id FROM provider_models WHERE id = ?",
                (provider_model_id,),
            ).fetchone()
            if row is None:
                raise not_found(f"provider model {provider_model_id} not found")
            conn.execute(
                "UPDATE provider_models SET enabled = ?, context_length = COALESCE(?, context_length), "
                "max_output_tokens = COALESCE(?, max_output_tokens), cost_input_nano = ?, "
                "cost_output_nano = ?, cost_cached_input_nano = ?, cost_cache_write_nano = ?, "
                "cost_source = 'manual', cost_effective_from = ? WHERE id = ?",
                (
                    1 if enabled else 0,
                    context_length,
                    max_output_tokens,
                    cost["input_nano"],
                    cost["output_nano"],
                    cost["cached_input_nano"],
                    cost["cache_write_nano"],
                    now,
                    provider_model_id,
                ),
            )
            self._recompute_auto_markup_prices_tx(conn, actor_staff_id, now)
            self._bump_catalog_version_tx(conn, now)
            self._insert_audit_tx(
                conn,
                actor_staff_id,
                "provider_model.update",
                "provider_model",
                str(provider_model_id),
                _json_compact(cost),
                None,
                now,
            )

    def update_public_model(
        self, actor_staff_id: int, model_id: int, updates: dict[str, Any]
    ) -> dict[str, Any]:
        """Updates only the keys present in `updates`, preserving all other fields."""
        fixed_updates = updates.get("fixed_markup")
        if fixed_updates is not None:
            fixed_updates = self._normalise_fixed_overrides(fixed_updates)
        if "markup_bps" in updates and updates["markup_bps"] is not None:
            if int(updates["markup_bps"]) < 0:
                raise validation("markup_bps cannot be negative")
        new_visibility = updates.get("visibility") if "visibility" in updates else None
        if new_visibility is not None:
            new_visibility = str(new_visibility).strip().lower()
            if new_visibility not in ("public", "restricted"):
                raise validation("visibility must be 'public' or 'restricted'")
        branding_present = "logo_url" in updates or "vendor_name" in updates
        new_logo_url: str | None = None
        new_vendor_name: str | None = None
        if branding_present:
            existing_brand = None
            # fetched inside transaction below; validate basic sizes now
            if updates.get("logo_url") is not None and len(str(updates.get("logo_url"))) > 500_000:
                raise validation("model logo_url is too large")
            if updates.get("vendor_name") is not None and len(str(updates.get("vendor_name")).strip()) > 64:
                raise validation("vendor_name is too long (max 64 chars)")
        new_allowed: list[int] | None = None
        if "allowed_user_ids" in updates:
            raw_allowed = updates.get("allowed_user_ids")
            if raw_allowed is None:
                raw_allowed = []
            if not isinstance(raw_allowed, list):
                raise validation("allowed_user_ids must be a list of user IDs")
            new_allowed = []
            for raw in raw_allowed:
                if isinstance(raw, bool):
                    raise validation("allowed_user_ids must be a list of user IDs")
                try:
                    uid = int(raw)
                except (TypeError, ValueError) as exc:
                    raise validation("allowed_user_ids must be a list of user IDs") from exc
                if uid not in new_allowed:
                    new_allowed.append(uid)
        new_slug = None
        if "slug" in updates:
            new_slug = validate_model_slug(updates.get("slug"))
        basis = updates.get("auto_price_basis")
        if basis is not None and basis not in ("max", "weighted"):
            raise validation("auto_price_basis must be 'max' or 'weighted'")
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            existing = conn.execute(
                "SELECT id, slug, display_name, description, context_length, max_output_tokens, "
                "capabilities, deprecation_date, auto_markup_enabled, markup_bps, "
                "fixed_markup_input_nano, fixed_markup_output_nano, fixed_markup_cached_input_nano, "
                "fixed_markup_cache_write_nano, auto_price_basis, enabled, sort_order "
                "FROM models WHERE id = ?",
                (model_id,),
            ).fetchone()
            if existing is None:
                raise not_found(f"model {model_id} not found")

            def pick(key: str, current: Any) -> Any:
                return updates[key] if key in updates else current

            old_slug = existing["slug"]
            slug = new_slug if new_slug is not None else old_slug
            if slug != old_slug:
                dup = conn.execute(
                    "SELECT id FROM models WHERE slug = ? AND id != ?", (slug, model_id)
                ).fetchone()
                if dup is not None:
                    raise conflict("model slug is already in use")
            display_name = str(pick("display_name", existing["display_name"]) or "").strip()
            if not display_name:
                raise validation("display_name is required")
            desc = pick("description", existing["description"])
            ctx = pick("context_length", existing["context_length"])
            max_out = pick("max_output_tokens", existing["max_output_tokens"])
            caps = updates.get("capabilities")
            if "capabilities" not in updates:
                caps_json = existing["capabilities"]
            elif caps is None:
                caps_json = "{}"
            elif isinstance(caps, str):
                caps_json = caps
            else:
                caps_json = _json_compact(caps)
            deprecation = pick("deprecation_date", existing["deprecation_date"])
            auto_enabled = bool(pick("auto_markup_enabled", bool(existing["auto_markup_enabled"])))
            markup_bps = pick("markup_bps", existing["markup_bps"])
            if fixed_updates is not None:
                f_in = fixed_updates["input_nano"]
                f_out = fixed_updates["output_nano"]
                f_cache = fixed_updates["cached_input_nano"]
                f_write = fixed_updates["cache_write_nano"]
            else:
                f_in = existing["fixed_markup_input_nano"]
                f_out = existing["fixed_markup_output_nano"]
                f_cache = existing["fixed_markup_cached_input_nano"]
                f_write = existing["fixed_markup_cache_write_nano"]
            effective_basis = basis or existing["auto_price_basis"] or "max"
            if effective_basis not in ("max", "weighted"):
                effective_basis = "max"
            enabled = bool(pick("enabled", bool(existing["enabled"])))
            sort_order = int(pick("sort_order", existing["sort_order"]) or 0)

            conn.execute(
                "UPDATE models SET slug = ?, display_name = ?, description = ?, context_length = ?, "
                "max_output_tokens = ?, capabilities = ?, deprecation_date = ?, auto_markup_enabled = ?, "
                "markup_bps = ?, fixed_markup_input_nano = ?, fixed_markup_output_nano = ?, "
                "fixed_markup_cached_input_nano = ?, fixed_markup_cache_write_nano = ?, "
                "auto_price_basis = ?, enabled = ?, sort_order = ?, updated_at = ? WHERE id = ?",
                (
                    slug,
                    display_name,
                    desc,
                    ctx,
                    max_out,
                    caps_json,
                    deprecation,
                    1 if auto_enabled else 0,
                    markup_bps,
                    f_in,
                    f_out,
                    f_cache,
                    f_write,
                    effective_basis,
                    1 if enabled else 0,
                    sort_order,
                    now,
                    model_id,
                ),
            )
            if slug != old_slug:
                # Keep API-key model allowlists working after a public slug rename.
                key_rows = conn.execute(
                    "SELECT id, allowed_model_ids FROM api_keys WHERE allowed_model_ids IS NOT NULL"
                ).fetchall()
                for kr in key_rows:
                    try:
                        allowed_list = json.loads(kr["allowed_model_ids"])
                    except (TypeError, json.JSONDecodeError):
                        continue
                    if not isinstance(allowed_list, list) or old_slug not in allowed_list:
                        continue
                    replaced = []
                    for item in allowed_list:
                        val = slug if item == old_slug else item
                        if val not in replaced:
                            replaced.append(val)
                    conn.execute(
                        "UPDATE api_keys SET allowed_model_ids = ? WHERE id = ?",
                        (_json_compact(replaced), kr["id"]),
                    )
            if (
                "percentage_markup_enabled" in updates
                or "fixed_markup_enabled" in updates
            ):
                existing_t = conn.execute(
                    "SELECT percentage_enabled, fixed_enabled FROM model_markup_toggles WHERE model_id = ?",
                    (model_id,),
                ).fetchone()
                cur_pct = bool(existing_t["percentage_enabled"]) if existing_t else True
                cur_fixed = bool(existing_t["fixed_enabled"]) if existing_t else True
                new_pct = (
                    bool(updates["percentage_markup_enabled"])
                    if "percentage_markup_enabled" in updates
                    else cur_pct
                )
                new_fixed = (
                    bool(updates["fixed_markup_enabled"])
                    if "fixed_markup_enabled" in updates
                    else cur_fixed
                )
                conn.execute(
                    "INSERT INTO model_markup_toggles (model_id, percentage_enabled, fixed_enabled) "
                    "VALUES (?, ?, ?) ON CONFLICT(model_id) DO UPDATE SET "
                    "percentage_enabled = excluded.percentage_enabled, fixed_enabled = excluded.fixed_enabled",
                    (model_id, 1 if new_pct else 0, 1 if new_fixed else 0),
                )
            if new_visibility is not None or new_allowed is not None:
                existing_vis = conn.execute(
                    "SELECT visibility FROM model_visibility WHERE model_id = ?", (model_id,)
                ).fetchone()
                eff_vis = new_visibility or (existing_vis["visibility"] if existing_vis else "public")
                if new_allowed is not None:
                    eff_allowed = new_allowed
                else:
                    eff_allowed = [
                        r["user_id"]
                        for r in conn.execute(
                            "SELECT user_id FROM model_access WHERE model_id = ? ORDER BY user_id",
                            (model_id,),
                        ).fetchall()
                    ]
                self._set_model_access_tx(conn, model_id, eff_vis, eff_allowed, now)
            if branding_present:
                cur_b = conn.execute(
                    "SELECT logo_url, vendor_name FROM model_branding WHERE model_id = ?",
                    (model_id,),
                ).fetchone()
                cur_logo = cur_b["logo_url"] if cur_b else None
                cur_vendor = cur_b["vendor_name"] if cur_b else None
                eff_logo = updates.get("logo_url") if "logo_url" in updates else cur_logo
                eff_vendor = updates.get("vendor_name") if "vendor_name" in updates else cur_vendor
                new_logo_url = str(eff_logo).strip() if eff_logo is not None else None
                new_vendor_name = str(eff_vendor).strip() if eff_vendor is not None else None
                self._set_model_branding_tx(conn, model_id, new_logo_url, new_vendor_name, now)
            report = (
                self._recompute_auto_markup_prices_tx(conn, actor_staff_id, now)
                if auto_enabled
                else None
            )
            self._bump_catalog_version_tx(conn, now)
            self._insert_audit_tx(
                conn,
                actor_staff_id,
                "model.update",
                "model",
                str(model_id),
                _json_compact(
                    {
                        "slug": slug,
                        "previous_slug": old_slug if slug != old_slug else None,
                        "display_name": display_name,
                        "auto_markup_enabled": auto_enabled,
                        "markup_bps": markup_bps,
                        "auto_price_basis": effective_basis,
                        "enabled": enabled,
                        "visibility": new_visibility,
                        "allowed_user_ids": new_allowed,
                        "logo_url": new_logo_url,
                        "vendor_name": new_vendor_name,
                    }
                ),
                None,
                now,
            )
        return {"ok": True, "reprice": report}

    def set_model_access(
        self,
        actor_staff_id: int,
        model_id: int,
        visibility: str,
        allowed_user_ids: list[int] | None,
        ip: str | None = None,
    ) -> dict[str, Any]:
        """Updates model visibility/allowlist, bumps catalog version and audits the change."""
        now = unix_now()
        vis = (visibility or "public").strip().lower()
        with self.db.connect() as conn, transaction(conn):
            if conn.execute("SELECT id FROM models WHERE id = ?", (model_id,)).fetchone() is None:
                raise not_found(f"model {model_id} not found")
            self._set_model_access_tx(conn, model_id, vis, allowed_user_ids, now)
            self._bump_catalog_version_tx(conn, now)
            self._insert_audit_tx(
                conn,
                actor_staff_id,
                "model.access",
                "model",
                str(model_id),
                _json_compact({"visibility": vis, "allowed_user_ids": allowed_user_ids or []}),
                ip,
                now,
            )
        return {"ok": True, "visibility": vis, "allowed_user_ids": allowed_user_ids or []}

    def delete_public_model(
        self,
        actor_staff_id: int,
        model_id: int,
        ip: str | None = None,
    ) -> dict[str, Any]:
        """Permanently deletes a public model and its pricing/targets/access/branding rows.

        Historical `usage_events` are NOT deleted (they store `model_slug` and snapshot rates),
        so past usage/profit reporting still works. The catalog version is bumped so the Rust
        gateway removes the model immediately.
        """
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            row = conn.execute(
                "SELECT id, slug, display_name FROM models WHERE id = ?", (model_id,)
            ).fetchone()
            if row is None:
                raise not_found(f"model {model_id} not found")
            slug = row["slug"]
            display_name = row["display_name"]
            # model_prices uses ON DELETE RESTRICT, so remove dependent history explicitly first.
            conn.execute("DELETE FROM model_prices WHERE model_id = ?", (model_id,))
            conn.execute("DELETE FROM model_targets WHERE model_id = ?", (model_id,))
            conn.execute("DELETE FROM routing_affinities WHERE model_id = ?", (model_id,))
            conn.execute("DELETE FROM model_access WHERE model_id = ?", (model_id,))
            conn.execute("DELETE FROM model_visibility WHERE model_id = ?", (model_id,))
            conn.execute("DELETE FROM model_markup_toggles WHERE model_id = ?", (model_id,))
            conn.execute("DELETE FROM model_branding WHERE model_id = ?", (model_id,))
            conn.execute("DELETE FROM models WHERE id = ?", (model_id,))
            self._bump_catalog_version_tx(conn, now)
            self._insert_audit_tx(
                conn,
                actor_staff_id,
                "model.delete",
                "model",
                str(model_id),
                _json_compact({"slug": slug, "display_name": display_name, "permanent": True}),
                ip,
                now,
            )
        return {"ok": True, "deleted": True, "id": model_id, "slug": slug}

    def set_public_model_enabled(
        self, actor_staff_id: int, model_id: int, enabled: bool
    ) -> None:
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            cur = conn.execute(
                "UPDATE models SET enabled = ?, updated_at = ? WHERE id = ?",
                (1 if enabled else 0, now, model_id),
            )
            if cur.rowcount == 0:
                raise not_found(f"model {model_id} not found")
            self._bump_catalog_version_tx(conn, now)
            self._insert_audit_tx(
                conn,
                actor_staff_id,
                "model.visibility",
                "model",
                str(model_id),
                _json_compact({"enabled": enabled}),
                None,
                now,
            )

    def delete_model_target(self, actor_staff_id: int, model_id: int, target_id: int) -> None:
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            cur = conn.execute(
                "DELETE FROM model_targets WHERE id = ? AND model_id = ?", (target_id, model_id)
            )
            if cur.rowcount == 0:
                raise not_found("model target not found")
            self._recompute_auto_markup_prices_tx(conn, actor_staff_id, now)
            self._bump_catalog_version_tx(conn, now)
            self._insert_audit_tx(
                conn,
                actor_staff_id,
                "model.target_delete",
                "model",
                str(model_id),
                _json_compact({"target_id": target_id}),
                None,
                now,
            )

    def clear_model_affinities(self, actor_staff_id: int, model_id: int) -> int:
        with self.db.connect() as conn, transaction(conn):
            cur = conn.execute("DELETE FROM routing_affinities WHERE model_id = ?", (model_id,))
            self._insert_audit_tx(
                conn,
                actor_staff_id,
                "model.clear_affinity",
                "model",
                str(model_id),
                _json_compact({"deleted": cur.rowcount}),
                None,
                unix_now(),
            )
            return cur.rowcount

    def list_all_api_keys(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT k.id, k.user_id, u.email AS user_email, k.name, k.key_prefix, k.enabled, "
                "k.expires_at, k.allowed_model_ids, k.rpm_limit, k.tpm_limit, k.max_concurrent, "
                "k.spend_limit_nano, k.spent_nano, k.last_used_at, k.created_at, k.revoked_at "
                "FROM api_keys k JOIN users u ON u.id = k.user_id ORDER BY k.id DESC"
            ).fetchall()
        out = []
        for r in rows:
            allowed = None
            if r["allowed_model_ids"]:
                try:
                    allowed = json.loads(r["allowed_model_ids"])
                except json.JSONDecodeError:
                    allowed = None
            out.append(
                {
                    "id": r["id"],
                    "user_id": r["user_id"],
                    "user_email": r["user_email"],
                    "name": r["name"],
                    "key_prefix": r["key_prefix"],
                    "enabled": bool(r["enabled"]),
                    "expires_at": r["expires_at"],
                    "allowed_models": allowed,
                    "rpm_limit": r["rpm_limit"],
                    "tpm_limit": r["tpm_limit"],
                    "max_concurrent": r["max_concurrent"],
                    "spend_limit_nano": r["spend_limit_nano"],
                    "spent_nano": r["spent_nano"],
                    "last_used_at": r["last_used_at"],
                    "created_at": r["created_at"],
                    "revoked_at": r["revoked_at"],
                }
            )
        return out

    def _is_admin_tx(self, conn: sqlite3.Connection, user_id: int) -> bool:
        row = conn.execute(
            "SELECT role, status FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        return bool(row and row["role"] == "admin" and row["status"] == "active")

    def admin_create_key_for_user(
        self,
        actor_staff_id: int,
        user_id: int,
        name: str,
        rpm_limit: int | None,
        spend_limit_nano: int | None,
        allowed_models: list[str] | None,
        ip: str | None = None,
        tpm_limit: int | None = None,
        max_concurrent: int | None = None,
    ) -> tuple[dict[str, Any], str]:
        target = self.get_user_by_id(user_id)
        if target is None:
            raise not_found("target user not found")
        with self.db.connect() as conn:
            if target["role"] in ("admin", "maintainer") and not self._is_admin_tx(conn, actor_staff_id):
                raise forbidden("only admins can create keys for a staff account")
        meta, secret = self.create_api_key(
            user_id,
            name,
            rpm_limit,
            spend_limit_nano,
            allowed_models,
            tpm_limit=tpm_limit,
            max_concurrent=max_concurrent,
        )
        with self.db.connect() as conn, transaction(conn):
            self._insert_audit_tx(
                conn,
                actor_staff_id,
                "key.create",
                "user",
                str(user_id),
                _json_compact({"key_id": meta["id"], "name": meta["name"]}),
                ip,
                unix_now(),
            )
        return meta, secret

    def _require_staff_can_manage_key(
        self, conn: sqlite3.Connection, actor_staff_id: int, key_id: int
    ) -> int:
        actor = conn.execute(
            "SELECT role, status FROM users WHERE id = ?", (actor_staff_id,)
        ).fetchone()
        if actor is None or actor["status"] != "active" or actor["role"] not in ("maintainer", "admin"):
            raise forbidden("staff privileges required")
        key = conn.execute(
            "SELECT k.user_id, u.role AS owner_role FROM api_keys k "
            "JOIN users u ON u.id = k.user_id WHERE k.id = ?",
            (key_id,),
        ).fetchone()
        if key is None:
            raise not_found("API key not found")
        if key["owner_role"] in ("admin", "maintainer") and actor["role"] != "admin":
            raise forbidden("only admins can modify API keys owned by staff accounts")
        return int(key["user_id"])

    def admin_update_api_key(
        self, actor_staff_id: int, key_id: int, updates: dict[str, Any]
    ) -> dict[str, Any]:
        with self.db.connect() as conn:
            self._require_staff_can_manage_key(conn, actor_staff_id, key_id)
            existing = conn.execute("SELECT * FROM api_keys WHERE id = ?", (key_id,)).fetchone()
        if existing is None:
            raise not_found("API key not found")
        name = str(updates.get("name", existing["name"])).strip() or "Default Key"
        enabled = bool(updates.get("enabled", bool(existing["enabled"])))
        expires_at = updates.get("expires_at", existing["expires_at"])
        allowed = updates.get("allowed_models", None)
        if "allowed_models" not in updates:
            allowed = None
            if existing["allowed_model_ids"]:
                try:
                    allowed = json.loads(existing["allowed_model_ids"])
                except json.JSONDecodeError:
                    allowed = None
        allowed_json = _json_compact(allowed) if allowed is not None else None
        rpm_limit = updates.get("rpm_limit", existing["rpm_limit"])
        tpm_limit = updates.get("tpm_limit", existing["tpm_limit"])
        max_concurrent = updates.get("max_concurrent", existing["max_concurrent"])
        spend_limit_nano = updates.get("spend_limit_nano", existing["spend_limit_nano"])
        for label, val in (
            ("rpm_limit", rpm_limit),
            ("tpm_limit", tpm_limit),
            ("max_concurrent", max_concurrent),
            ("spend_limit_nano", spend_limit_nano),
        ):
            if val is not None and int(val) < 0:
                raise validation(f"{label} cannot be negative")
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            conn.execute(
                "UPDATE api_keys SET name = ?, enabled = ?, expires_at = ?, allowed_model_ids = ?, "
                "rpm_limit = ?, tpm_limit = ?, max_concurrent = ?, spend_limit_nano = ? WHERE id = ?",
                (
                    name,
                    1 if enabled else 0,
                    expires_at,
                    allowed_json,
                    rpm_limit,
                    tpm_limit,
                    max_concurrent,
                    spend_limit_nano,
                    key_id,
                ),
            )
            self._bump_catalog_version_tx(conn, now)
            self._insert_audit_tx(
                conn,
                actor_staff_id,
                "key.update",
                "api_key",
                str(key_id),
                _json_compact(
                    {
                        "name": name,
                        "enabled": enabled,
                        "rpm_limit": rpm_limit,
                        "tpm_limit": tpm_limit,
                        "max_concurrent": max_concurrent,
                        "spend_limit_nano": spend_limit_nano,
                    }
                ),
                None,
                now,
            )
        return {"ok": True, "id": key_id}

    def admin_revoke_api_key(self, actor_staff_id: int, key_id: int) -> None:
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            self._require_staff_can_manage_key(conn, actor_staff_id, key_id)
            cur = conn.execute(
                "UPDATE api_keys SET enabled = 0, revoked_at = COALESCE(revoked_at, ?) WHERE id = ?",
                (now, key_id),
            )
            if cur.rowcount == 0:
                raise not_found("API key not found")
            self._bump_catalog_version_tx(conn, now)
            self._insert_audit_tx(
                conn,
                actor_staff_id,
                "key.revoke",
                "api_key",
                str(key_id),
                "{}",
                None,
                now,
            )

    def admin_set_user_password(
        self,
        actor_staff_id: int,
        target_user_id: int,
        new_password: str,
        reason: str,
        ip: str | None = None,
    ) -> None:
        """Admin/maintainer sets a user's password; revokes all target sessions; audits without secret."""
        if not isinstance(new_password, str) or len(new_password) < 8:
            raise validation("password must be at least 8 characters")
        if len(new_password) > 512:
            raise validation("password is too long")
        clean_reason = (reason or "").strip()
        if not clean_reason:
            raise validation("reason is required")
        new_hash = hash_password(new_password)
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            actor = conn.execute(
                "SELECT role, status FROM users WHERE id = ?", (actor_staff_id,)
            ).fetchone()
            if actor is None or actor["status"] != "active" or actor["role"] not in ("maintainer", "admin"):
                raise forbidden("staff privileges required")
            target = conn.execute(
                "SELECT id, role, status FROM users WHERE id = ?", (target_user_id,)
            ).fetchone()
            if target is None:
                raise not_found("target user not found")
            if target["role"] in ("admin", "maintainer") and actor["role"] != "admin":
                raise forbidden("only admins can change the password of a staff account")
            conn.execute(
                "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                (new_hash, now, target_user_id),
            )
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (target_user_id,))
            self._bump_catalog_version_tx(conn, now)
            self._insert_audit_tx(
                conn,
                actor_staff_id,
                "user.password_reset",
                "user",
                str(target_user_id),
                _json_compact({"sessions_revoked": True, "reason": clean_reason}),
                ip,
                now,
            )

    def update_user_status(
        self,
        actor_staff_id: int,
        target_user_id: int,
        status: str,
        reason: str,
        ip: str | None = None,
    ) -> dict[str, Any]:
        if status not in ("active", "suspended", "deleted"):
            raise validation("status must be 'active', 'suspended', or 'deleted'")
        clean_reason = reason.strip()
        if not clean_reason:
            raise validation("reason is required")
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            target = conn.execute(
                "SELECT id, email, role, status, email_verified_at, created_at FROM users WHERE id = ?",
                (target_user_id,),
            ).fetchone()
            if target is None:
                raise not_found("target user not found")
            if target["role"] in ("admin", "maintainer") and not self._is_admin_tx(conn, actor_staff_id):
                raise forbidden("only admins can change status of a staff account")
            if target["role"] == "admin" and target["status"] == "active" and status != "active":
                active_admins = conn.execute(
                    "SELECT COUNT(*) AS n FROM users WHERE role = 'admin' AND status = 'active'"
                ).fetchone()["n"]
                if active_admins <= 1:
                    raise validation("cannot suspend or delete the last active admin")
            conn.execute(
                "UPDATE users SET status = ?, updated_at = ? WHERE id = ?",
                (status, now, target_user_id),
            )
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (target_user_id,))
            self._bump_catalog_version_tx(conn, now)
            self._insert_audit_tx(
                conn,
                actor_staff_id,
                "user.status_change",
                "user",
                str(target_user_id),
                _json_compact(
                    {"old_status": target["status"], "new_status": status, "reason": clean_reason}
                ),
                ip,
                now,
            )
        return {
            "id": target_user_id,
            "email": target["email"],
            "role": target["role"],
            "status": status,
            "email_verified_at": target["email_verified_at"],
            "created_at": target["created_at"],
            "updated_at": now,
        }

    def update_user_email(
        self,
        actor_staff_id: int,
        target_user_id: int,
        new_email: str,
        ip: str | None = None,
    ) -> dict[str, Any]:
        clean = new_email.strip().lower()
        if "@" not in clean or len(clean) < 3:
            raise validation("invalid email address")
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            target = conn.execute(
                "SELECT id, email, role, status, email_verified_at, created_at FROM users WHERE id = ?",
                (target_user_id,),
            ).fetchone()
            if target is None:
                raise not_found("target user not found")
            if target["role"] in ("admin", "maintainer") and not self._is_admin_tx(conn, actor_staff_id):
                raise forbidden("only admins can change email of a staff account")
            try:
                conn.execute(
                    "UPDATE users SET email = ?, email_verified_at = NULL, updated_at = ? WHERE id = ?",
                    (clean, now, target_user_id),
                )
            except sqlite3.IntegrityError as exc:
                raise conflict("email is already registered") from exc
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (target_user_id,))
            self._bump_catalog_version_tx(conn, now)
            self._insert_audit_tx(
                conn,
                actor_staff_id,
                "user.email_change",
                "user",
                str(target_user_id),
                _json_compact({"old_email": target["email"], "new_email": clean}),
                ip,
                now,
            )
        return {
            "id": target_user_id,
            "email": clean,
            "role": target["role"],
            "status": target["status"],
            "email_verified_at": None,
            "created_at": target["created_at"],
            "updated_at": now,
        }

    def list_user_notes(self, user_id: int) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT n.id, n.user_id, n.author_id, u.email AS author_email, n.note, n.created_at "
                "FROM user_notes n JOIN users u ON u.id = n.author_id WHERE n.user_id = ? "
                "ORDER BY n.id DESC",
                (user_id,),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "user_id": r["user_id"],
                "author_id": r["author_id"],
                "author_email": r["author_email"],
                "note": r["note"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def add_user_note(
        self, actor_staff_id: int, user_id: int, note: str, ip: str | None = None
    ) -> dict[str, Any]:
        clean = note.strip()
        if not clean:
            raise validation("note is required")
        if self.get_user_by_id(user_id) is None:
            raise not_found("target user not found")
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            cur = conn.execute(
                "INSERT INTO user_notes (user_id, author_id, note, created_at) VALUES (?, ?, ?, ?)",
                (user_id, actor_staff_id, clean, now),
            )
            note_id = cur.lastrowid
            self._insert_audit_tx(
                conn,
                actor_staff_id,
                "user.note_add",
                "user",
                str(user_id),
                _json_compact({"note_id": note_id}),
                ip,
                now,
            )
        return {
            "id": note_id,
            "user_id": user_id,
            "author_id": actor_staff_id,
            "author_email": "",
            "note": clean,
            "created_at": now,
        }

    # ── Config export / import ──────────────────────────────────────────────
    # Bundle format ``ostium.config.v1`` (settings + providers + provider_models + models +
    # model_prices + model_targets). Secrecy rule: provider ``api_key`` and ``extra_headers`` are
    # included ONLY when ``include_secrets=True`` (admin-only at the route layer). Imports run in
    # one BEGIN IMMEDIATE transaction; ``dry_run`` executes then rolls back, leaving state intact.
    # All numeric fields are validated/capped before writing to avoid SQLite overflow or negative
    # prices; boolean settings are normalized to lowercase "true"/"false".

    def export_config_bundle(self, include_secrets: bool = False) -> dict[str, Any]:
        with self.db.connect() as conn:
            settings = {
                r["key"]: r["value"]
                for r in conn.execute("SELECT key, value FROM settings")
                if not r["key"].endswith("_enc")
            }
            prov_rows = conn.execute(
                "SELECT id, name, slug, base_url, api_key_enc, kind, enabled, timeout_ms, "
                "stream_usage, extra_headers FROM providers ORDER BY id ASC"
            ).fetchall()
            providers = []
            for r in prov_rows:
                p: dict[str, Any] = {
                    "name": r["name"],
                    "slug": r["slug"],
                    "base_url": r["base_url"],
                    "kind": r["kind"],
                    "enabled": bool(r["enabled"]),
                    "timeout_ms": r["timeout_ms"],
                    "stream_usage": bool(r["stream_usage"]),
                }
                if include_secrets:
                    try:
                        p["extra_headers"] = (
                            json.loads(r["extra_headers"]) if r["extra_headers"] else None
                        )
                    except json.JSONDecodeError:
                        p["extra_headers"] = None
                    try:
                        p["api_key"] = self.enc_key.decrypt(bytes(r["api_key_enc"]))
                    except Exception:
                        p["api_key"] = ""
                providers.append(p)
            pm_rows = conn.execute(
                "SELECT p.slug AS provider_slug, pm.upstream_model_id, pm.enabled, pm.context_length, "
                "pm.max_output_tokens, pm.cost_input_nano, pm.cost_output_nano, pm.cost_cached_input_nano, "
                "pm.cost_cache_write_nano, pm.cost_source, pm.cost_effective_from "
                "FROM provider_models pm JOIN providers p ON p.id = pm.provider_id ORDER BY pm.id ASC"
            ).fetchall()
            provider_models = [
                {
                    "provider_slug": r["provider_slug"],
                    "upstream_model_id": r["upstream_model_id"],
                    "enabled": bool(r["enabled"]),
                    "context_length": r["context_length"],
                    "max_output_tokens": r["max_output_tokens"],
                    "cost_input_nano": r["cost_input_nano"],
                    "cost_output_nano": r["cost_output_nano"],
                    "cost_cached_input_nano": r["cost_cached_input_nano"],
                    "cost_cache_write_nano": r["cost_cache_write_nano"],
                    "cost_source": r["cost_source"],
                    "cost_effective_from": r["cost_effective_from"],
                }
                for r in pm_rows
            ]
            m_rows = conn.execute(
                "SELECT m.slug, m.display_name, m.description, m.context_length, m.max_output_tokens, "
                "m.capabilities, m.deprecation_date, m.auto_markup_enabled, m.markup_bps, "
                "m.fixed_markup_input_nano, m.fixed_markup_output_nano, m.fixed_markup_cached_input_nano, "
                "m.fixed_markup_cache_write_nano, m.auto_price_basis, m.enabled, m.sort_order, "
                "COALESCE(t.percentage_enabled, 1) AS percentage_enabled, "
                "COALESCE(t.fixed_enabled, 1) AS fixed_enabled "
                "FROM models m LEFT JOIN model_markup_toggles t ON t.model_id = m.id ORDER BY m.id ASC"
            ).fetchall()
            models = [
                {
                    "slug": r["slug"],
                    "display_name": r["display_name"],
                    "description": r["description"],
                    "context_length": r["context_length"],
                    "max_output_tokens": r["max_output_tokens"],
                    "capabilities": json.loads(r["capabilities"]) if r["capabilities"] else {},
                    "deprecation_date": r["deprecation_date"],
                    "auto_markup_enabled": bool(r["auto_markup_enabled"]),
                    "markup_bps": r["markup_bps"],
                    "fixed_markup": {
                        "input_nano": r["fixed_markup_input_nano"],
                        "output_nano": r["fixed_markup_output_nano"],
                        "cached_input_nano": r["fixed_markup_cached_input_nano"],
                        "cache_write_nano": r["fixed_markup_cache_write_nano"],
                    },
                    "auto_price_basis": r["auto_price_basis"],
                    "enabled": bool(r["enabled"]),
                    "sort_order": r["sort_order"],
                    "percentage_markup_enabled": bool(r["percentage_enabled"]),
                    "fixed_markup_enabled": bool(r["fixed_enabled"]),
                }
                for r in m_rows
            ]
            price_rows = conn.execute(
                "SELECT m.slug AS model_slug, mp.input_nano, mp.output_nano, mp.cached_input_nano, "
                "mp.cache_write_nano, mp.source, mp.markup_bps, mp.fixed_input_nano, mp.fixed_output_nano, "
                "mp.fixed_cached_input_nano, mp.fixed_cache_write_nano, mp.effective_from "
                "FROM model_prices mp JOIN models m ON m.id = mp.model_id ORDER BY mp.effective_from ASC, mp.id ASC"
            ).fetchall()
            model_prices = [
                {
                    "model_slug": r["model_slug"],
                    "input_nano": r["input_nano"],
                    "output_nano": r["output_nano"],
                    "cached_input_nano": r["cached_input_nano"],
                    "cache_write_nano": r["cache_write_nano"],
                    "source": r["source"],
                    "markup_bps": r["markup_bps"],
                    "fixed_input_nano": r["fixed_input_nano"],
                    "fixed_output_nano": r["fixed_output_nano"],
                    "fixed_cached_input_nano": r["fixed_cached_input_nano"],
                    "fixed_cache_write_nano": r["fixed_cache_write_nano"],
                    "effective_from": r["effective_from"],
                }
                for r in price_rows
            ]
            target_rows = conn.execute(
                "SELECT m.slug AS model_slug, p.slug AS provider_slug, pm.upstream_model_id, "
                "mt.weight, mt.priority, mt.enabled FROM model_targets mt "
                "JOIN models m ON m.id = mt.model_id JOIN provider_models pm ON pm.id = mt.provider_model_id "
                "JOIN providers p ON p.id = pm.provider_id ORDER BY mt.id ASC"
            ).fetchall()
            targets = [
                {
                    "model_slug": r["model_slug"],
                    "provider_slug": r["provider_slug"],
                    "upstream_model_id": r["upstream_model_id"],
                    "weight": r["weight"],
                    "priority": r["priority"],
                    "enabled": bool(r["enabled"]),
                }
                for r in target_rows
            ]
        return {
            "format": "ostium.config.v1",
            "schema_version": 1,
            "exported_at": unix_now(),
            "includes_provider_secrets": include_secrets,
            "settings": settings,
            "providers": providers,
            "provider_models": provider_models,
            "models": models,
            "model_prices": model_prices,
            "model_targets": targets,
        }

    def import_config_bundle(
        self,
        actor_admin_id: int,
        bundle: Any,
        mode: str = "merge",
        ip: str | None = None,
    ) -> dict[str, Any]:
        if mode not in ("dry_run", "merge", "replace_config"):
            raise validation("mode must be 'dry_run', 'merge', or 'replace_config'")
        if not isinstance(bundle, dict):
            raise validation("bundle must be a JSON object")
        if bundle.get("format") != "ostium.config.v1":
            raise validation("unsupported bundle format (expected ostium.config.v1)")
        try:
            schema_version = int(bundle.get("schema_version", 0))
        except (TypeError, ValueError) as exc:
            raise validation("invalid schema_version") from exc
        if schema_version not in (1,):
            raise validation("unsupported schema_version")

        def _list(key: str) -> list[dict[str, Any]]:
            val = bundle.get(key, [])
            if not isinstance(val, list) or len(val) > 5000:
                raise validation(f"bundle field '{key}' must be a list (max 5000 items)")
            if any(not isinstance(x, dict) for x in val):
                raise validation(f"bundle field '{key}' contains invalid entries")
            return val

        settings = bundle.get("settings", {})
        if not isinstance(settings, dict):
            raise validation("bundle field 'settings' must be an object")
        providers = _list("providers")
        provider_models = _list("provider_models")
        models = _list("models")
        model_prices = _list("model_prices")
        model_targets = _list("model_targets")

        now = unix_now()
        summary: dict[str, Any] = {
            "mode": mode,
            "settings_imported": 0,
            "providers_created": 0,
            "providers_updated": 0,
            "providers_disabled": 0,
            "provider_models_imported": 0,
            "models_created": 0,
            "models_updated": 0,
            "models_disabled": 0,
            "model_prices_imported": 0,
            "model_targets_imported": 0,
            "warnings": [],
        }
        known_setting_keys: set[str] = set()
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                known_setting_keys = {
                    r["key"] for r in conn.execute("SELECT key FROM settings").fetchall()
                }
                for k, v in settings.items():
                    if not isinstance(k, str) or not k.strip() or len(k) > 128:
                        raise validation(f"invalid setting entry: {k!r}")
                    if k.endswith("_enc"):
                        raise validation(f"encrypted secret setting '{k}' cannot be imported directly")
                    if k not in known_setting_keys:
                        raise validation(f"unknown setting key '{k}'")
                    if isinstance(v, bool):
                        sval = "true" if v else "false"
                    elif isinstance(v, (str, int, float)):
                        sval = str(v)
                    else:
                        raise validation(f"invalid setting value for {k!r}")
                    if len(sval) > 4096:
                        raise validation(f"setting value too large for {k!r}")
                    if k == "catalog_version":
                        continue
                    if k in (
                        "default_markup_bps",
                        "default_fixed_input_nano",
                        "default_fixed_output_nano",
                        "default_fixed_cached_input_nano",
                        "default_fixed_cache_write_nano",
                    ):
                        n = check_i64(sval, k)
                        if k == "default_markup_bps" and n > MAX_MARKUP_BPS:
                            raise validation("default_markup_bps out of range")
                        sval = str(n)
                    sval = validate_setting_value(k, sval)
                    conn.execute(
                        "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                        (k, sval, now),
                    )
                    summary["settings_imported"] += 1

                provider_ids: dict[str, int] = {}
                existing_providers = {
                    r["slug"]: r
                    for r in conn.execute("SELECT * FROM providers").fetchall()
                }
                imported_slugs = set()
                for p in providers:
                    slug = str(p.get("slug", "")).strip().lower()
                    name = str(p.get("name", "")).strip()
                    if not slug or not name:
                        raise validation(f"invalid provider entry: {slug or '?'}")
                    try:
                        base_url = validate_provider_base_url(p.get("base_url", ""))
                    except ValueError as exc:
                        raise validation(f"invalid provider entry '{slug}': {exc}") from exc
                    imported_slugs.add(slug)
                    existing = existing_providers.get(slug)
                    has_extra = "extra_headers" in p
                    extra = validate_extra_headers(p.get("extra_headers")) if has_extra else None
                    extra_json = _json_compact(extra) if extra is not None else None
                    enabled = 1 if bool(p.get("enabled", True)) else 0
                    timeout_ms = max(int(p.get("timeout_ms", 180_000) or 180_000), 1000)
                    stream_usage = 1 if bool(p.get("stream_usage", True)) else 0
                    api_key = p.get("api_key") if isinstance(p.get("api_key"), str) else None
                    if existing is None:
                        enc = self.enc_key.encrypt(api_key or "")
                        cur = conn.execute(
                            "INSERT INTO providers (name, slug, base_url, api_key_enc, kind, enabled, "
                            "timeout_ms, stream_usage, extra_headers, created_at, updated_at) "
                            "VALUES (?, ?, ?, ?, 'openai', ?, ?, ?, ?, ?, ?)",
                            (
                                name,
                                slug,
                                base_url,
                                sqlite3.Binary(enc),
                                enabled,
                                timeout_ms,
                                stream_usage,
                                extra_json,
                                now,
                                now,
                            ),
                        )
                        provider_ids[slug] = cur.lastrowid
                        summary["providers_created"] += 1
                    else:
                        provider_ids[slug] = existing["id"]
                        if api_key:
                            enc = self.enc_key.encrypt(api_key)
                            conn.execute(
                                "UPDATE providers SET name = ?, base_url = ?, api_key_enc = ?, enabled = ?, "
                                "timeout_ms = ?, stream_usage = ?, extra_headers = ?, updated_at = ? WHERE id = ?",
                                (
                                    name,
                                    base_url,
                                    sqlite3.Binary(enc),
                                    enabled,
                                    timeout_ms,
                                    stream_usage,
                                    extra_json if has_extra else existing["extra_headers"],
                                    now,
                                    existing["id"],
                                ),
                            )
                        else:
                            conn.execute(
                                "UPDATE providers SET name = ?, base_url = ?, enabled = ?, timeout_ms = ?, "
                                "stream_usage = ?, extra_headers = ?, updated_at = ? WHERE id = ?",
                                (
                                    name,
                                    base_url,
                                    enabled,
                                    timeout_ms,
                                    stream_usage,
                                    extra_json if has_extra else existing["extra_headers"],
                                    now,
                                    existing["id"],
                                ),
                            )
                        summary["providers_updated"] += 1
                if mode == "replace_config":
                    for slug, row in existing_providers.items():
                        if slug not in imported_slugs and row["enabled"]:
                            conn.execute(
                                "UPDATE providers SET enabled = 0, updated_at = ? WHERE id = ?",
                                (now, row["id"]),
                            )
                            summary["providers_disabled"] += 1

                provider_model_ids: dict[tuple[str, str], int] = {}
                existing_pms = {
                    (r["provider_id"], r["upstream_model_id"]): r["id"]
                    for r in conn.execute("SELECT id, provider_id, upstream_model_id FROM provider_models")
                }
                for pm in provider_models:
                    pslug = str(pm.get("provider_slug", "")).strip().lower()
                    upstream = str(pm.get("upstream_model_id", "")).strip()
                    if not pslug or not upstream:
                        raise validation("provider_model entries need provider_slug and upstream_model_id")
                    pid = provider_ids.get(pslug)
                    if pid is None:
                        pid_row = conn.execute(
                            "SELECT id FROM providers WHERE slug = ?", (pslug,)
                        ).fetchone()
                        if pid_row is None:
                            summary["warnings"].append(f"skipped provider_model for unknown provider {pslug}")
                            continue
                        pid = pid_row["id"]
                    rates = rates_dict(
                        check_i64(pm.get("cost_input_nano", 0) or 0, "cost_input_nano"),
                        check_i64(pm.get("cost_output_nano", 0) or 0, "cost_output_nano"),
                        check_i64(pm.get("cost_cached_input_nano", 0) or 0, "cost_cached_input_nano"),
                        check_i64(pm.get("cost_cache_write_nano", 0) or 0, "cost_cache_write_nano"),
                    )
                    source = pm.get("cost_source") if pm.get("cost_source") in ("manual", "synced") else "manual"
                    enabled = 1 if bool(pm.get("enabled", True)) else 0
                    ctx = pm.get("context_length")
                    max_out = pm.get("max_output_tokens")
                    eff = int(pm.get("cost_effective_from") or now)
                    existing_pm_id = existing_pms.get((pid, upstream))
                    if existing_pm_id is None:
                        cur = conn.execute(
                            "INSERT INTO provider_models (provider_id, upstream_model_id, enabled, context_length, "
                            "max_output_tokens, cost_input_nano, cost_output_nano, cost_cached_input_nano, "
                            "cost_cache_write_nano, cost_source, cost_effective_from) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                pid,
                                upstream,
                                enabled,
                                ctx,
                                max_out,
                                rates["input_nano"],
                                rates["output_nano"],
                                rates["cached_input_nano"],
                                rates["cache_write_nano"],
                                source,
                                eff,
                            ),
                        )
                        existing_pm_id = cur.lastrowid
                    else:
                        conn.execute(
                            "UPDATE provider_models SET enabled = ?, context_length = ?, max_output_tokens = ?, "
                            "cost_input_nano = ?, cost_output_nano = ?, cost_cached_input_nano = ?, "
                            "cost_cache_write_nano = ?, cost_source = ?, cost_effective_from = ? WHERE id = ?",
                            (
                                enabled,
                                ctx,
                                max_out,
                                rates["input_nano"],
                                rates["output_nano"],
                                rates["cached_input_nano"],
                                rates["cache_write_nano"],
                                source,
                                eff,
                                existing_pm_id,
                            ),
                        )
                    provider_model_ids[(pslug, upstream)] = existing_pm_id
                    summary["provider_models_imported"] += 1

                model_ids: dict[str, int] = {}
                existing_models = {
                    r["slug"]: r for r in conn.execute("SELECT id, slug, enabled FROM models").fetchall()
                }
                imported_model_slugs = set()
                for m in models:
                    slug = validate_model_slug(m.get("slug"))
                    display_name = str(m.get("display_name", "")).strip()
                    if not display_name:
                        raise validation(f"invalid model entry: {slug or '?'}")
                    imported_model_slugs.add(slug)
                    caps = m.get("capabilities", {})
                    caps_json = caps if isinstance(caps, str) else _json_compact(caps or {})
                    fixed = self._normalise_fixed_overrides(m.get("fixed_markup"))
                    imp_markup = m.get("markup_bps")
                    if imp_markup is not None:
                        imp_markup = check_i64(imp_markup, "markup_bps")
                        if imp_markup > MAX_MARKUP_BPS:
                            raise validation("markup_bps out of range")
                    basis = m.get("auto_price_basis") if m.get("auto_price_basis") in ("max", "weighted") else "max"
                    fields = (
                        display_name,
                        m.get("description"),
                        m.get("context_length"),
                        m.get("max_output_tokens"),
                        caps_json,
                        m.get("deprecation_date"),
                        1 if bool(m.get("auto_markup_enabled", False)) else 0,
                        imp_markup,
                        fixed["input_nano"],
                        fixed["output_nano"],
                        fixed["cached_input_nano"],
                        fixed["cache_write_nano"],
                        basis,
                        1 if bool(m.get("enabled", True)) else 0,
                        int(m.get("sort_order", 0) or 0),
                        now,
                    )
                    existing = existing_models.get(slug)
                    if existing is None:
                        cur = conn.execute(
                            "INSERT INTO models (display_name, description, context_length, max_output_tokens, "
                            "capabilities, deprecation_date, auto_markup_enabled, markup_bps, "
                            "fixed_markup_input_nano, fixed_markup_output_nano, fixed_markup_cached_input_nano, "
                            "fixed_markup_cache_write_nano, auto_price_basis, enabled, sort_order, updated_at, "
                            "slug, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (*fields, slug, now),
                        )
                        model_ids[slug] = cur.lastrowid
                        summary["models_created"] += 1
                    else:
                        model_ids[slug] = existing["id"]
                        conn.execute(
                            "UPDATE models SET display_name = ?, description = ?, context_length = ?, "
                            "max_output_tokens = ?, capabilities = ?, deprecation_date = ?, "
                            "auto_markup_enabled = ?, markup_bps = ?, fixed_markup_input_nano = ?, "
                            "fixed_markup_output_nano = ?, fixed_markup_cached_input_nano = ?, "
                            "fixed_markup_cache_write_nano = ?, auto_price_basis = ?, enabled = ?, "
                            "sort_order = ?, updated_at = ? WHERE id = ?",
                            (*fields, existing["id"]),
                        )
                        summary["models_updated"] += 1
                    conn.execute(
                        "INSERT INTO model_markup_toggles (model_id, percentage_enabled, fixed_enabled) "
                        "VALUES (?, ?, ?) ON CONFLICT(model_id) DO UPDATE SET "
                        "percentage_enabled = excluded.percentage_enabled, "
                        "fixed_enabled = excluded.fixed_enabled",
                        (
                            model_ids[slug],
                            1 if bool(m.get("percentage_markup_enabled", True)) else 0,
                            1 if bool(m.get("fixed_markup_enabled", True)) else 0,
                        ),
                    )
                if mode == "replace_config":
                    for slug, row in existing_models.items():
                        if slug not in imported_model_slugs and row["enabled"]:
                            conn.execute(
                                "UPDATE models SET enabled = 0, updated_at = ? WHERE id = ?",
                                (now, row["id"]),
                            )
                            summary["models_disabled"] += 1

                existing_prices = {
                    (r["model_id"], r["effective_from"])
                    for r in conn.execute("SELECT model_id, effective_from FROM model_prices")
                }
                for price in model_prices:
                    slug = str(price.get("model_slug", "")).strip()
                    mid = model_ids.get(slug)
                    if mid is None:
                        row = conn.execute("SELECT id FROM models WHERE slug = ?", (slug,)).fetchone()
                        if row is None:
                            continue
                        mid = row["id"]
                    eff = check_i64(price.get("effective_from") or now, "effective_from")
                    if (mid, eff) in existing_prices:
                        continue
                    pm_bps = price.get("markup_bps")
                    if pm_bps is not None:
                        pm_bps = check_i64(pm_bps, "markup_bps")
                        if pm_bps > MAX_MARKUP_BPS:
                            raise validation("markup_bps out of range")
                    fixed_price_vals = []
                    for fk in (
                        "fixed_input_nano",
                        "fixed_output_nano",
                        "fixed_cached_input_nano",
                        "fixed_cache_write_nano",
                    ):
                        fv = price.get(fk)
                        fixed_price_vals.append(check_i64(fv, fk) if fv is not None else None)
                    conn.execute(
                        "INSERT INTO model_prices (model_id, input_nano, output_nano, cached_input_nano, "
                        "cache_write_nano, source, markup_bps, fixed_input_nano, fixed_output_nano, "
                        "fixed_cached_input_nano, fixed_cache_write_nano, effective_from, created_by, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            mid,
                            check_i64(price.get("input_nano", 0) or 0, "input_nano"),
                            check_i64(price.get("output_nano", 0) or 0, "output_nano"),
                            check_i64(price.get("cached_input_nano", 0) or 0, "cached_input_nano"),
                            check_i64(price.get("cache_write_nano", 0) or 0, "cache_write_nano"),
                            price.get("source")
                            if price.get("source") in ("manual", "auto_markup", "import")
                            else "import",
                            pm_bps,
                            fixed_price_vals[0],
                            fixed_price_vals[1],
                            fixed_price_vals[2],
                            fixed_price_vals[3],
                            eff,
                            actor_admin_id,
                            now,
                        ),
                    )
                    existing_prices.add((mid, eff))
                    summary["model_prices_imported"] += 1

                for target in model_targets:
                    mslug = str(target.get("model_slug", "")).strip()
                    pslug = str(target.get("provider_slug", "")).strip().lower()
                    upstream = str(target.get("upstream_model_id", "")).strip()
                    mid = model_ids.get(mslug)
                    if mid is None:
                        row = conn.execute("SELECT id FROM models WHERE slug = ?", (mslug,)).fetchone()
                        mid = row["id"] if row else None
                    pm_id = provider_model_ids.get((pslug, upstream))
                    if pm_id is None:
                        row = conn.execute(
                            "SELECT pm.id FROM provider_models pm JOIN providers p ON p.id = pm.provider_id "
                            "WHERE p.slug = ? AND pm.upstream_model_id = ?",
                            (pslug, upstream),
                        ).fetchone()
                        pm_id = row["id"] if row else None
                    if mid is None or pm_id is None:
                        summary["warnings"].append(
                            f"skipped target for {mslug} -> {pslug}/{upstream}"
                        )
                        continue
                    weight = max(0, min(int(target.get("weight", 100) or 100), 100))
                    conn.execute(
                        "INSERT INTO model_targets (model_id, provider_model_id, weight, priority, enabled, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(model_id, provider_model_id) DO UPDATE SET "
                        "weight = excluded.weight, priority = excluded.priority, enabled = excluded.enabled",
                        (
                            mid,
                            pm_id,
                            weight,
                            int(target.get("priority", 0) or 0),
                            1 if bool(target.get("enabled", True)) else 0,
                            now,
                        ),
                    )
                    summary["model_targets_imported"] += 1

                reprice = self._recompute_auto_markup_prices_tx(conn, actor_admin_id, now)
                summary["reprice"] = reprice
                self._bump_catalog_version_tx(conn, now)
                if mode == "dry_run":
                    conn.execute("ROLLBACK")
                else:
                    self._insert_audit_tx(
                        conn,
                        actor_admin_id,
                        "config.import",
                        "config",
                        None,
                        _json_compact(summary),
                        ip,
                        now,
                    )
                    conn.execute("COMMIT")
            except StoreError:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            except Exception as exc:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise validation(f"import failed: {exc}") from exc
        return summary

    # ── Crypto payments / billing ───────────────────────────────────────────

    @staticmethod
    def _map_crypto_invoice_row(r: sqlite3.Row) -> dict[str, Any]:
        keys = r.keys()
        return {
            "id": r["id"],
            "invoice_ref": r["invoice_ref"],
            "user_id": r["user_id"],
            "amount_nano": int(r["amount_nano"]),
            "currency": r["currency"],
            "crypto_currency": r["crypto_currency"],
            "provider": r["provider"],
            "provider_invoice_id": r["provider_invoice_id"],
            "payment_address": r["payment_address"],
            "checkout_url": r["checkout_url"],
            "status": r["status"],
            "tx_hash": r["tx_hash"],
            "confirmations": int(r["confirmations"]),
            "amount_crypto": r["amount_crypto"],
            "created_at": r["created_at"],
            "expires_at": r["expires_at"],
            "paid_at": r["paid_at"],
            "updated_at": r["updated_at"],
            **(
                {"user_email": r["user_email"]}
                if "user_email" in keys
                else {}
            ),
        }

    def _decrypt_setting_secret(self, raw: dict[str, str], key: str) -> str:
        value = (raw.get(key) or "").strip()
        if not value:
            return ""
        try:
            return self.enc_key.decrypt(base64.b64decode(value.encode("ascii")))
        except Exception:
            return ""

    def get_crypto_settings(self, include_secrets: bool = False) -> dict[str, Any]:
        """Returns crypto payment gateway config; secrets are decrypted only when requested."""
        raw = self.get_all_settings()
        out: dict[str, Any] = {
            "enabled": (raw.get("crypto_payments_enabled") or "false").strip().lower()
            in ("true", "1", "yes", "on"),
            "provider": raw.get("crypto_provider") or "manual",
            "payout_address": raw.get("crypto_payout_address") or "",
            "accepted_currencies": raw.get("crypto_accepted_currencies") or "USDT,USDC,BTC,ETH",
            "api_base_url": raw.get("crypto_api_base_url") or "https://api.nowpayments.io/v1",
            "public_base_url": raw.get("crypto_public_base_url") or "",
            "invoice_ttl_min": int(raw.get("crypto_invoice_ttl_min") or "60"),
            "min_topup_nano": int(raw.get("crypto_min_topup_nano") or "1000000000"),
            "max_topup_nano": int(raw.get("crypto_max_topup_nano") or "100000000000000"),
            "has_api_key": bool((raw.get("crypto_api_key_enc") or "").strip()),
            "has_webhook_secret": bool((raw.get("crypto_webhook_secret_enc") or "").strip()),
        }
        if include_secrets:
            out["api_key"] = self._decrypt_setting_secret(raw, "crypto_api_key_enc")
            out["webhook_secret"] = self._decrypt_setting_secret(raw, "crypto_webhook_secret_enc")
        return out

    def update_crypto_settings(
        self, actor_admin_id: int, updates: dict[str, Any], ip: str | None = None
    ) -> dict[str, Any]:
        """Updates crypto gateway settings (encrypting API key & webhook secret at rest)."""
        pairs: list[tuple[str, str]] = []
        if "enabled" in updates and updates["enabled"] is not None:
            pairs.append(("crypto_payments_enabled", "true" if bool(updates["enabled"]) else "false"))
        if updates.get("provider") is not None:
            provider = str(updates["provider"]).strip().lower()
            if provider not in ("manual", "nowpayments"):
                raise validation("crypto provider must be 'manual' or 'nowpayments'")
            pairs.append(("crypto_provider", provider))
        if updates.get("payout_address") is not None:
            addr = str(updates["payout_address"]).strip()
            if len(addr) > 256:
                raise validation("payout address is too long")
            pairs.append(("crypto_payout_address", addr))
        if updates.get("accepted_currencies") is not None:
            raw_list = updates["accepted_currencies"]
            if not isinstance(raw_list, str):
                raise validation("accepted currencies must be a comma-separated string")
            currencies = []
            for part in raw_list.split(","):
                code = re_currency(part)
                if code and code not in currencies:
                    currencies.append(code)
            if not currencies:
                raise validation("at least one accepted currency is required")
            pairs.append(("crypto_accepted_currencies", ",".join(currencies)))
        if updates.get("api_base_url") is not None:
            url = str(updates["api_base_url"]).strip().rstrip("/")
            try:
                url = validate_public_url(url, "api_base_url") or "https://api.nowpayments.io/v1"
            except ValueError as exc:
                raise validation(str(exc)) from exc
            pairs.append(("crypto_api_base_url", url))
        if updates.get("public_base_url") is not None:
            url = str(updates["public_base_url"]).strip().rstrip("/")
            try:
                url = validate_public_url(url, "public_base_url")
            except ValueError as exc:
                raise validation(str(exc)) from exc
            pairs.append(("crypto_public_base_url", url))
        if updates.get("invoice_ttl_min") is not None:
            ttl = check_i64(updates["invoice_ttl_min"], "invoice_ttl_min")
            if ttl < 5 or ttl > 10080:
                raise validation("invoice_ttl_min must be between 5 and 10080 minutes")
            pairs.append(("crypto_invoice_ttl_min", str(ttl)))
        if updates.get("min_topup_nano") is not None:
            val = check_i64(updates["min_topup_nano"], "min_topup_nano")
            if val <= 0:
                raise validation("min_topup_nano must be positive")
            pairs.append(("crypto_min_topup_nano", str(val)))
        if updates.get("max_topup_nano") is not None:
            val = check_i64(updates["max_topup_nano"], "max_topup_nano")
            if val <= 0:
                raise validation("max_topup_nano must be positive")
            pairs.append(("crypto_max_topup_nano", str(val)))
        if updates.get("min_topup_usd") is not None:
            try:
                val = parse_usd_to_nano(str(updates["min_topup_usd"]))
            except Exception as exc:
                raise validation(str(exc)) from exc
            if val <= 0:
                raise validation("min top-up must be positive")
            pairs.append(("crypto_min_topup_nano", str(val)))
        if updates.get("max_topup_usd") is not None:
            try:
                val = parse_usd_to_nano(str(updates["max_topup_usd"]))
            except Exception as exc:
                raise validation(str(exc)) from exc
            if val <= 0:
                raise validation("max top-up must be positive")
            pairs.append(("crypto_max_topup_nano", str(val)))
        if updates.get("api_key"):
            api_key = str(updates["api_key"]).strip()
            if api_key:
                if len(api_key) > 1024:
                    raise validation("api_key is too long")
                enc = base64.b64encode(self.enc_key.encrypt(api_key)).decode("ascii")
                pairs.append(("crypto_api_key_enc", enc))
        if updates.get("webhook_secret"):
            secret = str(updates["webhook_secret"]).strip()
            if secret:
                if len(secret) > 1024:
                    raise validation("webhook_secret is too long")
                enc = base64.b64encode(self.enc_key.encrypt(secret)).decode("ascii")
                pairs.append(("crypto_webhook_secret_enc", enc))
        if updates.get("clear_api_key"):
            pairs.append(("crypto_api_key_enc", ""))
        if updates.get("clear_webhook_secret"):
            pairs.append(("crypto_webhook_secret_enc", ""))
        if pairs:
            combined = self.get_all_settings()
            for k, v in pairs:
                combined[k] = v
            try:
                eff_min = int(combined.get("crypto_min_topup_nano") or "0")
                eff_max = int(combined.get("crypto_max_topup_nano") or "0")
            except (TypeError, ValueError):
                eff_min, eff_max = 0, 1
            if eff_min > eff_max:
                raise validation("minimum top-up cannot exceed maximum top-up")
        now = unix_now()
        if pairs:
            with self.db.connect() as conn, transaction(conn):
                for k, v in pairs:
                    conn.execute(
                        "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                        (k, v, now),
                    )
                self._bump_catalog_version_tx(conn, now)
                safe_pairs = [(k, ("***" if k.endswith("_enc") and v else v)) for k, v in pairs]
                self._insert_audit_tx(
                    conn, actor_admin_id, "settings.crypto_update", "settings", None,
                    _json_compact({"keys": [[k, v] for k, v in safe_pairs]}), ip, now,
                )
        return self.get_crypto_settings()

    def create_crypto_invoice(
        self,
        user_id: int,
        invoice_ref: str,
        amount_nano: int,
        crypto_currency: str,
        provider: str,
        provider_invoice_id: str | None = None,
        payment_address: str | None = None,
        checkout_url: str | None = None,
        amount_crypto: str | None = None,
        expires_at: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        amount_nano = check_i64(amount_nano, "amount_nano")
        if amount_nano <= 0:
            raise validation("invoice amount must be positive")
        currency = re_currency(crypto_currency)
        if not currency:
            raise validation("invalid crypto currency")
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            if conn.execute("SELECT id FROM users WHERE id = ?", (user_id,)).fetchone() is None:
                raise not_found("user not found")
            conn.execute(
                "INSERT INTO crypto_invoices (invoice_ref, user_id, amount_nano, currency, crypto_currency, "
                "provider, provider_invoice_id, payment_address, checkout_url, status, amount_crypto, metadata, "
                "created_at, expires_at, updated_at) "
                "VALUES (?, ?, ?, 'USD', ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?)",
                (
                    invoice_ref, user_id, amount_nano, currency, provider, provider_invoice_id,
                    payment_address, checkout_url, amount_crypto,
                    _json_compact(metadata) if metadata is not None else None,
                    now, expires_at if expires_at is not None else now + 3600, now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM crypto_invoices WHERE invoice_ref = ?", (invoice_ref,)
            ).fetchone()
        return self._map_crypto_invoice_row(row)

    def update_crypto_invoice_gateway_fields(
        self,
        invoice_ref: str,
        provider_invoice_id: str | None = None,
        payment_address: str | None = None,
        checkout_url: str | None = None,
        amount_crypto: str | None = None,
    ) -> dict[str, Any]:
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            cur = conn.execute(
                "UPDATE crypto_invoices SET provider_invoice_id = COALESCE(?, provider_invoice_id), "
                "payment_address = COALESCE(?, payment_address), checkout_url = COALESCE(?, checkout_url), "
                "amount_crypto = COALESCE(?, amount_crypto), updated_at = ? WHERE invoice_ref = ?",
                (provider_invoice_id, payment_address, checkout_url, amount_crypto, now, invoice_ref),
            )
            if cur.rowcount == 0:
                raise not_found("invoice not found")
            row = conn.execute(
                "SELECT * FROM crypto_invoices WHERE invoice_ref = ?", (invoice_ref,)
            ).fetchone()
        return self._map_crypto_invoice_row(row)

    def list_crypto_invoices_for_user(self, user_id: int, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM crypto_invoices WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()
        return [self._map_crypto_invoice_row(r) for r in rows]

    def get_crypto_invoice_by_ref(self, invoice_ref: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM crypto_invoices WHERE invoice_ref = ?", (invoice_ref.strip(),)
            ).fetchone()
        return self._map_crypto_invoice_row(row) if row else None

    def get_crypto_invoice_for_user(self, user_id: int, invoice_ref: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM crypto_invoices WHERE invoice_ref = ? AND user_id = ?",
                (invoice_ref.strip(), user_id),
            ).fetchone()
        if row is None:
            raise not_found("invoice not found")
        return self._map_crypto_invoice_row(row)

    def list_crypto_invoices_admin(self, limit: int = 200) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 1000))
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT i.*, u.email AS user_email FROM crypto_invoices i "
                "JOIN users u ON u.id = i.user_id ORDER BY i.id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._map_crypto_invoice_row(r) for r in rows]

    def submit_crypto_tx_hash(self, user_id: int, invoice_ref: str, tx_hash: str) -> dict[str, Any]:
        clean = tx_hash.strip()
        if not clean or len(clean) < 8 or len(clean) > 160 or not all(c.isalnum() or c in ":_-" for c in clean):
            raise validation("invalid transaction hash")
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            row = conn.execute(
                "SELECT * FROM crypto_invoices WHERE invoice_ref = ? AND user_id = ?",
                (invoice_ref.strip(), user_id),
            ).fetchone()
            if row is None:
                raise not_found("invoice not found")
            if row["status"] in ("paid", "canceled", "expired"):
                raise validation(f"invoice is {row['status']} and cannot accept a transaction hash")
            conn.execute(
                "UPDATE crypto_invoices SET tx_hash = ?, status = 'confirming', updated_at = ? "
                "WHERE id = ?",
                (clean, now, row["id"]),
            )
            row = conn.execute("SELECT * FROM crypto_invoices WHERE id = ?", (row["id"],)).fetchone()
        return self._map_crypto_invoice_row(row)

    def mark_crypto_invoice_paid(
        self,
        invoice_ref: str,
        provider_payment_id: str | None = None,
        tx_hash: str | None = None,
        amount_crypto: str | None = None,
        confirmations: int | None = None,
        actor_admin_id: int | None = None,
        ip: str | None = None,
    ) -> dict[str, Any]:
        """Marks an invoice paid and credits the user's wallet exactly once (ledger invariant).

        Idempotent via `ledger_entries.idempotency_key = 'crypto_invoice:<ref>'`: duplicate
        webhooks return the paid invoice without double-crediting.
        """
        now = unix_now()
        ref = invoice_ref.strip()
        with self.db.connect() as conn, transaction(conn):
            inv = conn.execute(
                "SELECT * FROM crypto_invoices WHERE invoice_ref = ?", (ref,)
            ).fetchone()
            if inv is None:
                raise not_found("invoice not found")
            if inv["status"] in ("canceled", "expired", "failed") and actor_admin_id is None:
                raise validation(f"invoice is {inv['status']}")
            idem = f"crypto_invoice:{ref}"
            ledger = conn.execute(
                "SELECT id FROM ledger_entries WHERE idempotency_key = ?", (idem,)
            ).fetchone()
            if ledger is None:
                w = conn.execute(
                    "SELECT available_nano, reserved_nano, lifetime_topped_up_nano, "
                    "lifetime_spent_nano FROM wallets WHERE user_id = ?",
                    (inv["user_id"],),
                ).fetchone()
                if w is None:
                    raise not_found("wallet not found")
                amount = int(inv["amount_nano"])
                new_avail = int(w["available_nano"]) + amount
                if new_avail > I64_MAX:
                    raise validation("wallet overflow")
                new_topped = int(w["lifetime_topped_up_nano"]) + amount
                balance_after = new_avail + int(w["reserved_nano"])
                conn.execute(
                    "UPDATE wallets SET available_nano = ?, lifetime_topped_up_nano = ?, updated_at = ? "
                    "WHERE user_id = ?",
                    (new_avail, new_topped, now, inv["user_id"]),
                )
                cur = conn.execute(
                    "INSERT INTO ledger_entries (user_id, kind, amount_nano, balance_after_nano, "
                    "topup_id, idempotency_key, description, admin_id, created_at) "
                    "VALUES (?, 'topup', ?, ?, ?, ?, ?, ?, ?)",
                    (
                        inv["user_id"], amount, balance_after, ref, idem,
                        f"Crypto payment {ref} ({inv['crypto_currency']})",
                        actor_admin_id, now,
                    ),
                )
                ledger_id = cur.lastrowid
            else:
                ledger_id = ledger["id"]
            conn.execute(
                "UPDATE crypto_invoices SET status = 'paid', paid_at = COALESCE(paid_at, ?), "
                "updated_at = ?, ledger_entry_id = ?, "
                "provider_invoice_id = COALESCE(?, provider_invoice_id), "
                "tx_hash = COALESCE(?, tx_hash), "
                "amount_crypto = COALESCE(?, amount_crypto), "
                "confirmations = CASE WHEN ? IS NOT NULL THEN MAX(confirmations, ?) ELSE confirmations END "
                "WHERE id = ?",
                (
                    now, now, ledger_id, provider_payment_id, tx_hash, amount_crypto,
                    confirmations, confirmations if confirmations is not None else 0, inv["id"],
                ),
            )
            if actor_admin_id is not None:
                self._insert_audit_tx(
                    conn, actor_admin_id, "crypto.invoice_paid", "crypto_invoice", ref,
                    _json_compact({"user_id": inv["user_id"], "amount_nano": inv["amount_nano"]}),
                    ip, now,
                )
            row = conn.execute("SELECT * FROM crypto_invoices WHERE id = ?", (inv["id"],)).fetchone()
        return self._map_crypto_invoice_row(row)

    def set_crypto_invoice_status(
        self,
        invoice_ref: str,
        status: str,
        actor_admin_id: int | None = None,
        ip: str | None = None,
    ) -> dict[str, Any]:
        if status not in ("pending", "confirming", "expired", "failed", "canceled"):
            raise validation("invalid invoice status")
        now = unix_now()
        with self.db.connect() as conn, transaction(conn):
            row = conn.execute(
                "SELECT * FROM crypto_invoices WHERE invoice_ref = ?", (invoice_ref.strip(),)
            ).fetchone()
            if row is None:
                raise not_found("invoice not found")
            if row["status"] == "paid":
                raise validation("paid invoices cannot change status")
            conn.execute(
                "UPDATE crypto_invoices SET status = ?, updated_at = ? WHERE id = ?",
                (status, now, row["id"]),
            )
            if actor_admin_id is not None:
                self._insert_audit_tx(
                    conn, actor_admin_id, "crypto.invoice_status", "crypto_invoice",
                    row["invoice_ref"], _json_compact({"status": status}), ip, now,
                )
            row = conn.execute("SELECT * FROM crypto_invoices WHERE id = ?", (row["id"],)).fetchone()
        return self._map_crypto_invoice_row(row)

    def record_crypto_webhook_event(
        self, provider: str, event_id: str | None, invoice_ref: str | None, payload: str
    ) -> None:
        with self.db.connect() as conn, transaction(conn):
            conn.execute(
                "INSERT OR IGNORE INTO crypto_webhook_events (provider, event_id, invoice_ref, payload, received_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (provider, event_id, invoice_ref, payload, unix_now()),
            )

    def list_user_transactions(self, user_id: int, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT id, kind, amount_nano, balance_after_nano, description, topup_id, created_at "
                "FROM ledger_entries WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "kind": r["kind"],
                "amount_nano": int(r["amount_nano"]),
                "balance_after_nano": int(r["balance_after_nano"]),
                "description": r["description"],
                "topup_id": r["topup_id"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def list_enabled_public_models_for_landing(
        self, user_id: int | None = None
    ) -> list[dict[str, Any]]:
        """Builds landing/catalog view from enabled models the viewer may see.

        Anonymously only `public` models are returned. A signed-in user also sees `restricted`
        models explicitly granted to their user ID via `model_access`.
        """
        now = unix_now()
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT m.id, m.slug, m.display_name, m.description, m.context_length, m.max_output_tokens, "
                "b.logo_url AS model_logo_url, b.vendor_name AS model_vendor_name "
                "FROM models m LEFT JOIN model_visibility v ON v.model_id = m.id "
                "LEFT JOIN model_branding b ON b.model_id = m.id "
                "WHERE m.enabled = 1 AND (COALESCE(v.visibility, 'public') = 'public' "
                "OR (? IS NOT NULL AND EXISTS (SELECT 1 FROM model_access ma "
                "WHERE ma.model_id = m.id AND ma.user_id = ?))) "
                "ORDER BY m.sort_order ASC, m.id ASC",
                (user_id, user_id),
            ).fetchall()
            out = []
            for r in rows:
                pr = conn.execute(
                    "SELECT input_nano, output_nano, cached_input_nano, cache_write_nano FROM model_prices "
                    "WHERE model_id = ? AND effective_from <= ? ORDER BY effective_from DESC, id DESC LIMIT 1",
                    (r["id"], now),
                ).fetchone()
                sell = (
                    rates_dict(
                        pr["input_nano"],
                        pr["output_nano"],
                        pr["cached_input_nano"],
                        pr["cache_write_nano"],
                    )
                    if pr
                    else zero_rates()
                )
                out.append(
                    {
                        **{
                            "id": r["slug"],
                            "slug": r["slug"],
                            "display_name": r["display_name"],
                            "description": r["description"],
                            "context_length": r["context_length"],
                            "max_output_tokens": r["max_output_tokens"],
                            "logo_url": r["model_logo_url"] or "",
                            "vendor_name": r["model_vendor_name"] or "",
                        },
                        "current_sell": sell,
                    }
                )
        return out
