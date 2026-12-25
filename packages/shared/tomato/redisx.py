from __future__ import annotations

import redis.asyncio as aioredis

from .config import settings

_client: aioredis.Redis | None = None


_blocking: aioredis.Redis | None = None


def blocking_client() -> aioredis.Redis:
    """Separate connection without a socket timeout, for XREADGROUP/BRPOP."""
    global _blocking
    if _blocking is None:
        _blocking = aioredis.from_url(settings.redis_url, encoding="utf-8", decode_responses=True,
                                      socket_timeout=None, socket_connect_timeout=5)
    return _blocking


def client() -> aioredis.Redis:
    global _client
    if _client is None:
        _client = aioredis.from_url(
            settings.redis_url, encoding="utf-8", decode_responses=True,
            socket_connect_timeout=2, socket_timeout=2, health_check_interval=30,
        )
    return _client


async def close() -> None:
    global _client, _blocking
    if _client is not None:
        await _client.aclose()
        _client = None
    if _blocking is not None:
        await _blocking.aclose()
        _blocking = None


async def healthy() -> bool:
    try:
        return bool(await client().ping())
    except Exception:
        return False


async def bump_auth_epoch() -> int:
    """Invalidate every cached key->team lookup (called on team/key mutations)."""
    return int(await client().incr("tomato:auth:epoch"))
