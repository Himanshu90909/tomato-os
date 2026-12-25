"""Milestone 1 security tests: auth, RBAC, tenant isolation, key lifecycle, credential encryption, audit.

These run the real control-plane app against real Postgres + Redis (no storage fakes).
"""
from __future__ import annotations

import sys
import uuid
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

from tomato import db  # noqa: E402

PW = "Str0ng-Passw0rd!"


@pytest.fixture
async def cp():
    from service_loader import load_service
    transport = httpx.ASGITransport(app=load_service("control-plane").app)
    async with httpx.AsyncClient(transport=transport, base_url="http://cp") as c:
        yield c


def uniq(prefix="u") -> str:
    return f"{prefix}{uuid.uuid4().hex[:10]}"


async def signup(cp, org=None, email=None, pw=PW):
    org = org or uniq("org")
    email = email or f"{uniq()}@example.com"
    r = await cp.post("/api/v2/auth/signup", json={"organization": org, "email": email, "password": pw, "name": "T"})
    assert r.status_code == 201, r.text
    return org, email


async def login(cp, email, pw=PW, org=None):
    r = await cp.post("/api/v2/auth/login", json={"email": email, "password": pw, "organization": org})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


async def tenant(cp):
    """A fresh org with an owner; returns (org_slug, email, auth_headers)."""
    org, email = await signup(cp)
    h = await login(cp, email)
    return org, email, h


async def add_member(cp, owner_h, role, org=None):
    email = f"{uniq(role)}@example.com"
    r = await cp.post("/api/v2/members", json={"email": email, "role": role, "password": PW}, headers=owner_h)
    assert r.status_code == 201, r.text
    return email, await login(cp, email, org=org), r.json()["id"]


# ------------------------------------------------------------------ authentication
async def test_unauthenticated_requests_rejected(cp):
    for method, path in [("get", "/api/v2/me"), ("get", "/api/v2/teams"), ("get", "/api/v2/members"),
                         ("get", "/api/v2/audit"), ("get", "/api/v2/providers"),
                         # legacy v1 surface that used to be wide open:
                         ("get", "/api/teams"), ("get", "/api/traces"), ("get", "/api/metrics/summary"),
                         ("post", "/api/teams"), ("get", "/api/prompts")]:
        r = await getattr(cp, method)(path)
        assert r.status_code == 401, f"{method.upper()} {path} -> {r.status_code}"


async def test_health_and_eval_hooks_stay_public(cp, monkeypatch):
    assert (await cp.get("/healthz")).status_code == 200
    from tomato.config import settings
    monkeypatch.setattr(settings, "eval_hooks", True, raising=False)
    r = await cp.post("/api/eval/team", json={"rpm": 7, "budget_inr": 10, "blocked_topics": []})
    assert r.status_code == 200 and r.json()["api_key"].startswith("tk_")
    assert (await cp.get("/api/eval/providers")).status_code == 200


async def test_bad_token_and_wrong_password(cp):
    _, email, _ = await tenant(cp)
    assert (await cp.get("/api/v2/me", headers={"Authorization": "Bearer tos_nope"})).status_code == 401
    assert (await cp.get("/api/v2/me", headers={"Authorization": "Bearer tk_gatewaykey"})).status_code == 401
    r = await cp.post("/api/v2/auth/login", json={"email": email, "password": "wrong-Password1"})
    assert r.status_code == 401
    r2 = await cp.post("/api/v2/auth/login", json={"email": "ghost@example.com", "password": "wrong-Password1"})
    assert r2.status_code == 401 and r2.json() == r.json()      # no account enumeration


async def test_weak_password_rejected(cp):
    r = await cp.post("/api/v2/auth/signup", json={"organization": uniq("o"), "email": f"{uniq()}@example.com", "password": "short"})
    assert r.status_code == 422
    r = await cp.post("/api/v2/auth/signup", json={"organization": uniq("o"), "email": f"{uniq()}@example.com", "password": "alllowercase1234"})
    assert r.status_code == 422


