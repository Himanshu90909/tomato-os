"""API key issuing + verification with a Redis-cached lookup on the hot path."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import time

from . import db, redisx
from .models import KeyContext

KEY_CACHE_TTL = 30
_local: dict[str, tuple[float, dict, str]] = {}


def new_api_key(slug: str) -> tuple[str, str, str]:
    """returns (raw_key, prefix, sha256_hash)"""
    raw = f"tk_{slug}_{secrets.token_hex(20)}"
    return raw, raw[:16], hash_key(raw)


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.strip().encode()).hexdigest()


async def _load(key_hash: str) -> dict | None:
    row = await db.fetchrow(
        """
        SELECT k.id AS key_id, k.prefix, k.rpm AS key_rpm, k.expires_at, t.*
        FROM api_keys k
        JOIN teams t ON t.id = k.team_id
        JOIN organizations o ON o.id = t.org_id AND o.disabled_at IS NULL
        WHERE k.key_hash = $1 AND k.revoked_at IS NULL
          AND (k.expires_at IS NULL OR k.expires_at > now())
        """,
        key_hash,
    )
    if not row:
        return None
    d = dict(row)
    from .models import TeamConfig
    team = TeamConfig.from_row(d)
    rpm = d["key_rpm"] or team.rpm
    payload = KeyContext(key_id=str(d["key_id"]), team=team, rpm=int(rpm), prefix=d["prefix"]).to_json()
    exp = d.get("expires_at")
    payload["_expires_ts"] = exp.timestamp() if exp else None
    return payload


def _expired(payload: dict) -> bool:
    exp = payload.get("_expires_ts")
    return bool(exp) and exp <= time.time()


# Revocation latency budget. The process-local cache exists so the hot path doesn't pay a Redis round
# trip per request, but it must never let a revoked key live longer than EPOCH_POLL_S. Every entry is
# stamped with the auth epoch it was loaded under; the epoch itself is re-read from Redis at most every
# EPOCH_POLL_S seconds, and any epoch change invalidates ALL local entries at once.
EPOCH_POLL_S = float(os.getenv("TOMATO_AUTH_EPOCH_POLL_S", "0.5"))
_epoch_state = {"value": "0", "checked": 0.0}


async def _current_epoch(rc) -> str:
    now = time.monotonic()
    if now - _epoch_state["checked"] >= EPOCH_POLL_S:
        try:
            _epoch_state["value"] = await rc.get("tomato:auth:epoch") or "0"
            _epoch_state["checked"] = now
        except Exception:
            # Redis unreachable: fail CLOSED for cached entries older than the poll window by forcing a DB check
            _epoch_state["value"] = f"unknown-{now}"
            _epoch_state["checked"] = now
    return _epoch_state["value"]


def reset_local_cache() -> None:
    _local.clear()
    _epoch_state.update(value="0", checked=0.0)


async def authenticate(raw_key: str | None) -> KeyContext | None:
    if not raw_key:
        return None
    raw_key = raw_key.strip()
    if raw_key.lower().startswith("bearer "):
        raw_key = raw_key[7:].strip()
    if not raw_key.startswith("tk_"):
        return None
    kh = hash_key(raw_key)

    rc = redisx.client()
    epoch = await _current_epoch(rc)

    hit = _local.get(kh)
    if hit and hit[0] > time.time() and hit[2] == epoch and not _expired(hit[1]):
        return KeyContext.from_json(hit[1])
    _local.pop(kh, None)                      # stale/expired/epoch-mismatched: never serve it again

    cache_key = f"tomato:auth:{epoch}:{kh}"
    try:
        cached = await rc.get(cache_key)
        if cached:
            payload = json.loads(cached)
            if not _expired(payload):
                _local[kh] = (time.time() + 5, payload, epoch)
                return KeyContext.from_json(payload)
    except Exception:
        cache_key = None

    payload = await _load(kh)
    if not payload:
        return None                            # negative result: nothing cached, local entry already evicted
    _local[kh] = (time.time() + 5, payload, epoch)
    if cache_key:
        try:
            await rc.set(cache_key, json.dumps(payload), ex=KEY_CACHE_TTL)
        except Exception:
            pass
    return KeyContext.from_json(payload)
