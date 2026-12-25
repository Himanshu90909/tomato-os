"""Authenticated control-plane API (v2): auth, organizations, members, teams, API keys, provider
credentials, audit log.

Security properties (each covered by tests/integration/test_iam.py):
  * every route requires a valid session; org scope is taken from the SESSION, never from the request;
  * cross-tenant ids return 404, not 403;
  * mutations re-verify the permission and write an audit record (success AND denied attempts);
  * raw API keys and provider secrets are shown exactly once / never, and never logged or audited;
  * the last owner of an org can't be removed or demoted.
"""
from __future__ import annotations

import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, EmailStr, Field, field_validator

from tomato import db, redisx
from tomato.config import PROVIDER_CATALOG
from tomato.iam import audit, rbac, sessions
from tomato.iam.crypto import encrypt_secret, secret_hint
from tomato.iam.deps import client_ip, current_principal, load_team, require
from tomato.iam.passwords import WeakPassword, hash_password, validate_strength
from tomato.iam.sessions import Principal
from tomato.security import new_api_key

router = APIRouter(prefix="/api/v2", tags=["control-plane"])

_SLUG = re.compile(r"[^a-z0-9]+")


def slugify(s: str, n: int = 40) -> str:
    return (_SLUG.sub("-", s.lower()).strip("-") or "x")[:n]


def _row(r, *drop) -> dict:
    d = {k: (str(v) if k.endswith("id") or k == "id" else v) for k, v in dict(r).items() if k not in drop}
    for k, v in list(d.items()):
        if hasattr(v, "isoformat"):
            d[k] = v.isoformat()
        elif v.__class__.__name__ == "Decimal":
            d[k] = float(v)
    return d


async def _deny_audit(p: Principal, request: Request, action: str, why: str) -> None:
    await audit.record(action=action, org_id=p.org_id, actor_user_id=p.user_id, actor_label=p.email,
                       outcome="denied", ip=client_ip(request), details={"reason": why})


# =========================================================================== auth
class SignupIn(BaseModel):
    organization: str = Field(min_length=2, max_length=80)
    email: EmailStr
    password: str
    name: str = Field(default="", max_length=80)


class LoginIn(BaseModel):
    email: EmailStr
    password: str
    organization: str | None = None


@router.post("/auth/signup", status_code=201)
async def signup(body: SignupIn, request: Request):
    """Create an organization and its first owner. Open signup can be disabled with TOMATO_OPEN_SIGNUP=0."""
    import os
    if os.getenv("TOMATO_OPEN_SIGNUP", "1") == "0":
        raise HTTPException(403, "signup is disabled on this deployment")
    try:
        validate_strength(body.password)
    except WeakPassword as e:
        raise HTTPException(422, str(e))
    email = body.email.lower()
    if await db.fetchval("SELECT 1 FROM users WHERE email=$1", email):
        # same status/shape regardless would hide it from legit users; signup is the one place we tell them
        raise HTTPException(409, "an account with this email already exists")
    slug = slugify(body.organization)
    base, n = slug, 1
    while await db.fetchval("SELECT 1 FROM organizations WHERE slug=$1", slug):
        n += 1
        slug = f"{base}-{n}"
    async with db.pool().acquire() as c:
        async with c.transaction():
            org = await c.fetchrow("INSERT INTO organizations (slug,name) VALUES ($1,$2) RETURNING id", slug, body.organization)
            user = await c.fetchrow("INSERT INTO users (email,name,password_hash) VALUES ($1,$2,$3) RETURNING id",
                                    email, body.name, hash_password(body.password))
            await c.execute("INSERT INTO memberships (org_id,user_id,role) VALUES ($1,$2,'owner')", org["id"], user["id"])
    await audit.record(action="org.create", org_id=str(org["id"]), actor_user_id=str(user["id"]), actor_label=email,
                       target_type="organization", target_id=str(org["id"]), ip=client_ip(request))
    return {"organization": {"id": str(org["id"]), "slug": slug, "name": body.organization},
            "user": {"id": str(user["id"]), "email": email}}


