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


# --------------------------------------------------------------------------- reservations
# The old gate read the usage counters, let the request through, and only recorded the
# spend afterwards, so N concurrent requests all passed the same check and could overspend
# the team's budget. A reservation closes that window: one Lua script checks the window,
# checks budget headroom INCLUDING in-flight reservations, and records the hold before the
# request is dispatched. Reconciliation turns the hold into real usage; a process that dies
# mid-request leaks a hold only until its TTL, which the next call sweeps.
_RESERVE_LUA = """
local now_ms = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local rpm = tonumber(ARGV[3])

-- 1. sweep expired holds so a crashed request cannot block the team forever
local expired = redis.call('ZRANGEBYSCORE', KEYS[6], '-inf', now_ms)
for i = 1, #expired do
  local rid = expired[i]
  local held = redis.call('HGET', KEYS[7], rid)
  if held then
    local t, c = string.match(held, '^(%-?[%d%.]+)|(%-?[%d%.]+)$')
    if t then
      local left = redis.call('DECRBY', KEYS[4], math.floor(tonumber(t)))
      if tonumber(left) < 0 then redis.call('SET', KEYS[4], '0') end
      local leftc = redis.call('INCRBYFLOAT', KEYS[5], -tonumber(c))
      if tonumber(leftc) < 0 then redis.call('SET', KEYS[5], '0') end
    end
    redis.call('HDEL', KEYS[7], rid)
  end
  redis.call('ZREM', KEYS[6], rid)
end

-- 2. sliding-window rate limit
redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, now_ms - window)
local count = redis.call('ZCARD', KEYS[1])
if rpm > 0 and count >= rpm then
  local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
  local retry = 1.0
  if oldest and oldest[2] then
    retry = math.max(0.05, (tonumber(oldest[2]) + window - now_ms) / 1000.0)
  end
  return {'rpm_denied', tostring(count), tostring(retry)}
end

-- 3. budget headroom = used + in-flight holds + this request
local used_t = tonumber(redis.call('GET', KEYS[2]) or '0')
local used_i = tonumber(redis.call('GET', KEYS[3]) or '0')
local res_t = tonumber(redis.call('GET', KEYS[4]) or '0')
local res_i = tonumber(redis.call('GET', KEYS[5]) or '0')
local proj_t = tonumber(ARGV[6])
local proj_i = tonumber(ARGV[7])
local tbudget = tonumber(ARGV[8])
local ibudget = tonumber(ARGV[9])

if (used_t + res_t + proj_t) > tbudget or (used_i + res_i + proj_i) > ibudget then
  return {'budget_denied', tostring(used_t), tostring(used_i), tostring(res_t), tostring(res_i)}
end

-- 4. take the hold
redis.call('ZADD', KEYS[1], now_ms, ARGV[4])
redis.call('PEXPIRE', KEYS[1], window + 5000)
redis.call('INCRBY', KEYS[4], proj_t)
redis.call('INCRBYFLOAT', KEYS[5], proj_i)
redis.call('HSET', KEYS[7], ARGV[5], tostring(proj_t) .. '|' .. tostring(proj_i))
redis.call('ZADD', KEYS[6], tonumber(ARGV[10]), ARGV[5])
local ttl = 40 * 24 * 3600 * 1000
redis.call('PEXPIRE', KEYS[4], ttl)
redis.call('PEXPIRE', KEYS[5], ttl)
redis.call('PEXPIRE', KEYS[6], ttl)
redis.call('PEXPIRE', KEYS[7], ttl)
return {'ok', tostring(count), tostring(used_t), tostring(used_i)}
"""

_SETTLE_LUA = """
local held = redis.call('HGET', KEYS[5], ARGV[1])
if held then
  local t, c = string.match(held, '^(%-?[%d%.]+)|(%-?[%d%.]+)$')
  if t then
    local left = redis.call('DECRBY', KEYS[3], math.floor(tonumber(t)))
    if tonumber(left) < 0 then redis.call('SET', KEYS[3], '0') end
    local leftc = redis.call('INCRBYFLOAT', KEYS[4], -tonumber(c))
    if tonumber(leftc) < 0 then redis.call('SET', KEYS[4], '0') end
  end
  redis.call('HDEL', KEYS[5], ARGV[1])
  redis.call('ZREM', KEYS[6], ARGV[1])
end
if tonumber(ARGV[2]) > 0 then redis.call('INCRBY', KEYS[1], tonumber(ARGV[2])) end
if tonumber(ARGV[3]) > 0 then redis.call('INCRBYFLOAT', KEYS[2], tonumber(ARGV[3])) end
redis.call('PEXPIRE', KEYS[1], 40 * 24 * 3600 * 1000)
redis.call('PEXPIRE', KEYS[2], 40 * 24 * 3600 * 1000)
return {'ok'}
"""