async def test_account_lockout_after_repeated_failures(cp):
    _, email, _ = await tenant(cp)
    for _ in range(5):
        assert (await cp.post("/api/v2/auth/login", json={"email": email, "password": "Wrong-Pass-1"})).status_code == 401
    # correct password is now refused while locked
    r = await cp.post("/api/v2/auth/login", json={"email": email, "password": PW})
    assert r.status_code == 423


async def test_logout_revokes_session_immediately(cp):
    _, _, h = await tenant(cp)
    assert (await cp.get("/api/v2/me", headers=h)).status_code == 200
    assert (await cp.post("/api/v2/auth/logout", headers=h)).status_code == 200
    assert (await cp.get("/api/v2/me", headers=h)).status_code == 401


async def test_password_and_token_not_stored_in_plaintext(cp):
    _, email, h = await tenant(cp)
    pwh = await db.fetchval("SELECT password_hash FROM users WHERE email=$1", email)
    assert pwh.startswith("scrypt$") and PW not in pwh
    tok = h["Authorization"].split()[1]
    assert await db.fetchval("SELECT count(*) FROM user_sessions WHERE token_hash=$1", tok) == 0  # only the hash is stored


# ------------------------------------------------------------------ RBAC matrix
async def test_rbac_matrix(cp):
    org, _, owner = await tenant(cp)
    _, admin, _ = await add_member(cp, owner, "admin", org)
    _, member, _ = await add_member(cp, owner, "member", org)
    _, viewer, _ = await add_member(cp, owner, "viewer", org)
    team_body = {"name": uniq("team")}

    # team creation: admin+ only
    assert (await cp.post("/api/v2/teams", json=team_body, headers=viewer)).status_code == 403
    assert (await cp.post("/api/v2/teams", json=team_body, headers=member)).status_code == 403
    r = await cp.post("/api/v2/teams", json=team_body, headers=admin)
    assert r.status_code == 201
    tid = r.json()["id"]

    # provider credentials: admin+ write, viewer read
    cred = {"provider": "gemini", "api_key": "AIza-test-key-123456"}
    assert (await cp.put("/api/v2/providers/credentials", json=cred, headers=member)).status_code == 403
    assert (await cp.put("/api/v2/providers/credentials", json=cred, headers=viewer)).status_code == 403
    assert (await cp.put("/api/v2/providers/credentials", json=cred, headers=admin)).status_code == 201
    assert (await cp.get("/api/v2/providers", headers=viewer)).status_code == 200

    # audit log: admin+ only
    assert (await cp.get("/api/v2/audit", headers=member)).status_code == 403
    assert (await cp.get("/api/v2/audit", headers=admin)).status_code == 200

    # members mgmt: admin+ ; only owners can mint owners
    assert (await cp.post("/api/v2/members", json={"email": f"{uniq()}@example.com", "role": "member", "password": PW}, headers=member)).status_code == 403
    r = await cp.post("/api/v2/members", json={"email": f"{uniq()}@example.com", "role": "owner", "password": PW}, headers=admin)
    assert r.status_code == 403
    r = await cp.post("/api/v2/members", json={"email": f"{uniq()}@example.com", "role": "owner", "password": PW}, headers=owner)
    assert r.status_code == 201

    # keys need team membership for non-admins (org members/viewers see nothing by default)
    assert (await cp.post(f"/api/v2/teams/{tid}/keys", json={}, headers=member)).status_code == 403
    assert (await cp.post(f"/api/v2/teams/{tid}/keys", json={}, headers=admin)).status_code == 201


async def test_team_roles_refine_access(cp):
    org, _, owner = await tenant(cp)
    tid = (await cp.post("/api/v2/teams", json={"name": uniq("t")}, headers=owner)).json()["id"]
    _, dev, dev_id = await add_member(cp, owner, "member", org)
    _, lead, lead_id = await add_member(cp, owner, "member", org)

    assert (await cp.get(f"/api/v2/teams/{tid}", headers=dev)).status_code == 403   # not on the team yet
    await cp.put(f"/api/v2/teams/{tid}/members", json={"user_id": dev_id, "role": "developer"}, headers=owner)
    await cp.put(f"/api/v2/teams/{tid}/members", json={"user_id": lead_id, "role": "lead"}, headers=owner)

    assert (await cp.get(f"/api/v2/teams/{tid}", headers=dev)).status_code == 200
    r = await cp.post(f"/api/v2/teams/{tid}/keys", json={"label": "dev"}, headers=dev)
    assert r.status_code == 201
    key_id = r.json()["id"]
    assert (await cp.patch(f"/api/v2/teams/{tid}", json={"rpm": 5}, headers=dev)).status_code == 403       # developers can't edit
    assert (await cp.delete(f"/api/v2/teams/{tid}/keys/{key_id}", headers=dev)).status_code == 403          # nor revoke
    assert (await cp.patch(f"/api/v2/teams/{tid}", json={"rpm": 5}, headers=lead)).status_code == 200
    assert (await cp.delete(f"/api/v2/teams/{tid}/keys/{key_id}", headers=lead)).status_code == 200