@router.post("/auth/login")
async def login(body: LoginIn, request: Request):
    ip = client_ip(request)
    try:
        token, p = await sessions.login(body.email, body.password, body.organization, request.headers.get("user-agent"))
    except sessions.Locked:
        await audit.record(action="auth.login", actor_label=body.email.lower(), outcome="locked", ip=ip)
        raise HTTPException(423, "account temporarily locked; try again later")
    except sessions.AuthError:
        await audit.record(action="auth.login", actor_label=body.email.lower(), outcome="denied", ip=ip)
        raise HTTPException(401, "invalid credentials")
    await audit.record(action="auth.login", org_id=p.org_id, actor_user_id=p.user_id, actor_label=p.email, ip=ip)
    return {"token": token, "token_type": "bearer", "expires_in": int(sessions.SESSION_TTL.total_seconds()),
            "user": {"id": p.user_id, "email": p.email}, "org": {"id": p.org_id, "role": p.org_role}}


@router.post("/auth/logout")
async def logout(request: Request, p: Principal = Depends(current_principal)):
    await sessions.logout(p.session_id)
    await audit.record(action="auth.logout", org_id=p.org_id, actor_user_id=p.user_id, actor_label=p.email, ip=client_ip(request))
    return {"ok": True}


@router.get("/me")
async def me(p: Principal = Depends(current_principal)):
    org = await db.fetchrow("SELECT id, slug, name FROM organizations WHERE id=$1::uuid", p.org_id)
    orgs = await db.fetch(
        "SELECT o.id, o.slug, o.name, m.role FROM memberships m JOIN organizations o ON o.id=m.org_id "
        "WHERE m.user_id=$1::uuid AND o.disabled_at IS NULL ORDER BY o.name", p.user_id)
    perms = [k for k in rbac.ORG_PERMISSIONS if rbac.org_allows(p.org_role, k)]
    return {"user": {"id": p.user_id, "email": p.email},
            "org": {**_row(org), "role": p.org_role}, "organizations": [_row(o) for o in orgs],
            "permissions": perms}


# =========================================================================== organization + members
class OrgPatch(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=80)


@router.get("/org")
async def get_org(p: Principal = Depends(require("org:read"))):
    r = await db.fetchrow("SELECT id, slug, name, created_at, settings FROM organizations WHERE id=$1::uuid", p.org_id)
    return _row(r)


@router.patch("/org")
async def patch_org(body: OrgPatch, request: Request, p: Principal = Depends(require("org:update"))):
    if body.name:
        await db.execute("UPDATE organizations SET name=$2 WHERE id=$1::uuid", p.org_id, body.name)
    await audit.record(action="org.update", org_id=p.org_id, actor_user_id=p.user_id, actor_label=p.email,
                       target_type="organization", target_id=p.org_id, ip=client_ip(request), details=body.model_dump(exclude_none=True))
    return await get_org(p)


class MemberIn(BaseModel):
    email: EmailStr
    role: Literal["admin", "member", "viewer", "owner"] = "member"
    name: str = Field(default="", max_length=80)
    password: str | None = None  # set an initial password for a brand-new user (no email service in this build)


class RoleIn(BaseModel):
    role: Literal["admin", "member", "viewer", "owner"]


@router.get("/members")
async def list_members(p: Principal = Depends(require("members:read"))):
    rows = await db.fetch(
        """SELECT u.id, u.email, u.name, m.role, m.created_at, u.last_login_at, (u.disabled_at IS NOT NULL) AS disabled
           FROM memberships m JOIN users u ON u.id=m.user_id WHERE m.org_id=$1::uuid ORDER BY m.created_at""", p.org_id)
    return {"members": [_row(r) for r in rows]}


async def _owner_count(org_id: str) -> int:
    return await db.fetchval("SELECT count(*) FROM memberships WHERE org_id=$1::uuid AND role='owner'", org_id)


@router.post("/members", status_code=201)
async def add_member(body: MemberIn, request: Request, p: Principal = Depends(require("members:invite"))):
    if body.role == "owner" and not rbac.org_allows(p.org_role, "owners:grant"):
        await _deny_audit(p, request, "member.add", "only owners can grant owner")
        raise HTTPException(403, "only an owner can grant the owner role")
    email = body.email.lower()
    user = await db.fetchrow("SELECT id FROM users WHERE email=$1", email)
    if not user:
        if not body.password:
            raise HTTPException(422, "password required to create a new user")
        try:
            validate_strength(body.password)
        except WeakPassword as e:
            raise HTTPException(422, str(e))
        user = await db.fetchrow("INSERT INTO users (email,name,password_hash) VALUES ($1,$2,$3) RETURNING id",
                                 email, body.name, hash_password(body.password))
    if await db.fetchval("SELECT 1 FROM memberships WHERE org_id=$1::uuid AND user_id=$2", p.org_id, user["id"]):
        raise HTTPException(409, "already a member")
    await db.execute("INSERT INTO memberships (org_id,user_id,role) VALUES ($1::uuid,$2,$3)", p.org_id, user["id"], body.role)
    await audit.record(action="member.add", org_id=p.org_id, actor_user_id=p.user_id, actor_label=p.email,
                       target_type="user", target_id=str(user["id"]), ip=client_ip(request), details={"role": body.role})
    return {"id": str(user["id"]), "email": email, "role": body.role}


