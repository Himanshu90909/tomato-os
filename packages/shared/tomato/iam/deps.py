"""FastAPI dependencies: authentication + authorization. Every sensitive route depends on one of these,
and the *service functions* re-check scope (defence in depth: a route that forgets a dependency still
cannot reach another tenant's rows because queries are always filtered by principal.org_id).
"""
from __future__ import annotations

from fastapi import Depends, Header, HTTPException, Request

from .. import db
from . import rbac, sessions
from .sessions import Principal


def _bearer(authorization: str | None) -> str | None:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


async def current_principal(authorization: str | None = Header(default=None)) -> Principal:
    p = await sessions.resolve(_bearer(authorization))
    if not p:
        raise HTTPException(status_code=401, detail="authentication required",
                            headers={"WWW-Authenticate": "Bearer"})
    return p


def require(permission: str):
    """Org-level permission gate."""
    async def dep(p: Principal = Depends(current_principal)) -> Principal:
        if not rbac.org_allows(p.org_role, permission):
            raise HTTPException(status_code=403, detail=f"forbidden: requires '{permission}'")
        return p
    return dep


async def load_team(team_id: str, p: Principal, permission: str) -> dict:
    """Fetch a team ONLY if it belongs to the caller's org, then check team-level permission.

    Cross-tenant ids return 404 (not 403) so ids in other orgs are indistinguishable from nonexistent.
    """
    try:
        row = await db.fetchrow("SELECT * FROM teams WHERE id=$1::uuid AND org_id=$2::uuid", team_id, p.org_id)
    except Exception:  # malformed uuid
        row = None
    if not row:
        raise HTTPException(status_code=404, detail="team not found")
    tr = await db.fetchval("SELECT role FROM team_memberships WHERE team_id=$1 AND user_id=$2::uuid", row["id"], p.user_id)
    if not rbac.team_allows(p.org_role, tr, permission):
        raise HTTPException(status_code=403, detail=f"forbidden: requires team permission '{permission}'")
    return dict(row)


def client_ip(request: Request) -> str | None:
    fwd = request.headers.get("x-forwarded-for")
    return (fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else None))
