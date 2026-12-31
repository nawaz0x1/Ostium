"""Entrypoint for the Python control-plane server (`ostium-web`).

Run directly:
    python -m ostium_web
or with uvicorn (module-level `app` is exported for ASGI servers):
    PYTHONPATH=webapp uvicorn ostium_web.main:app --host 127.0.0.1 --port 3001
    PYTHONPATH=webapp uvicorn ostium_web.main:app --host 127.0.0.1 --port 3001 --workers 2 --proxy-headers

Systemd deployments can use `--factory ostium_web.main:create_app` or the
console script installed by `pip install -e webapp`.
"""

from __future__ import annotations

import logging
import os

import uvicorn

from .config import load_config
from .routes import create_app

log = logging.getLogger("ostium_web")

# Module-level ASGI application for `uvicorn ostium_web.main:app` / tests.
# Importing this module initializes the shared DB (migrations + optional admin seeding) once;
# `python -m ostium_web` and the installed `ostium-web` console script both call `run()` below.
app = create_app()


def run() -> None:
    """Starts Uvicorn with the configured bind host/port (single process, threadpool routes)."""
    cfg = load_config()
    debug = "debug" in os.environ.get("RUST_LOG", "").lower()
    log.info("ostium-web listening on http://%s:%s", cfg.bind_host, cfg.bind_port)
    uvicorn.run(
        app,
        host=cfg.bind_host,
        port=cfg.bind_port,
        log_level="debug" if debug else "info",
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
        timeout_keep_alive=30,
        access_log=True,
    )


if __name__ == "__main__":
    run()
