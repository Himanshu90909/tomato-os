"""M3: budget reservations must make concurrent overspend impossible.

The old gate was read-then-write: every concurrent request saw the same "budget left" and
all of them were allowed through. These tests drive the real reservation path (real Redis,
real Postgres) and assert on money, not just on HTTP codes.
"""
from __future__ import annotations

import asyncio
import uuid

import pytest

from tomato import limits, redisx
from tomato.models import TeamConfig


def make_team(token_budget: int = 10_000_000, budget_inr: float = 1000.0) -> TeamConfig:
    return TeamConfig(
        team_id=str(uuid.uuid4()), slug=f"resv-{uuid.uuid4().hex[:8]}",
        name="Reservation Test", rpm=0, budget_inr=budget_inr,
        token_budget_month=token_budget, blocked_topics=[], cache_enabled=False,
        pii_redaction=False, routing_policy="cheapest", metadata={},
        org_id=str(uuid.uuid4()),
    )


@pytest.fixture()
def resv_team():
    return make_team()


async def used_tokens(team: TeamConfig) -> int:
    rc = redisx.client()
    val = await rc.get(f"tomato:usage:{team.team_id}:{limits.month_key(team.team_id)}:tokens")
    return int(float(val or 0))


async def test_reservation_blocks_when_headroom_is_gone():
    team = make_team(token_budget=1000)          # room for one 900-token request, not two
    rid = uuid.uuid4().hex
    ok = await limits.reserve("key-a", 0, team, rid, 900, 0.0)
    assert ok["reserved"] is True
    denied = await limits.reserve("key-b", 0, team, uuid.uuid4().hex, 900, 0.0)
    assert denied["reserved"] is False, "a live hold must count against the budget"
    assert denied["budget_ok"] is False
    await limits.reconcile(team, rid, 0, 0.0)


async def test_reconcile_returns_headroom(resv_team):
    rid1 = uuid.uuid4().hex
    assert (await limits.reserve("key-a", 0, resv_team, rid1, 5000, 0.0))["reserved"] is True
    await limits.reconcile(resv_team, rid1, 10, 0.5)
    rid2 = uuid.uuid4().hex
    second = await limits.reserve("key-a", 0, resv_team, rid2, 5000, 0.0)
    assert second["reserved"] is True, "a reconciled hold must not keep blocking the team"
    await limits.reconcile(resv_team, rid2, 0, 0.0)


async def test_concurrent_requests_cannot_overspend():
    """The whole point: 20 parallel requests, budget fits 5, exactly 5 are admitted."""
    team = make_team(token_budget=5000)
    per_request = 1000

    async def one(i: int) -> bool:
        rid = uuid.uuid4().hex
        gate = await limits.reserve(f"key-{i}", 0, team, rid, per_request, 0.0)
        if not gate["reserved"]:
            return False
        await asyncio.sleep(0.01)              # the hold is live while the "provider call" runs
        await limits.reconcile(team, rid, per_request, 0.0)
        return True

    results = await asyncio.gather(*[one(i) for i in range(20)])
    granted = sum(1 for r in results if r)
    assert granted == 5, f"expected exactly 5 admitted requests, got {granted}"
    assert await used_tokens(team) <= 5000, "ledger exceeded the token budget"


async def test_inr_budget_is_enforced_too():
    team = make_team(token_budget=10**9, budget_inr=1.0)
    assert (await limits.reserve("k1", 0, team, uuid.uuid4().hex, 10, 0.75))["reserved"] is True
    denied = await limits.reserve("k2", 0, team, uuid.uuid4().hex, 10, 0.75)
    assert denied["reserved"] is False, "INR headroom must be enforced, not just tokens"


async def test_expired_hold_is_swept(resv_team, monkeypatch):
    """A request that dies without reconciling must not block the team forever."""
    monkeypatch.setattr(limits, "HOLD_TTL_MS", -1)     # already expired on arrival
    rid = uuid.uuid4().hex
    assert (await limits.reserve("key-x", 0, resv_team, rid, 4000, 0.0))["reserved"] is True
    monkeypatch.setattr(limits, "HOLD_TTL_MS", 120_000)
    again = await limits.reserve("key-x", 0, resv_team, uuid.uuid4().hex, 4000, 0.0)
    assert again["reserved"] is True, "expired holds must be swept before the headroom check"
