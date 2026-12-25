"""Async trace pipeline reliability against real Redis Streams + Postgres.

Properties: at-least-once delivery (no loss on transient failure), idempotent persistence, atomic
trace+usage rollup, poison events dead-lettered (not dropped, not retried forever), crashed-consumer reclaim.
"""
from __future__ import annotations

import json
import sys
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from service_loader import load_service  # noqa: E402

from tomato import db, redisx  # noqa: E402
from tomato.config import settings  # noqa: E402


@pytest.fixture
async def worker(monkeypatch):
    w = load_service("trace-worker")
    # isolate from the shared stream other tests/gateways write to
    monkeypatch.setattr(settings, "trace_stream", f"test:traces:{uuid.uuid4().hex[:8]}", raising=False)
    monkeypatch.setattr(w, "DEAD_STREAM", f"test:dead:{uuid.uuid4().hex[:8]}")
    monkeypatch.setattr(w, "RECLAIM_IDLE_MS", 0)
    for k in w.STATS:
        w.STATS[k] = 0
    rc = redisx.client()
    await w.ensure_group(settings.trace_stream, settings.trace_group)
    yield w, rc
    await rc.delete(settings.trace_stream, w.DEAD_STREAM)


async def make_team() -> str:
    return str(await db.fetchval("INSERT INTO teams (slug,name) VALUES ($1,'t') RETURNING id", f"tp-{uuid.uuid4().hex[:10]}"))


