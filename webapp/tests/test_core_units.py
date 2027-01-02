"""Unit tests for pure Python domain modules (crypto, money, pricing).

Run with:
    PYTHONPATH=/tmp/opencode/pydeps python3 -m unittest discover -s webapp/tests -v
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import sys
import unittest
from pathlib import Path

# Allow running from the repository root without extra PYTHONPATH entries.
_WEBAPP_DIR = str(Path(__file__).resolve().parents[1])
if _WEBAPP_DIR not in sys.path:
    sys.path.insert(0, _WEBAPP_DIR)

from ostium_web.crypto import (  # noqa: E402
    CryptoError,
    EncryptionKey,
    generate_api_key,
    generate_random_token,
    generate_request_id,
    hash_password,
    mask_secret,
    sha256_hex,
    verify_password,
)
from ostium_web.money import (  # noqa: E402
    MoneyError,
    format_bps_as_percent,
    format_nano_usd,
    format_rate_per_million,
    format_rate_per_token,
    parse_percent_to_bps,
    parse_price_per_million,
    parse_rate_per_token,
    parse_usd_to_nano,
)
from ostium_web.pricing import (  # noqa: E402
    AutoMarkupDecision,
    AutoMarkupKind,
    AutoMarkupPolicy,
    AutoPriceBasis,
    TargetCostInput,
    TokenRates,
    UpstreamModelInfo,
    apply_hybrid_markup_bucket,
    apply_markup_bps,
    apply_markup_policy_to_rates,
    compute_auto_markup_rates,
    extract_upstream_model_rates,
    parse_upstream_models_payload,
)


class CryptoTest(unittest.TestCase):
    def test_sha256_matches_hashlib(self) -> None:
        self.assertEqual(sha256_hex("hello"), hashlib.sha256(b"hello").hexdigest())

    def test_key_derivation_modes(self) -> None:
        # 64-char hex key is decoded directly, not SHA-256 derived.
        hex_key = "a" * 64
        raw_key = bytes.fromhex(hex_key)
        key_a = EncryptionKey.from_secret_str(hex_key)
        key_b = EncryptionKey.from_bytes(raw_key)
        self.assertEqual(key_a.encrypt("payload")[1:13].__len__(), 12)
        self.assertEqual(key_a.decrypt(key_b.encrypt("payload")), "payload")

        # 32-byte base64 key is decoded directly.
        b64_key = base64.b64encode(bytes(range(32))).decode()
        key_c = EncryptionKey.from_secret_str(b64_key)
        key_d = EncryptionKey.from_bytes(bytes(range(32)))
        self.assertEqual(key_c.decrypt(key_d.encrypt("payload")), "payload")

        # Arbitrary string is SHA-256 derived with domain prefix.
        expected = hashlib.sha256(b"ostium-enc-key-v1:" + b"raw-secret").digest()
        key_e = EncryptionKey.from_secret_str("raw-secret")
        key_f = EncryptionKey.from_bytes(expected)
        self.assertEqual(key_e.decrypt(key_f.encrypt("payload")), "payload")

        with self.assertRaises(CryptoError):
            EncryptionKey.from_secret_str("  ")

    def test_key_from_env_or_dev_default(self) -> None:
        old = os.environ.pop("OSTIUM_ENCRYPTION_KEY", None)
        old_dev = os.environ.pop("OSTIUM_ALLOW_INSECURE_DEV_KEY", None)
        try:
            # Fail closed when the master key is missing in production mode.
            with self.assertRaises(CryptoError):
                EncryptionKey.from_env_or_dev_default()

            # Explicit dev opt-in permits the legacy fallback for local development.
            os.environ["OSTIUM_ALLOW_INSECURE_DEV_KEY"] = "1"
            key_default = EncryptionKey.from_env_or_dev_default()
            expected = EncryptionKey.from_secret_str("ostium-dev-insecure-default-key-change-me")
            blob = expected.encrypt("hello")
            self.assertEqual(key_default.decrypt(blob), "hello")
            os.environ.pop("OSTIUM_ALLOW_INSECURE_DEV_KEY", None)

            os.environ["OSTIUM_ENCRYPTION_KEY"] = "custom-secret"
            key_custom = EncryptionKey.from_env_or_dev_default()
            expected_custom = EncryptionKey.from_secret_str("custom-secret")
            self.assertEqual(key_custom.decrypt(expected_custom.encrypt("hi")), "hi")
        finally:
            if old is None:
                os.environ.pop("OSTIUM_ENCRYPTION_KEY", None)
            else:
                os.environ["OSTIUM_ENCRYPTION_KEY"] = old
            if old_dev is None:
                os.environ.pop("OSTIUM_ALLOW_INSECURE_DEV_KEY", None)
            else:
                os.environ["OSTIUM_ALLOW_INSECURE_DEV_KEY"] = old_dev

    def test_aes_gcm_roundtrip_and_wrong_key_rejection(self) -> None:
        key1 = EncryptionKey.from_secret_str("secret-master-key-1")
        key2 = EncryptionKey.from_secret_str("secret-master-key-2")
        ct = key1.encrypt("sk-upstream-relace-secret")
        self.assertNotEqual(ct, b"sk-upstream-relace-secret")
        self.assertEqual(ct[0], 0x01)
        self.assertEqual(len(ct), 1 + 12 + len(b"sk-upstream-relace-secret") + 16)
        self.assertEqual(key1.decrypt(ct), "sk-upstream-relace-secret")
        with self.assertRaises(CryptoError):
            key2.decrypt(ct)

        # Tampering / truncation / bad version all fail cleanly.
        tampered = bytearray(ct)
        tampered[-1] ^= 0x01
        with self.assertRaises(CryptoError):
            key1.decrypt(bytes(tampered))
        with self.assertRaises(CryptoError):
            key1.decrypt(ct[: 1 + 12 + 15])
        with self.assertRaises(CryptoError):
            key1.decrypt(b"\x02" + ct[1:])
        with self.assertRaises(CryptoError):
            key1.decrypt(b"")

        # Fresh nonce for each encryption.
        self.assertNotEqual(key1.encrypt("same"), key1.encrypt("same"))

    def test_argon2_password_roundtrip_and_format(self) -> None:
        password = "correct-horse-battery-staple"
        pw_hash = hash_password(password)
        self.assertTrue(pw_hash.startswith("$argon2id$v=19$m=19456,t=2,p=1$"))
        self.assertEqual(pw_hash.split("$")[3], "m=19456,t=2,p=1")
        self.assertTrue(verify_password(password, pw_hash))
        self.assertFalse(verify_password("wrong-password", pw_hash))
        self.assertTrue(verify_password("", hash_password("")))

        # Malformed hashes return False rather than raising.
        for bad in ("", "not-a-hash", "$argon2id$v=19$m=1,t=1,p=1$!!!", pw_hash[:-4]):
            self.assertFalse(verify_password(password, bad))

        # Different salts produce distinct hashes.
        self.assertNotEqual(hash_password(password), hash_password(password))

    def test_generate_api_key_format(self) -> None:
        full, prefix, key_hash = generate_api_key()
        self.assertRegex(full, r"^sk-ost-[0-9a-f]{48}$")
        self.assertRegex(prefix, r"^sk-ost-[0-9a-f]{6}$")
        self.assertEqual(len(prefix), 13)
        self.assertTrue(full.startswith(prefix))
        self.assertEqual(key_hash, sha256_hex(full))
        self.assertEqual(len(key_hash), 64)

    def test_generate_random_token_and_request_id(self) -> None:
        raw, token_hash = generate_random_token()
        self.assertRegex(raw, r"^[0-9a-f]{64}$")
        self.assertEqual(token_hash, sha256_hex(raw))

        req_id = generate_request_id()
        self.assertRegex(req_id, r"^req_[0-9a-f]{24}$")

    def test_mask_secret(self) -> None:
        self.assertEqual(mask_secret("sk-abcdef1234567890"), "sk-a••••7890")
        self.assertEqual(mask_secret("12345678"), "••••••••")
        self.assertEqual(mask_secret(""), "••••••••")
        self.assertEqual(mask_secret("123456789"), "1234••••6789")


class MoneyTest(unittest.TestCase):
    def test_parses_usd_amounts_exactly(self) -> None:
        self.assertEqual(parse_usd_to_nano("1"), 1_000_000_000)
        self.assertEqual(parse_usd_to_nano("$12.50"), 12_500_000_000)
        self.assertEqual(parse_usd_to_nano("0.000000001"), 1)
        self.assertEqual(parse_usd_to_nano("-3.5"), -3_500_000_000)
        self.assertEqual(parse_usd_to_nano(" 1_000.25 "), 1_000_250_000_000)
        self.assertEqual(parse_usd_to_nano(".5"), 500_000_000)
        self.assertEqual(parse_usd_to_nano("+2"), 2_000_000_000)
        self.assertEqual(parse_usd_to_nano("$$1.5"), 1_500_000_000)
        self.assertEqual(parse_usd_to_nano("0."), 0)
        self.assertEqual(parse_usd_to_nano("-0"), 0)

    def test_rejects_bad_amounts(self) -> None:
        for bad in ("", "abc", "1.2.3", "0.0000000001", "1e3", ".", "+", "-", "1 2"):
            with self.assertRaises(MoneyError, msg=bad):
                parse_usd_to_nano(bad)
        # Out of i64 range ($9,223,372,036.854775807 max).
        self.assertEqual(parse_usd_to_nano("9223372036.854775807"), (1 << 63) - 1)
        with self.assertRaises(MoneyError):
            parse_usd_to_nano("9223372036.854775808")
        with self.assertRaises(MoneyError):
            parse_usd_to_nano("-9223372036.854775809")
        with self.assertRaises(MoneyError):
            parse_usd_to_nano("9999999999999999999999")

    def test_parses_per_token_rates_including_sub_nano_and_scientific(self) -> None:
        self.assertEqual(parse_rate_per_token("0.00000014"), 140)
        self.assertEqual(parse_rate_per_token("0.000000002"), 2)
        self.assertEqual(parse_rate_per_token("0.0000001455"), 146)
        self.assertEqual(parse_rate_per_token("1.4e-7"), 140)
        self.assertEqual(parse_rate_per_token("2E-9"), 2)
        self.assertEqual(parse_rate_per_token("0"), 0)
        self.assertEqual(parse_rate_per_token("$0.00000014"), 140)
        self.assertEqual(parse_rate_per_token("0.000_000_14"), 140)
        self.assertEqual(parse_rate_per_token("14e-8"), 140)
        self.assertEqual(parse_rate_per_token("1.45e-7"), 145)
        self.assertEqual(parse_rate_per_token("0.0000000005"), 1)
        self.assertEqual(parse_rate_per_token("0.0000000004"), 0)
        for bad in ("-0.000001", "", "abc", "1e", "1e-", "1e 2", ".", "1.2.3"):
            with self.assertRaises(MoneyError, msg=bad):
                parse_rate_per_token(bad)

    def test_formats_redpill_rates(self) -> None:
        self.assertEqual(format_rate_per_token(140), "0.00000014")
        self.assertEqual(format_rate_per_token(2), "0.000000002")
        self.assertEqual(format_rate_per_token(7500), "0.0000075")
        self.assertEqual(format_rate_per_token(0), "0")
        self.assertEqual(format_rate_per_token(-500_000_000), "-0.5")
        self.assertEqual(format_rate_per_million(140), "0.14")
        self.assertEqual(format_rate_per_million(2), "0.002")
        self.assertEqual(format_rate_per_million(7500), "7.5")
        self.assertEqual(format_rate_per_million(100), "0.1")
        self.assertEqual(format_rate_per_million(2000), "2")
        self.assertEqual(format_rate_per_million(0), "0")
        self.assertEqual(format_nano_usd(140), "0.00000014")
        self.assertEqual(format_nano_usd(140_000_000_000), "140")
        self.assertEqual(format_nano_usd(14_000), "0.000014")
        self.assertEqual(format_nano_usd(-500_000_000), "-0.5")

    def test_converts_price_per_million_to_nano_per_token(self) -> None:
        self.assertEqual(parse_price_per_million("0.14"), 140)
        self.assertEqual(parse_price_per_million("0.002"), 2)
        self.assertEqual(parse_price_per_million("7.5"), 7500)
        self.assertEqual(parse_price_per_million("2"), 2000)
        self.assertEqual(parse_price_per_million("0"), 0)
        self.assertEqual(parse_price_per_million("0.0005"), 1)
        self.assertEqual(parse_price_per_million("$0.14"), 140)
        with self.assertRaises(MoneyError):
            parse_price_per_million("-1")

    def test_parses_and_formats_markup_bps(self) -> None:
        self.assertEqual(parse_percent_to_bps("20"), 2000)
        self.assertEqual(parse_percent_to_bps("20%"), 2000)
        self.assertEqual(parse_percent_to_bps("12.5%"), 1250)
        self.assertEqual(parse_percent_to_bps("0.25"), 25)
        self.assertEqual(parse_percent_to_bps("0"), 0)
        self.assertEqual(parse_percent_to_bps(" 50 %% "), 5000)
        self.assertEqual(parse_percent_to_bps("1000000"), 100_000_000)
        for bad in ("-5", "1.234", "", "%", ".", "abc"):
            with self.assertRaises(MoneyError, msg=bad):
                parse_percent_to_bps(bad)
        with self.assertRaises(MoneyError):
            parse_percent_to_bps("1000000.01")
        self.assertEqual(format_bps_as_percent(2000), "20")
        self.assertEqual(format_bps_as_percent(1250), "12.5")
        self.assertEqual(format_bps_as_percent(25), "0.25")
        self.assertEqual(format_bps_as_percent(0), "0")
        self.assertEqual(format_bps_as_percent(-1250), "-12.5")


class PricingTest(unittest.TestCase):
    def test_token_rates_helpers(self) -> None:
        self.assertTrue(TokenRates.ZERO.is_zero())
        self.assertFalse(TokenRates(input_nano=1).is_zero())
        rates = TokenRates(100, 400, 10, 0)
        self.assertEqual(rates.to_dict(), {
            "input_nano": 100,
            "output_nano": 400,
            "cached_input_nano": 10,
            "cache_write_nano": 0,
        })
        self.assertEqual(TokenRates.from_dict(rates.to_dict()), rates)
        self.assertEqual(TokenRates.from_dict({}), TokenRates.ZERO)
        self.assertTrue(TokenRates(99, 400, 10, 0).has_negative_margin_against(rates))
        self.assertFalse(TokenRates(100, 400, 10, 0).has_negative_margin_against(rates))
        self.assertFalse(TokenRates(101, 401, 11, 1).has_negative_margin_against(rates))

    def test_auto_price_basis(self) -> None:
        self.assertEqual(AutoPriceBasis.parse("max"), AutoPriceBasis.MAX)
        self.assertEqual(AutoPriceBasis.parse(" weighted "), AutoPriceBasis.WEIGHTED)
        self.assertIsNone(AutoPriceBasis.parse("average"))
        self.assertEqual(AutoPriceBasis.MAX.as_str(), "max")
        self.assertEqual(AutoPriceBasis.WEIGHTED.as_str(), "weighted")
        self.assertEqual(AutoPriceBasis.MAX, "max")

    def test_markup_bps_and_hybrid_policy(self) -> None:
        # Rust test vectors.
        self.assertEqual(apply_markup_bps(140, 2000), 168)
        self.assertEqual(apply_markup_bps(1000, 2550), 1255)
        self.assertEqual(apply_markup_bps(0, 5000), 0)
        self.assertEqual(apply_markup_bps(-10, 5000), 0)
        with self.assertRaises(ValueError):
            apply_markup_bps(100, -1)

        self.assertEqual(apply_hybrid_markup_bucket(140, 5000, 50), 260)
        self.assertEqual(apply_hybrid_markup_bucket(0, 5000, 50), 50)
        with self.assertRaises(ValueError):
            apply_hybrid_markup_bucket(100, 5000, -1)

        policy = AutoMarkupPolicy(
            markup_bps=5000,
            fixed_nano=TokenRates(50, 200, 5, 0),
        )
        result = apply_markup_policy_to_rates(TokenRates(140, 500, 20, 0), policy)
        self.assertEqual(result, TokenRates(260, 950, 35, 0))
        with self.assertRaises(ValueError):
            AutoMarkupPolicy(markup_bps=-1).validate()
        with self.assertRaises(ValueError):
            AutoMarkupPolicy(fixed_nano=TokenRates(0, -1, 0, 0)).validate()

    def test_compute_auto_markup_matches_rust_vectors(self) -> None:
        targets = [
            TargetCostInput(
                weight=75,
                cost=TokenRates(
                    input_nano=100,
                    output_nano=400,
                    cached_input_nano=10,
                    cache_write_nano=0,
                ),
            ),
            TargetCostInput(
                weight=25,
                cost=TokenRates(
                    input_nano=140,
                    output_nano=500,
                    cached_input_nano=20,
                    cache_write_nano=0,
                ),
            ),
        ]
        pct20 = AutoMarkupPolicy.pct_only(2000)
        expected_max = TokenRates(168, 600, 24, 0)
        decision = compute_auto_markup_rates(targets, AutoPriceBasis.MAX, pct20, None, False)
        self.assertEqual(decision.kind, AutoMarkupKind.UPDATED)
        self.assertTrue(decision.is_updated)
        self.assertEqual(decision.rates, expected_max)
        self.assertEqual(decision, AutoMarkupDecision.updated(expected_max))

        unchanged = compute_auto_markup_rates(
            targets, AutoPriceBasis.MAX, pct20, expected_max, False
        )
        self.assertEqual(unchanged.kind, AutoMarkupKind.UNCHANGED)
        self.assertEqual(unchanged.rates, expected_max)

        hybrid = AutoMarkupPolicy(
            markup_bps=5000,
            fixed_nano=TokenRates(50, 200, 5, 0),
        )
        hybrid_decision = compute_auto_markup_rates(
            targets, AutoPriceBasis.MAX, hybrid, None, False
        )
        self.assertEqual(
            hybrid_decision,
            AutoMarkupDecision.updated(TokenRates(260, 950, 35, 0)),
        )

        weighted = compute_auto_markup_rates(
            targets, AutoPriceBasis.WEIGHTED, pct20, None, False
        )
        self.assertEqual(weighted.kind, AutoMarkupKind.UPDATED)
        # input: (100*75 + 140*25)/100 = 110 -> *1.2 = 132
        # output: (400*75 + 500*25)/100 = 425 -> *1.2 = 510
        # cached: (10*75 + 20*25)/100 = 12.5 -> rounded half-up 13 -> *1.2 = 15.6 -> 16
        self.assertEqual(weighted.rates, TokenRates(132, 510, 16, 0))

    def test_compute_auto_markup_guards(self) -> None:
        policy = AutoMarkupPolicy(
            markup_bps=5000,
            fixed_nano=TokenRates(50, 200, 5, 0),
        )
        no_targets = [
            TargetCostInput(weight=0, cost=TokenRates(100, 400, 10, 0)),
        ]
        suppressed = compute_auto_markup_rates(
            no_targets, AutoPriceBasis.MAX, policy, None, False
        )
        self.assertEqual(suppressed.kind, AutoMarkupKind.SKIPPED_NO_TARGETS)
        self.assertTrue(suppressed.is_skipped)
        self.assertIsNone(suppressed.rates)

        zero_targets = [TargetCostInput(weight=100, cost=TokenRates.ZERO)]
        existing = TokenRates(168, 600, 24, 0)
        missing = compute_auto_markup_rates(
            zero_targets, AutoPriceBasis.MAX, policy, existing, False
        )
        self.assertEqual(missing.kind, AutoMarkupKind.SKIPPED_MISSING_UPSTREAM_COST)
        self.assertEqual(
            missing, AutoMarkupDecision.skipped_missing_upstream_cost()
        )

        # allow_zero_free permits pricing free models with fixed add-ons applied.
        allowed = compute_auto_markup_rates(
            zero_targets, AutoPriceBasis.MAX, policy, existing, True
        )
        self.assertEqual(allowed.kind, AutoMarkupKind.UPDATED)
        self.assertEqual(allowed.rates, TokenRates(50, 200, 5, 0))

        # Negative costs are clamped to zero like Rust `.max(0)`.
        negative = [TargetCostInput(weight=10, cost=TokenRates(-5, -6, -7, -8))]
        zero_guard = compute_auto_markup_rates(
            negative, AutoPriceBasis.MAX, policy, existing, False
        )
        self.assertEqual(zero_guard.kind, AutoMarkupKind.SKIPPED_MISSING_UPSTREAM_COST)

    def test_parses_upstream_models_pricing_variants(self) -> None:
        payload = {
            "object": "list",
            "data": [
                {
                    "id": "deepseek-v4.1-flash",
                    "name": "DeepSeek V4.1 Flash",
                    "context_length": 1048576,
                    "max_output_length": 65536,
                    "pricing": {
                        "prompt": "0.0000001",
                        "completion": "0.0000004",
                        "input_cache_read": "0.000000002",
                        "input_cache_write": "0.000000125",
                    },
                },
                {
                    "id": "litellm/claude-sonnet",
                    "input_cost_per_token": 0.000003,
                    "output_cost_per_token": 0.000015,
                    "cache_read_input_token_cost": 0.0000003,
                    "cache_creation_input_token_cost": 0.00000375,
                },
                {"id": "unpriced-model"},
            ],
        }
        parsed = parse_upstream_models_payload(payload)
        self.assertEqual(len(parsed), 3)
        self.assertIsInstance(parsed[0], UpstreamModelInfo)
        self.assertEqual(parsed[0].upstream_model_id, "deepseek-v4.1-flash")
        self.assertEqual(parsed[0].display_name, "DeepSeek V4.1 Flash")
        self.assertEqual(parsed[0].context_length, 1048576)
        self.assertEqual(parsed[0].max_output_tokens, 65536)
        self.assertEqual(
            parsed[0].reported_cost,
            TokenRates(input_nano=100, output_nano=400, cached_input_nano=2, cache_write_nano=125),
        )
        self.assertEqual(
            parsed[1].reported_cost,
            TokenRates(
                input_nano=3000,
                output_nano=15000,
                cached_input_nano=300,
                cache_write_nano=3750,
            ),
        )
        self.assertIsNone(parsed[2].reported_cost)

    def test_parses_relace_modality_pricing_and_context_length(self) -> None:
        payload = {
            "object": "list",
            "data": [
                {
                    "id": "deepseek-ai/DeepSeek-V4.1-Flash-1214",
                    "name": "DeepSeek: DeepSeek V4.1 Flash 1214",
                    "input_modalities": [
                        {
                            "type": "text",
                            "supported_inputs": {
                                "max_context_length": {"value": 1048576, "unit": "token"}
                            },
                            "pricing": [
                                {
                                    "type": "prompt",
                                    "unit": "token",
                                    "cost_usd": "0.0000001",
                                },
                                {
                                    "type": "cached_prompt",
                                    "unit": "token",
                                    "cost_usd": "0.000000002",
                                },
                            ],
                        },
                        {"type": "image"},
                    ],
                    "output_modalities": [
                        {
                            "type": "text",
                            "max_length": {"value": 1048576, "unit": "token"},
                            "pricing": [
                                {
                                    "type": "completion",
                                    "unit": "token",
                                    "cost_usd": "0.0000004",
                                }
                            ],
                        }
                    ],
                }
            ],
        }
        parsed = parse_upstream_models_payload(payload)
        self.assertEqual(len(parsed), 1)
        m = parsed[0]
        self.assertEqual(m.upstream_model_id, "deepseek-ai/DeepSeek-V4.1-Flash-1214")
        self.assertEqual(m.display_name, "DeepSeek: DeepSeek V4.1 Flash 1214")
        self.assertEqual(m.context_length, 1_048_576)
        self.assertEqual(m.max_output_tokens, 1_048_576)
        self.assertEqual(
            m.reported_cost,
            TokenRates(input_nano=100, output_nano=400, cached_input_nano=2, cache_write_nano=0),
        )

    def test_extract_upstream_model_rates_variants(self) -> None:
        # Pricing per million.
        rates = extract_upstream_model_rates(
            {
                "id": "m",
                "pricing_per_million": {
                    "input": "0.14",
                    "output": "0.28",
                    "cached_input": "0.014",
                    "cache_write": "0.07",
                },
            }
        )
        self.assertEqual(rates, TokenRates(140, 280, 14, 70))

        # Modality pricing with per-million unit and max across modalities.
        rates = extract_upstream_model_rates(
            {
                "input_modalities": [
                    {
                        "pricing": [
                            {"type": "prompt", "unit": "token", "cost_usd": "0.0000001"},
                            {"type": "input_cache_read", "cost_usd": "0.000000002"},
                            {"type": "prompt", "unit": "per_1m", "cost_usd": "0.2"},
                        ]
                    }
                ],
                "output_modalities": [
                    {"pricing": [{"type": "output", "unit": "usd_per_1m", "cost_usd": "0.4"}]}
                ],
            }
        )
        self.assertEqual(rates, TokenRates(200, 400, 2, 0))

        # Numeric pricing values and first non-null/parseable fallback.
        rates = extract_upstream_model_rates(
            {"pricing": {"prompt": "bad", "input": 0.00000014, "completion": 0.0000004}}
        )
        self.assertEqual(rates, TokenRates(140, 400, 0, 0))

        # A payload with only cached pricing yields None (requires input or output).
        self.assertIsNone(
            extract_upstream_model_rates(
                {"pricing": {"input_cache_read": "0.000000002"}}
            )
        )
        self.assertIsNone(extract_upstream_model_rates({"id": "no-price"}))
        self.assertIsNone(extract_upstream_model_rates("not-an-object"))

    def test_parse_models_payload_list_and_metadata_fallbacks(self) -> None:
        payload = [
            {
                "id": "  model-a  ",
                "display_name": "  Model A  ",
                "max_input_tokens": 8192,
                "max_completion_tokens": 2048,
            },
            {
                "id": "model-b",
                "context_length": 0,
                "max_output_length": -1,
                "top_provider": {"max_completion_tokens": 4096},
            },
            {"id": "   "},
            {"name": "no-id"},
            "not-an-object",
        ]
        parsed = parse_upstream_models_payload(payload)
        self.assertEqual([m.upstream_model_id for m in parsed], ["model-a", "model-b"])
        self.assertEqual(parsed[0].display_name, "Model A")
        self.assertEqual(parsed[0].context_length, 8192)
        self.assertEqual(parsed[0].max_output_tokens, 2048)
        # Invalid context_length (0) does not fall back to max_input_tokens; modality fallback.
        self.assertIsNone(parsed[1].context_length)
        # max_output_length exists but is non-positive -> no fallback to top_provider.
        self.assertIsNone(parsed[1].max_output_tokens)
        self.assertEqual(parse_upstream_models_payload({"data": "nope"}), [])
        self.assertEqual(parse_upstream_models_payload(None), [])


if __name__ == "__main__":
    unittest.main()
