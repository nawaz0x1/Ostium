"""Crypto payment gateway integration (hosted NOWPayments + manual wallet flow).

Design goals:
- Integer nano-USD amounts stored on every invoice; crypto amounts/strings are display metadata only.
- Crediting only happens inside `Store.mark_crypto_invoice_paid`, which is idempotent via a unique
  ledger idempotency key (`crypto_invoice:<ref>`), so duplicate webhooks can never double-credit.
- NOWPayments hosted invoices: create via `POST {api_base_url}/invoice` with `x-api-key`; webhook
  authenticity verified with HMAC-SHA512 using the configured IPN secret.
- Manual provider: shows the admin-configured payout address, lets the user submit a transaction
  hash, and an admin confirms payment (mark paid) after verifying the chain.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from decimal import Decimal, InvalidOperation
from typing import Any

import requests

from .money import format_nano_usd
from .url_policy import validate_checkout_url, validate_http_url


class PaymentError(Exception):
    """User-facing crypto payment configuration/API error."""


def _validate_gateway_url(url: str) -> None:
    try:
        validate_checkout_url(url, "payment gateway URL")
    except ValueError as exc:
        raise PaymentError(str(exc)) from exc


def _new_invoice_ref() -> str:
    return "ost_" + os.urandom(10).hex()


def _canonical_json(payload: Any) -> list[str]:
    """Returns candidate canonical JSON strings used by NOWPayments IPN signature schemes."""
    obj = payload
    return [
        json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
        json.dumps(obj, sort_keys=True, ensure_ascii=False),
    ]


def create_crypto_invoice(
    store: Any,
    user_id: int,
    amount_nano: int,
    crypto_currency: str,
    fallback_public_base: str = "",
) -> dict[str, Any]:
    cfg = store.get_crypto_settings(include_secrets=True)
    if not cfg["enabled"]:
        raise PaymentError("crypto payments are currently disabled")
    if amount_nano < int(cfg["min_topup_nano"]) or amount_nano > int(cfg["max_topup_nano"]):
        raise PaymentError(
            "top-up amount is outside the allowed range ($"
            + format_nano_usd(int(cfg["min_topup_nano"]))
            + " – $"
            + format_nano_usd(int(cfg["max_topup_nano"]))
            + ")"
        )
    currency = str(crypto_currency or "").strip().upper()
    accepted = [
        c.strip().upper() for c in str(cfg["accepted_currencies"]).split(",") if c.strip()
    ]
    if currency not in accepted:
        raise PaymentError("unsupported crypto currency; accepted: " + ", ".join(accepted))
    provider = cfg["provider"]
    now = int(__import__("time").time())
    expires_at = now + int(cfg["invoice_ttl_min"]) * 60
    ref = _new_invoice_ref()
    public_base = (cfg.get("public_base_url") or fallback_public_base or "").strip().rstrip("/")

    if provider == "manual":
        address = str(cfg.get("payout_address") or "").strip()
        if not address:
            raise PaymentError("manual crypto payouts are not configured (payout address missing)")
        return store.create_crypto_invoice(
            user_id=user_id,
            invoice_ref=ref,
            amount_nano=amount_nano,
            crypto_currency=currency,
            provider="manual",
            payment_address=address,
            expires_at=expires_at,
            metadata={"network": currency, "instructions": "Send the exact USD-equivalent crypto amount, then submit your transaction hash."},
        )

    if provider == "nowpayments":
        api_key = str(cfg.get("api_key") or "").strip()
        if not api_key:
            raise PaymentError("NOWPayments API key is not configured")
        base = str(cfg.get("api_base_url") or "https://api.nowpayments.io/v1").strip().rstrip("/")
        url = f"{base}/invoice"
        _validate_gateway_url(url)
        headers = {"x-api-key": api_key, "Content-Type": "application/json", "Accept": "application/json"}
        body: dict[str, Any] = {
            "price_amount": format_nano_usd(amount_nano),
            "price_currency": "usd",
            "pay_currency": currency.lower(),
            "order_id": ref,
            "order_description": "Ostium API credits",
        }
        if public_base:
            body["ipn_callback_url"] = f"{public_base}/webhooks/crypto/nowpayments"
            body["success_url"] = f"{public_base}/billing?invoice={ref}"
            body["cancel_url"] = f"{public_base}/billing?invoice={ref}"
        try:
            resp = requests.post(url, headers=headers, json=body, timeout=20, allow_redirects=False)
        except requests.RequestException as exc:
            raise PaymentError(f"crypto gateway request failed: {exc}") from exc
        if not (200 <= resp.status_code < 300):
            raise PaymentError(f"crypto gateway returned HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise PaymentError("crypto gateway returned invalid JSON") from exc
        provider_id = data.get("id") or data.get("payment_id")
        invoice_url = data.get("invoice_url") or data.get("payment_url")
        try:
            invoice_url = validate_checkout_url(invoice_url, "checkout_url")
        except ValueError as exc:
            raise PaymentError(f"crypto gateway returned an unsafe checkout URL: {exc}") from exc
        pay_address = data.get("pay_address") or data.get("pay_addresses")
        if isinstance(pay_address, list):
            pay_address = pay_address[0].get("address") if pay_address and isinstance(pay_address[0], dict) else None
        if not provider_id or not invoice_url:
            raise PaymentError("crypto gateway response missing invoice id/url")
        payment_address = str(pay_address) if pay_address else None
        return store.create_crypto_invoice(
            user_id=user_id,
            invoice_ref=ref,
            amount_nano=amount_nano,
            crypto_currency=currency,
            provider="nowpayments",
            provider_invoice_id=str(provider_id),
            payment_address=payment_address,
            checkout_url=str(invoice_url),
            expires_at=expires_at,
            metadata={"price_amount_usd": format_nano_usd(amount_nano)},
        )

    raise PaymentError(f"unsupported crypto provider '{provider}'")


def _verify_nowpayments_signature(secret: str, raw_body: bytes, signature: str) -> bool:
    if not secret or not signature:
        return False
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    signature = signature.strip()
    for candidate in _canonical_json(payload):
        digest = hmac.new(secret.encode("utf-8"), candidate.encode("utf-8"), hashlib.sha512).hexdigest()
        if hmac.compare_digest(digest, signature):
            return True
        digest_upper = digest.upper()
        if hmac.compare_digest(digest_upper, signature.upper()):
            return True
    return False


def _decimal_amount(value: Any, label: str) -> Decimal:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise PaymentError(f"invalid {label} in webhook payload") from exc
    if not d.is_finite() or d < 0:
        raise PaymentError(f"invalid {label} in webhook payload")
    return d


def _validate_nowpayments_amount(invoice: dict[str, Any], data: dict[str, Any]) -> None:
    """Rejects underpaid, wrong-currency, or unverifiable NOWPayments settlement webhooks."""
    expected_nano = int(invoice["amount_nano"])
    expected_usd = Decimal(expected_nano) / Decimal(1_000_000_000)
    price_amount = data.get("price_amount")
    price_currency = data.get("price_currency")
    if price_amount is not None:
        paid_usd = _decimal_amount(price_amount, "price_amount")
        if price_currency is not None and str(price_currency).strip().lower() != "usd":
            raise PaymentError("webhook price_currency does not match USD invoice")
        if paid_usd < expected_usd:
            raise PaymentError("webhook price_amount is less than invoice amount")
        return
    pay_amount_raw = data.get("pay_amount")
    actually_paid_raw = data.get("actually_paid")
    if pay_amount_raw is None or actually_paid_raw is None:
        raise PaymentError("webhook missing verifiable payment amounts")
    pay_currency = data.get("pay_currency")
    if pay_currency is not None and str(pay_currency).strip().upper() != str(invoice.get("crypto_currency", "")).strip().upper():
        raise PaymentError("webhook pay_currency does not match invoice")
    expected_crypto = _decimal_amount(pay_amount_raw, "pay_amount")
    paid_crypto = _decimal_amount(actually_paid_raw, "actually_paid")
    # Allow at most a 1% rounding/fee tolerance on crypto-denominated settlement.
    if paid_crypto < expected_crypto * Decimal("0.99"):
        raise PaymentError("actually_paid is less than the invoice pay_amount")


def handle_nowpayments_webhook(
    store: Any, raw_body: bytes, signature: str, event_header: str | None = None
) -> dict[str, Any]:
    cfg = store.get_crypto_settings(include_secrets=True)
    secret = str(cfg.get("webhook_secret") or "").strip()
    if not _verify_nowpayments_signature(secret, raw_body, signature):
        raise PaymentError("invalid webhook signature")
    try:
        data = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PaymentError("invalid webhook JSON") from exc
    if not isinstance(data, dict):
        raise PaymentError("invalid webhook payload")
    ref = str(data.get("order_id") or data.get("invoice_ref") or "").strip()
    status_raw = str(data.get("payment_status") or "").strip().lower()
    payment_id = data.get("payment_id")
    if payment_id is None:
        payment_id = data.get("id")
    tx_hash = data.get("payin_hash") or data.get("outcome_hash") or data.get("tx_hash")
    confirmations_raw = data.get("confirmations")
    try:
        confirmations = int(confirmations_raw) if confirmations_raw is not None else None
    except (TypeError, ValueError):
        confirmations = None
    amount_crypto = data.get("actually_paid") or data.get("pay_amount")
    store.record_crypto_webhook_event(
        "nowpayments",
        str(event_header or data.get("payment_id") or data.get("id") or ""),
        ref or None,
        raw_body.decode("utf-8", errors="replace")[:4000],
    )
    if not ref:
        raise PaymentError("webhook payload missing order_id")
    invoice = store.get_crypto_invoice_by_ref(ref)
    if invoice is None:
        raise PaymentError("invoice not found")
    if invoice.get("provider") != "nowpayments":
        raise PaymentError("invoice provider mismatch")
    stored_invoice_id = invoice.get("provider_invoice_id")
    webhook_invoice_id = data.get("invoice_id")
    if stored_invoice_id and webhook_invoice_id is not None and str(stored_invoice_id) != str(webhook_invoice_id):
        raise PaymentError("webhook invoice_id does not match invoice")
    if status_raw == "finished":
        _validate_nowpayments_amount(invoice, data)
        if confirmations is not None and confirmations < 1:
            raise PaymentError("payment has insufficient confirmations")
        inv = store.mark_crypto_invoice_paid(
            ref,
            provider_payment_id=str(payment_id) if payment_id is not None else None,
            tx_hash=str(tx_hash) if tx_hash else None,
            amount_crypto=str(amount_crypto) if amount_crypto is not None else None,
            confirmations=confirmations,
        )
        return {"ok": True, "status": inv["status"], "invoice_ref": inv["invoice_ref"]}
    if status_raw == "confirming":
        try:
            inv = store.set_crypto_invoice_status(ref, "confirming")
        except Exception:
            inv = {"invoice_ref": ref, "status": "confirming"}
        return {"ok": True, "status": inv["status"], "invoice_ref": ref}
    if status_raw in ("failed", "refunded"):
        try:
            inv = store.set_crypto_invoice_status(ref, "failed")
            return {"ok": True, "status": inv["status"], "invoice_ref": ref}
        except Exception:
            return {"ok": True, "status": "failed", "invoice_ref": ref}
    if status_raw == "expired":
        try:
            inv = store.set_crypto_invoice_status(ref, "expired")
            return {"ok": True, "status": inv["status"], "invoice_ref": ref}
        except Exception:
            return {"ok": True, "status": "expired", "invoice_ref": ref}
    return {"ok": True, "status": "pending", "invoice_ref": ref}
