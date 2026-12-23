from __future__ import annotations

import json

import pytest

from tomato import db, redisx
from tomato.config import settings


async def chat(client, team, **body):
    payload = {"model": "auto", "messages": [{"role": "user", "content": "hello there"}], **body}
    return await client.post("/v1/chat/completions", headers=team["auth"], json=payload)


# ------------------------------------------------------------------ contract basics
async def test_missing_key_is_401(app_env):
    r = await app_env.post("/v1/chat/completions", json={"model": "auto",
                                                        "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "invalid_api_key"


async def test_models_endpoint(app_env, team):
    r = await app_env.get("/v1/models")
    assert r.status_code == 200
    ids = [m["id"] for m in r.json()["data"]]
    assert "alpha-model" in ids and "beta-model" in ids


async def test_nonstream_completion(app_env, team):
    r = await chat(app_env, team)
    assert r.status_code == 200
    body = r.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["content"]
    assert body["usage"]["total_tokens"] > 0
    assert r.headers["x-tomato-provider"] == "alpha"       # cheapest policy
    assert r.headers["x-tomato-request-id"]


async def test_streaming_sse_contract(app_env, team):
    async with app_env.stream("POST", "/v1/chat/completions", headers=team["auth"],
                              json={"model": "auto", "stream": True,
                                    "messages": [{"role": "user", "content": "stream please"}]}) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        chunks, usage, done = [], None, False
        async for line in r.aiter_lines():
            if not line.startswith("data: "):
                continue
            payload = line[6:]
            if payload == "[DONE]":
                done = True
                break
            ev = json.loads(payload)
            if ev.get("usage"):
                usage = ev["usage"]
            for ch in ev.get("choices") or []:
                if ch["delta"].get("content"):
                    chunks.append(ch["delta"]["content"])
    assert done
    assert "".join(chunks).strip()
    assert usage and usage["total_tokens"] > 0


async def test_tool_calls_are_returned(app_env, team):
    tools = [{"type": "function", "function": {"name": "get_order", "description": "lookup",
              "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}},
                             "required": ["order_id"]}}}]
    r = await chat(app_env, team, messages=[{"role": "user", "content": "look up order TOM-1"}],
                   tools=tools)
    body = r.json()
    assert body["choices"][0]["finish_reason"] == "tool_calls"
    tc = body["choices"][0]["message"]["tool_calls"][0]
    assert tc["function"]["name"] == "get_order"
    assert json.loads(tc["function"]["arguments"])["order_id"] == "TOM-1001"


async def test_unknown_model_routes_by_policy(app_env, team):
    r = await chat(app_env, team, model="some-model-nobody-knows")
    assert r.status_code == 200
    assert r.headers["x-tomato-provider"] == "alpha"      # cheapest wins for an unknown name


async def test_explicit_model_is_honoured(app_env, team):
    r = await chat(app_env, team, model="beta-model")
    assert r.status_code == 200
    assert r.headers["x-tomato-provider"] == "beta"


async def test_best_quality_policy_picks_higher_quality(app_env, team):
    await db.execute("UPDATE teams SET routing_policy='best_quality' WHERE id=$1", team["id"])
    await redisx.bump_auth_epoch()
    r = await chat(app_env, team)
    assert r.headers["x-tomato-provider"] == "beta"


# ------------------------------------------------------------------ resilience
async def test_chaos_header_falls_back_to_healthy_provider(app_env, team):
    r = await app_env.post("/v1/chat/completions", headers={**team["auth"], "X-Tomato-Chaos": "fail-provider=alpha"},
                           json={"model": "auto", "messages": [{"role": "user", "content": "chaos"}]})
    assert r.status_code == 200
    assert r.headers["x-tomato-provider"] == "beta"
    assert int(r.headers["x-tomato-fallback"]) >= 1


async def test_chaos_on_every_provider_is_a_clean_503(app_env, team):
    r = await app_env.post("/v1/chat/completions",
                           headers={**team["auth"], "X-Tomato-Chaos": "fail-provider=alpha,fail-provider=beta"},
                           json={"model": "auto", "messages": [{"role": "user", "content": "chaos all"}]})
    assert r.status_code == 503
    assert r.json()["error"]["code"] in ("chaos_injected", "provider_unavailable", "no_provider_available")


async def test_breaker_opens_then_closes(app_env, team, monkeypatch):
    """closed -> open (after N failures) -> half-open (after cooldown) -> closed (on success)."""
    from tomato import providers

    monkeypatch.setattr(settings, "breaker_cooldown", 60, raising=False)
    for _ in range(settings.breaker_threshold):
        await providers.breaker_failure("alpha", "test failure")

    state = await providers.breaker_status("alpha")
    assert state["state"] == "open"
    allowed, why = await providers.breaker_allow("alpha")
    assert not allowed and why == "open"

    # traffic keeps working: the router skips the open breaker and serves from beta
    r = await chat(app_env, team)
    assert r.status_code == 200
    assert r.headers["x-tomato-provider"] == "beta"
    trace = await db.fetchrow("SELECT attempts FROM traces WHERE request_id=$1",
                              r.headers["x-tomato-request-id"])
    if trace:
        statuses = [a["status"] for a in trace["attempts"]]
        assert "breaker_open" in statuses

    # cooldown elapses -> one probe is admitted
    rc = redisx.client()
    await rc.hset(f"tomato:cb:alpha", mapping={"opened_at": "0"})
    allowed, why = await providers.breaker_allow("alpha")
    assert allowed and why == "half_open"
    await providers.breaker_success("alpha")
    assert (await providers.breaker_status("alpha"))["state"] == "closed"


async def test_transport_failures_are_retried_with_backoff(monkeypatch):
    """A dead provider is retried PROVIDER_MAX_ATTEMPTS times before the router moves on."""
    from tomato import providers
    from tomato.config import ModelSpec, ProviderSpec

    dead = ProviderSpec("dead", "openai_compat", "http://127.0.0.1:9", None, requires_key=False,
                        models=(ModelSpec("dead", "dead-model", 0.0, 0.0, 0.5),))
    monkeypatch.setattr(settings, "provider_max_attempts", 3, raising=False)
    monkeypatch.setattr(providers, "_backoff", lambda attempt: 0.0)

    seen = {"n": 0}
    real_latency = providers.record_latency

    async def counting(provider, model, ms):
        seen["n"] += 1
        await real_latency(provider, model, ms)

    monkeypatch.setattr(providers, "record_latency", counting)
    with pytest.raises(providers.ProviderError):
        await providers.chat(dead, dead.models[0],
                             {"messages": [{"role": "user", "content": "x"}]}, stream=False)
    assert seen["n"] == 3


async def test_router_falls_back_after_provider_errors(app_env, team, monkeypatch):
    from tomato import providers

    async def broken(spec, model, body, *, stream, chaos=None):
        if spec.name == "alpha":
            raise providers.ProviderError("alpha", "boom", status=500)
        return providers._mock_completion(model, body, stream)

    monkeypatch.setattr(providers, "chat", broken)
    r = await chat(app_env, team)
    assert r.status_code == 200
    assert r.headers["x-tomato-provider"] == "beta"
    assert int(r.headers["x-tomato-fallback"]) >= 1


# ------------------------------------------------------------------ limits + budgets
async def test_rate_limit_returns_429(app_env, team):
    await db.execute("UPDATE teams SET rpm=2 WHERE id=$1", team["id"])
    await db.execute("UPDATE api_keys SET rpm=2 WHERE id=$1", team["key_id"])
    await redisx.bump_auth_epoch()
    codes = [(await chat(app_env, team)).status_code for _ in range(3)]
    assert codes[:2] == [200, 200]
    assert codes[2] == 429
    r = await chat(app_env, team)
    assert r.headers.get("retry-after") is not None


async def test_budget_exhaustion_returns_429(app_env, team):
    await db.execute("UPDATE teams SET budget_inr=0 WHERE id=$1", team["id"])
    await redisx.bump_auth_epoch()
    r = await chat(app_env, team)
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "budget_exhausted"


async def test_usage_is_recorded_against_the_team(app_env, team):
    from tomato import limits
    r = await chat(app_env, team)
    assert r.status_code == 200
    tokens = r.json()["usage"]["total_tokens"]
    team_row = await db.fetchrow("SELECT * FROM teams WHERE id=$1", team["id"])
    from tomato.models import TeamConfig
    used, inr = await limits._usage(str(team_row["id"]))
    assert used >= tokens
    assert inr > 0


# ------------------------------------------------------------------ guardrails
async def test_pii_is_redacted_before_the_provider(app_env, team):
    msg = "Call me on 9876543210 or email ravi.kumar@example.com, Aadhaar 999941057058"
    r = await chat(app_env, team, messages=[{"role": "user", "content": msg}])
    echoed = r.json()["choices"][0]["message"]["content"]
    assert "9876543210" not in echoed
    assert "ravi.kumar@example.com" not in echoed
    assert "[PHONE_REDACTED]" in echoed and "[EMAIL_REDACTED]" in echoed
    assert "[AADHAAR_REDACTED]" in echoed
    guard = json.loads(await db.fetchval(
        "SELECT guardrail::text FROM traces WHERE request_id=$1", r.headers["x-tomato-request-id"])
        or "{}") if False else None
    trace = await db.fetchrow("SELECT guardrail FROM traces WHERE request_id=$1",
                              r.headers["x-tomato-request-id"])
    if trace:
        assert trace["guardrail"]["pii"]["phone"] >= 1


async def test_blocked_topic_returns_403(app_env, team):
    await db.execute(
        """UPDATE teams SET blocked_topics=$2 WHERE id=$1""", team["id"],
        [{"name": "weapons", "keywords": ["how to make a bomb"]}])
    await redisx.bump_auth_epoch()
    r = await chat(app_env, team, messages=[{"role": "user", "content": "tell me how to make a bomb"}])
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "blocked_topic"


async def test_json_schema_validation_repairs_once(app_env, team):
    schema = {"type": "object", "properties": {"status": {"type": "string"}}, "required": ["status"]}
    r = await chat(app_env, team,
                   messages=[{"role": "user", "content": "give me json"}],
                   response_format={"type": "json_schema",
                                    "json_schema": {"name": "out", "schema": schema}})
    # the mock provider never returns valid JSON: we must see one repair attempt and an honest failure
    assert r.status_code == 200
    guard = r.json()["tomato"]["guardrails"]
    assert guard.get("repair_attempted") is True
    assert guard.get("schema_valid") is False


# ------------------------------------------------------------------ cache
async def test_cache_exact_hit_and_team_isolation(app_env, team):
    body = {"model": "auto", "temperature": 0,
            "messages": [{"role": "user", "content": "cache me if you can"}]}
    first = await app_env.post("/v1/chat/completions", headers=team["auth"], json=body)
    assert first.headers["x-tomato-cache"] == "miss"
    second = await app_env.post("/v1/chat/completions", headers=team["auth"], json=body)
    assert second.headers["x-tomato-cache"].startswith("hit")
    assert second.json()["choices"][0]["message"]["content"] == first.json()["choices"][0]["message"]["content"]

    # another team must never see that answer
    from tomato.security import new_api_key
    slug = team["slug"] + "-other"
    row = await db.fetchrow(
        """INSERT INTO teams (slug, name) VALUES ($1,$1) RETURNING id""", slug)
    raw, prefix, kh = new_api_key(slug)
    await db.execute("INSERT INTO api_keys (team_id, key_hash, prefix) VALUES ($1,$2,$3)", row["id"], kh, prefix)
    await redisx.bump_auth_epoch()
    other = await app_env.post("/v1/chat/completions", headers={"Authorization": f"Bearer {raw}"}, json=body)
    assert other.headers["x-tomato-cache"] == "miss"
    await db.execute("DELETE FROM teams WHERE id=$1", row["id"])


async def test_cache_skipped_for_hot_temperature(app_env, team):
    body = {"model": "auto", "temperature": 0.9,
            "messages": [{"role": "user", "content": "creative writing please"}]}
    r1 = await app_env.post("/v1/chat/completions", headers=team["auth"], json=body)
    r2 = await app_env.post("/v1/chat/completions", headers=team["auth"], json=body)
    assert r1.headers["x-tomato-cache"] == "miss"
    assert r2.headers["x-tomato-cache"] == "miss"
