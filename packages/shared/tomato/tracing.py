"""Trace emission that can never slow a request down.

The gateway hands the trace to an in-process bounded queue and returns; a background task
drains that queue into a Redis Stream, and the worker service moves it to Postgres. If the
queue or Redis is unavailable we drop the trace and count it, we never block the caller.
"""
from __future__ import annotations

import asyncio
import json
import logging

import time

from . import db, redisx
from .config import settings
from .models import TraceRecord

log = logging.getLogger("tomato.trace")

_queue: asyncio.Queue[str] | None = None
_task: asyncio.Task | None = None
_dropped = 0
_emitted = 0


async def _drain() -> None:
    global _dropped, _emitted
    assert _queue is not None
    rc = redisx.client()
    while True:
        first = await _queue.get()
        batch = [first]
        # opportunistic batching: one round trip for up to 100 traces, at most 50 ms of wait
        deadline = asyncio.get_running_loop().time() + 0.05
        while len(batch) < 100:
            try:
                batch.append(_queue.get_nowait())
            except asyncio.QueueEmpty:
                if asyncio.get_running_loop().time() >= deadline:
                    break
                await asyncio.sleep(0.002)
        try:
            if settings.trace_mode == "inline":
                # No worker in this deployment: write straight to Postgres from the background
                # task. Still off the request path, and a failure is counted, never raised.
                for item in batch:
                    try:
                        await persist_trace(json.loads(item))
                        _emitted += 1
                    except Exception:
                        globals()["_dropped"] = globals().get("_dropped", 0) + 1
                        log.warning("inline trace persist failed", exc_info=True)
                continue
            pipe = rc.pipeline(transaction=False)
            for item in batch:
                pipe.xadd(settings.trace_stream, {"trace": item}, maxlen=200_000, approximate=True)
            await pipe.execute()
            _emitted += len(batch)
        except Exception as exc:  # Redis down: drop, never block
            _dropped += len(batch)
            log.warning("trace drop: %s", exc)
        finally:
            for _ in batch:
                _queue.task_done()


def start(loop: asyncio.AbstractEventLoop | None = None) -> None:
    global _queue, _task
    if _task is None or _task.done():
        _queue = asyncio.Queue(maxsize=20_000)
        _task = asyncio.create_task(_drain())


async def stop() -> None:
    global _task
    if _task:
        _task.cancel()
        _task = None


def emit(trace: TraceRecord) -> None:
    global _dropped
    if _queue is None:
        return
    try:
        _queue.put_nowait(json.dumps(trace.to_json(), default=str))
    except asyncio.QueueFull:
        _dropped += 1


def stats() -> dict[str, int]:
    return {"emitted": _emitted, "dropped": _dropped, "queued": _queue.qsize() if _queue else 0}


async def enqueue_shadow(payload: dict) -> None:
    """Shadow traffic rides the same never-block contract."""
    try:
        await asyncio.wait_for(
            redisx.client().xadd(settings.shadow_stream, {"job": json.dumps(payload, default=str)},
                                 maxlen=20_000, approximate=True),
            timeout=0.25,
        )
    except Exception:
        _ = None


async def persist_trace(t: dict) -> None:
    """Insert a trace and roll up usage in one transaction.

    Used by the trace worker (Redis path) and directly by the gateway when this deployment
    runs without a worker (TOMATO_TRACE_MODE=inline). Same SQL either way, so a trace written
    inline is indistinguishable from one that went through the queue.
    """
    async with db.pool().acquire() as conn:
        async with conn.transaction():
            inserted = await conn.fetchval(
                """INSERT INTO traces (request_id, ts, team_id, team_slug, key_id, model_requested, model_used,
                       provider, route_policy, status_code, error_code, latency_ms, ttft_ms, prompt_tokens,
                       completion_tokens, total_tokens, cost_inr, cache_hit, fallback_count, fallback_from,
                       attempts, guardrail, stream, tool_calls)
                   VALUES ($1, to_timestamp($2), $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15,
                           $16, $17, $18, $19, $20, $21, $22, $23, $24)
                   ON CONFLICT (request_id) DO NOTHING
                   RETURNING id""",
                t.get("request_id"), float(t.get("ts") or time.time()), t.get("team_id"), t.get("team_slug"),
                t.get("key_id"), t.get("model_requested"), t.get("model_used"), t.get("provider"),
                t.get("route_policy"), int(t.get("status_code") or 0), t.get("error_code"),
                int(t.get("latency_ms") or 0), t.get("ttft_ms"), int(t.get("prompt_tokens") or 0),
                int(t.get("completion_tokens") or 0), int(t.get("total_tokens") or 0),
                float(t.get("cost_inr") or 0), bool(t.get("cache_hit")), int(t.get("fallback_count") or 0),
                t.get("fallback_from"), t.get("attempts") or [], t.get("guardrail") or {},
                bool(t.get("stream")), int(t.get("tool_calls") or 0),
            )
            if not inserted or not t.get("team_id"):
                return
            await conn.execute(
                """INSERT INTO usage_daily (team_id, day, requests, prompt_tokens, completion_tokens, cost_inr)
                   VALUES ($1, (to_timestamp($2))::date, 1, $3, $4, $5)
                   ON CONFLICT (team_id, day) DO UPDATE SET
                     requests = usage_daily.requests + 1,
                     prompt_tokens = usage_daily.prompt_tokens + EXCLUDED.prompt_tokens,
                     completion_tokens = usage_daily.completion_tokens + EXCLUDED.completion_tokens,
                     cost_inr = usage_daily.cost_inr + EXCLUDED.cost_inr""",
                t["team_id"], float(t.get("ts") or time.time()), int(t.get("prompt_tokens") or 0),
                int(t.get("completion_tokens") or 0), float(t.get("cost_inr") or 0),
            )