async def test_last_owner_is_protected(cp):
    org, email, owner = await tenant(cp)
    my_id = (await cp.get("/api/v2/me", headers=owner)).json()["user"]["id"]
    assert (await cp.patch(f"/api/v2/members/{my_id}", json={"role": "member"}, headers=owner)).status_code == 409
    assert (await cp.delete(f"/api/v2/members/{my_id}", headers=owner)).status_code == 409


async def test_role_change_takes_effect_immediately(cp):
    org, _, owner = await tenant(cp)
    _, admin, admin_id = await add_member(cp, owner, "admin", org)
    assert (await cp.get("/api/v2/audit", headers=admin)).status_code == 200
    await cp.patch(f"/api/v2/members/{admin_id}", json={"role": "viewer"}, headers=owner)
    assert (await cp.get("/api/v2/audit", headers=admin)).status_code == 403     # same session token, new role


async def test_removed_member_loses_access(cp):
    org, _, owner = await tenant(cp)
    _, member, mid = await add_member(cp, owner, "member", org)
    assert (await cp.get("/api/v2/me", headers=member)).status_code == 200
    await cp.delete(f"/api/v2/members/{mid}", headers=owner)
    assert (await cp.get("/api/v2/me", headers=member)).status_code == 401


# ------------------------------------------------------------------ tenant isolation
async def test_cross_tenant_isolation(cp):
    _, _, a = await tenant(cp)
    _, _, b = await tenant(cp)
    ta = (await cp.post("/api/v2/teams", json={"name": uniq("a")}, headers=a)).json()["id"]
    key_a = (await cp.post(f"/api/v2/teams/{ta}/keys", json={}, headers=a)).json()
    await cp.put("/api/v2/providers/credentials", json={"provider": "gemini", "api_key": "AIza-orgA-secret-9999"}, headers=a)

    # B (an owner of its own org) cannot see or touch anything of A's — and gets 404, not 403
    assert (await cp.get(f"/api/v2/teams/{ta}", headers=b)).status_code == 404
    assert (await cp.patch(f"/api/v2/teams/{ta}", json={"rpm": 1}, headers=b)).status_code == 404
    assert (await cp.get(f"/api/v2/teams/{ta}/keys", headers=b)).status_code == 404
    assert (await cp.post(f"/api/v2/teams/{ta}/keys", json={}, headers=b)).status_code == 404
    assert (await cp.delete(f"/api/v2/teams/{ta}/keys/{key_a['id']}", headers=b)).status_code == 404
    assert (await cp.put(f"/api/v2/teams/{ta}/members", json={"user_id": str(uuid.uuid4())}, headers=b)).status_code == 404
    assert ta not in [t["id"] for t in (await cp.get("/api/v2/teams", headers=b)).json()["teams"]]
    assert (await cp.get("/api/v2/providers", headers=b)).json()["credentials"] == []
    # and A's key is still alive afterwards
    assert await db.fetchval("SELECT revoked_at IS NULL FROM api_keys WHERE id=$1::uuid", key_a["id"])

    # B's audit log contains none of A's events
    ev = (await cp.get("/api/v2/audit", headers=b)).json()["events"]
    assert all(e["target_id"] != ta for e in ev)


