"""Live model discovery.

The catalog in `config.py` is a hand-checked seed: a handful of models per provider with
pricing we can defend. Real deployments need every model the provider actually serves, and
that list changes without a redeploy. This module asks each keyed provider for its own
`GET /models`, classifies what comes back, and keeps the result in memory + Redis.

Rules:
  * Only chat-capable models are routed. Embedding, rerank, clip, guard, translate and
    video-detector endpoints are listed but marked `routable=False`.
  * A discovered model with no published price in our catalog gets an ESTIMATED price and
    `price_source="estimated_default"`. Nothing here ever claims a discovered price is
    the provider's list price.
  * Discovery never fails a request: any error leaves the seed catalog in place.
"""
from __future__ import annotations

import json
import logging
import time

import httpx

from . import redisx
from .config import ModelSpec, ProviderSpec, settings

log = logging.getLogger("tomato.discovery")

CACHE_KEY = "tomato:models:discovered"
MEM_TTL = 300.0
REDIS_TTL = 3600

# ids that are clearly not chat completions endpoints
_NON_CHAT = (
    "embed", "embedding", "rerank", "nvclip", "clip", "guard", "safety", "translate",
    "detector", "moderation", "tts", "whisper", "audio", "transcribe", "riva",
    "starcoder", "nv-embedqa", "gliner", "cosmos", "nemoretriever", "ising",
)

# default price used only when the catalog has no entry for a discovered model
DEFAULT_IN = 0.25    # INR per 1k prompt tokens
DEFAULT_OUT = 1.00   # INR per 1k completion tokens

_REG: dict[str, list[ModelSpec]] = {"models": [], "at": 0.0}
_LAST_ERROR: dict[str, str] = {}


_REASONING = ("reasoning", "thinking", "think", "-r1", "r1-", "reasoner", "o1", "o3", "o4")


def _is_reasoning(model_id: str) -> bool:
    low = model_id.lower()
    return any(tok in low for tok in _REASONING)


def _is_chat(model_id: str) -> bool:
    low = model_id.lower()
    return not any(tok in low for tok in _NON_CHAT)


def _seed_price(provider: str, model_id: str) -> tuple[float, float, str]:
    spec = settings.find_model(provider, model_id)
    if spec is not None:
        return spec.cost_in_inr, spec.cost_out_inr, spec.price_source
    return DEFAULT_IN, DEFAULT_OUT, "estimated_default"


def _to_spec(provider: str, model_id: str) -> ModelSpec:
    cost_in, cost_out, source = _seed_price(provider, model_id)
    chat = _is_chat(model_id)
    return ModelSpec(
        provider=provider,
        model=model_id,
        cost_in_inr=cost_in,
        cost_out_inr=cost_out,
        quality=0.75 if chat else 0.0,
        context=128_000,
        supports_tools=chat,
        supports_stream=chat,
        price_source=source,
        notes="" if source != "estimated_default" else "discovered from the provider; price is our estimate",
        reasoning=_is_reasoning(model_id),
    )


async def _fetch(spec: ProviderSpec) -> list[str]:
    from .providers import _api_key           # local import: avoid a cycle

    key = _api_key(spec)
    headers = {"Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.get(f"{spec.base_url.rstrip('/')}/models", headers=headers)
        r.raise_for_status()
        data = r.json()
    return [str(m.get("id")) for m in (data.get("data") or []) if m.get("id")]


async def refresh_all(*, force: bool = False) -> dict:
    """Ask every keyed provider for its model list. Never raises."""
    now = time.time()
    if not force and _REG["models"] and now - _REG["at"] < MEM_TTL:
        return {"cached": True, "models": len(_REG["models"])}

    found: list[ModelSpec] = []
    per_provider: dict[str, int] = {}
    for spec in settings.providers():
        if spec.adapter == "mock":
            continue
        try:
            ids = await _fetch(spec)
        except Exception as exc:              # provider down, bad key, HTML error page...
            _LAST_ERROR[spec.name] = str(exc)[:200]
            log.warning("model discovery failed for %s: %s", spec.name, exc)
            continue
        _LAST_ERROR.pop(spec.name, None)
        for mid in ids:
            found.append(_to_spec(spec.name, mid))
        per_provider[spec.name] = len(ids)

    if found:
        _REG["models"] = found
        _REG["at"] = now
        try:
            rc = redisx.client()
            await rc.set(CACHE_KEY, json.dumps([m.__dict__ for m in found]), ex=REDIS_TTL)
        except Exception:
            pass
    return {"cached": False, "models": len(found), "providers": per_provider, "errors": dict(_LAST_ERROR)}


async def hydrate() -> None:
    """Warm the registry from Redis at startup so a cold process still serves /v1/models."""
    if _REG["models"]:
        return
    try:
        rc = redisx.client()
        raw = await rc.get(CACHE_KEY)
        if raw:
            _REG["models"] = [ModelSpec(**m) for m in json.loads(raw)]
            _REG["at"] = time.time()
    except Exception:
        pass


def discovered() -> list[ModelSpec]:
    return list(_REG["models"])


def all_models() -> list[ModelSpec]:
    """Seed catalog + everything discovered, deduped by provider/model."""
    out: dict[str, ModelSpec] = {}
    for m in settings.model_specs():
        out[m.key] = m
    for m in _REG["models"]:
        out.setdefault(m.key, m)
    return list(out.values())


def routable() -> list[ModelSpec]:
    return [m for m in all_models() if m.supports_tools]


def find(provider: str, model: str) -> ModelSpec | None:
    for m in _REG["models"]:
        if m.provider == provider and m.model == model:
            return m
    return None


def find_any(model: str) -> ModelSpec | None:
    for m in _REG["models"]:
        if m.model == model:
            return m
    return None


def last_errors() -> dict[str, str]:
    return dict(_LAST_ERROR)
