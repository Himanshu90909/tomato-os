"""Milestone 2: per-organization provider credentials are actually USED by the gateway.

Deterministic tests capture the outbound HTTP request (Authorization header + URL) with a fake upstream, so we can
assert exactly which key went where. The live test makes a real Groq call with a key that exists ONLY as an
encrypted org credential (platform env key removed), and is skipped when no Groq key is present.
"""
from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

from tomato import db, orgcreds, providers  # noqa: E402
from tomato.config import PROVIDER_CATALOG, settings  # noqa: E402

PW = "Str0ng-Passw0rd!"


def uniq(p="x") -> str:
    return f"{p}{uuid.uuid4().hex[:10]}"


@pytest.fixture
async def cp():
    from service_loader import load_service
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=load_service("control-plane").app),
                                 base_url="http://cp") as c:
        yield c


@pytest.fixture
async def gw():
    from service_loader import load_service
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=load_service("gateway").app),
                                 base_url="http://gw") as c:
        yield c


async def make_org_with_key(cp, provider: str, api_key: str, base_url: str | None = None):
    org, email = uniq("org"), f"{uniq()}@example.com"
    r = await cp.post("/api/v2/auth/signup", json={"organization": org, "email": email, "password": PW, "name": "T"})
    assert r.status_code == 201, r.text
    r = await cp.post("/api/v2/auth/login", json={"email": email, "password": PW, "organization": org})
    h = {"Authorization": f"Bearer {r.json()['token']}"}
    body = {"provider": provider, "api_key": api_key}
    if base_url:
        body["base_url"] = base_url
    assert (await cp.put("/api/v2/providers/credentials", json=body, headers=h)).status_code == 201
    t = await cp.post("/api/v2/teams", json={"name": uniq("team"), "routing_policy": "cheapest"}, headers=h)
    assert t.status_code == 201, t.text
    k = await cp.post(f"/api/v2/teams/{t.json()['id']}/keys", json={"label": "t"}, headers=h)
    assert k.status_code == 201, k.text
    return h, {"Authorization": f"Bearer {k.json()['api_key']}"}


class FakeUpstream:
    """Replaces providers.http(): records every outbound call and answers like an OpenAI-compatible server."""
    def __init__(self):
        self.calls: list[tuple[str, str]] = []      # (url, authorization)

    def client(self) -> httpx.AsyncClient:
        def handler(req: httpx.Request) -> httpx.Response:
            self.calls.append((str(req.url), req.headers.get("authorization", "")))
            return httpx.Response(200, json={
                "id": "x", "object": "chat.completion", "model": "m",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}})
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))


_REAL_PROVIDERS = __import__("tomato.config", fromlist=["Settings"]).Settings.providers


