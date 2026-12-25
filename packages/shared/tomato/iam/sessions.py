"""Console sessions: opaque random bearer tokens, SHA-256 hashed at rest, server-side revocable.

Login hardening: per-account lockout after repeated failures (stored in DB so it survives restarts and
applies across replicas), constant-time-ish behaviour for unknown emails, and one generic error message
so the API never reveals whether an email exists.
"""
from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .. import db
from . import passwords

SESSION_TTL = timedelta(hours=12)
MAX_FAILED = 5
LOCKOUT = timedelta(minutes=15)


class AuthError(Exception):
    """Generic by design."""


class Locked(AuthError):
    pass


@dataclass(frozen=True)
class Principal:
    user_id: str
    email: str
    org_id: str
    org_role: str
    session_id: str


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def login(email: str, password: str, org_slug: str | None = None, user_agent: str | None = None) -> tuple[str, Principal]:
    email = email.strip().lower()
    user = await db.fetchrow("SELECT * FROM users WHERE email=$1", email)
    if not user or user["disabled_at"]:
        passwords.dummy_verify(password)
        raise AuthError("invalid credentials")
    if user["locked_until"] and user["locked_until"] > _now():
        raise Locked("account temporarily locked")
    if not passwords.verify_password(password, user["password_hash"]):
        failed = user["failed_logins"] + 1
        locked = _now() + LOCKOUT if failed >= MAX_FAILED else None
        await db.execute("UPDATE users SET failed_logins=$2, locked_until=$3 WHERE id=$1", user["id"],
                         0 if locked else failed, locked)
        raise AuthError("invalid credentials")

    q = ("SELECT m.org_id, m.role, o.slug FROM memberships m JOIN organizations o ON o.id=m.org_id "
         "WHERE m.user_id=$1 AND o.disabled_at IS NULL")
    rows = await db.fetch(q + (" AND o.slug=$2" if org_slug else "") + " ORDER BY m.created_at", *([user["id"], org_slug] if org_slug else [user["id"]]))
    if not rows:
        raise AuthError("invalid credentials")
    m = rows[0]

    token = "tos_" + secrets.token_urlsafe(32)
    sid = await db.fetchval(
        "INSERT INTO user_sessions (user_id, org_id, token_hash, expires_at, user_agent) VALUES ($1,$2,$3,$4,$5) RETURNING id",
        user["id"], m["org_id"], _hash(token), _now() + SESSION_TTL, (user_agent or "")[:300])
    upd = "UPDATE users SET failed_logins=0, locked_until=NULL, last_login_at=now()"
    if passwords.needs_rehash(user["password_hash"]):
        await db.execute(upd + ", password_hash=$2 WHERE id=$1", user["id"], passwords.hash_password(password))
    else:
        await db.execute(upd + " WHERE id=$1", user["id"])
    return token, Principal(str(user["id"]), user["email"], str(m["org_id"]), m["role"], str(sid))


async def resolve(token: str | None) -> Principal | None:
    """Validate on EVERY request against the DB (so revocation / role change / disable is immediate)."""
    if not token or not token.startswith("tos_"):
        return None
    r = await db.fetchrow(
        """SELECT s.id sid, s.org_id, u.id uid, u.email, m.role
           FROM user_sessions s
           JOIN users u ON u.id=s.user_id AND u.disabled_at IS NULL
           JOIN organizations o ON o.id=s.org_id AND o.disabled_at IS NULL
           JOIN memberships m ON m.user_id=s.user_id AND m.org_id=s.org_id
           WHERE s.token_hash=$1 AND s.revoked_at IS NULL AND s.expires_at > now()""",
        _hash(token))
    if not r:
        return None
    return Principal(str(r["uid"]), r["email"], str(r["org_id"]), r["role"], str(r["sid"]))


async def logout(session_id: str) -> None:
    await db.execute("UPDATE user_sessions SET revoked_at=now() WHERE id=$1::uuid AND revoked_at IS NULL", session_id)


async def revoke_all_for_user(user_id: str) -> None:
    await db.execute("UPDATE user_sessions SET revoked_at=now() WHERE user_id=$1::uuid AND revoked_at IS NULL", user_id)
