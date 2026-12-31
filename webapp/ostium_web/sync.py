"""Upstream `/models` price fetch + auto-markup synchronization.

Mirrors `crates/gateway/src/sync.rs`: fetches `GET {base_url}/models` with the
decrypted provider key, parses pricing via `ostium_web.pricing` (RedPill,
OpenRouter, Relace modality arrays, pricing_per_million, LiteLLM), and calls
`Store.sync_provider_models_and_reprice` which preserves manual overrides.
"""

from __future__ import annotations

from typing import Any

import requests

from .pricing import parse_upstream_models_payload
from .store import Store, StoreError, normalise_rates


class SyncError(Exception):
    pass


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
    timeout_s = max(min(provider["timeout_ms"], 60_000), 2_000) / 1000.0
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if provider.get("extra_headers"):
        headers.update({str(k): str(v) for k, v in provider["extra_headers"].items()})

    try:
        resp = requests.get(url, headers=headers, timeout=timeout_s)
    except requests.RequestException as exc:
        raise SyncError(f"HTTP transport error calling upstream /models: {exc}") from exc

    if not (200 <= resp.status_code < 300):
        preview = resp.text[:240] if resp.text else ""
        raise SyncError(
            f"upstream {provider['slug']} returned HTTP {resp.status_code}: {preview}"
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
    if provider.get("extra_headers"):
        headers.update({str(k): str(v) for k, v in provider["extra_headers"].items()})
    t0 = time.monotonic()
    ok = False
    status: int | None = None
    message = ""
    model_ids: list[str] = []
    try:
        resp = requests.get(url, headers=headers, timeout=timeout_s)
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
    except requests.RequestException as exc:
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
