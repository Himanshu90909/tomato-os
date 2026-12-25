"""Test harness.

The suite runs the real gateway app against real Postgres and Redis (no fakes for the
storage layer) with two deterministic in-process providers patched in, so assertions about
routing, fallback, breakers, budgets, cache and guardrails are exact and free.
"""
from __future__ import annotations

import asyncio
import os
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "packages" / "shared"))
sys.path.insert(0, str(ROOT / "tests"))

os.environ.setdefault("TOMATO_MOCK_PROVIDER", "1")

import httpx  # noqa: E402

from tomato import db, redisx, tracing  # noqa: E402
from tomato.config import ModelSpec, ProviderSpec, settings  # noqa: E402
from tomato.security import new_api_key  # noqa: E402


def mock_provider(name: str, quality: float, cost_in: float, cost_out: float) -> ProviderSpec:
    return ProviderSpec(
        name=name, adapter="mock", base_url="", api_key_env=None, requires_key=False,
        models=(ModelSpec(name, f"{name}-model", cost_in, cost_out, quality),),
    )


PROVIDER_A = mock_provider("alpha", 0.70, 0.010, 0.040)
PROVIDER_B = mock_provider("beta", 0.90, 0.050, 0.200)


# all tests and fixtures share one event loop (see pytest.ini) so the asyncpg pool,
# redis clients and the background trace emitter stay valid across tests


@pytest.fixture(scope="session", autouse=True)
async def infra():
    """Postgres pool + trace emitter live for the whole session (background tasks use them)."""
    await db.init_pool(min_size=1, max_size=5)
    tracing.start()
    yield
    await asyncio.sleep(0.2)
    await tracing.stop()
    await db.close_pool()


@pytest.fixture
async def app_env(monkeypatch):
    """Gateway app wired to two deterministic providers."""
    from service_loader import load_service
    gateway_main = load_service("gateway")

    monkeypatch.setattr(type(settings), "providers", lambda self: [PROVIDER_A, PROVIDER_B])
    monkeypatch.setattr(settings, "chaos_affects_breaker", True, raising=False)
    monkeypatch.setattr(settings, "breaker_threshold", 3, raising=False)
    monkeypatch.setattr(settings, "breaker_cooldown", 1, raising=False)
    transport = httpx.ASGITransport(app=gateway_main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://gateway") as client:
        yield client
    await asyncio.sleep(0.1)


@pytest.fixture
async def team(app_env):
    """A fresh team with its own key, cleaned up afterwards."""
    slug = f"test-{uuid.uuid4().hex[:8]}"
    row = await db.fetchrow(
        """INSERT INTO teams (slug, name, rpm, budget_inr, token_budget_month, routing_policy,
                              cache_enabled, cache_threshold, cache_ttl_seconds, pii_redaction)
           VALUES ($1,$1,120,1000,1000000,'cheapest',true,0.90,600,true) RETURNING id, slug""",
        slug)
    raw, prefix, kh = new_api_key(slug)
    key = await db.fetchrow(
        "INSERT INTO api_keys (team_id, key_hash, prefix, label) VALUES ($1,$2,$3,'test') RETURNING id",
        row["id"], kh, prefix)
    await redisx.bump_auth_epoch()
    yield {"id": str(row["id"]), "slug": slug, "key": raw, "key_id": str(key["id"]),
           "auth": {"Authorization": f"Bearer {raw}"}}
    await db.execute("DELETE FROM teams WHERE id=$1", row["id"])


@pytest.fixture(autouse=True)
async def clean_redis_state(team):
    """Each test starts with closed breakers and no rate-limit history."""
    rc = redisx.client()
    for name in ("alpha", "beta", "mock"):
        await rc.delete(f"tomato:cb:{name}")
        await rc.delete(f"tomato:lat:{name}/{name}-model")
    await rc.delete(f"tomato:rpm:{team['key_id']}")
    yield
