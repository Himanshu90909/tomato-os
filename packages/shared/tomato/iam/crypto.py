"""Provider-credential encryption (Fernet = AES-128-CBC + HMAC-SHA256, authenticated).

The master key comes from TOMATO_ENCRYPTION_KEY (a urlsafe-base64 32-byte Fernet key). Multiple
comma-separated keys are accepted for rotation: the FIRST encrypts, ALL can decrypt (MultiFernet).

In production the process refuses to start without a real key. In dev/test (TOMATO_ENV != production)
a deterministic dev key is derived and a warning is emitted, so local setup is zero-config but
cannot silently ship insecure.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import os

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

log = logging.getLogger("tomato.crypto")
_cached: MultiFernet | None = None


class EncryptionConfigError(RuntimeError):
    pass


def _load() -> MultiFernet:
    raw = os.getenv("TOMATO_ENCRYPTION_KEY", "").strip()
    if not raw:
        if os.getenv("TOMATO_ENV", "development").lower() == "production":
            raise EncryptionConfigError("TOMATO_ENCRYPTION_KEY is required when TOMATO_ENV=production")
        log.warning("TOMATO_ENCRYPTION_KEY unset: using an INSECURE dev key (never do this in production)")
        raw = base64.urlsafe_b64encode(hashlib.sha256(b"tomato-insecure-dev-key").digest()).decode()
    try:
        return MultiFernet([Fernet(k.strip().encode()) for k in raw.split(",") if k.strip()])
    except Exception as e:  # malformed key
        raise EncryptionConfigError(f"TOMATO_ENCRYPTION_KEY is not a valid Fernet key: {e}") from None


def _f() -> MultiFernet:
    global _cached
    if _cached is None:
        _cached = _load()
    return _cached


def reset_cache() -> None:
    global _cached
    _cached = None


def encrypt_secret(plaintext: str) -> str:
    return _f().encrypt(plaintext.encode()).decode()


def decrypt_secret(ciphertext: str) -> str:
    try:
        return _f().decrypt(ciphertext.encode()).decode()
    except InvalidToken:
        raise EncryptionConfigError("cannot decrypt credential: wrong or rotated-out encryption key") from None


def rotate(ciphertext: str) -> str:
    """Re-encrypt under the current primary key (used by scripts/rotate_keys.py)."""
    return _f().rotate(ciphertext.encode()).decode()


def secret_hint(plaintext: str) -> str:
    """Safe display hint: never more than the last 4 chars, and nothing for short secrets."""
    return f"…{plaintext[-4:]}" if len(plaintext) >= 12 else "…"


def generate_key() -> str:
    return Fernet.generate_key().decode()
