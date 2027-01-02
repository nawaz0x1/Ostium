"""End-to-end tests for Anthropic `/v1/messages` + `/v1/messages/count_tokens` compatibility.

Runs the real Rust `ostium-gateway` binary against a mock OpenAI-compatible upstream and the
Python control plane for setup, verifying request/response/SSE translation, auth via x-api-key,
Anthropic-shaped errors, endpoint metering, and the free count_tokens estimate.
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


class AnthropicMockHandler(BaseHTTPRequestHandler):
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
                        "id": "mock/chat",
                        "pricing": {
                            "prompt": "0.0000001",
                            "completion": "0.0000004",
                            "input_cache_read": "0.00000001",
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
        self.server.last_body = body
        if body.get("stream"):
            sse = (
                'data: {"id":"c1","object":"chat.completion.chunk","choices":['
                '{"index":0,"delta":{"role":"assistant","content":"hello "}}]}\n\n'
                'data: {"id":"c1","object":"chat.completion.chunk","choices":['
                '{"index":0,"delta":{"content":"anthropic"}}]}\n\n'
                'data: {"id":"c1","object":"chat.completion.chunk","choices":['
                '{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
                'data: {"id":"c1","object":"chat.completion.chunk","choices":[],'
                '"usage":{"prompt_tokens":100,"completion_tokens":25,"total_tokens":125,'
                '"prompt_tokens_details":{"cached_tokens":80}}}\n\n'
                "data: [DONE]\n\n"
            )
            self._send(200, sse.encode(), "text/event-stream")
            return
        self._send(
            200,
            json.dumps(
                {
                    "id": "c1",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "reply text"},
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


class AnthropicE2ETest(unittest.TestCase):
    def setUp(self) -> None:
        self.gateway_bin = find_gateway_binary()
        if self.gateway_bin is None:
            self.skipTest("ostium-gateway binary not built")
        self.tmpdir = tempfile.mkdtemp(prefix="ostium-anth-")
        self.db_path = os.path.join(self.tmpdir, "ostium.db")
        self.enc = "anthropic-test-secret-key"
        old = os.environ.get("OSTIUM_ENCRYPTION_KEY")
        os.environ["OSTIUM_ENCRYPTION_KEY"] = self.enc
        self.addCleanup(
            lambda: os.environ.pop("OSTIUM_ENCRYPTION_KEY", None)
            if old is None
            else os.environ.__setitem__("OSTIUM_ENCRYPTION_KEY", old)
        )
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))

        self.mock = ThreadingHTTPServer(("127.0.0.1", 0), AnthropicMockHandler)
        self.mock.last_body = None  # type: ignore[attr-defined]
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
        self._setup_catalog()
        self.api_key = self.client.post(
            "/api/keys", json={"name": "anth-key"}, headers={"X-CSRF-Token": self.csrf}
        ).json()["secret"]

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

    def _setup_catalog(self) -> None:
        prov = self.client.post(
            "/admin/api/providers",
            json={
                "name": "AnthMock",
                "slug": "anth-mock",
                "base_url": f"http://127.0.0.1:{self.mock.server_address[1]}/v1",
                "api_key": "sk-anth",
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
                "slug": "anthropic-demo-model",
                "display_name": "Anthropic Demo Model",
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

    def test_messages_json_streaming_count_tokens_and_errors(self) -> None:
        # Non-streaming /v1/messages with x-api-key auth.
        r = requests.post(
            f"{self.gw}/v1/messages",
            headers={"x-api-key": self.api_key, "anthropic-version": "2023-06-01"},
            json={
                "model": "anthropic-demo-model",
                "max_tokens": 128,
                "system": "Be brief.",
                "messages": [{"role": "user", "content": "Hello Anthropic"}],
            },
            timeout=10,
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.headers.get("X-Ostium-Request-Id"))
        anth = r.json()
        self.assertEqual(anth["type"], "message")
        self.assertEqual(anth["role"], "assistant")
        self.assertEqual(anth["model"], "anthropic-demo-model")
        self.assertEqual(anth["content"][0]["type"], "text")
        self.assertEqual(anth["content"][0]["text"], "reply text")
        self.assertEqual(anth["stop_reason"], "end_turn")
        self.assertEqual(anth["usage"]["input_tokens"], 50)  # 200 - 150 cached
        self.assertEqual(anth["usage"]["cache_read_input_tokens"], 150)
        self.assertEqual(anth["usage"]["output_tokens"], 50)
        # Upstream received translated OpenAI body with system message + upstream model id.
        sent = self.mock.last_body  # type: ignore[attr-defined]
        self.assertEqual(sent["model"], "mock/chat")
        self.assertEqual(sent["message"] if "message" in sent else sent["messages"][0]["role"], "system")
        self.assertEqual(sent["messages"][0]["content"], "Be brief.")

        # Streaming SSE translation event order.
        r = requests.post(
            f"{self.gw}/v1/messages",
            headers={"Authorization": f"Bearer {self.api_key}"},
            json={
                "model": "anthropic-demo-model",
                "max_tokens": 128,
                "stream": True,
                "messages": [{"role": "user", "content": "stream me"}],
            },
            timeout=10,
        )
        self.assertEqual(r.status_code, 200, r.text)
        text = r.text
        self.assertIn("event: message_start", text)
        self.assertIn("event: content_block_start", text)
        self.assertIn('"type":"text_delta"', text)
        self.assertIn('"text":"hello "', text)
        self.assertIn('"text":"anthropic"', text)
        self.assertIn("event: content_block_stop", text)
        self.assertIn("event: message_delta", text)
        self.assertIn('"stop_reason":"end_turn"', text)
        self.assertIn("event: message_stop", text)
        self.assertLess(text.find("event: message_start"), text.find("event: message_stop"))

        # count_tokens is free/auth-required and returns Anthropic shape.
        r = requests.post(
            f"{self.gw}/v1/messages/count_tokens",
            headers={"x-api-key": self.api_key},
            json={
                "model": "anthropic-demo-model",
                "messages": [{"role": "user", "content": "Count these tokens please"}],
            },
            timeout=10,
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertGreater(r.json()["input_tokens"], 0)

        # Errors use Anthropic envelope shape.
        r = requests.post(
            f"{self.gw}/v1/messages",
            json={"model": "anthropic-demo-model", "max_tokens": 10, "messages": []},
            timeout=10,
        )
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.json()["type"], "error")
        self.assertEqual(r.json()["error"]["type"], "authentication_error")

        r = requests.post(
            f"{self.gw}/v1/messages",
            headers={"x-api-key": self.api_key},
            json={"model": "unknown-model", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]},
            timeout=10,
        )
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.json()["error"]["type"], "not_found_error")

        r = requests.post(
            f"{self.gw}/v1/messages",
            headers={"x-api-key": self.api_key},
            json={"model": "anthropic-demo-model", "max_tokens": 10},
            timeout=10,
        )
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["error"]["type"], "invalid_request_error")

        # Usage events record endpoint /v1/messages for both JSON and stream calls.
        time.sleep(0.15)
        usage = self.client.get("/api/usage").json()["data"]
        self.assertEqual(len(usage), 2)
        self.assertEqual({u["endpoint"] for u in usage}, {"/v1/messages"})
        self.assertTrue(any(u["stream"] for u in usage))


if __name__ == "__main__":
    unittest.main()