@router.patch("/members/{user_id}")
async def change_role(user_id: str, body: RoleIn, request: Request, p: Principal = Depends(require("members:update_role"))):
    cur = await db.fetchval("SELECT role FROM memberships WHERE org_id=$1::uuid AND user_id=$2::uuid", p.org_id, user_id) \
        if _is_uuid(user_id) else None
    if not cur:
        raise HTTPException(404, "member not found")
    if (body.role == "owner" or cur == "owner") and not rbac.org_allows(p.org_role, "owners:grant"):
        await _deny_audit(p, request, "member.role", "only owners can change owner role")
        raise HTTPException(403, "only an owner can grant or revoke the owner role")
    if cur == "owner" and body.role != "owner" and await _owner_count(p.org_id) <= 1:
        raise HTTPException(409, "cannot demote the last owner")
    await db.execute("UPDATE memberships SET role=$3 WHERE org_id=$1::uuid AND user_id=$2::uuid", p.org_id, user_id, body.role)
    await sessions_refresh_note()
    await audit.record(action="member.role", org_id=p.org_id, actor_user_id=p.user_id, actor_label=p.email,
                       target_type="user", target_id=user_id, ip=client_ip(request), details={"from": cur, "to": body.role})
    return {"id": user_id, "role": body.role}


async def sessions_refresh_note() -> None:
    """Sessions re-read the role from the DB on every request, so role changes apply immediately."""
    return None


@router.delete("/members/{user_id}")
async def remove_member(user_id: str, request: Request, p: Principal = Depends(require("members:remove"))):
    cur = await db.fetchval("SELECT role FROM memberships WHERE org_id=$1::uuid AND user_id=$2::uuid", p.org_id, user_id) \
        if _is_uuid(user_id) else None
    if not cur:
        raise HTTPException(404, "member not found")
    if cur == "owner":
        if not rbac.org_allows(p.org_role, "owners:grant"):
            await _deny_audit(p, request, "member.remove", "only owners can remove an owner")
            raise HTTPException(403, "only an owner can remove an owner")
        if await _owner_count(p.org_id) <= 1:
            raise HTTPException(409, "cannot remove the last owner")
    await db.execute("DELETE FROM memberships WHERE org_id=$1::uuid AND user_id=$2::uuid", p.org_id, user_id)
    await db.execute("DELETE FROM team_memberships WHERE user_id=$2::uuid AND team_id IN (SELECT id FROM teams WHERE org_id=$1::uuid)",
                     p.org_id, user_id)
    await db.execute("UPDATE user_sessions SET revoked_at=now() WHERE user_id=$1::uuid AND org_id=$2::uuid AND revoked_at IS NULL",
                     user_id, p.org_id)
    await audit.record(action="member.remove", org_id=p.org_id, actor_user_id=p.user_id, actor_label=p.email,
                       target_type="user", target_id=user_id, ip=client_ip(request))
    return {"removed": user_id}


def _is_uuid(v: str) -> bool:
    import uuid
    try:
        uuid.UUID(v)
        return True
    except Exception:
        return False


