"""Password hashing with scrypt (stdlib; memory-hard; no native build needed).

Format: scrypt$N$r$p$salt_b64$hash_b64  - parameters are stored per-hash so cost can be raised later
and old hashes still verify (needs_rehash tells the caller to upgrade them on login).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os

N, R, P = 2**15, 8, 1
DKLEN = 32
MIN_LENGTH = 10


class WeakPassword(ValueError):
    pass


def validate_strength(password: str) -> None:
    if len(password) < MIN_LENGTH:
        raise WeakPassword(f"password must be at least {MIN_LENGTH} characters")
    if password.lower() == password or password.isalpha() or password.isdigit():
        raise WeakPassword("password must mix letters (upper and lower case) with digits or symbols")


def hash_password(password: str, *, n: int = N) -> str:
    salt = os.urandom(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=n, r=R, p=P, dklen=DKLEN, maxmem=128 * 1024 * 1024)
    b = lambda x: base64.b64encode(x).decode()
    return f"scrypt${n}${R}${P}${b(salt)}${b(dk)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, dk = stored.split("$")
        if scheme != "scrypt":
            return False
        expect = base64.b64decode(dk)
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(expect), maxmem=128 * 1024 * 1024)
        return hmac.compare_digest(got, expect)
    except Exception:
        return False


def needs_rehash(stored: str) -> bool:
    try:
        return int(stored.split("$")[1]) < N
    except Exception:
        return True


# Burn comparable CPU for unknown emails so login timing doesn't reveal which accounts exist.
_DUMMY = hash_password("dummy-password-for-timing")


def dummy_verify(password: str) -> None:
    verify_password(password, _DUMMY)
