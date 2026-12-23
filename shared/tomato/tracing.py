"""Trace emission that can never slow a request down.

The gateway hands the trace to an in-process bounded queue and returns; a background task
drains that queue into a Redis Stream, and the worker service moves it to Postgres. If the
queue or Redis is unavailable we drop the trace and count it, we never block the caller.
"""
from __future__ import annotations

import asyncio
import json
import logging

from . import redisx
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
