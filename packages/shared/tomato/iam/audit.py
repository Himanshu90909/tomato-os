"""Append-only audit trail. The DB trigger forbids UPDATE/DELETE; this module only INSERTs.

Details pass through scrub(): secret-looking keys are dropped and any string is PII-redacted, so a
careless caller can't leak a credential or customer data into the audit log.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from .. import db

log = logging.getLogger("tomato.audit")
_SECRET_KEYS = re.compile(r"(pass(word)?|secret|token|api[_-]?key|authorization|ciphertext|credential)", re.I)


def scrub(value: Any, depth: int = 0) -> Any:
    from ..pii import redact
    if depth > 4:
        return "[truncated]"
    if isinstance(value, dict):
        return {k: ("[redacted]" if _SECRET_KEYS.search(str(k)) else scrub(v, depth + 1)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(v, depth + 1) for v in value[:50]]
    if isinstance(value, str):
        return redact(value).text[:500]
    return value


async def record(*, action: str, org_id: str | None = None, actor_user_id: str | None = None,
                 actor_label: str = "system", target_type: str | None = None, target_id: str | None = None,
                 outcome: str = "success", ip: str | None = None, details: dict | None = None) -> None:
    try:
        await db.execute(
            """INSERT INTO audit_logs (org_id, actor_user_id, actor_label, action, target_type, target_id, outcome, ip, details)
               VALUES ($1::uuid,$2::uuid,$3,$4,$5,$6,$7,$8,$9)""",
            org_id, actor_user_id, actor_label, action, target_type, target_id, outcome, ip, scrub(details or {}),
        )
    except Exception:  # auditing must never take the request down, but must never fail silently either
        log.exception("audit write failed action=%s", action)
