"""API key issuing + verification with a Redis-cached lookup on the hot path."""
from __future__ import annotations

import hashlib
import json
import secrets
import time

from . import db, redisx
from .models import KeyContext

KEY_CACHE_TTL = 30
_local: dict[str, tuple[float, dict]] = {}


def new_api_key(slug: str) -> tuple[str, str, str]:
    """returns (raw_key, prefix, sha256_hash)"""
    raw = f"tk_{slug}_{secrets.token_hex(20)}"
    return raw, raw[:16], hash_key(raw)


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.strip().encode()).hexdigest()


async def _load(key_hash: str) -> dict | None:
    row = await db.fetchrow(
        """
        SELECT k.id AS key_id, k.prefix, k.rpm AS key_rpm, t.*
        FROM api_keys k JOIN teams t ON t.id = k.team_id
        WHERE k.key_hash = $1 AND k.revoked_at IS NULL
        """,
        key_hash,
    )
    if not row:
        return None
    d = dict(row)
    from .models import TeamConfig
    team = TeamConfig.from_row(d)
    rpm = d["key_rpm"] or team.rpm
    return KeyContext(key_id=str(d["key_id"]), team=team, rpm=int(rpm), prefix=d["prefix"]).to_json()


async def authenticate(raw_key: str | None) -> KeyContext | None:
    if not raw_key:
        return None
    raw_key = raw_key.strip()
    if raw_key.lower().startswith("bearer "):
        raw_key = raw_key[7:].strip()
    if not raw_key.startswith("tk_"):
        return None
    kh = hash_key(raw_key)

    hit = _local.get(kh)
    if hit and hit[0] > time.time():
        return KeyContext.from_json(hit[1])

    rc = redisx.client()
    try:
        epoch = await rc.get("tomato:auth:epoch") or "0"
        cache_key = f"tomato:auth:{epoch}:{kh}"
        cached = await rc.get(cache_key)
        if cached:
            payload = json.loads(cached)
            _local[kh] = (time.time() + 5, payload)
            return KeyContext.from_json(payload)
    except Exception:
        cache_key = None

    payload = await _load(kh)
    if not payload:
        return None
    _local[kh] = (time.time() + 5, payload)
    if cache_key:
        try:
            await rc.set(cache_key, json.dumps(payload), ex=KEY_CACHE_TTL)
        except Exception:
            pass
    return KeyContext.from_json(payload)