# =========================================================================== teams
class TeamIn(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    rpm: int = Field(default=60, ge=1, le=100_000)
    budget_inr: float = Field(default=5000, ge=0)
    daily_budget_inr: float | None = Field(default=None, ge=0)
    token_budget_month: int = Field(default=5_000_000, ge=0)
    daily_token_budget: int | None = Field(default=None, ge=0)
    routing_policy: Literal["cheapest", "fastest", "best_quality"] = "cheapest"
    blocked_topics: list[str] = Field(default_factory=list, max_length=100)


class TeamPatch(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=80)
    rpm: int | None = Field(default=None, ge=1, le=100_000)
    budget_inr: float | None = Field(default=None, ge=0)
    daily_budget_inr: float | None = Field(default=None, ge=0)
    token_budget_month: int | None = Field(default=None, ge=0)
    daily_token_budget: int | None = Field(default=None, ge=0)
    routing_policy: Literal["cheapest", "fastest", "best_quality"] | None = None
    blocked_topics: list[str] | None = None
    cache_enabled: bool | None = None
    cache_threshold: float | None = Field(default=None, ge=0.5, le=1.0)
    cache_ttl_seconds: int | None = Field(default=None, ge=0, le=30 * 86400)
    pii_redaction: bool | None = None
    shadow_model: str | None = None


class TeamMemberIn(BaseModel):
    user_id: str
    role: Literal["lead", "developer", "viewer"] = "developer"


@router.get("/teams")
async def list_teams(p: Principal = Depends(require("teams:read"))):
    # org admins see every team; others only teams they belong to
    if rbac.org_allows(p.org_role, "teams:create"):
        rows = await db.fetch("SELECT * FROM teams WHERE org_id=$1::uuid ORDER BY created_at", p.org_id)
    else:
        rows = await db.fetch(
            "SELECT t.* FROM teams t JOIN team_memberships tm ON tm.team_id=t.id AND tm.user_id=$2::uuid "
            "WHERE t.org_id=$1::uuid ORDER BY t.created_at", p.org_id, p.user_id)
    return {"teams": [_row(r) for r in rows]}


@router.post("/teams", status_code=201)
async def create_team(body: TeamIn, request: Request, p: Principal = Depends(require("teams:create"))):
    base = slugify(body.name)
    slug, n = base, 1
    while await db.fetchval("SELECT 1 FROM teams WHERE slug=$1", slug):  # slug is global: it prefixes API keys
        n += 1
        slug = f"{base}-{n}"
    row = await db.fetchrow(
        """INSERT INTO teams (org_id, slug, name, rpm, budget_inr, daily_budget_inr, token_budget_month,
                              daily_token_budget, routing_policy, blocked_topics)
           VALUES ($1::uuid,$2,$3,$4,$5,$6,$7,$8,$9,$10) RETURNING *""",
        p.org_id, slug, body.name, body.rpm, body.budget_inr, body.daily_budget_inr, body.token_budget_month,
        body.daily_token_budget, body.routing_policy, body.blocked_topics)
    await audit.record(action="team.create", org_id=p.org_id, actor_user_id=p.user_id, actor_label=p.email,
                       target_type="team", target_id=str(row["id"]), ip=client_ip(request), details={"name": body.name})
    return _row(row)


@router.get("/teams/{team_id}")
async def get_team(team_id: str, p: Principal = Depends(current_principal)):
    return _row(await load_team(team_id, p, "team:read"))


@router.patch("/teams/{team_id}")
async def patch_team(team_id: str, body: TeamPatch, request: Request, p: Principal = Depends(current_principal)):
    team = await load_team(team_id, p, "team:update")
    changes = body.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(400, "nothing to update")
    cols = list(changes)  # keys come from the pydantic model, never from the client: safe to interpolate
    sets = ", ".join(f"{c} = ${i}" for i, c in enumerate(cols, start=3))
    row = await db.fetchrow(f"UPDATE teams SET {sets} WHERE id=$1::uuid AND org_id=$2::uuid RETURNING *",
                            team_id, p.org_id, *[changes[c] for c in cols])
    await redisx.bump_auth_epoch()  # gateway key-context cache embeds team limits
    await audit.record(action="team.update", org_id=p.org_id, actor_user_id=p.user_id, actor_label=p.email,
                       target_type="team", target_id=team_id, ip=client_ip(request), details={"fields": cols})
    return _row(row)


@router.get("/teams/{team_id}/members")
async def team_members(team_id: str, p: Principal = Depends(current_principal)):
    await load_team(team_id, p, "team:read")
    rows = await db.fetch(
        "SELECT u.id, u.email, u.name, tm.role FROM team_memberships tm JOIN users u ON u.id=tm.user_id "
        "WHERE tm.team_id=$1::uuid ORDER BY tm.created_at", team_id)
    return {"members": [_row(r) for r in rows]}


@router.put("/teams/{team_id}/members")
async def set_team_member(team_id: str, body: TeamMemberIn, request: Request, p: Principal = Depends(current_principal)):
    await load_team(team_id, p, "team:members")
    # the user must already belong to THIS org: prevents attaching outsiders to a team
    if not _is_uuid(body.user_id) or not await db.fetchval(
            "SELECT 1 FROM memberships WHERE org_id=$1::uuid AND user_id=$2::uuid", p.org_id, body.user_id):
        raise HTTPException(404, "user is not a member of this organization")
    await db.execute(
        "INSERT INTO team_memberships (team_id,user_id,role) VALUES ($1::uuid,$2::uuid,$3) "
        "ON CONFLICT (team_id,user_id) DO UPDATE SET role=EXCLUDED.role", team_id, body.user_id, body.role)
    await audit.record(action="team.member.set", org_id=p.org_id, actor_user_id=p.user_id, actor_label=p.email,
                       target_type="team", target_id=team_id, ip=client_ip(request), details={"user": body.user_id, "role": body.role})
    return {"team_id": team_id, "user_id": body.user_id, "role": body.role}


@router.delete("/teams/{team_id}/members/{user_id}")
async def remove_team_member(team_id: str, user_id: str, request: Request, p: Principal = Depends(current_principal)):
    await load_team(team_id, p, "team:members")
    if _is_uuid(user_id):
        await db.execute("DELETE FROM team_memberships WHERE team_id=$1::uuid AND user_id=$2::uuid", team_id, user_id)
    await audit.record(action="team.member.remove", org_id=p.org_id, actor_user_id=p.user_id, actor_label=p.email,
                       target_type="team", target_id=team_id, ip=client_ip(request), details={"user": user_id})
    return {"removed": user_id}


# =========================================================================== API keys
class KeyIn(BaseModel):
    label: str = Field(default="default", min_length=1, max_length=60)
    rpm: int | None = Field(default=None, ge=1, le=100_000)
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)


