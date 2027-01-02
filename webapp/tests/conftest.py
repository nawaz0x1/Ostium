"""Test-suite environment defaults (mock upstreams bind to loopback)."""

import os

os.environ.setdefault("OSTIUM_ALLOW_PRIVATE_UPSTREAMS", "1")
