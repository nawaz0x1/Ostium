# Convenience wrappers for the Ostium Rust gateway + Python control plane.
# The legacy C prototype was removed from `main` and remains only in the
# `v0.1.0-alpha` git tag for historical reference.
#
# See docs/SETUP.md for the full local + production runbook and
# docs/WEBAPP_TRANSITION.md for the Python webapp architecture.
#
#   make            -> release build of ostium-gateway (Rust)
#   make web-install-> install Python webapp dependencies
#   make check      -> Rust fmt/clippy/tests + Python webapp pytest suite (same as CI)
#   make run-web    -> run Python control plane on :3001
#   make run-gateway-> run Rust data plane on :3000

CARGO ?= cargo
WEB_PYTHON ?= python3
PYTHONPATH_WEBAPP := PYTHONPATH=webapp

all: build

build:
	$(CARGO) build --release --workspace

test:
	$(CARGO) test --workspace

fmt:
	$(CARGO) fmt --all

lint:
	$(CARGO) clippy --workspace --all-targets -- -D warnings

web-install:
	$(WEB_PYTHON) -m pip install -r webapp/requirements-dev.txt

web-test:
	$(CARGO) build -p ostium-gateway
	PYTHONPATH="webapp$${PYTHONPATH:+:$$PYTHONPATH}" $(WEB_PYTHON) -m pytest -q webapp/tests

check:
	$(CARGO) fmt --all -- --check
	$(CARGO) clippy --workspace --all-targets -- -D warnings
	$(CARGO) test --workspace
	$(MAKE) web-test

run-web:
	$(PYTHONPATH_WEBAPP) $(WEB_PYTHON) -m ostium_web

run-gateway:
	$(CARGO) run -p ostium-gateway

clean:
	$(CARGO) clean
	rm -rf webapp/.pytest_cache
	find webapp -type d -name __pycache__ -prune -exec rm -rf {} +

.PHONY: all build test fmt lint web-install web-test check run-web run-gateway clean