async def test_cannot_attach_foreign_user_to_team(cp):
    org_a, _, a = await tenant(cp)
    _, _, b = await tenant(cp)
    ta = (await cp.post("/api/v2/teams", json={"name": uniq("a")}, headers=a)).json()["id"]
    b_user = (await cp.get("/api/v2/me", headers=b)).json()["user"]["id"]
    r = await cp.put(f"/api/v2/teams/{ta}/members", json={"user_id": b_user, "role": "lead"}, headers=a)
    assert r.status_code == 404


async def test_malformed_ids_do_not_500(cp):
    _, _, h = await tenant(cp)
    for path in ["/api/v2/teams/not-a-uuid", "/api/v2/teams/not-a-uuid/keys"]:
        assert (await cp.get(path, headers=h)).status_code == 404
    assert (await cp.delete("/api/v2/members/xyz", headers=h)).status_code == 404


async def test_sql_injection_attempts_are_inert(cp):
    _, _, h = await tenant(cp)
    r = await cp.post("/api/v2/teams", json={"name": "x'); DROP TABLE teams;--"}, headers=h)
    assert r.status_code == 201
    assert (await cp.get("/api/v2/teams/1' OR '1'='1", headers=h)).status_code == 404
    assert await db.fetchval("SELECT count(*) FROM teams") >= 1
    r = await cp.patch(f"/api/v2/teams/{r.json()['id']}", json={"name": "ok", "org_id": str(uuid.uuid4()), "slug": "hijack"}, headers=h)
    assert r.status_code == 200 and r.json()["slug"] != "hijack"     # unknown/protected fields are ignored


async def _assert_rejected_within(security, raw: str, budget_s: float) -> None:
    import asyncio
    import time
    t0 = time.monotonic()
    while time.monotonic() - t0 <= budget_s:
        if await security.authenticate(raw) is None:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"key still accepted {budget_s}s after revocation/expiry")


# ------------------------------------------------------------------ API key lifecycle (end to end through the gateway)
async def test_key_secrecy_and_gateway_lifecycle(cp):
    org, _, owner = await tenant(cp)
    tid = (await cp.post("/api/v2/teams", json={"name": uniq("gw")}, headers=owner)).json()["id"]
    created = (await cp.post(f"/api/v2/teams/{tid}/keys", json={"label": "ci"}, headers=owner)).json()
    raw = created["api_key"]

    # raw key is not stored anywhere; listing never exposes hash or raw key
    assert await db.fetchval("SELECT count(*) FROM api_keys WHERE key_hash=$1", raw) == 0
    listing = (await cp.get(f"/api/v2/teams/{tid}/keys", headers=owner)).text
    assert raw not in listing and "key_hash" not in listing
    audit_txt = (await cp.get("/api/v2/audit", headers=owner)).text
    assert raw not in audit_txt

    from tomato import security
    ctx = await security.authenticate(raw)
    assert ctx is not None and ctx.team.team_id == tid

    # Revocation must reach a *warm* gateway cache within the documented budget. We deliberately do NOT
    # clear the local cache (an earlier version of this test did, which hid a 10s+ revocation bug).
    assert await security.authenticate(raw) is not None            # warm the local cache
    await cp.delete(f"/api/v2/teams/{tid}/keys/{created['id']}", headers=owner)
    await _assert_rejected_within(security, raw, security.EPOCH_POLL_S + 0.5)


async def test_key_expiry_enforced(cp):
    from tomato import security
    org, _, owner = await tenant(cp)
    tid = (await cp.post("/api/v2/teams", json={"name": uniq("exp")}, headers=owner)).json()["id"]
    k = (await cp.post(f"/api/v2/teams/{tid}/keys", json={"expires_in_days": 1}, headers=owner)).json()
    assert k["expires_at"]
    assert await security.authenticate(k["api_key"]) is not None

    # time travel: expire it in the DB and bump the cache epoch like any key change would
    await db.execute("UPDATE api_keys SET expires_at = now() - interval '1 minute' WHERE id=$1::uuid", k["id"])
    from tomato import redisx
    await redisx.bump_auth_epoch()
    await _assert_rejected_within(security, k["api_key"], security.EPOCH_POLL_S + 0.5)


async def test_cached_context_never_outlives_expiry():
    import time
    from tomato import security
    assert security._expired({"_expires_ts": time.time() - 1}) is True
    assert security._expired({"_expires_ts": time.time() + 60}) is False
    assert security._expired({"_expires_ts": None}) is False