@router.get("/teams/{team_id}/keys")
async def list_keys(team_id: str, p: Principal = Depends(current_principal)):
    await load_team(team_id, p, "keys:read")
    rows = await db.fetch(
        "SELECT id, prefix, label, rpm, created_at, expires_at, revoked_at, last_used_at "
        "FROM api_keys WHERE team_id=$1::uuid ORDER BY created_at", team_id)
    return {"keys": [_row(r) for r in rows]}  # key_hash is never selected


@router.post("/teams/{team_id}/keys", status_code=201)
async def create_key(team_id: str, body: KeyIn, request: Request, p: Principal = Depends(current_principal)):
    team = await load_team(team_id, p, "keys:create")
    raw, prefix, kh = new_api_key(team["slug"])
    exp = datetime.now(timezone.utc) + timedelta(days=body.expires_in_days) if body.expires_in_days else None
    row = await db.fetchrow(
        "INSERT INTO api_keys (team_id,key_hash,prefix,label,rpm,created_by,expires_at) "
        "VALUES ($1::uuid,$2,$3,$4,$5,$6::uuid,$7) RETURNING id, created_at, expires_at",
        team_id, kh, prefix, body.label, body.rpm, p.user_id, exp)
    await redisx.bump_auth_epoch()
    await audit.record(action="key.create", org_id=p.org_id, actor_user_id=p.user_id, actor_label=p.email,
                       target_type="api_key", target_id=str(row["id"]), ip=client_ip(request),
                       details={"team": team_id, "label": body.label, "prefix": prefix})
    return {"api_key": raw, "id": str(row["id"]), "prefix": prefix, "expires_at": _row(row)["expires_at"],
            "notice": "store this key now: it cannot be shown again"}


@router.delete("/teams/{team_id}/keys/{key_id}")
async def revoke_key(team_id: str, key_id: str, request: Request, p: Principal = Depends(current_principal)):
    await load_team(team_id, p, "keys:revoke")
    done = await db.fetchval(
        "UPDATE api_keys SET revoked_at=now() WHERE id=$1::uuid AND team_id=$2::uuid AND revoked_at IS NULL RETURNING 1",
        key_id, team_id) if _is_uuid(key_id) else None
    if not done:
        raise HTTPException(404, "key not found or already revoked")
    await redisx.bump_auth_epoch()  # gateway stops honouring it within its cache epoch, i.e. immediately
    await audit.record(action="key.revoke", org_id=p.org_id, actor_user_id=p.user_id, actor_label=p.email,
                       target_type="api_key", target_id=key_id, ip=client_ip(request), details={"team": team_id})
    return {"revoked": key_id}


