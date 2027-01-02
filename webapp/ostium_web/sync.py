"""Upstream `/models` price fetch + auto-markup synchronization.

Mirrors `crates/gateway/src/sync.rs`: fetches `GET {base_url}/models` with the
decrypted provider key, parses pricing via `ostium_web.pricing` (RedPill,
OpenRouter, Relace modality arrays, pricing_per_million, LiteLLM), and calls
`Store.sync_provider_models_and_reprice` which preserves manual overrides.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Any
from urllib.parse import urlsplit

import requests

import os

from .pricing import parse_upstream_models_payload
from .store import Store, StoreError, normalise_rates
from .url_policy import validate_http_url


class SyncError(Exception):
    pass


def _allow_private_upstreams() -> bool:
    return os.environ.get("OSTIUM_ALLOW_PRIVATE_UPSTREAMS", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _validate_provider_url(url: str) -> None:
    """SSRF guard: https/http only, rejects metadata/link-local/reserved targets and redirects.

    Loopback/private upstreams are rejected by default and allowed only with explicit
    ``OSTIUM_ALLOW_PRIVATE_UPSTREAMS=1`` (for self-hosted operator deployments).
    """
    try:
        clean = validate_http_url(url, "provider base_url", allow_query=False, allow_fragment=False)
    except ValueError as exc:
        raise SyncError(str(exc)) from exc
    parts = urlsplit(clean)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise SyncError(f"could not resolve provider host: {exc}") from exc
    allow_private = _allow_private_upstreams()
    for info in infos:
        addr = str(info[4][0])
        try:
            ip = ipaddress.ip_address(addr.split("%")[0])
        except ValueError:
            continue
        if (
            ip.is_link_local
            or ip.is_unspecified
            or ip.is_multicast
            or ip.is_reserved
        ):
            raise SyncError("provider base_url resolves to a disallowed network address")
        if not allow_private and (ip.is_loopback or ip.is_private or ip.is_global is False):
            raise SyncError(
                "provider base_url resolves to a private/loopback address "
                "(set OSTIUM_ALLOW_PRIVATE_UPSTREAMS=1 to allow self-hosted upstreams)"
            )


def _safe_headers(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not isinstance(v, str):
            continue
        if any(c in k for c in ":\r\n ") or any(c in v for c in "\r\n"):
            continue
        if k.strip().lower() in ("host", "content-length", "transfer-encoding", "connection"):
            continue
        out[k.strip()] = v
    return out


def _model_info_to_dict(info: Any) -> dict[str, Any]:
    def get(name: str, default=None):
        if isinstance(info, dict):
            return info.get(name, default)
        return getattr(info, name, default)

    reported = get("reported_cost")
    return {
        "upstream_model_id": get("upstream_model_id"),
        "display_name": get("display_name"),
        "context_length": get("context_length"),
        "max_output_tokens": get("max_output_tokens"),
        "reported_cost": normalise_rates(reported) if reported is not None else None,
    }


def sync_provider_prices_via_http(
    store: Store,
    provider_id: int,
    force_overwrite_manual: bool = False,
    actor_staff_id: int | None = None,
) -> dict[str, Any]:
    try:
        provider, api_key = store.get_provider_with_secret(provider_id)
    except StoreError as exc:
        raise SyncError(f"store error: {exc.message}") from exc

    url = f"{provider['base_url'].rstrip('/')}/models"
    _validate_provider_url(url)
    timeout_s = max(min(provider["timeout_ms"], 60_000), 2_000) / 1000.0
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    headers.update(_safe_headers(provider.get("extra_headers")))

    try:
        resp = requests.get(url, headers=headers, timeout=timeout_s, allow_redirects=False)
    except requests.RequestException as exc:
        raise SyncError(f"HTTP transport error calling upstream /models: {exc}") from exc

    if not (200 <= resp.status_code < 300):
        raise SyncError(
            f"upstream {provider['slug']} returned HTTP {resp.status_code}"
        )
    try:
        payload = resp.json()
    except ValueError as exc:
        raise SyncError(
            f"upstream {provider['slug']} returned invalid JSON on /models: {exc}"
        ) from exc

    parsed = parse_upstream_models_payload(payload)
    upstream_models = [_model_info_to_dict(m) for m in parsed]
    try:
        return store.sync_provider_models_and_reprice(
            provider_id, upstream_models, force_overwrite_manual, actor_staff_id
        )
    except StoreError as exc:
        raise SyncError(f"store error: {exc.message}") from exc


def test_provider_connectivity(store: Store, provider_id: int) -> dict[str, Any]:
    """Calls `GET {base_url}/models`, records provider health, and returns a test report."""
    import time

    try:
        provider, api_key = store.get_provider_with_secret(provider_id)
    except StoreError as exc:
        raise SyncError(f"store error: {exc.message}") from exc
    url = f"{provider['base_url'].rstrip('/')}/models"
    timeout_s = max(min(provider["timeout_ms"], 25_000), 2_000) / 1000.0
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    headers.update(_safe_headers(provider.get("extra_headers")))
    t0 = time.monotonic()
    ok = False
    status: int | None = None
    message = ""
    model_ids: list[str] = []
    try:
        _validate_provider_url(url)
        resp = requests.get(url, headers=headers, timeout=timeout_s, allow_redirects=False)
        status = resp.status_code
        latency_ms = (time.monotonic() - t0) * 1000.0
        if 200 <= resp.status_code < 300:
            ok = True
            try:
                payload = resp.json()
                items = (
                    payload.get("data")
                    if isinstance(payload, dict) and isinstance(payload.get("data"), list)
                    else payload
                    if isinstance(payload, list)
                    else []
                )
                for item in items:
                    if isinstance(item, dict) and isinstance(item.get("id"), str):
                        model_ids.append(item["id"])
                message = (
                    f"Connected: {len(model_ids)} models available"
                    if model_ids
                    else f"Connected (HTTP {resp.status_code})"
                )
            except ValueError:
                message = f"Connected (HTTP {resp.status_code}), response was not valid JSON"
        else:
            message = f"Upstream returned HTTP {resp.status_code}"
    except (requests.RequestException, SyncError) as exc:
        latency_ms = (time.monotonic() - t0) * 1000.0
        message = f"Connection failed: {exc}"
    store.record_provider_health(provider_id, ok, status, round(latency_ms, 2), message)
    return {
        "ok": ok,
        "status": status,
        "latency_ms": round(latency_ms, 2),
        "message": message,
        "models": model_ids,
    }


def sync_all_enabled_providers(
    store: Store, actor_staff_id: int | None = None
) -> list[tuple[dict[str, Any] | None, str | None]]:
    """Syncs every enabled provider sequentially; returns `(report, error)` per provider so one
    unreachable upstream never blocks healthy ones (mirrors gateway `sync_all_enabled_providers`)."""
    results: list[tuple[dict[str, Any] | None, str | None]] = []
    try:
        providers = store.list_providers()
    except StoreError as exc:
        return [(None, f"store error: {exc.message}")]
    for p in providers:
        if not p["enabled"]:
            continue
        try:
            report = sync_provider_prices_via_http(
                store, p["id"], False, actor_staff_id
            )
            results.append((report, None))
        except SyncError as exc:
            results.append((None, str(exc)))
    return results