def _keys(team_id: str, key_id: str, mk: str) -> list[str]:
    return [
        f"tomato:rpm:{key_id}",
        f"tomato:usage:{team_id}:{mk}:tokens",
        f"tomato:usage:{team_id}:{mk}:inr",
        f"tomato:reserved:{team_id}:{mk}:tokens",
        f"tomato:reserved:{team_id}:{mk}:inr",
        f"tomato:resvz:{team_id}:{mk}",
        f"tomato:resv:{team_id}:{mk}",
    ]


HOLD_TTL_MS = 120_000


async def reserve(key_id: str, rpm: int, team: TeamConfig, request_id: str,
                  projected_tokens: int, projected_inr: float) -> dict:
    """Rate-limit window + budget hold, atomically. Returns a gate dict shaped like the old one."""
    rc = redisx.client()
    now_ms = int(time.time() * 1000)
    mk = month_key(team.team_id)
    keys = _keys(team.team_id, key_id, mk)
    member = f"{now_ms}-{time.time_ns()}"
    try:
        res = await rc.eval(_RESERVE_LUA, len(keys), *keys,
                            now_ms, WINDOW_MS, rpm, member, request_id,
                            int(projected_tokens), float(projected_inr),
                            int(team.token_budget_month), float(team.budget_inr),
                            now_ms + HOLD_TTL_MS)
    except Exception:
        # a limiter outage must not take inference down; the usage ledger still records the spend
        return {"rpm_ok": True, "remaining": rpm, "retry_after": 0.0, "budget_ok": True,
                "reserved": False, "budget": {}}

    verdict = res[0]
    if verdict == "rpm_denied":
        return {"rpm_ok": False, "remaining": 0, "retry_after": round(float(res[2]), 2),
                "budget_ok": True, "reserved": False, "budget": {}}
    if verdict == "budget_denied":
        used_t, used_i, res_t, res_i = float(res[1]), float(res[2]), float(res[3]), float(res[4])
        return {"rpm_ok": True, "remaining": max(0, rpm - int(float(res[1]))) if rpm else rpm,
                "retry_after": 0.0, "budget_ok": False, "reserved": False,
                "budget": {"tokens_used": int(used_t), "inr_used": round(used_i, 4),
                           "tokens_reserved": int(res_t), "inr_reserved": round(res_i, 4),
                           "tokens_left": max(0, int(team.token_budget_month - used_t - res_t)),
                           "inr_left": round(max(0.0, team.budget_inr - used_i - res_i), 4),
                           "token_budget_month": team.token_budget_month,
                           "budget_inr": team.budget_inr}}
    count = int(float(res[1]))
    return {"rpm_ok": True, "remaining": max(0, rpm - count - 1) if rpm else rpm,
            "retry_after": 0.0, "budget_ok": True, "reserved": True,
            "tokens_used": int(float(res[2])), "inr_used": float(res[3]), "budget": {}}


async def reconcile(team: TeamConfig, request_id: str, tokens: int, inr: float) -> None:
    """Turn the hold into recorded usage. Called once per request, always."""
    rc = redisx.client()
    mk = month_key(team.team_id)
    keys = _keys(team.team_id, "", mk)
    try:
        await rc.eval(_SETTLE_LUA, 6,
                      keys[1], keys[2], keys[3], keys[4], keys[6], keys[5],
                      request_id, max(0, int(tokens or 0)), max(0.0, float(inr or 0)))
    except Exception:
        pass


async def release(team: TeamConfig, request_id: str) -> None:
    """Drop a hold without recording usage (pre-flight rejection, provider never called)."""
    await reconcile(team, request_id, 0, 0.0)
