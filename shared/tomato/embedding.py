"""Embeddings for the semantic cache.

Two embedders:
  * `gemini`  - real provider embeddings (gemini-embedding-001, 768 dims), cached in Redis.
                A cold embedding costs ~300-400 ms, so the lookup runs under a hard time
                budget and fails open: a cache miss must never become a slow request.
  * `local`   - deterministic hashed character n-grams, ~0.2 ms, zero dependency. Used as
                the instant tier, for offline tests, and as the fallback when the provider
                embedding does not return inside the budget.
Both are L2-normalised, so cosine similarity == dot product.
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import time

import httpx
import numpy as np

from . import redisx

GEMINI_MODEL = "gemini-embedding-001"
GEMINI_DIMS = 768
LOCAL_DIMS = 512
EMBED_BUDGET_S = float(os.getenv("CACHE_EMBED_BUDGET_SECONDS", "0.25"))

_local_cache: dict[str, tuple[float, np.ndarray]] = {}
_client: httpx.AsyncClient | None = None


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=4.0))
    return _client


def normalise_text(text: str) -> str:
    t = (text or "").lower()
    t = re.sub(r"\s+", " ", t)
    return t.strip()


def _hash_tokens(text: str, dims: int = LOCAL_DIMS) -> np.ndarray:
    vec = np.zeros(dims, dtype=np.float32)
    norm = normalise_text(text)
    if not norm:
        return vec
    words = re.findall(r"[\w\u0900-\u097F]+", norm)
    grams: list[str] = []
    grams.extend(words)
    grams.extend(" ".join(words[i:i + 2]) for i in range(len(words) - 1))
    for g in grams:
        h = hashlib.blake2b(g.encode(), digest_size=8).digest()
        idx = int.from_bytes(h[:4], "little") % dims
        sign = 1.0 if h[4] % 2 == 0 else -1.0
        vec[idx] += sign
    n = float(np.linalg.norm(vec))
    return vec / n if n else vec


def local_embed(text: str) -> np.ndarray:
    return _hash_tokens(text)


async def cached_embedding(text: str) -> np.ndarray | None:
    """Return a previously computed provider embedding, or None. Never calls the provider."""
    norm = normalise_text(text)
    if not norm:
        return None
    key = "tomato:emb:" + hashlib.sha256(norm.encode()).hexdigest()
    mem = _local_cache.get(key)
    if mem and mem[0] > time.time() and mem[2] == "gemini":
        return mem[1]
    try:
        raw = await redisx.client().get(key)
        if raw:
            vec = np.frombuffer(bytes.fromhex(raw), dtype=np.float32).copy()
            _local_cache[key] = (time.time() + 3600, vec, "gemini")  # type: ignore[assignment]
            return vec
    except Exception:
        pass
    return None


async def embed(text: str, prefer: str = "gemini") -> tuple[np.ndarray, str]:
    """returns (vector, embedder_name)"""
    norm = normalise_text(text)
    if not norm:
        return _hash_tokens(norm), "local"

    key = "tomato:emb:" + hashlib.sha256(norm.encode()).hexdigest()
    mem = _local_cache.get(key)
    if mem and mem[0] > time.time():
        return mem[1], mem[2]  # type: ignore[return-value]

    rc = redisx.client()
    try:
        cached = await rc.get(key)
        if cached:
            vec = np.frombuffer(bytes.fromhex(cached), dtype=np.float32).copy()
            _local_cache[key] = (time.time() + 3600, vec, "gemini")  # type: ignore[assignment]
            return vec, "gemini"
    except Exception:
        pass

    api_key = os.getenv("GEMINI_API_KEY")
    if prefer == "gemini" and api_key:
        try:
            t0 = time.perf_counter()
            r = await _http().post(
                "https://generativelanguage.googleapis.com/v1beta/openai/embeddings",
                headers={"Authorization": f"Bearer {api_key}"},
                json={"model": GEMINI_MODEL, "input": [norm[:6000]], "dimensions": GEMINI_DIMS},
                timeout=EMBED_BUDGET_S,
            )
            if r.status_code == 200:
                vec = np.asarray(r.json()["data"][0]["embedding"], dtype=np.float32)
                n = float(np.linalg.norm(vec))
                if n:
                    vec = vec / n
                _local_cache[key] = (time.time() + 3600, vec, "gemini")  # type: ignore[assignment]
                try:
                    await rc.set(key, vec.tobytes().hex(), ex=7 * 24 * 3600)
                except Exception:
                    pass
                _ = time.perf_counter() - t0
                return vec, "gemini"
        except Exception:
            pass  # budget exceeded or provider down -> instant local tier

    vec = _hash_tokens(norm)
    _local_cache[key] = (time.time() + 60, vec, "local")  # type: ignore[assignment]
    return vec, "local"


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    if a.size != b.size:
        return 0.0
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    return float(np.dot(a, b) / denom) if denom else 0.0
