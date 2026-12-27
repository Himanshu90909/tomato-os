"""Routing policies + the fallback engine.

Policy decides the *order* of candidates, the executor walks that order and only stops when
a provider actually produces something. Three policies, exactly as the brief asks:

  cheapest      - blended INR/1k price, then quality as tie-break
  fastest       - live EWMA latency from the gateway's own calls, then price
  best_quality  - eval-derived score when we have one, else the catalog prior

Capability filtering happens before ordering: a request that carries tools never gets
routed to a model that cannot call tools.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from . import db, discovery, providers, redisx
from .config import ModelSpec, ProviderSpec, settings
from .models import Attempt, TeamConfig
from .pricing import estimate_tokens, messages_text

POLICIES = ("cheapest", "fastest", "best_quality")


@dataclass
class RoutePlan:
    policy: str
    requested: str
    alias: str | None
    candidates: list[ModelSpec] = field(default_factory=list)

    @property
    def model_target(self) -> str:
        return f"{self.candidates[0].key}" if self.candidates else self.requested


@dataclass
class RunResult:
    data: dict
    spec: ModelSpec
    attempts: list[Attempt]
    fallback_from: str | None = None
    provider_name: str = ""


def blended_cost(m: ModelSpec) -> float:
    return m.cost_in_inr * 0.75 + m.cost_out_inr * 0.25


_Q_CACHE: dict[str, Any] = {"at": 0.0, "data": {}}
_RULES_CACHE: dict[str, tuple[float, dict]] = {}


async def quality_scores() -> dict[str, float]:
    """Eval-run scores (per provider/model) override the static catalog priors."""
    if _Q_CACHE["data"] and time.time() - _Q_CACHE["at"] < 10:
        return _Q_CACHE["data"]
    rc = redisx.client()
    try:
        raw = await rc.hgetall("tomato:quality")
    except Exception:
        raw = {}
    out = {}
    for k, v in (raw or {}).items():
        try:
            out[k] = float(v)
        except ValueError:
            continue
    _Q_CACHE.update({"at": time.time(), "data": out})
    return out


async def _known_reasoners() -> set[str]:
    try:
        raw = await redisx.client().smembers("tomato:reasoners")
        return {r.decode() if isinstance(r, bytes) else str(r) for r in raw}
    except Exception:
        return set()


async def _team_rules(team: TeamConfig) -> dict[str, dict]:
    hit = _RULES_CACHE.get(team.team_id)
    if hit and hit[0] > time.time():
        return hit[1]
    rc = redisx.client()
    key = f"tomato:routes:{team.team_id}"
    try:
        raw = await rc.get(key)
        if raw:
            parsed = json.loads(raw)
            _RULES_CACHE[team.team_id] = (time.time() + 5, parsed)
            return parsed
    except Exception:
        pass
    rules: dict[str, dict] = {}
    try:
        rows = await db.fetch("SELECT alias, policy, candidates FROM routing_rules WHERE team_id=$1", team.team_id)
        for r in rows:
            rules[r["alias"]] = {"policy": r["policy"], "candidates": r["candidates"]}
    except Exception:
        pass
    try:
        await rc.set(key, json.dumps(rules), ex=30)
    except Exception:
        pass
    _RULES_CACHE[team.team_id] = (time.time() + 5, rules)
    return rules


def _capable(m: ModelSpec, needs_tools: bool, needs_stream: bool, prompt_tokens: int) -> bool:
    if needs_tools and not m.supports_tools:
        return False
    if needs_stream and not m.supports_stream:
        return False
    if prompt_tokens and prompt_tokens > m.context:
        return False
    return True


async def resolve(team: TeamConfig, requested: str | None, body: dict, *,
                  stream: bool = False) -> RoutePlan:
    requested = (requested or "auto").strip()
    models = discovery.routable() or settings.model_specs()
    needs_tools = bool(body.get("tools"))
    prompt_tokens = estimate_tokens(messages_text(body.get("messages") or []))

    rules = await _team_rules(team)
    policy = team.routing_policy if team.routing_policy in POLICIES else "cheapest"
    explicit: ModelSpec | None = None
    alias: str | None = None

    rule = rules.get(requested)
    if rule:
        alias = requested
        policy = rule.get("policy") or policy
        chain: list[ModelSpec] = []
        for ref in rule.get("candidates") or []:
            prov, _, model = str(ref).partition("/")
            spec = settings.find_model(prov, model) or discovery.find(prov, model)
            if spec:
                chain.append(spec)
        if chain:
            chain = [m for m in chain if _capable(m, needs_tools, stream, prompt_tokens)] or chain
            return RoutePlan(policy=policy, requested=requested, alias=alias, candidates=chain)

    if requested not in ("auto", "", "default"):
        explicit = settings.resolve_any_model(requested) or discovery.find_any(requested)
        if explicit is None and "/" in requested:
            prov, _, model = requested.partition("/")
            explicit = settings.find_model(prov, model) or discovery.find(prov, model)

    pool = [m for m in models if _capable(m, needs_tools, stream, prompt_tokens)] or models
    # A reasoning model spends the caller's max_tokens on thinking and can return an empty
    # answer. Keep them available, but never first in line for an `auto` request.
    if requested in ("auto", "", "default"):
        known = await _known_reasoners()
        plain = [m for m in pool
                 if not getattr(m, "reasoning", False) and m.key not in known]
        if plain:
            pool = plain + [m for m in pool if getattr(m, "reasoning", False)]
    lat = await providers.latencies()
    q = await quality_scores()

    def sort_key(m: ModelSpec):
        if policy == "fastest":
            return (lat.get(m.key, 900.0), blended_cost(m))
        if policy == "best_quality":
            return (-q.get(m.key, m.quality), blended_cost(m))
        return (blended_cost(m), -q.get(m.key, m.quality))

    pool.sort(key=sort_key)
    if explicit is not None:
        if not _capable(explicit, needs_tools, stream, prompt_tokens):
            # requested model cannot do the job -> policy order, but keep it out of the chain
            pool = [m for m in pool if m.key != explicit.key]
        else:
            pool = [explicit] + [m for m in pool if m.key != explicit.key]
    return RoutePlan(policy=policy, requested=requested, alias=alias, candidates=pool)


def _spec_for(m: ModelSpec) -> ProviderSpec:
    spec = settings.provider(m.provider)
    if spec is None:
        raise providers.ProviderError(m.provider, "provider not configured in this deployment",
                                      status=503, code="provider_unavailable")
    return spec


async def run_nonstream(plan: RoutePlan, body: dict, chaos: set[str]) -> RunResult:
    attempts: list[Attempt] = []
    fallback_from: str | None = None
    last_error: providers.ProviderError | None = None
    for m in plan.candidates:
        spec = _spec_for(m)
        allowed, state = await providers.breaker_allow(spec.name)
        if not allowed:
            attempts.append(Attempt(spec.name, m.model, "breaker_open", f"circuit open ({state})"))
            continue
        t0 = time.perf_counter()
        try:
            data = await providers.chat(spec, m, body, stream=False, chaos=chaos)
            if spec.name not in chaos or settings.chaos_affects_breaker:
                await providers.breaker_success(spec.name)
            attempts.append(Attempt(spec.name, m.model, "ok", latency_ms=int((time.perf_counter() - t0) * 1000)))
            if attempts and any(a.status != "ok" for a in attempts[:-1]) and fallback_from is None:
                first_bad = next(a for a in attempts if a.status != "ok")
                fallback_from = f"{first_bad.provider}/{first_bad.model}"
            return RunResult(data=data, spec=m, attempts=attempts,
                             fallback_from=fallback_from, provider_name=spec.name)
        except providers.ProviderError as exc:
            attempts.append(Attempt(spec.name, m.model,
                                    "timeout" if exc.code == "timeout" else "error",
                                    exc.message, int((time.perf_counter() - t0) * 1000), exc.retry_after))
            # a model quirk is not a provider outage: do not count it against the breaker
            if exc.code != "reasoning_only" and (spec.name not in chaos or settings.chaos_affects_breaker):
                await providers.breaker_failure(spec.name, exc.message)
            last_error = exc
            continue
    if last_error:
        last_error.attempts = attempts  # type: ignore[attr-defined]
        raise last_error
    err = providers.ProviderError("router", "no provider available", status=503,
                                  code="no_provider_available")
    err.attempts = attempts  # type: ignore[attr-defined]
    raise err


async def run_stream(plan: RoutePlan, body: dict, chaos: set[str]) -> AsyncIterator[tuple[str, Any]]:
    """Yields ("start", (spec, model, attempts)) then ("data", bytes). Raises on total failure."""
    attempts: list[Attempt] = []
    fallback_from: str | None = None
    last_error: providers.ProviderError | None = None
    for m in plan.candidates:
        spec = _spec_for(m)
        allowed, state = await providers.breaker_allow(spec.name)
        if not allowed:
            attempts.append(Attempt(spec.name, m.model, "breaker_open", f"circuit open ({state})"))
            continue
        t0 = time.perf_counter()
        emitted = False
        try:
            stream_body = dict(body)
            stream_body["__outcome"] = providers.StreamOutcome()
            gen = providers.stream_chat(spec, m, stream_body, chaos=chaos)
            first = await gen.__anext__()
            emitted = True
            bad_before = [a for a in attempts if a.status != "ok"]
            if bad_before and fallback_from is None:
                fallback_from = f"{bad_before[0].provider}/{bad_before[0].model}"
            attempts.append(Attempt(spec.name, m.model, "ok",
                                    latency_ms=int((time.perf_counter() - t0) * 1000)))
            yield ("start", (spec, m, attempts, fallback_from, stream_body))
            yield ("data", first)
            async for chunk in gen:
                yield ("data", chunk)
            if spec.name not in chaos or settings.chaos_affects_breaker:
                await providers.breaker_success(spec.name)
            return
        except providers.ProviderError as exc:
            attempts.append(Attempt(spec.name, m.model,
                                    "timeout" if exc.code == "timeout" else "error", exc.message,
                                    int((time.perf_counter() - t0) * 1000), exc.retry_after))
            if spec.name not in chaos or settings.chaos_affects_breaker:
                await providers.breaker_failure(spec.name, exc.message)
            last_error = exc
            if emitted:
                raise
            continue
    if last_error:
        last_error.attempts = attempts  # type: ignore[attr-defined]
        raise last_error
    err = providers.ProviderError("router", "no provider available", status=503,
                                  code="no_provider_available")
    err.attempts = attempts  # type: ignore[attr-defined]
    raise err
