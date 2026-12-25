"""Gateway overhead load test.

Boots a throwaway gateway on :8090 wired to the in-process mock provider in INSTANT mode
(provider latency ~0), fires N concurrent streaming requests, and reports the gateway's own
overhead. Because the provider is in-process and instant, the measured latency IS gateway
overhead: auth, rate limit, budget check, guardrails, routing, SSE framing, accounting.

Usage: python3 scripts/loadtest.py --concurrency 50 --requests 300
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent.parent
PORT = 8090


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    values = sorted(values)
    k = max(0, min(len(values) - 1, int(round((p / 100) * (len(values) - 1)))))
    return round(values[k], 2)


async def boot(env: dict) -> subprocess.Popen:
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "main:app", "--app-dir", "services/gateway",
         "--host", "127.0.0.1", "--port", str(PORT), "--log-level", "error"],
        cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True)
    async with httpx.AsyncClient() as c:
        for _ in range(60):
            try:
                if (await c.get(f"http://127.0.0.1:{PORT}/healthz", timeout=1)).status_code == 200:
                    return proc
            except Exception:
                pass
            await asyncio.sleep(0.3)
    proc.terminate()
    raise RuntimeError("gateway did not boot")


async def make_team() -> str:
    async with httpx.AsyncClient() as c:
        r = await c.post("http://127.0.0.1:8081/api/eval/team",
                         json={"rpm": 100000, "budget_inr": 100000, "name": f"loadtest-{int(time.time())}"})
        r.raise_for_status()
        return r.json()["api_key"]


TARGET = f"http://127.0.0.1:{PORT}"


async def one(client: httpx.AsyncClient, key: str, i: int, stream: bool) -> dict:
    payload = {
        "model": "auto",
        "stream": stream,
        "temperature": 0,
        "max_tokens": 40,
        "messages": [{"role": "user", "content": f"load test request {i} unique payload {time.time_ns()}"}],
    }
    headers = {"Authorization": f"Bearer {key}"}
    t0 = time.perf_counter()
    ttft = None
    chunks = 0
    try:
        async with client.stream("POST", f"{TARGET}/v1/chat/completions",
                                 headers=headers, json=payload) as r:
            async for line in r.aiter_lines():
                if ttft is None and line.startswith("data: "):
                    ttft = (time.perf_counter() - t0) * 1000
                chunks += 1
            status = r.status_code
    except Exception as exc:
        return {"ok": False, "error": str(exc), "total_ms": (time.perf_counter() - t0) * 1000}
    total = (time.perf_counter() - t0) * 1000
    return {"ok": status == 200, "status": status, "total_ms": total,
            "ttft_ms": ttft if ttft is not None else total, "chunks": chunks}


async def run(args) -> dict:
    env = dict(os.environ)
    env.update({
        "PYTHONPATH": str(ROOT / "packages" / "shared"),
        "TOMATO_MOCK_PROVIDER": "1",
        "TOMATO_MOCK_INSTANT": "1",
        "GATEWAY_PORT": str(PORT),
        "TOMATO_EVAL_HOOKS": "1",
    })
    proc = await boot(env) if getattr(args, "boot", True) else None
    try:
        key = await make_team()
        limits = httpx.Limits(max_connections=args.concurrency * 2, max_keepalive_connections=args.concurrency)
        async with httpx.AsyncClient(timeout=60, limits=limits) as client:
            # warm up connections + auth cache
            await asyncio.gather(*[one(client, key, -i, True) for i in range(args.concurrency)])
            sem = asyncio.Semaphore(args.concurrency)

            async def guarded(i: int):
                async with sem:
                    return await one(client, key, i, args.stream)

            t0 = time.perf_counter()
            results = await asyncio.gather(*[guarded(i) for i in range(args.requests)])
            wall = time.perf_counter() - t0
    finally:
        if proc is not None:
            proc.terminate()
            proc.wait(timeout=10)

    ok = [r for r in results if r.get("ok")]
    totals = [r["total_ms"] for r in ok]
    ttfts = [r["ttft_ms"] for r in ok]
    failures = [r for r in results if not r.get("ok")]
    report = {
        "concurrency": args.concurrency,
        "requests": args.requests,
        "stream": args.stream,
        "provider": "mock (in-process, instant) so latency == gateway overhead",
        "success_rate": round(len(ok) / len(results), 4),
        "wall_seconds": round(wall, 2),
        "throughput_rps": round(len(results) / wall, 1),
        "overhead_ms": {
            "p50": pct(totals, 50), "p95": pct(totals, 95), "p99": pct(totals, 99),
            "mean": round(statistics.fmean(totals), 2) if totals else 0,
            "max": round(max(totals), 2) if totals else 0,
        },
        "ttft_ms": {"p50": pct(ttfts, 50), "p95": pct(ttfts, 95), "p99": pct(ttfts, 99)},
        "sample_failures": failures[:5],
    }
    return report


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--concurrency", type=int, default=50)
    ap.add_argument("--requests", type=int, default=300)
    ap.add_argument("--no-stream", action="store_true")
    ap.add_argument("--out", default="loadtest-results/latest.json")
    ap.add_argument("--target", default="", help="existing gateway URL (skips booting one)")
    a = ap.parse_args()
    a.stream = not a.no_stream
    if a.target:
        globals()["TARGET"] = a.target
        a.boot = False
    rep = asyncio.run(run(a))
    out = ROOT / a.out
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(rep, indent=2))
    print(json.dumps(rep, indent=2))
