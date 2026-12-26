"""Tomato AI Platform - gateway (data plane).

Hot path: auth -> rate limit -> budget -> guardrails -> cache -> route -> provider -> account.
Everything after `account` (trace pipeline, shadow traffic, cache writes) is off the hot path.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import orjson
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from tomato import (cache, db, discovery, guardrails, limits, orgcreds, pii, pricing,
                    providers, redisx, router, tracing)
from tomato.config import settings
from tomato.models import Attempt, TeamConfig, TraceRecord
from tomato.security import authenticate

logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("tomato.gateway")

START_TS = time.time()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.init_pool(min_size=4, max_size=50)
    tracing.start()
    await discovery.hydrate()
    asyncio.create_task(discovery.refresh_all())        # never blocks startup, never raises
    log.info("gateway up | providers=%s | eval_hooks=%s",
             [p.name for p in settings.providers()], settings.eval_hooks)
    yield
    await tracing.stop()
    await providers.close_http()
    await db.close_pool()
    await redisx.close()


app = FastAPI(title="Tomato Gateway", version="1.0.0", lifespan=lifespan)


# --------------------------------------------------------------------------- helpers
def err(status: int, message: str, code: str, err_type: str = "invalid_request_error",
        param: str | None = None, extra: dict | None = None) -> JSONResponse:
    body: dict[str, Any] = {"error": {"message": message, "type": err_type, "code": code, "param": param}}
    if extra:
        body["error"].update(extra)
    return JSONResponse(status_code=status, content=body)


def bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    return authorization[7:].strip() if authorization.lower().startswith("bearer ") else authorization.strip()


def parse_chaos(header_value: str | None) -> set[str]:
    """`X-Tomato-Chaos: fail-provider=gemini` (comma separated / repeated)."""
    out: set[str] = set()
    if not header_value:
        return out
    for part in header_value.split(","):
        part = part.strip()
        if not part:
            continue
        key, _, value = part.partition("=")
        if key.strip().lower() in ("fail-provider", "fail_provider"):
            for name in value.split("+"):
                if name.strip():
                    out.add(name.strip())
    return out


def sse(obj: dict | str) -> bytes:
    if isinstance(obj, str):
        return f"data: {obj}\n\n".encode()
    return b"data: " + orjson.dumps(obj) + b"\n\n"


def completion_from_cache(hit: cache.CacheHit, request_id: str, model_requested: str) -> dict:
    data = dict(hit.response)
    data["id"] = f"chatcmpl-{request_id}"
    data["object"] = "chat.completion"
    data["created"] = int(time.time())
    data["model"] = hit.model_used
    data["tomato"] = {
        "cache": "semantic" if not hit.exact else "exact",
        "similarity": round(hit.similarity, 4),
        "provider": hit.provider,
    }
    return data


# --------------------------------------------------------------------------- routes
@app.get("/healthz")
async def healthz():
    return {"status": "ok", "service": "gateway", "uptime_s": round(time.time() - START_TS, 1)}


@app.get("/readyz")
async def readyz():
    pg = await db.fetchval("SELECT 1")
    rd = await redisx.healthy()
    return {"postgres": bool(pg), "redis": rd,
            "providers": [p.name for p in settings.providers()],
            "traces": tracing.stats()}


@app.get("/v1/models")
async def list_models():
    now = int(time.time())
    data = []
    for m in discovery.all_models():
        data.append({
            "id": m.model, "object": "model", "created": now, "owned_by": m.provider,
            "tomato": {"provider": m.provider, "cost_in_inr_per_1k": m.cost_in_inr,
                       "cost_out_inr_per_1k": m.cost_out_inr, "quality": m.quality,
                       "supports_tools": m.supports_tools, "context": m.context,
                       "routable": m.supports_tools, "price_source": m.price_source},
        })
    return {"object": "list", "data": data}


@app.get("/v1/providers")
async def list_providers():
    out = []
    for p in settings.providers():
        discovered_models = [m.model for m in discovery.discovered() if m.provider == p.name]
        out.append({"name": p.name, "adapter": p.adapter,
                    "models": sorted({m.model for m in p.models} | set(discovered_models)),
                    "seed_models": [m.model for m in p.models],
                    "discovered": len(discovered_models),
                    "breaker": await providers.breaker_status(p.name)})
    return {"providers": out}


@app.post("/v1/chat/completions")
async def chat_completions(request: Request,
                           authorization: str | None = Header(default=None),
                           x_tomato_chaos: str | None = Header(default=None)):
    request_id = uuid.uuid4().hex
    started = time.perf_counter()
    raw = await request.body()
    try:
        body = orjson.loads(raw or b"{}")
    except Exception:
        return err(400, "request body must be valid JSON", "invalid_json")

    if not isinstance(body, dict) or not body.get("messages"):
        return err(400, "'messages' is required", "missing_messages", param="messages")

    # ---- auth
    key_ctx = await authenticate(bearer(authorization))
    if key_ctx is None:
        return err(401, "Invalid or missing API key. Pass 'Authorization: Bearer tk_...'.",
                   "invalid_api_key", "authentication_error")
    team = key_ctx.team
    # per-org provider credentials (encrypted at rest) override platform env keys for this request only
    try:
        providers.ORG_CREDS.set(await orgcreds.load(team.org_id))
    except Exception:
        providers.ORG_CREDS.set({})      # DB hiccup must not take the gateway down: fall back to platform keys
    chaos = parse_chaos(x_tomato_chaos)
    stream = bool(body.get("stream"))
    model_requested = str(body.get("model") or "auto")

    # ---- rate limit + budget hold, one atomic Redis script (see limits.reserve)
    projected = pricing.estimate_tokens(pricing.messages_text(body["messages"]))
    projected_inr = round(projected / 1000.0 * pricing.worst_case_inr_per_1k(), 6)
    gate = await limits.reserve(key_ctx.key_id, key_ctx.rpm, team, request_id, projected, projected_inr)
    reserved = bool(gate.get("reserved"))
    remaining = gate["remaining"]
    if not gate["rpm_ok"]:
        retry_after = gate["retry_after"]
        resp = err(429, f"Rate limit exceeded for this key ({key_ctx.rpm} RPM). Retry in {retry_after}s.",
                   "rate_limit_exceeded", "rate_limit_error",
                   extra={"retry_after": retry_after})
        resp.headers["Retry-After"] = str(int(max(1, round(retry_after))))
        resp.headers["X-Tomato-Request-Id"] = request_id
        await _trace_simple(request_id, started, team, key_ctx.key_id, model_requested,
                            429, "rate_limit_exceeded", stream)
        return resp
    if not gate["budget_ok"]:
        budget = gate["budget"]
        resp = err(429, "Team budget exhausted. Top up the budget or wait for the monthly reset.",
                   "budget_exhausted", "rate_limit_error", extra={"budget": budget})
        resp.headers["X-Tomato-Request-Id"] = request_id
        await _trace_simple(request_id, started, team, key_ctx.key_id, model_requested,
                            429, "budget_exhausted", stream, guardrail={"budget": budget})
        return resp

    # ---- guardrails: blocked topics
    hit = guardrails.check_blocked_topics(body["messages"], team.blocked_topics)
    if hit:
        resp = err(403, f"Request blocked by team policy '{hit['policy']}'.",
                   "blocked_topic", "policy_violation", extra={"policy": hit["policy"]})
        resp.headers["X-Tomato-Request-Id"] = request_id
        await _trace_simple(request_id, started, team, key_ctx.key_id, model_requested,
                            403, "blocked_topic", stream, guardrail={"blocked_topic": hit})
        if reserved:
            await limits.release(team, request_id)
        return resp

    # ---- guardrails: PII redaction before anything leaves the gateway
    guardrail_meta: dict[str, Any] = {}
    reversible = bool((body.get("tomato") or {}).get("reversible_redaction"))
    if team.pii_redaction:
        redacted, findings, mapping = pii.redact_messages(body["messages"], reversible=reversible)
        if findings:
            body["messages"] = redacted
            guardrail_meta["pii"] = findings
            if reversible:
                guardrail_meta["pii_reversible"] = True
                request.state.pii_mapping = mapping
    if (body.get("metadata") or {}).get("tomato_redact") is not None:
        pass

    temperature = float(body.get("temperature") or 0.0)
    schema, schema_name = guardrails.extract_schema(body.get("response_format"))

    # ---- routing plan
    try:
        plan = await router.resolve(team, model_requested, body, stream=stream)
    except providers.ProviderError as exc:
        resp = err(503, exc.message, exc.code, "server_error")
        await _trace_simple(request_id, started, team, key_ctx.key_id, model_requested,
                            503, exc.code, stream)
        await limits.reconcile(team, request_id, 0, 0.0)      # provider never called: drop the hold
        return resp

    if not plan.candidates:
        resp = err(503, "No provider can serve this request in this deployment.",
                   "no_provider_available", "server_error")
        await _trace_simple(request_id, started, team, key_ctx.key_id, model_requested,
                            503, "no_provider_available", stream)
        await limits.reconcile(team, request_id, 0, 0.0)
        return resp

    # ---- semantic cache lookup (exact hash first, then embeddings)
    cache_enabled = team.cache_enabled and cache.cacheable(temperature, body["messages"], body.get("response_format"))
    embedder = (body.get("tomato") or {}).get("cache_embedder", team.metadata.get("cache_embedder", "local"))
    scope = None
    prompt_text = pricing.messages_text(body["messages"])
    if cache_enabled:
        scope = cache.scope_id(plan.model_target, plan.policy, body.get("tools"),
                               body.get("response_format"), temperature,
                               next((m["content"] for m in body["messages"] if m.get("role") == "system"
                                     and isinstance(m.get("content"), str)), ""), embedder)
        hit_cached = await cache.lookup(team.team_id, scope, prompt_text, team.cache_threshold, embedder)
        if hit_cached:
            data = completion_from_cache(hit_cached, request_id, model_requested)
            trace = TraceRecord(
                request_id=request_id, ts=time.time(), team_id=team.team_id, team_slug=team.slug,
                key_id=key_ctx.key_id, model_requested=model_requested,
                model_used=hit_cached.model_used, provider=hit_cached.provider,
                route_policy=plan.policy, status_code=200,
                latency_ms=int((time.perf_counter() - started) * 1000),
                cache_hit=True, guardrail={**guardrail_meta, "cache_similarity": round(hit_cached.similarity, 4)},
                stream=stream,
            )
            tracing.emit(trace)
            headers = _headers(request_id, hit_cached.provider, hit_cached.model_used,
                               "hit" if hit_cached.exact else f"semantic:{hit_cached.similarity:.3f}", 0.0, 0)
            if stream:
                return StreamingResponse(_cached_stream(data), media_type="text/event-stream", headers=headers)
            return JSONResponse(content=data, headers=headers)

    if stream:
        return StreamingResponse(
            _stream_response(request, request_id, started, team, key_ctx.key_id, plan, body,
                             chaos, guardrail_meta, scope, cache_enabled, model_requested, remaining,
                             embedder),
            media_type="text/event-stream",
            headers=_headers(request_id, "pending", "pending", "miss", 0.0, 0),
        )

    # ---- non-streaming execution with fallback
    try:
        result = await router.run_nonstream(plan, body, chaos)
    except providers.ProviderError as exc:
        status = exc.status if exc.status in (400, 401, 403, 404, 429, 500, 502, 503) else 503
        resp = err(status, f"All providers failed. Last error: {exc.message}", exc.code, "server_error")
        resp.headers["X-Tomato-Request-Id"] = request_id
        await _trace_simple(request_id, started, team, key_ctx.key_id, model_requested,
                            status, exc.code, stream, guardrail=guardrail_meta,
                            attempts=getattr(exc, "attempts", []))
        await limits.reconcile(team, request_id, 0, 0.0)
        return resp

    data = result.data
    model_spec = result.spec

    # ---- JSON-schema validation + single repair retry
    schema_meta: dict[str, Any] = {}
    if schema is not None:
        content = (data.get("choices", [{}])[0].get("message") or {}).get("content") or ""
        ok, verr, _parsed = guardrails.validate_json(content, schema)
        if not ok:
            schema_meta = {"schema_valid": False, "repair_attempted": True, "first_error": verr}
            repair_body = dict(body)
            repair_body["messages"] = guardrails.repair_messages(body["messages"], content, verr or "", schema)
            repair_body["temperature"] = 0.0
            try:
                repaired = await router.run_nonstream(plan, repair_body, chaos)
                new_content = (repaired.data.get("choices", [{}])[0].get("message") or {}).get("content") or ""
                ok2, verr2, _ = guardrails.validate_json(new_content, schema)
                # account for both calls
                _add_usage(data, repaired.data)
                if ok2:
                    data = repaired.data
                    schema_meta = {"schema_valid": True, "repair_attempted": True, "repaired": True}
                else:
                    schema_meta.update({"schema_valid": False, "repair_failed": verr2})
            except providers.ProviderError as exc:
                schema_meta.update({"schema_valid": False, "repair_failed": exc.message})
        else:
            schema_meta = {"schema_valid": True, "repair_attempted": False}
        guardrail_meta.update(schema_meta)

    # ---- optional reversible PII restore in the answer
    if guardrail_meta.get("pii_reversible"):
        mapping = getattr(request.state, "pii_mapping", {})
        for ch in data.get("choices", []):
            msg = ch.get("message") or {}
            if isinstance(msg.get("content"), str):
                msg["content"] = pii.restore(msg["content"], mapping)

    usage = data.get("usage") or {}
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    total_tokens = int(usage.get("total_tokens") or prompt_tokens + completion_tokens)
    cost = pricing.cost_inr(model_spec, prompt_tokens, completion_tokens)
    tool_calls = sum(len(ch.get("message", {}).get("tool_calls") or []) for ch in data.get("choices", []))
    finish = (data.get("choices") or [{}])[0].get("finish_reason")

    asyncio.create_task(limits.reconcile(team, request_id, total_tokens, cost))  # hold -> usage

    # ---- cache write (deterministic answers only)
    if cache_enabled and scope and tool_calls == 0 and finish in ("stop", None) and not schema_meta.get("repair_attempted"):
        asyncio.create_task(cache.store(team.team_id, scope, prompt_text, data, model_spec.model,
                                        result.provider_name, team.cache_ttl_seconds, embedder))

    latency_ms = int((time.perf_counter() - started) * 1000)
    trace = TraceRecord(
        request_id=request_id, ts=time.time(), team_id=team.team_id, team_slug=team.slug,
        key_id=key_ctx.key_id, model_requested=model_requested, model_used=model_spec.model,
        provider=result.provider_name, route_policy=plan.policy, status_code=200,
        latency_ms=latency_ms, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
        total_tokens=total_tokens, cost_inr=cost, fallback_count=max(0, len(result.attempts) - 1),
        fallback_from=result.fallback_from, attempts=result.attempts, guardrail=guardrail_meta,
        stream=False, tool_calls=tool_calls,
    )
    tracing.emit(trace)

    # ---- shadow traffic (off the hot path)
    if team.shadow_model:
        asyncio.create_task(tracing.enqueue_shadow({
            "request_id": request_id, "team_id": team.team_id, "shadow_model": team.shadow_model,
            "primary_model": model_spec.key, "messages": body["messages"],
            "temperature": temperature, "tools": body.get("tools"),
            "primary_output": (data.get("choices") or [{}])[0].get("message", {}).get("content"),
            "primary_latency_ms": latency_ms, "primary_cost_inr": cost,
        }))

    data["tomato"] = {
        "request_id": request_id, "provider": result.provider_name, "model": model_spec.model,
        "route_policy": plan.policy, "cache": "miss", "cost_inr": cost,
        "tokens": total_tokens, "fallback": result.fallback_from,
        "guardrails": guardrail_meta,
    }
    return JSONResponse(content=data, headers=_headers(
        request_id, result.provider_name, model_spec.model, "miss", cost, len(result.attempts) - 1))


# --------------------------------------------------------------------------- streaming path
async def _stream_response(request: Request, request_id: str, started: float, team: TeamConfig,
                           key_id: str, plan: router.RoutePlan, body: dict, chaos: set[str],
                           guardrail_meta: dict, scope: str | None, cache_enabled: bool,
                           model_requested: str, remaining: int,
                           embedder: str = "local") -> AsyncIterator[bytes]:
    state: dict[str, Any] = {"first_token_ms": None, "spec": None, "provider": None,
                             "outcome": None, "attempts": [], "fallback_from": None}
    collected: list[str] = []
    try:
        async for kind, payload in router.run_stream(plan, body, chaos):
            if kind == "start":
                spec, model, attempts, fallback_from, stream_body = payload
                state.update({"spec": model, "provider": spec.name, "outcome": stream_body["__outcome"],
                              "attempts": attempts, "fallback_from": fallback_from})
                state["first_token_ms"] = int((time.perf_counter() - started) * 1000)
            else:
                if state["outcome"] is not None and state["outcome"].content_parts:
                    collected = state["outcome"].content_parts
                yield payload
    except providers.ProviderError as exc:
        yield sse({"error": {"message": f"provider failed mid-stream: {exc.message}", "code": exc.code,
                             "type": "server_error"}, "tomato": {"request_id": request_id}})
        yield sse("[DONE]")
        await _trace_simple(request_id, started, team, key_id, model_requested,
                            exc.status or 502, exc.code, True, guardrail=guardrail_meta,
                            attempts=state["attempts"])
        await limits.reconcile(team, request_id, 0, 0.0)
        return
    except asyncio.CancelledError:
        await _trace_simple(request_id, started, team, key_id, model_requested, 499,
                            "client_disconnected", True, guardrail=guardrail_meta,
                            attempts=state["attempts"])
        await limits.reconcile(team, request_id, 0, 0.0)
        raise

    outcome = state["outcome"]
    spec = state["spec"]
    usage = (outcome.usage if outcome else {}) or {}
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    total_tokens = int(usage.get("total_tokens") or prompt_tokens + completion_tokens)
    cost = pricing.cost_inr(spec, prompt_tokens, completion_tokens)
    asyncio.create_task(limits.reconcile(team, request_id, total_tokens, cost))

    latency_ms = int((time.perf_counter() - started) * 1000)
    trace = TraceRecord(
        request_id=request_id, ts=time.time(), team_id=team.team_id, team_slug=team.slug,
        key_id=key_id, model_requested=model_requested, model_used=spec.model if spec else None,
        provider=state["provider"], route_policy=plan.policy, status_code=200,
        latency_ms=latency_ms, ttft_ms=state["first_token_ms"], prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens, total_tokens=total_tokens, cost_inr=cost,
        fallback_count=max(0, len(state["attempts"]) - 1), fallback_from=state["fallback_from"],
        attempts=state["attempts"], guardrail=guardrail_meta, stream=True,
        tool_calls=outcome.tool_calls if outcome else 0,
    )
    tracing.emit(trace)

    if (cache_enabled and scope and outcome and outcome.tool_calls == 0
            and (outcome.finish_reason or "stop") == "stop" and collected):
        response_obj = {
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "".join(collected)},
                         "finish_reason": "stop"}],
            "usage": usage,
        }
        asyncio.create_task(cache.store(team.team_id, scope, pricing.messages_text(body["messages"]),
                                        response_obj, spec.model, state["provider"],
                                        team.cache_ttl_seconds, embedder))
    if team.shadow_model and collected:
        asyncio.create_task(tracing.enqueue_shadow({
            "request_id": request_id, "team_id": team.team_id, "shadow_model": team.shadow_model,
            "primary_model": spec.key if spec else None, "messages": body["messages"],
            "temperature": float(body.get("temperature") or 0.0), "tools": body.get("tools"),
            "primary_output": "".join(collected), "primary_latency_ms": latency_ms,
            "primary_cost_inr": cost,
        }))


async def _cached_stream(data: dict) -> AsyncIterator[bytes]:
    content = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    cid = data.get("id", "chatcmpl-cache")
    model = data.get("model", "cached")
    for word in content.split(" "):
        chunk = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
                 "model": model, "choices": [{"index": 0, "delta": {"content": word + " "},
                                              "finish_reason": None}]}
        yield sse(chunk)
    final = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": model,
             "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
             "usage": data.get("usage") or {}, "tomato": data.get("tomato")}
    yield sse(final)
    yield sse("[DONE]")


# --------------------------------------------------------------------------- misc
def _headers(request_id: str, provider: str, model: str, cache_state: str, cost: float,
             fallback: int) -> dict[str, str]:
    return {
        "X-Tomato-Request-Id": request_id,
        "X-Tomato-Provider": provider,
        "X-Tomato-Model": model,
        "X-Tomato-Cache": cache_state,
        "X-Tomato-Cost-Inr": f"{cost:.6f}",
        "X-Tomato-Fallback": str(max(0, fallback)),
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    }


def _add_usage(target: dict, extra: dict) -> None:
    a = target.get("usage") or {}
    b = extra.get("usage") or {}
    pt = int(a.get("prompt_tokens") or 0) + int(b.get("prompt_tokens") or 0)
    ct = int(a.get("completion_tokens") or 0) + int(b.get("completion_tokens") or 0)
    target["usage"] = {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct}


async def _trace_simple(request_id: str, started: float, team: TeamConfig, key_id: str,
                        model_requested: str, status: int, error_code: str, stream: bool,
                        guardrail: dict | None = None, attempts: list[Attempt] | None = None) -> None:
    tracing.emit(TraceRecord(
        request_id=request_id, ts=time.time(), team_id=team.team_id, team_slug=team.slug,
        key_id=key_id, model_requested=model_requested, route_policy=team.routing_policy,
        status_code=status, error_code=error_code,
        latency_ms=int((time.perf_counter() - started) * 1000),
        guardrail=guardrail or {}, stream=stream, attempts=attempts or [],
    ))


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=settings.gateway_port, log_level=settings.log_level.lower())
