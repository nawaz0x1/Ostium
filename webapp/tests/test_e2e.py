"""End-to-end tests for the Python control plane + Rust data-plane gateway.

Run from the repo root (after building the gateway binary):
    cargo build -p ostium-gateway
    PYTHONPATH=webapp pytest -q webapp/tests

The suite spins up:
- a local mock upstream (Relace modality pricing + OpenAI chat JSON/SSE),
- the Rust `ostium-gateway` binary against the same SQLite DB,
- the Python FastAPI `ostium-web` app via Starlette TestClient.

It verifies RBAC/CSRF, hybrid auto-markup, Relace modality parsing, Python<->Rust
AES-256-GCM provider key compatibility, RedPill `/v1/models` ETag pricing, gateway
chat/streaming metering, and last-admin guard.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
WEBAPP_DIR = REPO_ROOT / "webapp"
if str(WEBAPP_DIR) not in sys.path:
    sys.path.insert(0, str(WEBAPP_DIR))

import requests  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from ostium_web.config import Config  # noqa: E402
from ostium_web.routes import create_app  # noqa: E402


class MockUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args: Any) -> None:
        pass

    def _send(self, code: int, body: bytes, content_type: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        server = self.server
        server.auth_seen.append(self.headers.get("Authorization"))  # type: ignore[attr-defined]
        if self.path.endswith("/models"):
            server.models_hits += 1  # type: ignore[attr-defined]
            if server.fail_models:  # type: ignore[attr-defined]
                self._send(500, json.dumps({"error": "models down"}).encode())
                return
            self._send(200, json.dumps(server.models_payload).encode())  # type: ignore[attr-defined]
            return
        self._send(404, json.dumps({"error": {"message": "not found"}}).encode())

    def do_POST(self) -> None:
        server = self.server
        server.chat_hits += 1  # type: ignore[attr-defined]
        n = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(n) if n else b"{}"
        try:
            body = json.loads(raw)
        except Exception:
            body = {}
        server.auth_seen.append(self.headers.get("Authorization"))  # type: ignore[attr-defined]
        server.last_chat_body = body  # type: ignore[attr-defined]
        if not self.path.endswith("/chat/completions"):
            self._send(404, json.dumps({"error": {"message": "not found"}}).encode())
            return
        if body.get("stream"):
            sse = (
                'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","choices":['
                '{"index":0,"delta":{"role":"assistant","content":"hello stream"}}]}\n\n'
                'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","choices":['
                '{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
                'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","choices":[],'
                '"usage":{"prompt_tokens":100,"completion_tokens":25,"total_tokens":125,'
                '"prompt_tokens_details":{"cached_tokens":80}}}\n\n'
                "data: [DONE]\n\n"
            )
            self._send(200, sse.encode(), "text/event-stream")
            return
        payload = {
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "reply from mock upstream",
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 200,
                "completion_tokens": 50,
                "total_tokens": 250,
                "prompt_tokens_details": {"cached_tokens": 150},
            },
        }
        self._send(200, json.dumps(payload).encode())


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def find_gateway_binary() -> Path | None:
    override = os.environ.get("OSTIUM_GATEWAY_BIN")
    candidates = (
        [Path(override)] if override else []
    ) + [
        REPO_ROOT / "target" / "debug" / "ostium-gateway",
        REPO_ROOT / "target" / "release" / "ostium-gateway",
    ]
    for c in candidates:
        if c.is_file() and os.access(c, os.X_OK):
            return c
    return None


class E2ESystemTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.gateway_bin = find_gateway_binary()
        if cls.gateway_bin is None:
            raise unittest.SkipTest(
                "ostium-gateway binary not found; run `cargo build -p ostium-gateway` first"
            )

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="ostium-py-e2e-")
        self.db_path = os.path.join(self.tmpdir, "ostium.db")
        self.enc_secret = "e2e-master-secret-32-byte-key!!"
        self._old_env = os.environ.get("OSTIUM_ENCRYPTION_KEY")
        os.environ["OSTIUM_ENCRYPTION_KEY"] = self.enc_secret
        self.addCleanup(self._cleanup_env)
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))

        self.mock_payload = {
            "object": "list",
            "data": [
                {
                    "id": "deepseek-ai/DeepSeek-V4.1-Flash-1214",
                    "name": "DeepSeek: DeepSeek V4.1 Flash 1214",
                    "input_modalities": [
                        {
                            "type": "text",
                            "supported_inputs": {
                                "max_context_length": {"value": 1048576, "unit": "token"}
                            },
                            "pricing": [
                                {
                                    "type": "prompt",
                                    "unit": "token",
                                    "cost_usd": "0.0000001",
                                },
                                {
                                    "type": "cached_prompt",
                                    "unit": "token",
                                    "cost_usd": "0.000000002",
                                },
                            ],
                        }
                    ],
                    "output_modalities": [
                        {
                            "type": "text",
                            "max_length": {"value": 1048576, "unit": "token"},
                            "pricing": [
                                {
                                    "type": "completion",
                                    "unit": "token",
                                    "cost_usd": "0.0000004",
                                }
                            ],
                        }
                    ],
                }
            ],
        }
        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstreamHandler)
        self.upstream.models_payload = self.mock_payload  # type: ignore[attr-defined]
        self.upstream.fail_models = False  # type: ignore[attr-defined]
        self.upstream.models_hits = 0  # type: ignore[attr-defined]
        self.upstream.chat_hits = 0  # type: ignore[attr-defined]
        self.upstream.auth_seen = []  # type: ignore[attr-defined]
        self.upstream.last_chat_body = None  # type: ignore[attr-defined]
        self.upstream_url = f"http://127.0.0.1:{self.upstream.server_address[1]}"
        self.upstream_thread = threading.Thread(
            target=self.upstream.serve_forever, daemon=True
        )
        self.upstream_thread.start()
        self.addCleanup(self.upstream.shutdown)
        self.addCleanup(self.upstream.server_close)

        cfg = Config(
            database_url=f"sqlite://{self.db_path}",
            db_path=self.db_path,
            bind_host="127.0.0.1",
            bind_port=3001,
            admin_email="admin@ostium.local",
            admin_password="AdminPass123!",
            secure_cookies=False,
            auth_rate_limit_per_min=10_000,
        )
        self.app = create_app(cfg)
        self.client = TestClient(self.app)
        resp = self.client.post(
            "/auth/login",
            json={"email": "admin@ostium.local", "password": "AdminPass123!"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.admin_csrf = resp.json()["csrf_token"]
        # This flow asserts shadow billing events; opt in explicitly (live billing is the default).
        shadow_on = self.client.post(
            "/admin/api/settings",
            json={"shadow_billing_enabled": True},
            headers={"X-CSRF-Token": self.admin_csrf},
        )
        self.assertEqual(shadow_on.status_code, 200, shadow_on.text)

    def _cleanup_env(self) -> None:
        if self._old_env is None:
            os.environ.pop("OSTIUM_ENCRYPTION_KEY", None)
        else:
            os.environ["OSTIUM_ENCRYPTION_KEY"] = self._old_env

    def _csrf(self, client: TestClient, token: str) -> dict[str, str]:
        return {"X-CSRF-Token": token}

    def _spawn_gateway(self) -> tuple[subprocess.Popen[bytes], str]:
        port = free_port()
        env = os.environ.copy()
        env.update(
            {
                "OSTIUM_DATABASE_URL": f"sqlite://{self.db_path}",
                "OSTIUM_ENCRYPTION_KEY": self.enc_secret,
                "OSTIUM_GATEWAY_BIND": f"127.0.0.1:{port}",
                "RUST_LOG": "warn",
            }
        )
        proc = subprocess.Popen(
            [str(self.gateway_bin)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        self.addCleanup(lambda: self._stop_gateway(proc))
        base = f"http://127.0.0.1:{port}"
        deadline = time.time() + 15
        while time.time() < deadline:
            if proc.poll() is not None:
                out = proc.stdout.read().decode(errors="replace") if proc.stdout else ""
                self.fail(f"gateway exited early: {out}")
            try:
                r = requests.get(f"{base}/health", timeout=0.5)
                if r.status_code == 200:
                    return proc, base
            except requests.RequestException:
                pass
            time.sleep(0.1)
        self.fail("gateway did not become healthy in time")

    @staticmethod
    def _stop_gateway(proc: subprocess.Popen[bytes]) -> None:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def test_full_control_plane_and_gateway_flow(self) -> None:
        # 1. Missing CSRF on a mutating admin endpoint -> 403.
        r = self.client.post(
            "/admin/api/settings", json={"default_markup_percent": "30"}
        )
        self.assertEqual(r.status_code, 403)
        self.assertIn("CSRF", r.json()["error"])

        # 2. Create provider (Python encrypts API key), then sync upstream /models.
        r = self.client.post(
            "/admin/api/providers",
            json={
                "name": "Relace Mock",
                "slug": "relace-mock",
                "base_url": f"{self.upstream_url}/v1",
                "api_key": "sk-mock-secret",
                "timeout_ms": 15000,
            },
            headers=self._csrf(self.client, self.admin_csrf),
        )
        self.assertEqual(r.status_code, 201, r.text)
        prov_id = r.json()["id"]

        r = self.client.post(
            f"/admin/api/providers/{prov_id}/sync",
            json={},
            headers=self._csrf(self.client, self.admin_csrf),
        )
        self.assertEqual(r.status_code, 200, r.text)
        report = r.json()
        self.assertEqual(report["upstream_models_seen"], 1)
        self.assertEqual(report["costs_synced"], 1)
        self.assertEqual(self.upstream.auth_seen[-1], "Bearer sk-mock-secret")

        pms = self.client.get("/admin/api/provider-models").json()["data"]
        self.assertEqual(len(pms), 1)
        pm = pms[0]
        self.assertEqual(pm["cost"]["input_nano"], 100)
        self.assertEqual(pm["cost"]["output_nano"], 400)
        self.assertEqual(pm["cost"]["cached_input_nano"], 2)
        self.assertEqual(pm["context_length"], 1048576)
        self.assertEqual(pm["max_output_tokens"], 1048576)

        # 3. Public model: 50% markup + fixed in $0.05 / out $0.20 / cached $0.01 per 1M.
        r = self.client.post(
            "/admin/api/models",
            json={
                "slug": "deepseek-v4.1-flash-1214",
                "display_name": "DeepSeek V4.1 Flash 1214",
                "description": "Fast coding model",
                "context_length": 1048576,
                "max_output_tokens": 1048576,
                "auto_markup_enabled": True,
                "markup_percent": "50",
                "fixed_input_per_million": "0.05",
                "fixed_output_per_million": "0.20",
                "fixed_cached_input_per_million": "0.01",
                "auto_price_basis": "max",
                "enabled": True,
            },
            headers=self._csrf(self.client, self.admin_csrf),
        )
        self.assertEqual(r.status_code, 201, r.text)
        model_id = r.json()["id"]

        r = self.client.post(
            f"/admin/api/models/{model_id}/targets",
            json={"provider_model_id": pm["id"], "weight": 100},
            headers=self._csrf(self.client, self.admin_csrf),
        )
        self.assertEqual(r.status_code, 200, r.text)

        # input 100*1.5 + 50 = 200; output 400*1.5 + 200 = 800; cached 2*1.5 + 10 = 13
        models = self.client.get("/admin/api/models").json()["data"]
        m = models[0]
        self.assertEqual(m["current_sell"]["input_nano"], 200)
        self.assertEqual(m["current_sell"]["output_nano"], 800)
        self.assertEqual(m["current_sell"]["cached_input_nano"], 13)
        self.assertEqual(m["price_source"], "auto_markup")
        self.assertEqual(m["applied_markup_bps"], 5000)

        # 4. Signup + promote to maintainer; old session invalidated; RBAC enforced.
        ops = TestClient(self.app)
        r = ops.post(
            "/auth/signup",
            json={"email": "ops@ostium.test", "password": "opspassword123"},
        )
        self.assertEqual(r.status_code, 201, r.text)
        ops_id = r.json()["user"]["id"]
        ops_csrf = r.json()["csrf_token"]
        r = self.client.post(
            f"/admin/api/users/{ops_id}/role",
            json={"role": "maintainer", "reason": "onboard ops"},
            headers=self._csrf(self.client, self.admin_csrf),
        )
        self.assertEqual(r.status_code, 200, r.text)
        # Old session was revoked by role change.
        self.assertEqual(ops.get("/api/me").status_code, 401)
        r = ops.post(
            "/auth/login",
            json={"email": "ops@ostium.test", "password": "opspassword123"},
        )
        self.assertEqual(r.status_code, 200)
        ops_csrf = r.json()["csrf_token"]
        # Maintainer cannot mutate global settings or roles.
        r = ops.post(
            "/admin/api/settings",
            json={"auto_price_sync_enabled": True},
            headers=self._csrf(ops, ops_csrf),
        )
        self.assertEqual(r.status_code, 403)
        r = ops.post(
            f"/admin/api/users/{ops_id}/role",
            json={"role": "admin", "reason": "escalate"},
            headers=self._csrf(ops, ops_csrf),
        )
        self.assertEqual(r.status_code, 403)
        # Maintainer CAN configure auto-markup + credits.
        r = ops.post(
            f"/admin/api/users/{ops_id}/credits",
            json={"amount_usd": "5.00", "kind": "topup", "reason": "test credit"},
            headers=self._csrf(ops, ops_csrf),
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["wallet"]["available_nano"], 5_000_000_000)

        # Last-admin guard: sole admin cannot be demoted.
        r = self.client.post(
            "/admin/api/users/1/role",
            json={"role": "user", "reason": "demote"},
            headers=self._csrf(self.client, self.admin_csrf),
        )
        self.assertEqual(r.status_code, 400)
        self.assertIn("last active admin", r.json()["error"])

        # 5. User API key (admin's own key for gateway call) and wallet credit.
        r = self.client.post(
            "/api/keys",
            json={"name": "e2e key"},
            headers=self._csrf(self.client, self.admin_csrf),
        )
        self.assertEqual(r.status_code, 201, r.text)
        api_key = r.json()["secret"]
        self.assertTrue(api_key.startswith("sk-ost-"))

        # 6. Start Rust gateway against the same DB. It decrypts the provider key
        #    written by Python (AES-256-GCM cross-compat) when loading its catalog.
        _proc, gw = self._spawn_gateway()

        r = requests.get(f"{gw}/v1/models", timeout=5)
        self.assertEqual(r.status_code, 200)
        etag = r.headers.get("etag")
        self.assertTrue(etag)
        catalog = r.json()
        self.assertEqual(len(catalog["data"]), 1)
        item = catalog["data"][0]
        self.assertEqual(item["id"], "deepseek-v4.1-flash-1214")
        self.assertEqual(item["pricing"]["prompt"], "0.0000002")
        self.assertEqual(item["pricing"]["completion"], "0.0000008")
        self.assertEqual(item["pricing"]["input_cache_read"], "0.000000013")
        self.assertEqual(item["pricing_per_million"]["prompt"], "0.2")
        self.assertEqual(item["pricing_per_million"]["completion"], "0.8")
        raw = json.dumps(item)
        self.assertNotIn("relace-mock", raw)
        self.assertNotIn("sk-mock", raw)

        r = requests.get(
            f"{gw}/v1/models", headers={"If-None-Match": etag}, timeout=5
        )
        self.assertEqual(r.status_code, 304)

        # 7. Non-streaming chat through Rust gateway -> mock upstream.
        r = requests.post(
            f"{gw}/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "X-Ostium-Session": "e2e-conv-1",
            },
            json={
                "model": "deepseek-v4.1-flash-1214",
                "messages": [{"role": "user", "content": "hello"}],
                "stream": False,
            },
            timeout=10,
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("X-Ostium-Request-Id", r.headers)
        self.assertNotIn("X-Gateway-Provider", r.headers)
        self.assertEqual(self.upstream.auth_seen[-1], "Bearer sk-mock-secret")
        self.assertEqual(
            self.upstream.last_chat_body["model"],  # type: ignore[index]
            "deepseek-ai/DeepSeek-V4.1-Flash-1214",
        )
        body = r.json()
        self.assertEqual(body["choices"][0]["message"]["content"], "reply from mock upstream")

        # Usage event recorded by Rust gateway, visible via Python dashboard API.
        time.sleep(0.15)
        usage = self.client.get("/api/usage").json()["data"]
        self.assertEqual(len(usage), 1)
        ev = usage[0]
        self.assertEqual(ev["input_tokens"], 50)  # 200 prompt - 150 cached
        self.assertEqual(ev["cached_input_tokens"], 150)
        self.assertEqual(ev["output_tokens"], 50)
        self.assertTrue(ev["shadow_billed"])
        # 50*200 + 150*13 + 50*800 = 10_000 + 1_950 + 40_000 = 51_950 nano
        self.assertEqual(ev["charge_nano"], 51_950)
        self.assertEqual(ev["cost_nano"], 50 * 100 + 150 * 2 + 50 * 400)
        self.assertEqual(ev["margin_nano"], 51_950 - (5000 + 300 + 20000))
        self.assertEqual(ev["affinity_status"], "new")

        # 8. Streaming chat (SSE pass-through) with same session -> affinity hit.
        r = requests.post(
            f"{gw}/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "X-Ostium-Session": "e2e-conv-1",
            },
            json={
                "model": "deepseek-v4.1-flash-1214",
                "messages": [{"role": "user", "content": "stream please"}],
                "stream": True,
            },
            timeout=10,
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("hello stream", r.text)
        self.assertIn("[DONE]", r.text)
        time.sleep(0.15)
        usage = self.client.get("/api/usage").json()["data"]
        self.assertEqual(len(usage), 2)
        self.assertTrue(usage[0]["stream"])
        self.assertEqual(usage[0]["input_tokens"], 20)
        self.assertEqual(usage[0]["cached_input_tokens"], 80)
        self.assertEqual(usage[0]["output_tokens"], 25)
        self.assertEqual(usage[0]["affinity_status"], "hit")
        self.assertEqual(usage[0]["charge_nano"], 20 * 200 + 80 * 13 + 25 * 800)

        # 9. Admin overview + audit log reflect the operations.
        ov = self.client.get("/admin/api/overview").json()
        self.assertEqual(ov["stats"]["total_requests"], 2)
        self.assertEqual(ov["stats"]["total_charge_nano"], 51_950 + (4000 + 1040 + 20000))
        # Profit breakdown: provider cost vs revenue vs profit per model and provider.
        self.assertEqual(len(ov["profit_by_model"]), 1)
        pm_row = ov["profit_by_model"][0]
        self.assertEqual(pm_row["model_slug"], "deepseek-v4.1-flash-1214")
        self.assertEqual(pm_row["provider_cost_nano"], 25_300 + 12_160)
        self.assertEqual(pm_row["revenue_nano"], 51_950 + 25_040)
        self.assertEqual(pm_row["profit_nano"], (51_950 + 25_040) - (25_300 + 12_160))
        self.assertEqual(len(ov["profit_by_provider"]), 1)
        pp_row = ov["profit_by_provider"][0]
        self.assertEqual(pp_row["provider_slug"], "relace-mock")
        self.assertEqual(pp_row["requests"], 2)
        self.assertGreater(pp_row["margin_bps"], 0)
        logs = self.client.get("/admin/api/audit-log").json()["data"]
        actions = [l["action"] for l in logs]
        self.assertIn("provider.create", actions)
        self.assertIn("provider.price_sync", actions)
        self.assertIn("model.create", actions)
        self.assertIn("user.role_change", actions)
        self.assertIn("wallet.credit_edit", actions)

        # 10. Pages render (Jinja2) and require auth.
        self.assertIn("Quantflow", self.client.get("/").text)
        self.assertIn("API Keys", self.client.get("/app").text)
        admin_html = self.client.get("/admin").text
        self.assertIn("Admin Console", admin_html)
        self.assertIn("deepseek-v4.1-flash-1214", admin_html)
        self.assertIn("All API Keys", admin_html)
        self.assertIn("Export &amp; Import Configuration", admin_html)
        anon = TestClient(self.app)
        self.assertEqual(anon.get("/api/keys").status_code, 401)
        self.assertEqual(anon.post("/admin/api/settings", json={}).status_code, 401)


    def test_restricted_model_access_and_global_rate_limit_enforcement(self) -> None:
        # Provider + upstream model + public model restricted to one user.
        r = self.client.post(
            "/admin/api/providers",
            json={
                "name": "Restricted Mock",
                "slug": "restricted-mock",
                "base_url": f"{self.upstream_url}/v1",
                "api_key": "sk-restricted-mock",
                "timeout_ms": 15000,
            },
            headers=self._csrf(self.client, self.admin_csrf),
        )
        self.assertEqual(r.status_code, 201, r.text)
        prov_id = r.json()["id"]
        r = self.client.post(
            f"/admin/api/providers/{prov_id}/sync",
            json={},
            headers=self._csrf(self.client, self.admin_csrf),
        )
        self.assertEqual(r.status_code, 200, r.text)
        pm_id = self.client.get("/admin/api/provider-models").json()["data"][0]["id"]

        allowed = TestClient(self.app)
        r = allowed.post(
            "/auth/signup",
            json={"email": "allowed-model@ostium.test", "password": "allowedpass123"},
        )
        self.assertEqual(r.status_code, 201, r.text)
        allowed_id = r.json()["user"]["id"]
        allowed_csrf = r.json()["csrf_token"]
        r = allowed.post(
            "/api/keys",
            json={"name": "allowed-key"},
            headers={"X-CSRF-Token": allowed_csrf},
        )
        self.assertEqual(r.status_code, 201, r.text)
        allowed_key = r.json()["secret"]

        denied = TestClient(self.app)
        r = denied.post(
            "/auth/signup",
            json={"email": "denied-model@ostium.test", "password": "deniedpass123"},
        )
        self.assertEqual(r.status_code, 201, r.text)
        denied_csrf = r.json()["csrf_token"]
        r = denied.post(
            "/api/keys",
            json={"name": "denied-key"},
            headers={"X-CSRF-Token": denied_csrf},
        )
        self.assertEqual(r.status_code, 201, r.text)
        denied_key = r.json()["secret"]

        r = self.client.post(
            "/admin/api/models",
            json={
                "slug": "secret-restricted-model",
                "display_name": "Secret Restricted Model",
                "auto_markup_enabled": True,
                "markup_percent": "50",
                "enabled": True,
                "visibility": "restricted",
                "allowed_user_ids": [allowed_id],
            },
            headers=self._csrf(self.client, self.admin_csrf),
        )
        self.assertEqual(r.status_code, 201, r.text)
        mid = r.json()["id"]
        r = self.client.post(
            f"/admin/api/models/{mid}/targets",
            json={"provider_model_id": pm_id, "weight": 100},
            headers=self._csrf(self.client, self.admin_csrf),
        )
        self.assertEqual(r.status_code, 200, r.text)

        # Brand site_name should flow into /v1/models owned_by.
        r = self.client.post(
            "/admin/api/settings",
            json={"site_name": "Restricted Brand"},
            headers=self._csrf(self.client, self.admin_csrf),
        )
        self.assertEqual(r.status_code, 200, r.text)

        _proc, gw = self._spawn_gateway()
        # Anonymous + denied never see restricted model; allowed key lists it.
        self.assertEqual(requests.get(f"{gw}/v1/models", timeout=5).json()["data"], [])
        denied_list = requests.get(
            f"{gw}/v1/models",
            headers={"Authorization": f"Bearer {denied_key}"},
            timeout=5,
        )
        self.assertEqual(denied_list.status_code, 200)
        self.assertEqual(denied_list.json()["data"], [])
        allowed_list = requests.get(
            f"{gw}/v1/models",
            headers={"Authorization": f"Bearer {allowed_key}"},
            timeout=5,
        )
        self.assertEqual(allowed_list.status_code, 200)
        self.assertEqual([m["id"] for m in allowed_list.json()["data"]], ["secret-restricted-model"])
        self.assertEqual(allowed_list.json()["data"][0]["owned_by"], "Restricted Brand")
        self.assertIn("private", allowed_list.headers.get("cache-control", ""))
        # Retrieve endpoint hides restricted model from anon/denied (404), shows to allowed.
        self.assertEqual(
            requests.get(f"{gw}/v1/models/secret-restricted-model", timeout=5).status_code, 404
        )
        self.assertEqual(
            requests.get(
                f"{gw}/v1/models/secret-restricted-model",
                headers={"Authorization": f"Bearer {denied_key}"},
                timeout=5,
            ).status_code,
            404,
        )
        self.assertEqual(
            requests.get(
                f"{gw}/v1/models/secret-restricted-model",
                headers={"Authorization": f"Bearer {allowed_key}"},
                timeout=5,
            ).status_code,
            200,
        )
        chat_body = {
            "model": "secret-restricted-model",
            "messages": [{"role": "user", "content": "hello restricted"}],
            "stream": False,
        }
        r = requests.post(
            f"{gw}/v1/chat/completions",
            headers={"Authorization": f"Bearer {denied_key}"},
            json=chat_body,
            timeout=5,
        )
        self.assertEqual(r.status_code, 404, r.text)
        r = requests.post(
            f"{gw}/v1/chat/completions",
            headers={"Authorization": f"Bearer {allowed_key}"},
            json=chat_body,
            timeout=5,
        )
        self.assertEqual(r.status_code, 200, r.text)

        # Global default RPM limit applies to keys without a per-key override.
        r = self.client.post(
            "/admin/api/settings",
            json={"rate_limits_enabled": True, "default_rpm_limit": 1},
            headers=self._csrf(self.client, self.admin_csrf),
        )
        self.assertEqual(r.status_code, 200, r.text)
        first = requests.post(
            f"{gw}/v1/chat/completions",
            headers={"Authorization": f"Bearer {allowed_key}"},
            json=chat_body,
            timeout=5,
        )
        second = requests.post(
            f"{gw}/v1/chat/completions",
            headers={"Authorization": f"Bearer {allowed_key}"},
            json=chat_body,
            timeout=5,
        )
        # Either the earlier allowed call or this first explicit call consumed the 1 RPM slot;
        # in both cases at least one of the two calls is rejected with 429 rate_limit_exceeded.
        codes = [first.status_code, second.status_code]
        self.assertIn(429, codes, codes)
        self.assertEqual(codes[-1], 429)
        self.assertIn("rate_limit_exceeded", second.text)
        # Disabling the master switch removes limits again.
        r = self.client.post(
            "/admin/api/settings",
            json={"rate_limits_enabled": False},
            headers=self._csrf(self.client, self.admin_csrf),
        )
        self.assertEqual(r.status_code, 200, r.text)
        after = requests.post(
            f"{gw}/v1/chat/completions",
            headers={"Authorization": f"Bearer {allowed_key}"},
            json=chat_body,
            timeout=5,
        )
        self.assertEqual(after.status_code, 200, after.text)



if __name__ == "__main__":
    unittest.main()
