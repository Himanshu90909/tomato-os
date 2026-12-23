"""Tomato AI Platform - async pipeline worker.

Four independent loops, each safe to run with several replicas:
  1. trace consumer   : Redis Stream -> Postgres (traces + usage_daily rollup)
  2. shadow consumer  : candidate-model comparison traffic, off the request path
  3. eval runner      : prompt v1 vs v2 across models, accuracy/latency/cost
  4. housekeeping     : expired cache rows, quality-score refresh
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import difflib
import re
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

from tomato import cache, db, providers, redisx
from tomato.config import settings
from tomato.models import TraceRecord
from tomato.pricing import cost_inr

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("tomato.worker")

STATS = {"traces": 0, "trace_errors": 0, "shadow": 0, "evals": 0, "eval_rows": 0, "purged": 0}
CONSUMER = f"worker-{os.getpid()}"
_stop = asyncio.Event()


# --------------------------------------------------------------------------- trace consumer
async def ensure_group(stream: str, group: str) -> None:
    rc = redisx.client()
    try:
        await rc.xgroup_create(stream, group, id="0", mkstream=True)
    except Exception as exc:
        if "BUSYGROUP" not in str(exc):
            log.warning("group create %s: %s", stream, exc)


async def trace_loop() -> None:
    rc = redisx.blocking_client()
    await ensure_group(settings.trace_stream, settings.trace_group)
    while not _stop.is_set():
        try:
            resp = await rc.xreadgroup(settings.trace_group, CONSUMER,
                                       {settings.trace_stream: ">"}, count=200, block=1000)
        except Exception as exc:
            log.warning("xreadgroup: %s", exc)
            await asyncio.sleep(1)
            continue
        if not resp:
            continue
        for _stream, entries in resp:
            for entry_id, fields in entries:
                raw = fields.get("trace")
                try:
                    if raw:
                        await persist_trace(json.loads(raw))
                        STATS["traces"] += 1
                except Exception as exc:
                    STATS["trace_errors"] += 1
                    log.warning("persist trace failed: %s", exc)
                finally:
                    try:
                        await rc.xack(settings.trace_stream, settings.trace_group, entry_id)
                    except Exception:
                        pass


async def persist_trace(t: dict[str, Any]) -> None:
    inserted = await db.fetchval(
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
    await db.execute(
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


# --------------------------------------------------------------------------- shadow consumer
def _similarity(a: str | None, b: str | None) -> float:
    a, b = (a or "").strip(), (b or "").strip()
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return round(difflib.SequenceMatcher(None, a[:2000], b[:2000]).ratio(), 4)


async def shadow_loop() -> None:
    rc = redisx.blocking_client()
    await ensure_group(settings.shadow_stream, "shadow")
    while not _stop.is_set():
        try:
            resp = await rc.xreadgroup("shadow", CONSUMER, {settings.shadow_stream: ">"},
                                       count=20, block=1500)
        except Exception as exc:
            log.warning("shadow xreadgroup: %s", exc)
            await asyncio.sleep(1)
            continue
        for _stream, entries in resp or []:
            for entry_id, fields in entries:
                try:
                    job = json.loads(fields.get("job") or "{}")
                    await run_shadow(job)
                    STATS["shadow"] += 1
                except Exception as exc:
                    log.warning("shadow job failed: %s", exc)
                finally:
                    try:
                        await rc.xack(settings.shadow_stream, "shadow", entry_id)
                    except Exception:
                        pass


async def run_shadow(job: dict[str, Any]) -> None:
    target = job.get("shadow_model") or ""
    prov, _, model_name = target.partition("/")
    spec = settings.find_model(prov, model_name) or settings.resolve_any_model(model_name)
    provider = settings.provider(spec.provider) if spec else None
    if not spec or not provider:
        return
    body = {"messages": job.get("messages") or [], "temperature": job.get("temperature") or 0.0,
            "max_tokens": 400}
    if job.get("tools"):
        body["tools"] = job["tools"]
    result: dict[str, Any]
    t0 = time.perf_counter()
    try:
        data = await providers.chat(provider, spec, body, stream=False)
        latency = int((time.perf_counter() - t0) * 1000)
        usage = data.get("usage") or {}
        out = (data.get("choices") or [{}])[0].get("message", {}).get("content")
        result = {
            "shadow_model": spec.key, "primary_model": job.get("primary_model"),
            "latency_ms": latency,
            "cost_inr": cost_inr(spec, int(usage.get("prompt_tokens") or 0),
                                 int(usage.get("completion_tokens") or 0)),
            "tokens": int(usage.get("total_tokens") or 0),
            "similarity": _similarity(job.get("primary_output"), out),
            "output": (out or "")[:1500],
        }
    except providers.ProviderError as exc:
        result = {"shadow_model": spec.key, "primary_model": job.get("primary_model"),
                  "error": exc.message, "latency_ms": int((time.perf_counter() - t0) * 1000)}
    await db.execute("UPDATE traces SET shadow = $1 WHERE request_id = $2",
                     result, job.get("request_id"))


# --------------------------------------------------------------------------- eval runner
_VAR = re.compile(r"\{\{\s*([a-zA-Z0-9_.]+)\s*\}\}")


def render(template: str, variables: dict[str, Any]) -> str:
    def repl(m: re.Match) -> str:
        key = m.group(1)
        val = variables.get(key, "")
        return str(val) if val is not None else ""
    return _VAR.sub(repl, template or "")


def score_row(output: str, row: dict[str, Any], scorer: str) -> tuple[float, bool]:
    expected = row.get("expected")
    if expected is None:
        return 0.0, False
    out = (output or "").strip()
    if scorer == "exact":
        return (1.0, True) if out.lower() == str(expected).strip().lower() else (0.0, False)
    if scorer == "json_field":
        import json as _json
        try:
            parsed = _json.loads(re.sub(r"^```[a-zA-Z]*|```$", "", out).strip())
        except Exception:
            return 0.0, False
        fields = row.get("expect_fields") or (list(expected.keys()) if isinstance(expected, dict) else [])
        if isinstance(expected, dict):
            hits = sum(1 for f in fields if str(parsed.get(f)).strip().lower() == str(expected.get(f)).strip().lower())
            ok = hits == len(fields) and len(fields) > 0
            return (1.0 if ok else round(hits / max(1, len(fields)), 3)), ok
        return 0.0, False
    # default: contains
    ok = str(expected).strip().lower() in out.lower()
    return (1.0, True) if ok else (0.0, False)


async def eval_loop() -> None:
    rc = redisx.blocking_client()
    while not _stop.is_set():
        try:
            item = await rc.brpop("tomato:eval:queue", timeout=2)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if "Timeout" not in type(exc).__name__ and "Timeout" not in str(exc):
                log.warning("eval brpop: %s", exc)
            await asyncio.sleep(0.5)
            continue
        if not item:
            continue
        run_id = item[1]
        try:
            await run_eval(run_id)
            STATS["evals"] += 1
        except Exception as exc:
            log.exception("eval run %s failed", run_id)
            await db.execute("UPDATE eval_runs SET status='failed', error=$2, finished_at=now() WHERE id=$1",
                             run_id, str(exc)[:500])


async def run_eval(run_id: str) -> None:
    run = await db.fetchrow("SELECT * FROM eval_runs WHERE id=$1", run_id)
    if not run:
        return
    cfg = run["config"] or {}
    dataset = await db.fetchrow("SELECT * FROM eval_datasets WHERE id=$1", run["dataset_id"])
    if not dataset:
        raise RuntimeError("dataset missing")
    rows: list[dict] = dataset["rows"] or []
    if cfg.get("limit"):
        rows = rows[: int(cfg["limit"])]

    versions = await db.fetch(
        """SELECT id, version, template, model_config, status FROM prompt_versions
           WHERE prompt_id=$1 ORDER BY version""", run["prompt_id"])
    wanted = cfg.get("versions") or []
    if wanted:
        versions = [v for v in versions if str(v["id"]) in wanted or v["version"] in wanted]
    if not versions:
        raise RuntimeError("no prompt versions to compare")

    model_names = cfg.get("models") or []
    specs = []
    for name in model_names:
        spec = settings.resolve_any_model(name) or settings.find_model(*name.partition("/")[::2])
        if spec:
            specs.append(spec)
    if not specs:
        specs = settings.model_specs()[:2]
    scorer = cfg.get("scorer") or "contains"

    await db.execute("UPDATE eval_runs SET status='running', started_at=now() WHERE id=$1", run_id)
    await db.execute("DELETE FROM eval_results WHERE run_id=$1", run_id)

    for v in versions:
        label = f"v{v['version']}"
        for spec in specs:
            provider = settings.provider(spec.provider)
            if not provider:
                continue
            for idx, row in enumerate(rows):
                variables = row.get("vars") or {}
                if not variables and isinstance(row.get("input"), dict):
                    variables = row["input"]
                prompt = render(v["template"], variables)
                messages = [{"role": "user", "content": prompt}]
                system = (v["model_config"] or {}).get("system")
                if system:
                    messages.insert(0, {"role": "system", "content": render(system, variables)})
                body = {"messages": messages,
                        "temperature": (v["model_config"] or {}).get("temperature", 0.0),
                        "max_tokens": (v["model_config"] or {}).get("max_tokens", 400)}
                t0 = time.perf_counter()
                output, error, usage = "", None, {}
                try:
                    data = await providers.chat(provider, spec, body, stream=False)
                    output = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
                    usage = data.get("usage") or {}
                except providers.ProviderError as exc:
                    error = exc.message
                latency = int((time.perf_counter() - t0) * 1000)
                sc, passed = score_row(output, row, scorer)
                await asyncio.sleep(float(cfg.get("pace_seconds", 0.4)))
                await db.execute(
                    """INSERT INTO eval_results (run_id, version_id, version_label, model, row_index,
                           output, score, passed, latency_ms, cost_inr, error)
                       VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)""",
                    run_id, v["id"], label, spec.key, idx, output[:4000], sc, passed, latency,
                    cost_inr(spec, int(usage.get("prompt_tokens") or 0),
                             int(usage.get("completion_tokens") or 0)), error,
                )
                STATS["eval_rows"] += 1

    summary = await db.fetch(
        """SELECT version_label, model,
                  count(*) FILTER (WHERE error IS NULL) AS n,
                  COALESCE(avg(score) FILTER (WHERE error IS NULL),0) AS accuracy,
                  COALESCE(avg(latency_ms) FILTER (WHERE error IS NULL),0) AS latency,
                  COALESCE(sum(cost_inr),0) AS cost,
                  count(*) FILTER (WHERE error IS NOT NULL) AS errors
           FROM eval_results WHERE run_id=$1 GROUP BY 1,2 ORDER BY accuracy DESC""", run_id)
    metrics: dict[str, Any] = {"combos": [
        {"version": r["version_label"], "model": r["model"], "n": int(r["n"]),
         "accuracy": round(float(r["accuracy"]), 4), "avg_latency_ms": round(float(r["latency"]), 1),
         "cost_inr": round(float(r["cost"]), 6), "errors": int(r["errors"])} for r in summary]}
    if metrics["combos"]:
        best = metrics["combos"][0]
        metrics["best"] = best
        metrics["recommendation"] = (
            f"promote {best['version']} on {best['model']}: accuracy {best['accuracy']:.2f} "
            f"at {best['avg_latency_ms']:.0f} ms, ₹{best['cost_inr']:.4f} total")
    await db.execute("UPDATE eval_runs SET status='done', metrics=$2, finished_at=now() WHERE id=$1",
                     run_id, metrics)

    # feed real eval accuracy back into routing ("best_quality" uses measured scores)
    rc = redisx.client()
    per_model = await db.fetch(
        """SELECT model, avg(score) AS acc FROM eval_results WHERE run_id=$1 AND error IS NULL
           GROUP BY 1""", run_id)
    for r in per_model:
        try:
            await rc.hset("tomato:quality", r["model"], float(r["acc"]))
        except Exception:
            pass


# --------------------------------------------------------------------------- housekeeping
async def housekeeping_loop() -> None:
    while not _stop.is_set():
        try:
            STATS["purged"] += await cache.purge_expired()
        except Exception:
            pass
        await asyncio.sleep(60)


# --------------------------------------------------------------------------- app
@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.init_pool(min_size=2, max_size=10)
    tasks = [asyncio.create_task(trace_loop()), asyncio.create_task(shadow_loop()),
             asyncio.create_task(eval_loop()), asyncio.create_task(housekeeping_loop())]
    log.info("worker up | consumer=%s", CONSUMER)
    yield
    _stop.set()
    for t in tasks:
        t.cancel()
    await providers.close_http()
    await db.close_pool()
    await redisx.close()


app = FastAPI(title="Tomato Worker", lifespan=lifespan)


@app.get("/healthz")
async def healthz():
    pending = await db.fetchval(
        "SELECT count(*) FROM eval_runs WHERE status IN ('queued','running')")
    return {"status": "ok", "service": "worker", "stats": STATS, "pending_evals": int(pending or 0)}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=settings.worker_port, log_level="info")