# =========================================================================== provider credentials
class CredentialIn(BaseModel):
    provider: str = Field(min_length=2, max_length=40)
    label: str = Field(default="default", min_length=1, max_length=60)
    api_key: str = Field(min_length=8, max_length=512)
    base_url: str | None = Field(default=None, max_length=300)

    @field_validator("base_url")
    @classmethod
    def _https(cls, v):
        if v and not re.match(r"^https://[\w.-]+(:\d+)?(/.*)?$", v):
            raise ValueError("base_url must be an https:// URL")
        return v


@router.get("/providers")
async def list_providers(p: Principal = Depends(require("providers:read"))):
    creds = await db.fetch(
        "SELECT id, provider, label, hint, base_url, enabled, created_at, rotated_at FROM provider_credentials "
        "WHERE org_id=$1::uuid ORDER BY provider, label", p.org_id)   # ciphertext is never selected
    from tomato.config import settings
    return {"catalog": [{"name": s.name, "adapter": s.adapter, "models": [m.model for m in s.models],
                         "platform_key_configured": bool(s.api_key_env and __import__("os").getenv(s.api_key_env))}
                        for s in settings.providers()],
            "credentials": [_row(r) for r in creds]}


@router.put("/providers/credentials", status_code=201)
async def put_credential(body: CredentialIn, request: Request, p: Principal = Depends(require("providers:write"))):
    known = {s.name for s in PROVIDER_CATALOG.values()} if isinstance(PROVIDER_CATALOG, dict) else set()
    if known and body.provider not in known:
        raise HTTPException(422, f"unknown provider '{body.provider}'. known: {sorted(known)}")
    ct = encrypt_secret(body.api_key)
    row = await db.fetchrow(
        """INSERT INTO provider_credentials (org_id, provider, label, ciphertext, hint, base_url, created_by)
           VALUES ($1::uuid,$2,$3,$4,$5,$6,$7::uuid)
           ON CONFLICT (org_id, provider, label) DO UPDATE
             SET ciphertext=EXCLUDED.ciphertext, hint=EXCLUDED.hint, base_url=EXCLUDED.base_url, rotated_at=now()
           RETURNING id, provider, label, hint, base_url, enabled, created_at, rotated_at""",
        p.org_id, body.provider, body.label, ct, secret_hint(body.api_key), body.base_url, p.user_id)
    try:
        from tomato import orgcreds; orgcreds.invalidate(p.org_id)
    except Exception:
        pass
    await audit.record(action="provider.credential.put", org_id=p.org_id, actor_user_id=p.user_id, actor_label=p.email,
                       target_type="provider_credential", target_id=str(row["id"]), ip=client_ip(request),
                       details={"provider": body.provider, "label": body.label})
    return _row(row)


@router.delete("/providers/credentials/{cred_id}")
async def delete_credential(cred_id: str, request: Request, p: Principal = Depends(require("providers:write"))):
    done = await db.fetchval("DELETE FROM provider_credentials WHERE id=$1::uuid AND org_id=$2::uuid RETURNING 1",
                             cred_id, p.org_id) if _is_uuid(cred_id) else None
    if not done:
        raise HTTPException(404, "credential not found")
    try:
        from tomato import orgcreds; orgcreds.invalidate(p.org_id)
    except Exception:
        pass
    await audit.record(action="provider.credential.delete", org_id=p.org_id, actor_user_id=p.user_id, actor_label=p.email,
                       target_type="provider_credential", target_id=cred_id, ip=client_ip(request))
    return {"deleted": cred_id}


# =========================================================================== audit log (read)
@router.get("/audit")
async def read_audit(limit: int = Query(default=100, ge=1, le=500), before_id: int | None = None,
                     action: str | None = None, p: Principal = Depends(require("audit:read"))):
    q = "SELECT id, ts, actor_user_id, actor_label, action, target_type, target_id, outcome, ip, details FROM audit_logs WHERE org_id=$1::uuid"
    args: list = [p.org_id]
    if before_id:
        args.append(before_id)
        q += f" AND id < ${len(args)}"
    if action:
        args.append(action)
        q += f" AND action = ${len(args)}"
    args.append(limit)
    rows = await db.fetch(q + f" ORDER BY id DESC LIMIT ${len(args)}", *args)
    return {"events": [_row(r) for r in rows], "next_before_id": rows[-1]["id"] if len(rows) == limit else None}
