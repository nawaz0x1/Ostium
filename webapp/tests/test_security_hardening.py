"""Regression tests for security-hardening fixes (XSS slugs, secret exposure, RBAC, webhooks)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
WEBAPP_DIR = REPO_ROOT / "webapp"
if str(WEBAPP_DIR) not in sys.path:
    sys.path.insert(0, str(WEBAPP_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from ostium_web.config import Config  # noqa: E402
from ostium_web.routes import create_app  # noqa: E402


class SecurityHardeningTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="ostium-hardening-")
        self.db_path = os.path.join(self.tmpdir, "ostium.db")
        self.old_env = os.environ.get("OSTIUM_ENCRYPTION_KEY")
        os.environ["OSTIUM_ENCRYPTION_KEY"] = "hardening-test-encryption-key"
        self.addCleanup(self._restore_env)
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))
        self.cfg = Config(
            database_url=f"sqlite://{self.db_path}",
            db_path=self.db_path,
            bind_host="127.0.0.1",
            bind_port=3001,
            admin_email="admin@hardening.test",
            admin_password="AdminHardening123!",
            secure_cookies=True,
            auth_rate_limit_per_min=10_000,
        )
        self.app = create_app(self.cfg)
        self.client = TestClient(self.app, base_url="https://testserver")
        login = self.client.post(
            "/auth/login",
            json={"email": "admin@hardening.test", "password": "AdminHardening123!"},
        )
        self.assertEqual(login.status_code, 200, login.text)
        self.csrf = login.json()["csrf_token"]

    def _restore_env(self) -> None:
        if self.old_env is None:
            os.environ.pop("OSTIUM_ENCRYPTION_KEY", None)
        else:
            os.environ["OSTIUM_ENCRYPTION_KEY"] = self.old_env

    def admin_post(self, path: str, payload: dict, status: int = 200):
        r = self.client.post(path, json=payload, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(r.status_code, status, r.text)
        return r

    def admin_put(self, path: str, payload: dict, status: int = 200):
        r = self.client.put(path, json=payload, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(r.status_code, status, r.text)
        return r

    def test_model_slug_validation_on_create_and_import(self) -> None:
        bad_slug = "x');alert(document.domain)//"
        r = self.client.post(
            "/admin/api/models",
            json={"slug": bad_slug, "display_name": "Bad"},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(r.status_code, 400, r.text)
        bundle = self.client.post(
            "/admin/api/export", json={}, headers={"X-CSRF-Token": self.csrf}
        ).json()
        bundle["models"] = [
            {
                "slug": bad_slug,
                "display_name": "Imported Bad",
                "auto_price_basis": "max",
                "enabled": True,
            }
        ]
        r = self.client.post(
            "/admin/api/import",
            json={"bundle": bundle, "mode": "dry_run"},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(r.status_code, 400, r.text)

    def test_import_rejects_unsafe_settings(self) -> None:
        bundle = self.client.post(
            "/admin/api/export", json={}, headers={"X-CSRF-Token": self.csrf}
        ).json()
        for bad in (
            {"public_gateway_url": "https://evil.test/';alert(1)//"},
            {"contact_github_url": "javascript:alert(1)"},
            {"accent_color": "red; background:url(javascript:alert(1))"},
            {"crypto_api_key_enc": "AAAA"},
        ):
            b = json.loads(json.dumps(bundle))
            b["settings"] = {**b["settings"], **bad}
            r = self.client.post(
                "/admin/api/import",
                json={"bundle": b, "mode": "dry_run"},
                headers={"X-CSRF-Token": self.csrf},
            )
            self.assertEqual(r.status_code, 400, (bad, r.text))

    def test_secret_blobs_not_exposed_to_staff_pages_or_export(self) -> None:
        self.admin_post(
            "/admin/api/crypto/settings",
            {
                "enabled": True,
                "provider": "nowpayments",
                "api_key": "nowpay-api-secret",
                "webhook_secret": "nowpay-webhook-secret",
            },
        )
        raw_settings = self.app.state.store.get_all_settings()
        ciphertexts = [
            v for k, v in raw_settings.items() if k.endswith("_enc") and v
        ]
        self.assertTrue(ciphertexts, "crypto secrets should be stored encrypted")
        html = self.client.get("/admin").text
        self.assertNotIn("nowpay-api-secret", html)
        self.assertNotIn("nowpay-webhook-secret", html)
        for ct in ciphertexts:
            self.assertNotIn(ct, html)
        export = self.client.post(
            "/admin/api/export", json={}, headers={"X-CSRF-Token": self.csrf}
        ).json()
        self.assertFalse(any(k.endswith("_enc") for k in export["settings"]))
        for ct in ciphertexts:
            self.assertNotIn(ct, json.dumps(export))
        # Expose a provider with extra_headers; non-secret export/list/page must redact it.
        prov = self.admin_post(
            "/admin/api/providers",
            {
                "name": "HeaderMock",
                "slug": "header-mock",
                "base_url": "https://api.example.test/v1",
                "api_key": "sk-up-secret",
            },
            status=201,
        ).json()
        self.admin_put(
            f"/admin/api/providers/{prov['id']}",
            {"extra_headers": {"X-Tenant-Secret": "tenant-private"}},
        )
        providers = self.client.get("/admin/api/providers").json()["data"]
        self.assertFalse(any("extra_headers" in p for p in providers))
        self.assertNotIn("X-Tenant-Secret", self.client.get("/admin").text)
        export = self.client.post(
            "/admin/api/export", json={}, headers={"X-CSRF-Token": self.csrf}
        ).json()
        self.assertFalse(any("extra_headers" in p for p in export["providers"]))

    def test_maintainer_cannot_rebind_provider_secret_or_touch_staff_keys(self) -> None:
        prov = self.admin_post(
            "/admin/api/providers",
            {
                "name": "SecretMock",
                "slug": "secret-mock",
                "base_url": "https://api.example.test/v1",
                "api_key": "sk-original-secret",
            },
            status=201,
        ).json()
        admin_key = self.client.post(
            "/api/keys", json={"name": "Admin key"}, headers={"X-CSRF-Token": self.csrf}
        ).json()
        # Promote a second account to maintainer.
        ops = TestClient(self.app, base_url="https://testserver")
        r = ops.post(
            "/auth/signup", json={"email": "ops@hardening.test", "password": "OpsPass123!"}
        )
        self.assertEqual(r.status_code, 201, r.text)
        ops_id = r.json()["user"]["id"]
        r = self.client.post(
            f"/admin/api/users/{ops_id}/role",
            json={"role": "maintainer", "reason": "ops"},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(r.status_code, 200, r.text)
        login = ops.post(
            "/auth/login", json={"email": "ops@hardening.test", "password": "OpsPass123!"}
        )
        self.assertEqual(login.status_code, 200, login.text)
        ops_csrf = login.json()["csrf_token"]
        # Changing base_url while preserving the stored secret is rejected for maintainers.
        r = ops.put(
            f"/admin/api/providers/{prov['id']}",
            json={"base_url": "https://attacker.example/v1"},
            headers={"X-CSRF-Token": ops_csrf},
        )
        self.assertEqual(r.status_code, 400, r.text)
        # Maintainer cannot edit/revoke an admin-owned API key.
        r = ops.put(
            f"/admin/api/keys/{admin_key['key']['id']}",
            json={"enabled": False},
            headers={"X-CSRF-Token": ops_csrf},
        )
        self.assertEqual(r.status_code, 403, r.text)
        r = ops.delete(
            f"/admin/api/keys/{admin_key['key']['id']}",
            headers={"X-CSRF-Token": ops_csrf},
        )
        self.assertEqual(r.status_code, 403, r.text)

    def test_nowpayments_underpayment_rejected(self) -> None:
        self.admin_post(
            "/admin/api/crypto/settings",
            {
                "enabled": True,
                "provider": "nowpayments",
                "accepted_currencies": "USDT",
                "webhook_secret": "ipn-hardening-secret",
            },
        )
        u = TestClient(self.app, base_url="https://testserver")
        r = u.post(
            "/auth/signup", json={"email": "pay@hardening.test", "password": "PayPass123!"}
        )
        self.assertEqual(r.status_code, 201, r.text)
        uid = r.json()["user"]["id"]
        ref = "ost_underpay_1"
        self.app.state.store.create_crypto_invoice(
            uid,
            ref,
            2_500_000_000,
            "USDT",
            "nowpayments",
            provider_invoice_id="np-inv-1",
            checkout_url="https://example.test/pay",
        )
        payload = {
            "order_id": ref,
            "payment_status": "finished",
            "payment_id": 111,
            "price_amount": 1.0,
            "price_currency": "usd",
            "pay_amount": 2.5,
            "actually_paid": 1.0,
            "pay_currency": "usdt",
            "confirmations": 3,
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        sig = hmac.new(b"ipn-hardening-secret", canonical, hashlib.sha512).hexdigest()
        r = self.client.post(
            "/webhooks/crypto/nowpayments",
            content=canonical,
            headers={"Content-Type": "application/json", "x-nowpayments-sig": sig},
        )
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(self.app.state.store.get_wallet(uid)["available_nano"], 0)

    def test_sensitive_pages_have_no_store_and_csp_hardening(self) -> None:
        for path in ("/account", "/billing", "/models", "/docs"):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200, path)
            self.assertIn("no-store", r.headers.get("cache-control", ""), path)
            csp = r.headers.get("content-security-policy", "")
            self.assertIn("object-src 'none'", csp)
            self.assertIn("worker-src 'none'", csp)


if __name__ == "__main__":
    unittest.main()
