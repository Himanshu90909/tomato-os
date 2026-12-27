"""M7: a deployment without a trace worker must still persist traces.

The lite single-container instance never started the worker, so every trace was published
to a Redis Stream nobody consumed and the dashboard stayed at zero. Inline mode writes the
same row from the gateway's background task instead.
"""
from __future__ import annotations

import asyncio
import uuid

import pytest

from tomato import db, tracing
from tomato.config import settings
from tomato.models import TraceRecord


@pytest.fixture()
async def inline_mode(monkeypatch):
    monkeypatch.setattr(settings, "trace_mode", "inline", raising=False)
    tracing.start()
    yield
    await tracing.stop()


async def test_inline_mode_persists_a_trace_without_a_worker(inline_mode, team):
    rid = uuid.uuid4().hex
    tracing.emit(TraceRecord(
        request_id=rid, ts=__import__("time").time(), team_id=team["id"],
        team_slug=team["slug"], key_id=team["key_id"], model_requested="auto",
        model_used="qwen/qwen4-35b-a3b", provider="nvidia", route_policy="cheapest",
        status_code=200, latency_ms=42, prompt_tokens=11, completion_tokens=7,
        total_tokens=18, cost_inr=0.004, stream=False,
    ))
    row = None
    for _ in range(50):                       # the write happens off the request path
        await asyncio.sleep(0.05)
        row = await db.fetchrow("SELECT * FROM traces WHERE request_id=$1", rid)
        if row:
            break
    assert row is not None, "inline trace never reached Postgres"
    assert row["provider"] == "nvidia"
    assert row["total_tokens"] == 18

    usage = await db.fetchrow(
        "SELECT requests, cost_inr FROM usage_daily WHERE team_id=$1 ORDER BY day DESC LIMIT 1",
        team["id"])
    assert usage is not None and usage["requests"] >= 1
