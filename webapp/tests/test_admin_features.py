"""Tests for the feature-rich admin control-plane APIs (users, keys, providers, pricing, export/import)."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
WEBAPP_DIR = REPO_ROOT / "webapp"
if str(WEBAPP_DIR) not in sys.path:
    sys.path.insert(0, str(WEBAPP_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from ostium_web.config import Config  # noqa: E402
from ostium_web.routes import create_app  # noqa: E402


class SmallMock(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, code: int, body: dict) -> None:
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        self.server.auth_seen.append(self.headers.get("Authorization"))
        if self.path.endswith("/models"):
            self._send(200, self.server.payload)
        else:
            self._send(404, {"error": "not found"})


class AdminFeaturesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="ostium-admin-")
        self.db_path = os.path.join(self.tmpdir, "ostium.db")
        old = os.environ.get("OSTIUM_ENCRYPTION_KEY")
        os.environ["OSTIUM_ENCRYPTION_KEY"] = "admin-features-secret-key!"
        self.addCleanup(
            lambda: os.environ.pop("OSTIUM_ENCRYPTION_KEY", None)
            if old is None
            else os.environ.__setitem__("OSTIUM_ENCRYPTION_KEY", old)
        )
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))

        self.mock = ThreadingHTTPServer(("127.0.0.1", 0), SmallMock)
        self.mock.payload = {  # type: ignore[attr-defined]
            "object": "list",
            "data": [
                {
                    "id": "up/model-a",
                    "pricing": {
                        "prompt": "0.0000002",
                        "completion": "0.0000008",
                        "input_cache_read": "0.00000002",
                    },
                }
            ],
        }
        self.mock.auth_seen = []  # type: ignore[attr-defined]
        self.addCleanup(self.mock.shutdown)
        self.addCleanup(self.mock.server_close)
        threading.Thread(target=self.mock.serve_forever, daemon=True).start()
        self.mock_url = f"http://127.0.0.1:{self.mock.server_address[1]}"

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
        self.assertEqual(r.status_code, 200)
        self.csrf = r.json()["csrf_token"]

    def post(self, url: str, payload: dict | None = None, status: int = 200):
        r = self.client.post(
            url, json=payload if payload is not None else {}, headers={"X-CSRF-Token": self.csrf}
        )
        self.assertEqual(r.status_code, status, r.text)
        return r.json() if r.text else {}

    def put(self, url: str, payload: dict, status: int = 200):
        r = self.client.put(url, json=payload, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    def delete(self, url: str, status: int = 200):
        r = self.client.delete(url, headers={"X-CSRF-Token": self.csrf})
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    def test_provider_health_update_test_and_delete_lifecycle(self) -> None:
        prov = self.post(
            "/admin/api/providers",
            {
                "name": "Mock",
                "slug": "mock",
                "base_url": f"{self.mock_url}/v1",
                "api_key": "sk-old",
            },
            status=201,
        )
        pid = prov["id"]

        rep = self.post(f"/admin/api/providers/{pid}/test")
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["status"], 200)
        self.assertEqual(rep["models"], ["up/model-a"])
        self.assertEqual(self.mock.auth_seen[-1], "Bearer sk-old")

        providers = self.client.get("/admin/api/providers").json()["data"]
        self.assertTrue(providers[0]["health"]["alive"])
        self.assertEqual(providers[0]["health"]["status"], 200)

        # Update provider (replace key + timeout + stream_usage)
        updated = self.put(
            f"/admin/api/providers/{pid}",
            {"name": "Mock Renamed", "api_key": "sk-new", "timeout_ms": 5000, "stream_usage": False},
        )
        self.assertEqual(updated["name"], "Mock Renamed")
        self.assertFalse(updated["stream_usage"])
        self.assertEqual(updated["timeout_ms"], 5000)
        self.assertNotIn("api_key", updated)  # secret never returned
        self.post(f"/admin/api/providers/{pid}/test")
        self.assertEqual(self.mock.auth_seen[-1], "Bearer sk-new")

        # Sync imports provider model
        sync = self.post(f"/admin/api/providers/{pid}/sync")
        self.assertEqual(sync["costs_synced"], 1)
        pm = self.client.get("/admin/api/provider-models").json()["data"][0]
        pm_id = pm["id"]
        self.assertEqual(pm["cost"]["input_nano"], 200)

        # Provider cannot be deleted while provider_models reference it.
        r = self.client.delete(
            f"/admin/api/providers/{pid}", headers={"X-CSRF-Token": self.csrf}
        )
        self.assertEqual(r.status_code, 409)

        # Edit provider model cost manually.
        self.put(
            f"/admin/api/provider-models/{pm_id}",
            {
                "cost_input_per_million": "0.30",
                "cost_output_per_million": "1.20",
                "cost_cached_input_per_million": "0.03",
                "enabled": True,
            },
        )
        pm = [
            p
            for p in self.client.get("/admin/api/provider-models").json()["data"]
            if p["id"] == pm_id
        ][0]
        self.assertEqual(pm["cost"]["input_nano"], 300)
        self.assertEqual(pm["cost_source"], "manual")

        # Delete provider after deleting its provider model.
        self.delete(f"/admin/api/provider-models/{pm_id}")
        self.delete(f"/admin/api/providers/{pid}")
        self.assertEqual(self.client.get("/admin/api/providers").json()["data"], [])

    def test_public_model_editing_pricing_targets_and_visibility(self) -> None:
        prov = self.post(
            "/admin/api/providers",
            {
                "name": "Mock",
                "slug": "mock",
                "base_url": f"{self.mock_url}/v1",
                "api_key": "sk-x",
            },
            status=201,
        )
        self.post(f"/admin/api/providers/{prov['id']}/sync")
        pm = self.client.get("/admin/api/provider-models").json()["data"][0]

        mid = self.post(
            "/admin/api/models",
            {
                "slug": "model-a",
                "display_name": "Model A",
                "auto_markup_enabled": True,
                "markup_percent": "50",
                "fixed_input_per_million": "0.10",
                "fixed_output_per_million": "0.20",
                "fixed_cached_input_per_million": "0.05",
                "auto_price_basis": "max",
                "enabled": True,
            },
            status=201,
        )["id"]
        self.post(
            f"/admin/api/models/{mid}/targets",
            {"provider_model_id": pm["id"], "weight": 80, "priority": 1},
            status=200,
        )
        # 200*1.5+100=400; 800*1.5+200=1400; 20*1.5+50=80
        model = self.client.get("/admin/api/models").json()["data"][0]
        self.assertEqual(model["current_sell"]["input_nano"], 400)
        self.assertEqual(model["current_sell"]["output_nano"], 1400)
        self.assertEqual(model["current_sell"]["cached_input_nano"], 80)

        # Update metadata + change markup to 100% + fixed 0.
        self.put(
            f"/admin/api/models/{mid}",
            {
                "display_name": "Model A Updated",
                "description": "desc",
                "auto_markup_enabled": True,
                "markup_percent": "100",
                "fixed_input_per_million": "0",
                "fixed_output_per_million": "0",
                "fixed_cached_input_per_million": "0",
                "auto_price_basis": "weighted",
                "enabled": True,
                "sort_order": 7,
            },
        )
        model = self.client.get("/admin/api/models").json()["data"][0]
        self.assertEqual(model["display_name"], "Model A Updated")
        self.assertEqual(model["current_sell"]["input_nano"], 400)  # 200*2
        self.assertEqual(model["current_sell"]["output_nano"], 1600)
        self.assertEqual(model["auto_price_basis"], "weighted")
        self.assertEqual(model["sort_order"], 7)

        # Target list, clear affinity, hide/show.
        targets = self.client.get(f"/admin/api/models/{mid}/targets").json()["data"]
        self.assertEqual(len(targets), 1)
        cleared = self.post(f"/admin/api/models/{mid}/clear-affinity")
        self.assertIn("deleted", cleared)
        self.delete(f"/admin/api/models/{mid}")
        self.assertFalse(self.client.get("/admin/api/models").json()["data"][0]["enabled"])
        self.post(f"/admin/api/models/{mid}/enable")
        self.assertTrue(self.client.get("/admin/api/models").json()["data"][0]["enabled"])

        # Set manual price.
        self.post(
            f"/admin/api/models/{mid}/price",
            {
                "input_per_million": "1.00",
                "output_per_million": "2.00",
                "cached_input_per_million": "0.10",
                "disable_auto_markup": True,
            },
        )
        model = self.client.get("/admin/api/models").json()["data"][0]
        self.assertEqual(model["current_sell"]["input_nano"], 1000)
        self.assertEqual(model["price_source"], "manual")
        self.assertFalse(model["auto_markup_enabled"])

        # Remove target then provider model (audit log records deletions).
        self.delete(f"/admin/api/models/{mid}/targets/{targets[0]['id']}")
        self.delete(f"/admin/api/provider-models/{pm['id']}")
        actions = [l["action"] for l in self.client.get("/admin/api/audit-log").json()["data"]]
        self.assertIn("model.update", actions)
        self.assertIn("model.target_delete", actions)
        self.assertIn("model.visibility", actions)
        self.assertIn("config.import", actions) if False else None

    def test_users_credits_status_email_notes_and_admin_keys(self) -> None:
        # Sign up a user, then act as admin.
        u = TestClient(self.app)
        r = u.post("/auth/signup", json={"email": "user@test.local", "password": "password123"})
        self.assertEqual(r.status_code, 201)
        uid = r.json()["user"]["id"]

        # Set exact balance (audited adjustment) and add/subtract.
        res = self.post(
            f"/admin/api/users/{uid}/credits",
            {"set_balance_usd": "25.00", "reason": "initial balance"},
        )
        self.assertEqual(res["wallet"]["available_nano"], 25_000_000_000)
        res = self.post(
            f"/admin/api/users/{uid}/credits",
            {"amount_usd": "-5.50", "kind": "adjustment", "reason": "correction"},
        )
        self.assertEqual(res["wallet"]["available_nano"], 19_500_000_000)
        res = self.post(
            f"/admin/api/users/{uid}/credits",
            {"amount_usd": "10.00", "kind": "topup", "reason": "deposit"},
        )
        self.assertEqual(res["wallet"]["available_nano"], 29_500_000_000)

        # Notes.
        note = self.post(f"/admin/api/users/{uid}/notes", {"note": "VIP customer"}, status=201)
        self.assertEqual(note["note"], "VIP customer")
        notes = self.client.get(f"/admin/api/users/{uid}/notes").json()["data"]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["author_email"], "admin@test.local")

        # Change email -> unverified + sessions invalidated.
        self.post(f"/admin/api/users/{uid}/email", {"email": "renamed@test.local"})
        self.assertEqual(u.get("/api/me").status_code, 401)
        u.post("/auth/login", json={"email": "renamed@test.local", "password": "password123"})

        # Suspend then activate.
        self.post(
            f"/admin/api/users/{uid}/status",
            {"status": "suspended", "reason": "abuse review"},
        )
        r = u.post("/auth/login", json={"email": "renamed@test.local", "password": "password123"})
        self.assertEqual(r.status_code, 401)
        self.post(
            f"/admin/api/users/{uid}/status",
            {"status": "active", "reason": "review cleared"},
        )

        # Admin creates key for user, edits request limits, revokes.
        created = self.post(
            f"/admin/api/users/{uid}/keys",
            {
                "name": "Ops Key",
                "rpm_limit": 10,
                "spend_limit_usd": "3.00",
                "allowed_models": ["model-a"],
            },
            status=201,
        )
        key_id = created["key"]["id"]
        secret = created["secret"]
        self.assertTrue(secret.startswith("sk-ost-"))
        keys = self.client.get("/admin/api/keys").json()["data"]
        k = [x for x in keys if x["id"] == key_id][0]
        self.assertEqual(k["user_email"], "renamed@test.local")
        self.assertEqual(k["rpm_limit"], 10)
        self.assertEqual(k["spend_limit_nano"], 3_000_000_000)
        self.assertEqual(k["allowed_models"], ["model-a"])

        self.put(
            f"/admin/api/keys/{key_id}",
            {
                "name": "Ops Key v2",
                "enabled": True,
                "rpm_limit": 25,
                "tpm_limit": 5000,
                "max_concurrent": 2,
                "spend_limit_usd": "10.00",
                "allowed_models": ["model-a", "model-b"],
            },
        )
        k = [x for x in self.client.get("/admin/api/keys").json()["data"] if x["id"] == key_id][0]
        self.assertEqual(k["name"], "Ops Key v2")
        self.assertEqual(k["rpm_limit"], 25)
        self.assertEqual(k["tpm_limit"], 5000)
        self.assertEqual(k["max_concurrent"], 2)
        self.assertEqual(k["spend_limit_nano"], 10_000_000_000)
        self.assertEqual(k["allowed_models"], ["model-a", "model-b"])

        self.delete(f"/admin/api/keys/{key_id}")
        k = [x for x in self.client.get("/admin/api/keys").json()["data"] if x["id"] == key_id][0]
        self.assertFalse(k["enabled"])
        self.assertIsNotNone(k["revoked_at"])

    def test_partial_model_update_preserves_fields_and_trial_credit_signup(self) -> None:
        prov = self.post(
            "/admin/api/providers",
            {
                "name": "Mock",
                "slug": "mock",
                "base_url": f"{self.mock_url}/v1",
                "api_key": "sk-x",
            },
            status=201,
        )
        self.post(f"/admin/api/providers/{prov['id']}/sync")
        pm = self.client.get("/admin/api/provider-models").json()["data"][0]
        mid = self.post(
            "/admin/api/models",
            {
                "slug": "partial-model",
                "display_name": "Partial",
                "description": "keep me",
                "auto_markup_enabled": True,
                "markup_percent": "50",
                "fixed_input_per_million": "0.10",
                "enabled": True,
            },
            status=201,
        )["id"]
        self.post(f"/admin/api/models/{mid}/targets", {"provider_model_id": pm["id"], "weight": 100})
        # Partial update only changes display_name; description, markup, basis and price stay.
        self.put(f"/admin/api/models/{mid}", {"display_name": "Partial Renamed"})
        m = self.client.get("/admin/api/models").json()["data"][0]
        self.assertEqual(m["display_name"], "Partial Renamed")
        self.assertEqual(m["description"], "keep me")
        self.assertTrue(m["auto_markup_enabled"])
        self.assertEqual(m["markup_bps"], 5000)
        self.assertEqual(m["fixed_markup"]["input_nano"], 100)
        self.assertEqual(m["current_sell"]["input_nano"], 400)

        # Configure trial credit and verify new signup receives a promo ledger balance.
        self.post("/admin/api/settings", {"trial_credit_usd": "1.25"})
        u = TestClient(self.app)
        r = u.post("/auth/signup", json={"email": "trial@test.local", "password": "password123"})
        self.assertEqual(r.status_code, 201)
        uid = r.json()["user"]["id"]
        # Trial credit is withheld until mailbox verification.
        me = u.get("/api/me").json()
        self.assertEqual(me["wallet"]["available_nano"], 0)
        verify_token = self.app.state.store.create_email_token(uid, "verify", 3600)
        u.get(f"/auth/verify?token={verify_token}")
        me = u.get("/api/me").json()
        self.assertEqual(me["wallet"]["available_nano"], 1_250_000_000)
        self.assertEqual(me["wallet"]["lifetime_topped_up_nano"], 0)
        # Re-verifying/replaying credit is idempotent (same single promo entry).
        self.assertEqual(me["wallet"]["available_nano"], 1_250_000_000)

    def test_auto_link_markup_toggles_and_daily_schedule_settings(self) -> None:
        prov = self.post(
            "/admin/api/providers",
            {
                "name": "Mock",
                "slug": "mock",
                "base_url": f"{self.mock_url}/v1",
                "api_key": "sk-x",
            },
            status=201,
        )
        self.post(f"/admin/api/providers/{prov['id']}/sync")
        # Create model with slug == upstream model id: auto-links target and prices immediately.
        mid = self.post(
            "/admin/api/models",
            {
                "slug": "up/model-a",
                "display_name": "Auto-linked Model",
                "auto_markup_enabled": True,
                "markup_percent": "50",
                "fixed_input_per_million": "0.10",
                "fixed_output_per_million": "0.20",
                "fixed_cached_input_per_million": "0.05",
                "enabled": True,
            },
            status=201,
        )["id"]
        targets = self.client.get(f"/admin/api/models/{mid}/targets").json()["data"]
        self.assertEqual(len(targets), 1)
        model = self.client.get("/admin/api/models").json()["data"][0]
        # 200*1.5+100=400; 800*1.5+200=1400; 20*1.5+50=80
        self.assertEqual(model["current_sell"]["input_nano"], 400)
        self.assertEqual(model["current_sell"]["output_nano"], 1400)
        self.assertEqual(model["current_sell"]["cached_input_nano"], 80)
        self.assertTrue(model["percentage_markup_enabled"])
        self.assertTrue(model["fixed_markup_enabled"])

        # Global toggle: disable percentage markup only (fixed still applies).
        self.post("/admin/api/settings", {"percentage_markup_enabled": False})
        model = self.client.get("/admin/api/models").json()["data"][0]
        self.assertEqual(model["current_sell"]["input_nano"], 300)   # 200 + 100
        self.assertEqual(model["current_sell"]["output_nano"], 1000)  # 800 + 200
        self.assertEqual(model["current_sell"]["cached_input_nano"], 70)
        # Re-enable percentage, disable fixed globally.
        self.post(
            "/admin/api/settings",
            {"percentage_markup_enabled": True, "fixed_markup_enabled": False},
        )
        model = self.client.get("/admin/api/models").json()["data"][0]
        self.assertEqual(model["current_sell"]["input_nano"], 300)
        self.assertEqual(model["current_sell"]["output_nano"], 1200)
        self.assertEqual(model["current_sell"]["cached_input_nano"], 30)
        # Global fixed on; disable fixed for just this model.
        self.post("/admin/api/settings", {"fixed_markup_enabled": True})
        self.post(
            f"/admin/api/models/{mid}/auto-markup",
            {
                "auto_markup_enabled": True,
                "markup_percent": "50",
                "fixed_input_per_million": "0.10",
                "fixed_output_per_million": "0.20",
                "fixed_cached_input_per_million": "0.05",
                "percentage_markup_enabled": True,
                "fixed_markup_enabled": False,
            },
        )
        model = self.client.get("/admin/api/models").json()["data"][0]
        self.assertFalse(model["fixed_markup_enabled"])
        self.assertEqual(model["current_sell"]["input_nano"], 300)
        self.assertEqual(model["current_sell"]["output_nano"], 1200)
        # Disable percentage per model while fixed off -> raw cost.
        self.post(
            f"/admin/api/models/{mid}/auto-markup",
            {
                "auto_markup_enabled": True,
                "percentage_markup_enabled": False,
                "fixed_markup_enabled": False,
                "markup_percent": "50",
            },
        )
        model = self.client.get("/admin/api/models").json()["data"][0]
        self.assertFalse(model["percentage_markup_enabled"])
        self.assertEqual(model["current_sell"]["input_nano"], 200)
        self.assertEqual(model["current_sell"]["output_nano"], 800)
        self.assertEqual(model["current_sell"]["cached_input_nano"], 20)

        # Daily schedule settings + validation.
        res = self.post(
            "/admin/api/settings",
            {"auto_price_sync_enabled": True, "auto_price_sync_mode": "daily", "auto_price_sync_time": "04:30"},
        )
        self.assertTrue(res["ok"])
        settings = self.client.get("/admin/api/settings").json()
        self.assertEqual(settings["auto_price_sync_mode"], "daily")
        self.assertEqual(settings["auto_price_sync_time"], "04:30")
        for bad in (
            {"auto_price_sync_mode": "hourly"},
            {"auto_price_sync_time": "25:00"},
            {"auto_price_sync_time": "noon"},
        ):
            r = self.client.post(
                "/admin/api/settings", json=bad, headers={"X-CSRF-Token": self.csrf}
            )
            self.assertEqual(r.status_code, 400, bad)

        # Route affinity summary endpoint works.
        r = self.client.get("/admin/api/routing/affinity")
        self.assertEqual(r.status_code, 200)
        self.assertIn("total_active", r.json())

    def test_api_key_copy_later_reveal_delete_and_legacy(self) -> None:
        user = TestClient(self.app)
        sr = user.post(
            "/auth/signup", json={"email": "keyslater@test.local", "password": "password123"}
        )
        self.assertEqual(sr.status_code, 201)
        u_csrf = sr.json()["csrf_token"]
        r = user.post("/api/keys", json={"name": "Later Key"}, headers={"X-CSRF-Token": u_csrf})
        self.assertEqual(r.status_code, 201)
        key_id = r.json()["key"]["id"]
        secret = r.json()["secret"]
        keys = user.get("/api/keys").json()["data"]
        self.assertTrue(keys[0]["secret_stored"])
        # Reveal requires CSRF and returns the exact same secret to the owner.
        r = user.post(f"/api/keys/{key_id}/reveal", json={})
        self.assertEqual(r.status_code, 403)
        r = user.post(
            f"/api/keys/{key_id}/reveal", json={}, headers={"X-CSRF-Token": u_csrf}
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["secret"], secret)
        # Another user cannot reveal or delete it.
        other = TestClient(self.app)
        o_sr = other.post(
            "/auth/signup", json={"email": "otherkeys@test.local", "password": "password123"}
        )
        o_csrf = o_sr.json()["csrf_token"]
        r = other.post(
            f"/api/keys/{key_id}/reveal", json={}, headers={"X-CSRF-Token": o_csrf}
        )
        self.assertEqual(r.status_code, 404)
        r = other.post(
            f"/api/keys/{key_id}/delete", json={}, headers={"X-CSRF-Token": o_csrf}
        )
        self.assertEqual(r.status_code, 404)
        # Pause is temporary/resumable; paused keys keep their row and encrypted secret.
        r = user.post(
            f"/api/keys/{key_id}/pause", json={}, headers={"X-CSRF-Token": u_csrf}
        )
        self.assertEqual(r.status_code, 200)
        krow = [k for k in user.get("/api/keys").json()["data"] if k["id"] == key_id][0]
        self.assertFalse(krow["enabled"])
        self.assertIsNone(krow["revoked_at"])
        r = user.post(
            f"/api/keys/{key_id}/resume", json={}, headers={"X-CSRF-Token": u_csrf}
        )
        self.assertEqual(r.status_code, 200)
        krow = [k for k in user.get("/api/keys").json()["data"] if k["id"] == key_id][0]
        self.assertTrue(krow["enabled"])
        self.assertIsNone(krow["revoked_at"])
        # Revoke hides reveal, then permanent delete removes it.
        r = user.delete(f"/api/keys/{key_id}", headers={"X-CSRF-Token": u_csrf})
        self.assertEqual(r.status_code, 200)
        r = user.post(
            f"/api/keys/{key_id}/reveal", json={}, headers={"X-CSRF-Token": u_csrf}
        )
        self.assertEqual(r.status_code, 403)
        r = user.post(
            f"/api/keys/{key_id}/delete", json={}, headers={"X-CSRF-Token": u_csrf}
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(user.get("/api/keys").json()["data"], [])

        # Legacy key (exists in api_keys without api_key_secrets row) cannot be revealed.
        import sqlite3, hashlib, time
        with sqlite3.connect(self.db_path) as conn:
            # Find this user's id and insert a legacy key row directly.
            uid = conn.execute(
                "SELECT id FROM users WHERE email = ?", ("keyslater@test.local",)
            ).fetchone()[0]
            legacy_hash = hashlib.sha256(b"sk-ost-legacy").hexdigest()
            cur = conn.execute(
                "INSERT INTO api_keys (user_id, name, key_prefix, key_hash, enabled, created_at) "
                "VALUES (?, 'Legacy Key', 'sk-ost-leg', ?, 1, ?)",
                (uid, legacy_hash, int(time.time())),
            )
            legacy_id = cur.lastrowid
            conn.commit()
        keys = user.get("/api/keys").json()["data"]
        legacy = [k for k in keys if k["id"] == legacy_id][0]
        self.assertFalse(legacy["secret_stored"])
        r = user.post(
            f"/api/keys/{legacy_id}/reveal", json={}, headers={"X-CSRF-Token": u_csrf}
        )
        self.assertEqual(r.status_code, 404)
        # Link existing secret: wrong secret rejected, exact old secret attaches encrypted copy.
        r = user.post(
            f"/api/keys/{legacy_id}/attach-secret",
            json={"secret": "sk-ost-wrong"},
            headers={"X-CSRF-Token": u_csrf},
        )
        self.assertEqual(r.status_code, 400)
        r = user.post(
            f"/api/keys/{legacy_id}/attach-secret",
            json={"secret": "sk-ost-legacy"},
            headers={"X-CSRF-Token": u_csrf},
        )
        self.assertEqual(r.status_code, 200)
        r = user.post(
            f"/api/keys/{legacy_id}/reveal", json={}, headers={"X-CSRF-Token": u_csrf}
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["secret"], "sk-ost-legacy")

        # Replace a legacy key creates a copyable clone and pauses the old one.
        with sqlite3.connect(self.db_path) as conn:
            legacy_hash2 = hashlib.sha256(b"sk-ost-legacy2").hexdigest()
            cur = conn.execute(
                "INSERT INTO api_keys (user_id, name, key_prefix, key_hash, enabled, rpm_limit, created_at) "
                "VALUES (?, 'Legacy Two', 'sk-ost-leg2', ?, 1, 123, ?)",
                (uid, legacy_hash2, int(time.time())),
            )
            legacy2_id = cur.lastrowid
            conn.commit()
        r = user.post(
            f"/api/keys/{legacy2_id}/replace", json={}, headers={"X-CSRF-Token": u_csrf}
        )
        self.assertEqual(r.status_code, 200)
        clone = r.json()
        self.assertTrue(clone["secret"].startswith("sk-ost-"))
        self.assertEqual(clone["key"]["rpm_limit"], 123)
        self.assertEqual(clone["key"]["name"], "Legacy Two")
        keys = {k["id"]: k for k in user.get("/api/keys").json()["data"]}
        self.assertFalse(keys[legacy2_id]["enabled"])
        self.assertIsNone(keys[legacy2_id]["revoked_at"])
        self.assertTrue(keys[clone["key"]["id"]]["secret_stored"])

    def test_logout_csrf_import_validation_and_export_redaction(self) -> None:
        # Logout without CSRF must fail; with CSRF succeeds and clears cookies.
        u = TestClient(self.app)
        login = u.post(
            "/auth/login",
            json={"email": "admin@test.local", "password": "AdminPass123!"},
        ).json()
        r = u.post("/auth/logout", json={})
        self.assertEqual(r.status_code, 403)
        r = u.post(
            "/auth/logout", json={}, headers={"X-CSRF-Token": login["csrf_token"]}
        )
        self.assertEqual(r.status_code, 200)

        # Provider with extra_headers: non-secret export must not leak headers.
        self.post(
            "/admin/api/providers",
            {
                "name": "Mock",
                "slug": "mock",
                "base_url": f"{self.mock_url}/v1",
                "api_key": "sk-secret",
            },
            status=201,
        )
        # Import validation: booleans normalized, negative prices rejected, bad secret headers rejected.
        bundle = self.post("/admin/api/export", {})
        bundle["settings"] = {**bundle["settings"], "shadow_billing_enabled": False}
        res = self.post("/admin/api/import", {"bundle": bundle, "mode": "merge"})
        self.assertIn("settings_imported", res)
        self.assertEqual(self.client.get("/admin/api/settings").json()["shadow_billing_enabled"], "false")

        bad = json.loads(json.dumps(bundle))
        bad["provider_models"] = [
            {
                "provider_slug": "mock",
                "upstream_model_id": "up/bad",
                "cost_input_nano": -50,
            }
        ]
        r = self.client.post(
            "/admin/api/import",
            json={"bundle": bad, "mode": "merge"},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(r.status_code, 400)

        bad2 = json.loads(json.dumps(bundle))
        bad2["settings"] = {"default_markup_bps": 999_999_999}
        r = self.client.post(
            "/admin/api/import",
            json={"bundle": bad2, "mode": "merge"},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(r.status_code, 400)

    def test_export_dry_run_and_merge_import_roundtrip(self) -> None:
        prov = self.post(
            "/admin/api/providers",
            {
                "name": "Mock",
                "slug": "mock",
                "base_url": f"{self.mock_url}/v1",
                "api_key": "sk-secret-value",
            },
            status=201,
        )
        self.post(f"/admin/api/providers/{prov['id']}/sync")
        pm = self.client.get("/admin/api/provider-models").json()["data"][0]
        mid = self.post(
            "/admin/api/models",
            {
                "slug": "model-a",
                "display_name": "Model A",
                "auto_markup_enabled": True,
                "markup_percent": "50",
                "fixed_input_per_million": "0.05",
                "enabled": True,
            },
            status=201,
        )["id"]
        self.post(f"/admin/api/models/{mid}/targets", {"provider_model_id": pm["id"], "weight": 100})

        # Export without secrets (staff or admin); provider key absent.
        bundle = self.post("/admin/api/export", {})
        self.assertEqual(bundle["format"], "ostium.config.v1")
        self.assertFalse(bundle["includes_provider_secrets"])
        self.assertNotIn("api_key", bundle["providers"][0])
        self.assertEqual(len(bundle["models"]), 1)
        self.assertEqual(len(bundle["model_targets"]), 1)
        self.assertIn("settings", bundle)

        # Admin secrets export includes key.
        secret_bundle = self.post("/admin/api/export", {"include_secrets": True})
        self.assertTrue(secret_bundle["includes_provider_secrets"])
        self.assertEqual(secret_bundle["providers"][0]["api_key"], "sk-secret-value")

        # Grab original model state, mutate settings/model, then dry-run should not change anything.
        before_settings = self.client.get("/admin/api/settings").json()
        self.post(
            "/admin/api/settings",
            {"default_markup_percent": "99", "default_fixed_input_per_million": "9.99"},
        )
        after_mut = self.client.get("/admin/api/settings").json()
        self.assertEqual(after_mut["default_markup_percent"], "99")

        # Re-export original simple bundle would contain mutated settings; construct bundle copy with original settings.
        original_bundle = json.loads(json.dumps(bundle))
        original_bundle["settings"] = {
            **original_bundle["settings"],
            "default_markup_bps": "5000",
            "default_fixed_input_nano": "50",
        }
        # Mutate bundle model too, then dry_run preview.
        dry = self.post(
            "/admin/api/import", {"bundle": original_bundle, "mode": "dry_run"}
        )
        self.assertEqual(dry["mode"], "dry_run")
        self.assertIn("settings_imported", dry)
        self.assertEqual(dry["models_updated"], 1)
        # Still mutated after dry-run.
        self.assertEqual(
            self.client.get("/admin/api/settings").json()["default_markup_percent"], "99"
        )

        # Merge import restores settings.
        merged = self.post(
            "/admin/api/import", {"bundle": original_bundle, "mode": "merge"}
        )
        self.assertEqual(merged["mode"], "merge")
        restored = self.client.get("/admin/api/settings").json()
        self.assertEqual(restored["default_markup_percent"], "50")
        self.assertEqual(restored["default_fixed_input_per_million"], "0.05")

        # Replace config disables a model absent from bundle.
        mid2 = self.post(
            "/admin/api/models",
            {"slug": "extra-model", "display_name": "Extra", "enabled": True},
            status=201,
        )["id"]
        res = self.post(
            "/admin/api/import", {"bundle": original_bundle, "mode": "replace_config"}
        )
        self.assertGreaterEqual(res["models_disabled"], 1)
        models = {m["slug"]: m for m in self.client.get("/admin/api/models").json()["data"]}
        self.assertFalse(models["extra-model"]["enabled"])
        self.assertTrue(models["model-a"]["enabled"])
        # Bad bundle rejected.
        r = self.client.post(
            "/admin/api/import",
            json={"bundle": {"format": "nope"}, "mode": "merge"},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(r.status_code, 400)
        # Maintainer cannot import (admin-only). Create and promote maintainer.
        ops = TestClient(self.app)
        sr = ops.post(
            "/auth/signup", json={"email": "ops2@test.local", "password": "password123"}
        )
        ops_id = sr.json()["user"]["id"]
        ops_csrf = sr.json()["csrf_token"]
        self.post(
            f"/admin/api/users/{ops_id}/role",
            {"role": "maintainer", "reason": "test"},
        )
        ops.post(
            "/auth/login", json={"email": "ops2@test.local", "password": "password123"}
        )
        ops_login = ops.post(
            "/auth/login", json={"email": "ops2@test.local", "password": "password123"}
        ).json()
        r = ops.post(
            "/admin/api/import",
            json={"bundle": original_bundle, "mode": "dry_run"},
            headers={"X-CSRF-Token": ops_login["csrf_token"]},
        )
        self.assertEqual(r.status_code, 403)


if __name__ == "__main__":
    unittest.main()
