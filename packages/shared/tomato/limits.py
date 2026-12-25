"""Rate limits (per key RPM) and per-team budgets (tokens + INR) on the hot path."""
from __future__ import annotations

import time
from datetime import datetime, timezone

from . import db, redisx
from .models import TeamConfig

WINDOW_MS = 60_000


def month_key(team_id: str) -> str:
    return datetime.now(timezone.utc).strftime("%Y%m")


async def check_rpm(key_id: str, rpm: int) -> tuple[bool, int, float]:
    """Sliding-window counter. returns (allowed, remaining, retry_after_seconds)."""
    if rpm <= 0:
        return True, rpm, 0.0
    rc = redisx.client()
    now_ms = int(time.time() * 1000)
    zkey = f"tomato:rpm:{key_id}"
    member = f"{now_ms}-{time.time_ns()}"
    try:
        pipe = rc.pipeline()
        pipe.zremrangebyscore(zkey, 0, now_ms - WINDOW_MS)
        pipe.zcard(zkey)
        pipe.zadd(zkey, {member: now_ms})
        pipe.pexpire(zkey, WINDOW_MS + 5_000)
        res = await pipe.execute()
        count = int(res[1])
        if count >= rpm:
            # oldest entry decides when a slot frees up
            oldest = await rc.zrange(zkey, 0, 0, withscores=True)
            retry = 1.0
            if oldest:
                retry = max(0.05, (oldest[0][1] + WINDOW_MS - now_ms) / 1000.0)
            await rc.zrem(zkey, member)
            return False, 0, round(retry, 2)
        return True, max(0, rpm - count - 1), 0.0
    except Exception:
        return True, rpm, 0.0  # never fail closed on a limiter outage


async def check_rpm_and_budget(key_id: str, rpm: int, team: TeamConfig,
                               projected_tokens: int = 0) -> dict:
    """Single Redis round trip for the two hot-path gates (rate limit + budget)."""
    rc = redisx.client()
    now_ms = int(time.time() * 1000)
    zkey = f"tomato:rpm:{key_id}"
    member = f"{now_ms}-{time.time_ns()}"
    mk = month_key(team.team_id)
    tkey = f"tomato:usage:{team.team_id}:{mk}:tokens"
    ckey = f"tomato:usage:{team.team_id}:{mk}:inr"
    try:
        pipe = rc.pipeline(transaction=False)
        pipe.zremrangebyscore(zkey, 0, now_ms - WINDOW_MS)
        pipe.zcard(zkey)
        pipe.zadd(zkey, {member: now_ms})
        pipe.pexpire(zkey, WINDOW_MS + 5_000)
        pipe.mget(tkey, ckey)
        res = await pipe.execute()
        count = int(res[1])
        tokens_used = int(float(res[4][0] or 0)) if res[4][0] is not None else None
        inr_used = float(res[4][1] or 0) if res[4][1] is not None else None
    except Exception:
        return {"rpm_ok": True, "remaining": rpm, "retry_after": 0.0, "seeded": False,
                "tokens_used": 0, "inr_used": 0.0}

    out = {"rpm_ok": True, "remaining": max(0, rpm - count - 1), "retry_after": 0.0,
           "seeded": tokens_used is not None, "tokens_used": tokens_used or 0,
           "inr_used": inr_used or 0.0}
    if rpm > 0 and count >= rpm:
        try:
            await rc.zrem(zkey, member)
            oldest = await rc.zrange(zkey, 0, 0, withscores=True)
            if oldest:
                out["retry_after"] = round(max(0.05, (oldest[0][1] + WINDOW_MS - now_ms) / 1000.0), 2)
        except Exception:
            pass
        out.update({"rpm_ok": False, "remaining": 0, "retry_after": out["retry_after"] or 1.0})
        return out

    if not out["seeded"]:                     # cold month: seed from the trace store once
        tokens_used, inr_used = await _usage(team.team_id)
        out.update({"tokens_used": tokens_used, "inr_used": inr_used})

    tokens_left = team.token_budget_month - out["tokens_used"]
    inr_left = team.budget_inr - out["inr_used"]
    out["budget"] = {
        "tokens_used": out["tokens_used"], "tokens_left": max(0, tokens_left),
        "inr_used": round(out["inr_used"], 4), "inr_left": round(max(0.0, inr_left), 4),
        "token_budget_month": team.token_budget_month, "budget_inr": team.budget_inr,
    }
    out["budget_ok"] = tokens_left - projected_tokens > 0 and inr_left > 0
    return out


async def _usage(team_id: str) -> tuple[int, float]:
    """(tokens_this_month, inr_this_month) from Redis counters, seeded from Postgres once."""
    rc = redisx.client()
    mk = month_key(team_id)
    tkey = f"tomato:usage:{team_id}:{mk}:tokens"
    ckey = f"tomato:usage:{team_id}:{mk}:inr"
    try:
        vals = await rc.mget(tkey, ckey)
        if vals[0] is None:
            row = await db.fetchrow(
                """SELECT COALESCE(SUM(total_tokens),0) AS tok, COALESCE(SUM(cost_inr),0) AS inr
                   FROM traces WHERE team_id = $1 AND ts >= date_trunc('month', now())""",
                team_id,
            )
            tok = int(row["tok"] or 0)
            inr = float(row["inr"] or 0)
            await rc.mset({tkey: tok, ckey: inr})
            await rc.expire(tkey, 40 * 24 * 3600)
            await rc.expire(ckey, 40 * 24 * 3600)
            return tok, inr
        return int(float(vals[0] or 0)), float(vals[1] or 0)
    except Exception:
        return 0, 0.0


async def check_budget(team: TeamConfig, projected_tokens: int = 0) -> tuple[bool, dict]:
    tokens_used, inr_used = await _usage(team.team_id)
    tokens_left = team.token_budget_month - tokens_used
    inr_left = team.budget_inr - inr_used
    ok = tokens_left - projected_tokens > 0 and inr_left > 0
    return ok, {
        "tokens_used": tokens_used,
        "tokens_left": max(0, tokens_left),
        "inr_used": round(inr_used, 4),
        "inr_left": round(max(0.0, inr_left), 4),
        "token_budget_month": team.token_budget_month,
        "budget_inr": team.budget_inr,
    }


async def record_usage(team: TeamConfig, tokens: int, inr: float) -> None:
    if tokens <= 0 and inr <= 0:
        return
    rc = redisx.client()
    mk = month_key(team.team_id)
    tkey = f"tomato:usage:{team.team_id}:{mk}:tokens"
    ckey = f"tomato:usage:{team.team_id}:{mk}:inr"
    try:
        pipe = rc.pipeline()
        if tokens:
            pipe.incrby(tkey, int(tokens))
        if inr:
            pipe.incrbyfloat(ckey, float(inr))
        pipe.expire(tkey, 40 * 24 * 3600)
        pipe.expire(ckey, 40 * 24 * 3600)
        await pipe.execute()
    except Exception:
        pass
