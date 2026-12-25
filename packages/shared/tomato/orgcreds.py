"""Per-organization provider credentials for the gateway hot path.

Credentials live encrypted in `provider_credentials` (Fernet). The gateway loads the org's enabled rows,
decrypts them in memory only, and exposes them to `providers` through a ContextVar for the duration of one
request. Decrypted keys are cached per org for a short TTL (never in Redis, never logged) and invalidated
when the process-wide auth epoch changes or the TTL lapses, so rotation/disable propagates within CACHE_TTL_S.

Resolution order inside providers: org credential (label order: 'default' first) > platform env key.
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass

from . import db
from .iam.crypto import EncryptionConfigError, decrypt_secret

log = logging.getLogger("tomato.orgcreds")
CACHE_TTL_S = float(os.getenv("TOMATO_ORG_CRED_TTL_S", "5"))


@dataclass(frozen=True)
class OrgCredential:
    provider: str
    api_key: str
    base_url: str | None = None
    label: str = "default"

    def __repr__(self) -> str:          # never leak the key through logs/tracebacks
        return f"OrgCredential(provider={self.provider!r}, label={self.label!r}, api_key=***)"


_cache: dict[str, tuple[float, dict[str, OrgCredential]]] = {}


def invalidate(org_id: str | None = None) -> None:
    if org_id is None:
        _cache.clear()
    else:
        _cache.pop(org_id, None)


async def load(org_id: str | None) -> dict[str, OrgCredential]:
    if not org_id:
        return {}
    hit = _cache.get(org_id)
    if hit and time.monotonic() - hit[0] < CACHE_TTL_S:
        return hit[1]
    rows = await db.fetch(
        "SELECT provider, label, ciphertext, base_url FROM provider_credentials "
        "WHERE org_id=$1::uuid AND enabled ORDER BY provider, (label <> 'default'), label", org_id)
    out: dict[str, OrgCredential] = {}
    for r in rows:
        if r["provider"] in out:                       # first row per provider wins ('default' sorts first)
            continue
        try:
            out[r["provider"]] = OrgCredential(r["provider"], decrypt_secret(r["ciphertext"]),
                                               r["base_url"], r["label"])
        except EncryptionConfigError:
            # undecryptable (rotated-out key): skip it so the platform key / next provider takes over
            log.error("org %s provider %s credential cannot be decrypted; ignoring", org_id, r["provider"])
    _cache[org_id] = (time.monotonic(), out)
    return out