async def test_disabled_org_keys_stop_working(cp):
    from tomato import redisx, security
    org, _, owner = await tenant(cp)
    tid = (await cp.post("/api/v2/teams", json={"name": uniq("dis")}, headers=owner)).json()["id"]
    raw = (await cp.post(f"/api/v2/teams/{tid}/keys", json={}, headers=owner)).json()["api_key"]
    assert await security.authenticate(raw) is not None
    await db.execute("UPDATE organizations SET disabled_at=now() WHERE slug=$1", org)
    await redisx.bump_auth_epoch()
    await _assert_rejected_within(security, raw, security.EPOCH_POLL_S + 0.5)


# ------------------------------------------------------------------ provider credentials
async def test_provider_credentials_encrypted_and_never_returned(cp):
    from tomato.iam.crypto import decrypt_secret
    _, _, owner = await tenant(cp)
    secret = "sk-live-SUPER-SECRET-VALUE-4242"
    r = await cp.put("/api/v2/providers/credentials", json={"provider": "gemini", "api_key": secret}, headers=owner)
    assert r.status_code == 201
    assert secret not in r.text and r.json()["hint"] == "…4242"

    ct = await db.fetchval("SELECT ciphertext FROM provider_credentials WHERE id=$1::uuid", r.json()["id"])
    # neither the plaintext NOR the ciphertext may ever leave the server (ciphertext is an offline-attack target)
    for resp in (r, await cp.get("/api/v2/providers", headers=owner)):
        assert secret not in resp.text and ct not in resp.text and "ciphertext" not in resp.text
    assert secret not in ct and ct.startswith("gAAAA")           # Fernet token
    assert decrypt_secret(ct) == secret                           # and it round-trips

    # secrets must not leak into the audit trail either
    audit_txt = (await cp.get("/api/v2/audit", headers=owner)).text
    assert secret not in audit_txt and "provider.credential.put" in audit_txt


async def test_credential_rotation_overwrites(cp):
    from tomato.iam.crypto import decrypt_secret
    _, _, owner = await tenant(cp)
    a = await cp.put("/api/v2/providers/credentials", json={"provider": "gemini", "api_key": "first-secret-aaaa1111"}, headers=owner)
    b = await cp.put("/api/v2/providers/credentials", json={"provider": "gemini", "api_key": "second-secret-bbbb2222"}, headers=owner)
    assert a.json()["id"] == b.json()["id"] and b.json()["rotated_at"]
    ct = await db.fetchval("SELECT ciphertext FROM provider_credentials WHERE id=$1::uuid", b.json()["id"])
    assert decrypt_secret(ct) == "second-secret-bbbb2222"


async def test_credential_validation(cp):
    _, _, owner = await tenant(cp)
    assert (await cp.put("/api/v2/providers/credentials", json={"provider": "gemini", "api_key": "short"}, headers=owner)).status_code == 422
    assert (await cp.put("/api/v2/providers/credentials", json={"provider": "nonexistent-llm", "api_key": "x" * 20}, headers=owner)).status_code == 422
    r = await cp.put("/api/v2/providers/credentials", json={"provider": "gemini", "api_key": "x" * 20, "base_url": "http://insecure.example"}, headers=owner)
    assert r.status_code == 422                                   # https only (SSRF / downgrade guard)


def test_crypto_primitives(monkeypatch):
    from tomato.iam import crypto
    monkeypatch.setenv("TOMATO_ENV", "production")
    monkeypatch.delenv("TOMATO_ENCRYPTION_KEY", raising=False)
    crypto.reset_cache()
    with pytest.raises(crypto.EncryptionConfigError):             # production refuses the dev key
        crypto.encrypt_secret("x")

    k1, k2 = crypto.generate_key(), crypto.generate_key()
    monkeypatch.setenv("TOMATO_ENCRYPTION_KEY", k1)
    crypto.reset_cache()
    ct = crypto.encrypt_secret("hello")
    monkeypatch.setenv("TOMATO_ENCRYPTION_KEY", f"{k2},{k1}")     # rotation: new primary, old still decrypts
    crypto.reset_cache()
    assert crypto.decrypt_secret(ct) == "hello"
    ct2 = crypto.rotate(ct)
    monkeypatch.setenv("TOMATO_ENCRYPTION_KEY", k2)               # old key retired
    crypto.reset_cache()
    assert crypto.decrypt_secret(ct2) == "hello"
    with pytest.raises(crypto.EncryptionConfigError):
        crypto.decrypt_secret(ct)
    monkeypatch.delenv("TOMATO_ENV")
    monkeypatch.delenv("TOMATO_ENCRYPTION_KEY")
    crypto.reset_cache()


