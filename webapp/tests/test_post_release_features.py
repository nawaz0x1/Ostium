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
            "payin_hash": "0x" + "b" * 64,
            "actually_paid": 2.5,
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
