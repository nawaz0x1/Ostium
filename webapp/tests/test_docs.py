"""Documentation consistency tests: required docs exist, links resolve, and /docs page renders."""

from __future__ import annotations

import os
import re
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


class DocsTest(unittest.TestCase):
    def test_required_docs_exist_with_key_content(self) -> None:
        expected = {
            "README.md": ["OpenAI", "Anthropic", "Python", "Rust", "/docs"],
            "AGENTS.md": ["Critical Invariants", "webapp/", "ostium-gateway"],
            "SECURITY.md": ["OSTIUM_ENCRYPTION_KEY", "CSRF", "Python"],
            "CHANGELOG.md": ["0.2.0-alpha.0", "Anthropic"],
            "docs/SETUP.md": ["python -m ostium_web", "systemd", "Caddy", "Litestream", "/docs"],
            "docs/ARCHITECTURE.md": ["Design Choices", "/v1/messages", "auto-markup", "proxy_chat"],
            "docs/ADMIN_GUIDE.md": ["Users", "API Keys", "Import", "Test All Providers"],
            "docs/API_REFERENCE.md": ["/v1/chat/completions", "/v1/messages", "/admin/api/settings"],
            "docs/OPERATIONS.md": ["Backup", "Troubleshooting", "shadow_billing_enabled"],
            "docs/TESTING.md": ["pytest", "test_anthropic.py", "test_gateway_limits.py"],
            "docs/WEBAPP_TRANSITION.md": ["AES-256-GCM", "Argon2id", "nano-USD", "rollback"],
            "docs/HANDOFF.md": ["Current snapshot", "AWS", "Gotchas / invariants to preserve"],
            "docs/ANTSEED.md": ["Quantropy", "6881", "6882", "ANTSEED_IDENTITY_HEX", "status=127"],
            "docs/DEPLOYMENT.md": ["Cloudflare Tunnel", "migrations/", "User=ec2-user"],
            "docs/PLAN.md": ["Implementation status update"],
        }
        for rel, needles in expected.items():
            p = REPO_ROOT / rel
            self.assertTrue(p.is_file(), f"missing doc {rel}")
            text = p.read_text(encoding="utf-8")
            for needle in needles:
                self.assertIn(needle, text, f"{rel} missing expected content {needle!r}")

    def test_readme_relative_links_resolve(self) -> None:
        text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        links = re.findall(r"\]\(([^)#]+)\)", text)
        checked = 0
        for link in links:
            if link.startswith(("http://", "https://", "mailto:", "api.", "/")):
                continue
            target = (REPO_ROOT / link).resolve()
            self.assertTrue(target.exists(), f"broken README link: {link}")
            checked += 1
        self.assertGreater(checked, 5)

    def test_docs_connect_page_renders_all_snippets(self) -> None:
        tmpdir = tempfile.mkdtemp(prefix="ostium-docs-")
        old = os.environ.get("OSTIUM_ENCRYPTION_KEY")
        os.environ["OSTIUM_ENCRYPTION_KEY"] = "docs-test-key"
        try:
            cfg = Config(
                database_url=f"sqlite://{tmpdir}/ostium.db",
                db_path=f"{tmpdir}/ostium.db",
                bind_host="127.0.0.1",
                bind_port=3001,
                admin_email="admin@test.local",
                admin_password="AdminPass123!",
                secure_cookies=False,
                auth_rate_limit_per_min=100,
            )
            app = create_app(cfg)
            client = TestClient(app)
            r = client.get("/docs")
            self.assertEqual(r.status_code, 200)
            html = r.text
            for needle in (
                "OpenAI-compatible",
                "Anthropic Messages",
                "/v1/chat/completions",
                "/v1/messages",
                "from openai import OpenAI",
                "Anthropic Python SDK",
                "Claude Code",
                "Codex",
                "OpenCode",
                "opencode.json",
                "config.toml",
                "sk-ost-",
                "curl",
                "copyBlock",
                "modelSelect",
            ):
                self.assertIn(needle, html, f"/docs missing {needle!r}")
            admin_template = (
                REPO_ROOT / "webapp" / "ostium_web" / "templates" / "admin.html"
            ).read_text(encoding="utf-8")
            self.assertIn("parseMarkupInput", admin_template)
            self.assertIn("normalizeMarkupPercent", admin_template)
            self.assertIn("Fraction detected", admin_template)
            r2 = client.get("/connect", follow_redirects=False)
            self.assertIn(r2.status_code, (301, 302, 303, 307, 308))
        finally:
            if old is None:
                os.environ.pop("OSTIUM_ENCRYPTION_KEY", None)
            else:
                os.environ["OSTIUM_ENCRYPTION_KEY"] = old
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
