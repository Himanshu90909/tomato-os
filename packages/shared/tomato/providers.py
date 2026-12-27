"""Provider adapters: OpenAI-compatible, Anthropic, and a deterministic mock.

Everything the resilience story needs lives here:
  * per-provider circuit breaker in Redis (shared by every gateway replica)
  * retries with exponential backoff + jitter, honouring Retry-After
  * request-scoped chaos injection (X-Tomato-Chaos) that never poisons global state
  * streaming normalised to OpenAI SSE chunks, with provider-reported usage captured
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import os
import random
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

import httpx

from . import redisx
from .config import ModelSpec, ProviderSpec, settings

RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}
MOCK_INSTANT = os.getenv("TOMATO_MOCK_INSTANT", "0") == "1"


class ProviderError(Exception):
    def __init__(self, provider: str, message: str, status: int | None = None,
                 code: str = "provider_error", retryable: bool = True,
                 retry_after: float | None = None):
        super().__init__(f"{provider}: {message}")
        self.provider = provider
        self.message = message
        self.status = status
        self.code = code
        self.retryable = retryable
        self.retry_after = retry_after


@dataclass
class StreamOutcome:
    usage: dict[str, int] = field(default_factory=dict)
    finish_reason: str | None = None
    tool_calls: int = 0
    content_parts: list[str] = field(default_factory=list)
    error: ProviderError | None = None
    first_token_at: float | None = None
    completed: bool = False


_client: httpx.AsyncClient | None = None


def http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.provider_max_attempts * 45 + 5, connect=10.0),
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=80),
        )
    return _client


async def close_http() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


# --------------------------------------------------------------------------- breaker
def _cb_key(provider: str) -> str:
    return f"tomato:cb:{provider}"


async def breaker_status(provider: str) -> dict[str, Any]:
    rc = redisx.client()
    try:
        raw = await rc.hgetall(_cb_key(provider))
    except Exception:
        return {"state": "closed", "failures": 0, "cooldown_left": 0.0}
    state = raw.get("state", "closed")
    opened_at = float(raw.get("opened_at", 0) or 0)
    left = 0.0
    if state == "open":
        left = max(0.0, settings.breaker_cooldown - (time.time() - opened_at))
    return {
        "state": state,
        "failures": int(float(raw.get("failures", 0) or 0)),
        "cooldown_left": round(left, 2),
    }


async def breaker_allow(provider: str) -> tuple[bool, str]:
    """(allowed, state) - half-open admits a single probe."""
    rc = redisx.client()
    st = await breaker_status(provider)
    if st["state"] == "closed":
        return True, "closed"
    if st["state"] == "open":
        if st["cooldown_left"] <= 0:
            try:
                await rc.hset(_cb_key(provider), mapping={"state": "half_open", "probe": "1"})
            except Exception:
                pass
            return True, "half_open"
        return False, "open"
    # half_open: exactly one in-flight probe at a time
    try:
        got = await rc.hsetnx(_cb_key(provider), "probe_active", "1")
        if not got:
            return False, "half_open"
        await rc.expire(_cb_key(provider), 120)
        return True, "half_open"
    except Exception:
        return True, "half_open"


async def breaker_success(provider: str) -> None:
    rc = redisx.client()
    try:
        await rc.delete(_cb_key(provider))
    except Exception:
        pass


async def breaker_failure(provider: str, reason: str) -> None:
    rc = redisx.client()
    key = _cb_key(provider)
    try:
        n = int(await rc.hincrby(key, "failures", 1))
        await rc.hset(key, mapping={"last_error": reason[:200]})
        await rc.expire(key, settings.breaker_window)
        st = (await rc.hgetall(key)).get("state", "closed")
        if st == "half_open" or n >= settings.breaker_threshold:
            await rc.hset(key, mapping={"state": "open", "opened_at": str(time.time())})
            await rc.hdel(key, "probe_active")
            await rc.expire(key, max(settings.breaker_cooldown * 4, 300))
    except Exception:
        pass


# --------------------------------------------------------------------------- latency EWMA
async def record_latency(provider: str, model: str, ms: float) -> None:
    rc = redisx.client()
    try:
        key = f"tomato:lat:{provider}/{model}"
        prev = await rc.get(key)
        ewma = ms if prev is None else 0.7 * float(prev) + 0.3 * ms
        await rc.set(key, ewma, ex=3600)
    except Exception:
        pass


_LAT_CACHE: dict[str, Any] = {"at": 0.0, "data": {}}


async def latencies() -> dict[str, float]:
    """EWMA per provider/model, refreshed at most every 3 s (SCAN is not a hot-path op)."""
    if _LAT_CACHE["data"] and time.time() - _LAT_CACHE["at"] < 3:
        return _LAT_CACHE["data"]
    rc = redisx.client()
    out: dict[str, float] = {}
    try:
        keys = [k async for k in rc.scan_iter("tomato:lat:*", count=200)]
        if keys:
            vals = await rc.mget(keys)
            for k, v in zip(keys, vals):
                if v:
                    out[k.replace("tomato:lat:", "")] = float(v)
    except Exception:
        pass
    _LAT_CACHE.update({"at": time.time(), "data": out})
    return out


# --------------------------------------------------------------------------- adapters
# Per-request, per-org provider credentials (provider name -> OrgCredential). Set by the gateway after auth,
# via tomato.orgcreds. A ContextVar so concurrent requests from different orgs can never see each other's keys.
ORG_CREDS: "contextvars.ContextVar[dict[str, Any]]" = contextvars.ContextVar("tomato_org_creds", default={})


def _org_cred(spec: ProviderSpec):
    return ORG_CREDS.get().get(spec.name)


def _base_url(spec: ProviderSpec) -> str:
    c = _org_cred(spec)
    return (c.base_url if c and c.base_url else spec.base_url).rstrip("/")


def _api_key(spec: ProviderSpec) -> str | None:
    c = _org_cred(spec)
    if c:
        return c.api_key
    try:
        from .config import settings
        return settings.key_for(spec)
    except Exception:
        return os.getenv(spec.api_key_env) if spec.api_key_env else None


def _headers(spec: ProviderSpec) -> dict[str, str]:
    key = _api_key(spec)
    h = {"Content-Type": "application/json", "Accept": "application/json"}
    if key:
        h["Authorization"] = f"Bearer {key}"
    return h


def _openai_payload(model: ModelSpec, body: dict, stream: bool) -> dict:
    allowed = {
        "messages", "temperature", "top_p", "stop", "max_tokens", "max_completion_tokens",
        "presence_penalty", "frequency_penalty", "seed", "user", "tools", "tool_choice",
        "response_format", "parallel_tool_calls", "logit_bias",
    }
    payload = {k: v for k, v in body.items() if k in allowed and v is not None}
    payload["model"] = model.model
    payload["stream"] = stream
    if stream:
        payload["stream_options"] = {"include_usage": True}
    return payload


def _anthropic_payload(model: ModelSpec, body: dict, stream: bool) -> dict:
    msgs = body.get("messages") or []
    system_parts: list[str] = []
    converted: list[dict] = []
    for m in msgs:
        role = m.get("role")
        content = m.get("content")
        if role == "system":
            system_parts.append(content if isinstance(content, str) else json.dumps(content))
            continue
        if role == "tool":
            converted.append({
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": m.get("tool_call_id"),
                             "content": content if isinstance(content, str) else json.dumps(content)}],
            })
            continue
        if role == "assistant" and m.get("tool_calls"):
            blocks: list[dict] = []
            if content:
                blocks.append({"type": "text", "text": content})
            for tc in m["tool_calls"]:
                fn = tc.get("function", {})
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except Exception:
                    args = {}
                blocks.append({"type": "tool_use", "id": tc.get("id"), "name": fn.get("name"), "input": args})
            converted.append({"role": "assistant", "content": blocks})
            continue
        converted.append({"role": role, "content": content})

    payload: dict[str, Any] = {
        "model": model.model,
        "messages": converted,
        "max_tokens": body.get("max_tokens") or body.get("max_completion_tokens") or 1024,
        "stream": stream,
    }
    if system_parts:
        payload["system"] = "\n\n".join(system_parts)
    for k_src, k_dst in (("temperature", "temperature"), ("top_p", "top_p"), ("stop", "stop_sequences")):
        if body.get(k_src) is not None:
            payload[k_dst] = body[k_src] if k_src != "stop" else ([body[k_src]] if isinstance(body[k_src], str) else body[k_src])
    if body.get("tools"):
        payload["tools"] = [
            {"name": t["function"]["name"], "description": t["function"].get("description", ""),
             "input_schema": t["function"].get("parameters") or {"type": "object", "properties": {}}}
            for t in body["tools"] if t.get("type") == "function"
        ]
        tc = body.get("tool_choice")
        if tc == "auto":
            payload["tool_choice"] = {"type": "auto"}
        elif tc == "required":
            payload["tool_choice"] = {"type": "any"}
        elif isinstance(tc, dict) and tc.get("function"):
            payload["tool_choice"] = {"type": "tool", "name": tc["function"]["name"]}
    return payload


async def _note_reasoner(spec: ProviderSpec, model: ModelSpec) -> None:
    """A model that answered with reasoning-only output is a bad default for `auto`.

    Recorded in Redis with a TTL so the router stops picking it first, and it ages out on
    its own if the provider changes behaviour.
    """
    try:
        from . import redisx
        await redisx.client().sadd("tomato:reasoners", f"{spec.name}/{model.model}")
        await redisx.client().expire("tomato:reasoners", 7 * 24 * 3600)
    except Exception:
        pass


def _rescue_reasoning(data: dict) -> dict:
    """Some reasoning models return content=null with the text in reasoning_content.

    Returning a null answer to an OpenAI-compatible client is a bug, not a feature: we move
    the text into `content` and flag it, so the caller can tell it was reasoning output.
    """
    try:
        for choice in data.get("choices") or []:
            msg = choice.get("message") or {}
            if msg.get("content") in (None, "") and msg.get("reasoning_content"):
                msg["content"] = msg["reasoning_content"]
                data["tomato_reasoning_rescued"] = True
                choice = (data.get("choices") or [{}])[0]
                if choice.get("finish_reason") == "length":
                    data["tomato_reasoning_only"] = True
    except Exception:
        pass
    return data


def _anthropic_to_openai(data: dict, model: ModelSpec) -> dict:
    text_parts: list[str] = []
    tool_calls: list[dict] = []
    for block in data.get("content", []):
        if block.get("type") == "text":
            text_parts.append(block.get("text", ""))
        elif block.get("type") == "tool_use":
            tool_calls.append({
                "id": block.get("id"), "type": "function", "index": len(tool_calls),
                "function": {"name": block.get("name"), "arguments": json.dumps(block.get("input") or {})},
            })
    usage = data.get("usage") or {}
    prompt_tokens = int(usage.get("input_tokens") or 0)
    completion_tokens = int(usage.get("output_tokens") or 0)
    message: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts) or None}
    if tool_calls:
        message["tool_calls"] = tool_calls
    finish = "tool_calls" if tool_calls else ("length" if data.get("stop_reason") == "max_tokens" else "stop")
    return {
        "id": data.get("id", f"chatcmpl-{int(time.time()*1000)}"),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model.model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                  "total_tokens": prompt_tokens + completion_tokens},
    }


def _estimate_tokens(text: str) -> int:
    return max(1, len(text or "") // 4)


def _mock_completion(model: ModelSpec, body: dict, stream: bool) -> dict:
    """Deterministic, in-process provider used by the load test and offline tests."""
    msgs = body.get("messages") or []
    last_user = next((m.get("content") for m in reversed(msgs) if m.get("role") == "user"), "")
    tools = body.get("tools") or []
    wants_tool = bool(tools) and "order" in str(last_user).lower()
    if wants_tool:
        args = json.dumps({"order_id": "TOM-1001"})
        message = {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_mock_1", "type": "function", "index": 0,
             "function": {"name": tools[0]["function"]["name"], "arguments": args}}]}
        finish = "tool_calls"
    else:
        message = {"role": "assistant",
                   "content": f"mock({model.model}) reply: {str(last_user)[:120]}"}
        finish = "stop"
    pt = _estimate_tokens(json.dumps(msgs))
    ct = _estimate_tokens(message.get("content") or "tool")
    return {
        "id": f"chatcmpl-mock-{int(time.time()*1000)}", "object": "chat.completion",
        "created": int(time.time()), "model": model.model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct},
    }


# --------------------------------------------------------------------------- calls
async def chat(spec: ProviderSpec, model: ModelSpec, body: dict, *, stream: bool,
               chaos: set[str] | None = None) -> dict:
    """Non-streaming provider call with retries/backoff. Raises ProviderError."""
    chaos = chaos or set()
    if spec.name in chaos:
        raise ProviderError(spec.name, "chaos: provider forced to fail (X-Tomato-Chaos)",
                            status=503, code="chaos_injected")
    last: ProviderError | None = None
    attempts = max(1, settings.provider_max_attempts)
    for attempt in range(attempts):
        t0 = time.perf_counter()
        try:
            if spec.adapter == "mock":
                if not MOCK_INSTANT:
                    await asyncio.sleep(0.002)
                data = _mock_completion(model, body, stream=False)
            elif spec.adapter == "anthropic":
                payload = _anthropic_payload(model, body, False)
                r = await http().post(f"{_base_url(spec)}/messages", headers={
                    **_headers(spec), "anthropic-version": "2023-06-01"},
                    json=payload, timeout=spec.timeout_seconds)
                if r.status_code >= 400:
                    raise _http_error(spec, r)
                data = _anthropic_to_openai(r.json(), model)
            else:
                payload = _openai_payload(model, body, False)
                r = await http().post(f"{_base_url(spec)}/chat/completions",
                                      headers=_headers(spec), json=payload,
                                      timeout=spec.timeout_seconds)
                if r.status_code >= 400:
                    raise _http_error(spec, r)
                data = r.json()
            await record_latency(spec.name, model.model, (time.perf_counter() - t0) * 1000)
            data = _rescue_reasoning(data)
            if data.get("tomato_reasoning_only"):
                # The model spent the caller's whole budget thinking and produced no answer.
                # Remember it so `auto` stops choosing it, and let the router try the next
                # candidate instead of returning a thinking trace as the completion.
                await _note_reasoner(spec, model)
                raise ProviderError(spec.name,
                                    "model produced reasoning only (no answer within max_tokens)",
                                    status=502, code="reasoning_only", retryable=False)
            if data.get("tomato_reasoning_rescued"):
                await _note_reasoner(spec, model)
            return data
        except ProviderError as exc:
            last = exc
            if not exc.retryable or attempt == attempts - 1:
                raise
            await asyncio.sleep(exc.retry_after if exc.retry_after else _backoff(attempt))
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last = ProviderError(spec.name, f"transport error: {type(exc).__name__}",
                                 code="timeout" if isinstance(exc, httpx.TimeoutException) else "transport_error")
            await record_latency(spec.name, model.model, (time.perf_counter() - t0) * 1000)
            if attempt == attempts - 1:
                raise last
            await asyncio.sleep(_backoff(attempt))
        except json.JSONDecodeError as exc:
            raise ProviderError(spec.name, f"invalid JSON from provider: {exc}", status=502, code="bad_provider_json")
    raise last or ProviderError(spec.name, "provider call failed")


def _backoff(attempt: int) -> float:
    return min(2.0, 0.15 * (2 ** attempt)) + random.uniform(0, 0.1)


def _http_error(spec: ProviderSpec, r: httpx.Response) -> ProviderError:
    retry_after = None
    ra = r.headers.get("retry-after")
    if ra:
        try:
            retry_after = min(5.0, float(ra))
        except ValueError:
            retry_after = 1.0
    try:
        detail = r.json()
    except Exception:
        detail = r.text[:300]
    return ProviderError(
        spec.name, f"HTTP {r.status_code}: {str(detail)[:300]}", status=r.status_code,
        code="rate_limited" if r.status_code == 429 else "provider_http_error",
        retryable=r.status_code in RETRYABLE_STATUS, retry_after=retry_after,
    )


async def stream_chat(spec: ProviderSpec, model: ModelSpec, body: dict, *,
                      chaos: set[str] | None = None) -> AsyncIterator[bytes]:
    """Yields OpenAI-compatible SSE bytes. Usage/finish_reason land in `body['__outcome']`."""
    chaos = chaos or set()
    outcome: StreamOutcome = body.setdefault("__outcome", StreamOutcome())
    if spec.name in chaos:
        raise ProviderError(spec.name, "chaos: provider forced to fail (X-Tomato-Chaos)",
                            status=503, code="chaos_injected")

    if spec.adapter == "mock":
        data = _mock_completion(model, body, stream=True)
        msg = data["choices"][0]["message"]
        text = msg.get("content") or ""
        chunk_id = data["id"]
        for word in (text.split(" ") if text else ["tool"]):
            delta: dict[str, Any] = {"content": word + " "}
            if msg.get("tool_calls") and outcome.tool_calls == 0:
                delta = {"tool_calls": [{"index": 0, "id": "call_mock_1", "type": "function",
                                         "function": {"name": msg["tool_calls"][0]["function"]["name"],
                                                      "arguments": msg["tool_calls"][0]["function"]["arguments"]}}]}
                outcome.tool_calls += 1
            outcome.content_parts.append(str(delta.get("content") or ""))
            payload = {"id": chunk_id, "object": "chat.completion.chunk", "created": int(time.time()),
                       "model": model.model,
                       "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
            yield f"data: {json.dumps(payload)}\n\n".encode()
            if not MOCK_INSTANT:
                await asyncio.sleep(0.001)
        outcome.finish_reason = data["choices"][0]["finish_reason"]
        outcome.usage = data["usage"]
        outcome.completed = True
        final = {"id": chunk_id, "object": "chat.completion.chunk", "created": int(time.time()),
                 "model": model.model, "choices": [{"index": 0, "delta": {}, "finish_reason": outcome.finish_reason}],
                 "usage": outcome.usage}
        yield f"data: {json.dumps(final)}\n\n".encode()
        yield b"data: [DONE]\n\n"
        return

    if spec.adapter == "anthropic":
        payload = _anthropic_payload(model, body, True)
        timeout = httpx.Timeout(spec.timeout_seconds, connect=10.0)
        async with http().stream("POST", f"{_base_url(spec)}/messages",
                                 headers={**_headers(spec), "anthropic-version": "2023-06-01",
                                          "Accept": "text/event-stream"},
                                 json=payload, timeout=timeout) as r:
            if r.status_code >= 400:
                await r.aread()
                raise _http_error(spec, r)
            async for line in r.aiter_lines():
                if not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if not raw:
                    continue
                try:
                    ev = json.loads(raw)
                except Exception:
                    continue
                if ev.get("type") == "content_block_delta" and ev.get("delta", {}).get("type") == "text_delta":
                    text = ev["delta"].get("text", "")
                    outcome.content_parts.append(text)
                    payload_chunk = {"id": "chatcmpl-stream", "object": "chat.completion.chunk",
                                     "created": int(time.time()), "model": model.model,
                                     "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}
                    yield f"data: {json.dumps(payload_chunk)}\n\n".encode()
                elif ev.get("type") == "message_delta":
                    usage = ev.get("usage") or {}
                    if usage:
                        outcome.usage = {"prompt_tokens": int(usage.get("input_tokens") or 0),
                                         "completion_tokens": int(usage.get("output_tokens") or 0),
                                         "total_tokens": int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)}
                    stop = (ev.get("delta") or {}).get("stop_reason")
                    outcome.finish_reason = "tool_calls" if stop == "tool_use" else ("length" if stop == "max_tokens" else "stop")
            outcome.completed = True
        final = {"id": "chatcmpl-stream", "object": "chat.completion.chunk", "created": int(time.time()),
                 "model": model.model, "choices": [{"index": 0, "delta": {}, "finish_reason": outcome.finish_reason or "stop"}],
                 "usage": outcome.usage}
        yield f"data: {json.dumps(final)}\n\n".encode()
        yield b"data: [DONE]\n\n"
        return

    # openai-compatible passthrough, parsing as we relay
    payload = _openai_payload(model, body, True)
    timeout = httpx.Timeout(spec.timeout_seconds, connect=10.0)
    async with http().stream("POST", f"{_base_url(spec)}/chat/completions",
                             headers={**_headers(spec), "Accept": "text/event-stream"},
                             json=payload, timeout=timeout) as r:
        if r.status_code >= 400:
            await r.aread()
            raise _http_error(spec, r)
        async for line in r.aiter_lines():
            if not line or not line.startswith("data:"):
                continue
            raw = line[5:].strip()
            if raw == "[DONE]":
                break
            try:
                ev = json.loads(raw)
            except Exception:
                continue
            if outcome.first_token_at is None:
                outcome.first_token_at = time.perf_counter()
            usage = ev.get("usage")
            if usage:
                outcome.usage = {
                    "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                    "completion_tokens": int(usage.get("completion_tokens") or 0),
                    "total_tokens": int(usage.get("total_tokens") or 0),
                }
            for ch in ev.get("choices") or []:
                d = ch.get("delta") or {}
                if d.get("content"):
                    outcome.content_parts.append(d["content"])
                if d.get("tool_calls"):
                    outcome.tool_calls += len(d["tool_calls"])
                if ch.get("finish_reason"):
                    outcome.finish_reason = ch["finish_reason"]
            yield f"data: {json.dumps(ev)}\n\n".encode()
    outcome.completed = True
    if not outcome.usage:
        # provider never sent usage on the stream: fall back to a documented estimate
        pt = _estimate_tokens(json.dumps(body.get("messages") or []))
        ct = _estimate_tokens("".join(outcome.content_parts))
        outcome.usage = {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct,
                         "estimated": True}
    final = {"id": "chatcmpl-stream", "object": "chat.completion.chunk", "created": int(time.time()),
             "model": model.model,
             "choices": [{"index": 0, "delta": {}, "finish_reason": outcome.finish_reason or "stop"}],
             "usage": outcome.usage}
    yield f"data: {json.dumps(final)}\n\n".encode()
    yield b"data: [DONE]\n\n"