def event(team_id: str | None, **kw) -> dict:
    return {"request_id": f"req-{uuid.uuid4().hex}", "ts": time.time(), "team_id": team_id, "team_slug": "x",
            "model_requested": "auto", "model_used": "m", "provider": "alpha", "status_code": 200, "latency_ms": 10,
            "prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150, "cost_inr": 0.25, **kw}


async def push(rc, ev: dict):
    return await rc.xadd(settings.trace_stream, {"trace": json.dumps(ev)})


async def drain(w, rc, deliveries_floor=1):
    """One consumer pass: read new entries and handle them (what trace_loop does each iteration)."""
    resp = await rc.xreadgroup(settings.trace_group, w.CONSUMER, {settings.trace_stream: ">"}, count=100, block=50)
    for _s, entries in resp or []:
        for eid, f in entries:
            await w._handle_entry(rc, eid, f, deliveries_floor)


async def pending(rc) -> int:
    return (await rc.xpending(settings.trace_stream, settings.trace_group))["pending"]


async def test_happy_path_persists_trace_and_rolls_up_usage(worker):
    w, rc = worker
    tid = await make_team()
    for _ in range(3):
        await push(rc, event(tid))
    await drain(w, rc)
    assert await db.fetchval("SELECT count(*) FROM traces WHERE team_id=$1::uuid", tid) == 3
    row = await db.fetchrow("SELECT requests, prompt_tokens, completion_tokens, cost_inr FROM usage_daily WHERE team_id=$1::uuid", tid)
    assert (row["requests"], row["prompt_tokens"], row["completion_tokens"], float(row["cost_inr"])) == (3, 300, 150, 0.75)
    assert await pending(rc) == 0 and w.STATS["traces"] == 3


async def test_redelivery_is_idempotent_no_double_counting(worker):
    w, rc = worker
    tid = await make_team()
    ev = event(tid)
    await push(rc, ev)
    await push(rc, ev)                      # same request_id delivered twice (at-least-once)
    await drain(w, rc)
    assert await db.fetchval("SELECT count(*) FROM traces WHERE request_id=$1", ev["request_id"]) == 1
    assert await db.fetchval("SELECT requests FROM usage_daily WHERE team_id=$1::uuid", tid) == 1


async def test_transient_failure_is_not_lost_and_is_redelivered(worker, monkeypatch):
    w, rc = worker
    tid = await make_team()
    ev = event(tid)
    await push(rc, ev)

    real = w.persist_trace
    async def flaky(t):
        raise ConnectionError("db temporarily down")
    monkeypatch.setattr(w, "persist_trace", flaky)
    await drain(w, rc)
    assert await pending(rc) == 1                                       # NOT acked => not lost
    assert await db.fetchval("SELECT count(*) FROM traces WHERE request_id=$1", ev["request_id"]) == 0

    monkeypatch.setattr(w, "persist_trace", real)                       # db recovers
    await w._reclaim_stale(rc)
    assert await db.fetchval("SELECT count(*) FROM traces WHERE request_id=$1", ev["request_id"]) == 1
    assert await pending(rc) == 0


async def test_gives_up_after_max_deliveries_into_dead_letter(worker, monkeypatch):
    w, rc = worker
    ev = event(await make_team())
    await push(rc, ev)
    async def always_fail(t):
        raise ConnectionError("still down")
    monkeypatch.setattr(w, "persist_trace", always_fail)
    await drain(w, rc)
    for _ in range(w.MAX_DELIVERIES):
        await w._reclaim_stale(rc)
    assert await pending(rc) == 0
    dead = await rc.xrange(w.DEAD_STREAM)
    assert len(dead) == 1 and "gave up" in dead[0][1]["reason"] and ev["request_id"] in dead[0][1]["trace"]


async def test_poison_events_dead_lettered_immediately(worker):
    w, rc = worker
    await rc.xadd(settings.trace_stream, {"trace": "{not json"})
    await rc.xadd(settings.trace_stream, {"other": "field"})
    await push(rc, event(str(uuid.uuid4())))          # team that doesn't exist -> FK violation
    good = event(await make_team())
    await push(rc, good)
    await drain(w, rc)
    reasons = [f["reason"] for _i, f in await rc.xrange(w.DEAD_STREAM)]
    assert len(reasons) == 3 and any("malformed" in r for r in reasons) and any("unknown team" in r for r in reasons)
    assert await pending(rc) == 0                                       # nothing stuck
    assert await db.fetchval("SELECT count(*) FROM traces WHERE request_id=$1", good["request_id"]) == 1  # good one unaffected


async def test_rollup_failure_rolls_back_trace_so_retry_counts_usage(worker, monkeypatch):
    """The old code committed the trace, failed the rollup, and the retry skipped the rollup forever."""
    w, rc = worker
    tid = await make_team()
    ev = event(tid)
    await push(rc, ev)

    calls = {"n": 0}
    real_pool = db.pool
    class FailingConn:
        def __init__(self, c): self._c = c
        def transaction(self): return self._c.transaction()
        async def fetchval(self, *a, **k): return await self._c.fetchval(*a, **k)
        async def execute(self, *a, **k):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionError("rollup blew up")
            return await self._c.execute(*a, **k)
    class P:
        def acquire(self):
            outer = real_pool().acquire()
            class CM:
                async def __aenter__(s): s.c = await outer.__aenter__(); return FailingConn(s.c)
                async def __aexit__(s, *e): return await outer.__aexit__(*e)
            return CM()
    monkeypatch.setattr(db, "pool", lambda: P())
    await drain(w, rc)
    monkeypatch.setattr(db, "pool", real_pool)
    assert await db.fetchval("SELECT count(*) FROM traces WHERE request_id=$1", ev["request_id"]) == 0   # rolled back
    await w._reclaim_stale(rc)
    assert await db.fetchval("SELECT requests FROM usage_daily WHERE team_id=$1::uuid", tid) == 1        # counted exactly once
    assert await db.fetchval("SELECT count(*) FROM traces WHERE request_id=$1", ev["request_id"]) == 1


async def test_crashed_consumer_entries_are_reclaimed(worker):
    w, rc = worker
    tid = await make_team()
    ev = event(tid)
    await push(rc, ev)
    await rc.xreadgroup(settings.trace_group, "dead-consumer", {settings.trace_stream: ">"}, count=10)  # read, never acked
    assert await pending(rc) == 1
    await w._reclaim_stale(rc)
    assert await db.fetchval("SELECT count(*) FROM traces WHERE request_id=$1", ev["request_id"]) == 1
    assert await pending(rc) == 0
