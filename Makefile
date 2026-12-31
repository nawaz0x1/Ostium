# Convenience wrappers around cargo for the Ostium Rust workspace.
# The legacy C prototype was removed from `main` and remains only in the
# `v0.1.0-alpha` git tag for historical reference.
#
# See docs/SETUP.md for the full local + production runbook.
#   make            -> release build of ostium-gateway + ostium-web
#   make check      -> fmt check + clippy (-D warnings) + tests (same as CI)
#   make run-web    -> run control plane on :3001 (uses env from docs/SETUP.md)
#   make run-gateway-> run data plane on :3000

CARGO ?= cargo

all: build

build:
	$(CARGO) build --release --workspace

test:
	$(CARGO) test --workspace

fmt:
	$(CARGO) fmt --all

lint:
	$(CARGO) clippy --workspace --all-targets -- -D warnings

check:
	$(CARGO) fmt --all -- --check
	$(CARGO) clippy --workspace --all-targets -- -D warnings
	$(CARGO) test --workspace

run-web:
	$(CARGO) run -p ostium-web

run-gateway:
	$(CARGO) run -p ostium-gateway

clean:
	$(CARGO) clean

.PHONY: all build test fmt lint check run-web run-gateway clean
