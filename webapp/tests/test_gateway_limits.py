"""End-to-end gateway enforcement tests for admin-configured API-key limits.

Verifies RPM, TPM, and max-concurrent limits configured through the Python admin
API are enforced by the Rust `ostium-gateway` (`429 rate_limit_exceeded`).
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

REPO_ROOT = Path(__file__).resolve().parents[2]
WEBAPP_DIR = REPO_ROOT / "webapp"
if str(WEBAPP_DIR) not in sys.path:
    sys.path.insert(0, str(WEBAPP_DIR))

import requests  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from ostium_web.config import Config  # noqa: E402
from ostium_web.routes import create_app  # noqa: E402


class SlowMockHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, code: int, raw: bytes, ctype: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path.endswith("/models"):
            payload = {
                "object": "list",
                "data": [
                    {
                        "id": "limit/model",
                        "pricing": {
                            "prompt": "0.0000001",
                            "completion": "0.0000004",
                        },
                    }
                ],
            }
            self._send(200, json.dumps(payload).encode())
        else:
            self._send(404, b"{}")

    def do_POST(self) -> None:
        n = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(n) if n else b"{}"
        body = json.loads(raw or b"{}")
        if body.get("stream"):
            time.sleep(self.server.stream_delay)  # type: ignore[attr-defined]
            sse = (
                'data: {"id":"c","object":"chat.completion.chunk","choices":['
                '{"index":0,"delta":{"role":"assistant","content":"ok"}}]}\n\n'
                'data: {"id":"c","object":"chat.completion.chunk","choices":[],'
                '"usage":{"prompt_tokens":10,"completion_tokens":2,"total_tokens":12}}\n\n'
                "data: [DONE]\n\n"
            )
            self._send(200, sse.encode(), "text/event-stream")
            return
        self._send(
            200,
            json.dumps(
                {
                    "id": "c",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "ok"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
                }
            ).encode(),
        )


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def find_gateway_binary() -> Path | None:
    override = os.environ.get("OSTIUM_GATEWAY_BIN")
    candidates = ([Path(override)] if override else []) + [
        REPO_ROOT / "target" / "debug" / "ostium-gateway",
        REPO_ROOT / "target" / "release" / "ostium-gateway",
    ]
    for c in candidates:
        if c.is_file() and os.access(c, os.X_OK):
            return c
    return None


class GatewayLimitsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.gateway_bin = find_gateway_binary()
        if self.gateway_bin is None:
            self.skipTest("ostium-gateway binary not built")
        self.tmpdir = tempfile.mkdtemp(prefix="ostium-limits-")
        self.db_path = os.path.join(self.tmpdir, "ostium.db")
        self.enc = "limits-test-secret-key"
        old = os.environ.get("OSTIUM_ENCRYPTION_KEY")
        os.environ["OSTIUM_ENCRYPTION_KEY"] = self.enc
        self.addCleanup(
            lambda: os.environ.pop("OSTIUM_ENCRYPTION_KEY", None)
            if old is None
            else os.environ.__setitem__("OSTIUM_ENCRYPTION_KEY", old)
        )
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))

        self.mock = ThreadingHTTPServer(("127.0.0.1", 0), SlowMockHandler)
        self.mock.stream_delay = 1.2  # type: ignore[attr-defined]
        self.addCleanup(self.mock.shutdown)
        self.addCleanup(self.mock.server_close)
        threading.Thread(target=self.mock.serve_forever, daemon=True).start()

        cfg = Config(
            database_url=f"sqlite://{self.db_path}",
            db_path=self.db_path,
            bind_host="127.0.0.1",
            bind_port=3001,
            admin_email="admin@test.local",
            admin_password="AdminPass123!",
            secure_cookies=False,
            auth_rate_limit_per_min=1000,
        )
        self.app = create_app(cfg)
        self.client = TestClient(self.app)
        r = self.client.post(
            "/auth/login",
            json={"email": "admin@test.local", "password": "AdminPass123!"},
        )
        self.csrf = r.json()["csrf_token"]
        # Gateway tests exercise routing/limits without funding wallets; opt into shadow billing.
        shadow_on = self.client.post(
            "/admin/api/settings",
            json={"shadow_billing_enabled": True},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(shadow_on.status_code, 200, shadow_on.text)

        # Set up provider -> synced model -> public model -> target.
        prov = self.client.post(
            "/admin/api/providers",
            json={
                "name": "LimitMock",
                "slug": "limit-mock",
                "base_url": f"http://127.0.0.1:{self.mock.server_address[1]}/v1",
                "api_key": "sk-limit",
            },
            headers={"X-CSRF-Token": self.csrf},
        ).json()
        self.client.post(
            f"/admin/api/providers/{prov['id']}/sync",
            json={},
            headers={"X-CSRF-Token": self.csrf},
        )
        pm = self.client.get("/admin/api/provider-models").json()["data"][0]
        mid = self.client.post(
            "/admin/api/models",
            json={
                "slug": "limit-model",
                "display_name": "Limit Model",
                "auto_markup_enabled": True,
                "markup_percent": "50",
                "enabled": True,
            },
            headers={"X-CSRF-Token": self.csrf},
        ).json()["id"]
        self.client.post(
            f"/admin/api/models/{mid}/targets",
            json={"provider_model_id": pm["id"], "weight": 100},
            headers={"X-CSRF-Token": self.csrf},
        )

        # Spawn Rust gateway.
        port = free_port()
        env = os.environ.copy()
        env.update(
            {
                "OSTIUM_DATABASE_URL": f"sqlite://{self.db_path}",
                "OSTIUM_ENCRYPTION_KEY": self.enc,
                "OSTIUM_GATEWAY_BIND": f"127.0.0.1:{port}",
                "RUST_LOG": "warn",
            }
        )
        self.proc = subprocess.Popen(
            [str(self.gateway_bin)], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )
        self.addCleanup(self._stop_gateway)
        self.gw = f"http://127.0.0.1:{port}"
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                if requests.get(f"{self.gw}/health", timeout=0.5).status_code == 200:
                    break
            except requests.RequestException:
                pass
            time.sleep(0.1)
        else:
            self.fail("gateway did not start")

    def _stop_gateway(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def _make_key(self, **limits) -> tuple[int, str]:
        r = self.client.post(
            "/api/keys",
            json={"name": "limit-key"},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(r.status_code, 201)
        key_id = r.json()["key"]["id"]
        secret = r.json()["secret"]
        if limits:
            rr = self.client.put(
                f"/admin/api/keys/{key_id}",
                json=limits,
                headers={"X-CSRF-Token": self.csrf},
            )
            self.assertEqual(rr.status_code, 200, rr.text)
        return key_id, secret

    def _chat(self, secret: str, stream: bool = False, timeout: float = 10):
        return requests.post(
            f"{self.gw}/v1/chat/completions",
            headers={"Authorization": f"Bearer {secret}"},
            json={
                "model": "limit-model",
                "messages": [{"role": "user", "content": "hello"}],
                "stream": stream,
            },
            timeout=timeout,
        )

    def test_tpm_rpm_and_concurrency_limits_enforced_by_gateway(self) -> None:
        # TPM limit of 1 token: estimated prompt > 1 => immediate 429.
        _id, tpm_key = self._make_key(tpm_limit=1)
        r = self._chat(tpm_key)
        self.assertEqual(r.status_code, 429, r.text)
        self.assertEqual(r.json()["error"]["code"], "rate_limit_exceeded")
        self.assertIn("TPM", r.json()["error"]["message"])

        # RPM limit of 1: first succeeds, second immediately 429.
        _id, rpm_key = self._make_key(rpm_limit=1)
        r1 = self._chat(rpm_key)
        self.assertEqual(r1.status_code, 200, r1.text)
        r2 = self._chat(rpm_key)
        self.assertEqual(r2.status_code, 429, r2.text)
        self.assertIn("RPM", r2.json()["error"]["message"])

        # Concurrency limit of 1: while a slow stream is in flight, another call gets 429.
        _id, conc_key = self._make_key(max_concurrent=1)
        result: list[int] = []

        def slow_call() -> None:
            try:
                rr = self._chat(conc_key, stream=True, timeout=15)
                result.append(rr.status_code)
            except requests.RequestException:
                result.append(0)

        t = threading.Thread(target=slow_call)
        t.start()
        time.sleep(0.25)
        second = self._chat(conc_key)
        t.join(timeout=10)
        self.assertEqual(second.status_code, 429, second.text)
        self.assertIn("concurrent", second.json()["error"]["message"].lower())
        self.assertEqual(result, [200])


if __name__ == "__main__":
    unittest.main()
