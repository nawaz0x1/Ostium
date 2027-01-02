"""Cryptography helpers compatible with ``crates/store/src/crypto.rs``.

- AES-256-GCM provider key encryption: ``[0x01][12-byte nonce][ciphertext+tag]``
- Argon2id password hashing in PHC string format
- ``sk-ost-`` API key, token, and request-id generation
- SHA-256 hex hashing and secret masking

Compatibility note: Python outputs must be byte-verifiable by Rust (`crates/store/src/crypto.rs`) and vice versa — see `webapp/tests/test_core_units.py` and the manual cross-compat check in `docs/WEBAPP_TRANSITION.md`. Do not change salt/nonce/blob formats without updating both implementations and tests.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re

from argon2 import PasswordHasher, Type
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

CIPHERTEXT_VERSION_V1 = 0x01
NONCE_LEN = 12
TAG_LEN = 16
DEV_DEFAULT_KEY = "ostium-dev-insecure-default-key-change-me"

_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class CryptoError(ValueError):
    """Raised on invalid key configuration, encryption/decryption, or hashing errors."""


# Rust Argon2::default(): Argon2id, v=0x13, m=19456 KiB, t=2, p=1, 32-byte hash, 16-byte salt.
_PASSWORD_HASHER = PasswordHasher(
    time_cost=2,
    memory_cost=19456,
    parallelism=1,
    hash_len=32,
    salt_len=16,
    type=Type.ID,
)


class EncryptionKey:
    """32-byte master key (``OSTIUM_ENCRYPTION_KEY``) for AES-256-GCM at-rest encryption."""

    __slots__ = ("_key",)

    def __init__(self, key: bytes) -> None:
        if not isinstance(key, (bytes, bytearray)) or len(key) != 32:
            raise CryptoError("invalid encryption key configuration: key must be 32 bytes")
        self._key = bytes(key)

    @classmethod
    def from_bytes(cls, key: bytes) -> "EncryptionKey":
        return cls(bytes(key))

    @classmethod
    def from_secret_str(cls, raw: str) -> "EncryptionKey":
        """Parses 64-char hex, standard base64 (32 bytes), or derives via SHA-256."""
        trimmed = raw.strip()
        if not trimmed:
            raise CryptoError("invalid encryption key configuration: OSTIUM_ENCRYPTION_KEY must not be empty")
        if len(trimmed) == 64 and _HEX64_RE.match(trimmed):
            return cls(bytes.fromhex(trimmed))
        try:
            decoded = base64.b64decode(trimmed, validate=True)
        except Exception:
            decoded = b""
        if len(decoded) == 32:
            return cls(decoded)
        digest = hashlib.sha256(b"ostium-enc-key-v1:" + trimmed.encode("utf-8")).digest()
        return cls(digest)

    @classmethod
    def from_env_or_dev_default(cls) -> "EncryptionKey":
        raw = os.environ.get("OSTIUM_ENCRYPTION_KEY")
        if raw is not None and raw.strip():
            return cls.from_secret_str(raw)
        allow_dev = os.environ.get("OSTIUM_ALLOW_INSECURE_DEV_KEY", "").strip().lower() in {
            "1", "true", "yes", "on",
        }
        if allow_dev:
            return cls.from_secret_str(DEV_DEFAULT_KEY)
        raise CryptoError(
            "OSTIUM_ENCRYPTION_KEY is required (generate a 32-byte key with `openssl rand -hex 32`). "
            "For local development only, set OSTIUM_ALLOW_INSECURE_DEV_KEY=1 to use the insecure fallback."
        )

    def encrypt(self, plaintext: str) -> bytes:
        """Encrypts plaintext into ``[0x01, 12-byte nonce, ciphertext+tag]``."""
        try:
            nonce = os.urandom(NONCE_LEN)
            ciphertext = AESGCM(self._key).encrypt(nonce, plaintext.encode("utf-8"), None)
        except Exception as exc:  # pragma: no cover - defensive
            raise CryptoError("encryption failed") from exc
        return bytes([CIPHERTEXT_VERSION_V1]) + nonce + ciphertext

    def decrypt(self, blob: bytes) -> str:
        """Decrypts a V1 blob; raises :class:`CryptoError` on any failure."""
        if not isinstance(blob, (bytes, bytearray)):
            raise CryptoError("decryption failed (wrong OSTIUM_ENCRYPTION_KEY or corrupted ciphertext)")
        blob = bytes(blob)
        if len(blob) < 1 + NONCE_LEN + TAG_LEN or blob[0] != CIPHERTEXT_VERSION_V1:
            raise CryptoError("decryption failed (wrong OSTIUM_ENCRYPTION_KEY or corrupted ciphertext)")
        nonce = blob[1 : 1 + NONCE_LEN]
        ciphertext = blob[1 + NONCE_LEN :]
        try:
            plaintext = AESGCM(self._key).decrypt(nonce, ciphertext, None)
        except (InvalidTag, ValueError) as exc:
            raise CryptoError(
                "decryption failed (wrong OSTIUM_ENCRYPTION_KEY or corrupted ciphertext)"
            ) from exc
        try:
            return plaintext.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CryptoError(
                "decryption failed (wrong OSTIUM_ENCRYPTION_KEY or corrupted ciphertext)"
            ) from exc


def sha256_hex(text: str) -> str:
    """SHA-256 hex digest of the UTF-8 bytes of ``text``."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def hash_password(password: str) -> str:
    """Hashes a password with Argon2id, returning a PHC string compatible with Rust."""
    try:
        return _PASSWORD_HASHER.hash(password)
    except Exception as exc:
        raise CryptoError(f"password hashing failed: {exc}") from exc


def verify_password(password: str, password_hash: str) -> bool:
    """Verifies a password against a PHC string; malformed hashes return ``False``."""
    if not isinstance(password_hash, str) or not password_hash:
        return False
    try:
        return bool(_PASSWORD_HASHER.verify(password_hash, password))
    except Exception:
        return False


def generate_api_key() -> tuple[str, str, str]:
    """Generates ``(full_secret, key_prefix, key_sha256_hex)``: ``sk-ost-`` + 48 hex.

    Prefix format matches Rust: ``sk-ost-`` + first 6 hex chars (13 chars total).
    """
    hex_part = os.urandom(24).hex()
    full = f"sk-ost-{hex_part}"
    prefix = f"sk-ost-{hex_part[:6]}"
    return full, prefix, sha256_hex(full)


def generate_random_token() -> tuple[str, str]:
    """Generates a random 256-bit token: ``(raw_hex, sha256_hex)``."""
    raw = os.urandom(32).hex()
    return raw, sha256_hex(raw)


def generate_request_id() -> str:
    """Generates ``req_<24 hex chars>`` (12 random bytes)."""
    return f"req_{os.urandom(12).hex()}"


def mask_secret(secret: str) -> str:
    """Masks a secret for display (``"sk-a••••7890"``), never revealing full credentials."""
    if len(secret) <= 8:
        return "••••••••"
    return f"{secret[:4]}••••{secret[-4:]}"
