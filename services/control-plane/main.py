"""Tomato AI Platform - control plane + admin UI.

Owns teams, keys, budgets, routing policies, the prompt registry, eval datasets/runs and the
read side of observability. The gateway never calls this service on the hot path; it reads
Postgres/Redis directly and caches, so the control plane can be down without breaking traffic.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

from tomato import cache, db, providers, redisx
from tomato.config import PROVIDER_CATALOG, settings
from tomato.security import hash_key, new_api_key

ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")
ADMIN_DIR = Path(__file__).resolve().parent.parent.parent / "apps" / "docs" / "legacy-console"


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.init_pool(min_size=2, max_size=10)
    yield
    await db.close_pool()
    await redisx.close()


app = FastAPI(title="Tomato Control Plane", version="2.0.0", lifespan=lifespan)

from iam_routes import router as iam_router  # noqa: E402  (same directory; run with --app-dir)
from tomato.iam import sessions as _sessions  # noqa: E402

app.include_router(iam_router)

# Routes that are intentionally reachable without a session:
#   health, the spec-mandated evaluation hooks (only live when TOMATO_EVAL_HOOKS=1),
#   the v2 auth endpoints (they ARE the authentication), static console assets.
_PUBLIC_PREFIXES = ("/healthz", "/api/eval/", "/api/v2/auth/", "/docs", "/openapi.json")


@app.middleware("http")
async def require_auth_for_legacy_api(request: Request, call_next):
    """Default-deny for the legacy /api/* surface (v1 shipped these unauthenticated).

    Accepts a valid console session (admin or owner role) or the ADMIN_TOKEN header/query used by scripts.
    /api/v2/* routes enforce their own, finer-grained RBAC through dependencies.
    """
    path = request.url.path
    if (not path.startswith("/api/")) or path.startswith("/api/v2/") or any(path.startswith(x) for x in _PUBLIC_PREFIXES):
        return await call_next(request)
    if ADMIN_TOKEN and (request.headers.get("x-admin-token") == ADMIN_TOKEN):
        return await call_next(request)
    # A public console instance (TOMATO_CONSOLE_PUBLIC=1) exposes read-only dashboard data so
    # the product can be shown without handing out an admin token. Every mutation still needs
    # a session or the admin token, so nothing can be changed anonymously.
    if settings.console_public and request.method in ("GET", "HEAD"):
        return await call_next(request)
    auth = request.headers.get("authorization", "")
    principal = await _sessions.resolve(auth[7:].strip() if auth.lower().startswith("bearer ") else None)
    if principal and principal.org_role in ("owner", "admin"):
        return await call_next(request)
    status = 403 if principal else 401
    return JSONResponse({"detail": "forbidden" if principal else "authentication required"}, status_code=status,
                        headers={} if principal else {"WWW-Authenticate": "Bearer"})


def require_admin(token: str | None) -> None:
    if not ADMIN_TOKEN:
        return
    if token != ADMIN_TOKEN:
        raise HTTPException(status_code=401, detail="admin token required")


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return (s or "team")[:40]


@app.get("/healthz")
async def healthz():
    return {"status": "ok", "service": "control", "eval_hooks": settings.eval_hooks}


# ---------------------------------------------------------------- graded test hooks
@app.post("/api/eval/team")
async def eval_create_team(request: Request):
    """Test hook: create a team + one API key. Enabled with TOMATO_EVAL_HOOKS=1."""
    if not settings.eval_hooks:
        raise HTTPException(status_code=404, detail="eval hooks are disabled on this deployment")
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    rpm = int(body.get("rpm") or 60)
    budget_inr = float(body.get("budget_inr") or 5000)
    blocked = body.get("blocked_topics") or []
    name = str(body.get("name") or f"eval-{secrets.token_hex(3)}")
    slug = slugify(name)
    n = 1
    while await db.fetchval("SELECT 1 FROM teams WHERE slug=$1", slug):
        n += 1
        slug = f"{slugify(name)}-{n}"
    token_budget = int(body.get("token_budget_month") or 5_000_000)
    team = await db.fetchrow(
        """INSERT INTO teams (slug, name, rpm, budget_inr, blocked_topics, token_budget_month, routing_policy)
           VALUES ($1,$2,$3,$4,$5,$6,$7) RETURNING id, slug""",
        slug, name, rpm, budget_inr, blocked, token_budget, str(body.get("routing_policy") or "cheapest"),
    )
    raw, prefix, kh = new_api_key(slug)
    await db.execute(
        "INSERT INTO api_keys (team_id, key_hash, prefix, label, rpm) VALUES ($1,$2,$3,$4,$5)",
        team["id"], kh, prefix, "eval", rpm,
    )
    await redisx.bump_auth_epoch()
    return {"api_key": raw, "team_id": str(team["id"]), "slug": team["slug"], "rpm": rpm,
            "budget_inr": budget_inr, "blocked_topics": blocked}


@app.get("/api/eval/providers")
async def eval_providers():
    """Test hook: the provider names the X-Tomato-Chaos header accepts."""
    return {"providers": [p.name for p in settings.providers()]}


# ---------------------------------------------------------------- teams + keys
@app.get("/api/teams")
async def list_teams():
    rows = await db.fetch(
        """SELECT t.*, (SELECT count(*) FROM api_keys k WHERE k.team_id=t.id AND k.revoked_at IS NULL) AS key_count
           FROM teams t ORDER BY t.created_at"""
    )
    out = []
    for r in rows:
        d = dict(r)
        d["id"] = str(d["id"])
        d["budget_inr"] = float(d["budget_inr"])
        out.append(d)
    return {"teams": out}


@app.post("/api/teams")
async def create_team(request: Request, x_admin_token: str | None = Header(default=None)):
    require_admin(x_admin_token)
    body = await request.json()
    name = str(body.get("name") or "team")
    slug = slugify(str(body.get("slug") or name))
    n = 1
    while await db.fetchval("SELECT 1 FROM teams WHERE slug=$1", slug):
        n += 1
        slug = f"{slugify(name)}-{n}"
    row = await db.fetchrow(
        """INSERT INTO teams (slug, name, rpm, budget_inr, token_budget_month, blocked_topics,
                              routing_policy, cache_enabled, cache_threshold, cache_ttl_seconds,
                              pii_redaction, shadow_model)
           VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12) RETURNING *""",
        slug, name, int(body.get("rpm") or 60), float(body.get("budget_inr") or 5000),
        int(body.get("token_budget_month") or 5_000_000), body.get("blocked_topics") or [],
        str(body.get("routing_policy") or "cheapest"), bool(body.get("cache_enabled", True)),
        float(body.get("cache_threshold") or 0.92), int(body.get("cache_ttl_seconds") or 3600),
        bool(body.get("pii_redaction", True)), body.get("shadow_model"),
    )
    raw, prefix, kh = new_api_key(slug)
    await db.execute("INSERT INTO api_keys (team_id, key_hash, prefix, label) VALUES ($1,$2,$3,$4)",
                     row["id"], kh, prefix, "default")
    await redisx.bump_auth_epoch()
    d = dict(row)
    d["id"] = str(d["id"])
    return {"team": d, "api_key": raw}


@app.patch("/api/teams/{team_id}")
async def update_team(team_id: str, request: Request, x_admin_token: str | None = Header(default=None)):
    require_admin(x_admin_token)
    body = await request.json()
    allowed = {"name", "rpm", "budget_inr", "token_budget_month", "blocked_topics", "routing_policy",
               "cache_enabled", "cache_threshold", "cache_ttl_seconds", "pii_redaction", "shadow_model"}
    sets, args = [], []
    for i, (k, v) in enumerate(body.items(), start=1):
        if k not in allowed:
            continue
        sets.append(f"{k} = ${i}")
        args.append(v)
    if not sets:
        raise HTTPException(400, "nothing to update")
    args.append(team_id)
    row = await db.fetchrow(f"UPDATE teams SET {', '.join(sets)} WHERE id = ${len(args)} RETURNING *", *args)
    if not row:
        raise HTTPException(404, "team not found")
    await redisx.bump_auth_epoch()
    d = dict(row)
    d["id"] = str(d["id"])
    return {"team": d}


@app.post("/api/teams/{team_id}/keys")
async def create_key(team_id: str, request: Request, x_admin_token: str | None = Header(default=None)):
    require_admin(x_admin_token)
    body = await request.json() if await request.body() else {}
    slug = await db.fetchval("SELECT slug FROM teams WHERE id=$1", team_id)
    if not slug:
        raise HTTPException(404, "team not found")
    raw, prefix, kh = new_api_key(slug)
    row = await db.fetchrow(
        "INSERT INTO api_keys (team_id, key_hash, prefix, label, rpm) VALUES ($1,$2,$3,$4,$5) RETURNING id, created_at",
        team_id, kh, prefix, str(body.get("label") or "default"), body.get("rpm"),
    )
    await redisx.bump_auth_epoch()
    return {"api_key": raw, "key_id": str(row["id"]), "prefix": prefix}


@app.get("/api/teams/{team_id}/keys")
async def list_keys(team_id: str):
    rows = await db.fetch(
        "SELECT id, prefix, label, rpm, created_at, revoked_at FROM api_keys WHERE team_id=$1 ORDER BY created_at",
        team_id)
    return {"keys": [{**dict(r), "id": str(r["id"])} for r in rows]}


@app.delete("/api/keys/{key_id}")
async def revoke_key(key_id: str, x_admin_token: str | None = Header(default=None)):
    require_admin(x_admin_token)
    await db.execute("UPDATE api_keys SET revoked_at=now() WHERE id=$1", key_id)
    await redisx.bump_auth_epoch()
    return {"revoked": key_id}


@app.get("/api/teams/{team_id}/usage")
async def team_usage(team_id: str):
    rows = await db.fetch(
        """SELECT day, requests, prompt_tokens, completion_tokens, cost_inr FROM usage_daily
           WHERE team_id=$1 ORDER BY day DESC LIMIT 30""", team_id)
    return {"usage": [{**dict(r), "day": str(r["day"]), "cost_inr": float(r["cost_inr"])} for r in rows]}


@app.post("/api/teams/{team_id}/routing")
async def set_routing(team_id: str, request: Request, x_admin_token: str | None = Header(default=None)):
    require_admin(x_admin_token)
    body = await request.json()
    alias = str(body.get("alias") or "auto")
    policy = str(body.get("policy") or "cheapest")
    if policy not in ("cheapest", "fastest", "best_quality"):
        raise HTTPException(400, "policy must be cheapest|fastest|best_quality")
    await db.execute(
        """INSERT INTO routing_rules (team_id, alias, policy, candidates) VALUES ($1,$2,$3,$4)
           ON CONFLICT (team_id, alias) DO UPDATE SET policy=EXCLUDED.policy,
             candidates=EXCLUDED.candidates, updated_at=now()""",
        team_id, alias, policy, body.get("candidates") or [])
    await redisx.client().delete(f"tomato:routes:{team_id}")
    return {"ok": True}


# ---------------------------------------------------------------- observability
@app.get("/api/metrics/summary")
async def metrics_summary(hours: int = Query(default=24, ge=1, le=720)):
    row = await db.fetchrow(
        """SELECT count(*) AS requests,
                  COALESCE(percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms),0) AS p50,
                  COALESCE(percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms),0) AS p95,
                  COALESCE(percentile_cont(0.99) WITHIN GROUP (ORDER BY latency_ms),0) AS p99,
                  COALESCE(avg(CASE WHEN status_code >= 400 THEN 1.0 ELSE 0 END),0) AS error_rate,
                  COALESCE(sum(cost_inr),0) AS spend_inr,
                  COALESCE(sum(total_tokens),0) AS tokens,
                  COALESCE(avg(CASE WHEN cache_hit THEN 1.0 ELSE 0 END),0) AS cache_hit_rate,
                  COALESCE(sum(CASE WHEN fallback_count > 0 THEN 1 ELSE 0 END),0) AS fallbacks
           FROM traces WHERE ts > now() - ($1 || ' hours')::interval""", str(hours))
    by_team = await db.fetch(
        """SELECT COALESCE(team_slug,'unknown') AS team, count(*) AS requests,
                  COALESCE(sum(cost_inr),0) AS spend_inr,
                  COALESCE(sum(total_tokens),0) AS tokens,
                  COALESCE(percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms),0) AS p95
           FROM traces WHERE ts > now() - ($1 || ' hours')::interval
           GROUP BY 1 ORDER BY spend_inr DESC""", str(hours))
    by_provider = await db.fetch(
        """SELECT COALESCE(provider,'none') AS provider, count(*) AS requests,
                  COALESCE(sum(cost_inr),0) AS spend_inr,
                  COALESCE(avg(CASE WHEN status_code >= 400 THEN 1.0 ELSE 0 END),0) AS error_rate
           FROM traces WHERE ts > now() - ($1 || ' hours')::interval GROUP BY 1""", str(hours))
    return {
        "window_hours": hours,
        "requests": int(row["requests"]),
        "latency_ms": {"p50": round(float(row["p50"]), 1), "p95": round(float(row["p95"]), 1),
                       "p99": round(float(row["p99"]), 1)},
        "error_rate": round(float(row["error_rate"]), 4),
        "spend_inr": round(float(row["spend_inr"]), 4),
        "tokens": int(row["tokens"]),
        "cache_hit_rate": round(float(row["cache_hit_rate"]), 4),
        "fallbacks": int(row["fallbacks"]),
        "by_team": [{**dict(r), "spend_inr": round(float(r["spend_inr"]), 4),
                     "p95": round(float(r["p95"]), 1)} for r in by_team],
        "by_provider": [{**dict(r), "spend_inr": round(float(r["spend_inr"]), 4),
                         "error_rate": round(float(r["error_rate"]), 4)} for r in by_provider],
    }


@app.get("/api/metrics/timeseries")
async def metrics_timeseries(hours: int = Query(default=24, ge=1, le=720), bucket: str = "hour"):
    rows = await db.fetch(
        f"""SELECT date_trunc('{bucket}', ts) AS bucket, count(*) AS requests,
                   COALESCE(percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms),0) AS p95,
                   COALESCE(sum(cost_inr),0) AS spend_inr,
                   COALESCE(avg(CASE WHEN status_code >= 400 THEN 1.0 ELSE 0 END),0) AS error_rate
            FROM traces WHERE ts > now() - ($1 || ' hours')::interval
            GROUP BY 1 ORDER BY 1""", str(hours))
    return {"series": [{"bucket": r["bucket"].isoformat(), "requests": int(r["requests"]),
                        "p95": round(float(r["p95"]), 1), "spend_inr": round(float(r["spend_inr"]), 4),
                        "error_rate": round(float(r["error_rate"]), 4)} for r in rows]}


@app.get("/api/traces")
async def list_traces(limit: int = Query(default=50, ge=1, le=500), team: str | None = None,
                      errors_only: bool = False):
    q = "SELECT * FROM traces WHERE 1=1"
    args: list[Any] = []
    if team:
        args.append(team)
        q += f" AND team_slug = ${len(args)}"
    if errors_only:
        q += " AND status_code >= 400"
    args.append(limit)
    rows = await db.fetch(q + f" ORDER BY ts DESC LIMIT ${len(args)}", *args)
    out = []
    for r in rows:
        d = dict(r)
        d["id"] = str(d["id"])
        d["ts"] = d["ts"].isoformat()
        d["cost_inr"] = float(d["cost_inr"] or 0)
        d["team_id"] = str(d["team_id"]) if d["team_id"] else None
        d["key_id"] = str(d["key_id"]) if d["key_id"] else None
        out.append(d)
    return {"traces": out}


@app.get("/api/models")
async def list_all_models(refresh: bool = False):
    """Every model this deployment can route to: seed catalog + live provider discovery."""
    from tomato import discovery
    # A cold control-plane process starts with an empty registry: hydrate from the shared
    # Redis cache first, and only go to the providers when even that is empty.
    await discovery.hydrate()
    if refresh or not discovery.discovered():
        await discovery.refresh_all(force=refresh)
    models = discovery.all_models()
    return {
        "count": len(models),
        "routable": sum(1 for m in models if m.supports_tools),
        "providers": sorted({m.provider for m in models}),
        "errors": discovery.last_errors(),
        "models": [
            {"id": m.model, "provider": m.provider, "key": m.key, "context": m.context,
             "cost_in_inr_per_1k": m.cost_in_inr, "cost_out_inr_per_1k": m.cost_out_inr,
             "quality": m.quality, "supports_tools": m.supports_tools,
             "price_source": m.price_source}
            for m in sorted(models, key=lambda x: (x.provider, x.model))
        ],
    }


@app.get("/api/providers")
async def provider_health():
    out = []
    lat = await providers.latencies()
    for p in settings.providers():
        st = await providers.breaker_status(p.name)
        out.append({
            "name": p.name, "adapter": p.adapter, "breaker": st,
            "latency_ewma_ms": round(lat.get(p.name, 0.0), 1),
            "models": [{"model": m.model, "cost_in_inr_per_1k": m.cost_in_inr,
                        "cost_out_inr_per_1k": m.cost_out_inr, "quality": m.quality,
                        "latency_ewma_ms": round(lat.get(m.key, 0.0), 1)} for m in p.models],
        })
    configured = {p.name for p in settings.providers()}
    out.append({"name": "_unconfigured",
                "missing": [n for n in PROVIDER_CATALOG if n not in configured and n != "mock"]})
    return {"providers": out}


@app.get("/api/cache/stats")
async def cache_stats():
    rows = await db.fetch(
        """SELECT COALESCE(team_id::text,'none') AS team_id, count(*) AS entries,
                  sum(hits) AS hits, min(created_at) AS oldest
           FROM semantic_cache WHERE expires_at > now() GROUP BY 1""")
    return {"cache": [{**dict(r), "hits": int(r["hits"] or 0)} for r in rows]}


# ---------------------------------------------------------------- prompt registry
@app.get("/api/prompts")
async def list_prompts():
    rows = await db.fetch(
        """SELECT p.id, p.slug, p.created_at,
                  (SELECT count(*) FROM prompt_versions v WHERE v.prompt_id=p.id) AS versions,
                  (SELECT v.version FROM prompt_versions v WHERE v.prompt_id=p.id AND v.status='active') AS active_version
           FROM prompt_registry p ORDER BY p.slug""")
    return {"prompts": [{**dict(r), "id": str(r["id"])} for r in rows]}


@app.post("/api/prompts")
async def create_prompt(request: Request, x_admin_token: str | None = Header(default=None)):
    require_admin(x_admin_token)
    body = await request.json()
    slug = slugify(str(body.get("slug") or body.get("name") or "prompt"))
    row = await db.fetchrow(
        """INSERT INTO prompt_registry (slug, team_id) VALUES ($1,$2)
           ON CONFLICT (slug) DO UPDATE SET slug=EXCLUDED.slug RETURNING id, slug""",
        slug, body.get("team_id"))
    v = await db.fetchrow(
        """INSERT INTO prompt_versions (prompt_id, version, template, variables, model_config, status, notes)
           VALUES ($1, COALESCE((SELECT max(version)+1 FROM prompt_versions WHERE prompt_id=$1),1),
                   $2,$3,$4,$5,$6) RETURNING id, version""",
        row["id"], str(body.get("template") or ""), body.get("variables") or [],
        body.get("model_config") or {}, str(body.get("status") or "draft"), body.get("notes"))
    return {"prompt_id": str(row["id"]), "slug": row["slug"], "version_id": str(v["id"]),
            "version": v["version"]}


@app.post("/api/prompts/{prompt_id}/versions")
async def add_version(prompt_id: str, request: Request, x_admin_token: str | None = Header(default=None)):
    require_admin(x_admin_token)
    body = await request.json()
    row = await db.fetchrow(
        """INSERT INTO prompt_versions (prompt_id, version, template, variables, model_config, status, notes)
           VALUES ($1, COALESCE((SELECT max(version)+1 FROM prompt_versions WHERE prompt_id=$1),1),
                   $2,$3,$4,$5,$6) RETURNING id, version""",
        prompt_id, str(body.get("template") or ""), body.get("variables") or [],
        body.get("model_config") or {}, str(body.get("status") or "candidate"), body.get("notes"))
    return {"version_id": str(row["id"]), "version": row["version"]}


@app.get("/api/prompts/{slug}/versions")
async def prompt_versions(slug: str):
    rows = await db.fetch(
        """SELECT v.* FROM prompt_versions v JOIN prompt_registry p ON p.id=v.prompt_id
           WHERE p.slug=$1 ORDER BY v.version DESC""", slug)
    return {"versions": [{**dict(r), "id": str(r["id"]), "prompt_id": str(r["prompt_id"])} for r in rows]}


@app.get("/api/prompts/{slug}/active")
async def active_prompt(slug: str):
    row = await db.fetchrow(
        """SELECT v.id, v.version, v.template, v.variables, v.model_config
           FROM prompt_versions v JOIN prompt_registry p ON p.id=v.prompt_id
           WHERE p.slug=$1 AND v.status='active'""", slug)
    if not row:
        raise HTTPException(404, f"no active version for prompt '{slug}'")
    return {"slug": slug, "version": row["version"], "version_id": str(row["id"]),
            "template": row["template"], "variables": row["variables"],
            "model_config": row["model_config"]}


@app.post("/api/prompts/{prompt_id}/promote/{version_id}")
async def promote(prompt_id: str, version_id: str, x_admin_token: str | None = Header(default=None)):
    """Promote a version without a deploy: one transaction flips the active pointer."""
    require_admin(x_admin_token)
    async with db.pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "UPDATE prompt_versions SET status='archived' WHERE prompt_id=$1 AND status='active'", prompt_id)
            row = await conn.fetchrow(
                "UPDATE prompt_versions SET status='active' WHERE id=$1 AND prompt_id=$2 RETURNING version",
                version_id, prompt_id)
    if not row:
        raise HTTPException(404, "version not found for this prompt")
    return {"promoted": str(version_id), "version": row["version"], "prompt_id": prompt_id}


# ---------------------------------------------------------------- eval datasets + runs
@app.get("/api/datasets")
async def list_datasets():
    rows = await db.fetch("SELECT id, slug, description, jsonb_array_length(rows) AS rows FROM eval_datasets ORDER BY slug")
    return {"datasets": [{**dict(r), "id": str(r["id"])} for r in rows]}


@app.post("/api/datasets")
async def create_dataset(request: Request, x_admin_token: str | None = Header(default=None)):
    require_admin(x_admin_token)
    body = await request.json()
    slug = slugify(str(body.get("slug") or body.get("name") or "dataset"))
    rows = body.get("rows") or []
    row = await db.fetchrow(
        """INSERT INTO eval_datasets (slug, description, rows) VALUES ($1,$2,$3)
           ON CONFLICT (slug) DO UPDATE SET description=EXCLUDED.description, rows=EXCLUDED.rows
           RETURNING id, slug""",
        slug, str(body.get("description") or ""), rows)
    return {"dataset_id": str(row["id"]), "slug": row["slug"], "rows": len(rows)}


@app.post("/api/evals")
async def create_eval_run(request: Request, x_admin_token: str | None = Header(default=None)):
    require_admin(x_admin_token)
    body = await request.json()
    prompt_id = body.get("prompt_id")
    dataset_id = body.get("dataset_id")
    if not prompt_id or not dataset_id:
        raise HTTPException(400, "prompt_id and dataset_id are required")
    cfg = {
        "versions": body.get("versions") or [],
        "models": body.get("models") or [],
        "scorer": body.get("scorer") or "contains",
        "limit": int(body.get("limit") or 0),
    }
    row = await db.fetchrow(
        "INSERT INTO eval_runs (prompt_id, dataset_id, config, status) VALUES ($1,$2,$3,'queued') RETURNING id",
        prompt_id, dataset_id, cfg)
    await redisx.client().lpush("tomato:eval:queue", str(row["id"]))
    return {"run_id": str(row["id"]), "status": "queued"}


@app.get("/api/evals")
async def list_eval_runs(limit: int = 20):
    rows = await db.fetch(
        """SELECT r.id, r.status, r.config, r.metrics, r.created_at, r.finished_at,
                  p.slug AS prompt_slug, d.slug AS dataset_slug
           FROM eval_runs r LEFT JOIN prompt_registry p ON p.id=r.prompt_id
           JOIN eval_datasets d ON d.id=r.dataset_id ORDER BY r.created_at DESC LIMIT $1""", limit)
    return {"runs": [{**dict(r), "id": str(r["id"]), "created_at": r["created_at"].isoformat(),
                      "finished_at": r["finished_at"].isoformat() if r["finished_at"] else None}
                     for r in rows]}


@app.get("/api/evals/{run_id}")
async def get_eval_run(run_id: str):
    run = await db.fetchrow("SELECT * FROM eval_runs WHERE id=$1", run_id)
    if not run:
        raise HTTPException(404, "run not found")
    results = await db.fetch(
        "SELECT * FROM eval_results WHERE run_id=$1 ORDER BY version_label, model, row_index", run_id)
    d = dict(run)
    d["id"] = str(d["id"])
    d["created_at"] = d["created_at"].isoformat()
    d["started_at"] = d["started_at"].isoformat() if d["started_at"] else None
    d["finished_at"] = d["finished_at"].isoformat() if d["finished_at"] else None
    return {"run": d, "results": [{**dict(r), "cost_inr": float(r["cost_inr"])} for r in results]}


# ---------------------------------------------------------------- shadow report
@app.get("/api/shadow/report")
async def shadow_report(limit: int = 100):
    rows = await db.fetch(
        """SELECT * FROM traces WHERE shadow IS NOT NULL AND ts > now() - interval '7 days'
           ORDER BY ts DESC LIMIT $1""", limit)
    pairs: dict[str, dict] = {}
    samples = []
    for r in rows:
        sh = r["shadow"] or {}
        key = f"{sh.get('primary_model')}->{sh.get('shadow_model')}"
        agg = pairs.setdefault(key, {"pair": key, "n": 0, "shadow_latency_ms": 0.0,
                                     "primary_latency_ms": 0.0, "shadow_cost_inr": 0.0,
                                     "primary_cost_inr": 0.0, "similarity": 0.0, "shadow_errors": 0})
        agg["n"] += 1
        agg["shadow_latency_ms"] += float(sh.get("latency_ms") or 0)
        agg["primary_latency_ms"] += float(r["latency_ms"] or 0)
        agg["shadow_cost_inr"] += float(sh.get("cost_inr") or 0)
        agg["primary_cost_inr"] += float(r["cost_inr"] or 0)
        agg["similarity"] += float(sh.get("similarity") or 0)
        if sh.get("error"):
            agg["shadow_errors"] += 1
        if len(samples) < 10:
            samples.append({"ts": r["ts"].isoformat(), "request_id": r["request_id"], **sh})
    report = []
    for agg in pairs.values():
        n = max(1, agg["n"])
        report.append({
            "pair": agg["pair"], "n": agg["n"],
            "primary_latency_ms": round(agg["primary_latency_ms"] / n, 1),
            "shadow_latency_ms": round(agg["shadow_latency_ms"] / n, 1),
            "primary_cost_inr": round(agg["primary_cost_inr"], 6),
            "shadow_cost_inr": round(agg["shadow_cost_inr"], 6),
            "avg_similarity": round(agg["similarity"] / n, 3),
            "shadow_errors": agg["shadow_errors"],
        })
    return {"report": report, "samples": samples}


# ---------------------------------------------------------------- admin UI
@app.get("/", response_class=HTMLResponse)
@app.get("/admin", response_class=HTMLResponse)
async def admin_ui():
    return HTMLResponse((ADMIN_DIR / "index.html").read_text())


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=settings.control_port, log_level="info")
