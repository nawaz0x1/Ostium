"""Security-focused tests for the Python control plane: cookies, headers, rate limits, CSRF."""

from __future__ import annotations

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


class WebSecurityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="ostium-sec-")
        self.db_path = os.path.join(self.tmpdir, "ostium.db")
        old = os.environ.get("OSTIUM_ENCRYPTION_KEY")
        os.environ["OSTIUM_ENCRYPTION_KEY"] = "security-test-secret-key"
        self.addCleanup(
            lambda: os.environ.pop("OSTIUM_ENCRYPTION_KEY", None)
            if old is None
            else os.environ.__setitem__("OSTIUM_ENCRYPTION_KEY", old)
        )
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))
        self.cfg = Config(
            database_url=f"sqlite://{self.db_path}",
            db_path=self.db_path,
            bind_host="127.0.0.1",
            bind_port=3001,
            admin_email="admin@test.local",
            admin_password="AdminPass123!",
            secure_cookies=True,
            auth_rate_limit_per_min=3,
        )
        self.app = create_app(self.cfg)
        # HTTPS base URL required so Secure session cookies are stored/sent by the test client.
        self.client = TestClient(self.app, base_url="https://testserver")

    def test_security_headers_and_secure_cookie_flags(self) -> None:
        r = self.client.get("/health")
        self.assertEqual(r.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(r.headers.get("x-frame-options"), "DENY")
        self.assertIn("default-src 'self'", r.headers.get("content-security-policy", ""))
        self.assertIn("max-age=31536000", r.headers.get("strict-transport-security", ""))

        r = self.client.post(
            "/auth/login",
            json={"email": "admin@test.local", "password": "AdminPass123!"},
        )
        self.assertEqual(r.status_code, 200)
        cookies = r.headers.get_list("set-cookie")
        session_cookie = next(c for c in cookies if c.startswith("ostium_session="))
        csrf_cookie = next(c for c in cookies if c.startswith("ostium_csrf="))
        self.assertIn("HttpOnly", session_cookie)
        self.assertIn("Secure", session_cookie)
        self.assertIn("SameSite=lax", session_cookie)
        self.assertNotIn("HttpOnly", csrf_cookie)
        self.assertIn("Secure", csrf_cookie)

    def test_auth_rate_limit_and_body_size_cap(self) -> None:
        # Limit is 3 attempts/minute per IP for login.
        for _ in range(3):
            r = self.client.post(
                "/auth/login",
                json={"email": "admin@test.local", "password": "wrong-password"},
            )
            self.assertEqual(r.status_code, 401)
        r = self.client.post(
            "/auth/login",
            json={"email": "admin@test.local", "password": "AdminPass123!"},
        )
        self.assertEqual(r.status_code, 429)
        # Oversized body is rejected with 413 before processing.
        big = "x" * (2 * 1024 * 1024 + 10)
        r = self.client.post(
            "/auth/login",
            content=b"{" + f'"email":"{big}"'.encode() + b"}",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(r.status_code, 413)

    def test_csrf_and_rbac_edges(self) -> None:
        r = self.client.post(
            "/auth/login",
            json={"email": "admin@test.local", "password": "AdminPass123!"},
        )
        admin_csrf = r.json()["csrf_token"]
        # State-changing requests without CSRF fail.
        for url, payload in (
            ("/admin/api/settings", {"signup_enabled": False}),
            ("/admin/api/providers", {"name": "x", "slug": "x", "base_url": "http://x", "api_key": "k"}),
        ):
            rr = self.client.post(url, json=payload)
            self.assertEqual(rr.status_code, 403, url)

        # Maintainer cannot modify an admin account (keys/status/email).
        ops = TestClient(self.app, base_url="https://testserver")
        sr = ops.post("/auth/signup", json={"email": "ops3@test.local", "password": "password123"})
        self.assertEqual(sr.status_code, 201)
        ops_id = sr.json()["user"]["id"]
        self.client.post(
            f"/admin/api/users/{ops_id}/role",
            json={"role": "maintainer", "reason": "ops"},
            headers={"X-CSRF-Token": admin_csrf},
        )
        ops.post("/auth/login", json={"email": "ops3@test.local", "password": "password123"})
        ops_login = ops.post(
            "/auth/login", json={"email": "ops3@test.local", "password": "password123"}
        ).json()
        ops_csrf = ops_login["csrf_token"]
        for url, payload in (
            ("/admin/api/users/1/status", {"status": "suspended", "reason": "x"}),
            ("/admin/api/users/1/email", {"email": "evil@test.local"}),
            ("/admin/api/users/1/keys", {"name": "evil"}),
        ):
            rr = ops.post(url, json=payload, headers={"X-CSRF-Token": ops_csrf})
            self.assertEqual(rr.status_code, 403, url)


if __name__ == "__main__":
    unittest.main()
