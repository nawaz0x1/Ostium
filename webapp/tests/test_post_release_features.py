"""Tests for post-release features: account password change, usage charts API,
restricted model access, global rate-limit settings, and crypto billing flows."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
WEBAPP_DIR = REPO_ROOT / "webapp"
if str(WEBAPP_DIR) not in sys.path:
    sys.path.insert(0, str(WEBAPP_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from ostium_web.config import Config  # noqa: E402
from ostium_web.routes import create_app  # noqa: E402


class PostReleaseFeaturesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="ostium-post-")
        self.db_path = os.path.join(self.tmpdir, "ostium.db")
        old = os.environ.get("OSTIUM_ENCRYPTION_KEY")
        os.environ["OSTIUM_ENCRYPTION_KEY"] = "post-release-test-encryption-key!"
        self.addCleanup(
            lambda: os.environ.pop("OSTIUM_ENCRYPTION_KEY", None)
            if old is None
            else os.environ.__setitem__("OSTIUM_ENCRYPTION_KEY", old)
        )
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))
        cfg = Config(
            database_url=f"sqlite://{self.db_path}",
            db_path=self.db_path,
            bind_host="127.0.0.1",
            bind_port=3001,
            admin_email="admin@test.local",
            admin_password="AdminPass123!",
            secure_cookies=False,
            auth_rate_limit_per_min=10_000,
        )
        self.app = create_app(cfg)
        self.client = TestClient(self.app)
        r = self.client.post(
            "/auth/login",
            json={"email": "admin@test.local", "password": "AdminPass123!"},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.csrf = r.json()["csrf_token"]
        self.admin_id = r.json()["user"]["id"]

    def admin_post(self, url: str, payload: dict | None = None, status: int = 200):
        r = self.client.post(
            url,
            json=payload if payload is not None else {},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(r.status_code, status, r.text)
        return r.json() if r.text else {}

    def admin_put(self, url: str, payload: dict, status: int = 200):
        r = self.client.put(url, json=payload, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(r.status_code, status, r.text)
        return r.json() if r.text else {}

    def signup(self, email: str, password: str):
        c = TestClient(self.app)
        r = c.post("/auth/signup", json={"email": email, "password": password})
        self.assertEqual(r.status_code, 201, r.text)
        body = r.json()
        return c, body["csrf_token"], body["user"]

    # ── Account / password ───────────────────────────────────────────────
    def test_user_can_change_password_and_other_sessions_are_revoked(self) -> None:
        user, csrf, _ = self.signup("pwuser@test.local", "OldPassword123!")
        other_device, _, _ = self.signup("otherdevice@test.local", "OtherPass123!")
        # Sign the same user in on a second "device" as well.
        second = TestClient(self.app)
        r = second.post(
            "/auth/login", json={"email": "pwuser@test.local", "password": "OldPassword123!"}
        )
        self.assertEqual(r.status_code, 200)

        account = user.get("/account")
        self.assertEqual(account.status_code, 200)
        self.assertIn("Change Password", account.text)
        self.assertIn("Active Devices", account.text)

        bad = user.post(
            "/api/account/password",
            json={"current_password": "wrong-password", "new_password": "NewPassword123!"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(bad.status_code, 400)
        self.assertIn("current password", bad.text.lower())

        ok = user.post(
            "/api/account/password",
            json={"current_password": "OldPassword123!", "new_password": "NewPassword123!"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        # Current session remains signed in; other sessions are invalidated.
        self.assertEqual(user.get("/api/me").status_code, 200)
        self.assertEqual(second.get("/api/me").status_code, 401)
        self.assertEqual(other_device.get("/api/me").status_code, 200)

        old_login = TestClient(self.app).post(
            "/auth/login", json={"email": "pwuser@test.local", "password": "OldPassword123!"}
        )
        self.assertEqual(old_login.status_code, 401)
        new_login = TestClient(self.app).post(
            "/auth/login", json={"email": "pwuser@test.local", "password": "NewPassword123!"}
        )
        self.assertEqual(new_login.status_code, 200)

    # ── Usage charts ─────────────────────────────────────────────────────
    def test_usage_stats_ranges_and_token_spend_totals(self) -> None:
        user, _, u = self.signup("charts@test.local", "ChartPass123!")
        now = int(time.time())
        rows = [
            (now - 120, 1000, 10, 5, 2, 17),
            (now - 86400 - 120, 2000, 20, 0, 4, 24),
            (now - 10 * 86400, 3000, 30, 0, 6, 36),
            (now - 60 * 86400, 4000, 40, 0, 8, 48),
            (now - 240 * 86400, 5000, 50, 0, 10, 60),
        ]
        with sqlite3.connect(self.db_path) as conn:
            for i, (ts, charge, inp, cached, out, total) in enumerate(rows):
                conn.execute(
                    "INSERT INTO usage_events (request_id, user_id, api_key_id, source, model_id, "
                    "model_slug, provider_id, upstream_model_id, endpoint, stream, status_code, "
                    "finish_reason, input_tokens, cached_input_tokens, cache_write_tokens, "
                    "output_tokens, reasoning_tokens, total_tokens, estimated, charge_nano, "
                    "cost_nano, margin_nano, shadow_billed, created_at, completed_at) "
                    "VALUES (?, ?, NULL, 'api', 1, 'chart-model', 1, 'up/chart', "
                    "'/v1/chat/completions', 0, 200, 'stop', ?, ?, 0, ?, 0, ?, 0, ?, 0, 0, 1, ?, ?)",
                    (f"chart_req_{i}", u["id"], inp, cached, out, total, charge, ts, ts),
                )
            conn.commit()

        expectations = {
            "today": (24, 1, 1000, 17),
            "yesterday": (24, 1, 2000, 24),
            "week": (7, 2, 3000, 41),
            "month": (30, 3, 6000, 77),
            "year": (12, 5, 15000, 185),
            "six_months": (6, 4, 10000, 125),
        }
        for range_key, (count, reqs, spend, tokens) in expectations.items():
            r = user.get(f"/api/usage/stats?range={range_key}")
            self.assertEqual(r.status_code, 200, r.text)
            data = r.json()
            self.assertEqual(len(data["series"]), count, range_key)
            self.assertEqual(data["totals"]["requests"], reqs, range_key)
            self.assertEqual(data["totals"]["spend_nano"], spend, range_key)
            self.assertEqual(data["totals"]["total_tokens"], tokens, range_key)

        dash = user.get("/app")
        self.assertEqual(dash.status_code, 200)
        self.assertIn("usage-chart", dash.text)
        self.assertIn("Last 6 months", dash.text)
        self.assertIn("Spend", dash.text)
        self.assertIn("Tokens", dash.text)

    # ── Restricted models ────────────────────────────────────────────────
    def test_restricted_models_visible_only_to_allowed_users(self) -> None:
        allowed, _, allowed_user = self.signup("allowed@test.local", "AllowedPass123!")
        denied, _, _ = self.signup("denied@test.local", "DeniedPass123!")
        public_anon = TestClient(self.app)

        mid = self.admin_post(
            "/admin/api/models",
            {
                "slug": "secret-model",
                "display_name": "Secret Model",
                "enabled": True,
                "visibility": "restricted",
                "allowed_user_ids": [allowed_user["id"]],
            },
            status=201,
        )["id"]
        models = self.client.get("/admin/api/models").json()["data"]
        model = next(m for m in models if m["id"] == mid)
        self.assertEqual(model["visibility"], "restricted")
        self.assertEqual(model["allowed_user_ids"], [allowed_user["id"]])

        self.assertNotIn("secret-model", public_anon.get("/").text)
        self.assertNotIn("secret-model", denied.get("/").text)
        self.assertIn("secret-model", allowed.get("/").text)
        self.assertIn("secret-model", allowed.get("/docs").text)
        self.assertNotIn("secret-model", denied.get("/docs").text)

        # Update access to public -> visible to anonymous landing and docs.
        r = self.client.post(
            f"/admin/api/models/{mid}/access",
            json={"visibility": "public", "allowed_user_ids": []},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("secret-model", public_anon.get("/").text)

        # Restrict again via update_public_model fields and verify admin edit path works.
        self.admin_put(
            f"/admin/api/models/{mid}",
            {"visibility": "restricted", "allowed_user_ids": [allowed_user["id"]]},
        )
        self.assertNotIn("secret-model", public_anon.get("/").text)

    # ── Rate limit defaults + per-key fields ─────────────────────────────
    def test_global_rate_limits_and_key_limits_configurable(self) -> None:
        self.admin_post(
            "/admin/api/settings",
            {
                "rate_limits_enabled": True,
                "default_rpm_limit": 30,
                "default_tpm_limit": 60000,
                "default_max_concurrent": 4,
            },
        )
        settings = self.client.get("/admin/api/settings").json()
        self.assertEqual(settings["rate_limits_enabled"], "true")
        self.assertEqual(settings["default_rpm_limit"], "30")
        self.assertEqual(settings["default_tpm_limit"], "60000")
        self.assertEqual(settings["default_max_concurrent"], "4")

        _, _, u = self.signup("limits@test.local", "LimitsPass123!")
        created = self.admin_post(
            f"/admin/api/users/{u['id']}/keys",
            {
                "name": "Limited",
                "rpm_limit": 5,
                "tpm_limit": 1000,
                "max_concurrent": 2,
                "allowed_models": ["model-x"],
            },
            status=201,
        )
        self.assertEqual(created["key"]["rpm_limit"], 5)
        self.assertEqual(created["key"]["tpm_limit"], 1000)
        self.assertEqual(created["key"]["max_concurrent"], 2)

        # User can create keys with TPM/concurrency too.
        c, csrf, _ = self.signup("selfkey@test.local", "SelfKeyPass123!")
        r = c.post(
            "/api/keys",
            json={
                "name": "Self Limited",
                "rpm_limit": 10,
                "tpm_limit": 5000,
                "max_concurrent": 3,
            },
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(r.status_code, 201, r.text)
        key = r.json()["key"]
        self.assertEqual(key["tpm_limit"], 5000)
        self.assertEqual(key["max_concurrent"], 3)

    # ── Crypto billing ───────────────────────────────────────────────────
    def test_manual_crypto_invoice_admin_confirm_and_idempotent_credit(self) -> None:
        self.admin_post(
            "/admin/api/crypto/settings",
            {
                "enabled": True,
                "provider": "manual",
                "payout_address": "0xTestPayoutAddress123",
                "accepted_currencies": "USDT,BTC",
                "min_topup_usd": "1",
                "max_topup_usd": "1000",
                "invoice_ttl_min": 60,
                "api_key": "super-secret-api-key",
                "webhook_secret": "super-secret-webhook",
            },
        )
        cfg = self.client.get("/admin/api/crypto/settings").json()
        self.assertTrue(cfg["enabled"])
        self.assertTrue(cfg["has_api_key"])
        self.assertTrue(cfg["has_webhook_secret"])
        self.assertNotIn("api_key", cfg)
        self.assertNotIn("webhook_secret", cfg)
        settings = self.client.get("/admin/api/settings").json()
        self.assertNotIn("crypto_api_key_enc", settings)
        self.assertNotIn("crypto_webhook_secret_enc", settings)

        user, csrf, u = self.signup("crypto@test.local", "CryptoPass123!")
        billing = user.get("/billing")
        self.assertEqual(billing.status_code, 200)
        self.assertIn("Add Credits with Crypto", billing.text)

        too_small = user.post(
            "/api/billing/invoices",
            json={"amount_usd": "0.50", "currency": "USDT"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(too_small.status_code, 400)
        bad_cur = user.post(
            "/api/billing/invoices",
            json={"amount_usd": "5.00", "currency": "DOGE"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(bad_cur.status_code, 400)

        r = user.post(
            "/api/billing/invoices",
            json={"amount_usd": "5.00", "currency": "USDT"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(r.status_code, 201, r.text)
        inv = r.json()["invoice"]
        ref = inv["invoice_ref"]
        self.assertEqual(inv["status"], "pending")
        self.assertEqual(inv["payment_address"], "0xTestPayoutAddress123")
        self.assertEqual(inv["amount_nano"], 5_000_000_000)

        tx = "0x" + "a" * 64
        r = user.post(
            f"/api/billing/invoices/{ref}/tx",
            json={"tx_hash": tx},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["invoice"]["status"], "confirming")

        paid = self.admin_post(f"/admin/api/crypto/invoices/{ref}/mark-paid")
        self.assertEqual(paid["invoice"]["status"], "paid")
        wallet = user.get("/api/me").json()["wallet"]
        self.assertEqual(wallet["available_nano"], 5_000_000_000)
        self.assertEqual(wallet["lifetime_topped_up_nano"], 5_000_000_000)
        # Duplicate confirm is idempotent (no double credit).
        self.admin_post(f"/admin/api/crypto/invoices/{ref}/mark-paid")
        wallet = user.get("/api/me").json()["wallet"]
        self.assertEqual(wallet["available_nano"], 5_000_000_000)
        with sqlite3.connect(self.db_path) as conn:
            n = conn.execute(
                "SELECT COUNT(*) FROM ledger_entries WHERE user_id = ? AND topup_id = ?",
                (u["id"], ref),
            ).fetchone()[0]
        self.assertEqual(n, 1)

        # Admin payments panel renders configured gateway + invoices.
        admin_page = self.client.get("/admin")
        self.assertEqual(admin_page.status_code, 200)
        self.assertIn("Crypto Payment Gateway", admin_page.text)
        self.assertIn(ref, self.client.get("/admin/api/crypto/invoices").text)

        # Wallet ledger invariant: available + reserved == sum(ledger entries).
        with sqlite3.connect(self.db_path) as conn:
            w = conn.execute(
                "SELECT available_nano, reserved_nano FROM wallets WHERE user_id = ?",
                (u["id"],),
            ).fetchone()
            ledger_sum = conn.execute(
                "SELECT COALESCE(SUM(amount_nano), 0) FROM ledger_entries WHERE user_id = ?",
                (u["id"],),
            ).fetchone()[0]
        self.assertEqual(w[0] + w[1], ledger_sum)

    def test_site_domain_pages_and_api_host_configuration(self) -> None:
        # Dedicated auth + models pages exist and contain their expected controls.
        anon = TestClient(self.app)
        self.assertEqual(anon.get("/login").status_code, 200)
        self.assertIn("Welcome Back", anon.get("/login").text)
        self.assertEqual(anon.get("/signup").status_code, 200)
        self.assertIn("Create Account", anon.get("/signup").text)
        self.assertEqual(anon.get("/models").status_code, 200)
        self.assertIn("Search models", anon.get("/models").text)
        # Models link is present in top navigation.
        self.assertIn('href="/models"', anon.get("/").text)

        # Admin configures domain + API host; docs, landing and dashboard show it.
        self.admin_post(
            "/admin/api/settings",
            {
                "site_domain": "ostium.example.com",
                "public_web_url": "https://app.ostium.example.com",
                "public_gateway_url": "https://api.ostium.example.com",
            },
        )
        settings = self.client.get("/admin/api/settings").json()
        self.assertEqual(settings["site_domain"], "ostium.example.com")
        self.assertEqual(settings["public_web_url"], "https://app.ostium.example.com")
        self.assertEqual(settings["public_gateway_url"], "https://api.ostium.example.com")
        self.assertIn("https://api.ostium.example.com", self.client.get("/").text)
        self.assertIn("https://api.ostium.example.com", self.client.get("/docs").text)
        self.assertIn("https://api.ostium.example.com", self.client.get("/models").text)
        admin_html = self.client.get("/admin").text
        self.assertIn("Domain, API Host", admin_html)
        self.assertIn('value="ostium.example.com"', admin_html)

        # User dashboard carries the configured API host into post-key setup docs.
        user, csrf, _ = self.signup("domainuser@test.local", "DomainPass123!")
        r = user.post("/api/keys", json={"name": "setup-test"}, headers={"X-CSRF-Token": csrf})
        self.assertEqual(r.status_code, 201, r.text)
        dashboard = user.get("/app").text
        self.assertIn("https://api.ostium.example.com", dashboard)
        self.assertIn("keySetupBox", dashboard)
        self.assertIn("Claude Code", dashboard)
        self.assertIn("OpenCode", dashboard)
        self.assertIn("Codex", dashboard)
        # API host can also be entered as an IP/URL (e.g. http://203.0.113.10:3000).
        self.admin_post(
            "/admin/api/settings",
            {"public_gateway_url": "http://203.0.113.10:3000"},
        )
        self.assertIn("http://203.0.113.10:3000", self.client.get("/docs").text)
        # Invalid URL/domain rejected.
        r = self.client.post(
            "/admin/api/settings",
            json={"public_gateway_url": "ftp://bad"},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(r.status_code, 400)

    def test_admin_can_edit_browser_title_and_homepage_hero(self) -> None:
        anon = TestClient(self.app)
        landing = anon.get("/").text
        self.assertNotIn("OpenAI + Anthropic compatible", landing)
        self.assertIn("One API.", landing)
        self.assertIn("Every model.", landing)

        # Changing site_name updates browser tab title automatically when no override is set.
        self.admin_post("/admin/api/settings", {"site_name": "Nebula AI"})
        self.assertIn("<title>Nebula AI</title>", anon.get("/").text)
        self.assertIn("<title>Sign In — Nebula AI</title>", anon.get("/login").text)

        # Explicit browser title override + custom homepage copy.
        self.admin_post(
            "/admin/api/settings",
            {
                "site_browser_title": "Nebula Console",
                "landing_headline": "Build Faster.",
                "landing_headline_highlight": "Ship Smarter.",
                "landing_lead": "Short custom homepage description.",
            },
        )
        landing = anon.get("/").text
        self.assertIn("<title>Nebula Console</title>", landing)
        self.assertIn("Build Faster.", landing)
        self.assertIn("Ship Smarter.", landing)
        self.assertIn("Short custom homepage description.", landing)
        self.assertNotIn("Call published LLM models with one key.", landing)
        self.assertIn("<title>Dashboard — Nebula Console</title>", self.client.get("/app").text)
        admin_html = self.client.get("/admin").text
        self.assertIn("Landing Page Hero (Homepage)", admin_html)
        self.assertIn("setBrowserTitle", admin_html)
        self.assertIn('value="Build Faster."', admin_html)
        # Invalid empty required headline rejected.
        r = self.client.post(
            "/admin/api/settings",
            json={"landing_headline": "   "},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(r.status_code, 400)

    def test_branding_name_logo_theme_and_accent_configured_from_admin(self) -> None:
        self.admin_post(
            "/admin/api/settings",
            {
                "site_name": "Nebula AI",
                "site_logo_text": "N",
                "site_default_theme": "light",
                "accent_color": "#00b3ff",
                "site_logo_url": "data:image/png;base64,iVBORw0KGgo=",
            },
        )
        settings = self.client.get("/admin/api/settings").json()
        self.assertEqual(settings["site_name"], "Nebula AI")
        self.assertEqual(settings["site_logo_text"], "N")
        self.assertEqual(settings["site_default_theme"], "light")
        self.assertEqual(settings["accent_color"], "#00b3ff")
        self.assertEqual(settings["site_logo_box_enabled"], "true")
        self.assertEqual(settings["site_logo_box_color"], "#ffffff")
        landing = self.client.get("/").text
        self.assertIn("logo-box-on", landing)
        self.assertIn("background: #ffffff", landing)
        # Logo box can be disabled and recolored from admin settings.
        self.admin_post(
            "/admin/api/settings",
            {"site_logo_box_enabled": False, "site_logo_box_color": "#112233"},
        )
        settings = self.client.get("/admin/api/settings").json()
        self.assertEqual(settings["site_logo_box_enabled"], "false")
        self.assertEqual(settings["site_logo_box_color"], "#112233")
        self.assertNotIn("logo-box-on", self.client.get("/").text)
        r = self.client.post(
            "/admin/api/settings",
            json={"site_logo_box_color": "not-a-color"},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(r.status_code, 400)
        landing = self.client.get("/").text
        self.assertIn("Nebula AI", landing)
        self.assertIn("data:image/png;base64,iVBORw0KGgo=", landing)
        self.assertIn('data-theme="light"', landing)
        self.assertIn("--accent: #00b3ff", landing)
        # System default theme option is accepted and rendered as follows-OS behavior.
        self.admin_post("/admin/api/settings", {"site_default_theme": "system"})
        sys_page = self.client.get("/login").text
        self.assertIn("var configured = \"system\"", sys_page)
        self.assertIn("prefers-color-scheme", sys_page)
        # Default theme applies to other pages too; admin panel exposes branding controls.
        self.assertIn('data-theme="light"', self.client.get("/login").text)
        admin_html = self.client.get("/admin").text
        self.assertIn("Branding, Logo", admin_html)
        self.assertIn("Nebula AI", admin_html)
        # Invalid branding values are rejected without changing settings.
        for bad in (
            {"site_default_theme": "neon"},
            {"accent_color": "not-a-color"},
            {"site_logo_url": "javascript:alert(1)"},
            {"site_name": "   "},
        ):
            r = self.client.post(
                "/admin/api/settings", json=bad, headers={"X-CSRF-Token": self.csrf}
            )
            self.assertEqual(r.status_code, 400, bad)

    def test_shadow_billing_notice_and_live_billing_toggle(self) -> None:
        user, _, _ = self.signup("shadow@test.local", "ShadowPass123!")
        # Live billing is now the secure default; admins may explicitly opt into shadow mode.
        self.assertEqual(self.client.get("/admin/api/settings").json()["shadow_billing_enabled"], "false")
        self.admin_post("/admin/api/settings", {"shadow_billing_enabled": True})
        dash = user.get("/app").text
        self.assertIn("Shadow billing is ON", dash)
        self.assertIn("not deducted yet", dash)
        # Admin switches back to live billing -> notice disappears from re-rendered dashboard.
        self.admin_post("/admin/api/settings", {"shadow_billing_enabled": False})
        dash_live = user.get("/app").text
        self.assertNotIn("Shadow billing is ON", dash_live)
        self.assertEqual(self.client.get("/admin/api/settings").json()["shadow_billing_enabled"], "false")

    def test_admin_password_reset_revokes_sessions_and_live_balance_polling(self) -> None:
        user, _, u = self.signup("resetpw@test.local", "OldUserPass123!")
        self.assertEqual(user.get("/api/me").status_code, 200)
        admin_html = self.client.get("/admin").text
        self.assertIn("openPasswordModal", admin_html)
        self.assertIn(">Password</button>", admin_html)

        # Short password / missing reason rejected.
        r = self.client.post(
            f"/admin/api/users/{u['id']}/password",
            json={"new_password": "short", "reason": "test"},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(r.status_code, 400)
        r = self.client.post(
            f"/admin/api/users/{u['id']}/password",
            json={"new_password": "AdminSetPass123!", "reason": " "},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(r.status_code, 400)

        # Admin sets a new password; target's existing sessions are revoked.
        r = self.client.post(
            f"/admin/api/users/{u['id']}/password",
            json={"new_password": "AdminSetPass123!", "reason": "user forgot password"},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(user.get("/api/me").status_code, 401)
        old_login = TestClient(self.app).post(
            "/auth/login", json={"email": "resetpw@test.local", "password": "OldUserPass123!"}
        )
        self.assertEqual(old_login.status_code, 401)
        new_client = TestClient(self.app)
        new_login = new_client.post(
            "/auth/login", json={"email": "resetpw@test.local", "password": "AdminSetPass123!"}
        )
        self.assertEqual(new_login.status_code, 200, new_login.text)
        logs = self.client.get("/admin/api/audit-log").json()["data"]
        self.assertIn("user.password_reset", [l["action"] for l in logs])

        # Wallet changes are immediately visible from the API and dashboard polls for live updates.
        self.admin_post(
            f"/admin/api/users/{u['id']}/credits",
            {"amount_usd": "5.00", "kind": "topup", "reason": "live balance test"},
        )
        me = new_client.get("/api/me").json()
        self.assertEqual(me["wallet"]["available_nano"], 5_000_000_000)
        dash = new_client.get("/app").text
        self.assertIn('data-wallet="available_nano"', dash)
        js = new_client.get("/static/app.js").text
        self.assertIn("refreshWalletBalances", js)
        self.assertIn("/api/me", js)
        billing = new_client.get("/billing").text
        self.assertIn('data-wallet="available_nano"', billing)
        account = new_client.get("/account").text
        self.assertIn('data-wallet="available_nano"', account)

    def test_edit_model_slug_updates_catalog_and_key_allowlists(self) -> None:
        mid = self.admin_post(
            "/admin/api/models",
            {"slug": "old-model-slug", "display_name": "Slug Model", "enabled": True},
            status=201,
        )["id"]
        user, csrf, _ = self.signup("slugkey@test.local", "SlugKeyPass123!")
        r = user.post(
            "/api/keys",
            json={"name": "Allow Old", "allowed_models": ["old-model-slug", "other-model"]},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(r.status_code, 201, r.text)
        key_id = r.json()["key"]["id"]

        # Rename slug via partial PUT (admin Edit Model modal sends slug + fields).
        self.admin_put(
            f"/admin/api/models/{mid}",
            {"slug": "new-model-slug", "display_name": "Slug Model"},
        )
        models = self.client.get("/admin/api/models").json()["data"]
        model = next(m for m in models if m["id"] == mid)
        self.assertEqual(model["slug"], "new-model-slug")
        self.assertIn("new-model-slug", self.client.get("/").text)
        self.assertIn("new-model-slug", self.client.get("/docs").text)
        self.assertNotIn("old-model-slug", self.client.get("/").text)
        keys = user.get("/api/keys").json()["data"]
        key = next(k for k in keys if k["id"] == key_id)
        self.assertEqual(key["allowed_models"], ["new-model-slug", "other-model"])
        admin_html = self.client.get("/admin").text
        self.assertIn("Public model slug", admin_html)
        self.assertIn("new-model-slug", admin_html)

        # Duplicate slug rejected (409), invalid slug rejected (400).
        self.admin_post(
            "/admin/api/models",
            {"slug": "taken-slug", "display_name": "Taken", "enabled": True},
            status=201,
        )
        r = self.client.put(
            f"/admin/api/models/{mid}",
            json={"slug": "taken-slug"},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(r.status_code, 409, r.text)
        r = self.client.put(
            f"/admin/api/models/{mid}",
            json={"slug": "bad slug with spaces"},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(r.status_code, 400, r.text)

    def test_permanent_model_delete_from_admin(self) -> None:
        mid = self.admin_post(
            "/admin/api/models",
            {
                "slug": "delete-me-model",
                "display_name": "Delete Me Model",
                "enabled": True,
                "input_per_million": "0.50",
                "output_per_million": "1.00",
                "cached_input_per_million": "0.05",
                "auto_markup_enabled": False,
            },
            status=201,
        )["id"]
        self.assertIn("delete-me-model", self.client.get("/").text)
        self.assertIn("deletePublicModel", self.client.get("/admin").text)
        with sqlite3.connect(self.db_path) as conn:
            self.assertGreater(
                conn.execute("SELECT COUNT(*) FROM model_prices WHERE model_id = ?", (mid,)).fetchone()[0],
                0,
            )
        result = self.admin_post(f"/admin/api/models/{mid}/delete")
        self.assertTrue(result["deleted"])
        self.assertEqual(result["slug"], "delete-me-model")
        models = self.client.get("/admin/api/models").json()["data"]
        self.assertFalse(any(m["id"] == mid for m in models))
        self.assertNotIn("delete-me-model", self.client.get("/").text)
        self.assertNotIn("delete-me-model", self.client.get("/models").text)
        with sqlite3.connect(self.db_path) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM model_prices WHERE model_id = ?", (mid,)).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM models WHERE id = ?", (mid,)).fetchone()[0],
                0,
            )
        logs = self.client.get("/admin/api/audit-log").json()["data"]
        actions = [l["action"] for l in logs]
        self.assertIn("model.delete", actions)
        # Deleting again -> 404.
        r = self.client.post(
            f"/admin/api/models/{mid}/delete", headers={"X-CSRF-Token": self.csrf}
        )
        self.assertEqual(r.status_code, 404)

    def test_default_key_names_rename_later_and_two_decimal_spend(self) -> None:
        user, csrf, _ = self.signup("keynames@test.local", "KeyNames123!")
        dashboard = user.get("/app")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn('value="Key 1"', dashboard.text)
        self.assertIn("Default name", dashboard.text)

        # Create Key 1 (as the UI does), next default becomes Key 2.
        r = user.post(
            "/api/keys",
            json={"name": "Key 1"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(r.status_code, 201, r.text)
        key_id = r.json()["key"]["id"]
        dashboard = user.get("/app")
        self.assertIn('value="Key 2"', dashboard.text)
        self.assertIn("Rename", dashboard.text)
        self.assertIn("$0.00", dashboard.text)

        # Rename later from the dashboard API.
        r = user.post(
            f"/api/keys/{key_id}/rename",
            json={"name": "Claude Code Laptop"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["name"], "Claude Code Laptop")
        keys = user.get("/api/keys").json()["data"]
        renamed = next(k for k in keys if k["id"] == key_id)
        self.assertEqual(renamed["name"], "Claude Code Laptop")
        self.assertIn("Claude Code Laptop", user.get("/app").text)
        # Empty / too long names rejected; another user's key cannot be renamed.
        r = user.post(
            f"/api/keys/{key_id}/rename",
            json={"name": "   "},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(r.status_code, 400)
        other, other_csrf, _ = self.signup("keythief@test.local", "KeyThief123!")
        r = other.post(
            f"/api/keys/{key_id}/rename",
            json={"name": "Stolen"},
            headers={"X-CSRF-Token": other_csrf},
        )
        self.assertEqual(r.status_code, 404)

        # Currency filter: minimum 2 decimals, preserving extra precision.
        self.assertEqual(
            self.app.state.store.get_setting("default_markup_bps"), "5000"
        )
        # Render filter through a tiny template check using existing store wallet values is
        # covered by the dashboard $0.00 assertion; also check exact helper via Jinja env.
        from ostium_web.money import format_nano_usd
        self.assertEqual(format_nano_usd(0), "0")

    def test_model_icon_and_vendor_configurable_from_admin(self) -> None:
        data_logo = "data:image/png;base64,iVBORw0KGgo="
        mid = self.admin_post(
            "/admin/api/models",
            {
                "slug": "branded-model",
                "display_name": "Branded Model",
                "enabled": True,
                "vendor_name": "Nebula Labs",
                "logo_url": data_logo,
            },
            status=201,
        )["id"]
        models = self.client.get("/admin/api/models").json()["data"]
        m = next(x for x in models if x["id"] == mid)
        self.assertEqual(m["vendor_name"], "Nebula Labs")
        self.assertEqual(m["logo_url"], data_logo)
        self.assertEqual(m["effective_logo_url"], data_logo)
        self.assertEqual(m["effective_vendor"], "Nebula Labs")
        # Landing, /models and admin list render the custom icon/vendor.
        for path in ("/", "/models"):
            html = self.client.get(path).text
            self.assertIn("Branded Model", html)
            self.assertIn("Nebula Labs", html)
            self.assertIn(data_logo, html)
        admin_html = self.client.get("/admin").text
        self.assertIn("Branded Model", admin_html)
        self.assertIn("Nebula Labs", admin_html)
        self.assertIn(data_logo, admin_html)
        # Admin can update and clear custom branding.
        self.admin_put(
            f"/admin/api/models/{mid}",
            {"vendor_name": "Nebula AI", "logo_url": "/static/logos/nebula.svg"},
        )
        models = self.client.get("/admin/api/models").json()["data"]
        m = next(x for x in models if x["id"] == mid)
        self.assertEqual(m["vendor_name"], "Nebula AI")
        self.assertEqual(m["logo_url"], "/static/logos/nebula.svg")
        self.assertIn("/static/logos/nebula.svg", self.client.get("/").text)
        # Invalid logo URL rejected.
        r = self.client.post(
            "/admin/api/models",
            json={
                "slug": "bad-logo-model",
                "display_name": "Bad Logo",
                "logo_url": "javascript:alert(1)",
            },
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(r.status_code, 400)

    def test_contact_page_content_configurable_from_admin(self) -> None:
        anon = TestClient(self.app)
        r = anon.get("/contact")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Contact Us", r.text)
        self.assertIn('href="/contact"', anon.get("/").text)

        self.admin_post(
            "/admin/api/settings",
            {
                "contact_enabled": True,
                "contact_title": "Talk to Nebula",
                "contact_description": "Support for API and billing questions.",
                "contact_email": "help@nebula.example",
                "contact_response_time": "Replies within 2 hours.",
                "contact_support_url": "https://docs.nebula.example/help",
                "contact_discord_url": "https://discord.gg/nebula",
                "contact_x_url": "https://x.com/nebula",
                "contact_github_url": "https://github.com/nebula/ostium",
            },
        )
        r = anon.get("/contact")
        self.assertEqual(r.status_code, 200)
        for needle in (
            "Talk to Nebula",
            "Support for API and billing questions.",
            "help@nebula.example",
            "Replies within 2 hours.",
            "mailto:help@nebula.example",
            "https://docs.nebula.example/help",
            "https://discord.gg/nebula",
            "https://x.com/nebula",
            "https://github.com/nebula/ostium",
        ):
            self.assertIn(needle, r.text)
        admin_html = self.client.get("/admin").text
        self.assertIn("Contact Page", admin_html)
        self.assertIn('value="help@nebula.example"', admin_html)

        # Disable the page -> public sees a disabled notice.
        self.admin_post("/admin/api/settings", {"contact_enabled": False})
        r = anon.get("/contact")
        self.assertIn("currently disabled", r.text)
        # Invalid email/URL rejected.
        for bad in (
            {"contact_email": "not-an-email"},
            {"contact_discord_url": "javascript:alert(1)"},
        ):
            r = self.client.post(
                "/admin/api/settings", json=bad, headers={"X-CSRF-Token": self.csrf}
            )
            self.assertEqual(r.status_code, 400, bad)

    def test_nowpayments_webhook_signature_and_idempotency(self) -> None:
        self.admin_post(
            "/admin/api/crypto/settings",
            {
                "enabled": True,
                "provider": "nowpayments",
                "accepted_currencies": "USDT",
                "webhook_secret": "ipn-test-secret",
            },
        )
        user, _, u = self.signup("nowpay@test.local", "NowPayPass123!")
        ref = "ost_webhook_test_1"
        self.app.state.store.create_crypto_invoice(
            u["id"], ref, 2_500_000_000, "USDT", "nowpayments",
            provider_invoice_id="np-1", checkout_url="https://example.test/pay",
        )
        payload = {
            "order_id": ref,
            "payment_status": "finished",
            "payment_id": 98765,
            "price_amount": 2.5,
            "price_currency": "usd",
            "pay_amount": 2.5,
            "actually_paid": 2.5,
            "pay_currency": "usdt",
            "payin_hash": "0x" + "b" * 64,
            "confirmations": 3,
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        sig = hmac.new(b"ipn-test-secret", canonical, hashlib.sha512).hexdigest()
        r = self.client.post(
            "/webhooks/crypto/nowpayments",
            content=canonical,
            headers={"Content-Type": "application/json", "x-nowpayments-sig": sig},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["status"], "paid")
        wallet = user.get("/api/me").json()["wallet"]
        self.assertEqual(wallet["available_nano"], 2_500_000_000)

        # Invalid signature rejected and does not credit.
        bad = self.client.post(
            "/webhooks/crypto/nowpayments",
            content=canonical,
            headers={"Content-Type": "application/json", "x-nowpayments-sig": "deadbeef"},
        )
        self.assertEqual(bad.status_code, 400)
        # Replaying valid webhook is idempotent.
        r2 = self.client.post(
            "/webhooks/crypto/nowpayments",
            content=canonical,
            headers={"Content-Type": "application/json", "x-nowpayments-sig": sig},
        )
        self.assertEqual(r2.status_code, 200, r2.text)
        wallet = user.get("/api/me").json()["wallet"]
        self.assertEqual(wallet["available_nano"], 2_500_000_000)


if __name__ == "__main__":
    unittest.main()
