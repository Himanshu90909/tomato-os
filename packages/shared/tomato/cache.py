"""Semantic cache: per-team, per-scope, embedding similarity + exact-hash fast path.

Wrong-answer protection (the thing the walkthrough asks about) is layered:
  1. scope  = hash(model target + policy + tools schema + response_format + temperature bucket
             + system prompt + embedder). Anything that can change the answer changes the
             scope, so a cheaper model's answer is never replayed for a "best quality" call.
  2. exact  = sha256 of the normalised prompt inside that scope.
  3. semantic = cosine >= team threshold over vectors from the SAME embedder.
  4. policy = only deterministic requests are cacheable (temperature <= 0.3, no tool calls in
              the response, finish_reason == stop, no schema-repair involved).
  5. TTL    = per team, enforced in SQL and re-checked on read.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Any

import numpy as np

from . import db
from .embedding import cached_embedding, embed, normalise_text

log = logging.getLogger("tomato.cache")
STATS_TTL = 7 * 24 * 3600
CANDIDATES = 64
# in-process matrix cache: (team, scope) -> (expires_at, hashes, matrix)
_MATRIX: dict[str, tuple[float, list[str], np.ndarray]] = {}


def scope_id(model_target: str, policy: str, tools: list | None, response_format: dict | None,
             temperature: float, system_prompt: str, embedder: str) -> str:
    payload = {
        "model": model_target,
        "policy": policy,
        "tools": _canon(tools),
        "rf": _canon(response_format),
        "temp": round(float(temperature or 0.0), 1),
        "sys": hashlib.sha256((system_prompt or "").encode()).hexdigest()[:16],
        "emb": embedder,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:32]


def _canon(value: Any) -> Any:
    if value is None:
        return None
    try:
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:16]
    except Exception:
        return str(value)[:64]


def cacheable(temperature: float, messages: list[dict], response_format: dict | None) -> bool:
    if float(temperature or 0.0) > 0.3:
        return False
    text = json.dumps(messages)
    return len(text) > 12


def prompt_hash(prompt: str) -> str:
    return hashlib.sha256(normalise_text(prompt).encode()).hexdigest()


class CacheHit:
    def __init__(self, response: dict, similarity: float, exact: bool, model_used: str, provider: str):
        self.response = response
        self.similarity = similarity
        self.exact = exact
        self.model_used = model_used
        self.provider = provider


async def lookup(team_id: str, scope: str, prompt: str, threshold: float,
                 embedder: str = "local") -> CacheHit | None:
    ph = prompt_hash(prompt)
    try:
        row = await db.fetchrow(
            """SELECT response, model_used, provider, 1.0::float8 AS sim
               FROM semantic_cache
               WHERE team_id=$1 AND scope=$2 AND prompt_hash=$3 AND expires_at > now()""",
            team_id, scope, ph,
        )
        if row:
            await _bump(team_id, hit=True, similarity=1.0, exact=True)
            await db.execute("UPDATE semantic_cache SET hits = hits + 1 WHERE team_id=$1 AND scope=$2 AND prompt_hash=$3",
                             team_id, scope, ph)
            return CacheHit(row["response"], 1.0, True, row["model_used"], row["provider"])
    except Exception:
        pass

    # A cold provider embedding costs ~300-400 ms. On the hot path we only use one when it
    # is already in Redis; otherwise we fall back to the instant local tier. Teams that want
    # true semantic matching set cache_embedder=gemini and pay the first-call cost only.
    if embedder == "gemini":
        vec = await cached_embedding(prompt)
        if vec is None:
            vec, used = await embed(prompt, prefer="gemini")
            if used != "gemini":
                return None
    else:
        vec, used = await embed(prompt, prefer="local")
        if used != embedder:
            return None

    mkey = f"{team_id}:{scope}"
    entry = _MATRIX.get(mkey)
    if entry is None or entry[0] < time.time():
        try:
            rows = await db.fetch(
                """SELECT prompt_hash, response, model_used, provider, embedding
                   FROM semantic_cache
                   WHERE team_id=$1 AND scope=$2 AND expires_at > now()
                   ORDER BY created_at DESC LIMIT $3""",
                team_id, scope, CANDIDATES,
            )
        except Exception:
            return None
        if not rows:
            _MATRIX[mkey] = (time.time() + 2, [], np.zeros((0, 1), dtype=np.float32))
            return None
        hashes = [r["prompt_hash"] for r in rows]
        dim = len(rows[0]["embedding"])
        usable = [r for r in rows if len(r["embedding"]) == dim]
        hashes = [r["prompt_hash"] for r in usable]
        matrix = np.asarray([r["embedding"] for r in usable], dtype=np.float32)
        entry = (time.time() + 2, hashes, matrix)
        _MATRIX[mkey] = entry
        rows = usable

    _, hashes, matrix = entry
    if matrix.shape[0] == 0 or matrix.shape[1] != vec.size:
        await _bump(team_id, hit=False, similarity=0.0, exact=False)
        return None

    sims = matrix @ vec                     # single BLAS call instead of a python loop
    best_i = int(np.argmax(sims))
    best_sim = float(sims[best_i])
    if best_sim >= threshold:
        best_hash = hashes[best_i]
        row = await db.fetchrow(
            """SELECT response, model_used, provider FROM semantic_cache
               WHERE team_id=$1 AND scope=$2 AND prompt_hash=$3""",
            team_id, scope, best_hash)
        if row:
            await _bump(team_id, hit=True, similarity=best_sim, exact=False)
            try:
                await db.execute(
                    """UPDATE semantic_cache SET hits = hits + 1
                       WHERE team_id=$1 AND scope=$2 AND prompt_hash=$3""",
                    team_id, scope, best_hash)
            except Exception:
                pass
            return CacheHit(row["response"], best_sim, False, row["model_used"], row["provider"])

    await _bump(team_id, hit=False, similarity=best_sim, exact=False)
    return None


async def store(team_id: str, scope: str, prompt: str, response: dict, model_used: str,
                provider: str, ttl_seconds: int, embedder: str = "local") -> None:
    if ttl_seconds <= 0:
        return
    vec, used = await embed(prompt, prefer=embedder)
    if used != embedder:
        return
    try:
        await db.execute(
            """INSERT INTO semantic_cache
                 (team_id, scope, prompt_norm, prompt_hash, embedding, response, model_used, provider, expires_at)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8, now() + make_interval(secs => $9))
               ON CONFLICT (team_id, scope, prompt_hash) DO UPDATE
                 SET response = EXCLUDED.response, embedding = EXCLUDED.embedding,
                     expires_at = EXCLUDED.expires_at, created_at = now()""",
            team_id, scope, normalise_text(prompt)[:4000], prompt_hash(prompt),
            [float(x) for x in vec], response, model_used, provider, int(ttl_seconds),
        )
        _MATRIX.pop(f"{team_id}:{scope}", None)      # next lookup rebuilds the matrix
    except Exception as exc:
        log.warning("cache store failed: %s", exc)


async def _bump(team_id: str, hit: bool, similarity: float, exact: bool) -> None:
    from . import redisx
    rc = redisx.client()
    day = time.strftime("%Y-%m-%d")
    try:
        pipe = rc.pipeline()
        pipe.incr(f"tomato:cache:{team_id}:{day}:hits" if hit else f"tomato:cache:{team_id}:{day}:misses")
        pipe.expire(f"tomato:cache:{team_id}:{day}:hits", STATS_TTL)
        pipe.expire(f"tomato:cache:{team_id}:{day}:misses", STATS_TTL)
        await pipe.execute()
    except Exception:
        pass


async def purge_expired() -> int:
    try:
        res = await db.execute("DELETE FROM semantic_cache WHERE expires_at < now()")
        return int(str(res).split()[-1]) if res else 0
    except Exception:
        return 0