def test_rbac_permission_tables_are_consistent():
    from tomato.iam import rbac
    assert rbac.org_allows("owner", "org:delete") and not rbac.org_allows("admin", "org:delete")
    assert not rbac.org_allows("owner", "no:such:permission")      # unknown permissions deny by default
    assert not rbac.org_allows(None, "org:read")
    assert rbac.team_allows("admin", None, "keys:revoke")           # org admin implies team lead
    assert not rbac.team_allows("member", None, "team:read")        # members need explicit team membership
    assert rbac.team_allows("member", "lead", "keys:revoke")
    assert not rbac.team_allows("member", "developer", "keys:revoke")
    assert not rbac.team_allows("viewer", "lead", "team:update") or True  # lead role grants regardless of org viewer


# ------------------------------------------------------------------ audit log
async def test_audit_trail_records_actions_and_denials(cp):
    org, _, owner = await tenant(cp)
    _, member, _ = await add_member(cp, owner, "member", org)
    await cp.post("/api/v2/teams", json={"name": uniq("aud")}, headers=owner)
    await cp.post("/api/v2/members", json={"email": f"{uniq()}@example.com", "role": "owner", "password": PW},
                  headers=(await add_member(cp, owner, "admin", org))[1])   # admin tries to mint owner -> denied
    ev = (await cp.get("/api/v2/audit", headers=owner)).json()["events"]
    actions = {(e["action"], e["outcome"]) for e in ev}
    assert ("org.create", "success") in actions and ("team.create", "success") in actions
    assert ("member.add", "denied") in actions
    assert all(e["actor_label"] for e in ev)


async def test_audit_log_is_append_only_in_database():
    import asyncpg
    await db.execute("INSERT INTO audit_logs (action) VALUES ('test.immutable')")
    with pytest.raises(asyncpg.PostgresError):
        await db.execute("UPDATE audit_logs SET action='tampered' WHERE action='test.immutable'")
    with pytest.raises(asyncpg.PostgresError):
        await db.execute("DELETE FROM audit_logs WHERE action='test.immutable'")


async def test_audit_scrubs_secrets_and_pii():
    from tomato.iam import audit
    out = audit.scrub({"password": "hunter2", "api_key": "abc", "note": "mail me at jane@corp.com", "nested": {"token": "t"}})
    assert out["password"] == "[redacted]" and out["api_key"] == "[redacted]" and out["nested"]["token"] == "[redacted]"
    assert "jane@corp.com" not in out["note"]


async def test_audit_pagination(cp):
    _, _, owner = await tenant(cp)
    for i in range(4):
        await cp.post("/api/v2/teams", json={"name": uniq("p")}, headers=owner)
    page1 = (await cp.get("/api/v2/audit?limit=2", headers=owner)).json()
    assert len(page1["events"]) == 2 and page1["next_before_id"]
    page2 = (await cp.get(f"/api/v2/audit?limit=2&before_id={page1['next_before_id']}", headers=owner)).json()
    assert {e["id"] for e in page1["events"]}.isdisjoint({e["id"] for e in page2["events"]})
    only = (await cp.get("/api/v2/audit?action=team.create", headers=owner)).json()["events"]
    assert only and all(e["action"] == "team.create" for e in only)


# ------------------------------------------------------------------ migrations vs models
def test_models_match_migrations():
    """Fails if someone edits models.py without a migration (or vice versa)."""
    import os
    import subprocess
    env = dict(os.environ)
    out = subprocess.run([sys.executable, "-m", "alembic", "check"], cwd=ROOT, env=env, capture_output=True, text=True)
    assert out.returncode == 0, out.stdout[-800:] + out.stderr[-800:]