@pytest.fixture
def upstream(app_env, monkeypatch):
    # conftest's autouse fixtures patch Settings.providers() with two mock providers; undo that so the REAL
    # availability logic (platform key OR org credential) is what's under test.
    def _no_keyless(self):
        return [p for p in _REAL_PROVIDERS(self) if p.name != "pollinations"]
    monkeypatch.setattr(type(settings), "providers", _no_keyless)
    up = FakeUpstream()
    c = up.client()
    monkeypatch.setattr(providers, "http", lambda: c)
    # only groq "exists" in this deployment, and with NO platform key: org credentials are the only way in
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_KEY_ENV", raising=False)
    for name in ("GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "POLLINATIONS_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TOMATO_MOCK_PROVIDER", "0")
    monkeypatch.setattr(settings, "mock_provider", False, raising=False)
    orgcreds.invalidate()
    return up


async def chat(gw, key_h, model="groq/openai/gpt-oss-20b"):
    return await gw.post("/v1/chat/completions", headers=key_h, json={
        "model": model, "max_tokens": 64, "temperature": 0.7,       # temperature>0 => never cacheable
        "messages": [{"role": "user", "content": f"say ok {uuid.uuid4().hex}"}]})


async def test_org_credential_is_used_when_no_platform_key(cp, gw, upstream):
    _, key_a = await make_org_with_key(cp, "groq", "gsk_ORG_A_SECRET_0001")
    r = await chat(gw, key_a)
    assert r.status_code == 200, r.text
    assert upstream.calls, "gateway made no upstream call"
    url, auth = upstream.calls[-1]
    assert auth == "Bearer gsk_ORG_A_SECRET_0001"
    assert url.startswith("https://api.groq.com/openai/v1/chat/completions")


async def test_two_orgs_never_see_each_others_keys(cp, gw, upstream):
    _, key_a = await make_org_with_key(cp, "groq", "gsk_ORG_A_SECRET_0001")
    _, key_b = await make_org_with_key(cp, "groq", "gsk_ORG_B_SECRET_0002")
    for _ in range(3):
        assert (await chat(gw, key_a)).status_code == 200
        assert (await chat(gw, key_b)).status_code == 200
    auths = [a for _, a in upstream.calls]
    assert auths.count("Bearer gsk_ORG_A_SECRET_0001") == 3 and auths.count("Bearer gsk_ORG_B_SECRET_0002") == 3


async def test_concurrent_requests_from_different_orgs_are_isolated(cp, gw, upstream):
    import asyncio
    _, key_a = await make_org_with_key(cp, "groq", "gsk_ORG_A_SECRET_0001")
    _, key_b = await make_org_with_key(cp, "groq", "gsk_ORG_B_SECRET_0002")
    rs = await asyncio.gather(*[chat(gw, key_a if i % 2 == 0 else key_b) for i in range(20)])
    assert all(r.status_code == 200 for r in rs)
    a = sum(1 for _, x in upstream.calls if x.endswith("0001"))
    b = sum(1 for _, x in upstream.calls if x.endswith("0002"))
    assert (a, b) == (10, 10)


async def test_org_never_borrows_another_orgs_key(cp, gw, upstream):
    await make_org_with_key(cp, "groq", "gsk_ORG_A_SECRET_0001")
    # org C only owns an *Anthropic* credential: it may be routed there, but must never touch org A's Groq key
    _, key_c = await make_org_with_key(cp, "anthropic", "sk-ant-ORG_C_ONLY_0003")
    upstream.calls.clear()
    r = await chat(gw, key_c, model="groq/openai/gpt-oss-20b")
    assert not any("ORG_A" in a for _, a in upstream.calls)
    assert all("api.groq.com" not in u for u, _ in upstream.calls)
    assert r.json().get("tomato", {}).get("provider") in ("anthropic", None)


async def test_org_with_no_credentials_and_no_platform_key_gets_503(cp, gw, upstream):
    h, key = await make_org_with_key(cp, "groq", "gsk_TEMP_0009")
    await db.execute("DELETE FROM provider_credentials WHERE hint LIKE '%0009'")
    orgcreds.invalidate()
    upstream.calls.clear()
    r = await chat(gw, key)
    assert r.status_code == 503 and not upstream.calls, r.text


async def test_custom_base_url_and_rotation_and_disable(cp, gw, upstream):
    h, key = await make_org_with_key(cp, "groq", "gsk_V1_SECRET_0001", base_url="https://groq-proxy.example.com/v1")
    assert (await chat(gw, key)).status_code == 200
    assert upstream.calls[-1][0].startswith("https://groq-proxy.example.com/v1/chat/completions")
    # rotate
    await cp.put("/api/v2/providers/credentials", json={"provider": "groq", "api_key": "gsk_V2_SECRET_0002"}, headers=h)
    orgcreds.invalidate()
    assert (await chat(gw, key)).status_code == 200
    assert upstream.calls[-1][1] == "Bearer gsk_V2_SECRET_0002"
    # disable in DB -> no longer usable
    await db.execute("UPDATE provider_credentials SET enabled=false WHERE provider='groq' AND hint LIKE '%0002'")
    orgcreds.invalidate()
    n = len(upstream.calls)
    r = await chat(gw, key)
    assert len(upstream.calls) == n and r.status_code != 200


async def test_undecryptable_credential_is_ignored_not_fatal(cp, gw, upstream):
    _, key = await make_org_with_key(cp, "groq", "gsk_SECRET_0001")
    await db.execute("UPDATE provider_credentials SET ciphertext='not-a-valid-fernet-token' WHERE hint LIKE '%0001'")
    orgcreds.invalidate()
    n = len(upstream.calls)
    r = await chat(gw, key)
    assert len(upstream.calls) == n and r.status_code != 200      # no crash, and no call with garbage


def test_secret_never_in_repr():
    c = orgcreds.OrgCredential("groq", "gsk_TOP_SECRET")
    assert "gsk_TOP_SECRET" not in repr(c) and "gsk_TOP_SECRET" not in str(c)


# ------------------------------------------------------------------------------------------------ LIVE
LIVE_KEY = os.getenv("GROQ_API_KEY_2") or os.getenv("GROQ_API_KEY")


@pytest.mark.skipif(not LIVE_KEY, reason="no Groq key in the environment")
async def test_live_groq_through_gateway_using_only_an_org_credential(cp, gw, monkeypatch):
    """Real network call. The platform env key is removed, so success proves the encrypted org credential path."""
    for n in ("GROQ_API_KEY", "GROQ_API_KEY_2", "GROQ_KEY_ENV", "GEMINI_API_KEY", "POLLINATIONS_API_KEY"):
        monkeypatch.delenv(n, raising=False)
    monkeypatch.setattr(settings, "mock_provider", False, raising=False)
    orgcreds.invalidate()
    h, key = await make_org_with_key(cp, "groq", LIVE_KEY)
    r = await gw.post("/v1/chat/completions", headers=key, json={
        "model": "groq/openai/gpt-oss-20b", "max_tokens": 200,
        "messages": [{"role": "user", "content": "Reply with exactly: PONG"}]})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["usage"]["total_tokens"] > 0
    # the stored credential is encrypted, and neither the API nor the response leaks it
    stored = await db.fetchval("SELECT ciphertext FROM provider_credentials WHERE provider='groq' ORDER BY created_at DESC LIMIT 1")
    assert LIVE_KEY not in stored and LIVE_KEY not in r.text
    lst = await cp.get("/api/v2/providers", headers=h)
    assert LIVE_KEY not in lst.text and stored not in lst.text
